"""Space Race white-box astrodynamics, J2000 ephemeris, Lambert solver, and Friis comms.

All physical constants, orbital shell tables, spaceport launch geometry equations,
J2000 Keplerian propagation, 3D patched-conic Lambert/Oberth transfer mechanics,
and 3-tier Friis link/conjunction models match `/docs/physics` and
`/cookbooks/astrodynamics-workbench` verbatim.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple, Union

import numpy as np

# ---------------------------------------------------------------------------
# 1. Exact Physical Constants & Time Model (/docs/physics Section 1)
# ---------------------------------------------------------------------------

SIM_HOURS_PER_TICK: float = 8.64
SIM_DAYS_PER_TICK: float = 0.36
SIM_SECONDS_PER_TICK: float = 31_104.0  # 8.64 * 3600
STANDARD_MATCH_TICKS: int = 10_080

AU_KM: float = 149_597_870.7
LIGHT_SPEED_KMS: float = 299_792.458
G0_MS2: float = 9.80665

# Standard gravitational parameters in km^3 / s^2
MU_SUN: float = 1.32712440018e11
MU_EARTH: float = 398_600.4418
MU_MOON: float = 4_904.8695
MU_MARS: float = 42_828.37
MU_JUPITER: float = 126_686_534.0

# SI equivalents (m^3 / s^2)
MU_EARTH_M3_S2: float = 3.986004418e14
MU_MOON_M3_S2: float = 4.9048695e12
MU_MARS_M3_S2: float = 4.282837e13

# Earth sidereal rotation (/docs/physics: 360 deg / 23.93447 h, 129.6 deg/tick)
EARTH_SIDEREAL_PERIOD_HOURS: float = 23.93447
EARTH_SIDEREAL_ROTATION_DEG_PER_HOUR: float = 360.0 / EARTH_SIDEREAL_PERIOD_HOURS
EARTH_SIDEREAL_ROTATION_DEG_PER_TICK: float = 129.6
EARTH_EQ_ROT_VEL_MS: float = 465.1  # v_rot = 465.1 * cos(lat) * sin(az)

# Earth & major body radii (km)
EARTH_RADIUS_KM: float = 6_371.0
MOON_RADIUS_KM: float = 1_737.4
MARS_RADIUS_KM: float = 3_389.5
VENUS_RADIUS_KM: float = 6_051.8
MERCURY_RADIUS_KM: float = 2_439.7
CERES_RADIUS_KM: float = 469.7

# Transfer time-of-flight server bounds (/docs/physics Section 3)
TOF_MIN_HOURS: float = 1.0
TOF_MAX_HOURS: float = 200_000.0

# Friis & Ground-Station Pass constants (/docs/physics Section 5)
DEFAULT_DISH_MBPS: float = 150.0
GROUND_DISH_ROTATION_DEG_PER_TICK: float = 129.6
GROUND_DISH_VISIBILITY_HALF_CONE_DEG: float = 118.0
RELAY_BOOST_FACTOR: float = 1.35
LOW_RATE_BEACON_KBPS: float = 8.0
SOLAR_CONJUNCTION_HALF_ANGLE_DEG: float = 3.5
LUNAR_FARSIDE_COS_THRESHOLD: float = -0.05


@dataclass(frozen=True)
class OrbitalShell:
    """Earth orbital shell definition from /docs/physics Section 2."""

    node_id: str
    altitude_km: float
    semi_major_axis_km: float
    inclination_deg: float
    market_hub: bool

    @property
    def circular_speed_ms(self) -> float:
        return math.sqrt(MU_EARTH / self.semi_major_axis_km) * 1000.0


EARTH_ORBITAL_SHELLS: Dict[str, OrbitalShell] = {
    "leo_equatorial": OrbitalShell("leo_equatorial", 400.0, 6_778.0, 2.5, True),
    "leo_return": OrbitalShell("leo_return", 400.0, 6_778.0, 51.64, True),
    "leo_freeflyer": OrbitalShell("leo_freeflyer", 560.0, 6_938.0, 28.5, False),
    "sso_polar": OrbitalShell("sso_polar", 620.0, 6_998.0, 97.6, True),
    "meo_ring": OrbitalShell("meo_ring", 20_200.0, 26_578.0, 55.0, True),
    "geo_ring": OrbitalShell("geo_ring", 35_786.0, 42_164.0, 0.2, True),
}


@dataclass(frozen=True)
class PlanetaryBodyConstants:
    """Planetary body physical constants matching /docs/physics Planetary Constants Table."""

    body_id: str
    g0_ms2: float
    radius_km: float
    rot_vel_ms: float
    temp0_k: float
    rho0_kg_m3: float
    h_scale_m: float
    atm_top_km: float
    k_sg: float
    parking_alt_km: float
    min_safe_peri_km: float
    v_circ_ms: float
    mu_km3_s2: float

    @property
    def parking_radius_km(self) -> float:
        return self.radius_km + self.parking_alt_km


PLANETARY_BODIES: Dict[str, PlanetaryBodyConstants] = {
    "earth": PlanetaryBodyConstants(
        "earth", 9.80665, 6_371.0, 465.1, 288.0, 1.225, 8_400.0, 110.0, 1.7415e-4, 220.0, 145.0, 7_772.5, MU_EARTH
    ),
    "moon": PlanetaryBodyConstants(
        "moon", 1.625, 1_737.4, 4.62, 210.0, 0.0, 0.0, 0.0, 0.0, 100.0, 45.0, 1_634.0, MU_MOON
    ),
    "mars": PlanetaryBodyConstants(
        "mars", 3.721, 3_389.5, 241.2, 215.0, 0.020, 11_100.0, 115.0, 1.90e-4, 250.0, 150.0, 3_430.0, MU_MARS
    ),
    "venus": PlanetaryBodyConstants(
        "venus", 8.870, 6_051.8, 1.81, 310.0, 1.100, 14_500.0, 180.0, 1.90e-4, 300.0, 215.0, 7_152.0, 324_859.0
    ),
    "mercury": PlanetaryBodyConstants(
        "mercury", 3.700, 2_439.7, 3.03, 340.0, 0.0, 0.0, 0.0, 0.0, 150.0, 67.5, 2_917.0, 22_032.0
    ),
    "belt_ceres": PlanetaryBodyConstants(
        "belt_ceres", 0.284, 469.7, 92.6, 130.0, 0.0, 0.0, 0.0, 0.0, 50.0, 22.5, 347.0, 62.6284
    ),
    "belt_psyche": PlanetaryBodyConstants(
        "belt_psyche", 0.124, 111.0, 46.2, 130.0, 0.0, 0.0, 0.0, 0.0, 25.0, 11.25, 106.0, 1.528
    ),
    "jupiter_io": PlanetaryBodyConstants(
        "jupiter_io", 1.796, 1_821.6, 75.3, 110.0, 0.0, 0.0, 0.0, 0.0, 100.0, 45.0, 1_761.0, 5_959.9
    ),
    "jupiter_europa": PlanetaryBodyConstants(
        "jupiter_europa", 1.315, 1_560.8, 32.0, 102.0, 0.0, 0.0, 0.0, 0.0, 100.0, 45.0, 1_389.0, 3_202.7
    ),
    "jupiter_ganymede": PlanetaryBodyConstants(
        "jupiter_ganymede", 1.428, 2_634.1, 26.8, 110.0, 0.0, 0.0, 0.0, 0.0, 120.0, 54.0, 1_895.0, 9_887.8
    ),
    "jupiter_callisto": PlanetaryBodyConstants(
        "jupiter_callisto", 1.235, 2_410.3, 10.5, 108.0, 0.0, 0.0, 0.0, 0.0, 120.0, 54.0, 1_684.0, 7_179.3
    ),
}

MU_BY_BODY: Dict[str, float] = {
    "sun": MU_SUN,
    "earth": MU_EARTH,
    "moon": MU_MOON,
    "mars": MU_MARS,
    "jupiter": MU_JUPITER,
    **{k: v.mu_km3_s2 for k, v in PLANETARY_BODIES.items()},
}


# ---------------------------------------------------------------------------
# 2. Earth Spaceports & Launch Azimuth Corridor Solver (/docs/physics Sec. 2)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Spaceport:
    """Earth launch spaceport entry matching GET /v1/catalog .earth_spaceports[]."""

    id: str
    name: str
    region: str = ""
    archetype: str = ""
    lat_deg: float = 0.0
    lon_deg: float = 0.0
    elevation_m: float = 0.0
    min_azimuth_deg: float = 0.0
    max_azimuth_deg: float = 180.0
    manufacturing_cost_mult: float = 1.0
    propellant_cost_mult: float = 1.0
    base_clear_weather_prob: float = 0.8

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Spaceport":
        sp_id = str(data.get("id") or data.get("spaceport_id") or "")
        return cls(
            id=sp_id,
            name=str(data.get("name", sp_id)),
            region=str(data.get("region", "")),
            archetype=str(data.get("archetype", "")),
            lat_deg=float(data.get("lat_deg", 0.0)),
            lon_deg=float(data.get("lon_deg", 0.0)),
            elevation_m=float(data.get("elevation_m", 0.0)),
            min_azimuth_deg=float(data.get("min_azimuth_deg", 0.0)),
            max_azimuth_deg=float(data.get("max_azimuth_deg", 180.0)),
            manufacturing_cost_mult=float(data.get("manufacturing_cost_mult", 1.0)),
            propellant_cost_mult=float(data.get("propellant_cost_mult", 1.0)),
            base_clear_weather_prob=float(data.get("base_clear_weather_prob", 0.8)),
        )


def parse_spaceports_from_catalog(
    catalog: Union[Mapping[str, Any], Sequence[Mapping[str, Any]]],
) -> Dict[str, Spaceport]:
    """Parse Spaceport dataclasses keyed by spaceport id from GET /v1/catalog."""
    if isinstance(catalog, Mapping):
        raw_list = catalog.get("earth_spaceports")
        if raw_list is None:
            raw_list = catalog.get("spaceports")
        if raw_list is None:
            return {}
    else:
        raw_list = catalog

    result: Dict[str, Spaceport] = {}
    for entry in raw_list:
        if isinstance(entry, Spaceport):
            sp = entry
        elif isinstance(entry, Mapping):
            sp = Spaceport.from_dict(entry)
        else:
            raise TypeError(f"Expected Spaceport or Mapping, got {type(entry)!r}")
        if not sp.id:
            raise ValueError("Spaceport record missing non-empty 'id'")
        result[sp.id] = sp
    return result


@dataclass(frozen=True)
class LaunchAzimuthResult:
    """Result of Earth launch azimuth optimization within a spaceport corridor."""

    spaceport_id: str
    launch_azimuth_deg: float
    v_rot_ms: float
    achieved_inc_deg: float
    target_inc_deg: float
    inclination_error_deg: float
    dv_plane_ms: float
    effective_dv_cost_ms: float
    corridor_feasible: bool
    direct_ascent_feasible: bool
    min_azimuth_deg: float
    max_azimuth_deg: float
    exact_azimuth_candidates_deg: Tuple[float, ...] = ()


def _azimuth_in_corridor(az_deg: float, min_az: float, max_az: float, eps: float = 1e-9) -> bool:
    """Return True if az_deg lies inside [min_az, max_az] (supporting wrap-around corridors)."""
    if min_az <= max_az:
        return (min_az - eps) <= az_deg <= (max_az + eps)
    # Wrapped across 0/360 (e.g., min_az=330, max_az=40)
    az_mod = az_deg % 360.0
    return (az_mod >= (min_az % 360.0) - eps) or (az_mod <= (max_az % 360.0) + eps)


def _clamp_azimuth_to_corridor(az_deg: float, min_az: float, max_az: float) -> float:
    if min_az <= max_az:
        return max(min_az, min(max_az, az_deg))
    if _azimuth_in_corridor(az_deg, min_az, max_az):
        return az_deg % 360.0
    d_min = angular_diff_deg(az_deg, min_az)
    d_max = angular_diff_deg(az_deg, max_az)
    return min_az if d_min <= d_max else max_az


def compute_launch_azimuth(
    spaceport: Union[Spaceport, Mapping[str, Any]],
    target_inc_deg: float,
    *,
    target_v_orb_ms: float = 7_668.0,
    direct_inc_tol_deg: float = 0.5,
    max_plane_change_dv_ms: Optional[float] = None,
) -> LaunchAzimuthResult:
    """Compute exact optimal launch azimuth within spaceport corridor [min_az, max_az].

    Implements exact /docs/physics Section 2 geometry:
      v_rot = 465.1 * cos(lat) * sin(az)  (m/s)
      cos(inc_achieved) = cos(lat) * sin(az)
      dv_plane = 2 * v_orb * sin(|inc_achieved - inc_target| / 2)

    Minimizes effective_dv_cost_ms = dv_plane - v_rot over the legal range-safety
    corridor [min_azimuth_deg, max_azimuth_deg], evaluating exact analytical
    zero-plane-change roots, sin(az) extrema (90, 270 deg), corridor bounds, and
    a fine verification grid.
    """
    sp = spaceport if isinstance(spaceport, Spaceport) else Spaceport.from_dict(spaceport)
    if not (0.0 <= target_inc_deg <= 180.0):
        raise ValueError(f"target_inc_deg must be in [0, 180], got {target_inc_deg}")
    if target_v_orb_ms <= 0.0:
        raise ValueError(f"target_v_orb_ms must be > 0, got {target_v_orb_ms}")

    lat_rad = math.radians(sp.lat_deg)
    cos_lat = math.cos(lat_rad)
    min_az = float(sp.min_azimuth_deg)
    max_az = float(sp.max_azimuth_deg)

    # Analytical zero-plane-change candidates where cos(lat)*sin(az) == cos(target_inc)
    exact_roots: List[float] = []
    if cos_lat > 1e-12:
        sin_target = math.cos(math.radians(target_inc_deg)) / cos_lat
        if -1.0 <= sin_target <= 1.0:
            base = math.degrees(math.asin(max(-1.0, min(1.0, sin_target))))
            raw_roots = [base % 360.0, (180.0 - base) % 360.0]
            # Preserve unique roots sorted in [0, 360)
            for r in sorted(raw_roots):
                if not any(abs(r - prev) < 1e-9 for prev in exact_roots):
                    exact_roots.append(r)

    # Build candidate azimuth set strictly inside the corridor
    candidates: List[float] = [min_az, max_az]

    def _add_if_inside(angle_deg: float) -> None:
        # Check exact representation and +/- 360 shifts (handles corridors like [-15, 90] or [0, 360])
        for shift in (0.0, -360.0, 360.0):
            a = angle_deg + shift
            if _azimuth_in_corridor(a, min_az, max_az):
                candidates.append(_clamp_azimuth_to_corridor(a, min_az, max_az))

    for root in exact_roots:
        _add_if_inside(root)
    for extremum in (90.0, 270.0):
        _add_if_inside(extremum)

    # Fine 0.25-deg verification sweep across corridor (handles any non-monotonic edge cases)
    if min_az <= max_az:
        span = max_az - min_az
        steps = max(1, int(round(span * 4.0)))
        for i in range(steps + 1):
            candidates.append(min_az + span * (i / steps))
    else:
        span = (360.0 - (min_az % 360.0)) + (max_az % 360.0)
        steps = max(1, int(round(span * 4.0)))
        for i in range(steps + 1):
            candidates.append(((min_az % 360.0) + span * (i / steps)) % 360.0)

    def _eval(az_deg: float) -> Tuple[float, float, float, float, float]:
        sin_az = math.sin(math.radians(az_deg))
        cos_inc = max(-1.0, min(1.0, cos_lat * sin_az))
        inc_ach = math.degrees(math.acos(cos_inc))
        inc_err = abs(inc_ach - target_inc_deg)
        dv_plane = 2.0 * target_v_orb_ms * math.sin(math.radians(inc_err) * 0.5)
        v_rot = EARTH_EQ_ROT_VEL_MS * cos_lat * sin_az
        eff_cost = dv_plane - v_rot
        return eff_cost, inc_ach, inc_err, dv_plane, v_rot

    best_az = candidates[0]
    best_eval = _eval(best_az)
    for az in candidates[1:]:
        ev = _eval(az)
        # Prefer lower effective cost; tie-break toward smaller inclination error then smaller azimuth
        if (ev[0] < best_eval[0] - 1e-12) or (
            abs(ev[0] - best_eval[0]) <= 1e-12 and (ev[2] < best_eval[2] - 1e-12)
        ):
            best_az = az
            best_eval = ev

    eff_cost, inc_ach, inc_err, dv_plane, v_rot = best_eval
    direct_ok = inc_err <= direct_inc_tol_deg
    if max_plane_change_dv_ms is not None:
        corridor_ok = (dv_plane <= max_plane_change_dv_ms) and _azimuth_in_corridor(best_az, min_az, max_az)
    else:
        corridor_ok = direct_ok and _azimuth_in_corridor(best_az, min_az, max_az)

    return LaunchAzimuthResult(
        spaceport_id=sp.id,
        launch_azimuth_deg=float(best_az),
        v_rot_ms=float(v_rot),
        achieved_inc_deg=float(inc_ach),
        target_inc_deg=float(target_inc_deg),
        inclination_error_deg=float(inc_err),
        dv_plane_ms=float(dv_plane),
        effective_dv_cost_ms=float(eff_cost),
        corridor_feasible=bool(corridor_ok),
        direct_ascent_feasible=bool(direct_ok),
        min_azimuth_deg=min_az,
        max_azimuth_deg=max_az,
        exact_azimuth_candidates_deg=tuple(exact_roots),
    )


def evaluate_earth_azimuth(
    lat_deg: float,
    min_az_deg: float,
    max_az_deg: float,
    target_inc_deg: float,
    target_v_orb_ms: float = 7_668.0,
) -> Tuple[float, float, float]:
    """Convenience wrapper matching /cookbooks/astrodynamics-workbench signature.

    Returns (best_az_deg, v_rot_ms, dv_plane_ms).
    """
    sp = Spaceport(
        id="custom",
        name="custom",
        lat_deg=lat_deg,
        min_azimuth_deg=min_az_deg,
        max_azimuth_deg=max_az_deg,
    )
    res = compute_launch_azimuth(sp, target_inc_deg, target_v_orb_ms=target_v_orb_ms)
    return res.launch_azimuth_deg, res.v_rot_ms, res.dv_plane_ms


def rank_spaceports_for_inclination(
    spaceports: Union[Mapping[str, Spaceport], Sequence[Spaceport]],
    target_inc_deg: float,
    *,
    target_v_orb_ms: float = 7_668.0,
) -> List[LaunchAzimuthResult]:
    """Rank spaceports by lowest effective_dv_cost_ms = dv_plane - v_rot."""
    sp_iter = spaceports.values() if isinstance(spaceports, Mapping) else spaceports
    results = [
        compute_launch_azimuth(sp, target_inc_deg, target_v_orb_ms=target_v_orb_ms)
        for sp in sp_iter
    ]
    results.sort(key=lambda r: (not r.corridor_feasible, r.effective_dv_cost_ms, r.spaceport_id))
    return results


# ---------------------------------------------------------------------------
# 3. 3D J2000 Keplerian Ephemeris Propagation (/docs/physics Section 3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KeplerianElements:
    """Classical J2000 Keplerian orbital elements matching GET /v1/catalog .nodes[].orbital_elements."""

    semi_major_axis_km: float
    eccentricity: float
    inclination_deg: float
    lon_asc_node_deg: float
    arg_periapsis_deg: float
    mean_anomaly_epoch_deg: float
    orbital_period_hours: Optional[float] = None
    parent_body: str = "Sun"

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "KeplerianElements":
        elem = data.get("orbital_elements", data)
        if not isinstance(elem, Mapping):
            raise TypeError(f"orbital_elements must be a mapping, got {type(elem)!r}")
        period = elem.get("orbital_period_hours")
        parent = data.get("parent_body", elem.get("parent_body", "Sun"))
        return cls(
            semi_major_axis_km=float(elem["semi_major_axis_km"]),
            eccentricity=float(elem["eccentricity"]),
            inclination_deg=float(elem["inclination_deg"]),
            lon_asc_node_deg=float(elem["lon_asc_node_deg"]),
            arg_periapsis_deg=float(elem["arg_periapsis_deg"]),
            mean_anomaly_epoch_deg=float(elem["mean_anomaly_epoch_deg"]),
            orbital_period_hours=float(period) if period is not None else None,
            parent_body=str(parent),
        )

    def period_seconds(self, mu_km3_s2: float) -> float:
        if self.orbital_period_hours is not None and self.orbital_period_hours > 0.0:
            return self.orbital_period_hours * 3_600.0
        return 2.0 * math.pi * math.sqrt((self.semi_major_axis_km ** 3) / mu_km3_s2)


@dataclass(frozen=True)
class KeplerState:
    """3D J2000 Cartesian state vector (km, km/s) and anomalies."""

    r_km: np.ndarray
    v_kms: np.ndarray
    mean_anomaly_rad: float
    eccentric_anomaly_rad: float
    true_anomaly_rad: float
    epoch_s: float
    epoch_ticks: float
    mu_km3_s2: float

    @property
    def radius_km(self) -> float:
        return float(np.linalg.norm(self.r_km))

    @property
    def speed_kms(self) -> float:
        return float(np.linalg.norm(self.v_kms))

    @property
    def specific_energy_km2_s2(self) -> float:
        v2 = float(np.dot(self.v_kms, self.v_kms))
        r = self.radius_km
        return 0.5 * v2 - self.mu_km3_s2 / r

    @property
    def angular_momentum_km2_s(self) -> np.ndarray:
        return np.cross(self.r_km, self.v_kms)


def _as_kepler_elements(elements: Union[KeplerianElements, Mapping[str, Any]]) -> KeplerianElements:
    if isinstance(elements, KeplerianElements):
        return elements
    if isinstance(elements, Mapping):
        return KeplerianElements.from_dict(elements)
    raise TypeError(f"Expected KeplerianElements or Mapping, got {type(elements)!r}")


def solve_kepler_eccentric_anomaly(
    mean_anomaly_rad: Union[float, np.ndarray],
    ecc: float,
    *,
    tol: float = 1e-13,
    max_iter: int = 20,
) -> Union[float, np.ndarray]:
    """Solve Kepler's equation E - e * sin(E) = M for elliptical orbits (0 <= e < 1).

    Vectorized for NumPy arrays and fast scalar path using Halley's third-order method.
    """
    if not (0.0 <= ecc < 1.0):
        raise ValueError(f"Elliptical eccentricity must satisfy 0 <= e < 1, got {ecc}")

    if np.ndim(mean_anomaly_rad) == 0:
        m = math.remainder(float(mean_anomaly_rad), math.tau)
        if ecc == 0.0:
            return m
        e_anom = m if ecc < 0.8 else (math.pi if m >= 0.0 else -math.pi)
        for _ in range(max_iter):
            s = math.sin(e_anom)
            c = math.cos(e_anom)
            f = e_anom - ecc * s - m
            fp = 1.0 - ecc * c
            fpp = ecc * s
            # Halley's step
            denom = fp - 0.5 * f * fpp / fp
            delta = f / denom
            e_anom -= delta
            if abs(delta) < tol:
                break
        return e_anom

    m_arr = np.asarray(mean_anomaly_rad, dtype=np.float64)
    m_wrapped = (m_arr + np.pi) % (2.0 * np.pi) - np.pi
    if ecc == 0.0:
        return m_wrapped
    e_anom = np.where(ecc < 0.8, m_wrapped, np.where(m_wrapped >= 0.0, np.pi, -np.pi))
    for _ in range(max_iter):
        s = np.sin(e_anom)
        c = np.cos(e_anom)
        f = e_anom - ecc * s - m_wrapped
        fp = 1.0 - ecc * c
        fpp = ecc * s
        delta = f / (fp - 0.5 * f * fpp / fp)
        e_anom = e_anom - delta
        if np.max(np.abs(delta)) < tol:
            break
    return e_anom


def _pqw_basis_j2000(inc_deg: float, raan_deg: float, argp_deg: float) -> Tuple[np.ndarray, np.ndarray]:
    """Return unit perifocal basis vectors (P, Q) expressed in J2000 frame."""
    inc = math.radians(inc_deg)
    raan = math.radians(raan_deg)
    argp = math.radians(argp_deg)

    cO, sO = math.cos(raan), math.sin(raan)
    cw, sw = math.cos(argp), math.sin(argp)
    ci, si = math.cos(inc), math.sin(inc)

    p_vec = np.array(
        [cO * cw - sO * sw * ci, sO * cw + cO * sw * ci, sw * si],
        dtype=np.float64,
    )
    q_vec = np.array(
        [-cO * sw - sO * cw * ci, -sO * sw + cO * cw * ci, cw * si],
        dtype=np.float64,
    )
    return p_vec, q_vec


def propagate_kepler_j2000(
    elements: Union[KeplerianElements, Mapping[str, Any]],
    epoch_ticks_or_s: float,
    mu: float = MU_SUN,
    *,
    time_unit: Literal["ticks", "seconds", "hours"] = "ticks",
) -> KeplerState:
    """Propagate 3D J2000 Keplerian state (r_km, v_kms) matching /docs/physics Section 3.

    Args:
        elements: KeplerianElements or catalog orbital_elements dict.
        epoch_ticks_or_s: Time since epoch in units selected by `time_unit`
            (default: simulation ticks, where 1 tick = 8.64 h = 31,104 s).
        mu: Central body gravitational parameter in km^3/s^2.
        time_unit: "ticks" (default), "seconds", or "hours".
    """
    el = _as_kepler_elements(elements)
    a = el.semi_major_axis_km
    ecc = el.eccentricity
    if a <= 0.0:
        raise ValueError(f"semi_major_axis_km must be > 0, got {a}")
    if mu <= 0.0:
        raise ValueError(f"mu must be > 0, got {mu}")

    if time_unit == "ticks":
        t_ticks = float(epoch_ticks_or_s)
        t_hours = t_ticks * SIM_HOURS_PER_TICK
        t_s = t_ticks * SIM_SECONDS_PER_TICK
    elif time_unit == "seconds":
        t_s = float(epoch_ticks_or_s)
        t_hours = t_s / 3_600.0
        t_ticks = t_s / SIM_SECONDS_PER_TICK
    elif time_unit == "hours":
        t_hours = float(epoch_ticks_or_s)
        t_s = t_hours * 3_600.0
        t_ticks = t_hours / SIM_HOURS_PER_TICK
    else:
        raise ValueError(f"Unsupported time_unit: {time_unit!r}")

    period_s = el.period_seconds(mu)
    m0 = math.radians(el.mean_anomaly_epoch_deg)
    mean_anom = m0 + math.tau * (t_s / period_s)
    e_anom = float(solve_kepler_eccentric_anomaly(mean_anom, ecc))

    cos_e = math.cos(e_anom)
    sin_e = math.sin(e_anom)
    one_minus_e2_sqrt = math.sqrt(max(0.0, 1.0 - ecc * ecc))

    x_p = a * (cos_e - ecc)
    y_p = a * one_minus_e2_sqrt * sin_e

    r_mag = a * (1.0 - ecc * cos_e)
    v_scale = math.sqrt(mu * a) / r_mag
    vx_p = -v_scale * sin_e
    vy_p = v_scale * one_minus_e2_sqrt * cos_e

    p_vec, q_vec = _pqw_basis_j2000(el.inclination_deg, el.lon_asc_node_deg, el.arg_periapsis_deg)
    r_km = x_p * p_vec + y_p * q_vec
    v_kms = vx_p * p_vec + vy_p * q_vec

    nu = math.atan2(one_minus_e2_sqrt * sin_e, cos_e - ecc)
    return KeplerState(
        r_km=r_km,
        v_kms=v_kms,
        mean_anomaly_rad=math.remainder(mean_anom, math.tau),
        eccentric_anomaly_rad=e_anom,
        true_anomaly_rad=nu,
        epoch_s=t_s,
        epoch_ticks=t_ticks,
        mu_km3_s2=float(mu),
    )


def propagate_kepler_j2000_batch(
    elements: Union[KeplerianElements, Mapping[str, Any]],
    epochs: Union[Sequence[float], np.ndarray],
    mu: float = MU_SUN,
    *,
    time_unit: Literal["ticks", "seconds", "hours"] = "ticks",
) -> Tuple[np.ndarray, np.ndarray]:
    """Vectorized 3D J2000 Keplerian propagation over arbitrary-shape epoch array.

    Returns (r_km, v_kms), each with shape `(*epochs.shape, 3)`.
    """
    el = _as_kepler_elements(elements)
    a = el.semi_major_axis_km
    ecc = el.eccentricity
    ep = np.asarray(epochs, dtype=np.float64)

    if time_unit == "ticks":
        t_s = ep * SIM_SECONDS_PER_TICK
    elif time_unit == "seconds":
        t_s = ep
    elif time_unit == "hours":
        t_s = ep * 3_600.0
    else:
        raise ValueError(f"Unsupported time_unit: {time_unit!r}")

    period_s = el.period_seconds(mu)
    m0 = math.radians(el.mean_anomaly_epoch_deg)
    m_arr = m0 + (2.0 * np.pi) * (t_s / period_s)
    e_arr = np.asarray(solve_kepler_eccentric_anomaly(m_arr, ecc), dtype=np.float64)

    cos_e = np.cos(e_arr)
    sin_e = np.sin(e_arr)
    sqrt_1me2 = math.sqrt(max(0.0, 1.0 - ecc * ecc))

    x_p = a * (cos_e - ecc)
    y_p = a * sqrt_1me2 * sin_e

    r_mag = a * (1.0 - ecc * cos_e)
    v_scale = math.sqrt(mu * a) / r_mag
    vx_p = -v_scale * sin_e
    vy_p = v_scale * sqrt_1me2 * cos_e

    p_vec, q_vec = _pqw_basis_j2000(el.inclination_deg, el.lon_asc_node_deg, el.arg_periapsis_deg)
    r_km = x_p[..., None] * p_vec + y_p[..., None] * q_vec
    v_kms = vx_p[..., None] * p_vec + vy_p[..., None] * q_vec
    return r_km, v_kms


def _lagrange_collinear_ratio(mass_ratio: float, l_point: Literal["L1", "L2"]) -> float:
    """Solve exact collinear Lagrange distance ratio gamma = |r_L - r_2| / r_12 via Newton."""
    q = float(mass_ratio)
    g = (q / 3.0) ** (1.0 / 3.0)
    for _ in range(12):
        if l_point == "L1":
            # g^5 - (3 - q)g^4 + (3 - 2q)g^3 - q g^2 + 2q g - q = 0
            f = ((((g - (3.0 - q)) * g + (3.0 - 2.0 * q)) * g - q) * g + 2.0 * q) * g - q
            fp = (((5.0 * g - 4.0 * (3.0 - q)) * g + 3.0 * (3.0 - 2.0 * q)) * g - 2.0 * q) * g + 2.0 * q
        else:
            # g^5 + (3 - q)g^4 + (3 - 2q)g^3 - q g^2 - 2q g - q = 0
            f = ((((g + (3.0 - q)) * g + (3.0 - 2.0 * q)) * g - q) * g - 2.0 * q) * g - q
            fp = (((5.0 * g + 4.0 * (3.0 - q)) * g + 3.0 * (3.0 - 2.0 * q)) * g - 2.0 * q) * g - 2.0 * q
        dg = f / fp
        g -= dg
        if abs(dg) < 1e-14:
            break
    return g


def propagate_node_hierarchy_j2000(
    node_id: str,
    nodes_by_id: Mapping[str, Mapping[str, Any]],
    epoch_ticks_or_s: float,
    *,
    time_unit: Literal["ticks", "seconds", "hours"] = "ticks",
) -> Tuple[np.ndarray, np.ndarray]:
    """Resolve heliocentric 3D J2000 (r_km, v_kms) across hierarchical ParentBody frames.

    Supports Sun, Earth, Moon, Mars, Jupiter, EarthMoonL1/L2/L4/L5, and SunEarthL1/L2.
    """
    key = node_id
    low = key.lower()
    if low == "sun":
        return np.zeros(3, dtype=np.float64), np.zeros(3, dtype=np.float64)

    # Analytical Lagrange parent frames
    lagrange_map: Dict[str, Tuple[str, str, float, str]] = {
        "earthmoonl1": ("earth", "moon", MU_MOON / (MU_EARTH + MU_MOON), "L1"),
        "earthmoonl2": ("earth", "moon", MU_MOON / (MU_EARTH + MU_MOON), "L2"),
        "earthmoonl4": ("earth", "moon", MU_MOON / (MU_EARTH + MU_MOON), "L4"),
        "earthmoonl5": ("earth", "moon", MU_MOON / (MU_EARTH + MU_MOON), "L5"),
        "sunearthl1": ("sun", "earth", MU_EARTH / (MU_SUN + MU_EARTH), "L1"),
        "sunearthl2": ("sun", "earth", MU_EARTH / (MU_SUN + MU_EARTH), "L2"),
    }
    if low in lagrange_map and key not in nodes_by_id:
        primary_id, secondary_id, q_ratio, lp = lagrange_map[low]
        r_p, v_p = propagate_node_hierarchy_j2000(primary_id, nodes_by_id, epoch_ticks_or_s, time_unit=time_unit)
        r_s, v_s = propagate_node_hierarchy_j2000(secondary_id, nodes_by_id, epoch_ticks_or_s, time_unit=time_unit)
        dr = r_s - r_p
        dv = v_s - v_p
        if lp in ("L1", "L2"):
            gamma = _lagrange_collinear_ratio(q_ratio, lp)  # type: ignore[arg-type]
            scale = (1.0 - gamma) if lp == "L1" else (1.0 + gamma)
            return r_p + scale * dr, v_p + scale * dv
        # L4 (+60 deg) / L5 (-60 deg) in orbital plane defined by h = dr x dv
        h = np.cross(dr, dv)
        h_hat = h / max(1e-12, float(np.linalg.norm(h)))
        angle = math.radians(60.0 if lp == "L4" else -60.0)
        ca, sa = math.cos(angle), math.sin(angle)
        dr_rot = dr * ca + np.cross(h_hat, dr) * sa + h_hat * float(np.dot(h_hat, dr)) * (1.0 - ca)
        dv_rot = dv * ca + np.cross(h_hat, dv) * sa + h_hat * float(np.dot(h_hat, dv)) * (1.0 - ca)
        return r_p + dr_rot, v_p + dv_rot

    node = nodes_by_id.get(key) or nodes_by_id.get(low)
    if node is None:
        raise KeyError(f"Node {node_id!r} not found in catalog nodes")

    el = KeplerianElements.from_dict(node)
    parent = el.parent_body
    mu_parent = MU_BY_BODY.get(parent.lower(), MU_SUN)
    st = propagate_kepler_j2000(el, epoch_ticks_or_s, mu_parent, time_unit=time_unit)
    if parent.lower() == "sun":
        return st.r_km, st.v_kms
    r_parent, v_parent = propagate_node_hierarchy_j2000(parent, nodes_by_id, epoch_ticks_or_s, time_unit=time_unit)
    return r_parent + st.r_km, v_parent + st.v_kms


# ---------------------------------------------------------------------------
# 4. 3D Patched-Conic Lambert Solver (Izzo 2015) & Porkchop Sweep
# ---------------------------------------------------------------------------


def _hypergeometric_2f1_3_1_5half(z: np.ndarray, tol: float = 1e-14, max_terms: int = 80) -> np.ndarray:
    """Evaluate Gauss hypergeometric series 2F1(3, 1; 5/2; z) for Battin near-parabolic TOF."""
    z_arr = np.asarray(z, dtype=np.float64)
    term = np.ones_like(z_arr)
    total = np.ones_like(z_arr)
    for k in range(max_terms):
        # a=3, b=1, c=2.5 -> (3+k)*(1+k) / ((2.5+k)*(1+k)) = (3+k)/(2.5+k)
        term = term * ((3.0 + k) / (2.5 + k)) * z_arr
        total = total + term
        if np.max(np.abs(term)) < tol:
            break
    return total


def _izzo_tof_and_derivs(
    x: np.ndarray,
    lam: np.ndarray,
    lam2: np.ndarray,
    lam3: np.ndarray,
    lam5: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Compute dimensionless TOF T(x) and derivatives (dT, d2T, d3T) for 0-rev Izzo Lambert."""
    umx2 = 1.0 - x * x
    y = np.sqrt(np.maximum(1e-30, 1.0 - lam2 * umx2))
    near_parab = np.abs(x - 1.0) < 0.01

    T = np.empty_like(x)

    # Near-parabolic branch (Battin series, exact at x = 1)
    if np.any(near_parab):
        xp = x[near_parab]
        lp = lam[near_parab]
        yp = y[near_parab]
        eta = yp - lp * xp
        s1 = 0.5 * (1.0 - lp - xp * eta)
        q_val = (4.0 / 3.0) * _hypergeometric_2f1_3_1_5half(s1)
        T[near_parab] = 0.5 * (eta * eta * eta * q_val + 4.0 * lp * eta)

    # Elliptic branch (x < 1, away from parabola)
    ell = (~near_parab) & (x < 1.0)
    if np.any(ell):
        xe = x[ell]
        le = lam[ell]
        ye = y[ell]
        ue = umx2[ell]
        arg = np.clip(xe * ye + le * ue, -1.0, 1.0)
        psi = np.arccos(arg)
        T[ell] = ((psi / np.sqrt(ue)) - xe + le * ye) / ue

    # Hyperbolic branch (x > 1, away from parabola)
    hyp = (~near_parab) & (x > 1.0)
    if np.any(hyp):
        xh = x[hyp]
        lh = lam[hyp]
        yh = y[hyp]
        x2m1 = -umx2[hyp]
        arg = np.maximum(1.0, xh * yh - lh * x2m1)
        psi = np.arccosh(arg)
        T[hyp] = (xh - lh * yh - (psi / np.sqrt(x2m1))) / x2m1

    # Analytical derivatives away from singularity x == 1
    very_close_1 = np.abs(umx2) < 1e-5
    safe_umx2 = np.where(very_close_1, 1.0, umx2)
    dT = (3.0 * T * x - 2.0 + 2.0 * lam3 * x / y) / safe_umx2
    d2T = (3.0 * T + 5.0 * x * dT + 2.0 * (1.0 - lam2) * lam3 / (y * y * y)) / safe_umx2
    d3T = (7.0 * x * d2T + 8.0 * dT - 6.0 * (1.0 - lam2) * lam5 * x / (y ** 5)) / safe_umx2

    if np.any(very_close_1):
        # Exact limit at x = 1: dT = (2/5)(lam^5 - 1), d2T = (6/7)(1 - lam^7), d3T = (2/3)(lam^9 - 1)
        l2 = lam2[very_close_1]
        l5 = lam5[very_close_1]
        dT[very_close_1] = 0.4 * (l5 - 1.0)
        d2T[very_close_1] = (6.0 / 7.0) * (1.0 - l5 * l2)
        d3T[very_close_1] = (2.0 / 3.0) * (l5 * l2 * l2 - 1.0)

    return T, dT, d2T, d3T


