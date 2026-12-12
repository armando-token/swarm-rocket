"""Multi-ship fleet assignment, decentralized CBBA under rival contention, and VerifiedArchive reuse (Phase 3 / Pillar 4).

Implements < 5 ms Hungarian bipartite matching via scipy.optimize.linear_sum_assignment,
decentralized Consensus-Based Bundle Algorithm (CBBA) with diminishing-marginal-gain
path scoring and rival contention handling, and prose-free VerifiedArchive persistence.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np
from scipy.optimize import linear_sum_assignment

from .contracts import to_json_compatible
from .verified_archive import VerifiedArchive, VerifiedEntry, make_strategy_hash


@dataclass(frozen=True)
class FleetAgent:
    """Friendly or rival spacecraft/pad asset in a 2D orbital/surface theater."""

    agent_id: str
    x: float
    y: float
    fuel_kg: float = 100.0
    speed_ms: float = 100.0
    capacity: int = 1
    capabilities: Tuple[str, ...] = ()
    is_rival: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class FleetTask:
    """Target / asteroid / depot / launch pad task in the theater."""

    task_id: str
    x: float
    y: float
    reward: float
    fuel_cost_kg: float = 0.0
    risk: float = 0.0
    priority: float = 1.0
    required_capability: Optional[str] = None
    rival_pressure: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class AssignmentResult:
    """Optimal bipartite matching result (Hungarian)."""

    assignments: Dict[str, Tuple[str, ...]]
    task_to_agent: Dict[str, str]
    total_utility: float
    matrix_shape: Tuple[int, int]
    method: str
    solve_time_ms: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class CBBAResult:
    """Decentralized CBBA auction outcome under optional rival contention."""

    bundles: Dict[str, Tuple[str, ...]]
    paths: Dict[str, Tuple[str, ...]]
    winners: Dict[str, str]  # task_id -> agent_id (or "__rival__")
    winning_bids: Dict[str, float]
    total_utility: float
    rounds: int
    converged: bool
    rival_won_tasks: Tuple[str, ...]
    solve_time_ms: float

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def is_pair_feasible(agent: FleetAgent, task: FleetTask) -> bool:
    if agent.fuel_kg + 1e-9 < task.fuel_cost_kg:
        return False
    if task.required_capability is not None and task.required_capability not in agent.capabilities:
        return False
    return True


def compute_pair_utility(
    agent: FleetAgent,
    task: FleetTask,
    *,
    distance_weight: float = 0.05,
    fuel_weight: float = 0.25,
    risk_weight: float = 20.0,
    rival_weight: float = 15.0,
) -> float:
    """Compute scalar net utility of assigning `agent` to `task`."""
    if not is_pair_feasible(agent, task):
        return -1e9
    dist = math.hypot(agent.x - task.x, agent.y - task.y)
    travel_fuel_est = (dist / max(1.0, agent.speed_ms)) * 0.1
    if agent.fuel_kg + 1e-9 < (task.fuel_cost_kg + travel_fuel_est):
        return -1e9
    utility = (
        float(task.reward) * float(task.priority)
        - distance_weight * dist
        - fuel_weight * (task.fuel_cost_kg + travel_fuel_est)
        - risk_weight * max(0.0, float(task.risk))
        - rival_weight * max(0.0, float(task.rival_pressure))
    )
    return float(utility)


def assign_hungarian(
    agents: Sequence[FleetAgent],
    tasks: Sequence[FleetTask],
    *,
    distance_weight: float = 0.05,
    fuel_weight: float = 0.25,
    risk_weight: float = 20.0,
    rival_weight: float = 15.0,
    min_utility: float = 0.0,
) -> AssignmentResult:
    """Solve optimal bipartite assignment via scipy.optimize.linear_sum_assignment (< 5 ms)."""
    t0 = time.perf_counter()
    friendly = [a for a in agents if not a.is_rival and a.capacity > 0]
    if not friendly or not tasks:
        return AssignmentResult(
            assignments={a.agent_id: () for a in friendly},
            task_to_agent={},
            total_utility=0.0,
            matrix_shape=(0, len(tasks)),
            method="hungarian",
            solve_time_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # Expand agent slots according to capacity
    slot_agents: List[FleetAgent] = []
    for a in friendly:
        for _ in range(int(a.capacity)):
            slot_agents.append(a)

    n_slots = len(slot_agents)
    n_tasks = len(tasks)
    # Pad with dummy "unassigned" columns (utility 0) so agents can abstain from negative-utility tasks
    n_cols = n_tasks + n_slots
    big_infeasible = 1e9
    cost_mat = np.zeros((n_slots, n_cols), dtype=np.float64)

    util_mat = np.full((n_slots, n_tasks), -big_infeasible, dtype=np.float64)
    for i, ag in enumerate(slot_agents):
        for j, tk in enumerate(tasks):
            u = compute_pair_utility(
                ag,
                tk,
                distance_weight=distance_weight,
                fuel_weight=fuel_weight,
                risk_weight=risk_weight,
                rival_weight=rival_weight,
            )
            if u > min_utility and u > -1e8:
                util_mat[i, j] = u
                cost_mat[i, j] = -u
            else:
                cost_mat[i, j] = big_infeasible

    # Dummy columns have 0 cost (agent remains idle for that slot)
    row_ind, col_ind = linear_sum_assignment(cost_mat)

    assignments_map: Dict[str, List[str]] = {a.agent_id: [] for a in friendly}
    task_to_agent: Dict[str, str] = {}
    total_util = 0.0

    for r_i, c_j in zip(row_ind.tolist(), col_ind.tolist()):
        if c_j >= n_tasks:
            continue
        u = float(util_mat[r_i, c_j])
        if u <= min_utility or u <= -1e8:
            continue
        ag_id = slot_agents[r_i].agent_id
        tk_id = tasks[c_j].task_id
        assignments_map[ag_id].append(tk_id)
        task_to_agent[tk_id] = ag_id
        total_util += u

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return AssignmentResult(
        assignments={aid: tuple(tids) for aid, tids in assignments_map.items()},
        task_to_agent=task_to_agent,
        total_utility=total_util,
        matrix_shape=(n_slots, n_tasks),
        method="hungarian",
        solve_time_ms=elapsed_ms,
    )


def _path_score(
    agent: FleetAgent,
    path_indices: Sequence[int],
    tasks: Sequence[FleetTask],
    *,
    time_discount: float,
    distance_weight: float,
    fuel_weight: float,
    risk_weight: float,
    rival_weight: float,
) -> float:
    """Submodular time-discounted path score ensuring Diminishing Marginal Gains (DMG)."""
    if not path_indices:
        return 0.0
    cx, cy = agent.x, agent.y
    t_elapsed = 0.0
    fuel_rem = agent.fuel_kg
    score = 0.0

    for idx in path_indices:
        tk = tasks[idx]
        if tk.required_capability is not None and tk.required_capability not in agent.capabilities:
            return -1e9
        dist = math.hypot(cx - tk.x, cy - tk.y)
        dt = dist / max(1.0, agent.speed_ms)
        t_elapsed += dt
        travel_fuel = dt * 0.1
        total_step_fuel = tk.fuel_cost_kg + travel_fuel
        if fuel_rem + 1e-9 < total_step_fuel:
            return -1e9
        fuel_rem -= total_step_fuel
        discount = math.exp(-time_discount * t_elapsed)
        step_val = (
            tk.reward * tk.priority * discount
            - distance_weight * dist
            - fuel_weight * total_step_fuel
            - risk_weight * max(0.0, tk.risk)
            - rival_weight * max(0.0, tk.rival_pressure)
        )
        score += step_val
        cx, cy = tk.x, tk.y
    return float(score)


def compute_rival_bids(
    rival_agents: Sequence[FleetAgent],
    tasks: Sequence[FleetTask],
    *,
    distance_weight: float = 0.05,
    fuel_weight: float = 0.25,
    risk_weight: float = 20.0,
) -> Dict[str, float]:
    """Estimate maximum rival bid per task from competing bots."""
    bids: Dict[str, float] = {}
    for tk in tasks:
        best = 0.0
        for rv in rival_agents:
            u = compute_pair_utility(
                rv,
                tk,
                distance_weight=distance_weight,
                fuel_weight=fuel_weight,
                risk_weight=risk_weight,
                rival_weight=0.0,
            )
            if u > best:
                best = u
        if best > 0.0:
            bids[tk.task_id] = best
    return bids


def run_cbba(
    agents: Sequence[FleetAgent],
    tasks: Sequence[FleetTask],
    *,
    max_bundle_size: int = 2,
    rival_bids: Optional[Mapping[str, float]] = None,
    rival_agents: Optional[Sequence[FleetAgent]] = None,
    adjacency: Optional[Mapping[str, Sequence[str]]] = None,
    time_discount: float = 0.005,
    distance_weight: float = 0.05,
    fuel_weight: float = 0.25,
    risk_weight: float = 20.0,
    rival_weight: float = 15.0,
    max_rounds: Optional[int] = None,
) -> CBBAResult:
    """Run decentralized CBBA (Choi, Brunet & How 2009) with rival contention (< 5 ms)."""
    t0 = time.perf_counter()
    friendly = [a for a in agents if not a.is_rival]
    n_ag = len(friendly)
    n_tk = len(tasks)

    if n_ag == 0 or n_tk == 0:
        return CBBAResult(
            bundles={a.agent_id: () for a in friendly},
            paths={a.agent_id: () for a in friendly},
            winners={},
            winning_bids={},
            total_utility=0.0,
            rounds=0,
            converged=True,
            rival_won_tasks=(),
            solve_time_ms=(time.perf_counter() - t0) * 1000.0,
        )

    # Merge explicit rival_bids with rival_agents bids
    r_floor = np.zeros(n_tk, dtype=np.float64)
    if rival_bids:
        for j, tk in enumerate(tasks):
            if tk.task_id in rival_bids:
                r_floor[j] = max(r_floor[j], float(rival_bids[tk.task_id]))
    rivals_pool = list(rival_agents or []) + [a for a in agents if a.is_rival]
    if rivals_pool:
        inferred = compute_rival_bids(
            rivals_pool,
            tasks,
            distance_weight=distance_weight,
            fuel_weight=fuel_weight,
            risk_weight=risk_weight,
        )
        for j, tk in enumerate(tasks):
            if tk.task_id in inferred:
                r_floor[j] = max(r_floor[j], float(inferred[tk.task_id]))

    # Adjacency list (default: complete graph for fast consensus)
    id_to_idx = {a.agent_id: idx for idx, a in enumerate(friendly)}
    if adjacency is None:
        neighbors = [[k for k in range(n_ag) if k != i] for i in range(n_ag)]
    else:
        neighbors = []
        for i, a in enumerate(friendly):
            nbrs = [id_to_idx[nid] for nid in adjacency.get(a.agent_id, ()) if nid in id_to_idx and id_to_idx[nid] != i]
            neighbors.append(nbrs)

    cap_per_agent = [max(1, min(max_bundle_size, a.capacity if a.capacity > 1 else max_bundle_size)) for a in friendly]

    # Per-agent CBBA state:
    # z[i][j] = winning agent index (-1 = none, -2 = rival)
    # y[i][j] = winning bid value
    # b[i] = ordered list of task indices added to bundle
    # p[i] = ordered path of task indices
    z: List[List[int]] = [[-2 if r_floor[j] > 0.0 else -1 for j in range(n_tk)] for _ in range(n_ag)]
    y: List[List[float]] = [[float(r_floor[j]) for j in range(n_tk)] for _ in range(n_ag)]
    bundles: List[List[int]] = [[] for _ in range(n_ag)]
    paths: List[List[int]] = [[] for _ in range(n_ag)]
    # Timestamps s[i][k] = latest round agent i heard from agent k
    timestamps: List[List[int]] = [[0] * n_ag for _ in range(n_ag)]

    max_iters = int(max_rounds) if max_rounds is not None else max(4, n_ag * max(2, max_bundle_size) + 2)
    converged = False
    rounds_run = 0
    eps = 1e-9

    # Precompute immutable singleton scores once across rounds (preserves exact DMG semantics)
    singleton_scores: List[List[float]] = [
        [
            _path_score(
                friendly[i],
                [j],
                tasks,
                time_discount=time_discount,
                distance_weight=distance_weight,
                fuel_weight=fuel_weight,
                risk_weight=risk_weight,
                rival_weight=rival_weight,
            )
            for j in range(n_tk)
        ]
        for i in range(n_ag)
    ]

    for rnd in range(1, max_iters + 1):
        rounds_run = rnd
        changed_bundle = False

        # --- Phase 1: Bundle Construction ---
        for i in range(n_ag):
            ag = friendly[i]
            while len(bundles[i]) < cap_per_agent[i]:
                base_score = (
                    _path_score(
                        ag,
                        paths[i],
                        tasks,
                        time_discount=time_discount,
                        distance_weight=distance_weight,
                        fuel_weight=fuel_weight,
                        risk_weight=risk_weight,
                        rival_weight=rival_weight,
                    )
                    if paths[i]
                    else 0.0
                )
                # Choi, Brunet & How (2009) DMG warp: cap marginal gain by minimum bid
                # already in bundle[i] and singleton score so bids satisfy Diminishing
                # Marginal Gains and CBBA is guaranteed to converge without cycling.
                bundle_bid_cap = min((y[i][b_j] for b_j in bundles[i]), default=float("inf"))
                best_j = -1
                best_gain = 0.0
                best_pos = 0
                in_bundle = set(bundles[i])

                for j in range(n_tk):
                    if j in in_bundle:
                        continue
                    singleton_sc = singleton_scores[i][j]
                    if singleton_sc <= eps:
                        continue
                    cur_y = max(y[i][j], r_floor[j])
                    upper_bound = min(singleton_sc, bundle_bid_cap)
                    if upper_bound + eps < cur_y:
                        continue
                    if not paths[i]:
                        best_j_score = singleton_sc
                        best_j_pos = 0
                    else:
                        best_j_score = -1e9
                        best_j_pos = 0
                        for pos in range(len(paths[i]) + 1):
                            cand_path = paths[i][:pos] + [j] + paths[i][pos:]
                            sc = _path_score(
                                ag,
                                cand_path,
                                tasks,
                                time_discount=time_discount,
                                distance_weight=distance_weight,
                                fuel_weight=fuel_weight,
                                risk_weight=risk_weight,
                                rival_weight=rival_weight,
                            )
                            if sc > best_j_score:
                                best_j_score = sc
                                best_j_pos = pos
                    raw_marginal = best_j_score - base_score
                    marginal = min(raw_marginal, singleton_sc, bundle_bid_cap)
                    # Must strictly beat current winning bid (and rival floor)
                    # Tie-break deterministically by lower agent index
                    beats = (marginal > cur_y + eps) or (
                        abs(marginal - cur_y) <= eps and marginal > r_floor[j] + eps and (z[i][j] < 0 or i < z[i][j])
                    )
                    if marginal > eps and beats and marginal > best_gain:
                        best_gain = marginal
                        best_j = j
                        best_pos = best_j_pos

                if best_j < 0:
                    break
                bundles[i].append(best_j)
                paths[i].insert(best_pos, best_j)
                y[i][best_j] = best_gain
                z[i][best_j] = i
                changed_bundle = True

        # --- Phase 2: Consensus / Conflict Resolution ---
        # Synchronous message pass over neighbor graph
        z_next = [list(row) for row in z]
        y_next = [list(row) for row in y]
        ts_next = [list(row) for row in timestamps]
        changed_consensus = False

        for i in range(n_ag):
            ts_next[i][i] = rnd
            for k in neighbors[i]:
                # Update timestamps from neighbor k
                for m in range(n_ag):
                    if m == k:
                        ts_next[i][m] = rnd
                    elif timestamps[k][m] > ts_next[i][m]:
                        ts_next[i][m] = timestamps[k][m]

                for j in range(n_tk):
                    zk = z[k][j]
                    yk = y[k][j]
                    zi = z_next[i][j]
                    yi = y_next[i][j]

                    def _update_from_k() -> None:
                        nonlocal changed_consensus
                        if z_next[i][j] != zk or abs(y_next[i][j] - yk) > eps:
                            changed_consensus = True
                        z_next[i][j] = zk
                        y_next[i][j] = yk

                    def _reset_entry() -> None:
                        nonlocal changed_consensus
                        floor_val = float(r_floor[j])
                        target_z = -2 if floor_val > 0.0 else -1
                        if z_next[i][j] != target_z or abs(y_next[i][j] - floor_val) > eps:
                            changed_consensus = True
                        z_next[i][j] = target_z
                        y_next[i][j] = floor_val

                    # Standard CBBA consensus decision table
                    if zk == k:
                        if zi == i:
                            if (yk > yi + eps) or (abs(yk - yi) <= eps and k < i):
                                _update_from_k()
                        elif zi == k:
                            _update_from_k()
                        elif zi >= 0:
                            if timestamps[k][zi] > ts_next[i][zi] or (yk > yi + eps) or (abs(yk - yi) <= eps and k < zi):
                                _update_from_k()
                        else:
                            _update_from_k()
                    elif zk == i:
                        if zi == k:
                            _reset_entry()
                        elif zi >= 0 and zi != i:
                            if timestamps[k][zi] > ts_next[i][zi]:
                                _reset_entry()
                    elif zk >= 0:
                        if zi == i:
                            if timestamps[k][zk] >= ts_next[i][zk] and ((yk > yi + eps) or (abs(yk - yi) <= eps and zk < i)):
                                _update_from_k()
                        elif zi == k:
                            if timestamps[k][zk] > ts_next[i][zk]:
                                _update_from_k()
                            else:
                                _reset_entry()
                        elif zi == zk:
                            if timestamps[k][zk] > ts_next[i][zk]:
                                _update_from_k()
                        elif zi >= 0:
                            if timestamps[k][zk] > ts_next[i][zk] and timestamps[k][zi] > ts_next[i][zi]:
                                _update_from_k()
                            elif timestamps[k][zk] > ts_next[i][zk] and ((yk > yi + eps) or (abs(yk - yi) <= eps and zk < zi)):
                                _update_from_k()
                            elif timestamps[k][zi] > ts_next[i][zi] and timestamps[k][zk] < ts_next[i][zk]:
                                _reset_entry()
                        else:
                            if timestamps[k][zk] > ts_next[i][zk]:
                                _update_from_k()
                    else:
                        # Neighbor k has no friendly winner for j
                        if zi == k:
                            _reset_entry()
                        elif zi >= 0 and zi != i:
                            if timestamps[k][zi] > ts_next[i][zi]:
                                _reset_entry()

            # Prune bundle[i] from first lost task onward
            lost_idx: Optional[int] = None
            for pos, task_j in enumerate(bundles[i]):
                if z_next[i][task_j] != i:
                    lost_idx = pos
                    break
            if lost_idx is not None:
                dropped = bundles[i][lost_idx:]
                bundles[i] = bundles[i][:lost_idx]
                for dj in dropped:
                    if dj in paths[i]:
                        paths[i].remove(dj)
                    if dj != bundles[i][lost_idx - 1] if lost_idx > 0 else True:
                        if z_next[i][dj] == i:
                            z_next[i][dj] = -2 if r_floor[dj] > 0.0 else -1
                            y_next[i][dj] = float(r_floor[dj])
                changed_consensus = True

        z = z_next
        y = y_next
        timestamps = ts_next

        # Check convergence: consensus reached across agents & no bundle changes
        all_agree = all(z[i] == z[0] for i in range(1, n_ag))
        if not changed_bundle and not changed_consensus and all_agree:
            converged = True
            break

    # Finalize outputs using final paths
    final_bundles: Dict[str, Tuple[str, ...]] = {}
    final_paths: Dict[str, Tuple[str, ...]] = {}
    winners: Dict[str, str] = {}
    winning_bids: Dict[str, float] = {}
    rival_won: List[str] = []
    total_util = 0.0

    for i, ag in enumerate(friendly):
        final_bundles[ag.agent_id] = tuple(tasks[j].task_id for j in bundles[i])
        final_paths[ag.agent_id] = tuple(tasks[j].task_id for j in paths[i])
        if paths[i]:
            sc = _path_score(
                ag,
                paths[i],
                tasks,
                time_discount=time_discount,
                distance_weight=distance_weight,
                fuel_weight=fuel_weight,
                risk_weight=risk_weight,
                rival_weight=rival_weight,
            )
            total_util += max(0.0, sc)

    for j, tk in enumerate(tasks):
        w_idx = z[0][j]
        if 0 <= w_idx < n_ag and j in bundles[w_idx]:
            winners[tk.task_id] = friendly[w_idx].agent_id
            winning_bids[tk.task_id] = float(y[0][j])
        elif r_floor[j] > 0.0:
            winners[tk.task_id] = "__rival__"
            winning_bids[tk.task_id] = float(r_floor[j])
            rival_won.append(tk.task_id)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return CBBAResult(
        bundles=final_bundles,
        paths=final_paths,
        winners=winners,
        winning_bids=winning_bids,
        total_utility=float(total_util),
        rounds=rounds_run,
        converged=converged,
        rival_won_tasks=tuple(rival_won),
        solve_time_ms=elapsed_ms,
    )


class FleetArchiveStore:
    """Cross-mission VerifiedArchive integration for verified fleet assignments (zero prose)."""

    def __init__(self, archive: Optional[VerifiedArchive] = None, db_path: str = ":memory:") -> None:
        self.archive = archive if archive is not None else VerifiedArchive(db_path=db_path)

    def record_assignment(
        self,
        match_id: str,
        result: AssignmentResult | CBBAResult,
        *,
        milestone: int = 1,
        cycles: int = 1,
        energy_margin_kj: float = 0.0,
        verified: bool = True,
        failure_code: Optional[str] = None,
    ) -> VerifiedEntry:
        """Persist a verified Hungarian or CBBA fleet assignment without free-form prose."""
        if isinstance(result, AssignmentResult):
            steps = tuple(
                f"{aid}->{tid}"
                for aid, tids in sorted(result.assignments.items())
                for tid in tids
            )
            extra: Dict[str, Any] = {
                "method": result.method,
                "total_utility": round(float(result.total_utility), 4),
                "assigned_tasks": len(result.task_to_agent),
                "solve_ms": round(float(result.solve_time_ms), 4),
            }
        else:
            steps = tuple(
                f"{aid}->{tid}"
                for aid, tids in sorted(result.paths.items())
                for tid in tids
            )
            extra = {
                "method": "cbba",
                "total_utility": round(float(result.total_utility), 4),
                "rounds": int(result.rounds),
                "converged": bool(result.converged),
                "rival_tasks": len(result.rival_won_tasks),
                "solve_ms": round(float(result.solve_time_ms), 4),
            }

        s_hash = make_strategy_hash(steps, failure_code=failure_code)
        return self.archive.record_verified(
            match_id=match_id,
            milestone=int(milestone),
            cycles=int(cycles),
            energy_margin_kj=float(energy_margin_kj),
            strategy_hash=s_hash,
            failure_code=failure_code,
            verified_steps=steps,
            extra=extra,
            verified=verified,
        )

    def retrieve_top_plans(self, match_id: Optional[str] = None, k: int = 3) -> List[VerifiedEntry]:
        """Retrieve top-k verified cross-mission fleet plans."""
        return self.archive.top_k(match_id=match_id, k=k)

    def count(self, match_id: Optional[str] = None) -> int:
        return self.archive.count(match_id=match_id)


__all__ = [
    "FleetAgent",
    "FleetTask",
    "AssignmentResult",
    "CBBAResult",
    "is_pair_feasible",
    "compute_pair_utility",
    "assign_hungarian",
    "compute_rival_bids",
    "run_cbba",
    "FleetArchiveStore",
]
