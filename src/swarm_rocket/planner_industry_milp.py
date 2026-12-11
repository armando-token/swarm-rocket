"""Resident prewarmed RTN MILP planner (highspy==1.16.1 + scipy.optimize.milp fallback + circuit breaker)."""

from __future__ import annotations

import math
import os
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Protocol, Set, Tuple, runtime_checkable

import numpy as np
from scipy import sparse
from scipy.optimize import Bounds, LinearConstraint, milp as scipy_milp

from .contracts import ActionProposal, ENERGY_KWH_TO_KJ, ObservationEnvelope, normalize_asset_status
from .fsm_rules import (
    FSMRulesPolicy,
    PolicyProtocol,
    _scenario_c_recipes,
    fsm_smart_rules,
)
from .verify_action import (
    Budget,
    DEFAULT_RECIPES_PATH,
    Goal,
    PlanResult,
    Recipe,
    Snapshot,
    diagnose_infeasibility,
    envelope_to_snapshot,
    load_recipes_yaml,
    plan_result_to_proposal,
    step_snapshot,
    verify_action,
)


@runtime_checkable
class SolverBackend(Protocol):
    """Optional external solver backend protocol (e.g. isolated ortools==9.15.6755)."""

    backend_name: str

    def warmup(self) -> float: ...

    def solve_lp_milp(
        self,
        c: np.ndarray,
        integrality: np.ndarray,
        lb: np.ndarray,
        ub: np.ndarray,
        a_csc: sparse.csc_matrix,
        row_lb: np.ndarray,
        row_ub: np.ndarray,
        time_limit_s: float,
    ) -> Tuple[str, Optional[np.ndarray]]: ...


def _effective_deadline(snap: Snapshot, goal: Goal) -> int:
    if goal.deadline_tick > 0:
        return min(snap.horizon_deadline, goal.deadline_tick)
    return snap.horizon_deadline


