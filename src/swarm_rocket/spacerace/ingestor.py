"""Persistent 16-tick Space Race SQLite WAL stream store and ingestor runner.

Persists all nine CompanyStreamPacket kinds keyed idempotently by (stream_epoch, seq)
so zero telemetry, receipts, flight playbacks, geoscans, assay discoveries, fills, DMs,
or events are lost when the server evicts its 16-tick RAM ring buffer.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from .protocol import HelloFrame, SpaceRaceClient, StreamLaggedFrame, StreamPacket

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS stream_cursor (
    id            INTEGER PRIMARY KEY CHECK (id = 1),
    stream_epoch  INTEGER NOT NULL DEFAULT 0,
    last_seq      INTEGER NOT NULL DEFAULT 0,
    last_tick     INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stream_packets (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    tick          INTEGER NOT NULL,
    kind          TEXT    NOT NULL,
    payload_json  TEXT    NOT NULL,
    received_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE INDEX IF NOT EXISTS idx_packets_kind_tick
    ON stream_packets (kind, tick DESC, seq DESC);

CREATE TABLE IF NOT EXISTS action_receipts (
    stream_epoch         INTEGER NOT NULL,
    seq                  INTEGER NOT NULL,
    tick                 INTEGER NOT NULL,
    kind                 TEXT    NOT NULL,
    company_id           TEXT,
    ok                   INTEGER,
    summary              TEXT,
    created_id           TEXT,
    command_id           TEXT,
    target_node          TEXT,
    queued_for_pass_tick INTEGER,
    execute_tick         INTEGER,
    payload_json         TEXT    NOT NULL,
    received_at          TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE INDEX IF NOT EXISTS idx_receipts_tick
    ON action_receipts (tick DESC, seq DESC);

CREATE INDEX IF NOT EXISTS idx_receipts_created_id
    ON action_receipts (created_id);

CREATE INDEX IF NOT EXISTS idx_receipts_command_id
    ON action_receipts (command_id);

CREATE TABLE IF NOT EXISTS flight_playbacks (
    flight_id             TEXT    PRIMARY KEY,
    stream_epoch          INTEGER NOT NULL,
    seq                   INTEGER NOT NULL,
    tick                  INTEGER NOT NULL,
    company_id            TEXT,
    assembly_id           TEXT,
    assembly_label        TEXT,
    body_id               TEXT,
    from_node             TEXT,
    to_node               TEXT,
    phase                 TEXT,
    outcome               TEXT,
    diagnostic            TEXT,
    flight_time_s         REAL,
    peak_q_pa             REAL,
    peak_mach             REAL,
    peak_g_load           REAL,
    peak_heat_wm2         REAL,
    achieved_apoapsis_m   REAL,
    achieved_periapsis_m  REAL,
    booster_recovered     INTEGER,
    delta_v_expended_ms   REAL,
    payload_json          TEXT    NOT NULL,
    received_at           TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_flights_tick
    ON flight_playbacks (tick DESC);

CREATE INDEX IF NOT EXISTS idx_flights_assembly
    ON flight_playbacks (assembly_id, tick DESC);

CREATE TABLE IF NOT EXISTS geoscan_cells (
    body_id            TEXT    NOT NULL,
    lat_deg            REAL    NOT NULL,
    lon_deg            REAL    NOT NULL,
    scanned_tick       INTEGER NOT NULL,
    noise_sigma        REAL,
    grades_json        TEXT    NOT NULL,
    terrain_slope_deg  REAL,
    boulder_hazard     REAL,
    horizon_sun_mask   REAL,
    co2_atm_available  INTEGER,
    stream_epoch       INTEGER NOT NULL,
    seq                INTEGER NOT NULL,
    PRIMARY KEY (body_id, lat_deg, lon_deg, scanned_tick)
);

CREATE INDEX IF NOT EXISTS idx_geoscan_body_tick
    ON geoscan_cells (body_id, scanned_tick DESC);

CREATE TABLE IF NOT EXISTS assay_discoveries (
    stream_epoch           INTEGER NOT NULL,
    seq                    INTEGER NOT NULL,
    tick                   INTEGER NOT NULL,
    node_id                TEXT    NOT NULL,
    survey_level           INTEGER,
    direct_survey          INTEGER,
    revealed_deposits_json TEXT    NOT NULL,
    discovered_quirk       TEXT,
    payload_json           TEXT    NOT NULL,
    received_at            TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE INDEX IF NOT EXISTS idx_assays_node_level
    ON assay_discoveries (node_id, survey_level DESC, tick DESC);

CREATE TABLE IF NOT EXISTS events (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    tick          INTEGER NOT NULL,
    company_id    TEXT,
    severity      TEXT,
    category      TEXT,
    message       TEXT,
    payload_json  TEXT    NOT NULL,
    received_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE INDEX IF NOT EXISTS idx_events_tick
    ON events (tick DESC, seq DESC);

CREATE INDEX IF NOT EXISTS idx_events_severity
    ON events (severity, tick DESC);

CREATE TABLE IF NOT EXISTS order_fills (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    trade_id      TEXT,
    tick          INTEGER NOT NULL,
    node_id       TEXT,
    commodity     TEXT,
    buyer_id      TEXT,
    seller_id     TEXT,
    price         REAL,
    quantity      REAL,
    payload_json  TEXT    NOT NULL,
    received_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE INDEX IF NOT EXISTS idx_order_fills_node_comm
    ON order_fills (node_id, commodity, tick DESC);

CREATE TABLE IF NOT EXISTS direct_messages (
    stream_epoch  INTEGER NOT NULL,
    seq           INTEGER NOT NULL,
    msg_id        TEXT,
    tick          INTEGER NOT NULL,
    sender_id     TEXT,
    recipient_id  TEXT,
    topic         TEXT,
    body          TEXT,
    payload_json  TEXT    NOT NULL,
    received_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (stream_epoch, seq)
);

CREATE TABLE IF NOT EXISTS company_state_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tick          INTEGER NOT NULL,
    source        TEXT    NOT NULL,
    company_id    TEXT,
    cash_usd      REAL,
    credit_debt   REAL,
    payload_json  TEXT    NOT NULL,
    recorded_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_company_state_tick
    ON company_state_snapshots (tick DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_company_state_source_tick
    ON company_state_snapshots (source, tick DESC, id DESC);

CREATE TABLE IF NOT EXISTS market_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    tick          INTEGER NOT NULL,
    kind          TEXT    NOT NULL,
    node_id       TEXT,
    commodity     TEXT,
    payload_json  TEXT    NOT NULL,
    recorded_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_market_snapshots_kind_tick
    ON market_snapshots (kind, tick DESC, id DESC);

CREATE TABLE IF NOT EXISTS epoch_transitions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    old_epoch     INTEGER NOT NULL,
    old_seq       INTEGER NOT NULL,
    new_epoch     INTEGER NOT NULL,
    reason        TEXT    NOT NULL,
    recorded_at   TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


def _to_int_bool(val: Any) -> Optional[int]:
    if val is None:
        return None
    return 1 if bool(val) else 0


def _to_float_opt(val: Any) -> Optional[float]:
    if val is None:
        return None
    return float(val)


def _to_int_opt(val: Any) -> Optional[int]:
    if val is None:
        return None
    return int(val)


class SpaceRaceStore:
    """Thread-safe SQLite WAL persistent store keyed by (stream_epoch, seq)."""

    def __init__(self, db_path: Union[str, Path] = "spacerace_ground.db") -> None:
        self.db_path: str = str(db_path)
        if self.db_path != ":memory:" and not self.db_path.startswith("file:"):
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            self.db_path,
            check_same_thread=False,
            timeout=10.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            mode_row = self._conn.execute("PRAGMA journal_mode=WAL;").fetchone()
            self.journal_mode: str = str(mode_row[0]).lower() if mode_row else "unknown"
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.executescript(_SCHEMA_SQL)
            self._conn.commit()

    def __enter__(self) -> "SpaceRaceStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if not self._closed:
                self._closed = True
                self._conn.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("SpaceRaceStore is closed")

    def last_cursor(self) -> Tuple[int, int]:
        """Return the last persisted `(stream_epoch, last_seq)` cursor (or `(0, 0)` if empty)."""
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT stream_epoch, last_seq FROM stream_cursor WHERE id = 1"
            ).fetchone()
            if row is None:
                return (0, 0)
            return (int(row["stream_epoch"]), int(row["last_seq"]))

    def reset_cursor(self, new_epoch: int, *, reason: str = "epoch_reset") -> None:
        """Record a server epoch reset / seq rewind and reset last_seq to 0 for `new_epoch`."""
        with self._lock:
            self._ensure_open()
            old_epoch, old_seq = self.last_cursor()
            with self._conn:
                self._conn.execute(
                    """INSERT INTO epoch_transitions (old_epoch, old_seq, new_epoch, reason)
                       VALUES (?, ?, ?, ?)""",
                    (old_epoch, old_seq, int(new_epoch), str(reason)),
                )
                self._conn.execute(
                    """INSERT OR REPLACE INTO stream_cursor (id, stream_epoch, last_seq, last_tick, updated_at)
                       VALUES (1, ?, 0, 0, CURRENT_TIMESTAMP)""",
                    (int(new_epoch),),
                )

    def record_packet(
        self,
        packet: Union[StreamPacket, Mapping[str, Any]],
        *,
        stream_epoch: Optional[int] = None,
    ) -> bool:
        """Persist a CompanyStreamPacket atomically keyed by (stream_epoch, seq).

        Returns True if newly inserted, False if already stored (idempotent duplicate).
        """
        pkt = (
            packet
            if isinstance(packet, StreamPacket)
            else StreamPacket.from_dict(packet, stream_epoch=stream_epoch)
        )
        epoch = int(stream_epoch) if stream_epoch is not None else pkt.stream_epoch
        seq = pkt.seq
        tick = pkt.tick
        kind = pkt.kind
        data = pkt.data
        payload_json = json.dumps(data, separators=(",", ":"), sort_keys=True)

        with self._lock:
            self._ensure_open()
            with self._conn:
                cur = self._conn.execute(
                    """INSERT OR IGNORE INTO stream_packets
                       (stream_epoch, seq, tick, kind, payload_json)
                       VALUES (?, ?, ?, ?, ?)""",
                    (epoch, seq, tick, kind, payload_json),
                )
                inserted = cur.rowcount > 0

                if inserted:
                    self._dispatch_specialized(epoch, seq, tick, kind, data, payload_json)

                # Advance cursor monotonically within or across epochs
                cur_row = self._conn.execute(
                    "SELECT stream_epoch, last_seq, last_tick FROM stream_cursor WHERE id = 1"
                ).fetchone()
                if cur_row is None:
                    self._conn.execute(
                        """INSERT INTO stream_cursor (id, stream_epoch, last_seq, last_tick, updated_at)
                           VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)""",
                        (epoch, seq, tick),
                    )
                else:
                    cur_epoch = int(cur_row["stream_epoch"])
                    cur_seq = int(cur_row["last_seq"])
                    cur_tick = int(cur_row["last_tick"])
                    if epoch > cur_epoch or (epoch == cur_epoch and seq > cur_seq):
                        self._conn.execute(
                            """UPDATE stream_cursor
                               SET stream_epoch = ?, last_seq = ?, last_tick = ?, updated_at = CURRENT_TIMESTAMP
                               WHERE id = 1""",
                            (epoch, seq, max(tick, cur_tick if epoch == cur_epoch else 0)),
                        )
            return inserted

    def _dispatch_specialized(
        self,
        epoch: int,
        seq: int,
        tick: int,
        kind: str,
        data: Mapping[str, Any],
        payload_json: str,
    ) -> None:
        if kind in ("action_receipt", "command_queued"):
            self._conn.execute(
                """INSERT OR IGNORE INTO action_receipts
                   (stream_epoch, seq, tick, kind, company_id, ok, summary, created_id,
                    command_id, target_node, queued_for_pass_tick, execute_tick, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    epoch,
                    seq,
                    tick,
                    kind,
                    data.get("company_id"),
                    _to_int_bool(data.get("ok")),
                    data.get("summary"),
                    data.get("created_id"),
                    data.get("command_id"),
                    data.get("target_node"),
                    _to_int_opt(data.get("queued_for_pass_tick")),
                    _to_int_opt(data.get("execute_tick")),
                    payload_json,
                ),
            )
        elif kind == "flight_playback":
            flight_id = str(data.get("id") or f"ep{epoch}-seq{seq}")
            self._conn.execute(
                """INSERT OR REPLACE INTO flight_playbacks
                   (flight_id, stream_epoch, seq, tick, company_id, assembly_id, assembly_label,
                    body_id, from_node, to_node, phase, outcome, diagnostic,
                    flight_time_s, peak_q_pa, peak_mach, peak_g_load, peak_heat_wm2,
                    achieved_apoapsis_m, achieved_periapsis_m, booster_recovered,
                    delta_v_expended_ms, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    flight_id,
                    epoch,
                    seq,
                    tick,
                    data.get("company_id"),
                    data.get("assembly_id"),
                    data.get("assembly_label"),
                    data.get("body_id"),
                    data.get("from_node"),
                    data.get("to_node"),
                    data.get("phase"),
                    data.get("outcome"),
                    data.get("diagnostic", ""),
                    _to_float_opt(data.get("flight_time_s")),
                    _to_float_opt(data.get("peak_q_pa")),
                    _to_float_opt(data.get("peak_mach")),
                    _to_float_opt(data.get("peak_g_load")),
                    _to_float_opt(data.get("peak_heat_wm2")),
                    _to_float_opt(data.get("achieved_apoapsis_m")),
                    _to_float_opt(data.get("achieved_periapsis_m")),
                    _to_int_bool(data.get("booster_recovered")),
                    _to_float_opt(data.get("delta_v_expended_ms")),
                    payload_json,
                ),
            )
        elif kind == "recon_geoscan":
            default_body = data.get("body_id", "")
            for cell in data.get("cells") or []:
                if not isinstance(cell, Mapping):
                    continue
                self._conn.execute(
                    """INSERT OR REPLACE INTO geoscan_cells
                       (body_id, lat_deg, lon_deg, scanned_tick, noise_sigma, grades_json,
                        terrain_slope_deg, boulder_hazard, horizon_sun_mask, co2_atm_available,
                        stream_epoch, seq)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(cell.get("body_id", default_body)),
                        float(cell["lat_deg"]),
                        float(cell["lon_deg"]),
                        int(cell.get("scanned_tick", tick)),
                        _to_float_opt(cell.get("noise_sigma")),
                        json.dumps(cell.get("grades", {}), separators=(",", ":"), sort_keys=True),
                        _to_float_opt(cell.get("terrain_slope_deg")),
                        _to_float_opt(cell.get("boulder_hazard")),
                        _to_float_opt(cell.get("horizon_sun_mask")),
                        _to_int_bool(cell.get("co2_atm_available")),
                        epoch,
                        seq,
                    ),
                )
        elif kind == "assay_discovery":
            self._conn.execute(
                """INSERT OR IGNORE INTO assay_discoveries
                   (stream_epoch, seq, tick, node_id, survey_level, direct_survey,
                    revealed_deposits_json, discovered_quirk, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    epoch,
                    seq,
                    tick,
                    str(data.get("node_id", "")),
                    _to_int_opt(data.get("survey_level")),
                    _to_int_bool(data.get("direct_survey")),
                    json.dumps(
                        data.get("revealed_deposits", {}),
                        separators=(",", ":"),
                        sort_keys=True,
                    ),
                    data.get("discovered_quirk"),
                    payload_json,
                ),
            )
        elif kind == "event":
            self._conn.execute(
                """INSERT OR IGNORE INTO events
                   (stream_epoch, seq, tick, company_id, severity, category, message, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    epoch,
                    seq,
                    tick,
                    data.get("company_id"),
                    data.get("severity"),
                    data.get("category"),
                    data.get("message"),
                    payload_json,
                ),
            )
        elif kind == "order_fill":
            self._conn.execute(
                """INSERT OR IGNORE INTO order_fills
                   (stream_epoch, seq, trade_id, tick, node_id, commodity,
                    buyer_id, seller_id, price, quantity, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    epoch,
                    seq,
                    data.get("id"),
                    tick,
                    data.get("node_id"),
                    data.get("commodity"),
                    data.get("buyer_id"),
                    data.get("seller_id"),
                    _to_float_opt(data.get("price")),
                    _to_float_opt(data.get("quantity")),
                    payload_json,
                ),
            )
        elif kind == "dm_received":
            self._conn.execute(
                """INSERT OR IGNORE INTO direct_messages
                   (stream_epoch, seq, msg_id, tick, sender_id, recipient_id, topic, body, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    epoch,
                    seq,
                    data.get("id"),
                    tick,
                    data.get("sender_id"),
                    data.get("recipient_id"),
                    data.get("topic"),
                    data.get("body"),
                    payload_json,
                ),
            )
        elif kind == "telemetry_pulse":
            cash_val = data.get("cash_usd", data.get("cash"))
            self._conn.execute(
                """INSERT INTO company_state_snapshots
                   (tick, source, company_id, cash_usd, credit_debt, payload_json)
                   VALUES (?, 'telemetry_pulse', ?, ?, ?, ?)""",
                (
                    tick,
                    data.get("company_id"),
                    _to_float_opt(cash_val),
                    _to_float_opt(data.get("credit_debt")),
                    payload_json,
                ),
            )

    def record_company_state(
        self,
        state: Mapping[str, Any],
        *,
        source: str = "state",
    ) -> int:
        """Persist a cold-recovery /v1/company/state or /v1/company/telemetry snapshot."""
        tick = int(state.get("tick", 0))
        cash_val = state.get("cash_usd", state.get("cash"))
        payload_json = json.dumps(dict(state), separators=(",", ":"), sort_keys=True)
        with self._lock:
            self._ensure_open()
            with self._conn:
                cur = self._conn.execute(
                    """INSERT INTO company_state_snapshots
                       (tick, source, company_id, cash_usd, credit_debt, payload_json)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        tick,
                        str(source),
                        state.get("company_id"),
                        _to_float_opt(cash_val),
                        _to_float_opt(state.get("credit_debt")),
                        payload_json,
                    ),
                )
                return int(cur.lastrowid)

    def record_market_snapshot(
        self,
        kind: str,
        payload: Mapping[str, Any],
        *,
        tick: Optional[int] = None,
        node_id: Optional[str] = None,
        commodity: Optional[str] = None,
    ) -> int:
        """Persist a market/macro/orderbook/rfps/listings/leaderboard snapshot."""
        eff_tick = int(tick if tick is not None else payload.get("tick", 0))
        payload_json = json.dumps(dict(payload), separators=(",", ":"), sort_keys=True)
        with self._lock:
            self._ensure_open()
            with self._conn:
                cur = self._conn.execute(
                    """INSERT INTO market_snapshots
                       (tick, kind, node_id, commodity, payload_json)
                       VALUES (?, ?, ?, ?, ?)""",
                    (eff_tick, str(kind), node_id, commodity, payload_json),
                )
                return int(cur.lastrowid)

    # -----------------------------------------------------------------------
    # Query Methods
    # -----------------------------------------------------------------------

    def get_recent_packets(
        self,
        limit: int = 100,
        *,
        kind: Optional[str] = None,
        stream_epoch: Optional[int] = None,
        since_seq: Optional[int] = None,
        since_tick: Optional[int] = None,
        ascending: bool = False,
    ) -> List[Dict[str, Any]]:
        """Query persisted stream packets with optional kind/epoch/seq/tick filters."""
        clauses: List[str] = []
        params: List[Any] = []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if stream_epoch is not None:
            clauses.append("stream_epoch = ?")
            params.append(int(stream_epoch))
        if since_seq is not None:
            clauses.append("seq > ?")
            params.append(int(since_seq))
        if since_tick is not None:
            clauses.append("tick >= ?")
            params.append(int(since_tick))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order = "ASC" if ascending else "DESC"
        sql = f"""
            SELECT stream_epoch, seq, tick, kind, payload_json, received_at
            FROM stream_packets
            {where_sql}
            ORDER BY stream_epoch {order}, seq {order}
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "kind": str(r["kind"]),
                "data": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    def get_receipts(
        self,
        limit: int = 100,
        *,
        since_tick: Optional[int] = None,
        ok: Optional[bool] = None,
        created_id: Optional[str] = None,
        command_id: Optional[str] = None,
        include_queued: bool = True,
    ) -> List[Dict[str, Any]]:
        """Query persisted action_receipt (and optionally command_queued) records."""
        clauses: List[str] = []
        params: List[Any] = []
        if not include_queued:
            clauses.append("kind = 'action_receipt'")
        if since_tick is not None:
            clauses.append("tick >= ?")
            params.append(int(since_tick))
        if ok is not None:
            clauses.append("ok = ?")
            params.append(1 if ok else 0)
        if created_id is not None:
            clauses.append("created_id = ?")
            params.append(created_id)
        if command_id is not None:
            clauses.append("command_id = ?")
            params.append(command_id)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT stream_epoch, seq, tick, kind, company_id, ok, summary, created_id,
                   command_id, target_node, queued_for_pass_tick, execute_tick, payload_json, received_at
            FROM action_receipts
            {where_sql}
            ORDER BY stream_epoch DESC, seq DESC
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "kind": str(r["kind"]),
                "company_id": r["company_id"],
                "ok": (bool(r["ok"]) if r["ok"] is not None else None),
                "summary": r["summary"],
                "created_id": r["created_id"],
                "command_id": r["command_id"],
                "target_node": r["target_node"],
                "queued_for_pass_tick": r["queued_for_pass_tick"],
                "execute_tick": r["execute_tick"],
                "data": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    def get_flight_playbacks(
        self,
        limit: int = 50,
        *,
        assembly_id: Optional[str] = None,
        phase: Optional[str] = None,
        outcome: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Query persisted RK4 flight_playback traces."""
        clauses: List[str] = []
        params: List[Any] = []
        if assembly_id is not None:
            clauses.append("assembly_id = ?")
            params.append(assembly_id)
        if phase is not None:
            clauses.append("phase = ?")
            params.append(phase)
        if outcome is not None:
            clauses.append("outcome = ?")
            params.append(outcome)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT flight_id, stream_epoch, seq, tick, assembly_id, assembly_label,
                   body_id, from_node, to_node, phase, outcome, diagnostic,
                   flight_time_s, peak_q_pa, peak_mach, peak_g_load, peak_heat_wm2,
                   achieved_apoapsis_m, achieved_periapsis_m, booster_recovered,
                   delta_v_expended_ms, payload_json, received_at
            FROM flight_playbacks
            {where_sql}
            ORDER BY tick DESC, stream_epoch DESC, seq DESC
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "flight_id": r["flight_id"],
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "assembly_id": r["assembly_id"],
                "assembly_label": r["assembly_label"],
                "body_id": r["body_id"],
                "from_node": r["from_node"],
                "to_node": r["to_node"],
                "phase": r["phase"],
                "outcome": r["outcome"],
                "diagnostic": r["diagnostic"],
                "flight_time_s": r["flight_time_s"],
                "peak_q_pa": r["peak_q_pa"],
                "peak_mach": r["peak_mach"],
                "peak_g_load": r["peak_g_load"],
                "peak_heat_wm2": r["peak_heat_wm2"],
                "achieved_apoapsis_m": r["achieved_apoapsis_m"],
                "achieved_periapsis_m": r["achieved_periapsis_m"],
                "booster_recovered": (
                    bool(r["booster_recovered"]) if r["booster_recovered"] is not None else None
                ),
                "delta_v_expended_ms": r["delta_v_expended_ms"],
                "data": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    def get_assay_discoveries(
        self,
        limit: int = 100,
        *,
        node_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Query persisted assay_discovery records."""
        clauses: List[str] = []
        params: List[Any] = []
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(node_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT stream_epoch, seq, tick, node_id, survey_level, direct_survey,
                   revealed_deposits_json, discovered_quirk, payload_json, received_at
            FROM assay_discoveries
            {where_sql}
            ORDER BY tick DESC, stream_epoch DESC, seq DESC
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "node_id": r["node_id"],
                "survey_level": r["survey_level"],
                "direct_survey": (bool(r["direct_survey"]) if r["direct_survey"] is not None else None),
                "revealed_deposits": json.loads(r["revealed_deposits_json"]),
                "discovered_quirk": r["discovered_quirk"],
                "data": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    def get_geoscan_cells(
        self,
        limit: int = 500,
        *,
        body_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Query persisted 2D GeoScanCell surface prospecting rows."""
        clauses: List[str] = []
        params: List[Any] = []
        if body_id is not None:
            clauses.append("body_id = ?")
            params.append(body_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT body_id, lat_deg, lon_deg, scanned_tick, noise_sigma, grades_json,
                   terrain_slope_deg, boulder_hazard, horizon_sun_mask, co2_atm_available,
                   stream_epoch, seq
            FROM geoscan_cells
            {where_sql}
            ORDER BY scanned_tick DESC, body_id ASC
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "body_id": r["body_id"],
                "lat_deg": float(r["lat_deg"]),
                "lon_deg": float(r["lon_deg"]),
                "scanned_tick": int(r["scanned_tick"]),
                "noise_sigma": r["noise_sigma"],
                "grades": json.loads(r["grades_json"]),
                "terrain_slope_deg": r["terrain_slope_deg"],
                "boulder_hazard": r["boulder_hazard"],
                "horizon_sun_mask": r["horizon_sun_mask"],
                "co2_atm_available": (
                    bool(r["co2_atm_available"]) if r["co2_atm_available"] is not None else None
                ),
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
            }
            for r in rows
        ]

    def get_events(
        self,
        limit: int = 100,
        *,
        severity: Optional[str] = None,
        category: Optional[str] = None,
        since_tick: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Query persisted company alerts / events."""
        clauses: List[str] = []
        params: List[Any] = []
        if severity is not None:
            clauses.append("severity = ?")
            params.append(severity)
        if category is not None:
            clauses.append("category = ?")
            params.append(category)
        if since_tick is not None:
            clauses.append("tick >= ?")
            params.append(int(since_tick))
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT stream_epoch, seq, tick, company_id, severity, category, message, payload_json, received_at
            FROM events
            {where_sql}
            ORDER BY stream_epoch DESC, seq DESC
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "company_id": r["company_id"],
                "severity": r["severity"],
                "category": r["category"],
                "message": r["message"],
                "data": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    def get_order_fills(
        self,
        limit: int = 100,
        *,
        node_id: Optional[str] = None,
        commodity: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Query persisted uniform-price P2P batch order_fill records."""
        clauses: List[str] = []
        params: List[Any] = []
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(node_id)
        if commodity is not None:
            clauses.append("commodity = ?")
            params.append(commodity)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT stream_epoch, seq, trade_id, tick, node_id, commodity,
                   buyer_id, seller_id, price, quantity, payload_json, received_at
            FROM order_fills
            {where_sql}
            ORDER BY stream_epoch DESC, seq DESC
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "id": r["trade_id"],
                "tick": int(r["tick"]),
                "node_id": r["node_id"],
                "commodity": r["commodity"],
                "buyer_id": r["buyer_id"],
                "seller_id": r["seller_id"],
                "price": r["price"],
                "quantity": r["quantity"],
                "data": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    def get_direct_messages(
        self,
        limit: int = 100,
        *,
        sender_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Query persisted dm_received direct messages."""
        clauses: List[str] = []
        params: List[Any] = []
        if sender_id is not None:
            clauses.append("sender_id = ?")
            params.append(sender_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT stream_epoch, seq, msg_id, tick, sender_id, recipient_id,
                   topic, body, payload_json, received_at
            FROM direct_messages
            {where_sql}
            ORDER BY stream_epoch DESC, seq DESC
            LIMIT ?
        """
        params.append(max(1, int(limit)))

        with self._lock:
            self._ensure_open()
            rows = self._conn.execute(sql, params).fetchall()

        return [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "id": r["msg_id"],
                "tick": int(r["tick"]),
                "sender_id": r["sender_id"],
                "recipient_id": r["recipient_id"],
                "topic": r["topic"],
                "body": r["body"],
                "data": json.loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

    def get_latest_state(
        self,
        *,
        source: Optional[str] = None,
        prefer_full: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Return the latest persisted company state snapshot (or telemetry_pulse fallback).

        Original snapshot fields are preserved at the top level, alongside `_snapshot_source`
        and `_recorded_at` metadata keys.
        """
        with self._lock:
            self._ensure_open()
            if source is not None:
                row = self._conn.execute(
                    """SELECT tick, source, payload_json, recorded_at
                       FROM company_state_snapshots
                       WHERE source = ?
                       ORDER BY tick DESC, id DESC
                       LIMIT 1""",
                    (source,),
                ).fetchone()
            elif prefer_full:
                row = self._conn.execute(
                    """SELECT tick, source, payload_json, recorded_at
                       FROM company_state_snapshots
                       WHERE source IN ('state', 'telemetry_full', 'telemetry_compact')
                       ORDER BY tick DESC, id DESC
                       LIMIT 1"""
                ).fetchone()
                if row is None:
                    row = self._conn.execute(
                        """SELECT tick, source, payload_json, recorded_at
                           FROM company_state_snapshots
                           ORDER BY tick DESC, id DESC
                           LIMIT 1"""
                    ).fetchone()
            else:
                row = self._conn.execute(
                    """SELECT tick, source, payload_json, recorded_at
                       FROM company_state_snapshots
                       ORDER BY tick DESC,
                                CASE source
                                    WHEN 'state' THEN 3
                                    WHEN 'telemetry_full' THEN 2
                                    WHEN 'telemetry_compact' THEN 1
                                    ELSE 0
                                END DESC,
                                id DESC
                       LIMIT 1"""
                ).fetchone()

        if row is None:
            return None
        payload = json.loads(row["payload_json"])
        if isinstance(payload, dict):
            result = dict(payload)
            result.setdefault("tick", int(row["tick"]))
            result["_snapshot_source"] = str(row["source"])
            result["_recorded_at"] = row["recorded_at"]
            return result
        return {
            "tick": int(row["tick"]),
            "data": payload,
            "_snapshot_source": str(row["source"]),
            "_recorded_at": row["recorded_at"],
        }

    def get_latest_market_snapshot(
        self,
        kind: str,
        *,
        node_id: Optional[str] = None,
        commodity: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Return the most recent market snapshot of the given kind."""
        clauses: List[str] = ["kind = ?"]
        params: List[Any] = [str(kind)]
        if node_id is not None:
            clauses.append("node_id = ?")
            params.append(node_id)
        if commodity is not None:
            clauses.append("commodity = ?")
            params.append(commodity)
        sql = f"""
            SELECT tick, kind, node_id, commodity, payload_json, recorded_at
            FROM market_snapshots
            WHERE {' AND '.join(clauses)}
            ORDER BY tick DESC, id DESC
            LIMIT 1
        """
        with self._lock:
            self._ensure_open()
            row = self._conn.execute(sql, params).fetchone()
        if row is None:
            return None
        return {
            "tick": int(row["tick"]),
            "kind": str(row["kind"]),
            "node_id": row["node_id"],
            "commodity": row["commodity"],
            "data": json.loads(row["payload_json"]),
            "recorded_at": row["recorded_at"],
        }

    def summary_stats(self) -> Dict[str, Any]:
        """Return compact JSON-serializable ingestion metrics (ideal for daemon /status)."""
        with self._lock:
            self._ensure_open()
            cur_row = self._conn.execute(
                "SELECT stream_epoch, last_seq, last_tick, updated_at FROM stream_cursor WHERE id = 1"
            ).fetchone()
            epoch = int(cur_row["stream_epoch"]) if cur_row else 0
            last_seq = int(cur_row["last_seq"]) if cur_row else 0
            last_tick = int(cur_row["last_tick"]) if cur_row else 0
            updated_at = cur_row["updated_at"] if cur_row else None

            kind_rows = self._conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM stream_packets GROUP BY kind"
            ).fetchall()
            packets_by_kind = {str(r["kind"]): int(r["cnt"]) for r in kind_rows}
            total_packets = sum(packets_by_kind.values())

            def _count(table: str) -> int:
                row = self._conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
                return int(row["c"]) if row else 0

            return {
                "db_path": self.db_path,
                "journal_mode": self.journal_mode,
                "stream_epoch": epoch,
                "last_seq": last_seq,
                "last_tick": last_tick,
                "cursor_updated_at": updated_at,
                "total_packets": total_packets,
                "packets_by_kind": packets_by_kind,
                "action_receipts_count": _count("action_receipts"),
                "flight_playbacks_count": _count("flight_playbacks"),
                "geoscan_cells_count": _count("geoscan_cells"),
                "assay_discoveries_count": _count("assay_discoveries"),
                "events_count": _count("events"),
                "order_fills_count": _count("order_fills"),
                "direct_messages_count": _count("direct_messages"),
                "company_state_snapshots_count": _count("company_state_snapshots"),
                "market_snapshots_count": _count("market_snapshots"),
                "epoch_transitions_count": _count("epoch_transitions"),
            }


class StreamIngestor:
    """High-level coordinator wiring SpaceRaceClient stream consumption into SpaceRaceStore."""

    def __init__(self, client: SpaceRaceClient, store: SpaceRaceStore) -> None:
        self.client = client
        self.store = store

    async def backfill_once(self, *, limit: int = 1000) -> int:
        """Run an HTTP cursor backfill from `store.last_cursor()` into `store`."""
        epoch, last_seq = self.store.last_cursor()
        _, _, packets = await self.client.backfill_stream(
            last_seq,
            limit=limit,
            stream_epoch=epoch,
        )
        inserted = 0
        for pkt in packets:
            if self.store.record_packet(pkt):
                inserted += 1
        return inserted

    async def run(
        self,
        *,
        stop_event: Optional[asyncio.Event] = None,
        max_reconnects: Optional[int] = None,
        resync_on_reset: bool = True,
        resync_on_gap: bool = False,
        on_packet: Optional[Callable[[StreamPacket], Any]] = None,
        on_hello: Optional[Callable[[HelloFrame], Any]] = None,
        on_gap: Optional[Callable[[HelloFrame, int], Any]] = None,
        on_lagged: Optional[Callable[[StreamLaggedFrame], Any]] = None,
    ) -> int:
        """Continuously ingest packets from WS /ws/company/stream into SQLite WAL."""
        count = 0
        async for pkt in self.client.iter_stream(
            store=self.store,
            stop_event=stop_event,
            max_reconnects=max_reconnects,
            resync_on_reset=resync_on_reset,
            resync_on_gap=resync_on_gap,
            on_hello=on_hello,
            on_gap=on_gap,
            on_lagged=on_lagged,
        ):
            count += 1
            if on_packet is not None:
                res = on_packet(pkt)
                if asyncio.iscoroutine(res):
                    await res
        return count


__all__ = [
    "SpaceRaceStore",
    "StreamIngestor",
]
