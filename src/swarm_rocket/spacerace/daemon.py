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
import copy
import json
import os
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
    ActionValidationError,
    build_action_batch,
    make_idempotency_key,
    submit_actions,
    validate_action,
)
from .astro import (
    EARTH_ORBITAL_SHELLS,
    Spaceport,
    compute_launch_azimuth,
    compute_link_budget,
    compute_transfer_plan,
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
from .ingestor import SpaceRaceStore, StreamIngestor
from .protocol import SpaceRaceClient, StreamPacket, redact_secrets
from .rk4_twin import STARTER_LIFTER_MK1_CFG, simulate_flight_rk4, simulate_site_autonomy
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
    "LAUNCHED",
    "IN_TRANSIT",
    "ARRIVED",
    "DEPLOYED",
    "FAILED",
)

VERIFIED_PACKET_KINDS: frozenset[str] = frozenset(
    {"action_receipt", "flight_playback", "assay_discovery", "event"}
)

DEFAULT_STATUS_HOST: str = "0.0.0.0"
DEFAULT_STATUS_PORT: int = 8080
DEFAULT_CONTROL_INTERVAL_S: float = 1.0

_SECRET_KEY_SUBSTRINGS: Tuple[str, ...] = (
    "secret",
    "api_key",
    "x-api-key",
    "password",
    "authorization",
    "passcode",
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
    if isinstance(obj, str):
        red = redact_secrets(obj)
        # Also redact sk-ant-* / sk-* Anthropic-style keys if accidentally embedded in error strings
        if "sk-ant-" in red or "sk-" in red:
            import re

            red = re.sub(r"sk-[A-Za-z0-9_-]{6,}", "sk-[REDACTED]", red)
        return red
    return obj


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
                -> LAUNCHED -> IN_TRANSIT -> ARRIVED -> DEPLOYED (or FAILED)

    Core durability contract:
    - HTTP 200 on ``POST /v1/company/actions`` only records ``(pending_step, pending_idempotency_key)``
      via ``mark_step_submitted(...)`` and NEVER advances workflow state.
    - State transitions occur ONLY inside ``apply_verified_packet(...)`` when a verified
      stream packet (``action_receipt``, ``flight_playback``, ``assay_discovery``, or ``event``)
      arrives, deduplicated atomically by ``(mission_id, stream_epoch, seq)``.
    - Process crashes (``kill -9``) and restarts recover exact persisted workflow states and
      pending idempotency keys so orders are never duplicated.
    """

    def __init__(self, db_path: Union[str, Path] = "spacerace_ground.db") -> None:
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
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
        self._init_schema()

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

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_record(self, row: sqlite3.Row) -> MissionRecord:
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
    ) -> MissionRecord:
        """Create or return an existing persisted mission workflow (idempotent across restarts)."""
        now = _utc_now_iso()
        if target_inc_deg is None:
            shell = EARTH_ORBITAL_SHELLS.get(destination_node)
            resolved_inc = float(shell.inclination_deg) if shell is not None else float(
                EARTH_ORBITAL_SHELLS["leo_return"].inclination_deg
            )
        else:
            resolved_inc = float(target_inc_deg)
        meta_json = json.dumps(dict(metadata or {}), sort_keys=True)
        with self._lock:
            existing = self.get_mission(mission_id)
            if existing is not None:
                return existing
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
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
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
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

    def mark_step_submitted(
        self,
        mission_id: str,
        step_name: str,
        idempotency_key: str,
        *,
        tick: int = 0,
        reason: str = "",
    ) -> MissionRecord:
        """Persist a queued step and its deterministic idempotency_key WITHOUT advancing state."""
        now = _utc_now_iso()
        with self._lock:
            rec = self.get_mission(mission_id)
            if rec is None:
                raise KeyError(f"Unknown mission_id: {mission_id}")
            self._conn.execute("BEGIN IMMEDIATE;")
            try:
                self._conn.execute(
                    """UPDATE mission_workflows
                       SET pending_step = ?,
                           pending_idempotency_key = ?,
                           last_tick = MAX(last_tick, ?),
                           last_reason = ?,
                           updated_at = ?
                       WHERE mission_id = ?""",
                    (
                        step_name,
                        idempotency_key,
                        int(tick),
                        reason or f"queued:{step_name}",
                        now,
                        mission_id,
                    ),
                )
                self._conn.execute("COMMIT;")
            except Exception:
                self._conn.execute("ROLLBACK;")
                raise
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
                self._conn.execute("BEGIN IMMEDIATE;")
                try:
                    self._conn.execute(
                        """UPDATE mission_workflows
                           SET state = 'AWAITING_WEATHER',
                               last_tick = MAX(last_tick, ?),
                               last_reason = ?,
                               updated_at = ?
                           WHERE mission_id = ? AND state = 'VM_UPLOADED'""",
                        (int(tick), f"weather_hold:{clearance}", now, mission_id),
                    )
                    self._conn.execute("COMMIT;")
                except Exception:
                    self._conn.execute("ROLLBACK;")
                    raise
            updated = self.get_mission(mission_id)
            assert updated is not None
            return updated

    def _matches_mission_direct(self, rec: MissionRecord, kind: str, data: Mapping[str, Any]) -> bool:
        asm = str(data.get("assembly_id", ""))
        if asm:
            return asm == rec.assembly_id
        summary = str(data.get("summary", ""))
        msg = str(data.get("message", ""))
        text_blob = f"{summary} {msg}".lower()
        if rec.assembly_id.lower() in text_blob:
            return True
        if rec.kit_id and (str(data.get("kit_id", "")) == rec.kit_id or rec.kit_id.lower() in text_blob):
            return True
        if rec.program_name and rec.program_name.lower() in text_blob:
            return True
        if rec.spaceport_id and rec.spaceport_id.lower() in text_blob and rec.state == "PLANNED" and rec.requires_pad_build:
            return True
        node_id = str(data.get("node_id", ""))
        if kind == "assay_discovery" and node_id and node_id == rec.destination_node:
            return True
        if rec.transit_id and (str(data.get("created_id", "")) == rec.transit_id or rec.transit_id.lower() in text_blob):
            return True
        return False

    def _matches_mission_fallback(self, rec: MissionRecord, kind: str, data: Mapping[str, Any]) -> bool:
        if str(data.get("assembly_id", "")):
            return False
        if kind != "action_receipt" or rec.pending_step is None:
            return False
        text_blob = f"{data.get('summary', '')} {data.get('message', '')}".lower()
        ps = rec.pending_step.lower()
        if ps == "pad_build" and ("pad" in text_blob or "spaceport" in text_blob):
            return True
        if ps == "fuel" and ("refuel" in text_blob or "spot_trade" in text_blob or "fuel" in text_blob):
            return True
        if ps == "upload_vm" and ("software" in text_blob or "bound" in text_blob or "gnc-" in text_blob or "uploaded" in text_blob):
            return True
        if ps == "launch" and ("launch" in text_blob or "transit" in text_blob):
            return True
        if ps == "deploy_kit" and ("deploy" in text_blob or "kit" in text_blob):
            return True
        return False

    def _compute_next_state(
        self,
        rec: MissionRecord,
        kind: str,
        data: Mapping[str, Any],
    ) -> Optional[Tuple[MissionState, str, Optional[str], Optional[Dict[str, Any]]]]:
        """Determine verified state transition (new_state, reason, new_transit_id, metadata_patch) or None."""
        if rec.state in ("DEPLOYED", "FAILED"):
            return None

        if kind == "action_receipt":
            ok = bool(data.get("ok", False))
            summary = str(data.get("summary", ""))
            low = summary.lower()
            created_id = str(data["created_id"]) if data.get("created_id") else None
            if not ok:
                # Failed action_receipt clears pending lock (or marks FAILED on launch/RUD) so loop can recover
                if rec.pending_step == "launch":
                    return ("FAILED", f"launch_receipt_failed:{summary[:120]}", rec.transit_id, None)
                return None

            if rec.state == "PLANNED":
                if rec.requires_pad_build and (rec.pending_step == "pad_build" or "pad" in low):
                    return ("PAD_BUILD", f"receipt_pad_build:{summary[:120]}", rec.transit_id, None)
                if not rec.requires_pad_build and (
                    rec.pending_step == "fuel" or "refuel" in low or "fueled" in low
                ):
                    return ("FUELED", f"receipt_fueled:{summary[:120]}", rec.transit_id, None)

            if rec.state == "PAD_BUILD" and (rec.pending_step == "fuel" or "refuel" in low or "fueled" in low):
                return ("FUELED", f"receipt_fueled:{summary[:120]}", rec.transit_id, None)

            if rec.state == "FUELED" and (
                rec.pending_step == "upload_vm" or "bind" in low or "bound" in low or "software" in low or "gnc-" in low
            ):
                return ("VM_UPLOADED", f"receipt_vm_bound:{summary[:120]}", rec.transit_id, None)

            if rec.state in ("VM_UPLOADED", "AWAITING_WEATHER") and (
                rec.pending_step == "launch" or "launched" in low or "transit" in low
            ):
                return ("LAUNCHED", f"receipt_launched:{summary[:120]}", created_id or rec.transit_id, None)

            if rec.state == "ARRIVED" and (
                rec.pending_step == "deploy_kit" or "deploy" in low or "unpacked" in low
            ):
                return ("DEPLOYED", f"receipt_kit_deployed:{summary[:120]}", rec.transit_id, None)
            return None

        if kind == "flight_playback":
            outcome = str(data.get("outcome", "")).lower()
            diag = str(data.get("diagnostic", outcome))
            to_node = str(data.get("to_node", ""))
            phase = str(data.get("phase", "")).lower()
            meta_patch = {
                "last_flight_id": data.get("id") or data.get("flight_id"),
                "last_flight_outcome": outcome,
                "achieved_apoapsis_m": data.get("achieved_apoapsis_m"),
                "achieved_periapsis_m": data.get("achieved_periapsis_m"),
                "booster_recovered": data.get("booster_recovered"),
            }
            if outcome not in ("success", "orbit_inserted", "landed", "docked"):
                return ("FAILED", f"flight_playback_failed:{outcome}:{diag[:100]}", rec.transit_id, meta_patch)

            if rec.state in ("LAUNCHED", "IN_TRANSIT", "VM_UPLOADED", "AWAITING_WEATHER"):
                # If playback reached destination_node directly (e.g. LEO ascent -> leo_return), mark ARRIVED
                if not to_node or to_node == rec.destination_node or phase in ("ascent", "powered_descent", "orbital_docking"):
                    return ("ARRIVED", f"flight_playback_arrived:{diag[:120]}", rec.transit_id, meta_patch)
                return ("IN_TRANSIT", f"flight_playback_in_transit:{diag[:120]}", rec.transit_id, meta_patch)
            return None

        if kind == "assay_discovery":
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
            low = msg.lower()
            if cat in ("rud", "crash", "vehicle_loss", "destruction", "thermal_runaway") or "rud" in low:
                return ("FAILED", f"event_failure:{cat}:{msg[:100]}", rec.transit_id, {"failure_category": cat})
            if cat in ("pad_operational", "pad_completed") and rec.state == "PLANNED" and rec.requires_pad_build:
                return ("PAD_BUILD", f"event_pad_ready:{msg[:100]}", rec.transit_id, None)
            if cat in ("transit_arrived", "arrival", "orbit_achieved") and rec.state in ("LAUNCHED", "IN_TRANSIT"):
                return ("ARRIVED", f"event_arrived:{msg[:100]}", rec.transit_id, None)
            if cat in ("kit_deployed", "outpost_active") and rec.state == "ARRIVED":
                return ("DEPLOYED", f"event_deployed:{msg[:100]}", rec.transit_id, None)
            return None

        return None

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

                plan = self._compute_next_state(rec, kind, data)
                if plan is None:
                    # If an action_receipt explicitly failed (ok=False) without fatal transition, clear pending_step so retry/recovery can run
                    if kind == "action_receipt" and data.get("ok") is False and rec.pending_step is not None:
                        self._conn.execute("BEGIN IMMEDIATE;")
                        try:
                            self._conn.execute(
                                """UPDATE mission_workflows
                                   SET pending_step = NULL,
                                       pending_idempotency_key = NULL,
                                       last_packet_epoch = ?,
                                       last_packet_seq = ?,
                                       last_tick = MAX(last_tick, ?),
                                       last_reason = ?,
                                       updated_at = ?
                                   WHERE mission_id = ?""",
                                (
                                    epoch,
                                    seq,
                                    tick,
                                    f"receipt_rejected:{str(data.get('summary', ''))[:100]}",
                                    now,
                                    rec.mission_id,
                                ),
                            )
                            self._conn.execute("COMMIT;")
                        except Exception:
                            self._conn.execute("ROLLBACK;")
                            raise
                    continue

                new_state, reason, new_transit_id, meta_patch = plan
                merged_meta = dict(rec.metadata)
                if meta_patch:
                    merged_meta.update(meta_patch)

                self._conn.execute("BEGIN IMMEDIATE;")
                try:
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
                        self._conn.execute("COMMIT;")
                        continue

                    self._conn.execute(
                        """UPDATE mission_workflows
                           SET state = ?,
                               pending_step = NULL,
                               pending_idempotency_key = NULL,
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
                    self._conn.execute("COMMIT;")
                except Exception:
                    self._conn.execute("ROLLBACK;")
                    raise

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
                # Quiet default stderr logs; daemon emits structured JSON logs separately
                return

            def _send_json(self, code: int, payload: Mapping[str, Any], *, head_only: bool = False) -> None:
                safe = sanitize_telemetry(payload)
                body = json.dumps(safe, sort_keys=True, separators=(",", ":")).encode("utf-8")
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
# SpaceRaceDaemon (1 s Control Loop + WS Ingestor + Async FableStrategist)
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
        self.store = store if store is not None else SpaceRaceStore(self.config.db_path)
        self.state_machine = (
            state_machine if state_machine is not None else MissionStateMachine(self.config.db_path)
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
                grader=self.grader,
                workflow_runner=self.workflow_runner,
            )
        )
        self.client: Optional[SpaceRaceClient] = client
        if self.client is None and self.config.api_url and self.config.api_token and not self.config.status_only:
            self.client = SpaceRaceClient(
                base_url=self.config.api_url,
                token=self.config.api_token,
                source="daemon",
            )
        self.ingestor: Optional[StreamIngestor] = (
            StreamIngestor(self.client, self.store) if self.client is not None else None
        )

        self._started_monotonic = time.monotonic()
        self._started_at = _utc_now_iso()
        self._stop_event = asyncio.Event()
        self._status_server: Optional[StatusHTTPServer] = None

        # Cached catalog / astrodynamics / economics state
        self.catalog: Dict[str, Any] = {}
        self.spaceports: Dict[str, Spaceport] = {}
        self.company_id: Optional[str] = None
        self.home_spaceport_id: str = self.config.default_spaceport_id
        self.latest_nev: Dict[str, Any] = {}
        self.latest_opportunities: List[Dict[str, Any]] = []
        self.verified_programs: Dict[str, Dict[str, Any]] = {}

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
            "last_tick_ms": 0.0,
            "errors_count": 0,
            "last_error": None,
        }
        self._submitted_dry_run_batches: List[Dict[str, Any]] = []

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

    def verify_onboard_program(
        self,
        name: str,
        source: str,
        *,
        mode: Literal["flight", "site"] = "flight",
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
            sim_results = [
                simulate_flight_rk4(source, STARTER_LIFTER_MK1_CFG, dispersion_seed=s)
                for s in seeds
            ]
            ok = all(r.success for r in sim_results)
            info = {
                "name": name,
                "mode": mode,
                "ok": ok,
                "source_bytes": lint_res.source_bytes,
                "estimated_ops": lint_res.estimated_ops,
                "seeds_tested": len(seeds),
                "outcomes": [r.outcome for r in sim_results],
                "max_q_pa": max((r.max_q_pa for r in sim_results), default=0.0),
            }
        else:
            s_res = simulate_site_autonomy(source, "lunar_night", seed=0)
            ok = bool(s_res.survived)
            info = {
                "name": name,
                "mode": mode,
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
        if mission.spaceport_id.startswith("earth_") and mission.destination_node in earth_shell_targets:
            sp = self.spaceports.get(mission.spaceport_id) or self._default_spaceport()
            az = compute_launch_azimuth(sp, mission.target_inc_deg)
            return {
                "launch_azimuth_deg": round(float(az.launch_azimuth_deg), 3),
                "v_rot_ms": round(float(az.v_rot_ms), 2),
                "achieved_inc_deg": round(float(az.achieved_inc_deg), 3),
                "corridor_feasible": bool(az.corridor_feasible),
            }

        if depart_elements is not None and arrive_elements is not None:
            tp = compute_transfer_plan(depart_elements, arrive_elements, depart_tick=float(current_tick))
            return {
                "tof_hours": round(float(tp.tof_hours), 3),
                "dv_total_kms": round(float(tp.dv_total_kms), 4),
            }

        # Fallback explicit Earth corridor azimuth for Earth surface launches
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

    async def bootstrap(self) -> None:
        """Fetch /v1/catalog & /v1/company/whoami once at startup (if live client is configured)."""
        if self.client is None or self.config.status_only:
            return
        try:
            whoami = await self.client.get_whoami()
            self.company_id = str(whoami.get("company_id", "")) or self.company_id
            if whoami.get("home_spaceport_id"):
                self.home_spaceport_id = str(whoami["home_spaceport_id"])
            self.store.record_company_state(whoami, source="whoami")
        except Exception as exc:
            self.metrics["errors_count"] += 1
            self.metrics["last_error"] = sanitize_telemetry(f"bootstrap_whoami:{exc}")

        try:
            cat = await self.client.get_catalog()
            self.catalog = dict(cat)
            self.spaceports = parse_spaceports_from_catalog(cat)
        except Exception as exc:
            self.metrics["errors_count"] += 1
            self.metrics["last_error"] = sanitize_telemetry(f"bootstrap_catalog:{exc}")

    def on_stream_packet(self, packet: Union[StreamPacket, Mapping[str, Any]]) -> List[MissionTransition]:
        """Handle one verified stream packet: update metrics, advance MissionStateMachine, and trigger Fable 5.2."""
        self.metrics["packets_ingested"] += 1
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

        transitions = self.state_machine.apply_verified_packet(packet, stream_epoch=epoch)
        self.metrics["transitions_applied"] += len(transitions)

        # Trigger async FableStrategist immediately on crash / assay / critical event (0 ms blocking!)
        trigger_kind: Optional[TriggerKind] = None
        if kind == "flight_playback":
            outcome = str(data.get("outcome", "")).lower()
            if outcome and outcome not in ("success", "orbit_inserted", "landed", "docked"):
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
    ) -> Dict[str, Any]:
        """Validate every action locally, attach deterministic idempotency_key, and submit (or dry-run)."""
        validated = [validate_action(a) for a in actions_list]
        idem_key = make_idempotency_key(mission_id, step_name, tick, actions=validated)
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

    async def _drive_mission(
        self,
        mission: MissionRecord,
        *,
        tick: int,
        home_weather: Mapping[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Deterministic 1 s state-machine step planner (never advances state before verified packet)."""
        if mission.state in ("DEPLOYED", "FAILED", "LAUNCHED", "IN_TRANSIT"):
            return None
        if mission.pending_step is not None:
            # Already queued and waiting for verified stream packet (no duplicate orders!)
            return None

        clearance = str(home_weather.get("clearance", "clear")).lower()

        if mission.state == "PLANNED":
            if mission.requires_pad_build:
                actions_to_send = [
                    {"kind": "build_earth_pad", "spaceport_id": mission.spaceport_id, "with_ground_dish": True}
                ]
                step_name = "pad_build"
            else:
                # Exact Starter Lifter Mk-I methalox + hydrolox propellant order
                actions_to_send = [
                    {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 415.0},
                    {"kind": "spot_trade", "node_id": "earth", "commodity": "lch4", "delta_tonnes": 91.0},
                    {"kind": "spot_trade", "node_id": "earth", "commodity": "lh2", "delta_tonnes": 16.0},
                    {
                        "kind": "refuel_assembly",
                        "assembly_id": mission.assembly_id,
                        "lox_tonnes": 414.1,
                        "lch4_tonnes": 90.2,
                        "lh2_tonnes": 15.8,
                    },
                ]
                step_name = "fuel"
            res = await self._dispatch_batch(actions_to_send, mission_id=mission.mission_id, step_name=step_name, tick=tick)
            self.state_machine.mark_step_submitted(
                mission.mission_id,
                step_name,
                res.get("idempotency_key") or make_idempotency_key(mission.mission_id, step_name, tick),
                tick=tick,
            )
            return res

        if mission.state == "PAD_BUILD":
            actions_to_send = [
                {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 415.0},
                {"kind": "spot_trade", "node_id": "earth", "commodity": "lch4", "delta_tonnes": 91.0},
                {"kind": "spot_trade", "node_id": "earth", "commodity": "lh2", "delta_tonnes": 16.0},
                {
                    "kind": "refuel_assembly",
                    "assembly_id": mission.assembly_id,
                    "lox_tonnes": 414.1,
                    "lch4_tonnes": 90.2,
                    "lh2_tonnes": 15.8,
                },
            ]
            res = await self._dispatch_batch(actions_to_send, mission_id=mission.mission_id, step_name="fuel", tick=tick)
            self.state_machine.mark_step_submitted(
                mission.mission_id,
                "fuel",
                res.get("idempotency_key") or make_idempotency_key(mission.mission_id, "fuel", tick),
                tick=tick,
            )
            return res

        if mission.state == "FUELED":
            # Verify onboard ascent script locally with vm_linter + rk4_twin BEFORE uploading!
            src = STARTER_LEO_ASCENT_SRC
            if mission.program_name not in self.verified_programs or not self.verified_programs[mission.program_name].get("ok"):
                ok, _ = self.verify_onboard_program(mission.program_name, src, mode="flight")
                if not ok:
                    return None
            actions_to_send = [
                {
                    "kind": "upload_flight_software",
                    "name": mission.program_name,
                    "phase": "ascent",
                    "source": src,
                },
                {
                    "kind": "bind_flight_software",
                    "assembly_id": mission.assembly_id,
                    "phase": "ascent",
                    "program_id": mission.program_name,
                },
            ]
            res = await self._dispatch_batch(actions_to_send, mission_id=mission.mission_id, step_name="upload_vm", tick=tick)
            self.state_machine.mark_step_submitted(
                mission.mission_id,
                "upload_vm",
                res.get("idempotency_key") or make_idempotency_key(mission.mission_id, "upload_vm", tick),
                tick=tick,
            )
            return res

        if mission.state in ("VM_UPLOADED", "AWAITING_WEATHER"):
            if clearance == "scrub":
                self.state_machine.record_weather_hold(mission.mission_id, tick=tick, clearance=clearance)
                return None
            launch_params = self.compute_mission_launch_params(mission, current_tick=tick)
            launch_action: Dict[str, Any] = {
                "kind": "launch_transit",
                "assembly_id": mission.assembly_id,
                "destination_node": mission.destination_node,
            }
            if "launch_azimuth_deg" in launch_params:
                launch_action["launch_azimuth_deg"] = launch_params["launch_azimuth_deg"]
            elif "tof_hours" in launch_params:
                launch_action["tof_hours"] = launch_params["tof_hours"]
            res = await self._dispatch_batch([launch_action], mission_id=mission.mission_id, step_name="launch", tick=tick)
            self.state_machine.mark_step_submitted(
                mission.mission_id,
                "launch",
                res.get("idempotency_key") or make_idempotency_key(mission.mission_id, "launch", tick),
                tick=tick,
            )
            return res

        if mission.state == "ARRIVED" and mission.kit_id:
            actions_to_send = [{"kind": "deploy_kit", "kit_id": mission.kit_id}]
            res = await self._dispatch_batch(actions_to_send, mission_id=mission.mission_id, step_name="deploy_kit", tick=tick)
            self.state_machine.mark_step_submitted(
                mission.mission_id,
                "deploy_kit",
                res.get("idempotency_key") or make_idempotency_key(mission.mission_id, "deploy_kit", tick),
                tick=tick,
            )
            return res

        return None

    async def _apply_completed_directives(self, *, tick: int, state_snapshot: Mapping[str, Any]) -> int:
        """Consume any completed async FableStrategist directives (non-blocking) and dispatch verified batches."""
        applied = 0
        while True:
            directive = self.strategist.poll_latest_directive()
            if directive is None:
                break
            if not directive.verified or not directive.recommended_actions:
                continue
            verdict = self.grader.grade_action_batch(
                directive.recommended_actions,
                state_snapshot=state_snapshot,
            )
            if not verdict.passed:
                continue
            try:
                await self._dispatch_batch(
                    directive.recommended_actions,
                    mission_id=directive.directive_id,
                    step_name="fable_directive",
                    tick=tick,
                )
                applied += 1
                self.metrics["directives_applied"] += 1
            except ActionValidationError as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"directive_invalid:{exc}")
        return applied

    async def tick_once(self) -> Dict[str, Any]:
        """Run one deterministic 1 s control loop tick (0 ms LLM blocking)."""
        t0 = time.perf_counter()
        latest_state = self.store.get_latest_state() or {}
        tick = int(latest_state.get("tick", 0) or 0)
        home_weather = (
            latest_state.get("home_weather", {})
            if isinstance(latest_state.get("home_weather"), Mapping)
            else {}
        )

        # 1. Compute live NEV from latest stored company state
        try:
            nev = compute_nev_from_state(latest_state)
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

        # 2. Evaluate latest stored market/RFP opportunities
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
                if any(o.channel == "rfp" and o.expected_profit_usd > 0 for o in opps):
                    self.strategist.maybe_trigger(self.store, event_kind="rfp")
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"econ_eval:{exc}")

        # 3. Advance deterministic mission workflows (never advances state until verified packet!)
        dispatched: List[Dict[str, Any]] = []
        for mission in self.state_machine.list_missions():
            try:
                res = await self._drive_mission(mission, tick=tick, home_weather=home_weather)
                if res is not None:
                    dispatched.append(res)
            except Exception as exc:
                self.metrics["errors_count"] += 1
                self.metrics["last_error"] = sanitize_telemetry(f"mission_drive:{mission.mission_id}:{exc}")

        # 4. Consume any completed FableStrategist directives and schedule periodic run asynchronously
        directives_applied = await self._apply_completed_directives(tick=tick, state_snapshot=latest_state)
        self.strategist.maybe_trigger(self.store, event_kind="periodic")

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.metrics["ticks_executed"] += 1
        self.metrics["last_tick_ms"] = round(elapsed_ms, 3)
        return {
            "tick": tick,
            "elapsed_ms": round(elapsed_ms, 3),
            "dispatched_count": len(dispatched),
            "directives_applied": directives_applied,
        }

    def health_payload(self) -> Dict[str, Any]:
        """Read-only JSON payload served on GET /health."""
        epoch, seq = self.store.last_cursor()
        return {
            "status": "ok",
            "service": "spacerace-daemon",
            "mode": self.effective_mode,
            "uptime_s": round(time.monotonic() - self._started_monotonic, 2),
            "db_ok": True,
            "cursor": {"stream_epoch": int(epoch), "seq": int(seq)},
            "dry_run": bool(self.config.dry_run),
            "status_only": bool(self.config.status_only),
        }

    def status_payload(self) -> Dict[str, Any]:
        """Read-only JSON operations telemetry served on GET /status (never exposes secrets)."""
        epoch, seq = self.store.last_cursor()
        stats = self.store.summary_stats()
        latest_state = self.store.get_latest_state() or {}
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
                    "home_weather": latest_state.get("home_weather", {}),
                    "nev": self.latest_nev,
                    "top_opportunities": self.latest_opportunities,
                },
                "store_stats": stats,
                "missions": missions,
                "recent_transitions": transitions,
                "verified_programs": self.verified_programs,
                "fable_strategist": self.strategist.status_snapshot(),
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

    async def _run_ingestor_loop(self) -> None:
        if self.ingestor is None or self.config.status_only or self.config.dry_run:
            return
        try:
            await self.ingestor.run(
                stop_event=self._stop_event,
                on_packet=self.on_stream_packet,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.metrics["errors_count"] += 1
            self.metrics["last_error"] = sanitize_telemetry(f"ingestor_error:{exc}")

    async def _run_control_loop(self) -> None:
        if self.config.status_only:
            await self._stop_event.wait()
            return
        ticks_done = 0
        while not self._stop_event.is_set():
            await self.tick_once()
            ticks_done += 1
            if self.config.max_ticks is not None and ticks_done >= self.config.max_ticks:
                self._stop_event.set()
                break
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=max(0.01, float(self.config.control_interval_s)),
                )
            except asyncio.TimeoutError:
                continue

    async def run(self) -> Dict[str, Any]:
        """Run the full daemon lifecycle (HTTP /status + WS ingestor + 1 s control loop + async Fable)."""
        self._stop_event.clear()
        self.start_http_server()
        try:
            if not self.config.status_only and not self.config.dry_run:
                await self.bootstrap()

            ingestor_task: Optional[asyncio.Task[None]] = None
            if self.ingestor is not None and not self.config.status_only and not self.config.dry_run:
                ingestor_task = asyncio.create_task(self._run_ingestor_loop())

            try:
                await self._run_control_loop()
            finally:
                self._stop_event.set()
                if ingestor_task is not None and not ingestor_task.done():
                    ingestor_task.cancel()
                    try:
                        await ingestor_task
                    except (asyncio.CancelledError, Exception):
                        pass
            return self.status_payload()
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        self.stop_http_server()
        await self.strategist.aclose()
        if self.client is not None:
            await self.client.aclose()
        self.state_machine.close()
        self.store.close()


# ---------------------------------------------------------------------------
# CLI Entrypoint (`uv run python -m swarm_rocket.spacerace.daemon`)
# ---------------------------------------------------------------------------
def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="swarm_rocket.spacerace.daemon",
        description="Space Race Ground-Segment Daemon (1 s control loop + WS ingestor + Fable 5.2 + /status)",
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
        help="Deterministic control-loop tick interval in seconds (default: 1.0)",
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
        help="Run local control loop, VM/RK4 verification, and /status server without mutating remote API",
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
        print(json.dumps(sanitize_telemetry(summary), sort_keys=True))
    return 0


__all__ = [
    "DEFAULT_CONTROL_INTERVAL_S",
    "DEFAULT_STATUS_HOST",
    "DEFAULT_STATUS_PORT",
    "MISSION_STATES",
    "REUSABLE_BOOSTER_LANDING_SRC",
    "SITE_AUTONOMY_FDIR_SRC",
    "STARTER_LEO_ASCENT_SRC",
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
