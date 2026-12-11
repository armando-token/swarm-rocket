| variant_id        |   n_eps |   comp_pct |   med_m |   mean_score |   med_score |   cold_p95_ms |   warm_p50_ms |   warm_p95_ms |   total_usd |   non_ok |
|:------------------|--------:|-----------:|--------:|-------------:|------------:|--------------:|--------------:|--------------:|------------:|---------:|
| V2_RHC_ASTAR      |     256 |     100    |       4 |        99.64 |       99.72 |          24.9 |           0.2 |           0.2 |           0 |        0 |
| V2_SEARCH_HORIZON |     256 |     100    |       4 |        99.64 |       99.72 |          25.8 |           0.1 |           0.2 |           0 |        0 |
| V1_RULES_FSM      |     256 |      93.75 |       4 |        94.71 |       99.72 |           0.1 |           0   |           0   |           0 |        0 |
V2_RHC_ASTAR vs V1_RULES_FSM: Δscore=+4.93 95%BCa[+2.43,+9.27] HL=+0.00 McNemar p_holm=0.01562 (b=8,c=0) Wilc p_holm=0.09378 flips(W/L/T)=12/8/108
V2_SEARCH_HORIZON vs V1_RULES_FSM: Δscore=+4.93 95%BCa[+2.43,+9.27] HL=+0.00 McNemar p_holm=0.01562 (b=8,c=0) Wilc p_holm=0.09378 flips(W/L/T)=12/8/108

### ResidentMILPDaemon (`highspy==1.16.1`) RSS & 5/5 Determinism
- `active_backend`: `highspy`
- `warmup_ms`: `0.265` ms · `warm_p95_ms`: `19.317` ms
- `deterministic_5_of_5`: `True` (`first_action=PRODUCE_MAIN`)
- `peak_rss_mb`: `85.3` MiB

