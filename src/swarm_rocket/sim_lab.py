"""Deterministic stdlib-first simulator for Scenarios A, B1, B2, and C."""

from __future__ import annotations

import argparse
import copy
import json
import os
import random
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from .contracts import (
    AckStatus,
    ActionCommand,
    ActionProposal,
    AssetAvailability,
    AssetState,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    SubmitReceipt,
)


class SimEngineProtocol(Protocol):
    """Optional external simulation engine hook (default SIM_ENGINE=stdlib)."""

    def step(self, world: Any, dt_ms: int) -> None: ...


@dataclass
class SimClock:
    world_tick: int = 0
    tick_ms: int = 1000
    world_ts_ms: int = 0

    def advance_ticks(self, n: int = 1) -> None:
        if n < 0:
            raise ValueError(f"Cannot advance negative ticks: {n}")
        self.world_tick += n
        self.world_ts_ms = self.world_tick * self.tick_ms

    def advance_ms(self, dt_ms: int) -> int:
        if dt_ms < 0:
            raise ValueError(f"Cannot advance negative ms: {dt_ms}")
        self.world_ts_ms += dt_ms
        new_tick = self.world_ts_ms // self.tick_ms
        delta = new_tick - self.world_tick
        self.world_tick = new_tick
        return delta


class ScenarioAMilestones:
    """Turn-based milestone mission (LAUNCH -> ORBITAL_ESCAPE -> SAFE_RETURN -> INDUSTRY_ONLINE)."""

    MILESTONES: Tuple[str, ...] = ("LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE")

    def __init__(self, match_id: str, seed: int, engine: Optional[SimEngineProtocol] = None):
        self.match_id = match_id
        self.seed = seed
        self.engine = engine
        self.rng = random.Random(seed)
        self.clock = SimClock(tick_ms=1000)
        self.revision = 1
        self.launch_fuel_cost = self.rng.randint(35, 45)
        self.escape_fuel_cost = self.rng.randint(25, 35)
        self.return_fuel_cost = self.rng.randint(10, 15)
        self.state: Dict[str, Any] = {
            "phase": "PRE_LAUNCH",
            "milestones": [],
            "furthest_idx": 0,
            "fuel": 100.0,
            "hull": 100,
            "vehicle_ready": False,
            "outpost_energy": 0,
            "done": False,
            "success": False,
            "max_ticks": 12,
        }
        self.assets: Dict[str, AssetState] = {
            "swarm-hq": AssetState(asset_id="swarm-hq", kind="program_controller")
        }
        self.applied: Dict[str, SubmitReceipt] = {}
        self.applied_order: List[str] = []
        self.last_ack: Optional[Dict[str, Any]] = None

    def observe(self, unit_id: str = "commander-1") -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "episode_id": f"{self.match_id}-s{self.seed}",
            "scenario_id": "ScenarioA",
            "scenario": "A_turn_based",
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
            "telemetry": None,
            "deadline_ms": self.state["max_ticks"] * self.clock.tick_ms,
        }

    def _legal_options(self) -> List[str]:
        if self.state["done"]:
            return []
        phase = self.state["phase"]
        if phase == "PRE_LAUNCH" and not self.state["vehicle_ready"]:
            return ["build_vehicle", "wait"]
        if phase == "PRE_LAUNCH":
            return ["launch", "wait"]
        if phase == "LEO":
            return ["burn_escape", "wait"]
        if phase == "DEEP_SPACE":
            return ["reenter_and_land", "wait"]
        if phase == "RETURNED":
            return ["establish_outpost", "wait"]
        return []

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        if cmd.action_id in self.applied:
            return self.applied[cmd.action_id]
        if self.state["done"]:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code="match_finished",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        if cmd.expected_rev is not None and cmd.expected_rev != self.revision:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_STALE.value,
                reason_code="revision_mismatch",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        if cmd.asset_id not in self.assets:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code="unknown_asset",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )

        act = cmd.action_type
        delta: Dict[str, Any] = {}
        if act == "build_vehicle" and self.state["phase"] == "PRE_LAUNCH" and not self.state["vehicle_ready"]:
            self.state["vehicle_ready"] = True
            delta = {"vehicle_ready": True}
        elif (
            act == "launch"
            and self.state["phase"] == "PRE_LAUNCH"
            and self.state["vehicle_ready"]
            and self.state["fuel"] >= self.launch_fuel_cost
        ):
            self.state["fuel"] -= self.launch_fuel_cost
            self.state["phase"] = "LEO"
            self.state["milestones"].append("LAUNCH")
            self.state["furthest_idx"] = 1
            delta = {"phase": "LEO", "fuel_kg_delta": -float(self.launch_fuel_cost), "milestone": "LAUNCH"}
        elif act == "burn_escape" and self.state["phase"] == "LEO" and self.state["fuel"] >= self.escape_fuel_cost:
            self.state["fuel"] -= self.escape_fuel_cost
            self.state["phase"] = "DEEP_SPACE"
            self.state["milestones"].append("ORBITAL_ESCAPE")
            self.state["furthest_idx"] = 2
            delta = {
                "phase": "DEEP_SPACE",
                "fuel_kg_delta": -float(self.escape_fuel_cost),
                "milestone": "ORBITAL_ESCAPE",
            }
        elif (
            act == "reenter_and_land"
            and self.state["phase"] == "DEEP_SPACE"
            and self.state["fuel"] >= self.return_fuel_cost
        ):
            self.state["fuel"] -= self.return_fuel_cost
            self.state["hull"] = max(10, self.state["hull"] - self.rng.randint(5, 15))
            self.state["phase"] = "RETURNED"
            self.state["milestones"].append("SAFE_RETURN")
            self.state["furthest_idx"] = 3
            delta = {
                "phase": "RETURNED",
                "fuel_kg_delta": -float(self.return_fuel_cost),
                "milestone": "SAFE_RETURN",
            }
        elif act == "establish_outpost" and self.state["phase"] == "RETURNED":
            self.state["outpost_energy"] = 10
            self.state["phase"] = "INDUSTRIAL"
            self.state["milestones"].append("INDUSTRY_ONLINE")
            self.state["furthest_idx"] = 4
            self.state["success"] = True
            self.state["done"] = True
            delta = {
                "phase": "INDUSTRIAL",
                "outpost_energy": 10,
                "energy_kj_delta": 10.0 * ENERGY_KWH_TO_KJ,
                "milestone": "INDUSTRY_ONLINE",
            }
        elif act == "wait":
            delta = {"wait": 1}
        else:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code=f"illegal:{act}",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )

        self.clock.advance_ticks(1)
        if self.clock.world_tick >= self.state["max_ticks"] and not self.state["done"]:
            self.state["done"] = True
        self.revision += 1
        assert self.state["fuel"] >= 0
        assert tuple(self.state["milestones"]) == self.MILESTONES[: len(self.state["milestones"])]

        self.applied_order.append(cmd.action_id)
        rec = SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            reason_code=None,
            server_revision=self.revision,
            server_world_tick=self.clock.world_tick,
            ack_ts_ms=self.clock.world_ts_ms,
            applied_delta=delta,
        )
        self.applied[cmd.action_id] = rec
        self.last_ack = rec.to_dict()
        return rec


