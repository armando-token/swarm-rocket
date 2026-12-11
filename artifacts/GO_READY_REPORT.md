# Swarm-rocket Pre-Event Go-Ready Report

- **Generated UTC**: `2026-12-11T08:53:50Z`
- **Repository**: `/home/user/swarm-rocket` (isolated from `/home/user` `rhi_sim`)
- **Offline Flags**: `ADVISOR_ENABLED=false`, `ASYNC_FABLE=false`, `DURABLE_API_ENABLED=false`

## Go-Ready Checklist (`MEGAPLAN_SWARM_ROCKET.md` §E)

- [x] `/home/user/swarm-rocket` cold sync (`uv sync --frozen --offline`) verified in 2/2 clean checkouts (`/tmp/cold_run_1`, `/tmp/cold_run_2`).
- [x] `V1_RULES_FSM` + `verify_action` + `DurableLedger` run 100% offline with 0 double commits.
- [x] E1 (`V1_RULES_FSM`, `V2_RHC_ASTAR`, `V2_SEARCH_HORIZON` + `ResidentMILPDaemon` RSS & 5/5 determinism) and E2 (`V1_RULES_FSM`, `V3_SWARM_COORD`) completed with scoreboards archived.
- [x] E3 (`V4A_HYBRID_ADV_OFF`, `V4B_HYBRID_ADV_ON`, `PACE_CONTROL`) and FX-01..FX-11 offline calibration (`12/12` fixtures passed, Claude 5.x `2026-10-21` validated, B11–B12 closed).
- [x] E5 ensemble (`e5_ensemble` + `N=480` CRN `selection_benchmark` across `S1..S8` with `--aa-control`) completed on unsealed holdout (`/tmp/holdout_go_ready`, cleaned up on exit).
- [x] `<10s` rollback drill (`PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false bash scripts/rollback.sh --verify-only`) completed in `0s`.
- [x] Package blacklist & `rhi_sim` isolation verified: `BLACKLIST_AND_ISOLATION_OK`.

## Cold Repeatability (2/2 Consecutive Clean Checkouts)

- `Scenario A (seed=42, V1_RULES_FSM)`: `final_milestone == 4`, `success == True`, identical SHA-256 `512c708d7d555ac41a257de9e7510080cfe55cd3543d2ced7a1d4abf3ddc6f8c`
- `Scenario A (seed=42, V2_RHC_ASTAR)`: `final_milestone == 4`, `success == True`, identical SHA-256 `1ca18b288be4d1b66db2caeaa9fc77a95fc6eacf4df7c78e85a1fd0f9faa7eb8`

## E1 Policy Summary (`artifacts/e1_scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V2_RHC_ASTAR      |     256 |     100    |       4 |        99.65 |       99.72 |          28.2 |           0.2 |           0.2 |           0 |        0 |
| V2_SEARCH_HORIZON |     256 |     100    |       4 |        99.65 |       99.72 |          30.3 |           0.2 |           0.2 |           0 |        0 |
| V1_RULES_FSM      |     256 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0   |           0.1 |           0 |        0 |
V2_RHC_ASTAR vs V1_RULES_FSM: Δscore=+4.94 95%BCa[+2.47,+9.27] HL=+0.00 McNemar p_holm=0.01562 (b=8,c=0) Wilc p_holm=0.03516 flips(W/L/T)=8/4/116
V2_SEARCH_HORIZON vs V1_RULES_FSM: Δscore=+4.94 95%BCa[+2.47,+9.27] HL=+0.00 McNemar p_holm=0.01562 (b=8,c=0) Wilc p_holm=0.03516 flips(W/L/T)=8/4/116

### ResidentMILPDaemon (`highspy==1.16.1`) RSS & 5/5 Determinism
- `active_backend`: `highspy`
- `warmup_ms`: `0.439` ms · `warm_p95_ms`: `21.863` ms
- `deterministic_5_of_5`: `True` (`first_action=PRODUCE_MAIN`)
- `peak_rss_mb`: `85.2` MiB

## E2 Topology Summary (`artifacts/e2_scoreboard.md`)

| variant_id     |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:---------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V3_SWARM_COORD |      32 |     100    |       4 |        99.65 |       99.72 |          57.3 |           0.3 |           0.4 |           0 |        0 |
| V1_RULES_FSM   |      32 |      93.75 |       4 |        94.71 |       99.72 |           0.2 |           0.1 |           0.1 |           0 |        0 |
V3_SWARM_COORD vs V1_RULES_FSM: Δscore=+4.94 95%BCa[-0.02,+14.88] HL=+0.00 McNemar p_holm=0.5 (b=2,c=0) Wilc p_holm=0.5 flips(W/L/T)=2/1/29

