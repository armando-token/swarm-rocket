# Swarm-rocket

Isolated deterministic control, external verification, planning, and blind CRN evaluation workspace for **Swarm-rocket** (`Autonomous Space Program`).

> **Workspace Isolation**: This repository lives strictly inside `/home/user/swarm-rocket/` and never modifies `/home/user/` (`rhi_sim`). Sealed holdout scenarios (`S5..S8`) and hidden tests live strictly outside git at `/home/user/swarm-rocket-eval-sealed/`.

---

## Architecture Summary

1. **Canonical SI Contract (`swarm_rocket.contracts`)**:
   - Normalizes all physical units to SI (`m`, `kJ`, `kg`, `ms`, `s`), deterministic `action_id` (`sha256[:16]`), and strict 5-state action taxonomy (`FEASIBLE`, `ACCEPTED`, `RECONCILED_APPLIED`/`COMMITTED`, `REJECTED`, `UNCERTAIN`).
2. **Adapter & Transports (`swarm_rocket.adapter`, `swarm_rocket.transports`)**:
   - 5-stage pipeline (`observe -> propose -> validate -> submit -> reconcile`) with automatic Level 2/1/0 degradation, opaque transport isolation, and per-asset `single-flight` safety.
3. **Gradual Simulator (`swarm_rocket.sim_lab`)**:
   - Deterministic offline laboratory scenarios `A` (milestones), `B1`/`B2` (shared clock & 5 Hz telemetry), and `C` (industrial maintenance & energy contention).
4. **Verifier & Deterministic Baseline (`swarm_rocket.verify_action`, `swarm_rocket.fsm_rules`)**:
   - Independent precondition/reserve/freshness gate (`verify_action`) + `<1 ms` fallback baseline (`V1_RULES_FSM` / `FSM_SmartRules`).
5. **Planners & Swarm Coordinator (`planner_mission_astar`, `planner_industry_milp`, `coordinator`, `ledger`)**:
   - `RHC-A*` integer-tuple mission planner, resident prewarmed `highspy==1.16.1` RTN MILP daemon (`threads=1`, `parallel="off"`, `random_seed=0`) with `scipy.optimize.milp` fallback, `DurableLedger` (SQLite WAL + JSONL) 3-level reconciler, and sequential `swarm-3`/`swarm-4` coordination backed by `VerifiedArchive`.
6. **Optional Hybrid Advisor (`swarm_rocket.advisor`)**:
   - Disabled by default (`ADVISOR_ENABLED=false`). Supports System-1 (`microsoft-decision-1.1` / `jev-1.14.0`) and async `claude-fable-5-2` with `MIN_ADMIT_MS` admission gating, Claude 5.x `2026-10-21` payload validation, and live re-observation fallback.
7. **Blind CRN Evaluation & Dashboard (`swarm_eval`)**:
   - 4-stream Common Random Numbers (`rng_physics`, `rng_machines`, `rng_comms`, `rng_policy`), 3 clock modes, 3 knowledge regimes, DuckDB + SciPy paired statistical dashboard (`McNemar`, `Wilcoxon`, `BCa`, `Holm-Bonferroni`).

---

## Offline Setup & Run Commands

All commands run 100% offline with zero network calls or credentials:

```bash
cd /home/user/swarm-rocket

# 1. Sync frozen environment
uv sync --frozen

# 2. Verify environment freeze hashes
sha256sum -c artifacts/env_freeze.sha256

# 3. Run local smoke & Scenario A (seed=42) determinism check
bash scripts/smoke_local.sh

# 4. Run full test suite
uv run pytest -q tests/

# 5. Run blind evaluation smoke (n=24/variant) and generate scoreboard
uv run python -m swarm_eval.runner --manifest configs/scenario_manifest.yaml \
  --suite smoke_test --variants V1_RULES_FSM,V2_RHC_ASTAR,V3_SWARM_COORD \
  --workers 4 --out runs/smoke_latest
uv run python -m swarm_eval.dashboard_min runs/smoke_latest/episodes.jsonl V1_RULES_FSM \
  > runs/smoke_latest/scoreboard.md
```

---

## Fast Rollback (<10s Recovery)

Revert immediately to deterministic offline FSM mode without external LLM or MILP dependencies:

```bash
PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false \
  bash /home/user/swarm-rocket/scripts/rollback.sh --verify-only
```

To restore an immutable release/baseline tag into an isolated worktree and verify it:

```bash
bash /home/user/swarm-rocket/scripts/rollback.sh \
  --to-tag freeze-eval-v1 --worktree-dir ../wt-recovery
```

To execute the real `kill -9` (`V2 -> V1`) SQLite WAL recovery drill (`<10s`):

```bash
bash /home/user/swarm-rocket/scripts/rollback.sh --kill9-drill
```

---

## Package Blacklist Warning

**NEVER** install, depend on, or reference any of the following packages in `pyproject.toml`, `uv.lock`, or runtime environments:

- **`nenya`**: PyPI package belongs to an unrelated Contrastive Labs 5.2 GB model (Durable Intelligence CLI is npm-only).
- **`typesafe-ai`**: Wrong package name; the official SDK is `typesafe-sdk[zstd]==0.7.6`.
- **`agent-framework`**: Compromised PyPI supply-chain versions (`1.26.1`–`1.26.2` `.pth` credential theft).
- **`highspy==1.16.0`**: Known presolve bugs; pinned strictly to `highspy==1.16.1`.
- **`ortools==10.0.0rc1`**: Pre-release breaking `protobuf>=7.35` and macOS builds (keep `ortools` excluded from core `pyproject.toml`).
