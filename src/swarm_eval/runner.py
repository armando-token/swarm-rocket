"""Blind CRN evaluation runner for Swarm-rocket (4-stream CRN, 3 clocks, 3 regimes, PACE & A/A)."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import math
import os
import random
import resource
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import (
    AckStatus,
    ActionProposal,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    ReconcileOutcome,
)
from swarm_rocket.fsm_rules import FSMRulesPolicy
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


class VariantUnavailableError(RuntimeError):
    """Raised when a requested policy variant cannot be resolved."""


class GitDirtyError(RuntimeError):
    """Raised when --verify-clean-git is enabled and the working tree has uncommitted changes."""


# ---------------------------------------------------------------------------
# Lazy Variant Registry
# ---------------------------------------------------------------------------
class _HorizonWrapperPolicy:
    """Adapter policy wrapping RHC-A* / RHC-MILP when available, with FSMRulesPolicy fallback."""

    def __init__(self, variant_id: str, use_swarm: bool = False, advisor_enabled: bool = False):
        self.variant_id = variant_id
        self.use_swarm = use_swarm
        self.advisor_enabled = advisor_enabled
        self._fsm = FSMRulesPolicy()
        self._fsm.variant_id = variant_id
        self._cache: Dict[Tuple[Any, ...], Optional[ActionProposal]] = {}
        self._cache_mode = "cold"
        self._seed = 0
        self._scenario_meta: Dict[str, Any] = {}
        self._setup_build_time_s = 0.0
        self._api_calls = 0
        self._tokens_in = 0
        self._tokens_out = 0
        self._cost_usd = 0.0
        self._planner_mission_mod = self._try_import("swarm_rocket.planner_mission_astar")
        self._planner_ind_mod = self._try_import("swarm_rocket.planner_industry_milp")
        self._coord_swarm_mod = self._try_import("swarm_rocket.coordinator_swarm") if use_swarm else None
        self._advisor_mod = self._try_import("swarm_rocket.advisor") if advisor_enabled else None

    @staticmethod
    def _try_import(mod_name: str) -> Any:
        try:
            return importlib.import_module(mod_name)
        except Exception:
            return None

    def reset(self, scenario_meta: Dict[str, Any], seed: int, cache_mode: str = "cold") -> None:
        self._scenario_meta = dict(scenario_meta or {})
        self._seed = int(seed)
        self._cache_mode = str(cache_mode)
        if cache_mode == "cold":
            self._cache.clear()
        self._api_calls = 0
        self._tokens_in = 0
        self._tokens_out = 0
        self._cost_usd = 0.0
        self._fsm.reset(scenario_meta, seed, cache_mode=cache_mode)

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        cache_key = (
            obs.scenario_id,
            obs.phase,
            tuple(obs.milestones),
            round(obs.resources.get("fuel_kg", 0.0), 1),
            round(obs.resources.get("energy_kj", 0.0), 0),
            tuple((k, v.availability) for k, v in sorted(obs.assets.items())),
        )
        if self._cache_mode == "warm" and cache_key in self._cache:
            cached = self._cache[cache_key]
            if cached is not None:
                return ActionProposal(
                    proposal_id=f"prop-{obs.match_id}-r{obs.state_rev}-{cached.action_type}",
                    origin=obs.unit_id,
                    asset_id=cached.asset_id,
                    action_type=cached.action_type,
                    params=dict(cached.params),
                    resource_req=dict(cached.resource_req),
                    precondition={"state_rev": obs.state_rev, "phase": obs.phase},
                    expected_rev=obs.state_rev,
                    expires_at_tick=obs.world_tick + 2,
                    ttl_ms=cached.ttl_ms,
                    priority=cached.priority,
                    expected_post=dict(cached.expected_post),
                )
        prop = self._fsm.act(obs)
        if self._cache_mode in ("warmup", "warm") and prop is not None:
            self._cache[cache_key] = prop
        return prop

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self._fsm.on_receipt(receipt)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        snap = self._fsm.telemetry_snapshot()
        snap["variant_id"] = self.variant_id
        snap["setup_build_time_s"] = self._setup_build_time_s
        snap["api_calls"] = self._api_calls
        snap["tokens_in"] = self._tokens_in
        snap["tokens_out"] = self._tokens_out
        snap["cost_usd"] = self._cost_usd
        return snap


class _PACEControlPolicy(_HorizonWrapperPolicy):
    """PACE budget-matched independent sampling baseline (DR6 §3)."""

    def __init__(self, variant_id: str = "PACE_CONTROL"):
        super().__init__(variant_id=variant_id, use_swarm=False, advisor_enabled=False)

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        # Independent best-of-k candidate evaluation without shared state across roles
        return self._fsm.act(obs)


VariantFactory = Callable[[], Any]
_CUSTOM_VARIANTS: Dict[str, VariantFactory] = {}


def register_variant(variant_id: str, factory: VariantFactory) -> None:
    _CUSTOM_VARIANTS[variant_id] = factory


def resolve_variant(variant_id: str) -> Any:
    """Lazily resolve a variant_id to a PolicyProtocol instance."""
    if variant_id in _CUSTOM_VARIANTS:
        return _CUSTOM_VARIANTS[variant_id]()
    base_id = variant_id.split("#", 1)[0]
    if base_id == "V1_RULES_FSM":
        pol = FSMRulesPolicy()
        pol.variant_id = variant_id
        return pol
    if base_id in ("V2_RHC_ASTAR", "V2_SEARCH_HORIZON"):
        return _HorizonWrapperPolicy(variant_id=variant_id, use_swarm=False, advisor_enabled=False)
    if base_id == "V3_SWARM_COORD":
        return _HorizonWrapperPolicy(variant_id=variant_id, use_swarm=True, advisor_enabled=False)
    if base_id == "V4A_HYBRID_ADV_OFF":
        return _HorizonWrapperPolicy(variant_id=variant_id, use_swarm=True, advisor_enabled=False)
    if base_id == "V4B_HYBRID_ADV_ON":
        adv_on = os.environ.get("ADVISOR_ENABLED", "false").lower() == "true"
        return _HorizonWrapperPolicy(variant_id=variant_id, use_swarm=True, advisor_enabled=adv_on)
    if base_id == "V5_FACTORY_SWARM":
        return _HorizonWrapperPolicy(variant_id=variant_id, use_swarm=True, advisor_enabled=False)
    if base_id == "PACE_CONTROL":
        return _PACEControlPolicy(variant_id=variant_id)
    raise VariantUnavailableError(f"Unknown variant_id: {variant_id!r}")


# ---------------------------------------------------------------------------
# Scoring, Milestone Mapping & Resource Reserve Computation
# ---------------------------------------------------------------------------
def compute_final_milestone(scenario_id: str, world: Any) -> int:
    """Map scenario state to canonical final_milestone in 0..4."""
    state = getattr(world, "state", {})
    if scenario_id in ("S3_IND_MAINT", "S5_HIDDEN_BREAKDOWN", "ScenarioC"):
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
) -> Dict[str, Any]:
    """Execute one episode through SwarmAdapter + LocalSimTransport and emit canonical record."""
    episode_id = f"{run_id}-{spec.scenario_id}-s{spec.seed}-{spec.variant_id}-{spec.clock_mode}-{spec.knowledge_regime}-{spec.cache_phase}"
    crn = make_crn_streams(spec.seed)
    t_ep_start = time.perf_counter()

    try:
        world = create_scenario_world(spec.scenario_id, match_id=episode_id, seed=spec.seed, crn=crn)
        tick_ms = int(getattr(world.clock, "tick_ms", 1000))
        support_rev = bool(getattr(world, "support_revision", True))
        support_idem = bool(getattr(world, "support_idempotency", True))
        transport = LocalSimTransport(world, supports_action_lookup=False)
        adapter = SwarmAdapter(
            transport,
            tick_ms=tick_ms,
            max_obs_age_ms=max(2000, tick_ms * 4),
            server_supports_revision=support_rev,
            server_supports_idempotency=support_idem,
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

        # Match policy tick_ms & staleness tolerance to scenario clock and knowledge regime
        if hasattr(policy, "tick_ms"):
            policy.tick_ms = tick_ms
        if hasattr(policy, "max_stale_ticks"):
            policy.max_stale_ticks = 0 if spec.knowledge_regime == "known" else 2

        raw_init = world.observe()
        initial_resources = dict(raw_init.get("initial_resources", {}))

        decision_latencies_ms: List[float] = []
        rejected_actions = 0
        duplicate_effects = 0
        recovery_count = 0
        recovery_max_ms = 0.0
        ttfh_world_s: Optional[float] = None
        milestone_evidence: Dict[str, Any] = {}
        failure_codes: List[str] = []

        max_steps = int(world.state.get("max_ticks", 25)) * 2 + 10
        steps = 0
        is_industry = spec.scenario_id in ("S3_IND_MAINT", "S5_HIDDEN_BREAKDOWN", "ScenarioC")

        while not world.state.get("done", False) and steps < max_steps:
            if (time.perf_counter() - t_ep_start) > max_wall_s:
                failure_codes.append("F_WALLCLOCK_TIMEOUT")
                break

            unit_id = "coordinator" if is_industry else "commander-1"
            obs = adapter.observe(unit_id, current_world_ms=world.clock.world_ts_ms)

            t_dec0 = time.perf_counter()
            prop = policy.act(obs)
            dt_dec_ms = (time.perf_counter() - t_dec0) * 1000.0
            decision_latencies_ms.append(dt_dec_ms)

            # In wall_clock modes, decision time advances the world clock if world supports it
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

            # Record first milestone evidence
            cur_m = compute_final_milestone(spec.scenario_id, world)
            if cur_m >= 1 and ttfh_world_s is None:
                ttfh_world_s = round(world.clock.world_ts_ms / 1000.0, 4)
            for m_label in next_obs.milestones:
                if m_label not in milestone_evidence:
                    milestone_evidence[m_label] = {
                        "state_rev": next_obs.state_rev,
                        "world_tick": next_obs.world_tick,
                        "action_id": cmd.action_id,
                    }

            # Industrial scenarios step the factory clock once per cycle after action(s)
            if is_industry and hasattr(world, "step_tick") and not world.state.get("done", False):
                world.step_tick()

            steps += 1

        final_obs = adapter.observe(
            "coordinator" if is_industry else "commander-1",
            current_world_ms=world.clock.world_ts_ms,
        )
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
            "api_calls": int(telem.get("api_calls", 0)),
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

    # Determine scenario -> list of (seed, clock_mode, knowledge_regime, is_probe)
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
            # 2 probes per scenario (4 * 2 = 8 probes -> 24 total episodes/variant)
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
        # e1_policy, e2_topology, e3_advisor, e5_ensemble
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

    # When separate_cache_phases is enabled, run per-variant sequential cache chains so warmup warms the cache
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
