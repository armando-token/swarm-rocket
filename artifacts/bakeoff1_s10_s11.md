# Bakeoff #1: `S10_PARALLEL_PLANT_M6_16` & `S11_SHIPYARD_PRIVATE_CHANNELS`

- **Repository**: `/home/user/swarm-rocket` (branch `feat/swarm-rocket-p0-p6`)
- **Environment**: Linux `maritime-sandbox` (16 vCPU, 62 GiB RAM), `highspy==1.16.1` (main `.venv`), `ortools==9.15.6755` (isolated `.venv-cpsat` via IPC)
- **Seeds**: `10001..10004` (`S10`), `11001..11004` (`S11`), `cache_mode="cold"`, `ADVISOR_ENABLED=false`

## 1. `S10_PARALLEL_PLANT_M6_16` (Parallel Industrial Plant, Heterogeneous Durations `1..3`, Polar Shadow Cycles)

### `M = 6` Machines (`tick_ms = 200 ms`, budget `0.35 * tick_ms = 70.0 ms`, acceptance `>= 1.8x` vs `V1_RULES_FSM` with `warm_p95 <= 25 ms`)

| Variant / Solver | Mean Score (Batches + Solar) | Ratio vs `V1` | `warm_p50_ms` | `warm_p95_ms` (max) | `cold_ms` (max) | Rejections |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `V1_RULES_FSM` (1 action/tick) | `31.00` | `1.00x` | `0.34 ms` | `0.42 ms` | `0.41 ms` | `0` |
| `RHC-A*` (1 action/tick) | `57.00` | `1.84x` | `0.60 ms` | `1.99 ms` | `2.96 ms` | `0` |
| `HiGHS RTN MILP (H=5, parallel)` | `91.00` | `2.94x` | `1.49 ms` | `13.12 ms` | `8.15 ms` | `0` |
| **`HiGHS RTN MILP (H=6, parallel)`** | **`93.50`** | **`3.02x`** | **`1.64 ms`** | **`11.46 ms`** | **`8.98 ms`** | **`0`** |
| `OR-Tools CP-SAT (H=6, .venv-cpsat)` | `82.75` | `2.67x` | `2.80 ms` | `18.44 ms` | `15.85 ms` | `0` |
| `V3_SWARM_COORD` (`swarm-3` + `HiGHS H=6`) | `93.50` | `3.02x` | `1.73 ms` | `10.63 ms` | `9.21 ms` | `0` |

### `M = 10` Machines (`tick_ms = 200 ms`)

| Variant / Solver | Mean Score | Ratio vs `V1` | `warm_p50_ms` | `warm_p95_ms` (max) | `cold_ms` (max) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `V1_RULES_FSM` | `37.00` | `1.00x` | `0.36 ms` | `0.46 ms` | `0.47 ms` |
| `RHC-A*` | `53.00` | `1.43x` | `1.74 ms` | `5.71 ms` | `6.06 ms` |
| `HiGHS RTN MILP (H=5, parallel)` | `144.00` | `3.89x` | `1.77 ms` | `9.14 ms` | `7.71 ms` |
| **`HiGHS RTN MILP (H=6, parallel)`** | **`144.00`** | **`3.89x`** | **`1.98 ms`** | **`9.95 ms`** | **`10.75 ms`** |
| `OR-Tools CP-SAT (H=6, .venv-cpsat)` | `122.50` | `3.31x` | `3.71 ms` | `38.84 ms` | `40.18 ms` |
| `V3_SWARM_COORD` (`swarm-3` + `HiGHS H=6`) | `144.00` | `3.89x` | `2.23 ms` | `11.94 ms` | `10.57 ms` |

### `M = 16` Machines (`tick_ms = 200 ms`)

