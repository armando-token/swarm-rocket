#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERIFY_ONLY=0
KILL9_DRILL=0
SPACERACE_KILL9_DRILL=0
TARGET_TAG=""
WORKTREE_DIR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --verify-only)
      VERIFY_ONLY=1
      shift
      ;;
    --kill9-drill)
      KILL9_DRILL=1
      shift
      ;;
    --spacerace-kill9-drill)
      SPACERACE_KILL9_DRILL=1
      shift
      ;;
    --to-tag)
      TARGET_TAG="${2:-}"
      if [[ -z "$TARGET_TAG" ]]; then
        echo "ERROR: --to-tag requires a git tag or commit reference." >&2
        exit 2
      fi
      shift 2
      ;;
    --worktree-dir)
      WORKTREE_DIR="${2:-}"
      if [[ -z "$WORKTREE_DIR" ]]; then
        echo "ERROR: --worktree-dir requires a directory path." >&2
        exit 2
      fi
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: $0 [--verify-only] [--kill9-drill] [--spacerace-kill9-drill] [--to-tag <tag> --worktree-dir <dir>]" >&2
      exit 2
      ;;
  esac
done

export PLANNER_MODE="${PLANNER_MODE:-fsm_only}"
export SWARM_MODE="${SWARM_MODE:-single-async}"
export ADVISOR_ENABLED="${ADVISOR_ENABLED:-false}"
export ASYNC_FABLE="${ASYNC_FABLE:-false}"
export DURABLE_API_ENABLED="${DURABLE_API_ENABLED:-false}"

verify_dir() {
  local dir="$1"
  local t_start t_end elapsed
  t_start="$(date +%s)"

  cd "$dir"
  mkdir -p runs

  echo "[rollback] Verifying offline recovery mode in $dir"
  echo "[rollback] PLANNER_MODE=$PLANNER_MODE SWARM_MODE=$SWARM_MODE ADVISOR_ENABLED=$ADVISOR_ENABLED"

  if uv run python -c "import importlib.util, sys; sys.exit(0 if importlib.util.find_spec('swarm_rocket.sim_lab') else 1)"; then
    uv run python -m swarm_rocket.sim_lab --scenario A --seed 42 --variant V1_RULES_FSM --out runs/rollback_verify_a42.jsonl
  else
    uv run python -c "import swarm_rocket, swarm_eval, highspy, duckdb, tabulate, scipy; print('ROLLBACK_ENV_OK')"
  fi

  if [[ -f tests/test_p2_verifier_fsm.py ]]; then
    uv run pytest -q tests/test_p2_verifier_fsm.py
  elif [[ -f tests/test_p1_core.py ]]; then
    uv run pytest -q tests/test_p1_core.py
  fi

  t_end="$(date +%s)"
  elapsed="$((t_end - t_start))"
  echo "[rollback] Verification completed in ${elapsed}s"
  if [[ "$elapsed" -ge 10 ]]; then
    echo "[rollback] WARNING: verification took ${elapsed}s (>=10s target)." >&2
    return 1
  fi
}

