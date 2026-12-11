"""Branch 3: Passive on_tick runner bridge decoupled from simulator internals (Fix B1)."""

from __future__ import annotations

from typing import Any, Callable, Dict, Optional

from ..contracts import ActionProposal, ObservationEnvelope, SubmitReceipt


class LocalRunnerBridge:
    """Inversion-of-control runner bridge; never accesses transport.world.* (Fix B1)."""

    def __init__(
        self,
        adapter: Any,
        policy_fn: Callable[[ObservationEnvelope], Optional[ActionProposal]],
        clock_fn: Optional[Callable[[], int]] = None,
    ):
        self.adapter = adapter
        self.policy_fn = policy_fn
        self.clock_fn = clock_fn

    def _now_ms(self, obs: ObservationEnvelope) -> int:
        if self.clock_fn is not None:
            return int(self.clock_fn())
        return int(obs.world_ts_ms)

    def on_tick(self, raw_obs: Dict[str, Any], unit_id: str = "commander-1") -> Optional[Dict[str, Any]]:
        """Normalize raw observation dict, run policy, validate, and return action dict (or None)."""
        current_ms = int(self.clock_fn()) if self.clock_fn is not None else None
        obs = self.adapter.normalize_observation(raw_obs, unit_id=unit_id, current_world_ms=current_ms)
        prop = self.policy_fn(obs)
        if prop is None:
            return None
        cmd, rej = self.adapter.validate(obs, prop, current_world_ms=self._now_ms(obs))
        if rej is not None or cmd is None:
            return {"rejected": rej.to_dict() if rej else {"reason_code": "invalid"}}
        return cmd.to_dict()

    def step_once(self, unit_id: str = "commander-1") -> Optional[SubmitReceipt]:
        """Pull observation via adapter, decide, validate, submit, and reconcile."""
        current_ms = int(self.clock_fn()) if self.clock_fn is not None else None
        obs = self.adapter.observe(unit_id, current_world_ms=current_ms)
        prop = self.policy_fn(obs)
        if prop is None:
            return None
        validate_ms = int(self.clock_fn()) if self.clock_fn is not None else int(obs.world_ts_ms)
        cmd, rej = self.adapter.validate(obs, prop, current_world_ms=validate_ms)
        if rej is not None or cmd is None:
            return rej
        rec = self.adapter.submit(cmd)
        after_ms = int(self.clock_fn()) if self.clock_fn is not None else None
        self.adapter.reconcile(self.adapter.observe(unit_id, current_world_ms=after_ms))
        return rec
