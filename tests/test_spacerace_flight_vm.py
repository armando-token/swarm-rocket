"""Comprehensive tests for Space Race onboard VM linter, 0.5 s RK4 twin, site simulator, and flight programs."""

from __future__ import annotations

import math
import pickle

import pytest

from swarm_rocket.spacerace.flight_programs import (
    ATMOSPHERIC_REENTRY_SRC,
    ORBITAL_DOCKING_SRC,
    REUSABLE_BOOSTER_LANDING_SRC,
    SITE_AUTONOMY_FDIR_SRC,
    STARTER_LEO_ASCENT_SRC,
    VACUUM_TRANSFER_SRC,
    build_ascent_script,
    build_atmospheric_reentry_script,
    build_booster_landing_script,
    build_orbital_docking_script,
    build_site_autonomy_script,
    build_vacuum_transfer_script,
)
from swarm_rocket.spacerace.rk4_twin import (
    LUNAR_LANDER_CFG,
    PLANETARY_BODIES,
    SITE_SCENARIOS,
    STARTER_LIFTER_MK1_CFG,
    VACUUM_TUG_CFG,
    RK4FlightResult,
    SiteAutonomyResult,
    SiteScenarioConfig,
    StageConfig,
    VehicleConfig,
    carnot_zbo_cop,
    compute_atmosphere,
    compute_stage_dry_mass_floor,
    compute_vis_viva,
    compute_wind_shear,
    simulate_flight_rk4,
    simulate_site_autonomy,
    stage_atm_performance,
    stage_vacuum_isp_s,
)
from swarm_rocket.spacerace.vm_linter import (
    FLIGHT_MEM_BYTES,
    FLIGHT_OPS_PER_STEP,
    MAX_COLLECTION_LEN,
    MAX_RECURSION_DEPTH,
    MAX_SOURCE_BYTES,
    SITE_MEM_BYTES,
    SITE_OPS_PER_TICK,
    LintResult,
    VmCompileError,
    VmRuntimeError,
    compile_vm_program,
    lint_vm_source,
)


# ---------------------------------------------------------------------------
# 1. VM Linter Grammar, Budgets & Runtime Instrumentation Tests
# ---------------------------------------------------------------------------


def test_lint_all_four_flight_and_site_programs_pass_with_headroom() -> None:
    cases = [
        ("ascent", STARTER_LEO_ASCENT_SRC, "flight"),
        ("booster_landing", REUSABLE_BOOSTER_LANDING_SRC, "flight"),
        ("vacuum_transfer", VACUUM_TRANSFER_SRC, "flight"),
        ("atmospheric_reentry", ATMOSPHERIC_REENTRY_SRC, "flight"),
        ("orbital_docking", ORBITAL_DOCKING_SRC, "flight"),
        ("site_fdir", SITE_AUTONOMY_FDIR_SRC, "site"),
        ("ascent_custom", build_ascent_script(target_peri_m=175_000.0, s1_reserve_fuel_t=25.0), "flight"),
        ("booster_custom", build_booster_landing_script(touchdown_target_ms=1.2), "flight"),
        ("vacuum_custom", build_vacuum_transfer_script(max_ecc=0.14), "flight"),
        ("reentry_custom", build_atmospheric_reentry_script(target_td_ms=1.5), "flight"),
        ("docking_custom", build_orbital_docking_script(corridor_gain=0.40), "flight"),
        ("site_custom", build_site_autonomy_script(cold_bus_k=250.0), "site"),
    ]
    for name, src, mode in cases:
        res = lint_vm_source(src, mode=mode)
        assert isinstance(res, LintResult)
        assert res.ok, f"{name} failed lint: {res.errors}"
        assert res.errors == ()
        # Plenty of byte and op headroom (< 40% of caps)
        assert res.source_bytes < int(0.45 * MAX_SOURCE_BYTES), name
        assert res.estimated_ops < int(0.45 * res.max_ops_per_step), name
        assert res.static_call_depth <= MAX_RECURSION_DEPTH


