# Megaplan de Ingeniería · Swarm-rocket para FrontierSwarms 2026

> **Corte de evidencia documental**: 10 de diciembre de 2026, 23:59 PST · **Auditoría en vivo del entorno VM Linux**: 11 de diciembre de 2026  
> **Etiquetas epistémicas empleadas**: `[Confirmación oficial]` · `[Capacidad documentada]` · `[Resultado reproducido]` *(ejecutado en vivo en esta VM)* · `[Resultado reportado]` *(medido por DR1–DR6)* · `[Antecedente interno]` *(banco previo de 1.200 partidas)* · `[Hipótesis de laboratorio]` · `[Supuesto]` · `[Pendiente]`

---

## A. Decisión ejecutiva y explicación del sistema

### Resumen ejecutivo (primera página)

1. **Qué construir primero (Ruta crítica pre-evento)**: un núcleo determinista **100 % offline, sin red ni credenciales**, aislado en `/home/user/swarm-rocket` (sin contaminar el proyecto existente `rhi_sim` en `/home/user`), compuesto por: **(a)** contrato canónico unificado en unidades SI (`contracts.py`), **(b)** adaptador de 5 etapas con degradación automática de idempotencia Nivel 2/1/0 (`adapter.py`), **(c)** ledger durable en `SQLite WAL + JSONL` con reconciliación segura (`ledger.py`), **(d)** simulador gradual de laboratorio Escenarios A/B/C (`sim_lab.py`), **(e)** verificador externo de precondiciones (`verify_action`) y línea base de reglas con reservas (`V1_RULES_FSM`), y **(f)** runner de benchmark ciego CRN + tablero DuckDB/SciPy (`swarm_eval/`). *Trazabilidad: DR1 §2–§6, DR2 §1–§4, DR3 §1–§6, DR6 §3–§5.*
2. **Sistema mínimo que llevaríamos (y configuración de recuperación)**: `V1_RULES_FSM` (`FSM_SmartRules`) + `verify_action` + `SingleWriterCoordinator (--mode=single-async)` + `DurableLedger` (`SQLite WAL + JSONL`) + `StarterAdapter`. Arranca sin API keys, logra el primer hito oficial M1 en ≤50 min y sirve como modo de recuperación en **<10 segundos** mediante `PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false` apuntando al tag inmutable `good-m1` / `v0.1-baseline-fsm`. *Trazabilidad: DR1, DR2, DR3, DR6.*
3. **Las dos pruebas que más pueden cambiar la arquitectura**:
   - **Prueba crítica 1 — E1 (Política bajo observación parcial y reloj real)**: medir en hardware objetivo (Mac ARM64 + VM Linux) si `RHC-A*` (misión) y `RHC-MILP highspy==1.16.1` en **daemon residente precalentado** (industria con `M≥3` activos paralelos) mantienen su ventaja de `+27,5 pp` / `+2,60 lotes` con `p95 ≤ 50 %` del tick y 0 violaciones; si el simulador solo acepta 1 acción/ciclo o `tick < 50 ms`, el solver MILP queda desactivado y domina `FSM_SmartRules`/`RHC-A*`. *Trazabilidad: DR2 §1, §5; medición en vivo en VM (`scipy.optimize.milp` subproceso frío = `964,3 ms` vs caliente = `57,8 ms`).*
   - **Prueba crítica 2 — E3 (Capa asesora con modelos bajo reloj y cuotas reales)**: medir latencia real, calibración (Wilson LCB95, AUROC, paridad FX-04A/B) y tasa de supervivencia de planes tras revalidación para selector System-1 (`microsoft-decision-1.1` / `jev-1.14.0`) + **`claude-fable-5-2` asíncrono en segundo plano** (nunca síncrono bloqueante en ticks `<10 s`, donde sufre `85,9–98,0 %` de vencimientos por E2E medio `12,46 s`). Si el reloj es por turnos o `≥10–15 s`, habilita además `advisor_20260301` síncrono (`max_uses=1..5`). *Trazabilidad: DR5 §1, §4; DR6 §2–§4.*
4. **Dependencias por confirmar en el kickoff (sábado 12 dic, 10:00–10:30 PST)**: (1) esquema de observación (snapshot vs delta, canales privados, `revision`); (2) granularidad de acciones (alto nivel vs por activo, 1 vs `N` disjuntas/tick); (3) cadencia/tipo de reloj (`tick_ms`, turnos vs continuo); (4) idempotencia y `GET /actions/{id}`; (5) fórmula oficial de *"The swarm that gets the furthest wins"*; (6) lenguaje/transporte/SDK (Python vs TypeScript, HTTP/WS/runner); (7) persistencia (Durable API vs local); (8) cuotas reales (Fable 5.2, Sonnet/Haiku 5.5, Foundry `microsoft-decision-1.1`, simulador); (9) reconexión y entorno práctica vs oficial; (10) reglas de reutilización de código previo (*clean room*) y permiso de APIs externas (`Jev`, `agy`, `opencode`); (11) compatibilidad Python/proxy de la Durable Intelligence API. *Trazabilidad: DR1 §1, DR3 §2, DR5 §1.1, DR6 §1.*
5. **Primer objetivo en la sede (metas separadas)**:
   - **Meta 1 (`≤T+20..T+30`, 10:50–11:00 PST, tag `good-m0`)**: conectar `StarterAdapter`, capturar la **primera observación válida**, enviar la **primera acción aceptada** y verificar su **efecto físico real** en el estado posterior y en `episodes.jsonl`.
   - **Meta 2 (`≤T+50`, 11:20 PST, tag `good-m1` / `v0.1-baseline-fsm`)**: alcanzar y confirmar por recibo/estado del simulador el **primer hito oficial (M1 · Lanzamiento)** con `V1_RULES_FSM` reproducible y medir `ttfh_starter_min`. *Trazabilidad: DR1 §6, DR4 §7, DR6 §6.*

> **6 Alertas críticas de seguridad, empaquetado y cuentas (acción obligatoria pre-evento)**  
> 1. **NO ejecutar `pip install nenya`** — en PyPI pertenece a *Contrastive Labs* (modelo ajeno de 5,2 GB); Durable Intelligence solo publica en npm `@durableintel/nenya@1.2.1` y `@qwntllabs/harness-sdk` `[Capacidad documentada · DR3 L39–45]`.  
> 2. **NO ejecutar `pip install typesafe-ai`** — el SDK oficial de TypeSafe/Microsoft-Decision es `typesafe-sdk[zstd]==0.7.6` `[Capacidad documentada · DR5 L60]`.  
> 3. **NO ejecutar `pip install agent-framework`** — ataque supply-chain en PyPI (17 nov 2026, v1.26.1–2 robando credenciales cloud vía `.pth`) `[Capacidad documentada · DR3 L18, L129]`.  
> 4. **Fijar versiones de solvers**: `highspy==1.16.1` (evitar `1.16.0`, bugs de presolve); `ortools==9.15.6755` solo en venv aislado (evitar `10.0.0rc1` y conflicto `protobuf`) `[Capacidad documentada · DR2 L166–169]`.  
> 5. **Breaking changes Claude 5.x (API `2026-10-21`)**: HTTP 400 si envías `temperature`/`top_p`/`top_k`, `thinking.enabled`, `thinking.disabled` (en Sonnet/Fable), `tool_choice` forzado, prefill o prefijo mutable sin `prefix_mismatch_behavior`; leer `block.type == "text"` (nunca `content[0]`); Foundry PAYG da **0 RPM/ITPM/OTPM** por defecto para Fable 5.2 y posibles bloqueos `715-123420`; Fable 5.2 exige retención 30 días `[Capacidad documentada · DR5 L35–38, L104–128]`.  
> 6. **Estado real de `agy` en esta VM (`11 dic 2026`)**: el binario CLI es `/home/user/.local/bin/agy` (`v1.5.28`, NO `antigravity` que lanza el IDE Electron); esta cuenta solo tiene grupo de cuota `Gemini Models` (`76 %` semanal, reset **sábado 13:51 PST = T+201**; `99 %` ventana 5h), sin modelos Claude en `agy`, y no tiene `bwrap`, `claude`, `opencode`, `tmux` ni `age` instalados `[Resultado reproducido]`.

---

### Cómo funciona una partida completa en lenguaje sencillo

Imagina que nuestra empresa espacial es una torre de control conectada a una simulación compartida donde el reloj sigue corriendo aunque nadie pulse un botón:

1. **Estímulo (Observación)**: el simulador envía una fotografía del mundo (*cuánta energía y combustible hay, qué prensas o propulsores están activos o averiados, en qué tick y revisión estamos*). Nuestro **Adaptador** traduce esa fotografía al formato interno unificado en unidades SI y calcula qué tan vieja es la información (`obs_age_ms`).
2. **Memoria y estado**: actualizamos el estado interno versionado (`state_rev`) sin borrar la verdad del servidor y anotamos en el archivo compartido los fallos ya diagnosticados.
3. **Propuesta de decisión**: primero, en menos de 10 ms, el **núcleo determinista** (`FSM_SmartRules` y, si está activado por evidencia, `RHC-A*` o `RHC-MILP`) propone la acción legal más segura. Si hay ambigüedad genuina y el reloj deja margen, un **selector System-1** elige entre opciones prefiltradas; en paralelo, fuera del camino crítico, **Claude Fable 5.2** puede analizar averías ocultas para ticks futuros.
4. **Validación dura y escritura previa**: antes de enviar nada, `verify_action` + el **Coordinador (escritor único)** verifican que la revisión siga vigente, no haya veto de mantenimiento, existan reservas mínimas y quepa en el plazo. Si pasa, se graba la intención (`INTENT_WRITTEN`) en SQLite WAL + JSONL.
5. **Envío y reconciliación**: el comando sale con un `action_id` determinista. Cuando llega el acuse (`Receipt`) o la siguiente observación del mundo, el **Reconciliador** comprueba que el simulador realmente cambió (energía, salud, órbita o `action_id` aplicado). Solo ese cambio observable —nunca un mensaje de texto del modelo— acredita el hito (Lanzamiento → Escape orbital → Retorno seguro → Industria autónoma) en el registro auditable.

---

### 3.1 Arquitectura de referencia, diagramas y componentes

#### Variantes de arquitectura (comparables sobre el mismo verificador)

| Variante | Configuración | Red / Credenciales | Rol en Swarm-rocket |
| :--- | :--- | :--- | :--- |
| **Inicial / Recuperación (`V1_RULES_FSM`)** | `StarterAdapter` + `CanonicalState` + `FSM_SmartRules` + `verify_action` + `SingleWriter (--mode=single-async)` + `DurableLedger` | **Ninguna (100 % offline)** | Primera entrega en ≤50 min y rollback en <10 s. |
| **Mejora 1 (`E1/E2 · Determinista`)** | `RHC-A*` (misión, `H=6`, 10 ms) + `RHC-MILP highspy==1.16.1` en **daemon residente** (industria `M≥3`, `H=5–8`, 50 ms) + opcional `--mode=swarm-3` (revisión secuencial + *Verified Shared Archive*) | **Ninguna (100 % offline)** | Gana en multi-paso e industria multi-activo; `swarm-3` solo si existen canales privados o LLMs por rol. |
| **Mejora 2 (`E3 · Asesoría híbrida`)** | `V1/E1` + Selector System-1 (`microsoft-decision-1.1` Foundry `westus` o `jev-1.14.0`) + **`claude-fable-5-2` asíncrono** (`effort: low/med`, caché 5m, revalidación y recorte de prefijo); o `advisor_20260301` síncrono solo si tick ≥10–15 s o por turnos | **Sí** (`ANTHROPIC_API_KEY`, Foundry Entra ID, `TYPESAFE_API_KEY` opcional, Durable API opcional) | Desempata ambigüedades y diagnostica fallas ocultas aguas arriba sin bloquear el reloj. |

**Arranque sin red ni credenciales**: establecer `ADVISOR_ENABLED=false`, `ASYNC_FABLE=false`, `DURABLE_API_ENABLED=false`; toda la pila de simulación, reglas, A*, MILP HiGHS, ledger SQLite WAL y benchmark DuckDB corre 100 % local. El desarrollo sin red cae a Git secuencial + `pytest`.

#### Diagrama 1 · Circuito de ejecución en partida (Runtime)

```mermaid
flowchart LR
    SIM["Simulador oficial / Laboratorio"] -->|"Observación cruda"| ADP["StarterAdapter (normalize + obs_age)"]
    ADP --> ST["Estado Interno Versionado (state_rev, SI, obs_ages)"]
    ST --> DET["Núcleo Determinista (FSM_SmartRules / RHC-A* / RHC-MILP daemon)"]
    ST -.->|"Si canales privados"| SPEC["Especialistas swarm-3 (operations, logistics, maintenance)"]
    ST -.->|"Opcional si margen > MIN_ADMIT_MS"| SYS1["Selector System-1 (MS-Decision-1.1 / Jev)"]
    ST -.->|"Asíncrono no bloqueante"| FABLE["Worker Fable 5.2 + Verified Shared Archive"]
    DET --> VAL["verify_action + Coordinador Escritor Único (quórum, vetos, CAS rev)"]
    SPEC -.-> VAL
    SYS1 -.->|"Propuesta tipada"| VAL
    FABLE -.->|"Plan revalidado + recorte prefijo"| VAL
    VAL -->|"INTENT_WRITTEN"| WAL["DurableLedger (SQLite WAL + JSONL)"]
    VAL -->|"ActionCommand (action_id, ttl)"| SEND["Transport.submit()"]
    SEND --> SIM
    SIM -->|"Receipt / Obs rev+1"| REC["Reconciler (Nivel 2 -> 1 -> 0 State-Diff)"]
    REC -->|"COMMITTED / QUARANTINE"| WAL
    REC -->|"Predicado de estado confirmado"| HITO["Evidencia de Hito (M1-M4 + episodes.jsonl)"]
```

#### Diagrama 2 · Flujo de desarrollo verificable (Build-time · Fábrica de software)

