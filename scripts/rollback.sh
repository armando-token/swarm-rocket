#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERIFY_ONLY=0
TARGET_TAG=""
WORKTREE_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-only)
      VERIFY_ONLY=1
      shift
      ;;
    --to-tag)
      TARGET_TAG="${2:-}"
      if [[ -z "$TARGET_TAG" ]]; then
        echo "ERROR: --to-tag requires a git tag or commit reference." >&2
        exit 2
      fi
      shift 2
      ;;
    --worktree-dir)
      WORKTREE_DIR="${2:-}"
      if [[ -z "$WORKTREE_DIR" ]]; then
        echo "ERROR: --worktree-dir requires a directory path." >&2
        exit 2
      fi
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: $0 [--verify-only] [--to-tag <tag> --worktree-dir <dir>]" >&2
      exit 2
      ;;
  esac
done

export PLANNER_MODE="${PLANNER_MODE:-fsm_only}"
export SWARM_MODE="${SWARM_MODE:-single-async}"
export ADVISOR_ENABLED="${ADVISOR_ENABLED:-false}"
export ASYNC_FABLE="${ASYNC_FABLE:-false}"
export DURABLE_API_ENABLED="${DURABLE_API_ENABLED:-false}"

verify_dir() {
  local dir="$1"
  local t_start t_end elapsed
  t_start="$(date +%s)"

  cd "$dir"
  mkdir -p runs

  echo "[rollback] Verifying offline recovery mode in $dir"
  echo "[rollback] PLANNER_MODE=$PLANNER_MODE SWARM_MODE=$SWARM_MODE ADVISOR_ENABLED=$ADVISOR_ENABLED"

  if uv run python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('swarm_rocket.sim_lab') else 1)"; then
    uv run python -m swarm_rocket.sim_lab --scenario A --seed 42 --variant V1_RULES_FSM --out runs/rollback_verify_a42.jsonl
  else
    uv run python -c "import swarm_rocket, swarm_eval, highspy, duckdb, tabulate, scipy; print('ROLLBACK_ENV_OK')"
  fi

  if [[ -f tests/test_p2_verifier_fsm.py ]]; then
    uv run pytest -q tests/test_p2_verifier_fsm.py
  elif [[ -f tests/test_p1_core.py ]]; then
    uv run pytest -q tests/test_p1_core.py
  fi

  t_end="$(date +%s)"
  elapsed="$((t_end - t_start))"
  echo "[rollback] Verification completed in ${elapsed}s"
  if [[ "$elapsed" -ge 10 ]]; then
    echo "[rollback] WARNING: verification took ${elapsed}s (>=10s target)." >&2
    return 1
  fi
}

if [[ -n "$TARGET_TAG" ]]; then
  if [[ -z "$WORKTREE_DIR" ]]; then
    WORKTREE_DIR="$(dirname "$REPO_DIR")/wt-recovery-$(date -u +%Y%m%dT%H%M%S)"
  fi
  cd "$REPO_DIR"
  git rev-parse --verify "${TARGET_TAG}^{commit}" >/dev/null
  echo "[rollback] Creating isolated worktree at $WORKTREE_DIR for tag $TARGET_TAG"
  git worktree add "$WORKTREE_DIR" "$TARGET_TAG"
  if [[ ! -e "$WORKTREE_DIR/.venv" && -d "$REPO_DIR/.venv" ]]; then
    ln -s "$REPO_DIR/.venv" "$WORKTREE_DIR/.venv"
  fi
  verify_dir "$WORKTREE_DIR"
  exit 0
fi

if [[ "$VERIFY_ONLY" -eq 1 || -z "$TARGET_TAG" ]]; then
  verify_dir "$REPO_DIR"
fi
