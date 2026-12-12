"""Offline unit + mock HTTP/WebSocket tests for Space Race wire protocol, 48 actions, and WAL ingestor."""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from swarm_rocket.spacerace.protocol import DsnTokenBucket

from swarm_rocket.spacerace import (
    ACTION_SCHEMAS,
    COMMODITIES,
    FLIGHT_PHASES,
    FRAME_MODULES,
    MAX_ACTIONS_PER_BATCH,
    MAX_LAUNCHES_PER_TICK,
    MAX_RESTING_ORDERS,
    MAX_SPOT_TRADE_TONNES,
    MAX_VM_SOURCE_BYTES,
    MODULES,
    PROPELLANT_TYPES,
    SERVICE_KINDS,
    STREAM_PACKET_KINDS,
    ActionValidationError,
    ConsortiumLegSpec,
    FairingSpec,
    HeatshieldSpec,
    HelloFrame,
    P2pTerms,
    SiteGateError,
    SpaceRaceAPIError,
    SpaceRaceClient,
    SpaceRaceStore,
    StageSpec,
    StreamIngestor,
    StreamLaggedFrame,
    StreamPacket,
    UtilityTariff,
    build_action_batch,
    make_idempotency_key,
    parse_stream_frame,
    redact_secrets,
    submit_actions,
    validate_action,
    validate_action_batch,
)


# ---------------------------------------------------------------------------
# Sample payloads covering ALL 48 company actions
# ---------------------------------------------------------------------------


def _all_48_valid_actions() -> List[Dict[str, Any]]:
    return [
        # 4.1 Vehicle & Blueprint Engineering (3)
        {
            "kind": "register_blueprint",
            "name": "Luna-Miner-Mk1",
            "frame": "frame_static",
            "modules": ["solar_array", "battery_bank", "radiator", "extractor"],
        },
        {
            "kind": "design_parametric_vehicle",
            "name": "Heavy-Methalox-Mk2",
            "frame": "frame_launcher",
            "stages": [
                StageSpec(
                    name="Booster-S1",
                    propellant="methalox",
                    propellant_mass_t=410.0,
                    engine_count=9,
                    thrust_per_engine_kn=1100.0,
                    nozzle_expansion_ratio=22.0,
                    reusable=True,
                    dry_mass_t=0.0,
                ),
                StageSpec(
                    name="Upper-S2",
                    propellant="hydrolox",
                    propellant_mass_t=110.0,
                    engine_count=2,
                    thrust_per_engine_kn=580.0,
                    nozzle_expansion_ratio=78.0,
                    reusable=False,
                ),
            ],
            "fairing": FairingSpec(diameter_m=5.2, length_m=13.0, max_q_pa=54000.0),
            "heatshield": HeatshieldSpec(diameter_m=4.5, ablator_mass_t=1.2, lift_to_drag=0.35, has_chutes=True),
            "modules": ["solar_array", "radiator", "cargo_bay"],
            "solar_area_m2": 20.0,
            "radiator_area_m2": 18.0,
            "cargo_capacity_t": 22.0,
            "vacuum_only": False,
        },
        {"kind": "delete_blueprint", "blueprint_id": "bp-old-1"},
        # 4.2 Onboard Flight & Edge Site Software (6)
        {
            "kind": "upload_flight_software",
            "name": "ascent_v1",
            "phase": "ascent",
            "source": "def step(telem, mem):\n    return {'throttle': 1.0, 'pitch_deg': 90.0}\n",
        },
        {
            "kind": "bind_flight_software",
            "assembly_id": "asm_starter_lifter_1",
            "phase": "ascent",
            "program_id": "gnc-001",
        },
        {"kind": "delete_flight_software", "program_id": "gnc-old"},
        {
            "kind": "upload_site_autonomy",
            "name": "lunar_fdir_v1",
            "source": "def step_site(telem, mem):\n    return {'duty_cycle': 0.5}\n",
        },
        {
            "kind": "bind_site_autonomy",
            "assembly_id": "asm-lunar-1",
            "program_id": "edge-001",
        },
        {"kind": "delete_site_autonomy", "program_id": "edge-old"},
        # 4.3 Earth Spaceports & Store-and-Forward Queue (4)
        {"kind": "build_earth_pad", "spaceport_id": "earth_kourou", "with_ground_dish": True},
        {
            "kind": "set_earth_pad_tariff",
            "spaceport_id": "earth_kourou",
            "public_access": True,
            "launch_fee_usd": 15000.0,
            "dish_peering_fee_usd": 150.0,
        },
        {
            "kind": "earth_surface_transfer",
            "from_spaceport": "earth_cape_canaveral",
            "to_spaceport": "earth_kourou",
            "cargo": {"lox": 100.0, "lch4": 25.0},
        },
        {"kind": "cancel_queued_command", "command_id": "cmd-0041"},
        # 4.4 Manufacturing, Fueling, Lifecycle & Docking (10)
        {
            "kind": "build_assembly",
            "blueprint_id": "bp-rig",
            "node_id": "earth_kourou",
            "use_local_fabrication": False,
            "label": "Luna-Rig-Kit-1",
            "packed": True,
            "insured": True,
        },
        {"kind": "deploy_kit", "kit_id": "kit-001", "label": "Luna-Rig-1"},
        {"kind": "repack_assembly", "assembly_id": "asm-001"},
        {"kind": "scrap_assembly", "assembly_id": "asm-wreck-1"},
        {"kind": "repair_assembly", "assembly_id": "asm-002"},
        {
            "kind": "refuel_assembly",
            "assembly_id": "asm_starter_lifter_1",
            "lox_tonnes": 414.1,
            "lch4_tonnes": 90.2,
            "lh2_tonnes": 15.8,
        },
        {
            "kind": "transfer_propellant",
            "from_assembly_id": "asm-depot-1",
            "to_assembly_id": "asm-tug-1",
            "to_company_id": "co-peer",
            "lox_tonnes": 20.0,
            "lh2_tonnes": 3.5,
        },
        {
            "kind": "dock_assemblies",
            "primary_assembly_id": "asm-station-1",
            "secondary_assembly_id": "asm-chaser-1",
        },
        {"kind": "undock_assembly", "assembly_id": "asm-station-1"},
        {
            "kind": "commission_shipyard_build",
            "shipyard_assembly_id": "asm-rival-yard",
            "blueprint_id": "bp-tug",
            "max_fee_per_t": 20000.0,
            "label": "Tug-Yard-1",
        },
        # 4.5 Astrogation, Mass Drivers, Prospecting & Policy (4)
        {
            "kind": "launch_transit",
            "assembly_id": "asm_starter_lifter_1",
            "destination_node": "leo_return",
            "launch_azimuth_deg": 51.6,
            "cargo": {"structural_parts": 4.0},
            "kits": ["kit-001"],
            "weather_override": False,
        },
        {
            "kind": "fire_mass_driver",
            "assembly_id": "asm-catapult-1",
            "destination_node": "llo_depot",
            "cargo": {"regolith": 20.0},
        },
        {
            "kind": "scan_surface_swathe",
            "assembly_id": "asm-orbiter-1",
            "body_id": "moon",
            "center_lat_deg": -89.2,
            "center_lon_deg": 120.0,
            "radius_deg": 12.0,
        },
        {
            "kind": "set_policy",
            "assembly_id": "asm-miner-1",
            "duty_cycle": 1.1,
            "recipe": "ice_electrolysis",
            "extract_target": "water_ice",
            "priority": 3,
            "enabled": True,
            "power_beam_target_node": "shackleton_rim",
            "power_beam_target_company": "co-partner",
        },
        # 4.6 Markets, Credit & Sealed RFPs (6)
        {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 415.0},
        {
            "kind": "post_market_order",
            "node_id": "llo_depot",
            "commodity": "lox",
            "side": "sell",
            "limit_price": 1350.0,
            "quantity": 50.0,
            "ttl_ticks": 240,
        },
        {"kind": "cancel_market_order", "order_id": "ord-123"},
        {"kind": "draw_credit", "amount": 500000.0},
        {"kind": "repay_credit", "amount": 250000.0},
        {"kind": "submit_rfp_bid", "rfp_id": "rfp-007", "ask_payout": 1800000.0},
        # 4.7 P2P Utilities, Contracts, Consortiums & Comms (15)
        {
            "kind": "set_utility_tariff",
            "assembly_id": "asm-depot-1",
            "tariff": UtilityTariff(
                public_access=True,
                depot_price_per_t={"lox": 1400.0, "lh2": 4800.0},
                power_price_per_kwh=0.85,
                relay_price_per_cmd=120.0,
                pad_fee_per_landing=4500.0,
                shipyard_fee_per_t=18000.0,
            ),
        },
        {
            "kind": "buy_depot_fuel",
            "spacecraft_id": "asm-tug-1",
            "depot_assembly_id": "asm-depot-1",
            "propellant": "lox",
            "max_unit_price": 1500.0,
        },
        {
            "kind": "subscribe_power_grid",
            "target_node": "shackleton_rim",
            "provider_assembly_id": "asm-beamer-1",
            "max_kw": 250.0,
            "max_price_per_kwh": 1.0,
        },
        {
            "kind": "set_peering_policy",
            "max_auto_relay_fee": 500.0,
            "max_auto_pad_fee": 25000.0,
        },
        {
            "kind": "publish_service_listing",
            "service_kind": "haulage",
            "node_id": "leo_return",
            "destination_node": "llo_depot",
            "unit_price": 12000.0,
            "capacity": 15.0,
            "description": "Weekly methalox tug to LLO",
        },
        {"kind": "cancel_listing", "listing_id": "lst-44"},
        {
            "kind": "propose_p2p_contract",
            "counterparty_id": "co-peer",
            "terms": P2pTerms.commodity_delivery("llo_depot", "lox", 40.0),
            "payment": 46000.0,
            "duration_ticks": 120,
        },
        {"kind": "accept_p2p_contract", "contract_id": "ctr-9"},
        {"kind": "cancel_p2p_proposal", "contract_id": "ctr-10"},
        {
            "kind": "propose_consortium",
            "title": "Lunar Rare-Earth Supply Chain",
            "target_rfp_id": "rfp-12",
            "sponsor_bounty": 100000.0,
            "duration_ticks": 1200,
            "legs": [
                ConsortiumLegSpec(
                    description="Deliver 12t refined_rare to earth",
                    kind="commodity_delivery",
                    node_id="earth",
                    commodity="refined_rare",
                    quantity=12.0,
                    share_bps=6000,
                ),
                ConsortiumLegSpec(
                    description="Provide lunar comms coverage",
                    kind="relay_coverage",
                    node_id="shackleton_rim",
                    min_bandwidth=50000.0,
                    sustain_ticks=100,
                    share_bps=4000,
                ),
            ],
        },
        {"kind": "claim_consortium_leg", "consortium_id": "cns-1", "leg_index": 1},
        {
            "kind": "set_trusted_peers",
            "trusted_companies": ["co-ally-1", "co-ally-2"],
            "allow_all_transfers": False,
        },
        {
            "kind": "transfer_cargo",
            "node_id": "llo_depot",
            "to_company_id": "co-ally-1",
            "cargo": {"metals": 5.0},
            "kits": ["kit-009"],
        },
        {
            "kind": "transfer_power",
            "from_assembly_id": "asm-batt-1",
            "to_assembly_id": "asm-miner-1",
            "kwh": 120.0,
            "to_company_id": "co-ally-1",
        },
        {
            "kind": "send_comms",
            "topic": "llo_lox_supply",
            "body": "Offering 40t LOX at llo_depot.",
            "recipient_id": "co-ally-1",
        },
    ]


