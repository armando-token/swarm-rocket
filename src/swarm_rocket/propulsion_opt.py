"""Multi-stage Tsiolkovsky propulsion & engine optimizer (Phase 3 / Pillar 1).

Uses canonical SI units (kg, m, s, N, Pa, m/s, kg/m^3) and combines discrete
stage/engine enumeration with an analytical Lagrange warm-start and SLSQP
continuous refinement to converge in < 10 ms.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from scipy.optimize import minimize

from .contracts import to_json_compatible

G0_MS2: float = 9.80665


@dataclass(frozen=True)
class EngineSpec:
    """Parametric rocket / spacecraft engine specification in SI units."""

    engine_class: str
    isp_s: float
    twr_engine: float
    structural_ratio: float
    cost_per_kg: float
    density_kg_m3: float
    reusable: bool = False
    isru_compatible: bool = False
    isp_sl_s: Optional[float] = None

    def effective_isp_s(self, is_first_stage: bool = False) -> float:
        if is_first_stage and self.isp_sl_s is not None:
            # Blend sea-level and vacuum Isp over first-stage ascent burn
            return 0.35 * self.isp_sl_s + 0.65 * self.isp_s
        return self.isp_s

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


DEFAULT_ENGINE_CATALOG: Dict[str, EngineSpec] = {
    "Kerolox": EngineSpec(
        engine_class="Kerolox",
        isp_s=330.0,
        isp_sl_s=285.0,
        twr_engine=95.0,
        structural_ratio=0.065,
        cost_per_kg=12.0,
        density_kg_m3=1030.0,
        reusable=False,
        isru_compatible=False,
    ),
    "Methalox": EngineSpec(
        engine_class="Methalox",
        isp_s=368.0,
        isp_sl_s=325.0,
        twr_engine=82.0,
        structural_ratio=0.075,
        cost_per_kg=14.0,
        density_kg_m3=830.0,
        reusable=True,
        isru_compatible=True,
    ),
    "Hydrolox": EngineSpec(
        engine_class="Hydrolox",
        isp_s=452.0,
        isp_sl_s=366.0,
        twr_engine=58.0,
        structural_ratio=0.110,
        cost_per_kg=24.0,
        density_kg_m3=360.0,
        reusable=False,
        isru_compatible=True,
    ),
    "NTR": EngineSpec(
        engine_class="NTR",
        isp_s=900.0,
        isp_sl_s=450.0,
        twr_engine=7.5,
        structural_ratio=0.160,
        cost_per_kg=120.0,
        density_kg_m3=71.0,
        reusable=True,
        isru_compatible=True,
    ),
    "SEP": EngineSpec(
        engine_class="SEP",
        isp_s=3200.0,
        isp_sl_s=3200.0,
        twr_engine=0.0025,
        structural_ratio=0.220,
        cost_per_kg=250.0,
        density_kg_m3=1600.0,
        reusable=True,
        isru_compatible=False,
    ),
}


@dataclass(frozen=True)
class MissionPropulsionSpec:
    """Mission requirements and vehicle constraints for propulsion optimization."""

    payload_mass_kg: float
    delta_v_req_ms: float
    delta_v_grav_ms: float = 0.0
    delta_v_drag_ms: float = 0.0
    stage_counts: Tuple[int, ...] = (1, 2, 3, 4)
    twr_min_first: float = 1.20
    twr_max_first: float = 2.40
    twr_min_upper: float = 0.45
    twr_max_upper: float = 1.80
    stage_twr_bounds: Optional[Tuple[Tuple[float, float], ...]] = None
    local_gravity_ms2: float = G0_MS2
    q_max_pa: float = 35_000.0
    heat_shield_mass_fraction: float = 0.0
    objective: str = "min_mass"  # "min_mass" | "min_cost" | "balanced"
    require_reusable: bool = False
    require_isru: bool = False
    allowed_engines: Optional[Tuple[str, ...]] = None

    @property
    def total_delta_v_required_ms(self) -> float:
        return float(self.delta_v_req_ms + self.delta_v_grav_ms + self.delta_v_drag_ms)

    def twr_bounds_for_stage(self, stage_idx: int, num_stages: int) -> Tuple[float, float]:
        if self.stage_twr_bounds is not None and stage_idx < len(self.stage_twr_bounds):
            lo, hi = self.stage_twr_bounds[stage_idx]
            return (float(lo), float(hi))
        if stage_idx == 0:
            return (float(self.twr_min_first), float(self.twr_max_first))
        return (float(self.twr_min_upper), float(self.twr_max_upper))


@dataclass(frozen=True)
class StageDesign:
    """Optimized physical parameters for a single rocket stage (0 = bottom/launch)."""

    stage_index: int
    engine_class: str
    isp_s: float
    twr: float
    thrust_n: float
    m0_kg: float
    mf_kg: float
    propellant_mass_kg: float
    structural_mass_kg: float
    engine_mass_kg: float
    heat_shield_mass_kg: float
    payload_above_kg: float
    structural_ratio: float
    propellant_fraction: float
    tank_volume_m3: float
    delta_v_ms: float
    burn_time_s: float
    stage_cost: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class PropulsionDesignResult:
    """Complete multi-stage vehicle optimization outcome."""

    feasible: bool
    num_stages: int
    stages: Tuple[StageDesign, ...]
    m0_kg: float
    total_dry_mass_kg: float
    total_propellant_kg: float
    total_cost: float
    total_delta_v_ms: float
    required_delta_v_ms: float
    estimated_max_q_pa: float
    objective: str
    method: str
    solve_time_ms: float
    candidates_evaluated: int

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def estimate_stage0_max_q_pa(
    twr_first: float,
    engine_isp_s: float,
    q_ref_pa: float = 28_000.0,
) -> float:
    """Fast analytical Max-Q estimator for first-stage ascent as a function of liftoff TWR.

    Higher liftoff TWR accelerates the vehicle deeper in the dense lower
    atmosphere, raising peak dynamic pressure roughly as ((TWR - 0.85)/0.55)^1.15.
    """
    net_accel_ratio = max(0.05, float(twr_first) - 0.85)
    isp_factor = 330.0 / max(200.0, float(engine_isp_s))
    return float(q_ref_pa * ((net_accel_ratio / 0.55) ** 1.15) * (0.90 + 0.10 * isp_factor))


def _eval_stages_fast(
    dv_seq: Sequence[float],
    twr_seq: Sequence[float],
    isp_seq: Sequence[float],
    eps_seq: Sequence[float],
    twr_eng_seq: Sequence[float],
    cost_seq: Sequence[float],
    payload_mass_kg: float,
    heat_shield_fraction: float,
    local_gravity_ms2: float,
) -> Tuple[bool, float, float, List[float], List[float], List[float], List[float], List[float]]:
    """Closed-form top-down mass evaluation for N stages using fast scalar math.

    For stage k carrying upper mass m_upper_k:
      R_k = exp(dv_k / (isp_k * g0))
      m_prop_k = (1 - 1/R_k) * m0_k
      m_struct_k = (eps_k / (1 - eps_k)) * m_prop_k
      m_eng_k = beta_k * m0_k, where beta_k = (twr_k * g_local) / (twr_eng_k * g0)
      m_upper_k / m0_k = (1/R_k - eps_k)/(1 - eps_k) - beta_k
    """
    n = len(dv_seq)
    g_ratio = local_gravity_ms2 / G0_MS2
    inv_r = [0.0] * n
    beta = [0.0] * n
    pr = [0.0] * n
    violation = 0.0

    for k in range(n):
        ve_k = isp_seq[k] * G0_MS2
        arg = dv_seq[k] / ve_k
        if arg < 0.0:
            arg = 0.0
        elif arg > 12.0:
            arg = 12.0
        ir = math.exp(-arg)
        inv_r[k] = ir
        bk = (twr_seq[k] * g_ratio) / max(twr_eng_seq[k], 1e-6)
        beta[k] = bk
        ek = eps_seq[k]
        p_k = (ir - ek) / (1.0 - ek) - bk
        pr[k] = p_k
        if p_k <= 1e-4:
            violation += 1e-4 - p_k

    if violation > 0.0:
        zeros = [0.0] * n
        return False, 1e12 * (1.0 + violation * 100.0), 1e12, zeros, zeros, zeros, zeros, zeros

    m0_arr = [0.0] * n
    m_prop_arr = [0.0] * n
    m_struct_arr = [0.0] * n
    m_eng_arr = [0.0] * n
    m_upper_arr = [0.0] * n

    heat_shield = payload_mass_kg * max(0.0, heat_shield_fraction)
    m_upper = payload_mass_kg + heat_shield
    total_cost = 0.0
    for k in range(n - 1, -1, -1):
        m_upper_arr[k] = m_upper
        m0_k = m_upper / pr[k]
        m0_arr[k] = m0_k
        m_prop_k = m0_k * (1.0 - inv_r[k])
        ek = eps_seq[k]
        m_struct_k = m_prop_k * (ek / (1.0 - ek))
        m_eng_k = m0_k * beta[k]
        m_prop_arr[k] = m_prop_k
        m_struct_arr[k] = m_struct_k
        m_eng_arr[k] = m_eng_k
        total_cost += (m_struct_k + m_eng_k) * cost_seq[k] + m_prop_k * (0.08 * cost_seq[k])
        m_upper = m0_k

    return True, m0_arr[0], total_cost, m0_arr, m_prop_arr, m_struct_arr, m_eng_arr, m_upper_arr


def lagrange_warm_start_dv(
    dv_total: float,
    isp_arr: Sequence[float] | np.ndarray,
    eps_arr: Sequence[float] | np.ndarray,
    twr_mid: Sequence[float] | np.ndarray,
    twr_eng_arr: Sequence[float] | np.ndarray,
    g_local: float,
) -> np.ndarray:
    """Analytical Lagrange-inspired multi-stage delta-v split warm-start (pure-float fast path)."""
    n = len(isp_arr)
    if n == 1:
        return np.array([dv_total], dtype=np.float64)

    g_ratio = g_local / G0_MS2
    ve = [float(isp_arr[k]) * G0_MS2 for k in range(n)]
    eps_eff = [0.0] * n
    dv_max_sum = 0.0
    ve_mean = 0.0
    for k in range(n):
        bk = (float(twr_mid[k]) * g_ratio) / max(float(twr_eng_arr[k]), 1e-6)
        ee = float(eps_arr[k]) + (1.0 - float(eps_arr[k])) * bk
        if ee < 0.02:
            ee = 0.02
        elif ee > 0.85:
            ee = 0.85
        eps_eff[k] = ee
        cap = min(0.95, ee + 0.03)
        dv_max_sum += ve[k] * math.log(1.0 / cap)
        ve_mean += ve[k]
    ve_mean /= float(n)

    if dv_max_sum <= dv_total:
        w = [ve[k] * (1.0 - eps_eff[k]) for k in range(n)]
        ws = sum(w)
        return np.array([dv_total * wk / ws for wk in w], dtype=np.float64)

    def _sum_dv(u: float) -> Tuple[float, List[float]]:
        s = 0.0
        dvs = [0.0] * n
        for k in range(n):
            ee = eps_eff[k]
            rk = (1.0 - 1.0 / (u * (ve[k] / ve_mean))) / ee
            hi_r = 0.96 / ee
            if rk < 1.02:
                rk = 1.02
            elif rk > hi_r:
                rk = hi_r
            dvk = ve[k] * math.log(rk)
            dvs[k] = dvk
            s += dvk
        return s, dvs

    lo_u, hi_u = 1.0001, 200.0
    s_lo, _ = _sum_dv(lo_u)
    if s_lo >= dv_total:
        w = [ve[k] * (1.0 - eps_eff[k]) for k in range(n)]
        ws = sum(w)
        return np.array([dv_total * wk / ws for wk in w], dtype=np.float64)

    for _ in range(14):
        mid = 0.5 * (lo_u + hi_u)
        s_mid, _ = _sum_dv(mid)
        if s_mid < dv_total:
            lo_u = mid
        else:
            hi_u = mid

    s_best, dv_best = _sum_dv(0.5 * (lo_u + hi_u))
    if s_best > 1e-6:
        scale = dv_total / s_best
        dv_best = [v * scale for v in dv_best]
    return np.array(dv_best, dtype=np.float64)


def _valid_engine_combos(
    num_stages: int,
    catalog: Mapping[str, EngineSpec],
    spec: MissionPropulsionSpec,
) -> List[Tuple[EngineSpec, ...]]:
    """Generate physically plausible engine combinations per stage count."""
    pool: List[EngineSpec] = []
    for name, eng in catalog.items():
        if spec.allowed_engines is not None and name not in spec.allowed_engines:
            continue
        if spec.require_reusable and not eng.reusable:
            continue
        if spec.require_isru and not eng.isru_compatible:
            continue
        pool.append(eng)

    if not pool:
        return []

    # Per-stage eligible engines (engine TWR must comfortably exceed required stage TWR)
    g_ratio = spec.local_gravity_ms2 / G0_MS2
    stage_pools: List[List[EngineSpec]] = []
    for k in range(num_stages):
        twr_lo, _ = spec.twr_bounds_for_stage(k, num_stages)
        # Engine must at least lift itself + margin (twr_engine > twr_lo * g_ratio * 1.15)
        eligible = [e for e in pool if e.twr_engine > twr_lo * g_ratio * 1.15]
        if not eligible:
            return []
        stage_pools.append(eligible)

    # Cartesian product filtered so upper stages don't monotonically downgrade Isp drastically
    combos: List[Tuple[EngineSpec, ...]] = [()]
    for k in range(num_stages):
        next_combos: List[Tuple[EngineSpec, ...]] = []
        for prefix in combos:
            for eng in stage_pools[k]:
                # Prune dominated mixes: upper stage Isp should generally be >= 0.9 * lower stage Isp
                # (keeps Kerolox->Hydrolox, Methalox->Methalox, Hydrolox->NTR, avoids NTR->Kerolox)
                if prefix and eng.effective_isp_s(False) < 0.90 * prefix[-1].effective_isp_s(len(prefix) == 1):
                    continue
                next_combos.append(prefix + (eng,))
        combos = next_combos
    return combos


def optimize_propulsion(
    spec: MissionPropulsionSpec,
    catalog: Optional[Mapping[str, EngineSpec]] = None,
    *,
    top_k_refine: int = 2,
    maxiter_slsqp: int = 20,
) -> PropulsionDesignResult:
    """Optimize discrete stage count + engine classes + continuous stage sizing in < 10 ms."""
    t0 = time.perf_counter()
    cat = dict(catalog) if catalog is not None else dict(DEFAULT_ENGINE_CATALOG)
    dv_total = spec.total_delta_v_required_ms
    if spec.payload_mass_kg <= 0.0:
        raise ValueError(f"payload_mass_kg must be > 0, got {spec.payload_mass_kg}")
    if dv_total <= 0.0:
        raise ValueError(f"total delta-v must be > 0, got {dv_total}")

    warm_candidates: List[Tuple[float, int, Tuple[EngineSpec, ...], np.ndarray, List[float]]] = []
    candidates_evaluated = 0
    hs_frac = float(spec.heat_shield_mass_fraction)
    payload_kg = float(spec.payload_mass_kg)
    g_local = float(spec.local_gravity_ms2)

    for n in spec.stage_counts:
        if n < 1 or n > 6:
            continue
        combos = _valid_engine_combos(n, cat, spec)
        twr_lo = [spec.twr_bounds_for_stage(k, n)[0] for k in range(n)]
        twr_hi = [spec.twr_bounds_for_stage(k, n)[1] for k in range(n)]
        twr_mid_base = [0.65 * twr_lo[k] + 0.35 * twr_hi[k] for k in range(n)]

        for combo in combos:
            candidates_evaluated += 1
            isp_seq = [e.effective_isp_s(k == 0) for k, e in enumerate(combo)]
            eps_seq = [e.structural_ratio for e in combo]
            twr_eng_seq = [e.twr_engine for e in combo]
            cost_seq = [e.cost_per_kg for e in combo]

            twr_mid = list(twr_mid_base)
            if estimate_stage0_max_q_pa(twr_mid[0], isp_seq[0]) > spec.q_max_pa:
                twr_mid[0] = twr_lo[0]

            dv_init = lagrange_warm_start_dv(
                dv_total, isp_seq, eps_seq, twr_mid, twr_eng_seq, g_local
            )
            ok, m0_val, cost_val, *_ = _eval_stages_fast(
                dv_init.tolist(), twr_mid, isp_seq, eps_seq, twr_eng_seq, cost_seq, payload_kg, hs_frac, g_local
            )
            if not ok:
                ok, m0_val, cost_val, *_ = _eval_stages_fast(
                    dv_init.tolist(), twr_lo, isp_seq, eps_seq, twr_eng_seq, cost_seq, payload_kg, hs_frac, g_local
                )
                twr_use = twr_lo
            else:
                twr_use = twr_mid

            q_est = estimate_stage0_max_q_pa(twr_use[0], isp_seq[0])
            q_pen = 1.0 + max(0.0, (q_est - spec.q_max_pa) / max(1.0, spec.q_max_pa)) * 10.0
            if spec.objective == "min_cost":
                score = cost_val * q_pen
            elif spec.objective == "balanced":
                score = (m0_val + 0.05 * cost_val) * q_pen
            else:
                score = m0_val * q_pen
            if ok:
                warm_candidates.append((score, n, combo, dv_init, twr_use))

    if not warm_candidates:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return PropulsionDesignResult(
            feasible=False,
            num_stages=0,
            stages=(),
            m0_kg=float("inf"),
            total_dry_mass_kg=float("inf"),
            total_propellant_kg=float("inf"),
            total_cost=float("inf"),
            total_delta_v_ms=0.0,
            required_delta_v_ms=dv_total,
            estimated_max_q_pa=float("inf"),
            objective=spec.objective,
            method="lagrange+slsqp",
            solve_time_ms=elapsed_ms,
            candidates_evaluated=candidates_evaluated,
        )

    warm_candidates.sort(key=lambda item: item[0])
    shortlist = warm_candidates[: max(1, int(top_k_refine))]

    best_score = float("inf")
    best_result: Optional[PropulsionDesignResult] = None

    for _, n, combo, dv_init, twr_init in shortlist:
        isp_seq = [e.effective_isp_s(k == 0) for k, e in enumerate(combo)]
        eps_seq = [e.structural_ratio for e in combo]
        twr_eng_seq = [e.twr_engine for e in combo]
        cost_seq = [e.cost_per_kg for e in combo]
        twr_lo = [spec.twr_bounds_for_stage(k, n)[0] for k in range(n)]
        twr_hi = [spec.twr_bounds_for_stage(k, n)[1] for k in range(n)]

        scale_m0 = max(1.0, payload_kg)
        scale_dv = max(1.0, dv_total)

        def _obj(x: np.ndarray) -> float:
            dvs = [float(x[k]) * scale_dv for k in range(n)]
            twrs = [float(x[n + k]) for k in range(n)]
            ok, m0_v, cost_v, *_ = _eval_stages_fast(
                dvs, twrs, isp_seq, eps_seq, twr_eng_seq, cost_seq, payload_kg, hs_frac, g_local
            )
            if not ok:
                return m0_v / scale_m0
            if spec.objective == "min_cost":
                return cost_v / (scale_m0 * 10.0)
            if spec.objective == "balanced":
                return (m0_v + 0.05 * cost_v) / scale_m0
            return m0_v / scale_m0

        def _con_dv(x: np.ndarray) -> float:
            return float(sum(float(x[k]) for k in range(n)) * scale_dv - dv_total) / scale_dv

        def _con_maxq(x: np.ndarray) -> float:
            q_est = estimate_stage0_max_q_pa(float(x[n]), isp_seq[0])
            return (spec.q_max_pa - q_est) / max(1.0, spec.q_max_pa)

        bounds = [(0.02, 1.0) for _ in range(n)] + [
            (twr_lo[k], twr_hi[k]) for k in range(n)
        ]
        x0 = np.array(
            [float(dv_init[k]) / scale_dv for k in range(n)] + [float(twr_init[k]) for k in range(n)],
            dtype=np.float64,
        )
        cons = [
            {"type": "ineq", "fun": _con_dv},
            {"type": "ineq", "fun": _con_maxq},
        ]

        res = minimize(
            _obj,
            x0,
            method="SLSQP",
            bounds=bounds,
            constraints=cons,
            options={"ftol": 1e-6, "maxiter": int(maxiter_slsqp), "disp": False},
        )

        x_cand = res.x
        dv_cand = [float(x_cand[k]) * scale_dv for k in range(n)]
        twr_cand = [min(twr_hi[k], max(twr_lo[k], float(x_cand[n + k]))) for k in range(n)]
        ok, m0_v, cost_v, m0_a, prop_a, str_a, eng_a, up_a = _eval_stages_fast(
            dv_cand, twr_cand, isp_seq, eps_seq, twr_eng_seq, cost_seq, payload_kg, hs_frac, g_local
        )
        q_est = estimate_stage0_max_q_pa(twr_cand[0], isp_seq[0])
        dv_sum = sum(dv_cand)
        if not ok or dv_sum + 1e-3 < dv_total or q_est > spec.q_max_pa + 1e-2:
            dv_cand = dv_init.tolist()
            twr_cand = list(twr_init)
            ok, m0_v, cost_v, m0_a, prop_a, str_a, eng_a, up_a = _eval_stages_fast(
                dv_cand, twr_cand, isp_seq, eps_seq, twr_eng_seq, cost_seq, payload_kg, hs_frac, g_local
            )
            q_est = estimate_stage0_max_q_pa(twr_cand[0], isp_seq[0])
            dv_sum = sum(dv_cand)

        if not ok:
            continue

        q_pen = 1.0 + max(0.0, (q_est - spec.q_max_pa) / max(1.0, spec.q_max_pa)) * 10.0
        dv_pen = 1.0 + max(0.0, (dv_total - dv_sum) / max(1.0, dv_total)) * 50.0
        if spec.objective == "min_cost":
            cand_score = cost_v * q_pen * dv_pen
        elif spec.objective == "balanced":
            cand_score = (m0_v + 0.05 * cost_v) * q_pen * dv_pen
        else:
            cand_score = m0_v * q_pen * dv_pen

        if cand_score < best_score:
            best_score = cand_score
            heat_shield_top = payload_kg * max(0.0, hs_frac)
            stages_list: List[StageDesign] = []
            for k in range(n):
                eng_spec = combo[k]
                thrust_k = float(twr_cand[k] * m0_a[k] * g_local)
                mdot_k = thrust_k / (isp_seq[k] * G0_MS2)
                burn_t_k = float(prop_a[k] / max(mdot_k, 1e-9))
                hs_k = heat_shield_top if k == n - 1 else 0.0
                mf_k = float(m0_a[k] - prop_a[k])
                vol_k = float(prop_a[k] / max(eng_spec.density_kg_m3, 1.0))
                stage_cost_k = float((str_a[k] + eng_a[k]) * eng_spec.cost_per_kg + prop_a[k] * 0.08 * eng_spec.cost_per_kg)
                stages_list.append(
                    StageDesign(
                        stage_index=k,
                        engine_class=eng_spec.engine_class,
                        isp_s=float(isp_seq[k]),
                        twr=float(twr_cand[k]),
                        thrust_n=thrust_k,
                        m0_kg=float(m0_a[k]),
                        mf_kg=mf_k,
                        propellant_mass_kg=float(prop_a[k]),
                        structural_mass_kg=float(str_a[k]),
                        engine_mass_kg=float(eng_a[k]),
                        heat_shield_mass_kg=hs_k,
                        payload_above_kg=float(up_a[k]),
                        structural_ratio=float(eng_spec.structural_ratio),
                        propellant_fraction=float(prop_a[k] / max(m0_a[k], 1e-9)),
                        tank_volume_m3=vol_k,
                        delta_v_ms=float(dv_cand[k]),
                        burn_time_s=burn_t_k,
                        stage_cost=stage_cost_k,
                    )
                )

            feasible_flag = (dv_sum + 1e-2 >= dv_total) and (q_est <= spec.q_max_pa + 1.0)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            best_result = PropulsionDesignResult(
                feasible=feasible_flag,
                num_stages=n,
                stages=tuple(stages_list),
                m0_kg=float(m0_v),
                total_dry_mass_kg=float(sum(str_a) + sum(eng_a) + heat_shield_top),
                total_propellant_kg=float(sum(prop_a)),
                total_cost=float(cost_v),
                total_delta_v_ms=dv_sum,
                required_delta_v_ms=dv_total,
                estimated_max_q_pa=float(q_est),
                objective=spec.objective,
                method="lagrange+slsqp",
                solve_time_ms=elapsed_ms,
                candidates_evaluated=candidates_evaluated,
            )

    if best_result is None:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return PropulsionDesignResult(
            feasible=False,
            num_stages=0,
            stages=(),
            m0_kg=float("inf"),
            total_dry_mass_kg=float("inf"),
            total_propellant_kg=float("inf"),
            total_cost=float("inf"),
            total_delta_v_ms=0.0,
            required_delta_v_ms=dv_total,
            estimated_max_q_pa=float("inf"),
            objective=spec.objective,
            method="lagrange+slsqp",
            solve_time_ms=elapsed_ms,
            candidates_evaluated=candidates_evaluated,
        )

    # Refresh solve_time_ms to include entire function duration
    return PropulsionDesignResult(
        feasible=best_result.feasible,
        num_stages=best_result.num_stages,
        stages=best_result.stages,
        m0_kg=best_result.m0_kg,
        total_dry_mass_kg=best_result.total_dry_mass_kg,
        total_propellant_kg=best_result.total_propellant_kg,
        total_cost=best_result.total_cost,
        total_delta_v_ms=best_result.total_delta_v_ms,
        required_delta_v_ms=best_result.required_delta_v_ms,
        estimated_max_q_pa=best_result.estimated_max_q_pa,
        objective=best_result.objective,
        method=best_result.method,
        solve_time_ms=(time.perf_counter() - t0) * 1000.0,
        candidates_evaluated=candidates_evaluated,
    )


__all__ = [
    "G0_MS2",
    "EngineSpec",
    "DEFAULT_ENGINE_CATALOG",
    "MissionPropulsionSpec",
    "StageDesign",
    "PropulsionDesignResult",
    "estimate_stage0_max_q_pa",
    "lagrange_warm_start_dv",
    "optimize_propulsion",
]