```mermaid
flowchart TD
    BR["Brief oficial + Starter del organizador"] --> EX["Extracción de contrato (checklist 11 puntos + contracts.py congelado)"]
    EX --> FIX["Fixture mínimo reproducible + Test RED externo"]
    FIX --> EDIT["Cambio acotado en Adapter o Política (T+0..30 secuencial; post-good-m0 agy max 2 worktrees)"]
    EDIT --> EXT["Pruebas externas + Suite oculta FUERA del repo + Diff Gate (<150 LOC)"]
    EXT -->|"Falla"| ROLL["Diagnóstico de traza o Rollback inmediato (git revert / tag good-*)"]
    ROLL --> EDIT
    EXT -->|"Verde (0 violaciones, .denied_actions==[])"| REV["Revisión humana de diff + Smoke test emparejado"]
    REV --> READY["Tag inmutable (good-m0 / good-m1 / submission-rc1) + Corrida fría repetible"]
```

#### Tabla de componentes de arquitectura

| Componente | Función | Lenguaje / Herramienta | Entrada → Salida | Dependencias | Responsable | Tiempo est. integración | Prueba de aceptación | Forma de reemplazarlo |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`contracts.py`** | Contrato canónico SI y 5 estados de acción | Python 3.12 (`dataclasses`) | JSON crudo ↔ `ObservationEnvelope`, `ActionProposal`, `ActionCommand`, `ReconcileOutcome` | Stdlib | Arq. Líder | 15 min | Validación cruzada en DR1/DR2/DR3/DR5/DR6 (0 `KeyError`) | Portar a `types.ts` (~80 LOC) si starter es TS |
| **`adapter.py` + `Transport`** | Frontera 5 etapas, detección Nivel 2/1/0, `obs_age_ms` | Python 3.12 (`asyncio`/`httpx`/`websockets`) | Endpoint oficial ↔ `ObservationEnvelope` / `SubmitReceipt` | `httpx`/`websockets` (solo live) | Ing. Integración | 20–30 min | `observe → submit → observe(rev+1)` verificado en JSONL | Intercambiar clase `Transport` (SDK / WS / Runner) sin tocar políticas |
| **`verify_action.py`** | Árbitro duro de precondiciones, reservas y exclusión | Python 3.12 puro | `(CanonicalState, ActionProposal)` → `(FEASIBLE\|REJECT, razón)` | Stdlib | Ing. Planif. | 15 min | 4/4 pruebas F1/F1b-C + 0 acciones ilegales en E1–E5 | Actualizar catálogo `Recipe` tras leer el brief |
| **`fsm_rules.py`** (`V1`) | Política determinista base y modo de recuperación | Python 3.12 puro | `ObservationEnvelope` → `ActionProposal` (<1 ms) | `contracts.py`, `verify_action` | Ing. Planif. | 20 min | Completa M1–M4 en Esc. A y supera M1 en sede ≤T+50 | Siempre presente como fallback incondicional |
| **`planner_mission_astar.py`** | Búsqueda `RHC-A*` en tuplas enteras (`H=6–10`, 10 ms) | Python 3.12 (`heapq`) | Estado de misión → `ActionProposal` | `verify_action` | Ing. Planif. | 25 min | `p95 ≤ 10 ms`, 0 timeouts, `+15 pp` sobre reglas en parcial | `PLANNER_MODE=fsm_only` |
| **`planner_industry_milp.py`** | Solver RTN `RHC-MILP` en **daemon residente** (`H=5–8`, 50 ms) | Python 3.12 + `highspy==1.16.1` (respaldo `scipy.optimize.milp`) | Estado planta `M≥3` → `list[ActionProposal]` | `highspy==1.16.1` (`threads=1`, `parallel="off"`) | Ing. Planif. | 30 min | 5/5 runs idénticos, `warm p95 ≤ 50 % tick`, `+15 %` lotes vs `V1` | `PLANNER_MODE=fsm_only` o swap a `ortools==9.15.6755` (venv aislado) |
| **`coordinator.py` + `ledger.py`** | Escritor único, `single-async`/`swarm-3`, SQLite WAL + JSONL, reconciliación | Python 3.12 (`asyncio`, `sqlite3 WAL`) | Propuestas → `ActionCommand` + `Receipt` + cuarentena | Stdlib (`sqlite3 3.45.1`) | Ing. Sistemas | 25 min | T3+T4: `kill -9` + ACK perdido = **0 dobles commits** (bugs B5–B8 corregidos) | `SWARM_MODE=single-async`; DBOS 3.7.0 solo si multi-proceso >60 min |
| **`advisor.py`** | System-1 (`MS-Decision`/`Jev`) + `Fable 5.2` asíncrono + *Verified Archive* | Python 3.12 + `anthropic>=2.19.0`, `typesafe-sdk[zstd]==0.7.6`, `azure-identity` | `(ObservationEnvelope, legal_options)` → propuesta validada o fallback **sobre estado vivo** | Red + credenciales (opcional) | Ing. Modelos | 30 min | FX-01..FX-11 (incl. B11–B12 corregidos) + smoke real + `p95 ≤ 60 %` plazo | `ADVISOR_ENABLED=false` y `ASYNC_FABLE=false` |
| **`sim_lab.py` + `swarm_eval/`** | Simulador gradual A/B/C/D + Runner CRN + DuckDB/SciPy | Python 3.12, `duckdb>=2.0.1`, `scipy`, `pandas`, `tabulate`, `age` | Semillas + variantes → `episodes.jsonl` + `scoreboard.md` | Offline | Ing. Eval. | 35 min | Smoke `n=24` rc=0, BCa seguro ante `diff==0`, hash real SHA-256 | `SIM_ENGINE=stdlib` (A/B SimPy opcional); DuckDB sin Inspect/MLflow |

#### Fábrica industrial simulada vs. Fábrica de software

| Dimensión | Fábrica industrial simulada *(Runtime · dentro de la partida)* | Fábrica de software *(Build-time · desarrollo del equipo)* |
| :--- | :--- | :--- |
| **Qué produce** | Acciones físicas verificadas (energía, extracción, refinado, piezas, reparaciones, entregas M4). | Código de adaptador, reglas, fixtures y tests reproducibles contra el starter oficial. |
| **Reloj que manda** | Reloj físico de la simulación (`tick_ms`, de 200 ms a varios segundos). | Ventana humana del hackathon (**270 minutos**, 10:30–15:00 PST). |
| **Quién ejecuta** | `V1_RULES_FSM`, `RHC-A*`, `RHC-MILP` HiGHS, `swarm-3`, System-1 y Fable asíncrono. | Ingenieros + `claude` / `agy v1.5.28` / `opencode` en worktrees aislados + `pytest`. |
| **Verificación** | `verify_action` + `Reconciler` sobre estado físico posterior. | Suite pública + suite oculta fuera del repo + diff gate + corrida fría repetible. |

#### Frontera de responsabilidades: código determinista vs. modelo vs. controlador

- **Código determinista resuelve**: invariantes físicas, reservas intocables, aritmética/fechas/conteos (debilidades documentadas de Jev `[Capacidad documentada · DR5 L99]`), planificación de misión (`RHC-A*`), asignación multi-activo de planta (`RHC-MILP`), timeouts, deduplicación, reconciliación y ledger.
- **Un modelo propone (jamás ejecuta directo)**: **(a)** System-1 (`microsoft-decision-1.1` / `jev-1.14.0`) desempata entre acciones **ya prefiltradas como legales** o clasifica un fallo en 250–1.000 ms; **(b)** `claude-fable-5-2` asíncrono diagnostica averías ocultas aguas arriba (estilo *Horizon Shipyard*) y sugiere planes multi-paso que entran al *Verified Shared Archive*.
- **El controlador valida y compromete**: re-observa la revisión viva, valida el plan paso a paso con `verify_action` (recortando prefijo si el mundo avanzó), aplica quórum y vetos de seguridad, exige `p_max ≥ 0,85` (`0,92` en acción irreversible) y `p_max/p_second ≥ 2,0`, persiste `INTENT_WRITTEN` y ejecuta como **escritor único**.

#### Traza concreta: maquinaria averiada, energía limitada y dos acciones candidatas

> *Anclada en DR3 `match-asp-042` (`L137–156`), DR2 `F1` (`L354`) y DR5 `FX-04A` (`L372`), ya corregida contra los defectos B5, B8 y B12.*

- **Estado observado (`match_id="match-asp-042"`, `state_rev=15`, `world_tick=14`, `obs_age_ms=42`)**:
  - Vista global: `fab_press_1` reporta salud aparente `0,88`, `energy_kj=216000` (`60,0 kWh`).
  - Canal privado `maintenance` (`obs_age_ms=18`): alerta `THERMAL_GUIDE_DRIFT` (`drift=0,42 mm > 0,25 mm`, `true_health=0,54`), emite `veto_assets=["fab_press_1"]`.
  - Canal privado `logistics` (`obs_age_ms=21`): sombra polar activa (`shadow_derate=22,0 kWh`, `safety_reserve=10,0 kWh`) → **energía neta asignable = `28,0 kWh` (`100800 kJ`)**.
- **Dos acciones candidatas**:
  - **Candidata A** *(origen `operations`, llegada en `rev=14`)*: `FABRICATE_PART` en `fab_press_1`, requiere `45,0 kWh` + `1 ore`, `priority=75`.
  - **Candidata B** *(origen `maintenance`, llegada en `rev=15`)*: `INSPECT_AND_CONDITION` (`repair_asset`) en `fab_press_1`, requiere `15,0 kWh` + `1 part`, `priority=86`.
- **Resolución capa por capa**:
  1. **Capa Modelo / Especialista** *(opcional)*: System-1 clasifica `THERMAL_GUIDE_DRIFT` con `p_max=0,93`, `p_second=0,04` (razón `23,25 ≥ 2,0`) y propone reparar (`B`) antes de fabricar (`A`).
  2. **Capa Determinista (`verify_action` + `FSM_SmartRules`)**: evalúa condición cerrada de reparación (`ciclos_restantes R ≥ d_rep + 1`) y verifica energía neta (`15,0 ≤ 28,0 kWh`). Rechaza **A** determinísticamente por **3 guardas simultáneas**: `STALE_REVISION (14 < 15)`, `MAINTENANCE_VETO (fab_press_1)` e `INSUFFICIENT_ENERGY (45,0 > 28,0 kWh)`. Aprueba **B** como `FEASIBLE`.
  3. **Controlador (Escritor Único)**: retuvo **A** en `DEFERRED_QUORUM` hasta recibir logística + mantenimiento; al cerrar quórum en `rev=15`, selecciona **B**, genera `action_id = sha256("match-asp-042:15:maintenance:fab_press_1:INSPECT_AND_CONDITION")[:16] = "act-8261b85087d61788"`, y escribe `INTENT_WRITTEN` + `pre_state` en SQLite WAL y JSONL.
  4. **Envío**: despacha `ActionCommand(action_id="act-8261b85087d61788", expected_rev=15, asset_id="fab_press_1", expires_at_tick=16, resource_req={"energy_kj": 54000, "parts": 1})`.
  5. **Prueba de que el mundo cambió (`Reconciler`)**: recibe `SubmitReceipt(status="ACCEPTED", server_revision=16)` y la siguiente `ObservationEnvelope(state_rev=16)` con `action_id in last_applied_action_ids` (o, en Nivel 0, *State-Diff* por activo): `fab_press_1.true_health: 0,54 → 0,94`, `thermal_drift_mm: 0,42 → 0,02`, `net_allocatable_kwh: 28,0 → 13,0` (`ΔE = -15,0 kWh`). Solo entonces el ledger pasa a `COMMITTED` y se acredita el evento.

---

## 3.2 Contrato, simulador gradual y plan de adaptación

### Frontera mínima canónica (`src/swarm_rocket/contracts.py`) · Decisión D9

Todas las unidades se normalizan en el adaptador a **SI canónicas** (`m`, `kJ`, `kg`, `ms`, `s`), eliminando la incompatibilidad `energy`/`energy_kj`/`coarse_energy_kwh` detectada en DR1–DR3 (bug B5):

| Objeto | Campos obligatorios mínimos |
| :--- | :--- |
| **`ObservationEnvelope`** | `match_id`, `episode_id`, `scenario_id`, `seed`, `schema_rev`, `state_rev`, `world_tick`, `world_ts_ms`, `wall_clock_s`, `observed_at_world_ms`, `obs_age_ms`, `sensor_ages_ms: dict[str, int]`, `unit_id`, `phase`, `milestones: tuple[str, ...]`, `resources: dict[str, float]`, `reserves: dict[str, float]`, `assets: dict[str, AssetState]`, `queues`, `telemetry`, `legal_options`, `last_applied_action_ids: tuple[str, ...]`, `last_ack`, `deadline_ms`, `budget_remaining`. |
| **`ActionProposal`** | `proposal_id`, `origin`, `asset_id`, `action_type`, `params`, `resource_req`, `precondition`, `expected_rev`, `expires_at_tick`, `ttl_ms`, `priority`, `veto_assets`, `expected_post`, `evidence`, `advisor_meta`. |
| **`ActionCommand`** | Hereda propuesta aprobada + `match_id`, `action_id` determinista (`sha256[:16]`), `created_at_world_ms`, `expires_at_ms`, `idempotency_key`. |
| **`SubmitReceipt` / `ReconcileOutcome`** | `action_id`, `state` *(uno de los 5 estados abajo)*, `reason_code`, `server_revision`, `ack_ts_ms`, `applied_in_rev`, `state_diff_evidence`, `quarantined_asset`, `retryable`. |

**Dueño del estado autoritativo**: el **simulador oficial** es la única fuente de verdad del mundo físico; dentro de nuestro proceso, el **Coordinador (escritor único)** es el único propietario autorizado a actualizar el ledger durable y comprometer acciones (`single-writer`). Ningún especialista ni modelo muta estado compartido ni llama `submit()`.

### Taxonomía estricta de 5 estados de acción