# ---------------------------------------------------------------------------
# 1. Enum, 48-Action Schema, Deny-Unknown-Fields & Cap Tests
# ---------------------------------------------------------------------------


def test_canonical_enums_and_48_actions_coverage() -> None:
    assert len(COMMODITIES) == 18
    assert len(set(COMMODITIES)) == 18
    assert len(MODULES) == 27
    assert len(set(MODULES)) == 27
    assert len(FRAME_MODULES) == 5
    assert len(FLIGHT_PHASES) == 5
    assert len(PROPELLANT_TYPES) == 5
    assert len(SERVICE_KINDS) == 8
    assert len(STREAM_PACKET_KINDS) == 9
    assert len(ACTION_SCHEMAS) == 48

    samples = _all_48_valid_actions()
    assert len(samples) == 48
    assert {a["kind"] for a in samples} == set(ACTION_SCHEMAS.keys())

    # Every single one of the 48 actions passes strict validation AND rejects unknown fields!
    for act in samples:
        normalized = validate_action(act)
        assert normalized["kind"] == act["kind"]

        bad = dict(act)
        bad["unknown_wire_field"] = 999
        with pytest.raises(ActionValidationError, match="deny_unknown_fields"):
            validate_action(bad)

        schema = ACTION_SCHEMAS[act["kind"]]
        for req_field in schema.required:
            missing_act = dict(act)
            del missing_act[req_field]
            with pytest.raises(ActionValidationError, match="missing required"):
                validate_action(missing_act)


def test_subschemas_stage_fairing_heatshield_p2p_consortium() -> None:
    # StageSpec stage 1 vs stage 2 vs xenon_hall caps
    s1_over_prop = StageSpec("S1", "methalox", 650.1, 9, 1000.0, 20.0)
    with pytest.raises(ActionValidationError):
        s1_over_prop.validate(stage_index=0)

    s1_over_thrust = StageSpec("S1", "methalox", 400.0, 10, 2700.0, 20.0)  # 27,000 > 26,000
    with pytest.raises(ActionValidationError, match="total thrust"):
        s1_over_thrust.validate(stage_index=0)

    s2_over_prop = StageSpec("S2", "hydrolox", 321.0, 2, 500.0, 70.0)
    with pytest.raises(ActionValidationError):
        s2_over_prop.validate(stage_index=1)

    xenon_ok = StageSpec("Ion", "xenon_hall", 40.0, 8, 0.04, 15.0)
    xenon_ok.validate(stage_index=0)
    xenon_bad_thrust = StageSpec("Ion", "xenon_hall", 40.0, 4, 0.1, 15.0)
    with pytest.raises(ActionValidationError):
        xenon_bad_thrust.validate(stage_index=0)

    # Fairing diameter > 9.5 rejected for Earth vehicle, allowed for vacuum_only vehicle
    earth_big_fairing = {
        "kind": "design_parametric_vehicle",
        "name": "TooWide",
        "fairing": {"diameter_m": 10.0, "length_m": 15.0},
    }
    with pytest.raises(ActionValidationError, match="9.5"):
        validate_action(earth_big_fairing)

    vac_big_fairing = {
        "kind": "design_parametric_vehicle",
        "name": "OrbitalShip",
        "cargo_capacity_t": 120.0,  # auto-enforces vacuum_only
        "fairing": {"diameter_m": 10.0, "length_m": 15.0},
    }
    validate_action(vac_big_fairing)

    # All 6 P2pTerms variants
    variants = [
        P2pTerms.commodity_delivery("llo_depot", "lox", 10.0),
        P2pTerms.haulage("leo_return", "llo_depot", "metals", 5.0),
        P2pTerms.power_sla("shackleton_rim", 120.0, 50),
        P2pTerms.survey_data_transfer("shackleton_rim"),
        P2pTerms.software_license("gnc-001"),
        P2pTerms.blueprint_license("bp-001"),
    ]
    for v in variants:
        res = validate_action(
            {
                "kind": "propose_p2p_contract",
                "counterparty_id": "co-2",
                "terms": v,
                "payment": 10000.0,
                "duration_ticks": 40,
            }
        )
        assert res["terms"]["kind"] == v.to_dict()["kind"]

    # Reject unknown key in P2pTerms
    with pytest.raises(ActionValidationError, match="deny_unknown_fields"):
        validate_action(
            {
                "kind": "propose_p2p_contract",
                "counterparty_id": "co-2",
                "terms": {"kind": "software_license", "program_id": "gnc-1", "extra": 1},
                "payment": 1000.0,
                "duration_ticks": 10,
            }
        )

    # Consortium share_bps must sum to 10000
    with pytest.raises(ActionValidationError, match="10000"):
        validate_action(
            {
                "kind": "propose_consortium",
                "title": "BadSplit",
                "legs": [
                    {"description": "A", "kind": "body_survey", "share_bps": 5000},
                    {"description": "B", "kind": "body_survey", "share_bps": 4999},
                ],
            }
        )


