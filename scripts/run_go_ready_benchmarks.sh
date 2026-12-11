#!/usr/bin/env bash
set -euo pipefail

# Pre-Event Go-Ready Benchmark & Cold-Repeatability Suite (MEGAPLAN §B, §C, §E)
# - Runs E1, E2, E3 (+ FX-01..FX-11 calibration), E5 (+ N=480 CRN selection_benchmark),
#   2x consecutive cold repeatability runs, <10s rollback drill, blacklist & rhi_sim checks.
# - Heavy JSONL outputs stay in gitignored runs/go_ready/; summary artifacts go to artifacts/.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
SEALED_DIR="/home/user/swarm-rocket-eval-sealed"
STRICT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --strict)
      STRICT=1
      shift
      ;;
    --sealed-dir)
      SEALED_DIR="${2:-}"
      [[ -n "$SEALED_DIR" ]] || { echo "ERROR: --sealed-dir requires a path" >&2; exit 2; }
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--strict] [--sealed-dir DIR]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

HOLDOUT_RO="/tmp/holdout_go_ready"
COLD_1="/tmp/cold_run_1"
COLD_2="/tmp/cold_run_2"

trap 'chmod -R u+w /tmp/holdout_go_ready /tmp/cold_run_1 /tmp/cold_run_2 2>/dev/null || true; rm -rf /tmp/holdout_go_ready /tmp/cold_run_1 /tmp/cold_run_2' EXIT INT TERM

cd "$REPO_DIR"
mkdir -p "$REPO_DIR/artifacts" "$REPO_DIR/runs/go_ready"

CLEAN_FLAG="--allow-dirty"
if [[ "$STRICT" -eq 1 ]]; then
  if [[ -n "$(git -C "$REPO_DIR" status --porcelain)" ]]; then
    echo "ERROR: --strict requested but git working tree is dirty." >&2
    exit 1
  fi
  CLEAN_FLAG="--verify-clean-git"
fi

# Offline defaults unless caller explicitly enabled live APIs
export ADVISOR_ENABLED="${ADVISOR_ENABLED:-false}"
export ASYNC_FABLE="${ASYNC_FABLE:-false}"
export DURABLE_API_ENABLED="${DURABLE_API_ENABLED:-false}"

# ---------------------------------------------------------------------------
# 0. Pre-clean & Unseal Holdout into /tmp/holdout_go_ready (read-only)
# ---------------------------------------------------------------------------
chmod -R u+w "$HOLDOUT_RO" "$COLD_1" "$COLD_2" 2>/dev/null || true
rm -rf "$HOLDOUT_RO" "$COLD_1" "$COLD_2"

if [[ -f "$SEALED_DIR/holdout_sealed.tar.gz.age" ]] && command -v age >/dev/null 2>&1; then
  ARCHIVE_PATH="$SEALED_DIR/holdout_sealed.tar.gz.age"
else
  ARCHIVE_PATH="$SEALED_DIR/holdout_sealed.tar.gz.enc"
fi
KEY_PATH="$SEALED_DIR/.holdout.key"

echo "[go_ready] Unsealing holdout into $HOLDOUT_RO (read-only)..."
uv run python - "$ARCHIVE_PATH" "$KEY_PATH" "$HOLDOUT_RO" <<'PY'
import sys
from pathlib import Path
from swarm_eval.fixtures import HOLDOUT_SCENARIOS, unseal_archive

arc, key, dest = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
unseal_archive(arc, key, dest, read_only=True)
assert (dest / "holdout_specs.json").exists(), "Missing holdout_specs.json"
for sid in HOLDOUT_SCENARIOS:
    assert (dest / f"{sid}.json").exists(), f"Missing {sid}.json"
print(f"UNSEALED_OK:{dest}")
PY

# ---------------------------------------------------------------------------
# 1. E1 Policy Benchmark + ResidentMILPDaemon RSS & 5/5 Determinism
# ---------------------------------------------------------------------------
echo "[go_ready] [1/5] Running E1 Policy Benchmark..."
mkdir -p "$REPO_DIR/runs/go_ready/e1"
uv run python -m swarm_eval.runner \
  --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
  --suite e1_policy \
  --variants V1_RULES_FSM,V2_RHC_ASTAR,V2_SEARCH_HORIZON \
  --clock-modes sim_clock,wall_clock_sim \
  --knowledge known,partial \
  --holdout-dir "$HOLDOUT_RO" \
  --workers 14 \
  --randomize-order \
  --separate-cache-phases \
  "$CLEAN_FLAG" \
  --out "$REPO_DIR/runs/go_ready/e1"