| Estado | Códigos internos | Significado operativo | Efecto en ledger y puntuación |
| :--- | :--- | :--- | :--- |
| **1. Válida** | `FEASIBLE` | Supera `verify_action` y `validate()` (`obs_age_ms ≤ max_obs_age_ms`, activo libre, reservas intactas, plazo suficiente). | Se graba `INTENT_WRITTEN` antes de red; aún sin efecto en mundo. |
| **2. Aceptada** | `ACCEPTED` | El servidor acusó recepción en `SubmitReceipt` (`server_revision ≥ base_revision`). | Pasa a `IN_FLIGHT_ACKED`; espera confirmación física en `obs(rev+1)`. |
| **3. Aplicada** | `RECONCILED_APPLIED` / `COMMITTED` | Efecto físico confirmado (`action_id ∈ last_applied_action_ids` o *State-Diff* verificado por activo). | **Único estado que acredita hitos** y libera bloqueo del activo. |
| **4. Rechazada** | `LOCAL_REJECT_STALE`, `LOCAL_REJECT_INVALID`, `REJECTED_STALE`, `REJECTED_CONFLICT`, `REJECTED_INVALID`, `EXPIRED`, `RECONCILED_NOT_APPLIED` | Sin efecto físico; incrementa `rejected_actions` si fue rechazo del servidor. | Libera activo y dispara re-observación / replanificación inmediata. |
| **5. Resultado incierto** | `PENDING`, `UNCERTAIN_TRANSPORT`, `AMBIGUOUS_HALT` | Timeout/desconexión/ACK perdido post-despacho. **Prohibido reintentar a ciegas sin idempotencia.** | Activa bloqueo *single-flight* por `asset_id` y protocolo de reconciliación; si persiste ambigüedad → `asset_quarantine`. |

### Estrategias ante deriva de reloj, pérdida de acuse y falta de idempotencia (Niveles 2 / 1 / 0)

El adaptador detecta capacidades en la primera sonda y degrada automáticamente:
- **Nivel 2** (`revision` + `action_id` idempotente + TTL): reenvío seguro con la misma `Idempotency-Key` dentro de TTL; reconciliación exacta por `last_applied_action_ids` o `GET /actions/{id}`.
- **Nivel 1** (solo `revision` o solo `action_id`): si falta idempotencia, prohibir reintentos tras `TimeoutError`; reintentar únicamente ante HTTP `429` pre-commit con backoff determinista.
- **Nivel 0** (sin `revision` ni idempotencia): activar bloqueo *single-flight* por `asset_id`, serializar commits por activo (corrige bug B7), y aplicar **escalera de reconciliación corregida** (corrige bugs B5–B6):
  1. Si el crash ocurrió en **`INTENT_WRITTEN`** (antes de invocar red) → cerrar directo como `RECONCILED_NOT_APPLIED` aunque `live.state_rev` haya avanzado por otros equipos.
  2. Si ocurrió en **`IN_FLIGHT`** → consultar `GET /actions/{id}` o `last_applied_action_ids`.
  3. Si no existen → verificar `expected_post` **por `asset_id` específico** + delta energético → si coincide: `RECONCILED_APPLIED`; si expiró `expires_at_tick` sin rastro: `RECONCILED_NOT_APPLIED`; si otro evento contaminó el activo: `AMBIGUOUS_HALT` + `asset_quarantine` (manteniendo el resto de activos operativos).
- **Cuando el reloj avanza durante consulta al modelo** *(corrige bug B12)*: al detectar `live_obs.state_rev > base_rev` o `TimeoutError`, **descartar** la respuesta del modelo **y jamás ejecutar el fallback calculado sobre el `obs` viejo**; re-observar `live_obs` y recalcular `local_rule_fallback(live_obs)` (o `NOOP`/`abort_hold_orbit` seguro).

#### Trazas reproducibles antes / después por tipo de evento

| Caso reproducible | Estado ANTES (`rev`, activo, recurso) | Evento inyectado | Acción de control | Estado DESPUÉS + Veredicto |
| :--- | :--- | :--- | :--- | :--- |
| **T-A · Aplicada válida** (Esc. A, `seed=42`) | `rev=0`, `vehicle=ACTIVE`, `energy=10`, `milestones=()` | Normal | `PRE_LAUNCH_CHECK` (`action_id=a1`) | `rev=1`, `energy=9`, `milestones=("M1",)` → **`RECONCILED_APPLIED`** |
| **T-B · Reloj avanza durante consulta** (FX-10 corregido) | `rev=1005`, `pad_a_clear=True`, `pad_b_clear=True` | Modelo tarda 420 ms; a los 200 ms `rev→1006` con `pad_a_clear=False` | Descarta modelo (`stale_revision`), re-observa `rev=1006`, recalcula `local_rule_fallback(rev=1006)` → `deorbit_pad_b` | `rev=1007`, aterrizaje seguro en `pad_b` → **`REJECTED_STALE` (modelo) + `RECONCILED_APPLIED` (fallback vivo)** |
| **T-C · ACK perdido sin idempotencia** (Nivel 0, T4) | `rev=20`, `fab_press_1=IDLE`, `energy_kj=108000` | Servidor aplica `REPAIR` (`rev→21`) pero se corta socket antes del ACK | Ledger queda `IN_FLIGHT`; prohíbe reenvío; `observe()` ve `fab_press_1.health 0,54→0,94` y `ΔE=-54000 kJ` | `rev=21`, 0 dobles commits, activo liberado → **`RECONCILED_APPLIED`** |
| **T-D · Crash pre-envío con avance externo** (Bug B6 corregido) | `rev=30`, `pad=FREE` | `SIGKILL` tras grabar `INTENT_WRITTEN`, antes de `submit()`; rival avanza `rev→31` | Al reiniciar, estado es `INTENT_WRITTEN` (pre-red) → omite *State-Diff* y cierra sin cuarentena | `rev=31`, activo no bloqueado → **`RECONCILED_NOT_APPLIED`** |
| **T-E · Resultado incierto ambiguo** (Nivel 0) | `rev=40`, `press_2=BUSY`, `energy_kj=90000` | Timeout post-envío + tormenta externa cambia energía y daña `press_2` simultáneamente | *State-Diff* no distingue efecto propio de daño externo | `rev=42`, `press_2` en `asset_quarantine` hasta inspección manual/sonda; otros activos operan → **`AMBIGUOUS_HALT`** |

### Laboratorio gradual de 4 niveles (DR1 + DR2 + DR3 + DR6)

| Nivel / Escenarios | Incertidumbre que resuelve | Condición de éxito | Costeo de ejecución | Fidelidad suficiente |
| :--- | :--- | :--- | :--- | :--- |
| **Nivel A · Discreto** (`S1_TURN_MISSION` / DR1 Esc. A) | Contrato canónico, precedencias M0→M4, reservas y determinismo SHA-256 bit a bit. | `hash_A42` reproducible (`4c1901e1ccffaf1f` en smoke DR1 `[Resultado reproducido]`), 0 violaciones, 100 % completado en seeds válidas. | `<1 ms/ep` (`30,52 ms` suite smoke en VM `[Resultado reproducido]`); **$0**. | Suficiente para validar adaptador, verificador y `V1_RULES_FSM` sin ruido temporal. |
| **Nivel B · Reloj y fallos de red** (`S2_WALLCLOCK_DRIFT`, `S4_PARTIAL_OBS` / DR1 B1–B2) | Reloj externo (1 Hz y 5 Hz), observaciones tardías, deriva `state_rev`, ACK perdidos, duplicados y reconexión. | 0 dobles commits, 0 crashes en `B1/B2` (corrigiendo bug B3), degradación Nivel 2/1/0 verificada, recuperación `<1 ms` p95 en ledger. | `~2–5 ms/ep` (sim reloj) o tiempo real en sonda 5 Hz; **$0**. | Suficiente para endurecer protocolo de transporte y reconciliación antes del evento. |
| **Nivel C · Planta industrial** (`S3_IND_MAINT` / DR1 C + DR2 planta `M=6..16` + DR3 `SpaceShipyardEnv`) | Energía solar/sombra polar, extracción, refinado, fabricación, colas multi-activo, deriva térmica oculta, mantenimiento y vetos. | `V1` supera M4 en planta 1-activo; `RHC-MILP` supera `+15 %` lotes en `M≥3` con `warm p95 ≤ 50 % tick`; `swarm-3`/`single-async` alcanza `240/240` con canales locales. | `~5–60 ms/ep` local (`20,6 s` 2.400 eps en VM 14 workers `[Resultado reportado · DR6 L315]`); **$0**. | Suficiente para decidir E1/E2 y detectar trampas codiciosas sin física 6-DOF costosa. |
| **Nivel D · Holdout sellado** (`S5–S8` cifrado `age` · DR6) | Generalización fuera de distribución: avería oculta (`S5`), conflicto `state_rev` (`S6`), ACK perdido + drift v1.0→v1.1 (`S7`), reserva obligatoria ≥18 % (`S8`). | Superar reglas de promoción pre-registradas sobre código congelado (`freeze-eval-v1`), 0 fugas de holdout. | Deterministas `<30 s` en VM; `V4B` live ~21 min / `~$103` (o `$0` con créditos) `[Supuesto / DR6 L317]`. | Máxima fidelidad anti-overfitting alcanzable sin el simulador oficial. |

### Plan de adaptación a las 3 posibles formas del contrato oficial

| Rama del organizador | Qué se cambia | Qué se reutiliza intacto | Acción mínima que prueba interpretación correcta |
| :--- | :--- | :--- | :--- |
| **Rama 1 · SDK con acciones o metas de alto nivel** (REST/Python/TS) | Solo `SDKTransport` (y añadir `GoalCompiler` entre `propose()` y `validate()` si el SDK solo acepta objetivos declarativos `set_goal`/`keep_goal`). | `contracts.py`, `SwarmAdapter`, `verify_action`, `DurableLedger`, `V1/RHC-A*/MILP`, `advisor.py`. | 1 ciclo `observe() → submit(acción inocua / M0) → observe()` verificando `state_rev` incrementado o recurso/estado mutado en JSONL. |
| **Rama 2 · Sesión de mensajes con estado rápido** (WebSocket / `<500 ms/tick`, estilo *The Valley*) | `MessageSessionTransport` (`asyncio` inbox + correlación `action_id` + reconexión exponencial); activar modo táctico rápido (`<15 ms` determinista + *Real-Time Chunking* + Fable estrictamente asíncrono; desactivar MILP si `p95 > 50 % tick`). | `contracts.py`, `verify_action`, `DurableLedger`, `FSM_SmartRules`, `RHC-A*`, `Reconciler`. | Capturar 2 snapshots consecutivos para medir `tick_ms` empírico → enviar 1 comando con `ttl_ms` → correlacionar `command_ack` + siguiente snapshot con cambio aplicado. |
| **Rama 3 · Runner que evalúa código o políticas** (callback `on_tick(obs) -> action` o evaluación estática offline) | Envolver con `LocalRunnerBridge` (inversión de control pasiva, corrigiendo bug B1); si es estático offline, activar `V5_FACTORY_SWARM` (síntesis Fable ≤3 rondas con pruebas compiladas *Zero-Call*). Si exige **TypeScript**, portar **solo ~220 LOC** (`types.ts`, `adapter.ts`, `dispatcher.ts`, `@anthropic-ai/sdk`) manteniendo fixtures JSON compartidos. | Fixtures JSON, `verify_action` (o equivalente TS de ~80 LOC), lógica de políticas y métricas de `swarm_eval`. | En `t=0` volcar JSON crudo de observación y devolver primera acción legal verificada; en `t=1` confirmar delta físico esperado en `reconcile()`. |

---

## B. Plan de construcción antes del evento (Viernes 11 dic 2026)

### Auditoría de lo existente en `/home/user` (`verificado en vivo · 11 dic 2026`)

- `/home/user` contiene un proyecto ajeno (`rhi_sim` en `pyproject.toml`, `.venv` con `scipy 1.18.1`, `numpy 2.5.5`, `pandas 3.1.2`, `pyyaml 6.0.4`), `.env.event` / `.env.bakeoff` (no leídos), y `/home/user/swarmrocket/` con los **6 informes Deep Research**. No existe el ZIP ni código del laboratorio previo de 1.200 partidas.
- **Regla de aislamiento**: crear el repositorio limpio en **`/home/user/swarm-rocket`** (nunca en `/home/user`) y colocar las pruebas ocultas de E4 y el holdout de DR6 **fuera del árbol Git** (`/home/user/swarm-rocket-eval-sealed/`, permisos `0400`/`0500`) para eliminar la fuga detectada en DR4 (bug B9).

### Paquetes de construcción ordenados por ruta crítica

