"""Offline unit, security, stdio, HTTP, and SpaceRaceStore compatibility tests
for the read-only SQLite WAL Space Race Telemetry MCP Server.
"""

from __future__ import annotations

import ast
import http.client
import io
import json
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from swarm_rocket.spacerace.ingestor import SpaceRaceStore
from swarm_rocket.spacerace.telemetry_mcp import (
    DEFAULT_MCP_PROTOCOL_VERSION,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    ERR_PARSE_ERROR,
    KNOWN_STORE_TABLES,
    SUCCESS_FLIGHT_OUTCOMES,
    ReadOnlyDatabaseError,
    ReadOnlyTelemetryDB,
    SQLValidationError,
    TelemetryMCPServer,
    build_readonly_sqlite_uri,
    redact_secrets,
    validate_readonly_sql,
)

EXPECTED_TOOLS = {
    "telemetry_summary",
    "query_packets",
    "query_receipts",
    "query_flight_playbacks",
    "query_sql_readonly",
    "query_missions",
    "query_events",
    "query_assays",
    "query_market_snapshots",
}


# ---------------------------------------------------------------------------
# Fixture: Populated SpaceRaceStore SQLite WAL Database (>16 ticks history)
# ---------------------------------------------------------------------------


def _populate_rich_store(db_path: Path) -> SpaceRaceStore:
    """Create a realistic WAL SpaceRaceStore spanning 30+ ticks and 2 epochs."""
    store = SpaceRaceStore(db_path)
    assert store.journal_mode == "wal"

    seq = 1
    # Populate 30 ticks (ticks 100..129) — well beyond the 16-tick server ring
    for tick in range(100, 130):
        store.record_packet(
            {
                "seq": seq,
                "tick": tick,
                "kind": "telemetry_pulse",
                "data": {
                    "tick": tick,
                    "cash": 3_000_000.0 + tick * 1000.0,
                    "credit_debt": 50_000.0,
                    "beamed_power_revenue_usd": 12_480.0 + (tick - 100) * 100.0,
                    "orbital_compute_revenue_usd": 4_200.0,
                    "home_spaceport_id": "earth_kourou",
                    "home_weather": {
                        "spaceport_id": "earth_kourou",
                        "wind_shear_ms": 11.4,
                        "clearance": "clear",
                    },
                    "in_transit_count": 2,
                    "command_queue_len": 1,
                    "assemblies": [
                        {
                            "assembly_id": "asm-001",
                            "label": "LEO-Shipyard-1",
                            "node_id": "leo_return",
                            "in_transit": False,
                            "link_tier": "high_gain_pass",
                            "health": 0.99,
                            "battery_kwh": 420.5,
                            "fuel_t": 18.25,
                            "bus_temp_k": 294.3,
                            "has_fault": False,
                        },
                        {
                            "assembly_id": "asm-002",
                            "label": "Luna-Rig-1",
                            "node_id": "shackleton_rim",
                            "in_transit": False,
                            "link_tier": "low_rate_beacon",
                            "alive": True,
                            "health_bucket": "degraded",
                            "fault_flag": True,
                        },
                        {
                            "assembly_id": "asm-003",
                            "label": "Farside-Miner",
                            "node_id": "farside_relay",
                            "in_transit": True,
                            "link_tier": "occluded_blackout",
                            "status": "blackout",
                        },
                    ],
                },
            },
            stream_epoch=0,
        )
        seq += 1

    # Action receipts: ok with idempotency_key + action_id, failed receipt, queued command
    store.record_packet(
        {
            "seq": seq,
            "tick": 110,
            "kind": "action_receipt",
            "data": {
                "company_id": "co-a1b2c3",
                "ok": True,
                "action_id": "act-launch-01",
                "idempotency_key": "idem-launch-110",
                "summary": "Launched asm_starter_lifter_1 -> leo_return",
                "created_id": "tr-9f2a",
                "tick": 110,
            },
        },
        stream_epoch=0,
    )
    seq += 1

    store.record_packet(
        {
            "seq": seq,
            "tick": 112,
            "kind": "action_receipt",
            "data": {
                "company_id": "co-a1b2c3",
                "ok": False,
                "action_id": "act-spot-02",
                "idempotency_key": "idem-spot-112",
                "summary": "Insufficient cash for spot_trade",
                "error": "insufficient_funds",
                "tick": 112,
            },
        },
        stream_epoch=0,
    )
    seq += 1

    store.record_packet(
        {
            "seq": seq,
            "tick": 115,
            "kind": "command_queued",
            "data": {
                "company_id": "co-a1b2c3",
                "command_id": "cmd-0041",
                "idempotency_key": "idem-cmd-115",
                "target_node": "shackleton_rim",
                "queued_tick": 115,
                "queued_for_pass_tick": 118,
                "execute_tick": 119,
            },
        },
        stream_epoch=0,
    )
    seq += 1

    # Successful flight playback with telemetry trace
    store.record_packet(
        {
            "seq": seq,
            "tick": 111,
            "kind": "flight_playback",
            "data": {
                "id": "flt-ok-01",
                "tick": 111,
                "company_id": "co-a1b2c3",
                "assembly_id": "asm_starter_lifter_1",
                "assembly_label": "Starter Lifter Mk-I",
                "body_id": "earth",
                "from_node": "earth_kourou",
                "to_node": "leo_return",
                "phase": "ascent",
                "outcome": "success",
                "diagnostic": "Orbit achieved at T+476.5s: 162.4 x 224.8 km",
                "flight_time_s": 476.5,
                "peak_q_pa": 31_200.0,
                "peak_mach": 24.3,
                "peak_g_load": 4.1,
                "peak_heat_wm2": 8_400.0,
                "achieved_apoapsis_m": 224_800.0,
                "achieved_periapsis_m": 162_400.0,
                "booster_recovered": True,
                "booster_touchdown_ms": 1.9,
                "booster_pad_error_m": 820.0,
                "delta_v_expended_ms": 9_140.0,
                "propellant_used_t": 491.2,
                "propellant_remaining_t": 28.8,
                "events": ["T+0s Liftoff", "T+148s Stage 1 sep", "T+476.5s SECO"],
                "telemetry": [{"t": i * 0.5, "alt_m": i * 2500.0} for i in range(40)],
                "booster_telemetry": [{"t": i * 0.5, "alt_m": 50000.0 - i * 1000.0} for i in range(15)],
            },
        },
        stream_epoch=0,
    )
    seq += 1

    # Failed / crashed flight playback for crash diagnostics
    store.record_packet(
        {
            "seq": seq,
            "tick": 120,
            "kind": "flight_playback",
            "data": {
                "id": "flt-crash-02",
                "tick": 120,
                "company_id": "co-a1b2c3",
                "assembly_id": "asm_heavy_2",
                "assembly_label": "Heavy Methalox Mk-II",
                "body_id": "earth",
                "from_node": "earth_kourou",
                "to_node": "leo_return",
                "phase": "ascent",
                "outcome": "rud",
                "diagnostic": "RUD at T+68.0s: Max-Q exceeded fairing limit (64.2 kPa > 54.0 kPa)",
                "flight_time_s": 68.0,
                "peak_q_pa": 64_200.0,
                "peak_mach": 1.85,
                "peak_g_load": 5.9,
                "peak_heat_wm2": 12_100.0,
                "achieved_apoapsis_m": 18_200.0,
                "achieved_periapsis_m": -6_300_000.0,
                "booster_recovered": False,
                "delta_v_expended_ms": 1_850.0,
                "events": ["T+0s Liftoff", "T+55s High dynamic pressure", "T+68s Fairing collapse RUD"],
                "telemetry": [
                    {"t": 67.0, "alt_m": 14100.0, "q_pa": 59800.0},
                    {"t": 67.5, "alt_m": 14450.0, "q_pa": 62100.0},
                    {"t": 68.0, "alt_m": 14790.0, "q_pa": 64200.0},
                ],
            },
        },
        stream_epoch=0,
    )
    seq += 1

    # Remaining packet kinds: recon_geoscan, assay_discovery, order_fill, event, dm_received
    store.record_packet(
        {
            "seq": seq,
            "tick": 122,
            "kind": "recon_geoscan",
            "data": {
                "body_id": "moon",
                "cells": [
                    {
                        "body_id": "moon",
                        "lat_deg": -89.4,
                        "lon_deg": 122.0,
                        "scanned_tick": 122,
                        "noise_sigma": 0.08,
                        "grades": {"water_ice": 0.062},
                        "terrain_slope_deg": 6.4,
                        "boulder_hazard": 0.14,
                        "horizon_sun_mask": 0.86,
                        "co2_atm_available": False,
                    }
                ],
            },
        },
        stream_epoch=0,
    )
    seq += 1

    store.record_packet(
        {
            "seq": seq,
            "tick": 123,
            "kind": "assay_discovery",
            "data": {
                "node_id": "shackleton_rim",
                "survey_level": 2,
                "direct_survey": True,
                "revealed_deposits": {"water_ice": 0.058},
                "discovered_quirk": "polar_perpetual_ridge",
            },
        },
        stream_epoch=0,
    )
    seq += 1

    store.record_packet(
        {
            "seq": seq,
            "tick": 124,
            "kind": "order_fill",
            "data": {
                "id": "trd-1024",
                "tick": 124,
                "node_id": "llo_depot",
                "commodity": "lox",
                "buyer_id": "co-a1b2c3",
                "seller_id": "co-rival",
                "price": 1280.0,
                "quantity": 12.5,
            },
        },
        stream_epoch=0,
    )
    seq += 1

    store.record_packet(
        {
            "seq": seq,
            "tick": 125,
            "kind": "event",
            "data": {
                "tick": 125,
                "company_id": "co-a1b2c3",
                "severity": "warning",
                "category": "thermal_runaway",
                "message": "Assembly asm-002 exceeded 395 K",
            },
        },
        stream_epoch=0,
    )
    seq += 1

    store.record_packet(
        {
            "seq": seq,
            "tick": 126,
            "kind": "dm_received",
            "data": {
                "id": "msg-512",
                "tick": 126,
                "sender_id": "co-rival",
                "recipient_id": "co-a1b2c3",
                "topic": "llo_lox_supply",
                "body": "Offering 40t LOX at llo_depot",
            },
        },
        stream_epoch=0,
    )

    # Record a leaderboard market snapshot providing NEV & rank
    store.record_market_snapshot(
        "leaderboard",
        {
            "tick": 129,
            "leaderboard": [
                {
                    "rank": 1,
                    "company_id": "co-a1b2c3",
                    "score": {
                        "net_economic_value": 5_850_000.0,
                        "physical_off_earth_assets_value": 2_771_000.0,
                        "cash_usd": 3_129_000.0,
                    },
                },
                {
                    "rank": 2,
                    "company_id": "co-rival",
                    "score": {"net_economic_value": 4_100_000.0},
                },
            ],
        },
        tick=129,
    )

    # Also record a cold-recovery state snapshot at tick 128
    store.record_company_state(
        {
            "tick": 128,
            "company_id": "co-a1b2c3",
            "cash_usd": 3_128_000.0,
            "credit_debt": 50_000.0,
            "net_economic_value": 5_800_000.0,
        },
        source="state",
    )

    return store