| Variant / Solver | Mean Score | Ratio vs `V1` | `warm_p50_ms` | `warm_p95_ms` (max) | `cold_ms` (max) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `V1_RULES_FSM` | `37.00` | `1.00x` | `0.47 ms` | `0.58 ms` | `0.51 ms` |
| `RHC-A*` | `59.00` | `1.59x` | `1.87 ms` | `5.29 ms` | `10.76 ms` |
| `HiGHS RTN MILP (H=5, parallel)` | `89.00` | `2.41x` | `0.47 ms` | `7.19 ms` | `10.95 ms` |
| **`HiGHS RTN MILP (H=6, parallel)`** | **`157.00`** | **`4.24x`** | **`2.35 ms`** | **`9.53 ms`** | **`9.96 ms`** |
| `OR-Tools CP-SAT (H=6, .venv-cpsat)` | `183.50` | `4.96x` | `5.31 ms` | `56.47 ms` | `46.74 ms` |
| `V3_SWARM_COORD` (`swarm-3` + `HiGHS H=6`) | `157.00` | `4.24x` | `2.50 ms` | `10.87 ms` | `10.65 ms` |

## 2. `S11_SHIPYARD_PRIVATE_CHANNELS` (*Horizon Shipyard*, Asymmetric Private Role Channels, `tick_ms = 500 ms`)

| Variant / Topology | Mean Score | Per-Seed Scores | `warm_p50_ms` | `warm_p95_ms` (max) | `cold_ms` (max) |
| :--- | ---: | :--- | ---: | ---: | ---: |
| `V1_RULES_FSM` (`single-async`) | `8.00` | `[8.0, 8.0, 8.0, 8.0]` | `0.25 ms` | `0.32 ms` | `0.40 ms` |
| `RHC-A*` (`single-async`) | `8.00` | `[8.0, 8.0, 8.0, 8.0]` | `0.27 ms` | `0.36 ms` | `0.40 ms` |
| `V2_SINGLE_ASYNC` (`HiGHS H=6`, no private channels) | `18.50` | `[28.0, 12.0, 26.0, 8.0]` | `4.12 ms` | `18.82 ms` | `13.26 ms` |
| `HiGHS RTN MILP (H=6, single-async)` | `18.50` | `[28.0, 12.0, 26.0, 8.0]` | `4.15 ms` | `20.59 ms` | `10.96 ms` |
| `OR-Tools CP-SAT (H=6, single-async)` | `18.50` | `[24.0, 8.0, 26.0, 16.0]` | `6.03 ms` | `35.45 ms` | `17.60 ms` |
| **`V3_SWARM_COORD` (`swarm-3` sequential + private channels)** | **`46.00`** | **`[46.0, 46.0, 46.0, 46.0]`** | **`7.90 ms`** | **`34.00 ms`** | **`11.82 ms`** |

## 3. Conclusions & Activation Rules

1. **`S10` (`M=6..16`) Winner**: **`HiGHS RTN MILP (H=6)`** with `act_batch(max_actions=None)` dominates latency and consistency across `M=6` (`3.02x` vs `V1`, `warm_p95 = 11.46 ms <= 25 ms`), `M=10` (`3.89x`, `warm_p95 = 9.95 ms`), and `M=16` (`4.24x`, `warm_p95 = 9.53 ms`). `OR-Tools CP-SAT` achieves slightly higher raw score at `M=16` (`4.96x`) at the cost of `56.47 ms` `p95` tail latency (`> 25%` of `200 ms` tick), so `HiGHS H=5..6` remains the primary default when `tick_ms <= 500 ms` and `OR-Tools CP-SAT` is reserved for `tick_ms >= 500 ms` or complex precedence windows.
2. **`S11` Winner**: Real sequential **`V3_SWARM_COORD`** (`logistics -> maintenance -> operations`) achieves **`46.00`** across all 4 seeds (`2.49x` vs `single-async` `18.50`) by proactively inspecting/conditioning `bay_1` on `maintenance` thermal wear alerts, purifying impure ore on `logistics` upstream impurity alerts, and respecting polar shadow energy caps before `operations` schedules parallel drydock bays.
3. **Phase 2 Acceptance Verification**:
   - `S10` (`M=6`) parallel `HiGHS`: `93.50 / 31.00 = 3.02x >= 1.8x` with `warm_p95 = 11.46 ms <= 25.0 ms` (PASS).
   - `S11` sequential `V3_SWARM_COORD` vs `single-async`: `46.00 > 18.50` across all seeds (PASS).