| Paquete | Objetivo y vínculo DR | Estado de piezas | Insumos y cambios / archivos | Resp. | Tiempo | Dep. | Resultado y Prueba de aceptación | Recortar / Posponer si... |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **P0 · Entorno e higiene** | Congelar Python 3.12 + `uv.lock`, instalar herramientas faltantes, opt-out telemetría `agy` (DR2, DR4, DR6, auditoría VM) | `[Construir]` entorno aislado | `/home/user/swarm-rocket/pyproject.toml`, `uv.lock`, `.gitignore`; instalar `tmux`, `age`, `claude`, `opencode`; venv aislado para `ortools==9.15.6755`; `agy /config` telemetría OFF | Infra | 20 min | — | `uv sync --frozen` verde en VM y Mac; `agy models` + `agy -p` 60 s smoke (verificar `--mode=auto` vs `--mode accept-edits` sin `bwrap`) | Posponer `opencode` y venv `ortools` si falta tiempo; **nunca** posponer `uv.lock` ni `age`. |
| **P1 · Contrato, Simulador A/B/C, Adaptador y Ledger** | Núcleo ejecutable + corregir bugs **B1–B3, B5–B8** (DR1 §4–6, DR3 §4–6) | `[Modificar]` prototipos DR1/DR3 + `[Construir]` `contracts.py` | `src/swarm_rocket/{contracts,adapter,ledger,sim_lab}.py`, `fixtures/public/*.json`, `tests/test_contract_adapter_ledger.py` | Arq. / Sist. | 45 min | P0 | Smoke DR1 rc=0 (`hash_A42` reproducible), `ScenarioB/C` sin `KeyError`, suite T3+T4 (`kill -9` + ACK perdido = **0 dobles commits**), 100 % tests verdes | **Inrecortable** (ruta crítica absoluta). |
| **P2 · Verificador y Baseline `V1_RULES_FSM`** | Árbitro externo `verify_action` (corrigiendo **B4**) + política base de recuperación (DR2 §3–4) | `[Modificar]` prototipo DR2 + `[Construir]` `fsm_rules.py` | `src/swarm_rocket/{verify_action,fsm_rules}.py`, `tests/test_fsm_and_verifier.py` | Planif. | 35 min | P1 | 4/4 pruebas F1/F1b-C + F1–F6/M1–M3 verdes; `V1` completa Esc. A y supera M1–M4 en planta 1-activo con 0 violaciones | **Inrecortable** (base y rollback del sábado). |
| **P3 · Harness de evaluación ciega y Holdout** | Runner CRN 4 streams + `dashboard_min.py` (corrigiendo **B13–B14**, añadir `tabulate`, BCa seguro) + holdout cifrado S5–S8 fuera del repo (DR6 §3–5) | `[Modificar]` código DR6 + `[Construir]` generador S5–S8 | `src/swarm_eval/{runner,fixtures,dashboard_min}.py`, `configs/scenario_manifest.yaml`, `/home/user/swarm-rocket-eval-sealed/holdout.tar.gz.age` | Eval. | 45 min | P2 | Smoke `n=24` rc=0, `dashboard_min.py` genera `scoreboard.md` sin error incluso en A/A (`diff==0`), `env_freeze.sha256` calculado del YAML real | Posponer A/B de `Inspect AI` / `MLflow` (`--group eval-ab`); **nunca** posponer runner + DuckDB. |
| **P4 · Mejora 1 (E1+E2: `RHC-A*`, `RHC-MILP` residente y `swarm-3`)** | Planificación multi-paso + solver HiGHS residente (`highspy==1.16.1`) + coordinador 3 roles con revisión secuencial (DR2 §5, DR3 §3) | `[Construir]` + `[Modificar]` DR2/DR3 | `src/swarm_rocket/{planner_mission_astar,planner_industry_milp,coordinator}.py`, `tests/test_planners_and_swarm.py` | Planif. / Sist. | 60 min | P3 | Correr **E1** (Mac+VM, `/usr/bin/time` RSS, 5/5 determinismo) y **E2**; rollback `PLANNER_MODE=fsm_only` y `SWARM_MODE=single-async` probado | Si falta tiempo, recortar `ortools` CP-SAT y `SimPy` A/B; priorizar `RHC-A*` + `HiGHS` residente + `single-async`. |
| **P5 · Mejora 2 (E3: `advisor.py` + System-1 + Fable asíncrono)** | Integrar clientes Claude 5.x (sin parámetros 400) + `typesafe-sdk` + worker Fable asíncrono + *Verified Shared Archive*, corrigiendo **B11–B12** (DR5 §3–6) | `[Modificar]` `advisor.py` DR5 + `[Construir]` worker async | `src/swarm_rocket/{advisor,verified_archive}.py`, `tests/test_advisor_fx01_11.py` | Modelos | 45 min | P3 | 12/12 fixtures FX-01..FX-11 verdes (incluido FX-10 fallback vivo y validación `mode="plan"`), 0 params prohibidos Claude 5.x; smoke live si hay claves | Posponer llamadas live de `Jev` o `Foundry` si no hay credenciales hoy; dejar tests offline + mocks listos. |
| **P6 · Fábrica de software (`E4`) + Ensamble (`E5`) + Simulacro** | Materializar `swarm-rocket-lab` corrigiendo **B9–B10** (suite oculta fuera del repo, sin `eval`), correr E4 (Ancla 2 + Corrida puente), E5 y ensayo de rollback (DR4 §4–6, DR6 §5) | `[Modificar]` `bootstrap_lab.py` DR4 + `[Construir]` script E5 | `/home/user/swarm-rocket-lab/`, `/home/user/swarm-rocket-eval-sealed/tests_hidden/`, `scripts/run_e4_e5.sh` | DevOps | 40 min | P4, P5 | E4 produce tabla `[min, max]` con `.denied_actions == []`; E5 verificado en holdout; tag `pre-event-ready` | Si falta tiempo, ejecutar solo Caso A + Drift en E4 y ensayo de rollback 10 min. |
| **P-Sat · Adaptación en sede** | Conectar starter oficial, ajustar recetas, scoring oficial y cuotas (DR1–DR6) | `[Decidir con brief]` | `src/swarm_rocket/transports/official.py`, `configs/official_recipes.yaml` | Todo el equipo | Sábado T+0..50 | Kickoff | `good-m0` (≤T+30) y `good-m1` M1 oficial verificado (≤T+50) | Ver plan de contingencias Sección D. |

> **Ruta mínima si queda poco tiempo hoy** (~2,5 h): ejecutar únicamente **P0 + P1 + P2 + P3 + P4 (`RHC-A*` + `single-async`)** y el bloque offline de P5 (FX-01..FX-11), dejando fuera `ortools`, `SimPy`, `Inspect/MLflow` y corridas live de P5.  
> **Ampliación si el benchmark temprano muestra margen**: añadir A/B `highspy==1.16.1` vs `ortools==9.15.6755` en planta heterogénea, A/B `Inspect AI` vs `MLflow` (<5 min), y smoke real de `microsoft-decision-1.1` en Foundry `westus`.

### Árbol de repositorio propuesto (`/home/user/swarm-rocket`)

```text
/home/user/swarm-rocket/                 # Repo Git aislado (NO en /home/user)
├── pyproject.toml                       # Python 3.12 + deps fijadas (incl. tabulate, highspy==1.16.1)
├── uv.lock                              # Lockfile universal Mac ARM64 + Linux x86_64
├── .gitignore                           # Excluye .env*, runs/, *.sqlite*, *.key
├── configs/
│   ├── scenario_manifest.yaml           # S1–S8, semillas CRN 4 streams, presupuestos
│   └── recipes_lab.yaml                 # Recetas de misión e industria (reemplazable tras brief)
├── fixtures/public/                     # Fixtures JSON compartibles si se porta a TypeScript
├── src/
│   ├── swarm_rocket/
│   │   ├── contracts.py                 # Contrato canónico unificado SI + 5 estados (D9)
│   │   ├── adapter.py                   # Tubería 5 etapas + detección Nivel 2/1/0 (B1–B2 fix)
│   │   ├── transports/
│   │   │   ├── local_sim.py             # Puente a sim_lab.py
│   │   │   ├── sdk_http.py              # Plantilla Rama 1 (SDK/REST + GoalCompiler)
│   │   │   ├── ws_session.py            # Plantilla Rama 2 (WS/mensajes rápidos)
│   │   │   └── runner_bridge.py         # Plantilla Rama 3 (callback on_tick)
│   │   ├── verify_action.py             # Árbitro determinista independiente (B4 fix)
│   │   ├── fsm_rules.py                 # V1_RULES_FSM (base y modo de recuperación)
│   │   ├── planner_mission_astar.py     # RHC-A* en tuplas enteras (H=6–10, 10 ms)
│   │   ├── planner_industry_milp.py     # Daemon residente RHC-MILP HiGHS (H=5–8, 50 ms)
│   │   ├── coordinator.py               # single-async / swarm-3 secuencial (B5–B8 fix)
│   │   ├── ledger.py                    # SQLite WAL + JSONL + reconciliador 3 niveles
│   │   ├── advisor.py                   # System-1 + Claude 5.x + Fable async (B11–B12 fix)
│   │   ├── verified_archive.py          # Archivo compartido verificado (reinicio <=3 ciclos)
│   │   └── sim_lab.py                   # Escenarios A, B1, B2, C (B3 fix)
│   └── swarm_eval/
│       ├── runner.py                    # Harness ciego CRN, 3 relojes, cold/warm, A/A, PACE
│       ├── fixtures.py                  # Generador público + lector holdout sellado
│       └── dashboard_min.py             # DuckDB + McNemar/Wilcoxon/BCa/Holm (B13–B14 fix)
├── tests/                               # Suite pública unitaria e integración
├── scripts/
│   ├── smoke_local.sh                   # Partida conocida + verificaciones básicas
│   └── rollback.sh                      # Vuelta instantánea a tag inmutable good-*
└── artifacts/                           # env_freeze.sha256, RESULTS.sha256

/home/user/swarm-rocket-eval-sealed/     # FUERA del repo Git (0500/0400, anti-fuga B9)
├── holdout_sealed.tar.gz.age            # Escenarios ocultos S5–S8 cifrados con age
└── tests_hidden/test_hidden_suite.py    # Suite oculta para E4 inaccesible a worktrees
```

### Comandos operativos (verificados vs. esqueletos)

```bash
# 1. Verificación real de herramientas en esta VM [Verificado en vivo 11 dic 2026]
python3 --version && uv --version && sqlite3 --version && /home/user/.local/bin/agy --version
/home/user/.local/bin/agy models && /home/user/.local/bin/agy usage --json

# 2. Arrancar el laboratorio limpio y congelar entorno [Esqueleto P0]
mkdir -p /home/user/swarm-rocket && cd /home/user/swarm-rocket
uv init --python 3.12 && uv add "numpy>=2.1" "scipy>=1.14" "pandas>=2.2" "pyyaml>=6.0" \
  "duckdb>=2.0.1" "tabulate>=0.9" "highspy==1.16.1" "anthropic>=2.19.0" \
  "typesafe-sdk[zstd]==0.7.6" "azure-identity>=1.19" "httpx>=0.27" "pytest>=8.3"
uv lock && uv sync --frozen
shasum -a 256 configs/scenario_manifest.yaml uv.lock > artifacts/env_freeze.sha256

# 3. Ejecutar partida conocida (determinismo SHA-256) y suite de pruebas [Esqueleto P1–P2]
uv run pytest -q tests/
uv run python -m swarm_rocket.sim_lab --scenario A --seed 42 --variant V1_RULES_FSM --out runs/known_a42.jsonl

# 4. Correr Smoke Test (n=24) y Benchmark de selección (holdout sellado) [Esqueleto P3]
uv run python -m swarm_eval.runner --manifest configs/scenario_manifest.yaml --suite smoke_test \
  --variants V1_RULES_FSM,V2_SEARCH_HORIZON,V3_SWARM_COORD --workers 6 --out runs/smoke_latest
uv run python -m swarm_eval.dashboard_min runs/smoke_latest/episodes.jsonl V1_RULES_FSM \
  > runs/smoke_latest/scoreboard.md

# 5. Leer trazas y diagnosticar fallos con DuckDB [Esqueleto P3]
uv run python -c "import duckdb; print(duckdb.sql(\"SELECT variant_id, scenario_id, count(*) n, \
  avg(milestone_reached) avg_m, sum(rejected_actions) rej, sum(timeout_flag) to_cnt \
  FROM read_json_auto('runs/smoke_latest/episodes.jsonl') GROUP BY 1,2 ORDER BY 1,2\").df())"

# 6. Recuperar una versión que pasa (<10 s) [Verificado estándar Git]
git worktree add ../wt-recovery good-m1
PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false \
  uv run --directory ../wt-recovery python -m swarm_rocket.runner --verify-only
```

### Encargo listo para copiar a Antigravity CLI (`agy`) · Paquete 1

> **Nota verificada en vivo**: usar `/home/user/.local/bin/agy` (no `antigravity`), desactivar telemetría en `/config` antes del evento, no invocar `/goal` dentro de `-p --output-format json`, y confirmar primero si `--mode=auto` opera sin `bwrap` (si falla, sustituir por `--mode accept-edits`).

```bash
/home/user/.local/bin/agy -p \
  --model gemini-4-neon-medium \
  --mode accept-edits \
  --output-format json \
  --print-timeout 300s \
  "Construye el Paquete 1 de Swarm-rocket en el repositorio aislado /home/user/swarm-rocket (NO modifiques nada fuera de /home/user/swarm-rocket).
ALCANCE:
1. Inspecciona como referencia de diseño y contratos únicamente:
   - /home/user/swarmrocket/Simulador y Adaptador para FrontierSwarms.md (escenarios A/B1/B2/C, tubería 5 etapas, niveles 2/1/0)
   - /home/user/swarmrocket/Coordinación y Recuperación en Swarms.md (ledger SQLite WAL + JSONL, reconciliador 3 niveles)
2. Crea e implementa:
   - src/swarm_rocket/contracts.py: contrato canónico unificado en SI (m, kJ, kg) con ObservationEnvelope, ActionProposal, ActionCommand, SubmitReceipt, ReconcileOutcome y taxonomía de 5 estados (FEASIBLE, ACCEPTED, RECONCILED_APPLIED/COMMITTED, REJECTED_*/EXPIRED/RECONCILED_NOT_APPLIED, PENDING/UNCERTAIN_TRANSPORT/AMBIGUOUS_HALT).
   - src/swarm_rocket/sim_lab.py: simulador determinista stdlib con Escenarios A, B1, B2 y C. Corrige obligatoriamente: (B3) en B1 ignite_stage debe acreditar 'LAUNCH' y validar ventana [window_open_tick, window_close_tick]; en C usar self.assets.get() sin KeyError ante asset_id inválido.
   - src/swarm_rocket/adapter.py y src/swarm_rocket/transports/local_sim.py: adaptador 5 etapas desacoplado del transporte. Corrige obligatoriamente: (B1) no leer transport.world.clock.* ni world.clock.world_ts_ms; inyectar tick_ms por config/sonda; (B2) reconciliación Nivel 0 genérica por expected_post + delta energético, nunca hardcodeada a pad_locked_by.
   - src/swarm_rocket/ledger.py y src/swarm_rocket/coordinator.py: SQLite WAL + JSONL + single-async. Corrige obligatoriamente: (B5) clave canónica única energy_kj; (B6) crash en INTENT_WRITTEN (pre-red) cierra siempre como RECONCILED_NOT_APPLIED sin cuarentena aunque live.state_rev avance; (B7) en Nivel 0/1 serializar commits o reconciliar por asset_id sin exigir rev==base+1; (B8) vetar toda acción en asset_id vetado (salvo reparación), conjunto SAFETY_GATED_ACTIONS, y nunca reintentar ciegamente tras TimeoutError (solo HTTP 429 con backoff determinista).
   - fixtures/public/scenario_a_seed42.json y tests/test_p1_core.py.
SALIDA Y PRUEBAS DE ACEPTACIÓN OBLIGATORIAS:
- Ejecuta 'uv run pytest -q tests/test_p1_core.py' verificando: (a) determinismo SHA-256 idéntico en 2 corridas de Escenario A seed=42; (b) B1 acredita LAUNCH y rechaza fuera de ventana; (c) C rechaza asset_id inexistente sin excepción; (d) prueba de crash en INTENT_WRITTEN con avance externo de revisión cierra sin cuarentena; (e) pérdida de ACK en Nivel 0 produce 0 dobles commits; (f) veto de mantenimiento bloquea LAUNCH_STAGE y FABRICATE_PART.
- Reporta archivos creados, resumen de diff y salida exacta de pytest."
```

