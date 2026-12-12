"""Team-owned read-only SQLite WAL Telemetry MCP Server for Space Race.

Implements the official Space Race recommendation:
"Expose a small team-owned MCP server over SQLite or PostgreSQL so your agents
query full match history at $0 DSN cost."

Features:
- Pure Python stdlib + sqlite3 (zero third-party runtime dependencies).
- MCP JSON-RPC 2.0 server (`initialize`, `notifications/initialized`, `ping`,
  `tools/list`, `tools/call`) supporting:
  1. Stdio transport (default):
     `uv run python -m swarm_rocket.spacerace.telemetry_mcp --db /data/spacerace.sqlite`
  2. Lightweight HTTP POST `/mcp` (+ GET `/health`) transport:
     `uv run python -m swarm_rocket.spacerace.telemetry_mcp --db /data/spacerace.sqlite --http-port 8090`
- Multi-layered strict read-only SQLite enforcement:
  1. `sqlite3.connect(uri, uri=True)` with forced `?mode=ro` (never creates/writes DB).
  2. `PRAGMA query_only = ON` on every connection.
  3. C-level `sqlite3` authorizer denying all DML/DDL/PRAGMA/ATTACH/transaction actions.
  4. Lexical SQL validator for `query_sql_readonly` permitting only single `SELECT`/`WITH`.
  5. VM step limit progress handler guarding against runaway recursive queries.
- Secret redaction on all outputs and errors.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import logging
import os
import re
import sqlite3
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import (
    Any,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Protocol & Policy Constants
# ---------------------------------------------------------------------------

JSONRPC_VERSION: str = "2.0"
DEFAULT_MCP_PROTOCOL_VERSION: str = "2025-03-26"
SUPPORTED_MCP_PROTOCOL_VERSIONS: frozenset[str] = frozenset(
    {"2024-11-05", "2025-03-26", "2025-06-18"}
)

SERVER_NAME: str = "spacerace-telemetry-mcp"
SERVER_VERSION: str = "1.0.0"

DEFAULT_SQL_LIMIT: int = 200
MAX_SQL_LIMIT: int = 1000
MAX_SQL_LENGTH: int = 16_384
DEFAULT_MAX_VM_STEPS: int = 500_000
MAX_HTTP_BODY_BYTES: int = 1_048_576  # 1 MiB

STREAM_PACKET_KINDS: Tuple[str, ...] = (
    "action_receipt",
    "command_queued",
    "telemetry_pulse",
    "recon_geoscan",
    "assay_discovery",
    "flight_playback",
    "order_fill",
    "event",
    "dm_received",
)

KNOWN_STORE_TABLES: Tuple[str, ...] = (
    "stream_cursor",
    "stream_packets",
    "action_receipts",
    "flight_playbacks",
    "geoscan_cells",
    "assay_discoveries",
    "events",
    "order_fills",
    "direct_messages",
    "company_state_snapshots",
    "market_snapshots",
    "epoch_transitions",
    "mission_workflows",
    "mission_transitions",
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

# Standard JSON-RPC 2.0 Error Codes
ERR_PARSE_ERROR: int = -32700
ERR_INVALID_REQUEST: int = -32600
ERR_METHOD_NOT_FOUND: int = -32601
ERR_INVALID_PARAMS: int = -32602
ERR_INTERNAL_ERROR: int = -32603

# Forbidden unquoted SQL keywords in read-only SELECT/WITH queries
FORBIDDEN_SQL_KEYWORDS: frozenset[str] = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "CREATE",
        "ATTACH",
        "DETACH",
        "PRAGMA",
        "VACUUM",
        "REINDEX",
        "BEGIN",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "RELEASE",
        "ANALYZE",
        "EXPLAIN",
        "GRANT",
        "REVOKE",
        "TRIGGER",
        "MERGE",
        "UPSERT",
        "LOAD_EXTENSION",
    }
)

_FORBIDDEN_SQLITE_FUNCTIONS: frozenset[str] = frozenset(
    {"load_extension", "fts3_tokenizer", "edit"}
)

_ALLOWED_SQLITE_ACTIONS: frozenset[int] = frozenset(
    {
        sqlite3.SQLITE_SELECT,
        sqlite3.SQLITE_READ,
        sqlite3.SQLITE_FUNCTION,
        getattr(sqlite3, "SQLITE_RECURSIVE", 33),
    }
)

# ---------------------------------------------------------------------------
# Secret Redaction
# ---------------------------------------------------------------------------

_SECRET_TEXT_PATTERNS: Tuple[Tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE), "Bearer <REDACTED>"),
    (re.compile(r"\bsr-[A-Za-z0-9._~+/=-]+"), "sr-<REDACTED>"),
    (re.compile(r"\bwst-[A-Za-z0-9._~+/=-]+"), "wst-<REDACTED>"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9._~+/=-]+"), "sk-ant-<REDACTED>"),
    (re.compile(r"([?&](?:token|ticket|gate|api_key|key)=)[^&\s\"']+"), r"\1<REDACTED>"),
    (re.compile(r"(X-API-Key\s*:\s*)\S+", re.IGNORECASE), r"\1<REDACTED>"),
    (re.compile(r"(Authorization\s*:\s*)\S+(?:\s+\S+)?", re.IGNORECASE), r"\1<REDACTED>"),
)

_SECRET_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "token",
        "api_token",
        "api_key",
        "secret",
        "password",
        "passcode",
        "gate_password",
        "authorization",
        "x-api-key",
        "spacerace_api_token",
        "anthropic_api_key",
        "durable_api_token",
        "spacerace_admin_token",
        "bearer_token",
        "access_token",
        "refresh_token",
        "private_key",
        "sr_gate",
    }
)


def redact_secrets(text: str) -> str:
    """Strip Space Race tokens, WS tickets, Anthropic keys, and auth headers from text."""
    out = str(text)
    for pattern, repl in _SECRET_TEXT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def sanitize_value(value: Any) -> Any:
    """Recursively redact secrets and convert values into JSON-safe types."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        try:
            return redact_secrets(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return {"_blob_base64": base64.b64encode(raw).decode("ascii")}
    if isinstance(value, Mapping):
        sanitized: Dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _SECRET_FIELD_NAMES:
                sanitized[key_str] = "<REDACTED>"
            else:
                sanitized[key_str] = sanitize_value(v)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [sanitize_value(item) for item in value]
    return redact_secrets(str(value))


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class TelemetryMCPError(Exception):
    """Base exception for read-only telemetry MCP errors."""


class ReadOnlyDatabaseError(TelemetryMCPError):
    """Raised when opening or reading the SQLite database fails."""


class SQLValidationError(TelemetryMCPError):
    """Raised when a SQL query violates strict read-only policy."""


# ---------------------------------------------------------------------------
# Strict Read-Only SQLite URI, Authorizer & SQL Validator
# ---------------------------------------------------------------------------


def build_readonly_sqlite_uri(db_path: Union[str, Path]) -> str:
    """Build a strict `file:///...?mode=ro` SQLite URI from a filesystem path.

    Rejects `:memory:` and strips any caller-provided URI query parameters so
    `mode=rw` or `mode=rwc` can never be smuggled into `sqlite3.connect`.
    """
    raw = str(db_path).strip()
    if not raw:
        raise ValueError("Database path must be non-empty")
    if raw == ":memory:":
        raise ValueError("Read-only telemetry MCP server requires a filesystem SQLite path, not :memory:")

    if raw.startswith("file:"):
        parsed = urlsplit(raw)
        if parsed.path == ":memory:" or parsed.netloc == ":memory:":
            raise ValueError("Read-only telemetry MCP server does not allow :memory: URIs")
        fs_path = unquote(parsed.path)
        if not fs_path:
            raise ValueError(f"Invalid SQLite file URI: {redact_secrets(raw)}")
        resolved = Path(fs_path).expanduser().resolve()
    else:
        resolved = Path(raw).expanduser().resolve()

    return f"{resolved.as_uri()}?mode=ro"


def _resolve_db_filesystem_path(db_path: Union[str, Path]) -> Path:
    """Resolve `db_path` (plain path or file: URI) to a filesystem Path."""
    uri = build_readonly_sqlite_uri(db_path)
    parsed = urlsplit(uri)
    return Path(unquote(parsed.path))


def _readonly_sqlite_authorizer(
    action: int,
    arg1: Optional[str],
    arg2: Optional[str],
    dbname: Optional[str],
    source: Optional[str],
) -> int:
    """SQLite C-level authorizer allowing strictly read-only SELECT execution."""
    if action in _ALLOWED_SQLITE_ACTIONS:
        if action == sqlite3.SQLITE_FUNCTION and (arg2 or "").lower() in _FORBIDDEN_SQLITE_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _tokenize_sql(sql: str) -> List[Tuple[str, str, int]]:
    """Lex SQL into `(kind, value, pos)` tokens while skipping comments & whitespace.

    Token kinds:
    - 'word': unquoted identifier or SQL keyword
    - 'semi': semicolon `;`
    - 'string': single-quoted SQL string literal
    - 'qident': double-quoted, backtick-quoted, or bracket-quoted identifier
    - 'other': numbers, punctuation, operators
    """
    tokens: List[Tuple[str, str, int]] = []
    n = len(sql)
    i = 0

    while i < n:
        ch = sql[i]

        # Whitespace
        if ch.isspace():
            i += 1
            continue

        # Line comment: -- ... \n
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            continue

        # Block comment: /* ... */
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                raise SQLValidationError("Unterminated SQL block comment '/*'")
            i = end + 2
            continue

        # Single-quoted string literal ('...' with '' escapes)
        if ch == "'":
            start = i
            i += 1
            closed = False
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise SQLValidationError("Unterminated SQL string literal")
            tokens.append(("string", sql[start:i], start))
            continue

        # Double-quoted or backtick-quoted identifier
        if ch in ('"', "`"):
            quote = ch
            start = i
            i += 1
            closed = False
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise SQLValidationError(f"Unterminated SQL quoted identifier ({quote})")
            tokens.append(("qident", sql[start:i], start))
            continue

        # Bracket-quoted identifier [col]
        if ch == "[":
            end = sql.find("]", i + 1)
            if end == -1:
                raise SQLValidationError("Unterminated SQL bracket identifier '['")
            tokens.append(("qident", sql[i : end + 1], i))
            i = end + 1
            continue

        # Semicolon
        if ch == ";":
            tokens.append(("semi", ";", i))
            i += 1
            continue

        # Word (keyword or unquoted identifier)
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] == "_"):
                i += 1
            tokens.append(("word", sql[start:i], start))
            continue

        # Other single character (digits, operators, parens, commas, etc.)
        tokens.append(("other", ch, i))
        i += 1

    return tokens