def solve_lambert_3d_batch(
    r1_km: np.ndarray,
    r2_km: np.ndarray,
    tof_s: np.ndarray,
    mu_km3_s2: float,
    prograde: bool = True,
    *,
    tol: float = 1e-11,
    max_iter: int = 16,
) -> Tuple[np.ndarray, np.ndarray]:
    """Vectorized 3D 0-revolution Izzo (2015) Lambert solver.

    Args:
        r1_km: Shape `(..., 3)` departure positions (km).
        r2_km: Shape `(..., 3)` arrival positions (km).
        tof_s: Shape `(...)` positive time-of-flight values (s).
        mu_km3_s2: Central gravitational parameter (km^3/s^2).
        prograde: True for prograde transfer (h_z >= 0), False for retrograde.

    Returns:
        `(v1_kms, v2_kms)` arrays of shape `(..., 3)` in km/s.
    """
    r1_b, r2_b = np.broadcast_arrays(
        np.asarray(r1_km, dtype=np.float64),
        np.asarray(r2_km, dtype=np.float64),
    )
    tof_b = np.broadcast_to(np.asarray(tof_s, dtype=np.float64), r1_b.shape[:-1])
    orig_shape = r1_b.shape

    r1 = r1_b.reshape(-1, 3)
    r2 = r2_b.reshape(-1, 3)
    tof = tof_b.reshape(-1)

    if np.any(tof <= 0.0):
        raise ValueError("All tof_s values must be strictly positive")
    if mu_km3_s2 <= 0.0:
        raise ValueError(f"mu_km3_s2 must be > 0, got {mu_km3_s2}")

    r1_norm = np.linalg.norm(r1, axis=-1)
    r2_norm = np.linalg.norm(r2, axis=-1)
    c_vec = r2 - r1
    c = np.linalg.norm(c_vec, axis=-1)
    s = 0.5 * (r1_norm + r2_norm + c)

    ir1 = r1 / np.maximum(r1_norm[:, None], 1e-12)
    ir2 = r2 / np.maximum(r2_norm[:, None], 1e-12)
    ih_raw = np.cross(ir1, ir2)
    ih_norm = np.linalg.norm(ih_raw, axis=-1)

    # Handle collinear (0 or 180 deg) pairs by choosing an ecliptic-consistent normal
    collinear = ih_norm < 1e-12
    ih = np.empty_like(ih_raw)
    if np.any(~collinear):
        ih[~collinear] = ih_raw[~collinear] / ih_norm[~collinear, None]
    if np.any(collinear):
        ir1_col = ir1[collinear]
        ref = np.where(
            np.abs(ir1_col[:, 2:3]) > 0.9,
            np.array([[0.0, 1.0, 0.0]]),
            np.array([[0.0, 0.0, 1.0]]),
        )
        proj = ref - np.sum(ref * ir1_col, axis=-1, keepdims=True) * ir1_col
        proj_n = np.linalg.norm(proj, axis=-1, keepdims=True)
        ih_col = proj / np.maximum(proj_n, 1e-12)
        if not prograde:
            ih_col = -ih_col
        ih[collinear] = ih_col

    lam2 = np.maximum(0.0, 1.0 - c / np.maximum(s, 1e-12))
    lam = np.sqrt(lam2)

    # Select prograde vs retrograde transfer direction (Izzo convention)
    if prograde:
        flip = ih[:, 2] < 0.0
    else:
        flip = ih[:, 2] >= 0.0

    lam = np.where(flip, -lam, lam)
    ih_eff = np.where(flip[:, None], -ih, ih)
    it1 = np.cross(ih_eff, ir1)
    it2 = np.cross(ih_eff, ir2)

    lam2 = lam * lam
    lam3 = lam2 * lam
    lam5 = lam3 * lam2

    T_target = np.sqrt(2.0 * mu_km3_s2 / (s ** 3)) * tof
    T_0 = np.arccos(np.clip(lam, -1.0, 1.0)) + lam * np.sqrt(np.maximum(0.0, 1.0 - lam2))
    T_1 = (2.0 / 3.0) * (1.0 - lam3)

    # Izzo's analytical initial guess x0 in (-1, +inf)
    x = np.empty_like(T_target)
    ge_t0 = T_target >= T_0
    lt_t1 = T_target < T_1
    mid = (~ge_t0) & (~lt_t1)

    if np.any(ge_t0):
        x[ge_t0] = np.power(T_0[ge_t0] / T_target[ge_t0], 2.0 / 3.0) - 1.0
    if np.any(lt_t1):
        denom = T_target[lt_t1] * np.maximum(1e-12, 1.0 - lam5[lt_t1])
        x[lt_t1] = 2.5 * T_1[lt_t1] * (T_1[lt_t1] - T_target[lt_t1]) / denom + 1.0
    if np.any(mid):
        ratio_t10 = np.maximum(1e-12, T_1[mid] / np.maximum(T_0[mid], 1e-12))
        exp_mid = np.log2(ratio_t10)
        x[mid] = np.power(T_0[mid] / T_target[mid], exp_mid) - 1.0

    x = np.maximum(x, -1.0 + 1e-12)

    # Third-order Householder iterations with monotonic domain guard
    for _ in range(max_iter):
        T_cur, dT, d2T, d3T = _izzo_tof_and_derivs(x, lam, lam2, lam3, lam5)
        delta_T = T_cur - T_target
        if np.max(np.abs(delta_T)) < tol:
            break
        dT2 = dT * dT
        num = delta_T * (dT2 - 0.5 * delta_T * d2T)
        den = dT * (dT2 - delta_T * d2T) + (1.0 / 6.0) * d3T * (delta_T * delta_T)
        # Fallback to Newton if Householder denominator is ill-conditioned
        step = np.where(np.abs(den) > 1e-30, num / np.where(np.abs(den) > 1e-30, den, 1.0), delta_T / np.where(np.abs(dT) > 1e-30, dT, -1.0))
        x_new = x - step
        # Clamp strictly inside (-1, +inf)
        x_new = np.where(x_new <= -1.0, 0.5 * (x - 1.0), x_new)
        x = x_new

    # Guaranteed bisection safeguard for any stubborn edge element (e.g., extreme high-e / near-0 deg)
    T_chk, _, _, _ = _izzo_tof_and_derivs(x, lam, lam2, lam3, lam5)
    bad = np.abs(T_chk - T_target) > 1e-8
    if np.any(bad):
        bad_idx = np.flatnonzero(bad)
        for idx in bad_idx:
            li = np.array([lam[idx]])
            l2i = np.array([lam2[idx]])
            l3i = np.array([lam3[idx]])
            l5i = np.array([lam5[idx]])
            t_req = T_target[idx]
            lo = -1.0 + 1e-12
            hi = max(2.0, float(x[idx]) + 2.0)
            while _izzo_tof_and_derivs(np.array([hi]), li, l2i, l3i, l5i)[0][0] > t_req:
                hi *= 2.0
                if hi > 1e8:
                    break
            for _ in range(70):
                xm = 0.5 * (lo + hi)
                tm = _izzo_tof_and_derivs(np.array([xm]), li, l2i, l3i, l5i)[0][0]
                if tm > t_req:
                    lo = xm
                else:
                    hi = xm
                if hi - lo < 1e-13 * (1.0 + abs(xm)):
                    break
            x[idx] = 0.5 * (lo + hi)

    # Reconstruct terminal velocity vectors (Izzo 2015 Eq. 27-30)
    y = np.sqrt(np.maximum(0.0, 1.0 - lam2 * (1.0 - x * x)))
    gamma = np.sqrt(0.5 * mu_km3_s2 * s)
    safe_c = np.maximum(c, 1e-12)
    rho = (r1_norm - r2_norm) / safe_c
    sigma = np.sqrt(np.maximum(0.0, 1.0 - rho * rho))

    vr1 = gamma * ((lam * y - x) - rho * (lam * y + x)) / np.maximum(r1_norm, 1e-12)
    vr2 = -gamma * ((lam * y - x) + rho * (lam * y + x)) / np.maximum(r2_norm, 1e-12)
    vt = gamma * sigma * (y + lam * x)
    vt1 = vt / np.maximum(r1_norm, 1e-12)
    vt2 = vt / np.maximum(r2_norm, 1e-12)

    v1 = vr1[:, None] * ir1 + vt1[:, None] * it1
    v2 = vr2[:, None] * ir2 + vt2[:, None] * it2

    return v1.reshape(orig_shape), v2.reshape(orig_shape)