class ResidentMILPDaemon:
    """Resident prewarmed HiGHS MILP daemon with deterministic options, SciPy fallback, and circuit breaker."""

    def __init__(
        self,
        backend: str = "highspy",
        time_limit_ms: float = 50.0,
        horizon_cap: int = 6,
        tick_ms: int = 100,
        window_size: int = 20,
        cb_ratio_threshold: float = 0.70,
        max_consecutive_timeouts: int = 2,
        planner_mode: Optional[str] = None,
        external_backend: Optional[SolverBackend] = None,
    ) -> None:
        self.requested_backend = backend
        self._active_backend = backend
        self.time_limit_ms = float(time_limit_ms)
        self.horizon_cap = max(1, int(horizon_cap))
        self.tick_ms = max(1, int(tick_ms))
        self.window_size = max(1, int(window_size))
        self.cb_ratio_threshold = float(cb_ratio_threshold)
        self.max_consecutive_timeouts = max(0, int(max_consecutive_timeouts))
        self.planner_mode = planner_mode
        self.external_backend = external_backend

        self._highs: Any = None
        self._highspy_mod: Any = None
        self._warmed_up: bool = False
        self.warmup_ms: float = 0.0
        self.fallback_reason: Optional[str] = None

        self.recent_latencies_ms: Deque[float] = deque(maxlen=self.window_size)
        self.consecutive_timeouts: int = 0
        self.circuit_open: bool = False
        self.circuit_reason: Optional[str] = None
        self.solve_count: int = 0

    @property
    def active_backend(self) -> str:
        return self._active_backend

    @property
    def is_warmed_up(self) -> bool:
        return self._warmed_up

    def reset_circuit_breaker(self) -> None:
        self.recent_latencies_ms.clear()
        self.consecutive_timeouts = 0
        self.circuit_open = False
        self.circuit_reason = None

    def warm_p95_ms(self) -> float:
        if not self.recent_latencies_ms:
            return 0.0
        return float(np.percentile(list(self.recent_latencies_ms), 95))

    def record_latency(self, latency_ms: float) -> None:
        self.recent_latencies_ms.append(float(latency_ms))
        if len(self.recent_latencies_ms) >= self.window_size:
            p95 = self.warm_p95_ms()
            threshold = self.cb_ratio_threshold * float(self.tick_ms)
            if p95 > threshold:
                self.circuit_open = True
                self.circuit_reason = f"WARM_P95_EXCEEDED:{p95:.2f}ms>{threshold:.2f}ms"

    def _effective_planner_mode(self) -> str:
        if self.planner_mode is not None:
            return self.planner_mode
        return os.environ.get("PLANNER_MODE", "hybrid").strip().lower()

    def _init_highs(self) -> None:
        import highspy  # type: ignore

        h = highspy.Highs()
        h.setOptionValue("output_flag", False)
        h.setOptionValue("threads", 1)
        h.setOptionValue("parallel", "off")
        h.setOptionValue("random_seed", 0)
        h.setOptionValue("mip_rel_gap", 0.0)
        h.setOptionValue("time_limit", max(0.001, self.time_limit_ms / 1000.0))
        self._highspy_mod = highspy
        self._highs = h

    def warmup(self) -> float:
        """Prewarm trivial 1-variable model to eliminate cold-start penalty."""
        t0 = time.perf_counter()
        if self.external_backend is not None:
            self.warmup_ms = float(self.external_backend.warmup())
            self._active_backend = self.external_backend.backend_name
            self._warmed_up = True
            return self.warmup_ms

        if self.requested_backend == "highspy":
            try:
                self._init_highs()
                highspy = self._highspy_mod
                h = self._highs
                h.clearModel()
                lp = highspy.HighsLp()
                lp.num_col_ = 1
                lp.num_row_ = 1
                lp.col_cost_ = np.array([1.0], dtype=np.float64)
                lp.col_lower_ = np.array([0.0], dtype=np.float64)
                lp.col_upper_ = np.array([1.0], dtype=np.float64)
                lp.row_lower_ = np.array([0.0], dtype=np.float64)
                lp.row_upper_ = np.array([1.0], dtype=np.float64)
                lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
                lp.a_matrix_.start_ = np.array([0, 1], dtype=np.int32)
                lp.a_matrix_.index_ = np.array([0], dtype=np.int32)
                lp.a_matrix_.value_ = np.array([1.0], dtype=np.float64)
                lp.integrality_ = [highspy.HighsVarType.kInteger]
                h.passModel(lp)
                h.run()
                h.clearModel()
                self._active_backend = "highspy"
                self._warmed_up = True
                self.warmup_ms = (time.perf_counter() - t0) * 1000.0
                return self.warmup_ms
            except Exception as exc:
                self.fallback_reason = f"highspy_init_error:{exc}"
                self._active_backend = "scipy"
                self._highs = None

        # Warm up scipy.optimize.milp
        scipy_milp(
            c=np.array([1.0], dtype=np.float64),
            integrality=np.array([1], dtype=np.int32),
            bounds=Bounds(np.array([0.0]), np.array([1.0])),
            constraints=LinearConstraint(sparse.csc_matrix([[1.0]]), np.array([0.0]), np.array([1.0])),
            options={"time_limit": 1.0, "mip_rel_gap": 0.0},
        )
        self._active_backend = "scipy"
        self._warmed_up = True
        self.warmup_ms = (time.perf_counter() - t0) * 1000.0
        return self.warmup_ms

    def _solve_raw(
        self,
        c: np.ndarray,
        integrality: np.ndarray,
        lb: np.ndarray,
        ub: np.ndarray,
        a_csc: sparse.csc_matrix,
        row_lb: np.ndarray,
        row_ub: np.ndarray,
        time_limit_s: float,
        max_nodes: int = 20000,
    ) -> Tuple[str, Optional[np.ndarray]]:
        if not self._warmed_up:
            self.warmup()

        if self.external_backend is not None:
            return self.external_backend.solve_lp_milp(
                c, integrality, lb, ub, a_csc, row_lb, row_ub, time_limit_s
            )

        if self._active_backend == "highspy" and self._highs is not None:
            try:
                highspy = self._highspy_mod
                h = self._highs
                h.clearModel()
                h.setOptionValue("threads", 1)
                h.setOptionValue("parallel", "off")
                h.setOptionValue("random_seed", 0)
                h.setOptionValue("output_flag", False)
                h.setOptionValue("mip_rel_gap", 0.0)
                h.setOptionValue("mip_max_nodes", max(1, int(max_nodes)))
                h.setOptionValue("time_limit", max(0.0005, float(time_limit_s)))

                lp = highspy.HighsLp()
                lp.num_col_ = len(c)
                lp.num_row_ = len(row_lb)
                lp.col_cost_ = np.ascontiguousarray(c, dtype=np.float64)
                lp.col_lower_ = np.ascontiguousarray(lb, dtype=np.float64)
                lp.col_upper_ = np.ascontiguousarray(ub, dtype=np.float64)
                lp.row_lower_ = np.ascontiguousarray(row_lb, dtype=np.float64)
                lp.row_upper_ = np.ascontiguousarray(row_ub, dtype=np.float64)
                lp.a_matrix_.format_ = highspy.MatrixFormat.kColwise
                lp.a_matrix_.start_ = np.ascontiguousarray(a_csc.indptr, dtype=np.int32)
                lp.a_matrix_.index_ = np.ascontiguousarray(a_csc.indices, dtype=np.int32)
                lp.a_matrix_.value_ = np.ascontiguousarray(a_csc.data, dtype=np.float64)
                lp.integrality_ = [
                    highspy.HighsVarType.kInteger if v else highspy.HighsVarType.kContinuous
                    for v in integrality
                ]
                status_pass = h.passModel(lp)
                if status_pass == highspy.HighsStatus.kError:
                    raise RuntimeError("highspy passModel failed")

                h.run()
                ms = h.getModelStatus()
                info = h.getInfo()
                has_primal = int(info.primal_solution_status) == int(highspy.SolutionStatus.kSolutionStatusFeasible)

                if ms == highspy.HighsModelStatus.kOptimal:
                    sol = np.array(h.getSolution().col_value, dtype=np.float64)
                    return "OPTIMAL", sol
                if ms == highspy.HighsModelStatus.kTimeLimit:
                    if has_primal:
                        sol = np.array(h.getSolution().col_value, dtype=np.float64)
                        return "PARTIAL", sol
                    return "TIMEOUT", None
                if ms in (
                    highspy.HighsModelStatus.kInfeasible,
                    highspy.HighsModelStatus.kUnboundedOrInfeasible,
                ):
                    return "INFEASIBLE", None
                if has_primal:
                    sol = np.array(h.getSolution().col_value, dtype=np.float64)
                    return "PARTIAL", sol
                return "TIMEOUT", None
            except Exception as exc:
                self.fallback_reason = f"highspy_runtime_error:{exc}"
                self._active_backend = "scipy"
                self._highs = None

        # SciPy fallback (embedded HiGHS via scipy.optimize.milp)
        res = scipy_milp(
            c=c,
            integrality=integrality,
            bounds=Bounds(lb, ub),
            constraints=LinearConstraint(a_csc, row_lb, row_ub),
            options={"time_limit": max(0.001, float(time_limit_s)), "mip_rel_gap": 0.0},
        )
        if res.status == 0 and res.x is not None:
            return "OPTIMAL", np.asarray(res.x, dtype=np.float64)
        if res.status == 1:
            if res.x is not None:
                return "PARTIAL", np.asarray(res.x, dtype=np.float64)
            return "TIMEOUT", None
        if res.status == 2:
            return "INFEASIBLE", None
        if res.x is not None:
            return "PARTIAL", np.asarray(res.x, dtype=np.float64)
        return "TIMEOUT", None

    def solve(
        self,
        snap: Snapshot,
        goal: Goal,
        recipes: Dict[str, Recipe],
        budget: Optional[Budget] = None,
        max_actions_per_tick: Optional[int] = 1,
    ) -> PlanResult:
        """Build RTN MILP (no big-M), solve with HiGHS/SciPy, verify step 0, and apply circuit breaker."""
        t0 = time.perf_counter()
        b = budget or Budget(time_budget_ms=self.time_limit_ms, horizon_cap=self.horizon_cap)
        eff_horizon_cap = max(1, int(b.horizon_cap))
        eff_time_ms = float(b.time_budget_ms)
        eff_max_stale = int(b.max_stale_ticks)
        eff_allow_tent = bool(b.allow_tentative)
        eff_accept_partial = bool(b.accept_partial_incumbent)

        deadline = _effective_deadline(snap, goal)
        h_rem = max(0, deadline - snap.tick)
        diag = diagnose_infeasibility(snap, goal, recipes, max_stale_ticks=eff_max_stale)

        # Check circuit breaker or PLANNER_MODE=fsm_only
        mode_flag = self._effective_planner_mode()
        if mode_flag == "fsm_only" or self.circuit_open:
            reason = "PLANNER_MODE=fsm_only" if mode_flag == "fsm_only" else (self.circuit_reason or "CIRCUIT_OPEN")
            fb = fsm_smart_rules(snap, goal, recipes, b)
            return PlanResult(
                status=fb.status,
                first_action=fb.first_action,
                proposed_plan=fb.proposed_plan,
                horizon_used=fb.horizon_used,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=fb.estimated_cost,
                abstention_reason=fb.abstention_reason,
                diagnostics={
                    **fb.diagnostics,
                    "circuit_breaker_tripped": True,
                    "circuit_reason": reason,
                    "fallback": "fsm_smart_rules",
                },
            )

        res_dict = dict(snap.resources)
        rsv_dict = dict(snap.reserves)
        assets_dict = dict(snap.assets)
        caps_dict = dict(snap.capacities)
        ages_dict = dict(snap.obs_ages)

        cur_batches = res_dict.get("batches", 0)
        if goal.target_batches > 0 and cur_batches >= goal.target_batches:
            tie = res_dict.get("energy", 0) + res_dict.get("parts", 0) + res_dict.get("metal", 0)
            return PlanResult(
                status="FEASIBLE_OPTIMAL",
                first_action="NOOP",
                proposed_plan=("NOOP",),
                horizon_used=1,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(-cur_batches, snap.tick, -tie),
                abstention_reason=None,
                diagnostics=diag,
            )

        if h_rem <= 0:
            return PlanResult(
                status="INFEASIBLE",
                first_action=None,
                proposed_plan=(),
                horizon_used=0,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(-cur_batches, snap.tick, 0),
                abstention_reason=diag.get("explanation", "EXCEEDS_DEADLINE"),
                diagnostics=diag,
            )

        if eff_time_ms <= 0.0:
            self.consecutive_timeouts += 1
            if self.consecutive_timeouts > self.max_consecutive_timeouts:
                self.circuit_open = True
                self.circuit_reason = f"CONSECUTIVE_TIMEOUTS:{self.consecutive_timeouts}"
            fb = fsm_smart_rules(snap, goal, recipes, b)
            return PlanResult(
                status="TIMEOUT_NO_SOLUTION",
                first_action=fb.first_action,
                proposed_plan=fb.proposed_plan,
                horizon_used=fb.horizon_used,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=fb.estimated_cost,
                abstention_reason="TIMEOUT_NO_SOLUTION",
                diagnostics={
                    **diag,
                    "fallback": "fsm_smart_rules",
                    "circuit_breaker_tripped": self.circuit_open,
                },
            )

        H = min(eff_horizon_cap, h_rem)

        # Collect canonical resources, assets, and active industry recipes (excluding NOOP)
        res_keys_set: Set[str] = {"energy", "ore", "metal", "parts", "batches"}
        res_keys_set.update(k for k in res_dict.keys() if k != "energy_kj")
        res_keys_set.update(k for k in rsv_dict.keys() if k != "energy_kj")
        asset_keys_set: Set[str] = set(assets_dict.keys())
        active_recipes: List[Recipe] = []

        for rname in sorted(recipes.keys()):
            if rname == "NOOP":
                continue
            rec = recipes[rname]
            active_recipes.append(rec)
            for rk, _ in rec.inputs:
                res_keys_set.add(rk)
            for ok, _ in rec.outputs:
                res_keys_set.add(ok)
            if rec.asset is not None:
                asset_keys_set.add(rec.asset)
            if rec.sets_asset is not None:
                asset_keys_set.add(rec.sets_asset[0])

        res_keys = sorted(res_keys_set)
        asset_keys = sorted(asset_keys_set)

        # Detect stale recipes at t=0
        blocked_tentative: List[str] = []
        stale_recipe_names: Set[str] = set()
        for rec in active_recipes:
            stale = False
            if rec.asset is not None and rec.refreshes_asset != rec.asset:
                if ages_dict.get(rec.asset, 0) > eff_max_stale or assets_dict.get(rec.asset) == "UNKNOWN":
                    stale = True
            for rk, qty in rec.inputs:
                if qty > 0 and ages_dict.get(rk, 0) > eff_max_stale:
                    stale = True
            if stale:
                stale_recipe_names.add(rec.name)
                blocked_tentative.append(rec.name)

        if blocked_tentative:
            diag["blocked_tentative"] = list(blocked_tentative)

        # Build sparse RTN MILP variables (no big-M)
        # Variables:
        # 1. u[r_idx, t]: binary in {0, 1} for r in active_recipes, t in 0..H-1
        # 2. inv[k_idx, t]: continuous >= 0 for k in res_keys, t in 0..H
        # 3. active[a_idx, t]: continuous in [0, 1] for a in asset_keys, t in 0..H
        # 4. s_def: continuous >= 0 (deficit slack for goal.target_batches)
        n_r = len(active_recipes)
        n_k = len(res_keys)
        n_a = len(asset_keys)

        def u_var(ri: int, t: int) -> int:
            return ri * H + t

        inv_offset = n_r * H
        def inv_var(ki: int, t: int) -> int:
            return inv_offset + ki * (H + 1) + t

        act_offset = inv_offset + n_k * (H + 1)
        def act_var(ai: int, t: int) -> int:
            return act_offset + ai * (H + 1) + t

        s_def_var = act_offset + n_a * (H + 1)
        num_vars = s_def_var + 1

        c = np.zeros(num_vars, dtype=np.float64)
        integrality = np.zeros(num_vars, dtype=np.int32)
        lb = np.zeros(num_vars, dtype=np.float64)
        ub = np.full(num_vars, np.inf, dtype=np.float64)

        k_to_i = {k: i for i, k in enumerate(res_keys)}
        a_to_i = {a: i for i, a in enumerate(asset_keys)}
        energy_ki = k_to_i["energy"]
        batches_ki = k_to_i["batches"]

        # Precompute in-flight arrivals
        in_flight_out: Dict[Tuple[int, int], float] = {}
        in_flight_repair: Dict[Tuple[int, int], float] = {}
        in_flight_solar: Dict[int, float] = {}
        in_flight_busy: Dict[Tuple[int, int], int] = {}

        for job in snap.queues:
            if job.finish_tick <= snap.tick:
                continue
            rel_fin = job.finish_tick - snap.tick  # >= 1
            for t in range(H):
                if snap.tick + t < job.finish_tick and job.asset in a_to_i:
                    in_flight_busy[(a_to_i[job.asset], t)] = in_flight_busy.get((a_to_i[job.asset], t), 0) + 1
            if 1 <= rel_fin <= H:
                for ok, oqty in job.outputs:
                    if ok in k_to_i:
                        in_flight_out[(k_to_i[ok], rel_fin)] = in_flight_out.get((k_to_i[ok], rel_fin), 0.0) + float(oqty)
                if job.sets_asset is not None and job.sets_asset[1] == "ACTIVE" and job.sets_asset[0] in a_to_i:
                    in_flight_repair[(a_to_i[job.sets_asset[0]], rel_fin)] = (
                        in_flight_repair.get((a_to_i[job.sets_asset[0]], rel_fin), 0.0) + 1.0
                    )
                if job.solar_delta:
                    for t in range(rel_fin, H):
                        in_flight_solar[t] = in_flight_solar.get(t, 0.0) + float(job.solar_delta)

        # Determine which stale assets can ACTUALLY be refreshed given initial asset states
        actually_refreshable: Set[str] = set()
        for rec in active_recipes:
            if rec.asset is None:
                continue
            init_st = assets_dict.get(rec.asset, "OFFLINE")
            if rec.req_status is not None and init_st != rec.req_status:
                continue
            if rec.refreshes_asset is not None:
                actually_refreshable.add(rec.refreshes_asset)
            if rec.sets_asset is not None and rec.sets_asset[1] == "ACTIVE":
                actually_refreshable.add(rec.sets_asset[0])
        for (_, _), _v in in_flight_repair.items():
            pass
        for job in snap.queues:
            if job.finish_tick > snap.tick and job.sets_asset is not None and job.sets_asset[1] == "ACTIVE":
                actually_refreshable.add(job.sets_asset[0])

        for ri, rec in enumerate(active_recipes):
            is_stale = rec.name in stale_recipe_names
            req_st = rec.req_status
            asset_init_st = assets_dict.get(rec.asset, "OFFLINE") if rec.asset is not None else "ACTIVE"
            has_stale_input = any(
                qty > 0 and ages_dict.get(rk, 0) > eff_max_stale for rk, qty in rec.inputs
            )
            asset_can_refresh = rec.asset is not None and rec.asset in actually_refreshable
            for t in range(H):
                vi = u_var(ri, t)
                integrality[vi] = 1
                can_run = True
                if t + rec.duration > H:
                    can_run = False
                if rec.solar_delta > 0 and t + rec.duration >= H:
                    # Solar upgrade completing at terminal tick adds zero energy before horizon end
                    can_run = False
                if rec.asset is not None:
                    if req_st in ("DAMAGED", "OFFLINE") and asset_init_st != req_st:
                        can_run = False
                    if asset_init_st == "UNKNOWN" and not eff_allow_tent:
                        can_run = False
                if is_stale and not eff_allow_tent:
                    if has_stale_input or not asset_can_refresh or t == 0:
                        can_run = False
                ub[vi] = 1.0 if can_run else 0.0
                if is_stale and eff_allow_tent:
                    c[vi] = 0.01

        for ki, rk in enumerate(res_keys):
            init_val = float(res_dict.get(rk, 0))
            vi0 = inv_var(ki, 0)
            lb[vi0] = init_val
            ub[vi0] = init_val
            for t in range(1, H + 1):
                vi = inv_var(ki, t)
                lb[vi] = float(rsv_dict.get(rk, 0)) if rk != "batches" else 0.0
                if rk == "energy":
                    ub[vi] = float(max(snap.battery_cap, int(init_val)))
            if rk == "batches":
                c[inv_var(ki, H)] = -10000.0
                for t in range(1, H):
                    c[inv_var(ki, t)] = -20.0
            else:
                c[inv_var(ki, H)] = -2.0

        fixed_active_assets: Set[int] = set()
        for ai, aid in enumerate(asset_keys):
            init_st = assets_dict.get(aid, "OFFLINE")
            init_active = 1.0 if init_st == "ACTIVE" or (init_st == "UNKNOWN" and eff_allow_tent) else 0.0
            vi0 = act_var(ai, 0)
            lb[vi0] = init_active
            ub[vi0] = init_active
            if init_active == 1.0:
                fixed_active_assets.add(ai)
                for t in range(1, H + 1):
                    vi = act_var(ai, t)
                    lb[vi] = 1.0
                    ub[vi] = 1.0
            else:
                for t in range(1, H + 1):
                    vi = act_var(ai, t)
                    lb[vi] = 0.0
                    ub[vi] = 1.0
            if aid in ("main_shop", "main_shop_2", "assembler", "aux_unit"):
                c[act_var(ai, H)] = -6.0

        if goal.target_batches > 0:
            c[s_def_var] = 50000.0
        else:
            ub[s_def_var] = 0.0

        # Build constraint rows in COO format
        rows_idx: List[int] = []
        cols_idx: List[int] = []
        vals: List[float] = []
        row_lb: List[float] = []
        row_ub: List[float] = []

        def add_row(terms: List[Tuple[int, float]], r_lo: float, r_hi: float) -> None:
            r_id = len(row_lb)
            for col, val in terms:
                if val != 0.0:
                    rows_idx.append(r_id)
                    cols_idx.append(col)
                    vals.append(float(val))
            row_lb.append(float(r_lo))
            row_ub.append(float(r_hi))

        # 1. Pre-completion reserve floor at start of tick t
        for t in range(H):
            for ki, rk in enumerate(res_keys):
                in_terms: List[Tuple[int, float]] = [(inv_var(ki, t), 1.0)]
                has_input = False
                min_floor = float(rsv_dict.get(rk, 0))
                for ri, rec in enumerate(active_recipes):
                    qty = dict(rec.inputs).get(rk, 0)
                    if qty > 0:
                        in_terms.append((u_var(ri, t), -float(qty)))
                        has_input = True
                        if rec.allow_reserve_dip:
                            min_floor = 0.0
                if has_input:
                    add_row(in_terms, min_floor, np.inf)

        # 2. Inventory conservation (with inline solar generation for energy):
        #    Non-energy: I[k, t+1] = I[k, t] - inputs_t + outputs_finishing_at_t+1 + in_flight_out[k, t+1]
        #    Energy:     I[E, t+1] <= I[E, t] - inputs_t + outputs_finishing_at_t+1 + solar_t + in_flight_out[E, t+1]
        for t in range(H):
            for ki, rk in enumerate(res_keys):
                terms: List[Tuple[int, float]] = [
                    (inv_var(ki, t + 1), 1.0),
                    (inv_var(ki, t), -1.0),
                ]
                for ri, rec in enumerate(active_recipes):
                    in_qty = dict(rec.inputs).get(rk, 0)
                    if in_qty > 0:
                        terms.append((u_var(ri, t), float(in_qty)))
                    out_qty = dict(rec.outputs).get(rk, 0)
                    tau = t + 1 - rec.duration
                    if out_qty > 0 and tau >= 0:
                        terms.append((u_var(ri, tau), -float(out_qty)))
                rhs = in_flight_out.get((ki, t + 1), 0.0)
                if rk == "energy":
                    for ri, rec in enumerate(active_recipes):
                        if rec.solar_delta:
                            max_tau = t - rec.duration
                            for tau in range(0, max_tau + 1):
                                terms.append((u_var(ri, tau), -float(rec.solar_delta)))
                    rhs += float(snap.solar_gen) + in_flight_solar.get(t, 0.0)
                    add_row(terms, -np.inf, rhs)
                else:
                    add_row(terms, rhs, rhs)

        # 3. Asset state transition & capacity coupling (no big-M)
        for ai, aid in enumerate(asset_keys):
            cap = float(caps_dict.get(aid, 1))
            prod_recipes = [
                (ri, rec)
                for ri, rec in enumerate(active_recipes)
                if rec.asset == aid and (rec.req_status is None or rec.req_status == "ACTIVE")
            ]
            repair_recipes = [
                (ri, rec)
                for ri, rec in enumerate(active_recipes)
                if rec.asset == aid and rec.req_status in ("DAMAGED", "OFFLINE")
            ]
            is_fixed_active = ai in fixed_active_assets
            for t in range(H):
                if not is_fixed_active:
                    a_terms: List[Tuple[int, float]] = [
                        (act_var(ai, t + 1), 1.0),
                        (act_var(ai, t), -1.0),
                    ]
                    for ri, rec in enumerate(active_recipes):
                        if rec.sets_asset is not None and rec.sets_asset[0] == aid and rec.sets_asset[1] == "ACTIVE":
                            tau = t + 1 - rec.duration
                            if tau >= 0:
                                a_terms.append((u_var(ri, tau), -1.0))
                    rhs_a = in_flight_repair.get((ai, t + 1), 0.0)
                    add_row(a_terms, rhs_a, rhs_a)

                # Productive capacity: sum(running prod) + busy <= cap * active[a, t]
                busy_t = float(in_flight_busy.get((ai, t), 0))
                if prod_recipes or busy_t > 0:
                    if is_fixed_active:
                        p_terms = []
                        for ri, rec in prod_recipes:
                            for tau in range(max(0, t - rec.duration + 1), t + 1):
                                p_terms.append((u_var(ri, tau), 1.0))
                        if p_terms:
                            add_row(p_terms, -np.inf, cap - busy_t)
                    else:
                        p_terms = [(act_var(ai, t), -cap)]
                        for ri, rec in prod_recipes:
                            for tau in range(max(0, t - rec.duration + 1), t + 1):
                                p_terms.append((u_var(ri, tau), 1.0))
                        add_row(p_terms, -np.inf, -busy_t)

                # Repair/build mutual exclusion: sum(running repairs) + active[a, t] <= 1 - busy_t
                if repair_recipes and not is_fixed_active:
                    r_terms: List[Tuple[int, float]] = [(act_var(ai, t), 1.0)]
                    for ri, rec in repair_recipes:
                        for tau in range(max(0, t - rec.duration + 1), t + 1):
                            r_terms.append((u_var(ri, tau), 1.0))
                    add_row(r_terms, -np.inf, 1.0 - busy_t)

        # 4. Optional per-tick action concurrency limit (1 for sequential plants, >1/None for M=6 parallel)
        if max_actions_per_tick is not None and max_actions_per_tick > 0:
            for t in range(H):
                t_terms = [(u_var(ri, t), 1.0) for ri in range(n_r)]
                if t_terms:
                    add_row(t_terms, -np.inf, float(max_actions_per_tick))

        # 5. Target batches deficit slack
        if goal.target_batches > 0:
            add_row(
                [(inv_var(batches_ki, H), 1.0), (s_def_var, 1.0)],
                float(goal.target_batches),
                np.inf,
            )

        a_csc = sparse.coo_matrix(
            (np.asarray(vals, dtype=np.float64), (np.asarray(rows_idx, dtype=np.int32), np.asarray(cols_idx, dtype=np.int32))),
            shape=(len(row_lb), num_vars),
        ).tocsc()

        build_ms = (time.perf_counter() - t0) * 1000.0
        rem_time_s = max(0.001, (eff_time_ms - build_ms - 2.0) / 1000.0)

        sol_status, sol_x = self._solve_raw(
            c=c,
            integrality=integrality,
            lb=lb,
            ub=ub,
            a_csc=a_csc,
            row_lb=np.asarray(row_lb, dtype=np.float64),
            row_ub=np.asarray(row_ub, dtype=np.float64),
            time_limit_s=rem_time_s,
            max_nodes=b.max_deterministic_work,
        )
        total_ms = (time.perf_counter() - t0) * 1000.0
        self.solve_count += 1
        self.record_latency(total_ms)

        diag["solver_backend"] = self._active_backend
        diag["solve_ms"] = total_ms
        diag["build_ms"] = build_ms
        diag["warm_p95_ms"] = self.warm_p95_ms()

        if sol_status == "TIMEOUT" or sol_x is None:
            self.consecutive_timeouts += 1
            if self.consecutive_timeouts > self.max_consecutive_timeouts:
                self.circuit_open = True
                self.circuit_reason = f"CONSECUTIVE_TIMEOUTS:{self.consecutive_timeouts}"
            fb = fsm_smart_rules(snap, goal, recipes, b)
            return PlanResult(
                status="TIMEOUT_NO_SOLUTION",
                first_action=fb.first_action,
                proposed_plan=fb.proposed_plan,
                horizon_used=fb.horizon_used,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=fb.estimated_cost,
                abstention_reason="TIMEOUT_NO_SOLUTION",
                diagnostics={
                    **diag,
                    "fallback": "fsm_smart_rules",
                    "circuit_breaker_tripped": self.circuit_open,
                    "circuit_reason": self.circuit_reason,
                },
            )

        self.consecutive_timeouts = 0

        if sol_status == "INFEASIBLE":
            return PlanResult(
                status="INFEASIBLE",
                first_action=None,
                proposed_plan=(),
                horizon_used=0,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(-cur_batches, snap.tick, 0),
                abstention_reason=diag.get("explanation", "INFEASIBLE"),
                diagnostics=diag,
            )

        # Decode schedule from binary variables u[r, t]
        plan_seq: List[str] = []
        parallel_by_tick: List[List[str]] = []
        used_tentative = False
        for t in range(H):
            tick_acts = [
                active_recipes[ri].name
                for ri in range(n_r)
                if sol_x[u_var(ri, t)] > 0.5
            ]
            parallel_by_tick.append(tick_acts)
            if not tick_acts:
                plan_seq.append("NOOP")
            else:
                plan_seq.append(tick_acts[0])
                for act_n in tick_acts:
                    if act_n in stale_recipe_names:
                        used_tentative = True

        # Trim trailing NOOPs unless plan is all NOOPs
        while len(plan_seq) > 1 and plan_seq[-1] == "NOOP":
            plan_seq.pop()

        first_act = plan_seq[0] if plan_seq else "NOOP"
        diag["parallel_schedule"] = parallel_by_tick

        # Verify step 0 via exact integer verify_action (protects against HiGHS tolerance rounding)
        t0_acts = parallel_by_tick[0] if parallel_by_tick and parallel_by_tick[0] else ["NOOP"]
        cur_check = snap
        step0_ok = True
        for act_chk in t0_acts:
            vr0 = verify_action(cur_check, act_chk, recipes, max_stale_ticks=eff_max_stale)
            if not (vr0.ok or (eff_allow_tent and vr0.feasibility_class == "TENTATIVE_UNVERIFIED")):
                step0_ok = False
                break
            if vr0.feasibility_class == "TENTATIVE_UNVERIFIED":
                used_tentative = True
            cur_check = step_snapshot(cur_check, act_chk, recipes, advance_tick=False)

        if not step0_ok:
            fb = fsm_smart_rules(snap, goal, recipes, b)
            return PlanResult(
                status=fb.status,
                first_action=fb.first_action,
                proposed_plan=fb.proposed_plan,
                horizon_used=fb.horizon_used,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=fb.estimated_cost,
                abstention_reason="MILP_STEP0_VERIFICATION_FAILED",
                diagnostics={**diag, "fallback": "fsm_smart_rules"},
            )

        # Compute terminal batches & goal reachability from MILP solution
        term_batches = int(round(float(sol_x[inv_var(batches_ki, H)])))
        first_goal_tick = snap.tick + H
        if goal.target_batches > 0:
            for t in range(1, H + 1):
                if int(round(float(sol_x[inv_var(batches_ki, t)]))) >= goal.target_batches:
                    first_goal_tick = snap.tick + t
                    break
        tie_end = int(
            round(
                float(sol_x[inv_var(energy_ki, H)])
                + float(sol_x[inv_var(k_to_i["parts"], H)])
                + float(sol_x[inv_var(k_to_i["metal"], H)])
            )
        )
        est_cost = (-term_batches, first_goal_tick, -tie_end)

        # If partial timeout incumbent, compare against fsm_smart_rules
        if sol_status == "PARTIAL":
            if not eff_accept_partial:
                fb = fsm_smart_rules(snap, goal, recipes, b)
                return PlanResult(
                    status="TIMEOUT_NO_SOLUTION",
                    first_action=fb.first_action,
                    proposed_plan=fb.proposed_plan,
                    horizon_used=fb.horizon_used,
                    state_rev_used=snap.state_rev,
                    model_rev_used=snap.model_rev,
                    estimated_cost=fb.estimated_cost,
                    abstention_reason="TIMEOUT_NO_SOLUTION",
                    diagnostics={**diag, "fallback": "fsm_smart_rules"},
                )
            fb = fsm_smart_rules(snap, goal, recipes, b)
            if fb.estimated_cost < est_cost:
                return PlanResult(
                    status=fb.status,
                    first_action=fb.first_action,
                    proposed_plan=fb.proposed_plan,
                    horizon_used=fb.horizon_used,
                    state_rev_used=snap.state_rev,
                    model_rev_used=snap.model_rev,
                    estimated_cost=fb.estimated_cost,
                    abstention_reason=fb.abstention_reason,
                    diagnostics={**diag, "fallback": "fsm_smart_rules_better_incumbent"},
                )

        # Check if goal is actually reachable inside horizon
        goal_ok = goal.target_batches <= 0 or term_batches >= goal.target_batches
        if not goal_ok:
            # Goal cannot be met within horizon_deadline (e.g. F5)
            # Still return palliative verified action if one exists (e.g. PRODUCE_AUX), unless all NOOP
            has_productive = any(a != "NOOP" for a in plan_seq)
            if eff_horizon_cap < h_rem and has_productive:
                status = "TENTATIVE_UNVERIFIED" if used_tentative else "FEASIBLE_PARTIAL"
                return PlanResult(
                    status=status,
                    first_action=first_act,
                    proposed_plan=tuple(plan_seq),
                    horizon_used=len(plan_seq),
                    state_rev_used=snap.state_rev,
                    model_rev_used=snap.model_rev,
                    estimated_cost=est_cost,
                    abstention_reason=None,
                    diagnostics=diag,
                )
            return PlanResult(
                status="INFEASIBLE",
                first_action=first_act if has_productive else None,
                proposed_plan=tuple(plan_seq) if has_productive else (),
                horizon_used=len(plan_seq) if has_productive else 0,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=est_cost,
                abstention_reason=diag.get("explanation", "INFEASIBLE"),
                diagnostics={**diag, "feasible": False},
            )

        if used_tentative:
            out_status = "TENTATIVE_UNVERIFIED"
        elif sol_status == "PARTIAL":
            out_status = "FEASIBLE_PARTIAL"
        else:
            out_status = "FEASIBLE_OPTIMAL"

        return PlanResult(
            status=out_status,
            first_action=first_act,
            proposed_plan=tuple(plan_seq),
            horizon_used=len(plan_seq),
            state_rev_used=snap.state_rev,
            model_rev_used=snap.model_rev,
            estimated_cost=est_cost,
            abstention_reason=None,
            diagnostics=diag,
        )

    def solve_scenario_c(
        self,
        obs: ObservationEnvelope,
        max_stale_ticks: int = 0,
        time_budget_ms: Optional[float] = None,
        allow_tentative: bool = False,
        horizon_cap: int = 6,
        solar_output_override: Optional[int] = None,
        max_nodes: int = 2000,
    ) -> Optional[Tuple[str, str, Dict[str, float], Dict[str, Any], int, Dict[str, Any]]]:
        """Solve ScenarioC / S3_IND_MAINT / S5_HIDDEN_BREAKDOWN sustained-streak RTN MILP via HiGHS/SciPy.

        Returns None for wait/NOOP or when done; otherwise returns
        (action_type, asset_id, resource_req, expected_post, priority, diagnostics).
        """
        t0 = time.perf_counter()
        if obs.raw_state.get("done", False):
            return None

        max_ticks = int(obs.raw_state.get("max_ticks", 25))
        h_rem = max(0, max_ticks - int(obs.world_tick))
        if h_rem <= 0:
            return None

        sustained_ticks = int(obs.raw_state.get("sustained_ticks", 0))
        sustained_target = int(obs.raw_state.get("sustained_target", 5))
        need_more = max(0, sustained_target - sustained_ticks)
        if need_more == 0:
            return None

        # Non-fab damaged asset repair check first (e.g. miner-1 / refinery-1 / solar-1)
        energy = math.floor(float(obs.resources.get("energy_kj", 0.0)) / ENERGY_KWH_TO_KJ)
        energy_cap = max(
            energy,
            int(
                obs.raw_state.get(
                    "energy_cap",
                    math.floor(float(obs.resources.get("energy_cap_kj", 72000.0)) / ENERGY_KWH_TO_KJ),
                )
            ),
        )
        energy_res = max(1, math.ceil(float(obs.reserves.get("energy_kj", ENERGY_KWH_TO_KJ)) / ENERGY_KWH_TO_KJ))
        ore = math.floor(float(obs.resources.get("ore", obs.raw_state.get("ore", 0))))
        refined = math.floor(float(obs.resources.get("refined", obs.raw_state.get("refined", 0))))
        parts = math.floor(float(obs.resources.get("parts", obs.raw_state.get("parts", 0))))
        solar_arrays = max(1, math.floor(float(obs.resources.get("solar_arrays", obs.raw_state.get("solar_arrays", 1)))))
        if "solar_output" in obs.raw_state:
            solar_output = max(1, int(obs.raw_state["solar_output"]))
        elif solar_output_override is not None:
            solar_output = max(1, int(solar_output_override))
        elif energy_cap < 20:
            solar_output = max(2, int(round(4.0 * energy_cap / 20.0)))
        else:
            solar_output = 4

        for aux_aid in ("refinery-1", "miner-1", "solar-1"):
            st_aux = obs.assets.get(aux_aid)
            if st_aux is not None and normalize_asset_status(st_aux.availability) == "DAMAGED":
                if parts >= 1 and energy - 2 >= energy_res:
                    return (
                        "repair_asset",
                        aux_aid,
                        {"energy_kj": 2.0 * ENERGY_KWH_TO_KJ, "parts": 1.0},
                        {"availability": "IDLE", "fault_code": None},
                        95,
                        {"solver_backend": self._active_backend, "aux_repair": aux_aid},
                    )

        fab_st = obs.assets.get("fab-1")
        fab_norm = normalize_asset_status(fab_st.availability) if fab_st is not None else "OFFLINE"
        miner_st = obs.assets.get("miner-1")
        miner_ok = miner_st is not None and normalize_asset_status(miner_st.availability) == "ACTIVE"
        ref_st = obs.assets.get("refinery-1")
        ref_ok = ref_st is not None and normalize_asset_status(ref_st.availability) == "ACTIVE"

        rec_map = _scenario_c_recipes()
        snap = envelope_to_snapshot(obs, self.tick_ms, "industry", rec_map, max_ticks)

        # Action catalog: (name, asset, e_cost, ore_cost, ref_cost, part_cost, ore_out, ref_out, part_out, solar_out)
        actions = (
            ("mine_ore", "miner-1", 2, 0, 0, 0, 3, 0, 0, 0),
            ("refine_ore", "refinery-1", 3, 2, 0, 0, 0, 2, 0, 0),
            ("fabricate_part", "fab-1", 3, 0, 1, 0, 0, 0, 1, 0),
            ("expand_solar", "fab-1", 4, 0, 0, 2, 0, 0, 0, 1),
            ("repair_asset", "fab-1", 2, 0, 0, 1, 0, 0, 0, 0),
        )
        n_act = len(actions)
        H = min(max(1, int(horizon_cap)), h_rem)

        # Binary streak indicators:
        # y_cont = 1 iff continuing current streak from t=0 completes need_more (if need_more <= H)
        # y_full[s] = 1 iff a full sustained_target streak runs at s..s+sustained_target-1 (0 <= s <= H - sustained_target)
        has_cont = sustained_ticks > 0 and need_more <= H
        n_full = max(0, H - sustained_target + 1)

        def u_var(ai: int, t: int) -> int:
            return ai * H + t

        # Continuous inventories t = 0..H: 0:energy, 1:ore, 2:refined, 3:parts, 4:solar_arrays, 5:fab_active
        inv_off = n_act * H
        def inv_var(ki: int, t: int) -> int:
            return inv_off + ki * (H + 1) + t

        y_cont_var = inv_off + 6 * (H + 1)
        y_full_off = y_cont_var + (1 if has_cont else 0)
        ref_cap_var = y_full_off + n_full
        num_vars = ref_cap_var + 1

        c = np.zeros(num_vars, dtype=np.float64)
        integrality = np.zeros(num_vars, dtype=np.int32)
        lb = np.zeros(num_vars, dtype=np.float64)
        ub = np.full(num_vars, np.inf, dtype=np.float64)

        # Verify action availability at t=0
        t0_verified: Dict[str, bool] = {}
        for act_name, *_ in actions:
            vr = verify_action(snap, act_name, rec_map, max_stale_ticks=max_stale_ticks)
            t0_verified[act_name] = bool(vr.ok or (allow_tentative and vr.feasibility_class == "TENTATIVE_UNVERIFIED"))

        for ai, (act_name, *_) in enumerate(actions):
            for t in range(H):
                vi = u_var(ai, t)
                integrality[vi] = 1
                can_run = True
                if t == 0 and not t0_verified[act_name]:
                    can_run = False
                if act_name == "mine_ore" and not miner_ok:
                    can_run = False
                if act_name == "refine_ore" and not ref_ok:
                    can_run = False
                if act_name in ("fabricate_part", "expand_solar") and fab_norm not in ("ACTIVE", "DAMAGED"):
                    can_run = False
                if act_name == "repair_asset" and fab_norm != "DAMAGED":
                    can_run = False
                ub[vi] = 1.0 if can_run else 0.0

        init_invs = (float(energy), float(ore), float(refined), float(parts), float(solar_arrays), 1.0 if fab_norm == "ACTIVE" else 0.0)
        for ki, init_v in enumerate(init_invs):
            lb[inv_var(ki, 0)] = init_v
            ub[inv_var(ki, 0)] = init_v
            for t in range(1, H + 1):
                vi = inv_var(ki, t)
                if ki == 0:
                    lb[vi] = float(energy_res)
                    ub[vi] = float(energy_cap)
                elif ki == 4:
                    lb[vi] = float(solar_arrays)
                elif ki == 5:
                    lb[vi] = 0.0
                    ub[vi] = 1.0

        # Objective weights:
        # 1. Completing target streak dominates everything (preferring earliest completion tick)
        if has_cont:
            integrality[y_cont_var] = 1
            ub[y_cont_var] = 1.0
            c[y_cont_var] = -100000.0 + 200.0 * float(need_more)

        for s in range(n_full):
            vi = y_full_off + s
            integrality[vi] = 1
            ub[vi] = 1.0
            c[vi] = -100000.0 + 200.0 * float(s + sustained_target)

        # 2. Preparation objective when streak completes beyond H (or tie-breaking)
        ub[ref_cap_var] = float(sustained_target)
        c[ref_cap_var] = -120.0
        # Reward solar expansion strongly when solar_output * solar_arrays < 3
        solar_weight = -400.0 if (solar_output * solar_arrays < 3) else -10.0
        c[inv_var(4, H)] = solar_weight
        c[inv_var(5, H)] = -300.0  # fab_active at H
        c[inv_var(3, H)] = -50.0   # parts at H
        c[inv_var(0, H)] = -15.0   # energy margin at H
        c[inv_var(2, H)] = -5.0    # extra refined
        c[inv_var(1, H)] = -2.0    # ore
        # Slight preference for earlier fabrication when already part of a streak or surplus
        for t in range(H):
            c[u_var(2, t)] = -1.0

        rows_idx: List[int] = []
        cols_idx: List[int] = []
        vals: List[float] = []
        row_lb: List[float] = []
        row_ub: List[float] = []

        def add_row(terms: List[Tuple[int, float]], r_lo: float, r_hi: float) -> None:
            r_id = len(row_lb)
            for col, val in terms:
                if val != 0.0:
                    rows_idx.append(r_id)
                    cols_idx.append(col)
                    vals.append(float(val))
            row_lb.append(float(r_lo))
            row_ub.append(float(r_hi))

        for t in range(H):
            # 1 action per tick
            add_row([(u_var(ai, t), 1.0) for ai in range(n_act)], -np.inf, 1.0)

            # Pre-action energy reserve floor (>= energy_res)
            e_terms = [(inv_var(0, t), 1.0)]
            for ai, act in enumerate(actions):
                e_terms.append((u_var(ai, t), -float(act[2])))
            add_row(e_terms, float(energy_res), np.inf)

            # Energy conservation: E[t+1] <= E[t] - sum_E + solar_output * solar_arrays[t]
            ec_terms = [
                (inv_var(0, t + 1), 1.0),
                (inv_var(0, t), -1.0),
                (inv_var(4, t), -float(solar_output)),
            ]
            for ai, act in enumerate(actions):
                ec_terms.append((u_var(ai, t), float(act[2])))
            add_row(ec_terms, -np.inf, 0.0)

            # Ore, refined, parts, solar_arrays conservation
            for ki, in_idx, out_idx in ((1, 3, 6), (2, 4, 7), (3, 5, 8), (4, -1, 9)):
                k_terms = [(inv_var(ki, t + 1), 1.0), (inv_var(ki, t), -1.0)]
                for ai, act in enumerate(actions):
                    if in_idx >= 0 and act[in_idx]:
                        k_terms.append((u_var(ai, t), float(act[in_idx])))
                    if act[out_idx]:
                        k_terms.append((u_var(ai, t), -float(act[out_idx])))
                add_row(k_terms, 0.0, 0.0)

            # Pre-action ore/refined/parts availability (>= 0)
            add_row([(inv_var(1, t), 1.0), (u_var(1, t), -2.0)], 0.0, np.inf)
            add_row([(inv_var(2, t), 1.0), (u_var(2, t), -1.0)], 0.0, np.inf)
            add_row([(inv_var(3, t), 1.0), (u_var(3, t), -2.0), (u_var(4, t), -1.0)], 0.0, np.inf)

            # Fab-1 active coupling
            add_row([(inv_var(5, t + 1), 1.0), (inv_var(5, t), -1.0), (u_var(4, t), -1.0)], 0.0, 0.0)
            add_row([(u_var(2, t), 1.0), (u_var(3, t), 1.0), (inv_var(5, t), -1.0)], -np.inf, 0.0)
            add_row([(u_var(4, t), 1.0), (inv_var(5, t), 1.0)], -np.inf, 1.0)

        # Streak completion constraints: u_fab[t] >= sum of streak indicators covering tick t
        y_all: List[int] = ([y_cont_var] if has_cont else []) + [y_full_off + s for s in range(n_full)]
        if y_all:
            add_row([(yv, 1.0) for yv in y_all], -np.inf, 1.0)
            for t in range(H):
                cov: List[Tuple[int, float]] = [(u_var(2, t), 1.0)]
                if has_cont and t < need_more:
                    cov.append((y_cont_var, -1.0))
                for s in range(n_full):
                    if s <= t < s + sustained_target:
                        cov.append((y_full_off + s, -1.0))
                if len(cov) > 1:
                    add_row(cov, 0.0, np.inf)

        # ref_cap_var <= refined[H]
        add_row([(ref_cap_var, 1.0), (inv_var(2, H), -1.0)], -np.inf, 0.0)

        a_csc = sparse.coo_matrix(
            (np.asarray(vals, dtype=np.float64), (np.asarray(rows_idx, dtype=np.int32), np.asarray(cols_idx, dtype=np.int32))),
            shape=(len(row_lb), num_vars),
        ).tocsc()

        eff_budget_ms = float(time_budget_ms if time_budget_ms is not None else self.time_limit_ms)
        build_ms = (time.perf_counter() - t0) * 1000.0
        rem_time_s = max(0.001, (eff_budget_ms - build_ms - 2.0) / 1000.0)

        sol_status, sol_x = self._solve_raw(
            c=c,
            integrality=integrality,
            lb=lb,
            ub=ub,
            a_csc=a_csc,
            row_lb=np.asarray(row_lb, dtype=np.float64),
            row_ub=np.asarray(row_ub, dtype=np.float64),
            time_limit_s=rem_time_s,
            max_nodes=max_nodes,
        )
        total_ms = (time.perf_counter() - t0) * 1000.0
        self.solve_count += 1
        self.record_latency(total_ms)

        if sol_x is None or sol_status == "INFEASIBLE":
            return None

        chosen_idx: Optional[int] = None
        for ai in range(n_act):
            if sol_x[u_var(ai, 0)] > 0.5:
                chosen_idx = ai
                break

        if chosen_idx is None:
            return None

        act_name, asset_id, e_c, _, ref_c, part_c, *_ = actions[chosen_idx]
        vr0 = verify_action(snap, act_name, rec_map, max_stale_ticks=max_stale_ticks)
        if not (vr0.ok or (allow_tentative and vr0.feasibility_class == "TENTATIVE_UNVERIFIED")):
            return None

        req: Dict[str, float] = {"energy_kj": float(e_c) * ENERGY_KWH_TO_KJ}
        if act_name == "refine_ore":
            req["ore"] = 2.0
        elif act_name == "fabricate_part":
            req["refined"] = float(ref_c)
        elif act_name in ("expand_solar", "repair_asset"):
            req["parts"] = float(part_c)

        exp_post: Dict[str, Any] = {}
        prio = 85
        if act_name == "repair_asset":
            exp_post = {"availability": "IDLE", "fault_code": None}
            prio = 95
        elif act_name == "expand_solar":
            exp_post = {"solar_arrays": solar_arrays + 1}
            prio = 88

        diag = {
            "solver_backend": self._active_backend,
            "solve_ms": total_ms,
            "warm_p95_ms": self.warm_p95_ms(),
            "horizon_used": H,
            "sol_status": sol_status,
        }
        return act_name, asset_id, req, exp_post, prio, diag