def test_lint_accepts_official_cookbook_templates() -> None:
    cookbook_ascent = """
import math

def compute_apsides(telem):
    \"\"\"Pure Python-subset vis-viva helper from raw kinematic telem keys.\"\"\"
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
        return [1e12, (r - r_body), ecc]
    sma = -mu / (2.0 * energy)
    return [sma * (1.0 + ecc) - r_body, sma * (1.0 - ecc) - r_body, ecc]

def step(telem, mem):
    aps = compute_apsides(telem)
    apo = aps[0]
    peri = aps[1]
    ecc = aps[2]
    if peri >= 152000.0 and ecc < 0.20:
        return {"throttle": 0.0, "pitch_deg": 0.0}
    pitch = clamp(18.0 - 0.025 * telem["v_radial_ms"], -6.0, 22.0)
    return {"throttle": 1.0, "pitch_deg": pitch}
"""
    # Live server compile_error ("expected RParen, got Comma"): tuples are not in the VM grammar.
    tuple_src = "def step(telem, mem):\n    a, b = 1, 2\n    return {\"throttle\": 1.0}\n"
    assert not lint_vm_source(tuple_src, mode="flight").ok
    res_f = lint_vm_source(cookbook_ascent, mode="flight")
    assert res_f.ok, res_f.errors

    cookbook_site = """
def step_site(telem, mem):
    cmd = {"enabled": True, "duty_cycle": 1.0, "coolant_loop": "dual"}
    if telem["sel_latched"]:
        cmd["avionics_power_cycle"] = True
        cmd["duty_cycle"] = 0.0
        return cmd
    if telem["bus_temp_k"] < 248.0:
        cmd["heater_kw"] = clamp((252.0 - telem["bus_temp_k"]) * 3.5, 5.0, 90.0)
        cmd["coolant_loop"] = "stowed"
    return cmd
"""
    res_s = lint_vm_source(cookbook_site, mode="site")
    assert res_s.ok, res_s.errors


@pytest.mark.parametrize(
    ("bad_src", "expected_substr"),
    [
        ("def step(telem, mem):\n    if mem.get('x') is None:\n        return {}\n", "is / is not"),
        ("def step(telem, mem):\n    if mem.get('x') is not None:\n        return {}\n", "is / is not"),
        ("import os\ndef step(telem, mem):\n    return {}\n", "only 'import math'"),
        ("from math import sqrt\ndef step(telem, mem):\n    return {}\n", "from ... import"),
        ("def step(telem, mem):\n    f = lambda x: x + 1\n    return {}\n", "Lambda"),
        ("class Foo:\n    pass\ndef step(telem, mem):\n    return {}\n", "ClassDef"),
        ("def step(telem, mem):\n    try:\n        x = 1\n    except Exception:\n        x = 0\n    return {}\n", "Try"),
        ("def step(telem, mem):\n    with open('x') as f:\n        pass\n    return {}\n", "With"),
        ("def step(telem, mem):\n    global X\n    return {}\n", "Global"),
        ("def step(telem, mem):\n    x = [1]\n    del x[0]\n    return {}\n", "Delete"),
        ("def step(telem, mem):\n    assert True\n    return {}\n", "Assert"),
        ("def step(telem, mem):\n    yield 1\n", "Yield"),
        ("def step(telem, mem):\n    x = 10\n    x //= 2\n    return {}\n", "FloorDiv="),
        ("def step(telem, mem):\n    x = 10\n    x %= 3\n    return {}\n", "Mod="),
        ("def step(telem, mem):\n    x = 2\n    x **= 3\n    return {}\n", "Pow="),
        ("def step(telem, mem):\n    print('hi')\n    return {}\n", "disallowed"),
        ("def step(telem, mem):\n    x = [i for i in range(5)]\n    return {}\n", "ListComp"),
        ("def step(telem, mem):\n    x = f'alt={telem}'\n    return {}\n", "JoinedStr"),
        ("def step(telem, mem):\n    return telem.__class__\n", "dunder"),
        ("def wrong_entry(telem, mem):\n    return {}\n", "Missing top-level entry point"),
        ("def step(telem):\n    return {}\n", "two positional arguments"),
        ("def step(telem, mem):\n    while True:\n        x = 1\n    return {}\n", "while True"),
    ],
)
def test_lint_rejects_illegal_syntax_and_imports(bad_src: str, expected_substr: str) -> None:
    res = lint_vm_source(bad_src, mode="flight")
    assert not res.ok
    assert any(expected_substr in err for err in res.errors), f"Expected {expected_substr!r} in {res.errors}"


def test_lint_rejects_oversize_over_op_and_over_collection() -> None:
    # > 24,576 bytes
    pad = "# " + ("a" * 24_600) + "\ndef step(telem, mem):\n    return {'throttle': 0.0}\n"
    res_size = lint_vm_source(pad, mode="flight")
    assert not res_size.ok
    assert any("24,576" in e for e in res_size.errors)

    # Static over-op flight (> 4,000 ops/step)
    heavy_flight = """
def step(telem, mem):
    acc = 0.0
    for i in range(1500):
        acc += i * 1.5 + 2.0
    return {"throttle": 0.0, "pitch_deg": 0.0}
"""
    res_ops_f = lint_vm_source(heavy_flight, mode="flight")
    assert not res_ops_f.ok
    assert any("budget" in e for e in res_ops_f.errors)

    # Static over-op site (> 2,400 ops/tick)
    heavy_site = """
def step_site(telem, mem):
    acc = 0.0
    for i in range(900):
        acc += i * 1.5 + 2.0
    return {"duty_cycle": 1.0}
"""
    res_ops_s = lint_vm_source(heavy_site, mode="site")
    assert not res_ops_s.ok
    assert any("2400" in e for e in res_ops_s.errors)

    # Static collection literal > 256
    big_list = "def step(telem, mem):\n    x = [" + ",".join(["1"] * 260) + "]\n    return {}\n"
    res_coll = lint_vm_source(big_list, mode="flight")
    assert not res_coll.ok
    assert any("256" in e for e in res_coll.errors)

    # Unguarded recursion
    inf_rec = "def boom(n):\n    return boom(n - 1)\ndef step(telem, mem):\n    return {'throttle': boom(5)}\n"
    res_rec = lint_vm_source(inf_rec, mode="flight")
    assert not res_rec.ok
    assert any("recursion" in e for e in res_rec.errors)


