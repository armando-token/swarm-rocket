"""Independent black-box acceptance suite for Swarm-rocket grounded in ORIGINAL_REQUEST.md and SPEC.md."""

from __future__ import annotations

import asyncio
import importlib.metadata
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from swarm_eval.dashboard_min import (
    build_min_dashboard,
    compute_dashboard_stats,
)
from swarm_eval.fixtures import (
    DEFAULT_ENV_FREEZE_PATH,
    DEFAULT_MANIFEST_PATH,
    DEFAULT_SEALED_DIR,
    REPO_ROOT,
    compute_file_sha256,
    compute_manifest_sha256,
    load_manifest,
    unseal_archive,
)
from swarm_eval.runner import (
    CANONICAL_EPISODE_FIELDS,
    run_evaluation,
)
from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.advisor import (
    AsyncFableWorker,
    DeterministicLocalDouble,
    HybridAdvisorPolicy,
    MIN_ADMIT_MS,
    Observation,
    build_claude5_payload,
    extract_claude5_text,
    fixture_to_observation,
    load_fx_fixtures,
    run_safe_decision,
    validate_against_executor,
    validate_claude5_payload,
)
from swarm_rocket.contracts import (
    AckStatus,
    ActionCommand,
    ActionLifecycle,
    ActionProposal,
    AssetAvailability,
    AssetState,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    SubmitReceipt,
    classify_ack_status,
    make_action_id,
)
from swarm_rocket.coordinator import SingleWriterCoordinator, create_coordinator
from swarm_rocket.fsm_rules import FSMRulesPolicy
from swarm_rocket.ledger import DurableLedger
from swarm_rocket.planner_industry_milp import ResidentMILPDaemon
from swarm_rocket.planner_mission_astar import rhc_astar
from swarm_rocket.sim_lab import (
    ScenarioAMilestones,
    ScenarioBSharedClock,
    ScenarioCIndustrialOps,
    run_scenario_a_deterministic,
)
from swarm_rocket.transports.local_sim import LocalSimTransport
from swarm_rocket.verify_action import (
    Budget,
    Goal,
    Recipe,
    Snapshot,
    envelope_to_snapshot,
    load_recipes_yaml,
    verify_action,
)