def solve_lambert_3d(
    r1_km: Sequence[float] | np.ndarray,
    r2_km: Sequence[float] | np.ndarray,
    tof_s: float,
    mu_km3_s2: float,
    prograde: bool = True,
    *,
    v1_body_kms: Optional[Sequence[float] | np.ndarray] = None,
    v2_body_kms: Optional[Sequence[float] | np.ndarray] = None,
) -> Tuple[np.ndarray, np.ndarray, float]:
    """3D patched-conic Lambert solver returning (v1_kms, v2_kms, dv_total_kms).

    When `v1_body_kms` and `v2_body_kms` are supplied, `dv_total_kms` equals
    `||v1_kms - v1_body_kms|| + ||v2_kms - v2_body_kms||` (sum of departure and
    arrival hyperbolic excess speeds). When omitted, `dv_total_kms` is computed
    against local circular orbits in the transfer plane (matching exact Hohmann
    delta-v for circular coplanar transfers).
    """
    r1 = np.asarray(r1_km, dtype=np.float64).reshape(3)
    r2 = np.asarray(r2_km, dtype=np.float64).reshape(3)
    tof = float(tof_s)
    v1, v2 = solve_lambert_3d_batch(r1, r2, np.asarray(tof, dtype=np.float64), float(mu_km3_s2), prograde=prograde)

    if v1_body_kms is not None and v2_body_kms is not None:
        vb1 = np.asarray(v1_body_kms, dtype=np.float64).reshape(3)
        vb2 = np.asarray(v2_body_kms, dtype=np.float64).reshape(3)
        dv1 = float(np.linalg.norm(v1 - vb1))
        dv2 = float(np.linalg.norm(v2 - vb2))
    else:
        # Reference local circular velocities in the transfer orbital plane
        h = np.cross(r1, v1)
        h_n = float(np.linalg.norm(h))
        if h_n > 1e-12:
            h_hat = h / h_n
        else:
            h_hat = np.array([0.0, 0.0, 1.0 if prograde else -1.0], dtype=np.float64)
        r1_n = float(np.linalg.norm(r1))
        r2_n = float(np.linalg.norm(r2))
        t1 = np.cross(h_hat, r1 / r1_n)
        t2 = np.cross(h_hat, r2 / r2_n)
        vc1 = math.sqrt(mu_km3_s2 / r1_n) * t1
        vc2 = math.sqrt(mu_km3_s2 / r2_n) * t2
        dv1 = float(np.linalg.norm(v1 - vc1))
        dv2 = float(np.linalg.norm(v2 - vc2))

    return v1, v2, float(dv1 + dv2)