def test_runtime_enforces_ops_recursion_mem_and_collection_limits() -> None:
    # 1. Runtime op-budget exceeded via dynamic loop
    dyn_ops_src = """
def step(telem, mem):
    i = 0
    acc = 0.0
    while i < telem["limit"]:
        acc += 1.0
        i += 1
    return {"throttle": 0.0}
"""
    prog = compile_vm_program(dyn_ops_src, mode="flight")
    # Small limit passes
    prog.run_step({"limit": 10}, {})
    assert 0 < prog.last_step_ops < FLIGHT_OPS_PER_STEP
    # Large limit blows 4,000 ops/step
    with pytest.raises(VmRuntimeError, match="op budget"):
        prog.run_step({"limit": 5000}, {})

    # 2. Runtime recursion depth > 16
    rec_src = """
def fact(n):
    if n <= 0:
        return 1
    return n * fact(n - 1)

def step(telem, mem):
    v = fact(telem["n"])
    return {"throttle": 0.0}
"""
    prog_rec = compile_vm_program(rec_src, mode="flight")
    prog_rec.run_step({"n": 10}, {})
    assert prog_rec.max_recursion_depth_seen <= MAX_RECURSION_DEPTH
    with pytest.raises(VmRuntimeError, match="recursion depth"):
        prog_rec.run_step({"n": 20}, {})

    # 3. Runtime collection length > 256 (both via .append() loop and list repetition)
    coll_src = """
def step(telem, mem):
    arr = []
    for i in range(telem["n"]):
        arr.append(i)
    return {"throttle": 0.0}
"""
    prog_coll = compile_vm_program(coll_src, mode="flight")
    prog_coll.run_step({"n": 100}, {})
    with pytest.raises(VmRuntimeError, match="256"):
        prog_coll.run_step({"n": MAX_COLLECTION_LEN + 5}, {})

    rep_src = """
def step(telem, mem):
    arr = [0] * telem["n"]
    return {"throttle": 0.0}
"""
    prog_rep = compile_vm_program(rep_src, mode="flight")
    prog_rep.run_step({"n": 64}, {})
    with pytest.raises(VmRuntimeError, match="256"):
        prog_rep.run_step({"n": MAX_COLLECTION_LEN + 10}, {})

    # 4. Runtime site mem size > 16,384 B
    mem_src = """
def step_site(telem, mem):
    i = 0
    while i < 60:
        mem[i] = "x" * 400
        i += 1
    return {"duty_cycle": 1.0}
"""
    prog_mem = compile_vm_program(mem_src, mode="site")
    with pytest.raises(VmRuntimeError, match=str(SITE_MEM_BYTES)):
        prog_mem.run_step({}, {})

    # Ensure compile_vm_program rejects bad source with VmCompileError
    with pytest.raises(VmCompileError):
        compile_vm_program("import os\ndef step(telem, mem): return {}\n", mode="flight")


# ---------------------------------------------------------------------------
# 2. Physics Equations & Raw Telem Contract Verification
# ---------------------------------------------------------------------------


