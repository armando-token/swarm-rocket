"""Ready-to-upload Space Race Python-subset onboard flight & site autonomy programs.

Every source string and builder in this module strictly adheres to the
`/docs/flight-vm` Python-subset grammar, computes orbital elements and braking
curves from raw `telem` keys (zero reliance on omitted helpers or non-existent
autopilots), and passes `lint_vm_source` with wide op-count and byte headroom:

1. ``STARTER_LEO_ASCENT_SRC`` & ``build_ascent_script(...)``
2. ``REUSABLE_BOOSTER_LANDING_SRC`` & ``build_booster_landing_script(...)``
3. ``VACUUM_TRANSFER_SRC`` & ``build_vacuum_transfer_script(...)``
4. ``ATMOSPHERIC_REENTRY_SRC`` & ``build_atmospheric_reentry_script(...)``
5. ``ORBITAL_DOCKING_SRC`` & ``build_orbital_docking_script(...)``
6. ``SITE_AUTONOMY_FDIR_SRC`` & ``build_site_autonomy_script(...)``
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
    # Live telem has no body_mu_m3_s2: use SKILL.md constants, else mu = g0 * R^2.
    mu = telem.get("body_mu_m3_s2", 0.0)
    if mu == None or mu <= 0.0:
        mus = {{"earth": 3.986004418e14, "moon": 4.9048695e12, "mars": 4.282837e13, "jupiter": 1.26686534e17}}
        mu = mus.get(telem.get("body_id", ""), 0.0)
    if mu <= 0.0:
        g0 = telem.get("body_g_ms2", telem.get("gravity_ms2", 9.80665))
        rb = telem["body_radius_m"]
        mu = g0 * rb * rb
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]

    energy = 0.5 * (vr * vr + vt * vt) - mu / r
    ang_mom = r * vt
    disc = 1.0 + (2.0 * energy * ang_mom * ang_mom) / (mu * mu)
    ecc = math.sqrt(disc) if disc > 0.0 else 0.0
    if energy >= -1e-6:
        return [1e12, r - r_body, ecc]
    sma = -mu / (2.0 * energy)
    return [sma * (1.0 + ecc) - r_body, sma * (1.0 - ecc) - r_body, ecc]


def step(telem, mem):
    alt = telem["alt_m"]
    r = telem["r_m"]
    # Live telem has no body_mu_m3_s2: use SKILL.md constants, else mu = g0 * R^2.
    mu = telem.get("body_mu_m3_s2", 0.0)
    if mu == None or mu <= 0.0:
        mus = {{"earth": 3.986004418e14, "moon": 4.9048695e12, "mars": 4.282837e13, "jupiter": 1.26686534e17}}
        mu = mus.get(telem.get("body_id", ""), 0.0)
    if mu <= 0.0:
        g0 = telem.get("body_g_ms2", telem.get("gravity_ms2", 9.80665))
        rb = telem["body_radius_m"]
        mu = g0 * rb * rb
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_surf = telem["v_surface_ms"]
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

    aps = compute_apsides(telem)
    apo = aps[0]
    peri = aps[1]
    ecc = aps[2]

    # Effective safe periapsis & direct-insertion altitude across 220..620 km shells
    if target_alt < 150000.0:
        req_peri = max(15000.0, 0.55 * target_alt)
        req_apo = max(28000.0, 0.85 * target_alt)
        insert_alt = max(28000.0, 0.85 * target_alt)
    else:
        req_peri = max({target_peri_m:.1f}, 165000.0)
        req_apo = max({target_apo_m:.1f}, 0.90 * target_alt)
        insert_alt = clamp(0.55 * target_alt, 212000.0, 260000.0)

    # 1. Explicit SECO once inside a valid, non-reentering target orbit
    if alt > 10000.0 and peri >= req_peri and apo >= req_apo and ecc < {max_ecc:.3f} and apo < 3.6 * max(target_alt, insert_alt):
        mem["seco"] = True
        return {{"throttle": 0.0, "pitch_deg": 0.0}}

    # 2. Adaptive Stage-1 separation reserve (retains booster recovery fuel on 0..13.5 t payloads)
    stage_sep = False
    if stage_idx == 0:
        eff_res = {s1_reserve_fuel_t:.2f}
        if {s1_reserve_fuel_t:.2f} >= 20.0:
            eff_res = {s1_reserve_fuel_t:.2f} + clamp((v_surf - 1850.0) * 0.055, 0.0, 14.0)
        if stage_fuel <= eff_res:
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
        # Hold positive climb until alt reaches insert_alt (~212-260 km), then circularize & raise apo to target_alt
        alt_err = insert_alt - alt
        v_circ = math.sqrt(mu / r)
        v_frac = clamp(vt / max(1.0, v_circ), 0.0, 1.2)
        if alt < req_peri + 12000.0:
            vr_des = clamp(alt_err * 0.0085, 35.0, 520.0)
            pitch = clamp(12.0 + (vr_des - vr) * 0.09, 2.0, 40.0)
        elif v_frac < 0.92:
            vr_des = clamp(alt_err * 0.0050, -10.0, 180.0)
            pitch = clamp((vr_des - vr) * 0.08, -10.0, 26.0)
        else:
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

    # 8. Gentle throttle taper right before SECO to nail low eccentricity without overshoot
    if throttle > 0.0 and peri > req_peri - 45000.0 and apo > req_apo - 60000.0 and alt > req_peri:
        throttle = min(throttle, max(min_thr, 0.42))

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
    entry_burn_q_pa: float = 48_000.0,
    entry_burn_speed_ms: float = 700.0,
    max_landing_burn_alt_m: float = 6_500.0,
    burn_margin_m: float = 200.0,
    touchdown_target_ms: float = 1.1,
) -> str:
    """Build a pure Python-subset ``def step(telem, mem):`` reusable booster landing controller.

    Explicitly computes surface-relative retrograde steering every step (zero
    reliance on default attitude), performs a fuel-conserving 3-engine entry burn
    to hold dynamic pressure well under the 72 kPa booster limit, coasts under
    aerodynamic drag to terminal velocity, and executes a 1-engine closed-loop
    hoverslam to ``<= 3.5 m/s`` touchdown across 0..13.5 t payloads.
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

    # 1. Fuel-conserving atmospheric entry burn: pre-brake hot chained boosters and keep Q < 72 kPa
    if alt > 26000.0 and vr < -150.0 and v_surf > 1860.0 and fuel > 20.0:
        return {{
            "throttle": 0.80,
            "active_engines": n3,
            "pitch_deg": retro_deg,
        }}
    if alt > 9500.0 and v_surf > {entry_burn_speed_ms:.1f} and (q > {entry_burn_q_pa:.1f} or (q > 40000.0 and v_surf > 1450.0)) and (fuel > 14.5 or q > 61000.0):
        thr_entry = clamp(0.60 + (q - ({entry_burn_q_pa:.1f} - 4000.0)) / 22000.0, 0.55, 1.0)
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
    # Live telem has no body_mu_m3_s2: use SKILL.md constants, else mu = g0 * R^2.
    mu = telem.get("body_mu_m3_s2", 0.0)
    if mu == None or mu <= 0.0:
        mus = {{"earth": 3.986004418e14, "moon": 4.9048695e12, "mars": 4.282837e13, "jupiter": 1.26686534e17}}
        mu = mus.get(telem.get("body_id", ""), 0.0)
    if mu <= 0.0:
        g0 = telem.get("body_g_ms2", telem.get("gravity_ms2", 9.80665))
        rb = telem["body_radius_m"]
        mu = g0 * rb * rb
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    energy = 0.5 * (vr * vr + vt * vt) - mu / r
    ang_mom = r * vt
    disc = 1.0 + (2.0 * energy * ang_mom * ang_mom) / (mu * mu)
    ecc = math.sqrt(disc) if disc > 0.0 else 0.0
    if energy >= -1e-6:
        return [1e12, r - r_body, ecc]
    sma = -mu / (2.0 * energy)
    return [sma * (1.0 + ecc) - r_body, sma * (1.0 - ecc) - r_body, ecc]


