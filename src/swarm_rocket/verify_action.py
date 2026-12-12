"""Deterministic action verifier, multi-step plan simulator, and infeasibility diagnostics (Fix B4)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple

import yaml

from .contracts import (
    ActionProposal,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    normalize_asset_status,
)

DEFAULT_RECIPES_PATH = Path(__file__).resolve().parent.parent.parent / "configs" / "recipes_lab.yaml"


# ---------------------------------------------------------------------------
# Canonical Verifier & Planner Dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Recipe:
    name: str
    asset: Optional[str]
    req_status: Optional[str]  # "ACTIVE" | "DAMAGED" | "OFFLINE" | None
    duration: int
    inputs: Tuple[Tuple[str, int], ...]
    outputs: Tuple[Tuple[str, int], ...]
    sets_asset: Optional[Tuple[str, str]] = None
    solar_delta: int = 0
    milestone_from: Optional[int] = None
    milestone_to: Optional[int] = None
    allow_reserve_dip: bool = False
    refreshes_asset: Optional[str] = None


@dataclass(frozen=True)
class JobInFlight:
    recipe_name: str
    asset: Optional[str]
    finish_tick: int
    outputs: Tuple[Tuple[str, int], ...] = ()
    sets_asset: Optional[Tuple[str, str]] = None
    solar_delta: int = 0
    milestone_to: Optional[int] = None


@dataclass(frozen=True)
class Snapshot:
    tick: int
    state_rev: int
    model_rev: int
    domain: Literal["mission", "industry"]
    milestone_idx: int
    resources: Tuple[Tuple[str, int], ...]
    reserves: Tuple[Tuple[str, int], ...]
    assets: Tuple[Tuple[str, str], ...]
    capacities: Tuple[Tuple[str, int], ...]
    queues: Tuple[JobInFlight, ...]
    obs_ages: Tuple[Tuple[str, int], ...]
    solar_gen: int
    battery_cap: int
    horizon_deadline: int
    scale: int = 1


@dataclass(frozen=True)
class Goal:
    target_milestone: int = 0
    target_batches: int = 0
    deadline_tick: int = 10


@dataclass(frozen=True)
class Budget:
    time_budget_ms: float = 50.0
    max_expansions: int = 15000
    max_deterministic_work: int = 20000
    horizon_cap: int = 6
    max_stale_ticks: int = 0
    allow_tentative: bool = False
    accept_partial_incumbent: bool = True


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    feasibility_class: Literal["FEASIBLE", "TENTATIVE_UNVERIFIED", "IMPOSSIBLE"]
    code: str
    detail: str


@dataclass(frozen=True)
class PlanResult:
    status: Literal[
        "FEASIBLE_OPTIMAL",
        "FEASIBLE_PARTIAL",
        "TENTATIVE_UNVERIFIED",
        "INFEASIBLE",
        "TIMEOUT_NO_SOLUTION",
        "ABSTAINED",
    ]
    first_action: Optional[str]
    proposed_plan: Tuple[str, ...]
    horizon_used: int
    state_rev_used: int
    model_rev_used: int
    estimated_cost: Tuple[int, int, int]
    abstention_reason: Optional[str]
    diagnostics: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanVerificationResult:
    feasible: bool
    first_failed_step: Optional[int]
    final_snapshot: Snapshot
    goal_reached: bool
    steps: Tuple[VerificationResult, ...] = ()
    code: str = "OK"
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.feasible

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


# ---------------------------------------------------------------------------
# YAML Recipe Loaders
# ---------------------------------------------------------------------------
def _parse_kv_int_tuple(raw: Optional[Mapping[str, Any]]) -> Tuple[Tuple[str, int], ...]:
    if not raw:
        return ()
    items: List[Tuple[str, int]] = []
    for k in sorted(raw.keys()):
        val = raw[k]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        items.append((str(k), int(val)))
    return tuple(items)


def _parse_recipe_entry(name: str, entry: Mapping[str, Any]) -> Recipe:
    sets_raw = entry.get("sets_asset")
    sets_asset: Optional[Tuple[str, str]] = None
    if isinstance(sets_raw, (list, tuple)) and len(sets_raw) == 2:
        sets_asset = (str(sets_raw[0]), str(sets_raw[1]))
    req_status_raw = entry.get("req_status")
    req_status = str(req_status_raw) if req_status_raw is not None else None
    asset_raw = entry.get("asset")
    asset = str(asset_raw) if asset_raw is not None else None
    refreshes_raw = entry.get("refreshes_asset")
    refreshes_asset = str(refreshes_raw) if refreshes_raw is not None else None
    m_from = entry.get("milestone_from")
    m_to = entry.get("milestone_to")
    return Recipe(
        name=name,
        asset=asset,
        req_status=req_status,
        duration=max(1, int(entry.get("duration", 1))),
        inputs=_parse_kv_int_tuple(entry.get("inputs")),
        outputs=_parse_kv_int_tuple(entry.get("outputs")),
        sets_asset=sets_asset,
        solar_delta=int(entry.get("solar_delta", 0)),
        milestone_from=int(m_from) if m_from is not None else None,
        milestone_to=int(m_to) if m_to is not None else None,
        allow_reserve_dip=bool(entry.get("allow_reserve_dip", False)),
        refreshes_asset=refreshes_asset,
    )


def load_recipes_yaml(
    path: str | Path = DEFAULT_RECIPES_PATH,
    domain: Optional[Literal["mission", "industry"]] = None,
) -> Dict[str, Any]:
    """Load mission and industry recipes from recipes_lab.yaml."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    domains_raw = raw.get("domains", {})
    parsed: Dict[str, Dict[str, Recipe]] = {}
    for dom_name in ("mission", "industry"):
        dom_block = domains_raw.get(dom_name, {})
        rec_map = dom_block.get("recipes", {})
        parsed[dom_name] = {
            str(rname): _parse_recipe_entry(str(rname), rentry)
            for rname, rentry in sorted(rec_map.items())
        }
    if domain is not None:
        if domain not in parsed:
            raise KeyError(f"Unknown recipe domain: {domain!r}")
        return parsed[domain]
    return parsed


