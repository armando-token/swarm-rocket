"""Standalone Space Race Ground-Segment Daemon, Durable MissionStateMachine, and Read-Only /status Server.

Integrates all Space Race Ground-Segment subsystems:
- ``protocol.SpaceRaceClient`` & ``ingestor.StreamIngestor`` / ``SpaceRaceStore`` (SQLite WAL)
- ``actions.validate_action`` / ``build_action_batch`` / ``make_idempotency_key`` / ``submit_actions``
- ``astro`` (spaceport azimuth corridors, J2000 Kepler/Lambert transfer plans, Friis link budgets)
- ``economics`` (NEV appraisal, stage blueprint optimizer, market/RFP opportunity ranking)
- ``vm_linter`` + ``rk4_twin`` + ``flight_programs`` (local pre-flight VM lint & 0.5 s RK4 verification)
- ``fable_strategist`` (async Claude Fable 5.2 strategist, stateless OutcomeGrader, DynamicWorkflowRunner)

Runnable via:
    uv run python -m swarm_rocket.spacerace.daemon [--dry-run] [--status-only] [--once]
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import hashlib
import json
import math
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)
from urllib.parse import urlparse

from .actions import (
    MAX_ACTIONS_PER_BATCH,
    MAX_LAUNCHES_PER_TICK,
    MAX_RESTING_ORDERS,
    ActionValidationError,
    build_action_batch,
    make_idempotency_key,
    submit_actions,
    validate_action,
    validate_action_batch,
)
from .astro import (
    EARTH_ORBITAL_SHELLS,
    SpaceRaceCatalog,
    Spaceport,
    compute_launch_azimuth,
    compute_link_budget,
    compute_transfer_plan,
    parse_catalog,
    parse_spaceports_from_catalog,
)
from .economics import (
    compute_nev_from_state,
    design_stage_blueprint,
    evaluate_market_opportunities,
)
from .fable_strategist import (
    DEFAULT_STRATEGIST_INTERVAL_S,
    DynamicWorkflowRunner,
    FableStrategist,
    OutcomeGrader,
    StrategicDirective,
    TriggerKind,
)
from .flight_programs import (
    REUSABLE_BOOSTER_LANDING_SRC,
    SITE_AUTONOMY_FDIR_SRC,
    STARTER_LEO_ASCENT_SRC,
    VACUUM_TRANSFER_SRC,
    build_ascent_script,
)
from .fleet_planner import (
    STARTER_ASSEMBLY_ID,
    as_entity_list,
    blueprint_for_assembly,
    blueprint_has_reusable_booster,
    build_power_sat_plan,
    find_entity,
    propellant_purchase_plan,
    select_payload_destination,
)
from .ingestor import SpaceRaceStore, StreamIngestor
from .protocol import SpaceRaceClient, StreamPacket, redact_secrets
from .rk4_twin import (
    LUNAR_LANDER_CFG,
    STARTER_LIFTER_MK1_CFG,
    FlightPhase,
    simulate_flight_rk4,
    simulate_site_autonomy,
)
from .vm_linter import lint_vm_source

# ---------------------------------------------------------------------------
# Mission State Machine Constants & Schema
# ---------------------------------------------------------------------------
MissionState = Literal[
    "PLANNED",
    "PAD_BUILD",
    "FUELED",
    "VM_UPLOADED",
    "AWAITING_WEATHER",
    "QUEUED_COMMS",
    "LAUNCHED",
    "IN_TRANSIT",
    "ARRIVED",
    "DEPLOYED",
    "FAILED",
]

MISSION_STATES: Tuple[MissionState, ...] = (
    "PLANNED",
    "PAD_BUILD",
    "FUELED",
    "VM_UPLOADED",
    "AWAITING_WEATHER",
    "QUEUED_COMMS",
    "LAUNCHED",
    "IN_TRANSIT",
    "ARRIVED",
    "DEPLOYED",
    "FAILED",
)

VERIFIED_PACKET_KINDS: frozenset[str] = frozenset(
    {"action_receipt", "command_queued", "flight_playback", "assay_discovery", "event"}
)

SUCCESS_FLIGHT_OUTCOMES: frozenset[str] = frozenset(
    {
        "success",
        "orbit_inserted",
        "orbit_achieved",
        "booster_landed",
        "capture_achieved",
        "landed",
        "docked",
        "survived",
    }
)

DEFAULT_STATUS_HOST: str = "0.0.0.0"
DEFAULT_STATUS_PORT: int = 8080
DEFAULT_CONTROL_INTERVAL_S: float = 1.0
DEFAULT_BACKUP_INTERVAL_S: float = 25.0
DEFAULT_MARKET_POLL_INTERVAL_S: float = 15.0
DEFAULT_RFP_REEVAL_INTERVAL_S: float = 60.0
DEFAULT_ACK_TIMEOUT_TICKS: int = 8

PRELAUNCH_STATES: frozenset[str] = frozenset({"PLANNED", "PAD_BUILD", "FUELED", "VM_UPLOADED", "AWAITING_WEATHER"})
PAYLOAD_PREP_STEPS: frozenset[str] = frozenset({"register_payload_bp", "build_payload_kit"})
BOOSTER_VM_STEPS: frozenset[str] = frozenset({"upload_booster_vm", "bind_booster_vm"})
PRELAUNCH_META_STEPS: frozenset[str] = PAYLOAD_PREP_STEPS | BOOSTER_VM_STEPS
MAX_EXPENDABLE_PAYLOAD_T: float = 16.0
MAX_REUSABLE_PAYLOAD_T: float = 10.0

_RUD_WORD_RE = re.compile(r"\brud\b", re.IGNORECASE)

_SECRET_KEY_SUBSTRINGS: Tuple[str, ...] = (
    "secret",
    "api_key",
    "x-api-key",
    "password",
    "passcode",
    "authorization",
)


def _is_secret_key(key: str) -> bool:
    low = key.lower()
    if low.endswith("_tokens") or low == "tokens":
        return False
    if "token" in low:
        return True
    return any(sub in low for sub in _SECRET_KEY_SUBSTRINGS)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sanitize_telemetry(obj: Any) -> Any:
    """Recursively scrub any secret fields or bearer/API token strings before serving HTTP /status."""
    if isinstance(obj, Mapping):
        clean: Dict[str, Any] = {}
        for k, v in obj.items():
            ks = str(k)
            if _is_secret_key(ks):
                clean[ks] = "[REDACTED]"
            else:
                clean[ks] = sanitize_telemetry(v)
        return clean
    if isinstance(obj, (list, tuple)):
        return [sanitize_telemetry(x) for x in obj]
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, str):
        red = redact_secrets(obj)
        if "sk-ant-" in red or "sk-" in red:
            red = re.sub(r"sk-[A-Za-z0-9_-]{6,}", "sk-[REDACTED]", red)
        return red
    return obj


def _extract_home_weather(state: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Read home_weather from state.home_weather or state.home_spaceport.weather, defaulting clearance to 'unknown'."""
    if not isinstance(state, Mapping):
        return {"clearance": "unknown"}
    raw_hw = state.get("home_weather")
    if isinstance(raw_hw, Mapping):
        hw = dict(raw_hw)
        if hw.get("clearance"):
            hw["clearance"] = str(hw["clearance"]).lower()
            return hw
        if hw.get("weather"):
            hw["clearance"] = str(hw["weather"]).lower()
            return hw
    elif isinstance(raw_hw, str) and raw_hw.strip():
        return {"clearance": raw_hw.strip().lower()}

    sp = state.get("home_spaceport")
    if isinstance(sp, Mapping):
        sp_w = sp.get("weather")
        if isinstance(sp_w, Mapping):
            hw = dict(sp_w)
            clr = hw.get("clearance") or hw.get("weather") or "unknown"
            hw["clearance"] = str(clr).lower()
            return hw
        if isinstance(sp_w, str) and sp_w.strip():
            return {"clearance": sp_w.strip().lower()}

    return {"clearance": "unknown"}


def _has_token(text: str, token: str) -> bool:
    """Exact id/label match inside free text ('power-sat-1' must not match 'power-sat-10')."""
    if not token:
        return False
    return re.search(r"(?<![\w-])" + re.escape(token.lower()) + r"(?![\w-])", text.lower()) is not None


def _source_digest(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class MissionRecord:
    """Persisted state of one Space Race mission workflow."""

    mission_id: str
    state: MissionState
    assembly_id: str
    destination_node: str
    spaceport_id: str
    target_inc_deg: float
    kit_id: Optional[str] = None
    requires_pad_build: bool = False
    program_name: str = "ascent_v1"
    pending_step: Optional[str] = None
    pending_idempotency_key: Optional[str] = None
    pending_actions_json: Optional[str] = None
    pending_sent_tick: int = 0
    dispatch_confirmed: int = 0
    retry_count: int = 0
    next_retry_tick: int = 0
    transit_id: Optional[str] = None
    last_packet_epoch: int = 0
    last_packet_seq: int = 0
    last_tick: int = 0
    last_reason: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "state": self.state,
            "assembly_id": self.assembly_id,
            "destination_node": self.destination_node,
            "spaceport_id": self.spaceport_id,
            "target_inc_deg": self.target_inc_deg,
            "kit_id": self.kit_id,
            "requires_pad_build": self.requires_pad_build,
            "program_name": self.program_name,
            "pending_step": self.pending_step,
            "pending_idempotency_key": self.pending_idempotency_key,
            "pending_actions_json": self.pending_actions_json,
            "pending_sent_tick": self.pending_sent_tick,
            "dispatch_confirmed": self.dispatch_confirmed,
            "retry_count": self.retry_count,
            "next_retry_tick": self.next_retry_tick,
            "transit_id": self.transit_id,
            "last_packet_epoch": self.last_packet_epoch,
            "last_packet_seq": self.last_packet_seq,
            "last_tick": self.last_tick,
            "last_reason": self.last_reason,
            "metadata": copy.deepcopy(self.metadata),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class MissionTransition:
    """Audit log entry proving a state transition was caused by a verified stream packet."""

    mission_id: str
    from_state: str
    to_state: str
    packet_kind: str
    stream_epoch: int
    seq: int
    tick: int
    reason: str
    recorded_at: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "from_state": self.from_state,
            "to_state": self.to_state,
            "packet_kind": self.packet_kind,
            "stream_epoch": self.stream_epoch,
            "seq": self.seq,
            "tick": self.tick,
            "reason": self.reason,
            "recorded_at": self.recorded_at,
        }


