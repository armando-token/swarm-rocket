# Swarm-rocket Pre-Event Go-Ready Report

- **Generated UTC**: `2026-12-12T05:29:39Z`
- **Repository**: `/home/user/swarm-rocket` (isolated from `/home/user` `rhi_sim`)
- **Offline Flags**: `ADVISOR_ENABLED=false`, `ASYNC_FABLE=false`, `DURABLE_API_ENABLED=false`

## Go-Ready Checklist (`MEGAPLAN_SWARM_ROCKET.md` §E)

- [x] `/home/user/swarm-rocket` cold sync (`uv sync --frozen --offline`) verified in 2/2 clean checkouts (`/tmp/cold_run_1`, `/tmp/cold_run_2`).
- [x] `V1_RULES_FSM` + `verify_action` + `DurableLedger` run 100% offline with 0 double commits.
- [x] E1 (`V1_RULES_FSM`, `V2_RHC_ASTAR`, `V2_SEARCH_HORIZON` + `ResidentMILPDaemon` RSS & 5/5 determinism) and E2 (`V1_RULES_FSM`, `V3_SWARM_COORD`) completed with scoreboards archived.
- [x] E3 (`V4A_HYBRID_ADV_OFF`, `V4B_HYBRID_ADV_ON`, `PACE_CONTROL`) and FX-01..FX-11 offline calibration (`26/26` fixtures passed, Claude 5.x `2026-10-21` validated, B11–B12 closed).
- [x] E5 ensemble (`e5_ensemble` + `N=480` CRN `selection_benchmark` across `S1..S8` with `--aa-control`) completed on unsealed holdout (`/tmp/holdout_go_ready`, cleaned up on exit).
- [x] `<10s` rollback drill (`PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false bash scripts/rollback.sh --verify-only`) completed in `1s`.
- [x] Package blacklist & `rhi_sim` isolation verified: `BLACKLIST_AND_ISOLATION_OK`.

## Cold Repeatability (2/2 Consecutive Clean Checkouts)

- `Scenario A (seed=42, V1_RULES_FSM)`: `final_milestone == 4`, `success == True`, identical SHA-256 `e84cc96d9f6f13b73601914074c03ce246b541e3470c4d840ff2a68c00a8ec99`
- `Scenario A (seed=42, V2_RHC_ASTAR)`: `final_milestone == 4`, `success == True`, identical SHA-256 `c3345e8ee58cf66a2300786e0bb20a33fb557c75ca421aeb07119f32ad3faa07`