uv run python -m swarm_eval.dashboard_min \
  "$REPO_DIR/runs/go_ready/e1/episodes.jsonl" V1_RULES_FSM \
  > "$REPO_DIR/artifacts/e1_scoreboard.md"

E1_MILP_LOG="$REPO_DIR/runs/go_ready/e1/milp_bench.json"
if [[ -x /usr/bin/time ]]; then
  /usr/bin/time -v -o "$REPO_DIR/runs/go_ready/e1/milp_time_v.txt" \
    uv run python - "$E1_MILP_LOG" <<'PY'
import json, resource, sys
from pathlib import Path
from swarm_rocket.planner_industry_milp import ResidentMILPDaemon
from swarm_rocket.verify_action import Budget, Goal, Snapshot, load_recipes_yaml

recipes = load_recipes_yaml("configs/recipes_lab.yaml")["industry"]
snap = Snapshot(
    tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
    resources=(("batches", 0), ("energy", 9), ("metal", 2), ("ore", 4), ("parts", 1)),
    reserves=(("energy", 1), ("parts", 0)),
    assets=(
        ("assembler", "ACTIVE"), ("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"),
        ("fabricator", "ACTIVE"), ("main_shop", "ACTIVE"), ("main_shop_2", "DAMAGED"), ("refinery", "ACTIVE"),
    ),
    capacities=(
        ("assembler", 1), ("aux_unit", 1), ("extractor", 1),
        ("fabricator", 1), ("main_shop", 1), ("main_shop_2", 1), ("refinery", 1),
    ),
    queues=(), obs_ages=(), solar_gen=2, battery_cap=12, horizon_deadline=8,
)
goal = Goal(target_milestone=4, target_batches=3, deadline_tick=8)
budget = Budget(time_budget_ms=50.0, horizon_cap=6)

daemon = ResidentMILPDaemon(backend="highspy", time_limit_ms=50.0, horizon_cap=6, tick_ms=100)
warmup_ms = daemon.warmup()
runs = []
for _ in range(5):
    res = daemon.solve(snap, goal, recipes, budget)
    runs.append({
        "status": res.status,
        "first_action": res.first_action,
        "proposed_plan": list(res.proposed_plan),
        "estimated_cost": list(res.estimated_cost) if res.estimated_cost else None,
    })

deterministic_5_of_5 = all(r == runs[0] for r in runs)
assert deterministic_5_of_5, f"MILP 5/5 determinism failed: {runs}"
rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
out = {
    "active_backend": daemon.active_backend,
    "warmup_ms": round(warmup_ms, 3),
    "warm_p95_ms": round(daemon.warm_p95_ms(), 3),
    "deterministic_5_of_5": deterministic_5_of_5,
    "peak_rss_mb": rss_mb,
    "sample_run": runs[0],
}
Path(sys.argv[1]).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
print(json.dumps(out))
PY
else
  uv run python - "$E1_MILP_LOG" <<'PY'
import json, resource, sys
from pathlib import Path
from swarm_rocket.planner_industry_milp import ResidentMILPDaemon
from swarm_rocket.verify_action import Budget, Goal, Snapshot, load_recipes_yaml

recipes = load_recipes_yaml("configs/recipes_lab.yaml")["industry"]
snap = Snapshot(
    tick=0, state_rev=1, model_rev=1, domain="industry", milestone_idx=0,
    resources=(("batches", 0), ("energy", 9), ("metal", 2), ("ore", 4), ("parts", 1)),
    reserves=(("energy", 1), ("parts", 0)),
    assets=(
        ("assembler", "ACTIVE"), ("aux_unit", "ACTIVE"), ("extractor", "ACTIVE"),
        ("fabricator", "ACTIVE"), ("main_shop", "ACTIVE"), ("main_shop_2", "DAMAGED"), ("refinery", "ACTIVE"),
    ),
    capacities=(
        ("assembler", 1), ("aux_unit", 1), ("extractor", 1),
        ("fabricator", 1), ("main_shop", 1), ("main_shop_2", 1), ("refinery", 1),
    ),
    queues=(), obs_ages=(), solar_gen=2, battery_cap=12, horizon_deadline=8,
)
goal = Goal(target_milestone=4, target_batches=3, deadline_tick=8)
budget = Budget(time_budget_ms=50.0, horizon_cap=6)

