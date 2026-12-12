"""Infrastructure, containerization, MCP template, doc-sync, and runbook verification tests.

100% offline: validates Dockerfile structure/entrypoint, .dockerignore hygiene,
bash syntax (`bash -n`) and `--dry-run` smoke execution (with secret redaction)
for scripts/deploy_azure_aca.sh and scripts/sync_spacerace_docs.sh, JSON schema
for configs/mcp.template.json, completeness of docs/SPACERACE_KICKOFF_RUNBOOK.md,
and zero leaked secrets across all infrastructure files.
"""

from __future__ import annotations

import http.server
import json
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Dict, List

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = REPO_ROOT / "Dockerfile"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy_azure_aca.sh"
SYNC_SCRIPT = REPO_ROOT / "scripts" / "sync_spacerace_docs.sh"
MCP_TEMPLATE = REPO_ROOT / "configs" / "mcp.template.json"
RUNBOOK = REPO_ROOT / "docs" / "SPACERACE_KICKOFF_RUNBOOK.md"
GITIGNORE = REPO_ROOT / ".gitignore"
DEVCONTAINER = REPO_ROOT / ".devcontainer" / "devcontainer.json"
VSCODE_MCP = REPO_ROOT / ".vscode" / "mcp.json"

OWNED_INFRA_FILES = [
    DOCKERFILE,
    DOCKERIGNORE,
    DEPLOY_SCRIPT,
    SYNC_SCRIPT,
    MCP_TEMPLATE,
    RUNBOOK,
    GITIGNORE,
    DEVCONTAINER,
]

BLACKLISTED_PACKAGES = [
    "nenya",
    "typesafe-ai",
    "agent-framework",
    "highspy==1.16.0",
    "ortools==10.0.0rc1",
]

SECRET_PATTERNS = [
    ("anthropic_live_key", re.compile(r"sk-ant-(?:api\d{2}-)?[A-Za-z0-9_\-]{20,}")),
    ("spacerace_live_token", re.compile(r"\bsr-[0-9a-f]{12,}\b", re.IGNORECASE)),
    ("openai_like_key", re.compile(r"\bsk-[A-Za-z0-9]{24,}\b")),
    ("azure_conn_string", re.compile(r"AccountKey=[A-Za-z0-9+/=]{20,}")),
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
]


def test_dockerfile_structure_and_entrypoint() -> None:
    assert DOCKERFILE.is_file(), "Dockerfile must exist at repo root"
    text = DOCKERFILE.read_text(encoding="utf-8")

    # Base image, pinned uv tag & frozen uv build
    assert re.search(r"(?m)^FROM\s+python:3\.12-slim\b", text), "Must use python:3.12-slim base"
    assert "ghcr.io/astral-sh/uv:0.13.13" in text, "Dockerfile must pin uv:0.13.13 explicitly"
    assert "uv sync --frozen --no-dev" in text, "Must perform frozen no-dev uv sync"
    assert "SPACERACE_LOCAL_DB_PATH=/tmp/spacerace.sqlite" in text
    assert "SPACERACE_BACKUP_DIR=/data/backups" in text

    # Non-root runtime user
    user_matches = re.findall(r"(?m)^USER\s+(\S+)", text)
    assert user_matches, "Dockerfile must switch to a non-root USER"
    final_user = user_matches[-1]
    assert final_user not in {"root", "0", "0:0"}, f"Final USER must be non-root, got {final_user}"

    # Persistent /data volume for SQLite WAL & exposed port 8080
    assert re.search(r'(?m)^VOLUME\s+\["/data"\]', text), 'Must declare VOLUME ["/data"]'
    assert re.search(r"(?m)^EXPOSE\s+8080\b", text), "Must EXPOSE 8080"

    # HEALTHCHECK against local /health endpoint
    hc_match = re.search(r"(?ms)^HEALTHCHECK\b.*?(?:\n(?!\s)|$)", text)
    assert hc_match is not None, "Must declare HEALTHCHECK"
    assert "http://127.0.0.1:8080/health" in text, "HEALTHCHECK must probe http://127.0.0.1:8080/health"

    # Exact CMD entrypoint
    expected_cmd = 'CMD ["uv", "run", "--frozen", "--no-dev", "python", "-m", "swarm_rocket.spacerace.daemon"]'
    assert expected_cmd in text, f"Dockerfile must include exact CMD: {expected_cmd}"

    # Must not install blacklisted packages
    for pkg in BLACKLISTED_PACKAGES:
        assert pkg not in text, f"Blacklisted package {pkg!r} must not appear in Dockerfile"


