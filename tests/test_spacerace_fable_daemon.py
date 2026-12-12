"""Offline tests for Space Race Claude Fable 5.2 Strategist, OutcomeGrader,
DynamicWorkflowRunner, MissionStateMachine, SpaceRaceDaemon, HTTP /status & /health, and CLI.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Dict, List

import httpx
import pytest

from swarm_rocket.advisor import DurableProxyClient, validate_claude5_payload
from swarm_rocket.spacerace.fable_strategist import (
    DEFAULT_WORKFLOW_CONCURRENCY,
    FABLE_52_MODEL,
    FABLE_52_SYSTEM_PROMPT,
    MAX_WORKFLOW_CONCURRENCY,
    SONNET_55_MODEL,
    CriterionVerdict,
    DynamicWorkflowRunner,
    FablePrefixMutationError,
    FableSessionState,
    FableStrategist,
    GradeVerdict,
    OutcomeGrader,
    StrategistCostLedger,
    WorkflowProgressEvent,
    build_fable_system_prompt,
    calibrate_effort,
    distill_store_telemetry,
    extract_fable_response,
    is_fable_enabled,
)
from swarm_rocket.verified_archive import VerifiedArchive


# ---------------------------------------------------------------------------
# 1. Prompting Claude Fable 5.2 Tests
# ---------------------------------------------------------------------------
def test_fable_system_prompt_follows_52_guidelines() -> None:
    prompt = FABLE_52_SYSTEM_PROMPT
    assert "owner and long-term maintainer" in prompt
    assert "# Finishing work" in prompt
    assert "# Communicating clearly" in prompt
    assert "ASD-STE100" in prompt
    assert "launch_azimuth_deg" in prompt
    assert "tof_hours" in prompt
    assert "throttle=0.0" in prompt
    # Must NOT ask for internal reasoning extraction or inject legacy anti-thinking / fake token budgets
    low = prompt.lower()
    assert "reproduce your internal reasoning" not in low
    assert "answer directly without deliberating" not in low
    assert "treat that answer as done" not in low
    assert "token budget" not in low

    no_owner = build_fable_system_prompt(include_ownership=False, include_progress_updates=False)
    assert "owner and long-term maintainer" not in no_owner
    assert "# Communicating clearly" not in no_owner


def test_calibrate_effort_mapping() -> None:
    assert calibrate_effort("periodic", complexity="routine") == "low"
    assert calibrate_effort("periodic", complexity="standard") == "medium"
    assert calibrate_effort("rfp") == "medium"
    assert calibrate_effort("assay") == "medium"
    assert calibrate_effort("crash", prior_failures=0) == "high"
    assert calibrate_effort("crash", prior_failures=2) == "xhigh"
    assert calibrate_effort("manual") == "high"
    assert calibrate_effort("periodic", complexity="extreme") == "xhigh"


def test_fable_session_immutable_prefix_and_mid_turn_injection() -> None:
    tools = [
        {
            "name": "query_local_db",
            "description": "Read local SQLite telemetry",
            "input_schema": {"type": "object", "properties": {}},
        }
    ]
    sess = FableSessionState(session_id="sess-1", tools=tuple(tools))
    original_hash = sess.prefix_hash

    sess.append_user_turn({"tick": 10, "cash_usd": 4_000_000.0})
    payload1 = sess.build_payload(effort="high", cache_control={"type": "ephemeral"})
    ok, errs = validate_claude5_payload(payload1)
    assert ok, f"Expected valid Claude 5.2 payload, got {errs}"
    assert payload1["thinking"]["type"] == "adaptive"
    assert payload1["output_config"]["effort"] == "high"

    # Mutating system or tools mid-conversation MUST raise FablePrefixMutationError (avoiding API 400)
    with pytest.raises(FablePrefixMutationError):
        sess.build_payload(effort="high", system_override="Mutated system prompt")
    with pytest.raises(FablePrefixMutationError):
        sess.build_payload(effort="high", tools_override=[])

    # Append assistant response then inject new runtime instruction strictly in newest user turn
    sess.append_assistant_turn([{"type": "text", "text": '{"summary":"ok","handoff_recap":"ok","recommended_actions":[]}'}])
    sess.inject_instruction("Prioritize booster landing recovery over second pad build.")
    sess.append_user_turn({"tick": 40, "cash_usd": 3_500_000.0})

    assert sess.prefix_hash == original_hash
    payload2 = sess.build_payload(effort="medium")
    assert payload2["system"] == sess.system_blocks
    assert payload2["tools"] == sess.tools_list
    assert len(payload2["messages"]) == 3
    # First turn untouched; new directive lives strictly in newest user turn
    assert "[RUNTIME DIRECTIVE UPDATE]" not in payload2["messages"][0]["content"]
    assert "[RUNTIME DIRECTIVE UPDATE]" in payload2["messages"][2]["content"]
    assert "Prioritize booster landing recovery" in payload2["messages"][2]["content"]


def test_extract_fable_response_progress_and_refusal() -> None:
    refusal = extract_fable_response(
        {
            "model": FABLE_52_MODEL,
            "stop_reason": "refusal",
            "stop_details": {"category": "reasoning_extraction"},
            "content": [{"type": "thinking", "thinking": "Evaluating telemetry"}],
            "usage": {"input_tokens": 100, "output_tokens": 10},
        }
    )
    assert not refusal["ok"]
    assert refusal["error_code"] == "refusal"
    assert refusal["refusal_category"] == "reasoning_extraction"
    assert refusal["progress_updates"] == ["Evaluating telemetry"]


# ---------------------------------------------------------------------------
# 2. Plan-Big-Execute-Small (FableStrategist) Tests
# ---------------------------------------------------------------------------
def test_fable_disabled_by_default_unless_both_env_vars_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("FABLE_ENABLED", raising=False)
    assert not is_fable_enabled()

    st = FableStrategist()
    assert not st.is_enabled()

    # Only ANTHROPIC_API_KEY -> still disabled
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-only")
    assert not is_fable_enabled()
    assert not FableStrategist().is_enabled()

    # Only FABLE_ENABLED=true -> still disabled
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("FABLE_ENABLED", "true")
    assert not is_fable_enabled()
    assert not FableStrategist().is_enabled()

    # Both set -> enabled
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-both")
    assert is_fable_enabled()
    assert FableStrategist().is_enabled()

    # Run while explicitly disabled -> zero external calls
    disabled_st = FableStrategist(enabled=False)
    res = asyncio.run(disabled_st.run_once({"tick": 5, "cash_usd": 4_000_000.0}))
    assert not res.verified
    assert res.error_code == "fable_disabled"


def test_fable_strategist_async_non_blocking_mock_transport_and_cost_ledger() -> None:
    captured_requests: List[Dict[str, Any]] = []
    captured_headers: List[Dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(dict(request.headers))
        body = json.loads(request.content.decode("utf-8"))
        captured_requests.append(body)
        return httpx.Response(
            200,
            json={
                "id": f"msg_{len(captured_requests)}",
                "type": "message",
                "role": "assistant",
                "model": FABLE_52_MODEL,
                "stop_reason": "end_turn",
                "content": [
                    {"type": "thinking", "thinking": "Checked weather clearance and fuel balances."},
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "summary": "Purchase methalox and hydrolox for starter lifter.",
                                "handoff_recap": (
                                    "Observed dry starter rocket and clear Cape weather. "
                                    "Recommended spot_trade for 415t LOX. "
                                    "Control loop should submit idempotent batch next tick."
                                ),
                                "recommended_actions": [
                                    {
                                        "kind": "spot_trade",
                                        "node_id": "earth",
                                        "commodity": "lox",
                                        "delta_tonnes": 415.0,
                                    }
                                ],
                                "priority_missions": ["starter_leo_ascent"],
                            }
                        ),
                    },
                ],
                "usage": {
                    "input_tokens": 1500,
                    "output_tokens": 220,
                    "cache_read_input_tokens": 1200,
                    "cache_creation_input_tokens": 300,
                },
            },
        )

    def durable_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "stale": False, "violations": []})

    async def _run() -> None:
        archive = VerifiedArchive(":memory:")
        durable = DurableProxyClient(transport=httpx.MockTransport(durable_handler))
        strategist = FableStrategist(
            api_key="sk-secret-do-not-expose",
            interval_s=30.0,
            transport=httpx.MockTransport(handler),
            durable_client=durable,
            archive=archive,
            match_id="match-01",
        )
        store_dict = {
            "tick": 20,
            "cash_usd": 4_000_000.0,
            "home_spaceport": {"min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0},
            "home_weather": {"clearance": "clear"},
        }

        # Trigger non-blocking from 1 s loop
        t0 = time.perf_counter()
        task = strategist.maybe_trigger(store_dict, now_s=100.0, event_kind="periodic")
        submit_ms = (time.perf_counter() - t0) * 1000.0
        assert task is not None
        assert submit_ms < 50.0  # 0 ms blocking on 1 s control loop

        # While in flight or within 30 s cooldown, periodic trigger is suppressed
        assert strategist.maybe_trigger(store_dict, now_s=105.0, event_kind="periodic") is None

        directive = await strategist.wait_active()
        assert directive is not None
        assert directive.verified is True
        assert directive.effort == "medium"
        assert directive.durable_check is not None and directive.durable_check["ok"] is True
        assert len(directive.recommended_actions) == 1
        assert strategist.poll_latest_directive() is directive
        assert strategist.poll_latest_directive() is None

        # Verified facts persisted into VerifiedArchive
        assert archive.count("match-01") == 1

        # Immediate event trigger ("crash") bypasses 30 s periodic cooldown and raises effort to "high"
        task2 = strategist.maybe_trigger(
            store_dict,
            now_s=110.0,
            event_kind="crash",
            event_payload={"assembly_id": "asm_starter_lifter_1", "outcome": "max_q_exceeded"},
        )
        assert task2 is not None
        dir2 = await strategist.wait_active()
        assert dir2 is not None
        assert dir2.effort == "high"
        assert dir2.verified is True

        # Check Fable 5.2 wire headers & prefix immutability across both turns
        assert len(captured_requests) == 2
        assert captured_headers[0].get("anthropic-version") == "2026-10-21"
        assert "thinking-display-updates-2026-08-18" in (captured_headers[0].get("anthropic-beta") or "")
        assert captured_requests[0]["system"] == captured_requests[1]["system"]
        assert len(captured_requests[1]["messages"]) == 3  # append-only!

        # Status snapshot exposes metrics and NEVER leaks secret API keys
        snap = strategist.status_snapshot()
        snap_str = json.dumps(snap)
        assert "sk-secret-do-not-expose" not in snap_str
        assert snap["runs_total"] == 2
        assert snap["cost_ledger"]["total_cost_usd"] > 0.0

        await strategist.aclose()
        archive.close()

    asyncio.run(_run())


def test_fable_strategist_refusal_falls_back_to_sonnet() -> None:
    calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        model = body["model"]
        calls.append(model)
        if model == FABLE_52_MODEL:
            return httpx.Response(
                200,
                json={
                    "id": "msg_refuse",
                    "type": "message",
                    "role": "assistant",
                    "model": FABLE_52_MODEL,
                    "stop_reason": "refusal",
                    "stop_details": {"category": "reasoning_extraction"},
                    "content": [],
                    "usage": {"input_tokens": 500, "output_tokens": 0},
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "msg_sonnet_ok",
                "type": "message",
                "role": "assistant",
                "model": SONNET_55_MODEL,
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "summary": "Hold launch during wind shear caution.",
                                "handoff_recap": "Refusal fallback succeeded on Sonnet 5.5.",
                                "recommended_actions": [],
                            }
                        ),
                    }
                ],
                "usage": {"input_tokens": 600, "output_tokens": 80},
            },
        )

    async def _run() -> None:
        st = FableStrategist(transport=httpx.MockTransport(handler))
        directive = await st.run_once({"tick": 15, "cash_usd": 3_900_000.0}, trigger_kind="assay")
        assert calls == [FABLE_52_MODEL, SONNET_55_MODEL]
        assert directive.verified is True
        assert directive.model_id == SONNET_55_MODEL
        assert directive.refusal_category == "reasoning_extraction"
        assert st.status_snapshot()["refusal_count"] == 1
        assert st.cost_ledger.worker_input_share > 0.0
        await st.aclose()

    asyncio.run(_run())


def test_cost_ledger_budget_cap_blocks_further_triggers() -> None:
    ledger = StrategistCostLedger(max_session_cost_usd=0.01)
    ledger.record("orchestrator", FABLE_52_MODEL, input_tokens=2000, output_tokens=200)
    assert ledger.budget_exhausted

    st = FableStrategist(
        planner_fn=lambda data, eff: asyncio.sleep(0, result={"summary": "x", "handoff_recap": "x", "recommended_actions": []}),
        max_session_cost_usd=0.005,
    )
    st.cost_ledger.record("orchestrator", FABLE_52_MODEL, input_tokens=1000, output_tokens=200)
    ok, reason = st.should_trigger(event_kind="crash")
    assert not ok
    assert reason == "session_budget_exhausted"


# ---------------------------------------------------------------------------
# 3. Verify-With-Outcome-Grader Tests
# ---------------------------------------------------------------------------
def test_outcome_grader_vm_script_and_bounded_revision_loop() -> None:
    def mock_sim(source: str, seed: int = 0) -> Dict[str, Any]:
        if "GAIN = 1.0" in source:
            return {"ok": True, "diagnostic": f"orbit achieved seed={seed}", "peak_q_pa": 31000.0}
        return {"ok": False, "diagnostic": f"apoapsis too low seed={seed}", "peak_q_pa": 55000.0}

    grader = OutcomeGrader(flight_sim_fn=mock_sim)

    bad_draft = """import os