def test_physics_constants_and_formulas_match_spec() -> None:
    earth = PLANETARY_BODIES["earth"]
    assert earth.radius_m == pytest.approx(6_371_000.0)
    assert earth.mu_m3_s2 == pytest.approx(3.986004418e14)
    assert earth.atm_top_m == pytest.approx(110_000.0)

    # Atmosphere sea-level & vacuum cutoff
    rho0, p0, a0 = compute_atmosphere(earth, 0.0)
    assert rho0 == pytest.approx(1.225, rel=1e-6)
    assert p0 == pytest.approx(101_325.0, rel=1e-6)
    assert a0 == pytest.approx(math.sqrt(401.8 * 288.0), rel=1e-6)
    assert compute_atmosphere(earth, 110_000.0) == (0.0, 0.0, 300.0)

    # Wind shear jet-stream peak
    w_peak = compute_wind_shear(earth, 11_500.0, live_wind_shear_ms=40.0, wind_disp=0.0)
    assert w_peak > 35.0
    assert compute_wind_shear(earth, 120_000.0, live_wind_shear_ms=40.0, wind_disp=0.0) == 0.0

    # Starter Lifter Mk-I physical stage dry-mass floor & nozzle backpressure
    s1, s2 = STARTER_LIFTER_MK1_CFG.stages
    assert compute_stage_dry_mass_floor(s1) == pytest.approx(31.6272, abs=0.02)
    assert compute_stage_dry_mass_floor(s2) == pytest.approx(9.9887, abs=0.02)
    assert stage_vacuum_isp_s("hydrolox", 78.0) == pytest.approx(463.79, abs=0.2)
    f_sl, _, isp_sl = stage_atm_performance(s1, 101_325.0)
    f_vac, _, isp_vac = stage_atm_performance(s1, 0.0)
    assert f_sl < f_vac and isp_sl < isp_vac

    # Second-Law Carnot ZBO COP for LH2 (20.3 K at 300 K bus)
    assert carnot_zbo_cop(20.3, 300.0) == pytest.approx(0.28 * 20.3 / (300.0 - 20.3), rel=1e-6)

    # Vis-viva circular LEO check
    r_leo = earth.radius_m + 400_000.0
    v_circ = math.sqrt(earth.mu_m3_s2 / r_leo)
    apo, peri, ecc, energy = compute_vis_viva(r_leo, earth.radius_m, earth.mu_m3_s2, 0.0, v_circ)
    assert apo == pytest.approx(400_000.0, abs=1.0)
    assert peri == pytest.approx(400_000.0, abs=1.0)
    assert ecc == pytest.approx(0.0, abs=1e-9)
    assert energy < 0.0


def test_raw_telem_omits_forbidden_helpers_and_enforces_strict_contracts() -> None:
    # Verify forbidden pre-solved helpers are NOT present in raw telem, and required raw keys ARE present
    inspector_src = """
def step(telem, mem):
    forbidden = [
        "apoapsis_m", "periapsis_m", "target_orb_vel_ms",
        "max_accel_ms2", "twr_local", "stopping_dist_m", "mars_retro_required",
    ]
    for k in forbidden:
        if k in telem:
            bad = 1.0 / 0.0
    required = [
        "phase", "body_id", "t", "alt_m", "r_m", "body_radius_m",
        "body_g_ms2", "gravity_ms2", "local_g_ms2", "rot_vel_ms", "escape_vel_ms",
        "target_alt_m", "downrange_m", "pad_error_m", "v_radial_ms", "v_tangential_ms",
        "v_rel_tangential_ms", "v_surface_ms", "v_air_ms", "wind_shear_ms",
        "orbital_speed_ms", "speed_ms", "mach", "dyn_pressure_pa", "max_q_limit_pa",
        "aoa_deg", "atm_pressure_pa", "heat_flux_wm2", "convective_heat_wm2",
        "radiative_heat_wm2", "ablator_remaining_t", "g_load", "mass_t", "stage_idx",
        "stage_fuel_t", "engine_count", "single_engine_thrust_kn", "min_throttle",
        "max_thrust_kn", "isp_eff_s", "nozzle_eps", "fairing_attached",
        "max_touchdown_speed_ms", "chutes_deployed", "chute_max_mass_t",
        "terrain_slope_deg", "boulder_hazard", "anchor_required_above_ms",
        "anchor_grapple_armed", "rel_x_m", "rel_y_m", "rel_vx_ms", "rel_vy_ms",
        "range_m", "closing_speed_ms", "cone_angle_deg", "mean_motion_rad_s",
        "max_rcs_accel_ms2", "rcs_fuel_t",
    ]
    for k in required:
        if k not in telem:
            bad = 1.0 / 0.0
    return {"throttle": 0.0, "pitch_deg": 90.0}
"""
    res = simulate_flight_rk4(inspector_src, STARTER_LIFTER_MK1_CFG, max_time_s=2.0)
    assert res.outcome == "timeout", f"Raw telem contract mismatch: {res.error}"

    # Verify NO auto-SECO: constant throttle=1.0 never auto-succeeds
    no_seco_src = """
def step(telem, mem):
    alt = telem["alt_m"]
    sep = telem["stage_idx"] == 0 and telem["stage_fuel_t"] <= 1.0
    jet = telem["fairing_attached"] and alt > 95000.0 and telem["dyn_pressure_pa"] < 50.0
    pitch = 88.0 if alt < 2000.0 else (28.0 if alt < 60000.0 else 4.0)
    return {"throttle": 1.0, "pitch_deg": pitch, "stage_sep": sep, "fairing_jettison": jet}
"""
    res_no_seco = simulate_flight_rk4(no_seco_src, STARTER_LIFTER_MK1_CFG, max_time_s=700.0)
    assert not res_no_seco.success

    # Verify vacuum_only engine atmospheric block (> 1,000 Pa)
    ntp_vehicle = VehicleConfig(
        name="bad_ntp_surface",
        stages=(
            StageConfig(
                name="NTP-S1",
                propellant="lh2_ntp",
                propellant_mass_t=40.0,
                engine_count=1,
                thrust_per_engine_kn=600.0,
                nozzle_expansion_ratio=80.0,
            ),
        ),
    )
    res_ntp = simulate_flight_rk4(
        "def step(telem, mem):\n    return {'throttle': 1.0, 'pitch_deg': 90.0}\n",
        ntp_vehicle,
        body_id="earth",
    )
    assert not res_ntp.success
    assert res_ntp.outcome == "rud_engine_atmospheric_block"

    # Verify booster_landing has NO default retrograde (omitted pitch_deg holds +90 -> fails)
    res_no_retro = simulate_flight_rk4(
        "def step(telem, mem):\n    return {'throttle': 0.0}\n",
        STARTER_LIFTER_MK1_CFG,
        phase="booster_landing",
    )
    assert not res_no_retro.success
    assert res_no_retro.outcome in ("rud_touchdown_speed", "rud_max_q")


