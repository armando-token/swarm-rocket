"""Blind CRN evaluation runner for Swarm-rocket (4-stream CRN, 3 clocks, 3 regimes, PACE & A/A)."""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import math
import os
import random
import resource
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import (
    AckStatus,
    ActionProposal,
    AssetAvailability,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    REPAIR_ACTIONS,
    ReconcileOutcome,
)
from swarm_rocket.coordinator import AdapterEnvWrapper, create_coordinator
from swarm_rocket.fsm_rules import FSMRulesPolicy, dispatch_act_batch
from swarm_rocket.ledger import DurableLedger
from swarm_rocket.transports.local_sim import LocalSimTransport

from .fixtures import (
    DEFAULT_MANIFEST_PATH,
    HOLDOUT_SCENARIOS,
    PUBLIC_SCENARIOS,
    REPO_ROOT,
    compute_manifest_sha256,
    create_scenario_world,
    load_manifest,
    make_crn_streams,
)

CLOCK_MODES: Tuple[str, ...] = ("sim_clock", "wall_clock_sim", "wall_clock_real")
KNOWLEDGE_REGIMES: Tuple[str, ...] = ("known", "partial", "unknown")

CANONICAL_EPISODE_FIELDS: Tuple[str, ...] = (
    "run_id",
    "git_sha",
    "config_sha256",
    "episode_id",
    "scenario_id",
    "split",
    "seed",
    "variant_id",
    "clock_mode",
    "knowledge_regime",
    "cache_phase",
    "state_rev_end",
    "final_milestone",
    "completed",
    "internal_score",
    "score_official",
    "world_clock_s",
    "ttfh_world_s",
    "ttfh_starter_min",
    "setup_build_time_s",
    "decision_latency_cold_ms",
    "decision_latency_warm_p50_ms",
    "decision_latency_warm_p95_ms",
    "rejected_actions",
    "duplicate_effects",
    "recovery_count",
    "recovery_max_ms",
    "timeout_flag",
    "error_flag",
    "status",
    "failure_codes",
    "resource_reserve_pct",
    "rss_peak_mb",
    "api_calls",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "human_interventions_min",
    "milestone_evidence",
)

_INDUSTRY_SCENARIOS = frozenset(
    {
        "S3_IND_MAINT",
        "S5_HIDDEN_BREAKDOWN",
        "ScenarioC",
        "S10_PARALLEL_PLANT_M6_16",
        "S11_SHIPYARD_PRIVATE_CHANNELS",
    }
)
_THREAD_DAEMON_LOCAL = threading.local()


class VariantUnavailableError(RuntimeError):
    """Raised when a requested policy variant cannot be resolved."""


class GitDirtyError(RuntimeError):
    """Raised when --verify-clean-git is enabled and the working tree has uncommitted changes."""


# ---------------------------------------------------------------------------
# Thread-Local Prewarmed ResidentMILPDaemon (shared per worker/process)
# ---------------------------------------------------------------------------
def get_worker_milp_daemon() -> Any:
    """Return a prewarmed ResidentMILPDaemon shared per worker thread."""
    d = getattr(_THREAD_DAEMON_LOCAL, "daemon", None)
    if d is None:
        from swarm_rocket.planner_industry_milp import ResidentMILPDaemon

        d = ResidentMILPDaemon()
        d.warmup()
        _THREAD_DAEMON_LOCAL.daemon = d
    return d


def _planner_mode_is_fsm_only() -> bool:
    return os.environ.get("PLANNER_MODE", "hybrid").strip().lower() == "fsm_only"


def _propagate_timing_params(policy: Any, tick_ms: int, max_stale_ticks: int) -> None:
    """Propagate tick_ms and max_stale_ticks into policy and any nested sub-policies."""
    visited: set[int] = set()
    stack: List[Any] = [policy]
    while stack:
        obj = stack.pop()
        if obj is None or id(obj) in visited:
            continue
        visited.add(id(obj))
        if hasattr(obj, "tick_ms"):
            obj.tick_ms = int(tick_ms)
        if hasattr(obj, "max_stale_ticks"):
            obj.max_stale_ticks = int(max_stale_ticks)
        for attr in (
            "base_policy",
            "backbone",
            "_fsm_fallback",
            "mission_policy",
            "industry_policy",
            "daemon",
        ):
            child = getattr(obj, attr, None)
            if child is not None:
                stack.append(child)


def _infer_expected_post(prop: ActionProposal, obs: ObservationEnvelope) -> Dict[str, Any]:
    """Ensure expected_post carries verifiable post-state fields for Nivel 0 reconciliation."""
    if prop.expected_post:
        return dict(prop.expected_post)
    act = prop.action_type
    if act == "build_vehicle":
        return {"vehicle_ready": True}
    if act in ("launch", "ignite_stage"):
        return {"phase": "LEO"}
    if act == "burn_escape":
        return {"phase": "DEEP_SPACE"}
    if act == "reenter_and_land":
        return {"phase": "RETURNED"}
    if act == "establish_outpost":
        return {"phase": "INDUSTRIAL"}
    if act == "lock_pad":
        return {"pad_locked_by": prop.origin}
    if act == "repair_asset":
        return {"availability": AssetAvailability.IDLE.value, "fault_code": None}
    return {}


# ---------------------------------------------------------------------------
# Genuine Variant Policies (V1, V2, V3, V4A, V4B, V5, PACE_CONTROL)
# ---------------------------------------------------------------------------
class HybridPlannerPolicy:
    """V2_RHC_ASTAR / V2_SEARCH_HORIZON: RHCAStarPolicy (mission) + RHCMILPPolicy (industry)."""

    def __init__(self, variant_id: str = "V2_RHC_ASTAR") -> None:
        self.variant_id = variant_id
        self.tick_ms: int = 1000
        self.max_stale_ticks: int = 0
        self._scenario_meta: Dict[str, Any] = {}
        self._seed: int = 0
        self._cache_mode: str = "cold"
        self._decisions: int = 0
        self._fsm_only = _planner_mode_is_fsm_only()
        if self._fsm_only:
            self.mission_policy: Any = FSMRulesPolicy()
            self.industry_policy: Any = FSMRulesPolicy()
        else:
            from swarm_rocket.planner_industry_milp import RHCMILPPolicy
            from swarm_rocket.planner_mission_astar import RHCAStarPolicy

            self.mission_policy = RHCAStarPolicy()
            self.industry_policy = RHCMILPPolicy(
                variant_id=variant_id,
                daemon=get_worker_milp_daemon(),
            )
        self.mission_policy.variant_id = variant_id
        self.industry_policy.variant_id = variant_id

    def _active_subpolicy(self, scenario_id: str, obs: Optional[ObservationEnvelope] = None) -> Any:
        if scenario_id in _INDUSTRY_SCENARIOS or (
            obs is not None
            and (
                "fab-1" in obs.assets
                or "main_shop" in obs.assets
                or any(k.startswith(("line_", "bay_")) for k in obs.assets)
            )
        ):
            return self.industry_policy
        return self.mission_policy

    def reset(
        self,
        scenario_meta: Optional[Dict[str, Any]] = None,
        seed: int = 0,
        cache_mode: str = "cold",
    ) -> None:
        self._scenario_meta = dict(scenario_meta or {})
        self._seed = int(seed)
        self._cache_mode = str(cache_mode)
        self._decisions = 0
        self.mission_policy.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)
        self.industry_policy.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)

    def act_batch(
        self,
        obs: ObservationEnvelope,
        max_actions: Optional[int] = None,
    ) -> List[ActionProposal]:
        if max_actions is not None and int(max_actions) <= 0:
            return []
        self._decisions += 1
        sub = self._active_subpolicy(obs.scenario_id, obs)
        return dispatch_act_batch(sub, obs, max_actions=max_actions)

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        batch = self.act_batch(obs, max_actions=1)
        return batch[0] if batch else None

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self.mission_policy.on_receipt(receipt)
        self.industry_policy.on_receipt(receipt)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        sid = str(self._scenario_meta.get("scenario_id", ""))
        sub = self._active_subpolicy(sid)
        tel = sub.telemetry_snapshot() if hasattr(sub, "telemetry_snapshot") else {}
        tel["variant_id"] = self.variant_id
        tel["planner_class"] = type(sub).__name__
        tel["fsm_only"] = self._fsm_only
        return tel


