# Swarm-rocket V2 Algorithm Playbook (Bakeoff #1 + Bakeoff #2)

- **Repository**: `/home/user/swarm-rocket` (branch `feat/swarm-rocket-p0-p6`)
- **Host**: Linux `maritime-sandbox` (16 vCPU, 62 GiB RAM)
- **Offline Flags**: `ADVISOR_ENABLED=false`, `ASYNC_FABLE=false`, `DURABLE_API_ENABLED=false`

---

## 1. Bakeoff #1 Summary (`S10_PARALLEL_PLANT_M6_16` & `S11_SHIPYARD_PRIVATE_CHANNELS`)

Source: [bakeoff1_s10_s11.md](file:///home/user/swarm-rocket/artifacts/bakeoff1_s10_s11.md) (4 CRN seeds per suite).

### 1.1 `S10_PARALLEL_PLANT_M6_16` (Parallel Industrial Plant, `tick_ms = 200 ms`, `budget = 70.0 ms`)

| Machines (`M`) | Winning Solver | Mean Score (Batches + Solar) | Ratio vs `V1_RULES_FSM` | `warm_p50_ms` | `warm_p95_ms` | Runner-up / Notes |
| :---: | :--- | ---: | ---: | ---: | ---: | :--- |
| `M = 6` | **`HiGHS RTN MILP (H=6, act_batch)`** | `93.50` | **`3.02x`** | `1.64 ms` | `11.46 ms` | `OR-Tools CP-SAT` (`82.75`, `18.44 ms` p95), `RHC-A*` (`57.00`), `V1` (`31.00`) |
| `M = 10` | **`HiGHS RTN MILP (H=6, act_batch)`** | `144.00` | **`3.89x`** | `1.98 ms` | `9.95 ms` | `OR-Tools CP-SAT` (`122.50`, `38.84 ms` p95), `RHC-A*` (`53.00`), `V1` (`37.00`) |
| `M = 16` | `OR-Tools CP-SAT (H=6, .venv-cpsat)` (score) / **`HiGHS (H=6)`** (latency) | `183.50` / `157.00` | `4.96x` / `4.24x` | `5.31 ms` / `2.35 ms` | `56.47 ms` / **`9.53 ms`** | `CP-SAT` exceeds 25% of `200 ms` tick at `M=16`; activate `CP-SAT` only when `tick_ms >= 500 ms`. |

### 1.2 `S11_SHIPYARD_PRIVATE_CHANNELS` (*Horizon Shipyard*, Asymmetric Private Role Channels, `tick_ms = 500 ms`)

| Variant / Topology | Mean Score | Per-Seed Scores | `warm_p50_ms` | `warm_p95_ms` |
| :--- | ---: | :--- | ---: | ---: |
| `V1_RULES_FSM` (`single-async`) | `8.00` | `[8.0, 8.0, 8.0, 8.0]` | `0.25 ms` | `0.32 ms` |
| `V2_SINGLE_ASYNC` (`HiGHS H=6`, no private channels) | `18.50` | `[28.0, 12.0, 26.0, 8.0]` | `4.12 ms` | `18.82 ms` |
| **`V3_SWARM_COORD` (`swarm-3` sequential + private channels)** | **`46.00`** | **`[46.0, 46.0, 46.0, 46.0]`** | **`7.90 ms`** | **`34.00 ms`** |

---

## 2. Bakeoff #2 Summary (`S12_FRONTIER_2D`: Continuous 2D RK4 Ascent, Escape, Return & Fleet Contention)

- **Seeds**: `12001..12020` (`N = 20` paired CRN seeds; total runtime `8.736 s`).
- **Statistical Test**: One-sided paired Wilcoxon signed-rank test (`alternative="greater"`) vs `naive_baseline`, Holm-Bonferroni adjusted (`p_Holm`).

| Strategy | Completed % | Mean Score | Median Score | `Δ` vs `naive` | Mean Furthest (km) | Mean Delivered (kg) | Max-Q Violation % | `prop_p95_ms` | `gnc_warm_p95_ms` | `fleet_p95_ms` | `p_Wilcoxon` | `p_Holm` |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `naive_baseline` (fixed Kerolox, open-loop, greedy) | `0.0%` | `27.91` | `25.79` | `0.00` | `219.39` | `1492.43` | `100.0%` | `0.001 ms` | `0.001 ms` | `0.122 ms` | `—` | `—` |
| `prop_gt_greedy` (`propulsion_opt` + `GravityTurn` + greedy) | `35.0%` | `101113.67` | `100569.15` | `+101085.77` | `10,095,530.30` | `1492.43` | **`0.0%`** | `7.219 ms` | `0.011 ms` | `0.115 ms` | `9.50e-07` | `2.86e-06` |
| `prop_gt_hungarian` (`propulsion_opt` + `GravityTurn` + `Hungarian`) | `100.0%` | `101303.25` | `100772.21` | `+101275.34` | `10,095,530.30` | `4958.93` | **`0.0%`** | `6.161 ms` | `0.011 ms` | `0.120 ms` | `9.50e-07` | `2.86e-06` |
| **`prop_peglite_cbba`** (`propulsion_opt` + `PEG-lite` + `CBBA` + `VerifiedArchive`) | **`100.0%`** | **`104462.66`** | **`104424.02`** | **`+104434.75`** | **`10,413,458.84`** | `4561.40` | **`0.0%`** | **`5.859 ms`** | **`3.458 ms`** | **`0.922 ms`** | **`9.50e-07`** | **`2.86e-06`** |

### Key Bakeoff #2 Findings
1. **Propulsion + Max-Q Guidance**: `optimize_propulsion()` converges in **`5.86 ms` p95 (`< 10 ms` gate)** and pairs with `GravityTurnController` Max-Q limiting to eliminate Max-Q structural violations (**`100.0% -> 0.0%`**).
2. **PEG-lite Orbital Insertion & Escape**: Switching to `PEGLiteMPCController` on the upper stage cuts insertion eccentricity losses and adds **`+317,929 km`** average furthest distance (`10,413,459 km` vs `10,095,530 km`) with **`3.46 ms` warm step p95 (`< 15 ms` gate)**.
3. **Fleet Contention (`Hungarian` vs `CBBA`)**: Both `assign_hungarian` (`0.12 ms` p95) and decentralized `run_cbba` (`0.92 ms` p95, with `VerifiedArchive` cross-wave persistence) resolve rival contention and capability matching (`miner` vs `cargo`), achieving **`100%` mission completion** and **`~3.1x–3.3x`** delivered mass over greedy (`4,561–4,959 kg` vs `1,492 kg`).
4. **Statistical Acceptance**: `prop_peglite_cbba` beats `naive_baseline` with **`p_Holm = 2.86e-06 < 0.05`**.

---

## 3. Kickoff Activation Playbook (Decision Matrix)

| Starter Characteristic Observed via `SchemaSniffer` | Module / Algorithm to Activate | Runtime Flags (`runner.py`) | Latency Budget |
| :--- | :--- | :--- | :--- |
| **Vehicle / Stage / Engine JSON Blueprint** | `swarm_rocket.propulsion_opt.optimize_propulsion` | `PLANNER_MODE=hybrid`, inject starter engine catalog | `< 10 ms` startup |
| **Continuous 2D/3D Physics (thrust / pitch / landing)** | `swarm_rocket.orbital_guidance` (`GravityTurnController` + `PEGLiteMPCController` + `SuicideBurnController`) | `PLANNER_MODE=hybrid`, `SWARM_MODE=single-async` (or `swarm-4`) | `< 5–15 ms / tick` |
| **Parallel Industrial Plant (`M >= 3`, `act_batch` legal)** | `RHCMILPPolicy` (`HiGHS H=5..6`, isolated worker) if `tick_ms < 500`; `OR-Tools CP-SAT` (`.venv-cpsat`) if `tick_ms >= 500` & heterogeneous durations | `--max-actions-per-tick 0` (all disjoint) | `~10 ms` (`HiGHS`) / `18–56 ms` (`CP-SAT`) |
| **1 Action/Tick or Ultra-Fast Clock (`tick_ms < 50 ms`)** | `FSMRulesPolicy` (`V1`) or `RHCAStarPolicy` (`V2`) | `PLANNER_MODE=fsm_only`, `ADVISOR_ENABLED=false`, `ASYNC_FABLE=false` | `< 0.5–6 ms / tick` |
| **Asymmetric Private Channels (`telemetry` per role)** | `SequentialSwarmCoordinator` (`swarm-3` / `swarm-4`) + `VerifiedArchive` | `SWARM_MODE=swarm-3` (or `swarm-4`) | `~8–34 ms / cycle` |
| **Multi-Ship Fleet / Rival Contention** | `swarm_fleet.assign_hungarian` (centralized) or `swarm_fleet.run_cbba` (decentralized + `FleetArchiveStore`) | `SWARM_MODE=swarm-3`, `VerifiedArchive` | `< 1–5 ms / wave` |
| **Ambiguous Faults / Slow Turns (`tick >= 10 s`)** | `TypeSafeJevClient` (`jev-1.14.0`, `MIN_ADMIT_MS=140`) or `Claude5Client` (`BetaAdvisorTool20260301Param`) | `ADVISOR_ENABLED=true` (guarded by `AdvisorKillSwitch`) | `140–2800 ms` |
| **Fast Ticks (`< 10 s`) + Hidden Multi-Step Faults** | Deterministic critical path + `AsyncFableWorker` (`claude-fable-5-2`, `speed="fast"`, non-blocking) | `ASYNC_FABLE=true` (plans revalidated into `VerifiedArchive`) | `0 ms` critical path |
| **Emergency Rollback (`V2 -> V1`)** | `scripts/rollback.sh` / env override | `PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false ASYNC_FABLE=false` | `< 1 ms / tick`, `< 10 s` WAL recovery |
