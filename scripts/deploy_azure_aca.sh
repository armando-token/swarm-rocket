#!/usr/bin/env bash
# Idempotent Azure Container Apps deployment script for swarm-rocket Space Race daemon.
# Aligned with rjygraham/Systems-of-Intelligence (Proc2/Proc3: hack-rg, AcrPush on
# 'Azure Admin', local linux/amd64 Docker build/push to ACR, Entra Managed Identity
# AcrPull propagation wait, zero keys in git/logs) and the Space Race Azure Container
# Apps cookbook (single persistent replica + local SSD SQLite + Azure Files /data
# backups with uid=10001,gid=10001,file_mode=0777,dir_mode=0777 mounted in Rev 1).

set +x
set -euo pipefail
umask 077

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd -- "$SCRIPT_DIR/.." && pwd)"

# Configurable defaults (override via env vars or CLI flags)
RESOURCE_GROUP="${AZURE_RESOURCE_GROUP:-hack-rg}"
LOCATION="${AZURE_LOCATION:-westus3}"
LOCATION_EXPLICIT=false
ACR_NAME="${AZURE_ACR_NAME:-acrswarmrocket01}"
STORAGE_ACCOUNT="${AZURE_STORAGE_ACCOUNT:-stswarmrocket01}"
FILE_SHARE_NAME="${AZURE_FILE_SHARE:-spacerace-data}"
STORAGE_MOUNT_NAME="${AZURE_STORAGE_MOUNT_NAME:-spacerace-data}"
ACA_ENV_NAME="${AZURE_ACA_ENV:-cae-swarm-rocket}"
ACA_APP_NAME="${AZURE_ACA_APP:-swarm-rocket-daemon}"
IDENTITY_NAME="${AZURE_IDENTITY_NAME:-id-swarm-rocket-aca}"
IMAGE_REPO="${IMAGE_REPO:-swarm-rocket}"
IMAGE_TAG="${IMAGE_TAG:-v1}"
CPU="${ACA_CPU:-1.0}"
MEMORY="${ACA_MEMORY:-2.0Gi}"
BUILD_METHOD="${BUILD_METHOD:-local-docker}"
SKIP_BUILD=false
DRY_RUN=false

SPACERACE_API_URL="${SPACERACE_API_URL:-}"
FABLE_ENABLED="${FABLE_ENABLED:-false}"
DURABLE_API_ENABLED="${DURABLE_API_ENABLED:-false}"
DURABLE_PROXY_URL="${DURABLE_PROXY_URL:-https://api.durableintel.com}"
FAST_ADVISOR_PROVIDER="${FAST_ADVISOR_PROVIDER:-none}"
STRATEGIST_MODEL="${STRATEGIST_MODEL:-claude-fable-5-2}"
STRATEGIST_FALLBACK_MODEL="${STRATEGIST_FALLBACK_MODEL:-claude-sonnet-5-5}"
FABLE_SPEED="${FABLE_SPEED:-standard}"
FABLE_MAX_TOKENS="${FABLE_MAX_TOKENS:-8192}"
SPACERACE_LOCAL_DB_PATH="${SPACERACE_LOCAL_DB_PATH:-/tmp/spacerace.sqlite}"
SPACERACE_BACKUP_DIR="${SPACERACE_BACKUP_DIR:-/data/backups}"

TMP_CREATE_FILE=""
TMP_PATCH_FILE=""
cleanup() {
    if [[ -n "$TMP_CREATE_FILE" && -f "$TMP_CREATE_FILE" ]]; then
        rm -f -- "$TMP_CREATE_FILE"
    fi
    if [[ -n "$TMP_PATCH_FILE" && -f "$TMP_PATCH_FILE" ]]; then
        rm -f -- "$TMP_PATCH_FILE"
    fi
}
trap cleanup EXIT

