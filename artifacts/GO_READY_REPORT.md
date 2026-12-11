# Swarm-rocket Pre-Event Go-Ready Report

- **Generated UTC**: `2026-12-11T17:32:48Z`
- **Repository**: `/home/user/swarm-rocket` (isolated from `/home/user` `rhi_sim`)
- **Offline Flags**: `ADVISOR_ENABLED=false`, `ASYNC_FABLE=false`, `DURABLE_API_ENABLED=false`

## Go-Ready Checklist (`MEGAPLAN_SWARM_ROCKET.md` §E)

- [x] `/home/user/swarm-rocket` cold sync (`uv sync --frozen --offline`) verified in 2/2 clean checkouts (`/tmp/cold_run_1`, `/tmp/cold_run_2`).
- [x] `V1_RULES_FSM` + `verify_action` + `DurableLedger` run 100% offline with 0 double commits.
- [x] E1 (`V1_RULES_FSM`, `V2_RHC_ASTAR`, `V2_SEARCH_HORIZON` + `ResidentMILPDaemon` RSS & 5/5 determinism) and E2 (`V1_RULES_FSM`, `V3_SWARM_COORD`) completed with scoreboards archived.
- [x] E3 (`V4A_HYBRID_ADV_OFF`, `V4B_HYBRID_ADV_ON`, `PACE_CONTROL`) and FX-01..FX-11 offline calibration (`12/12` fixtures passed, Claude 5.x `2026-10-21` validated, B11–B12 closed).
- [x] E5 ensemble (`e5_ensemble` + `N=480` CRN `selection_benchmark` across `S1..S8` with `--aa-control`) completed on unsealed holdout (`/tmp/holdout_go_ready`, cleaned up on exit).
- [x] `<10s` rollback drill (`PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false bash scripts/rollback.sh --verify-only`) completed in `1s`.
- [x] Package blacklist & `rhi_sim` isolation verified: `BLACKLIST_AND_ISOLATION_OK`.

## Cold Repeatability (2/2 Consecutive Clean Checkouts)

- `Scenario A (seed=42, V1_RULES_FSM)`: `final_milestone == 4`, `success == True`, identical SHA-256 `512c708d7d555ac41a257de9e7510080cfe55cd3543d2ced7a1d4abf3ddc6f8c`
- `Scenario A (seed=42, V2_RHC_ASTAR)`: `final_milestone == 4`, `success == True`, identical SHA-256 `1ca18b288be4d1b66db2caeaa9fc77a95fc6eacf4df7c78e85a1fd0f9faa7eb8`

## E1 Policy Summary (`artifacts/e1_scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V2_RHC_ASTAR      |     256 |     100    |       4 |        99.64 |       99.72 |          25.3 |           0.1 |           0.2 |           0 |        0 |
| V2_SEARCH_HORIZON |     256 |     100    |       4 |        99.64 |       99.72 |          25.8 |           0.1 |           0.2 |           0 |        0 |
| V1_RULES_FSM      |     256 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0   |           0   |           0 |        0 |
V2_RHC_ASTAR vs V1_RULES_FSM: Δscore=+4.93 95%BCa[+2.43,+9.27] HL=+0.00 McNemar p_holm=0.01562 (b=8,c=0) Wilc p_holm=0.09378 flips(W/L/T)=12/8/108
V2_SEARCH_HORIZON vs V1_RULES_FSM: Δscore=+4.93 95%BCa[+2.43,+9.27] HL=+0.00 McNemar p_holm=0.01562 (b=8,c=0) Wilc p_holm=0.09378 flips(W/L/T)=12/8/108

### ResidentMILPDaemon (`highspy==1.16.1`) RSS & 5/5 Determinism
- `active_backend`: `highspy`
- `warmup_ms`: `0.35` ms · `warm_p95_ms`: `20.921` ms
- `deterministic_5_of_5`: `True` (`first_action=PRODUCE_MAIN`)
- `peak_rss_mb`: `85.4` MiB

## E2 Topology Summary (`artifacts/e2_scoreboard.md`)

| variant_id     |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:---------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V3_SWARM_COORD |      32 |     100    |       4 |        99.64 |       99.72 |          67.3 |           0.3 |           0.4 |           0 |        0 |
| V1_RULES_FSM   |      32 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0.1 |           0.1 |           0 |        0 |
V3_SWARM_COORD vs V1_RULES_FSM: Δscore=+4.93 95%BCa[-0.02,+14.87] HL=+0.00 McNemar p_holm=0.5 (b=2,c=0) Wilc p_holm=0.625 flips(W/L/T)=3/2/27

