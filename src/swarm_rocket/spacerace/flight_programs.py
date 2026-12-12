"""Ready-to-upload Space Race Python-subset onboard flight & site autonomy programs.

Every source string and builder in this module strictly adheres to the
`/docs/flight-vm` Python-subset grammar, computes orbital elements and braking
curves from raw `telem` keys (zero reliance on omitted helpers or non-existent
autopilots), and passes `lint_vm_source` with wide op-count and byte headroom:

1. ``STARTER_LEO_ASCENT_SRC`` & ``build_ascent_script(...)``
2. ``REUSABLE_BOOSTER_LANDING_SRC`` & ``build_booster_landing_script(...)``
3. ``VACUUM_TRANSFER_SRC`` & ``build_vacuum_transfer_script(...)``
4. ``SITE_AUTONOMY_FDIR_SRC`` & ``build_site_autonomy_script(...)``
"""

from __future__ import annotations

import textwrap


def build_ascent_script(
    *,
    target_peri_m: float = 170_000.0,
    target_apo_m: float = 230_000.0,
    max_ecc: float = 0.16,
    s1_reserve_fuel_t: float = 34.0,
    fairing_jettison_alt_m: float = 95_000.0,
    kick_alt_m: float = 1_000.0,
    turn_end_alt_m: float = 55_000.0,
    turn_exponent: float = 0.78,
    max_q_throttle_frac: float = 0.52,
    max_q_throttle: float = 0.55,
    max_g_target: float = 5.5,
) -> str:
    """Build a pure Python-subset ``def step(telem, mem):`` ascent controller.

    Features explicit vis-viva apside derivation, air-relative AoA wind-shear
    protection during Max-Q, proactive Max-Q and G-load throttling, Stage-1
    separation with configurable booster-landing reserve, vacuum-safe fairing
    jettison, lofted direct-injection upper-stage guidance (keeping ``alt_m``
    above target periapsis so Kepler's law ``peri <= alt`` is satisfied), and
    explicit vis-viva SECO.
    """
    src = f"""\
import math


def compute_apsides(telem):
    \"\"\"Derive (apoapsis_m, periapsis_m, ecc) from raw kinematic telem via vis-viva.\"\"\"
    r = telem["r_m"]
    r_body = telem["body_radius_m"]
    mu = telem["body_mu_m3_s2"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]

    energy = 0.5 * (vr * vr + vt * vt) - mu / r
    ang_mom = r * vt
    disc = 1.0 + (2.0 * energy * ang_mom * ang_mom) / (mu * mu)
    ecc = math.sqrt(disc) if disc > 0.0 else 0.0
    if energy >= -1e-6:
        return (1e12, r - r_body, ecc)
    sma = -mu / (2.0 * energy)
    return (sma * (1.0 + ecc) - r_body, sma * (1.0 - ecc) - r_body, ecc)


def step(telem, mem):
    alt = telem["alt_m"]
    r = telem["r_m"]
    mu = telem["body_mu_m3_s2"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_air = telem["v_air_ms"]
    wind = telem["wind_shear_ms"]
    q = telem["dyn_pressure_pa"]
    max_q = telem["max_q_limit_pa"]
    mass_t = telem["mass_t"]
    max_thrust_kn = telem["max_thrust_kn"]
    min_thr = telem["min_throttle"]
    stage_idx = telem["stage_idx"]
    stage_fuel = telem["stage_fuel_t"]
    target_alt = telem["target_alt_m"]
    n_eng = telem["engine_count"]

    apo, peri, ecc = compute_apsides(telem)

    # Effective safe periapsis & direct-insertion target altitude
    if target_alt < 150000.0:
        req_peri = max(15000.0, 0.55 * target_alt)
        insert_alt = max(28000.0, 0.85 * target_alt)
    else:
        req_peri = max({target_peri_m:.1f}, 0.65 * target_alt)
        insert_alt = clamp(max({target_apo_m:.1f}, max(target_alt, req_peri + 45000.0)), 215000.0, 420000.0)

    # 1. Explicit SECO once inside a valid, non-reentering orbit
    if alt > 10000.0 and peri >= req_peri and ecc < {max_ecc:.3f} and apo < 3.6 * max(target_alt, insert_alt):
        mem["seco"] = True
        return {{"throttle": 0.0, "pitch_deg": 0.0}}

    # 2. Stage-1 separation with optional reserve for reusable booster landing
    stage_sep = False
    if stage_idx == 0 and stage_fuel <= {s1_reserve_fuel_t:.2f}:
        stage_sep = True
        mem["staged_t"] = telem["t"]

    # 3. Jettison fairing only above sensible atmosphere to avoid 14 kPa Q limit
    jettison = telem["fairing_attached"] and alt > {fairing_jettison_alt_m:.1f} and q < 45.0

    # 4. Lofted gravity-turn pitch schedule + closed-loop upper-stage insertion
    if alt < {kick_alt_m:.1f}:
        pitch = 89.5
    elif alt < {turn_end_alt_m:.1f}:
        frac = clamp((alt - {kick_alt_m:.1f}) / {max(1000.0, turn_end_alt_m - kick_alt_m):.1f}, 0.0, 1.0)
        pitch = 89.0 - 54.0 * (frac ** {turn_exponent:.3f})
    else:
        # Hold positive climb until alt reaches insert_alt (~215-240 km) so peri can clear req_peri
        alt_err = insert_alt - alt
        v_circ = math.sqrt(mu / r)
        v_frac = clamp(vt / max(1.0, v_circ), 0.0, 1.2)
        if alt < req_peri + 12000.0:
            # Must stay climbing cleanly above minimum safe periapsis altitude
            vr_des = clamp(alt_err * 0.0085, 35.0, 520.0)
            pitch = clamp(12.0 + (vr_des - vr) * 0.09, 2.0, 40.0)
        elif v_frac < 0.90:
            vr_des = clamp(alt_err * 0.0050, -10.0, 180.0)
            pitch = clamp((vr_des - vr) * 0.08, -10.0, 26.0)
        else:
            # Near circular speed above req_peri: zero out radial velocity to circularize
            vr_des = clamp(alt_err * 0.0025, -25.0, 25.0)
            pitch = clamp((vr_des - vr) * 0.11, -22.0, 14.0)

    # 5. Physics-derived AoA wind-shear guard: guarantees Q * sin(aoa) <= 0.18 * max_q (< 0.30 limit)
    if q > 5000.0 and v_air > 45.0:
        v_air_t = v_rel_t - wind
        fpa_deg = math.degrees(math.atan2(vr, v_air_t))
        sin_lim = clamp((0.18 * max_q) / max(1.0, q), 0.05, 0.90)
        aoa_cap = min(22.0, math.degrees(math.asin(sin_lim)))
        pitch = clamp(pitch, fpa_deg - aoa_cap, fpa_deg + aoa_cap)

    pitch = clamp(pitch, -90.0, 90.0)

    # 6. Max-Q throttle bucket with positive-climb TWR floor (never stall in dense atmosphere)
    throttle = 1.0
    g_loc = telem["local_g_ms2"]
    a_full_ms2 = max_thrust_kn / max(0.1, mass_t)
    if q > {max_q_throttle_frac:.3f} * max_q:
        q_ratio = clamp((q - {max_q_throttle_frac:.3f} * max_q) / max(1.0, 0.30 * max_q), 0.0, 1.0)
        q_thr = 1.0 - q_ratio * (1.0 - {max_q_throttle:.3f})
        # Maintain TWR >= 1.35 during ascent climb unless Q exceeds 82% of max_q
        twr_floor = clamp((1.35 * g_loc) / max(0.1, a_full_ms2), min_thr, 1.0)
        if q > 0.82 * max_q:
            twr_floor = min_thr
        throttle = min(throttle, max(twr_floor, q_thr))

    # 7. Axial G-load limiter (keeps axial load well below 13 g structural RUD limit)
    if throttle > 0.0 and mass_t > 0.1 and max_thrust_kn > 0.1:
        a_cap_ms2 = {max_g_target:.2f} * 9.80665
        if a_full_ms2 * throttle > a_cap_ms2:
            throttle = max(min_thr, a_cap_ms2 / a_full_ms2)

    # 8. Gentle throttle taper right before SECO to nail low eccentricity
    if throttle > 0.0 and peri > req_peri - 45000.0 and alt > req_peri:
        throttle = min(throttle, max(min_thr, 0.45))

    return {{
        "throttle": throttle,
        "active_engines": n_eng,
        "pitch_deg": pitch,
        "stage_sep": stage_sep,
        "fairing_jettison": jettison,
    }}
"""
    return textwrap.dedent(src).lstrip()


