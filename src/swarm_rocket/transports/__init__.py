"""Transport interfaces and shared transport exceptions for Swarm-rocket."""

from __future__ import annotations

from typing import Any, Dict, Optional, Protocol, Union

from ..contracts import ActionCommand, RawObservation, SubmitReceipt


class RateLimitError(Exception):
    """Explicit pre-commit HTTP 429 / rate-limit error (safe to retry with backoff)."""

    def __init__(self, message: str = "http_429_rate_limit", retry_after_ms: Optional[int] = None):
        super().__init__(message)
        self.retry_after_ms = retry_after_ms


class Transport(Protocol):
    """Abstract transport boundary returning raw observations and submit receipts."""

    supports_action_lookup: bool

    def observe(self, unit_id: str) -> Union[Dict[str, Any], RawObservation]: ...

    def submit(self, cmd: ActionCommand) -> SubmitReceipt: ...

    def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]: ...


__all__ = ["RateLimitError", "Transport"]