# ---------------------------------------------------------------------------
# Cross-Package Bridges (SPEC §3.5)
# ---------------------------------------------------------------------------
def envelope_to_snapshot(
    env: ObservationEnvelope,
    tick_ms: int,
    domain: Literal["mission", "industry"],
    recipes: Dict[str, Recipe],
    horizon_deadline: int,
    model_rev: int = 1,
    scale: int = 1,
) -> Snapshot:
    """Convert an ObservationEnvelope (float SI) to an integer canonical Snapshot."""
    safe_tick_ms = max(1, int(tick_ms))
    eff_scale = max(1, int(scale))

    # Quantize resources conservatively using math.floor
    res_map: Dict[str, int] = {}
    for k, v in env.resources.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            res_map[str(k)] = math.floor(float(v) * eff_scale)
    if "energy_kj" in env.resources and "energy" not in res_map:
        res_map["energy"] = math.floor((float(env.resources["energy_kj"]) / ENERGY_KWH_TO_KJ) * eff_scale)
    if "fuel_kg" in env.resources and "fuel" not in res_map:
        res_map["fuel"] = math.floor(float(env.resources["fuel_kg"]) * eff_scale)
    if "propellant_kg" in env.resources and "propellant" not in res_map:
        res_map["propellant"] = math.floor(float(env.resources["propellant_kg"]) * eff_scale)

    # Quantize reserves conservatively using math.ceil
    rsv_map: Dict[str, int] = {}
    for k, v in env.reserves.items():
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            rsv_map[str(k)] = math.ceil(float(v) * eff_scale)
    if "energy_kj" in env.reserves and "energy" not in rsv_map:
        rsv_map["energy"] = math.ceil((float(env.reserves["energy_kj"]) / ENERGY_KWH_TO_KJ) * eff_scale)
    if "fuel_kg" in env.reserves and "fuel" not in rsv_map:
        rsv_map["fuel"] = math.ceil(float(env.reserves["fuel_kg"]) * eff_scale)
    if "propellant_kg" in env.reserves and "propellant" not in rsv_map:
        rsv_map["propellant"] = math.ceil(float(env.reserves["propellant_kg"]) * eff_scale)

    # Normalize assets & capacities
    assets_map: Dict[str, str] = {}
    caps_map: Dict[str, int] = {}
    for aid, st in env.assets.items():
        assets_map[str(aid)] = normalize_asset_status(st.availability)
        caps_map[str(aid)] = max(1, int(st.capacity))

    # Convert obs_ages: 0 if age_ms <= 0 else ceil(age_ms / tick_ms)
    def _ms_to_ticks(age_ms: int) -> int:
        return 0 if age_ms <= 0 else int(math.ceil(age_ms / safe_tick_ms))

    default_age_ticks = _ms_to_ticks(int(env.obs_age_ms))
    ages_map: Dict[str, int] = {}
    for aid in assets_map:
        ages_map[aid] = default_age_ticks
    for rk in res_map:
        ages_map[rk] = default_age_ticks
    for sk, age_ms in env.sensor_ages_ms.items():
        ages_map[str(sk)] = _ms_to_ticks(int(age_ms))
    if "energy_kj" in env.sensor_ages_ms and "energy" not in env.sensor_ages_ms:
        ages_map["energy"] = ages_map["energy_kj"]
    if "fuel_kg" in env.sensor_ages_ms and "fuel" not in env.sensor_ages_ms:
        ages_map["fuel"] = ages_map["fuel_kg"]

    # Convert queues to JobInFlight tuple
    jobs: List[JobInFlight] = []
    for q in env.queues:
        rname = str(q.get("recipe_name", q.get("action_type", "")))
        rec_ref = recipes.get(rname)
        q_asset = q.get("asset", q.get("asset_id", rec_ref.asset if rec_ref else None))
        q_out_raw = q.get("outputs")
        if isinstance(q_out_raw, Mapping):
            q_outputs = _parse_kv_int_tuple(q_out_raw)
        elif isinstance(q_out_raw, (list, tuple)):
            q_outputs = tuple((str(k), int(v)) for k, v in q_out_raw)
        elif rec_ref is not None:
            q_outputs = rec_ref.outputs
        else:
            q_outputs = ()
        q_sets_raw = q.get("sets_asset")
        if isinstance(q_sets_raw, (list, tuple)) and len(q_sets_raw) == 2:
            q_sets: Optional[Tuple[str, str]] = (str(q_sets_raw[0]), str(q_sets_raw[1]))
        else:
            q_sets = rec_ref.sets_asset if rec_ref else None
        q_solar = int(q.get("solar_delta", rec_ref.solar_delta if rec_ref else 0))
        q_m_to = q.get("milestone_to", rec_ref.milestone_to if rec_ref else None)
        jobs.append(
            JobInFlight(
                recipe_name=rname,
                asset=str(q_asset) if q_asset is not None else None,
                finish_tick=int(q.get("finish_tick", env.world_tick + 1)),
                outputs=q_outputs,
                sets_asset=q_sets,
                solar_delta=q_solar,
                milestone_to=int(q_m_to) if q_m_to is not None else None,
            )
        )

    raw_solar = env.raw_state.get(
        "solar_gen",
        env.raw_state.get(
            "solar_output",
            env.resources.get("solar_arrays", 0),
        ),
    )
    solar_gen = int(raw_solar) if eff_scale == 1 else math.floor(float(raw_solar) * eff_scale)
    if "energy_cap" in env.raw_state:
        battery_cap = (
            int(env.raw_state["energy_cap"])
            if eff_scale == 1
            else math.floor(float(env.raw_state["energy_cap"]) * eff_scale)
        )
    elif "energy_cap_kj" in env.resources:
        battery_cap = math.floor((float(env.resources["energy_cap_kj"]) / ENERGY_KWH_TO_KJ) * eff_scale)
    else:
        battery_cap = max(100 * eff_scale, res_map.get("energy", 0))

    return Snapshot(
        tick=int(env.world_tick),
        state_rev=int(env.state_rev),
        model_rev=int(model_rev),
        domain=domain,
        milestone_idx=len(env.milestones),
        resources=tuple(sorted(res_map.items())),
        reserves=tuple(sorted(rsv_map.items())),
        assets=tuple(sorted(assets_map.items())),
        capacities=tuple(sorted(caps_map.items())),
        queues=tuple(jobs),
        obs_ages=tuple(sorted(ages_map.items())),
        solar_gen=solar_gen,
        battery_cap=battery_cap,
        horizon_deadline=int(horizon_deadline),
        scale=eff_scale,
    )


