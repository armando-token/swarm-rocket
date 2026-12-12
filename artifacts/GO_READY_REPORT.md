# Swarm-rocket Pre-Event Go-Ready Report

- **Generated UTC**: `2026-12-12T02:31:25Z`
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
| V1_RULES_FSM      |     256 |        100 |       4 |        99.65 |       99.72 |           0.1 |           0   |           0.1 |           0 |        0 |
| V2_RHC_ASTAR      |     256 |        100 |       4 |        99.64 |       99.72 |          26.3 |           0.2 |          37.8 |           0 |        0 |
| V2_SEARCH_HORIZON |     256 |        100 |       4 |        99.64 |       99.72 |          26.5 |           0.2 |          40.1 |           0 |        0 |
V2_RHC_ASTAR vs V1_RULES_FSM: Δscore=-0.01 95%BCa[-0.04,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.9806 flips(W/L/T)=12/12/104
V2_SEARCH_HORIZON vs V1_RULES_FSM: Δscore=-0.01 95%BCa[-0.04,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.9806 flips(W/L/T)=12/12/104

### Per-Scenario Breakdown
| scenario_id            | variant_id        |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM      |      32 |        100 |        99.72 |           0   |           0.1 |           0.1 |
| S1_TURN_MISSION        | V2_RHC_ASTAR      |      32 |        100 |        99.72 |           0.2 |           0.3 |           0.1 |
| S1_TURN_MISSION        | V2_SEARCH_HORIZON |      32 |        100 |        99.72 |           0.2 |           0.3 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM      |      32 |        100 |        99.89 |           0   |           0.1 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_RHC_ASTAR      |      32 |        100 |        99.88 |           0.2 |           0.3 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_SEARCH_HORIZON |      32 |        100 |        99.88 |           0.2 |           0.3 |           0.1 |
| S3_IND_MAINT           | V2_RHC_ASTAR      |      32 |        100 |        99.37 |           9.3 |          44.1 |          28.7 |
| S3_IND_MAINT           | V2_SEARCH_HORIZON |      32 |        100 |        99.37 |           9.3 |          42.3 |          29   |
| S3_IND_MAINT           | V1_RULES_FSM      |      32 |        100 |        99.31 |           0.1 |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM      |      32 |        100 |        99.61 |           0   |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V2_RHC_ASTAR      |      32 |        100 |        99.61 |           0.2 |           0.3 |           0.1 |
| S4_PARTIAL_OBS         | V2_SEARCH_HORIZON |      32 |        100 |        99.61 |           0.2 |           0.3 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM      |      32 |        100 |        99.36 |           0.1 |           0.1 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V2_RHC_ASTAR      |      32 |        100 |        99.19 |           9.4 |          25.7 |          25.3 |
| S5_HIDDEN_BREAKDOWN    | V2_SEARCH_HORIZON |      32 |        100 |        99.19 |           9.4 |          31   |          24.7 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM      |      32 |        100 |        99.86 |           0   |           0.1 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_RHC_ASTAR      |      32 |        100 |        99.86 |           0.2 |           0.4 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_SEARCH_HORIZON |      32 |        100 |        99.86 |           0.2 |           0.4 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM      |      32 |        100 |        99.72 |           0   |           0.1 |           0   |
| S7_HIDDEN_ACK_IFACE    | V2_RHC_ASTAR      |      32 |        100 |        99.72 |           0.2 |           0.3 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_SEARCH_HORIZON |      32 |        100 |        99.72 |           0.2 |           0.3 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM      |      32 |        100 |        99.72 |           0   |           0.1 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_RHC_ASTAR      |      32 |        100 |        99.72 |           0.2 |           0.4 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_SEARCH_HORIZON |      32 |        100 |        99.72 |           0.2 |           0.3 |           0.1 |

### ResidentMILPDaemon (`highspy==1.16.1`) RSS & 5/5 Determinism
- `active_backend`: `highspy`
- `warmup_ms`: `22.233` ms · `warm_p95_ms`: `20.664` ms
- `deterministic_5_of_5`: `True` (`first_action=PRODUCE_MAIN`)
- `peak_rss_mb`: `84.91` MiB

## E2 Topology Summary (`artifacts/e2_scoreboard.md`)

| variant_id     |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:---------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V1_RULES_FSM   |      32 |        100 |       4 |        99.65 |       99.72 |           0.1 |           0.1 |           0.1 |           0 |        0 |
| V3_SWARM_COORD |      32 |        100 |       4 |        99.63 |       99.72 |          72.6 |           0.4 |          63.4 |           0 |        0 |
V3_SWARM_COORD vs V1_RULES_FSM: Δscore=-0.02 95%BCa[-0.10,+0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=3/5/24

### Per-Scenario Breakdown
| scenario_id            | variant_id     |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:---------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM   |       4 |        100 |        99.72 |           0   |           0.2 |           0.1 |
| S1_TURN_MISSION        | V3_SWARM_COORD |       4 |        100 |        99.72 |           0.4 |           0.5 |           0.2 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM   |       4 |        100 |        99.89 |           0.1 |           0.1 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V3_SWARM_COORD |       4 |        100 |        99.86 |           0.4 |           0.7 |           0.2 |
| S3_IND_MAINT           | V3_SWARM_COORD |       4 |        100 |        99.38 |          19.5 |          82.4 |          91.5 |
| S3_IND_MAINT           | V1_RULES_FSM   |       4 |        100 |        99.31 |           0.1 |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM   |       4 |        100 |        99.61 |           0.1 |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V3_SWARM_COORD |       4 |        100 |        99.61 |           0.3 |           1   |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM   |       4 |        100 |        99.36 |           0.1 |           0.1 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V3_SWARM_COORD |       4 |        100 |        99.19 |          17.1 |          48.7 |          66.2 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM   |       4 |        100 |        99.86 |           0.1 |           0.1 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V3_SWARM_COORD |       4 |        100 |        99.86 |           0.3 |           1   |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM   |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V3_SWARM_COORD |       4 |        100 |        99.72 |           0.4 |           0.7 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM   |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V3_SWARM_COORD |       4 |        100 |        99.72 |           0.4 |           0.6 |           0.1 |

## E3 Advisor Summary (`artifacts/e3_scoreboard.md` & `artifacts/e3_calibration.json`)

- Offline mode: `True` (live_api_calls=`0`)
- Wilson LCB95: `0.8713`, ECE: `0.0649`, Brier: `0.0048`, AUROC: `1.0`
- FX-04A/B 6-permutation pair consistency: `1.0`, flip_rate: `0.0`

| variant_id         |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:-------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V4A_HYBRID_ADV_OFF |      32 |     100    |       4 |        99.63 |       99.72 |          43.5 |           0.3 |          50.4 |         0   |        0 |
| V4B_HYBRID_ADV_ON  |      32 |     100    |       4 |        99.63 |       99.72 |          41.3 |           9   |          68.3 |         0.4 |        0 |
| PACE_CONTROL       |      32 |      96.88 |       4 |        97.14 |       99.72 |          44.9 |           0.4 |          37.8 |         0   |        0 |
PACE_CONTROL vs V4A_HYBRID_ADV_OFF: Δscore=-2.50 95%BCa[-12.45,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=1) Wilc p_holm=0.1953 flips(W/L/T)=1/8/23
V4B_HYBRID_ADV_ON vs V4A_HYBRID_ADV_OFF: Δscore=-0.00 95%BCa[-0.00,-0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=0.1953 flips(W/L/T)=0/4/28

### Per-Scenario Breakdown
| scenario_id            | variant_id         |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:-------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | PACE_CONTROL       |       4 |        100 |        99.72 |           0.3 |           0.6 |           0.2 |
| S1_TURN_MISSION        | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S1_TURN_MISSION        | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.72 |           9.1 |          16.4 |          18.5 |
| S2_WALLCLOCK_DRIFT     | PACE_CONTROL       |       4 |        100 |        99.86 |           0.4 |           0.5 |           0.3 |
| S2_WALLCLOCK_DRIFT     | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.86 |           0.3 |           0.5 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.85 |           9.1 |          12   |          13.3 |
| S3_IND_MAINT           | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.38 |          16.5 |          71.9 |          50.8 |
| S3_IND_MAINT           | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.38 |          21.2 |          87.6 |          60.1 |
| S3_IND_MAINT           | PACE_CONTROL       |       4 |         75 |        79.39 |          17.8 |          90.2 |          51.9 |
| S4_PARTIAL_OBS         | PACE_CONTROL       |       4 |        100 |        99.61 |           0.3 |           0.4 |           0.2 |
| S4_PARTIAL_OBS         | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.61 |           0.2 |           0.5 |           0.1 |
| S4_PARTIAL_OBS         | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.61 |           7.3 |          17.3 |          14   |
| S5_HIDDEN_BREAKDOWN    | PACE_CONTROL       |       4 |        100 |        99.22 |          15.2 |          26.5 |          42.9 |
| S5_HIDDEN_BREAKDOWN    | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.19 |          16.3 |          41.6 |          44.8 |
| S5_HIDDEN_BREAKDOWN    | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.19 |          18   |          55   |          40.6 |
| S6_HIDDEN_REV_CONFLICT | PACE_CONTROL       |       4 |        100 |        99.86 |           0.4 |           0.6 |           0.3 |
| S6_HIDDEN_REV_CONFLICT | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.86 |           0.4 |           0.6 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.86 |           8.5 |          11.2 |          10.4 |
| S7_HIDDEN_ACK_IFACE    | PACE_CONTROL       |       4 |        100 |        99.72 |           0.5 |           0.9 |           0.3 |
| S7_HIDDEN_ACK_IFACE    | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.72 |           0.3 |           0.8 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.72 |           9.3 |          17.4 |          13   |
| S8_HIDDEN_RESERVE_ONLY | PACE_CONTROL       |       4 |        100 |        99.72 |           0.4 |           0.6 |           0.2 |
| S8_HIDDEN_RESERVE_ONLY | V4A_HYBRID_ADV_OFF |       4 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V4B_HYBRID_ADV_ON  |       4 |        100 |        99.72 |           8.5 |          14.4 |          10.3 |

## E5 Holdout Ensemble Summary (`artifacts/e5_scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V1_RULES_FSM#AA1  |      32 |        100 |       4 |        99.65 |       99.72 |           0.1 |           0.1 |           0.9 |         0   |        0 |
| V1_RULES_FSM#AA2  |      32 |        100 |       4 |        99.65 |       99.72 |           0.1 |           0.1 |           0.5 |         0   |        0 |
| V2_RHC_ASTAR      |      32 |        100 |       4 |        99.64 |       99.72 |          44.7 |           0.3 |          46.3 |         0   |        0 |
| V2_SEARCH_HORIZON |      32 |        100 |       4 |        99.64 |       99.72 |          44.1 |           0.2 |          50.7 |         0   |        0 |
| V3_SWARM_COORD    |      32 |        100 |       4 |        99.63 |       99.72 |          41.2 |           0.4 |          54.1 |         0   |        0 |
| V4B_HYBRID_ADV_ON |      32 |        100 |       4 |        99.63 |       99.72 |          72.4 |          13.1 |          80.3 |         0.4 |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/32
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=-0.01 95%BCa[-0.10,+0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=3/5/24
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=-0.01 95%BCa[-0.10,+0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=3/5/24
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=-0.02 95%BCa[-0.10,+0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=3/5/24
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=-0.02 95%BCa[-0.10,+0.01] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=3/5/24

### Per-Scenario Breakdown
| scenario_id            | variant_id        |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM#AA1  |       4 |        100 |        99.72 |           0   |           0.7 |           0.1 |
| S1_TURN_MISSION        | V1_RULES_FSM#AA2  |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S1_TURN_MISSION        | V2_RHC_ASTAR      |       4 |        100 |        99.72 |           0.3 |           0.4 |           0.1 |
| S1_TURN_MISSION        | V2_SEARCH_HORIZON |       4 |        100 |        99.72 |           0.2 |           0.4 |           0.1 |
| S1_TURN_MISSION        | V3_SWARM_COORD    |       4 |        100 |        99.72 |           0.3 |           0.6 |           1.3 |
| S1_TURN_MISSION        | V4B_HYBRID_ADV_ON |       4 |        100 |        99.72 |          13   |          27.8 |          15.1 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA1  |       4 |        100 |        99.89 |           0.1 |           0.1 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA2  |       4 |        100 |        99.89 |           0.1 |           6.8 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_RHC_ASTAR      |       4 |        100 |        99.87 |           0.2 |           0.3 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_SEARCH_HORIZON |       4 |        100 |        99.87 |           0.3 |           0.4 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V3_SWARM_COORD    |       4 |        100 |        99.86 |           0.3 |           1.4 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V4B_HYBRID_ADV_ON |       4 |        100 |        99.85 |          10.1 |          20.7 |          32.8 |
| S3_IND_MAINT           | V2_RHC_ASTAR      |       4 |        100 |        99.38 |          13.8 |          60.2 |          49.7 |
| S3_IND_MAINT           | V2_SEARCH_HORIZON |       4 |        100 |        99.38 |          12.7 |          59.6 |          59   |
| S3_IND_MAINT           | V3_SWARM_COORD    |       4 |        100 |        99.38 |          12.9 |          57.9 |          41.3 |
| S3_IND_MAINT           | V4B_HYBRID_ADV_ON |       4 |        100 |        99.38 |          22.9 |          98.8 |          92.5 |
| S3_IND_MAINT           | V1_RULES_FSM#AA1  |       4 |        100 |        99.31 |           0.1 |           0.3 |           0.1 |
| S3_IND_MAINT           | V1_RULES_FSM#AA2  |       4 |        100 |        99.31 |           0.1 |           0.4 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA1  |       4 |        100 |        99.61 |           0   |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA2  |       4 |        100 |        99.61 |           0.1 |           0.1 |           0.1 |
| S4_PARTIAL_OBS         | V2_RHC_ASTAR      |       4 |        100 |        99.61 |           0.2 |           0.3 |           0.1 |
| S4_PARTIAL_OBS         | V2_SEARCH_HORIZON |       4 |        100 |        99.61 |           0.2 |           0.4 |           0.1 |
| S4_PARTIAL_OBS         | V3_SWARM_COORD    |       4 |        100 |        99.61 |           0.2 |           1   |           0.1 |
| S4_PARTIAL_OBS         | V4B_HYBRID_ADV_ON |       4 |        100 |        99.61 |           9.5 |          22.2 |          27.1 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA1  |       4 |        100 |        99.36 |           0.1 |           0.9 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA2  |       4 |        100 |        99.36 |           0.1 |           0.6 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V2_RHC_ASTAR      |       4 |        100 |        99.19 |          21.3 |          43.7 |          40.9 |
| S5_HIDDEN_BREAKDOWN    | V2_SEARCH_HORIZON |       4 |        100 |        99.19 |          20   |          43.6 |          42.5 |
| S5_HIDDEN_BREAKDOWN    | V3_SWARM_COORD    |       4 |        100 |        99.19 |          19.7 |          53.9 |          42.4 |
| S5_HIDDEN_BREAKDOWN    | V4B_HYBRID_ADV_ON |       4 |        100 |        99.19 |          26.6 |          69.6 |          45.3 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA1  |       4 |        100 |        99.86 |           0.1 |           0.1 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA2  |       4 |        100 |        99.86 |           0.1 |           0.1 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_RHC_ASTAR      |       4 |        100 |        99.86 |           0.3 |           1   |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_SEARCH_HORIZON |       4 |        100 |        99.86 |           0.2 |           0.4 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V3_SWARM_COORD    |       4 |        100 |        99.86 |           0.4 |           1   |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V4B_HYBRID_ADV_ON |       4 |        100 |        99.86 |          13   |          20.3 |          38.1 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA1  |       4 |        100 |        99.72 |           0.1 |           0.2 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA2  |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_RHC_ASTAR      |       4 |        100 |        99.72 |           0.3 |           0.4 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_SEARCH_HORIZON |       4 |        100 |        99.72 |           0.2 |           0.4 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V3_SWARM_COORD    |       4 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V4B_HYBRID_ADV_ON |       4 |        100 |        99.72 |          13.9 |          28.8 |          28.4 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA1  |       4 |        100 |        99.72 |           0.1 |           2.4 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA2  |       4 |        100 |        99.72 |           0.1 |           0.1 |           0.4 |
| S8_HIDDEN_RESERVE_ONLY | V2_RHC_ASTAR      |       4 |        100 |        99.72 |           0.2 |           0.5 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_SEARCH_HORIZON |       4 |        100 |        99.72 |           0.2 |           0.9 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V3_SWARM_COORD    |       4 |        100 |        99.72 |           0.4 |           0.7 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V4B_HYBRID_ADV_ON |       4 |        100 |        99.72 |          10.6 |          17.8 |          25.3 |

## E5 Full N=480 CRN Selection Benchmark (`runs/go_ready/e5_n480/scoreboard.md`)

| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V1_RULES_FSM#AA1  |     480 |     100    |       4 |        99.63 |       99.72 |           0.1 |           0.1 |           0.7 |           0 |        0 |
| V1_RULES_FSM#AA2  |     480 |     100    |       4 |        99.63 |       99.72 |           0.1 |           0.1 |           0.4 |           0 |        0 |
| V2_RHC_ASTAR      |     480 |      98.75 |       4 |        98.63 |       99.72 |          57.6 |           0.3 |          65.5 |           0 |        0 |
| V2_SEARCH_HORIZON |     480 |      98.75 |       4 |        98.63 |       99.72 |          56.8 |           0.3 |          65.9 |           0 |        0 |
| V3_SWARM_COORD    |     480 |      98.75 |       4 |        98.63 |       99.72 |          58.2 |           0.4 |          74.7 |           0 |        0 |
| V4B_HYBRID_ADV_ON |     480 |      98.75 |       4 |        98.63 |       99.72 |          71.9 |          12.8 |          85.5 |           6 |        0 |
V1_RULES_FSM#AA2 vs V1_RULES_FSM#AA1: Δscore=+0.00 95%BCa[+0.00,+0.00] HL=+0.00 McNemar p_holm=1 (b=0,c=0) Wilc p_holm=1 flips(W/L/T)=0/0/480
V2_RHC_ASTAR vs V1_RULES_FSM#AA1: Δscore=-1.00 95%BCa[-2.15,-0.34] HL=+0.00 McNemar p_holm=0.1562 (b=0,c=6) Wilc p_holm=0.001968 flips(W/L/T)=32/101/347
V2_SEARCH_HORIZON vs V1_RULES_FSM#AA1: Δscore=-1.00 95%BCa[-2.15,-0.34] HL=+0.00 McNemar p_holm=0.1562 (b=0,c=6) Wilc p_holm=0.001968 flips(W/L/T)=32/101/347
V3_SWARM_COORD vs V1_RULES_FSM#AA1: Δscore=-1.00 95%BCa[-2.15,-0.35] HL=+0.00 McNemar p_holm=0.1562 (b=0,c=6) Wilc p_holm=0.001968 flips(W/L/T)=32/101/347
V4B_HYBRID_ADV_ON vs V1_RULES_FSM#AA1: Δscore=-1.00 95%BCa[-2.15,-0.35] HL=+0.00 McNemar p_holm=0.1562 (b=0,c=6) Wilc p_holm=0.0003713 flips(W/L/T)=32/101/347

### Per-Scenario Breakdown
| scenario_id            | variant_id        |   n_eps |   comp_pct |   mean_score |   warm_p50_ms |   warm_p95_ms |   cold_p95_ms |
|:-----------------------|:------------------|--------:|-----------:|-------------:|--------------:|--------------:|--------------:|
| S1_TURN_MISSION        | V1_RULES_FSM#AA1  |      60 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S1_TURN_MISSION        | V1_RULES_FSM#AA2  |      60 |        100 |        99.72 |           0.1 |           0.5 |           0.1 |
| S1_TURN_MISSION        | V2_RHC_ASTAR      |      60 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S1_TURN_MISSION        | V2_SEARCH_HORIZON |      60 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S1_TURN_MISSION        | V3_SWARM_COORD    |      60 |        100 |        99.72 |           0.3 |           0.8 |           0.2 |
| S1_TURN_MISSION        | V4B_HYBRID_ADV_ON |      60 |        100 |        99.72 |          12.7 |          23.8 |          48.3 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA1  |      60 |        100 |        99.89 |           0.1 |           0.1 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V1_RULES_FSM#AA2  |      60 |        100 |        99.89 |           0.1 |           0.1 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_RHC_ASTAR      |      60 |        100 |        99.88 |           0.3 |           0.7 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V2_SEARCH_HORIZON |      60 |        100 |        99.88 |           0.2 |           0.5 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V3_SWARM_COORD    |      60 |        100 |        99.87 |           0.3 |           0.7 |           0.1 |
| S2_WALLCLOCK_DRIFT     | V4B_HYBRID_ADV_ON |      60 |        100 |        99.85 |           9.8 |          27.2 |          26.5 |
| S3_IND_MAINT           | V2_RHC_ASTAR      |      60 |        100 |        99.27 |          18.4 |          93.1 |          76.8 |
| S3_IND_MAINT           | V2_SEARCH_HORIZON |      60 |        100 |        99.27 |          17.9 |          92.7 |          71.5 |
| S3_IND_MAINT           | V3_SWARM_COORD    |      60 |        100 |        99.27 |          18.7 |          99.3 |          76.3 |
| S3_IND_MAINT           | V4B_HYBRID_ADV_ON |      60 |        100 |        99.27 |          22.7 |         119   |         100.1 |
| S3_IND_MAINT           | V1_RULES_FSM#AA1  |      60 |        100 |        99.25 |           0.1 |           1.2 |           0.1 |
| S3_IND_MAINT           | V1_RULES_FSM#AA2  |      60 |        100 |        99.25 |           0.1 |           1.6 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA1  |      60 |        100 |        99.61 |           0.1 |           0.4 |           0.1 |
| S4_PARTIAL_OBS         | V1_RULES_FSM#AA2  |      60 |        100 |        99.61 |           0.1 |           0.4 |           0.1 |
| S4_PARTIAL_OBS         | V2_RHC_ASTAR      |      60 |        100 |        99.61 |           0.2 |           0.5 |           0.1 |
| S4_PARTIAL_OBS         | V2_SEARCH_HORIZON |      60 |        100 |        99.61 |           0.2 |           0.5 |           0.1 |
| S4_PARTIAL_OBS         | V3_SWARM_COORD    |      60 |        100 |        99.61 |           0.3 |           0.8 |           0.1 |
| S4_PARTIAL_OBS         | V4B_HYBRID_ADV_ON |      60 |        100 |        99.61 |          10.2 |          30.9 |          23   |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA1  |      60 |        100 |        99.24 |           0.1 |           0.9 |           0.2 |
| S5_HIDDEN_BREAKDOWN    | V1_RULES_FSM#AA2  |      60 |        100 |        99.24 |           0.1 |           0.3 |           0.1 |
| S5_HIDDEN_BREAKDOWN    | V2_RHC_ASTAR      |      60 |         90 |        91.26 |          19.4 |          52.4 |          56.4 |
| S5_HIDDEN_BREAKDOWN    | V2_SEARCH_HORIZON |      60 |         90 |        91.26 |          20   |          51   |          57.1 |
| S5_HIDDEN_BREAKDOWN    | V3_SWARM_COORD    |      60 |         90 |        91.26 |          20.3 |          59.6 |          56.8 |
| S5_HIDDEN_BREAKDOWN    | V4B_HYBRID_ADV_ON |      60 |         90 |        91.26 |          24.4 |          76.9 |          60.4 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA1  |      60 |        100 |        99.86 |           0.1 |           0.4 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V1_RULES_FSM#AA2  |      60 |        100 |        99.86 |           0.1 |           0.2 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_RHC_ASTAR      |      60 |        100 |        99.86 |           0.3 |           0.7 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V2_SEARCH_HORIZON |      60 |        100 |        99.86 |           0.3 |           0.8 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V3_SWARM_COORD    |      60 |        100 |        99.86 |           0.4 |           0.9 |           0.1 |
| S6_HIDDEN_REV_CONFLICT | V4B_HYBRID_ADV_ON |      60 |        100 |        99.86 |          11.1 |          34.8 |          20.8 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA1  |      60 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V1_RULES_FSM#AA2  |      60 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_RHC_ASTAR      |      60 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V2_SEARCH_HORIZON |      60 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S7_HIDDEN_ACK_IFACE    | V3_SWARM_COORD    |      60 |        100 |        99.72 |           0.4 |           0.9 |           0.2 |
| S7_HIDDEN_ACK_IFACE    | V4B_HYBRID_ADV_ON |      60 |        100 |        99.72 |          13.5 |          33.9 |          23.9 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA1  |      60 |        100 |        99.72 |           0.1 |           0.8 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V1_RULES_FSM#AA2  |      60 |        100 |        99.72 |           0.1 |           0.1 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_RHC_ASTAR      |      60 |        100 |        99.72 |           0.3 |           0.6 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V2_SEARCH_HORIZON |      60 |        100 |        99.72 |           0.3 |           0.5 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V3_SWARM_COORD    |      60 |        100 |        99.72 |           0.4 |           0.9 |           0.1 |
| S8_HIDDEN_RESERVE_ONLY | V4B_HYBRID_ADV_ON |      60 |        100 |        99.72 |          12.5 |          28.1 |          23.2 |

## V2 Repair & Improvement Addendum

- **Bakeoff #1 (`artifacts/bakeoff1_s10_s11.md`)**: `S10` (`M=6`) parallel `HiGHS RTN MILP (H=6)` achieves `3.02x` vs `V1` (`93.50` vs `31.00`, `warm_p95 = 11.46 ms`); `S11` sequential `V3_SWARM_COORD` achieves `46.00` vs `single-async` `18.50`.
- **Bakeoff #2 & Playbook (`artifacts/ALGORITHM_PLAYBOOK.md`)**: `S12_FRONTIER_2D` (`N=20` CRN seeds) `prop_peglite_cbba` (`100%` completion, `mean_score = 104462.66`, `0.0%` Max-Q violations, `p_Holm = 2.86e-06 < 0.05` vs `naive_baseline`).
- **Live `jev-1.14.0` Calibration (`artifacts/e3_live_calibration.json`)**: `34` live calls against `api.typesafe.ai` (`schema_valid_rate = 1.0`, `21/22` accuracy, `auroc = 1.0`, `brier = 0.0247`, `rtt_p50 = 147.21 ms`, `rtt_p95 = 171.22 ms`, `fx04_permutations` `pair_consistency = 1.0`, `flip_rate = 0.0`).
- **Live Drills**: WS/HTTP contract drift drill (`rev`/`cycle`/`ts_ms`, `energy_mj`/`fuel_t`, lost ACKs, `409`/`422`) passed with `0` double commits; `V2 -> kill -9 -> V1` SQLite WAL rollback drill passed in `< 10 s` (`0` duplicate effects).