run_kill9_drill() {
  local dir="$1"
  local drill_dir t_start t_end elapsed v2_pid
  drill_dir="$(mktemp -d "${TMPDIR:-/tmp}/swarm_kill9_drill.XXXXXX")"
  t_start="$(date +%s)"

  cd "$dir"
  echo "[rollback] Starting V2 -> kill -9 -> V1 SQLite WAL recovery drill in $drill_dir"

  PLANNER_MODE=hybrid SWARM_MODE=swarm-3 ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false \
    uv run python - "$drill_dir" <<'PY' &
import asyncio
import json
import sys
import time
from pathlib import Path

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import AckStatus
from swarm_rocket.coordinator import AdapterEnvWrapper, SingleWriterCoordinator
from swarm_rocket.fsm_rules import FSMRulesPolicy
from swarm_rocket.ledger import DurableLedger
from swarm_rocket.sim_lab import ScenarioAMilestones
from swarm_rocket.transports.local_sim import LocalSimTransport

drill_dir = Path(sys.argv[1])
db_path = drill_dir / "ledger.sqlite"
jsonl_path = drill_dir / "ledger.jsonl"

world = ScenarioAMilestones("match-kill9-drill", seed=42)
transport = LocalSimTransport(world)
adapter = SwarmAdapter(transport, tick_ms=1000, max_obs_age_ms=2000)
ledger = DurableLedger(str(db_path), str(jsonl_path))
env = AdapterEnvWrapper(adapter, unit_id="commander-1")
coord = SingleWriterCoordinator(env, ledger, mode="single-async", auto_confirm_accepted=False)

pol = FSMRulesPolicy()
pol.reset({"scenario_id": "ScenarioA"}, seed=42)

# Step 0: apply build_vehicle and reconcile cleanly
obs0 = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
prop0 = pol.act(obs0)
assert prop0 is not None
cmd0, rej0 = adapter.validate(obs0, prop0, current_world_ms=world.clock.world_ts_ms)
assert rej0 is None and cmd0 is not None
ledger.write_intent(cmd0, obs0.to_dict())
rcpt0 = transport.submit(cmd0)
assert rcpt0.state == AckStatus.ACCEPTED.value
ledger.update_status(cmd0.action_id, "IN_FLIGHT_ACKED", rcpt0.server_revision, rcpt0.to_dict())
asyncio.run(coord.reconcile_unresolved("match-kill9-drill", include_pre_dispatch=False))

# Step 1: write launch intent + simulate server apply with lost ACK right before SIGKILL
obs1 = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
prop1 = pol.act(obs1)
assert prop1 is not None
cmd1, rej1 = adapter.validate(obs1, prop1, current_world_ms=world.clock.world_ts_ms)
assert rej1 is None and cmd1 is not None
ok, reason = ledger.write_intent(cmd1, obs1.to_dict())
assert ok, reason
rcpt1 = transport.submit(cmd1)
assert rcpt1.state == AckStatus.ACCEPTED.value
ledger.update_status(cmd1.action_id, "IN_FLIGHT_ACKED", rcpt1.server_revision, rcpt1.to_dict())

# Persist simulated server state snapshot (without closing WAL!) and signal ready for SIGKILL
server_snap = {
    "revision": world.revision,
    "world_tick": world.clock.world_tick,
    "world_ts_ms": world.clock.world_ts_ms,
    "state": world.state,
    "applied_order": list(world.applied_order),
}
(drill_dir / "server_state.json").write_text(json.dumps(server_snap), encoding="utf-8")
(drill_dir / "ready").write_text("READY\n", encoding="utf-8")
sys.stdout.flush()

# Stay alive holding open WAL until killed with SIGKILL
time.sleep(30)
PY
  v2_pid=$!

  for _ in $(seq 1 100); do
    if [[ -f "$drill_dir/ready" ]]; then
      break
    fi
    sleep 0.05
  done
  if [[ ! -f "$drill_dir/ready" ]]; then
    kill -9 "$v2_pid" 2>/dev/null || true
    rm -rf "$drill_dir"
    echo "[rollback] ERROR: V2 worker failed to reach ready state" >&2
    return 1
  fi

  kill -9 "$v2_pid" 2>/dev/null || true
  wait "$v2_pid" 2>/dev/null || true
  echo "[rollback] Sent SIGKILL to V2 PID $v2_pid; recovering under V1 (fsm_only)..."

  PLANNER_MODE=fsm_only SWARM_MODE=single-async ADVISOR_ENABLED=false ASYNC_FABLE=false DURABLE_API_ENABLED=false \
    uv run python - "$drill_dir" <<'PY'
import asyncio
import json
import sys
from pathlib import Path

from swarm_rocket.adapter import SwarmAdapter
from swarm_rocket.contracts import AckStatus, SubmitReceipt
from swarm_rocket.coordinator import AdapterEnvWrapper, SingleWriterCoordinator
from swarm_rocket.fsm_rules import FSMRulesPolicy
from swarm_rocket.ledger import DurableLedger
from swarm_rocket.sim_lab import ScenarioAMilestones
from swarm_rocket.transports.local_sim import LocalSimTransport

drill_dir = Path(sys.argv[1])
server_snap = json.loads((drill_dir / "server_state.json").read_text(encoding="utf-8"))

world = ScenarioAMilestones("match-kill9-drill", seed=42)
world.revision = int(server_snap["revision"])
world.clock.world_tick = int(server_snap["world_tick"])
world.clock.world_ts_ms = int(server_snap["world_ts_ms"])
world.state = dict(server_snap["state"])
world.applied_order = list(server_snap["applied_order"])
for aid in world.applied_order:
    world.applied[aid] = SubmitReceipt(
        match_id="match-kill9-drill",
        action_id=aid,
        state=AckStatus.ACCEPTED.value,
        server_revision=world.revision,
        server_world_tick=world.clock.world_tick,
        ack_ts_ms=world.clock.world_ts_ms,
    )

transport = LocalSimTransport(world)
adapter = SwarmAdapter(transport, tick_ms=1000, max_obs_age_ms=2000)
ledger = DurableLedger(str(drill_dir / "ledger.sqlite"), str(drill_dir / "ledger.jsonl"))
try:
    env = AdapterEnvWrapper(adapter, unit_id="commander-1")
    coord = SingleWriterCoordinator(env, ledger, mode="single-async", auto_confirm_accepted=False)

    outcomes = asyncio.run(coord.reconcile_unresolved("match-kill9-drill", include_pre_dispatch=True))
    assert len(outcomes) == 1, f"Expected 1 reconciled outcome after kill -9, got {outcomes}"
    assert outcomes[0][1] == AckStatus.RECONCILED_APPLIED.value, f"Unexpected outcome: {outcomes}"
    assert ledger.unresolved("match-kill9-drill") == []
    assert ledger.quarantined_assets("match-kill9-drill") == []

    pol = FSMRulesPolicy()
    pol.reset({"scenario_id": "ScenarioA"}, seed=42)
    while not world.state["done"]:
        obs = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
        prop = pol.act(obs)
        if prop is None:
            break
        cmd, rej = adapter.validate(obs, prop, current_world_ms=world.clock.world_ts_ms)
        assert rej is None and cmd is not None
        ledger.write_intent(cmd, obs.to_dict())
        rcpt = transport.submit(cmd)
        assert rcpt.state == AckStatus.ACCEPTED.value
        ledger.update_status(cmd.action_id, "IN_FLIGHT_ACKED", rcpt.server_revision, rcpt.to_dict())
        next_obs = adapter.observe("commander-1", current_world_ms=world.clock.world_ts_ms)
        rec = asyncio.run(coord.reconcile_unresolved("match-kill9-drill", live_obs=next_obs, include_pre_dispatch=False))
        assert rec and rec[0][1] == AckStatus.RECONCILED_APPLIED.value

    assert world.state["success"] is True
    assert len(world.state["milestones"]) == 4
    assert len(world.applied_order) == len(set(world.applied_order)), "Duplicate effects detected!"
    print(json.dumps({
        "drill": "kill9_v2_to_v1_wal",
        "reconciled": outcomes[0][0],
        "final_milestones": world.state["milestones"],
        "unique_actions": len(world.applied_order),
        "duplicate_effects": 0,
    }))
finally:
    ledger.close()
PY

  rm -rf "$drill_dir"
  t_end="$(date +%s)"
  elapsed="$((t_end - t_start))"
  echo "[rollback] Kill-9 V2 -> V1 WAL recovery drill PASSED in ${elapsed}s"
  if [[ "$elapsed" -ge 10 ]]; then
    echo "[rollback] WARNING: kill9 drill took ${elapsed}s (>=10s target)." >&2
    return 1
  fi
}

