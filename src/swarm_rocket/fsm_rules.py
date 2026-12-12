"""Deterministic FSM_SmartRules baseline policy (V1_RULES_FSM) and PolicyProtocol."""

from __future__ import annotations

import math
import time
from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable

from .contracts import (
    ActionProposal,
    AssetAvailability,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    normalize_asset_status,
)
from .verify_action import (
    Budget,
    DEFAULT_RECIPES_PATH,
    Goal,
    PlanResult,
    Recipe,
    Snapshot,
    VerificationResult,
    diagnose_infeasibility,
    envelope_to_snapshot,
    load_recipes_yaml,
    step_snapshot,
    verify_action,
)


@runtime_checkable
class PolicyProtocol(Protocol):
    variant_id: str

    def reset(
        self,
        scenario_meta: Dict[str, Any],
        seed: int,
        cache_mode: str = "cold",
    ) -> None: ...

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]: ...

    def on_receipt(self, receipt: Dict[str, Any]) -> None: ...

    def telemetry_snapshot(self) -> Dict[str, Any]: ...


def dispatch_act_batch(
    policy: Any,
    obs: ObservationEnvelope,
    max_actions: Optional[int] = None,
) -> List[ActionProposal]:
    """Dispatch multi-action batch if supported, else fall back to single-action policy.act(obs)."""
    if max_actions is not None and int(max_actions) <= 0:
        return []
    if hasattr(policy, "act_batch") and callable(getattr(policy, "act_batch")):
        raw = list(policy.act_batch(obs, max_actions=max_actions))
    else:
        single = policy.act(obs)
        raw = [single] if single is not None else []

    out: List[ActionProposal] = []
    used_assets: set[str] = set()
    limit = None if max_actions is None else int(max_actions)
    for prop in raw:
        if prop is None:
            continue
        if prop.asset_id in used_assets:
            continue
        used_assets.add(prop.asset_id)
        out.append(prop)
        if limit is not None and len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Internal Single-Step Rule Selection on Canonical Snapshot
# ---------------------------------------------------------------------------
def _effective_horizon_remaining(snap: Snapshot, goal: Goal) -> int:
    deadline = (
        min(snap.horizon_deadline, goal.deadline_tick)
        if goal.deadline_tick > 0
        else snap.horizon_deadline
    )
    return max(0, deadline - snap.tick)


