"""Unit and performance tests for Phase 3 core spatial & swarm libraries (Milestone 5A)."""

from __future__ import annotations

import math
import time
from pathlib import Path

import pytest

from swarm_rocket.orbital_guidance import (
    EARTH,
    MOON,
    GravityTurnController,
    PEGLiteMPCController,
    SuicideBurnController,
    VehicleState2D,
    aerobraking_thermal_profile,
    circular_speed,
    escape_speed,
    hohmann_vs_bielliptic_transfer,
    hyperbolic_excess_and_oberth,
    orbital_elements_from_apsides,
    orbital_elements_from_state,
    step_vehicle_rk4,
    synodic_window,
    vis_viva_speed,
)
from swarm_rocket.propulsion_opt import (
    DEFAULT_ENGINE_CATALOG,
    G0_MS2,
    MissionPropulsionSpec,
    optimize_propulsion,
)
from swarm_rocket.swarm_fleet import (
    FleetAgent,
    FleetArchiveStore,
    FleetTask,
    assign_hungarian,
    run_cbba,
)
from swarm_rocket.verified_archive import UnverifiedEntryError, VerifiedArchive


# ---------------------------------------------------------------------------
# 1. propulsion_opt.py tests
# ---------------------------------------------------------------------------


def test_propulsion_catalog_has_all_five_classes() -> None:
    expected = {"Kerolox", "Methalox", "Hydrolox", "NTR", "SEP"}
    assert expected.issubset(DEFAULT_ENGINE_CATALOG.keys())
    for name in expected:
        eng = DEFAULT_ENGINE_CATALOG[name]
        assert eng.isp_s > 0.0
        assert eng.twr_engine > 0.0
        assert 0.0 < eng.structural_ratio < 0.5
        assert eng.cost_per_kg > 0.0
        assert eng.density_kg_m3 > 0.0


def test_propulsion_multistage_tsiolkovsky_and_twr_constraints() -> None:
    spec = MissionPropulsionSpec(
        payload_mass_kg=5000.0,
        delta_v_req_ms=9300.0,
        delta_v_grav_ms=1100.0,
        delta_v_drag_ms=250.0,
        stage_counts=(1, 2, 3),
        twr_min_first=1.25,
        twr_max_first=2.10,
        twr_min_upper=0.55,
        twr_max_upper=1.50,
        q_max_pa=35_000.0,
    )
    res = optimize_propulsion(spec)
    assert res.feasible is True
    assert res.num_stages >= 2
    assert res.total_delta_v_ms >= spec.total_delta_v_required_ms - 1e-2
    assert res.estimated_max_q_pa <= spec.q_max_pa + 1.0

    # Verify Tsiolkovsky & TWR per stage
    dv_check = 0.0
    for idx, st in enumerate(res.stages):
        lo, hi = spec.twr_bounds_for_stage(idx, res.num_stages)
        assert lo - 1e-4 <= st.twr <= hi + 1e-4
        tsiolkovsky_dv = st.isp_s * G0_MS2 * math.log(st.m0_kg / st.mf_kg)
        assert tsiolkovsky_dv == pytest.approx(st.delta_v_ms, rel=1e-4)
        dv_check += tsiolkovsky_dv
    assert dv_check >= spec.total_delta_v_required_ms - 1e-2

    # Multi-stage must beat single-stage for high orbital delta-v
    s1_res = optimize_propulsion(
        MissionPropulsionSpec(
            payload_mass_kg=spec.payload_mass_kg,
            delta_v_req_ms=spec.delta_v_req_ms,
            delta_v_grav_ms=spec.delta_v_grav_ms,
            delta_v_drag_ms=spec.delta_v_drag_ms,
            stage_counts=(1,),
        )
    )
    assert (not s1_res.feasible) or (res.m0_kg < s1_res.m0_kg)