def step(telem, mem):
    return {"pitch_deg": 45.0}
"""
    v0 = grader.grade_vm_script(bad_draft, mode="flight", seeds=(0, 1))
    assert not v0.passed
    assert v0.status == "needs_revision"
    assert "Criteria 0/3 passed." in v0.scoreboard
    assert "vm_grammar_and_budgets" in v0.feedback

    def revise(src: str, verdict: GradeVerdict, iteration: int) -> str:
        if iteration == 0:
            # Fixes lint & explicit throttle/pitch, but GAIN still wrong for RK4
            return (
                "import math\n"
                "GAIN = 0.5\n"
                "def step(telem, mem):\n"
                "    if telem.get('alt_m', 0.0) > 160000.0:\n"
                "        return {'throttle': 0.0, 'pitch_deg': 0.0}\n"
                "    return {'throttle': 1.0, 'pitch_deg': 45.0 * GAIN}\n"
            )
        return src.replace("GAIN = 0.5", "GAIN = 1.0")

    loop_res = grader.grade_and_revise(
        bad_draft,
        grade_fn=lambda s: grader.grade_vm_script(s, mode="flight", seeds=(0, 1, 2)),
        revise_fn=revise,
        max_iterations=4,
    )
    assert loop_res.satisfied
    assert loop_res.status == "satisfied"
    assert loop_res.iterations == 3
    assert len(loop_res.history) == 3
    assert loop_res.final_verdict.scoreboard == "Criteria 3/3 passed."

    # Verify strict max_iterations bound when revisions never converge
    stuck = grader.grade_and_revise(
        bad_draft,
        grade_fn=lambda s: grader.grade_vm_script(s, mode="flight", seeds=(0,)),
        revise_fn=lambda s, v, i: s,
        max_iterations=2,
    )
    assert not stuck.satisfied
    assert stuck.status == "max_iterations_reached"
    assert stuck.iterations == 2


def test_outcome_grader_action_batch_strict_checks() -> None:
    grader = OutcomeGrader()
    state = {
        "cash_usd": 4_000_000.0,
        "home_spaceport": {"min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0},
        "home_weather": {"clearance": "scrub"},
    }

    # Fails azimuth corridor & unsafe weather_override during scrub
    bad_batch = [
        {
            "kind": "launch_transit",
            "assembly_id": "asm_starter_lifter_1",
            "destination_node": "leo_return",
            "launch_azimuth_deg": 15.0,
            "weather_override": True,
        }
    ]
    v_bad = grader.grade_action_batch(bad_batch, state_snapshot=state)
    assert not v_bad.passed
    assert "explicit_astrodynamics" in v_bad.feedback
    assert "weather_and_cash_safety" in v_bad.feedback

    # Passes clean clear-weather batch
    state_clear = dict(state, home_weather={"clearance": "clear"})
    good_batch = [
        {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 415.0},
        {
            "kind": "launch_transit",
            "assembly_id": "asm_starter_lifter_1",
            "destination_node": "leo_return",
            "launch_azimuth_deg": 51.6,
        },
    ]
    v_good = grader.grade_action_batch(good_batch, state_snapshot=state_clear)
    assert v_good.passed, v_good.feedback

    # Async secondary stateless grader hook
    async def sec_judge(artifact: Any, rubric: Any) -> CriterionVerdict:
        return CriterionVerdict(name="secondary_policy_check", met=True, evidence="Secondary stateless rubric pass.")

    grader_with_sec = OutcomeGrader(secondary_llm_grader=sec_judge)
    v_async = asyncio.run(grader_with_sec.grade_action_batch_async(good_batch, state_snapshot=state_clear))
    assert v_async.passed
    assert any(c.name == "secondary_policy_check" for c in v_async.criteria_results)


# ---------------------------------------------------------------------------
# 4. Dynamic Workflows (DynamicWorkflowRunner) Tests
# ---------------------------------------------------------------------------
def test_dynamic_workflow_runner_concurrency_bounds_and_cache() -> None:
    assert DynamicWorkflowRunner().max_concurrency == DEFAULT_WORKFLOW_CONCURRENCY
    assert DynamicWorkflowRunner(max_concurrency=MAX_WORKFLOW_CONCURRENCY).max_concurrency == 256
    with pytest.raises(ValueError):
        DynamicWorkflowRunner(max_concurrency=0)
    with pytest.raises(ValueError):
        DynamicWorkflowRunner(max_concurrency=257)

    async def _run() -> None:
        runner = DynamicWorkflowRunner(max_concurrency=4)
        progress_events: List[WorkflowProgressEvent] = []
        calls = 0

        async def work(x: int) -> int:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.01)
            return x * x

        res1 = await runner.parallel(
            list(range(12)),
            work,
            phase="sweep",
            cache_key_fn=lambda x: f"k-{x}",
            on_progress=progress_events.append,
        )
        assert res1.total == 12
        assert res1.succeeded == 12
        assert res1.failed == 0
        assert res1.max_observed_concurrency <= 4
        assert [r.value for r in res1.results] == [x * x for x in range(12)]
        assert len(progress_events) == 12
        assert calls == 12

        # Resumable cache: re-running same keys hits cache with 0 new worker invocations
        res2 = await runner.parallel(list(range(12)), work, cache_key_fn=lambda x: f"k-{x}")
        assert all(r.from_cache for r in res2.results)
        assert calls == 12

    asyncio.run(_run())


def test_dynamic_workflow_pipeline_adversarial_and_sweeps() -> None:
    async def _run() -> None:
        runner = DynamicWorkflowRunner(max_concurrency=8)

        # Pipeline streaming
        pipe = await runner.pipeline(
            [1, 2, 3, 4],
            stages=[
                ("double", lambda x: x * 2),
                ("add_one", lambda x: x + 1),
            ],
        )
        assert pipe.succeeded == 4
        assert [r.value for r in pipe.results] == [3, 5, 7, 9]

        # Adversarial verification: skeptic ONLY runs on verifier-confirmed items!
        skeptic_calls: List[str] = []

        async def verify(claim: str) -> Dict[str, Any]:
            return {"confirmed": claim != "false_claim", "claim": claim}

        async def skeptic(pair: Any) -> Dict[str, Any]:
            claim, _ = pair
            skeptic_calls.append(claim)
            return {"upheld": claim == "solid_claim", "reason": "checked"}

        adv = await runner.run_adversarial_verification(
            ["solid_claim", "weak_claim", "false_claim"],
            verify_fn=verify,
            skeptic_fn=skeptic,
        )
        assert skeptic_calls == ["solid_claim", "weak_claim"]  # false_claim skipped at $0!
        assert adv["verifier_confirmed"] == 2
        assert adv["skeptic_upheld"] == 1
        assert adv["skeptic_overturned"] == 1

        # Parallel RK4 sweep + trajectory ranking
        rk4_res = await runner.sweep_rk4_seeds(
            "def step(telem, mem): return {'throttle': 0.0, 'pitch_deg': 0.0}",
            seeds=list(range(10)),
            sim_fn=lambda src, seed=0: {"ok": seed != 7, "diagnostic": f"seed={seed}"},
        )
        assert rk4_res.total == 10
        assert sum(1 for r in rk4_res.results if r.value["ok"]) == 9

        traj = await runner.sweep_trajectories(
            [{"tof_h": 72, "dv": 4.2}, {"tof_h": 84, "dv": 3.85}, {"tof_h": 96, "dv": 4.05}],
            eval_fn=lambda c: {"tof_hours": c["tof_h"], "dv_total_kms": c["dv"], "feasible": True},
            top_k=2,
            score_key="dv_total_kms",
        )
        assert traj["feasible_count"] == 3
        assert [t["tof_hours"] for t in traj["top_k"]] == [84, 96]

    asyncio.run(_run())


def test_distill_store_telemetry_strips_bulky_arrays() -> None:
    class MockStore:
        def get_latest_state(self) -> Dict[str, Any]:
            return {"tick": 42, "cash_usd": 3_800_000.0, "home_spaceport_id": "earth_kourou"}

        def last_cursor(self) -> Any:
            return (1, 105)

        def get_flight_playbacks(self, limit: int = 8) -> List[Dict[str, Any]]:
            return [{"id": "flt-1", "outcome": "success", "telemetry": [{"t": i} for i in range(500)]}]

        def get_receipts(self, limit: int = 8) -> List[Dict[str, Any]]:
            return [{"ok": True, "summary": "refueled"}]

        def get_recent_packets(self, limit: int = 16) -> List[Dict[str, Any]]:
            return [{"seq": 105, "tick": 43, "kind": "assay_discovery", "data": {"node_id": "shackleton_rim"}}]

        def summary_stats(self) -> Dict[str, Any]:
            return {"packets": 105}

    digest = distill_store_telemetry(MockStore(), trigger_kind="assay")
    assert digest["tick"] == 43
    assert digest["cursor"] == {"stream_epoch": 1, "seq": 105}
    assert "telemetry" not in digest["recent_flights"][0]
    assert len(digest["recent_assays"]) == 1


# ---------------------------------------------------------------------------
# 5. Real Cross-Module Integration (vm_linter + rk4_twin + flight_programs + actions)
# ---------------------------------------------------------------------------
def test_outcome_grader_and_workflow_runner_with_real_flight_vm_and_actions() -> None:
    from swarm_rocket.spacerace.flight_programs import (
        SITE_AUTONOMY_FDIR_SRC,
        STARTER_LEO_ASCENT_SRC,
    )

    grader = OutcomeGrader()

    # Real vm_linter + real 0.5 s rk4_twin flight verification
    v_flight = grader.grade_vm_script(STARTER_LEO_ASCENT_SRC, mode="flight", seeds=(0, 1))
    assert v_flight.passed, v_flight.feedback
    assert v_flight.scoreboard == "Criteria 3/3 passed."

    # Real vm_linter + real site autonomy FDIR verification
    v_site = grader.grade_vm_script(SITE_AUTONOMY_FDIR_SRC, mode="site", scenario_cfg="lunar_night", seeds=(0,))
    assert v_site.passed, v_site.feedback
    assert v_site.scoreboard == "Criteria 2/2 passed."

    # Real actions.validate_action strict deny_unknown_fields check
    v_unknown = grader.grade_action_batch(
        [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 10.0, "bogus_field": 123}]
    )
    assert not v_unknown.passed
    assert "strict_action_schema" in v_unknown.feedback

    # Real parallel RK4 sweep via DynamicWorkflowRunner
    async def _run() -> None:
        runner = DynamicWorkflowRunner(max_concurrency=4)
        sw = await runner.sweep_rk4_seeds(STARTER_LEO_ASCENT_SRC, seeds=(0, 1, 2))
        assert sw.succeeded == 3
        assert all(r.value["ok"] for r in sw.results)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. MissionStateMachine (SQLite WAL Durability & Verified-Packet-Only Transitions)
# ---------------------------------------------------------------------------
def test_mission_state_machine_advances_only_on_verified_packets_and_survives_restart(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.daemon import MissionStateMachine

    db_file = tmp_path / "missions_wal.sqlite"
    sm = MissionStateMachine(db_file)
    m = sm.create_mission(
        "m-apollo-01",
        assembly_id="asm_starter_lifter_1",
        destination_node="leo_return",
        spaceport_id="earth_cape_canaveral",
        target_inc_deg=28.6,
        kit_id="kit-hab-01",
        requires_pad_build=True,
    )
    assert m.state == "PLANNED"

    # Queuing HTTP 200 (mark_step_submitted) MUST NOT advance state
    sm.mark_step_submitted("m-apollo-01", "pad_build", "sr-m-apollo-01-pad_build-t1", tick=1)
    assert sm.get_mission("m-apollo-01").state == "PLANNED"  # type: ignore[union-attr]
    assert sm.get_mission("m-apollo-01").pending_step == "pad_build"  # type: ignore[union-attr]

    # Unverified packet kinds (telemetry_pulse, order_fill, dm_received) MUST NOT advance state
    assert sm.apply_verified_packet({"seq": 1, "tick": 2, "kind": "telemetry_pulse", "data": {"tick": 2}}) == []
    assert sm.apply_verified_packet({"seq": 2, "tick": 2, "kind": "order_fill", "data": {"quantity": 5.0}}) == []
    assert sm.get_mission("m-apollo-01").state == "PLANNED"  # type: ignore[union-attr]

    # Verified action_receipt advances PLANNED -> PAD_BUILD
    t1 = sm.apply_verified_packet(
        {
            "seq": 3,
            "tick": 3,
            "kind": "action_receipt",
            "data": {"ok": True, "summary": "Built Earth pad at earth_cape_canaveral", "tick": 3},
        },
        stream_epoch=0,
    )
    assert len(t1) == 1 and t1[0].from_state == "PLANNED" and t1[0].to_state == "PAD_BUILD"

    # Replaying identical (stream_epoch, seq) is strictly idempotent (zero duplicate transitions)
    assert (
        sm.apply_verified_packet(
            {
                "seq": 3,
                "tick": 3,
                "kind": "action_receipt",
                "data": {"ok": True, "summary": "Built Earth pad at earth_cape_canaveral", "tick": 3},
            },
            stream_epoch=0,
        )
        == []
    )

    # Simulate process crash (close DB) and restart on same SQLite WAL file
    sm.mark_step_submitted("m-apollo-01", "fuel", "sr-m-apollo-01-fuel-t4", tick=4)
    sm.close()

    sm2 = MissionStateMachine(db_file)
    restored = sm2.get_mission("m-apollo-01")
    assert restored is not None
    assert restored.state == "PAD_BUILD"
    assert restored.pending_step == "fuel"
    assert restored.pending_idempotency_key == "sr-m-apollo-01-fuel-t4"

    # Continue full verified lifecycle: PAD_BUILD -> FUELED -> VM_UPLOADED -> LAUNCHED -> ARRIVED -> DEPLOYED
    t2 = sm2.apply_verified_packet(
        {
            "seq": 4,
            "tick": 5,
            "kind": "action_receipt",
            "data": {"ok": True, "summary": "Refueled asm_starter_lifter_1", "tick": 5},
        },
        stream_epoch=0,
    )
    assert t2[0].to_state == "FUELED"

    sm2.mark_step_submitted("m-apollo-01", "upload_vm", "sr-m-apollo-01-upload_vm-t6", tick=6)
    t3 = sm2.apply_verified_packet(
        {
            "seq": 5,
            "tick": 6,
            "kind": "action_receipt",
            "data": {"ok": True, "summary": "Bound flight software ascent_v1 to asm_starter_lifter_1", "tick": 6},
        },
        stream_epoch=0,
    )
    assert t3[0].to_state == "VM_UPLOADED"

    sm2.mark_step_submitted("m-apollo-01", "launch", "sr-m-apollo-01-launch-t7", tick=7)
    t4 = sm2.apply_verified_packet(
        {
            "seq": 6,
            "tick": 7,
            "kind": "action_receipt",
            "data": {
                "ok": True,
                "summary": "Launched asm_starter_lifter_1 -> leo_return",
                "created_id": "tr-leo-01",
                "tick": 7,
            },
        },
        stream_epoch=0,
    )
    assert t4[0].to_state == "LAUNCHED"
    assert sm2.get_mission("m-apollo-01").transit_id == "tr-leo-01"  # type: ignore[union-attr]

    t5 = sm2.apply_verified_packet(
        {
            "seq": 7,
            "tick": 8,
            "kind": "flight_playback",
            "data": {
                "id": "flt-01",
                "assembly_id": "asm_starter_lifter_1",
                "to_node": "leo_return",
                "phase": "ascent",
                "outcome": "success",
                "diagnostic": "Orbit achieved 172 x 235 km",
                "achieved_apoapsis_m": 235000.0,
                "achieved_periapsis_m": 172000.0,
            },
        },
        stream_epoch=0,
    )
    assert t5[0].to_state == "ARRIVED"

    sm2.mark_step_submitted("m-apollo-01", "deploy_kit", "sr-m-apollo-01-deploy-t9", tick=9)
    t6 = sm2.apply_verified_packet(
        {
            "seq": 8,
            "tick": 9,
            "kind": "action_receipt",
            "data": {"ok": True, "summary": "Deployed kit-hab-01 at leo_return", "tick": 9},
        },
        stream_epoch=0,
    )
    assert t6[0].to_state == "DEPLOYED"
    assert len(sm2.get_transitions("m-apollo-01")) == 6

    # Assay discovery and event failure transitions on separate missions
    sm2.create_mission("m-luna-assay", assembly_id="asm_probe_2", destination_node="shackleton_rim")
    sm2.mark_step_submitted("m-luna-assay", "fuel", "k-f", tick=10)
    sm2.apply_verified_packet({"seq": 10, "tick": 10, "kind": "action_receipt", "data": {"ok": True, "summary": "Refueled asm_probe_2"}})
    sm2.mark_step_submitted("m-luna-assay", "upload_vm", "k-u", tick=11)
    sm2.apply_verified_packet({"seq": 11, "tick": 11, "kind": "action_receipt", "data": {"ok": True, "summary": "Bound software to asm_probe_2"}})
    sm2.mark_step_submitted("m-luna-assay", "launch", "k-l", tick=12)
    sm2.apply_verified_packet({"seq": 12, "tick": 12, "kind": "action_receipt", "data": {"ok": True, "summary": "Launched asm_probe_2"}})
    ta = sm2.apply_verified_packet(
        {
            "seq": 13,
            "tick": 15,
            "kind": "assay_discovery",
            "data": {"node_id": "shackleton_rim", "survey_level": 2, "discovered_quirk": "polar_ridge"},
        }
    )
    assert len(ta) == 1 and ta[0].to_state == "ARRIVED"

    sm2.create_mission("m-fault", assembly_id="asm_fault_3", destination_node="leo_return")
    # V3 P0 #2: thermal_runaway is a non-terminal alert (does NOT mark mission FAILED)
    ta_alert = sm2.apply_verified_packet(
        {
            "seq": 14,
            "tick": 16,
            "kind": "event",
            "data": {"category": "thermal_runaway", "message": "Assembly asm_fault_3 exceeded 395 K"},
        }
    )
    assert ta_alert == []
    m_fault = sm2.get_mission("m-fault")
    assert m_fault is not None and m_fault.state == "PLANNED"
    assert (m_fault.metadata.get("last_alert") or {}).get("category") == "thermal_runaway"

    # Whole-word "rudder" must NOT trigger false RUD failure, whereas explicit RUD does
    assert (
        sm2.apply_verified_packet(
            {"seq": 15, "tick": 17, "kind": "event", "data": {"category": "info", "message": "Assembly asm_fault_3 rudder check nominal"}}
        )
        == []
    )
    assert sm2.get_mission("m-fault").state == "PLANNED"  # type: ignore[union-attr]
    tf = sm2.apply_verified_packet(
        {
            "seq": 16,
            "tick": 18,
            "kind": "event",
            "data": {"category": "rud", "message": "Assembly asm_fault_3 suffered catastrophic RUD"},
        }
    )
    assert len(tf) == 1 and tf[0].to_state == "FAILED"
    sm2.close()


# ---------------------------------------------------------------------------
# 7. SpaceRaceDaemon Full Integration + HTTP /status & /health + CLI Tests
# ---------------------------------------------------------------------------
def test_spacerace_daemon_end_to_end_control_loop_and_http_status(tmp_path: Any) -> None:
    import urllib.error
    import urllib.request

    from swarm_rocket.spacerace.daemon import DaemonConfig, SpaceRaceDaemon
    from swarm_rocket.spacerace.protocol import SpaceRaceClient

    submitted_batches: List[Dict[str, Any]] = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/company/whoami":
            return httpx.Response(
                200,
                json={
                    "company_id": "co_test_01",
                    "name": "Orbital Foundry",
                    "tick": 10,
                    "cash_usd": 4_000_000.0,
                    "home_spaceport_id": "earth_cape_canaveral",
                    "home_spaceport": {"lat_deg": 28.57, "min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0},
                },
            )
        if path == "/v1/catalog":
            return httpx.Response(
                200,
                json={
                    "earth_spaceports": [
                        {
                            "id": "earth_cape_canaveral",
                            "name": "Cape Canaveral",
                            "lat_deg": 28.57,
                            "lon_deg": -80.65,
                            "min_azimuth_deg": 35.0,
                            "max_azimuth_deg": 120.0,
                        }
                    ]
                },
            )
        if path == "/v1/company/actions":
            body = json.loads(request.content.decode("utf-8"))
            submitted_batches.append(body)
            return httpx.Response(
                200,
                json={"ok": True, "company_id": "co_test_01", "queued": len(body["actions"]), "deduplicated": False},
            )
        return httpx.Response(404, json={"error": "not_found"})

    async def mock_planner(user_turn: Dict[str, Any], effort: str) -> Dict[str, Any]:
        return {
            "summary": "Adjust peering fees after crash diagnostic.",
            "handoff_recap": "Observed flight failure. Recommended conservative peering fee update.",
            "recommended_actions": [
                {"kind": "set_peering_policy", "max_auto_relay_fee": 500.0, "max_auto_pad_fee": 25000.0}
            ],
            "priority_missions": ["leo_recovery"],
        }

    async def _run() -> None:
        db_file = tmp_path / "daemon_e2e.sqlite"
        http_client = httpx.AsyncClient(base_url="https://sim.local", transport=httpx.MockTransport(api_handler))
        sr_client = SpaceRaceClient(
            base_url="https://sim.local",
            token="sr-supersecret-team-token-999",
            http_client=http_client,
        )
        strategist = FableStrategist(
            api_key="sk-ant-api03-supersecret-key",
            interval_s=30.0,
            planner_fn=mock_planner,
        )
        cfg = DaemonConfig(
            api_url="https://sim.local",
            api_token="sr-supersecret-team-token-999",
            db_path=str(db_file),
            status_host="127.0.0.1",
            status_port=0,
            verify_rk4_seeds=(0,),
        )
        daemon = SpaceRaceDaemon(cfg, client=sr_client, strategist=strategist)
        await daemon.bootstrap()
        assert daemon.company_id == "co_test_01"
        assert "earth_cape_canaveral" in daemon.spaceports

        # Verify custom vehicle blueprint & link budget integrations
        veh_act = daemon.design_custom_vehicle_action(name="sr-test-v1", payload_mass_t=10.0)
        assert veh_act["kind"] == "design_parametric_vehicle"
        link = daemon.estimate_link_status(range_km=384_400.0, tick=10)
        assert link["pass_bandwidth_kbps"] >= 0.0

        # Seed mission + weather telemetry
        daemon.state_machine.create_mission(
            "m-leo-1",
            assembly_id="asm_starter_lifter_1",
            destination_node="leo_return",
            spaceport_id="earth_cape_canaveral",
            target_inc_deg=28.6,
        )
        daemon.store.record_packet(
            {
                "seq": 1,
                "tick": 11,
                "kind": "telemetry_pulse",
                "data": {"tick": 11, "cash": 4_000_000.0, "home_weather": {"clearance": "scrub"}},
            },
            stream_epoch=0,
        )

        # Tick 1: PLANNED -> submits fuel batch (4 actions)
        await daemon.tick_once()
        assert len(submitted_batches) == 1
        assert [a["kind"] for a in submitted_batches[0]["actions"]] == [
            "spot_trade",
            "spot_trade",
            "spot_trade",
            "refuel_assembly",
        ]

        # Tick 2 while receipt pending: MUST NOT duplicate fuel order!
        await daemon.tick_once()
        assert len(submitted_batches) == 1

        # Verified fuel receipt arrives -> FUELED
        daemon.on_stream_packet(
            {"seq": 2, "tick": 12, "kind": "action_receipt", "data": {"ok": True, "summary": "Refueled asm_starter_lifter_1"}}
        )
        assert daemon.state_machine.get_mission("m-leo-1").state == "FUELED"  # type: ignore[union-attr]

        # Tick 3a: FUELED -> Stage-1 is reusable, so the booster_landing program is uploaded first
        await daemon.tick_once()
        assert len(submitted_batches) == 2
        boost_up = submitted_batches[1]["actions"][0]
        assert boost_up["kind"] == "upload_flight_software" and boost_up["phase"] == "booster_landing"
        daemon.on_stream_packet(
            {
                "seq": 3,
                "tick": 12,
                "kind": "action_receipt",
                "data": {"ok": True, "created_id": "gnc-boost-01", "summary": "Uploaded flight program gnc-boost-01"},
            }
        )
        assert daemon.state_machine.get_mission("m-leo-1").metadata["booster_program_id"] == "gnc-boost-01"  # type: ignore[union-attr]

        # Tick 3b: binds the booster program (receipt keeps the mission in FUELED)
        await daemon.tick_once()
        assert len(submitted_batches) == 3
        boost_bind = submitted_batches[2]["actions"][0]
        assert boost_bind == {
            "kind": "bind_flight_software",
            "assembly_id": "asm_starter_lifter_1",
            "phase": "booster_landing",
            "program_id": "gnc-boost-01",
        }
        daemon.on_stream_packet(
            {
                "seq": 4,
                "tick": 12,
                "kind": "action_receipt",
                "data": {"ok": True, "summary": "Bound gnc-boost-01 to asm_starter_lifter_1 (booster_landing)"},
            }
        )
        rec_b = daemon.state_machine.get_mission("m-leo-1")
        assert rec_b is not None and rec_b.state == "FUELED" and rec_b.metadata["booster_bound"] is True

        # Tick 3c: runs local vm_linter + rk4_twin in background thread, then uploads ascent VM
        await daemon.tick_once()
        assert daemon.metrics["vm_verifications_passed"] >= 1
        assert len(submitted_batches) == 4
        assert any(
            a["kind"] == "upload_flight_software" and a["phase"] == "ascent" for a in submitted_batches[3]["actions"]
        )

        # Upload receipt captures created_id (gnc-test-01) WITHOUT advancing state yet
        daemon.on_stream_packet(
            {
                "seq": 5,
                "tick": 13,
                "kind": "action_receipt",
                "data": {
                    "ok": True,
                    "action_kind": "upload_flight_software",
                    "assembly_id": "asm_starter_lifter_1",
                    "created_id": "gnc-test-01",
                    "summary": "Uploaded flight software ascent_v1 as gnc-test-01",
                },
            }
        )
        assert daemon.state_machine.get_mission("m-leo-1").state == "FUELED"  # type: ignore[union-attr]

        # Tick 3b: binds captured created_id -> wait for bind receipt -> VM_UPLOADED
        await daemon.tick_once()
        assert len(submitted_batches) == 5
        bind_acts = [a for a in submitted_batches[4]["actions"] if a["kind"] == "bind_flight_software"]
        assert len(bind_acts) == 1 and bind_acts[0]["program_id"] == "gnc-test-01"

        daemon.on_stream_packet(
            {
                "seq": 6,
                "tick": 13,
                "kind": "action_receipt",
                "data": {
                    "ok": True,
                    "action_kind": "bind_flight_software",
                    "assembly_id": "asm_starter_lifter_1",
                    "bound_program_id": "gnc-test-01",
                    "summary": "Bound software gnc-test-01 to asm_starter_lifter_1",
                },
            }
        )
        assert daemon.state_machine.get_mission("m-leo-1").state == "VM_UPLOADED"  # type: ignore[union-attr]

        # Tick 4: home_weather is "scrub" -> holds safely in AWAITING_WEATHER (0 launch submitted!)
        batches_before_weather_hold = len(submitted_batches)
        await daemon.tick_once()
        assert len(submitted_batches) == batches_before_weather_hold
        assert daemon.state_machine.get_mission("m-leo-1").state == "AWAITING_WEATHER"  # type: ignore[union-attr]

        # Weather clears -> Tick 5 launches with exact computed launch_azimuth_deg inside [35, 120]
        daemon.store.record_packet(
            {
                "seq": 7,
                "tick": 14,
                "kind": "telemetry_pulse",
                "data": {"tick": 14, "cash": 3_800_000.0, "home_weather": {"clearance": "clear"}},
            },
            stream_epoch=0,
        )
        await daemon.tick_once()
        assert len(submitted_batches) == batches_before_weather_hold + 1
        launch_act = submitted_batches[-1]["actions"][0]
        assert launch_act["kind"] == "launch_transit"
        assert 35.0 <= launch_act["launch_azimuth_deg"] <= 120.0

        # Trigger FableStrategist via crash playback packet -> completes async -> applied on next tick
        daemon.on_stream_packet(
            {
                "seq": 8,
                "tick": 15,
                "kind": "flight_playback",
                "data": {"id": "flt-99", "assembly_id": "asm_other", "outcome": "max_q_exceeded", "diagnostic": "RUD"},
            }
        )
        d_res = await strategist.wait_active()
        assert d_res is not None and d_res.verified
        await daemon.tick_once()
        assert daemon.metrics["directives_applied"] >= 1
        assert any(
            a["kind"] == "set_peering_policy"
            for b in submitted_batches
            for a in b["actions"]
        )

        # Verify built-in HTTP /health and /status server (read-only + zero secrets)
        daemon.metrics["last_error"] = "simulated error with sr-supersecret-team-token-999 and sk-ant-api03-supersecret"
        srv = daemon.start_http_server()
        assert srv is not None

        with urllib.request.urlopen(f"{srv.base_url}/health", timeout=3) as r:
            assert r.status == 200
            h_body = r.read().decode("utf-8")
            h_json = json.loads(h_body)
            assert h_json["status"] == "ok"
            assert h_json["db_ok"] is True

        with urllib.request.urlopen(f"{srv.base_url}/status", timeout=3) as r:
            assert r.status == 200
            s_body = r.read().decode("utf-8")
            s_json = json.loads(s_body)
            assert s_json["status"] == "ok"
            assert s_json["company"]["company_id"] == "co_test_01"
            assert s_json["company"]["nev"]["net_economic_value_usd"] > 0
            assert len(s_json["missions"]) == 1
            assert s_json["metrics"]["ticks_executed"] >= 5
            # Token counters preserved while secret tokens strictly scrubbed!
            assert isinstance(s_json["fable_strategist"]["cost_ledger"]["tiers"]["orchestrator"]["input_tokens"], int)
            assert "sr-supersecret-team-token-999" not in s_body
            assert "sk-ant-api03-supersecret" not in s_body
            assert "sr-supersecret-team-token-999" not in h_body

        # POST must return 405 Method Not Allowed (strictly read-only)
        post_req = urllib.request.Request(f"{srv.base_url}/status", data=b"{}", method="POST")
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(post_req, timeout=3)
        assert exc_info.value.code == 405

        # Unknown route returns 404
        with pytest.raises(urllib.error.HTTPError) as exc_404:
            urllib.request.urlopen(f"{srv.base_url}/does-not-exist", timeout=3)
        assert exc_404.value.code == 404

        await daemon.aclose()

    asyncio.run(_run())


def test_daemon_cli_dry_run_and_status_only_modes(tmp_path: Any, capsys: pytest.CaptureFixture[str]) -> None:
    import subprocess
    import sys

    from swarm_rocket.spacerace.daemon import main

    db_file = tmp_path / "cli_test.sqlite"

    # 1. In-process CLI --dry-run --once
    rc1 = main(["--dry-run", "--once", "--db", str(db_file), "--status-host", "127.0.0.1", "--status-port", "0"])
    assert rc1 == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["mode"] == "dry_run"
    assert out1["metrics"]["ticks_executed"] == 1

    # 2. In-process CLI --status-only --once
    rc2 = main(["--status-only", "--once", "--db", str(db_file), "--status-host", "127.0.0.1", "--status-port", "0"])
    assert rc2 == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["mode"] == "status_only"
    assert out2["status"] == "ok"

    # 3. Subprocess module invocation `python -m swarm_rocket.spacerace.daemon`
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "swarm_rocket.spacerace.daemon",
            "--dry-run",
            "--once",
            "--no-http",
            "--db",
            str(db_file),
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    sub_out = json.loads(proc.stdout)
    assert sub_out["status"] == "ok"
    assert sub_out["mode"] == "dry_run"


def test_multi_mission_receipt_isolation_and_fable_429_rollback(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.daemon import MissionStateMachine

    # 1. Multi-ship receipt isolation: receipt naming asm_ship_a must NOT advance asm_ship_b
    sm = MissionStateMachine(tmp_path / "multi_ship.sqlite")
    sm.create_mission("m-ship-a", assembly_id="asm_ship_a", destination_node="leo_return")
    sm.create_mission("m-ship-b", assembly_id="asm_ship_b", destination_node="leo_return")
    sm.mark_step_submitted("m-ship-a", "fuel", "k-a", tick=1)
    sm.mark_step_submitted("m-ship-b", "fuel", "k-b", tick=1)

    tr = sm.apply_verified_packet(
        {"seq": 1, "tick": 2, "kind": "action_receipt", "data": {"ok": True, "summary": "Refueled asm_ship_a"}}
    )
    assert len(tr) == 1 and tr[0].mission_id == "m-ship-a" and tr[0].to_state == "FUELED"
    assert sm.get_mission("m-ship-b").state == "PLANNED"  # type: ignore[union-attr]
    sm.close()

    # 2. HTTP 429 rolls back unanswered user turn so next turn keeps valid alternating roles
    seen_roles: List[List[str]] = []
    call_n = 0

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_n
        call_n += 1
        body = json.loads(request.content.decode("utf-8"))
        seen_roles.append([m["role"] for m in body["messages"]])
        # Return 429 for both primary Fable 5.2 attempt and Sonnet 5.5 failover on first turn
        if call_n <= 2:
            return httpx.Response(429, json={"error": {"type": "rate_limit_error", "message": "slow down"}})
        return httpx.Response(
            200,
            json={
                "id": "msg_recover",
                "type": "message",
                "role": "assistant",
                "model": FABLE_52_MODEL,
                "stop_reason": "end_turn",
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {
                                "summary": "Recovered cleanly after rate limit.",
                                "handoff_recap": "Session message roles stayed valid.",
                                "recommended_actions": [],
                            }
                        ),
                    }
                ],
                "usage": {"input_tokens": 400, "output_tokens": 40},
            },
        )

    async def _run() -> None:
        st = FableStrategist(transport=httpx.MockTransport(flaky_handler))
        r1 = await st.run_once({"tick": 1, "cash_usd": 4_000_000.0}, trigger_kind="manual")
        assert not r1.verified and r1.error_code == "http_429"
        r2 = await st.run_once({"tick": 2, "cash_usd": 4_000_000.0}, trigger_kind="manual")
        assert r2.verified
        # Subsequent call after 429 rollback on both Fable 5.2 and Sonnet 5.5 keeps clean ["user"] turn history!
        assert seen_roles == [["user"], ["user"], ["user"]]
        await st.aclose()

    asyncio.run(_run())


def test_daemon_earth_orbital_shells_and_default_inclinations(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.astro import AU_KM, EARTH_ORBITAL_SHELLS, KeplerianElements
    from swarm_rocket.spacerace.daemon import DaemonConfig, SpaceRaceDaemon

    cfg = DaemonConfig(db_path=str(tmp_path / "shells.sqlite"), dry_run=True, enable_http=False)
    assert cfg.default_target_inc_deg == pytest.approx(51.64)

    daemon = SpaceRaceDaemon(cfg)
    # Default target_inc_deg looks up EARTH_ORBITAL_SHELLS automatically
    m_leo = daemon.state_machine.create_mission("m-leo-def", destination_node="leo_return")
    m_sso = daemon.state_machine.create_mission("m-sso-def", destination_node="sso_polar")
    m_ff = daemon.state_machine.create_mission("m-ff-def", destination_node="leo_freeflyer")
    assert m_leo.target_inc_deg == pytest.approx(51.64)
    assert m_sso.target_inc_deg == pytest.approx(97.6)
    assert m_ff.target_inc_deg == pytest.approx(28.5)

    # All 6 canonical EARTH_ORBITAL_SHELLS emit launch_azimuth_deg even when orbital elements are passed
    earth_el = KeplerianElements(
        semi_major_axis_km=1.0 * AU_KM,
        eccentricity=0.0167,
        inclination_deg=0.0,
        lon_asc_node_deg=0.0,
        arg_periapsis_deg=102.9,
        mean_anomaly_epoch_deg=100.5,
    )
    mars_el = KeplerianElements(
        semi_major_axis_km=1.5237 * AU_KM,
        eccentricity=0.0934,
        inclination_deg=1.85,
        lon_asc_node_deg=49.6,
        arg_periapsis_deg=286.5,
        mean_anomaly_epoch_deg=19.4,
    )
    for shell_id in EARTH_ORBITAL_SHELLS:
        m = daemon.state_machine.create_mission(
            f"m-{shell_id}",
            destination_node=shell_id,
            spaceport_id="earth_cape_canaveral",
        )
        params = daemon.compute_mission_launch_params(
            m,
            depart_elements=earth_el,  # type: ignore[arg-type]
            arrive_elements=mars_el,  # type: ignore[arg-type]
            current_tick=10,
        )
        assert "launch_azimuth_deg" in params, f"Expected launch_azimuth_deg for {shell_id}"
        assert "tof_hours" not in params

    # Non-Earth orbital/inter-body transfer emits explicit tof_hours via Lambert solver
    m_inter = daemon.state_machine.create_mission(
        "m-mars-transfer",
        destination_node="mars_orbit",
        spaceport_id="leo_return",
    )
    t_params = daemon.compute_mission_launch_params(
        m_inter,
        depart_elements=earth_el,  # type: ignore[arg-type]
        arrive_elements=mars_el,  # type: ignore[arg-type]
        current_tick=10,
    )
    assert "tof_hours" in t_params and t_params["tof_hours"] > 0.0
    assert t_params["dv_total_kms"] > 0.0

    asyncio.run(daemon.aclose())


# ---------------------------------------------------------------------------
# 8. V3 Hardening Tests (Outcomes, Write-Ahead, Backup/Restore, Health, Rollback)
# ---------------------------------------------------------------------------
def test_v3_mission_state_machine_outcomes_receipts_and_write_ahead(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.actions import make_idempotency_key, validate_action_batch
    from swarm_rocket.spacerace.daemon import MissionStateMachine

    sm = MissionStateMachine(tmp_path / "v3_sm.sqlite")

    # 1. spot_trade receipt must NOT mark FUELED; only refuel_assembly does
    sm.create_mission("m-v3-fuel", assembly_id="asm_1", destination_node="moon_orbit")
    assert sm.apply_verified_packet(
        {"seq": 1, "tick": 1, "kind": "action_receipt", "data": {"ok": True, "action_kind": "spot_trade", "assembly_id": "asm_1", "summary": "Bought lox"}}
    ) == []
    assert sm.get_mission("m-v3-fuel").state == "PLANNED"  # type: ignore[union-attr]
    tr_fuel = sm.apply_verified_packet(
        {"seq": 2, "tick": 2, "kind": "action_receipt", "data": {"ok": True, "action_kind": "refuel_assembly", "assembly_id": "asm_1", "summary": "Refueled asm_1"}}
    )
    assert len(tr_fuel) == 1 and tr_fuel[0].to_state == "FUELED"

    # 2. command_queued / queued_for_pass_tick transitions to QUEUED_COMMS cleanly
    tr_q = sm.apply_verified_packet(
        {"seq": 3, "tick": 3, "kind": "command_queued", "data": {"assembly_id": "asm_1", "command_id": "cmd-9", "queued_for_pass_tick": 8}}
    )
    assert len(tr_q) == 1 and tr_q[0].to_state == "QUEUED_COMMS"
    tr_bind = sm.apply_verified_packet(
        {"seq": 4, "tick": 8, "kind": "action_receipt", "data": {"ok": True, "action_kind": "bind_flight_software", "assembly_id": "asm_1", "bound_program_id": "gnc-1", "summary": "Bound gnc-1"}}
    )
    assert len(tr_bind) == 1 and tr_bind[0].to_state == "VM_UPLOADED"

    # 3. Launch ok=False triggers backoff retry instead of immediate FAILED
    acts = validate_action_batch([{"kind": "launch_transit", "assembly_id": "asm_1", "destination_node": "moon_orbit", "tof_hours": 84.0}])
    sm.begin_step_dispatch("m-v3-fuel", "launch", make_idempotency_key("m-v3-fuel", "launch", 9, actions=acts), acts, tick=9)
    assert sm.apply_verified_packet(
        {"seq": 5, "tick": 9, "kind": "action_receipt", "data": {"ok": False, "action_kind": "launch_transit", "assembly_id": "asm_1", "summary": "Pad busy"}}
    ) == []
    rec_retry = sm.get_mission("m-v3-fuel")
    assert rec_retry is not None and rec_retry.state == "VM_UPLOADED" and rec_retry.retry_count == 1 and rec_retry.next_retry_tick > 9

    # 4. Multi-leg intermediate arrival (to_node != destination_node) stays IN_TRANSIT, booster_landing isolated, orbit_achieved succeeds
    sm.begin_step_dispatch("m-v3-fuel", "launch", make_idempotency_key("m-v3-fuel", "launch", 12, actions=acts), acts, tick=12)
    sm.apply_verified_packet({"seq": 6, "tick": 12, "kind": "action_receipt", "data": {"ok": True, "action_kind": "launch_transit", "assembly_id": "asm_1", "created_id": "tr-moon"}})
    assert sm.apply_verified_packet(
        {"seq": 7, "tick": 13, "kind": "flight_playback", "data": {"id": "f-b", "assembly_id": "asm_1", "phase": "booster_landing", "outcome": "crash"}}
    ) == []
    assert sm.get_mission("m-v3-fuel").state == "LAUNCHED"  # type: ignore[union-attr]
    tr_mid = sm.apply_verified_packet(
        {"seq": 8, "tick": 14, "kind": "flight_playback", "data": {"id": "f-asc", "assembly_id": "asm_1", "phase": "ascent", "to_node": "leo_return", "outcome": "orbit_achieved"}}
    )
    assert len(tr_mid) == 1 and tr_mid[0].to_state == "IN_TRANSIT"
    tr_arr = sm.apply_verified_packet(
        {"seq": 9, "tick": 20, "kind": "flight_playback", "data": {"id": "f-moon", "assembly_id": "asm_1", "phase": "orbital_capture", "to_node": "moon_orbit", "outcome": "capture_achieved"}}
    )
    assert len(tr_arr) == 1 and tr_arr[0].to_state == "ARRIVED"
    sm.close()


def test_v3_daemon_single_sqlite_backup_health_dry_run_and_rollback(tmp_path: Any) -> None:
    import subprocess
    import urllib.error
    import urllib.request

    from swarm_rocket.spacerace.daemon import DaemonConfig, SpaceRaceDaemon
    from swarm_rocket.spacerace.protocol import SpaceRaceClient

    posted_actions: List[Dict[str, Any]] = []
    boot_calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        boot_calls.append(path)
        if path == "/v1/health":
            return httpx.Response(200, json={"ok": True, "tick": 1})
        if path == "/v1/event":
            return httpx.Response(200, json={"event_id": "sr-2026"})
        if path == "/v1/company/whoami":
            return httpx.Response(
                200,
                json={
                    "company_id": "co_v3",
                    "tick": 1,
                    "cash_usd": 4_000_000.0,
                    "home_spaceport_id": "earth_cape_canaveral",
                    "home_spaceport": {"lat_deg": 28.57, "min_azimuth_deg": 35.0, "max_azimuth_deg": 120.0, "weather": {"clearance": "unknown"}},
                    "assemblies": [{"id": "asm_starter_lifter_1", "status": "idle"}],
                },
            )
        if path == "/v1/catalog":
            return httpx.Response(200, json={"earth_spaceports": [], "nodes": [], "modules": [], "recipes": []})
        if path == "/v1/company/actions":
            posted_actions.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "queued": 1})
        return httpx.Response(404, json={"error": "not_found"})

    async def _run() -> None:
        local_db = tmp_path / "local" / "spacerace.sqlite"
        bak_dir = tmp_path / "backups"
        http_client = httpx.AsyncClient(base_url="https://sim.local", transport=httpx.MockTransport(handler))
        client = SpaceRaceClient(base_url="https://sim.local", token="tok-v3", http_client=http_client)
        cfg = DaemonConfig(
            api_url="https://sim.local",
            api_token="tok-v3",
            db_path=str(local_db),
            local_db_path=str(local_db),
            backup_dir=str(bak_dir),
            dry_run=True,
            status_host="127.0.0.1",
            status_port=0,
        )
        daemon = SpaceRaceDaemon(cfg, client=client)
        # Single shared SQLite connection (P0 #6)
        assert daemon.state_machine._conn is daemon.store._conn

        # --dry-run runs bootstrap + auto-seeds mission while blocking POST /v1/company/actions
        await daemon.bootstrap()
        assert "/v1/company/whoami" in boot_calls and "/v1/catalog" in boot_calls
        assert len(daemon.state_machine.list_missions()) == 1

        # NaN in state is scrubbed cleanly for allow_nan=False HTTP responses + /health returns 503 when ingestor dies
        daemon.store.record_packet(
            {"seq": 1, "tick": 2, "kind": "telemetry_pulse", "data": {"tick": 2, "cash_usd": float("nan")}},
            stream_epoch=0,
        )
        await daemon.tick_once()
        assert posted_actions == [] and daemon.metrics["actions_dry_run"] > 0

        srv = daemon.start_http_server()
        assert srv is not None
        with urllib.request.urlopen(f"{srv.base_url}/status", timeout=3) as r:
            assert r.status == 200
        daemon._ingestor_started = True
        daemon._ingestor_alive = False
        daemon._last_ingestor_error = "simulated_dead_ingestor"
        with pytest.raises(urllib.error.HTTPError) as exc_503:
            urllib.request.urlopen(f"{srv.base_url}/health", timeout=3)
        assert exc_503.value.code == 503

        await daemon.aclose()
        assert (bak_dir / "spacerace.sqlite").is_file()

    asyncio.run(_run())

    # Verify real SpaceRaceDaemon kill -9 WAL drill via rollback.sh
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        ["bash", str(repo_root / "scripts" / "rollback.sh"), "--spacerace-kill9-drill"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"spacerace kill-9 drill failed:\n{proc.stdout}\n{proc.stderr}"