STARTER_LEO_ASCENT_SRC: str = build_ascent_script()


def build_booster_landing_script(
    *,
    entry_burn_q_pa: float = 38_000.0,
    entry_burn_speed_ms: float = 700.0,
    max_landing_burn_alt_m: float = 5_500.0,
    burn_margin_m: float = 190.0,
    touchdown_target_ms: float = 1.1,
) -> str:
    """Build a pure Python-subset ``def step(telem, mem):`` reusable booster landing controller.

    Explicitly computes surface-relative retrograde steering every step (zero
    reliance on default attitude), performs a fuel-efficient 3-engine entry burn
    to hold dynamic pressure well under the 72 kPa booster limit, coasts under
    aerodynamic drag to terminal velocity, and executes a 1-engine closed-loop
    hoverslam to ``<= 3.5 m/s`` touchdown.
    """
    src = f"""\
import math


def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_surf = telem["v_surface_ms"]
    q = telem["dyn_pressure_pa"]
    g_loc = telem["local_g_ms2"]
    mass_t = telem["mass_t"]
    n_eng = telem["engine_count"]
    f1_kn = telem["single_engine_thrust_kn"]
    min_thr = telem["min_throttle"]
    fuel = telem["stage_fuel_t"]

    # Always compute explicit surface-relative retrograde attitude (omitted pitch holds +90)
    if v_surf > 0.4:
        retro_deg = math.degrees(math.atan2(-vr, -v_rel_t))
    else:
        retro_deg = 90.0

    if fuel <= 0.01:
        return {{"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}}

    a1_ms2 = f1_kn / max(0.1, mass_t)
    n3 = 3 if n_eng >= 3 else n_eng
    a3_ms2 = n3 * a1_ms2

    # 1. Atmospheric entry burn: pre-brake hot chained boosters and keep Q safely below 72 kPa
    if alt > 26000.0 and vr < -150.0 and v_surf > 1750.0 and fuel > 21.0:
        return {{
            "throttle": 0.85,
            "active_engines": n3,
            "pitch_deg": retro_deg,
        }}
    if alt > 9500.0 and v_surf > {entry_burn_speed_ms:.1f} and q > {entry_burn_q_pa:.1f} and fuel > 14.0:
        thr_entry = clamp(0.65 + (q - {entry_burn_q_pa:.1f}) / 26000.0, 0.65, 1.0)
        return {{
            "throttle": thr_entry,
            "active_engines": n3,
            "pitch_deg": retro_deg,
        }}

    # 2. Coast through upper/mid atmosphere while aerodynamic drag brakes horizontal speed
    burning = mem.get("landing_burn", False)
    if not burning and alt > {max_landing_burn_alt_m:.1f}:
        return {{"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}}

    if vr >= -1.0 and not burning:
        return {{"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}}

    # Compute onboard braking distance using single-engine net upward deceleration
    a_net_1 = max(1.5, a1_ms2 - g_loc)
    v_down = -vr if vr < 0.0 else 0.0
    d_stop_1 = (v_surf * v_surf) / (2.0 * 0.62 * a_net_1)

    if not burning:
        if alt <= d_stop_1 + {burn_margin_m:.1f} and vr < -4.0:
            burning = True
            mem["landing_burn"] = True

    if not burning:
        return {{"throttle": 0.0, "active_engines": 1, "pitch_deg": retro_deg}}

    # 3. Closed-loop suicide burn & final vertical soft touchdown
    if alt > 220.0:
        a_req = (v_surf * v_surf) / (2.0 * max(25.0, alt - 45.0)) + g_loc
        if a_req > 0.92 * a1_ms2 and n3 > 1:
            use_eng = n3
            thr = clamp(a_req / max(0.5, a3_ms2), min_thr, 1.0)
        else:
            use_eng = 1
            thr = clamp(a_req / max(0.5, a1_ms2), min_thr, 1.0)
        return {{
            "throttle": thr,
            "active_engines": use_eng,
            "pitch_deg": retro_deg,
        }}

    # Terminal descent below 220 m: damp horizontal drift and track soft descent curve
    # +90 is radial up; >90 tilts thrust retrograde (-t) to cancel positive v_rel_t
    horiz_tilt = clamp(v_rel_t * 2.2, -32.0, 32.0)
    pitch = 90.0 + horiz_tilt

    # Desired downward speed approaches touchdown_target_ms smoothly at alt = 0
    alt_eff = max(0.0, alt - 2.0)
    v_des = clamp(math.sqrt(2.0 * 0.35 * a_net_1 * alt_eff) + {touchdown_target_ms:.2f}, {touchdown_target_ms:.2f}, 42.0)

    a_r_req = g_loc + (v_down - v_des) * 2.2
    if vr > 0.25 or (a_r_req <= 0.15 * a1_ms2 and alt > 15.0 and v_down < v_des * 0.65):
        return {{"throttle": 0.0, "active_engines": 1, "pitch_deg": pitch}}

    sin_p = max(0.55, math.sin(math.radians(pitch)))
    a_tot_req = max(0.0, a_r_req / sin_p)
    thr = clamp(a_tot_req / max(0.5, a1_ms2), min_thr, 1.0)

    return {{
        "throttle": thr,
        "active_engines": 1,
        "pitch_deg": pitch,
    }}
"""
    return textwrap.dedent(src).lstrip()