def test_action_and_batch_cap_validation() -> None:
    # spot_trade bounds
    validate_action({"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 500.0})
    validate_action({"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": -500.0})
    for bad_delta in (0.0, 500.01, -500.01, True, float("nan"), float("inf")):
        with pytest.raises(ActionValidationError):
            validate_action(
                {"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": bad_delta}
            )

    # VM source size > 24,576 B rejected
    oversize_src = "def step(telem, mem):\n    # " + ("x" * MAX_VM_SOURCE_BYTES) + "\n    return {}\n"
    with pytest.raises(ActionValidationError, match="24576"):
        validate_action(
            {"kind": "upload_flight_software", "name": "big", "phase": "ascent", "source": oversize_src}
        )

    # launch_transit land-anywhere validation
    validate_action(
        {
            "kind": "launch_transit",
            "assembly_id": "asm-lander",
            "target_body": "moon",
            "target_lat_deg": -89.4,
            "target_lon_deg": 122.0,
            "tof_hours": 72.0,
            "transfer_mode": "lambert",
        }
    )
    with pytest.raises(ActionValidationError, match="destination_node"):
        validate_action({"kind": "launch_transit", "assembly_id": "asm-lander"})

    # Batch size caps (0 and 65 rejected; 64 accepted)
    sample = {"kind": "repay_credit", "amount": 100.0}
    with pytest.raises(ActionValidationError):
        validate_action_batch([])
    assert len(validate_action_batch([sample] * MAX_ACTIONS_PER_BATCH)) == MAX_ACTIONS_PER_BATCH
    with pytest.raises(ActionValidationError, match="exceeds max 64"):
        validate_action_batch([sample] * (MAX_ACTIONS_PER_BATCH + 1))

    # Resting order cap (<= 32)
    order = {
        "kind": "post_market_order",
        "node_id": "llo_depot",
        "commodity": "lox",
        "side": "buy",
        "limit_price": 1000.0,
        "quantity": 10.0,
    }
    assert len(validate_action_batch([order] * 2, existing_resting_orders=30)) == 2
    with pytest.raises(ActionValidationError, match="resting orders"):
        validate_action_batch([order] * 3, existing_resting_orders=30)
    with pytest.raises(ActionValidationError, match="resting orders"):
        validate_action_batch([order] * (MAX_RESTING_ORDERS + 1))

    # Surface launches per tick cap (<= 4)
    launch = {
        "kind": "launch_transit",
        "assembly_id": "asm-1",
        "destination_node": "leo_return",
        "launch_azimuth_deg": 45.0,
    }
    assert len(validate_action_batch([launch] * MAX_LAUNCHES_PER_TICK)) == MAX_LAUNCHES_PER_TICK
    with pytest.raises(ActionValidationError, match="surface launches"):
        validate_action_batch([launch] * (MAX_LAUNCHES_PER_TICK + 1))
    # Orbital transfers (no launch_azimuth_deg) are not capped by surface launch cap
    orbital_leg = {
        "kind": "launch_transit",
        "assembly_id": "asm-tug",
        "destination_node": "llo_depot",
        "tof_hours": 72.0,
    }
    assert len(validate_action_batch([orbital_leg] * 6)) == 6


def test_deterministic_idempotency_key_and_batch_builder() -> None:
    actions = [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 415.0}]
    k1 = make_idempotency_key("mission-leo", "fuel", 100, actions=actions)
    k2 = make_idempotency_key("mission-leo", "fuel", 100, actions=actions)
    k3 = make_idempotency_key("mission-leo", "fuel", 101, actions=actions)
    assert k1 == k2
    assert k1 != k3

    batch = build_action_batch(actions, idempotency_key=k1)
    assert batch["idempotency_key"] == k1
    assert batch["actions"] == actions


# ---------------------------------------------------------------------------
# 2. HTTP Protocol Client Tests (MockTransport, Auth, Gate, Retries, Redaction)
# ---------------------------------------------------------------------------


def test_http_client_auth_compression_endpoints_and_secret_redaction(caplog: pytest.LogCaptureFixture) -> None:
    secret_token = "sr-super-secret-team-token-9999"
    seen_requests: List[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append(req)
        path = req.url.path
        if path == "/v1/register":
            body = json.loads(req.content)
            return httpx.Response(
                200,
                json={
                    "company_id": "co_49",
                    "name": body["name"],
                    "token": secret_token,
                    "home_spaceport_id": "earth_kourou",
                    "starting_cash": 4000000.0,
                },
            )
        if path == "/v1/catalog":
            raw = gzip.compress(json.dumps({"earth_spaceports": [], "modules": []}).encode("utf-8"))
            return httpx.Response(
                200,
                content=raw,
                headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
            )
        if path == "/v1/company/state":
            return httpx.Response(200, json={"tick": 12, "company_id": "co_49", "cash_usd": 4000000.0})
        if path == "/v1/leaderboard":
            return httpx.Response(200, json={"tick": 12, "leaderboard": [{"rank": 1, "company_id": "co_49"}]})
        if path == "/v1/market/macro":
            return httpx.Response(200, json={"tick": 12, "clearing_fee_bps": 50})
        if path == "/v1/market/orderbook":
            return httpx.Response(
                200,
                json={
                    "tick": 12,
                    "node_id": req.url.params.get("node_id"),
                    "commodity": req.url.params.get("commodity"),
                    "orders": [],
                },
            )
        if path == "/v1/company/actions":
            return httpx.Response(
                200,
                json={"ok": True, "company_id": "co_49", "queued": 1, "deduplicated": False},
            )
        if path == "/v1/company/whoami":
            return httpx.Response(
                403,
                json={"error": "forbidden", "detail": f"bad token {secret_token}"},
            )
        return httpx.Response(404, json={"error": "not_found", "path": path})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            client = SpaceRaceClient(
                "https://sim.example.test",
                auth_mode="both",
                source="daemon",
                accept_encoding="gzip, br",
                http_client=mock_http,
            )
            reg = await client.register("Orbital Foundry", "lead@team.dev", ["Alice"], passcode="EVENT2026")
            assert reg["company_id"] == "co_49"
            assert client.has_token
            # Secret token must never appear in repr()
            assert secret_token not in repr(client)

            cat = await client.get_catalog()
            assert "earth_spaceports" in cat
            cat_req = seen_requests[-1]
            assert cat_req.headers["Authorization"] == f"Bearer {secret_token}"
            assert cat_req.headers["X-API-Key"] == secret_token
            assert cat_req.headers["X-Spacerace-Source"] == "daemon"
            assert "gzip" in cat_req.headers["Accept-Encoding"]
            assert "br" in cat_req.headers["Accept-Encoding"]

            state = await client.get_company_state()
            assert state["cash_usd"] == 4000000.0
            board = await client.get_leaderboard()
            assert board["leaderboard"][0]["rank"] == 1
            macro = await client.get_market_macro()
            assert macro["clearing_fee_bps"] == 50
            ob = await client.get_market_orderbook(node_id="llo_depot", commodity="lox")
            assert ob["node_id"] == "llo_depot" and ob["commodity"] == "lox"

            # Validated submit_actions helper works end-to-end
            res = await submit_actions(
                client,
                [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 100.0}],
                idempotency_key="smoke-1",
            )
            assert res["queued"] == 1

            # Local deny_unknown_fields blocks invalid action BEFORE touching the wire
            req_count_before = len(seen_requests)
            with pytest.raises(ActionValidationError, match="deny_unknown_fields"):
                await submit_actions(
                    client,
                    [{"kind": "spot_trade", "node_id": "earth", "commodity": "lox", "delta_tonnes": 10.0, "bogus": 1}],
                )
            assert len(seen_requests) == req_count_before

            # API error redacts any echoed bearer token
            with pytest.raises(SpaceRaceAPIError) as exc_info:
                await client.get_whoami()
            assert exc_info.value.is_two_plane_forbidden
            assert secret_token not in str(exc_info.value)
            assert "sr-<REDACTED>" in str(exc_info.value)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())
    assert secret_token not in caplog.text
    assert secret_token not in redact_secrets(f"Authorization: Bearer {secret_token} ?ticket=wst-abc123")


