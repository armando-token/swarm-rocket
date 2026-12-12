# Megaplán de Reparación V3 — Swarm-Rocket / Space Race

- **Repositorio:** `/home/user/swarm-rocket` (`main` @ `000e329`, tag `v0.2.0`)
- **Línea base offline:** `276 passed` (`tests/`), `scripts/smoke_local.sh` en verde, `artifacts/env_freeze.sha256` y `artifacts/RESULTS.sha256` verificados
- **Fecha:** `2026-12-12`
- **Origen:** Auditoría profunda en paralelo (4 subagentes `DeepInvestigator` + verificación directa en código) sobre la brecha entre tests offline con mocks y la ejecución real en vivo (Kickoff / Sim / Azure Container Apps / Anthropic Claude Fable 5.2)

---

## 1. Diagnóstico Ejecutivo: Arquitectura, Velocidad, TypeSafe Jev y Antigravity CLI (`agy`)

Aunque las piezas base (protocolo, 48 acciones, física, linter VM, MCP, infraestructura) tienen una cobertura sólida (~75%) y pasan `276/276` tests unitarios con mocks, la auditoría detectó **bloqueantes P0 reales** que harían fallar el arranque autónomo a las 10:30 AM, la primera llamada real a Claude Fable 5.2, el despliegue en Azure Container Apps y el aterrizaje reutilizable del booster.

### 1.1 ¿Dónde importa realmente la velocidad en Space Race?
- **Escala del simulador:** `1 tick = 1 s` real (`8.64` horas simuladas).
- **Física e inferencia táctica:** El vuelo `0.5 s` RK4 corre **dentro del servidor** (latencia de red = `0 ms`) y `daemon.tick_once()` tarda `0.11–0.52 ms`.
- **Cuellos de botella reales en el código actual (`daemon.py` / `ingestor.py`):**
  1. Bucle con `sleep(1.0)` fijo después de cada tick en vez de despertar inmediato por evento WebSocket (`< 5 ms`).
  2. Serialización de pasos en 3–6 ticks en lugar de pre-cargar VMs al inicio y enviar 1 lote combinado (`<= 64` acciones) por tick.
  3. Ejecución síncrona de `verify_onboard_program` (`124–183 ms`) y `grade_vm_script` (`182 ms`) bloqueando el *event loop* de `asyncio`.
  4. Doble conexión SQLite WAL sobre Azure Files SMB (`nobrl,cache=none`).

