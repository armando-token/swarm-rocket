# Swarm-rocket V2 Repair & Improvement — Completion Summary

- **Completed at**: 2026-12-12T05:31Z
- **Repository**: `/home/user/swarm-rocket` on branch `feat/swarm-rocket-p0-p6` (tag `pre-event-v2-ready`; historical tag `pre-event-ready` preserved untouched; `event-m0`/`m1`/`m2`/`submission-*` reserved for event day)
- **Verified Gates**:
  - `ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false uv run pytest -q tests/` -> **`124 passed, 1 warning in 64.35s`** (via `bash scripts/smoke_local.sh`, `ENV_AND_CONFIG_OK`, determinism check PASSED)
  - `sha256sum -c artifacts/env_freeze.sha256` -> **`OK`**
  - `sha256sum -c artifacts/RESULTS.sha256` -> **`OK`** (all 10 artifacts verified)
  - `bash scripts/run_go_ready_benchmarks.sh` -> **ALL GO-READY BENCHMARKS AND CHECKS PASSED** (`2x` cold checkouts, E1–E3 + E5 `N=480` **`100%` (`480/480`)** across all variants including **`S5_HIDDEN_BREAKDOWN` `60/60` (`100%`)**, `e3_calibration.json` `26/26` with `wilson_lcb95 = 0.8713`)
  - `bash scripts/rollback.sh --kill9-drill` -> **PASSED in `0s`** (`0` duplicate effects); `--verify-only` -> **PASSED in `1s`**
  - `bash scripts/tmux_event.sh --detach --reset` -> 4 panes (`runner`, `dev_worktree`, `duckdb_tail`, `chaos_rollback`) verified
  - `agy usage --json` -> **`71.4%` weekly limit remaining (`>= 45%`), `95.7%` 5h limit remaining**
  - Isolation: `/home/user/pyproject.toml` (`rhi_sim`), `/home/user/swarm-rocket-lab`, `/home/user/.env*`, `/home/user/swarm-rocket-eval-sealed/` untouched.

---

## Completed Phases (`MEGAPLAN_REPARACION_MEJORA_V2.md`)

### Phase 1 — Toolchain, Live Runtime, Transports, M1/M2/M3/M6/M7 Fixes (COMPLETE)
- Toolchain (`tmux 3.4`, `age 1.1.1`, `bwrap 0.9.0`, `tsx v4.23.15`, `tsc 7.0.2`, `websockets==17.4`) + `scripts/tmux_event.sh` + `~/.tmux.conf`.
- Live runtime & transports: `src/swarm_rocket/runner.py` (`SchemaSniffer`, WAL startup reconcile, `SIGINT`/`SIGTERM`), `AsyncWebSocketTransport`, `AsyncSDKHttpTransport`, `LocalRunnerBridge`, `IN_FLIGHT_ACKED` -> `next_obs` confirmation (`M3`), solar-tolerant Nivel 0, and `SingleWriterCoordinator` / `DurableLedger` fixes (`M6`).
- Dashboard & Holdout: `QUANTILE_CONT(..., 0.95)` in `dashboard_min.py` (`M1`), real `age` holdout loading across `e1..e5`, removed `S5` tick-0 leak & heuristic, added `expand_solar` to `V1` (`M2`), and fixed `S2`/`S4`/`S8`/`sim_lab.py`/`rollback.sh` (`M7`).

### Phase 2 — `act_batch`, M5 MILP/A* Fixes, `S9–S11`, `.venv-cpsat` & Bakeoff #1 (COMPLETE)
- Backward-compatible `act_batch` + `dispatch_act_batch` + `plan_result_to_proposals`.
- Fixed `M5` (`planner_industry_milp.py` per-recipe `allow_reserve_dip`, `reset_circuit_breaker()` + half-open, `eff_time = min(200.0, 0.35 * tick_ms)`, zero import-time HiGHS init, `H=5..6`, `ProcessPoolExecutor` isolation, EWMA; dynamic `_mission_lower_bound`; `scale=100`).
- Added `S9_BRANCH_MISSION`, `S10_PARALLEL_PLANT_M6_16`, `S11_SHIPYARD_PRIVATE_CHANNELS`, isolated `.venv-cpsat` (`ortools==9.15.6755`), and `artifacts/bakeoff1_s10_s11.md` (`S10 M=6`: HiGHS `3.02x` at `11.46 ms`; `S11`: real `V3` `46.00` vs `18.50`).