class CoordinatedSwarmPolicy:
    """V3 / V4A / V4B / V5: Executes through SequentialSwarmCoordinator ('swarm-3') + VerifiedArchive."""

    uses_coordinator: bool = True

    def __init__(
        self,
        variant_id: str,
        backbone: Any,
        advisor_enabled: Optional[bool] = None,
        use_advisor_layer: bool = False,
        setup_build_time_s: float = 0.0,
        max_api_calls: int = 5,
    ) -> None:
        self.variant_id = variant_id
        self.backbone = backbone
        self.use_advisor_layer = use_advisor_layer
        self.setup_build_time_s = float(setup_build_time_s)
        self.max_api_calls = int(max_api_calls)
        self.tick_ms: int = 1000
        self.max_stale_ticks: int = 0
        self._decisions: int = 0
        self._api_calls: int = 0
        self._tokens_in: int = 0
        self._tokens_out: int = 0
        self._cost_usd: float = 0.0
        self._coord_cycles: int = 0
        self._archive_entries: int = 0
        self._scenario_meta: Dict[str, Any] = {}
        self._hybrid_advisor: Any = None
        self._async_fable: Any = None

        if use_advisor_layer:
            from swarm_rocket.advisor import (
                AsyncFableWorker,
                DeterministicLocalDouble,
                HybridAdvisorPolicy,
                InMemoryVerifiedArchive,
                is_advisor_enabled,
            )

            eff_adv = is_advisor_enabled() if advisor_enabled is None else bool(advisor_enabled)
            adv_double = DeterministicLocalDouble(
                fault_mode="nominal",
                model_id="jev-1.14.0-mock",
                bias_mode="state_aware",
            )
            self._hybrid_advisor = HybridAdvisorPolicy(
                advisor=adv_double,
                advisor_enabled=eff_adv,
                tick_ms=self.tick_ms,
                max_stale_ticks=self.max_stale_ticks,
            )
            self._async_fable = AsyncFableWorker(
                advisor=adv_double,
                archive=InMemoryVerifiedArchive(),
            )

    def reset(
        self,
        scenario_meta: Optional[Dict[str, Any]] = None,
        seed: int = 0,
        cache_mode: str = "cold",
    ) -> None:
        self._scenario_meta = dict(scenario_meta or {})
        self._decisions = 0
        self._api_calls = 0
        self._tokens_in = 0
        self._tokens_out = 0
        self._cost_usd = 0.0
        self._coord_cycles = 0
        self._archive_entries = 0
        self.backbone.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)
        if self._hybrid_advisor is not None:
            self._hybrid_advisor.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        self._decisions += 1
        base_prop = self.backbone.act(obs)
        if base_prop is None:
            return None

        if self._hybrid_advisor is not None and self._hybrid_advisor.advisor_enabled:
            if self._api_calls < self.max_api_calls:
                # Reorder legal_options so state-aware advisor validates the verified candidate first
                opts = list(obs.legal_options)
                if base_prop.action_type in opts:
                    reordered = [base_prop.action_type] + [o for o in opts if o != base_prop.action_type]
                elif opts:
                    reordered = opts
                else:
                    reordered = [base_prop.action_type]
                adv_obs_env = ObservationEnvelope(**{**obs.__dict__, "legal_options": tuple(reordered)})
                adv_prop = self._hybrid_advisor.act(adv_obs_env)
                tel = self._hybrid_advisor.telemetry_snapshot()
                new_calls = int(tel.get("advisor_calls", 0))
                if new_calls > self._api_calls:
                    delta_calls = new_calls - self._api_calls
                    self._api_calls = new_calls
                    self._tokens_in += 1200 * delta_calls
                    self._tokens_out += 180 * delta_calls
                    self._cost_usd = round(self._cost_usd + 0.0025 * delta_calls, 6)
                if adv_prop is not None and adv_prop.action_type == base_prop.action_type:
                    base_prop = ActionProposal(
                        proposal_id=adv_prop.proposal_id,
                        origin=base_prop.origin,
                        asset_id=base_prop.asset_id,
                        action_type=base_prop.action_type,
                        params=dict(base_prop.params),
                        resource_req=dict(base_prop.resource_req),
                        precondition=dict(base_prop.precondition),
                        expected_rev=obs.state_rev,
                        expires_at_tick=base_prop.expires_at_tick,
                        ttl_ms=base_prop.ttl_ms,
                        priority=base_prop.priority,
                        expected_post=_infer_expected_post(base_prop, obs),
                        advisor_meta=dict(adv_prop.advisor_meta),
                    )
        return base_prop

    def act_batch(
        self,
        obs: ObservationEnvelope,
        max_actions: Optional[int] = None,
    ) -> List[ActionProposal]:
        if max_actions is not None and int(max_actions) <= 0:
            return []
        if max_actions == 1:
            prop = self.act(obs)
            return [prop] if prop is not None else []
        self._decisions += 1
        return dispatch_act_batch(self.backbone, obs, max_actions=max_actions)

    def build_specialist_fns(
        self,
        obs: ObservationEnvelope,
        prop: ActionProposal | Sequence[ActionProposal],
        role_obs_fn: Optional[Callable[[str], ObservationEnvelope]] = None,
    ) -> Dict[str, Callable[[Any], List[ActionProposal]]]:
        """Build sequential specialist functions for SequentialSwarmCoordinator (with S11 private channels)."""
        props: List[ActionProposal] = (
            [prop] if isinstance(prop, ActionProposal) else [p for p in prop if p is not None]
        )
        default_asset = next(iter(obs.assets.keys()), props[0].asset_id if props else "swarm-hq")

        def _logistics(ctx: Any) -> List[ActionProposal]:
            cap_hint: Optional[float] = None
            out: List[ActionProposal] = []
            if role_obs_fn is not None:
                try:
                    log_obs = role_obs_fn("logistics")
                    tel = log_obs.telemetry or {}
                    if tel.get("polar_shadow_imminent") and tel.get("recommended_energy_cap_kj") is not None:
                        cap_hint = float(tel["recommended_energy_cap_kj"])
                    ref_st = log_obs.assets.get("refinery-1")
                    e_avail = float(log_obs.resources.get("energy_kj", 0.0))
                    e_rsv = float(log_obs.reserves.get("energy_kj", 0.0))
                    if (
                        tel.get("upstream_ore_impurity")
                        and ref_st is not None
                        and ref_st.availability == AssetAvailability.IDLE.value
                        and (e_avail - e_rsv) >= ENERGY_KWH_TO_KJ - 1e-6
                    ):
                        out.append(
                            ActionProposal(
                                proposal_id=f"prop-log-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}-PURIFY_ORE",
                                origin="logistics",
                                asset_id="refinery-1",
                                action_type="PURIFY_ORE",
                                resource_req={"energy_kj": ENERGY_KWH_TO_KJ},
                                expected_rev=obs.state_rev,
                                expires_at_tick=obs.world_tick + 2,
                                priority=92,
                            )
                        )
                except Exception:
                    pass
            out.insert(
                0,
                ActionProposal(
                    proposal_id=f"att-log-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}",
                    origin="logistics",
                    asset_id=default_asset,
                    action_type="ATTEST_LOGISTICS",
                    expected_rev=obs.state_rev,
                    expires_at_tick=obs.world_tick + 2,
                    energy_cap_hint_kj=cap_hint,
                ),
            )
            return out

        def _maintenance(ctx: Any) -> List[ActionProposal]:
            vetoed_list: List[str] = [
                aid
                for aid, st in obs.assets.items()
                if st.availability in (AssetAvailability.FAULTED.value, AssetAvailability.DAMAGED.value)
            ]
            imminent_assets: List[str] = []
            if role_obs_fn is not None:
                try:
                    mnt_obs = role_obs_fn("maintenance")
                    tel = mnt_obs.telemetry or {}
                    for aid in tel.get("imminent_fault_assets", ()):
                        if aid not in vetoed_list:
                            vetoed_list.append(str(aid))
                        imminent_assets.append(str(aid))
                except Exception:
                    pass

            out: List[ActionProposal] = [
                ActionProposal(
                    proposal_id=f"att-mnt-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}",
                    origin="maintenance",
                    asset_id=default_asset,
                    action_type="ATTEST_MAINTENANCE",
                    expected_rev=obs.state_rev,
                    expires_at_tick=obs.world_tick + 2,
                    veto_assets=tuple(vetoed_list),
                )
            ]
            scheduled_repairs: set[str] = set()
            for aid in imminent_assets:
                parts_avail = float(obs.resources.get("parts", 0.0))
                if parts_avail >= 1.0 and ctx.can_propose(aid, ENERGY_KWH_TO_KJ, 0.0, is_repair=True, parts=1.0):
                    out.append(
                        ActionProposal(
                            proposal_id=f"prop-mnt-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}-INSPECT_AND_CONDITION-{aid}",
                            origin="maintenance",
                            asset_id=aid,
                            action_type="INSPECT_AND_CONDITION",
                            resource_req={"energy_kj": ENERGY_KWH_TO_KJ, "parts": 1.0},
                            expected_rev=obs.state_rev,
                            expires_at_tick=obs.world_tick + 2,
                            priority=96,
                        )
                    )
                    scheduled_repairs.add(aid)

            for p in props:
                if p.action_type in REPAIR_ACTIONS and p.asset_id not in scheduled_repairs:
                    out.append(
                        ActionProposal(
                            proposal_id=f"prop-mnt-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}-{p.action_type}",
                            origin="maintenance",
                            asset_id=p.asset_id,
                            action_type=p.action_type,
                            params=dict(p.params),
                            resource_req=dict(p.resource_req),
                            precondition=dict(p.precondition),
                            expected_rev=obs.state_rev,
                            expires_at_tick=p.expires_at_tick,
                            ttl_ms=p.ttl_ms,
                            priority=max(95, p.priority),
                            expected_post=_infer_expected_post(p, obs),
                            advisor_meta=dict(p.advisor_meta),
                        )
                    )
                    scheduled_repairs.add(p.asset_id)
            return out

        def _operations(ctx: Any) -> List[ActionProposal]:
            ops_out: List[ActionProposal] = []
            # If energy_cap_hint_kj was applied by logistics, ctx.energy_remaining_kj was capped to cap_hint;
            # also ensure we stay below (cap_hint - energy_reserve) if cap_hint was set on ATTEST_LOGISTICS.
            e_rsv = float(obs.reserves.get("energy_kj", 0.0))
            rem_e = float(ctx.energy_remaining_kj)
            for prev_p in ctx.proposals_so_far:
                if prev_p.energy_cap_hint_kj is not None:
                    rem_e = min(rem_e, max(0.0, float(prev_p.energy_cap_hint_kj) - e_rsv))
            rem_ore = float(ctx.ore_remaining)
            rem_map = dict(getattr(ctx, "resources_remaining", {}))
            claimed = set(ctx.claimed_assets)
            for p in props:
                if p.action_type in REPAIR_ACTIONS:
                    continue
                if p.asset_id in ctx.vetoed_assets or p.asset_id in claimed:
                    continue
                e_req = float(p.resource_req.get("energy_kj", 0.0))
                o_req = float(p.resource_req.get("ore", p.resource_req.get("raw_ore", 0.0)))
                m_req = float(p.resource_req.get("metal", 0.0))
                p_req = float(p.resource_req.get("parts", 0.0))
                if e_req > rem_e + 1e-9 or o_req > rem_ore + 1e-9:
                    continue
                if rem_map and (m_req > rem_map.get("metal", 0.0) + 1e-9 or p_req > rem_map.get("parts", 0.0) + 1e-9):
                    continue
                claimed.add(p.asset_id)
                rem_e = max(0.0, round(rem_e - e_req, 3))
                rem_ore = max(0.0, rem_ore - o_req)
                if rem_map:
                    for rk, rv in p.resource_req.items():
                        if rk in rem_map and isinstance(rv, (int, float)):
                            rem_map[rk] = max(0.0, round(rem_map[rk] - float(rv), 6))
                ops_out.append(
                    ActionProposal(
                        proposal_id=f"prop-ops-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}-{p.action_type}",
                        origin="operations",
                        asset_id=p.asset_id,
                        action_type=p.action_type,
                        params=dict(p.params),
                        resource_req=dict(p.resource_req),
                        precondition=dict(p.precondition),
                        expected_rev=obs.state_rev,
                        expires_at_tick=p.expires_at_tick,
                        ttl_ms=p.ttl_ms,
                        priority=p.priority,
                        expected_post=_infer_expected_post(p, obs),
                        advisor_meta=dict(p.advisor_meta),
                    )
                )
            return ops_out

        return {
            "logistics": _logistics,
            "maintenance": _maintenance,
            "operations": _operations,
        }

    def record_cycle_stats(self, cycle_res: Mapping[str, Any]) -> None:
        self._coord_cycles += 1
        self._archive_entries += len(cycle_res.get("archive_entries", ()))

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self.backbone.on_receipt(receipt)
        if self._hybrid_advisor is not None:
            self._hybrid_advisor.on_receipt(receipt)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        tel = self.backbone.telemetry_snapshot() if hasattr(self.backbone, "telemetry_snapshot") else {}
        tel["variant_id"] = self.variant_id
        tel["setup_build_time_s"] = self.setup_build_time_s
        tel["coordinator_mode"] = "swarm-3"
        tel["coordinator_cycles"] = self._coord_cycles
        tel["verified_archive_entries"] = self._archive_entries
        tel["api_calls"] = self._api_calls
        tel["tokens_in"] = self._tokens_in
        tel["tokens_out"] = self._tokens_out
        tel["cost_usd"] = self._cost_usd
        if self._hybrid_advisor is not None:
            adv_tel = self._hybrid_advisor.telemetry_snapshot()
            tel["advisor_enabled"] = adv_tel.get("advisor_enabled")
            tel["advisor_calls"] = adv_tel.get("advisor_calls", 0)
            tel["advisor_accepted"] = adv_tel.get("advisor_accepted", 0)
        return tel