def test_site_gate_status_unlock_and_error() -> None:
    unlocked = {"ok": False}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/gate/status":
            return httpx.Response(200, json={"site_password_enabled": True, "unlocked": unlocked["ok"]})
        if req.url.path == "/v1/gate/unlock":
            body = json.loads(req.content)
            if body.get("password") == "preview-secret":
                unlocked["ok"] = True
                return httpx.Response(
                    200,
                    json={"ok": True},
                    headers={"Set-Cookie": "sr_gate=cookie_val_xyz; Path=/; HttpOnly"},
                )
            return httpx.Response(401, json={"error": "invalid_gate_password"})
        if req.url.path == "/v1/catalog":
            if "sr_gate=cookie_val_xyz" in req.headers.get("cookie", ""):
                return httpx.Response(200, json={"modules": list(MODULES)})
            return httpx.Response(
                401,
                json={"error": "site_gate_required", "site_password_enabled": True},
            )
        return httpx.Response(404)

    async def scenario() -> None:
        # 1. Without gate_password -> raises SiteGateError
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http1:
            c1 = SpaceRaceClient("https://sim.example.test", http_client=http1)
            status = await c1.get_gate_status()
            assert status["site_password_enabled"] is True
            with pytest.raises(SiteGateError):
                await c1.get_catalog()
            with pytest.raises(SiteGateError):
                await c1.unlock_gate("wrong-pass")

        # 2. With gate_password -> auto-unlocks via /v1/gate/unlock and replays with sr_gate cookie
        unlocked["ok"] = False
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http2:
            c2 = SpaceRaceClient(
                "https://sim.example.test",
                gate_password="preview-secret",
                http_client=http2,
            )
            cat = await c2.get_catalog()
            assert len(cat["modules"]) == 27

    asyncio.run(scenario())


def test_http_safe_vs_unsafe_retry_matrix() -> None:
    counts: Dict[str, int] = {}
    sleeps: List[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        counts[path] = counts.get(path, 0) + 1
        n = counts[path]
        if path == "/v1/company/whoami":
            if n == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "1"},
                    json={"error": "rate_limited", "retry_after_seconds": 1},
                )
            if n == 2:
                return httpx.Response(503, json={"error": "temporarily_unavailable"})
            return httpx.Response(200, json={"company_id": "co_1", "cash_usd": 4000000.0})
        if path == "/v1/company/ws-ticket":
            if n == 1:
                return httpx.Response(502, json={"error": "bad_gateway"})
            return httpx.Response(200, json={"ok": True, "ticket": "wst-retry-ok", "expires_in_seconds": 60})
        if path == "/v1/company/actions":
            body = json.loads(req.content)
            if "idempotency_key" in body:
                if n == 1:
                    return httpx.Response(504, json={"error": "gateway_timeout"})
                return httpx.Response(200, json={"ok": True, "queued": 1, "deduplicated": False})
            return httpx.Response(503, json={"error": "server_reset"})
        if path in ("/v1/register", "/v1/company/test-stand/flight", "/v1/company/test-stand/autonomy"):
            return httpx.Response(503, json={"error": "worker_timeout"})
        return httpx.Response(404)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            client = SpaceRaceClient(
                "https://sim.example.test",
                token="sr-tok-1",
                http_client=mock_http,
                sleep_fn=fake_sleep,
            )
            # Safe GET retries on 429 (respecting Retry-After=1.0) and 503 (0.8s)
            who = await client.get_whoami()
            assert who["company_id"] == "co_1"
            assert counts["/v1/company/whoami"] == 3
            assert sleeps[:2] == [1.0, 0.8]

            # Safe POST /v1/company/ws-ticket retries
            tkt = await client.mint_ws_ticket()
            assert tkt.ticket == "wst-retry-ok"
            assert "wst-retry-ok" not in repr(tkt)
            assert counts["/v1/company/ws-ticket"] == 2

            # Safe POST /v1/company/actions WITH idempotency_key retries
            res = await client.post_actions(
                [{"kind": "repay_credit", "amount": 100.0}],
                idempotency_key="idem-safe-1",
            )
            assert res["ok"] is True
            assert counts["/v1/company/actions"] == 2

            # UNSAFE POST /v1/company/actions WITHOUT idempotency_key MUST NOT retry
            counts["/v1/company/actions"] = 0
            with pytest.raises(SpaceRaceAPIError) as exc_act:
                await client.post_actions([{"kind": "repay_credit", "amount": 100.0}])
            assert exc_act.value.status_code == 503
            assert counts["/v1/company/actions"] == 1

            # UNSAFE POST /v1/register MUST NOT retry
            with pytest.raises(SpaceRaceAPIError):
                await client.register("X", "x@x.dev", ["A"])
            assert counts["/v1/register"] == 1

            # UNSAFE metered test stands MUST NOT retry
            with pytest.raises(SpaceRaceAPIError):
                await client.run_flight_test_stand({"blueprint_id": "bp_1", "phase": "ascent", "script": "pass"})
            assert counts["/v1/company/test-stand/flight"] == 1

            with pytest.raises(SpaceRaceAPIError):
                await client.run_autonomy_test_stand({"scenario": "lunar_night", "code": "pass"})
            assert counts["/v1/company/test-stand/autonomy"] == 1

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3. WebSocket Reconnect/Resume State Machine & SQLite WAL Store Tests
# ---------------------------------------------------------------------------


class _FakeWS:
    def __init__(self, frames: List[Dict[str, Any]], fail_after: Optional[Exception] = None) -> None:
        self._frames = list(frames)
        self._fail_after = fail_after

    async def __aenter__(self) -> "_FakeWS":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def __aiter__(self) -> "_FakeWS":
        self._idx = 0
        return self

    async def __anext__(self) -> str:
        if self._idx < len(self._frames):
            item = self._frames[self._idx]
            self._idx += 1
            return json.dumps(item)
        if self._fail_after is not None:
            exc = self._fail_after
            self._fail_after = None
            raise exc
        raise StopAsyncIteration


def _sample_all_nine_packets(start_seq: int = 1, tick: int = 813) -> List[Dict[str, Any]]:
    return [
        {
            "seq": start_seq,
            "tick": tick,
            "kind": "action_receipt",
            "data": {
                "company_id": "co-1",
                "ok": True,
                "summary": "Launched asm_starter_lifter_1 -> leo_return",
                "created_id": "tr-9f2a",
                "tick": tick,
            },
        },
        {
            "seq": start_seq + 1,
            "tick": tick,
            "kind": "command_queued",
            "data": {
                "command_id": "cmd-0041",
                "target_node": "shackleton_rim",
                "queued_tick": tick,
                "queued_for_pass_tick": tick + 2,
                "execute_tick": tick + 3,
            },
        },
        {
            "seq": start_seq + 2,
            "tick": tick,
            "kind": "telemetry_pulse",
            "data": {
                "tick": tick,
                "cash": 3421850.5,
                "credit_debt": 0.0,
                "beamed_power_revenue_usd": 12480.0,
                "orbital_compute_revenue_usd": 0.0,
                "home_spaceport_id": "earth_kourou",
                "in_transit_count": 1,
                "command_queue_len": 1,
                "assemblies": [{"assembly_id": "asm-001", "node_id": "leo_return", "link_tier": "high_gain_pass"}],
            },
        },
        {
            "seq": start_seq + 3,
            "tick": tick,
            "kind": "recon_geoscan",
            "data": {
                "body_id": "moon",
                "pass_bandwidth_kbps": 148200.0,
                "cells_count": 1,
                "cells": [
                    {
                        "body_id": "moon",
                        "lat_deg": -89.4,
                        "lon_deg": 122.0,
                        "scanned_tick": tick - 1,
                        "noise_sigma": 0.08,
                        "grades": {"water_ice": 0.062, "regolith": 0.91},
                        "terrain_slope_deg": 6.4,
                        "boulder_hazard": 0.14,
                        "horizon_sun_mask": 0.86,
                        "co2_atm_available": False,
                    }
                ],
            },
        },
        {
            "seq": start_seq + 4,
            "tick": tick,
            "kind": "assay_discovery",
            "data": {
                "node_id": "shackleton_rim",
                "survey_level": 2,
                "direct_survey": True,
                "revealed_deposits": {"water_ice": 0.058, "regolith": 0.92},
                "discovered_quirk": "polar_perpetual_ridge",
            },
        },
        {
            "seq": start_seq + 5,
            "tick": tick,
            "kind": "flight_playback",
            "data": {
                "id": "flt-0089",
                "tick": tick,
                "company_id": "co-1",
                "assembly_id": "asm_starter_lifter_1",
                "assembly_label": "Starter Lifter Mk-I",
                "body_id": "earth",
                "from_node": "earth_kourou",
                "to_node": "leo_return",
                "phase": "ascent",
                "outcome": "success",
                "diagnostic": "Orbit achieved at T+476.5s",
                "flight_time_s": 476.5,
                "peak_q_pa": 31200.0,
                "peak_mach": 24.3,
                "peak_g_load": 4.1,
                "peak_heat_wm2": 8400.0,
                "achieved_apoapsis_m": 224800.0,
                "achieved_periapsis_m": 162400.0,
                "booster_recovered": True,
                "delta_v_expended_ms": 9140.0,
            },
        },
        {
            "seq": start_seq + 6,
            "tick": tick,
            "kind": "order_fill",
            "data": {
                "id": "trd-1024",
                "tick": tick,
                "node_id": "llo_depot",
                "commodity": "lox",
                "buyer_id": "co-1",
                "seller_id": "co-2",
                "price": 1280.0,
                "quantity": 12.5,
            },
        },
        {
            "seq": start_seq + 7,
            "tick": tick,
            "kind": "event",
            "data": {
                "tick": tick,
                "company_id": "co-1",
                "severity": "warning",
                "category": "thermal_runaway",
                "message": "Assembly asm-004 exceeded 395 K",
            },
        },
        {
            "seq": start_seq + 8,
            "tick": tick,
            "kind": "dm_received",
            "data": {
                "id": "msg-512",
                "tick": tick,
                "sender_id": "co-2",
                "recipient_id": "co-1",
                "topic": "llo_lox_supply",
                "body": "Offering 40t LOX",
            },
        },
    ]