def test_propulsion_heat_shield_isru_cost_and_latency() -> None:
    base_spec = MissionPropulsionSpec(
        payload_mass_kg=2500.0,
        delta_v_req_ms=7800.0,
        delta_v_grav_ms=900.0,
        delta_v_drag_ms=200.0,
        stage_counts=(2, 3),
    )
    hs_spec = MissionPropulsionSpec(
        payload_mass_kg=2500.0,
        delta_v_req_ms=7800.0,
        delta_v_grav_ms=900.0,
        delta_v_drag_ms=200.0,
        stage_counts=(2, 3),
        heat_shield_mass_fraction=0.15,
    )
    r_base = optimize_propulsion(base_spec)
    r_hs = optimize_propulsion(hs_spec)
    assert r_base.feasible and r_hs.feasible
    assert r_hs.stages[-1].heat_shield_mass_kg == pytest.approx(2500.0 * 0.15)
    assert r_hs.m0_kg > r_base.m0_kg

    # Reusable + ISRU filter must restrict to Methalox / NTR
    isru_spec = MissionPropulsionSpec(
        payload_mass_kg=2000.0,
        delta_v_req_ms=6500.0,
        delta_v_grav_ms=700.0,
        stage_counts=(2,),
        require_reusable=True,
        require_isru=True,
    )
    r_isru = optimize_propulsion(isru_spec)
    assert r_isru.feasible
    for st in r_isru.stages:
        assert DEFAULT_ENGINE_CATALOG[st.engine_class].reusable
        assert DEFAULT_ENGINE_CATALOG[st.engine_class].isru_compatible

    # Warm convergence latency MUST be < 10 ms
    warm_times_ms = []
    for _ in range(5):
        r = optimize_propulsion(base_spec)
        assert r.feasible
        warm_times_ms.append(r.solve_time_ms)
    assert sorted(warm_times_ms)[2] < 10.0  # median warm < 10 ms


# ---------------------------------------------------------------------------
# 2. orbital_guidance.py tests
# ---------------------------------------------------------------------------


def test_astrodynamics_vis_viva_elements_oberth_and_synodic() -> None:
    r_leo = EARTH.radius_m + 200_000.0
    v_c = circular_speed(r_leo, EARTH.mu_m3_s2)
    assert vis_viva_speed(r_leo, r_leo, EARTH.mu_m3_s2) == pytest.approx(v_c, rel=1e-9)
    assert vis_viva_speed(r_leo, float("inf"), EARTH.mu_m3_s2) == pytest.approx(
        escape_speed(r_leo, EARTH.mu_m3_s2), rel=1e-9
    )

    elems_state = orbital_elements_from_state((0.0, r_leo), (-v_c * 1.1, 0.0), EARTH.mu_m3_s2)
    elems_aps = orbital_elements_from_apsides(elems_state.r_p_m, elems_state.r_a_m, EARTH.mu_m3_s2)
    assert elems_state.semi_major_axis_m == pytest.approx(elems_aps.semi_major_axis_m, rel=1e-7)
    assert elems_state.eccentricity == pytest.approx(elems_aps.eccentricity, rel=1e-7)
    assert elems_state.specific_energy_j_kg < 0.0

    # Oberth effect: periapsis burn saves significant delta-v vs free-space burn
    ob_low = hyperbolic_excess_and_oberth(r_leo, 3500.0, EARTH.mu_m3_s2)
    ob_high = hyperbolic_excess_and_oberth(r_leo * 2.0, 3500.0, EARTH.mu_m3_s2)
    assert ob_low.oberth_savings_ms > 1000.0
    assert ob_low.dv_oberth_ms < ob_low.dv_without_oberth_ms
    assert ob_low.oberth_savings_ms > ob_high.oberth_savings_ms

    # Earth -> Mars synodic period ~ 780 days (~6.74e7 s)
    au = 1.495978707e11
    mu_sun = 1.32712440018e20
    syn = synodic_window(1.0 * au, 1.523679 * au, mu_sun, current_phase_rad=0.2)
    assert 6.5e7 < syn.synodic_period_s < 7.0e7
    assert 0.0 <= syn.wait_time_s < syn.synodic_period_s


def test_hohmann_vs_bielliptic_threshold_and_latency() -> None:
    r1 = EARTH.radius_m + 200_000.0

    # Below 11.94 -> Hohmann wins
    plan_low = hohmann_vs_bielliptic_transfer(r1, r1 * 5.0, EARTH.mu_m3_s2)
    assert plan_low.strategy == "hohmann"
    assert plan_low.total_dv_ms == pytest.approx(plan_low.hohmann_dv_ms, rel=1e-9)
    assert plan_low.solve_time_ms < 0.5

    # Above 11.94 (e.g. 14.0 and 25.0) -> Bi-Elliptic strictly beats Hohmann
    for ratio in (14.0, 25.0):
        plan_hi = hohmann_vs_bielliptic_transfer(r1, r1 * ratio, EARTH.mu_m3_s2)
        assert plan_hi.strategy == "bi_elliptic"
        assert plan_hi.bi_elliptic_dv_ms < plan_hi.hohmann_dv_ms
        assert plan_hi.solve_time_ms < 0.5