---

## C. Plan de experimentación y selección (Ensayos E1–E5)

### Protocolo estadístico, control de sesgos y métricas (DR6 §3–§4)

1. **Dos tamaños fijos**:
   - **Smoke test** (`n=24` en local: 4 públicos × 4 semillas + 8 sondas; `n=8` rápido el sábado): **jamás elige ganador** (potencia McNemar ~0 % en `n=8`, MDE `0,991σ`); solo valida interfaz, 0 crashes, cuotas y efecto físico `[Resultado reportado · DR6 L298–300]`.
   - **Benchmark de selección** (`N=480` semillas emparejadas/variante = 8 escenarios × 60 semillas, CRN con 4 streams independientes): potencia McNemar **99,9 %** (**99,4 %** tras Holm-Bonferroni `m=4`) para `+10 pp` y **95,0 %** incluso bajo parada secuencial *anytime-valid* `[Resultado reportado · DR6 L301–307]`.
2. **Controles obligatorios**: **Control A/A** previo para calibrar el piso de ruido `Δ_A/A`; **congelar código y parámetros** (`git tag freeze-eval-v1`) antes de descifrar el holdout `S5–S8`; aleatorizar orden de variantes por semilla; separar **frío / warmup (3 eps) / caliente**, **3 relojes** (`sim_clock`, `wall_clock_sim`, `wall_clock_real`) y **conocimiento de transiciones** (`known`, `partial`, `unknown`); **paridad de cómputo PACE** (comparar `V4B` live contra `k` muestras independientes al mismo presupuesto); inyectar en toda la matriz **avería oculta (`S5`), observación caducada (`S2/S4`), conflicto de recurso/revisión (`S6`), acuse perdido (`S7`) y demora/caída del modelo (`FX-07/FX-10`)**.
3. **Puntuación interna lexicográfica (`S_int`) y convivencia con scoring oficial**:
   $$S_{\text{int}} = 20 \cdot M + 10 \cdot C + 10 \cdot C \cdot \left(1 - \frac{\text{world\_clock\_s}}{H}\right)$$
   donde $M \in \{0,1,2,3,4\}$ es el último hito verificado por estado, $C \in \{0,1\}$ indica si completó el hito objetivo antes del horizonte $H$, y `world_clock_s` es el reloj de mundo. Completar M4 (`90–100`) domina estrictamente cualquier fallo en M3 (`60`). Si el scoring oficial difiere, se registran **ambas columnas** en JSONL: el **scoring oficial manda en las decisiones del sábado**, y `S_int` + fiabilidad actúan como desempate y señal diagnóstica.
4. **Contabilización de vencimientos, errores, resultados marginales y variante rápida en hito inferior**:
   - **Partidas vencidas (`TIMEOUT`)**: conservan crédito parcial del último hito $M$ verificado, con $C=0$, `world_clock_s = H`, `timeout_flag = 1`.
   - **Datos incompletos / crashes (`ERROR`/`NO_RESULT`)**: imputación estricta al peor caso (`M=0, C=0, S_int=0,0`); **nunca** se eliminan del denominador (corrige bug B14 `dropna()`).
   - **Resultados marginales o muestra corta (`n < 40` el sábado)**: potencia McNemar `<17,2 %` → **prohibido cambiar de arquitectura**; conservar la variante determinista más fiable y dedicar el tiempo a *log analysis* determinista de trazas fallidas.
   - **Variante rápida que se queda en un hito anterior**: por orden lexicográfico (`"the swarm that gets the furthest wins"`), **pierde siempre** frente a una variante más lenta que confirma un hito superior con fiabilidad y dentro de cuota; la reducción de latencia solo justifica simplificar política cuando ambas empatan en último hito verificado y tasa de completado (dentro de `Δ_A/A`) o cuando la más lenta viola el techo de reloj (`p95 > 70 % tick`) y pierde el hito en tiempo real.
   - **Medición de integración separada**: `ttfh_starter_min` (starter → primer hito M1), `setup_build_time_s`, `decision_latency_{cold,warm_p50,warm_p95}_ms`, `rejected_actions`, `duplicate_effects`, `recovery_ms`, CPU/RSS, `cost_usd` (incluyendo en el numerador el 100 % de llamadas vencidas/429 por cada 1.000 decisiones útiles) y `human_interventions_min`.

### Umbrales iniciales y su fundamento *(etiquetados `[Supuesto]` hasta calibrar con el brief)*

| Umbral inicial | Valor | Fundamento técnico |
| :--- | :--- | :--- |
| Coste de instalación de dependencia opcional | `≤ 10 min` (pre-evento) / `≤ 15 min` (sábado) `[Supuesto]` | En 270 min netos (~210–240 útiles), una dependencia que cuesta >15 min sin ≥`+8 pp` o `+1 hito` consume presupuesto crítico de M2–M4 (DR4, DR6). |
| Admisión de consulta al modelo (`MIN_ADMIT_MS`) | `140` (Jev) / `180` (MS-Decision) / `500` (Haiku) / `950` (Sonnet) / `2800 ms` (Fable async) `[Supuesto · DR5]` | Si `remaining_ms < MIN_ADMIT_MS` o `p95 > 60 %` del plazo, la respuesta llega vencida tras la deriva de estado y solo desperdicia cuota. |
| Techo de latencia del planificador determinista | `warm p95 ≤ 50 %` del tick; rollback si `> 70 %` durante 20 ticks o `> 2 TIMEOUT_NO_SOLUTION` `[Supuesto · DR2]` | Protege margen para red, serialización y reconciliación; si el solver rebasa el tick (p. ej. `57,8 ms` caliente en ticks de `25 ms`), `FSM_SmartRules` (0,01 ms) supera al solver en throughput efectivo. |
| Margen práctico mínimo de promoción | `≥ +1 hito mediano` o `≥ +8–10 pp` completado (o `≥ +5,0` en `ΔS_int` / `≥ +15 %` lotes) con IC95 BCa `> 0`, `p_Holm < 0,05`, `> Δ_A/A`, 0 violaciones `[Supuesto · DR2/DR6]` | Evita adoptar complejidad que no sobrevive al ruido real ni paga su coste de integración y riesgo de fallo. |

### Diseño detallado de los 5 experimentos (E1–E5)

| Ensayo | Hipótesis y Variantes | Cambios permitidos e Info disponible | Presupuesto y Semillas | Comando / Procedimiento `[Esqueleto]` | Resultado esperado, Métricas y Decisión |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **E1 · Política** | *H1*: mirar 6–8 pasos con `RHC-A*`/`RHC-MILP` aumenta avance y lotes bajo información parcial sin violar reloj.<br>**Vars**: `V1_RULES_FSM` vs `RHC-A* (H=6, 10ms)` vs `RHC-MILP highspy==1.16.1 (H=5–8, 50ms daemon)` (+ `CP-SAT` solo si duraciones heterogéneas). | Solo cambia el planificador; **mismo `verify_action`, adaptador y reservas**.<br>Estratificado en `known`, `partial`, `unknown`; caché OFF vs ON; `sim_clock` vs `wall_clock_sim`. | Mismo CPU (1 hilo/worker), RAM y horizonte `H=180 s`.<br>40 semillas locales (Mac+VM) + S1–S8 (`N=480` CRN). | `uv run python -m swarm_eval.runner --suite e1_policy --variants V1_RULES_FSM,V2_RHC_ASTAR,V2_RHC_MILP --clock-modes sim_clock,wall_clock_sim --knowledge partial,known --workers 14` + `/usr/bin/time -v` para RSS C++. | *Esp.*: A* `+15–27 pp` en misión; MILP `+15–30 %` lotes si `M≥3`, empate si 1 acción/tick.<br>*Decisión*: promover A*/MILP solo si supera umbrales, `warm p95 ≤ 50 % tick`, 0 violaciones; si 1 acción/tick o `tick < 50 ms`, mantener `V1`/`A*` sin MILP. |
| **E2 · Topología** | *H2*: `swarm-3` con visibilidad acotada y revisión secuencial vence a 1 controlador solo cuando hay canales privados/LLM y evita *overshoot* (`-41 pp`).<br>**Vars**: `single-async` vs `swarm-3` (`ops/log/maint`) vs `swarm-4` (`+flight`), con visibilidad simultánea vs secuencial y `verified_archive` ON/OFF. | Misma política calibrada y verificador; único cambio: enrutamiento de canales y coordinación.<br>A/B vista global vs canales privados (deriva térmica + sombra polar). | Igual presupuesto de lecturas RPC, tokens y `K≤4`.<br>240 semillas (T1/T2) + S3/S5/S6/S8 + inyección `SIGKILL` y ACK perdido. | `uv run python -m swarm_eval.runner --suite e2_topology --variants SINGLE_ASYNC,SWARM3_SIMUL,SWARM3_SEQ,SWARM4_SEQ --archive on,off --fault-inject kill9,ack_loss --workers 14` | *Esp.*: en reglas puras `single-async` empata a `swarm-3` con 8,8× menos latencia; con canales locales/LLM acotado, `swarm-3` secuencial + archivo supera monolítico y simultáneo.<br>*Decisión*: arrancar `single-async`; promover `swarm-3` secuencial solo si `> Δ_A/A`, arbitraje `≤15 % tick` y descartes `≤60 %`. |
| **E3 · Asesor** | *H3*: System-1 resuelve desempates ambiguos en `<1 s` y `Fable 5.2` asíncrono resuelve averías ocultas sin bloquear el tick.<br>**Vars**: `V4A_ADV_OFF` (mejor local) vs A/B #1 (`microsoft-decision-1.1` vs `jev-1.14.0`, control `haiku-5-5`) vs A/B #2 (`sonnet-5-5` síncrono vs `fable-5-2` asíncrono) + control PACE. | Mismo catálogo de opciones legales y mismo `verify_action` (con B11–B12 corregidos).<br>Pruebas FX-01..FX-11 + 6 permutaciones FX-04A/B + S5–S8. | Round-robin intercalado, `max_retries=0`, frío/caliente separados; mismo tope USD/tokens (PACE); inyección timeout/429/rev-drift. | `uv run python -m swarm_eval.runner --suite e3_advisor --variants V4A_ADV_OFF,V4_MS_DEC,V4_JEV,V4_SONNET_SYNC,V4_FABLE_ASYNC,PACE_CTRL --clock-modes wall_clock_real --llm-concurrency 4` | *Esp.*: System-1 mejora ambigüedad si `p95 ≤ 60 %` plazo; Fable síncrono vence >85 % en ticks cortos pero Fable asíncrono ahorra ≥2 ciclos en avería oculta.<br>*Decisión*: activar System-1 solo si permitido, FX-04A/B `≥85 %`, flip `≤5 %`, AUROC `≥0,75`, Wilson LCB95 `≥0,85`, `+5 pp`; Fable async si supervivencia post-revalidación `≥60 %` y 429 `≤15 %`. |
| **E4 · Desarrollo** | *H4*: Flujo secuencial es más rápido y seguro en T+0..T+30, mientras `agy` Orchestrator ahorra tiempo tras `good-m0` en cambios paralelos.<br>**Vars**: Manual Git vs Flujo B (`claude` secuencial) vs Flujo A (`agy Orchestrator Neon`) vs Flujo C (`opencode + Superpowers executing-plans`). | Mismo `starter-base` (Commit 0) en worktrees aislados; `tests_hidden/` **fuera del repo** (fix B9); sin `eval` bash (fix B10).<br>Ancla 2 (Gemini 4 en `agy` vs `opencode`) + Corrida puente (`Orchestrator` vs `Neon` vs `Hydrogen`). | `timebox` 15 min/caso, `--print-timeout 300s`, medir `T_setup` separado de `T_exec`.<br>Casos A, B, C + Drift v1→v2 (3 réplicas → reportar `[min, max]`, nunca p95 con `n<20`). | `bash /home/user/swarm-rocket-lab/scripts/run_e4_bench.sh --hidden-dir /home/user/swarm-rocket-eval-sealed/tests_hidden --flows manual,A,B,C --cases A,B,C,drift` | *Esp.*: secuencial gana en T+0..T+30; Orchestrator reduce `T_drift` en tareas disjuntas si `.denied_actions == []`.<br>*Decisión*: T+0..T+30 siempre secuencial; habilitar `agy Orchestrator` post-`good-m0` (máx. 2 worktrees) solo si reduce minutos sin bajar pase oculto ni superar 2 intervenciones humanas y con cuota 5h `>40 %`. |
| **E5 · Ensamble** | *H5*: la combinación de capas ganadoras de E1–E3 conserva su ventaja neta bajo reloj real, cuotas y caos simultáneo.<br>**Vars**: Ensamble ganador (`E1 + E2 + E3` + `DurableLedger`) vs mejor variante simple (`V1` o `E1` puro). | Ningún ajuste de hiperparámetros permitido tras `freeze-eval-v1`.<br>Holdout virgen completo (`S1–S8`, bloque semillas `38000–39999`) + tormenta de fallos simultáneos. | Reloj real, cuotas del evento, mismo hardware (VM 14 workers / 4 slots API), `N=480` CRN. | `age -d -i ~/.keys/holdout.key /home/user/swarm-rocket-eval-sealed/holdout_sealed.tar.gz.age \| tar -xz -C /tmp/holdout_ro && uv run python -m swarm_eval.runner --suite e5_ensemble --holdout-dir /tmp/holdout_ro --verify-clean-git --variants BEST_SIMPLE,ENSEMBLE_WIN --workers 14` | *Esp.*: el ensamble domina en M4 industrial y fallos ocultos, salvo contención de latencia.<br>*Decisión*: promover ensamble solo si supera a la mejor simple en `ΔS_int ≥ +5,0` / `+8 pp` (`p_Holm < 0,05`), 0 dobles commits y cuota `≤75 %`; si degrada, podar en orden inverso: System-1 → `swarm-3` → MILP → `V1`. |

### Matriz de candidatos finalistas (verificados al 10 dic 2026 + auditoría VM 11 dic 2026)