def _parse_tool_json(call_result: Dict[str, Any]) -> Dict[str, Any]:
    assert "content" in call_result
    assert len(call_result["content"]) == 1
    assert call_result["content"][0]["type"] == "text"
    return json.loads(call_result["content"][0]["text"])


# ---------------------------------------------------------------------------
# 1. Stdlib-only Dependency Audit
# ---------------------------------------------------------------------------


def test_telemetry_mcp_uses_only_python_stdlib() -> None:
    src_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "swarm_rocket"
        / "spacerace"
        / "telemetry_mcp.py"
    )
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    stdlib_names = set(sys.stdlib_module_names) | {"__future__"}

    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "telemetry_mcp.py should stay standalone with stdlib-only imports"
            if node.module:
                imported.add(node.module.split(".")[0])

    non_stdlib = imported - stdlib_names
    assert not non_stdlib, f"Non-stdlib imports found in telemetry_mcp.py: {sorted(non_stdlib)}"


# ---------------------------------------------------------------------------
# 2. Strict Read-Only URI, Authorizer & SQL Validator Tests
# ---------------------------------------------------------------------------


def test_readonly_uri_enforcement_and_special_paths(tmp_path: Path) -> None:
    weird_db = tmp_path / "space #race?v1.sqlite"
    uri = build_readonly_sqlite_uri(weird_db)
    assert uri.startswith("file://")
    assert uri.endswith("?mode=ro")
    assert "%20" in uri and "%23" in uri and "%3F" in uri

    # Smuggled ?mode=rwc or ?mode=rw must be stripped and forced to ?mode=ro
    smuggled = f"file://{weird_db}?mode=rwc&cache=shared"
    safe_uri = build_readonly_sqlite_uri(smuggled)
    assert safe_uri.endswith("?mode=ro")
    assert "mode=rw" not in safe_uri

    # :memory: rejected
    with pytest.raises(ValueError):
        build_readonly_sqlite_uri(":memory:")
    with pytest.raises(ValueError):
        build_readonly_sqlite_uri("file::memory:?cache=shared")
    with pytest.raises(ValueError):
        build_readonly_sqlite_uri("   ")