def _build_action_proposal_for_name(
    action_name: str,
    plan: PlanResult,
    env: ObservationEnvelope,
    recipes: Dict[str, Recipe],
    origin: str,
    default_asset_id: str,
    tick_ms: int,
    ttl_ms: int,
    priority: int,
) -> Tuple[str, ActionProposal]:
    rec = recipes.get(action_name)
    asset_id = rec.asset if (rec is not None and rec.asset is not None) else default_asset_id

    resource_req: Dict[str, float] = {}
    if rec is not None:
        for rk, qty in rec.inputs:
            if rk == "energy":
                resource_req["energy_kj"] = float(qty) * ENERGY_KWH_TO_KJ
            elif rk == "fuel":
                resource_req["fuel_kg"] = float(qty)
            elif rk == "propellant":
                resource_req["propellant_kg"] = float(qty)
            else:
                resource_req[rk] = float(qty)

    expected_post: Dict[str, Any] = {}
    if rec is not None:
        if rec.sets_asset is not None and rec.sets_asset[1] == "ACTIVE":
            expected_post["availability"] = "IDLE"
        if rec.milestone_to is not None:
            expected_post["milestone_to"] = rec.milestone_to

    safe_tick_ms = max(1, int(tick_ms))
    expires_at_tick = int(env.world_tick) + max(1, int(math.ceil(ttl_ms / safe_tick_ms)))
    prop = ActionProposal(
        proposal_id=f"prop-{env.match_id}-r{env.state_rev}-{action_name}",
        origin=origin,
        asset_id=asset_id,
        action_type=action_name,
        params={"proposed_plan": list(plan.proposed_plan)},
        resource_req=resource_req,
        precondition={"state_rev": env.state_rev, "milestone_idx": len(env.milestones)},
        expected_rev=env.state_rev,
        expires_at_tick=expires_at_tick,
        ttl_ms=int(ttl_ms),
        priority=int(priority),
        expected_post=expected_post,
        evidence={
            "plan_status": plan.status,
            "horizon_used": plan.horizon_used,
            "estimated_cost": list(plan.estimated_cost),
        },
    )
    return asset_id, prop


