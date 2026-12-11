"""P6-PartB Integration Tests: E4 Software Factory, E5 Blind Eval, B9/B10 Regressions & rhi_sim Isolation."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from swarm_eval.dashboard_min import build_min_dashboard
from swarm_eval.fixtures import DEFAULT_MANIFEST_PATH
from swarm_eval.runner import run_evaluation

SWARM_ROCKET_ROOT = Path("/home/user/swarm-rocket")
SWARM_LAB_ROOT = Path("/home/user/swarm-rocket-lab")
SWARM_SEALED_ROOT = Path("/home/user/swarm-rocket-eval-sealed")
RHI_SIM_ROOT = Path("/home/user")

FIVE_VARIANTS = (
    "V1_RULES_FSM",
    "V2_RHC_ASTAR",
    "V3_SWARM_COORD",
    "V4A_HYBRID_ADV_OFF",
    "V4B_HYBRID_ADV_ON",
)


# ---------------------------------------------------------------------------
# 1. End-to-End Multi-Variant Smoke + Dashboard Scoreboard
# ---------------------------------------------------------------------------
def test_p6_multivariant_smoke_and_dashboard_zero_double_commits(tmp_path: Path) -> None:
    out_dir = tmp_path / "e5_smoke"
    res = run_evaluation(
        manifest_path=DEFAULT_MANIFEST_PATH,
        suite="smoke_test",
        variants=FIVE_VARIANTS,
        workers=4,
        allow_dirty=True,
        out_dir=out_dir,
    )
    assert res["total_episodes"] == 24 * len(FIVE_VARIANTS)

    ep_path = Path(res["episodes_path"])
    assert ep_path.exists()
    rows = [json.loads(line) for line in ep_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 120
    assert {r["variant_id"] for r in rows} == set(FIVE_VARIANTS)

    for r in rows:
        assert r["status"] == "OK"
        assert r["duplicate_effects"] == 0

    bundle = build_min_dashboard(ep_path, baseline="V1_RULES_FSM", print_output=False)
    rendered = bundle["rendered"]
    assert "warm_p95_ms" in rendered
    assert "cold_p95_ms" in rendered
    assert "warm_p50_ms" in rendered
    assert "nan" not in rendered.lower()

    summary_df = bundle["summary"]
    assert "warm_p95_ms" in summary_df.columns
    assert set(summary_df["variant_id"].tolist()) == set(FIVE_VARIANTS)
    assert not summary_df.isna().any().any()

    contrasts = bundle["contrasts"]
    assert len(contrasts) == len(FIVE_VARIANTS) - 1
    for c in contrasts:
        assert not math.isnan(c["delta_mean"])
        assert not math.isnan(c["bca_low"])
        assert not math.isnan(c["bca_high"])
        assert c["bca_low"] <= c["delta_mean"] + 1e-9
        assert c["bca_high"] >= c["delta_mean"] - 1e-9
        assert 0.0 <= c["mcnemar_p_holm"] <= 1.0
        assert 0.0 <= c["wilcoxon_p_holm"] <= 1.0


# ---------------------------------------------------------------------------
# 2. run_e4_e5.sh --smoke-only, Checksums, Cleanup Trap & <10s Rollback Drill
# ---------------------------------------------------------------------------
def test_p6_run_e4_e5_smoke_only_and_rollback_drill(tmp_path: Path) -> None:
    script = SWARM_ROCKET_ROOT / "scripts" / "run_e4_e5.sh"
    assert script.exists()
    assert os.access(script, os.X_OK), "scripts/run_e4_e5.sh must be executable"

    out_dir = tmp_path / "run_e4_e5_out"
    proc = subprocess.run(
        ["bash", str(script), "--smoke-only", "--out", str(out_dir), "--workers", "4"],
        cwd=str(SWARM_ROCKET_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    # Outputs exist and checksums verify cleanly
    scoreboard = out_dir / "scoreboard.md"
    results_sha = out_dir / "RESULTS.sha256"
    episodes = out_dir / "episodes.jsonl"
    holdout_episodes = out_dir / "holdout_smoke" / "episodes.jsonl"
    assert scoreboard.exists()
    assert results_sha.exists()
    assert episodes.exists()
    assert holdout_episodes.exists()

    sb_text = scoreboard.read_text(encoding="utf-8")
    assert "warm_p95_ms" in sb_text
    assert "nan" not in sb_text.lower()
    for vid in FIVE_VARIANTS:
        assert vid in sb_text

    sha_check = subprocess.run(
        ["sha256sum", "-c", "RESULTS.sha256"],
        cwd=str(out_dir),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert sha_check.returncode == 0, sha_check.stderr

    # /tmp/holdout_ro must be cleaned up via EXIT trap
    assert not Path("/tmp/holdout_ro").exists()

    # Verify holdout smoke episodes all succeeded with 0 duplicate commits
    h_rows = [json.loads(line) for line in holdout_episodes.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(h_rows) > 0
    assert all(r["status"] == "OK" and r["duplicate_effects"] == 0 for r in h_rows)

    # Explicit <10s rollback drill check
    env = dict(os.environ)
    env.update(
        {
            "PLANNER_MODE": "fsm_only",
            "SWARM_MODE": "single-async",
            "ADVISOR_ENABLED": "false",
        }
    )
    t0 = time.monotonic()
    rb = subprocess.run(
        ["bash", str(SWARM_ROCKET_ROOT / "scripts" / "rollback.sh"), "--verify-only"],
        cwd=str(SWARM_ROCKET_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    elapsed = time.monotonic() - t0
    assert rb.returncode == 0, rb.stderr
    assert elapsed < 10.0, f"Rollback drill exceeded 10s: {elapsed:.2f}s"


def _init_temp_git_repo(repo_dir: Path, tag_freeze: bool = False, dirty: bool = False) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "t@example.com"], check=True, capture_output=True)
    (repo_dir / "README.md").write_text("clean\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "init"], check=True, capture_output=True)
    if tag_freeze:
        subprocess.run(["git", "-C", str(repo_dir), "tag", "freeze-eval-v1"], check=True, capture_output=True)
    if dirty:
        (repo_dir / "README.md").write_text("dirty\n", encoding="utf-8")


def test_p6_strict_e5_enforces_clean_git_and_freeze_tag_and_cleans_up(tmp_path: Path) -> None:
    script = SWARM_ROCKET_ROOT / "scripts" / "run_e4_e5.sh"

    # 1. Pre-flight must reject dirty repo (even if freeze-eval-v1 tag exists) without unsealing holdout
    dirty_repo = tmp_path / "dirty_repo"
    _init_temp_git_repo(dirty_repo, tag_freeze=True, dirty=True)
    dirty_out = tmp_path / "dirty_out"
    p_dirty = subprocess.run(
        ["bash", str(script), "--repo-dir", str(dirty_repo), "--suites", "e5_ensemble", "--out", str(dirty_out)],
        cwd=str(SWARM_ROCKET_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p_dirty.returncode != 0
    assert "dirty" in p_dirty.stderr.lower()
    assert not Path("/tmp/holdout_ro").exists()

    # 2. Pre-flight must reject clean repo missing freeze-eval-v1 tag without unsealing holdout
    untagged_repo = tmp_path / "untagged_repo"
    _init_temp_git_repo(untagged_repo, tag_freeze=False, dirty=False)
    untagged_out = tmp_path / "untagged_out"
    p_untagged = subprocess.run(
        ["bash", str(script), "--repo-dir", str(untagged_repo), "--suites", "e5_ensemble", "--out", str(untagged_out)],
        cwd=str(SWARM_ROCKET_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert p_untagged.returncode != 0
    assert "freeze-eval-v1" in p_untagged.stderr
    assert not Path("/tmp/holdout_ro").exists()

    # 3. Clean + tagged strict E5 execution on SWARM_ROCKET_ROOT (targeted --suites e5_ensemble)
    strict_out = tmp_path / "strict_e5_out"
    has_tag = (
        subprocess.run(
            ["git", "-C", str(SWARM_ROCKET_ROOT), "rev-parse", "--verify", "freeze-eval-v1^{commit}"],
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )
    is_clean = (
        subprocess.run(
            ["git", "-C", str(SWARM_ROCKET_ROOT), "status", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == ""
    )
    proc = subprocess.run(
        ["bash", str(script), "--suites", "e5_ensemble", "--out", str(strict_out), "--workers", "4"],
        cwd=str(SWARM_ROCKET_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if is_clean and has_tag:
        assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        assert (strict_out / "RESULTS.sha256").exists()
        assert (strict_out / "scoreboard.md").exists()
        assert (strict_out / "e5_ensemble" / "episodes.jsonl").exists()
        sb_text = (strict_out / "scoreboard.md").read_text(encoding="utf-8")
        assert "warm_p95_ms" in sb_text
        assert "nan" not in sb_text.lower()
        sha_check = subprocess.run(
            ["sha256sum", "-c", "RESULTS.sha256"],
            cwd=str(strict_out),
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert sha_check.returncode == 0, sha_check.stderr
    else:
        assert proc.returncode != 0
    assert not Path("/tmp/holdout_ro").exists()


# ---------------------------------------------------------------------------
# 3. Fix B9: Zero Hidden Suite or Unsealed Holdout Fixtures Inside Git Repos
# ---------------------------------------------------------------------------
def test_p6_b9_no_tests_hidden_or_holdout_in_git_repos() -> None:
    forbidden_names = {
        "tests_hidden",
        "test_hidden_suite.py",
        "holdout_specs.json",
        "holdout_sealed.tar.gz.enc",
        "holdout_sealed.tar.gz.age",
        "S5_HIDDEN_BREAKDOWN.json",
        "S6_HIDDEN_REV_CONFLICT.json",
        "S7_HIDDEN_ACK_IFACE.json",
        "S8_HIDDEN_RESERVE_ONLY.json",
    }

    for repo_root in (SWARM_ROCKET_ROOT, SWARM_LAB_ROOT):
        assert not (repo_root / "tests_hidden").exists()
        for p in repo_root.rglob("*"):
            if ".git" in p.parts or ".venv" in p.parts or "runs" in p.parts:
                continue
            assert p.name not in forbidden_names, f"B9 violation: {p} found inside {repo_root}"

        ls_files = subprocess.run(
            ["git", "-C", str(repo_root), "ls-files"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.splitlines()
        for rel in ls_files:
            parts = set(Path(rel).parts)
            assert not (parts & forbidden_names), f"B9 violation in git ls-files of {repo_root}: {rel}"

    # Sealed directory outside both repos must exist and pass external hidden discovery
    hidden_suite = SWARM_SEALED_ROOT / "tests_hidden" / "test_hidden_suite.py"
    assert hidden_suite.exists()
    env = dict(os.environ)
    env["SWARM_LAB_DIR"] = str(SWARM_LAB_ROOT)
    env["PYTHONPATH"] = str(SWARM_LAB_ROOT / "src")
    hid_run = subprocess.run(
        [
            "python3",
            "-m",
            "unittest",
            "discover",
            "-s",
            str(SWARM_SEALED_ROOT / "tests_hidden"),
            "-t",
            str(SWARM_SEALED_ROOT / "tests_hidden"),
            "-v",
        ],
        cwd=str(SWARM_LAB_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert hid_run.returncode == 0, f"{hid_run.stdout}\n{hid_run.stderr}"


# ---------------------------------------------------------------------------
# 4. Fix B10: run_e4_bench.sh Zero eval, Quoting/Multiline/$, Flow B Git, [min, max]
# ---------------------------------------------------------------------------
def test_p6_b10_run_e4_bench_zero_eval_quoting_flow_b_and_ranges(tmp_path: Path) -> None:
    bench_script = SWARM_LAB_ROOT / "scripts" / "run_e4_bench.sh"
    assert bench_script.exists()
    content = bench_script.read_text(encoding="utf-8")

    # Zero `eval` command invocation anywhere in run_e4_bench.sh (ignoring comments and `-eval-` path segment)
    non_comment_lines = [ln for ln in content.splitlines() if not ln.lstrip().startswith("#")]
    code_body = "\n".join(non_comment_lines)
    assert re.search(r"(?<![-/])\beval\b(?![-/])", code_body) is None, (
        "B10 violation: found eval in run_e4_bench.sh"
    )

    # Flow B allowedTools must include git status and git diff
    assert "Bash(git status*)" in content
    assert "Bash(git diff*)" in content

    # Run dry-run on an isolated copy of swarm-rocket-lab with nasty quotes, newlines, and $VAR
    lab_copy = tmp_path / "lab_copy"
    shutil.copytree(SWARM_LAB_ROOT, lab_copy)

    tricky_prompt = (
        'Fix "Caso A" & \'single quotes\'\n'
        "Preserve $HOME and ${PATH} literally\n"
        'JSON: {"key": "val", "arr": [1, 2]}'
    )
    proc = subprocess.run(
        [
            "bash",
            str(lab_copy / "scripts" / "run_e4_bench.sh"),
            "--dry-run",
            "--lab-dir",
            str(lab_copy),
            "--hidden-dir",
            str(SWARM_SEALED_ROOT / "tests_hidden"),
            "--flows",
            "manual,A,B,C",
            "--cases",
            "A",
            "--repeats",
            "1",
            "--test-prompt",
            tricky_prompt,
        ],
        cwd=str(lab_copy),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"

    traces = lab_copy / "traces"
    for flow in ("A", "B", "C"):
        agent_json = json.loads((traces / f"{flow}_A_r1_agent.json").read_text(encoding="utf-8"))
        assert agent_json["denied_actions"] == []
        assert tricky_prompt in agent_json["argv"]

    flow_b_json = json.loads((traces / "B_A_r1_agent.json").read_text(encoding="utf-8"))
    allowed_arg = next(a for a in flow_b_json["argv"] if "Bash(git status*)" in a)
    assert "Bash(git diff*)" in allowed_arg

    summary_md = (traces / "e4_summary.md").read_text(encoding="utf-8")
    assert "Elapsed ms [min, max]" in summary_md
    assert re.search(r"\[\d+,\s*\d+\]", summary_md) is not None


# ---------------------------------------------------------------------------
# 5. rhi_sim Isolation Check
# ---------------------------------------------------------------------------
def test_p6_rhi_sim_isolation() -> None:
    rhi_pyproject = RHI_SIM_ROOT / "pyproject.toml"
    swarm_pyproject = SWARM_ROCKET_ROOT / "pyproject.toml"
    assert rhi_pyproject.exists()
    assert swarm_pyproject.exists()

    rhi_text = rhi_pyproject.read_text(encoding="utf-8")
    swarm_text = swarm_pyproject.read_text(encoding="utf-8")
    assert 'name = "rhi_sim"' in rhi_text
    assert 'name = "swarm-rocket"' in swarm_text

    # Separate git top-level root
    git_top = subprocess.run(
        ["git", "-C", str(SWARM_ROCKET_ROOT), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert Path(git_top).resolve() == SWARM_ROCKET_ROOT.resolve()

    # Zero references to rhi_sim in swarm-rocket/src
    for py_file in (SWARM_ROCKET_ROOT / "src").rglob("*.py"):
        text = py_file.read_text(encoding="utf-8")
        assert "rhi_sim" not in text, f"Unexpected rhi_sim reference in {py_file}"