def test_missing_db_returns_error_and_never_creates_file(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.sqlite"
    assert not missing.exists()
    server = TelemetryMCPServer(missing)

    res = server.call_tool("telemetry_summary", {})
    assert res["isError"] is True
    err = _parse_tool_json(res)
    assert "not found" in err["error"].lower()
    assert not missing.exists(), "Read-only server MUST NEVER create a missing SQLite file"


@pytest.mark.parametrize(
    "bad_sql",
    [
        "",
        "   ",
        ";",
        "INSERT INTO stream_packets VALUES (0, 999, 999, 'event', '{}', 'now')",
        "UPDATE action_receipts SET ok = 1 WHERE ok = 0",
        "DELETE FROM events",
        "DROP TABLE stream_packets",
        "ALTER TABLE events ADD COLUMN hacked TEXT",
        "CREATE TABLE pwned (id INT)",
        "REPLACE INTO stream_cursor VALUES (1, 9, 9, 9, 'now')",
        "PRAGMA query_only = OFF",
        "PRAGMA table_info(stream_packets)",
        "SELECT * FROM pragma_table_info('stream_packets')",
        "ATTACH DATABASE '/tmp/pwn.sqlite' AS pwn",
        "DETACH DATABASE main",
        "VACUUM",
        "VACUUM INTO '/tmp/dump.sqlite'",
        "REINDEX",
        "ANALYZE",
        "BEGIN IMMEDIATE",
        "COMMIT",
        "ROLLBACK",
        "EXPLAIN SELECT 1",
        "WITH x AS (SELECT 1) DELETE FROM events",
        "WITH x AS (SELECT 1) INSERT INTO events(stream_epoch, seq, tick, payload_json) VALUES (0, 1, 1, '{}')",
        "WITH x AS (SELECT 1) REPLACE INTO stream_cursor VALUES (1, 0, 0, 0, 'now')",
        "SELECT 1; DROP TABLE events;",
        "SELECT 1; SELECT 2",
        "/* leading comment */ DELETE FROM stream_packets",
        "SELECT 'unterminated",
        "SELECT /* unterminated comment",
    ],
)
def test_sql_validator_rejects_non_select_and_mutations(bad_sql: str) -> None:
    with pytest.raises(SQLValidationError):
        validate_readonly_sql(bad_sql)


def test_sql_validator_allows_safe_select_and_with_constructs() -> None:
    # Trailing semicolon, comments, CASE...END, replace() scalar function, keyword inside string literal
    q1 = "/* comment */ SELECT replace(summary, 'a', 'b'), CASE WHEN ok = 1 THEN 'ok' ELSE 'fail' END FROM action_receipts WHERE summary != 'DELETE; DROP TABLE x'; -- end"
    cleaned = validate_readonly_sql(q1)
    assert cleaned.startswith("/* comment */ SELECT")
    assert not cleaned.endswith(";")

    q2 = "WITH recent AS (SELECT tick, kind FROM stream_packets WHERE tick >= 100) SELECT kind, COUNT(*) FROM recent GROUP BY kind"
    assert validate_readonly_sql(q2) == q2


def test_defense_in_depth_sqlite_connection_blocks_writes_even_bypassing_validator(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "defense.sqlite"
    store = _populate_rich_store(db_file)
    before_packets = store.summary_stats()["total_packets"]
    try:
        ro_db = ReadOnlyTelemetryDB(db_file)
        with ro_db._connect_readonly() as conn:
            # Verify PRAGMA query_only, authorizer, and ?mode=ro all block direct mutations/PRAGMA/ATTACH
            for stmt in (
                "INSERT INTO events (stream_epoch, seq, tick, payload_json) VALUES (9, 9, 9, '{}')",
                "DELETE FROM stream_packets",
                "PRAGMA query_only = OFF",
                "ATTACH DATABASE ':memory:' AS extra",
            ):
                with pytest.raises(sqlite3.DatabaseError):
                    conn.execute(stmt)
        # Confirm writer DB is completely intact
        assert store.summary_stats()["total_packets"] == before_packets
    finally:
        store.close()


def test_runaway_recursive_cte_is_aborted_by_progress_handler(tmp_path: Path) -> None:
    db_file = tmp_path / "cte_dos.sqlite"
    store = _populate_rich_store(db_file)
    try:
        server = TelemetryMCPServer(db_file, max_vm_steps=20_000)
        res = server.call_tool(
            "query_sql_readonly",
            {
                "sql": (
                    "WITH RECURSIVE cnt(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM cnt) "
                    "SELECT SUM(x) FROM cnt"
                )
            },
        )
        assert res["isError"] is True
        err = _parse_tool_json(res)
        assert "aborted" in err["error"].lower() or "interrupted" in err["error"].lower()
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 3. All 5 Tools & Live WAL Compatibility with SpaceRaceStore
# ---------------------------------------------------------------------------


def test_all_five_tools_and_live_wal_reads_with_spacerace_store(tmp_path: Path) -> None:
    db_file = tmp_path / "spacerace.sqlite"
    store = _populate_rich_store(db_file)
    try:
        server = TelemetryMCPServer(db_file)

        # --- Tool 1: telemetry_summary ---
        summary_res = server.call_tool("telemetry_summary", {})
        assert summary_res["isError"] is False
        summary = _parse_tool_json(summary_res)
        assert summary["dsn_cost_usd"] == 0.0
        assert summary["read_only"] is True
        assert (summary["stream_epoch"], summary["last_seq"]) == store.last_cursor()
        assert summary["tick_count"] == 30
        assert summary["min_tick"] == 100
        assert summary["max_tick"] == 129
        assert summary["total_packets"] == 40
        assert summary["packets_by_kind"]["telemetry_pulse"] == 30
        assert summary["packets_by_kind"]["flight_playback"] == 2
        assert summary["health_alerts"]["failed_receipts"] == 1
        assert summary["health_alerts"]["failed_flights"] == 1
        assert summary["health_alerts"]["warning_or_error_events"] == 1

        company = summary["company"]
        assert company["company_id"] == "co-a1b2c3"
        assert company["cash_usd"] == pytest.approx(3_129_000.0)
        assert company["credit_debt"] == pytest.approx(50_000.0)
        assert company["net_economic_value"] == pytest.approx(5_850_000.0)
        assert company["leaderboard_rank"] == 1
        assert company["home_spaceport_id"] == "earth_kourou"
        assert company["home_weather"]["clearance"] == "clear"

        fleet = summary["fleet"]
        assert fleet["total_assemblies"] == 3
        assert fleet["in_transit_count"] == 2
        assert fleet["command_queue_len"] == 1
        assert fleet["by_link_tier"] == {
            "high_gain_pass": 1,
            "low_rate_beacon": 1,
            "occluded_blackout": 1,
        }
        assert fleet["faulted_count"] == 1
        assert fleet["faulted_assembly_ids"] == ["asm-002"]
        assert fleet["low_health_count"] == 1
        assert len(fleet["assemblies"]) == 3

        # include_fleet_details=False omits preview list
        compact_summary = _parse_tool_json(
            server.call_tool("telemetry_summary", {"include_fleet_details": False})
        )
        assert "assemblies" not in compact_summary["fleet"]

        # --- Tool 2: query_packets (beyond 16-tick ring!) ---
        old_pkts = _parse_tool_json(
            server.call_tool(
                "query_packets",
                {"kind": "telemetry_pulse", "min_tick": 100, "max_tick": 105, "order": "asc", "limit": 4},
            )
        )
        assert old_pkts["count"] == 4
        assert old_pkts["truncated"] is True
        assert [p["tick"] for p in old_pkts["packets"]] == [100, 101, 102, 103]

        # --- Tool 3: query_receipts ---
        by_action = _parse_tool_json(
            server.call_tool("query_receipts", {"action_id": "act-launch-01"})
        )
        assert by_action["count"] == 1
        assert by_action["receipts"][0]["created_id"] == "tr-9f2a"
        assert by_action["receipts"][0]["status"] == "ok"

        by_created = _parse_tool_json(
            server.call_tool("query_receipts", {"action_id": "tr-9f2a"})
        )
        assert by_created["count"] == 1

        by_idem = _parse_tool_json(
            server.call_tool("query_receipts", {"idempotency_key": "idem-spot-112"})
        )
        assert by_idem["count"] == 1
        assert by_idem["receipts"][0]["ok"] is False
        assert by_idem["receipts"][0]["status"] == "failed"

        failures = _parse_tool_json(
            server.call_tool("query_receipts", {"only_failures": True})
        )
        assert failures["count"] == 1
        assert failures["receipts"][0]["action_id"] == "act-spot-02"

        queued = _parse_tool_json(
            server.call_tool("query_receipts", {"status": "queued"})
        )
        assert queued["count"] == 1
        assert queued["receipts"][0]["command_id"] == "cmd-0041"
        assert queued["receipts"][0]["target_node"] == "shackleton_rim"

        # --- Tool 4: query_flight_playbacks ---
        crashes = _parse_tool_json(
            server.call_tool("query_flight_playbacks", {"failures_only": True})
        )
        assert crashes["count"] == 1
        crash = crashes["playbacks"][0]
        assert crash["flight_id"] == "flt-crash-02"
        assert crash["is_failure"] is True
        assert "Max-Q" in crash["diagnostic"]
        assert "telemetry" not in crash  # compact by default
        assert crash["telemetry_points_count"] == 3
        assert crash["crash_diagnostics"]["last_telemetry_sample"]["q_pa"] == 64_200.0

        full_ok = _parse_tool_json(
            server.call_tool(
                "query_flight_playbacks",
                {
                    "flight_id": "flt-ok-01",
                    "include_telemetry": True,
                    "max_telemetry_points": 10,
                },
            )
        )
        assert full_ok["count"] == 1
        ok_pb = full_ok["playbacks"][0]
        assert ok_pb["booster_recovered"] is True
        assert len(ok_pb["telemetry"]) == 10
        assert ok_pb["telemetry_truncated"] is True
        assert ok_pb["telemetry"][-1]["t"] == pytest.approx(19.5)

        # --- Tool 5: query_sql_readonly ---
        sql_res = _parse_tool_json(
            server.call_tool(
                "query_sql_readonly",
                {
                    "sql": (
                        "WITH kinds AS (SELECT kind, COUNT(*) AS cnt FROM stream_packets GROUP BY kind) "
                        "SELECT kind, cnt FROM kinds WHERE cnt >= :min_cnt ORDER BY cnt DESC, kind ASC"
                    ),
                    "params": {"min_cnt": 2},
                },
            )
        )
        assert sql_res["columns"] == ["kind", "cnt"]
        assert sql_res["rows"][0] == {"kind": "telemetry_pulse", "cnt": 30}
        assert sql_res["truncated"] is False

        # SQL rejection returns MCP tool error isError=True
        bad_res = server.call_tool("query_sql_readonly", {"sql": "DELETE FROM stream_packets"})
        assert bad_res["isError"] is True
        assert "DELETE" in _parse_tool_json(bad_res)["error"]

        # --- Live WAL write visibility while SpaceRaceStore stays open ---
        store.record_packet(
            {
                "seq": 999,
                "tick": 135,
                "kind": "event",
                "data": {"company_id": "co-a1b2c3", "severity": "info", "message": "live WAL write"},
            },
            stream_epoch=0,
        )
        live_summary = _parse_tool_json(server.call_tool("telemetry_summary", {}))
        assert live_summary["last_seq"] == 999
        assert live_summary["max_tick"] == 135
        assert live_summary["total_packets"] == 41
    finally:
        store.close()


def test_query_sql_readonly_default_row_limit_cap_200(tmp_path: Path) -> None:
    db_file = tmp_path / "limit200.sqlite"
    store = SpaceRaceStore(db_file)
    try:
        for i in range(1, 251):
            store.record_packet(
                {"seq": i, "tick": i, "kind": "event", "data": {"severity": "info", "message": f"e-{i}"}},
                stream_epoch=0,
            )
        server = TelemetryMCPServer(db_file)
        res = _parse_tool_json(
            server.call_tool("query_sql_readonly", {"sql": "SELECT seq, tick FROM stream_packets ORDER BY seq ASC"})
        )
        assert res["limit"] == 200
        assert res["row_count"] == 200
        assert res["truncated"] is True
        assert res["rows"][0]["seq"] == 1
        assert res["rows"][-1]["seq"] == 200
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 4. Secret Redaction Enforcement
# ---------------------------------------------------------------------------


def test_secret_redaction_never_exposes_tokens_or_keys(tmp_path: Path) -> None:
    db_file = tmp_path / "secrets.sqlite"
    store = SpaceRaceStore(db_file)
    try:
        store.record_packet(
            {
                "seq": 1,
                "tick": 50,
                "kind": "event",
                "data": {
                    "company_id": "co-1",
                    "severity": "error",
                    "message": (
                        "Auth header Bearer sr-supersecret999 failed with ticket=wst-abc123 "
                        "and key sk-ant-api03-verysecret and X-API-Key: sr-leakedkey"
                    ),
                    "token": "raw-token-value",
                    "api_key": "raw-api-key",
                    "idempotency_key": "idem-keep-me-visible",
                },
            },
            stream_epoch=0,
        )
        server = TelemetryMCPServer(db_file)
        pkt_res = server.call_tool("query_packets", {"kind": "event"})
        raw_text = pkt_res["content"][0]["text"]
        for secret in ("sr-supersecret999", "wst-abc123", "sk-ant-api03-verysecret", "sr-leakedkey", "raw-token-value", "raw-api-key"):
            assert secret not in raw_text
        assert "idem-keep-me-visible" in raw_text

        assert "sr-secret" not in redact_secrets("Authorization: Bearer sr-secret")
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 5. MCP JSON-RPC 2.0 Stdio Transport (In-Process + Live Subprocess CLI)
# ---------------------------------------------------------------------------


def test_mcp_jsonrpc_stdio_protocol_and_error_codes(tmp_path: Path) -> None:
    db_file = tmp_path / "stdio.sqlite"
    store = _populate_rich_store(db_file)
    store.close()

    server = TelemetryMCPServer(db_file)
    requests = [
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2024-11-05", "clientInfo": {"name": "claude-code"}},
            }
        ),
        # Notification MUST NOT emit any response line
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
        json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "telemetry_summary", "arguments": {}},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "nonexistent_tool", "arguments": {}},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "id": 6, "method": "unknown/method"}),
        "{not valid json",
        json.dumps({"jsonrpc": "1.0", "id": 7, "method": "ping"}),
        # JSON-RPC batch with 1 request + 1 notification
        json.dumps(
            [
                {"jsonrpc": "2.0", "method": "notifications/cancelled"},
                {"jsonrpc": "2.0", "id": 8, "method": "ping"},
            ]
        ),
    ]

    stdin = io.StringIO("\n".join(requests) + "\n\n")
    stdout = io.StringIO()
    exit_code = server.serve_stdio(stdin=stdin, stdout=stdout)
    assert exit_code == 0
    assert server.initialized is True

    lines = [ln for ln in stdout.getvalue().splitlines() if ln.strip()]
    # 10 input lines - 1 notification = 9 output lines
    assert len(lines) == 9
    resps = [json.loads(ln) for ln in lines]

    # id=1 initialize
    assert resps[0]["id"] == 1
    assert resps[0]["result"]["protocolVersion"] == "2024-11-05"
    assert resps[0]["result"]["capabilities"]["tools"]["listChanged"] is False
    assert resps[0]["result"]["serverInfo"]["name"] == "spacerace-telemetry-mcp"

    # id=2 ping
    assert resps[1] == {"jsonrpc": "2.0", "id": 2, "result": {}}

    # id=3 tools/list
    tools = resps[2]["result"]["tools"]
    assert {t["name"] for t in tools} == EXPECTED_TOOLS
    for t in tools:
        assert t["annotations"]["readOnlyHint"] is True
        assert t["annotations"]["destructiveHint"] is False

    # id=4 tools/call telemetry_summary
    summary = _parse_tool_json(resps[3]["result"])
    assert resps[3]["result"]["isError"] is False
    assert summary["total_packets"] == 40

    # id=5 unknown tool -> -32602
    assert resps[4]["error"]["code"] == ERR_INVALID_PARAMS

    # id=6 unknown method -> -32601
    assert resps[5]["error"]["code"] == ERR_METHOD_NOT_FOUND

    # parse error -> -32700
    assert resps[6]["error"]["code"] == ERR_PARSE_ERROR

    # wrong jsonrpc version -> -32600
    assert resps[7]["error"]["code"] == ERR_INVALID_REQUEST

    # batch -> list of 1 response (notification omitted)
    assert resps[8] == [{"jsonrpc": "2.0", "id": 8, "result": {}}]


