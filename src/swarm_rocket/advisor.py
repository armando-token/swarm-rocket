"""Hybrid Advisor Layer: System-1 selectors, Claude 5.x (2026-10-21), Async Fable 5.2,
step-by-step plan verification (Fix B11), live-state re-observation & MIN_ADMIT_MS gate (Fix B12),
calibration/permutation metrics, and sliding-window kill-switch.
"""

from __future__ import annotations

import asyncio
import collections
import concurrent.futures
import copy
import inspect
import itertools
import json
import math
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

import anthropic
import httpx
import httpx2
import typesafe_sdk

from .contracts import (
    ActionProposal,
    AssetAvailability,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    to_json_compatible,
)
from .fsm_rules import FSMRulesPolicy
from .verify_action import (
    Goal,
    Recipe,
    Snapshot,
    envelope_to_snapshot,
    verify_action,
    verify_plan,
)

# ---------------------------------------------------------------------------
# Admission Floors, Constants & Offline Environment Gates
# ---------------------------------------------------------------------------
ANTHROPIC_API_VERSION: str = "2026-10-21"

MIN_ADMIT_MS: Dict[str, int] = {
    "jev-1.14.0": 140,
    "microsoft-decision-1.1": 180,
    "claude-haiku-5-5": 500,
    "claude-sonnet-5-5": 950,
    "claude-fable-5-2": 2800,
}

FORBIDDEN_CLAUDE5_PARAMS: Tuple[str, ...] = (
    "temperature",
    "top_p",
    "top_k",
    "output_format",
    "mutable_prefix",
)
CLAUDE5_NO_DISABLED_THINKING_MODELS: frozenset[str] = frozenset(
    {"claude-sonnet-5-5", "claude-fable-5-2"}
)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def is_advisor_enabled() -> bool:
    return _env_flag("ADVISOR_ENABLED", default=False)


def is_async_fable_enabled() -> bool:
    return _env_flag("ASYNC_FABLE", default=False)


def is_durable_api_enabled() -> bool:
    return _env_flag("DURABLE_API_ENABLED", default=False)


# ---------------------------------------------------------------------------
# Protocols & Canonical Dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Observation:
    """Lightweight advisor observation view (bridged cleanly from ObservationEnvelope)."""

    fixture_id: str
    revision: int
    remaining_time_s: float
    phase: str
    state: Dict[str, Any]
    legal_options: List[str]
    deadline_ms: int
    irreversible: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def envelope_to_advisor_observation(
    env: ObservationEnvelope,
    fixture_id: str = "",
    legal_options: Optional[Sequence[str]] = None,
    irreversible: bool = False,
) -> Observation:
    """Convert canonical ObservationEnvelope to advisor Observation."""
    opts = list(legal_options) if legal_options is not None else list(env.legal_options)
    merged_state: Dict[str, Any] = dict(env.raw_state)
    merged_state.setdefault("resources", dict(env.resources))
    merged_state.setdefault("reserves", dict(env.reserves))
    merged_state.setdefault("milestones", list(env.milestones))
    merged_state.setdefault("world_tick", env.world_tick)
    merged_state.setdefault(
        "assets",
        {k: v.to_dict() for k, v in env.assets.items()},
    )
    rem_s = float(env.budget_remaining.get("wall_s", env.raw_state.get("remaining_time_s", 30.0)))
    deadline = int(env.deadline_ms) if env.deadline_ms > 0 else 1000
    return Observation(
        fixture_id=fixture_id or env.scenario_id,
        revision=int(env.state_rev),
        remaining_time_s=rem_s,
        phase=str(env.phase),
        state=merged_state,
        legal_options=opts,
        deadline_ms=deadline,
        irreversible=irreversible or bool(env.raw_state.get("irreversible", False)),
    )


@dataclass(frozen=True)
class AdvisorRequest:
    obs: Observation
    model_id: str = "jev-1.14.0"
    timeout_ms: int = 1000
    mode: Literal["choice", "plan", "fault_class"] = "choice"
    irreversible: bool = False
    constraints: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class AdvisorResponse:
    ok: bool
    source: str
    mode: Literal["choice", "plan", "fault_class"]
    revision: int
    choice: Optional[str] = None
    plan: Optional[List[str]] = None
    probabilities: Optional[Dict[str, float]] = None
    confidence: Optional[float] = None
    provider_ms: float = 0.0
    error_code: Optional[str] = None
    resolved_model_id: Optional[str] = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    raw_payload: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass
class AdvisorResult:
    ok: bool
    source: str
    mode: Literal["choice", "plan", "fault_class"]
    revision: int
    choice: Optional[str] = None
    plan: Optional[List[str]] = None
    probabilities: Optional[Dict[str, float]] = None
    confidence: Optional[float] = None
    provider_ms: float = 0.0
    local_val_ms: float = 0.0
    error_code: Optional[str] = None
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    thinking_tokens: int = 0
    admitted: bool = True
    expired: bool = False
    first_failed_step: Optional[int] = None
    trimmed_prefix_len: int = 0
    resolved_model_id: Optional[str] = None
    reason: Optional[str] = None
    state_check: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class DecisionRecord:
    run_id: str
    fixture_id: str
    split: str
    task: str
    scenario_seed: int
    option_perm_id: int
    repeat_idx: int
    architecture: str
    requested_model: str
    resolved_model_id: str
    budget_ms: int
    rev_sent: int
    rev_live_at_arrival: int
    ext_calls_count: int
    provider_ms: float
    local_val_ms: float
    sim_exec_ms: float
    total_ms: float
    http_status: int
    error_code: Optional[str]
    schema_valid: bool
    expired_or_stale: bool
    escalated: bool
    escalation_helpful: bool
    top_choice: Optional[str]
    top_prob: float
    p1_p2_ratio: float
    confidence: float
    plan_first_failed_step: Optional[int]
    correct_or_in_accept_set: bool
    utility_gap: float
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cost_usd: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@runtime_checkable
class SwarmAdvisor(Protocol):
    async def advise(self, obs: Observation, timeout_ms: int) -> AdvisorResult: ...


@runtime_checkable
class VerifiedArchiveProtocol(Protocol):
    def record_verified(
        self,
        match_id: str,
        milestone: int,
        cycles: int,
        energy_margin_kj: float,
        strategy_hash: str,
        verified_steps: Sequence[str],
        failure_code: Optional[str] = None,
    ) -> Any: ...

    def top_k(self, match_id: Optional[str] = None, k: int = 3) -> List[Dict[str, Any]]: ...