def test_dockerignore_hygiene() -> None:
    assert DOCKERIGNORE.is_file(), ".dockerignore must exist at repo root"
    lines = [
        line.strip()
        for line in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    for required_exclude in [".git", ".env", ".env.*", ".venv", "runs/", "*.sqlite*", "*.key", ".mcp.json", "spacerace-docs/"]:
        assert required_exclude in lines, f".dockerignore should exclude {required_exclude!r}"

    # Must NOT exclude build inputs required by hatchling / uv sync
    for required_keep in ["pyproject.toml", "uv.lock", "README.md", "src", "src/"]:
        assert required_keep not in lines, f".dockerignore must NOT exclude {required_keep!r}"


@pytest.mark.parametrize("script_path", [DEPLOY_SCRIPT, SYNC_SCRIPT])
def test_shell_scripts_syntax_and_hardening(script_path: Path) -> None:
    assert script_path.is_file(), f"Missing script: {script_path}"
    assert os.access(script_path, os.X_OK), f"Script must be executable: {script_path}"

    text = script_path.read_text(encoding="utf-8")
    first_line = text.splitlines()[0]
    assert first_line == "#!/usr/bin/env bash", f"Expected #!/usr/bin/env bash shebang in {script_path}"
    assert "set -euo pipefail" in text, f"Script {script_path} must enable set -euo pipefail"
    assert "set +x" in text, f"Script {script_path} must disable xtrace (set +x) to avoid leaking secrets"

    proc = subprocess.run(
        ["bash", "-n", str(script_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"bash -n failed for {script_path}: {proc.stderr}"

    help_proc = subprocess.run(
        ["bash", str(script_path), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_proc.returncode == 0, f"--help failed for {script_path}: {help_proc.stderr}"
    assert "--dry-run" in help_proc.stdout


def test_deploy_azure_aca_dry_run_and_secret_redaction() -> None:
    canary_sr = "sr-canary-token-998877665544"
    canary_ant = "sk-ant-canary-key-998877665544"
    canary_dur = "dur-canary-token-998877665544"

    env = os.environ.copy()
    env.update(
        {
            "SPACERACE_API_URL": "https://match.example.invalid",
            "SPACERACE_API_TOKEN": canary_sr,
            "ANTHROPIC_API_KEY": canary_ant,
            "DURABLE_API_TOKEN": canary_dur,
        }
    )

    proc = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT), "--dry-run", "--tag", "v2"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"deploy_azure_aca.sh --dry-run failed: {proc.stderr}"
    combined = proc.stdout + "\n" + proc.stderr

    # Alignment with rjygraham/Systems-of-Intelligence & ACA cookbook (Rev 1 /data mount + Proc3)
    assert "hack-rg" in combined
    assert "linux/amd64" in combined
    assert "--min-replicas 1" in combined
    assert "--max-replicas 1" in combined
    assert "azure-file" in combined
    assert "/data" in combined
    assert "uid=10001,gid=10001,file_mode=0777,dir_mode=0777" in combined
    assert "az containerapp create" in combined
    assert 'az ad group show --group "Azure Admin"' in combined
    assert "--role AcrPush" in combined
    assert "SPACERACE_API_TOKEN=secretref:spacerace-api-token" in combined
    assert "ANTHROPIC_API_KEY=secretref:anthropic-api-key" in combined
    assert "DURABLE_API_TOKEN=secretref:durable-api-token" in combined
    assert "FAST_ADVISOR_PROVIDER=none" in combined
    assert "STRATEGIST_MODEL=claude-fable-5-2" in combined
    assert "FABLE_SPEED=standard" in combined
    assert "FABLE_MAX_TOKENS=8192" in combined
    assert "SPACERACE_LOCAL_DB_PATH=/tmp/spacerace.sqlite" in combined
    assert "SPACERACE_BACKUP_DIR=/data/backups" in combined
    assert "DURABLE_PROXY_URL=https://api.durableintel.com" in combined
    assert "swarm-rocket:v2" in combined

    # Zero secret leakage
    for canary in (canary_sr, canary_ant, canary_dur):
        assert canary not in combined, f"Secret leaked in deploy_azure_aca.sh --dry-run output: {canary}"


def test_deploy_azure_aca_dry_run_minimal_env_and_variants() -> None:
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}

    proc_default = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert proc_default.returncode == 0, f"minimal env --dry-run failed: {proc_default.stderr}"
    assert "docker build --platform linux/amd64" in proc_default.stdout
    # When FABLE_ENABLED=false / DURABLE_API_ENABLED=false and keys unset, optional secretrefs are omitted
    assert "ANTHROPIC_API_KEY=secretref:" not in proc_default.stdout
    assert "DURABLE_API_TOKEN=secretref:" not in proc_default.stdout

    # Live-mode guard fails cleanly if hack-rg check cannot run / keys optional when flags false
    deploy_text = DEPLOY_SCRIPT.read_text(encoding="utf-8")
    assert "az group exists --name" in deploy_text
    assert 'if [[ "$FABLE_ENABLED" == "true" && -z "$SECRET_ANTHROPIC" ]]' in deploy_text
    assert 'if [[ "$DURABLE_API_ENABLED" == "true" && -z "$SECRET_DURABLE" ]]' in deploy_text

    proc_acr = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT), "--dry-run", "--build-method", "acr-build"],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert proc_acr.returncode == 0
    assert "az acr build --platform linux/amd64" in proc_acr.stdout

    proc_skip = subprocess.run(
        ["bash", str(DEPLOY_SCRIPT), "--dry-run", "--skip-build"],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert proc_skip.returncode == 0
    assert "--skip-build set" in proc_skip.stdout


def test_sync_spacerace_docs_dry_run_minimal_env() -> None:
    clean_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}
    proc = subprocess.run(
        ["bash", str(SYNC_SCRIPT), "--dry-run"],
        capture_output=True,
        text=True,
        env=clean_env,
        check=False,
    )
    assert proc.returncode == 0, f"minimal env sync --dry-run failed: {proc.stderr}"
    assert "./spacerace-docs" in proc.stdout
    assert "unauthenticated" in proc.stdout


def test_sync_spacerace_docs_live_loopback_and_checksums(tmp_path: Path) -> None:
    payloads: Dict[str, tuple[str, bytes]] = {
        "/sdk/quickstart.sh": ("text/plain", b"#!/bin/sh\necho ok\n"),
        "/SKILL.md": ("text/markdown", b"# SKILL\nSpace Race ground segment.\n"),
        "/docs/protocol": ("text/markdown", b"# PROTOCOL\n16-tick stream.\n"),
        "/docs/actions": ("text/markdown", b"# ACTIONS\n48 actions.\n"),
        "/docs/physics": ("text/markdown", b"# PHYSICS\nRK4 + Lambert.\n"),
        "/docs/flight-vm": ("text/markdown", b"# FLIGHT VM\nstep(telem, mem)\n"),
        "/v1/openapi.json": ("application/json", json.dumps({"openapi": "3.1.0", "paths": {}}).encode()),
        "/v1/schema": ("application/json", json.dumps({"actions": 48, "modules": 27}).encode()),
        "/v1/catalog": ("application/json", json.dumps({"earth_spaceports": [], "bodies": []}).encode()),
        "/v1/event": ("application/json", json.dumps({"retention_window_ticks": 16}).encode()),
        "/v1/market/macro": ("application/json", json.dumps({"clearing_fee_bps": 50}).encode()),
    }
    seen_auth_headers: List[str] = []
    seen_source_headers: List[str] = []

    class _MockHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen_auth_headers.append(self.headers.get("Authorization", ""))
            seen_source_headers.append(self.headers.get("X-Spacerace-Source", ""))
            item = payloads.get(self.path)
            if item is None:
                self.send_response(404)
                self.end_headers()
                return
            ctype, body = item
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _MockHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    canary_token = "sr-loopback-secret-abcdef123456"
    out_dir = tmp_path / "spacerace docs loopback"
    env = os.environ.copy()
    env["SPACERACE_API_TOKEN"] = canary_token

    try:
        proc = subprocess.run(
            [
                "bash",
                str(SYNC_SCRIPT),
                "--url",
                f"http://127.0.0.1:{port}",
                "--out-dir",
                str(out_dir),
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert proc.returncode == 0, f"Live loopback sync failed: {proc.stderr}\n{proc.stdout}"
    combined = proc.stdout + "\n" + proc.stderr
    assert canary_token not in combined, "Token leaked to stdout/stderr during live sync"

    # Every HTTP request carried the expected Bearer token & valid /docs/protocol §1.1 source header
    assert len(seen_auth_headers) == len(payloads)
    assert all(h == f"Bearer {canary_token}" for h in seen_auth_headers)
    assert all(h in {"custom", "daemon", "mcp"} for h in seen_source_headers)

    expected_files = [
        "quickstart.sh",
        "SKILL.md",
        "PROTOCOL_ICD.md",
        "ACTIONS_REF.md",
        "PHYSICS_SPEC.md",
        "FLIGHT_VM_SPEC.md",
        "openapi.json",
        "schema.json",
        "catalog.json",
        "event.json",
        "market_macro.json",
        "SYNC_MANIFEST.sha256",
    ]
    for fname in expected_files:
        fpath = out_dir / fname
        assert fpath.is_file() and fpath.stat().st_size > 0, f"Expected non-empty {fpath}"
        assert canary_token not in fpath.read_text(encoding="utf-8")

    # Verify manifest checksums pass cleanly
    chk = subprocess.run(
        ["sha256sum", "-c", "SYNC_MANIFEST.sha256"],
        cwd=str(out_dir),
        capture_output=True,
        text=True,
        check=False,
    )
    assert chk.returncode == 0, f"Checksum verification failed: {chk.stderr}\n{chk.stdout}"


def test_sync_spacerace_docs_dry_run_quoting_and_secret_redaction(tmp_path: Path) -> None:
    canary_sr = "sr-sync-canary-112233445566"
    spaced_out_dir = tmp_path / "spacerace docs dir"

    env = os.environ.copy()
    env.update(
        {
            "SPACERACE_API_URL": "https://match.example.invalid/",
            "SPACERACE_API_TOKEN": canary_sr,
        }
    )

    proc = subprocess.run(
        [
            "bash",
            str(SYNC_SCRIPT),
            "--dry-run",
            "--out-dir",
            str(spaced_out_dir),
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, f"sync_spacerace_docs.sh --dry-run failed: {proc.stderr}"
    combined = proc.stdout + "\n" + proc.stderr

    for endpoint in [
        "/sdk/quickstart.sh",
        "/SKILL.md",
        "/docs/protocol",
        "/docs/actions",
        "/docs/physics",
        "/docs/flight-vm",
        "/v1/openapi.json",
        "/v1/schema",
        "/v1/catalog",
        "/v1/event",
        "/v1/market/macro",
    ]:
        assert endpoint in combined, f"Expected endpoint {endpoint} in dry-run plan"

    assert str(spaced_out_dir) in combined
    assert not spaced_out_dir.exists(), "--dry-run must not create output directory"
    assert canary_sr not in combined, "SPACERACE_API_TOKEN leaked in sync_spacerace_docs.sh output"


def test_mcp_template_valid_json_and_servers() -> None:
    assert MCP_TEMPLATE.is_file(), "configs/mcp.template.json must exist"
    raw = MCP_TEMPLATE.read_text(encoding="utf-8")
    data = json.loads(raw)

    assert isinstance(data, dict)
    assert "mcpServers" in data and isinstance(data["mcpServers"], dict)
    servers = data["mcpServers"]

    # 1. Space Race HTTP MCP
    assert "spacerace" in servers
    sr = servers["spacerace"]
    assert sr["type"] == "http"
    assert sr["url"] == "https://<MATCH_SERVER>/mcp"
    auth_header = sr.get("headers", {}).get("Authorization", "")
    assert auth_header.startswith("Bearer "), "Space Race MCP must use Bearer auth header"
    assert "${SPACERACE_API_TOKEN}" in auth_header or "<" in auth_header

    # 2. Microsoft Learn MCP (Proc4)
    assert "microsoft-learn" in servers
    ms_learn = servers["microsoft-learn"]
    assert ms_learn["type"] == "http"
    assert ms_learn["url"] == "https://learn.microsoft.com/api/mcp"

    # 3. Azure MCP (Proc4)
    assert "azure-mcp" in servers
    az_mcp = servers["azure-mcp"]
    assert az_mcp["command"] == "npx"
    assert az_mcp["args"] == ["-y", "@azure/mcp@latest", "server", "start"]

    # 4. Team-owned read-only SQLite Telemetry MCP ($0 DSN cost)
    assert "spacerace-telemetry" in servers
    telem_mcp = servers["spacerace-telemetry"]
    assert telem_mcp["type"] == "stdio"
    assert telem_mcp["command"] == "uv"
    assert "swarm_rocket.spacerace.telemetry_mcp" in telem_mcp["args"]
    assert "--db" in telem_mcp["args"]


def test_spanish_kickoff_runbook_covers_required_sections() -> None:
    assert RUNBOOK.is_file(), "docs/SPACERACE_KICKOFF_RUNBOOK.md must exist"
    text = RUNBOOK.read_text(encoding="utf-8")

    # Verify Spanish content and all 5 required sections
    required_markers = [
        "platform.claude.com",
        "rjygraham/Systems-of-Intelligence",
        "Proc1",
        "Proc2",
        "hack-rg",
        "9:30",
        "10:30",
        "Discord",
        "swarm_rocket.spacerace",
        "asm_starter_lifter_1",
        "--min-replicas 1 --max-replicas 1",
        "Azure Container Apps",
        "Linux",
        "3:00 PM",
        "/status",
        "SQLite WAL",
        "kill -9",
    ]
    for marker in required_markers:
        assert marker in text, f"Runbook missing required topic/marker: {marker!r}"

    # Ensure .env.local snippet uses Docker --env-file compatible KEY=VALUE (no 'export ' prefix)
    env_block = re.search(r"cat > \.env\.local <<'EOF'\n(.*?)\nEOF", text, re.S)
    assert env_block is not None, "Runbook must show .env.local template block"
    for line in env_block.group(1).splitlines():
        assert not line.strip().startswith("export "), f".env.local must not use 'export ': {line!r}"
        assert '"' not in line, f".env.local for Docker --env-file should avoid literal quotes: {line!r}"


def test_zero_leaked_secrets_across_infra_files() -> None:
    files_to_scan = list(OWNED_INFRA_FILES)
    if VSCODE_MCP.is_file():
        files_to_scan.append(VSCODE_MCP)
    for path in files_to_scan:
        content = path.read_text(encoding="utf-8")
        for label, pattern in SECRET_PATTERNS:
            match = pattern.search(content)
            assert match is None, f"Potential {label} secret found in {path}: {match.group(0)!r}"


def test_gitignore_devcontainer_and_vscode_mcp() -> None:
    assert GITIGNORE.is_file(), ".gitignore must exist"
    gi_lines = {
        ln.strip()
        for ln in GITIGNORE.read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    }
    for required_ignore in [
        ".mcp.json",
        ".vscode/mcp.json",
        "spacerace-docs/",
        "*.db*",
        ".hackathon-credentials/",
        "credentials/",
        "*.pem",
        "*.p12",
        "*.pfx",
        ".venv-cpsat/",
    ]:
        assert required_ignore in gi_lines, f".gitignore missing required entry {required_ignore!r}"

    assert DEVCONTAINER.is_file(), ".devcontainer/devcontainer.json must exist"
    dc = json.loads(DEVCONTAINER.read_text(encoding="utf-8"))
    assert "3.12" in dc["image"]
    assert "uv==0.13.13" in dc["postCreateCommand"]
    assert "uv sync --frozen" in dc["postCreateCommand"]
    assert set(dc["forwardPorts"]) >= {8080, 8090}
    assert dc["containerEnv"]["FABLE_ENABLED"] == "false"
    assert dc["containerEnv"]["DURABLE_API_ENABLED"] == "false"
    assert dc["containerEnv"]["FAST_ADVISOR_PROVIDER"] == "none"

    assert VSCODE_MCP.is_file(), ".vscode/mcp.json must exist"
    vmcp = json.loads(VSCODE_MCP.read_text(encoding="utf-8"))
    servers = vmcp["servers"]
    assert {"spacerace", "spacerace-telemetry", "microsoft-learn", "azure-mcp"}.issubset(servers.keys())
    assert "${env:SPACERACE_API_TOKEN}" in servers["spacerace"]["headers"]["Authorization"]
    assert "swarm_rocket.spacerace.telemetry_mcp" in servers["spacerace-telemetry"]["args"]
