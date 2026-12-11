"""Branch 2: Message session / WebSocket transport with inbox correlation and reconnect backoff."""

from __future__ import annotations

import copy
from collections import deque
from typing import Any, Deque, Dict, Optional

from ..contracts import ActionCommand, SubmitReceipt


class MessageSessionTransport:
    """Message-session transport maintaining inbox correlation and deterministic reconnect schedule."""

    def __init__(
        self,
        world: Any,
        supports_action_lookup: bool = False,
        base_backoff_s: float = 0.05,
        max_backoff_s: float = 2.0,
    ):
        self._world = world
        self.supports_action_lookup = supports_action_lookup
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.inbox: Deque[Dict[str, Any]] = deque(maxlen=5000)
        self.ack_by_action_id: Dict[str, Dict[str, Any]] = {}
        self.connected: bool = True
        self.reconnect_attempts: int = 0

    def reconnect_delay_s(self, attempt: int) -> float:
        exp = min(self.max_backoff_s, self.base_backoff_s * (2 ** max(0, attempt - 1)))
        return round(exp, 6)

    def reconnect(self) -> float:
        self.reconnect_attempts += 1
        delay = self.reconnect_delay_s(self.reconnect_attempts)
        self.connected = True
        return delay

    def observe(self, unit_id: str) -> Dict[str, Any]:
        if not self.connected:
            raise ConnectionResetError("session_disconnected")
        obs = self._world.observe(unit_id)
        self.inbox.append({"type": "state_snapshot", "payload": copy.deepcopy(obs)})
        return obs

    def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        if not self.connected:
            raise ConnectionResetError("session_disconnected")
        rec: SubmitReceipt = self._world.apply(cmd)
        payload = rec.to_dict()
        self.ack_by_action_id[cmd.action_id] = payload
        self.inbox.append({"type": "command_ack", "action_id": cmd.action_id, "payload": payload})
        return rec

    def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup:
            return None
        return self.ack_by_action_id.get(action_id)