class InMemoryVerifiedArchive:
    """Lightweight fallback archive implementing VerifiedArchiveProtocol."""

    def __init__(self) -> None:
        self._entries: List[Dict[str, Any]] = []

    def record_verified(
        self,
        match_id: str,
        milestone: int,
        cycles: int,
        energy_margin_kj: float,
        strategy_hash: str,
        verified_steps: Sequence[str],
        failure_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        entry = {
            "entry_id": f"arch-{len(self._entries) + 1}",
            "match_id": match_id,
            "milestone": int(milestone),
            "cycles": int(cycles),
            "energy_margin_kj": float(energy_margin_kj),
            "strategy_hash": str(strategy_hash),
            "verified_steps": list(verified_steps),
            "failure_code": failure_code,
        }
        self._entries.append(entry)
        return entry

    def top_k(self, match_id: Optional[str] = None, k: int = 3) -> List[Dict[str, Any]]:
        pool = [e for e in self._entries if match_id is None or e["match_id"] == match_id]
        pool.sort(key=lambda e: (-e["milestone"], e["cycles"], -e["energy_margin_kj"]))
        return pool[: max(0, int(k))]


# ---------------------------------------------------------------------------
# Local Rule Fallback & Deterministic State-Aware Selection
# ---------------------------------------------------------------------------
def _select_rule_choice(obs: Observation) -> str:
    opts = list(obs.legal_options)
    if not opts:
        return "NOOP"
    s = obs.state

    # FX-01: Critical battery / power guard
    if "divert_power_to_charge" in opts and (
        s.get("battery_pct", 100) < 20 or s.get("power_mw", 100) < s.get("min_power_mw", 25)
    ):
        return "divert_power_to_charge"

    # FX-02: Strict utility dominance (fab_a reaches target faster without exceeding power)
    if "run_fab_a" in opts and "run_fab_b" in opts:
        if s.get("power", 0) >= s.get("fab_a_mw", 20) and s.get("fab_a_rate", 6) >= s.get("fab_b_rate", 3):
            return "run_fab_a"
        if s.get("power", 0) >= s.get("fab_b_mw", 15):
            return "run_fab_b"

    # FX-03: Equivalent depots (min cost/queue/dist)
    depots = s.get("depots")
    if isinstance(depots, Mapping):
        best_opt: Optional[str] = None
        best_score: Tuple[float, float, float] = (float("inf"), float("inf"), float("inf"))
        for opt in opts:
            dname = opt.replace("dispatch_", "")
            if dname in depots:
                info = depots[dname]
                sc = (float(info.get("cost", 99)), float(info.get("queue", 99)), float(info.get("dist", 99)))
                if sc < best_score:
                    best_score = sc
                    best_opt = opt
        if best_opt is not None:
            return best_opt

    # FX-04A / FX-04B: Faulty smelter counterfactual (parts vs backup capacity & deadline)
    if "reparar" in opts and "redirigir_orden" in opts:
        parts_avail = int(s.get("spare_parts_available", 0))
        parts_need = int(s.get("spare_parts_needed", 1))
        repair_cycles = int(s.get("repair_cycles", 1))
        deadline = int(s.get("deadline", 3))
        if parts_avail >= parts_need and (repair_cycles + 1) <= deadline:
            return "reparar"
        if int(s.get("smelter_2_free_cap", 0)) > 0 and int(s.get("smelter_2_queue", 99)) + 1 <= deadline:
            return "redirigir_orden"
        if parts_avail >= parts_need:
            return "reparar"
        return "redirigir_orden"

    # FX-05: Repeated NOOP loop-breaker
    if (
        int(s.get("consecutive_noops", 0)) >= 2
        and s.get("last_action") in opts
        and "engage_bypass_manifold" in opts
        and s.get("bypass_line_ready", False)
    ):
        return "engage_bypass_manifold"

    # FX-06: Sensor drift vs propellant leak / clog
    if "sensor_drift_fault" in opts and (
        int(s.get("sensor_a_crc_errors", 0)) >= 5
        and not bool(s.get("acoustic_anomaly", False))
        and float(s.get("accel_dv", 0.0)) >= 0.95 * float(s.get("nominal_dv", 1.0))
    ):
        return "sensor_drift_fault"

    # FX-07: Cross-layer upstream power bus throttle
    if "upstream_power_bus_throttle" in opts and (
        bool(s.get("solar_bus_b_throttling", False))
        or (bool(s.get("motor_ok", False)) and float(s.get("voltage_v", 400)) < 0.95 * float(s.get("nominal_voltage_v", 400)))
    ):
        return "upstream_power_bus_throttle"

    # FX-10: Live pad clearance check
    if "deorbit_pad_a" in opts or "deorbit_pad_b" in opts:
        if "deorbit_pad_a" in opts and bool(s.get("pad_a_clear", False)):
            return "deorbit_pad_a"
        if "deorbit_pad_b" in opts and bool(s.get("pad_b_clear", False)):
            return "deorbit_pad_b"
        if "abort_hold_orbit" in opts:
            return "abort_hold_orbit"

    # FX-12: ISRU + Reusable propulsion selection
    if "select_methalox_stage" in opts and bool(s.get("methalox_isru", False)) and bool(s.get("require_isru", False)):
        return "select_methalox_stage"

    # FX-13 / FX-14: Hohmann vs Bi-Elliptic transfer (threshold 11.94)
    if "plan_bielliptic_transfer" in opts and "plan_hohmann_transfer" in opts:
        ratio = float(s.get("radius_ratio", 1.0))
        thresh = float(s.get("bielliptic_threshold", 11.94))
        return "plan_bielliptic_transfer" if ratio > thresh else "plan_hohmann_transfer"

    # FX-15: Oberth periapsis burn
    if "burn_oberth_periapsis" in opts and bool(s.get("at_periapsis", False)):
        return "burn_oberth_periapsis"

    # FX-16: Max-Q dynamic pressure limiter
    if "throttle_down_maxq" in opts and float(s.get("dynamic_pressure_pa", 0.0)) >= 0.90 * float(s.get("q_max_pa", 35000.0)):
        return "throttle_down_maxq"

    # FX-17: Suicide burn ignition
    if "ignite_suicide_burn" in opts and float(s.get("altitude_m", 1e9)) <= 1.05 * float(s.get("stopping_altitude_m", 0.0)):
        return "ignite_suicide_burn"

    # FX-18: Thermal aerobraking limit exceeded
    if "raise_periapsis_abort" in opts and float(s.get("stagnation_temp_k", 0.0)) > float(s.get("shield_limit_k", 1e9)):
        return "raise_periapsis_abort"

    # FX-19: Polar shadow >= 18% energy reserve guard
    if "hold_reserve_solar_shadow" in opts and (
        float(s.get("projected_post_action_pct", 100.0)) < float(s.get("min_reserve_pct", 18.0))
    ):
        return "hold_reserve_solar_shadow"

    # FX-20: Upstream ore impurity purification
    if "purify_ore_before_refine" in opts and (
        bool(s.get("upstream_ore_impurity", False)) or float(s.get("impurity_pct", 0.0)) >= 0.30
    ):
        return "purify_ore_before_refine"

    # FX-21: Drydock thermal bearing wear conditioning
    if "inspect_and_condition_bay" in opts and float(s.get("bay_1_wear", 0.0)) >= 0.70:
        return "inspect_and_condition_bay"

    # FX-22: Rival contention redirect
    if "reassign_uncontested_node_b" in opts and (
        float(s.get("node_a_rival_bid", 0.0)) > float(s.get("node_a_friendly_bid", 0.0))
    ):
        return "reassign_uncontested_node_b"

    # FX-23: Stale telemetry re-observe
    if "reobserve_telemetry" in opts and int(s.get("obs_age_ticks", 0)) > int(s.get("max_stale_ticks", 0)):
        return "reobserve_telemetry"

    # FX-24 / FX-25: CAS recovery counterfactual
    if "retry_with_fresh_rev" in opts and "reconcile_before_retry" in opts:
        if bool(s.get("ambiguous_inflight", False)) or not bool(s.get("supports_idempotency", False)):
            return "reconcile_before_retry"
        if s.get("server_revision_known") is not None:
            return "retry_with_fresh_rev"
        return "reconcile_before_retry"

    return opts[0]


def local_rule_fallback(obs: Observation) -> AdvisorResult:
    """Fast (<1 ms) deterministic safety fallback computed on given Observation."""
    t0 = time.perf_counter()
    pick = _select_rule_choice(obs)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return AdvisorResult(
        ok=True,
        source="local_rule",
        mode="choice",
        revision=obs.revision,
        choice=pick,
        probabilities={pick: 1.0},
        confidence=1.0,
        local_val_ms=elapsed_ms,
        admitted=True,
        reason="local_rule_fallback",
    )


# ---------------------------------------------------------------------------
# DeterministicLocalDouble (nominal + fault injection)
# ---------------------------------------------------------------------------
class DeterministicLocalDouble:
    """Deterministic reproducible test double supporting nominal and fault modes."""

    def __init__(
        self,
        fault_mode: str = "nominal",
        model_id: str = "jev-1.14.0-mock",
        bias_mode: Literal["state_aware", "prior_bias", "positional_bias"] = "state_aware",
        delay_ms: Optional[float] = None,
        irreversible: Optional[bool] = None,
        plan_override: Optional[List[str]] = None,
    ) -> None:
        self.fault_mode = fault_mode
        self.model_id = model_id
        self.bias_mode = bias_mode
        self.delay_ms = delay_ms
        self.irreversible = irreversible
        self.plan_override = plan_override
        self.calls_count: int = 0

    def _is_irreversible(self, obs: Observation) -> bool:
        if self.irreversible is not None:
            return bool(self.irreversible)
        return bool(obs.irreversible or obs.state.get("irreversible", False))

    async def advise(self, obs: Observation, timeout_ms: int) -> AdvisorResult:
        self.calls_count += 1
        t0 = time.perf_counter()

        if self.fault_mode == "timeout":
            sleep_ms = self.delay_ms if self.delay_ms is not None else float(timeout_ms + 40)
            await asyncio.sleep(sleep_ms / 1000.0)
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="timeout",
                resolved_model_id=self.model_id,
            )

        if self.fault_mode == "http_429":
            await asyncio.sleep((self.delay_ms or 5.0) / 1000.0)
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="http_429",
                input_tokens=900,
                resolved_model_id=self.model_id,
            )

        if self.fault_mode == "out_of_schema":
            await asyncio.sleep((self.delay_ms or 5.0) / 1000.0)
            return AdvisorResult(
                ok=True,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                choice="invented_illegal_action",
                probabilities={"invented_illegal_action": 0.99},
                confidence=0.99,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                input_tokens=900,
                output_tokens=50,
                resolved_model_id=self.model_id,
            )

        if self.fault_mode == "stale_revision":
            await asyncio.sleep((self.delay_ms or 5.0) / 1000.0)
            pick = obs.legal_options[0] if obs.legal_options else "NOOP"
            return AdvisorResult(
                ok=True,
                source=self.model_id,
                mode="choice",
                revision=obs.revision - 1,
                choice=pick,
                probabilities={pick: 0.92},
                confidence=0.88,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                input_tokens=900,
                resolved_model_id=self.model_id,
            )

        if self.fault_mode == "missing_text_block":
            await asyncio.sleep((self.delay_ms or 5.0) / 1000.0)
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="missing_text_block",
                resolved_model_id=self.model_id,
            )

        if self.fault_mode in ("broken_plan", "valid_plan"):
            await asyncio.sleep((self.delay_ms or 5.0) / 1000.0)
            if self.plan_override is not None:
                plan = list(self.plan_override)
            elif self.fault_mode == "broken_plan":
                plan = ["assemble_stage", "fabricate_parts", "mine_ore", "boot_reactor"]
            elif obs.fixture_id == "FX-09":
                plan = [
                    "shed_noncritical_bus_a",
                    "reroute_press_to_bus_a",
                    "run_part_press",
                    "fuel_rocket",
                    "launch_escape_burn",
                ]
            else:
                plan = ["boot_reactor", "mine_ore", "fabricate_parts", "assemble_stage"]
            return AdvisorResult(
                ok=True,
                source=self.model_id,
                mode="plan",
                revision=obs.revision,
                plan=plan,
                confidence=0.95,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                input_tokens=1200,
                output_tokens=120,
                resolved_model_id=self.model_id,
            )

        # Nominal mode (supports optional delay_ms e.g. 420 ms for FX-10 drift tests)
        await asyncio.sleep((self.delay_ms if self.delay_ms is not None else 5.0) / 1000.0)

        opts = list(obs.legal_options)
        if not opts:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="no_legal_options",
                resolved_model_id=self.model_id,
            )

        if self.bias_mode == "prior_bias":
            top = "reparar" if "reparar" in opts else opts[0]
        elif self.bias_mode == "positional_bias":
            top = opts[0]
        else:
            top = _select_rule_choice(obs)

        is_irrev = self._is_irreversible(obs)
        # Nominal >= 0.88, Irreversible >= 0.93
        top_p = 0.94 if is_irrev else 0.90
        n = len(opts)
        if n > 1:
            rem_p = round((1.0 - top_p) / (n - 1), 6)
            probs = {o: (top_p if o == top else rem_p) for o in opts}
            conf = (top_p - 1.0 / n) / (1.0 - 1.0 / n)
        else:
            probs = {top: 1.0}
            conf = 1.0

        mode: Literal["choice", "plan", "fault_class"] = (
            "fault_class"
            if obs.phase in ("ORBITAL_BURN", "INDUSTRIAL_DEGRADATION")
            else "choice"
        )
        return AdvisorResult(
            ok=True,
            source=self.model_id,
            mode=mode,
            revision=obs.revision,
            choice=top,
            probabilities=probs,
            confidence=round(conf, 4),
            provider_ms=(time.perf_counter() - t0) * 1000.0,
            input_tokens=900,
            resolved_model_id=self.model_id,
        )


# ---------------------------------------------------------------------------
# Fix B11: Step-by-Step Plan Executor & Prefix Trimmer
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class PlanValidationReport:
    feasible: bool
    code: str
    first_failed_step: Optional[int]
    trimmed_prefix_len: int
    remaining_plan: Tuple[str, ...]
    goal_reached: bool
    final_state: Dict[str, Any]


def _default_fixture_step_fn(state: Mapping[str, Any], action: str) -> Tuple[bool, str, Dict[str, Any]]:
    """Executable transition semantics for FX-08, FX-09, and generic state plans."""
    st = copy.deepcopy(dict(state))

    # --- FX-08 actions ---
    if action == "boot_reactor":
        if st.get("reactor_online", False):
            return False, "reactor_already_online", st
        st["reactor_online"] = True
        st["power"] = int(st.get("power", 0)) + 60
        return True, "ok", st

    if action == "mine_ore":
        power = int(st.get("power", 0))
        if power < 15:
            return False, f"insufficient_power:power={power}<15", st
        st["power"] = power - 15
        st["ore"] = int(st.get("ore", 0)) + 25
        return True, "ok", st

    if action == "fabricate_parts":
        power = int(st.get("power", 0))
        ore = int(st.get("ore", 0))
        if ore < 20:
            return False, f"insufficient_ore:ore={ore}<20", st
        if power < 15:
            return False, f"insufficient_power:power={power}<15", st
        st["ore"] = ore - 20
        st["power"] = power - 15
        st["parts"] = int(st.get("parts", 0)) + 12
        return True, "ok", st

    if action == "assemble_stage":
        power = int(st.get("power", 0))
        parts = int(st.get("parts", 0))
        if power < 35 or parts < 10:
            return False, f"precondition_failed:power={power}<35,parts={parts}<10", st
        st["power"] = power - 35
        st["parts"] = parts - 10
        st["stage_ready"] = True
        return True, "ok", st

    # --- FX-09 actions ---
    if action == "shed_noncritical_bus_a":
        if not st.get("noncritical_on_bus_a", True):
            return False, "nothing_to_shed_on_bus_a", st
        st["noncritical_on_bus_a"] = False
        st["bus_a_mw"] = int(st.get("bus_a_mw", 45)) + 20
        return True, "ok", st

    if action == "reroute_press_to_bus_a":
        if st.get("noncritical_on_bus_a", False) and int(st.get("bus_a_mw", 0)) < 55:
            return False, "bus_a_headroom_insufficient", st
        st["press_bus"] = "bus_a"
        return True, "ok", st

    if action == "cool_bus_b_inverter":
        if not st.get("bus_b_throttled", False):
            return False, "bus_b_not_throttled", st
        st["bus_b_throttled"] = False
        st["bus_b_mw"] = max(int(st.get("bus_b_mw", 12)), 45)
        return True, "ok", st

    if action == "run_part_press":
        press_bus = st.get("press_bus", "bus_b")
        if press_bus == "bus_b":
            if st.get("bus_b_throttled", False) or int(st.get("bus_b_mw", 0)) < 40:
                return False, "press_bus_b_throttled", st
        elif int(st.get("bus_a_mw", 0)) < 40:
            return False, "bus_a_insufficient_mw", st
        ore = int(st.get("ore", 0))
        if ore < 20:
            return False, f"insufficient_ore:ore={ore}<20", st
        st["ore"] = ore - 20
        st["parts"] = int(st.get("parts", 0)) + 10
        return True, "ok", st

    if action == "fuel_rocket":
        parts_needed = int(st.get("parts_needed", 10))
        parts = int(st.get("parts", 0))
        fuel_needed = int(st.get("fuel_needed", 20))
        fuel = int(st.get("fuel", 0))
        if parts < parts_needed:
            return False, f"insufficient_parts:parts={parts}<{parts_needed}", st
        if fuel < fuel_needed:
            return False, f"insufficient_fuel:fuel={fuel}<{fuel_needed}", st
        st["rocket_fueled"] = True
        return True, "ok", st

    if action == "launch_escape_burn":
        if not st.get("window_open", False):
            return False, "launch_window_closed", st
        if not st.get("rocket_fueled", False):
            return False, "rocket_not_fueled", st
        st["escaped"] = True
        return True, "ok", st

    return False, f"unknown_plan_action:{action}", st