### Phase 3 — Space & Swarm Core Libraries, `S12_FRONTIER_2D`, Bakeoff #2 & Playbook (COMPLETE)
- Implemented `src/swarm_rocket/propulsion_opt.py` (`<10 ms`), `orbital_guidance.py` (`GravityTurn`, `PEGLiteMPC`, `SuicideBurn`, `aerobraking_thermal_profile`, Hohmann/Bi-Elliptic/Oberth/synodic), and `swarm_fleet.py` (`assign_hungarian`, `run_cbba`, `FleetArchiveStore`).
- Implemented `src/swarm_eval/frontier_2d.py` (`S12_FRONTIER_2D`, registered in `configs/scenario_manifest.yaml` & `env_freeze.sha256`).
- Executed Bakeoff #2 (`N=20` CRN seeds) and generated `artifacts/ALGORITHM_PLAYBOOK.md` (`prop_peglite_cbba` `100%` completion, `mean_score = 104462.66` vs `naive_baseline` `27.91`, `0.0%` Max-Q violations, `p_Holm = 2.86e-06 < 0.05`).

### Phase 4 — `advisor.py` M4 Fixes, `AsyncFableWorker` Wiring, `FX-01..FX-25` & Live `jev-1.14.0` Calibration (COMPLETE)
- Fixed all 5 M4 bugs in `src/swarm_rocket/advisor.py` (`TypeSafeJevClient` pooled `AsyncTypeSafeClient` + no `"zdr"` + multi-question framing; `FoundryDecisionClient` `DefaultAzureCredential` + pool; `Claude5Client` pooled `AsyncAnthropic` + no `"mutable_prefix"` + `speed="fast"` + `cache_control` + `BetaAdvisorTool20260301Param` + Foundry `/anthropic/v1/messages`; `DurableProxyClient` pool + `nenya_bridge`; `HybridAdvisorPolicy.act_async` + `verify_action` override revalidation + honest `AdvisorKillSwitch`).
- Wired `AsyncFableWorker` (`VerifiedArchive` persistence, `ASYNC_FABLE=false` default) and `act_async` into `src/swarm_rocket/runner.py`.
- Expanded `fixtures/public/fx_01_11.json` to 26 fixtures (`FX-01..FX-25` incl. `FX-04A`/`FX-04B`); offline `e3_calibration.json` `26/26` (`wilson_lcb95 = 0.8713`).
- Executed live `jev-1.14.0` calibration (`artifacts/e3_live_calibration.json`, `34` live calls, `schema_valid_rate = 1.0`, `21/22` accuracy, `auroc = 1.0`, `brier = 0.0247`, `rtt_p50 = 147.21 ms`, `rtt_p95 = 171.22 ms`, `fx04_permutations` `pair_consistency = 1.0`, `flip_rate = 0.0`).

### Phase 5 — Live Drills, Benchmark Refresh & Freeze `pre-event-v2-ready` (COMPLETE)
- Verified live TCP WS + HTTP contract drift drill (`rev`/`cycle`/`ts_ms`, `energy_mj`/`fuel_t`, lost ACKs, `409`/`422`) with `0` double commits (`tests/test_live_runner_transports.py`).
- Verified `V2 -> kill -9 -> V1` WAL rollback drill (`0s`, `0` duplicate effects).
- Refreshed `artifacts/{e1..e5_scoreboard.md, e3_calibration.json, GO_READY_REPORT.md, RESULTS.sha256}` and created tag `pre-event-v2-ready`.