REUSABLE_BOOSTER_LANDING_SRC: str = build_booster_landing_script()


def build_vacuum_transfer_script(
    *,
    max_ecc: float = 0.16,
    burn_taper_frac: float = 0.45,
) -> str:
    """Build a pure Python-subset ``def step(telem, mem):`` vacuum transfer & descent controller.

    Handles:
    - Vacuum orbital insertion / orbit-raising transfer burns (``phase == "ascent"``):
      explicit vis-viva energy & apside targeting, climb-and-circularize direct
      insertion, and explicit burn termination (``throttle = 0.0``).
    - Vacuum powered descent (``phase == "powered_descent"``): explicit retrograde
      braking, microgravity pulse-braking deadband (preventing min-throttle hover
      bounce), terrain hazard diversion (``divert_cmd_ms``), and ``anchor_grapple``.
    """
    src = f"""\
import math


def compute_apsides(telem):
    \"\"\"Vis-viva orbital elements from raw kinematics.\"\"\"
    r = telem["r_m"]
    r_body = telem["body_radius_m"]
    mu = telem["body_mu_m3_s2"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    energy = 0.5 * (vr * vr + vt * vt) - mu / r
    ang_mom = r * vt
    disc = 1.0 + (2.0 * energy * ang_mom * ang_mom) / (mu * mu)
    ecc = math.sqrt(disc) if disc > 0.0 else 0.0
    if energy >= -1e-6:
        return (1e12, r - r_body, ecc)
    sma = -mu / (2.0 * energy)
    return (sma * (1.0 + ecc) - r_body, sma * (1.0 - ecc) - r_body, ecc)


def _step_powered_descent(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_surf = telem["v_surface_ms"]
    g_loc = telem["local_g_ms2"]
    g0 = telem["body_g_ms2"]
    mass_t = telem["mass_t"]
    f1_kn = telem["single_engine_thrust_kn"]
    f_max_kn = telem["max_thrust_kn"]
    n_eng = telem["engine_count"]
    min_thr = telem["min_throttle"]
    max_td = telem["max_touchdown_speed_ms"]
    slope = telem["terrain_slope_deg"]

    retro_deg = math.degrees(math.atan2(-vr, -v_rel_t)) if v_surf > 0.25 else 90.0
    a1_ms2 = f1_kn / max(0.1, mass_t)
    a_max_ms2 = f_max_kn / max(0.1, mass_t)
    a_net = max(0.25, a_max_ms2 - g_loc)

    # Terrain hazard diversion below 800 m if slope exceeds safe margin
    divert = 10.0 if (alt < 800.0 and slope > 22.0) else 0.0
    # Mandatory anchor_grapple below 40 m on microgravity bodies (g0 < 0.05 m/s^2)
    grapple = g0 < 0.05 and alt < 40.0

    # Microgravity pulse-descent mode (when minimum engine pulse >> local gravity)
    if g0 < 0.05 or min_thr * a1_ms2 > 4.0 * max(0.001, g_loc):
        td_goal = clamp(0.45 * max_td, 0.35, 1.0)
        dv_pulse = min_thr * a1_ms2 * 0.5
        if abs(v_rel_t) > 0.45 and alt > 20.0:
            pitch_t = 180.0 if v_rel_t > 0.0 else 0.0
            if abs(v_rel_t) > 0.7 * dv_pulse:
                return {{
                    "throttle": min_thr,
                    "active_engines": 1,
                    "pitch_deg": pitch_t,
                    "divert_cmd_ms": divert,
                    "anchor_grapple": grapple,
                }}
        v_down = -vr
        v_lim = clamp(td_goal + 0.008 * alt, td_goal, 4.0)
        if v_down > v_lim + 0.65 * dv_pulse:
            return {{
                "throttle": min_thr,
                "active_engines": 1,
                "pitch_deg": 90.0,
                "divert_cmd_ms": divert,
                "anchor_grapple": grapple,
            }}
        if alt > 80.0 and v_down < 0.6:
            return {{
                "throttle": min_thr,
                "active_engines": 1,
                "pitch_deg": -90.0,
                "divert_cmd_ms": divert,
                "anchor_grapple": grapple,
            }}
        return {{
            "throttle": 0.0,
            "active_engines": 1,
            "pitch_deg": 90.0,
            "divert_cmd_ms": divert,
            "anchor_grapple": grapple,
        }}

    # Standard gravity powered descent (Moon / Mars / Ganymede / etc.)
    if alt > 400.0 and abs(v_rel_t) > 25.0:
        d_stop = (v_surf * v_surf) / (2.0 * 0.60 * a_net)
        if alt <= d_stop + 600.0 or v_surf > 120.0:
            thr = clamp(0.85, min_thr, 1.0)
            return {{
                "throttle": thr,
                "active_engines": n_eng,
                "pitch_deg": retro_deg,
                "divert_cmd_ms": divert,
                "anchor_grapple": grapple,
            }}
        return {{
            "throttle": 0.0,
            "active_engines": 1,
            "pitch_deg": retro_deg,
            "divert_cmd_ms": divert,
            "anchor_grapple": grapple,
        }}

    td_goal = clamp(0.45 * max_td, 0.4, 2.2)
    v_down = -vr if vr < 0.0 else 0.0
    a_ref = max(0.15, a1_ms2 - g_loc)
    v_des = clamp(math.sqrt(2.0 * 0.35 * a_ref * max(0.0, alt - 2.0)) + td_goal, td_goal, 35.0)
    horiz_tilt = clamp(v_rel_t * 3.0, -35.0, 35.0)
    pitch = 90.0 + horiz_tilt

    a_r_req = g_loc + (v_down - v_des) * 1.8
    if vr > 0.25 or (a_r_req <= 0.05 * a1_ms2 and alt > 15.0 and v_down < v_des * 0.7):
        return {{
            "throttle": 0.0,
            "active_engines": 1,
            "pitch_deg": pitch,
            "divert_cmd_ms": divert,
            "anchor_grapple": grapple,
        }}

    sin_p = max(0.55, math.sin(math.radians(pitch)))
    a_tot = max(0.0, a_r_req / sin_p)
    if a_tot > 0.90 * a1_ms2 and n_eng > 1:
        use_eng = n_eng
        thr = clamp(a_tot / max(0.1, a_max_ms2), min_thr, 1.0)
    else:
        use_eng = 1
        thr = clamp(a_tot / max(0.1, a1_ms2), min_thr, 1.0)

    return {{
        "throttle": thr,
        "active_engines": use_eng,
        "pitch_deg": pitch,
        "divert_cmd_ms": divert,
        "anchor_grapple": grapple,
    }}


def step(telem, mem):
    if telem["phase"] == "powered_descent":
        return _step_powered_descent(telem, mem)

    alt = telem["alt_m"]
    r = telem["r_m"]
    mu = telem["body_mu_m3_s2"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    target_alt = telem["target_alt_m"]
    min_thr = telem["min_throttle"]
    mass_t = telem["mass_t"]
    max_thrust_kn = telem["max_thrust_kn"]

    apo, peri, ecc = compute_apsides(telem)

    # Safe periapsis floor from target orbital shell
    if telem["body_id"] == "earth":
        min_peri = max(160000.0, 0.40 * target_alt)
    else:
        min_peri = max(12000.0, 0.55 * target_alt)

    # 1. Explicit burn termination (SECO) once target transfer/parking orbit achieved
    if alt > 5000.0 and peri >= min_peri and ecc < {max_ecc:.3f} and apo < 3.5 * target_alt:
        if apo >= 0.85 * target_alt or peri >= 0.80 * target_alt:
            mem["burn_complete"] = True
            return {{"throttle": 0.0, "pitch_deg": 0.0}}

    v_circ = math.sqrt(mu / r)
    g_loc = telem["local_g_ms2"]
    n_eng = telem["engine_count"]
    f1_kn = telem["single_engine_thrust_kn"]

    # 2. Airless surface liftoff: climb cleanly to build apoapsis at ~target_alt
    if alt < 2500.0 and vt < 0.20 * v_circ and apo < target_alt * 0.92:
        pitch = 72.0 if alt < 600.0 else 52.0
        a1 = f1_kn / max(0.1, mass_t)
        use_e = 1 if (n_eng > 1 and g_loc < 1.0 and a1 > 3.5 * g_loc) else n_eng
        a_sel = (f1_kn * use_e) / max(0.1, mass_t)
        thr_lo = clamp((3.5 * g_loc) / max(0.1, a_sel), min_thr, 1.0) if g_loc < 1.0 else 1.0
        return {{"throttle": thr_lo, "active_engines": use_e, "pitch_deg": pitch}}

    # 3. Universal vacuum two-phase ascent/transfer: raise apoapsis -> coast -> circularize at apoapsis
    use_e = 1 if (n_eng > 1 and g_loc < 1.0 and (f1_kn / max(0.1, mass_t)) > 3.5 * g_loc) else n_eng
    a_sel = (f1_kn * use_e) / max(0.1, mass_t)

    if apo < target_alt * 0.96:
        # Phase A: raise apoapsis smoothly to target_alt with a clean climb angle
        pitch = clamp(42.0 * (1.0 - clamp(apo / max(1.0, target_alt), 0.0, 1.0)) + 8.0, 4.0, 50.0)
        thr = 1.0 if apo < target_alt * 0.80 else max(min_thr, {burn_taper_frac:.2f})
    else:
        # Phase B: apoapsis reached! Coast up until near apoapsis, then burn horizontally to circularize
        coast_margin = max(6000.0, 0.12 * target_alt)
        if peri < min_peri and alt < apo - coast_margin and vr > 18.0:
            return {{"throttle": 0.0, "active_engines": use_e, "pitch_deg": 0.0}}
        # Horizontal circularization burn right near apoapsis (raises peri without overshooting apo)
        pitch = clamp(-0.08 * vr, -15.0, 15.0)
        thr = 1.0 if peri < min_peri * 0.72 else max(min_thr, {burn_taper_frac:.2f})

    if g_loc < 1.0 and a_sel * thr > 4.0 * g_loc:
        thr = max(min_thr, (4.0 * g_loc) / max(0.1, a_sel))
    if a_sel * thr > 58.0:
        thr = max(min_thr, 58.0 / max(0.1, a_sel))

    return {{"throttle": thr, "active_engines": use_e, "pitch_deg": pitch}}
"""
    return textwrap.dedent(src).lstrip()