def _select_mission_step(
    snap: Snapshot,
    goal: Goal,
    recipes: Dict[str, Recipe],
    max_stale_ticks: int,
    allow_tentative: bool,
) -> Tuple[Optional[str], VerificationResult]:
    res = dict(snap.resources)
    rsv = dict(snap.reserves)
    assets = dict(snap.assets)
    h_rem = _effective_horizon_remaining(snap, goal)
    target = goal.target_milestone or 6

    if snap.milestone_idx >= target:
        return "NOOP", verify_action(snap, "NOOP", recipes, max_stale_ticks)

    def _try(name: str, allow_tent: bool = False) -> Tuple[bool, VerificationResult]:
        if name not in recipes:
            return False, VerificationResult(False, "IMPOSSIBLE", "UNKNOWN_ACTION", name)
        vr = verify_action(snap, name, recipes, max_stale_ticks=max_stale_ticks)
        if vr.ok or (allow_tent and vr.feasibility_class == "TENTATIVE_UNVERIFIED"):
            return True, vr
        return False, vr

    def _pick(candidates: List[str]) -> Tuple[Optional[str], VerificationResult]:
        first_vr: Optional[VerificationResult] = None
        for act in candidates:
            ok, vr = _try(act, allow_tent=False)
            if first_vr is None:
                first_vr = vr
            if ok:
                return act, vr
        if allow_tentative:
            for act in candidates:
                ok, vr = _try(act, allow_tent=True)
                if ok:
                    return act, vr
        return None, first_vr or VerificationResult(False, "IMPOSSIBLE", "NO_CANDIDATES", "")

    fuel = res.get("fuel", 0)
    energy = res.get("energy", 0)
    res_fuel = rsv.get("fuel", 0)
    res_energy = rsv.get("energy", 0)
    m = snap.milestone_idx

    # Fix B4: While a milestone maneuver is in flight, run beneficial auxiliary actions if needed
    maneuver_in_flight = any(
        j.milestone_to is not None and j.finish_tick > snap.tick for j in snap.queues
    )
    if maneuver_in_flight:
        aux_cands: List[str] = []
        if assets.get("thruster") == "DAMAGED":
            aux_cands.append("REPAIR_THRUSTER")
        if energy < 4 + res_energy:
            aux_cands.append("CHARGE_SOLAR")
        if aux_cands:
            chosen, vr = _pick(aux_cands)
            if chosen is not None:
                return chosen, vr
        return "NOOP", verify_action(snap, "NOOP", recipes, max_stale_ticks)

    if m == 0:
        chosen, vr = _pick(["PRE_LAUNCH_CHECK", "CHARGE_SOLAR"])
        if chosen is not None:
            return chosen, vr
        return None, vr

    if m == 1:
        # Repair damaged thruster before launch
        if assets.get("thruster") == "DAMAGED":
            chosen, vr = _pick(["REPAIR_THRUSTER", "CHARGE_SOLAR"])
            if chosen is not None:
                return chosen, vr
            return None, vr

        veh_ok = assets.get("vehicle") == "ACTIVE" and "GRAVITY_ASSIST_ESCAPE" in recipes
        min_post_launch_fuel = (2 if veh_ok else 4) + 3 + res_fuel
        fast_needed = 7 + 4 + 3 + res_fuel
        eco_needed = 4 + min_post_launch_fuel

        # Avoid fuel trap: synthesize fuel before launching when fuel buffer is insufficient
        if fuel < eco_needed:
            chosen, vr = _pick(["SYNTH_FUEL", "CHARGE_SOLAR"])
            if chosen is not None:
                return chosen, vr
            return None, vr

        # Build extra fuel margin if time & energy allow and fast path isn't yet covered
        if fuel < fast_needed and h_rem >= 7:
            e_after_synth = energy - 2 + snap.solar_gen
            if e_after_synth >= res_energy + (1 if snap.solar_gen >= 1 else 6):
                ok_synth, vr_synth = _try("SYNTH_FUEL", allow_tent=False)
                if ok_synth:
                    return "SYNTH_FUEL", vr_synth

        cands: List[str] = []
        if fuel >= 7 + min_post_launch_fuel and (fuel >= fast_needed or h_rem < 6):
            cands.append("FAST_LAUNCH")
        if fuel >= 4 + min_post_launch_fuel and h_rem >= 5:
            cands.append("ECO_LAUNCH")
        if fuel >= 7 + min_post_launch_fuel:
            cands.append("FAST_LAUNCH")
        cands.extend(["SYNTH_FUEL", "CHARGE_SOLAR"])
        chosen, vr = _pick(cands)
        if chosen is not None:
            return chosen, vr
        return None, vr

    if m == 3:
        cands = []
        if assets.get("thruster") == "ACTIVE" and fuel >= 4 + 3 + res_fuel:
            cands.append("DIRECT_ESCAPE")
        if fuel >= 2 + 3 + res_fuel:
            cands.append("GRAVITY_ASSIST_ESCAPE")
        if assets.get("thruster") == "DAMAGED":
            cands.append("REPAIR_THRUSTER")
        if assets.get("thruster") == "ACTIVE":
            cands.append("DIRECT_ESCAPE")
        cands.append("CHARGE_SOLAR")
        chosen, vr = _pick(cands)
        if chosen is not None:
            return chosen, vr
        return None, vr

    if m == 4:
        chosen, vr = _pick(["SAFE_RETURN_BURN", "CHARGE_SOLAR"])
        if chosen is not None:
            return chosen, vr
        return None, vr

    if m == 5:
        chosen, vr = _pick(["DEPLOY_SEED", "CHARGE_SOLAR"])
        if chosen is not None:
            return chosen, vr
        return None, vr

    return "NOOP", verify_action(snap, "NOOP", recipes, max_stale_ticks)