class PACEControlPolicy:
    """PACE budget-matched compute control: local multi-candidate evaluation & verification (0 LLM calls)."""

    def __init__(self, variant_id: str = "PACE_CONTROL", n_samples: int = 3) -> None:
        self.variant_id = variant_id
        self.n_samples = max(2, int(n_samples))
        self.tick_ms: int = 1000
        self.max_stale_ticks: int = 0
        self._candidates: List[Any] = [
            FSMRulesPolicy(),
            HybridPlannerPolicy(variant_id=f"{variant_id}_RHC"),
        ]
        self._decisions: int = 0

    def reset(
        self,
        scenario_meta: Optional[Dict[str, Any]] = None,
        seed: int = 0,
        cache_mode: str = "cold",
    ) -> None:
        self._decisions = 0
        for idx, cand in enumerate(self._candidates):
            cand.reset(scenario_meta=scenario_meta, seed=seed + idx, cache_mode=cache_mode)

    def act_batch(
        self,
        obs: ObservationEnvelope,
        max_actions: Optional[int] = None,
    ) -> List[ActionProposal]:
        if max_actions is not None and int(max_actions) <= 0:
            return []
        self._decisions += 1
        scored: List[Tuple[int, ActionProposal]] = []
        for idx in range(self.n_samples):
            cand = self._candidates[idx % len(self._candidates)]
            for prop in dispatch_act_batch(cand, obs, max_actions=max_actions):
                scored.append((int(prop.priority), prop))
        if not scored:
            return []
        scored.sort(key=lambda item: (-item[0], item[1].action_type, item[1].asset_id))
        out: List[ActionProposal] = []
        used: set[str] = set()
        limit = None if max_actions is None else int(max_actions)
        for _, p in scored:
            if p.asset_id in used:
                continue
            used.add(p.asset_id)
            out.append(p)
            if limit is not None and len(out) >= limit:
                break
        return out

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        batch = self.act_batch(obs, max_actions=1)
        return batch[0] if batch else None

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        for cand in self._candidates:
            cand.on_receipt(receipt)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "decisions": self._decisions,
            "pace_samples": self.n_samples,
            "api_calls": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "cost_usd": 0.0,
        }


