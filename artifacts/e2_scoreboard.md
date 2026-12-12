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
