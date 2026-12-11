#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

mkdir -p runs

echo "[smoke_local] Checking Python environment & core imports..."
uv run python -c "
import yaml, highspy, duckdb, tabulate, scipy, anthropic, typesafe_sdk, httpx, azure.identity
import swarm_rocket, swarm_eval
with open('configs/scenario_manifest.yaml', 'r', encoding='utf-8') as f:
    manifest = yaml.safe_load(f)
with open('configs/recipes_lab.yaml', 'r', encoding='utf-8') as f:
    recipes = yaml.safe_load(f)
assert len(manifest['scenarios']) == 8, f'Expected 8 scenarios, got {len(manifest[\"scenarios\"])}'
assert 'mission' in recipes['domains'] and 'industry' in recipes['domains']
print('ENV_AND_CONFIG_OK')
"

if uv run python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('swarm_rocket.sim_lab') else 1)"; then
  echo "[smoke_local] Running Scenario A (seed=42) determinism check..."
  OUT1="runs/smoke_a42_1.jsonl"
  OUT2="runs/smoke_a42_2.jsonl"
  rm -f "$OUT1" "$OUT2"
  ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false \
    uv run python -m swarm_rocket.sim_lab --scenario A --seed 42 --variant V1_RULES_FSM --out "$OUT1"
  ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false \
    uv run python -m swarm_rocket.sim_lab --scenario A --seed 42 --variant V1_RULES_FSM --out "$OUT2"
  cmp -s "$OUT1" "$OUT2"
  sha256sum "$OUT1"
  echo "[smoke_local] Determinism check PASSED."
else
  echo "[smoke_local] swarm_rocket.sim_lab not yet implemented (P0 bootstrap state); skipping sim_lab run."
fi

if [[ -d tests ]] && compgen -G "tests/test_*.py" > /dev/null; then
  echo "[smoke_local] Running pytest suite..."
  ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false \
    uv run pytest -q tests/
else
  echo "[smoke_local] No tests/test_*.py files yet (P0 bootstrap state); skipping pytest."
fi

echo "[smoke_local] DONE."
