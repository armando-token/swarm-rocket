# Runbook Operativo del Día del Evento — Space Race (`swarm-rocket`)

> **Evento:** *Systems of Intelligence* (Durable Intelligence · Anthropic · Microsoft)  
> **Fecha y sede:** Sábado 12 de diciembre de 2026 · Microsoft Silicon Valley (`1045 La Avenida St, Mountain View, CA 94043`)  
> **Repositorio base:** `/home/user/swarm-rocket` (rama `main`)  
> **Regla de oro de seguridad:** **NUNCA** subir tokens, claves ni `.env*`/`.mcp.json`/`*.sqlite*` a Git ni imprimir secretos en logs. **NUNCA** instalar los paquetes bloqueados (`nenya`, `typesafe-ai`, `agent-framework`, `highspy==1.16.0`, `ortools==10.0.0rc1`).

---

## Cronograma Clave del Día

| Hora | Hito | Objetivo del Equipo |
|---|---|---|
| **Antes de 9:30 AM** | Pre-check local y Azure | Cuenta `platform.claude.com`, herramientas instaladas, Azure Proc1/Proc2 completos |
| **9:30 – 10:00 AM** | Puertas, desayuno y Discord | Recibir créditos ($1,200/equipo), cargar `.env.local`, conectar los 3 MCP |
| **10:00 – 10:30 AM** | Kickoff oficial | Verificar acceso a `hack-rg`, Docker `linux/amd64` y smoke test local |
| **10:30 AM** | **Inicio del partido (Build begins)** | Registrar compañía, sincronizar docs, arrancar ingestor WAL, lanzar a LEO |
| **11:30 AM – 2:30 PM** | Escalado orbital y economía | Desplegar daemon 24/7 en Azure ACA, recuperación S1 (-62%), Lambert, `step_site()`, Fable 5.2 |
| **3:00 PM** | **Cierre y demo en mesa (Floor Judging)** | Enseñar `/status`, telemetría SQLite WAL (>16 ticks) y prueba de durabilidad `kill -9` |
| **4:30 PM** | Finales en escenario (3D broadcast) | Mantener `--min-replicas 1` activo en Azure mientras las laptops están cerradas |

---

## 1. Checklist Pre-9:30 AM (Antes de Llegar / Antes del Kickoff)

### 1.1 Cuenta Anthropic y Toolchain Local
- [ ] Crear/verificar cuenta activa en `https://platform.claude.com` (lista para canjear el crédito de **$500/equipo** y generar `ANTHROPIC_API_KEY`).
- [ ] Verificar herramientas en `PATH`:
  ```bash
  git --version
  uv --version
  python3 --version          # Python 3.12
  curl --version | head -n1
  jq --version
  openssl version
  sqlite3 --version
  az --version | head -n5
  docker version             # o Dev Container con Docker-in-Docker
  node --version && npx --version  # requerido para Azure MCP
  claude --version           # Claude Code CLI
  ```
- [ ] Validar el entorno congelado del repositorio (100% offline, 0 llamadas de red):
  ```bash
  cd /home/user/swarm-rocket
  uv sync --frozen
  sha256sum -c artifacts/env_freeze.sha256
  bash scripts/smoke_local.sh
  bash scripts/deploy_azure_aca.sh --dry-run
  bash scripts/sync_spacerace_docs.sh --dry-run
  ```

### 1.2 Azure Proc1 y Proc2 (`rjygraham/Systems-of-Intelligence`)
Referencia oficial: `https://github.com/rjygraham/Systems-of-Intelligence`

1. **Proc1 — Cuenta Gratuita de Azure (solo el líder / dueño del trial):**
   - Ir a `https://azure.microsoft.com/free` con una cuenta Microsoft personal, teléfono para SMS y tarjeta física de verificación (no prepaga/virtual; no se cobra sin upgrade).
   - Abrir `https://portal.azure.com` → **Subscriptions** → confirmar estado **Active**.
   - Anotar el **Subscription ID** (`<SUBSCRIPTION_ID>`) y el **Directory (tenant) ID** (`<TENANT_ID>`).