def test_store_wal_all_nine_packets_dedup_and_restart_durability(tmp_path: Path) -> None:
    db_file = tmp_path / "ground_segment.db"
    packets = _sample_all_nine_packets(start_seq=101, tick=813)

    store = SpaceRaceStore(db_file)
    assert store.journal_mode == "wal"
    assert store.last_cursor() == (0, 0)

    # Record all 9 packet kinds
    for raw in packets:
        pkt = parse_stream_frame(raw, stream_epoch=0)
        assert isinstance(pkt, StreamPacket)
        assert store.record_packet(pkt) is True

    # Re-recording duplicates in same epoch is idempotent
    for raw in packets:
        assert store.record_packet(raw, stream_epoch=0) is False

    assert store.last_cursor() == (0, 109)

    # Record explicit company state + market snapshots
    store.record_company_state(
        {"tick": 813, "company_id": "co-1", "cash_usd": 3421850.5, "assemblies": [{"id": "asm-001"}]},
        source="state",
    )
    store.record_market_snapshot("macro", {"tick": 813, "clearing_fee_bps": 50})
    store.record_market_snapshot(
        "orderbook",
        {"tick": 813, "orders": [{"id": "o1"}]},
        node_id="llo_depot",
        commodity="lox",
    )

    # Same seq under a new stream_epoch=1 is stored distinctly (zero collision)
    store.reset_cursor(1, reason="server_restart")
    assert store.last_cursor() == (1, 0)
    assert store.record_packet(packets[0], stream_epoch=1) is True
    assert store.last_cursor() == (1, 101)
    store.close()

    # Reopen from disk to prove WAL durability across restarts
    reopened = SpaceRaceStore(db_file)
    try:
        assert reopened.last_cursor() == (1, 101)
        stats = reopened.summary_stats()
        assert stats["journal_mode"] == "wal"
        assert stats["total_packets"] == 10
        assert stats["action_receipts_count"] == 3  # action_receipt + command_queued + epoch1 action_receipt
        assert stats["flight_playbacks_count"] == 1
        assert stats["geoscan_cells_count"] == 1
        assert stats["assay_discoveries_count"] == 1
        assert stats["events_count"] == 1
        assert stats["order_fills_count"] == 1
        assert stats["direct_messages_count"] == 1
        assert stats["company_state_snapshots_count"] == 2  # telemetry_pulse + state
        assert stats["market_snapshots_count"] == 2
        assert stats["epoch_transitions_count"] == 1

        recent = reopened.get_recent_packets(limit=20)
        assert len(recent) == 10
        receipts = reopened.get_receipts(created_id="tr-9f2a")
        assert len(receipts) == 2 and receipts[0]["ok"] is True
        queued = reopened.get_receipts(command_id="cmd-0041")
        assert len(queued) == 1 and queued[0]["target_node"] == "shackleton_rim"
        flights = reopened.get_flight_playbacks(assembly_id="asm_starter_lifter_1")
        assert len(flights) == 1 and flights[0]["achieved_periapsis_m"] == 162400.0
        assays = reopened.get_assay_discoveries(node_id="shackleton_rim")
        assert len(assays) == 1 and assays[0]["discovered_quirk"] == "polar_perpetual_ridge"
        cells = reopened.get_geoscan_cells(body_id="moon")
        assert len(cells) == 1 and cells[0]["grades"]["water_ice"] == 0.062
        events = reopened.get_events(severity="warning")
        assert len(events) == 1 and events[0]["category"] == "thermal_runaway"
        fills = reopened.get_order_fills(node_id="llo_depot", commodity="lox")
        assert len(fills) == 1 and fills[0]["price"] == 1280.0
        dms = reopened.get_direct_messages(sender_id="co-2")
        assert len(dms) == 1 and dms[0]["topic"] == "llo_lox_supply"

        latest_state = reopened.get_latest_state()
        assert latest_state is not None
        assert latest_state["_snapshot_source"] == "state"
        assert latest_state["cash_usd"] == 3421850.5

        latest_macro = reopened.get_latest_market_snapshot("macro")
        assert latest_macro is not None and latest_macro["data"]["clearing_fee_bps"] == 50
    finally:
        reopened.close()