def oberth_burn_dv_kms(
    v_inf_kms: Union[float, np.ndarray],
    r_parking_km: float,
    mu_body_km3_s2: float,
) -> Union[float, np.ndarray]:
    """Exact Oberth patched-conic burn from /docs/physics Section 3.

    dv_oberth = sqrt(v_inf^2 + v_esc^2) - v_circ
    where v_circ = sqrt(mu / r_p) and v_esc = sqrt(2) * v_circ.
    """
    if r_parking_km <= 0.0 or mu_body_km3_s2 <= 0.0:
        raise ValueError("r_parking_km and mu_body_km3_s2 must be > 0")
    v_circ = math.sqrt(mu_body_km3_s2 / r_parking_km)
    v_esc2 = 2.0 * mu_body_km3_s2 / r_parking_km
    if np.ndim(v_inf_kms) == 0:
        vi = float(v_inf_kms)
        return math.sqrt(vi * vi + v_esc2) - v_circ
    vi_arr = np.asarray(v_inf_kms, dtype=np.float64)
    return np.sqrt(vi_arr * vi_arr + v_esc2) - v_circ


def tsiolkovsky_dv_ms(isp_vac_s: float, m0: float, mf: float) -> float:
    """Tsiolkovsky rocket equation: dv = Isp_vac * 9.80665 * ln(m0 / mf) (m/s)."""
    if m0 <= 0.0 or mf <= 0.0 or m0 < mf:
        raise ValueError(f"Require m0 >= mf > 0, got m0={m0}, mf={mf}")
    return float(isp_vac_s * G0_MS2 * math.log(m0 / mf))


