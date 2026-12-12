#!/usr/bin/env bash
# Kickoff doc & schema synchronization script for Space Race match day.
# Downloads /sdk/quickstart.sh, /SKILL.md, /docs/*, /v1/openapi.json, /v1/schema,
# and /v1/catalog into ./spacerace-docs/ using SPACERACE_API_TOKEN without ever
# echoing tokens to stdout, stderr, or process command lines.

set +x
set -euo pipefail
umask 077

BASE_URL="${SPACERACE_API_URL:-}"
OUT_DIR="./spacerace-docs"
DRY_RUN=false
ALLOW_UNAUTHENTICATED=false
INCLUDE_SDK_HELPERS=false

CURL_CFG_FILE=""
cleanup() {
    if [[ -n "$CURL_CFG_FILE" && -f "$CURL_CFG_FILE" ]]; then
        rm -f -- "$CURL_CFG_FILE"
    fi
}
trap cleanup EXIT

usage() {
    cat <<'EOF'
Usage: bash scripts/sync_spacerace_docs.sh [OPTIONS]

Synchronizes Space Race match-server specifications, OpenAPI/JSON schemas,
catalog, and quickstart helper into ./spacerace-docs/ for offline tooling
and Claude Code reference.

Options:
  --url <base_url>          Match server base URL (default: $SPACERACE_API_URL)
  --out-dir <dir>           Output directory (default: ./spacerace-docs)
  --dry-run                 Print planned downloads (auth redacted) without writing files
  --include-sdk             Also fetch optional Python SDK helpers (/sdk/*.py)
  --allow-unauthenticated   Allow live sync when SPACERACE_API_TOKEN is unset
  -h, --help                Show this help text

Environment Variables:
  SPACERACE_API_URL         Match server URL dropped in Discord at kickoff
  SPACERACE_API_TOKEN       Team bearer token (sr-...), passed via mode-600 curl config (never echoed)
EOF
}

fail() {
    echo "ERROR: $*" >&2
    exit 1
}

log() {
    echo "[sync_spacerace_docs] $*"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --url)
            [[ $# -ge 2 ]] || fail "--url requires a value"
            BASE_URL="$2"
            shift 2
            ;;
        --out-dir)
            [[ $# -ge 2 ]] || fail "--out-dir requires a value"
            OUT_DIR="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --include-sdk)
            INCLUDE_SDK_HELPERS=true
            shift
            ;;
        --allow-unauthenticated)
            ALLOW_UNAUTHENTICATED=true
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

# Strip trailing slash safely
if [[ -z "$BASE_URL" ]]; then
    if $DRY_RUN; then
        BASE_URL="https://<MATCH_SERVER>"
    else
        fail "Set SPACERACE_API_URL or pass --url https://<match-server>."
    fi
fi
BASE_URL="${BASE_URL%/}"

TOKEN="${SPACERACE_API_TOKEN:-}"

# Ordered mapping of endpoint path -> relative filename -> mode (required|optional) -> format (text|json)
ARTIFACTS=(
    "/sdk/quickstart.sh|quickstart.sh|optional|text"
    "/SKILL.md|SKILL.md|required|text"
    "/docs/protocol|PROTOCOL_ICD.md|required|text"
    "/docs/actions|ACTIONS_REF.md|required|text"
    "/docs/physics|PHYSICS_SPEC.md|required|text"
    "/docs/flight-vm|FLIGHT_VM_SPEC.md|required|text"
    "/v1/openapi.json|openapi.json|required|json"
    "/v1/schema|schema.json|required|json"
    "/v1/catalog|catalog.json|required|json"
)

if $INCLUDE_SDK_HELPERS; then
    ARTIFACTS+=(
        "/sdk/spacerace_client.py|sdk/spacerace_client.py|optional|text"
        "/sdk/spacerace_stream_demo.py|sdk/spacerace_stream_demo.py|optional|text"
        "/sdk/mcp_server.py|sdk/mcp_server.py|optional|text"
    )
fi

if $DRY_RUN; then
    auth_mode="unauthenticated"
    if [[ -n "$TOKEN" ]]; then
        auth_mode="Authorization: Bearer <REDACTED> (via mode-600 curl config)"
    fi
    log "DRY-RUN mode enabled (no network calls or filesystem writes)."
    log "Base URL:   ${BASE_URL}"
    log "Output dir: ${OUT_DIR}"
    log "Auth mode:  ${auth_mode}"
    for entry in "${ARTIFACTS[@]}"; do
        IFS='|' read -r rel_path out_rel req_kind fmt <<< "$entry"
        printf '  GET %s%s -> %s/%s (%s, %s)\n' "$BASE_URL" "$rel_path" "$OUT_DIR" "$out_rel" "$req_kind" "$fmt"
    done
    log "Would write checksum manifest: ${OUT_DIR}/SYNC_MANIFEST.sha256"
    exit 0
fi

# --- LIVE MODE ---
command -v curl >/dev/null || fail "curl is required."
[[ "$BASE_URL" =~ ^https?:// ]] || fail "Base URL must start with http:// or https:// (got: $BASE_URL)"
[[ "$BASE_URL" != *"<MATCH_SERVER>"* ]] || fail "Replace <MATCH_SERVER> with the real match server URL from Discord."

if [[ -z "$TOKEN" && "$ALLOW_UNAUTHENTICATED" != "true" ]]; then
    fail "SPACERACE_API_TOKEN is unset. Export SPACERACE_API_TOKEN or pass --allow-unauthenticated."
fi

# Write Authorization header into a private temp curl config so the token never appears in argv/ps/logs
CURL_CFG_FILE="$(mktemp "${TMPDIR:-/tmp}/spacerace_curl.XXXXXX")"
chmod 600 "$CURL_CFG_FILE"
{
    echo 'compressed'
    echo 'fail'
    echo 'silent'
    echo 'show-error'
    echo 'location'
    echo 'connect-timeout = 10'
    echo 'max-time = 30'
    echo 'retry = 2'
    echo 'header = "X-Spacerace-Source: custom"'
    if [[ -n "$TOKEN" ]]; then
        # Escape backslashes and double quotes for curl config syntax without echoing token
        escaped_token="${TOKEN//\\/\\\\}"
        escaped_token="${escaped_token//\"/\\\"}"
        printf 'header = "Authorization: Bearer %s"\n' "$escaped_token"
        unset escaped_token
    fi
} > "$CURL_CFG_FILE"

mkdir -p -- "$OUT_DIR"

validate_json_file() {
    local target="$1"
    if command -v jq >/dev/null 2>&1; then
        jq empty "$target" >/dev/null
    elif command -v python3 >/dev/null 2>&1; then
        python3 -m json.tool "$target" >/dev/null
    fi
}

synced_files=()
failures=0

for entry in "${ARTIFACTS[@]}"; do
    IFS='|' read -r rel_path out_rel req_kind fmt <<< "$entry"
    url="${BASE_URL}${rel_path}"
    dest="${OUT_DIR}/${out_rel}"
    dest_dir="$(dirname -- "$dest")"
    mkdir -p -- "$dest_dir"
    tmp_dest="${dest}.tmp.$$"

    if curl --config "$CURL_CFG_FILE" --output "$tmp_dest" -- "$url"; then
        if [[ ! -s "$tmp_dest" ]]; then
            rm -f -- "$tmp_dest"
            if [[ "$req_kind" == "required" ]]; then
                echo "ERROR: Empty response from ${url}" >&2
                failures=$((failures + 1))
            else
                log "Skipped optional empty endpoint: ${rel_path}"
            fi
            continue
        fi
        if [[ "$fmt" == "json" ]]; then
            if ! validate_json_file "$tmp_dest"; then
                rm -f -- "$tmp_dest"
                if [[ "$req_kind" == "required" ]]; then
                    echo "ERROR: Invalid JSON payload from ${url}" >&2
                    failures=$((failures + 1))
                else
                    log "Skipped optional invalid JSON endpoint: ${rel_path}"
                fi
                continue
            fi
        fi
        mv -- "$tmp_dest" "$dest"
        synced_files+=("$out_rel")
        log "Synced ${rel_path} -> ${dest}"
    else
        rm -f -- "$tmp_dest"
        if [[ "$req_kind" == "required" ]]; then
            echo "ERROR: Failed to fetch required artifact: ${url}" >&2
            failures=$((failures + 1))
        else
            log "Optional endpoint unavailable (skipped): ${rel_path}"
        fi
    fi
done

if (( failures > 0 )); then
    fail "Doc sync finished with ${failures} required artifact failure(s)."
fi

if (( ${#synced_files[@]} > 0 )) && command -v sha256sum >/dev/null 2>&1; then
    (
        cd -- "$OUT_DIR"
        sha256sum "${synced_files[@]}" > "SYNC_MANIFEST.sha256"
    )
    log "Wrote checksum manifest: ${OUT_DIR}/SYNC_MANIFEST.sha256 (${#synced_files[@]} files)."
fi

log "Sync complete. Keep tokens out of git and point Claude Code at ${OUT_DIR}/."
