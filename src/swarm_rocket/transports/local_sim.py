"""Local simulator transport with deterministic fault injection."""

from __future__ import annotations

from typing import Any, Dict, Optional, Union

from ..contracts import AckStatus, ActionCommand, RawObservation, SubmitReceipt
from . import RateLimitError


class LocalSimTransport:
    """In-process transport wrapping a simulator world with fault-injection toggles."""

    def __init__(self, world: Any, supports_action_lookup: bool = False):
        self._world = world
        self.supports_action_lookup = supports_action_lookup
        self.drop_next_ack: bool = False
        self.disconnect_next: bool = False
        self.duplicate_next: bool = False
        self.rate_limit_next: bool = False
        self.rate_limit_count: int = 0
        self.timeout_next: bool = False
        self.timeout_after_apply_next: bool = False

    def observe(self, unit_id: str) -> Union[Dict[str, Any], RawObservation]:
        return self._world.observe(unit_id)

    def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        if self.rate_limit_next or self.rate_limit_count > 0:
            self.rate_limit_next = False
            if self.rate_limit_count > 0:
                self.rate_limit_count -= 1
            raise RateLimitError("http_429_rate_limit")
        if self.disconnect_next:
            self.disconnect_next = False
            raise ConnectionResetError("transport_disconnect")
        if self.timeout_next:
            self.timeout_next = False
            raise TimeoutError("transport_timeout")

        rec: SubmitReceipt = self._world.apply(cmd)
        if self.duplicate_next:
            self.duplicate_next = False
            _ = self._world.apply(cmd)
        if self.timeout_after_apply_next:
            self.timeout_after_apply_next = False
            raise TimeoutError("ack_timeout_after_server_apply")
        if self.drop_next_ack:
            self.drop_next_ack = False
            return SubmitReceipt(
                match_id=cmd.match_id,
                action_id=cmd.action_id,
                state=AckStatus.UNCERTAIN_TRANSPORT.value,
                reason_code="ack_lost",
                server_revision=None,
                server_world_tick=None,
                ack_ts_ms=cmd.created_at_world_ms,
                applied_delta=None,
                retryable=False,
            )
        return rec

    def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup:
            return None
        applied = getattr(self._world, "applied", {})
        rec = applied.get(action_id)
        if rec is None:
            return None
        return rec.to_dict() if hasattr(rec, "to_dict") else dict(rec)