def plan_result_to_proposal(
    plan: PlanResult,
    env: ObservationEnvelope,
    recipes: Dict[str, Recipe],
    origin: str,
    default_asset_id: str,
    tick_ms: int = 1000,
    ttl_ms: int = 2000,
    priority: int = 80,
) -> Optional[ActionProposal]:
    """Convert a PlanResult into a canonical SI ActionProposal (or None for NOOP/empty)."""
    if plan.first_action is None or plan.first_action == "NOOP":
        return None
    _, prop = _build_action_proposal_for_name(
        plan.first_action,
        plan,
        env,
        recipes,
        origin,
        default_asset_id,
        tick_ms,
        ttl_ms,
        priority,
    )
    return prop


def plan_result_to_proposals(
    plan: PlanResult,
    env: ObservationEnvelope,
    recipes: Dict[str, Recipe],
    origin: str,
    default_asset_id: str,
    tick_ms: int = 1000,
    ttl_ms: int = 2000,
    priority: int = 80,
    max_actions: Optional[int] = None,
) -> List[ActionProposal]:
    """Convert t=0 parallel_schedule actions of PlanResult into disjoint-asset ActionProposals."""
    if max_actions is not None and int(max_actions) <= 0:
        return []
    sched = plan.diagnostics.get("parallel_schedule")
    if isinstance(sched, (list, tuple)) and len(sched) > 0 and isinstance(sched[0], (list, tuple)):
        t0_actions = list(sched[0])
    elif plan.first_action is not None:
        t0_actions = [plan.first_action]
    else:
        t0_actions = []

    out: List[ActionProposal] = []
    used_assets: set[str] = set()
    limit = None if max_actions is None else int(max_actions)
    for action_name in t0_actions:
        if not action_name or action_name == "NOOP":
            continue
        asset_id, prop = _build_action_proposal_for_name(
            str(action_name),
            plan,
            env,
            recipes,
            origin,
            default_asset_id,
            tick_ms,
            ttl_ms,
            priority,
        )
        if asset_id in used_assets:
            continue
        used_assets.add(asset_id)
        out.append(prop)
        if limit is not None and len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# Deterministic Action Verifier (Fix B4) & Multi-Step Simulator
# ---------------------------------------------------------------------------
def verify_action(
    snap: Snapshot,
    action_name: str,
    recipes: Dict[str, Recipe],
    max_stale_ticks: int = 0,
) -> VerificationResult:
    """Verify action preconditions, freshness, asset capacity, reserves, and deadline."""
    if action_name not in recipes:
        return VerificationResult(False, "IMPOSSIBLE", "UNKNOWN_ACTION", action_name)
    rec = recipes[action_name]
    res = dict(snap.resources)
    reserves = dict(snap.reserves)
    assets = dict(snap.assets)
    caps = dict(snap.capacities)
    ages = dict(snap.obs_ages)

    # 1. Exclusive flight maneuver lock in mission domain (Fix B4):
    # Only block actions that themselves transition a milestone (rec.milestone_to is not None).
    if snap.domain == "mission" and rec.milestone_to is not None:
        if any(j.milestone_to is not None and j.finish_tick > snap.tick for j in snap.queues):
            return VerificationResult(
                False,
                "IMPOSSIBLE",
                "FLIGHT_MANEUVER_IN_PROGRESS",
                "Milestone transition maneuver already in flight",
            )

    # 2. Milestone precedence
    if rec.milestone_from is not None and snap.milestone_idx != rec.milestone_from:
        return VerificationResult(
            False,
            "IMPOSSIBLE",
            "PRECEDENCE_VIOLATION",
            f"Requires M{rec.milestone_from}, confirmed M{snap.milestone_idx}",
        )

    # 3. Sensor freshness (FEASIBLE vs TENTATIVE_UNVERIFIED)
    stale: List[str] = []
    if rec.asset is not None and rec.refreshes_asset != rec.asset:
        asset_age = ages.get(rec.asset, 0)
        if asset_age > max_stale_ticks or assets.get(rec.asset) == "UNKNOWN":
            stale.append(f"{rec.asset}(age={asset_age})")
    for rk, qty in rec.inputs:
        if qty > 0 and ages.get(rk, 0) > max_stale_ticks:
            stale.append(f"{rk}(age={ages.get(rk, 0)})")

    # 4. Asset status & queue capacity
    if rec.asset is not None:
        st = assets.get(rec.asset, "OFFLINE")
        if rec.req_status is not None and st != rec.req_status and st != "UNKNOWN":
            return VerificationResult(
                False,
                "IMPOSSIBLE",
                "ASSET_STATUS_MISMATCH",
                f"{rec.asset}={st}, requires {rec.req_status}",
            )
        busy = sum(1 for j in snap.queues if j.asset == rec.asset and j.finish_tick > snap.tick)
        cap = caps.get(rec.asset, 1)
        if busy >= cap:
            return VerificationResult(
                False,
                "IMPOSSIBLE",
                "CAPACITY_QUEUE_FULL",
                f"{rec.asset} busy ({busy}/{cap})",
            )

    # 5. Resource balance & reserve floors
    eff_scale = max(1, int(getattr(snap, "scale", 1)))
    for rk, qty in rec.inputs:
        scaled_qty = qty * eff_scale
        floor = 0 if rec.allow_reserve_dip else reserves.get(rk, 0)
        avail = res.get(rk, 0)
        if avail - scaled_qty < floor:
            return VerificationResult(
                False,
                "IMPOSSIBLE",
                "RESOURCE_OR_RESERVE_VIOLATION",
                f"{rk}: available={avail}, needs={scaled_qty}+reserve={floor}",
            )

    # 6. Deadline bound
    if action_name != "NOOP" and snap.tick + rec.duration > snap.horizon_deadline:
        return VerificationResult(
            False,
            "IMPOSSIBLE",
            "EXCEEDS_DEADLINE",
            f"Finish {snap.tick + rec.duration} > deadline {snap.horizon_deadline}",
        )

    if stale:
        return VerificationResult(
            False,
            "TENTATIVE_UNVERIFIED",
            "STALE_PRECONDITION",
            "Unconfirmed preconditions: " + ", ".join(stale),
        )
    return VerificationResult(True, "FEASIBLE", "OK", "Verified against confirmed snapshot")


