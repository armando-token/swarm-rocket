"""Analytical astrodynamics & closed-loop 2D trajectory GNC controllers (Phase 3 / Pillar 2).

Implements < 0.5 ms analytical astrodynamics (vis-viva, orbital elements,
Hohmann vs Bi-Elliptic automatic selector at r2/r1 > 11.94, Oberth periapsis
burn, synodic windows) and < 5-15 ms closed-loop controllers (Gravity Turn with
Max-Q limiter, PEG-lite Shooting MPC, Suicide Burn landing + aerobraking thermal
profile). All quantities use canonical SI units.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

import numpy as np
from scipy.optimize import minimize

from .contracts import to_json_compatible

G0_MS2: float = 9.80665
STEFAN_BOLTZMANN: float = 5.670374419e-8


@dataclass(frozen=True)
class CelestialBody:
    """Central body physical and atmospheric constants in SI units."""

    name: str
    mu_m3_s2: float
    radius_m: float
    rho0_kg_m3: float = 0.0
    scale_height_m: float = 8500.0
    atm_top_m: float = 140_000.0
    sutton_graves_k: float = 1.7415e-4

    @property
    def g0_surface_ms2(self) -> float:
        return self.mu_m3_s2 / (self.radius_m * self.radius_m)

    def atmosphere_density(self, altitude_m: float) -> float:
        if self.rho0_kg_m3 <= 0.0 or altitude_m >= self.atm_top_m:
            return 0.0
        h = max(0.0, float(altitude_m))
        return float(self.rho0_kg_m3 * math.exp(-h / max(1.0, self.scale_height_m)))


EARTH = CelestialBody(
    name="Earth",
    mu_m3_s2=3.986004418e14,
    radius_m=6_371_000.0,
    rho0_kg_m3=1.225,
    scale_height_m=8500.0,
    atm_top_m=140_000.0,
    sutton_graves_k=1.7415e-4,
)

MOON = CelestialBody(
    name="Moon",
    mu_m3_s2=4.9048695e12,
    radius_m=1_737_400.0,
    rho0_kg_m3=0.0,
    scale_height_m=1.0,
    atm_top_m=0.0,
    sutton_graves_k=0.0,
)

MARS = CelestialBody(
    name="Mars",
    mu_m3_s2=4.282837e13,
    radius_m=3_389_500.0,
    rho0_kg_m3=0.020,
    scale_height_m=11_100.0,
    atm_top_m=120_000.0,
    sutton_graves_k=1.898e-4,
)


# ---------------------------------------------------------------------------
# Analytical Astrodynamics (< 0.5 ms)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OrbitalElements:
    """2D/planar Keplerian orbital elements in SI units."""

    semi_major_axis_m: float
    eccentricity: float
    r_p_m: float
    r_a_m: float
    specific_energy_j_kg: float
    specific_angular_momentum_m2_s: float
    period_s: float
    v_periapsis_ms: float
    v_apoapsis_ms: float
    is_hyperbolic: bool

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class TransferPlan:
    """Analytical orbital transfer recommendation (Hohmann vs Bi-Elliptic)."""

    strategy: str  # "hohmann" | "bi_elliptic"
    r1_m: float
    r2_m: float
    r_b_m: Optional[float]
    radius_ratio: float
    dv1_ms: float
    dv2_ms: float
    dv3_ms: float
    total_dv_ms: float
    hohmann_dv_ms: float
    bi_elliptic_dv_ms: float
    transfer_time_s: float
    solve_time_ms: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class OberthPlan:
    """Hyperbolic excess velocity and Oberth periapsis maneuver metrics."""

    r_p_m: float
    v_inf_ms: float
    v_circular_ms: float
    v_escape_ms: float
    v_periapsis_hyperbolic_ms: float
    dv_oberth_ms: float
    dv_without_oberth_ms: float
    oberth_savings_ms: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class SynodicWindow:
    """Synodic launch/transfer window between two coplanar circular orbits."""

    r_depart_m: float
    r_target_m: float
    period_depart_s: float
    period_target_s: float
    synodic_period_s: float
    transfer_time_s: float
    required_phase_rad: float
    wait_time_s: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def vis_viva_speed(r_m: float, a_m: float, mu_m3_s2: float = EARTH.mu_m3_s2) -> float:
    """Compute orbital speed v = sqrt(mu * (2/r - 1/a)) in m/s."""
    if r_m <= 0.0:
        raise ValueError(f"r_m must be > 0, got {r_m}")
    if mu_m3_s2 <= 0.0:
        raise ValueError(f"mu_m3_s2 must be > 0, got {mu_m3_s2}")
    inv_a = 0.0 if math.isinf(a_m) else (1.0 / float(a_m))
    v2 = float(mu_m3_s2) * (2.0 / float(r_m) - inv_a)
    if v2 < -1e-6:
        raise ValueError(f"Negative v^2={v2} for r={r_m}, a={a_m}")
    return math.sqrt(max(0.0, v2))


def circular_speed(r_m: float, mu_m3_s2: float = EARTH.mu_m3_s2) -> float:
    return math.sqrt(float(mu_m3_s2) / float(r_m))


def escape_speed(r_m: float, mu_m3_s2: float = EARTH.mu_m3_s2) -> float:
    return math.sqrt(2.0 * float(mu_m3_s2) / float(r_m))


def orbital_elements_from_state(
    r_vec: Tuple[float, float],
    v_vec: Tuple[float, float],
    mu_m3_s2: float = EARTH.mu_m3_s2,
) -> OrbitalElements:
    """Compute planar orbital elements (a, e, r_a, r_p, specific_energy) from (r, v)."""
    rx, ry = float(r_vec[0]), float(r_vec[1])
    vx, vy = float(v_vec[0]), float(v_vec[1])
    r = math.hypot(rx, ry)
    v2 = vx * vx + vy * vy
    if r <= 0.0:
        raise ValueError("Position vector norm must be > 0")
    mu = float(mu_m3_s2)
    eps = 0.5 * v2 - mu / r
    h_z = rx * vy - ry * vx

    # Eccentricity vector e = ((v^2 - mu/r)*r - (r.v)*v) / mu
    rdotv = rx * vx + ry * vy
    ex = ((v2 - mu / r) * rx - rdotv * vx) / mu
    ey = ((v2 - mu / r) * ry - rdotv * vy) / mu
    e = math.hypot(ex, ey)

    is_hyp = eps >= 0.0 or e >= 1.0 - 1e-12
    if abs(eps) < 1e-12:
        a = float("inf")
        r_p = (h_z * h_z) / (2.0 * mu)
        r_a = float("inf")
        period = float("inf")
        v_p = math.sqrt(2.0 * mu / max(r_p, 1.0))
        v_a = 0.0
    elif is_hyp:
        a = -mu / (2.0 * eps)
        r_p = a * (1.0 - e)
        r_a = float("inf")
        period = float("inf")
        v_p = vis_viva_speed(max(r_p, 1.0), a, mu)
        v_a = math.sqrt(max(0.0, 2.0 * eps))
    else:
        a = -mu / (2.0 * eps)
        r_p = a * (1.0 - e)
        r_a = a * (1.0 + e)
        period = 2.0 * math.pi * math.sqrt((a ** 3) / mu)
        v_p = vis_viva_speed(max(r_p, 1.0), a, mu)
        v_a = vis_viva_speed(max(r_a, 1.0), a, mu)

    return OrbitalElements(
        semi_major_axis_m=a,
        eccentricity=e,
        r_p_m=r_p,
        r_a_m=r_a,
        specific_energy_j_kg=eps,
        specific_angular_momentum_m2_s=abs(h_z),
        period_s=period,
        v_periapsis_ms=v_p,
        v_apoapsis_ms=v_a,
        is_hyperbolic=is_hyp,
    )


def orbital_elements_from_apsides(
    r_p_m: float,
    r_a_m: float,
    mu_m3_s2: float = EARTH.mu_m3_s2,
) -> OrbitalElements:
    """Compute orbital elements directly from periapsis & apoapsis radii."""
    rp = float(r_p_m)
    ra = float(r_a_m)
    if rp <= 0.0 or ra < rp:
        raise ValueError(f"Require 0 < r_p <= r_a, got r_p={rp}, r_a={ra}")
    mu = float(mu_m3_s2)
    a = 0.5 * (rp + ra)
    e = (ra - rp) / (ra + rp)
    eps = -mu / (2.0 * a)
    v_p = vis_viva_speed(rp, a, mu)
    v_a = vis_viva_speed(ra, a, mu)
    h_z = rp * v_p
    period = 2.0 * math.pi * math.sqrt((a ** 3) / mu)
    return OrbitalElements(
        semi_major_axis_m=a,
        eccentricity=e,
        r_p_m=rp,
        r_a_m=ra,
        specific_energy_j_kg=eps,
        specific_angular_momentum_m2_s=h_z,
        period_s=period,
        v_periapsis_ms=v_p,
        v_apoapsis_ms=v_a,
        is_hyperbolic=False,
    )


def hohmann_transfer(
    r1_m: float,
    r2_m: float,
    mu_m3_s2: float = EARTH.mu_m3_s2,
) -> Tuple[float, float, float, float]:
    """Return (dv1_ms, dv2_ms, total_dv_ms, transfer_time_s) for a Hohmann transfer."""
    r1 = float(r1_m)
    r2 = float(r2_m)
    mu = float(mu_m3_s2)
    a_t = 0.5 * (r1 + r2)
    v1_c = circular_speed(r1, mu)
    v2_c = circular_speed(r2, mu)
    v1_t = vis_viva_speed(r1, a_t, mu)
    v2_t = vis_viva_speed(r2, a_t, mu)
    dv1 = abs(v1_t - v1_c)
    dv2 = abs(v2_c - v2_t)
    t_trans = math.pi * math.sqrt((a_t ** 3) / mu)
    return dv1, dv2, dv1 + dv2, t_trans


def bi_elliptic_transfer(
    r1_m: float,
    r2_m: float,
    r_b_m: float,
    mu_m3_s2: float = EARTH.mu_m3_s2,
) -> Tuple[float, float, float, float, float]:
    """Return (dv1_ms, dv2_ms, dv3_ms, total_dv_ms, transfer_time_s) for a Bi-Elliptic transfer."""
    r1 = float(r1_m)
    r2 = float(r2_m)
    rb = float(r_b_m)
    if rb < max(r1, r2):
        raise ValueError(f"Intermediate apoapsis r_b_m ({rb}) must be >= max(r1, r2)")
    mu = float(mu_m3_s2)
    a1 = 0.5 * (r1 + rb)
    a2 = 0.5 * (rb + r2)

    v1_c = circular_speed(r1, mu)
    v2_c = circular_speed(r2, mu)
    v1_t1 = vis_viva_speed(r1, a1, mu)
    vb_t1 = vis_viva_speed(rb, a1, mu)
    vb_t2 = vis_viva_speed(rb, a2, mu)
    v2_t2 = vis_viva_speed(r2, a2, mu)

    dv1 = abs(v1_t1 - v1_c)
    dv2 = abs(vb_t2 - vb_t1)
    dv3 = abs(v2_c - v2_t2)
    t_trans = math.pi * (math.sqrt((a1 ** 3) / mu) + math.sqrt((a2 ** 3) / mu))
    return dv1, dv2, dv3, dv1 + dv2 + dv3, t_trans


def hohmann_vs_bielliptic_transfer(
    r1_m: float,
    r2_m: float,
    mu_m3_s2: float = EARTH.mu_m3_s2,
    r_b_m: Optional[float] = None,
) -> TransferPlan:
    """Automatically select Hohmann vs Bi-Elliptic transfer (bi-elliptic dominates for r2/r1 > 11.94)."""
    t0 = time.perf_counter()
    r1 = float(r1_m)
    r2 = float(r2_m)
    if r1 <= 0.0 or r2 <= 0.0:
        raise ValueError("Orbital radii must be positive")
    ratio = max(r1, r2) / min(r1, r2)

    h_dv1, h_dv2, h_total, h_time = hohmann_transfer(r1, r2, mu_m3_s2)

    if r_b_m is None:
        # For 11.94 < ratio <= 15.58, bi-elliptic requires high r_b to beat Hohmann;
        # for ratio > 15.58 any r_b > r2 already beats Hohmann.
        mult = 80.0 if ratio <= 16.0 else 4.0
        rb_use = max(r1, r2) * mult
    else:
        rb_use = float(r_b_m)

    b_dv1, b_dv2, b_dv3, b_total, b_time = bi_elliptic_transfer(r1, r2, rb_use, mu_m3_s2)

    # Theoretical threshold r2/r1 > 11.94 where bi-elliptic achieves lower delta-v
    use_bi = (ratio > 11.94) and (b_total < h_total)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if use_bi:
        return TransferPlan(
            strategy="bi_elliptic",
            r1_m=r1,
            r2_m=r2,
            r_b_m=rb_use,
            radius_ratio=ratio,
            dv1_ms=b_dv1,
            dv2_ms=b_dv2,
            dv3_ms=b_dv3,
            total_dv_ms=b_total,
            hohmann_dv_ms=h_total,
            bi_elliptic_dv_ms=b_total,
            transfer_time_s=b_time,
            solve_time_ms=elapsed_ms,
        )
    return TransferPlan(
        strategy="hohmann",
        r1_m=r1,
        r2_m=r2,
        r_b_m=None,
        radius_ratio=ratio,
        dv1_ms=h_dv1,
        dv2_ms=h_dv2,
        dv3_ms=0.0,
        total_dv_ms=h_total,
        hohmann_dv_ms=h_total,
        bi_elliptic_dv_ms=b_total,
        transfer_time_s=h_time,
        solve_time_ms=elapsed_ms,
    )


def hyperbolic_excess_and_oberth(
    r_p_m: float,
    v_inf_ms: float,
    mu_m3_s2: float = EARTH.mu_m3_s2,
) -> OberthPlan:
    """Compute hyperbolic periapsis burn and Oberth effect savings vs deep-space burn."""
    rp = float(r_p_m)
    v_inf = abs(float(v_inf_ms))
    mu = float(mu_m3_s2)
    v_c = circular_speed(rp, mu)
    v_esc = escape_speed(rp, mu)
    v_p_hyp = math.sqrt(v_inf * v_inf + v_esc * v_esc)
    dv_oberth = v_p_hyp - v_c
    # Without Oberth: escape to v_inf=0 first, then burn v_inf in deep space
    dv_no_oberth = (v_esc - v_c) + v_inf
    return OberthPlan(
        r_p_m=rp,
        v_inf_ms=v_inf,
        v_circular_ms=v_c,
        v_escape_ms=v_esc,
        v_periapsis_hyperbolic_ms=v_p_hyp,
        dv_oberth_ms=dv_oberth,
        dv_without_oberth_ms=dv_no_oberth,
        oberth_savings_ms=dv_no_oberth - dv_oberth,
    )


def synodic_window(
    r_depart_m: float,
    r_target_m: float,
    mu_m3_s2: float = EARTH.mu_m3_s2,
    current_phase_rad: float = 0.0,
) -> SynodicWindow:
    """Compute synodic period, required Hohmann phase angle, and wait time to next window."""
    r1 = float(r_depart_m)
    r2 = float(r_target_m)
    mu = float(mu_m3_s2)
    t1 = 2.0 * math.pi * math.sqrt((r1 ** 3) / mu)
    t2 = 2.0 * math.pi * math.sqrt((r2 ** 3) / mu)
    omega1 = 2.0 * math.pi / t1
    omega2 = 2.0 * math.pi / t2
    rel_omega = omega1 - omega2

    if abs(rel_omega) < 1e-15:
        t_syn = float("inf")
        t_trans = 0.5 * t1
        phi_req = 0.0
        wait_s = 0.0
    else:
        t_syn = (2.0 * math.pi) / abs(rel_omega)
        a_t = 0.5 * (r1 + r2)
        t_trans = math.pi * math.sqrt((a_t ** 3) / mu)
        phi_req = (math.pi - omega2 * t_trans) % (2.0 * math.pi)
        cur = float(current_phase_rad) % (2.0 * math.pi)
        # Phase phi = theta_target - theta_depart evolves as (omega2 - omega1)*t = -rel_omega*t
        d_omega = omega2 - omega1
        delta_phi = (phi_req - cur) % (2.0 * math.pi)
        if d_omega > 0:
            wait_s = delta_phi / d_omega
        else:
            wait_s = ((2.0 * math.pi - delta_phi) % (2.0 * math.pi)) / abs(d_omega)

    return SynodicWindow(
        r_depart_m=r1,
        r_target_m=r2,
        period_depart_s=t1,
        period_target_s=t2,
        synodic_period_s=t_syn,
        transfer_time_s=t_trans,
        required_phase_rad=phi_req,
        wait_time_s=wait_s,
    )


# ---------------------------------------------------------------------------
# 2D Central-Body Physics & Closed-Loop Controllers (< 5-15 ms)
# ---------------------------------------------------------------------------


@dataclass
class VehicleState2D:
    """2D central-body translational & mass state in SI units."""

    x_m: float
    y_m: float
    vx_ms: float
    vy_ms: float
    mass_kg: float
    time_s: float = 0.0

    @classmethod
    def from_altitude_velocity(
        cls,
        altitude_m: float,
        v_radial_ms: float,
        v_tangential_ms: float,
        mass_kg: float,
        body: CelestialBody = EARTH,
        time_s: float = 0.0,
    ) -> "VehicleState2D":
        """Construct state on the +Y axis (r = (0, R + h), e_r = (0, 1), e_t = (-1, 0))."""
        r = body.radius_m + float(altitude_m)
        # Counter-clockwise frame: e_r = (0, 1), e_t = (-1, 0)
        vx = -float(v_tangential_ms)
        vy = float(v_radial_ms)
        return cls(x_m=0.0, y_m=r, vx_ms=vx, vy_ms=vy, mass_kg=float(mass_kg), time_s=float(time_s))

    def radius_m(self) -> float:
        return math.hypot(self.x_m, self.y_m)

    def altitude_m(self, body: CelestialBody = EARTH) -> float:
        return self.radius_m() - body.radius_m

    def radial_tangential_basis(self) -> Tuple[float, float, float, float]:
        r = max(1.0, self.radius_m())
        erx = self.x_m / r
        ery = self.y_m / r
        etx = -ery
        ety = erx
        return erx, ery, etx, ety

    def radial_tangential_velocity(self) -> Tuple[float, float]:
        erx, ery, etx, ety = self.radial_tangential_basis()
        v_r = self.vx_ms * erx + self.vy_ms * ery
        v_t = self.vx_ms * etx + self.vy_ms * ety
        return v_r, v_t

    def speed_ms(self) -> float:
        return math.hypot(self.vx_ms, self.vy_ms)

    def dynamic_pressure_pa(self, body: CelestialBody = EARTH) -> float:
        h = self.altitude_m(body)
        rho = body.atmosphere_density(h)
        v2 = self.vx_ms * self.vx_ms + self.vy_ms * self.vy_ms
        return 0.5 * rho * v2


@dataclass(frozen=True)
class GuidanceCommand:
    """Closed-loop GNC command output."""

    throttle: float
    pitch_rad: float
    thrust_dir: Tuple[float, float]
    dynamic_pressure_pa: float
    solve_time_ms: float
    mode: str
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def _rk4_deriv(
    x: float,
    y: float,
    vx: float,
    vy: float,
    m: float,
    pitch_rad: float,
    throttle: float,
    max_thrust_n: float,
    isp_s: float,
    dry_mass_kg: float,
    mu: float,
    body_radius: float,
    rho0: float,
    scale_h: float,
    atm_top: float,
    cd_area: float,
) -> Tuple[float, float, float, float, float]:
    r2 = x * x + y * y
    r = math.sqrt(max(1.0, r2))
    erx = x / r
    ery = y / r
    etx = -ery
    ety = erx

    g_mag = mu / (r * r)
    ax = -g_mag * erx
    ay = -g_mag * ery

    h = r - body_radius
    if rho0 > 0.0 and h < atm_top:
        rho = rho0 * math.exp(-max(0.0, h) / max(1.0, scale_h))
        v = math.sqrt(vx * vx + vy * vy)
        if v > 1e-6 and m > 1e-6:
            drag_f = 0.5 * rho * cd_area * v
            ax -= (drag_f / m) * vx
            ay -= (drag_f / m) * vy

    eff_throttle = max(0.0, min(1.0, throttle)) if m > dry_mass_kg + 1e-6 else 0.0
    dm = 0.0
    if eff_throttle > 0.0 and max_thrust_n > 0.0:
        thrust = eff_throttle * max_thrust_n
        c_p = math.cos(pitch_rad)
        s_p = math.sin(pitch_rad)
        tx = etx * c_p + erx * s_p
        ty = ety * c_p + ery * s_p
        ax += (thrust / m) * tx
        ay += (thrust / m) * ty
        dm = -thrust / max(1.0, isp_s * G0_MS2)

    return vx, vy, ax, ay, dm


def step_vehicle_rk4(
    state: VehicleState2D,
    pitch_rad: float,
    throttle: float,
    dt_s: float,
    *,
    max_thrust_n: float,
    isp_s: float,
    dry_mass_kg: float,
    body: CelestialBody = EARTH,
    cd_area_m2: float = 1.5,
) -> VehicleState2D:
    """Propagate 2D central-body vehicle dynamics by dt_s using RK4."""
    dt = float(dt_s)
    x, y, vx, vy, m = state.x_m, state.y_m, state.vx_ms, state.vy_ms, state.mass_kg
    mu = body.mu_m3_s2
    rb = body.radius_m
    rho0 = body.rho0_kg_m3
    sh = body.scale_height_m
    atop = body.atm_top_m

    k1 = _rk4_deriv(x, y, vx, vy, m, pitch_rad, throttle, max_thrust_n, isp_s, dry_mass_kg, mu, rb, rho0, sh, atop, cd_area_m2)
    k2 = _rk4_deriv(
        x + 0.5 * dt * k1[0], y + 0.5 * dt * k1[1], vx + 0.5 * dt * k1[2], vy + 0.5 * dt * k1[3], max(dry_mass_kg, m + 0.5 * dt * k1[4]),
        pitch_rad, throttle, max_thrust_n, isp_s, dry_mass_kg, mu, rb, rho0, sh, atop, cd_area_m2,
    )
    k3 = _rk4_deriv(
        x + 0.5 * dt * k2[0], y + 0.5 * dt * k2[1], vx + 0.5 * dt * k2[2], vy + 0.5 * dt * k2[3], max(dry_mass_kg, m + 0.5 * dt * k2[4]),
        pitch_rad, throttle, max_thrust_n, isp_s, dry_mass_kg, mu, rb, rho0, sh, atop, cd_area_m2,
    )
    k4 = _rk4_deriv(
        x + dt * k3[0], y + dt * k3[1], vx + dt * k3[2], vy + dt * k3[3], max(dry_mass_kg, m + dt * k3[4]),
        pitch_rad, throttle, max_thrust_n, isp_s, dry_mass_kg, mu, rb, rho0, sh, atop, cd_area_m2,
    )

    nx = x + (dt / 6.0) * (k1[0] + 2.0 * k2[0] + 2.0 * k3[0] + k4[0])
    ny = y + (dt / 6.0) * (k1[1] + 2.0 * k2[1] + 2.0 * k3[1] + k4[1])
    nvx = vx + (dt / 6.0) * (k1[2] + 2.0 * k2[2] + 2.0 * k3[2] + k4[2])
    nvy = vy + (dt / 6.0) * (k1[3] + 2.0 * k2[3] + 2.0 * k3[3] + k4[3])
    nm = max(dry_mass_kg, m + (dt / 6.0) * (k1[4] + 2.0 * k2[4] + 2.0 * k3[4] + k4[4]))

    return VehicleState2D(
        x_m=nx,
        y_m=ny,
        vx_ms=nvx,
        vy_ms=nvy,
        mass_kg=nm,
        time_s=state.time_s + dt,
    )


class GravityTurnController:
    """Parameterized Gravity Turn ascent controller with dynamic pressure Max-Q limiter."""

    def __init__(
        self,
        body: CelestialBody = EARTH,
        target_altitude_m: float = 200_000.0,
        q_max_pa: float = 35_000.0,
        pitchover_start_m: float = 400.0,
        turn_end_altitude_m: float = 110_000.0,
        kick_angle_rad: float = 0.14,
        min_throttle: float = 0.25,
    ) -> None:
        self.body = body
        self.target_altitude_m = float(target_altitude_m)
        self.q_max_pa = float(q_max_pa)
        self.pitchover_start_m = float(pitchover_start_m)
        self.turn_end_altitude_m = float(turn_end_altitude_m)
        self.kick_angle_rad = float(kick_angle_rad)
        self.min_throttle = float(min_throttle)

    def step(self, state: VehicleState2D) -> GuidanceCommand:
        t0 = time.perf_counter()
        h = state.altitude_m(self.body)
        r = state.radius_m()
        v_r, v_t = state.radial_tangential_velocity()
        speed = math.hypot(v_r, v_t)
        q = state.dynamic_pressure_pa(self.body)

        # Target orbital elements check for cutoff
        r_target = self.body.radius_m + self.target_altitude_m
        elems = orbital_elements_from_state((state.x_m, state.y_m), (state.vx_ms, state.vy_ms), self.body.mu_m3_s2)

        if elems.r_a_m >= r_target and elems.r_p_m >= r_target * 0.995:
            throttle = 0.0
            pitch = 0.0
            mode = "gravity_turn_meco"
        else:
            if h < self.pitchover_start_m:
                pitch = 0.5 * math.pi
            elif speed > 30.0 and h < self.turn_end_altitude_m:
                # Blend kick-over with prograde velocity flight path angle
                gamma = math.atan2(max(0.0, v_r), max(1.0, abs(v_t)))
                frac = min(1.0, max(0.0, (h - self.pitchover_start_m) / max(1.0, self.turn_end_altitude_m - self.pitchover_start_m)))
                sched = (0.5 * math.pi - self.kick_angle_rad) * ((1.0 - frac) ** 0.72)
                pitch = max(0.0, min(0.5 * math.pi, 0.55 * gamma + 0.45 * sched))
            else:
                # Upper-stage flattening toward target altitude
                alt_err = self.target_altitude_m - h
                pitch = max(-0.08, min(0.35, 0.12 * math.tanh(alt_err / 25_000.0) - 0.002 * v_r))

            # Max-Q limiter: smooth proportional backoff starting at 0.78 * q_max_pa
            q_soft = 0.78 * self.q_max_pa
            if q >= self.q_max_pa * 0.97:
                throttle = 0.0
                mode = "gravity_turn_maxq_cutoff"
            elif q > q_soft:
                excess = (q - q_soft) / max(1.0, self.q_max_pa * 0.97 - q_soft)
                throttle = max(self.min_throttle, 1.0 - (1.0 - self.min_throttle) * min(1.0, excess))
                mode = "gravity_turn_maxq_limited"
            else:
                throttle = 1.0
                mode = "gravity_turn"

        erx, ery, etx, ety = state.radial_tangential_basis()
        tx = etx * math.cos(pitch) + erx * math.sin(pitch)
        ty = ety * math.cos(pitch) + ery * math.sin(pitch)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return GuidanceCommand(
            throttle=float(throttle),
            pitch_rad=float(pitch),
            thrust_dir=(tx, ty),
            dynamic_pressure_pa=float(q),
            solve_time_ms=elapsed_ms,
            mode=mode,
            metadata={"altitude_m": h, "apoapsis_m": elems.r_a_m - self.body.radius_m},
        )


class PEGLiteMPCController:
    """Fast RK4 shooting MPC (PEG-lite) for orbital insertion & escape in < 15 ms."""

    def __init__(
        self,
        body: CelestialBody = EARTH,
        target_altitude_m: float = 200_000.0,
        max_thrust_n: float = 200_000.0,
        isp_s: float = 365.0,
        dry_mass_kg: float = 2000.0,
        q_max_pa: float = 35_000.0,
        cd_area_m2: float = 1.5,
        mode: str = "orbit",  # "orbit" | "escape"
        escape_v_inf_ms: float = 0.0,
        horizon_s: float = 75.0,
        rollout_steps: int = 8,
        maxiter: int = 16,
    ) -> None:
        self.body = body
        self.target_altitude_m = float(target_altitude_m)
        self.max_thrust_n = float(max_thrust_n)
        self.isp_s = float(isp_s)
        self.dry_mass_kg = float(dry_mass_kg)
        self.q_max_pa = float(q_max_pa)
        self.cd_area_m2 = float(cd_area_m2)
        self.mode = str(mode)
        self.escape_v_inf_ms = float(escape_v_inf_ms)
        self.horizon_s = float(horizon_s)
        self.rollout_steps = max(4, int(rollout_steps))
        self.maxiter = max(6, int(maxiter))
        self._warm_u = np.array([0.45, 0.15, 1.0, 1.0], dtype=np.float64)

    def reset(self) -> None:
        self._warm_u = np.array([0.45, 0.15, 1.0, 1.0], dtype=np.float64)

    def _effective_horizon_s(self, state: VehicleState2D) -> float:
        r_now = state.radius_m()
        a_max = max(0.5, self.max_thrust_n / max(1.0, state.mass_kg))
        if self.mode == "escape":
            v_req = math.sqrt(max(0.0, self.escape_v_inf_ms ** 2 + 2.0 * self.body.mu_m3_s2 / r_now))
            dv_rem = max(0.0, v_req - state.speed_ms())
            t_est = dv_rem / a_max
            return min(self.horizon_s, max(6.0, 1.05 * t_est))
        v_r, v_t = state.radial_tangential_velocity()
        r_target = self.body.radius_m + self.target_altitude_m
        v_circ = circular_speed(r_target, self.body.mu_m3_s2)
        v_rem = math.hypot(max(0.0, v_circ - v_t), v_r)
        t_est = v_rem / a_max
        if abs(r_target - r_now) > 3_000.0:
            t_climb = abs(r_target - r_now) / max(80.0, abs(v_r))
            return min(self.horizon_s, max(25.0, t_est, t_climb))
        return min(self.horizon_s, max(6.0, 1.05 * t_est))

    def _rollout_cost(self, u: np.ndarray, state: VehicleState2D, horizon_s: float) -> float:
        p0, p1, th0, th1 = float(u[0]), float(u[1]), float(u[2]), float(u[3])
        dt = horizon_s / float(self.rollout_steps)
        x, y, vx, vy, m = state.x_m, state.y_m, state.vx_ms, state.vy_ms, state.mass_kg
        mu = self.body.mu_m3_s2
        rb = self.body.radius_m
        rho0 = self.body.rho0_kg_m3
        sh = self.body.scale_height_m
        atop = self.body.atm_top_m
        r_target = rb + self.target_altitude_m
        v_circ_target = circular_speed(r_target, mu)

        q_pen = 0.0
        n_steps = self.rollout_steps
        for i in range(n_steps):
            frac = i / max(1, n_steps - 1)
            pitch = p0 + (p1 - p0) * frac
            thr = th0 + (th1 - th0) * frac
            k1 = _rk4_deriv(x, y, vx, vy, m, pitch, thr, self.max_thrust_n, self.isp_s, self.dry_mass_kg, mu, rb, rho0, sh, atop, self.cd_area_m2)
            k2 = _rk4_deriv(x + 0.5 * dt * k1[0], y + 0.5 * dt * k1[1], vx + 0.5 * dt * k1[2], vy + 0.5 * dt * k1[3], max(self.dry_mass_kg, m + 0.5 * dt * k1[4]), pitch, thr, self.max_thrust_n, self.isp_s, self.dry_mass_kg, mu, rb, rho0, sh, atop, self.cd_area_m2)
            k3 = _rk4_deriv(x + 0.5 * dt * k2[0], y + 0.5 * dt * k2[1], vx + 0.5 * dt * k2[2], vy + 0.5 * dt * k2[3], max(self.dry_mass_kg, m + 0.5 * dt * k2[4]), pitch, thr, self.max_thrust_n, self.isp_s, self.dry_mass_kg, mu, rb, rho0, sh, atop, self.cd_area_m2)
            k4 = _rk4_deriv(x + dt * k3[0], y + dt * k3[1], vx + dt * k3[2], vy + dt * k3[3], max(self.dry_mass_kg, m + dt * k3[4]), pitch, thr, self.max_thrust_n, self.isp_s, self.dry_mass_kg, mu, rb, rho0, sh, atop, self.cd_area_m2)
            x += (dt / 6.0) * (k1[0] + 2.0 * k2[0] + 2.0 * k3[0] + k4[0])
            y += (dt / 6.0) * (k1[1] + 2.0 * k2[1] + 2.0 * k3[1] + k4[1])
            vx += (dt / 6.0) * (k1[2] + 2.0 * k2[2] + 2.0 * k3[2] + k4[2])
            vy += (dt / 6.0) * (k1[3] + 2.0 * k2[3] + 2.0 * k3[3] + k4[3])
            m = max(self.dry_mass_kg, m + (dt / 6.0) * (k1[4] + 2.0 * k2[4] + 2.0 * k3[4] + k4[4]))

            r_now = math.hypot(x, y)
            h_now = r_now - rb
            if rho0 > 0.0 and h_now < atop:
                rho = rho0 * math.exp(-max(0.0, h_now) / max(1.0, sh))
                q_now = 0.5 * rho * (vx * vx + vy * vy)
                if q_now > self.q_max_pa:
                    q_pen += ((q_now - self.q_max_pa) / max(1.0, self.q_max_pa)) ** 2 * 50.0
            if h_now < -50.0:
                q_pen += 100.0

        r_end = max(1.0, math.hypot(x, y))
        erx, ery = x / r_end, y / r_end
        etx, ety = -ery, erx
        vr_end = vx * erx + vy * ery
        vt_end = vx * etx + vy * ety

        if self.mode == "escape":
            target_eps = 0.5 * (self.escape_v_inf_ms ** 2)
            eps_end = 0.5 * (vx * vx + vy * vy) - mu / r_end
            err_eps = (eps_end - target_eps) / max(1.0, 0.5 * v_circ_target * v_circ_target)
            cost = err_eps * err_eps * 10.0 + (vr_end / v_circ_target) ** 2 * 0.2
        else:
            err_r = (r_end - r_target) / 5_000.0
            err_vr = vr_end / 100.0
            err_vt = (vt_end - v_circ_target) / 100.0
            cost = 2.5 * err_r * err_r + 3.0 * err_vr * err_vr + 4.0 * err_vt * err_vt

        fuel_used = max(0.0, state.mass_kg - m) / max(1.0, state.mass_kg)
        return cost + q_pen + 0.01 * fuel_used + 0.005 * ((p1 - p0) ** 2)

    def step(self, state: VehicleState2D) -> GuidanceCommand:
        t0 = time.perf_counter()
        q = state.dynamic_pressure_pa(self.body)
        h = state.altitude_m(self.body)
        v_r, v_t = state.radial_tangential_velocity()
        r_target = self.body.radius_m + self.target_altitude_m
        v_circ = circular_speed(r_target, self.body.mu_m3_s2)

        # Terminal coast / cutoff check
        if self.mode == "orbit":
            if abs(state.radius_m() - r_target) < 400.0 and abs(v_r) < 5.0 and abs(v_t - v_circ) < 8.0:
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                erx, ery, etx, ety = state.radial_tangential_basis()
                return GuidanceCommand(
                    throttle=0.0,
                    pitch_rad=0.0,
                    thrust_dir=(etx, ety),
                    dynamic_pressure_pa=float(q),
                    solve_time_ms=elapsed_ms,
                    mode="peg_lite_meco",
                    metadata={"altitude_m": h, "v_r": v_r, "v_t": v_t},
                )
        elif self.mode == "escape":
            eps_now = 0.5 * (state.vx_ms ** 2 + state.vy_ms ** 2) - self.body.mu_m3_s2 / state.radius_m()
            if eps_now >= 0.5 * (self.escape_v_inf_ms ** 2):
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                erx, ery, etx, ety = state.radial_tangential_basis()
                return GuidanceCommand(
                    throttle=0.0,
                    pitch_rad=0.0,
                    thrust_dir=(etx, ety),
                    dynamic_pressure_pa=float(q),
                    solve_time_ms=elapsed_ms,
                    mode="peg_lite_escape_meco",
                    metadata={"specific_energy": eps_now},
                )

        eff_horizon = self._effective_horizon_s(state)

        # Warm-start pitch near sensible flight regime
        if h < 1500.0:
            self._warm_u[0] = max(self._warm_u[0], 1.25)
        bounds = [(-0.45, 0.5 * math.pi), (-0.45, 0.5 * math.pi), (0.0, 1.0), (0.0, 1.0)]
        x0 = np.clip(
            self._warm_u,
            [b[0] for b in bounds],
            [b[1] for b in bounds],
        )

        res = minimize(
            self._rollout_cost,
            x0,
            args=(state, eff_horizon),
            method="SLSQP",
            bounds=bounds,
            options={"ftol": 1e-4, "maxiter": self.maxiter, "disp": False},
        )
        u_opt = np.clip(res.x, [b[0] for b in bounds], [b[1] for b in bounds])
        self._warm_u = np.array([u_opt[1], u_opt[1], u_opt[3], u_opt[3]], dtype=np.float64)

        pitch = float(u_opt[0])
        throttle = float(u_opt[2])

        # Hard Max-Q safeguard on instantaneous throttle
        if q >= self.q_max_pa * 0.97:
            throttle = 0.0
        elif q > 0.80 * self.q_max_pa:
            frac = (q - 0.80 * self.q_max_pa) / max(1.0, 0.17 * self.q_max_pa)
            throttle = min(throttle, max(0.2, 1.0 - 0.8 * min(1.0, frac)))

        erx, ery, etx, ety = state.radial_tangential_basis()
        tx = etx * math.cos(pitch) + erx * math.sin(pitch)
        ty = ety * math.cos(pitch) + ery * math.sin(pitch)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return GuidanceCommand(
            throttle=throttle,
            pitch_rad=pitch,
            thrust_dir=(tx, ty),
            dynamic_pressure_pa=float(q),
            solve_time_ms=elapsed_ms,
            mode="peg_lite_mpc",
            metadata={"altitude_m": h, "v_r": v_r, "v_t": v_t, "cost": float(res.fun)},
        )


@dataclass(frozen=True)
class AerobrakingThermalProfile:
    """Aerobraking stagnation heat flux & deceleration metrics (SI)."""

    altitude_m: float
    speed_ms: float
    rho_kg_m3: float
    dynamic_pressure_pa: float
    heat_flux_w_m2: float
    stagnation_temp_k: float
    deceleration_g: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def aerobraking_thermal_profile(
    altitude_m: float,
    speed_ms: float,
    *,
    nose_radius_m: float = 1.0,
    ballistic_coeff_kg_m2: float = 450.0,
    emissivity: float = 0.85,
    body: CelestialBody = EARTH,
) -> AerobrakingThermalProfile:
    """Compute Sutton-Graves convective heating, stagnation temp, and deceleration load."""
    h = max(0.0, float(altitude_m))
    v = abs(float(speed_ms))
    rho = body.atmosphere_density(h)
    q_dyn = 0.5 * rho * v * v
    rn = max(0.02, float(nose_radius_m))
    q_dot = body.sutton_graves_k * math.sqrt(max(0.0, rho) / rn) * (v ** 3)
    t_stag = (q_dot / max(1e-9, emissivity * STEFAN_BOLTZMANN)) ** 0.25 if q_dot > 0.0 else 2.7
    drag_accel = q_dyn / max(1.0, float(ballistic_coeff_kg_m2))
    g_load = drag_accel / G0_MS2
    return AerobrakingThermalProfile(
        altitude_m=h,
        speed_ms=v,
        rho_kg_m3=rho,
        dynamic_pressure_pa=q_dyn,
        heat_flux_w_m2=q_dot,
        stagnation_temp_k=t_stag,
        deceleration_g=g_load,
    )


class SuicideBurnController:
    """Real-time propulsive landing (Suicide Burn) controller with safety margin."""

    def __init__(
        self,
        body: CelestialBody = EARTH,
        max_thrust_n: float = 250_000.0,
        safety_margin: float = 1.15,
        target_touchdown_speed_ms: float = 0.8,
        cutoff_altitude_m: float = 0.5,
    ) -> None:
        self.body = body
        self.max_thrust_n = float(max_thrust_n)
        self.safety_margin = max(1.0, float(safety_margin))
        self.target_touchdown_speed_ms = max(0.0, float(target_touchdown_speed_ms))
        self.cutoff_altitude_m = max(0.0, float(cutoff_altitude_m))
        self._ignited: bool = False

    def reset(self) -> None:
        self._ignited = False

    def stopping_altitude_m(self, state: VehicleState2D) -> float:
        v_r, v_t = state.radial_tangential_velocity()
        v_down = max(0.0, -v_r)
        v_eff = math.hypot(v_down, v_t)
        r = max(1.0, state.radius_m())
        g_local = self.body.mu_m3_s2 / (r * r)
        a_max_net = max(0.2, self.max_thrust_n / max(1.0, state.mass_kg) - g_local)
        return (v_eff * v_eff) / (2.0 * a_max_net / self.safety_margin)

    def step(self, state: VehicleState2D) -> GuidanceCommand:
        t0 = time.perf_counter()
        h = max(0.0, state.altitude_m(self.body))
        v_r, v_t = state.radial_tangential_velocity()
        v_down = max(0.0, -v_r)
        q = state.dynamic_pressure_pa(self.body)
        r = max(1.0, state.radius_m())
        g_local = self.body.mu_m3_s2 / (r * r)
        max_accel = self.max_thrust_n / max(1.0, state.mass_kg)

        # Touchdown engine cutoff
        if h <= self.cutoff_altitude_m and v_down <= self.target_touchdown_speed_ms + 1.0:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            erx, ery, _, _ = state.radial_tangential_basis()
            return GuidanceCommand(
                throttle=0.0,
                pitch_rad=0.5 * math.pi,
                thrust_dir=(erx, ery),
                dynamic_pressure_pa=float(q),
                solve_time_ms=elapsed_ms,
                mode="suicide_burn_touchdown",
                metadata={"altitude_m": h, "v_r": v_r, "v_t": v_t},
            )

        h_stop = self.stopping_altitude_m(state)
        if h <= h_stop * 1.05 or h <= 15.0:
            self._ignited = True

        # Thrust alignment: retrograde against velocity vector, blending toward vertical near ground
        speed = math.hypot(v_r, v_t)
        erx, ery, etx, ety = state.radial_tangential_basis()
        if v_down > 1.0 and speed > 1.0:
            # Desired thrust unit vector in (e_t, e_r): oppose velocity, keeping upward component positive
            anti_vt = -v_t / speed
            anti_vr = max(0.35, -v_r / speed)
            norm = math.hypot(anti_vt, anti_vr)
            u_t = anti_vt / norm
            u_r = anti_vr / norm
            if h < 20.0:
                blend = 1.0 - (h / 20.0)
                u_t *= 1.0 - 0.85 * blend
                u_r = math.sqrt(max(0.0, 1.0 - u_t * u_t))
            pitch = math.atan2(u_r, u_t)
        else:
            pitch = 0.5 * math.pi

        if not self._ignited and h > h_stop * 1.05:
            throttle = 0.0
            mode = "suicide_burn_coast"
        else:
            # Closed-loop velocity tracking toward target_touchdown_speed_ms at h=0
            a_net_nom = max(0.2, (max_accel - g_local) / self.safety_margin)
            v_des_down = self.target_touchdown_speed_ms + math.sqrt(2.0 * a_net_nom * max(0.0, h - self.cutoff_altitude_m))
            v_err = v_down - v_des_down
            # Required vertical acceleration to cancel descent + feedback gain
            a_req_up = g_local + max(0.0, (v_down * v_down - self.target_touchdown_speed_ms ** 2) / (2.0 * max(h, 0.5))) + 1.8 * v_err
            sin_p = max(0.35, math.sin(pitch))
            throttle = max(0.0, min(1.0, (a_req_up / sin_p) / max(1e-6, max_accel)))
            if v_r > 0.2 and h > 10.0:
                # Never boost upward away from landing pad
                throttle = 0.0
            mode = "suicide_burn_active"

        tx = etx * math.cos(pitch) + erx * math.sin(pitch)
        ty = ety * math.cos(pitch) + ery * math.sin(pitch)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return GuidanceCommand(
            throttle=float(throttle),
            pitch_rad=float(pitch),
            thrust_dir=(tx, ty),
            dynamic_pressure_pa=float(q),
            solve_time_ms=elapsed_ms,
            mode=mode,
            metadata={"altitude_m": h, "h_stop_m": h_stop, "v_r": v_r, "v_t": v_t},
        )


__all__ = [
    "G0_MS2",
    "CelestialBody",
    "EARTH",
    "MOON",
    "MARS",
    "OrbitalElements",
    "TransferPlan",
    "OberthPlan",
    "SynodicWindow",
    "vis_viva_speed",
    "circular_speed",
    "escape_speed",
    "orbital_elements_from_state",
    "orbital_elements_from_apsides",
    "hohmann_transfer",
    "bi_elliptic_transfer",
    "hohmann_vs_bielliptic_transfer",
    "hyperbolic_excess_and_oberth",
    "synodic_window",
    "VehicleState2D",
    "GuidanceCommand",
    "step_vehicle_rk4",
    "GravityTurnController",
    "PEGLiteMPCController",
    "AerobrakingThermalProfile",
    "aerobraking_thermal_profile",
    "SuicideBurnController",
]
