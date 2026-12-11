#!/usr/bin/env bash
set -euo pipefail

# P6-PartB: E4 Software Factory + Hidden Verification + E5 Blind Evaluation + Rollback Drill
# - Unseals holdout into /tmp/holdout_ro (read-only) with EXIT/INT/TERM trap + pre-cleanup
# - Supports --smoke-only (dev smoke with --allow-dirty) vs strict E5 (--verify-clean-git + freeze-eval-v1)
# - Supports --suites <csv> (default: e1_policy,e2_topology,e3_advisor,e5_ensemble)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LAB_DIR="/home/user/swarm-rocket-lab"
SEALED_DIR="/home/user/swarm-rocket-eval-sealed"
SMOKE_ONLY=0
WORKERS=4
OUT_DIR=""
SUITES_CSV="e1_policy,e2_topology,e3_advisor,e5_ensemble"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --smoke-only)
      SMOKE_ONLY=1
      shift
      ;;
    --out)
      OUT_DIR="${2:-}"
      [[ -n "$OUT_DIR" ]] || { echo "ERROR: --out requires a directory path" >&2; exit 2; }
      shift 2
      ;;
    --workers)
      WORKERS="${2:-4}"
      shift 2
      ;;
    --suites)
      SUITES_CSV="${2:-}"
      [[ -n "$SUITES_CSV" ]] || { echo "ERROR: --suites requires a CSV list" >&2; exit 2; }
      shift 2
      ;;
    --repo-dir)
      REPO_DIR="${2:-}"
      [[ -n "$REPO_DIR" ]] || { echo "ERROR: --repo-dir requires a directory path" >&2; exit 2; }
      shift 2
      ;;
    --lab-dir)
      LAB_DIR="${2:-}"
      [[ -n "$LAB_DIR" ]] || { echo "ERROR: --lab-dir requires a directory path" >&2; exit 2; }
      shift 2
      ;;
    --sealed-dir)
      SEALED_DIR="${2:-}"
      [[ -n "$SEALED_DIR" ]] || { echo "ERROR: --sealed-dir requires a directory path" >&2; exit 2; }
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--smoke-only] [--suites CSV] [--out DIR] [--workers N] [--repo-dir DIR] [--lab-dir DIR] [--sealed-dir DIR]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if [[ -z "$OUT_DIR" ]]; then
  if [[ "$SMOKE_ONLY" -eq 1 ]]; then
    OUT_DIR="$REPO_DIR/runs/e4_e5_smoke"
  else
    OUT_DIR="$REPO_DIR/runs/e4_e5_strict"
  fi
fi

HOLDOUT_RO="/tmp/holdout_ro"
trap 'chmod -R u+w /tmp/holdout_ro 2>/dev/null || true; rm -rf /tmp/holdout_ro' EXIT INT TERM

cd "$REPO_DIR"
mkdir -p "$OUT_DIR"

export ADVISOR_ENABLED="${ADVISOR_ENABLED:-false}"
export ASYNC_FABLE="${ASYNC_FABLE:-false}"
export DURABLE_API_ENABLED="${DURABLE_API_ENABLED:-false}"

# ---------------------------------------------------------------------------
# 1. Strict E5 Pre-Flight Gates (clean git + freeze-eval-v1 tag)
# ---------------------------------------------------------------------------
if [[ "$SMOKE_ONLY" -eq 0 ]]; then
  echo "[run_e4_e5] Strict E5 mode: checking clean git and freeze-eval-v1 tag..."
  if [[ -n "$(git -C "$REPO_DIR" status --porcelain)" ]]; then
    echo "ERROR: Git working tree in $REPO_DIR is dirty; commit changes or use --smoke-only." >&2
    exit 1
  fi
  if ! git -C "$REPO_DIR" rev-parse --verify "freeze-eval-v1^{commit}" >/dev/null 2>&1; then
    echo "ERROR: Required tag 'freeze-eval-v1' not found in $REPO_DIR for strict E5 mode." >&2
    exit 1
  fi
fi

# ---------------------------------------------------------------------------
# 2. Verify B9 Isolation + Run E4 External & Hidden Verification
# ---------------------------------------------------------------------------
echo "[run_e4_e5] Checking B9 hidden suite isolation..."
if [[ -e "$REPO_DIR/tests_hidden" || -e "$LAB_DIR/tests_hidden" ]]; then
  echo "ERROR (B9): tests_hidden must not exist inside $REPO_DIR or $LAB_DIR" >&2
  exit 1
