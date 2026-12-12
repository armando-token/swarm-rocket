"""Isolated OR-Tools CP-SAT subprocess/IPC backend (.venv-cpsat with ortools==9.15.6755)."""

from __future__ import annotations

import atexit
import json
import math
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import sparse

from .contracts import ActionProposal, ENERGY_KWH_TO_KJ, ObservationEnvelope
from .fsm_rules import fsm_smart_rules
from .verify_action import (
    Budget,
    Goal,
    PlanResult,
    Recipe,
    Snapshot,
    diagnose_infeasibility,
    envelope_to_snapshot,
    plan_result_to_proposals,
    step_snapshot,
    verify_action,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CPSAT_PYTHON = REPO_ROOT / ".venv-cpsat" / "bin" / "python"

_WORKER_SCRIPT = r'''
import json
import math
import sys
from ortools.sat.python import cp_model


def handle_warmup():
    m = cp_model.CpModel()
    x = m.NewBoolVar("x")
    m.Maximize(x)
    s = cp_model.CpSolver()
    s.parameters.num_search_workers = 1
    s.Solve(m)
    return {"ok": True, "ortools_version": getattr(cp_model, "__doc__", "cp_model")}


def handle_solve_lp_milp(req):
    c = req["c"]
    integrality = req["integrality"]
    lb = req["lb"]
    ub = req["ub"]
    rows = req["rows"]
    row_lb = req["row_lb"]
    row_ub = req["row_ub"]
    time_limit_s = max(0.001, float(req["time_limit_s"]))

    SCALE = 100
    INF_BOUND = 10**9
    m = cp_model.CpModel()
    vars_list = []
    for i in range(len(c)):
        is_int = bool(integrality[i])
        lo = lb[i]
        hi = ub[i]
        if is_int:
            ilo = int(math.ceil(lo)) if lo is not None else -INF_BOUND
            ihi = int(math.floor(hi)) if hi is not None else INF_BOUND
            if ilo == 0 and ihi == 1:
                vars_list.append((m.NewBoolVar(f"x_{i}"), 1))
            else:
                vars_list.append((m.NewIntVar(max(-INF_BOUND, ilo), min(INF_BOUND, ihi), f"x_{i}"), 1))
        else:
            ilo = int(round(lo * SCALE)) if lo is not None else -INF_BOUND
            ihi = int(round(hi * SCALE)) if hi is not None else INF_BOUND
            vars_list.append((m.NewIntVar(max(-INF_BOUND, ilo), min(INF_BOUND, ihi), f"x_{i}"), SCALE))

    for r_idx, terms in enumerate(rows):
        if not terms:
            continue
        expr_terms = []
        for col, coeff in terms:
            var, v_scale = vars_list[col]
            factor = SCALE // v_scale
            icoeff = int(round(float(coeff) * factor))
            if icoeff != 0:
                expr_terms.append(icoeff * var)
        if not expr_terms:
            continue
        expr = sum(expr_terms)
        rlo = row_lb[r_idx]
        rhi = row_ub[r_idx]
        if rlo is not None and rhi is not None and abs(rlo - rhi) < 1e-9:
            m.Add(expr == int(round(float(rlo) * SCALE)))
        else:
            if rlo is not None:
                m.Add(expr >= int(math.floor(float(rlo) * SCALE)))
            if rhi is not None:
                m.Add(expr <= int(math.ceil(float(rhi) * SCALE)))

    obj_terms = []
    for i, ci in enumerate(c):
        if abs(float(ci)) > 1e-12:
            var, v_scale = vars_list[i]
            factor = SCALE // v_scale
            icoeff = int(round(float(ci) * factor))
            if icoeff != 0:
                obj_terms.append(icoeff * var)
    if obj_terms:
        m.Minimize(sum(obj_terms))

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = time_limit_s
    status = solver.Solve(m)
    if status == cp_model.OPTIMAL:
        x_val = [float(solver.Value(v)) / float(sc) for v, sc in vars_list]
        return {"status": "OPTIMAL", "x": x_val}
    if status == cp_model.FEASIBLE:
        x_val = [float(solver.Value(v)) / float(sc) for v, sc in vars_list]
        return {"status": "PARTIAL", "x": x_val}
    if status == cp_model.INFEASIBLE:
        return {"status": "INFEASIBLE", "x": None}
    return {"status": "TIMEOUT", "x": None}


def handle_solve_rtn(req):
    H = int(req["H"])
    snap_tick = int(req["tick"])
    res_keys = req["res_keys"]
    asset_keys = req["asset_keys"]
    recipes = req["recipes"]
    init_res = req["init_res"]
    reserves = req["reserves"]
    battery_cap = int(req["battery_cap"])
    solar_gen = int(req["solar_gen"])
    solar_schedule = req.get("solar_schedule")
    init_assets = req["init_assets"]
    caps = req["caps"]
    in_flight = req["in_flight"]
    stale_names = set(req["stale_names"])
    allow_tent = bool(req["allow_tent"])
    max_actions_per_tick = req["max_actions_per_tick"]
    target_batches = int(req["target_batches"])
    time_limit_s = max(0.001, float(req["time_limit_s"]))
    eff_scale = max(1, int(req.get("scale", 1)))

    m = cp_model.CpModel()
    k_to_i = {k: i for i, k in enumerate(res_keys)}
    a_to_i = {a: i for i, a in enumerate(asset_keys)}

    # In-flight arrivals
    in_flight_out = {}
    in_flight_repair = {}
    in_flight_solar = {}
    in_flight_busy = {}
    for job in in_flight:
        rel_fin = int(job["finish_tick"]) - snap_tick
        ja = job["asset"]
        if ja in a_to_i:
            ai = a_to_i[ja]
            for t in range(H):
                if snap_tick + t < int(job["finish_tick"]):
                    in_flight_busy[(ai, t)] = in_flight_busy.get((ai, t), 0) + 1
        if 1 <= rel_fin <= H:
            for ok, oqty in job["outputs"]:
                if ok in k_to_i:
                    ki = k_to_i[ok]
                    in_flight_out[(ki, rel_fin)] = in_flight_out.get((ki, rel_fin), 0) + int(oqty) * eff_scale
            sa = job.get("sets_asset")
            if sa and sa[1] == "ACTIVE" and sa[0] in a_to_i:
                ai = a_to_i[sa[0]]
                in_flight_repair[(ai, rel_fin)] = in_flight_repair.get((ai, rel_fin), 0) + 1
            sd = int(job.get("solar_delta", 0))
            if sd:
                for t in range(rel_fin, H):
                    in_flight_solar[t] = in_flight_solar.get(t, 0) + sd * eff_scale

    # Decision variables u[ri, t]
    u = {}
    for ri, rec in enumerate(recipes):
        rname = rec["name"]
        dur = int(rec["duration"])
        is_stale = rname in stale_names
        asset = rec["asset"]
        req_st = rec["req_status"]
        init_st = init_assets.get(asset, "OFFLINE") if asset is not None else "ACTIVE"
        for t in range(H):
            can_run = True
            if t + dur > H:
                can_run = False
            if rec["solar_delta"] > 0 and t + dur >= H:
                can_run = False
            if asset is not None:
                if req_st in ("DAMAGED", "OFFLINE") and init_st != req_st:
                    can_run = False
                if init_st == "UNKNOWN" and not allow_tent:
                    can_run = False
            if is_stale and not allow_tent and (rec["has_stale_input"] or not rec["asset_refreshable"] or t == 0):
                can_run = False
            if can_run:
                u[(ri, t)] = m.NewBoolVar(f"u_{ri}_{t}")
            else:
                u[(ri, t)] = m.NewConstant(0)

    # Inventories I[ki, t]
    dip_resources = set()
    for rec in recipes:
        if rec["allow_reserve_dip"]:
            for rk, qty in rec["inputs"]:
                if qty > 0:
                    dip_resources.add(rk)

    max_inv = max(100000, battery_cap * 10, sum(abs(int(v)) for v in init_res.values()) + 50000)
    inv = {}
    for ki, rk in enumerate(res_keys):
        v0 = int(init_res.get(rk, 0))
        inv[(ki, 0)] = m.NewConstant(v0)
        rsv_v = 0 if (rk == "batches" or rk in dip_resources) else int(reserves.get(rk, 0))
        hi_v = max(battery_cap, v0) if rk == "energy" else max_inv
        for t in range(1, H + 1):
            inv[(ki, t)] = m.NewIntVar(rsv_v, hi_v, f"inv_{ki}_{t}")

    # Asset active[ai, t]
    act = {}
    fixed_active = set()
    for ai, aid in enumerate(asset_keys):
        init_st = init_assets.get(aid, "OFFLINE")
        is_act = 1 if (init_st == "ACTIVE" or (init_st == "UNKNOWN" and allow_tent)) else 0
        act[(ai, 0)] = m.NewConstant(is_act)
        if is_act == 1:
            fixed_active.add(ai)
            for t in range(1, H + 1):
                act[(ai, t)] = m.NewConstant(1)
        else:
            for t in range(1, H + 1):
                act[(ai, t)] = m.NewBoolVar(f"act_{ai}_{t}")

    # 1. Pre-completion reserve floor
    for t in range(H):
        for ki, rk in enumerate(res_keys):
            rsv_v = int(reserves.get(rk, 0))
            non_dip = []
            all_in = []
            has_dip = False
            for ri, rec in enumerate(recipes):
                qty = int(rec["inputs_dict"].get(rk, 0)) * eff_scale
                if qty > 0:
                    all_in.append((ri, qty))
                    if rec["allow_reserve_dip"]:
                        has_dip = True
                    else:
                        non_dip.append((ri, qty))
            if non_dip:
                nd_sum = sum(qty * u[(ri, t)] for ri, qty in non_dip)
                if rk not in dip_resources:
                    m.Add(inv[(ki, t)] - nd_sum >= rsv_v)
                else:
                    for ri, _ in non_dip:
                        m.Add(inv[(ki, t)] - nd_sum >= rsv_v * u[(ri, t)])
            if has_dip or non_dip:
                all_sum = sum(qty * u[(ri, t)] for ri, qty in all_in)
                m.Add(inv[(ki, t)] - all_sum >= 0)

    # 2. Inventory conservation
    for t in range(H):
        for ki, rk in enumerate(res_keys):
            in_sum = sum(
                int(rec["inputs_dict"].get(rk, 0)) * eff_scale * u[(ri, t)]
                for ri, rec in enumerate(recipes)
                if int(rec["inputs_dict"].get(rk, 0)) > 0
            )
            out_terms = []
            for ri, rec in enumerate(recipes):
                oq = int(rec["outputs_dict"].get(rk, 0)) * eff_scale
                tau = t + 1 - int(rec["duration"])
                if oq > 0 and tau >= 0:
                    out_terms.append(oq * u[(ri, tau)])
            out_sum = sum(out_terms) if out_terms else 0
            arr = in_flight_out.get((ki, t + 1), 0)
            if rk == "energy":
                sol_terms = []
                for ri, rec in enumerate(recipes):
                    sd = int(rec["solar_delta"]) * eff_scale
                    if sd:
                        for tau in range(0, t - int(rec["duration"]) + 1):
                            sol_terms.append(sd * u[(ri, tau)])
                tick_sol = (
                    int(solar_schedule[t]) * eff_scale
                    if solar_schedule is not None and t < len(solar_schedule)
                    else solar_gen
                )
                sol_sum = (sum(sol_terms) if sol_terms else 0) + tick_sol + in_flight_solar.get(t, 0)
                m.Add(inv[(ki, t + 1)] <= inv[(ki, t)] - in_sum + out_sum + sol_sum + arr)
            else:
                m.Add(inv[(ki, t + 1)] == inv[(ki, t)] - in_sum + out_sum + arr)

    # 3. Asset state & capacity
    for ai, aid in enumerate(asset_keys):
        cap = int(caps.get(aid, 1))
        prod_recs = [
            (ri, rec)
            for ri, rec in enumerate(recipes)
            if rec["asset"] == aid and rec["req_status"] in (None, "ACTIVE")
        ]
        rep_recs = [
            (ri, rec)
            for ri, rec in enumerate(recipes)
            if rec["asset"] == aid and rec["req_status"] in ("DAMAGED", "OFFLINE")
        ]
        is_fixed = ai in fixed_active
        for t in range(H):
            if not is_fixed:
                rep_fin = []
                for ri, rec in enumerate(recipes):
                    sa = rec.get("sets_asset")
                    if sa and sa[0] == aid and sa[1] == "ACTIVE":
                        tau = t + 1 - int(rec["duration"])
                        if tau >= 0:
                            rep_fin.append(u[(ri, tau)])
                arr_r = in_flight_repair.get((ai, t + 1), 0)
                m.Add(act[(ai, t + 1)] == act[(ai, t)] + (sum(rep_fin) if rep_fin else 0) + arr_r)

            busy_t = int(in_flight_busy.get((ai, t), 0))
            if prod_recs or busy_t > 0:
                running = []
                for ri, rec in prod_recs:
                    for tau in range(max(0, t - int(rec["duration"]) + 1), t + 1):
                        running.append(u[(ri, tau)])
                m.Add((sum(running) if running else 0) + busy_t <= cap * act[(ai, t)])

            if rep_recs and not is_fixed:
                rep_run = []
                for ri, rec in rep_recs:
                    for tau in range(max(0, t - int(rec["duration"]) + 1), t + 1):
                        rep_run.append(u[(ri, tau)])
                m.Add((sum(rep_run) if rep_run else 0) + act[(ai, t)] <= 1 - busy_t)

    # 4. Max actions per tick
    if max_actions_per_tick is not None and int(max_actions_per_tick) > 0:
        for t in range(H):
            m.Add(sum(u[(ri, t)] for ri in range(len(recipes))) <= int(max_actions_per_tick))

    # 5. Target deficit slack
    scaled_target = int(target_batches) * eff_scale
    b_ki = k_to_i["batches"]
    s_def = m.NewIntVar(0, max(0, scaled_target) + 100000, "s_def")
    if scaled_target > 0:
        m.Add(inv[(b_ki, H)] + s_def >= scaled_target)
    else:
        m.Add(s_def == 0)

    # Objective: maximize batches, early batches, remaining inventory, asset activations; minimize deficit & stale
    obj_terms = []
    if scaled_target > 0:
        obj_terms.append(50000 * s_def)
    obj_terms.append(-10000 * inv[(b_ki, H)])
    for t in range(1, H):
        obj_terms.append(-20 * inv[(b_ki, t)])
    for ki, rk in enumerate(res_keys):
        if rk != "batches":
            obj_terms.append(-2 * inv[(ki, H)])
    for ai, aid in enumerate(asset_keys):
        if aid in ("main_shop", "main_shop_2", "assembler", "aux_unit") or aid.startswith(("bay_", "line_")):
            obj_terms.append(-6 * act[(ai, H)])
    m.Minimize(sum(obj_terms))

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.random_seed = 0
    solver.parameters.max_time_in_seconds = time_limit_s
    status = solver.Solve(m)
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        sched = []
        for t in range(H):
            t_acts = [recipes[ri]["name"] for ri in range(len(recipes)) if solver.Value(u[(ri, t)]) > 0]
            sched.append(t_acts)
        term_b = int(solver.Value(inv[(b_ki, H)]))
        e_ki = k_to_i["energy"]
        p_ki = k_to_i["parts"]
        m_ki = k_to_i["metal"]
        tie_end = int(solver.Value(inv[(e_ki, H)]) + solver.Value(inv[(p_ki, H)]) + solver.Value(inv[(m_ki, H)]))
        first_goal_tick = snap_tick + H
        if scaled_target > 0:
            for t in range(1, H + 1):
                if int(solver.Value(inv[(b_ki, t)])) >= scaled_target:
                    first_goal_tick = snap_tick + t
                    break
        return {
            "status": "OPTIMAL" if status == cp_model.OPTIMAL else "PARTIAL",
            "parallel_schedule": sched,
            "term_batches": term_b,
            "first_goal_tick": first_goal_tick,
            "tie_end": tie_end,
        }
    if status == cp_model.INFEASIBLE:
        return {"status": "INFEASIBLE"}
    return {"status": "TIMEOUT"}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        op = req.get("op")
        if op == "ping":
            resp = {"ok": True}
        elif op == "warmup":
            resp = handle_warmup()
        elif op == "solve_lp_milp":
            resp = handle_solve_lp_milp(req)
        elif op == "solve_rtn":
            resp = handle_solve_rtn(req)
        elif op == "quit":
            print(json.dumps({"ok": True}), flush=True)
            break
        else:
            resp = {"error": f"unknown op: {op}"}
        print(json.dumps(resp), flush=True)


if __name__ == "__main__":
    main()
'''


class CPSATSubprocessBackend:
    """Persistent subprocess IPC bridge to isolated .venv-cpsat (ortools==9.15.6755)."""

    backend_name: str = "ortools_cpsat"

    def __init__(self, python_path: Optional[str | Path] = None) -> None:
        self.python_path = Path(python_path) if python_path is not None else DEFAULT_CPSAT_PYTHON
        self._proc: Optional[subprocess.Popen[str]] = None
        self._lock = threading.Lock()
        self._warmed_up = False
        self.warmup_ms = 0.0
        atexit.register(self.close)

    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            if not self.python_path.exists():
                raise FileNotFoundError(f"Isolated CP-SAT Python missing: {self.python_path}")
            self._proc = subprocess.Popen(
                [str(self.python_path), "-c", _WORKER_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        return self._proc

    def _rpc(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            proc = self._ensure_proc()
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(json.dumps(payload) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                err = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(f"CP-SAT worker terminated unexpectedly: {err}")
            return json.loads(line)

    def close(self) -> None:
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.write(json.dumps({"op": "quit"}) + "\n")
                        self._proc.stdin.flush()
                    self._proc.wait(timeout=1.5)
                except Exception:
                    self._proc.kill()
            self._proc = None

    def warmup(self) -> float:
        t0 = time.perf_counter()
        self._rpc({"op": "warmup"})
        self._warmed_up = True
        self.warmup_ms = (time.perf_counter() - t0) * 1000.0
        return self.warmup_ms

    def solve_lp_milp(
        self,
        c: np.ndarray,
        integrality: np.ndarray,
        lb: np.ndarray,
        ub: np.ndarray,
        a_csc: sparse.csc_matrix,
        row_lb: np.ndarray,
        row_ub: np.ndarray,
        time_limit_s: float,
    ) -> Tuple[str, Optional[np.ndarray]]:
        if not self._warmed_up:
            self.warmup()
        a_csr = a_csc.tocsr()
        rows: List[List[Tuple[int, float]]] = []
        for r_i in range(a_csr.shape[0]):
            start = a_csr.indptr[r_i]
            end = a_csr.indptr[r_i + 1]
            rows.append(
                [(int(a_csr.indices[j]), float(a_csr.data[j])) for j in range(start, end)]
            )

        def _bound_list(arr: np.ndarray) -> List[Optional[float]]:
            out: List[Optional[float]] = []
            for v in arr:
                fv = float(v)
                out.append(None if math.isinf(fv) else fv)
            return out

        resp = self._rpc(
            {
                "op": "solve_lp_milp",
                "c": [float(v) for v in c],
                "integrality": [int(v) for v in integrality],
                "lb": _bound_list(lb),
                "ub": _bound_list(ub),
                "rows": rows,
                "row_lb": _bound_list(row_lb),
                "row_ub": _bound_list(row_ub),
                "time_limit_s": float(time_limit_s),
            }
        )
        st = str(resp.get("status", "TIMEOUT"))
        x_raw = resp.get("x")
        if x_raw is None:
            return st, None
        return st, np.asarray(x_raw, dtype=np.float64)

    def solve_rtn(
        self,
        snap: Snapshot,
        goal: Goal,
        recipes: Dict[str, Recipe],
        budget: Optional[Budget] = None,
        max_actions_per_tick: Optional[int] = None,
        solar_schedule: Optional[Sequence[int]] = None,
    ) -> PlanResult:
        """Solve industrial RTN scheduling directly with OR-Tools CP-SAT in .venv-cpsat."""
        if not self._warmed_up:
            self.warmup()
        t0 = time.perf_counter()
        b = budget or Budget(time_budget_ms=50.0, horizon_cap=6)
        eff_horizon = max(1, int(b.horizon_cap))
        eff_time_ms = float(b.time_budget_ms)
        eff_max_stale = int(b.max_stale_ticks)
        eff_allow_tent = bool(b.allow_tentative)
        eff_scale = max(1, int(getattr(snap, "scale", 1)))

        deadline = min(snap.horizon_deadline, goal.deadline_tick) if goal.deadline_tick > 0 else snap.horizon_deadline
        h_rem = max(0, deadline - snap.tick)
        diag = diagnose_infeasibility(snap, goal, recipes, max_stale_ticks=eff_max_stale)

        res_dict = dict(snap.resources)
        rsv_dict = dict(snap.reserves)
        assets_dict = dict(snap.assets)
        caps_dict = dict(snap.capacities)
        ages_dict = dict(snap.obs_ages)

        cur_batches = res_dict.get("batches", 0)
        if goal.target_batches > 0 and cur_batches >= goal.target_batches * eff_scale:
            return PlanResult(
                status="FEASIBLE_OPTIMAL",
                first_action="NOOP",
                proposed_plan=("NOOP",),
                horizon_used=1,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(-cur_batches, snap.tick, 0),
                abstention_reason=None,
                diagnostics=diag,
            )
        if h_rem <= 0:
            return PlanResult(
                status="INFEASIBLE",
                first_action=None,
                proposed_plan=(),
                horizon_used=0,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(-cur_batches, snap.tick, 0),
                abstention_reason="EXCEEDS_DEADLINE",
                diagnostics=diag,
            )

        H = min(eff_horizon, h_rem)
        res_keys_set = {"energy", "ore", "metal", "parts", "batches"}
        res_keys_set.update(k for k in res_dict if k != "energy_kj")
        res_keys_set.update(k for k in rsv_dict if k != "energy_kj")
        asset_keys_set = set(assets_dict.keys())
        active_recipes: List[Recipe] = []
        for rname in sorted(recipes.keys()):
            if rname == "NOOP":
                continue
            rec = recipes[rname]
            active_recipes.append(rec)
            for rk, _ in rec.inputs:
                res_keys_set.add(rk)
            for ok, _ in rec.outputs:
                res_keys_set.add(ok)
            if rec.asset is not None:
                asset_keys_set.add(rec.asset)
            if rec.sets_asset is not None:
                asset_keys_set.add(rec.sets_asset[0])

        res_keys = sorted(res_keys_set)
        asset_keys = sorted(asset_keys_set)

        stale_names: List[str] = []
        actually_refreshable = set()
        for rec in active_recipes:
            if rec.asset is not None:
                init_st = assets_dict.get(rec.asset, "OFFLINE")
                if rec.req_status is None or init_st == rec.req_status:
                    if rec.refreshes_asset:
                        actually_refreshable.add(rec.refreshes_asset)
                    if rec.sets_asset and rec.sets_asset[1] == "ACTIVE":
                        actually_refreshable.add(rec.sets_asset[0])
        for rec in active_recipes:
            stale = False
            if rec.asset is not None and rec.refreshes_asset != rec.asset:
                if ages_dict.get(rec.asset, 0) > eff_max_stale or assets_dict.get(rec.asset) == "UNKNOWN":
                    stale = True
            for rk, qty in rec.inputs:
                if qty > 0 and ages_dict.get(rk, 0) > eff_max_stale:
                    stale = True
            if stale:
                stale_names.append(rec.name)

        ser_recipes = []
        for rec in active_recipes:
            has_stale_input = any(qty > 0 and ages_dict.get(rk, 0) > eff_max_stale for rk, qty in rec.inputs)
            ser_recipes.append(
                {
                    "name": rec.name,
                    "asset": rec.asset,
                    "req_status": rec.req_status,
                    "duration": max(1, int(rec.duration)),
                    "inputs": list(rec.inputs),
                    "inputs_dict": dict(rec.inputs),
                    "outputs": list(rec.outputs),
                    "outputs_dict": dict(rec.outputs),
                    "sets_asset": list(rec.sets_asset) if rec.sets_asset is not None else None,
                    "solar_delta": int(rec.solar_delta),
                    "allow_reserve_dip": bool(rec.allow_reserve_dip),
                    "has_stale_input": has_stale_input,
                    "asset_refreshable": rec.asset is not None and rec.asset in actually_refreshable,
                }
            )

        ser_flight = [
            {
                "asset": j.asset,
                "finish_tick": int(j.finish_tick),
                "outputs": list(j.outputs),
                "sets_asset": list(j.sets_asset) if j.sets_asset is not None else None,
                "solar_delta": int(j.solar_delta),
            }
            for j in snap.queues
            if j.finish_tick > snap.tick
        ]

        resp = self._rpc(
            {
                "op": "solve_rtn",
                "H": H,
                "tick": int(snap.tick),
                "res_keys": res_keys,
                "asset_keys": asset_keys,
                "recipes": ser_recipes,
                "init_res": {k: int(res_dict.get(k, 0)) for k in res_keys},
                "reserves": {k: int(rsv_dict.get(k, 0)) for k in res_keys},
                "battery_cap": int(snap.battery_cap),
                "solar_gen": int(snap.solar_gen),
                "solar_schedule": list(solar_schedule) if solar_schedule is not None else None,
                "init_assets": dict(assets_dict),
                "caps": {k: int(caps_dict.get(k, 1)) for k in asset_keys},
                "in_flight": ser_flight,
                "stale_names": stale_names,
                "allow_tent": eff_allow_tent,
                "max_actions_per_tick": max_actions_per_tick,
                "target_batches": int(goal.target_batches),
                "time_limit_s": max(0.001, eff_time_ms / 1000.0),
                "scale": eff_scale,
            }
        )

        total_ms = (time.perf_counter() - t0) * 1000.0
        diag["solver_backend"] = self.backend_name
        diag["solve_ms"] = total_ms
        st = str(resp.get("status", "TIMEOUT"))

        if st == "TIMEOUT":
            fb = fsm_smart_rules(snap, goal, recipes, b)
            return PlanResult(
                status="TIMEOUT_NO_SOLUTION",
                first_action=fb.first_action,
                proposed_plan=fb.proposed_plan,
                horizon_used=fb.horizon_used,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=fb.estimated_cost,
                abstention_reason="TIMEOUT_NO_SOLUTION",
                diagnostics={**diag, "fallback": "fsm_smart_rules"},
            )
        if st == "INFEASIBLE":
            return PlanResult(
                status="INFEASIBLE",
                first_action=None,
                proposed_plan=(),
                horizon_used=0,
                state_rev_used=snap.state_rev,
                model_rev_used=snap.model_rev,
                estimated_cost=(-cur_batches, snap.tick, 0),
                abstention_reason="INFEASIBLE",
                diagnostics=diag,
            )

        parallel_by_tick: List[List[str]] = resp.get("parallel_schedule", [[]])
        for t_acts in parallel_by_tick:
            t_acts.sort(key=lambda a: (1 if recipes[a].allow_reserve_dip else 0, a))
        plan_seq = [acts[0] if acts else "NOOP" for acts in parallel_by_tick]
        while len(plan_seq) > 1 and plan_seq[-1] == "NOOP":
            plan_seq.pop()
        first_act = plan_seq[0] if plan_seq else "NOOP"
        diag["parallel_schedule"] = parallel_by_tick

        t0_acts = parallel_by_tick[0] if parallel_by_tick and parallel_by_tick[0] else ["NOOP"]
        cur_check = snap
        for act_chk in t0_acts:
            vr0 = verify_action(cur_check, act_chk, recipes, max_stale_ticks=eff_max_stale)
            if not (vr0.ok or (eff_allow_tent and vr0.feasibility_class == "TENTATIVE_UNVERIFIED")):
                fb = fsm_smart_rules(snap, goal, recipes, b)
                return PlanResult(
                    status=fb.status,
                    first_action=fb.first_action,
                    proposed_plan=fb.proposed_plan,
                    horizon_used=fb.horizon_used,
                    state_rev_used=snap.state_rev,
                    model_rev_used=snap.model_rev,
                    estimated_cost=fb.estimated_cost,
                    abstention_reason="CPSAT_STEP0_VERIFICATION_FAILED",
                    diagnostics={**diag, "fallback": "fsm_smart_rules"},
                )
            cur_check = step_snapshot(cur_check, act_chk, recipes, advance_tick=False)

        term_b = int(resp.get("term_batches", 0))
        first_goal_tick = int(resp.get("first_goal_tick", snap.tick + H))
        tie_end = int(resp.get("tie_end", 0))
        est_cost = (-term_b, first_goal_tick, -tie_end)
        out_status = "FEASIBLE_OPTIMAL" if st == "OPTIMAL" and (goal.target_batches <= 0 or term_b >= goal.target_batches * eff_scale) else "FEASIBLE_PARTIAL"
        return PlanResult(
            status=out_status,
            first_action=first_act,
            proposed_plan=tuple(plan_seq),
            horizon_used=len(plan_seq),
            state_rev_used=snap.state_rev,
            model_rev_used=snap.model_rev,
            estimated_cost=est_cost,
            abstention_reason=None,
            diagnostics=diag,
        )


class CPSATPolicy:
    """PolicyProtocol implementation backed by isolated OR-Tools CP-SAT subprocess backend."""

    variant_id: str = "V_CPSAT"

    def __init__(
        self,
        backend: Optional[CPSATSubprocessBackend] = None,
        recipes: Optional[Dict[str, Recipe]] = None,
        tick_ms: int = 1000,
        max_stale_ticks: int = 0,
        ttl_ms: int = 2000,
        horizon_cap: int = 6,
    ) -> None:
        self.backend = backend or CPSATSubprocessBackend()
        self.recipes = recipes
        self.tick_ms = tick_ms
        self.max_stale_ticks = max_stale_ticks
        self.ttl_ms = ttl_ms
        self.horizon_cap = horizon_cap
        self._scenario_meta: Dict[str, Any] = {}
        self._seed: int = 0
        self._cache_mode: str = "cold"
        self._decisions: int = 0
        self._accepted: int = 0
        self._rejected: int = 0
        self._last_decision_ms: float = 0.0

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
        self._last_decision_ms = 0.0
        if not self.backend._warmed_up:
            self.backend.warmup()

    def act_batch(
        self,
        obs: ObservationEnvelope,
        max_actions: Optional[int] = None,
    ) -> List[ActionProposal]:
        if max_actions is not None and int(max_actions) <= 0:
            return []
        t0 = time.perf_counter()
        rec_map = self.recipes or self._scenario_meta.get("recipes")
        if rec_map is None:
            from swarm_eval.fixtures import get_scenario_recipes

            rec_map = get_scenario_recipes(obs.scenario_id, obs)
        max_ticks = int(obs.raw_state.get("max_ticks", max(obs.world_tick + 10, 20)))
        snap = envelope_to_snapshot(obs, self.tick_ms, "industry", rec_map, max_ticks)
        goal = Goal(
            target_batches=int(obs.raw_state.get("target_batches", 1000)),
            deadline_tick=max_ticks,
        )
        eff_budget_ms = min(200.0, 0.35 * float(self.tick_ms))
        budget = Budget(
            time_budget_ms=eff_budget_ms,
            horizon_cap=self.horizon_cap,
            max_stale_ticks=self.max_stale_ticks,
        )
        plan = self.backend.solve_rtn(
            snap,
            goal,
            rec_map,
            budget=budget,
            max_actions_per_tick=max_actions,
            solar_schedule=obs.raw_state.get("solar_schedule"),
        )
        props = plan_result_to_proposals(
            plan,
            obs,
            rec_map,
            origin=obs.unit_id,
            default_asset_id=next(iter(obs.assets.keys()), "line_0"),
            tick_ms=self.tick_ms,
            ttl_ms=self.ttl_ms,
            max_actions=max_actions,
        )
        self._decisions += 1
        self._last_decision_ms = (time.perf_counter() - t0) * 1000.0
        return props

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        batch = self.act_batch(obs, max_actions=1)
        return batch[0] if batch else None

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        st = str(receipt.get("state", ""))
        if st in ("ACCEPTED", "COMMITTED", "RECONCILED_APPLIED"):
            self._accepted += 1
        elif st.startswith("REJECTED") or st.startswith("LOCAL_REJECT") or st in ("EXPIRED", "RECONCILED_NOT_APPLIED"):
            self._rejected += 1

    def telemetry_snapshot(self) -> Dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "decisions": self._decisions,
            "accepted": self._accepted,
            "rejected": self._rejected,
            "last_decision_ms": self._last_decision_ms,
            "solver_backend": self.backend.backend_name,
        }