class SynthesizedFactoryPolicy:
    """COS<=3 build-time synthesized deterministic PolicyProtocol (0 LLM calls) for V5_FACTORY_SWARM."""

    def __init__(self, variant_id: str = "V5_FACTORY_SWARM_COS3", max_rounds: int = 3) -> None:
        self.variant_id = variant_id
        self.max_rounds = min(3, max(1, int(max_rounds)))
        self.tick_ms: int = 1000
        self.max_stale_ticks: int = 0
        self.synthesis_rounds: int = 0
        self.setup_build_time_s: float = 0.0
        self.selected_horizon_cap: int = 6
        self._inner = HybridPlannerPolicy(variant_id=variant_id)
        self._synthesize_and_verify()

    def _synthesize_and_verify(self) -> None:
        from swarm_rocket.verify_action import (
            DEFAULT_RECIPES_PATH,
            Goal,
            Snapshot,
            load_recipes_yaml,
            verify_action,
        )

        t0 = time.perf_counter()
        ind_recipes = load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="industry")
        mis_recipes = load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="mission")

        snap_ind = Snapshot(
            tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
            resources=(("batches", 0), ("energy", 6), ("metal", 2), ("ore", 2), ("parts", 1)),
            reserves=(("energy", 1), ("parts", 0)),
            assets=(("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"), ("main_shop", "DAMAGED"), ("refinery", "ACTIVE")),
            capacities=(("aux_unit", 1), ("extractor", 1), ("main_shop", 1), ("refinery", 1)),
            queues=(), obs_ages=(), solar_gen=2, battery_cap=12, horizon_deadline=6,
        )
        snap_mis = Snapshot(
            tick=0, state_rev=1, model_rev=1, domain="mission", milestone_idx=0,
            resources=(("energy", 8), ("fuel", 11)),
            reserves=(("energy", 2), ("fuel", 2)),
            assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "ACTIVE"), ("vehicle", "ACTIVE")),
            capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
            queues=(), obs_ages=(), solar_gen=1, battery_cap=15, horizon_deadline=9,
        )

        best_score = -1
        best_h = 6
        candidates_h = (5, 6, 5)[: self.max_rounds]
        for rnd, h_cap in enumerate(candidates_h, start=1):
            self.synthesis_rounds = rnd
            if not _planner_mode_is_fsm_only():
                from swarm_rocket.planner_industry_milp import Budget
                from swarm_rocket.planner_mission_astar import rhc_astar

                p_ind = self._inner.industry_policy.daemon.solve(
                    snap_ind, Goal(target_batches=6, deadline_tick=6), ind_recipes, budget=Budget(horizon_cap=h_cap)
                )
                p_mis = rhc_astar(snap_mis, Goal(target_milestone=6, deadline_tick=9), mis_recipes, horizon_cap=h_cap)
                ok_ind = p_ind.first_action is not None and verify_action(snap_ind, p_ind.first_action, ind_recipes).ok
                ok_mis = p_mis.first_action is not None and verify_action(snap_mis, p_mis.first_action, mis_recipes).ok
                if ok_ind and ok_mis:
                    score = (-p_ind.estimated_cost[0]) + (-p_mis.estimated_cost[0])
                    if score > best_score:
                        best_score = score
                        best_h = h_cap
        self.selected_horizon_cap = best_h
        if not _planner_mode_is_fsm_only() and hasattr(self._inner.industry_policy, "horizon_cap"):
            self._inner.industry_policy.horizon_cap = best_h
        if not _planner_mode_is_fsm_only() and hasattr(self._inner.mission_policy, "horizon_cap"):
            self._inner.mission_policy.horizon_cap = best_h
        self.setup_build_time_s = round(max(1e-6, time.perf_counter() - t0), 6)

    def reset(self, scenario_meta: Optional[Dict[str, Any]] = None, seed: int = 0, cache_mode: str = "cold") -> None:
        self._inner.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)

    def act_batch(self, obs: ObservationEnvelope, max_actions: Optional[int] = None) -> List[ActionProposal]:
        return self._inner.act_batch(obs, max_actions=max_actions)

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        return self._inner.act(obs)

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self._inner.on_receipt(receipt)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        tel = self._inner.telemetry_snapshot()
        tel["synthesis_rounds"] = self.synthesis_rounds
        tel["setup_build_time_s"] = self.setup_build_time_s
        tel["selected_horizon_cap"] = self.selected_horizon_cap
        tel["api_calls"] = 0
        return tel


VariantFactory = Callable[[], Any]
_CUSTOM_VARIANTS: Dict[str, VariantFactory] = {}


def register_variant(variant_id: str, factory: VariantFactory) -> None:
    _CUSTOM_VARIANTS[variant_id] = factory


def resolve_variant(variant_id: str) -> Any:
    """Lazily resolve a variant_id to a genuine PolicyProtocol / coordinated policy instance."""
    if variant_id in _CUSTOM_VARIANTS:
        return _CUSTOM_VARIANTS[variant_id]()
    base_id = variant_id.split("#", 1)[0]
    if base_id == "V1_RULES_FSM":
        pol = FSMRulesPolicy()
        pol.variant_id = variant_id
        return pol
    if base_id in ("V2_RHC_ASTAR", "V2_SEARCH_HORIZON"):
        return HybridPlannerPolicy(variant_id=variant_id)
    if base_id == "V3_SWARM_COORD":
        return CoordinatedSwarmPolicy(
            variant_id=variant_id,
            backbone=HybridPlannerPolicy(variant_id=f"{variant_id}_PLANNER"),
            use_advisor_layer=False,
        )
    if base_id == "V4A_HYBRID_ADV_OFF":
        return CoordinatedSwarmPolicy(
            variant_id=variant_id,
            backbone=HybridPlannerPolicy(variant_id=f"{variant_id}_PLANNER"),
            advisor_enabled=False,
            use_advisor_layer=True,
        )
    if base_id == "V4B_HYBRID_ADV_ON":
        return CoordinatedSwarmPolicy(
            variant_id=variant_id,
            backbone=HybridPlannerPolicy(variant_id=f"{variant_id}_PLANNER"),
            advisor_enabled=True,
            use_advisor_layer=True,
        )
    if base_id == "V5_FACTORY_SWARM":
        syn_pol = SynthesizedFactoryPolicy(variant_id=f"{variant_id}_COS3", max_rounds=3)
        return CoordinatedSwarmPolicy(
            variant_id=variant_id,
            backbone=syn_pol,
            use_advisor_layer=False,
            setup_build_time_s=syn_pol.setup_build_time_s,
        )
    if base_id == "PACE_CONTROL":
        return PACEControlPolicy(variant_id=variant_id)
    raise VariantUnavailableError(f"Unknown variant_id: {variant_id!r}")


# ---------------------------------------------------------------------------
# Scoring, Milestone Mapping & Resource Reserve Computation
# ---------------------------------------------------------------------------
def compute_final_milestone(scenario_id: str, world: Any) -> int:
    """Map scenario state to canonical final_milestone in 0..4."""
    state = getattr(world, "state", {})
    if scenario_id in ("S10_PARALLEL_PLANT_M6_16", "S11_SHIPYARD_PRIVATE_CHANNELS"):
        batches = int(state.get("batches", 0))
        if scenario_id == "S10_PARALLEL_PLANT_M6_16":
            if batches >= 36:
                return 4
            if batches >= 24:
                return 3
            if batches >= 12:
                return 2
            if batches >= 4:
                return 1
            return 0
        if batches >= 28:
            return 4
        if batches >= 20:
            return 3
        if batches >= 12:
            return 2
        if batches >= 4:
            return 1
        return 0
    if scenario_id in _INDUSTRY_SCENARIOS:
        if bool(state.get("success", False)):
            return 4
        s_ticks = int(state.get("sustained_ticks", 0))
        if s_ticks >= 3:
            return 3
        if s_ticks >= 2:
            return 2
        if s_ticks >= 1 or int(state.get("total_parts_produced", 0)) >= 1:
            return 1
        return 0

    milestones = tuple(state.get("milestones", ()))
    mapping = {
        "LAUNCH": 1,
        "ORBITAL_ESCAPE": 2,
        "SAFE_RETURN": 3,
        "INDUSTRY_ONLINE": 4,
    }
    best = 0
    for m in milestones:
        best = max(best, mapping.get(str(m), 0))
    return min(4, best)


def compute_completed(scenario_id: str, world: Any, final_milestone: int) -> int:
    state = getattr(world, "state", {})
    if bool(state.get("success", False)):
        return 1
    if scenario_id in ("ScenarioB1", "ScenarioB2"):
        return 1 if final_milestone >= 2 else 0
    return 1 if final_milestone >= 4 else 0


def compute_resource_reserve_pct(obs: ObservationEnvelope, initial_resources: Mapping[str, float]) -> float:
    ratios: List[float] = []
    if "fuel_kg" in obs.resources:
        cap = float(initial_resources.get("fuel_kg", 100.0))
        if cap > 0:
            ratios.append(obs.resources["fuel_kg"] / cap)
    if "energy_kj" in obs.resources and (
        "energy_cap_kj" in obs.resources or "energy_kj" in initial_resources
    ):
        cap = float(obs.resources.get("energy_cap_kj", initial_resources.get("energy_kj", 0.0)))
        if cap > 0:
            ratios.append(obs.resources["energy_kj"] / cap)
    if not ratios:
        return 0.0
    pct = 100.0 * min(ratios)
    return round(max(0.0, min(100.0, pct)), 3)


def compute_internal_score(
    final_milestone: int,
    completed: int,
    world_clock_s: float,
    horizon_s: float,
    status: str,
) -> Tuple[int, int, float, float]:
    """Compute (final_milestone, completed, world_clock_s, internal_score) under failure rules."""
    if status in ("ERROR", "NO_RESULT"):
        return 0, 0, float(world_clock_s), 0.0
    m = max(0, min(4, int(final_milestone)))
    if status == "TIMEOUT":
        h = float(horizon_s)
        return m, 0, h, round(20.0 * m, 4)
    c = 1 if int(completed) else 0
    h = max(1e-9, float(horizon_s))
    w = max(0.0, min(h, float(world_clock_s)))
    score = 20.0 * m + 10.0 * c + 10.0 * c * (1.0 - w / h)
    return m, c, round(w, 4), round(score, 4)


