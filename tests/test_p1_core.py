"""Comprehensive P1 unit & regression tests (Contracts, SimLab, Adapter, Transports, Ledger, Coordinator)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import (
    AckStatus,
    ActionCommand,
    ActionLifecycle,
    ActionProposal,
    AssetAvailability,
    ContractError,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    REPAIR_ACTIONS,
    SAFETY_GATED_ACTIONS,
    SubmitReceipt,
    classify_ack_status,
    make_action_id,
    normalize_asset_status,
    to_kg,
    to_kj,
    to_m,
)
from swarm_rocket.coordinator import SingleWriterCoordinator, create_coordinator
from swarm_rocket.ledger import DurableLedger
from swarm_rocket.sim_lab import (
    ScenarioAMilestones,
    ScenarioBSharedClock,
    ScenarioCIndustrialOps,
    milestone_policy,
    run_scenario_a_deterministic,
)
from swarm_rocket.transports import RateLimitError
from swarm_rocket.transports.local_sim import LocalSimTransport
from swarm_rocket.transports.runner_bridge import LocalRunnerBridge
from swarm_rocket.transports.sdk_http import GoalCompiler, SDKHttpTransport
from swarm_rocket.transports.ws_session import MessageSessionTransport

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "public"


# ---------------------------------------------------------------------------
# 1. Contracts, SI Conversions, Action IDs, Status Normalization
# ---------------------------------------------------------------------------
def test_si_conversions_and_contract_errors() -> None:
    assert to_kj(2.0, "kWh") == pytest.approx(7200.0)
    assert to_kj(3.5, "MJ") == pytest.approx(3500.0)
    assert to_kj(500.0, "J") == pytest.approx(0.5)
    assert to_kj(12.0, "kJ") == pytest.approx(12.0)

    assert to_m(90.0, "km") == pytest.approx(90000.0)
    assert to_m(150.0, "cm") == pytest.approx(1.5)
    assert to_m(250.0, "mm") == pytest.approx(0.25)
    assert to_m(10.0, "m") == pytest.approx(10.0)

    assert to_kg(2.5, "t") == pytest.approx(2500.0)
    assert to_kg(500.0, "g") == pytest.approx(0.5)
    assert to_kg(40.0, "kg") == pytest.approx(40.0)

    with pytest.raises(ContractError):
        to_kj(-1.0, "kWh")
    with pytest.raises(ContractError):
        to_kj(1.0, "BTU")
    with pytest.raises(ContractError):
        to_m(-0.1, "km")
    with pytest.raises(ContractError):
        to_kg(1.0, "lb")
    with pytest.raises(ContractError):
        to_kj(True, "kJ")  # type: ignore[arg-type]


def test_make_action_id_exact_vectors() -> None:
    assert (
        make_action_id("match-asp-042", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION")
        == "act-8261b85087d61788"
    )
    assert (
        make_action_id("match-asp-042", 14, "production", "fab_press_1", "FABRICATE_PART")
        == "act-8b2346248ebe07c6"
    )


def test_status_taxonomy_and_asset_normalization() -> None:
    assert classify_ack_status(AckStatus.FEASIBLE) == ActionLifecycle.FEASIBLE
    assert classify_ack_status(AckStatus.ACCEPTED) == ActionLifecycle.ACCEPTED
    assert classify_ack_status(AckStatus.COMMITTED) == ActionLifecycle.RECONCILED_APPLIED
    assert classify_ack_status(AckStatus.RECONCILED_APPLIED) == ActionLifecycle.RECONCILED_APPLIED
    assert classify_ack_status(AckStatus.RECONCILED_NOT_APPLIED) == ActionLifecycle.REJECTED
    assert classify_ack_status(AckStatus.LOCAL_REJECT_STALE) == ActionLifecycle.REJECTED
    assert classify_ack_status(AckStatus.UNCERTAIN_TRANSPORT) == ActionLifecycle.UNCERTAIN
    assert classify_ack_status(AckStatus.AMBIGUOUS_HALT) == ActionLifecycle.UNCERTAIN

    assert normalize_asset_status("IDLE") == "ACTIVE"
    assert normalize_asset_status("FAULTED") == "DAMAGED"
    assert normalize_asset_status("COOLDOWN") == "BUSY"
    assert normalize_asset_status("OFFLINE") == "OFFLINE"


# ---------------------------------------------------------------------------
# 2. Scenario A Determinism SHA-256 + Fixtures 01 & 02
# ---------------------------------------------------------------------------
def test_scenario_a_seed42_determinism_sha256(tmp_path: Path) -> None:
    out1 = tmp_path / "run1.jsonl"
    out2 = tmp_path / "run2.jsonl"

    s1 = run_scenario_a_deterministic(seed=42, variant="V1_RULES_FSM", out_path=str(out1))
    s2 = run_scenario_a_deterministic(seed=42, variant="V1_RULES_FSM", out_path=str(out2))

    b1 = out1.read_bytes()
    b2 = out2.read_bytes()
    assert b1 == b2
    assert hashlib.sha256(b1).hexdigest() == hashlib.sha256(b2).hexdigest()
    assert s1 == s2
    assert s1["success"] is True
    assert s1["final_milestone"] == 4
    assert s1["verifier_violations"] == 0

    fixture = json.loads((FIXTURES_DIR / "scenario_a_seed42.json").read_text(encoding="utf-8"))
    assert s1["final_milestone"] == fixture["expected_summary"]["final_milestone"]
    assert s1["resources"] == fixture["expected_summary"]["resources"]


def test_public_fixtures_01_and_02_replay() -> None:
    f1 = json.loads((FIXTURES_DIR / "fixture_01_accepted.json").read_text(encoding="utf-8"))
    w1 = ScenarioAMilestones("match-A-42", seed=42)
    ad1 = SwarmAdapter(LocalSimTransport(w1), tick_ms=1000, max_obs_age_ms=2000)

    # Step 0: build_vehicle
    o0 = ad1.observe("commander-1", current_world_ms=0)
    c0, _ = ad1.validate(o0, milestone_policy(o0), current_world_ms=0)
    assert c0 is not None
    assert ad1.submit(c0).state == AckStatus.ACCEPTED.value
    ad1.reconcile(ad1.observe("commander-1", current_world_ms=1000))

    # Step 1: launch (matches fixture_01)
    o1 = ad1.observe("commander-1", current_world_ms=1000)
    assert o1.state_rev == f1["input"]["observation_before"]["state_rev"]
    c1, _ = ad1.validate(o1, milestone_policy(o1), current_world_ms=1000)
    assert c1 is not None
    assert c1.action_id == f1["input"]["command_submitted"]["action_id"]
    rec1 = ad1.submit(c1)
    assert rec1.state == f1["output"]["submit_receipt"]["state"]
    outcomes1 = ad1.reconcile(ad1.observe("commander-1", current_world_ms=2000))
    assert outcomes1[0].state == f1["output"]["reconcile_outcomes"][0]["state"]

    # Fixture 02: stale reject + lost ACK reconcile
    f2 = json.loads((FIXTURES_DIR / "fixture_02_stale_lost_ack.json").read_text(encoding="utf-8"))
    wb2 = ScenarioBSharedClock("match-B2-11", seed=11, variant="B2")
    trb2 = LocalSimTransport(wb2)
    adb2 = SwarmAdapter(trb2, tick_ms=200, max_obs_age_ms=600)
    wb2.advance_world(8 * 200)
    stale_obs = adb2.observe("flight-ctrl-1", current_world_ms=1600)
    wb2.advance_world(800)
    prop_stale = ActionProposal(
        proposal_id="prop-B2-11-stale",
        origin="flight-ctrl-1",
        asset_id="ground-station-1",
        action_type="lock_pad",
        expected_rev=stale_obs.state_rev,
        ttl_ms=600,
    )
    cmd_none, rej = adb2.validate(stale_obs, prop_stale, current_world_ms=2400)
    assert cmd_none is None and rej is not None
    assert rej.state == f2["output"]["phase_a_validate_receipt"]["state"]

    fresh_obs = adb2.observe("flight-ctrl-1", current_world_ms=2400)
    prop_fresh = ActionProposal(
        proposal_id="prop-B2-11-fresh",
        origin="flight-ctrl-1",
        asset_id="ground-station-1",
        action_type="lock_pad",
        expected_rev=fresh_obs.state_rev,
        ttl_ms=600,
    )
    cmd_fresh, _ = adb2.validate(fresh_obs, prop_fresh, current_world_ms=2400)
    assert cmd_fresh is not None
    assert cmd_fresh.action_id == f2["input"]["phase_b_lost_ack_attempt"]["command_submitted"]["action_id"]
    trb2.drop_next_ack = True
    sub_rec = adb2.submit(cmd_fresh)
    assert sub_rec.state == AckStatus.UNCERTAIN_TRANSPORT.value
    rec_outcomes = adb2.reconcile(adb2.observe("flight-ctrl-1", current_world_ms=2400))
    assert rec_outcomes[0].state == AckStatus.RECONCILED_APPLIED.value


# ---------------------------------------------------------------------------
# 3. Scenario B1/B2/C & Bug B3 Regression
# ---------------------------------------------------------------------------
def test_b3_scenario_b1_window_and_launch_milestone() -> None:
    wb1 = ScenarioBSharedClock("match-B1-7", seed=7, variant="B1")
    ad = SwarmAdapter(LocalSimTransport(wb1), tick_ms=1000, max_obs_age_ms=2000)

    # Lock pad at tick 0
    o0 = ad.observe("flight-ctrl-1")
    c_lock, _ = ad.validate(
        o0,
        ActionProposal("p-lock", "flight-ctrl-1", "ground-station-1", "lock_pad", expected_rev=o0.state_rev),
        wb1.clock.world_ts_ms,
    )
    assert c_lock is not None and ad.submit(c_lock).state == AckStatus.ACCEPTED.value

    # Reject ignite_stage BEFORE window_open_tick
    assert wb1.clock.world_tick < wb1.window_open_tick
    o_early = ad.observe("flight-ctrl-1")
    c_early, _ = ad.validate(
        o_early,
        ActionProposal("p-early", "flight-ctrl-1", "rocket-1", "ignite_stage", expected_rev=o_early.state_rev),
        wb1.clock.world_ts_ms,
    )
    assert c_early is not None
    rec_early = ad.submit(c_early)
    assert rec_early.state == AckStatus.REJECTED_CONFLICT.value
    assert rec_early.reason_code == "outside_launch_window"

    # Advance into launch window -> ignite_stage credits LAUNCH
    wb1.advance_world(wb1.window_open_tick * 1000)
    o_win = ad.observe("flight-ctrl-1")
    c_win, _ = ad.validate(
        o_win,
        ActionProposal("p-win", "flight-ctrl-1", "rocket-1", "ignite_stage", expected_rev=o_win.state_rev),
        wb1.clock.world_ts_ms,
    )
    assert c_win is not None
    rec_win = ad.submit(c_win)
    assert rec_win.state == AckStatus.ACCEPTED.value
    assert "LAUNCH" in wb1.state["milestones"]
    assert wb1.state["phase"] == "LEO"

    # Separate instance: window closes without launch -> done=True, success=False
    wb1_miss = ScenarioBSharedClock("match-B1-miss", seed=7, variant="B1")
    wb1_miss.advance_world((wb1_miss.window_close_tick + 1) * 1000)
    assert wb1_miss.state["done"] is True
    assert wb1_miss.state["success"] is False


def test_b3_scenario_c_unknown_asset_no_keyerror() -> None:
    wc = ScenarioCIndustrialOps("match-C-unknown", seed=99)
    cmd = ActionCommand(
        match_id="match-C-unknown",
        action_id="act-invalid-asset",
        proposal_id="p-bad",
        origin="role_ops",
        asset_id="nonexistent-asset",
        action_type="mine_ore",
        expected_rev=wc.revision,
        expires_at_tick=5,
    )
    rec = wc.apply(cmd)
    assert rec.state == AckStatus.REJECTED_INVALID.value
    assert rec.reason_code == "unknown_asset"


def test_scenario_b2_si_telemetry_and_c_repair_cycle() -> None:
    wb2 = ScenarioBSharedClock("match-B2-si", seed=11, variant="B2")
    wb2.advance_world(wb2.window_open_tick * 200)
    ad2 = SwarmAdapter(LocalSimTransport(wb2), tick_ms=200, max_obs_age_ms=600)
    o0 = ad2.observe("flight-ctrl-1")
    c_lock, _ = ad2.validate(o0, ActionProposal("p1", "flight-ctrl-1", "ground-station-1", "lock_pad", expected_rev=o0.state_rev, ttl_ms=600))
    assert c_lock and ad2.submit(c_lock).state == AckStatus.ACCEPTED.value
    o1 = ad2.observe("flight-ctrl-1")
    c_ign, _ = ad2.validate(o1, ActionProposal("p2", "flight-ctrl-1", "rocket-1", "ignite_stage", expected_rev=o1.state_rev, ttl_ms=600))
    assert c_ign and ad2.submit(c_ign).state == AckStatus.ACCEPTED.value
    for _ in range(5):
        wb2.advance_world(200)
    o_leo = ad2.observe("flight-ctrl-1")
    assert o_leo.telemetry is not None
    assert o_leo.telemetry["altitude_m"] >= 90000.0
    assert o_leo.phase == "LEO"


# ---------------------------------------------------------------------------
# 4. Bug B1: Opaque Transport Without .world Attribute
# ---------------------------------------------------------------------------
class OpaqueMockTransport:
    """Transport double with ZERO .world attribute (regression test for B1)."""

    supports_action_lookup = False

    def __init__(self) -> None:
        self._tick = 0
        self._rev = 1
        self._pad_locked_by: Optional[str] = None
        self.submitted: List[ActionCommand] = []

    def observe(self, unit_id: str) -> Dict[str, Any]:
        return {
            "match_id": "match-opaque",
            "scenario_id": "OpaqueTest",
            "seed": 1,
            "state_rev": self._rev,
            "world_tick": self._tick,
            "world_ts_ms": self._tick * 500,
            "observed_at_world_ms": self._tick * 500,
            "unit_id": unit_id,
            "phase": "PAD_READY",
            "milestones": [],
            "resources": {"energy_kwh": 10.0, "fuel_t": 0.1},
            "state": {"phase": "PAD_READY", "pad_locked_by": self._pad_locked_by},
            "assets": {
                "ground-station-1": {
                    "asset_id": "ground-station-1",
                    "kind": "pad_control",
                    "availability": "IDLE" if self._pad_locked_by is None else "COOLDOWN",
                }
            },
            "telemetry": {"altitude_km": 1.5, "velocity_kms": 0.2},
            "last_applied_action_ids": [],
        }

    def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        self.submitted.append(cmd)
        self._rev += 1
        self._pad_locked_by = cmd.origin
        return SubmitReceipt(
            match_id=cmd.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            server_revision=self._rev,
            server_world_tick=self._tick,
            ack_ts_ms=self._tick * 500,
        )


def test_b1_opaque_transport_and_runner_bridge_without_world_attr() -> None:
    tr = OpaqueMockTransport()
    assert not hasattr(tr, "world")
    assert not hasattr(tr, "_world")

    clock_ms = [0]
    ad = SwarmAdapter(tr, tick_ms=500, max_obs_age_ms=1000, clock_fn=lambda: clock_ms[0])
    obs = ad.observe("flight-ctrl-1")
    # B5 adapter SI conversion verification: 10 kWh -> 36000 kJ, 0.1 t -> 100 kg, 1.5 km -> 1500 m
    assert obs.resources["energy_kj"] == pytest.approx(36000.0)
    assert obs.resources["fuel_kg"] == pytest.approx(100.0)
    assert obs.telemetry is not None and obs.telemetry["altitude_m"] == pytest.approx(1500.0)

    def simple_policy(o: ObservationEnvelope) -> Optional[ActionProposal]:
        if o.raw_state.get("pad_locked_by") is None:
            return ActionProposal("p1", o.unit_id, "ground-station-1", "lock_pad", expected_rev=o.state_rev, ttl_ms=1000)
        return None

    bridge = LocalRunnerBridge(ad, simple_policy, clock_fn=lambda: clock_ms[0])
    action_dict = bridge.on_tick(tr.observe("flight-ctrl-1"), unit_id="flight-ctrl-1")
    assert action_dict is not None and action_dict["action_type"] == "lock_pad"
    assert action_dict["expires_at_tick"] == 2

    rec = bridge.step_once("flight-ctrl-1")
    assert rec is not None and rec.state == AckStatus.ACCEPTED.value


# ---------------------------------------------------------------------------
# 5. Bug B2: Generic Nivel 0 Lost-ACK Reconciliation (Scenario C & B)
# ---------------------------------------------------------------------------
def test_b2_generic_nivel0_reconcile_scenario_c_and_b() -> None:
    # Scenario C Nivel 0: repair_asset with lost ACK (no idempotency, no revision, no pad_locked_by)
    wc = ScenarioCIndustrialOps("match-C-n0", seed=99, support_revision=False, support_idempotency=False)
    for _ in range(wc.fault_trigger_tick):
        wc.step_tick()
    assert wc.assets["fab-1"].availability == AssetAvailability.FAULTED.value

    trc = LocalSimTransport(wc, supports_action_lookup=False)
    adc = SwarmAdapter(
        trc,
        tick_ms=1000,
        max_obs_age_ms=2000,
        server_supports_revision=False,
        server_supports_idempotency=False,
    )
    o0 = adc.observe("role_maint", current_world_ms=wc.clock.world_ts_ms)
    prop = ActionProposal(
        proposal_id="rep-n0",
        origin="role_maint",
        asset_id="fab-1",
        action_type="repair_asset",
        resource_req={"energy_kj": 2 * ENERGY_KWH_TO_KJ, "parts": 1.0},
        expected_rev=None,
        expected_post={"availability": "IDLE", "fault_code": None},
        ttl_ms=2000,
    )
    cmd, rej = adc.validate(o0, prop, current_world_ms=wc.clock.world_ts_ms)
    assert rej is None and cmd is not None

    trc.drop_next_ack = True
    sub = adc.submit(cmd)
    assert sub.state == AckStatus.UNCERTAIN_TRANSPORT.value

    o1 = adc.observe("role_maint", current_world_ms=wc.clock.world_ts_ms)
    outcomes = adc.reconcile(o1)
    assert len(outcomes) == 1
    assert outcomes[0].state == AckStatus.RECONCILED_APPLIED.value
    assert o1.assets["fab-1"].availability == AssetAvailability.IDLE.value

    # Scenario B Nivel 0: lock_pad lost ACK -> generic asset/state delta
    wb = ScenarioBSharedClock("match-B-n0", seed=11, variant="B2", support_revision=False, support_idempotency=False)
    trb = LocalSimTransport(wb, supports_action_lookup=False)
    adb = SwarmAdapter(
        trb,
        tick_ms=200,
        max_obs_age_ms=600,
        server_supports_revision=False,
        server_supports_idempotency=False,
    )
    ob0 = adb.observe("flight-ctrl-1", current_world_ms=wb.clock.world_ts_ms)
    cb, _ = adb.validate(
        ob0,
        ActionProposal("lock-n0", "flight-ctrl-1", "ground-station-1", "lock_pad", ttl_ms=600),
        current_world_ms=wb.clock.world_ts_ms,
    )
    assert cb is not None
    trb.drop_next_ack = True
    assert adb.submit(cb).state == AckStatus.UNCERTAIN_TRANSPORT.value
    # Single-flight lock while unresolved
    cb2, rej2 = adb.validate(
        ob0,
        ActionProposal("lock-n0-dup", "flight-ctrl-1", "ground-station-1", "lock_pad", ttl_ms=600),
        current_world_ms=wb.clock.world_ts_ms,
    )
    assert cb2 is None and rej2 is not None and rej2.reason_code == "single_flight_asset_locked"

    ob1 = adb.observe("flight-ctrl-1", current_world_ms=wb.clock.world_ts_ms)
    out_b = adb.reconcile(ob1)
    assert out_b[0].state == AckStatus.RECONCILED_APPLIED.value


# ---------------------------------------------------------------------------
# 6. Bug B5, B6, B7, B8 & IN_FLIGHT_ACKED in Ledger + Coordinator
# ---------------------------------------------------------------------------
class AsyncMockEnv:
    """Configurable async EnvAdapter using strict SI energy_kj."""

    def __init__(
        self,
        supports_idempotency: bool = False,
        supports_action_lookup: bool = False,
        initial_energy_kj: float = 100800.0,
    ):
        self.supports_idempotency = supports_idempotency
        self.supports_action_lookup = supports_action_lookup
        self.state_rev = 15
        self.world_tick = 14
        self.energy_kj = initial_energy_kj
        self.ore = 5.0
        self.assets: Dict[str, Dict[str, Any]] = {
            "fab_press_1": {"asset_id": "fab_press_1", "kind": "press", "availability": "IDLE", "health": 0.54},
            "fab_press_2": {"asset_id": "fab_press_2", "kind": "press", "availability": "IDLE", "health": 1.0},
            "rocket-1": {"asset_id": "rocket-1", "kind": "vehicle", "availability": "IDLE", "health": 1.0},
        }
        self.last_applied: List[str] = []
        self.commit_calls = 0
        self.server_commits = 0
        self.fail_mode: Optional[str] = None
        self.rate_limit_failures_remaining = 0

    async def snapshot(self) -> Dict[str, Any]:
        return {
            "match_id": "match-asp-042",
            "state_rev": self.state_rev,
            "world_tick": self.world_tick,
            "world_ts_ms": self.world_tick * 1000,
            "resources": {
                "energy_kj": self.energy_kj,
                "coarse_energy_kj": self.energy_kj,
                "ore": self.ore,
            },
            "assets": {k: dict(v) for k, v in self.assets.items()},
            "last_applied_action_ids": list(self.last_applied[-10:]) if self.supports_idempotency else [],
        }

    async def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup or action_id not in self.last_applied:
            return None
        return {"action_id": action_id, "server_revision": self.state_rev}

    async def commit(self, cmd: ActionCommand) -> SubmitReceipt:
        self.commit_calls += 1
        if self.rate_limit_failures_remaining > 0:
            self.rate_limit_failures_remaining -= 1
            raise RateLimitError("http_429_rate_limit")
        if self.fail_mode == "timeout_before_commit":
            self.fail_mode = None
            raise TimeoutError("request_timeout")
        if self.fail_mode == "disconnect_after_commit":
            self.fail_mode = None
            self._apply_effect(cmd)
            raise ConnectionResetError("ack_lost_after_commit")
        if self.fail_mode == "drop_ack_after_commit":
            self.fail_mode = None
            self._apply_effect(cmd)
            return SubmitReceipt(
                match_id=cmd.match_id,
                action_id=cmd.action_id,
                state=AckStatus.UNCERTAIN_TRANSPORT.value,
                reason_code="ack_lost",
            )
        self._apply_effect(cmd)
        return SubmitReceipt(
            match_id=cmd.match_id,
            action_id=cmd.action_id,
            state=AckStatus.ACCEPTED.value,
            server_revision=self.state_rev,
            server_world_tick=self.world_tick,
            ack_ts_ms=self.world_tick * 1000,
            applied_delta={"energy_kj_delta": -float(cmd.resource_req.get("energy_kj", 0.0))},
        )

    def _apply_effect(self, cmd: ActionCommand) -> None:
        self.server_commits += 1
        self.state_rev += 1
        self.energy_kj -= float(cmd.resource_req.get("energy_kj", 0.0))
        self.ore -= float(cmd.resource_req.get("ore", 0.0))
        for k, v in cmd.expected_post.items():
            if cmd.asset_id in self.assets and k in ("availability", "health", "fault_code"):
                self.assets[cmd.asset_id][k] = v
        self.last_applied.append(cmd.action_id)


def test_b5_b6_intent_written_crash_with_external_rev_advance(tmp_path: Path) -> None:
    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "b6.sqlite"), str(tmp_path / "b6.jsonl"))
        env = AsyncMockEnv(supports_idempotency=False, supports_action_lookup=False)
        coord = SingleWriterCoordinator(env, ledger)

        cmd = ActionCommand(
            match_id="match-asp-042",
            action_id=make_action_id("match-asp-042", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION"),
            proposal_id="prop-b6",
            origin="maintenance",
            asset_id="fab_press_1",
            action_type="INSPECT_AND_CONDITION",
            resource_req={"energy_kj": 54000.0},
            expected_rev=15,
            expires_at_tick=16,
            expected_post={"health": 0.94},
        )
        ok, reason = ledger.write_intent(cmd, await env.snapshot())
        assert ok and reason == "OK"

        # Simulate SIGKILL before network dispatch, then another team advances rev by +3 externally
        env.state_rev += 3
        outcomes = await coord.reconcile_unresolved("match-asp-042")
        assert outcomes == [(cmd.action_id, AckStatus.RECONCILED_NOT_APPLIED.value)]
        assert ledger.quarantined_assets("match-asp-042") == []
        row = ledger.get_intent(cmd.action_id)
        assert row is not None and row["status"] == AckStatus.RECONCILED_NOT_APPLIED.value
        assert json.loads(row["receipt_json"])["via"] == "CRASH_PRE_DISPATCH"
        ledger.close()

    asyncio.run(_run())


def test_in_flight_acked_recovery_in_unresolved(tmp_path: Path) -> None:
    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "acked.sqlite"), str(tmp_path / "acked.jsonl"))
        env = AsyncMockEnv(supports_idempotency=False, supports_action_lookup=False, initial_energy_kj=100800.0)
        coord = SingleWriterCoordinator(env, ledger, auto_confirm_accepted=False)

        cmd = ActionCommand(
            match_id="match-asp-042",
            action_id=make_action_id("match-asp-042", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION"),
            proposal_id="prop-acked",
            origin="maintenance",
            asset_id="fab_press_1",
            action_type="INSPECT_AND_CONDITION",
            resource_req={"energy_kj": 54000.0},
            expected_rev=15,
            expires_at_tick=16,
            expected_post={"health": 0.94},
        )
        pre = await env.snapshot()
        assert ledger.write_intent(cmd, pre)[0]
        rcpt = await coord._commit_one("match-asp-042", cmd)
        assert rcpt["state"] == AckStatus.ACCEPTED.value

        # Before confirmation, status is IN_FLIGHT_ACKED and MUST be returned by unresolved()
        unres = ledger.unresolved("match-asp-042")
        assert len(unres) == 1 and unres[0]["status"] == "IN_FLIGHT_ACKED"

        outcomes = await coord.reconcile_unresolved("match-asp-042")
        assert outcomes == [(cmd.action_id, AckStatus.RECONCILED_APPLIED.value)]
        assert ledger.unresolved("match-asp-042") == []

        # Pre-expiry unchanged IN_FLIGHT_ACKED stays IN_FLIGHT_ACKED / PENDING until world_tick > expires_at_tick
        env2 = AsyncMockEnv(supports_idempotency=False, supports_action_lookup=False, initial_energy_kj=100800.0)
        coord2 = SingleWriterCoordinator(env2, ledger, auto_confirm_accepted=False)
        cmd_unchanged = ActionCommand(
            match_id="match-unchanged",
            action_id=make_action_id("match-unchanged", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION"),
            proposal_id="prop-acked-unchanged",
            origin="maintenance",
            asset_id="fab_press_1",
            action_type="INSPECT_AND_CONDITION",
            resource_req={"energy_kj": 54000.0},
            expected_rev=15,
            expires_at_tick=16,
            expected_post={},
        )
        assert ledger.write_intent(cmd_unchanged, await env2.snapshot())[0]
        ledger.update_status(cmd_unchanged.action_id, "IN_FLIGHT_ACKED", 15)
        pre_exp = await coord2.reconcile_unresolved("match-unchanged")
        assert pre_exp == [(cmd_unchanged.action_id, AckStatus.PENDING.value)]
        unres_unchanged = ledger.unresolved("match-unchanged")
        assert len(unres_unchanged) == 1 and unres_unchanged[0]["status"] == "IN_FLIGHT_ACKED"

        # Once world_tick > expires_at_tick, closes cleanly as RECONCILED_NOT_APPLIED
        env2.world_tick = 17
        post_exp = await coord2.reconcile_unresolved("match-unchanged")
        assert post_exp == [(cmd_unchanged.action_id, AckStatus.RECONCILED_NOT_APPLIED.value)]
        assert ledger.unresolved("match-unchanged") == []
        ledger.close()

    asyncio.run(_run())


def test_b7_concurrent_disjoint_nivel0_lost_ack_zero_double_commits(tmp_path: Path) -> None:
    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "b7.sqlite"), str(tmp_path / "b7.jsonl"))
        env = AsyncMockEnv(supports_idempotency=False, supports_action_lookup=False, initial_energy_kj=200000.0)
        coord = SingleWriterCoordinator(env, ledger, max_actions_per_cycle=2)

        # Two concurrent disjoint actions in Nivel 0; first drops ACK after server commit
        env.fail_mode = "drop_ack_after_commit"

        async def _ops() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-f2",
                    origin="operations",
                    asset_id="fab_press_2",
                    action_type="FABRICATE_PART",
                    resource_req={"energy_kj": 36000.0},
                    expected_rev=15,
                    expires_at_tick=17,
                    priority=80,
                )
            ]

        async def _maint() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-m1",
                    origin="maintenance",
                    asset_id="fab_press_1",
                    action_type="INSPECT_AND_CONDITION",
                    resource_req={"energy_kj": 54000.0},
                    expected_rev=15,
                    expires_at_tick=17,
                    priority=86,
                    expected_post={"health": 0.94},
                )
            ]

        async def _log() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-log",
                    origin="logistics",
                    asset_id="power_bus",
                    action_type="ATTEST_ENERGY",
                    expected_rev=15,
                    expires_at_tick=17,
                    priority=10,
                )
            ]

        res = await coord.execute_cycle("match-asp-042", {"operations": _ops, "maintenance": _maint, "logistics": _log})
        assert len(res["approved"]) == 2
        assert env.server_commits == 2  # Zero double commits!
        assert ledger.quarantined_assets("match-asp-042") == []
        assert ledger.unresolved("match-asp-042") == []
        ledger.close()

    asyncio.run(_run())


def test_b8_veto_blocks_all_non_repair_safety_gated_and_timeout_no_retry(tmp_path: Path) -> None:
    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "b8.sqlite"), str(tmp_path / "b8.jsonl"))
        env = AsyncMockEnv(supports_idempotency=False, supports_action_lookup=False, initial_energy_kj=200000.0)
        coord = SingleWriterCoordinator(env, ledger, max_actions_per_cycle=3)

        # (a) Veto on fab_press_1 AND rocket-1 blocks FABRICATE_PART and LAUNCH_STAGE, allows INSPECT_AND_CONDITION
        proposals = [
            ActionProposal(
                proposal_id="p-fab",
                origin="operations",
                asset_id="fab_press_1",
                action_type="FABRICATE_PART",
                resource_req={"energy_kj": 36000.0},
                expected_rev=15,
                expires_at_tick=17,
                priority=95,
            ),
            ActionProposal(
                proposal_id="p-launch",
                origin="operations",
                asset_id="rocket-1",
                action_type="LAUNCH_STAGE",
                resource_req={"energy_kj": 36000.0},
                expected_rev=15,
                expires_at_tick=17,
                priority=94,
            ),
            ActionProposal(
                proposal_id="p-maint",
                origin="maintenance",
                asset_id="fab_press_1",
                action_type="INSPECT_AND_CONDITION",
                resource_req={"energy_kj": 54000.0},
                expected_rev=15,
                expires_at_tick=17,
                priority=86,
                veto_assets=("fab_press_1", "rocket-1"),
                expected_post={"health": 0.94},
            ),
            ActionProposal(
                proposal_id="p-log",
                origin="logistics",
                asset_id="power_bus",
                action_type="ATTEST_ENERGY",
                expected_rev=15,
                expires_at_tick=17,
                priority=10,
            ),
        ]
        approved, rejected, _ = coord.arbitrate(proposals, await env.snapshot())
        assert [c.action_type for c in approved] == ["INSPECT_AND_CONDITION"]
        rej_reasons = {aid: r for aid, r in rejected}
        assert list(rej_reasons.values()).count("MAINTENANCE_VETO") == 2

        # Quorum missing blocks SAFETY_GATED_ACTIONS like LAUNCH_STAGE
        no_quorum = [p for p in proposals if p.origin != "logistics"]
        approved_nq, rejected_nq, _ = coord.arbitrate(no_quorum, await env.snapshot())
        assert any(r == "QUORUM_INCOMPLETE" for _, r in rejected_nq)
        assert "LAUNCH_STAGE" in SAFETY_GATED_ACTIONS and "INSPECT_AND_CONDITION" in REPAIR_ACTIONS

        # (b) TimeoutError triggers 1 commit call (0 retries!) + reconciliation
        cmd_to = approved[0]
        assert ledger.write_intent(cmd_to, await env.snapshot())[0]
        env.fail_mode = "timeout_before_commit"
        env.commit_calls = 0
        rcpt_to = await coord._commit_one("match-asp-042", cmd_to)
        assert env.commit_calls == 1
        assert rcpt_to["status"] == AckStatus.UNCERTAIN_TRANSPORT.value
        # Pre-expiry unchanged IN_FLIGHT remains PENDING / locked until world_tick > expires_at_tick
        assert rcpt_to["reconciled"] == [(cmd_to.action_id, AckStatus.PENDING.value)]
        assert len(ledger.unresolved("match-asp-042")) == 1
        # Once world_tick > expires_at_tick, closes cleanly as RECONCILED_NOT_APPLIED
        env.world_tick = 18
        assert await coord.reconcile_unresolved("match-asp-042") == [
            (cmd_to.action_id, AckStatus.RECONCILED_NOT_APPLIED.value)
        ]
        assert ledger.unresolved("match-asp-042") == []

        # (c) Explicit RateLimitError (429) retries pre-commit with deterministic backoff and succeeds
        cmd_429 = ActionCommand(
            match_id="match-asp-042",
            action_id=make_action_id("match-asp-042", 16, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION"),
            proposal_id="prop-429",
            origin="maintenance",
            asset_id="fab_press_1",
            action_type="INSPECT_AND_CONDITION",
            resource_req={"energy_kj": 54000.0},
            expected_rev=16,
            expires_at_tick=18,
            expected_post={"health": 0.94},
        )
        assert ledger.write_intent(cmd_429, await env.snapshot())[0]
        env.commit_calls = 0
        env.rate_limit_failures_remaining = 2
        rcpt_429 = await coord._commit_one("match-asp-042", cmd_429)
        assert env.commit_calls == 3
        assert rcpt_429["state"] == AckStatus.ACCEPTED.value
        ledger.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. SDKHttpTransport + GoalCompiler, MessageSessionTransport, Factory
# ---------------------------------------------------------------------------
def test_sdk_http_goal_compiler_ws_and_factory() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/observations/commander-1":
            return httpx.Response(
                200,
                json={
                    "match_id": "m-http",
                    "state_rev": 1,
                    "world_tick": 0,
                    "world_ts_ms": 0,
                    "observed_at_world_ms": 0,
                    "phase": "PRE_LAUNCH",
                    "resources": {"fuel_kg": 100.0, "energy_mj": 3.6},
                    "state": {"vehicle_ready": True},
                    "assets": {"swarm-hq": {"asset_id": "swarm-hq", "kind": "hq", "availability": "IDLE"}},
                },
            )
        if request.method == "POST" and request.url.path == "/actions":
            data = json.loads(request.content.decode("utf-8"))
            assert request.headers["Idempotency-Key"] == data["action_id"]
            return httpx.Response(
                200,
                json={
                    "match_id": data["match_id"],
                    "action_id": data["action_id"],
                    "state": "ACCEPTED",
                    "server_revision": 2,
                    "server_world_tick": 1,
                },
            )
        if request.method == "GET" and request.url.path.startswith("/actions/"):
            return httpx.Response(200, json={"action_id": request.url.path.split("/")[-1], "server_revision": 2})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    tr = SDKHttpTransport(base_url="http://mock.local", client=client)
    ad = SwarmAdapter(tr, tick_ms=1000)
    obs = ad.observe("commander-1", current_world_ms=0)
    assert obs.resources["energy_kj"] == pytest.approx(3600.0)

    gc = GoalCompiler()
    gc.set_goal("g1", "LAUNCH")
    props = gc.compile(obs)
    assert len(props) == 1 and props[0].action_type == "launch"
    cmd, rej = ad.validate(obs, props[0], current_world_ms=0)
    assert rej is None and cmd is not None
    assert ad.submit(cmd).state == AckStatus.ACCEPTED.value
    assert tr.lookup_action(cmd.action_id) is not None
    client.close()

    # MessageSessionTransport
    w = ScenarioAMilestones("match-ws", seed=42)
    ws = MessageSessionTransport(w)
    ad_ws = SwarmAdapter(ws, tick_ms=1000)
    o_ws = ad_ws.observe("commander-1", current_world_ms=0)
    c_ws, _ = ad_ws.validate(o_ws, milestone_policy(o_ws), current_world_ms=0)
    assert c_ws is not None and ad_ws.submit(c_ws).state == AckStatus.ACCEPTED.value
    assert len(ws.inbox) == 2
    assert ws.reconnect_delay_s(3) == pytest.approx(0.2)

    with pytest.raises(ValueError):
        create_coordinator("invalid-mode")


def test_coordinator_with_swarm_adapter_and_scenario_c_si_conversion(tmp_path: Path) -> None:
    async def _run() -> None:
        wc = ScenarioCIndustrialOps("match-C-coord", seed=99)
        tr = LocalSimTransport(wc)
        adapter = SwarmAdapter(tr, tick_ms=1000, max_obs_age_ms=2000)
        ledger = DurableLedger(str(tmp_path / "sc.sqlite"), str(tmp_path / "sc.jsonl"))
        coord = create_coordinator("single-async", env=adapter, ledger=ledger, max_actions_per_cycle=1)

        snap = adapter.observe("coordinator")
        assert snap.resources["energy_kj"] == pytest.approx(6 * ENERGY_KWH_TO_KJ)

        async def _ops() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-mine-1",
                    origin="operations",
                    asset_id="miner-1",
                    action_type="mine_ore",
                    resource_req={"energy_kj": 2 * ENERGY_KWH_TO_KJ},
                    expected_rev=snap.state_rev,
                    expires_at_tick=snap.world_tick + 2,
                    priority=80,
                )
            ]

        async def _log() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-log-1",
                    origin="logistics",
                    asset_id="power_bus",
                    action_type="ATTEST_ENERGY",
                    expected_rev=snap.state_rev,
                    expires_at_tick=snap.world_tick + 2,
                    priority=10,
                )
            ]

        async def _maint() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-maint-1",
                    origin="maintenance",
                    asset_id="fab-1",
                    action_type="ATTEST_HEALTH",
                    expected_rev=snap.state_rev,
                    expires_at_tick=snap.world_tick + 2,
                    priority=10,
                )
            ]

        out = await coord.execute_cycle(
            "match-C-coord",
            {"operations": _ops, "logistics": _log, "maintenance": _maint},
        )
        assert len(out["approved"]) == 1
        assert out["receipts"][0]["state"] == AckStatus.ACCEPTED.value
        assert wc.state["energy"] == 4
        assert wc.state["ore"] == 7
        ledger.close()

    asyncio.run(_run())


def test_reconcile_unresolved_mid_batch_preserves_sibling_intent_written(tmp_path: Path) -> None:
    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "mid.sqlite"), str(tmp_path / "mid.jsonl"))
        env = AsyncMockEnv(supports_idempotency=False, supports_action_lookup=False)
        coord = SingleWriterCoordinator(env, ledger)

        cmd_sibling = ActionCommand(
            match_id="match-asp-042",
            action_id=make_action_id("match-asp-042", 15, "operations", "fab_press_2", "FABRICATE_PART"),
            proposal_id="prop-sib",
            origin="operations",
            asset_id="fab_press_2",
            action_type="FABRICATE_PART",
            resource_req={"energy_kj": 36000.0},
            expected_rev=15,
            expires_at_tick=17,
        )
        assert ledger.write_intent(cmd_sibling, await env.snapshot())[0]

        # Mid-batch reconcile (include_pre_dispatch=False) MUST leave sibling INTENT_WRITTEN untouched
        out_mid = await coord.reconcile_unresolved("match-asp-042", include_pre_dispatch=False)
        assert out_mid == []
        row_sib = ledger.get_intent(cmd_sibling.action_id)
        assert row_sib is not None and row_sib["status"] == "INTENT_WRITTEN"

        # Startup crash recovery (include_pre_dispatch=True default) closes INTENT_WRITTEN as RECONCILED_NOT_APPLIED
        out_start = await coord.reconcile_unresolved("match-asp-042")
        assert out_start == [(cmd_sibling.action_id, AckStatus.RECONCILED_NOT_APPLIED.value)]
        ledger.close()

    asyncio.run(_run())


def test_b7_challenger_scenario_c_nivel0_second_action_lost_ack(tmp_path: Path) -> None:
    """Challenger B7: Scenario C Nivel 0, 2 disjoint proposals in 1 cycle, 2nd drops ACK."""

    class _DropSecondAckTransport(LocalSimTransport):
        def __init__(self, world: Any):
            super().__init__(world, supports_action_lookup=False)
            self.submit_calls = 0

        def submit(self, cmd: ActionCommand) -> SubmitReceipt:
            self.submit_calls += 1
            if self.submit_calls == 2:
                self.drop_next_ack = True
            return super().submit(cmd)

    async def _run() -> None:
        wc = ScenarioCIndustrialOps("match-C-b7-challenger", seed=99, support_revision=False, support_idempotency=False)
        tr = _DropSecondAckTransport(wc)
        adapter = SwarmAdapter(
            tr,
            tick_ms=1000,
            max_obs_age_ms=2000,
            server_supports_revision=False,
            server_supports_idempotency=False,
        )
        ledger = DurableLedger(str(tmp_path / "b7c.sqlite"), str(tmp_path / "b7c.jsonl"))
        coord = SingleWriterCoordinator(adapter, ledger, max_actions_per_cycle=3)

        snap = adapter.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        pre_parts = float(snap.resources["parts"])
        assert snap.resources["energy_kj"] == pytest.approx(6 * ENERGY_KWH_TO_KJ)

        async def _ops() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-fab-1",
                    origin="operations",
                    asset_id="fab-1",
                    action_type="fabricate_part",
                    resource_req={"energy_kj": 10800.0, "refined": 1.0},
                    expected_rev=snap.state_rev,
                    expires_at_tick=snap.world_tick + 2,
                    priority=90,
                    expected_post={"parts": pre_parts + 1},
                ),
                ActionProposal(
                    proposal_id="p-mine-1",
                    origin="operations",
                    asset_id="miner-1",
                    action_type="mine_ore",
                    resource_req={"energy_kj": 7200.0},
                    expected_rev=snap.state_rev,
                    expires_at_tick=snap.world_tick + 2,
                    priority=70,
                    expected_post={},
                ),
            ]

        async def _log() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-log-att",
                    origin="logistics",
                    asset_id="power_bus",
                    action_type="ATTEST_ENERGY",
                    expected_rev=snap.state_rev,
                    expires_at_tick=snap.world_tick + 2,
                    priority=10,
                )
            ]

        async def _maint() -> List[ActionProposal]:
            return [
                ActionProposal(
                    proposal_id="p-maint-att",
                    origin="maintenance",
                    asset_id="fab-1",
                    action_type="ATTEST_HEALTH",
                    expected_rev=snap.state_rev,
                    expires_at_tick=snap.world_tick + 2,
                    priority=10,
                )
            ]

        res = await coord.execute_cycle(
            "match-C-b7-challenger",
            {"operations": _ops, "logistics": _log, "maintenance": _maint},
        )
        assert len(res["approved"]) == 2
        assert tr.submit_calls == 2
        assert wc.state["parts"] == 2
        assert wc.state["ore"] == 7
        assert wc.state["energy"] == 1  # 6 - 3 (fab-1) - 2 (miner-1) = 1 (zero double commits!)
        assert ledger.quarantined_assets("match-C-b7-challenger") == []
        assert ledger.unresolved("match-C-b7-challenger") == []

        miner_aid = res["approved"][1]
        assert res["receipts"][1]["status"] == AckStatus.UNCERTAIN_TRANSPORT.value
        assert res["receipts"][1]["reconciled"] == [(miner_aid, AckStatus.RECONCILED_APPLIED.value)]
        ledger.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Milestone 2 (M3 & M6): Retry Nonce, confirm_mode, Solar Tolerance, Reserves
# ---------------------------------------------------------------------------
def test_m6_retry_nonce_action_id_and_ledger_prepare_retry(tmp_path: Path) -> None:
    from swarm_rocket.ledger import make_retry_proposal_id

    base_aid = make_action_id("match-asp-042", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION")
    assert base_aid == "act-8261b85087d61788"
    att1_aid = make_action_id("match-asp-042", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION", attempt=1)
    att2_aid = make_action_id("match-asp-042", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION", attempt=2)
    assert att1_aid != base_aid and att2_aid != att1_aid
    assert make_retry_proposal_id("prop-1", 1) == "prop-1#att1"
    assert make_retry_proposal_id("prop-1#att1", 2) == "prop-1#att2"

    ledger = DurableLedger(str(tmp_path / "retry.sqlite"), str(tmp_path / "retry.jsonl"))
    try:
        cmd0 = ActionCommand(
            match_id="match-retry",
            action_id=make_action_id("match-retry", 5, "ops", "miner-1", "mine_ore"),
            proposal_id="prop-mine",
            origin="ops",
            asset_id="miner-1",
            action_type="mine_ore",
            resource_req={"energy_kj": 7200.0},
            expected_rev=5,
            expires_at_tick=8,
        )
        ok0, r0 = ledger.write_intent(cmd0, {"state_rev": 5})
        assert ok0 and r0 == "OK"

        # Active intent cannot be retried
        with pytest.raises(ValueError):
            ledger.prepare_retry(cmd0)

        # Explicitly rejected intent CAN be retried at the same state_rev without uq_prop collision
        ledger.update_status(cmd0.action_id, AckStatus.RECONCILED_NOT_APPLIED.value, 5, {"reason": "REJECTED_CONFLICT"})
        cmd1 = ledger.prepare_retry(cmd0)
        assert cmd1.proposal_id == "prop-mine#att1"
        assert cmd1.action_id == make_action_id("match-retry", 5, "ops", "miner-1", "mine_ore", attempt=1)
        ok1, r1 = ledger.write_intent(cmd1, {"state_rev": 5})
        assert ok1 and r1 == "OK"

        ledger.update_status(cmd1.action_id, AckStatus.RECONCILED_NOT_APPLIED.value, 5, {"reason": "EXPIRED"})
        cmd2 = ledger.prepare_retry(cmd1)
        assert cmd2.proposal_id == "prop-mine#att2"
        ok2, r2 = ledger.write_intent(cmd2, {"state_rev": 5})
        assert ok2 and r2 == "OK"
    finally:
        ledger.close()


def test_m3_adapter_confirm_mode_next_obs_and_solar_nivel0_tolerance(tmp_path: Path) -> None:
    class _SilentRejectTransport:
        supports_action_lookup = False

        def __init__(self) -> None:
            self.tick = 1
            self.rev = 10
            self.apply_effect = False

        def observe(self, unit_id: str) -> Dict[str, Any]:
            return {
                "match_id": "m-nextobs",
                "state_rev": self.rev,
                "world_tick": self.tick,
                "world_ts_ms": self.tick * 1000,
                "observed_at_world_ms": self.tick * 1000,
                "unit_id": unit_id,
                "phase": "INDUSTRIAL",
                "resources": {"energy_kj": 21600.0, "ore": 2.0, "parts": 1.0},
                "assets": {"miner-1": {"asset_id": "miner-1", "kind": "miner", "availability": "IDLE"}},
                "state": {"ore": 2.0},
                "last_applied_action_ids": [],
            }

        def submit(self, cmd: ActionCommand) -> SubmitReceipt:
            return SubmitReceipt(
                match_id=cmd.match_id,
                action_id=cmd.action_id,
                state=AckStatus.ACCEPTED.value,
                server_revision=self.rev,
                server_world_tick=self.tick,
            )

    ledger = DurableLedger(str(tmp_path / "nextobs.sqlite"), str(tmp_path / "nextobs.jsonl"))
    try:
        tr = _SilentRejectTransport()
        ad = SwarmAdapter(
            tr,
            tick_ms=1000,
            max_obs_age_ms=2000,
            server_supports_revision=False,
            server_supports_idempotency=False,
            ledger=ledger,
            confirm_mode="next_obs",
        )
        o0 = ad.observe("ops", current_world_ms=1000)
        prop = ActionProposal(
            proposal_id="p-mine-nextobs",
            origin="ops",
            asset_id="miner-1",
            action_type="mine_ore",
            resource_req={"energy_kj": 7200.0},
            expected_rev=10,
            expires_at_tick=3,
            ttl_ms=2000,
        )
        cmd, rej = ad.validate(o0, prop, current_world_ms=1000)
        assert rej is None and cmd is not None
        rec = ad.submit(cmd)
        assert rec.state == AckStatus.ACCEPTED.value
        assert ledger.get_intent(cmd.action_id)["status"] == "IN_FLIGHT_ACKED"

        # Pre-expiry with NO observed effect: remains IN_FLIGHT_ACKED / PENDING
        tr.tick = 2
        out1 = ad.reconcile(ad.observe("ops", current_world_ms=2000))
        assert len(out1) == 1 and out1[0].state == AckStatus.PENDING.value
        assert ledger.get_intent(cmd.action_id)["status"] == "IN_FLIGHT_ACKED"

        # Post-expiry without effect: transitions cleanly to RECONCILED_NOT_APPLIED
        tr.tick = 4
        out2 = ad.reconcile(ad.observe("ops", current_world_ms=4000))
        assert len(out2) == 1 and out2[0].state == AckStatus.RECONCILED_NOT_APPLIED.value
        assert ledger.get_intent(cmd.action_id)["status"] == AckStatus.RECONCILED_NOT_APPLIED.value

        # Passive solar recharge in ScenarioC Nivel 0 must reconcile cleanly (no AMBIGUOUS_HALT)
        wc = ScenarioCIndustrialOps("m-solar", seed=99, support_revision=False, support_idempotency=False)
        for _ in range(wc.fault_trigger_tick):
            wc.step_tick()
        tr_c = LocalSimTransport(wc, supports_action_lookup=False)
        ad_c = SwarmAdapter(
            tr_c,
            tick_ms=1000,
            max_obs_age_ms=2000,
            server_supports_revision=False,
            server_supports_idempotency=False,
            ledger=ledger,
            confirm_mode="next_obs",
        )
        oc0 = ad_c.observe("maint", current_world_ms=wc.clock.world_ts_ms)
        prop_rep = ActionProposal(
            proposal_id="p-rep-solar",
            origin="maint",
            asset_id="fab-1",
            action_type="repair_asset",
            resource_req={"energy_kj": 2.0 * ENERGY_KWH_TO_KJ, "parts": 1.0},
            expected_post={"availability": "IDLE", "fault_code": None},
            ttl_ms=2000,
        )
        cmd_rep, _ = ad_c.validate(oc0, prop_rep, current_world_ms=wc.clock.world_ts_ms)
        assert cmd_rep is not None
        ad_c.submit(cmd_rep)
        wc.step_tick()  # Adds +3 kWh solar recharge (+10800 kJ) before next_obs!
        oc1 = ad_c.observe("maint", current_world_ms=wc.clock.world_ts_ms)
        out_solar = ad_c.reconcile(oc1)
        assert len(out_solar) == 1 and out_solar[0].state == AckStatus.RECONCILED_APPLIED.value
        assert ledger.get_intent(cmd_rep.action_id)["status"] == AckStatus.COMMITTED.value
    finally:
        ledger.close()


def test_m3_m6_coordinator_reserves_archive_gating_and_adapter_wrapper(tmp_path: Path) -> None:
    async def _run() -> None:
        ledger = DurableLedger(str(tmp_path / "m6.sqlite"), str(tmp_path / "m6.jsonl"))
        env = AsyncMockEnv(supports_idempotency=False, supports_action_lookup=False, initial_energy_kj=36000.0)
        coord = SingleWriterCoordinator(env, ledger, max_actions_per_cycle=2, confirm_mode="next_obs")
        assert coord.auto_confirm_accepted is False

        snap = {
            "match_id": "m-rsv",
            "state_rev": 1,
            "world_tick": 0,
            "resources": {
                "energy_kj": 10000.0,
                "fuel_kg": 25.0,
                "propellant_kg": 15.0,
                "ore": 4.0,
                "refined": 2.0,
                "metal": 3.0,
                "parts": 2.0,
            },
            "reserves": {
                "energy_kj": 3600.0,
                "fuel_kg": 18.0,
                "propellant_kg": 10.0,
                "ore": 2.0,
                "refined": 1.0,
                "metal": 2.0,
                "parts": 1.0,
            },
            "assets": {
                "a1": {"asset_id": "a1", "kind": "k", "availability": "IDLE"},
                "a2": {"asset_id": "a2", "kind": "k", "availability": "IDLE"},
                "a3": {"asset_id": "a3", "kind": "k", "availability": "IDLE"},
                "a4": {"asset_id": "a4", "kind": "k", "availability": "IDLE"},
            },
        }
        proposals = [
            ActionProposal("p-log", "logistics", "bus", "ATTEST_ENERGY", expected_rev=1),
            ActionProposal("p-mnt", "maintenance", "bus", "ATTEST_HEALTH", expected_rev=1),
            # Exceeds fuel_kg reserve (25 - 18 = 7 alloc < 10)
            ActionProposal("p-fuel", "operations", "a1", "mine_ore", resource_req={"fuel_kg": 10.0}, expected_rev=1, priority=90),
            # Exceeds parts reserve (2 - 1 = 1 alloc < 2)
            ActionProposal("p-parts", "operations", "a2", "mine_ore", resource_req={"parts": 2.0}, expected_rev=1, priority=85),
            # Fits within propellant_kg reserve (15 - 10 = 5 alloc >= 4) and refined reserve (2 - 1 = 1 >= 1)
            ActionProposal(
                "p-ok",
                "operations",
                "a3",
                "mine_ore",
                resource_req={"propellant_kg": 4.0, "refined": 1.0},
                expected_rev=1,
                priority=80,
            ),
            # Fails because refined remaining after p-ok is 1 - 1 = 0 < reserve 1 (alloc=0)
            ActionProposal(
                "p-ref-2",
                "operations",
                "a4",
                "mine_ore",
                resource_req={"refined": 1.0},
                expected_rev=1,
                priority=70,
            ),
        ]
        approved, rejected, _ = coord.arbitrate(proposals, snap)
        assert [c.proposal_id for c in approved] == ["p-ok"]
        rej_reasons = [r for _, r in rejected]
        assert "INSUFFICIENT_FUEL_KG_RESERVE" in rej_reasons
        assert "INSUFFICIENT_PARTS_RESERVE" in rej_reasons
        assert "INSUFFICIENT_REFINED_RESERVE" in rej_reasons

        # SequentialSwarmCoordinator with confirm_mode="next_obs" gates VerifiedArchive on reconcile
        wc = ScenarioCIndustrialOps("m-swarm-nextobs", seed=99, support_revision=False, support_idempotency=False)
        tr_c = LocalSimTransport(wc, supports_action_lookup=False)
        ad_c = SwarmAdapter(
            tr_c,
            tick_ms=1000,
            max_obs_age_ms=2000,
            server_supports_revision=False,
            server_supports_idempotency=False,
            ledger=ledger,
            confirm_mode="next_obs",
        )
        c3 = create_coordinator("swarm-3", env=ad_c, ledger=ledger, confirm_mode="next_obs", unit_id="coordinator")
        assert c3.auto_confirm_accepted is False

        s0 = ad_c.observe("coordinator", current_world_ms=wc.clock.world_ts_ms)
        res = await c3.execute_cycle(
            "m-swarm-nextobs",
            {
                "logistics": lambda _ctx: [ActionProposal("pl", "logistics", "miner-1", "ATTEST_L", expected_rev=s0.state_rev)],
                "maintenance": lambda _ctx: [ActionProposal("pm", "maintenance", "miner-1", "ATTEST_M", expected_rev=s0.state_rev)],
                "operations": lambda _ctx: [
                    ActionProposal(
                        "po",
                        "operations",
                        "miner-1",
                        "mine_ore",
                        resource_req={"energy_kj": 7200.0},
                        expected_rev=s0.state_rev,
                        expires_at_tick=s0.world_tick + 2,
                    )
                ],
            },
        )
        # Before reconcile_unresolved, ACCEPTED is IN_FLIGHT_ACKED and NOT yet in VerifiedArchive
        assert res["archive_entries"] == []
        assert c3.archive.count("m-swarm-nextobs") == 0
        assert len(ledger.unresolved("m-swarm-nextobs")) == 1
        assert len(ad_c.journal) >= 1  # AdapterEnvWrapper routed through adapter.submit()

        # Advance tick with passive solar recharge (+10800 kJ) and reconcile -> commits & archives!
        wc.step_tick()
        rec_out = await c3.reconcile_unresolved("m-swarm-nextobs")
        assert rec_out == [(res["approved"][0], AckStatus.RECONCILED_APPLIED.value)]
        assert ledger.unresolved("m-swarm-nextobs") == []
        assert c3.archive.count("m-swarm-nextobs") == 1
        ledger.close()

    asyncio.run(_run())


def test_sdk_http_4xx_receipt_and_runner_bridge_with_ledger(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/actions":
            data = json.loads(request.content.decode("utf-8"))
            if data["action_type"] == "bad_req":
                return httpx.Response(400, json={"reason_code": "bad_payload"})
            if data["action_type"] == "conflict_req":
                return httpx.Response(409, json={"reason_code": "asset_busy"})
            if data["action_type"] == "stale_req":
                return httpx.Response(422, json={"detail": "stale revision"})
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    tr = SDKHttpTransport(base_url="http://mock.local", client=client)
    for act, expected_st in (
        ("bad_req", AckStatus.REJECTED_INVALID.value),
        ("conflict_req", AckStatus.REJECTED_CONFLICT.value),
        ("stale_req", AckStatus.REJECTED_STALE.value),
    ):
        cmd = ActionCommand("m", f"a-{act}", f"p-{act}", "ops", "a1", act)
        rcpt = tr.submit(cmd)
        assert rcpt.state == expected_st
    client.close()

    # LocalRunnerBridge with ledger & confirm_mode="next_obs"
    w = ScenarioAMilestones("match-bridge-ledger", seed=42)
    ad = SwarmAdapter(LocalSimTransport(w), tick_ms=1000, confirm_mode="next_obs")
    ledger = DurableLedger(str(tmp_path / "bridge.sqlite"), str(tmp_path / "bridge.jsonl"))
    bridge = LocalRunnerBridge(ad, milestone_policy, clock_fn=lambda: w.clock.world_ts_ms, ledger=ledger)
    r0 = bridge.step_once("commander-1")
    assert r0 is not None and r0.state == AckStatus.ACCEPTED.value
    assert ledger.unresolved("match-bridge-ledger") == []
    row = ledger.get_intent(r0.action_id)
    assert row is not None and row["status"] == AckStatus.COMMITTED.value
    ledger.close()