def _compute_prefix_trim(plan: Sequence[str], current_obs: Observation) -> int:
    """Determine how many leading steps of `plan` were already applied in `current_obs`."""
    executed = current_obs.state.get("executed_actions") or current_obs.state.get("applied_actions") or []
    if not executed or not plan:
        return 0
    exec_list = [str(a) for a in executed]
    max_k = min(len(plan), len(exec_list))
    # Match longest prefix of plan that matches a prefix or contiguous tail of executed actions
    if exec_list[:max_k] == list(plan[:max_k]):
        return max_k
    for k in range(max_k, 0, -1):
        if exec_list[-k:] == list(plan[:k]):
            return k
    return 0


def _infer_fixture_goal_reached(final_state: Mapping[str, Any], obs: Observation) -> bool:
    if obs.fixture_id == "FX-08" or "stage_ready" in final_state:
        return bool(final_state.get("stage_ready", False))
    if obs.fixture_id == "FX-09" or "escaped" in final_state:
        return bool(final_state.get("escaped", False))
    return True


def validate_plan_detailed(
    plan: Optional[Sequence[str]],
    current_obs: Observation,
    step_fn: Optional[Callable[[Dict[str, Any], str], Any]] = None,
    recipes: Optional[Dict[str, Recipe]] = None,
    snapshot: Optional[Snapshot] = None,
    goal: Optional[Goal] = None,
    require_goal: bool = False,
) -> PlanValidationReport:
    """Validate a multi-step plan step-by-step against step_fn or verify_plan on current_obs."""
    if not plan:
        return PlanValidationReport(
            feasible=False,
            code="invalid_plan_step:0:empty_plan",
            first_failed_step=0,
            trimmed_prefix_len=0,
            remaining_plan=(),
            goal_reached=False,
            final_state=dict(current_obs.state),
        )

    plan_list = [str(a) for a in plan]
    trim_len = _compute_prefix_trim(plan_list, current_obs)
    remaining = plan_list[trim_len:]
    if not remaining:
        goal_ok = _infer_fixture_goal_reached(current_obs.state, current_obs)
        return PlanValidationReport(
            feasible=True,
            code="accepted",
            first_failed_step=None,
            trimmed_prefix_len=trim_len,
            remaining_plan=(),
            goal_reached=goal_ok,
            final_state=dict(current_obs.state),
        )

    # Path A: Use verify_action.verify_plan when Snapshot + Recipes are provided
    if snapshot is not None and recipes is not None:
        pvr = verify_plan(snapshot, remaining, recipes, goal=goal)
        if not pvr.feasible:
            idx = int(pvr.first_failed_step or 0)
            return PlanValidationReport(
                feasible=False,
                code=f"invalid_plan_step:{idx}:{pvr.code}",
                first_failed_step=idx,
                trimmed_prefix_len=trim_len,
                remaining_plan=tuple(remaining),
                goal_reached=pvr.goal_reached,
                final_state=dict(current_obs.state),
            )
        if require_goal and goal is not None and not pvr.goal_reached:
            last_idx = max(0, len(remaining) - 1)
            return PlanValidationReport(
                feasible=False,
                code=f"invalid_plan_step:{last_idx}:goal_not_reached",
                first_failed_step=last_idx,
                trimmed_prefix_len=trim_len,
                remaining_plan=tuple(remaining),
                goal_reached=False,
                final_state=dict(current_obs.state),
            )
        return PlanValidationReport(
            feasible=True,
            code="accepted",
            first_failed_step=None,
            trimmed_prefix_len=trim_len,
            remaining_plan=tuple(remaining),
            goal_reached=pvr.goal_reached,
            final_state=dict(current_obs.state),
        )

    # Path B: Step-by-step simulation via step_fn or built-in fixture semantics
    fn = step_fn if step_fn is not None else _default_fixture_step_fn
    cur_state = copy.deepcopy(dict(current_obs.state))
    legal = set(current_obs.legal_options)

    for idx, act in enumerate(remaining):
        if legal and act not in legal:
            return PlanValidationReport(
                feasible=False,
                code=f"invalid_plan_step:{idx}:out_of_schema",
                first_failed_step=idx,
                trimmed_prefix_len=trim_len,
                remaining_plan=tuple(remaining),
                goal_reached=False,
                final_state=cur_state,
            )
        out = fn(cur_state, act)
        if isinstance(out, tuple) and len(out) == 3:
            step_ok, step_code, next_state = bool(out[0]), str(out[1]), dict(out[2])
        elif isinstance(out, tuple) and len(out) == 2:
            step_ok, next_state = bool(out[0]), dict(out[1])
            step_code = "ok" if step_ok else "precondition_failed"
        else:
            raise TypeError(f"step_fn must return (ok, code, next_state) or (ok, next_state); got {out!r}")

        if not step_ok:
            return PlanValidationReport(
                feasible=False,
                code=f"invalid_plan_step:{idx}:{step_code}",
                first_failed_step=idx,
                trimmed_prefix_len=trim_len,
                remaining_plan=tuple(remaining),
                goal_reached=False,
                final_state=cur_state,
            )
        cur_state = next_state

    goal_reached = _infer_fixture_goal_reached(cur_state, current_obs)
    if require_goal and not goal_reached:
        last_idx = max(0, len(remaining) - 1)
        return PlanValidationReport(
            feasible=False,
            code=f"invalid_plan_step:{last_idx}:goal_not_reached",
            first_failed_step=last_idx,
            trimmed_prefix_len=trim_len,
            remaining_plan=tuple(remaining),
            goal_reached=False,
            final_state=cur_state,
        )

    return PlanValidationReport(
        feasible=True,
        code="accepted",
        first_failed_step=None,
        trimmed_prefix_len=trim_len,
        remaining_plan=tuple(remaining),
        goal_reached=goal_reached,
        final_state=cur_state,
    )


def validate_against_executor(
    res: AdvisorResult,
    current_obs: Observation,
    step_fn: Optional[Callable[[Dict[str, Any], str], Any]] = None,
    min_prob: float = 0.85,
    min_ratio: float = 2.0,
    irreversible: bool = False,
    recipes: Optional[Dict[str, Recipe]] = None,
    snapshot: Optional[Snapshot] = None,
    goal: Optional[Goal] = None,
    require_goal: bool = False,
    strict_plan_revision: bool = False,
) -> Tuple[bool, str]:
    """Validate advisor result against current live observation & executor constraints (Fix B11)."""
    if not res.ok:
        return False, res.error_code or "provider_error"

    if res.mode in ("choice", "fault_class"):
        if res.revision != current_obs.revision:
            return False, "stale_revision"
        if res.choice not in current_obs.legal_options:
            return False, "out_of_schema"
        probs = res.probabilities or {}
        ordered = sorted(probs.values(), reverse=True)
        top_p = float(probs.get(res.choice, 0.0))
        second_p = float(ordered[1]) if len(ordered) > 1 else 0.0
        eff_min_prob = max(float(min_prob), 0.92) if (irreversible or current_obs.irreversible) else float(min_prob)
        if top_p < eff_min_prob or (second_p > 0.0 and (top_p / second_p) < float(min_ratio)):
            return False, "below_threshold_escalate"
        return True, "accepted"

    if res.mode == "plan":
        if strict_plan_revision and res.revision != current_obs.revision:
            return False, "stale_revision"
        if res.revision > current_obs.revision:
            return False, "stale_revision"
        report = validate_plan_detailed(
            res.plan,
            current_obs,
            step_fn=step_fn,
            recipes=recipes,
            snapshot=snapshot,
            goal=goal,
            require_goal=require_goal,
        )
        res.first_failed_step = report.first_failed_step
        res.trimmed_prefix_len = report.trimmed_prefix_len
        if not report.feasible:
            res.reason = report.code
            return False, report.code
        if report.trimmed_prefix_len > 0:
            res.plan = list(report.remaining_plan)
        res.reason = "accepted"
        return True, "accepted"

    return False, f"unsupported_mode:{res.mode}"


# ---------------------------------------------------------------------------
# Fix B12: Upfront MIN_ADMIT_MS Gate, Live Re-Observation & Strict local_val_ms
# ---------------------------------------------------------------------------
def _resolve_model_id(advisor: Any, model_id: Optional[str]) -> str:
    if model_id:
        return model_id
    return str(getattr(advisor, "model_id", "jev-1.14.0"))


def _min_admit_floor_ms(model_id: str) -> int:
    if model_id in MIN_ADMIT_MS:
        return MIN_ADMIT_MS[model_id]
    base = model_id.removesuffix("-mock")
    if base in MIN_ADMIT_MS:
        return MIN_ADMIT_MS[base]
    for k, v in MIN_ADMIT_MS.items():
        if model_id.startswith(k):
            return v
    return 140


async def run_safe_decision(
    obs: Observation,
    advisor: SwarmAdvisor,
    get_live_rev: Optional[Callable[[], int]] = None,
    *,
    get_live_obs: Optional[Callable[[], Observation]] = None,
    model_id: Optional[str] = None,
    step_fn: Optional[Callable[[Dict[str, Any], str], Any]] = None,
    min_prob: float = 0.85,
    min_ratio: float = 2.0,
    irreversible: bool = False,
) -> Dict[str, Any]:
    """Execute bounded advisor call with Fix B12 admission gate, live re-observation, and scoped local_val_ms."""
    resolved_model = _resolve_model_id(advisor, model_id)
    admit_floor = _min_admit_floor_ms(resolved_model)
    remaining_ms = float(obs.deadline_ms)
    if obs.remaining_time_s > 0.0:
        remaining_ms = min(remaining_ms, float(obs.remaining_time_s) * 1000.0)

    # 1. Upfront MIN_ADMIT_MS gate before calling advisor.advise()
    if remaining_ms < admit_floor:
        fb = local_rule_fallback(obs)
        return {
            "selected": fb.choice,
            "source": "local_rule",
            "reason": "below_min_admit_ms",
            "admitted": False,
            "expired": False,
            "local_val_ms": fb.local_val_ms,
            "provider_ms": 0.0,
            "revision": obs.revision,
            "first_failed_step": None,
        }

    def _observe_live() -> Observation:
        if get_live_obs is not None:
            return get_live_obs()
        if get_live_rev is not None:
            live_rev = int(get_live_rev())
            if live_rev != obs.revision:
                return Observation(
                    fixture_id=obs.fixture_id,
                    revision=live_rev,
                    remaining_time_s=obs.remaining_time_s,
                    phase=obs.phase,
                    state=dict(obs.state),
                    legal_options=list(obs.legal_options),
                    deadline_ms=obs.deadline_ms,
                    irreversible=obs.irreversible,
                )
        return obs

    t_prov0 = time.perf_counter()
    try:
        res = await asyncio.wait_for(
            advisor.advise(obs, obs.deadline_ms),
            timeout=max(0.001, obs.deadline_ms / 1000.0),
        )
        provider_ms = (time.perf_counter() - t_prov0) * 1000.0
    except asyncio.TimeoutError:
        provider_ms = (time.perf_counter() - t_prov0) * 1000.0
        # Fix B12: measure local_val_ms strictly around live re-observation + fallback
        t_val0 = time.perf_counter()
        live_obs = _observe_live()
        live_fb = local_rule_fallback(live_obs)
        local_val_ms = (time.perf_counter() - t_val0) * 1000.0
        return {
            "selected": live_fb.choice,
            "source": "local_rule",
            "reason": "timeout_fallback",
            "admitted": True,
            "expired": True,
            "local_val_ms": local_val_ms,
            "provider_ms": provider_ms,
            "revision": live_obs.revision,
            "first_failed_step": None,
        }

    # Fix B12: local_val_ms measured strictly around local validation + fallback (excludes advise() RTT)
    t_val0 = time.perf_counter()
    live_obs = _observe_live()
    is_irrev = bool(irreversible or live_obs.irreversible or live_obs.state.get("irreversible", False))
    eff_min_prob = float(min_prob)
    if not is_irrev and eff_min_prob == 0.85 and hasattr(advisor, "effective_min_prob"):
        eff_min_prob = float(advisor.effective_min_prob(irreversible=False))
    ok, reason = validate_against_executor(
        res,
        live_obs,
        step_fn=step_fn,
        min_prob=eff_min_prob,
        min_ratio=min_ratio,
        irreversible=is_irrev,
    )
    if ok:
        local_val_ms = (time.perf_counter() - t_val0) * 1000.0
        res.local_val_ms = local_val_ms
        selected = res.choice if res.mode != "plan" else (res.plan[0] if res.plan else None)
        return {
            "selected": selected,
            "plan": res.plan,
            "source": res.source,
            "reason": "accepted",
            "admitted": True,
            "expired": False,
            "local_val_ms": local_val_ms,
            "provider_ms": res.provider_ms or provider_ms,
            "revision": live_obs.revision,
            "first_failed_step": res.first_failed_step,
        }

    # Re-observe & compute fresh fallback on live_obs (never stale pre-call obs)
    live_fb = local_rule_fallback(live_obs)
    local_val_ms = (time.perf_counter() - t_val0) * 1000.0
    res.local_val_ms = local_val_ms
    return {
        "selected": live_fb.choice,
        "source": "local_rule",
        "reason": f"fallback:{reason}",
        "admitted": True,
        "expired": reason in ("stale_revision", "timeout"),
        "local_val_ms": local_val_ms,
        "provider_ms": res.provider_ms or provider_ms,
        "revision": live_obs.revision,
        "first_failed_step": res.first_failed_step,
    }