2. **Proc2 — Provisión de Equipo, Grupo `Azure Admin` y `hack-rg` (solo el dueño del trial):**
   - Clonar/usar `rjygraham/Systems-of-Intelligence` y ejecutar el script idempotente **una sola vez** (si se interrumpe, el mismo dueño puede re-ejecutarlo sin banderas adicionales; los participantes **no** deben correrlo):
     ```bash
     az login --tenant "<TENANT_ID>" --use-device-code
     sed -i 's/\r$//' scripts/bootstrap-team.sh
     bash scripts/bootstrap-team.sh "<TENANT_ID>" "<SUBSCRIPTION_ID>" "westus3"
     ```
   - ¿Qué aprovisiona exactamente `bootstrap-team.sh`?
     - Solicita el registro asíncrono de los 17 resource providers de `scripts/resource-providers.json` en la suscripción (incluyendo `Microsoft.App`, `Microsoft.ContainerRegistry`, `Microsoft.Storage`, `Microsoft.OperationalInsights`, `Microsoft.ManagedIdentity`).
     - Crea el grupo de seguridad **Azure Admin** y los 5 usuarios miembro `hack-user01`..`hack-user05@<tenant>.onmicrosoft.com`.
     - Crea el resource group **`hack-rg`** en la región elegida y asigna únicamente **Owner** y **Container Apps SandboxGroup Data Owner** al grupo **Azure Admin** en ámbito `hack-rg` (nunca en toda la suscripción).
   - **Manejo seguro de credenciales:** importar los JSON generados en `$HOME/.hackathon-credentials/setup.*` a un gestor de contraseñas, entregar a cada integrante solo su propio usuario y eliminar los archivos locales inmediatamente.
   - **Verificación Part E:** cada participante entra a `https://portal.azure.com` en ventana privada con `hack-user0X@<tenant>.onmicrosoft.com`, cambia la contraseña inicial y completa **MFA**.
   - **Confirmar proveedores en estado `Registered` antes de desplegar:**
     ```bash
     for ns in Microsoft.App Microsoft.ContainerRegistry Microsoft.Storage Microsoft.OperationalInsights Microsoft.ManagedIdentity; do
       printf '%-34s ' "$ns"
       az provider show --namespace "$ns" --subscription "<SUBSCRIPTION_ID>" --query registrationState -o tsv
     done
     ```

---

## 2. 9:30 – 10:30 AM: Credenciales en Discord, Entorno y MCP

### 2.1 Paquete de Créditos ($1,200/equipo en Discord)
Al hacer check-in a las 9:30 AM, recopilar en el canal oficial de Discord:
- **Anthropic ($500):** código de crédito en `platform.claude.com` → exportar `ANTHROPIC_API_KEY` y autenticar `claude`.
- **Durable Intelligence ($500):** `DURABLE_API_TOKEN` (y/o `DURABLE_API_KEY`) + `DURABLE_PROXY_URL`.
- **Microsoft Azure ($200):** voucher / suscripción activa; autenticar CLI con la **cuenta miembro** de Proc2 (hacer `az logout` primero si quedaba la cuenta personal):
  ```bash
  az logout || true
  az login --tenant "<TENANT_ID>"
  az account set --subscription "<SUBSCRIPTION_ID>"
  az group show --name hack-rg --query "{name:name, location:location}" -o table
  ```
- **Space Race (10:30 AM):** `SPACERACE_API_URL` (URL del servidor del partido) y código de inscripción `<EVENT_PASSCODE>` (o token pre-asignado).

