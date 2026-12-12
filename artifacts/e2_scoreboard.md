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