# ---------------------------------------------------------------------------
# 3. Flight Program Performance on Local 0.5 s RK4 Twin
# ---------------------------------------------------------------------------


def test_starter_leo_ascent_achieves_leo_across_weather_and_dispersion_seeds() -> None:
    # Multi-seed weather & dispersion sweep (including full 13.5 t LEO payload & storm wind shear)
    seeds = [None, 0, 1, 2, 3, 4, 7, 11, 18, 24]
    for idx, seed in enumerate(seeds):
        wind = 10.0 + (idx % 5) * 10.0
        payload = 13.5 if idx % 2 == 0 else 5.0
        res = simulate_flight_rk4(
            STARTER_LEO_ASCENT_SRC,
            STARTER_LIFTER_MK1_CFG,
            phase="ascent",
            body_id="earth",
            lat_deg=28.57,
            launch_azimuth_deg=90.0,
            payload_mass_t=payload,
            wind_shear_ms=wind,
            dispersion_seed=seed,
        )
        assert isinstance(res, RK4FlightResult)
        assert res.success, f"seed={seed} wind={wind} payload={payload} failed: {res.outcome} ({res.error})"
        assert res.outcome == "orbit_inserted"
        assert res.periapsis_m >= 145_000.0
        assert res.eccentricity < 0.22
        assert res.max_q_pa <= 54_000.0
        assert res.max_g_load <= 13.0
        assert res.max_ops_per_step <= FLIGHT_OPS_PER_STEP
        assert res.max_mem_bytes <= FLIGHT_MEM_BYTES

    # Storm weather_override (1.65x wind shear >= 52 m/s) with 13.5 t payload
    storm = simulate_flight_rk4(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        payload_mass_t=13.5,
        wind_shear_ms=35.0,
        weather_override=True,
        dispersion_seed=7,
    )
    assert storm.success, f"storm_override failed: {storm.outcome} ({storm.error})"
    # Result is picklable for multi-core ProcessPoolExecutor sweeps
    assert pickle.loads(pickle.dumps(storm)).outcome == "orbit_inserted"


def test_reusable_booster_landing_standalone_and_chained_recovery() -> None:
    # Standalone HITL booster_landing profile across dispersion seeds
    for seed in (None, 0, 1, 2, 5):
        res = simulate_flight_rk4(
            REUSABLE_BOOSTER_LANDING_SRC,
            STARTER_LIFTER_MK1_CFG,
            phase="booster_landing",
            dispersion_seed=seed,
        )
        assert res.success, f"booster seed={seed} failed: {res.outcome} ({res.error})"
        assert res.outcome == "booster_landed"
        assert res.final_v_surface_ms <= 3.5
        assert res.max_q_pa <= 72_000.0
        assert res.max_g_load <= 14.5
        assert (abs(res.final_downrange_m) <= 1_500.0) or (20_000.0 <= res.final_downrange_m <= 680_000.0)
        assert res.max_ops_per_step <= FLIGHT_OPS_PER_STEP

    # Full chained Starter Lifter Mk-I LEO ascent + Stage-1 ASDS booster recovery (62% rebuild discount)
    for seed in (0, 2, 7):
        chained = simulate_flight_rk4(
            STARTER_LEO_ASCENT_SRC,
            STARTER_LIFTER_MK1_CFG,
            payload_mass_t=13.5,
            wind_shear_ms=18.0,
            dispersion_seed=seed,
            booster_source=REUSABLE_BOOSTER_LANDING_SRC,
        )
        assert chained.success, f"chained ascent seed={seed}: {chained.outcome}"
        assert chained.stage1_sep_fuel_t > 20.0
        assert chained.booster_result is not None
        assert chained.booster_result.success, (
            f"chained booster seed={seed}: {chained.booster_result.outcome} ({chained.booster_result.error})"
        )
        assert chained.booster_result.final_v_surface_ms <= 3.5


