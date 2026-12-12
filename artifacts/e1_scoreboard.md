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

