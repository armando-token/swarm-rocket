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