def test_gravity_turn_respects_max_q_limit() -> None:
    q_limit = 28_000.0
    ctrl = GravityTurnController(
        body=EARTH,
        target_altitude_m=200_000.0,
        q_max_pa=q_limit,
        min_throttle=0.20,
    )
    # High-TWR rocket that would exceed q_limit without throttling
    state = VehicleState2D.from_altitude_velocity(
        altitude_m=0.0,
        v_radial_ms=0.0,
        v_tangential_ms=0.0,
        mass_kg=100_000.0,
        body=EARTH,
    )
    max_q_seen = 0.0
    step_times_ms = []
    saw_limiting = False
    for _ in range(180):
        cmd = ctrl.step(state)
        step_times_ms.append(cmd.solve_time_ms)
        if "maxq" in cmd.mode:
            saw_limiting = True
        state = step_vehicle_rk4(
            state,
            cmd.pitch_rad,
            cmd.throttle,
            dt_s=1.0,
            max_thrust_n=2_400_000.0,
            isp_s=340.0,
            dry_mass_kg=10_000.0,
            body=EARTH,
            cd_area_m2=2.0,
        )
        max_q_seen = max(max_q_seen, state.dynamic_pressure_pa(EARTH))

    assert saw_limiting is True
    assert max_q_seen <= q_limit * 1.05
    p95_gt = sorted(step_times_ms)[int(0.95 * (len(step_times_ms) - 1))]
    assert p95_gt < 0.5
    assert state.altitude_m(EARTH) > 40_000.0


def test_peg_lite_mpc_orbital_insertion_and_latency() -> None:
    target_alt = 200_000.0
    r_target = EARTH.radius_m + target_alt
    v_circ = circular_speed(r_target, EARTH.mu_m3_s2)

    ctrl = PEGLiteMPCController(
        body=EARTH,
        target_altitude_m=target_alt,
        max_thrust_n=120_000.0,
        isp_s=450.0,
        dry_mass_kg=3_000.0,
        q_max_pa=35_000.0,
        mode="orbit",
        horizon_s=75.0,
        rollout_steps=6,
        maxiter=14,
    )
    # Upper-stage orbital insertion arc
    state = VehicleState2D.from_altitude_velocity(
        altitude_m=188_000.0,
        v_radial_ms=140.0,
        v_tangential_ms=7_250.0,
        mass_kg=6_000.0,
        body=EARTH,
    )

    # Warm-up 1 call, then measure closed-loop steps
    _ = ctrl.step(state)
    ctrl.reset()

    step_latencies = []
    for _ in range(55):
        cmd = ctrl.step(state)
        step_latencies.append(cmd.solve_time_ms)
        if cmd.mode == "peg_lite_meco":
            break
        state = step_vehicle_rk4(
            state,
            cmd.pitch_rad,
            cmd.throttle,
            dt_s=2.0,
            max_thrust_n=120_000.0,
            isp_s=450.0,
            dry_mass_kg=3_000.0,
            body=EARTH,
            cd_area_m2=1.0,
        )

    final_alt = state.altitude_m(EARTH)
    v_r, v_t = state.radial_tangential_velocity()
    assert abs(final_alt - target_alt) < 5_000.0
    assert abs(v_r) < 40.0
    assert abs(v_t - v_circ) < 80.0
    # Warm step p95 latency < 15 ms
    sorted_lat = sorted(step_latencies[1:])
    p95_lat = sorted_lat[int(0.95 * (len(sorted_lat) - 1))]
    assert p95_lat < 15.0

    # Escape mode test from LEO
    esc_ctrl = PEGLiteMPCController(
        body=EARTH,
        target_altitude_m=target_alt,
        max_thrust_n=150_000.0,
        isp_s=450.0,
        dry_mass_kg=2_000.0,
        mode="escape",
        escape_v_inf_ms=1_500.0,
        horizon_s=50.0,
        rollout_steps=6,
        maxiter=12,
    )
    esc_state = VehicleState2D.from_altitude_velocity(
        altitude_m=target_alt,
        v_radial_ms=0.0,
        v_tangential_ms=v_circ + 2_500.0,
        mass_kg=5_000.0,
        body=EARTH,
    )
    for _ in range(40):
        cmd = esc_ctrl.step(esc_state)
        if cmd.mode == "peg_lite_escape_meco":
            break
        esc_state = step_vehicle_rk4(
            esc_state,
            cmd.pitch_rad,
            cmd.throttle,
            dt_s=2.0,
            max_thrust_n=150_000.0,
            isp_s=450.0,
            dry_mass_kg=2_000.0,
            body=EARTH,
            cd_area_m2=0.0,
        )
    esc_elems = orbital_elements_from_state((esc_state.x_m, esc_state.y_m), (esc_state.vx_ms, esc_state.vy_ms), EARTH.mu_m3_s2)
    assert esc_elems.is_hyperbolic is True
    assert esc_elems.specific_energy_j_kg > 0.0