### 2.2 Archivo de Entorno Local (`.env.local`, ignorado por `.gitignore`)
Crear el archivo en formato limpio `CLAVE=VALOR` (sin `export` ni comillas, compatible tanto con `docker run --env-file` como con Bash vía `set -a; source .env.local; set +a`) y permisos `600` (nunca commitearlo):
```bash
cd /home/user/swarm-rocket
umask 077
cat > .env.local <<'EOF'
SPACERACE_API_URL=https://<MATCH_SERVER_FROM_DISCORD>
SPACERACE_API_TOKEN=<SPACERACE_API_TOKEN>
ANTHROPIC_API_KEY=<ANTHROPIC_API_KEY>
DURABLE_API_TOKEN=<DURABLE_API_TOKEN>
DURABLE_API_KEY=<DURABLE_API_TOKEN>
DURABLE_PROXY_URL=https://api.durableintel.com
DB_PATH=/home/user/swarm-rocket/runs/spacerace.sqlite
SPACERACE_DB_PATH=/home/user/swarm-rocket/runs/spacerace.sqlite
STATUS_PORT=8080
FABLE_ENABLED=false
DURABLE_API_ENABLED=false
AZURE_RESOURCE_GROUP=hack-rg
AZURE_LOCATION=westus3
AZURE_ACR_NAME=acrswarmrocket01
AZURE_STORAGE_ACCOUNT=stswarmrocket01
EOF
chmod 600 .env.local
set -a; source .env.local; set +a
```

### 2.3 Configuración de Servidores MCP (Quickstart + Proc4)
Plantilla versionada sin secretos en [`configs/mcp.template.json`](../configs/mcp.template.json).

**Opción recomendada (CLI directa de Claude Code, sin guardar secretos en disco dentro del repo):**
```bash
# 1. Space Race HTTP MCP (leer 5 ICDs, /v1/catalog, whoami, HITL en desarrollo)
claude mcp add --transport http spacerace "$SPACERACE_API_URL/mcp" \
  --header "Authorization: Bearer $SPACERACE_API_TOKEN"

# 2. Microsoft Learn MCP (documentación oficial de Azure, sin login)
claude mcp add --transport http microsoft-learn https://learn.microsoft.com/api/mcp

# 3. Azure MCP Server (usa el login local de 'az login', nunca contraseñas en JSON)
claude mcp add azure-mcp -- npx -y @azure/mcp@latest server start

# 4. Space Race Telemetry MCP local (solo lectura sobre SQLite WAL, $0 costo DSN)
claude mcp add spacerace-telemetry -- uv run --frozen --no-dev python -m swarm_rocket.spacerace.telemetry_mcp --db "$SPACERACE_DB_PATH"

# Verificar los 4 servidores conectados
claude mcp list
```

**Opción alternativa con `.mcp.json` local (sin commitear):** copiar `configs/mcp.template.json` a `.mcp.json`, reemplazar únicamente `<MATCH_SERVER>` manteniendo `${SPACERACE_API_TOKEN}`, y agregar `.mcp.json` a `.git/info/exclude`.

> **Advertencia de seguridad (Proc4):** `azure-mcp` opera con tu cuenta `hack-user0X` que hereda **Owner** en `hack-rg`. Revisa y aprueba explícitamente cada operación destructiva o cambio RBAC antes de confirmarlo.

---

## 3. 10:30 AM: Flujo de Primera Órbita en 5 Pasos (`swarm_rocket.spacerace`)

### Paso 1 — Registrar compañía ($0) y sincronizar especificaciones offline
Si Discord entregó un `<EVENT_PASSCODE>` (en vez de token preasignado), **solo un integrante** registra la compañía:
```bash
export SPACERACE_API_URL="https://<MATCH_SERVER_FROM_DISCORD>"

curl -fsSL -X POST -H "Content-Type: application/json" \
  -d '{
    "name": "Swarm Rocket",
    "email": "lead@team.dev",
    "members": ["Member1", "Member2", "Member3"],
    "passcode": "<EVENT_PASSCODE_FROM_DISCORD>"
  }' "$SPACERACE_API_URL/v1/register" | jq .
```
Guardar el token devuelto en `.env.local` como `SPACERACE_API_TOKEN`, recargar `set -a; source .env.local; set +a`, verificar capital/corredor de azimut (`$0`) y descargar los 5 ICDs + OpenAPI + schema + catalog en `./spacerace-docs/`:
```bash
curl -fsSL -H "Authorization: Bearer $SPACERACE_API_TOKEN" \
  "$SPACERACE_API_URL/v1/company/whoami" \
  | jq '{company_id, cash_usd, home_spaceport_id, home_spaceport, stream_latest_seq}'

bash scripts/sync_spacerace_docs.sh
```
Hardware inicial confirmado: `$4,000,000` (+ línea de crédito `$1.0M`, ampliable a `$2.5M` tras primera órbita), 1 plataforma con antena de 150 Mbps, y cohete seco `asm_starter_lifter_1` (`bp_starter_lifter_mk1`, 13.5 t LEO, VM vacía).