### 1.2 Veredicto sobre TypeSafe Jev (`jev-1.14.0`)
- **Estado en el repositorio:** Ya está instalado en `pyproject.toml` (`typesafe-sdk[zstd]==0.7.6`), implementado en [advisor.py](file:///home/user/swarm-rocket/src/swarm_rocket/advisor.py#L1417-L1553) y calibrado en vivo en [e3_live_calibration.json](file:///home/user/swarm-rocket/artifacts/e3_live_calibration.json) (**`147.21 ms` p50 / `171.22 ms` p95**, `21/22` aciertos, `AUROC = 1.0`, `brier = 0.0247`, `0.0` flip rate), **pero 0% conectado a `src/swarm_rocket/spacerace/`**.
- **Alcance y limitaciones:**
  - Solo sirve para decisiones discretas rápidas System-1 (`Choice` / `Noul` / `Score`); **no escribe código VM ni lotes JSON abiertos**.
  - `TypeSafeJevClient` descarta actualmente los tokens `state_check` y su `min_prob=0.85` por defecto rechaza `8/21` (`38.1%`) aciertos válidos en vivo (`0.64–0.78`; el fallo `FX-06` estuvo en `0.47`).
  - Es una API externa a los sponsors oficiales (`Anthropic`, `Microsoft`, `Durable Intelligence`).
- **Recomendación:** Pre-cablearlo en `spacerace/` detrás de un flag **apagado por defecto** (`FAST_ADVISOR_PROVIDER=none|jev|foundry|haiku`, default `none`) con `min_prob=0.65` para decisiones reversibles, y priorizar el **carril rápido nativo de Anthropic** (cubierto con los `$500` de créditos del evento y 100% compatible con Azure ACA):
  - **`claude-haiku-5-5` (~1.62 s)** y **`claude-sonnet-5-5` (~3.61 s)**.
  - **Anthropic Server-Side Advisor Tool (`advisor_20260301` → `claude-fable-5-2`)**, parcialmente presente en [advisor.py](file:///home/user/swarm-rocket/src/swarm_rocket/advisor.py#L1775-L1784): responde rápido en Haiku/Sonnet y solo escala a Fable 5.2 en el servidor cuando hace falta razonamiento frontera.
  - **`speed="fast"`** en Fable 5.2 (~6.47 s, 2× costo `$16/$80` por MTok) reservado exclusivamente para eventos urgentes (`crash` / `rfp`).

### 1.3 Veredicto sobre Antigravity CLI (`agy 1.5.29`) como conector de runtime
- **Rechazo firme para el bucle en vivo del daemon:**
  1. Los **ToS de Google Antigravity §6** ([Fábrica de Software con Antigravity.md](file:///home/user/swarmrocket/Fa%CC%81brica%20de%20Software%20con%20Antigravity.md#L103-L107)) prohíben usar `agy` como *proxy crudo de inferencia para un bucle externo* (riesgo de suspensión de acceso).
  2. Es un binario local de `323 MiB` con OAuth personal: **no corre dentro de Docker / Azure Container Apps** y consume cuota semanal personal (`68–69%` hasta el reset de las `13:51 PST`), necesaria para programar en el servidor de desarrollo (donde además no están instalados `claude`, `az` ni `docker`).
  3. `claude-haiku-5-5` + `claude-sonnet-5-5` + `advisor_20260301` igualan o superan la velocidad de forma 100% legal con créditos del evento.
- **Uso recomendado de `agy`:** Exclusivamente en desarrollo local (con telemetría desactivada en `/home/user/.gemini/antigravity-cli/settings.json`), y aprovechando **`agy mcp add`** para conectar los 4 MCP (`spacerace`, `microsoft-learn`, `azure-mcp`, `spacerace-telemetry`) en este servidor ante la ausencia de `claude` CLI.

---

## 2. Bloque P0 — Críticos / Bloqueantes en Vivo (Arreglar antes de las 10:30 AM)

### 1. `FableStrategist`: HTTP 400 garantizado en Anthropic, truncamiento por `max_tokens`, Durable invertido y bucle infinito en RFPs
- **Archivos:**
  - [fable_strategist.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L1805-L1808), [L2075](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L2075), [L2185-L2193](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L2185-L2193), [L2220-L2239](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L2220-L2239), [L2363-L2385](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L2363-L2385), [L2472](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L2472)
  - [daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1472-L1473)
- **Bugs verificados:**
  - `STRATEGIC_DIRECTIVE_SCHEMA.recommended_actions.items` es `{"type": "object"}` **sin `"additionalProperties": false`** → Anthropic Structured Outputs responde **HTTP 400** en el 100% de llamadas reales.
  - `max_tokens=2048` (`1536` en fallback) trunca la salida cuando el `thinking` adaptativo de Fable 5.2 (`high`/`xhigh`) consume presupuesto.
  - Línea `2472` invierte el chequeo de Durable (`error_code not in (None, "durable_api_disabled")`): un rechazo HTTP 200 con `{ok: false, error_code: None}` queda aprobado como `verified=True`.
  - `daemon.py:1472` dispara `event_kind="rfp"` cada tick (`1 s`) sobre el mismo snapshot de SQLite mientras `fable_strategist.py:2188` omite el cooldown → bucle infinito hasta quemar `$25` / recibir `429`. Además, si hay una llamada `periodic` en vuelo (`in_flight`), eventos críticos (`crash` / `rfp`) se descartan.
  - `AdvisorKillSwitch(window_size=50)` queda ciego 25+ minutos e ignora errores `400`/`401`/`500`/`529`.
- **Reparación:**
  - Reemplazar `recommended_actions.items` por un sobre estricto `{"kind", "params_json", "additionalProperties": false}` (o unión estricta con `additionalProperties: false` en cada objeto).
  - Subir `max_tokens` a `8192–16384` (`4096+` fallback) y manejar explícitamente `stop_reason == "max_tokens"`.
  - Corregir condición Durable a `error_code != "durable_api_disabled"`.
  - Deduplicar RFPs por `(tick, frozenset(rfp_ids))`, aplicar cooldowns por tipo de evento, añadir cola prioritaria de 1 slot (`crash > rfp > assay > periodic`) para no perder eventos durante `in_flight`, y añadir *circuit breaker* de 3 errores consecutivos.

### 2. `MissionStateMachine`: marca `"orbit_achieved"` / `"booster_landed"` como `FAILED`, corrompe lotes y tiene ventana de doble envío en `kill -9`
- **Archivos:**
  - [daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L506-L627), [L663-L702](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L663-L702), [L1199](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1199), [L1232](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1232), [L1276-L1381](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1276-L1381)
- **Bugs verificados:**
  - `flight_playback` en L596 y L1199 solo acepta `("success", "orbit_inserted", "landed", "docked")` → **`"orbit_achieved"`** (literal oficial de `/docs`) y **`"booster_landed"`** transicionan una órbita/aterrizaje exitoso directo a `FAILED` y disparan falsa alerta de crash. Además, fallos con `phase="booster_landing"` contaminan el estado orbital.
  - El 1.er recibo de `spot_trade` marca `FUELED` antes de `refuel_assembly` (y en multi-misión avanza 2 misiones a la vez).
  - `upload_flight_software` marca `VM_UPLOADED` antes de `bind_flight_software` y sin capturar `created_id` (`gnc-...`).
  - `build_earth_pad` ignora los 12 ticks de obra (`pad_operational`).
  - `phase in ("ascent", ...)` marca viajes multi-tramo como `ARRIVED` al llegar a LEO; `spot_trade` hardcodea `"node_id": "earth"` incluso en espaciopuertos secundarios; `"rud" in low` da falso positivo con `"rudder"` / `"crude"`; `thermal_runaway` se trata como `FAILED` terminal en lugar de alerta; lanzamientos con `ok=False` fallan sin reintento con *backoff*; llegadas/`assay_discovery` no se emparejan por `assembly_id`.
  - `mark_step_submitted()` se ejecuta **después** del `POST` y guarda un hash de `idempotency_key` distinto al enviado por red (riesgo de doble envío o deadlock tras `kill -9`).
- **Reparación:**
  - Aceptar `"orbit_achieved"`, `"booster_landed"`, `"capture_achieved"`, `"survived"` como resultados exitosos y aislar fallos de `phase="booster_landing"`.
  - Exigir recibo terminal exacto (`refuel_assembly` → `FUELED`; `bind_flight_software` + `created_id` → `VM_UPLOADED`; `pad_operational` tras 12 ticks → `PAD_BUILD`), guardia `pending_step`, nombres de programa únicos/reutilizables, `to_node == destination_node` + `"atmospheric_reentry"`, `mission.spaceport_id` en `spot_trade`, regex `\brud\b`, alerta no terminal en `thermal_runaway`, emparejamiento por `assembly_id` vía `telemetry_pulse.assemblies[]`, y reintento con backoff cuando launch devuelva `ok=False`.
  - Persistencia **write-ahead** ANTES del POST: guardar `(pending_step, pending_idempotency_key, pending_actions_json, pending_sent_tick, dispatch_confirmed=0)`, actualizar `dispatch_confirmed=1` tras HTTP 200, y re-enviar usando exactamente `pending_idempotency_key` al reiniciar o expirar timeout.
  - Tratar `command_queued` y `action_receipt.command_id` / `queued_for_pass_tick` como `QUEUED_COMMS` (pendiente de ventana DSN), no como ejecutado.

### 3. Bootstrap autónomo en arranque, `--dry-run` sin WS, supervisión ante excepciones y poller `$0` de mercados
- **Archivos:**
  - [daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L355), [L972](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L972), [L1401-L1618](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1401-L1618)
  - [ingestor.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/ingestor.py#L455), [L1226](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/ingestor.py#L1226)
- **Reparación:**
  - Auto-sembrar la misión inicial `asm_starter_lifter_1` en `bootstrap()` (`create_mission()` actualmente tiene 0 llamadores), seleccionando el shell LEO de menor `dv_plane` factible para el `home_spaceport` asignado (verificando `assemblies`/`transits` vivos), llamando a `get_health()` / `get_event()` y reenviando `SPACERACE_GATE_PASSWORD`.
  - Arreglar `--dry-run` ([daemon.py:1576, 1613-1618](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1576)) para ejecutar `bootstrap()` y `StreamIngestor` WebSocket, bloqueando únicamente `POST /v1/company/actions`.
  - Envolver `tick_once()`, `on_packet` (`ingestor.py:1226`) y el parseo de celdas `recon_geoscan` (`ingestor.py:455`, prevención de *poison pill*) en `try/except`, y supervisar `_run_ingestor_loop()` con auto-reinicio.
  - Añadir poller `$0` concurrente (`asyncio.gather` sobre `get_rfps`, `get_market_macro`, `get_market_orderbook`, `get_p2p_listings`, `get_p2p_contracts`, `get_leaderboard`, `get_comms`) persistiendo en `store.record_market_snapshot()` (actualmente 0 llamadores).

### 4. `SpaceRaceStore.get_latest_state()` sobrescribe el estado completo en el tick + 1
- **Archivos:**
  - [ingestor.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/ingestor.py#L543-L556), [L1069-L1081](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/ingestor.py#L1069-L1081)
  - [fable_strategist.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L1038), [L1992-L2007](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py#L1992-L2007)
- **Reparación:**
  - Implementar `get_merged_company_state()` combinando la base del último `state` / `telemetry_full` / `whoami` con el overlay del último `telemetry_pulse` para que `home_spaceport`, `assemblies`, `inventories`, `blueprints` y `kits` no desaparezcan después del tick 1.
  - Leer `whoami["home_spaceport"]["weather"]` con fallback `"unknown"` → mantener espera (*hold*), nunca asumir `"clear"`.
  - Corregir `OutcomeGrader` en corredores con wrap-around (`min_az > max_az`) reutilizando `astro._azimuth_in_corridor()`.
  - Enriquecer `distill_store_telemetry()` con flota, inventarios, mercados, RFPs y misiones reales.

### 5. `STARTER_LEO_ASCENT_SRC` escapa en `>= 400 km` y `REUSABLE_BOOSTER_LANDING_SRC` choca con `0–10 t` de carga
- **Archivos:**
  - [flight_programs.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/flight_programs.py#L24-L100), [L177-L297](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/flight_programs.py#L177-L297)
  - [sweep_workbench.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/sweep_workbench.py#L917-L926)
  - [daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1052-L1088)
- **Bugs reproducidos:**
  - Con `target_alt_m=400–620 km` (`leo_return` / `sso_polar`), el ascenso escapa (`ecc=1.57`).
  - Con cargas de `0–5 t`, el booster aterriza a `45–63 m/s` (`0/20` a `0 t`, `3/20` a `5 t`) mientras `sweep_workbench.py` lo marca como `hitl_ready=True`.
- **Reparación:**
  - Ajustar el perfil SECO/loft para cubrir `target_alt_m=220..620 km`.
  - Hacer adaptativa la reserva de combustible S1 y el *entry burn* en el rango `0..13.5 t`.
  - Exigir `booster_pass_rate >= threshold` dentro de `hitl_ready` en `sweep_workbench.py`.
  - Ejecutar `daemon.verify_onboard_program()` pasando el `home_spaceport`, azimut, clima, payload y `booster_source` reales.

### 6. Azure Container Apps (SMB UID `10001`, WAL dual sobre SMB, `deploy_azure_aca.sh`) y `.gitignore`
- **Archivos:**
  - [Dockerfile](file:///home/user/swarm-rocket/Dockerfile#L25-L28)
  - [deploy_azure_aca.sh](file:///home/user/swarm-rocket/scripts/deploy_azure_aca.sh#L299-L551)
  - [.gitignore](file:///home/user/swarm-rocket/.gitignore)
- **Bugs verificados:**
  - `appuser` (UID `10001`) falla con `Permission denied` en Azure Files SMB si faltan `uid=10001,gid=10001,file_mode=0777,dir_mode=0777`.
  - Dos conexiones SQLite WAL concurrentes sobre SMB `nobrl,cache=none` provocan bloqueos o corrupción.
  - La Revisión 1 arranca sin `/data` montado y el script aborta si faltan `ANTHROPIC_API_KEY` / `DURABLE_API_TOKEN` aunque sus flags estén en `false`.
- **Reparación:**
  - Usar 1 única conexión SQLite compartida en SSD local del contenedor (`/tmp/spacerace.sqlite`) con `sqlite3.backup()` asíncrono cada 20–30 s hacia `/data/backups/` (restaurando desde ahí al arrancar) y configurar SMB con `uid=10001,gid=10001,file_mode=0777,dir_mode=0777`.
  - En `deploy_azure_aca.sh`: asignar `AcrPush` únicamente al grupo de seguridad `Azure Admin` (cumpliendo `Proc3`), esperar propagación de `AcrPull`, montar `/data` desde Revisión 1, fallar limpio si falta `hack-rg`, volver opcionales las claves cuyos flags estén en `false`, y propagar `DURABLE_PROXY_URL`, `SPACERACE_GATE_PASSWORD`, `TYPESAFE_API_KEY`, `FAST_ADVISOR_PROVIDER`, `STRATEGIST_MODEL`, `FABLE_SPEED` y `FABLE_MAX_TOKENS`.
  - Añadir a `.gitignore`: `.mcp.json`, `.vscode/mcp.json`, `spacerace-docs/`, `*.db*`, `.hackathon-credentials/`, `credentials/`, `*.pem`, `*.p12`, `*.pfx`, `.venv-cpsat/`.

---

## 3. Bloque P1 — Velocidad del Bucle, Carril Rápido Multi-Proveedor, Cookbooks y Misiones Off-Earth

### 7. Aceleración del bucle táctico (`< 5 ms` de reacción) y DSN Token Bucket
- **Archivos:** [daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1324), [L1480](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1480), [L1594-L1606](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1594-L1606); [protocol.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/protocol.py#L631), [L676](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/protocol.py#L676), [L1007-L1161](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/protocol.py#L1007-L1161); [ingestor.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/ingestor.py#L69), [L645](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/ingestor.py#L645), [L1136-L1177](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/ingestor.py#L1136-L1177)
- **Reparación:**
  - Despertar el bucle táctico vía `asyncio.Event` al llegar paquetes WS (`< 5 ms`), sustituyendo el `sleep(1.0)` fijo.
  - Pre-verificar y pre-subir VMs al arranque; agrupar acciones listas entre múltiples misiones y operaciones de mercado en **1 único lote `POST /v1/company/actions` (`<= 64`) por tick**.
  - Descargar `verify_onboard_program` (`124–183 ms`) y `grade_vm_script` (`182 ms`) a hilos con `asyncio.to_thread()` y cachear `summary_stats()` `1–2 s`.
  - Añadir *token bucket* DSN (1 full/32t, 2 compact/16t) + `resync_on_gap=True` seguro respetando `retry_after_ticks` + jitter y desacoplando el backfill HTTP de las lecturas WS.
  - Incluir `stream_epoch` en la PK de `flight_playbacks` y filtrar consultas al epoch activo.

### 8. Carril rápido multi-proveedor opt-in (sin `agy` en runtime)
- **Archivos:** [fable_strategist.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py), [advisor.py](file:///home/user/swarm-rocket/src/swarm_rocket/advisor.py), [runner.py](file:///home/user/swarm-rocket/src/swarm_rocket/runner.py#L228-L236)
- **Reparación:**
  - Eliminar código muerto (`primary_client` / `worker_client`), exponer `FAST_ADVISOR_PROVIDER=none|jev|foundry|haiku` (default `none`), `STRATEGIST_MODEL`, `STRATEGIST_FALLBACK_MODEL` y `FABLE_SPEED=standard|fast`.
  - Soportar `BetaAdvisorTool20260301Param` (`betas=["advisor-tool-2026-03-01"]`) y `speed="fast"` (`betas=["fast-mode-2026-02-01"]`) vía `client.beta.messages`, seleccionar `thinking` por modelo (`adaptive`/`between_tools`/`disabled`, `display="omitted"`), failover automático en `429`/`5xx`/`timeout`/`refusal` hacia `claude-sonnet-5-5`, y actualizar `MODEL_PRICING_PER_MTOK` (`$8/$40/$0.20` Fable 5.2, `$2/$10/$0.10` Sonnet, `$0.10/$0.50/$0.01` Haiku, `$0.042/$0` Jev/Foundry).
  - En `advisor.py`: manejar `state_check` + `min_prob=0.65` para reversibles en `TypeSafeJevClient`; usar `azure.identity.aio.DefaultAzureCredential` + `AZURE_FOUNDRY_ENDPOINT` en `FoundryDecisionClient`; usar `AsyncAnthropicFoundry` + betas combinados + guarda `between_tools` en `Claude5Client`; capturar `httpx.RequestError` + fallback `DURABLE_API_TOKEN` en `DurableProxyClient`; evitar que `runner.py:228` pase `DurableProxyClient` como `SwarmAdvisor`.

### 9. Completar Cookbooks de Anthropic (Contexto Largo + `OutcomeGrader` + `vm_patches`)
- **Archivos:** [fable_strategist.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/fable_strategist.py), [daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py#L1386-L1413)
- **Reparación:**
  - Migrar `_call_messages_api` a `client.beta.messages`, activar `context_management` (`clear_thinking_20251015`, `clear_tool_uses_20250919`, `compact_20260112`) y `cache_control={"type": "ephemeral"}` por turno (eliminando el reinicio duro con amnesia cada 3 turnos).
  - Conectar `OutcomeGrader.grade_and_revise_async()` cubriendo las 5 `FlightPhase` y los 7 escenarios HITL de sitio.
  - Hacer que `daemon._apply_completed_directives()` ejecute `directive.vm_patches` y `priority_missions`.

### 10. Parser completo de `/v1/catalog`, VMs Off-Earth / Sitios y Economía Industrial
- **Archivos:** [astro.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/astro.py), [economics.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/economics.py), [flight_programs.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/flight_programs.py), [rk4_twin.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/rk4_twin.py), [sweep_workbench.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/sweep_workbench.py), [daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py)
- **Reparación:**
  - Parsear `/v1/catalog` completo (`.nodes[]`, `.modules[]`, `.recipes[]`, `.spot_prices_by_hub`, `.macro_economy`), habilitar Lambert jerárquico J2000 multi-cuerpo (`MU_EARTH`/`MU_SUN`/`MU_JUPITER`), añadir `--catalog` en `sweep_workbench.py` y soportar `origin_node`, `kits`, `cargo`, Land-Anywhere, `transfer_mode` y `entry_fpa_deg`.
  - Implementar `ATMOSPHERIC_REENTRY_SRC` y `ORBITAL_DOCKING_SRC` en `flight_programs.py`, corregir `VACUUM_TRANSFER_SRC` para Marte y Ceres, subir el tope de `cryocooler_kw` en `SITE_AUTONOMY_FDIR_SRC` (`58` → `110 kW`) y margen de batería en noche lunar, corregir `orbital_docking` `speed_ms` (líneas `800`, `919`) y drag atmosférico en `powered_descent` (línea `1495`) en `rk4_twin.py`.
  - Añadir `Semaphore(2)` en HITL + rastreador `16/10 t`, vincular automáticamente `upload_site_autonomy` / `bind_site_autonomy` tras `deploy_kit`, y modelar `mass_driver`, `compute_cluster`, `solar_power_transmitter` y `UtilityTariff` en `economics.py`.

---

## 4. Bloque P2 — Demo de Jueces (3:00 PM) y Ergonomía Operativa

### 11. Observabilidad, Drill real, MCP completo, Codespaces y Runbook
- **Daemon & Salud ([daemon.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/daemon.py)):** Logs JSON estructurados a `stdout`; `/health` real (`503` si el ingestor murió o SQLite no escribe) con `allow_nan=False`.
- **Resiliencia ([scripts/rollback.sh](file:///home/user/swarm-rocket/scripts/rollback.sh)):** Drill `kill -9` real contra `SpaceRaceDaemon` / `SpaceRaceStore` verificando recuperación idempotente.
- **MCP ([telemetry_mcp.py](file:///home/user/swarm-rocket/src/swarm_rocket/spacerace/telemetry_mcp.py)):** Exponer tablas `mission_workflows` y `mission_transitions`, añadir herramientas de conveniencia y opción de transporte HTTP `/mcp`.
- **Sincronización & Contenedor:** Añadir `SPACERACE_GATE_PASSWORD`, `/v1/event` y `/v1/market/macro` a [scripts/sync_spacerace_docs.sh](file:///home/user/swarm-rocket/scripts/sync_spacerace_docs.sh); fijar tag explícito de `uv` en [Dockerfile](file:///home/user/swarm-rocket/Dockerfile); crear `.devcontainer/devcontainer.json` y `.vscode/mcp.json`.
- **Runbook ([docs/SPACERACE_KICKOFF_RUNBOOK.md](file:///home/user/swarm-rocket/docs/SPACERACE_KICKOFF_RUNBOOK.md)):** Mantener los 17 *resource providers* verificados, añadir comandos `agy mcp add`, documentación de `AcrPush` en `Azure Admin`, Container Apps Sandboxes y guion actualizado de demo para jueces.

---

## 5. Criterios de Verificación y Checklist Pre-Kickoff

Tras implementar los bloques P0, P1 y P2, todo debe pasar antes de hacer merge/tag de despliegue:

1. **Suite completa de tests:** `uv run pytest -q tests/` (sin regresiones ni mocks permisivos en esquemas/outcomes).
2. **Smoke local:** `bash scripts/smoke_local.sh` en verde.
3. **Integridad de artefactos sellados:** `sha256sum -c artifacts/env_freeze.sha256 artifacts/RESULTS.sha256`.
4. **Checklist en el Kickoff (9:30–10:30 AM):**
   - [ ] Ejecutar `bash scripts/sync_spacerace_docs.sh` con `SPACERACE_BASE_URL` y `SPACERACE_GATE_PASSWORD` reales y refrescar catálogo (`sweep_workbench.py --catalog`).
   - [ ] Confirmar en vivo si se habilitan proveedores externos (`FAST_ADVISOR_PROVIDER=none` por defecto; activar solo si se aprueba explícitamente).
   - [ ] Validar `daemon --dry-run` conectando WS + `bootstrap()` sin enviar `POST /v1/company/actions`.
   - [ ] Desplegar en Azure Container Apps vía `scripts/deploy_azure_aca.sh` verificando `/health == 200` y backup continuo de SQLite en `/data/backups/`.
