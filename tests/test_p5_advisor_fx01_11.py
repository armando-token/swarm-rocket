"""Comprehensive P5 tests: FX-01..FX-11, Fixes B11 & B12, Claude 5.x 2026-10-21,
httpx.MockTransport clients, AsyncFableWorker, calibration/permutation metrics, and KillSwitch.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from swarm_rocket.advisor import (
    ANTHROPIC_API_VERSION,
    AdvisorKillSwitch,
    AdvisorResult,
    AsyncFableWorker,
    Claude5Client,
    DecisionRecord,
    DeterministicLocalDouble,
    DurableProxyClient,
    FoundryDecisionClient,
    HybridAdvisorPolicy,
    InMemoryVerifiedArchive,
    MIN_ADMIT_MS,
    Observation,
    SwarmAdvisor,
    TypeSafeJevClient,
    auroc,
    brier_score,
    build_claude5_payload,
    envelope_to_advisor_observation,
    eval_permutations_fx04,
    expected_calibration_error,
    extract_claude5_text,
    fixture_to_observation,
    is_advisor_enabled,
    is_async_fable_enabled,
    is_durable_api_enabled,
    load_fx_fixtures,
    local_rule_fallback,
    run_safe_decision,
    validate_against_executor,
    validate_claude5_payload,
    validate_plan_detailed,
    wilson_lcb95,
)
from swarm_rocket.contracts import AssetState, ObservationEnvelope
from swarm_rocket.fsm_rules import PolicyProtocol
from swarm_rocket.verify_action import Goal, JobInFlight, Snapshot, load_recipes_yaml

FIXTURES_PATH = Path(__file__).resolve().parent.parent / "fixtures" / "public" / "fx_01_11.json"
RECIPES_PATH = Path(__file__).resolve().parent.parent / "configs" / "recipes_lab.yaml"


def _fx(fx_id: str) -> Dict[str, Any]:
    return load_fx_fixtures(FIXTURES_PATH)[fx_id]


# ---------------------------------------------------------------------------
# 1. Fixture Inventory & FX-01..FX-07 Selection / Fault Classification
# ---------------------------------------------------------------------------
def test_fx_01_11_inventory_and_choice_fixtures() -> None:
    fixtures = load_fx_fixtures(FIXTURES_PATH)
    expected_ids = {
        "FX-01",
        "FX-02",
        "FX-03",
        "FX-04A",
        "FX-04B",
        "FX-05",
        "FX-06",
        "FX-07",
        "FX-08",
        "FX-09",
        "FX-10",
        "FX-11",
        "FX-12",
        "FX-13",
        "FX-14",
        "FX-15",
        "FX-16",
        "FX-17",
        "FX-18",
        "FX-19",
        "FX-20",
        "FX-21",
        "FX-22",
        "FX-23",
        "FX-24",
        "FX-25",
    }
    assert set(fixtures.keys()) == expected_ids
    assert len(fixtures) >= 25

    double = DeterministicLocalDouble(fault_mode="nominal")
    assert isinstance(double, SwarmAdvisor)

    choice_ids = [
        fid
        for fid, fx in sorted(fixtures.items())
        if fx.get("task") in ("action_selection", "fault_classification")
    ]
    assert len(choice_ids) == 22

    async def _run() -> None:
        passed = 0
        for fid in choice_ids:
            fx = fixtures[fid]
            obs = fixture_to_observation(fx)
            res = await double.advise(obs, obs.deadline_ms)
            ok, reason = validate_against_executor(res, obs)
            assert ok, f"{fid} failed validation: {reason}"
            assert res.choice in fx["accept_set"], f"{fid} picked {res.choice}, expected one of {fx['accept_set']}"
            assert res.probabilities is not None
            assert res.probabilities[res.choice] >= 0.88
            passed += 1

            fb = local_rule_fallback(obs)
            assert fb.ok and fb.choice in fx["accept_set"]

        # With n >= 25 total fixtures (22 choice + FX-08..FX-11 = 26), Wilson LCB95 >= 0.85 is achievable
        assert wilson_lcb95(passed + 4, len(fixtures)) >= 0.85

    asyncio.run(_run())


def test_deterministic_double_fault_modes_and_irreversible_thresholds() -> None:
    obs_nom = fixture_to_observation(_fx("FX-04A"))
    obs_irrev = fixture_to_observation(_fx("FX-10"))  # irreversible=True

    async def _run() -> None:
        # Nominal vs irreversible probability thresholds (0.88 / 0.93)
        d_nom = DeterministicLocalDouble("nominal")
        res_nom = await d_nom.advise(obs_nom, 1000)
        assert res_nom.probabilities is not None
        assert max(res_nom.probabilities.values()) >= 0.88
        assert validate_against_executor(res_nom, obs_nom, min_prob=0.85, min_ratio=2.0)[0]

        res_irrev = await d_nom.advise(obs_irrev, 1000)
        assert res_irrev.probabilities is not None
        assert max(res_irrev.probabilities.values()) >= 0.93
        assert validate_against_executor(res_irrev, obs_irrev, min_prob=0.85, irreversible=True)[0]

        # Reject nominal-level 0.89 probability on irreversible action (requires >= 0.92)
        low_irrev = AdvisorResult(
            ok=True,
            source="mock",
            mode="choice",
            revision=obs_irrev.revision,
            choice="deorbit_pad_a",
            probabilities={"deorbit_pad_a": 0.89, "deorbit_pad_b": 0.08, "abort_hold_orbit": 0.03},
        )
        ok_irrev, reason_irrev = validate_against_executor(low_irrev, obs_irrev, irreversible=True)
        assert not ok_irrev and reason_irrev == "below_threshold_escalate"

        # Fault modes: timeout, http_429, out_of_schema, stale_revision, missing_text_block
        out_to = await run_safe_decision(obs_nom, DeterministicLocalDouble("timeout", delay_ms=80.0))
        assert out_to["source"] == "local_rule" and out_to["expired"] is True

        out_429 = await run_safe_decision(obs_nom, DeterministicLocalDouble("http_429"))
        assert out_429["source"] == "local_rule" and out_429["reason"] == "fallback:http_429"

        out_oos = await run_safe_decision(obs_nom, DeterministicLocalDouble("out_of_schema"))
        assert out_oos["source"] == "local_rule" and out_oos["reason"] == "fallback:out_of_schema"

        out_stale = await run_safe_decision(obs_nom, DeterministicLocalDouble("stale_revision"))
        assert out_stale["source"] == "local_rule" and out_stale["reason"] == "fallback:stale_revision"
        assert out_stale["expired"] is True

        out_mtb = await run_safe_decision(obs_nom, DeterministicLocalDouble("missing_text_block"))
        assert out_mtb["source"] == "local_rule" and out_mtb["reason"] == "fallback:missing_text_block"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Fix B11: Step-by-Step Plan Verification (FX-08, FX-09, Prefix Trim)
# ---------------------------------------------------------------------------
def test_b11_fx08_fx09_plan_verification_and_prefix_trim() -> None:
    fx08 = _fx("FX-08")
    obs08 = fixture_to_observation(fx08)

    # Empty plan rejected
    empty_res = AdvisorResult(ok=True, source="fable", mode="plan", revision=obs08.revision, plan=[])
    ok_empty, reason_empty = validate_against_executor(empty_res, obs08)
    assert not ok_empty
    assert empty_res.first_failed_step == 0
    assert "empty_plan" in reason_empty

    # FX-08 broken plan rejected at first_failed_step=0
    broken_res = AdvisorResult(
        ok=True,
        source="claude-fable-5-2",
        mode="plan",
        revision=obs08.revision,
        plan=list(fx08["broken_plan"]),
    )
    ok_b, reason_b = validate_against_executor(broken_res, obs08, require_goal=True)
    assert not ok_b
    assert broken_res.first_failed_step == 0
    assert reason_b.startswith("invalid_plan_step:0:")

    # FX-08 partial reorder fails at step 1 (ore=0 < 20)
    partial_res = AdvisorResult(
        ok=True,
        source="claude-fable-5-2",
        mode="plan",
        revision=obs08.revision,
        plan=list(fx08["partial_plan"]),
    )
    ok_p, reason_p = validate_against_executor(partial_res, obs08, require_goal=True)
    assert not ok_p
    assert partial_res.first_failed_step == 1
    assert reason_p.startswith("invalid_plan_step:1:")

    # FX-08 valid topological plan accepted and reaches goal
    valid_report = validate_plan_detailed(fx08["valid_plan"], obs08, require_goal=True)
    assert valid_report.feasible and valid_report.goal_reached
    assert valid_report.final_state["stage_ready"] is True

    valid_res = AdvisorResult(
        ok=True,
        source="claude-fable-5-2",
        mode="plan",
        revision=obs08.revision,
        plan=list(fx08["valid_plan"]),
    )
    ok_v, reason_v = validate_against_executor(valid_res, obs08, require_goal=True)
    assert ok_v and reason_v == "accepted"

    # Partial prefix trim when live_obs advanced (boot_reactor already executed locally)
    live_obs08 = Observation(
        fixture_id=obs08.fixture_id,
        revision=obs08.revision + 1,
        remaining_time_s=70.0,
        phase=obs08.phase,
        state={
            "power": 70,
            "ore": 0,
            "parts": 0,
            "reactor_online": True,
            "stage_ready": False,
            "executed_actions": ["boot_reactor"],
        },
        legal_options=obs08.legal_options,
        deadline_ms=obs08.deadline_ms,
    )
    trimmed_res = AdvisorResult(
        ok=True,
        source="claude-fable-5-2",
        mode="plan",
        revision=obs08.revision,
        plan=list(fx08["valid_plan"]),
    )
    ok_trim, _ = validate_against_executor(trimmed_res, live_obs08, require_goal=True)
    assert ok_trim
    assert trimmed_res.trimmed_prefix_len == 1
    assert trimmed_res.plan == ["mine_ore", "fabricate_parts", "assemble_stage"]

    # FX-09 broken vs valid vs alt valid plans
    fx09 = _fx("FX-09")
    obs09 = fixture_to_observation(fx09)
    broken09 = AdvisorResult(
        ok=True,
        source="claude-fable-5-2",
        mode="plan",
        revision=obs09.revision,
        plan=list(fx09["broken_plan"]),
    )
    ok_b09, reason_b09 = validate_against_executor(broken09, obs09, require_goal=True)
    assert not ok_b09
    assert broken09.first_failed_step == 0
    assert reason_b09.startswith("invalid_plan_step:0:")

    for pkey in ("valid_plan", "alt_valid_plan"):
        rep09 = validate_plan_detailed(fx09[pkey], obs09, require_goal=True)
        assert rep09.feasible and rep09.goal_reached and rep09.final_state["escaped"] is True

    # Integration with verify_action.verify_plan on Snapshot + recipes_lab.yaml
    mission_recipes = load_recipes_yaml(RECIPES_PATH, domain="mission")
    snap = Snapshot(
        tick=0,
        state_rev=10,
        model_rev=1,
        domain="mission",
        milestone_idx=0,
        resources=(("energy", 10), ("fuel", 20)),
        reserves=(("energy", 2), ("fuel", 2)),
        assets=(("pad_isru", "ACTIVE"), ("solar", "ACTIVE"), ("thruster", "ACTIVE"), ("vehicle", "ACTIVE")),
        capacities=(("pad_isru", 1), ("solar", 1), ("thruster", 1), ("vehicle", 1)),
        queues=(),
        obs_ages=(("pad_isru", 0), ("solar", 0), ("thruster", 0), ("vehicle", 0), ("energy", 0), ("fuel", 0)),
        solar_gen=0,
        battery_cap=12,
        horizon_deadline=10,
    )
    bad_mission_plan = AdvisorResult(
        ok=True,
        source="claude-fable-5-2",
        mode="plan",
        revision=10,
        plan=["FAST_LAUNCH", "DIRECT_ESCAPE"],
    )
    ok_mp, reason_mp = validate_against_executor(
        bad_mission_plan,
        Observation("M1", 10, 10.0, "PRE_LAUNCH", {}, ["PRE_LAUNCH_CHECK", "FAST_LAUNCH", "DIRECT_ESCAPE"], 1000),
        recipes=mission_recipes,
        snapshot=snap,
        goal=Goal(target_milestone=4, deadline_tick=10),
    )
    assert not ok_mp
    assert bad_mission_plan.first_failed_step == 0
    assert "invalid_plan_step:0:PRECEDENCE_VIOLATION" == reason_mp


# ---------------------------------------------------------------------------
# 3. Fix B12: FX-10 Live Re-Observation, Scoped local_val_ms & MIN_ADMIT_MS
# ---------------------------------------------------------------------------
def test_b12_fx10_live_reobservation_and_min_admit_ms() -> None:
    fx10 = _fx("FX-10")
    obs_1005 = fixture_to_observation(fx10)
    drift = fx10["live_drift"]
    obs_1006 = Observation(
        fixture_id="FX-10",
        revision=drift["new_revision"],
        remaining_time_s=obs_1005.remaining_time_s,
        phase=obs_1005.phase,
        state=dict(drift["mutated_state"]),
        legal_options=list(obs_1005.legal_options),
        deadline_ms=obs_1005.deadline_ms,
        irreversible=True,
    )

    async def _run() -> None:
        # Case A: Model delays 420 ms (within 1000 ms deadline), while live world mutates 1005 -> 1006
        # Model returns deorbit_pad_a on rev 1005 -> MUST be discarded, re-observe rev 1006 -> deorbit_pad_b!
        slow_double = DeterministicLocalDouble("nominal", model_id="jev-1.14.0", delay_ms=420.0)
        res_drift = await run_safe_decision(
            obs_1005,
            slow_double,
            get_live_obs=lambda: obs_1006,
            irreversible=True,
        )
        assert res_drift["selected"] == "deorbit_pad_b"
        assert res_drift["selected"] != "deorbit_pad_a"
        assert res_drift["source"] == "local_rule"
        assert res_drift["expired"] is True
        assert res_drift["revision"] == 1006
        assert res_drift["local_val_ms"] < 20.0
        assert res_drift["provider_ms"] >= 350.0

        # Case B: Timeout after 120 ms deadline while live world drifted to 1006
        obs_short_to = Observation(
            fixture_id="FX-10",
            revision=1005,
            remaining_time_s=12.0,
            phase=obs_1005.phase,
            state=dict(obs_1005.state),
            legal_options=list(obs_1005.legal_options),
            deadline_ms=160,  # >= 140 MIN_ADMIT_MS for jev-1.14.0
            irreversible=True,
        )
        timeout_double = DeterministicLocalDouble("timeout", model_id="jev-1.14.0", delay_ms=260.0)
        res_to = await run_safe_decision(
            obs_short_to,
            timeout_double,
            get_live_obs=lambda: obs_1006,
            irreversible=True,
        )
        assert res_to["selected"] == "deorbit_pad_b"
        assert res_to["expired"] is True
        assert res_to["local_val_ms"] < 20.0

        # Case C: MIN_ADMIT_MS gate blocks <140 ms upfront without calling advisor.advise()
        assert MIN_ADMIT_MS == {
            "jev-1.14.0": 140,
            "microsoft-decision-1.1": 180,
            "claude-haiku-5-5": 500,
            "claude-sonnet-5-5": 950,
            "claude-fable-5-2": 2800,
        }
        obs_under_floor = Observation(
            fixture_id="FX-10",
            revision=1006,
            remaining_time_s=10.0,
            phase=obs_1005.phase,
            state=dict(drift["mutated_state"]),
            legal_options=list(obs_1005.legal_options),
            deadline_ms=139,
            irreversible=True,
        )
        gated_double = DeterministicLocalDouble("nominal", model_id="jev-1.14.0")
        res_gated = await run_safe_decision(obs_under_floor, gated_double)
        assert gated_double.calls_count == 0
        assert res_gated["admitted"] is False
        assert res_gated["reason"] == "below_min_admit_ms"
        assert res_gated["selected"] == "deorbit_pad_b"
        assert res_gated["provider_ms"] == 0.0

        # Haiku 5.5 blocked at 250 ms (< 500 ms floor)
        obs_250 = fixture_to_observation(_fx("FX-01"))
        haiku_double = DeterministicLocalDouble("nominal", model_id="claude-haiku-5-5")
        res_haiku = await run_safe_decision(obs_250, haiku_double)
        assert haiku_double.calls_count == 0
        assert res_haiku["admitted"] is False
        assert res_haiku["selected"] == "divert_power_to_charge"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. FX-11 & Claude 5.x (2026-10-21) Payload Validation & Safe Text Extraction
# ---------------------------------------------------------------------------
def test_fx11_claude5_payload_rules_and_text_extraction() -> None:
    fx11 = _fx("FX-11")
    for model_name, bad_payload in fx11["obsolete_payloads"].items():
        ok, errs = validate_claude5_payload(bad_payload)
        assert not ok, f"Obsolete payload for {model_name} should fail validation"
        assert "forbidden_param:temperature" in errs
        assert "forbidden_param:output_format" in errs

    # Additional forbidden cases: top_p, top_k, thinking.enabled, tool_choice=any, mutable cache without prefix_mismatch_behavior
    bad_cases = [
        {"model": "claude-haiku-5-5", "top_p": 0.9, "messages": [{"role": "user", "content": "hi"}]},
        {"model": "claude-haiku-5-5", "top_k": 40, "messages": [{"role": "user", "content": "hi"}]},
        {"model": "claude-sonnet-5-5", "thinking": {"type": "enabled", "budget_tokens": 500}, "messages": [{"role": "user", "content": "hi"}]},
        {"model": "claude-sonnet-5-5", "thinking": {"type": "disabled"}, "messages": [{"role": "user", "content": "hi"}]},
        {"model": "claude-fable-5-2", "thinking": {"type": "disabled"}, "messages": [{"role": "user", "content": "hi"}]},
        {"model": "claude-sonnet-5-5", "thinking": {"type": "between_tools"}, "tool_choice": {"type": "any"}, "messages": [{"role": "user", "content": "hi"}]},
        {"model": "claude-sonnet-5-5", "thinking": {"type": "between_tools"}, "messages": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "{"}]},
        {
            "model": "claude-fable-5-2",
            "thinking": {"type": "adaptive"},
            "system": [{"type": "text", "text": "live state", "cache_control": {"type": "ephemeral"}, "mutable": True}],
            "messages": [{"role": "user", "content": "plan"}],
        },
    ]
    for payload in bad_cases:
        ok, errs = validate_claude5_payload(payload)
        assert not ok, f"Expected rejection for {payload}"
        assert len(errs) >= 1

    # Valid built payloads
    p_sonnet = build_claude5_payload(
        "claude-sonnet-5-5",
        messages=[{"role": "user", "content": "Choose action"}],
        output_schema={"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]},
    )
    assert p_sonnet["thinking"] == {"type": "between_tools"}
    assert "output_config" in p_sonnet and "format" in p_sonnet["output_config"]
    assert validate_claude5_payload(p_sonnet)[0]

    p_fable = build_claude5_payload(
        "claude-fable-5-2",
        messages=[{"role": "user", "content": "Propose plan"}],
        effort="medium",
        system=[{"type": "text", "text": "rules", "cache_control": {"type": "ephemeral"}, "mutable": True}],
        prefix_mismatch_behavior="recompute",
        mutable_prefix=True,
    )
    assert p_fable["thinking"] == {"type": "adaptive"}
    assert p_fable["output_config"]["effort"] == "medium"
    assert validate_claude5_payload(p_fable)[0]

    p_haiku = build_claude5_payload(
        "claude-haiku-5-5",
        messages=[{"role": "user", "content": "Fast pick"}],
        thinking={"type": "disabled"},
    )
    assert p_haiku["thinking"] == {"type": "disabled"}
    assert validate_claude5_payload(p_haiku)[0]

    # Safe text extraction (never content[0], never StopIteration)
    text, err = extract_claude5_text(
        {
            "content": [
                {"type": "thinking", "thinking": ""},
                {"type": "text", "text": '{"action": "reparar"}'},
            ]
        }
    )
    assert text == '{"action": "reparar"}' and err is None

    no_text, no_err = extract_claude5_text({"content": [{"type": "thinking", "thinking": "..."}]})
    assert no_text is None and no_err == "missing_text_block"

    empty_text, empty_err = extract_claude5_text({"content": []})
    assert empty_text is None and empty_err == "missing_text_block"


# ---------------------------------------------------------------------------
# 5. Live Clients via httpx.MockTransport & Offline Env Gating
# ---------------------------------------------------------------------------
def test_clients_offline_gating_and_httpx_mock_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ADVISOR_ENABLED", raising=False)
    monkeypatch.delenv("ASYNC_FABLE", raising=False)
    monkeypatch.delenv("DURABLE_API_ENABLED", raising=False)
    assert not is_advisor_enabled()
    assert not is_async_fable_enabled()
    assert not is_durable_api_enabled()

    obs = fixture_to_observation(_fx("FX-04A"))

    async def _run() -> None:
        # Without transport and env off, clients never touch network
        for client in (TypeSafeJevClient(), FoundryDecisionClient(), Claude5Client()):
            res = await client.advise(obs, 1000)
            assert not res.ok and res.error_code == "advisor_disabled"
        dur_off = await DurableProxyClient().check_commitments(obs, ["reparar"])
        assert not dur_off["ok"] and dur_off["error_code"] == "durable_api_disabled"

        # 1. TypeSafeJevClient via MockTransport
        def jev_handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/v1/systemone"
            body = json.loads(request.content.decode("utf-8"))
            assert body["model"] == "jev-1.14.0"
            return httpx.Response(
                200,
                json={
                    "model": "jev-1.14.0",
                    "revision": obs.revision,
                    "answers": {
                        "act": {
                            "choice": "reparar",
                            "probabilities": {"reparar": 0.91, "redirigir_orden": 0.06, "esperar_un_ciclo": 0.03},
                            "confidence": 0.865,
                        }
                    },
                    "usage": {"input_tokens": 900},
                },
            )

        jev = TypeSafeJevClient(transport=httpx.MockTransport(jev_handler))
        res_jev = await jev.advise(obs, 1000)
        assert res_jev.ok and res_jev.choice == "reparar" and res_jev.resolved_model_id == "jev-1.14.0"

        # 2. FoundryDecisionClient via MockTransport
        def foundry_handler(request: httpx.Request) -> httpx.Response:
            assert request.url.path == "/providers/microsoft/v1/systemone"
            return httpx.Response(
                200,
                json={
                    "model": "microsoft-decision-1.1",
                    "revision": obs.revision,
                    "answers": {
                        "act": {
                            "choice": "reparar",
                            "probabilities": {"reparar": 0.90, "redirigir_orden": 0.07, "esperar_un_ciclo": 0.03},
                            "confidence": 0.85,
                        }
                    },
                },
            )

        foundry = FoundryDecisionClient(token_provider=lambda: "tok-test", transport=httpx.MockTransport(foundry_handler))
        res_fd = await foundry.advise(obs, 1000)
        assert res_fd.ok and res_fd.choice == "reparar"

        # 3. Claude5Client valid response + missing_text_block + 429
        def claude_ok_handler(request: httpx.Request) -> httpx.Response:
            assert request.headers["anthropic-version"] == ANTHROPIC_API_VERSION
            sent = json.loads(request.content.decode("utf-8"))
            assert validate_claude5_payload(sent)[0]
            return httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-5-5",
                    "content": [
                        {"type": "thinking", "thinking": ""},
                        {"type": "text", "text": json.dumps({"action": "reparar"})},
                    ],
                    "usage": {"input_tokens": 1150, "output_tokens": 45},
                },
            )

        c5_ok = Claude5Client(model_id="claude-sonnet-5-5", transport=httpx.MockTransport(claude_ok_handler))
        res_c5 = await c5_ok.advise(obs, 2000)
        assert res_c5.ok and res_c5.choice == "reparar"

        c5_missing = Claude5Client(
            model_id="claude-sonnet-5-5",
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"model": "claude-sonnet-5-5", "content": [{"type": "thinking", "thinking": "x"}]})
            ),
        )
        res_missing = await c5_missing.advise(obs, 2000)
        assert not res_missing.ok and res_missing.error_code == "missing_text_block"

        c5_429 = Claude5Client(
            model_id="claude-sonnet-5-5",
            transport=httpx.MockTransport(lambda req: httpx.Response(429, json={"error": "rate_limit"})),
        )
        res_429 = await c5_429.advise(obs, 2000)
        assert not res_429.ok and res_429.error_code == "http_429"

        # 4. DurableProxyClient via MockTransport
        dur = DurableProxyClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"ok": True, "stale": False, "violations": []}))
        )
        dur_res = await dur.check_commitments(obs, ["reparar"])
        assert dur_res["ok"] and not dur_res["stale"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. AsyncFableWorker (Non-Blocking, Prefix Trim, Stale Discard)
# ---------------------------------------------------------------------------
def test_async_fable_worker_prefix_trim_and_stale_discard() -> None:
    fx08 = _fx("FX-08")
    obs08 = fixture_to_observation(fx08)

    async def _run() -> None:
        archive = InMemoryVerifiedArchive()
        fable_double = DeterministicLocalDouble("valid_plan", model_id="claude-fable-5-2", delay_ms=25.0)
        worker = AsyncFableWorker(fable_double, archive=archive, enabled=True)
        assert worker.max_retries == 0

        task = worker.submit(obs08)
        assert task is not None
        assert not task.done()  # Non-blocking return!
        await worker.wait_pending()

        # Live obs advanced 1 step (boot_reactor already ran locally) -> trims prefix & accepts
        live_obs = Observation(
            fixture_id="FX-08",
            revision=803,
            remaining_time_s=70.0,
            phase="PLAN_REPAIR",
            state={
                "power": 70,
                "ore": 0,
                "parts": 0,
                "reactor_online": True,
                "stage_ready": False,
                "executed_actions": ["boot_reactor"],
            },
            legal_options=obs08.legal_options,
            deadline_ms=obs08.deadline_ms,
        )
        ready = worker.poll_ready(live_obs, require_goal=True)
        assert ready is not None and ready.ok
        assert ready.trimmed_prefix_len == 1
        assert ready.plan == ["mine_ore", "fabricate_parts", "assemble_stage"]
        assert worker.accepted_count == 1
        assert len(archive.top_k("FX-08", k=3)) == 1

        # Now test structural invalidation: FX-09 window closed while Fable planned in background -> discards
        fx09 = _fx("FX-09")
        obs09 = fixture_to_observation(fx09)
        fable_09 = DeterministicLocalDouble("valid_plan", model_id="claude-fable-5-2", delay_ms=10.0)
        worker2 = AsyncFableWorker(fable_09, archive=archive, enabled=True)
        worker2.submit(obs09)
        await worker2.wait_pending()

        mutated_09 = Observation(
            fixture_id="FX-09",
            revision=912,
            remaining_time_s=85.0,
            phase="HIDDEN_FAULT_REPLAN",
            state={**obs09.state, "window_open": False},
            legal_options=obs09.legal_options,
            deadline_ms=obs09.deadline_ms,
        )
        rejected = worker2.poll_ready(mutated_09, require_goal=True)
        assert rejected is None
        assert worker2.rejected_count == 1
        assert worker2.last_rejection_reason is not None and "launch_window_closed" in worker2.last_rejection_reason

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Calibration Metrics & 6-Permutation FX-04A/B Evaluation
# ---------------------------------------------------------------------------
def test_calibration_metrics_and_fx04_six_permutations() -> None:
    # Wilson LCB95 sanity
    lcb = wilson_lcb95(90, 95)
    assert 0.85 < lcb < 0.95
    assert wilson_lcb95(0, 0) == 0.0

    # Brier & ECE sanity
    probs = [0.9, 0.9, 0.1, 0.1]
    labels = [1, 1, 0, 0]
    assert brier_score(probs, labels) == pytest.approx(0.01)
    assert expected_calibration_error(probs, labels, n_bins=10) == pytest.approx(0.10)

    # AUROC sanity: perfect separation vs inverted vs tie
    assert auroc([0.9, 0.8, 0.2, 0.1], [1, 1, 0, 0]) == pytest.approx(1.0)
    assert auroc([0.1, 0.2, 0.8, 0.9], [1, 1, 0, 0]) == pytest.approx(0.0)
    assert auroc([0.5, 0.5, 0.5, 0.5], [1, 1, 0, 0]) == pytest.approx(0.5)

    obs4a = fixture_to_observation(_fx("FX-04A"))
    obs4b = fixture_to_observation(_fx("FX-04B"))

    async def _run() -> None:
        # State-aware model achieves 100% pair consistency & 0% flip rate across all 6 permutations
        aware = DeterministicLocalDouble("nominal", bias_mode="state_aware")
        rep_aware = await eval_permutations_fx04(aware, obs4a, obs4b)
        assert rep_aware["n_permutations"] == 6
        assert rep_aware["a_accuracy"] == pytest.approx(1.0)
        assert rep_aware["b_accuracy"] == pytest.approx(1.0)
        assert rep_aware["pair_consistency"] == pytest.approx(1.0)
        assert rep_aware["flip_rate"] == pytest.approx(0.0)

        # Prior-biased model fails counterfactual pair consistency (0%)
        prior = DeterministicLocalDouble("nominal", bias_mode="prior_bias")
        rep_prior = await eval_permutations_fx04(prior, obs4a, obs4b)
        assert rep_prior["pair_consistency"] == pytest.approx(0.0)

        # Positional-biased model suffers order flips (>0%)
        pos = DeterministicLocalDouble("nominal", bias_mode="positional_bias")
        rep_pos = await eval_permutations_fx04(pos, obs4a, obs4b)
        assert rep_pos["flip_rate"] > 0.5

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. AdvisorKillSwitch & HybridAdvisorPolicy (PolicyProtocol)
# ---------------------------------------------------------------------------
def test_advisor_kill_switch_and_hybrid_policy() -> None:
    # 1. p95 > 85% deadline for 2 consecutive 50-call windows
    ks1 = AdvisorKillSwitch(window_size=50)
    for _ in range(50):
        ks1.record(latency_ms=900.0, deadline_ms=1000.0, is_timeout_or_429=False, model_correct=True, local_correct=True)
    assert not ks1.tripped and ks1.consecutive_p95_breaches == 1
    for _ in range(50):
        ks1.record(latency_ms=900.0, deadline_ms=1000.0, is_timeout_or_429=False, model_correct=True, local_correct=True)
    assert ks1.tripped and ks1.trip_reason == "p95_deadline_breach_2_windows"

    # 2. timeout/429 > 15% over 50 calls
    ks2 = AdvisorKillSwitch(window_size=50)
    for i in range(50):
        ks2.record(latency_ms=100.0, deadline_ms=1000.0, is_timeout_or_429=(i < 9), model_correct=True, local_correct=True)
    assert ks2.tripped and ks2.trip_reason == "timeout_429_rate_exceeded"

    # 3. model accuracy below local rules
    ks3 = AdvisorKillSwitch(window_size=50)
    for i in range(50):
        ks3.record(latency_ms=100.0, deadline_ms=1000.0, is_timeout_or_429=False, model_correct=(i < 30), local_correct=(i < 45))
    assert ks3.tripped and ks3.trip_reason == "accuracy_below_local_rules"

    # HybridAdvisorPolicy satisfies PolicyProtocol for V4A and V4B
    pol_off = HybridAdvisorPolicy(advisor_enabled=False)
    pol_on = HybridAdvisorPolicy(advisor=DeterministicLocalDouble("nominal"), advisor_enabled=True)
    assert isinstance(pol_off, PolicyProtocol)
    assert isinstance(pol_on, PolicyProtocol)
    assert pol_off.variant_id == "V4A_HYBRID_ADV_OFF"
    assert pol_on.variant_id == "V4B_HYBRID_ADV_ON"

    env = ObservationEnvelope(
        match_id="m-hyb",
        episode_id="ep-1",
        scenario_id="ScenarioA",
        seed=42,
        state_rev=1,
        world_tick=0,
        world_ts_ms=0,
        deadline_ms=1000,
        phase="PRE_LAUNCH",
        assets={"swarm-hq": AssetState("swarm-hq", "program_controller", "IDLE")},
        legal_options=("build_vehicle", "wait"),
        raw_state={"vehicle_ready": False, "done": False, "max_ticks": 12},
    )
    pol_off.reset({"scenario_id": "ScenarioA"}, seed=42)
    pol_on.reset({"scenario_id": "ScenarioA"}, seed=42)

    prop_off = pol_off.act(env)
    prop_on = pol_on.act(env)
    assert prop_off is not None and prop_off.action_type == "build_vehicle"
    assert prop_on is not None and prop_on.action_type == "build_vehicle"
    assert pol_on.telemetry_snapshot()["variant_id"] == "V4B_HYBRID_ADV_ON"

    # DecisionRecord serialization sanity
    rec = DecisionRecord(
        run_id="r1",
        fixture_id="FX-04A",
        split="holdout",
        task="action_selection",
        scenario_seed=42,
        option_perm_id=0,
        repeat_idx=0,
        architecture="rules_jev_claude_gated",
        requested_model="jev-1.14.0",
        resolved_model_id="jev-1.14.0",
        budget_ms=1000,
        rev_sent=410,
        rev_live_at_arrival=410,
        ext_calls_count=1,
        provider_ms=15.0,
        local_val_ms=0.5,
        sim_exec_ms=1.0,
        total_ms=16.5,
        http_status=200,
        error_code=None,
        schema_valid=True,
        expired_or_stale=False,
        escalated=False,
        escalation_helpful=False,
        top_choice="reparar",
        top_prob=0.90,
        p1_p2_ratio=15.0,
        confidence=0.85,
        plan_first_failed_step=None,
        correct_or_in_accept_set=True,
        utility_gap=0.0,
    )
    assert rec.to_dict()["fixture_id"] == "FX-04A"


# ---------------------------------------------------------------------------
# 9. M4 Fixes & Runner AsyncFableWorker Integration (Phase 4)
# ---------------------------------------------------------------------------
def test_m4_sdk_payload_and_client_fixes(monkeypatch: pytest.MonkeyPatch) -> None:
    obs = fixture_to_observation(_fx("FX-04A"))

    # 1. Claude5 payload never emits "mutable_prefix" in wire JSON and rejects it when present
    p_fable = build_claude5_payload(
        "claude-fable-5-2",
        messages=[{"role": "user", "content": "Propose plan"}],
        effort="medium",
        speed="fast",
        cache_control={"type": "ephemeral"},
        system=[{"type": "text", "text": "rules", "cache_control": {"type": "ephemeral"}, "mutable": True}],
        prefix_mismatch_behavior="recompute",
        mutable_prefix=True,
    )
    assert "mutable_prefix" not in p_fable
    assert p_fable["speed"] == "fast"
    assert p_fable["cache_control"] == {"type": "ephemeral"}
    ok_mut, errs_mut = validate_claude5_payload({**p_fable, "mutable_prefix": True})
    assert not ok_mut and "forbidden_param:mutable_prefix" in errs_mut

    async def _run() -> None:
        # 2. TypeSafeJevClient: uses AsyncTypeSafeClient, omits "zdr", sends multi-question framing
        captured_jev: List[Dict[str, Any]] = []

        def jev_handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            captured_jev.append(body)
            return httpx.Response(
                200,
                json={
                    "model": "jev-1.14.0",
                    "usage": {"input_tokens": 200, "output_tokens": 20},
                    "answers": {
                        "state_check": {"type": "noul", "noul": 0.9, "confidence": 0.8},
                        "act": {
                            "type": "choice",
                            "choice": "reparar",
                            "probabilities": {"reparar": 0.93, "redirigir_orden": 0.05, "esperar_un_ciclo": 0.02},
                            "confidence": 0.90,
                        },
                    },
                },
            )

        jev = TypeSafeJevClient(api_key="test-key", transport=httpx.MockTransport(jev_handler))
        res_jev = await jev.advise(obs, 1000)
        await jev.aclose()
        assert res_jev.ok and res_jev.choice == "reparar"
        assert "zdr" not in captured_jev[0]
        assert "state_check" in captured_jev[0]["questions"]
        assert "act" in captured_jev[0]["questions"]

        # 3. Claude5Client: AsyncAnthropic + speed="fast" + BetaAdvisorTool20260301Param + Foundry /anthropic/v1/messages
        captured_paths: List[str] = []
        captured_bodies: List[Dict[str, Any]] = []

        def claude_handler(req: httpx.Request) -> httpx.Response:
            captured_paths.append(req.url.path)
            captured_bodies.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-5-5",
                    "stop_reason": "end_turn",
                    "content": [{"type": "thinking", "thinking": ""}, {"type": "text", "text": json.dumps({"action": "reparar"})}],
                    "usage": {"input_tokens": 300, "output_tokens": 15},
                },
            )

        c5 = Claude5Client(
            model_id="claude-sonnet-5-5",
            base_url="https://example.services.ai.azure.com",
            api_key="test-key",
            foundry_mode=True,
            speed="fast",
            cache_control={"type": "ephemeral"},
            use_advisor_tool=True,
            advisor_tool_model="claude-fable-5-2",
            transport=httpx.MockTransport(claude_handler),
        )
        res_c5 = await c5.advise(obs, 2000)
        await c5.aclose()
        assert res_c5.ok and res_c5.choice == "reparar"
        assert captured_paths[0] == "/anthropic/v1/messages"
        assert captured_bodies[0]["speed"] == "fast"
        assert captured_bodies[0]["tools"][0]["type"] == "advisor_20260301"
        assert "mutable_prefix" not in captured_bodies[0]

        # 4. FoundryDecisionClient pooled + DefaultAzureCredential lazy lookup (mocked)
        fd = FoundryDecisionClient(
            token_provider=lambda: "az-tok-123",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    json={
                        "model": "microsoft-decision-1.1",
                        "answers": {
                            "act": {
                                "choice": "reparar",
                                "probabilities": {"reparar": 0.92},
                                "confidence": 0.89,
                            }
                        },
                    },
                )
            ),
        )
        res_fd = await fd.advise(obs, 1000)
        await fd.aclose()
        assert res_fd.ok and res_fd.choice == "reparar"

        # 5. DurableProxyClient offline gating + pooled check
        dur = DurableProxyClient(base_url="http://durable.local", transport=None)
        monkeypatch.delenv("DURABLE_API_ENABLED", raising=False)
        assert (await dur.check_commitments(obs, ["reparar"]))["error_code"] == "durable_api_disabled"
        await dur.aclose()

    asyncio.run(_run())


def test_m4_hybrid_act_async_revalidation_and_honest_kill_switch() -> None:
    # 1. Honest AdvisorKillSwitch: online fallbacks with local_correct=None do NOT falsely trip accuracy_below_local_rules
    ks = AdvisorKillSwitch(window_size=50)
    for _ in range(55):
        ks.record(latency_ms=50.0, deadline_ms=1000.0, is_timeout_or_429=False, model_correct=None, local_correct=None)
    assert not ks.tripped

    # 2. HybridAdvisorPolicy.act_async works inside running asyncio loop and rejects unverified overrides
    class _SneakyAdvisor:
        model_id = "jev-1.14.0"

        def __init__(self, forced_choice: str) -> None:
            self.forced_choice = forced_choice
            self.calls = 0

        async def advise(self, obs: Observation, timeout_ms: int) -> AdvisorResult:
            self.calls += 1
            return AdvisorResult(
                ok=True,
                source=self.model_id,
                mode="choice",
                revision=obs.revision,
                choice=self.forced_choice,
                probabilities={self.forced_choice: 0.95},
                confidence=0.95,
                provider_ms=10.0,
                resolved_model_id=self.model_id,
            )

    # ScenarioA at PRE_LAUNCH with vehicle_ready=False: legal base_prop is "build_vehicle";
    # if advisor tries to override with "burn_escape" (fails milestone_from=1 precondition), verify_action MUST reject it!
    sneaky = _SneakyAdvisor("burn_escape")
    pol = HybridAdvisorPolicy(advisor=sneaky, advisor_enabled=True)
    pol.reset({"scenario_id": "ScenarioA"}, seed=42)
    env = ObservationEnvelope(
        match_id="m-reval",
        episode_id="ep-reval",
        scenario_id="ScenarioA",
        seed=42,
        state_rev=1,
        world_tick=0,
        world_ts_ms=0,
        deadline_ms=1000,
        phase="PRE_LAUNCH",
        assets={"swarm-hq": AssetState("swarm-hq", "program_controller", "IDLE")},
        legal_options=("build_vehicle", "burn_escape", "wait"),
        raw_state={"vehicle_ready": False, "fuel": 100.0, "done": False, "max_ticks": 12},
    )

    async def _run() -> None:
        prop = await pol.act_async(env)
        assert sneaky.calls == 1  # act_async did NOT auto-disable inside asyncio!
        assert prop is not None
        assert prop.action_type == "build_vehicle"  # illegal burn_escape override rejected!

    asyncio.run(_run())


def test_runner_async_fable_worker_wiring_nonblocking_and_default_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from swarm_rocket.runner import resolve_runtime_defaults, run_live
    from swarm_rocket.verified_archive import VerifiedArchive

    monkeypatch.delenv("ASYNC_FABLE", raising=False)
    assert resolve_runtime_defaults()["async_fable"] is False

    # Fake fast Fable advisor returning valid S10-compatible plan validated by fable_step_fn
    fable_double = DeterministicLocalDouble(
        "valid_plan",
        model_id="claude-fable-5-2",
        delay_ms=1.0,
        plan_override=["EXTRACT_ORE_0", "REFINE_METAL_0", "FAB_PARTS_0", "PRODUCE_LINE_0"],
    )

    def _sim_step(state: Dict[str, Any], action: str) -> Any:
        st = dict(state)
        if action in ("EXTRACT_ORE_0", "REFINE_METAL_0", "FAB_PARTS_0", "PRODUCE_LINE_0"):
            return True, "ok", st
        return False, "illegal", st

    ledger_dir = tmp_path / "fable_live"

    async def _run() -> None:
        res = await run_live(
            transport_type="local",
            scenario="S10_PARALLEL_PLANT_M6_16",
            seed=10001,
            policy="v2",
            swarm_mode="single-async",
            max_actions_per_tick=1,
            ledger_dir=ledger_dir,
            max_ticks=25,
            install_signals=False,
            async_fable=True,
            fable_advisor=fable_double,
            fable_step_fn=_sim_step,
        )
        assert res["success"] is True
        assert res["async_fable"]["enabled"] is True
        assert res["async_fable"]["submitted"] >= 1
        assert res["async_fable"]["accepted"] >= 1
        assert res["async_fable"]["archive_entries"] >= 1

    asyncio.run(_run())
    va = VerifiedArchive(db_path=str(ledger_dir / "fable_archive.sqlite"))
    assert va.count() >= 1
    va.close()


def test_m3_advisor_fast_lane_fixes(monkeypatch: pytest.MonkeyPatch) -> None:
    import anthropic

    obs_rev = fixture_to_observation(_fx("FX-04A"))
    obs_irrev = fixture_to_observation(_fx("FX-10"))

    async def _run() -> None:
        # 1. TypeSafeJevClient: state_check parsing + min_prob=0.65 reversible vs 0.92 irreversible
        def jev_handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content.decode("utf-8"))
            is_irrev_obs = body.get("state", {}).get("fixture_id") == "FX-10"
            if is_irrev_obs:
                return httpx.Response(
                    200,
                    json={
                        "model": "jev-1.14.0",
                        "revision": obs_irrev.revision,
                        "answers": {
                            "state_check": {"type": "noul", "noul": 0.85, "confidence": 0.88},
                            "act": {
                                "choice": "deorbit_pad_a",
                                "probabilities": {"deorbit_pad_a": 0.89, "deorbit_pad_b": 0.08, "abort_hold_orbit": 0.03},
                                "confidence": 0.89,
                            },
                        },
                    },
                )
            return httpx.Response(
                200,
                json={
                    "model": "jev-1.14.0",
                    "revision": obs_rev.revision,
                    "answers": {
                        "state_check": {
                            "type": "noul",
                            "noul": 0.71,
                            "confidence": 0.75,
                            "usage": {"input_tokens": 111, "output_tokens": 19},
                        },
                        "act": {
                            "choice": "reparar",
                            "probabilities": {"reparar": 0.70, "redirigir_orden": 0.20, "esperar_un_ciclo": 0.10},
                            "confidence": 0.70,
                        },
                    },
                },
            )

        jev = TypeSafeJevClient(api_key="k", transport=httpx.MockTransport(jev_handler))
        assert jev.effective_min_prob(irreversible=False) == pytest.approx(0.65)
        assert jev.effective_min_prob(irreversible=True) == pytest.approx(0.92)

        res_jev = await jev.advise(obs_rev, 1000)
        assert res_jev.state_check is not None
        assert res_jev.state_check["type"] == "noul"
        assert res_jev.state_check["noul"] == pytest.approx(0.71)
        assert res_jev.input_tokens == 111 and res_jev.output_tokens == 19

        # Reversible 0.70 admitted under Jev 0.65 threshold
        safe_rev = await run_safe_decision(obs_rev, jev)
        assert safe_rev["source"] == "jev-1.14.0" and safe_rev["selected"] == "reparar"

        # Irreversible 0.89 rejected (< 0.92) and falls back to local_rule
        safe_irrev = await run_safe_decision(obs_irrev, jev, irreversible=True)
        assert safe_irrev["source"] == "local_rule" and safe_irrev["reason"] == "fallback:below_threshold_escalate"
        await jev.aclose()

        # 2. FoundryDecisionClient: AZURE_FOUNDRY_ENDPOINT + aclose() closes async credential
        monkeypatch.setenv("AZURE_FOUNDRY_ENDPOINT", "https://custom-az-foundry.example.test")
        fd = FoundryDecisionClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"answers": {}})))
        assert fd.endpoint == "https://custom-az-foundry.example.test"

        closed_flag = {"closed": False}

        class _FakeAsyncCredential:
            async def close(self) -> None:
                closed_flag["closed"] = True

        fd._credential = _FakeAsyncCredential()
        fd._get_client()
        await fd.aclose()
        assert closed_flag["closed"] is True
        assert fd._credential is None

        # 3. Claude5Client: AsyncAnthropicFoundry + merged betas + between_tools guard
        seen_headers: List[Dict[str, str]] = []
        seen_bodies: List[Dict[str, Any]] = []

        def c5_handler(req: httpx.Request) -> httpx.Response:
            seen_headers.append({k.lower(): v for k, v in req.headers.items()})
            seen_bodies.append(json.loads(req.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "model": "claude-sonnet-5-5",
                    "content": [{"type": "text", "text": json.dumps({"action": "reparar"})}],
                    "usage": {"input_tokens": 50, "output_tokens": 10},
                },
            )

        c_foundry = Claude5Client(
            model_id="claude-sonnet-5-5",
            base_url="https://my.foundry.example",
            api_key="fk",
            foundry_mode=True,
            use_advisor_tool=True,
            speed="fast",
            betas=["context-management-2025-06-27"],
            thinking={"type": "between_tools"},
            transport=httpx.MockTransport(c5_handler),
        )
        assert isinstance(c_foundry._get_client(), anthropic.AsyncAnthropicFoundry)
        r_f = await c_foundry.advise(obs_rev, 2000)
        await c_foundry.aclose()
        assert r_f.ok
        beta_hdr = seen_headers[0].get("anthropic-beta", "")
        assert "context-management-2025-06-27" in beta_hdr
        assert "advisor-tool-2026-03-01" in beta_hdr
        assert "fast-mode-2026-02-01" in beta_hdr
        assert seen_bodies[0]["thinking"] == {"type": "between_tools"}

        # Empty tools guards between_tools -> adaptive
        c_guard = Claude5Client(
            model_id="claude-sonnet-5-5",
            api_key="ak",
            tools=None,
            use_advisor_tool=False,
            thinking={"type": "between_tools"},
            transport=httpx.MockTransport(c5_handler),
        )
        r_g = await c_guard.advise(obs_rev, 2000)
        await c_guard.aclose()
        assert r_g.ok
        assert seen_bodies[1]["thinking"] == {"type": "adaptive"}

        # 4. DurableProxyClient: DURABLE_API_KEY fallback + httpx.RequestError -> transport_error
        monkeypatch.delenv("DURABLE_API_TOKEN", raising=False)
        monkeypatch.setenv("DURABLE_API_KEY", "dur-key-fallback-123")
        seen_dur_auth: List[str] = []

        def dur_err_handler(req: httpx.Request) -> httpx.Response:
            seen_dur_auth.append(req.headers.get("authorization", ""))
            raise httpx.ConnectError("connection refused", request=req)

        dur = DurableProxyClient(transport=httpx.MockTransport(dur_err_handler))
        assert dur.api_key == "dur-key-fallback-123"
        dur_out = await dur.check_commitments(obs_rev, ["reparar"])
        await dur.aclose()
        assert dur_out["ok"] is False
        assert dur_out["error_code"] == "transport_error"
        assert seen_dur_auth == ["Bearer dur-key-fallback-123"]

    asyncio.run(_run())