### Paso 2 — Iniciar Ingestor WebSocket (16-tick ring → SQLite WAL)
El servidor solo conserva los **últimos 16 ticks en RAM** y `GET /v1/company/state` cobra penalidades DSN de **$2,500 a $25,000** si se excede 1 consulta completa cada 32 ticks.  
Arrancar nuestra capa `swarm_rocket.spacerace.protocol` + `swarm_rocket.spacerace.ingestor` (`SpaceRaceStore` indexado por `(stream_epoch, seq)`) **antes** de lanzar órdenes:
```bash
# Modo verificación rápida (dry-run / status local sin emitir acciones)
uv run python -m swarm_rocket.spacerace.daemon --dry-run
```
Esto mantiene el ticket de 60 s (`POST /v1/company/ws-ticket` → `WS /ws/company/stream`), respalda automáticamente los 9 tipos de `CompanyStreamPacket` (`telemetry_pulse`, `action_receipt`, `command_queued`, `recon_geoscan`, `assay_discovery`, `flight_playback`, `order_fill`, `event`, `dm_received`) y expone `/health` y `/status` en el puerto `8080`.

### Paso 3 — Calcular azimut de lanzamiento y calificar el programa VM localmente ($0)
Usar nuestros módulos locales `swarm_rocket.spacerace.astro`, `vm_linter`, `rk4_twin` y `flight_programs` antes de pagar `$2,000` en el banco HITL:
```bash
uv run python -c "
import json
from pathlib import Path
from swarm_rocket.spacerace import astro, vm_linter, rk4_twin, flight_programs

# 1. Validar sintaxis, tamaño (<=24,576 B) y presupuesto (<=4,000 ops/step) de STARTER_LEO_ASCENT_SRC
lint = vm_linter.lint_vm_source(flight_programs.STARTER_LEO_ASCENT_SRC, mode='flight')
print('LINT_OK:', lint)

# 2. Verificar corredor de azimut desde ./spacerace-docs/catalog.json hacia leo_return (51.64 deg)
catalog = json.loads(Path('spacerace-docs/catalog.json').read_text())
ports = astro.parse_spaceports_from_catalog(catalog)
print('Spaceports cargados:', len(ports))
"
```
Correr la suite local de física y VM (`uv run pytest -q tests/test_spacerace_flight_vm.py tests/test_spacerace_astro_econ.py`) para garantizar `periapsis >= 145 km`, `ecc < 0.22`, `peak_q <= 54,000 Pa` y corte explícito de motores (`throttle = 0.0` vía vis-viva SECO) a costo `$0`. Solo tras 100% de éxito local, ejecutar una calificación HITL (`POST /v1/company/test-stand/flight`, `$2,000`).

### Paso 4 — Comprar propelentes exactos y cargar `asm_starter_lifter_1`
> **Trampa frecuente:** Etapa 1 (`Booster-S1`) quema **methalox** (`319.8 t lox + 90.2 t lch4`) y Etapa 2 (`Upper-S2`) quema **hydrolox** (`94.27 t lox + 15.73 t lh2`). **NO comprar RP-1**; no entra en ningún tanque del Starter Lifter Mk-I.

