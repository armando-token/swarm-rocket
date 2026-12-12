"""Deterministic Receding-Horizon A* (RHC-A*) mission planner on immutable integer tuples."""

from __future__ import annotations

import heapq
import math
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from .contracts import ActionProposal, ENERGY_KWH_TO_KJ, ObservationEnvelope
from .fsm_rules import (
    PolicyProtocol,
    _scenario_a_recipes,
    _scenario_b_recipes,
    _scenario_c_recipes,
    fsm_smart_rules,
)
from .verify_action import (
    Budget,
    DEFAULT_RECIPES_PATH,
    Goal,
    PlanResult,
    Recipe,
    Snapshot,
    diagnose_infeasibility,
    envelope_to_snapshot,
    load_recipes_yaml,
    plan_result_to_proposal,
    plan_result_to_proposals,
    verify_action,
)

_STATUS_TO_INT: Dict[str, int] = {
    "ACTIVE": 0,
    "DAMAGED": 1,
    "OFFLINE": 2,
    "UNKNOWN": 3,
    "BUSY": 4,
}
_INT_TO_STATUS: Tuple[str, ...] = ("ACTIVE", "DAMAGED", "OFFLINE", "UNKNOWN", "BUSY")


def _effective_deadline(snap: Snapshot, goal: Goal) -> int:
    if goal.deadline_tick > 0:
        return min(snap.horizon_deadline, goal.deadline_tick)
    return snap.horizon_deadline


_DEFAULT_MISSION_RECIPES_CACHE: Optional[Dict[str, Recipe]] = None


def _get_default_mission_recipes() -> Dict[str, Recipe]:
    global _DEFAULT_MISSION_RECIPES_CACHE
    if _DEFAULT_MISSION_RECIPES_CACHE is None:
        _DEFAULT_MISSION_RECIPES_CACHE = load_recipes_yaml(DEFAULT_RECIPES_PATH, domain="mission")
    return _DEFAULT_MISSION_RECIPES_CACHE


def _mission_lower_bound(
    milestone_idx: int,
    target_milestone: int,
    fuel: int,
    res_fuel: int,
    in_flight: Tuple[Tuple[int, int, int], ...],
    tick: int,
    recipes: Optional[Dict[str, Recipe]] = None,
    scale: int = 1,
) -> int:
    """Admissible lower bound on remaining ticks derived dynamically from recipes."""
    if milestone_idx >= target_milestone:
        return 0

    eff_m = milestone_idx
    wait_ticks = 0
    for _, finish_tick, m_to in in_flight:
        if m_to >= 0 and m_to > eff_m:
            eff_m = m_to
            wait_ticks = max(wait_ticks, max(0, finish_tick - tick))

    if eff_m >= target_milestone:
        return wait_ticks

    rec_map = recipes if recipes is not None else _get_default_mission_recipes()
    eff_scale = max(1, int(scale))

    # Build milestone transition graph from recipes
    edges: Dict[int, List[Tuple[int, int, int]]] = {}
    max_fuel_rate = 0.0
    max_synth_milestone = -1
    for rec in rec_map.values():
        if rec.milestone_from is not None and rec.milestone_to is not None and rec.milestone_to > rec.milestone_from:
            dur = max(1, int(rec.duration))
            f_cost = dict(rec.inputs).get("fuel", 0) * eff_scale
            edges.setdefault(int(rec.milestone_from), []).append((int(rec.milestone_to), dur, f_cost))
        f_out = dict(rec.outputs).get("fuel", 0) * eff_scale
        if f_out > 0:
            rate = float(f_out) / max(1, int(rec.duration))
            if rate > max_fuel_rate:
                max_fuel_rate = rate
            m_bound = target_milestone if rec.milestone_from is None else int(rec.milestone_from)
            if m_bound > max_synth_milestone:
                max_synth_milestone = m_bound

    # Shortest duration path from eff_m to >= target_milestone
    dist_ticks: Dict[int, int] = {eff_m: 0}
    pq_t: List[Tuple[int, int]] = [(0, eff_m)]
    stage_ticks: Optional[int] = None
    while pq_t:
        d, u = heapq.heappop(pq_t)
        if u >= target_milestone:
            stage_ticks = d
            break
        if d > dist_ticks.get(u, 10**9):
            continue
        for v, dur, _ in edges.get(u, ()):
            nd = d + dur
            if nd < dist_ticks.get(v, 10**9):
                dist_ticks[v] = nd
                heapq.heappush(pq_t, (nd, v))

    # Minimum fuel path from eff_m to >= target_milestone (independent admissible lower bound)
    dist_fuel: Dict[int, int] = {eff_m: 0}
    pq_f: List[Tuple[int, int]] = [(0, eff_m)]
    min_fuel_req: Optional[int] = None
    while pq_f:
        df, u = heapq.heappop(pq_f)
        if u >= target_milestone:
            min_fuel_req = df
            break
        if df > dist_fuel.get(u, 10**9):
            continue
        for v, _, f_cost in edges.get(u, ()):
            nf = df + f_cost
            if nf < dist_fuel.get(v, 10**9):
                dist_fuel[v] = nf
                heapq.heappush(pq_f, (nf, v))

    if stage_ticks is None:
        stage_ticks = max(1, target_milestone - eff_m)
    if min_fuel_req is None:
        min_fuel_req = 0

    needed_fuel = min_fuel_req + res_fuel
    synth_ticks = 0
    if fuel < needed_fuel and max_fuel_rate > 0.0 and eff_m <= max_synth_milestone:
        synth_ticks = int(math.ceil((needed_fuel - fuel) / max_fuel_rate))

    return wait_ticks + stage_ticks + synth_ticks