# ---------------------------------------------------------------------------
# 1. Package & Environment Hygiene (SPEC §2.1, B13, B14)
# ---------------------------------------------------------------------------
def test_acceptance_env_hygiene_and_freeze() -> None:
    blacklisted_names = {"nenya", "typesafe-ai", "agent-framework"}
    installed: Dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = (dist.metadata.get("Name") or "").lower().replace("_", "-")
        installed[name] = dist.version

    for bad in blacklisted_names:
        assert bad not in installed, f"Blacklisted package {bad!r} must not be installed"

    if "ortools" in installed:
        assert installed["ortools"] != "10.0.0rc1"

    # Also cross-check via `uv pip list --format=json` in the repo .venv
    uv_list = subprocess.run(
        ["uv", "pip", "list", "--format=json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    uv_pkgs = {item["name"].lower().replace("_", "-"): item["version"] for item in json.loads(uv_list.stdout)}
    for bad in blacklisted_names:
        assert bad not in uv_pkgs
    assert uv_pkgs.get("highspy") == "1.16.1"
    assert uv_pkgs.get("ortools") != "10.0.0rc1"

    # Required imports & version bounds
    import duckdb
    import highspy
    import tabulate

    assert highspy.Highs is not None
    assert importlib.metadata.version("highspy") == "1.16.1"
    duck_ver = tuple(int(x) for x in duckdb.__version__.split(".")[:3])
    assert duck_ver >= (2, 0, 1)
    tab_ver = tuple(int(x) for x in tabulate.__version__.split(".")[:2])
    assert tab_ver >= (0, 9)

    # Validate artifacts/env_freeze.sha256 against actual files on disk (B13)
    assert DEFAULT_ENV_FREEZE_PATH.exists()
    freeze_lines = [ln.strip() for ln in DEFAULT_ENV_FREEZE_PATH.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(freeze_lines) >= 2
    seen_rels = set()
    for line in freeze_lines:
        digest, rel = line.split(None, 1)
        rel = rel.strip()
        seen_rels.add(rel)
        target = REPO_ROOT / rel
        assert target.exists(), f"Missing frozen target {target}"
        assert compute_file_sha256(target) == digest
    assert "configs/scenario_manifest.yaml" in seen_rels
    assert "uv.lock" in seen_rels

    # Dynamic manifest SHA-256 matches canonical JSON of YAML on disk (B13)
    manifest_data = load_manifest(DEFAULT_MANIFEST_PATH)
    assert isinstance(manifest_data, dict)
    expected_canonical = json.dumps(manifest_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    import hashlib

    assert compute_manifest_sha256(DEFAULT_MANIFEST_PATH) == hashlib.sha256(expected_canonical).hexdigest()


# ---------------------------------------------------------------------------
# 2. Traceable End-to-End `match-asp-042` Walkthrough (MEGAPLAN §A, B5, B8)
# ---------------------------------------------------------------------------
class _Asp042MockWorld:
    """Black-box world modeling the exact match-asp-042 initial state & transition."""

    def __init__(self) -> None:
        self.match_id = "match-asp-042"
        self.revision = 15
        self.tick = 14
        self.tick_ms = 1000
        self.energy_kj = 60.0 * ENERGY_KWH_TO_KJ  # 216000 kJ
        self.net_allocatable_kj = 28.0 * ENERGY_KWH_TO_KJ  # 100800 kJ
        self.ore = 5.0
        self.parts = 1.0
        self.fab_press_1 = AssetState(
            asset_id="fab_press_1",
            kind="fabricator",
            availability=AssetAvailability.FAULTED.value,
            fault_code="THERMAL_GUIDE_DRIFT",
            health=0.54,
            thermal_drift_mm=0.42,
        )
        self.applied_counts: Dict[str, int] = {}
        self.applied_ids: List[str] = []

    def observe(self, unit_id: str = "coordinator") -> Dict[str, Any]:
        return {
            "match_id": self.match_id,
            "episode_id": "match-asp-042-ep",
            "scenario_id": "ScenarioC",
            "seed": 42,
            "state_rev": self.revision,
            "world_tick": self.tick,
            "world_ts_ms": self.tick * self.tick_ms,
            "observed_at_world_ms": self.tick * self.tick_ms - 42,
            "unit_id": unit_id,
            "phase": "INDUSTRIAL_FAULT",
            "milestones": [],
            "resources": {
                "energy_kj": self.energy_kj,
                "net_allocatable_kj": self.net_allocatable_kj,
                "ore": self.ore,
                "parts": self.parts,
            },
            "reserves": {"energy_kj": 10.0 * ENERGY_KWH_TO_KJ},
            "assets": {"fab_press_1": self.fab_press_1.to_dict()},
            "last_applied_action_ids": list(self.applied_ids),
        }

    def apply(self, cmd: ActionCommand) -> SubmitReceipt:
        self.applied_counts[cmd.action_id] = self.applied_counts.get(cmd.action_id, 0) + 1
        if cmd.action_type == "INSPECT_AND_CONDITION" and cmd.expected_rev == self.revision:
            self.energy_kj -= float(cmd.resource_req.get("energy_kj", 0.0))
            self.net_allocatable_kj -= float(cmd.resource_req.get("energy_kj", 0.0))
            self.parts -= float(cmd.resource_req.get("parts", 0.0))
            self.fab_press_1 = AssetState(
                asset_id="fab_press_1",
                kind="fabricator",
                availability=AssetAvailability.IDLE.value,
                fault_code=None,
                health=0.94,
                thermal_drift_mm=0.02,
            )
            self.tick += 1
            self.revision += 1
            self.applied_ids.append(cmd.action_id)
            return SubmitReceipt(
                match_id=self.match_id,
                action_id=cmd.action_id,
                state=AckStatus.ACCEPTED.value,
                server_revision=self.revision,
                server_world_tick=self.tick,
                ack_ts_ms=self.tick * self.tick_ms,
            )
        return SubmitReceipt(
            match_id=self.match_id,
            action_id=cmd.action_id,
            state=AckStatus.REJECTED_INVALID.value,
            reason_code="unexpected_action_or_rev",
            server_revision=self.revision,
            server_world_tick=self.tick,
            ack_ts_ms=self.tick * self.tick_ms,
        )


def test_acceptance_match_asp_042_walkthrough(tmp_path: Path) -> None:
    world = _Asp042MockWorld()
    transport = LocalSimTransport(world, supports_action_lookup=True)
    adapter = SwarmAdapter(
        transport,
        tick_ms=1000,
        max_obs_age_ms=2000,
        server_supports_revision=True,
        server_supports_idempotency=True,
        server_supports_action_lookup=True,
    )
    ledger = DurableLedger(str(tmp_path / "asp042.sqlite"), str(tmp_path / "asp042.jsonl"))
    try:
        coord = SingleWriterCoordinator(
            adapter,
            ledger,
            mode="single-async",
            required_quorum_roles=("logistics", "maintenance"),
            auto_confirm_accepted=False,
        )

        obs_15 = adapter.observe("coordinator", current_world_ms=14000)
        assert obs_15.state_rev == 15
        assert obs_15.obs_age_ms == 42

        # Verify action-level determinism via verify_action on canonical recipes
        ind_recipes = dict(load_recipes_yaml(domain="industry"))
        ind_recipes["INSPECT_AND_CONDITION"] = Recipe(
            name="INSPECT_AND_CONDITION",
            asset="fab_press_1",
            req_status="DAMAGED",
            duration=1,
            inputs=(("energy", 15), ("parts", 1)),
            outputs=(),
            sets_asset=("fab_press_1", "ACTIVE"),
            refreshes_asset="fab_press_1",
        )
        ind_recipes["FABRICATE_PART_ASP"] = Recipe(
            name="FABRICATE_PART_ASP",
            asset="fab_press_1",
            req_status="ACTIVE",
            duration=1,
            inputs=(("energy", 45), ("ore", 1)),
            outputs=(("parts", 1),),
        )
        snap = Snapshot(
            tick=14,
            state_rev=15,
            model_rev=1,
            domain="industry",
            milestone_idx=0,
            resources=(("energy", 28), ("ore", 5), ("parts", 1)),
            reserves=(("energy", 0), ("parts", 0)),
            assets=(("fab_press_1", "DAMAGED"),),
            capacities=(("fab_press_1", 1),),
            queues=(),
            obs_ages=(("energy", 0), ("fab_press_1", 0), ("ore", 0), ("parts", 0)),
            solar_gen=0,
            battery_cap=60,
            horizon_deadline=25,
        )
        ver_a = verify_action(snap, "FABRICATE_PART_ASP", ind_recipes)
        ver_b = verify_action(snap, "INSPECT_AND_CONDITION", ind_recipes)
        assert not ver_a.ok
        assert ver_b.ok

        # Candidate A (stale rev=14, 45 kWh = 162000 kJ > 28 kWh = 100800 kJ, fab_press_1 vetoed)
        cand_a = ActionProposal(
            proposal_id="prop-a",
            origin="operations",
            asset_id="fab_press_1",
            action_type="FABRICATE_PART",
            resource_req={"energy_kj": 45.0 * ENERGY_KWH_TO_KJ, "ore": 1.0},
            expected_rev=14,
            expires_at_tick=16,
            priority=75,
        )
        # Candidate B (rev=15, 15 kWh = 54000 kJ, repair action)
        cand_b = ActionProposal(
            proposal_id="prop-b",
            origin="maintenance",
            asset_id="fab_press_1",
            action_type="INSPECT_AND_CONDITION",
            resource_req={"energy_kj": 15.0 * ENERGY_KWH_TO_KJ, "parts": 1.0},
            expected_rev=15,
            expires_at_tick=16,
            priority=86,
            veto_assets=("fab_press_1",),
            expected_post={"availability": "IDLE", "health": 0.94, "thermal_drift_mm": 0.02},
        )
        # Logistics attestation sets net allocatable cap = 28 kWh (100800 kJ)
        log_attest = ActionProposal(
            proposal_id="prop-log",
            origin="logistics",
            asset_id="fab_press_1",
            action_type="ATTEST_LOGISTICS",
            expected_rev=15,
            energy_cap_hint_kj=28.0 * ENERGY_KWH_TO_KJ,
        )

        # Confirm exact deterministic action_id for Candidate B
        expected_aid_b = make_action_id("match-asp-042", 15, "maintenance", "fab_press_1", "INSPECT_AND_CONDITION")
        assert expected_aid_b == "act-8261b85087d61788"

        cycle_out = asyncio.run(
            coord.execute_cycle(
                "match-asp-042",
                {
                    "operations": lambda: [cand_a],
                    "maintenance": lambda: [cand_b],
                    "logistics": lambda: [log_attest],
                },
            )
        )
        assert cycle_out["approved"] == ["act-8261b85087d61788"]
        assert any("STALE_REVISION" in reason for _, reason in cycle_out["rejected"])

        # Reconcile post-execution (IN_FLIGHT_ACKED -> RECONCILED_APPLIED / COMMITTED)
        outcomes = asyncio.run(coord.reconcile_unresolved("match-asp-042"))
        assert outcomes == [("act-8261b85087d61788", AckStatus.RECONCILED_APPLIED.value)]
        assert classify_ack_status(outcomes[0][1]) == ActionLifecycle.RECONCILED_APPLIED

        # Zero double commits & zero quarantines
        assert world.applied_counts == {"act-8261b85087d61788": 1}
        assert ledger.quarantined_assets("match-asp-042") == []
        row = ledger.get_intent("act-8261b85087d61788")
        assert row is not None and row["status"] == AckStatus.COMMITTED.value

        # Verify world physical change
        obs_16 = adapter.observe("coordinator", current_world_ms=15000)
        assert obs_16.state_rev == 16
        assert obs_16.assets["fab_press_1"].availability == AssetAvailability.IDLE.value
        assert math.isclose(obs_16.assets["fab_press_1"].health, 0.94, rel_tol=1e-6)
        assert math.isclose(obs_16.resources["net_allocatable_kj"], 13.0 * ENERGY_KWH_TO_KJ, rel_tol=1e-6)
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# 3. Cross-Module Black-Box Pipeline (V1..V4B, MILP Daemon, AsyncFable, FX-10)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "variant_id",
    ["V1_RULES_FSM", "V2_RHC_ASTAR", "V2_SEARCH_HORIZON", "V3_SWARM_COORD", "V4B_HYBRID_ADV_ON"],
)
def test_acceptance_variants_offline_end_to_end(variant_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ADVISOR_ENABLED", "false")
    out_dir = tmp_path / f"eval_{variant_id}"
    res = run_evaluation(
        manifest_path=DEFAULT_MANIFEST_PATH,
        suite="e1_policy",
        variants=[variant_id],
        workers=1,
        out_dir=out_dir,
    )
    ep_path = Path(res["episodes_path"])
    assert ep_path.exists()
    rows = [json.loads(line) for line in ep_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) > 0
    for rec in rows:
        for field in CANONICAL_EPISODE_FIELDS:
            assert field in rec
        assert rec["status"] in ("OK", "TIMEOUT")
        assert rec["error_flag"] == 0
        assert rec["duplicate_effects"] == 0
        assert isinstance(rec["rejected_actions"], int) and rec["rejected_actions"] >= 0


def test_acceptance_v4b_hybrid_offline_local_double_and_sim_lab(tmp_path: Path) -> None:
    # Run V4B HybridAdvisorPolicy with DeterministicLocalDouble offline on ScenarioAMilestones
    world = ScenarioAMilestones("match-v4b-a42", seed=42)
    transport = LocalSimTransport(world)
    adapter = SwarmAdapter(transport, tick_ms=1000, max_obs_age_ms=2000)
    double = DeterministicLocalDouble(fault_mode="nominal", model_id="jev-1.14.0-mock")
    policy = HybridAdvisorPolicy(advisor=double, advisor_enabled=True, tick_ms=1000)
    policy.reset({"scenario_id": "ScenarioA"}, seed=42)

    rejected = 0
    trace_path = tmp_path / "v4b_trace.jsonl"
    with trace_path.open("w", encoding="utf-8") as f:
        for _ in range(15):
            if world.state["done"]:
                break
            obs = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
            prop = policy.act(obs)
            if prop is None:
                break
            cmd, rej = adapter.validate(obs, prop, current_world_ms=world.clock.world_ts_ms)
            if rej is not None or cmd is None:
                rejected += 1
                break
            rcpt = adapter.submit(cmd)
            next_obs = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
            outcomes = adapter.reconcile(next_obs)
            f.write(
                json.dumps(
                    {
                        "action_id": cmd.action_id,
                        "ack": rcpt.state,
                        "reconcile": [o.state for o in outcomes],
                    }
                )
                + "\n"
            )

    assert world.state["success"] is True
    assert rejected == 0
    assert len(world.applied_order) == len(set(world.applied_order))
    assert trace_path.exists() and len(trace_path.read_text(encoding="utf-8").splitlines()) >= 4

    # Also verify sim_lab Scenario A determinism
    s1 = run_scenario_a_deterministic(seed=42, variant="V1_RULES_FSM", out_path=str(tmp_path / "a1.jsonl"))
    s2 = run_scenario_a_deterministic(seed=42, variant="V1_RULES_FSM", out_path=str(tmp_path / "a2.jsonl"))
    assert s1["success"] is True and s1["verifier_violations"] == 0 and s1["final_milestone"] == 4
    assert (tmp_path / "a1.jsonl").read_bytes() == (tmp_path / "a2.jsonl").read_bytes()


def test_acceptance_resident_milp_daemon_warmup_determinism_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    recipes = load_recipes_yaml(domain="industry")
    snap = Snapshot(
        tick=0,
        state_rev=1,
        model_rev=1,
        domain="industry",
        milestone_idx=0,
        resources=(("batches", 0), ("energy", 6), ("metal", 0), ("ore", 2), ("parts", 1)),
        reserves=(("energy", 1), ("parts", 0)),
        assets=(
            ("assembler", "ACTIVE"),
            ("extractor", "ACTIVE"),
            ("fabricator", "ACTIVE"),
            ("refinery", "ACTIVE"),
        ),
        capacities=(("assembler", 1), ("extractor", 1), ("fabricator", 1), ("refinery", 1)),
        queues=(),
        obs_ages=(("assembler", 0), ("energy", 0), ("extractor", 0), ("fabricator", 0), ("ore", 0), ("parts", 0), ("refinery", 0)),
        solar_gen=2,
        battery_cap=12,
        horizon_deadline=6,
    )
    goal = Goal(target_batches=3, deadline_tick=6)
    budget = Budget(time_budget_ms=200.0, horizon_cap=6)

    daemon = ResidentMILPDaemon(backend="highspy", time_limit_ms=200.0, horizon_cap=6, tick_ms=100)
    warmup_ms = daemon.warmup()
    assert daemon.is_warmed_up
    assert warmup_ms >= 0.0

    # Deterministic repeat solves
    res1 = daemon.solve(snap, goal, recipes, budget=budget)
    res2 = daemon.solve(snap, goal, recipes, budget=budget)
    assert res1.status in ("FEASIBLE_OPTIMAL", "FEASIBLE_PARTIAL")
    assert res1.first_action == res2.first_action
    assert res1.proposed_plan == res2.proposed_plan

    # Fallback via PLANNER_MODE=fsm_only
    monkeypatch.setenv("PLANNER_MODE", "fsm_only")
    fb_res = daemon.solve(snap, goal, recipes, budget=budget)
    assert fb_res.diagnostics.get("circuit_breaker_tripped") is True
    assert fb_res.diagnostics.get("fallback") == "fsm_smart_rules"
    assert fb_res.first_action is not None

    # Fallback via circuit breaker (0ms budget timeouts)
    monkeypatch.delenv("PLANNER_MODE", raising=False)
    daemon.reset_circuit_breaker()
    for _ in range(3):
        to_res = daemon.solve(snap, goal, recipes, budget=Budget(time_budget_ms=0.0, horizon_cap=6))
        assert to_res.diagnostics.get("fallback") == "fsm_smart_rules"
    assert daemon.circuit_open is True


def test_acceptance_advisor_claude5_async_fable_and_fx10_live_reobs() -> None:
    fixtures = load_fx_fixtures()

    # 1. validate_claude5_payload rejects FX-11 obsolete payloads & accepts build_claude5_payload
    for model_id, bad_payload in fixtures["FX-11"]["obsolete_payloads"].items():
        ok, errs = validate_claude5_payload(bad_payload)
        assert not ok, f"Expected obsolete payload for {model_id} to fail validation"
        assert len(errs) >= 1

    good_sonnet = build_claude5_payload(
        model="claude-sonnet-5-5",
        messages=[{"role": "user", "content": "Select legal action"}],
    )
    assert good_sonnet["thinking"] == {"type": "between_tools"}
    assert validate_claude5_payload(good_sonnet)[0] is True

    good_fable = build_claude5_payload(
        model="claude-fable-5-2",
        effort="low",
        messages=[{"role": "user", "content": "Diagnose upstream fault"}],
    )
    assert good_fable["thinking"] == {"type": "adaptive"}
    assert good_fable["output_config"]["effort"] == "low"
    assert validate_claude5_payload(good_fable)[0] is True

    txt, err = extract_claude5_text({"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": "{}"}]})
    assert txt == "{}" and err is None
    txt_miss, err_miss = extract_claude5_text({"content": [{"type": "thinking", "thinking": "..."}]})
    assert txt_miss is None and err_miss == "missing_text_block"

    # 2. AsyncFableWorker non-blocking background planning + prefix trim + archive (B11)
    async def _run_fable() -> None:
        obs0 = fixture_to_observation(fixtures["FX-08"])
        worker = AsyncFableWorker(
            advisor=DeterministicLocalDouble(fault_mode="valid_plan", model_id="claude-fable-5-2", delay_ms=5.0),
            enabled=True,
        )
        task = worker.submit(obs0, timeout_ms=2000)
        assert task is not None
        await worker.wait_pending()

        # Advance live state: boot_reactor already executed -> prefix trimmed cleanly
        live_state = dict(obs0.state)
        live_state["reactor_online"] = True
        live_state["power"] = 70
        live_state["executed_actions"] = ["boot_reactor"]
        live_obs = Observation(
            fixture_id=obs0.fixture_id,
            revision=obs0.revision + 1,
            remaining_time_s=obs0.remaining_time_s,
            phase=obs0.phase,
            state=live_state,
            legal_options=list(obs0.legal_options),
            deadline_ms=obs0.deadline_ms,
        )
        ready = worker.poll_ready(live_obs, require_goal=True)
        assert ready is not None
        assert ready.trimmed_prefix_len == 1
        assert ready.plan == ["mine_ore", "fabricate_parts", "assemble_stage"]
        assert worker.accepted_count == 1
        assert len(worker.archive.top_k(match_id="FX-08", k=3)) == 1

    asyncio.run(_run_fable())

    # 3. FX-10 live re-observation & MIN_ADMIT_MS gate (B12)
    fx10 = fixtures["FX-10"]
    obs_1005 = fixture_to_observation(fx10)
    drift_cfg = fx10["live_drift"]
    obs_1006 = Observation(
        fixture_id="FX-10",
        revision=drift_cfg["new_revision"],
        remaining_time_s=obs_1005.remaining_time_s,
        phase=obs_1005.phase,
        state=dict(drift_cfg["mutated_state"]),
        legal_options=list(obs_1005.legal_options),
        deadline_ms=obs_1005.deadline_ms,
        irreversible=True,
    )

    delayed_double = DeterministicLocalDouble(
        fault_mode="nominal",
        model_id="jev-1.14.0-mock",
        delay_ms=float(drift_cfg["model_delay_ms"]),
    )
    out_fx10 = asyncio.run(
        run_safe_decision(
            obs_1005,
            delayed_double,
            get_live_obs=lambda: obs_1006,
            model_id="jev-1.14.0",
            irreversible=True,
        )
    )
    assert out_fx10["selected"] == "deorbit_pad_b"
    assert out_fx10["selected"] != "deorbit_pad_a"
    assert out_fx10["revision"] == 1006
    assert out_fx10["local_val_ms"] < 20.0

    # MIN_ADMIT_MS gate blocks <140ms calls upfront without invoking advisor
    tight_obs = Observation(
        fixture_id="FX-10",
        revision=1006,
        remaining_time_s=0.10,
        phase="DEORBIT_DECISION",
        state=dict(drift_cfg["mutated_state"]),
        legal_options=list(obs_1005.legal_options),
        deadline_ms=100,
        irreversible=True,
    )
    gate_double = DeterministicLocalDouble(fault_mode="nominal", model_id="jev-1.14.0")
    out_gated = asyncio.run(run_safe_decision(tight_obs, gate_double, model_id="jev-1.14.0"))
    assert out_gated["admitted"] is False
    assert out_gated["reason"] == "below_min_admit_ms"
    assert gate_double.calls_count == 0
    assert MIN_ADMIT_MS["jev-1.14.0"] == 140


# ---------------------------------------------------------------------------
# 4. Crash + Lost-ACK + Quorum/Veto Resilience (B2, B5, B6, B7, B8)
# ---------------------------------------------------------------------------
def test_acceptance_crash_pre_dispatch_b6_and_lost_ack_nivel0_b2_b7(tmp_path: Path) -> None:
    # Part A: Pre-dispatch crash (INTENT_WRITTEN) + external state_rev jump -> RECONCILED_NOT_APPLIED, 0 quarantines (B6)
    world_b = ScenarioBSharedClock("match-crash-b6", seed=11, variant="B1", support_revision=False, support_idempotency=False)
    world_b.advance_world(world_b.window_open_tick * world_b.clock.tick_ms)
    transport_b = LocalSimTransport(world_b, supports_action_lookup=False)
    adapter_b = SwarmAdapter(
        transport_b,
        tick_ms=world_b.clock.tick_ms,
        max_obs_age_ms=world_b.max_obs_age_ms,
        server_supports_revision=False,
        server_supports_idempotency=False,
    )
    ledger_a = DurableLedger(str(tmp_path / "crash.sqlite"), str(tmp_path / "crash.jsonl"))
    try:
        obs0 = adapter_b.observe("flight-ctrl-1", current_world_ms=world_b.clock.world_ts_ms)
        prop_lock = ActionProposal(
            proposal_id="prop-crash-1",
            origin="flight-ctrl-1",
            asset_id="ground-station-1",
            action_type="lock_pad",
            resource_req={"energy_kj": 0.0},
            expected_rev=obs0.state_rev,
            expires_at_tick=obs0.world_tick + 2,
        )
        cmd_lock, rej = adapter_b.validate(obs0, prop_lock, current_world_ms=world_b.clock.world_ts_ms)
        assert rej is None and cmd_lock is not None

        ok, _ = ledger_a.write_intent(cmd_lock, obs0.to_dict())
        assert ok

        # Simulate SIGKILL before network dispatch, then external competitor advances state_rev by +3
        world_b.revision += 3

        coord_rec = SingleWriterCoordinator(adapter_b, ledger_a)
        outcomes = asyncio.run(coord_rec.reconcile_unresolved("match-crash-b6"))
        assert outcomes == [(cmd_lock.action_id, AckStatus.RECONCILED_NOT_APPLIED.value)]
        assert ledger_a.quarantined_assets("match-crash-b6") == []
        assert ledger_a.get_intent(cmd_lock.action_id)["status"] == AckStatus.RECONCILED_NOT_APPLIED.value
    finally:
        ledger_a.close()

    # Part B: Lost ACK in Level 0 (support_revision=False, support_idempotency=False) -> 0 double commits (B2, B7)
    world_c = ScenarioCIndustrialOps("match-lost-ack-c", seed=77, support_revision=False, support_idempotency=False)
    # Trigger fault on fab-1 so repair_asset runs cleanly with parts=1 and energy=10
    world_c.assets["fab-1"] = AssetState(
        asset_id="fab-1",
        kind="fabricator",
        availability=AssetAvailability.FAULTED.value,
        fault_code="THERMAL_GUIDE_DRIFT",
        health=0.54,
        thermal_drift_mm=0.42,
    )
    world_c.state["parts"] = 2
    transport_c = LocalSimTransport(world_c, supports_action_lookup=False)
    transport_c.drop_next_ack = True

    ledger_b = DurableLedger(str(tmp_path / "lostack.sqlite"), str(tmp_path / "lostack.jsonl"))
    try:
        adapter_c = SwarmAdapter(
            transport_c,
            tick_ms=world_c.clock.tick_ms,
            max_obs_age_ms=2000,
            server_supports_revision=False,
            server_supports_idempotency=False,
            ledger=ledger_b,
        )
        obs_c = adapter_c.observe("coordinator", current_world_ms=world_c.clock.world_ts_ms)
        prop_rep = ActionProposal(
            proposal_id="prop-rep-1",
            origin="maintenance",
            asset_id="fab-1",
            action_type="repair_asset",
            resource_req={"energy_kj": 2.0 * ENERGY_KWH_TO_KJ, "parts": 1.0},
            expected_rev=obs_c.state_rev,
            expires_at_tick=obs_c.world_tick + 2,
            expected_post={"availability": AssetAvailability.IDLE.value},
        )
        cmd_rep, rej_c = adapter_c.validate(obs_c, prop_rep, current_world_ms=world_c.clock.world_ts_ms)
        assert rej_c is None and cmd_rep is not None

        receipt = adapter_c.submit(cmd_rep)
        assert receipt.state == AckStatus.UNCERTAIN_TRANSPORT.value

        # Server actually applied it once; verify single-flight lock prevents blind duplicate while uncertain
        _, locked_rej = adapter_c.validate(obs_c, prop_rep, current_world_ms=world_c.clock.world_ts_ms)
        assert locked_rej is not None and locked_rej.reason_code == "single_flight_asset_locked"

        next_obs_c = adapter_c.observe("coordinator", current_world_ms=world_c.clock.world_ts_ms)
        outcomes_c = adapter_c.reconcile(next_obs_c)
        assert len(outcomes_c) == 1
        assert outcomes_c[0].state == AckStatus.RECONCILED_APPLIED.value
        assert world_c.applied_order.count(cmd_rep.action_id) == 1
        assert ledger_b.quarantined_assets("match-lost-ack-c") == []
    finally:
        ledger_b.close()


def test_acceptance_quorum_veto_and_zero_timeout_retry_b8(tmp_path: Path) -> None:
    class _CountingTimeoutEnv:
        supports_idempotency = False
        supports_action_lookup = False

        def __init__(self) -> None:
            self.commit_calls = 0
            self.rev = 5
            self.energy_kj = 100000.0

        async def snapshot(self) -> Dict[str, Any]:
            return {
                "match_id": "match-b8",
                "state_rev": self.rev,
                "world_tick": 2,
                "resources": {"energy_kj": self.energy_kj, "ore": 4.0},
                "assets": {"rocket-1": {"asset_id": "rocket-1", "kind": "rocket", "availability": "IDLE"}},
                "last_applied_action_ids": [],
            }

        async def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
            return None

        async def commit(self, cmd: ActionCommand) -> SubmitReceipt:
            self.commit_calls += 1
            raise TimeoutError("simulated_wire_timeout")

    env = _CountingTimeoutEnv()
    ledger = DurableLedger(str(tmp_path / "b8.sqlite"), str(tmp_path / "b8.jsonl"))
    try:
        coord = create_coordinator(mode="single-async", env=env, ledger=ledger, max_actions_per_cycle=2)

        # Veto on rocket-1 blocks LAUNCH_STAGE and FABRICATE_PART, but allows INSPECT_AND_CONDITION
        p_launch = ActionProposal(
            proposal_id="p-launch",
            origin="operations",
            asset_id="rocket-1",
            action_type="LAUNCH_STAGE",
            resource_req={"energy_kj": 10000.0},
            expected_rev=5,
            expires_at_tick=4,
            priority=95,
        )
        p_fab = ActionProposal(
            proposal_id="p-fab",
            origin="operations",
            asset_id="rocket-1",
            action_type="FABRICATE_PART",
            resource_req={"energy_kj": 10000.0},
            expected_rev=5,
            expires_at_tick=4,
            priority=90,
        )
        p_repair = ActionProposal(
            proposal_id="p-repair",
            origin="maintenance",
            asset_id="rocket-1",
            action_type="INSPECT_AND_CONDITION",
            resource_req={"energy_kj": 10000.0},
            expected_rev=5,
            expires_at_tick=4,
            priority=80,
            veto_assets=("rocket-1",),
        )
        p_log = ActionProposal(
            proposal_id="p-log",
            origin="logistics",
            asset_id="rocket-1",
            action_type="ATTEST_LOGISTICS",
            expected_rev=5,
        )

        out = asyncio.run(
            coord.execute_cycle(
                "match-b8",
                {
                    "operations": lambda: [p_launch, p_fab],
                    "maintenance": lambda: [p_repair],
                    "logistics": lambda: [p_log],
                },
            )
        )
        # Only repair was approved; TimeoutError did NOT retry (commit_calls == 1)
        assert len(out["approved"]) == 1
        assert env.commit_calls == 1
        rej_reasons = {r for _, r in out["rejected"]}
        assert "MAINTENANCE_VETO" in rej_reasons
    finally:
        ledger.close()


# ---------------------------------------------------------------------------
# 5. Blind Evaluation + Dashboard (B13, B14)
# ---------------------------------------------------------------------------
def test_acceptance_blind_eval_smoke_and_dashboard_b14(tmp_path: Path) -> None:
    out_dir = tmp_path / "smoke_eval"
    eval_res = run_evaluation(
        manifest_path=DEFAULT_MANIFEST_PATH,
        suite="smoke_test",
        variants=["V1_RULES_FSM", "V2_RHC_ASTAR"],
        workers=2,
        aa_control=True,
        out_dir=out_dir,
    )
    ep_path = Path(eval_res["episodes_path"])
    assert ep_path.exists()
    rows = [json.loads(ln) for ln in ep_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # 24 cells * (AA1 + AA2 + V2_RHC_ASTAR) = 72 rows
    assert len(rows) == 72

    bundle = build_min_dashboard(ep_path, baseline="V1_RULES_FSM#AA1", print_output=False)
    summary_df = bundle["summary"]
    assert "warm_p95_ms" in summary_df.columns
    assert "warm_p95_ms" in bundle["rendered"]

    # Verify A/A zero-NaN BCa CI
    aa_contrasts = [c for c in bundle["contrasts"] if c["variant_id"] == "V1_RULES_FSM#AA2"]
    assert len(aa_contrasts) == 1
    aa = aa_contrasts[0]
    assert not math.isnan(aa["bca_low"]) and not math.isnan(aa["bca_high"])
    assert aa["delta_mean"] == 0.0
    assert aa["bca_low"] == 0.0 and aa["bca_high"] == 0.0

    # Verify ERROR episodes are imputed to worst case (0.0), never dropped from denominator
    corrupted_path = tmp_path / "episodes_with_error.jsonl"
    modified_rows = []
    injected_error = False
    for r in rows:
        rc = dict(r)
        if not injected_error and rc["variant_id"] == "V2_RHC_ASTAR":
            rc["status"] = "ERROR"
            rc["error_flag"] = 1
            rc["internal_score"] = 99.0  # dashboard must override to 0.0
            rc["completed"] = 1
            rc["final_milestone"] = 4
            injected_error = True
        modified_rows.append(rc)
    assert injected_error
    corrupted_path.write_text(
        "\n".join(json.dumps(r, sort_keys=True) for r in modified_rows) + "\n",
        encoding="utf-8",
    )

    err_stats = compute_dashboard_stats(corrupted_path, baseline="V1_RULES_FSM#AA1")
    v2_row = err_stats["summary"][err_stats["summary"]["variant_id"] == "V2_RHC_ASTAR"].iloc[0]
    assert int(v2_row["n_eps"]) == 24
    assert int(v2_row["non_ok"]) >= 1
    v2_contrast = [c for c in err_stats["contrasts"] if c["variant_id"] == "V2_RHC_ASTAR"][0]
    assert v2_contrast["n_pairs"] == 24


# ---------------------------------------------------------------------------
# 6. Isolation & Sealed Holdout (B9)
# ---------------------------------------------------------------------------
def test_acceptance_isolation_and_sealed_holdout(tmp_path: Path) -> None:
    # 1. Sealed holdout exists outside git repos
    assert DEFAULT_SEALED_DIR.exists()
    assert (DEFAULT_SEALED_DIR / "holdout_manifest.sha256").exists()
    assert (DEFAULT_SEALED_DIR / ".holdout.key").exists()
    assert (DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.enc").exists() or (
        DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age"
    ).exists()
    assert (DEFAULT_SEALED_DIR / "tests_hidden" / "test_hidden_suite.py").exists()

    # Verify sealed holdout unseals cleanly into isolated tmp_path
    sealed_file = (
        DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.enc"
        if (DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.enc").exists()
        else DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age"
    )
    dest = tmp_path / "unsealed_check"
    unsealed_path = unseal_archive(
        archive_path=sealed_file,
        key_path=DEFAULT_SEALED_DIR / ".holdout.key",
        dest_dir=dest,
        read_only=False,
    )
    assert (unsealed_path / "holdout_specs.json").exists()
    manifest_lines = [
        ln.strip()
        for ln in (DEFAULT_SEALED_DIR / "holdout_manifest.sha256").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    assert any(sealed_file.name in ln and compute_file_sha256(sealed_file) in ln for ln in manifest_lines)

    # 2. tests_hidden/ MUST NOT exist inside swarm-rocket/ or swarm-rocket-lab/ (Fix B9)
    assert not any(REPO_ROOT.rglob("tests_hidden"))
    git_ls = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "tests_hidden" not in git_ls.stdout

    lab_root = Path("/home/user/swarm-rocket-lab")
    if lab_root.exists():
        assert not any(lab_root.rglob("tests_hidden"))

    # 3. /home/user/pyproject.toml (rhi_sim) remains intact
    rhi_pyproject = Path("/home/user/pyproject.toml")
    assert rhi_pyproject.exists()
    rhi_text = rhi_pyproject.read_text(encoding="utf-8")
    assert "rhi_sim" in rhi_text or "rhi-sim" in rhi_text