usage() {
    cat <<'EOF'
Usage: bash scripts/deploy_azure_aca.sh [OPTIONS]

Idempotently builds and deploys the swarm-rocket Space Race ground-segment daemon
as a single persistent replica (--min-replicas 1 --max-replicas 1) on Azure
Container Apps inside an existing hack-rg with an Azure Files persistent volume
at /data mounted in Revision 1 (uid=10001,gid=10001,file_mode=0777,dir_mode=0777).

Options:
  --dry-run                   Print planned commands (with all secrets redacted) without executing
  --resource-group <name>     Existing Azure resource group (default: hack-rg)
  --location <region>         Azure region for new resources (default: westus3 or hack-rg region)
  --acr <name>                Azure Container Registry name, 5-50 lowercase alnum (default: acrswarmrocket01)
  --storage-account <name>    Storage account for Azure Files /data, 3-24 lowercase alnum (default: stswarmrocket01)
  --file-share <name>         Azure Files share name (default: spacerace-data)
  --env <name>                Azure Container Apps environment name (default: cae-swarm-rocket)
  --app <name>                Azure Container App name (default: swarm-rocket-daemon)
  --identity <name>           User-assigned managed identity for AcrPull (default: id-swarm-rocket-aca)
  --image-repo <repo>         Container image repository name (default: swarm-rocket)
  --tag <tag>                 Container image tag (default: v1; use a new tag per deploy)
  --cpu <cores>               Container CPU cores (default: 1.0)
  --memory <size>             Container memory (default: 2.0Gi)
  --build-method <method>     local-docker (default, Proc3 free-trial safe) or acr-build
  --skip-build                Skip Docker build/push and only update ACA config/secrets/volume
  -h, --help                  Show this help text

Environment Variables (NEVER committed to git or echoed):
  SPACERACE_API_URL           Required in live mode: match server base URL from Discord
  SPACERACE_API_TOKEN         Required in live mode: Space Race company bearer token (sr-...)
  ANTHROPIC_API_KEY           Required when FABLE_ENABLED=true; optional otherwise
  DURABLE_API_TOKEN           Required when DURABLE_API_ENABLED=true (or DURABLE_API_KEY); optional otherwise
  SPACERACE_GATE_PASSWORD     Optional preview/tournament site gate password
  TYPESAFE_API_KEY            Optional TypeSafe Jev API key
  DURABLE_PROXY_URL           Durable proxy URL (default: https://api.durableintel.com)
  FAST_ADVISOR_PROVIDER       none | jev | foundry | haiku (default: none)
  STRATEGIST_MODEL            Primary strategist model (default: claude-fable-5-2)
  STRATEGIST_FALLBACK_MODEL   Fallback strategist model (default: claude-sonnet-5-5)
  FABLE_SPEED                 standard | fast (default: standard)
  FABLE_MAX_TOKENS            Strategist max_tokens (default: 8192)
  SPACERACE_LOCAL_DB_PATH     Container local SSD SQLite path (default: /tmp/spacerace.sqlite)
  SPACERACE_BACKUP_DIR        Persistent Azure Files backup dir (default: /data/backups)
EOF
}

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

log() {
    echo "[deploy_azure_aca] $*"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --resource-group)
            [[ $# -ge 2 ]] || fail "--resource-group requires a value"
            RESOURCE_GROUP="$2"
            shift 2
            ;;
        --location)
            [[ $# -ge 2 ]] || fail "--location requires a value"
            LOCATION="$2"
            LOCATION_EXPLICIT=true
            shift 2
            ;;
        --acr)
            [[ $# -ge 2 ]] || fail "--acr requires a value"
            ACR_NAME="$2"
            shift 2
            ;;
        --storage-account)
            [[ $# -ge 2 ]] || fail "--storage-account requires a value"
            STORAGE_ACCOUNT="$2"
            shift 2
            ;;
        --file-share)
            [[ $# -ge 2 ]] || fail "--file-share requires a value"
            FILE_SHARE_NAME="$2"
            shift 2
            ;;
        --env)
            [[ $# -ge 2 ]] || fail "--env requires a value"
            ACA_ENV_NAME="$2"
            shift 2
            ;;
        --app)
            [[ $# -ge 2 ]] || fail "--app requires a value"
            ACA_APP_NAME="$2"
            shift 2
            ;;
        --identity)
            [[ $# -ge 2 ]] || fail "--identity requires a value"
            IDENTITY_NAME="$2"
            shift 2
            ;;
        --image-repo)
            [[ $# -ge 2 ]] || fail "--image-repo requires a value"
            IMAGE_REPO="$2"
            shift 2
            ;;
        --tag)
            [[ $# -ge 2 ]] || fail "--tag requires a value"
            IMAGE_TAG="$2"
            shift 2
            ;;
        --cpu)
            [[ $# -ge 2 ]] || fail "--cpu requires a value"
            CPU="$2"
            shift 2
            ;;
        --memory)
            [[ $# -ge 2 ]] || fail "--memory requires a value"
            MEMORY="$2"
            shift 2
            ;;
        --build-method)
            [[ $# -ge 2 ]] || fail "--build-method requires a value"
            BUILD_METHOD="$2"
            shift 2
            ;;
        --skip-build)
            SKIP_BUILD=true
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            fail "Unknown option: $1 (use --help)"
            ;;
    esac
done

# Validate naming constraints up front
[[ "$ACR_NAME" =~ ^[a-z0-9]{5,50}$ ]] || fail "ACR name must be 5-50 lowercase alphanumeric characters: $ACR_NAME"
[[ "$STORAGE_ACCOUNT" =~ ^[a-z0-9]{3,24}$ ]] || fail "Storage account name must be 3-24 lowercase alphanumeric characters: $STORAGE_ACCOUNT"
[[ "$FILE_SHARE_NAME" =~ ^[a-z0-9]([a-z0-9-]{1,61}[a-z0-9])?$ ]] || fail "Invalid Azure Files share name: $FILE_SHARE_NAME"
[[ "$BUILD_METHOD" == "local-docker" || "$BUILD_METHOD" == "acr-build" ]] || fail "--build-method must be local-docker or acr-build"
[[ -f "$REPO_DIR/Dockerfile" ]] || fail "Dockerfile not found at $REPO_DIR/Dockerfile"

# Resolve secrets strictly from environment (NEVER print or log values)
SECRET_SPACERACE="${SPACERACE_API_TOKEN:-}"
SECRET_ANTHROPIC="${ANTHROPIC_API_KEY:-}"
SECRET_DURABLE="${DURABLE_API_TOKEN:-${DURABLE_API_KEY:-}}"
SECRET_GATE_PASSWORD="${SPACERACE_GATE_PASSWORD:-}"
SECRET_TYPESAFE="${TYPESAFE_API_KEY:-}"

MOUNT_OPTIONS="nobrl,cache=none,uid=10001,gid=10001,file_mode=0777,dir_mode=0777"

if $DRY_RUN; then
    EFFECTIVE_API_URL="${SPACERACE_API_URL:-https://<MATCH_SERVER>}"
    LOGIN_SERVER="${ACR_NAME}.azurecr.io"
    FULL_IMAGE="${LOGIN_SERVER}/${IMAGE_REPO}:${IMAGE_TAG}"
    IDENTITY_ID="/subscriptions/<SUBSCRIPTION_ID>/resourceGroups/${RESOURCE_GROUP}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/${IDENTITY_NAME}"

    dry_secrets=(
        'spacerace-api-token="<REDACTED>"'
    )
    dry_env_vars=(
        "SPACERACE_API_URL=${EFFECTIVE_API_URL}"
        "SPACERACE_API_TOKEN=secretref:spacerace-api-token"
    )
    if [[ -n "$SECRET_ANTHROPIC" || "$FABLE_ENABLED" == "true" ]]; then
        dry_secrets+=('anthropic-api-key="<REDACTED>"')
        dry_env_vars+=("ANTHROPIC_API_KEY=secretref:anthropic-api-key")
    fi
    if [[ -n "$SECRET_DURABLE" || "$DURABLE_API_ENABLED" == "true" ]]; then
        dry_secrets+=('durable-api-token="<REDACTED>"')
        dry_env_vars+=(
            "DURABLE_API_TOKEN=secretref:durable-api-token"
            "DURABLE_API_KEY=secretref:durable-api-token"
        )
    fi
    if [[ -n "$SECRET_GATE_PASSWORD" ]]; then
        dry_secrets+=('spacerace-gate-password="<REDACTED>"')
        dry_env_vars+=("SPACERACE_GATE_PASSWORD=secretref:spacerace-gate-password")
    fi
    if [[ -n "$SECRET_TYPESAFE" ]]; then
        dry_secrets+=('typesafe-api-key="<REDACTED>"')
        dry_env_vars+=("TYPESAFE_API_KEY=secretref:typesafe-api-key")
    fi
    dry_env_vars+=(
        "DB_PATH=/data/spacerace.sqlite"
        "SPACERACE_DB_PATH=/data/spacerace.sqlite"
        "SPACERACE_LOCAL_DB_PATH=${SPACERACE_LOCAL_DB_PATH}"
        "SPACERACE_BACKUP_DIR=${SPACERACE_BACKUP_DIR}"
        "STATUS_HOST=0.0.0.0"
        "STATUS_PORT=8080"
        "FABLE_ENABLED=${FABLE_ENABLED}"
        "DURABLE_API_ENABLED=${DURABLE_API_ENABLED}"
        "DURABLE_PROXY_URL=${DURABLE_PROXY_URL}"
        "FAST_ADVISOR_PROVIDER=${FAST_ADVISOR_PROVIDER}"
        "STRATEGIST_MODEL=${STRATEGIST_MODEL}"
        "STRATEGIST_FALLBACK_MODEL=${STRATEGIST_FALLBACK_MODEL}"
        "FABLE_SPEED=${FABLE_SPEED}"
        "FABLE_MAX_TOKENS=${FABLE_MAX_TOKENS}"
    )

    log "DRY-RUN mode enabled (no Azure/Docker mutations will be executed; all secrets redacted)."
    log "Target: rg=${RESOURCE_GROUP} location=${LOCATION} acr=${ACR_NAME} storage=${STORAGE_ACCOUNT}/${FILE_SHARE_NAME} env=${ACA_ENV_NAME} app=${ACA_APP_NAME}"
    log "Image:  ${FULL_IMAGE} (platform=linux/amd64, build_method=${BUILD_METHOD}, skip_build=${SKIP_BUILD})"
    log "Secrets configured (presence only): SPACERACE_API_TOKEN=$([[ -n "$SECRET_SPACERACE" ]] && echo set || echo unset), ANTHROPIC_API_KEY=$([[ -n "$SECRET_ANTHROPIC" ]] && echo set || echo unset), DURABLE_API_TOKEN=$([[ -n "$SECRET_DURABLE" ]] && echo set || echo unset), SPACERACE_GATE_PASSWORD=$([[ -n "$SECRET_GATE_PASSWORD" ]] && echo set || echo unset), TYPESAFE_API_KEY=$([[ -n "$SECRET_TYPESAFE" ]] && echo set || echo unset)"

    cat <<EOF
--- PLANNED COMMANDS (DRY-RUN) ---
# 1. Verify required Azure subscription resource providers (registered via Proc2 bootstrap-team.sh)
az provider show --namespace Microsoft.App --query registrationState -o tsv
az provider show --namespace Microsoft.ContainerRegistry --query registrationState -o tsv
az provider show --namespace Microsoft.Storage --query registrationState -o tsv
az provider show --namespace Microsoft.OperationalInsights --query registrationState -o tsv
az provider show --namespace Microsoft.ManagedIdentity --query registrationState -o tsv

# 2. Verify existing resource group '${RESOURCE_GROUP}' (Proc3: fail cleanly if missing; participants cannot create RGs)
az group exists --name "${RESOURCE_GROUP}"
az group show --name "${RESOURCE_GROUP}" --query location -o tsv

# 3. Ensure user-assigned managed identity, ACR (no admin keys), AcrPush on 'Azure Admin' group ONLY, & AcrPull propagation wait
az identity create --resource-group "${RESOURCE_GROUP}" --name "${IDENTITY_NAME}" --location "${LOCATION}"
az acr create --resource-group "${RESOURCE_GROUP}" --name "${ACR_NAME}" --location "${LOCATION}" --sku Basic --admin-enabled false
az ad group show --group "Azure Admin" --query id -o tsv
az role assignment create --assignee-object-id "<AZURE_ADMIN_GROUP_ID>" --assignee-principal-type Group --role AcrPush --scope "<ACR_RESOURCE_ID>"
az role assignment create --assignee-object-id "<IDENTITY_PRINCIPAL_ID>" --assignee-principal-type ServicePrincipal --role AcrPull --scope "<ACR_RESOURCE_ID>"
# Poll/wait for AcrPull RBAC propagation before az containerapp create
az role assignment list --scope "<ACR_RESOURCE_ID>" --assignee-object-id "<IDENTITY_PRINCIPAL_ID>" --role AcrPull --query 'length(@)' -o tsv

# 4. Build & push linux/amd64 image to ACR (Proc3: local Docker build avoids paused free-trial ACR Tasks)
EOF
    if ! $SKIP_BUILD; then
        if [[ "$BUILD_METHOD" == "local-docker" ]]; then
            cat <<EOF
docker build --platform linux/amd64 --tag "${FULL_IMAGE}" "${REPO_DIR}"
docker image inspect "${FULL_IMAGE}" --format '{{.Os}}/{{.Architecture}}'
az acr login --name "${ACR_NAME}"
docker push "${FULL_IMAGE}"
EOF
        else
            cat <<EOF
az acr build --platform linux/amd64 --registry "${ACR_NAME}" --image "${IMAGE_REPO}:${IMAGE_TAG}" "${REPO_DIR}"
EOF
        fi
    else
        echo "# (--skip-build set; skipping image build/push)"
    fi

    cat <<EOF

# 5. Ensure Storage Account & Azure Files share for persistent backups (/data)
az storage account create --resource-group "${RESOURCE_GROUP}" --name "${STORAGE_ACCOUNT}" --location "${LOCATION}" --sku Standard_LRS --kind StorageV2 --min-tls-version TLS1_2 --allow-blob-public-access false
az storage share-rm create --resource-group "${RESOURCE_GROUP}" --storage-account "${STORAGE_ACCOUNT}" --name "${FILE_SHARE_NAME}" --quota 10

# 6. Ensure Container Apps Environment & register Azure Files storage (storage key redacted)
az containerapp env create --resource-group "${RESOURCE_GROUP}" --name "${ACA_ENV_NAME}" --location "${LOCATION}"
az containerapp env storage set --resource-group "${RESOURCE_GROUP}" --name "${ACA_ENV_NAME}" --storage-name "${STORAGE_MOUNT_NAME}" --azure-file-account-name "${STORAGE_ACCOUNT}" --azure-file-account-key "<REDACTED>" --azure-file-share-name "${FILE_SHARE_NAME}" --access-mode ReadWrite

# 7. Create Container App Revision 1 via --yaml with /data azure-file mount (${MOUNT_OPTIONS}), single persistent replica (--min-replicas 1 --max-replicas 1), & redacted secrets
# (Revision 1 configuration: image=${FULL_IMAGE}, identity=${IDENTITY_ID}, storageType=AzureFile, mountPath=/data, mountOptions="${MOUNT_OPTIONS}")
az containerapp create --resource-group "${RESOURCE_GROUP}" --name "${ACA_APP_NAME}" --environment "${ACA_ENV_NAME}" --yaml "<CREATE_REVISION_1_YAML>"
# Secrets (${#dry_secrets[@]}): ${dry_secrets[*]}
# Env vars (${#dry_env_vars[@]}):
EOF
    for ev in "${dry_env_vars[@]}"; do
        printf '#   %s\n' "$ev"
    done
    cat <<EOF
# Scale: --min-replicas 1 --max-replicas 1 (ingress external targetPort=8080)

# 8. On subsequent updates: update secrets, image, env-vars, & idempotent Azure Files volume mount (/data, mountOptions: ${MOUNT_OPTIONS})
az containerapp update --resource-group "${RESOURCE_GROUP}" --name "${ACA_APP_NAME}" --yaml "<PATCHED_VOLUME_TEMPLATE_YAML>"

# 9. Verify live /health & /status endpoints and stream JSON logs
FQDN=\$(az containerapp show --resource-group "${RESOURCE_GROUP}" --name "${ACA_APP_NAME}" --query properties.configuration.ingress.fqdn -o tsv)
curl -fsSL "https://\${FQDN}/health" | jq .
curl -fsSL "https://\${FQDN}/status" | jq .
az containerapp logs show --resource-group "${RESOURCE_GROUP}" --name "${ACA_APP_NAME}" --follow
--- END DRY-RUN ---
EOF
    exit 0
fi

# --- LIVE MODE ---
for tool in az jq; do
    command -v "$tool" >/dev/null || fail "Required tool missing from PATH: $tool"
done
if ! $SKIP_BUILD && [[ "$BUILD_METHOD" == "local-docker" ]]; then
    command -v docker >/dev/null || fail "docker is required for --build-method local-docker"
fi

[[ -n "$SPACERACE_API_URL" && "$SPACERACE_API_URL" != *"<MATCH_SERVER>"* ]] || \
    fail "SPACERACE_API_URL must be set to the live match server URL from Discord."
[[ -n "$SECRET_SPACERACE" ]] || fail "SPACERACE_API_TOKEN must be exported in the environment."
if [[ "$FABLE_ENABLED" == "true" && -z "$SECRET_ANTHROPIC" ]]; then
    fail "ANTHROPIC_API_KEY must be exported when FABLE_ENABLED=true."
fi
if [[ "$DURABLE_API_ENABLED" == "true" && -z "$SECRET_DURABLE" ]]; then
    fail "DURABLE_API_TOKEN (or DURABLE_API_KEY) must be exported when DURABLE_API_ENABLED=true."
fi

# Ensure az containerapp extension is available
az extension show --name containerapp --only-show-errors >/dev/null 2>&1 || \
    az extension add --name containerapp --upgrade --yes --only-show-errors >/dev/null

SUBSCRIPTION_ID="$(az account show --query id -o tsv --only-show-errors)"
[[ -n "$SUBSCRIPTION_ID" ]] || fail "Not logged into Azure CLI. Run: az login --tenant <tenant-id>"
log "Authenticated to Azure subscription: ${SUBSCRIPTION_ID}"

# 1. Verify required providers are Registered (Proc2 registers them asynchronously)
REQUIRED_PROVIDERS=(
    "Microsoft.App"
    "Microsoft.ContainerRegistry"
    "Microsoft.Storage"
    "Microsoft.OperationalInsights"
    "Microsoft.ManagedIdentity"
)
unregistered=()
for ns in "${REQUIRED_PROVIDERS[@]}"; do
    state="$(az provider show --namespace "$ns" --subscription "$SUBSCRIPTION_ID" --query registrationState -o tsv --only-show-errors)"
    if [[ "$state" != "Registered" ]]; then
        unregistered+=("${ns}:${state}")
    fi
done
if (( ${#unregistered[@]} > 0 )); then
    fail "Unregistered Azure resource providers: ${unregistered[*]}. Have the trial owner run Proc2 bootstrap-team.sh and wait until Registered."
fi
log "All required Azure resource providers are Registered."

# 2. Verify existing resource group (Proc3: participants cannot create resource groups)
if [[ "$(az group exists --name "$RESOURCE_GROUP" --only-show-errors)" != "true" ]]; then
    fail "Resource group '${RESOURCE_GROUP}' does not exist. Per Proc3, participants cannot create resource groups; have the trial owner run Proc2 bootstrap-team.sh first."
fi
existing_loc="$(az group show --name "$RESOURCE_GROUP" --query location -o tsv --only-show-errors)"
if $LOCATION_EXPLICIT && [[ "$existing_loc" != "$LOCATION" ]]; then
    fail "Resource group '${RESOURCE_GROUP}' exists in '${existing_loc}', which differs from --location '${LOCATION}'."
fi
LOCATION="$existing_loc"
log "Using existing resource group '${RESOURCE_GROUP}' in region '${LOCATION}'."

# 3. Ensure user-assigned managed identity for Entra-based AcrPull (no admin keys)
if ! az identity show --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --only-show-errors >/dev/null 2>&1; then
    log "Creating managed identity '${IDENTITY_NAME}'..."
    az identity create --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --location "$LOCATION" --only-show-errors >/dev/null
else
    log "Managed identity '${IDENTITY_NAME}' already exists."
fi
IDENTITY_ID="$(az identity show --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --query id -o tsv --only-show-errors)"
IDENTITY_PRINCIPAL_ID="$(az identity show --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --query principalId -o tsv --only-show-errors)"

# 4. Ensure ACR exists, AcrPush is assigned ONLY to 'Azure Admin' group, and managed identity has AcrPull
if ! az acr show --resource-group "$RESOURCE_GROUP" --name "$ACR_NAME" --only-show-errors >/dev/null 2>&1; then
    log "Creating Azure Container Registry '${ACR_NAME}'..."
    az acr create --resource-group "$RESOURCE_GROUP" --name "$ACR_NAME" --location "$LOCATION" \
        --sku Basic --admin-enabled false --only-show-errors >/dev/null
else
    log "ACR '${ACR_NAME}' already exists."
fi
ACR_ID="$(az acr show --resource-group "$RESOURCE_GROUP" --name "$ACR_NAME" --query id -o tsv --only-show-errors)"
LOGIN_SERVER="$(az acr show --resource-group "$RESOURCE_GROUP" --name "$ACR_NAME" --query loginServer -o tsv --only-show-errors)"
FULL_IMAGE="${LOGIN_SERVER}/${IMAGE_REPO}:${IMAGE_TAG}"

AZURE_ADMIN_GROUP_ID="$(az ad group show --group "Azure Admin" --query id -o tsv --only-show-errors || true)"
[[ -n "$AZURE_ADMIN_GROUP_ID" ]] || fail "Entra security group 'Azure Admin' not found. Have the trial owner run Proc2 bootstrap-team.sh first."
acr_push_count="$(az role assignment list --scope "$ACR_ID" --assignee-object-id "$AZURE_ADMIN_GROUP_ID" \
    --role AcrPush --query 'length(@)' -o tsv --only-show-errors)"
if [[ "$acr_push_count" == "0" ]]; then
    log "Assigning AcrPush role on '${ACR_NAME}' ONLY to security group 'Azure Admin'..."
    az role assignment create \
        --assignee-object-id "$AZURE_ADMIN_GROUP_ID" \
        --assignee-principal-type Group \
        --role AcrPush \
        --scope "$ACR_ID" \
        --only-show-errors >/dev/null
else
    log "AcrPush role already assigned to 'Azure Admin' on '${ACR_NAME}'."
fi

acr_pull_created=false
acr_pull_count="$(az role assignment list --scope "$ACR_ID" --assignee-object-id "$IDENTITY_PRINCIPAL_ID" \
    --role AcrPull --query 'length(@)' -o tsv --only-show-errors)"
if [[ "$acr_pull_count" == "0" ]]; then
    log "Assigning AcrPull role on '${ACR_NAME}' to managed identity '${IDENTITY_NAME}'..."
    az role assignment create \
        --assignee-object-id "$IDENTITY_PRINCIPAL_ID" \
        --assignee-principal-type ServicePrincipal \
        --role AcrPull \
        --scope "$ACR_ID" \
        --only-show-errors >/dev/null
    acr_pull_created=true
else
    log "AcrPull role already assigned on '${ACR_NAME}'."
fi

# 5. Build and push linux/amd64 image
if ! $SKIP_BUILD; then
    if [[ "$BUILD_METHOD" == "local-docker" ]]; then
        log "Building linux/amd64 image locally: ${FULL_IMAGE}"
        docker build --platform linux/amd64 --tag "$FULL_IMAGE" "$REPO_DIR"
        built_arch="$(docker image inspect "$FULL_IMAGE" --format '{{.Os}}/{{.Architecture}}')"
        [[ "$built_arch" == "linux/amd64" ]] || fail "Expected linux/amd64 image, built '${built_arch}'"
        log "Verified image architecture: ${built_arch}"
        az acr login --name "$ACR_NAME" --only-show-errors
        docker push "$FULL_IMAGE"
    else
        log "Building linux/amd64 image via ACR Tasks: ${FULL_IMAGE}"
        az acr build --platform linux/amd64 --registry "$ACR_NAME" --image "${IMAGE_REPO}:${IMAGE_TAG}" "$REPO_DIR" --only-show-errors
    fi
else
    log "Skipping image build/push (--skip-build)."
fi

# Wait/poll for AcrPull RBAC propagation before az containerapp create
log "Verifying AcrPull RBAC propagation for '${IDENTITY_NAME}'..."
acr_pull_ready=false
for attempt in $(seq 1 12); do
    cnt="$(az role assignment list --scope "$ACR_ID" --assignee-object-id "$IDENTITY_PRINCIPAL_ID" \
        --role AcrPull --query 'length(@)' -o tsv --only-show-errors || echo 0)"
    if [[ "$cnt" != "0" ]]; then
        acr_pull_ready=true
        break
    fi
    log "Waiting for AcrPull role assignment visibility (attempt ${attempt}/12)..."
    sleep 5
done
[[ "$acr_pull_ready" == "true" ]] || fail "AcrPull role assignment for '${IDENTITY_NAME}' did not propagate in time."
if [[ "$acr_pull_created" == "true" ]]; then
    log "AcrPull newly assigned; waiting 15s for Entra RBAC data-plane propagation..."
    sleep 15
fi

# 6. Ensure Storage Account and Azure Files share for persistent SQLite backups (/data)
if ! az storage account show --resource-group "$RESOURCE_GROUP" --name "$STORAGE_ACCOUNT" --only-show-errors >/dev/null 2>&1; then
    log "Creating Storage Account '${STORAGE_ACCOUNT}'..."
    az storage account create \
        --resource-group "$RESOURCE_GROUP" \
        --name "$STORAGE_ACCOUNT" \
        --location "$LOCATION" \
        --sku Standard_LRS \
        --kind StorageV2 \
        --min-tls-version TLS1_2 \
        --allow-blob-public-access false \
        --only-show-errors >/dev/null
else
    log "Storage Account '${STORAGE_ACCOUNT}' already exists."
fi

if ! az storage share-rm show --resource-group "$RESOURCE_GROUP" --storage-account "$STORAGE_ACCOUNT" --name "$FILE_SHARE_NAME" --only-show-errors >/dev/null 2>&1; then
    log "Creating Azure Files share '${FILE_SHARE_NAME}'..."
    az storage share-rm create \
        --resource-group "$RESOURCE_GROUP" \
        --storage-account "$STORAGE_ACCOUNT" \
        --name "$FILE_SHARE_NAME" \
        --quota 10 \
        --only-show-errors >/dev/null
else
    log "Azure Files share '${FILE_SHARE_NAME}' already exists."
fi

# 7. Ensure Container Apps Environment and bind Azure Files storage
if ! az containerapp env show --resource-group "$RESOURCE_GROUP" --name "$ACA_ENV_NAME" --only-show-errors >/dev/null 2>&1; then
    log "Creating Container Apps Environment '${ACA_ENV_NAME}'..."
    az containerapp env create \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_ENV_NAME" \
        --location "$LOCATION" \
        --only-show-errors >/dev/null
else
    log "Container Apps Environment '${ACA_ENV_NAME}' already exists."
fi
ACA_ENV_ID="$(az containerapp env show --resource-group "$RESOURCE_GROUP" --name "$ACA_ENV_NAME" --query id -o tsv --only-show-errors)"

# Retrieve storage key silently into memory solely for env storage registration
storage_key="$(az storage account keys list --resource-group "$RESOURCE_GROUP" --account-name "$STORAGE_ACCOUNT" --query '[0].value' -o tsv --only-show-errors)"
[[ -n "$storage_key" ]] || fail "Unable to retrieve storage key for '${STORAGE_ACCOUNT}'."
log "Registering Azure Files storage '${STORAGE_MOUNT_NAME}' on environment '${ACA_ENV_NAME}'..."
az containerapp env storage set \
    --resource-group "$RESOURCE_GROUP" \
    --name "$ACA_ENV_NAME" \
    --storage-name "$STORAGE_MOUNT_NAME" \
    --azure-file-account-name "$STORAGE_ACCOUNT" \
    --azure-file-account-key "$storage_key" \
    --azure-file-share-name "$FILE_SHARE_NAME" \
    --access-mode ReadWrite \
    --only-show-errors >/dev/null
unset storage_key

# Build dynamic non-empty secret/env lists (no secret values echoed to stdout)
SECRETS_ARGS=("spacerace-api-token=${SECRET_SPACERACE}")
ENV_VARS_ARGS=(
    "SPACERACE_API_URL=${SPACERACE_API_URL}"
    "SPACERACE_API_TOKEN=secretref:spacerace-api-token"
)
SECRETS_JSON='[{"name":"spacerace-api-token","value":$sr_token}]'
ENV_JSON='[
  {"name":"SPACERACE_API_URL","value":$api_url},
  {"name":"SPACERACE_API_TOKEN","secretRef":"spacerace-api-token"}
]'

if [[ -n "$SECRET_ANTHROPIC" ]]; then
    SECRETS_ARGS+=("anthropic-api-key=${SECRET_ANTHROPIC}")
    ENV_VARS_ARGS+=("ANTHROPIC_API_KEY=secretref:anthropic-api-key")
    SECRETS_JSON="$(jq -c --arg v "$SECRET_ANTHROPIC" '. + [{"name":"anthropic-api-key","value":$v}]' <<<"$SECRETS_JSON")"
    ENV_JSON="$(jq -c '. + [{"name":"ANTHROPIC_API_KEY","secretRef":"anthropic-api-key"}]' <<<"$ENV_JSON")"
fi
if [[ -n "$SECRET_DURABLE" ]]; then
    SECRETS_ARGS+=("durable-api-token=${SECRET_DURABLE}")
    ENV_VARS_ARGS+=(
        "DURABLE_API_TOKEN=secretref:durable-api-token"
        "DURABLE_API_KEY=secretref:durable-api-token"
    )
    SECRETS_JSON="$(jq -c --arg v "$SECRET_DURABLE" '. + [{"name":"durable-api-token","value":$v}]' <<<"$SECRETS_JSON")"
    ENV_JSON="$(jq -c '. + [{"name":"DURABLE_API_TOKEN","secretRef":"durable-api-token"},{"name":"DURABLE_API_KEY","secretRef":"durable-api-token"}]' <<<"$ENV_JSON")"
fi
if [[ -n "$SECRET_GATE_PASSWORD" ]]; then
    SECRETS_ARGS+=("spacerace-gate-password=${SECRET_GATE_PASSWORD}")
    ENV_VARS_ARGS+=("SPACERACE_GATE_PASSWORD=secretref:spacerace-gate-password")
    SECRETS_JSON="$(jq -c --arg v "$SECRET_GATE_PASSWORD" '. + [{"name":"spacerace-gate-password","value":$v}]' <<<"$SECRETS_JSON")"
    ENV_JSON="$(jq -c '. + [{"name":"SPACERACE_GATE_PASSWORD","secretRef":"spacerace-gate-password"}]' <<<"$ENV_JSON")"
fi
if [[ -n "$SECRET_TYPESAFE" ]]; then
    SECRETS_ARGS+=("typesafe-api-key=${SECRET_TYPESAFE}")
    ENV_VARS_ARGS+=("TYPESAFE_API_KEY=secretref:typesafe-api-key")
    SECRETS_JSON="$(jq -c --arg v "$SECRET_TYPESAFE" '. + [{"name":"typesafe-api-key","value":$v}]' <<<"$SECRETS_JSON")"
    ENV_JSON="$(jq -c '. + [{"name":"TYPESAFE_API_KEY","secretRef":"typesafe-api-key"}]' <<<"$ENV_JSON")"
fi

ENV_VARS_ARGS+=(
    "DB_PATH=/data/spacerace.sqlite"
    "SPACERACE_DB_PATH=/data/spacerace.sqlite"
    "SPACERACE_LOCAL_DB_PATH=${SPACERACE_LOCAL_DB_PATH}"
    "SPACERACE_BACKUP_DIR=${SPACERACE_BACKUP_DIR}"
    "STATUS_HOST=0.0.0.0"
    "STATUS_PORT=8080"
    "FABLE_ENABLED=${FABLE_ENABLED}"
    "DURABLE_API_ENABLED=${DURABLE_API_ENABLED}"
    "DURABLE_PROXY_URL=${DURABLE_PROXY_URL}"
    "FAST_ADVISOR_PROVIDER=${FAST_ADVISOR_PROVIDER}"
    "STRATEGIST_MODEL=${STRATEGIST_MODEL}"
    "STRATEGIST_FALLBACK_MODEL=${STRATEGIST_FALLBACK_MODEL}"
    "FABLE_SPEED=${FABLE_SPEED}"
    "FABLE_MAX_TOKENS=${FABLE_MAX_TOKENS}"
)
ENV_JSON="$(jq -c \
    --arg local_db "$SPACERACE_LOCAL_DB_PATH" \
    --arg backup_dir "$SPACERACE_BACKUP_DIR" \
    --arg fable_enabled "$FABLE_ENABLED" \
    --arg durable_enabled "$DURABLE_API_ENABLED" \
    --arg durable_proxy "$DURABLE_PROXY_URL" \
    --arg fast_prov "$FAST_ADVISOR_PROVIDER" \
    --arg strat_model "$STRATEGIST_MODEL" \
    --arg strat_fb "$STRATEGIST_FALLBACK_MODEL" \
    --arg fable_speed "$FABLE_SPEED" \
    --arg fable_max_tok "$FABLE_MAX_TOKENS" \
    '. + [
      {"name":"DB_PATH","value":"/data/spacerace.sqlite"},
      {"name":"SPACERACE_DB_PATH","value":"/data/spacerace.sqlite"},
      {"name":"SPACERACE_LOCAL_DB_PATH","value":$local_db},
      {"name":"SPACERACE_BACKUP_DIR","value":$backup_dir},
      {"name":"STATUS_HOST","value":"0.0.0.0"},
      {"name":"STATUS_PORT","value":"8080"},
      {"name":"FABLE_ENABLED","value":$fable_enabled},
      {"name":"DURABLE_API_ENABLED","value":$durable_enabled},
      {"name":"DURABLE_PROXY_URL","value":$durable_proxy},
      {"name":"FAST_ADVISOR_PROVIDER","value":$fast_prov},
      {"name":"STRATEGIST_MODEL","value":$strat_model},
      {"name":"STRATEGIST_FALLBACK_MODEL","value":$strat_fb},
      {"name":"FABLE_SPEED","value":$fable_speed},
      {"name":"FABLE_MAX_TOKENS","value":$fable_max_tok}
    ]' <<<"$ENV_JSON")"

# Resolve jq variables inside SECRETS_JSON and initial ENV_JSON
SECRETS_JSON="$(jq -c --arg sr_token "$SECRET_SPACERACE" '
  map(if .name == "spacerace-api-token" then .value = $sr_token else . end)
' <<<"$SECRETS_JSON")"
# Re-materialize clean secrets + env arrays cleanly in one jq invocation below

# 8. Create or update Container App (Revision 1 mounts /data with uid=10001,gid=10001,file_mode=0777,dir_mode=0777)
if ! az containerapp show --resource-group "$RESOURCE_GROUP" --name "$ACA_APP_NAME" --only-show-errors >/dev/null 2>&1; then
    log "Creating Container App '${ACA_APP_NAME}' Revision 1 with /data Azure Files mount..."
    TMP_CREATE_FILE="$(mktemp "${TMPDIR:-/tmp}/aca_create_rev1.XXXXXX.json")"
    chmod 600 "$TMP_CREATE_FILE"
    jq -n \
        --arg env_id "$ACA_ENV_ID" \
        --arg app_name "$ACA_APP_NAME" \
        --arg image "$FULL_IMAGE" \
        --arg identity_id "$IDENTITY_ID" \
        --arg login_server "$LOGIN_SERVER" \
        --arg mount_name "$STORAGE_MOUNT_NAME" \
        --arg mount_opts "$MOUNT_OPTIONS" \
        --arg cpu "$CPU" \
        --arg memory "$MEMORY" \
        --arg sr_token "$SECRET_SPACERACE" \
        --arg api_url "$SPACERACE_API_URL" \
        --argjson secrets_raw "$SECRETS_JSON" \
        --argjson env_raw "$ENV_JSON" \
        '{
          identity: {
            type: "UserAssigned",
            userAssignedIdentities: { ($identity_id): {} }
          },
          properties: {
            managedEnvironmentId: $env_id,
            configuration: {
              ingress: {
                external: true,
                targetPort: 8080,
                transport: "auto"
              },
              registries: [
                {
                  server: $login_server,
                  identity: $identity_id
                }
              ],
              secrets: (
                $secrets_raw
                | map(if .name == "spacerace-api-token" then .value = $sr_token else . end)
              )
            },
            template: {
              scale: {
                minReplicas: 1,
                maxReplicas: 1
              },
              volumes: [
                {
                  name: $mount_name,
                  storageType: "AzureFile",
                  storageName: $mount_name,
                  mountOptions: $mount_opts
                }
              ],
              containers: [
                {
                  name: $app_name,
                  image: $image,
                  resources: {
                    cpu: ($cpu | tonumber),
                    memory: $memory
                  },
                  env: (
                    $env_raw
                    | map(if .name == "SPACERACE_API_URL" then .value = $api_url else . end)
                  ),
                  volumeMounts: [
                    {
                      volumeName: $mount_name,
                      mountPath: "/data"
                    }
                  ]
                }
              ]
            }
          }
        }' > "$TMP_CREATE_FILE"
    az containerapp create \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_APP_NAME" \
        --environment "$ACA_ENV_NAME" \
        --yaml "$TMP_CREATE_FILE" \
        --only-show-errors >/dev/null
    rm -f -- "$TMP_CREATE_FILE"
    TMP_CREATE_FILE=""
else
    log "Updating secrets and deployment for existing Container App '${ACA_APP_NAME}'..."
    az containerapp secret set \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_APP_NAME" \
        --secrets "${SECRETS_ARGS[@]}" \
        --only-show-errors >/dev/null
    az containerapp update \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_APP_NAME" \
        --image "$FULL_IMAGE" \
        --min-replicas 1 \
        --max-replicas 1 \
        --cpu "$CPU" \
        --memory "$MEMORY" \
        --set-env-vars "${ENV_VARS_ARGS[@]}" \
        --only-show-errors >/dev/null

    log "Ensuring persistent Azure Files volume mount at /data (${MOUNT_OPTIONS})..."
    TMP_PATCH_FILE="$(mktemp "${TMPDIR:-/tmp}/aca_volume_patch.XXXXXX.json")"
    chmod 600 "$TMP_PATCH_FILE"
    az containerapp show --resource-group "$RESOURCE_GROUP" --name "$ACA_APP_NAME" -o json --only-show-errors | \
        jq --arg mount_name "$STORAGE_MOUNT_NAME" --arg mount_opts "$MOUNT_OPTIONS" '
            {
              properties: {
                template: (
                  .properties.template
                  | .scale.minReplicas = 1
                  | .scale.maxReplicas = 1
                  | .volumes = (
                      ((.volumes // []) | map(select(.name != $mount_name)))
                      + [{
                          name: $mount_name,
                          storageType: "AzureFile",
                          storageName: $mount_name,
                          mountOptions: $mount_opts
                        }]
                    )
                  | .containers[0].volumeMounts = (
                      ((.containers[0].volumeMounts // []) | map(select(.mountPath != "/data")))
                      + [{
                          volumeName: $mount_name,
                          mountPath: "/data"
                        }]
                    )
                )
              }
            }
        ' > "$TMP_PATCH_FILE"
    az containerapp update \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_APP_NAME" \
        --yaml "$TMP_PATCH_FILE" \
        --only-show-errors >/dev/null
    rm -f -- "$TMP_PATCH_FILE"
    TMP_PATCH_FILE=""
fi

FQDN="$(az containerapp show --resource-group "$RESOURCE_GROUP" --name "$ACA_APP_NAME" --query properties.configuration.ingress.fqdn -o tsv --only-show-errors)"
log "Deployment complete!"
log "Health check: curl -fsSL \"https://${FQDN}/health\" | jq ."
log "Judge status: curl -fsSL \"https://${FQDN}/status\" | jq ."
log "Live logs:    az containerapp logs show --resource-group \"${RESOURCE_GROUP}\" --name \"${ACA_APP_NAME}\" --follow"
