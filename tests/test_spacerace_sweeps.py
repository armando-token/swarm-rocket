"""Fast deterministic multi-core tests for Space Race pre-flight HITL & porkchop workbench."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from swarm_rocket.spacerace.astro import (
    AU_KM,
    MU_EARTH,
    MU_SUN,
    PLANETARY_BODIES,
    KeplerianElements,
    compute_porkchop,
)
from swarm_rocket.spacerace.flight_programs import (
    REUSABLE_BOOSTER_LANDING_SRC,
    SITE_AUTONOMY_FDIR_SRC,
    STARTER_LEO_ASCENT_SRC,
    VACUUM_TRANSFER_SRC,
)
from swarm_rocket.spacerace.rk4_twin import LUNAR_LANDER_CFG, STARTER_LIFTER_MK1_CFG
from swarm_rocket.spacerace.sweep_workbench import (
    DEFAULT_BODY_EPHEMERIDES,
    DEFAULT_SITE_REGIMES,
    HITL_AUTONOMY_COST_USD,
    HITL_FLIGHT_COST_USD,
    PorkchopTarget,
    build_arg_parser,
    format_markdown_summary,
    main,
    resolve_output_paths,
    run_porkchop_sweep,
    run_rk4_monte_carlo_sweep,
    run_site_fdir_sweep,
)

# ---------------------------------------------------------------------------
# 1. RK4 Monte Carlo Pre-Flight Sweep Tests
# ---------------------------------------------------------------------------


def test_rk4_monte_carlo_sweep_nominal_and_hitl_gate():
    report = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        seeds=24,
        workers=4,
        base_seed=1000,
        wind_shear_range_ms=(0.0, 26.0),
        azimuth_jitter_deg=2.0,
    )

    assert report.lint_ok is True
    assert report.lint_errors == ()
    assert report.seeds_requested == 24
    assert report.seeds_run == 24
    assert report.passed + report.failed == 24
    assert report.pass_rate >= 0.98
    assert report.hitl_ready is True
    assert report.hitl_cost_usd == HITL_FLIGHT_COST_USD
    assert report.workers_used == 4

    # Metric distribution ordering & physical sanity (Earth -> LEO)
    for metric in (
        report.apoapsis_m,
        report.periapsis_m,
        report.delta_v_ms,
        report.remaining_dv_ms,
        report.max_q_pa,
        report.max_g_load,
    ):
        assert metric.count == 24
        assert metric.min <= metric.p05 <= metric.median <= metric.p95 <= metric.max

    assert report.periapsis_m.min > 145_000.0
    assert report.apoapsis_m.median > 180_000.0
    assert 8_000.0 <= report.delta_v_ms.median <= 12_000.0
    assert 0.0 < report.max_q_pa.max < 54_000.0
    assert report.max_g_load.max < 13.0

    # Strict JSON serialization round-trip
    as_dict = report.to_dict(include_per_seed=True)
    encoded = json.dumps(as_dict, allow_nan=False)
    decoded = json.loads(encoded)
    assert decoded["hitl_ready"] is True
    assert len(decoded["per_seed"]) == 24


def test_rk4_monte_carlo_multi_worker_determinism():
    r_single = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        seeds=16,
        workers=1,
        base_seed=500,
    )
    r_proc = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        seeds=16,
        workers=4,
        base_seed=500,
        executor="process",
    )
    r_thread = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        seeds=16,
        workers=4,
        base_seed=500,
        executor="thread",
    )

    assert r_single.workers_used == 1
    assert r_proc.workers_used == 4
    assert r_thread.workers_used == 4

    for other in (r_proc, r_thread):
        assert other.pass_rate == r_single.pass_rate
        assert other.passed == r_single.passed
        assert other.failed == r_single.failed
        assert other.hitl_ready == r_single.hitl_ready
        assert other.outcome_counts == r_single.outcome_counts
        assert other.apoapsis_m == r_single.apoapsis_m
        assert other.periapsis_m == r_single.periapsis_m
        assert other.delta_v_ms == r_single.delta_v_ms
        assert other.remaining_dv_ms == r_single.remaining_dv_ms
        assert other.max_q_pa == r_single.max_q_pa
        assert other.per_seed == r_single.per_seed
        assert other.worst_case_failures == r_single.worst_case_failures


def test_rk4_sweep_lint_failure_blocks_hitl_gate():
    illegal_src = """