## E3 Advisor Summary (`artifacts/e3_scoreboard.md` & `artifacts/e3_calibration.json`)

- Offline mode: `True` (live_api_calls=`0`)
- Wilson LCB95: `0.7575`, ECE: `0.062`, Brier: `0.0046`, AUROC: `1.0`
- FX-04A/B 6-permutation pair consistency: `1.0`, flip_rate: `0.0`

| variant_id         |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:-------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| PACE_CONTROL       |      32 |     100    |       4 |        99.67 |       99.72 |          55.7 |           0.3 |           0.4 |         0   |        0 |
| V4A_HYBRID_ADV_OFF |      32 |     100    |       4 |        99.67 |       99.72 |          44.6 |           0.3 |           0.4 |         0   |        0 |
| V4B_HYBRID_ADV_ON  |      32 |      96.88 |       4 |        97.17 |       99.72 |          56.1 |           9.7 |          12.9 |         0.4 |        0 |
PACE_CONTROL vs V4A_HYBRID_ADV_OFF: Δscore=+0.00 95%BCa[+0.00,+0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=1/0/31
V4B_HYBRID_ADV_ON vs V4A_HYBRID_ADV_OFF: Δscore=-2.50 95%BCa[-12.45,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=1) Wilc p_holm=0.5 flips(W/L/T)=0/3/29

## E5 Holdout Ensemble Summary (`artifacts/e5_scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V2_SEARCH_HORIZON |      32 |     100    |       4 |        99.67 |       99.72 |          53.7 |           0.2 |           0.3 |         0   |        0 |
| V3_SWARM_COORD    |      32 |     100    |       4 |        99.66 |       99.72 |          57.6 |           0.3 |           0.4 |         0   |        0 |
| V4B_HYBRID_ADV_ON |      32 |     100    |       4 |        99.66 |       99.72 |          73.5 |          14.1 |          18.4 |         0.4 |        0 |
| V2_RHC_ASTAR      |      32 |     100    |       4 |        99.65 |       99.72 |          56   |           0.2 |           0.3 |         0   |        0 |
| V1_RULES_FSM#AA1  |      32 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0.1 |           0.1 |         0   |        0 |
| V1_RULES_FSM#AA2  |      32 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0.1 |           0.1 |         0   |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/32
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=+4.94 95%BCa[-0.00,+17.18] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=2/1/29
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=+4.96 95%BCa[-0.00,+14.88] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=2/1/29
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=+4.94 95%BCa[+0.00,+14.85] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=2/0/30
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=+4.95 95%BCa[+0.00,+14.86] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=2/0/30

## E5 Full N=480 CRN Selection Benchmark (`runs/go_ready/e5_n480/scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V3_SWARM_COORD    |     480 |     100    |       4 |        99.66 |       99.72 |          63.6 |           0.3 |           0.4 |           0 |        0 |
| V4B_HYBRID_ADV_ON |     480 |     100    |       4 |        99.65 |       99.72 |          84.5 |          15   |          23.2 |           6 |        0 |
| V2_RHC_ASTAR      |     480 |      99.79 |       4 |        99.49 |       99.72 |          61.7 |           0.2 |           0.3 |           0 |        0 |
| V2_SEARCH_HORIZON |     480 |      99.79 |       4 |        99.49 |       99.72 |          62.6 |           0.2 |           0.3 |           0 |        0 |
| V1_RULES_FSM#AA1  |     480 |      97.92 |       4 |        98.01 |       99.72 |           0.1 |           0.1 |           0.1 |           0 |        0 |
| V1_RULES_FSM#AA2  |     480 |      97.92 |       4 |        98.01 |       99.72 |           0.1 |           0.1 |           0.1 |           0 |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/480
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=+1.47 95%BCa[+0.49,+2.63] HL=+0.00 McNemar p_holm=0.03516 (b=10,c=1) Wilc p_holm=0.7369 flips(W/L/T)=26/23/431
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=+1.47 95%BCa[+0.49,+2.74] HL=+0.00 McNemar p_holm=0.03516 (b=10,c=1) Wilc p_holm=0.7369 flips(W/L/T)=24/23/433
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=+1.64 95%BCa[+0.82,+2.81] HL=+0.00 McNemar p_holm=0.009766 (b=10,c=0) Wilc p_holm=0.09247 flips(W/L/T)=27/18/435
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=+1.64 95%BCa[+0.81,+2.82] HL=+0.00 McNemar p_holm=0.009766 (b=10,c=0) Wilc p_holm=0.7369 flips(W/L/T)=24/24/432
