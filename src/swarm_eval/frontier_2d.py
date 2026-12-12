"""S12_FRONTIER_2D: Lightweight continuous 2D orbital/ISRU benchmark & Bakeoff #2 (Phase 3B).

Evaluates integrated Pillar 1-4 algorithms on deterministic CRN-seeded missions:
  M1: Propulsion sizing (propulsion_opt) + RK4 2D ascent (GravityTurn vs PEG-lite)
  M2: Hyperbolic escape & Oberth burn (furthest_distance_km)
  M3: Aerobraking thermal check + SuicideBurn propulsive landing
  M4: Multi-ship ISRU depot contention vs rival bots (Greedy vs Hungarian vs CBBA + VerifiedArchive)
"""

from __future__ import annotations

import copy
import math
import random
import statistics
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from scipy.stats import wilcoxon

from swarm_rocket.contracts import (
    AckStatus,
    ActionCommand,
    AssetState,
    ENERGY_KWH_TO_KJ,
    SubmitReceipt,
    to_json_compatible,
)
from swarm_rocket.orbital_guidance import (
    CelestialBody,
    EARTH,
    G0_MS2,
    MOON,
    GravityTurnController,
    PEGLiteMPCController,
    SuicideBurnController,
    VehicleState2D,
    aerobraking_thermal_profile,
    circular_speed,
    escape_speed,
    hyperbolic_excess_and_oberth,
    orbital_elements_from_state,
    step_vehicle_rk4,
)
from swarm_rocket.propulsion_opt import (
    MissionPropulsionSpec,
    optimize_propulsion,
)
from swarm_rocket.sim_lab import SimClock
from swarm_rocket.swarm_fleet import (
    FleetAgent,
    FleetArchiveStore,
    FleetTask,
    assign_hungarian,
    compute_pair_utility,
    compute_rival_bids,
    run_cbba,
)
from swarm_rocket.verified_archive import VerifiedArchive

FRONTIER_STRATEGIES: Tuple[str, ...] = (
    "naive_baseline",
    "prop_gt_greedy",
    "prop_gt_hungarian",
    "prop_peglite_cbba",
)


@dataclass(frozen=True)
class Frontier2DScenarioParams:
    """Seed-deterministic continuous physics & fleet theater parameters."""

    seed: int
    target_alt_m: float
    q_max_pa: float
    payload_mass_kg: float
    escape_v_inf_ms: float
    atm_scale_mult: float
    cd_area_m2: float
    mission_horizon_s: float
    waves: Tuple[Tuple[Tuple[FleetAgent, ...], Tuple[FleetAgent, ...], Tuple[FleetTask, ...]], ...]


@dataclass(frozen=True)
class Frontier2DEpisodeResult:
    """Detailed outcome of one continuous S12_FRONTIER_2D episode."""

    seed: int
    strategy: str
    milestones_count: int
    milestones: Tuple[str, ...]
    completed: bool
    score: float
    furthest_distance_km: float
    delivered_mass_kg: float
    max_q_seen_pa: float
    q_max_limit_pa: float
    max_q_violated: bool
    max_q_penalty: float
    touchdown_speed_ms: float
    achieved_v_inf_ms: float
    propulsion_solve_ms: float
    gnc_warm_p95_ms: float
    fleet_solve_ms: float
    archive_entries: int

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def _crn_for_seed(seed: int, crn: Optional[Mapping[str, random.Random]] = None) -> Dict[str, random.Random]:
    if crn is not None:
        return dict(crn)
    return {
        "rng_physics": random.Random(seed * 1009 + 17),
        "rng_machines": random.Random(seed * 2017 + 31),
        "rng_comms": random.Random(seed * 3023 + 47),
        "rng_policy": random.Random(seed * 4049 + 61),
    }