import os

def step(telem, mem):
    return {"throttle": 1.0, "pitch_deg": 90.0}
"""
    report = run_rk4_monte_carlo_sweep(
        illegal_src,
        STARTER_LIFTER_MK1_CFG,
        seeds=16,
        workers=4,
    )
    assert report.lint_ok is False
    assert len(report.lint_errors) >= 1
    assert report.seeds_run == 0
    assert report.pass_rate == 0.0
    assert report.hitl_ready is False
    assert report.outcome_counts == {"lint_error": 16}
    assert len(report.worst_case_failures) == 1
    assert report.worst_case_failures[0].outcome == "lint_error"


def test_rk4_sweep_failing_controller_diagnostics_and_gate_block():
    bad_controller_src = """
def step(telem, mem):
    # Immediate shutdown -> guaranteed suborbital failure, valid VM syntax
    return {"throttle": 0.0, "pitch_deg": 90.0}
"""
    report = run_rk4_monte_carlo_sweep(
        bad_controller_src,
        STARTER_LIFTER_MK1_CFG,
        seeds=12,
        workers=4,
        base_seed=777,
    )
    assert report.lint_ok is True
    assert report.seeds_run == 12
    assert report.pass_rate == 0.0
    assert report.failed == 12
    assert report.hitl_ready is False
    assert len(report.worst_case_failures) == 12
    assert all(d.outcome != "orbit_inserted" for d in report.worst_case_failures)
    assert any("pass_rate" in reason for reason in report.hitl_gate_reasons)

    md = format_markdown_summary(report)
    assert "BLOCKED (DO NOT PAY $2,000 HITL)" in md
    assert "Worst-Case RK4 Failures" in md


def test_rk4_sweep_dict_vehicle_and_coupled_booster():
    custom_vehicle_dict = {
        "name": "starter_dict_cfg",
        "stages": [
            {
                "name": "S1",
                "propellant": "methalox",
                "propellant_mass_t": 410.0,
                "engine_count": 9,
                "thrust_per_engine_kn": 890.0,
                "nozzle_expansion_ratio": 16.0,
                "reusable": True,
            },
            {
                "name": "S2",
                "propellant": "hydrolox",
                "propellant_mass_t": 110.0,
                "engine_count": 2,
                "thrust_per_engine_kn": 580.0,
                "nozzle_expansion_ratio": 78.0,
                "reusable": False,
            },
        ],
        "fairing": {"diameter_m": 4.8, "length_m": 12.5, "mass_t": 1.8, "max_q_pa": 54_000.0},
        "bus_dry_mass_t": 1.2,
    }
    report = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        custom_vehicle_dict,
        seeds=8,
        workers=4,
        booster_source=REUSABLE_BOOSTER_LANDING_SRC,
    )
    assert report.vehicle_name == "starter_dict_cfg"
    assert report.lint_ok is True
    assert report.booster_lint_ok is True
    assert report.pass_rate == 1.0
    assert report.booster_pass_rate is not None
    assert 0.0 <= report.booster_pass_rate <= 1.0


# ---------------------------------------------------------------------------
# 2. Off-Earth Site FDIR Stress Sweep Tests
# ---------------------------------------------------------------------------


def test_site_fdir_sweep_regimes_and_multi_worker_determinism():
    s_single = run_site_fdir_sweep(
        SITE_AUTONOMY_FDIR_SRC,
        seeds=4,
        workers=1,
        base_seed=2100,
    )
    s_parallel = run_site_fdir_sweep(
        SITE_AUTONOMY_FDIR_SRC,
        seeds=4,
        workers=4,
        base_seed=2100,
        executor="process",
    )

    assert s_parallel.lint_ok is True
    assert s_parallel.scenarios == DEFAULT_SITE_REGIMES
    assert s_parallel.seeds_per_scenario == 4
    assert s_parallel.total_runs == 4 * len(DEFAULT_SITE_REGIMES)
    assert s_parallel.pass_rate == 1.0
    assert s_parallel.hitl_ready is True
    assert s_parallel.hitl_cost_usd == HITL_AUTONOMY_COST_USD
    assert s_parallel.workers_used == 4

    # Verify exact multi-worker determinism
    assert s_parallel.pass_rate == s_single.pass_rate
    assert s_parallel.by_scenario == s_single.by_scenario
    assert s_parallel.per_run == s_single.per_run

    # Verify every hazard regime is exercised cleanly
    for regime in ("lunar_night", "cme_storm", "high_heat", "cryo_boiloff", "combined_stress"):
        sc = s_parallel.by_scenario[regime]
        assert sc.runs == 4
        assert sc.survived == 4
        assert sc.max_bus_temp_k < 395.0
        assert sc.min_bus_temp_k > 218.0
    assert s_parallel.by_scenario["cme_storm"].sel_events_total > 0
    assert (
        s_parallel.by_scenario["cme_storm"].sel_cleared_total
        == s_parallel.by_scenario["cme_storm"].sel_events_total
    )


def test_site_fdir_sweep_catches_lint_error_and_unsafe_controller():
    bad_syntax_site = """