fi
if [[ ! -d "$SEALED_DIR/tests_hidden" ]]; then
  echo "ERROR: Sealed hidden suite missing at $SEALED_DIR/tests_hidden" >&2
  exit 1
fi

echo "[run_e4_e5] Running E4 external tests from $LAB_DIR..."
(cd "$LAB_DIR" && PYTHONPATH="$LAB_DIR/src" python3 -m unittest discover -s tests_external -v)

echo "[run_e4_e5] Running E4 hidden tests from $LAB_DIR..."
(cd "$LAB_DIR" && SWARM_LAB_DIR="$LAB_DIR" PYTHONPATH="$LAB_DIR/src" python3 -m unittest discover -s "$SEALED_DIR/tests_hidden" -t "$SEALED_DIR/tests_hidden" -v)

echo "[run_e4_e5] Running E4 software factory dry-run benchmark..."
bash "$LAB_DIR/scripts/run_e4_bench.sh" \
  --dry-run \
  --lab-dir "$LAB_DIR" \
  --hidden-dir "$SEALED_DIR/tests_hidden" \
  --flows manual,A,B,C \
  --cases A,B,C,drift \
  --repeats 1

if [[ -f "$LAB_DIR/traces/e4_summary.md" ]]; then
  cp "$LAB_DIR/traces/e4_summary.md" "$OUT_DIR/e4_summary.md"
fi

# ---------------------------------------------------------------------------
# 3. Pre-clean & Unseal Sealed Holdout into Read-Only /tmp/holdout_ro
# ---------------------------------------------------------------------------
chmod -R u+w /tmp/holdout_ro 2>/dev/null || true
rm -rf /tmp/holdout_ro

if [[ -f "$SEALED_DIR/holdout_sealed.tar.gz.age" ]] && command -v age >/dev/null 2>&1; then
  ARCHIVE_PATH="$SEALED_DIR/holdout_sealed.tar.gz.age"
else
  ARCHIVE_PATH="$SEALED_DIR/holdout_sealed.tar.gz.enc"
fi
KEY_PATH="$SEALED_DIR/.holdout.key"

echo "[run_e4_e5] Unsealing holdout archive into $HOLDOUT_RO (read-only)..."
uv run python - "$ARCHIVE_PATH" "$KEY_PATH" "$HOLDOUT_RO" <<'PY'
import sys
from pathlib import Path
from swarm_eval.fixtures import HOLDOUT_SCENARIOS, unseal_archive

arc, key, dest = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
unseal_archive(arc, key, dest, read_only=True)
specs = dest / "holdout_specs.json"
assert specs.exists(), f"Missing {specs}"
for sid in HOLDOUT_SCENARIOS:
    assert (dest / f"{sid}.json").exists(), f"Missing {sid}.json in {dest}"
print(f"UNSEALED_RO_OK:{dest}")
PY

# ---------------------------------------------------------------------------
# 4. Run Blind Evaluation (Smoke Mode vs Strict E5 Suites)
# ---------------------------------------------------------------------------
VARIANTS_5="V1_RULES_FSM,V2_RHC_ASTAR,V3_SWARM_COORD,V4A_HYBRID_ADV_OFF,V4B_HYBRID_ADV_ON"

if [[ "$SMOKE_ONLY" -eq 1 ]]; then
  echo "[run_e4_e5] Running smoke_test multi-variant evaluation (--allow-dirty)..."
  uv run python -m swarm_eval.runner \
    --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
    --suite smoke_test \
    --variants "$VARIANTS_5" \
    --workers "$WORKERS" \
    --allow-dirty \
    --out "$OUT_DIR"

  uv run python -m swarm_eval.dashboard_min "$OUT_DIR/episodes.jsonl" V1_RULES_FSM \
    > "$OUT_DIR/scoreboard.md"

  echo "[run_e4_e5] Running unsealed holdout S5-S8 smoke check..."
  mkdir -p "$OUT_DIR/holdout_smoke"
  uv run python -m swarm_eval.runner \
    --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
    --suite e5_ensemble \
    --variants V1_RULES_FSM,V3_SWARM_COORD \
    --holdout-dir "$HOLDOUT_RO" \
    --workers "$WORKERS" \
    --allow-dirty \
    --out "$OUT_DIR/holdout_smoke"

  uv run python -m swarm_eval.dashboard_min "$OUT_DIR/holdout_smoke/episodes.jsonl" V1_RULES_FSM \
    > "$OUT_DIR/holdout_smoke/scoreboard.md"