def sample_frontier_params(
    seed: int,
    crn: Optional[Mapping[str, random.Random]] = None,
) -> Frontier2DScenarioParams:
    """Draw deterministic physics and orbital-depot contention waves from CRN streams."""
    streams = _crn_for_seed(seed, crn)
    r_phys = streams["rng_physics"]
    r_mach = streams["rng_machines"]

    target_alt_m = r_phys.uniform(185_000.0, 230_000.0)
    q_max_pa = r_phys.uniform(28_000.0, 35_000.0)
    payload_mass_kg = r_phys.uniform(2_400.0, 3_800.0)
    escape_v_inf_ms = r_phys.uniform(1_400.0, 2_100.0)
    atm_scale_mult = r_phys.uniform(0.94, 1.06)
    cd_area_m2 = r_phys.uniform(1.4, 1.9)
    mission_horizon_s = 18.0 * 86_400.0

    waves: List[Tuple[Tuple[FleetAgent, ...], Tuple[FleetAgent, ...], Tuple[FleetTask, ...]]] = []
    for w_idx in range(4):
        friendly: List[FleetAgent] = []
        for s_idx in range(3):
            caps = ("cargo", "miner") if s_idx == 0 else ("cargo",)
            friendly.append(
                FleetAgent(
                    agent_id=f"SHIP-{s_idx}",
                    x=r_mach.uniform(-100.0, 100.0),
                    y=r_mach.uniform(-70.0, 70.0),
                    fuel_kg=r_mach.uniform(120.0, 165.0) if s_idx > 0 else r_mach.uniform(135.0, 180.0),
                    speed_ms=r_mach.uniform(50.0, 75.0),
                    capacity=2,
                    capabilities=caps,
                    is_rival=False,
                )
            )
        n_rivals = 2 + (w_idx % 2)
        rivals: List[FleetAgent] = []
        for r_idx in range(n_rivals):
            rivals.append(
                FleetAgent(
                    agent_id=f"RIVAL-{r_idx}",
                    x=r_mach.uniform(-80.0, 80.0),
                    y=r_mach.uniform(-55.0, 55.0),
                    fuel_kg=r_mach.uniform(55.0, 85.0),
                    speed_ms=r_mach.uniform(48.0, 65.0),
                    capacity=1,
                    capabilities=("cargo",),
                    is_rival=True,
                )
            )
        tasks: List[FleetTask] = []
        for t_idx in range(8):
            # Tasks 0 & 4 require "miner" capability (rivals cannot take them; SHIP-0 specializes)
            req_cap = "miner" if t_idx in (0, 4) else "cargo"
            # Tasks 1 & 2 are high-reward contested cargo depots near rivals
            contested = t_idx in (1, 2)
            tasks.append(
                FleetTask(
                    task_id=f"W{w_idx}-DEPOT-{t_idx}",
                    x=r_mach.uniform(-45.0, 45.0) if contested else r_mach.uniform(-120.0, 120.0),
                    y=r_mach.uniform(-45.0, 45.0) if contested else r_mach.uniform(-90.0, 90.0),
                    reward=r_mach.uniform(220.0, 290.0) if contested else r_mach.uniform(135.0, 210.0),
                    fuel_cost_kg=r_mach.uniform(35.0, 58.0) if contested else r_mach.uniform(18.0, 42.0),
                    risk=r_mach.uniform(0.05, 0.25),
                    priority=r_mach.uniform(1.0, 1.25),
                    required_capability=req_cap,
                    rival_pressure=r_mach.uniform(0.4, 0.8) if contested else 0.0,
                )
            )
        waves.append((tuple(friendly), tuple(rivals), tuple(tasks)))

    return Frontier2DScenarioParams(
        seed=seed,
        target_alt_m=target_alt_m,
        q_max_pa=q_max_pa,
        payload_mass_kg=payload_mass_kg,
        escape_v_inf_ms=escape_v_inf_ms,
        atm_scale_mult=atm_scale_mult,
        cd_area_m2=cd_area_m2,
        mission_horizon_s=mission_horizon_s,
        waves=tuple(waves),
    )