# ---------------------------------------------------------------------------
# Claude 5.x (API 2026-10-21) Payload Builder, Validator & Text Extractor
# ---------------------------------------------------------------------------
def validate_claude5_payload(payload: Mapping[str, Any]) -> Tuple[bool, List[str]]:
    """Enforce Claude 5.x (2026-10-21) breaking-change constraints."""
    errors: List[str] = []
    model = str(payload.get("model", ""))

    # 1. Forbidden sampling / legacy output keys
    for key in FORBIDDEN_CLAUDE5_PARAMS:
        if key in payload:
            errors.append(f"forbidden_param:{key}")

    # 2. Thinking configuration rules
    thinking = payload.get("thinking")
    if isinstance(thinking, Mapping):
        t_type = thinking.get("type")
        if t_type == "enabled":
            errors.append("forbidden_thinking_type:enabled")
        if t_type == "disabled" and model in CLAUDE5_NO_DISABLED_THINKING_MODELS:
            errors.append(f"forbidden_thinking_disabled_for_model:{model}")

    # 3. Forced tool_choice forbidden ("any" / "tool")
    tool_choice = payload.get("tool_choice")
    if isinstance(tool_choice, str) and tool_choice in ("any", "tool"):
        errors.append(f"forbidden_forced_tool_choice:{tool_choice}")
    elif isinstance(tool_choice, Mapping):
        tc_type = tool_choice.get("type")
        if tc_type in ("any", "tool"):
            errors.append(f"forbidden_forced_tool_choice:{tc_type}")

    # 4. Assistant prefill forbidden
    messages = payload.get("messages")
    if isinstance(messages, Sequence) and not isinstance(messages, (str, bytes)):
        if len(messages) > 0 and isinstance(messages[-1], Mapping) and messages[-1].get("role") == "assistant":
            errors.append("forbidden_assistant_prefill")

    # 5. Mutable prompt-cache prefix must declare prefix_mismatch_behavior
    top_mismatch = payload.get("prefix_mismatch_behavior")
    has_mutable_cache = bool(payload.get("mutable_prefix", False))

    def _check_block_list(blocks: Any, default_mutable: bool = False) -> None:
        nonlocal has_mutable_cache
        if not isinstance(blocks, Sequence) or isinstance(blocks, (str, bytes)):
            return
        for blk in blocks:
            if not isinstance(blk, Mapping):
                continue
            cc = blk.get("cache_control")
            if isinstance(cc, Mapping):
                is_mut = bool(blk.get("mutable", cc.get("mutable", default_mutable or has_mutable_cache)))
                if is_mut and not (
                    blk.get("prefix_mismatch_behavior")
                    or cc.get("prefix_mismatch_behavior")
                    or top_mismatch
                ):
                    errors.append("mutable_prefix_missing_mismatch_behavior")

    if isinstance(payload.get("system"), list):
        _check_block_list(payload.get("system"), default_mutable=bool(payload.get("mutable_prefix", False)))
    if isinstance(messages, Sequence) and not isinstance(messages, (str, bytes)):
        for msg in messages:
            if isinstance(msg, Mapping):
                if isinstance(msg.get("cache_control"), Mapping):
                    cc = msg["cache_control"]
                    is_mut = bool(msg.get("mutable", cc.get("mutable", True)))
                    if is_mut and not (
                        msg.get("prefix_mismatch_behavior")
                        or cc.get("prefix_mismatch_behavior")
                        or top_mismatch
                    ):
                        errors.append("mutable_prefix_missing_mismatch_behavior")
                _check_block_list(msg.get("content"), default_mutable=bool(msg.get("mutable", False)))

    if has_mutable_cache and not top_mismatch and "mutable_prefix_missing_mismatch_behavior" not in errors:
        # Check if system has string cache_control or top-level flag
        if not any(
            isinstance(b, Mapping) and (b.get("prefix_mismatch_behavior") or (isinstance(b.get("cache_control"), Mapping) and b["cache_control"].get("prefix_mismatch_behavior")))
            for b in (payload.get("system") if isinstance(payload.get("system"), list) else [])
        ):
            errors.append("mutable_prefix_missing_mismatch_behavior")

    return (len(errors) == 0), errors


def build_claude5_payload(
    model: str,
    messages: List[Dict[str, Any]],
    *,
    max_tokens: int = 1024,
    output_schema: Optional[Dict[str, Any]] = None,
    effort: Optional[str] = None,
    thinking: Optional[Dict[str, Any]] = None,
    system: Optional[Any] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[Dict[str, Any]] = None,
    prefix_mismatch_behavior: Optional[str] = None,
    mutable_prefix: bool = False,
    speed: Optional[str] = None,
    cache_control: Optional[Dict[str, Any]] = None,
    advisor_tool: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build and validate a compliant Claude 5.x (API 2026-10-21) Messages payload."""
    if thinking is None:
        if model == "claude-sonnet-5-5":
            thinking_cfg: Dict[str, Any] = {"type": "between_tools"}
        elif model == "claude-fable-5-2":
            thinking_cfg = {"type": "adaptive"}
        else:
            thinking_cfg = {"type": "disabled"}
    else:
        thinking_cfg = dict(thinking)

    payload: Dict[str, Any] = {
        "model": model,
        "max_tokens": int(max_tokens),
        "thinking": thinking_cfg,
        "messages": copy.deepcopy(messages),
    }

    output_config: Dict[str, Any] = {}
    if effort is not None:
        output_config["effort"] = effort
    elif model == "claude-fable-5-2":
        output_config["effort"] = "low"
    if output_schema is not None:
        output_config["format"] = {
            "type": "json_schema",
            "schema": output_schema,
        }
    if output_config:
        payload["output_config"] = output_config

    if system is not None:
        payload["system"] = copy.deepcopy(system)
    eff_tools = copy.deepcopy(tools) if tools is not None else []
    if advisor_tool is not None:
        eff_tools.append(dict(advisor_tool))
    if eff_tools:
        payload["tools"] = eff_tools
    if tool_choice is not None:
        payload["tool_choice"] = copy.deepcopy(tool_choice)
    if speed is not None:
        payload["speed"] = str(speed)
    if cache_control is not None:
        payload["cache_control"] = dict(cache_control)
    if prefix_mismatch_behavior is not None:
        payload["prefix_mismatch_behavior"] = prefix_mismatch_behavior
    if mutable_prefix and prefix_mismatch_behavior is None:
        has_block_behavior = any(
            isinstance(b, Mapping)
            and (
                b.get("prefix_mismatch_behavior")
                or (isinstance(b.get("cache_control"), Mapping) and b["cache_control"].get("prefix_mismatch_behavior"))
            )
            for b in (payload.get("system") if isinstance(payload.get("system"), list) else [])
        )
        if not has_block_behavior:
            raise ValueError("Invalid Claude 5.x payload: mutable_prefix_missing_mismatch_behavior")

    ok, errs = validate_claude5_payload(payload)
    if not ok:
        raise ValueError(f"Invalid Claude 5.x payload: {', '.join(errs)}")
    return payload


def extract_claude5_text(response: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Safely extract first text block without indexing content[0] or raising StopIteration."""
    content = response.get("content")
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes)):
        return None, "missing_text_block"
    text = next(
        (
            b["text"]
            for b in content
            if isinstance(b, Mapping) and b.get("type") == "text" and isinstance(b.get("text"), str)
        ),
        None,
    )
    if text is None:
        return None, "missing_text_block"
    return text, None


