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
