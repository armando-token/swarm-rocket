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