run_spacerace_kill9_drill() {
  local dir="$1"
  local drill_dir t_start t_end elapsed sr_pid py_bin
  drill_dir="$(mktemp -d "${TMPDIR:-/tmp}/spacerace_kill9_drill.XXXXXX")"
  t_start="$(date +%s)"

  cd "$dir"
  if [[ -x "$dir/.venv/bin/python" ]]; then
    py_bin=("$dir/.venv/bin/python")
  else
    py_bin=(uv run --no-sync python)
  fi
  echo "[rollback] Starting SpaceRaceDaemon / SpaceRaceStore kill -9 WAL recovery drill in $drill_dir"

  FABLE_ENABLED=false FAST_ADVISOR_PROVIDER=none DURABLE_API_ENABLED=false \
    "${py_bin[@]}" - "$drill_dir" <<'PY' &
import json
import sys
import time
from pathlib import Path

from swarm_rocket.spacerace.actions import make_idempotency_key, validate_action_batch
from swarm_rocket.spacerace.daemon import MissionStateMachine
from swarm_rocket.spacerace.flight_programs import STARTER_LEO_ASCENT_SRC
from swarm_rocket.spacerace.ingestor import SpaceRaceStore

drill_dir = Path(sys.argv[1])
db_path = drill_dir / "spacerace.sqlite"

store = SpaceRaceStore(db_path)
sm = MissionStateMachine(store.db_path, conn=store._conn, lock=store._lock)

sm.create_mission(
    "m-drill-v3",
    assembly_id="asm_starter_lifter_1",
    destination_node="leo_return",
    spaceport_id="earth_cape_canaveral",
)
# Apply verified telemetry_pulse (tick 5) and refuel receipt (seq 1)
store.record_packet(
    {"seq": 1, "tick": 5, "kind": "telemetry_pulse", "data": {"tick": 5, "cash_usd": 4_000_000.0, "home_weather": {"clearance": "clear"}}},
    stream_epoch=0,
)
tr = sm.apply_verified_packet(
    {
        "seq": 1,
        "tick": 5,
        "kind": "action_receipt",
        "data": {"ok": True, "action_kind": "refuel_assembly", "assembly_id": "asm_starter_lifter_1", "summary": "Refueled asm_starter_lifter_1"},
    },
    stream_epoch=0,
)
assert len(tr) == 1 and tr[0].to_state == "FUELED", f"Expected FUELED transition, got {tr}"

actions = validate_action_batch([
    {"kind": "upload_flight_software", "name": "ascent_v3_drill", "phase": "ascent", "source": STARTER_LEO_ASCENT_SRC}
])
idem_key = make_idempotency_key("m-drill-v3", "upload_vm", 5, actions=actions)
sm.begin_step_dispatch("m-drill-v3", "upload_vm", idem_key, actions, tick=5)

(drill_dir / "expected.json").write_text(
    json.dumps({"mission_id": "m-drill-v3", "idempotency_key": idem_key, "state": "FUELED", "pending_step": "upload_vm"}),
    encoding="utf-8",
)
(drill_dir / "ready").write_text("READY\n", encoding="utf-8")
sys.stdout.flush()

# Keep SQLite WAL handle open until killed with SIGKILL
time.sleep(30)
PY
  sr_pid=$!

  for _ in $(seq 1 100); do
    if [[ -f "$drill_dir/ready" ]]; then
      break
    fi
    sleep 0.05
  done
  if [[ ! -f "$drill_dir/ready" ]]; then
    kill -9 "$sr_pid" 2>/dev/null || true
    rm -rf "$drill_dir"
    echo "[rollback] ERROR: SpaceRace child failed to reach ready state" >&2
    return 1
  fi

  kill -9 "$sr_pid" 2>/dev/null || true
  wait "$sr_pid" 2>/dev/null || true
  echo "[rollback] Sent SIGKILL to SpaceRace PID $sr_pid; verifying WAL recovery..."

  FABLE_ENABLED=false FAST_ADVISOR_PROVIDER=none DURABLE_API_ENABLED=false \
    "${py_bin[@]}" - "$drill_dir" <<'PY'
import asyncio
import json
import sys
from pathlib import Path

import httpx

from swarm_rocket.spacerace.daemon import DaemonConfig, MissionStateMachine, SpaceRaceDaemon
from swarm_rocket.spacerace.ingestor import SpaceRaceStore
from swarm_rocket.spacerace.protocol import SpaceRaceClient

drill_dir = Path(sys.argv[1])
db_path = drill_dir / "spacerace.sqlite"
expected = json.loads((drill_dir / "expected.json").read_text(encoding="utf-8"))

posted_batches = []

def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/v1/company/actions":
        body = json.loads(request.content.decode("utf-8"))
        posted_batches.append(body)
        return httpx.Response(200, json={"ok": True, "queued": len(body["actions"]), "deduplicated": False})
    return httpx.Response(404, json={"error": "not_found"})

async def _verify() -> None:
    http_client = httpx.AsyncClient(base_url="https://sim.local", transport=httpx.MockTransport(handler))
    client = SpaceRaceClient(base_url="https://sim.local", token="tok-drill", http_client=http_client)
    cfg = DaemonConfig(api_url="https://sim.local", api_token="tok-drill", db_path=str(db_path), enable_http=False, ack_timeout_ticks=12)
    daemon = SpaceRaceDaemon(cfg, client=client)
    try:
        assert daemon.state_machine._conn is daemon.store._conn, "Daemon must share single SQLite connection"
        rec0 = daemon.state_machine.get_mission(expected["mission_id"])
        assert rec0 is not None
        assert rec0.state == expected["state"], f"Unexpected recovered state: {rec0.state}"
        assert rec0.pending_step == expected["pending_step"], f"Lost pending_step: {rec0.pending_step}"
        assert rec0.pending_idempotency_key == expected["idempotency_key"], "Lost pending_idempotency_key!"
        assert rec0.dispatch_confirmed == 0, f"Expected dispatch_confirmed==0 before recovery dispatch, got {rec0.dispatch_confirmed}"

        # Replay of seq=1 MUST produce 0 duplicate transitions
        replay = daemon.state_machine.apply_verified_packet(
            {"seq": 1, "tick": 5, "kind": "action_receipt", "data": {"ok": True, "action_kind": "refuel_assembly", "summary": "Refueled"}},
            stream_epoch=0,
        )
        assert replay == [], f"Replay produced duplicate transitions: {replay}"

        # First recovered tick re-dispatches with EXACT saved idempotency_key and sets dispatch_confirmed=1
        await daemon.tick_once()
        assert len(posted_batches) == 1, f"Expected 1 recovery dispatch, got {len(posted_batches)}"
        assert posted_batches[0]["idempotency_key"] == expected["idempotency_key"], "Recovery used a different idempotency_key!"
        rec1 = daemon.state_machine.get_mission(expected["mission_id"])
        assert rec1 is not None and rec1.dispatch_confirmed == 1

        # Immediate second tick does NOT duplicate the order
        await daemon.tick_once()
        assert len(posted_batches) == 1, f"Duplicate dispatch after confirmation: {len(posted_batches)}"

        # Backup + restore preserves identical workflow state
        bak_path = drill_dir / "backups" / "spacerace.sqlite"
        daemon.store.backup_to(bak_path)
        restored_path = drill_dir / "restored.sqlite"
        SpaceRaceStore.restore_from_backup(bak_path, restored_path)
        sm_bak = MissionStateMachine(restored_path)
        try:
            rec_bak = sm_bak.get_mission(expected["mission_id"])
            assert rec_bak is not None and rec_bak.state == expected["state"]
            assert rec_bak.pending_idempotency_key == expected["idempotency_key"]
            assert rec_bak.dispatch_confirmed == 1
        finally:
            sm_bak.close()
    finally:
        await daemon.aclose()

asyncio.run(_verify())
print(json.dumps({
    "drill": "spacerace_kill9_wal",
    "mission_id": expected["mission_id"],
    "idempotency_key": expected["idempotency_key"],
    "recovery_dispatches": len(posted_batches),
    "duplicate_effects": 0,
}))
PY

  rm -rf "$drill_dir"
  t_end="$(date +%s)"
  elapsed="$((t_end - t_start))"
  echo "[rollback] SpaceRace kill-9 WAL recovery drill PASSED in ${elapsed}s"
  if [[ "$elapsed" -ge 10 ]]; then
    echo "[rollback] WARNING: spacerace kill9 drill took ${elapsed}s (>=10s target)." >&2
    return 1
  fi
}