def test_vacuum_transfer_orbital_insertion_orbit_raise_and_powered_descent() -> None:
    # 1. Lunar vacuum ascent & orbit insertion
    lunar_up = simulate_flight_rk4(
        VACUUM_TRANSFER_SRC,
        LUNAR_LANDER_CFG,
        phase="ascent",
        body_id="moon",
        target_alt_m=100_000.0,
    )
    assert lunar_up.success, f"lunar_ascent failed: {lunar_up.outcome} ({lunar_up.error})"
    assert lunar_up.periapsis_m >= 45_000.0
    assert lunar_up.eccentricity < 0.22

    # 2. Earth vacuum orbit-raising transfer burn termination
    orbit_raise = simulate_flight_rk4(
        VACUUM_TRANSFER_SRC,
        VACUUM_TUG_CFG,
        phase="ascent",
        body_id="earth",
        target_alt_m=600_000.0,
        init_state={
            "alt_m": 250_000.0,
            "v_radial_ms": 0.0,
            "v_tangential_ms": 7_755.0,
            "fairing_attached": False,
        },
    )
    assert orbit_raise.success, f"orbit_raise failed: {orbit_raise.outcome} ({orbit_raise.error})"
    assert orbit_raise.apoapsis_m >= 500_000.0

    # 3. Lunar powered descent with steep terrain slope diversion
    lunar_down = simulate_flight_rk4(
        VACUUM_TRANSFER_SRC,
        LUNAR_LANDER_CFG,
        phase="powered_descent",
        body_id="moon",
        terrain_slope_deg=26.0,
    )
    assert lunar_down.success, f"lunar_descent failed: {lunar_down.outcome} ({lunar_down.error})"
    assert lunar_down.final_v_surface_ms <= 7.5

    # 4. Microgravity powered descent on Phobos (requires anchor_grapple below 40 m)
    phobos_down = simulate_flight_rk4(
        VACUUM_TRANSFER_SRC,
        LUNAR_LANDER_CFG,
        phase="powered_descent",
        body_id="phobos",
        terrain_slope_deg=15.0,
    )
    assert phobos_down.success, f"phobos_descent failed: {phobos_down.outcome} ({phobos_down.error})"

    # Verify anchor_grapple armed ONLY above 40 m does NOT satisfy below-40 m requirement
    early_grapple_only_src = """
def step(telem, mem):
    alt = telem["alt_m"]
    vr = telem["v_radial_ms"]
    grapple = alt > 40.0
    thr = 0.0
    if -vr > 1.2:
        thr = telem["min_throttle"]
    return {"throttle": thr, "active_engines": 1, "pitch_deg": 90.0, "anchor_grapple": grapple}
"""
    early_res = simulate_flight_rk4(
        early_grapple_only_src,
        LUNAR_LANDER_CFG,
        phase="powered_descent",
        body_id="phobos",
        init_state={"alt_m": 120.0, "v_radial_ms": -0.8, "v_tangential_ms": 2.5},
        terrain_slope_deg=10.0,
    )
    assert not early_res.success
    assert early_res.outcome == "rud_anchor_missing"


def test_cw_orbital_docking_engine() -> None:
    dock_src = """
import math

def step(telem, mem):
    x = telem["rel_x_m"]
    y = telem["rel_y_m"]
    vx = telem["rel_vx_ms"]
    vy = telem["rel_vy_ms"]
    n = telem["mean_motion_rad_s"]
    max_a = telem["max_rcs_accel_ms2"]
    # Approach along -Y V-bar corridor within 18 deg cone
    y_des = -1.5 if abs(x) < 1.2 else -max(15.0, abs(x) * 4.5)
    vx_des = clamp(-0.08 * x, -0.8, 0.8)
    vy_des = clamp(0.05 * (y_des - y), -1.2, 1.2)
    ax = -3.0 * n * n * x - 2.0 * n * vy + 0.35 * (vx_des - vx)
    ay = 2.0 * n * vx + 0.35 * (vy_des - vy)
    return {
        "thrust_x": clamp(ax / max(0.01, max_a), -1.0, 1.0),
        "thrust_y": clamp(ay / max(0.01, max_a), -1.0, 1.0),
    }
"""
    res = simulate_flight_rk4(
        dock_src,
        VACUUM_TUG_CFG,
        phase="orbital_docking",
        body_id="earth",
        init_state={"rel_x_m": 8.0, "rel_y_m": -60.0, "rel_vx_ms": 0.0, "rel_vy_ms": 0.2},
    )
    assert res.success, f"CW docking failed: {res.outcome} ({res.error})"
    assert res.outcome == "docked"


# ---------------------------------------------------------------------------
# 4. Off-Earth Site Autonomy FDIR Simulator Tests
# ---------------------------------------------------------------------------