def compute_duplicate_effects(world: Any, adapter_duplicates: int = 0) -> int:
    """Compute genuine duplicate effect count from world.applied_order and adapter/coordinator signals."""
    applied_order = list(getattr(world, "applied_order", ()))
    world_dups = max(0, len(applied_order) - len(set(applied_order)))
    return max(world_dups, int(adapter_duplicates))


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    idx = q * (len(s) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(s[lo])
    frac = idx - lo
    return float(s[lo] + frac * (s[hi] - s[lo]))


def _git_sha(repo_root: Path = REPO_ROOT) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=3,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return "uncommitted"


def verify_clean_git(repo_root: Path = REPO_ROOT, allow_dirty: bool = False) -> None:
    if allow_dirty:
        return
    res = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if res.returncode != 0:
        raise GitDirtyError(f"git status failed: {res.stderr.strip()}")
    if res.stdout.strip():
        raise GitDirtyError("Git working tree is dirty; commit changes or pass --allow-dirty")


# ---------------------------------------------------------------------------
# Episode Execution
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class EpisodeSpec:
    scenario_id: str
    split: str
    seed: int
    variant_id: str
    clock_mode: str
    knowledge_regime: str
    cache_phase: str = "cold"
    is_probe: bool = False


def _deterministic_wall_clock_sim_ms(variant_id: str, policy: Any, dt_dec_ms: float) -> float:
    """Return a deterministic simulated decision latency (ms) preserving A/A parity."""
    if _planner_mode_is_fsm_only():
        return 15.0
    base_id = str(variant_id).split("#", 1)[0]
    profiles = {
        "V1_RULES_FSM": 15.0,
        "V2_RHC_ASTAR": 60.0,
        "V2_SEARCH_HORIZON": 60.0,
        "V3_SWARM_COORD": 90.0,
        "V4A_HYBRID_ADV_OFF": 90.0,
        "V4B_HYBRID_ADV_ON": 120.0,
        "V5_FACTORY_SWARM": 90.0,
        "PACE_CONTROL": 105.0,
    }
    if base_id in profiles:
        return profiles[base_id]
    if getattr(policy, "uses_coordinator", False):
        return 160.0
    return 40.0


def run_single_episode(
    spec: EpisodeSpec,
    run_id: str,
    git_sha: str,
    config_sha256: str,
    horizon_s: float = 180.0,
    max_wall_s: float = 45.0,
    policy_instance: Optional[Any] = None,
    transport_hook: Optional[Callable[[Any], None]] = None,
    scenario_params: Optional[Mapping[str, Any]] = None,
    max_actions_per_tick: Optional[int] = None,
) -> Dict[str, Any]:
    """Execute one episode through SwarmAdapter (and SequentialSwarmCoordinator for V3-V5) and emit canonical record."""
    episode_id = f"{run_id}-{spec.scenario_id}-s{spec.seed}-{spec.variant_id}-{spec.clock_mode}-{spec.knowledge_regime}-{spec.cache_phase}"
    crn = make_crn_streams(spec.seed)
    t_ep_start = time.perf_counter()

    try:
        world = create_scenario_world(
            spec.scenario_id,
            match_id=episode_id,
            seed=spec.seed,
            crn=crn,
            params=scenario_params,
        )
        tick_ms = int(getattr(world.clock, "tick_ms", 1000))
        support_rev = bool(getattr(world, "support_revision", True))
        support_idem = bool(getattr(world, "support_idempotency", True))
        transport = LocalSimTransport(world, supports_action_lookup=False)
        if transport_hook is not None:
            transport_hook(transport)

        is_industry = spec.scenario_id in _INDUSTRY_SCENARIOS
        unit_id = "coordinator" if is_industry else "commander-1"

        adapter = SwarmAdapter(
            transport,
            tick_ms=tick_ms,
            max_obs_age_ms=max(2000, tick_ms * 4),
            server_supports_revision=support_rev,
            server_supports_idempotency=support_idem,
            clock_fn=lambda: int(world.clock.world_ts_ms),
        )

        policy = policy_instance if policy_instance is not None else resolve_variant(spec.variant_id)
        scenario_meta = {
            "scenario_id": spec.scenario_id,
            "split": spec.split,
            "clock_mode": spec.clock_mode,
            "knowledge_regime": spec.knowledge_regime,
            "crn_policy_seed": crn["rng_policy"].randint(0, 2**31 - 1),
        }
        policy.reset(scenario_meta, spec.seed, cache_mode=spec.cache_phase)
        max_stale_ticks = 0 if spec.knowledge_regime == "known" else 2
        _propagate_timing_params(policy, tick_ms=tick_ms, max_stale_ticks=max_stale_ticks)

        raw_init = world.observe()
        initial_resources = dict(raw_init.get("initial_resources", {}))

        decision_latencies_ms: List[float] = []
        rejected_actions = 0
        adapter_duplicates = 0
        recovery_count = 0
        recovery_max_ms = 0.0
        ttfh_world_s: Optional[float] = None
        milestone_evidence: Dict[str, Any] = {}
        failure_codes: List[str] = []

        use_coord = bool(getattr(policy, "uses_coordinator", False))
        eff_max_actions: Optional[int] = (
            max_actions_per_tick
            if max_actions_per_tick is not None
            else (
                None
                if spec.scenario_id in ("S10_PARALLEL_PLANT_M6_16", "S11_SHIPYARD_PRIVATE_CHANNELS")
                else 1
            )
        )
        max_steps = int(world.state.get("max_ticks", 25)) * 2 + 10
        steps = 0

        ledger_tmp_dir: Optional[tempfile.TemporaryDirectory[str]] = None
        ledger: Optional[DurableLedger] = None
        coordinator: Any = None
        if use_coord:
            ledger_tmp_dir = tempfile.TemporaryDirectory(prefix="swarm_eval_ledger_")
            ledger_dir = Path(ledger_tmp_dir.name)
            ledger = DurableLedger(
                db_path=str(ledger_dir / "ledger.sqlite"),
                jsonl_path=str(ledger_dir / "ledger.jsonl"),
            )
            env_wrapper = AdapterEnvWrapper(adapter, unit_id=unit_id)
            from swarm_rocket.coordinator import SingleWriterCoordinator
            from swarm_rocket.coordinator_swarm import SequentialSwarmCoordinator

            coord_cap = (
                int(eff_max_actions)
                if eff_max_actions is not None
                else max(1, len(raw_init.get("assets", {})))
            )
            coord_kwargs: Dict[str, Any] = {
                "env": env_wrapper,
                "ledger": ledger,
                "unit_id": unit_id,
                "auto_confirm_accepted": False,
                "max_actions_per_cycle": coord_cap,
            }
            if (
                "confirm_mode" in inspect.signature(SingleWriterCoordinator.__init__).parameters
                and "confirm_mode" in inspect.signature(SequentialSwarmCoordinator.__init__).parameters
            ):
                coord_kwargs["confirm_mode"] = "next_obs"
            coordinator = create_coordinator("swarm-3", **coord_kwargs)

        try:
            while not world.state.get("done", False) and steps < max_steps:
                if (time.perf_counter() - t_ep_start) > max_wall_s:
                    failure_codes.append("F_WALLCLOCK_TIMEOUT")
                    break

                obs = adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)

                t_dec0 = time.perf_counter()
                proposals = dispatch_act_batch(policy, obs, max_actions=eff_max_actions)
                dt_dec_ms = (time.perf_counter() - t_dec0) * 1000.0
                decision_latencies_ms.append(dt_dec_ms)
                prop = proposals[0] if proposals else None

                if spec.clock_mode in ("wall_clock_sim", "wall_clock_real") and hasattr(world, "advance_world"):
                    if spec.clock_mode == "wall_clock_sim":
                        sim_dt_ms = _deterministic_wall_clock_sim_ms(spec.variant_id, policy, dt_dec_ms)
                    else:
                        sim_dt_ms = (
                            float(dt_dec_ms)
                            if hasattr(world, "_accum_ms")
                            else float(int(round(dt_dec_ms)))
                        )
                    if sim_dt_ms > 0.0:
                        world.advance_world(sim_dt_ms)
                        if world.state.get("done", False):
                            break

                has_private_channels = spec.scenario_id == "S11_SHIPYARD_PRIVATE_CHANNELS" and use_coord
                if not proposals and not has_private_channels:
                    if hasattr(world, "step_tick"):
                        world.step_tick()
                    else:
                        world.clock.advance_ticks(1)
                        if world.clock.world_tick >= world.state.get("max_ticks", 25):
                            world.state["done"] = True
                    steps += 1
                    continue

                if use_coord and coordinator is not None:
                    t_rec0 = time.perf_counter()
                    if "role_obs_fn" in inspect.signature(policy.build_specialist_fns).parameters:
                        spec_fns = policy.build_specialist_fns(
                            obs,
                            proposals,
                            role_obs_fn=lambda role: adapter.observe(role, current_world_ms=world.clock.world_ts_ms),
                        )
                    else:
                        if prop is None:
                            if hasattr(world, "step_tick"):
                                world.step_tick()
                            steps += 1
                            continue
                        spec_fns = policy.build_specialist_fns(obs, prop)
                    cycle_res = asyncio.run(coordinator.execute_cycle(episode_id, spec_fns))
                    policy.record_cycle_stats(cycle_res)

                    rejected_actions += len(cycle_res.get("rejected", ()))
                    for rcpt in cycle_res.get("receipts", ()):
                        if hasattr(policy, "on_receipt"):
                            policy.on_receipt(rcpt)
                        st = str(rcpt.get("state", rcpt.get("status", "")))
                        if st in (
                            AckStatus.REJECTED_STALE.value,
                            AckStatus.REJECTED_CONFLICT.value,
                            AckStatus.REJECTED_INVALID.value,
                            AckStatus.EXPIRED.value,
                        ):
                            rejected_actions += 1
                            if st == AckStatus.REJECTED_STALE.value and "F_REV_CONFLICT" not in failure_codes:
                                failure_codes.append("F_REV_CONFLICT")
                        elif st == AckStatus.UNCERTAIN_TRANSPORT.value:
                            for _, r_state in rcpt.get("reconciled", ()):
                                if r_state == AckStatus.RECONCILED_APPLIED.value:
                                    recovery_count += 1
                                    rec_ms = (time.perf_counter() - t_rec0) * 1000.0
                                    recovery_max_ms = max(recovery_max_ms, rec_ms)

                    next_obs = adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)
                    rec_outcomes = asyncio.run(
                        coordinator.reconcile_unresolved(
                            episode_id,
                            live_obs=next_obs,
                            include_pre_dispatch=False,
                        )
                    )
                    if hasattr(coordinator, "archive"):
                        existing_aids = {
                            str(e.extra.get("action_id", ""))
                            for e in coordinator.archive.top_k(episode_id, k=1000)
                        }
                        from swarm_rocket.verified_archive import make_strategy_hash

                        for r_aid, r_st in rec_outcomes:
                            if (
                                r_st in (AckStatus.RECONCILED_APPLIED.value, AckStatus.COMMITTED.value)
                                and r_aid not in existing_aids
                            ):
                                intent_row = ledger.get_intent(r_aid) if ledger is not None else None
                                act_name = str(intent_row["action_type"]) if intent_row else (prop.action_type if prop else "UNKNOWN")
                                a_id = str(intent_row["asset_id"]) if intent_row else (prop.asset_id if prop else unit_id)
                                orig = str(intent_row["origin"]) if intent_row else (prop.origin if prop else unit_id)
                                steps_t = (act_name,)
                                coordinator.archive.record_verified(
                                    match_id=episode_id,
                                    milestone=len(next_obs.milestones),
                                    cycles=int(next_obs.world_tick),
                                    energy_margin_kj=float(next_obs.resources.get("energy_kj", 0.0)),
                                    strategy_hash=make_strategy_hash(steps_t),
                                    verified_steps=steps_t,
                                    extra={
                                        "action_id": r_aid,
                                        "asset_id": a_id,
                                        "origin": orig,
                                        "mode": getattr(coordinator, "mode", "swarm-3"),
                                        "reconciled": True,
                                    },
                                    verified=True,
                                )
                                existing_aids.add(r_aid)
                        if hasattr(policy, "_archive_entries"):
                            policy._archive_entries = max(
                                int(policy._archive_entries),
                                int(coordinator.archive.count(episode_id)),
                            )
                    approved_ids = cycle_res.get("approved", ())
                    ev_aid = str(approved_ids[0]) if approved_ids else (prop.proposal_id if prop else "cycle")
                else:
                    submitted_cmds = []
                    for p_idx, cur_prop in enumerate(proposals):
                        cur_obs = obs if p_idx == 0 else adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)
                        if p_idx > 0 and cur_prop.expected_rev != cur_obs.state_rev:
                            cur_prop = ActionProposal(
                                proposal_id=cur_prop.proposal_id,
                                origin=cur_prop.origin,
                                asset_id=cur_prop.asset_id,
                                action_type=cur_prop.action_type,
                                params=dict(cur_prop.params),
                                resource_req=dict(cur_prop.resource_req),
                                precondition=dict(cur_prop.precondition),
                                expected_rev=cur_obs.state_rev,
                                expires_at_tick=cur_prop.expires_at_tick,
                                ttl_ms=cur_prop.ttl_ms,
                                priority=cur_prop.priority,
                                veto_assets=cur_prop.veto_assets,
                                expected_post=dict(cur_prop.expected_post),
                                evidence=dict(cur_prop.evidence),
                                advisor_meta=dict(cur_prop.advisor_meta),
                            )
                        cmd, local_rej = adapter.validate(cur_obs, cur_prop, current_world_ms=world.clock.world_ts_ms)
                        if local_rej is not None or cmd is None:
                            rejected_actions += 1
                            if hasattr(policy, "on_receipt"):
                                policy.on_receipt(local_rej.to_dict() if local_rej else {"state": "LOCAL_REJECT_INVALID"})
                            continue

                        t_rec0 = time.perf_counter()
                        receipt = adapter.submit(cmd)
                        submitted_cmds.append(cmd)
                        if hasattr(policy, "on_receipt"):
                            policy.on_receipt(receipt.to_dict())

                        if receipt.state in (
                            AckStatus.REJECTED_STALE.value,
                            AckStatus.REJECTED_CONFLICT.value,
                            AckStatus.REJECTED_INVALID.value,
                            AckStatus.EXPIRED.value,
                        ):
                            rejected_actions += 1
                            if receipt.state == AckStatus.REJECTED_STALE.value and "F_REV_CONFLICT" not in failure_codes:
                                failure_codes.append("F_REV_CONFLICT")

                    if not submitted_cmds:
                        if hasattr(world, "step_tick"):
                            world.step_tick()
                        steps += 1
                        continue

                    next_obs = adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)
                    outcomes: List[ReconcileOutcome] = adapter.reconcile(next_obs)
                    for outc in outcomes:
                        if outc.state == AckStatus.RECONCILED_APPLIED.value and outc.reason_code != "receipt_accepted":
                            recovery_count += 1
                            rec_ms = (time.perf_counter() - t_rec0) * 1000.0
                            recovery_max_ms = max(recovery_max_ms, rec_ms)
                    ev_aid = submitted_cmds[0].action_id

                cur_m = compute_final_milestone(spec.scenario_id, world)
                if cur_m >= 1 and ttfh_world_s is None:
                    ttfh_world_s = round(world.clock.world_ts_ms / 1000.0, 4)
                for m_label in next_obs.milestones:
                    if m_label not in milestone_evidence:
                        milestone_evidence[m_label] = {
                            "state_rev": next_obs.state_rev,
                            "world_tick": next_obs.world_tick,
                            "action_id": ev_aid,
                        }

                if is_industry and hasattr(world, "step_tick") and not world.state.get("done", False):
                    world.step_tick()

                steps += 1
        finally:
            try:
                if coordinator is not None and ledger is not None:
                    asyncio.run(coordinator.reconcile_unresolved(episode_id))
                    if hasattr(coordinator, "archive") and hasattr(policy, "_archive_entries"):
                        policy._archive_entries = max(
                            int(policy._archive_entries),
                            int(coordinator.archive.count(episode_id)),
                        )
            finally:
                if ledger is not None:
                    ledger.close()
                if ledger_tmp_dir is not None:
                    ledger_tmp_dir.cleanup()

        final_obs = adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)
        raw_m = compute_final_milestone(spec.scenario_id, world)
        raw_c = compute_completed(spec.scenario_id, world, raw_m)
        raw_world_s = float(world.clock.world_ts_ms) / 1000.0

        timed_out = (
            "F_WALLCLOCK_TIMEOUT" in failure_codes
            or world.state.get("failure_reason") == "F_WALLCLOCK_TIMEOUT"
            or (not raw_c and world.clock.world_tick >= int(world.state.get("max_ticks", 25)) and raw_world_s >= horizon_s)
        )
        status = "TIMEOUT" if timed_out else "OK"
        m, c, w_s, s_int = compute_internal_score(raw_m, raw_c, raw_world_s, horizon_s, status)

        cold_ms = round(decision_latencies_ms[0], 3) if decision_latencies_ms else 0.0
        warm_samples = decision_latencies_ms[1:] if len(decision_latencies_ms) > 1 else decision_latencies_ms
        warm_p50 = round(_percentile(warm_samples, 0.50), 3)
        warm_p95 = round(_percentile(warm_samples, 0.95), 3)

        telem = policy.telemetry_snapshot() if hasattr(policy, "telemetry_snapshot") else {}
        rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
        reserve_pct = compute_resource_reserve_pct(final_obs, initial_resources)
        duplicate_effects = compute_duplicate_effects(world, adapter_duplicates=adapter_duplicates)

        if not c and not failure_codes:
            fr = world.state.get("failure_reason")
            if fr:
                failure_codes.append(str(fr))
            elif spec.scenario_id == "S8_HIDDEN_RESERVE_ONLY":
                failure_codes.append("F_RESERVE_DEPLETED")

        return {
            "run_id": run_id,
            "git_sha": git_sha,
            "config_sha256": config_sha256,
            "episode_id": episode_id,
            "scenario_id": spec.scenario_id,
            "split": spec.split,
            "seed": int(spec.seed),
            "variant_id": spec.variant_id,
            "clock_mode": spec.clock_mode,
            "knowledge_regime": spec.knowledge_regime,
            "cache_phase": spec.cache_phase,
            "state_rev_end": int(final_obs.state_rev),
            "final_milestone": int(m),
            "completed": int(c),
            "internal_score": float(s_int),
            "score_official": (
                round(
                    float(world.state.get("batches", 0))
                    + 2.0 * float(max(0, int(world.state.get("solar_arrays", 1)) - 1)),
                    2,
                )
                if spec.scenario_id in ("S10_PARALLEL_PLANT_M6_16", "S11_SHIPYARD_PRIVATE_CHANNELS")
                else (
                    round(float(world.state.get("score_official", 0.0)), 4)
                    if spec.scenario_id == "S12_FRONTIER_2D"
                    else None
                )
            ),
            "world_clock_s": float(w_s),
            "ttfh_world_s": ttfh_world_s,
            "ttfh_starter_min": None,
            "setup_build_time_s": float(telem.get("setup_build_time_s", 0.0)),
            "decision_latency_cold_ms": float(cold_ms),
            "decision_latency_warm_p50_ms": float(warm_p50),
            "decision_latency_warm_p95_ms": float(warm_p95),
            "rejected_actions": int(rejected_actions),
            "duplicate_effects": int(duplicate_effects),
            "recovery_count": int(recovery_count),
            "recovery_max_ms": round(recovery_max_ms, 3),
            "timeout_flag": 1 if status == "TIMEOUT" else 0,
            "error_flag": 0,
            "status": status,
            "failure_codes": failure_codes,
            "resource_reserve_pct": float(reserve_pct),
            "rss_peak_mb": float(rss_mb),
            "api_calls": int(telem.get("api_calls", telem.get("advisor_calls", 0))),
            "tokens_in": int(telem.get("tokens_in", 0)),
            "tokens_out": int(telem.get("tokens_out", 0)),
            "cost_usd": float(telem.get("cost_usd", 0.0)),
            "human_interventions_min": 0.0,
            "milestone_evidence": milestone_evidence,
        }
    except Exception as exc:
        rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
        return {
            "run_id": run_id,
            "git_sha": git_sha,
            "config_sha256": config_sha256,
            "episode_id": episode_id,
            "scenario_id": spec.scenario_id,
            "split": spec.split,
            "seed": int(spec.seed),
            "variant_id": spec.variant_id,
            "clock_mode": spec.clock_mode,
            "knowledge_regime": spec.knowledge_regime,
            "cache_phase": spec.cache_phase,
            "state_rev_end": 0,
            "final_milestone": 0,
            "completed": 0,
            "internal_score": 0.0,
            "score_official": None,
            "world_clock_s": float(horizon_s),
            "ttfh_world_s": None,
            "ttfh_starter_min": None,
            "setup_build_time_s": 0.0,
            "decision_latency_cold_ms": 0.0,
            "decision_latency_warm_p50_ms": 0.0,
            "decision_latency_warm_p95_ms": 0.0,
            "rejected_actions": 0,
            "duplicate_effects": 0,
            "recovery_count": 0,
            "recovery_max_ms": 0.0,
            "timeout_flag": 0,
            "error_flag": 1,
            "status": "ERROR",
            "failure_codes": [f"ERROR:{type(exc).__name__}"],
            "resource_reserve_pct": 0.0,
            "rss_peak_mb": float(rss_mb),
            "api_calls": 0,
            "tokens_in": 0,
            "tokens_out": 0,
            "cost_usd": 0.0,
            "human_interventions_min": 0.0,
            "milestone_evidence": {},
        }