def test_cli_module_stdio_subprocess_end_to_end(tmp_path: Path) -> None:
    db_file = tmp_path / "cli_stdio.sqlite"
    store = _populate_rich_store(db_file)
    store.close()

    stdin_payload = "\n".join(
        [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "query_sql_readonly",
                        "arguments": {"sql": "SELECT COUNT(*) AS n FROM flight_playbacks"},
                    },
                }
            ),
        ]
    ) + "\n"

    proc = subprocess.run(
        [sys.executable, "-m", "swarm_rocket.spacerace.telemetry_mcp", "--db", str(db_file)],
        input=stdin_payload,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    out_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    assert len(out_lines) == 3
    r_init, r_list, r_call = [json.loads(ln) for ln in out_lines]
    assert r_init["result"]["protocolVersion"] == DEFAULT_MCP_PROTOCOL_VERSION
    assert {t["name"] for t in r_list["result"]["tools"]} == EXPECTED_TOOLS
    sql_data = _parse_tool_json(r_call["result"])
    assert sql_data["rows"] == [{"n": 2}]


# ---------------------------------------------------------------------------
# 6. MCP JSON-RPC 2.0 Lightweight HTTP POST /mcp Transport
# ---------------------------------------------------------------------------


def _http_request(
    port: int,
    method: str,
    path: str,
    body: Any = None,
) -> Tuple[int, Dict[str, str], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers: Dict[str, str] = {}
        raw_body: bytes | None = None
        if body is not None:
            if isinstance(body, str):
                raw_body = body.encode("utf-8")
            else:
                raw_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(len(raw_body))
        conn.request(method, path, body=raw_body, headers=headers)
        resp = conn.getresponse()
        resp_body = resp.read().decode("utf-8")
        return resp.status, dict(resp.getheaders()), resp_body
    finally:
        conn.close()


def test_mcp_http_post_endpoint_and_health(tmp_path: Path) -> None:
    db_file = tmp_path / "http.sqlite"
    store = _populate_rich_store(db_file)
    store.close()

    server = TelemetryMCPServer(db_file)
    httpd = server.create_http_server(host="127.0.0.1", port=0)
    port = int(httpd.server_address[1])
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        # GET /health
        st, _, body = _http_request(port, "GET", "/health")
        assert st == 200
        health = json.loads(body)
        assert health["status"] == "ok"
        assert health["mode"] == "read_only"
        assert health["db_exists"] is True
        assert set(health["tools"]) == EXPECTED_TOOLS

        # POST /mcp initialize
        st, _, body = _http_request(
            port,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        assert st == 200
        assert json.loads(body)["result"]["protocolVersion"] == "2025-03-26"

        # POST /mcp notifications/initialized -> 202 Accepted, empty body
        st, _, body = _http_request(
            port,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert st == 202
        assert body == ""

        # POST /mcp tools/list
        st, _, body = _http_request(
            port,
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert st == 200
        assert {t["name"] for t in json.loads(body)["result"]["tools"]} == EXPECTED_TOOLS

        # POST /mcp tools/call -> query_flight_playbacks
        st, _, body = _http_request(
            port,
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "query_flight_playbacks", "arguments": {"failures_only": True}},
            },
        )
        assert st == 200
        pb = _parse_tool_json(json.loads(body)["result"])
        assert pb["count"] == 1
        assert pb["playbacks"][0]["flight_id"] == "flt-crash-02"

        # POST /mcp tools/call -> write SQL rejected cleanly
        st, _, body = _http_request(
            port,
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "query_sql_readonly",
                    "arguments": {"sql": "ATTACH DATABASE '/tmp/x.db' AS x"},
                },
            },
        )
        assert st == 200
        res_obj = json.loads(body)["result"]
        assert res_obj["isError"] is True
        assert "ATTACH" in _parse_tool_json(res_obj)["error"]

        # Malformed JSON -> 400 with -32700
        st, _, body = _http_request(port, "POST", "/mcp", "{bad-json")
        assert st == 400
        assert json.loads(body)["error"]["code"] == ERR_PARSE_ERROR

        # GET /mcp -> 405 Method Not Allowed
        st, _, _ = _http_request(port, "GET", "/mcp")
        assert st == 405

        # POST /other -> 404 Not Found
        st, _, _ = _http_request(port, "POST", "/other", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert st == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_empty_store_epoch_transitions_arg_validation_and_blobs(tmp_path: Path) -> None:
    # Empty WAL store should work cleanly with zero crashes
    empty_db = tmp_path / "empty.sqlite"
    empty_store = SpaceRaceStore(empty_db)
    empty_store.close()

    server = TelemetryMCPServer(empty_db)
    s0 = _parse_tool_json(server.call_tool("telemetry_summary", {}))
    assert s0["stream_epoch"] == 0
    assert s0["last_seq"] == 0
    assert s0["total_packets"] == 0
    assert s0["company"] is None
    assert s0["fleet"]["total_assemblies"] == 0
    assert _parse_tool_json(server.call_tool("query_packets", {}))["count"] == 0
    assert _parse_tool_json(server.call_tool("query_receipts", {}))["count"] == 0
    assert _parse_tool_json(server.call_tool("query_flight_playbacks", {}))["count"] == 0

    # Epoch transition + positional SQL params + BLOB output serialization
    store = SpaceRaceStore(empty_db)
    try:
        store.record_packet({"seq": 1, "tick": 10, "kind": "event", "data": {"message": "ep0"}}, stream_epoch=0)
        store.reset_cursor(1, reason="server_restart")
        store.record_packet({"seq": 1, "tick": 1, "kind": "event", "data": {"message": "ep1"}}, stream_epoch=1)
    finally:
        store.close()

    s1 = _parse_tool_json(server.call_tool("telemetry_summary", {}))
    assert s1["stream_epoch"] == 1
    assert s1["last_seq"] == 1
    assert s1["table_counts"]["epoch_transitions"] == 1

    ep1 = _parse_tool_json(server.call_tool("query_packets", {"stream_epoch": 1}))
    assert ep1["count"] == 1
    assert ep1["packets"][0]["data"]["message"] == "ep1"

    pos_sql = _parse_tool_json(
        server.call_tool(
            "query_sql_readonly",
            {
                "sql": "SELECT stream_epoch, seq, CAST(X'DEADBEEF' AS BLOB) AS raw_blob FROM stream_packets WHERE stream_epoch = ? AND seq = ?",
                "params": [1, 1],
            },
        )
    )
    assert pos_sql["row_count"] == 1
    assert pos_sql["rows"][0]["stream_epoch"] == 1
    assert "_blob_base64" in pos_sql["rows"][0]["raw_blob"]

    # Strict argument validation (unknown args, bool-as-int rejection, out-of-range limit)
    for bad_tool, bad_args in (
        ("query_packets", {"unknown_flag": 1}),
        ("query_packets", {"limit": True}),
        ("query_receipts", {"min_tick": "not-an-int"}),
        ("query_sql_readonly", {"sql": "SELECT 1", "limit": 5000}),
        ("query_sql_readonly", {"sql": ""}),
    ):
        err_res = server.call_tool(bad_tool, bad_args)
        assert err_res["isError"] is True


def test_cli_http_port_subprocess_mode(tmp_path: Path) -> None:
    import socket
    import time

    db_file = tmp_path / "cli_http.sqlite"
    store = _populate_rich_store(db_file)
    store.close()

    # Reserve a free loopback port briefly to pick an available port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "swarm_rocket.spacerace.telemetry_mcp",
            "--db",
            str(db_file),
            "--http-host",
            "127.0.0.1",
            "--http-port",
            str(port),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # Poll /health until ready (up to 5 s)
        ready = False
        for _ in range(50):
            if proc.poll() is not None:
                break
            try:
                st, _, body = _http_request(port, "GET", "/health")
                if st == 200 and json.loads(body).get("status") == "ok":
                    ready = True
                    break
            except OSError:
                time.sleep(0.1)
        assert ready, f"HTTP MCP subprocess failed to start; stderr={proc.stderr.read() if proc.stderr else ''}"

        st, _, body = _http_request(
            port,
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "telemetry_summary", "arguments": {}},
            },
        )
        assert st == 200
        summary = _parse_tool_json(json.loads(body)["result"])
        assert summary["total_packets"] == 40
        assert summary["dsn_cost_usd"] == 0.0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_mcp_p2_tables_success_outcomes_and_convenience_tools(tmp_path: Path) -> None:
    assert "mission_workflows" in KNOWN_STORE_TABLES
    assert "mission_transitions" in KNOWN_STORE_TABLES
    assert {"orbit_achieved", "booster_landed", "capture_achieved", "survived"}.issubset(
        SUCCESS_FLIGHT_OUTCOMES
    )

    db_file = tmp_path / "p2_tools.sqlite"
    store = _populate_rich_store(db_file)
    try:
        # Insert additional valid non-failure flight outcomes
        for idx, outcome in enumerate(("orbit_achieved", "booster_landed", "capture_achieved", "survived"), start=1):
            store.record_packet(
                {
                    "seq": 500 + idx,
                    "tick": 130 + idx,
                    "kind": "flight_playback",
                    "data": {
                        "id": f"flt-valid-{idx}",
                        "tick": 130 + idx,
                        "assembly_id": f"asm-valid-{idx}",
                        "phase": "booster_landing" if outcome == "booster_landed" else "ascent",
                        "outcome": outcome,
                    },
                },
                stream_epoch=0,
            )
        store.record_market_snapshot(
            "orderbook",
            {"tick": 129, "orders": [{"order_id": "o-1", "price": 1200.0}]},
            node_id="llo_depot",
            commodity="lox",
            tick=129,
        )
    finally:
        store.close()

    # Populate mission_workflows & mission_transitions tables as created by MissionStateMachine
    with sqlite3.connect(str(db_file)) as rw:
        rw.executescript(
            """
            CREATE TABLE IF NOT EXISTS mission_workflows (
                mission_id TEXT PRIMARY KEY,
                state TEXT NOT NULL,
                assembly_id TEXT NOT NULL,
                destination_node TEXT NOT NULL,
                spaceport_id TEXT,
                target_inc_deg REAL,
                kit_id TEXT,
                requires_pad_build INTEGER NOT NULL DEFAULT 0,
                program_name TEXT,
                pending_step TEXT,
                pending_idempotency_key TEXT,
                transit_id TEXT,
                last_packet_epoch INTEGER NOT NULL DEFAULT 0,
                last_packet_seq INTEGER NOT NULL DEFAULT 0,
                last_tick INTEGER NOT NULL DEFAULT 0,
                last_reason TEXT,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS mission_transitions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mission_id TEXT NOT NULL,
                from_state TEXT,
                to_state TEXT NOT NULL,
                packet_kind TEXT,
                stream_epoch INTEGER NOT NULL DEFAULT 0,
                seq INTEGER NOT NULL DEFAULT 0,
                tick INTEGER NOT NULL DEFAULT 0,
                reason TEXT,
                recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO mission_workflows (mission_id, state, assembly_id, destination_node, spaceport_id, last_tick)
            VALUES ('m-1', 'ARRIVED', 'asm_starter_lifter_1', 'leo_return', 'earth_kourou', 131);
            INSERT INTO mission_transitions (mission_id, from_state, to_state, packet_kind, tick, reason)
            VALUES ('m-1', 'LAUNCHED', 'ARRIVED', 'flight_playback', 131, 'orbit_achieved');
            """
        )

    server = TelemetryMCPServer(db_file)
    summary = _parse_tool_json(server.call_tool("telemetry_summary", {}))
    # Only flt-crash-02 (outcome="rud") counts as failed; all SUCCESS_FLIGHT_OUTCOMES do not
    assert summary["health_alerts"]["failed_flights"] == 1
    assert summary["table_counts"]["mission_workflows"] == 1
    assert summary["table_counts"]["mission_transitions"] == 1

    failures = _parse_tool_json(server.call_tool("query_flight_playbacks", {"failures_only": True}))
    assert failures["count"] == 1
    assert failures["playbacks"][0]["flight_id"] == "flt-crash-02"

    missions = _parse_tool_json(
        server.call_tool("query_missions", {"state": "arrived", "include_transitions": True})
    )
    assert missions["count"] == 1
    assert missions["missions"][0]["mission_id"] == "m-1"
    assert missions["missions"][0]["transitions"][0]["to_state"] == "ARRIVED"

    events = _parse_tool_json(
        server.call_tool("query_events", {"severity": "warning", "category": "thermal_runaway"})
    )
    assert events["count"] == 1
    assert events["events"][0]["tick"] == 125

    assays = _parse_tool_json(
        server.call_tool("query_assays", {"node_id": "shackleton_rim", "direct_only": True})
    )
    assert assays["count"] == 1
    assert assays["assays"][0]["discovered_quirk"] == "polar_perpetual_ridge"

    snaps = _parse_tool_json(
        server.call_tool("query_market_snapshots", {"kind": "orderbook", "node_id": "llo_depot", "latest_only": True})
    )
    assert snaps["count"] == 1
    assert snaps["snapshots"][0]["commodity"] == "lox"
