"""Live runner, SchemaSniffer, AsyncSDKHttpTransport, and AsyncWebSocketTransport tests."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from websockets.asyncio.server import serve as ws_serve

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import AckStatus, ActionCommand, ActionProposal, make_action_id
from swarm_rocket.coordinator import AdapterEnvWrapper, create_coordinator
from swarm_rocket.ledger import DurableLedger
from swarm_rocket.runner import SchemaSniffer, main as runner_main, resolve_runtime_defaults, run_live
from swarm_rocket.sim_lab import ScenarioAMilestones, ScenarioCIndustrialOps
from swarm_rocket.transports import RateLimitError
from swarm_rocket.transports.sdk_http import AsyncSDKHttpTransport
from swarm_rocket.transports.ws_session import AsyncWebSocketTransport


def test_async_sdk_http_transport_auth_paths_and_4xx_parsing(tmp_path: Path) -> None:
    async def _run() -> None:
        world = ScenarioAMilestones("m-http-async", seed=42)
        seen_headers: List[Dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            assert request.headers.get("authorization") == "Bearer tok-secret"
            assert request.headers.get("x-team") == "rocket"

            if request.method == "GET" and request.url.path == "/v2/obs/commander-1":
                obs = world.observe("commander-1")
                # Inject drifted keys to test schema_mapper
                obs["rev"] = obs.pop("state_rev")
                obs["cycle"] = obs.pop("world_tick")
                return httpx.Response(200, json=obs)

            if request.method == "POST" and request.url.path == "/v2/act":
                data = json.loads(request.content.decode("utf-8"))
                act = data["action_type"]
                if act == "trigger_400":
                    return httpx.Response(400, json={"reason_code": "invalid_schema"})
                if act == "trigger_409":
                    return httpx.Response(409, json={"reason_code": "pad_conflict"})
                if act == "trigger_422":
                    return httpx.Response(422, json={"detail": "stale revision"})
                if act == "trigger_429":
                    return httpx.Response(429, headers={"Retry-After": "0.1"})
                if act == "trigger_500":
                    return httpx.Response(500, json={"error": "boom"})
                cmd = ActionCommand(
                    match_id=data["match_id"],
                    action_id=data["action_id"],
                    proposal_id=data["proposal_id"],
                    origin=data["origin"],
                    asset_id=data["asset_id"],
                    action_type=data["action_type"],
                    expected_rev=data.get("expected_rev"),
                    expires_at_tick=data.get("expires_at_tick", 0),
                )
                return httpx.Response(200, json=world.apply(cmd).to_dict())

            if request.method == "GET" and request.url.path.startswith("/v2/act/"):
                aid = request.url.path.split("/")[-1]
                rec = world.applied.get(aid)
                if rec is None:
                    return httpx.Response(404)
                return httpx.Response(200, json=rec.to_dict())

            return httpx.Response(404)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        sniffer = SchemaSniffer()
        tr = AsyncSDKHttpTransport(
            base_url="http://mock.async",
            client=client,
            auth_token="tok-secret",
            headers={"x-team": "rocket"},
            observe_path="/v2/obs/{unit_id}",
            submit_path="/v2/act",
            lookup_path="/v2/act/{action_id}",
            schema_mapper=sniffer.make_schema_mapper(),
        )
        try:
            obs0 = await tr.observe("commander-1")
            assert obs0["state_rev"] == 1
            assert obs0["world_tick"] == 0

            # 400 / 409 / 422 / 500 / 429
            assert (await tr.submit(ActionCommand("m", "a1", "p1", "o", "s", "trigger_400"))).state == AckStatus.REJECTED_INVALID.value
            assert (await tr.submit(ActionCommand("m", "a2", "p2", "o", "s", "trigger_409"))).state == AckStatus.REJECTED_CONFLICT.value
            assert (await tr.submit(ActionCommand("m", "a3", "p3", "o", "s", "trigger_422"))).state == AckStatus.REJECTED_STALE.value
            assert (await tr.submit(ActionCommand("m", "a4", "p4", "o", "s", "trigger_500"))).state == AckStatus.UNCERTAIN_TRANSPORT.value
            with pytest.raises(RateLimitError):
                await tr.submit(ActionCommand("m", "a5", "p5", "o", "s", "trigger_429"))

            assert await tr.lookup_action("missing") is None

            # Full end-to-end confirm_mode="next_obs" with SingleWriterCoordinator over AsyncSDKHttpTransport
            ledger = DurableLedger(str(tmp_path / "http.sqlite"), str(tmp_path / "http.jsonl"))
            ad = SwarmAdapter(tr, tick_ms=1000, ledger=ledger, confirm_mode="next_obs")
            coord = create_coordinator(
                "single-async",
                env=ad,
                ledger=ledger,
                confirm_mode="next_obs",
                required_quorum_roles=(),
                unit_id="commander-1",
            )
            env_wrap = AdapterEnvWrapper(ad, unit_id="commander-1")
            s0 = await env_wrap.snapshot()
            prop = ActionProposal(
                proposal_id="p-build",
                origin="operations",
                asset_id="swarm-hq",
                action_type="build_vehicle",
                expected_rev=s0.state_rev,
                expires_at_tick=s0.world_tick + 2,
            )
            cycle = await coord.execute_cycle("m-http-async", {"operations": lambda: [prop]})
            assert len(cycle["approved"]) == 1
            aid = cycle["approved"][0]
            # Still IN_FLIGHT_ACKED before next_obs reconcile
            assert len(ledger.unresolved("m-http-async")) == 1
            rec_out = await coord.reconcile_unresolved("m-http-async")
            assert rec_out == [(aid, AckStatus.RECONCILED_APPLIED.value)]
            assert ledger.get_intent(aid)["status"] == AckStatus.COMMITTED.value
            ledger.close()
        finally:
            await tr.close()
            await client.aclose()

    asyncio.run(_run())


def test_async_ws_transport_live_server_reconnect_and_runner_e2e(tmp_path: Path) -> None:
    async def _run() -> None:
        world = ScenarioAMilestones("m-ws-live", seed=42)
        seen_auth: List[str] = []
        drop_first_conn = {"drop": True}

        async def _ws_handler(websocket: Any) -> None:
            auth = websocket.request.headers.get("Authorization", "")
            seen_auth.append(auth)
            if auth != "Bearer ws-token-123":
                await websocket.close(code=4401, reason="unauthorized")
                return
            async for raw in websocket:
                msg = json.loads(raw)
                mtype = msg.get("type")
                req_id = msg.get("request_id")
                if mtype == "observe":
                    if drop_first_conn["drop"]:
                        drop_first_conn["drop"] = False
                        await websocket.close(code=1011, reason="simulated_drop")
                        return
                    obs = world.observe(msg.get("unit_id", "commander-1"))
                    # Mutate keys to test SchemaSniffer schema_mapper
                    obs["cycle"] = obs.pop("world_tick")
                    obs["rev"] = obs.pop("state_rev")
                    await websocket.send(json.dumps({"type": "state_snapshot", "request_id": req_id, "payload": obs}))
                elif mtype == "submit_action":
                    p = msg["payload"]
                    cmd = ActionCommand(
                        match_id=p["match_id"],
                        action_id=p["action_id"],
                        proposal_id=p["proposal_id"],
                        origin=p["origin"],
                        asset_id=p["asset_id"],
                        action_type=p["action_type"],
                        expected_rev=p.get("expected_rev"),
                        expires_at_tick=p.get("expires_at_tick", 0),
                    )
                    rcpt = world.apply(cmd).to_dict()
                    rcpt["type"] = "command_ack"
                    rcpt["request_id"] = req_id
                    await websocket.send(json.dumps(rcpt))
                elif mtype == "lookup_action":
                    aid = msg["action_id"]
                    rec = world.applied.get(aid)
                    if rec is None:
                        await websocket.send(json.dumps({"type": "lookup_result", "request_id": req_id, "found": False}))
                    else:
                        await websocket.send(
                            json.dumps({"type": "lookup_result", "request_id": req_id, "found": True, "payload": rec.to_dict()})
                        )

        async with ws_serve(_ws_handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            url = f"ws://127.0.0.1:{port}"

            # 1. Test AsyncWebSocketTransport direct reconnect + observe + close
            sniffer = SchemaSniffer()
            ws_tr = AsyncWebSocketTransport(
                url=url,
                auth_token="ws-token-123",
                schema_mapper=sniffer.make_schema_mapper(),
                base_backoff_s=0.01,
                max_backoff_s=0.1,
                ping_interval=10.0,
                ping_timeout=10.0,
            )
            assert ws_tr.reconnect_delay_s(3) == pytest.approx(0.04)
            obs_ws = await ws_tr.observe("commander-1")  # Triggers simulated drop then auto-reconnect!
            assert ws_tr.reconnect_attempts >= 1
            assert obs_ws["state_rev"] == 1
            assert obs_ws["world_tick"] == 0
            assert len(ws_tr.inbox) >= 1
            assert await ws_tr.lookup_action("__missing__") is None
            await ws_tr.close()

            # 2. Full swarm_rocket.runner over live WS completing ScenarioAMilestones with confirm_mode="next_obs"
            fixtures_out = tmp_path / "ws_fixtures.jsonl"
            res = await run_live(
                transport_type="ws",
                url=url,
                scenario="ScenarioA",
                seed=42,
                policy="v1",
                swarm_mode="single-async",
                ledger_dir=tmp_path / "ws_ledger",
                record_fixtures=fixtures_out,
                confirm_mode="next_obs",
                auth_token="ws-token-123",
                max_ticks=15,
                install_signals=False,
            )
            assert res["final_milestones"] == ["LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE"]
            assert res["unresolved_remaining"] == []
            assert res["quarantined"] == []
            assert fixtures_out.exists() and len(fixtures_out.read_text(encoding="utf-8").splitlines()) >= 1
            assert seen_auth and all(h == "Bearer ws-token-123" for h in seen_auth)

    asyncio.run(_run())


def test_schema_sniffer_env_defaults_and_wal_startup_reconcile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    # 1. Env-var rollback defaults when CLI flags are omitted
    monkeypatch.setenv("PLANNER_MODE", "fsm_only")
    monkeypatch.setenv("SWARM_MODE", "swarm-3")
    monkeypatch.setenv("ADVISOR_ENABLED", "false")
    monkeypatch.setenv("ASYNC_FABLE", "false")
    monkeypatch.setenv("DURABLE_API_ENABLED", "false")
    monkeypatch.setenv("SWARM_AUTH_TOKEN", "env-tok")
    cfg = resolve_runtime_defaults()
    assert cfg["policy"] == "v1"
    assert cfg["swarm_mode"] == "swarm-3"
    assert cfg["advisor_enabled"] is False
    assert cfg["async_fable"] is False
    assert cfg["durable_api_enabled"] is False
    assert cfg["auth_token"] == "env-tok"

    # 2. SchemaSniffer unit inference + empirical tick_ms + CLI --sniff-only (<60s)
    t0 = time.perf_counter()
    fix_path = tmp_path / "sniff_fixtures.jsonl"
    rc = runner_main(
        [
            "--transport",
            "local",
            "--scenario",
            "ScenarioC",
            "--seed",
            "99",
            "--sniff-only",
            "--record-fixtures",
            str(fix_path),
            "--ledger-dir",
            str(tmp_path / "sniff_ledger"),
        ]
    )
    elapsed = time.perf_counter() - t0
    assert rc == 0
    assert elapsed < 60.0
    out_json = json.loads(capsys.readouterr().out)
    rep = out_json["schema_report"]
    assert 1 <= rep["samples_captured"] <= 10
    assert rep["empirical_tick_ms"] == 1000
    assert rep["inferred_keys"]["energy_key"] == "energy_kwh"
    assert rep["inferred_keys"]["energy_scale_to_kj"] == pytest.approx(3600.0)
    assert rep["capabilities"]["nivel"] == 2
    assert fix_path.exists() and len(fix_path.read_text(encoding="utf-8").splitlines()) == rep["samples_captured"]

    # 3. WAL startup reconciliation closes stale INTENT_WRITTEN & IN_FLIGHT_ACKED before tick loop
    ledger_dir = tmp_path / "wal_crash_dir"
    ledger = DurableLedger(str(ledger_dir / "ledger.sqlite"), str(ledger_dir / "ledger.jsonl"))
    match_id = "live-ScenarioA-s42"
    stale_cmd = ActionCommand(
        match_id=match_id,
        action_id=make_action_id(match_id, 1, "operations", "swarm-hq", "build_vehicle"),
        proposal_id="crash-prop-0",
        origin="operations",
        asset_id="swarm-hq",
        action_type="build_vehicle",
        expected_rev=1,
        expires_at_tick=2,
    )
    assert ledger.write_intent(stale_cmd, {"state_rev": 1, "resources": {"fuel_kg": 100.0}})[0]
    ledger.close()

    res = asyncio.run(
        run_live(
            transport_type="local",
            scenario="ScenarioA",
            seed=42,
            ledger_dir=ledger_dir,
            confirm_mode="next_obs",
            max_ticks=15,
            install_signals=False,
        )
    )
    assert (stale_cmd.action_id, AckStatus.RECONCILED_NOT_APPLIED.value) in res["startup_reconcile"]
    assert res["success"] is True
    assert res["unresolved_remaining"] == []


def test_phase5_live_ws_http_contract_drift_drill(tmp_path: Path) -> None:
    """Phase 5 Drill: live TCP WS + HTTP servers with schema drift, MJ/tonne units, lost ACKs, and 409/422."""
    import http.server
    import threading
    from swarm_rocket.contracts import ENERGY_MJ_TO_KJ, MASS_T_TO_KG

    def _mutate_drifted_obs(obs: Dict[str, Any], drop_ack: bool = False) -> Dict[str, Any]:
        out = dict(obs)
        out["rev"] = out.pop("state_rev")
        out["cycle"] = out.pop("world_tick")
        out["ts_ms"] = out.pop("world_ts_ms")
        res = dict(out.get("resources", {}))
        if "fuel_kg" in res:
            res["fuel_t"] = float(res.pop("fuel_kg")) / MASS_T_TO_KG
        if "energy_kwh" in res:
            res["energy_mj"] = (float(res.pop("energy_kwh")) * 3600.0) / ENERGY_MJ_TO_KJ
        res["orbital_speed_kms"] = 7.78
        out["resources"] = res
        if drop_ack:
            out["last_ack"] = None
        return out

    # 1. Live TCP HTTP server with schema drift, lost ACK (last_ack=None), and simulated 409/422 on 1st submit
    http_world = ScenarioAMilestones("m-http-drift", seed=42)
    http_inject = {"conflict_once": True, "stale_once": True}

    class _DriftHttpHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, code: int, payload: Dict[str, Any]) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path.startswith("/observations/"):
                unit_id = self.path.split("/")[-1]
                obs = _mutate_drifted_obs(http_world.observe(unit_id), drop_ack=True)
                self._send_json(200, obs)
                return
            if self.path.startswith("/actions/"):
                aid = self.path.split("/")[-1]
                rec = http_world.applied.get(aid)
                if rec is None:
                    self._send_json(404, {"error": "not_found"})
                else:
                    self._send_json(200, rec.to_dict())
                return
            self._send_json(404, {"error": "unknown_path"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            data = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/actions":
                if http_inject["conflict_once"]:
                    http_inject["conflict_once"] = False
                    self._send_json(409, {"reason_code": "pad_transient_conflict"})
                    return
                if http_inject["stale_once"]:
                    http_inject["stale_once"] = False
                    self._send_json(422, {"detail": "transient_stale_revision"})
                    return
                cmd = ActionCommand(
                    match_id=data["match_id"],
                    action_id=data["action_id"],
                    proposal_id=data["proposal_id"],
                    origin=data["origin"],
                    asset_id=data["asset_id"],
                    action_type=data["action_type"],
                    expected_rev=data.get("expected_rev"),
                    expires_at_tick=data.get("expires_at_tick", 0),
                )
                self._send_json(200, http_world.apply(cmd).to_dict())
                return
            self._send_json(404, {"error": "unknown_path"})

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DriftHttpHandler)
    http_port = httpd.server_address[1]
    http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    http_thread.start()

    try:
        http_res = asyncio.run(
            run_live(
                transport_type="http",
                url=f"http://127.0.0.1:{http_port}",
                scenario="ScenarioA",
                seed=42,
                policy="v2",
                swarm_mode="single-async",
                ledger_dir=tmp_path / "http_drift_ledger",
                confirm_mode="next_obs",
                auth_token="tok-http-drift",
                max_ticks=20,
                install_signals=False,
            )
        )
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert http_res["final_milestones"] == ["LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE"]
    assert http_res["unresolved_remaining"] == []
    assert http_res["quarantined"] == []
    assert len(http_world.applied_order) == len(set(http_world.applied_order))  # 0 double commits
    assert not http_inject["conflict_once"] and not http_inject["stale_once"]  # recovered cleanly from 409 & 422
    assert http_res["ticks_executed"] >= 7

    # 2. Live TCP WebSocket server with schema drift, MJ/tonne units, and lost ACKs
    async def _run_ws_drift() -> None:
        ws_world = ScenarioAMilestones("m-ws-drift", seed=42)

        async def _ws_handler(websocket: Any) -> None:
            async for raw in websocket:
                msg = json.loads(raw)
                mtype = msg.get("type")
                req_id = msg.get("request_id")
                if mtype == "observe":
                    obs = _mutate_drifted_obs(ws_world.observe(msg.get("unit_id", "commander-1")), drop_ack=True)
                    await websocket.send(json.dumps({"type": "state_snapshot", "request_id": req_id, "payload": obs}))
                elif mtype == "submit_action":
                    p = msg["payload"]
                    cmd = ActionCommand(
                        match_id=p["match_id"],
                        action_id=p["action_id"],
                        proposal_id=p["proposal_id"],
                        origin=p["origin"],
                        asset_id=p["asset_id"],
                        action_type=p["action_type"],
                        expected_rev=p.get("expected_rev"),
                        expires_at_tick=p.get("expires_at_tick", 0),
                    )
                    rcpt = ws_world.apply(cmd).to_dict()
                    rcpt["type"] = "command_ack"
                    rcpt["request_id"] = req_id
                    await websocket.send(json.dumps(rcpt))
                elif mtype == "lookup_action":
                    aid = msg["action_id"]
                    rec = ws_world.applied.get(aid)
                    if rec is None:
                        await websocket.send(json.dumps({"type": "lookup_result", "request_id": req_id, "found": False}))
                    else:
                        await websocket.send(
                            json.dumps({"type": "lookup_result", "request_id": req_id, "found": True, "payload": rec.to_dict()})
                        )

        async with ws_serve(_ws_handler, "127.0.0.1", 0) as server:
            ws_port = server.sockets[0].getsockname()[1]
            ws_res = await run_live(
                transport_type="ws",
                url=f"ws://127.0.0.1:{ws_port}",
                scenario="ScenarioA",
                seed=42,
                policy="v2",
                swarm_mode="single-async",
                ledger_dir=tmp_path / "ws_drift_ledger",
                confirm_mode="next_obs",
                max_ticks=15,
                install_signals=False,
            )
            assert ws_res["final_milestones"] == ["LAUNCH", "ORBITAL_ESCAPE", "SAFE_RETURN", "INDUSTRY_ONLINE"]
            assert ws_res["unresolved_remaining"] == []
            assert ws_res["quarantined"] == []
            assert len(ws_world.applied_order) == len(set(ws_world.applied_order))
            assert ws_res["schema_report"]["inferred_keys"]["fuel_key"] == "fuel_t"
            assert ws_res["schema_report"]["inferred_keys"]["fuel_scale_to_kg"] == pytest.approx(MASS_T_TO_KG)
            assert ws_res["schema_report"]["inferred_keys"]["energy_key"] == "energy_mj"
            assert ws_res["schema_report"]["inferred_keys"]["energy_scale_to_kj"] == pytest.approx(ENERGY_MJ_TO_KJ)

    asyncio.run(_run_ws_drift())