Validar el lote localmente con `swarm_rocket.spacerace.actions` (`validate_action` con `deny_unknown_fields` y `make_idempotency_key`) y enviarlo a `POST /v1/company/actions`:
```bash
curl -fsSL -X POST \
  -H "Authorization: Bearer $SPACERACE_API_TOKEN" \
  -H "Content-Type: application/json" \
  -H "X-Spacerace-Source: daemon" \
  -d '{
    "idempotency_key": "boot-01-fuel-starter",
    "actions": [
      {"kind": "spot_trade", "node_id": "earth", "commodity": "lox",  "delta_tonnes": 415.0},
      {"kind": "spot_trade", "node_id": "earth", "commodity": "lch4", "delta_tonnes": 91.0},
      {"kind": "spot_trade", "node_id": "earth", "commodity": "lh2",  "delta_tonnes": 16.0},
      {"kind": "refuel_assembly", "assembly_id": "asm_starter_lifter_1", "lox_tonnes": 414.1, "lch4_tonnes": 90.2, "lh2_tonnes": 15.8}
    ]
  }' "$SPACERACE_API_URL/v1/company/actions" | jq .
```
Confirmar la ejecución en `action_receipt` dentro de SQLite (HTTP `200` solo confirma encolado para el siguiente tick).

### Paso 5 — Subir VM de ascenso, enlazar, lanzar a `leo_return` y dejar el daemon en operación
1. Subir `STARTER_LEO_ASCENT_SRC` (`upload_flight_software`, `phase="ascent"`), enlazar con `bind_flight_software`, y ejecutar `launch_transit` hacia `leo_return` con `launch_azimuth_deg` dentro de `[min_azimuth_deg, max_azimuth_deg]` de tu `home_spaceport` cuando el clima esté despejado.
2. Arrancar el daemon completo (bucle determinista 1 s + `MissionStateMachine` persistida en SQLite WAL + `FableStrategist` asíncrono cada 15–60 s):
   ```bash
   # Modo determinista puro (sin costo LLM hasta confirmar primera órbita)
   FABLE_ENABLED=false uv run python -m swarm_rocket.spacerace.daemon

   # Una vez estable en órbita, activar estratega Claude Fable 5.2 (prefijo inmutable + OutcomeGrader)
   FABLE_ENABLED=true uv run python -m swarm_rocket.spacerace.daemon
   ```
3. Próximos multiplicadores de NEV (11:30 AM – 2:30 PM): habilitar `REUSABLE_BOOSTER_LANDING_SRC` (**-62%** de costo de reconstrucción de Etapa 1), desplegar `SITE_AUTONOMY_FDIR_SRC` (`step_site()` para noches lunares de 14 días, tormentas CME / `sel_latched`, límite térmico `395 K` y boiloff de LH2), optimizar transferencias con `astro.compute_porkchop()` y monetizar con `economics.evaluate_market_opportunities()` (tarifas públicas, RFPs y contratos P2P).

---

## 4. Despliegue en Producción: Azure Container Apps vs Servidor Linux

### 4.1 Opción A (Recomendada): Azure Container Apps (ACA) — 1 Réplica Persistente
Ideal para mantener el ingestor WebSocket y el daemon activos incluso si falla el Wi-Fi del salón o se cierran las laptops antes de las finales de las 4:30 PM.

**Decisiones clave de arquitectura (alineadas con Proc3 y Cookbook ACA):**
- **`--min-replicas 1 --max-replicas 1`:** prohíbe scale-to-zero (que cortaría el cursor WebSocket) y prohíbe múltiples réplicas compitiendo por escribir en SQLite WAL.
- **Build local `linux/amd64` + `docker push` a ACR:** según Proc3, *ACR Tasks (`az acr build`) está pausado para créditos gratuitos*, por lo que `deploy_azure_aca.sh` construye localmente con `docker build --platform linux/amd64`, verifica la arquitectura con `docker image inspect` y sube a ACR.
- **Autenticación Entra sin claves de ACR:** crea una identidad administrada (`id-swarm-rocket-aca`) con rol mínimo `AcrPull` sobre el ACR (`--admin-enabled false`).
- **Volumen persistente Azure Files en `/data` (`nobrl,cache=none`):** conserva `/data/spacerace.sqlite` entre reinicios de contenedor.
- **Container App Secrets:** `SPACERACE_API_TOKEN`, `ANTHROPIC_API_KEY` y `DURABLE_API_TOKEN` se inyectan exclusivamente como `secretref:*`, nunca en variables en texto plano ni en Git.

