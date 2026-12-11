"""Sequential swarm coordinator (swarm-3 / swarm-4) with VerifiedArchive and bounded session resets."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Coroutine, Dict, List, Optional, Set, Tuple

from .contracts import (
    AckStatus,
    ActionCommand,
    ActionProposal,
    REPAIR_ACTIONS,
)
from .coordinator import SingleWriterCoordinator, _extract_snapshot
from .ledger import DurableLedger
from .verified_archive import (
    SessionContextManager,
    VerifiedArchive,
    VerifiedArchiveProtocol,
    make_strategy_hash,
)

SWARM_3_ROLES: Tuple[str, ...] = ("operations", "logistics", "maintenance")
SWARM_4_ROLES: Tuple[str, ...] = ("operations", "logistics", "maintenance", "flight")
_SEQUENTIAL_PASS_PRIORITY: Tuple[str, ...] = ("logistics", "maintenance", "operations", "flight")


@dataclass
class SequentialCycleContext:
    """Shared intra-cycle visibility across sequential specialist passes (prevents overshoot)."""

    match_id: str
    state_rev: int
    world_tick: int
    energy_remaining_kj: float
    ore_remaining: float
    vetoed_assets: Set[str] = field(default_factory=set)
    claimed_assets: Set[str] = field(default_factory=set)
    proposals_so_far: List[ActionProposal] = field(default_factory=list)
    active_role: str = ""
    session_context: Dict[str, Any] = field(default_factory=dict)

    def can_propose(self, asset_id: str, energy_kj: float = 0.0, ore: float = 0.0, is_repair: bool = False) -> bool:
        if asset_id in self.vetoed_assets and not is_repair:
            return False
        if asset_id in self.claimed_assets:
            return False
        if energy_kj > self.energy_remaining_kj + 1e-9:
            return False
        if ore > self.ore_remaining + 1e-9:
            return False
        return True


class SequentialSwarmCoordinator(SingleWriterCoordinator):
    """Sequential multi-role coordinator (swarm-3 / swarm-4) over SingleWriterCoordinator + DurableLedger."""

    def __init__(
        self,
        env: Any,
        ledger: DurableLedger,
        mode: str = "swarm-3",
        max_concurrency: int = 3,
        max_actions_per_cycle: int = 1,
        required_quorum_roles: Tuple[str, ...] = ("logistics", "maintenance"),
        quorum_window_ms: float = 25.0,
        auto_confirm_accepted: bool = True,
        unit_id: str = "coordinator",
        archive: Optional[VerifiedArchiveProtocol] = None,
        session_manager: Optional[SessionContextManager] = None,
        max_continuation_cycles: int = 3,
    ):
        if mode not in ("swarm-3", "swarm-4"):
            raise ValueError(f"SequentialSwarmCoordinator requires mode in ('swarm-3', 'swarm-4'), got {mode!r}")
        if max_concurrency < 1 or max_concurrency > 4:
            raise ValueError(f"SequentialSwarmCoordinator enforces 1 <= max_concurrency <= 4, got {max_concurrency}")

        super().__init__(
            env=env,
            ledger=ledger,
            mode=mode,
            max_concurrency=max_concurrency,
            max_actions_per_cycle=max_actions_per_cycle,
            required_quorum_roles=required_quorum_roles,
            quorum_window_ms=quorum_window_ms,
            auto_confirm_accepted=auto_confirm_accepted,
            unit_id=unit_id,
        )
        self.roles: Tuple[str, ...] = SWARM_3_ROLES if mode == "swarm-3" else SWARM_4_ROLES
        self.archive: VerifiedArchiveProtocol = archive if archive is not None else VerifiedArchive(ledger=ledger)
        self.session_manager: SessionContextManager = (
            session_manager
            if session_manager is not None
            else SessionContextManager(max_continuation_cycles=max_continuation_cycles, archive=self.archive)
        )

    def _pass_order(self, specialist_fns: Dict[str, Any]) -> List[str]:
        ordered: List[str] = [r for r in _SEQUENTIAL_PASS_PRIORITY if r in specialist_fns]
        extras = sorted(r for r in specialist_fns.keys() if r not in _SEQUENTIAL_PASS_PRIORITY)
        ordered.extend(extras)
        return ordered

    async def execute_cycle(
        self,
        match_id: str,
        specialist_fns: Dict[
            str,
            Callable[..., Coroutine[Any, Any, List[ActionProposal]] | List[ActionProposal]],
        ],
    ) -> Dict[str, Any]:
        """Execute sequential specialist observation/proposal passes, arbitrate, WAL-persist, and commit."""
        await self.reconcile_unresolved(match_id)
        live_raw = await self.env.snapshot()
        live = _extract_snapshot(live_raw)

        vetoed_init: Set[str] = {q["asset_id"] for q in self.ledger.quarantined_assets(match_id)}
        cycle_ctx = SequentialCycleContext(
            match_id=match_id,
            state_rev=live["state_rev"],
            world_tick=live["world_tick"],
            energy_remaining_kj=float(live["energy_kj"]),
            ore_remaining=float(live["ore"]),
            vetoed_assets=vetoed_init,
        )

        pass_order = self._pass_order(specialist_fns)
        role_sessions: Dict[str, Dict[str, Any]] = {}
        proposals: List[ActionProposal] = []

        for role in pass_order:
            fn = specialist_fns[role]
            sess_info = self.session_manager.begin_cycle(role, match_id=match_id)
            role_sessions[role] = sess_info
            cycle_ctx.active_role = role
            cycle_ctx.session_context = sess_info

            batch: List[ActionProposal] = []
            try:
                sig = inspect.signature(fn)
                takes_ctx = len(sig.parameters) >= 1
                async with self.sem:
                    res = fn(cycle_ctx) if takes_ctx else fn()
                    if inspect.isawaitable(res):
                        batch = list(
                            await asyncio.wait_for(
                                res, timeout=max(0.05, self.quorum_window_ms / 1000.0)
                            )
                        )
                    else:
                        batch = list(res)
            except Exception:
                batch = []

            for p in batch:
                proposals.append(p)
                cycle_ctx.proposals_so_far.append(p)
                if p.energy_cap_hint_kj is not None:
                    cycle_ctx.energy_remaining_kj = min(
                        cycle_ctx.energy_remaining_kj, float(p.energy_cap_hint_kj)
                    )
                cycle_ctx.vetoed_assets.update(p.veto_assets)
                if not p.action_type.startswith("ATTEST_"):
                    is_repair = p.action_type in REPAIR_ACTIONS
                    e_req = float(p.resource_req.get("energy_kj", 0.0))
                    o_req = float(p.resource_req.get("ore", p.resource_req.get("raw_ore", 0.0)))
                    if cycle_ctx.can_propose(p.asset_id, e_req, o_req, is_repair=is_repair):
                        cycle_ctx.claimed_assets.add(p.asset_id)
                        cycle_ctx.energy_remaining_kj = max(
                            0.0, round(cycle_ctx.energy_remaining_kj - e_req, 3)
                        )
                        cycle_ctx.ore_remaining = max(0.0, cycle_ctx.ore_remaining - o_req)

        approved, rejected, auth_rev = self.arbitrate(proposals, live_raw)
        supports_idem = getattr(self.env, "supports_idempotency", True)

        ready: List[ActionCommand] = []
        receipts: List[Dict[str, Any]] = []
        if not supports_idem:
            # Fix B7: In Nivel 0/1, refresh pre_snap, update expected_rev, and write_intent right before each sequential dispatch
            # so sibling commands never share a stale pre_snap, hit REJECTED_STALE in Level 1, or sit in INTENT_WRITTEN during mid-batch reconciliation.
            async with self._nivel0_lock:
                for cmd in approved:
                    cur_pre_snap = _extract_snapshot(await self.env.snapshot())
                    cmd_seq = replace(cmd, expected_rev=cur_pre_snap["state_rev"])
                    ok, reason = self.ledger.write_intent(cmd_seq, cur_pre_snap)
                    if not ok:
                        rejected.append((cmd_seq.action_id, reason))
                        continue
                    ready.append(cmd_seq)
                    receipts.append(await self._commit_one(match_id, cmd_seq))
        else:
            pre_raw = await self.env.snapshot() if auth_rev > live["state_rev"] else live_raw
            pre_snap = _extract_snapshot(pre_raw)
            for cmd in approved:
                ok, reason = self.ledger.write_intent(cmd, pre_snap)
                if not ok:
                    rejected.append((cmd.action_id, reason))
                else:
                    ready.append(cmd)

            if self.max_actions_per_cycle > 1 and len(ready) > 1:
                receipts = list(await asyncio.gather(*(self._commit_one(match_id, c) for c in ready)))
            else:
                receipts = [await self._commit_one(match_id, c) for c in ready]

        # Record simulator-verified outcomes in VerifiedArchive (both ACCEPTED/COMMITTED and RECONCILED_APPLIED)
        archive_entries: List[str] = []
        if ready and receipts:
            post_snap = _extract_snapshot(await self.env.snapshot())
            cmd_by_id = {c.action_id: c for c in ready}
            raw_milestones = post_snap["raw"].get("milestones", ())
            milestone_idx = len(raw_milestones) if isinstance(raw_milestones, (list, tuple)) else 0
            for rcpt in receipts:
                st = str(rcpt.get("state", rcpt.get("status", "")))
                aid = str(rcpt.get("action_id", ""))
                is_applied = st in (
                    AckStatus.ACCEPTED.value,
                    AckStatus.COMMITTED.value,
                    AckStatus.RECONCILED_APPLIED.value,
                )
                if not is_applied and st == AckStatus.UNCERTAIN_TRANSPORT.value:
                    rec_outcomes = rcpt.get("reconciled") or []
                    is_applied = any(
                        str(r_aid) == aid
                        and str(r_st) in (AckStatus.RECONCILED_APPLIED.value, AckStatus.COMMITTED.value)
                        for r_aid, r_st in rec_outcomes
                    )
                if is_applied:
                    cmd_obj = cmd_by_id.get(aid)
                    if cmd_obj is not None:
                        steps = (cmd_obj.action_type,)
                        entry = self.archive.record_verified(
                            match_id=match_id,
                            milestone=milestone_idx,
                            cycles=int(post_snap["world_tick"]),
                            energy_margin_kj=float(post_snap["energy_kj"]),
                            strategy_hash=make_strategy_hash(steps),
                            verified_steps=steps,
                            extra={
                                "action_id": aid,
                                "asset_id": cmd_obj.asset_id,
                                "origin": cmd_obj.origin,
                                "mode": self.mode,
                                "reconciled": st == AckStatus.UNCERTAIN_TRANSPORT.value,
                            },
                            verified=True,
                        )
                        archive_entries.append(entry.entry_id)

        return {
            "approved": [c.action_id for c in ready],
            "rejected": rejected,
            "receipts": receipts,
            "mode": self.mode,
            "roles": list(self.roles),
            "sequential_order": pass_order,
            "session_resets": {r: s["reset"] for r, s in role_sessions.items()},
            "cycle_energy_remaining_kj": cycle_ctx.energy_remaining_kj,
            "archive_entries": archive_entries,
        }