def test_ws_reconnect_lag_backfill_and_epoch_reset_state_machine(tmp_path: Path) -> None:
    """End-to-end mock WS + HTTP test exercising:
    1. Fresh ticket minting (wst-...) without sr-... in WS URL
    2. Normal streaming -> disconnect -> backoff -> resume with after_seq=<last_seq>
    3. stream_lagged -> multi-page HTTP GET /v1/company/stream backfill & dedup
    4. hello epoch change -> reset_cursor + cold-recovery GET /v1/company/state + replay
    """
    db_file = tmp_path / "ws_state_machine.db"
    store = SpaceRaceStore(db_file)
    secret_token = "sr-live-secret-do-not-put-in-ws-url"
    ticket_num = {"n": 0}
    ws_urls_opened: List[str] = []
    sleeps: List[float] = []
    state_pulls = {"n": 0}
    lagged_seen: List[StreamLaggedFrame] = []
    gaps_seen: List[Tuple[int, int]] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def http_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/company/ws-ticket":
            ticket_num["n"] += 1
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "ticket": f"wst-ticket-{ticket_num['n']}",
                    "expires_in_seconds": 60,
                    "scope": "team:co-1",
                },
            )
        if req.url.path == "/v1/company/stream":
            after = int(req.url.params.get("after_seq", "0"))
            # During epoch 0 lag backfill: seq 3..4 (has_more=True), then seq 5 (has_more=False)
            if ticket_num["n"] <= 2:
                if after == 2:
                    return httpx.Response(
                        200,
                        json={
                            "company_id": "co-1",
                            "current_tick": 105,
                            "stream_epoch": 0,
                            "retention_window_ticks": 16,
                            "min_available_seq": 1,
                            "latest_seq": 5,
                            "has_more": True,
                            "packets": [
                                {"seq": 3, "tick": 103, "kind": "event", "data": {"severity": "info", "message": "bf-3"}},
                                {"seq": 4, "tick": 104, "kind": "event", "data": {"severity": "info", "message": "bf-4"}},
                            ],
                        },
                    )
                if after == 4:
                    return httpx.Response(
                        200,
                        json={
                            "company_id": "co-1",
                            "current_tick": 105,
                            "stream_epoch": 0,
                            "retention_window_ticks": 16,
                            "min_available_seq": 1,
                            "latest_seq": 5,
                            "has_more": False,
                            "packets": [
                                {"seq": 5, "tick": 105, "kind": "event", "data": {"severity": "info", "message": "bf-5"}},
                            ],
                        },
                    )
            # During epoch 1 reset replay from after_seq=0
            return httpx.Response(
                200,
                json={
                    "company_id": "co-1",
                    "current_tick": 1,
                    "stream_epoch": 1,
                    "retention_window_ticks": 16,
                    "min_available_seq": 1,
                    "latest_seq": 1,
                    "has_more": False,
                    "packets": [
                        {
                            "seq": 1,
                            "tick": 1,
                            "kind": "telemetry_pulse",
                            "data": {"tick": 1, "cash": 4000000.0},
                        }
                    ],
                },
            )
        if req.url.path == "/v1/company/state":
            state_pulls["n"] += 1
            return httpx.Response(
                200,
                json={"tick": 1, "company_id": "co-1", "cash_usd": 4000000.0, "assemblies": []},
            )
        return httpx.Response(404)

    # Three sequential WS sessions:
    # Session 1: epoch 0, seq 1..2 then drops abruptly
    # Session 2: resumes with after_seq=2, gets buffer eviction notice + stream_lagged (backfills 3..5) + duplicate 5 + live 6, then clean EOF
    # Session 3: hello with stream_epoch=1 (epoch reset!) -> cold resync + HTTP replay seq 1 + live seq 2
    sessions = [
        _FakeWS(
            [
                {"kind": "hello", "stream_epoch": 0, "latest_seq": 2, "min_available_seq": 1, "retention_window_ticks": 16},
                {"seq": 1, "tick": 101, "kind": "telemetry_pulse", "data": {"tick": 101, "cash": 3999000.0}},
                {"seq": 2, "tick": 102, "kind": "action_receipt", "data": {"ok": True, "summary": "fueled", "tick": 102}},
            ],
            fail_after=ConnectionResetError("simulated socket drop"),
        ),
        _FakeWS(
            [
                {
                    "kind": "hello",
                    "stream_epoch": 0,
                    "latest_seq": 6,
                    "min_available_seq": 2,
                    "retention_window_ticks": 16,
                    "buffer_evicted_before_seq": 2,
                },
                {"kind": "stream_lagged", "skipped": 3, "latest_seq": 5, "min_available_seq": 2, "hint": "backfill"},
                # Duplicate seq=5 after backfill must be ignored
                {"seq": 5, "tick": 105, "kind": "event", "data": {"severity": "info", "message": "bf-5"}},
                {"seq": 6, "tick": 106, "kind": "event", "data": {"severity": "info", "message": "live-6"}},
            ]
        ),
        _FakeWS(
            [
                {"kind": "hello", "stream_epoch": 1, "latest_seq": 2, "min_available_seq": 1, "retention_window_ticks": 16},
                # Duplicate seq=1 after epoch reset replay must be ignored
                {"seq": 1, "tick": 1, "kind": "telemetry_pulse", "data": {"tick": 1, "cash": 4000000.0}},
                {"seq": 2, "tick": 2, "kind": "action_receipt", "data": {"ok": True, "summary": "post-reset", "tick": 2}},
            ]
        ),
    ]
    sess_idx = {"i": 0}

    def fake_ws_connect(url: str, **kwargs: Any) -> _FakeWS:
        ws_urls_opened.append(url)
        idx = sess_idx["i"]
        sess_idx["i"] += 1
        return sessions[idx]

    async def scenario() -> List[StreamPacket]:
        received: List[StreamPacket] = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as mock_http:
            client = SpaceRaceClient(
                "https://sim.example.test",
                token=secret_token,
                http_client=mock_http,
                ws_connect_fn=fake_ws_connect,
                sleep_fn=fake_sleep,
            )
            ingestor = StreamIngestor(client, store)
            count = await ingestor.run(
                max_reconnects=2,  # 3 total sessions (initial + 2 reconnects)
                resync_on_reset=True,
                on_packet=lambda p: received.append(p),
                on_lagged=lambda f: lagged_seen.append(f),
                on_gap=lambda h, s: gaps_seen.append((h.buffer_evicted_before_seq or 0, s)),
            )
            assert count == len(received)
        return received

    try:
        packets = asyncio.run(scenario())

        # Verify zero bearer token leak in WS URLs and proper ticket + after_seq progression
        assert len(ws_urls_opened) == 3
        for u in ws_urls_opened:
            assert secret_token not in u
            assert u.startswith("wss://sim.example.test/ws/company/stream?")
        q0 = parse_qs(urlsplit(ws_urls_opened[0]).query)
        q1 = parse_qs(urlsplit(ws_urls_opened[1]).query)
        q2 = parse_qs(urlsplit(ws_urls_opened[2]).query)
        assert q0["ticket"] == ["wst-ticket-1"] and q0["after_seq"] == ["0"]
        assert q1["ticket"] == ["wst-ticket-2"] and q1["after_seq"] == ["2"]
        assert q2["ticket"] == ["wst-ticket-3"] and q2["after_seq"] == ["6"]

        # Exact ordered deduplicated packet stream across epoch 0 (seq 1..6) and epoch 1 (seq 1..2)
        assert [(p.stream_epoch, p.seq) for p in packets] == [
            (0, 1),
            (0, 2),
            (0, 3),
            (0, 4),
            (0, 5),
            (0, 6),
            (1, 1),
            (1, 2),
        ]
        assert len(lagged_seen) == 1 and lagged_seen[0].skipped == 3
        assert gaps_seen == [(2, 2)]
        assert state_pulls["n"] == 1
        assert sleeps == [0.5, 0.5]  # Backoff resets after each successful WS session

        # Verify SQLite WAL state matches every single packet and epoch transition
        assert store.last_cursor() == (1, 2)
        stats = store.summary_stats()
        assert stats["total_packets"] == 8
        assert stats["epoch_transitions_count"] == 1
        assert store.get_latest_state(source="state")["cash_usd"] == 4000000.0
    finally:
        store.close()


def test_ws_capped_backoff_seq_rewind_and_ingestor_backfill_once(tmp_path: Path) -> None:
    db_file = tmp_path / "backoff_rewind.db"
    store = SpaceRaceStore(db_file)
    # Seed store at epoch=0, seq=50
    store.record_packet({"seq": 50, "tick": 500, "kind": "event", "data": {"message": "old"}}, stream_epoch=0)
    assert store.last_cursor() == (0, 50)

    sleeps: List[float] = []
    attempts = {"n": 0}
    resync_calls = {"n": 0}

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def http_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/company/ws-ticket":
            return httpx.Response(200, json={"ok": True, "ticket": "wst-bf-1", "expires_in_seconds": 60})
        if req.url.path == "/v1/company/state":
            resync_calls["n"] += 1
            return httpx.Response(200, json={"tick": 5, "company_id": "co-1", "cash_usd": 4000000.0})
        if req.url.path == "/v1/company/stream":
            after = int(req.url.params.get("after_seq", "0"))
            if after == 0:
                return httpx.Response(
                    200,
                    json={
                        "company_id": "co-1",
                        "current_tick": 5,
                        "stream_epoch": 0,
                        "retention_window_ticks": 16,
                        "min_available_seq": 1,
                        "latest_seq": 2,
                        "has_more": False,
                        "packets": [
                            {"seq": 1, "tick": 4, "kind": "event", "data": {"message": "rewound-1"}},
                            {"seq": 2, "tick": 5, "kind": "event", "data": {"message": "rewound-2"}},
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "company_id": "co-1",
                    "current_tick": 6,
                    "stream_epoch": 0,
                    "retention_window_ticks": 16,
                    "min_available_seq": 1,
                    "latest_seq": 3,
                    "has_more": False,
                    "packets": [
                        {"seq": 3, "tick": 6, "kind": "event", "data": {"message": "http-only-3"}},
                    ],
                },
            )
        return httpx.Response(404)

    def fake_ws_connect(url: str, **kwargs: Any) -> _FakeWS:
        attempts["n"] += 1
        # Fail first 5 attempts to verify capped exponential backoff [0.5, 1.0, 2.0, 5.0, 5.0]
        if attempts["n"] <= 5:
            raise ConnectionError("server restarting")
        # Attempt 6 succeeds with same epoch=0 but latest_seq=2 < stored_seq=50 (seq rewind!)
        return _FakeWS(
            [
                {"kind": "hello", "stream_epoch": 0, "latest_seq": 2, "min_available_seq": 1, "retention_window_ticks": 16},
            ]
        )

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(http_handler)) as mock_http:
            client = SpaceRaceClient(
                "http://127.0.0.1:8000",
                token="sr-local-test",
                http_client=mock_http,
                ws_connect_fn=fake_ws_connect,
                sleep_fn=fake_sleep,
            )
            assert client.ws_base_url == "ws://127.0.0.1:8000"
            ingestor = StreamIngestor(client, store)
            ingested = await ingestor.run(max_reconnects=5, resync_on_reset=True)
            assert ingested == 2
            assert sleeps == [0.5, 1.0, 2.0, 5.0, 5.0]
            assert resync_calls["n"] == 1
            assert store.last_cursor() == (0, 2)

            # One-shot HTTP backfill picks up seq=3 cleanly
            added = await ingestor.backfill_once()
            assert added == 1
            assert store.last_cursor() == (0, 3)

    try:
        asyncio.run(scenario())
    finally:
        store.close()