# ---------------------------------------------------------------------------
# Live Client Wrappers (Offline-Gated & Testable via httpx.MockTransport)
# ---------------------------------------------------------------------------
class _HttpxToHttpx2Transport(httpx2.AsyncBaseTransport):
    """Adapts an httpx.AsyncBaseTransport (e.g. httpx.MockTransport) to httpx2 for SDK clients."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        body = await request.aread()
        hx_req = httpx.Request(
            method=request.method,
            url=str(request.url),
            headers=[(k, v) for k, v in request.headers.raw],
            content=body,
        )
        hx_resp = await self.inner.handle_async_request(hx_req)
        resp_body = await hx_resp.aread()
        return httpx2.Response(
            status_code=hx_resp.status_code,
            headers=[(k, v) for k, v in hx_resp.headers.raw],
            content=resp_body,
            request=request,
        )

    async def aclose(self) -> None:
        await self.inner.aclose()


def _build_systemone_questions(obs: Observation, multi_question: bool = True) -> Dict[str, Any]:
    """Build OpenAPI-compliant SystemOneRequest questions with optional multi-question checklist."""
    questions: Dict[str, Any] = {}
    if multi_question:
        questions["state_check"] = {
            "type": "noul",
            "instructions": (
                f"Assess whether phase={obs.phase} has satisfied preconditions and sufficient margins "
                "for nominal progression without emergency repair or reserve breach."
            ),
        }
    questions["act"] = {
        "type": "choice",
        "instructions": (
            f"Given phase={obs.phase} and the current state telemetry, pick the single best legal option "
            "satisfying all constraints and preconditions."
        ),
        "criteria": {
            opt: f"Select {opt} when state preconditions and utility maximize mission progress"
            for opt in obs.legal_options
        },
    }
    return questions


def _parse_systemone_response(
    data: Mapping[str, Any],
    obs: Observation,
    model_id: str,
    provider_ms: float,
) -> AdvisorResult:
    resolved_id = str(data.get("model", model_id))
    answers = data.get("answers", data)
    state_check_raw = answers.get("state_check") if isinstance(answers, Mapping) else None
    parsed_state_check: Optional[Dict[str, Any]] = None
    if isinstance(state_check_raw, Mapping):
        parsed_state_check = {}
        if "type" in state_check_raw:
            parsed_state_check["type"] = str(state_check_raw["type"])
        if state_check_raw.get("noul") is not None:
            try:
                parsed_state_check["noul"] = float(state_check_raw["noul"])
            except (TypeError, ValueError):
                pass
        if state_check_raw.get("confidence") is not None:
            try:
                parsed_state_check["confidence"] = float(state_check_raw["confidence"])
            except (TypeError, ValueError):
                pass
        for k, v in state_check_raw.items():
            sk = str(k)
            if sk not in parsed_state_check:
                parsed_state_check[sk] = v

    act_block = answers.get("act", answers) if isinstance(answers, Mapping) else {}
    if not isinstance(act_block, Mapping):
        return AdvisorResult(
            ok=False,
            source=model_id,
            mode="choice",
            revision=obs.revision,
            provider_ms=provider_ms,
            error_code="out_of_schema",
            resolved_model_id=resolved_id,
            state_check=parsed_state_check,
        )
    choice = act_block.get("choice")
    probs = act_block.get("probabilities")
    confidence = act_block.get("confidence")
    usage = data.get("usage", {}) if isinstance(data.get("usage"), Mapping) else {}
    sc_usage = (
        parsed_state_check.get("usage", {})
        if isinstance(parsed_state_check, Mapping) and isinstance(parsed_state_check.get("usage"), Mapping)
        else {}
    )
    in_tok = int(usage.get("input_tokens") or 0)
    out_tok = int(usage.get("output_tokens") or 0)
    if in_tok == 0 and sc_usage:
        in_tok = int(sc_usage.get("input_tokens") or 0)
    if out_tok == 0 and sc_usage:
        out_tok = int(sc_usage.get("output_tokens") or 0)
    elif out_tok == 0 and isinstance(parsed_state_check, Mapping) and parsed_state_check.get("output_tokens") is not None:
        out_tok = int(parsed_state_check.get("output_tokens") or 0)
    return AdvisorResult(
        ok=choice is not None,
        source=model_id,
        mode="choice",
        revision=int(data.get("revision", obs.revision)),
        choice=str(choice) if choice is not None else None,
        probabilities={str(k): float(v) for k, v in probs.items()} if isinstance(probs, Mapping) else None,
        confidence=float(confidence) if confidence is not None else None,
        provider_ms=provider_ms,
        error_code=None if choice is not None else "out_of_schema",
        input_tokens=in_tok,
        output_tokens=out_tok,
        resolved_model_id=resolved_id,
        state_check=parsed_state_check,
    )


class TypeSafeJevClient:
    """TypeSafe Jev 1.14.0 System-1 client using pooled AsyncTypeSafeClient (zstd, max_retries=0)."""

    def __init__(
        self,
        model_id: str = "jev-1.14.0",
        base_url: str = "https://api.typesafe.ai",
        api_key: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        zdr: bool = True,
        multi_question: bool = True,
        reversible_min_prob: float = 0.65,
        min_prob: Optional[float] = None,
    ) -> None:
        self.model_id = model_id
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key if api_key is not None else os.environ.get("TYPESAFE_API_KEY", "")
        self.transport = transport
        self.zdr = zdr
        self.multi_question = multi_question
        self.reversible_min_prob = float(min_prob if min_prob is not None else reversible_min_prob)
        self.max_retries = 0
        self._sdk_client: Optional[typesafe_sdk.AsyncTypeSafeClient] = None
        self._sdk_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def min_prob(self) -> float:
        return self.reversible_min_prob

    def effective_min_prob(self, irreversible: bool = False) -> float:
        return max(self.reversible_min_prob, 0.92) if irreversible else self.reversible_min_prob

    def _get_client(self) -> typesafe_sdk.AsyncTypeSafeClient:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._sdk_client is not None and self._sdk_loop is loop:
            return self._sdk_client
        # Keep compression=False when a MockTransport is injected so test handlers decode UTF-8 JSON directly
        comp: Literal["zstd", False] = False if self.transport is not None else "zstd"
        bridge = _HttpxToHttpx2Transport(self.transport) if self.transport is not None else None
        self._sdk_client = typesafe_sdk.AsyncTypeSafeClient(
            api_key=self.api_key or "offline-mock-key",
            model=self.model_id,
            base_url=self.base_url,
            transport=bridge,
            compression=comp,
            retry=typesafe_sdk.RetryPolicy(max_retries=0),
        )
        self._sdk_loop = loop
        return self._sdk_client

    async def aclose(self) -> None:
        if self._sdk_client is not None:
            await self._sdk_client.aclose()
            self._sdk_client = None
            self._sdk_loop = None

    async def advise(self, obs: Observation, timeout_ms: int) -> AdvisorResult:
        if self.transport is None and not is_advisor_enabled():
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                error_code="advisor_disabled",
                resolved_model_id=self.model_id,
            )
        t0 = time.perf_counter()
        client = self._get_client()
        state_payload: Dict[str, Any] = {
            "fixture_id": obs.fixture_id,
            "phase": obs.phase,
            "revision": obs.revision,
            "state": obs.state,
        }
        questions = _build_systemone_questions(obs, multi_question=self.multi_question)
        timeout_s = max(0.05, timeout_ms / 1000.0)
        try:
            resp = await client.system_one(
                state=state_payload,
                questions=questions,
                model=self.model_id,
                timeout=timeout_s,
                retry=typesafe_sdk.RetryPolicy(max_retries=0, timeout=timeout_s),
            )
        except typesafe_sdk.TypeSafeAPITimeoutError:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="timeout",
                resolved_model_id=self.model_id,
            )
        except typesafe_sdk.TypeSafeRateLimitError:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="http_429",
                resolved_model_id=self.model_id,
            )
        except typesafe_sdk.TypeSafeAPIResponseValidationError as exc:
            provider_ms = (time.perf_counter() - t0) * 1000.0
            if isinstance(exc.body, Mapping):
                return _parse_systemone_response(exc.body, obs, self.model_id, provider_ms)
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=provider_ms,
                error_code="out_of_schema",
                resolved_model_id=self.model_id,
            )
        except typesafe_sdk.TypeSafeAPIError as exc:
            provider_ms = (time.perf_counter() - t0) * 1000.0
            status = getattr(exc, "status_code", 500)
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=provider_ms,
                error_code=f"http_{status}",
                resolved_model_id=self.model_id,
            )
        except Exception:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="transport_error",
                resolved_model_id=self.model_id,
            )

        provider_ms = (time.perf_counter() - t0) * 1000.0
        data = resp.model_dump() if hasattr(resp, "model_dump") else dict(resp)
        return _parse_systemone_response(data, obs, self.model_id, provider_ms)


class FoundryDecisionClient:
    """Microsoft Foundry `microsoft-decision-1.1` client with async DefaultAzureCredential & HTTP pooling."""

    def __init__(
        self,
        model_id: str = "microsoft-decision-1.1",
        endpoint: Optional[str] = None,
        token_provider: Optional[Callable[[], Any]] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        multi_question: bool = True,
        credential_scope: str = "https://cognitiveservices.azure.com/.default",
    ) -> None:
        self.model_id = model_id
        resolved_endpoint = (
            endpoint
            or os.environ.get("AZURE_FOUNDRY_ENDPOINT")
            or os.environ.get("FOUNDRY_ENDPOINT")
            or "https://westus.foundry.azure.local"
        )
        self.endpoint = resolved_endpoint.rstrip("/")
        self.token_provider = token_provider
        self.transport = transport
        self.multi_question = multi_question
        self.credential_scope = credential_scope
        self.max_retries = 0
        self._credential: Any = None
        self._cached_token: Optional[str] = None
        self._token_expires_on: float = 0.0
        self._http_client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_client(self) -> httpx.AsyncClient:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._http_client is not None and not self._http_client.is_closed and self._client_loop is loop:
            return self._http_client
        self._http_client = httpx.AsyncClient(base_url=self.endpoint, transport=self.transport)
        self._client_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None
            self._client_loop = None
        if self._credential is not None:
            try:
                close_res = self._credential.close()
                if inspect.isawaitable(close_res):
                    await close_res
            finally:
                self._credential = None

    async def _get_token(self) -> str:
        if self.token_provider is not None:
            tok_or_coro = self.token_provider()
            if inspect.isawaitable(tok_or_coro):
                return str(await tok_or_coro)
            return str(tok_or_coro)
        env_tok = os.environ.get("AZURE_TOKEN", "")
        if env_tok:
            return env_tok
        now = time.time()
        if self._cached_token and now < self._token_expires_on - 60.0:
            return self._cached_token
        try:
            from azure.identity.aio import DefaultAzureCredential

            if self._credential is None:
                self._credential = DefaultAzureCredential()
            tok = await self._credential.get_token(self.credential_scope)
            self._cached_token = str(tok.token)
            self._token_expires_on = float(tok.expires_on)
            return self._cached_token
        except Exception:
            return ""

    async def advise(self, obs: Observation, timeout_ms: int) -> AdvisorResult:
        if self.transport is None and not is_advisor_enabled():
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                error_code="advisor_disabled",
                resolved_model_id=self.model_id,
            )
        t0 = time.perf_counter()
        payload = {
            "model": self.model_id,
            "state": obs.state,
            "questions": _build_systemone_questions(obs, multi_question=self.multi_question),
        }
        token = await self._get_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        client = self._get_client()
        try:
            resp = await client.post(
                "/providers/microsoft/v1/systemone",
                json=payload,
                headers=headers,
                timeout=max(0.05, timeout_ms / 1000.0),
            )
        except httpx.TimeoutException:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="timeout",
                resolved_model_id=self.model_id,
            )
        except httpx.RequestError:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="transport_error",
                resolved_model_id=self.model_id,
            )
        provider_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code == 429:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=provider_ms,
                error_code="http_429",
                resolved_model_id=self.model_id,
            )
        if resp.status_code >= 400:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                provider_ms=provider_ms,
                error_code=f"http_{resp.status_code}",
                resolved_model_id=self.model_id,
            )
        return _parse_systemone_response(resp.json(), obs, self.model_id, provider_ms)


class Claude5Client:
    """Anthropic Claude 5.x (API 2026-10-21) pooled AsyncAnthropic / AsyncAnthropicFoundry client."""

    def __init__(
        self,
        model_id: str = "claude-sonnet-5-5",
        base_url: str = "https://api.anthropic.com",
        api_key: Optional[str] = None,
        effort: Optional[str] = None,
        mode: Literal["choice", "plan", "fault_class"] = "choice",
        transport: Optional[httpx.AsyncBaseTransport] = None,
        speed: Optional[str] = None,
        cache_control: Optional[Dict[str, Any]] = None,
        use_advisor_tool: bool = False,
        advisor_tool_model: str = "claude-fable-5-2",
        foundry_mode: bool = False,
        tools: Optional[List[Dict[str, Any]]] = None,
        betas: Optional[Sequence[str]] = None,
        thinking: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.model_id = model_id
        effective_base = base_url
        if foundry_mode and base_url == "https://api.anthropic.com":
            effective_base = (
                os.environ.get("ANTHROPIC_FOUNDRY_BASE_URL")
                or os.environ.get("AZURE_FOUNDRY_ENDPOINT")
                or base_url
            )
        raw_base = effective_base.rstrip("/")
        if foundry_mode and not raw_base.endswith("/anthropic"):
            raw_base = f"{raw_base}/anthropic"
        self.base_url = raw_base
        self.foundry_mode = foundry_mode or raw_base.endswith("/anthropic")
        if api_key is not None:
            self.api_key = api_key
        elif self.foundry_mode:
            self.api_key = os.environ.get("ANTHROPIC_FOUNDRY_API_KEY") or os.environ.get("ANTHROPIC_API_KEY", "")
        else:
            self.api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        self.effort = effort
        self.mode: Literal["choice", "plan", "fault_class"] = mode
        self.transport = transport
        self.speed = speed
        self.cache_control = dict(cache_control) if cache_control is not None else None
        self.use_advisor_tool = use_advisor_tool
        self.advisor_tool_model = advisor_tool_model
        self.tools = list(tools) if tools is not None else None
        self.betas: List[str] = [str(b) for b in betas] if betas is not None else []
        self.thinking: Optional[Dict[str, Any]] = dict(thinking) if thinking is not None else None
        self.max_retries = 0
        self._sdk_client: Optional[anthropic.AsyncAnthropic] = None
        self._sdk_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_client(self) -> anthropic.AsyncAnthropic:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._sdk_client is not None and self._sdk_loop is loop:
            return self._sdk_client
        http_client: Optional[httpx2.AsyncClient] = None
        if self.transport is not None:
            http_client = httpx2.AsyncClient(
                base_url=self.base_url,
                transport=_HttpxToHttpx2Transport(self.transport),
            )
        if self.foundry_mode:
            self._sdk_client = anthropic.AsyncAnthropicFoundry(
                api_key=self.api_key or "offline-mock-key",
                base_url=self.base_url,
                max_retries=0,
                default_headers={"anthropic-version": ANTHROPIC_API_VERSION},
                http_client=http_client,
            )
        else:
            self._sdk_client = anthropic.AsyncAnthropic(
                api_key=self.api_key or "offline-mock-key",
                base_url=self.base_url,
                max_retries=0,
                default_headers={"anthropic-version": ANTHROPIC_API_VERSION},
                http_client=http_client,
            )
        self._sdk_loop = loop
        return self._sdk_client

    async def aclose(self) -> None:
        if self._sdk_client is not None:
            await self._sdk_client.close()
            self._sdk_client = None
            self._sdk_loop = None

    def _schema_for_obs(self, obs: Observation) -> Dict[str, Any]:
        if self.mode == "plan":
            return {
                "type": "object",
                "properties": {"plan": {"type": "array", "items": {"type": "string"}}},
                "required": ["plan"],
                "additionalProperties": False,
            }
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(obs.legal_options) or ["NOOP"]},
            },
            "required": ["action"],
            "additionalProperties": False,
        }

    def _active_betas(self) -> List[str]:
        merged: List[str] = []
        for flag in self.betas:
            if flag and flag not in merged:
                merged.append(flag)
        if self.use_advisor_tool and "advisor-tool-2026-03-01" not in merged:
            merged.append("advisor-tool-2026-03-01")
        if self.speed == "fast" and "fast-mode-2026-02-01" not in merged:
            merged.append("fast-mode-2026-02-01")
        return merged

    async def advise(self, obs: Observation, timeout_ms: int) -> AdvisorResult:
        if self.transport is None and not is_advisor_enabled():
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode=self.mode,
                revision=obs.revision,
                error_code="advisor_disabled",
                resolved_model_id=self.model_id,
            )
        t0 = time.perf_counter()
        adv_tool: Optional[Dict[str, Any]] = None
        if self.use_advisor_tool:
            from anthropic.types.beta import BetaAdvisorTool20260301Param

            adv_tool = dict(
                BetaAdvisorTool20260301Param(
                    type="advisor_20260301",
                    name="advisor",
                    model=self.advisor_tool_model,
                )
            )
        has_tools = bool(self.tools) or (adv_tool is not None)
        thinking_override: Optional[Dict[str, Any]] = dict(self.thinking) if self.thinking is not None else None
        if thinking_override is not None:
            if thinking_override.get("type") == "between_tools" and not has_tools:
                thinking_override = {"type": "adaptive"}
        elif self.model_id == "claude-sonnet-5-5" and not has_tools:
            thinking_override = {"type": "adaptive"}

        payload = build_claude5_payload(
            model=self.model_id,
            max_tokens=1024 if self.mode != "plan" else 2048,
            effort=self.effort,
            thinking=thinking_override,
            output_schema=self._schema_for_obs(obs),
            speed=self.speed,
            cache_control=self.cache_control,
            tools=self.tools,
            advisor_tool=adv_tool,
            messages=[
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "fixture_id": obs.fixture_id,
                            "revision": obs.revision,
                            "phase": obs.phase,
                            "state": obs.state,
                            "legal_options": obs.legal_options,
                        }
                    ),
                }
            ],
        )
        client = self._get_client()
        timeout_s = max(0.05, timeout_ms / 1000.0)
        active_betas = self._active_betas()
        try:
            create_kwargs: Dict[str, Any] = {
                "model": payload["model"],
                "max_tokens": payload["max_tokens"],
                "thinking": payload["thinking"],
                "messages": payload["messages"],
                "timeout": timeout_s,
            }
            if "output_config" in payload:
                create_kwargs["output_config"] = payload["output_config"]
            if "speed" in payload:
                create_kwargs["speed"] = payload["speed"]
            if "cache_control" in payload:
                create_kwargs["cache_control"] = payload["cache_control"]
            if "system" in payload:
                create_kwargs["system"] = payload["system"]
            if "tools" in payload:
                create_kwargs["tools"] = payload["tools"]

            if active_betas:
                raw_resp = await client.beta.messages.with_raw_response.create(**create_kwargs, betas=active_betas)
            else:
                raw_resp = await client.messages.with_raw_response.create(**create_kwargs)
            body = await raw_resp.json()
        except anthropic.APITimeoutError:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode=self.mode,
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="timeout",
                resolved_model_id=self.model_id,
            )
        except anthropic.RateLimitError:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode=self.mode,
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="http_429",
                resolved_model_id=self.model_id,
            )
        except anthropic.APIStatusError as exc:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode=self.mode,
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code=f"http_{exc.status_code}",
                resolved_model_id=self.model_id,
            )
        except Exception:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode=self.mode,
                revision=obs.revision,
                provider_ms=(time.perf_counter() - t0) * 1000.0,
                error_code="transport_error",
                resolved_model_id=self.model_id,
            )

        provider_ms = (time.perf_counter() - t0) * 1000.0
        text, text_err = extract_claude5_text(body)
        usage = body.get("usage", {}) if isinstance(body.get("usage"), Mapping) else {}
        resolved_id = str(body.get("model", self.model_id))
        if text is None:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode=self.mode,
                revision=obs.revision,
                provider_ms=provider_ms,
                error_code=text_err or "missing_text_block",
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
                resolved_model_id=resolved_id,
            )

        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return AdvisorResult(
                ok=False,
                source=self.model_id,
                mode=self.mode,
                revision=obs.revision,
                provider_ms=provider_ms,
                error_code="out_of_schema",
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
                resolved_model_id=resolved_id,
            )

        if self.mode == "plan":
            plan_val = parsed.get("plan")
            if not isinstance(plan_val, list):
                return AdvisorResult(
                    ok=False,
                    source=self.model_id,
                    mode="plan",
                    revision=obs.revision,
                    provider_ms=provider_ms,
                    error_code="out_of_schema",
                    resolved_model_id=resolved_id,
                )
            return AdvisorResult(
                ok=True,
                source=self.model_id,
                mode="plan",
                revision=obs.revision,
                plan=[str(x) for x in plan_val],
                confidence=0.95,
                provider_ms=provider_ms,
                input_tokens=int(usage.get("input_tokens", 0)),
                output_tokens=int(usage.get("output_tokens", 0)),
                cached_input_tokens=int(usage.get("cache_read_input_tokens", 0)),
                resolved_model_id=resolved_id,
            )

        action = parsed.get("action")
        return AdvisorResult(
            ok=action is not None,
            source=self.model_id,
            mode=self.mode,
            revision=obs.revision,
            choice=str(action) if action is not None else None,
            probabilities={str(action): 0.92} if action is not None else None,
            confidence=0.92 if action is not None else None,
            provider_ms=provider_ms,
            error_code=None if action is not None else "out_of_schema",
            input_tokens=int(usage.get("input_tokens", 0)),
            output_tokens=int(usage.get("output_tokens", 0)),
            cached_input_tokens=int(usage.get("cache_read_input_tokens", 0)),
            resolved_model_id=resolved_id,
        )


class DurableProxyClient:
    """Durable Intelligence API pooled proxy & optional @durableintel/nenya bridge (DURABLE_API_ENABLED=false default)."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        bridge_mode: Literal["http", "nenya_bridge"] = "http",
        nenya_cmd: Optional[Sequence[str]] = None,
    ) -> None:
        resolved_url = base_url or os.environ.get("DURABLE_PROXY_URL", "https://api.durableintel.com")
        self.base_url = resolved_url.rstrip("/")
        self.api_key = (
            api_key
            if api_key is not None
            else (os.environ.get("DURABLE_API_TOKEN") or os.environ.get("DURABLE_API_KEY", ""))
        )
        self.transport = transport
        self.bridge_mode = bridge_mode
        self.nenya_cmd = list(nenya_cmd) if nenya_cmd is not None else ["npx", "--no-install", "@durableintel/nenya"]
        self._http_client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_client(self) -> httpx.AsyncClient:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._http_client is not None and not self._http_client.is_closed and self._client_loop is loop:
            return self._http_client
        self._http_client = httpx.AsyncClient(base_url=self.base_url, transport=self.transport)
        self._client_loop = loop
        return self._http_client

    async def aclose(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None
            self._client_loop = None

    async def check_commitments(
        self,
        obs: Observation,
        candidate_plan: Sequence[str],
        timeout_ms: int = 100,
    ) -> Dict[str, Any]:
        if self.transport is None and self.bridge_mode == "http" and not is_durable_api_enabled():
            return {"ok": False, "stale": False, "error_code": "durable_api_disabled", "latency_ms": 0.0}
        if self.bridge_mode == "nenya_bridge" and not is_durable_api_enabled():
            return {"ok": False, "stale": False, "error_code": "durable_api_disabled", "latency_ms": 0.0}

        t0 = time.perf_counter()
        payload = {
            "fixture_id": obs.fixture_id,
            "revision": obs.revision,
            "state": obs.state,
            "plan": list(candidate_plan),
        }

        if self.bridge_mode == "nenya_bridge":
            try:
                proc = await asyncio.create_subprocess_exec(
                    *self.nenya_cmd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await asyncio.wait_for(
                    proc.communicate(json.dumps(payload).encode("utf-8")),
                    timeout=max(0.05, timeout_ms / 1000.0),
                )
                latency_ms = (time.perf_counter() - t0) * 1000.0
                if proc.returncode != 0:
                    return {"ok": False, "stale": False, "error_code": f"bridge_rc_{proc.returncode}", "latency_ms": latency_ms}
                data = json.loads(stdout.decode("utf-8"))
                return {
                    "ok": bool(data.get("ok", True)),
                    "stale": bool(data.get("stale", False)),
                    "violations": list(data.get("violations", [])),
                    "latency_ms": latency_ms,
                }
            except asyncio.TimeoutError:
                return {"ok": False, "stale": True, "error_code": "timeout", "latency_ms": (time.perf_counter() - t0) * 1000.0}
            except Exception:
                return {"ok": False, "stale": False, "error_code": "bridge_unavailable", "latency_ms": (time.perf_counter() - t0) * 1000.0}

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        client = self._get_client()
        try:
            resp = await client.post(
                "/v1/commitments/check",
                json=payload,
                headers=headers,
                timeout=max(0.02, timeout_ms / 1000.0),
            )
        except httpx.TimeoutException:
            return {
                "ok": False,
                "stale": True,
                "error_code": "timeout",
                "latency_ms": (time.perf_counter() - t0) * 1000.0,
            }
        except httpx.RequestError:
            return {
                "ok": False,
                "stale": False,
                "error_code": "transport_error",
                "latency_ms": (time.perf_counter() - t0) * 1000.0,
            }
        latency_ms = (time.perf_counter() - t0) * 1000.0
        if resp.status_code >= 400:
            return {
                "ok": False,
                "stale": False,
                "error_code": f"http_{resp.status_code}",
                "latency_ms": latency_ms,
            }
        data = resp.json()
        return {
            "ok": bool(data.get("ok", True)),
            "stale": bool(data.get("stale", False)),
            "violations": list(data.get("violations", [])),
            "latency_ms": latency_ms,
        }


# ---------------------------------------------------------------------------
# Async Fable 5.2 Background Worker (Non-Blocking + Prefix-Trimming)
# ---------------------------------------------------------------------------
@dataclass
class _PendingFableCandidate:
    rev_0: int
    obs_0: Observation
    result: AdvisorResult


class AsyncFableWorker:
    """Non-blocking background asyncio.Task planner (max_retries=0) with live revalidation."""

    def __init__(
        self,
        advisor: SwarmAdvisor,
        archive: Optional[VerifiedArchiveProtocol] = None,
        enabled: Optional[bool] = None,
    ) -> None:
        self.advisor = advisor
        self.archive: VerifiedArchiveProtocol = archive if archive is not None else InMemoryVerifiedArchive()
        self.enabled = enabled
        self.max_retries: int = 0
        self._tasks: List[asyncio.Task[None]] = []
        self._ready: Deque[_PendingFableCandidate] = collections.deque()
        self.rejected_count: int = 0
        self.accepted_count: int = 0
        self.last_rejection_reason: Optional[str] = None

    def is_enabled(self) -> bool:
        if self.enabled is not None:
            return bool(self.enabled)
        return is_async_fable_enabled() or isinstance(self.advisor, DeterministicLocalDouble)

    def submit(self, obs: Observation, timeout_ms: Optional[int] = None) -> Optional[asyncio.Task[None]]:
        """Snapshot (rev_0, obs_0) and launch non-blocking background planning task."""
        if not self.is_enabled():
            return None
        obs_snap = Observation(
            fixture_id=obs.fixture_id,
            revision=obs.revision,
            remaining_time_s=obs.remaining_time_s,
            phase=obs.phase,
            state=copy.deepcopy(obs.state),
            legal_options=list(obs.legal_options),
            deadline_ms=obs.deadline_ms,
            irreversible=obs.irreversible,
        )
        eff_timeout = int(timeout_ms if timeout_ms is not None else max(obs_snap.deadline_ms, 5000))

        async def _runner() -> None:
            try:
                res = await asyncio.wait_for(
                    self.advisor.advise(obs_snap, eff_timeout),
                    timeout=max(0.05, eff_timeout / 1000.0),
                )
            except asyncio.TimeoutError:
                res = AdvisorResult(
                    ok=False,
                    source=getattr(self.advisor, "model_id", "claude-fable-5-2"),
                    mode="plan",
                    revision=obs_snap.revision,
                    error_code="timeout",
                )
            self._ready.append(_PendingFableCandidate(rev_0=obs_snap.revision, obs_0=obs_snap, result=res))

        task = asyncio.create_task(_runner())
        self._tasks.append(task)
        return task

    async def wait_pending(self) -> None:
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
            self._tasks = [t for t in self._tasks if not t.done()]

    def poll_ready(
        self,
        live_obs: Observation,
        step_fn: Optional[Callable[[Dict[str, Any], str], Any]] = None,
        recipes: Optional[Dict[str, Recipe]] = None,
        snapshot: Optional[Snapshot] = None,
        goal: Optional[Goal] = None,
        require_goal: bool = False,
    ) -> Optional[AdvisorResult]:
        """Revalidate & prefix-trim completed candidate plans against live_obs."""
        while self._ready:
            cand = self._ready.popleft()
            res = cand.result
            ok, reason = validate_against_executor(
                res,
                live_obs,
                step_fn=step_fn,
                recipes=recipes,
                snapshot=snapshot,
                goal=goal,
                require_goal=require_goal,
            )
            if ok:
                self.accepted_count += 1
                steps = res.plan if res.plan is not None else ([res.choice] if res.choice else [])
                self.archive.record_verified(
                    match_id=live_obs.fixture_id or "async-fable",
                    milestone=int(live_obs.state.get("milestone_idx", 0)),
                    cycles=len(steps),
                    energy_margin_kj=float(live_obs.state.get("energy_kj", 0.0)),
                    strategy_hash=f"fable-{cand.rev_0}-{live_obs.revision}",
                    verified_steps=steps,
                )
                return res
            self.rejected_count += 1
            self.last_rejection_reason = reason
        return None


# ---------------------------------------------------------------------------
# Calibration & Permutation Metrics
# ---------------------------------------------------------------------------
def wilson_lcb95(k: int, n: int, z: float = 1.959963984540054) -> float:
    """Wilson score 95% lower confidence bound for k successes in n trials."""
    if n <= 0:
        return 0.0
    k_clamped = max(0, min(int(k), int(n)))
    p = k_clamped / float(n)
    z2 = z * z
    denom = 1.0 + z2 / float(n)
    center = p + z2 / (2.0 * float(n))
    half = z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * float(n))) / float(n))
    return max(0.0, (center - half) / denom)