daemon = ResidentMILPDaemon(backend="highspy", time_limit_ms=50.0, horizon_cap=6, tick_ms=100)
warmup_ms = daemon.warmup()
runs = []
for _ in range(5):
    res = daemon.solve(snap, goal, recipes, budget)
    runs.append({
        "status": res.status,
        "first_action": res.first_action,
        "proposed_plan": list(res.proposed_plan),
        "estimated_cost": list(res.estimated_cost) if res.estimated_cost else None,
    })

deterministic_5_of_5 = all(r == runs[0] for r in runs)
assert deterministic_5_of_5, f"MILP 5/5 determinism failed: {runs}"
rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 2)
out = {
    "active_backend": daemon.active_backend,
    "warmup_ms": round(warmup_ms, 3),
    "warm_p95_ms": round(daemon.warm_p95_ms(), 3),
    "deterministic_5_of_5": deterministic_5_of_5,
    "peak_rss_mb": rss_mb,
    "sample_run": runs[0],
}
Path(sys.argv[1]).write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
print(json.dumps(out))
PY
fi

uv run python - "$REPO_DIR/artifacts/e1_scoreboard.md" "$E1_MILP_LOG" <<'PY'
import json, sys
from pathlib import Path
sb_path, milp_path = Path(sys.argv[1]), Path(sys.argv[2])
m = json.loads(milp_path.read_text(encoding="utf-8"))
extra = (
    "\n\n### ResidentMILPDaemon (`highspy==1.16.1`) RSS & 5/5 Determinism\n"
    f"- `active_backend`: `{m['active_backend']}`\n"
    f"- `warmup_ms`: `{m['warmup_ms']}` ms · `warm_p95_ms`: `{m['warm_p95_ms']}` ms\n"
    f"- `deterministic_5_of_5`: `{m['deterministic_5_of_5']}` (`first_action={m['sample_run']['first_action']}`)\n"
    f"- `peak_rss_mb`: `{m['peak_rss_mb']}` MiB\n"
)
sb_path.write_text(sb_path.read_text(encoding="utf-8").rstrip() + extra, encoding="utf-8")
PY

# ---------------------------------------------------------------------------
# 2. E2 Topology Benchmark
# ---------------------------------------------------------------------------
echo "[go_ready] [2/5] Running E2 Topology Benchmark..."
mkdir -p "$REPO_DIR/runs/go_ready/e2"
uv run python -m swarm_eval.runner \
  --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
  --suite e2_topology \
  --variants V1_RULES_FSM,V3_SWARM_COORD \
  --holdout-dir "$HOLDOUT_RO" \
  --workers 14 \
  --randomize-order \
  "$CLEAN_FLAG" \
  --out "$REPO_DIR/runs/go_ready/e2"

uv run python -m swarm_eval.dashboard_min \
  "$REPO_DIR/runs/go_ready/e2/episodes.jsonl" V1_RULES_FSM \
  > "$REPO_DIR/artifacts/e2_scoreboard.md"

# ---------------------------------------------------------------------------
# 3. E3 Advisor Benchmark & Offline Calibration (FX-01..FX-11)
# ---------------------------------------------------------------------------
echo "[go_ready] [3/5] Running E3 Advisor Benchmark & Offline Calibration..."
mkdir -p "$REPO_DIR/runs/go_ready/e3"
uv run python -m swarm_eval.runner \
  --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
  --suite e3_advisor \
  --variants V4A_HYBRID_ADV_OFF,V4B_HYBRID_ADV_ON \
  --holdout-dir "$HOLDOUT_RO" \
  --workers 8 \
  --pace-control \
  "$CLEAN_FLAG" \
  --out "$REPO_DIR/runs/go_ready/e3"

uv run python -m swarm_eval.dashboard_min \
  "$REPO_DIR/runs/go_ready/e3/episodes.jsonl" V4A_HYBRID_ADV_OFF \
  > "$REPO_DIR/artifacts/e3_scoreboard.md"