def test_suicide_burn_safe_landing_and_aerobraking_profile() -> None:
    ctrl = SuicideBurnController(
        body=MOON,
        max_thrust_n=45_000.0,
        safety_margin=1.18,
        target_touchdown_speed_ms=0.8,
        cutoff_altitude_m=0.5,
    )
    state = VehicleState2D.from_altitude_velocity(
        altitude_m=2_200.0,
        v_radial_ms=-110.0,
        v_tangential_ms=28.0,
        mass_kg=6_000.0,
        body=MOON,
    )

    max_step_ms = 0.0
    touchdown_speed = None
    for _ in range(400):
        cmd = ctrl.step(state)
        max_step_ms = max(max_step_ms, cmd.solve_time_ms)
        h = state.altitude_m(MOON)
        if h <= 0.5 or cmd.mode == "suicide_burn_touchdown":
            touchdown_speed = state.speed_ms()
            break
        state = step_vehicle_rk4(
            state,
            cmd.pitch_rad,
            cmd.throttle,
            dt_s=0.25,
            max_thrust_n=45_000.0,
            isp_s=350.0,
            dry_mass_kg=2_000.0,
            body=MOON,
            cd_area_m2=0.0,
        )

    assert touchdown_speed is not None
    assert touchdown_speed <= 2.5
    assert state.altitude_m(MOON) <= 1.0
    assert max_step_ms < 2.0

    prof_hi = aerobraking_thermal_profile(65_000.0, 7_800.0, body=EARTH)
    prof_lo = aerobraking_thermal_profile(45_000.0, 7_800.0, body=EARTH)
    assert prof_lo.heat_flux_w_m2 > prof_hi.heat_flux_w_m2 > 0.0
    assert prof_lo.stagnation_temp_k > prof_hi.stagnation_temp_k > 300.0


# ---------------------------------------------------------------------------
# 3. swarm_fleet.py tests
# ---------------------------------------------------------------------------


def test_hungarian_beats_greedy_and_is_fast() -> None:
    # Classic asymmetric matrix where greedy picks (A0->T0=100, A1->T1=10 -> 110)
    # whereas Hungarian picks (A0->T1=95, A1->T0=90 -> 185).
    agents = [
        FleetAgent("A0", x=0.0, y=0.0, fuel_kg=200.0),
        FleetAgent("A1", x=100.0, y=0.0, fuel_kg=200.0),
        FleetAgent("A2", x=200.0, y=0.0, fuel_kg=5.0, capabilities=("miner",)),
    ]
    tasks = [
        FleetTask("T0", x=0.0, y=0.0, reward=100.0, fuel_cost_kg=0.0),
        FleetTask("T1", x=100.0, y=0.0, reward=100.0, fuel_cost_kg=0.0),
        FleetTask("T2", x=200.0, y=0.0, reward=500.0, fuel_cost_kg=50.0, required_capability="miner"),
    ]
    res = assign_hungarian(agents, tasks)
    # A2 lacks fuel for T2 (5 < 50), so T2 must remain unassigned
    assert "T2" not in res.task_to_agent
    assert res.task_to_agent["T0"] == "A0"
    assert res.task_to_agent["T1"] == "A1"
    assert res.solve_time_ms < 5.0

    # Explicitly verify Hungarian beats greedy when greedy traps a constrained agent:
    # S0 (fuel=100) gets highest pair score on T0 (97.5), leaving S1 (fuel=55) unable to do T1 (fuel_cost=60).
    # Greedy total = 97.5; Hungarian assigns S0->T1 + S1->T0 (~170.4 > 97.5).
    agents3 = [
        FleetAgent("S0", x=0.0, y=0.0, fuel_kg=100.0),
        FleetAgent("S1", x=200.0, y=0.0, fuel_kg=55.0),
    ]
    tasks3 = [
        FleetTask("X0", x=0.0, y=0.0, reward=100.0, fuel_cost_kg=10.0),
        FleetTask("X1", x=0.0, y=0.0, reward=98.0, fuel_cost_kg=60.0),
    ]
    res3 = assign_hungarian(agents3, tasks3)
    assert res3.task_to_agent == {"X1": "S0", "X0": "S1"}
    assert res3.total_utility > 165.0

    big_agents = [FleetAgent(f"AG-{i}", x=float(i * 10), y=float((i * 7) % 50), fuel_kg=500.0) for i in range(20)]
    big_tasks = [FleetTask(f"TK-{j}", x=float(j * 12), y=float((j * 13) % 50), reward=100.0 + j) for j in range(20)]
    big_res = assign_hungarian(big_agents, big_tasks)
    assert len(big_res.task_to_agent) == 20
    assert big_res.solve_time_ms < 5.0


