"""Multi-core parallel pre-flight HITL Monte Carlo sweep & Lambert porkchop workbench.

Implements the official Space Race ground-segment qualification workflow:
"Use multi-core CPU workers for Lambert porkchop grids and 100-seed local RK4
sweeps at $0 in-sim cost before paying $2,000 for HITL runs."

Exports
-------
- ``run_rk4_monte_carlo_sweep``: Multi-core 0.5 s polar RK4 Monte Carlo sweep
  across weather, wind-shear, azimuth, atmospheric, and thrust perturbations,
  gated by ``lint_vm_source`` and an explicit ``hitl_ready`` readiness gate.
- ``run_site_fdir_sweep``: Multi-core stress sweep of ``step_site(telem, mem)``
  across lunar night, CME storm, thermal spikes, cryogenic boiloff, and combined
  off-Earth hazard regimes.
- ``run_porkchop_sweep``: Multi-core parallel multi-target 3D patched-conic
  Lambert porkchop solver returning ranked launch windows by total delta-V & TOF.
- ``format_markdown_summary``, ``write_sweep_outputs``, ``main``: CLI entrypoint
  ``uv run python -m swarm_rocket.spacerace.sweep_workbench``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import multiprocessing
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

import numpy as np

from swarm_rocket.spacerace import astro as _astro
from swarm_rocket.spacerace.astro import (
    AU_KM,
    G0_MS2,
    MU_EARTH,
    MU_SUN,
    PLANETARY_BODIES,
    SIM_HOURS_PER_TICK,
    KeplerianElements,
    Spaceport,
    compute_porkchop,
    parse_spaceports_from_catalog,
)
from swarm_rocket.spacerace.flight_programs import (
    ATMOSPHERIC_REENTRY_SRC,
    ORBITAL_DOCKING_SRC,
    REUSABLE_BOOSTER_LANDING_SRC,
    SITE_AUTONOMY_FDIR_SRC,
    STARTER_LEO_ASCENT_SRC,
    VACUUM_TRANSFER_SRC,
)
from swarm_rocket.spacerace.rk4_twin import (
    SITE_SCENARIOS,
    STARTER_LIFTER_MK1_CFG,
    FlightPhase,
    RK4FlightResult,
    SiteAutonomyResult,
    SiteScenarioConfig,
    StageConfig,
    VehicleConfig,
    simulate_flight_rk4,
    simulate_site_autonomy,
    stage_vacuum_isp_s,
)
from swarm_rocket.spacerace.vm_linter import lint_vm_source

# ---------------------------------------------------------------------------
# Constants & Canonical J2000 Ephemeris Defaults
# ---------------------------------------------------------------------------

HITL_FLIGHT_COST_USD: int = 2_000
HITL_AUTONOMY_COST_USD: int = 750
DEFAULT_HITL_PASS_RATE_THRESHOLD: float = 0.98

DEFAULT_SITE_REGIMES: tuple[str, ...] = (
    "lunar_night",
    "cme_storm",
    "high_heat",
    "cryo_boiloff",
    "combined_stress",
)

ExecutorKind = Literal["process", "thread"]

DEFAULT_BODY_EPHEMERIDES: dict[str, KeplerianElements] = {
    "earth": KeplerianElements(
        semi_major_axis_km=AU_KM,
        eccentricity=0.0167086,
        inclination_deg=0.0,
        lon_asc_node_deg=0.0,
        arg_periapsis_deg=102.937,
        mean_anomaly_epoch_deg=100.464,
        parent_body="Sun",
    ),
    "mars": KeplerianElements(
        semi_major_axis_km=1.523679 * AU_KM,
        eccentricity=0.0934,
        inclination_deg=1.850,
        lon_asc_node_deg=49.558,
        arg_periapsis_deg=286.502,
        mean_anomaly_epoch_deg=19.373,
        parent_body="Sun",
    ),
    "venus": KeplerianElements(
        semi_major_axis_km=0.723332 * AU_KM,
        eccentricity=0.006772,
        inclination_deg=3.3946,
        lon_asc_node_deg=76.680,
        arg_periapsis_deg=54.884,
        mean_anomaly_epoch_deg=50.115,
        parent_body="Sun",
    ),
    "mercury": KeplerianElements(
        semi_major_axis_km=0.387098 * AU_KM,
        eccentricity=0.205630,
        inclination_deg=7.005,
        lon_asc_node_deg=48.331,
        arg_periapsis_deg=29.124,
        mean_anomaly_epoch_deg=174.796,
        parent_body="Sun",
    ),
    "belt_ceres": KeplerianElements(
        semi_major_axis_km=2.7675 * AU_KM,
        eccentricity=0.0758,
        inclination_deg=10.593,
        lon_asc_node_deg=80.305,
        arg_periapsis_deg=73.597,
        mean_anomaly_epoch_deg=77.372,
        parent_body="Sun",
    ),
    "belt_psyche": KeplerianElements(
        semi_major_axis_km=2.923 * AU_KM,
        eccentricity=0.134,
        inclination_deg=3.096,
        lon_asc_node_deg=150.03,
        arg_periapsis_deg=228.05,
        mean_anomaly_epoch_deg=140.0,
        parent_body="Sun",
    ),
    "jupiter": KeplerianElements(
        semi_major_axis_km=5.2044 * AU_KM,
        eccentricity=0.0489,
        inclination_deg=1.303,
        lon_asc_node_deg=100.464,
        arg_periapsis_deg=273.867,
        mean_anomaly_epoch_deg=20.020,
        parent_body="Sun",
    ),
    "moon": KeplerianElements(
        semi_major_axis_km=384_400.0,
        eccentricity=0.0549,
        inclination_deg=5.145,
        lon_asc_node_deg=125.08,
        arg_periapsis_deg=318.15,
        mean_anomaly_epoch_deg=135.27,
        parent_body="Earth",
    ),
    "leo_parking": KeplerianElements(
        semi_major_axis_km=PLANETARY_BODIES["earth"].parking_radius_km,
        eccentricity=0.0,
        inclination_deg=5.145,
        lon_asc_node_deg=125.08,
        arg_periapsis_deg=0.0,
        mean_anomaly_epoch_deg=0.0,
        parent_body="Earth",
    ),
}

_BODY_ALIASES: dict[str, str] = {
    "ceres": "belt_ceres",
    "psyche": "belt_psyche",
    "luna": "moon",
}

VALID_TRANSFER_MODES: tuple[str, ...] = ("hohmann", "lambert", "fast_burn", "low_energy")


def load_catalog_snapshot(catalog: Mapping[str, Any] | str | Path) -> dict[str, Any]:
    """Load a ``GET /v1/catalog`` JSON snapshot from path or mapping."""
    if isinstance(catalog, Mapping):
        return dict(catalog)
    path = Path(catalog)
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"Catalog JSON at {path} must be a JSON object")
    return dict(raw)


def _resolve_catalog_context(catalog: Mapping[str, Any] | str | Path | None) -> dict[str, Any]:
    """Extract nodes, spaceports, kits, and bodies from an optional catalog snapshot."""
    if catalog is None:
        return {"nodes": {}, "spaceports": {}, "kits": {}, "raw": {}}
    raw = load_catalog_snapshot(catalog)
    nodes: dict[str, dict[str, Any]] = {}
    kits: dict[str, dict[str, Any]] = {}
    spaceports: dict[str, Spaceport] = {}

    if hasattr(_astro, "parse_catalog"):
        try:
            parsed = _astro.parse_catalog(raw)
            if isinstance(parsed, Mapping):
                for nid, node in (parsed.get("nodes") or {}).items():
                    if isinstance(node, Mapping):
                        nodes[str(nid)] = dict(node)
                for sp_id, sp in (parsed.get("earth_spaceports") or parsed.get("spaceports") or {}).items():
                    spaceports[str(sp_id)] = sp if isinstance(sp, Spaceport) else Spaceport.from_dict(sp)
            else:
                for nid, node in (getattr(parsed, "nodes", None) or {}).items():
                    nodes[str(nid)] = dict(node) if isinstance(node, Mapping) else {"node_id": str(nid), "raw": node}
                for sp_id, sp in (getattr(parsed, "earth_spaceports", None) or {}).items():
                    spaceports[str(sp_id)] = sp if isinstance(sp, Spaceport) else Spaceport.from_dict(sp)
        except Exception:
            pass

    if not spaceports:
        try:
            spaceports = parse_spaceports_from_catalog(raw)
        except Exception:
            spaceports = {}

    for entry in raw.get("nodes") or []:
        if isinstance(entry, Mapping):
            nid = str(entry.get("node_id") or entry.get("id") or "").strip()
            if nid and nid not in nodes:
                nodes[nid] = dict(entry)

    for kit_key in ("kits", "payload_kits", "catalog_kits"):
        raw_kits = raw.get(kit_key)
        if isinstance(raw_kits, Sequence) and not isinstance(raw_kits, (str, bytes)):
            for item in raw_kits:
                if isinstance(item, Mapping):
                    kid = str(item.get("kit_id") or item.get("id") or item.get("name") or "").strip()
                    if kid:
                        kits[kid] = dict(item)
        elif isinstance(raw_kits, Mapping):
            for kid, item in raw_kits.items():
                if isinstance(item, Mapping):
                    kits[str(kid)] = dict(item)

    return {"nodes": nodes, "spaceports": spaceports, "kits": kits, "raw": raw}


def _compute_cargo_and_kits_mass_t(
    cargo: Mapping[str, float] | None,
    kits: Sequence[str | Mapping[str, Any]] | None,
    catalog_ctx: Mapping[str, Any],
) -> tuple[float, float]:
    """Validate and sum cargo + payload kit masses in tonnes."""
    cargo_t = 0.0
    if cargo is not None:
        if not isinstance(cargo, Mapping):
            raise TypeError(f"cargo must be a mapping of commodity -> tonnes, got {type(cargo)!r}")
        for commodity, qty in cargo.items():
            q = float(qty)
            if not math.isfinite(q) or q < 0.0:
                raise ValueError(f"cargo[{commodity!r}] must be a finite non-negative number, got {qty!r}")
            cargo_t += q

    kits_t = 0.0
    if kits is not None:
        cat_kits: Mapping[str, Any] = catalog_ctx.get("kits", {})
        for idx, item in enumerate(kits):
            if isinstance(item, Mapping):
                m_raw = item.get("mass_t", item.get("dry_mass_t", 1.5))
                m_val = float(m_raw)
            elif isinstance(item, str):
                k_name = item.strip()
                if not k_name:
                    raise ValueError(f"kits[{idx}] must be non-empty")
                k_meta = cat_kits.get(k_name)
                if isinstance(k_meta, Mapping) and "mass_t" in k_meta:
                    m_val = float(k_meta["mass_t"])
                else:
                    m_val = 1.5
            else:
                raise TypeError(f"kits[{idx}] must be a str or mapping, got {type(item)!r}")
            if not math.isfinite(m_val) or m_val < 0.0:
                raise ValueError(f"kits[{idx}] mass_t must be >= 0, got {m_val!r}")
            kits_t += m_val

    return (cargo_t, kits_t)


def _resolve_land_anywhere(
    target_body: str | None,
    target_lat_deg: float | None,
    target_lon_deg: float | None,
) -> tuple[str | None, float | None, float | None]:
    """Validate optional Land-Anywhere coordinates matching ``launch_transit`` rules."""
    if target_lat_deg is not None or target_lon_deg is not None:
        if target_body is None or target_lat_deg is None or target_lon_deg is None:
            raise ValueError(
                "Land-Anywhere target requires all three of 'target_body', 'target_lat_deg', 'target_lon_deg'"
            )
    if target_body is not None:
        raw = str(target_body).strip().lower()
        if not raw:
            raise ValueError("target_body must be non-empty")
        resolved = _BODY_ALIASES.get(raw, raw)
        if resolved not in PLANETARY_BODIES:
            raise ValueError(f"Unknown target_body {target_body!r}; known: {sorted(PLANETARY_BODIES)}")
        target_body = resolved
    if target_lat_deg is not None:
        lat = float(target_lat_deg)
        if not (-89.9 <= lat <= 89.9):
            raise ValueError(f"target_lat_deg={lat} must be in [-89.9, 89.9]")
        target_lat_deg = lat
    if target_lon_deg is not None:
        lon = float(target_lon_deg)
        if not (-180.0 <= lon <= 180.0):
            raise ValueError(f"target_lon_deg={lon} must be in [-180.0, 180.0]")
        target_lon_deg = lon
    return (target_body, target_lat_deg, target_lon_deg)


# ---------------------------------------------------------------------------
# Shared Statistics, Determinism & Parallel Execution Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricSummary:
    """Deterministic distribution summary (min / p05 / median / p95 / max / mean)."""

    count: int
    min: float
    p05: float
    median: float
    p95: float
    max: float
    mean: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "min": self.min,
            "p05": self.p05,
            "median": self.median,
            "p95": self.p95,
            "max": self.max,
            "mean": self.mean,
        }


def _safe_float(val: float, default: float = 0.0) -> float:
    f = float(val)
    return f if math.isfinite(f) else default


def summarize_metric(values: Sequence[float] | np.ndarray) -> MetricSummary:
    """Compute deterministic min/p05/median/p95/max/mean over finite numeric values."""
    finite = [float(v) for v in values if math.isfinite(float(v))]
    if not finite:
        return MetricSummary(
            count=0,
            min=0.0,
            p05=0.0,
            median=0.0,
            p95=0.0,
            max=0.0,
            mean=0.0,
        )
    arr = np.asarray(finite, dtype=np.float64)
    return MetricSummary(
        count=int(arr.size),
        min=float(np.min(arr)),
        p05=float(np.percentile(arr, 5.0)),
        median=float(statistics.median(finite)),
        p95=float(np.percentile(arr, 95.0)),
        max=float(np.max(arr)),
        mean=float(statistics.fmean(finite)),
    )


def _resolve_seeds(seeds: int | Sequence[int], base_seed: int) -> tuple[int, ...]:
    if isinstance(seeds, int):
        if seeds <= 0:
            raise ValueError(f"seeds must be >= 1, got {seeds}")
        return tuple(base_seed + i for i in range(seeds))
    resolved = tuple(int(s) for s in seeds)
    if not resolved:
        raise ValueError("seeds sequence must be non-empty")
    return resolved


def _deterministic_sub_rng(namespace: str, seed_val: int, tag: str = "") -> random.Random:
    """Derive a reproducible RNG independent of worker count or execution order."""
    digest = hashlib.blake2b(
        f"{namespace}:{seed_val}:{tag}".encode("utf-8"),
        digest_size=8,
    ).digest()
    return random.Random(int.from_bytes(digest, "big"))


def _select_mp_context(mp_context: str | None) -> multiprocessing.context.BaseContext:
    if mp_context is not None:
        return multiprocessing.get_context(mp_context)
    methods = multiprocessing.get_all_start_methods()
    # On single-threaded Linux CLI/pytest runs, 'fork' starts in ~15 ms with
    # zero numpy re-import overhead; when already multithreaded, use 'spawn' to
    # avoid multi-threaded fork hazards in Python 3.12+.
    if "fork" in methods and threading.active_count() == 1:
        return multiprocessing.get_context("fork")
    if "spawn" in methods:
        return multiprocessing.get_context("spawn")
    return multiprocessing.get_context()


def _map_parallel(
    worker_fn: Any,
    tasks: Sequence[Any],
    *,
    workers: int,
    executor: ExecutorKind = "process",
    mp_context: str | None = None,
) -> tuple[list[Any], int, str]:
    """Execute pure tasks deterministically in input order across workers.

    Returns ``(results_in_order, effective_workers, effective_executor)``.
    """
    if executor not in ("process", "thread"):
        raise ValueError(f"Unsupported executor: {executor!r} (expected 'process' or 'thread')")

    n_tasks = len(tasks)
    if n_tasks == 0:
        return ([], 0, "inline")

    eff_workers = max(1, min(int(workers), n_tasks))
    if eff_workers <= 1:
        return ([worker_fn(t) for t in tasks], 1, "inline")

    if executor == "thread":
        with ThreadPoolExecutor(max_workers=eff_workers) as pool:
            results = list(pool.map(worker_fn, tasks))
        return (results, eff_workers, "thread")

    ctx = _select_mp_context(mp_context)
    chunksize = max(1, n_tasks // (eff_workers * 4))
    with ProcessPoolExecutor(max_workers=eff_workers, mp_context=ctx) as pool:
        results = list(pool.map(worker_fn, tasks, chunksize=chunksize))
    return (results, eff_workers, "process")


def _coerce_vehicle_config(cfg: VehicleConfig | Mapping[str, Any]) -> VehicleConfig:
    """Coerce a ``VehicleConfig`` or blueprint mapping into a picklable ``VehicleConfig``."""
    if isinstance(cfg, VehicleConfig):
        return cfg
    stages_raw = cfg.get("stages") or []
    stages = tuple(
        s
        if isinstance(s, StageConfig)
        else StageConfig(
            name=str(s.get("name", f"Stage-{i + 1}")),
            propellant=str(s.get("propellant", "methalox")),
            propellant_mass_t=float(s["propellant_mass_t"]),
            engine_count=int(s["engine_count"]),
            thrust_per_engine_kn=float(s["thrust_per_engine_kn"]),
            nozzle_expansion_ratio=float(s.get("nozzle_expansion_ratio", 20.0)),
            reusable=bool(s.get("reusable", False)),
            dry_mass_t=float(s.get("dry_mass_t", 0.0)),
            vacuum_built=bool(s.get("vacuum_built", False)),
        )
        for i, s in enumerate(stages_raw)
    )
    fairing = cfg.get("fairing") or {}
    hs = cfg.get("heatshield") or {}
    return VehicleConfig(
        name=str(cfg.get("name", "custom_vehicle")),
        stages=stages or STARTER_LIFTER_MK1_CFG.stages,
        fairing_diameter_m=float(fairing.get("diameter_m", cfg.get("fairing_diameter_m", 4.8))),
        fairing_length_m=float(fairing.get("length_m", cfg.get("fairing_length_m", 12.5))),
        fairing_mass_t=float(fairing.get("mass_t", cfg.get("fairing_mass_t", 1.8))),
        fairing_max_q_pa=float(fairing.get("max_q_pa", cfg.get("fairing_max_q_pa", 54_000.0))),
        has_fairing=bool(cfg.get("has_fairing", bool(fairing) or True)),
        bus_dry_mass_t=float(cfg.get("bus_dry_mass_t", 1.2)),
        heatshield_diameter_m=float(hs.get("diameter_m", cfg.get("heatshield_diameter_m", 0.0))),
        ablator_mass_t=float(hs.get("ablator_mass_t", cfg.get("ablator_mass_t", 0.0))),
        lift_to_drag=float(hs.get("lift_to_drag", cfg.get("lift_to_drag", 0.0))),
        has_chutes=bool(hs.get("has_chutes", cfg.get("has_chutes", False))),
    )


def _compute_flight_delta_v_ms(
    vehicle: VehicleConfig,
    result: RK4FlightResult,
    *,
    phase: FlightPhase,
    payload_mass_t: float,
    fuel_fraction: float,
    init_state: dict[str, float] | None,
) -> tuple[float, float]:
    """Compute (expended_dv_ms, remaining_dv_ms) via multi-stage Tsiolkovsky math."""
    if result.steps <= 0:
        return (0.0, 0.0)

    f_frac = max(0.01, min(1.0, float(fuel_fraction)))
    payload = max(0.0, min(5_000.0, float(payload_mass_t)))
    st = init_state or {}

    if phase == "booster_landing":
        s0 = vehicle.stages[0]
        if "stage_fuel_t" in st:
            m_prop_start = max(0.0, float(st["stage_fuel_t"]))
        elif f_frac < 0.999:
            m_prop_start = s0.propellant_mass_t * f_frac
        else:
            m_prop_start = min(36.0, 0.10 * s0.propellant_mass_t)
        m_prop_end = max(0.0, min(m_prop_start, float(result.remaining_fuel_t)))
        m_dry = s0.effective_dry_mass_t()
        isp = stage_vacuum_isp_s(s0.propellant, s0.nozzle_expansion_ratio)
        expended = (
            G0_MS2 * isp * math.log((m_dry + m_prop_start) / (m_dry + m_prop_end))
            if m_dry > 0.0 and m_prop_start > m_prop_end
            else 0.0
        )
        remaining = (
            G0_MS2 * isp * math.log((m_dry + m_prop_end) / m_dry)
            if m_dry > 0.0 and m_prop_end > 0.0
            else 0.0
        )
        return (expended, remaining)

    n_stages = len(vehicle.stages)
    if n_stages == 0:
        return (0.0, 0.0)

    start_stage_idx = int(st.get("stage_idx", 0)) if phase == "ascent" else int(
        st.get("stage_idx", n_stages - 1)
    )
    start_stage_idx = max(0, min(n_stages - 1, start_stage_idx))
    end_stage_idx = max(0, min(n_stages - 1, int(result.stage_idx)))
    fairing_mass = vehicle.fairing_mass_t if (vehicle.has_fairing and phase == "ascent") else 0.0

    expended_dv = 0.0
    remaining_dv = 0.0

    for k in range(start_stage_idx, n_stages):
        stage = vehicle.stages[k]
        upper_wet = sum(
            s.effective_dry_mass_t() + s.propellant_mass_t * f_frac
            for s in vehicle.stages[k + 1 :]
        )
        # Fairing is attached during Stage 1 ascent and jettisoned on upper stage
        fixed_above = vehicle.bus_dry_mass_t + payload + upper_wet + (fairing_mass if k == 0 else 0.0)
        m_dry_k = stage.effective_dry_mass_t() + fixed_above
        m_prop_start = stage.propellant_mass_t * f_frac
        isp_k = stage_vacuum_isp_s(stage.propellant, stage.nozzle_expansion_ratio)

        if k < end_stage_idx:
            m_prop_end = max(0.0, min(m_prop_start, float(result.stage1_sep_fuel_t))) if k == 0 else 0.0
            if m_dry_k > 0.0 and m_prop_start > m_prop_end:
                expended_dv += G0_MS2 * isp_k * math.log((m_dry_k + m_prop_start) / (m_dry_k + m_prop_end))
        elif k == end_stage_idx:
            m_prop_end = max(0.0, min(m_prop_start, float(result.remaining_fuel_t)))
            if m_dry_k > 0.0 and m_prop_start > m_prop_end:
                expended_dv += G0_MS2 * isp_k * math.log((m_dry_k + m_prop_start) / (m_dry_k + m_prop_end))
            if m_dry_k > 0.0 and m_prop_end > 0.0:
                remaining_dv += G0_MS2 * isp_k * math.log((m_dry_k + m_prop_end) / m_dry_k)
        else:
            if m_dry_k > 0.0 and m_prop_start > 0.0:
                remaining_dv += G0_MS2 * isp_k * math.log((m_dry_k + m_prop_start) / m_dry_k)

    return (expended_dv, remaining_dv)


# ---------------------------------------------------------------------------
# 1. Multi-Core RK4 Monte Carlo Pre-Flight HITL Sweep
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RK4SeedOutcome:
    """Single deterministic RK4 Monte Carlo simulation result."""

    seed: int
    success: bool
    outcome: str
    error: str | None
    wind_shear_ms: float
    weather_override: bool
    launch_azimuth_deg: float
    apoapsis_m: float
    periapsis_m: float
    eccentricity: float
    delta_v_ms: float
    remaining_dv_ms: float
    max_q_pa: float
    max_g_load: float
    max_heat_flux_wm2: float
    remaining_fuel_t: float
    stage_idx: int
    stage1_sep_fuel_t: float
    flight_time_s: float
    steps: int
    max_ops_per_step: int
    total_ops: int
    max_mem_bytes: int
    booster_success: bool | None = None
    booster_outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "success": self.success,
            "outcome": self.outcome,
            "error": self.error,
            "wind_shear_ms": self.wind_shear_ms,
            "weather_override": self.weather_override,
            "launch_azimuth_deg": self.launch_azimuth_deg,
            "apoapsis_m": self.apoapsis_m,
            "periapsis_m": self.periapsis_m,
            "eccentricity": self.eccentricity,
            "delta_v_ms": self.delta_v_ms,
            "remaining_dv_ms": self.remaining_dv_ms,
            "max_q_pa": self.max_q_pa,
            "max_g_load": self.max_g_load,
            "max_heat_flux_wm2": self.max_heat_flux_wm2,
            "remaining_fuel_t": self.remaining_fuel_t,
            "stage_idx": self.stage_idx,
            "stage1_sep_fuel_t": self.stage1_sep_fuel_t,
            "flight_time_s": self.flight_time_s,
            "steps": self.steps,
            "max_ops_per_step": self.max_ops_per_step,
            "total_ops": self.total_ops,
            "max_mem_bytes": self.max_mem_bytes,
            "booster_success": self.booster_success,
            "booster_outcome": self.booster_outcome,
        }


@dataclass(frozen=True)
class RK4FailureDiagnostic:
    """Actionable failure diagnostic for worst-case failed RK4 seeds."""

    seed: int
    outcome: str
    error: str | None
    wind_shear_ms: float
    weather_override: bool
    launch_azimuth_deg: float
    apoapsis_m: float
    periapsis_m: float
    eccentricity: float
    delta_v_ms: float
    max_q_pa: float
    max_g_load: float
    remaining_fuel_t: float
    flight_time_s: float
    stage_idx: int
    max_ops_per_step: int
    booster_outcome: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seed": self.seed,
            "outcome": self.outcome,
            "error": self.error,
            "wind_shear_ms": self.wind_shear_ms,
            "weather_override": self.weather_override,
            "launch_azimuth_deg": self.launch_azimuth_deg,
            "apoapsis_m": self.apoapsis_m,
            "periapsis_m": self.periapsis_m,
            "eccentricity": self.eccentricity,
            "delta_v_ms": self.delta_v_ms,
            "max_q_pa": self.max_q_pa,
            "max_g_load": self.max_g_load,
            "remaining_fuel_t": self.remaining_fuel_t,
            "flight_time_s": self.flight_time_s,
            "stage_idx": self.stage_idx,
            "max_ops_per_step": self.max_ops_per_step,
            "booster_outcome": self.booster_outcome,
        }


@dataclass(frozen=True)
class RK4SweepReport:
    """Aggregate report and HITL readiness gate for a parallel RK4 Monte Carlo sweep."""

    phase: str
    body_id: str
    vehicle_name: str
    lint_ok: bool
    lint_errors: tuple[str, ...]
    lint_warnings: tuple[str, ...]
    source_bytes: int
    estimated_ops: int
    booster_lint_ok: bool
    booster_lint_errors: tuple[str, ...]
    seeds_requested: int
    seeds_run: int
    passed: int
    failed: int
    pass_rate: float
    booster_passed: int | None
    booster_pass_rate: float | None
    hitl_ready: bool
    hitl_pass_rate_threshold: float
    hitl_cost_usd: int
    hitl_gate_reasons: tuple[str, ...]
    apoapsis_m: MetricSummary
    periapsis_m: MetricSummary
    delta_v_ms: MetricSummary
    remaining_dv_ms: MetricSummary
    max_q_pa: MetricSummary
    max_g_load: MetricSummary
    max_ops_per_step: MetricSummary
    outcome_counts: dict[str, int]
    worst_case_failures: tuple[RK4FailureDiagnostic, ...]
    per_seed: tuple[RK4SeedOutcome, ...]
    workers_used: int
    executor: str
    elapsed_s: float
    mode: str = "rk4"
    origin_node: str | None = None
    target_body: str | None = None
    target_lat_deg: float | None = None
    target_lon_deg: float | None = None
    transfer_mode: str | None = None
    entry_fpa_deg: float = -3.5
    effective_payload_mass_t: float = 0.0
    cargo_mass_t: float = 0.0
    kits_mass_t: float = 0.0

    def to_dict(self, *, include_per_seed: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": self.mode,
            "phase": self.phase,
            "body_id": self.body_id,
            "vehicle_name": self.vehicle_name,
            "lint": {
                "ok": self.lint_ok,
                "errors": list(self.lint_errors),
                "warnings": list(self.lint_warnings),
                "source_bytes": self.source_bytes,
                "estimated_ops": self.estimated_ops,
                "booster_ok": self.booster_lint_ok,
                "booster_errors": list(self.booster_lint_errors),
            },
            "seeds_requested": self.seeds_requested,
            "seeds_run": self.seeds_run,
            "passed": self.passed,
            "failed": self.failed,
            "pass_rate": self.pass_rate,
            "booster_passed": self.booster_passed,
            "booster_pass_rate": self.booster_pass_rate,
            "hitl_ready": self.hitl_ready,
            "hitl_pass_rate_threshold": self.hitl_pass_rate_threshold,
            "hitl_cost_usd": self.hitl_cost_usd,
            "hitl_gate_reasons": list(self.hitl_gate_reasons),
            "metrics": {
                "apoapsis_m": self.apoapsis_m.to_dict(),
                "periapsis_m": self.periapsis_m.to_dict(),
                "delta_v_ms": self.delta_v_ms.to_dict(),
                "remaining_dv_ms": self.remaining_dv_ms.to_dict(),
                "max_q_pa": self.max_q_pa.to_dict(),
                "max_g_load": self.max_g_load.to_dict(),
                "max_ops_per_step": self.max_ops_per_step.to_dict(),
            },
            "outcome_counts": dict(self.outcome_counts),
            "worst_case_failures": [f.to_dict() for f in self.worst_case_failures],
            "workers_used": self.workers_used,
            "executor": self.executor,
            "elapsed_s": round(self.elapsed_s, 4),
        }
        if (
            self.origin_node is not None
            or self.target_body is not None
            or self.transfer_mode is not None
            or self.cargo_mass_t > 0.0
            or self.kits_mass_t > 0.0
            or abs(self.entry_fpa_deg - (-3.5)) > 1e-6
        ):
            payload["mission_params"] = {
                "origin_node": self.origin_node,
                "target_body": self.target_body,
                "target_lat_deg": self.target_lat_deg,
                "target_lon_deg": self.target_lon_deg,
                "transfer_mode": self.transfer_mode,
                "entry_fpa_deg": self.entry_fpa_deg,
                "effective_payload_mass_t": self.effective_payload_mass_t,
                "cargo_mass_t": self.cargo_mass_t,
                "kits_mass_t": self.kits_mass_t,
            }
        if include_per_seed:
            payload["per_seed"] = [s.to_dict() for s in self.per_seed]
        return payload


@dataclass(frozen=True)
class _RK4WorkerTask:
    source: str
    vehicle: VehicleConfig
    seed: int
    phase: FlightPhase
    body_id: str
    lat_deg: float
    elevation_m: float
    launch_azimuth_deg: float
    target_alt_m: float | None
    payload_mass_t: float
    wind_shear_ms: float
    weather_override: bool
    fuel_fraction: float
    booster_source: str | None
    init_state: dict[str, float] | None
    max_time_s: float
    entry_fpa_deg: float = -3.5
    entry_speed_ms: float | None = None


def _rk4_worker(task: _RK4WorkerTask) -> RK4SeedOutcome:
    res = simulate_flight_rk4(
        task.source,
        task.vehicle,
        phase=task.phase,
        body_id=task.body_id,
        lat_deg=task.lat_deg,
        elevation_m=task.elevation_m,
        launch_azimuth_deg=task.launch_azimuth_deg,
        target_alt_m=task.target_alt_m,
        payload_mass_t=task.payload_mass_t,
        wind_shear_ms=task.wind_shear_ms,
        weather_override=task.weather_override,
        dispersion_seed=task.seed,
        fuel_fraction=task.fuel_fraction,
        booster_source=task.booster_source,
        init_state=task.init_state,
        entry_speed_ms=task.entry_speed_ms,
        entry_fpa_deg=task.entry_fpa_deg,
        max_time_s=task.max_time_s,
        record_trace=False,
    )
    dv_expended, dv_remaining = _compute_flight_delta_v_ms(
        task.vehicle,
        res,
        phase=task.phase,
        payload_mass_t=task.payload_mass_t,
        fuel_fraction=task.fuel_fraction,
        init_state=task.init_state,
    )
    booster_success = res.booster_result.success if res.booster_result is not None else None
    booster_outcome = res.booster_result.outcome if res.booster_result is not None else None
    return RK4SeedOutcome(
        seed=task.seed,
        success=bool(res.success),
        outcome=str(res.outcome),
        error=res.error,
        wind_shear_ms=task.wind_shear_ms,
        weather_override=task.weather_override,
        launch_azimuth_deg=task.launch_azimuth_deg,
        apoapsis_m=_safe_float(res.apoapsis_m),
        periapsis_m=_safe_float(res.periapsis_m),
        eccentricity=_safe_float(res.eccentricity),
        delta_v_ms=_safe_float(dv_expended),
        remaining_dv_ms=_safe_float(dv_remaining),
        max_q_pa=_safe_float(res.max_q_pa),
        max_g_load=_safe_float(res.max_g_load),
        max_heat_flux_wm2=_safe_float(res.max_heat_flux_wm2),
        remaining_fuel_t=_safe_float(res.remaining_fuel_t),
        stage_idx=int(res.stage_idx),
        stage1_sep_fuel_t=float(res.stage1_sep_fuel_t),
        flight_time_s=float(res.flight_time_s),
        steps=int(res.steps),
        max_ops_per_step=int(res.max_ops_per_step),
        total_ops=int(res.total_ops),
        max_mem_bytes=int(res.max_mem_bytes),
        booster_success=booster_success,
        booster_outcome=booster_outcome,
    )


def _failure_severity_key(item: RK4SeedOutcome) -> tuple[int, float, float, int]:
    """Deterministic severity ordering for worst-case RK4 failure diagnostics."""
    outcome = item.outcome.lower()
    if "compile" in outcome or "vm" in outcome or item.error:
        rank = 0
    elif "rud" in outcome or "crash" in outcome or "impact" in outcome or "structural" in outcome:
        rank = 1
    elif "timeout" in outcome:
        rank = 2
    else:
        rank = 3
    return (rank, item.periapsis_m, -item.max_q_pa, item.seed)


def run_rk4_monte_carlo_sweep(
    source: str,
    vehicle_cfg: VehicleConfig | Mapping[str, Any] = STARTER_LIFTER_MK1_CFG,
    seeds: int | Sequence[int] = 100,
    workers: int = 8,
    *,
    base_seed: int = 1000,
    phase: FlightPhase = "ascent",
    body_id: str = "earth",
    lat_deg: float = 28.57,
    elevation_m: float = 3.0,
    launch_azimuth_deg: float = 90.0,
    azimuth_jitter_deg: float = 2.0,
    min_azimuth_deg: float | None = None,
    max_azimuth_deg: float | None = None,
    wind_shear_range_ms: tuple[float, float] = (0.0, 26.0),
    weather_override_prob: float = 0.0,
    target_alt_m: float | None = None,
    payload_mass_t: float = 0.0,
    fuel_fraction: float = 1.0,
    booster_source: str | None = None,
    init_state: dict[str, float] | None = None,
    max_time_s: float = 1200.0,
    hitl_pass_rate_threshold: float = DEFAULT_HITL_PASS_RATE_THRESHOLD,
    max_failure_diagnostics: int = 20,
    executor: ExecutorKind = "process",
    mp_context: str | None = None,
    origin_node: str | None = None,
    kits: Sequence[str | Mapping[str, Any]] | None = None,
    cargo: Mapping[str, float] | None = None,
    target_body: str | None = None,
    target_lat_deg: float | None = None,
    target_lon_deg: float | None = None,
    transfer_mode: str | None = None,
    entry_fpa_deg: float = -3.5,
    entry_speed_ms: float | None = None,
    catalog: Mapping[str, Any] | str | Path | None = None,
) -> RK4SweepReport:
    """Run a multi-core parallel 0.5 s polar RK4 Monte Carlo pre-flight sweep.

    First validates ``source`` (and optional ``booster_source``) with
    ``lint_vm_source(mode="flight")``. If static linting fails, short-circuits
    with ``hitl_ready=False`` before spending CPU or $2,000 HITL funds.
    Otherwise fans out deterministic per-seed wind-shear, weather-override,
    azimuth, atmospheric, and thrust perturbations across CPU workers.
    """
    t0 = time.perf_counter()
    if transfer_mode is not None and transfer_mode not in VALID_TRANSFER_MODES:
        raise ValueError(f"Unsupported transfer_mode {transfer_mode!r}; valid: {VALID_TRANSFER_MODES}")
    eff_fpa = float(entry_fpa_deg)
    if not (-89.0 <= eff_fpa <= -0.1):
        raise ValueError(f"entry_fpa_deg={eff_fpa} must be in [-89.0, -0.1]")

    catalog_ctx = _resolve_catalog_context(catalog)
    res_target_body, res_target_lat, res_target_lon = _resolve_land_anywhere(
        target_body, target_lat_deg, target_lon_deg
    )
    cargo_t, kits_t = _compute_cargo_and_kits_mass_t(cargo, kits, catalog_ctx)
    eff_payload_t = float(payload_mass_t) + cargo_t + kits_t

    eff_body_id = _BODY_ALIASES.get(str(body_id).strip().lower(), str(body_id).strip().lower())
    eff_lat_deg = float(lat_deg)
    eff_elev_m = float(elevation_m)
    eff_min_az = min_azimuth_deg
    eff_max_az = max_azimuth_deg

    if origin_node is not None:
        sp_map: Mapping[str, Spaceport] = catalog_ctx.get("spaceports", {})
        if origin_node in sp_map:
            sp = sp_map[origin_node]
            eff_body_id = "earth"
            eff_lat_deg = sp.lat_deg
            eff_elev_m = sp.elevation_m
            if eff_min_az is None:
                eff_min_az = sp.min_azimuth_deg
            if eff_max_az is None:
                eff_max_az = sp.max_azimuth_deg
        else:
            o_low = _BODY_ALIASES.get(origin_node.strip().lower(), origin_node.strip().lower())
            if o_low in PLANETARY_BODIES and phase == "ascent":
                eff_body_id = o_low
            elif origin_node in catalog_ctx.get("nodes", {}):
                node_meta = catalog_ctx["nodes"][origin_node]
                b_cand = str(node_meta.get("body_id") or node_meta.get("parent_body") or "").strip().lower()
                b_cand = _BODY_ALIASES.get(b_cand, b_cand)
                if b_cand in PLANETARY_BODIES and phase == "ascent":
                    eff_body_id = b_cand

    if res_target_body is not None and phase in ("powered_descent", "atmospheric_reentry"):
        eff_body_id = res_target_body
        if res_target_lat is not None:
            eff_lat_deg = res_target_lat

    vehicle = _coerce_vehicle_config(vehicle_cfg)
    seed_list = _resolve_seeds(seeds, base_seed)
    wind_lo, wind_hi = float(wind_shear_range_ms[0]), float(wind_shear_range_ms[1])
    if wind_lo > wind_hi:
        wind_lo, wind_hi = wind_hi, wind_lo
    az_jitter = max(0.0, float(azimuth_jitter_deg))
    override_p = max(0.0, min(1.0, float(weather_override_prob)))

    # 1. Static VM lint gate (flight mode)
    lint_res = lint_vm_source(source, mode="flight")
    booster_lint_ok = True
    booster_lint_errors: tuple[str, ...] = ()
    if booster_source is not None:
        b_lint = lint_vm_source(booster_source, mode="flight")
        booster_lint_ok = b_lint.ok
        booster_lint_errors = b_lint.errors

    if not lint_res.ok or not booster_lint_ok:
        reasons: list[str] = []
        if not lint_res.ok:
            reasons.append(f"Primary flight VM linter failed with {len(lint_res.errors)} error(s)")
        if not booster_lint_ok:
            reasons.append(f"Booster flight VM linter failed with {len(booster_lint_errors)} error(s)")
        empty_summary = summarize_metric([])
        lint_diag = RK4FailureDiagnostic(
            seed=seed_list[0],
            outcome="lint_error",
            error="; ".join((*lint_res.errors, *booster_lint_errors)),
            wind_shear_ms=wind_lo,
            weather_override=False,
            launch_azimuth_deg=float(launch_azimuth_deg),
            apoapsis_m=0.0,
            periapsis_m=0.0,
            eccentricity=0.0,
            delta_v_ms=0.0,
            max_q_pa=0.0,
            max_g_load=0.0,
            remaining_fuel_t=0.0,
            flight_time_s=0.0,
            stage_idx=0,
            max_ops_per_step=0,
        )
        return RK4SweepReport(
            phase=phase,
            body_id=eff_body_id,
            vehicle_name=vehicle.name,
            lint_ok=lint_res.ok,
            lint_errors=lint_res.errors,
            lint_warnings=lint_res.warnings,
            source_bytes=lint_res.source_bytes,
            estimated_ops=lint_res.estimated_ops,
            booster_lint_ok=booster_lint_ok,
            booster_lint_errors=booster_lint_errors,
            seeds_requested=len(seed_list),
            seeds_run=0,
            passed=0,
            failed=len(seed_list),
            pass_rate=0.0,
            booster_passed=0 if booster_source is not None else None,
            booster_pass_rate=0.0 if booster_source is not None else None,
            hitl_ready=False,
            hitl_pass_rate_threshold=float(hitl_pass_rate_threshold),
            hitl_cost_usd=HITL_FLIGHT_COST_USD,
            hitl_gate_reasons=tuple(reasons),
            apoapsis_m=empty_summary,
            periapsis_m=empty_summary,
            delta_v_ms=empty_summary,
            remaining_dv_ms=empty_summary,
            max_q_pa=empty_summary,
            max_g_load=empty_summary,
            max_ops_per_step=empty_summary,
            outcome_counts={"lint_error": len(seed_list)},
            worst_case_failures=(lint_diag,),
            per_seed=(),
            workers_used=0,
            executor="inline",
            elapsed_s=time.perf_counter() - t0,
            origin_node=origin_node,
            target_body=res_target_body,
            target_lat_deg=res_target_lat,
            target_lon_deg=res_target_lon,
            transfer_mode=transfer_mode,
            entry_fpa_deg=eff_fpa,
            effective_payload_mass_t=eff_payload_t,
            cargo_mass_t=cargo_t,
            kits_mass_t=kits_t,
        )

    # 2. Build deterministic per-seed tasks
    tasks: list[_RK4WorkerTask] = []
    init_state_copy = dict(init_state) if init_state is not None else None
    for s_val in seed_list:
        rng = _deterministic_sub_rng("rk4_sweep", s_val, f"{phase}:{eff_body_id}")
        wind_val = round(rng.uniform(wind_lo, wind_hi), 3) if wind_hi > wind_lo else wind_lo
        override = rng.random() < override_p
        az = float(launch_azimuth_deg) + (rng.uniform(-az_jitter, az_jitter) if az_jitter > 0.0 else 0.0)
        if eff_min_az is not None:
            az = max(float(eff_min_az), az)
        if eff_max_az is not None:
            az = min(float(eff_max_az), az)
        az = round(max(0.0, min(360.0, az)), 4)
        tasks.append(
            _RK4WorkerTask(
                source=source,
                vehicle=vehicle,
                seed=s_val,
                phase=phase,
                body_id=eff_body_id,
                lat_deg=eff_lat_deg,
                elevation_m=eff_elev_m,
                launch_azimuth_deg=az,
                target_alt_m=float(target_alt_m) if target_alt_m is not None else None,
                payload_mass_t=eff_payload_t,
                wind_shear_ms=wind_val,
                weather_override=override,
                fuel_fraction=float(fuel_fraction),
                booster_source=booster_source,
                init_state=init_state_copy,
                max_time_s=float(max_time_s),
                entry_fpa_deg=eff_fpa,
                entry_speed_ms=float(entry_speed_ms) if entry_speed_ms is not None else None,
            )
        )

    # 3. Execute across CPU workers and preserve exact seed order
    outcomes_raw, workers_used, exec_used = _map_parallel(
        _rk4_worker,
        tasks,
        workers=workers,
        executor=executor,
        mp_context=mp_context,
    )
    outcomes = tuple(outcomes_raw)

    # 4. Aggregate deterministic metrics & worst-case failure diagnostics
    passed = sum(1 for o in outcomes if o.success)
    failed = len(outcomes) - passed
    pass_rate = passed / len(outcomes) if outcomes else 0.0

    booster_passed: int | None = None
    booster_pass_rate: float | None = None
    if booster_source is not None:
        b_runs = [o for o in outcomes if o.booster_success is not None]
        booster_passed = sum(1 for o in b_runs if o.booster_success)
        booster_pass_rate = (booster_passed / len(b_runs)) if b_runs else 0.0

    outcome_counts: dict[str, int] = {}
    for o in outcomes:
        outcome_counts[o.outcome] = outcome_counts.get(o.outcome, 0) + 1
    outcome_counts = dict(sorted(outcome_counts.items()))

    failed_runs = sorted((o for o in outcomes if not o.success), key=_failure_severity_key)
    worst_failures = tuple(
        RK4FailureDiagnostic(
            seed=o.seed,
            outcome=o.outcome,
            error=o.error,
            wind_shear_ms=o.wind_shear_ms,
            weather_override=o.weather_override,
            launch_azimuth_deg=o.launch_azimuth_deg,
            apoapsis_m=o.apoapsis_m,
            periapsis_m=o.periapsis_m,
            eccentricity=o.eccentricity,
            delta_v_ms=o.delta_v_ms,
            max_q_pa=o.max_q_pa,
            max_g_load=o.max_g_load,
            remaining_fuel_t=o.remaining_fuel_t,
            flight_time_s=o.flight_time_s,
            stage_idx=o.stage_idx,
            max_ops_per_step=o.max_ops_per_step,
            booster_outcome=o.booster_outcome,
        )
        for o in failed_runs[: max(1, int(max_failure_diagnostics))]
    )

    gate_reasons: list[str] = []
    if pass_rate < float(hitl_pass_rate_threshold):
        gate_reasons.append(
            f"pass_rate {pass_rate * 100.0:.2f}% < threshold {hitl_pass_rate_threshold * 100.0:.2f}%"
        )
    if booster_source is not None:
        if booster_pass_rate is None:
            gate_reasons.append("booster_pass_rate is None (coupled booster did not run)")
        elif booster_pass_rate < float(hitl_pass_rate_threshold):
            gate_reasons.append(
                f"booster_pass_rate {booster_pass_rate * 100.0:.2f}% < threshold {hitl_pass_rate_threshold * 100.0:.2f}%"
            )
    hitl_ready = bool(
        lint_res.ok
        and booster_lint_ok
        and len(outcomes) > 0
        and not gate_reasons
        and (
            booster_source is None
            or (booster_pass_rate is not None and booster_pass_rate >= float(hitl_pass_rate_threshold))
        )
    )
    if hitl_ready:
        gate_reasons.append(
            f"PASSED pre-flight gate ({passed}/{len(outcomes)} = {pass_rate * 100.0:.2f}%, 0 lint errors)"
        )

    return RK4SweepReport(
        phase=phase,
        body_id=eff_body_id,
        vehicle_name=vehicle.name,
        lint_ok=lint_res.ok,
        lint_errors=lint_res.errors,
        lint_warnings=lint_res.warnings,
        source_bytes=lint_res.source_bytes,
        estimated_ops=lint_res.estimated_ops,
        booster_lint_ok=booster_lint_ok,
        booster_lint_errors=booster_lint_errors,
        seeds_requested=len(seed_list),
        seeds_run=len(outcomes),
        passed=passed,
        failed=failed,
        pass_rate=pass_rate,
        booster_passed=booster_passed,
        booster_pass_rate=booster_pass_rate,
        hitl_ready=hitl_ready,
        hitl_pass_rate_threshold=float(hitl_pass_rate_threshold),
        hitl_cost_usd=HITL_FLIGHT_COST_USD,
        hitl_gate_reasons=tuple(gate_reasons),
        apoapsis_m=summarize_metric([o.apoapsis_m for o in outcomes]),
        periapsis_m=summarize_metric([o.periapsis_m for o in outcomes]),
        delta_v_ms=summarize_metric([o.delta_v_ms for o in outcomes]),
        remaining_dv_ms=summarize_metric([o.remaining_dv_ms for o in outcomes]),
        max_q_pa=summarize_metric([o.max_q_pa for o in outcomes]),
        max_g_load=summarize_metric([o.max_g_load for o in outcomes]),
        max_ops_per_step=summarize_metric([float(o.max_ops_per_step) for o in outcomes]),
        outcome_counts=outcome_counts,
        worst_case_failures=worst_failures,
        per_seed=outcomes,
        workers_used=workers_used,
        executor=exec_used,
        elapsed_s=time.perf_counter() - t0,
        origin_node=origin_node,
        target_body=res_target_body,
        target_lat_deg=res_target_lat,
        target_lon_deg=res_target_lon,
        transfer_mode=transfer_mode,
        entry_fpa_deg=eff_fpa,
        effective_payload_mass_t=eff_payload_t,
        cargo_mass_t=cargo_t,
        kits_mass_t=kits_t,
    )


# ---------------------------------------------------------------------------
# 2. Multi-Core Off-Earth Site FDIR Stress Sweep
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SiteSeedOutcome:
    """Single deterministic ``step_site(telem, mem)`` stress run result."""

    scenario: str
    seed: int
    survived: bool
    outcome: str
    error: str | None
    ticks_completed: int
    final_health: float
    min_health: float
    min_bus_temp_k: float
    max_bus_temp_k: float
    min_battery_pct: float
    max_lh2_ullage_kpa: float
    boiloff_lox_t: float
    boiloff_lh2_t: float
    boiloff_lch4_t: float
    sel_events: int
    sel_cleared: int
    conjunctions_evaded: int
    avg_duty_cycle: float
    max_ops_per_tick: int
    max_mem_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "seed": self.seed,
            "survived": self.survived,
            "outcome": self.outcome,
            "error": self.error,
            "ticks_completed": self.ticks_completed,
            "final_health": self.final_health,
            "min_health": self.min_health,
            "min_bus_temp_k": self.min_bus_temp_k,
            "max_bus_temp_k": self.max_bus_temp_k,
            "min_battery_pct": self.min_battery_pct,
            "max_lh2_ullage_kpa": self.max_lh2_ullage_kpa,
            "boiloff_lox_t": self.boiloff_lox_t,
            "boiloff_lh2_t": self.boiloff_lh2_t,
            "boiloff_lch4_t": self.boiloff_lch4_t,
            "sel_events": self.sel_events,
            "sel_cleared": self.sel_cleared,
            "conjunctions_evaded": self.conjunctions_evaded,
            "avg_duty_cycle": self.avg_duty_cycle,
            "max_ops_per_tick": self.max_ops_per_tick,
            "max_mem_bytes": self.max_mem_bytes,
        }


@dataclass(frozen=True)
class SiteRegimeSummary:
    """Aggregated site FDIR survival statistics for a single hazard regime."""

    scenario: str
    runs: int
    survived: int
    failed: int
    pass_rate: float
    min_health: MetricSummary
    final_health: MetricSummary
    min_bus_temp_k: float
    max_bus_temp_k: float
    min_battery_pct: float
    max_lh2_ullage_kpa: float
    max_boiloff_lh2_t: float
    total_boiloff_t: float
    sel_events_total: int
    sel_cleared_total: int
    conjunctions_evaded_total: int
    avg_duty_cycle: float
    max_ops_per_tick: int
    outcome_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "scenario": self.scenario,
            "runs": self.runs,
            "survived": self.survived,
            "failed": self.failed,
            "pass_rate": self.pass_rate,
            "min_health": self.min_health.to_dict(),
            "final_health": self.final_health.to_dict(),
            "min_bus_temp_k": self.min_bus_temp_k,
            "max_bus_temp_k": self.max_bus_temp_k,
            "min_battery_pct": self.min_battery_pct,
            "max_lh2_ullage_kpa": self.max_lh2_ullage_kpa,
            "max_boiloff_lh2_t": self.max_boiloff_lh2_t,
            "total_boiloff_t": self.total_boiloff_t,
            "sel_events_total": self.sel_events_total,
            "sel_cleared_total": self.sel_cleared_total,
            "conjunctions_evaded_total": self.conjunctions_evaded_total,
            "avg_duty_cycle": self.avg_duty_cycle,
            "max_ops_per_tick": self.max_ops_per_tick,
            "outcome_counts": dict(self.outcome_counts),
        }


@dataclass(frozen=True)
class SiteSweepReport:
    """Aggregate report and autonomy test-stand readiness gate for ``step_site``."""

    lint_ok: bool
    lint_errors: tuple[str, ...]
    lint_warnings: tuple[str, ...]
    source_bytes: int
    estimated_ops: int
    scenarios: tuple[str, ...]
    seeds_per_scenario: int
    total_runs: int
    survived: int
    failed: int
    pass_rate: float
    hitl_ready: bool
    hitl_pass_rate_threshold: float
    hitl_cost_usd: int
    hitl_gate_reasons: tuple[str, ...]
    by_scenario: dict[str, SiteRegimeSummary]
    min_health: MetricSummary
    min_bus_temp_k: MetricSummary
    max_bus_temp_k: MetricSummary
    max_lh2_ullage_kpa: MetricSummary
    boiloff_lh2_t: MetricSummary
    outcome_counts: dict[str, int]
    worst_case_failures: tuple[SiteSeedOutcome, ...]
    per_run: tuple[SiteSeedOutcome, ...]
    workers_used: int
    executor: str
    elapsed_s: float
    mode: str = "site"

    def to_dict(self, *, include_per_run: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": self.mode,
            "lint": {
                "ok": self.lint_ok,
                "errors": list(self.lint_errors),
                "warnings": list(self.lint_warnings),
                "source_bytes": self.source_bytes,
                "estimated_ops": self.estimated_ops,
            },
            "scenarios": list(self.scenarios),
            "seeds_per_scenario": self.seeds_per_scenario,
            "total_runs": self.total_runs,
            "survived": self.survived,
            "failed": self.failed,
            "pass_rate": self.pass_rate,
            "hitl_ready": self.hitl_ready,
            "hitl_pass_rate_threshold": self.hitl_pass_rate_threshold,
            "hitl_cost_usd": self.hitl_cost_usd,
            "hitl_gate_reasons": list(self.hitl_gate_reasons),
            "by_scenario": {k: v.to_dict() for k, v in self.by_scenario.items()},
            "metrics": {
                "min_health": self.min_health.to_dict(),
                "min_bus_temp_k": self.min_bus_temp_k.to_dict(),
                "max_bus_temp_k": self.max_bus_temp_k.to_dict(),
                "max_lh2_ullage_kpa": self.max_lh2_ullage_kpa.to_dict(),
                "boiloff_lh2_t": self.boiloff_lh2_t.to_dict(),
            },
            "outcome_counts": dict(self.outcome_counts),
            "worst_case_failures": [f.to_dict() for f in self.worst_case_failures],
            "workers_used": self.workers_used,
            "executor": self.executor,
            "elapsed_s": round(self.elapsed_s, 4),
        }
        if include_per_run:
            payload["per_run"] = [r.to_dict() for r in self.per_run]
        return payload


@dataclass(frozen=True)
class _SiteWorkerTask:
    source: str
    cfg: SiteScenarioConfig


def _site_worker(task: _SiteWorkerTask) -> SiteSeedOutcome:
    res: SiteAutonomyResult = simulate_site_autonomy(
        task.source,
        task.cfg,
        ticks=task.cfg.ticks,
        seed=task.cfg.seed,
        record_trace=False,
    )
    return SiteSeedOutcome(
        scenario=res.scenario,
        seed=task.cfg.seed,
        survived=bool(res.survived),
        outcome=str(res.outcome),
        error=res.error,
        ticks_completed=int(res.ticks_completed),
        final_health=float(res.final_health),
        min_health=float(res.min_health),
        min_bus_temp_k=float(res.min_bus_temp_k),
        max_bus_temp_k=float(res.max_bus_temp_k),
        min_battery_pct=float(res.min_battery_pct),
        max_lh2_ullage_kpa=float(res.max_lh2_ullage_kpa),
        boiloff_lox_t=float(res.boiloff_lox_t),
        boiloff_lh2_t=float(res.boiloff_lh2_t),
        boiloff_lch4_t=float(res.boiloff_lch4_t),
        sel_events=int(res.sel_events),
        sel_cleared=int(res.sel_cleared),
        conjunctions_evaded=int(res.conjunctions_evaded),
        avg_duty_cycle=float(res.avg_duty_cycle),
        max_ops_per_tick=int(res.max_ops_per_tick),
        max_mem_bytes=int(res.max_mem_bytes),
    )


def _normalize_site_scenario(
    spec: str | SiteScenarioConfig | Mapping[str, Any],
    *,
    ticks: int,
    seed: int,
    perturb: bool,
) -> SiteScenarioConfig:
    if isinstance(spec, str):
        base = SiteScenarioConfig(scenario=spec, ticks=ticks, seed=seed)
    elif isinstance(spec, SiteScenarioConfig):
        base = spec
    elif isinstance(spec, Mapping):
        allowed = set(SiteScenarioConfig.__dataclass_fields__.keys())
        filtered = {k: v for k, v in spec.items() if k in allowed}
        base = SiteScenarioConfig(**filtered)
    else:
        raise TypeError(f"Unsupported site scenario spec: {type(spec)!r}")

    if base.scenario not in SITE_SCENARIOS:
        raise ValueError(f"Unknown site scenario: {base.scenario!r} (valid: {SITE_SCENARIOS})")

    eff_ticks = max(1, min(72, int(ticks)))
    if not perturb:
        return SiteScenarioConfig(
            scenario=base.scenario,
            ticks=eff_ticks,
            seed=seed,
            node_id=base.node_id,
            solar_cap_kw=base.solar_cap_kw,
            nuclear_gen_kw=base.nuclear_gen_kw,
            base_draw_kw=base.base_draw_kw,
            full_duty_draw_kw=base.full_duty_draw_kw,
            radiator_cap_kw=base.radiator_cap_kw,
            battery_cap_kwh=base.battery_cap_kwh,
            initial_battery_pct=base.initial_battery_pct,
            thermal_mass_kj_k=base.thermal_mass_kj_k,
            m_proxy_t=base.m_proxy_t,
            initial_bus_temp_k=base.initial_bus_temp_k,
            initial_lox_t=base.initial_lox_t,
            initial_lh2_t=base.initial_lh2_t,
            initial_lch4_t=base.initial_lch4_t,
        )

    rng = _deterministic_sub_rng("site_fdir", seed, base.scenario)
    return SiteScenarioConfig(
        scenario=base.scenario,
        ticks=eff_ticks,
        seed=seed,
        node_id=base.node_id,
        solar_cap_kw=round(base.solar_cap_kw * rng.uniform(0.95, 1.05), 3),
        nuclear_gen_kw=round(base.nuclear_gen_kw * rng.uniform(0.95, 1.05), 3),
        base_draw_kw=base.base_draw_kw,
        full_duty_draw_kw=round(base.full_duty_draw_kw * rng.uniform(0.96, 1.04), 3),
        radiator_cap_kw=round(base.radiator_cap_kw * rng.uniform(0.95, 1.05), 3),
        battery_cap_kwh=base.battery_cap_kwh,
        initial_battery_pct=round(max(0.75, min(0.96, base.initial_battery_pct + rng.uniform(-0.06, 0.05))), 4),
        thermal_mass_kj_k=base.thermal_mass_kj_k,
        m_proxy_t=base.m_proxy_t,
        initial_bus_temp_k=round(base.initial_bus_temp_k + rng.uniform(-7.0, 7.0), 3),
        initial_lox_t=base.initial_lox_t,
        initial_lh2_t=round(base.initial_lh2_t * rng.uniform(0.90, 1.15), 3),
        initial_lch4_t=base.initial_lch4_t,
    )


def run_site_fdir_sweep(
    source: str,
    seeds: int | Sequence[int] = 20,
    workers: int = 4,
    *,
    scenarios: Sequence[str | SiteScenarioConfig | Mapping[str, Any]] | None = None,
    ticks: int = 72,
    base_seed: int = 2000,
    perturb_environment: bool = True,
    hitl_pass_rate_threshold: float = DEFAULT_HITL_PASS_RATE_THRESHOLD,
    max_failure_diagnostics: int = 20,
    executor: ExecutorKind = "process",
    mp_context: str | None = None,
) -> SiteSweepReport:
    """Run parallel stress tests of ``step_site()`` across off-Earth hazard regimes.

    Tests lunar night, CME storm, high-heat thermal spikes, cryo boiloff, and
    combined stress regimes in parallel after validating ``source`` via
    ``lint_vm_source(mode="site")``.
    """
    t0 = time.perf_counter()
    seed_list = _resolve_seeds(seeds, base_seed)
    scenario_specs = tuple(scenarios) if scenarios is not None else DEFAULT_SITE_REGIMES
    if not scenario_specs:
        raise ValueError("scenarios must be non-empty")

    # Resolve scenario names up front (and validate scenario IDs early)
    scenario_names: list[str] = []
    for sp in scenario_specs:
        cfg_preview = _normalize_site_scenario(sp, ticks=ticks, seed=seed_list[0], perturb=False)
        scenario_names.append(cfg_preview.scenario)

    # 1. Static VM lint gate (site mode)
    lint_res = lint_vm_source(source, mode="site")
    if not lint_res.ok:
        empty = summarize_metric([])
        lint_fail = SiteSeedOutcome(
            scenario=scenario_names[0],
            seed=seed_list[0],
            survived=False,
            outcome="lint_error",
            error="; ".join(lint_res.errors),
            ticks_completed=0,
            final_health=0.0,
            min_health=0.0,
            min_bus_temp_k=0.0,
            max_bus_temp_k=0.0,
            min_battery_pct=0.0,
            max_lh2_ullage_kpa=0.0,
            boiloff_lox_t=0.0,
            boiloff_lh2_t=0.0,
            boiloff_lch4_t=0.0,
            sel_events=0,
            sel_cleared=0,
            conjunctions_evaded=0,
            avg_duty_cycle=0.0,
            max_ops_per_tick=0,
            max_mem_bytes=0,
        )
        return SiteSweepReport(
            lint_ok=False,
            lint_errors=lint_res.errors,
            lint_warnings=lint_res.warnings,
            source_bytes=lint_res.source_bytes,
            estimated_ops=lint_res.estimated_ops,
            scenarios=tuple(scenario_names),
            seeds_per_scenario=len(seed_list),
            total_runs=0,
            survived=0,
            failed=len(scenario_names) * len(seed_list),
            pass_rate=0.0,
            hitl_ready=False,
            hitl_pass_rate_threshold=float(hitl_pass_rate_threshold),
            hitl_cost_usd=HITL_AUTONOMY_COST_USD,
            hitl_gate_reasons=(f"Site VM linter failed with {len(lint_res.errors)} error(s)",),
            by_scenario={},
            min_health=empty,
            min_bus_temp_k=empty,
            max_bus_temp_k=empty,
            max_lh2_ullage_kpa=empty,
            boiloff_lh2_t=empty,
            outcome_counts={"lint_error": len(scenario_names) * len(seed_list)},
            worst_case_failures=(lint_fail,),
            per_run=(),
            workers_used=0,
            executor="inline",
            elapsed_s=time.perf_counter() - t0,
        )

    # 2. Build deterministic (scenario, seed) matrix
    tasks: list[_SiteWorkerTask] = []
    for sp in scenario_specs:
        for s_val in seed_list:
            cfg = _normalize_site_scenario(sp, ticks=ticks, seed=s_val, perturb=perturb_environment)
            tasks.append(_SiteWorkerTask(source=source, cfg=cfg))

    outcomes_raw, workers_used, exec_used = _map_parallel(
        _site_worker,
        tasks,
        workers=workers,
        executor=executor,
        mp_context=mp_context,
    )
    outcomes = tuple(outcomes_raw)

    # 3. Aggregate per-regime & overall survival metrics
    by_scenario: dict[str, SiteRegimeSummary] = {}
    unique_names = list(dict.fromkeys(scenario_names))
    for sc_name in unique_names:
        sc_runs = [o for o in outcomes if o.scenario == sc_name]
        sc_surv = sum(1 for o in sc_runs if o.survived)
        sc_fail = len(sc_runs) - sc_surv
        sc_counts: dict[str, int] = {}
        for o in sc_runs:
            sc_counts[o.outcome] = sc_counts.get(o.outcome, 0) + 1
        by_scenario[sc_name] = SiteRegimeSummary(
            scenario=sc_name,
            runs=len(sc_runs),
            survived=sc_surv,
            failed=sc_fail,
            pass_rate=(sc_surv / len(sc_runs)) if sc_runs else 0.0,
            min_health=summarize_metric([o.min_health for o in sc_runs]),
            final_health=summarize_metric([o.final_health for o in sc_runs]),
            min_bus_temp_k=min((o.min_bus_temp_k for o in sc_runs), default=0.0),
            max_bus_temp_k=max((o.max_bus_temp_k for o in sc_runs), default=0.0),
            min_battery_pct=min((o.min_battery_pct for o in sc_runs), default=0.0),
            max_lh2_ullage_kpa=max((o.max_lh2_ullage_kpa for o in sc_runs), default=0.0),
            max_boiloff_lh2_t=max((o.boiloff_lh2_t for o in sc_runs), default=0.0),
            total_boiloff_t=sum(o.boiloff_lox_t + o.boiloff_lh2_t + o.boiloff_lch4_t for o in sc_runs),
            sel_events_total=sum(o.sel_events for o in sc_runs),
            sel_cleared_total=sum(o.sel_cleared for o in sc_runs),
            conjunctions_evaded_total=sum(o.conjunctions_evaded for o in sc_runs),
            avg_duty_cycle=statistics.fmean([o.avg_duty_cycle for o in sc_runs]) if sc_runs else 0.0,
            max_ops_per_tick=max((o.max_ops_per_tick for o in sc_runs), default=0),
            outcome_counts=dict(sorted(sc_counts.items())),
        )

    survived = sum(1 for o in outcomes if o.survived)
    failed = len(outcomes) - survived
    pass_rate = (survived / len(outcomes)) if outcomes else 0.0

    outcome_counts: dict[str, int] = {}
    for o in outcomes:
        outcome_counts[o.outcome] = outcome_counts.get(o.outcome, 0) + 1
    outcome_counts = dict(sorted(outcome_counts.items()))

    failed_sorted = sorted(
        (o for o in outcomes if not o.survived),
        key=lambda o: (o.min_health, -o.max_bus_temp_k, o.scenario, o.seed),
    )
    worst_failures = tuple(failed_sorted[: max(1, int(max_failure_diagnostics))])

    gate_reasons: list[str] = []
    if pass_rate < float(hitl_pass_rate_threshold):
        gate_reasons.append(
            f"site pass_rate {pass_rate * 100.0:.2f}% < threshold {hitl_pass_rate_threshold * 100.0:.2f}%"
        )
    hitl_ready = bool(lint_res.ok and len(outcomes) > 0 and not gate_reasons)
    if hitl_ready:
        gate_reasons.append(
            f"PASSED autonomy gate ({survived}/{len(outcomes)} = {pass_rate * 100.0:.2f}%, 0 lint errors)"
        )

    return SiteSweepReport(
        lint_ok=True,
        lint_errors=lint_res.errors,
        lint_warnings=lint_res.warnings,
        source_bytes=lint_res.source_bytes,
        estimated_ops=lint_res.estimated_ops,
        scenarios=tuple(unique_names),
        seeds_per_scenario=len(seed_list),
        total_runs=len(outcomes),
        survived=survived,
        failed=failed,
        pass_rate=pass_rate,
        hitl_ready=hitl_ready,
        hitl_pass_rate_threshold=float(hitl_pass_rate_threshold),
        hitl_cost_usd=HITL_AUTONOMY_COST_USD,
        hitl_gate_reasons=tuple(gate_reasons),
        by_scenario=by_scenario,
        min_health=summarize_metric([o.min_health for o in outcomes]),
        min_bus_temp_k=summarize_metric([o.min_bus_temp_k for o in outcomes]),
        max_bus_temp_k=summarize_metric([o.max_bus_temp_k for o in outcomes]),
        max_lh2_ullage_kpa=summarize_metric([o.max_lh2_ullage_kpa for o in outcomes]),
        boiloff_lh2_t=summarize_metric([o.boiloff_lh2_t for o in outcomes]),
        outcome_counts=outcome_counts,
        worst_case_failures=worst_failures,
        per_run=outcomes,
        workers_used=workers_used,
        executor=exec_used,
        elapsed_s=time.perf_counter() - t0,
    )


# ---------------------------------------------------------------------------
# 3. Multi-Core Parallel Multi-Target Lambert Porkchop Workbench
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PorkchopTarget:
    """Specification of a Lambert porkchop transfer target."""

    target_id: str
    arrive_elements: KeplerianElements
    depart_elements: KeplerianElements = field(default_factory=lambda: DEFAULT_BODY_EPHEMERIDES["earth"])
    mu_central_km3_s2: float = MU_SUN
    depart_mu_km3_s2: float | None = MU_EARTH
    depart_parking_r_km: float | None = PLANETARY_BODIES["earth"].parking_radius_km
    arrive_mu_km3_s2: float | None = None
    arrive_parking_r_km: float | None = None
    tof_grid_hours: tuple[float, ...] | None = None
    prograde: bool = True


@dataclass(frozen=True)
class RankedLaunchWindow:
    """Single ranked Lambert transfer window across one or more target bodies."""

    rank: int
    target_id: str
    depart_tick: float
    arrive_tick: float
    depart_sim_hours: float
    tof_hours: float
    tof_days: float
    v_inf_depart_kms: float
    v_inf_arrive_kms: float
    c3_km2_s2: float
    dv_depart_kms: float
    dv_arrive_kms: float
    dv_total_kms: float
    dv_total_ms: float
    score: float
    prograde: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "target_id": self.target_id,
            "depart_tick": self.depart_tick,
            "arrive_tick": self.arrive_tick,
            "depart_sim_hours": self.depart_sim_hours,
            "tof_hours": self.tof_hours,
            "tof_days": round(self.tof_days, 3),
            "v_inf_depart_kms": round(self.v_inf_depart_kms, 4),
            "v_inf_arrive_kms": round(self.v_inf_arrive_kms, 4),
            "c3_km2_s2": round(self.c3_km2_s2, 4),
            "dv_depart_kms": round(self.dv_depart_kms, 4),
            "dv_arrive_kms": round(self.dv_arrive_kms, 4),
            "dv_total_kms": round(self.dv_total_kms, 4),
            "dv_total_ms": round(self.dv_total_ms, 2),
            "score": round(self.score, 4),
            "prograde": self.prograde,
        }


@dataclass(frozen=True)
class TargetPorkchopSummary:
    """Full stitched 2D porkchop matrix and top windows for one target."""

    target_id: str
    mu_central_km3_s2: float
    grid_shape: tuple[int, int]
    valid_cells: int
    dv_total_kms: MetricSummary
    c3_km2_s2: MetricSummary
    best_window: RankedLaunchWindow
    top_windows: tuple[RankedLaunchWindow, ...]
    depart_ticks: np.ndarray
    tof_hours: np.ndarray
    dv_total_matrix_kms: np.ndarray
    dv_depart_matrix_kms: np.ndarray
    dv_arrive_matrix_kms: np.ndarray
    v_inf_depart_matrix_kms: np.ndarray
    v_inf_arrive_matrix_kms: np.ndarray
    c3_matrix_km2_s2: np.ndarray
    solve_time_ms: float

    def to_dict(self, *, include_matrices: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "target_id": self.target_id,
            "mu_central_km3_s2": self.mu_central_km3_s2,
            "grid_shape": list(self.grid_shape),
            "valid_cells": self.valid_cells,
            "dv_total_kms": self.dv_total_kms.to_dict(),
            "c3_km2_s2": self.c3_km2_s2.to_dict(),
            "best_window": self.best_window.to_dict(),
            "top_windows": [w.to_dict() for w in self.top_windows],
            "solve_time_ms": round(self.solve_time_ms, 3),
        }
        if include_matrices:
            payload["depart_ticks"] = self.depart_ticks.tolist()
            payload["tof_hours"] = self.tof_hours.tolist()
            payload["dv_total_matrix_kms"] = np.round(self.dv_total_matrix_kms, 4).tolist()
            payload["c3_matrix_km2_s2"] = np.round(self.c3_matrix_km2_s2, 4).tolist()
        return payload


@dataclass(frozen=True)
class PorkchopSweepReport:
    """Multi-target parallel Lambert porkchop sweep summary & ranked windows."""

    targets: tuple[str, ...]
    total_lambert_solves: int
    by_target: dict[str, TargetPorkchopSummary]
    ranked_windows: tuple[RankedLaunchWindow, ...]
    best_window: RankedLaunchWindow
    workers_used: int
    executor: str
    elapsed_s: float
    mode: str = "porkchop"
    origin_node: str | None = None
    transfer_mode: str = "lambert"

    def to_dict(self, *, include_matrices: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "mode": self.mode,
            "targets": list(self.targets),
            "total_lambert_solves": self.total_lambert_solves,
            "best_window": self.best_window.to_dict(),
            "ranked_windows": [w.to_dict() for w in self.ranked_windows],
            "by_target": {
                tid: summary.to_dict(include_matrices=include_matrices)
                for tid, summary in self.by_target.items()
            },
            "workers_used": self.workers_used,
            "executor": self.executor,
            "elapsed_s": round(self.elapsed_s, 4),
        }
        if self.origin_node is not None:
            payload["origin_node"] = self.origin_node
        if self.transfer_mode != "lambert":
            payload["transfer_mode"] = self.transfer_mode
        return payload


def _coerce_kepler_elements(obj: KeplerianElements | Mapping[str, Any]) -> KeplerianElements:
    if isinstance(obj, KeplerianElements):
        return obj
    if isinstance(obj, Mapping):
        if "orbital_elements" in obj and isinstance(obj["orbital_elements"], Mapping):
            elem_map = dict(obj["orbital_elements"])
            if "parent_body" in obj and "parent_body" not in elem_map:
                elem_map["parent_body"] = obj["parent_body"]
            return KeplerianElements.from_dict(elem_map)
        return KeplerianElements.from_dict(obj)
    raise TypeError(f"Cannot coerce {type(obj)!r} to KeplerianElements")


def resolve_porkchop_target(
    spec: str | PorkchopTarget | Mapping[str, Any],
    *,
    default_depart: KeplerianElements | None = None,
    default_mu_central: float = MU_SUN,
    default_depart_mu: float | None = MU_EARTH,
    default_depart_parking_r_km: float | None = None,
    default_prograde: bool = True,
) -> PorkchopTarget:
    """Resolve a target name, catalog node dict, or ``PorkchopTarget`` into canonical form."""
    if isinstance(spec, PorkchopTarget):
        return spec

    dep_r_default = (
        default_depart_parking_r_km
        if default_depart_parking_r_km is not None
        else PLANETARY_BODIES["earth"].parking_radius_km
    )

    if isinstance(spec, str):
        raw_key = spec.strip().lower()
        body_key = _BODY_ALIASES.get(raw_key, raw_key)
        if body_key not in DEFAULT_BODY_EPHEMERIDES:
            known = sorted(set(DEFAULT_BODY_EPHEMERIDES.keys()) | set(_BODY_ALIASES.keys()))
            raise ValueError(f"Unknown porkchop target {spec!r}; known targets: {known}")
        arrive_el = DEFAULT_BODY_EPHEMERIDES[body_key]
        body_const = PLANETARY_BODIES.get(body_key)
        arrive_mu = body_const.mu_km3_s2 if body_const is not None else None
        arrive_r = body_const.parking_radius_km if body_const is not None else None
        if body_key == "moon":
            return PorkchopTarget(
                target_id=body_key,
                arrive_elements=arrive_el,
                depart_elements=default_depart or DEFAULT_BODY_EPHEMERIDES["leo_parking"],
                mu_central_km3_s2=MU_EARTH,
                depart_mu_km3_s2=None,
                depart_parking_r_km=None,
                arrive_mu_km3_s2=arrive_mu,
                arrive_parking_r_km=arrive_r,
                prograde=default_prograde,
            )
        return PorkchopTarget(
            target_id=body_key,
            arrive_elements=arrive_el,
            depart_elements=default_depart or DEFAULT_BODY_EPHEMERIDES["earth"],
            mu_central_km3_s2=default_mu_central,
            depart_mu_km3_s2=default_depart_mu,
            depart_parking_r_km=dep_r_default,
            arrive_mu_km3_s2=arrive_mu,
            arrive_parking_r_km=arrive_r,
            prograde=default_prograde,
        )

    if isinstance(spec, Mapping):
        tid = str(spec.get("target_id") or spec.get("node_id") or spec.get("id") or "custom_target")
        if "arrive_elements" in spec:
            arrive_el = _coerce_kepler_elements(spec["arrive_elements"])
        elif "elements" in spec:
            arrive_el = _coerce_kepler_elements(spec["elements"])
        elif "orbital_elements" in spec:
            arrive_el = _coerce_kepler_elements(spec["orbital_elements"])
        elif "semi_major_axis_km" in spec:
            arrive_el = _coerce_kepler_elements(spec)
        else:
            raise ValueError(f"Target mapping {tid!r} missing Keplerian elements")

        depart_el = (
            _coerce_kepler_elements(spec["depart_elements"])
            if "depart_elements" in spec and spec["depart_elements"] is not None
            else (default_depart or DEFAULT_BODY_EPHEMERIDES["earth"])
        )
        body_const = PLANETARY_BODIES.get(tid.lower())
        tof_override = (
            tuple(float(x) for x in spec["tof_grid_hours"])
            if spec.get("tof_grid_hours") is not None
            else None
        )
        return PorkchopTarget(
            target_id=tid,
            arrive_elements=arrive_el,
            depart_elements=depart_el,
            mu_central_km3_s2=float(spec.get("mu_central_km3_s2", default_mu_central)),
            depart_mu_km3_s2=(
                float(spec["depart_mu_km3_s2"])
                if "depart_mu_km3_s2" in spec and spec["depart_mu_km3_s2"] is not None
                else (None if "depart_mu_km3_s2" in spec else default_depart_mu)
            ),
            depart_parking_r_km=(
                float(spec["depart_parking_r_km"])
                if "depart_parking_r_km" in spec and spec["depart_parking_r_km"] is not None
                else (None if "depart_parking_r_km" in spec else dep_r_default)
            ),
            arrive_mu_km3_s2=(
                float(spec["arrive_mu_km3_s2"])
                if spec.get("arrive_mu_km3_s2") is not None
                else (body_const.mu_km3_s2 if body_const is not None else None)
            ),
            arrive_parking_r_km=(
                float(spec["arrive_parking_r_km"])
                if spec.get("arrive_parking_r_km") is not None
                else (body_const.parking_radius_km if body_const is not None else None)
            ),
            tof_grid_hours=tof_override,
            prograde=bool(spec.get("prograde", default_prograde)),
        )

    raise TypeError(f"Unsupported porkchop target specification: {type(spec)!r}")


@dataclass(frozen=True)
class _PorkchopChunkTask:
    target_idx: int
    chunk_idx: int
    target: PorkchopTarget
    depart_ticks_chunk: np.ndarray
    tof_hours_grid: np.ndarray


@dataclass(frozen=True)
class _PorkchopChunkResult:
    target_idx: int
    chunk_idx: int
    depart_ticks_chunk: np.ndarray
    v_inf_depart_kms: np.ndarray
    v_inf_arrive_kms: np.ndarray
    c3_km2_s2: np.ndarray
    dv_depart_kms: np.ndarray
    dv_arrive_kms: np.ndarray
    dv_total_kms: np.ndarray
    solve_time_ms: float


def _porkchop_chunk_worker(task: _PorkchopChunkTask) -> _PorkchopChunkResult:
    res = compute_porkchop(
        task.target.depart_elements,
        task.target.arrive_elements,
        task.depart_ticks_chunk,
        task.tof_hours_grid,
        task.target.mu_central_km3_s2,
        depart_mu_km3_s2=task.target.depart_mu_km3_s2,
        depart_parking_r_km=task.target.depart_parking_r_km,
        arrive_mu_km3_s2=task.target.arrive_mu_km3_s2,
        arrive_parking_r_km=task.target.arrive_parking_r_km,
        prograde=task.target.prograde,
        top_k=1,
    )
    return _PorkchopChunkResult(
        target_idx=task.target_idx,
        chunk_idx=task.chunk_idx,
        depart_ticks_chunk=res.depart_ticks,
        v_inf_depart_kms=res.v_inf_depart_kms,
        v_inf_arrive_kms=res.v_inf_arrive_kms,
        c3_km2_s2=res.c3_km2_s2,
        dv_depart_kms=res.dv_depart_kms,
        dv_arrive_kms=res.dv_arrive_kms,
        dv_total_kms=res.dv_total_kms,
        solve_time_ms=res.solve_time_ms,
    )


def _rank_target_windows(
    *,
    target_id: str,
    prograde: bool,
    depart_ticks: np.ndarray,
    tof_hours: np.ndarray,
    v_inf_dep: np.ndarray,
    v_inf_arr: np.ndarray,
    c3: np.ndarray,
    dv_dep: np.ndarray,
    dv_arr: np.ndarray,
    dv_tot: np.ndarray,
    top_k: int,
    min_window_sep_ticks: float,
    tof_weight_kms_per_day: float,
) -> tuple[RankedLaunchWindow, ...]:
    n_dep, n_tof = dv_tot.shape
    tof_days_grid = np.broadcast_to((tof_hours / 24.0)[None, :], (n_dep, n_tof))
    score_grid = dv_tot + float(tof_weight_kms_per_day) * tof_days_grid

    # Build deterministic sort key: finite cells first, then (score, dv_total, tof, depart_tick)
    candidates: list[tuple[float, float, float, float, int, int]] = []
    for i in range(n_dep):
        for j in range(n_tof):
            dvt = float(dv_tot[i, j])
            sc = float(score_grid[i, j])
            if not (math.isfinite(dvt) and math.isfinite(sc)):
                continue
            candidates.append((sc, dvt, float(tof_hours[j]), float(depart_ticks[i]), i, j))

    if not candidates:
        raise ValueError(f"No finite Lambert solutions found for target {target_id!r}")

    candidates.sort(key=lambda row: (row[0], row[1], row[2], row[3]))

    selected: list[RankedLaunchWindow] = []
    limit = max(1, int(top_k))
    sep = max(0.0, float(min_window_sep_ticks))
    for sc, dvt, th, dtick, i, j in candidates:
        if sep > 0.0 and any(abs(dtick - w.depart_tick) < sep for w in selected):
            continue
        selected.append(
            RankedLaunchWindow(
                rank=len(selected) + 1,
                target_id=target_id,
                depart_tick=dtick,
                arrive_tick=dtick + th / SIM_HOURS_PER_TICK,
                depart_sim_hours=dtick * SIM_HOURS_PER_TICK,
                tof_hours=th,
                tof_days=th / 24.0,
                v_inf_depart_kms=float(v_inf_dep[i, j]),
                v_inf_arrive_kms=float(v_inf_arr[i, j]),
                c3_km2_s2=float(c3[i, j]),
                dv_depart_kms=float(dv_dep[i, j]),
                dv_arrive_kms=float(dv_arr[i, j]),
                dv_total_kms=dvt,
                dv_total_ms=dvt * 1_000.0,
                score=sc,
                prograde=prograde,
            )
        )
        if len(selected) >= limit:
            break
    return tuple(selected)


def run_porkchop_sweep(
    targets: (
        Sequence[str | PorkchopTarget | Mapping[str, Any]]
        | Mapping[str, KeplerianElements | Mapping[str, Any]]
    ),
    departure_ticks: Sequence[float] | np.ndarray,
    tof_grid_hours: Sequence[float] | np.ndarray,
    workers: int = 8,
    *,
    depart_elements: KeplerianElements | Mapping[str, Any] | None = None,
    mu_central_km3_s2: float = MU_SUN,
    depart_mu_km3_s2: float | None = MU_EARTH,
    depart_parking_r_km: float | None = None,
    prograde: bool = True,
    top_k_per_target: int = 5,
    top_k_global: int = 10,
    min_window_sep_ticks: float = 0.0,
    tof_weight_kms_per_day: float = 0.0,
    chunk_rows: int = 16,
    executor: ExecutorKind = "process",
    mp_context: str | None = None,
    origin_node: str | None = None,
    transfer_mode: str = "lambert",
    catalog: Mapping[str, Any] | str | Path | None = None,
) -> PorkchopSweepReport:
    """Compute multi-target 3D Lambert porkchop grids in parallel across CPU cores.

    Tiles departure-tick rows into deterministic worker-independent chunks of
    ``chunk_rows`` so multi-core CPUs stay saturated while guaranteeing
    bit-for-bit identical matrices and ranked launch windows across worker counts.
    """
    t0 = time.perf_counter()
    if transfer_mode not in VALID_TRANSFER_MODES:
        raise ValueError(f"Unsupported transfer_mode {transfer_mode!r}; valid: {VALID_TRANSFER_MODES}")

    dep_arr = np.asarray(departure_ticks, dtype=np.float64).reshape(-1)
    tof_arr = np.asarray(tof_grid_hours, dtype=np.float64).reshape(-1)
    if dep_arr.size == 0 or tof_arr.size == 0:
        raise ValueError("departure_ticks and tof_grid_hours must be non-empty")

    catalog_ctx = _resolve_catalog_context(catalog)
    cat_nodes: Mapping[str, dict[str, Any]] = catalog_ctx.get("nodes", {})

    default_dep = _coerce_kepler_elements(depart_elements) if depart_elements is not None else None
    eff_mu_central = mu_central_km3_s2
    eff_depart_mu = depart_mu_km3_s2
    eff_depart_r = depart_parking_r_km

    if origin_node is not None and default_dep is None:
        o_key = _BODY_ALIASES.get(origin_node.strip().lower(), origin_node.strip().lower())
        if origin_node in cat_nodes and "orbital_elements" in cat_nodes[origin_node]:
            node_d = cat_nodes[origin_node]
            default_dep = _coerce_kepler_elements(node_d)
            b_const = PLANETARY_BODIES.get(o_key)
            if eff_depart_mu is MU_EARTH and b_const is not None:
                eff_depart_mu = b_const.mu_km3_s2
            if eff_depart_r is None and b_const is not None:
                eff_depart_r = b_const.parking_radius_km
        elif o_key in DEFAULT_BODY_EPHEMERIDES:
            default_dep = DEFAULT_BODY_EPHEMERIDES[o_key]
            b_const = PLANETARY_BODIES.get(o_key)
            if b_const is not None:
                eff_depart_mu = b_const.mu_km3_s2
                if eff_depart_r is None:
                    eff_depart_r = b_const.parking_radius_km
            elif o_key == "leo_parking":
                eff_depart_mu = None
                eff_depart_r = None

    raw_targets: list[str | PorkchopTarget | Mapping[str, Any]]
    if isinstance(targets, Mapping):
        raw_targets = [
            {"target_id": str(k), "arrive_elements": v}
            for k, v in targets.items()
        ]
    else:
        raw_targets = list(targets)
    if not raw_targets:
        raise ValueError("targets must be non-empty")

    expanded_targets: list[str | PorkchopTarget | Mapping[str, Any]] = []
    for spec in raw_targets:
        if isinstance(spec, str):
            s_strip = spec.strip()
            if s_strip.lower() in ("all", "*") and cat_nodes:
                for nid, ndata in cat_nodes.items():
                    if nid == origin_node or nid.lower() in ("sun", "earth"):
                        continue
                    if "orbital_elements" in ndata or "semi_major_axis_km" in ndata:
                        expanded_targets.append(ndata)
                continue
            if s_strip in cat_nodes and (
                "orbital_elements" in cat_nodes[s_strip] or "semi_major_axis_km" in cat_nodes[s_strip]
            ):
                expanded_targets.append(cat_nodes[s_strip])
                continue
        expanded_targets.append(spec)

    if not expanded_targets:
        raise ValueError("No valid targets resolved (check --targets and --catalog)")

    resolved_targets = [
        resolve_porkchop_target(
            spec,
            default_depart=default_dep,
            default_mu_central=eff_mu_central,
            default_depart_mu=eff_depart_mu,
            default_depart_parking_r_km=eff_depart_r,
            default_prograde=prograde,
        )
        for spec in expanded_targets
    ]
    eff_tof_weight = float(tof_weight_kms_per_day)
    if transfer_mode == "fast_burn":
        eff_tof_weight = max(eff_tof_weight, 0.015)
    elif transfer_mode == "low_energy":
        eff_tof_weight = 0.0
    seen_ids: set[str] = set()
    for tgt in resolved_targets:
        if tgt.target_id in seen_ids:
            raise ValueError(f"Duplicate porkchop target_id: {tgt.target_id!r}")
        seen_ids.add(tgt.target_id)

    # Tile each target's departure ticks into deterministic worker-independent chunks
    n_targets = len(resolved_targets)
    tile_rows = max(1, int(chunk_rows))

    tasks: list[_PorkchopChunkTask] = []
    for t_idx, tgt in enumerate(resolved_targets):
        tgt_tofs = (
            np.asarray(tgt.tof_grid_hours, dtype=np.float64).reshape(-1)
            if tgt.tof_grid_hours is not None
            else tof_arr
        )
        splits = [
            dep_arr[start : start + tile_rows]
            for start in range(0, dep_arr.size, tile_rows)
        ]
        for c_idx, dep_chunk in enumerate(splits):
            tasks.append(
                _PorkchopChunkTask(
                    target_idx=t_idx,
                    chunk_idx=c_idx,
                    target=tgt,
                    depart_ticks_chunk=dep_chunk,
                    tof_hours_grid=tgt_tofs,
                )
            )

    chunk_results, workers_used, exec_used = _map_parallel(
        _porkchop_chunk_worker,
        tasks,
        workers=workers,
        executor=executor,
        mp_context=mp_context,
    )

    # Stitch chunks back into exact per-target matrices in deterministic order
    grouped: dict[int, list[_PorkchopChunkResult]] = {i: [] for i in range(n_targets)}
    for cres in chunk_results:
        grouped[cres.target_idx].append(cres)

    by_target: dict[str, TargetPorkchopSummary] = {}
    all_candidates: list[RankedLaunchWindow] = []
    total_solves = 0

    for t_idx, tgt in enumerate(resolved_targets):
        parts = sorted(grouped[t_idx], key=lambda c: c.chunk_idx)
        stitched_dep = np.concatenate([p.depart_ticks_chunk for p in parts], axis=0)
        stitched_v_inf_dep = np.concatenate([p.v_inf_depart_kms for p in parts], axis=0)
        stitched_v_inf_arr = np.concatenate([p.v_inf_arrive_kms for p in parts], axis=0)
        stitched_c3 = np.concatenate([p.c3_km2_s2 for p in parts], axis=0)
        stitched_dv_dep = np.concatenate([p.dv_depart_kms for p in parts], axis=0)
        stitched_dv_arr = np.concatenate([p.dv_arrive_kms for p in parts], axis=0)
        stitched_dv_tot = np.concatenate([p.dv_total_kms for p in parts], axis=0)
        tgt_tofs = (
            np.asarray(tgt.tof_grid_hours, dtype=np.float64).reshape(-1)
            if tgt.tof_grid_hours is not None
            else tof_arr
        )

        top_w = _rank_target_windows(
            target_id=tgt.target_id,
            prograde=tgt.prograde,
            depart_ticks=stitched_dep,
            tof_hours=tgt_tofs,
            v_inf_dep=stitched_v_inf_dep,
            v_inf_arr=stitched_v_inf_arr,
            c3=stitched_c3,
            dv_dep=stitched_dv_dep,
            dv_arr=stitched_dv_arr,
            dv_tot=stitched_dv_tot,
            top_k=top_k_per_target,
            min_window_sep_ticks=min_window_sep_ticks,
            tof_weight_kms_per_day=eff_tof_weight,
        )
        total_solves += int(stitched_dv_tot.size)
        valid_cells = int(np.isfinite(stitched_dv_tot).sum())

        summary = TargetPorkchopSummary(
            target_id=tgt.target_id,
            mu_central_km3_s2=tgt.mu_central_km3_s2,
            grid_shape=(int(stitched_dv_tot.shape[0]), int(stitched_dv_tot.shape[1])),
            valid_cells=valid_cells,
            dv_total_kms=summarize_metric(stitched_dv_tot.ravel()),
            c3_km2_s2=summarize_metric(stitched_c3.ravel()),
            best_window=top_w[0],
            top_windows=top_w,
            depart_ticks=stitched_dep,
            tof_hours=tgt_tofs,
            dv_total_matrix_kms=stitched_dv_tot,
            dv_depart_matrix_kms=stitched_dv_dep,
            dv_arrive_matrix_kms=stitched_dv_arr,
            v_inf_depart_matrix_kms=stitched_v_inf_dep,
            v_inf_arrive_matrix_kms=stitched_v_inf_arr,
            c3_matrix_km2_s2=stitched_c3,
            solve_time_ms=sum(p.solve_time_ms for p in parts),
        )
        by_target[tgt.target_id] = summary
        all_candidates.extend(top_w)

    all_candidates.sort(
        key=lambda w: (w.score, w.dv_total_kms, w.tof_hours, w.depart_tick, w.target_id)
    )
    ranked_global = tuple(
        RankedLaunchWindow(
            rank=idx + 1,
            target_id=w.target_id,
            depart_tick=w.depart_tick,
            arrive_tick=w.arrive_tick,
            depart_sim_hours=w.depart_sim_hours,
            tof_hours=w.tof_hours,
            tof_days=w.tof_days,
            v_inf_depart_kms=w.v_inf_depart_kms,
            v_inf_arrive_kms=w.v_inf_arrive_kms,
            c3_km2_s2=w.c3_km2_s2,
            dv_depart_kms=w.dv_depart_kms,
            dv_arrive_kms=w.dv_arrive_kms,
            dv_total_kms=w.dv_total_kms,
            dv_total_ms=w.dv_total_ms,
            score=w.score,
            prograde=w.prograde,
        )
        for idx, w in enumerate(all_candidates[: max(1, int(top_k_global))])
    )

    return PorkchopSweepReport(
        targets=tuple(t.target_id for t in resolved_targets),
        total_lambert_solves=total_solves,
        by_target=by_target,
        ranked_windows=ranked_global,
        best_window=ranked_global[0],
        workers_used=workers_used,
        executor=exec_used,
        elapsed_s=time.perf_counter() - t0,
        origin_node=origin_node,
        transfer_mode=transfer_mode,
    )


# ---------------------------------------------------------------------------
# 4. Markdown Summary Formatter & Artifact Output Writer
# ---------------------------------------------------------------------------


def _format_rk4_markdown(report: RK4SweepReport) -> list[str]:
    gate_badge = "READY FOR $2,000 HITL" if report.hitl_ready else "BLOCKED (DO NOT PAY $2,000 HITL)"
    lines = [
        f"## RK4 Pre-Flight Monte Carlo Sweep ({report.vehicle_name} · {report.phase} @ {report.body_id})",
        "",
        f"- **HITL Gate**: **{gate_badge}**",
        f"- **Pass Rate**: `{report.passed}/{report.seeds_run}` ({report.pass_rate * 100.0:.2f}%, threshold >= {report.hitl_pass_rate_threshold * 100.0:.1f}%)",
        f"- **VM Lint**: `{'PASS' if report.lint_ok else 'FAIL'}` ({report.source_bytes:,} B, ~{report.estimated_ops} est. ops/step, {len(report.lint_errors)} errors)",
        f"- **Compute**: `{report.workers_used}` {report.executor} worker(s) in `{report.elapsed_s:.2f}s` ($0 in-sim cost)",
    ]
    if report.booster_pass_rate is not None:
        lines.append(
            f"- **Booster Recovery**: `{report.booster_passed}/{report.seeds_run}` ({report.booster_pass_rate * 100.0:.2f}%)"
        )
    if report.hitl_gate_reasons:
        lines.append(f"- **Gate Notes**: {'; '.join(report.hitl_gate_reasons)}")
    lines.extend(
        [
            "",
            "| Metric | Min | P05 | Median | Max |",
            "|---|---:|---:|---:|---:|",
            f"| Apoapsis (km) | {report.apoapsis_m.min / 1e3:.1f} | {report.apoapsis_m.p05 / 1e3:.1f} | {report.apoapsis_m.median / 1e3:.1f} | {report.apoapsis_m.max / 1e3:.1f} |",
            f"| Periapsis (km) | {report.periapsis_m.min / 1e3:.1f} | {report.periapsis_m.p05 / 1e3:.1f} | {report.periapsis_m.median / 1e3:.1f} | {report.periapsis_m.max / 1e3:.1f} |",
            f"| Expended Delta-V (m/s) | {report.delta_v_ms.min:.1f} | {report.delta_v_ms.p05:.1f} | {report.delta_v_ms.median:.1f} | {report.delta_v_ms.max:.1f} |",
            f"| Remaining Delta-V (m/s) | {report.remaining_dv_ms.min:.1f} | {report.remaining_dv_ms.p05:.1f} | {report.remaining_dv_ms.median:.1f} | {report.remaining_dv_ms.max:.1f} |",
            f"| Max-Q (kPa) | {report.max_q_pa.min / 1e3:.2f} | {report.max_q_pa.p05 / 1e3:.2f} | {report.max_q_pa.median / 1e3:.2f} | {report.max_q_pa.max / 1e3:.2f} |",
            f"| Peak G-Load (g) | {report.max_g_load.min:.2f} | {report.max_g_load.p05:.2f} | {report.max_g_load.median:.2f} | {report.max_g_load.max:.2f} |",
            "",
            f"- **Outcome Counts**: `{json.dumps(report.outcome_counts, sort_keys=True)}`",
        ]
    )
    if report.worst_case_failures:
        lines.extend(
            [
                "",
                "### Worst-Case RK4 Failures",
                "",
                "| Seed | Outcome | Wind (m/s) | Az (deg) | Periapsis (km) | Max-Q (kPa) | Error |",
                "|---:|---|---:|---:|---:|---:|---|",
            ]
        )
        for diag in report.worst_case_failures[:8]:
            err_txt = (diag.error or "").replace("|", "/")[:80]
            lines.append(
                f"| {diag.seed} | `{diag.outcome}` | {diag.wind_shear_ms:.1f} | {diag.launch_azimuth_deg:.2f} | "
                f"{diag.periapsis_m / 1e3:.1f} | {diag.max_q_pa / 1e3:.2f} | {err_txt} |"
            )
    lines.append("")
    return lines


def _format_site_markdown(report: SiteSweepReport) -> list[str]:
    gate_badge = "READY FOR $750 AUTONOMY STAND" if report.hitl_ready else "BLOCKED (DO NOT PAY $750 STAND)"
    lines = [
        "## Off-Earth Site FDIR Stress Sweep (`step_site`)",
        "",
        f"- **Autonomy Gate**: **{gate_badge}**",
        f"- **Overall Survival**: `{report.survived}/{report.total_runs}` ({report.pass_rate * 100.0:.2f}%, {report.seeds_per_scenario} seeds x {len(report.scenarios)} regimes)",
        f"- **VM Lint**: `{'PASS' if report.lint_ok else 'FAIL'}` ({report.source_bytes:,} B, ~{report.estimated_ops} est. ops/tick, {len(report.lint_errors)} errors)",
        f"- **Compute**: `{report.workers_used}` {report.executor} worker(s) in `{report.elapsed_s:.2f}s`",
        "",
    ]
    if report.by_scenario:
        lines.extend(
            [
                "| Regime | Survived | Min Health | Bus T Range (K) | Min Batt | Max LH2 (kPa) | Max LH2 Boiloff (t) | SEL Cleared |",
                "|---|---:|---:|---|---:|---:|---:|---:|",
            ]
        )
        for sc_name, sc in report.by_scenario.items():
            lines.append(
                f"| `{sc_name}` | {sc.survived}/{sc.runs} ({sc.pass_rate * 100.0:.0f}%) | {sc.min_health.min:.3f} | "
                f"{sc.min_bus_temp_k:.1f}..{sc.max_bus_temp_k:.1f} | {sc.min_battery_pct * 100.0:.1f}% | "
                f"{sc.max_lh2_ullage_kpa:.1f} | {sc.max_boiloff_lh2_t:.3f} | {sc.sel_cleared_total}/{sc.sel_events_total} |"
            )
    if report.worst_case_failures:
        lines.extend(
            [
                "",
                "### Worst-Case Site Failures",
                "",
                "| Regime | Seed | Outcome | Min Health | Max T (K) | Error |",
                "|---|---:|---|---:|---:|---|",
            ]
        )
        for fail in report.worst_case_failures[:8]:
            err_txt = (fail.error or "").replace("|", "/")[:80]
            lines.append(
                f"| `{fail.scenario}` | {fail.seed} | `{fail.outcome}` | {fail.min_health:.3f} | {fail.max_bus_temp_k:.1f} | {err_txt} |"
            )
    lines.append("")
    return lines


def _format_porkchop_markdown(report: PorkchopSweepReport) -> list[str]:
    lines = [
        "## Multi-Target Lambert Porkchop Sweep",
        "",
        f"- **Targets**: `{', '.join(report.targets)}`",
        f"- **Total Lambert Solves**: `{report.total_lambert_solves:,}` across `{report.workers_used}` {report.executor} worker(s) in `{report.elapsed_s:.3f}s`",
        f"- **Top Window**: `{report.best_window.target_id}` @ tick `{report.best_window.depart_tick:.1f}`, TOF `{report.best_window.tof_hours:.1f} h` ({report.best_window.tof_days:.1f} d), total dV `{report.best_window.dv_total_kms:.3f} km/s` (`C3={report.best_window.c3_km2_s2:.2f} km^2/s^2`)",
        "",
        "| Rank | Target | Depart Tick | Arrive Tick | TOF (h) | TOF (d) | dV Dep (km/s) | dV Arr (km/s) | Total dV (km/s) | C3 (km^2/s^2) |",
        "|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for win in report.ranked_windows[:10]:
        lines.append(
            f"| {win.rank} | `{win.target_id}` | {win.depart_tick:.1f} | {win.arrive_tick:.1f} | "
            f"{win.tof_hours:.1f} | {win.tof_days:.1f} | {win.dv_depart_kms:.3f} | {win.dv_arrive_kms:.3f} | "
            f"**{win.dv_total_kms:.3f}** | {win.c3_km2_s2:.2f} |"
        )
    lines.append("")
    return lines


def format_markdown_summary(
    report: RK4SweepReport | SiteSweepReport | PorkchopSweepReport | Mapping[str, Any],
) -> str:
    """Format one or all sweep reports into a concise, judge-ready Markdown summary."""
    lines = ["# Space Race Pre-Flight HITL & Porkchop Workbench Summary", ""]
    if isinstance(report, RK4SweepReport):
        lines.extend(_format_rk4_markdown(report))
    elif isinstance(report, SiteSweepReport):
        lines.extend(_format_site_markdown(report))
    elif isinstance(report, PorkchopSweepReport):
        lines.extend(_format_porkchop_markdown(report))
    elif isinstance(report, Mapping):
        if "rk4" in report and isinstance(report["rk4"], RK4SweepReport):
            lines.extend(_format_rk4_markdown(report["rk4"]))
        if "site" in report and isinstance(report["site"], SiteSweepReport):
            lines.extend(_format_site_markdown(report["site"]))
        if "porkchop" in report and isinstance(report["porkchop"], PorkchopSweepReport):
            lines.extend(_format_porkchop_markdown(report["porkchop"]))
    else:
        raise TypeError(f"Unsupported report type: {type(report)!r}")
    return "\n".join(lines).rstrip() + "\n"


def resolve_output_paths(out_path: str | Path) -> tuple[Path, Path]:
    """Resolve ``--out <path>`` into deterministic ``(json_path, markdown_path)`` pair."""
    p = Path(out_path)
    if p.exists() and p.is_dir():
        return (p / "sweep_report.json", p / "sweep_report.md")
    suffix = p.suffix.lower()
    if suffix == ".json":
        return (p, p.with_suffix(".md"))
    if suffix in (".md", ".markdown"):
        return (p.with_suffix(".json"), p)
    return (p.with_suffix(".json"), p.with_suffix(".md"))


def write_sweep_outputs(
    out_path: str | Path,
    payload: Mapping[str, Any],
    markdown: str,
) -> tuple[Path, Path]:
    """Write structured JSON report + concise Markdown summary to disk."""
    json_path, md_path = resolve_output_paths(out_path)
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(payload, indent=2, sort_keys=False, allow_nan=False) + "\n",
        encoding="utf-8",
    )
    md_path.write_text(markdown, encoding="utf-8")
    return (json_path, md_path)


# ---------------------------------------------------------------------------
# 5. CLI Entrypoint (`python -m swarm_rocket.spacerace.sweep_workbench`)
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m swarm_rocket.spacerace.sweep_workbench",
        description=(
            "Multi-core parallel pre-flight HITL RK4 Monte Carlo, site FDIR, "
            "and Lambert porkchop workbench ($0 local qualification before HITL)."
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("rk4", "site", "porkchop", "all"),
        default="all",
        help="Workbench sweep mode to run (default: all).",
    )
    parser.add_argument(
        "--seeds",
        type=int,
        default=100,
        help="Monte Carlo seed count for RK4 (and for site in --mode site; default: 100).",
    )
    parser.add_argument(
        "--site-seeds",
        type=int,
        default=None,
        help="Optional per-regime seed count for site sweep in --mode all (default: min(20, seeds)).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Number of parallel CPU workers (default: 8).",
    )
    parser.add_argument(
        "--executor",
        choices=("process", "thread"),
        default="process",
        help="Parallel backend executor (default: process).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output path (writes paired structured JSON and Markdown summary files).",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Stdout summary format (default: markdown).",
    )
    parser.add_argument(
        "--base-seed",
        type=int,
        default=1000,
        help="Deterministic base RNG seed (default: 1000).",
    )
    parser.add_argument(
        "--source",
        type=Path,
        default=None,
        help="Optional path to flight or site VM Python-subset script file (for --mode rk4 or --mode site).",
    )
    parser.add_argument(
        "--flight-source",
        type=Path,
        default=None,
        help="Optional path to flight VM script file (overrides --source for rk4).",
    )
    parser.add_argument(
        "--site-source",
        type=Path,
        default=None,
        help="Optional path to site VM script file (overrides --source for site).",
    )
    parser.add_argument(
        "--booster-source",
        type=Path,
        default=None,
        help="Optional path to Stage-1 booster_landing VM script for coupled RK4 sweeps.",
    )
    parser.add_argument(
        "--phase",
        choices=("ascent", "booster_landing", "powered_descent", "atmospheric_reentry", "orbital_docking"),
        default="ascent",
        help="RK4 flight phase (default: ascent).",
    )
    parser.add_argument(
        "--body",
        type=str,
        default="earth",
        help="RK4 launch/flight planetary body (default: earth).",
    )
    parser.add_argument(
        "--azimuth",
        type=float,
        default=90.0,
        help="Nominal launch azimuth in degrees (default: 90.0).",
    )
    parser.add_argument(
        "--azimuth-jitter",
        type=float,
        default=2.0,
        help="Symmetric launch azimuth perturbation half-width in degrees (default: 2.0).",
    )
    parser.add_argument(
        "--wind-min",
        type=float,
        default=0.0,
        help="Minimum synoptic wind shear m/s (default: 0.0).",
    )
    parser.add_argument(
        "--wind-max",
        type=float,
        default=26.0,
        help="Maximum synoptic wind shear m/s (default: 26.0).",
    )
    parser.add_argument(
        "--hitl-threshold",
        type=float,
        default=DEFAULT_HITL_PASS_RATE_THRESHOLD,
        help="Minimum pass-rate threshold for hitl_ready gate (default: 0.98).",
    )
    parser.add_argument(
        "--targets",
        type=str,
        default="mars,venus,belt_ceres",
        help="Comma-separated porkchop target bodies (default: mars,venus,belt_ceres).",
    )
    parser.add_argument(
        "--depart-start",
        type=float,
        default=0.0,
        help="Porkchop departure grid start tick (default: 0.0).",
    )
    parser.add_argument(
        "--depart-end",
        type=float,
        default=2500.0,
        help="Porkchop departure grid end tick (default: 2500.0).",
    )
    parser.add_argument(
        "--depart-steps",
        type=int,
        default=50,
        help="Number of departure ticks in porkchop grid (default: 50).",
    )
    parser.add_argument(
        "--tof-min",
        type=float,
        default=2400.0,
        help="Porkchop minimum TOF in hours (default: 2400.0).",
    )
    parser.add_argument(
        "--tof-max",
        type=float,
        default=12000.0,
        help="Porkchop maximum TOF in hours (default: 12000.0).",
    )
    parser.add_argument(
        "--tof-steps",
        type=int,
        default=40,
        help="Number of TOF grid points in porkchop grid (default: 40).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=10,
        help="Number of top launch windows to return (default: 10).",
    )
    parser.add_argument(
        "--include-per-seed",
        action="store_true",
        help="Include full per-seed/per-run rows in emitted JSON.",
    )
    parser.add_argument(
        "--include-matrices",
        action="store_true",
        help="Include 2D porkchop matrices in emitted JSON.",
    )
    parser.add_argument(
        "--catalog",
        type=Path,
        default=None,
        help="Optional path to GET /v1/catalog JSON snapshot to resolve nodes, kits, and spaceports.",
    )
    parser.add_argument(
        "--origin-node",
        type=str,
        default=None,
        help="Optional origin spaceport or catalog node id (e.g. earth_cape, earth, moon, leo_parking).",
    )
    parser.add_argument(
        "--target-alt",
        type=float,
        default=None,
        help="Optional target orbital altitude in meters (e.g. 220000, 400000, 560000, 620000).",
    )
    parser.add_argument(
        "--payload-mass",
        type=float,
        default=0.0,
        help="Payload mass in tonnes (default: 0.0).",
    )
    parser.add_argument(
        "--cargo",
        type=str,
        default=None,
        help="Optional JSON dict of commodity->tonnes cargo manifest (e.g. '{\"water_ice\": 4.0}').",
    )
    parser.add_argument(
        "--kits",
        type=str,
        default=None,
        help="Optional comma-separated kit IDs or JSON list of kit IDs/objects.",
    )
    parser.add_argument(
        "--target-body",
        type=str,
        default=None,
        help="Optional Land-Anywhere target body id (e.g. moon, mars, belt_ceres).",
    )
    parser.add_argument(
        "--target-lat",
        type=float,
        default=None,
        help="Optional Land-Anywhere target latitude in degrees [-89.9, 89.9].",
    )
    parser.add_argument(
        "--target-lon",
        type=float,
        default=None,
        help="Optional Land-Anywhere target longitude in degrees [-180.0, 180.0].",
    )
    parser.add_argument(
        "--transfer-mode",
        choices=VALID_TRANSFER_MODES,
        default="lambert",
        help="Orbital transfer mode (default: lambert).",
    )
    parser.add_argument(
        "--entry-fpa",
        type=float,
        default=-3.5,
        help="Atmospheric reentry flight-path angle in degrees [-89.0, -0.1] (default: -3.5).",
    )
    parser.add_argument(
        "--strict-gate",
        action="store_true",
        help="Exit with status 2 if any executed HITL/autonomy gate is not ready.",
    )
    return parser


def _default_flight_source_for_phase(phase: FlightPhase, body_id: str) -> str:
    if phase == "booster_landing":
        return REUSABLE_BOOSTER_LANDING_SRC
    if phase == "atmospheric_reentry":
        return ATMOSPHERIC_REENTRY_SRC
    if phase == "orbital_docking":
        return ORBITAL_DOCKING_SRC
    if phase == "powered_descent":
        return VACUUM_TRANSFER_SRC
    if body_id.strip().lower() != "earth":
        return VACUUM_TRANSFER_SRC
    return STARTER_LEO_ASCENT_SRC


def _parse_cli_cargo(raw: str | None) -> dict[str, float] | None:
    if raw is None or not raw.strip():
        return None
    obj = json.loads(raw)
    if not isinstance(obj, Mapping):
        raise ValueError("--cargo must be a JSON object mapping commodity -> tonnes")
    return {str(k): float(v) for k, v in obj.items()}


def _parse_cli_kits(raw: str | None) -> list[str | Mapping[str, Any]] | None:
    if raw is None or not raw.strip():
        return None
    s = raw.strip()
    if s.startswith("["):
        obj = json.loads(s)
        if not isinstance(obj, list):
            raise ValueError("--kits JSON must be a list")
        return obj
    return [part.strip() for part in s.split(",") if part.strip()]


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    t_all = time.perf_counter()
    reports: dict[str, Any] = {}
    json_payload: dict[str, Any] = {
        "mode": args.mode,
        "workers": args.workers,
        "executor": args.executor,
    }
    catalog_data = load_catalog_snapshot(args.catalog) if args.catalog is not None else None
    if args.catalog is not None:
        json_payload["catalog"] = str(args.catalog)

    cargo_map = _parse_cli_cargo(args.cargo)
    kits_list = _parse_cli_kits(args.kits)

    custom_source = args.source.read_text(encoding="utf-8") if args.source is not None else None
    flight_override = (
        args.flight_source.read_text(encoding="utf-8")
        if args.flight_source is not None
        else (custom_source if args.mode == "rk4" else None)
    )
    site_override = (
        args.site_source.read_text(encoding="utf-8")
        if args.site_source is not None
        else (custom_source if args.mode == "site" else None)
    )
    booster_src = (
        args.booster_source.read_text(encoding="utf-8") if args.booster_source is not None else None
    )

    gate_ok = True

    if args.mode in ("rk4", "all"):
        flight_src = (
            flight_override
            if flight_override is not None
            else _default_flight_source_for_phase(args.phase, args.body)
        )
        rk4_report = run_rk4_monte_carlo_sweep(
            flight_src,
            STARTER_LIFTER_MK1_CFG,
            seeds=args.seeds,
            workers=args.workers,
            base_seed=args.base_seed,
            phase=args.phase,
            body_id=args.body,
            launch_azimuth_deg=args.azimuth,
            azimuth_jitter_deg=args.azimuth_jitter,
            wind_shear_range_ms=(args.wind_min, args.wind_max),
            target_alt_m=args.target_alt,
            payload_mass_t=args.payload_mass,
            booster_source=booster_src,
            hitl_pass_rate_threshold=args.hitl_threshold,
            executor=args.executor,
            origin_node=args.origin_node,
            kits=kits_list,
            cargo=cargo_map,
            target_body=args.target_body,
            target_lat_deg=args.target_lat,
            target_lon_deg=args.target_lon,
            transfer_mode=args.transfer_mode,
            entry_fpa_deg=args.entry_fpa,
            catalog=catalog_data,
        )
        reports["rk4"] = rk4_report
        json_payload["rk4"] = rk4_report.to_dict(include_per_seed=args.include_per_seed)
        gate_ok = gate_ok and rk4_report.hitl_ready

    if args.mode in ("site", "all"):
        site_src = site_override if site_override is not None else SITE_AUTONOMY_FDIR_SRC
        site_seeds = (
            args.site_seeds
            if args.site_seeds is not None
            else (args.seeds if args.mode == "site" else min(20, args.seeds))
        )
        site_report = run_site_fdir_sweep(
            site_src,
            seeds=site_seeds,
            workers=args.workers,
            base_seed=args.base_seed + 1000,
            hitl_pass_rate_threshold=args.hitl_threshold,
            executor=args.executor,
        )
        reports["site"] = site_report
        json_payload["site"] = site_report.to_dict(include_per_run=args.include_per_seed)
        gate_ok = gate_ok and site_report.hitl_ready

    if args.mode in ("porkchop", "all"):
        target_list = [t.strip() for t in args.targets.split(",") if t.strip()]
        dep_grid = np.linspace(args.depart_start, args.depart_end, max(2, args.depart_steps))
        tof_grid = np.linspace(args.tof_min, args.tof_max, max(2, args.tof_steps))
        porkchop_report = run_porkchop_sweep(
            target_list,
            dep_grid,
            tof_grid,
            workers=args.workers,
            top_k_per_target=min(5, args.top_k),
            top_k_global=args.top_k,
            executor=args.executor,
            origin_node=args.origin_node,
            transfer_mode=args.transfer_mode,
            catalog=catalog_data,
        )
        reports["porkchop"] = porkchop_report
        json_payload["porkchop"] = porkchop_report.to_dict(include_matrices=args.include_matrices)

    json_payload["hitl_ready"] = gate_ok
    json_payload["total_elapsed_s"] = round(time.perf_counter() - t_all, 4)

    markdown = format_markdown_summary(reports)

    if args.out is not None:
        json_path, md_path = resolve_output_paths(args.out)
        json_payload["artifacts"] = {
            "json": str(json_path),
            "markdown": str(md_path),
        }
        write_sweep_outputs(args.out, json_payload, markdown)

    if args.format == "json":
        sys.stdout.write(json.dumps(json_payload, indent=2, allow_nan=False) + "\n")
    else:
        sys.stdout.write(markdown)
        if args.out is not None:
            json_path, md_path = resolve_output_paths(args.out)
            sys.stdout.write(f"\nWrote JSON: {json_path}\nWrote Markdown: {md_path}\n")

    if args.strict_gate and not gate_ok:
        return 2
    return 0


__all__ = [
    "DEFAULT_BODY_EPHEMERIDES",
    "DEFAULT_HITL_PASS_RATE_THRESHOLD",
    "DEFAULT_SITE_REGIMES",
    "ExecutorKind",
    "HITL_AUTONOMY_COST_USD",
    "HITL_FLIGHT_COST_USD",
    "MetricSummary",
    "PorkchopSweepReport",
    "PorkchopTarget",
    "RK4FailureDiagnostic",
    "RK4SeedOutcome",
    "RK4SweepReport",
    "RankedLaunchWindow",
    "SiteRegimeSummary",
    "SiteSeedOutcome",
    "SiteSweepReport",
    "TargetPorkchopSummary",
    "VALID_TRANSFER_MODES",
    "build_arg_parser",
    "format_markdown_summary",
    "load_catalog_snapshot",
    "main",
    "resolve_output_paths",
    "resolve_porkchop_target",
    "run_porkchop_sweep",
    "run_rk4_monte_carlo_sweep",
    "run_site_fdir_sweep",
    "summarize_metric",
    "write_sweep_outputs",
]


if __name__ == "__main__":
    raise SystemExit(main())