if [[ "$KILL9_DRILL" -eq 1 ]]; then
  run_kill9_drill "$REPO_DIR"
  exit 0
fi

if [[ "$SPACERACE_KILL9_DRILL" -eq 1 ]]; then
  run_spacerace_kill9_drill "$REPO_DIR"
  exit 0
fi

if [[ -n "$TARGET_TAG" ]]; then
  if [[ -z "$WORKTREE_DIR" ]]; then
    WORKTREE_DIR="$(dirname "$REPO_DIR")/wt-recovery-$(date -u +%Y%m%dT%H%M%S)"
  fi
  cd "$REPO_DIR"
  git rev-parse --verify "${TARGET_TAG}^{commit}" >/dev/null
  echo "[rollback] Creating isolated worktree at $WORKTREE_DIR for tag $TARGET_TAG"
  git worktree add "$WORKTREE_DIR" "$TARGET_TAG"
  if [[ ! -e "$WORKTREE_DIR/.venv" && -d "$REPO_DIR/.venv" ]]; then
    ln -s "$REPO_DIR/.venv" "$WORKTREE_DIR/.venv"
  fi
  verify_dir "$WORKTREE_DIR"
  exit 0
fi

if [[ "$VERIFY_ONLY" -eq 1 || -z "$TARGET_TAG" ]]; then
  verify_dir "$REPO_DIR"
fi