def step_snapshot(
    snap: Snapshot,
    action_name: str,
    recipes: Dict[str, Recipe],
    advance_tick: bool = True,
) -> Snapshot:
    """Apply an action deterministically to Snapshot and optionally advance 1 tick."""
    rec = recipes[action_name]
    res = dict(snap.resources)
    assets = dict(snap.assets)
    ages = dict(snap.obs_ages)
    queues = list(snap.queues)
    solar_gen = snap.solar_gen
    milestone_idx = snap.milestone_idx
    eff_scale = max(1, int(getattr(snap, "scale", 1)))

    if action_name != "NOOP":
        for rk, qty in rec.inputs:
            scaled_qty = qty * eff_scale
            res[rk] = res.get(rk, 0) - scaled_qty
            if rk == "energy" and "energy_kj" in res:
                res["energy_kj"] = max(0, res["energy_kj"] - scaled_qty * int(ENERGY_KWH_TO_KJ))
            elif rk == "fuel" and "fuel_kg" in res:
                res["fuel_kg"] = max(0, res["fuel_kg"] - scaled_qty)
        queues.append(
            JobInFlight(
                recipe_name=rec.name,
                asset=rec.asset,
                finish_tick=snap.tick + rec.duration,
                outputs=rec.outputs,
                sets_asset=rec.sets_asset,
                solar_delta=rec.solar_delta,
                milestone_to=rec.milestone_to,
            )
        )

    next_tick = snap.tick + 1 if advance_tick else snap.tick
    remaining_jobs: List[JobInFlight] = []
    if advance_tick:
        for job in queues:
            if job.finish_tick <= next_tick:
                for ok, oqty in job.outputs:
                    scaled_out = oqty * eff_scale
                    res[ok] = res.get(ok, 0) + scaled_out
                    if ok == "energy" and "energy_kj" in res:
                        res["energy_kj"] = res["energy_kj"] + scaled_out * int(ENERGY_KWH_TO_KJ)
                    elif ok == "fuel" and "fuel_kg" in res:
                        res["fuel_kg"] = res["fuel_kg"] + scaled_out
                if job.sets_asset is not None:
                    assets[job.sets_asset[0]] = job.sets_asset[1]
                    ages[job.sets_asset[0]] = 0
                if job.solar_delta:
                    solar_gen += job.solar_delta * eff_scale
                if job.milestone_to is not None and job.milestone_to > milestone_idx:
                    milestone_idx = job.milestone_to
            else:
                remaining_jobs.append(job)

        if solar_gen > 0:
            cur_e = res.get("energy", 0)
            new_e = min(snap.battery_cap, cur_e + solar_gen)
            delta_e = new_e - cur_e
            res["energy"] = new_e
            if "energy_kj" in res:
                res["energy_kj"] = min(
                    snap.battery_cap * int(ENERGY_KWH_TO_KJ),
                    res["energy_kj"] + delta_e * int(ENERGY_KWH_TO_KJ),
                )
        if action_name != "NOOP" and rec.refreshes_asset is not None:
            ages[rec.refreshes_asset] = 0
    else:
        remaining_jobs = queues

    return Snapshot(
        tick=next_tick,
        state_rev=snap.state_rev + (1 if advance_tick else 0),
        model_rev=snap.model_rev,
        domain=snap.domain,
        milestone_idx=milestone_idx,
        resources=tuple(sorted(res.items())),
        reserves=snap.reserves,
        assets=tuple(sorted(assets.items())),
        capacities=snap.capacities,
        queues=tuple(remaining_jobs),
        obs_ages=tuple(sorted(ages.items())),
        solar_gen=solar_gen,
        battery_cap=snap.battery_cap,
        horizon_deadline=snap.horizon_deadline,
        scale=eff_scale,
    )