_DEFAULT_DAEMON: Optional[ResidentMILPDaemon] = None


def get_resident_milp_daemon() -> ResidentMILPDaemon:
    global _DEFAULT_DAEMON
    if _DEFAULT_DAEMON is None:
        _DEFAULT_DAEMON = ResidentMILPDaemon()
        _DEFAULT_DAEMON.warmup()
    return _DEFAULT_DAEMON


def solve_industry_milp(
    snap: Snapshot,
    goal: Goal,
    recipes: Dict[str, Recipe],
    budget: Optional[Budget] = None,
    daemon: Optional[ResidentMILPDaemon] = None,
    max_actions_per_tick: Optional[int] = 1,
) -> PlanResult:
    """Solve industrial RTN scheduling using a prewarmed ResidentMILPDaemon."""
    d = daemon if daemon is not None else get_resident_milp_daemon()
    return d.solve(snap, goal, recipes, budget=budget, max_actions_per_tick=max_actions_per_tick)


class RHCMILPPolicy:
    """PolicyProtocol implementation backed by ResidentMILPDaemon RTN MILP."""

    def __init__(
        self,
        variant_id: str = "V2_RHC_MILP",
        recipes: Optional[Dict[str, Recipe]] = None,
        domain: Optional[str] = None,
        tick_ms: int = 1000,
        max_stale_ticks: int = 0,
        ttl_ms: int = 2000,
        horizon_cap: int = 6,
        time_limit_ms: Optional[float] = None,
        max_deterministic_work: int = 2000,
        allow_tentative: bool = False,
        daemon: Optional[ResidentMILPDaemon] = None,
    ) -> None:
        self.variant_id = variant_id
        self.recipes = recipes
        self.domain = domain
        self.tick_ms = tick_ms
        self.max_stale_ticks = max_stale_ticks
        self.ttl_ms = ttl_ms
        self.horizon_cap = horizon_cap
        self._explicit_time_limit_ms: Optional[float] = (
            float(time_limit_ms) if time_limit_ms is not None else None
        )
        eff_time = (
            self._explicit_time_limit_ms
            if self._explicit_time_limit_ms is not None
            else min(200.0, max(50.0, 0.25 * float(tick_ms)))
        )
        self.time_limit_ms: float = eff_time
        self.max_deterministic_work = max(1, int(max_deterministic_work))
        self.allow_tentative = allow_tentative
        self.daemon = daemon or ResidentMILPDaemon(
            time_limit_ms=eff_time,
            horizon_cap=horizon_cap,
            tick_ms=tick_ms,
        )
        self.daemon.warmup()
        self._all_yaml_recipes: Optional[Dict[str, Dict[str, Recipe]]] = None
        self._fsm_fallback = FSMRulesPolicy(
            recipes=recipes,
            domain=domain,
            tick_ms=tick_ms,
            max_stale_ticks=max_stale_ticks,
            ttl_ms=ttl_ms,
        )
        self._scenario_meta: Dict[str, Any] = {}
        self._seed: int = 0
        self._cache_mode: str = "cold"
        self._decisions: int = 0
        self._accepted: int = 0
        self._rejected: int = 0
        self._verifier_violations: int = 0
        self._last_decision_ms: float = 0.0
        self._last_receipt: Optional[Dict[str, Any]] = None
        self._last_plan: Optional[PlanResult] = None
        self._prev_obs_tick: Optional[int] = None
        self._prev_energy: Optional[int] = None
        self._prev_solar_arrays: int = 1
        self._prev_action_e_cost: int = 0
        self._inferred_solar_output: Optional[int] = None

    def _get_yaml_recipes(self, dom: str) -> Dict[str, Recipe]:
        if self._all_yaml_recipes is None:
            self._all_yaml_recipes = load_recipes_yaml(DEFAULT_RECIPES_PATH)
        return self._all_yaml_recipes[dom]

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
        self._accepted = 0
        self._rejected = 0
        self._verifier_violations = 0
        self._last_decision_ms = 0.0
        self._last_receipt = None
        self._last_plan = None
        self._prev_obs_tick = None
        self._prev_energy = None
        self._prev_solar_arrays = 1
        self._prev_action_e_cost = 0
        self._inferred_solar_output = None
        self._fsm_fallback.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)
        if not self.daemon.is_warmed_up:
            self.daemon.warmup()

    def _effective_time_limit_ms(self) -> float:
        if self._explicit_time_limit_ms is not None:
            return self._explicit_time_limit_ms
        return min(200.0, max(50.0, 0.25 * float(self.tick_ms)))

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        t0 = time.perf_counter()
        prop: Optional[ActionProposal] = None
        plan_res: Optional[PlanResult] = None
        eff_time_ms = self._effective_time_limit_ms()
        self.time_limit_ms = eff_time_ms

        if self.recipes is not None and self.domain == "industry":
            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
            snap = envelope_to_snapshot(obs, self.tick_ms, "industry", self.recipes, max_ticks)
            goal = Goal(
                target_batches=int(obs.raw_state.get("target_batches", 6)),
                deadline_tick=max_ticks,
            )
            budget = Budget(
                time_budget_ms=eff_time_ms,
                horizon_cap=self.horizon_cap,
                max_stale_ticks=self.max_stale_ticks,
                allow_tentative=self.allow_tentative,
            )
            plan_res = self.daemon.solve(snap, goal, self.recipes, budget=budget)
            prop = plan_result_to_proposal(
                plan_res,
                obs,
                self.recipes,
                origin=obs.unit_id,
                default_asset_id=next(iter(obs.assets.keys()), "main_shop"),
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )
        elif obs.scenario_id in ("ScenarioC", "S3_IND_MAINT", "S5_HIDDEN_BREAKDOWN") or "fab-1" in obs.assets:
            cur_e = math.floor(float(obs.resources.get("energy_kj", 0.0)) / ENERGY_KWH_TO_KJ)
            e_cap = int(
                obs.raw_state.get(
                    "energy_cap",
                    math.floor(float(obs.resources.get("energy_cap_kj", 72000.0)) / ENERGY_KWH_TO_KJ),
                )
            )
            cur_sa = max(1, math.floor(float(obs.resources.get("solar_arrays", obs.raw_state.get("solar_arrays", 1)))))
            if "solar_output" in obs.raw_state:
                self._inferred_solar_output = max(1, int(obs.raw_state["solar_output"]))
            elif self._prev_obs_tick is not None and obs.world_tick == self._prev_obs_tick + 1 and self._prev_energy is not None:
                if cur_e < e_cap:
                    gain = cur_e - (self._prev_energy - self._prev_action_e_cost)
                    if gain >= 1:
                        self._inferred_solar_output = max(1, int(round(gain / max(1, self._prev_solar_arrays))))
            if "solar_output" not in obs.raw_state and e_cap < 20:
                scaled_s = max(2, int(round(4.0 * e_cap / 20.0)))
                self._inferred_solar_output = (
                    scaled_s if self._inferred_solar_output is None else min(self._inferred_solar_output, scaled_s)
                )

            mode_flag = self.daemon._effective_planner_mode()
            if mode_flag == "fsm_only" or self.daemon.circuit_open:
                prop = self._fsm_fallback.act(obs)
            else:
                res_c = self.daemon.solve_scenario_c(
                    obs,
                    max_stale_ticks=self.max_stale_ticks,
                    time_budget_ms=eff_time_ms,
                    allow_tentative=self.allow_tentative,
                    horizon_cap=self.horizon_cap,
                    solar_output_override=self._inferred_solar_output,
                    max_nodes=self.max_deterministic_work,
                )
                if res_c is not None:
                    act_name, asset_id, req, exp_post, prio, diag = res_c
                    expires = int(obs.world_tick) + max(
                        1, int(math.ceil(self.ttl_ms / max(1, self.tick_ms)))
                    )
                    prop = ActionProposal(
                        proposal_id=f"prop-{obs.match_id}-r{obs.state_rev}-{act_name}",
                        origin=obs.unit_id,
                        asset_id=asset_id,
                        action_type=act_name,
                        params={},
                        resource_req=req,
                        precondition={"state_rev": obs.state_rev, "phase": obs.phase},
                        expected_rev=obs.state_rev,
                        expires_at_tick=expires,
                        ttl_ms=self.ttl_ms,
                        priority=prio,
                        expected_post=exp_post,
                        evidence=diag,
                    )
                else:
                    prop = None

            self._prev_obs_tick = int(obs.world_tick)
            self._prev_energy = cur_e
            self._prev_solar_arrays = cur_sa
            self._prev_action_e_cost = (
                int(round(prop.resource_req.get("energy_kj", 0.0) / ENERGY_KWH_TO_KJ))
                if prop is not None
                else 0
            )
        elif "main_shop" in obs.assets or "extractor" in obs.assets or "aux_unit" in obs.assets:
            rec_map = self._get_yaml_recipes("industry")
            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
            snap = envelope_to_snapshot(obs, self.tick_ms, "industry", rec_map, max_ticks)
            goal = Goal(
                target_batches=int(obs.raw_state.get("target_batches", 6)),
                deadline_tick=max_ticks,
            )
            budget = Budget(
                time_budget_ms=eff_time_ms,
                horizon_cap=self.horizon_cap,
                max_stale_ticks=self.max_stale_ticks,
                allow_tentative=self.allow_tentative,
            )
            plan_res = self.daemon.solve(snap, goal, rec_map, budget=budget)
            prop = plan_result_to_proposal(
                plan_res,
                obs,
                rec_map,
                origin=obs.unit_id,
                default_asset_id=next(iter(obs.assets.keys()), "main_shop"),
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )
        else:
            from .planner_mission_astar import RHCAStarPolicy

            astar_pol = RHCAStarPolicy(
                recipes=self.recipes,
                domain=self.domain,
                tick_ms=self.tick_ms,
                max_stale_ticks=self.max_stale_ticks,
                ttl_ms=self.ttl_ms,
            )
            prop = astar_pol.act(obs)

        self._last_plan = plan_res
        self._decisions += 1
        self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
        return prop

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self._last_receipt = dict(receipt)
        st = str(receipt.get("state", ""))
        if st in ("ACCEPTED", "COMMITTED", "RECONCILED_APPLIED"):
            self._accepted += 1
        elif st.startswith("REJECTED") or st.startswith("LOCAL_REJECT") or st in ("EXPIRED", "RECONCILED_NOT_APPLIED"):
            self._rejected += 1

    def telemetry_snapshot(self) -> Dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "seed": self._seed,
            "cache_mode": self._cache_mode,
            "decisions": self._decisions,
            "accepted": self._accepted,
            "rejected": self._rejected,
            "verifier_violations": self._verifier_violations,
            "last_decision_ms": self._last_decision_ms,
            "last_receipt": self._last_receipt,
            "warm_p95_ms": self.daemon.warm_p95_ms(),
            "circuit_open": self.daemon.circuit_open,
            "circuit_reason": self.daemon.circuit_reason,
            "solver_backend": self.daemon.active_backend,
            "last_plan_status": self._last_plan.status if self._last_plan else None,
        }


assert isinstance(RHCMILPPolicy(), PolicyProtocol)