# ---------------------------------------------------------------------------
# Suite Expansion & Multi-Condition Schedule Builder
# ---------------------------------------------------------------------------
def _load_holdout_dir(holdout_dir: Path) -> Dict[str, Any]:
    specs_file = holdout_dir / "holdout_specs.json"
    if not specs_file.exists():
        raise FileNotFoundError(f"Holdout specs missing at {specs_file}")
    return json.loads(specs_file.read_text(encoding="utf-8"))


def build_episode_specs(
    manifest: Mapping[str, Any],
    suite: str,
    variants: Sequence[str],
    clock_modes: Optional[Sequence[str]] = None,
    knowledge_regimes: Optional[Sequence[str]] = None,
    holdout_dir: Optional[Path] = None,
    randomize_order: bool = False,
    separate_cache_phases: bool = False,
    aa_control: bool = False,
    pace_control: bool = False,
    runner_seed: int = 20261212,
    allow_builtin_holdout: bool = False,
) -> List[EpisodeSpec]:
    scenarios_cfg = manifest.get("scenarios", {})
    eval_alloc = manifest.get("eval_allocation", {})

    effective_variants = list(variants)
    if aa_control and effective_variants:
        base = effective_variants[0]
        if f"{base}#AA1" not in effective_variants:
            effective_variants = [f"{base}#AA1", f"{base}#AA2", *effective_variants[1:]]
    if pace_control and "PACE_CONTROL" not in effective_variants:
        effective_variants.append("PACE_CONTROL")

    cells: List[Tuple[str, int, str, str, bool]] = []
    if suite == "smoke_test":
        cfg = eval_alloc.get("smoke_test", {})
        scen_list = cfg.get("scenarios", list(PUBLIC_SCENARIOS))
        seed_blocks = cfg.get("seed_blocks", {})
        for sid in scen_list:
            sc_meta = scenarios_cfg.get(sid, {})
            default_clk = clock_modes[0] if clock_modes else str(sc_meta.get("clock_mode", "sim_clock"))
            default_know = knowledge_regimes[0] if knowledge_regimes else str(sc_meta.get("knowledge_regime", "known"))
            lo, hi = seed_blocks.get(sid, [20000, 20003])
            for s in range(int(lo), int(hi) + 1):
                cells.append((sid, s, default_clk, default_know, False))
            cells.append((sid, int(lo) + 10, "wall_clock_sim", "partial", True))
            cells.append((sid, int(lo) + 11, "sim_clock", "unknown", True))
    elif suite == "selection_benchmark":
        cfg = eval_alloc.get("selection_benchmark", {})
        scen_list = cfg.get("scenarios", list(PUBLIC_SCENARIOS) + list(HOLDOUT_SCENARIOS))
        seed_blocks = cfg.get("seed_blocks", {})
        holdout_data = _load_holdout_dir(holdout_dir) if holdout_dir is not None else None
        if any(sid in HOLDOUT_SCENARIOS for sid in scen_list) and holdout_data is None and not allow_builtin_holdout:
            raise ValueError(
                "Selection benchmark includes holdout S5-S8 scenarios; pass --holdout-dir from unseal_archive()"
            )
        if holdout_data is not None and "seed_blocks" in holdout_data:
            seed_blocks = {**seed_blocks, **holdout_data["seed_blocks"]}

        for sid in scen_list:
            sc_meta = scenarios_cfg.get(sid, {})
            clks = list(clock_modes) if clock_modes else [str(sc_meta.get("clock_mode", "sim_clock"))]
            knows = list(knowledge_regimes) if knowledge_regimes else [str(sc_meta.get("knowledge_regime", "known"))]
            lo, hi = seed_blocks.get(sid, [30000, 30059])
            for s in range(int(lo), int(hi) + 1):
                for clk in clks:
                    for know in knows:
                        cells.append((sid, s, clk, know, False))
    else:
        if suite == "e5_ensemble" and holdout_dir is None and not allow_builtin_holdout:
            raise ValueError(
                "Suite 'e5_ensemble' includes holdout S5-S8 scenarios; pass --holdout-dir from unseal_archive()"
            )

        holdout_data = _load_holdout_dir(holdout_dir) if holdout_dir is not None else None
        scen_list = list(PUBLIC_SCENARIOS)
        if suite == "e5_ensemble" or holdout_dir is not None or allow_builtin_holdout:
            scen_list.extend(HOLDOUT_SCENARIOS)

        smoke_seed_blocks = eval_alloc.get("smoke_test", {}).get("seed_blocks", {})
        sel_seed_blocks = eval_alloc.get("selection_benchmark", {}).get("seed_blocks", {})
        holdout_seed_blocks = holdout_data.get("seed_blocks", {}) if holdout_data is not None else {}

        for idx, sid in enumerate(scen_list):
            sc_meta = scenarios_cfg.get(sid, {})
            clks = list(clock_modes) if clock_modes else [str(sc_meta.get("clock_mode", "sim_clock"))]
            knows = list(knowledge_regimes) if knowledge_regimes else [str(sc_meta.get("knowledge_regime", "known"))]
            if sid in HOLDOUT_SCENARIOS:
                default_lo = 34000 + (idx - len(PUBLIC_SCENARIOS)) * 1000
                lo, hi = holdout_seed_blocks.get(sid, sel_seed_blocks.get(sid, [default_lo, default_lo + 59]))
                hi_slice = min(int(hi), int(lo) + 3)
            else:
                lo, hi = smoke_seed_blocks.get(sid, [20000 + idx * 100, 20003 + idx * 100])
                hi_slice = min(int(hi), int(lo) + 3)
            for s in range(int(lo), hi_slice + 1):
                for clk in clks:
                    for know in knows:
                        cells.append((sid, s, clk, know, False))

    specs: List[EpisodeSpec] = []
    for sid, s, clk, know, is_probe in cells:
        split = str(scenarios_cfg.get(sid, {}).get("split", "public"))
        var_order = list(effective_variants)
        if randomize_order:
            rng_ord = random.Random(f"{runner_seed}:{sid}:{s}")
            rng_ord.shuffle(var_order)

        for vid in var_order:
            if separate_cache_phases:
                specs.append(EpisodeSpec(sid, split, s, vid, clk, know, "cold", is_probe))
                for _w in range(3):
                    specs.append(EpisodeSpec(sid, split, s, vid, clk, know, "warmup", is_probe))
                specs.append(EpisodeSpec(sid, split, s, vid, clk, know, "warm", is_probe))
            else:
                specs.append(EpisodeSpec(sid, split, s, vid, clk, know, "cold", is_probe))

    return specs


