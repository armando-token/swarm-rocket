# Swarm-rocket V2 Repair & Improvement — Resume Checkpoint

- **Paused at**: 2026-12-11T20:58Z (safe pause requested while M5B and M6 had just been dispatched and before any M5B/M6 files were modified)
- **Repository**: `/home/user/swarm-rocket` on branch `feat/swarm-rocket-p0-p6`
- **Last Verified Baseline (prior to WIP checkpoint commit)**:
  - `ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false uv run pytest -q tests/` -> **`117 passed, 1 warning in 45.44s`** (verified at M4 completion, `20:56Z`; no source/test/config files modified after that run)
  - `sha256sum -c artifacts/env_freeze.sha256` -> **`OK`**
  - `bash scripts/smoke_local.sh` -> **`ENV_AND_CONFIG_OK`**, determinism check PASSED, **`117 passed`**
  - Isolation: `/home/user/rhi_sim` untouched, `/home/user/swarm-rocket-lab` clean, `/home/user/.env*` untouched, `/home/user/swarm-rocket-eval-sealed/` sealed with `age`.

---

## Completed Work (`MEGAPLAN_REPARACION_MEJORA_V2.md`)

### Phase 1 — Toolchain, Live Runtime, Transports, M1/M2/M3/M6/M7 Fixes (COMPLETE)
- **Toolchain & `tmux`**: Installed `tmux 3.4`, `age 1.1.1`, `bwrap 0.9.0`, `tsx v4.23.15`, `tsc 7.0.2`, `websockets==17.4` (`pyproject.toml`, `uv.lock`); created `~/.tmux.conf` and `scripts/tmux_event.sh`; refreshed `artifacts/env_freeze.sha256`; verified `agy` (`73%` weekly quota remaining).
- **Live Runtime & Transports (`M3`, `M6`)**:
  - Created `src/swarm_rocket/runner.py` (CLI `--transport [local|http|ws|callback]`, `SchemaSniffer`, WAL startup reconcile, `SIGINT`/`SIGTERM` handlers, `PLANNER_MODE`/`SWARM_MODE`/`ADVISOR_ENABLED` env defaults).
  - Added `AsyncWebSocketTransport` (`src/swarm_rocket/transports/ws_session.py`), `AsyncSDKHttpTransport` + 4xx receipt handling (`src/swarm_rocket/transports/sdk_http.py`), and `LocalRunnerBridge` WAL reconcile (`src/swarm_rocket/transports/runner_bridge.py`).
  - Fixed `ACCEPTED -> IN_FLIGHT_ACKED` until `next_obs` confirmation + solar/concurrent Nivel 0 tolerance (`src/swarm_rocket/adapter.py`, `coordinator.py`, `coordinator_swarm.py`).
  - Fixed `SingleWriterCoordinator.arbitrate()` reserve subtraction across all tracked resources, `AdapterEnvWrapper.commit()` routing through `adapter.submit()`, and `DurableLedger` retry nonce/attempt suffixing (`contracts.py`, `ledger.py`).
  - Added `tests/test_live_runner_transports.py` and extended `tests/test_p1_core.py`.
- **Dashboard, Holdout & Scenarios (`M1`, `M2`, `M7`)**:
  - Fixed `src/swarm_eval/dashboard_min.py` to use `QUANTILE_CONT(decision_latency_warm_p95_ms, 0.95)` (`75.1 ms` on `V2_RHC_ASTAR` in `runs/go_ready/e5_n480/episodes.jsonl`) + per-scenario breakdown.
  - Fixed `src/swarm_eval/runner.py` holdout loading (`e5_ensemble` requires `--holdout-dir`; `e1..e3` load holdout when passed), migrated `/home/user/swarm-rocket-eval-sealed/` to `age` (`holdout_sealed.tar.gz.age` + `.holdout.key`), removed `S5` tick-0 `capacity_drop_pct` leak (`src/swarm_eval/fixtures.py`), added `expand_solar` to `V1` (`src/swarm_rocket/fsm_rules.py`), and removed hardcoded holdout seeds in `tests/test_p4_planners_swarm.py`.
  - Fixed `S2_WALLCLOCK_DRIFT`, `S4_PARTIAL_OBS` (`len == 3` canonical keys), `S8_HIDDEN_RESERVE_ONLY` (`uniform(6, 10)`), `src/swarm_rocket/sim_lab.py --variant`, `README.md`, `scripts/run_go_ready_benchmarks.sh` (`/usr/bin/time`), and `scripts/rollback.sh --kill9-drill`.