def test_additional_endpoints_and_extra_validation_guards() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if p == "/v1/health":
            return httpx.Response(200, json={"status": "ok", "tick": 10})
        if p == "/metrics":
            if req.headers.get("accept") == "text/plain":
                return httpx.Response(200, text="spacerace_tick 10\n")
            return httpx.Response(200, json={"tick_ms_p50": 4.2})
        if p == "/v1/event":
            return httpx.Response(200, json={"retention_window_ticks": 16})
        if p == "/v1/openapi.json":
            return httpx.Response(200, json={"openapi": "3.1.0"})
        if p == "/v1/schema":
            return httpx.Response(200, json={"actions": 48})
        if p == "/v1/rfps":
            return httpx.Response(200, json={"rfps": []})
        if p == "/v1/p2p/listings":
            return httpx.Response(200, json={"listings": []})
        if p == "/v1/p2p/contracts":
            return httpx.Response(200, json={"contracts": []})
        if p == "/v1/comms":
            return httpx.Response(200, json={"since_tick": req.url.params.get("since_tick"), "messages": []})
        if p == "/v1/company/events":
            return httpx.Response(200, json={"since_tick": req.url.params.get("since_tick"), "events": []})
        if p == "/v1/company/telemetry":
            return httpx.Response(200, json={"compact": req.url.params.get("compact") == "1"})
        if p == "/v1/company/test-stand/flight":
            return httpx.Response(402, json={"error": "insufficient_funds", "detail": "need $2000"})
        if p == "/v1/company/test-stand/autonomy":
            return httpx.Response(400, json={"error": "compile_error", "detail": "disallowed syntax at line 1"})
        return httpx.Response(404)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            async with SpaceRaceClient(
                "https://sim.example.test",
                token="custom-non-sr-secret",
                auth_mode="api_key",
                source="custom",
                http_client=mock_http,
            ) as client:
                assert (await client.get_health())["tick"] == 10
                assert "spacerace_tick" in str(await client.get_metrics(prometheus=True))
                assert (await client.get_metrics())["tick_ms_p50"] == 4.2
                assert (await client.get_event())["retention_window_ticks"] == 16
                assert (await client.get_openapi())["openapi"] == "3.1.0"
                assert (await client.get_schema())["actions"] == 48
                assert (await client.get_rfps())["rfps"] == []
                assert (await client.get_p2p_listings())["listings"] == []
                assert (await client.get_p2p_contracts())["contracts"] == []
                assert (await client.get_comms(since_tick=5))["since_tick"] == "5"
                assert (await client.get_company_events(since_tick=5))["since_tick"] == "5"
                assert (await client.get_company_telemetry(compact=True))["compact"] is True
                assert (await client.get_company_telemetry(compact=False))["compact"] is False

                with pytest.raises(SpaceRaceAPIError) as exc_402:
                    await client.run_flight_test_stand({"blueprint_id": "bp", "phase": "ascent", "script": "pass"})
                assert exc_402.value.is_insufficient_funds

                with pytest.raises(SpaceRaceAPIError) as exc_compile:
                    await client.run_autonomy_test_stand({"scenario": "lunar_night", "code": "x is None"})
                assert exc_compile.value.is_compile_error

    asyncio.run(scenario())

    # Extra action validation edge cases
    with pytest.raises(ActionValidationError):
        validate_action({"kind": "build_assembly", "blueprint_id": "bp1", "node_id": "earth", "label": "x" * 65})
    with pytest.raises(ActionValidationError):
        validate_action(
            {
                "kind": "buy_depot_fuel",
                "spacecraft_id": "asm-1",
                "depot_assembly_id": "asm-2",
                "propellant": "regolith",  # not a propellant
                "max_unit_price": 100.0,
            }
        )
    with pytest.raises(ActionValidationError):
        validate_action(
            {
                "kind": "post_market_order",
                "node_id": "llo_depot",
                "commodity": "lox",
                "side": "buy",
                "limit_price": 1000.0,
                "quantity": 500.1,  # exceeds 500 t cap
            }
        )
    with pytest.raises(ActionValidationError):
        validate_action(
            {
                "kind": "post_market_order",
                "node_id": "llo_depot",
                "commodity": "lox",
                "side": "buy",
                "limit_price": 1000.0,
                "quantity": 10.0,
                "ttl_ticks": 1001,
            }
        )
    with pytest.raises(ActionValidationError):
        validate_action(
            {
                "kind": "launch_transit",
                "assembly_id": "asm-1",
                "destination_node": "leo_return",
                "entry_fpa_deg": 0.0,  # must be -89..-0.1
            }
        )
    with pytest.raises(ActionValidationError):
        validate_action(
            {
                "kind": "scan_surface_swathe",
                "assembly_id": "asm-1",
                "body_id": "moon",
                "center_lat_deg": 0.0,
                "center_lon_deg": 0.0,
                "radius_deg": 30.0,  # cap is 25.0
            }
        )
    with pytest.raises(ActionValidationError):
        validate_action(
            {
                "kind": "design_parametric_vehicle",
                "name": "BadShield",
                "heatshield": {"diameter_m": 4.0, "ablator_mass_t": 1.0, "lift_to_drag": 0.9, "has_chutes": True},
            }
        )