def validate_readonly_sql(sql: str) -> str:
    """Validate that `sql` is a single strictly read-only `SELECT` or `WITH` statement.

    Returns the validated SQL string with any optional single trailing semicolon stripped.
    Raises `SQLValidationError` on any mutation, PRAGMA, ATTACH, DDL, or multi-statement SQL.
    """
    if not isinstance(sql, str):
        raise SQLValidationError("SQL query must be a string")
    if len(sql) > MAX_SQL_LENGTH:
        raise SQLValidationError(f"SQL query exceeds maximum length of {MAX_SQL_LENGTH} characters")

    tokens = _tokenize_sql(sql)
    if not tokens:
        raise SQLValidationError("SQL query is empty")

    # Enforce at most a single trailing semicolon (rejects multi-statement queries)
    semi_indices = [idx for idx, tok in enumerate(tokens) if tok[0] == "semi"]
    cleaned_sql = sql
    if semi_indices:
        if len(semi_indices) > 1 or semi_indices[0] != len(tokens) - 1:
            raise SQLValidationError(
                "Multiple SQL statements are forbidden; submit a single SELECT or WITH query"
            )
        semi_pos = tokens[-1][2]
        cleaned_sql = sql[:semi_pos].strip()
        tokens = tokens[:-1]
        if not tokens:
            raise SQLValidationError("SQL query is empty")
    else:
        cleaned_sql = sql.strip()

    first_kind, first_val, _ = tokens[0]
    first_upper = first_val.upper()
    if first_kind != "word" or first_upper not in ("SELECT", "WITH"):
        raise SQLValidationError(
            f"Only read-only SELECT or WITH queries are permitted; rejected statement starting with {first_val!r}"
        )

    # Reject forbidden DDL/DML/PRAGMA/ATTACH/transaction keywords anywhere outside quotes/comments
    for idx, (tok_kind, tok_val, _) in enumerate(tokens):
        if tok_kind != "word":
            continue
        upper = tok_val.upper()
        if upper in FORBIDDEN_SQL_KEYWORDS:
            raise SQLValidationError(
                f"Forbidden SQL keyword {upper!r} rejected in strictly read-only query"
            )
        if upper.startswith("PRAGMA_"):
            raise SQLValidationError(
                f"PRAGMA table-valued function {tok_val!r} is not permitted in read-only queries"
            )
        if upper == "REPLACE":
            # Allow scalar string function `replace(x, y, z)`, reject DML `REPLACE INTO` / `OR REPLACE`
            next_tok = tokens[idx + 1] if idx + 1 < len(tokens) else None
            prev_tok = tokens[idx - 1] if idx > 0 else None
            if (next_tok and next_tok[0] == "word" and next_tok[1].upper() == "INTO") or (
                prev_tok and prev_tok[0] == "word" and prev_tok[1].upper() == "OR"
            ):
                raise SQLValidationError(
                    "Forbidden SQL mutation 'REPLACE INTO' rejected in strictly read-only query"
                )

    return cleaned_sql


# ---------------------------------------------------------------------------
# Strict Argument Helpers
# ---------------------------------------------------------------------------


def _require_opt_str(args: Mapping[str, Any], key: str) -> Optional[str]:
    val = args.get(key)
    if val is None:
        return None
    if not isinstance(val, str):
        raise ValueError(f"Parameter {key!r} must be a string")
    return val


def _require_opt_int(
    args: Mapping[str, Any],
    key: str,
    *,
    default: Optional[int] = None,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
) -> Optional[int]:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, int) or isinstance(val, bool):
        raise ValueError(f"Parameter {key!r} must be an integer")
    if min_value is not None and val < min_value:
        raise ValueError(f"Parameter {key!r} must be >= {min_value}")
    if max_value is not None and val > max_value:
        raise ValueError(f"Parameter {key!r} must be <= {max_value}")
    return val


def _require_opt_bool(args: Mapping[str, Any], key: str, *, default: bool = False) -> bool:
    val = args.get(key)
    if val is None:
        return default
    if not isinstance(val, bool):
        raise ValueError(f"Parameter {key!r} must be a boolean")
    return val


def _reject_unknown_args(args: Mapping[str, Any], allowed: Set[str]) -> None:
    unknown = sorted(set(args.keys()) - allowed)
    if unknown:
        raise ValueError(f"Unknown tool argument(s): {', '.join(unknown)}")


def _safe_json_loads(raw: Optional[str]) -> Any:
    if raw is None:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {"_raw": redact_secrets(raw)}


# ---------------------------------------------------------------------------
# Read-Only Telemetry SQLite Repository
# ---------------------------------------------------------------------------