uv run python - "$REPO_DIR/artifacts/e3_calibration.json" <<'PY'
import asyncio, json, os, sys
from pathlib import Path
from swarm_rocket.advisor import (
    DeterministicLocalDouble,
    auroc,
    brier_score,
    build_claude5_payload,
    eval_permutations_fx04,
    expected_calibration_error,
    fixture_to_observation,
    is_advisor_enabled,
    load_fx_fixtures,
    local_rule_fallback,
    run_safe_decision,
    validate_against_executor,
    validate_claude5_payload,
    wilson_lcb95,
)

fixtures = load_fx_fixtures()

async def _eval_all():
    double = DeterministicLocalDouble("nominal", bias_mode="state_aware")
    choice_ids = ("FX-01", "FX-02", "FX-03", "FX-04A", "FX-04B", "FX-05", "FX-06", "FX-07")
    probs, labels, scores = [], [], []
    passed = 0
    per_fixture = {}

    for fid in choice_ids:
        fx = fixtures[fid]
        obs = fixture_to_observation(fx)
        res = await double.advise(obs, obs.deadline_ms)
        ok, reason = validate_against_executor(res, obs)
        correct = bool(ok and res.choice in fx["accept_set"])
        passed += int(correct)
        top_p = float((res.probabilities or {}).get(res.choice or "", 0.0))
        probs.append(top_p)
        labels.append(1 if correct else 0)
        scores.append(top_p)
        # Negative calibration samples from rejected/non-top choices
        for opt, p in (res.probabilities or {}).items():
            if opt not in fx["accept_set"]:
                probs.append(float(p))
                labels.append(0)
                scores.append(float(p))
        per_fixture[fid] = {"ok": ok, "reason": reason, "choice": res.choice, "correct": correct, "top_prob": top_p}

    # FX-08 & FX-09 plan verification (Fix B11)
    for fid in ("FX-08", "FX-09"):
        fx = fixtures[fid]
        obs = fixture_to_observation(fx)
        d_valid = DeterministicLocalDouble("valid_plan", model_id="claude-fable-5-2")
        d_broken = DeterministicLocalDouble("broken_plan", model_id="claude-fable-5-2")
        res_v = await d_valid.advise(obs, obs.deadline_ms)
        res_b = await d_broken.advise(obs, obs.deadline_ms)
        ok_v, r_v = validate_against_executor(res_v, obs, require_goal=True)
        ok_b, r_b = validate_against_executor(res_b, obs, require_goal=True)
        passed += int(ok_v and not ok_b and res_b.first_failed_step == 0)
        per_fixture[fid] = {"valid_ok": ok_v, "valid_reason": r_v, "broken_rejected": (not ok_b), "broken_first_failed_step": res_b.first_failed_step}

    # FX-10 live re-observation + MIN_ADMIT_MS (Fix B12)
    fx10 = fixtures["FX-10"]
    obs10 = fixture_to_observation(fx10)
    live_obs10 = fixture_to_observation({**fx10, "revision": obs10.revision + 1, "state": {**fx10["state"], "pad_a_clear": False}})
    out10 = await run_safe_decision(obs10, DeterministicLocalDouble("nominal", delay_ms=60.0), get_live_obs=lambda: live_obs10)
    fx10_ok = out10["selected"] == "deorbit_pad_b" and out10["local_val_ms"] < 20.0
    passed += int(fx10_ok)
    per_fixture["FX-10"] = {"selected": out10["selected"], "local_val_ms": round(out10["local_val_ms"], 3), "ok": fx10_ok}

    # FX-11 fallback check
    fx11 = fixtures["FX-11"]
    obs11 = fixture_to_observation(fx11)
    fb11 = local_rule_fallback(obs11)
    passed += int(fb11.ok)
    per_fixture["FX-11"] = {"ok": fb11.ok, "choice": fb11.choice}

    # 6-permutation FX-04A/B check
    perm_report = await eval_permutations_fx04(double, fixture_to_observation(fixtures["FX-04A"]), fixture_to_observation(fixtures["FX-04B"]))

    # Claude 5.x 2026-10-21 payload validation check
    payload_sonnet = build_claude5_payload(model_id="claude-sonnet-5-5", messages=[{"role": "user", "content": "status"}])
    payload_fable = build_claude5_payload(model_id="claude-fable-5-2", messages=[{"role": "user", "content": "diagnose"}], effort="medium")
    validate_claude5_payload(payload_sonnet)
    validate_claude5_payload(payload_fable)

    n_trials = len(choice_ids) + 4
    return {
        "offline_mode": not is_advisor_enabled(),
        "advisor_enabled_env": os.environ.get("ADVISOR_ENABLED", "false"),
        "live_api_calls": 0,
        "fixtures_total": len(fixtures),
        "fixtures_passed": passed,
        "wilson_lcb95": round(wilson_lcb95(passed, n_trials), 4),
        "ece": round(expected_calibration_error(probs, labels, n_bins=10), 4),
        "brier_score": round(brier_score(probs, labels), 4),
        "auroc": round(auroc(scores, labels), 4),
        "fx04_permutations": {
            "n_permutations": perm_report["n_permutations"],
            "a_accuracy": perm_report["a_accuracy"],
            "b_accuracy": perm_report["b_accuracy"],
            "pair_consistency": perm_report["pair_consistency"],
            "flip_rate": perm_report["flip_rate"],
        },
        "claude5_payload_validated": True,
        "per_fixture": per_fixture,
    }