def test_dsn_token_bucket_and_resync_on_gap(tmp_path: Path) -> None:
    now_clock = [100.0]
    bucket = DsnTokenBucket(
        tick_seconds=1.0,
        jitter_ratio=0.1,
        now_fn=lambda: now_clock[0],
        rand_fn=lambda: 0.5,
    )
    # 1 full / 32 ticks
    assert bucket.try_acquire("full", current_tick=10) == (True, 0.0)
    ok_full, wait_full = bucket.try_acquire("full", current_tick=20)
    assert ok_full is False and wait_full > 0.0
    assert bucket.try_acquire("full", current_tick=42) == (True, 0.0)

    # 2 compact / 16 ticks
    assert bucket.try_acquire("compact", current_tick=10) == (True, 0.0)
    assert bucket.try_acquire("compact", current_tick=12) == (True, 0.0)
    ok_cmp, wait_cmp = bucket.try_acquire("compact", current_tick=14)
    assert ok_cmp is False and wait_cmp > 0.0
    assert bucket.try_acquire("compact", current_tick=27) == (True, 0.0)

    # 429 retry_after_ticks blocks until cooldown expires + jittered backoff
    delay = bucket.record_rate_limit("compact", current_tick=30, retry_after_ticks=5)
    assert delay >= 5.0
    assert bucket.try_acquire("compact", current_tick=32)[0] is False
    now_clock[0] += 6.0
    assert bucket.try_acquire("compact", current_tick=35) == (True, 0.0)

    # resync_on_gap=True triggers DSN-gated compact fallback when full bucket is exhausted
    db_file = tmp_path / "gap_resync.db"
    store = SpaceRaceStore(db_file)
    store.record_packet({"seq": 2, "tick": 5, "kind": "event", "data": {"message": "before-gap"}}, stream_epoch=0)

    calls: List[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path + ("?" + req.url.query.decode() if req.url.query else ""))
        if req.url.path == "/v1/company/ws-ticket":
            return httpx.Response(200, json={"ok": True, "ticket": "wst-gap", "expires_in_seconds": 60})
        if req.url.path == "/v1/company/state":
            return httpx.Response(200, json={"tick": 20, "cash_usd": 4_100_000.0, "home_spaceport_id": "earth_kourou"})
        if req.url.path == "/v1/company/telemetry":
            return httpx.Response(
                200,
                json={"tick": 20, "cash": 4_200_000.0, "home_spaceport_id": "earth_kourou", "assemblies": []},
            )
        return httpx.Response(404)

    def ws_connect(url: str, **kwargs: Any) -> _FakeWS:
        return _FakeWS(
            [
                {
                    "kind": "hello",
                    "stream_epoch": 0,
                    "current_tick": 20,
                    "latest_seq": 12,
                    "min_available_seq": 10,
                    "buffer_evicted_before_seq": 10,
                },
                {"seq": 12, "tick": 20, "kind": "event", "data": {"message": "after-gap"}},
            ]
        )

    async def _run() -> int:
        resync_bucket = DsnTokenBucket(tick_seconds=1.0, jitter_ratio=0.0, now_fn=lambda: 100.0)
        # Pre-consume full quota so resync_on_gap falls back to compact telemetry without blocking
        assert resync_bucket.try_acquire("full", current_tick=20) == (True, 0.0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            client = SpaceRaceClient(
                "https://sim.example.test",
                token="sr-gap",
                http_client=mock_http,
                ws_connect_fn=ws_connect,
            )
            ingestor = StreamIngestor(client, store)
            n = await ingestor.run(
                max_reconnects=0,
                resync_on_gap=True,
                dsn_bucket=resync_bucket,
            )
            await asyncio.sleep(0.05)
        return n

    try:
        assert asyncio.run(_run()) == 1
        assert "/v1/company/telemetry?compact=1" in calls
        assert "/v1/company/state" not in calls
        snap = store.get_latest_state(source="telemetry_compact")
        assert snap is not None and snap["cash"] == 4_200_000.0
    finally:
        store.close()


def test_store_poison_pill_on_packet_isolation_merged_state_cache_backup_and_epoch_pk(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    db_file = tmp_path / "resilience.db"
    store = SpaceRaceStore(db_file, summary_cache_ttl_s=10.0)

    try:
        # 1. recon_geoscan poison-pill isolation (1 bad cell + 1 good cell)
        with caplog.at_level(logging.WARNING):
            inserted = store.record_packet(
                {
                    "seq": 1,
                    "tick": 10,
                    "kind": "recon_geoscan",
                    "data": {
                        "body_id": "moon",
                        "cells": [
                            {"body_id": "moon", "lat_deg": "BAD_FLOAT", "lon_deg": 10.0},
                            {"body_id": "moon", "lat_deg": -89.4, "lon_deg": 122.0, "grades": {"water_ice": 0.08}},
                        ],
                    },
                },
                stream_epoch=0,
            )
        assert inserted is True
        cells = store.get_geoscan_cells(body_id="moon")
        assert len(cells) == 1 and cells[0]["grades"]["water_ice"] == 0.08
        assert "malformed recon_geoscan" in caplog.text.lower()

        # 2. summary_stats() caching + immediate write invalidation
        s1 = store.summary_stats()
        assert s1["total_packets"] == 1
        assert store._summary_cache is not None
        # Second call hits cache while TTL active
        s1_cached = store.summary_stats()
        assert s1_cached["total_packets"] == 1
        # Writes immediately invalidate cache
        store.record_market_snapshot("macro", {"tick": 10, "clearing_fee_bps": 50})
        assert store._summary_cache is None
        s2 = store.summary_stats()
        assert s2["market_snapshots_count"] == 1

        # 3. get_merged_company_state() preserves static base fields across telemetry_pulse ticks
        store.record_company_state(
            {
                "tick": 10,
                "company_id": "co-1",
                "cash_usd": 4_000_000.0,
                "home_spaceport_id": "earth_kourou",
                "home_spaceport": {"id": "earth_kourou", "lat_deg": 5.24, "weather": {"clearance": "clear"}},
                "inventories": {"earth_kourou": {"lox": 500.0}},
                "blueprints": [{"blueprint_id": "bp-1"}],
                "kits": [{"kit_id": "kit-1"}],
                "assemblies": [
                    {
                        "assembly_id": "asm-1",
                        "frame": "frame_launcher",
                        "node_id": "earth_kourou",
                        "fuel_t": 0.0,
                    }
                ],
            },
            source="state",
        )
        store.record_packet(
            {
                "seq": 2,
                "tick": 11,
                "kind": "telemetry_pulse",
                "data": {
                    "tick": 11,
                    "cash": 3_850_000.0,
                    "home_weather": {"clearance": "scrub"},
                    "assemblies": [{"assembly_id": "asm-1", "fuel_t": 410.0, "link_tier": "high_gain_pass"}],
                },
            },
            stream_epoch=0,
        )
        merged = store.get_merged_company_state()
        assert merged is not None
        assert merged["tick"] == 11
        assert merged["cash_usd"] == 3_850_000.0
        assert merged["home_spaceport"]["lat_deg"] == 5.24
        assert merged["inventories"] == {"earth_kourou": {"lox": 500.0}}
        assert merged["kits"] == [{"kit_id": "kit-1"}]
        assert merged["home_weather"]["clearance"] == "scrub"
        assert merged["assemblies"][0]["frame"] == "frame_launcher"
        assert merged["assemblies"][0]["fuel_t"] == 410.0

        # 4. backup_to / restore_from_backup
        backup_path = tmp_path / "backups" / "snap.sqlite"
        store.backup_to(backup_path)
        assert backup_path.is_file() and backup_path.stat().st_size > 0
        restored_path = tmp_path / "restored" / "spacerace.sqlite"
        SpaceRaceStore.restore_from_backup(backup_path, restored_path)
        restored = SpaceRaceStore(restored_path)
        try:
            assert restored.last_cursor() == (0, 2)
            assert restored.get_merged_company_state()["cash_usd"] == 3_850_000.0
        finally:
            restored.close()
    finally:
        store.close()

    # Corrupt backup rejected cleanly
    bad_backup = tmp_path / "corrupt.sqlite"
    bad_backup.write_bytes(b"not-a-sqlite-file")
    with pytest.raises(sqlite3.DatabaseError):
        SpaceRaceStore.restore_from_backup(bad_backup, tmp_path / "bad_restore.sqlite")

    # 5. on_packet exception isolation in StreamIngestor.run
    iso_store = SpaceRaceStore(tmp_path / "on_packet_iso.db")
    seen_seqs: List[int] = []

    def bad_http(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/company/ws-ticket":
            return httpx.Response(200, json={"ok": True, "ticket": "wst-iso", "expires_in_seconds": 60})
        return httpx.Response(404)

    def iso_ws(url: str, **kwargs: Any) -> _FakeWS:
        return _FakeWS(
            [
                {"kind": "hello", "stream_epoch": 0, "latest_seq": 2, "min_available_seq": 1},
                {"seq": 1, "tick": 1, "kind": "event", "data": {"message": "first"}},
                {"seq": 2, "tick": 2, "kind": "event", "data": {"message": "second"}},
            ]
        )

    def flaky_callback(pkt: StreamPacket) -> None:
        seen_seqs.append(pkt.seq)
        if pkt.seq == 1:
            raise RuntimeError("transient callback failure")

    async def _run_iso() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_http)) as mock_http:
            client = SpaceRaceClient(
                "https://sim.example.test",
                token="sr-iso",
                http_client=mock_http,
                ws_connect_fn=iso_ws,
            )
            return await StreamIngestor(client, iso_store).run(max_reconnects=0, on_packet=flaky_callback)

    try:
        assert asyncio.run(_run_iso()) == 2
        assert seen_seqs == [1, 2]
        assert iso_store.last_cursor() == (0, 2)
    finally:
        iso_store.close()

    # 6. flight_playbacks (stream_epoch, flight_id) PK + legacy migration
    legacy_db = tmp_path / "legacy_flights.db"
    with sqlite3.connect(str(legacy_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE flight_playbacks (
                flight_id TEXT PRIMARY KEY,
                stream_epoch INTEGER NOT NULL,
                seq INTEGER NOT NULL,
                tick INTEGER NOT NULL,
                company_id TEXT,
                assembly_id TEXT,
                assembly_label TEXT,
                body_id TEXT,
                from_node TEXT,
                to_node TEXT,
                phase TEXT,
                outcome TEXT,
                diagnostic TEXT,
                flight_time_s REAL,
                peak_q_pa REAL,
                peak_mach REAL,
                peak_g_load REAL,
                peak_heat_wm2 REAL,
                achieved_apoapsis_m REAL,
                achieved_periapsis_m REAL,
                booster_recovered INTEGER,
                delta_v_expended_ms REAL,
                payload_json TEXT NOT NULL,
                received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO flight_playbacks (flight_id, stream_epoch, seq, tick, assembly_id, phase, outcome, payload_json)
            VALUES ('flt-shared', 0, 1, 10, 'asm-1', 'ascent', 'orbit_achieved', '{}');
            """
        )

    migrated = SpaceRaceStore(legacy_db)
    try:
        pk_info = migrated._conn.execute("PRAGMA table_info(flight_playbacks);").fetchall()
        pk_cols = {str(r["name"]) for r in pk_info if int(r["pk"] or 0) > 0}
        assert pk_cols == {"stream_epoch", "flight_id"}

        migrated.reset_cursor(1, reason="epoch_roll")
        assert migrated.record_packet(
            {
                "seq": 1,
                "tick": 1,
                "kind": "flight_playback",
                "data": {"id": "flt-shared", "tick": 1, "assembly_id": "asm-1", "phase": "ascent", "outcome": "rud"},
            },
            stream_epoch=1,
        )
        all_rows = migrated.get_flight_playbacks()
        assert len(all_rows) == 2
        active_rows = migrated.get_flight_playbacks(active_epoch_only=True)
        assert len(active_rows) == 1
        assert active_rows[0]["stream_epoch"] == 1
        assert active_rows[0]["outcome"] == "rud"
    finally:
        migrated.close()