## E3 Advisor Summary (`artifacts/e3_scoreboard.md` & `artifacts/e3_calibration.json`)

- Offline mode: `True` (live_api_calls=`0`)
- Wilson LCB95: `0.7575`, ECE: `0.062`, Brier: `0.0046`, AUROC: `1.0`
- FX-04A/B 6-permutation pair consistency: `1.0`, flip_rate: `0.0`

| variant_id         |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:-------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| PACE_CONTROL       |      32 |        100 |       4 |        99.65 |       99.72 |          47.4 |           0.3 |           0.4 |         0   |        0 |
| V4B_HYBRID_ADV_ON  |      32 |        100 |       4 |        99.65 |       99.72 |          44.8 |           9.2 |          11.2 |         0.4 |        0 |
| V4A_HYBRID_ADV_OFF |      32 |        100 |       4 |        99.64 |       99.72 |          42.5 |           0.3 |           0.3 |         0   |        0 |
PACE_CONTROL vs V4A_HYBRID_ADV_OFF: Δscore=+0.01 95%BCa[-0.00,+0.02] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.75 flips(W/L/T)=4/1/27
V4B_HYBRID_ADV_ON vs V4A_HYBRID_ADV_OFF: Δscore=+0.00 95%BCa[+0.00,+0.02] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=1/0/31

## E5 Holdout Ensemble Summary (`artifacts/e5_scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V3_SWARM_COORD    |      32 |     100    |       4 |        99.65 |       99.72 |          65.2 |           0.2 |           0.4 |         0   |        0 |
| V2_RHC_ASTAR      |      32 |     100    |       4 |        99.64 |       99.72 |          53.7 |           0.2 |           0.3 |         0   |        0 |
| V2_SEARCH_HORIZON |      32 |     100    |       4 |        99.64 |       99.72 |          54.9 |           0.2 |           0.3 |         0   |        0 |
| V4B_HYBRID_ADV_ON |      32 |     100    |       4 |        99.64 |       99.72 |          79.6 |          14.2 |          20.8 |         0.4 |        0 |
| V1_RULES_FSM#AA1  |      32 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0.1 |           0.1 |         0   |        0 |
| V1_RULES_FSM#AA2  |      32 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0.1 |           0.1 |         0   |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/32
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=+4.93 95%BCa[-0.02,+14.87] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=3/2/27
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=+4.93 95%BCa[-0.02,+14.87] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=3/2/27
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=+4.93 95%BCa[-0.02,+14.87] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=3/2/27
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=+4.93 95%BCa[-0.02,+14.87] HL=+0.00 McNemar p_holm=1 (b=2,c=0) Wilc p_holm=1 flips(W/L/T)=3/2/27

## E5 Full N=480 CRN Selection Benchmark (`runs/go_ready/e5_n480/scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V3_SWARM_COORD    |     480 |     100    |       4 |        99.64 |       99.72 |          54.5 |           0.3 |           0.4 |           0 |        0 |
| V2_RHC_ASTAR      |     480 |     100    |       4 |        99.63 |       99.72 |          53.5 |           0.2 |           0.3 |           0 |        0 |
| V2_SEARCH_HORIZON |     480 |     100    |       4 |        99.63 |       99.72 |          54.9 |           0.2 |           0.3 |           0 |        0 |
| V4B_HYBRID_ADV_ON |     480 |     100    |       4 |        99.63 |       99.72 |          67.1 |          13.8 |          21.5 |           6 |        0 |
| V1_RULES_FSM#AA1  |     480 |      97.92 |       4 |        98.01 |       99.72 |           0.1 |           0.1 |           0.1 |           0 |        0 |
| V1_RULES_FSM#AA2  |     480 |      97.92 |       4 |        98.01 |       99.72 |           0.1 |           0.1 |           0.1 |           0 |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/480
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=+1.62 95%BCa[+0.79,+2.93] HL=+0.00 McNemar p_holm=0.009766 (b=10,c=0) Wilc p_holm=1 flips(W/L/T)=47/47/386
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=+1.62 95%BCa[+0.79,+2.93] HL=+0.00 McNemar p_holm=0.009766 (b=10,c=0) Wilc p_holm=1 flips(W/L/T)=47/47/386
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=+1.62 95%BCa[+0.80,+2.93] HL=+0.00 McNemar p_holm=0.009766 (b=10,c=0) Wilc p_holm=1 flips(W/L/T)=47/46/387
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=+1.62 95%BCa[+0.79,+2.93] HL=+0.00 McNemar p_holm=0.009766 (b=10,c=0) Wilc p_holm=1 flips(W/L/T)=46/48/386