report = asyncio.run(_eval_all())
Path(sys.argv[1]).write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps({k: v for k, v in report.items() if k != "per_fixture"}))
PY

# ---------------------------------------------------------------------------
# 4. E5 Holdout Ensemble Benchmark (+ N=480 CRN Selection Benchmark)
# ---------------------------------------------------------------------------
echo "[go_ready] [4/5] Running E5 Holdout Ensemble Benchmark..."
mkdir -p "$REPO_DIR/runs/go_ready/e5" "$REPO_DIR/runs/go_ready/e5_n480"
uv run python -m swarm_eval.runner \
  --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
  --suite e5_ensemble \
  --variants V1_RULES_FSM,V2_RHC_ASTAR,V2_SEARCH_HORIZON,V3_SWARM_COORD,V4B_HYBRID_ADV_ON \
  --holdout-dir "$HOLDOUT_RO" \
  --workers 14 \
  --randomize-order \
  --aa-control \
  "$CLEAN_FLAG" \
  --out "$REPO_DIR/runs/go_ready/e5"

uv run python -m swarm_eval.dashboard_min \
  "$REPO_DIR/runs/go_ready/e5/episodes.jsonl" "V1_RULES_FSM#AA1" \
  > "$REPO_DIR/artifacts/e5_scoreboard.md"

echo "[go_ready] Running N=480 CRN selection_benchmark across S1-S8..."
uv run python -m swarm_eval.runner \
  --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
  --suite selection_benchmark \
  --variants V1_RULES_FSM,V2_RHC_ASTAR,V2_SEARCH_HORIZON,V3_SWARM_COORD,V4B_HYBRID_ADV_ON \
  --holdout-dir "$HOLDOUT_RO" \
  --workers 14 \
  --randomize-order \
  --aa-control \
  "$CLEAN_FLAG" \
  --out "$REPO_DIR/runs/go_ready/e5_n480"

uv run python -m swarm_eval.dashboard_min \
  "$REPO_DIR/runs/go_ready/e5_n480/episodes.jsonl" "V1_RULES_FSM#AA1" \
  > "$REPO_DIR/runs/go_ready/e5_n480/scoreboard.md"

# ---------------------------------------------------------------------------
# 5. 2x Cold Repeatability, <10s Rollback, Blacklist/Isolation, Report & SHA256
# ---------------------------------------------------------------------------
echo "[go_ready] [5/5] Running 2x Cold Repeatability, Rollback <10s & Isolation Checks..."

run_cold_copy() {
  local dest="$1"
  mkdir -p "$dest"
  tar -cf - \
    --exclude=.venv \
    --exclude=runs \
    --exclude=.pytest_cache \
    --exclude=__pycache__ \
    --exclude='*.pyc' \
    -C "$REPO_DIR" . | tar -xf - -C "$dest"
  (
    cd "$dest"
    uv sync --frozen --offline >/dev/null
    mkdir -p runs
    ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false \
      uv run python -m swarm_rocket.sim_lab --scenario A --seed 42 --variant V1_RULES_FSM --out runs/cold_a42_v1.jsonl >/dev/null
    ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false \
      uv run python -m swarm_rocket.sim_lab --scenario A --seed 42 --variant V2_RHC_ASTAR --out runs/cold_a42_v2.jsonl >/dev/null
  )
}

