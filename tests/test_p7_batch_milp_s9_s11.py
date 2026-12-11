"""P7 Tests: act_batch, M5 MILP/A* fixes, scale=100, S9-S11, real V3/V5, CP-SAT IPC, & Bakeoff #1."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from swarm_eval.fixtures import (
    DEFAULT_ENV_FREEZE_PATH,
    DEFAULT_MANIFEST_PATH,
    EXTENDED_SCENARIOS,
    PUBLIC_SCENARIOS,
    REPO_ROOT,
    build_s10_recipes,
    compute_file_sha256,
    compute_manifest_sha256,
    create_scenario_world,
    get_scenario_recipes,
)
from swarm_eval.runner import (
    CoordinatedSwarmPolicy,
    EpisodeSpec,
    HybridPlannerPolicy,
    PACEControlPolicy,
    SynthesizedFactoryPolicy,
    resolve_variant,
    run_evaluation,
    run_single_episode,
)
from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import (
    ActionProposal,
    AssetAvailability,
    AssetState,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
)
from swarm_rocket.cpsat_backend import CPSATPolicy, CPSATSubprocessBackend
from swarm_rocket.fsm_rules import FSMRulesPolicy, PolicyProtocol, dispatch_act_batch
from swarm_rocket.planner_industry_milp import (
    RHCMILPPolicy,
    ResidentMILPDaemon,
    SolverBackend,
    solve_industry_milp,
)
from swarm_rocket.planner_mission_astar import (
    RHCAStarPolicy,
    _mission_lower_bound,
    rhc_astar,
)
from swarm_rocket.runner import _RunnerHybridPolicy, run_live
from swarm_rocket.transports.local_sim import LocalSimTransport
from swarm_rocket.verify_action import (
    Budget,
    DEFAULT_RECIPES_PATH,
    Goal,
    PlanResult,
    Recipe,
    Snapshot,
    envelope_to_snapshot,
    load_recipes_yaml,
    plan_result_to_proposals,
    step_snapshot,
    verify_action,
    verify_plan,
)


# ---------------------------------------------------------------------------
# 1. PolicyProtocol Backward Compatibility, dispatch_act_batch & plan_result_to_proposals
# ---------------------------------------------------------------------------
def test_policy_protocol_backward_compat_and_act_batch_implementations() -> None:
    class _LegacyActOnlyPolicy:
        variant_id = "LEGACY_ACT_ONLY"

        def reset(self, scenario_meta: Dict[str, Any], seed: int, cache_mode: str = "cold") -> None:
            pass

        def act(self, obs: ObservationEnvelope) -> ActionProposal:
            return ActionProposal(
                proposal_id=f"p-{obs.state_rev}",
                origin=obs.unit_id,
                asset_id="vehicle",
                action_type="PRE_LAUNCH_CHECK",
                expected_rev=obs.state_rev,
            )

        def on_receipt(self, receipt: Dict[str, Any]) -> None:
            pass

        def telemetry_snapshot(self) -> Dict[str, Any]:
            return {}

    legacy = _LegacyActOnlyPolicy()
    assert isinstance(legacy, PolicyProtocol)

    obs_m = ObservationEnvelope(
        match_id="m-legacy",
        episode_id="ep-legacy",
        scenario_id="S1_TURN_MISSION",
        seed=1,
        state_rev=1,
        world_tick=0,
        world_ts_ms=0,
        resources={"energy_kj": 10.0 * ENERGY_KWH_TO_KJ, "fuel_kg": 15.0},
        assets={"vehicle": AssetState("vehicle", "vehicle", AssetAvailability.IDLE.value)},
    )
    batch_legacy = dispatch_act_batch(legacy, obs_m, max_actions=3)
    assert len(batch_legacy) == 1
    assert batch_legacy[0].action_type == "PRE_LAUNCH_CHECK"
    assert dispatch_act_batch(legacy, obs_m, max_actions=0) == []

    # Built-in policies all implement act_batch
    for pol in (
        FSMRulesPolicy(),
        RHCAStarPolicy(),
        RHCMILPPolicy(),
        HybridPlannerPolicy(),
        resolve_variant("V3_SWARM_COORD"),
        PACEControlPolicy(),
        resolve_variant("V5_FACTORY_SWARM"),
        _RunnerHybridPolicy(),
    ):
        assert hasattr(pol, "act_batch") and callable(pol.act_batch)
        assert isinstance(pol, PolicyProtocol)


def test_plan_result_to_proposals_disjoint_assets_and_noop_filter() -> None:
    recs = build_s10_recipes(6)
    obs = ObservationEnvelope(
        match_id="m-p2p",
        episode_id="ep-p2p",
        scenario_id="S10_PARALLEL_PLANT_M6_16",
        seed=1,
        state_rev=5,
        world_tick=2,
        world_ts_ms=400,
        resources={"energy_kj": 20.0 * ENERGY_KWH_TO_KJ, "metal": 10.0, "ore": 10.0, "parts": 4.0},
        assets={f"line_{i}": AssetState(f"line_{i}", "machine", AssetAvailability.IDLE.value) for i in range(3)},
    )
    # Include duplicate asset_id ("line_0" via two recipes if mapped) and NOOP
    recs_dup = dict(recs)
    recs_dup["PRODUCE_LINE_0_ALT"] = Recipe(
        "PRODUCE_LINE_0_ALT", "line_0", "ACTIVE", 1, (("energy", 1),), (("batches", 1),)
    )
    plan = PlanResult(
        status="FEASIBLE_PARTIAL",
        first_action="PRODUCE_LINE_0",
        proposed_plan=("PRODUCE_LINE_0",),
        horizon_used=1,
        state_rev_used=5,
        model_rev_used=1,
        estimated_cost=(-10, 8, -5),
        abstention_reason=None,
        diagnostics={
            "parallel_schedule": [
                ["NOOP", "PRODUCE_LINE_0", "PRODUCE_LINE_0_ALT", "PRODUCE_LINE_1", "PRODUCE_LINE_2"]
            ]
        },
    )
    props = plan_result_to_proposals(plan, obs, recs_dup, "coordinator", "line_0", tick_ms=200, ttl_ms=400)
    assert [p.action_type for p in props] == ["PRODUCE_LINE_0", "PRODUCE_LINE_1", "PRODUCE_LINE_2"]
    assert len({p.asset_id for p in props}) == 3
    props_cap2 = plan_result_to_proposals(
        plan, obs, recs_dup, "coordinator", "line_0", tick_ms=200, ttl_ms=400, max_actions=2
    )
    assert [p.action_type for p in props_cap2] == ["PRODUCE_LINE_0", "PRODUCE_LINE_1"]


# ---------------------------------------------------------------------------
# 2. Fixed-point scale=100 Precision & Dynamic _mission_lower_bound
# ---------------------------------------------------------------------------
def test_verify_action_fixed_point_scale_100() -> None:
    mis_recs = load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="mission")
    obs = ObservationEnvelope(
        match_id="m-scale",
        episode_id="ep-scale",
        scenario_id="S1_TURN_MISSION",
        seed=7,
        state_rev=1,
        world_tick=0,
        world_ts_ms=0,
        milestones=("M1",),
        resources={"energy_kj": 2.5 * ENERGY_KWH_TO_KJ, "fuel_kg": 6.50},
        reserves={"energy_kj": 0.5 * ENERGY_KWH_TO_KJ, "fuel_kg": 2.25},
        assets={
            "vehicle": AssetState("vehicle", "vehicle", AssetAvailability.IDLE.value),
            "thruster": AssetState("thruster", "thruster", AssetAvailability.IDLE.value),
            "pad_isru": AssetState("pad_isru", "isru", AssetAvailability.IDLE.value),
            "solar": AssetState("solar", "power", AssetAvailability.IDLE.value),
        },
    )
    # With scale=1, floor(6.50)=6, ceil(2.25)=3 -> 6 - 4 = 2 < 3 -> IMPOSSIBLE
    snap_s1 = envelope_to_snapshot(obs, tick_ms=1000, domain="mission", recipes=mis_recs, horizon_deadline=10, scale=1)
    assert snap_s1.scale == 1
    assert not verify_action(snap_s1, "ECO_LAUNCH", mis_recs).ok

    # With scale=100, fuel=650, rsv=225, ECO_LAUNCH uses 400 -> 650 - 400 = 250 >= 225 -> FEASIBLE!
    snap_s100 = envelope_to_snapshot(obs, tick_ms=1000, domain="mission", recipes=mis_recs, horizon_deadline=10, scale=100)
    assert snap_s100.scale == 100
    assert dict(snap_s100.resources)["fuel"] == 650
    assert dict(snap_s100.reserves)["fuel"] == 225
    assert dict(snap_s100.resources)["energy"] == 250
    assert dict(snap_s100.reserves)["energy"] == 50
    assert verify_action(snap_s100, "ECO_LAUNCH", mis_recs).ok

    nxt = step_snapshot(snap_s100, "ECO_LAUNCH", mis_recs, advance_tick=True)
    assert nxt.scale == 100
    assert dict(nxt.resources)["fuel"] == 250


def test_dynamic_mission_lower_bound_derives_from_recipes() -> None:
    custom_recipes = {
        "NOOP": Recipe("NOOP", None, None, 1, (), ()),
        "STAGE_A": Recipe("STAGE_A", "vehicle", "ACTIVE", 2, (("fuel", 5),), (), milestone_from=0, milestone_to=2),
        "STAGE_B": Recipe("STAGE_B", "vehicle", "ACTIVE", 3, (("fuel", 6),), (), milestone_from=2, milestone_to=4),
        "MAKE_FUEL": Recipe("MAKE_FUEL", "pad_isru", "ACTIVE", 1, (("energy", 1),), (("fuel", 5),), milestone_from=0),
    }
    # Shortest path M0->M4 is 2 + 3 = 5 ticks, min_fuel = 11, reserve = 2 -> needed = 13, have 3 -> synth = ceil(10/5) = 2
    lb = _mission_lower_bound(0, 4, fuel=3, res_fuel=2, in_flight=(), tick=0, recipes=custom_recipes)
    assert lb == 7

    # Admissible when running rhc_astar on custom_recipes
    snap = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="mission", milestone_idx=0,
        resources=(("energy", 10), ("fuel", 3)),
        reserves=(("energy", 0), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("vehicle", 1)),
        queues=(), obs_ages=(), solar_gen=0, battery_cap=10, horizon_deadline=10,
    )
    plan = rhc_astar(snap, Goal(target_milestone=4, deadline_tick=10), custom_recipes, horizon_cap=10)
    assert plan.status == "FEASIBLE_OPTIMAL"
    vp = verify_plan(snap, plan.proposed_plan, custom_recipes, goal=Goal(target_milestone=4, deadline_tick=10))
    assert vp.feasible and vp.goal_reached


# ---------------------------------------------------------------------------
# 3. M5 & M2 Fixes in planner_industry_milp.py
# ---------------------------------------------------------------------------
def test_milp_zero_import_time_highs_and_no_s5_heuristic_leak() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys; "
                "import swarm_rocket.planner_industry_milp as m; "
                "assert 'highspy' not in sys.modules, 'highspy loaded at import!'; "
                "assert m.RHCMILPPolicy().horizon_cap in (5, 6); "
                "print('OK')"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "OK" in proc.stdout

    src = (REPO_ROOT / "src" / "swarm_rocket" / "planner_industry_milp.py").read_text(encoding="utf-8")
    assert "4.0 * e_cap / 20.0" not in src
    assert "4.0 * energy_cap / 20.0" not in src


def test_per_recipe_allow_reserve_dip_isolation() -> None:
    # Two recipes sharing energy: DIP_BATCH (allow_reserve_dip=True, E=2 -> 1 batch),
    # NONDIP_BATCH (allow_reserve_dip=False, E=1 -> 5 batches).
    # Available E=2, Reserve E=2 -> ONLY DIP_BATCH is legal; NONDIP_BATCH MUST NOT violate reserve!
    recs = {
        "NOOP": Recipe("NOOP", None, None, 1, (), ()),
        "DIP_BATCH": Recipe(
            "DIP_BATCH", "aux_unit", "ACTIVE", 1, (("energy", 2),), (("batches", 1),), allow_reserve_dip=True
        ),
        "NONDIP_BATCH": Recipe(
            "NONDIP_BATCH", "main_shop", "ACTIVE", 1, (("energy", 1),), (("batches", 5),), allow_reserve_dip=False
        ),
    }
    snap = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 2), ("metal", 0), ("parts", 0)),
        reserves=(("energy", 2),),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "ACTIVE")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(), obs_ages=(), solar_gen=0, battery_cap=10, horizon_deadline=2,
    )
    daemon = ResidentMILPDaemon(horizon_cap=2, tick_ms=200)
    daemon.warmup()
    plan = daemon.solve(snap, Goal(target_batches=1, deadline_tick=2), recs, max_actions_per_tick=None)
    assert plan.status == "FEASIBLE_OPTIMAL"
    assert plan.first_action == "DIP_BATCH"
    assert "NONDIP_BATCH" not in plan.diagnostics["parallel_schedule"][0]
    assert verify_action(snap, "DIP_BATCH", recs).ok
    assert not verify_action(snap, "NONDIP_BATCH", recs).ok


def test_milp_tick_proportional_budget_reset_half_open_ewma_and_process_pool() -> None:
    # 1. Tick-proportional budget: no 50 ms floor when tick_ms < 100
    pol_fast = RHCMILPPolicy(tick_ms=40)
    assert pol_fast.time_limit_ms == pytest.approx(0.35 * 40.0)
    assert pol_fast._effective_time_limit_ms() == pytest.approx(14.0)

    # 2. reset() resets daemon circuit breaker
    for _ in range(20):
        pol_fast.daemon.record_latency(35.0)
    assert pol_fast.daemon.circuit_open is True
    pol_fast.reset()
    assert pol_fast.daemon.circuit_open is False
    assert pol_fast.daemon.circuit_state == "closed"
    assert len(pol_fast.daemon.recent_latencies_ms) == 0

    # 3. Half-open probe recovery after cooldown
    recs = load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="industry")
    snap_f2 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("metal", 0), ("ore", 0), ("parts", 0)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"), ("main_shop", "ACTIVE"), ("refinery", "ACTIVE")),
        capacities=(("aux_unit", 1), ("extractor", 1), ("main_shop", 1), ("refinery", 1)),
        queues=(), obs_ages=(), solar_gen=1, battery_cap=10, horizon_deadline=4,
    )
    d_ho = ResidentMILPDaemon(tick_ms=200, window_size=5, cb_ratio_threshold=0.70, cb_cooldown_calls=2, cb_cooldown_s=10.0)
    d_ho.warmup()
    for _ in range(5):
        d_ho.record_latency(180.0)
    assert d_ho.circuit_open is True
    # Calls 1 & 2 stay open (FSM fallback)
    for _ in range(2):
        r_open = d_ho.solve(snap_f2, Goal(target_batches=3, deadline_tick=4), recs)
        assert r_open.diagnostics.get("circuit_breaker_tripped") is True
    # Call 3 enters half-open, solves quickly, and recovers!
    r_rec = d_ho.solve(snap_f2, Goal(target_batches=3, deadline_tick=4), recs)
    assert r_rec.diagnostics.get("circuit_half_open_probe") == "recovered"
    assert d_ho.circuit_open is False
    assert d_ho.circuit_state == "closed"

    # 4. Saturation-resistant EWMA solar estimator
    pol_ewma = RHCMILPPolicy(tick_ms=1000)
    assert pol_ewma.estimate_solar_ewma(prev_energy=4, action_energy_cost=0, cur_energy=8, solar_arrays=1, battery_cap=20) == pytest.approx(4.0)
    # Saturated tick (cur_energy == battery_cap) MUST be ignored (keeps 4.0 instead of dropping to 3.0)
    assert pol_ewma.estimate_solar_ewma(prev_energy=18, action_energy_cost=0, cur_energy=20, solar_arrays=1, battery_cap=20) == pytest.approx(4.0)
    # Genuine drop when unclipped (cur_energy < battery_cap) updates EWMA smoothly
    val = pol_ewma.estimate_solar_ewma(prev_energy=4, action_energy_cost=0, cur_energy=6, solar_arrays=1, battery_cap=20)
    assert val is not None and 2.5 <= val <= 3.5

    # 5. Isolated ProcessPoolExecutor(max_workers=1) mode
    d_iso = ResidentMILPDaemon(horizon_cap=5, tick_ms=500, isolated_worker=True)
    try:
        d_iso.warmup()
        assert d_iso.active_backend == "highspy_isolated"
        res_iso = d_iso.solve(snap_f2, Goal(target_batches=3, deadline_tick=4), recs)
        assert res_iso.status == "FEASIBLE_OPTIMAL"
        assert res_iso.proposed_plan[:3] == ("EXTRACT_ORE", "REFINE_METAL", "PRODUCE_MAIN")
    finally:
        d_iso.close()


# ---------------------------------------------------------------------------
# 4. Manifest, Env Freeze, S9-S11, Real V3/V5, CP-SAT Isolation & Bakeoff #1
# ---------------------------------------------------------------------------
def test_manifest_extended_scenarios_and_env_freeze() -> None:
    manifest = yaml.safe_load(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert len(manifest["scenarios"]) == 8
    assert set(EXTENDED_SCENARIOS).issubset(manifest["extended_scenarios"].keys())

    # env_freeze.sha256 matches disk
    lines = [ln.strip() for ln in DEFAULT_ENV_FREEZE_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    parsed = {ln.split()[-1]: ln.split()[0] for ln in lines}
    assert parsed["configs/scenario_manifest.yaml"] == compute_file_sha256(DEFAULT_MANIFEST_PATH)
    assert parsed["uv.lock"] == compute_file_sha256(REPO_ROOT / "uv.lock")


def test_s9_branch_mission_completes_with_rhc_astar() -> None:
    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
    for seed in (9001, 9002, 9003, 9004):
        rec = run_single_episode(
            EpisodeSpec("S9_BRANCH_MISSION", "extended", seed, "V2_RHC_ASTAR", "sim_clock", "partial", "cold"),
            "p7-s9",
            "dev",
            cfg_sha,
        )
        assert rec["status"] == "OK"
        assert rec["completed"] == 1
        assert rec["final_milestone"] == 4
        assert rec["duplicate_effects"] == 0


def test_s10_parallel_highs_beats_v1_with_low_latency_and_scales_to_m16() -> None:
    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
    v1_scores: List[float] = []
    h6_scores: List[float] = []
    h6_p95s: List[float] = []

    for seed in (10001, 10002, 10003, 10004):
        r_v1 = run_single_episode(
            EpisodeSpec("S10_PARALLEL_PLANT_M6_16", "extended", seed, "V1_RULES_FSM", "sim_clock", "known", "cold"),
            "p7-s10-v1",
            "dev",
            cfg_sha,
            scenario_params={"num_machines": 6},
            max_actions_per_tick=1,
        )
        r_h6 = run_single_episode(
            EpisodeSpec("S10_PARALLEL_PLANT_M6_16", "extended", seed, "V2_RHC_ASTAR", "sim_clock", "known", "cold"),
            "p7-s10-h6",
            "dev",
            cfg_sha,
            scenario_params={"num_machines": 6},
            max_actions_per_tick=None,
        )
        assert r_v1["status"] == "OK" and r_h6["status"] == "OK"
        assert r_h6["duplicate_effects"] == 0
        v1_scores.append(float(r_v1["score_official"]))
        h6_scores.append(float(r_h6["score_official"]))
        h6_p95s.append(float(r_h6["decision_latency_warm_p95_ms"]))

    ratio = (sum(h6_scores) / len(h6_scores)) / (sum(v1_scores) / len(v1_scores))
    assert ratio >= 1.8, f"Expected >= 1.8x throughput vs V1, got {ratio:.2f}x"
    assert max(h6_p95s) <= 25.0, f"Expected warm_p95 <= 25 ms, got {max(h6_p95s):.2f} ms"

    # Verify M=16 scalability cleanly
    r_m16 = run_single_episode(
        EpisodeSpec("S10_PARALLEL_PLANT_M6_16", "extended", 10001, "V2_RHC_ASTAR", "sim_clock", "known", "cold"),
        "p7-s10-m16",
        "dev",
        cfg_sha,
        scenario_params={"num_machines": 16},
        max_actions_per_tick=None,
    )
    assert r_m16["status"] == "OK"
    assert r_m16["score_official"] >= 100.0


def test_s11_shipyard_real_v3_beats_single_async_and_v5_cos3() -> None:
    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
    s_async_scores: List[float] = []
    v3_scores: List[float] = []

    for seed in (11001, 11002, 11003, 11004):
        r_single = run_single_episode(
            EpisodeSpec("S11_SHIPYARD_PRIVATE_CHANNELS", "extended", seed, "V2_RHC_ASTAR", "sim_clock", "partial", "cold"),
            "p7-s11-single",
            "dev",
            cfg_sha,
        )
        pol_v3 = resolve_variant("V3_SWARM_COORD")
        r_v3 = run_single_episode(
            EpisodeSpec("S11_SHIPYARD_PRIVATE_CHANNELS", "extended", seed, "V3_SWARM_COORD", "sim_clock", "partial", "cold"),
            "p7-s11-v3",
            "dev",
            cfg_sha,
            policy_instance=pol_v3,
        )
        assert r_single["status"] == "OK" and r_v3["status"] == "OK"
        assert r_v3["duplicate_effects"] == 0
        s_async_scores.append(float(r_single["score_official"]))
        v3_scores.append(float(r_v3["score_official"]))

    assert sum(v3_scores) > sum(s_async_scores)
    assert all(v > s for v, s in zip(v3_scores, s_async_scores))

    # Real V5_FACTORY_SWARM check: CoordinatedSwarmPolicy wrapping SynthesizedFactoryPolicy (COS <= 3, 0 LLM calls)
    pol_v5 = resolve_variant("V5_FACTORY_SWARM")
    assert isinstance(pol_v5, CoordinatedSwarmPolicy)
    assert isinstance(pol_v5.backbone, SynthesizedFactoryPolicy)
    assert 1 <= pol_v5.backbone.synthesis_rounds <= 3
    assert pol_v5.setup_build_time_s > 0.0
    r_v5 = run_single_episode(
        EpisodeSpec("S11_SHIPYARD_PRIVATE_CHANNELS", "extended", 11001, "V5_FACTORY_SWARM", "sim_clock", "partial", "cold"),
        "p7-s11-v5",
        "dev",
        cfg_sha,
        policy_instance=pol_v5,
    )
    assert r_v5["status"] == "OK" and r_v5["api_calls"] == 0


def test_cpsat_isolated_venv_bridge_and_bakeoff1_artifact() -> None:
    pyproject_text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "ortools" not in pyproject_text
    assert "ortools" not in sys.modules

    cpsat_py = REPO_ROOT / ".venv-cpsat" / "bin" / "python"
    assert cpsat_py.exists()
    ver_res = subprocess.run(
        [str(cpsat_py), "-c", "import ortools; print(ortools.__version__)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert ver_res.stdout.strip() == "9.15.6755"

    backend = CPSATSubprocessBackend()
    try:
        assert isinstance(backend, SolverBackend)
        backend.warmup()
        cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
        pol_cp = CPSATPolicy(backend=backend, horizon_cap=6)
        rec = run_single_episode(
            EpisodeSpec("S10_PARALLEL_PLANT_M6_16", "extended", 10001, "V_CPSAT", "sim_clock", "known", "cold"),
            "p7-cpsat",
            "dev",
            cfg_sha,
            policy_instance=pol_cp,
            scenario_params={"num_machines": 6},
            max_actions_per_tick=None,
        )
        assert rec["status"] == "OK"
        assert rec["score_official"] >= 60.0
    finally:
        backend.close()
    assert "ortools" not in sys.modules

    bakeoff_md = REPO_ROOT / "artifacts" / "bakeoff1_s10_s11.md"
    assert bakeoff_md.exists()
    content = bakeoff_md.read_text(encoding="utf-8")
    assert "S10_PARALLEL_PLANT_M6_16" in content
    assert "S11_SHIPYARD_PRIVATE_CHANNELS" in content


def test_live_runner_batch_dispatch_s10_single_async_and_swarm3(tmp_path: Path) -> None:
    res_sa = asyncio.run(
        run_live(
            transport_type="local",
            scenario="S10_PARALLEL_PLANT_M6_16",
            seed=10001,
            policy="v2",
            swarm_mode="single-async",
            max_actions_per_tick=6,
            ledger_dir=tmp_path / "l_sa",
            max_ticks=8,
            confirm_mode="next_obs",
            install_signals=False,
        )
    )
    assert res_sa["actions_approved"] >= 12
    assert res_sa["unresolved_remaining"] == []

    res_sw = asyncio.run(
        run_live(
            transport_type="local",
            scenario="S10_PARALLEL_PLANT_M6_16",
            seed=10001,
            policy="v3",
            swarm_mode="swarm-3",
            max_actions_per_tick=6,
            ledger_dir=tmp_path / "l_sw",
            max_ticks=8,
            confirm_mode="next_obs",
            install_signals=False,
        )
    )
    assert res_sw["actions_approved"] >= 12
    assert res_sw["unresolved_remaining"] == []