def test_cbba_convergence_under_rival_contention() -> None:
    agents = [
        FleetAgent("F1", x=0.0, y=0.0, fuel_kg=500.0, speed_ms=50.0, capacity=2),
        FleetAgent("F2", x=50.0, y=0.0, fuel_kg=500.0, speed_ms=50.0, capacity=2),
        FleetAgent("F3", x=100.0, y=0.0, fuel_kg=500.0, speed_ms=50.0, capacity=2),
    ]
    tasks = [
        FleetTask("AST-1", x=10.0, y=0.0, reward=120.0),
        FleetTask("AST-2", x=20.0, y=0.0, reward=110.0),
        FleetTask("AST-3", x=60.0, y=0.0, reward=105.0),
        FleetTask("AST-4", x=110.0, y=0.0, reward=130.0),
        FleetTask("AST-5", x=120.0, y=0.0, reward=95.0),
        FleetTask("AST-6", x=40.0, y=20.0, reward=90.0),
    ]
    # Rival has locked AST-1 with an unbeatable bid (e.g., 500.0)
    res = run_cbba(
        agents,
        tasks,
        max_bundle_size=2,
        rival_bids={"AST-1": 500.0},
    )
    assert res.converged is True
    assert res.solve_time_ms < 5.0
    assert "AST-1" in res.rival_won_tasks
    assert res.winners["AST-1"] == "__rival__"

    # Verify zero task conflicts across friendly agents
    seen_tasks = []
    for aid, bundle in res.bundles.items():
        for tid in bundle:
            assert tid != "AST-1"
            assert tid not in seen_tasks
            seen_tasks.append(tid)
    assert len(seen_tasks) == 5  # remaining 5 uncontested tasks allocated cleanly

    # Larger 6-agent x 12-task spatial routing test with rival lock on T0
    ag6 = [FleetAgent(f"A{i}", x=float(i * 10), y=0.0, fuel_kg=500.0, capacity=2) for i in range(6)]
    tk12 = [FleetTask(f"T{j}", x=float(j * 7), y=5.0, reward=100.0 + j) for j in range(12)]
    res6 = run_cbba(ag6, tk12, max_bundle_size=2, rival_bids={"T0": 500.0})
    assert res6.converged is True
    assert res6.solve_time_ms < 5.0
    assert len(res6.winners) == 12
    assert res6.winners["T0"] == "__rival__"
    assigned_6 = [tid for b in res6.bundles.values() for tid in b]
    assert len(assigned_6) == 11
    assert len(set(assigned_6)) == 11


