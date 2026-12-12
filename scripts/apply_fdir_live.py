"""One-shot: upload the fixed site autonomy, bind it to the live power sats, repair them.

Run:  uv run python scripts/apply_fdir_live.py [--dry-run]
Reads the thepiratebay token from ~/.config/spacerace/thepiratebay.env (never printed).
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from swarm_rocket.spacerace.protocol import SpaceRaceClient
from swarm_rocket.spacerace.flight_programs import SITE_AUTONOMY_FDIR_SRC

DRY = "--dry-run" in sys.argv
ENV = Path.home() / ".config/spacerace/thepiratebay.env"
EARTH_PREFIX = "earth_"
PWR_MODULE = "solar_power_transmitter"


def load_env() -> dict:
    out = {}
    for line in ENV.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _modules_of(asm: dict) -> list:
    bp = asm.get("blueprint") or {}
    mods = asm.get("modules") or bp.get("modules") or []
    return [str(m).lower() for m in mods]


async def main() -> int:
    env = load_env()
    url = env.get("SPACERACE_API_URL", "https://space-race.durableintel.com")
    token = env.get("SPACERACE_API_TOKEN")
    if not token:
        print("ERROR: no SPACERACE_API_TOKEN in env file")
        return 2

    async with SpaceRaceClient(url, token=token, source="daemon", timeout_s=20.0) as c:
        telem = await c.get_company_telemetry(compact=True)
        root = telem.get("company") if isinstance(telem.get("company"), dict) else telem
        asms = root.get("assemblies") or telem.get("assemblies") or {}
        if isinstance(asms, dict):
            items = list(asms.values())
        else:
            items = list(asms)

        sats = []
        for a in items:
            if not isinstance(a, dict):
                continue
            aid = str(a.get("assembly_id") or a.get("id") or "")
            node = str(a.get("node") or a.get("node_id") or a.get("location") or "")
            health = a.get("health")
            try:
                health = float(health)
            except (TypeError, ValueError):
                health = None
            mods = _modules_of(a)
            label = str(a.get("label") or "")
            is_pwr = PWR_MODULE in mods or "power-sat" in label or "power_sat" in label
            off_earth = bool(node) and not node.startswith(EARTH_PREFIX)
            print(f"  asm={aid:12} node={node:16} health={health} pwr={is_pwr} label={label!r}")
            if is_pwr and off_earth and (health is None or 0.05 < health < 0.985):
                sats.append(aid)

        print(f"\nLive power sats to retune/repair: {sats}")
        if not sats:
            print("No eligible live power sats found. Nothing to do.")
            return 1

        prog_name = f"site_fdir_dualloop_{int(time.time())}"
        print(f"\nupload_site_autonomy name={prog_name} ({len(SITE_AUTONOMY_FDIR_SRC)} B)")
        if DRY:
            print("[dry-run] skipping all writes")
            return 0

        up = await c.submit_actions(
            [{"kind": "upload_site_autonomy", "name": prog_name, "source": SITE_AUTONOMY_FDIR_SRC}],
            idempotency_key=f"fdirfix-upload-{prog_name}",
        )
        print("upload ->", up)
        pid = None
        for key in ("created_id", "program_id", "id"):
            v = (up or {}).get(key)
            if isinstance(v, str) and v:
                pid = v
                break
        if not pid:
            # fall back to the name; bind accepts "edge-* or name"
            pid = prog_name
        print("program_id =", pid)

        for aid in sats:
            b = await c.submit_actions(
                [{"kind": "bind_site_autonomy", "assembly_id": aid, "program_id": pid}],
                idempotency_key=f"fdirfix-bind-{prog_name}-{aid}",
            )
            print(f"bind {aid} ->", b)
            r = await c.submit_actions(
                [{"kind": "repair_assembly", "assembly_id": aid}],
                idempotency_key=f"fdirfix-repair-{int(time.time())}-{aid}",
            )
            print(f"repair {aid} ->", r)

    print("\nDone. Watch beamed_power revenue over the next ~20 ticks.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