| Capa | Candidato finalista | Versión / Commit y Fecha | Licencia | Acceso / Red | Mac ARM64 / Linux | Arranque / Latencia est. | Cómo se desactiva |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Simulador | Python stdlib mínimo | Python `3.12.3` (VM) | PSF | Offline, 0 cuentas | Nativo ambos | `22,9 ms` frío (`[Reprod.]`) | Núcleo base |
| Simulador A/B | SimPy | `4.1.2` (`f4381649`, 24 may 2026) | MIT | Offline | Universal | `~35–60 ms` | `SIM_ENGINE=stdlib` |
| Planif. Misión | `RHC-A*` tuplas | Stdlib `heapq` | PSF | Offline | Nativo ambos | `1,94 / 6,19 ms` p50/p95 (`[Rep.]`) | `PLANNER_MODE=fsm_only` |
| Planif. Ind. A | HiGHS (`highspy`) | `1.16.1` (`ae2dc9e`, 2 dic 2026) | MIT | Offline | Wheels ARM64/Linux | Daemon residente (`~50 ms` warm; `scipy` warm `57,8 ms` `[Reprod.]`) | `PLANNER_MODE=fsm_only` |
| Planif. Ind. B | OR-Tools CP-SAT | `9.15.6755` (14 ene 2026) | Apache-2.0 | Offline (venv aislado) | Wheels ARM64/Linux | Daemon residente (`[Pend.]`) | `PLANNER_MODE=highs` |
| Durabilidad A | `asyncio+sqlite3 WAL+JSONL` | Stdlib (`sqlite3 3.45.1` VM) | PSF | Offline | Nativo ambos | `0,40–0,76 ms` p95 recup. (`[Rep.]`) | Núcleo base |
| Durabilidad B | DBOS Transact | `3.7.0` (`28192bd`, 24 nov 2026) | MIT (núcleo) | Local / Postgres | `py3-none-any` | Segundos | `LEDGER_BACKEND=sqlite` |
| System-1 A | `microsoft-decision-1.1` | 17 nov 2026 (Foundry GA) | Comercial Azure | Azure pago / Entra ID (`westus`) | `typesafe-sdk==0.7.6` | `161–446 ms` (`$0,042`/MTok in, `$0` out) | `ADVISOR_ENABLED=false` |
| System-1 B | `jev-1.14.0` | 14 oct 2026 | Comercial TypeSafe | API key + permiso brief | `typesafe-sdk[zstd]==0.7.6` | `70–241 ms` (`$0,042`/MTok in, `$0` out) | `ADVISOR_ENABLED=false` |
| LLM Estratégico | `claude-fable-5-2` | 9 nov 2026 | Comercial Anthropic | **Patrocinado evento** / 30d ret. | `anthropic>=2.19.0` | `4,2 s` TTFT / `12,46 s` E2E (`6,47 s` fast) | `ASYNC_FABLE=false` |
| LLM Escalamiento | `claude-sonnet-5-5` / `haiku-5-5` | 28 sep / 7 oct 2026 | Comercial Anthropic | API / confirmar patrocinio | `anthropic>=2.19.0` | Sonnet `3,61 s`; Haiku `1,62 s` | `ESCALATE_CLAUDE=false` |
| Fábrica A | Antigravity CLI (`agy`) | `1.5.28` (9–10 dic 2026) | Propietaria | OAuth personal (**activo VM**, 76 % sem.) | Nativo ambos | `~50 s` (`neon-med`) | Pasar a `claude` o Git |
| Fábrica B | Claude Code (`claude`) | `2.1.341` (9 dic 2026) | Propietaria | API Anthropic (`[Pend. instalar]`) | Nativo ambos | `~12 s` directo | Pasar a `agy` o Git |
| Fábrica C | OpenCode + Superpowers | `2.5.1` (9 dic) / `7.0.2` (3 nov) | MIT | BYOK / local (`[Pend. instalar]`) | Nativo ambos | Variable | Pasar a Git |
| Eval Principal | Python + DuckDB + SciPy + `tabulate` | `uv 0.13.13`, `duckdb 2.0.1` | MIT / BSD | 100 % offline | Wheels nativos | `<1 s` tablero | Núcleo base |
| Eval A/B | Inspect AI / MLflow GenAI | `0.3.297` / `3.18.1` (9 dic 2026) | MIT / Apache-2.0 | Offline / API | `py3-none-any` | `<5 min` setup | Quedarse con DuckDB |

### Tabla de resultados verificables extraídos vs. ejecuciones pendientes

| Prueba / Fuente | Resultado | Estado epistémico | Decisión que desbloquea |
| :--- | :--- | :--- | :--- |
| Laboratorio previo (1.200 partidas, 5 vars × 4 esc.) | Búsqueda `218/240` (`90,83 %`, Wilson `[86,51; 93,87]`) vs reglas/otros `196/240` (`81,67 %`), McNemar `p ∈ [4,77e-7; 0,0092]` — sesgado por oráculo, caché y mocks. | `[Antecedente interno]` (estadística `[Resultado reproducido]` en VM) | Obliga a protocolo ciego CRN sin caché ni oráculo (E1–E5). |
| DR1 `smoke_test.py` en esta VM | `rc=0`, `SMOKE_TEST_OK python=3.12.3 hash_A42=4c1901e1ccffaf1f wall_ms=30.52 peak_kib=173.3` | `[Resultado reproducido]` | Confirma motor stdlib reproducible y rápido (D2). |
| VM `scipy.optimize.milp` frío vs caliente | Subproceso frío `p50=964,3 ms` (`max 994,7 ms`) vs `heapq 22,9 ms`; caliente `first=67,67 ms`, `warm p50=57,80 ms` (vs `time_limit=50 ms`). | `[Resultado reproducido]` | Obliga a **daemon residente precalentado** para MILP y descarta subproceso por tick (D3). |
| DR2 `verify_action` (4 pruebas F1/F1b-C) | 4/4 verde en VM; banco DR2 reporta `RHC-A*` `p50=1,94 ms / p95=6,19 ms` (`+27,5 pp` vs `FSM_SmartRules`) y `HiGHS MILP (M=6)` `+2,60 lotes` (`34W/6T/0L`), con 70,6–90,3 % de ganancia retenida en parcial. | Verificador `[Resultado reproducido]`; bancos `[Resultado reportado]` | Valida D3 sujeto a bench real `highspy==1.16.1` vs `ortools==9.15.6755`. |
| DR3 T1–T5 (`SpaceShipyardEnv`, 240 seeds + 400 fallos) | Vista compartida empata `197/240`; canales locales calibrados `240/240` (`single-async` 8,8× menos p95 que `swarm-3`); doble LLM con 36k tok: `swarm-3 30/30` vs monolítico `18/30`; 400 fallos: `0` dobles commits (tras corregir B5–B8). | `[Resultado reportado]` (bugs B5–B8 `[Resultado reproducido]` en VM) | Fija arranque `single-async` y promoción condicional `swarm-3` (D4–D5). |
| DR5 simulación paramétrica (`N=2000`, `N=150`) | `claude-fable-5-2` síncrono sufre `85,9–98,0 %` vencimientos en 250–3.000 ms; System-1 viable en 250–1.000 ms. | `[Resultado reportado]` (bugs B11–B12 `[Resultado reproducido]` en VM) | Prohíbe `Fable 5.2` síncrono en ticks `<10 s` (D6). |
| **Bench `highspy==1.16.1` vs `ortools==9.15.6755` (Mac+VM)** | RSS C++, arranque frío, 5/5 determinismo, E1 en hardware real. | `[Pendiente]` | Cierra elección final de solver industrial en E1. |
| **Llamadas reales System-1, Claude 5.x, Durable API (E3)** | Latencia p50/p95, calibración real (ECE/AUROC/LCB95), cuotas Foundry `westus` y 429 ramp limits. | `[Pendiente]` | Activa o desactiva capa asesora en runtime (E3). |
| **Corridas reales E4 (`agy`/`claude`/`opencode`) y Holdout E5** | Tiempos `[min, max]` con `tests_hidden` aislado y `N=480` sellado S1–S8. | `[Pendiente]` | Decide uso de `agy Orchestrator` post-`good-m0` y arquitectura final congelada. |

### Formato estándar de registro JSONL / CSV (`episodes.jsonl`)

Una línea JSON por episodio (convertible directo a CSV con DuckDB `COPY ... TO 'episodes.csv' (HEADER)`):

```json
{
  "run_id": "holdout_v1", "git_sha": "a1b2c3d", "config_sha256": "328486...",
  "episode_id": "S3_IND_MAINT_seed0042_V1", "scenario_id": "S3_IND_MAINT", "split": "public",
  "seed": 42, "variant_id": "V1_RULES_FSM", "clock_mode": "wall_clock_sim",
  "knowledge_regime": "partial", "cache_phase": "warm", "state_rev_end": 64,
  "milestone_reached": 4, "completed": 1, "score_internal": 94.8, "score_official": null,
  "world_clock_s": 93.6, "ttfh_world_s": 12.0, "ttfh_starter_min": 42.5,
  "setup_build_time_s": 0.0, "decision_latency_cold_ms": 22.9,
  "decision_latency_warm_p50_ms": 1.9, "decision_latency_warm_p95_ms": 6.2,
  "rejected_actions": 0, "duplicate_effects": 0, "recovery_count": 1, "recovery_max_ms": 0.72,
  "timeout_flag": 0, "error_flag": 0, "failure_codes": [],
  "resource_reserve_pct": 24.5, "rss_peak_mb": 48.2,
  "api_calls": 0, "tokens_in": 0, "tokens_out": 0, "cost_usd": 0.0,
  "human_interventions_min": 0.0,
  "milestone_evidence": {"M1": "rev:5:act-1f3a", "M4": "rev:64:delivered_4"}
}
```

---

## D. Plan del sábado con decisiones y tiempos (270 minutos · 12 dic 2026)

> **Ventana confirmada**: Kickoff `10:00–10:30 PST` (`T-30..T+0`); Construcción **`10:30–15:00 PST` (`T+0..T+270`)**; Almuerzo `12:30 PST` (`T+120`); Demos finalistas `16:30 PST` `[Confirmación oficial · Luma]`.  
> **Nota de cuota `agy`**: el reset semanal de nuestra cuenta `Gemini Models` ocurre a las **`13:51 PST (T+201)`** — proteger ≥45 % de cuota semanal el viernes para cubrir el bloque `T+30..T+200`.

### Cronograma maestro de 270 minutos (Ruta 1 persona vs. Ruta 2 personas)

