"""Comprehensive P2 unit & regression tests (verify_action, bridges, Fix B4, fsm_rules, DR2 fixtures)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Dict

import pytest

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import (
    AckStatus,
    AssetAvailability,
    AssetState,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
)
from swarm_rocket.fsm_rules import FSMRulesPolicy, PolicyProtocol, fsm_smart_rules
from swarm_rocket.sim_lab import ScenarioAMilestones, ScenarioCIndustrialOps
from swarm_rocket.transports.local_sim import LocalSimTransport
from swarm_rocket.verify_action import (
    Budget,
    Goal,
    JobInFlight,
    PlanResult,
    Recipe,
    Snapshot,
    diagnose_infeasibility,
    envelope_to_snapshot,
    load_recipes_yaml,
    plan_result_to_proposal,
    step_snapshot,
    verify_action,
    verify_plan,
)

RECIPES_PATH = Path(__file__).resolve().parent.parent / "configs" / "recipes_lab.yaml"


def _mission_recipes() -> Dict[str, Recipe]:
    return load_recipes_yaml(RECIPES_PATH, domain="mission")


def _industry_recipes() -> Dict[str, Recipe]:
    return load_recipes_yaml(RECIPES_PATH, domain="industry")


# ---------------------------------------------------------------------------
# 1. YAML Loader & Cross-Package Bridges (SPEC §3.5)
# ---------------------------------------------------------------------------
def test_load_recipes_yaml_and_bridges() -> None:
    all_doms = load_recipes_yaml(RECIPES_PATH)
    assert "mission" in all_doms and "industry" in all_doms
    assert "ECO_LAUNCH" in all_doms["mission"]
    assert "REPAIR_MAIN" in all_doms["industry"]

    ind_recipes = all_doms["industry"]
    env = ObservationEnvelope(
        match_id="m-bridge",
        episode_id="ep-1",
        scenario_id="ScenarioC",
        seed=99,
        state_rev=7,
        world_tick=3,
        world_ts_ms=3000,
        obs_age_ms=250,
        sensor_ages_ms={"fab-1": 1500, "energy_kj": 0},
        milestones=("M1", "M2"),
        resources={
            "energy_kj": 10799.9,  # floor -> 10799 kJ, floor(/3600) -> 2 energy units
            "energy_cap_kj": 72000.0,
            "ore": 3.9,
            "parts": 1.8,
            "solar_arrays": 1.0,
        },
        reserves={"energy_kj": 3600.1},  # ceil -> 3601 kJ, ceil(/3600) -> 2 energy units
        assets={
            "fab-1": AssetState("fab-1", "fabricator", availability=AssetAvailability.FAULTED.value),
            "miner-1": AssetState("miner-1", "miner", availability=AssetAvailability.IDLE.value),
            "refinery-1": AssetState("refinery-1", "refinery", availability=AssetAvailability.COOLDOWN.value),
        },
        queues=(
            {"recipe_name": "EXTRACT_ORE", "asset": "miner-1", "finish_tick": 4},
        ),
    )

    snap = envelope_to_snapshot(env, tick_ms=1000, domain="industry", recipes=ind_recipes, horizon_deadline=25)
    assert snap.tick == 3
    assert snap.state_rev == 7
    assert snap.milestone_idx == 2
    res = dict(snap.resources)
    rsv = dict(snap.reserves)
    assets = dict(snap.assets)
    ages = dict(snap.obs_ages)

    # Conservative floor/ceil quantization
    assert res["energy_kj"] == 10799
    assert res["energy"] == 2
    assert res["ore"] == 3
    assert res["parts"] == 1
    assert rsv["energy_kj"] == 3601
    assert rsv["energy"] == 2

    # ScenarioC IDLE/FAULTED/COOLDOWN normalization
    assert assets["fab-1"] == "DAMAGED"
    assert assets["miner-1"] == "ACTIVE"
    assert assets["refinery-1"] == "BUSY"

    # Sensor age ceiling ticks (1500ms / 1000ms -> 2 ticks; 250ms fallback -> 1 tick; 0ms -> 0)
    assert ages["fab-1"] == 2
    assert ages["energy_kj"] == 0
    assert ages["energy"] == 0
    assert ages["miner-1"] == 1

    # Queue conversion
    assert len(snap.queues) == 1
    assert snap.queues[0].recipe_name == "EXTRACT_ORE"
    assert snap.queues[0].finish_tick == 4

    # PlanResult -> ActionProposal bridge
    noop_plan = PlanResult("FEASIBLE_OPTIMAL", "NOOP", ("NOOP",), 1, 7, 1, (0, 3, 0), None)
    assert plan_result_to_proposal(noop_plan, env, ind_recipes, "planner", "fab-1") is None

    rep_plan = PlanResult("FEASIBLE_OPTIMAL", "REPAIR_MAIN", ("REPAIR_MAIN", "PRODUCE_MAIN"), 2, 7, 1, (-3, 5, -2), None)
    prop = plan_result_to_proposal(rep_plan, env, ind_recipes, "maintenance", "fab-1", tick_ms=1000, ttl_ms=2500)
    assert prop is not None
    assert prop.action_type == "REPAIR_MAIN"
    assert prop.asset_id == "main_shop"
    assert prop.expected_rev == 7
    assert prop.expires_at_tick == 3 + 3
    assert prop.resource_req["energy_kj"] == pytest.approx(2.0 * ENERGY_KWH_TO_KJ)
    assert prop.resource_req["parts"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# 2. Fix B4 Regression: Flight Maneuver Lock Only Blocks Milestone Transitions
# ---------------------------------------------------------------------------
def test_b4_in_flight_eco_launch_blocks_escape_allows_aux() -> None:
    recipes = _mission_recipes()

    # Case A: ECO_LAUNCH in flight on vehicle (or with thruster free/damaged) + solar free
    snap_eco_thruster_busy = Snapshot(
        tick=1,
        state_rev=3,
        model_rev=1,
        domain="mission",
        milestone_idx=3,
        resources=(("energy", 5), ("fuel", 10)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "ACTIVE"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(JobInFlight("ECO_LAUNCH", "thruster", finish_tick=2, milestone_to=3),),
        obs_ages=(("pad_isru", 0), ("solar", 0), ("thruster", 0), ("vehicle", 0)),
        solar_gen=0,
        battery_cap=12,
        horizon_deadline=10,
    )
    # DIRECT_ESCAPE transitions milestone (milestone_to=4) -> MUST block with FLIGHT_MANEUVER_IN_PROGRESS
    vr_escape = verify_action(snap_eco_thruster_busy, "DIRECT_ESCAPE", recipes)
    assert not vr_escape.ok
    assert vr_escape.code == "FLIGHT_MANEUVER_IN_PROGRESS"

    # CHARGE_SOLAR has milestone_to=None and solar is free -> MUST be FEASIBLE
    vr_charge = verify_action(snap_eco_thruster_busy, "CHARGE_SOLAR", recipes)
    assert vr_charge.ok
    assert vr_charge.feasibility_class == "FEASIBLE"

    # Case B: In-flight ECO_LAUNCH (or milestone maneuver on vehicle) while thruster is DAMAGED & free
    snap_in_flight_repair = Snapshot(
        tick=1,
        state_rev=4,
        model_rev=1,
        domain="mission",
        milestone_idx=1,
        resources=(("energy", 5), ("fuel", 10)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "DAMAGED"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(JobInFlight("ECO_LAUNCH", "vehicle", finish_tick=2, milestone_to=3),),
        obs_ages=(("pad_isru", 0), ("solar", 0), ("thruster", 0), ("vehicle", 0)),
        solar_gen=0,
        battery_cap=12,
        horizon_deadline=10,
    )
    vr_direct = verify_action(snap_in_flight_repair, "DIRECT_ESCAPE", recipes)
    assert not vr_direct.ok and vr_direct.code == "FLIGHT_MANEUVER_IN_PROGRESS"

    vr_charge2 = verify_action(snap_in_flight_repair, "CHARGE_SOLAR", recipes)
    vr_repair = verify_action(snap_in_flight_repair, "REPAIR_THRUSTER", recipes)
    vr_synth = verify_action(snap_in_flight_repair, "SYNTH_FUEL", recipes)
    assert vr_charge2.ok and vr_charge2.feasibility_class == "FEASIBLE"
    assert vr_repair.ok and vr_repair.feasibility_class == "FEASIBLE"
    assert vr_synth.ok and vr_synth.feasibility_class == "FEASIBLE"


# ---------------------------------------------------------------------------
# 3. DR2 Industrial Fixtures: F1, F1b-A/B/C, F2, F3, F4, F5, F6
# ---------------------------------------------------------------------------
def _f1_recipes() -> Dict[str, Recipe]:
    """Minimal F1 fixture recipe set (PRODUCE_MAIN/PRODUCE_AUX cost only energy)."""
    base = _industry_recipes()
    return {
        "NOOP": base["NOOP"],
        "REPAIR_MAIN": Recipe("REPAIR_MAIN", "main_shop", "DAMAGED", 1, (("energy", 2), ("parts", 1)), (), sets_asset=("main_shop", "ACTIVE"), refreshes_asset="main_shop"),
        "PRODUCE_MAIN": Recipe("PRODUCE_MAIN", "main_shop", "ACTIVE", 1, (("energy", 2),), (("batches", 3),)),
        "PRODUCE_AUX": Recipe("PRODUCE_AUX", "aux_unit", "ACTIVE", 1, (("energy", 3),), (("batches", 1),)),
    }


def _rollout_fsm(snap: Snapshot, goal: Goal, recipes: Dict[str, Recipe], budget: Budget) -> Snapshot:
    cur = snap
    while cur.tick < snap.horizon_deadline:
        plan = fsm_smart_rules(cur, goal, recipes, budget=budget)
        act = plan.first_action or "NOOP"
        vr = verify_action(cur, act, recipes, max_stale_ticks=budget.max_stale_ticks)
        if not (vr.ok or (budget.allow_tentative and vr.feasibility_class == "TENTATIVE_UNVERIFIED")):
            act = "NOOP"
        cur = step_snapshot(cur, act, recipes, advance_tick=True)
    return cur


def test_dr2_fixture_f1_and_f1b_abc() -> None:
    recipes = _f1_recipes()
    goal = Goal(target_batches=2, deadline_tick=2)

    # F1: fresh observation, main_shop=DAMAGED, aux_unit=ACTIVE, E=4, P=1, H=2
    snap_f1 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("ore", 10), ("parts", 1)),
        reserves=(("energy", 0), ("parts", 0)),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "DAMAGED")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(),
        obs_ages=(("aux_unit", 0), ("main_shop", 0)),
        solar_gen=0, battery_cap=10, horizon_deadline=2,
    )
    plan_f1 = fsm_smart_rules(snap_f1, goal, recipes, Budget(max_stale_ticks=0))
    assert plan_f1.first_action == "REPAIR_MAIN"
    assert plan_f1.proposed_plan == ("REPAIR_MAIN", "PRODUCE_MAIN")
    end_f1 = _rollout_fsm(snap_f1, goal, recipes, Budget(max_stale_ticks=0))
    assert dict(end_f1.resources)["batches"] == 3
    assert dict(end_f1.assets)["main_shop"] == "ACTIVE"

    # F1b: stale main_shop observed ACTIVE (age=1) while physical main_shop is DAMAGED
    snap_f1b_stale_obs = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("ore", 10), ("parts", 1)),
        reserves=(("energy", 0), ("parts", 0)),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "ACTIVE")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(),
        obs_ages=(("aux_unit", 0), ("main_shop", 1)),
        solar_gen=0, battery_cap=10, horizon_deadline=2,
    )
    # F1b-C: strict verifier (max_stale_ticks=0) blocks PRODUCE_MAIN -> dispatches PRODUCE_AUX (0 violations!)
    vr_main_strict = verify_action(snap_f1b_stale_obs, "PRODUCE_MAIN", recipes, max_stale_ticks=0)
    assert not vr_main_strict.ok and vr_main_strict.feasibility_class == "TENTATIVE_UNVERIFIED"
    plan_f1bc = fsm_smart_rules(snap_f1b_stale_obs, goal, recipes, Budget(max_stale_ticks=0))
    assert plan_f1bc.first_action == "PRODUCE_AUX"
    end_f1bc = _rollout_fsm(snap_f1b_stale_obs, goal, recipes, Budget(max_stale_ticks=0))
    assert dict(end_f1bc.resources)["batches"] == 1

    # F1b-A & F1b-B: blind trust (max_stale_ticks=1) attempts PRODUCE_MAIN at t=0, fails physically
    plan_blind = fsm_smart_rules(snap_f1b_stale_obs, goal, recipes, Budget(max_stale_ticks=1))
    assert plan_blind.first_action == "PRODUCE_MAIN"
    # At t=1 (0E penalty -> E=4), real main_shop=DAMAGED revealed, R=1 -> PRODUCE_AUX rescues 1 batch
    snap_f1ba_t1 = Snapshot(
        tick=1, state_rev=2, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("ore", 10), ("parts", 1)),
        reserves=(("energy", 0), ("parts", 0)),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "DAMAGED")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(), obs_ages=(("aux_unit", 0), ("main_shop", 0)),
        solar_gen=0, battery_cap=10, horizon_deadline=2,
    )
    assert fsm_smart_rules(snap_f1ba_t1, goal, recipes).first_action == "PRODUCE_AUX"
    # At t=1 (-2E penalty -> E=2), PRODUCE_AUX infeasible (3E), REPAIR_MAIN infeasible (R=1 < d_rep+1=2)
    snap_f1bb_t1 = Snapshot(
        tick=1, state_rev=2, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 2), ("ore", 10), ("parts", 1)),
        reserves=(("energy", 0), ("parts", 0)),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "DAMAGED")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(), obs_ages=(("aux_unit", 0), ("main_shop", 0)),
        solar_gen=0, battery_cap=10, horizon_deadline=2,
    )
    assert fsm_smart_rules(snap_f1bb_t1, goal, recipes).status == "INFEASIBLE"


def test_dr2_fixtures_f2_f3_f4_f5_f6() -> None:
    recipes = _industry_recipes()

    # F2: Greedy trap 1 — E=4, ore=0, solar=1, H=4, target=3
    snap_f2 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("metal", 0), ("ore", 0), ("parts", 0)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"), ("main_shop", "ACTIVE"), ("refinery", "ACTIVE")),
        capacities=(("aux_unit", 1), ("extractor", 1), ("main_shop", 1), ("refinery", 1)),
        queues=(), obs_ages=(), solar_gen=1, battery_cap=10, horizon_deadline=4,
    )
    goal_f2 = Goal(target_batches=3, deadline_tick=4)
    plan_f2 = fsm_smart_rules(snap_f2, goal_f2, recipes)
    assert plan_f2.proposed_plan == ("EXTRACT_ORE", "REFINE_METAL", "PRODUCE_MAIN")
    vp_f2 = verify_plan(snap_f2, plan_f2.proposed_plan, recipes, goal=goal_f2)
    assert vp_f2.feasible and vp_f2.goal_reached
    assert dict(vp_f2.final_snapshot.resources)["batches"] == 3

    # F3: Greedy trap 2 — E=6, metal=2, parts=1, assembler=OFFLINE, H=3, target=3
    snap_f3 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 2), ("ore", 0), ("parts", 1)),
        reserves=(("energy", 0),),
        assets=(("assembler", "OFFLINE"), ("fabricator", "ACTIVE")),
        capacities=(("assembler", 1), ("fabricator", 1)),
        queues=(), obs_ages=(), solar_gen=0, battery_cap=10, horizon_deadline=3,
    )
    goal_f3 = Goal(target_batches=3, deadline_tick=3)
    plan_f3 = fsm_smart_rules(snap_f3, goal_f3, recipes)
    assert plan_f3.proposed_plan == ("BUILD_ASSEMBLER", "ASSEMBLE_BATCH")
    vp_f3 = verify_plan(snap_f3, plan_f3.proposed_plan, recipes, goal=goal_f3)
    assert vp_f3.feasible and vp_f3.goal_reached
    assert dict(vp_f3.final_snapshot.assets)["assembler"] == "ACTIVE"
    assert dict(vp_f3.final_snapshot.resources)["batches"] == 3

    # F4: Full industrial chain with exogenous fault at t=3 (main_shop=DAMAGED, solar 2->1)
    cur = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 0), ("ore", 2), ("parts", 1)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"), ("fabricator", "ACTIVE"), ("main_shop", "ACTIVE"), ("refinery", "ACTIVE")),
        capacities=(("aux_unit", 1), ("extractor", 1), ("fabricator", 1), ("main_shop", 1), ("refinery", 1)),
        queues=(), obs_ages=(), solar_gen=2, battery_cap=10, horizon_deadline=8,
    )
    goal_f4 = Goal(target_batches=6, deadline_tick=8)
    for t in range(8):
        if t == 3:
            # Exogenous disturbance: main_shop -> DAMAGED, solar_gen 2 -> 1
            a_dict = dict(cur.assets)
            a_dict["main_shop"] = "DAMAGED"
            cur = Snapshot(**{**cur.__dict__, "assets": tuple(sorted(a_dict.items())), "solar_gen": 1})
        p = fsm_smart_rules(cur, goal_f4, recipes)
        act = p.first_action or "NOOP"
        assert verify_action(cur, act, recipes).ok
        cur = step_snapshot(cur, act, recipes, advance_tick=True)
    assert dict(cur.resources)["batches"] == 6
    assert dict(cur.resources)["energy"] == 5
    assert dict(cur.assets)["main_shop"] == "ACTIVE"

    # F5: Impossible within horizon (E=3, parts=0, metal=1, H=2, target=3, main_shop=DAMAGED)
    snap_f5 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 3), ("metal", 1), ("ore", 0), ("parts", 0)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "DAMAGED")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(), obs_ages=(), solar_gen=0, battery_cap=10, horizon_deadline=2,
    )
    goal_f5 = Goal(target_batches=3, deadline_tick=2)
    t0 = time.perf_counter()
    diag_f5 = diagnose_infeasibility(snap_f5, goal_f5, recipes)
    diag_ms = (time.perf_counter() - t0) * 1000.0
    assert diag_ms < 0.2
    assert diag_f5["feasible"] is False
    assert diag_f5["max_reachable"] == 1
    assert diag_f5["energy_ceiling"] == 3
    assert "main_shop" in diag_f5["damaged_assets"]
    assert diag_f5["damaged_assets"]["main_shop"]["missing_inputs"]["parts"] == 1
    plan_f5 = fsm_smart_rules(snap_f5, goal_f5, recipes)
    assert plan_f5.first_action == "PRODUCE_AUX"
    assert plan_f5.diagnostics["feasible"] is False

    # F6: Stale observation (main_shop age=2 > max_stale=1, aux_unit age=0)
    snap_f6 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 2), ("ore", 0), ("parts", 0)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "ACTIVE")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(),
        obs_ages=(("aux_unit", 0), ("main_shop", 2)),
        solar_gen=0, battery_cap=10, horizon_deadline=2,
    )
    goal_f6 = Goal(target_batches=2, deadline_tick=2)
    plan_f6_safe = fsm_smart_rules(snap_f6, goal_f6, recipes, Budget(max_stale_ticks=1, allow_tentative=False))
    assert plan_f6_safe.first_action == "PRODUCE_AUX"
    assert "PRODUCE_MAIN" in plan_f6_safe.diagnostics.get("blocked_tentative", [])

    plan_f6_tent = fsm_smart_rules(snap_f6, goal_f6, recipes, Budget(max_stale_ticks=1, allow_tentative=True))
    assert plan_f6_tent.status == "TENTATIVE_UNVERIFIED"
    assert plan_f6_tent.first_action == "PRODUCE_MAIN"


# ---------------------------------------------------------------------------
# 4. DR2 Mission Fixtures: M1, M2, M3 & verify_plan
# ---------------------------------------------------------------------------
def test_dr2_mission_fixtures_m1_m2_m3_and_verify_plan() -> None:
    recipes = _mission_recipes()
    goal_m6 = Goal(target_milestone=6, deadline_tick=10)

    # M1: Fuel trap (fuel=11, energy=8, res=(2,2), H=9) -> must NOT get stranded at M4
    snap_m1 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="mission", milestone_idx=0,
        resources=(("energy", 8), ("fuel", 11)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "ACTIVE"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(), obs_ages=(), solar_gen=1, battery_cap=15, horizon_deadline=9,
    )
    cur_m1 = snap_m1
    m1_actions = []
    for _ in range(9):
        p = fsm_smart_rules(cur_m1, goal_m6, recipes)
        act = p.first_action or "NOOP"
        assert verify_action(cur_m1, act, recipes).ok
        m1_actions.append(act)
        cur_m1 = step_snapshot(cur_m1, act, recipes, advance_tick=True)
        if cur_m1.milestone_idx >= 6:
            break
    assert cur_m1.milestone_idx == 6
    assert dict(cur_m1.resources)["fuel"] >= 2
    assert dict(cur_m1.resources)["energy"] >= 2
    vp_m1 = verify_plan(snap_m1, m1_actions, recipes, goal=goal_m6)
    assert vp_m1.feasible and vp_m1.goal_reached

    # M2: Thruster failure mid-flight at t=3 (in LEO M3)
    snap_m2 = Snapshot(
        tick=3, state_rev=4, model_rev=1, domain="mission", milestone_idx=3,
        resources=(("energy", 7), ("fuel", 9)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "DAMAGED"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(), obs_ages=(), solar_gen=1, battery_cap=15, horizon_deadline=10,
    )
    cur_m2 = snap_m2
    for _ in range(7):
        p = fsm_smart_rules(cur_m2, goal_m6, recipes)
        act = p.first_action or "NOOP"
        assert verify_action(cur_m2, act, recipes).ok
        cur_m2 = step_snapshot(cur_m2, act, recipes, advance_tick=True)
        if cur_m2.milestone_idx >= 6:
            break
    assert cur_m2.milestone_idx == 6

    # M3: Blocked by reserve floor at M3 (fuel=3, E=3, res=(2,2), thruster=DAMAGED)
    snap_m3 = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="mission", milestone_idx=3,
        resources=(("energy", 3), ("fuel", 3)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "OFFLINE"), ("thruster", "DAMAGED"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(), obs_ages=(), solar_gen=0, battery_cap=10, horizon_deadline=4,
    )
    plan_m3 = fsm_smart_rules(snap_m3, Goal(target_milestone=6, deadline_tick=4), recipes)
    assert plan_m3.status == "INFEASIBLE"
    assert plan_m3.first_action is None
    assert plan_m3.diagnostics["max_reachable"] == 3
    assert "thruster" in plan_m3.diagnostics["damaged_assets"]

    # verify_plan catches broken step cleanly
    vp_bad = verify_plan(snap_m1, ["FAST_LAUNCH", "DIRECT_ESCAPE"], recipes)
    assert not vp_bad.feasible
    assert vp_bad.first_failed_step == 0
    assert vp_bad.code == "PRECEDENCE_VIOLATION"


# ---------------------------------------------------------------------------
# 5. V1_RULES_FSM PolicyProtocol on Scenario A (seed=42) & Scenario C (seed=99)
# ---------------------------------------------------------------------------
def test_fsm_rules_policy_completes_scenario_a_and_scenario_c() -> None:
    policy = FSMRulesPolicy()
    assert isinstance(policy, PolicyProtocol)

    # Scenario A (seed=42) -> M1..M4 with 0 verifier violations
    policy.reset({"scenario": "ScenarioA"}, seed=42, cache_mode="cold")
    wa = ScenarioAMilestones("match-p2-A42", seed=42)
    ada = SwarmAdapter(LocalSimTransport(wa), tick_ms=1000, max_obs_age_ms=2000)

    for _ in range(15):
        if wa.state["done"]:
            break
        obs = ada.observe("commander-1", current_world_ms=wa.clock.world_ts_ms)
        prop = policy.act(obs)
        assert prop is not None
        cmd, rej = ada.validate(obs, prop, current_world_ms=wa.clock.world_ts_ms)
        assert rej is None and cmd is not None
        rec = ada.submit(cmd)
        policy.on_receipt(rec.to_dict())
        ada.reconcile(ada.observe("commander-1", current_world_ms=wa.clock.world_ts_ms))

    assert wa.state["success"] is True
    assert wa.state["milestones"] == ["LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE"]
    tel_a = policy.telemetry_snapshot()
    assert tel_a["verifier_violations"] == 0
    assert tel_a["last_decision_ms"] < 1.0

    # Scenario C (seed=99) 1-asset-per-tick plant -> M1..M4 with 0 verifier violations
    policy.reset({"scenario": "ScenarioC"}, seed=99, cache_mode="cold")
    wc = ScenarioCIndustrialOps("match-p2-C99", seed=99)
    adc = SwarmAdapter(LocalSimTransport(wc), tick_ms=1000, max_obs_age_ms=2000)

    for _ in range(25):
        if wc.state["done"]:
            break
        obs = adc.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        prop = policy.act(obs)
        if prop is not None:
            cmd, rej = adc.validate(obs, prop, current_world_ms=wc.clock.world_ts_ms)
            assert rej is None and cmd is not None
            rec = adc.submit(cmd)
            assert rec.state == AckStatus.ACCEPTED.value
            policy.on_receipt(rec.to_dict())
        assert wc.state["energy"] >= 1  # Never violates 1 energy unit (3600 kJ) reserve
        wc.step_tick()

    assert wc.state["success"] is True
    assert wc.state["sustained_ticks"] >= 5
    assert wc._milestones_from_progress() == ["M1", "M2", "M3", "M4"]
    tel_c = policy.telemetry_snapshot()
    assert tel_c["verifier_violations"] == 0
    assert tel_c["last_decision_ms"] < 1.0


def test_fsm_rules_policy_scenario_b_and_determinism() -> None:
    from swarm_rocket.sim_lab import ScenarioBSharedClock

    # Scenario B1
    wb1 = ScenarioBSharedClock("match-p2-B1", seed=7, variant="B1")
    adb1 = SwarmAdapter(LocalSimTransport(wb1), tick_ms=1000, max_obs_age_ms=2000)
    pol_b1 = FSMRulesPolicy(tick_ms=1000)
    pol_b1.reset({"scenario": "ScenarioB1"}, seed=7)
    for _ in range(15):
        if wb1.state["done"]:
            break
        o = adb1.observe("flight-ctrl-1", current_world_ms=wb1.clock.world_ts_ms)
        prop = pol_b1.act(o)
        if prop is not None:
            cmd, rej = adb1.validate(o, prop, current_world_ms=wb1.clock.world_ts_ms)
            assert rej is None and cmd is not None
            pol_b1.on_receipt(adb1.submit(cmd).to_dict())
        wb1.step_tick(1)
    assert wb1.state["success"] is True
    assert wb1.state["milestones"] == ["LAUNCH", "ORBITAL_ESCAPE"]

    # Scenario C across multiple seeds
    for s in (1, 7, 42, 99):
        wc = ScenarioCIndustrialOps(f"match-p2-C-{s}", seed=s)
        adc = SwarmAdapter(LocalSimTransport(wc), tick_ms=1000, max_obs_age_ms=2000)
        pol = FSMRulesPolicy()
        pol.reset({"scenario": "ScenarioC"}, seed=s)
        for _ in range(25):
            if wc.state["done"]:
                break
            o = adc.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
            prop = pol.act(o)
            if prop is not None:
                cmd, rej = adc.validate(o, prop, current_world_ms=wc.clock.world_ts_ms)
                assert rej is None and cmd is not None
                assert adc.submit(cmd).state == AckStatus.ACCEPTED.value
            wc.step_tick()
        assert wc.state["success"] is True
        assert pol.telemetry_snapshot()["verifier_violations"] == 0

    # Bit-identical determinism check on fsm_smart_rules
    recipes = _industry_recipes()
    snap = Snapshot(
        tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 0), ("ore", 2), ("parts", 1)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"), ("main_shop", "DAMAGED"), ("refinery", "ACTIVE")),
        capacities=(("aux_unit", 1), ("extractor", 1), ("main_shop", 1), ("refinery", 1)),
        queues=(), obs_ages=(), solar_gen=1, battery_cap=10, horizon_deadline=8,
    )
    g = Goal(target_batches=6, deadline_tick=8)
    assert fsm_smart_rules(snap, g, recipes) == fsm_smart_rules(snap, g, recipes)