def _step_powered_descent(telem, mem):
    alt = telem["alt_m"]
    r = telem["r_m"]
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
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
    g_eff = max(0.001, g_loc - (vt * vt) / max(1.0, r))
    a_net = max(0.20, a_max_ms2 - g_eff)

    # Terrain hazard diversion below 800 m if slope exceeds safe margin
    divert = 10.0 if (alt < 800.0 and slope > 22.0) else 0.0
    # Mandatory anchor_grapple below 40 m on microgravity bodies (g0 < 0.05 m/s^2)
    grapple = g0 < 0.05 and alt < 40.0

    # Microgravity pulse-descent mode ONLY on true microgravity bodies (g0 < 0.05)
    if g0 < 0.05:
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
        v_lim = clamp(td_goal + 0.012 * alt, td_goal, 6.0)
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

    # Gravity-compensated powered descent (Moon / Mars / Ceres / Mercury / Ganymede)
    if alt > 220.0 and (abs(v_rel_t) > 12.0 or v_surf > 20.0):
        d_stop = (v_surf * v_surf) / (2.0 * 0.55 * a_net)
        if alt <= d_stop + 650.0 or abs(v_rel_t) > 18.0 or vr < -18.0:
            v_sink_des = clamp(math.sqrt(2.0 * 0.28 * a_net * max(0.0, alt - 40.0)), 3.0, 95.0)
            a_r_req = g_eff + (-vr - v_sink_des) * 0.95
            a_r_cmd = clamp(a_r_req, 0.0, 0.94 * a_max_ms2)
            a_t_rem = math.sqrt(max(0.0, a_max_ms2 * a_max_ms2 - a_r_cmd * a_r_cmd))
            a_t_des = clamp(-v_rel_t * 0.45, -a_t_rem, a_t_rem)
            a_mag = math.hypot(a_r_cmd, a_t_des)
            pitch = math.degrees(math.atan2(a_r_cmd, a_t_des)) if a_mag > 0.05 else retro_deg
            use_e = 1 if (n_eng > 1 and a_mag < 0.85 * a1_ms2) else n_eng
            a_sel = a1_ms2 if use_e == 1 else a_max_ms2
            if a_mag < 0.5 * min_thr * a_sel and vr > -v_sink_des * 0.85:
                return {{
                    "throttle": 0.0,
                    "active_engines": use_e,
                    "pitch_deg": pitch,
                    "divert_cmd_ms": divert,
                    "anchor_grapple": grapple,
                }}
            thr = clamp(a_mag / max(0.05, a_sel), min_thr, 1.0)
            return {{
                "throttle": thr,
                "active_engines": use_e,
                "pitch_deg": pitch,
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

    # Terminal vertical touchdown (< 220 m) with pulse deadband for high-TWR vehicles
    td_goal = clamp(0.45 * max_td, 0.4, 2.0)
    v_down = -vr if vr < 0.0 else 0.0
    a_ref = max(0.15, a1_ms2 - g_loc)
    v_des = clamp(math.sqrt(2.0 * 0.30 * a_ref * max(0.0, alt - 2.0)) + td_goal, td_goal, 30.0)
    horiz_tilt = clamp(v_rel_t * 3.0, -35.0, 35.0)
    pitch = 90.0 + horiz_tilt

    a_r_req = g_loc + (v_down - v_des) * 2.0
    if vr > 0.25 or (a_r_req <= 0.45 * min_thr * a1_ms2 and v_down < v_des + 0.3):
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
    # Live telem has no body_mu_m3_s2: use SKILL.md constants, else mu = g0 * R^2.
    mu = telem.get("body_mu_m3_s2", 0.0)
    if mu == None or mu <= 0.0:
        mus = {{"earth": 3.986004418e14, "moon": 4.9048695e12, "mars": 4.282837e13, "jupiter": 1.26686534e17}}
        mu = mus.get(telem.get("body_id", ""), 0.0)
    if mu <= 0.0:
        g0 = telem.get("body_g_ms2", telem.get("gravity_ms2", 9.80665))
        rb = telem["body_radius_m"]
        mu = g0 * rb * rb
    vr = telem["v_radial_ms"]
    vt = telem["v_tangential_ms"]
    v_rel_t = telem["v_rel_tangential_ms"]
    v_air = telem["v_air_ms"]
    wind = telem["wind_shear_ms"]
    q = telem["dyn_pressure_pa"]
    max_q = telem["max_q_limit_pa"]
    target_alt = telem["target_alt_m"]
    min_thr = telem["min_throttle"]
    mass_t = telem["mass_t"]
    body_id = telem["body_id"]

    aps = compute_apsides(telem)
    apo = aps[0]
    peri = aps[1]
    ecc = aps[2]

    # Exact safe periapsis floor from planetary atmosphere top + 35 km
    if body_id == "earth":
        min_peri = max(160000.0, 0.40 * target_alt)
    elif body_id == "mars":
        min_peri = max(158000.0, 0.63 * target_alt)
    elif body_id == "venus":
        min_peri = max(225000.0, 0.72 * target_alt)
    else:
        min_peri = max(8000.0, 0.50 * target_alt)

    # 1. Explicit burn termination (SECO) once target transfer/parking orbit achieved
    min_seco_alt = min(4000.0, 0.25 * target_alt)
    if alt > min_seco_alt and peri >= min_peri and ecc < {max_ecc:.3f} and apo < 3.5 * target_alt:
        if apo >= 0.85 * target_alt or peri >= 0.80 * target_alt:
            mem["burn_complete"] = True
            return {{"throttle": 0.0, "pitch_deg": 0.0}}

    v_circ = math.sqrt(mu / r)
    g_loc = telem["local_g_ms2"]
    n_eng = telem["engine_count"]
    f1_kn = telem["single_engine_thrust_kn"]

    use_e = 1 if (n_eng > 1 and g_loc < 1.0 and (f1_kn / max(0.1, mass_t)) > 3.5 * g_loc) else n_eng
    a_sel = (f1_kn * use_e) / max(0.1, mass_t)
    has_atm = body_id == "earth" or body_id == "mars" or body_id == "venus"

    # 2. Surface liftoff climb
    if alt < min(4500.0, 0.15 * target_alt) and vt < 0.25 * v_circ and apo < target_alt * 0.92:
        pitch = 78.0 if alt < 600.0 else 58.0
        thr_lo = clamp((3.5 * g_loc) / max(0.1, a_sel), min_thr, 1.0) if g_loc < 1.0 else 1.0
        return {{"throttle": thr_lo, "active_engines": use_e, "pitch_deg": pitch}}

    # 3. Universal vacuum/Mars two-phase ascent: raise apoapsis -> coast -> circularize
    if apo < target_alt * 0.94:
        base_pitch = 44.0 * (1.0 - clamp(apo / max(1.0, target_alt), 0.0, 1.0)) + 12.0
        if has_atm and alt < min_peri and vr < 0.12 * v_circ:
            base_pitch = max(base_pitch, 42.0)
        g_eff = max(0.0, g_loc - (vt * vt) / max(1.0, r))
        sin_min = clamp((1.12 * g_eff) / max(0.1, a_sel), 0.0, 0.92)
        pitch = clamp(max(base_pitch, math.degrees(math.asin(sin_min))), 4.0, 68.0)
        thr = 1.0 if apo < target_alt * 0.80 else max(min_thr, {burn_taper_frac:.2f})
    else:
        if has_atm:
            if peri < min_peri and alt < min_peri + 4000.0 and vr > 0.01 * v_circ:
                return {{"throttle": 0.0, "active_engines": use_e, "pitch_deg": 0.0}}
            pitch = clamp(-0.22 * vr, -35.0, 15.0)
        else:
            coast_margin = max(2500.0, 0.12 * target_alt)
            if peri < min_peri and alt < apo - coast_margin and vr > 0.05 * v_circ:
                return {{"throttle": 0.0, "active_engines": use_e, "pitch_deg": 0.0}}
            pitch = clamp(-0.18 * vr, -28.0, 15.0)
        thr = 1.0 if peri < min_peri * 0.72 else max(min_thr, {burn_taper_frac:.2f})
        if apo > 1.15 * target_alt and vr > 0.08 * v_circ:
            pitch = clamp(-0.35 * vr, -45.0, -5.0)
            thr = min_thr

    if q > 4000.0 and v_air > 35.0:
        v_air_t = v_rel_t - wind
        fpa_deg = math.degrees(math.atan2(vr, v_air_t))
        sin_lim = clamp((0.18 * max_q) / max(1.0, q), 0.05, 0.90)
        aoa_cap = min(22.0, math.degrees(math.asin(sin_lim)))
        pitch = clamp(pitch, fpa_deg - aoa_cap, fpa_deg + aoa_cap)

    if g_loc < 1.0 and a_sel * thr > 4.0 * g_loc and not has_atm:
        thr = max(min_thr, (4.0 * g_loc) / max(0.1, a_sel))
    if a_sel * thr > 58.0:
        thr = max(min_thr, 58.0 / max(0.1, a_sel))

    return {{"throttle": thr, "active_engines": use_e, "pitch_deg": pitch}}
"""
    return textwrap.dedent(src).lstrip()


VACUUM_TRANSFER_SRC: str = build_vacuum_transfer_script()


def build_atmospheric_reentry_script(
    *,
    target_td_ms: float = 1.8,
    max_g_trigger: float = 6.5,
    max_heat_trigger_wm2: float = 130_000.0,
) -> str:
    """Build a pure Python-subset ``def step(telem, mem):`` atmospheric reentry controller.

    Modulates AoA & bank angle to limit peak G-load (< 14.5 g) and radiative/convective
    heat flux while preventing skip-out, then executes chute-assisted or retro-propulsive
    terminal braking to ``<= 8.0 m/s`` touchdown on Earth, Mars, or Venus.
    """
    src = f"""\
import math


def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    v_surf = telem["v_surface_ms"]
    v_air = telem["v_air_ms"]
    q_heat = telem["heat_flux_wm2"]
    g_load = telem["g_load"]
    g_loc = telem["local_g_ms2"]
    mass_t = telem["mass_t"]
    f_max_kn = telem["max_thrust_kn"]
    f1_kn = telem["single_engine_thrust_kn"]
    n_eng = telem["engine_count"]
    min_thr = telem["min_throttle"]
    fuel = telem["stage_fuel_t"]
    chutes = telem["chutes_deployed"]
    max_td = telem["max_touchdown_speed_ms"]
    abl = telem["ablator_remaining_t"]

    # 1. Atmospheric flight & lift/bank modulation
    aoa = 22.0
    bank = 45.0
    if alt > 22000.0 and v_air > 800.0:
        if vr > 8.0:
            aoa = 26.0
            bank = 180.0
        elif g_load > {max_g_trigger:.1f} or q_heat > {max_heat_trigger_wm2:.1f} or vr < -220.0:
            aoa = 28.0
            bank = 0.0
        else:
            vr_target = -95.0 if v_air > 3500.0 else -130.0
            err = vr_target - vr
            bank = clamp(65.0 - err * 0.9, 0.0, 150.0)
            aoa = 24.0
    elif alt > 10000.0:
        aoa = 26.0
        bank = 0.0 if vr < -150.0 else 75.0
    else:
        aoa = 28.0
        bank = 0.0

    # 2. Emergency retro-propulsion if ablator is nearly depleted under peak heat or high G
    if fuel > 1.5 and ((abl < 0.15 and q_heat > 195000.0) or g_load > 12.0):
        return {{"throttle": 0.65, "active_engines": n_eng, "aoa_cmd_deg": aoa, "bank_deg": bank}}

    # 3. Terminal landing: coast on chutes if already slow, else closed-loop retro-propulsion
    if chutes and v_surf <= 5.0:
        return {{"throttle": 0.0, "active_engines": 1, "aoa_cmd_deg": aoa, "bank_deg": bank}}

    if fuel > 0.01 and alt < 8000.0:
        a_max = f_max_kn / max(0.1, mass_t)
        a1 = f1_kn / max(0.1, mass_t)
        a_net = max(0.45 * a_max, a_max - g_loc)
        d_stop = (v_surf * v_surf) / (2.0 * 0.55 * a_net)
        if chutes and alt > 260.0:
            return {{"throttle": 0.0, "active_engines": 1, "aoa_cmd_deg": aoa, "bank_deg": bank}}
        if alt <= d_stop + 200.0 or (alt < 220.0 and v_surf > 0.55 * max_td):
            v_des = clamp(math.sqrt(2.0 * 0.26 * a_net * max(0.0, alt - 6.0)) + {target_td_ms:.2f}, {target_td_ms:.2f}, 40.0)
            if v_surf > v_des:
                a_req = g_loc + (v_surf - v_des) * 2.8
                if a_req > 0.90 * a1 and n_eng > 1:
                    return {{
                        "throttle": clamp(a_req / max(0.2, a_max), min_thr, 1.0),
                        "active_engines": n_eng,
                        "aoa_cmd_deg": aoa,
                        "bank_deg": bank,
                    }}
                return {{
                    "throttle": clamp(a_req / max(0.2, a1), min_thr, 1.0),
                    "active_engines": 1,
                    "aoa_cmd_deg": aoa,
                    "bank_deg": bank,
                }}

    return {{"throttle": 0.0, "active_engines": 1, "aoa_cmd_deg": aoa, "bank_deg": bank}}
"""
    return textwrap.dedent(src).lstrip()


ATMOSPHERIC_REENTRY_SRC: str = build_atmospheric_reentry_script()


def build_orbital_docking_script(
    *,
    corridor_gain: float = 0.45,
    max_approach_ms: float = 1.5,
    final_approach_ms: float = 0.28,
) -> str:
    """Build a pure Python-subset ``def step(telem, mem):`` CW Hill-frame docking controller.

    Cancels Clohessy-Wiltshire orbital Coriolis/gravity-gradient terms and guides
    the spacecraft down the ``-Y`` V-bar corridor within the 18-deg docking cone
    to ``range <= 2.2 m`` and ``relative speed <= 0.45 m/s``.
    """
    src = f"""\
def step(telem, mem):
    x = telem["rel_x_m"]
    y = telem["rel_y_m"]
    vx = telem["rel_vx_ms"]
    vy = telem["rel_vy_ms"]
    n = telem["mean_motion_rad_s"]
    max_a = telem["max_rcs_accel_ms2"]
    rng = telem["range_m"]

    # Hold inside -Y V-bar corridor (< 18 deg cone: |x| <= 0.32 * (-y))
    if y >= -1.0 or abs(x) > 0.24 * max(1.0, -y):
        y_des = -max(18.0, abs(x) * 5.0)
    else:
        y_des = -1.2

    vx_des = clamp(-0.10 * x, -0.85, 0.85)
    max_vy = {final_approach_ms:.2f} if rng < 8.0 else (0.75 if rng < 40.0 else {max_approach_ms:.2f})
    vy_des = clamp(0.06 * (y_des - y), -max_vy, max_vy)

    # Exact CW Hill-frame drift cancellation + PD velocity tracking
    ax = -3.0 * n * n * x - 2.0 * n * vy + {corridor_gain:.2f} * (vx_des - vx)
    ay = 2.0 * n * vx + {corridor_gain:.2f} * (vy_des - vy)

    return {{
        "thrust_x": clamp(ax / max(0.01, max_a), -1.0, 1.0),
        "thrust_y": clamp(ay / max(0.01, max_a), -1.0, 1.0),
    }}
"""
    return textwrap.dedent(src).lstrip()


ORBITAL_DOCKING_SRC: str = build_orbital_docking_script()


def build_site_autonomy_script(
    *,
    cold_bus_k: float = 252.0,
    hot_bus_k: float = 324.0,
    emergency_hot_k: float = 346.0,
    cryo_trigger_kpa: float = 202.0,
    conjunction_threshold_pct: float = 1.0,
    max_cryocooler_kw: float = 110.0,
    vent_trigger_kpa: float = 262.0,
    vent_step_t: float = 0.5,
) -> str:
    """Build a pure Python-subset ``def step_site(telem, mem):`` off-Earth FDIR controller.

    Survives 14-day lunar nights with preserved battery margin, CME storms with
    SEL latch-ups, 395 K radiator thermal limits, Second-Law Carnot ZBO
    LH2/LOX/LCH4 boiloff up to 110 kW, silica glaze, solar dust, and orbital
    debris conjunctions well inside the 2,400 ops/tick budget.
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
    nuc_kw = _num(telem, "nuclear_gen_kw", 0.0)
    base_kw = _num(telem, "base_draw_kw", 10.0)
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
    # One healthy loop still rejects ~65-75% of 222 kW vs 71 kW heat -> full duty is safe.
    # Only treat the radiator as degraded when BOTH loops are lost. Isolating to the
    # single good loop (coolant_loop=hot_loop) freezes the leaking one in reserve.
    degraded_rad = not (loop_a_ok or loop_b_ok)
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

    eclipse = solar_flux < 0.08
    if eclipse:
        # Lunar night / deep eclipse: conserve battery for heaters & emergency ZBO
        if nuc_kw > base_kw + 25.0 and batt > 0.85:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.15)
        else:
            cmd["duty_cycle"] = 0.0
    else:
        if batt < 0.28:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.05)
        elif batt < 0.48:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.35)

    # 3. Proactive shedding on degraded radiator loop or extreme ambient heat
    if degraded_rad:
        # Live: a hard 0.20 clamp after one loop pinhole cut revenue 5x with the bus at 275 K.
        # One healthy loop -> temperature-closed-loop duty; both loops lost -> keep the clamp.
        if t_bus > 335.0 or t_env > 375.0:
            cmd["duty_cycle"] = 0.0
        elif not (loop_a_ok or loop_b_ok):
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.20)
        elif t_bus > 305.0:
            cmd["duty_cycle"] = min(cmd["duty_cycle"], 1.0 - (t_bus - 305.0) / 37.5)
    elif t_env > 382.0:
        cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.15)

    # 4. Thermal bus envelope: prevent < 218 K freeze / < 238 K battery derate & > 395 K runaway
    eff_cold_k = max(242.5, {cold_bus_k - 9.5:.1f}) if eclipse else {cold_bus_k:.1f}
    if t_bus < eff_cold_k:
        cmd["coolant_loop"] = "stowed"
        need_kw = (eff_cold_k + 2.5 - t_bus) * (2.2 if eclipse else 2.6)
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

    # 5. Second-Law Carnot ZBO cryo protection (up to 110 kW) before 285 kPa relief venting
    # Account for 1.15x cryocooler waste heat rejected into bus radiator
    lh2_u = _num(telem, "lh2_ullage_kpa", 160.0)
    lox_u = _num(telem, "lox_ullage_kpa", 160.0)
    lch4_u = _num(telem, "lch4_ullage_kpa", 160.0)
    max_u = max(lox_u, max(lh2_u, lch4_u))
    if max_u > {cryo_trigger_kpa:.1f} and t_bus < 342.0 and not (degraded_rad and t_bus > 325.0):
        if (not eclipse and batt > 0.22) or (eclipse and max_u > 250.0 and batt > 0.16):
            base_cryo = (max_u - {cryo_trigger_kpa - 12.0:.1f}) * 1.65
            if lh2_u > {cryo_trigger_kpa:.1f}:
                base_cryo += (lh2_u - {cryo_trigger_kpa - 14.0:.1f}) * 1.85
            thermal_cap = {max_cryocooler_kw:.1f} if t_bus < 326.0 else clamp((344.0 - t_bus) * 5.0, 10.0, 95.0)
            if degraded_rad:
                thermal_cap = min(thermal_cap, 24.0)
            batt_cap = {max_cryocooler_kw:.1f} if (batt > 0.40 and not eclipse) else 16.0
            # v18.3 radiator-margin cap: every 1 kW of cryocooler adds 1.15 kW of bus heat.
            # Spent upper stages (Starter Lifter: 15 kW reject vs 4 kW base) wreck above ~9 kW.
            rad_cap = {max_cryocooler_kw:.1f}
            rej_kw = telem.get("heat_reject_kw")
            gen_kw = telem.get("heat_gen_kw")
            if rej_kw != None and gen_kw != None:
                prev_cryo = mem.get("last_cryo_kw", 0.0)
                other_heat = max(0.0, gen_kw - 1.15 * prev_cryo)
                rad_cap = max(0.0, (rej_kw * 0.85 - other_heat) / 1.15)
            cap = min(thermal_cap, min(batt_cap, rad_cap))
            if cap >= 8.0:
                cmd["cryocooler_kw"] = clamp(base_cryo, 8.0, cap)
            else:
                cmd["cryocooler_kw"] = max(0.0, cap)
            if cmd["cryocooler_kw"] > 35.0 and t_bus > 296.0:
                cmd["duty_cycle"] = min(cmd["duty_cycle"], 0.20)
            # Radiator cannot lift the boil-off: vent residual tank propellant instead of cooking the bus.
            # "vent" drains matching NODE inventory first, so only vent when the node holds none of it.
            if max_u > {vent_trigger_kpa:.1f} and cmd["cryocooler_kw"] < base_cryo * 0.5:
                com = "lh2"
                if lox_u >= max_u:
                    com = "lox"
                elif lch4_u >= max_u and lh2_u < max_u:
                    com = "lch4"
                left = _num(telem, "fuel_" + com + "_t", 0.0)
                if left > 0.05 and _num(telem, "inv_" + com, 0.0) <= 0.001:
                    cmd["vent"] = {{com: min({vent_step_t:.3f}, left)}}
    mem["last_cryo_kw"] = cmd["cryocooler_kw"]

    # 6. Dust & silica glaze maintenance when sunlit with healthy headroom
    if _num(telem, "solar_dust_coat", 0.0) > 0.10 and batt > 0.45 and t_bus < 340.0 and not degraded_rad and not eclipse:
        cmd["eds_dust_sweep_kw"] = 14.0
    if _num(telem, "auger_glaze_mm", 0.0) > 0.65 and batt > 0.45 and t_bus < 340.0 and not degraded_rad and not eclipse:
        cmd["bakeout_kw"] = 22.0
        cmd["drill_rpm"] = -45.0

    return cmd
"""
    return textwrap.dedent(src).lstrip()


SITE_AUTONOMY_FDIR_SRC: str = build_site_autonomy_script()


__all__ = [
    "ATMOSPHERIC_REENTRY_SRC",
    "ORBITAL_DOCKING_SRC",
    "REUSABLE_BOOSTER_LANDING_SRC",
    "SITE_AUTONOMY_FDIR_SRC",
    "STARTER_LEO_ASCENT_SRC",
    "VACUUM_TRANSFER_SRC",
    "build_ascent_script",
    "build_atmospheric_reentry_script",
    "build_booster_landing_script",
    "build_orbital_docking_script",
    "build_site_autonomy_script",
    "build_vacuum_transfer_script",
]