| Bloque (Relativo / PST) | Objetivo y Acciones | Ruta 1 persona | Ruta 2 personas (P1: Integración/Core · P2: Eval/Mejoras) | T. máx | Evidencia de paso | Si se atasca (>50 % del bloque) |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **B0 · Kickoff** `T-30..T+0` (10:00–10:30) | Completar checklist de 11 incógnitas, verificar reglas *clean room*, APIs externas permitidas, credenciales patrocinadas y sesión `tmux`. | Todo en lista escrita. | P1: reglas, starter, credenciales.<br>P2: probar Foundry/Anthropic/Durable API y abrir `tmux` en VM. | 30 min | Checklist 11/11 completo + 1 llamada de humo por API patrocinada. | Si patrocinio/credenciales tardan → continuar 100 % offline con `V1_RULES_FSM` sin esperar. |
| **B1 · Contrato y RED** `T+0..T+15` (10:30–10:45) | Auditar starter, elegir Rama (SDK / WS / Runner; Python vs TS), congelar `contracts.py` y escribir 1.er fixture + test RED. **(Prohibido paralelismo/Orchestrator).** | Secuencial Git (`claude` o `agy neon-med`). | P1: `contracts.py` + `Transport` esqueleto.<br>P2: capturar JSON real del starter + fixture + test RED. | 15 min | `contracts.py` commiteado + 1 test RED reproducible contra JSON real. | Si el starter es TypeScript → activar pivote TS (~220 LOC frontera) en min `T+10`. |
| **B2 · Meta 1 (`good-m0`)** `T+15..T+30` (10:45–11:00) | Conectar `StarterAdapter` + `DurableLedger`, capturar 1.ª obs válida, enviar 1.ª acción inocua y confirmar efecto físico en `obs(rev+1)`. | Conectar adaptador + smoke 1 acción. | P1: `StarterAdapter` + submit.<br>P2: verificar reconciliación Nivel 2/1/0 y traza JSONL. | 15 min | **META 1**: 1 obs válida + 1 acción aceptada + efecto verificado en JSONL + `git tag good-m0`. | Si falla Nivel 2/idempotencia → forzar Nivel 0 (`single-flight` + *State-Diff*) sin perder tiempo. |
| **B3 · Meta 2 (`good-m1`)** `T+30..T+50` (11:00–11:20) | Conectar `V1_RULES_FSM` + `verify_action` + watchdog, ajustar recetas a M1 y lograr **primer hito oficial M1 verificado** (`ttfh_starter_min`). | Integrar `V1` + verificar M1. | P1: integrar `V1_RULES_FSM` + ajustar M1.<br>P2: correr verificación independiente limpia (gate para habilitar worktrees). | 20 min | **META 2**: M1 oficial verificado por estado/marcador + `git tag good-m1` (`v0.1-baseline-fsm`). | Si M1 supera `T+45` → congelar todo lo opcional y depurar únicamente precondiciones de M1 con logs crudos. |
| **B4 · Rama M2/M3 y Mejora 1** `T+50..T+110` (11:20–12:20) | Extender reglas a M2 (escape) y M3 (retorno con reserva); activar en worktree aislado `RHC-A*` (si misión multi-paso) o `swarm-3` (solo si canales privados); correr smoke `n=8` y benchmark en VM + prueba real `SIGKILL`. | Secuencial: primero M2/M3 en `V1`, luego `RHC-A*` en rama aparte. | P1 (wt-1): M2/M3 determinista + `RHC-A*`.<br>P2 (wt-2): benchmark emparejado VM + sondeo latencia/cuotas E3 + prueba `SIGKILL`. | 60 min | M2 (y objetivo M3) verificados en trazas + tabla comparativa `V1` vs Mejora 1 en `scoreboard.md`. | Si `RHC-A*` no mejora o `p95 > 50 % tick` → `PLANNER_MODE=fsm_only` y enfocar en reglas M2/M3. |
| **B5 · Gate #1 + Corte deps** `T+110..T+120` (12:20–12:30) | **Go/No-Go #1**: promover Mejora 1 si pasa umbrales; **abandonar toda dependencia externa/patrocinada que aún no haya pasado smoke verde**. | Decidir y etiquetar `good-m2`. | Revisión conjunta de diff + `scoreboard.md` → `git tag good-m2`. | 10 min | Tag `good-m2` verde con mejor hito oficial alcanzado hasta el momento. | Ante duda o `n < 40` → elegir la variante determinista más fiable y hacer *log analysis*. |
| **B6 · Almuerzo + M3/M4** `T+120..T+185` (12:30–13:35) | Almuerzo rotativo (20 min). Endurecer M3 y construir fase industrial M4: activar `RHC-MILP HiGHS` residente si `M≥3` y `p95 ≤ 50 % tick`; ensayar en rama aparte System-1 / `Fable 5.2` asíncrono + *Verified Archive* (y Durable API si proxy `<50 ms p95`). | Comer rápido + priorizar M4 determinista (`V1`/HiGHS) antes que LLM. | P1 (wt-1): M4 industrial + HiGHS residente.<br>P2 (wt-2): E3 (System-1 / Fable async / Durable API) en smoke emparejado. | 65 min | Evidencia de avance hacia M4 + comparación emparejada de Mejora 2 vs `good-m2`. | Si `Fable` sufre 429 (`>15 %`) o supervivencia `<60 %` → `ASYNC_FABLE=false`; si `M<3` → `V1` + reglas reparación. |
| **B7 · Caos + Corte absoluto** `T+185..T+205` (13:35–13:55) | Prueba de caos (ACK perdido, `STALE_REV`, 429, cuotas) y **Go/No-Go #2 (13:55 PST = MINUTO LÍMITE ABSOLUTO)**: descartar sin excepción cualquier capa/dependencia inestable o no ganadora. | Ejecutar checklist caos + elegir candidata única. | P1: integrar ganadora y armar kill-switches.<br>P2: estrés de fallos + auditoría de cuotas y 0 dobles commits. | 20 min | Candidata final elegida con 0 crashes y 0 dobles commits bajo caos. | **13:55 PST (`T+205`) es corte duro**: cualquier feature sin recibo verificado se descarta y se regresa a `good-m2`. |
| **B8 · Integración y Code Freeze** `T+205..T+230` (13:55–14:20) | Limpiar secretos/logs temporales, verificar `uv.lock`, congelar parámetros y ejecutar **CODE FREEZE estricto a las 14:20 PST**. | Integrar, limpiar, `tag submission-rc1`. | P1: freeze código + README reproducible.<br>P2: verificar ausencia de secretos y `env_freeze.sha256`. | 25 min | **`git tag submission-rc1`** en árbol limpio (`git status --porcelain` vacío). | Si aparece bug en último minuto → `git revert` al último tag `good-*` verde. |
| **B9 · Repetibilidad fría** `T+230..T+250` (14:20–14:40) | **2 corridas frías consecutivas** desde checkout limpio (`uv sync --frozen`) verificando mismo hito máximo, 0 crashes, trazas JSONL íntegras y `RESULTS.sha256`. | 2 corridas frías + generar paquete entrega. | P1: corrida fría #1 y paquete oficial.<br>P2: corrida fría #2 en máquina/directorio limpio + verificar hashes. | 20 min | 2/2 corridas frías verdes con idéntico hito verificado + **`git tag submission-final`**. | Si corrida #2 falla por no-determinismo de API → apagar `ADVISOR_ENABLED=false` y re-correr 100 % determinista en <5 min. |
| **B10 · Entrega y Demo** `T+250..T+270` (14:40–15:00) | **Enviar entrega oficial antes de las 14:50 PST** (10 min de colchón antes del cierre 15:00). Dejar worktree congelado + resumen visual de trazas listo para jueces (15:00) y finalistas (16:30). | Subir entrega `<14:50` + preparar 3 pantallas de evidencia. | P1: confirmar acuse de entrega oficial `<14:50`.<br>P2: preparar tablero de hitos/trazas/rollback para recorrido de jueces. | 20 min | Acuse oficial de envío registrado antes de las **14:50 PST**. | Tener `good-m1`/`good-m2` pre-empaquetados como respaldo inmediato de subida. |

### Árbol de decisiones rápidas ante contingencias el sábado

| Contingencia detectada | Minuto de disparo | Acción inmediata |
| :--- | :--- | :--- |
| **Contrato exige TypeScript (u otro lenguaje)** | `T+10` | Mantener fixtures JSON + `swarm_eval` DuckDB en Python; portar **solo ~220 LOC** de frontera (`types.ts`, `adapter.ts`, `dispatcher.ts`, `verify_action.ts`) a TypeScript con `@anthropic-ai/sdk`; no reescribir solver MILP salvo puente local HTTP/stdio si hay margen post-`good-m1`. |
| **Solo existen acciones/metas de alto nivel** | `T+15` | Insertar `GoalCompiler` en Rama 1; desactivar `RHC-MILP` de bajo nivel y concentrar valor en `verify_action`, detección de fallos ocultos y `Fable 5.2` asíncrono + *Verified Shared Archive*. |
| **Reloj rápido (`tick < 500 ms`)** | `T+20` | Activar Rama 2 (`ws_session.py`), fijar `FSM_SmartRules`/`RHC-A*` (<15 ms) en camino crítico, **prohibir** MILP si `warm p95 > 50 % tick` y prohibir toda llamada LLM síncrona (solo `Fable` asíncrono con recorte de prefijo). |
| **Patrocinio / créditos tardan o dan cuota 0 (`715-123420`)** | `T+30` (aviso) / **`T+120` (corte duro)** | Continuar 100 % determinista offline hasta `good-m1`/`good-m2`; si al `T+120` sigue bloqueado, abandonar definitivamente esa API y maximizar hitos con `RHC-A*` + `HiGHS` residente. |
| **Acceso a herramientas/APIs externas limitado (`Jev`, `agy`, `opencode`)** | `T+0` (brief) | Si se prohíben APIs externas en runtime → `Jev` fuera (`ADVISOR_ENABLED=false` o solo `microsoft-decision-1.1`/patrocinio). Si se restringe `agy` en desarrollo → usar `claude` (con créditos del evento) o desarrollo manual Git. |
| **M1 consume más tiempo de lo esperado (`>T+45`)** | `T+45` | **Parada de alcance**: cancelar E2 (`swarm-3`) y E3 (`advisor`), dedicar 100 % del equipo a cerrar M1 determinista y luego M2/M3 con reglas verificadas. |

### Qué llevar, cómo demostrar el avance y criterio de freeze

- **Lista de qué llevar**: MacBook Pro ARM64 (16 GB) con repo `/home/user/swarm-rocket`, `uv.lock` y ruedas pre-cacheadas (`uv cache`), acceso SSH + `tmux` verificado a la VM Linux (16 vCPU, 62 GiB RAM), clave `age` local, checklist impreso/offline de 11 preguntas del kickoff, cuentas autenticadas (`agy` con ≥45 % cuota semanal y telemetría OFF, GitHub, Anthropic/Azure), cargadores y adaptador Ethernet/hotspot.
- **Cómo demostrar el avance a los jueces** *(clave ante Jesse Vincent / Superpowers y panel técnico)*: (1) enseñar `scoreboard.md` y `episodes.jsonl` con los recibos reales del servidor por hito (`M1..M4`); (2) mostrar la prueba de `SIGKILL` / ACK perdido con **0 dobles commits**; (3) ejecutar una corrida reproducible limpia bajo el tag `submission-final` con su `RESULTS.sha256`.
- **Criterio de congelamiento (`14:20 PST`)**: árbol Git limpio, 0 secretos en diff, 0 violaciones de `verify_action`, `submission-final` verificado en **2 corridas frías consecutivas** con el mismo hito máximo antes de enviar (`<14:50 PST`).

---

## E. Registro de evidencia, riesgos y decisión final

### Mapa de los 6 informes Deep Research

