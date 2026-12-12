"""Space Race async HTTP + WebSocket wire protocol client and stream state machine.

Implements the official /docs/protocol Wire Protocol, Streaming & Error ICD:
- Company-plane authentication (Authorization: Bearer sr-..., X-API-Key, X-Spacerace-Source)
- Preview/tournament site password gate (/v1/gate/status, /v1/gate/unlock, sr_gate cookie)
- Compression (Accept-Encoding: gzip / br) and exact safe-vs-unsafe retry matrix
- Complete endpoint coverage (/v1/register, /v1/catalog, /v1/company/*, /v1/market/*, /v1/leaderboard, etc.)
- Single-use WS ticket minting (POST /v1/company/ws-ticket -> WS /ws/company/stream?ticket=wst-...)
- Reconnect & resume state machine handling hello epoch resets, buffer eviction gaps,
  stream_lagged HTTP cursor backfills, and all 9 CompanyStreamPacket kinds
- Strict secret redaction: raw bearer tokens and WS tickets are never logged or printed
"""

from __future__ import annotations

import asyncio
import importlib.util
import inspect
import json
import logging
import random
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Deque,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from websockets.asyncio.client import connect as default_ws_connect

from .actions import build_action_batch

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Protocol Constants & Secret Redaction
# ---------------------------------------------------------------------------

# Live server v18.3+ retains 32 ticks of stream packets (GET /v1/company/whoami -> retention_window_ticks: 32).
RETENTION_WINDOW_TICKS: int = 32
DEFAULT_HTTP_RETRY_DELAYS: Tuple[float, ...] = (0.35, 0.8, 1.6)
DEFAULT_WS_BACKOFF_DELAYS: Tuple[float, ...] = (0.5, 1.0, 2.0, 5.0)
RETRYABLE_HTTP_STATUSES: frozenset[int] = frozenset({429, 502, 503, 504})
VALID_SPACERACE_SOURCES: frozenset[str] = frozenset({"custom", "daemon", "mcp"})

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
STREAM_PACKET_KIND_SET: frozenset[str] = frozenset(STREAM_PACKET_KINDS)
CONTROL_FRAME_KINDS: frozenset[str] = frozenset({"hello", "stream_lagged"})

_SECRET_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(r"\bsr-[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bwst-[A-Za-z0-9._~+/=-]+"),
    re.compile(r"([?&](?:token|ticket|gate)=)[^&\s\"']+"),
    re.compile(r"(X-API-Key\s*:\s*)\S+", re.IGNORECASE),
)


def redact_secrets(text: str) -> str:
    """Strip any bearer tokens, WS tickets, API keys, or gate passwords from text."""
    out = str(text)
    out = _SECRET_PATTERNS[0].sub("Bearer <REDACTED>", out)
    out = _SECRET_PATTERNS[1].sub("sr-<REDACTED>", out)
    out = _SECRET_PATTERNS[2].sub("wst-<REDACTED>", out)
    out = _SECRET_PATTERNS[3].sub(r"\1<REDACTED>", out)
    out = _SECRET_PATTERNS[4].sub(r"\1<REDACTED>", out)
    return out


def _default_accept_encoding() -> str:
    has_br = (
        importlib.util.find_spec("brotli") is not None
        or importlib.util.find_spec("brotlicffi") is not None
    )
    return "gzip, br" if has_br else "gzip"


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SpaceRaceError(Exception):
    """Base exception for Space Race protocol errors."""