def _is_goal_reached(snap: Snapshot, goal: Optional[Goal]) -> bool:
    if goal is None:
        return True
    deadline = min(snap.horizon_deadline, goal.deadline_tick) if goal.deadline_tick > 0 else snap.horizon_deadline
    if snap.tick > deadline:
        return False
    if snap.domain == "mission":
        return snap.milestone_idx >= goal.target_milestone
    res = dict(snap.resources)
    eff_scale = max(1, int(getattr(snap, "scale", 1)))
    return res.get("batches", 0) >= goal.target_batches * eff_scale


def verify_plan(
    snap: Snapshot,
    actions: Sequence[str],
    recipes: Dict[str, Recipe],
    max_stale_ticks: int = 0,
    goal: Optional[Goal] = None,
    allow_tentative: bool = False,
) -> PlanVerificationResult:
    """Simulate and verify a multi-step action sequence against Snapshot and optional Goal."""
    cur = snap
    trace: List[VerificationResult] = []
    for idx, action_name in enumerate(actions):
        vr = verify_action(cur, action_name, recipes, max_stale_ticks=max_stale_ticks)
        trace.append(vr)
        accepted = vr.ok or (allow_tentative and vr.feasibility_class == "TENTATIVE_UNVERIFIED")
        if not accepted:
            return PlanVerificationResult(
                feasible=False,
                first_failed_step=idx,
                final_snapshot=cur,
                goal_reached=_is_goal_reached(cur, goal),
                steps=tuple(trace),
                code=vr.code,
                detail=vr.detail,
            )
        cur = step_snapshot(cur, action_name, recipes, advance_tick=True)

    return PlanVerificationResult(
        feasible=True,
        first_failed_step=None,
        final_snapshot=cur,
        goal_reached=_is_goal_reached(cur, goal),
        steps=tuple(trace),
        code="OK",
        detail="All steps verified",
    )