# ---------------------------------------------------------------------------
# Durable MissionStateMachine (SQLite WAL, Advances ONLY on Verified Packets)
# ---------------------------------------------------------------------------
class MissionStateMachine:
    """Explicit durable Space Race workflow state machine persisted in SQLite WAL.

    Lifecycle:
        PLANNED -> [PAD_BUILD] -> FUELED -> VM_UPLOADED -> [AWAITING_WEATHER]
                -> [QUEUED_COMMS] -> LAUNCHED -> IN_TRANSIT -> ARRIVED -> DEPLOYED (or FAILED)

    Core durability contract:
    - Write-ahead persistence: ``begin_step_dispatch(...)`` records
      ``(pending_step, pending_idempotency_key, pending_actions_json, pending_sent_tick, dispatch_confirmed=0)``
      BEFORE ``POST /v1/company/actions``, and ``confirm_step_dispatch(...)`` sets
      ``dispatch_confirmed=1`` AFTER HTTP 200 without advancing workflow state.
    - State transitions occur ONLY inside ``apply_verified_packet(...)`` when a verified
      stream packet (``action_receipt``, ``command_queued``, ``flight_playback``,
      ``assay_discovery``, or ``event``) arrives, deduplicated atomically by
      ``(mission_id, stream_epoch, seq)``.
    - Process crashes (``kill -9``) and restarts recover exact persisted workflow states,
      write-ahead payloads, and idempotency keys so orders are never duplicated.
    """

    def __init__(
        self,
        db_path: Union[str, Path] = "spacerace_ground.db",
        *,
        conn: Optional[sqlite3.Connection] = None,
        lock: Optional[threading.RLock] = None,
    ) -> None:
        self.db_path = str(db_path)
        self._owns_conn: bool = conn is None
        self._lock: threading.RLock = lock if lock is not None else threading.RLock()
        if conn is not None:
            self._conn = conn
            self._conn.row_factory = sqlite3.Row
        else:
            if self.db_path != ":memory:" and not self.db_path.startswith("file:"):
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(
                self.db_path,
                timeout=10.0,
                isolation_level=None,
                check_same_thread=False,
            )
            self._conn.row_factory = sqlite3.Row
            if self.db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
                self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")

        self._assembly_nodes: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            self._init_schema()

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        """RLock-guarded explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK transaction."""
        with self._lock:
            started_tx = not self._conn.in_transaction
            if started_tx:
                self._conn.execute("BEGIN IMMEDIATE;")
            try:
                yield self._conn
            except BaseException:
                if started_tx and self._conn.in_transaction:
                    try:
                        self._conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                raise
            else:
                if started_tx and self._conn.in_transaction:
                    self._conn.execute("COMMIT;")

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS mission_workflows (
                mission_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                assembly_id TEXT NOT NULL,
                destination_node TEXT NOT NULL,
                spaceport_id TEXT NOT NULL,
                target_inc_deg REAL NOT NULL,
                kit_id TEXT,
                requires_pad_build INTEGER NOT NULL DEFAULT 0,
                program_name TEXT NOT NULL DEFAULT 'ascent_v1',
                pending_step TEXT,
                pending_idempotency_key TEXT,
                pending_actions_json TEXT,
                pending_sent_tick INTEGER NOT NULL DEFAULT 0,
                dispatch_confirmed INTEGER NOT NULL DEFAULT 0,
                retry_count INTEGER NOT NULL DEFAULT 0,
                next_retry_tick INTEGER NOT NULL DEFAULT 0,
                transit_id TEXT,
                last_packet_epoch INTEGER NOT NULL DEFAULT 0,
                last_packet_seq INTEGER NOT NULL DEFAULT 0,
                last_tick INTEGER NOT NULL DEFAULT 0,
                last_reason TEXT NOT NULL DEFAULT '',
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mission_transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id TEXT NOT NULL,
                from_state TEXT NOT NULL,
                to_state TEXT NOT NULL,
                packet_kind TEXT NOT NULL,
                stream_epoch INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                tick INTEGER NOT NULL,
                reason TEXT NOT NULL,
                recorded_at TEXT NOT NULL,
                UNIQUE(mission_id, stream_epoch, seq, to_state)
            );
            CREATE INDEX IF NOT EXISTS idx_mt_mission
                ON mission_transitions(mission_id, id DESC);
            """
        )
        # Idempotent schema migration for existing DBs
        existing_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(mission_workflows);").fetchall()
        }
        migrations: Tuple[Tuple[str, str], ...] = (
            ("pending_actions_json", "TEXT"),
            ("pending_sent_tick", "INTEGER NOT NULL DEFAULT 0"),
            ("dispatch_confirmed", "INTEGER NOT NULL DEFAULT 0"),
            ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
            ("next_retry_tick", "INTEGER NOT NULL DEFAULT 0"),
        )
        missing = [(col, col_def) for col, col_def in migrations if col not in existing_cols]
        if missing:
            with self._tx():
                for col, col_def in missing:
                    self._conn.execute(f"ALTER TABLE mission_workflows ADD COLUMN {col} {col_def};")

    def close(self) -> None:
        with self._lock:
            if self._owns_conn:
                self._conn.close()

    def _row_to_record(self, row: sqlite3.Row) -> MissionRecord:
        keys = set(row.keys())
        return MissionRecord(
            mission_id=str(row["mission_id"]),
            state=row["state"],  # type: ignore[arg-type]
            assembly_id=str(row["assembly_id"]),
            destination_node=str(row["destination_node"]),
            spaceport_id=str(row["spaceport_id"]),
            target_inc_deg=float(row["target_inc_deg"]),
            kit_id=str(row["kit_id"]) if row["kit_id"] is not None else None,
            requires_pad_build=bool(row["requires_pad_build"]),
            program_name=str(row["program_name"]),
            pending_step=str(row["pending_step"]) if row["pending_step"] is not None else None,
            pending_idempotency_key=(
                str(row["pending_idempotency_key"]) if row["pending_idempotency_key"] is not None else None
            ),
            pending_actions_json=(
                str(row["pending_actions_json"])
                if "pending_actions_json" in keys and row["pending_actions_json"] is not None
                else None
            ),
            pending_sent_tick=int(row["pending_sent_tick"] or 0) if "pending_sent_tick" in keys else 0,
            dispatch_confirmed=int(row["dispatch_confirmed"] or 0) if "dispatch_confirmed" in keys else 0,
            retry_count=int(row["retry_count"] or 0) if "retry_count" in keys else 0,
            next_retry_tick=int(row["next_retry_tick"] or 0) if "next_retry_tick" in keys else 0,
            transit_id=str(row["transit_id"]) if row["transit_id"] is not None else None,
            last_packet_epoch=int(row["last_packet_epoch"]),
            last_packet_seq=int(row["last_packet_seq"]),
            last_tick=int(row["last_tick"]),
            last_reason=str(row["last_reason"]),
            metadata=json.loads(str(row["metadata_json"] or "{}")),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def create_mission(
        self,
        mission_id: str,
        *,
        assembly_id: str = "asm_starter_lifter_1",
        destination_node: str = "leo_return",
        spaceport_id: str = "earth_cape_canaveral",
        target_inc_deg: Optional[float] = None,
        kit_id: Optional[str] = None,
        requires_pad_build: bool = False,
        program_name: str = "ascent_v1",
        metadata: Optional[Mapping[str, Any]] = None,
        origin_node: Optional[str] = None,
        kits: Optional[Sequence[str]] = None,
        cargo: Optional[Mapping[str, float]] = None,
        target_body: Optional[str] = None,
        target_lat_deg: Optional[float] = None,
        target_lon_deg: Optional[float] = None,
        transfer_mode: Optional[str] = None,
        entry_fpa_deg: Optional[float] = None,
    ) -> MissionRecord:
        """Create or return an existing persisted mission workflow (idempotent across restarts)."""
        now = _utc_now_iso()
        if target_inc_deg is None:
            shell = EARTH_ORBITAL_SHELLS.get(destination_node)
            resolved_inc = (
                float(shell.inclination_deg)
                if shell is not None
                else float(EARTH_ORBITAL_SHELLS["leo_return"].inclination_deg)
            )
        else:
            resolved_inc = float(target_inc_deg)

        merged_meta: Dict[str, Any] = dict(metadata or {})
        if origin_node is not None:
            merged_meta["origin_node"] = str(origin_node)
        if kits is not None:
            merged_meta["kits"] = [str(k) for k in kits]
        if cargo is not None:
            merged_meta["cargo"] = {str(k): float(v) for k, v in cargo.items()}
        if target_body is not None:
            merged_meta["target_body"] = str(target_body)
        if target_lat_deg is not None:
            merged_meta["target_lat_deg"] = float(target_lat_deg)
        if target_lon_deg is not None:
            merged_meta["target_lon_deg"] = float(target_lon_deg)
        if transfer_mode is not None:
            merged_meta["transfer_mode"] = str(transfer_mode)
        if entry_fpa_deg is not None:
            merged_meta["entry_fpa_deg"] = float(entry_fpa_deg)

        meta_json = json.dumps(merged_meta, sort_keys=True)
        with self._lock:
            existing = self.get_mission(mission_id)
            if existing is not None:
                return existing
            with self._tx():
                self._conn.execute(
                    """INSERT INTO mission_workflows (
                        mission_id, state, assembly_id, destination_node, spaceport_id,
                        target_inc_deg, kit_id, requires_pad_build, program_name,
                        metadata_json, created_at, updated_at
                    ) VALUES (?, 'PLANNED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        mission_id,
                        assembly_id,
                        destination_node,
                        spaceport_id,
                        resolved_inc,
                        kit_id,
                        1 if requires_pad_build else 0,
                        program_name,
                        meta_json,
                        now,
                        now,
                    ),
                )
            rec = self.get_mission(mission_id)
            assert rec is not None
            return rec

    def get_mission(self, mission_id: str) -> Optional[MissionRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mission_workflows WHERE mission_id = ?", (mission_id,)
            ).fetchone()
            return self._row_to_record(row) if row is not None else None

    def list_missions(self) -> List[MissionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM mission_workflows ORDER BY created_at ASC, mission_id ASC"
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def begin_step_dispatch(
        self,
        mission_id: str,
        step_name: str,
        idempotency_key: str,
        actions: Sequence[Mapping[str, Any]],
        *,
        tick: int = 0,
        reason: str = "",
    ) -> MissionRecord:
        """Write-ahead persist pending dispatch payload BEFORE sending HTTP POST."""
        now = _utc_now_iso()
        actions_json = json.dumps(
            [dict(a) for a in actions], sort_keys=True, separators=(",", ":")
        )
        with self._lock:
            rec = self.get_mission(mission_id)
            if rec is None:
                raise KeyError(f"Unknown mission_id: {mission_id}")
            with self._tx():
                self._conn.execute(
                    """UPDATE mission_workflows
                       SET pending_step = ?,
                           pending_idempotency_key = ?,
                           pending_actions_json = ?,
                           pending_sent_tick = ?,
                           dispatch_confirmed = 0,
                           last_tick = MAX(last_tick, ?),
                           last_reason = ?,
                           updated_at = ?
                       WHERE mission_id = ?""",
                    (
                        step_name,
                        idempotency_key,
                        actions_json,
                        int(tick),
                        int(tick),
                        reason or f"dispatching:{step_name}",
                        now,
                        mission_id,
                    ),
                )
            updated = self.get_mission(mission_id)
            assert updated is not None
            return updated

    def confirm_step_dispatch(
        self,
        mission_id: str,
        idempotency_key: str,
        *,
        tick: int = 0,
        reason: str = "",
    ) -> MissionRecord:
        """Mark a write-ahead step dispatch as confirmed (dispatch_confirmed=1) AFTER HTTP 200."""
        now = _utc_now_iso()
        with self._lock:
            rec = self.get_mission(mission_id)
            if rec is None:
                raise KeyError(f"Unknown mission_id: {mission_id}")
            with self._tx():
                self._conn.execute(
                    """UPDATE mission_workflows
                       SET dispatch_confirmed = 1,
                           last_tick = MAX(last_tick, ?),
                           last_reason = CASE WHEN ? != '' THEN ? ELSE last_reason END,
                           updated_at = ?
                       WHERE mission_id = ? AND pending_idempotency_key = ?""",
                    (
                        int(tick),
                        reason,
                        reason,
                        now,
                        mission_id,
                        idempotency_key,
                    ),
                )
            updated = self.get_mission(mission_id)
            assert updated is not None
            return updated

    def mark_step_submitted(
        self,
        mission_id: str,
        step_name: str,
        idempotency_key: str,
        *,
        tick: int = 0,
        reason: str = "",
        actions: Optional[Sequence[Mapping[str, Any]]] = None,
        dispatch_confirmed: int = 1,
    ) -> MissionRecord:
        """Persist a queued step and its deterministic idempotency_key WITHOUT advancing state."""
        now = _utc_now_iso()
        actions_json = (
            json.dumps([dict(a) for a in actions], sort_keys=True, separators=(",", ":"))
            if actions is not None
            else None
        )
        with self._lock:
            rec = self.get_mission(mission_id)
            if rec is None:
                raise KeyError(f"Unknown mission_id: {mission_id}")
            with self._tx():
                self._conn.execute(
                    """UPDATE mission_workflows
                       SET pending_step = ?,
                           pending_idempotency_key = ?,
                           pending_actions_json = COALESCE(?, pending_actions_json),
                           pending_sent_tick = CASE WHEN ? > 0 THEN ? ELSE pending_sent_tick END,
                           dispatch_confirmed = ?,
                           last_tick = MAX(last_tick, ?),
                           last_reason = ?,
                           updated_at = ?
                       WHERE mission_id = ?""",
                    (
                        step_name,
                        idempotency_key,
                        actions_json,
                        int(tick),
                        int(tick),
                        int(dispatch_confirmed),
                        int(tick),
                        reason or f"queued:{step_name}",
                        now,
                        mission_id,
                    ),
                )
            updated = self.get_mission(mission_id)
            assert updated is not None
            return updated

    def record_weather_hold(self, mission_id: str, *, tick: int, clearance: str) -> MissionRecord:
        """Record a safe weather hold note without faking an execution transition."""
        now = _utc_now_iso()
        with self._lock:
            rec = self.get_mission(mission_id)
            if rec is None:
                raise KeyError(f"Unknown mission_id: {mission_id}")
            if rec.state == "VM_UPLOADED":
                with self._tx():
                    self._conn.execute(
                        """UPDATE mission_workflows
                           SET state = 'AWAITING_WEATHER',
                               last_tick = MAX(last_tick, ?),
                               last_reason = ?,
                               updated_at = ?
                           WHERE mission_id = ? AND state = 'VM_UPLOADED'""",
                        (int(tick), f"weather_hold:{clearance}", now, mission_id),
                    )
            elif rec.state == "AWAITING_WEATHER":
                with self._tx():
                    self._conn.execute(
                        """UPDATE mission_workflows
                           SET last_tick = MAX(last_tick, ?),
                               last_reason = ?,
                               updated_at = ?
                           WHERE mission_id = ? AND state = 'AWAITING_WEATHER'""",
                        (int(tick), f"weather_hold:{clearance}", now, mission_id),
                    )
            updated = self.get_mission(mission_id)
            assert updated is not None
            return updated

    def complete_pad_build_if_elapsed(
        self,
        mission_id: str,
        *,
        tick: int,
        min_ticks: int = 12,
    ) -> Optional[MissionTransition]:
        """Complete pad construction if a verified build receipt started it >= 12 ticks ago."""
        now = _utc_now_iso()
        with self._lock:
            rec = self.get_mission(mission_id)
            if rec is None or rec.state != "PLANNED" or not rec.requires_pad_build:
                return None
            started_tick = rec.metadata.get("pad_build_started_tick")
            if started_tick is None:
                return None
            if (int(tick) - int(started_tick)) < int(min_ticks):
                return None

            merged_meta = dict(rec.metadata)
            merged_meta["pad_operational_tick"] = int(tick)
            reason = f"pad_build_elapsed:{int(tick) - int(started_tick)}t"
            with self._tx():
                cur = self._conn.execute(
                    """INSERT OR IGNORE INTO mission_transitions (
                        mission_id, from_state, to_state, packet_kind,
                        stream_epoch, seq, tick, reason, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        rec.mission_id,
                        rec.state,
                        "PAD_BUILD",
                        "action_receipt",
                        rec.last_packet_epoch,
                        rec.last_packet_seq,
                        int(tick),
                        reason,
                        now,
                    ),
                )
                if cur.rowcount == 0:
                    return None
                self._conn.execute(
                    """UPDATE mission_workflows
                       SET state = 'PAD_BUILD',
                           pending_step = NULL,
                           pending_idempotency_key = NULL,
                           pending_actions_json = NULL,
                           pending_sent_tick = 0,
                           dispatch_confirmed = 0,
                           last_tick = MAX(last_tick, ?),
                           last_reason = ?,
                           metadata_json = ?,
                           updated_at = ?
                       WHERE mission_id = ? AND state = 'PLANNED'""",
                    (
                        int(tick),
                        reason,
                        json.dumps(merged_meta, sort_keys=True),
                        now,
                        rec.mission_id,
                    ),
                )
            return MissionTransition(
                mission_id=rec.mission_id,
                from_state=rec.state,
                to_state="PAD_BUILD",
                packet_kind="action_receipt",
                stream_epoch=rec.last_packet_epoch,
                seq=rec.last_packet_seq,
                tick=int(tick),
                reason=reason,
                recorded_at=now,
            )

    def update_assembly_tracking(self, state_or_pulse: Mapping[str, Any]) -> None:
        """Update internal assembly_id -> node/transit mapping from telemetry_pulse or state."""
        raw = state_or_pulse.get("assemblies")
        if raw is None and isinstance(state_or_pulse.get("company"), Mapping):
            raw = state_or_pulse["company"].get("assemblies")
        # Live v18.x telemetry returns a dict keyed by assembly_id; legacy fixtures use lists.
        assemblies = as_entity_list(raw)
        if not assemblies:
            return
        with self._lock:
            for item in assemblies:
                aid = str(item.get("assembly_id") or item.get("id") or "")
                if not aid:
                    continue
                self._assembly_nodes[aid] = {
                    "node_id": item.get("node_id") or item.get("location_node"),
                    "destination_node": item.get("destination_node"),
                    "in_transit": bool(item.get("in_transit", False)),
                    "transit_id": item.get("transit_id"),
                    "state": item.get("state") or item.get("status"),
                }

    def _matches_mission_direct(self, rec: MissionRecord, kind: str, data: Mapping[str, Any]) -> bool:
        asm = str(data.get("assembly_id") or "")
        if asm:
            deployed_asm = str(rec.metadata.get("deployed_assembly_id") or "")
            return asm == rec.assembly_id or (bool(deployed_asm) and asm == deployed_asm)

        cmd_id = str(data.get("command_id") or "")
        if cmd_id and rec.metadata.get("command_id") and str(rec.metadata["command_id"]) == cmd_id:
            return True

        summary = str(data.get("summary", ""))
        msg = str(data.get("message", ""))
        text_blob = f"{summary} {msg}".lower()

        if _has_token(text_blob, rec.assembly_id):
            return True

        deployed_asm = str(rec.metadata.get("deployed_assembly_id") or "")
        if deployed_asm and _has_token(text_blob, deployed_asm):
            return True

        if rec.transit_id and (
            str(data.get("created_id") or "") == rec.transit_id
            or str(data.get("transit_id") or "") == rec.transit_id
            or _has_token(text_blob, rec.transit_id)
        ):
            return True

        if rec.kit_id and (
            str(data.get("kit_id") or "") == rec.kit_id or _has_token(text_blob, rec.kit_id)
        ):
            return True

        # Match uploaded/bound program IDs or program names only for missions awaiting software
        uploaded_pid = str(rec.metadata.get("uploaded_program_id") or "")
        bound_pid = str(rec.metadata.get("bound_program_id") or "")
        uploaded_site_pid = str(rec.metadata.get("uploaded_site_program_id") or "")
        data_pid = str(data.get("program_id") or data.get("created_id") or "")
        if data_pid and data_pid in {uploaded_pid, bound_pid, uploaded_site_pid} - {""}:
            return True

        if rec.program_name and rec.program_name.lower() in text_blob:
            if rec.state in ("FUELED", "QUEUED_COMMS") or rec.pending_step in ("upload_vm", "bind_vm", "upload_booster_vm", "bind_booster_vm"):
                return True

        if (
            rec.spaceport_id
            and rec.spaceport_id.lower() in text_blob
            and rec.state == "PLANNED"
            and rec.requires_pad_build
        ):
            return True

        node_id = str(data.get("node_id") or "")
        if kind == "assay_discovery" and node_id:
            # Prefer explicit assembly tracking when available, else match active launched/in-transit mission
            asm_info = self._assembly_nodes.get(rec.assembly_id)
            if asm_info is not None and asm_info.get("node_id"):
                return str(asm_info["node_id"]) == node_id and rec.state in ("LAUNCHED", "IN_TRANSIT")
            if node_id == rec.destination_node and rec.state in ("LAUNCHED", "IN_TRANSIT"):
                return True

        return False

    def _matches_mission_fallback(self, rec: MissionRecord, kind: str, data: Mapping[str, Any]) -> bool:
        if str(data.get("assembly_id", "")):
            return False
        if kind not in ("action_receipt", "command_queued") or rec.pending_step is None:
            return False
        if kind == "command_queued":
            return True
        action_kind = str(data.get("action_kind") or "").lower()
        if action_kind == "spot_trade":
            return False
        text_blob = f"{data.get('summary', '')} {data.get('message', '')}".lower()
        ps = rec.pending_step.lower()
        if ps in PRELAUNCH_META_STEPS:
            # Single-action steps: the only outstanding receipt belongs to this step.
            return True
        if ps == "pad_build" and (action_kind == "build_earth_pad" or "pad" in text_blob or "spaceport" in text_blob):
            return True
        if ps == "fuel":
            if "spot_trade" in text_blob and "refuel" not in text_blob and "fueled" not in text_blob:
                return False
            if action_kind == "refuel_assembly" or "refuel" in text_blob or "fueled" in text_blob:
                return True
        if ps in ("upload_vm", "bind_vm") and (
            action_kind in ("upload_flight_software", "bind_flight_software")
            or "software" in text_blob
            or "bound" in text_blob
            or "bind" in text_blob
            or "gnc-" in text_blob
            or "uploaded" in text_blob
        ):
            return True
        if ps in ("upload_site_vm", "bind_site_vm") and (
            action_kind in ("upload_site_autonomy", "bind_site_autonomy")
            or "autonomy" in text_blob
            or "site" in text_blob
        ):
            return True
        if ps == "launch" and (action_kind == "launch_transit" or "launch" in text_blob or "transit" in text_blob):
            return True
        if ps == "deploy_kit" and (action_kind == "deploy_kit" or "deploy" in text_blob or "kit" in text_blob):
            return True
        return False

    def _is_receipt_queued(self, data: Mapping[str, Any], pkt_tick: int) -> bool:
        if data.get("queued") is True or str(data.get("status", "")).lower() == "queued":
            return True
        q_tick = data.get("queued_for_pass_tick")
        e_tick = data.get("execute_tick")
        if q_tick is not None and int(q_tick) > int(pkt_tick):
            return True
        if e_tick is not None and int(e_tick) > int(pkt_tick):
            return True
        if data.get("command_id") and (q_tick is not None or e_tick is not None) and data.get("executed") is not True:
            if (q_tick is not None and int(q_tick) > int(pkt_tick)) or (
                e_tick is not None and int(e_tick) > int(pkt_tick)
            ):
                return True
        return False

    def _compute_next_state(
        self,
        rec: MissionRecord,
        kind: str,
        data: Mapping[str, Any],
        *,
        pkt_tick: int = 0,
    ) -> Optional[Tuple[MissionState, str, Optional[str], Optional[Dict[str, Any]]]]:
        """Determine verified state transition (new_state, reason, new_transit_id, metadata_patch) or None."""
        if rec.state == "FAILED":
            return None

        if kind == "command_queued":
            if rec.state == "DEPLOYED":
                return None
            meta_patch: Dict[str, Any] = {
                "command_id": data.get("command_id"),
                "queued_for_pass_tick": data.get("queued_for_pass_tick"),
                "execute_tick": data.get("execute_tick"),
                "pre_comms_state": rec.metadata.get("pre_comms_state", rec.state)
                if rec.state == "QUEUED_COMMS"
                else rec.state,
                "pre_comms_step": rec.metadata.get("pre_comms_step") or rec.pending_step,
            }
            return (
                "QUEUED_COMMS",
                f"command_queued:{data.get('command_id') or 'dsn'}",
                rec.transit_id,
                meta_patch,
            )

        if kind == "action_receipt":
            ok = bool(data.get("ok", False))
            summary = str(data.get("summary", ""))
            low = summary.lower()
            action_kind = str(data.get("action_kind") or data.get("kind_executed") or "").lower()
            created_id = str(data["created_id"]) if data.get("created_id") else None

            if not ok:
                is_launch_fail = (
                    rec.pending_step == "launch"
                    or rec.metadata.get("pre_comms_step") == "launch"
                    or action_kind == "launch_transit"
                )
                if is_launch_fail:
                    next_retry = int(rec.retry_count) + 1
                    if next_retry >= 5:
                        return (
                            "FAILED",
                            f"launch_receipt_failed_max_retries:{summary[:100]}",
                            rec.transit_id,
                            {"launch_retry_count": next_retry, "last_launch_error": summary[:200]},
                        )
                    # Non-terminal launch rejection: handled as retry-backoff update in apply_verified_packet
                    return None
                return None

            # Queued DSN command inside action_receipt
            if rec.state != "DEPLOYED" and self._is_receipt_queued(data, pkt_tick):
                meta_patch = {
                    "command_id": data.get("command_id"),
                    "queued_for_pass_tick": data.get("queued_for_pass_tick"),
                    "execute_tick": data.get("execute_tick"),
                    "pre_comms_state": rec.metadata.get("pre_comms_state", rec.state)
                    if rec.state == "QUEUED_COMMS"
                    else rec.state,
                    "pre_comms_step": rec.metadata.get("pre_comms_step") or rec.pending_step,
                }
                return (
                    "QUEUED_COMMS",
                    f"receipt_queued_comms:{data.get('command_id') or summary[:80]}",
                    rec.transit_id,
                    meta_patch,
                )

            eff_state: str = rec.state
            eff_step: Optional[str] = rec.pending_step
            if rec.state == "QUEUED_COMMS":
                eff_state = str(rec.metadata.get("pre_comms_state") or rec.state)
                eff_step = rec.metadata.get("pre_comms_step") or rec.pending_step

            # Payload-kit prep and booster VM receipts are metadata-only (never transitions)
            if eff_step in PRELAUNCH_META_STEPS:
                return None

            # Check pad build completion if 12 ticks elapsed or explicit operational flag
            if eff_state == "PLANNED" and rec.requires_pad_build:
                is_pad_receipt = (action_kind == "build_earth_pad") or (
                    not action_kind and ("pad" in low or "spaceport" in low)
                )
                if is_pad_receipt:
                    in_progress = (
                        data.get("operational") is False
                        or data.get("queued") is True
                        or data.get("in_progress") is True
                        or str(data.get("status", "")).lower() in ("building", "queued", "constructing", "in_progress")
                        or any(w in low for w in ("building", "started", "construction", "queued"))
                    )
                    if not in_progress or data.get("operational") is True:
                        return ("PAD_BUILD", f"receipt_pad_build:{summary[:120]}", rec.transit_id, None)
                    # Construction started/queued: handled as metadata update without advancing to PAD_BUILD
                    return None
                if rec.metadata.get("pad_build_started_tick") is not None:
                    if (int(pkt_tick) - int(rec.metadata["pad_build_started_tick"])) >= 12:
                        return ("PAD_BUILD", f"pad_build_elapsed_receipt:{summary[:100]}", rec.transit_id, None)

            # PLANNED (no pad build) or PAD_BUILD -> FUELED (explicitly reject spot_trade)
            if (eff_state == "PLANNED" and not rec.requires_pad_build) or eff_state == "PAD_BUILD":
                is_spot = (action_kind == "spot_trade") or (
                    not action_kind and "spot_trade" in low and "refuel" not in low and "fueled" not in low
                )
                if is_spot:
                    return None
                is_refuel = (action_kind == "refuel_assembly") or ("refuel" in low or "fueled" in low)
                if is_refuel:
                    return ("FUELED", f"receipt_fueled:{summary[:120]}", rec.transit_id, None)
                return None

            # FUELED -> VM_UPLOADED (upload captures created_id WITHOUT transitioning; bind transitions!)
            if eff_state == "FUELED":
                is_bind = (
                    action_kind == "bind_flight_software"
                    or "bind" in low
                    or "bound" in low
                    or bool(data.get("bound_program_id"))
                )
                is_upload = (
                    action_kind == "upload_flight_software"
                    or ("upload" in low and not is_bind)
                )
                if is_upload and not is_bind:
                    # Handled as metadata update (capture created_id into uploaded_program_id & clear pending_step)
                    return None
                if is_bind:
                    bound_id = (
                        data.get("bound_program_id")
                        or data.get("program_id")
                        or rec.metadata.get("uploaded_program_id")
                        or created_id
                    )
                    patch = {"bound_program_id": bound_id} if bound_id else None
                    return ("VM_UPLOADED", f"receipt_vm_bound:{summary[:120]}", rec.transit_id, patch)
                return None

            # VM_UPLOADED / AWAITING_WEATHER -> LAUNCHED
            if eff_state in ("VM_UPLOADED", "AWAITING_WEATHER"):
                is_launch = (action_kind == "launch_transit") or (
                    not action_kind and (eff_step == "launch" or "launched" in low or "launch" in low or "transit" in low)
                )
                if is_launch:
                    return (
                        "LAUNCHED",
                        f"receipt_launched:{summary[:120]}",
                        created_id or str(data.get("transit_id") or "") or rec.transit_id,
                        None,
                    )
                return None

            # ARRIVED -> DEPLOYED
            if eff_state == "ARRIVED":
                is_deploy = (action_kind == "deploy_kit") or (
                    not action_kind and (eff_step == "deploy_kit" or "deploy" in low or "unpacked" in low)
                )
                if is_deploy:
                    patch = {"deployed_assembly_id": created_id} if created_id else None
                    return ("DEPLOYED", f"receipt_kit_deployed:{summary[:120]}", rec.transit_id, patch)
                return None

            return None

        if kind == "flight_playback":
            outcome = str(data.get("outcome", "")).lower()
            diag = str(data.get("diagnostic", outcome))
            to_node = str(data.get("to_node", ""))
            phase = str(data.get("phase", "")).lower()

            # Isolate booster_landing from primary spacecraft/orbital workflow!
            if phase == "booster_landing":
                return None

            if rec.state == "DEPLOYED":
                return None

            meta_patch = {
                "last_flight_id": data.get("id") or data.get("flight_id"),
                "last_flight_outcome": outcome,
                "achieved_apoapsis_m": data.get("achieved_apoapsis_m"),
                "achieved_periapsis_m": data.get("achieved_periapsis_m"),
            }
            if "booster_recovered" in data and data.get("booster_recovered") is not None:
                meta_patch["booster_recovered"] = bool(data.get("booster_recovered"))

            if outcome not in SUCCESS_FLIGHT_OUTCOMES:
                return ("FAILED", f"flight_playback_failed:{outcome}:{diag[:100]}", rec.transit_id, meta_patch)

            if rec.state in ("LAUNCHED", "IN_TRANSIT", "VM_UPLOADED", "AWAITING_WEATHER", "QUEUED_COMMS"):
                if to_node == rec.destination_node or (
                    not to_node
                    and phase in ("ascent", "powered_descent", "atmospheric_reentry", "orbital_docking")
                ):
                    return ("ARRIVED", f"flight_playback_arrived:{diag[:120]}", rec.transit_id, meta_patch)
                if to_node and to_node != rec.destination_node:
                    return ("IN_TRANSIT", f"flight_playback_in_transit:{diag[:120]}", rec.transit_id, meta_patch)
                return ("IN_TRANSIT", f"flight_playback_in_transit:{diag[:120]}", rec.transit_id, meta_patch)
            return None

        if kind == "assay_discovery":
            if rec.state == "DEPLOYED":
                return None
            node_id = str(data.get("node_id", ""))
            meta_patch = {
                "assay_node": node_id,
                "survey_level": data.get("survey_level"),
                "discovered_quirk": data.get("discovered_quirk"),
                "revealed_deposits": data.get("revealed_deposits"),
            }
            if rec.state in ("LAUNCHED", "IN_TRANSIT"):
                return ("ARRIVED", f"assay_discovery_verified:{node_id}", rec.transit_id, meta_patch)
            return None

        if kind == "event":
            cat = str(data.get("category", "")).lower()
            msg = str(data.get("message", ""))
            if cat == "thermal_runaway":
                # Non-terminal alert only (never transitions mission to FAILED)
                return None
            if cat in ("rud", "crash", "vehicle_loss", "destruction") or bool(_RUD_WORD_RE.search(msg)):
                if rec.state == "DEPLOYED":
                    return None
                return ("FAILED", f"event_failure:{cat}:{msg[:100]}", rec.transit_id, {"failure_category": cat})
            if cat in ("pad_operational", "pad_completed") and rec.state == "PLANNED" and rec.requires_pad_build:
                return ("PAD_BUILD", f"event_pad_ready:{msg[:100]}", rec.transit_id, {"pad_operational_tick": pkt_tick})
            if cat in ("transit_arrived", "arrival", "orbit_achieved") and rec.state in ("LAUNCHED", "IN_TRANSIT", "QUEUED_COMMS"):
                return ("ARRIVED", f"event_arrived:{msg[:100]}", rec.transit_id, None)
            if cat in ("kit_deployed", "outpost_active") and rec.state == "ARRIVED":
                return ("DEPLOYED", f"event_deployed:{msg[:100]}", rec.transit_id, None)
            return None

        return None

    def _persist_non_transition_update(
        self,
        rec: MissionRecord,
        *,
        epoch: int,
        seq: int,
        tick: int,
        new_state: Optional[MissionState] = None,
        clear_pending: bool = False,
        retry_count: Optional[int] = None,
        next_retry_tick: Optional[int] = None,
        reason: str = "",
        meta_patch: Optional[Mapping[str, Any]] = None,
    ) -> None:
        now = _utc_now_iso()
        merged_meta = dict(rec.metadata)
        if meta_patch:
            merged_meta.update(meta_patch)
        eff_state = new_state or rec.state
        eff_retry_count = rec.retry_count if retry_count is None else int(retry_count)
        eff_next_retry = rec.next_retry_tick if next_retry_tick is None else int(next_retry_tick)

        with self._tx():
            if clear_pending:
                self._conn.execute(
                    """UPDATE mission_workflows
                       SET state = ?,
                           pending_step = NULL,
                           pending_idempotency_key = NULL,
                           pending_actions_json = NULL,
                           pending_sent_tick = 0,
                           dispatch_confirmed = 0,
                           retry_count = ?,
                           next_retry_tick = ?,
                           last_packet_epoch = ?,
                           last_packet_seq = ?,
                           last_tick = MAX(last_tick, ?),
                           last_reason = CASE WHEN ? != '' THEN ? ELSE last_reason END,
                           metadata_json = ?,
                           updated_at = ?
                       WHERE mission_id = ?""",
                    (
                        eff_state,
                        eff_retry_count,
                        eff_next_retry,
                        epoch,
                        seq,
                        tick,
                        reason,
                        reason,
                        json.dumps(merged_meta, sort_keys=True),
                        now,
                        rec.mission_id,
                    ),
                )
            else:
                self._conn.execute(
                    """UPDATE mission_workflows
                       SET state = ?,
                           retry_count = ?,
                           next_retry_tick = ?,
                           last_packet_epoch = ?,
                           last_packet_seq = ?,
                           last_tick = MAX(last_tick, ?),
                           last_reason = CASE WHEN ? != '' THEN ? ELSE last_reason END,
                           metadata_json = ?,
                           updated_at = ?
                       WHERE mission_id = ?""",
                    (
                        eff_state,
                        eff_retry_count,
                        eff_next_retry,
                        epoch,
                        seq,
                        tick,
                        reason,
                        reason,
                        json.dumps(merged_meta, sort_keys=True),
                        now,
                        rec.mission_id,
                    ),
                )

    def apply_verified_packet(
        self,
        packet: Union[StreamPacket, Mapping[str, Any]],
        *,
        stream_epoch: Optional[int] = None,
    ) -> List[MissionTransition]:
        """Advance matching mission workflows ONLY on verified stream packets (idempotent by (epoch, seq))."""
        if isinstance(packet, StreamPacket):
            kind = packet.kind
            seq = int(packet.seq)
            tick = int(packet.tick)
            epoch = int(packet.stream_epoch if stream_epoch is None else stream_epoch)
            data: Mapping[str, Any] = packet.data if isinstance(packet.data, Mapping) else {}
        else:
            kind = str(packet.get("kind", ""))
            seq = int(packet.get("seq", 0))
            tick = int(packet.get("tick", 0))
            epoch = int(stream_epoch if stream_epoch is not None else packet.get("stream_epoch", 0))
            raw_data = packet.get("data")
            data = raw_data if isinstance(raw_data, Mapping) else packet

        if kind not in VERIFIED_PACKET_KINDS:
            return []

        now = _utc_now_iso()
        applied: List[MissionTransition] = []

        with self._lock:
            missions = self.list_missions()
            direct_matches = [rec for rec in missions if self._matches_mission_direct(rec, kind, data)]
            target_missions = (
                direct_matches
                if direct_matches
                else [rec for rec in missions if self._matches_mission_fallback(rec, kind, data)]
            )
            for rec in target_missions:
                # Deduplicate replay of the exact (stream_epoch, seq)
                if seq > 0 and rec.last_packet_epoch == epoch and seq <= rec.last_packet_seq:
                    continue

                # Handle non-transition metadata/retry/isolation updates cleanly
                if kind == "flight_playback" and str(data.get("phase", "")).lower() == "booster_landing":
                    b_outcome = str(data.get("outcome", "")).lower()
                    self._persist_non_transition_update(
                        rec,
                        epoch=epoch,
                        seq=seq,
                        tick=tick,
                        clear_pending=False,
                        reason=f"booster_landing:{b_outcome}",
                        meta_patch={
                            "booster_recovered": b_outcome in SUCCESS_FLIGHT_OUTCOMES,
                            "booster_outcome": b_outcome,
                            "last_booster_flight_id": data.get("id") or data.get("flight_id"),
                        },
                    )
                    continue

                if kind == "event" and str(data.get("category", "")).lower() == "thermal_runaway":
                    msg = str(data.get("message", ""))
                    self._persist_non_transition_update(
                        rec,
                        epoch=epoch,
                        seq=seq,
                        tick=tick,
                        clear_pending=False,
                        reason=f"alert:thermal_runaway:{msg[:80]}",
                        meta_patch={
                            "last_alert": {
                                "category": "thermal_runaway",
                                "severity": data.get("severity"),
                                "message": msg[:200],
                                "tick": tick,
                            }
                        },
                    )
                    continue

                plan = self._compute_next_state(rec, kind, data, pkt_tick=tick)
                if plan is None:
                    if kind == "action_receipt":
                        ok = bool(data.get("ok", False))
                        summary = str(data.get("summary", ""))
                        low = summary.lower()
                        action_kind = str(data.get("action_kind") or data.get("kind_executed") or "").lower()
                        created_id = str(data["created_id"]) if data.get("created_id") else None

                        if not ok:
                            is_launch_fail = (
                                rec.pending_step == "launch"
                                or rec.metadata.get("pre_comms_step") == "launch"
                                or action_kind == "launch_transit"
                            )
                            if is_launch_fail:
                                new_retry = int(rec.retry_count) + 1
                                backoff = min(16, 2 ** new_retry)
                                nxt_tick = int(tick) + backoff
                                restore_state: Optional[MissionState] = (
                                    rec.metadata.get("pre_comms_state", "VM_UPLOADED")
                                    if rec.state == "QUEUED_COMMS"
                                    else None
                                )
                                self._persist_non_transition_update(
                                    rec,
                                    epoch=epoch,
                                    seq=seq,
                                    tick=tick,
                                    new_state=restore_state,
                                    clear_pending=True,
                                    retry_count=new_retry,
                                    next_retry_tick=nxt_tick,
                                    reason=f"launch_retry_{new_retry}_at_t{nxt_tick}:{summary[:80]}",
                                    meta_patch={
                                        "launch_retry_count": new_retry,
                                        "last_launch_error": summary[:200],
                                    },
                                )
                                continue
                            fail_step = rec.pending_step or rec.metadata.get("pre_comms_step")
                            if fail_step == "register_payload_bp" and (
                                "exist" in low or "duplicate" in low or "already" in low
                            ):
                                self._persist_non_transition_update(
                                    rec,
                                    epoch=epoch,
                                    seq=seq,
                                    tick=tick,
                                    clear_pending=True,
                                    reason=f"payload_bp_already_registered:{summary[:80]}",
                                    meta_patch={"payload_bp_registered": True},
                                )
                                continue
                            if rec.pending_step is not None or rec.state == "QUEUED_COMMS":
                                restore_st: Optional[MissionState] = (
                                    rec.metadata.get("pre_comms_state", rec.state)
                                    if rec.state == "QUEUED_COMMS"
                                    else None
                                )
                                # If bind failed, evict uploaded_program_id so next tick re-uploads cleanly
                                patch_fail: Optional[Dict[str, Any]] = None
                                if rec.pending_step in ("bind_vm", "upload_vm") and (
                                    "not found" in low or "missing" in low or "unknown" in low
                                ):
                                    patch_fail = {"uploaded_program_id": None}
                                if rec.pending_step in BOOSTER_VM_STEPS and (
                                    "not found" in low or "missing" in low or "unknown" in low
                                ):
                                    patch_fail = {"booster_program_id": None}
                                if rec.pending_step in PRELAUNCH_META_STEPS:
                                    fails = int(rec.metadata.get("prelaunch_fail_count", 0) or 0) + 1
                                    patch_fail = dict(patch_fail or {})
                                    patch_fail["prelaunch_fail_count"] = fails
                                    patch_fail["last_prelaunch_error"] = summary[:200]
                                    if rec.pending_step in PAYLOAD_PREP_STEPS and fails >= 3:
                                        if rec.metadata.get("flight_n"):
                                            # Growth flights NEVER fly bare (a bare flight burns ~$210k for $0).
                                            # Back off; the plan stays so the kit build is retried later.
                                            patch_fail["prelaunch_blocked_until_tick"] = int(tick) + 16
                                        else:
                                            # Flight 1 only: fly bare rather than strand the starter rocket.
                                            patch_fail["payload_plan"] = None
                                            patch_fail["payload_mass_t"] = 0.0
                                            patch_fail["payload_abandoned"] = True
                                self._persist_non_transition_update(
                                    rec,
                                    epoch=epoch,
                                    seq=seq,
                                    tick=tick,
                                    new_state=restore_st,
                                    clear_pending=True,
                                    reason=f"receipt_rejected:{summary[:100]}",
                                    meta_patch=patch_fail,
                                )
                            continue

                        # Handle successful non-transition receipts
                        eff_state = (
                            str(rec.metadata.get("pre_comms_state") or rec.state)
                            if rec.state == "QUEUED_COMMS"
                            else rec.state
                        )
                        # 1. Pad build started/queued
                        if eff_state == "PLANNED" and rec.requires_pad_build:
                            is_pad_receipt = (action_kind == "build_earth_pad") or (
                                not action_kind and ("pad" in low or "spaceport" in low)
                            )
                            if is_pad_receipt:
                                self._persist_non_transition_update(
                                    rec,
                                    epoch=epoch,
                                    seq=seq,
                                    tick=tick,
                                    clear_pending=True,
                                    reason=f"pad_build_started_t{tick}",
                                    meta_patch={"pad_build_started_tick": tick},
                                )
                                continue

                        # 1b. Payload-kit prep & booster VM steps (metadata only)
                        eff_step_ok = rec.pending_step or rec.metadata.get("pre_comms_step")
                        if eff_step_ok in PRELAUNCH_META_STEPS:
                            patch_ok: Dict[str, Any] = {}
                            if eff_step_ok == "register_payload_bp":
                                patch_ok = {"payload_bp_registered": True}
                                if created_id:
                                    patch_ok["payload_blueprint_id"] = created_id
                            elif eff_step_ok == "build_payload_kit":
                                plan_meta = rec.metadata.get("payload_plan") or {}
                                label = str(plan_meta.get("label") or rec.kit_id or "")
                                patch_ok = {
                                    "payload_kit_built": True,
                                    "payload_kit_created_id": created_id,
                                    "kits": [label] if label else ([created_id] if created_id else None),
                                }
                            elif eff_step_ok == "upload_booster_vm":
                                pid_b = created_id or str(data.get("program_id") or "") or None
                                patch_ok = {"booster_program_id": pid_b} if pid_b else {}
                            elif eff_step_ok == "bind_booster_vm":
                                patch_ok = {"booster_bound": True}
                            self._persist_non_transition_update(
                                rec,
                                epoch=epoch,
                                seq=seq,
                                tick=tick,
                                new_state=(
                                    rec.metadata.get("pre_comms_state", rec.state)
                                    if rec.state == "QUEUED_COMMS"
                                    else None
                                ),
                                clear_pending=True,
                                reason=f"{eff_step_ok}_ok:{(created_id or summary)[:80]}",
                                meta_patch=patch_ok or None,
                            )
                            continue

                        # 2. upload_flight_software (captures created_id without advancing to VM_UPLOADED)
                        is_bind_flight = (
                            action_kind == "bind_flight_software"
                            or "bind" in low
                            or "bound" in low
                            or bool(data.get("bound_program_id"))
                        )
                        is_upload_flight = action_kind == "upload_flight_software" or (
                            "upload" in low and "site" not in low and not is_bind_flight
                        )
                        if eff_state == "FUELED" and is_upload_flight and not is_bind_flight:
                            pid = created_id or str(data.get("program_id") or "") or None
                            self._persist_non_transition_update(
                                rec,
                                epoch=epoch,
                                seq=seq,
                                tick=tick,
                                clear_pending=True,
                                reason=f"vm_uploaded_id:{pid or 'pending'}",
                                meta_patch={"uploaded_program_id": pid} if pid else None,
                            )
                            continue

                        # 3. upload_site_autonomy / bind_site_autonomy on DEPLOYED
                        if eff_state == "DEPLOYED":
                            is_bind_site = action_kind == "bind_site_autonomy" or (
                                ("bind" in low or "bound" in low) and ("site" in low or "autonomy" in low or rec.pending_step == "bind_site_vm")
                            )
                            is_upload_site = action_kind == "upload_site_autonomy" or (
                                "upload" in low and ("site" in low or "autonomy" in low or rec.pending_step == "upload_site_vm") and not is_bind_site
                            )
                            if is_upload_site:
                                spid = created_id or str(data.get("program_id") or "") or None
                                self._persist_non_transition_update(
                                    rec,
                                    epoch=epoch,
                                    seq=seq,
                                    tick=tick,
                                    clear_pending=True,
                                    reason=f"site_vm_uploaded:{spid or 'pending'}",
                                    meta_patch={"uploaded_site_program_id": spid} if spid else None,
                                )
                                continue
                            if is_bind_site:
                                spid = (
                                    data.get("bound_program_id")
                                    or data.get("program_id")
                                    or rec.metadata.get("uploaded_site_program_id")
                                    or created_id
                                )
                                self._persist_non_transition_update(
                                    rec,
                                    epoch=epoch,
                                    seq=seq,
                                    tick=tick,
                                    clear_pending=True,
                                    reason=f"site_vm_bound:{spid or 'ok'}",
                                    meta_patch={
                                        "site_autonomy_bound": True,
                                        "bound_site_program_id": spid,
                                    },
                                )
                                continue
                    continue

                new_state, reason, new_transit_id, meta_patch = plan
                merged_meta = dict(rec.metadata)
                if meta_patch:
                    merged_meta.update(meta_patch)
                if new_state != "QUEUED_COMMS":
                    merged_meta.pop("pre_comms_state", None)
                    merged_meta.pop("pre_comms_step", None)

                clear_pending_sql = new_state != "QUEUED_COMMS"

                with self._tx():
                    cur = self._conn.execute(
                        """INSERT OR IGNORE INTO mission_transitions (
                            mission_id, from_state, to_state, packet_kind,
                            stream_epoch, seq, tick, reason, recorded_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            rec.mission_id,
                            rec.state,
                            new_state,
                            kind,
                            epoch,
                            seq,
                            tick,
                            reason,
                            now,
                        ),
                    )
                    if cur.rowcount == 0:
                        continue

                    if clear_pending_sql:
                        self._conn.execute(
                            """UPDATE mission_workflows
                               SET state = ?,
                                   pending_step = NULL,
                                   pending_idempotency_key = NULL,
                                   pending_actions_json = NULL,
                                   pending_sent_tick = 0,
                                   dispatch_confirmed = 0,
                                   transit_id = ?,
                                   last_packet_epoch = ?,
                                   last_packet_seq = ?,
                                   last_tick = MAX(last_tick, ?),
                                   last_reason = ?,
                                   metadata_json = ?,
                                   updated_at = ?
                               WHERE mission_id = ?""",
                            (
                                new_state,
                                new_transit_id,
                                epoch,
                                seq,
                                tick,
                                reason,
                                json.dumps(merged_meta, sort_keys=True),
                                now,
                                rec.mission_id,
                            ),
                        )
                    else:
                        self._conn.execute(
                            """UPDATE mission_workflows
                               SET state = ?,
                                   transit_id = ?,
                                   last_packet_epoch = ?,
                                   last_packet_seq = ?,
                                   last_tick = MAX(last_tick, ?),
                                   last_reason = ?,
                                   metadata_json = ?,
                                   updated_at = ?
                               WHERE mission_id = ?""",
                            (
                                new_state,
                                new_transit_id,
                                epoch,
                                seq,
                                tick,
                                reason,
                                json.dumps(merged_meta, sort_keys=True),
                                now,
                                rec.mission_id,
                            ),
                        )

                applied.append(
                    MissionTransition(
                        mission_id=rec.mission_id,
                        from_state=rec.state,
                        to_state=new_state,
                        packet_kind=kind,
                        stream_epoch=epoch,
                        seq=seq,
                        tick=tick,
                        reason=reason,
                        recorded_at=now,
                    )
                )

        return applied

    def get_transitions(self, mission_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        lim = max(1, int(limit))
        with self._lock:
            if mission_id is not None:
                rows = self._conn.execute(
                    """SELECT mission_id, from_state, to_state, packet_kind,
                              stream_epoch, seq, tick, reason, recorded_at
                       FROM mission_transitions
                       WHERE mission_id = ?
                       ORDER BY id DESC LIMIT ?""",
                    (mission_id, lim),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """SELECT mission_id, from_state, to_state, packet_kind,
                              stream_epoch, seq, tick, reason, recorded_at
                       FROM mission_transitions
                       ORDER BY id DESC LIMIT ?""",
                    (lim,),
                ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Read-Only HTTP /status & /health Server (3:00 PM Floor Judge Telemetry)
# ---------------------------------------------------------------------------
class StatusHTTPServer:
    """Thread-safe stdlib HTTP server exposing read-only /health and /status JSON endpoints."""

    def __init__(
        self,
        *,
        host: str = DEFAULT_STATUS_HOST,
        port: int = DEFAULT_STATUS_PORT,
        get_health: Callable[[], Mapping[str, Any]],
        get_status: Callable[[], Mapping[str, Any]],
    ) -> None:
        self.host = str(host)
        self.requested_port = int(port)
        self._get_health = get_health
        self._get_status = get_status
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self.requested_port

    @property
    def base_url(self) -> str:
        display_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        return f"http://{display_host}:{self.port}"

    def start(self) -> None:
        if self._httpd is not None:
            return
        get_health = self._get_health
        get_status = self._get_status

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, code: int, payload: Mapping[str, Any], *, head_only: bool = False) -> None:
                safe = sanitize_telemetry(payload)
                body = json.dumps(
                    safe, sort_keys=True, separators=(",", ":"), allow_nan=False
                ).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                if not head_only:
                    self.wfile.write(body)

            def do_GET(self) -> None:
                self._dispatch(head_only=False)

            def do_HEAD(self) -> None:
                self._dispatch(head_only=True)

            def _dispatch(self, *, head_only: bool) -> None:
                path = urlparse(self.path).path.rstrip("/") or "/"
                try:
                    if path == "/health":
                        data = get_health()
                        code = 200 if data.get("status") == "ok" else 503
                        self._send_json(code, data, head_only=head_only)
                    elif path in ("/status", "/"):
                        self._send_json(200, get_status(), head_only=head_only)
                    else:
                        self._send_json(
                            404,
                            {"error": "not_found", "path": path, "endpoints": ["/health", "/status"]},
                            head_only=head_only,
                        )
                except Exception as exc:
                    self._send_json(
                        500,
                        {"error": "status_handler_error", "detail": sanitize_telemetry(str(exc))},
                        head_only=head_only,
                    )

            def do_POST(self) -> None:
                self._send_json(405, {"error": "method_not_allowed", "detail": "Status server is strictly read-only."})

            def do_PUT(self) -> None:
                self._send_json(405, {"error": "method_not_allowed", "detail": "Status server is strictly read-only."})

            def do_DELETE(self) -> None:
                self._send_json(405, {"error": "method_not_allowed", "detail": "Status server is strictly read-only."})

        class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._httpd = _ReusableThreadingHTTPServer((self.host, self.requested_port), _Handler)
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="spacerace-status-http",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


# ---------------------------------------------------------------------------
# SpaceRaceDaemon (Event-Driven Control Loop + WS Ingestor + Async Fable 5.2)
# ---------------------------------------------------------------------------
@dataclass
class DaemonConfig:
    api_url: str = ""
    api_token: str = ""
    db_path: str = "spacerace.sqlite"
    status_host: str = DEFAULT_STATUS_HOST
    status_port: int = DEFAULT_STATUS_PORT
    control_interval_s: float = DEFAULT_CONTROL_INTERVAL_S
    fable_interval_s: float = DEFAULT_STRATEGIST_INTERVAL_S
    dry_run: bool = False
    status_only: bool = False
    enable_http: bool = True
    verify_rk4_seeds: Tuple[int, ...] = (0, 1)
    default_spaceport_id: str = "earth_cape_canaveral"
    default_target_inc_deg: float = EARTH_ORBITAL_SHELLS["leo_return"].inclination_deg
    max_ticks: Optional[int] = None
    gate_password: str = ""
    local_db_path: str = ""
    backup_dir: str = ""
    backup_interval_s: float = DEFAULT_BACKUP_INTERVAL_S
    market_poll_interval_s: float = DEFAULT_MARKET_POLL_INTERVAL_S
    rfp_reeval_interval_s: float = DEFAULT_RFP_REEVAL_INTERVAL_S
    ack_timeout_ticks: int = DEFAULT_ACK_TIMEOUT_TICKS
    emit_logs: bool = True
    # Flight 1 carries a packed revenue kit (beamed-energy satellite) instead of flying empty.
    flight1_payload: bool = True
    # Optional override of the Flight-1 destination shell (e.g. "sso_polar", "leo_return").
    payload_destination: str = ""
    payload_max_t: float = MAX_REUSABLE_PAYLOAD_T
    # Growth loop: after Flight 1, keep building launchers (recovered-booster discount) and flying
    # beamed-energy satellites while it pays back before match end.
    growth_enabled: bool = True
    # 2-transmitter bus is auto vacuum_only (needs an orbital shipyard) -> keep the Earth-buildable
    # single-transmitter kit (7.8 t, HITL + live verified).
    growth_payload_max_t: float = MAX_REUSABLE_PAYLOAD_T
    growth_min_cash_usd: float = 750_000.0
    growth_match_end_tick: int = 10_080
    growth_min_ticks_left: int = 600
    growth_max_flights: int = 40


class SpaceRaceDaemon:
    """Standalone Space Race Ground-Segment daemon orchestrating fast control + async Fable 5.2."""

    def __init__(
        self,
        config: Optional[DaemonConfig] = None,
        *,
        client: Optional[SpaceRaceClient] = None,
        store: Optional[SpaceRaceStore] = None,
        state_machine: Optional[MissionStateMachine] = None,
        strategist: Optional[FableStrategist] = None,
        grader: Optional[OutcomeGrader] = None,
        workflow_runner: Optional[DynamicWorkflowRunner] = None,
    ) -> None:
        self.config = config if config is not None else DaemonConfig()

        raw_backup_dir = self.config.backup_dir or os.environ.get("SPACERACE_BACKUP_DIR", "")
        raw_local_db = self.config.local_db_path or os.environ.get("SPACERACE_LOCAL_DB_PATH", "")
        self._backup_dir: Optional[Path] = Path(raw_backup_dir) if raw_backup_dir else None
        self._backup_file_path: Optional[Path] = (
            (self._backup_dir / "spacerace.sqlite") if self._backup_dir is not None else None
        )

        # Resolve active SQLite path (local SSD when SPACERACE_LOCAL_DB_PATH is configured)
        if store is not None:
            active_db_path = store.db_path
        elif raw_local_db and self.config.db_path != ":memory:":
            active_db_path = raw_local_db
        else:
            active_db_path = self.config.db_path

        # Restore latest valid backup onto local SSD on startup when backup_dir is enabled
        if (
            store is None
            and not self.config.status_only
            and self._backup_dir is not None
            and active_db_path != ":memory:"
            and not active_db_path.startswith("file:")
        ):
            self._restore_latest_backup(Path(active_db_path))

        self.store = store if store is not None else SpaceRaceStore(active_db_path)
        if state_machine is not None:
            self.state_machine = state_machine
        else:
            # Share ONE SQLite connection + RLock with SpaceRaceStore
            self.state_machine = MissionStateMachine(
                self.store.db_path,
                conn=self.store._conn,
                lock=self.store._lock,
            )

        self.grader = grader if grader is not None else OutcomeGrader()
        self.workflow_runner = (
            workflow_runner if workflow_runner is not None else DynamicWorkflowRunner()
        )
        self.strategist = (
            strategist
            if strategist is not None
            else FableStrategist(
                interval_s=self.config.fable_interval_s,
                # Fable 5.2 turns routinely exceed 45 s (live: first call timed out); the call is async.
                timeout_s=float(os.environ.get("FABLE_TIMEOUT_S", "240")),
                max_session_cost_usd=float(os.environ.get("FABLE_SESSION_USD", "25.0")),
                grader=self.grader,
                workflow_runner=self.workflow_runner,
            )
        )
        self.client: Optional[SpaceRaceClient] = client
        if self.client is None and self.config.api_url and self.config.api_token and not self.config.status_only:
            gate_pw = self.config.gate_password or os.environ.get("SPACERACE_GATE_PASSWORD") or None
            self.client = SpaceRaceClient(
                base_url=self.config.api_url,
                token=self.config.api_token,
                source="daemon",
                gate_password=gate_pw,
            )
        self.ingestor: Optional[StreamIngestor] = (
            StreamIngestor(self.client, self.store) if self.client is not None else None
        )

        self._started_monotonic = time.monotonic()
        self._started_at = _utc_now_iso()
        self._stop_event = asyncio.Event()
        self._packet_event = asyncio.Event()
        self._status_server: Optional[StatusHTTPServer] = None
        self._hitl_semaphore = asyncio.Semaphore(2)

        # Ingestor supervision state for /health
        self._ingestor_started: bool = False
        self._ingestor_alive: bool = True
        self._last_ingestor_error: Optional[str] = None
        self._last_comms_tick: Optional[int] = None

        # Cached catalog / astrodynamics / economics / VM / RFP state
        self.catalog: Dict[str, Any] = {}
        self._last_telemetry: Dict[str, Any] = {}
        self.parsed_catalog: Optional[SpaceRaceCatalog] = None
        self.spaceports: Dict[str, Spaceport] = {}
        self.company_id: Optional[str] = None
        self.home_spaceport_id: str = self.config.default_spaceport_id
        self.latest_nev: Dict[str, Any] = {}
        self.latest_opportunities: List[Dict[str, Any]] = []
        self.verified_programs: Dict[str, Dict[str, Any]] = {}
        self._uploaded_program_ids: Dict[Tuple[str, str], str] = {}
        self._uploaded_site_program_ids: Dict[Tuple[str, str], str] = {}
        self._pending_market_orders: List[Dict[str, Any]] = []
        self.priority_missions: List[str] = []
        self._last_rfp_trigger_key: Optional[Tuple[int, frozenset[str]]] = None
        self._last_rfp_ids: Optional[frozenset[str]] = None
        self._last_rfp_trigger_mono: float = 0.0

        # Live operational metrics exposed on /status
        self.metrics: Dict[str, Any] = {
            "ticks_executed": 0,
            "packets_ingested": 0,
            "transitions_applied": 0,
            "actions_submitted": 0,
            "actions_dry_run": 0,
            "directives_applied": 0,
            "vm_verifications_passed": 0,
            "vm_verifications_failed": 0,
            "market_polls_completed": 0,
            "backups_completed": 0,
            "ingestor_restarts": 0,
            "last_tick_ms": 0.0,
            "errors_count": 0,
            "last_error": None,
        }
        self._submitted_dry_run_batches: List[Dict[str, Any]] = []

    def _log_json(self, event: str, *, level: str = "INFO", **fields: Any) -> None:
        if not self.config.emit_logs:
            return
        payload = sanitize_telemetry(
            {
                "ts": _utc_now_iso(),
                "level": level,
                "service": "spacerace-daemon",
                "event": event,
                **fields,
            }
        )
        try:
            line = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
            print(line, file=sys.stdout, flush=True)
        except Exception:
            pass

    def _restore_latest_backup(self, target_db: Path) -> bool:
        if self._backup_dir is None or not self._backup_dir.is_dir():
            return False
        # Persistent local disk: never clobber a newer live DB with an older backup.
        if target_db.is_file() and target_db.stat().st_size > 0:
            newest_backup = max(
                (p.stat().st_mtime for p in self._backup_dir.iterdir() if p.is_file()), default=0.0
            )
            if newest_backup <= target_db.stat().st_mtime:
                self._log_json("backup_restore_skipped", reason="live_db_newer", target=str(target_db))
                return False
        candidates: List[Path] = []
        primary = self._backup_dir / "spacerace.sqlite"
        if primary.is_file() and primary.stat().st_size > 0:
            candidates.append(primary)
        for p in sorted(self._backup_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file() and p != primary and p.suffix in (".sqlite", ".db", ".bak") and not p.name.startswith("."):
                candidates.append(p)
        for cand in candidates:
            try:
                SpaceRaceStore.restore_from_backup(cand, target_db)
                self._log_json("backup_restored", source=str(cand), target=str(target_db))
                return True
            except Exception as exc:
                self._log_json(
                    "backup_restore_failed",
                    level="WARNING",
                    source=str(cand),
                    detail=str(exc),
                )
        return False

    @property
    def effective_mode(self) -> str:
        if self.config.status_only:
            return "status_only"
        if self.config.dry_run:
            return "dry_run"
        if self.client is None:
            return "standby_missing_credentials"
        return "live"

    @property
    def status_server(self) -> Optional[StatusHTTPServer]:
        return self._status_server

    def _default_spaceport(self) -> Spaceport:
        if self.home_spaceport_id in self.spaceports:
            return self.spaceports[self.home_spaceport_id]
        return Spaceport(
            id=self.home_spaceport_id,
            name="Cape Canaveral",
            lat_deg=28.57,
            lon_deg=-80.65,
            min_azimuth_deg=35.0,
            max_azimuth_deg=120.0,
        )

    def _get_state_snapshot(self) -> Dict[str, Any]:
        if hasattr(self.store, "get_merged_company_state") and callable(self.store.get_merged_company_state):
            st = self.store.get_merged_company_state()
        else:
            st = self.store.get_latest_state()
        return dict(st) if isinstance(st, Mapping) else {}

    def verify_onboard_program(
        self,
        name: str,
        source: str,
        *,
        mode: Literal["flight", "site"] = "flight",
        phase: FlightPhase = "ascent",
        body_id: str = "earth",
        vehicle_cfg: Optional[Any] = None,
        spaceport: Optional[Union[Spaceport, Mapping[str, Any]]] = None,
        launch_azimuth_deg: Optional[float] = None,
        target_alt_m: Optional[float] = None,
        payload_mass_t: float = 0.0,
        weather_override: bool = False,
        booster_source: Optional[str] = None,
        scenario_cfg: Any = "lunar_night",
    ) -> Tuple[bool, Dict[str, Any]]:
        """Run local vm_linter + 0.5 s rk4_twin / site autonomy verification at $0 HITL cost."""
        lint_res = lint_vm_source(source, mode=mode)
        if not lint_res.ok:
            self.metrics["vm_verifications_failed"] += 1
            info = {"name": name, "mode": mode, "ok": False, "errors": list(lint_res.errors)}
            self.verified_programs[name] = info
            return False, info

        if mode == "flight":
            seeds = self.config.verify_rk4_seeds or (0,)
            sp: Spaceport
            if isinstance(spaceport, Spaceport):
                sp = spaceport
            elif isinstance(spaceport, Mapping):
                sp = Spaceport.from_dict(spaceport)
            else:
                sp = self._default_spaceport()

            eff_lat = sp.lat_deg if body_id == "earth" else 0.0
            eff_elev = sp.elevation_m if body_id == "earth" else 0.0
            if launch_azimuth_deg is not None:
                eff_az = float(launch_azimuth_deg)
            elif body_id == "earth":
                eff_az = compute_launch_azimuth(sp, self.config.default_target_inc_deg).launch_azimuth_deg
            else:
                eff_az = 90.0

            eff_cfg = (
                vehicle_cfg
                if vehicle_cfg is not None
                else (LUNAR_LANDER_CFG if (body_id != "earth" or phase == "powered_descent") else STARTER_LIFTER_MK1_CFG)
            )

            sim_results = [
                simulate_flight_rk4(
                    source,
                    eff_cfg,
                    phase=phase,
                    body_id=body_id,
                    lat_deg=eff_lat,
                    elevation_m=eff_elev,
                    launch_azimuth_deg=eff_az,
                    target_alt_m=target_alt_m,
                    payload_mass_t=float(payload_mass_t),
                    weather_override=bool(weather_override),
                    dispersion_seed=s,
                    booster_source=booster_source,
                )
                for s in seeds
            ]
            ok = all(
                r.success and (r.booster_result.success if r.booster_result is not None else True)
                for r in sim_results
            )
            info = {
                "name": name,
                "mode": mode,
                "phase": phase,
                "body_id": body_id,
                "source_hash": _source_digest(source),
                "ok": ok,
                "source_bytes": lint_res.source_bytes,
                "estimated_ops": lint_res.estimated_ops,
                "seeds_tested": len(seeds),
                "outcomes": [r.outcome for r in sim_results],
                "booster_outcomes": [
                    r.booster_result.outcome if r.booster_result is not None else None
                    for r in sim_results
                ],
                "max_q_pa": max((r.max_q_pa for r in sim_results), default=0.0),
                "target_alt_m": target_alt_m,
                "payload_mass_t": float(payload_mass_t),
                "launch_azimuth_deg": round(eff_az, 3),
            }
        else:
            s_res = simulate_site_autonomy(source, scenario_cfg, seed=0)
            ok = bool(s_res.survived)
            info = {
                "name": name,
                "mode": mode,
                "source_hash": _source_digest(source),
                "ok": ok,
                "source_bytes": lint_res.source_bytes,
                "estimated_ops": lint_res.estimated_ops,
                "outcome": s_res.outcome,
                "final_health": s_res.final_health,
                "max_bus_temp_k": s_res.max_bus_temp_k,
            }

        if ok:
            self.metrics["vm_verifications_passed"] += 1
        else:
            self.metrics["vm_verifications_failed"] += 1
        self.verified_programs[name] = info
        return ok, info

    def evaluate_payload_mass_budget(
        self,
        *,
        vehicle_dry_mass_t: float = 0.0,
        payload_mass_t: float = 0.0,
        cargo: Optional[Mapping[str, float]] = None,
        kits: Optional[Sequence[Any]] = None,
    ) -> Dict[str, Any]:
        """Track 16 t expendable / 10 t reusable payload & dry-mass envelope."""
        cargo_t = sum(max(0.0, float(v)) for v in (cargo or {}).values())
        kits_t = 0.0
        for item in kits or ():
            if isinstance(item, Mapping):
                kits_t += max(0.0, float(item.get("mass_t", 0.0) or 0.0))
            elif isinstance(item, str) and self.parsed_catalog is not None:
                mod = self.parsed_catalog.get_module(item)
                if mod is not None:
                    kits_t += max(0.0, mod.mass_t)
        total_payload = float(payload_mass_t) + cargo_t + kits_t
        reusable_ok = total_payload <= MAX_REUSABLE_PAYLOAD_T
        expendable_ok = total_payload <= MAX_EXPENDABLE_PAYLOAD_T
        return {
            "vehicle_dry_mass_t": round(float(vehicle_dry_mass_t), 3),
            "payload_mass_t": round(float(payload_mass_t), 3),
            "cargo_mass_t": round(cargo_t, 3),
            "kits_mass_t": round(kits_t, 3),
            "total_payload_t": round(total_payload, 3),
            "max_reusable_payload_t": MAX_REUSABLE_PAYLOAD_T,
            "max_expendable_payload_t": MAX_EXPENDABLE_PAYLOAD_T,
            "reusable_feasible": reusable_ok,
            "expendable_feasible": expendable_ok,
            "recommended_mode": "reusable" if reusable_ok else ("expendable" if expendable_ok else "overweight"),
        }

    async def run_hitl_flight_test(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Execute a $2,000 HITL flight test-stand run guarded by Semaphore(2)."""
        if self.config.dry_run or self.client is None:
            return {"ok": False, "dry_run": True, "blocked": "mutating_test_stand_post_blocked_in_dry_run"}
        async with self._hitl_semaphore:
            return await self.client.run_flight_test_stand(payload)

    async def run_hitl_autonomy_test(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """Execute a $750 HITL autonomy test-stand run guarded by Semaphore(2)."""
        if self.config.dry_run or self.client is None:
            return {"ok": False, "dry_run": True, "blocked": "mutating_test_stand_post_blocked_in_dry_run"}
        async with self._hitl_semaphore:
            return await self.client.run_autonomy_test_stand(payload)

    def compute_mission_launch_params(
        self,
        mission: MissionRecord,
        *,
        depart_elements: Optional[Mapping[str, Any]] = None,
        arrive_elements: Optional[Mapping[str, Any]] = None,
        current_tick: int = 0,
    ) -> Dict[str, Any]:
        """Compute explicit launch_azimuth_deg (Earth surface) or tof_hours (orbital/inter-body) via astro.py."""
        earth_shell_targets = set(EARTH_ORBITAL_SHELLS.keys()) | {"leo_depot", "leo_eq", "leo_iss", "sso", "gto"}
        origin_node = str(mission.metadata.get("origin_node") or mission.spaceport_id)
        if origin_node.startswith("earth_") and mission.destination_node in earth_shell_targets:
            sp = self.spaceports.get(origin_node) or self._default_spaceport()
            az = compute_launch_azimuth(sp, mission.target_inc_deg)
            return {
                "launch_azimuth_deg": round(float(az.launch_azimuth_deg), 3),
                "v_rot_ms": round(float(az.v_rot_ms), 2),
                "achieved_inc_deg": round(float(az.achieved_inc_deg), 3),
                "corridor_feasible": bool(az.corridor_feasible),
            }

        eff_depart = depart_elements
        eff_arrive = arrive_elements
        if (eff_depart is None or eff_arrive is None) and self.parsed_catalog is not None:
            nodes_map = self.parsed_catalog.to_nodes_map()
            if eff_depart is None:
                eff_depart = nodes_map.get(origin_node)
            if eff_arrive is None:
                dest_key = mission.destination_node or str(mission.metadata.get("target_body") or "")
                eff_arrive = nodes_map.get(dest_key)

        if eff_depart is not None and eff_arrive is not None:
            t_mode = str(mission.metadata.get("transfer_mode") or "lambert")
            tp = compute_transfer_plan(
                eff_depart,
                eff_arrive,
                depart_tick=float(current_tick),
                transfer_mode=t_mode,  # type: ignore[arg-type]
            )
            return {
                "tof_hours": round(float(tp.tof_hours), 3),
                "dv_total_kms": round(float(tp.dv_total_kms), 4),
            }

        sp = self.spaceports.get(mission.spaceport_id) or self._default_spaceport()
        az = compute_launch_azimuth(sp, mission.target_inc_deg)
        return {
            "launch_azimuth_deg": round(float(az.launch_azimuth_deg), 3),
            "corridor_feasible": bool(az.corridor_feasible),
        }

    def design_custom_vehicle_action(
        self,
        *,
        name: str = "sr-reusable-leo-v1",
        payload_mass_t: float = 15.0,
        delta_v_req_ms: float = 9300.0,
    ) -> Dict[str, Any]:
        """Use economics.design_stage_blueprint + validate_action to produce a ready vehicle action."""
        design = design_stage_blueprint(
            payload_mass_t=payload_mass_t,
            delta_v_req_ms=delta_v_req_ms,
            mission_regime="earth_ascent",
            name=name,
            spaceport=self._default_spaceport(),
        )
        act = design.to_action_dict()
        return validate_action(act)

    def estimate_link_status(self, *, range_km: float = 384_400.0, tick: int = 0) -> Dict[str, Any]:
        """Compute Friis link budget status via astro.compute_link_budget."""
        res = compute_link_budget(range_km=range_km, tick=float(tick))
        return {
            "range_km": float(res.range_km),
            "pass_bandwidth_kbps": round(float(res.pass_bandwidth_kbps), 2),
            "one_way_light_time_s": round(float(res.one_way_light_time_s), 4),
            "link_tier": str(res.link_tier),
            "dish_visible": bool(res.dish_visible),
            "solar_conjunction_blackout": bool(res.solar_conjunction_blackout),
        }

    def _select_best_leo_shell(self) -> Tuple[str, float]:
        sp = self._default_spaceport()
        candidates: List[Tuple[Tuple[int, float, int, float], str, float]] = []
        for shell_id in ("leo_return", "leo_equatorial", "leo_freeflyer", "sso_polar"):
            shell = EARTH_ORBITAL_SHELLS[shell_id]
            az = compute_launch_azimuth(sp, shell.inclination_deg)
            rank_key = (
                0 if az.corridor_feasible else 1,
                round(float(az.dv_plane_ms), 6),
                0 if shell.market_hub else 1,
                float(az.effective_dv_cost_ms),
            )
            candidates.append((rank_key, shell_id, float(shell.inclination_deg)))
        candidates.sort(key=lambda x: x[0])
        _, best_id, best_inc = candidates[0]
        return best_id, best_inc

    def _plan_flight1_destination(self, spaceport_id: Optional[str] = None) -> Tuple[str, float, List[Dict[str, Any]]]:
        """Destination shell for Flight 1 (config override > payload-aware ranking > legacy ranking)."""
        override = (self.config.payload_destination or os.environ.get("SPACERACE_PAYLOAD_DESTINATION", "")).strip()
        if override and override in EARTH_ORBITAL_SHELLS:
            return override, float(EARTH_ORBITAL_SHELLS[override].inclination_deg), []
        if self.config.flight1_payload:
            try:
                sp = self.spaceports.get(spaceport_id or "") or self._default_spaceport()
                return select_payload_destination(sp, catalog=self.catalog or None)
            except Exception as exc:  # pragma: no cover - defensive
                self._log_json("payload_destination_fallback", level="WARN", detail=str(exc))
        shell_id, inc = self._select_best_leo_shell()
        return shell_id, inc, []

    def _auto_seed_starter_mission(self, state: Mapping[str, Any]) -> None:
        """Seed Flight 1 for the dry Starter Lifter from telemetry (dict- or list-shaped collections)."""
        comp = state.get("company") if isinstance(state.get("company"), Mapping) else {}
        starter_asm = find_entity(state.get("assemblies"), STARTER_ASSEMBLY_ID) or find_entity(
            comp.get("assemblies"), STARTER_ASSEMBLY_ID
        )
        if starter_asm is None:
            return

        if bool(starter_asm.get("in_transit", False)):
            return
        node_id = str(starter_asm.get("node_id") or "")
        if node_id and not node_id.startswith("earth"):
            # Already flown (spent upper stage lives on in orbit): nothing to seed.
            return
        raw_transits = state.get("transits", comp.get("transits"))
        for tr in as_entity_list(raw_transits):
            if str(tr.get("assembly_id") or "") == STARTER_ASSEMBLY_ID:
                return

        existing = self.state_machine.list_missions()
        if any(m.assembly_id == STARTER_ASSEMBLY_ID for m in existing):
            return

        if state.get("home_spaceport_id"):
            self.home_spaceport_id = str(state["home_spaceport_id"])
        spaceport_id = node_id if node_id.startswith("earth_") else self.home_spaceport_id
        shell_id, target_inc, ranking = self._plan_flight1_destination(spaceport_id)
        metadata: Dict[str, Any] = {}
        kit_id: Optional[str] = None
        if self.config.flight1_payload:
            try:
                plan = build_power_sat_plan(
                    destination_node=shell_id,
                    target_inc_deg=target_inc,
                    catalog=self.catalog or None,
                    max_payload_t=float(self.config.payload_max_t),
                )
                metadata = {"payload_plan": plan.to_metadata(), "payload_mass_t": plan.mass_t}
                kit_id = plan.label
            except Exception as exc:
                self._log_json("payload_plan_skipped", level="WARN", detail=str(exc))
        if ranking:
            metadata["destination_ranking"] = ranking[:4]

        self.state_machine.create_mission(
            f"m-{shell_id}-starter",
            assembly_id=STARTER_ASSEMBLY_ID,
            destination_node=shell_id,
            spaceport_id=spaceport_id,
            target_inc_deg=target_inc,
            kit_id=kit_id,
            metadata=metadata or None,
        )
        self._log_json(
            "auto_seeded_starter_mission",
            assembly_id=STARTER_ASSEMBLY_ID,
            destination_node=shell_id,
            spaceport_id=spaceport_id,
            payload_kit=kit_id,
            payload_mass_t=metadata.get("payload_mass_t"),
        )

    async def bootstrap(self) -> None:
        """Fetch /v1/health, /v1/event, /v1/catalog & /v1/company/whoami, auto-seed, and pre-verify VMs."""
        if self.client is None or self.config.status_only:
            return

        # Non-fatal health & event banner checks
        for probe_name, coro_fn in (
            ("health", getattr(self.client, "get_health", None)),
            ("event", getattr(self.client, "get_event", None)),
        ):
            if callable(coro_fn):
                try:
                    await coro_fn()
                except Exception as exc:
                    self._log_json("bootstrap_probe_skipped", probe=probe_name, detail=str(exc))

        whoami: Dict[str, Any] = {}
        try:
            whoami = dict(await self.client.get_whoami())
            self.company_id = str(whoami.get("company_id", "")) or self.company_id
            if whoami.get("home_spaceport_id"):
                self.home_spaceport_id = str(whoami["home_spaceport_id"])
            self.store.record_company_state(whoami, source="whoami")
            self.state_machine.update_assembly_tracking(whoami)
        except Exception as exc:
            self.metrics["errors_count"] += 1
            self.metrics["last_error"] = sanitize_telemetry(f"bootstrap_whoami:{exc}")

        try:
            cat = await self.client.get_catalog()
            self.catalog = dict(cat)
            self.spaceports = parse_spaceports_from_catalog(cat)
            try:
                self.parsed_catalog = parse_catalog(cat)
            except Exception:
                self.parsed_catalog = None
        except Exception as exc:
            self.metrics["errors_count"] += 1
            self.metrics["last_error"] = sanitize_telemetry(f"bootstrap_catalog:{exc}")

        # whoami does NOT carry assemblies/transits on live v18.x: hydrate once from compact
        # telemetry ($0 within the free compact quota) and seed Flight 1 from it.
        telemetry: Dict[str, Any] = {}
        get_tel = getattr(self.client, "get_company_telemetry", None)
        if callable(get_tel):
            try:
                telemetry = dict(await get_tel(compact=True))
                self._last_telemetry = telemetry
                self.state_machine.update_assembly_tracking(telemetry)
                if hasattr(self.store, "record_company_state"):
                    self.store.record_company_state(telemetry, source="telemetry")
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"bootstrap_telemetry:{exc}")
        if telemetry:
            self._auto_seed_starter_mission(telemetry)
        elif whoami:
            self._auto_seed_starter_mission(whoami)

        # $0 local pre-verification ONLY (upload_flight_software / bind_flight_software stay in _drive_mission)
        sp = self._default_spaceport()
        shell_id, shell_inc = self._select_best_leo_shell()
        shell = EARTH_ORBITAL_SHELLS[shell_id]
        az = compute_launch_azimuth(sp, shell_inc).launch_azimuth_deg

        preverify_jobs = [
            asyncio.to_thread(
                self.verify_onboard_program,
                "starter_leo_ascent",
                STARTER_LEO_ASCENT_SRC,
                mode="flight",
                phase="ascent",
                body_id="earth",
                vehicle_cfg=STARTER_LIFTER_MK1_CFG,
                spaceport=sp,
                launch_azimuth_deg=az,
                target_alt_m=shell.altitude_km * 1000.0,
                booster_source=REUSABLE_BOOSTER_LANDING_SRC,
            ),
            asyncio.to_thread(
                self.verify_onboard_program,
                "reusable_booster_landing",
                REUSABLE_BOOSTER_LANDING_SRC,
                mode="flight",
                phase="booster_landing",
                body_id="earth",
                vehicle_cfg=STARTER_LIFTER_MK1_CFG,
                spaceport=sp,
                launch_azimuth_deg=az,
            ),
            asyncio.to_thread(
                self.verify_onboard_program,
                "vacuum_transfer",
                VACUUM_TRANSFER_SRC,
                mode="flight",
                phase="ascent",
                body_id="moon",
                vehicle_cfg=LUNAR_LANDER_CFG,
            ),
            asyncio.to_thread(
                self.verify_onboard_program,
                "site_autonomy_fdir",
                SITE_AUTONOMY_FDIR_SRC,
                mode="site",
            ),
        ]
        await asyncio.gather(*preverify_jobs, return_exceptions=True)

    def on_stream_packet(self, packet: Union[StreamPacket, Mapping[str, Any]]) -> List[MissionTransition]:
        """Handle one verified stream packet: wake control loop, advance MissionStateMachine, trigger Fable."""
        self.metrics["packets_ingested"] += 1
        self._packet_event.set()

        kind = packet.kind if isinstance(packet, StreamPacket) else str(packet.get("kind", ""))
        data = (
            packet.data
            if isinstance(packet, StreamPacket)
            else (packet.get("data") if isinstance(packet.get("data"), Mapping) else packet)
        )
        epoch = (
            packet.stream_epoch
            if isinstance(packet, StreamPacket)
            else int(packet.get("stream_epoch", 0))
        )

        if kind == "telemetry_pulse" and isinstance(data, Mapping):
            self.state_machine.update_assembly_tracking(data)
            if data.get("assemblies") is not None or data.get("blueprints") is not None:
                merged = dict(self._last_telemetry)
                merged.update(dict(data))
                self._last_telemetry = merged
            if not self.state_machine.list_missions() and self.client is not None and not self.config.status_only:
                self._auto_seed_starter_mission(data)

        transitions = self.state_machine.apply_verified_packet(packet, stream_epoch=epoch)
        self.metrics["transitions_applied"] += len(transitions)
        if kind == "action_receipt" and isinstance(data, Mapping):
            try:
                pkt_tick = packet.tick if isinstance(packet, StreamPacket) else int(packet.get("tick", 0) or 0)
                self._growth_on_receipt(data, int(pkt_tick))
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"growth_receipt:{exc}")

        # Populate reusable uploaded program cache when receipt includes created_id + name/program
        if kind == "action_receipt" and isinstance(data, Mapping) and data.get("ok") and data.get("created_id"):
            cid = str(data["created_id"])
            ak = str(data.get("action_kind") or "").lower()
            pname = str(data.get("name") or "")
            if cid.startswith("gnc-") or ak == "upload_flight_software":
                for rec in self.state_machine.list_missions():
                    if rec.metadata.get("uploaded_program_id") == cid:
                        src_h = str(rec.metadata.get("pending_program_hash") or "")
                        key_name = pname or rec.program_name
                        if key_name and src_h:
                            self._uploaded_program_ids[(key_name, src_h)] = cid
            elif ak == "upload_site_autonomy":
                self._uploaded_site_program_ids[(pname or "site_autonomy_v1", _source_digest(SITE_AUTONOMY_FDIR_SRC))] = cid

        # Trigger async FableStrategist immediately on crash / assay / critical event (0 ms blocking!)
        trigger_kind: Optional[TriggerKind] = None
        if kind == "flight_playback":
            outcome = str(data.get("outcome", "")).lower()
            phase = str(data.get("phase", "")).lower()
            if outcome and outcome not in SUCCESS_FLIGHT_OUTCOMES and phase != "booster_landing":
                trigger_kind = "crash"
        elif kind == "assay_discovery":
            trigger_kind = "assay"
        elif kind == "event":
            cat = str(data.get("category", "")).lower()
            sev = str(data.get("severity", "")).lower()
            if cat in ("thermal_runaway", "rud", "fault", "crash") or sev in ("critical", "error"):
                trigger_kind = "crash"

        if trigger_kind is not None:
            try:
                asyncio.get_running_loop()
                self.strategist.maybe_trigger(
                    self.store,
                    event_kind=trigger_kind,
                    event_payload=dict(data) if isinstance(data, Mapping) else None,
                )
            except RuntimeError:
                pass

        return transitions

    async def _dispatch_batch(
        self,
        actions_list: Sequence[Mapping[str, Any]],
        *,
        mission_id: str,
        step_name: str,
        tick: int,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate every action locally, attach deterministic idempotency_key, and submit (or dry-run)."""
        validated = validate_action_batch(actions_list)
        idem_key = idempotency_key or make_idempotency_key(
            mission_id, step_name, tick, actions=validated
        )
        batch = build_action_batch(validated, idempotency_key=idem_key)

        if self.config.dry_run or self.client is None:
            self.metrics["actions_dry_run"] += len(validated)
            record = {
                "ok": True,
                "dry_run": True,
                "queued": len(validated),
                "deduplicated": False,
                "idempotency_key": idem_key,
                "batch": batch,
            }
            self._submitted_dry_run_batches.append(record)
            return record

        res = await submit_actions(self.client, validated, idempotency_key=idem_key)
        self.metrics["actions_submitted"] += int(res.get("queued", len(validated)))
        return res

    def _select_flight_source_and_phase(self, mission: MissionRecord) -> Tuple[str, FlightPhase, str]:
        origin_node = str(mission.metadata.get("origin_node") or mission.spaceport_id)
        if origin_node.startswith("earth_") and (
            mission.destination_node in EARTH_ORBITAL_SHELLS
            or mission.destination_node in ("leo_depot", "leo_eq", "leo_iss", "sso", "gto", "")
        ):
            return STARTER_LEO_ASCENT_SRC, "ascent", "earth"
        return VACUUM_TRANSFER_SRC, "ascent", "moon"

    def _mission_blueprint(self, mission: MissionRecord) -> Optional[Dict[str, Any]]:
        if not self._last_telemetry:
            return None
        return blueprint_for_assembly(self._last_telemetry, mission.assembly_id)

    def _fuel_actions_for(self, mission: MissionRecord) -> List[Dict[str, Any]]:
        """spot_trade deficit buys + refuel_assembly sized from the assembly's real stage list."""
        trade_node = mission.spaceport_id or "earth"
        blueprint = self._mission_blueprint(mission)
        tel = self._last_telemetry or {}
        comp = tel.get("company") if isinstance(tel.get("company"), Mapping) else {}
        asm = find_entity(tel.get("assemblies"), mission.assembly_id) or find_entity(
            comp.get("assemblies"), mission.assembly_id
        )
        loaded: Dict[str, float] = {}
        if asm is not None:
            for commodity in ("lox", "lch4", "lh2", "rp1", "xenon"):
                val = asm.get(f"fuel_{commodity}_t")
                if isinstance(val, (int, float)):
                    loaded[commodity] = float(val)
        inventory: Dict[str, float] = {}
        inv_root = tel.get("inventories")
        if isinstance(inv_root, Mapping) and isinstance(inv_root.get(trade_node), Mapping):
            for k, v in inv_root[trade_node].items():
                if isinstance(v, (int, float)):
                    inventory[str(k)] = float(v)
        actions = propellant_purchase_plan(
            assembly_id=mission.assembly_id,
            trade_node=trade_node,
            blueprint=blueprint,
            already_loaded_t=loaded,
            # Telemetry inventory can be stale by a tick (live: "need 414.07t, have 414.06t"):
            # always buy the full deficit; leftovers are tiny and reused.
            node_inventory_t=None,
        )
        if not any(a.get("kind") == "refuel_assembly" for a in actions):
            # Telemetry says tanks are already full: still emit a full-load request so the
            # server receipt advances the workflow (refuel clamps to tank capacity).
            actions = propellant_purchase_plan(
                assembly_id=mission.assembly_id, trade_node=trade_node, blueprint=blueprint
            )
        return actions

    def _plan_payload_prep_step(self, mission: MissionRecord) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
        """register_blueprint -> build_assembly(packed) for the planned revenue kit."""
        plan = mission.metadata.get("payload_plan")
        if not isinstance(plan, Mapping):
            return None
        if not mission.metadata.get("payload_bp_registered"):
            return (
                "register_payload_bp",
                [
                    {
                        "kind": "register_blueprint",
                        "name": str(plan["blueprint_name"]),
                        "frame": str(plan["frame"]),
                        "modules": list(plan["modules"]),
                    }
                ],
            )
        if not mission.metadata.get("payload_kit_built"):
            return (
                "build_payload_kit",
                [
                    {
                        "kind": "build_assembly",
                        "blueprint_id": str(mission.metadata.get("payload_blueprint_id") or plan["blueprint_name"]),
                        "node_id": mission.spaceport_id or "earth",
                        "packed": True,
                        "label": str(plan["label"]),
                    }
                ],
            )
        return None

    def _plan_booster_vm_step(self, mission: MissionRecord) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
        """Upload + bind the Stage-1 booster_landing program (required for recovery on live launches)."""
        _, _, body_id = self._select_flight_source_and_phase(mission)
        if body_id != "earth" or mission.metadata.get("booster_bound"):
            return None
        if not blueprint_has_reusable_booster(self._mission_blueprint(mission)):
            return None
        booster_hash = _source_digest(REUSABLE_BOOSTER_LANDING_SRC)
        booster_name = f"{mission.program_name}_booster_{booster_hash[:6]}"
        booster_pid = mission.metadata.get("booster_program_id") or self._uploaded_program_ids.get(
            (booster_name, booster_hash)
        )
        if booster_pid:
            return (
                "bind_booster_vm",
                [
                    {
                        "kind": "bind_flight_software",
                        "assembly_id": mission.assembly_id,
                        "phase": "booster_landing",
                        "program_id": str(booster_pid),
                    }
                ],
            )
        return (
            "upload_booster_vm",
            [
                {
                    "kind": "upload_flight_software",
                    "name": booster_name,
                    "phase": "booster_landing",
                    "source": REUSABLE_BOOSTER_LANDING_SRC,
                }
            ],
        )

    async def _plan_mission_step(
        self,
        mission: MissionRecord,
        *,
        tick: int,
        home_weather: Mapping[str, Any],
    ) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
        """Plan next deterministic action unit (step_name, actions) without submitting HTTP."""
        if mission.state in ("FAILED", "LAUNCHED", "IN_TRANSIT", "QUEUED_COMMS"):
            return None
        if mission.pending_step is not None:
            return None

        clearance = str(home_weather.get("clearance", "unknown")).lower()

        if mission.state == "PLANNED":
            if mission.requires_pad_build:
                if mission.metadata.get("pad_build_started_tick") is not None:
                    return None
                return (
                    "pad_build",
                    [{"kind": "build_earth_pad", "spaceport_id": mission.spaceport_id, "with_ground_dish": True}],
                )
            if int(mission.metadata.get("prelaunch_blocked_until_tick", 0) or 0) > tick:
                return None
            prep = self._plan_payload_prep_step(mission)
            if prep is not None:
                return prep
            return ("fuel", self._fuel_actions_for(mission))

        if mission.state == "PAD_BUILD":
            prep = self._plan_payload_prep_step(mission)
            if prep is not None:
                return prep
            return ("fuel", self._fuel_actions_for(mission))

        if mission.state == "FUELED":
            # Kit still missing (e.g. repaired plan after fueling): build it before any VM/launch step.
            prep = self._plan_payload_prep_step(mission)
            if prep is not None:
                return prep
            booster_step = self._plan_booster_vm_step(mission)
            if booster_step is not None:
                return booster_step
            src, phase, body_id = self._select_flight_source_and_phase(mission)
            src_hash = _source_digest(src)
            unique_prog_name = f"{mission.program_name}_{phase}_{src_hash[:6]}"
            uploaded_id = mission.metadata.get("uploaded_program_id") or self._uploaded_program_ids.get(
                (unique_prog_name, src_hash)
            ) or self._uploaded_program_ids.get((mission.program_name, src_hash))

            if uploaded_id:
                return (
                    "bind_vm",
                    [
                        {
                            "kind": "bind_flight_software",
                            "assembly_id": mission.assembly_id,
                            "phase": phase,
                            "program_id": str(uploaded_id),
                        }
                    ],
                )

            sp = self.spaceports.get(mission.spaceport_id) or self._default_spaceport()
            shell = EARTH_ORBITAL_SHELLS.get(mission.destination_node)
            target_alt_m = shell.altitude_km * 1000.0 if shell is not None else None
            az = (
                compute_launch_azimuth(sp, mission.target_inc_deg).launch_azimuth_deg
                if body_id == "earth"
                else 90.0
            )
            budget = self.evaluate_payload_mass_budget(
                payload_mass_t=float(mission.metadata.get("payload_mass_t", 0.0) or 0.0),
                cargo=mission.metadata.get("cargo"),
                kits=mission.metadata.get("kits"),
            )
            verify_key = f"{mission.program_name}:{mission.destination_node}:{src_hash}"
            if verify_key not in self.verified_programs or not self.verified_programs[verify_key].get("ok"):
                ok, _ = await asyncio.to_thread(
                    self.verify_onboard_program,
                    verify_key,
                    src,
                    mode="flight",
                    phase=phase,
                    body_id=body_id,
                    spaceport=sp,
                    launch_azimuth_deg=az,
                    target_alt_m=target_alt_m,
                    payload_mass_t=float(budget["total_payload_t"]),
                    booster_source=(REUSABLE_BOOSTER_LANDING_SRC if body_id == "earth" else None),
                )
                if not ok:
                    return None

            # Record source hash on mission metadata so receipt populates cache
            if mission.metadata.get("pending_program_hash") != src_hash:
                self.state_machine._persist_non_transition_update(
                    mission,
                    epoch=mission.last_packet_epoch,
                    seq=mission.last_packet_seq,
                    tick=tick,
                    meta_patch={"pending_program_hash": src_hash, "pending_program_name": unique_prog_name},
                )
            return (
                "upload_vm",
                [
                    {
                        "kind": "upload_flight_software",
                        "name": unique_prog_name,
                        "phase": phase,
                        "source": src,
                    }
                ],
            )

        if mission.state in ("VM_UPLOADED", "AWAITING_WEATHER"):
            if tick < mission.next_retry_tick:
                return None
            if mission.metadata.get("payload_plan") and not mission.metadata.get("payload_kit_built"):
                # Never fly Flight 1 empty when a revenue kit is planned but not yet built.
                return None
            if clearance != "clear":
                self.state_machine.record_weather_hold(mission.mission_id, tick=tick, clearance=clearance)
                return None
            launch_params = self.compute_mission_launch_params(mission, current_tick=tick)
            launch_action: Dict[str, Any] = {
                "kind": "launch_transit",
                "assembly_id": mission.assembly_id,
            }
            if (
                mission.metadata.get("target_body") is not None
                and mission.metadata.get("target_lat_deg") is not None
                and mission.metadata.get("target_lon_deg") is not None
            ):
                launch_action["target_body"] = str(mission.metadata["target_body"])
                launch_action["target_lat_deg"] = float(mission.metadata["target_lat_deg"])
                launch_action["target_lon_deg"] = float(mission.metadata["target_lon_deg"])
                if mission.destination_node and ":" not in mission.destination_node:
                    launch_action["destination_node"] = mission.destination_node
            else:
                launch_action["destination_node"] = mission.destination_node

            if "launch_azimuth_deg" in launch_params:
                launch_action["launch_azimuth_deg"] = launch_params["launch_azimuth_deg"]
            elif "tof_hours" in launch_params:
                launch_action["tof_hours"] = launch_params["tof_hours"]

            for opt_k in ("kits", "cargo", "transfer_mode", "entry_fpa_deg"):
                if mission.metadata.get(opt_k) is not None:
                    launch_action[opt_k] = copy.deepcopy(mission.metadata[opt_k])

            return ("launch", [launch_action])

        if mission.state == "ARRIVED" and mission.kit_id:
            if mission.metadata.get("payload_abandoned") or (
                "payload_plan" in mission.metadata and not mission.metadata.get("payload_kit_built")
            ):
                return None  # flew without its kit: nothing to deploy
            return ("deploy_kit", [{"kind": "deploy_kit", "kit_id": mission.kit_id}])

        if mission.state == "DEPLOYED":
            deployed_asm = mission.metadata.get("deployed_assembly_id")
            if deployed_asm and not mission.metadata.get("site_autonomy_bound"):
                site_src = SITE_AUTONOMY_FDIR_SRC
                site_hash = _source_digest(site_src)
                site_name = f"site_fdir_{site_hash[:6]}"
                site_prog_id = mission.metadata.get("uploaded_site_program_id") or self._uploaded_site_program_ids.get(
                    (site_name, site_hash)
                ) or self._uploaded_site_program_ids.get(("site_autonomy_fdir", site_hash))
                if site_prog_id:
                    return (
                        "bind_site_vm",
                        [
                            {
                                "kind": "bind_site_autonomy",
                                "assembly_id": str(deployed_asm),
                                "program_id": str(site_prog_id),
                            }
                        ],
                    )
                verify_site_key = f"site:{site_hash}"
                if verify_site_key not in self.verified_programs or not self.verified_programs[verify_site_key].get("ok"):
                    ok, _ = await asyncio.to_thread(
                        self.verify_onboard_program,
                        verify_site_key,
                        site_src,
                        mode="site",
                    )
                    if not ok:
                        return None
                return (
                    "upload_site_vm",
                    [
                        {
                            "kind": "upload_site_autonomy",
                            "name": site_name,
                            "source": site_src,
                        }
                    ],
                )

        return None

    async def _drive_mission(
        self,
        mission: MissionRecord,
        *,
        tick: int,
        home_weather: Mapping[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Deterministic state-machine step driver with write-ahead persistence."""
        if mission.pending_step is not None:
            if mission.pending_actions_json and mission.pending_idempotency_key:
                needs_retry = (mission.dispatch_confirmed == 0) or (
                    tick > 0
                    and mission.pending_sent_tick > 0
                    and (tick - mission.pending_sent_tick) >= self.config.ack_timeout_ticks
                )
                if needs_retry:
                    pending_acts = json.loads(mission.pending_actions_json)
                    res = await self._dispatch_batch(
                        pending_acts,
                        mission_id=mission.mission_id,
                        step_name=mission.pending_step,
                        tick=tick,
                        idempotency_key=mission.pending_idempotency_key,
                    )
                    self.state_machine.confirm_step_dispatch(
                        mission.mission_id,
                        mission.pending_idempotency_key,
                        tick=tick,
                    )
                    return res
            return None

        planned = await self._plan_mission_step(mission, tick=tick, home_weather=home_weather)
        if planned is None:
            return None
        step_name, actions_to_send = planned
        validated = validate_action_batch(actions_to_send)
        idem_key = make_idempotency_key(mission.mission_id, step_name, tick, actions=validated)
        self.state_machine.begin_step_dispatch(
            mission.mission_id,
            step_name,
            idem_key,
            validated,
            tick=tick,
        )
        res = await self._dispatch_batch(
            validated,
            mission_id=mission.mission_id,
            step_name=step_name,
            tick=tick,
            idempotency_key=idem_key,
        )
        self.state_machine.confirm_step_dispatch(
            mission.mission_id,
            idem_key,
            tick=tick,
        )
        return res

    async def _collect_completed_directives(
        self,
        *,
        tick: int,
        state_snapshot: Mapping[str, Any],
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """Consume completed FableStrategist directives, verify vm_patches & priority_missions, return actions."""
        directives_consumed = 0
        actions_out: List[Dict[str, Any]] = []
        while True:
            directive = self.strategist.poll_latest_directive()
            if directive is None:
                break
            if not directive.verified:
                continue
            if (
                not directive.recommended_actions
                and not directive.vm_patches
                and not directive.priority_missions
            ):
                continue

            if directive.recommended_actions:
                verdict = self.grader.grade_action_batch(
                    directive.recommended_actions,
                    state_snapshot=state_snapshot,
                )
                if verdict.passed:
                    actions_out.extend(dict(a) for a in directive.recommended_actions)

            for patch in directive.vm_patches:
                p_name = str(patch.get("name") or f"fable_patch_{tick}")
                p_mode: Literal["flight", "site"] = "site" if patch.get("mode") == "site" else "flight"
                p_phase: FlightPhase = (
                    patch.get("phase")  # type: ignore[assignment]
                    if patch.get("phase") in ("ascent", "booster_landing", "atmospheric_reentry", "powered_descent", "orbital_docking")
                    else "ascent"
                )
                p_src = str(patch.get("source") or "")
                if not p_src.strip():
                    continue
                v_patch = await asyncio.to_thread(
                    self.grader.grade_vm_script,
                    p_src,
                    mode=p_mode,
                    phase=(p_phase if p_mode == "flight" else None),
                    seeds=(0,),
                )
                if not v_patch.passed:
                    continue
                src_h = _source_digest(p_src)
                u_name = f"{p_name}_{src_h[:6]}"
                if p_mode == "site":
                    if (u_name, src_h) not in self._uploaded_site_program_ids:
                        actions_out.append({"kind": "upload_site_autonomy", "name": u_name, "source": p_src})
                else:
                    if (u_name, src_h) not in self._uploaded_program_ids:
                        actions_out.append(
                            {"kind": "upload_flight_software", "name": u_name, "phase": p_phase, "source": p_src}
                        )

            if directive.priority_missions:
                self.priority_missions = [str(m) for m in directive.priority_missions if m]
                self._schedule_priority_missions(self.priority_missions, state_snapshot)

            directives_consumed += 1
        return directives_consumed, actions_out

    def _schedule_priority_missions(
        self,
        priority_missions: Sequence[str],
        state_snapshot: Mapping[str, Any],
    ) -> None:
        raw_assemblies = state_snapshot.get("assemblies")
        if not isinstance(raw_assemblies, Sequence) or isinstance(raw_assemblies, (str, bytes)):
            return
        assigned_asms = {m.assembly_id for m in self.state_machine.list_missions()}
        idle_asms = [
            str(a.get("assembly_id") or a.get("id") or "")
            for a in raw_assemblies
            if isinstance(a, Mapping)
            and (a.get("assembly_id") or a.get("id"))
            and not bool(a.get("in_transit", False))
            and str(a.get("assembly_id") or a.get("id")) not in assigned_asms
        ]
        if not idle_asms:
            return
        known_nodes = set(EARTH_ORBITAL_SHELLS.keys())
        if self.parsed_catalog is not None:
            known_nodes |= set(self.parsed_catalog.nodes.keys())
        for target in priority_missions:
            if not idle_asms:
                break
            if target in known_nodes:
                asm_id = idle_asms.pop(0)
                self.state_machine.create_mission(
                    f"m-prio-{target}-{asm_id}",
                    assembly_id=asm_id,
                    destination_node=target,
                    spaceport_id=self.home_spaceport_id,
                )

    async def _apply_completed_directives(self, *, tick: int, state_snapshot: Mapping[str, Any]) -> int:
        """Consume any completed async FableStrategist directives (non-blocking) and dispatch verified batches."""
        count, actions_out = await self._collect_completed_directives(tick=tick, state_snapshot=state_snapshot)
        if actions_out:
            try:
                await self._dispatch_batch(
                    actions_out[:MAX_ACTIONS_PER_BATCH],
                    mission_id=f"fable-t{tick}",
                    step_name="fable_directive",
                    tick=tick,
                )
                self.metrics["directives_applied"] += count
            except ActionValidationError as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"directive_invalid:{exc}")
        elif count > 0:
            self.metrics["directives_applied"] += count
        return count

    def _ordered_missions(self) -> List[MissionRecord]:
        missions = self.state_machine.list_missions()
        if not self.priority_missions:
            return missions
        prio_set = {p.lower() for p in self.priority_missions}

        def _rank(m: MissionRecord) -> Tuple[int, str, str]:
            hit = (
                m.mission_id.lower() in prio_set
                or m.destination_node.lower() in prio_set
                or m.assembly_id.lower() in prio_set
                or m.program_name.lower() in prio_set
            )
            return (0 if hit else 1, m.created_at, m.mission_id)

        return sorted(missions, key=_rank)

    # ------------------------------------------------------------------
    # Growth loop (deterministic, persisted in SQLite)
    # ------------------------------------------------------------------
    def _growth_get(self) -> Dict[str, Any]:
        sm = self.state_machine
        with sm._lock:
            sm._conn.execute(
                "CREATE TABLE IF NOT EXISTS growth_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            row = sm._conn.execute("SELECT value FROM growth_state WHERE key = 'growth'").fetchone()
        if not row:
            return {}
        try:
            return dict(json.loads(row[0]))
        except Exception:
            return {}

    def _growth_put(self, state: Mapping[str, Any]) -> None:
        sm = self.state_machine
        with sm._tx():
            sm._conn.execute(
                "CREATE TABLE IF NOT EXISTS growth_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            sm._conn.execute(
                "INSERT INTO growth_state(key, value) VALUES('growth', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps(dict(state), sort_keys=True),),
            )

    def _mission_is_prelaunch(self, m: MissionRecord) -> bool:
        if m.state in PRELAUNCH_STATES:
            return True
        return m.state == "QUEUED_COMMS" and str(m.metadata.get("pre_comms_state") or "") in PRELAUNCH_STATES

    def _growth_should_build(self, tick: int, state: Mapping[str, Any]) -> Tuple[bool, str]:
        if not self.config.growth_enabled or self.config.dry_run or self.client is None:
            return False, "disabled"
        missions = self.state_machine.list_missions()
        if not missions:
            return False, "no_flight1_yet"
        if any(self._mission_is_prelaunch(m) for m in missions):
            return False, "pad_busy"
        g = self._growth_get()
        if g.get("pending_build"):
            return False, "build_pending"
        if int(g.get("flights_seeded", 0)) >= int(self.config.growth_max_flights):
            return False, "max_flights"
        if tick <= 0 or (int(self.config.growth_match_end_tick) - tick) < int(self.config.growth_min_ticks_left):
            return False, "too_late"
        if int(g.get("next_attempt_tick", 0)) > tick:
            return False, "backoff"
        cash = float(state.get("cash_usd", state.get("cash", 0.0)) or 0.0)
        if cash < float(self.config.growth_min_cash_usd):
            return False, "cash"
        return True, "ok"

    async def _growth_step(self, tick: int, state: Mapping[str, Any]) -> bool:
        ok, reason = self._growth_should_build(tick, state)
        self.metrics["growth_last_reason"] = reason
        if not ok:
            g = self._growth_get()
            pend = g.get("pending_build")
            if pend and tick - int(pend.get("sent_tick", tick)) > 3 * int(self.config.ack_timeout_ticks):
                # Lost receipt: clear and retry later (idempotency key prevents double builds per tick).
                g["pending_build"] = None
                g["next_attempt_tick"] = tick + 2
                self._growth_put(g)
                self._log_json("growth_build_timeout", level="WARN", label=pend.get("label"))
            return False
        g = self._growth_get()
        n = int(g.get("flights_seeded", 1)) + 1
        label = f"lifter-{n}"
        spaceport_id = self.home_spaceport_id
        act = validate_action(
            {
                "kind": "build_assembly",
                "blueprint_id": "bp_starter_lifter_mk1",
                "node_id": spaceport_id,
                "label": label,
            }
        )
        idem = make_idempotency_key(f"growth-{n}", "build_launcher", tick, actions=[act])
        g["pending_build"] = {"n": n, "label": label, "sent_tick": tick, "spaceport_id": spaceport_id}
        self._growth_put(g)
        await self._dispatch_batch([act], mission_id=f"growth-{n}", step_name="build_launcher", tick=tick, idempotency_key=idem)
        self._log_json("growth_build_launcher", n=n, label=label, tick=tick)
        return True

    def _growth_on_receipt(self, data: Mapping[str, Any], tick: int) -> None:
        g = self._growth_get()
        pend = g.get("pending_build")
        if not pend:
            return
        label = str(pend.get("label") or "")
        summary = str(data.get("summary") or "")
        created = str(data.get("created_id") or "")
        if not _has_token(summary, label):
            return
        if not data.get("ok"):
            fails = int(g.get("build_failures", 0)) + 1
            g["build_failures"] = fails
            g["pending_build"] = None
            g["next_attempt_tick"] = tick + min(32, 2 ** min(fails, 5))
            g["last_build_error"] = summary[:200]
            self._growth_put(g)
            self._log_json("growth_build_failed", level="WARN", label=label, detail=summary[:200])
            return
        if not created:
            return
        n = int(pend["n"])
        spaceport_id = str(pend.get("spaceport_id") or self.home_spaceport_id)
        shell_id, target_inc, ranking = self._plan_flight1_destination(spaceport_id)
        plan = build_power_sat_plan(
            destination_node=shell_id,
            target_inc_deg=target_inc,
            catalog=self.catalog or None,
            max_payload_t=float(self.config.growth_payload_max_t),
            label=f"power-sat-{n}",
            blueprint_name="sr_power_sat_v1",
        )
        meta: Dict[str, Any] = {"payload_plan": plan.to_metadata(), "payload_mass_t": plan.mass_t, "flight_n": n}
        if ranking:
            meta["destination_ranking"] = ranking[:4]
        for other in self.state_machine.list_missions():
            op = other.metadata.get("payload_plan") or {}
            if op.get("blueprint_name") == plan.blueprint_name and other.metadata.get("payload_bp_registered"):
                meta["payload_bp_registered"] = True
                if other.metadata.get("payload_blueprint_id"):
                    meta["payload_blueprint_id"] = other.metadata["payload_blueprint_id"]
                break
        self.state_machine.create_mission(
            f"m-{shell_id}-f{n}",
            assembly_id=created,
            destination_node=shell_id,
            spaceport_id=spaceport_id,
            target_inc_deg=target_inc,
            kit_id=plan.label,
            metadata=meta,
        )
        g["pending_build"] = None
        g["flights_seeded"] = n
        g["build_failures"] = 0
        self._growth_put(g)
        self._log_json(
            "growth_mission_seeded", n=n, assembly_id=created, destination_node=shell_id,
            payload_t=plan.mass_t, transmitters=plan.notes.get("transmitters"),
        )

    async def tick_once(self) -> Dict[str, Any]:
        """Run one deterministic control loop tick (0 ms LLM blocking, coalesced single batch)."""
        t0 = time.perf_counter()
        dispatched_count = 0
        directives_applied = 0
        tick = 0

        try:
            latest_state = self._get_state_snapshot()
            tick = int(latest_state.get("tick", 0) or 0)
            self.state_machine.update_assembly_tracking(latest_state)
            home_weather = _extract_home_weather(latest_state)

            # 1. Compute live NEV from latest merged company state
            try:
                nev = compute_nev_from_state(latest_state, catalog=self.parsed_catalog)
                self.latest_nev = {
                    "net_economic_value_usd": round(float(nev.net_economic_value_usd), 2),
                    "liquid_cash_usd": round(float(nev.liquid_cash_usd), 2),
                    "credit_debt_usd": round(float(nev.credit_debt_usd), 2),
                    "appraised_off_earth_infrastructure_usd": round(float(nev.appraised_off_earth_infrastructure_usd), 2),
                    "active_fleets_usd": round(float(nev.active_fleets_usd), 2),
                }
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"nev_eval:{exc}")

            # 2. Evaluate latest stored market/RFP opportunities with RFP deduplication
            rfp_snap = self.store.get_latest_market_snapshot("rfps")
            macro_snap = self.store.get_latest_market_snapshot("macro")
            ob_snap = self.store.get_latest_market_snapshot("orderbook")
            if rfp_snap or macro_snap or ob_snap:
                def _snap_data(snap: Any) -> Any:
                    if not isinstance(snap, Mapping):
                        return None
                    return snap.get("data") if "data" in snap else snap.get("payload")

                try:
                    opps = evaluate_market_opportunities(
                        macro_state=_snap_data(macro_snap),
                        orderbook=_snap_data(ob_snap),
                        rfps=_snap_data(rfp_snap),
                        available_cash_usd=float(latest_state.get("cash_usd", latest_state.get("cash", 0.0)) or 0.0),
                        current_tick=tick,
                    )
                    self.latest_opportunities = [
                        {
                            "opportunity_id": o.opportunity_id,
                            "channel": o.channel,
                            "expected_profit_usd": round(float(o.expected_profit_usd), 2),
                            "margin_pct": round(float(o.margin_pct), 4),
                            "action_kind": (
                                o.recommended_action.get("kind")
                                if isinstance(o.recommended_action, Mapping)
                                else None
                            ),
                        }
                        for o in opps[:5]
                    ]
                    positive_rfp_ids = frozenset(
                        str(
                            (o.recommended_action.get("rfp_id") if isinstance(o.recommended_action, Mapping) else None)
                            or o.opportunity_id
                        )
                        for o in opps
                        if o.channel == "rfp" and o.expected_profit_usd > 0
                    )
                    if positive_rfp_ids:
                        rfp_snap_tick = int((rfp_snap or {}).get("tick", tick) or tick)
                        trigger_key = (rfp_snap_tick, positive_rfp_ids)
                        now_mono = time.monotonic()
                        ids_changed = positive_rfp_ids != self._last_rfp_ids
                        snapshot_changed = self._last_rfp_trigger_key != trigger_key
                        reeval_due = (
                            snapshot_changed
                            and (now_mono - self._last_rfp_trigger_mono) >= self.config.rfp_reeval_interval_s
                        )
                        if ids_changed or reeval_due:
                            self._last_rfp_trigger_key = trigger_key
                            self._last_rfp_ids = positive_rfp_ids
                            self._last_rfp_trigger_mono = now_mono
                            self.strategist.maybe_trigger(
                                self.store,
                                event_kind="rfp",
                                event_payload={"rfp_ids": sorted(positive_rfp_ids)},
                            )
                except Exception as exc:
                    self.metrics["errors_count"] += 1
                    self.metrics["last_error"] = sanitize_telemetry(f"econ_eval:{exc}")

            # 3. Recover unconfirmed/timed-out write-ahead dispatches & collect ready mission steps
            ready_mission_units: List[Tuple[MissionRecord, str, List[Dict[str, Any]]]] = []
            for mission in self._ordered_missions():
                try:
                    if mission.state == "PLANNED" and mission.requires_pad_build and mission.metadata.get("pad_build_started_tick") is not None:
                        tr_pad = self.state_machine.complete_pad_build_if_elapsed(mission.mission_id, tick=tick)
                        if tr_pad is not None:
                            self.metrics["transitions_applied"] += 1
                            refreshed = self.state_machine.get_mission(mission.mission_id)
                            if refreshed is not None:
                                mission = refreshed

                    if mission.pending_step is not None:
                        if mission.pending_actions_json and mission.pending_idempotency_key:
                            needs_retry = (mission.dispatch_confirmed == 0) or (
                                tick > 0
                                and mission.pending_sent_tick > 0
                                and (tick - mission.pending_sent_tick) >= self.config.ack_timeout_ticks
                            )
                            if needs_retry:
                                pending_acts = json.loads(mission.pending_actions_json)
                                await self._dispatch_batch(
                                    pending_acts,
                                    mission_id=mission.mission_id,
                                    step_name=mission.pending_step,
                                    tick=tick,
                                    idempotency_key=mission.pending_idempotency_key,
                                )
                                self.state_machine.confirm_step_dispatch(
                                    mission.mission_id,
                                    mission.pending_idempotency_key,
                                    tick=tick,
                                )
                                dispatched_count += 1
                        continue

                    planned = await self._plan_mission_step(mission, tick=tick, home_weather=home_weather)
                    if planned is not None:
                        step_name, actions_list = planned
                        ready_mission_units.append((mission, step_name, actions_list))
                except Exception as exc:
                    self.metrics["errors_count"] += 1
                    self.metrics["last_error"] = sanitize_telemetry(f"mission_drive:{mission.mission_id}:{exc}")

            # 4. Collect completed FableStrategist directives (actions + vm_patches + priority_missions)
            fable_actions: List[Dict[str, Any]] = []
            try:
                directives_applied, fable_actions = await self._collect_completed_directives(
                    tick=tick,
                    state_snapshot=latest_state,
                )
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"directive_collect:{exc}")

            # 5. Coalesce ready mission actions + Fable directive actions + queued market orders into 1 batch (<= 64)
            coalesced_actions: List[Dict[str, Any]] = []
            included_missions: List[Tuple[MissionRecord, str, List[Dict[str, Any]]]] = []
            surface_launches = 0
            resting_orders = 0

            def _can_fit(acts: Sequence[Mapping[str, Any]]) -> bool:
                if len(coalesced_actions) + len(acts) > MAX_ACTIONS_PER_BATCH:
                    return False
                new_l = sum(
                    1 for a in acts if a.get("kind") == "launch_transit" and a.get("launch_azimuth_deg") is not None
                )
                new_o = sum(1 for a in acts if a.get("kind") == "post_market_order")
                return (
                    surface_launches + new_l <= MAX_LAUNCHES_PER_TICK
                    and resting_orders + new_o <= MAX_RESTING_ORDERS
                )

            def _add_unit(acts: Sequence[Mapping[str, Any]]) -> None:
                nonlocal surface_launches, resting_orders
                for a in acts:
                    d = validate_action(a)
                    coalesced_actions.append(d)
                    if d["kind"] == "launch_transit" and d.get("launch_azimuth_deg") is not None:
                        surface_launches += 1
                    elif d["kind"] == "post_market_order":
                        resting_orders += 1

            for m_rec, s_name, m_acts in ready_mission_units:
                try:
                    val_acts = [validate_action(a) for a in m_acts]
                except ActionValidationError as exc:
                    self.metrics["errors_count"] += 1
                    self.metrics["last_error"] = sanitize_telemetry(f"mission_validate:{m_rec.mission_id}:{exc}")
                    continue
                if _can_fit(val_acts):
                    _add_unit(val_acts)
                    included_missions.append((m_rec, s_name, val_acts))

            fable_included = 0
            for f_act in fable_actions:
                try:
                    val_f = validate_action(f_act)
                except ActionValidationError as exc:
                    self.metrics["errors_count"] += 1
                    self.metrics["last_error"] = sanitize_telemetry(f"directive_invalid:{exc}")
                    continue
                if _can_fit([val_f]):
                    _add_unit([val_f])
                    fable_included += 1

            while self._pending_market_orders:
                m_ord = self._pending_market_orders[0]
                try:
                    val_o = validate_action(m_ord)
                except ActionValidationError:
                    self._pending_market_orders.pop(0)
                    continue
                if not _can_fit([val_o]):
                    break
                _add_unit([val_o])
                self._pending_market_orders.pop(0)

            if coalesced_actions:
                if len(included_missions) == 1 and fable_included == 0 and len(coalesced_actions) == len(included_missions[0][2]):
                    batch_mid = included_missions[0][0].mission_id
                    batch_step = included_missions[0][1]
                else:
                    batch_mid = f"tick-{tick}"
                    batch_step = "coalesced"
                idem_key = make_idempotency_key(batch_mid, batch_step, tick, actions=coalesced_actions)

                for m_rec, s_name, m_acts in included_missions:
                    self.state_machine.begin_step_dispatch(
                        m_rec.mission_id,
                        s_name,
                        idem_key,
                        m_acts,
                        tick=tick,
                    )

                await self._dispatch_batch(
                    coalesced_actions,
                    mission_id=batch_mid,
                    step_name=batch_step,
                    tick=tick,
                    idempotency_key=idem_key,
                )
                dispatched_count += 1

                for m_rec, _, _ in included_missions:
                    self.state_machine.confirm_step_dispatch(
                        m_rec.mission_id,
                        idem_key,
                        tick=tick,
                    )

            if directives_applied > 0:
                self.metrics["directives_applied"] += directives_applied

            # 6. Growth loop: queue the next launcher once the pad is free
            try:
                if await self._growth_step(tick, latest_state):
                    dispatched_count += 1
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"growth:{exc}")

            self.strategist.maybe_trigger(self.store, event_kind="periodic")
        except Exception as exc:
            self.metrics["errors_count"] += 1
            self.metrics["last_error"] = sanitize_telemetry(f"tick_once:{exc}")
            self._log_json("tick_error", level="ERROR", tick=tick, detail=str(exc))

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.metrics["ticks_executed"] += 1
        self.metrics["last_tick_ms"] = round(elapsed_ms, 3)
        return {
            "tick": tick,
            "elapsed_ms": round(elapsed_ms, 3),
            "dispatched_count": dispatched_count,
            "directives_applied": directives_applied,
        }

    def health_payload(self) -> Dict[str, Any]:
        """Read-only JSON payload served on GET /health with real SQLite probe & ingestor check."""
        db_ok = False
        epoch, seq = (0, 0)
        db_error: Optional[str] = None
        try:
            with self.store._lock:
                self.store._ensure_open()
                if not self.config.status_only:
                    with self.store._tx():
                        self.store._conn.execute(
                            """CREATE TABLE IF NOT EXISTS _daemon_health_probe (
                                id INTEGER PRIMARY KEY CHECK (id = 1),
                                checked_at TEXT NOT NULL
                            );"""
                        )
                        self.store._conn.execute(
                            "INSERT OR REPLACE INTO _daemon_health_probe (id, checked_at) VALUES (1, ?)",
                            (_utc_now_iso(),),
                        )
                        row = self.store._conn.execute(
                            "SELECT checked_at FROM _daemon_health_probe WHERE id = 1"
                        ).fetchone()
                        db_ok = row is not None
                else:
                    row = self.store._conn.execute("SELECT 1").fetchone()
                    db_ok = row is not None
                epoch, seq = self.store.last_cursor()
        except Exception as exc:
            db_ok = False
            db_error = sanitize_telemetry(str(exc))

        ingestor_ok = True
        if self.ingestor is not None and not self.config.status_only and self._ingestor_started:
            ingestor_ok = bool(self._ingestor_alive)

        healthy = db_ok and ingestor_ok
        payload: Dict[str, Any] = {
            "status": "ok" if healthy else "unhealthy",
            "service": "spacerace-daemon",
            "mode": self.effective_mode,
            "uptime_s": round(time.monotonic() - self._started_monotonic, 2),
            "db_ok": db_ok,
            "ingestor_ok": ingestor_ok,
            "cursor": {"stream_epoch": int(epoch), "seq": int(seq)},
            "dry_run": bool(self.config.dry_run),
            "status_only": bool(self.config.status_only),
        }
        if db_error:
            payload["db_error"] = db_error
        if not ingestor_ok and self._last_ingestor_error:
            payload["ingestor_error"] = self._last_ingestor_error
        return payload

    def status_payload(self) -> Dict[str, Any]:
        """Read-only JSON operations telemetry served on GET /status (never exposes secrets)."""
        epoch, seq = self.store.last_cursor()
        stats = self.store.summary_stats()
        latest_state = self._get_state_snapshot()
        missions = [m.to_dict() for m in self.state_machine.list_missions()]
        transitions = self.state_machine.get_transitions(limit=20)
        return sanitize_telemetry(
            {
                "service": "spacerace-daemon",
                "status": "ok",
                "mode": self.effective_mode,
                "started_at": self._started_at,
                "uptime_s": round(time.monotonic() - self._started_monotonic, 2),
                "cursor": {
                    "stream_epoch": int(epoch),
                    "seq": int(seq),
                    "last_tick": int(stats.get("last_tick", 0) or 0),
                },
                "company": {
                    "company_id": self.company_id or latest_state.get("company_id"),
                    "home_spaceport_id": self.home_spaceport_id,
                    "cash_usd": float(latest_state.get("cash_usd", latest_state.get("cash", 0.0)) or 0.0),
                    "credit_debt": float(latest_state.get("credit_debt", 0.0) or 0.0),
                    "home_weather": _extract_home_weather(latest_state),
                    "nev": self.latest_nev,
                    "top_opportunities": self.latest_opportunities,
                },
                "store_stats": stats,
                "missions": missions,
                "priority_missions": list(self.priority_missions),
                "recent_transitions": transitions,
                "verified_programs": self.verified_programs,
                "fable_strategist": self.strategist.status_snapshot(),
                "ingestor": {
                    "started": self._ingestor_started,
                    "alive": self._ingestor_alive,
                    "last_error": self._last_ingestor_error,
                },
                "metrics": dict(self.metrics),
            }
        )

    def start_http_server(self) -> Optional[StatusHTTPServer]:
        if not self.config.enable_http:
            return None
        if self._status_server is None:
            self._status_server = StatusHTTPServer(
                host=self.config.status_host,
                port=self.config.status_port,
                get_health=self.health_payload,
                get_status=self.status_payload,
            )
            self._status_server.start()
        return self._status_server

    def stop_http_server(self) -> None:
        if self._status_server is not None:
            self._status_server.stop()
            self._status_server = None

    def request_stop(self) -> None:
        self._stop_event.set()
        self._packet_event.set()

    async def _poll_markets_once(self) -> None:
        """Concurrent $0 GET market/comms/leaderboard poller into SpaceRaceStore."""
        if self.client is None or self.config.status_only:
            return

        calls: List[Tuple[str, Any]] = [
            ("rfps", self.client.get_rfps()),
            ("macro", self.client.get_market_macro()),
            ("orderbook", self.client.get_market_orderbook()),
            ("p2p_listings", self.client.get_p2p_listings()),
            ("p2p_contracts", self.client.get_p2p_contracts()),
            ("leaderboard", self.client.get_leaderboard()),
            ("comms", self.client.get_comms(since_tick=self._last_comms_tick)),
        ]
        results = await asyncio.gather(*(c[1] for c in calls), return_exceptions=True)
        for (snap_kind, _), res in zip(calls, results):
            if isinstance(res, BaseException):
                continue
            if isinstance(res, Mapping):
                self.store.record_market_snapshot(snap_kind, res)
                if snap_kind == "comms" and res.get("tick") is not None:
                    self._last_comms_tick = int(res["tick"])
            elif isinstance(res, list):
                self.store.record_market_snapshot(snap_kind, {"items": res})
        self.metrics["market_polls_completed"] += 1

    async def _run_market_poller_loop(self) -> None:
        if self.client is None or self.config.status_only:
            return
        interval = max(2.0, float(self.config.market_poll_interval_s))
        while not self._stop_event.is_set():
            try:
                await self._poll_markets_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"market_poller:{exc}")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                continue

    async def _run_backup_loop(self) -> None:
        if self._backup_file_path is None or self.config.status_only:
            return
        interval = max(
            5.0,
            float(
                self.config.backup_interval_s
                or os.environ.get("SPACERACE_BACKUP_INTERVAL_S", str(DEFAULT_BACKUP_INTERVAL_S))
            ),
        )
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await asyncio.to_thread(self.store.backup_to, self._backup_file_path)
                self.metrics["backups_completed"] += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"backup_loop:{exc}")

    async def _run_ingestor_loop(self) -> None:
        if self.ingestor is None or self.config.status_only:
            return
        self._ingestor_started = True
        backoff_s = 1.0
        while not self._stop_event.is_set():
            self._ingestor_alive = True
            try:
                await self.ingestor.run(
                    stop_event=self._stop_event,
                    on_packet=self.on_stream_packet,
                )
                if self._stop_event.is_set():
                    break
                # Unexpected clean exit while daemon still running -> treat as disconnect & restart
                self._ingestor_alive = False
                self._last_ingestor_error = "ingestor_exited_unexpectedly"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._ingestor_alive = False
                err_txt = sanitize_telemetry(f"ingestor_error:{exc}")
                self._last_ingestor_error = err_txt
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = err_txt
                self._log_json("ingestor_restarting", level="WARNING", detail=err_txt, backoff_s=backoff_s)

            if self._stop_event.is_set():
                break
            self.metrics["ingestor_restarts"] += 1
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff_s)
                break
            except asyncio.TimeoutError:
                pass
            backoff_s = min(30.0, backoff_s * 2.0)

    async def _run_control_loop(self) -> None:
        if self.config.status_only:
            await self._stop_event.wait()
            return
        ticks_done = 0
        while not self._stop_event.is_set():
            self._packet_event.clear()
            try:
                await self.tick_once()
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"control_loop:{exc}")
                self._log_json("control_loop_error", level="ERROR", detail=str(exc))

            ticks_done += 1
            if self.config.max_ticks is not None and ticks_done >= self.config.max_ticks:
                self._stop_event.set()
                break

            stop_wait = asyncio.create_task(self._stop_event.wait())
            pkt_wait = asyncio.create_task(self._packet_event.wait())
            try:
                _, pending = await asyncio.wait(
                    {stop_wait, pkt_wait},
                    timeout=max(0.01, float(self.config.control_interval_s)),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
            except asyncio.CancelledError:
                stop_wait.cancel()
                pkt_wait.cancel()
                raise

    async def run(self) -> Dict[str, Any]:
        """Run the full daemon lifecycle (HTTP /status + WS ingestor + market poller + backup + control loop)."""
        self._stop_event.clear()
        self.start_http_server()
        self._log_json("daemon_starting", mode=self.effective_mode, db_path=self.store.db_path)
        try:
            if not self.config.status_only:
                await self.bootstrap()

            bg_tasks: List[asyncio.Task[None]] = []
            if self.ingestor is not None and not self.config.status_only:
                bg_tasks.append(asyncio.create_task(self._run_ingestor_loop()))
            if self.client is not None and not self.config.status_only and self.config.max_ticks != 1:
                bg_tasks.append(asyncio.create_task(self._run_market_poller_loop()))
            if self._backup_file_path is not None and not self.config.status_only:
                bg_tasks.append(asyncio.create_task(self._run_backup_loop()))

            try:
                await self._run_control_loop()
            finally:
                self._stop_event.set()
                self._packet_event.set()
                for t in bg_tasks:
                    if not t.done():
                        t.cancel()
                if bg_tasks:
                    await asyncio.gather(*bg_tasks, return_exceptions=True)
            return self.status_payload()
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        self.stop_http_server()
        await self.strategist.aclose()
        if self.client is not None:
            await self.client.aclose()
        if self._backup_file_path is not None and not self.config.status_only and not self.store._closed:
            try:
                await asyncio.to_thread(self.store.backup_to, self._backup_file_path)
                self.metrics["backups_completed"] += 1
            except Exception:
                pass
        self.state_machine.close()
        self.store.close()


# ---------------------------------------------------------------------------
# CLI Entrypoint (`uv run python -m swarm_rocket.spacerace.daemon`)
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swarm_rocket.spacerace.daemon",
        description="Space Race Ground-Segment Daemon (event-driven control loop + WS ingestor + Fable 5.2 + /status)",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("SPACERACE_API_URL", ""),
        help="Space Race match server base URL (env: SPACERACE_API_URL)",
    )
    parser.add_argument(
        "--db",
        "--db-path",
        dest="db_path",
        default=os.environ.get("SPACERACE_DB_PATH") or os.environ.get("DB_PATH") or "spacerace.sqlite",
        help="SQLite WAL path for telemetry and mission workflows (env: SPACERACE_DB_PATH / DB_PATH)",
    )
    parser.add_argument(
        "--status-host",
        default=os.environ.get("STATUS_HOST", DEFAULT_STATUS_HOST),
        help="Bind host for read-only /status & /health HTTP server (env: STATUS_HOST)",
    )
    parser.add_argument(
        "--status-port",
        type=int,
        default=int(os.environ.get("STATUS_PORT", str(DEFAULT_STATUS_PORT))),
        help="Bind port for read-only /status & /health HTTP server (env: STATUS_PORT, default 8080)",
    )
    parser.add_argument(
        "--control-interval",
        type=float,
        default=DEFAULT_CONTROL_INTERVAL_S,
        help="Deterministic control-loop max tick interval in seconds (default: 1.0)",
    )
    parser.add_argument(
        "--fable-interval",
        type=float,
        default=DEFAULT_STRATEGIST_INTERVAL_S,
        help="Async Claude Fable 5.2 periodic cadence in seconds (15..60, default: 30.0)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run bootstrap, WS ingestor, local VM/RK4 verification, and /status server without mutating remote API",
    )
    parser.add_argument(
        "--status-only",
        action="store_true",
        help="Serve read-only /status & /health from local SQLite WAL without connecting upstream",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single control tick, emit JSON status to stdout, and exit 0",
    )
    parser.add_argument(
        "--max-ticks",
        type=int,
        default=None,
        help="Stop cleanly after N control ticks (useful for smoke tests)",
    )
    parser.add_argument(
        "--no-http",
        action="store_true",
        help="Disable built-in HTTP /status & /health server",
    )
    parser.add_argument(
        "--no-flight1-payload",
        action="store_true",
        help="Fly Flight 1 without the packed beamed-energy satellite kit (default: carry it).",
    )
    parser.add_argument(
        "--payload-destination",
        default=os.environ.get("SPACERACE_PAYLOAD_DESTINATION", ""),
        help="Override Flight-1 destination shell (e.g. sso_polar, leo_return).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for `uv run python -m swarm_rocket.spacerace.daemon`."""
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    max_ticks = 1 if args.once else args.max_ticks
    cfg = DaemonConfig(
        api_url=str(args.api_url or ""),
        api_token=os.environ.get("SPACERACE_API_TOKEN", ""),
        db_path=str(args.db_path),
        status_host=str(args.status_host),
        status_port=int(args.status_port),
        control_interval_s=float(args.control_interval),
        fable_interval_s=float(args.fable_interval),
        dry_run=bool(args.dry_run),
        status_only=bool(args.status_only),
        enable_http=not bool(args.no_http),
        max_ticks=max_ticks,
        gate_password=os.environ.get("SPACERACE_GATE_PASSWORD", ""),
        local_db_path=os.environ.get("SPACERACE_LOCAL_DB_PATH", ""),
        backup_dir=os.environ.get("SPACERACE_BACKUP_DIR", ""),
        backup_interval_s=float(
            os.environ.get("SPACERACE_BACKUP_INTERVAL_S", str(DEFAULT_BACKUP_INTERVAL_S))
        ),
        emit_logs=not bool(args.once),
        flight1_payload=not bool(args.no_flight1_payload),
        payload_destination=str(args.payload_destination or ""),
    )
    daemon = SpaceRaceDaemon(cfg)

    async def _run_with_signals() -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, daemon.request_stop)
            except (NotImplementedError, RuntimeError):
                pass
        if args.status_only and args.once:
            daemon.start_http_server()
            snap = daemon.status_payload()
            await daemon.aclose()
            return snap
        return await daemon.run()

    summary = asyncio.run(_run_with_signals())
    if args.once:
        print(json.dumps(sanitize_telemetry(summary), sort_keys=True, allow_nan=False))
    return 0


__all__ = [
    "DEFAULT_ACK_TIMEOUT_TICKS",
    "DEFAULT_BACKUP_INTERVAL_S",
    "DEFAULT_CONTROL_INTERVAL_S",
    "DEFAULT_MARKET_POLL_INTERVAL_S",
    "DEFAULT_RFP_REEVAL_INTERVAL_S",
    "DEFAULT_STATUS_HOST",
    "DEFAULT_STATUS_PORT",
    "MAX_EXPENDABLE_PAYLOAD_T",
    "MAX_REUSABLE_PAYLOAD_T",
    "MISSION_STATES",
    "REUSABLE_BOOSTER_LANDING_SRC",
    "SITE_AUTONOMY_FDIR_SRC",
    "STARTER_LEO_ASCENT_SRC",
    "SUCCESS_FLIGHT_OUTCOMES",
    "VACUUM_TRANSFER_SRC",
    "VERIFIED_PACKET_KINDS",
    "DaemonConfig",
    "MissionRecord",
    "MissionState",
    "MissionStateMachine",
    "MissionTransition",
    "SpaceRaceDaemon",
    "StatusHTTPServer",
    "build_arg_parser",
    "build_ascent_script",
    "main",
    "sanitize_telemetry",
]

if __name__ == "__main__":
    raise SystemExit(main())