**Comandos de despliegue idempotente:**
```bash
cd /home/user/swarm-rocket
set -a; source .env.local; set +a

# 1. Revisar plan exacto con secretos redactados
bash scripts/deploy_azure_aca.sh --dry-run --tag v1

# 2. Construir imagen linux/amd64, subir a ACR y desplegar en hack-rg
bash scripts/deploy_azure_aca.sh --tag v1

# 3. Para re-desplegar tras cambios de código (usar siempre un tag nuevo: v2, v3...)
bash scripts/deploy_azure_aca.sh --tag v2
```

**Verificación inmediata en Azure:**
```bash
FQDN="$(az containerapp show -g hack-rg -n swarm-rocket-daemon --query properties.configuration.ingress.fqdn -o tsv)"
curl -fsSL "https://${FQDN}/health" | jq .
curl -fsSL "https://${FQDN}/status" | jq .
az containerapp logs show -g hack-rg -n swarm-rocket-daemon --follow
```

### 4.2 Opción B (Respaldo / Alto Cómputo Local): Servidor Linux / VM Ubuntu
Útil si necesitas latencia ultra-baja en disco NVMe local para SQLite WAL (sin capa SMB) o muchos núcleos CPU para barridos masivos de Lambert porkchop y RK4 de 100 semillas.

**Con Docker (misma imagen reproducible):**
```bash
cd /home/user/swarm-rocket
docker build --platform linux/amd64 -t swarm-rocket:local .
mkdir -p /var/lib/swarm-rocket && chown 10001:10001 /var/lib/swarm-rocket

docker run -d \
  --name swarm-rocket-daemon \
  --restart unless-stopped \
  -p 8080:8080 \
  -v /var/lib/swarm-rocket:/data \
  --env-file /home/user/swarm-rocket/.env.local \
  -e DB_PATH=/data/spacerace.sqlite \
  -e SPACERACE_DB_PATH=/data/spacerace.sqlite \
  swarm-rocket:local

curl -fsSL http://127.0.0.1:8080/health | jq .
curl -fsSL http://127.0.0.1:8080/status | jq .
```

**Sin Docker (directo con `uv` en `tmux` / `systemd`):**
```bash
cd /home/user/swarm-rocket
set -a; source .env.local; set +a
tmux new-session -d -s spacerace \
  "uv run --frozen --no-dev python -m swarm_rocket.spacerace.daemon 2>&1 | tee -a runs/daemon.log"
tmux attach -t spacerace
```

### 4.3 Comparativa Rápida

| Criterio | Azure Container Apps (`deploy_azure_aca.sh`) | Servidor Linux / Ubuntu VM |
|---|---|---|
| Continuidad sin laptops (3:00–4:30 PM) | Automática (`--min-replicas 1 --max-replicas 1`) | Automática si corre en VM Azure (`--restart unless-stopped`) |
| Almacenamiento SQLite WAL | Azure Files `/data` (`nobrl,cache=none`, 1 escritor) | Disco local ext4/NVMe (máximo rendimiento WAL) |
| HTTPS público para jueces (`/status`) | Incluido (`https://<FQDN>/status`) | Requiere IP pública / túnel o proxy TLS |
| Gestión de secretos | Container App `secretref:` nativo + Entra `AcrPull` | Archivo `chmod 600` fuera de Git |
| Barridos CPU intensivos (RK4/Lambert) | Escalar `--cpu 2.0 --memory 4.0Gi` | Ideal en VM multi-core dedicada (4–8 vCPU) |

---

## 5. 3:00 PM: Guion de Demo en Mesa para Jueces (Floor Judging)

Tener 3 terminales/pestañas abiertas antes de las 3:00 PM (tiempo sugerido de recorrido: **3 minutos**):