else
  echo "[run_e4_e5] Running strict E5 suites ($SUITES_CSV)..."
  IFS=',' read -r -a STRICT_SUITES <<< "$SUITES_CSV"
  PRIMARY_SUITE=""

  for suite_name in "${STRICT_SUITES[@]}"; do
    suite_name="${suite_name// /}"
    [[ -n "$suite_name" ]] || continue
    mkdir -p "$OUT_DIR/$suite_name"
    case "$suite_name" in
      e1_policy)
        uv run python -m swarm_eval.runner \
          --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
          --suite e1_policy \
          --variants V1_RULES_FSM,V2_RHC_ASTAR \
          --holdout-dir "$HOLDOUT_RO" \
          --verify-clean-git \
          --randomize-order \
          --separate-cache-phases \
          --pace-control \
          --workers "$WORKERS" \
          --out "$OUT_DIR/e1_policy"
        uv run python -m swarm_eval.dashboard_min "$OUT_DIR/e1_policy/episodes.jsonl" V1_RULES_FSM \
          > "$OUT_DIR/e1_policy/scoreboard.md"
        ;;
      e2_topology)
        uv run python -m swarm_eval.runner \
          --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
          --suite e2_topology \
          --variants V1_RULES_FSM,V3_SWARM_COORD \
          --holdout-dir "$HOLDOUT_RO" \
          --verify-clean-git \
          --randomize-order \
          --workers "$WORKERS" \
          --out "$OUT_DIR/e2_topology"
        uv run python -m swarm_eval.dashboard_min "$OUT_DIR/e2_topology/episodes.jsonl" V1_RULES_FSM \
          > "$OUT_DIR/e2_topology/scoreboard.md"
        ;;
      e3_advisor)
        uv run python -m swarm_eval.runner \
          --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
          --suite e3_advisor \
          --variants V4A_HYBRID_ADV_OFF,V4B_HYBRID_ADV_ON \
          --holdout-dir "$HOLDOUT_RO" \
          --verify-clean-git \
          --randomize-order \
          --workers "$WORKERS" \
          --out "$OUT_DIR/e3_advisor"
        uv run python -m swarm_eval.dashboard_min "$OUT_DIR/e3_advisor/episodes.jsonl" V4A_HYBRID_ADV_OFF \
          > "$OUT_DIR/e3_advisor/scoreboard.md"
        ;;
      e5_ensemble)
        uv run python -m swarm_eval.runner \
          --manifest "$REPO_DIR/configs/scenario_manifest.yaml" \
          --suite e5_ensemble \
          --variants "$VARIANTS_5" \
          --holdout-dir "$HOLDOUT_RO" \
          --verify-clean-git \
          --randomize-order \
          --separate-cache-phases \
          --aa-control \
          --pace-control \
          --workers "$WORKERS" \
          --out "$OUT_DIR/e5_ensemble"
        uv run python -m swarm_eval.dashboard_min "$OUT_DIR/e5_ensemble/episodes.jsonl" "V1_RULES_FSM#AA1" \
          > "$OUT_DIR/e5_ensemble/scoreboard.md"
        PRIMARY_SUITE="e5_ensemble"
        ;;
      *)
        echo "ERROR: Unknown strict E5 suite '$suite_name'" >&2
        exit 2
        ;;
    esac
    if [[ -z "$PRIMARY_SUITE" ]]; then
      PRIMARY_SUITE="$suite_name"
    fi
  done

  if [[ -n "$PRIMARY_SUITE" ]]; then
    cp "$OUT_DIR/$PRIMARY_SUITE/episodes.jsonl" "$OUT_DIR/episodes.jsonl"
    cp "$OUT_DIR/$PRIMARY_SUITE/scoreboard.md" "$OUT_DIR/scoreboard.md"
  fi
fi

# ---------------------------------------------------------------------------
# 5. Generate & Verify RESULTS.sha256
# ---------------------------------------------------------------------------
echo "[run_e4_e5] Writing RESULTS.sha256 in $OUT_DIR..."
(
  cd "$OUT_DIR"
  rm -f RESULTS.sha256
  find . -maxdepth 2 -type f \( -name "episodes.jsonl" -o -name "scoreboard.md" -o -name "e4_summary.md" \) \
    | sed 's|^\./||' | sort | xargs sha256sum > RESULTS.sha256
  sha256sum -c RESULTS.sha256 >/dev/null
)

# ---------------------------------------------------------------------------
# 6. Rollback Drill (<10s)
# ---------------------------------------------------------------------------
echo "[run_e4_e5] Executing <10s rollback drill..."
PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false \
  bash "$REPO_DIR/scripts/rollback.sh" --verify-only

echo "[run_e4_e5] DONE. Output in $OUT_DIR"
