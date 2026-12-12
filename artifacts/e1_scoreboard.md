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