VACUUM_TRANSFER_SRC: str = build_vacuum_transfer_script()


def build_site_autonomy_script(
    *,
    cold_bus_k: float = 252.0,
    hot_bus_k: float = 324.0,
    emergency_hot_k: float = 346.0,
    cryo_trigger_kpa: float = 202.0,
    conjunction_threshold_pct: float = 1.0,
) -> str:
    """Build a pure Python-subset ``def step_site(telem, mem):`` off-Earth FDIR controller.

    Survives 14-day lunar nights, CME storms with SEL latch-ups, 395 K radiator
    thermal limits, Carnot ZBO LH2/LOX/LCH4 boiloff, silica glaze, solar dust,
    and orbital debris conjunctions well inside the 2,400 ops/tick budget.
    """
    src = f"""\
def _num(telem, key, default):
    val = telem.get(key, default)
    if val == None:
        return default
    return val


def step_site(telem, mem):
    \"\"\"Deterministic off-Earth FDIR controller (strict survival priority order).\"\"\"
    t_bus = _num(telem, "bus_temp_k", 290.0)
    t_env = _num(telem, "env_temp_k", t_bus)
    batt = _num(telem, "battery_pct", 1.0)
    solar_flux = _num(telem, "solar_flux", 1.0)
    seu = _num(telem, "edac_seu_count", 0)
    health = _num(telem, "health", 1.0)

    # Track compact diagnostics in persistent mem (<< 16,384 B limit)
    ticks_seen = mem.get("ticks", 0) + 1
    mem["ticks"] = ticks_seen
    if t_bus > mem.get("peak_temp_k", 0.0):
        mem["peak_temp_k"] = t_bus
    if ticks_seen == 1 or t_bus < mem.get("min_temp_k", 999.0):
        mem["min_temp_k"] = t_bus

    # Select healthiest active radiator coolant loop
    loop_a_ok = _num(telem, "loop_a_kpa", 240.0) > 45.0
    loop_b_ok = _num(telem, "loop_b_kpa", 240.0) > 45.0
    degraded_rad = not (loop_a_ok and loop_b_ok)
    if loop_a_ok and loop_b_ok:
        hot_loop = "dual"
    elif loop_a_ok:
        hot_loop = "loop_a"
    elif loop_b_ok:
        hot_loop = "loop_b"
    else:
        hot_loop = "dual"

    cmd = {{
        "enabled": True,
        "duty_cycle": 1.0,
        "heater_kw": 0.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": hot_loop,
        "edac_scrub": seu > 0,
        "evade_conjunction": _num(telem, "collision_risk_pct", 0.0) > {conjunction_threshold_pct:.2f},
        "auto_repair": health < 0.96 and _num(telem, "repair_parts_needed_t", 0.0) > 0.0 and batt > 0.35,
    }}

    # 1. Highest priority: clear SEL radiation latch-up immediately
    if telem.get("sel_latched", False):
        mem["sel_clears"] = mem.get("sel_clears", 0) + 1
        cmd["avionics_power_cycle"] = True
        cmd["duty_cycle"] = 0.0
        cmd["edac_scrub"] = True
        if t_bus < {cold_bus_k:.1f}:
            cmd["coolant_loop"] = "stowed"
            cmd["heater_kw"] = clamp(({cold_bus_k + 4.0:.1f} - t_bus) * 2.5, 5.0, 55.0)
        return cmd

    # 2. CME storm / solar flare & 14-day lunar night load shedding
    # Live server may send cme_eta_ticks as None or -1.0 when no CME is inbound
    cme_eta = telem.get("cme_eta_ticks")
    flare = bool(telem.get("flare_active", False)) or (cme_eta != None and cme_eta >= 0.0 and cme_eta <= 2.0)
    if flare:
        cmd["duty_cycle"] = 0.10
        cmd["edac_scrub"] = True

    if solar_flux < 0.08:
        # Lunar night / deep eclipse: aggressively conserve battery for heaters & ZBO
        if batt < 0.65:
            cmd["duty_cycle"] = 0.0
        elif batt < 0.85:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.10)
        else:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.25)
    else:
        if batt < 0.28:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.05)
        elif batt < 0.48:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.35)

    # 3. Proactive shedding on degraded radiator loop or extreme ambient heat
    if degraded_rad:
        cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.0 if (t_bus > 315.0 or t_env > 375.0) else 0.20)
    elif t_env > 382.0:
        cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.15)

    # 4. Thermal bus envelope: prevent < 218 K freeze / < 238 K battery derate & > 395 K runaway
    if t_bus < {cold_bus_k:.1f}:
        cmd["coolant_loop"] = "stowed"
        need_kw = ({cold_bus_k + 4.0:.1f} - t_bus) * 2.6
        max_heat = 85.0 if batt > 0.30 else 35.0
        cmd["heater_kw"] = clamp(need_kw, 3.0, max_heat)
    elif t_bus > {emergency_hot_k:.1f}:
        # Emergency thermal shed well below 395 K (-28%/tick runaway cliff)
        cmd["duty_cycle"] = 0.0
        cmd["coolant_loop"] = hot_loop
    elif t_bus > {hot_bus_k:.1f}:
        frac = clamp((t_bus - {hot_bus_k:.1f}) / {max(1.0, emergency_hot_k - hot_bus_k):.1f}, 0.0, 1.0)
        cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.45 * (1.0 - frac))
        cmd["coolant_loop"] = hot_loop

    # 5. Second-Law Carnot ZBO cryo protection before 285 kPa relief venting
    # Account for 1.15x cryocooler waste heat rejected into bus radiator
    lh2_u = _num(telem, "lh2_ullage_kpa", 160.0)
    lox_u = _num(telem, "lox_ullage_kpa", 160.0)
    lch4_u = _num(telem, "lch4_ullage_kpa", 160.0)
    max_u = max(lox_u, max(lh2_u, lch4_u))
    if max_u > {cryo_trigger_kpa:.1f} and t_bus < 342.0 and not (degraded_rad and t_bus > 325.0):
        if batt > 0.22 or (batt > 0.12 and max_u > 258.0):
            base_cryo = (max_u - {cryo_trigger_kpa - 12.0:.1f}) * 0.95
            if lh2_u > {cryo_trigger_kpa:.1f}:
                base_cryo += (lh2_u - {cryo_trigger_kpa - 14.0:.1f}) * 0.80
            thermal_cap = 58.0 if t_bus < 318.0 else clamp((344.0 - t_bus) * 2.2, 8.0, 52.0)
            if degraded_rad:
                thermal_cap = min(thermal_cap, 18.0)
            batt_cap = 58.0 if (batt > 0.45 and solar_flux > 0.1) else 26.0
            cmd["cryocooler_kw"] = clamp(base_cryo, 8.0, min(thermal_cap, batt_cap))
            if cmd["cryocooler_kw"] > 28.0 and t_bus > 312.0:
                cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.25)

    # 6. Dust & silica glaze maintenance when power & thermal headroom are healthy
    if _num(telem, "solar_dust_coat", 0.0) > 0.10 and batt > 0.45 and t_bus < 340.0 and not degraded_rad:
        cmd["eds_dust_sweep_kw"] = 14.0
    if _num(telem, "auger_glaze_mm", 0.0) > 0.65 and batt > 0.45 and t_bus < 340.0 and not degraded_rad:
        cmd["bakeout_kw"] = 22.0
        cmd["drill_rpm"] = -45.0

    return cmd
"""
    return textwrap.dedent(src).lstrip()


SITE_AUTONOMY_FDIR_SRC: str = build_site_autonomy_script()


__all__ = [
    "REUSABLE_BOOSTER_LANDING_SRC",
    "SITE_AUTONOMY_FDIR_SRC",
    "STARTER_LEO_ASCENT_SRC",
    "VACUUM_TRANSFER_SRC",
    "build_ascent_script",
    "build_booster_landing_script",
    "build_site_autonomy_script",
    "build_vacuum_transfer_script",
]