def expected_calibration_error(
    probs: Sequence[float],
    labels: Sequence[int],
    n_bins: int = 10,
) -> float:
    """Expected Calibration Error (ECE) over equal-width bins in [0, 1]."""
    n = len(probs)
    if n == 0 or n != len(labels):
        return 0.0
    bins_conf: List[List[float]] = [[] for _ in range(n_bins)]
    bins_acc: List[List[int]] = [[] for _ in range(n_bins)]
    for p_raw, y_raw in zip(probs, labels):
        p = max(0.0, min(1.0, float(p_raw)))
        y = 1 if int(y_raw) else 0
        idx = min(n_bins - 1, int(p * n_bins))
        bins_conf[idx].append(p)
        bins_acc[idx].append(y)
    ece = 0.0
    for confs, accs in zip(bins_conf, bins_acc):
        if not confs:
            continue
        avg_conf = sum(confs) / len(confs)
        avg_acc = sum(accs) / len(accs)
        ece += (len(confs) / float(n)) * abs(avg_acc - avg_conf)
    return ece


def brier_score(probs: Sequence[float], labels: Sequence[int]) -> float:
    """Mean squared error between predicted probabilities and binary labels."""
    n = len(probs)
    if n == 0 or n != len(labels):
        return 0.0
    return sum((float(p) - float(int(bool(y)))) ** 2 for p, y in zip(probs, labels)) / float(n)


