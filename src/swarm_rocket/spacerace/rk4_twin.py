"""Space Race exact 0.5 s polar 2D RK4 flight physics twin & off-Earth site simulator.

Matches `/docs/physics` and `/docs/flight-vm` verbatim:
- 0.5 s polar 2D RK4 equations of motion `(r, theta, v_r, v_t)`
- Elevation-shifted barometric atmosphere, synoptic/jet-stream wind shear,
  transonic/supersonic ascent drag, constant-Cd booster recovery drag,
  nozzle backpressure & 0.32 deep-throttle floor, vacuum-only atmospheric block
- Exact raw `telem` input dictionary (zero pre-solved guidance helpers) and
  strict `FlightPhase` actuator contract (no auto-SECO, no default retrograde)
- 8-substep Stefan-Boltzmann T^4 thermal bus, 395 K runaway (-28% health/tick),
  218 K freeze / 238 K cold-battery derate, Second-Law Carnot ZBO cryogenics
  (LOX 90.2 K / LH2 20.3 K / LCH4 111.6 K, 285 kPa relief), and SEL latching
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Literal

from swarm_rocket.spacerace.vm_linter import (
    VmCompileError,
    VmRuntimeError,
    compile_vm_program,
    vm_clamp,
)

G0_MS2: float = 9.80665
SIM_HOURS_PER_TICK: float = 8.64
SIM_SECONDS_PER_TICK: float = 31_104.0
RK4_DT_S: float = 0.5
MIN_THROTTLE: float = 0.32
P0_EARTH_PA: float = 101_325.0

FlightPhase = Literal[
    "ascent",
    "booster_landing",
    "powered_descent",
    "atmospheric_reentry",
    "orbital_docking",
]

COMMODITIES: tuple[str, ...] = (
    "regolith",
    "water_ice",
    "lox",
    "lh2",
    "rp1",
    "lch4",
    "xenon",
    "metals",
    "silicon",
    "rare_earths",
    "refined_rare",
    "structural_parts",
    "avionics",
    "thorium_isotopes",
    "pgms",
    "zero_g_semiconductors",
    "zblan_fiber",
    "zero_g_biopharma",
)

DEPOSIT_COMMODITIES: tuple[str, ...] = (
    "regolith",
    "water_ice",
    "rare_earths",
    "thorium_isotopes",
    "pgms",
)


@dataclass(frozen=True)
class PlanetaryBody:
    """Exact planetary constants from `/docs/physics` Planetary Constants Table."""

    body_id: str
    g0_ms2: float
    radius_m: float
    mu_m3_s2: float
    rot_vel_eq_ms: float
    temp0_k: float
    rho0_kg_m3: float
    p0_pa: float
    h_scale_m: float
    atm_top_m: float
    gamma_r: float
    k_sg: float
    parking_alt_m: float
    min_safe_peri_m: float
    v_circ_ms: float
    wind_peak_alt_m: float = 0.0
    wind_width_m: float = 4_000.0
    wind_amp_ms: float = 0.0
    chute_max_mass_t: float = 0.0


PLANETARY_BODIES: dict[str, PlanetaryBody] = {
    "earth": PlanetaryBody(
        body_id="earth",
        g0_ms2=9.80665,
        radius_m=6_371_000.0,
        mu_m3_s2=3.986004418e14,
        rot_vel_eq_ms=465.1,
        temp0_k=288.0,
        rho0_kg_m3=1.225,
        p0_pa=101_325.0,
        h_scale_m=8_400.0,
        atm_top_m=110_000.0,
        gamma_r=401.8,
        k_sg=1.7415e-4,
        parking_alt_m=220_000.0,
        min_safe_peri_m=145_000.0,
        v_circ_ms=7_772.5,
        wind_peak_alt_m=11_500.0,
        wind_width_m=4_200.0,
        wind_amp_ms=26.0,
        chute_max_mass_t=14.0,
    ),
    "moon": PlanetaryBody(
        body_id="moon",
        g0_ms2=1.625,
        radius_m=1_737_400.0,
        mu_m3_s2=4.9048695e12,
        rot_vel_eq_ms=4.62,
        temp0_k=210.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=100_000.0,
        min_safe_peri_m=45_000.0,
        v_circ_ms=1_634.0,
    ),
    "mars": PlanetaryBody(
        body_id="mars",
        g0_ms2=3.721,
        radius_m=3_389_500.0,
        mu_m3_s2=4.282837e13,
        rot_vel_eq_ms=241.2,
        temp0_k=215.0,
        rho0_kg_m3=0.020,
        p0_pa=610.0,
        h_scale_m=11_100.0,
        atm_top_m=115_000.0,
        gamma_r=250.0,
        k_sg=1.90e-4,
        parking_alt_m=250_000.0,
        min_safe_peri_m=150_000.0,
        v_circ_ms=3_430.0,
        wind_peak_alt_m=9_000.0,
        wind_width_m=4_500.0,
        wind_amp_ms=14.0,
        chute_max_mass_t=0.0,
    ),
    "venus": PlanetaryBody(
        body_id="venus",
        g0_ms2=8.870,
        radius_m=6_051_800.0,
        mu_m3_s2=3.24859e14,
        rot_vel_eq_ms=1.81,
        temp0_k=310.0,
        rho0_kg_m3=1.100,
        p0_pa=90_985.0,
        h_scale_m=14_500.0,
        atm_top_m=180_000.0,
        gamma_r=250.0,
        k_sg=1.90e-4,
        parking_alt_m=300_000.0,
        min_safe_peri_m=215_000.0,
        v_circ_ms=7_152.0,
        wind_peak_alt_m=18_000.0,
        wind_width_m=6_000.0,
        wind_amp_ms=38.0,
        chute_max_mass_t=14.0,
    ),
    "mercury": PlanetaryBody(
        body_id="mercury",
        g0_ms2=3.700,
        radius_m=2_439_700.0,
        mu_m3_s2=2.2032e13,
        rot_vel_eq_ms=3.03,
        temp0_k=340.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=150_000.0,
        min_safe_peri_m=67_500.0,
        v_circ_ms=2_917.0,
    ),
    "belt_ceres": PlanetaryBody(
        body_id="belt_ceres",
        g0_ms2=0.284,
        radius_m=469_700.0,
        mu_m3_s2=6.26325e10,
        rot_vel_eq_ms=92.6,
        temp0_k=130.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=50_000.0,
        min_safe_peri_m=22_500.0,
        v_circ_ms=347.0,
    ),
    "belt_psyche": PlanetaryBody(
        body_id="belt_psyche",
        g0_ms2=0.124,
        radius_m=111_000.0,
        mu_m3_s2=1.53e9,
        rot_vel_eq_ms=46.2,
        temp0_k=130.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=25_000.0,
        min_safe_peri_m=11_250.0,
        v_circ_ms=106.0,
    ),
    "jupiter_io": PlanetaryBody(
        body_id="jupiter_io",
        g0_ms2=1.796,
        radius_m=1_821_600.0,
        mu_m3_s2=5.959916e12,
        rot_vel_eq_ms=75.3,
        temp0_k=110.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=100_000.0,
        min_safe_peri_m=45_000.0,
        v_circ_ms=1_761.0,
    ),
    "jupiter_europa": PlanetaryBody(
        body_id="jupiter_europa",
        g0_ms2=1.315,
        radius_m=1_560_800.0,
        mu_m3_s2=3.202739e12,
        rot_vel_eq_ms=32.0,
        temp0_k=102.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=100_000.0,
        min_safe_peri_m=45_000.0,
        v_circ_ms=1_389.0,
    ),
    "jupiter_ganymede": PlanetaryBody(
        body_id="jupiter_ganymede",
        g0_ms2=1.428,
        radius_m=2_634_100.0,
        mu_m3_s2=9.887834e12,
        rot_vel_eq_ms=26.8,
        temp0_k=110.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=120_000.0,
        min_safe_peri_m=54_000.0,
        v_circ_ms=1_895.0,
    ),
    "jupiter_callisto": PlanetaryBody(
        body_id="jupiter_callisto",
        g0_ms2=1.235,
        radius_m=2_410_300.0,
        mu_m3_s2=7.179289e12,
        rot_vel_eq_ms=10.5,
        temp0_k=108.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=120_000.0,
        min_safe_peri_m=54_000.0,
        v_circ_ms=1_684.0,
    ),
    "phobos": PlanetaryBody(
        body_id="phobos",
        g0_ms2=0.0057,
        radius_m=11_270.0,
        mu_m3_s2=7.11e5,
        rot_vel_eq_ms=2.5,
        temp0_k=233.0,
        rho0_kg_m3=0.0,
        p0_pa=0.0,
        h_scale_m=0.0,
        atm_top_m=0.0,
        gamma_r=0.0,
        k_sg=0.0,
        parking_alt_m=5_000.0,
        min_safe_peri_m=2_250.0,
        v_circ_ms=6.6,
    ),
}


@dataclass(frozen=True)
class PropellantSpec:
    """Propellant chemistry constants from `/docs/physics` §3."""

    name: str
    base_vac_isp_s: float
    tank_mass_frac: float
    lox_frac: float
    fuel_commodity: str
    vacuum_only: bool


PROPELLANT_SPECS: dict[str, PropellantSpec] = {
    "kerolox": PropellantSpec("kerolox", 342.0, 0.042, 0.720, "rp1", False),
    "methalox": PropellantSpec("methalox", 378.0, 0.048, 0.780, "lch4", False),
    "hydrolox": PropellantSpec("hydrolox", 455.0, 0.075, 0.857, "lh2", False),
    "lh2_ntp": PropellantSpec("lh2_ntp", 880.0, 0.115, 0.000, "lh2", True),
    "xenon_hall": PropellantSpec("xenon_hall", 2900.0, 0.110, 0.000, "xenon", True),
}


@dataclass(frozen=True)
class StageConfig:
    """Parametric rocket stage definition matching `/docs/actions` StageSpec."""

    name: str
    propellant: str
    propellant_mass_t: float
    engine_count: int
    thrust_per_engine_kn: float
    nozzle_expansion_ratio: float
    reusable: bool = False
    dry_mass_t: float = 0.0
    vacuum_built: bool = False

    def effective_dry_mass_t(self) -> float:
        floor = compute_stage_dry_mass_floor(self)
        return max(self.dry_mass_t, floor) if self.dry_mass_t > 0.0 else floor

    @property
    def total_vac_thrust_kn(self) -> float:
        return self.engine_count * self.thrust_per_engine_kn

    @property
    def propellant_spec(self) -> PropellantSpec:
        return PROPELLANT_SPECS[self.propellant]


def compute_stage_dry_mass_floor(stage: StageConfig) -> float:
    """Exact physical stage dry-mass floor from `/docs/physics` §3."""
    spec = PROPELLANT_SPECS[stage.propellant]
    f_total_kn = stage.engine_count * stage.thrust_per_engine_kn
    if stage.propellant == "lh2_ntp":
        m_engines = 3.2 + f_total_kn / 95.0
    elif stage.propellant == "xenon_hall":
        m_engines = 0.8 + 0.45 * f_total_kn
    else:
        m_engines = max(f_total_kn / 1150.0, 0.08 * stage.engine_count)
    m_reusable = min(4.5, 0.6 + 0.012 * stage.propellant_mass_t) if stage.reusable else 0.0
    tank_factor = 0.82 if stage.vacuum_built else 1.0
    return max(
        0.6,
        stage.propellant_mass_t * spec.tank_mass_frac * tank_factor
        + m_engines
        + 0.004 * (stage.nozzle_expansion_ratio - 8.0)
        + m_reusable
        + 0.45,
    )


def stage_vacuum_isp_s(propellant: str, nozzle_eps: float) -> float:
    """Exact nozzle-expansion-adjusted vacuum Isp from `/docs/physics` §4.2."""
    spec = PROPELLANT_SPECS[propellant]
    eps = vm_clamp(nozzle_eps, 8.0, 120.0)
    eps_norm = vm_clamp(math.log(eps / 8.0) / math.log(15.0), 0.0, 1.0)
    return spec.base_vac_isp_s * (0.91 + 0.13 * eps_norm)


def stage_atm_performance(
    stage: StageConfig,
    p_amb_pa: float,
    thrust_disp: float = 1.0,
) -> tuple[float, float, float]:
    """Return ``(max_thrust_kn, single_engine_thrust_kn, isp_eff_s)`` at ambient pressure."""
    eps = vm_clamp(stage.nozzle_expansion_ratio, 8.0, 120.0)
    isp_vac = stage_vacuum_isp_s(stage.propellant, eps)
    loss = vm_clamp((p_amb_pa / P0_EARTH_PA) * (0.045 + 0.0072 * eps), 0.0, 0.72)
    eta_p = max(0.20, 1.0 - loss)
    f_max_kn = stage.engine_count * stage.thrust_per_engine_kn * eta_p * thrust_disp
    f_single_kn = f_max_kn / max(1, stage.engine_count)
    return (f_max_kn, f_single_kn, isp_vac * eta_p)


@dataclass(frozen=True)
class VehicleConfig:
    """Complete multi-stage vehicle definition for local 0.5 s RK4 simulation."""

    name: str
    stages: tuple[StageConfig, ...]
    fairing_diameter_m: float = 4.8
    fairing_length_m: float = 12.5
    fairing_mass_t: float = 1.8
    fairing_max_q_pa: float = 54_000.0
    has_fairing: bool = True
    bus_dry_mass_t: float = 1.2
    heatshield_diameter_m: float = 0.0
    ablator_mass_t: float = 0.0
    lift_to_drag: float = 0.0
    has_chutes: bool = False
    max_rcs_accel_ms2: float = 0.45
    rcs_fuel_t: float = 0.8


STARTER_LIFTER_MK1_CFG: VehicleConfig = VehicleConfig(
    name="bp_starter_lifter_mk1",
    stages=(
        StageConfig(
            name="Booster-S1",
            propellant="methalox",
            propellant_mass_t=410.0,
            engine_count=9,
            thrust_per_engine_kn=890.0,
            nozzle_expansion_ratio=16.0,
            reusable=True,
        ),
        StageConfig(
            name="Upper-S2",
            propellant="hydrolox",
            propellant_mass_t=110.0,
            engine_count=2,
            thrust_per_engine_kn=580.0,
            nozzle_expansion_ratio=78.0,
            reusable=False,
        ),
    ),
    fairing_diameter_m=4.8,
    fairing_length_m=12.5,
    fairing_mass_t=1.8,
    fairing_max_q_pa=54_000.0,
    has_fairing=True,
    bus_dry_mass_t=1.2,
)

LUNAR_LANDER_CFG: VehicleConfig = VehicleConfig(
    name="bp_lunar_lander_mk1",
    stages=(
        StageConfig(
            name="Descent-Ascent-S1",
            propellant="methalox",
            propellant_mass_t=18.0,
            engine_count=2,
            thrust_per_engine_kn=45.0,
            nozzle_expansion_ratio=65.0,
            reusable=True,
            vacuum_built=True,
        ),
    ),
    fairing_diameter_m=3.2,
    fairing_length_m=6.0,
    fairing_mass_t=0.0,
    fairing_max_q_pa=52_000.0,
    has_fairing=False,
    bus_dry_mass_t=1.5,
)

VACUUM_TUG_CFG: VehicleConfig = VehicleConfig(
    name="bp_vacuum_tug_mk1",
    stages=(
        StageConfig(
            name="Transfer-S1",
            propellant="hydrolox",
            propellant_mass_t=45.0,
            engine_count=2,
            thrust_per_engine_kn=220.0,
            nozzle_expansion_ratio=95.0,
            reusable=True,
            vacuum_built=True,
        ),
    ),
    fairing_diameter_m=3.6,
    fairing_length_m=7.5,
    fairing_mass_t=0.0,
    fairing_max_q_pa=52_000.0,
    has_fairing=False,
    bus_dry_mass_t=2.0,
)


def _coerce_vehicle_cfg(cfg: VehicleConfig | dict[str, Any]) -> VehicleConfig:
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
        fairing_max_q_pa=float(fairing.get("max_q_pa", cfg.get("fairing_max_q_pa", 52_000.0))),
        has_fairing=bool(cfg.get("has_fairing", bool(fairing) or True)),
        bus_dry_mass_t=float(cfg.get("bus_dry_mass_t", 1.2)),
        heatshield_diameter_m=float(hs.get("diameter_m", cfg.get("heatshield_diameter_m", 0.0))),
        ablator_mass_t=float(hs.get("ablator_mass_t", cfg.get("ablator_mass_t", 0.0))),
        lift_to_drag=float(hs.get("lift_to_drag", cfg.get("lift_to_drag", 0.0))),
        has_chutes=bool(hs.get("has_chutes", cfg.get("has_chutes", False))),
    )


def compute_vis_viva(
    r_m: float,
    body_radius_m: float,
    body_mu_m3_s2: float,
    v_radial_ms: float,
    v_tangential_ms: float,
) -> tuple[float, float, float, float]:
    """Return ``(apoapsis_m, periapsis_m, eccentricity, specific_energy)``."""
    energy = 0.5 * (v_radial_ms * v_radial_ms + v_tangential_ms * v_tangential_ms) - body_mu_m3_s2 / r_m
    h = r_m * v_tangential_ms
    disc = 1.0 + (2.0 * energy * h * h) / (body_mu_m3_s2 * body_mu_m3_s2)
    ecc = math.sqrt(max(0.0, disc))
    if energy >= -1e-6:
        return (1e12, r_m - body_radius_m, ecc, energy)
    sma = -body_mu_m3_s2 / (2.0 * energy)
    apo_m = sma * (1.0 + ecc) - body_radius_m
    peri_m = sma * (1.0 - ecc) - body_radius_m
    return (apo_m, peri_m, ecc, energy)


def compute_atmosphere(
    body: PlanetaryBody,
    alt_m: float,
    elevation_m: float = 0.0,
    atm_disp: float = 1.0,
) -> tuple[float, float, float]:
    """Return ``(rho_kg_m3, p_amb_pa, a_sound_ms)`` from `/docs/physics` §4.2."""
    if body.atm_top_m <= 0.0 or body.rho0_kg_m3 <= 0.0:
        return (0.0, 0.0, 300.0)
    h_asl = max(0.0, alt_m) + max(0.0, elevation_m)
    if h_asl >= body.atm_top_m:
        return (0.0, 0.0, 300.0)
    h_eff = (1.04 if h_asl < 12_000.0 else 0.90) * body.h_scale_m
    tau = vm_clamp((body.atm_top_m - h_asl) / 6_000.0, 0.0, 1.0)
    decay = math.exp(-h_asl / h_eff) * tau * atm_disp
    rho = body.rho0_kg_m3 * decay
    p_amb = body.p0_pa * decay
    temp_k = max(190.0, body.temp0_k - 0.0055 * min(h_asl, 12_000.0))
    a_sound = max(180.0, math.sqrt(body.gamma_r * temp_k)) if body.gamma_r > 0.0 else 300.0
    return (rho, p_amb, a_sound)


def compute_wind_shear(
    body: PlanetaryBody,
    alt_m: float,
    elevation_m: float = 0.0,
    live_wind_shear_ms: float = 0.0,
    wind_disp: float = 0.0,
) -> float:
    """Exact jet-stream & synoptic wind shear profile from `/docs/physics` §4.2."""
    if body.atm_top_m <= 0.0 or body.wind_width_m <= 0.0:
        return 0.0
    h_asl = max(0.0, alt_m) + max(0.0, elevation_m)
    if h_asl >= body.atm_top_m:
        return 0.0
    z = (h_asl - body.wind_peak_alt_m) / body.wind_width_m
    gauss = math.exp(-0.5 * z * z)
    if live_wind_shear_ms != 0.0:
        sign = -1.0 if wind_disp < -0.15 else 1.0
        upper_fade = vm_clamp((body.atm_top_m - h_asl) / 35_000.0, 0.0, 1.0)
        return (
            sign
            * live_wind_shear_ms
            * (0.32 + 0.68 * gauss)
            * upper_fade
            * (1.0 + 0.10 * wind_disp)
        )
    return wind_disp * body.wind_amp_ms * gauss


def sample_dispersions(seed: int | None) -> tuple[float, float, float]:
    """Sample deterministic ``(atm_disp, thrust_disp, wind_disp)`` per `/docs/physics` §4.2."""
    if seed is None:
        return (1.0, 1.0, 0.0)
    rng = random.Random(seed)
    atm_disp = rng.uniform(0.985, 1.015)
    thrust_disp = rng.uniform(0.990, 1.010)
    wind_disp = rng.uniform(-1.0, 1.0)
    return (atm_disp, thrust_disp, wind_disp)


def compute_ascent_cd_area(
    vehicle: VehicleConfig,
    mach: float,
    fairing_attached: bool,
) -> tuple[float, float]:
    """Return ``(C_d, A_ref_m2)`` for ascent from `/docs/physics` §4.2."""
    if vehicle.has_fairing:
        d = max(1.0, vehicle.fairing_diameter_m)
        a_ref = math.pi * (0.5 * d) ** 2
        fineness = vm_clamp(vehicle.fairing_length_m / d, 1.5, 12.0)
    else:
        a_ref = 16.0
        fineness = 2.8
    cd_base = vm_clamp(0.34 / math.sqrt(fineness), 0.14, 0.34)
    cd_trans = 0.28 * math.exp(-(((mach - 1.05) / 0.32) ** 2))
    cd_sup = 0.13 / math.sqrt(max(0.3, mach * mach - 0.85)) if mach > 1.25 else 0.0
    cd = (cd_base + cd_trans + cd_sup) * (1.0 if fairing_attached else 2.75)
    return (cd, a_ref)


def compute_booster_cd_area(vehicle: VehicleConfig) -> tuple[float, float]:
    """Return ``(C_d=1.15, A_ref_m2)`` for booster recovery from `/docs/physics` §4.2."""
    s1_prop = vehicle.stages[0].propellant_mass_t
    a_ref = vm_clamp(6.5 + 0.045 * s1_prop, 7.0, 28.0)
    return (1.15, a_ref)


def _rk4_polar_step(
    r: float,
    theta: float,
    v_r: float,
    v_t: float,
    m_kg: float,
    f_r_n: float,
    f_t_n: float,
    cd_area: float,
    rho: float,
    v_rot: float,
    v_wind: float,
    r_body: float,
    mu: float,
    lift_r_n: float = 0.0,
    dt: float = RK4_DT_S,
) -> tuple[float, float, float, float]:
    """Single 4th-order Runge-Kutta step in 2D polar coordinates `(r, theta, v_r, v_t)`."""

    def deriv(rr: float, vvr: float, vvt: float) -> tuple[float, float, float, float]:
        v_air_t = vvt - v_rot * (rr / r_body) - v_wind
        v_air = math.hypot(vvr, v_air_t)
        drag = 0.5 * rho * v_air * v_air * cd_area
        if v_air > 1e-6:
            d_r = -drag * (vvr / v_air)
            d_t = -drag * (v_air_t / v_air)
        else:
            d_r = 0.0
            d_t = 0.0
        a_r = (f_r_n + d_r + lift_r_n) / m_kg - mu / (rr * rr) + (vvt * vvt) / rr
        a_t = (f_t_n + d_t) / m_kg - (vvr * vvt) / rr
        d_theta = vvt / rr - v_rot / r_body
        return (vvr, d_theta, a_r, a_t)

    k1 = deriv(r, v_r, v_t)
    k2 = deriv(r + 0.5 * dt * k1[0], v_r + 0.5 * dt * k1[2], v_t + 0.5 * dt * k1[3])
    k3 = deriv(r + 0.5 * dt * k2[0], v_r + 0.5 * dt * k2[2], v_t + 0.5 * dt * k2[3])
    k4 = deriv(r + dt * k3[0], v_r + dt * k3[2], v_t + dt * k3[3])

    r_next = r + (dt / 6.0) * (k1[0] + 2.0 * k2[0] + 2.0 * k3[0] + k4[0])
    th_next = theta + (dt / 6.0) * (k1[1] + 2.0 * k2[1] + 2.0 * k3[1] + k4[1])
    vr_next = v_r + (dt / 6.0) * (k1[2] + 2.0 * k2[2] + 2.0 * k3[2] + k4[2])
    vt_next = v_t + (dt / 6.0) * (k1[3] + 2.0 * k2[3] + 2.0 * k3[3] + k4[3])
    return (r_next, th_next, vr_next, vt_next)


def _check_finite_float(cmd: dict[str, Any], key: str, default: float) -> float:
    raw = cmd.get(key, default)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise VmRuntimeError(f"Command field '{key}' must be numeric, got {type(raw).__name__}")
    val = float(raw)
    if math.isnan(val) or math.isinf(val):
        raise VmRuntimeError(f"Command field '{key}' is NaN/Inf")
    return val


@dataclass
class RK4FlightResult:
    """Outcome and telemetry summary of a local 0.5 s polar 2D RK4 flight run."""

    success: bool
    outcome: str
    phase: str
    body_id: str
    flight_time_s: float
    steps: int
    final_alt_m: float
    final_downrange_m: float
    final_v_radial_ms: float
    final_v_tangential_ms: float
    final_v_surface_ms: float
    apoapsis_m: float
    periapsis_m: float
    eccentricity: float
    max_q_pa: float
    max_g_load: float
    max_heat_flux_wm2: float
    remaining_fuel_t: float
    stage_idx: int
    stage1_sep_fuel_t: float
    max_ops_per_step: int
    total_ops: int
    max_mem_bytes: int
    error: str | None = None
    booster_result: RK4FlightResult | None = None
    trace: list[dict[str, float]] = field(default_factory=list)


def _build_raw_flight_telem(
    *,
    phase: str,
    body: PlanetaryBody,
    t: float,
    alt_m: float,
    r_m: float,
    v_rot: float,
    target_alt_m: float,
    downrange_m: float,
    v_r: float,
    v_t: float,
    v_air: float,
    v_wind: float,
    mach: float,
    dyn_pressure_pa: float,
    max_q_limit_pa: float,
    aoa_deg: float,
    p_amb_pa: float,
    heat_flux_wm2: float,
    conv_heat_wm2: float,
    rad_heat_wm2: float,
    ablator_remaining_t: float,
    g_load: float,
    mass_t: float,
    stage_idx: int,
    stage_fuel_t: float,
    engine_count: int,
    single_engine_thrust_kn: float,
    max_thrust_kn: float,
    isp_eff_s: float,
    nozzle_eps: float,
    fairing_attached: bool,
    max_touchdown_speed_ms: float,
    chutes_deployed: bool,
    terrain_slope_deg: float,
    boulder_hazard: float,
    anchor_required_above_ms: float,
    anchor_grapple_armed: bool,
    rel_x_m: float = 0.0,
    rel_y_m: float = 0.0,
    rel_vx_ms: float = 0.0,
    rel_vy_ms: float = 0.0,
    mean_motion_rad_s: float = 0.0,
    max_rcs_accel_ms2: float = 0.45,
    rcs_fuel_t: float = 0.8,
) -> dict[str, Any]:
    """Construct the EXACT raw ``telem`` dictionary from `/docs/flight-vm` §2.1.

    Intentionally omits pre-solved guidance helpers (`apoapsis_m`, `periapsis_m`,
    `target_orb_vel_ms`, `max_accel_ms2`, `twr_local`, `stopping_dist_m`,
    `mars_retro_required`).
    """
    local_g = body.mu_m3_s2 / (r_m * r_m)
    v_rel_t = v_t - v_rot * (r_m / body.radius_m)
    v_surface = math.hypot(v_r, v_rel_t)
    orbital_speed = math.hypot(v_r, v_t)
    rel_speed = math.hypot(rel_vx_ms, rel_vy_ms)
    if phase == "ascent":
        speed_ms = orbital_speed
    elif phase == "orbital_docking":
        speed_ms = rel_speed
    else:
        speed_ms = v_surface
    escape_vel = math.sqrt(2.0 * body.mu_m3_s2 / r_m)
    range_m = math.hypot(rel_x_m, rel_y_m)
    closing_speed = (
        -(rel_x_m * rel_vx_ms + rel_y_m * rel_vy_ms) / range_m if range_m > 1e-6 else 0.0
    )
    cone_angle = math.degrees(math.atan2(abs(rel_x_m), max(1e-6, -rel_y_m))) if rel_y_m < 0.0 else 180.0

    return {
        # Kinematics & Planetary Constants
        "phase": phase,
        "body_id": body.body_id,
        "t": t,
        "alt_m": alt_m,
        "r_m": r_m,
        "body_radius_m": body.radius_m,
        # Live server telem has NO body_mu_m3_s2 (HITL KeyError); keep the twin faithful.
        "body_g_ms2": body.g0_ms2,
        "gravity_ms2": body.g0_ms2,
        "local_g_ms2": local_g,
        "rot_vel_ms": v_rot,
        "escape_vel_ms": escape_vel,
        "target_alt_m": target_alt_m,
        "downrange_m": downrange_m,
        "pad_error_m": abs(downrange_m),
        "v_radial_ms": v_r,
        "v_tangential_ms": v_t,
        "v_rel_tangential_ms": v_rel_t,
        "v_surface_ms": v_surface,
        "v_air_ms": v_air,
        "wind_shear_ms": v_wind,
        "orbital_speed_ms": orbital_speed,
        "speed_ms": speed_ms,
        # Aerodynamics, Thermal & Propulsion
        "mach": mach,
        "dyn_pressure_pa": dyn_pressure_pa,
        "max_q_limit_pa": max_q_limit_pa,
        "aoa_deg": aoa_deg,
        "atm_pressure_pa": p_amb_pa,
        "heat_flux_wm2": heat_flux_wm2,
        "convective_heat_wm2": conv_heat_wm2,
        "radiative_heat_wm2": rad_heat_wm2,
        "ablator_remaining_t": ablator_remaining_t,
        "g_load": g_load,
        "mass_t": mass_t,
        "stage_idx": stage_idx,
        "stage_fuel_t": stage_fuel_t,
        "engine_count": engine_count,
        "single_engine_thrust_kn": single_engine_thrust_kn,
        "min_throttle": MIN_THROTTLE,
        "max_thrust_kn": max_thrust_kn,
        "isp_eff_s": isp_eff_s,
        "nozzle_eps": nozzle_eps,
        "fairing_attached": fairing_attached,
        # EDL, Terrain & CW Docking
        "max_touchdown_speed_ms": max_touchdown_speed_ms,
        "chutes_deployed": chutes_deployed,
        "chute_max_mass_t": body.chute_max_mass_t,
        "terrain_slope_deg": terrain_slope_deg,
        "boulder_hazard": boulder_hazard,
        "anchor_required_above_ms": anchor_required_above_ms,
        "anchor_grapple_armed": anchor_grapple_armed,
        "rel_x_m": rel_x_m,
        "rel_y_m": rel_y_m,
        "rel_vx_ms": rel_vx_ms,
        "rel_vy_ms": rel_vy_ms,
        "range_m": range_m,
        "closing_speed_ms": closing_speed,
        "cone_angle_deg": cone_angle,
        "mean_motion_rad_s": mean_motion_rad_s,
        "max_rcs_accel_ms2": max_rcs_accel_ms2,
        "rcs_fuel_t": rcs_fuel_t,
    }


def _simulate_orbital_docking(
    prog: Any,
    body: PlanetaryBody,
    vehicle: VehicleConfig,
    init_state: dict[str, float] | None,
    max_time_s: float,
    record_trace: bool,
    trace_stride: int,
    target_alt_m: float | None = None,
) -> RK4FlightResult:
    """Clohessy-Wiltshire Hill-frame 0.5 s RK4 docking simulation (`/docs/physics` §4.3)."""
    st = init_state or {}
    default_alt = float(target_alt_m) if target_alt_m is not None else body.parking_alt_m
    orbit_alt = float(st.get("alt_m", default_alt))
    r_orb = body.radius_m + orbit_alt
    n = math.sqrt(body.mu_m3_s2 / (r_orb**3))
    x = float(st.get("rel_x_m", 15.0))
    y = float(st.get("rel_y_m", -180.0))
    vx = float(st.get("rel_vx_ms", 0.0))
    vy = float(st.get("rel_vy_ms", 0.4))
    rcs_fuel_t = float(st.get("rcs_fuel_t", vehicle.rcs_fuel_t))
    dry_mass_t = vehicle.bus_dry_mass_t + vehicle.stages[-1].effective_dry_mass_t()
    max_a = min(0.45, vehicle.max_rcs_accel_ms2)
    isp_rcs = 290.0

    mem: dict[str, Any] = {}
    trace: list[dict[str, float]] = []
    t = 0.0
    steps = 0
    limit_t = min(max_time_s, 900.0)
    outcome = "timeout"
    success = False
    error: str | None = None

    while t <= limit_t + 1e-9:
        mass_t = dry_mass_t + rcs_fuel_t
        telem = _build_raw_flight_telem(
            phase="orbital_docking",
            body=body,
            t=t,
            alt_m=orbit_alt,
            r_m=r_orb,
            v_rot=0.0,
            target_alt_m=orbit_alt,
            downrange_m=0.0,
            v_r=0.0,
            v_t=math.sqrt(body.mu_m3_s2 / r_orb),
            v_air=0.0,
            v_wind=0.0,
            mach=0.0,
            dyn_pressure_pa=0.0,
            max_q_limit_pa=vehicle.fairing_max_q_pa,
            aoa_deg=0.0,
            p_amb_pa=0.0,
            heat_flux_wm2=0.0,
            conv_heat_wm2=0.0,
            rad_heat_wm2=0.0,
            ablator_remaining_t=0.0,
            g_load=0.0,
            mass_t=mass_t,
            stage_idx=len(vehicle.stages) - 1,
            stage_fuel_t=rcs_fuel_t,
            engine_count=1,
            single_engine_thrust_kn=max_a * mass_t,
            max_thrust_kn=max_a * mass_t,
            isp_eff_s=isp_rcs,
            nozzle_eps=20.0,
            fairing_attached=False,
            max_touchdown_speed_ms=0.45,
            chutes_deployed=False,
            terrain_slope_deg=0.0,
            boulder_hazard=0.0,
            anchor_required_above_ms=0.0,
            anchor_grapple_armed=False,
            rel_x_m=x,
            rel_y_m=y,
            rel_vx_ms=vx,
            rel_vy_ms=vy,
            mean_motion_rad_s=n,
            max_rcs_accel_ms2=max_a,
            rcs_fuel_t=rcs_fuel_t,
        )
        rng_m = telem["range_m"]
        spd = telem["speed_ms"]
        cone = telem["cone_angle_deg"]
        if record_trace and steps % max(1, trace_stride) == 0:
            trace.append({"t": t, "rel_x_m": x, "rel_y_m": y, "range_m": rng_m, "speed_ms": spd})
        if rng_m <= 2.2 and spd <= 0.45 and cone <= 18.0:
            success = True
            outcome = "docked"
            break

        try:
            cmd = prog.run_step(telem, mem)
            tx = vm_clamp(_check_finite_float(cmd, "thrust_x", 0.0), -1.0, 1.0)
            ty = vm_clamp(_check_finite_float(cmd, "thrust_y", 0.0), -1.0, 1.0)
        except VmRuntimeError as exc:
            outcome = "script_error"
            error = str(exc)
            break

        if rcs_fuel_t <= 0.0:
            tx = 0.0
            ty = 0.0
        ax = tx * max_a
        ay = ty * max_a

        def cw_deriv(xx: float, yy: float, vvx: float, vvy: float) -> tuple[float, float, float, float]:
            return (vvx, vvy, 3.0 * n * n * xx + 2.0 * n * vvy + ax, -2.0 * n * vvx + ay)

        dt = RK4_DT_S
        k1 = cw_deriv(x, y, vx, vy)
        k2 = cw_deriv(x + 0.5 * dt * k1[0], y + 0.5 * dt * k1[1], vx + 0.5 * dt * k1[2], vy + 0.5 * dt * k1[3])
        k3 = cw_deriv(x + 0.5 * dt * k2[0], y + 0.5 * dt * k2[1], vx + 0.5 * dt * k2[2], vy + 0.5 * dt * k2[3])
        k4 = cw_deriv(x + dt * k3[0], y + dt * k3[1], vx + dt * k3[2], vy + dt * k3[3])
        x += (dt / 6.0) * (k1[0] + 2.0 * k2[0] + 2.0 * k3[0] + k4[0])
        y += (dt / 6.0) * (k1[1] + 2.0 * k2[1] + 2.0 * k3[1] + k4[1])
        vx += (dt / 6.0) * (k1[2] + 2.0 * k2[2] + 2.0 * k3[2] + k4[2])
        vy += (dt / 6.0) * (k1[3] + 2.0 * k2[3] + 2.0 * k3[3] + k4[3])

        a_mag = math.hypot(ax, ay)
        dm_t = (a_mag * mass_t / (isp_rcs * G0_MS2)) * dt
        rcs_fuel_t = max(0.0, rcs_fuel_t - dm_t)
        t += dt
        steps += 1

    return RK4FlightResult(
        success=success,
        outcome=outcome,
        phase="orbital_docking",
        body_id=body.body_id,
        flight_time_s=t,
        steps=steps,
        final_alt_m=orbit_alt,
        final_downrange_m=math.hypot(x, y),
        final_v_radial_ms=vx,
        final_v_tangential_ms=vy,
        final_v_surface_ms=math.hypot(vx, vy),
        apoapsis_m=orbit_alt,
        periapsis_m=orbit_alt,
        eccentricity=0.0,
        max_q_pa=0.0,
        max_g_load=max_a / G0_MS2,
        max_heat_flux_wm2=0.0,
        remaining_fuel_t=rcs_fuel_t,
        stage_idx=len(vehicle.stages) - 1,
        stage1_sep_fuel_t=0.0,
        max_ops_per_step=prog.max_step_ops_seen,
        total_ops=prog.total_ops,
        max_mem_bytes=prog.max_mem_bytes_seen,
        error=error,
        trace=trace,
    )


def simulate_flight_rk4(
    source: str,
    vehicle_cfg: VehicleConfig | dict[str, Any] = STARTER_LIFTER_MK1_CFG,
    *,
    phase: FlightPhase = "ascent",
    body_id: str = "earth",
    lat_deg: float = 28.57,
    elevation_m: float = 3.0,
    launch_azimuth_deg: float = 90.0,
    target_alt_m: float | None = None,
    payload_mass_t: float = 0.0,
    wind_shear_ms: float = 0.0,
    weather_override: bool = False,
    dispersion_seed: int | None = None,
    fuel_fraction: float = 1.0,
    booster_source: str | None = None,
    init_state: dict[str, float] | None = None,
    terrain_slope_deg: float = 5.0,
    boulder_hazard: float = 0.0,
    entry_speed_ms: float | None = None,
    entry_fpa_deg: float = -3.5,
    origin_node: str | None = None,
    target_body: str | None = None,
    target_lat_deg: float | None = None,
    target_lon_deg: float | None = None,
    transfer_mode: str | None = None,
    max_time_s: float = 1200.0,
    record_trace: bool = False,
    trace_stride: int = 4,
) -> RK4FlightResult:
    """Simulate onboard ``def step(telem, mem)`` on the exact 0.5 s polar 2D RK4 engine."""
    _ = (origin_node, target_lon_deg, transfer_mode)
    vehicle = _coerce_vehicle_cfg(vehicle_cfg)
    raw_body = target_body if (target_body is not None and (body_id == "earth" or phase in ("powered_descent", "atmospheric_reentry"))) else body_id
    body_aliases = {
        "ceres": "belt_ceres",
        "psyche": "belt_psyche",
        "luna": "moon",
        "io": "jupiter_io",
        "europa": "jupiter_europa",
        "ganymede": "jupiter_ganymede",
        "callisto": "jupiter_callisto",
    }
    eff_body_id = body_aliases.get(str(raw_body).lower(), str(raw_body).lower())
    if eff_body_id not in PLANETARY_BODIES:
        raise ValueError(f"Unknown body_id: {raw_body!r}")
    body = PLANETARY_BODIES[eff_body_id]
    eff_lat_deg = float(target_lat_deg) if (target_lat_deg is not None and phase in ("powered_descent", "atmospheric_reentry")) else float(lat_deg)

    try:
        prog = compile_vm_program(source, mode="flight")
    except VmCompileError as exc:
        return RK4FlightResult(
            success=False,
            outcome="compile_error",
            phase=phase,
            body_id=eff_body_id,
            flight_time_s=0.0,
            steps=0,
            final_alt_m=0.0,
            final_downrange_m=0.0,
            final_v_radial_ms=0.0,
            final_v_tangential_ms=0.0,
            final_v_surface_ms=0.0,
            apoapsis_m=0.0,
            periapsis_m=0.0,
            eccentricity=0.0,
            max_q_pa=0.0,
            max_g_load=0.0,
            max_heat_flux_wm2=0.0,
            remaining_fuel_t=0.0,
            stage_idx=0,
            stage1_sep_fuel_t=0.0,
            max_ops_per_step=0,
            total_ops=0,
            max_mem_bytes=0,
            error=str(exc),
        )

    if phase == "orbital_docking":
        return _simulate_orbital_docking(
            prog,
            body,
            vehicle,
            init_state,
            max_time_s,
            record_trace,
            trace_stride,
            target_alt_m=target_alt_m,
        )

    atm_disp, thrust_disp, wind_disp = sample_dispersions(dispersion_seed)
    eff_wind_shear = float(wind_shear_ms)
    if weather_override:
        eff_wind_shear = max(52.0, eff_wind_shear * 1.65)

    # Surface tangential rotational velocity
    if body.body_id == "earth":
        v_rot = (
            465.1
            * math.cos(math.radians(eff_lat_deg))
            * math.sin(math.radians(launch_azimuth_deg))
        )
    else:
        v_rot = body.rot_vel_eq_ms * math.cos(math.radians(eff_lat_deg)) * math.sin(
            math.radians(launch_azimuth_deg)
        )

    # Target altitude & minimum safe periapsis per `/docs/physics` §4.3
    min_safe_peri = (
        body.atm_top_m + 35_000.0
        if body.atm_top_m > 0.0
        else max(5_000.0, 0.45 * body.parking_alt_m)
    )
    default_target_alt = body.parking_alt_m
    eff_target_alt = max(
        target_alt_m if target_alt_m is not None else default_target_alt,
        body.atm_top_m + (35_000.0 if body.atm_top_m > 0.0 else 15_000.0),
    )

    payload_clamped = vm_clamp(float(payload_mass_t), 0.0, 5_000.0)
    f_frac = vm_clamp(float(fuel_fraction), 0.01, 1.0)
    st = init_state or {}

    # Stage fuel array & initial kinematic state by phase
    stage_fuels = [s.propellant_mass_t * f_frac for s in vehicle.stages]
    stage_idx = 0
    fairing_attached = vehicle.has_fairing if phase == "ascent" else False
    ablator_remaining_t = vehicle.ablator_mass_t if phase == "atmospheric_reentry" else 0.0
    chutes_deployed = False
    anchor_grapple_armed = False
    eff_slope_deg = float(terrain_slope_deg)
    anchor_req_ms = (
        vm_clamp(0.45 * math.sqrt(2.0 * body.mu_m3_s2 / body.radius_m), 1.2, 4.5)
        if body.g0_ms2 < 0.05
        else 0.0
    )

    if phase == "ascent":
        r = body.radius_m + float(st.get("alt_m", 0.0))
        theta = float(st.get("downrange_m", 0.0)) / body.radius_m
        v_r = float(st.get("v_radial_ms", 0.0))
        v_t = float(st.get("v_tangential_ms", v_rot))
        max_td_speed = 0.0
        if "stage_idx" in st:
            stage_idx = int(st["stage_idx"])
        if "fairing_attached" in st:
            fairing_attached = bool(st["fairing_attached"])
    elif phase == "booster_landing":
        # Standalone booster_landing start from `/docs/flight-vm` §4.1:
        # 62 km alt, 95 km downrange, v_r = +380 m/s, v_t = v_rot + 1550 m/s
        r = body.radius_m + float(st.get("alt_m", 62_000.0))
        theta = float(st.get("downrange_m", 95_000.0)) / body.radius_m
        v_r = float(st.get("v_radial_ms", 380.0))
        v_t = float(st.get("v_tangential_ms", v_rot + 1_550.0))
        stage_idx = 0
        s1_default_fuel = (
            float(st["stage_fuel_t"])
            if "stage_fuel_t" in st
            else (
                vehicle.stages[0].propellant_mass_t * f_frac
                if f_frac < 0.999
                else min(36.0, 0.10 * vehicle.stages[0].propellant_mass_t)
            )
        )
        stage_fuels = [max(0.0, s1_default_fuel)]
        max_td_speed = 3.5
    elif phase == "powered_descent":
        start_alt = float(
            st.get(
                "alt_m",
                min(25_000.0, 0.30 * body.parking_alt_m) if body.g0_ms2 >= 0.05 else 1_200.0,
            )
        )
        r = body.radius_m + start_alt
        theta = float(st.get("downrange_m", 0.0)) / body.radius_m
        default_vt = v_rot + (
            0.35 * math.sqrt(body.mu_m3_s2 / r) if body.g0_ms2 >= 0.05 else 3.5
        )
        v_r = float(st.get("v_radial_ms", -15.0 if body.g0_ms2 >= 0.05 else -1.0))
        v_t = float(st.get("v_tangential_ms", default_vt))
        stage_idx = int(st.get("stage_idx", len(vehicle.stages) - 1))
        max_td_speed = (
            7.5
            if body.g0_ms2 >= 0.05
            else vm_clamp(0.45 * math.sqrt(2.0 * body.mu_m3_s2 / body.radius_m), 1.2, 4.5)
        )
    else:  # atmospheric_reentry
        entry_alt = float(st.get("alt_m", max(body.atm_top_m - 2_000.0, 80_000.0)))
        r = body.radius_m + entry_alt
        theta = float(st.get("downrange_m", 0.0)) / body.radius_m
        v_entry = (
            float(entry_speed_ms)
            if entry_speed_ms is not None
            else 1.03 * body.v_circ_ms
        )
        fpa_rad = math.radians(vm_clamp(entry_fpa_deg, -89.0, -0.1))
        v_r = float(st.get("v_radial_ms", v_entry * math.sin(fpa_rad)))
        v_t = float(st.get("v_tangential_ms", v_entry * math.cos(fpa_rad)))
        stage_idx = int(st.get("stage_idx", len(vehicle.stages) - 1))
        max_td_speed = 8.0

    def compute_mass_t(cur_stage_idx: int, cur_fairing: bool, cur_ablator: float) -> float:
        if phase == "booster_landing":
            return vehicle.stages[0].effective_dry_mass_t() + stage_fuels[0]
        total = vehicle.bus_dry_mass_t + payload_clamped + cur_ablator
        if cur_fairing:
            total += vehicle.fairing_mass_t
        for i in range(cur_stage_idx, len(vehicle.stages)):
            total += vehicle.stages[i].effective_dry_mass_t() + stage_fuels[i]
        return total

    mem: dict[str, Any] = {}
    trace: list[dict[str, float]] = []
    t = 0.0
    steps = 0
    max_q_seen = 0.0
    max_g_seen = 0.0
    max_heat_seen = 0.0
    last_g_load = 0.0
    last_aoa_deg = 0.0
    last_heat_flux = 0.0
    last_conv_heat = 0.0
    last_rad_heat = 0.0
    stage1_sep_state: dict[str, float] | None = None
    stage1_sep_fuel_t = 0.0

    outcome = "timeout"
    success = False
    error: str | None = None
    lifted_off = (r - body.radius_m) > 5.0

    while t <= max_time_s + 1e-9:
        alt_m = r - body.radius_m
        downrange_m = theta * body.radius_m
        mass_t = compute_mass_t(stage_idx, fairing_attached, ablator_remaining_t)
        mass_kg = mass_t * 1_000.0
        cur_stage = vehicle.stages[stage_idx]

        rho, p_amb, a_sound = compute_atmosphere(body, alt_m, elevation_m, atm_disp)
        v_wind = (
            0.0
            if phase == "booster_landing"
            else compute_wind_shear(body, alt_m, elevation_m, eff_wind_shear, wind_disp)
        )
        v_air_t = v_t - v_rot * (r / body.radius_m) - v_wind
        v_air = math.hypot(v_r, v_air_t)
        mach = v_air / a_sound if a_sound > 0.0 else 0.0
        dyn_q = 0.5 * rho * v_air * v_air
        if dyn_q > max_q_seen:
            max_q_seen = dyn_q

        if phase == "ascent":
            eff_max_q = vehicle.fairing_max_q_pa if fairing_attached else 14_000.0
        elif phase == "booster_landing":
            eff_max_q = 72_000.0
        else:
            eff_max_q = vehicle.fairing_max_q_pa

        f_max_kn, f_single_kn, isp_eff_s = stage_atm_performance(
            cur_stage, p_amb, thrust_disp=thrust_disp
        )

        telem = _build_raw_flight_telem(
            phase=phase,
            body=body,
            t=t,
            alt_m=alt_m,
            r_m=r,
            v_rot=v_rot,
            target_alt_m=eff_target_alt,
            downrange_m=downrange_m,
            v_r=v_r,
            v_t=v_t,
            v_air=v_air,
            v_wind=v_wind,
            mach=mach,
            dyn_pressure_pa=dyn_q,
            max_q_limit_pa=eff_max_q,
            aoa_deg=last_aoa_deg,
            p_amb_pa=p_amb,
            heat_flux_wm2=last_heat_flux,
            conv_heat_wm2=last_conv_heat,
            rad_heat_wm2=last_rad_heat,
            ablator_remaining_t=ablator_remaining_t,
            g_load=last_g_load,
            mass_t=mass_t,
            stage_idx=stage_idx,
            stage_fuel_t=stage_fuels[stage_idx],
            engine_count=cur_stage.engine_count,
            single_engine_thrust_kn=f_single_kn,
            max_thrust_kn=f_max_kn,
            isp_eff_s=isp_eff_s,
            nozzle_eps=cur_stage.nozzle_expansion_ratio,
            fairing_attached=fairing_attached,
            max_touchdown_speed_ms=max_td_speed,
            chutes_deployed=chutes_deployed,
            terrain_slope_deg=eff_slope_deg,
            boulder_hazard=boulder_hazard,
            anchor_required_above_ms=anchor_req_ms,
            anchor_grapple_armed=anchor_grapple_armed,
        )

        if record_trace and steps % max(1, trace_stride) == 0:
            apo_t, peri_t, ecc_t, _ = compute_vis_viva(
                r, body.radius_m, body.mu_m3_s2, v_r, v_t
            )
            trace.append(
                {
                    "t": t,
                    "alt_m": alt_m,
                    "downrange_m": downrange_m,
                    "v_r": v_r,
                    "v_t": v_t,
                    "v_surface_ms": telem["v_surface_ms"],
                    "dyn_q_pa": dyn_q,
                    "g_load": last_g_load,
                    "mass_t": mass_t,
                    "stage_idx": float(stage_idx),
                    "apoapsis_m": apo_t,
                    "periapsis_m": peri_t,
                    "ecc": ecc_t,
                }
            )

        # Invoke deterministic Python-subset flight computer
        try:
            cmd = prog.run_step(telem, mem)
            raw_throttle = _check_finite_float(cmd, "throttle", 0.0)
            active_engines_raw = cmd.get("active_engines", cur_stage.engine_count)
            if isinstance(active_engines_raw, bool) or not isinstance(active_engines_raw, (int, float)):
                raise VmRuntimeError("Command field 'active_engines' must be an integer")
            active_engines = int(vm_clamp(int(active_engines_raw), 1, cur_stage.engine_count))

            if phase == "ascent":
                pitch_deg = vm_clamp(_check_finite_float(cmd, "pitch_deg", 90.0), -90.0, 90.0)
                want_stage_sep = bool(cmd.get("stage_sep", False))
                want_fairing_jet = bool(cmd.get("fairing_jettison", False))
                aoa_cmd_deg = 0.0
                bank_deg = 0.0
                divert_cmd_ms = 0.0
            elif phase == "booster_landing":
                # Omitted pitch_deg holds neutral +90 deg radial attitude (NOT retrograde!)
                pitch_deg = vm_clamp(_check_finite_float(cmd, "pitch_deg", 90.0), -180.0, 180.0)
                want_stage_sep = False
                want_fairing_jet = False
                aoa_cmd_deg = 0.0
                bank_deg = 0.0
                divert_cmd_ms = 0.0
            elif phase == "powered_descent":
                pitch_deg = vm_clamp(_check_finite_float(cmd, "pitch_deg", 90.0), -180.0, 180.0)
                divert_cmd_ms = vm_clamp(_check_finite_float(cmd, "divert_cmd_ms", 0.0), 0.0, 12.0)
                if bool(cmd.get("anchor_grapple", False)) and alt_m <= 40.0:
                    anchor_grapple_armed = True
                want_stage_sep = False
                want_fairing_jet = False
                aoa_cmd_deg = 0.0
                bank_deg = 0.0
            else:  # atmospheric_reentry
                aoa_cmd_deg = vm_clamp(_check_finite_float(cmd, "aoa_cmd_deg", 0.0), -30.0, 30.0)
                bank_deg = vm_clamp(_check_finite_float(cmd, "bank_deg", 0.0), -180.0, 180.0)
                # Retrograde thrust during atmospheric reentry retro-propulsion
                pitch_deg = math.degrees(math.atan2(-v_r, -(v_t - v_rot * (r / body.radius_m))))
                want_stage_sep = False
                want_fairing_jet = False
                divert_cmd_ms = 0.0
        except VmRuntimeError as exc:
            outcome = "script_error"
            error = str(exc)
            break

        # Handle fairing jettison & staging (ascent only)
        if phase == "ascent":
            if want_fairing_jet and fairing_attached:
                fairing_attached = False
                eff_max_q = 14_000.0
                mass_t = compute_mass_t(stage_idx, fairing_attached, ablator_remaining_t)
                mass_kg = mass_t * 1_000.0

            if want_stage_sep and stage_idx < len(vehicle.stages) - 1:
                if stage_idx == 0 and vehicle.stages[0].reusable:
                    stage1_sep_fuel_t = stage_fuels[0]
                    stage1_sep_state = {
                        "alt_m": alt_m,
                        "downrange_m": downrange_m,
                        "v_radial_ms": v_r,
                        "v_tangential_ms": v_t,
                        "stage_fuel_t": stage_fuels[0],
                    }
                stage_idx += 1
                cur_stage = vehicle.stages[stage_idx]
                active_engines = int(vm_clamp(active_engines, 1, cur_stage.engine_count))
                mass_t = compute_mass_t(stage_idx, fairing_attached, ablator_remaining_t)
                mass_kg = mass_t * 1_000.0
                f_max_kn, f_single_kn, isp_eff_s = stage_atm_performance(
                    cur_stage, p_amb, thrust_disp=thrust_disp
                )

        # Effective throttle & deep-throttle floor 0.32
        if raw_throttle > 1e-6 and stage_fuels[stage_idx] > 1e-9:
            active_throttle = vm_clamp(raw_throttle, MIN_THROTTLE, 1.0)
        else:
            active_throttle = 0.0

        # Check vacuum_only ignition in atmosphere (> 1,000 Pa)
        if active_throttle > 0.0 and cur_stage.propellant_spec.vacuum_only and p_amb > 1_000.0:
            outcome = "rud_engine_atmospheric_block"
            error = f"Ignited vacuum_only stage ({cur_stage.propellant}) at p_amb={p_amb:.1f} Pa > 1000 Pa"
            break

        # Check explicit SECO orbit insertion on ascent BEFORE advancing
        if phase == "ascent" and active_throttle < 0.01 and alt_m > 1_000.0:
            apo_m, peri_m, ecc, _ = compute_vis_viva(
                r, body.radius_m, body.mu_m3_s2, v_r, v_t
            )
            if (
                peri_m >= min_safe_peri
                and ecc < 0.22
                and apo_m < 4.0 * eff_target_alt
            ):
                success = True
                outcome = "orbit_inserted"
                break

        # Thrust vector (N)
        eng_frac = active_engines / max(1, cur_stage.engine_count)
        thrust_n = (f_max_kn * 1_000.0) * active_throttle * eng_frac
        pitch_rad = math.radians(pitch_deg)
        f_r_n = thrust_n * math.sin(pitch_rad)
        f_t_n = thrust_n * math.cos(pitch_rad)

        # Aerodynamic AoA, drag, lift, and heating
        fpa_rad = math.atan2(v_r, v_air_t) if v_air > 15.0 else (0.5 * math.pi)
        aoa_rad = min(math.pi, abs(pitch_rad - fpa_rad)) if v_air > 40.0 else 0.0
        last_aoa_deg = math.degrees(aoa_rad)

        lift_r_n = 0.0
        conv_heat = 0.0
        rad_heat = 0.0

        if phase == "ascent":
            cd, a_ref = compute_ascent_cd_area(vehicle, mach, fairing_attached)
            cd_area = cd * a_ref
            if not fairing_attached and rho > 0.0 and body.k_sg > 0.0:
                conv_heat = body.k_sg * math.sqrt(rho / 1.5) * (v_air**3)
        elif phase == "booster_landing":
            cd, a_ref = compute_booster_cd_area(vehicle)
            cd_area = cd * a_ref
            if rho > 0.0 and body.k_sg > 0.0:
                conv_heat = body.k_sg * math.sqrt(rho / 2.0) * (v_air**3)
        elif phase == "atmospheric_reentry":
            d_shield = max(1.0, vehicle.heatshield_diameter_m or vehicle.fairing_diameter_m)
            r_n = max(0.5, 0.45 * d_shield)
            a_s = math.pi * (0.5 * d_shield) ** 2
            cd_belly = 1.35 + 0.95 * (abs(aoa_cmd_deg) / 30.0)
            if (
                vehicle.has_chutes
                and alt_m < 10_000.0
                and mach < 1.8
                and mass_t <= body.chute_max_mass_t
            ):
                chutes_deployed = True
            cd_area = cd_belly * a_s + (120.0 if chutes_deployed else 0.0)
            drag_now = 0.5 * rho * v_air * v_air * cd_area
            lift_r_n = (
                drag_now
                * vehicle.lift_to_drag
                * (aoa_cmd_deg / 30.0)
                * math.cos(math.radians(bank_deg))
            )
            if rho > 0.0 and body.k_sg > 0.0:
                conv_heat = body.k_sg * math.sqrt(rho / r_n) * (v_air**3)
                if v_air > 9_500.0:
                    rad_heat = (
                        1.6e4
                        * ((rho / 0.002) ** 1.2)
                        * (((v_air - 8_500.0) / 1_800.0) ** 5)
                        * min(4.0, r_n)
                    )
                q_tot = conv_heat + rad_heat
                if q_tot > 140_000.0:
                    dm_abl_kg = ((q_tot - 140_000.0) * a_s / 1.8e7) * RK4_DT_S
                    ablator_remaining_t = max(0.0, ablator_remaining_t - dm_abl_kg / 1_000.0)
                if ablator_remaining_t <= 0.0 and q_tot > 220_000.0:
                    last_conv_heat = conv_heat
                    last_rad_heat = rad_heat
                    last_heat_flux = q_tot
                    max_heat_seen = max(max_heat_seen, q_tot)
                    outcome = "rud_heatshield_burnthrough"
                    error = f"Heatshield burn-through at q_dot={q_tot:.0f} W/m^2"
                    break
        else:  # powered_descent
            if rho > 0.0:
                d_ref = max(1.0, vehicle.heatshield_diameter_m or vehicle.fairing_diameter_m)
                a_ref = math.pi * (0.5 * d_ref) ** 2
                cd_area = 1.25 * a_ref
                if body.k_sg > 0.0:
                    conv_heat = body.k_sg * math.sqrt(rho / 1.5) * (v_air**3)
            else:
                cd_area = 0.0
            if alt_m < 800.0 and divert_cmd_ms > 0.0:
                eff_slope_deg = max(2.0, eff_slope_deg - 0.15 * divert_cmd_ms * RK4_DT_S)

        last_conv_heat = conv_heat
        last_rad_heat = rad_heat
        last_heat_flux = conv_heat + rad_heat
        if last_heat_flux > max_heat_seen:
            max_heat_seen = last_heat_flux

        drag_n = 0.5 * rho * v_air * v_air * cd_area
        non_grav_n = math.hypot(
            f_r_n - (drag_n * (v_r / v_air) if v_air > 1e-6 else 0.0) + lift_r_n,
            f_t_n - (drag_n * (v_air_t / v_air) if v_air > 1e-6 else 0.0),
        )
        last_g_load = non_grav_n / (mass_kg * G0_MS2)
        if last_g_load > max_g_seen:
            max_g_seen = last_g_load

        # Check structural / thermal / aerodynamic RUD envelopes (`/docs/physics` §4.3)
        if phase == "ascent":
            if dyn_q > eff_max_q:
                outcome = "rud_max_q"
                error = f"Q={dyn_q:.1f} Pa exceeded max_q_limit={eff_max_q:.1f} Pa"
                break
            if dyn_q > 5_000.0 and dyn_q * math.sin(aoa_rad) > 0.30 * eff_max_q:
                outcome = "rud_aero_load"
                error = f"Q*sin(aoa)={dyn_q * math.sin(aoa_rad):.1f} Pa exceeded 0.30*max_q"
                break
            if not fairing_attached and last_heat_flux > 280_000.0:
                outcome = "rud_aero_heating"
                error = f"Unfaired heating {last_heat_flux:.0f} W/m^2 > 280,000 W/m^2"
                break
            if last_g_load > 13.0:
                outcome = "rud_g_load"
                error = f"Axial load {last_g_load:.2f} g > 13.0 g"
                break
        elif phase == "booster_landing":
            if dyn_q > 72_000.0:
                outcome = "rud_max_q"
                error = f"Booster Q={dyn_q:.1f} Pa > 72,000 Pa"
                break
            if last_g_load > 14.5:
                outcome = "rud_g_load"
                error = f"Booster g_load={last_g_load:.2f} g > 14.5 g"
                break
        elif phase == "atmospheric_reentry":
            if last_g_load > 14.5:
                outcome = "rud_g_load"
                error = f"Reentry g_load={last_g_load:.2f} g > 14.5 g"
                break

        # Propellant depletion over dt = 0.5 s
        if thrust_n > 0.0 and isp_eff_s > 0.0:
            dm_kg = (thrust_n / (isp_eff_s * G0_MS2)) * RK4_DT_S
            dm_t = min(stage_fuels[stage_idx], dm_kg / 1_000.0)
            burn_frac = dm_t / max(1e-12, dm_kg / 1_000.0)
        else:
            dm_t = 0.0
            burn_frac = 1.0

        m_mid_kg = max(100.0, mass_kg - 0.5 * dm_t * 1_000.0)
        r_prev, th_prev, vr_prev, vt_prev = r, theta, v_r, v_t
        r_next, th_next, vr_next, vt_next = _rk4_polar_step(
            r,
            theta,
            v_r,
            v_t,
            m_mid_kg,
            f_r_n * burn_frac,
            f_t_n * burn_frac,
            cd_area,
            rho,
            v_rot,
            v_wind,
            body.radius_m,
            body.mu_m3_s2,
            lift_r_n=lift_r_n,
            dt=RK4_DT_S,
        )
        stage_fuels[stage_idx] = max(0.0, stage_fuels[stage_idx] - dm_t)

        # Pad hold vs liftoff vs surface touchdown
        alt_prev = r_prev - body.radius_m
        alt_next = r_next - body.radius_m
        if alt_next > 5.0:
            lifted_off = True

        if phase == "ascent":
            if not lifted_off and alt_next <= 0.0:
                r = body.radius_m
                theta = 0.0
                v_r = max(0.0, vr_next)
                v_t = v_rot
                if t >= 20.0:
                    outcome = "pad_stuck"
                    error = "Vehicle failed to lift off within 20 s"
                    break
            elif alt_next <= 0.0:
                r = body.radius_m
                theta = th_next
                v_r = vr_next
                v_t = vt_next
                outcome = "rud_impact"
                error = f"Ascent vehicle impacted surface at t={t + RK4_DT_S:.1f} s"
                break
            else:
                r, theta, v_r, v_t = r_next, th_next, vr_next, vt_next
        else:
            # Landing / descent / reentry touchdown check with linear sub-step interpolation
            if alt_next <= 0.0:
                if alt_prev > 0.0:
                    alpha = alt_prev / max(1e-9, alt_prev - alt_next)
                    theta = th_prev + alpha * (th_next - th_prev)
                    v_r = vr_prev + alpha * (vr_next - vr_prev)
                    v_t = vt_prev + alpha * (vt_next - vt_prev)
                    t += alpha * RK4_DT_S
                else:
                    theta, v_r, v_t = th_next, vr_next, vt_next
                    t += RK4_DT_S
                r = body.radius_m
                td_downrange = theta * body.radius_m
                td_v_rel_t = v_t - v_rot
                td_v_surf = math.hypot(v_r, td_v_rel_t)

                if phase == "booster_landing":
                    in_rtls = abs(td_downrange) <= 1_500.0
                    in_asds = 20_000.0 <= td_downrange <= 680_000.0
                    if td_v_surf > 3.5:
                        outcome = "rud_touchdown_speed"
                        error = f"Booster touchdown speed {td_v_surf:.2f} m/s > 3.5 m/s"
                    elif not (in_rtls or in_asds):
                        outcome = "rud_out_of_zone"
                        error = f"Booster downrange {td_downrange:.0f} m outside RTLS/ASDS zone"
                    else:
                        success = True
                        outcome = "booster_landed"
                elif phase == "powered_descent":
                    if td_v_surf > max_td_speed:
                        outcome = "rud_touchdown_speed"
                        error = f"Touchdown speed {td_v_surf:.2f} m/s > {max_td_speed:.2f} m/s"
                    elif eff_slope_deg > 28.0:
                        outcome = "rud_terrain_slope"
                        error = f"Terrain slope {eff_slope_deg:.1f} deg > 28.0 deg"
                    elif body.g0_ms2 < 0.05 and not anchor_grapple_armed:
                        outcome = "rud_anchor_missing"
                        error = "Microgravity touchdown without anchor_grapple armed below 40 m"
                    else:
                        success = True
                        outcome = "landed"
                else:  # atmospheric_reentry
                    if td_v_surf > 8.0:
                        outcome = "rud_touchdown_speed"
                        error = f"Reentry touchdown speed {td_v_surf:.2f} m/s > 8.0 m/s"
                    else:
                        success = True
                        outcome = "landed"
                steps += 1
                break
            else:
                r, theta, v_r, v_t = r_next, th_next, vr_next, vt_next

        t += RK4_DT_S
        steps += 1

    final_alt = r - body.radius_m
    final_downrange = theta * body.radius_m
    final_v_rel_t = v_t - v_rot * (r / body.radius_m)
    final_v_surf = math.hypot(v_r, final_v_rel_t)
    apo_m, peri_m, ecc, _ = compute_vis_viva(r, body.radius_m, body.mu_m3_s2, v_r, v_t)

    # Optional chained Stage-1 booster recovery after successful ascent
    booster_res: RK4FlightResult | None = None
    if (
        phase == "ascent"
        and success
        and booster_source is not None
        and stage1_sep_state is not None
        and stage1_sep_fuel_t > 0.1
    ):
        booster_res = simulate_flight_rk4(
            booster_source,
            vehicle,
            phase="booster_landing",
            body_id=body_id,
            lat_deg=lat_deg,
            elevation_m=elevation_m,
            launch_azimuth_deg=launch_azimuth_deg,
            dispersion_seed=dispersion_seed,
            init_state=stage1_sep_state,
            record_trace=record_trace,
            trace_stride=trace_stride,
        )

    return RK4FlightResult(
        success=success,
        outcome=outcome,
        phase=phase,
        body_id=body_id,
        flight_time_s=t,
        steps=steps,
        final_alt_m=final_alt,
        final_downrange_m=final_downrange,
        final_v_radial_ms=v_r,
        final_v_tangential_ms=v_t,
        final_v_surface_ms=final_v_surf,
        apoapsis_m=apo_m,
        periapsis_m=peri_m,
        eccentricity=ecc,
        max_q_pa=max_q_seen,
        max_g_load=max_g_seen,
        max_heat_flux_wm2=max_heat_seen,
        remaining_fuel_t=stage_fuels[stage_idx],
        stage_idx=stage_idx,
        stage1_sep_fuel_t=stage1_sep_fuel_t,
        max_ops_per_step=prog.max_step_ops_seen,
        total_ops=prog.total_ops,
        max_mem_bytes=prog.max_mem_bytes_seen,
        error=error,
        booster_result=booster_res,
        trace=trace,
    )


# ---------------------------------------------------------------------------
# Off-Earth Edge Site Autonomy Simulator (`step_site(telem, mem)`)
# ---------------------------------------------------------------------------

SITE_SCENARIOS: tuple[str, ...] = (
    "lunar_night",
    "cme_storm",
    "cryo_boiloff",
    "silica_glaze",
    "high_heat",
    "kessler_debris",
    "orbital_conjunction",
    "combined_stress",
)


@dataclass(frozen=True)
class SiteScenarioConfig:
    """Configuration for deterministic off-Earth ``step_site(telem, mem)`` simulation."""

    scenario: str = "lunar_night"
    ticks: int = 72
    seed: int = 42
    node_id: str = "shackleton_rim"
    solar_cap_kw: float = 160.0
    nuclear_gen_kw: float = 12.0
    base_draw_kw: float = 10.0
    full_duty_draw_kw: float = 115.0
    radiator_cap_kw: float = 120.0
    battery_cap_kwh: float = 4_800.0
    initial_battery_pct: float = 0.88
    thermal_mass_kj_k: float = 35_000.0
    m_proxy_t: float = 45.0
    initial_bus_temp_k: float = 292.0
    initial_lox_t: float = 30.0
    initial_lh2_t: float = 8.0
    initial_lch4_t: float = 20.0


@dataclass
class SiteAutonomyResult:
    """Outcome and survival telemetry of a ``simulate_site_autonomy`` run."""

    survived: bool
    outcome: str
    scenario: str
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
    error: str | None = None
    trace: list[dict[str, float]] = field(default_factory=list)


def _coerce_site_cfg(
    cfg: SiteScenarioConfig | str | dict[str, Any],
    ticks: int | None,
    seed: int | None,
) -> SiteScenarioConfig:
    if isinstance(cfg, str):
        base = SiteScenarioConfig(scenario=cfg)
    elif isinstance(cfg, dict):
        allowed = {f.name for f in SiteScenarioConfig.__dataclass_fields__.values()}
        filtered = {k: v for k, v in cfg.items() if k in allowed}
        base = SiteScenarioConfig(**filtered)
    else:
        base = cfg

    if base.scenario not in SITE_SCENARIOS:
        raise ValueError(f"Unknown site scenario: {base.scenario!r} (valid: {SITE_SCENARIOS})")

    eff_ticks = int(vm_clamp(ticks if ticks is not None else base.ticks, 1, 72))
    eff_seed = seed if seed is not None else base.seed
    return SiteScenarioConfig(
        scenario=base.scenario,
        ticks=eff_ticks,
        seed=eff_seed,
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


def _parse_coolant_loop(val: Any) -> int:
    if isinstance(val, int) and not isinstance(val, bool):
        return int(vm_clamp(val, 0, 3))
    if isinstance(val, str):
        mapping = {"stowed": 0, "loop_a": 1, "loop_b": 2, "dual": 3}
        if val in mapping:
            return mapping[val]
    return 3


def carnot_zbo_cop(t_boil_k: float, t_hot_k: float) -> float:
    """Exact Second-Law Carnot ZBO cryocooler COP from `/docs/physics` §5."""
    return vm_clamp(0.28 * t_boil_k / max(15.0, t_hot_k - t_boil_k), 0.005, 1.20)


def simulate_site_autonomy(
    source: str,
    scenario_cfg: SiteScenarioConfig | str | dict[str, Any] = "lunar_night",
    *,
    ticks: int | None = None,
    seed: int | None = None,
    record_trace: bool = False,
) -> SiteAutonomyResult:
    """Simulate ``def step_site(telem, mem)`` across lunar nights, CMEs, 395 K limits & ZBO cryo."""
    cfg = _coerce_site_cfg(scenario_cfg, ticks, seed)
    try:
        prog = compile_vm_program(source, mode="site")
    except VmCompileError as exc:
        return SiteAutonomyResult(
            survived=False,
            outcome="compile_error",
            scenario=cfg.scenario,
            ticks_completed=0,
            final_health=0.0,
            min_health=0.0,
            min_bus_temp_k=cfg.initial_bus_temp_k,
            max_bus_temp_k=cfg.initial_bus_temp_k,
            min_battery_pct=cfg.initial_battery_pct,
            max_lh2_ullage_kpa=160.0,
            boiloff_lox_t=0.0,
            boiloff_lh2_t=0.0,
            boiloff_lch4_t=0.0,
            sel_events=0,
            sel_cleared=0,
            conjunctions_evaded=0,
            avg_duty_cycle=0.0,
            max_ops_per_tick=0,
            max_mem_bytes=0,
            error=str(exc),
        )

    rng = random.Random(cfg.seed)
    sc = cfg.scenario

    # Scenario-calibrated baseline environment
    node_id = cfg.node_id
    if sc in ("kessler_debris", "orbital_conjunction"):
        node_id = "leo_return"
    elif sc == "high_heat":
        node_id = "lunar_equator"

    bus_temp_k = cfg.initial_bus_temp_k
    battery_cap_kwh = cfg.battery_cap_kwh
    battery_kwh = cfg.initial_battery_pct * battery_cap_kwh
    health = 1.0
    tps_integrity = 1.0
    repair_parts_needed_t = 0.0

    # Cryo tank state (ullage kPa & propellant tonnes)
    fuel_lox_t = cfg.initial_lox_t
    fuel_lh2_t = cfg.initial_lh2_t
    fuel_lch4_t = cfg.initial_lch4_t
    lox_ullage_kpa = 175.0 if sc not in ("cryo_boiloff", "combined_stress") else 215.0
    lh2_ullage_kpa = 185.0 if sc not in ("cryo_boiloff", "combined_stress") else 225.0
    lch4_ullage_kpa = 170.0 if sc not in ("cryo_boiloff", "combined_stress") else 205.0
    boiloff_lox_t = 0.0
    boiloff_lh2_t = 0.0
    boiloff_lch4_t = 0.0

    # Mechanical / radiation / hazard states
    loop_a_kpa = 240.0
    loop_b_kpa = 240.0
    drill_rpm = 60.0
    drill_bit_temp_k = 305.0
    auger_glaze_mm = 0.2
    auger_motor_amps = 18.0
    solar_dust_coat = 0.04
    edac_seu_count = 0
    sel_latched = False
    fault_stress = 0.0
    recipe_streak = 0
    last_power_ratio = 1.0
    last_thermal_ratio = 1.0
    last_heat_gen_kw = 40.0
    last_heat_reject_kw = 40.0

    # Latched actuator state (persisted on VmError or unhandled SEL per `/docs/flight-vm` §1)
    latched_cmd: dict[str, Any] = {
        "enabled": True,
        "duty_cycle": 1.0,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": 3,
        "drill_rpm": 60.0,
        "bakeout_kw": 0.0,
        "eds_dust_sweep_kw": 0.0,
        "edac_scrub": False,
        "avionics_power_cycle": False,
        "evade_conjunction": False,
        "auto_repair": False,
        "repair_kw": 0.0,
    }

    mem: dict[str, Any] = {}
    trace: list[dict[str, float]] = []

    min_health = health
    min_bus_temp = bus_temp_k
    max_bus_temp = bus_temp_k
    min_batt_pct = cfg.initial_battery_pct
    max_lh2_ullage = lh2_ullage_kpa
    sel_events = 0
    sel_cleared = 0
    conjunctions_evaded = 0
    duty_sum = 0.0
    last_error: str | None = None
    ticks_completed = 0

    inv_defaults = {f"inv_{c}": (20.0 if c in ("structural_parts", "regolith") else 0.0) for c in COMMODITIES}
    dep_defaults = {f"dep_{c}": 100.0 for c in DEPOSIT_COMMODITIES}

    for tick in range(cfg.ticks):
        # 1. Scenario environmental forcing
        if sc == "lunar_night":
            # 8 sunlit ticks -> 40 dark ticks (~14.4 lunar days) -> sunlit recovery
            in_night = 8 <= tick < 48
            solar_flux = 0.0 if in_night else 1.0
            ticks_to_change = (8 - tick) if tick < 8 else ((48 - tick) if tick < 48 else 24)
            env_temp_k = 75.0 if in_night else 335.0
            t_sink_k = 45.0 if in_night else 210.0
            solar_env_heat_kw = 0.0 if in_night else 18.0
            nuclear_gen_eff = 2.0
        elif sc == "high_heat":
            solar_flux = 1.0
            ticks_to_change = 40
            # Intense lunar-noon / hot-sink thermal spike + loop-B degradation ticks 8..44
            spike = 8 <= tick < 44
            env_temp_k = 398.0 if spike else 345.0
            t_sink_k = 285.0 if spike else 240.0
            solar_env_heat_kw = 68.0 if spike else 26.0
            loop_b_kpa = 18.0 if spike else 240.0
            nuclear_gen_eff = cfg.nuclear_gen_kw
        elif sc == "cryo_boiloff":
            solar_flux = 0.92
            ticks_to_change = 36
            env_temp_k = 355.0
            t_sink_k = 230.0
            solar_env_heat_kw = 28.0
            nuclear_gen_eff = cfg.nuclear_gen_kw
        elif sc == "combined_stress":
            # Ticks 0..11 sunlit high-heat + cryo, ticks 12..50 14-day lunar night, CME ticks 20..26 & 55..60
            in_night = 12 <= tick < 51
            hot_spike = (3 <= tick < 12) or (52 <= tick < 64)
            solar_flux = 0.0 if in_night else 1.0
            ticks_to_change = (12 - tick) if tick < 12 else ((51 - tick) if tick < 51 else 20)
            env_temp_k = 75.0 if in_night else (392.0 if hot_spike else 335.0)
            t_sink_k = 48.0 if in_night else (275.0 if hot_spike else 215.0)
            solar_env_heat_kw = 0.0 if in_night else (52.0 if hot_spike else 20.0)
            nuclear_gen_eff = 6.0 if in_night else cfg.nuclear_gen_kw
        elif sc in ("kessler_debris", "orbital_conjunction"):
            solar_flux = 0.66
            ticks_to_change = 1
            env_temp_k = 265.0
            t_sink_k = 225.0
            solar_env_heat_kw = 18.0
            nuclear_gen_eff = cfg.nuclear_gen_kw
        else:  # cme_storm, silica_glaze
            solar_flux = 0.85
            ticks_to_change = 30
            env_temp_k = 315.0
            t_sink_k = 205.0
            solar_env_heat_kw = 16.0
            nuclear_gen_eff = cfg.nuclear_gen_kw

        # CME / Flare & radiation events
        flare_active = False
        cme_eta_ticks = -1.0
        if sc == "cme_storm":
            if 10 <= tick < 13:
                cme_eta_ticks = float(13 - tick)
            elif 13 <= tick < 22:
                flare_active = True
                cme_eta_ticks = 0.0
            elif 42 <= tick < 45:
                cme_eta_ticks = float(45 - tick)
            elif 45 <= tick < 53:
                flare_active = True
                cme_eta_ticks = 0.0
        elif sc == "combined_stress":
            if 18 <= tick < 20:
                cme_eta_ticks = float(20 - tick)
            elif 20 <= tick < 27:
                flare_active = True
                cme_eta_ticks = 0.0
            elif 54 <= tick < 56:
                cme_eta_ticks = float(56 - tick)
            elif 56 <= tick < 61:
                flare_active = True
                cme_eta_ticks = 0.0

        if flare_active:
            edac_seu_count += rng.randint(2, 5)
            # Trigger deterministic SEL latch events during CME peaks
            if tick in (15, 47, 22, 58) and not sel_latched:
                sel_latched = True
                sel_events += 1

        # Debris conjunction spikes
        collision_risk_pct = 0.1
        if sc in ("kessler_debris", "orbital_conjunction") and tick in (14, 29, 46, 61):
            collision_risk_pct = 4.5 + rng.uniform(0.0, 2.0)
        elif sc == "combined_stress" and tick in (35, 65):
            collision_risk_pct = 3.8

        # Dust & silica glaze accumulation
        if sc == "silica_glaze":
            auger_glaze_mm += 0.35 if drill_rpm > 0.0 else 0.0
            solar_dust_coat = min(0.65, solar_dust_coat + 0.012)
        elif sc in ("lunar_night", "combined_stress"):
            solar_dust_coat = min(0.50, solar_dust_coat + 0.005)

        # Effective power generation
        solar_gen_kw = cfg.solar_cap_kw * solar_flux * max(0.25, 1.0 - 0.75 * solar_dust_coat)
        nuclear_gen_kw = nuclear_gen_eff
        batt_pct = vm_clamp(battery_kwh / battery_cap_kwh, 0.0, 1.0)

        # Build exact raw step_site(telem, mem) sensor dictionary (`/docs/flight-vm` §3)
        telem: dict[str, Any] = {
            "tick": tick,
            "node_id": node_id,
            "in_transit": False,
            "solar_flux": solar_flux,
            "ticks_to_lighting_change": ticks_to_change,
            "env_temp_k": env_temp_k,
            "ambient_temp_k": env_temp_k,
            "bus_temp_k": bus_temp_k,
            "solar_gen_kw": solar_gen_kw,
            "nuclear_gen_kw": nuclear_gen_kw,
            "base_draw_kw": cfg.base_draw_kw,
            "recipe_energy_mult": 1.0,
            "full_duty_draw_kw": cfg.full_duty_draw_kw,
            "heat_gen_kw": last_heat_gen_kw,
            "heat_reject_kw": last_heat_reject_kw,
            "battery_kwh": battery_kwh,
            "battery_cap_kwh": battery_cap_kwh,
            "battery_pct": batt_pct,
            "last_power_ratio": last_power_ratio,
            "last_thermal_ratio": last_thermal_ratio,
            "loop_a_kpa": loop_a_kpa,
            "loop_b_kpa": loop_b_kpa,
            "coolant_loop_cmd": latched_cmd["coolant_loop"],
            "heater_kw_cmd": latched_cmd["heater_kw"],
            "cryocooler_kw_cmd": latched_cmd["cryocooler_kw"],
            "lox_ullage_kpa": lox_ullage_kpa,
            "lh2_ullage_kpa": lh2_ullage_kpa,
            "lch4_ullage_kpa": lch4_ullage_kpa,
            "fuel_lox_t": fuel_lox_t,
            "fuel_lh2_t": fuel_lh2_t,
            "fuel_lch4_t": fuel_lch4_t,
            "drill_rpm": drill_rpm,
            "drill_bit_temp_k": drill_bit_temp_k,
            "auger_glaze_mm": auger_glaze_mm,
            "auger_motor_amps": auger_motor_amps,
            "stack_fouling": 0.05,
            "stack_temp_k": bus_temp_k + 8.0,
            "cell_voltage_v": 28.0 * (0.85 + 0.15 * batt_pct),
            "solar_dust_coat": solar_dust_coat,
            "gimbal_az_deg": (tick * 15.0) % 360.0,
            "edac_seu_count": edac_seu_count,
            "sel_latched": sel_latched,
            "health": health,
            "tps_integrity": tps_integrity,
            "repair_parts_needed_t": repair_parts_needed_t,
            "flare_active": flare_active,
            "cme_eta_ticks": cme_eta_ticks,
            "in_conjunction": collision_risk_pct > 1.2,
            "has_active_fault": sel_latched or fault_stress > 0.35 or auger_glaze_mm > 1.5,
            "anomaly_code": "SEL_LATCH" if sel_latched else ("CONJUNCTION" if collision_risk_pct > 1.2 else ""),
            "fault_stress": fault_stress,
            "recipe_streak": recipe_streak,
            "orbital_debris_t": 12.0 if sc in ("kessler_debris", "orbital_conjunction") else 0.0,
            "collision_risk_pct": collision_risk_pct,
            "public_beacon": True,
            "storage_used_t": fuel_lox_t + fuel_lh2_t + fuel_lch4_t + 20.0,
            "storage_cap_t": 250.0,
            **inv_defaults,
            **dep_defaults,
        }

        # 2. Invoke onboard step_site(telem, mem)
        vm_failed_this_tick = False
        try:
            raw_cmd = prog.run_step(telem, mem)
        except VmRuntimeError as exc:
            vm_failed_this_tick = True
            last_error = str(exc)
            raw_cmd = {}

        # 3. Apply SEL & VmError latching rule (`/docs/flight-vm` §1)
        if vm_failed_this_tick:
            # Previous actuators stay latched at full power draw
            eff_cmd = dict(latched_cmd)
            eff_cmd["duty_cycle"] = max(1.0, float(eff_cmd.get("duty_cycle", 1.0)))
            health = max(0.0, health - 0.12)
        elif sel_latched:
            want_cycle = bool(raw_cmd.get("avionics_power_cycle", False))
            req_duty = vm_clamp(float(raw_cmd.get("duty_cycle", 1.0)), 0.0, 1.5)
            if want_cycle and req_duty <= 0.05:
                # Safely clears SEL latch!
                sel_latched = False
                sel_cleared += 1
                if bool(raw_cmd.get("edac_scrub", False)):
                    edac_seu_count = max(0, edac_seu_count - 4)
                eff_cmd = {
                    "enabled": True,
                    "duty_cycle": 0.0,
                    "heater_kw": vm_clamp(float(raw_cmd.get("heater_kw", 0.0)), 0.0, 150.0),
                    "cryocooler_kw": 0.0,
                    "coolant_loop": _parse_coolant_loop(raw_cmd.get("coolant_loop", 3)),
                    "drill_rpm": 0.0,
                    "bakeout_kw": 0.0,
                    "eds_dust_sweep_kw": 0.0,
                    "edac_scrub": True,
                    "avionics_power_cycle": True,
                    "evade_conjunction": bool(raw_cmd.get("evade_conjunction", False)),
                    "auto_repair": False,
                    "repair_kw": 0.0,
                }
                latched_cmd = dict(eff_cmd)
            else:
                # Unhandled SEL keeps actuators latched at full draw and degrades health
                eff_cmd = dict(latched_cmd)
                eff_cmd["duty_cycle"] = max(1.0, float(eff_cmd.get("duty_cycle", 1.0)))
                health = max(0.0, health - 0.11)
        else:
            enabled = bool(raw_cmd.get("enabled", True))
            duty = vm_clamp(float(raw_cmd.get("duty_cycle", 1.0)), 0.0, 1.5) if enabled else 0.0
            eff_cmd = {
                "enabled": enabled,
                "duty_cycle": duty,
                "heater_kw": vm_clamp(float(raw_cmd.get("heater_kw", 0.0)), 0.0, 150.0),
                "cryocooler_kw": vm_clamp(float(raw_cmd.get("cryocooler_kw", 0.0)), 0.0, 120.0),
                "coolant_loop": _parse_coolant_loop(raw_cmd.get("coolant_loop", 3)),
                "drill_rpm": vm_clamp(float(raw_cmd.get("drill_rpm", 60.0)), -120.0, 180.0),
                "bakeout_kw": vm_clamp(float(raw_cmd.get("bakeout_kw", 0.0)), 0.0, 50.0),
                "eds_dust_sweep_kw": vm_clamp(float(raw_cmd.get("eds_dust_sweep_kw", 0.0)), 0.0, 25.0),
                "edac_scrub": bool(raw_cmd.get("edac_scrub", False)),
                "avionics_power_cycle": bool(raw_cmd.get("avionics_power_cycle", False)),
                "evade_conjunction": bool(raw_cmd.get("evade_conjunction", False)),
                "auto_repair": bool(raw_cmd.get("auto_repair", False)),
                "repair_kw": vm_clamp(float(raw_cmd.get("repair_kw", 0.0)), 0.0, 40.0),
            }
            latched_cmd = dict(eff_cmd)

        # 4. Electrical power budget & cold-electrolyte battery derating (< 238 K)
        if bus_temp_k < 238.0:
            d_cold = 238.0 - bus_temp_k
            cold_batt_factor = 1.0 / (1.0 + 0.22 * d_cold + 0.045 * d_cold * d_cold)
        else:
            cold_batt_factor = 1.0

        duty_cmd = float(eff_cmd["duty_cycle"])
        ind_draw_kw = duty_cmd * max(0.0, cfg.full_duty_draw_kw - cfg.base_draw_kw)
        heater_kw_req = float(eff_cmd["heater_kw"])
        cryo_kw_req = float(eff_cmd["cryocooler_kw"])
        aux_kw_req = (
            float(eff_cmd["bakeout_kw"])
            + float(eff_cmd["eds_dust_sweep_kw"])
            + (12.0 if eff_cmd["auto_repair"] else float(eff_cmd["repair_kw"]))
        )
        total_req_kw = cfg.base_draw_kw + ind_draw_kw + heater_kw_req + cryo_kw_req + aux_kw_req
        gen_kw = solar_gen_kw + nuclear_gen_kw
        max_batt_discharge_kw = (battery_kwh / SIM_HOURS_PER_TICK) * cold_batt_factor
        avail_kw = gen_kw + max_batt_discharge_kw
        if total_req_kw > avail_kw and total_req_kw > 1e-6:
            last_power_ratio = vm_clamp(avail_kw / total_req_kw, 0.0, 1.0)
        else:
            last_power_ratio = 1.0

        actual_ind_kw = ind_draw_kw * last_power_ratio
        actual_heater_kw = heater_kw_req * last_power_ratio
        actual_cryo_kw = cryo_kw_req * last_power_ratio
        actual_aux_kw = aux_kw_req * last_power_ratio
        actual_base_kw = cfg.base_draw_kw * last_power_ratio
        actual_draw_kw = actual_base_kw + actual_ind_kw + actual_heater_kw + actual_cryo_kw + actual_aux_kw

        # Update battery energy over 8.64 h tick
        net_kw = gen_kw - actual_draw_kw
        battery_kwh = vm_clamp(battery_kwh + net_kw * SIM_HOURS_PER_TICK, 0.0, battery_cap_kwh)
        batt_pct_after = battery_kwh / battery_cap_kwh
        min_batt_pct = min(min_batt_pct, batt_pct_after)

        # 5. Stefan-Boltzmann T^4 Thermal Bus (8 substeps/tick per `/docs/physics` §5)
        loop_mode = int(eff_cmd["coolant_loop"])
        if loop_mode == 0:  # stowed
            rad_loop_mult = 0.06
        elif loop_mode == 1:
            rad_loop_mult = 0.55 if loop_a_kpa > 40.0 else 0.08
        elif loop_mode == 2:
            rad_loop_mult = 0.55 if loop_b_kpa > 40.0 else 0.08
        else:  # dual
            rad_loop_mult = (0.50 if loop_a_kpa > 40.0 else 0.04) + (
                0.50 if loop_b_kpa > 40.0 else 0.04
            )

        # Thermal waste heat: base + industrial + heater + 1.15 * cryocooler + aux + solar env
        q_in_kw = (
            actual_base_kw * 0.85
            + actual_ind_kw * 0.82
            + actual_heater_kw
            + 1.15 * actual_cryo_kw
            + actual_aux_kw * 0.65
            + solar_env_heat_kw
        )
        dt_sub = SIM_SECONDS_PER_TICK / 8.0
        q_rej_accum = 0.0
        for _ in range(8):
            louver = vm_clamp((bus_temp_k - 268.0) / 18.0, 0.045, 1.0)
            q_rad = (
                cfg.radiator_cap_kw
                * rad_loop_mult
                * louver
                * ((bus_temp_k**4) - (t_sink_k**4))
                / 9.190e9
            )
            q_mli = (0.011 + 0.00075 * cfg.m_proxy_t) * (bus_temp_k - env_temp_k)
            q_net_kw = q_in_kw - q_rad - q_mli
            bus_temp_k = vm_clamp(
                bus_temp_k + (q_net_kw * dt_sub) / cfg.thermal_mass_kj_k,
                40.0,
                650.0,
            )
            q_rej_accum += q_rad
            min_bus_temp = min(min_bus_temp, bus_temp_k)
            max_bus_temp = max(max_bus_temp, bus_temp_k)

        last_heat_gen_kw = q_in_kw
        last_heat_reject_kw = q_rej_accum / 8.0

        # Thermal throttling & freeze / runaway damage (`/docs/physics` §5)
        if bus_temp_k <= 345.0:
            last_thermal_ratio = 1.0
        elif bus_temp_k < 410.0:
            last_thermal_ratio = vm_clamp((410.0 - bus_temp_k) / 65.0, 0.0, 1.0)
        else:
            last_thermal_ratio = 0.0

        if bus_temp_k > 395.0:
            # Exact spec: thermal runaway damage > 395 K = -28% health/tick
            health = max(0.0, health - 0.28)
        elif bus_temp_k < 218.0:
            # Freeze damage < 218 K
            freeze_sev = vm_clamp((218.0 - bus_temp_k) / 40.0, 0.05, 0.25)
            health = max(0.0, health - freeze_sev)

        # 6. Second-Law Carnot ZBO Cryogenics (LOX 90.2 K, LH2 20.3 K, LCH4 111.6 K; 285 kPa relief)
        cop_lox = carnot_zbo_cop(90.2, bus_temp_k)
        cop_lh2 = carnot_zbo_cop(20.3, bus_temp_k)
        cop_lch4 = carnot_zbo_cop(111.6, bus_temp_k)

        # Ambient heat leaks into cryogenic tanks (kW)
        leak_mult = 2.1 if sc in ("cryo_boiloff", "combined_stress") else 0.75
        q_leak_lox = leak_mult * 0.45 * max(0.2, (env_temp_k - 90.2) / 250.0) if fuel_lox_t > 0.0 else 0.0
        q_leak_lh2 = leak_mult * 0.55 * max(0.2, (env_temp_k - 20.3) / 280.0) if fuel_lh2_t > 0.0 else 0.0
        q_leak_lch4 = leak_mult * 0.35 * max(0.2, (env_temp_k - 111.6) / 250.0) if fuel_lch4_t > 0.0 else 0.0

        # Allocate active cryocooler electrical draw across tanks prioritized by ullage pressure
        ullages = [max(0.0, lox_ullage_kpa - 170.0), max(0.0, lh2_ullage_kpa - 170.0), max(0.0, lch4_ullage_kpa - 170.0)]
        u_sum = sum(ullages)
        if actual_cryo_kw > 0.0 and u_sum > 1e-6:
            p_lox = actual_cryo_kw * (ullages[0] / u_sum)
            p_lh2 = actual_cryo_kw * (ullages[1] / u_sum)
            p_lch4 = actual_cryo_kw * (ullages[2] / u_sum)
        else:
            p_lox = p_lh2 = p_lch4 = 0.0

        # Net heat into each tank (kW) -> ullage pressure delta & relief valve venting at 285 kPa
        # H_fg = [59.2, 123.9, 141.7] kWh/t
        for_tanks = (
            ("lox", q_leak_lox - p_lox * cop_lox, 59.2),
            ("lh2", q_leak_lh2 - p_lh2 * cop_lh2, 123.9),
            ("lch4", q_leak_lch4 - p_lch4 * cop_lch4, 141.7),
        )
        # Apply to each tank
        net_lox = for_tanks[0][1]
        net_lh2 = for_tanks[1][1]
        net_lch4 = for_tanks[2][1]

        lox_ullage_kpa = vm_clamp(lox_ullage_kpa + net_lox * 14.0, 120.0, 340.0)
        lh2_ullage_kpa = vm_clamp(lh2_ullage_kpa + net_lh2 * 24.0, 120.0, 340.0)
        lch4_ullage_kpa = vm_clamp(lch4_ullage_kpa + net_lch4 * 12.0, 120.0, 340.0)

        max_lh2_ullage = max(max_lh2_ullage, lh2_ullage_kpa)

        if lox_ullage_kpa > 285.0 and fuel_lox_t > 0.0:
            vent_t = min(fuel_lox_t, max(0.02, (max(0.0, net_lox) * SIM_HOURS_PER_TICK) / 59.2))
            fuel_lox_t -= vent_t
            boiloff_lox_t += vent_t
            lox_ullage_kpa = 278.0
        if lh2_ullage_kpa > 285.0 and fuel_lh2_t > 0.0:
            vent_t = min(fuel_lh2_t, max(0.04, (max(0.0, net_lh2) * SIM_HOURS_PER_TICK) / 123.9))
            fuel_lh2_t -= vent_t
            boiloff_lh2_t += vent_t
            lh2_ullage_kpa = 278.0
            health = max(0.0, health - 0.015)
        if lch4_ullage_kpa > 285.0 and fuel_lch4_t > 0.0:
            vent_t = min(fuel_lch4_t, max(0.02, (max(0.0, net_lch4) * SIM_HOURS_PER_TICK) / 141.7))
            fuel_lch4_t -= vent_t
            boiloff_lch4_t += vent_t
            lch4_ullage_kpa = 278.0

        # 7. Radiation, dust, silica glaze, conjunction, and auto-repair effects
        if eff_cmd["edac_scrub"]:
            edac_seu_count = max(0, edac_seu_count - 4)
        if flare_active and duty_cmd > 0.25:
            fault_stress += 0.12 * duty_cmd
            health = max(0.0, health - 0.04 * duty_cmd)
        else:
            fault_stress = max(0.0, fault_stress - 0.05)

        if edac_seu_count > 10:
            health = max(0.0, health - 0.03)

        if collision_risk_pct > 1.2:
            if eff_cmd["evade_conjunction"]:
                conjunctions_evaded += 1
            else:
                health = max(0.0, health - 0.42)

        if float(eff_cmd["eds_dust_sweep_kw"]) > 0.0 and last_power_ratio > 0.5:
            solar_dust_coat = max(0.0, solar_dust_coat - 0.008 * float(eff_cmd["eds_dust_sweep_kw"]))

        drill_rpm = float(eff_cmd["drill_rpm"])
        if float(eff_cmd["bakeout_kw"]) > 0.0 and drill_rpm < 0.0 and last_power_ratio > 0.5:
            auger_glaze_mm = max(0.0, auger_glaze_mm - 0.65)
            auger_motor_amps = 14.0
        elif auger_glaze_mm > 1.8:
            auger_motor_amps = 45.0
            drill_bit_temp_k = min(460.0, drill_bit_temp_k + 18.0)
            health = max(0.0, health - 0.04)
        else:
            auger_motor_amps = 18.0
            drill_bit_temp_k = max(280.0, drill_bit_temp_k - 5.0)

        repair_parts_needed_t = max(0.0, (1.0 - health) * 4.0)
        if eff_cmd["auto_repair"] and repair_parts_needed_t > 0.0 and last_power_ratio > 0.6:
            health = min(1.0, health + 0.03)

        eff_duty = duty_cmd * last_power_ratio * last_thermal_ratio
        duty_sum += eff_duty
        recipe_streak = recipe_streak + 1 if eff_duty > 0.1 else 0
        min_health = min(min_health, health)
        ticks_completed = tick + 1

        if record_trace:
            trace.append(
                {
                    "tick": float(tick),
                    "bus_temp_k": bus_temp_k,
                    "battery_pct": batt_pct_after,
                    "health": health,
                    "lh2_ullage_kpa": lh2_ullage_kpa,
                    "duty_cycle": eff_duty,
                    "sel_latched": 1.0 if sel_latched else 0.0,
                }
            )

        if health <= 0.05:
            break

    survived = health > 0.05 and ticks_completed == cfg.ticks and last_error is None
    if last_error is not None and not survived:
        outcome = "vm_error"
    elif health <= 0.05:
        if max_bus_temp > 395.0:
            outcome = "thermal_runaway"
        elif min_bus_temp < 218.0:
            outcome = "freeze_damage"
        else:
            outcome = "wrecked"
    else:
        outcome = "survived"

    return SiteAutonomyResult(
        survived=survived,
        outcome=outcome,
        scenario=cfg.scenario,
        ticks_completed=ticks_completed,
        final_health=health,
        min_health=min_health,
        min_bus_temp_k=min_bus_temp,
        max_bus_temp_k=max_bus_temp,
        min_battery_pct=min_batt_pct,
        max_lh2_ullage_kpa=max_lh2_ullage,
        boiloff_lox_t=boiloff_lox_t,
        boiloff_lh2_t=boiloff_lh2_t,
        boiloff_lch4_t=boiloff_lch4_t,
        sel_events=sel_events,
        sel_cleared=sel_cleared,
        conjunctions_evaded=conjunctions_evaded,
        avg_duty_cycle=duty_sum / max(1, ticks_completed),
        max_ops_per_tick=prog.max_step_ops_seen,
        max_mem_bytes=prog.max_mem_bytes_seen,
        error=last_error,
        trace=trace,
    )


__all__ = [
    "COMMODITIES",
    "DEPOSIT_COMMODITIES",
    "FlightPhase",
    "G0_MS2",
    "LUNAR_LANDER_CFG",
    "MIN_THROTTLE",
    "P0_EARTH_PA",
    "PLANETARY_BODIES",
    "PROPELLANT_SPECS",
    "PlanetaryBody",
    "PropellantSpec",
    "RK4FlightResult",
    "RK4_DT_S",
    "SIM_HOURS_PER_TICK",
    "SIM_SECONDS_PER_TICK",
    "SITE_SCENARIOS",
    "STARTER_LIFTER_MK1_CFG",
    "SiteAutonomyResult",
    "SiteScenarioConfig",
    "StageConfig",
    "VACUUM_TUG_CFG",
    "VehicleConfig",
    "carnot_zbo_cop",
    "compute_ascent_cd_area",
    "compute_atmosphere",
    "compute_booster_cd_area",
    "compute_stage_dry_mass_floor",
    "compute_vis_viva",
    "compute_wind_shear",
    "sample_dispersions",
    "simulate_flight_rk4",
    "simulate_site_autonomy",
    "stage_atm_performance",
    "stage_vacuum_isp_s",
]