def test_fleet_archive_cross_mission_verified_persistence(tmp_path: Path) -> None:
    db_file = tmp_path / "fleet_archive.sqlite"
    va = VerifiedArchive(db_path=str(db_file))
    store = FleetArchiveStore(archive=va)

    agents = [
        FleetAgent("S1", x=0.0, y=0.0, fuel_kg=300.0),
        FleetAgent("S2", x=100.0, y=0.0, fuel_kg=300.0),
    ]
    tasks = [
        FleetTask("PAD-A", x=5.0, y=0.0, reward=150.0),
        FleetTask("PAD-B", x=105.0, y=0.0, reward=180.0),
    ]
    cbba_res = run_cbba(agents, tasks, max_bundle_size=1)

    entry = store.record_assignment("mission-001", cbba_res, milestone=3, cycles=4, energy_margin_kj=42.5)
    assert entry.milestone == 3
    assert store.count("mission-001") == 1

    with pytest.raises(UnverifiedEntryError):
        store.record_assignment("mission-002", cbba_res, verified=False)

    va.close()

    # Re-open in a new mission to verify cross-mission persistence
    va2 = VerifiedArchive(db_path=str(db_file))
    store2 = FleetArchiveStore(archive=va2)
    top = store2.retrieve_top_plans(k=3)
    assert len(top) == 1
    assert top[0].match_id == "mission-001"
    assert top[0].extra["method"] == "cbba"
    assert len(top[0].verified_steps) == 2
    va2.close()


# ---------------------------------------------------------------------------
# 4. S12_FRONTIER_2D, Bakeoff #2 & ALGORITHM_PLAYBOOK.md tests (Phase 3B)
# ---------------------------------------------------------------------------


def test_s12_frontier_2d_registration_determinism_and_runner() -> None:
    import yaml
    from swarm_eval.fixtures import (
        DEFAULT_MANIFEST_PATH,
        EXTENDED_SCENARIOS,
        compute_manifest_sha256,
        create_scenario_world,
    )
    from swarm_eval.frontier_2d import run_frontier_2d_episode
    from swarm_eval.runner import EpisodeSpec, run_single_episode

    assert "S12_FRONTIER_2D" in EXTENDED_SCENARIOS
    manifest = yaml.safe_load(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert "S12_FRONTIER_2D" in manifest["extended_scenarios"]

    # Deterministic CRN reproducibility
    r1 = run_frontier_2d_episode(12001, strategy="prop_peglite_cbba")
    r2 = run_frontier_2d_episode(12001, strategy="prop_peglite_cbba")
    assert r1.score == r2.score
    assert r1.furthest_distance_km == r2.furthest_distance_km
    assert r1.delivered_mass_kg == r2.delivered_mass_kg
    assert r1.completed is True
    assert r1.milestones == ("LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE")
    assert r1.propulsion_solve_ms < 15.0
    assert r1.fleet_solve_ms < 5.0

    # create_scenario_world + run_single_episode compatibility
    world = create_scenario_world("S12_FRONTIER_2D", "m-s12-test", seed=12001)
    assert world.scenario_id == "S12_FRONTIER_2D"
    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
    ep = run_single_episode(
        EpisodeSpec("S12_FRONTIER_2D", "extended", 12001, "V2_RHC_ASTAR", "sim_clock", "known", "cold"),
        "p8-s12",
        "dev",
        cfg_sha,
    )
    assert ep["status"] == "OK"
    assert ep["final_milestone"] == 4
    assert ep["completed"] == 1
    assert ep["duplicate_effects"] == 0
    assert ep["score_official"] is not None and ep["score_official"] > 100.0


def test_bakeoff2_statistical_win_and_playbook_present() -> None:
    from swarm_eval.frontier_2d import run_bakeoff2

    res = run_bakeoff2(seeds=tuple(range(12001, 12011)))
    summary = res["summary"]
    assert summary["prop_peglite_cbba"]["mean_score"] > summary["naive_baseline"]["mean_score"]
    assert summary["prop_peglite_cbba"]["p_holm"] is not None
    assert summary["prop_peglite_cbba"]["p_holm"] < 0.05
    assert summary["prop_peglite_cbba"]["propulsion_p95_ms"] < 10.0
    assert summary["prop_peglite_cbba"]["gnc_warm_p95_ms"] < 15.0
    assert summary["prop_peglite_cbba"]["fleet_p95_ms"] < 5.0
    assert summary["prop_peglite_cbba"]["max_q_violation_pct"] == 0.0

    playbook = Path(__file__).resolve().parent.parent / "artifacts" / "ALGORITHM_PLAYBOOK.md"
    assert playbook.exists()
    txt = playbook.read_text(encoding="utf-8")
    assert "Bakeoff #1" in txt
    assert "Bakeoff #2" in txt
    assert "S12_FRONTIER_2D" in txt
    assert "prop_peglite_cbba" in txt
