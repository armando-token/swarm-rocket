#!/usr/bin/env bash
# Idempotent Azure Container Apps deployment script for swarm-rocket Space Race daemon.
# Aligned with rjygraham/Systems-of-Intelligence (Proc2/Proc3: hack-rg, local linux/amd64
# Docker build/push to ACR, Entra Managed Identity AcrPull, zero keys in git/logs) and
# the Space Race Azure Container Apps cookbook (single persistent replica + Azure Files /data).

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

TMP_PATCH_FILE=""
cleanup() {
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
Container Apps inside hack-rg with an Azure Files persistent volume at /data.

Options:
  --dry-run                   Print planned commands (with all secrets redacted) without executing
  --resource-group <name>     Azure resource group (default: hack-rg)
  --location <region>         Azure region when creating resources (default: westus3 or hack-rg region)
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

Environment Variables (required in live mode; NEVER committed to git or echoed):
  SPACERACE_API_URL           Match server base URL from Discord (e.g. https://match.durableintel.com)
  SPACERACE_API_TOKEN         Space Race company bearer token (sr-...)
  ANTHROPIC_API_KEY           Anthropic API key for Claude Fable 5.2
  DURABLE_API_TOKEN           Durable Intelligence API token (falls back to DURABLE_API_KEY if set)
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

if $DRY_RUN; then
    EFFECTIVE_API_URL="${SPACERACE_API_URL:-https://<MATCH_SERVER>}"
    LOGIN_SERVER="${ACR_NAME}.azurecr.io"
    FULL_IMAGE="${LOGIN_SERVER}/${IMAGE_REPO}:${IMAGE_TAG}"
    IDENTITY_ID="/subscriptions/<SUBSCRIPTION_ID>/resourceGroups/${RESOURCE_GROUP}/providers/Microsoft.ManagedIdentity/userAssignedIdentities/${IDENTITY_NAME}"

    log "DRY-RUN mode enabled (no Azure/Docker mutations will be executed; all secrets redacted)."
    log "Target: rg=${RESOURCE_GROUP} location=${LOCATION} acr=${ACR_NAME} storage=${STORAGE_ACCOUNT}/${FILE_SHARE_NAME} env=${ACA_ENV_NAME} app=${ACA_APP_NAME}"
    log "Image:  ${FULL_IMAGE} (platform=linux/amd64, build_method=${BUILD_METHOD}, skip_build=${SKIP_BUILD})"
    log "Secrets configured (presence only): SPACERACE_API_TOKEN=$([[ -n "$SECRET_SPACERACE" ]] && echo set || echo unset), ANTHROPIC_API_KEY=$([[ -n "$SECRET_ANTHROPIC" ]] && echo set || echo unset), DURABLE_API_TOKEN=$([[ -n "$SECRET_DURABLE" ]] && echo set || echo unset)"

    cat <<EOF
--- PLANNED COMMANDS (DRY-RUN) ---
# 1. Verify required Azure subscription resource providers (registered via Proc2 bootstrap-team.sh)
az provider show --namespace Microsoft.App --query registrationState -o tsv
az provider show --namespace Microsoft.ContainerRegistry --query registrationState -o tsv
az provider show --namespace Microsoft.Storage --query registrationState -o tsv
az provider show --namespace Microsoft.OperationalInsights --query registrationState -o tsv
az provider show --namespace Microsoft.ManagedIdentity --query registrationState -o tsv

# 2. Verify/create resource group '${RESOURCE_GROUP}' (Proc2/Proc3 single-region rule)
az group show --name "${RESOURCE_GROUP}" || az group create --name "${RESOURCE_GROUP}" --location "${LOCATION}"

# 3. Ensure user-assigned managed identity & ACR (no admin keys) + AcrPull RBAC
az identity create --resource-group "${RESOURCE_GROUP}" --name "${IDENTITY_NAME}" --location "${LOCATION}"
az acr create --resource-group "${RESOURCE_GROUP}" --name "${ACR_NAME}" --location "${LOCATION}" --sku Basic --admin-enabled false
az role assignment create --assignee-object-id "<IDENTITY_PRINCIPAL_ID>" --assignee-principal-type ServicePrincipal --role AcrPull --scope "<ACR_RESOURCE_ID>"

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

# 5. Ensure Storage Account & Azure Files share for persistent SQLite WAL (/data)
az storage account create --resource-group "${RESOURCE_GROUP}" --name "${STORAGE_ACCOUNT}" --location "${LOCATION}" --sku Standard_LRS --kind StorageV2 --min-tls-version TLS1_2 --allow-blob-public-access false
az storage share-rm create --resource-group "${RESOURCE_GROUP}" --storage-account "${STORAGE_ACCOUNT}" --name "${FILE_SHARE_NAME}" --quota 10

# 6. Ensure Container Apps Environment & mount Azure Files storage (storage key redacted)
az containerapp env create --resource-group "${RESOURCE_GROUP}" --name "${ACA_ENV_NAME}" --location "${LOCATION}"
az containerapp env storage set --resource-group "${RESOURCE_GROUP}" --name "${ACA_ENV_NAME}" --storage-name "${STORAGE_MOUNT_NAME}" --azure-file-account-name "${STORAGE_ACCOUNT}" --azure-file-account-key "<REDACTED>" --azure-file-share-name "${FILE_SHARE_NAME}" --access-mode ReadWrite

# 7. Create/update Container App with single persistent replica (--min-replicas 1 --max-replicas 1) & Container App secrets
az containerapp create \\
  --resource-group "${RESOURCE_GROUP}" \\
  --name "${ACA_APP_NAME}" \\
  --environment "${ACA_ENV_NAME}" \\
  --image "${FULL_IMAGE}" \\
  --user-assigned "${IDENTITY_ID}" \\
  --registry-server "${LOGIN_SERVER}" \\
  --registry-identity "${IDENTITY_ID}" \\
  --min-replicas 1 \\
  --max-replicas 1 \\
  --cpu "${CPU}" \\
  --memory "${MEMORY}" \\
  --ingress external \\
  --target-port 8080 \\
  --secrets \\
    spacerace-api-token="<REDACTED>" \\
    anthropic-api-key="<REDACTED>" \\
    durable-api-token="<REDACTED>" \\
  --env-vars \\
    SPACERACE_API_URL="${EFFECTIVE_API_URL}" \\
    SPACERACE_API_TOKEN=secretref:spacerace-api-token \\
    ANTHROPIC_API_KEY=secretref:anthropic-api-key \\
    DURABLE_API_TOKEN=secretref:durable-api-token \\
    DURABLE_API_KEY=secretref:durable-api-token \\
    DB_PATH=/data/spacerace.sqlite \\
    SPACERACE_DB_PATH=/data/spacerace.sqlite \\
    STATUS_HOST=0.0.0.0 \\
    STATUS_PORT=8080 \\
    FABLE_ENABLED="${FABLE_ENABLED}" \\
    DURABLE_API_ENABLED="${DURABLE_API_ENABLED}"

# 8. Attach Azure Files volume '${STORAGE_MOUNT_NAME}' (mountOptions: nobrl,cache=none) -> /data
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
[[ -n "$SECRET_ANTHROPIC" ]] || fail "ANTHROPIC_API_KEY must be exported in the environment."
[[ -n "$SECRET_DURABLE" ]] || fail "DURABLE_API_TOKEN (or DURABLE_API_KEY) must be exported in the environment."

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

# 2. Verify/create resource group (prefer existing hack-rg location for single-region consistency)
if [[ "$(az group exists --name "$RESOURCE_GROUP" --only-show-errors)" == "true" ]]; then
    existing_loc="$(az group show --name "$RESOURCE_GROUP" --query location -o tsv --only-show-errors)"
    if $LOCATION_EXPLICIT && [[ "$existing_loc" != "$LOCATION" ]]; then
        fail "Resource group '${RESOURCE_GROUP}' already exists in '${existing_loc}', which differs from --location '${LOCATION}'."
    fi
    LOCATION="$existing_loc"
    log "Using existing resource group '${RESOURCE_GROUP}' in region '${LOCATION}'."
else
    log "Creating resource group '${RESOURCE_GROUP}' in region '${LOCATION}'..."
    az group create --name "$RESOURCE_GROUP" --location "$LOCATION" --only-show-errors >/dev/null
fi

# 3. Ensure user-assigned managed identity for Entra-based AcrPull (no admin keys)
if ! az identity show --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --only-show-errors >/dev/null 2>&1; then
    log "Creating managed identity '${IDENTITY_NAME}'..."
    az identity create --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --location "$LOCATION" --only-show-errors >/dev/null
else
    log "Managed identity '${IDENTITY_NAME}' already exists."
fi
IDENTITY_ID="$(az identity show --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --query id -o tsv --only-show-errors)"
IDENTITY_PRINCIPAL_ID="$(az identity show --resource-group "$RESOURCE_GROUP" --name "$IDENTITY_NAME" --query principalId -o tsv --only-show-errors)"

# 4. Ensure ACR exists and managed identity has AcrPull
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

# 6. Ensure Storage Account and Azure Files share for persistent SQLite WAL (/data)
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

# 8. Create or update Container App (strictly 1 persistent replica: --min-replicas 1 --max-replicas 1)
if ! az containerapp show --resource-group "$RESOURCE_GROUP" --name "$ACA_APP_NAME" --only-show-errors >/dev/null 2>&1; then
    log "Creating Container App '${ACA_APP_NAME}' (single persistent replica)..."
    az containerapp create \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_APP_NAME" \
        --environment "$ACA_ENV_NAME" \
        --image "$FULL_IMAGE" \
        --user-assigned "$IDENTITY_ID" \
        --registry-server "$LOGIN_SERVER" \
        --registry-identity "$IDENTITY_ID" \
        --min-replicas 1 \
        --max-replicas 1 \
        --cpu "$CPU" \
        --memory "$MEMORY" \
        --ingress external \
        --target-port 8080 \
        --secrets \
            "spacerace-api-token=${SECRET_SPACERACE}" \
            "anthropic-api-key=${SECRET_ANTHROPIC}" \
            "durable-api-token=${SECRET_DURABLE}" \
        --env-vars \
            "SPACERACE_API_URL=${SPACERACE_API_URL}" \
            "SPACERACE_API_TOKEN=secretref:spacerace-api-token" \
            "ANTHROPIC_API_KEY=secretref:anthropic-api-key" \
            "DURABLE_API_TOKEN=secretref:durable-api-token" \
            "DURABLE_API_KEY=secretref:durable-api-token" \
            "DB_PATH=/data/spacerace.sqlite" \
            "SPACERACE_DB_PATH=/data/spacerace.sqlite" \
            "STATUS_HOST=0.0.0.0" \
            "STATUS_PORT=8080" \
            "FABLE_ENABLED=${FABLE_ENABLED}" \
            "DURABLE_API_ENABLED=${DURABLE_API_ENABLED}" \
        --only-show-errors >/dev/null
else
    log "Updating secrets and deployment for existing Container App '${ACA_APP_NAME}'..."
    az containerapp secret set \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_APP_NAME" \
        --secrets \
            "spacerace-api-token=${SECRET_SPACERACE}" \
            "anthropic-api-key=${SECRET_ANTHROPIC}" \
            "durable-api-token=${SECRET_DURABLE}" \
        --only-show-errors >/dev/null
    az containerapp update \
        --resource-group "$RESOURCE_GROUP" \
        --name "$ACA_APP_NAME" \
        --image "$FULL_IMAGE" \
        --min-replicas 1 \
        --max-replicas 1 \
        --cpu "$CPU" \
        --memory "$MEMORY" \
        --set-env-vars \
            "SPACERACE_API_URL=${SPACERACE_API_URL}" \
            "SPACERACE_API_TOKEN=secretref:spacerace-api-token" \
            "ANTHROPIC_API_KEY=secretref:anthropic-api-key" \
            "DURABLE_API_TOKEN=secretref:durable-api-token" \
            "DURABLE_API_KEY=secretref:durable-api-token" \
            "DB_PATH=/data/spacerace.sqlite" \
            "SPACERACE_DB_PATH=/data/spacerace.sqlite" \
            "STATUS_HOST=0.0.0.0" \
            "STATUS_PORT=8080" \
            "FABLE_ENABLED=${FABLE_ENABLED}" \
            "DURABLE_API_ENABLED=${DURABLE_API_ENABLED}" \
        --only-show-errors >/dev/null
fi

# 9. Idempotently attach persistent Azure Files volume at /data for SQLite WAL
log "Ensuring persistent Azure Files volume mount at /data..."
TMP_PATCH_FILE="$(mktemp "${TMPDIR:-/tmp}/aca_volume_patch.XXXXXX.json")"
chmod 600 "$TMP_PATCH_FILE"
az containerapp show --resource-group "$RESOURCE_GROUP" --name "$ACA_APP_NAME" -o json --only-show-errors | \
    jq --arg mount_name "$STORAGE_MOUNT_NAME" '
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
                      mountOptions: "nobrl,cache=none"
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

FQDN="$(az containerapp show --resource-group "$RESOURCE_GROUP" --name "$ACA_APP_NAME" --query properties.configuration.ingress.fqdn -o tsv --only-show-errors)"
log "Deployment complete!"
log "Health check: curl -fsSL \"https://${FQDN}/health\" | jq ."
log "Judge status: curl -fsSL \"https://${FQDN}/status\" | jq ."
log "Live logs:    az containerapp logs show --resource-group \"${RESOURCE_GROUP}\" --name \"${ACA_APP_NAME}\" --follow"