def _select_industry_step(
    snap: Snapshot,
    goal: Goal,
    recipes: Dict[str, Recipe],
    max_stale_ticks: int,
    allow_tentative: bool,
) -> Tuple[Optional[str], VerificationResult, Dict[str, Any]]:
    res = dict(snap.resources)
    rsv = dict(snap.reserves)
    assets = dict(snap.assets)
    h_rem = _effective_horizon_remaining(snap, goal)
    meta: Dict[str, Any] = {"blocked_tentative": []}

    batches = res.get("batches", 0)
    if goal.target_batches > 0 and batches >= goal.target_batches:
        return "NOOP", verify_action(snap, "NOOP", recipes, max_stale_ticks), meta

    if h_rem <= 0:
        return None, VerificationResult(False, "IMPOSSIBLE", "EXCEEDS_DEADLINE", "No remaining horizon"), meta

    energy = res.get("energy", 0)
    res_e = rsv.get("energy", 0)
    ore = res.get("ore", 0)
    metal = res.get("metal", 0)
    parts = res.get("parts", 0)

    def _check(name: str, allow_tent: bool = False) -> Tuple[bool, VerificationResult]:
        if name not in recipes:
            return False, VerificationResult(False, "IMPOSSIBLE", "UNKNOWN_ACTION", name)
        vr = verify_action(snap, name, recipes, max_stale_ticks=max_stale_ticks)
        if vr.feasibility_class == "TENTATIVE_UNVERIFIED" and name not in meta["blocked_tentative"]:
            meta["blocked_tentative"].append(name)
        if vr.ok or (allow_tent and vr.feasibility_class == "TENTATIVE_UNVERIFIED"):
            return True, vr
        return False, vr

    # 1. Closed-form repair check for damaged high-throughput workshops:
    #    R >= d_rep + 1, energy margin covers repair + production, parts >= 1
    primary_shops = [
        ("REPAIR_MAIN_2", "PRODUCE_MAIN_2", "main_shop_2"),
        ("REPAIR_MAIN", "PRODUCE_MAIN", "main_shop"),
    ]
    repair_needed_parts = False
    for rep_act, prod_act, shop_id in primary_shops:
        if rep_act not in recipes or prod_act not in recipes:
            continue
        if assets.get(shop_id) != "DAMAGED":
            continue
        rep_r = recipes[rep_act]
        prod_r = recipes[prod_act]
        rep_in = dict(rep_r.inputs)
        prod_in = dict(prod_r.inputs)
        d_rep = rep_r.duration
        d_prod = prod_r.duration
        c_rep_e = rep_in.get("energy", 0)
        c_rep_p = rep_in.get("parts", 0)
        c_prod_e = prod_in.get("energy", 0)
        c_prod_m = prod_in.get("metal", 0)

        # Temporal check: R >= d_rep + d_prod (i.e. R >= d_rep + 1)
        if h_rem < d_rep + d_prod:
            continue
        # Energy margin check across repair + production
        e_after_rep = min(snap.battery_cap, energy - c_rep_e + snap.solar_gen * d_rep)
        e_total_ok = (energy - c_rep_e >= res_e) and (e_after_rep - c_prod_e >= res_e)
        # Feedstock reachability check
        feed_ok = (
            (metal - c_prod_m >= rsv.get("metal", 0))
            or (h_rem >= d_rep + d_prod + 1 and ore >= 2)
            or (h_rem >= d_rep + d_prod + 2)
        )
        if parts - c_rep_p >= rsv.get("parts", 0):
            if e_total_ok and feed_ok:
                ok_rep, vr_rep = _check(rep_act, allow_tent=False)
                if ok_rep:
                    return rep_act, vr_rep, meta
        else:
            repair_needed_parts = True

    # 2. Unlock offline assembler before wasting metal on parts (Fixture F3)
    if "BUILD_ASSEMBLER" in recipes and assets.get("assembler") == "OFFLINE":
        b_rec = recipes["BUILD_ASSEMBLER"]
        b_e = dict(b_rec.inputs).get("energy", 0)
        asm_e = dict(recipes["ASSEMBLE_BATCH"].inputs).get("energy", 0) if "ASSEMBLE_BATCH" in recipes else 2
        if (
            h_rem >= b_rec.duration + 1
            and parts >= 1
            and min(snap.battery_cap, energy - b_e + snap.solar_gen * b_rec.duration) - asm_e >= res_e
        ):
            ok_b, vr_b = _check("BUILD_ASSEMBLER", allow_tent=False)
            if ok_b:
                return "BUILD_ASSEMBLER", vr_b, meta

    # 3. High-throughput production (PRODUCE_MAIN_2 > PRODUCE_MAIN > ASSEMBLE_BATCH)
    #    Check tentative only if allow_tentative=True and no FEASIBLE primary/aux reaches goal
    for prod_act in ("PRODUCE_MAIN_2", "PRODUCE_MAIN", "ASSEMBLE_BATCH"):
        if prod_act not in recipes:
            continue
        if prod_act == "ASSEMBLE_BATCH" and repair_needed_parts:
            continue
        ok_p, vr_p = _check(prod_act, allow_tent=False)
        if ok_p:
            return prod_act, vr_p, meta

    # If allow_tentative=True and primary shop was TENTATIVE_UNVERIFIED and needed to meet goal
    if allow_tentative:
        for prod_act in ("PRODUCE_MAIN_2", "PRODUCE_MAIN"):
            if prod_act in recipes:
                ok_t, vr_t = _check(prod_act, allow_tent=True)
                if ok_t:
                    prod_out = dict(recipes[prod_act].outputs).get("batches", 0)
                    aux_out = dict(recipes["PRODUCE_AUX"].outputs).get("batches", 0) if "PRODUCE_AUX" in recipes else 0
                    if batches + prod_out >= goal.target_batches > batches + aux_out:
                        return prod_act, vr_t, meta

    # 4. Determine whether primary/repair chain is still viable inside remaining horizon
    primary_chain_viable = False
    for _, prod_act, shop_id in primary_shops:
        if prod_act not in recipes:
            continue
        shop_st = assets.get(shop_id, "OFFLINE")
        prod_in = dict(recipes[prod_act].inputs)
        need_m = prod_in.get("metal", 0)
        prod_e = prod_in.get("energy", 0)
        if shop_st == "ACTIVE":
            steps_needed = 1 + (0 if metal >= need_m else (1 if ore >= 2 else 2))
            e_needed = prod_e + (0 if metal >= need_m else (2 if ore >= 2 else 4))
            if h_rem >= steps_needed and energy + snap.solar_gen * (steps_needed - 1) - e_needed >= res_e:
                primary_chain_viable = True
                break
        elif shop_st == "DAMAGED" and h_rem >= 3 and (parts >= 1 or (metal >= 2 and h_rem >= 4)):
            primary_chain_viable = True
            break

    # 5. Build solar if we have ample horizon and surplus parts
    if (
        "BUILD_SOLAR" in recipes
        and h_rem >= 4
        and parts >= 2
        and snap.solar_gen < 2
        and not repair_needed_parts
    ):
        ok_s, vr_s = _check("BUILD_SOLAR", allow_tent=False)
        if ok_s:
            return "BUILD_SOLAR", vr_s, meta

    # 6. Dependency chain: FAB_PARTS -> REFINE_METAL -> EXTRACT_ORE
    if repair_needed_parts or (assets.get("assembler") == "ACTIVE" and parts == 0):
        ok_fp, vr_fp = _check("FAB_PARTS", allow_tent=False)
        if ok_fp:
            return "FAB_PARTS", vr_fp, meta

    if primary_chain_viable or repair_needed_parts or assets.get("assembler") == "OFFLINE":
        ok_ref, vr_ref = _check("REFINE_METAL", allow_tent=False)
        if ok_ref:
            return "REFINE_METAL", vr_ref, meta
        ok_ext, vr_ext = _check("EXTRACT_ORE", allow_tent=False)
        if ok_ext:
            return "EXTRACT_ORE", vr_ext, meta

    # 7. Auxiliary production when primary is blocked/damaged/busy/tentative or last tick
    ok_aux, vr_aux = _check("PRODUCE_AUX", allow_tent=False)
    if ok_aux:
        return "PRODUCE_AUX", vr_aux, meta

    # 8. Remaining upstream fallback if aux wasn't feasible
    for act in ("REFINE_METAL", "EXTRACT_ORE", "FAB_PARTS"):
        ok_fb, vr_fb = _check(act, allow_tent=False)
        if ok_fb:
            return act, vr_fb, meta

    # 9. Generic parallel/shipyard industry recipes (e.g. S10 / S11)
    if not any(k in recipes for k in ("PRODUCE_MAIN", "PRODUCE_MAIN_2", "ASSEMBLE_BATCH")) or "bay_1" in assets:
        generic_repairs: List[str] = []
        generic_batch: List[Tuple[float, str]] = []
        generic_parts: List[str] = []
        generic_metal: List[str] = []
        generic_ore: List[str] = []
        generic_other: List[str] = []
        for rname, rec in sorted(recipes.items()):
            if rname == "NOOP":
                continue
            outs = dict(rec.outputs)
            if rec.sets_asset is not None and rec.sets_asset[1] == "ACTIVE":
                if h_rem >= rec.duration + 1:
                    generic_repairs.append(rname)
            elif outs.get("batches", 0) > 0:
                rate = float(outs["batches"]) / max(1, rec.duration)
                generic_batch.append((-rate, rname))
            elif outs.get("parts", 0) > 0:
                generic_parts.append(rname)
            elif outs.get("metal", 0) > 0:
                generic_metal.append(rname)
            elif outs.get("ore", 0) > 0:
                generic_ore.append(rname)
            else:
                generic_other.append(rname)
        generic_batch.sort()
        for rname in generic_repairs + [x[1] for x in generic_batch] + generic_parts + generic_metal + generic_ore + generic_other:
            ok_g, vr_g = _check(rname, allow_tent=False)
            if ok_g:
                return rname, vr_g, meta

    if allow_tentative:
        for act in ("PRODUCE_MAIN_2", "PRODUCE_MAIN", "ASSEMBLE_BATCH", "PRODUCE_AUX", "REFINE_METAL", "EXTRACT_ORE"):
            ok_t, vr_t = _check(act, allow_tent=True)
            if ok_t:
                return act, vr_t, meta

    return None, vr_aux, meta