def step_site(telem, mem):
    x = [i for i in range(5)]
    return {"enabled": True}
"""
    lint_fail = run_site_fdir_sweep(bad_syntax_site, seeds=2, workers=2)
    assert lint_fail.lint_ok is False
    assert lint_fail.hitl_ready is False
    assert lint_fail.total_runs == 0

    reckless_site = """
def step_site(telem, mem):
    # Stows radiator during high heat and ignores SEL latch -> guaranteed failure
    return {
        "enabled": True,
        "duty_cycle": 1.0,
        "heater_kw": 90.0,
        "cryocooler_kw": 0.0,
        "coolant_loop": "stowed",
        "edac_scrub": False,
        "avionics_power_cycle": False,
    }
"""
    fail_report = run_site_fdir_sweep(
        reckless_site,
        seeds=3,
        workers=2,
        scenarios=("high_heat", "cme_storm"),
    )
    assert fail_report.lint_ok is True
    assert fail_report.pass_rate < 0.98
    assert fail_report.hitl_ready is False
    assert len(fail_report.worst_case_failures) >= 1


# ---------------------------------------------------------------------------
# 3. Multi-Target Parallel Lambert Porkchop Sweep Tests
# ---------------------------------------------------------------------------


def test_porkchop_sweep_multi_target_determinism_and_ranking():
    dep_ticks = np.linspace(0.0, 2400.0, 32)
    tof_grid = np.linspace(2400.0, 12000.0, 24)

    p_single = run_porkchop_sweep(
        ["mars", "venus", "belt_ceres"],
        dep_ticks,
        tof_grid,
        workers=1,
        top_k_per_target=5,
        top_k_global=10,
    )
    p_parallel = run_porkchop_sweep(
        ["mars", "venus", "belt_ceres"],
        dep_ticks,
        tof_grid,
        workers=8,
        top_k_per_target=5,
        top_k_global=10,
        executor="process",
    )

    assert p_parallel.targets == ("mars", "venus", "belt_ceres")
    assert p_parallel.total_lambert_solves == 3 * 32 * 24
    assert p_parallel.workers_used > 1
    assert p_parallel.best_window == p_single.best_window
    assert p_parallel.ranked_windows == p_single.ranked_windows

    # Exact bit-for-bit matrix equality between 1 worker and 8 sharded workers
    for tid in p_parallel.targets:
        assert np.array_equal(
            p_parallel.by_target[tid].dv_total_matrix_kms,
            p_single.by_target[tid].dv_total_matrix_kms,
        )
        assert np.array_equal(
            p_parallel.by_target[tid].c3_matrix_km2_s2,
            p_single.by_target[tid].c3_matrix_km2_s2,
        )

    # Physical sanity for Earth -> Mars Hohmann-adjacent window
    mars_best = p_parallel.by_target["mars"].best_window
    assert 4.5 <= mars_best.dv_total_kms <= 7.5
    assert 6.0 <= mars_best.c3_km2_s2 <= 25.0
    assert mars_best.arrive_tick > mars_best.depart_tick

    # Global ranking monotonically sorted by (score, dv_total_kms, tof_hours)
    keys = [(w.score, w.dv_total_kms, w.tof_hours) for w in p_parallel.ranked_windows]
    assert keys == sorted(keys)


def test_porkchop_sweep_custom_catalog_and_geocentric_moon():
    # Geocentric Earth LEO -> Moon porkchop (48..144 h TOF)
    moon_res = run_porkchop_sweep(
        ["moon"],
        departure_ticks=np.linspace(0.0, 120.0, 16),
        tof_grid_hours=np.linspace(60.0, 144.0, 16),
        workers=4,
    )
    assert moon_res.by_target["moon"].mu_central_km3_s2 == MU_EARTH
    assert 2.5 <= moon_res.best_window.dv_total_kms <= 6.5

    # Dict / PorkchopTarget spec matching GET /v1/catalog node schema
    custom_target = PorkchopTarget(
        target_id="nea_apophis",
        arrive_elements=KeplerianElements(
            semi_major_axis_km=0.9224 * AU_KM,
            eccentricity=0.1912,
            inclination_deg=3.331,
            lon_asc_node_deg=204.446,
            arg_periapsis_deg=126.402,
            mean_anomaly_epoch_deg=245.0,
            parent_body="Sun",
        ),
        mu_central_km3_s2=MU_SUN,
    )
    catalog_dict_target = {
        "node_id": "custom_mars_node",
        "orbital_elements": {
            "semi_major_axis_km": 1.523679 * AU_KM,
            "eccentricity": 0.0934,
            "inclination_deg": 1.850,
            "lon_asc_node_deg": 49.558,
            "arg_periapsis_deg": 286.502,
            "mean_anomaly_epoch_deg": 19.373,
        },
    }
    res = run_porkchop_sweep(
        [custom_target, catalog_dict_target],
        departure_ticks=np.linspace(0.0, 1000.0, 12),
        tof_grid_hours=np.linspace(2500.0, 9000.0, 12),
        workers=4,
    )
    assert set(res.targets) == {"nea_apophis", "custom_mars_node"}
    assert res.total_lambert_solves == 2 * 12 * 12


# ---------------------------------------------------------------------------
# 4. CLI, Output Files & Runtime Budget Tests
# ---------------------------------------------------------------------------


def test_cli_flags_and_all_mode_outputs(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    # Verify official CLI flag parsing including --seeds 100 --workers 8 --out <path>
    parser = build_arg_parser()
    parsed = parser.parse_args(
        ["--mode", "all", "--seeds", "100", "--workers", "8", "--out", str(tmp_path / "bench.json")]
    )
    assert parsed.mode == "all"
    assert parsed.seeds == 100
    assert parsed.workers == 8

    # Verify resolve_output_paths handles .json, .md, stem, and directory cleanly
    assert resolve_output_paths(tmp_path / "a.json") == (tmp_path / "a.json", tmp_path / "a.md")
    assert resolve_output_paths(tmp_path / "b.md") == (tmp_path / "b.json", tmp_path / "b.md")
    assert resolve_output_paths(tmp_path / "c") == (tmp_path / "c.json", tmp_path / "c.md")
    assert resolve_output_paths(tmp_path) == (tmp_path / "sweep_report.json", tmp_path / "sweep_report.md")

    # End-to-end --mode all invocation
    out_file = tmp_path / "preflight_report.json"
    rc = main(
        [
            "--mode",
            "all",
            "--seeds",
            "16",
            "--site-seeds",
            "4",
            "--workers",
            "4",
            "--depart-steps",
            "12",
            "--tof-steps",
            "10",
            "--out",
            str(out_file),
            "--strict-gate",
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "READY FOR $2,000 HITL" in captured.out
    assert "READY FOR $750 AUTONOMY STAND" in captured.out
    assert "Multi-Target Lambert Porkchop Sweep" in captured.out

    json_path, md_path = resolve_output_paths(out_file)
    assert json_path.exists() and md_path.exists()

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["mode"] == "all"
    assert payload["hitl_ready"] is True
    assert payload["rk4"]["seeds_run"] == 16
    assert payload["rk4"]["hitl_ready"] is True
    assert payload["site"]["hitl_ready"] is True
    assert payload["porkchop"]["total_lambert_solves"] == 3 * 12 * 10
    assert len(payload["porkchop"]["ranked_windows"]) >= 1

    md_text = md_path.read_text(encoding="utf-8")
    assert "# Space Race Pre-Flight HITL & Porkchop Workbench Summary" in md_text
    assert "| Apoapsis (km) |" in md_text
    assert "| `lunar_night` |" in md_text


def test_cli_module_subprocess_and_strict_gate_exit(tmp_path: Path):
    # Verify `python -m swarm_rocket.spacerace.sweep_workbench --seeds 100` runs cleanly
    out_stem = tmp_path / "porkchop_cli"
    t0 = time.perf_counter()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "swarm_rocket.spacerace.sweep_workbench",
            "--mode",
            "porkchop",
            "--seeds",
            "100",
            "--workers",
            "4",
            "--depart-steps",
            "10",
            "--tof-steps",
            "10",
            "--format",
            "json",
            "--out",
            str(out_stem),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    assert (time.perf_counter() - t0) < 10.0
    parsed = json.loads(proc.stdout)
    assert parsed["mode"] == "porkchop"
    assert parsed["porkchop"]["total_lambert_solves"] == 300
    assert (tmp_path / "porkchop_cli.json").exists()
    assert (tmp_path / "porkchop_cli.md").exists()

    # Verify --strict-gate returns exit code 2 on a failing flight script
    bad_script = tmp_path / "bad_ascent.py"
    bad_script.write_text(
        'def step(telem, mem):\n    return {"throttle": 0.0, "pitch_deg": 90.0}\n',
        encoding="utf-8",
    )
    rc = main(
        [
            "--mode",
            "rk4",
            "--source",
            str(bad_script),
            "--seeds",
            "4",
            "--workers",
            "2",
            "--strict-gate",
        ]
    )
    assert rc == 2


def test_porkchop_matches_astro_direct_and_tof_weighting():
    dep_ticks = np.linspace(100.0, 1500.0, 20)
    tof_grid = np.linspace(3000.0, 9000.0, 16)

    direct = compute_porkchop(
        DEFAULT_BODY_EPHEMERIDES["earth"],
        DEFAULT_BODY_EPHEMERIDES["mars"],
        dep_ticks,
        tof_grid,
        MU_SUN,
        depart_mu_km3_s2=MU_EARTH,
        depart_parking_r_km=PLANETARY_BODIES["earth"].parking_radius_km,
        arrive_mu_km3_s2=PLANETARY_BODIES["mars"].mu_km3_s2,
        arrive_parking_r_km=PLANETARY_BODIES["mars"].parking_radius_km,
    )
    swept = run_porkchop_sweep(["mars"], dep_ticks, tof_grid, workers=4)
    assert np.allclose(
        swept.by_target["mars"].dv_total_matrix_kms,
        direct.dv_total_kms,
        rtol=1e-11,
        atol=1e-11,
    )

    # Heavy TOF weighting selects a strictly shorter-or-equal TOF window
    weighted = run_porkchop_sweep(
        ["mars"],
        dep_ticks,
        tof_grid,
        workers=2,
        tof_weight_kms_per_day=0.05,
    )
    assert weighted.best_window.tof_hours <= swept.best_window.tof_hours
    assert weighted.best_window.score >= weighted.best_window.dv_total_kms


def test_corridor_clamping_weather_override_and_validation_errors():
    res = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        seeds=6,
        workers=2,
        launch_azimuth_deg=45.0,
        azimuth_jitter_deg=15.0,
        min_azimuth_deg=40.0,
        max_azimuth_deg=50.0,
        wind_shear_range_ms=(5.0, 15.0),
        weather_override_prob=1.0,
    )
    assert res.seeds_run == 6
    assert all(40.0 <= o.launch_azimuth_deg <= 50.0 for o in res.per_seed)
    assert all(o.weather_override is True for o in res.per_seed)

    # Verify spawn multiprocessing picklability on a lightweight porkchop grid
    spawned = run_porkchop_sweep(
        ["mars", "venus"],
        departure_ticks=np.linspace(0.0, 1000.0, 8),
        tof_grid_hours=np.linspace(3000.0, 8000.0, 8),
        workers=2,
        mp_context="spawn",
    )
    assert spawned.workers_used == 2
    assert spawned.total_lambert_solves == 128

    # Validation guardrails
    with pytest.raises(ValueError, match="seeds"):
        run_rk4_monte_carlo_sweep(STARTER_LEO_ASCENT_SRC, seeds=0, workers=1)
    with pytest.raises(ValueError, match="Unknown site scenario"):
        run_site_fdir_sweep(SITE_AUTONOMY_FDIR_SRC, seeds=1, workers=1, scenarios=("invalid_regime",))
    with pytest.raises(ValueError, match="Duplicate porkchop target_id"):
        run_porkchop_sweep(["mars", "mars"], [0.0, 100.0], [3000.0, 4000.0], workers=1)
    with pytest.raises(ValueError, match="Unknown porkchop target"):
        run_porkchop_sweep(["pluto_unknown"], [0.0, 100.0], [3000.0, 4000.0], workers=1)
    with pytest.raises(ValueError, match="Unsupported executor"):
        run_porkchop_sweep(["mars"], [0.0, 100.0], [3000.0, 4000.0], workers=2, executor="invalid")  # type: ignore[arg-type]


def test_rk4_sweep_coupled_booster_gating_and_catalog_cli_options(tmp_path: Path) -> None:
    # 1. hitl_ready MUST fail when coupled booster fails, even if primary ascent is 100%
    failing_booster_src = """