## E1 Policy Summary (`artifacts/e1_scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V1_RULES_FSM      |     256 |        100 |       4 |        99.65 |       99.72 |           0.1 |           0.1 |           0.1 |           0 |        0 |
| V2_RHC_ASTAR      |     256 |        100 |       4 |        99.63 |       99.72 |          15.4 |           0.3 |          23   |           0 |        0 |
| V2_SEARCH_HORIZON |     256 |        100 |       4 |        99.63 |       99.72 |          15.4 |           0.3 |          22.4 |           0 |        0 |
V2_RHC_ASTAR vs V1_RULES_FSM: Δscore=-0.02 95%BCa[-0.03,-0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.00395 flips(W/L/T)=4/20/104
V2_SEARCH_HORIZON vs V1_RULES_FSM: Δscore=-0.02 95%BCa[-0.03,-0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.00395 flips(W/L/T)=4/20/104

### Per-Scenario Breakdown
| scenario_id            | variant_id        |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM      |      32 |        100 |        99.72 |           0   |           0.1 |           0.1 |
| S1_TURN_MISSION        | V2_RHC_ASTAR      |      32 |        100 |        99.72 |           0.2 |           0.4 |           0.1 |
| S1_TURN_MISSION        | V2_SEARCH_HORIZON |      32 |        100 |        99.72 |           0.2 |           0.3 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM      |      32 |        100 |        99.89 |           0   |           0.1 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_RHC_ASTAR      |      32 |        100 |        99.88 |           0.2 |           0.6 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_SEARCH_HORIZON |      32 |        100 |        99.88 |           0.2 |           0.6 |           0.1 |
| S3_IND_MAINT           | V2_RHC_ASTAR      |      32 |        100 |        99.32 |           9.6 |          22.9 |          16.9 |
| S3_IND_MAINT           | V2_SEARCH_HORIZON |      32 |        100 |        99.32 |           9.9 |          21.9 |          17.4 |
| S3_IND_MAINT           | V1_RULES_FSM      |      32 |        100 |        99.31 |           0.1 |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM      |      32 |        100 |        99.61 |           0   |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V2_RHC_ASTAR      |      32 |        100 |        99.61 |           0.2 |           0.4 |           0.1 |
| S4_PARTIAL_OBS         | V2_SEARCH_HORIZON |      32 |        100 |        99.61 |           0.2 |           0.4 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM      |      32 |        100 |        99.36 |           0.1 |           0.2 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V2_RHC_ASTAR      |      32 |        100 |        99.21 |          13   |          36.4 |          20   |
| S5_HIDDEN_BREAKDOWN    | V2_SEARCH_HORIZON |      32 |        100 |        99.21 |          13.3 |          44.5 |          23.4 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM      |      32 |        100 |        99.86 |           0.1 |           0.1 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_RHC_ASTAR      |      32 |        100 |        99.86 |           0.2 |           0.6 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_SEARCH_HORIZON |      32 |        100 |        99.86 |           0.3 |           0.5 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM      |      32 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_RHC_ASTAR      |      32 |        100 |        99.72 |           0.3 |           0.6 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_SEARCH_HORIZON |      32 |        100 |        99.72 |           0.3 |           0.7 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM      |      32 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_RHC_ASTAR      |      32 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_SEARCH_HORIZON |      32 |        100 |        99.72 |           0.3 |           0.6 |           0.1 |

### ResidentMILPDaemon (`highspy==1.16.1`) RSS & 5/5 Determinism
- `active_backend`: `highspy`
- `warmup_ms`: `37.598` ms · `warm_p95_ms`: `38.237` ms
- `deterministic_5_of_5`: `True` (`first_action=PRODUCE_MAIN`)
- `peak_rss_mb`: `84.88` MiB

## E2 Topology Summary (`artifacts/e2_scoreboard.md`)

| variant_id     |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:---------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V1_RULES_FSM   |      32 |        100 |       4 |        99.65 |       99.72 |           0.2 |           0.1 |           0.6 |           0 |        0 |
| V3_SWARM_COORD |      32 |        100 |       4 |        99.63 |       99.72 |          50.8 |           0.5 |          43.1 |           0 |        0 |
V3_SWARM_COORD vs V1_RULES_FSM: Δscore=-0.02 95%BCa[-0.06,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.07812 flips(W/L/T)=1/7/24

### Per-Scenario Breakdown
| scenario_id            | variant_id     |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:---------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM   |       4 |        100 |        99.72 |           0.1 |           0.2 |           0.1 |
| S1_TURN_MISSION        | V3_SWARM_COORD |       4 |        100 |        99.72 |           0.4 |           0.8 |           0.4 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM   |       4 |        100 |        99.89 |           0.1 |           0.1 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V3_SWARM_COORD |       4 |        100 |        99.86 |           0.4 |           0.7 |           0.2 |
| S3_IND_MAINT           | V3_SWARM_COORD |       4 |        100 |        99.32 |          20.4 |          44.2 |          63.1 |
| S3_IND_MAINT           | V1_RULES_FSM   |       4 |        100 |        99.31 |           0.1 |           0.2 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM   |       4 |        100 |        99.61 |           0.1 |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V3_SWARM_COORD |       4 |        100 |        99.61 |           0.3 |           0.6 |           0.2 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM   |       4 |        100 |        99.36 |           0.1 |           0.8 |           0.2 |
| S5_HIDDEN_BREAKDOWN    | V3_SWARM_COORD |       4 |        100 |        99.21 |          19.5 |          58   |          24.8 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM   |       4 |        100 |        99.86 |           0.1 |           1   |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V3_SWARM_COORD |       4 |        100 |        99.86 |           0.5 |           0.7 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM   |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V3_SWARM_COORD |       4 |        100 |        99.72 |           0.5 |           0.9 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM   |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V3_SWARM_COORD |       4 |        100 |        99.72 |           0.5 |           0.7 |           0.2 |

## E3 Advisor Summary (`artifacts/e3_scoreboard.md` & `artifacts/e3_calibration.json`)

- Offline mode: `True` (live_api_calls=`0`)
- Wilson LCB95: `0.8713`, ECE: `0.0649`, Brier: `0.0048`, AUROC: `1.0`
- FX-04A/B 6-permutation pair consistency: `1.0`, flip_rate: `0.0`

| variant_id         |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:-------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| PACE_CONTROL       |      32 |        100 |       4 |        99.65 |       99.72 |          26.1 |           0.5 |          35.3 |         0   |        0 |
| V4A_HYBRID_ADV_OFF |      32 |        100 |       4 |        99.63 |       99.72 |          27.5 |           0.5 |          39.3 |         0   |        0 |
| V4B_HYBRID_ADV_ON  |      32 |        100 |       4 |        99.63 |       99.72 |          38.9 |           9.9 |          40.2 |         0.4 |        0 |
PACE_CONTROL vs V4A_HYBRID_ADV_OFF: Δscore=+0.02 95%BCa[+0.00,+0.06] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.7188 flips(W/L/T)=3/5/24
V4B_HYBRID_ADV_ON vs V4A_HYBRID_ADV_OFF: Δscore=-0.00 95%BCa[-0.00,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.25 flips(W/L/T)=0/4/28

### Per-Scenario Breakdown
| scenario_id            | variant_id         |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:-------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | PACE_CONTROL       |       4 |        100 |        99.72 |           0.5 |           1.1 |           0.6 |
| S1_TURN_MISSION        | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.72 |           0.4 |           0.6 |           0.2 |
| S1_TURN_MISSION        | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.72 |          10.3 |          13.8 |           8.2 |
| S2_WALLCLOCK_DRIFT     | PACE_CONTROL       |       4 |        100 |        99.86 |           0.4 |           1.4 |           0.4 |
| S2_WALLCLOCK_DRIFT     | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.86 |           0.4 |           0.8 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.85 |           9.7 |          16.5 |          25   |
| S3_IND_MAINT           | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.32 |          20.4 |          37.8 |          28.2 |
| S3_IND_MAINT           | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.32 |          25.5 |          40.9 |          43.6 |
| S3_IND_MAINT           | PACE_CONTROL       |       4 |        100 |        99.31 |          18.3 |          29.4 |          33.1 |
| S4_PARTIAL_OBS         | PACE_CONTROL       |       4 |        100 |        99.61 |           0.5 |           0.9 |           0.3 |
| S4_PARTIAL_OBS         | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.61 |           0.3 |           0.7 |           0.2 |
| S4_PARTIAL_OBS         | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.61 |           8.8 |          18   |          16.4 |
| S5_HIDDEN_BREAKDOWN    | PACE_CONTROL       |       4 |        100 |        99.36 |          18.3 |          38.3 |          24.2 |
| S5_HIDDEN_BREAKDOWN    | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.21 |          22.2 |          45.8 |          27.9 |
| S5_HIDDEN_BREAKDOWN    | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.21 |          24.6 |          56.8 |          37.6 |
| S6_HIDDEN_REV_CONFLICT | PACE_CONTROL       |       4 |        100 |        99.86 |           0.4 |           1.1 |           0.3 |
| S6_HIDDEN_REV_CONFLICT | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.86 |           0.4 |           0.7 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.86 |           8.9 |          16.5 |           9.1 |
| S7_HIDDEN_ACK_IFACE    | PACE_CONTROL       |       4 |        100 |        99.72 |           0.6 |           0.9 |           0.4 |
| S7_HIDDEN_ACK_IFACE    | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.72 |           0.5 |           1.2 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.72 |          10.9 |          14.2 |          15.1 |
| S8_HIDDEN_RESERVE_ONLY | PACE_CONTROL       |       4 |        100 |        99.72 |           0.5 |           0.8 |           0.3 |
| S8_HIDDEN_RESERVE_ONLY | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.72 |           0.4 |           0.6 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.72 |           9.1 |          14.8 |          15.7 |

## E5 Holdout Ensemble Summary (`artifacts/e5_scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V1_RULES_FSM#AA1  |      32 |        100 |       4 |        99.65 |       99.72 |           0.6 |           0.1 |           0.3 |         0   |        0 |
| V1_RULES_FSM#AA2  |      32 |        100 |       4 |        99.65 |       99.72 |           0.2 |           0.1 |           0.5 |         0   |        0 |
| V2_RHC_ASTAR      |      32 |        100 |       4 |        99.63 |       99.72 |          34.6 |           0.3 |          44.5 |         0   |        0 |
| V2_SEARCH_HORIZON |      32 |        100 |       4 |        99.63 |       99.72 |          26.6 |           0.3 |          47.1 |         0   |        0 |
| V3_SWARM_COORD    |      32 |        100 |       4 |        99.63 |       99.72 |          30.8 |           0.5 |          36.4 |         0   |        0 |
| V4B_HYBRID_ADV_ON |      32 |        100 |       4 |        99.63 |       99.72 |          90.4 |          16   |          67.2 |         0.4 |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/32
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=-0.02 95%BCa[-0.06,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.3516 flips(W/L/T)=1/7/24
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=-0.02 95%BCa[-0.06,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.3516 flips(W/L/T)=1/7/24
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=-0.02 95%BCa[-0.06,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.3516 flips(W/L/T)=1/7/24
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=-0.02 95%BCa[-0.06,-0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.3516 flips(W/L/T)=1/7/24

### Per-Scenario Breakdown
| scenario_id            | variant_id        |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM#AA1  |       4 |        100 |        99.72 |           0.1 |           0.1 |           4.6 |
| S1_TURN_MISSION        | V1_RULES_FSM#AA2  |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S1_TURN_MISSION        | V2_RHC_ASTAR      |       4 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S1_TURN_MISSION        | V2_SEARCH_HORIZON |       4 |        100 |        99.72 |           0.3 |           0.6 |           0.1 |
| S1_TURN_MISSION        | V3_SWARM_COORD    |       4 |        100 |        99.72 |           0.5 |           0.9 |           1.6 |
| S1_TURN_MISSION        | V4B_HYBRID_ADV_ON |       4 |        100 |        99.72 |          18   |          22.3 |          29   |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA1  |       4 |        100 |        99.89 |           0.1 |           0.3 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA2  |       4 |        100 |        99.89 |           0.1 |           2   |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_RHC_ASTAR      |       4 |        100 |        99.87 |           0.3 |           0.7 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_SEARCH_HORIZON |       4 |        100 |        99.87 |           0.3 |           0.6 |           0.2 |
| S2_WALLCLOCK_DRIFT     | V3_SWARM_COORD    |       4 |        100 |        99.86 |           0.4 |           0.6 |           0.2 |
| S2_WALLCLOCK_DRIFT     | V4B_HYBRID_ADV_ON |       4 |        100 |        99.85 |          11.4 |          25.9 |          25.4 |
| S3_IND_MAINT           | V2_RHC_ASTAR      |       4 |        100 |        99.32 |          18   |          40.4 |          42.9 |
| S3_IND_MAINT           | V2_SEARCH_HORIZON |       4 |        100 |        99.32 |          17.2 |          43.2 |          32.3 |
| S3_IND_MAINT           | V3_SWARM_COORD    |       4 |        100 |        99.32 |          16.2 |          31.6 |          30.8 |
| S3_IND_MAINT           | V4B_HYBRID_ADV_ON |       4 |        100 |        99.32 |          27.3 |          47.8 |          49   |
| S3_IND_MAINT           | V1_RULES_FSM#AA1  |       4 |        100 |        99.31 |           0.1 |           0.2 |           0.2 |
| S3_IND_MAINT           | V1_RULES_FSM#AA2  |       4 |        100 |        99.31 |           0.1 |           0.2 |           0.2 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA1  |       4 |        100 |        99.61 |           0.1 |           0.1 |           0.2 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA2  |       4 |        100 |        99.61 |           0.1 |           0.8 |           0.1 |
| S4_PARTIAL_OBS         | V2_RHC_ASTAR      |       4 |        100 |        99.61 |           0.2 |           0.5 |           0.1 |
| S4_PARTIAL_OBS         | V2_SEARCH_HORIZON |       4 |        100 |        99.61 |           0.2 |           0.5 |           0.1 |
| S4_PARTIAL_OBS         | V3_SWARM_COORD    |       4 |        100 |        99.61 |           0.3 |           0.8 |           0.2 |
| S4_PARTIAL_OBS         | V4B_HYBRID_ADV_ON |       4 |        100 |        99.61 |           8.6 |          25.7 |          24.9 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA1  |       4 |        100 |        99.36 |           0.1 |           0.3 |           0.2 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA2  |       4 |        100 |        99.36 |           0.1 |           0.2 |           0.2 |
| S5_HIDDEN_BREAKDOWN    | V2_RHC_ASTAR      |       4 |        100 |        99.21 |          23.2 |          60   |          33.8 |
| S5_HIDDEN_BREAKDOWN    | V2_SEARCH_HORIZON |       4 |        100 |        99.21 |          21.7 |          62.8 |          26   |
| S5_HIDDEN_BREAKDOWN    | V3_SWARM_COORD    |       4 |        100 |        99.21 |          23.2 |          56   |          35.2 |
| S5_HIDDEN_BREAKDOWN    | V4B_HYBRID_ADV_ON |       4 |        100 |        99.21 |          28.5 |          82.9 |          99   |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA1  |       4 |        100 |        99.86 |           0.1 |           0.2 |           1   |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA2  |       4 |        100 |        99.86 |           0.1 |           0.1 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_RHC_ASTAR      |       4 |        100 |        99.86 |           0.3 |           2.3 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V2_SEARCH_HORIZON |       4 |        100 |        99.86 |           0.4 |           4.1 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V3_SWARM_COORD    |       4 |        100 |        99.86 |           0.5 |           1.2 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V4B_HYBRID_ADV_ON |       4 |        100 |        99.86 |          16.2 |          53.3 |          92.3 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA1  |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA2  |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_RHC_ASTAR      |       4 |        100 |        99.72 |           0.4 |           1.2 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V2_SEARCH_HORIZON |       4 |        100 |        99.72 |           0.3 |           0.6 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V3_SWARM_COORD    |       4 |        100 |        99.72 |           0.4 |           1   |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V4B_HYBRID_ADV_ON |       4 |        100 |        99.72 |          17.1 |          22.7 |          19.4 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA1  |       4 |        100 |        99.72 |           0.1 |           0.2 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA2  |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_RHC_ASTAR      |       4 |        100 |        99.72 |           0.3 |           0.4 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_SEARCH_HORIZON |       4 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V3_SWARM_COORD    |       4 |        100 |        99.72 |           0.4 |           1.2 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V4B_HYBRID_ADV_ON |       4 |        100 |        99.72 |          12.1 |          17.9 |          15.7 |

## E5 Full N=480 CRN Selection Benchmark (`runs/go_ready/e5_n480/scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V2_RHC_ASTAR      |     480 |        100 |       4 |        99.64 |       99.72 |          31   |           0.4 |          48.7 |           0 |        0 |
| V2_SEARCH_HORIZON |     480 |        100 |       4 |        99.64 |       99.72 |          30.5 |           0.4 |          50.7 |           0 |        0 |
| V3_SWARM_COORD    |     480 |        100 |       4 |        99.64 |       99.72 |          31.3 |           0.5 |          50.3 |           0 |        0 |
| V4B_HYBRID_ADV_ON |     480 |        100 |       4 |        99.64 |       99.72 |          58.5 |          15.1 |          71   |           6 |        0 |
| V1_RULES_FSM#AA1  |     480 |        100 |       4 |        99.63 |       99.72 |           0.2 |           0.1 |           1   |           0 |        0 |
| V1_RULES_FSM#AA2  |     480 |        100 |       4 |        99.63 |       99.72 |           0.2 |           0.1 |           1.5 |           0 |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/480
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=+0.01 95%BCa[+0.00,+0.03] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=56/96/328
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=+0.01 95%BCa[+0.00,+0.03] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=56/96/328
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=+0.01 95%BCa[+0.00,+0.02] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=56/96/328
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=+0.01 95%BCa[-0.00,+0.02] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=56/96/328

### Per-Scenario Breakdown
| scenario_id            | variant_id        |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM#AA1  |      60 |        100 |        99.72 |           0.1 |           0.2 |           0.2 |
| S1_TURN_MISSION        | V1_RULES_FSM#AA2  |      60 |        100 |        99.72 |           0.1 |           0.2 |           0.2 |
| S1_TURN_MISSION        | V2_RHC_ASTAR      |      60 |        100 |        99.72 |           0.3 |           2.5 |           0.2 |
| S1_TURN_MISSION        | V2_SEARCH_HORIZON |      60 |        100 |        99.72 |           0.3 |           1.1 |           0.2 |
| S1_TURN_MISSION        | V3_SWARM_COORD    |      60 |        100 |        99.72 |           0.5 |           1.1 |           0.2 |
| S1_TURN_MISSION        | V4B_HYBRID_ADV_ON |      60 |        100 |        99.72 |          13.1 |          31.3 |          35.7 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA1  |      60 |        100 |        99.89 |           0.1 |           0.2 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA2  |      60 |        100 |        99.89 |           0.1 |           0.2 |           0.2 |
| S2_WALLCLOCK_DRIFT     | V2_RHC_ASTAR      |      60 |        100 |        99.88 |           0.3 |           1.1 |           0.2 |
| S2_WALLCLOCK_DRIFT     | V2_SEARCH_HORIZON |      60 |        100 |        99.88 |           0.3 |           1.4 |           0.2 |
| S2_WALLCLOCK_DRIFT     | V3_SWARM_COORD    |      60 |        100 |        99.87 |           0.4 |           1   |           0.2 |
| S2_WALLCLOCK_DRIFT     | V4B_HYBRID_ADV_ON |      60 |        100 |        99.85 |          11.5 |          34.5 |          26.3 |
| S3_IND_MAINT           | V2_RHC_ASTAR      |      60 |        100 |        99.28 |          22.4 |          73.4 |          41.7 |
| S3_IND_MAINT           | V2_SEARCH_HORIZON |      60 |        100 |        99.28 |          21.5 |          69.7 |          40.5 |
| S3_IND_MAINT           | V3_SWARM_COORD    |      60 |        100 |        99.28 |          23   |          70.3 |          43.1 |
| S3_IND_MAINT           | V4B_HYBRID_ADV_ON |      60 |        100 |        99.28 |          28.8 |         102.2 |          78.8 |
| S3_IND_MAINT           | V1_RULES_FSM#AA1  |      60 |        100 |        99.25 |           0.1 |           2.8 |           0.2 |
| S3_IND_MAINT           | V1_RULES_FSM#AA2  |      60 |        100 |        99.25 |           0.1 |           4.4 |           0.2 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA1  |      60 |        100 |        99.61 |           0.1 |           0.6 |           0.2 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA2  |      60 |        100 |        99.61 |           0.1 |           0.2 |           0.1 |
| S4_PARTIAL_OBS         | V2_RHC_ASTAR      |      60 |        100 |        99.61 |           0.3 |           1.9 |           0.2 |
| S4_PARTIAL_OBS         | V2_SEARCH_HORIZON |      60 |        100 |        99.61 |           0.3 |           2   |           0.2 |
| S4_PARTIAL_OBS         | V3_SWARM_COORD    |      60 |        100 |        99.61 |           0.4 |           1.4 |           0.2 |
| S4_PARTIAL_OBS         | V4B_HYBRID_ADV_ON |      60 |        100 |        99.61 |          12.2 |          50   |          27.1 |
| S5_HIDDEN_BREAKDOWN    | V2_RHC_ASTAR      |      60 |        100 |        99.33 |          22.8 |          79.3 |          35.7 |
| S5_HIDDEN_BREAKDOWN    | V2_SEARCH_HORIZON |      60 |        100 |        99.33 |          22.8 |          59.6 |          36.7 |
| S5_HIDDEN_BREAKDOWN    | V3_SWARM_COORD    |      60 |        100 |        99.33 |          22.4 |          66.4 |          38.3 |
| S5_HIDDEN_BREAKDOWN    | V4B_HYBRID_ADV_ON |      60 |        100 |        99.33 |          28.3 |          92.5 |          69   |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA1  |      60 |        100 |        99.24 |           0.1 |           2.8 |           0.2 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA2  |      60 |        100 |        99.24 |           0.1 |           2.6 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA1  |      60 |        100 |        99.86 |           0.1 |           0.4 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA2  |      60 |        100 |        99.86 |           0.1 |           0.9 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V2_RHC_ASTAR      |      60 |        100 |        99.86 |           0.4 |           2.7 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V2_SEARCH_HORIZON |      60 |        100 |        99.86 |           0.4 |           4.5 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V3_SWARM_COORD    |      60 |        100 |        99.86 |           0.5 |           1.2 |           0.2 |
| S6_HIDDEN_REV_CONFLICT | V4B_HYBRID_ADV_ON |      60 |        100 |        99.86 |          14.5 |          39.1 |          32.1 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA1  |      60 |        100 |        99.72 |           0.1 |           0.3 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA2  |      60 |        100 |        99.72 |           0.1 |           1.3 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V2_RHC_ASTAR      |      60 |        100 |        99.72 |           0.4 |           1.5 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V2_SEARCH_HORIZON |      60 |        100 |        99.72 |           0.4 |           3.7 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V3_SWARM_COORD    |      60 |        100 |        99.72 |           0.5 |           0.8 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V4B_HYBRID_ADV_ON |      60 |        100 |        99.72 |          15.6 |          48.5 |          33   |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA1  |      60 |        100 |        99.72 |           0.1 |           0.2 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA2  |      60 |        100 |        99.72 |           0.1 |           0.3 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V2_RHC_ASTAR      |      60 |        100 |        99.72 |           0.3 |           1.7 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V2_SEARCH_HORIZON |      60 |        100 |        99.72 |           0.3 |           0.9 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V3_SWARM_COORD    |      60 |        100 |        99.72 |           0.4 |           1.1 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V4B_HYBRID_ADV_ON |      60 |        100 |        99.72 |          14.3 |          44.7 |          36.3 |

## V2 Repair & Improvement Addendum

- **Bakeoff #1 (`artifacts/bakeoff1_s10_s11.md`)**: `S10` (`M=6`) parallel `HiGHS RTN MILP (H=6)` achieves `3.02x` vs `V1` (`93.50` vs `31.00`, `warm_p95 = 11.46 ms`); `S11` sequential `V3_SWARM_COORD` achieves `46.00` vs `single-async` `18.50`.
- **Bakeoff #2 & Playbook (`artifacts/ALGORITHM_PLAYBOOK.md`)**: `S12_FRONTIER_2D` (`N=20` CRN seeds) `prop_peglite_cbba` (`100%` completion, `mean_score = 104462.66`, `0.0%` Max-Q violations, `p_Holm = 2.86e-06 < 0.05` vs `naive_baseline`).
- **Live `jev-1.14.0` Calibration (`artifacts/e3_live_calibration.json`)**: `34` live calls against `api.typesafe.ai` (`schema_valid_rate = 1.0`, `21/22` accuracy, `auroc = 1.0`, `brier = 0.0247`, `rtt_p50 = 147.21 ms`, `rtt_p95 = 171.22 ms`, `fx04_permutations` `pair_consistency = 1.0`, `flip_rate = 0.0`).
- **Live Drills**: WS/HTTP contract drift drill (`rev`/`cycle`/`ts_ms`, `energy_mj`/`fuel_t`, lost ACKs, `409`/`422`) passed with `0` double commits; `V2 -> kill -9 -> V1` SQLite WAL rollback drill passed in `< 10 s` (`0` duplicate effects).
