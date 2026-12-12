"""Branch 3: Passive on_tick runner bridge decoupled from simulator internals (Fix B1, M6 ledger/reconcile)."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from ..contracts import (
    AckStatus,
    ActionCommand,
    ActionProposal,
    ObservationEnvelope,
    ReconcileOutcome,
    SubmitReceipt,
)
from ..ledger import DurableLedger


class LocalRunnerBridge:
    """Inversion-of-control runner bridge; never accesses transport.world.* (Fix B1)."""

    def __init__(
        self,
        adapter: Any,
        policy_fn: Callable[[ObservationEnvelope], Optional[ActionProposal]],
        clock_fn: Optional[Callable[[], int]] = None,
        ledger: Optional[DurableLedger] = None,
        confirm_mode: str = "next_obs",
    ):
        if confirm_mode not in ("next_obs", "receipt"):
            raise ValueError(f"confirm_mode must be 'next_obs' or 'receipt', got {confirm_mode!r}")
        self.adapter = adapter
        self.policy_fn = policy_fn
        self.clock_fn = clock_fn
        self.ledger = ledger
        self.confirm_mode = confirm_mode
        self._pending_cmds: Dict[str, ActionCommand] = {}
        self.last_reconcile_outcomes: List[ReconcileOutcome] = []

    def _now_ms(self, obs: ObservationEnvelope) -> int:
        if self.clock_fn is not None:
            return int(self.clock_fn())
        return int(obs.world_ts_ms)

    def _reconcile_against_obs(self, obs: ObservationEnvelope) -> List[ReconcileOutcome]:
        outcomes: List[ReconcileOutcome] = list(self.adapter.reconcile(obs))
        if self.ledger is not None:
            adapter_ledger = getattr(self.adapter, "ledger", None)
            if adapter_ledger is not self.ledger:
                for outc in outcomes:
                    if outc.state == AckStatus.RECONCILED_APPLIED.value:
                        self.ledger.update_status(
                            outc.action_id,
                            AckStatus.COMMITTED.value,
                            outc.applied_in_rev or obs.state_rev,
                            outc.to_dict(),
                        )
                        self._pending_cmds.pop(outc.action_id, None)
                    elif outc.state == AckStatus.RECONCILED_NOT_APPLIED.value:
                        self.ledger.update_status(
                            outc.action_id,
                            AckStatus.RECONCILED_NOT_APPLIED.value,
                            obs.state_rev,
                            outc.to_dict(),
                        )
                        self._pending_cmds.pop(outc.action_id, None)

            # Reconcile any intents created by on_tick() that did not pass through adapter.submit()
            for row in self.ledger.unresolved(obs.match_id):
                aid = row["action_id"]
                if aid in self.adapter.in_flight:
                    continue
                pending_cmd = self._pending_cmds.get(aid)
                if aid in obs.last_applied_action_ids:
                    outc = ReconcileOutcome(
                        action_id=aid,
                        state=AckStatus.RECONCILED_APPLIED.value,
                        reason_code="obs_last_applied_action_ids",
                        server_revision=obs.state_rev,
                        ack_ts_ms=obs.world_ts_ms,
                        applied_in_rev=obs.state_rev,
                        state_diff_evidence={"via": "obs_last_applied_action_ids"},
                    )
                    self.ledger.update_status(aid, AckStatus.COMMITTED.value, obs.state_rev, outc.to_dict())
                    self._pending_cmds.pop(aid, None)
                    outcomes.append(outc)
                    continue
                if pending_cmd is not None:
                    matched, evidence = self.adapter._matches_generic_nivel0_diff(pending_cmd, obs)
                    if matched:
                        outc = ReconcileOutcome(
                            action_id=aid,
                            state=AckStatus.RECONCILED_APPLIED.value,
                            reason_code=str(evidence.get("via", "state_fingerprint_delta")),
                            server_revision=obs.state_rev,
                            ack_ts_ms=obs.world_ts_ms,
                            applied_in_rev=obs.state_rev,
                            state_diff_evidence=evidence,
                        )
                        self.ledger.update_status(aid, AckStatus.COMMITTED.value, obs.state_rev, outc.to_dict())
                        self._pending_cmds.pop(aid, None)
                        outcomes.append(outc)
                        continue
                if obs.world_tick > int(row["expires_at_tick"]):
                    outc = ReconcileOutcome(
                        action_id=aid,
                        state=AckStatus.RECONCILED_NOT_APPLIED.value,
                        reason_code="expired_without_observed_effect",
                        server_revision=obs.state_rev,
                        ack_ts_ms=obs.world_ts_ms,
                    )
                    self.ledger.update_status(
                        aid, AckStatus.RECONCILED_NOT_APPLIED.value, obs.state_rev, outc.to_dict()
                    )
                    self._pending_cmds.pop(aid, None)
                    outcomes.append(outc)
        self.last_reconcile_outcomes = outcomes
        return outcomes

    def on_tick(self, raw_obs: Dict[str, Any], unit_id: str = "commander-1") -> Optional[Dict[str, Any]]:
        """Normalize raw observation dict, reconcile prior intents, run policy, validate, and return action dict."""
        current_ms = int(self.clock_fn()) if self.clock_fn is not None else None
        obs = self.adapter.normalize_observation(raw_obs, unit_id=unit_id, current_world_ms=current_ms)
        self._reconcile_against_obs(obs)

        prop = self.policy_fn(obs)
        if prop is None:
            return None
        cmd, rej = self.adapter.validate(obs, prop, current_world_ms=self._now_ms(obs))
        if rej is not None or cmd is None:
            return {"rejected": rej.to_dict() if rej else {"reason_code": "invalid"}}
        if self.ledger is not None:
            if self.ledger.get_intent(cmd.action_id) is None:
                ok, reason = self.ledger.write_intent(cmd, obs.to_dict())
                if not ok:
                    return {"rejected": {"action_id": cmd.action_id, "reason_code": reason}}
                self._pending_cmds[cmd.action_id] = cmd
        return cmd.to_dict()

    def step_once(self, unit_id: str = "commander-1") -> Optional[SubmitReceipt]:
        """Pull observation via adapter, reconcile prior intents, decide, validate, submit, and reconcile."""
        current_ms = int(self.clock_fn()) if self.clock_fn is not None else None
        obs = self.adapter.observe(unit_id, current_world_ms=current_ms)
        self._reconcile_against_obs(obs)

        prop = self.policy_fn(obs)
        if prop is None:
            return None
        validate_ms = int(self.clock_fn()) if self.clock_fn is not None else int(obs.world_ts_ms)
        cmd, rej = self.adapter.validate(obs, prop, current_world_ms=validate_ms)
        if rej is not None or cmd is None:
            return rej

        if self.ledger is not None and self.ledger.get_intent(cmd.action_id) is None:
            ok, reason = self.ledger.write_intent(cmd, obs.to_dict())
            if not ok:
                return SubmitReceipt(
                    match_id=obs.match_id,
                    action_id=cmd.action_id,
                    state=AckStatus.LOCAL_REJECT_INVALID.value,
                    reason_code=reason,
                    server_revision=obs.state_rev,
                    server_world_tick=obs.world_tick,
                    ack_ts_ms=validate_ms,
                )

        rec = self.adapter.submit(cmd)
        if self.ledger is not None and getattr(self.adapter, "ledger", None) is not self.ledger:
            if rec.state == AckStatus.ACCEPTED.value:
                self.ledger.update_status(cmd.action_id, "IN_FLIGHT_ACKED", rec.server_revision, rec.to_dict())
                if self.confirm_mode == "receipt":
                    self.ledger.update_status(
                        cmd.action_id, AckStatus.COMMITTED.value, rec.server_revision, rec.to_dict()
                    )
            elif rec.state in (
                AckStatus.REJECTED_STALE.value,
                AckStatus.REJECTED_CONFLICT.value,
                AckStatus.REJECTED_INVALID.value,
                AckStatus.EXPIRED.value,
            ):
                self.ledger.update_status(
                    cmd.action_id, AckStatus.RECONCILED_NOT_APPLIED.value, rec.server_revision, rec.to_dict()
                )
            else:
                self.ledger.update_status(cmd.action_id, "IN_FLIGHT", rec.server_revision, rec.to_dict())

        after_ms = int(self.clock_fn()) if self.clock_fn is not None else None
        next_obs = self.adapter.observe(unit_id, current_world_ms=after_ms)
        self._reconcile_against_obs(next_obs)
        return rec
