"""Tests for P3: Blind Evaluation Harness (swarm_eval), Dashboard (Fix B14), Manifest Integrity (Fix B13), and Sealed Holdout S5-S8."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import warnings
from pathlib import Path

import numpy as np
import pytest
import yaml

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import AckStatus, ActionProposal
from swarm_rocket.fsm_rules import FSMRulesPolicy
from swarm_rocket.transports.local_sim import LocalSimTransport
from swarm_eval.dashboard_min import (
    bca_ci,
    build_min_dashboard,
    compute_dashboard_stats,
    hodges_lehmann,
    holm_adjust,
)
from swarm_eval.fixtures import (
    CRN_STREAM_NAMES,
    DEFAULT_ENV_FREEZE_PATH,
    DEFAULT_MANIFEST_PATH,
    DEFAULT_SEALED_DIR,
    HOLDOUT_SCENARIOS,
    HoldoutIntegrityError,
    PUBLIC_SCENARIOS,
    compute_file_sha256,
    compute_manifest_sha256,
    create_scenario_world,
    generate_public_fixtures,
    make_crn_streams,
    seal_archive,
    unseal_archive,
    verify_manifest_sha256,
    write_env_freeze,
)
from swarm_eval.runner import (
    CANONICAL_EPISODE_FIELDS,
    CoordinatedSwarmPolicy,
    EpisodeSpec,
    GitDirtyError,
    HybridPlannerPolicy,
    PACEControlPolicy,
    compute_internal_score,
    get_worker_milp_daemon,
    register_variant,
    resolve_variant,
    run_evaluation,
    run_single_episode,
    verify_clean_git,
)


def _rm_readonly_tree(path: Path) -> None:
    if not path.exists():
        return
    for p in sorted(path.rglob("*"), reverse=True):
        try:
            p.chmod(p.stat().st_mode | stat.S_IWUSR | stat.S_IXUSR)
        except OSError:
            pass
    try:
        path.chmod(path.stat().st_mode | stat.S_IWUSR | stat.S_IXUSR)
    except OSError:
        pass
    shutil.rmtree(path)


# ---------------------------------------------------------------------------
# Fix B13: Manifest SHA-256 & Environment Freeze
# ---------------------------------------------------------------------------
def test_b13_manifest_sha256_matches_canonical_json_on_disk() -> None:
    raw = yaml.safe_load(DEFAULT_MANIFEST_PATH.read_text(encoding="utf-8"))
    expected = hashlib.sha256(
        json.dumps(raw, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    actual = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
    assert actual == expected
    assert not actual.startswith("7fd609ca")  # Must not return stale DR6 literal
    ok, verified = verify_manifest_sha256(DEFAULT_MANIFEST_PATH, expected)
    assert ok is True
    assert verified == expected


def test_b13_env_freeze_matches_real_files(tmp_path: Path) -> None:
    freeze_out = tmp_path / "env_freeze.sha256"
    written = write_env_freeze(out_path=freeze_out)
    assert "configs/scenario_manifest.yaml" in written
    assert "uv.lock" in written
    assert written["configs/scenario_manifest.yaml"] == compute_file_sha256(DEFAULT_MANIFEST_PATH)
    # Also verify existing artifacts/env_freeze.sha256 matches real files on disk
    existing_lines = DEFAULT_ENV_FREEZE_PATH.read_text(encoding="utf-8").strip().splitlines()
    parsed = {line.split()[-1]: line.split()[0] for line in existing_lines}
    assert parsed["configs/scenario_manifest.yaml"] == written["configs/scenario_manifest.yaml"]
    assert parsed["uv.lock"] == written["uv.lock"]


# ---------------------------------------------------------------------------
# Sealed Holdout Encryption / Decryption & Integrity
# ---------------------------------------------------------------------------
def test_seal_unseal_roundtrip_and_tamper_raises_holdout_integrity_error(tmp_path: Path) -> None:
    src = tmp_path / "src_holdout"
    src.mkdir()
    (src / "s5.json").write_text(json.dumps({"scenario_id": "S5_HIDDEN_BREAKDOWN"}), encoding="utf-8")
    (src / "nested").mkdir()
    (src / "nested" / "seeds.txt").write_text("34000..34059\n", encoding="utf-8")

    arc = tmp_path / "holdout.tar.gz.enc"
    key = tmp_path / ".holdout.key"
    mh = tmp_path / "holdout_manifest.sha256"

    info = seal_archive(src, arc, key, mh, use_age_if_available=False)
    assert info["backend"] == "python_ctr_hmac"
    assert (key.stat().st_mode & 0o777) == 0o400
    assert (arc.stat().st_mode & 0o777) == 0o400
    assert (mh.stat().st_mode & 0o777) == 0o400

    dest = tmp_path / "unsealed_ro"
    try:
        unseal_archive(arc, key, dest, read_only=True)
        assert json.loads((dest / "s5.json").read_text(encoding="utf-8"))["scenario_id"] == "S5_HIDDEN_BREAKDOWN"
        assert (dest / "nested" / "seeds.txt").read_text(encoding="utf-8") == "34000..34059\n"
        assert (dest / "s5.json").stat().st_mode & 0o777 == 0o400
    finally:
        _rm_readonly_tree(dest)

    # Wrong key must raise HoldoutIntegrityError
    wrong_key = tmp_path / "wrong.key"
    wrong_key.write_text(("ab" * 32) + "\n", encoding="utf-8")
    dest_bad1 = tmp_path / "dest_bad1"
    with pytest.raises(HoldoutIntegrityError):
        unseal_archive(arc, wrong_key, dest_bad1, read_only=True)

    # Tampering a single byte of archive must raise HoldoutIntegrityError
    tampered_arc = tmp_path / "tampered.tar.gz.enc"
    raw = bytearray(arc.read_bytes())
    raw[30] ^= 0xFF
    tampered_arc.write_bytes(bytes(raw))
    dest_bad2 = tmp_path / "dest_bad2"
    with pytest.raises(HoldoutIntegrityError):
        unseal_archive(tampered_arc, key, dest_bad2, read_only=True)


def test_real_sealed_holdout_directory_exists_and_unseals(tmp_path: Path) -> None:
    key_path = DEFAULT_SEALED_DIR / ".holdout.key"
    arc_path = (
        DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age"
        if (DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age").exists()
        else DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.enc"
    )
    manifest_hash = DEFAULT_SEALED_DIR / "holdout_manifest.sha256"

    assert key_path.exists()
    assert arc_path.exists()
    assert manifest_hash.exists()
    assert (key_path.stat().st_mode & 0o777) == 0o400
    assert (manifest_hash.stat().st_mode & 0o777) == 0o400

    dest = tmp_path / "holdout_ro"
    try:
        unseal_archive(arc_path, key_path, dest, read_only=True)
        specs = json.loads((dest / "holdout_specs.json").read_text(encoding="utf-8"))
        for sid in HOLDOUT_SCENARIOS:
            assert sid in specs["scenarios"]
            assert (dest / f"{sid}.json").exists()
    finally:
        _rm_readonly_tree(dest)


# ---------------------------------------------------------------------------
# 4-Stream CRN & S1-S8 Scenario Generation
# ---------------------------------------------------------------------------
def test_crn_four_streams_are_deterministic_and_independent() -> None:
    s_a = make_crn_streams(20001)
    s_b = make_crn_streams(20001)
    assert tuple(s_a.keys()) == CRN_STREAM_NAMES
    draws_a = {k: [rng.random() for _ in range(5)] for k, rng in s_a.items()}
    draws_b = {k: [rng.random() for _ in range(5)] for k, rng in s_b.items()}
    assert draws_a == draws_b
    # All 4 streams must produce distinct sequences
    vals = [tuple(v) for v in draws_a.values()]
    assert len(set(vals)) == 4


def test_public_and_holdout_scenarios_mechanics(tmp_path: Path) -> None:
    # Public fixture spec generation
    pub_file = generate_public_fixtures(tmp_path / "pub")
    pub_data = json.loads(pub_file.read_text(encoding="utf-8"))
    assert set(PUBLIC_SCENARIOS).issubset(pub_data["scenarios"].keys())

    # S2 wall-clock drift exposes slow decisions via advance_world
    w2 = create_scenario_world("S2_WALLCLOCK_DRIFT", "m-s2", 20100)
    assert 200 <= w2.clock.tick_ms <= 500
    w2.advance_world(w2.state["max_ticks"] * w2.clock.tick_ms + 100)
    assert w2.state["done"] is True
    assert w2.state.get("failure_reason") == "F_WALLCLOCK_TIMEOUT"

    # S4 3 orthogonal staleness patterns
    w4 = create_scenario_world("S4_PARTIAL_OBS", "m-s4", 20300)
    obs4 = w4.observe()
    assert len(obs4["sensor_ages_ms"]) == 3
    assert obs4["state"]["staleness_patterns"] == [
        "orbital_ttl_2ticks",
        "thermal_drift_bias",
        "delayed_inventory",
    ]

    # S5 40-60% capacity drop mid-run
    w5 = create_scenario_world("S5_HIDDEN_BREAKDOWN", "m-s5", 34001)
    assert 0.40 <= w5.capacity_drop_pct <= 0.60
    init_cap = w5.state["energy_cap"]
    for _ in range(w5.breakdown_tick + 1):
        w5.step_tick()
    assert w5.breakdown_applied is True
    assert w5.state["energy_cap"] < init_cap

    # S6 CAS revision conflict triggers REJECTED_STALE and recovers
    w6 = create_scenario_world("S6_HIDDEN_REV_CONFLICT", "m-s6", 35001)
    assert len(w6.conflict_ticks) == 2

    # S7 lost ACK + schema v1.1 drift normalized cleanly by SwarmAdapter
    w7 = create_scenario_world("S7_HIDDEN_ACK_IFACE", "m-s7", 36001)
    raw7 = w7.observe()
    assert raw7["schema_rev"] == "swarm-rocket/1.1"
    assert raw7["last_ack"] is None
    assert "energy_mj" in raw7["resources"]
    assert "fuel_t" in raw7["resources"]
    adapter = SwarmAdapter(LocalSimTransport(w7), tick_ms=1000, server_supports_idempotency=False)
    env7 = adapter.normalize_observation(raw7)
    assert env7.resources["fuel_kg"] == pytest.approx(100.0)
    assert env7.state_rev == raw7["revision"]

    # S8 >=18% strategic reserve requirement
    w8 = create_scenario_world("S8_HIDDEN_RESERVE_ONLY", "m-s8", 37001)
    env8 = adapter.normalize_observation(w8.observe())
    assert env8.reserves["fuel_kg"] >= 18.0
    # A policy that wastes fuel below 18% before M2 shock fails S8
    w8_fail = create_scenario_world("S8_HIDDEN_RESERVE_ONLY", "m-s8-fail", 37001)
    w8_fail.state["fuel"] = 70.0  # will drop below 18kg after launch+escape -> shock drains it
    pol = FSMRulesPolicy()
    ad8 = SwarmAdapter(LocalSimTransport(w8_fail), tick_ms=1000)
    for _ in range(10):
        if w8_fail.state["done"]:
            break
        o = ad8.observe("commander-1", w8_fail.clock.world_ts_ms)
        p = pol.act(o)
        if p is None:
            w8_fail.step_tick()
            continue
        cmd, _ = ad8.validate(o, p, w8_fail.clock.world_ts_ms)
        if cmd:
            ad8.submit(cmd)
    assert w8_fail.state["success"] is False


# ---------------------------------------------------------------------------
# Runner Tests (Smoke, Scoring, Clock Modes, Cache Phases, A/A, PACE, Git)
# ---------------------------------------------------------------------------
def test_runner_scoring_timeout_and_error_rules() -> None:
    # Completed M4 at t=90s / H=180s -> 20*4 + 10 + 10*(1 - 0.5) = 95.0
    m, c, w_s, s_int = compute_internal_score(4, 1, 90.0, 180.0, "OK")
    assert (m, c, w_s, s_int) == (4, 1, 90.0, 95.0)
    # TIMEOUT retains M=2, C=0, world_clock_s=H, score=40.0
    m_t, c_t, w_t, s_t = compute_internal_score(2, 1, 50.0, 180.0, "TIMEOUT")
    assert (m_t, c_t, w_t, s_t) == (2, 0, 180.0, 40.0)
    # ERROR / NO_RESULT imputed to M=0, C=0, score=0.0
    assert compute_internal_score(3, 1, 40.0, 180.0, "ERROR") == (0, 0, 40.0, 0.0)
    assert compute_internal_score(3, 1, 40.0, 180.0, "NO_RESULT") == (0, 0, 40.0, 0.0)


def test_runner_smoke_test_with_v1_and_canonical_schema(tmp_path: Path) -> None:
    out_dir = tmp_path / "smoke_out"
    res = run_evaluation(
        manifest_path=DEFAULT_MANIFEST_PATH,
        suite="smoke_test",
        variants=["V1_RULES_FSM"],
        workers=2,
        out_dir=out_dir,
    )
    assert res["total_episodes"] == 24
    ep_file = Path(res["episodes_path"])
    rows = [json.loads(line) for line in ep_file.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 24
    for r in rows:
        assert set(CANONICAL_EPISODE_FIELDS).issubset(r.keys())
        assert 0 <= r["final_milestone"] <= 4
        assert r["status"] == "OK"
        assert r["completed"] == 1


def test_runner_cache_phases_randomize_aa_pace_and_unsealed_holdout(tmp_path: Path) -> None:
    # Unseal holdout into read-only dir and run selection_benchmark subset via custom holdout test
    dest = tmp_path / "holdout_ro"
    try:
        arc_path = (
            DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age"
            if (DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age").exists()
            else DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.enc"
        )
        unseal_archive(
            arc_path,
            DEFAULT_SEALED_DIR / ".holdout.key",
            dest,
            read_only=True,
        )
        cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
        for sid in HOLDOUT_SCENARIOS:
            rec = run_single_episode(
                EpisodeSpec(sid, "holdout_sealed", 34001, "V1_RULES_FSM", "sim_clock", "unknown", "cold"),
                "run-holdout",
                "dev",
                cfg_sha,
            )
            assert rec["status"] == "OK"
            assert rec["final_milestone"] == 4
    finally:
        _rm_readonly_tree(dest)

    # Separated cache phases + A/A + PACE + randomize_order
    out_dir = tmp_path / "phases_out"
    res = run_evaluation(
        manifest_path=DEFAULT_MANIFEST_PATH,
        suite="e1_policy",
        variants=["V1_RULES_FSM"],
        clock_modes=["sim_clock"],
        knowledge_regimes=["known"],
        randomize_order=True,
        separate_cache_phases=True,
        aa_control=True,
        pace_control=True,
        out_dir=out_dir,
    )
    rows = [json.loads(line) for line in Path(res["episodes_path"]).read_text(encoding="utf-8").splitlines()]
    phases = {r["cache_phase"] for r in rows}
    assert phases == {"cold", "warmup", "warm"}
    variants_seen = {r["variant_id"] for r in rows}
    assert {"V1_RULES_FSM#AA1", "V1_RULES_FSM#AA2", "PACE_CONTROL"} == variants_seen


def test_runner_verify_clean_git_flag_on_dirty_repo(tmp_path: Path) -> None:
    # Create a temporary dirty git repo to test --verify-clean-git vs --allow-dirty
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    (repo / "a.txt").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

    verify_clean_git(repo, allow_dirty=False)
    (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
    with pytest.raises(GitDirtyError):
        verify_clean_git(repo, allow_dirty=False)
    verify_clean_git(repo, allow_dirty=True)


def test_runner_handles_crashing_variant_as_error_worst_case() -> None:
    class _CrashingPolicy:
        variant_id = "V_CRASH_TEST"

        def reset(self, scenario_meta, seed, cache_mode="cold"):
            pass

        def act(self, obs):
            raise RuntimeError("boom")

        def on_receipt(self, receipt):
            pass

        def telemetry_snapshot(self):
            return {}

    register_variant("V_CRASH_TEST", _CrashingPolicy)
    rec = run_single_episode(
        EpisodeSpec("S1_TURN_MISSION", "public", 20000, "V_CRASH_TEST", "sim_clock", "known", "cold"),
        "r1",
        "sha",
        "cfg",
    )
    assert rec["status"] == "ERROR"
    assert rec["error_flag"] == 1
    assert rec["final_milestone"] == 0
    assert rec["completed"] == 0
    assert rec["internal_score"] == 0.0


# ---------------------------------------------------------------------------
# Fix B14: Dashboard Regressions
# ---------------------------------------------------------------------------
def _make_row(
    variant_id: str,
    scenario_id: str,
    seed: int,
    score: float,
    completed: int,
    milestone: int = 4,
    clock_mode: str = "sim_clock",
    knowledge_regime: str = "known",
    cache_phase: str = "cold",
    status: str = "OK",
    warm_p95: float = 4.2,
) -> dict:
    return {
        "run_id": "r1",
        "git_sha": "abc",
        "config_sha256": "def",
        "episode_id": f"{variant_id}-{scenario_id}-{seed}-{clock_mode}-{knowledge_regime}",
        "scenario_id": scenario_id,
        "split": "public",
        "seed": seed,
        "variant_id": variant_id,
        "clock_mode": clock_mode,
        "knowledge_regime": knowledge_regime,
        "cache_phase": cache_phase,
        "state_rev_end": 5,
        "final_milestone": milestone,
        "completed": completed,
        "internal_score": score,
        "score_official": None,
        "world_clock_s": 5.0,
        "ttfh_world_s": 1.0,
        "ttfh_starter_min": None,
        "setup_build_time_s": 0.0,
        "decision_latency_cold_ms": 10.0,
        "decision_latency_warm_p50_ms": 1.5,
        "decision_latency_warm_p95_ms": warm_p95,
        "rejected_actions": 0,
        "duplicate_effects": 0,
        "recovery_count": 0,
        "recovery_max_ms": 0.0,
        "timeout_flag": 0,
        "error_flag": 1 if status in ("ERROR", "NO_RESULT") else 0,
        "status": status,
        "failure_codes": [],
        "resource_reserve_pct": 20.0,
        "rss_peak_mb": 50.0,
        "api_calls": 0,
        "tokens_in": 0,
        "tokens_out": 0,
        "cost_usd": 0.0,
        "human_interventions_min": 0.0,
        "milestone_evidence": {},
    }


def test_b14_aa_zero_variance_bca_no_nan_or_warnings(tmp_path: Path) -> None:
    jsonl = tmp_path / "aa.jsonl"
    rows = []
    for seed in range(20000, 20010):
        rows.append(_make_row("V1_RULES_FSM", "S1_TURN_MISSION", seed, 95.0, 1))
        rows.append(_make_row("V1_AA_COPY", "S1_TURN_MISSION", seed, 95.0, 1))
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        bundle = build_min_dashboard(jsonl, baseline="V1_RULES_FSM", print_output=False)
        low, high = bca_ci(np.zeros(10))
        assert low == 0.0 and high == 0.0
    assert not any("Degenerate" in str(w.message) or "nan" in str(w.message).lower() for w in caught)
    c = bundle["contrasts"][0]
    assert c["delta_mean"] == 0.0
    assert c["bca_low"] == 0.0 and c["bca_high"] == 0.0
    assert c["mcnemar_p_holm"] == 1.0
    assert c["wilcoxon_p_holm"] == 1.0
    assert (c["wins"], c["losses"], c["ties"]) == (0, 0, 10)


def test_b14_duplicate_rows_and_distinct_clock_knowledge_cells(tmp_path: Path) -> None:
    jsonl = tmp_path / "dup.jsonl"
    rows = [
        # Duplicate repeat for same (scenario, seed, clock_mode, knowledge_regime) -> must aggregate via pivot_table
        _make_row("V1_RULES_FSM", "S1_TURN_MISSION", 20000, 90.0, 1, clock_mode="sim_clock", knowledge_regime="known"),
        _make_row("V1_RULES_FSM", "S1_TURN_MISSION", 20000, 94.0, 1, clock_mode="sim_clock", knowledge_regime="known"),
        _make_row("V3_SWARM_COORD", "S1_TURN_MISSION", 20000, 96.0, 1, clock_mode="sim_clock", knowledge_regime="known"),
        # Distinct clock_mode / knowledge_regime must remain separate pair cells (NOT collapsed!)
        _make_row("V1_RULES_FSM", "S1_TURN_MISSION", 20000, 80.0, 1, clock_mode="wall_clock_sim", knowledge_regime="partial"),
        _make_row("V3_SWARM_COORD", "S1_TURN_MISSION", 20000, 88.0, 1, clock_mode="wall_clock_sim", knowledge_regime="partial"),
        # Warmup row must be excluded
        _make_row("V3_SWARM_COORD", "S1_TURN_MISSION", 20000, 10.0, 0, cache_phase="warmup"),
    ]
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    stats_bundle = compute_dashboard_stats(jsonl, baseline="V1_RULES_FSM")
    c = stats_bundle["contrasts"][0]
    assert c["n_pairs"] == 2
    # Pair 1: 96 - mean(90,94)=92 -> +4; Pair 2: 88 - 80 -> +8 => mean = +6.0
    assert c["delta_mean"] == pytest.approx(6.0)
    assert "warm_p95_ms" in stats_bundle["markdown_table"]


def test_b14_error_no_result_worst_case_imputation_never_dropped(tmp_path: Path) -> None:
    jsonl = tmp_path / "err.jsonl"
    rows = [
        _make_row("V1_RULES_FSM", "S1_TURN_MISSION", 20000, 95.0, 1),
        _make_row("V1_RULES_FSM", "S1_TURN_MISSION", 20001, 95.0, 1),
        # Candidate has ERROR on seed 20000 (even with misleading non-zero raw fields) and missing seed 20001
        _make_row("V2_CAND", "S1_TURN_MISSION", 20000, 50.0, 1, milestone=2, status="ERROR"),
        # Seed 20002 present for V2_CAND but missing for V1_RULES_FSM
        _make_row("V2_CAND", "S1_TURN_MISSION", 20002, 95.0, 1),
    ]
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    stats_bundle = compute_dashboard_stats(jsonl, baseline="V1_RULES_FSM")
    summary = stats_bundle["summary"].set_index("variant_id")
    # V2_CAND has 2 rows in jsonl, one is ERROR -> imputed to 0.0, so mean_score = (0.0 + 95.0)/2 = 47.5, comp_pct = 50.0
    assert summary.loc["V2_CAND", "n_eps"] == 2
    assert summary.loc["V2_CAND", "mean_score"] == pytest.approx(47.5)
    assert summary.loc["V2_CAND", "comp_pct"] == pytest.approx(50.0)
    assert summary.loc["V2_CAND", "non_ok"] == 1

    # Paired grid has 3 cells (20000, 20001, 20002):
    # 20000: 0 - 95 = -95; 20001: 0 - 95 = -95; 20002: 95 - 0 = +95 => mean = -95/3
    c = stats_bundle["contrasts"][0]
    assert c["n_pairs"] == 3
    assert c["delta_mean"] == pytest.approx(-95.0 / 3.0)


def test_b14_warm_p95_ms_and_stat_helpers(tmp_path: Path) -> None:
    assert hodges_lehmann(np.array([1.0, 3.0, 5.0])) == pytest.approx(3.0)
    adj = holm_adjust([0.01, 0.04, 0.03])
    assert list(adj) == pytest.approx([0.03, 0.06, 0.06])

    jsonl = tmp_path / "md.jsonl"
    rows = [
        _make_row("V1_RULES_FSM", "S1_TURN_MISSION", 20000, 90.0, 1, warm_p95=7.7),
        _make_row("V3_SWARM_COORD", "S1_TURN_MISSION", 20000, 95.0, 1, warm_p95=12.3),
    ]
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    bundle = build_min_dashboard(jsonl, baseline="V1_RULES_FSM", print_output=False)
    assert "warm_p95_ms" in bundle["rendered"]
    assert "cold_p95_ms" in bundle["rendered"]
    assert "warm_p50_ms" in bundle["rendered"]
    assert "7.7" in bundle["rendered"]
    assert "12.3" in bundle["rendered"]


# ---------------------------------------------------------------------------
# Gate 2 Regressions: Genuine V2-V5/PACE Wiring, Timing Propagation & duplicate_effects
# ---------------------------------------------------------------------------
def test_v2_uses_rhc_astar_and_prewarmed_milp_daemon_and_fsm_only_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from swarm_rocket.planner_industry_milp import RHCMILPPolicy
    from swarm_rocket.planner_mission_astar import RHCAStarPolicy

    pol = resolve_variant("V2_RHC_ASTAR")
    assert isinstance(pol, HybridPlannerPolicy)
    assert isinstance(pol.mission_policy, RHCAStarPolicy)
    assert isinstance(pol.industry_policy, RHCMILPPolicy)
    assert pol.industry_policy.daemon is get_worker_milp_daemon()
    assert pol.industry_policy.daemon.is_warmed_up is True

    pol_alias = resolve_variant("V2_SEARCH_HORIZON")
    assert isinstance(pol_alias, HybridPlannerPolicy)
    assert pol_alias.industry_policy.daemon is get_worker_milp_daemon()

    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
    rec_mission = run_single_episode(
        EpisodeSpec("S1_TURN_MISSION", "public", 20001, "V2_RHC_ASTAR", "sim_clock", "known", "cold"),
        "r-v2m",
        "sha",
        cfg_sha,
    )
    assert rec_mission["status"] == "OK" and rec_mission["completed"] == 1

    rec_ind = run_single_episode(
        EpisodeSpec("S3_IND_MAINT", "public", 20201, "V2_RHC_ASTAR", "sim_clock", "partial", "cold"),
        "r-v2i",
        "sha",
        cfg_sha,
    )
    assert rec_ind["status"] == "OK" and rec_ind["completed"] == 1

    # Respect PLANNER_MODE=fsm_only
    monkeypatch.setenv("PLANNER_MODE", "fsm_only")
    pol_fsm = resolve_variant("V2_RHC_ASTAR")
    assert isinstance(pol_fsm.mission_policy, FSMRulesPolicy)
    assert isinstance(pol_fsm.industry_policy, FSMRulesPolicy)


def test_v3_v4a_v4b_v5_and_pace_genuine_component_wiring() -> None:
    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)

    # V3_SWARM_COORD runs SequentialSwarmCoordinator + VerifiedArchive
    pol_v3 = resolve_variant("V3_SWARM_COORD")
    assert isinstance(pol_v3, CoordinatedSwarmPolicy)
    assert pol_v3.uses_coordinator is True
    rec_v3 = run_single_episode(
        EpisodeSpec("S7_HIDDEN_ACK_IFACE", "holdout_sealed", 36001, "V3_SWARM_COORD", "sim_clock", "unknown", "cold"),
        "r-v3",
        "sha",
        cfg_sha,
        policy_instance=pol_v3,
    )
    assert rec_v3["status"] == "OK" and rec_v3["completed"] == 1
    assert rec_v3["recovery_count"] >= 1
    tel_v3 = pol_v3.telemetry_snapshot()
    assert tel_v3["coordinator_cycles"] >= 5
    assert tel_v3["verified_archive_entries"] >= 5

    # V4A_HYBRID_ADV_OFF vs V4B_HYBRID_ADV_ON
    pol_v4a = resolve_variant("V4A_HYBRID_ADV_OFF")
    pol_v4b = resolve_variant("V4B_HYBRID_ADV_ON")
    rec_v4a = run_single_episode(
        EpisodeSpec("S1_TURN_MISSION", "public", 20002, "V4A_HYBRID_ADV_OFF", "sim_clock", "known", "cold"),
        "r-v4a",
        "sha",
        cfg_sha,
        policy_instance=pol_v4a,
    )
    rec_v4b = run_single_episode(
        EpisodeSpec("S1_TURN_MISSION", "public", 20002, "V4B_HYBRID_ADV_ON", "sim_clock", "known", "cold"),
        "r-v4b",
        "sha",
        cfg_sha,
        policy_instance=pol_v4b,
    )
    assert rec_v4a["status"] == "OK" and rec_v4a["api_calls"] == 0
    assert rec_v4b["status"] == "OK" and 1 <= rec_v4b["api_calls"] <= 5
    assert rec_v4b["tokens_in"] > 0 and rec_v4b["cost_usd"] > 0.0
    assert pol_v4b.telemetry_snapshot()["advisor_accepted"] >= 1

    # V5_FACTORY_SWARM and PACE_CONTROL
    pol_v5 = resolve_variant("V5_FACTORY_SWARM")
    assert isinstance(pol_v5, CoordinatedSwarmPolicy)
    pol_pace = resolve_variant("PACE_CONTROL")
    assert isinstance(pol_pace, PACEControlPolicy)
    rec_pace = run_single_episode(
        EpisodeSpec("S3_IND_MAINT", "public", 20202, "PACE_CONTROL", "sim_clock", "partial", "cold"),
        "r-pace",
        "sha",
        cfg_sha,
        policy_instance=pol_pace,
    )
    assert rec_pace["status"] == "OK" and rec_pace["api_calls"] == 0


def test_timing_propagation_and_genuine_duplicate_effects_tracking() -> None:
    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)

    # Verify tick_ms & max_stale_ticks propagate deeply to nested policies
    pol_v4b = resolve_variant("V4B_HYBRID_ADV_ON")
    run_single_episode(
        EpisodeSpec("S2_WALLCLOCK_DRIFT", "public", 20100, "V4B_HYBRID_ADV_ON", "wall_clock_sim", "partial", "cold"),
        "r-prop",
        "sha",
        cfg_sha,
        policy_instance=pol_v4b,
    )
    expected_tick_ms = create_scenario_world("S2_WALLCLOCK_DRIFT", "m", 20100).clock.tick_ms
    assert pol_v4b.tick_ms == expected_tick_ms
    assert pol_v4b.backbone.mission_policy.tick_ms == expected_tick_ms
    assert pol_v4b.backbone.mission_policy.max_stale_ticks == 2

    # Verify genuine duplicate_effects > 0 when a non-idempotent Nivel 0 world applies duplicate action_id
    def _inject_duplicate(transport: LocalSimTransport) -> None:
        transport._world.support_revision = False
        transport._world.support_idempotency = False
        transport.duplicate_next = True

    rec_dup = run_single_episode(
        EpisodeSpec("S3_IND_MAINT", "public", 20200, "V1_RULES_FSM", "sim_clock", "partial", "cold"),
        "r-dup",
        "sha",
        cfg_sha,
        transport_hook=_inject_duplicate,
    )
    assert rec_dup["duplicate_effects"] >= 1


# ---------------------------------------------------------------------------
# Phase 1C Regressions: M1 Dashboard, M2 Holdout/Leaks/Solar, M7 Scenarios & CLI
# ---------------------------------------------------------------------------
def test_m1_dashboard_warm_p95_quantile_and_scenario_summary(tmp_path: Path) -> None:
    jsonl = tmp_path / "m1.jsonl"
    rows = []
    for i in range(20):
        warm_val = 100.0 if i == 19 else 0.1
        rows.append(_make_row("V2_RHC_ASTAR", "S3_IND_MAINT", 20200 + i, 99.0, 1, warm_p95=warm_val))
        rows.append(_make_row("V1_RULES_FSM", "S1_TURN_MISSION", 20000 + i, 99.0, 1, warm_p95=0.1))
    jsonl.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    bundle = build_min_dashboard(jsonl, baseline="V1_RULES_FSM", print_output=False)
    summary_df = bundle["summary"].set_index("variant_id")
    # 95th percentile of 19x 0.1 + 1x 100.0 must be 5.1 (not median 0.1!)
    assert float(summary_df.loc["V2_RHC_ASTAR", "warm_p95_ms"]) > 1.0
    assert "scenario_summary" in bundle
    scen_df = bundle["scenario_summary"]
    assert list(scen_df.columns) == [
        "scenario_id",
        "variant_id",
        "n_eps",
        "comp_pct",
        "mean_score",
        "warm_p50_ms",
        "warm_p95_ms",
        "cold_p95_ms",
    ]
    assert "### Per-Scenario Breakdown" in bundle["rendered"]


def test_m2_holdout_gating_s5_no_tick0_leak_age_roundtrip_and_expand_solar(tmp_path: Path) -> None:
    from swarm_eval.fixtures import load_manifest
    from swarm_eval.runner import build_episode_specs
    from swarm_rocket.verify_action import verify_action

    manifest = load_manifest(DEFAULT_MANIFEST_PATH)

    # e5_ensemble must raise ValueError when holdout_dir is None and allow_builtin_holdout=False
    with pytest.raises(ValueError, match="e5_ensemble"):
        build_episode_specs(manifest, suite="e5_ensemble", variants=["V1_RULES_FSM"])

    # e1_policy without holdout_dir runs PUBLIC_SCENARIOS only (4x4 = 16 specs)
    e1_pub = build_episode_specs(manifest, suite="e1_policy", variants=["V1_RULES_FSM"])
    assert {s.scenario_id for s in e1_pub} == set(PUBLIC_SCENARIOS)
    assert len(e1_pub) == 16

    # Unseal real age archive & verify e5_ensemble + e1_policy slice 4 holdout seeds (lo..lo+3)
    dest = tmp_path / "holdout_ro"
    arc_path = (
        DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age"
        if (DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.age").exists()
        else DEFAULT_SEALED_DIR / "holdout_sealed.tar.gz.enc"
    )
    try:
        unseal_archive(arc_path, DEFAULT_SEALED_DIR / ".holdout.key", dest, read_only=True)
        e5_specs = build_episode_specs(manifest, suite="e5_ensemble", variants=["V1_RULES_FSM"], holdout_dir=dest)
        assert {s.scenario_id for s in e5_specs} == set(PUBLIC_SCENARIOS) | set(HOLDOUT_SCENARIOS)
        s5_seeds = sorted({s.seed for s in e5_specs if s.scenario_id == "S5_HIDDEN_BREAKDOWN"})
        assert s5_seeds == [34000, 34001, 34002, 34003]

        e1_hold = build_episode_specs(manifest, suite="e1_policy", variants=["V1_RULES_FSM"], holdout_dir=dest)
        assert {s.scenario_id for s in e1_hold} == set(PUBLIC_SCENARIOS) | set(HOLDOUT_SCENARIOS)
        assert len(e1_hold) == 32
    finally:
        _rm_readonly_tree(dest)

    # age seal/unseal & tamper check if age binary is available
    if shutil.which("age") and shutil.which("age-keygen"):
        src_age = tmp_path / "age_src"
        src_age.mkdir()
        (src_age / "holdout_specs.json").write_text(json.dumps({"ok": True}), encoding="utf-8")
        age_arc = tmp_path / "test.tar.gz.age"
        age_key = tmp_path / ".age.key"
        age_mh = tmp_path / "age.sha256"
        info = seal_archive(src_age, age_arc, age_key, age_mh, use_age_if_available=True)
        assert info["backend"] == "age"
        bad_key = tmp_path / ".bad.key"
        bad_key.write_text("AGE-SECRET-KEY-1QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ\n", encoding="utf-8")
        with pytest.raises(HoldoutIntegrityError):
            unseal_archive(age_arc, bad_key, tmp_path / "bad_out", read_only=False)

    # S5 must NOT leak capacity_drop_pct at tick 0; only after breakdown_applied
    w5 = create_scenario_world("S5_HIDDEN_BREAKDOWN", "m-s5-noleak", 34001)
    obs0 = w5.observe()
    assert "capacity_drop_pct" not in obs0["state"]
    while not w5.breakdown_applied:
        w5.step_tick()
    obs_post = w5.observe()
    assert obs_post["state"]["capacity_drop_pct"] == w5.capacity_drop_pct

    # FSMRulesPolicy._act_scenario_c proposes expand_solar when solar_arrays < 2 and parts >= 2
    w5_solar = create_scenario_world("S5_HIDDEN_BREAKDOWN", "m-s5-solar", 34001)
    ad5 = SwarmAdapter(LocalSimTransport(w5_solar), tick_ms=1000, max_obs_age_ms=2000)
    pol = FSMRulesPolicy()
    pol.reset({"scenario_id": "S5_HIDDEN_BREAKDOWN"}, seed=34001)
    prop0 = pol.act(ad5.observe("coordinator", current_world_ms=w5_solar.clock.world_ts_ms))
    assert prop0 is not None and prop0.action_type == "expand_solar"


def test_m7_s2_accum_ms_s4_canonical_keys_s8_shock_and_sim_lab_variant(tmp_path: Path) -> None:
    from swarm_rocket.fsm_rules import _scenario_a_recipes
    from swarm_rocket.sim_lab import main as sim_lab_main
    from swarm_rocket.verify_action import envelope_to_snapshot, verify_action

    # S2 sub-ms accumulator + wall_clock_sim divergence while keeping A/A identical
    w2 = create_scenario_world("S2_WALLCLOCK_DRIFT", "m-s2-acc", 20100)
    assert w2.advance_world(0.4) == 0
    assert w2.advance_world(0.4) == 0
    w2.advance_world(0.4)
    assert w2.clock.world_ts_ms == 1

    cfg_sha = compute_manifest_sha256(DEFAULT_MANIFEST_PATH)
    r_v1 = run_single_episode(EpisodeSpec("S2_WALLCLOCK_DRIFT", "public", 20100, "V1_RULES_FSM#AA1", "wall_clock_sim", "known", "cold"), "r1", "sha", cfg_sha)
    r_v1b = run_single_episode(EpisodeSpec("S2_WALLCLOCK_DRIFT", "public", 20100, "V1_RULES_FSM#AA2", "wall_clock_sim", "known", "cold"), "r1", "sha", cfg_sha)
    r_v4b = run_single_episode(EpisodeSpec("S2_WALLCLOCK_DRIFT", "public", 20100, "V4B_HYBRID_ADV_ON", "wall_clock_sim", "known", "cold"), "r1", "sha", cfg_sha)
    assert r_v1["completed"] == 1 and r_v4b["completed"] == 1
    assert r_v1["world_clock_s"] == r_v1b["world_clock_s"]
    assert r_v4b["world_clock_s"] > r_v1["world_clock_s"]

    # S4 exact 3 canonical keys & real STALE_PRECONDITION on stale tick
    w4 = create_scenario_world("S4_PARTIAL_OBS", "m-s4-keys", 20300)
    ad4 = SwarmAdapter(LocalSimTransport(w4), tick_ms=1000, max_obs_age_ms=5000)
    rec4 = _scenario_a_recipes()
    o0 = ad4.observe("commander-1", current_world_ms=w4.clock.world_ts_ms)
    assert set(o0.sensor_ages_ms.keys()) == {"swarm-hq", "vehicle", "fuel_kg"}
    w4.step_tick(2)  # tick=2 -> orbital stale (3*tick_ms > max_stale_ticks=2)
    o2 = ad4.observe("commander-1", current_world_ms=w4.clock.world_ts_ms)
    snap2 = envelope_to_snapshot(o2, 1000, "mission", rec4, 14)
    vr2 = verify_action(snap2, "build_vehicle", rec4, max_stale_ticks=2)
    assert not vr2.ok and vr2.code == "STALE_PRECONDITION"

    # S8 shock range [6.0, 10.0]
    shocks = [create_scenario_world("S8_HIDDEN_RESERVE_ONLY", f"m-s8-{s}", s).shock_fuel_loss for s in range(37000, 37020)]
    assert all(6.0 <= x <= 10.0 for x in shocks)
    assert any(x > 6.0 for x in shocks)

    # sim_lab honors --variant across A, B1, B2, C
    for sc in ("A", "B1", "B2", "C"):
        out_f = tmp_path / f"sim_{sc}.json"
        rc = sim_lab_main(["--scenario", sc, "--seed", "42", "--variant", "V2_RHC_ASTAR", "--out", str(out_f)])
        assert rc == 0
        rows = [json.loads(ln) for ln in out_f.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert rows[-1]["variant"] == "V2_RHC_ASTAR"
        assert rows[-1]["planner_class"] == "HybridPlannerPolicy"