class ScenarioBSharedClock:
    """Shared-clock scenario (B1: 1Hz turn-like launch window, B2: 5Hz continuous ascent)."""

    def __init__(
        self,
        match_id: str,
        seed: int,
        variant: str = "B2",
        support_revision: bool = True,
        support_idempotency: bool = True,
        competitor_events: Optional[List[Dict[str, Any]]] = None,
    ):
        if variant not in ("B1", "B2"):
            raise ValueError(f"Unsupported ScenarioB variant: {variant!r}")
        self.match_id = match_id
        self.seed = seed
        self.variant = variant
        self.support_revision = support_revision
        self.support_idempotency = support_idempotency
        self.competitor_events = list(competitor_events or [])
        self.rng = random.Random(seed)
        self.clock = SimClock(tick_ms=200 if variant == "B2" else 1000)
        self.revision = 1
        self.window_open_tick = self.rng.randint(5, 10) if variant == "B2" else self.rng.randint(2, 4)
        self.window_close_tick = self.window_open_tick + (15 if variant == "B2" else 4)
        self.max_ticks = 60 if variant == "B2" else 15
        self.max_obs_age_ms = 600 if variant == "B2" else 2000
        self.state: Dict[str, Any] = {
            "phase": "PAD_READY",
            "milestones": [],
            "fuel": 100.0,
            "pad_locked_by": None,
            "window_open_tick": self.window_open_tick,
            "window_close_tick": self.window_close_tick,
            "done": False,
            "success": False,
            "max_ticks": self.max_ticks,
        }
        self.telemetry: Dict[str, Any] = {
            "altitude_km": 0.0,
            "velocity_kms": 0.0,
            "thermal_c": 22.0,
            "bus_voltage_v": 28.0,
            "propellant_kg": 1000.0,
        }
        self.assets: Dict[str, AssetState] = {
            "ground-station-1": AssetState(asset_id="ground-station-1", kind="pad_control"),
            "rocket-1": AssetState(asset_id="rocket-1", kind="launch_vehicle"),
        }
        self.applied: Dict[str, SubmitReceipt] = {}
        self.applied_order: List[str] = []
        self.last_ack: Optional[Dict[str, Any]] = None

    def advance_world(self, dt_ms: int) -> None:
        ticks = self.clock.advance_ms(dt_ms)
        for step_idx in range(ticks):
            tick_now = self.clock.world_tick - (ticks - 1 - step_idx)
            for key, a in list(self.assets.items()):
                if a.availability == AssetAvailability.COOLDOWN.value and tick_now >= a.cooldown_until_tick:
                    self.assets[key] = replace(a, availability=AssetAvailability.IDLE.value)
            for ev in self.competitor_events:
                if ev.get("tick") == tick_now:
                    self.revision += 1
                    if "pad_locked_by" in ev:
                        self.state["pad_locked_by"] = ev["pad_locked_by"]
            if self.state["phase"] == "ASCENT":
                self.telemetry["altitude_km"] = round(self.telemetry["altitude_km"] + 18.5, 2)
                self.telemetry["velocity_kms"] = round(self.telemetry["velocity_kms"] + 1.25, 2)
                self.telemetry["propellant_kg"] = round(max(0.0, self.telemetry["propellant_kg"] - 85.0), 2)
                self.telemetry["thermal_c"] = round(self.telemetry["thermal_c"] + 6.0, 2)
                self.revision += 1
                if self.telemetry["altitude_km"] >= 90.0 and "LAUNCH" not in self.state["milestones"]:
                    self.state["milestones"].append("LAUNCH")
                    self.state["phase"] = "LEO"
                    self.assets["rocket-1"] = replace(
                        self.assets["rocket-1"],
                        availability=AssetAvailability.IDLE.value,
                    )
            if (
                not self.state["done"]
                and self.state["phase"] == "PAD_READY"
                and tick_now > self.window_close_tick
            ):
                self.state["done"] = True
                self.state["success"] = False
                self.state["failure_reason"] = "launch_window_missed"
            if not self.state["done"] and tick_now >= self.max_ticks:
                self.state["done"] = True

    def step_tick(self, n: int = 1) -> None:
        self.advance_world(n * self.clock.tick_ms)

    def observe(self, unit_id: str = "flight-ctrl-1") -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "episode_id": f"{self.match_id}-s{self.seed}",
            "scenario_id": f"Scenario{self.variant}",
            "scenario": f"B_shared_{self.variant}",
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
                "propellant_kg": float(self.telemetry["propellant_kg"]),
            },
            "reserves": {"fuel_kg": 0.0},
            "state": copy.deepcopy(self.state),
            "assets": {k: v.to_dict() for k, v in self.assets.items()},
            "legal_options": self._legal_options(),
            "last_applied_action_ids": list(self.applied_order[-10:]) if self.support_idempotency else [],
            "last_ack": copy.deepcopy(self.last_ack) if self.support_idempotency else None,
            "telemetry": copy.deepcopy(self.telemetry) if self.variant == "B2" else None,
            "deadline_ms": self.max_ticks * self.clock.tick_ms,
        }

    def _legal_options(self) -> List[str]:
        if self.state["done"]:
            return []
        opts: List[str] = []
        if self.state["phase"] == "PAD_READY" and self.state["pad_locked_by"] is None:
            opts.append("lock_pad")
        if (
            self.state["phase"] == "PAD_READY"
            and self.state["pad_locked_by"] is not None
            and self.window_open_tick <= self.clock.world_tick <= self.window_close_tick
        ):
            opts.append("ignite_stage")
        if self.state["phase"] == "LEO":
            opts.append("burn_escape")
        return opts

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        if self.support_idempotency and cmd.action_id in self.applied:
            return self.applied[cmd.action_id]
        if self.state["done"]:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code="match_finished",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        if self.clock.world_tick > cmd.expires_at_tick or (
            cmd.expires_at_ms > 0 and self.clock.world_ts_ms > cmd.expires_at_ms
        ):
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_STALE.value,
                reason_code="expired_action",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        if self.support_revision and cmd.expected_rev is not None and cmd.expected_rev != self.revision:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_STALE.value,
                reason_code="revision_mismatch",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        asset = self.assets.get(cmd.asset_id)
        if asset is None:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code="unknown_asset",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        if asset.availability != AssetAvailability.IDLE.value:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_CONFLICT.value,
                reason_code="asset_unavailable",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )

        delta: Dict[str, Any] = {}
        if (
            cmd.action_type == "lock_pad"
            and cmd.asset_id == "ground-station-1"
            and self.state["pad_locked_by"] is None
        ):
            self.state["pad_locked_by"] = cmd.unit_id
            self.assets[cmd.asset_id] = replace(
                asset,
                availability=AssetAvailability.COOLDOWN.value,
                cooldown_until_tick=self.clock.world_tick + 1,
            )
            delta = {"pad_locked_by": cmd.unit_id}
        elif (
            cmd.action_type == "ignite_stage"
            and cmd.asset_id == "rocket-1"
            and self.state["phase"] == "PAD_READY"
        ):
            if self.state["pad_locked_by"] != cmd.unit_id:
                return SubmitReceipt(
                    match_id=self.match_id,
                    action_id=cmd.action_id,
                    state=AckStatus.REJECTED_CONFLICT.value,
                    reason_code="pad_not_locked",
                    server_revision=self.revision,
                    server_world_tick=self.clock.world_tick,
                    ack_ts_ms=self.clock.world_ts_ms,
                )
            if not (self.window_open_tick <= self.clock.world_tick <= self.window_close_tick):
                return SubmitReceipt(
                    match_id=self.match_id,
                    action_id=cmd.action_id,
                    state=AckStatus.REJECTED_CONFLICT.value,
                    reason_code="outside_launch_window",
                    server_revision=self.revision,
                    server_world_tick=self.clock.world_tick,
                    ack_ts_ms=self.clock.world_ts_ms,
                )
            if self.state["fuel"] < 40.0:
                return SubmitReceipt(
                    match_id=self.match_id,
                    action_id=cmd.action_id,
                    state=AckStatus.REJECTED_CONFLICT.value,
                    reason_code="insufficient_fuel",
                    server_revision=self.revision,
                    server_world_tick=self.clock.world_tick,
                    ack_ts_ms=self.clock.world_ts_ms,
                )
            self.state["fuel"] -= 40.0
            if self.variant == "B2":
                self.state["phase"] = "ASCENT"
                self.assets[cmd.asset_id] = replace(asset, availability=AssetAvailability.BUSY.value)
                delta = {"phase": "ASCENT", "fuel_kg_delta": -40.0}
            else:
                self.state["phase"] = "LEO"
                if "LAUNCH" not in self.state["milestones"]:
                    self.state["milestones"].append("LAUNCH")
                delta = {"phase": "LEO", "fuel_kg_delta": -40.0, "milestone": "LAUNCH"}
        elif (
            cmd.action_type == "burn_escape"
            and cmd.asset_id == "rocket-1"
            and self.state["phase"] == "LEO"
        ):
            if self.state["fuel"] < 30.0:
                return SubmitReceipt(
                    match_id=self.match_id,
                    action_id=cmd.action_id,
                    state=AckStatus.REJECTED_CONFLICT.value,
                    reason_code="insufficient_fuel",
                    server_revision=self.revision,
                    server_world_tick=self.clock.world_tick,
                    ack_ts_ms=self.clock.world_ts_ms,
                )
            self.state["fuel"] -= 30.0
            self.state["phase"] = "DEEP_SPACE"
            if "ORBITAL_ESCAPE" not in self.state["milestones"]:
                self.state["milestones"].append("ORBITAL_ESCAPE")
            self.state["success"] = True
            self.state["done"] = True
            delta = {"phase": "DEEP_SPACE", "fuel_kg_delta": -30.0, "milestone": "ORBITAL_ESCAPE"}
        else:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code="illegal_action",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )

        self.revision += 1
        self.applied_order.append(cmd.action_id)
        rec = SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            reason_code=None,
            server_revision=self.revision,
            server_world_tick=self.clock.world_tick,
            ack_ts_ms=self.clock.world_ts_ms,
            applied_delta=delta,
        )
        self.applied[cmd.action_id] = rec
        if self.support_idempotency:
            self.last_ack = rec.to_dict()
        return rec