class SiteGateError(SpaceRaceError):
    """Raised when a preview/tournament site password gate blocks access or unlock fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 401,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.status_code = status_code
        self.payload = dict(payload) if payload else {}
        super().__init__(redact_secrets(message))


class SpaceRaceAPIError(SpaceRaceError):
    """Raised when the Space Race HTTP API returns a non-2xx status."""

    def __init__(
        self,
        status_code: int,
        detail: str,
        *,
        error_code: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
        retry_after_seconds: Optional[float] = None,
        retry_after_ticks: Optional[int] = None,
        method: Optional[str] = None,
        path: Optional[str] = None,
    ) -> None:
        self.status_code = int(status_code)
        self.error_code = error_code
        self.detail = redact_secrets(detail)
        self.payload = dict(payload) if payload else {}
        self.retry_after_seconds = retry_after_seconds
        self.retry_after_ticks = retry_after_ticks
        self.method = method
        self.path = path
        prefix = f"{method} {path} -> " if method and path else ""
        code_tag = f" ({error_code})" if error_code else ""
        super().__init__(f"{prefix}HTTP {self.status_code}{code_tag}: {self.detail}")

    @property
    def is_rate_limited(self) -> bool:
        return self.status_code == 429

    @property
    def is_insufficient_funds(self) -> bool:
        return self.status_code == 402

    @property
    def is_two_plane_forbidden(self) -> bool:
        return self.status_code == 403

    @property
    def is_compile_error(self) -> bool:
        return self.error_code == "compile_error"


# ---------------------------------------------------------------------------
# Wire Frame & Response Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WsTicket:
    """Single-use 60 s WebSocket ticket minted by POST /v1/company/ws-ticket."""

    ok: bool
    ticket: str
    expires_in_seconds: int = 60
    scope: str = ""

    def __repr__(self) -> str:
        return (
            f"WsTicket(ok={self.ok!r}, ticket='wst-<REDACTED>', "
            f"expires_in_seconds={self.expires_in_seconds!r}, scope={self.scope!r})"
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "WsTicket":
        ticket = payload.get("ticket")
        if not isinstance(ticket, str) or not ticket:
            raise SpaceRaceError("ws-ticket response missing 'ticket'")
        return cls(
            ok=bool(payload.get("ok", True)),
            ticket=ticket,
            expires_in_seconds=int(payload.get("expires_in_seconds", 60)),
            scope=str(payload.get("scope", "")),
        )


@dataclass(frozen=True)
class HelloFrame:
    """Initial control frame emitted on WS /ws/company/stream connect."""

    stream_epoch: int
    latest_seq: int
    min_available_seq: int
    retention_window_ticks: int = RETENTION_WINDOW_TICKS
    company_id: Optional[str] = None
    current_tick: int = 0
    home_spaceport_id: Optional[str] = None
    buffer_evicted_before_seq: Optional[int] = None
    buffer_evicted_before_tick: Optional[int] = None
    kind: str = "hello"

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "HelloFrame":
        return cls(
            stream_epoch=int(payload.get("stream_epoch", 0)),
            latest_seq=int(payload.get("latest_seq", 0)),
            min_available_seq=int(payload.get("min_available_seq", 0)),
            retention_window_ticks=int(payload.get("retention_window_ticks", RETENTION_WINDOW_TICKS)),
            company_id=payload.get("company_id"),
            current_tick=int(payload.get("current_tick", 0)),
            home_spaceport_id=payload.get("home_spaceport_id"),
            buffer_evicted_before_seq=(
                int(payload["buffer_evicted_before_seq"])
                if payload.get("buffer_evicted_before_seq") is not None
                else None
            ),
            buffer_evicted_before_tick=(
                int(payload["buffer_evicted_before_tick"])
                if payload.get("buffer_evicted_before_tick") is not None
                else None
            ),
        )


@dataclass(frozen=True)
class StreamLaggedFrame:
    """Slow-consumer warning frame emitted when WS reader lags behind server ring."""

    skipped: int
    latest_seq: int
    min_available_seq: int
    hint: str = ""
    kind: str = "stream_lagged"

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "StreamLaggedFrame":
        return cls(
            skipped=int(payload.get("skipped", 0)),
            latest_seq=int(payload.get("latest_seq", 0)),
            min_available_seq=int(payload.get("min_available_seq", 0)),
            hint=str(payload.get("hint", "")),
        )


@dataclass(frozen=True)
class StreamPacket:
    """Parsed CompanyStreamPacket envelope from WS or GET /v1/company/stream."""

    seq: int
    tick: int
    kind: str
    data: Dict[str, Any] = field(default_factory=dict)
    stream_epoch: int = 0

    @property
    def key(self) -> Tuple[int, int]:
        """Idempotent primary key `(stream_epoch, seq)`."""
        return (self.stream_epoch, self.seq)

    @property
    def is_known_kind(self) -> bool:
        return self.kind in STREAM_PACKET_KIND_SET

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stream_epoch": self.stream_epoch,
            "seq": self.seq,
            "tick": self.tick,
            "kind": self.kind,
            "data": dict(self.data),
        }

    @classmethod
    def from_dict(
        cls,
        payload: Mapping[str, Any],
        *,
        stream_epoch: Optional[int] = None,
    ) -> "StreamPacket":
        if "seq" not in payload or "kind" not in payload:
            raise SpaceRaceError(f"Invalid CompanyStreamPacket envelope: missing seq/kind ({list(payload.keys())})")
        data_raw = payload.get("data")
        if data_raw is None:
            data_dict: Dict[str, Any] = {}
        elif isinstance(data_raw, Mapping):
            data_dict = dict(data_raw)
        else:
            raise SpaceRaceError("CompanyStreamPacket 'data' field must be an object/dict")

        epoch_val = (
            int(stream_epoch)
            if stream_epoch is not None
            else int(payload.get("stream_epoch", 0))
        )
        tick_val = int(payload.get("tick", data_dict.get("tick", 0)))
        return cls(
            seq=int(payload["seq"]),
            tick=tick_val,
            kind=str(payload["kind"]),
            data=data_dict,
            stream_epoch=epoch_val,
        )


@dataclass(frozen=True)
class StreamPage:
    """Response payload for GET /v1/company/stream?after_seq=N&limit=M."""

    company_id: str
    current_tick: int
    stream_epoch: int
    retention_window_ticks: int
    min_available_seq: int
    latest_seq: int
    buffer_evicted_before_seq: Optional[int]
    buffer_evicted_before_tick: Optional[int]
    has_more: bool
    packets: List[StreamPacket]

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "StreamPage":
        epoch = int(payload.get("stream_epoch", 0))
        raw_packets = payload.get("packets") or []
        packets = [StreamPacket.from_dict(p, stream_epoch=epoch) for p in raw_packets]
        return cls(
            company_id=str(payload.get("company_id", "")),
            current_tick=int(payload.get("current_tick", 0)),
            stream_epoch=epoch,
            retention_window_ticks=int(payload.get("retention_window_ticks", RETENTION_WINDOW_TICKS)),
            min_available_seq=int(payload.get("min_available_seq", 0)),
            latest_seq=int(payload.get("latest_seq", 0)),
            buffer_evicted_before_seq=(
                int(payload["buffer_evicted_before_seq"])
                if payload.get("buffer_evicted_before_seq") is not None
                else None
            ),
            buffer_evicted_before_tick=(
                int(payload["buffer_evicted_before_tick"])
                if payload.get("buffer_evicted_before_tick") is not None
                else None
            ),
            has_more=bool(payload.get("has_more", False)),
            packets=packets,
        )


def parse_stream_frame(
    frame: Union[str, bytes, bytearray, Mapping[str, Any]],
    *,
    stream_epoch: int = 0,
) -> Union[HelloFrame, StreamLaggedFrame, StreamPacket]:
    """Parse a raw WS JSON frame or dict into HelloFrame, StreamLaggedFrame, or StreamPacket."""
    if isinstance(frame, (bytes, bytearray)):
        obj = json.loads(frame.decode("utf-8"))
    elif isinstance(frame, str):
        obj = json.loads(frame)
    elif isinstance(frame, Mapping):
        obj = frame
    else:
        raise SpaceRaceError(f"Unsupported frame type: {type(frame).__name__}")

    if not isinstance(obj, Mapping):
        raise SpaceRaceError("Stream frame JSON must decode to an object")

    kind = obj.get("kind")
    if kind == "hello":
        return HelloFrame.from_dict(obj)
    if kind == "stream_lagged":
        return StreamLaggedFrame.from_dict(obj)
    return StreamPacket.from_dict(obj, stream_epoch=stream_epoch)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _looks_like_site_gate(status_code: int, payload: Mapping[str, Any], text: str) -> bool:
    if status_code != 401:
        return False
    if payload.get("site_password_enabled") is True:
        return True
    err = str(payload.get("error", "")).lower()
    detail = str(payload.get("detail", payload.get("message", ""))).lower()
    combined = f"{err} {detail} {text.lower()}"
    return any(
        needle in combined
        for needle in (
            "site_gate",
            "site_password",
            "gate_required",
            "password gate",
            "sr_gate",
            "/v1/gate/unlock",
        )
    )


def _extract_retry_after(resp: httpx.Response, payload: Mapping[str, Any]) -> Tuple[Optional[float], Optional[int]]:
    retry_s: Optional[float] = None
    retry_ticks: Optional[int] = None
    hdr = resp.headers.get("Retry-After")
    if hdr is not None:
        try:
            retry_s = float(hdr)
        except ValueError:
            retry_s = None
    if retry_s is None and payload.get("retry_after_seconds") is not None:
        try:
            retry_s = float(payload["retry_after_seconds"])
        except (TypeError, ValueError):
            retry_s = None
    if payload.get("retry_after_ticks") is not None:
        try:
            retry_ticks = int(payload["retry_after_ticks"])
        except (TypeError, ValueError):
            retry_ticks = None
    return retry_s, retry_ticks


def _build_ws_base_url(http_base_url: str) -> str:
    parsed = urlsplit(http_base_url.rstrip("/"))
    if parsed.scheme == "https":
        scheme = "wss"
    elif parsed.scheme == "http":
        scheme = "ws"
    elif parsed.scheme in ("ws", "wss"):
        scheme = parsed.scheme
    else:
        raise ValueError(f"Unsupported base_url scheme: {parsed.scheme!r}")
    return urlunsplit((scheme, parsed.netloc, parsed.path, "", ""))


def _default_ws_ssl_context() -> "ssl.SSLContext":
    import ssl

    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:  # pragma: no cover - certifi missing
        return ssl.create_default_context()


async def _maybe_await(fn: Optional[Callable[..., Any]], *args: Any, **kwargs: Any) -> Any:
    if fn is None:
        return None
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


# ---------------------------------------------------------------------------
# DSN Quota Token Bucket & Rate-Limit Backoff
# ---------------------------------------------------------------------------


class DsnTokenBucket:
    """Sliding-window token bucket enforcing Space Race DSN telemetry quotas.

    Official Space Race DSN quotas:
    - Full snapshot (`GET /v1/company/state` or `telemetry?compact=0`): 1 per 32 ticks.
    - Compact snapshot (`GET /v1/company/telemetry?compact=1`): 2 per 16 ticks.

    Also tracks server `retry_after_ticks` / `retry_after_seconds` penalties with
    jittered exponential backoff so gap-recovery never storms the API or drops WS.
    """

    def __init__(
        self,
        *,
        full_limit: int = 1,
        full_window_ticks: int = 32,
        compact_limit: int = 2,
        compact_window_ticks: int = 16,
        tick_seconds: float = 1.0,
        jitter_ratio: float = 0.15,
        max_backoff_s: float = 60.0,
        now_fn: Optional[Callable[[], float]] = None,
        rand_fn: Optional[Callable[[], float]] = None,
    ) -> None:
        self.full_limit = max(1, int(full_limit))
        self.full_window_ticks = max(1, int(full_window_ticks))
        self.compact_limit = max(1, int(compact_limit))
        self.compact_window_ticks = max(1, int(compact_window_ticks))
        self.tick_seconds = max(0.01, float(tick_seconds))
        self.jitter_ratio = max(0.0, float(jitter_ratio))
        self.max_backoff_s = max(0.1, float(max_backoff_s))
        self._now_fn: Callable[[], float] = now_fn or time.monotonic
        self._rand_fn: Callable[[], float] = rand_fn or random.random

        self._anchor_tick: float = 0.0
        self._anchor_mono: float = self._now_fn()
        self._grants: Dict[str, Deque[float]] = {
            "full": deque(),
            "compact": deque(),
        }
        self._blocked_until_tick: Dict[str, float] = {"full": 0.0, "compact": 0.0}
        self._blocked_until_mono: Dict[str, float] = {"full": 0.0, "compact": 0.0}
        self._consecutive_429: Dict[str, int] = {"full": 0, "compact": 0}

    def _spec(self, kind: str) -> Tuple[int, int]:
        if kind == "full":
            return (self.full_limit, self.full_window_ticks)
        if kind == "compact":
            return (self.compact_limit, self.compact_window_ticks)
        raise ValueError(f"Unsupported DSN bucket kind: {kind!r}")

    def _effective_tick(self, current_tick: Optional[int] = None) -> float:
        now = self._now_fn()
        elapsed_ticks = max(0.0, (now - self._anchor_mono) / self.tick_seconds)
        if current_tick is not None and current_tick > 0:
            tick_f = float(current_tick)
            if tick_f == self._anchor_tick:
                return tick_f + elapsed_ticks
            self._anchor_tick = tick_f
            self._anchor_mono = now
            return tick_f
        return self._anchor_tick + elapsed_ticks

    def _jittered(self, base_s: float) -> float:
        base = max(0.0, float(base_s))
        if base <= 0.0 or self.jitter_ratio <= 0.0:
            return min(self.max_backoff_s, base)
        jitter = base * self.jitter_ratio * float(self._rand_fn())
        return min(self.max_backoff_s, base + jitter)

    def reset(self) -> None:
        """Clear sliding windows and rate-limit blocks (e.g. on server epoch reset)."""
        now = self._now_fn()
        self._anchor_tick = 0.0
        self._anchor_mono = now
        self._grants["full"].clear()
        self._grants["compact"].clear()
        self._blocked_until_tick = {"full": 0.0, "compact": 0.0}
        self._blocked_until_mono = {"full": 0.0, "compact": 0.0}
        self._consecutive_429 = {"full": 0, "compact": 0}

    def try_acquire(
        self,
        kind: Literal["full", "compact"] = "compact",
        *,
        current_tick: Optional[int] = None,
    ) -> Tuple[bool, float]:
        """Attempt to consume 1 DSN token for `kind`; returns `(allowed, wait_seconds)`."""
        limit, window_ticks = self._spec(kind)
        now = self._now_fn()
        eff_tick = self._effective_tick(current_tick)

        blocked_mono_rem = max(0.0, self._blocked_until_mono[kind] - now)
        if self._blocked_until_tick[kind] > 0.0 and current_tick is not None and current_tick > 0:
            blocked_tick_rem = max(0.0, (self._blocked_until_tick[kind] - eff_tick) * self.tick_seconds)
            if blocked_tick_rem <= 0.0:
                self._blocked_until_tick[kind] = 0.0
                self._blocked_until_mono[kind] = 0.0
                blocked_mono_rem = 0.0
            else:
                return (False, self._jittered(blocked_tick_rem))
        elif blocked_mono_rem > 0.0:
            return (False, self._jittered(blocked_mono_rem))

        q = self._grants[kind]
        cutoff = eff_tick - float(window_ticks)
        while q and q[0] <= cutoff:
            q.popleft()

        if len(q) >= limit:
            wait_ticks = max(0.0, (q[0] + float(window_ticks)) - eff_tick)
            return (False, self._jittered(wait_ticks * self.tick_seconds))

        q.append(eff_tick)
        self._consecutive_429[kind] = 0
        return (True, 0.0)

    def compute_backoff_seconds(
        self,
        *,
        retry_after_ticks: Optional[int] = None,
        retry_after_seconds: Optional[float] = None,
        attempt: int = 0,
    ) -> float:
        """Compute jittered backoff respecting `retry_after_ticks` and `retry_after_seconds`."""
        exp_base = min(self.max_backoff_s, float(2 ** min(max(0, attempt), 5)))
        tick_wait = (
            max(0.0, float(retry_after_ticks) * self.tick_seconds)
            if retry_after_ticks is not None and retry_after_ticks > 0
            else 0.0
        )
        sec_wait = (
            max(0.0, float(retry_after_seconds))
            if retry_after_seconds is not None and retry_after_seconds > 0
            else 0.0
        )
        base = max(exp_base, tick_wait, sec_wait)
        return self._jittered(base)

    def record_rate_limit(
        self,
        kind: Literal["full", "compact"] = "compact",
        *,
        current_tick: Optional[int] = None,
        retry_after_ticks: Optional[int] = None,
        retry_after_seconds: Optional[float] = None,
    ) -> float:
        """Record a server 429 response and block further `kind` requests until cooldown expires."""
        self._spec(kind)
        now = self._now_fn()
        eff_tick = self._effective_tick(current_tick)
        attempt = self._consecutive_429[kind]
        self._consecutive_429[kind] = attempt + 1
        delay_s = self.compute_backoff_seconds(
            retry_after_ticks=retry_after_ticks,
            retry_after_seconds=retry_after_seconds,
            attempt=attempt,
        )
        if retry_after_ticks is not None and retry_after_ticks > 0:
            self._blocked_until_tick[kind] = max(
                self._blocked_until_tick[kind],
                eff_tick + float(retry_after_ticks),
            )
        self._blocked_until_mono[kind] = max(self._blocked_until_mono[kind], now + delay_s)
        return delay_s


# ---------------------------------------------------------------------------
# SpaceRaceClient (Async HTTP + WebSocket)
# ---------------------------------------------------------------------------


class SpaceRaceClient:
    """Async Space Race HTTP/1.1+HTTP/2 + WebSocket wire protocol client."""

    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        *,
        auth_mode: Literal["bearer", "api_key", "both"] = "bearer",
        source: Optional[str] = "daemon",
        gate_password: Optional[str] = None,
        auto_unlock_gate: bool = True,
        accept_encoding: Optional[str] = None,
        timeout_s: float = 15.0,
        retry_delays: Sequence[float] = DEFAULT_HTTP_RETRY_DELAYS,
        ws_backoff_delays: Sequence[float] = DEFAULT_WS_BACKOFF_DELAYS,
        ws_ping_interval: Optional[float] = 20.0,
        ws_ping_timeout: Optional[float] = 20.0,
        http_client: Optional[httpx.AsyncClient] = None,
        ws_connect_fn: Optional[Callable[..., Any]] = None,
        sleep_fn: Optional[Callable[[float], Awaitable[None]]] = None,
        dsn_bucket: Optional[DsnTokenBucket] = None,
    ) -> None:
        if not base_url or not isinstance(base_url, str):
            raise ValueError("base_url must be a non-empty URL string")
        if auth_mode not in ("bearer", "api_key", "both"):
            raise ValueError(f"auth_mode must be 'bearer', 'api_key', or 'both', got {auth_mode!r}")
        if source is not None and source not in VALID_SPACERACE_SOURCES:
            raise ValueError(f"source must be one of {sorted(VALID_SPACERACE_SOURCES)}, got {source!r}")

        self.base_url: str = base_url.rstrip("/")
        self.ws_base_url: str = _build_ws_base_url(self.base_url)
        self._token: Optional[str] = token
        self.auth_mode: Literal["bearer", "api_key", "both"] = auth_mode
        self.source: Optional[str] = source
        self._gate_password: Optional[str] = gate_password
        self.auto_unlock_gate: bool = auto_unlock_gate
        self._gate_cookie: Optional[str] = None
        self.accept_encoding: str = accept_encoding or _default_accept_encoding()
        self.timeout_s: float = float(timeout_s)
        self.retry_delays: Tuple[float, ...] = tuple(float(d) for d in retry_delays)
        self.ws_backoff_delays: Tuple[float, ...] = tuple(float(d) for d in ws_backoff_delays)
        self.ws_ping_interval = ws_ping_interval
        self.ws_ping_timeout = ws_ping_timeout

        self._owns_http_client: bool = http_client is None
        self._http: httpx.AsyncClient = http_client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout_s,
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        self._ws_connect_fn: Callable[..., Any] = ws_connect_fn or default_ws_connect
        self._sleep: Callable[[float], Awaitable[None]] = sleep_fn or asyncio.sleep
        self.dsn_bucket: DsnTokenBucket = dsn_bucket or DsnTokenBucket()

    def __repr__(self) -> str:
        return (
            f"SpaceRaceClient(base_url={self.base_url!r}, auth_mode={self.auth_mode!r}, "
            f"source={self.source!r}, has_token={bool(self._token)})"
        )

    @property
    def has_token(self) -> bool:
        return bool(self._token)

    def set_token(self, token: Optional[str]) -> None:
        self._token = token

    def _redact(self, text: str) -> str:
        out = redact_secrets(text)
        if self._token and self._token in out:
            out = out.replace(self._token, "<REDACTED>")
        if self._gate_password and self._gate_password in out:
            out = out.replace(self._gate_password, "<REDACTED>")
        return out

    async def aclose(self) -> None:
        if self._owns_http_client:
            await self._http.aclose()

    async def close(self) -> None:
        await self.aclose()

    async def __aenter__(self) -> "SpaceRaceClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    def build_headers(
        self,
        *,
        include_auth: bool = True,
        extra_headers: Optional[Mapping[str, str]] = None,
    ) -> Dict[str, str]:
        """Construct wire headers (Accept-Encoding, X-Spacerace-Source, auth, gate cookie)."""
        headers: Dict[str, str] = {
            "Accept-Encoding": self.accept_encoding,
        }
        if self.source:
            headers["X-Spacerace-Source"] = self.source
        if include_auth and self._token:
            if self.auth_mode in ("bearer", "both"):
                headers["Authorization"] = f"Bearer {self._token}"
            if self.auth_mode in ("api_key", "both"):
                headers["X-API-Key"] = self._token
        if self._gate_cookie:
            headers["Cookie"] = f"sr_gate={self._gate_cookie}"
        if extra_headers:
            headers.update(extra_headers)
        return headers

    def build_ws_stream_url(self, ticket: str, after_seq: Optional[int] = None) -> str:
        """Build WS /ws/company/stream URL carrying only the single-use ticket (never sr-...)."""
        params: Dict[str, Any] = {"ticket": ticket}
        if after_seq is not None:
            params["after_seq"] = int(after_seq)
        return f"{self.ws_base_url}/ws/company/stream?{urlencode(params)}"

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        json_body: Optional[Any] = None,
        include_auth: bool = True,
        extra_headers: Optional[Mapping[str, str]] = None,
        retryable: bool = False,
        expect_json: bool = True,
        _gate_unlocked_attempt: bool = False,
    ) -> Any:
        url = path if path.startswith("http://") or path.startswith("https://") else f"{self.base_url}{path}"
        max_attempts = (len(self.retry_delays) + 1) if retryable else 1
        last_exc: Optional[BaseException] = None

        for attempt in range(max_attempts):
            headers = self.build_headers(include_auth=include_auth, extra_headers=extra_headers)
            try:
                resp = await self._http.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.TransportError as exc:
                last_exc = exc
                if retryable and attempt < len(self.retry_delays):
                    delay = self.retry_delays[attempt]
                    logger.warning(
                        "SpaceRace %s %s transport error (%s); retrying in %.2fs",
                        method,
                        path,
                        self._redact(str(exc)),
                        delay,
                    )
                    await self._sleep(delay)
                    continue
                raise SpaceRaceError(
                    self._redact(f"{method} {path} transport failure: {exc}")
                ) from exc

            # Persist sr_gate cookie if server sets one on any response
            if "sr_gate" in resp.cookies:
                self._gate_cookie = resp.cookies.get("sr_gate")

            if 200 <= resp.status_code < 300:
                if not expect_json:
                    return resp.text
                if not resp.content:
                    return {}
                return resp.json()

            payload: Dict[str, Any] = {}
            body_text = ""
            try:
                parsed = resp.json()
                if isinstance(parsed, dict):
                    payload = parsed
                else:
                    body_text = str(parsed)
            except Exception:
                body_text = resp.text[:500]

            if _looks_like_site_gate(resp.status_code, payload, body_text):
                if (
                    self.auto_unlock_gate
                    and self._gate_password
                    and not _gate_unlocked_attempt
                    and not path.startswith("/v1/gate/")
                ):
                    await self.unlock_gate(self._gate_password)
                    return await self._request(
                        method,
                        path,
                        params=params,
                        json_body=json_body,
                        include_auth=include_auth,
                        extra_headers=extra_headers,
                        retryable=retryable,
                        expect_json=expect_json,
                        _gate_unlocked_attempt=True,
                    )
                raise SiteGateError(
                    self._redact(
                        str(
                            payload.get("detail")
                            or payload.get("error")
                            or body_text
                            or "Site password gate enabled (HTTP 401)"
                        )
                    ),
                    status_code=resp.status_code,
                    payload=payload,
                )

            retry_after_s, retry_after_ticks = _extract_retry_after(resp, payload)
            if retryable and resp.status_code in RETRYABLE_HTTP_STATUSES and attempt < len(self.retry_delays):
                base_delay = self.retry_delays[attempt]
                wait_s = max(base_delay, retry_after_s or 0.0)
                logger.warning(
                    "SpaceRace %s %s returned HTTP %d; retrying in %.2fs",
                    method,
                    path,
                    resp.status_code,
                    wait_s,
                )
                await self._sleep(wait_s)
                continue

            error_code = payload.get("error")
            detail = (
                payload.get("detail")
                or payload.get("message")
                or payload.get("hint")
                or (str(error_code) if error_code else None)
                or body_text
                or f"HTTP {resp.status_code}"
            )
            raise SpaceRaceAPIError(
                resp.status_code,
                self._redact(str(detail)),
                error_code=str(error_code) if error_code is not None else None,
                payload=payload,
                retry_after_seconds=retry_after_s,
                retry_after_ticks=retry_after_ticks,
                method=method,
                path=path,
            )

        raise SpaceRaceError(self._redact(f"{method} {path} failed: {last_exc}"))

    # -----------------------------------------------------------------------
    # Site Gate, Public & Discovery Endpoints ($0)
    # -----------------------------------------------------------------------

    async def get_gate_status(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/gate/status", include_auth=False, retryable=True)

    async def unlock_gate(self, password: str) -> Dict[str, Any]:
        """Unlock a site-password-gated server via POST /v1/gate/unlock and store sr_gate cookie."""
        if not isinstance(password, str) or not password:
            raise SiteGateError("Site gate password must be non-empty")
        headers = self.build_headers(include_auth=False)
        url = f"{self.base_url}/v1/gate/unlock"
        try:
            resp = await self._http.post(url, json={"password": password}, headers=headers)
        except httpx.TransportError as exc:
            raise SiteGateError(f"Gate unlock transport error: {exc}") from exc

        payload: Dict[str, Any] = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                payload = parsed
        except Exception:
            pass

        if resp.status_code >= 400:
            raise SiteGateError(
                payload.get("detail") or payload.get("error") or f"Gate unlock failed (HTTP {resp.status_code})",
                status_code=resp.status_code,
                payload=payload,
            )

        cookie_val = resp.cookies.get("sr_gate")
        if not cookie_val:
            set_cookie = resp.headers.get("set-cookie", "")
            m = re.search(r"sr_gate=([^;\s]+)", set_cookie)
            if m:
                cookie_val = m.group(1)
        if not cookie_val and isinstance(payload.get("sr_gate"), str):
            cookie_val = payload["sr_gate"]
        if cookie_val:
            self._gate_cookie = cookie_val
        return payload

    async def get_health(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/health", include_auth=False, retryable=True)

    async def get_metrics(self, *, prometheus: bool = False) -> Union[Dict[str, Any], str]:
        if prometheus:
            return await self._request(
                "GET",
                "/metrics",
                include_auth=False,
                extra_headers={"Accept": "text/plain"},
                retryable=True,
                expect_json=False,
            )
        return await self._request("GET", "/metrics", include_auth=False, retryable=True)

    async def get_event(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/event", include_auth=True, retryable=True)

    async def register(
        self,
        name: str,
        email: str,
        members: Sequence[str],
        passcode: Optional[str] = None,
        *,
        set_token: bool = True,
    ) -> Dict[str, Any]:
        """POST /v1/register (NEVER blindly retried per /docs/protocol Section 2)."""
        body: Dict[str, Any] = {
            "name": name,
            "email": email,
            "members": list(members),
        }
        if passcode is not None:
            body["passcode"] = passcode
        res = await self._request(
            "POST",
            "/v1/register",
            json_body=body,
            include_auth=False,
            retryable=False,
        )
        if set_token and isinstance(res, dict) and isinstance(res.get("token"), str):
            self._token = res["token"]
        return res

    async def get_catalog(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/catalog", include_auth=True, retryable=True)

    async def get_openapi(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/openapi.json", include_auth=True, retryable=True)

    async def get_schema(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/schema", include_auth=True, retryable=True)

    async def get_market_macro(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/market/macro", include_auth=True, retryable=True)

    async def get_market_orderbook(
        self,
        *,
        node_id: Optional[str] = None,
        commodity: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {}
        if node_id is not None:
            params["node_id"] = node_id
        if commodity is not None:
            params["commodity"] = commodity
        return await self._request(
            "GET",
            "/v1/market/orderbook",
            params=params or None,
            include_auth=True,
            retryable=True,
        )

    async def get_rfps(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/rfps", include_auth=True, retryable=True)

    async def get_p2p_listings(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/p2p/listings", include_auth=True, retryable=True)

    async def get_comms(self, *, since_tick: Optional[int] = None) -> Dict[str, Any]:
        params = {"since_tick": int(since_tick)} if since_tick is not None else None
        return await self._request("GET", "/v1/comms", params=params, include_auth=True, retryable=True)

    async def get_leaderboard(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/leaderboard", include_auth=True, retryable=True)

    # -----------------------------------------------------------------------
    # Company Plane Endpoints (Bearer sr-...)
    # -----------------------------------------------------------------------

    async def get_whoami(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/company/whoami", include_auth=True, retryable=True)

    async def mint_ws_ticket(self) -> WsTicket:
        """POST /v1/company/ws-ticket (safe to retry per /docs/protocol Section 2)."""
        res = await self._request("POST", "/v1/company/ws-ticket", include_auth=True, retryable=True)
        return WsTicket.from_dict(res)

    async def get_stream_page(self, after_seq: int = 0, limit: int = 200) -> StreamPage:
        """GET /v1/company/stream?after_seq=N&limit=M (limit clamped to 1..=1000)."""
        eff_limit = max(1, min(1000, int(limit)))
        res = await self._request(
            "GET",
            "/v1/company/stream",
            params={"after_seq": int(after_seq), "limit": eff_limit},
            include_auth=True,
            retryable=True,
        )
        return StreamPage.from_dict(res)

    async def backfill_stream(
        self,
        after_seq: int,
        *,
        limit: int = 1000,
        stream_epoch: Optional[int] = None,
        on_packet: Optional[Callable[[StreamPacket], Any]] = None,
    ) -> Tuple[int, int, List[StreamPacket]]:
        """Loop GET /v1/company/stream while has_more == True, deduplicating by (stream_epoch, seq)."""
        cursor = int(after_seq)
        epoch = int(stream_epoch or 0)
        seen: Set[Tuple[int, int]] = set()
        collected: List[StreamPacket] = []

        while True:
            page = await self.get_stream_page(after_seq=cursor, limit=limit)
            epoch = page.stream_epoch
            progressed = False
            for pkt in page.packets:
                if pkt.key in seen:
                    continue
                seen.add(pkt.key)
                collected.append(pkt)
                if pkt.seq > cursor:
                    cursor = pkt.seq
                    progressed = True
                await _maybe_await(on_packet, pkt)
            if not page.has_more or not progressed:
                break
        return epoch, cursor, collected

    async def get_company_telemetry(self, *, compact: bool = True) -> Dict[str, Any]:
        """GET /v1/company/telemetry?compact=1|0 (DSN-metered cold-recovery resync)."""
        return await self._request(
            "GET",
            "/v1/company/telemetry",
            params={"compact": 1 if compact else 0},
            include_auth=True,
            retryable=True,
        )

    async def get_company_state(self) -> Dict[str, Any]:
        """GET /v1/company/state (full cold-recovery snapshot ONLY; 1 free / 32 ticks)."""
        return await self._request("GET", "/v1/company/state", include_auth=True, retryable=True)

    async def get_company_events(self, *, since_tick: Optional[int] = None) -> Dict[str, Any]:
        params = {"since_tick": int(since_tick)} if since_tick is not None else None
        return await self._request(
            "GET",
            "/v1/company/events",
            params=params,
            include_auth=True,
            retryable=True,
        )

    async def get_p2p_contracts(self) -> Dict[str, Any]:
        return await self._request("GET", "/v1/p2p/contracts", include_auth=True, retryable=True)

    async def post_actions(
        self,
        actions: Sequence[Mapping[str, Any]],
        *,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """POST /v1/company/actions.

        Safe retry is enabled ONLY when `idempotency_key` is provided (per /docs/protocol Section 2).
        """
        body: Dict[str, Any] = {"actions": [dict(a) for a in actions]}
        has_key = isinstance(idempotency_key, str) and bool(idempotency_key.strip())
        if has_key:
            body["idempotency_key"] = idempotency_key
        return await self._request(
            "POST",
            "/v1/company/actions",
            json_body=body,
            include_auth=True,
            retryable=has_key,
        )

    async def submit_actions(
        self,
        actions: Sequence[Mapping[str, Any]],
        *,
        idempotency_key: Optional[str] = None,
        validate: bool = True,
        existing_resting_orders: int = 0,
        launches_this_tick: int = 0,
    ) -> Dict[str, Any]:
        """Validate actions locally (deny_unknown_fields + caps) and enqueue via POST /v1/company/actions."""
        if validate:
            batch = build_action_batch(
                actions,
                idempotency_key=idempotency_key,
                existing_resting_orders=existing_resting_orders,
                launches_this_tick=launches_this_tick,
            )
            return await self.post_actions(
                batch["actions"],
                idempotency_key=batch["idempotency_key"],
            )
        return await self.post_actions(actions, idempotency_key=idempotency_key)

    async def get_submission(self) -> Dict[str, Any]:
        """GET /v1/company/submission ($0): tournament project submission status."""
        return await self._request("GET", "/v1/company/submission", include_auth=True, retryable=True)

    async def submit_project(
        self,
        *,
        github_repo_url: str,
        video_url: str,
        architecture_notes: Optional[str] = None,
    ) -> Dict[str, Any]:
        """POST /v1/company/submission ($0): submit/update repo URL, demo video URL and notes (<= 2,000 chars)."""
        repo = str(github_repo_url).strip()
        video = str(video_url).strip()
        if not repo.startswith("https://github.com/") or repo.rstrip("/").count("/") != 4:
            raise ValueError("github_repo_url must look like https://github.com/<owner>/<repo>")
        if not video.startswith("https://"):
            raise ValueError("video_url must be an https:// link")
        body: Dict[str, Any] = {"github_repo_url": repo.rstrip("/"), "video_url": video}
        if architecture_notes is not None:
            notes = str(architecture_notes)
            if len(notes) > 2000:
                raise ValueError("architecture_notes must be <= 2,000 characters")
            body["architecture_notes"] = notes
        # Not retryable: a duplicated POST is harmless server-side, but we never blindly replay writes.
        return await self._request(
            "POST",
            "/v1/company/submission",
            json_body=body,
            include_auth=True,
            retryable=False,
        )

    async def run_flight_test_stand(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """POST /v1/company/test-stand/flight ($2,000/run; NEVER blindly retried)."""
        return await self._request(
            "POST",
            "/v1/company/test-stand/flight",
            json_body=dict(payload),
            include_auth=True,
            retryable=False,
        )

    async def run_autonomy_test_stand(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """POST /v1/company/test-stand/autonomy ($750/run; NEVER blindly retried)."""
        return await self._request(
            "POST",
            "/v1/company/test-stand/autonomy",
            json_body=dict(payload),
            include_auth=True,
            retryable=False,
        )

    # -----------------------------------------------------------------------
    # WebSocket Stream Reconnect & Resume State Machine
    # -----------------------------------------------------------------------

    async def _safe_dsn_resync(
        self,
        *,
        bucket: DsnTokenBucket,
        current_tick: Optional[int],
        store: Optional[Any],
        on_resync: Optional[Callable[[Dict[str, Any]], Any]],
        prefer_compact_fallback: bool = True,
        allow_sleep_retry: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Pull cold-recovery state or compact telemetry gated by DsnTokenBucket + retry_after_ticks."""
        attempts: List[Tuple[Literal["full", "compact"], str, Callable[[], Awaitable[Dict[str, Any]]]]] = [
            ("full", "state", self.get_company_state),
        ]
        if prefer_compact_fallback:
            attempts.append(
                ("compact", "telemetry_compact", lambda: self.get_company_telemetry(compact=True))
            )

        for dsn_kind, snap_source, fetcher in attempts:
            allowed, wait_s = bucket.try_acquire(dsn_kind, current_tick=current_tick)
            if not allowed:
                if allow_sleep_retry and wait_s > 0.0 and dsn_kind == "full":
                    logger.warning(
                        "DSN %s quota throttled; sleeping %.2fs before resync",
                        dsn_kind,
                        wait_s,
                    )
                    await self._sleep(wait_s)
                    allowed, wait_s = bucket.try_acquire(dsn_kind, current_tick=current_tick)
                if not allowed:
                    logger.info(
                        "DSN %s resync skipped by token bucket (cooldown %.2fs)",
                        dsn_kind,
                        wait_s,
                    )
                    continue
            try:
                snap = await fetcher()
            except SpaceRaceAPIError as exc:
                if exc.is_rate_limited:
                    delay_s = bucket.record_rate_limit(
                        dsn_kind,
                        current_tick=current_tick,
                        retry_after_ticks=exc.retry_after_ticks,
                        retry_after_seconds=exc.retry_after_seconds,
                    )
                    logger.warning(
                        "DSN %s resync rate-limited (retry_after_ticks=%s); backing off %.2fs",
                        dsn_kind,
                        exc.retry_after_ticks,
                        delay_s,
                    )
                    if allow_sleep_retry and delay_s > 0.0:
                        await self._sleep(delay_s)
                    continue
                logger.warning(
                    "DSN %s resync failed cleanly (%s)",
                    dsn_kind,
                    self._redact(str(exc)),
                )
                return None
            except SiteGateError:
                raise
            except Exception as exc:
                logger.warning(
                    "DSN %s resync error (%s)",
                    dsn_kind,
                    self._redact(str(exc)),
                )
                return None

            if store is not None and hasattr(store, "record_company_state"):
                store.record_company_state(snap, source=snap_source)
            await _maybe_await(on_resync, snap)
            return snap
        return None

    async def iter_stream(
        self,
        *,
        after_seq: Optional[int] = None,
        stream_epoch: int = 0,
        store: Optional[Any] = None,
        stop_event: Optional[asyncio.Event] = None,
        max_reconnects: Optional[int] = None,
        resync_on_reset: bool = True,
        resync_on_gap: bool = True,
        dsn_bucket: Optional[DsnTokenBucket] = None,
        on_hello: Optional[Callable[[HelloFrame], Any]] = None,
        on_epoch_reset: Optional[Callable[[HelloFrame, int, int], Any]] = None,
        on_gap: Optional[Callable[[HelloFrame, int], Any]] = None,
        on_lagged: Optional[Callable[[StreamLaggedFrame], Any]] = None,
        on_resync: Optional[Callable[[Dict[str, Any]], Any]] = None,
    ) -> AsyncIterator[StreamPacket]:
        """Yield deduplicated StreamPackets from WS /ws/company/stream with full resume state machine.

        State machine behavior (matching /docs/protocol Section 4.1):
        1. Initializes `(epoch, last_seq)` from `store.last_cursor()` if `store` is provided
           (unless `after_seq` was explicitly overridden).
        2. Mints a fresh single-use ticket via `POST /v1/company/ws-ticket` before every connect.
        3. Connects to `WS /ws/company/stream?ticket=wst-...&after_seq=<last_seq>`.
        4. Decouples WS frame reading (dedicated reader task -> `asyncio.Queue`) from HTTP
           backfill / DSN state resync so slow HTTP calls never stall WS heartbeats/reads.
        5. On `hello`:
           - If `hello.stream_epoch != epoch` or `(last_seq > 0 and hello.latest_seq < last_seq)`:
             records epoch reset, resets `last_seq = 0`, optionally pulls cold-recovery
             `GET /v1/company/state`, and HTTP-backfills from `after_seq = 0`.
           - Else if `hello.buffer_evicted_before_seq is not None`:
             notifies `on_gap` and, when `resync_on_gap` is True and an unrecoverable eviction
             gap occurred, schedules a DSN-token-bucket-gated background state resync.
        6. On `stream_lagged`:
           - Backfills missed packets via `GET /v1/company/stream?after_seq=<last_seq>&limit=1000`
             while the WS reader task continues draining live WS frames concurrently.
        7. On disconnect / error:
           - Reconnects with capped exponential backoff `(0.5s, 1.0s, 2.0s, 5.0s)` until
             `stop_event` is set or `max_reconnects` is reached.
        """
        if store is not None and after_seq is None:
            epoch, cur_seq = store.last_cursor()
            send_after_seq: Optional[int] = cur_seq
        else:
            epoch = int(stream_epoch)
            cur_seq = int(after_seq) if after_seq is not None else 0
            send_after_seq = after_seq

        bucket = dsn_bucket or self.dsn_bucket
        seen_keys: Set[Tuple[int, int]] = set()
        backoff_idx = 0
        reconnect_count = 0

        def _is_stopped() -> bool:
            return stop_event is not None and stop_event.is_set()

        while not _is_stopped():
            try:
                ticket = await self.mint_ws_ticket()
                ws_url = self.build_ws_stream_url(ticket.ticket, after_seq=send_after_seq)
                connect_kwargs: Dict[str, Any] = {}
                if self.ws_ping_interval is not None:
                    connect_kwargs["ping_interval"] = self.ws_ping_interval
                if self.ws_ping_timeout is not None:
                    connect_kwargs["ping_timeout"] = self.ws_ping_timeout

                ws_headers: Dict[str, str] = {}
                if self.source:
                    ws_headers["X-Spacerace-Source"] = self.source
                if self._gate_cookie:
                    ws_headers["Cookie"] = f"sr_gate={self._gate_cookie}"
                if ws_headers:
                    connect_kwargs["additional_headers"] = ws_headers
                if ws_url.startswith("wss://") and self._ws_connect_fn is default_ws_connect:
                    # Same CA bundle as the HTTPS client (certifi); python.org builds ship no system CAs.
                    connect_kwargs["ssl"] = _default_ws_ssl_context()

                ws_cm = self._ws_connect_fn(ws_url, **connect_kwargs)
                if not hasattr(ws_cm, "__aenter__") and inspect.isawaitable(ws_cm):
                    ws_cm = await ws_cm
                async with ws_cm as ws:
                    backoff_idx = 0
                    ws_queue: asyncio.Queue[Tuple[str, Any]] = asyncio.Queue()
                    bg_tasks: Set[asyncio.Task[Any]] = set()

                    async def _ws_reader() -> None:
                        try:
                            async for raw in ws:
                                if _is_stopped():
                                    break
                                await ws_queue.put(("raw", raw))
                            await ws_queue.put(("eof", None))
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            await ws_queue.put(("error", exc))

                    reader_task = asyncio.create_task(_ws_reader())
                    try:
                        while not _is_stopped():
                            kind_tag, payload = await ws_queue.get()
                            if kind_tag == "eof":
                                break
                            if kind_tag == "error":
                                raise payload

                            frame = parse_stream_frame(payload, stream_epoch=epoch)

                            if isinstance(frame, HelloFrame):
                                await _maybe_await(on_hello, frame)
                                epoch_changed = frame.stream_epoch != epoch
                                seq_rewound = cur_seq > 0 and frame.latest_seq < cur_seq
                                if epoch_changed or seq_rewound:
                                    old_epoch, old_seq = epoch, cur_seq
                                    epoch = frame.stream_epoch
                                    cur_seq = 0
                                    send_after_seq = 0
                                    seen_keys.clear()
                                    bucket.reset()
                                    if store is not None and hasattr(store, "reset_cursor"):
                                        store.reset_cursor(
                                            epoch,
                                            reason="epoch_change" if epoch_changed else "seq_rewind",
                                        )
                                    await _maybe_await(on_epoch_reset, frame, old_epoch, old_seq)
                                    if resync_on_reset:
                                        await self._safe_dsn_resync(
                                            bucket=bucket,
                                            current_tick=frame.current_tick,
                                            store=store,
                                            on_resync=on_resync,
                                            prefer_compact_fallback=False,
                                            allow_sleep_retry=True,
                                        )
                                    epoch, cur_seq, replayed = await self.backfill_stream(
                                        0,
                                        limit=1000,
                                        stream_epoch=epoch,
                                    )
                                    send_after_seq = cur_seq
                                    for rpkt in replayed:
                                        if rpkt.key in seen_keys:
                                            continue
                                        seen_keys.add(rpkt.key)
                                        if store is not None:
                                            store.record_packet(rpkt)
                                        yield rpkt
                                elif frame.buffer_evicted_before_seq is not None:
                                    logger.warning(
                                        "SpaceRace stream buffer evicted before seq=%s (stored_seq=%d, epoch=%d)",
                                        frame.buffer_evicted_before_seq,
                                        cur_seq,
                                        epoch,
                                    )
                                    await _maybe_await(on_gap, frame, cur_seq)
                                    has_eviction_gap = cur_seq < frame.buffer_evicted_before_seq and (
                                        frame.min_available_seq <= 0
                                        or (cur_seq + 1) < frame.min_available_seq
                                    )
                                    if resync_on_gap and has_eviction_gap:
                                        resync_task = asyncio.create_task(
                                            self._safe_dsn_resync(
                                                bucket=bucket,
                                                current_tick=frame.current_tick,
                                                store=store,
                                                on_resync=on_resync,
                                                prefer_compact_fallback=True,
                                                allow_sleep_retry=False,
                                            )
                                        )
                                        bg_tasks.add(resync_task)
                                        resync_task.add_done_callback(bg_tasks.discard)
                                continue

                            if isinstance(frame, StreamLaggedFrame):
                                logger.warning(
                                    "SpaceRace WS stream_lagged (skipped=%d, latest_seq=%d); backfilling via HTTP",
                                    frame.skipped,
                                    frame.latest_seq,
                                )
                                await _maybe_await(on_lagged, frame)
                                epoch, cur_seq, backfilled = await self.backfill_stream(
                                    cur_seq,
                                    limit=1000,
                                    stream_epoch=epoch,
                                )
                                send_after_seq = cur_seq
                                for bpkt in backfilled:
                                    if bpkt.key in seen_keys:
                                        continue
                                    seen_keys.add(bpkt.key)
                                    if store is not None:
                                        store.record_packet(bpkt)
                                    yield bpkt
                                continue

                            # Regular CompanyStreamPacket
                            pkt = (
                                frame
                                if frame.stream_epoch == epoch
                                else StreamPacket(
                                    seq=frame.seq,
                                    tick=frame.tick,
                                    kind=frame.kind,
                                    data=frame.data,
                                    stream_epoch=epoch,
                                )
                            )
                            if pkt.key in seen_keys:
                                continue
                            seen_keys.add(pkt.key)
                            if pkt.seq > cur_seq:
                                cur_seq = pkt.seq
                            send_after_seq = cur_seq
                            if store is not None:
                                store.record_packet(pkt)
                            yield pkt

                        if bg_tasks:
                            await asyncio.gather(*list(bg_tasks), return_exceptions=True)
                    finally:
                        if not reader_task.done():
                            reader_task.cancel()
                        try:
                            await reader_task
                        except (asyncio.CancelledError, Exception):
                            pass
                        for task in list(bg_tasks):
                            if not task.done():
                                task.cancel()
                        if bg_tasks:
                            await asyncio.gather(*list(bg_tasks), return_exceptions=True)

                # Clean EOF from server -> reconnect from last cursor unless stopped / capped
                if _is_stopped():
                    return
            except asyncio.CancelledError:
                raise
            except SiteGateError:
                raise
            except Exception as exc:
                if _is_stopped():
                    return
                logger.warning(
                    "SpaceRace WS stream disconnected (%s); will reconnect from seq=%d",
                    self._redact(str(exc)),
                    cur_seq,
                )

            reconnect_count += 1
            if max_reconnects is not None and reconnect_count > max_reconnects:
                return
            delay = self.ws_backoff_delays[min(backoff_idx, len(self.ws_backoff_delays) - 1)]
            backoff_idx += 1
            await self._sleep(delay)


__all__ = [
    "CONTROL_FRAME_KINDS",
    "DEFAULT_HTTP_RETRY_DELAYS",
    "DEFAULT_WS_BACKOFF_DELAYS",
    "DsnTokenBucket",
    "HelloFrame",
    "RETENTION_WINDOW_TICKS",
    "RETRYABLE_HTTP_STATUSES",
    "STREAM_PACKET_KINDS",
    "STREAM_PACKET_KIND_SET",
    "SiteGateError",
    "SpaceRaceAPIError",
    "SpaceRaceClient",
    "SpaceRaceError",
    "StreamLaggedFrame",
    "StreamPacket",
    "StreamPage",
    "VALID_SPACERACE_SOURCES",
    "WsTicket",
    "parse_stream_frame",
    "redact_secrets",
]