def fsm_smart_rules(
    snap: Snapshot,
    goal: Goal,
    recipes: Dict[str, Recipe],
    budget: Optional[Budget] = None,
) -> PlanResult:
    """Deterministic <1 ms FSM_SmartRules planner with closed-form repair & reserve guards."""
    b = budget or Budget()
    max_stale = b.max_stale_ticks
    allow_tentative = b.allow_tentative
    h_rem = _effective_horizon_remaining(snap, goal)
    rollout_limit = min(max(1, b.horizon_cap), max(1, h_rem))

    plan: List[str] = []
    cur = snap
    first_vr: Optional[VerificationResult] = None
    first_meta: Dict[str, Any] = {}
    used_tentative = False

    for step_idx in range(rollout_limit):
        if cur.domain == "mission":
            act, vr = _select_mission_step(cur, goal, recipes, max_stale, allow_tentative)
            step_meta: Dict[str, Any] = {}
        else:
            act, vr, step_meta = _select_industry_step(cur, goal, recipes, max_stale, allow_tentative)

        if step_idx == 0:
            first_vr = vr
            first_meta = step_meta

        if act is None:
            break
        if vr.feasibility_class == "TENTATIVE_UNVERIFIED":
            used_tentative = True

        plan.append(act)
        if act == "NOOP":
            cur = step_snapshot(cur, act, recipes, advance_tick=True)
            break
        cur = step_snapshot(cur, act, recipes, advance_tick=True)
        if cur.domain == "mission" and cur.milestone_idx >= (goal.target_milestone or 6):
            break
        if cur.domain == "industry" and goal.target_batches > 0 and dict(cur.resources).get("batches", 0) >= goal.target_batches:
            break

    diag = diagnose_infeasibility(snap, goal, recipes, max_stale_ticks=max_stale)
    if first_meta.get("blocked_tentative"):
        diag["blocked_tentative"] = list(first_meta["blocked_tentative"])

    res_end = dict(cur.resources)
    if snap.domain == "mission":
        target_m = goal.target_milestone or 6
        reached = cur.milestone_idx >= target_m
        progress = cur.milestone_idx
        tie = res_end.get("fuel", 0) + res_end.get("energy", 0)
    else:
        target_b = goal.target_batches
        cur_b = res_end.get("batches", 0)
        reached = target_b <= 0 or cur_b >= target_b
        progress = cur_b
        tie = res_end.get("energy", 0) + res_end.get("parts", 0) + res_end.get("metal", 0)

    estimated_cost = (-progress, cur.tick, -tie)

    if not plan or (len(plan) == 1 and plan[0] == "NOOP" and not reached):
        # Nothing productive could be scheduled
        already_done = (
            (snap.domain == "mission" and snap.milestone_idx >= (goal.target_milestone or 6))
            or (snap.domain == "industry" and goal.target_batches > 0 and dict(snap.resources).get("batches", 0) >= goal.target_batches)
        )
        if already_done:
            return PlanResult(
                status="FEASIBLE_OPTIMAL",
                first_action="NOOP",
                proposed_plan=("NOOP",),
                horizon_used=1,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=estimated_cost,
                abstention_reason=None,
                diagnostics=diag,
            )
        reason = first_vr.code if first_vr is not None else "INFEASIBLE"
        return PlanResult(
            status="INFEASIBLE",
            first_action=None,
            proposed_plan=(),
            horizon_used=0,
            state_rev_used=snap.state_rev,
            model_rev_used=snap.model_rev,
            estimated_cost=estimated_cost,
            abstention_reason=reason,
            diagnostics=diag,
        )

    if used_tentative:
        status = "TENTATIVE_UNVERIFIED"
    elif reached:
        status = "FEASIBLE_OPTIMAL"
    else:
        status = "FEASIBLE_PARTIAL"

    return PlanResult(
        status=status,
        first_action=plan[0],
        proposed_plan=tuple(plan),
        horizon_used=len(plan),
        state_rev_used=snap.state_rev,
        model_rev_used=snap.model_rev,
        estimated_cost=estimated_cost,
        abstention_reason=None if reached or diag.get("feasible", True) else "GOAL_UNREACHABLE_PARTIAL_FALLBACK",
        diagnostics=diag,
    )


