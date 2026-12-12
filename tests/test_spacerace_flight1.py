"""Flight-1 launch-path regressions against the live v18.x wire formats.

Covers the P0 blockers found in the live audit:
  * whoami carries no assemblies -> mission must be seeded from compact telemetry (dict keyed by id)
  * Flight 1 must carry a packed revenue kit (register_blueprint -> build_assembly packed -> kits)
  * booster_landing program must be uploaded AND bound before launch (Stage-1 recovery)
  * propellant sized from the blueprint stage list (no over-fill)
  * protocol parity: 32-tick retention, /v1/company/submission
  * site FDIR never exceeds radiator margin on spent upper stages
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import httpx
import pytest

from swarm_rocket.spacerace.astro import Spaceport
from swarm_rocket.spacerace.fleet_planner import (
    as_entity_list,
    blueprint_for_assembly,
    build_power_sat_plan,
    find_entity,
    propellant_purchase_plan,
    select_payload_destination,
    stoichiometric_fill,
)

STARTER_BP = {
    "id": "bp_starter_lifter_mk1",
    "name": "Starter Lifter Mk-I",
    "cargo_capacity_t": 13.5,
    "heat_reject_kw": 15.0,
    "stages": [
        {"name": "Booster-S1", "propellant": "methalox", "propellant_mass_t": 410.0, "reusable": True},
        {"name": "Upper-S2", "propellant": "hydrolox", "propellant_mass_t": 110.0, "reusable": False},
    ],
}

INVERCARGILL = Spaceport(
    id="earth_invercargill",
    name="Invercargill",
    lat_deg=-46.591,
    lon_deg=168.379,
    min_azimuth_deg=80.0,
    max_azimuth_deg=205.0,
)


def _telemetry(spaceport_id: str = "earth_cape_canaveral", *, node_id: str | None = None) -> Dict[str, Any]:
    asm = {
        "assembly_id": "asm_starter_lifter_1",
        "blueprint_id": "bp_starter_lifter_mk1",
        "node_id": node_id or spaceport_id,
        "in_transit": False,
        "fuel_lox_t": 0.0,
        "fuel_lch4_t": 0.0,
        "fuel_lh2_t": 0.0,
        "flight_programs": {},
    }
    return {
        "tick": 20,
        "company_id": "co_test_01",
        "assemblies": {"asm_starter_lifter_1": asm},
        "company": {
            "assemblies": {"asm_starter_lifter_1": asm},
            "blueprints": {"bp_starter_lifter_mk1": STARTER_BP},
            "payload_kits": {},
            "transits": [],
        },
        "earth_pads": {spaceport_id: {"spaceport_id": spaceport_id, "level": 1}},
        "inventories": {},
        "transits": [],
        "home_spaceport_id": spaceport_id,
    }


# ---------------------------------------------------------------------------
# fleet_planner unit tests
# ---------------------------------------------------------------------------


def test_as_entity_list_accepts_dict_and_list() -> None:
    d = as_entity_list({"asm_a": {"blueprint_id": "x"}, "bad": 3})
    assert d == [{"blueprint_id": "x", "id": "asm_a", "assembly_id": "asm_a"}]
    assert as_entity_list([{"assembly_id": "asm_b"}, "junk"]) == [{"assembly_id": "asm_b"}]
    assert as_entity_list(None) == []
    assert find_entity({"asm_a": {"label": "L"}}, "asm_a")["label"] == "L"  # type: ignore[index]
    assert find_entity([{"assembly_id": "asm_c"}], "asm_c") is not None
    assert find_entity([{"label": "kit-1"}], "kit-1") is not None


def test_blueprint_lookup_from_live_shaped_telemetry() -> None:
    bp = blueprint_for_assembly(_telemetry(), "asm_starter_lifter_1")
    assert bp is not None and bp["id"] == "bp_starter_lifter_mk1"


def test_stoichiometric_fill_never_exceeds_tank_capacity() -> None:
    fill = stoichiometric_fill(STARTER_BP)
    assert fill == {"lox": 414.07, "lch4": 90.19, "lh2": 15.73}
    assert sum(fill.values()) <= 520.0
    # legacy hard-coded 15.8 t LH2 over-filled the 15.73 t hydrolox fuel share
    assert fill["lh2"] < 15.8


def test_propellant_plan_buys_only_deficit() -> None:
    acts = propellant_purchase_plan(
        assembly_id="asm_starter_lifter_1",
        trade_node="earth_x",
        blueprint=STARTER_BP,
        already_loaded_t={"lox": 100.0},
        node_inventory_t={"lch4": 90.19},
    )
    kinds = [(a["kind"], a.get("commodity")) for a in acts]
    assert ("spot_trade", "lch4") not in kinds  # covered by inventory
    buys = {a["commodity"]: a["delta_tonnes"] for a in acts if a["kind"] == "spot_trade"}
    assert buys["lox"] == pytest.approx(314.2)
    refuel = acts[-1]
    assert refuel["kind"] == "refuel_assembly"
    assert refuel["lox_tonnes"] == pytest.approx(314.07)
    assert refuel["lch4_tonnes"] == pytest.approx(90.19)


def test_power_sat_plan_fits_reusable_budget_and_is_thermally_balanced() -> None:
    plan = build_power_sat_plan(destination_node="sso_polar", target_inc_deg=97.6, max_payload_t=10.0)
    assert plan.mass_t == pytest.approx(7.8)
    assert plan.modules == ("solar_power_transmitter", "radiator")
    assert plan.thermally_balanced
    assert plan.register_action() == {
        "kind": "register_blueprint",
        "name": "sr_power_sat_v1",
        "frame": "frame_orbital",
        "modules": ["solar_power_transmitter", "radiator"],
    }
    build = plan.build_action("earth_invercargill")
    assert build["packed"] is True and build["label"] == "power-sat-1"
    # a bigger budget allows a second transmitter (still thermally balanced)
    big = build_power_sat_plan(destination_node="sso_polar", target_inc_deg=97.6, max_payload_t=12.0)
    assert big.modules.count("solar_power_transmitter") == 2 and big.thermally_balanced
    with pytest.raises(ValueError):
        build_power_sat_plan(destination_node="sso_polar", target_inc_deg=97.6, max_payload_t=5.0)


def test_destination_selection_invercargill_prefers_sso_and_respects_risk() -> None:
    shell, inc, ranking = select_payload_destination(INVERCARGILL)
    assert shell == "sso_polar" and inc == pytest.approx(97.6)
    sso = next(r for r in ranking if r["shell_id"] == "sso_polar")
    assert sso["launch_azimuth_deg"] == pytest.approx(191.1, abs=0.1)
    # with a catalog marking SSO as a debris field and leo_return clean, leo_return wins
    catalog = {
        "nodes": [
            {"id": "sso_polar", "collision_risk_pct": 100.0},
            {"id": "leo_return", "collision_risk_pct": 0.0},
        ]
    }
    shell2, _, _ = select_payload_destination(INVERCARGILL, catalog=catalog)
    assert shell2 == "leo_return"


# ---------------------------------------------------------------------------
# protocol parity
# ---------------------------------------------------------------------------


def test_retention_window_is_32_ticks() -> None:
    from swarm_rocket.spacerace.protocol import RETENTION_WINDOW_TICKS

    assert RETENTION_WINDOW_TICKS == 32


def test_submission_endpoints() -> None:
    from swarm_rocket.spacerace.protocol import SpaceRaceClient

    seen: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"method": request.method, "path": request.url.path, "body": request.content.decode() or None})
        return httpx.Response(200, json={"ok": True, "complete": request.method == "POST"})

    async def _run() -> None:
        http_client = httpx.AsyncClient(base_url="https://sim.local", transport=httpx.MockTransport(handler))
        client = SpaceRaceClient(base_url="https://sim.local", token="sr-test-token-123", http_client=http_client)
        assert (await client.get_submission())["ok"] is True
        res = await client.submit_project(
            github_repo_url="https://github.com/armando-token/swarm-rocket/",
            video_url="https://youtu.be/demo",
            architecture_notes="notes",
        )
        assert res["complete"] is True
        with pytest.raises(ValueError):
            await client.submit_project(github_repo_url="https://gitlab.com/a/b", video_url="https://x")
        with pytest.raises(ValueError):
            await client.submit_project(
                github_repo_url="https://github.com/a/b", video_url="https://x", architecture_notes="x" * 2001
            )
        await client.aclose()

    asyncio.run(_run())
    assert seen[0]["method"] == "GET" and seen[0]["path"] == "/v1/company/submission"
    body = json.loads(seen[1]["body"])
    assert body == {
        "github_repo_url": "https://github.com/armando-token/swarm-rocket",
        "video_url": "https://youtu.be/demo",
        "architecture_notes": "notes",
    }
    assert len(seen) == 2  # invalid inputs never hit the wire


# ---------------------------------------------------------------------------
# site FDIR thermal trap (v18.3)
# ---------------------------------------------------------------------------


def _run_site(telem: Dict[str, Any], mem: Dict[str, Any]) -> Dict[str, Any]:
    from swarm_rocket.spacerace.flight_programs import SITE_AUTONOMY_FDIR_SRC

    ns: Dict[str, Any] = {"clamp": lambda x, lo, hi: max(lo, min(hi, x))}
    exec(SITE_AUTONOMY_FDIR_SRC, ns)  # noqa: S102 - trusted in-repo VM source
    return ns["step_site"](telem, mem)


def test_site_fdir_caps_cryocooler_on_spent_upper_stage_and_vents_safely() -> None:
    mem: Dict[str, Any] = {}
    for ullage in (210.0, 240.0, 275.0, 290.0):
        telem = {
            "bus_temp_k": 300.0,
            "battery_pct": 0.9,
            "solar_flux": 1.0,
            "heat_reject_kw": 15.0,
            "heat_gen_kw": 4.0 + 1.15 * mem.get("last_cryo_kw", 0.0),
            "lh2_ullage_kpa": ullage,
            "lox_ullage_kpa": ullage - 20.0,
            "fuel_lh2_t": 3.0,
            "fuel_lox_t": 10.0,
        }
        cmd = _run_site(telem, mem)
        # bus heat stays inside the 15 kW radiator (no T_bus > 395 K runaway)
        assert 4.0 + 1.15 * cmd["cryocooler_kw"] <= 15.0
    assert cmd.get("vent") == {"lh2": 0.5}

    # never vent when the node holds that commodity (vent drains node inventory first)
    cmd2 = _run_site(
        {"bus_temp_k": 300.0, "battery_pct": 0.9, "heat_reject_kw": 15.0, "heat_gen_kw": 4.0,
         "lh2_ullage_kpa": 290.0, "fuel_lh2_t": 3.0, "inv_lh2": 40.0},
        {},
    )
    assert "vent" not in cmd2

    # large-radiator satellite keeps full cryo authority
    cmd3 = _run_site(
        {"bus_temp_k": 300.0, "battery_pct": 0.9, "heat_reject_kw": 222.0, "heat_gen_kw": 71.0, "lh2_ullage_kpa": 250.0},
        {},
    )
    assert cmd3["cryocooler_kw"] > 50.0


# ---------------------------------------------------------------------------
# daemon end-to-end: bootstrap from telemetry -> kit -> fuel -> booster -> ascent -> launch with kit
# ---------------------------------------------------------------------------


def test_daemon_flight1_full_prelaunch_flow_with_live_shaped_telemetry(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.daemon import DaemonConfig, SpaceRaceDaemon
    from swarm_rocket.spacerace.protocol import SpaceRaceClient

    submitted: List[Dict[str, Any]] = []
    telemetry_calls: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v1/company/whoami":
            # live whoami: NO assemblies / transits
            return httpx.Response(
                200,
                json={
                    "company_id": "co_test_01",
                    "tick": 20,
                    "cash_usd": 4_000_000.0,
                    "home_spaceport_id": "earth_invercargill",
                    "retention_window_ticks": 32,
                },
            )
        if path == "/v1/company/telemetry":
            telemetry_calls.append(str(request.url.params.get("compact")))
            return httpx.Response(200, json=_telemetry("earth_invercargill"))
        if path == "/v1/catalog":
            return httpx.Response(
                200,
                json={
                    "earth_spaceports": [
                        {
                            "id": "earth_invercargill",
                            "name": "Invercargill",
                            "lat_deg": -46.591,
                            "lon_deg": 168.379,
                            "min_azimuth_deg": 80.0,
                            "max_azimuth_deg": 205.0,
                        }
                    ]
                },
            )
        if path == "/v1/company/actions":
            body = json.loads(request.content.decode("utf-8"))
            submitted.append(body)
            return httpx.Response(200, json={"ok": True, "queued": len(body["actions"]), "deduplicated": False})
        return httpx.Response(404, json={"error": "not_found"})

    seq = {"n": 100}

    def receipt(daemon: Any, summary: str, created_id: str | None = None, ok: bool = True) -> None:
        seq["n"] += 1
        data: Dict[str, Any] = {"company_id": "co_test_01", "ok": ok, "summary": summary, "tick": 21}
        if created_id:
            data["created_id"] = created_id
        daemon.on_stream_packet({"seq": seq["n"], "tick": 21, "kind": "action_receipt", "data": data})

    async def _run() -> None:
        http_client = httpx.AsyncClient(base_url="https://sim.local", transport=httpx.MockTransport(handler))
        client = SpaceRaceClient(base_url="https://sim.local", token="sr-test-token-123", http_client=http_client)
        cfg = DaemonConfig(
            api_url="https://sim.local",
            api_token="sr-test-token-123",
            db_path=str(tmp_path / "f1.sqlite"),
            status_host="127.0.0.1",
            status_port=0,
            verify_rk4_seeds=(0,),
            enable_http=False,
            emit_logs=False,
        )
        daemon = SpaceRaceDaemon(cfg, client=client)
        await daemon.bootstrap()

        # P0-1: seeded from telemetry even though whoami has no assemblies
        assert telemetry_calls == ["1"]
        missions = daemon.state_machine.list_missions()
        assert len(missions) == 1
        m = missions[0]
        assert m.mission_id == "m-sso_polar-starter" and m.destination_node == "sso_polar"
        assert m.spaceport_id == "earth_invercargill"
        assert m.kit_id == "power-sat-1"
        assert m.metadata["payload_mass_t"] == pytest.approx(7.8)

        daemon.store.record_packet(
            {"seq": 1, "tick": 20, "kind": "telemetry_pulse",
             "data": {"tick": 20, "home_weather": {"clearance": "clear"}}},
            stream_epoch=0,
        )

        def last_actions() -> List[Dict[str, Any]]:
            return submitted[-1]["actions"]

        async def step(expect_kinds: List[str]) -> List[Dict[str, Any]]:
            before = len(submitted)
            await daemon.tick_once()
            assert len(submitted) == before + 1, f"no batch submitted (expected {expect_kinds})"
            acts = [a for a in last_actions() if a["kind"] in {"register_blueprint", "build_assembly", "spot_trade",
                                                               "refuel_assembly", "upload_flight_software",
                                                               "bind_flight_software", "launch_transit"}]
            assert [a["kind"] for a in acts] == expect_kinds
            return acts

        # P0-2: revenue kit first (never fly empty)
        acts = await step(["register_blueprint"])
        assert acts[0]["name"] == "sr_power_sat_v1"
        # pending receipt -> no duplicate submission
        await daemon.tick_once()
        assert len(submitted) == 1
        receipt(daemon, "Registered blueprint sr_power_sat_v1", created_id="bp-77")

        acts = await step(["build_assembly"])
        assert acts[0] == {
            "kind": "build_assembly",
            "blueprint_id": "bp-77",
            "node_id": "earth_invercargill",
            "packed": True,
            "label": "power-sat-1",
        }
        receipt(daemon, "Built packed PayloadKit power-sat-1", created_id="kit-9")
        m = daemon.state_machine.get_mission("m-sso_polar-starter")
        assert m is not None and m.state == "PLANNED" and m.metadata["kits"] == ["power-sat-1"]

        # fuel sized from blueprint stages
        acts = await step(["spot_trade", "spot_trade", "spot_trade", "refuel_assembly"])
        refuel = acts[-1]
        assert refuel["lox_tonnes"] == pytest.approx(414.07)
        assert refuel["lh2_tonnes"] == pytest.approx(15.73)
        receipt(daemon, "Refueled asm_starter_lifter_1")
        assert daemon.state_machine.get_mission("m-sso_polar-starter").state == "FUELED"  # type: ignore[union-attr]

        # P0-3: booster_landing upload + bind before ascent
        acts = await step(["upload_flight_software"])
        assert acts[0]["phase"] == "booster_landing"
        receipt(daemon, "Uploaded flight program", created_id="gnc-b1")
        acts = await step(["bind_flight_software"])
        assert acts[0]["phase"] == "booster_landing" and acts[0]["program_id"] == "gnc-b1"
        receipt(daemon, "Bound gnc-b1 to asm_starter_lifter_1")
        m = daemon.state_machine.get_mission("m-sso_polar-starter")
        assert m is not None and m.state == "FUELED" and m.metadata["booster_bound"] is True

        # ascent upload (RK4 verified with the 7.8 t kit) + bind -> VM_UPLOADED
        acts = await step(["upload_flight_software"])
        assert acts[0]["phase"] == "ascent"
        receipt(daemon, "Uploaded flight program", created_id="gnc-a1")
        acts = await step(["bind_flight_software"])
        assert acts[0]["phase"] == "ascent" and acts[0]["program_id"] == "gnc-a1"
        receipt(daemon, "Bound gnc-a1 to asm_starter_lifter_1")
        assert daemon.state_machine.get_mission("m-sso_polar-starter").state == "VM_UPLOADED"  # type: ignore[union-attr]

        # launch carries the kit and an in-corridor azimuth
        acts = await step(["launch_transit"])
        launch = acts[0]
        assert launch["kits"] == ["power-sat-1"]
        assert launch["destination_node"] == "sso_polar"
        assert 80.0 <= launch["launch_azimuth_deg"] <= 205.0
        assert launch["launch_azimuth_deg"] == pytest.approx(191.1, abs=0.2)

        await daemon.aclose()

    asyncio.run(_run())


def test_daemon_does_not_reseed_after_starter_flew(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.daemon import DaemonConfig, SpaceRaceDaemon

    cfg = DaemonConfig(db_path=str(tmp_path / "x.sqlite"), enable_http=False, emit_logs=False)
    daemon = SpaceRaceDaemon(cfg)
    daemon._auto_seed_starter_mission(_telemetry("earth_invercargill", node_id="sso_polar"))
    assert daemon.state_machine.list_missions() == []
    daemon._auto_seed_starter_mission(_telemetry("earth_invercargill"))
    assert len(daemon.state_machine.list_missions()) == 1


def test_payload_build_failures_fall_back_to_bare_flight(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.daemon import DaemonConfig, SpaceRaceDaemon

    cfg = DaemonConfig(db_path=str(tmp_path / "y.sqlite"), enable_http=False, emit_logs=False)
    daemon = SpaceRaceDaemon(cfg)
    daemon._auto_seed_starter_mission(_telemetry("earth_invercargill"))
    sm = daemon.state_machine
    mid = sm.list_missions()[0].mission_id
    for i in range(3):
        sm.begin_step_dispatch(mid, "register_payload_bp", f"k{i}", [{"kind": "register_blueprint"}], tick=10 + i)
        sm.apply_verified_packet(
            {"seq": 50 + i, "tick": 10 + i, "kind": "action_receipt",
             "data": {"ok": False, "summary": "insufficient cash"}}
        )
    rec = sm.get_mission(mid)
    assert rec is not None and rec.pending_step is None
    assert rec.metadata.get("payload_abandoned") is True and not rec.metadata.get("payload_plan")

    # 'already exists' on register is treated as success
    daemon2 = SpaceRaceDaemon(DaemonConfig(db_path=str(tmp_path / "z.sqlite"), enable_http=False, emit_logs=False))
    daemon2._auto_seed_starter_mission(_telemetry("earth_invercargill"))
    sm2 = daemon2.state_machine
    mid2 = sm2.list_missions()[0].mission_id
    sm2.begin_step_dispatch(mid2, "register_payload_bp", "k", [{"kind": "register_blueprint"}], tick=10)
    sm2.apply_verified_packet(
        {"seq": 60, "tick": 10, "kind": "action_receipt",
         "data": {"ok": False, "summary": "blueprint sr_power_sat_v1 already exists"}}
    )
    assert sm2.get_mission(mid2).metadata["payload_bp_registered"] is True  # type: ignore[union-attr]


# ---------------------------------------------------------------------------
# growth loop: Flight N after Flight 1 is deployed
# ---------------------------------------------------------------------------


def test_growth_loop_builds_launcher_and_seeds_two_transmitter_flight(tmp_path: Any) -> None:
    from swarm_rocket.spacerace.daemon import DaemonConfig, SpaceRaceDaemon, _has_token
    from swarm_rocket.spacerace.protocol import SpaceRaceClient

    assert _has_token("packed payload kit 'power-sat-1' (kit-1)", "power-sat-1")
    assert not _has_token("packed payload kit 'power-sat-10' (kit-1)", "power-sat-1")

    submitted: List[Dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/company/actions":
            body = json.loads(request.content.decode("utf-8"))
            submitted.append(body)
            return httpx.Response(200, json={"ok": True, "queued": len(body["actions"])})
        return httpx.Response(404, json={})

    async def _run() -> None:
        http_client = httpx.AsyncClient(base_url="https://sim.local", transport=httpx.MockTransport(handler))
        client = SpaceRaceClient(base_url="https://sim.local", token="sr-test-token-123", http_client=http_client)
        cfg = DaemonConfig(
            api_url="https://sim.local", db_path=str(tmp_path / "g.sqlite"), enable_http=False, emit_logs=False,
            verify_rk4_seeds=(0,),
        )
        daemon = SpaceRaceDaemon(cfg, client=client)
        daemon.home_spaceport_id = "earth_invercargill"
        daemon.spaceports["earth_invercargill"] = INVERCARGILL
        sm = daemon.state_machine
        sm.create_mission(
            "m-leo_return-starter", assembly_id="asm_starter_lifter_1", destination_node="leo_return",
            spaceport_id="earth_invercargill", target_inc_deg=51.64, kit_id="power-sat-1",
            metadata={"payload_plan": {"blueprint_name": "sr_power_sat_v1"}, "payload_bp_registered": True},
        )
        with sm._tx():
            sm._conn.execute("UPDATE mission_workflows SET state='DEPLOYED'")

        # pad busy check: a prelaunch mission blocks growth; deployed one does not
        state = {"tick": 3200, "cash_usd": 3_800_000.0}
        ok, reason = daemon._growth_should_build(3200, state)
        assert ok, reason
        assert daemon._growth_should_build(3200, {"tick": 3200, "cash_usd": 100_000.0}) == (False, "cash")
        assert daemon._growth_should_build(9700, state) == (False, "too_late")

        assert await daemon._growth_step(3200, state) is True
        build = submitted[-1]["actions"][0]
        assert build == {"kind": "build_assembly", "blueprint_id": "bp_starter_lifter_mk1",
                         "node_id": "earth_invercargill", "label": "lifter-2"}
        # pending build -> no duplicate
        assert await daemon._growth_step(3201, state) is False

        daemon.on_stream_packet({"seq": 900, "tick": 3201, "kind": "action_receipt", "data": {
            "ok": True, "summary": "built assembly 'lifter-2' (asm-500) at earth_invercargill for $90000",
            "created_id": "asm-500"}})
        f2 = [m for m in sm.list_missions() if m.assembly_id == "asm-500"]
        assert len(f2) == 1
        m2 = f2[0]
        assert m2.kit_id == "power-sat-2" and m2.state == "PLANNED"
        assert m2.metadata["payload_mass_t"] == pytest.approx(11.6)
        assert m2.metadata["payload_plan"]["modules"].count("solar_power_transmitter") == 2
        assert m2.metadata["payload_plan"]["blueprint_name"] == "sr_power_sat_v2"
        assert not m2.metadata.get("payload_bp_registered")  # v2 differs from v1 -> register once
        # pad now busy with the new prelaunch mission
        assert daemon._growth_should_build(3202, state) == (False, "pad_busy")
        g = daemon._growth_get()
        assert g["flights_seeded"] == 2 and g["pending_build"] is None

        # a failed build backs off instead of spamming
        with sm._tx():
            sm._conn.execute("UPDATE mission_workflows SET state='DEPLOYED'")
        assert await daemon._growth_step(3210, state) is True
        daemon.on_stream_packet({"seq": 901, "tick": 3211, "kind": "action_receipt", "data": {
            "ok": False, "summary": "insufficient cash to build 'lifter-3'"}})
        assert daemon._growth_should_build(3212, state) == (False, "backoff")
        await daemon.aclose()

    asyncio.run(_run())