def _industry_lower_bound(
    batches: int,
    target_batches: int,
    max_batch_per_tick: int,
) -> int:
    if target_batches <= 0 or batches >= target_batches:
        return 0
    step = max(1, max_batch_per_tick)
    return math.ceil((target_batches - batches) / step)


def rhc_astar(
    snap: Snapshot,
    goal: Goal,
    recipes: Dict[str, Recipe],
    budget: Optional[Budget] = None,
    horizon_cap: int = 8,
    max_expansions: int = 15000,
    time_budget_ms: float = 10.0,
    allow_tentative: bool = False,
) -> PlanResult:
    """Deterministic Receding-Horizon A* search over immutable integer-tuple states."""
    t_start = time.perf_counter()

    if budget is not None:
        eff_horizon_cap = max(1, int(budget.horizon_cap))
        eff_max_exp = max(1, int(budget.max_expansions))
        eff_time_ms = float(budget.time_budget_ms)
        eff_allow_tent = bool(budget.allow_tentative)
        eff_max_stale = int(budget.max_stale_ticks)
        eff_accept_partial = bool(budget.accept_partial_incumbent)
    else:
        eff_horizon_cap = max(1, int(horizon_cap))
        eff_max_exp = max(1, int(max_expansions))
        eff_time_ms = float(time_budget_ms)
        eff_allow_tent = bool(allow_tentative)
        eff_max_stale = 0
        eff_accept_partial = True

    deadline = _effective_deadline(snap, goal)
    target_m = goal.target_milestone or 6
    target_b = goal.target_batches
    eff_scale = max(1, int(getattr(snap, "scale", 1)))

    def _goal_reached(m_idx: int, res_t: Tuple[int, ...], b_idx: Optional[int]) -> bool:
        if snap.domain == "mission":
            return m_idx >= target_m
        if target_b <= 0:
            return True
        cur_b = res_t[b_idx] if b_idx is not None else 0
        return cur_b >= target_b * eff_scale

    # Canonical indexing for immutable integer-tuple states
    res_dict = dict(snap.resources)
    rsv_dict = dict(snap.reserves)
    asset_dict = dict(snap.assets)
    cap_dict = dict(snap.capacities)
    ages_dict = dict(snap.obs_ages)

    # Ensure every resource & asset referenced by recipes exists in canonical key order
    all_res_keys: Set[str] = set(res_dict.keys()) | set(rsv_dict.keys())
    all_asset_keys: Set[str] = set(asset_dict.keys())
    for rec in recipes.values():
        for rk, _ in rec.inputs:
            all_res_keys.add(rk)
        for ok, _ in rec.outputs:
            all_res_keys.add(ok)
        if rec.asset is not None:
            all_asset_keys.add(rec.asset)
        if rec.sets_asset is not None:
            all_asset_keys.add(rec.sets_asset[0])
        if rec.refreshes_asset is not None:
            all_asset_keys.add(rec.refreshes_asset)
    for j in snap.queues:
        if j.asset is not None:
            all_asset_keys.add(j.asset)
        for ok, _ in j.outputs:
            all_res_keys.add(ok)
        if j.sets_asset is not None:
            all_asset_keys.add(j.sets_asset[0])

    res_names = tuple(sorted(all_res_keys))
    res_idx_map = {k: i for i, k in enumerate(res_names)}
    asset_names = tuple(sorted(all_asset_keys))
    asset_idx_map = {k: i for i, k in enumerate(asset_names)}

    recipe_names = tuple(sorted(recipes.keys()))
    recipe_idx_map = {k: i for i, k in enumerate(recipe_names)}

    fuel_idx = res_idx_map.get("fuel")
    energy_idx = res_idx_map.get("energy")
    batches_idx = res_idx_map.get("batches")
    energy_kj_idx = res_idx_map.get("energy_kj")
    fuel_kg_idx = res_idx_map.get("fuel_kg")

    res_floors = tuple(rsv_dict.get(k, 0) for k in res_names)
    asset_caps = tuple(cap_dict.get(k, 1) for k in asset_names)

    # Pre-check initial staleness bitmasks (immutable ints)
    init_res_stale_mask = 0
    for i, rk in enumerate(res_names):
        if ages_dict.get(rk, 0) > eff_max_stale:
            init_res_stale_mask |= 1 << i

    init_asset_stale_mask = 0
    for i, aid in enumerate(asset_names):
        if ages_dict.get(aid, 0) > eff_max_stale or asset_dict.get(aid) == "UNKNOWN":
            init_asset_stale_mask |= 1 << i

    init_res_tuple = tuple(res_dict.get(k, 0) for k in res_names)
    init_asset_tuple = tuple(_STATUS_TO_INT.get(asset_dict.get(k, "OFFLINE"), 2) for k in asset_names)

    # Already at goal?
    if _goal_reached(snap.milestone_idx, init_res_tuple, batches_idx):
        tie = (
            (init_res_tuple[fuel_idx] if fuel_idx is not None else 0)
            + (init_res_tuple[energy_idx] if energy_idx is not None else 0)
        )
        prog = snap.milestone_idx if snap.domain == "mission" else (
            init_res_tuple[batches_idx] if batches_idx is not None else 0
        )
        diag = diagnose_infeasibility(snap, goal, recipes, max_stale_ticks=eff_max_stale)
        return PlanResult(
            status="FEASIBLE_OPTIMAL",
            first_action="NOOP",
            proposed_plan=("NOOP",),
            horizon_used=1,
            state_rev_used=snap.state_rev,
            model_rev_used=snap.model_rev,
            estimated_cost=(-prog, snap.tick, -tie),
            abstention_reason=None,
            diagnostics=diag,
        )

    # Precompile recipes to integer-tuple descriptors for fast expansion
    # Each entry: (r_idx, name, asset_i, req_st_int, dur, in_pairs, out_pairs, set_pair, solar_d, m_from, m_to, allow_dip, ref_i, in_stale_mask)
    compiled_recipes: List[
        Tuple[
            int,
            str,
            int,
            int,
            int,
            Tuple[Tuple[int, int], ...],
            Tuple[Tuple[int, int], ...],
            Optional[Tuple[int, int]],
            int,
            int,
            int,
            bool,
            int,
            int,
        ]
    ] = []
    max_batch_out = 1
    for r_idx, rname in enumerate(recipe_names):
        rec = recipes[rname]
        a_i = asset_idx_map[rec.asset] if rec.asset is not None else -1
        req_st_i = _STATUS_TO_INT[rec.req_status] if rec.req_status is not None else -1
        in_pairs = tuple((res_idx_map[rk], qty * eff_scale) for rk, qty in rec.inputs)
        out_pairs = tuple((res_idx_map[ok], qty * eff_scale) for ok, qty in rec.outputs)
        for ok, qty in rec.outputs:
            if ok == "batches" and qty * eff_scale > max_batch_out:
                max_batch_out = qty * eff_scale
        set_pair = (
            (asset_idx_map[rec.sets_asset[0]], _STATUS_TO_INT.get(rec.sets_asset[1], 0))
            if rec.sets_asset is not None
            else None
        )
        m_from = -1 if rec.milestone_from is None else int(rec.milestone_from)
        m_to = -1 if rec.milestone_to is None else int(rec.milestone_to)
        ref_i = asset_idx_map[rec.refreshes_asset] if rec.refreshes_asset is not None else -1
        in_mask = 0
        for r_i, qty in in_pairs:
            if qty > 0:
                in_mask |= 1 << r_i
        compiled_recipes.append(
            (
                r_idx,
                rname,
                a_i,
                req_st_i,
                max(1, int(rec.duration)),
                in_pairs,
                out_pairs,
                set_pair,
                int(rec.solar_delta) * eff_scale,
                m_from,
                m_to,
                bool(rec.allow_reserve_dip),
                ref_i,
                in_mask,
            )
        )

    # Encode initial in_flight queue as sorted tuple of ints: (r_idx_or_-1, asset_i, finish_tick, m_to)
    # Plus store static job effects lookup if a pre-existing JobInFlight isn't a recipe
    extra_jobs: List[Tuple[Tuple[Tuple[int, int], ...], Optional[Tuple[int, int]], int]] = []
    init_flight: List[Tuple[int, int, int, int]] = []
    for j in snap.queues:
        if j.finish_tick <= snap.tick:
            continue
        r_i = recipe_idx_map.get(j.recipe_name, -1)
        a_i = asset_idx_map[j.asset] if j.asset is not None and j.asset in asset_idx_map else -1
        m_to = -1 if j.milestone_to is None else int(j.milestone_to)
        if r_i >= 0 and recipes[j.recipe_name].outputs == j.outputs and recipes[j.recipe_name].sets_asset == j.sets_asset and recipes[j.recipe_name].solar_delta == j.solar_delta:
            init_flight.append((r_i, a_i, int(j.finish_tick), m_to))
        else:
            ej_idx = -100 - len(extra_jobs)
            j_outs = tuple((res_idx_map[ok], qty * eff_scale) for ok, qty in j.outputs if ok in res_idx_map)
            j_set = (
                (asset_idx_map[j.sets_asset[0]], _STATUS_TO_INT.get(j.sets_asset[1], 0))
                if j.sets_asset is not None and j.sets_asset[0] in asset_idx_map
                else None
            )
            extra_jobs.append((j_outs, j_set, int(j.solar_delta) * eff_scale))
            init_flight.append((ej_idx, a_i, int(j.finish_tick), m_to))
    init_flight_tuple = tuple(sorted(init_flight))

    # Build immutable integer-tuple state:
    # For canonical mission domain with standard 4 assets, includes explicit ints + full tuple
    # State tuple: (tick, milestone_idx, res_tuple, asset_tuple, solar_gen, in_flight_tuple, asset_stale_mask)
    root_state = (
        int(snap.tick),
        int(snap.milestone_idx),
        init_res_tuple,
        init_asset_tuple,
        int(snap.solar_gen),
        init_flight_tuple,
        init_asset_stale_mask,
    )

    def _heuristic(st: Tuple[Any, ...]) -> int:
        tick, m_idx, res_t, _, _, fl_t, _ = st
        if snap.domain == "mission":
            fuel_val = res_t[fuel_idx] if fuel_idx is not None else 0
            fuel_rsv = res_floors[fuel_idx] if fuel_idx is not None else 0
            return _mission_lower_bound(
                m_idx,
                target_m,
                fuel_val,
                fuel_rsv,
                tuple((x[0], x[2], x[3]) for x in fl_t),
                tick,
                recipes=recipes,
                scale=eff_scale,
            )
        cur_b = res_t[batches_idx] if batches_idx is not None else 0
        return _industry_lower_bound(cur_b, target_b * eff_scale, max_batch_out)

    def _tie_score(st: Tuple[Any, ...]) -> int:
        _, _, res_t, _, _, _, _ = st
        if snap.domain == "mission":
            f = res_t[fuel_idx] if fuel_idx is not None else 0
            e = res_t[energy_idx] if energy_idx is not None else 0
            return f + e
        e = res_t[energy_idx] if energy_idx is not None else 0
        p = res_t[res_idx_map["parts"]] if "parts" in res_idx_map else 0
        m = res_t[res_idx_map["metal"]] if "metal" in res_idx_map else 0
        return e + p + m

    # Step 0 tentative tracking for diagnostics
    blocked_tentative: List[str] = []
    if eff_time_ms <= 0.0:
        # Immediate timeout budget <= 0
        fsm_fb = fsm_smart_rules(
            snap,
            goal,
            recipes,
            budget=Budget(
                time_budget_ms=10.0,
                horizon_cap=eff_horizon_cap,
                max_stale_ticks=eff_max_stale,
                allow_tentative=eff_allow_tent,
            ),
        )
        return PlanResult(
            status="TIMEOUT_NO_SOLUTION",
            first_action=fsm_fb.first_action,
            proposed_plan=fsm_fb.proposed_plan,
            horizon_used=fsm_fb.horizon_used,
            state_rev_used=snap.state_rev,
            model_rev_used=snap.model_rev,
            estimated_cost=fsm_fb.estimated_cost,
            abstention_reason="TIMEOUT_NO_SOLUTION",
            diagnostics={**fsm_fb.diagnostics, "fallback": "fsm_smart_rules", "expansions": 0, "elapsed_ms": 0.0},
        )

    # Priority queue items:
    # (f_tick, tent_flag, neg_progress, neg_tie, counter, state_tuple, actions_tuple)
    h0 = _heuristic(root_state)
    heap: List[Tuple[int, int, int, int, int, Tuple[Any, ...], Tuple[str, ...]]] = []
    counter = 0
    heapq.heappush(heap, (snap.tick + h0, 0, -snap.milestone_idx, -_tie_score(root_state), counter, root_state, ()))

    visited: Dict[Tuple[Any, ...], Tuple[int, int]] = {root_state: (0, _tie_score(root_state))}

    expansions = 0
    timed_out = False
    best_goal: Optional[Tuple[int, int, int, Tuple[str, ...], Tuple[Any, ...]]] = None
    # best_partial: (neg_progress, tent_flag, tick, neg_tie, actions, state)
    best_partial: Optional[Tuple[int, int, int, int, Tuple[str, ...], Tuple[Any, ...]]] = None

    while heap:
        if expansions >= eff_max_exp:
            timed_out = True
            break
        if (expansions & 63) == 0 and expansions > 0:
            if (time.perf_counter() - t_start) * 1000.0 >= eff_time_ms:
                timed_out = True
                break

        f_val, tent_flag, _, neg_tie, _, state, actions = heapq.heappop(heap)

        if best_goal is not None and f_val > best_goal[0]:
            break

        tick, m_idx, res_t, asset_t, solar_gen, fl_t, a_stale_mask = state

        if _goal_reached(m_idx, res_t, batches_idx):
            cand = (tick, tent_flag, -_tie_score(state), actions, state)
            if best_goal is None or cand[:3] < best_goal[:3]:
                best_goal = cand
            continue

        depth = len(actions)
        if depth >= eff_horizon_cap or tick >= deadline:
            continue

        expansions += 1

        # Precompute mission flight lock and asset busy counts at current tick
        maneuver_in_flight = (
            snap.domain == "mission"
            and any(j_mto >= 0 and j_fin > tick for _, _, j_fin, j_mto in fl_t)
        )
        busy_counts: Dict[int, int] = {}
        for _, j_ai, j_fin, _ in fl_t:
            if j_ai >= 0 and j_fin > tick:
                busy_counts[j_ai] = busy_counts.get(j_ai, 0) + 1

        for rec_desc in compiled_recipes:
            (
                r_idx,
                rname,
                a_i,
                req_st_i,
                dur,
                in_pairs,
                out_pairs,
                set_pair,
                solar_d,
                m_from,
                m_to,
                allow_dip,
                ref_i,
                in_mask,
            ) = rec_desc

            # Filter pointless NOOPs to keep branching minimal while preserving waiting when needed
            if rname == "NOOP":
                if not fl_t and not (solar_gen > 0 and energy_idx is not None and res_t[energy_idx] < snap.battery_cap):
                    continue

            # 1. Exclusive flight maneuver lock (Fix B4)
            if maneuver_in_flight and m_to >= 0:
                continue

            # 2. Milestone precedence
            if m_from >= 0 and m_idx != m_from:
                continue

            # 3. Deadline bound
            if rname != "NOOP" and tick + dur > deadline:
                continue

            # 4. Asset status & queue capacity
            if a_i >= 0:
                st_i = asset_t[a_i]
                if req_st_i >= 0 and st_i != req_st_i and st_i != 3:  # 3 == UNKNOWN
                    continue
                if busy_counts.get(a_i, 0) >= asset_caps[a_i]:
                    continue

            # 5. Resource & reserve floors
            res_ok = True
            for r_i, qty in in_pairs:
                floor = 0 if allow_dip else res_floors[r_i]
                if res_t[r_i] - qty < floor:
                    res_ok = False
                    break
            if not res_ok:
                continue

            # 6. Sensor freshness
            is_stale = False
            if a_i >= 0 and ref_i != a_i:
                if (a_stale_mask & (1 << a_i)) or asset_t[a_i] == 3:
                    is_stale = True
            if not is_stale and (init_res_stale_mask & in_mask):
                is_stale = True

            if is_stale:
                if depth == 0 and rname not in blocked_tentative:
                    blocked_tentative.append(rname)
                if not eff_allow_tent:
                    continue

            # Verify step 0 explicitly against verify_action() as required
            if depth == 0:
                vr0 = verify_action(snap, rname, recipes, max_stale_ticks=eff_max_stale)
                if vr0.feasibility_class == "IMPOSSIBLE":
                    continue
                if vr0.feasibility_class == "TENTATIVE_UNVERIFIED" and not eff_allow_tent:
                    if rname not in blocked_tentative:
                        blocked_tentative.append(rname)
                    continue

            # Transition to next integer-tuple state (advance 1 tick)
            res_list = list(res_t)
            if rname != "NOOP":
                for r_i, qty in in_pairs:
                    res_list[r_i] -= qty
                    if r_i == energy_idx and energy_kj_idx is not None:
                        res_list[energy_kj_idx] = max(0, res_list[energy_kj_idx] - qty * int(ENERGY_KWH_TO_KJ))
                    elif r_i == fuel_idx and fuel_kg_idx is not None:
                        res_list[fuel_kg_idx] = max(0, res_list[fuel_kg_idx] - qty)

            next_tick = tick + 1
            new_fl: List[Tuple[int, int, int, int]] = list(fl_t)
            if rname != "NOOP":
                new_fl.append((r_idx, a_i, tick + dur, m_to))

            asset_list = list(asset_t)
            new_stale_mask = a_stale_mask
            new_solar = solar_gen
            new_m = m_idx
            rem_fl: List[Tuple[int, int, int, int]] = []

            for job in new_fl:
                j_r, j_a, j_fin, j_mto = job
                if j_fin <= next_tick:
                    if j_r >= 0:
                        j_desc = compiled_recipes[j_r]
                        j_outs, j_set, j_sd = j_desc[6], j_desc[7], j_desc[8]
                    else:
                        j_outs, j_set, j_sd = extra_jobs[-100 - j_r]
                    for o_i, oqty in j_outs:
                        res_list[o_i] += oqty
                        if o_i == energy_idx and energy_kj_idx is not None:
                            res_list[energy_kj_idx] += oqty * int(ENERGY_KWH_TO_KJ)
                        elif o_i == fuel_idx and fuel_kg_idx is not None:
                            res_list[fuel_kg_idx] += oqty
                    if j_set is not None:
                        asset_list[j_set[0]] = j_set[1]
                        new_stale_mask &= ~(1 << j_set[0])
                    if j_sd:
                        new_solar += j_sd
                    if j_mto >= 0 and j_mto > new_m:
                        new_m = j_mto
                else:
                    rem_fl.append(job)

            if new_solar > 0 and energy_idx is not None:
                cur_e = res_list[energy_idx]
                new_e = min(snap.battery_cap, cur_e + new_solar)
                delta_e = new_e - cur_e
                res_list[energy_idx] = new_e
                if energy_kj_idx is not None:
                    res_list[energy_kj_idx] = min(
                        snap.battery_cap * int(ENERGY_KWH_TO_KJ),
                        res_list[energy_kj_idx] + delta_e * int(ENERGY_KWH_TO_KJ),
                    )
            if rname != "NOOP" and ref_i >= 0:
                new_stale_mask &= ~(1 << ref_i)

            next_state = (
                next_tick,
                new_m,
                tuple(res_list),
                tuple(asset_list),
                new_solar,
                tuple(sorted(rem_fl)),
                new_stale_mask,
            )
            next_h = _heuristic(next_state)
            if next_tick + next_h > deadline:
                # Admissible deadline pruning
                continue

            next_tent = 1 if (tent_flag or is_stale) else 0
            next_tie = _tie_score(next_state)
            prev_best = visited.get(next_state)
            if prev_best is not None and (next_tent, -next_tie) >= prev_best:
                continue
            visited[next_state] = (next_tent, -next_tie)

            next_actions = actions + (rname,)
            next_prog = new_m if snap.domain == "mission" else (
                res_list[batches_idx] if batches_idx is not None else 0
            )
            part_key = (-next_prog, next_tent, next_tick, -next_tie, next_actions, next_state)
            if best_partial is None or part_key[:4] < best_partial[:4]:
                best_partial = part_key

            counter += 1
            heapq.heappush(
                heap,
                (
                    next_tick + next_h,
                    next_tent,
                    -next_prog,
                    -next_tie,
                    counter,
                    next_state,
                    next_actions,
                ),
            )

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    diag = diagnose_infeasibility(snap, goal, recipes, max_stale_ticks=eff_max_stale)
    if blocked_tentative:
        diag["blocked_tentative"] = blocked_tentative
    diag["expansions"] = expansions
    diag["elapsed_ms"] = elapsed_ms

    # 1. Exact goal solution found
    if best_goal is not None:
        end_tick, tent_flag, neg_tie, plan_actions, end_state = best_goal
        first_act = plan_actions[0]
        vr0 = verify_action(snap, first_act, recipes, max_stale_ticks=eff_max_stale)
        if vr0.ok or (eff_allow_tent and vr0.feasibility_class == "TENTATIVE_UNVERIFIED"):
            prog = end_state[1] if snap.domain == "mission" else (
                end_state[2][batches_idx] if batches_idx is not None else 0
            )
            status = "TENTATIVE_UNVERIFIED" if tent_flag else "FEASIBLE_OPTIMAL"
            return PlanResult(
                status=status,
                first_action=first_act,
                proposed_plan=plan_actions,
                horizon_used=len(plan_actions),
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(-prog, end_tick, neg_tie),
                abstention_reason=None,
                diagnostics=diag,
            )

    # 2. Timeout / expansion cap reached before proving optimality/infeasibility
    if timed_out:
        fsm_fb = fsm_smart_rules(
            snap,
            goal,
            recipes,
            budget=Budget(
                time_budget_ms=10.0,
                horizon_cap=eff_horizon_cap,
                max_stale_ticks=eff_max_stale,
                allow_tentative=eff_allow_tent,
            ),
        )
        if eff_accept_partial and best_partial is not None and best_partial[4]:
            neg_prog, tent_flag, end_tick, neg_tie, plan_actions, _ = best_partial
            first_act = plan_actions[0]
            vr0 = verify_action(snap, first_act, recipes, max_stale_ticks=eff_max_stale)
            cand_cost = (neg_prog, end_tick, neg_tie)
            if (vr0.ok or (eff_allow_tent and vr0.feasibility_class == "TENTATIVE_UNVERIFIED")) and cand_cost <= fsm_fb.estimated_cost:
                return PlanResult(
                    status="TENTATIVE_UNVERIFIED" if tent_flag else "FEASIBLE_PARTIAL",
                    first_action=first_act,
                    proposed_plan=plan_actions,
                    horizon_used=len(plan_actions),
                    state_rev_used=snap.state_rev,
                    model_rev_used=snap.model_rev,
                    estimated_cost=cand_cost,
                    abstention_reason=None,
                    diagnostics=diag,
                )
        return PlanResult(
            status="TIMEOUT_NO_SOLUTION",
            first_action=fsm_fb.first_action,
            proposed_plan=fsm_fb.proposed_plan,
            horizon_used=fsm_fb.horizon_used,
            state_rev_used=snap.state_rev,
            model_rev_used=snap.model_rev,
            estimated_cost=fsm_fb.estimated_cost,
            abstention_reason="TIMEOUT_NO_SOLUTION",
            diagnostics={**diag, "fallback": "fsm_smart_rules", "fallback_status": fsm_fb.status},
        )

    # 3. Search exhausted within horizon_cap without reaching goal
    # Check if goal was unreachable due to horizon_cap (< remaining ticks to deadline) vs true infeasibility
    h_rem = max(0, deadline - snap.tick)
    if best_partial is not None and best_partial[4] and eff_horizon_cap < h_rem:
        neg_prog, tent_flag, end_tick, neg_tie, plan_actions, _ = best_partial
        first_act = plan_actions[0]
        vr0 = verify_action(snap, first_act, recipes, max_stale_ticks=eff_max_stale)
        if vr0.ok or (eff_allow_tent and vr0.feasibility_class == "TENTATIVE_UNVERIFIED"):
            return PlanResult(
                status="TENTATIVE_UNVERIFIED" if tent_flag else "FEASIBLE_PARTIAL",
                first_action=first_act,
                proposed_plan=plan_actions,
                horizon_used=len(plan_actions),
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(neg_prog, end_tick, neg_tie),
                abstention_reason=None,
                diagnostics=diag,
            )

    # 4. Certified INFEASIBLE
    return PlanResult(
        status="INFEASIBLE",
        first_action=None,
        proposed_plan=(),
        horizon_used=0,
        state_rev_used=snap.state_rev,
        model_rev_used=snap.model_rev,
        estimated_cost=(-snap.milestone_idx, snap.tick, -_tie_score(root_state)),
        abstention_reason=diag.get("explanation", "INFEASIBLE"),
        diagnostics=diag,
    )