### 5.1 Terminal 1 — Estado en vivo (`/status`, `/health` y logs en streaming)
Mostrar que el sistema opera autónomamente en la nube sin exponer ningún secreto:
```bash
FQDN="$(az containerapp show -g hack-rg -n swarm-rocket-daemon --query properties.configuration.ingress.fqdn -o tsv)"
curl -fsSL "https://${FQDN}/health" | jq .
curl -fsSL "https://${FQDN}/status" | jq .
az containerapp logs show -g hack-rg -n swarm-rocket-daemon --follow
```
Destacar ante el juez:
- `stream_epoch`, `last_seq`, último `tick`, estado de la `MissionStateMachine` y conteo de paquetes capturados.
- Separación de dos velocidades: bucle determinista de `1 s` abajo (verificado antes de volar por `vm_linter` + `rk4_twin`) y `FableStrategist` (`claude-fable-5-2` con prefijo inmutable + `OutcomeGrader`) arriba cada 15–60 s.

### 5.2 Terminal 2 — Telemetría persistente SQLite WAL (prueba contra la ventana de 16 ticks)
Demostrar historial completo retenido localmente a costo `$0` de DSN, mucho más allá del buffer de 16 ticks del servidor:
```bash
DB="${DB_PATH:-/home/user/swarm-rocket/runs/spacerace.sqlite}"
sqlite3 -header -column "$DB" "
  PRAGMA journal_mode;
  SELECT kind, COUNT(*) AS total, MIN(tick) AS first_tick, MAX(tick) AS last_tick
  FROM stream_packets
  GROUP BY kind
  ORDER BY total DESC;
"
```
Mostrar también el cursor actual y trazas persistidas (`action_receipts`, `flight_playbacks`, `assay_discoveries`) consultables por Claude Code / Claude Fable 5.2 a costo `$0` DSN a través de nuestro servidor MCP local de solo lectura (`uv run python -m swarm_rocket.spacerace.telemetry_mcp --db "$DB"`, herramientas `telemetry_summary`, `query_packets`, `query_receipts`, `query_flight_playbacks`, `query_sql_readonly`) sin gastar cuota de `GET /v1/company/state`.

### 5.3 Terminal 3 — Prueba de Durabilidad ante `kill -9` y Rollback `<10 s`
Demostrar en vivo que una muerte abrupta (`SIGKILL` / `kill -9`) **no corrompe el estado ni duplica acciones**:
1. **Drill determinista `kill -9` en SQLite WAL (`<10 s`):**
   ```bash
   cd /home/user/swarm-rocket
   bash scripts/rollback.sh --kill9-drill
   ```
2. **Prueba de idempotencia contra el servidor (misma `idempotency_key` → `deduplicated: true`):**
   ```bash
   KEY="judge-demo-idempotency-01"
   BODY='{"idempotency_key":"'"$KEY"'","actions":[{"kind":"set_peering_policy","max_auto_relay_fee":500,"max_auto_pad_fee":25000}]}'
   curl -fsSL -X POST -H "Authorization: Bearer $SPACERACE_API_TOKEN" -H "Content-Type: application/json" -d "$BODY" "$SPACERACE_API_URL/v1/company/actions" | jq .
   curl -fsSL -X POST -H "Authorization: Bearer $SPACERACE_API_TOKEN" -H "Content-Type: application/json" -d "$BODY" "$SPACERACE_API_URL/v1/company/actions" | jq .
   ```
   - Primera respuesta: `{"ok": true, "queued": 1, "deduplicated": false}`
   - Segunda respuesta: `{"ok": true, "queued": 0, "deduplicated": true}`
3. **Verificación de rollback instantáneo a modo determinista puro (`<10 s`):**
   ```bash
   PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false \
     bash scripts/rollback.sh --verify-only
   ```

### 5.4 Cierre y Limpieza Post-Evento (Después de las 5:30 PM)
- Durante las finales (4:30 PM), confirmar que `minReplicas == 1` en `swarm-rocket-daemon`.
- Al finalizar el hackathon (Proc2/Proc3):
  1. Eliminar todos los recursos de Azure borrando el resource group: `az group delete --name hack-rg --yes --no-wait`.
  2. Como administrador del directorio Entra, deshabilitar o eliminar los 5 usuarios temporales `hack-user01..05` y el grupo `Azure Admin`.
  3. Eliminar `.env.local` y archivos temporales de credenciales locales.