def tsiolkovsky_propellant_mass(m0: float, dv_ms: float, isp_vac_s: float) -> float:
    """Inverse Tsiolkovsky: m_prop = m0 * (1 - exp(-dv / (Isp_vac * 9.80665)))."""
    if m0 < 0.0 or dv_ms < 0.0 or isp_vac_s <= 0.0:
        raise ValueError("Require m0 >= 0, dv_ms >= 0, isp_vac_s > 0")
    return float(m0 * (1.0 - math.exp(-dv_ms / (isp_vac_s * G0_MS2))))


def sep_jet_power_thrust_kn(p_avail_kw: float, isp_s: float = 2_900.0) -> float:
    """Solar-Electric Propulsion (xenon_hall) jet-power thrust cap from /docs/physics.

    F_sep_kN = (2.0 * 0.65 * P_avail_kW) / (Isp_s * 9.80665)
    """
    if p_avail_kw < 0.0 or isp_s <= 0.0:
        raise ValueError("Require p_avail_kw >= 0 and isp_s > 0")
    return float((2.0 * 0.65 * p_avail_kw) / (isp_s * G0_MS2))


@dataclass(frozen=True)
class TransferPlan:
    """Explicit patched-conic transfer plan with launch_transit tof_hours and delta-v breakdown."""

    depart_tick: float
    arrive_tick: float
    depart_sim_hours: float
    tof_hours: float
    tof_s: float
    v_inf_depart_kms: float
    v_inf_arrive_kms: float
    c3_km2_s2: float
    dv_depart_kms: float
    dv_arrive_kms: float
    dv_total_kms: float
    dv_total_ms: float
    v1_transfer_kms: Tuple[float, float, float]
    v2_transfer_kms: Tuple[float, float, float]
    prograde: bool = True
    transfer_mode: str = "lambert"
    ranked_alternatives: Tuple["TransferPlan", ...] = ()


