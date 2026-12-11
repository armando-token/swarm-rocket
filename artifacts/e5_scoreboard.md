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
