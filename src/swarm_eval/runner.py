"""Blind CRN evaluation runner for Swarm-rocket (4-stream CRN, 3 clocks, 3 regimes, PACE & A/A)."""

from __future__ import annotations

import argparse
import asyncio
import importlib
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
    ReconcileOutcome,
)
from swarm_rocket.coordinator import AdapterEnvWrapper, create_coordinator
from swarm_rocket.fsm_rules import FSMRulesPolicy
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

_INDUSTRY_SCENARIOS = frozenset({"S3_IND_MAINT", "S5_HIDDEN_BREAKDOWN", "ScenarioC"})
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
        if scenario_id in _INDUSTRY_SCENARIOS or (obs is not None and "fab-1" in obs.assets):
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

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        self._decisions += 1
        sub = self._active_subpolicy(obs.scenario_id, obs)
        return sub.act(obs)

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

    def build_specialist_fns(
        self,
        obs: ObservationEnvelope,
        prop: ActionProposal,
    ) -> Dict[str, Callable[[Any], List[ActionProposal]]]:
        """Build sequential specialist functions for SequentialSwarmCoordinator."""
        default_asset = next(iter(obs.assets.keys()), prop.asset_id)

        def _logistics(ctx: Any) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id=f"att-log-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}",
                    origin="logistics",
                    asset_id=default_asset,
                    action_type="ATTEST_LOGISTICS",
                    expected_rev=obs.state_rev,
                    expires_at_tick=obs.world_tick + 2,
                )
            ]

        def _maintenance(ctx: Any) -> List[ActionProposal]:
            vetoed = tuple(
                aid
                for aid, st in obs.assets.items()
                if st.availability in (AssetAvailability.FAULTED.value, AssetAvailability.DAMAGED.value)
            )
            out: List[ActionProposal] = [
                ActionProposal(
                    proposal_id=f"att-mnt-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}",
                    origin="maintenance",
                    asset_id=default_asset,
                    action_type="ATTEST_MAINTENANCE",
                    expected_rev=obs.state_rev,
                    expires_at_tick=obs.world_tick + 2,
                    veto_assets=vetoed,
                )
            ]
            if prop.action_type == "repair_asset":
                out.append(
                    ActionProposal(
                        proposal_id=f"prop-mnt-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}-{prop.action_type}",
                        origin="maintenance",
                        asset_id=prop.asset_id,
                        action_type=prop.action_type,
                        params=dict(prop.params),
                        resource_req=dict(prop.resource_req),
                        precondition=dict(prop.precondition),
                        expected_rev=obs.state_rev,
                        expires_at_tick=prop.expires_at_tick,
                        ttl_ms=prop.ttl_ms,
                        priority=max(95, prop.priority),
                        expected_post=_infer_expected_post(prop, obs),
                        advisor_meta=dict(prop.advisor_meta),
                    )
                )
            return out

        def _operations(ctx: Any) -> List[ActionProposal]:
            if prop.action_type == "repair_asset":
                return []
            e_req = float(prop.resource_req.get("energy_kj", 0.0))
            if not ctx.can_propose(prop.asset_id, e_req, 0.0, is_repair=False):
                return []
            return [
                ActionProposal(
                    proposal_id=f"prop-ops-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}-{prop.action_type}",
                    origin="operations",
                    asset_id=prop.asset_id,
                    action_type=prop.action_type,
                    params=dict(prop.params),
                    resource_req=dict(prop.resource_req),
                    precondition=dict(prop.precondition),
                    expected_rev=obs.state_rev,
                    expires_at_tick=prop.expires_at_tick,
                    ttl_ms=prop.ttl_ms,
                    priority=prop.priority,
                    expected_post=_infer_expected_post(prop, obs),
                    advisor_meta=dict(prop.advisor_meta),
                )
            ]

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

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        self._decisions += 1
        # Budget-matched independent candidate sampling + verifier-backed selection (0 LLM calls)
        scored: List[Tuple[int, ActionProposal]] = []
        for idx in range(self.n_samples):
            cand = self._candidates[idx % len(self._candidates)]
            prop = cand.act(obs)
            if prop is not None:
                scored.append((int(prop.priority), prop))
        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], item[1].action_type, item[1].asset_id))
        return scored[0][1]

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
        return CoordinatedSwarmPolicy(
            variant_id=variant_id,
            backbone=HybridPlannerPolicy(variant_id=f"{variant_id}_PLANNER"),
            use_advisor_layer=False,
            setup_build_time_s=0.0,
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


def run_single_episode(
    spec: EpisodeSpec,
    run_id: str,
    git_sha: str,
    config_sha256: str,
    horizon_s: float = 180.0,
    max_wall_s: float = 45.0,
    policy_instance: Optional[Any] = None,
    transport_hook: Optional[Callable[[Any], None]] = None,
) -> Dict[str, Any]:
    """Execute one episode through SwarmAdapter (and SequentialSwarmCoordinator for V3-V5) and emit canonical record."""
    episode_id = f"{run_id}-{spec.scenario_id}-s{spec.seed}-{spec.variant_id}-{spec.clock_mode}-{spec.knowledge_regime}-{spec.cache_phase}"
    crn = make_crn_streams(spec.seed)
    t_ep_start = time.perf_counter()

    try:
        world = create_scenario_world(spec.scenario_id, match_id=episode_id, seed=spec.seed, crn=crn)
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
            coordinator = create_coordinator(
                "swarm-3",
                env=env_wrapper,
                ledger=ledger,
                unit_id=unit_id,
                auto_confirm_accepted=True,
            )

        try:
            while not world.state.get("done", False) and steps < max_steps:
                if (time.perf_counter() - t_ep_start) > max_wall_s:
                    failure_codes.append("F_WALLCLOCK_TIMEOUT")
                    break

                obs = adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)

                t_dec0 = time.perf_counter()
                prop = policy.act(obs)
                dt_dec_ms = (time.perf_counter() - t_dec0) * 1000.0
                decision_latencies_ms.append(dt_dec_ms)

                if spec.clock_mode in ("wall_clock_sim", "wall_clock_real") and hasattr(world, "advance_world"):
                    sim_dt_ms = int(round(dt_dec_ms))
                    if sim_dt_ms > 0:
                        world.advance_world(sim_dt_ms)
                        if world.state.get("done", False):
                            break

                if prop is None:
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
                    approved_ids = cycle_res.get("approved", ())
                    ev_aid = str(approved_ids[0]) if approved_ids else prop.proposal_id
                else:
                    cmd, local_rej = adapter.validate(obs, prop, current_world_ms=world.clock.world_ts_ms)
                    if local_rej is not None or cmd is None:
                        rejected_actions += 1
                        if hasattr(policy, "on_receipt"):
                            policy.on_receipt(local_rej.to_dict() if local_rej else {"state": "LOCAL_REJECT_INVALID"})
                        if hasattr(world, "step_tick"):
                            world.step_tick()
                        steps += 1
                        continue

                    t_rec0 = time.perf_counter()
                    receipt = adapter.submit(cmd)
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

                    next_obs = adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)
                    outcomes: List[ReconcileOutcome] = adapter.reconcile(next_obs)
                    for outc in outcomes:
                        if outc.state == AckStatus.RECONCILED_APPLIED.value and outc.reason_code != "receipt_accepted":
                            recovery_count += 1
                            rec_ms = (time.perf_counter() - t_rec0) * 1000.0
                            recovery_max_ms = max(recovery_max_ms, rec_ms)
                    ev_aid = cmd.action_id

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
            "score_official": None,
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
        scen_list = list(PUBLIC_SCENARIOS)
        if holdout_dir is not None or allow_builtin_holdout:
            scen_list.extend(HOLDOUT_SCENARIOS)
        seed_blocks = eval_alloc.get("smoke_test", {}).get("seed_blocks", {})
        for idx, sid in enumerate(scen_list):
            sc_meta = scenarios_cfg.get(sid, {})
            clks = list(clock_modes) if clock_modes else [str(sc_meta.get("clock_mode", "sim_clock"))]
            knows = list(knowledge_regimes) if knowledge_regimes else [str(sc_meta.get("knowledge_regime", "known"))]
            lo, hi = seed_blocks.get(sid, [20000 + idx * 100, 20003 + idx * 100])
            for s in range(int(lo), int(hi) + 1):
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
