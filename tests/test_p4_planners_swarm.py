"""Comprehensive P4 unit & regression tests (RHC-A*, RHC-MILP Resident Daemon, VerifiedArchive, SequentialSwarmCoordinator)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import (
    AckStatus,
    ActionCommand,
    ActionProposal,
    AssetAvailability,
    AssetState,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    SubmitReceipt,
)
from swarm_rocket.coordinator import create_coordinator
from swarm_rocket.coordinator_swarm import (
    SWARM_3_ROLES,
    SWARM_4_ROLES,
    SequentialCycleContext,
    SequentialSwarmCoordinator,
)
from swarm_rocket.fsm_rules import PolicyProtocol, fsm_smart_rules
from swarm_rocket.ledger import DurableLedger
from swarm_rocket.planner_industry_milp import (
    RHCMILPPolicy,
    ResidentMILPDaemon,
    solve_industry_milp,
)
from swarm_rocket.planner_mission_astar import RHCAStarPolicy, rhc_astar
from swarm_rocket.sim_lab import ScenarioAMilestones
from swarm_rocket.transports.local_sim import LocalSimTransport
from swarm_rocket.verified_archive import (
    SessionContextManager,
    UnverifiedEntryError,
    VerifiedArchive,
    VerifiedArchiveProtocol,
    VerifiedEntry,
    make_strategy_hash,
)
from swarm_rocket.verify_action import (
    Budget,
    Goal,
    Recipe,
    Snapshot,
    load_recipes_yaml,
    step_snapshot,
    verify_action,
    verify_plan,
)

RECIPES_PATH = Path(__file__).resolve().parent.parent / "configs" / "recipes_lab.yaml"


def _mission_recipes() -> Dict[str, Recipe]:
    return load_recipes_yaml(RECIPES_PATH, domain="mission")


def _industry_recipes() -> Dict[str, Recipe]:
    return load_recipes_yaml(RECIPES_PATH, domain="industry")


def _f1_recipes() -> Dict[str, Recipe]:
    base = _industry_recipes()
    return {
        "NOOP": base["NOOP"],
        "REPAIR_MAIN": Recipe(
            "REPAIR_MAIN",
            "main_shop",
            "DAMAGED",
            1,
            (("energy", 2), ("parts", 1)),
            (),
            sets_asset=("main_shop", "ACTIVE"),
            refreshes_asset="main_shop",
        ),
        "PRODUCE_MAIN": Recipe("PRODUCE_MAIN", "main_shop", "ACTIVE", 1, (("energy", 2),), (("batches", 3),)),
        "PRODUCE_AUX": Recipe("PRODUCE_AUX", "aux_unit", "ACTIVE", 1, (("energy", 3),), (("batches", 1),)),
    }


# ---------------------------------------------------------------------------
# 1. RHC-A* Mission Planner (M1, M2, M3, Beating V1, Timeout Fallback, Policy)
# ---------------------------------------------------------------------------
def test_rhc_astar_m1_m2_m3_and_beats_v1() -> None:
    recipes = _mission_recipes()
    goal_m6 = Goal(target_milestone=6, deadline_tick=10)

    # M1: Fuel trap -> RHC-A* reaches M6 in t=7 with 0 violations
    snap_m1 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="mission",
        milestone_idx=0,
        resources=(("energy", 8), ("fuel", 11)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "ACTIVE"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=1,
        battery_cap=15,
        horizon_deadline=9,
    )
    plan_m1 = rhc_astar(snap_m1, goal_m6, recipes, horizon_cap=8, time_budget_ms=50.0)
    assert plan_m1.status == "FEASIBLE_OPTIMAL"
    assert len(plan_m1.proposed_plan) <= 7
    vp_m1 = verify_plan(snap_m1, plan_m1.proposed_plan, recipes, goal=goal_m6)
    assert vp_m1.feasible and vp_m1.goal_reached
    assert vp_m1.final_snapshot.tick <= 7
    assert vp_m1.final_snapshot.milestone_idx == 6
    assert dict(vp_m1.final_snapshot.resources)["fuel"] >= 2
    assert dict(vp_m1.final_snapshot.resources)["energy"] >= 2

    # Tight-energy case where V1 wastes 2E on SYNTH_FUEL and stalls, while RHC-A* reaches M6
    snap_tight = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="mission",
        milestone_idx=0,
        resources=(("energy", 11), ("fuel", 11)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "OFFLINE"), ("thruster", "ACTIVE"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=0,
        battery_cap=15,
        horizon_deadline=9,
    )
    cur_v1 = snap_tight
    for _ in range(9):
        p_v1 = fsm_smart_rules(cur_v1, goal_m6, recipes)
        if not p_v1.first_action:
            break
        cur_v1 = step_snapshot(cur_v1, p_v1.first_action, recipes, advance_tick=True)
        if cur_v1.milestone_idx >= 6:
            break
    assert cur_v1.milestone_idx < 6  # V1 fails due to unnecessary SYNTH_FUEL draining energy

    plan_tight = rhc_astar(snap_tight, goal_m6, recipes, horizon_cap=10, time_budget_ms=50.0)
    assert plan_tight.status == "FEASIBLE_OPTIMAL"
    vp_tight = verify_plan(snap_tight, plan_tight.proposed_plan, recipes, goal=goal_m6)
    assert vp_tight.feasible and vp_tight.goal_reached
    assert vp_tight.final_snapshot.milestone_idx == 6

    # M2: Thruster fault at t=3 in M3 -> RHC-A* reaches M6 safely (via GRAVITY_ASSIST_ESCAPE or REPAIR_THRUSTER)
    snap_m2 = Snapshot(
        tick=3,
        state_rev=4,
        model_rev=1,
        domain="mission",
        milestone_idx=3,
        resources=(("energy", 7), ("fuel", 9)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "DAMAGED"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=1,
        battery_cap=15,
        horizon_deadline=10,
    )
    plan_m2 = rhc_astar(snap_m2, goal_m6, recipes, horizon_cap=8, time_budget_ms=50.0)
    assert plan_m2.status == "FEASIBLE_OPTIMAL"
    vp_m2 = verify_plan(snap_m2, plan_m2.proposed_plan, recipes, goal=goal_m6)
    assert vp_m2.feasible and vp_m2.goal_reached
    assert vp_m2.final_snapshot.milestone_idx == 6

    # M3: Reserve-blocked at M3 -> INFEASIBLE with diagnose_infeasibility() explanation
    snap_m3 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="mission",
        milestone_idx=3,
        resources=(("energy", 3), ("fuel", 3)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "OFFLINE"), ("thruster", "DAMAGED"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=0,
        battery_cap=10,
        horizon_deadline=4,
    )
    plan_m3 = rhc_astar(snap_m3, Goal(target_milestone=6, deadline_tick=4), recipes, horizon_cap=8)
    assert plan_m3.status == "INFEASIBLE"
    assert plan_m3.first_action is None
    assert plan_m3.diagnostics["max_reachable"] == 3
    assert "thruster" in plan_m3.diagnostics["damaged_assets"]
    assert plan_m3.abstention_reason is not None and "max_milestone=M3<M6" in plan_m3.abstention_reason


def test_rhc_astar_timeout_fallback_and_policy_protocol() -> None:
    recipes = _mission_recipes()
    goal_m6 = Goal(target_milestone=6, deadline_tick=10)
    snap_m1 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="mission",
        milestone_idx=0,
        resources=(("energy", 8), ("fuel", 11)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "ACTIVE"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=1,
        battery_cap=15,
        horizon_deadline=9,
    )

    # Timeout with time_budget_ms=0.0 -> TIMEOUT_NO_SOLUTION + fsm_smart_rules fallback
    p_to0 = rhc_astar(snap_m1, goal_m6, recipes, time_budget_ms=0.0)
    assert p_to0.status == "TIMEOUT_NO_SOLUTION"
    assert p_to0.abstention_reason == "TIMEOUT_NO_SOLUTION"
    assert p_to0.diagnostics.get("fallback") == "fsm_smart_rules"
    assert p_to0.first_action == "PRE_LAUNCH_CHECK"
    assert verify_action(snap_m1, p_to0.first_action, recipes).ok

    # Timeout via max_expansions=1 without incumbent
    p_exp1 = rhc_astar(snap_m1, goal_m6, recipes, max_expansions=1, time_budget_ms=10.0)
    assert p_exp1.status in ("TIMEOUT_NO_SOLUTION", "FEASIBLE_PARTIAL")
    assert p_exp1.first_action is not None
    assert verify_action(snap_m1, p_exp1.first_action, recipes).ok

    # RHCAStarPolicy satisfies PolicyProtocol and completes ScenarioA seed=42
    pol = RHCAStarPolicy(time_budget_ms=25.0)
    assert isinstance(pol, PolicyProtocol)
    assert pol.variant_id == "V2_RHC_ASTAR"
    pol.reset({"scenario": "ScenarioA"}, seed=42)

    wa = ScenarioAMilestones("match-p4-A42", seed=42)
    ada = SwarmAdapter(LocalSimTransport(wa), tick_ms=1000, max_obs_age_ms=2000)
    for _ in range(15):
        if wa.state["done"]:
            break
        obs = ada.observe("commander-1", current_world_ms=wa.clock.world_ts_ms)
        prop = pol.act(obs)
        assert prop is not None
        cmd, rej = ada.validate(obs, prop, current_world_ms=wa.clock.world_ts_ms)
        assert rej is None and cmd is not None
        rec = ada.submit(cmd)
        pol.on_receipt(rec.to_dict())
        ada.reconcile(ada.observe("commander-1", current_world_ms=wa.clock.world_ts_ms))

    assert wa.state["success"] is True
    assert wa.state["milestones"] == ["LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE"]


# ---------------------------------------------------------------------------
# 2. RHC-MILP ResidentMILPDaemon (Warmup, M=6 Latency, Determinism, F1..F6, Circuit Breaker)
# ---------------------------------------------------------------------------
def _make_m6_snapshot(seed_offset: int = 0) -> Snapshot:
    return Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(
            ("batches", 0),
            ("energy", 8 + (seed_offset % 3)),
            ("metal", 2),
            ("ore", 4),
            ("parts", 1),
        ),
        reserves=(("energy", 1), ("parts", 0)),
        assets=(
            ("assembler", "ACTIVE"),
            ("aux_unit", "ACTIVE"),
            ("extractor", "ACTIVE"),
            ("fabricator", "ACTIVE"),
            ("main_shop", "ACTIVE"),
            ("main_shop_2", "DAMAGED"),
            ("refinery", "ACTIVE"),
        ),
        capacities=(
            ("assembler", 1),
            ("aux_unit", 1),
            ("extractor", 1),
            ("fabricator", 1),
            ("main_shop", 1),
            ("main_shop_2", 1),
            ("refinery", 1),
        ),
        queues=(),
        obs_ages=(),
        solar_gen=2,
        battery_cap=16,
        horizon_deadline=6,
    )


def test_resident_milp_daemon_warmup_latency_and_5x_determinism() -> None:
    recipes = _industry_recipes()
    daemon = ResidentMILPDaemon(time_limit_ms=50.0, horizon_cap=4, tick_ms=100)
    warmup_ms = daemon.warmup()
    assert daemon.is_warmed_up is True
    assert daemon.active_backend == "highspy"
    assert warmup_ms >= 0.0

    # Warm p95 <= 50% tick (50% of 100 ms = 50 ms) across 15 M=6 solves
    m6_snap = _make_m6_snapshot()
    m6_goal = Goal(target_batches=12, deadline_tick=6)
    m6_budget = Budget(time_budget_ms=50.0, horizon_cap=4, max_deterministic_work=20000)

    for i in range(15):
        s_i = _make_m6_snapshot(i)
        res = daemon.solve(s_i, m6_goal, recipes, budget=m6_budget, max_actions_per_tick=None)
        assert res.status in ("FEASIBLE_OPTIMAL", "FEASIBLE_PARTIAL")
        assert res.first_action is not None

    warm_p95 = daemon.warm_p95_ms()
    assert warm_p95 <= 0.50 * daemon.tick_ms

    # Determinism across 5 consecutive runs
    runs = []
    for _ in range(5):
        r = daemon.solve(m6_snap, m6_goal, recipes, budget=m6_budget, max_actions_per_tick=None)
        runs.append((r.status, r.first_action, r.proposed_plan, r.estimated_cost, r.diagnostics.get("parallel_schedule")))
    assert all(x == runs[0] for x in runs)


def test_rhc_milp_fixtures_f1_to_f6() -> None:
    daemon = ResidentMILPDaemon(time_limit_ms=50.0, horizon_cap=6, tick_ms=100)
    daemon.warmup()

    # F1 -> REPAIR_MAIN -> PRODUCE_MAIN -> 3 batches
    f1_rec = _f1_recipes()
    snap_f1 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("ore", 10), ("parts", 1)),
        reserves=(("energy", 0), ("parts", 0)),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "DAMAGED")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(),
        obs_ages=(("aux_unit", 0), ("main_shop", 0)),
        solar_gen=0,
        battery_cap=10,
        horizon_deadline=2,
    )
    p_f1 = solve_industry_milp(snap_f1, Goal(target_batches=2, deadline_tick=2), f1_rec, daemon=daemon)
    assert p_f1.status == "FEASIBLE_OPTIMAL"
    assert p_f1.proposed_plan == ("REPAIR_MAIN", "PRODUCE_MAIN")
    vp_f1 = verify_plan(snap_f1, p_f1.proposed_plan, f1_rec, goal=Goal(target_batches=2, deadline_tick=2))
    assert vp_f1.feasible and dict(vp_f1.final_snapshot.resources)["batches"] == 3

    recipes = _industry_recipes()

    # F2 -> EXTRACT_ORE -> REFINE_METAL -> PRODUCE_MAIN -> 3 batches
    snap_f2 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("metal", 0), ("ore", 0), ("parts", 0)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"), ("main_shop", "ACTIVE"), ("refinery", "ACTIVE")),
        capacities=(("aux_unit", 1), ("extractor", 1), ("main_shop", 1), ("refinery", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=1,
        battery_cap=10,
        horizon_deadline=4,
    )
    p_f2 = solve_industry_milp(snap_f2, Goal(target_batches=3, deadline_tick=4), recipes, daemon=daemon)
    assert p_f2.status == "FEASIBLE_OPTIMAL"
    assert p_f2.proposed_plan[:3] == ("EXTRACT_ORE", "REFINE_METAL", "PRODUCE_MAIN")
    vp_f2 = verify_plan(snap_f2, p_f2.proposed_plan, recipes, goal=Goal(target_batches=3, deadline_tick=4))
    assert vp_f2.feasible and dict(vp_f2.final_snapshot.resources)["batches"] == 3

    # F3 -> BUILD_ASSEMBLER -> ASSEMBLE_BATCH -> 3 batches
    snap_f3 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 2), ("ore", 0), ("parts", 1)),
        reserves=(("energy", 0),),
        assets=(("assembler", "OFFLINE"), ("fabricator", "ACTIVE")),
        capacities=(("assembler", 1), ("fabricator", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=0,
        battery_cap=10,
        horizon_deadline=3,
    )
    p_f3 = solve_industry_milp(snap_f3, Goal(target_batches=3, deadline_tick=3), recipes, daemon=daemon)
    assert p_f3.status == "FEASIBLE_OPTIMAL"
    assert p_f3.proposed_plan[:2] == ("BUILD_ASSEMBLER", "ASSEMBLE_BATCH")
    vp_f3 = verify_plan(snap_f3, p_f3.proposed_plan, recipes, goal=Goal(target_batches=3, deadline_tick=3))
    assert vp_f3.feasible and dict(vp_f3.final_snapshot.resources)["batches"] == 3

    # F4 -> 6 batches at t=6, E=5 at t=8, main_shop=ACTIVE
    cur = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 0), ("ore", 2), ("parts", 1)),
        reserves=(("energy", 0),),
        assets=(
            ("aux_unit", "ACTIVE"),
            ("extractor", "ACTIVE"),
            ("fabricator", "ACTIVE"),
            ("main_shop", "ACTIVE"),
            ("refinery", "ACTIVE"),
        ),
        capacities=(
            ("aux_unit", 1),
            ("extractor", 1),
            ("fabricator", 1),
            ("main_shop", 1),
            ("refinery", 1),
        ),
        queues=(),
        obs_ages=(),
        solar_gen=2,
        battery_cap=10,
        horizon_deadline=8,
    )
    goal_f4 = Goal(target_batches=6, deadline_tick=8)
    batches_at_6 = None
    for t in range(8):
        if t == 3:
            a_dict = dict(cur.assets)
            a_dict["main_shop"] = "DAMAGED"
            cur = Snapshot(**{**cur.__dict__, "assets": tuple(sorted(a_dict.items())), "solar_gen": 1})
        p = solve_industry_milp(cur, goal_f4, recipes, budget=Budget(horizon_cap=5), daemon=daemon)
        act = p.first_action or "NOOP"
        assert verify_action(cur, act, recipes).ok
        cur = step_snapshot(cur, act, recipes, advance_tick=True)
        if cur.tick == 6:
            batches_at_6 = dict(cur.resources)["batches"]
    assert batches_at_6 == 6
    assert dict(cur.resources)["batches"] == 6
    assert dict(cur.resources)["energy"] == 5
    assert dict(cur.assets)["main_shop"] == "ACTIVE"

    # F5 -> INFEASIBLE + explanation + palliative PRODUCE_AUX
    snap_f5 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 3), ("metal", 1), ("ore", 0), ("parts", 0)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "DAMAGED")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(),
        obs_ages=(),
        solar_gen=0,
        battery_cap=10,
        horizon_deadline=2,
    )
    p_f5 = solve_industry_milp(snap_f5, Goal(target_batches=3, deadline_tick=2), recipes, daemon=daemon)
    assert p_f5.status == "INFEASIBLE"
    assert p_f5.first_action == "PRODUCE_AUX"
    assert p_f5.diagnostics["feasible"] is False
    assert p_f5.diagnostics["max_reachable"] == 1

    # F6 -> allow_tentative=False uses PRODUCE_AUX; allow_tentative=True returns TENTATIVE_UNVERIFIED (PRODUCE_MAIN)
    snap_f6 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 2), ("ore", 0), ("parts", 0)),
        reserves=(("energy", 0),),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "ACTIVE")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(),
        obs_ages=(("aux_unit", 0), ("main_shop", 2)),
        solar_gen=0,
        battery_cap=10,
        horizon_deadline=2,
    )
    goal_f6 = Goal(target_batches=2, deadline_tick=2)
    p_f6_safe = solve_industry_milp(
        snap_f6, goal_f6, recipes, Budget(max_stale_ticks=1, allow_tentative=False), daemon=daemon
    )
    assert p_f6_safe.first_action == "PRODUCE_AUX"
    assert "PRODUCE_MAIN" in p_f6_safe.diagnostics.get("blocked_tentative", [])

    p_f6_tent = solve_industry_milp(
        snap_f6, goal_f6, recipes, Budget(max_stale_ticks=1, allow_tentative=True), daemon=daemon
    )
    assert p_f6_tent.status == "TENTATIVE_UNVERIFIED"
    assert p_f6_tent.first_action == "PRODUCE_MAIN"


def test_milp_scipy_fallback_circuit_breaker_and_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = _industry_recipes()
    f1_rec = _f1_recipes()
    snap_f1 = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 4), ("ore", 10), ("parts", 1)),
        reserves=(("energy", 0), ("parts", 0)),
        assets=(("aux_unit", "ACTIVE"), ("main_shop", "DAMAGED")),
        capacities=(("aux_unit", 1), ("main_shop", 1)),
        queues=(),
        obs_ages=(("aux_unit", 0), ("main_shop", 0)),
        solar_gen=0,
        battery_cap=10,
        horizon_deadline=2,
    )
    goal_f1 = Goal(target_batches=2, deadline_tick=2)

    # 1. Automatic fallback to scipy.optimize.milp when highspy fails to initialize
    d_scipy = ResidentMILPDaemon(backend="highspy", tick_ms=100)
    with patch.object(d_scipy, "_init_highs", side_effect=RuntimeError("mock highspy init failure")):
        d_scipy.warmup()
    assert d_scipy.active_backend == "scipy"
    assert d_scipy.fallback_reason is not None and "mock highspy init failure" in d_scipy.fallback_reason
    res_scipy = d_scipy.solve(snap_f1, goal_f1, f1_rec)
    assert res_scipy.status == "FEASIBLE_OPTIMAL"
    assert res_scipy.proposed_plan == ("REPAIR_MAIN", "PRODUCE_MAIN")

    # 2. 20-tick >70% tick latency circuit breaker trips to fsm_smart_rules
    d_cb = ResidentMILPDaemon(tick_ms=50, window_size=20, cb_ratio_threshold=0.70)
    d_cb.warmup()
    for _ in range(19):
        d_cb.record_latency(40.0)  # > 35.0 ms (70% of 50 ms)
    assert d_cb.circuit_open is False
    d_cb.record_latency(40.0)  # 20th tick triggers breaker
    assert d_cb.circuit_open is True
    assert d_cb.warm_p95_ms() > 0.70 * 50.0
    res_cb = d_cb.solve(snap_f1, goal_f1, f1_rec)
    assert res_cb.diagnostics.get("circuit_breaker_tripped") is True
    assert res_cb.diagnostics.get("fallback") == "fsm_smart_rules"
    assert res_cb.first_action == "REPAIR_MAIN"

    # 3. >2 consecutive TIMEOUT_NO_SOLUTION trips circuit breaker
    d_to = ResidentMILPDaemon(tick_ms=100, max_consecutive_timeouts=2)
    d_to.warmup()
    for _ in range(3):
        r_to = d_to.solve(snap_f1, goal_f1, f1_rec, budget=Budget(time_budget_ms=0.0))
        assert r_to.status == "TIMEOUT_NO_SOLUTION"
    assert d_to.circuit_open is True
    r_post_to = d_to.solve(snap_f1, goal_f1, f1_rec, budget=Budget(time_budget_ms=50.0))
    assert r_post_to.diagnostics.get("circuit_breaker_tripped") is True

    # 4. PLANNER_MODE=fsm_only routes immediately to fsm_smart_rules
    monkeypatch.setenv("PLANNER_MODE", "fsm_only")
    d_env = ResidentMILPDaemon(tick_ms=100)
    d_env.warmup()
    r_env = d_env.solve(snap_f1, goal_f1, f1_rec)
    assert r_env.diagnostics.get("circuit_breaker_tripped") is True
    assert r_env.diagnostics.get("circuit_reason") == "PLANNER_MODE=fsm_only"
    monkeypatch.delenv("PLANNER_MODE")

    # 5. RHCMILPPolicy PolicyProtocol check
    pol_milp = RHCMILPPolicy(variant_id="V2_SEARCH_HORIZON", recipes=recipes, domain="industry")
    assert isinstance(pol_milp, PolicyProtocol)
    assert pol_milp.variant_id == "V2_SEARCH_HORIZON"
    pol_milp.reset({"scenario": "F2"}, seed=1)
    env_ind = ObservationEnvelope(
        match_id="m-ind",
        episode_id="ep-ind",
        scenario_id="F2",
        seed=1,
        state_rev=1,
        world_tick=0,
        world_ts_ms=0,
        resources={"energy_kj": 4.0 * ENERGY_KWH_TO_KJ, "ore": 0.0, "metal": 0.0, "parts": 0.0, "batches": 0.0},
        reserves={"energy_kj": 0.0},
        assets={
            "aux_unit": AssetState("aux_unit", "aux", AssetAvailability.IDLE.value),
            "extractor": AssetState("extractor", "ext", AssetAvailability.IDLE.value),
            "main_shop": AssetState("main_shop", "shop", AssetAvailability.IDLE.value),
            "refinery": AssetState("refinery", "ref", AssetAvailability.IDLE.value),
        },
        raw_state={"solar_gen": 1, "energy_cap": 10, "max_ticks": 4, "target_batches": 3},
    )
    prop_ind = pol_milp.act(env_ind)
    assert prop_ind is not None and prop_ind.action_type == "EXTRACT_ORE"


# ---------------------------------------------------------------------------
# 3. VerifiedArchive & SessionContextManager
# ---------------------------------------------------------------------------
def test_verified_archive_top_k_session_reset_and_rejects_prose(tmp_path: Path) -> None:
    db_path = tmp_path / "archive.sqlite"
    jsonl_path = tmp_path / "archive.jsonl"
    ledger = DurableLedger(str(db_path), str(jsonl_path))
    archive = VerifiedArchive(ledger=ledger)
    assert isinstance(archive, VerifiedArchiveProtocol)

    # Record 4 verified entries for match-va-1
    archive.record_verified(
        match_id="match-va-1",
        milestone=3,
        cycles=8,
        energy_margin_kj=7200.0,
        verified_steps=("PRE_LAUNCH_CHECK", "FAST_LAUNCH"),
        verified=True,
    )
    archive.record_verified(
        match_id="match-va-1",
        milestone=4,
        cycles=9,
        energy_margin_kj=10800.0,
        verified_steps=("PRE_LAUNCH_CHECK", "FAST_LAUNCH", "DIRECT_ESCAPE"),
        verified=True,
    )
    archive.record_verified(
        match_id="match-va-1",
        milestone=4,
        cycles=7,
        energy_margin_kj=14400.0,
        verified_steps=("PRE_LAUNCH_CHECK", "SYNTH_FUEL", "FAST_LAUNCH", "DIRECT_ESCAPE"),
        verified=True,
    )
    archive.record_verified(
        match_id="match-va-1",
        milestone=4,
        cycles=7,
        energy_margin_kj=21600.0,
        verified_steps=("PRE_LAUNCH_CHECK", "ECO_LAUNCH", "DIRECT_ESCAPE"),
        verified=True,
    )

    top3 = archive.top_k(match_id="match-va-1", k=3)
    assert len(top3) == 3
    assert top3[0].milestone == 4 and top3[0].cycles == 7 and top3[0].energy_margin_kj == pytest.approx(21600.0)
    assert top3[1].milestone == 4 and top3[1].cycles == 7 and top3[1].energy_margin_kj == pytest.approx(14400.0)
    assert top3[2].milestone == 4 and top3[2].cycles == 9

    # Rejects unverified entries & prose
    with pytest.raises(UnverifiedEntryError):
        archive.record_verified(
            match_id="match-va-1",
            milestone=4,
            cycles=5,
            energy_margin_kj=5000.0,
            verified_steps=("FAST_LAUNCH",),
            verified=False,
        )
    with pytest.raises(UnverifiedEntryError):
        archive.record_verified(
            match_id="match-va-1",
            milestone=4,
            cycles=5,
            energy_margin_kj=5000.0,
            verified_steps=("FAST_LAUNCH",),
            extra={"llm_advice": "You should launch quickly before the storm hits"},
            verified=True,
        )
    with pytest.raises(UnverifiedEntryError):
        archive.record_verified(
            match_id="match-va-1",
            milestone=4,
            cycles=5,
            energy_margin_kj=5000.0,
            verified_steps=("FAST_LAUNCH",),
            extra={"note": "This is unverified free form narrative prose stored in extra"},
            verified=True,
        )

    # SessionContextManager resets every <= 3 cycles initialized from top_k(3)
    with pytest.raises(ValueError):
        SessionContextManager(max_continuation_cycles=4, archive=archive)

    scm = SessionContextManager(max_continuation_cycles=3, archive=archive)
    c1 = scm.begin_cycle("operations", match_id="match-va-1")
    assert c1["reset"] is True and c1["cycle_in_session"] == 1 and len(c1["top_k_context"]) == 3
    scm.record_fact(
        "operations",
        VerifiedEntry(
            entry_id="f-1",
            match_id="match-va-1",
            milestone=4,
            cycles=7,
            energy_margin_kj=21600.0,
            strategy_hash=make_strategy_hash(("FAST_LAUNCH",)),
            verified_steps=("FAST_LAUNCH",),
        ),
    )

    c2 = scm.begin_cycle("operations", match_id="match-va-1")
    assert c2["reset"] is False and c2["cycle_in_session"] == 2 and len(c2["facts"]) == 1

    c3 = scm.begin_cycle("operations", match_id="match-va-1")
    assert c3["reset"] is False and c3["cycle_in_session"] == 3 and len(c3["facts"]) == 1

    c4 = scm.begin_cycle("operations", match_id="match-va-1")
    assert c4["reset"] is True and c4["cycle_in_session"] == 1 and c4["facts"] == []
    assert len(c4["top_k_context"]) == 3
    assert c4["reset_count"] == 2
    ledger.close()


# ---------------------------------------------------------------------------
# 4. SequentialSwarmCoordinator (swarm-3 / swarm-4, Overshoot Prevention, 0 Double Commits)
# ---------------------------------------------------------------------------
class _SwarmMockEnv:
    def __init__(self, initial_energy_kj: float = 100800.0, supports_idempotency: bool = False):
        self.supports_idempotency = supports_idempotency
        self.supports_action_lookup = False
        self.state_rev = 15
        self.world_tick = 14
        self.energy_kj = initial_energy_kj
        self.ore = 5.0
        self.assets: Dict[str, Dict[str, Any]] = {
            "fab_press_1": {"asset_id": "fab_press_1", "kind": "press", "availability": "IDLE", "health": 0.54},
            "fab_press_2": {"asset_id": "fab_press_2", "kind": "press", "availability": "IDLE", "health": 0.95},
            "rocket-1": {"asset_id": "rocket-1", "kind": "vehicle", "availability": "IDLE", "health": 1.0},
            "power_bus": {"asset_id": "power_bus", "kind": "bus", "availability": "IDLE", "health": 1.0},
        }
        self.milestones: List[str] = ["LAUNCH"]
        self.last_applied: List[str] = []
        self.server_commits = 0
        self.drop_next_ack = False

    async def snapshot(self) -> Dict[str, Any]:
        return {
            "match_id": "match-swarm-01",
            "state_rev": self.state_rev,
            "world_tick": self.world_tick,
            "resources": {"energy_kj": self.energy_kj, "ore": self.ore},
            "assets": {k: dict(v) for k, v in self.assets.items()},
            "milestones": list(self.milestones),
            "last_applied_action_ids": list(self.last_applied),
        }

    async def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        return None

    async def commit(self, cmd: ActionCommand) -> SubmitReceipt:
        self.server_commits += 1
        self.state_rev += 1
        self.energy_kj -= float(cmd.resource_req.get("energy_kj", 0.0))
        self.ore -= float(cmd.resource_req.get("ore", 0.0))
        for k, v in cmd.expected_post.items():
            if cmd.asset_id in self.assets and k in ("availability", "health", "fault_code"):
                self.assets[cmd.asset_id][k] = v
        self.last_applied.append(cmd.action_id)
        if self.drop_next_ack:
            self.drop_next_ack = False
            return SubmitReceipt(
                match_id=cmd.match_id,
                action_id=cmd.action_id,
                state=AckStatus.UNCERTAIN_TRANSPORT.value,
                reason_code="ack_lost",
            )
        return SubmitReceipt(
            match_id=cmd.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            server_revision=self.state_rev,
            server_world_tick=self.world_tick,
            ack_ts_ms=self.world_tick * 1000,
        )


def test_sequential_swarm_coordinator_modes_overshoot_and_zero_double_commits(tmp_path: Path) -> None:
    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "swarm.sqlite"), str(tmp_path / "swarm.jsonl"))
        env = _SwarmMockEnv(initial_energy_kj=100800.0, supports_idempotency=False)  # 28 kWh

        # Factory hook creates swarm-3 & swarm-4
        c3 = create_coordinator(mode="swarm-3", env=env, ledger=ledger, max_actions_per_cycle=2)
        assert isinstance(c3, SequentialSwarmCoordinator)
        assert c3.roles == SWARM_3_ROLES

        # Run a swarm-3 execute_cycle first with 3 roles (operations, logistics, maintenance)
        res3 = await c3.execute_cycle(
            "match-swarm-01",
            {
                "operations": lambda ctx: [
                    ActionProposal(
                        proposal_id="p-s3-ops",
                        origin="operations",
                        asset_id="fab_press_2",
                        action_type="FABRICATE_PART",
                        resource_req={"energy_kj": 36000.0},
                        expected_rev=ctx.state_rev,
                        expires_at_tick=ctx.world_tick + 2,
                        priority=80,
                    )
                ],
                "logistics": lambda ctx: [
                    ActionProposal(
                        proposal_id="p-s3-log",
                        origin="logistics",
                        asset_id="power_bus",
                        action_type="ATTEST_ENERGY",
                        expected_rev=ctx.state_rev,
                        expires_at_tick=ctx.world_tick + 2,
                        priority=10,
                    )
                ],
                "maintenance": lambda ctx: [
                    ActionProposal(
                        proposal_id="p-s3-maint",
                        origin="maintenance",
                        asset_id="fab_press_2",
                        action_type="ATTEST_HEALTH",
                        expected_rev=ctx.state_rev,
                        expires_at_tick=ctx.world_tick + 2,
                        priority=10,
                    )
                ],
            },
        )
        assert res3["mode"] == "swarm-3"
        assert res3["sequential_order"] == ["logistics", "maintenance", "operations"]
        assert len(res3["approved"]) == 1
        assert env.server_commits == 1

        # Reset env energy/commits for swarm-4 overshoot & lost-ACK test
        env.energy_kj = 100800.0
        env.server_commits = 0

        c4 = create_coordinator(mode="swarm-4", env=env, ledger=ledger, max_actions_per_cycle=3, max_concurrency=4)
        assert isinstance(c4, SequentialSwarmCoordinator)
        assert c4.roles == SWARM_4_ROLES

        # Enforce max_concurrency <= 4
        with pytest.raises(ValueError):
            create_coordinator(mode="swarm-3", env=env, ledger=ledger, max_concurrency=5)

        # Sequential specialist visibility prevents simultaneous overshoot:
        # Energy=100800 kJ (28 kWh); logistics derates cap to 90000 kJ (25 kWh);
        # maintenance reserves 54000 kJ (15 kWh) & vetoes fab_press_1 -> remaining=36000 kJ (10 kWh);
        # operations sees remaining=36000 kJ & vetoed fab_press_1 so proposes on fab_press_2 (36000 kJ);
        # flight sees remaining=0 kJ and does NOT overshoot!
        async def _logistics(ctx: SequentialCycleContext) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-log-1",
                    origin="logistics",
                    asset_id="power_bus",
                    action_type="ATTEST_ENERGY",
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=10,
                    energy_cap_hint_kj=90000.0,
                )
            ]

        async def _maintenance(ctx: SequentialCycleContext) -> List[ActionProposal]:
            assert ctx.energy_remaining_kj == pytest.approx(90000.0)
            return [
                ActionProposal(
                    proposal_id="p-maint-1",
                    origin="maintenance",
                    asset_id="fab_press_1",
                    action_type="INSPECT_AND_CONDITION",
                    resource_req={"energy_kj": 54000.0},
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=90,
                    veto_assets=("fab_press_1",),
                    expected_post={"health": 0.94},
                )
            ]

        async def _operations(ctx: SequentialCycleContext) -> List[ActionProposal]:
            assert "fab_press_1" in ctx.vetoed_assets
            assert ctx.energy_remaining_kj == pytest.approx(36000.0)
            if ctx.can_propose("fab_press_2", energy_kj=36000.0):
                return [
                    ActionProposal(
                        proposal_id="p-ops-1",
                        origin="operations",
                        asset_id="fab_press_2",
                        action_type="FABRICATE_PART",
                        resource_req={"energy_kj": 36000.0},
                        expected_rev=ctx.state_rev,
                        expires_at_tick=ctx.world_tick + 2,
                        priority=80,
                    )
                ]
            return []

        async def _flight(ctx: SequentialCycleContext) -> List[ActionProposal]:
            # Sees 0 kJ left after maintenance + operations, avoiding simultaneous overshoot
            assert ctx.energy_remaining_kj == pytest.approx(0.0)
            if ctx.can_propose("rocket-1", energy_kj=36000.0):
                return [
                    ActionProposal(
                        proposal_id="p-flight-1",
                        origin="flight",
                        asset_id="rocket-1",
                        action_type="BURN_ESCAPE",
                        resource_req={"energy_kj": 36000.0},
                        expected_rev=ctx.state_rev,
                        expires_at_tick=ctx.world_tick + 2,
                        priority=75,
                    )
                ]
            return []

        # Inject lost ACK on first commit to verify Nivel 0 recovery + 0 double commits
        env.drop_next_ack = True
        res = await c4.execute_cycle(
            "match-swarm-01",
            {
                "flight": _flight,
                "operations": _operations,
                "maintenance": _maintenance,
                "logistics": _logistics,
            },
        )
        assert res["sequential_order"] == ["logistics", "maintenance", "operations", "flight"]
        assert len(res["approved"]) == 2
        assert res["rejected"] == []
        assert env.server_commits == 2  # Zero double commits!
        assert ledger.quarantined_assets("match-swarm-01") == []
        assert ledger.unresolved("match-swarm-01") == []
        assert len(res["archive_entries"]) >= 1
        assert c4.archive.count("match-swarm-01") >= 1
        ledger.close()

    asyncio.run(_run())


def test_sequential_swarm_nivel0_second_action_lost_ack_and_archive(tmp_path: Path) -> None:
    """B7 regression: in swarm-3 Nivel 0 with max_actions_per_cycle=3, 1st succeeds & 2nd (expected_post={}) drops ACK."""

    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "swarm_b7.sqlite"), str(tmp_path / "swarm_b7.jsonl"))
        env = _SwarmMockEnv(initial_energy_kj=100800.0, supports_idempotency=False)
        env.assets["fab-1"] = {"asset_id": "fab-1", "kind": "fab", "availability": "IDLE", "health": 1.0}
        env.assets["miner-1"] = {"asset_id": "miner-1", "kind": "miner", "availability": "IDLE", "health": 1.0}

        # Intercept commit to drop ACK specifically on the 2nd call (miner-1) after applying server effect
        orig_commit = env.commit
        commit_seq = 0

        async def _drop_second_ack(cmd: ActionCommand) -> SubmitReceipt:
            nonlocal commit_seq
            commit_seq += 1
            if commit_seq == 2:
                env.drop_next_ack = True
            return await orig_commit(cmd)

        env.commit = _drop_second_ack  # type: ignore[method-assign]

        c3 = create_coordinator(
            mode="swarm-3",
            env=env,
            ledger=ledger,
            max_actions_per_cycle=3,
        )
        assert isinstance(c3, SequentialSwarmCoordinator)

        async def _logistics(ctx: SequentialCycleContext) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-log-b7",
                    origin="logistics",
                    asset_id="power_bus",
                    action_type="ATTEST_ENERGY",
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=10,
                )
            ]

        async def _maintenance(ctx: SequentialCycleContext) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-maint-b7",
                    origin="maintenance",
                    asset_id="power_bus",
                    action_type="ATTEST_HEALTH",
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=10,
                )
            ]

        async def _operations(ctx: SequentialCycleContext) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-ops-fab1",
                    origin="operations",
                    asset_id="fab-1",
                    action_type="FABRICATE_PART",
                    resource_req={"energy_kj": 36000.0},
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=90,
                    expected_post={},
                ),
                ActionProposal(
                    proposal_id="p-ops-miner1",
                    origin="operations",
                    asset_id="miner-1",
                    action_type="MINE_ORE",
                    resource_req={"energy_kj": 18000.0},
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=80,
                    expected_post={},
                ),
            ]

        res = await c3.execute_cycle(
            "match-swarm-01",
            {"operations": _operations, "logistics": _logistics, "maintenance": _maintenance},
        )
        assert len(res["approved"]) == 2
        assert res["rejected"] == []
        assert env.server_commits == 2  # Zero double commits
        assert ledger.quarantined_assets("match-swarm-01") == []
        assert ledger.unresolved("match-swarm-01") == []

        # 1st receipt ACCEPTED, 2nd receipt UNCERTAIN_TRANSPORT reconciled as RECONCILED_APPLIED
        assert res["receipts"][0]["state"] == AckStatus.ACCEPTED.value
        assert res["receipts"][1]["status"] == AckStatus.UNCERTAIN_TRANSPORT.value
        assert res["receipts"][1]["reconciled"] == [
            (res["approved"][1], AckStatus.RECONCILED_APPLIED.value)
        ]

        # VerifiedArchive recorded BOTH fab-1 and the reconciled miner-1 commit
        assert len(res["archive_entries"]) == 2
        assert c3.archive.count("match-swarm-01") == 2
        archived = c3.archive.top_k("match-swarm-01", k=5)
        archived_assets = {e.extra.get("asset_id"): e for e in archived}
        assert "fab-1" in archived_assets
        assert "miner-1" in archived_assets
        assert archived_assets["miner-1"].extra.get("reconciled") is True
        ledger.close()

    asyncio.run(_run())


def test_sequential_swarm_level1_revision_check_disjoint_commits(tmp_path: Path) -> None:
    """Level 1 (supports_revision=True, supports_idempotency=False): 2nd sequential commit uses updated expected_rev."""

    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "swarm_l1.sqlite"), str(tmp_path / "swarm_l1.jsonl"))
        env = _SwarmMockEnv(initial_energy_kj=100800.0, supports_idempotency=False)
        env.assets["fab-1"] = {"asset_id": "fab-1", "kind": "fab", "availability": "IDLE", "health": 1.0}
        env.assets["miner-1"] = {"asset_id": "miner-1", "kind": "miner", "availability": "IDLE", "health": 1.0}

        orig_commit = env.commit

        async def _level1_commit(cmd: ActionCommand) -> SubmitReceipt:
            if cmd.expected_rev is not None and int(cmd.expected_rev) != env.state_rev:
                return SubmitReceipt(
                    match_id=cmd.match_id,
                    action_id=cmd.action_id,
                    state=AckStatus.REJECTED_STALE.value,
                    reason_code=f"stale:{cmd.expected_rev}!={env.state_rev}",
                    server_revision=env.state_rev,
                    server_world_tick=env.world_tick,
                    ack_ts_ms=env.world_tick * 1000,
                )
            return await orig_commit(cmd)

        env.commit = _level1_commit  # type: ignore[method-assign]

        c3 = create_coordinator(
            mode="swarm-3",
            env=env,
            ledger=ledger,
            max_actions_per_cycle=3,
        )
        assert isinstance(c3, SequentialSwarmCoordinator)

        async def _logistics(ctx: SequentialCycleContext) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-log-l1",
                    origin="logistics",
                    asset_id="power_bus",
                    action_type="ATTEST_ENERGY",
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=10,
                )
            ]

        async def _maintenance(ctx: SequentialCycleContext) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-maint-l1",
                    origin="maintenance",
                    asset_id="power_bus",
                    action_type="ATTEST_HEALTH",
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=10,
                )
            ]

        async def _operations(ctx: SequentialCycleContext) -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-ops-fab1-l1",
                    origin="operations",
                    asset_id="fab-1",
                    action_type="FABRICATE_PART",
                    resource_req={"energy_kj": 36000.0},
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=90,
                    expected_post={},
                ),
                ActionProposal(
                    proposal_id="p-ops-miner1-l1",
                    origin="operations",
                    asset_id="miner-1",
                    action_type="MINE_ORE",
                    resource_req={"energy_kj": 18000.0},
                    expected_rev=ctx.state_rev,
                    expires_at_tick=ctx.world_tick + 2,
                    priority=80,
                    expected_post={},
                ),
            ]

        res = await c3.execute_cycle(
            "match-swarm-01",
            {"operations": _operations, "logistics": _logistics, "maintenance": _maintenance},
        )
        assert len(res["approved"]) == 2
        assert res["rejected"] == []
        assert [r["state"] for r in res["receipts"]] == [
            AckStatus.ACCEPTED.value,
            AckStatus.ACCEPTED.value,
        ]
        assert env.server_commits == 2
        assert ledger.quarantined_assets("match-swarm-01") == []
        assert ledger.unresolved("match-swarm-01") == []
        assert c3.archive.count("match-swarm-01") == 2
        ledger.close()

    asyncio.run(_run())


def test_rhc_milp_policy_s3_and_synthetic_parametric_breakdown() -> None:
    """RHCMILPPolicy solves S3_IND_MAINT & synthetic parametric breakdown via highspy daemon with 5/5 determinism."""
    from swarm_eval.fixtures import create_scenario_world
    from swarm_rocket.fsm_rules import FSMRulesPolicy
    from swarm_rocket.sim_lab import ScenarioCIndustrialOps

    class _SyntheticBreakdownWorld(ScenarioCIndustrialOps):
        def __init__(self, match_id: str, seed: int, capacity_drop_pct: float = 0.50, breakdown_tick: int = 5):
            super().__init__(match_id=match_id, seed=seed)
            self.capacity_drop_pct = float(capacity_drop_pct)
            self.breakdown_tick = int(breakdown_tick)
            self.fault_trigger_tick = self.breakdown_tick
            self.breakdown_applied = False
            self.state["max_ticks"] = 28
            self.state["parts"] = 2
            self.scenario_id = "ScenarioC"

        def step_tick(self) -> None:
            super().step_tick()
            if not self.breakdown_applied and self.clock.world_tick >= self.breakdown_tick:
                self.breakdown_applied = True
                scale = 1.0 - self.capacity_drop_pct
                new_cap = max(8, int(round(self.state["energy_cap"] * scale)))
                self.state["energy_cap"] = new_cap
                self.state["energy"] = min(self.state["energy"], new_cap)
                self.solar_output = max(2, int(round(self.solar_output * scale)))
                self.state["capacity_drop_pct"] = self.capacity_drop_pct

    pol_milp = RHCMILPPolicy()
    pol_v1 = FSMRulesPolicy()

    def _run_world(policy: Any, w: Any, scenario_id: str) -> tuple[bool, int]:
        ad = SwarmAdapter(LocalSimTransport(w), tick_ms=1000, max_obs_age_ms=2000)
        policy.reset({"scenario_id": scenario_id}, seed=w.seed)
        decisions = 0
        while not w.state["done"]:
            obs = ad.observe("coordinator", current_world_ms=w.clock.world_ts_ms)
            prop = policy.act(obs)
            if prop is not None:
                decisions += 1
                cmd, rej = ad.validate(obs, prop, current_world_ms=w.clock.world_ts_ms)
                assert rej is None and cmd is not None
                rec = ad.submit(cmd)
                policy.on_receipt(rec.to_dict())
            w.step_tick()
        return bool(w.state["success"]), decisions

    # 1. S3_IND_MAINT uses ResidentMILPDaemon (highspy) and achieves 100% completion
    before_solves = pol_milp.daemon.solve_count
    s3_wins = 0
    for s in range(32000, 32005):
        ok, dec = _run_world(pol_milp, create_scenario_world("S3_IND_MAINT", f"m-S3-{s}", s), "S3_IND_MAINT")
        assert dec > 0
        s3_wins += int(ok)
    assert s3_wins == 5
    tel_s3 = pol_milp.telemetry_snapshot()
    assert tel_s3["solver_backend"] == "highspy"
    assert tel_s3["decisions"] > 0
    assert pol_milp.daemon.solve_count > before_solves

    # 2. Synthetic parametric capacity breakdown across tune seeds 10500..10505 (no hardcoded holdout seeds)
    synth_cases = [
        (10500, 0.42, 4),
        (10501, 0.50, 5),
        (10502, 0.58, 4),
        (10503, 0.55, 6),
        (10504, 0.48, 7),
        (10505, 0.60, 5),
    ]
    milp_wins = 0
    v1_wins = 0
    for s, drop_pct, bt in synth_cases:
        ok_m, dec_m = _run_world(
            pol_milp,
            _SyntheticBreakdownWorld(f"m-syn-m-{s}", s, capacity_drop_pct=drop_pct, breakdown_tick=bt),
            "ScenarioC",
        )
        ok_v, _ = _run_world(
            pol_v1,
            _SyntheticBreakdownWorld(f"m-syn-v-{s}", s, capacity_drop_pct=drop_pct, breakdown_tick=bt),
            "ScenarioC",
        )
        assert dec_m > 0
        milp_wins += int(ok_m)
        v1_wins += int(ok_v)
    assert milp_wins == len(synth_cases)
    assert milp_wins >= v1_wins

    # 3. 5/5 bit-identical determinism on synthetic parametric breakdown
    w_det = _SyntheticBreakdownWorld("m-det", 10502, capacity_drop_pct=0.58, breakdown_tick=4)
    ad_det = SwarmAdapter(LocalSimTransport(w_det), tick_ms=1000, max_obs_age_ms=2000)
    obs_det = ad_det.observe("coordinator", current_world_ms=w_det.clock.world_ts_ms)
    actions_5x = []
    for _ in range(5):
        p_det = RHCMILPPolicy()
        p_det.reset({"scenario_id": "ScenarioC"}, seed=10502)
        pr = p_det.act(obs_det)
        actions_5x.append(pr.action_type if pr else None)
    assert all(a == actions_5x[0] for a in actions_5x)


def test_rhc_milp_policy_synthetic_breakdown_5x_determinism() -> None:
    """5 consecutive full episodes of RHCMILPPolicy(tick_ms=1000) on S3 and synthetic breakdown are bit-identical."""
    from swarm_eval.fixtures import create_scenario_world
    from swarm_eval.runner import compute_final_milestone

    for seed in (20200, 20201, 32000):
        trajectories = []
        milestones = []
        for _ in range(5):
            pol = RHCMILPPolicy(variant_id="V2_RHC_MILP", tick_ms=1000)
            assert pol.time_limit_ms == pytest.approx(200.0)
            assert pol.horizon_cap == 6
            w = create_scenario_world("S3_IND_MAINT", f"m-{seed}", seed)
            ad = SwarmAdapter(LocalSimTransport(w), tick_ms=1000, max_obs_age_ms=2000)
            pol.reset({"scenario_id": "S3_IND_MAINT"}, seed=seed)
            actions: List[Optional[str]] = []
            while not w.state["done"]:
                obs = ad.observe("coordinator", current_world_ms=w.clock.world_ts_ms)
                prop = pol.act(obs)
                actions.append(prop.action_type if prop is not None else None)
                if prop is not None:
                    assert prop.evidence.get("sol_status") in (None, "OPTIMAL")
                    cmd, rej = ad.validate(obs, prop, current_world_ms=w.clock.world_ts_ms)
                    assert rej is None and cmd is not None
                    rec = ad.submit(cmd)
                    pol.on_receipt(rec.to_dict())
                w.step_tick()
            assert w.state["success"] is True
            m_end = compute_final_milestone("S3_IND_MAINT", w)
            assert m_end == 4
            trajectories.append(tuple(actions))
            milestones.append(m_end)

        assert len(set(trajectories)) == 1
        assert milestones == [4, 4, 4, 4, 4]


def test_rhc_milp_s5_no_limit_cycle_spare_part_reserve_and_eager_fab_repair() -> None:
    """Verify S5 seeds complete 100%, expand_solar keeps >=1 spare part, and FAULTED fab-1 repairs immediately."""
    from swarm_eval.fixtures import create_scenario_world
    from swarm_rocket.sim_lab import ScenarioCIndustrialOps

    # 1. All 6 previously failing S5_HIDDEN_BREAKDOWN seeds complete cleanly
    for seed in (34007, 34009, 34024, 34045, 34046, 34051):
        w = create_scenario_world("S5_HIDDEN_BREAKDOWN", f"m-s5-{seed}", seed)
        ad = SwarmAdapter(LocalSimTransport(w), tick_ms=1000, max_obs_age_ms=2000)
        pol = RHCMILPPolicy(tick_ms=1000)
        pol.reset({"scenario_id": "S5_HIDDEN_BREAKDOWN"}, seed=seed)
        while not w.state["done"] and w.clock.world_tick < 30:
            obs = ad.observe("coordinator", current_world_ms=w.clock.world_ts_ms)
            obs.raw_state.pop("solar_output", None)
            prop = pol.act(obs)
            if prop is not None:
                cmd, rej = ad.validate(obs, prop, current_world_ms=w.clock.world_ts_ms)
                assert rej is None and cmd is not None
                rec = ad.submit(cmd)
                pol.on_receipt(rec.to_dict())
            w.step_tick()
            ad.reconcile(ad.observe("coordinator", current_world_ms=w.clock.world_ts_ms))
        assert w.state["success"] is True, f"S5 seed {seed} failed"
        assert int(w.state["sustained_ticks"]) >= 5

    # 2. expand_solar never drains parts to 0 (keeps >= 1 spare part for repairs)
    w2 = ScenarioCIndustrialOps(match_id="m-sc-spare", seed=42)
    w2.solar_output = 2
    w2.fault_trigger_tick = 2
    w2.state["energy"] = 10
    w2.state["max_ticks"] = 28
    ad2 = SwarmAdapter(LocalSimTransport(w2), tick_ms=1000, max_obs_age_ms=2000)
    pol2 = RHCMILPPolicy(tick_ms=1000)
    pol2.reset({"scenario_id": "ScenarioC"}, seed=42)
    while not w2.state["done"] and w2.clock.world_tick < 30:
        obs2 = ad2.observe("coordinator", current_world_ms=w2.clock.world_ts_ms)
        obs2.raw_state.pop("solar_output", None)
        prop2 = pol2.act(obs2)
        if prop2 is not None:
            if prop2.action_type == "expand_solar":
                assert int(w2.state["parts"]) >= 3
            cmd2, rej2 = ad2.validate(obs2, prop2, current_world_ms=w2.clock.world_ts_ms)
            assert rej2 is None and cmd2 is not None
            rec2 = ad2.submit(cmd2)
            pol2.on_receipt(rec2.to_dict())
        w2.step_tick()
        ad2.reconcile(ad2.observe("coordinator", current_world_ms=w2.clock.world_ts_ms))
    assert w2.state["success"] is True

    # 3. Direct solve_scenario_c immediately repairs FAULTED fab-1 when parts>=1 and energy margin holds
    w3 = ScenarioCIndustrialOps(match_id="m-fab-rep", seed=1)
    w3.solar_output = 1
    w3.fault_trigger_tick = 1
    w3.step_tick()
    assert w3.assets["fab-1"].availability == AssetAvailability.FAULTED.value
    w3.state["energy"] = 4
    w3.state["refined"] = 2
    w3.state["parts"] = 1
    ad3 = SwarmAdapter(LocalSimTransport(w3), tick_ms=1000, max_obs_age_ms=2000)
    obs3 = ad3.observe("coordinator", current_world_ms=w3.clock.world_ts_ms)
    res3 = pol2.daemon.solve_scenario_c(obs3, solar_output_override=1)
    assert res3 is not None
    assert res3[0] == "repair_asset"
    assert res3[1] == "fab-1"