class ScenarioCIndustrialOps:
    """Multi-role industrial chain with solar recharge, fault injection, and sustained output."""

    def __init__(self, match_id: str, seed: int, support_revision: bool = True, support_idempotency: bool = True):
        self.match_id = match_id
        self.seed = seed
        self.support_revision = support_revision
        self.support_idempotency = support_idempotency
        self.rng = random.Random(seed)
        self.clock = SimClock(tick_ms=1000)
        self.revision = 1
        self.fault_trigger_tick = self.rng.randint(3, 5)
        self.solar_output = self.rng.choice([4, 5])
        self.state: Dict[str, Any] = {
            "phase": "INDUSTRIAL_OPS",
            "energy": 6,
            "energy_cap": 20,
            "ore": 4,
            "refined": 2,
            "parts": 1,
            "solar_arrays": 1,
            "sustained_ticks": 0,
            "sustained_target": 5,
            "parts_produced_this_tick": 0,
            "total_parts_produced": 0,
            "done": False,
            "success": False,
            "max_ticks": 25,
        }
        self.assets: Dict[str, AssetState] = {
            "solar-1": AssetState(asset_id="solar-1", kind="power"),
            "miner-1": AssetState(asset_id="miner-1", kind="miner"),
            "refinery-1": AssetState(asset_id="refinery-1", kind="refinery"),
            "fab-1": AssetState(asset_id="fab-1", kind="fabricator"),
        }
        self.applied: Dict[str, SubmitReceipt] = {}
        self.applied_order: List[str] = []
        self.last_ack: Optional[Dict[str, Any]] = None

    def observe(self, unit_id: str = "coordinator") -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "episode_id": f"{self.match_id}-s{self.seed}",
            "scenario_id": "ScenarioC",
            "scenario": "C_industrial_ops",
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
            "milestones": self._milestones_from_progress(),
            "resources": {
                "energy_kwh": float(self.state["energy"]),
                "energy_cap_kwh": float(self.state["energy_cap"]),
                "ore": float(self.state["ore"]),
                "refined": float(self.state["refined"]),
                "parts": float(self.state["parts"]),
                "solar_arrays": float(self.state["solar_arrays"]),
            },
            "reserves": {"energy_kj": ENERGY_KWH_TO_KJ},
            "state": copy.deepcopy(self.state),
            "assets": {k: v.to_dict() for k, v in self.assets.items()},
            "legal_options": self._legal_options(),
            "last_applied_action_ids": list(self.applied_order[-10:]) if self.support_idempotency else [],
            "last_ack": copy.deepcopy(self.last_ack) if self.support_idempotency else None,
            "telemetry": None,
            "deadline_ms": self.state["max_ticks"] * self.clock.tick_ms,
        }

    def _milestones_from_progress(self) -> List[str]:
        if self.state["success"]:
            return ["M1", "M2", "M3", "M4"]
        s_ticks = int(self.state["sustained_ticks"])
        if s_ticks >= 3:
            return ["M1", "M2", "M3"]
        if s_ticks >= 2:
            return ["M1", "M2"]
        if s_ticks >= 1 or int(self.state["total_parts_produced"]) >= 1:
            return ["M1"]
        return []

    def _legal_options(self) -> List[str]:
        if self.state["done"]:
            return []
        opts: List[str] = []
        if self.state["energy"] >= 2:
            opts.append("mine_ore")
        if self.state["energy"] >= 3 and self.state["ore"] >= 2:
            opts.append("refine_ore")
        if (
            self.assets["fab-1"].availability == AssetAvailability.IDLE.value
            and self.state["energy"] >= 3
            and self.state["refined"] >= 1
        ):
            opts.append("fabricate_part")
        if (
            self.assets["fab-1"].availability == AssetAvailability.IDLE.value
            and self.state["energy"] >= 4
            and self.state["parts"] >= 2
        ):
            opts.append("expand_solar")
        if (
            self.assets["fab-1"].availability == AssetAvailability.FAULTED.value
            and self.state["energy"] >= 2
            and self.state["parts"] >= 1
        ):
            opts.append("repair_asset")
        return opts

    def step_tick(self) -> None:
        if self.state["parts_produced_this_tick"] >= 1 and self.state["energy"] >= 1:
            self.state["sustained_ticks"] += 1
        else:
            self.state["sustained_ticks"] = 0
        self.state["parts_produced_this_tick"] = 0
        self.clock.advance_ticks(1)
        self.state["energy"] = min(
            self.state["energy_cap"],
            self.state["energy"] + self.state["solar_arrays"] * self.solar_output,
        )
        if self.clock.world_tick == self.fault_trigger_tick:
            fab = self.assets["fab-1"]
            self.assets["fab-1"] = AssetState(
                asset_id=fab.asset_id,
                kind=fab.kind,
                availability=AssetAvailability.FAULTED.value,
                cooldown_until_tick=fab.cooldown_until_tick,
                fault_code="THERMAL_GUIDE_DRIFT",
                health=0.54,
                thermal_drift_mm=0.42,
                capacity=fab.capacity,
            )
        if self.state["sustained_ticks"] >= self.state["sustained_target"]:
            self.state["success"] = True
            self.state["done"] = True
        elif self.clock.world_tick >= self.state["max_ticks"]:
            self.state["done"] = True
        self.revision += 1

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        if self.support_idempotency and cmd.action_id in self.applied:
            return self.applied[cmd.action_id]
        if self.state["done"]:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code="match_finished",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        if self.support_revision and cmd.expected_rev is not None and cmd.expected_rev != self.revision:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_STALE.value,
                reason_code="revision_mismatch",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        asset = self.assets.get(cmd.asset_id)
        if asset is None:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_INVALID.value,
                reason_code="unknown_asset",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )
        if cmd.action_type != "repair_asset" and asset.availability != AssetAvailability.IDLE.value:
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.REJECTED_CONFLICT.value,
                reason_code=f"asset_unavailable:{asset.availability}",
                server_revision=self.revision,
                server_world_tick=self.clock.world_tick,
                ack_ts_ms=self.clock.world_ts_ms,
            )

        delta: Dict[str, Any] = {}
        if cmd.action_type == "mine_ore":
            if self.state["energy"] < 2:
                return SubmitReceipt(
                    self.match_id,
                    cmd.action_id,
                    AckStatus.REJECTED_CONFLICT.value,
                    "insufficient_energy",
                    self.revision,
                    self.clock.world_tick,
                    self.clock.world_ts_ms,
                )
            self.state["energy"] -= 2
            self.state["ore"] += 3
            delta = {"energy_delta": -2, "energy_kj_delta": -2 * ENERGY_KWH_TO_KJ, "ore_delta": 3}
        elif cmd.action_type == "refine_ore":
            if self.state["energy"] < 3 or self.state["ore"] < 2:
                return SubmitReceipt(
                    self.match_id,
                    cmd.action_id,
                    AckStatus.REJECTED_CONFLICT.value,
                    "insufficient_energy_or_ore",
                    self.revision,
                    self.clock.world_tick,
                    self.clock.world_ts_ms,
                )
            self.state["energy"] -= 3
            self.state["ore"] -= 2
            self.state["refined"] += 2
            delta = {
                "energy_delta": -3,
                "energy_kj_delta": -3 * ENERGY_KWH_TO_KJ,
                "ore_delta": -2,
                "refined_delta": 2,
            }
        elif cmd.action_type == "fabricate_part":
            if self.state["energy"] < 3 or self.state["refined"] < 1:
                reason = "insufficient_energy" if self.state["energy"] < 3 else "insufficient_refined"
                return SubmitReceipt(
                    self.match_id,
                    cmd.action_id,
                    AckStatus.REJECTED_CONFLICT.value,
                    reason,
                    self.revision,
                    self.clock.world_tick,
                    self.clock.world_ts_ms,
                )
            self.state["energy"] -= 3
            self.state["refined"] -= 1
            self.state["parts"] += 1
            self.state["parts_produced_this_tick"] += 1
            self.state["total_parts_produced"] += 1
            delta = {
                "energy_delta": -3,
                "energy_kj_delta": -3 * ENERGY_KWH_TO_KJ,
                "refined_delta": -1,
                "parts_delta": 1,
            }
        elif cmd.action_type == "expand_solar":
            if self.state["energy"] < 4 or self.state["parts"] < 2:
                return SubmitReceipt(
                    self.match_id,
                    cmd.action_id,
                    AckStatus.REJECTED_CONFLICT.value,
                    "insufficient_energy_or_parts",
                    self.revision,
                    self.clock.world_tick,
                    self.clock.world_ts_ms,
                )
            self.state["energy"] -= 4
            self.state["parts"] -= 2
            self.state["solar_arrays"] += 1
            delta = {
                "energy_delta": -4,
                "energy_kj_delta": -4 * ENERGY_KWH_TO_KJ,
                "parts_delta": -2,
                "solar_arrays": self.state["solar_arrays"],
            }
        elif cmd.action_type == "repair_asset":
            if self.state["energy"] < 2 or self.state["parts"] < 1:
                return SubmitReceipt(
                    self.match_id,
                    cmd.action_id,
                    AckStatus.REJECTED_CONFLICT.value,
                    "insufficient_energy_or_parts",
                    self.revision,
                    self.clock.world_tick,
                    self.clock.world_ts_ms,
                )
            self.state["energy"] -= 2
            self.state["parts"] -= 1
            self.assets[cmd.asset_id] = AssetState(
                asset_id=asset.asset_id,
                kind=asset.kind,
                availability=AssetAvailability.IDLE.value,
                cooldown_until_tick=0,
                fault_code=None,
                health=0.94,
                thermal_drift_mm=0.02,
                capacity=asset.capacity,
            )
            delta = {
                "repaired_asset": cmd.asset_id,
                "energy_delta": -2,
                "energy_kj_delta": -2 * ENERGY_KWH_TO_KJ,
                "parts_delta": -1,
            }
        else:
            return SubmitReceipt(
                self.match_id,
                cmd.action_id,
                AckStatus.REJECTED_INVALID.value,
                "illegal",
                self.revision,
                self.clock.world_tick,
                self.clock.world_ts_ms,
            )

        self.revision += 1
        self.applied_order.append(cmd.action_id)
        rec = SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            reason_code=None,
            server_revision=self.revision,
            server_world_tick=self.clock.world_tick,
            ack_ts_ms=self.clock.world_ts_ms,
            applied_delta=delta,
        )
        self.applied[cmd.action_id] = rec
        if self.support_idempotency:
            self.last_ack = rec.to_dict()
        return rec