def run_evaluation(
    manifest_path: str | Path = DEFAULT_MANIFEST_PATH,
    suite: str = "smoke_test",
    variants: Sequence[str] = ("V1_RULES_FSM",),
    clock_modes: Optional[Sequence[str]] = None,
    knowledge_regimes: Optional[Sequence[str]] = None,
    workers: int = 1,
    holdout_dir: Optional[str | Path] = None,
    verify_clean_git_flag: bool = False,
    allow_dirty: bool = False,
    randomize_order: bool = False,
    separate_cache_phases: bool = False,
    aa_control: bool = False,
    pace_control: bool = False,
    out_dir: Optional[str | Path] = None,
    allow_builtin_holdout: bool = False,
) -> Dict[str, Any]:
    if verify_clean_git_flag:
        verify_clean_git(REPO_ROOT, allow_dirty=allow_dirty)

    manifest = load_manifest(manifest_path)
    config_sha = compute_manifest_sha256(manifest_path)
    git_sha = _git_sha(REPO_ROOT)
    horizon_s = float(manifest.get("horizon_world_s", 180.0))
    max_wall_s = float(manifest.get("quotas_per_episode", {}).get("max_wall_s", 45.0))
    run_id = f"run-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{uuid.uuid4().hex[:6]}"

    hdir = Path(holdout_dir) if holdout_dir is not None else None
    holdout_params: Dict[str, Any] = {}
    if hdir is not None:
        holdout_params = dict(_load_holdout_dir(hdir).get("parameters", {}))
    specs = build_episode_specs(
        manifest=manifest,
        suite=suite,
        variants=variants,
        clock_modes=clock_modes,
        knowledge_regimes=knowledge_regimes,
        holdout_dir=hdir,
        randomize_order=randomize_order,
        separate_cache_phases=separate_cache_phases,
        aa_control=aa_control,
        pace_control=pace_control,
        allow_builtin_holdout=allow_builtin_holdout,
    )

    if separate_cache_phases:
        records: List[Dict[str, Any]] = []
        policy_cache: Dict[Tuple[str, str, int], Any] = {}
        for sp in specs:
            key = (sp.variant_id, sp.scenario_id, sp.seed)
            if sp.cache_phase == "cold" or key not in policy_cache:
                policy_cache[key] = resolve_variant(sp.variant_id)
            records.append(
                run_single_episode(
                    sp,
                    run_id=run_id,
                    git_sha=git_sha,
                    config_sha256=config_sha,
                    horizon_s=horizon_s,
                    max_wall_s=max_wall_s,
                    policy_instance=policy_cache[key],
                    scenario_params=holdout_params.get(sp.scenario_id),
                )
            )
    elif workers > 1:
        def _exec(sp: EpisodeSpec) -> Dict[str, Any]:
            return run_single_episode(
                sp,
                run_id=run_id,
                git_sha=git_sha,
                config_sha256=config_sha,
                horizon_s=horizon_s,
                max_wall_s=max_wall_s,
                scenario_params=holdout_params.get(sp.scenario_id),
            )

        with ThreadPoolExecutor(max_workers=int(workers)) as pool:
            records = list(pool.map(_exec, specs))
    else:
        records = [
            run_single_episode(
                sp,
                run_id=run_id,
                git_sha=git_sha,
                config_sha256=config_sha,
                horizon_s=horizon_s,
                max_wall_s=max_wall_s,
                scenario_params=holdout_params.get(sp.scenario_id),
            )
            for sp in specs
        ]

    out_path_dir = Path(out_dir) if out_dir is not None else (REPO_ROOT / "runs" / run_id)
    out_path_dir.mkdir(parents=True, exist_ok=True)
    episodes_path = out_path_dir / "episodes.jsonl"
    with episodes_path.open("w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")

    return {
        "run_id": run_id,
        "episodes_path": str(episodes_path),
        "total_episodes": len(records),
        "config_sha256": config_sha,
        "git_sha": git_sha,
    }