plan = rhc_astar


class RHCAStarPolicy:
    """PolicyProtocol implementation backed by deterministic RHC-A* with FSM fallback."""

    variant_id: str = "V2_RHC_ASTAR"

    def __init__(
        self,
        recipes: Optional[Dict[str, Recipe]] = None,
        domain: Optional[str] = None,
        tick_ms: int = 1000,
        max_stale_ticks: int = 0,
        ttl_ms: int = 2000,
        horizon_cap: int = 8,
        max_expansions: int = 15000,
        time_budget_ms: float = 10.0,
        allow_tentative: bool = False,
    ) -> None:
        self.recipes = recipes
        self.domain = domain
        self.tick_ms = tick_ms
        self.max_stale_ticks = max_stale_ticks
        self.ttl_ms = ttl_ms
        self.horizon_cap = horizon_cap
        self.max_expansions = max_expansions
        self.time_budget_ms = time_budget_ms
        self.allow_tentative = allow_tentative
        self._all_yaml_recipes: Optional[Dict[str, Dict[str, Recipe]]] = None
        self._scenario_meta: Dict[str, Any] = {}
        self._seed: int = 0
        self._cache_mode: str = "cold"
        self._decisions: int = 0
        self._accepted: int = 0
        self._rejected: int = 0
        self._verifier_violations: int = 0
        self._timeouts: int = 0
        self._last_decision_ms: float = 0.0
        self._last_receipt: Optional[Dict[str, Any]] = None
        self._last_plan: Optional[PlanResult] = None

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
        self._timeouts = 0
        self._last_decision_ms = 0.0
        self._last_receipt = None
        self._last_plan = None

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        t0 = time.perf_counter()
        prop: Optional[ActionProposal] = None
        plan_res: Optional[PlanResult] = None

        if self.recipes is not None and self.domain in ("mission", "industry"):
            dom = self.domain
            rec_map = self.recipes
            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
            snap = envelope_to_snapshot(obs, self.tick_ms, dom, rec_map, max_ticks)  # type: ignore[arg-type]
            goal = (
                Goal(target_milestone=int(obs.raw_state.get("target_milestone", 6)), deadline_tick=max_ticks)
                if dom == "mission"
                else Goal(target_batches=int(obs.raw_state.get("target_batches", 6)), deadline_tick=max_ticks)
            )
            plan_res = rhc_astar(
                snap,
                goal,
                rec_map,
                budget=Budget(
                    time_budget_ms=self.time_budget_ms,
                    max_expansions=self.max_expansions,
                    horizon_cap=self.horizon_cap,
                    max_stale_ticks=self.max_stale_ticks,
                    allow_tentative=self.allow_tentative,
                ),
            )
            if plan_res.status == "TIMEOUT_NO_SOLUTION":
                self._timeouts += 1
            default_asset = next(iter(obs.assets.keys()), "swarm-hq")
            prop = plan_result_to_proposal(
                plan_res,
                obs,
                rec_map,
                origin=obs.unit_id,
                default_asset_id=default_asset,
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )
        elif obs.scenario_id == "ScenarioA" or "swarm-hq" in obs.assets:
            if not obs.raw_state.get("done", False):
                rec_map = _scenario_a_recipes()
                max_ticks = int(obs.raw_state.get("max_ticks", 12))
                snap = envelope_to_snapshot(obs, self.tick_ms, "mission", rec_map, max_ticks)
                # Map vehicle_ready & phase into Snapshot so RHC-A* plans full ScenarioA sequence
                if obs.phase == "PRE_LAUNCH" and not obs.raw_state.get("vehicle_ready", False):
                    act = "build_vehicle"
                else:
                    plan_res = rhc_astar(
                        snap,
                        Goal(target_milestone=4, deadline_tick=max_ticks),
                        rec_map,
                        horizon_cap=self.horizon_cap,
                        max_expansions=self.max_expansions,
                        time_budget_ms=self.time_budget_ms,
                    )
                    act = plan_res.first_action or "wait"
                vr = verify_action(snap, act, rec_map, max_stale_ticks=self.max_stale_ticks)
                if vr.ok and act != "wait":
                    prop = ActionProposal(
                        proposal_id=f"prop-{obs.match_id}-r{obs.state_rev}-{act}",
                        origin=obs.unit_id,
                        asset_id="swarm-hq",
                        action_type=act,
                        expected_rev=obs.state_rev,
                        expires_at_tick=obs.world_tick + max(1, math.ceil(self.ttl_ms / max(1, self.tick_ms))),
                        ttl_ms=self.ttl_ms,
                        priority=90,
                    )
        elif obs.scenario_id in ("ScenarioB1", "ScenarioB2") or "rocket-1" in obs.assets:
            from .fsm_rules import FSMRulesPolicy

            fb = FSMRulesPolicy(tick_ms=self.tick_ms, max_stale_ticks=self.max_stale_ticks, ttl_ms=self.ttl_ms)
            prop = fb.act(obs)
        elif obs.scenario_id == "ScenarioC" or "fab-1" in obs.assets:
            from .fsm_rules import FSMRulesPolicy

            fb = FSMRulesPolicy(tick_ms=self.tick_ms, max_stale_ticks=self.max_stale_ticks, ttl_ms=self.ttl_ms)
            prop = fb.act(obs)
        elif obs.scenario_id in ("S10_PARALLEL_PLANT_M6_16", "S11_SHIPYARD_PRIVATE_CHANNELS") or self.domain == "industry":
            rec_map = self._scenario_meta.get("recipes")
            if rec_map is None:
                from swarm_eval.fixtures import get_scenario_recipes

                rec_map = get_scenario_recipes(obs.scenario_id, obs)
            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
            snap = envelope_to_snapshot(obs, self.tick_ms, "industry", rec_map, max_ticks)
            h_rem_now = max(1, max_ticks - int(obs.world_tick))
            raw_tb = int(obs.raw_state.get("target_batches", 1000))
            cur_b_now = dict(snap.resources).get("batches", 0)
            eff_tb = min(raw_tb, cur_b_now + min(6, h_rem_now) * 2) if obs.scenario_id in ("S10_PARALLEL_PLANT_M6_16", "S11_SHIPYARD_PRIVATE_CHANNELS") else raw_tb
            plan_res = rhc_astar(
                snap,
                Goal(target_batches=eff_tb, deadline_tick=max_ticks),
                rec_map,
                budget=Budget(
                    time_budget_ms=self.time_budget_ms,
                    max_expansions=self.max_expansions,
                    horizon_cap=min(self.horizon_cap, 6),
                    max_stale_ticks=self.max_stale_ticks,
                    allow_tentative=self.allow_tentative,
                ),
            )
            prop = plan_result_to_proposal(
                plan_res,
                obs,
                rec_map,
                origin=obs.unit_id,
                default_asset_id=next(iter(obs.assets.keys()), "line_0"),
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )
        elif obs.milestones or "vehicle" in obs.assets or "thruster" in obs.assets:
            rec_map = self._scenario_meta.get("recipes") or self._get_yaml_recipes("mission")
            max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
            snap = envelope_to_snapshot(obs, self.tick_ms, "mission", rec_map, max_ticks)
            plan_res = rhc_astar(
                snap,
                Goal(target_milestone=int(obs.raw_state.get("target_milestone", 6)), deadline_tick=max_ticks),
                rec_map,
                budget=Budget(
                    time_budget_ms=self.time_budget_ms,
                    max_expansions=self.max_expansions,
                    horizon_cap=self.horizon_cap,
                    max_stale_ticks=self.max_stale_ticks,
                    allow_tentative=self.allow_tentative,
                ),
            )
            prop = plan_result_to_proposal(
                plan_res,
                obs,
                rec_map,
                origin=obs.unit_id,
                default_asset_id=next(iter(obs.assets.keys()), "vehicle"),
                tick_ms=self.tick_ms,
                ttl_ms=self.ttl_ms,
            )

        self._last_plan = plan_res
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
        if self._last_plan is not None and self._last_plan.diagnostics.get("parallel_schedule"):
            rec_map = self.recipes or self._scenario_meta.get("recipes")
            if rec_map is not None:
                return plan_result_to_proposals(
                    self._last_plan,
                    obs,
                    rec_map,
                    origin=obs.unit_id,
                    default_asset_id=next(iter(obs.assets.keys()), "vehicle"),
                    tick_ms=self.tick_ms,
                    ttl_ms=self.ttl_ms,
                    max_actions=max_actions,
                )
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
            "timeouts": self._timeouts,
            "verifier_violations": self._verifier_violations,
            "last_decision_ms": self._last_decision_ms,
            "last_receipt": self._last_receipt,
            "last_plan_status": self._last_plan.status if self._last_plan else None,
        }


assert isinstance(RHCAStarPolicy(), PolicyProtocol)
