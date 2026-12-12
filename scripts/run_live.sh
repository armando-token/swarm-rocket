#!/usr/bin/env bash
# Run the Space Race daemon against the live server with a Fable-5.2-only policy.
#
# Usage: scripts/run_live.sh [ENV_FILE] [extra daemon args...]
#   ENV_FILE defaults to ~/.config/spacerace/thepiratebay.env (chmod 600, never committed).
#   Pass --dry-run to observe without submitting actions.
set -euo pipefail

ENV_FILE="${1:-$HOME/.config/spacerace/thepiratebay.env}"
shift || true
if [[ ! -f "$ENV_FILE" ]]; then
  echo "missing env file: $ENV_FILE" >&2
  exit 2
fi
perm="$(stat -f '%Lp' "$ENV_FILE" 2>/dev/null || stat -c '%a' "$ENV_FILE")"
if [[ "$perm" != "600" && "$perm" != "400" ]]; then
  echo "refusing to read $ENV_FILE with permissions $perm (expected 600)" >&2
  exit 2
fi
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

: "${SPACERACE_API_URL:?SPACERACE_API_URL not set}"
: "${SPACERACE_API_TOKEN:?SPACERACE_API_TOKEN not set}"

# Fable-only policy: every LLM tier must be Claude Fable 5.2.
FABLE="claude-fable-5-2"
export STRATEGIST_MODEL="${STRATEGIST_MODEL:-$FABLE}"
export STRATEGIST_FALLBACK_MODEL="${STRATEGIST_FALLBACK_MODEL:-$FABLE}"
export FAST_ADVISOR_PROVIDER="${FAST_ADVISOR_PROVIDER:-none}"
for var in STRATEGIST_MODEL STRATEGIST_FALLBACK_MODEL; do
  if [[ "${!var}" != "$FABLE" ]]; then
    echo "Fable-only policy violated: $var=${!var}" >&2
    exit 3
  fi
done
if [[ "$FAST_ADVISOR_PROVIDER" != "none" ]]; then
  echo "Fable-only policy violated: FAST_ADVISOR_PROVIDER=$FAST_ADVISOR_PROVIDER" >&2
  exit 3
fi
if [[ "${FABLE_ENABLED:-false}" == "true" && -z "${ANTHROPIC_API_KEY:-}" ]]; then
  echo "WARN: FABLE_ENABLED=true but ANTHROPIC_API_KEY is empty -> strategist stays OFF (deterministic core only)" >&2
fi

DATA_DIR="${SPACERACE_DATA_DIR:-$HOME/.local/share/spacerace}"
mkdir -p "$DATA_DIR/backups"
export SPACERACE_BACKUP_DIR="${SPACERACE_BACKUP_DIR:-$DATA_DIR/backups}"

cd "$(dirname "$0")/.."
exec uv run python -m swarm_rocket.spacerace.daemon \
  --api-url "$SPACERACE_API_URL" \
  --db-path "${SPACERACE_DB_PATH:-$DATA_DIR/spacerace.sqlite}" \
  --status-host 127.0.0.1 \
  --status-port "${STATUS_PORT:-8080}" \
  "$@"