| ID | Archivo | Corte y Tipo de pieza | Hallazgos que cambian el plan | Defectos detectados y corregidos (B1–B14) | Puntos aún abiertos |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **DR1** | [Simulador y Adaptador para FrontierSwarms.md](file:///home/user/swarmrocket/Simulador%20y%20Adaptador%20para%20FrontierSwarms.md) | 10 dic 2026 · Informe + código `[Reproducido]` (`smoke_test.py`, `30,52 ms`) + fixtures JSON | Motor Python stdlib de 0 deps; tubería 5 etapas; degradación Nivel 2/1/0; 3 ramas de adaptación (SDK/WS/Runner). | **B1**: `adapter`/`bridge` acoplan `world.clock.*`; **B2**: Nivel 0 hardcodeado a `pad_locked_by`; **B3**: B1 omite `LAUNCH`/ventana y C lanza `KeyError` en activo inválido. | Contrato oficial del starter, `tick_ms` real y A/B opcional SimPy en Esc. C. |
| **DR2** | [Planificador Determinista_ Misión y Producción.md](file:///home/user/swarmrocket/Planificador%20Determinista_%20Misio%CC%81n%20y%20Produccio%CC%81n.md) | 10 dic 2026 · Informe + bancos `[Reportados]` + `verify_action` `[Reproducido]` | `FSM_SmartRules` empata a MILP con 1 acción/tick; `RHC-A*` gana `+27,5 pp` en misión y `HiGHS MILP` gana `+2,60 lotes` con `M≥3`; `70,6–90,3 %` de ventaja persiste en parcial; **daemon residente obligatorio** (VM frío `964 ms`). | **B4**: `verify_action` bloquea acciones auxiliares durante maniobras en vuelo; celda tabla L582 truncada. | Bench real `highspy==1.16.1` vs `ortools==9.15.6755` (RSS C++ y Mac ARM64). |
| **DR3** | [Coordinación y Recuperación en Swarms.md](file:///home/user/swarmrocket/Coordinacio%CC%81n%20y%20Recuperacio%CC%81n%20en%20Swarms.md) | 10 dic 2026 · Informe + pruebas T1–T5 `[Reportadas]` + `swarm_coordinator.py` | Empate `197/240` bajo vista compartida; `single-async` iguala `240/240` con 8,8× menos latencia en reglas; `swarm-3` brilla con canales locales/LLM; alertas supply-chain `nenya` PyPI y `agent-framework`. | **B5**: `KeyError('energy_kwh')`; **B6**: crash `INTENT_WRITTEN` + avance rev dispara cuarentena falsa; **B7**: commits paralelos rompen `State-Diff`; **B8**: `LAUNCH_STAGE` burla quórum/veto y `TimeoutError` reintenta ciegamente. | Canales privados reales en starter, `max_actions_per_cycle` y API Python de Durable Intelligence. |
| **DR4** | [Fábrica de Software con Antigravity.md](file:///home/user/swarmrocket/Fa%CC%81brica%20de%20Software%20con%20Antigravity.md) | 10 dic 2026 · Informe + `swarm-rocket-lab` + auditoría `agy 1.5.28` (contrastada en VM) | Secuencial en T+0..T+30, `agy Orchestrator` solo post-`good-m0` en máx. 2 worktrees; `/goal` solo TUI; ToS 1 dic permite `agy -p`; en VM solo hay cuota Gemini (reset sáb 13:51 PST) y falta `bwrap`/`claude`/`opencode`. | **B9**: `tests_hidden` comiteado dentro del repo (fuga en worktrees); **B10**: `eval "$CMD"` rompe comillas y `--allowedTools` bloquea `git diff` en Flow B. | Instalar `claude`/`opencode`/`tmux`/`age`; smoke real `--mode=auto` sin `bwrap`; correr E4 (Ancla 2 + Corrida puente). |
| **DR5** | [Jev, Claude y Decisiones Rápidas.md](file:///home/user/swarmrocket/Jev,%20Claude%20y%20Decisiones%20Ra%CC%81pidas.md) | 10 dic 2026 · Informe + sim paramétrica `[Reportada]` + 12 fixtures FX-01..11 | Descarte de `Fable 5.2` síncrono (`12,46 s` E2E); cascada local → System-1 (`microsoft-decision-1.1` / `jev-1.14.0`) + `Fable` asíncrono; breaking changes Claude 5.x (400); `p_max` + `p_max/p_second`; alerta `typesafe-ai`. | **B11**: `validate_against_executor` acepta cualquier `mode="plan"` sin validar; **B12**: FX-10 ejecuta fallback calculado en `obs` obsoleto, infla `local_val_ms` y omite `MIN_ADMIT_MS`. | Llamadas reales con credenciales autorizadas, cuotas Foundry `westus` y permiso de APIs externas. |
| **DR6** | [Evaluación Ciega e Integración FrontierSwarms.md](file:///home/user/swarmrocket/Evaluacio%CC%81n%20Ciega%20e%20Integracio%CC%81n%20FrontierSwarms.md) | 10 dic 2026 · Auditoría estadística `[Reproducida]` + protocolo holdout + `dashboard_min.py` | Desmonta sesgos de 1.200 partidas; establece CRN 4 streams (`N=480`), `S_int`, A/A, PACE, revisión secuencial (`-41 pp` en simultáneo), reglas `n<40` y repetibilidad fría. | **B13**: hash SHA-256 literal del manifiesto YAML no coincide; **B14**: falta `tabulate`, `BCa` da `nan` si `diff==0`, `pivot()` falla con duplicados, `dropna()` viola imputación de peor caso y falta `warm_p95_ms`. | Cifrar S5–S8 con `age`, correr smoke + A/A + holdout sellado E5 y A/B opcional Inspect/MLflow. |

### Registro consolidado de decisiones (D1–D10)

| ID | Decisión | Opciones en DR | Evidencia a favor y en contra | Fuente (Archivo y sección) | Limitación | Elección provisional | Prueba que la resolverá | Resp. |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **D1** | Runtime Python | `3.14.11` (DR1/3) vs `3.12` (DR2/6) | VM trae `3.12.3` nativo + ruedas estables (`highspy`, `duckdb`, `scipy`). | DR1 §4, DR2 §2, DR6 §5, VM en vivo | Cuidado compatibilidad sintaxis 3.11–3.14. | **Python 3.12** vía `uv.lock`. | `uv sync --frozen` en Mac y VM. | Infra |
| **D2** | Simulador local | Stdlib mínimo vs SimPy 4.1.2 vs Gymnasium/Basilisk | Stdlib: 0 deps, `30,52 ms` `[Reprod.]`, portable a TS; SimPy puede ahorrar LOC en Esc. C pero añade dep. | DR1 §3–5 | No modela física orbital 6-DOF continua. | **Stdlib mínimo**; A/B SimPy solo si sobra tiempo. | Smoke SHA-256 + A/B Esc. C. | Sim. |
| **D3** | Planificador determinista | `FSM_SmartRules` vs `RHC-A*` vs `HiGHS MILP` vs `OR-Tools CP-SAT` | `FSM` (`0,01 ms`) empata en 1 acción/tick; `A*` `+27,5 pp` misión; `HiGHS` `+2,60 lotes` `M≥3`; subproceso frío MILP = `964 ms` `[Reprod.]`. | DR2 §1, §4–5, VM en vivo | Falta bench `highspy 1.16.1` vs `ortools 9.15` en Mac+VM. | Base **`FSM_SmartRules`**; mejora **`RHC-A*` + `HiGHS` daemon residente**; CP-SAT en venv aparte solo condicional. | **E1** (hardware real + RSS + S1–S8). | Planif. |
| **D4** | Topología y roles | `single-async` vs `swarm-3` vs `swarm-4` (simultáneo vs secuencial) vs subasta | En reglas `single-async` iguala `240/240` con 8,8× menos p95; visibilidad simultánea cae `-41 pp`; subasta sube p95 `67,5 %`. | DR3 §1, §3; DR6 §2–3 | Beneficio de `swarm-3` depende de canales privados o LLMs por rol. | Arrancar **`single-async`**; promover **`swarm-3` secuencial + archivo verificado** (`K≤4`). | **E2** (canales ON/OFF, simultáneo vs secuencial). | Sist. |
| **D5** | Durabilidad y reconciliación | Stdlib `asyncio+sqlite3 WAL+JSONL` vs DBOS 3.7.0 vs LangGraph/MAF | Stdlib: `<1 ms` p95, 0 deps, 0 dobles commits (tras B5–B8); MAF comprometido en PyPI. | DR3 §1, §4–6 | Requiere Postgres para DBOS multi-proceso. | **Stdlib `SQLite WAL + JSONL`** con escalera 3 niveles corregida. | Suite T3 + T4 (`kill -9` + ACK perdido). | Sist. |
| **D6** | Modelos runtime | Solo local vs System-1 (`MS-Decision`/`Jev`) + `Fable` async vs `advisor_20260301` síncrono | `Fable` síncrono vence `85,9–98 %` en ticks `<3 s`; System-1 opera en 161–446 ms; `advisor` síncrono solo viable si tick `≥10–15 s` o por turnos. | DR5 §1–5; DR6 §2–4 | Cero llamadas reales medidas aún con credenciales del equipo. | Local `<10 ms` siempre; **prohibir `Fable` síncrono en tick `<10 s`**; **System-1 + `Fable` asíncrono** (`advisor` síncrono solo si turno/`≥10–15 s`). | **E3** (FX-01..11 live + PACE + cuotas reales). | Modelos |
| **D7** | Fábrica de software | Git manual vs `claude` secuencial vs `agy Orchestrator` vs `opencode` | En T+0..30 el overhead de orquestación resta; en VM `agy 1.5.28` solo tiene cuota Gemini (reset 13:51 PST) y faltan `bwrap`/`claude`/`opencode`. | DR4 §1–7, VM en vivo | `claude`/`opencode` aún sin instalar; falta smoke `--mode=auto`. | **Secuencial T+0..T+30**; **`agy Orchestrator Neon`** post-`good-m0` (máx. 2 worktrees) si supera E4. | **E4** (Ancla 2 + Corrida puente, `tests_hidden` fuera). | DevOps |
| **D8** | Herramienta de evaluación | Python+DuckDB+SciPy+`tabulate` vs Inspect AI vs MLflow vs Promptfoo | DuckDB: offline, `<1 s`, BCa/Holm/McNemar exactos; Promptfoo añade Node y carece de tests emparejados. | DR6 §5 | Bugs B13–B14 en prototipo original. | **Python + JSONL + DuckDB + SciPy + `tabulate`** (corregido); A/B Inspect/MLflow `<5 min` opcional. | Smoke `n=24` + A/A + holdout `N=480`. | Eval. |
| **D9** | Contrato canónico | 6 esquemas distintos en DR1–DR6 vs 1 esquema SI unificado | Evita bugs de claves (`energy_kwh` B5) y permite comparar todas las variantes con 1 solo verificador. | DR1–DR6 (auditoría) | Debe mapearse al JSON real del starter el sábado. | **Un único `contracts.py` en SI** mapeado únicamente en `adapter.py`. | Test cruzado de contrato P1–P5. | Arq. |
| **D10** | Cronograma y Freeze | M1 en T+20..60 y Freeze en T+210..245 según cada DR | 270 min reales (~210–240 netos) exigen separar M0 (`T+30`), M1 (`T+50`), corte deps (`T+120`/`T+205`) y 2 corridas frías (`14:20–14:40`). | DR1–DR6 | Almuerzo (12:30) y reset cuota `agy` (13:51 PST) afectan ritmo. | **M0 ≤T+30, M1 ≤T+50, Freeze 14:20 PST (`T+230`), Envío <14:50 PST**. | Simulacro cronometrado de 45 min viernes. | Todos |

### Tabla de riesgos operativos y mitigación

| Riesgo | Señal temprana | Consecuencia | Manejo / Mitigación | Prueba de verificación |
| :--- | :--- | :--- | :--- | :--- |
| **Fuga de holdout / suite oculta (B9)** | Agente inspecciona `tests_hidden` o sobreajusta S5–S8 | Falsa elección de arquitectura que falla el sábado | Almacenar en `/home/user/swarm-rocket-eval-sealed/` fuera de Git con permisos `0500/0400` y cifrado `age` | `git status --ignored` + verificación que worktrees no ven ruta sellada |
| **Cuota 0 Foundry / 429 ramp limits / bloqueo `715-123420`** | HTTP 403/429 en primeras 5 llamadas | Parálisis del asesor o del desarrollo | Gate `T+120` para abandonar API; fallback `ADVISOR_ENABLED=false`; `max_retries=0` en ticks cortos | Smoke live de 5 llamadas en kickoff (`T-15..T+0`) |
| **Dobles commits o cuarentena falsa tras ACK perdido (B5–B8)** | `duplicate_effects > 0` o activos sanos en cuarentena | Pérdida de combustible/energía o bloqueo de planta | Ledger `INTENT_WRITTEN` pre-red sin *State-Diff*, `single-flight` por activo, `energy_kj` canónico | Suite T3+T4 (`kill -9` + ACK perdido = 0 dobles commits) |
| **Rebase de reloj por arranque frío de MILP (`964 ms`) o Fable síncrono (`12,5 s`)** | `decision_latency_p95 > 50 % tick` o `STALE_REVISION` | Acciones vencidas y pérdida de hitos en vivo | Daemon residente HiGHS precalentado; Fable solo asíncrono; kill-switch automático a `FSM_SmartRules` | Benchmark `wall_clock_sim` + `wall_clock_real` en E1/E3 |
| **Agotamiento de cuota semanal `agy` antes de las 13:51 PST** | `agy usage --json` < 35 % al terminar el viernes | Pérdida de `agy` entre `T+30` y `T+200` el sábado | Reservar ≥45 % cuota hoy; usar `claude` (créditos evento) o `opencode` como respaldo; cuentas individuales (nunca *pooling*) | Chequeo `agy usage --json` antes de salir el sábado |
| **Paquete malicioso o equivocado (`nenya`, `typesafe-ai`, `agent-framework`)** | Instalación ad-hoc en sede sin `uv.lock` | Descarga de 5,2 GB ajenos o robo de credenciales | Instalar exclusivamente desde `uv.lock` verificado; lista negra explícita en README | `uv sync --frozen` sin mutaciones |
| **Starter en TypeScript o cambio brusco de esquema (`drift`)** | `package.json` sin SDK Python o `schema_rev` cambia | Pérdida de la primera hora | Pivote rápido TS (~220 LOC frontera) manteniendo fixtures JSON y verificador externo | Ensayo Caso Drift en E4 |

### Primeras 10 tareas en orden estricto (empezar hoy)

1. **Crear `/home/user/swarm-rocket` aislado** con `uv init --python 3.12`, `pyproject.toml` fijando `highspy==1.16.1`, `duckdb>=2.0.1`, `tabulate`, `scipy`, `anthropic>=2.19.0`, `typesafe-sdk[zstd]==0.7.6`, `azure-identity`, `pytest`, y `.gitignore` estricto (P0).
2. **Instalar herramientas faltantes en VM y Mac** (`tmux`, `age`, `claude`, `opencode`), desactivar telemetría en `agy /config` y ejecutar smoke de 60 s con `/home/user/.local/bin/agy` verificando `--mode=auto` vs `--mode accept-edits` sin `bwrap` (P0).
3. **Implementar Paquete 1 (`contracts.py`, `sim_lab.py`, `adapter.py`, `ledger.py`, `coordinator.py`)** aplicando obligatoriamente las correcciones **B1–B3 y B5–B8** y verificar `pytest` + T3/T4 (0 dobles commits) (P1).
4. **Implementar Paquete 2 (`verify_action.py` con fix B4 + `fsm_rules.py`)** y validar F1–F6 / M1–M3 con 0 violaciones (P2).
5. **Implementar Paquete 3 (`swarm_eval/runner.py`, `dashboard_min.py` con fixes B13–B14, `scenario_manifest.yaml`)**, cifrar el holdout `S5–S8` con `age` en `/home/user/swarm-rocket-eval-sealed/` y correr Smoke `n=24` + Control A/A (P3).
6. **Implementar Paquete 4 (`RHC-A*`, daemon residente `RHC-MILP highspy==1.16.1`, `swarm-3` secuencial)** y ejecutar **E1** (incluyendo `/usr/bin/time -v` RSS y 5/5 determinismo en Mac y VM) y **E2** (P4).
7. **Implementar Paquete 5 (`advisor.py` con fixes B11–B12 + `verified_archive.py`)** y pasar los 12 fixtures offline FX-01..FX-11 (incluyendo validación paso a paso de `mode="plan"` y fallback recalculado sobre estado vivo en FX-10) (P5).
8. **Ejecutar pruebas de humo reales de E3** (solo con credenciales ya disponibles) para calibrar latencias reales de `claude-fable-5-2`, `claude-sonnet-5-5`, `microsoft-decision-1.1` (Foundry `westus`) y `jev-1.14.0` (P5).
9. **Correr E4 sobre `swarm-rocket-lab` (corrigiendo B9–B10)** con `tests_hidden/` fuera del repo (Ancla 2 + Corrida puente) y **ensayo E5** sobre holdout congelado (`freeze-eval-v1`), sellando `RESULTS.sha256` (P6).
10. **Ensayo de rollback y simulacro de 45 min** (`git worktree add`, `PLANNER_MODE=fsm_only`, 2 corridas frías consecutivas) y etiquetar **`pre-event-ready`** dejando `agy` con ≥45 % de cuota semanal (P6).

### Criterios de preparación (*Go-Ready*) antes de salir hacia Mountain View

- [ ] `/home/user/swarm-rocket` sincroniza en frío (`uv sync --frozen`) en Mac ARM64 y VM Linux con **100 % de tests verdes**.
- [ ] `V1_RULES_FSM` + `verify_action` + `DurableLedger` (Nivel 0/1/2) corren **100 % offline**, con **0 dobles commits** en prueba real de `kill -9` + ACK perdido.
- [ ] E1 y E2 ejecutados en hardware real con `scoreboard.md` y `RESULTS.sha256` archivados; rollback `<10 s` verificado.
- [ ] Fixtures FX-01..FX-11 de `advisor.py` verdes (0 parámetros prohibidos Claude 5.x; B11–B12 cerrados).
- [ ] `agy` en VM/Mac con telemetría OFF y cuota semanal `≥ 45 %`, más acceso SSH/`tmux` operativo a la VM Linux.

### Qué dato del brief oficial cambiaría inmediatamente la selección

| Dato del brief el sábado | Cambio inmediato en la selección |
| :--- | :--- |
| **1 acción/tick secuencial** o **`tick < 50 ms`** | Desactivar `RHC-MILP HiGHS`; competir con `FSM_SmartRules` + `RHC-A*` (<15 ms). |
| **1 único JSON global sin canales privados** y **sin LLMs por rol** | Mantener `--mode=single-async` toda la competencia; descartar `swarm-3`. |
| **Reloj por turnos (`sim_clock`) o `tick ≥ 10–15 s`** | Habilitar `advisor_20260301` síncrono (`effort: medium/high`, `max_uses=1..5`, caché 5m) junto a `Fable 5.2`. |
| **Evaluador estático de políticas/código offline** | Pivotar a Rama 3 + `V5_FACTORY_SWARM` (≤3 rondas con pruebas compiladas *Zero-Call*). |
| **Prohibición de APIs externas o `clean room` estricto** | Descartar `Jev` (y `agy` si restringen dev tools); reconstruir `V1_RULES_FSM` + `verify_action` + `DurableLedger` desde cero en B1–B3 usando esta especificación. |
| **Starter exclusivamente en TypeScript** | Portar solo los ~220 LOC de frontera a TS en `T+10` manteniendo fixtures JSON y evaluación en DuckDB. |

### Verificación final de cierre

- **Uso de los 6 informes**: cubiertos y trazados explícitamente DR1–DR6 (incluyendo reconciliación de contradicciones D1–D10 y corrección de los 14 defectos B1–B14).
- **Prueba de aceptación por módulo**: especificada para los 9 componentes de la tabla de arquitectura y los 7 paquetes P0–P6.
- **Camino al primer hito sin dependencias opcionales**: `StarterAdapter` + `V1_RULES_FSM` + `verify_action` + `DurableLedger` (`single-async`) alcanza M1 (`≤T+50`) 100 % offline con 0 API keys y rollback `<10 s`.
- **Entrega repetible protegida en 270 min**: cortes duros en `T+120` y `T+205` (13:55 PST), Code Freeze a las `14:20 PST`, 2 corridas frías limpias (`14:20–14:40`) y envío oficial antes de las `14:50 PST` (10 min de colchón).