# ---------------------------------------------------------------------------
# SimLab Scenario Recipe Builders (for verified Scenario A/B/C execution)
# ---------------------------------------------------------------------------
def _scenario_a_recipes() -> Dict[str, Recipe]:
    return {
        "build_vehicle": Recipe("build_vehicle", "swarm-hq", "ACTIVE", 1, (), ()),
        "launch": Recipe("launch", "swarm-hq", "ACTIVE", 1, (), (), milestone_from=0, milestone_to=1),
        "burn_escape": Recipe("burn_escape", "swarm-hq", "ACTIVE", 1, (), (), milestone_from=1, milestone_to=2),
        "reenter_and_land": Recipe("reenter_and_land", "swarm-hq", "ACTIVE", 1, (), (), milestone_from=2, milestone_to=3),
        "establish_outpost": Recipe("establish_outpost", "swarm-hq", "ACTIVE", 1, (), (), milestone_from=3, milestone_to=4),
        "wait": Recipe("wait", "swarm-hq", "ACTIVE", 1, (), ()),
    }


def _scenario_b_recipes() -> Dict[str, Recipe]:
    return {
        "lock_pad": Recipe("lock_pad", "ground-station-1", "ACTIVE", 1, (), ()),
        "ignite_stage": Recipe("ignite_stage", "rocket-1", "ACTIVE", 1, (("fuel", 40),), ()),
        "burn_escape": Recipe("burn_escape", "rocket-1", "ACTIVE", 1, (("fuel", 30),), ()),
    }