def milestone_policy(obs: ObservationEnvelope) -> Optional[ActionProposal]:
    """Deterministic fallback policy for Scenario A milestones."""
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
    return ActionProposal(
        proposal_id=f"prop-{obs.match_id}-r{obs.state_rev}-{act}",
        origin=obs.unit_id,
        asset_id="swarm-hq",
        action_type=act,
        params={},
        resource_req={},
        precondition={"phase": phase},
        expected_rev=obs.state_rev,
        expires_at_tick=obs.world_tick + 2,
        ttl_ms=2000,
        priority=90,
        expected_post={},
    )


def run_scenario_a_deterministic(
    seed: int = 42,
    variant: str = "V1_RULES_FSM",
    out_path: Optional[str] = None,
) -> Dict[str, Any]:
    """Run Scenario A deterministically through SwarmAdapter + LocalSimTransport and emit JSONL."""
    from .adapter import SwarmAdapter
    from .transports.local_sim import LocalSimTransport

    match_id = f"match-A-{seed}"
    world = ScenarioAMilestones(match_id=match_id, seed=seed)
    transport = LocalSimTransport(world)
    adapter = SwarmAdapter(transport, tick_ms=1000, max_obs_age_ms=2000)

    trace_records: List[Dict[str, Any]] = []
    verifier_violations = 0
    step = 0

    while not world.state["done"] and step < 20:
        obs = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
        prop = milestone_policy(obs)
        if prop is None:
            break
        cmd, rej = adapter.validate(obs, prop, current_world_ms=world.clock.world_ts_ms)
        if rej is not None or cmd is None:
            verifier_violations += 1
            trace_records.append(
                {
                    "event": "local_reject",
                    "step": step,
                    "world_tick": obs.world_tick,
                    "state_rev": obs.state_rev,
                    "reason": rej.reason_code if rej else "unknown",
                }
            )
            break
        receipt = adapter.submit(cmd)
        next_obs = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
        outcomes = adapter.reconcile(next_obs)
        trace_records.append(
            {
                "event": "step",
                "step": step,
                "action_id": cmd.action_id,
                "action_type": cmd.action_type,
                "base_rev": obs.state_rev,
                "new_rev": next_obs.state_rev,
                "world_tick": next_obs.world_tick,
                "ack_status": receipt.state,
                "reconcile_state": outcomes[0].state if outcomes else None,
                "phase": next_obs.phase,
                "milestones": list(next_obs.milestones),
                "resources": dict(next_obs.resources),
            }
        )
        step += 1

    final_obs = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
    summary = {
        "event": "summary",
        "scenario": "A",
        "seed": seed,
        "variant": variant,
        "match_id": match_id,
        "state_rev": final_obs.state_rev,
        "world_tick": final_obs.world_tick,
        "final_milestone": len(final_obs.milestones),
        "milestones": list(final_obs.milestones),
        "success": bool(world.state["success"]),
        "verifier_violations": verifier_violations,
        "resources": dict(final_obs.resources),
    }
    trace_records.append(summary)

    if out_path is not None:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as f:
            for rec in trace_records:
                f.write(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Swarm-rocket deterministic simulator CLI")
    parser.add_argument("--scenario", default="A", choices=["A", "B1", "B2", "C"])
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--variant", default="V1_RULES_FSM")
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    if args.scenario == "A":
        summary = run_scenario_a_deterministic(seed=args.seed, variant=args.variant, out_path=args.out)
        print(json.dumps(summary, sort_keys=True))
        return 0 if summary["success"] else 1

    if args.scenario in ("B1", "B2"):
        from .adapter import SwarmAdapter
        from .transports.local_sim import LocalSimTransport

        world = ScenarioBSharedClock(f"match-{args.scenario}-{args.seed}", seed=args.seed, variant=args.scenario)
        adapter = SwarmAdapter(
            LocalSimTransport(world),
            tick_ms=world.clock.tick_ms,
            max_obs_age_ms=world.max_obs_age_ms,
        )
        world.advance_world(world.window_open_tick * world.clock.tick_ms)
        obs = adapter.observe("flight-ctrl-1", current_world_ms=world.clock.world_ts_ms)
        c1, _ = adapter.validate(
            obs,
            ActionProposal("p1", "flight-ctrl-1", "ground-station-1", "lock_pad", expected_rev=obs.state_rev),
            world.clock.world_ts_ms,
        )
        if c1:
            adapter.submit(c1)
        obs = adapter.observe("flight-ctrl-1", current_world_ms=world.clock.world_ts_ms)
        c2, _ = adapter.validate(
            obs,
            ActionProposal("p2", "flight-ctrl-1", "rocket-1", "ignite_stage", expected_rev=obs.state_rev),
            world.clock.world_ts_ms,
        )
        if c2:
            adapter.submit(c2)
        if args.scenario == "B2":
            for _ in range(5):
                world.advance_world(world.clock.tick_ms)
        obs = adapter.observe("flight-ctrl-1", current_world_ms=world.clock.world_ts_ms)
        c3, _ = adapter.validate(
            obs,
            ActionProposal("p3", "flight-ctrl-1", "rocket-1", "burn_escape", expected_rev=obs.state_rev),
            world.clock.world_ts_ms,
        )
        if c3:
            adapter.submit(c3)
        summary = {
            "event": "summary",
            "scenario": args.scenario,
            "seed": args.seed,
            "variant": args.variant,
            "success": bool(world.state["success"]),
            "milestones": list(world.state["milestones"]),
        }
        if args.out:
            out = Path(args.out)
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8")
        print(json.dumps(summary, sort_keys=True))
        return 0 if summary["success"] else 1

    # Scenario C smoke run
    from .adapter import SwarmAdapter
    from .transports.local_sim import LocalSimTransport

    wc = ScenarioCIndustrialOps(f"match-C-{args.seed}", seed=args.seed)
    adc = SwarmAdapter(LocalSimTransport(wc), tick_ms=wc.clock.tick_ms, max_obs_age_ms=2000)
    steps = 0
    while not wc.state["done"] and steps < 30:
        o = adc.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        if (
            o.assets["fab-1"].availability == AssetAvailability.FAULTED.value
            and o.resources.get("energy_kj", 0.0) >= 2 * ENERGY_KWH_TO_KJ
            and o.resources.get("parts", 0.0) >= 1
        ):
            c, _ = adc.validate(
                o,
                ActionProposal(f"rep-{steps}", "role_maintenance", "fab-1", "repair_asset", expected_rev=o.state_rev),
                wc.clock.world_ts_ms,
            )
            if c:
                adc.submit(c)
                o = adc.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        if (
            o.resources.get("solar_arrays", 0.0) < 2
            and o.resources.get("parts", 0.0) >= 3
            and o.resources.get("energy_kj", 0.0) >= 4 * ENERGY_KWH_TO_KJ
            and o.assets["fab-1"].availability == AssetAvailability.IDLE.value
        ):
            c, _ = adc.validate(
                o,
                ActionProposal(f"sol-{steps}", "role_fabrication", "fab-1", "expand_solar", expected_rev=o.state_rev),
                wc.clock.world_ts_ms,
            )
            if c:
                adc.submit(c)
                o = adc.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        if (
            o.assets["fab-1"].availability == AssetAvailability.IDLE.value
            and o.resources.get("refined", 0.0) >= 1
            and o.resources.get("energy_kj", 0.0) >= 4 * ENERGY_KWH_TO_KJ
        ):
            c, _ = adc.validate(
                o,
                ActionProposal(f"fab-{steps}", "role_fabrication", "fab-1", "fabricate_part", expected_rev=o.state_rev),
                wc.clock.world_ts_ms,
            )
            if c:
                adc.submit(c)
                o = adc.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        if (
            o.resources.get("refined", 0.0) < 2
            and o.resources.get("ore", 0.0) >= 2
            and o.resources.get("energy_kj", 0.0) >= 4 * ENERGY_KWH_TO_KJ
        ):
            c, _ = adc.validate(
                o,
                ActionProposal(f"ref-{steps}", "role_extraction", "refinery-1", "refine_ore", expected_rev=o.state_rev),
                wc.clock.world_ts_ms,
            )
            if c:
                adc.submit(c)
                o = adc.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        if o.resources.get("ore", 0.0) < 3 and o.resources.get("energy_kj", 0.0) >= 3 * ENERGY_KWH_TO_KJ:
            c, _ = adc.validate(
                o,
                ActionProposal(f"mine-{steps}", "role_extraction", "miner-1", "mine_ore", expected_rev=o.state_rev),
                wc.clock.world_ts_ms,
            )
            if c:
                adc.submit(c)
        wc.step_tick()
        steps += 1
    summary = {
        "event": "summary",
        "scenario": "C",
        "seed": args.seed,
        "variant": args.variant,
        "success": bool(wc.state["success"]),
        "sustained_ticks": int(wc.state["sustained_ticks"]),
    }
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary["success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