def test_site_autonomy_fdir_survives_all_hazards_while_naive_fails() -> None:
    naive_src = "def step_site(telem, mem):\n    return {'enabled': True, 'duty_cycle': 1.0}\n"

    for scenario in SITE_SCENARIOS:
        fdir = simulate_site_autonomy(SITE_AUTONOMY_FDIR_SRC, scenario, ticks=72, seed=42)
        naive = simulate_site_autonomy(naive_src, scenario, ticks=72, seed=42)

        assert isinstance(fdir, SiteAutonomyResult)
        assert fdir.survived, f"FDIR failed scenario={scenario}: {fdir.outcome} hp={fdir.final_health}"
        assert fdir.ticks_completed == 72
        assert fdir.final_health >= 0.90, f"{scenario}: final_health={fdir.final_health}"
        assert fdir.max_bus_temp_k < 395.0, f"{scenario}: exceeded 395 K ({fdir.max_bus_temp_k})"
        assert fdir.min_bus_temp_k > 218.0, f"{scenario}: froze below 218 K ({fdir.min_bus_temp_k})"
        assert fdir.max_ops_per_tick <= SITE_OPS_PER_TICK
        assert fdir.max_mem_bytes <= SITE_MEM_BYTES

        # Naive controller fails every hazard scenario (proving real physical forcing)
        assert not naive.survived, f"Naive unexpectedly survived {scenario}"

    # Verify specific hazard recovery counters
    cme = simulate_site_autonomy(SITE_AUTONOMY_FDIR_SRC, SiteScenarioConfig(scenario="cme_storm", seed=7))
    assert cme.sel_events >= 2
    assert cme.sel_cleared == cme.sel_events

    debris = simulate_site_autonomy(SITE_AUTONOMY_FDIR_SRC, "kessler_debris")
    assert debris.conjunctions_evaded >= 4

    heat_naive = simulate_site_autonomy(naive_src, "high_heat")
    assert heat_naive.max_bus_temp_k > 395.0
    assert heat_naive.outcome == "thermal_runaway"

    night_naive = simulate_site_autonomy(naive_src, "lunar_night")
    assert night_naive.min_bus_temp_k < 218.0
    assert night_naive.outcome == "freeze_damage"


def test_site_autonomy_vm_error_latches_actuators_and_degrades_health() -> None:
    crashing_src = """
def step_site(telem, mem):
    if telem["tick"] >= 5:
        x = 1.0 / 0.0
    return {"enabled": True, "duty_cycle": 1.0}
"""
    res = simulate_site_autonomy(crashing_src, "high_heat", ticks=24)
    assert not res.survived
    assert res.error is not None
    assert "ZeroDivisionError" in res.error


def test_site_autonomy_handles_null_cme_eta_and_optional_keys() -> None:
    prog = compile_vm_program(SITE_AUTONOMY_FDIR_SRC, mode="site")
    mem: dict[str, object] = {}

    # Live server sending cme_eta_ticks=None and omitting optional keys must not crash
    cmd_null = prog.run_step(
        {
            "bus_temp_k": 292.0,
            "env_temp_k": 290.0,
            "battery_pct": 0.90,
            "solar_flux": 1.0,
            "flare_active": False,
            "cme_eta_ticks": None,
            "sel_latched": False,
        },
        mem,
    )
    assert cmd_null["enabled"] is True
    assert cmd_null["duty_cycle"] == pytest.approx(1.0)
    assert prog.last_step_ops <= SITE_OPS_PER_TICK

    # Inbound CME within 2 ticks still sheds load cleanly
    cmd_cme = prog.run_step(
        {
            "bus_temp_k": 292.0,
            "env_temp_k": 290.0,
            "battery_pct": 0.90,
            "solar_flux": 1.0,
            "flare_active": False,
            "cme_eta_ticks": 1.0,
            "sel_latched": False,
        },
        mem,
    )
    assert cmd_cme["duty_cycle"] <= 0.15
    assert cmd_cme["edac_scrub"] is True


@pytest.mark.parametrize("target_alt_m", [220_000.0, 400_000.0, 560_000.0, 620_000.0])
@pytest.mark.parametrize("payload_t", [0.0, 5.0, 13.5])
def test_ascent_and_coupled_booster_across_altitudes_and_payloads(
    target_alt_m: float, payload_t: float
) -> None:
    res = simulate_flight_rk4(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        phase="ascent",
        body_id="earth",
        lat_deg=28.57,
        launch_azimuth_deg=90.0,
        target_alt_m=target_alt_m,
        payload_mass_t=payload_t,
        wind_shear_ms=15.0,
        dispersion_seed=3,
        booster_source=REUSABLE_BOOSTER_LANDING_SRC,
    )
    assert res.success, f"alt={target_alt_m} payload={payload_t} failed: {res.outcome} ({res.error})"
    assert res.outcome == "orbit_inserted"
    assert res.periapsis_m >= 145_000.0
    assert res.eccentricity < 0.22
    assert res.booster_result is not None
    assert res.booster_result.success, (
        f"coupled booster alt={target_alt_m} payload={payload_t} failed: "
        f"{res.booster_result.outcome} ({res.booster_result.error})"
    )
    assert res.booster_result.outcome == "booster_landed"
    assert res.booster_result.final_v_surface_ms <= 3.5
    assert res.booster_result.max_q_pa <= 72_000.0
    assert res.booster_result.max_g_load <= 14.5