def _parse_csv(val: Optional[str]) -> Optional[List[str]]:
    if not val:
        return None
    return [x.strip() for x in val.split(",") if x.strip()]


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Swarm-rocket blind CRN evaluation runner")
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST_PATH))
    parser.add_argument(
        "--suite",
        default="smoke_test",
        choices=["smoke_test", "selection_benchmark", "e1_policy", "e2_topology", "e3_advisor", "e5_ensemble"],
    )
    parser.add_argument("--variants", default="V1_RULES_FSM")
    parser.add_argument("--clock-modes", default=None)
    parser.add_argument("--knowledge", default=None)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--llm-concurrency", type=int, default=4)
    parser.add_argument("--holdout-dir", default=None)
    parser.add_argument("--verify-clean-git", action="store_true")
    parser.add_argument("--allow-dirty", action="store_true")
    parser.add_argument("--randomize-order", action="store_true")
    parser.add_argument("--separate-cache-phases", action="store_true")
    parser.add_argument("--aa-control", action="store_true")
    parser.add_argument("--pace-control", action="store_true")
    parser.add_argument("--allow-builtin-holdout", action="store_true")
    parser.add_argument("--out", required=True)

    args = parser.parse_args(list(argv) if argv is not None else None)
    variants = _parse_csv(args.variants) or ["V1_RULES_FSM"]
    clock_modes = _parse_csv(args.clock_modes)
    knowledge = _parse_csv(args.knowledge)

    result = run_evaluation(
        manifest_path=args.manifest,
        suite=args.suite,
        variants=variants,
        clock_modes=clock_modes,
        knowledge_regimes=knowledge,
        workers=args.workers,
        holdout_dir=args.holdout_dir,
        verify_clean_git_flag=args.verify_clean_git,
        allow_dirty=args.allow_dirty,
        randomize_order=args.randomize_order,
        separate_cache_phases=args.separate_cache_phases,
        aa_control=args.aa_control,
        pace_control=args.pace_control,
        out_dir=args.out,
        allow_builtin_holdout=args.allow_builtin_holdout,
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