# ---------------------------------------------------------------------------
# Fast Deterministic Infeasibility Diagnostics (<0.2 ms)
# ---------------------------------------------------------------------------
def diagnose_infeasibility(
    snap: Snapshot,
    goal: Goal,
    recipes: Dict[str, Recipe],
    max_stale_ticks: int = 0,
) -> Dict[str, Any]:
    """Compute fast deterministic bottleneck explanation when goal cannot be reached."""
    res = dict(snap.resources)
    rsv = dict(snap.reserves)
    assets = dict(snap.assets)
    ages = dict(snap.obs_ages)

    effective_deadline = (
        min(snap.horizon_deadline, goal.deadline_tick)
        if goal.deadline_tick > 0
        else snap.horizon_deadline
    )
    h_rem = max(0, effective_deadline - snap.tick)
    eff_scale = max(1, int(getattr(snap, "scale", 1)))
    e0 = res.get("energy", 0)
    energy_ceiling = e0 + snap.solar_gen * h_rem

    damaged_assets: Dict[str, Dict[str, Any]] = {}
    stale_assets: List[str] = []
    reserve_blocks: List[str] = []
    reasons: List[str] = []

    for aid, st in sorted(assets.items()):
        age = ages.get(aid, 0)
        if age > max_stale_ticks or st == "UNKNOWN":
            stale_assets.append(f"{aid}(age={age})")
        if st in ("DAMAGED", "OFFLINE"):
            repair_rec: Optional[Recipe] = None
            for r in recipes.values():
                if r.asset == aid and (r.req_status == st or (r.sets_asset == (aid, "ACTIVE"))):
                    repair_rec = r
                    break
            missing: Dict[str, int] = {}
            if repair_rec is not None:
                for rk, qty in repair_rec.inputs:
                    s_qty = qty * eff_scale
                    floor = 0 if repair_rec.allow_reserve_dip else rsv.get(rk, 0)
                    avail_max = (energy_ceiling if rk == "energy" else res.get(rk, 0))
                    if avail_max - s_qty < floor:
                        missing[rk] = (s_qty + floor) - avail_max
            damaged_assets[aid] = {
                "status": st,
                "repair_recipe": repair_rec.name if repair_rec else None,
                "missing_inputs": missing,
            }
            if missing:
                miss_str = ", ".join(f"{k}>={v + res.get(k, 0)}(have {res.get(k, 0)})" for k, v in sorted(missing.items()))
                reasons.append(f"{aid}={st} requires {miss_str}")
            else:
                reasons.append(f"{aid}={st}")

    if stale_assets:
        reasons.append("stale_assets=" + ",".join(stale_assets))

    if snap.domain == "industry":
        cur_batches = res.get("batches", 0)
        alloc_e = max(0, energy_ceiling - rsv.get("energy", 0))
        # Upper bound on extra batches achievable within h_rem
        max_extra = 0
        # Check primary shops
        shop_cap_batches = 0
        for prod_name, rep_name, shop_id in (
            ("PRODUCE_MAIN_2", "REPAIR_MAIN_2", "main_shop_2"),
            ("PRODUCE_MAIN", "REPAIR_MAIN", "main_shop"),
        ):
            if prod_name not in recipes:
                continue
            prod_r = recipes[prod_name]
            shop_st = assets.get(shop_id, "OFFLINE")
            rep_ticks = 0
            rep_e = 0
            rep_ok = shop_st == "ACTIVE"
            if shop_st == "DAMAGED" and rep_name in recipes:
                rep_r = recipes[rep_name]
                rep_ticks = rep_r.duration
                rep_e = dict(rep_r.inputs).get("energy", 0) * eff_scale
                rep_parts = dict(rep_r.inputs).get("parts", 0) * eff_scale
                parts_avail = res.get("parts", 0)
                if parts_avail - rep_parts < rsv.get("parts", 0):
                    fab_r = recipes.get("FAB_PARTS")
                    can_fab = False
                    if fab_r is not None and assets.get("fabricator") == "ACTIVE":
                        fab_m = dict(fab_r.inputs).get("metal", 0) * eff_scale
                        fab_e = dict(fab_r.inputs).get("energy", 0) * eff_scale
                        if res.get("metal", 0) >= fab_m and alloc_e >= fab_e + rep_e and h_rem >= fab_r.duration + rep_ticks + prod_r.duration:
                            can_fab = True
                    rep_ok = can_fab
                else:
                    rep_ok = h_rem >= rep_ticks + prod_r.duration and alloc_e >= rep_e
            if rep_ok:
                prod_e = max(eff_scale, dict(prod_r.inputs).get("energy", 1) * eff_scale)
                prod_m = dict(prod_r.inputs).get("metal", 0) * eff_scale
                prod_out = dict(prod_r.outputs).get("batches", 0) * eff_scale
                ticks_left = max(0, h_rem - rep_ticks)
                e_left = max(0, alloc_e - rep_e)
                n_runs = min(ticks_left, e_left // prod_e)
                if prod_m > 0:
                    max_metal = res.get("metal", 0) + (res.get("ore", 0) // (2 * eff_scale)) * (2 * eff_scale)
                    n_runs = min(n_runs, max_metal // prod_m)
                shop_cap_batches += n_runs * prod_out

        # Aux unit upper bound
        aux_batches = 0
        if "PRODUCE_AUX" in recipes and assets.get("aux_unit") == "ACTIVE":
            aux_r = recipes["PRODUCE_AUX"]
            aux_e = max(eff_scale, dict(aux_r.inputs).get("energy", 1) * eff_scale)
            aux_m = dict(aux_r.inputs).get("metal", 0) * eff_scale
            aux_out = dict(aux_r.outputs).get("batches", 0) * eff_scale
            aux_runs = min(h_rem, alloc_e // aux_e)
            if aux_m > 0:
                max_metal = res.get("metal", 0) + (res.get("ore", 0) // (2 * eff_scale)) * (2 * eff_scale)
                aux_runs = min(aux_runs, max_metal // aux_m)
            aux_batches = aux_runs * aux_out

        # Assembler upper bound
        asm_batches = 0
        if "ASSEMBLE_BATCH" in recipes:
            asm_st = assets.get("assembler", "OFFLINE")
            asm_r = recipes["ASSEMBLE_BATCH"]
            asm_e = max(eff_scale, dict(asm_r.inputs).get("energy", 1) * eff_scale)
            asm_out = dict(asm_r.outputs).get("batches", 0) * eff_scale
            if asm_st == "ACTIVE":
                asm_batches = min(h_rem, alloc_e // asm_e, res.get("parts", 0) // eff_scale) * asm_out
            elif asm_st == "OFFLINE" and "BUILD_ASSEMBLER" in recipes:
                b_r = recipes["BUILD_ASSEMBLER"]
                b_m = dict(b_r.inputs).get("metal", 0) * eff_scale
                b_e = dict(b_r.inputs).get("energy", 0) * eff_scale
                if res.get("metal", 0) >= b_m and alloc_e >= b_e + asm_e and h_rem >= b_r.duration + asm_r.duration:
                    asm_batches = min(h_rem - b_r.duration, (alloc_e - b_e) // asm_e, res.get("parts", 0) // eff_scale) * asm_out

        # Generic batch recipes (e.g. S10 parallel lines / S11 shipyard bays)
        generic_batches = 0
        for rname, r in recipes.items():
            if rname in ("PRODUCE_MAIN_2", "PRODUCE_MAIN", "PRODUCE_AUX", "ASSEMBLE_BATCH"):
                continue
            b_out = dict(r.outputs).get("batches", 0) * eff_scale
            if b_out <= 0:
                continue
            r_e = max(eff_scale, dict(r.inputs).get("energy", 1) * eff_scale)
            runs = min(h_rem // max(1, r.duration), alloc_e // r_e)
            generic_batches += runs * b_out

        max_extra = max(shop_cap_batches, aux_batches, asm_batches)
        if shop_cap_batches > 0 and aux_batches > 0:
            max_extra = shop_cap_batches + aux_batches
        max_extra = max(max_extra, generic_batches)
        max_reachable = cur_batches + max_extra
        scaled_target = goal.target_batches * eff_scale
        feasible = max_reachable >= scaled_target
        reasons.insert(0, f"max_batches={max_reachable}<{scaled_target}")
        reasons.append(f"energy_ceiling={energy_ceiling}")
        return {
            "feasible": feasible,
            "domain": "industry",
            "horizon_remaining": h_rem,
            "energy_ceiling": energy_ceiling,
            "max_reachable": max_reachable,
            "target": scaled_target,
            "damaged_assets": damaged_assets,
            "stale_assets": stale_assets,
            "reserve_blocks": reserve_blocks,
            "reasons": reasons,
            "explanation": "; ".join(reasons),
        }

    # Mission domain diagnostics
    fuel = res.get("fuel", 0)
    res_fuel = rsv.get("fuel", 0)
    res_energy = rsv.get("energy", 0)
    alloc_fuel = max(0, fuel - res_fuel)
    alloc_energy = max(0, energy_ceiling - res_energy)

    if alloc_fuel == 0 or fuel <= res_fuel:
        reserve_blocks.append(f"fuel={fuel}(res={res_fuel})")
    if alloc_energy == 0 or e0 <= res_energy:
        reserve_blocks.append(f"energy={e0}(res={res_energy})")

    max_m = snap.milestone_idx
    can_synth = (max_m == 1 and assets.get("pad_isru") == "ACTIVE" and alloc_energy >= 2 * eff_scale)
    sim_fuel = alloc_fuel + (4 * eff_scale * h_rem if can_synth else 0)
    sim_e = alloc_energy
    ticks_rem = h_rem

    if max_m == 0 and ticks_rem >= 1 and sim_e >= 1 * eff_scale and assets.get("vehicle") == "ACTIVE":
        max_m = 1
        sim_e -= 1 * eff_scale
        ticks_rem -= 1
    if max_m == 1 and ticks_rem >= 1:
        # Need thruster ACTIVE (or repairable)
        thr_ok = assets.get("thruster") == "ACTIVE"
        if not thr_ok and assets.get("thruster") == "DAMAGED" and sim_e >= 2 * eff_scale and ticks_rem >= 2:
            thr_ok = True
            sim_e -= 2 * eff_scale
            ticks_rem -= 1
        if thr_ok and ((sim_fuel >= 4 * eff_scale and sim_e >= 2 * eff_scale and ticks_rem >= 2) or (sim_fuel >= 7 * eff_scale and sim_e >= 1 * eff_scale and ticks_rem >= 1)):
            cost_f = 4 * eff_scale if (sim_fuel >= 4 * eff_scale and ticks_rem >= 2 and sim_fuel < 7 * eff_scale) else 7 * eff_scale
            cost_e = 2 * eff_scale if cost_f == 4 * eff_scale else 1 * eff_scale
            cost_t = 2 if cost_f == 4 * eff_scale else 1
            max_m = 3
            sim_fuel -= cost_f
            sim_e -= cost_e
            ticks_rem -= cost_t
    if max_m == 3 and ticks_rem >= 1:
        if assets.get("vehicle") == "ACTIVE" and sim_fuel >= 2 * eff_scale and sim_e >= 2 * eff_scale and ticks_rem >= 2:
            max_m = 4
            sim_fuel -= 2 * eff_scale
            sim_e -= 2 * eff_scale
            ticks_rem -= 2
        elif assets.get("thruster") == "ACTIVE" and sim_fuel >= 4 * eff_scale and sim_e >= 2 * eff_scale and ticks_rem >= 1:
            max_m = 4
            sim_fuel -= 4 * eff_scale
            sim_e -= 2 * eff_scale
            ticks_rem -= 1
    if max_m == 4 and ticks_rem >= 1 and assets.get("vehicle") == "ACTIVE" and sim_fuel >= 3 * eff_scale and sim_e >= 2 * eff_scale:
        max_m = 5
        sim_fuel -= 3 * eff_scale
        sim_e -= 2 * eff_scale
        ticks_rem -= 1
    if max_m == 5 and ticks_rem >= 1 and assets.get("vehicle") == "ACTIVE" and sim_e >= 2 * eff_scale:
        max_m = 6

    target_m = goal.target_milestone or 6
    feasible = max_m >= target_m
    summary_parts = [f"max_milestone=M{max_m}<M{target_m}"]
    summary_parts.append(f"fuel={fuel}(res={res_fuel}), energy={e0}(res={res_energy})")
    summary_parts.extend(r for r in reasons if r not in summary_parts)
    summary_parts.append(f"energy_ceiling={energy_ceiling}")
    return {
        "feasible": feasible,
        "domain": "mission",
        "horizon_remaining": h_rem,
        "energy_ceiling": energy_ceiling,
        "max_reachable": max_m,
        "target": target_m,
        "damaged_assets": damaged_assets,
        "stale_assets": stale_assets,
        "reserve_blocks": reserve_blocks,
        "reasons": summary_parts,
        "explanation": "; ".join(summary_parts),
    }