def _scenario_c_recipes() -> Dict[str, Recipe]:
    return {
        "mine_ore": Recipe("mine_ore", "miner-1", "ACTIVE", 1, (("energy", 2),), (("ore", 3),)),
        "refine_ore": Recipe("refine_ore", "refinery-1", "ACTIVE", 1, (("energy", 3), ("ore", 2)), (("refined", 2),)),
        "fabricate_part": Recipe("fabricate_part", "fab-1", "ACTIVE", 1, (("energy", 3), ("refined", 1)), (("parts", 1),)),
        "expand_solar": Recipe("expand_solar", "fab-1", "ACTIVE", 1, (("energy", 4), ("parts", 2)), (("solar_arrays", 1),)),
        "repair_asset": Recipe(
            "repair_asset",
            "fab-1",
            "DAMAGED",
            1,
            (("energy", 2), ("parts", 1)),
            (),
            sets_asset=("fab-1", "ACTIVE"),
            refreshes_asset="fab-1",
        ),
    }


# ---------------------------------------------------------------------------
# FSMRulesPolicy (V1_RULES_FSM implementing PolicyProtocol)
# ---------------------------------------------------------------------------
class FSMRulesPolicy:
    """Deterministic rule-based policy supporting both YAML domains and sim_lab Scenarios A/B/C."""

    variant_id: str = "V1_RULES_FSM"

    def __init__(
        self,
        recipes: Optional[Dict[str, Recipe]] = None,
        domain: Optional[str] = None,
        tick_ms: int = 1000,
        max_stale_ticks: int = 0,
        ttl_ms: int = 2000,
    ) -> None:
        self.recipes = recipes
        self.domain = domain
        self.tick_ms = tick_ms
        self.max_stale_ticks = max_stale_ticks
        self.ttl_ms = ttl_ms
        self._scenario_meta: Dict[str, Any] = {}
        self._seed: int = 0
        self._cache_mode: str = "cold"
        self._decisions: int = 0
        self._accepted: int = 0
        self._rejected: int = 0
        self._verifier_violations: int = 0
        self._last_decision_ms: float = 0.0
        self._last_receipt: Optional[Dict[str, Any]] = None
        self._all_yaml_recipes: Optional[Dict[str, Dict[str, Recipe]]] = None

    def _get_yaml_recipes(self, dom: str) -> Dict[str, Recipe]:
        if self._all_yaml_recipes is None:
            self._all_yaml_recipes = load_recipes_yaml(DEFAULT_RECIPES_PATH)
        return self._all_yaml_recipes[dom]

    def reset(
        self,
        scenario_meta: Optional[Dict[str, Any]] = None,
        seed: int = 0,
        cache_mode: str = "cold",
    ) -> None:
        self._scenario_meta = dict(scenario_meta or {})
        self._seed = int(seed)
        self._cache_mode = str(cache_mode)
        self._decisions = 0
        self._accepted = 0
        self._rejected = 0
        self._verifier_violations = 0
        self._last_decision_ms = 0.0
        self._last_receipt = None

    def _make_proposal(
        self,
        obs: ObservationEnvelope,
        asset_id: str,
        action_type: str,
        resource_req: Optional[Dict[str, float]] = None,
        expected_post: Optional[Dict[str, Any]] = None,
        priority: int = 85,
    ) -> ActionProposal:
        expires = int(obs.world_tick) + max(1, int(math.ceil(self.ttl_ms / max(1, self.tick_ms))))
        return ActionProposal(
            proposal_id=f"prop-{obs.match_id}-r{obs.state_rev}-{action_type}",
            origin=obs.unit_id,
            asset_id=asset_id,
            action_type=action_type,
            params={},
            resource_req=dict(resource_req or {}),
            precondition={"state_rev": obs.state_rev, "phase": obs.phase},
            expected_rev=obs.state_rev,
            expires_at_tick=expires,
            ttl_ms=self.ttl_ms,
            priority=priority,
            expected_post=dict(expected_post or {}),
        )

    def _act_scenario_a(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        if obs.raw_state.get("done", False):
            return None
        phase = obs.phase
        if phase == "PRE_LAUNCH" and not obs.raw_state.get("vehicle_ready", False):
            act = "build_vehicle"
        elif phase == "PRE_LAUNCH":
            act = "launch"
        elif phase == "LEO":
            act = "burn_escape"
        elif phase == "DEEP_SPACE":
            act = "reenter_and_land"
        elif phase == "RETURNED":
            act = "establish_outpost"
        else:
            return None

        rec_map = _scenario_a_recipes()
        max_ticks = int(obs.raw_state.get("max_ticks", 12))
        snap = envelope_to_snapshot(obs, self.tick_ms, "mission", rec_map, max_ticks)
        vr = verify_action(snap, act, rec_map, max_stale_ticks=self.max_stale_ticks)
        if not vr.ok:
            self._verifier_violations += 1
            return None
        return self._make_proposal(obs, "swarm-hq", act, priority=90)

    def _act_scenario_b(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        if obs.raw_state.get("done", False):
            return None
        phase = obs.phase
        pad_locked_by = obs.raw_state.get("pad_locked_by")
        w_open = int(obs.raw_state.get("window_open_tick", 0))
        w_close = int(obs.raw_state.get("window_close_tick", 999))
        rec_map = _scenario_b_recipes()
        max_ticks = int(obs.raw_state.get("max_ticks", 60))
        snap = envelope_to_snapshot(obs, self.tick_ms, "mission", rec_map, max_ticks)

        if phase == "PAD_READY" and pad_locked_by is None:
            vr = verify_action(snap, "lock_pad", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs, "ground-station-1", "lock_pad", expected_post={"pad_locked_by": obs.unit_id}
                )
        elif phase == "PAD_READY" and pad_locked_by is not None and w_open <= obs.world_tick <= w_close:
            vr = verify_action(snap, "ignite_stage", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs, "rocket-1", "ignite_stage", resource_req={"fuel_kg": 40.0}
                )
        elif phase == "LEO":
            vr = verify_action(snap, "burn_escape", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs, "rocket-1", "burn_escape", resource_req={"fuel_kg": 30.0}
                )
        return None

    def _act_scenario_c(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        if obs.raw_state.get("done", False):
            return None
        rec_map = _scenario_c_recipes()
        max_ticks = int(obs.raw_state.get("max_ticks", 25))
        snap = envelope_to_snapshot(obs, self.tick_ms, "industry", rec_map, max_ticks)

        res = dict(snap.resources)
        rsv = dict(snap.reserves)
        e_units = res.get("energy", 0)
        e_res = rsv.get("energy", 0)
        ore = res.get("ore", 0)
        refined = res.get("refined", 0)
        parts = res.get("parts", 0)
        solar_arrays = res.get("solar_arrays", int(obs.raw_state.get("solar_arrays", 1)))
        sustained_ticks = int(obs.raw_state.get("sustained_ticks", 0))
        sustained_target = int(obs.raw_state.get("sustained_target", 5))
        remaining_ticks = max(0, max_ticks - int(obs.world_tick))

        # 1. Repair any damaged/faulted asset first (preserving energy reserve)
        for aid in ("fab-1", "refinery-1", "miner-1", "solar-1"):
            st = obs.assets.get(aid)
            if st is not None and normalize_asset_status(st.availability) == "DAMAGED":
                if parts >= 1 and e_units - 2 >= e_res:
                    return self._make_proposal(
                        obs,
                        aid,
                        "repair_asset",
                        resource_req={"energy_kj": 2.0 * ENERGY_KWH_TO_KJ, "parts": 1.0},
                        expected_post={"availability": AssetAvailability.IDLE.value, "fault_code": None},
                        priority=95,
                    )

        fab_st = obs.assets.get("fab-1")
        fab_active = fab_st is not None and normalize_asset_status(fab_st.availability) == "ACTIVE"

        # 1b. Expand solar capacity when payback justifies it without breaking an active streak
        if (
            fab_active
            and solar_arrays < 2
            and parts >= 2
            and e_units - 4 >= e_res
            and sustained_ticks == 0
            and remaining_ticks >= max(6, sustained_target + 1)
            and (parts >= 3 or refined >= 1 or int(obs.world_tick) >= 7)
        ):
            vr = verify_action(snap, "expand_solar", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs,
                    "fab-1",
                    "expand_solar",
                    resource_req={"energy_kj": 4.0 * ENERGY_KWH_TO_KJ, "parts": 2.0},
                    priority=88,
                )

        # 2. If enough refined is stockpiled to finish the unbroken sustained streak, fabricate_part!
        need_more = max(1, sustained_target - sustained_ticks)
        if fab_active and refined >= need_more and e_units - 3 >= e_res:
            vr = verify_action(snap, "fabricate_part", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs,
                    "fab-1",
                    "fabricate_part",
                    resource_req={"energy_kj": 3.0 * ENERGY_KWH_TO_KJ, "refined": 1.0},
                    priority=85,
                )

        # 3. Otherwise stockpile refined -> ore so the 5-tick streak runs unbroken
        if refined < sustained_target and ore >= 2 and e_units - 3 >= e_res:
            vr = verify_action(snap, "refine_ore", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs,
                    "refinery-1",
                    "refine_ore",
                    resource_req={"energy_kj": 3.0 * ENERGY_KWH_TO_KJ, "ore": 2.0},
                    priority=80,
                )

        if ore < 2 * max(1, sustained_target - refined) and e_units - 2 >= e_res:
            vr = verify_action(snap, "mine_ore", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs,
                    "miner-1",
                    "mine_ore",
                    resource_req={"energy_kj": 2.0 * ENERGY_KWH_TO_KJ},
                    priority=75,
                )

        if fab_active and refined >= 1 and e_units - 3 >= e_res:
            vr = verify_action(snap, "fabricate_part", rec_map, max_stale_ticks=self.max_stale_ticks)
            if vr.ok:
                return self._make_proposal(
                    obs,
                    "fab-1",
                    "fabricate_part",
                    resource_req={"energy_kj": 3.0 * ENERGY_KWH_TO_KJ, "refined": 1.0},
                    priority=70,
                )

        return None

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        t0 = time.perf_counter()
        prop: Optional[ActionProposal] = None

        if self.recipes is not None and self.domain in ("mission", "industry"):
            from .verify_action import plan_result_to_proposal

            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
            snap = envelope_to_snapshot(
                obs,
                tick_ms=self.tick_ms,
                domain=self.domain,  # type: ignore[arg-type]
                recipes=self.recipes,
                horizon_deadline=max_ticks,
            )
            goal = (
                Goal(target_milestone=int(obs.raw_state.get("target_milestone", 6)), deadline_tick=max_ticks)
                if self.domain == "mission"
                else Goal(target_batches=int(obs.raw_state.get("target_batches", 6)), deadline_tick=max_ticks)
            )
            budget = Budget(max_stale_ticks=self.max_stale_ticks, allow_tentative=False)
            plan = fsm_smart_rules(snap, goal, self.recipes, budget=budget)
            default_asset = next(iter(obs.assets.keys()), "swarm-hq")
            prop = plan_result_to_proposal(
                plan,
                obs,
                self.recipes,
                origin=obs.unit_id,
                default_asset_id=default_asset,
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )
        elif obs.scenario_id in ("S10_PARALLEL_PLANT_M6_16", "S11_SHIPYARD_PRIVATE_CHANNELS") or any(
            k.startswith("line_") or k.startswith("bay_") for k in obs.assets
        ):
            from .verify_action import plan_result_to_proposal

            rec_map = self._scenario_meta.get("recipes")
            if rec_map is None:
                from swarm_eval.fixtures import get_scenario_recipes

                rec_map = get_scenario_recipes(obs.scenario_id, obs)
            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 24)))
            snap = envelope_to_snapshot(obs, tick_ms=self.tick_ms, domain="industry", recipes=rec_map, horizon_deadline=max_ticks)
            goal = Goal(target_batches=int(obs.raw_state.get("target_batches", 1000)), deadline_tick=max_ticks)
            plan = fsm_smart_rules(snap, goal, rec_map, budget=Budget(max_stale_ticks=self.max_stale_ticks, allow_tentative=False))
            prop = plan_result_to_proposal(
                plan,
                obs,
                rec_map,
                origin=obs.unit_id,
                default_asset_id=next(iter(obs.assets.keys()), "line_0"),
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )
        elif obs.scenario_id == "ScenarioA" or "swarm-hq" in obs.assets:
            prop = self._act_scenario_a(obs)
        elif obs.scenario_id in ("ScenarioB1", "ScenarioB2") or "rocket-1" in obs.assets:
            prop = self._act_scenario_b(obs)
        elif obs.scenario_id == "ScenarioC" or "fab-1" in obs.assets:
            prop = self._act_scenario_c(obs)
        elif obs.scenario_id == "S9_BRANCH_MISSION" or "vehicle" in obs.assets or "thruster" in obs.assets:
            from .verify_action import plan_result_to_proposal

            rec_map = self._scenario_meta.get("recipes") or self._get_yaml_recipes("mission")
            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
            snap = envelope_to_snapshot(obs, tick_ms=self.tick_ms, domain="mission", recipes=rec_map, horizon_deadline=max_ticks)
            goal = Goal(target_milestone=int(obs.raw_state.get("target_milestone", 6)), deadline_tick=max_ticks)
            plan = fsm_smart_rules(snap, goal, rec_map, budget=Budget(max_stale_ticks=self.max_stale_ticks, allow_tentative=False))
            prop = plan_result_to_proposal(
                plan,
                obs,
                rec_map,
                origin=obs.unit_id,
                default_asset_id=next(iter(obs.assets.keys()), "vehicle"),
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )

        self._decisions += 1
        self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
        return prop

    def act_batch(
        self,
        obs: ObservationEnvelope,
        max_actions: Optional[int] = None,
    ) -> List[ActionProposal]:
        if max_actions is not None and int(max_actions) <= 0:
            return []
        prop = self.act(obs)
        return [prop] if prop is not None else []

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self._last_receipt = dict(receipt)
        st = str(receipt.get("state", ""))
        if st in ("ACCEPTED", "COMMITTED", "RECONCILED_APPLIED"):
            self._accepted += 1
        elif st.startswith("REJECTED") or st.startswith("LOCAL_REJECT") or st in ("EXPIRED", "RECONCILED_NOT_APPLIED"):
            self._rejected += 1

    def telemetry_snapshot(self) -> Dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "seed": self._seed,
            "cache_mode": self._cache_mode,
            "decisions": self._decisions,
            "accepted": self._accepted,
            "rejected": self._rejected,
            "verifier_violations": self._verifier_violations,
            "last_decision_ms": self._last_decision_ms,
            "last_receipt": self._last_receipt,
        }