### Phase 2 — `act_batch`, M5 MILP/A* Fixes, `S9–S11`, `.venv-cpsat` & Bakeoff #1 (COMPLETE)
- Added backward-compatible `act_batch` + `dispatch_act_batch` + `plan_result_to_proposals` across `PolicyProtocol`, `FSMRulesPolicy`, `RHCAStarPolicy`, `RHCMILPPolicy`, `HybridPlannerPolicy`, `CoordinatedSwarmPolicy`, `PACEControlPolicy`, `swarm_rocket.runner`, and `swarm_eval.runner`.
- Fixed `M5` in `src/swarm_rocket/planner_industry_milp.py` (removed `S5` `e_cap < 20` heuristic, per-recipe `allow_reserve_dip`, `reset_circuit_breaker()` + half-open recovery, `eff_time = min(200.0, 0.35 * tick_ms)`, removed module-level `assert isinstance(...)` so zero import-time HiGHS init, `H=5..6` default, `ProcessPoolExecutor` isolation, saturation-resistant EWMA estimator), dynamic `_mission_lower_bound` (`planner_mission_astar.py`), and `scale=100` precision (`verify_action.py`).
- Added `S9_BRANCH_MISSION`, `S10_PARALLEL_PLANT_M6_16`, and `S11_SHIPYARD_PRIVATE_CHANNELS` under `extended_scenarios` in `configs/scenario_manifest.yaml` (refreshed `artifacts/env_freeze.sha256`); implemented real sequential `V3_SWARM_COORD` specialists using private role channels and deterministic `COS<=3` `V5_FACTORY_SWARM` wrapper.
- Created isolated `/home/user/swarm-rocket/.venv-cpsat` (`ortools==9.15.6755`, excluded from `pyproject.toml`/`uv.lock`) + `src/swarm_rocket/cpsat_backend.py`; wrote `tests/test_p7_batch_milp_s9_s11.py` (`13 passed`) and `artifacts/bakeoff1_s10_s11.md` (`S10 M=6`: HiGHS parallel `3.02x` vs V1 at `11.46 ms`; `S11`: real `V3` `46.00` vs `single-async` `18.50`).

### Phase 3 (Partial) — Space & Swarm Core Libraries (M5A COMPLETE)
- Implemented `src/swarm_rocket/propulsion_opt.py` (`4.77 ms` warm), `src/swarm_rocket/orbital_guidance.py` (`0.013 ms` transfer selector, `5.54 ms` PEG-lite step), `src/swarm_rocket/swarm_fleet.py` (`0.22 ms` Hungarian, `3.42 ms` CBBA), and `tests/test_p8_space_swarm_libs.py` (`11 passed`).

---

## Remaining Work to Resume Later

1. **Phase 3B (`S12_FRONTIER_2D` + Bakeoff #2)**:
   - Implement `src/swarm_eval/frontier_2d.py` (`S12_FRONTIER_2D` continuous RK4 2D ascent -> LEO -> escape -> return -> ISRU orbital depot with rival bots) and register in `swarm_eval/{fixtures,runner}.py` & `configs/scenario_manifest.yaml` (`extended_scenarios` + refresh `artifacts/env_freeze.sha256`).
   - Run Bakeoff #2 (`p_Holm < 0.05` over naive baseline), write `artifacts/ALGORITHM_PLAYBOOK.md`, and add `S12_FRONTIER_2D` tests to `tests/test_p8_space_swarm_libs.py`.
2. **Phase 4 (`advisor.py` M4 Fixes, `AsyncFableWorker` & Live `jev-1.14.0` Calibration)**:
   - Fix all 5 M4 bugs in `src/swarm_rocket/advisor.py` (`TypeSafeJevClient` `AsyncTypeSafeClient` + remove `"zdr"` + `max_retries=0` + multi-question framing; `FoundryDecisionClient` `DefaultAzureCredential`; `Claude5Client` `AsyncAnthropic` + remove `"mutable_prefix"` + `cache_control` + `speed="fast"` + `BetaAdvisorTool20260301Param`; `DurableProxyClient` pool/bridge; `HybridAdvisorPolicy.act_async()` + `verify_action` revalidation on changed `action_type` + honest `AdvisorKillSwitch.record()`).
   - Wire `AsyncFableWorker` into `src/swarm_rocket/runner.py` (`VerifiedArchive`, non-blocking, `ADVISOR_ENABLED=false` & `ASYNC_FABLE=false` defaults).
   - Expand `fixtures/public/fx_01_11.json` to `n >= 25` (`FX-01..FX-25`), update `tests/test_p5_advisor_fx01_11.py`, and run live `jev-1.14.0` calibration using `/home/user/.env.bakeoff` -> `artifacts/e3_live_calibration.json`.
3. **Phase 5 (Drills, Final Verification & Freeze)**:
   - Run live WS/HTTP contract drift drill (`0` double commits) + `kill -9` `V2 -> V1` WAL rollback drill (`<10 s`).
   - Run `ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false uv run pytest -q tests/`, `sha256sum -c artifacts/env_freeze.sha256`, `agy usage --json` (`>= 45%`), refresh `RESULTS.sha256` & `GO_READY_REPORT.md`, commit cleanly, and tag `pre-event-v2-ready`.