@dataclass(frozen=True)
class PorkchopResult:
    """Vectorized 2D porkchop plot sweep result and top ranked launch windows."""

    depart_ticks: np.ndarray
    tof_hours: np.ndarray
    v_inf_depart_kms: np.ndarray
    v_inf_arrive_kms: np.ndarray
    c3_km2_s2: np.ndarray
    dv_depart_kms: np.ndarray
    dv_arrive_kms: np.ndarray
    dv_total_kms: np.ndarray
    best_window: TransferPlan
    ranked_windows: Tuple[TransferPlan, ...]
    solve_time_ms: float


def compute_porkchop(
    depart_elements: Union[KeplerianElements, Mapping[str, Any]],
    arrive_elements: Union[KeplerianElements, Mapping[str, Any]],
    depart_ticks: Union[Sequence[float], np.ndarray],
    tof_hours_grid: Union[Sequence[float], np.ndarray],
    mu_central_km3_s2: float = MU_SUN,
    *,
    depart_mu_km3_s2: Optional[float] = None,
    depart_parking_r_km: Optional[float] = None,
    arrive_mu_km3_s2: Optional[float] = None,
    arrive_parking_r_km: Optional[float] = None,
    prograde: bool = True,
    top_k: int = 10,
    min_window_sep_ticks: float = 0.0,
) -> PorkchopResult:
    """Fast vectorized NumPy porkchop sweep over (depart_tick, tof_hours).

    Computes 3D J2000 states, solves all Lambert transfers in parallel, applies
    optional Oberth ejection/capture burns, and ranks the best launch windows.
    """
    t0 = time.perf_counter()
    dep_ticks = np.asarray(depart_ticks, dtype=np.float64).reshape(-1)
    tofs_h = np.asarray(tof_hours_grid, dtype=np.float64).reshape(-1)
    if dep_ticks.size == 0 or tofs_h.size == 0:
        raise ValueError("depart_ticks and tof_hours_grid must be non-empty")
    if np.any(tofs_h < TOF_MIN_HOURS) or np.any(tofs_h > TOF_MAX_HOURS):
        raise ValueError(f"tof_hours must lie within [{TOF_MIN_HOURS}, {TOF_MAX_HOURS}]")

    n_dep = dep_ticks.size
    n_tof = tofs_h.size

    # Departure states: shape (n_dep, 3) -> broadcast to (n_dep, n_tof, 3)
    r1_dep, v1_dep = propagate_kepler_j2000_batch(
        depart_elements, dep_ticks, mu_central_km3_s2, time_unit="ticks"
    )
    dep_hours_grid = dep_ticks[:, None] * SIM_HOURS_PER_TICK
    arr_hours_grid = dep_hours_grid + tofs_h[None, :]  # (n_dep, n_tof)

    # Arrival states: shape (n_dep, n_tof, 3)
    r2_arr, v2_arr = propagate_kepler_j2000_batch(
        arrive_elements, arr_hours_grid, mu_central_km3_s2, time_unit="hours"
    )

    r1_grid = np.broadcast_to(r1_dep[:, None, :], (n_dep, n_tof, 3))
    v1_body_grid = np.broadcast_to(v1_dep[:, None, :], (n_dep, n_tof, 3))
    tof_s_grid = np.broadcast_to(tofs_h[None, :] * 3_600.0, (n_dep, n_tof))

    v1_trans, v2_trans = solve_lambert_3d_batch(
        r1_grid, r2_arr, tof_s_grid, mu_central_km3_s2, prograde=prograde
    )

    v_inf_dep = np.linalg.norm(v1_trans - v1_body_grid, axis=-1)
    v_inf_arr = np.linalg.norm(v2_trans - v2_arr, axis=-1)
    c3 = v_inf_dep * v_inf_dep

    if depart_mu_km3_s2 is not None and depart_parking_r_km is not None:
        dv_dep = np.asarray(
            oberth_burn_dv_kms(v_inf_dep, depart_parking_r_km, depart_mu_km3_s2),
            dtype=np.float64,
        )
    else:
        dv_dep = v_inf_dep

    if arrive_mu_km3_s2 is not None and arrive_parking_r_km is not None:
        dv_arr = np.asarray(
            oberth_burn_dv_kms(v_inf_arr, arrive_parking_r_km, arrive_mu_km3_s2),
            dtype=np.float64,
        )
    else:
        dv_arr = v_inf_arr

    dv_tot = dv_dep + dv_arr

    flat_order = np.argsort(dv_tot.ravel())
    ranked: List[TransferPlan] = []
    limit = max(1, int(top_k))
    for flat_idx in flat_order:
        i = int(flat_idx // n_tof)
        j = int(flat_idx % n_tof)
        dtick = float(dep_ticks[i])
        if min_window_sep_ticks > 0.0 and any(
            abs(dtick - w.depart_tick) < min_window_sep_ticks for w in ranked
        ):
            continue
        th = float(tofs_h[j])
        dvt = float(dv_tot[i, j])
        ranked.append(
            TransferPlan(
                depart_tick=dtick,
                arrive_tick=dtick + th / SIM_HOURS_PER_TICK,
                depart_sim_hours=dtick * SIM_HOURS_PER_TICK,
                tof_hours=th,
                tof_s=th * 3_600.0,
                v_inf_depart_kms=float(v_inf_dep[i, j]),
                v_inf_arrive_kms=float(v_inf_arr[i, j]),
                c3_km2_s2=float(c3[i, j]),
                dv_depart_kms=float(dv_dep[i, j]),
                dv_arrive_kms=float(dv_arr[i, j]),
                dv_total_kms=dvt,
                dv_total_ms=dvt * 1_000.0,
                v1_transfer_kms=(
                    float(v1_trans[i, j, 0]),
                    float(v1_trans[i, j, 1]),
                    float(v1_trans[i, j, 2]),
                ),
                v2_transfer_kms=(
                    float(v2_trans[i, j, 0]),
                    float(v2_trans[i, j, 1]),
                    float(v2_trans[i, j, 2]),
                ),
                prograde=prograde,
                transfer_mode="lambert",
            )
        )
        if len(ranked) >= limit:
            break

    elapsed_ms = (time.perf_counter() - t0) * 1_000.0
    return PorkchopResult(
        depart_ticks=dep_ticks,
        tof_hours=tofs_h,
        v_inf_depart_kms=v_inf_dep,
        v_inf_arrive_kms=v_inf_arr,
        c3_km2_s2=c3,
        dv_depart_kms=dv_dep,
        dv_arrive_kms=dv_arr,
        dv_total_kms=dv_tot,
        best_window=ranked[0],
        ranked_windows=tuple(ranked),
        solve_time_ms=elapsed_ms,
    )


def compute_transfer_plan(
    depart_elements: Union[KeplerianElements, Mapping[str, Any]],
    arrive_elements: Union[KeplerianElements, Mapping[str, Any]],
    depart_tick: float,
    tof_hours: Optional[float] = None,
    *,
    mu_central_km3_s2: float = MU_SUN,
    depart_mu_km3_s2: Optional[float] = None,
    depart_parking_r_km: Optional[float] = None,
    arrive_mu_km3_s2: Optional[float] = None,
    arrive_parking_r_km: Optional[float] = None,
    prograde: bool = True,
    window_ticks: float = 0.0,
    n_depart_samples: int = 25,
    tof_min_hours: Optional[float] = None,
    tof_max_hours: Optional[float] = None,
    n_tof_samples: int = 41,
    transfer_mode: str = "lambert",
    top_k: int = 5,
) -> TransferPlan:
    """Compute an explicit patched-conic TransferPlan with tof_hours & ranked windows.

    - If `tof_hours` is provided and `window_ticks <= 0`: evaluates that exact
      `(depart_tick, tof_hours)` Lambert transfer.
    - Otherwise sweeps a porkchop grid (auto-sizing the Hohmann-centered TOF
      bracket if `tof_min_hours`/`tof_max_hours` are omitted) and returns the
      optimal `TransferPlan` with `ranked_alternatives`.
    """
    el_dep = _as_kepler_elements(depart_elements)
    el_arr = _as_kepler_elements(arrive_elements)

    if tof_hours is not None and window_ticks <= 0.0:
        th = float(tof_hours)
        if not (TOF_MIN_HOURS <= th <= TOF_MAX_HOURS):
            raise ValueError(f"tof_hours={th} out of server range [{TOF_MIN_HOURS}, {TOF_MAX_HOURS}]")
        pork = compute_porkchop(
            el_dep,
            el_arr,
            depart_ticks=[float(depart_tick)],
            tof_hours_grid=[th],
            mu_central_km3_s2=mu_central_km3_s2,
            depart_mu_km3_s2=depart_mu_km3_s2,
            depart_parking_r_km=depart_parking_r_km,
            arrive_mu_km3_s2=arrive_mu_km3_s2,
            arrive_parking_r_km=arrive_parking_r_km,
            prograde=prograde,
            top_k=1,
        )
        w = pork.best_window
        return TransferPlan(
            depart_tick=w.depart_tick,
            arrive_tick=w.arrive_tick,
            depart_sim_hours=w.depart_sim_hours,
            tof_hours=w.tof_hours,
            tof_s=w.tof_s,
            v_inf_depart_kms=w.v_inf_depart_kms,
            v_inf_arrive_kms=w.v_inf_arrive_kms,
            c3_km2_s2=w.c3_km2_s2,
            dv_depart_kms=w.dv_depart_kms,
            dv_arrive_kms=w.dv_arrive_kms,
            dv_total_kms=w.dv_total_kms,
            dv_total_ms=w.dv_total_ms,
            v1_transfer_kms=w.v1_transfer_kms,
            v2_transfer_kms=w.v2_transfer_kms,
            prograde=w.prograde,
            transfer_mode=transfer_mode,
            ranked_alternatives=(),
        )

    # Auto-bracket TOF around analytical Hohmann transfer time when omitted
    a_trans = 0.5 * (el_dep.semi_major_axis_km + el_arr.semi_major_axis_km)
    t_hohmann_hours = math.pi * math.sqrt((a_trans ** 3) / mu_central_km3_s2) / 3_600.0
    if tof_hours is not None:
        tof_grid = np.array([float(tof_hours)], dtype=np.float64)
    else:
        lo_h = tof_min_hours if tof_min_hours is not None else max(TOF_MIN_HOURS, 0.45 * t_hohmann_hours)
        hi_h = tof_max_hours if tof_max_hours is not None else min(TOF_MAX_HOURS, 1.65 * t_hohmann_hours)
        if transfer_mode == "fast_burn":
            hi_h = min(hi_h, max(lo_h + 1.0, 0.95 * t_hohmann_hours))
        elif transfer_mode == "low_energy":
            lo_h = max(lo_h, min(hi_h - 1.0, 0.85 * t_hohmann_hours))
        tof_grid = np.linspace(lo_h, hi_h, max(2, int(n_tof_samples)), dtype=np.float64)

    if window_ticks > 0.0:
        dep_grid = np.linspace(
            float(depart_tick),
            float(depart_tick) + float(window_ticks),
            max(2, int(n_depart_samples)),
            dtype=np.float64,
        )
    else:
        dep_grid = np.array([float(depart_tick)], dtype=np.float64)

    pork = compute_porkchop(
        el_dep,
        el_arr,
        depart_ticks=dep_grid,
        tof_hours_grid=tof_grid,
        mu_central_km3_s2=mu_central_km3_s2,
        depart_mu_km3_s2=depart_mu_km3_s2,
        depart_parking_r_km=depart_parking_r_km,
        arrive_mu_km3_s2=arrive_mu_km3_s2,
        arrive_parking_r_km=arrive_parking_r_km,
        prograde=prograde,
        top_k=max(1, int(top_k)),
    )
    best = pork.best_window
    return TransferPlan(
        depart_tick=best.depart_tick,
        arrive_tick=best.arrive_tick,
        depart_sim_hours=best.depart_sim_hours,
        tof_hours=best.tof_hours,
        tof_s=best.tof_s,
        v_inf_depart_kms=best.v_inf_depart_kms,
        v_inf_arrive_kms=best.v_inf_arrive_kms,
        c3_km2_s2=best.c3_km2_s2,
        dv_depart_kms=best.dv_depart_kms,
        dv_arrive_kms=best.dv_arrive_kms,
        dv_total_kms=best.dv_total_kms,
        dv_total_ms=best.dv_total_ms,
        v1_transfer_kms=best.v1_transfer_kms,
        v2_transfer_kms=best.v2_transfer_kms,
        prograde=best.prograde,
        transfer_mode=transfer_mode,
        ranked_alternatives=pork.ranked_windows,
    )


# ---------------------------------------------------------------------------
# 5. Friis Link Budget, Light-Time Delay & Solar Conjunction (/docs/physics Sec. 5)
# ---------------------------------------------------------------------------


def angular_diff_deg(a_deg: float, b_deg: float) -> float:
    """Shortest unsigned angular difference in [0, 180] degrees."""
    return abs((float(a_deg) - float(b_deg) + 180.0) % 360.0 - 180.0)


def dish_in_pass_cone(
    dish_lon_deg: float,
    tick: float,
    target_ecliptic_lon_deg: float,
    *,
    half_cone_deg: float = GROUND_DISH_VISIBILITY_HALF_CONE_DEG,
) -> Tuple[bool, float]:
    """Return (visible, separation_deg) for a rotating Earth ground dish at `tick`.

    Exact /docs/physics rule:
      angular_diff(lon_deg + 129.6 * tick, target_ecliptic_lon_deg) <= 118 deg.
    """
    current_lon = float(dish_lon_deg) + GROUND_DISH_ROTATION_DEG_PER_TICK * float(tick)
    sep = angular_diff_deg(current_lon, float(target_ecliptic_lon_deg))
    return sep <= half_cone_deg + 1e-12, sep


def next_high_gain_pass_tick(
    dish_lons_deg: Sequence[float],
    current_tick: int,
    target_ecliptic_lon_deg: float,
    *,
    max_lookahead_ticks: int = 32,
) -> Optional[int]:
    """Find the earliest tick >= current_tick where any owned dish sees the target."""
    if not dish_lons_deg:
        return None
    for dt in range(max_lookahead_ticks + 1):
        tk = int(current_tick) + dt
        for lon in dish_lons_deg:
            vis, _ = dish_in_pass_cone(lon, tk, target_ecliptic_lon_deg)
            if vis:
                return tk
    return None


def compute_solar_conjunction(
    r_earth_sun_km: Sequence[float] | np.ndarray,
    r_target_sun_km: Sequence[float] | np.ndarray,
    *,
    has_non_collinear_relay: bool = False,
    threshold_deg: float = SOLAR_CONJUNCTION_HALF_ANGLE_DEG,
) -> Tuple[bool, float]:
    """Check 3.5 deg solar conjunction blackout from heliocentric Earth & Target vectors.

    Returns `(blackout, sep_angle_deg)` where `sep_angle_deg` is the Sun-Earth-Target
    (SEP) angle. Targets inside the Earth-Moon neighborhood (`r_target_earth <= 0.02 AU`)
    are never solar-conjunction occluded because the line-of-sight does not cross the Sun.
    """
    re = np.asarray(r_earth_sun_km, dtype=np.float64).reshape(3)
    rt = np.asarray(r_target_sun_km, dtype=np.float64).reshape(3)
    v_es = -re  # Earth -> Sun
    v_et = rt - re  # Earth -> Target
    d_es = float(np.linalg.norm(v_es))
    d_et = float(np.linalg.norm(v_et))
    if d_es <= 1e-9 or d_et <= 1e-9:
        return False, 180.0

    cos_sep = float(np.clip(np.dot(v_es, v_et) / (d_es * d_et), -1.0, 1.0))
    sep_deg = math.degrees(math.acos(cos_sep))
    r_au = d_et / AU_KM
    # Occluded when Sun-Earth-Target <= 3.5 deg for deep-space link without non-collinear relay
    blackout = (sep_deg <= threshold_deg) and (r_au > 0.02) and (not has_non_collinear_relay)
    return blackout, sep_deg


def is_lunar_farside_occluded(
    lat_deg: float,
    lon_deg: float,
    *,
    node_id: str = "",
    has_lunar_relay: bool = False,
) -> bool:
    """Exact /docs/physics lunar far-side occlusion test.

    Occluded iff (cos(lat)*cos(lon) < -0.05 or node_id == 'farside_relay')
    without a lunar/L2/L4 relay.
    """
    if has_lunar_relay:
        return False
    if node_id == "farside_relay":
        return True
    return (math.cos(math.radians(lat_deg)) * math.cos(math.radians(lon_deg))) < LUNAR_FARSIDE_COS_THRESHOLD


@dataclass(frozen=True)
class LinkBudgetResult:
    """3-Tier Ground-Station Pass & Friis 1/r^2 link evaluation matching /docs/physics."""

    link_tier: Literal["high_gain_pass", "low_rate_beacon", "occluded_blackout"]
    range_km: float
    range_au: float
    one_way_light_time_s: float
    round_trip_light_time_s: float
    round_trip_lag_ticks: int
    pass_bandwidth_kbps: float
    high_gain_capacity_kbps: float
    relay_boosted: bool
    dish_visible: bool
    solar_conjunction_blackout: bool
    lunar_farside_blackout: bool
    sep_angle_deg: Optional[float]
    occlusion_reason: Optional[str]


def compute_link_budget(
    range_km: Optional[float] = None,
    *,
    r_au: Optional[float] = None,
    dish_mbps: float = DEFAULT_DISH_MBPS,
    relay_boosted: bool = False,
    dish_lons_deg: Optional[Sequence[float]] = None,
    tick: float = 0.0,
    target_ecliptic_lon_deg: Optional[float] = None,
    r_earth_sun_km: Optional[Sequence[float] | np.ndarray] = None,
    r_target_sun_km: Optional[Sequence[float] | np.ndarray] = None,
    solar_sep_angle_deg: Optional[float] = None,
    has_non_collinear_relay: bool = False,
    is_lunar_surface: bool = False,
    surface_lat_deg: float = 0.0,
    surface_lon_deg: float = 0.0,
    node_id: str = "",
    has_lunar_relay: bool = False,
) -> LinkBudgetResult:
    """Evaluate exact Space Race Friis link budget, light-time lag, and occlusion tier.

    Matches /docs/physics Section 5 verbatim:
      BW_raw = (max(25.0, dish_mbps) * 1000.0) / (max(0.015, r_AU)^2 * 400.0)
      pass_bandwidth_kbps = clamp(BW_raw * (1.35 if relay_boosted else 1.0), floor_kbps, 500000)
      floor_kbps = 25000 for r_AU <= 0.02, 80 deep space
      round_trip_lag_ticks = ceil(2 * light_time_s / 31104)
    """
    solar_blackout = False
    sep_deg = solar_sep_angle_deg

    if r_earth_sun_km is not None and r_target_sun_km is not None:
        re = np.asarray(r_earth_sun_km, dtype=np.float64).reshape(3)
        rt = np.asarray(r_target_sun_km, dtype=np.float64).reshape(3)
        dist_km = float(np.linalg.norm(rt - re))
        if range_km is None and r_au is None:
            range_km = dist_km
        solar_blackout, sep_deg = compute_solar_conjunction(
            re, rt, has_non_collinear_relay=has_non_collinear_relay
        )

    if range_km is None and r_au is None:
        raise ValueError("Provide range_km, r_au, or (r_earth_sun_km, r_target_sun_km)")
    if range_km is None:
        assert r_au is not None
        range_km_val = max(0.0, float(r_au) * AU_KM)
        r_au_val = max(0.0, float(r_au))
    else:
        range_km_val = max(0.0, float(range_km))
        r_au_val = range_km_val / AU_KM

    if sep_deg is not None and r_earth_sun_km is None:
        solar_blackout = (
            (sep_deg <= SOLAR_CONJUNCTION_HALF_ANGLE_DEG)
            and (r_au_val > 0.02)
            and (not has_non_collinear_relay)
        )

    lunar_blackout = False
    if is_lunar_surface or node_id == "farside_relay":
        lunar_blackout = is_lunar_farside_occluded(
            surface_lat_deg, surface_lon_deg, node_id=node_id, has_lunar_relay=has_lunar_relay
        )

    one_way_s = range_km_val / LIGHT_SPEED_KMS
    rtt_s = 2.0 * one_way_s
    lag_ticks = int(math.ceil(rtt_s / SIM_SECONDS_PER_TICK)) if rtt_s > 0.0 else 0

    floor_kbps = 25_000.0 if r_au_val <= 0.02 else 80.0
    bw_raw = (max(25.0, float(dish_mbps)) * 1_000.0) / ((max(0.015, r_au_val) ** 2) * 400.0)
    bw_boosted = bw_raw * (RELAY_BOOST_FACTOR if relay_boosted else 1.0)
    high_gain_kbps = min(500_000.0, max(floor_kbps, bw_boosted))

    # Ground-station pass cone check
    if dish_lons_deg is not None and target_ecliptic_lon_deg is not None:
        dish_visible = any(
            dish_in_pass_cone(lon, tick, target_ecliptic_lon_deg)[0]
            for lon in dish_lons_deg
        )
    else:
        dish_visible = True

    occlusion_reason: Optional[str] = None
    if lunar_blackout:
        tier: Literal["high_gain_pass", "low_rate_beacon", "occluded_blackout"] = "occluded_blackout"
        eff_bw = 0.0
        occlusion_reason = "lunar_farside"
    elif solar_blackout:
        tier = "occluded_blackout"
        eff_bw = 0.0
        occlusion_reason = "solar_conjunction"
    elif dish_visible:
        tier = "high_gain_pass"
        eff_bw = high_gain_kbps
    else:
        tier = "low_rate_beacon"
        eff_bw = LOW_RATE_BEACON_KBPS

    return LinkBudgetResult(
        link_tier=tier,
        range_km=range_km_val,
        range_au=r_au_val,
        one_way_light_time_s=one_way_s,
        round_trip_light_time_s=rtt_s,
        round_trip_lag_ticks=lag_ticks,
        pass_bandwidth_kbps=float(eff_bw),
        high_gain_capacity_kbps=float(high_gain_kbps),
        relay_boosted=bool(relay_boosted),
        dish_visible=bool(dish_visible),
        solar_conjunction_blackout=bool(solar_blackout),
        lunar_farside_blackout=bool(lunar_blackout),
        sep_angle_deg=float(sep_deg) if sep_deg is not None else None,
        occlusion_reason=occlusion_reason,
    )


__all__ = [
    # Constants
    "SIM_HOURS_PER_TICK",
    "SIM_DAYS_PER_TICK",
    "SIM_SECONDS_PER_TICK",
    "STANDARD_MATCH_TICKS",
    "AU_KM",
    "LIGHT_SPEED_KMS",
    "G0_MS2",
    "MU_SUN",
    "MU_EARTH",
    "MU_MOON",
    "MU_MARS",
    "MU_JUPITER",
    "MU_EARTH_M3_S2",
    "MU_MOON_M3_S2",
    "MU_MARS_M3_S2",
    "EARTH_SIDEREAL_PERIOD_HOURS",
    "EARTH_SIDEREAL_ROTATION_DEG_PER_HOUR",
    "EARTH_SIDEREAL_ROTATION_DEG_PER_TICK",
    "EARTH_EQ_ROT_VEL_MS",
    "EARTH_RADIUS_KM",
    "MOON_RADIUS_KM",
    "MARS_RADIUS_KM",
    "VENUS_RADIUS_KM",
    "MERCURY_RADIUS_KM",
    "CERES_RADIUS_KM",
    "TOF_MIN_HOURS",
    "TOF_MAX_HOURS",
    "DEFAULT_DISH_MBPS",
    "GROUND_DISH_ROTATION_DEG_PER_TICK",
    "GROUND_DISH_VISIBILITY_HALF_CONE_DEG",
    "RELAY_BOOST_FACTOR",
    "LOW_RATE_BEACON_KBPS",
    "SOLAR_CONJUNCTION_HALF_ANGLE_DEG",
    "LUNAR_FARSIDE_COS_THRESHOLD",
    # Tables
    "OrbitalShell",
    "EARTH_ORBITAL_SHELLS",
    "PlanetaryBodyConstants",
    "PLANETARY_BODIES",
    "MU_BY_BODY",
    # Spaceports & Azimuth
    "Spaceport",
    "parse_spaceports_from_catalog",
    "LaunchAzimuthResult",
    "compute_launch_azimuth",
    "evaluate_earth_azimuth",
    "rank_spaceports_for_inclination",
    # Kepler J2000
    "KeplerianElements",
    "KeplerState",
    "solve_kepler_eccentric_anomaly",
    "propagate_kepler_j2000",
    "propagate_kepler_j2000_batch",
    "propagate_node_hierarchy_j2000",
    # Lambert, Oberth, Porkchop, Transfers
    "solve_lambert_3d_batch",
    "solve_lambert_3d",
    "oberth_burn_dv_kms",
    "tsiolkovsky_dv_ms",
    "tsiolkovsky_propellant_mass",
    "sep_jet_power_thrust_kn",
    "TransferPlan",
    "PorkchopResult",
    "compute_porkchop",
    "compute_transfer_plan",
    # Comms / Friis
    "angular_diff_deg",
    "dish_in_pass_cone",
    "next_high_gain_pass_tick",
    "compute_solar_conjunction",
    "is_lunar_farside_occluded",
    "LinkBudgetResult",
    "compute_link_budget",
]
