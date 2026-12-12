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