def _percentile(values: Sequence[float], q: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    if len(s) == 1:
        return float(s[0])
    idx = q * (len(s) - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(s[lo])
    return float(s[lo] + (idx - lo) * (s[hi] - s[lo]))


def _run_greedy_wave(
    friendly: Sequence[FleetAgent],
    rivals: Sequence[FleetAgent],
    tasks: Sequence[FleetTask],
) -> Dict[str, str]:
    """Naive greedy: picks highest raw reward task per ship without rival bid or global matching."""
    rival_bids = compute_rival_bids(rivals, tasks)
    fuel_rem = {a.agent_id: a.fuel_kg for a in friendly}
    pos = {a.agent_id: (a.x, a.y) for a in friendly}
    slots_rem = {a.agent_id: a.capacity for a in friendly}
    claimed: set[str] = set()
    winners: Dict[str, str] = {}

    ordered_tasks = sorted(tasks, key=lambda t: (-t.reward * t.priority, t.task_id))
    for tk in ordered_tasks:
        best_ag: Optional[FleetAgent] = None
        best_dist = float("inf")
        for ag in friendly:
            if slots_rem[ag.agent_id] <= 0:
                continue
            if tk.required_capability is not None and tk.required_capability not in ag.capabilities:
                continue
            ax, ay = pos[ag.agent_id]
            dist = math.hypot(ax - tk.x, ay - tk.y)
            travel_fuel = (dist / max(1.0, ag.speed_ms)) * 0.1
            if fuel_rem[ag.agent_id] + 1e-9 < tk.fuel_cost_kg + travel_fuel:
                continue
            if dist < best_dist:
                best_dist = dist
                best_ag = ag
        if best_ag is None:
            continue
        u_ag = compute_pair_utility(best_ag, tk)
        if rival_bids.get(tk.task_id, 0.0) > u_ag:
            # Ship wasted a slot attempting a rival-locked contested task
            slots_rem[best_ag.agent_id] -= 1
            winners[tk.task_id] = "__rival__"
            continue
        if tk.task_id not in claimed:
            claimed.add(tk.task_id)
            travel_fuel = (best_dist / max(1.0, best_ag.speed_ms)) * 0.1
            fuel_rem[best_ag.agent_id] -= tk.fuel_cost_kg + travel_fuel
            pos[best_ag.agent_id] = (tk.x, tk.y)
            slots_rem[best_ag.agent_id] -= 1
            winners[tk.task_id] = best_ag.agent_id
    return winners


def run_frontier_2d_episode(
    seed: int,
    strategy: str = "prop_peglite_cbba",
    crn: Optional[Mapping[str, random.Random]] = None,
) -> Frontier2DEpisodeResult:
    """Execute full 4-phase continuous 2D orbital/ISRU mission for a given strategy."""
    if strategy not in FRONTIER_STRATEGIES:
        raise ValueError(f"Unknown S12 strategy: {strategy!r}")

    params = sample_frontier_params(seed, crn=crn)
    body = CelestialBody(
        name="Earth-S12",
        mu_m3_s2=EARTH.mu_m3_s2,
        radius_m=EARTH.radius_m,
        rho0_kg_m3=EARTH.rho0_kg_m3,
        scale_height_m=EARTH.scale_height_m * params.atm_scale_mult,
        atm_top_m=EARTH.atm_top_m,
        sutton_graves_k=EARTH.sutton_graves_k,
    )
    r_target = body.radius_m + params.target_alt_m
    v_circ_target = circular_speed(r_target, body.mu_m3_s2)

    gnc_latencies_ms: List[float] = []
    milestones: List[str] = []

    # ------------------------------------------------------------------
    # Phase M1: Propulsion Sizing + RK4 2D Ascent to LEO
    # ------------------------------------------------------------------
    if strategy == "naive_baseline":
        prop_t0 = time.perf_counter()
        # Unoptimized fixed 2-stage Kerolox without Max-Q constraint
        s1_dry = 18_500.0
        s1_prop = 132_000.0
        s1_m0 = s1_dry + s1_prop + 22_000.0 + params.payload_mass_kg
        s1_thrust = 2.15 * s1_m0 * G0_MS2  # excessive liftoff TWR violates Max-Q
        s1_isp = 315.0
        s2_dry = 4_200.0
        s2_prop = 15_500.0
        s2_thrust = 175_000.0
        s2_isp = 330.0
        prop_solve_ms = (time.perf_counter() - prop_t0) * 1000.0

        state = VehicleState2D.from_altitude_velocity(0.0, 0.0, 0.0, s1_m0, body=body)
        max_q_seen = 0.0
        dry_stage0 = s1_m0 - s1_prop
        staged = False
        cur_dry = dry_stage0
        cur_thrust = s1_thrust
        cur_isp = s1_isp

        for _ in range(210):
            t_step0 = time.perf_counter()
            h = state.altitude_m(body)
            if not staged and (state.mass_kg <= dry_stage0 + 50.0 or h >= 68_000.0):
                staged = True
                m_upper = params.payload_mass_kg + s2_dry + s2_prop
                state = VehicleState2D(state.x_m, state.y_m, state.vx_ms, state.vy_ms, m_upper, state.time_s)
                cur_dry = params.payload_mass_kg + s2_dry
                cur_thrust = s2_thrust
                cur_isp = s2_isp

            pitch = max(0.02, 0.5 * math.pi * (1.0 - min(1.0, state.time_s / 145.0)))
            throttle = 1.0 if state.mass_kg > cur_dry + 5.0 else 0.0
            gnc_latencies_ms.append((time.perf_counter() - t_step0) * 1000.0)
            state = step_vehicle_rk4(
                state, pitch, throttle, dt_s=2.0,
                max_thrust_n=cur_thrust, isp_s=cur_isp, dry_mass_kg=cur_dry,
                body=body, cd_area_m2=params.cd_area_m2,
            )
            max_q_seen = max(max_q_seen, state.dynamic_pressure_pa(body))
            if state.altitude_m(body) >= params.target_alt_m * 0.90 and state.speed_ms() >= v_circ_target * 0.96:
                break

        leo_achieved = state.altitude_m(body) >= 120_000.0 and state.speed_ms() >= v_circ_target * 0.88
        dv_rem_leo = cur_isp * G0_MS2 * math.log(max(1.0, state.mass_kg) / max(1.0, cur_dry))
        m_leo_dry = cur_dry
        m_leo_isp = cur_isp
        m_leo_thrust = cur_thrust
    else:
        # Optimized 2-stage chemical propulsion sizing via propulsion_opt (< 10 ms)
        spec = MissionPropulsionSpec(
            payload_mass_kg=params.payload_mass_kg,
            delta_v_req_ms=9_300.0 + params.escape_v_inf_ms * 0.65,
            delta_v_grav_ms=1_150.0,
            delta_v_drag_ms=250.0,
            stage_counts=(2,),
            twr_min_first=1.40,
            twr_max_first=1.80,
            twr_min_upper=0.85,
            twr_max_upper=1.45,
            q_max_pa=params.q_max_pa,
            objective="min_mass",
            allowed_engines=("Kerolox", "Methalox", "Hydrolox"),
        )
        prop_res = optimize_propulsion(spec)
        prop_solve_ms = prop_res.solve_time_ms

        s0, s1 = prop_res.stages
        state = VehicleState2D.from_altitude_velocity(0.0, 0.0, 0.0, prop_res.m0_kg, body=body)
        gt_ctrl = GravityTurnController(
            body=body,
            target_altitude_m=params.target_alt_m,
            q_max_pa=params.q_max_pa,
            turn_end_altitude_m=125_000.0,
            kick_angle_rad=0.16,
            min_throttle=0.20,
        )
        peg_orbit = PEGLiteMPCController(
            body=body,
            target_altitude_m=params.target_alt_m,
            max_thrust_n=s1.thrust_n,
            isp_s=s1.isp_s,
            dry_mass_kg=s1.mf_kg,
            q_max_pa=params.q_max_pa,
            cd_area_m2=params.cd_area_m2,
            mode="orbit",
            horizon_s=110.0,
            rollout_steps=6,
            maxiter=10,
        )

        # Stage 0 continuous RK4 ascent via GravityTurn with Max-Q limiting
        max_q_seen = 0.0
        for _ in range(300):
            cmd = gt_ctrl.step(state)
            gnc_latencies_ms.append(cmd.solve_time_ms)
            state = step_vehicle_rk4(
                state, cmd.pitch_rad, cmd.throttle, dt_s=1.0,
                max_thrust_n=s0.thrust_n, isp_s=s0.isp_s, dry_mass_kg=s0.mf_kg,
                body=body, cd_area_m2=params.cd_area_m2,
            )
            max_q_seen = max(max_q_seen, state.dynamic_pressure_pa(body))
            if state.mass_kg <= s0.mf_kg + 100.0:
                break

        # Stage separation -> Stage 1 continuous RK4 flight to LEO
        state = VehicleState2D(state.x_m, state.y_m, state.vx_ms, state.vy_ms, s1.m0_kg, state.time_s)
        use_peglite = (strategy == "prop_peglite_cbba")
        for _ in range(180):
            if use_peglite:
                cmd = peg_orbit.step(state)
                gnc_latencies_ms.append(cmd.solve_time_ms)
                if cmd.mode == "peg_lite_meco":
                    break
            else:
                cmd = gt_ctrl.step(state)
                gnc_latencies_ms.append(cmd.solve_time_ms)
                if cmd.mode == "gravity_turn_meco":
                    break
            state = step_vehicle_rk4(
                state, cmd.pitch_rad, cmd.throttle, dt_s=2.5,
                max_thrust_n=s1.thrust_n, isp_s=s1.isp_s, dry_mass_kg=s1.mf_kg,
                body=body, cd_area_m2=params.cd_area_m2,
            )
            max_q_seen = max(max_q_seen, state.dynamic_pressure_pa(body))

        elems_leo = orbital_elements_from_state((state.x_m, state.y_m), (state.vx_ms, state.vy_ms), body.mu_m3_s2)
        alt_err_km = abs(state.altitude_m(body) - params.target_alt_m) / 1000.0
        leo_achieved = (state.altitude_m(body) >= 120_000.0) and (
            elems_leo.r_a_m >= body.radius_m + 140_000.0
        )
        dv_raw_rem = s1.isp_s * G0_MS2 * math.log(max(1.0, state.mass_kg) / max(1.0, s1.mf_kg))
        # Circularization/eccentricity penalty accounts for non-circular GravityTurn insertion
        circ_penalty = max(0.0, alt_err_km * 3.0 + min(0.8, abs(elems_leo.eccentricity)) * 900.0)
        dv_rem_leo = max(0.0, dv_raw_rem - (0.25 * circ_penalty if use_peglite else 1.0 * circ_penalty))
        m_leo_dry = s1.mf_kg
        m_leo_isp = s1.isp_s
        m_leo_thrust = s1.thrust_n

    if leo_achieved:
        milestones.append("LAUNCH")

    max_q_violated = max_q_seen > params.q_max_pa * 1.05
    max_q_penalty = max(0.0, (max_q_seen - params.q_max_pa) / 1_000.0) * 1.5 if max_q_violated else 0.0

    # ------------------------------------------------------------------
    # Phase M2: Hyperbolic Escape & Oberth Periapsis Burn
    # ------------------------------------------------------------------
    r_leo_now = body.radius_m + max(150_000.0, min(params.target_alt_m, state.altitude_m(body)))
    ob = hyperbolic_excess_and_oberth(r_leo_now, params.escape_v_inf_ms, body.mu_m3_s2)

    achieved_v_inf_ms = 0.0
    escaped = False
    if leo_achieved:
        if strategy == "naive_baseline":
            dv_eff = dv_rem_leo * 0.72
            if dv_eff > (ob.dv_without_oberth_ms * 0.85):
                achieved_v_inf_ms = max(250.0, dv_eff - (escape_speed(r_leo_now, body.mu_m3_s2) - circular_speed(r_leo_now, body.mu_m3_s2)))
                escaped = achieved_v_inf_ms > 200.0
        elif strategy == "prop_peglite_cbba":
            # Execute closed-loop PEG-lite escape arc from LEO periapsis (Oberth effect)
            esc_ctrl = PEGLiteMPCController(
                body=body,
                target_altitude_m=params.target_alt_m,
                max_thrust_n=m_leo_thrust * 1.5,
                isp_s=m_leo_isp,
                dry_mass_kg=m_leo_dry,
                mode="escape",
                escape_v_inf_ms=params.escape_v_inf_ms,
                horizon_s=85.0,
                rollout_steps=6,
                maxiter=10,
            )
            v_c_leo = circular_speed(r_leo_now, body.mu_m3_s2)
            # Combine remaining upper-stage delta-v with dedicated escape kick stage
            total_esc_dv = dv_rem_leo + ob.dv_oberth_ms * 0.90
            esc_mass = m_leo_dry * math.exp(min(3.5, max(0.3, total_esc_dv / max(1.0, m_leo_isp * G0_MS2))))
            esc_state = VehicleState2D.from_altitude_velocity(
                altitude_m=r_leo_now - body.radius_m,
                v_radial_ms=0.0,
                v_tangential_ms=v_c_leo,
                mass_kg=esc_mass,
                body=body,
            )
            for _ in range(140):
                if esc_state.mass_kg <= m_leo_dry + 20.0:
                    break
                cmd = esc_ctrl.step(esc_state)
                gnc_latencies_ms.append(cmd.solve_time_ms)
                pitch = 0.0 if cmd.mode == "peg_lite_escape_meco" else cmd.pitch_rad
                esc_state = step_vehicle_rk4(
                    esc_state, pitch, 1.0, dt_s=3.5,
                    max_thrust_n=m_leo_thrust * 1.5, isp_s=m_leo_isp, dry_mass_kg=m_leo_dry,
                    body=body, cd_area_m2=0.0,
                )
            esc_elems = orbital_elements_from_state(
                (esc_state.x_m, esc_state.y_m), (esc_state.vx_ms, esc_state.vy_ms), body.mu_m3_s2
            )
            if esc_elems.is_hyperbolic and esc_elems.specific_energy_j_kg > 0.0:
                escaped = True
                achieved_v_inf_ms = math.sqrt(2.0 * esc_elems.specific_energy_j_kg)
        else:
            # Finite-burn RK4 prograde escape from LEO (prop_gt_*)
            v_c_leo = circular_speed(r_leo_now, body.mu_m3_s2)
            total_esc_dv = dv_rem_leo + ob.dv_oberth_ms * 0.88
            esc_mass = m_leo_dry * math.exp(min(3.5, max(0.3, total_esc_dv / max(1.0, m_leo_isp * G0_MS2))))
            esc_state = VehicleState2D.from_altitude_velocity(
                altitude_m=r_leo_now - body.radius_m,
                v_radial_ms=0.0,
                v_tangential_ms=v_c_leo,
                mass_kg=esc_mass,
                body=body,
            )
            for _ in range(140):
                if esc_state.mass_kg <= m_leo_dry + 20.0:
                    break
                # Open-loop tangential prograde burn (no MPC pitch steering)
                esc_state = step_vehicle_rk4(
                    esc_state, 0.0, 1.0, dt_s=3.5,
                    max_thrust_n=m_leo_thrust * 1.5, isp_s=m_leo_isp, dry_mass_kg=m_leo_dry,
                    body=body, cd_area_m2=0.0,
                )
            esc_elems = orbital_elements_from_state(
                (esc_state.x_m, esc_state.y_m), (esc_state.vx_ms, esc_state.vy_ms), body.mu_m3_s2
            )
            if esc_elems.is_hyperbolic and esc_elems.specific_energy_j_kg > 0.0:
                escaped = True
                achieved_v_inf_ms = math.sqrt(2.0 * esc_elems.specific_energy_j_kg)

    if escaped:
        milestones.append("ORBITAL_ESCAPE")
    furthest_distance_km = (achieved_v_inf_ms * params.mission_horizon_s) / 1000.0 if escaped else (
        max(200.0, state.altitude_m(body) / 1000.0)
    )

    # ------------------------------------------------------------------
    # Phase M3: Aerobraking Thermal Check + Suicide Burn Landing
    # ------------------------------------------------------------------
    _ = aerobraking_thermal_profile(55_000.0, 7_800.0, body=body)
    land_state = VehicleState2D.from_altitude_velocity(
        altitude_m=2_200.0,
        v_radial_ms=-110.0,
        v_tangential_ms=28.0,
        mass_kg=6_000.0,
        body=MOON,
    )
    touchdown_speed = 99.0
    if strategy == "naive_baseline":
        for _ in range(250):
            land_state = step_vehicle_rk4(
                land_state, 0.5 * math.pi, 0.60, dt_s=0.30,
                max_thrust_n=45_000.0, isp_s=350.0, dry_mass_kg=2_000.0,
                body=MOON, cd_area_m2=0.0,
            )
            if land_state.altitude_m(MOON) <= 0.5:
                touchdown_speed = land_state.speed_ms()
                break
        if touchdown_speed > 90.0:
            touchdown_speed = land_state.speed_ms()
    else:
        sb_ctrl = SuicideBurnController(
            body=MOON,
            max_thrust_n=45_000.0,
            safety_margin=1.18,
            target_touchdown_speed_ms=0.8,
            cutoff_altitude_m=0.5,
        )
        for _ in range(380):
            cmd = sb_ctrl.step(land_state)
            gnc_latencies_ms.append(cmd.solve_time_ms)
            if land_state.altitude_m(MOON) <= 0.5 or cmd.mode == "suicide_burn_touchdown":
                touchdown_speed = land_state.speed_ms()
                break
            land_state = step_vehicle_rk4(
                land_state, cmd.pitch_rad, cmd.throttle, dt_s=0.25,
                max_thrust_n=45_000.0, isp_s=350.0, dry_mass_kg=2_000.0,
                body=MOON, cd_area_m2=0.0,
            )
        if touchdown_speed > 90.0:
            touchdown_speed = land_state.speed_ms()

    if leo_achieved and touchdown_speed <= 3.0:
        milestones.append("SAFE_RETURN")

    # ------------------------------------------------------------------
    # Phase M4: Multi-Ship ISRU Depot Contention vs Rival Bots
    # ------------------------------------------------------------------
    fleet_times_ms: List[float] = []
    delivered_mass_kg = 0.0
    archive_store = FleetArchiveStore(archive=VerifiedArchive(db_path=":memory:"))

    for w_idx, (friendly, rivals, tasks) in enumerate(params.waves):
        t_fl0 = time.perf_counter()
        # Realistic rival contention: each rival claims at most its capacity (top contested tasks)
        all_rival_bids = compute_rival_bids(rivals, tasks)
        rival_cap = sum(r.capacity for r in rivals)
        top_rival_items = sorted(all_rival_bids.items(), key=lambda kv: -kv[1])[:rival_cap]
        active_rival_bids = dict(top_rival_items)

        if strategy in ("naive_baseline", "prop_gt_greedy"):
            winners = _run_greedy_wave(friendly, rivals, tasks)
            fleet_times_ms.append((time.perf_counter() - t_fl0) * 1000.0)
            task_map = {t.task_id: t for t in tasks}
            for tid, winner in winners.items():
                if winner != "__rival__" and tid in task_map:
                    delivered_mass_kg += task_map[tid].reward * 1.15
        elif strategy == "prop_gt_hungarian":
            eligible_tasks = [
                t for t in tasks
                if any(compute_pair_utility(ag, t) > active_rival_bids.get(t.task_id, 0.0) for ag in friendly)
            ]
            res_h = assign_hungarian(friendly, eligible_tasks)
            fleet_times_ms.append(res_h.solve_time_ms)
            task_map = {t.task_id: t for t in eligible_tasks}
            ag_map = {a.agent_id: a for a in friendly}
            for aid, tids in res_h.assignments.items():
                ag = ag_map[aid]
                cx, cy, f_rem = ag.x, ag.y, ag.fuel_kg
                for tid in tids:
                    tk = task_map.get(tid)
                    if tk is None:
                        continue
                    dist = math.hypot(cx - tk.x, cy - tk.y)
                    req_f = tk.fuel_cost_kg + (dist / max(1.0, ag.speed_ms)) * 0.1
                    if f_rem + 1e-9 < req_f:
                        continue
                    f_rem -= req_f
                    cx, cy = tk.x, tk.y
                    delivered_mass_kg += tk.reward * 1.25
        else:
            res_c = run_cbba(
                friendly,
                tasks,
                max_bundle_size=2,
                rival_bids=active_rival_bids,
            )
            fleet_times_ms.append(res_c.solve_time_ms)
            archive_store.record_assignment(
                f"s12-s{seed}-w{w_idx}",
                res_c,
                milestone=len(milestones),
                cycles=w_idx + 1,
                energy_margin_kj=50.0,
                verified=True,
            )
            task_map = {t.task_id: t for t in tasks}
            for tid, winner in res_c.winners.items():
                if winner != "__rival__" and tid in task_map:
                    delivered_mass_kg += task_map[tid].reward * 1.30

    archive_entries = archive_store.count()
    archive_store.archive.close()

    if len(milestones) == 3 and delivered_mass_kg >= 1_500.0:
        milestones.append("INDUSTRY_ONLINE")

    m_count = len(milestones)
    score = (
        25.0 * float(m_count)
        + 0.01 * float(furthest_distance_km)
        + 0.05 * float(delivered_mass_kg)
        - float(max_q_penalty)
    )
    warm_gnc = gnc_latencies_ms[1:] if len(gnc_latencies_ms) > 1 else gnc_latencies_ms
    fleet_max_ms = max(fleet_times_ms) if fleet_times_ms else 0.0

    return Frontier2DEpisodeResult(
        seed=seed,
        strategy=strategy,
        milestones_count=m_count,
        milestones=tuple(milestones),
        completed=(m_count == 4),
        score=round(score, 4),
        furthest_distance_km=round(furthest_distance_km, 2),
        delivered_mass_kg=round(delivered_mass_kg, 2),
        max_q_seen_pa=round(max_q_seen, 2),
        q_max_limit_pa=round(params.q_max_pa, 2),
        max_q_violated=max_q_violated,
        max_q_penalty=round(max_q_penalty, 4),
        touchdown_speed_ms=round(touchdown_speed, 3),
        achieved_v_inf_ms=round(achieved_v_inf_ms, 2),
        propulsion_solve_ms=round(prop_solve_ms, 3),
        gnc_warm_p95_ms=round(_percentile(warm_gnc, 0.95), 4),
        fleet_solve_ms=round(fleet_max_ms, 3),
        archive_entries=archive_entries,
    )


def _holm_bonferroni(p_values: Sequence[float]) -> List[float]:
    m = len(p_values)
    indexed = sorted(enumerate(p_values), key=lambda x: x[1])
    adjusted = [1.0] * m
    prev_max = 0.0
    for rank, (orig_idx, p_val) in enumerate(indexed):
        adj = min(1.0, (m - rank) * float(p_val))
        prev_max = max(prev_max, adj)
        adjusted[orig_idx] = prev_max
    return adjusted


def run_bakeoff2(
    seeds: Sequence[int] = tuple(range(12001, 12021)),
    strategies: Sequence[str] = FRONTIER_STRATEGIES,
) -> Dict[str, Any]:
    """Run paired Bakeoff #2 across strategies and compute Wilcoxon p_Holm vs naive_baseline."""
    t0 = time.perf_counter()
    per_strategy: Dict[str, List[Frontier2DEpisodeResult]] = {s: [] for s in strategies}
    for seed in seeds:
        for strat in strategies:
            per_strategy[strat].append(run_frontier_2d_episode(int(seed), strategy=strat))

    baseline_name = "naive_baseline"
    base_scores = [r.score for r in per_strategy[baseline_name]] if baseline_name in per_strategy else []

    raw_p: Dict[str, float] = {}
    compare_names: List[str] = []
    for strat in strategies:
        if strat == baseline_name or not base_scores:
            continue
        diffs = [r.score - b for r, b in zip(per_strategy[strat], base_scores)]
        if all(abs(d) < 1e-12 for d in diffs):
            p_val = 1.0
        else:
            res_w = wilcoxon(diffs, alternative="greater")
            p_val = float(res_w.pvalue)
        raw_p[strat] = p_val
        compare_names.append(strat)

    holm_adj = _holm_bonferroni([raw_p[s] for s in compare_names]) if compare_names else []
    p_holm_map = {s: holm_adj[i] for i, s in enumerate(compare_names)}

    summary: Dict[str, Dict[str, Any]] = {}
    for strat in strategies:
        rows = per_strategy[strat]
        scores = [r.score for r in rows]
        dists = [r.furthest_distance_km for r in rows]
        deliv = [r.delivered_mass_kg for r in rows]
        prop_ms = [r.propulsion_solve_ms for r in rows]
        gnc_ms = [r.gnc_warm_p95_ms for r in rows]
        fleet_ms = [r.fleet_solve_ms for r in rows]
        comp_pct = 100.0 * sum(1 for r in rows if r.completed) / max(1, len(rows))
        maxq_rate = 100.0 * sum(1 for r in rows if r.max_q_violated) / max(1, len(rows))
        base_mean = statistics.mean(base_scores) if base_scores else 0.0
        mean_sc = statistics.mean(scores) if scores else 0.0

        summary[strat] = {
            "n_seeds": len(rows),
            "completed_pct": round(comp_pct, 2),
            "mean_score": round(mean_sc, 3),
            "median_score": round(statistics.median(scores), 3) if scores else 0.0,
            "delta_vs_naive": round(mean_sc - base_mean, 3),
            "mean_furthest_km": round(statistics.mean(dists), 2) if dists else 0.0,
            "mean_delivered_kg": round(statistics.mean(deliv), 2) if deliv else 0.0,
            "max_q_violation_pct": round(maxq_rate, 2),
            "propulsion_p95_ms": round(_percentile(prop_ms, 0.95), 3),
            "gnc_warm_p95_ms": round(_percentile(gnc_ms, 0.95), 4),
            "fleet_p95_ms": round(_percentile(fleet_ms, 0.95), 3),
            "p_wilcoxon": round(raw_p[strat], 8) if strat in raw_p else None,
            "p_holm": round(p_holm_map[strat], 8) if strat in p_holm_map else None,
        }

    return {
        "scenario_id": "S12_FRONTIER_2D",
        "seeds": list(seeds),
        "elapsed_s": round(time.perf_counter() - t0, 3),
        "summary": summary,
    }


class S12Frontier2DWorld:
    """S12_FRONTIER_2D world implementing the standard swarm_eval contract + continuous RK4 engine."""

    MILESTONES: Tuple[str, ...] = ("LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE")

    def __init__(
        self,
        match_id: str,
        seed: int,
        crn: Optional[Dict[str, random.Random]] = None,
        params: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.match_id = match_id
        self.seed = seed
        self.crn = crn or _crn_for_seed(seed)
        cfg = dict(params or {})
        self.strategy = str(cfg.get("strategy", "prop_peglite_cbba"))
        self.scenario_id = "S12_FRONTIER_2D"
        self.clock = SimClock(tick_ms=500)
        self.revision = 1
        self.support_revision = True
        self.support_idempotency = True

        self._f_params = sample_frontier_params(seed, crn=self.crn)
        self._sim_result: Optional[Frontier2DEpisodeResult] = None
        self.state: Dict[str, Any] = {
            "phase": "PRE_LAUNCH",
            "milestones": [],
            "furthest_idx": 0,
            "fuel": 100.0,
            "hull": 100,
            "vehicle_ready": False,
            "outpost_energy": 0,
            "furthest_distance_km": 0.0,
            "delivered_mass_kg": 0.0,
            "score_official": 0.0,
            "done": False,
            "success": False,
            "max_ticks": 16,
        }
        self.assets: Dict[str, AssetState] = {
            "swarm-hq": AssetState(asset_id="swarm-hq", kind="program_controller")
        }
        self.applied: Dict[str, SubmitReceipt] = {}
        self.applied_order: List[str] = []
        self.last_ack: Optional[Dict[str, Any]] = None

    def _ensure_sim(self, override_strategy: Optional[str] = None) -> Frontier2DEpisodeResult:
        strat = override_strategy or self.strategy
        if self._sim_result is None or self._sim_result.strategy != strat:
            self._sim_result = run_frontier_2d_episode(self.seed, strategy=strat, crn=self.crn)
        return self._sim_result

    def _legal_options(self) -> List[str]:
        if self.state["done"]:
            return []
        ph = self.state["phase"]
        if ph == "PRE_LAUNCH" and not self.state["vehicle_ready"]:
            return ["build_vehicle", "wait"]
        if ph == "PRE_LAUNCH":
            return ["launch", "wait"]
        if ph == "LEO":
            return ["burn_escape", "wait"]
        if ph == "DEEP_SPACE":
            return ["reenter_and_land", "wait"]
        if ph == "RETURNED":
            return ["establish_outpost", "wait"]
        return []

    def step_tick(self, n: int = 1) -> None:
        self.clock.advance_ticks(max(1, int(n)))
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
        self.revision += 1

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "episode_id": f"{self.match_id}-s{self.seed}",
            "scenario_id": self.scenario_id,
            "scenario": self.scenario_id,
            "seed": self.seed,
            "schema_rev": "swarm-rocket/1.0",
            "revision": self.revision,
            "state_rev": self.revision,
            "world_tick": self.clock.world_tick,
            "world_ts_ms": self.clock.world_ts_ms,
            "observed_at_world_ms": self.clock.world_ts_ms,
            "obs_age_ms": 0,
            "tick_ms": self.clock.tick_ms,
            "unit_id": unit_id,
            "phase": self.state["phase"],
            "milestones": list(self.state["milestones"]),
            "resources": {
                "fuel_kg": float(self.state["fuel"]),
                "energy_kwh": float(self.state["outpost_energy"]),
            },
            "reserves": {"fuel_kg": 0.0, "energy_kj": 0.0},
            "state": copy.deepcopy(self.state),
            "assets": {k: v.to_dict() for k, v in self.assets.items()},
            "legal_options": self._legal_options(),
            "last_applied_action_ids": list(self.applied_order[-10:]),
            "last_ack": copy.deepcopy(self.last_ack),
            "initial_resources": {"fuel_kg": 100.0},
            "deadline_ms": self.state["max_ticks"] * self.clock.tick_ms,
        }

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        if cmd.action_id in self.applied:
            return self.applied[cmd.action_id]
        if self.state["done"]:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                "match_finished", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )
        if cmd.expected_rev is not None and cmd.expected_rev != self.revision:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_STALE.value,
                "revision_mismatch", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )

        act = cmd.action_type
        override_strat = cmd.params.get("strategy") if isinstance(cmd.params, Mapping) else None
        sim = self._ensure_sim(override_strategy=str(override_strat) if override_strat else None)
        delta: Dict[str, Any] = {}

        if act == "build_vehicle" and self.state["phase"] == "PRE_LAUNCH" and not self.state["vehicle_ready"]:
            self.state["vehicle_ready"] = True
            delta = {"vehicle_ready": True, "propulsion_solve_ms": sim.propulsion_solve_ms}
        elif act == "launch" and self.state["phase"] == "PRE_LAUNCH" and self.state["vehicle_ready"]:
            if "LAUNCH" not in sim.milestones:
                self.state["done"] = True
                delta = {"phase": "PRE_LAUNCH", "launch_failed": True}
            else:
                self.state["fuel"] = max(25.0, self.state["fuel"] - 32.0)
                self.state["phase"] = "LEO"
                self.state["milestones"].append("LAUNCH")
                self.state["furthest_idx"] = 1
                self.state["score_official"] = round(25.0 - sim.max_q_penalty, 4)
                delta = {"phase": "LEO", "milestone": "LAUNCH"}
        elif act == "burn_escape" and self.state["phase"] == "LEO":
            self.state["fuel"] = max(12.0, self.state["fuel"] - 24.0)
            self.state["phase"] = "DEEP_SPACE"
            self.state["furthest_distance_km"] = sim.furthest_distance_km
            if "ORBITAL_ESCAPE" in sim.milestones:
                self.state["milestones"].append("ORBITAL_ESCAPE")
                self.state["furthest_idx"] = 2
            self.state["score_official"] = round(
                25.0 * len(self.state["milestones"]) + 0.01 * sim.furthest_distance_km - sim.max_q_penalty,
                4,
            )
            delta = {"phase": "DEEP_SPACE", "furthest_distance_km": sim.furthest_distance_km}
        elif act == "reenter_and_land" and self.state["phase"] == "DEEP_SPACE":
            self.state["fuel"] = max(5.0, self.state["fuel"] - 8.0)
            self.state["phase"] = "RETURNED"
            if "SAFE_RETURN" in sim.milestones:
                self.state["milestones"].append("SAFE_RETURN")
                self.state["furthest_idx"] = 3
            self.state["score_official"] = round(
                25.0 * len(self.state["milestones"]) + 0.01 * sim.furthest_distance_km - sim.max_q_penalty,
                4,
            )
            delta = {"phase": "RETURNED", "touchdown_speed_ms": sim.touchdown_speed_ms}
        elif act == "establish_outpost" and self.state["phase"] == "RETURNED":
            self.state["outpost_energy"] = 10
            self.state["phase"] = "INDUSTRIAL"
            self.state["delivered_mass_kg"] = sim.delivered_mass_kg
            if "INDUSTRY_ONLINE" in sim.milestones:
                self.state["milestones"].append("INDUSTRY_ONLINE")
                self.state["furthest_idx"] = 4
            self.state["score_official"] = sim.score
            self.state["success"] = sim.completed
            self.state["done"] = True
            delta = {
                "phase": "INDUSTRIAL",
                "outpost_energy": 10,
                "energy_kj_delta": 10.0 * ENERGY_KWH_TO_KJ,
                "score_official": sim.score,
            }
        elif act == "wait":
            delta = {"wait": 1}
        else:
            return SubmitReceipt(
                self.match_id, cmd.action_id, AckStatus.REJECTED_INVALID.value,
                f"illegal:{act}", self.revision, self.clock.world_tick, self.clock.world_ts_ms,
            )

        self.clock.advance_ticks(1)
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
        self.revision += 1
        self.applied_order.append(cmd.action_id)
        rec = SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            server_revision=self.revision,
            server_world_tick=self.clock.world_tick,
            ack_ts_ms=self.clock.world_ts_ms,
            applied_delta=delta,
        )
        self.applied[cmd.action_id] = rec
        self.last_ack = rec.to_dict()
        return rec


__all__ = [
    "FRONTIER_STRATEGIES",
    "Frontier2DScenarioParams",
    "Frontier2DEpisodeResult",
    "sample_frontier_params",
    "run_frontier_2d_episode",
    "run_bakeoff2",
    "S12Frontier2DWorld",
]