class ReadOnlyTelemetryDB:
    """Strictly read-only query layer over SpaceRaceStore's SQLite WAL database."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        busy_timeout_ms: int = 5000,
        max_vm_steps: int = DEFAULT_MAX_VM_STEPS,
        default_sql_limit: int = DEFAULT_SQL_LIMIT,
        max_sql_limit: int = MAX_SQL_LIMIT,
    ) -> None:
        self.db_uri: str = build_readonly_sqlite_uri(db_path)
        self.db_path: Path = _resolve_db_filesystem_path(db_path)
        self.busy_timeout_ms: int = max(100, int(busy_timeout_ms))
        self.max_vm_steps: int = max(10_000, int(max_vm_steps))
        self.default_sql_limit: int = max(1, int(default_sql_limit))
        self.max_sql_limit: int = max(self.default_sql_limit, int(max_sql_limit))

    def db_exists(self) -> bool:
        return self.db_path.is_file()

    @contextlib.contextmanager
    def _connect_readonly(self) -> Iterator[sqlite3.Connection]:
        """Open a fresh read-only connection and always close it to avoid WAL checkpoint stalls."""
        if not self.db_path.is_file():
            raise ReadOnlyDatabaseError(
                f"SQLite telemetry database not found at {self.db_path.name}; "
                "start the Space Race ingestor/daemon first"
            )
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(
                self.db_uri,
                uri=True,
                timeout=self.busy_timeout_ms / 1000.0,
                isolation_level=None,  # autocommit read-only mode
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only = ON;")
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
            conn.set_authorizer(_readonly_sqlite_authorizer)

            step_counter = [0]
            step_chunk = 10_000
            max_steps = self.max_vm_steps

            def _progress() -> int:
                step_counter[0] += step_chunk
                return 1 if step_counter[0] > max_steps else 0

            conn.set_progress_handler(_progress, step_chunk)
            yield conn
        except sqlite3.OperationalError as exc:
            msg = str(exc)
            if "interrupted" in msg.lower():
                raise ReadOnlyDatabaseError(
                    f"Query aborted after exceeding {self.max_vm_steps} SQLite VM steps"
                ) from exc
            raise ReadOnlyDatabaseError(redact_secrets(f"SQLite operational error: {msg}")) from exc
        except sqlite3.DatabaseError as exc:
            raise ReadOnlyDatabaseError(redact_secrets(f"SQLite error: {exc}")) from exc
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.set_progress_handler(None, 0)
                    conn.set_authorizer(None)
                    conn.close()

    @staticmethod
    def _existing_tables(conn: sqlite3.Connection) -> Set[str]:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        ).fetchall()
        return {str(r["name"]) for r in rows}

    @staticmethod
    def _table_columns(conn: sqlite3.Connection, table: str) -> Set[str]:
        if table not in KNOWN_STORE_TABLES:
            raise ValueError(f"Unexpected table name: {table!r}")
        cur = conn.execute(f"SELECT * FROM {table} LIMIT 0")
        return {str(col[0]) for col in (cur.description or ())}

    # -----------------------------------------------------------------------
    # Tool 1: telemetry_summary
    # -----------------------------------------------------------------------

    def telemetry_summary(self, *, include_fleet_details: bool = True) -> Dict[str, Any]:
        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)

            # 1. Stream cursor
            stream_epoch = 0
            last_seq = 0
            last_tick = 0
            cursor_updated_at: Optional[str] = None
            if "stream_cursor" in tables:
                cur_row = conn.execute(
                    "SELECT stream_epoch, last_seq, last_tick, updated_at "
                    "FROM stream_cursor WHERE id = 1"
                ).fetchone()
                if cur_row is not None:
                    stream_epoch = int(cur_row["stream_epoch"])
                    last_seq = int(cur_row["last_seq"])
                    last_tick = int(cur_row["last_tick"])
                    cursor_updated_at = cur_row["updated_at"]

            # 2. Packet counts & tick range
            packets_by_kind: Dict[str, int] = {}
            total_packets = 0
            tick_count = 0
            min_tick: Optional[int] = None
            max_tick: Optional[int] = None

            if "stream_packets" in tables:
                kind_rows = conn.execute(
                    "SELECT kind, COUNT(*) AS cnt FROM stream_packets GROUP BY kind ORDER BY cnt DESC, kind ASC"
                ).fetchall()
                packets_by_kind = {str(r["kind"]): int(r["cnt"]) for r in kind_rows}
                total_packets = sum(packets_by_kind.values())

                tick_row = conn.execute(
                    "SELECT COUNT(DISTINCT tick) AS tick_cnt, MIN(tick) AS min_t, MAX(tick) AS max_t "
                    "FROM stream_packets"
                ).fetchone()
                if tick_row is not None:
                    tick_count = int(tick_row["tick_cnt"] or 0)
                    min_tick = int(tick_row["min_t"]) if tick_row["min_t"] is not None else None
                    max_tick = int(tick_row["max_t"]) if tick_row["max_t"] is not None else None

                # Fallback cursor if stream_cursor row hasn't been populated
                if total_packets > 0 and stream_epoch == 0 and last_seq == 0:
                    fb = conn.execute(
                        "SELECT stream_epoch, seq, tick FROM stream_packets "
                        "ORDER BY stream_epoch DESC, seq DESC LIMIT 1"
                    ).fetchone()
                    if fb is not None:
                        stream_epoch = int(fb["stream_epoch"])
                        last_seq = int(fb["seq"])
                        last_tick = int(fb["tick"])

            # 3. Known table counts
            table_counts: Dict[str, int] = {}
            for tbl in KNOWN_STORE_TABLES:
                if tbl == "stream_cursor" or tbl not in tables:
                    continue
                cnt_row = conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
                table_counts[tbl] = int(cnt_row["c"]) if cnt_row else 0

            # 4. Health alert counts
            failed_receipts = 0
            if "action_receipts" in tables:
                r_fail = conn.execute(
                    "SELECT COUNT(*) AS c FROM action_receipts WHERE ok = 0"
                ).fetchone()
                failed_receipts = int(r_fail["c"]) if r_fail else 0

            failed_flights = 0
            if "flight_playbacks" in tables:
                ok_outcomes = sorted(SUCCESS_FLIGHT_OUTCOMES)
                placeholders = ", ".join("?" for _ in ok_outcomes)
                f_fail = conn.execute(
                    f"SELECT COUNT(*) AS c FROM flight_playbacks "
                    f"WHERE outcome IS NOT NULL AND LOWER(outcome) NOT IN ({placeholders})",
                    ok_outcomes,
                ).fetchone()
                failed_flights = int(f_fail["c"]) if f_fail else 0

            warning_events = 0
            if "events" in tables:
                e_warn = conn.execute(
                    "SELECT COUNT(*) AS c FROM events "
                    "WHERE LOWER(COALESCE(severity, '')) IN ('warning', 'error', 'critical', 'fatal')"
                ).fetchone()
                warning_events = int(e_warn["c"]) if e_warn else 0

            # 5. Latest company cash / NEV / fleet summary
            company_summary, fleet_summary = self._build_company_and_fleet_summary(
                conn, tables, include_fleet_details=include_fleet_details
            )

            return sanitize_value(
                {
                    "dsn_cost_usd": 0.0,
                    "read_only": True,
                    "cursor": {
                        "stream_epoch": stream_epoch,
                        "seq": last_seq,
                        "last_tick": last_tick,
                        "updated_at": cursor_updated_at,
                    },
                    "stream_epoch": stream_epoch,
                    "last_seq": last_seq,
                    "last_tick": last_tick,
                    "tick_count": tick_count,
                    "min_tick": min_tick,
                    "max_tick": max_tick,
                    "total_packets": total_packets,
                    "packets_by_kind": packets_by_kind,
                    "table_counts": table_counts,
                    "health_alerts": {
                        "failed_receipts": failed_receipts,
                        "failed_flights": failed_flights,
                        "warning_or_error_events": warning_events,
                    },
                    "company": company_summary,
                    "fleet": fleet_summary,
                }
            )

    def _build_company_and_fleet_summary(
        self,
        conn: sqlite3.Connection,
        tables: Set[str],
        *,
        include_fleet_details: bool,
    ) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
        latest_snap: Optional[Dict[str, Any]] = None
        latest_pulse: Optional[Dict[str, Any]] = None
        latest_full: Optional[Dict[str, Any]] = None

        if "company_state_snapshots" in tables:
            row = conn.execute(
                """SELECT tick, source, company_id, cash_usd, credit_debt, payload_json, recorded_at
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
            if row is not None:
                latest_snap = {
                    "tick": int(row["tick"]),
                    "source": str(row["source"]),
                    "company_id": row["company_id"],
                    "cash_usd": row["cash_usd"],
                    "credit_debt": row["credit_debt"],
                    "payload": _safe_json_loads(row["payload_json"]),
                    "recorded_at": row["recorded_at"],
                }

            pulse_row = conn.execute(
                """SELECT tick, source, company_id, cash_usd, credit_debt, payload_json, recorded_at
                   FROM company_state_snapshots
                   WHERE source = 'telemetry_pulse'
                   ORDER BY tick DESC, id DESC
                   LIMIT 1"""
            ).fetchone()
            if pulse_row is not None:
                latest_pulse = {
                    "tick": int(pulse_row["tick"]),
                    "source": str(pulse_row["source"]),
                    "company_id": pulse_row["company_id"],
                    "cash_usd": pulse_row["cash_usd"],
                    "credit_debt": pulse_row["credit_debt"],
                    "payload": _safe_json_loads(pulse_row["payload_json"]),
                    "recorded_at": pulse_row["recorded_at"],
                }

            full_row = conn.execute(
                """SELECT tick, source, company_id, cash_usd, credit_debt, payload_json, recorded_at
                   FROM company_state_snapshots
                   WHERE source IN ('state', 'telemetry_full', 'telemetry_compact', 'whoami')
                   ORDER BY tick DESC, id DESC
                   LIMIT 1"""
            ).fetchone()
            if full_row is not None:
                latest_full = {
                    "tick": int(full_row["tick"]),
                    "source": str(full_row["source"]),
                    "company_id": full_row["company_id"],
                    "cash_usd": full_row["cash_usd"],
                    "credit_debt": full_row["credit_debt"],
                    "payload": _safe_json_loads(full_row["payload_json"]),
                    "recorded_at": full_row["recorded_at"],
                }

        def _extract_nev(payload: Any) -> Optional[float]:
            if not isinstance(payload, Mapping):
                return None
            for k in ("net_economic_value", "nev", "nev_usd"):
                val = payload.get(k)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    return float(val)
            score = payload.get("score")
            if isinstance(score, Mapping):
                for k in ("net_economic_value", "nev", "nev_usd"):
                    val = score.get(k)
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        return float(val)
            return None

        def _first_present(snaps: Sequence[Optional[Dict[str, Any]]], key: str) -> Any:
            for snap in snaps:
                if not snap:
                    continue
                payload = snap.get("payload")
                if isinstance(payload, Mapping) and payload.get(key) is not None:
                    return payload.get(key)
            return None

        ordered_snaps = [latest_snap, latest_pulse, latest_full]
        company_id: Optional[str] = None
        for s in ordered_snaps:
            if s and s.get("company_id"):
                company_id = str(s["company_id"])
                break
            if s and isinstance(s.get("payload"), Mapping) and s["payload"].get("company_id"):
                company_id = str(s["payload"]["company_id"])
                break
        if company_id is None:
            for tbl in ("action_receipts", "flight_playbacks", "events"):
                if tbl in tables:
                    cid_row = conn.execute(
                        f"SELECT company_id FROM {tbl} WHERE company_id IS NOT NULL "
                        "ORDER BY tick DESC LIMIT 1"
                    ).fetchone()
                    if cid_row is not None and cid_row["company_id"]:
                        company_id = str(cid_row["company_id"])
                        break

        # Look up NEV / rank from leaderboard market snapshot (also preferred if newer tick)
        leaderboard_nev: Optional[float] = None
        leaderboard_tick: int = -1
        leaderboard_rank: Optional[int] = None
        leaderboard_assets_val: Optional[float] = None
        if "market_snapshots" in tables:
            lb_row = conn.execute(
                """SELECT tick, payload_json FROM market_snapshots
                   WHERE kind = 'leaderboard'
                   ORDER BY tick DESC, id DESC LIMIT 1"""
            ).fetchone()
            if lb_row is not None:
                leaderboard_tick = int(lb_row["tick"])
                lb_payload = _safe_json_loads(lb_row["payload_json"])
                entries = lb_payload.get("leaderboard") if isinstance(lb_payload, Mapping) else None
                if isinstance(entries, list):
                    matched_entry: Optional[Mapping[str, Any]] = None
                    for entry in entries:
                        if not isinstance(entry, Mapping):
                            continue
                        ent_cid = entry.get("company_id") or (
                            entry.get("company", {}).get("id")
                            if isinstance(entry.get("company"), Mapping)
                            else None
                        )
                        if company_id and ent_cid == company_id:
                            matched_entry = entry
                            break
                        if matched_entry is None and company_id is None and (
                            entry.get("cash_usd") is not None
                            or (
                                isinstance(entry.get("score"), Mapping)
                                and entry["score"].get("cash_usd") is not None
                            )
                        ):
                            matched_entry = entry
                    if matched_entry is not None:
                        leaderboard_nev = _extract_nev(matched_entry)
                        if isinstance(matched_entry.get("rank"), int):
                            leaderboard_rank = int(matched_entry["rank"])
                        score_obj = matched_entry.get("score")
                        if isinstance(score_obj, Mapping):
                            av = score_obj.get("physical_off_earth_assets_value")
                            if isinstance(av, (int, float)):
                                leaderboard_assets_val = float(av)

        nev_val: Optional[float] = None
        nev_tick: int = -1
        for s in ordered_snaps:
            if s is not None:
                candidate = _extract_nev(s.get("payload"))
                if candidate is not None and int(s["tick"]) >= nev_tick:
                    nev_val = candidate
                    nev_tick = int(s["tick"])
        if leaderboard_nev is not None and (nev_val is None or leaderboard_tick > nev_tick):
            nev_val = leaderboard_nev

        company_summary: Optional[Dict[str, Any]] = None
        if latest_snap is not None:
            payload0 = latest_snap.get("payload") if isinstance(latest_snap.get("payload"), Mapping) else {}
            cash_usd = latest_snap.get("cash_usd")
            if cash_usd is None and isinstance(payload0, Mapping):
                c_raw = payload0.get("cash_usd", payload0.get("cash"))
                cash_usd = float(c_raw) if isinstance(c_raw, (int, float)) else None
            credit_debt = latest_snap.get("credit_debt")
            if credit_debt is None and isinstance(payload0, Mapping):
                d_raw = payload0.get("credit_debt")
                credit_debt = float(d_raw) if isinstance(d_raw, (int, float)) else None

            assets_val = _first_present(ordered_snaps, "physical_off_earth_assets_value")
            if assets_val is None:
                assets_val = leaderboard_assets_val

            company_summary = {
                "company_id": company_id,
                "tick": latest_snap["tick"],
                "snapshot_source": latest_snap["source"],
                "recorded_at": latest_snap["recorded_at"],
                "cash_usd": cash_usd,
                "credit_debt": credit_debt,
                "net_economic_value": nev_val,
                "physical_off_earth_assets_value": assets_val,
                "beamed_power_revenue_usd": _first_present(ordered_snaps, "beamed_power_revenue_usd"),
                "orbital_compute_revenue_usd": _first_present(ordered_snaps, "orbital_compute_revenue_usd"),
                "leaderboard_rank": leaderboard_rank,
                "home_spaceport_id": _first_present(ordered_snaps, "home_spaceport_id"),
                "home_weather": _first_present(ordered_snaps, "home_weather"),
            }

        # Build fleet summary from latest snapshot containing assemblies
        assemblies_raw: Any = None
        for s in ordered_snaps:
            if s and isinstance(s.get("payload"), Mapping) and s["payload"].get("assemblies") is not None:
                assemblies_raw = s["payload"].get("assemblies")
                break

        assemblies_list: List[Dict[str, Any]] = []
        if isinstance(assemblies_raw, list):
            assemblies_list = [dict(a) for a in assemblies_raw if isinstance(a, Mapping)]
        elif isinstance(assemblies_raw, Mapping):
            for aid, a in assemblies_raw.items():
                if isinstance(a, Mapping):
                    entry = dict(a)
                    entry.setdefault("assembly_id", str(aid))
                    assemblies_list.append(entry)

        by_link_tier: Dict[str, int] = {}
        by_node: Dict[str, int] = {}
        faulted_ids: List[str] = []
        low_health_count = 0
        counted_in_transit = 0
        preview: List[Dict[str, Any]] = []

        for asm in assemblies_list:
            aid = str(asm.get("assembly_id") or asm.get("id") or "unknown")
            tier = str(asm.get("link_tier") or "unknown")
            by_link_tier[tier] = by_link_tier.get(tier, 0) + 1

            node = str(asm.get("node_id") or asm.get("location") or "unknown")
            by_node[node] = by_node.get(node, 0) + 1

            in_transit = bool(asm.get("in_transit", False))
            if in_transit:
                counted_in_transit += 1

            has_fault = bool(asm.get("has_fault", asm.get("fault_flag", False)))
            if has_fault:
                faulted_ids.append(aid)

            health = asm.get("health")
            health_bucket = str(asm.get("health_bucket") or "").lower()
            if (isinstance(health, (int, float)) and health < 0.7) or health_bucket in (
                "degraded",
                "critical",
                "damaged",
            ):
                low_health_count += 1

            if include_fleet_details and len(preview) < 25:
                preview.append(
                    {
                        "assembly_id": aid,
                        "label": asm.get("label"),
                        "node_id": asm.get("node_id"),
                        "in_transit": in_transit,
                        "link_tier": asm.get("link_tier"),
                        "health": health,
                        "health_bucket": asm.get("health_bucket"),
                        "bus_temp_k": asm.get("bus_temp_k"),
                        "fuel_t": asm.get("fuel_t"),
                        "battery_kwh": asm.get("battery_kwh"),
                        "has_fault": has_fault,
                        "status": asm.get("status"),
                    }
                )

        in_transit_field = _first_present(ordered_snaps, "in_transit_count")
        if in_transit_field is None:
            transits = _first_present(ordered_snaps, "transits")
            if isinstance(transits, list):
                in_transit_field = len(transits)
            else:
                in_transit_field = counted_in_transit

        cmd_queue_len = _first_present(ordered_snaps, "command_queue_len")
        if cmd_queue_len is None:
            cq = _first_present(ordered_snaps, "command_queue")
            if isinstance(cq, list):
                cmd_queue_len = len(cq)
            else:
                cmd_queue_len = 0

        fleet_summary: Dict[str, Any] = {
            "total_assemblies": len(assemblies_list),
            "in_transit_count": int(in_transit_field) if isinstance(in_transit_field, int) else counted_in_transit,
            "command_queue_len": int(cmd_queue_len) if isinstance(cmd_queue_len, int) else 0,
            "by_link_tier": by_link_tier,
            "by_node": by_node,
            "faulted_count": len(faulted_ids),
            "faulted_assembly_ids": faulted_ids,
            "low_health_count": low_health_count,
        }
        if include_fleet_details:
            fleet_summary["assemblies"] = preview

        return company_summary, fleet_summary

    # -----------------------------------------------------------------------
    # Tool 2: query_packets
    # -----------------------------------------------------------------------

    def query_packets(
        self,
        *,
        kind: Optional[str] = None,
        min_tick: Optional[int] = None,
        max_tick: Optional[int] = None,
        stream_epoch: Optional[int] = None,
        after_seq: Optional[int] = None,
        order: str = "desc",
        limit: int = 50,
    ) -> Dict[str, Any]:
        order_norm = order.lower()
        if order_norm not in ("asc", "desc"):
            raise ValueError("Parameter 'order' must be 'asc' or 'desc'")
        eff_limit = max(1, min(500, int(limit)))

        clauses: List[str] = []
        params: List[Any] = []
        if kind is not None:
            clauses.append("kind = ?")
            params.append(kind)
        if min_tick is not None:
            clauses.append("tick >= ?")
            params.append(int(min_tick))
        if max_tick is not None:
            clauses.append("tick <= ?")
            params.append(int(max_tick))
        if stream_epoch is not None:
            clauses.append("stream_epoch = ?")
            params.append(int(stream_epoch))
        if after_seq is not None:
            clauses.append("seq > ?")
            params.append(int(after_seq))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_sql = "ASC" if order_norm == "asc" else "DESC"
        sql = f"""
            SELECT stream_epoch, seq, tick, kind, payload_json, received_at
            FROM stream_packets
            {where_sql}
            ORDER BY stream_epoch {order_sql}, seq {order_sql}
            LIMIT ?
        """
        params.append(eff_limit + 1)

        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)
            if "stream_packets" not in tables:
                return {
                    "dsn_cost_usd": 0.0,
                    "count": 0,
                    "limit": eff_limit,
                    "truncated": False,
                    "filters": {
                        "kind": kind,
                        "min_tick": min_tick,
                        "max_tick": max_tick,
                        "stream_epoch": stream_epoch,
                        "after_seq": after_seq,
                        "order": order_norm,
                    },
                    "packets": [],
                }
            rows = conn.execute(sql, params).fetchall()

        truncated = len(rows) > eff_limit
        rows = rows[:eff_limit]
        packets = [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "kind": str(r["kind"]),
                "data": _safe_json_loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "count": len(packets),
                "limit": eff_limit,
                "truncated": truncated,
                "filters": {
                    "kind": kind,
                    "min_tick": min_tick,
                    "max_tick": max_tick,
                    "stream_epoch": stream_epoch,
                    "after_seq": after_seq,
                    "order": order_norm,
                },
                "packets": packets,
            }
        )

    # -----------------------------------------------------------------------
    # Tool 3: query_receipts
    # -----------------------------------------------------------------------

    def query_receipts(
        self,
        *,
        action_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        status: Optional[str] = None,
        only_failures: bool = False,
        created_id: Optional[str] = None,
        command_id: Optional[str] = None,
        target_node: Optional[str] = None,
        min_tick: Optional[int] = None,
        max_tick: Optional[int] = None,
        include_queued: bool = True,
        limit: int = 50,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(500, int(limit)))

        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)
            if "action_receipts" not in tables:
                return {
                    "dsn_cost_usd": 0.0,
                    "count": 0,
                    "limit": eff_limit,
                    "truncated": False,
                    "filters": {
                        "action_id": action_id,
                        "idempotency_key": idempotency_key,
                        "status": status,
                        "only_failures": only_failures,
                        "created_id": created_id,
                        "command_id": command_id,
                        "target_node": target_node,
                        "min_tick": min_tick,
                        "max_tick": max_tick,
                        "include_queued": include_queued,
                    },
                    "receipts": [],
                }

            cols = self._table_columns(conn, "action_receipts")
            clauses: List[str] = []
            params: List[Any] = []

            if not include_queued:
                clauses.append("kind = 'action_receipt'")

            if action_id is not None:
                aid_parts = [
                    "created_id = ?",
                    "command_id = ?",
                    "json_extract(payload_json, '$.action_id') = ?",
                    "json_extract(payload_json, '$.id') = ?",
                ]
                params.extend([action_id, action_id, action_id, action_id])
                if "action_id" in cols:
                    aid_parts.append("action_id = ?")
                    params.append(action_id)
                clauses.append(f"({' OR '.join(aid_parts)})")

            if idempotency_key is not None:
                ik_parts = ["json_extract(payload_json, '$.idempotency_key') = ?"]
                params.append(idempotency_key)
                if "idempotency_key" in cols:
                    ik_parts.append("idempotency_key = ?")
                    params.append(idempotency_key)
                clauses.append(f"({' OR '.join(ik_parts)})")

            if status is not None:
                st = status.strip().lower()
                if st in ("ok", "success", "succeeded"):
                    st_parts = [
                        "ok = 1",
                        "LOWER(COALESCE(json_extract(payload_json, '$.status'), '')) IN ('ok', 'success', 'succeeded')",
                    ]
                    if "status" in cols:
                        st_parts.append("LOWER(COALESCE(status, '')) IN ('ok', 'success', 'succeeded')")
                    clauses.append(f"({' OR '.join(st_parts)})")
                elif st in ("failed", "failure", "error", "rejected"):
                    st_parts = [
                        "ok = 0",
                        "LOWER(COALESCE(json_extract(payload_json, '$.status'), '')) IN ('failed', 'failure', 'error', 'rejected')",
                    ]
                    if "status" in cols:
                        st_parts.append("LOWER(COALESCE(status, '')) IN ('failed', 'failure', 'error', 'rejected')")
                    clauses.append(f"({' OR '.join(st_parts)})")
                elif st in ("queued", "pending", "command_queued"):
                    st_parts = [
                        "kind = 'command_queued'",
                        "queued_for_pass_tick IS NOT NULL",
                        "LOWER(COALESCE(json_extract(payload_json, '$.status'), '')) IN ('queued', 'pending')",
                    ]
                    if "status" in cols:
                        st_parts.append("LOWER(COALESCE(status, '')) IN ('queued', 'pending')")
                    clauses.append(f"({' OR '.join(st_parts)})")
                else:
                    st_parts = ["LOWER(COALESCE(json_extract(payload_json, '$.status'), '')) = ?"]
                    params.append(st)
                    if "status" in cols:
                        st_parts.append("LOWER(COALESCE(status, '')) = ?")
                        params.append(st)
                    clauses.append(f"({' OR '.join(st_parts)})")

            if only_failures:
                fail_parts = [
                    "ok = 0",
                    "LOWER(COALESCE(json_extract(payload_json, '$.status'), '')) IN ('failed', 'failure', 'error', 'rejected')",
                ]
                if "status" in cols:
                    fail_parts.append("LOWER(COALESCE(status, '')) IN ('failed', 'failure', 'error', 'rejected')")
                clauses.append(f"({' OR '.join(fail_parts)})")

            if created_id is not None:
                clauses.append("created_id = ?")
                params.append(created_id)
            if command_id is not None:
                clauses.append("command_id = ?")
                params.append(command_id)
            if target_node is not None:
                clauses.append("target_node = ?")
                params.append(target_node)
            if min_tick is not None:
                clauses.append("tick >= ?")
                params.append(int(min_tick))
            if max_tick is not None:
                clauses.append("tick <= ?")
                params.append(int(max_tick))

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"""
                SELECT stream_epoch, seq, tick, kind, company_id, ok, summary, created_id,
                       command_id, target_node, queued_for_pass_tick, execute_tick,
                       payload_json, received_at
                FROM action_receipts
                {where_sql}
                ORDER BY stream_epoch DESC, seq DESC
                LIMIT ?
            """
            params.append(eff_limit + 1)
            rows = conn.execute(sql, params).fetchall()

        truncated = len(rows) > eff_limit
        rows = rows[:eff_limit]

        receipts: List[Dict[str, Any]] = []
        for r in rows:
            data = _safe_json_loads(r["payload_json"])
            data_map = data if isinstance(data, Mapping) else {}
            ok_val: Optional[bool] = bool(r["ok"]) if r["ok"] is not None else None
            if ok_val is True:
                derived_status = "ok"
            elif ok_val is False:
                derived_status = "failed"
            elif str(r["kind"]) == "command_queued" or r["queued_for_pass_tick"] is not None:
                derived_status = "queued"
            else:
                derived_status = str(data_map.get("status") or "unknown")

            derived_action_id = (
                data_map.get("action_id")
                or data_map.get("id")
                or r["created_id"]
                or r["command_id"]
            )
            receipts.append(
                {
                    "stream_epoch": int(r["stream_epoch"]),
                    "seq": int(r["seq"]),
                    "tick": int(r["tick"]),
                    "kind": str(r["kind"]),
                    "status": derived_status,
                    "ok": ok_val,
                    "action_id": derived_action_id,
                    "idempotency_key": data_map.get("idempotency_key"),
                    "company_id": r["company_id"],
                    "summary": r["summary"],
                    "created_id": r["created_id"],
                    "command_id": r["command_id"],
                    "target_node": r["target_node"],
                    "queued_for_pass_tick": r["queued_for_pass_tick"],
                    "execute_tick": r["execute_tick"],
                    "data": data,
                    "received_at": r["received_at"],
                }
            )

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "count": len(receipts),
                "limit": eff_limit,
                "truncated": truncated,
                "filters": {
                    "action_id": action_id,
                    "idempotency_key": idempotency_key,
                    "status": status,
                    "only_failures": only_failures,
                    "created_id": created_id,
                    "command_id": command_id,
                    "target_node": target_node,
                    "min_tick": min_tick,
                    "max_tick": max_tick,
                    "include_queued": include_queued,
                },
                "receipts": receipts,
            }
        )

    # -----------------------------------------------------------------------
    # Tool 4: query_flight_playbacks
    # -----------------------------------------------------------------------

    def query_flight_playbacks(
        self,
        *,
        flight_id: Optional[str] = None,
        assembly_id: Optional[str] = None,
        phase: Optional[str] = None,
        outcome: Optional[str] = None,
        failures_only: bool = False,
        min_tick: Optional[int] = None,
        max_tick: Optional[int] = None,
        include_telemetry: bool = False,
        max_telemetry_points: int = 100,
        limit: int = 20,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(200, int(limit)))
        eff_telem_cap = max(1, min(2000, int(max_telemetry_points)))

        clauses: List[str] = []
        params: List[Any] = []
        if flight_id is not None:
            clauses.append("flight_id = ?")
            params.append(flight_id)
        if assembly_id is not None:
            clauses.append("assembly_id = ?")
            params.append(assembly_id)
        if phase is not None:
            clauses.append("phase = ?")
            params.append(phase)
        if outcome is not None:
            clauses.append("LOWER(COALESCE(outcome, '')) = LOWER(?)")
            params.append(outcome)
        if failures_only:
            ok_outcomes = sorted(SUCCESS_FLIGHT_OUTCOMES)
            placeholders = ", ".join("?" for _ in ok_outcomes)
            clauses.append(f"outcome IS NOT NULL AND LOWER(outcome) NOT IN ({placeholders})")
            params.extend(ok_outcomes)
        if min_tick is not None:
            clauses.append("tick >= ?")
            params.append(int(min_tick))
        if max_tick is not None:
            clauses.append("tick <= ?")
            params.append(int(max_tick))

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT flight_id, stream_epoch, seq, tick, company_id, assembly_id, assembly_label,
                   body_id, from_node, to_node, phase, outcome, diagnostic,
                   flight_time_s, peak_q_pa, peak_mach, peak_g_load, peak_heat_wm2,
                   achieved_apoapsis_m, achieved_periapsis_m, booster_recovered,
                   delta_v_expended_ms, payload_json, received_at
            FROM flight_playbacks
            {where_sql}
            ORDER BY tick DESC, stream_epoch DESC, seq DESC
            LIMIT ?
        """
        params.append(eff_limit + 1)

        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)
            if "flight_playbacks" not in tables:
                return {
                    "dsn_cost_usd": 0.0,
                    "count": 0,
                    "limit": eff_limit,
                    "truncated": False,
                    "outcomes_breakdown": {},
                    "filters": {
                        "flight_id": flight_id,
                        "assembly_id": assembly_id,
                        "phase": phase,
                        "outcome": outcome,
                        "failures_only": failures_only,
                        "min_tick": min_tick,
                        "max_tick": max_tick,
                        "include_telemetry": include_telemetry,
                    },
                    "playbacks": [],
                }
            rows = conn.execute(sql, params).fetchall()

        truncated = len(rows) > eff_limit
        rows = rows[:eff_limit]

        outcomes_breakdown: Dict[str, int] = {}
        playbacks: List[Dict[str, Any]] = []

        for r in rows:
            raw_payload = _safe_json_loads(r["payload_json"])
            payload = raw_payload if isinstance(raw_payload, Mapping) else {}
            outcome_str = str(r["outcome"] or "unknown")
            outcomes_breakdown[outcome_str] = outcomes_breakdown.get(outcome_str, 0) + 1
            is_failure = r["outcome"] is not None and outcome_str.lower() not in SUCCESS_FLIGHT_OUTCOMES

            telem = payload.get("telemetry") if isinstance(payload.get("telemetry"), list) else []
            booster_telem = (
                payload.get("booster_telemetry")
                if isinstance(payload.get("booster_telemetry"), list)
                else []
            )
            events = payload.get("events") if isinstance(payload.get("events"), list) else []

            item: Dict[str, Any] = {
                "flight_id": r["flight_id"],
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "company_id": r["company_id"],
                "assembly_id": r["assembly_id"],
                "assembly_label": r["assembly_label"],
                "body_id": r["body_id"],
                "from_node": r["from_node"],
                "to_node": r["to_node"],
                "phase": r["phase"],
                "outcome": r["outcome"],
                "is_failure": is_failure,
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
                "propellant_used_t": payload.get("propellant_used_t"),
                "propellant_remaining_t": payload.get("propellant_remaining_t"),
                "booster_touchdown_ms": payload.get("booster_touchdown_ms"),
                "booster_pad_error_m": payload.get("booster_pad_error_m"),
                "events": events,
                "telemetry_points_count": len(telem),
                "booster_telemetry_points_count": len(booster_telem),
                "received_at": r["received_at"],
            }

            if is_failure:
                item["crash_diagnostics"] = {
                    "outcome": r["outcome"],
                    "diagnostic": r["diagnostic"],
                    "final_events": events[-5:],
                    "last_telemetry_sample": telem[-1] if telem else None,
                    "last_booster_telemetry_sample": booster_telem[-1] if booster_telem else None,
                }

            if include_telemetry:
                item["telemetry"] = telem[-eff_telem_cap:] if len(telem) > eff_telem_cap else telem
                item["telemetry_truncated"] = len(telem) > eff_telem_cap
                item["booster_telemetry"] = (
                    booster_telem[-eff_telem_cap:]
                    if len(booster_telem) > eff_telem_cap
                    else booster_telem
                )
                item["booster_telemetry_truncated"] = len(booster_telem) > eff_telem_cap

            playbacks.append(item)

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "count": len(playbacks),
                "limit": eff_limit,
                "truncated": truncated,
                "outcomes_breakdown": outcomes_breakdown,
                "filters": {
                    "flight_id": flight_id,
                    "assembly_id": assembly_id,
                    "phase": phase,
                    "outcome": outcome,
                    "failures_only": failures_only,
                    "min_tick": min_tick,
                    "max_tick": max_tick,
                    "include_telemetry": include_telemetry,
                },
                "playbacks": playbacks,
            }
        )

    # -----------------------------------------------------------------------
    # Tool 5: query_sql_readonly
    # -----------------------------------------------------------------------

    def query_sql_readonly(
        self,
        sql: str,
        *,
        params: Optional[Union[Sequence[Any], Mapping[str, Any]]] = None,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        cleaned_sql = validate_readonly_sql(sql)
        eff_limit = self.default_sql_limit if limit is None else int(limit)
        if eff_limit < 1 or eff_limit > self.max_sql_limit:
            raise ValueError(f"Parameter 'limit' must be between 1 and {self.max_sql_limit}")

        if params is not None and not isinstance(params, (list, tuple, Mapping)):
            raise ValueError("Parameter 'params' must be a JSON array or object when provided")

        with self._connect_readonly() as conn:
            cur = conn.execute(cleaned_sql) if params is None else conn.execute(cleaned_sql, params)
            columns = [str(col[0]) for col in (cur.description or ())]
            fetched = cur.fetchmany(eff_limit + 1)

        truncated = len(fetched) > eff_limit
        rows_slice = fetched[:eff_limit]
        row_dicts: List[Dict[str, Any]] = [
            {col: row[idx] for idx, col in enumerate(columns)}
            for row in rows_slice
        ]

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "read_only": True,
                "columns": columns,
                "rows": row_dicts,
                "row_count": len(row_dicts),
                "limit": eff_limit,
                "truncated": truncated,
            }
        )

    # -----------------------------------------------------------------------
    # Tool 6: query_missions
    # -----------------------------------------------------------------------

    def query_missions(
        self,
        *,
        mission_id: Optional[str] = None,
        state: Optional[str] = None,
        assembly_id: Optional[str] = None,
        destination_node: Optional[str] = None,
        include_transitions: bool = False,
        limit: int = 50,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(200, int(limit)))
        filters = {
            "mission_id": mission_id,
            "state": state,
            "assembly_id": assembly_id,
            "destination_node": destination_node,
            "include_transitions": include_transitions,
        }

        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)
            if "mission_workflows" not in tables:
                return {
                    "dsn_cost_usd": 0.0,
                    "count": 0,
                    "limit": eff_limit,
                    "truncated": False,
                    "filters": filters,
                    "missions": [],
                }

            clauses: List[str] = []
            params: List[Any] = []
            if mission_id is not None:
                clauses.append("mission_id = ?")
                params.append(mission_id)
            if state is not None:
                clauses.append("UPPER(state) = UPPER(?)")
                params.append(state)
            if assembly_id is not None:
                clauses.append("assembly_id = ?")
                params.append(assembly_id)
            if destination_node is not None:
                clauses.append("destination_node = ?")
                params.append(destination_node)

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"""
                SELECT *
                FROM mission_workflows
                {where_sql}
                ORDER BY updated_at DESC, created_at DESC, mission_id ASC
                LIMIT ?
            """
            params.append(eff_limit + 1)
            rows = conn.execute(sql, params).fetchall()

            truncated = len(rows) > eff_limit
            rows = rows[:eff_limit]
            has_transitions = include_transitions and ("mission_transitions" in tables)

            missions: List[Dict[str, Any]] = []
            for r in rows:
                row_keys = set(r.keys())
                item: Dict[str, Any] = {
                    "mission_id": r["mission_id"],
                    "state": r["state"],
                    "assembly_id": r["assembly_id"],
                    "destination_node": r["destination_node"],
                    "spaceport_id": r["spaceport_id"],
                    "target_inc_deg": r["target_inc_deg"],
                    "kit_id": r["kit_id"],
                    "requires_pad_build": bool(r["requires_pad_build"]),
                    "program_name": r["program_name"],
                    "pending_step": r["pending_step"],
                    "pending_idempotency_key": r["pending_idempotency_key"],
                    "transit_id": r["transit_id"],
                    "last_packet_epoch": int(r["last_packet_epoch"]),
                    "last_packet_seq": int(r["last_packet_seq"]),
                    "last_tick": int(r["last_tick"]),
                    "last_reason": r["last_reason"],
                    "metadata": _safe_json_loads(r["metadata_json"]),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                if "pending_actions_json" in row_keys:
                    raw_pa = r["pending_actions_json"]
                    item["pending_actions"] = _safe_json_loads(raw_pa) if raw_pa is not None else None
                if "pending_sent_tick" in row_keys:
                    item["pending_sent_tick"] = int(r["pending_sent_tick"])
                if "dispatch_confirmed" in row_keys:
                    item["dispatch_confirmed"] = bool(r["dispatch_confirmed"])
                if "retry_count" in row_keys:
                    item["retry_count"] = int(r["retry_count"])
                if "next_retry_tick" in row_keys:
                    item["next_retry_tick"] = int(r["next_retry_tick"])

                if has_transitions:
                    t_rows = conn.execute(
                        """SELECT id, from_state, to_state, packet_kind, stream_epoch, seq, tick, reason, recorded_at
                           FROM mission_transitions
                           WHERE mission_id = ?
                           ORDER BY id DESC
                           LIMIT 20""",
                        (r["mission_id"],),
                    ).fetchall()
                    item["transitions"] = [
                        {
                            "id": int(tr["id"]),
                            "from_state": tr["from_state"],
                            "to_state": tr["to_state"],
                            "packet_kind": tr["packet_kind"],
                            "stream_epoch": int(tr["stream_epoch"]),
                            "seq": int(tr["seq"]),
                            "tick": int(tr["tick"]),
                            "reason": tr["reason"],
                            "recorded_at": tr["recorded_at"],
                        }
                        for tr in t_rows
                    ]
                missions.append(item)

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "count": len(missions),
                "limit": eff_limit,
                "truncated": truncated,
                "filters": filters,
                "missions": missions,
            }
        )

    # -----------------------------------------------------------------------
    # Tool 7: query_events
    # -----------------------------------------------------------------------

    def query_events(
        self,
        *,
        severity: Optional[str] = None,
        category: Optional[str] = None,
        min_tick: Optional[int] = None,
        max_tick: Optional[int] = None,
        stream_epoch: Optional[int] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(500, int(limit)))
        filters = {
            "severity": severity,
            "category": category,
            "min_tick": min_tick,
            "max_tick": max_tick,
            "stream_epoch": stream_epoch,
        }

        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)
            if "events" not in tables:
                return {
                    "dsn_cost_usd": 0.0,
                    "count": 0,
                    "limit": eff_limit,
                    "truncated": False,
                    "filters": filters,
                    "events": [],
                }

            clauses: List[str] = []
            params: List[Any] = []
            if severity is not None:
                clauses.append("LOWER(COALESCE(severity, '')) = LOWER(?)")
                params.append(severity)
            if category is not None:
                clauses.append("LOWER(COALESCE(category, '')) = LOWER(?)")
                params.append(category)
            if min_tick is not None:
                clauses.append("tick >= ?")
                params.append(int(min_tick))
            if max_tick is not None:
                clauses.append("tick <= ?")
                params.append(int(max_tick))
            if stream_epoch is not None:
                clauses.append("stream_epoch = ?")
                params.append(int(stream_epoch))

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"""
                SELECT stream_epoch, seq, tick, company_id, severity, category, message,
                       payload_json, received_at
                FROM events
                {where_sql}
                ORDER BY tick DESC, stream_epoch DESC, seq DESC
                LIMIT ?
            """
            params.append(eff_limit + 1)
            rows = conn.execute(sql, params).fetchall()

        truncated = len(rows) > eff_limit
        rows = rows[:eff_limit]
        events = [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "company_id": r["company_id"],
                "severity": r["severity"],
                "category": r["category"],
                "message": r["message"],
                "data": _safe_json_loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "count": len(events),
                "limit": eff_limit,
                "truncated": truncated,
                "filters": filters,
                "events": events,
            }
        )

    # -----------------------------------------------------------------------
    # Tool 8: query_assays
    # -----------------------------------------------------------------------

    def query_assays(
        self,
        *,
        node_id: Optional[str] = None,
        min_survey_level: Optional[int] = None,
        direct_only: bool = False,
        min_tick: Optional[int] = None,
        max_tick: Optional[int] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(500, int(limit)))
        filters = {
            "node_id": node_id,
            "min_survey_level": min_survey_level,
            "direct_only": direct_only,
            "min_tick": min_tick,
            "max_tick": max_tick,
        }

        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)
            if "assay_discoveries" not in tables:
                return {
                    "dsn_cost_usd": 0.0,
                    "count": 0,
                    "limit": eff_limit,
                    "truncated": False,
                    "filters": filters,
                    "assays": [],
                }

            clauses: List[str] = []
            params: List[Any] = []
            if node_id is not None:
                clauses.append("node_id = ?")
                params.append(node_id)
            if min_survey_level is not None:
                clauses.append("survey_level >= ?")
                params.append(int(min_survey_level))
            if direct_only:
                clauses.append("direct_survey = 1")
            if min_tick is not None:
                clauses.append("tick >= ?")
                params.append(int(min_tick))
            if max_tick is not None:
                clauses.append("tick <= ?")
                params.append(int(max_tick))

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"""
                SELECT stream_epoch, seq, tick, node_id, survey_level, direct_survey,
                       revealed_deposits_json, discovered_quirk, payload_json, received_at
                FROM assay_discoveries
                {where_sql}
                ORDER BY tick DESC, stream_epoch DESC, seq DESC
                LIMIT ?
            """
            params.append(eff_limit + 1)
            rows = conn.execute(sql, params).fetchall()

        truncated = len(rows) > eff_limit
        rows = rows[:eff_limit]
        assays = [
            {
                "stream_epoch": int(r["stream_epoch"]),
                "seq": int(r["seq"]),
                "tick": int(r["tick"]),
                "node_id": r["node_id"],
                "survey_level": int(r["survey_level"]) if r["survey_level"] is not None else None,
                "direct_survey": bool(r["direct_survey"]) if r["direct_survey"] is not None else None,
                "revealed_deposits": _safe_json_loads(r["revealed_deposits_json"]),
                "discovered_quirk": r["discovered_quirk"],
                "data": _safe_json_loads(r["payload_json"]),
                "received_at": r["received_at"],
            }
            for r in rows
        ]

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "count": len(assays),
                "limit": eff_limit,
                "truncated": truncated,
                "filters": filters,
                "assays": assays,
            }
        )

    # -----------------------------------------------------------------------
    # Tool 9: query_market_snapshots
    # -----------------------------------------------------------------------

    def query_market_snapshots(
        self,
        *,
        kind: Optional[str] = None,
        node_id: Optional[str] = None,
        commodity: Optional[str] = None,
        min_tick: Optional[int] = None,
        max_tick: Optional[int] = None,
        latest_only: bool = False,
        limit: int = 20,
    ) -> Dict[str, Any]:
        eff_limit = max(1, min(200, int(limit)))
        filters = {
            "kind": kind,
            "node_id": node_id,
            "commodity": commodity,
            "min_tick": min_tick,
            "max_tick": max_tick,
            "latest_only": latest_only,
        }

        with self._connect_readonly() as conn:
            tables = self._existing_tables(conn)
            if "market_snapshots" not in tables:
                return {
                    "dsn_cost_usd": 0.0,
                    "count": 0,
                    "limit": eff_limit,
                    "truncated": False,
                    "filters": filters,
                    "snapshots": [],
                }

            clauses: List[str] = []
            params: List[Any] = []
            if kind is not None:
                clauses.append("kind = ?")
                params.append(kind)
            if node_id is not None:
                clauses.append("node_id = ?")
                params.append(node_id)
            if commodity is not None:
                clauses.append("commodity = ?")
                params.append(commodity)
            if min_tick is not None:
                clauses.append("tick >= ?")
                params.append(int(min_tick))
            if max_tick is not None:
                clauses.append("tick <= ?")
                params.append(int(max_tick))

            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            if latest_only:
                sql = f"""
                    WITH ranked AS (
                        SELECT id, tick, kind, node_id, commodity, payload_json, recorded_at,
                               ROW_NUMBER() OVER (
                                   PARTITION BY kind, COALESCE(node_id, ''), COALESCE(commodity, '')
                                   ORDER BY tick DESC, id DESC
                               ) AS rn
                        FROM market_snapshots
                        {where_sql}
                    )
                    SELECT id, tick, kind, node_id, commodity, payload_json, recorded_at
                    FROM ranked
                    WHERE rn = 1
                    ORDER BY tick DESC, id DESC
                    LIMIT ?
                """
            else:
                sql = f"""
                    SELECT id, tick, kind, node_id, commodity, payload_json, recorded_at
                    FROM market_snapshots
                    {where_sql}
                    ORDER BY tick DESC, id DESC
                    LIMIT ?
                """
            params.append(eff_limit + 1)
            rows = conn.execute(sql, params).fetchall()

        truncated = len(rows) > eff_limit
        rows = rows[:eff_limit]
        snapshots = [
            {
                "id": int(r["id"]),
                "tick": int(r["tick"]),
                "kind": r["kind"],
                "node_id": r["node_id"],
                "commodity": r["commodity"],
                "data": _safe_json_loads(r["payload_json"]),
                "recorded_at": r["recorded_at"],
            }
            for r in rows
        ]

        return sanitize_value(
            {
                "dsn_cost_usd": 0.0,
                "count": len(snapshots),
                "limit": eff_limit,
                "truncated": truncated,
                "filters": filters,
                "snapshots": snapshots,
            }
        )


# ---------------------------------------------------------------------------
# MCP Tool Definitions
# ---------------------------------------------------------------------------

_READ_ONLY_ANNOTATIONS: Dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def build_tool_definitions(*, default_sql_limit: int = DEFAULT_SQL_LIMIT, max_sql_limit: int = MAX_SQL_LIMIT) -> List[Dict[str, Any]]:
    """Return MCP `tools/list` schema definitions for the 9 read-only telemetry tools."""
    return [
        {
            "name": "telemetry_summary",
            "description": (
                "Summarize Space Race SQLite WAL telemetry at $0 DSN cost: latest stream cursor "
                "(stream_epoch, seq), tick count/range, packet counts by kind, table counts, "
                "failure/alert counters, and latest company cash, credit debt, NEV, weather, and fleet summary."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_fleet_details": {
                        "type": "boolean",
                        "description": "Include per-assembly fleet preview list (default: true).",
                        "default": True,
                    }
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_packets",
            "description": (
                "Query historical CompanyStreamPacket rows persisted beyond the 16-tick server ring "
                "buffer, filtered by kind, min_tick, max_tick, stream_epoch, after_seq, order, and limit."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "description": (
                            "Packet kind filter: action_receipt, command_queued, telemetry_pulse, "
                            "recon_geoscan, assay_discovery, flight_playback, order_fill, event, dm_received."
                        ),
                    },
                    "min_tick": {
                        "type": "integer",
                        "description": "Inclusive minimum simulation tick.",
                    },
                    "max_tick": {
                        "type": "integer",
                        "description": "Inclusive maximum simulation tick.",
                    },
                    "stream_epoch": {
                        "type": "integer",
                        "description": "Optional stream_epoch filter.",
                    },
                    "after_seq": {
                        "type": "integer",
                        "description": "Optional exclusive lower bound on sequence number (seq > after_seq).",
                    },
                    "order": {
                        "type": "string",
                        "enum": ["desc", "asc"],
                        "default": "desc",
                        "description": "Sort direction by (stream_epoch, seq); default 'desc' (newest first).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                        "description": "Maximum packets to return (default 50, max 500).",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_receipts",
            "description": (
                "Inspect persisted action_receipts (action_receipt and command_queued) by action_id, "
                "idempotency_key, status ('ok', 'failed', 'queued'), only_failures, created_id, "
                "command_id, target_node, or tick range."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "action_id": {
                        "type": "string",
                        "description": "Match created_id, command_id, or payload action_id/id.",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "description": "Match idempotency_key stored in receipt payload or column.",
                    },
                    "status": {
                        "type": "string",
                        "description": "Filter by status: 'ok'/'success', 'failed'/'error', 'queued'/'pending', or custom status.",
                    },
                    "only_failures": {
                        "type": "boolean",
                        "default": False,
                        "description": "Return only failed receipts (ok = 0 or failure status).",
                    },
                    "created_id": {
                        "type": "string",
                        "description": "Exact match on created_id.",
                    },
                    "command_id": {
                        "type": "string",
                        "description": "Exact match on command_id.",
                    },
                    "target_node": {
                        "type": "string",
                        "description": "Exact match on target_node.",
                    },
                    "min_tick": {
                        "type": "integer",
                        "description": "Inclusive minimum simulation tick.",
                    },
                    "max_tick": {
                        "type": "integer",
                        "description": "Inclusive maximum simulation tick.",
                    },
                    "include_queued": {
                        "type": "boolean",
                        "default": True,
                        "description": "Include command_queued entries alongside action_receipt entries (default true).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                        "description": "Maximum receipts to return (default 50, max 500).",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_flight_playbacks",
            "description": (
                "Inspect persisted RK4 flight_playback traces, orbital parameters, booster recovery "
                "outcomes, events, and crash diagnostics."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "flight_id": {
                        "type": "string",
                        "description": "Filter by exact flight_id.",
                    },
                    "assembly_id": {
                        "type": "string",
                        "description": "Filter by assembly_id.",
                    },
                    "phase": {
                        "type": "string",
                        "description": "Filter by flight phase (ascent, booster_landing, atmospheric_reentry, powered_descent, orbital_docking).",
                    },
                    "outcome": {
                        "type": "string",
                        "description": "Filter by exact outcome (e.g. success, failure, crash, rud).",
                    },
                    "failures_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "Return only non-success flights / crash diagnostics.",
                    },
                    "min_tick": {
                        "type": "integer",
                        "description": "Inclusive minimum simulation tick.",
                    },
                    "max_tick": {
                        "type": "integer",
                        "description": "Inclusive maximum simulation tick.",
                    },
                    "include_telemetry": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include raw RK4 telemetry arrays (default false; diagnostics & events always returned).",
                    },
                    "max_telemetry_points": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 2000,
                        "default": 100,
                        "description": "Maximum tail telemetry points per flight when include_telemetry is true.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 20,
                        "description": "Maximum flight playbacks to return (default 20, max 200).",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_sql_readonly",
            "description": (
                "Execute a strictly read-only SQL SELECT or WITH query against the live SQLite WAL "
                "telemetry database (rejects all writes, DDL, PRAGMA, ATTACH, and multi-statement queries) "
                f"with row limit cap (default {default_sql_limit}, max {max_sql_limit})."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sql": {
                        "type": "string",
                        "description": "Single read-only SQL SELECT or WITH query.",
                    },
                    "params": {
                        "description": "Optional positional array or named object of SQL bind parameters.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": max_sql_limit,
                        "default": default_sql_limit,
                        "description": f"Maximum rows to return (default {default_sql_limit}, max {max_sql_limit}).",
                    },
                },
                "required": ["sql"],
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_missions",
            "description": (
                "Query persisted MissionStateMachine workflows (mission_workflows and optional "
                "mission_transitions) filtered by mission_id, state, assembly_id, or destination_node."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mission_id": {
                        "type": "string",
                        "description": "Filter by exact mission_id.",
                    },
                    "state": {
                        "type": "string",
                        "description": "Filter by workflow state (e.g. PLANNED, FUELED, VM_UPLOADED, LAUNCHED, IN_TRANSIT, ARRIVED, DEPLOYED, FAILED).",
                    },
                    "assembly_id": {
                        "type": "string",
                        "description": "Filter by assembly_id.",
                    },
                    "destination_node": {
                        "type": "string",
                        "description": "Filter by destination_node.",
                    },
                    "include_transitions": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include recent mission_transitions history per mission (default: false).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 50,
                        "description": "Maximum missions to return (default 50, max 200).",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_events",
            "description": (
                "Query persisted Space Race stream events filtered by severity, category, "
                "tick range, stream_epoch, and limit."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "severity": {
                        "type": "string",
                        "description": "Filter by event severity (e.g. info, warning, error, critical).",
                    },
                    "category": {
                        "type": "string",
                        "description": "Filter by event category (e.g. thermal_runaway, pad_operational, rud).",
                    },
                    "min_tick": {
                        "type": "integer",
                        "description": "Inclusive minimum simulation tick.",
                    },
                    "max_tick": {
                        "type": "integer",
                        "description": "Inclusive maximum simulation tick.",
                    },
                    "stream_epoch": {
                        "type": "integer",
                        "description": "Optional stream_epoch filter.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                        "description": "Maximum events to return (default 50, max 500).",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_assays",
            "description": (
                "Query persisted resource assay_discoveries by node_id, min_survey_level, "
                "direct_only, and tick range."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "node_id": {
                        "type": "string",
                        "description": "Filter by exact node_id.",
                    },
                    "min_survey_level": {
                        "type": "integer",
                        "description": "Minimum survey_level threshold.",
                    },
                    "direct_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "Return only direct_survey = 1 rows (default: false).",
                    },
                    "min_tick": {
                        "type": "integer",
                        "description": "Inclusive minimum simulation tick.",
                    },
                    "max_tick": {
                        "type": "integer",
                        "description": "Inclusive maximum simulation tick.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 500,
                        "default": 50,
                        "description": "Maximum assay discoveries to return (default 50, max 500).",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
        {
            "name": "query_market_snapshots",
            "description": (
                "Query persisted market_snapshots (rfps, macro, orderbook, p2p_listings, "
                "p2p_contracts, leaderboard, comms) by kind, node_id, commodity, and tick range."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "description": "Snapshot kind (e.g. rfps, macro, orderbook, p2p_listings, p2p_contracts, leaderboard, comms).",
                    },
                    "node_id": {
                        "type": "string",
                        "description": "Optional node_id filter.",
                    },
                    "commodity": {
                        "type": "string",
                        "description": "Optional commodity filter.",
                    },
                    "min_tick": {
                        "type": "integer",
                        "description": "Inclusive minimum simulation tick.",
                    },
                    "max_tick": {
                        "type": "integer",
                        "description": "Inclusive maximum simulation tick.",
                    },
                    "latest_only": {
                        "type": "boolean",
                        "default": False,
                        "description": "Return only the latest snapshot per (kind, node_id, commodity) group (default: false).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 200,
                        "default": 20,
                        "description": "Maximum snapshots to return (default 20, max 200).",
                    },
                },
                "additionalProperties": False,
            },
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
        },
    ]


# ---------------------------------------------------------------------------
# MCP JSON-RPC 2.0 Server (Stdio + Lightweight HTTP POST /mcp)
# ---------------------------------------------------------------------------


def _jsonrpc_result(req_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "result": result}


def _jsonrpc_error(
    req_id: Any,
    code: int,
    message: str,
    *,
    data: Optional[Any] = None,
) -> Dict[str, Any]:
    err: Dict[str, Any] = {
        "code": int(code),
        "message": redact_secrets(message),
    }
    if data is not None:
        err["data"] = sanitize_value(data)
    return {"jsonrpc": JSONRPC_VERSION, "id": req_id, "error": err}


class TelemetryMCPServer:
    """MCP JSON-RPC 2.0 server exposing strictly read-only Space Race telemetry tools."""

    def __init__(
        self,
        db_path: Union[str, Path],
        *,
        server_name: str = SERVER_NAME,
        server_version: str = SERVER_VERSION,
        default_sql_limit: int = DEFAULT_SQL_LIMIT,
        max_sql_limit: int = MAX_SQL_LIMIT,
        max_vm_steps: int = DEFAULT_MAX_VM_STEPS,
    ) -> None:
        self.db = ReadOnlyTelemetryDB(
            db_path,
            default_sql_limit=default_sql_limit,
            max_sql_limit=max_sql_limit,
            max_vm_steps=max_vm_steps,
        )
        self.server_name = server_name
        self.server_version = server_version
        self.initialized: bool = False
        self._tools: List[Dict[str, Any]] = build_tool_definitions(
            default_sql_limit=self.db.default_sql_limit,
            max_sql_limit=self.db.max_sql_limit,
        )
        self._tool_names: frozenset[str] = frozenset(t["name"] for t in self._tools)

    def list_tools(self) -> List[Dict[str, Any]]:
        """Return MCP tool definitions."""
        return [dict(t) for t in self._tools]

    def call_tool(
        self,
        name: str,
        arguments: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Dispatch a read-only telemetry tool and wrap output as an MCP CallToolResult."""
        args: Mapping[str, Any] = arguments if arguments is not None else {}
        if not isinstance(args, Mapping):
            return self._tool_error("Tool 'arguments' must be a JSON object")

        try:
            if name == "telemetry_summary":
                _reject_unknown_args(args, {"include_fleet_details"})
                payload = self.db.telemetry_summary(
                    include_fleet_details=_require_opt_bool(
                        args, "include_fleet_details", default=True
                    )
                )
            elif name == "query_packets":
                _reject_unknown_args(
                    args,
                    {"kind", "min_tick", "max_tick", "stream_epoch", "after_seq", "order", "limit"},
                )
                payload = self.db.query_packets(
                    kind=_require_opt_str(args, "kind"),
                    min_tick=_require_opt_int(args, "min_tick"),
                    max_tick=_require_opt_int(args, "max_tick"),
                    stream_epoch=_require_opt_int(args, "stream_epoch"),
                    after_seq=_require_opt_int(args, "after_seq"),
                    order=_require_opt_str(args, "order") or "desc",
                    limit=_require_opt_int(args, "limit", default=50, min_value=1, max_value=500) or 50,
                )
            elif name == "query_receipts":
                _reject_unknown_args(
                    args,
                    {
                        "action_id",
                        "idempotency_key",
                        "status",
                        "only_failures",
                        "created_id",
                        "command_id",
                        "target_node",
                        "min_tick",
                        "max_tick",
                        "include_queued",
                        "limit",
                    },
                )
                payload = self.db.query_receipts(
                    action_id=_require_opt_str(args, "action_id"),
                    idempotency_key=_require_opt_str(args, "idempotency_key"),
                    status=_require_opt_str(args, "status"),
                    only_failures=_require_opt_bool(args, "only_failures", default=False),
                    created_id=_require_opt_str(args, "created_id"),
                    command_id=_require_opt_str(args, "command_id"),
                    target_node=_require_opt_str(args, "target_node"),
                    min_tick=_require_opt_int(args, "min_tick"),
                    max_tick=_require_opt_int(args, "max_tick"),
                    include_queued=_require_opt_bool(args, "include_queued", default=True),
                    limit=_require_opt_int(args, "limit", default=50, min_value=1, max_value=500) or 50,
                )
            elif name == "query_flight_playbacks":
                _reject_unknown_args(
                    args,
                    {
                        "flight_id",
                        "assembly_id",
                        "phase",
                        "outcome",
                        "failures_only",
                        "min_tick",
                        "max_tick",
                        "include_telemetry",
                        "max_telemetry_points",
                        "limit",
                    },
                )
                payload = self.db.query_flight_playbacks(
                    flight_id=_require_opt_str(args, "flight_id"),
                    assembly_id=_require_opt_str(args, "assembly_id"),
                    phase=_require_opt_str(args, "phase"),
                    outcome=_require_opt_str(args, "outcome"),
                    failures_only=_require_opt_bool(args, "failures_only", default=False),
                    min_tick=_require_opt_int(args, "min_tick"),
                    max_tick=_require_opt_int(args, "max_tick"),
                    include_telemetry=_require_opt_bool(args, "include_telemetry", default=False),
                    max_telemetry_points=_require_opt_int(
                        args, "max_telemetry_points", default=100, min_value=1, max_value=2000
                    )
                    or 100,
                    limit=_require_opt_int(args, "limit", default=20, min_value=1, max_value=200) or 20,
                )
            elif name == "query_sql_readonly":
                _reject_unknown_args(args, {"sql", "params", "limit"})
                sql = _require_opt_str(args, "sql")
                if not sql:
                    raise SQLValidationError("Parameter 'sql' is required and must be a non-empty string")
                payload = self.db.query_sql_readonly(
                    sql,
                    params=args.get("params"),
                    limit=_require_opt_int(
                        args,
                        "limit",
                        default=self.db.default_sql_limit,
                        min_value=1,
                        max_value=self.db.max_sql_limit,
                    ),
                )
            elif name == "query_missions":
                _reject_unknown_args(
                    args,
                    {"mission_id", "state", "assembly_id", "destination_node", "include_transitions", "limit"},
                )
                payload = self.db.query_missions(
                    mission_id=_require_opt_str(args, "mission_id"),
                    state=_require_opt_str(args, "state"),
                    assembly_id=_require_opt_str(args, "assembly_id"),
                    destination_node=_require_opt_str(args, "destination_node"),
                    include_transitions=_require_opt_bool(args, "include_transitions", default=False),
                    limit=_require_opt_int(args, "limit", default=50, min_value=1, max_value=200) or 50,
                )
            elif name == "query_events":
                _reject_unknown_args(
                    args,
                    {"severity", "category", "min_tick", "max_tick", "stream_epoch", "limit"},
                )
                payload = self.db.query_events(
                    severity=_require_opt_str(args, "severity"),
                    category=_require_opt_str(args, "category"),
                    min_tick=_require_opt_int(args, "min_tick"),
                    max_tick=_require_opt_int(args, "max_tick"),
                    stream_epoch=_require_opt_int(args, "stream_epoch"),
                    limit=_require_opt_int(args, "limit", default=50, min_value=1, max_value=500) or 50,
                )
            elif name == "query_assays":
                _reject_unknown_args(
                    args,
                    {"node_id", "min_survey_level", "direct_only", "min_tick", "max_tick", "limit"},
                )
                payload = self.db.query_assays(
                    node_id=_require_opt_str(args, "node_id"),
                    min_survey_level=_require_opt_int(args, "min_survey_level"),
                    direct_only=_require_opt_bool(args, "direct_only", default=False),
                    min_tick=_require_opt_int(args, "min_tick"),
                    max_tick=_require_opt_int(args, "max_tick"),
                    limit=_require_opt_int(args, "limit", default=50, min_value=1, max_value=500) or 50,
                )
            elif name == "query_market_snapshots":
                _reject_unknown_args(
                    args,
                    {"kind", "node_id", "commodity", "min_tick", "max_tick", "latest_only", "limit"},
                )
                payload = self.db.query_market_snapshots(
                    kind=_require_opt_str(args, "kind"),
                    node_id=_require_opt_str(args, "node_id"),
                    commodity=_require_opt_str(args, "commodity"),
                    min_tick=_require_opt_int(args, "min_tick"),
                    max_tick=_require_opt_int(args, "max_tick"),
                    latest_only=_require_opt_bool(args, "latest_only", default=False),
                    limit=_require_opt_int(args, "limit", default=20, min_value=1, max_value=200) or 20,
                )
            else:
                raise KeyError(f"Unknown tool: {name}")
        except (SQLValidationError, ReadOnlyDatabaseError, ValueError) as exc:
            return self._tool_error(str(exc), error_type=type(exc).__name__)
        except Exception as exc:
            logger.exception("Unexpected error executing MCP tool %s", name)
            return self._tool_error(f"Tool execution failed: {exc}", error_type="InternalError")

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(payload, separators=(",", ":"), sort_keys=True),
                }
            ],
            "isError": False,
        }

    @staticmethod
    def _tool_error(message: str, *, error_type: str = "ToolError") -> Dict[str, Any]:
        err_payload = {
            "error": redact_secrets(message),
            "error_type": error_type,
        }
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(err_payload, separators=(",", ":"), sort_keys=True),
                }
            ],
            "isError": True,
        }

    def _handle_single(self, msg: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, Mapping):
            return _jsonrpc_error(None, ERR_INVALID_REQUEST, "Request must be a JSON object")

        has_id = "id" in msg
        req_id = msg.get("id")
        if msg.get("jsonrpc") != JSONRPC_VERSION:
            return _jsonrpc_error(
                req_id if has_id else None,
                ERR_INVALID_REQUEST,
                "Invalid Request: 'jsonrpc' must be '2.0'",
            )

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            return _jsonrpc_error(
                req_id if has_id else None,
                ERR_INVALID_REQUEST,
                "Invalid Request: 'method' must be a non-empty string",
            )

        params = msg.get("params")
        if params is not None and not isinstance(params, Mapping):
            if not has_id:
                return None
            return _jsonrpc_error(req_id, ERR_INVALID_PARAMS, "Invalid params: expected JSON object")
        params_map: Mapping[str, Any] = params if isinstance(params, Mapping) else {}

        # Notifications (no id) and lifecycle methods
        if method == "notifications/initialized":
            self.initialized = True
            return _jsonrpc_result(req_id, {}) if has_id else None

        if method == "notifications/cancelled":
            return _jsonrpc_result(req_id, {}) if has_id else None

        if method == "initialize":
            req_version = params_map.get("protocolVersion")
            if isinstance(req_version, str) and req_version in SUPPORTED_MCP_PROTOCOL_VERSIONS:
                negotiated = req_version
            else:
                negotiated = DEFAULT_MCP_PROTOCOL_VERSION
            result = {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                },
                "serverInfo": {
                    "name": self.server_name,
                    "version": self.server_version,
                },
                "instructions": (
                    "Read-only SQLite WAL telemetry server for Space Race match history at $0 DSN cost. "
                    "Use telemetry_summary, query_packets, query_receipts, query_flight_playbacks, "
                    "query_missions, query_events, query_assays, query_market_snapshots, or "
                    "query_sql_readonly (SELECT/WITH only)."
                ),
            }
            return _jsonrpc_result(req_id, result) if has_id else None

        if method == "ping":
            return _jsonrpc_result(req_id, {}) if has_id else None

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": self.list_tools()}) if has_id else None

        if method == "tools/call":
            tool_name = params_map.get("name")
            if not isinstance(tool_name, str) or not tool_name:
                if not has_id:
                    return None
                return _jsonrpc_error(
                    req_id, ERR_INVALID_PARAMS, "tools/call requires non-empty string 'name'"
                )
            if tool_name not in self._tool_names:
                if not has_id:
                    return None
                return _jsonrpc_error(
                    req_id, ERR_INVALID_PARAMS, f"Unknown tool: {tool_name}"
                )
            tool_args = params_map.get("arguments")
            if tool_args is not None and not isinstance(tool_args, Mapping):
                if not has_id:
                    return None
                return _jsonrpc_error(
                    req_id, ERR_INVALID_PARAMS, "tools/call 'arguments' must be a JSON object"
                )
            tool_result = self.call_tool(tool_name, tool_args)
            return _jsonrpc_result(req_id, tool_result) if has_id else None

        # Unknown method
        if not has_id:
            return None
        return _jsonrpc_error(req_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")

    def handle_message(self, payload: Any) -> Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]:
        """Handle a decoded JSON-RPC 2.0 request object or batch list."""
        if isinstance(payload, list):
            if not payload:
                return _jsonrpc_error(None, ERR_INVALID_REQUEST, "Empty JSON-RPC batch")
            responses: List[Dict[str, Any]] = []
            for item in payload:
                resp = self._handle_single(item)
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None
        return self._handle_single(payload)

    def handle_raw_json(self, raw_text: str) -> Tuple[Optional[str], bool]:
        """Parse and handle a raw JSON-RPC payload.

        Returns `(response_json_or_none, is_parse_error)`.
        """
        try:
            decoded = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            err = _jsonrpc_error(None, ERR_PARSE_ERROR, f"Parse error: {exc.msg}")
            return json.dumps(err, separators=(",", ":")), True

        resp = self.handle_message(decoded)
        if resp is None:
            return None, False
        return json.dumps(resp, separators=(",", ":")), False

    # -----------------------------------------------------------------------
    # Transport 1: MCP Stdio (NDJSON)
    # -----------------------------------------------------------------------

    def serve_stdio(
        self,
        stdin: Optional[Any] = None,
        stdout: Optional[Any] = None,
    ) -> int:
        """Run the MCP JSON-RPC 2.0 server over newline-delimited stdio."""
        in_stream = stdin if stdin is not None else sys.stdin
        out_stream = stdout if stdout is not None else sys.stdout

        for line in in_stream:
            stripped = line.strip()
            if not stripped:
                continue
            response_json, _ = self.handle_raw_json(stripped)
            if response_json is not None:
                out_stream.write(response_json + "\n")
                out_stream.flush()
        return 0

    # -----------------------------------------------------------------------
    # Transport 2: Lightweight HTTP POST /mcp (+ GET /health)
    # -----------------------------------------------------------------------

    def create_http_server(
        self,
        host: str = "127.0.0.1",
        port: int = 8090,
    ) -> ThreadingHTTPServer:
        """Create a stdlib ThreadingHTTPServer serving POST /mcp and GET /health."""
        mcp_server = self

        class _MCPHTTPHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.info("MCP HTTP %s - %s", self.address_string(), format % args)

            def _send_json(self, status: int, body_bytes: bytes, extra_headers: Optional[Dict[str, str]] = None) -> None:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for hk, hv in extra_headers.items():
                        self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(body_bytes)

            def _send_empty(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()

            def do_GET(self) -> None:
                path = urlsplit(self.path).path
                if path == "/health":
                    health = {
                        "status": "ok",
                        "server": mcp_server.server_name,
                        "version": mcp_server.server_version,
                        "mode": "read_only",
                        "db_exists": mcp_server.db.db_exists(),
                        "tools": sorted(mcp_server._tool_names),
                    }
                    self._send_json(HTTPStatus.OK, json.dumps(health).encode("utf-8"))
                    return
                if path in ("/mcp", "/mcp/", "/v1/mcp"):
                    err = {"error": "method_not_allowed", "detail": "Use POST /mcp for JSON-RPC requests"}
                    self._send_json(
                        HTTPStatus.METHOD_NOT_ALLOWED,
                        json.dumps(err).encode("utf-8"),
                        extra_headers={"Allow": "POST"},
                    )
                    return
                err = {"error": "not_found", "path": path}
                self._send_json(HTTPStatus.NOT_FOUND, json.dumps(err).encode("utf-8"))

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                if path not in ("/mcp", "/mcp/", "/v1/mcp"):
                    err = {"error": "not_found", "path": path}
                    self._send_json(HTTPStatus.NOT_FOUND, json.dumps(err).encode("utf-8"))
                    return

                content_length_hdr = self.headers.get("Content-Length")
                if content_length_hdr is None:
                    err = _jsonrpc_error(None, ERR_INVALID_REQUEST, "Missing Content-Length header")
                    self._send_json(HTTPStatus.BAD_REQUEST, json.dumps(err).encode("utf-8"))
                    return
                try:
                    content_length = int(content_length_hdr)
                    if content_length < 0:
                        raise ValueError("negative")
                except ValueError:
                    err = _jsonrpc_error(None, ERR_INVALID_REQUEST, "Invalid Content-Length header")
                    self._send_json(HTTPStatus.BAD_REQUEST, json.dumps(err).encode("utf-8"))
                    return

                if content_length > MAX_HTTP_BODY_BYTES:
                    err = _jsonrpc_error(
                        None,
                        ERR_INVALID_REQUEST,
                        f"Request body exceeds limit of {MAX_HTTP_BODY_BYTES} bytes",
                    )
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        json.dumps(err).encode("utf-8"),
                    )
                    return

                raw_bytes = self.rfile.read(content_length)
                try:
                    raw_text = raw_bytes.decode("utf-8")
                except UnicodeDecodeError:
                    err = _jsonrpc_error(None, ERR_PARSE_ERROR, "Invalid UTF-8 request body")
                    self._send_json(HTTPStatus.BAD_REQUEST, json.dumps(err).encode("utf-8"))
                    return

                response_json, is_parse_error = mcp_server.handle_raw_json(raw_text)
                if is_parse_error and response_json is not None:
                    self._send_json(HTTPStatus.BAD_REQUEST, response_json.encode("utf-8"))
                    return
                if response_json is None:
                    # MCP Streamable HTTP: 202 Accepted with empty body for notifications
                    self._send_empty(HTTPStatus.ACCEPTED)
                    return
                self._send_json(HTTPStatus.OK, response_json.encode("utf-8"))

        class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        return _ReusableThreadingHTTPServer((host, int(port)), _MCPHTTPHandler)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    default_db = (
        os.environ.get("SPACERACE_DB_PATH")
        or os.environ.get("DB_PATH")
        or "/data/spacerace.sqlite"
    )
    parser = argparse.ArgumentParser(
        prog="python -m swarm_rocket.spacerace.telemetry_mcp",
        description="Read-only Space Race SQLite WAL Telemetry MCP Server ($0 DSN cost).",
    )
    parser.add_argument(
        "--db",
        default=default_db,
        help=f"Path to Space Race SQLite WAL database (opened strictly read-only; default: {default_db}).",
    )
    parser.add_argument(
        "--http-port",
        type=int,
        default=None,
        help="Optional TCP port to serve lightweight HTTP POST /mcp (+ GET /health) instead of stdio.",
    )
    parser.add_argument(
        "--http-host",
        default="127.0.0.1",
        help="Bind host for HTTP mode (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--default-sql-limit",
        type=int,
        default=DEFAULT_SQL_LIMIT,
        help=f"Default row limit for query_sql_readonly (default: {DEFAULT_SQL_LIMIT}).",
    )
    parser.add_argument(
        "--max-sql-limit",
        type=int,
        default=MAX_SQL_LIMIT,
        help=f"Maximum row cap for query_sql_readonly (default: {MAX_SQL_LIMIT}).",
    )
    parser.add_argument(
        "--log-level",
        default="WARNING",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        help="Logging level (written strictly to stderr; default: WARNING).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    # Strictly log to stderr so stdout remains clean NDJSON for MCP stdio transport
    logging.basicConfig(
        stream=sys.stderr,
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    server = TelemetryMCPServer(
        args.db,
        default_sql_limit=args.default_sql_limit,
        max_sql_limit=args.max_sql_limit,
    )

    if args.http_port is not None:
        if args.http_port < 0 or args.http_port > 65535:
            parser.error("--http-port must be between 0 and 65535")
        httpd = server.create_http_server(host=args.http_host, port=args.http_port)
        actual_host, actual_port = httpd.server_address[:2]
        logger.info(
            "Starting Space Race read-only Telemetry MCP HTTP server on http://%s:%d/mcp",
            actual_host,
            actual_port,
        )
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            httpd.server_close()
        return 0

    try:
        return server.serve_stdio()
    except KeyboardInterrupt:
        return 0


__all__ = [
    "DEFAULT_MCP_PROTOCOL_VERSION",
    "DEFAULT_SQL_LIMIT",
    "FORBIDDEN_SQL_KEYWORDS",
    "KNOWN_STORE_TABLES",
    "MAX_SQL_LIMIT",
    "ReadOnlyDatabaseError",
    "ReadOnlyTelemetryDB",
    "SERVER_NAME",
    "SERVER_VERSION",
    "SQLValidationError",
    "SUCCESS_FLIGHT_OUTCOMES",
    "SUPPORTED_MCP_PROTOCOL_VERSIONS",
    "TelemetryMCPError",
    "TelemetryMCPServer",
    "build_arg_parser",
    "build_readonly_sqlite_uri",
    "build_tool_definitions",
    "main",
    "redact_secrets",
    "sanitize_value",
    "validate_readonly_sql",
]


if __name__ == "__main__":
    raise SystemExit(main())