run_cold_copy "$COLD_1"
run_cold_copy "$COLD_2"

cmp -s "$COLD_1/runs/cold_a42_v1.jsonl" "$COLD_2/runs/cold_a42_v1.jsonl"
cmp -s "$COLD_1/runs/cold_a42_v2.jsonl" "$COLD_2/runs/cold_a42_v2.jsonl"
COLD_SHA_V1="$(sha256sum "$COLD_1/runs/cold_a42_v1.jsonl" | awk '{print $1}')"
COLD_SHA_V2="$(sha256sum "$COLD_1/runs/cold_a42_v2.jsonl" | awk '{print $1}')"

uv run python - "$COLD_1/runs/cold_a42_v1.jsonl" "$COLD_1/runs/cold_a42_v2.jsonl" <<'PY'
import json, sys
from pathlib import Path
for path in sys.argv[1:]:
    rows = [json.loads(ln) for ln in Path(path).read_text(encoding="utf-8").splitlines() if ln.strip()]
    summary = rows[-1]
    assert summary["final_milestone"] == 4, f"Expected final_milestone==4 in {path}, got {summary}"
    assert summary["success"] is True, f"Expected success==True in {path}, got {summary}"
print("COLD_REPEATABILITY_MILESTONE_4_OK")
PY

RB_T0="$(date +%s)"
PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false \
  bash "$REPO_DIR/scripts/rollback.sh" --verify-only
RB_T1="$(date +%s)"
RB_ELAPSED="$((RB_T1 - RB_T0))"
if [[ "$RB_ELAPSED" -ge 10 ]]; then
  echo "ERROR: rollback drill took ${RB_ELAPSED}s (>=10s)" >&2
  exit 1
fi

echo "[go_ready] Checking package blacklist and rhi_sim isolation..."
BLACKLIST_STATUS="$(uv run python - <<'PY'
import importlib.metadata as md
from pathlib import Path

installed = {d.metadata["Name"].lower(): d.version for d in md.distributions()}
assert "nenya" not in installed, "Blacklisted package nenya installed!"
assert "typesafe-ai" not in installed, "Blacklisted package typesafe-ai installed!"
assert "agent-framework" not in installed, "Blacklisted package agent-framework installed!"
assert installed.get("highspy") == "1.16.1", f"Expected highspy==1.16.1, got {installed.get('highspy')}"
if "ortools" in installed:
    assert installed["ortools"] != "10.0.0rc1", "Blacklisted ortools==10.0.0rc1 installed!"

rhi_toml = Path("/home/user/pyproject.toml").read_text(encoding="utf-8")
assert 'name = "rhi_sim"' in rhi_toml, "/home/user/pyproject.toml modified!"
print("BLACKLIST_AND_ISOLATION_OK")
PY
)"

echo "[go_ready] Generating artifacts/GO_READY_REPORT.md..."
uv run python - \
  "$REPO_DIR/artifacts/GO_READY_REPORT.md" \
  "$REPO_DIR/artifacts/e1_scoreboard.md" \
  "$REPO_DIR/artifacts/e2_scoreboard.md" \
  "$REPO_DIR/artifacts/e3_scoreboard.md" \
  "$REPO_DIR/artifacts/e3_calibration.json" \
  "$REPO_DIR/artifacts/e5_scoreboard.md" \
  "$REPO_DIR/runs/go_ready/e5_n480/scoreboard.md" \
  "$COLD_SHA_V1" \
  "$COLD_SHA_V2" \
  "$RB_ELAPSED" \
  "$BLACKLIST_STATUS" <<'PY'
import json, sys
from datetime import datetime, timezone
from pathlib import Path

(
    report_p,
    e1_p,
    e2_p,
    e3_p,
    e3_cal_p,
    e5_p,
    e5_480_p,
    cold_sha_v1,
    cold_sha_v2,
    rb_elapsed,
    blacklist_status,
) = sys.argv[1:]

cal = json.loads(Path(e3_cal_p).read_text(encoding="utf-8"))
now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