def step(telem, mem):
    return {"throttle": 0.0, "pitch_deg": 90.0}
"""
    blocked = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        seeds=4,
        workers=2,
        booster_source=failing_booster_src,
    )
    assert blocked.pass_rate == 1.0
    assert blocked.booster_pass_rate == 0.0
    assert blocked.hitl_ready is False
    assert any("booster_pass_rate" in r for r in blocked.hitl_gate_reasons)

    # 2. Light payload (0 t) & high LEO (620 km) coupled ascent+booster sweep passes HITL gate
    high_leo = run_rk4_monte_carlo_sweep(
        STARTER_LEO_ASCENT_SRC,
        STARTER_LIFTER_MK1_CFG,
        target_alt_m=620_000.0,
        payload_mass_t=0.0,
        seeds=4,
        workers=2,
        booster_source=REUSABLE_BOOSTER_LANDING_SRC,
    )
    assert high_leo.pass_rate == 1.0
    assert high_leo.booster_pass_rate == 1.0
    assert high_leo.hitl_ready is True

    # 3. --catalog CLI + origin_node + cargo + kits + transfer_mode + entry_fpa_deg + Land-Anywhere
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(
        json.dumps(
            {
                "earth_spaceports": [
                    {
                        "id": "earth_kourou",
                        "name": "Kourou",
                        "lat_deg": 5.24,
                        "lon_deg": -52.77,
                        "elevation_m": 15.0,
                        "min_azimuth_deg": 350.0,
                        "max_azimuth_deg": 95.0,
                    }
                ],
                "kits": [{"id": "kit_miner", "mass_t": 2.5}],
                "nodes": [
                    {"id": "shackleton_rim", "body_id": "moon", "lat_deg": -89.4, "lon_deg": 122.0}
                ],
            }
        ),
        encoding="utf-8",
    )

    out_json = tmp_path / "catalog_rk4.json"
    rc = main(
        [
            "--mode",
            "rk4",
            "--catalog",
            str(catalog_path),
            "--origin-node",
            "earth_kourou",
            "--payload-mass",
            "2.0",
            "--cargo",
            '{"structural_parts": 1.5}',
            "--kits",
            "kit_miner",
            "--transfer-mode",
            "lambert",
            "--entry-fpa",
            "-4.2",
            "--seeds",
            "2",
            "--workers",
            "1",
            "--out",
            str(out_json),
        ]
    )
    assert rc == 0
    rep = json.loads(out_json.read_text(encoding="utf-8"))["rk4"]
    mp = rep["mission_params"]
    assert mp["origin_node"] == "earth_kourou"
    assert mp["cargo_mass_t"] == pytest.approx(1.5)
    assert mp["kits_mass_t"] == pytest.approx(2.5)
    assert mp["effective_payload_mass_t"] == pytest.approx(6.0)
    assert mp["transfer_mode"] == "lambert"
    assert mp["entry_fpa_deg"] == pytest.approx(-4.2)
    assert rep["hitl_ready"] is True

    # Land-Anywhere powered_descent sweep using target_body / target_lat_deg / target_lon_deg
    la_sweep = run_rk4_monte_carlo_sweep(
        VACUUM_TRANSFER_SRC,
        LUNAR_LANDER_CFG,
        phase="powered_descent",
        target_body="moon",
        target_lat_deg=-89.4,
        target_lon_deg=122.0,
        seeds=2,
        workers=1,
    )
    assert la_sweep.body_id == "moon"
    assert la_sweep.target_body == "moon"
    assert la_sweep.target_lat_deg == pytest.approx(-89.4)
    assert la_sweep.pass_rate == 1.0