def test_reentry_docking_mars_ceres_and_cryo_110kw_fixes() -> None:
    # 1. ATMOSPHERIC_REENTRY_SRC on Earth & Mars
    reentry_cfg = VehicleConfig(
        name="reentry_capsule_mk1",
        stages=(
            StageConfig(
                name="Deorbit-S1",
                propellant="methalox",
                propellant_mass_t=4.0,
                engine_count=2,
                thrust_per_engine_kn=120.0,
                nozzle_expansion_ratio=40.0,
                reusable=True,
                vacuum_built=True,
            ),
        ),
        fairing_diameter_m=3.6,
        fairing_length_m=5.0,
        has_fairing=False,
        bus_dry_mass_t=2.5,
        heatshield_diameter_m=4.2,
        ablator_mass_t=1.2,
        lift_to_drag=0.35,
        has_chutes=True,
    )
    earth_re = simulate_flight_rk4(
        ATMOSPHERIC_REENTRY_SRC,
        reentry_cfg,
        phase="atmospheric_reentry",
        body_id="earth",
        entry_fpa_deg=-2.8,
        dispersion_seed=1,
    )
    assert earth_re.success, f"Earth reentry failed: {earth_re.outcome} ({earth_re.error})"
    assert earth_re.final_v_surface_ms <= 8.0

    mars_re = simulate_flight_rk4(
        ATMOSPHERIC_REENTRY_SRC,
        reentry_cfg,
        phase="atmospheric_reentry",
        body_id="mars",
        entry_fpa_deg=-4.5,
        dispersion_seed=1,
    )
    assert mars_re.success, f"Mars reentry failed: {mars_re.outcome} ({mars_re.error})"

    # 2. ORBITAL_DOCKING_SRC + relative speed_ms in orbital_docking telemetry (not orbital ~7700 m/s)
    dock_res = simulate_flight_rk4(
        ORBITAL_DOCKING_SRC,
        VACUUM_TUG_CFG,
        phase="orbital_docking",
        body_id="earth",
        init_state={"rel_x_m": 12.0, "rel_y_m": -65.0, "rel_vx_ms": 0.15, "rel_vy_ms": 0.25},
        record_trace=True,
        trace_stride=1,
    )
    assert dock_res.success and dock_res.outcome == "docked"
    assert dock_res.trace and max(pt["speed_ms"] for pt in dock_res.trace) < 10.0

    # 3. Mars and Ceres VACUUM_TRANSFER_SRC ascent & powered_descent + Mars atmospheric drag
    for body_name in ("mars", "belt_ceres"):
        up = simulate_flight_rk4(
            VACUUM_TRANSFER_SRC,
            LUNAR_LANDER_CFG,
            phase="ascent",
            body_id=body_name,
        )
        assert up.success, f"{body_name} ascent failed: {up.outcome} ({up.error})"

        down = simulate_flight_rk4(
            VACUUM_TRANSFER_SRC,
            LUNAR_LANDER_CFG,
            phase="powered_descent",
            body_id=body_name,
            terrain_slope_deg=12.0,
        )
        assert down.success, f"{body_name} powered_descent failed: {down.outcome} ({down.error})"

    # Mars powered_descent applies atmospheric drag when rho > 0 (max_q_pa > 0)
    mars_drag = simulate_flight_rk4(
        "def step(telem, mem):\n    return {'throttle': 0.0, 'pitch_deg': 90.0}\n",
        LUNAR_LANDER_CFG,
        phase="powered_descent",
        body_id="mars",
        init_state={"alt_m": 8_000.0, "v_radial_ms": -50.0, "v_tangential_ms": 900.0},
        max_time_s=30.0,
    )
    assert mars_drag.max_q_pa > 0.0

    # 4. SITE_AUTONOMY_FDIR_SRC cryocooler_kw cap raised to <= 110 kW (exceeding old 58 kW cap under severe boiloff)
    site_prog = compile_vm_program(SITE_AUTONOMY_FDIR_SRC, mode="site")
    cmd_cryo = site_prog.run_step(
        {
            "bus_temp_k": 292.0,
            "env_temp_k": 290.0,
            "battery_pct": 0.90,
            "solar_flux": 1.0,
            "lh2_ullage_kpa": 260.0,
            "lox_ullage_kpa": 240.0,
        },
        {},
    )
    assert 58.0 < cmd_cryo["cryocooler_kw"] <= 110.0

    # Lunar night eclipse conserves battery when nuclear power is insufficient
    cmd_night = site_prog.run_step(
        {
            "bus_temp_k": 265.0,
            "env_temp_k": 100.0,
            "battery_pct": 0.65,
            "solar_flux": 0.0,
            "nuclear_gen_kw": 0.0,
        },
        {},
    )
    assert cmd_night["duty_cycle"] == 0.0