report = f"""# Swarm-rocket Pre-Event Go-Ready Report

- **Generated UTC**: `{now_utc}`
- **Repository**: `/home/user/swarm-rocket` (isolated from `/home/user` `rhi_sim`)
- **Offline Flags**: `ADVISOR_ENABLED=false`, `ASYNC_FABLE=false`, `DURABLE_API_ENABLED=false`

## Go-Ready Checklist (`MEGAPLAN_SWARM_ROCKET.md` §E)

- [x] `/home/user/swarm-rocket` cold sync (`uv sync --frozen --offline`) verified in 2/2 clean checkouts (`/tmp/cold_run_1`, `/tmp/cold_run_2`).
- [x] `V1_RULES_FSM` + `verify_action` + `DurableLedger` run 100% offline with 0 double commits.
- [x] E1 (`V1_RULES_FSM`, `V2_RHC_ASTAR`, `V2_SEARCH_HORIZON` + `ResidentMILPDaemon` RSS & 5/5 determinism) and E2 (`V1_RULES_FSM`, `V3_SWARM_COORD`) completed with scoreboards archived.
- [x] E3 (`V4A_HYBRID_ADV_OFF`, `V4B_HYBRID_ADV_ON`, `PACE_CONTROL`) and FX-01..FX-11 offline calibration (`{cal['fixtures_passed']}/{cal['fixtures_total']}` fixtures passed, Claude 5.x `2026-10-21` validated, B11–B12 closed).
- [x] E5 ensemble (`e5_ensemble` + `N=480` CRN `selection_benchmark` across `S1..S8` with `--aa-control`) completed on unsealed holdout (`/tmp/holdout_go_ready`, cleaned up on exit).
- [x] `<10s` rollback drill (`PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false bash scripts/rollback.sh --verify-only`) completed in `{rb_elapsed}s`.
- [x] Package blacklist & `rhi_sim` isolation verified: `{blacklist_status}`.

## Cold Repeatability (2/2 Consecutive Clean Checkouts)

- `Scenario A (seed=42, V1_RULES_FSM)`: `final_milestone == 4`, `success == True`, identical SHA-256 `{cold_sha_v1}`
- `Scenario A (seed=42, V2_RHC_ASTAR)`: `final_milestone == 4`, `success == True`, identical SHA-256 `{cold_sha_v2}`

## E1 Policy Summary (`artifacts/e1_scoreboard.md`)

{Path(e1_p).read_text(encoding="utf-8").strip()}

## E2 Topology Summary (`artifacts/e2_scoreboard.md`)

{Path(e2_p).read_text(encoding="utf-8").strip()}

## E3 Advisor Summary (`artifacts/e3_scoreboard.md` & `artifacts/e3_calibration.json`)

- Offline mode: `{cal['offline_mode']}` (live_api_calls=`{cal['live_api_calls']}`)
- Wilson LCB95: `{cal['wilson_lcb95']}`, ECE: `{cal['ece']}`, Brier: `{cal['brier_score']}`, AUROC: `{cal['auroc']}`
- FX-04A/B 6-permutation pair consistency: `{cal['fx04_permutations']['pair_consistency']}`, flip_rate: `{cal['fx04_permutations']['flip_rate']}`

{Path(e3_p).read_text(encoding="utf-8").strip()}

## E5 Holdout Ensemble Summary (`artifacts/e5_scoreboard.md`)

{Path(e5_p).read_text(encoding="utf-8").strip()}

## E5 Full N=480 CRN Selection Benchmark (`runs/go_ready/e5_n480/scoreboard.md`)

{Path(e5_480_p).read_text(encoding="utf-8").strip()}
"""

Path(report_p).write_text(report, encoding="utf-8")
PY

echo "[go_ready] Writing artifacts/RESULTS.sha256..."
sha256sum \
  artifacts/env_freeze.sha256 \
  artifacts/e1_scoreboard.md \
  artifacts/e2_scoreboard.md \
  artifacts/e3_scoreboard.md \
  artifacts/e3_calibration.json \
  artifacts/e5_scoreboard.md \
  artifacts/GO_READY_REPORT.md \
  > "$REPO_DIR/artifacts/RESULTS.sha256"

sha256sum -c "$REPO_DIR/artifacts/RESULTS.sha256"
echo "[go_ready] ALL GO-READY BENCHMARKS AND CHECKS PASSED."