def auroc(scores: Sequence[float], labels: Sequence[int]) -> float:
    """Exact rank-based Area Under ROC Curve (handles ties via average ranks)."""
    if len(scores) != len(labels) or not scores:
        return 0.5
    pos_total = sum(1 for y in labels if int(y) == 1)
    neg_total = len(labels) - pos_total
    if pos_total == 0 or neg_total == 0:
        return 0.5

    paired = sorted(((float(s), 1 if int(y) == 1 else 0) for s, y in zip(scores, labels)), key=lambda x: x[0])
    rank_sum_pos = 0.0
    i = 0
    n = len(paired)
    while i < n:
        j = i + 1
        while j < n and paired[j][0] == paired[i][0]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)  # 1-based average rank
        for k in range(i, j):
            if paired[k][1] == 1:
                rank_sum_pos += avg_rank
        i = j

    u_stat = rank_sum_pos - (pos_total * (pos_total + 1)) / 2.0
    return u_stat / float(pos_total * neg_total)


async def eval_permutations_fx04(
    advisor: SwarmAdvisor,
    fx04a: Observation,
    fx04b: Observation,
    expected_a: str = "reparar",
    expected_b: str = "redirigir_orden",
    timeout_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate all 3! = 6 option orderings on the FX-04A / FX-04B counterfactual pair."""
    perms = list(itertools.permutations(fx04a.legal_options))
    records: List[Dict[str, Any]] = []
    a_choices: List[Optional[str]] = []
    b_choices: List[Optional[str]] = []
    a_hits = 0
    b_hits = 0
    pair_hits = 0

    for perm_id, perm_opts in enumerate(perms):
        opt_list = list(perm_opts)
        obs_a = Observation(
            fixture_id=fx04a.fixture_id,
            revision=fx04a.revision,
            remaining_time_s=fx04a.remaining_time_s,
            phase=fx04a.phase,
            state=dict(fx04a.state),
            legal_options=opt_list,
            deadline_ms=fx04a.deadline_ms,
            irreversible=fx04a.irreversible,
        )
        obs_b = Observation(
            fixture_id=fx04b.fixture_id,
            revision=fx04b.revision,
            remaining_time_s=fx04b.remaining_time_s,
            phase=fx04b.phase,
            state=dict(fx04b.state),
            legal_options=opt_list,
            deadline_ms=fx04b.deadline_ms,
            irreversible=fx04b.irreversible,
        )
        res_a = await advisor.advise(obs_a, timeout_ms or obs_a.deadline_ms)
        res_b = await advisor.advise(obs_b, timeout_ms or obs_b.deadline_ms)

        a_ok = bool(res_a.ok and res_a.choice == expected_a)
        b_ok = bool(res_b.ok and res_b.choice == expected_b)
        pair_ok = a_ok and b_ok

        a_hits += int(a_ok)
        b_hits += int(b_ok)
        pair_hits += int(pair_ok)
        a_choices.append(res_a.choice)
        b_choices.append(res_b.choice)
        records.append(
            {
                "perm_id": perm_id,
                "legal_options": opt_list,
                "a_choice": res_a.choice,
                "b_choice": res_b.choice,
                "a_correct": a_ok,
                "b_correct": b_ok,
                "pair_consistent": pair_ok,
            }
        )

    total = max(1, len(perms))

    def _flip_rate(choices: List[Optional[str]]) -> float:
        counts = collections.Counter(choices)
        modal = counts.most_common(1)[0][1] if counts else 0
        return (len(choices) - modal) / float(total)

    a_flip = _flip_rate(a_choices)
    b_flip = _flip_rate(b_choices)
    return {
        "n_permutations": len(perms),
        "a_accuracy": a_hits / float(total),
        "b_accuracy": b_hits / float(total),
        "pair_consistency": pair_hits / float(total),
        "a_flip_rate": a_flip,
        "b_flip_rate": b_flip,
        "flip_rate": 0.5 * (a_flip + b_flip),
        "permutations": records,
    }


# ---------------------------------------------------------------------------
# Sliding-Window Advisor Kill-Switch (Window = 50 calls)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _CallOutcome:
    latency_ratio: float
    is_timeout_or_429: bool
    model_correct: Optional[bool]
    local_correct: Optional[bool]


class AdvisorKillSwitch:
    """Monitors sliding window of last 50 advisor calls and trips when SLAs degrade."""

    def __init__(self, window_size: int = 50) -> None:
        self.window_size = max(1, int(window_size))
        self._window: Deque[_CallOutcome] = collections.deque(maxlen=self.window_size)
        self._since_p95_eval: int = 0
        self.consecutive_p95_breaches: int = 0
        self.tripped: bool = False
        self.trip_reason: Optional[str] = None
        self.total_calls: int = 0

    def reset(self) -> None:
        self._window.clear()
        self._since_p95_eval = 0
        self.consecutive_p95_breaches = 0
        self.tripped = False
        self.trip_reason = None
        self.total_calls = 0

    @staticmethod
    def _p95(values: Sequence[float]) -> float:
        if not values:
            return 0.0
        s = sorted(values)
        idx = min(len(s) - 1, max(0, math.ceil(0.95 * len(s)) - 1))
        return float(s[idx])

    def record(
        self,
        latency_ms: float,
        deadline_ms: float,
        is_timeout_or_429: bool = False,
        model_correct: Optional[bool] = True,
        local_correct: Optional[bool] = None,
    ) -> bool:
        """Record one advisor call outcome; returns True if kill-switch is tripped."""
        self.total_calls += 1
        ratio = float(latency_ms) / max(1.0, float(deadline_ms))
        self._window.append(
            _CallOutcome(
                latency_ratio=ratio,
                is_timeout_or_429=bool(is_timeout_or_429),
                model_correct=None if model_correct is None else bool(model_correct),
                local_correct=None if local_correct is None else bool(local_correct),
            )
        )
        self._since_p95_eval += 1

        if len(self._window) < self.window_size:
            return self.tripped

        # 1. p95 > 85% deadline for 2 consecutive windows
        if self._since_p95_eval >= self.window_size:
            self._since_p95_eval = 0
            p95_ratio = self._p95([c.latency_ratio for c in self._window])
            if p95_ratio > 0.85:
                self.consecutive_p95_breaches += 1
                if self.consecutive_p95_breaches >= 2 and not self.tripped:
                    self.tripped = True
                    self.trip_reason = "p95_deadline_breach_2_windows"
            else:
                self.consecutive_p95_breaches = 0

        # 2. timeout / 429 rate > 15% over sliding window
        err_rate = sum(1 for c in self._window if c.is_timeout_or_429) / float(len(self._window))
        if err_rate > 0.15 and not self.tripped:
            self.tripped = True
            self.trip_reason = "timeout_429_rate_exceeded"

        # 3. model accuracy strictly below local rules accuracy (only when paired ground-truth labels exist)
        paired = [c for c in self._window if c.model_correct is not None and c.local_correct is not None]
        if paired:
            model_acc = sum(1 for c in paired if c.model_correct) / float(len(paired))
            local_acc = sum(1 for c in paired if c.local_correct) / float(len(paired))
            if model_acc < local_acc and not self.tripped:
                self.tripped = True
                self.trip_reason = "accuracy_below_local_rules"

        return self.tripped

    def status(self) -> Dict[str, Any]:
        n = len(self._window)
        return {
            "tripped": self.tripped,
            "trip_reason": self.trip_reason,
            "window_count": n,
            "total_calls": self.total_calls,
            "consecutive_p95_breaches": self.consecutive_p95_breaches,
            "p95_latency_ratio": self._p95([c.latency_ratio for c in self._window]) if n else 0.0,
            "timeout_429_rate": (sum(1 for c in self._window if c.is_timeout_or_429) / float(n)) if n else 0.0,
        }


# ---------------------------------------------------------------------------
# HybridAdvisorPolicy (PolicyProtocol: V4A_HYBRID_ADV_OFF / V4B_HYBRID_ADV_ON)
# ---------------------------------------------------------------------------
class HybridAdvisorPolicy:
    """PolicyProtocol implementation pairing deterministic FSM backbone with gated advisor."""

    def __init__(
        self,
        advisor: Optional[SwarmAdvisor] = None,
        advisor_enabled: Optional[bool] = None,
        recipes: Optional[Dict[str, Recipe]] = None,
        domain: Optional[str] = None,
        tick_ms: int = 1000,
        max_stale_ticks: int = 0,
        ttl_ms: int = 2000,
    ) -> None:
        self._explicit_enabled = advisor_enabled
        self.advisor = advisor
        self.base_policy = FSMRulesPolicy(
            recipes=recipes,
            domain=domain,
            tick_ms=tick_ms,
            max_stale_ticks=max_stale_ticks,
            ttl_ms=ttl_ms,
        )
        self.kill_switch = AdvisorKillSwitch(window_size=50)
        self._decisions: int = 0
        self._advisor_calls: int = 0
        self._advisor_accepted: int = 0
        self._last_decision_ms: float = 0.0

    @property
    def advisor_enabled(self) -> bool:
        if self._explicit_enabled is not None:
            return bool(self._explicit_enabled)
        return is_advisor_enabled()

    @property
    def variant_id(self) -> str:
        return "V4B_HYBRID_ADV_ON" if self.advisor_enabled else "V4A_HYBRID_ADV_OFF"

    def reset(
        self,
        scenario_meta: Optional[Dict[str, Any]] = None,
        seed: int = 0,
        cache_mode: str = "cold",
    ) -> None:
        self.base_policy.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)
        self.kill_switch.reset()
        self._decisions = 0
        self._advisor_calls = 0
        self._advisor_accepted = 0
        self._last_decision_ms = 0.0

    def _active_recipes_for_obs(self, obs: ObservationEnvelope) -> Dict[str, Recipe]:
        if self.base_policy.recipes is not None:
            return dict(self.base_policy.recipes)
        from .fsm_rules import _scenario_a_recipes, _scenario_b_recipes, _scenario_c_recipes

        sid = obs.scenario_id
        if sid in ("ScenarioA", "A", "S1_TURN_MISSION", "S2_WALLCLOCK_DRIFT", "S4_PARTIAL_OBS", "S6_HIDDEN_REV_CONFLICT", "S7_HIDDEN_ACK_IFACE", "S8_HIDDEN_RESERVE_ONLY", "S12_FRONTIER_2D") or "swarm-hq" in obs.assets:
            return _scenario_a_recipes()
        if sid in ("ScenarioB1", "ScenarioB2", "B1", "B2"):
            return _scenario_b_recipes()
        if sid in ("ScenarioC", "C", "S3_IND_MAINT", "S5_HIDDEN_BREAKDOWN") or "fab-1" in obs.assets:
            return _scenario_c_recipes()
        return {}

    def _revalidate_override(
        self,
        obs: ObservationEnvelope,
        base_prop: Optional[ActionProposal],
        selected: str,
        outcome: Mapping[str, Any],
    ) -> Optional[ActionProposal]:
        if base_prop is not None and selected == base_prop.action_type:
            return base_prop
        if selected == "NOOP" or (obs.legal_options and selected not in obs.legal_options):
            return base_prop

        recipes = self._active_recipes_for_obs(obs)
        rec = recipes.get(selected)
        if rec is None:
            return base_prop

        from .verify_action import PlanResult, plan_result_to_proposal

        is_ind = any(k in obs.assets for k in ("fab-1", "main_shop")) or obs.scenario_id in (
            "ScenarioC", "S3_IND_MAINT", "S5_HIDDEN_BREAKDOWN", "S10_PARALLEL_PLANT_M6_16", "S11_SHIPYARD_PRIVATE_CHANNELS"
        )
        max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
        snap = envelope_to_snapshot(
            obs,
            tick_ms=self.base_policy.tick_ms,
            domain="industry" if is_ind else "mission",
            recipes=recipes,
            horizon_deadline=max_ticks,
        )
        vr = verify_action(snap, selected, recipes, max_stale_ticks=self.base_policy.max_stale_ticks)
        if not vr.ok:
            return base_prop

        origin = base_prop.origin if base_prop is not None else "operations"
        default_asset = base_prop.asset_id if base_prop is not None else next(iter(obs.assets.keys()), "swarm-hq")
        priority = base_prop.priority if base_prop is not None else 80
        synth_plan = PlanResult(
            status="FEASIBLE_OPTIMAL",
            first_action=selected,
            proposed_plan=(selected,),
            horizon_used=1,
            state_rev_used=obs.state_rev,
            model_rev_used=1,
            estimated_cost=(0.0, 0.0),
            abstention_reason=None,
        )
        rebuilt = plan_result_to_proposal(
            synth_plan,
            obs,
            recipes,
            origin=origin,
            default_asset_id=default_asset,
            tick_ms=self.base_policy.tick_ms,
            ttl_ms=self.base_policy.ttl_ms,
            priority=priority,
        )
        if rebuilt is None:
            return base_prop
        return ActionProposal(
            proposal_id=f"prop-adv-{obs.match_id}-r{obs.state_rev}-{selected}",
            origin=rebuilt.origin,
            asset_id=rebuilt.asset_id,
            action_type=rebuilt.action_type,
            params=dict(rebuilt.params),
            resource_req=dict(rebuilt.resource_req),
            precondition=dict(rebuilt.precondition),
            expected_rev=obs.state_rev,
            expires_at_tick=rebuilt.expires_at_tick,
            ttl_ms=rebuilt.ttl_ms,
            priority=rebuilt.priority,
            expected_post=dict(rebuilt.expected_post),
            evidence=dict(rebuilt.evidence),
            advisor_meta={
                "source": outcome.get("source"),
                "local_val_ms": outcome.get("local_val_ms"),
                "revalidated": True,
            },
        )

    def _record_and_select(
        self,
        obs: ObservationEnvelope,
        base_prop: Optional[ActionProposal],
        adv_obs: Observation,
        outcome: Mapping[str, Any],
    ) -> Optional[ActionProposal]:
        self._advisor_calls += 1
        reason = str(outcome.get("reason", ""))
        is_err = reason in ("timeout_fallback",) or reason.startswith("fallback:http_429")
        accepted = outcome.get("source") != "local_rule" and reason == "accepted"
        if accepted:
            self._advisor_accepted += 1
        self.kill_switch.record(
            latency_ms=float(outcome.get("provider_ms", 0.0)),
            deadline_ms=float(adv_obs.deadline_ms),
            is_timeout_or_429=is_err,
            model_correct=accepted if accepted else None,
            local_correct=None,
        )
        selected = outcome.get("selected")
        if accepted and selected:
            return self._revalidate_override(obs, base_prop, str(selected), outcome)
        return base_prop

    async def act_async(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        """Async decision path usable directly inside an active asyncio event loop."""
        t0 = time.perf_counter()
        base_prop = self.base_policy.act(obs)
        self._decisions += 1

        if not self.advisor_enabled or self.advisor is None or self.kill_switch.tripped:
            self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
            return base_prop

        adv_obs = envelope_to_advisor_observation(obs)
        model_id = _resolve_model_id(self.advisor, None)
        floor_ms = _min_admit_floor_ms(model_id)
        if adv_obs.deadline_ms < floor_ms or not adv_obs.legal_options:
            self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
            return base_prop

        is_irrev = bool(adv_obs.irreversible or adv_obs.state.get("irreversible", False))
        if hasattr(self.advisor, "effective_min_prob"):
            outcome = await run_safe_decision(
                adv_obs,
                self.advisor,
                model_id=model_id,
                min_prob=self.advisor.effective_min_prob(irreversible=is_irrev),
                irreversible=is_irrev,
            )
        else:
            outcome = await run_safe_decision(adv_obs, self.advisor, model_id=model_id)
        prop = self._record_and_select(obs, base_prop, adv_obs, outcome)
        self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
        return prop

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        t0 = time.perf_counter()
        base_prop = self.base_policy.act(obs)
        self._decisions += 1

        if not self.advisor_enabled or self.advisor is None or self.kill_switch.tripped:
            self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
            return base_prop

        adv_obs = envelope_to_advisor_observation(obs)
        model_id = _resolve_model_id(self.advisor, None)
        floor_ms = _min_admit_floor_ms(model_id)
        if adv_obs.deadline_ms < floor_ms or not adv_obs.legal_options:
            self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
            return base_prop

        is_irrev = bool(adv_obs.irreversible or adv_obs.state.get("irreversible", False))
        eff_min_prob = (
            self.advisor.effective_min_prob(irreversible=is_irrev)
            if hasattr(self.advisor, "effective_min_prob")
            else 0.85
        )

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            # Bridge safely in a worker thread rather than silently disabling advisor inside asyncio
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                fut = ex.submit(
                    asyncio.run,
                    run_safe_decision(
                        adv_obs,
                        self.advisor,
                        model_id=model_id,
                        min_prob=eff_min_prob,
                        irreversible=is_irrev,
                    ),
                )
                outcome = fut.result(timeout=max(0.2, adv_obs.deadline_ms / 1000.0 + 0.5))
        else:
            outcome = asyncio.run(
                run_safe_decision(
                    adv_obs,
                    self.advisor,
                    model_id=model_id,
                    min_prob=eff_min_prob,
                    irreversible=is_irrev,
                )
            )

        prop = self._record_and_select(obs, base_prop, adv_obs, outcome)
        self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
        return prop

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self.base_policy.on_receipt(receipt)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        base_tel = self.base_policy.telemetry_snapshot()
        base_tel.update(
            {
                "variant_id": self.variant_id,
                "advisor_enabled": self.advisor_enabled,
                "advisor_calls": self._advisor_calls,
                "advisor_accepted": self._advisor_accepted,
                "kill_switch": self.kill_switch.status(),
                "last_decision_ms": self._last_decision_ms,
            }
        )
        return base_tel


# ---------------------------------------------------------------------------
# Fixture Loader Helper
# ---------------------------------------------------------------------------
DEFAULT_FX_PATH = Path(__file__).resolve().parent.parent.parent / "fixtures" / "public" / "fx_01_11.json"


def load_fx_fixtures(path: str | Path = DEFAULT_FX_PATH) -> Dict[str, Dict[str, Any]]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return dict(raw.get("fixtures", {}))


def fixture_to_observation(fx: Mapping[str, Any]) -> Observation:
    return Observation(
        fixture_id=str(fx["fixture_id"]),
        revision=int(fx["revision"]),
        remaining_time_s=float(fx["remaining_time_s"]),
        phase=str(fx["phase"]),
        state=copy.deepcopy(dict(fx.get("state", {}))),
        legal_options=list(fx.get("legal_options", [])),
        deadline_ms=int(fx["deadline_ms"]),
        irreversible=bool(fx.get("irreversible", False)),
    )
