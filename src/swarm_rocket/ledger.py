"""Durable SQLite WAL + append-only JSONL ledger for crash-safe swarm execution (Fix B5)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .contracts import ActionCommand, to_json_compatible


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class DurableLedger:
    """SQLite WAL (authoritative state & dedup) + flushed append-only JSONL mirror."""

    def __init__(self, db_path: str, jsonl_path: str, sync_mode: str = "NORMAL"):
        db_file = Path(db_path)
        if str(db_path) != ":memory:":
            db_file.parent.mkdir(parents=True, exist_ok=True)
        jsonl_file = Path(jsonl_path)
        jsonl_file.parent.mkdir(parents=True, exist_ok=True)

        self.db_path = str(db_path)
        self.jsonl_path = str(jsonl_path)
        self.conn = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None, check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute(f"PRAGMA synchronous={sync_mode};")
        self.conn.execute("PRAGMA busy_timeout=3000;")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS intents (
                action_id TEXT PRIMARY KEY,
                match_id TEXT NOT NULL,
                proposal_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                action_type TEXT NOT NULL,
                base_revision INTEGER NOT NULL,
                expires_at_tick INTEGER NOT NULL,
                energy_req_kj REAL NOT NULL,
                pre_state_json TEXT NOT NULL,
                expected_post_json TEXT NOT NULL,
                status TEXT NOT NULL,
                new_revision INTEGER,
                receipt_json TEXT,
                updated_utc TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS uq_prop ON intents(match_id, proposal_id);
            CREATE TABLE IF NOT EXISTS asset_quarantine (
                match_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                action_id TEXT NOT NULL,
                reason TEXT NOT NULL,
                quarantined_utc TEXT NOT NULL,
                PRIMARY KEY (match_id, asset_id)
            );
            CREATE TABLE IF NOT EXISTS verified_archive (
                entry_id TEXT PRIMARY KEY,
                match_id TEXT NOT NULL,
                milestone INTEGER NOT NULL,
                cycles INTEGER NOT NULL,
                energy_margin_kj REAL NOT NULL,
                summary_json TEXT NOT NULL,
                created_utc TEXT NOT NULL
            );
            """
        )

    def close(self) -> None:
        self.conn.close()

    def _append_jsonl(self, event: str, payload: Dict[str, Any]) -> None:
        record = {"ev": event, "ts": utc_now(), **to_json_compatible(payload)}
        with open(self.jsonl_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
            f.flush()

    def write_intent(self, cmd: ActionCommand, pre_state: Dict[str, Any]) -> Tuple[bool, str]:
        """Persist write-ahead intent prior to network dispatch (Fix B5: energy_kj)."""
        try:
            self.conn.execute("BEGIN IMMEDIATE;")
            if self.conn.execute(
                "SELECT 1 FROM asset_quarantine WHERE match_id=? AND asset_id=?",
                (cmd.match_id, cmd.asset_id),
            ).fetchone():
                self.conn.execute("ROLLBACK;")
                return False, "ASSET_QUARANTINED"
            if self.conn.execute(
                """SELECT 1 FROM intents
                   WHERE match_id=? AND asset_id=?
                   AND status IN ('INTENT_WRITTEN', 'IN_FLIGHT', 'IN_FLIGHT_ACKED')""",
                (cmd.match_id, cmd.asset_id),
            ).fetchone():
                self.conn.execute("ROLLBACK;")
                return False, "ASSET_LOCKED_IN_FLIGHT"

            if "energy_kwh" in cmd.resource_req and "energy_kj" not in cmd.resource_req:
                self.conn.execute("ROLLBACK;")
                raise KeyError("Non-canonical energy_kwh key in resource_req; expected SI energy_kj")

            energy_req_kj = float(cmd.resource_req.get("energy_kj", 0.0))
            base_rev = int(cmd.base_revision)
            self.conn.execute(
                """INSERT INTO intents (
                    action_id, match_id, proposal_id, asset_id, action_type,
                    base_revision, expires_at_tick, energy_req_kj,
                    pre_state_json, expected_post_json, status,
                    new_revision, receipt_json, updated_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INTENT_WRITTEN', NULL, NULL, ?)""",
                (
                    cmd.action_id,
                    cmd.match_id,
                    cmd.proposal_id,
                    cmd.asset_id,
                    cmd.action_type,
                    base_rev,
                    int(cmd.expires_at_tick),
                    energy_req_kj,
                    json.dumps(to_json_compatible(pre_state), sort_keys=True),
                    json.dumps(to_json_compatible(cmd.expected_post), sort_keys=True),
                    utc_now(),
                ),
            )
            self.conn.execute("COMMIT;")
            self._append_jsonl(
                "INTENT_WRITTEN",
                {
                    "action_id": cmd.action_id,
                    "match_id": cmd.match_id,
                    "asset_id": cmd.asset_id,
                    "base_rev": base_rev,
                    "energy_req_kj": energy_req_kj,
                },
            )
            return True, "OK"
        except sqlite3.IntegrityError:
            self.conn.execute("ROLLBACK;")
            return False, "DUPLICATE_PROPOSAL_OR_ACTION"

    def ensure_in_flight(self, cmd: ActionCommand) -> None:
        """Mark existing intent IN_FLIGHT or create one if SwarmAdapter runs standalone with ledger."""
        row = self.conn.execute("SELECT status FROM intents WHERE action_id=?", (cmd.action_id,)).fetchone()
        if row is None:
            ok, reason = self.write_intent(cmd, {"state_rev": cmd.base_revision})
            if not ok:
                return
        self.update_status(cmd.action_id, "IN_FLIGHT")

    def update_status(
        self,
        action_id: str,
        status: str,
        new_rev: Optional[int] = None,
        receipt: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.conn.execute("BEGIN IMMEDIATE;")
        self.conn.execute(
            "UPDATE intents SET status=?, new_revision=?, receipt_json=?, updated_utc=? WHERE action_id=?",
            (status, new_rev, json.dumps(to_json_compatible(receipt or {}), sort_keys=True), utc_now(), action_id),
        )
        self.conn.execute("COMMIT;")
        self._append_jsonl(status, {"action_id": action_id, "new_rev": new_rev, "evidence": receipt or {}})

    def quarantine(self, match_id: str, asset_id: str, action_id: str, reason: str) -> None:
        ts = utc_now()
        self.conn.execute("BEGIN IMMEDIATE;")
        self.conn.execute("UPDATE intents SET status='AMBIGUOUS_HALT', updated_utc=? WHERE action_id=?", (ts, action_id))
        self.conn.execute(
            "INSERT OR REPLACE INTO asset_quarantine (match_id, asset_id, action_id, reason, quarantined_utc) VALUES (?, ?, ?, ?, ?)",
            (match_id, asset_id, action_id, reason, ts),
        )
        self.conn.execute("COMMIT;")
        self._append_jsonl(
            "AMBIGUOUS_HALT",
            {"match_id": match_id, "asset_id": asset_id, "action_id": action_id, "reason": reason},
        )

    def clear_quarantine(self, match_id: str, asset_id: str) -> bool:
        self.conn.execute("BEGIN IMMEDIATE;")
        cur = self.conn.execute(
            "DELETE FROM asset_quarantine WHERE match_id=? AND asset_id=?",
            (match_id, asset_id),
        )
        self.conn.execute("COMMIT;")
        cleared = cur.rowcount > 0
        if cleared:
            self._append_jsonl("QUARANTINE_CLEARED", {"match_id": match_id, "asset_id": asset_id})
        return cleared

    def is_quarantined(self, match_id: str, asset_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM asset_quarantine WHERE match_id=? AND asset_id=?",
            (match_id, asset_id),
        ).fetchone()
        return row is not None

    def quarantined_assets(self, match_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT match_id, asset_id, action_id, reason, quarantined_utc FROM asset_quarantine WHERE match_id=?",
            (match_id,),
        ).fetchall()
        cols = ["match_id", "asset_id", "action_id", "reason", "quarantined_utc"]
        return [dict(zip(cols, r)) for r in rows]

    def has_active_intent(self, match_id: str, asset_id: str) -> bool:
        row = self.conn.execute(
            """SELECT 1 FROM intents
               WHERE match_id=? AND asset_id=?
               AND status IN ('INTENT_WRITTEN', 'IN_FLIGHT', 'IN_FLIGHT_ACKED')""",
            (match_id, asset_id),
        ).fetchone()
        return row is not None

    def get_intent(self, action_id: str) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            """SELECT action_id, match_id, proposal_id, asset_id, action_type,
                      base_revision, expires_at_tick, energy_req_kj,
                      pre_state_json, expected_post_json, status, new_revision, receipt_json, updated_utc
               FROM intents WHERE action_id=?""",
            (action_id,),
        ).fetchone()
        if row is None:
            return None
        cols = [
            "action_id",
            "match_id",
            "proposal_id",
            "asset_id",
            "action_type",
            "base_revision",
            "expires_at_tick",
            "energy_req_kj",
            "pre_state_json",
            "expected_post_json",
            "status",
            "new_revision",
            "receipt_json",
            "updated_utc",
        ]
        return dict(zip(cols, row))

    def unresolved(self, match_id: str) -> List[Dict[str, Any]]:
        """Return all intents needing reconciliation (including post-ACK pre-confirm IN_FLIGHT_ACKED)."""
        rows = self.conn.execute(
            """SELECT action_id, match_id, proposal_id, asset_id, action_type,
                      base_revision, expires_at_tick, energy_req_kj,
                      pre_state_json, expected_post_json, status, new_revision
               FROM intents
               WHERE match_id=? AND status IN ('INTENT_WRITTEN', 'IN_FLIGHT', 'IN_FLIGHT_ACKED')""",
            (match_id,),
        ).fetchall()
        cols = [
            "action_id",
            "match_id",
            "proposal_id",
            "asset_id",
            "action_type",
            "base_revision",
            "expires_at_tick",
            "energy_req_kj",
            "pre_state_json",
            "expected_post_json",
            "status",
            "new_revision",
        ]
        return [dict(zip(cols, r)) for r in rows]
