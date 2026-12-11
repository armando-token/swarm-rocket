"""Simulator-verified shared archive and bounded <=3-cycle SessionContextManager."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

from .contracts import to_json_compatible
from .ledger import DurableLedger

_BANNED_PROSE_KEYS: frozenset[str] = frozenset(
    {
        "prose",
        "raw_text",
        "narrative",
        "llm_advice",
        "advice",
        "free_text",
        "commentary",
        "unverified_notes",
        "reasoning",
        "thinking",
        "prompt",
        "completion",
        "transcript",
        "conversation",
    }
)


class UnverifiedEntryError(ValueError):
    """Raised when attempting to store unverified prose or non-verified data in VerifiedArchive."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def make_strategy_hash(verified_steps: Sequence[str], failure_code: Optional[str] = None) -> str:
    payload = json.dumps(
        {"steps": list(verified_steps), "failure_code": failure_code},
        sort_keys=True,
        separators=(",", ":"),
    )
    return "strat-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _validate_no_prose(value: Any, path: str = "extra") -> None:
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_s = str(k).lower()
            if key_s in _BANNED_PROSE_KEYS:
                raise UnverifiedEntryError(f"Unverified prose field {k!r} rejected at {path}")
            _validate_no_prose(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _validate_no_prose(item, f"{path}[{idx}]")
    elif isinstance(value, str):
        if "\n" in value or len(value) > 96 or (" " in value.strip() and len(value.split()) > 3):
            raise UnverifiedEntryError(f"Unverified free-form prose string rejected at {path}: {value[:40]!r}")


@dataclass(frozen=True)
class VerifiedEntry:
    entry_id: str
    match_id: str
    milestone: int
    cycles: int
    energy_margin_kj: float
    strategy_hash: str
    failure_code: Optional[str] = None
    verified_steps: Tuple[str, ...] = ()
    created_utc: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@runtime_checkable
class VerifiedArchiveProtocol(Protocol):
    def record_verified(
        self,
        entry: Optional[VerifiedEntry] = None,
        *,
        match_id: Optional[str] = None,
        milestone: int = 0,
        cycles: int = 0,
        energy_margin_kj: float = 0.0,
        strategy_hash: Optional[str] = None,
        failure_code: Optional[str] = None,
        verified_steps: Sequence[str] = (),
        extra: Optional[Dict[str, Any]] = None,
        verified: bool = True,
    ) -> VerifiedEntry: ...

    def top_k(self, match_id: Optional[str] = None, k: int = 3) -> List[VerifiedEntry]: ...

    def count(self, match_id: Optional[str] = None) -> int: ...


class VerifiedArchive:
    """SQLite-backed archive storing strictly simulator-verified execution facts (zero unverified prose)."""

    def __init__(
        self,
        db_path: str = ":memory:",
        ledger: Optional[DurableLedger] = None,
        conn: Optional[sqlite3.Connection] = None,
    ) -> None:
        self._owns_conn = False
        if ledger is not None:
            self.conn = ledger.conn
            self.db_path = ledger.db_path
        elif conn is not None:
            self.conn = conn
            self.db_path = ":external:"
        else:
            self.db_path = str(db_path)
            if self.db_path != ":memory:":
                Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
            self.conn = sqlite3.connect(
                self.db_path, timeout=5.0, isolation_level=None, check_same_thread=False
            )
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA synchronous=NORMAL;")
            self.conn.execute("PRAGMA busy_timeout=3000;")
            self._owns_conn = True

        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS verified_archive (
                entry_id TEXT PRIMARY KEY,
                match_id TEXT NOT NULL,
                milestone INTEGER NOT NULL,
                cycles INTEGER NOT NULL,
                energy_margin_kj REAL NOT NULL,
                summary_json TEXT NOT NULL,
                created_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_va_match_rank
                ON verified_archive(match_id, milestone DESC, cycles ASC, energy_margin_kj DESC);
            """
        )

    def close(self) -> None:
        if self._owns_conn:
            self.conn.close()

    def record_verified(
        self,
        entry: Optional[VerifiedEntry] = None,
        *,
        match_id: Optional[str] = None,
        milestone: int = 0,
        cycles: int = 0,
        energy_margin_kj: float = 0.0,
        strategy_hash: Optional[str] = None,
        failure_code: Optional[str] = None,
        verified_steps: Sequence[str] = (),
        extra: Optional[Dict[str, Any]] = None,
        verified: bool = True,
        entry_id: Optional[str] = None,
    ) -> VerifiedEntry:
        """Persist a strictly simulator-verified entry; rejects unverified entries or free-form prose."""
        if not verified:
            raise UnverifiedEntryError("Cannot record unverified entry in VerifiedArchive")

        if entry is not None:
            if not isinstance(entry, VerifiedEntry):
                raise UnverifiedEntryError(
                    f"VerifiedArchive requires VerifiedEntry, got {type(entry).__name__}"
                )
            resolved = entry
        else:
            if not match_id:
                raise UnverifiedEntryError("match_id is required")
            steps_t = tuple(str(s) for s in verified_steps)
            s_hash = strategy_hash or make_strategy_hash(steps_t, failure_code)
            ts = _utc_now()
            e_id = entry_id or (
                "va-"
                + hashlib.sha256(
                    f"{match_id}:{milestone}:{cycles}:{energy_margin_kj:.3f}:{s_hash}:{failure_code}".encode(
                        "utf-8"
                    )
                ).hexdigest()[:16]
            )
            resolved = VerifiedEntry(
                entry_id=e_id,
                match_id=str(match_id),
                milestone=int(milestone),
                cycles=int(cycles),
                energy_margin_kj=float(energy_margin_kj),
                strategy_hash=str(s_hash),
                failure_code=str(failure_code) if failure_code is not None else None,
                verified_steps=steps_t,
                created_utc=ts,
                extra=dict(extra or {}),
            )

        # Structural validation: reject prose and invalid fields
        if resolved.milestone < 0 or resolved.cycles < 0:
            raise UnverifiedEntryError("milestone and cycles must be non-negative")
        if not resolved.strategy_hash or " " in resolved.strategy_hash:
            raise UnverifiedEntryError("strategy_hash must be a non-empty token without spaces")
        for step in resolved.verified_steps:
            if not step or " " in step or len(step) > 64:
                raise UnverifiedEntryError(f"Invalid verified step token: {step!r}")
        if resolved.failure_code is not None and (
            "\n" in resolved.failure_code or len(resolved.failure_code.split()) > 3
        ):
            raise UnverifiedEntryError(f"Invalid prose in failure_code: {resolved.failure_code!r}")
        _validate_no_prose(resolved.extra, path="extra")

        created = resolved.created_utc or _utc_now()
        if created != resolved.created_utc:
            resolved = VerifiedEntry(
                entry_id=resolved.entry_id,
                match_id=resolved.match_id,
                milestone=resolved.milestone,
                cycles=resolved.cycles,
                energy_margin_kj=resolved.energy_margin_kj,
                strategy_hash=resolved.strategy_hash,
                failure_code=resolved.failure_code,
                verified_steps=resolved.verified_steps,
                created_utc=created,
                extra=dict(resolved.extra),
            )

        summary = {
            "strategy_hash": resolved.strategy_hash,
            "failure_code": resolved.failure_code,
            "verified_steps": list(resolved.verified_steps),
            "extra": to_json_compatible(resolved.extra),
        }
        summary_json = json.dumps(summary, sort_keys=True)

        self.conn.execute("BEGIN IMMEDIATE;")
        try:
            self.conn.execute(
                """INSERT OR REPLACE INTO verified_archive (
                    entry_id, match_id, milestone, cycles, energy_margin_kj, summary_json, created_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    resolved.entry_id,
                    resolved.match_id,
                    resolved.milestone,
                    resolved.cycles,
                    resolved.energy_margin_kj,
                    summary_json,
                    created,
                ),
            )
            self.conn.execute("COMMIT;")
        except Exception:
            self.conn.execute("ROLLBACK;")
            raise
        return resolved

    def top_k(self, match_id: Optional[str] = None, k: int = 3) -> List[VerifiedEntry]:
        """Return top-k verified entries ordered by milestone DESC, cycles ASC, energy_margin_kj DESC."""
        limit = max(0, int(k))
        if limit == 0:
            return []
        if match_id is not None:
            rows = self.conn.execute(
                """SELECT entry_id, match_id, milestone, cycles, energy_margin_kj, summary_json, created_utc
                   FROM verified_archive
                   WHERE match_id = ?
                   ORDER BY milestone DESC, cycles ASC, energy_margin_kj DESC, entry_id ASC
                   LIMIT ?""",
                (str(match_id), limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """SELECT entry_id, match_id, milestone, cycles, energy_margin_kj, summary_json, created_utc
                   FROM verified_archive
                   ORDER BY milestone DESC, cycles ASC, energy_margin_kj DESC, entry_id ASC
                   LIMIT ?""",
                (limit,),
            ).fetchall()

        out: List[VerifiedEntry] = []
        for entry_id, m_id, milestone, cycles, e_margin, sum_json, created_utc in rows:
            summary = json.loads(sum_json)
            out.append(
                VerifiedEntry(
                    entry_id=str(entry_id),
                    match_id=str(m_id),
                    milestone=int(milestone),
                    cycles=int(cycles),
                    energy_margin_kj=float(e_margin),
                    strategy_hash=str(summary.get("strategy_hash", "")),
                    failure_code=summary.get("failure_code"),
                    verified_steps=tuple(str(s) for s in summary.get("verified_steps", ())),
                    created_utc=str(created_utc),
                    extra=dict(summary.get("extra", {})),
                )
            )
        return out

    def count(self, match_id: Optional[str] = None) -> int:
        if match_id is not None:
            row = self.conn.execute(
                "SELECT COUNT(*) FROM verified_archive WHERE match_id = ?", (str(match_id),)
            ).fetchone()
        else:
            row = self.conn.execute("SELECT COUNT(*) FROM verified_archive").fetchone()
        return int(row[0]) if row else 0


@dataclass
class _RoleSessionState:
    cycle_in_session: int = 0
    total_cycles: int = 0
    reset_count: int = 0
    seed_entries: Tuple[VerifiedEntry, ...] = ()
    facts: List[Dict[str, Any]] = field(default_factory=list)


class SessionContextManager:
    """Resets specialist/LLM context every <= 3 continuation cycles initialized from archive.top_k(3)."""

    def __init__(
        self,
        max_continuation_cycles: int = 3,
        archive: Optional[VerifiedArchiveProtocol] = None,
        top_k_init: int = 3,
    ) -> None:
        if max_continuation_cycles < 1 or max_continuation_cycles > 3:
            raise ValueError(
                f"max_continuation_cycles must be in [1, 3], got {max_continuation_cycles}"
            )
        self.max_continuation_cycles = int(max_continuation_cycles)
        self.archive = archive
        self.top_k_init = max(1, int(top_k_init))
        self._sessions: Dict[str, _RoleSessionState] = {}

    def begin_cycle(self, role: str, match_id: Optional[str] = None) -> Dict[str, Any]:
        st = self._sessions.get(role)
        if st is None:
            st = _RoleSessionState()
            self._sessions[role] = st

        did_reset = False
        if st.total_cycles == 0 or st.cycle_in_session >= self.max_continuation_cycles:
            st.cycle_in_session = 0
            st.facts = []
            st.reset_count += 1
            if self.archive is not None:
                entries = self.archive.top_k(match_id=match_id, k=self.top_k_init)
                if not entries and match_id is not None:
                    entries = self.archive.top_k(match_id=None, k=self.top_k_init)
                st.seed_entries = tuple(entries)
            else:
                st.seed_entries = ()
            did_reset = True

        st.cycle_in_session += 1
        st.total_cycles += 1
        return {
            "role": role,
            "reset": did_reset,
            "cycle_in_session": st.cycle_in_session,
            "total_cycles": st.total_cycles,
            "reset_count": st.reset_count,
            "top_k_context": [e.to_dict() for e in st.seed_entries],
            "facts": list(st.facts),
        }

    def record_fact(self, role: str, entry: VerifiedEntry) -> None:
        if not isinstance(entry, VerifiedEntry):
            raise UnverifiedEntryError("SessionContextManager accepts only VerifiedEntry facts (no raw prose)")
        _validate_no_prose(entry.extra, path="entry.extra")
        st = self._sessions.setdefault(role, _RoleSessionState())
        st.facts.append(entry.to_dict())

    def get_context(self, role: str) -> Dict[str, Any]:
        st = self._sessions.get(role)
        if st is None:
            return {
                "role": role,
                "cycle_in_session": 0,
                "total_cycles": 0,
                "reset_count": 0,
                "top_k_context": [],
                "facts": [],
            }
        return {
            "role": role,
            "cycle_in_session": st.cycle_in_session,
            "total_cycles": st.total_cycles,
            "reset_count": st.reset_count,
            "top_k_context": [e.to_dict() for e in st.seed_entries],
            "facts": list(st.facts),
        }
