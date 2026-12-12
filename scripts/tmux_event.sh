#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SESSION_NAME="${SWARM_TMUX_SESSION:-swarm-event}"
DETACH=0
RESET=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    -d|--detach)
      DETACH=1
      shift
      ;;
    --reset)
      RESET=1
      shift
      ;;
    --session)
      SESSION_NAME="${2:-swarm-event}"
      shift 2
      ;;
    -h|--help)
      cat <<'EOF'
Usage: scripts/tmux_event.sh [-d|--detach] [--reset] [--session NAME]
Creates a 4-pane tmux session ('swarm-event' by default):
  1. runner          - live swarm_rocket.runner control pane
  2. duckdb_tail     - DuckDB / JSONL telemetry & dashboard pane
  3. dev_worktree    - development / pytest / git worktree pane
  4. chaos_rollback  - chaos drills & rollback.sh pane
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

if [[ "$RESET" -eq 1 ]] && tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
  tmux kill-session -t "$SESSION_NAME"
fi

if ! tmux has-session -t "$SESSION_NAME" 2>/dev/null; then
  # Pane 1 (top-left): runner
  P_RUNNER="$(tmux new-session -d -P -F '#{pane_id}' -s "$SESSION_NAME" -n "event" -c "$REPO_DIR")"
  # Pane 2 (top-right): duckdb_tail
  P_DUCKDB="$(tmux split-window -h -P -F '#{pane_id}' -t "$P_RUNNER" -c "$REPO_DIR")"
  # Pane 3 (bottom-left): dev_worktree
  P_DEV="$(tmux split-window -v -P -F '#{pane_id}' -t "$P_RUNNER" -c "$REPO_DIR")"
  # Pane 4 (bottom-right): chaos_rollback
  P_CHAOS="$(tmux split-window -v -P -F '#{pane_id}' -t "$P_DUCKDB" -c "$REPO_DIR")"

  tmux select-layout -t "${SESSION_NAME}:event" tiled

  tmux select-pane -t "$P_RUNNER" -T "runner"
  tmux select-pane -t "$P_DUCKDB" -T "duckdb_tail"
  tmux select-pane -t "$P_DEV" -T "dev_worktree"
  tmux select-pane -t "$P_CHAOS" -T "chaos_rollback"

  # Print non-blocking operational hints in each pane
  tmux send-keys -t "$P_RUNNER" "echo '[runner] Ready: uv run python -m swarm_rocket.runner --help'" C-m
  tmux send-keys -t "$P_DUCKDB" "echo '[duckdb_tail] Ready: uv run python -m swarm_eval.dashboard_min runs/go_ready/e5_n480/episodes.jsonl V1_RULES_FSM'" C-m
  tmux send-keys -t "$P_DEV" "echo '[dev_worktree] Ready: git status -sb && uv run pytest -q tests/'" C-m
  tmux send-keys -t "$P_CHAOS" "echo '[chaos_rollback] Ready: bash scripts/rollback.sh --verify-only'" C-m

  tmux select-pane -t "$P_RUNNER"
fi

if [[ "$DETACH" -eq 1 ]] || [[ ! -t 1 ]]; then
  echo "tmux session '$SESSION_NAME' ready (detached)."
  tmux list-panes -t "$SESSION_NAME" -F "#{pane_index}: #{pane_title} [#{pane_width}x#{pane_height}] #{pane_current_path}"
  exit 0
fi

if [[ -n "${TMUX:-}" ]]; then
  exec tmux switch-client -t "$SESSION_NAME"
else
  exec tmux attach-session -t "$SESSION_NAME"
fi
