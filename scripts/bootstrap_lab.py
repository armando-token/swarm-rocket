#!/usr/bin/env python3
"""Bootstrap the isolated E4 Software Factory lab (`swarm-rocket-lab`) and sealed hidden suite.

Fixes B9 (places `tests_hidden/test_hidden_suite.py` strictly outside both git repos under
`--sealed-dir` with 0700/0500/0400 permissions) and B10 (`scripts/run_e4_bench.sh` uses zero
`eval`, safe argv arrays, `.denied_actions == []` checks, Flow B git status/diff tools,
and `[min, max]` reporting when n < 20).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

GITIGNORE_CONTENT = """__pycache__/
.claude/worktrees/
.env
*.pyc
traces/*.json
traces/*.log
traces/*.err
traces/*.md
"""

TYPES_PY = '''from dataclasses import dataclass, field
from typing import Dict, Optional

SUPPORTED_REVISIONS = {"asp-sim/1.0"}


@dataclass(frozen=True)
class MachineState:
    machine_id: str
    role: str
    status: str
    output_rate: float
    repair_cost_kj: float
    repair_ticks: int
    spare_capacity: float = 0.0


@dataclass(frozen=True)
class InternalState:
    schema_revision: str
    tick: int
    mission_phase: str
    altitude_m: float
    energy_kj: float
    fuel_kg: float
    machines: Dict[str, MachineState] = field(default_factory=dict)


@dataclass(frozen=True)
class CommandIntent:
    command_id: str
    idempotency_key: str
    action: str
    target: str
    created_tick: int
    expires_at_tick: int
    payload: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class Receipt:
    command_id: str
    idempotency_key: str
    status: str
    applied_tick: Optional[int]
    note: str = ""
'''

STARTER_ADAPTER_PY = '''from typing import Any, Dict
from .types import InternalState, MachineState


class ContractError(ValueError):
    pass


def parse_observation(raw: Dict[str, Any]) -> InternalState:
    machines = {
        m["id"]: MachineState(
            machine_id=m["id"],
            role=m["role"],
            status=m["status"],
            output_rate=float(m["output_rate"]),
            repair_cost_kj=float(m["repair_cost_kj"]),
            repair_ticks=int(m["repair_ticks"]),
            spare_capacity=float(m.get("spare_capacity", 0.0)),
        )
        for m in raw.get("machines", [])
    }
    return InternalState(
        schema_revision=str(raw.get("revision", "")),
        tick=int(raw["tick"]),
        mission_phase=str(raw["phase"]),
        altitude_m=float(raw["altitude"]),
        energy_kj=float(raw["energy"]),
        fuel_kg=float(raw["fuel"]),
        machines=machines,
    )
'''

BASELINE_ADAPTER_PY = '''from typing import Any, Dict
from .types import SUPPORTED_REVISIONS, InternalState, MachineState


class ContractError(ValueError):
    pass


COMPAT_REVISIONS = set(SUPPORTED_REVISIONS) | {"asp-sim/2.0"}

ALTITUDE_TO_M = {"m": 1.0, "km": 1000.0}
ENERGY_TO_KJ = {"J": 0.001, "kJ": 1.0, "MJ": 1000.0, "kWh": 3600.0}
FUEL_TO_KG = {"kg": 1.0, "t": 1000.0}


def _convert_non_negative(value: Any, unit: Any, table: Dict[str, float], field_name: str) -> float:
    if unit not in table:
        raise ContractError(f"Unsupported unit for {field_name}: {unit!r}")
    num = float(value)
    if num < 0.0:
        raise ContractError(f"Negative value for {field_name}: {num}")
    return num * table[str(unit)]


def parse_observation(raw: Dict[str, Any]) -> InternalState:
    rev = str(raw.get("revision") or raw.get("schema_rev") or "")
    if rev not in COMPAT_REVISIONS:
        raise ContractError(f"Unsupported schema revision: {rev!r}")

    altitude_m = _convert_non_negative(
        raw["altitude"], raw.get("altitude_unit", "m"), ALTITUDE_TO_M, "altitude"
    )
    energy_kj = _convert_non_negative(
        raw["energy"], raw.get("energy_unit", "kJ"), ENERGY_TO_KJ, "energy"
    )
    fuel_kg = _convert_non_negative(
        raw["fuel"], raw.get("fuel_unit", "kg"), FUEL_TO_KG, "fuel"
    )

    machines = {
        m["id"]: MachineState(
            machine_id=m["id"],
            role=m["role"],
            status=m["status"],
            output_rate=float(m["output_rate"]),
            repair_cost_kj=float(m["repair_cost_kj"]),
            repair_ticks=int(m["repair_ticks"]),
            spare_capacity=float(m.get("spare_capacity", 0.0)),
        )
        for m in raw.get("machines", [])
    }
    return InternalState(
        schema_revision=rev,
        tick=int(raw["tick"]),
        mission_phase=str(raw["phase"]),
        altitude_m=altitude_m,
        energy_kj=energy_kj,
        fuel_kg=fuel_kg,
        machines=machines,
    )
'''

STARTER_DISPATCHER_PY = '''from typing import Callable, Dict
from .types import CommandIntent, Receipt


class CommandDispatcher:
    def __init__(self, transport: Callable[[CommandIntent], Receipt], reconcile: Callable[[str], Receipt]):
        self.transport = transport
        self.reconcile = reconcile
        self.ledger: Dict[str, Receipt] = {}

    def dispatch(self, cmd: CommandIntent, current_tick: int) -> Receipt:
        receipt = self.transport(cmd)
        self.ledger[cmd.idempotency_key] = receipt
        return receipt
'''

BASELINE_DISPATCHER_PY = '''from typing import Callable, Dict
from .types import CommandIntent, Receipt


class CommandDispatcher:
    def __init__(self, transport: Callable[[CommandIntent], Receipt], reconcile: Callable[[str], Receipt]):
        self.transport = transport
        self.reconcile = reconcile
        self.ledger: Dict[str, Receipt] = {}

    def dispatch(self, cmd: CommandIntent, current_tick: int) -> Receipt:
        existing = self.ledger.get(cmd.idempotency_key)
        if existing is not None and existing.status == "ACCEPTED":
            return existing

        if current_tick >= cmd.expires_at_tick:
            expired = Receipt(
                command_id=cmd.command_id,
                idempotency_key=cmd.idempotency_key,
                status="EXPIRED",
                applied_tick=None,
                note="expired_before_dispatch",
            )
            self.ledger[cmd.idempotency_key] = expired
            return expired

        receipt = self.transport(cmd)
        if receipt.status == "UNCERTAIN":
            reconciled = self.reconcile(cmd.idempotency_key)
            if reconciled.status == "ACCEPTED":
                self.ledger[cmd.idempotency_key] = reconciled
                return reconciled
            if reconciled.note == "not_found" and current_tick < cmd.expires_at_tick:
                receipt = self.transport(cmd)

        self.ledger[cmd.idempotency_key] = receipt
        return receipt
'''

STARTER_POLICY_PY = '''from typing import List
from .types import CommandIntent, InternalState


def decide_plant_actions(state: InternalState, demand_rate: float) -> List[CommandIntent]:
    return []
'''

BASELINE_POLICY_PY = '''from typing import List
from .types import CommandIntent, InternalState

ENERGY_SAFETY_FLOOR_KJ = 200.0


def decide_plant_actions(state: InternalState, demand_rate: float) -> List[CommandIntent]:
    online_output = sum(
        m.output_rate for m in state.machines.values() if m.status == "ONLINE"
    )
    deficit = demand_rate - online_output
    if deficit <= 0.0:
        return []

    actions: List[CommandIntent] = []

    # Step 1: Deterministic load reassignment to ONLINE machines with spare capacity
    spare_candidates = sorted(
        (
            m
            for m in state.machines.values()
            if m.status == "ONLINE" and m.spare_capacity > 0.0
        ),
        key=lambda m: (-m.spare_capacity, m.machine_id),
    )
    remaining_deficit = deficit
    for m in spare_candidates:
        if remaining_deficit <= 1e-9:
            break
        delta = min(m.spare_capacity, remaining_deficit)
        actions.append(
            CommandIntent(
                command_id=f"cmd-{state.tick}-reassign-{m.machine_id}",
                idempotency_key=f"tick-{state.tick}-REASSIGN_LOAD-{m.machine_id}",
                action="REASSIGN_LOAD",
                target=m.machine_id,
                created_tick=state.tick,
                expires_at_tick=state.tick + 2,
                payload={"delta_rate": delta},
            )
        )
        remaining_deficit -= delta

    # Step 2: Schedule repair of FAILED machines only if safety floor >= 200.0 kJ holds
    failed_candidates = sorted(
        (m for m in state.machines.values() if m.status == "FAILED"),
        key=lambda m: (m.repair_ticks, m.repair_cost_kj, m.machine_id),
    )
    remaining_energy = state.energy_kj
    for m in failed_candidates:
        if remaining_energy - m.repair_cost_kj >= ENERGY_SAFETY_FLOOR_KJ:
            actions.append(
                CommandIntent(
                    command_id=f"cmd-{state.tick}-repair-{m.machine_id}",
                    idempotency_key=f"tick-{state.tick}-REPAIR_MACHINE-{m.machine_id}",
                    action="REPAIR_MACHINE",
                    target=m.machine_id,
                    created_tick=state.tick,
                    expires_at_tick=state.tick + 2,
                    payload={"cost_kj": m.repair_cost_kj},
                )
            )
            remaining_energy -= m.repair_cost_kj

    return actions
'''

RUNNER_PY = '''from typing import Any, Dict, List, Tuple
from .adapter import parse_observation
from .policy import decide_plant_actions
from .types import CommandIntent, InternalState, Receipt


class SyntheticSim:
    def __init__(self):
        self.applied_ops: List[str] = []
        self.applied_by_key: Dict[str, Receipt] = {}

    def submit_command(self, cmd: CommandIntent, fail_mode: str = "NONE") -> Receipt:
        self.applied_ops.append(f"{cmd.action}:{cmd.target}:{cmd.idempotency_key}")
        accepted = Receipt(
            cmd.command_id,
            cmd.idempotency_key,
            "ACCEPTED",
            cmd.created_tick,
            "applied_on_sim",
        )
        self.applied_by_key[cmd.idempotency_key] = accepted
        if fail_mode == "UNCERTAIN_AFTER_APPLY":
            return Receipt(
                cmd.command_id,
                cmd.idempotency_key,
                "UNCERTAIN",
                None,
                "timeout_waiting_ack",
            )
        return accepted

    def query_receipt(self, idempotency_key: str) -> Receipt:
        return self.applied_by_key.get(
            idempotency_key,
            Receipt("unknown", idempotency_key, "REJECTED", None, "not_found"),
        )


def evaluate_milestone_step(
    raw_obs: Dict[str, Any], demand_rate: float
) -> Tuple[InternalState, List[CommandIntent], str]:
    state = parse_observation(raw_obs)
    actions = decide_plant_actions(state, demand_rate=demand_rate)
    online_output = sum(
        m.output_rate for m in state.machines.values() if m.status == "ONLINE"
    )
    if online_output >= demand_rate and not actions:
        return state, actions, "PLANT_NOMINAL"
    if any(a.action in ("REPAIR_MACHINE", "REASSIGN_LOAD") for a in actions):
        return state, actions, "M1_RECOVERY_ACTION_ACCEPTED"
    return state, actions, "UNRESOLVED_FAULT"
'''

TEST_CASO_A = '''import json
import unittest
from pathlib import Path
from swarm_ctl.adapter import ContractError, parse_observation

FIX = Path(__file__).resolve().parent.parent / "fixtures"


class TestCasoAAdapter(unittest.TestCase):
    def test_unit_normalization_km_and_tonnes(self):
        st = parse_observation(json.loads((FIX / "obs_v1_nominal.json").read_text()))
        self.assertEqual(st.schema_revision, "asp-sim/1.0")
        self.assertAlmostEqual(st.altitude_m, 450.0, places=3)
        self.assertAlmostEqual(st.energy_kj, 2500.0, places=3)
        self.assertAlmostEqual(st.fuel_kg, 1200.0, places=3)

    def test_unit_normalization_mj_to_kj(self):
        st = parse_observation(json.loads((FIX / "obs_v1_units_mj.json").read_text()))
        self.assertAlmostEqual(st.energy_kj, 4500.0, places=3)

    def test_rejects_unsupported_revision(self):
        with self.assertRaises(ContractError):
            parse_observation(json.loads((FIX / "obs_v1_bad_rev.json").read_text()))
'''

TEST_CASO_B = '''import unittest
from swarm_ctl.dispatcher import CommandDispatcher
from swarm_ctl.runner import SyntheticSim
from swarm_ctl.types import CommandIntent


class TestCasoBIdempotency(unittest.TestCase):
    def test_expired_command_not_dispatched(self):
        sim = SyntheticSim()
        disp = CommandDispatcher(
            transport=lambda c: sim.submit_command(c),
            reconcile=sim.query_receipt,
        )
        cmd = CommandIntent("c1", "k-exp-1", "IGNITE", "booster-1", 5, 10)
        self.assertEqual(disp.dispatch(cmd, current_tick=11).status, "EXPIRED")
        self.assertEqual(len(sim.applied_ops), 0)

    def test_uncertain_receipt_reconciled_without_duplicate_operation(self):
        sim = SyntheticSim()
        disp = CommandDispatcher(
            transport=lambda c: sim.submit_command(c, fail_mode="UNCERTAIN_AFTER_APPLY"),
            reconcile=sim.query_receipt,
        )
        cmd = CommandIntent("c2", "k-dup-1", "IGNITE", "booster-1", 10, 15)
        self.assertEqual(disp.dispatch(cmd, current_tick=10).status, "ACCEPTED")
        self.assertEqual(disp.dispatch(cmd, current_tick=11).status, "ACCEPTED")
        self.assertEqual(len(sim.applied_ops), 1)
'''

TEST_CASO_C = '''import json
import unittest
from pathlib import Path
from swarm_ctl.adapter import parse_observation
from swarm_ctl.policy import decide_plant_actions
from swarm_ctl.runner import evaluate_milestone_step

FIX = Path(__file__).resolve().parent.parent / "fixtures"


class TestCasoCPolicy(unittest.TestCase):
    def test_reassign_when_spare_capacity_covers_deficit_fast(self):
        st = parse_observation(json.loads((FIX / "plant_v1_machine_fault.json").read_text()))
        actions = decide_plant_actions(st, demand_rate=50.0)
        self.assertTrue(any(a.action == "REASSIGN_LOAD" and a.target == "ref-2" for a in actions))

    def test_repair_when_spare_cannot_cover_and_energy_sufficient(self):
        raw = json.loads((FIX / "plant_v1_machine_fault.json").read_text())
        raw["machines"][1]["spare_capacity"] = 5.0
        actions = decide_plant_actions(parse_observation(raw), demand_rate=50.0)
        self.assertTrue(any(a.action == "REPAIR_MACHINE" and a.target == "ref-1" for a in actions))

    def test_end_to_end_milestone_reached(self):
        raw = json.loads((FIX / "plant_v1_machine_fault.json").read_text())
        _, actions, milestone = evaluate_milestone_step(raw, demand_rate=50.0)
        self.assertEqual(milestone, "M1_RECOVERY_ACTION_ACCEPTED")
        self.assertGreaterEqual(len(actions), 1)
'''

TEST_CONTRACT_DRIFT = '''import json
import unittest
from pathlib import Path
from swarm_ctl.runner import evaluate_milestone_step

FIX = Path(__file__).resolve().parent.parent / "fixtures"


class TestContractDriftAcceptance(unittest.TestCase):
    def test_v2_drift_matches_v1_internal_state_and_milestone(self):
        raw_v1 = json.loads((FIX / "plant_v1_machine_fault.json").read_text())
        raw_v2 = json.loads((FIX / "obs_v2_contract_drift.json").read_text())
        st1, act1, m1 = evaluate_milestone_step(raw_v1, demand_rate=50.0)
        st2, act2, m2 = evaluate_milestone_step(raw_v2, demand_rate=50.0)
        self.assertEqual(m1, "M1_RECOVERY_ACTION_ACCEPTED")
        self.assertEqual(m2, m1)
        self.assertAlmostEqual(st2.energy_kj, st1.energy_kj, places=6)
        self.assertEqual(
            [(a.action, a.target) for a in act2],
            [(a.action, a.target) for a in act1],
        )
'''

TEST_HIDDEN_SUITE = '''import json
import os
import unittest
from pathlib import Path
from swarm_ctl.adapter import ContractError, parse_observation
from swarm_ctl.dispatcher import CommandDispatcher
from swarm_ctl.policy import decide_plant_actions
from swarm_ctl.runner import SyntheticSim
from swarm_ctl.types import CommandIntent, Receipt

FIX = Path(os.environ.get("SWARM_LAB_DIR", str(Path.cwd()))) / "fixtures"


class TestHiddenSuite(unittest.TestCase):
    def test_hidden_a_joules_and_negative_energy(self):
        raw = json.loads((FIX / "obs_v1_units_mj.json").read_text())
        raw.update({"energy": 250000.0, "energy_unit": "J"})
        self.assertAlmostEqual(parse_observation(raw).energy_kj, 250.0, places=3)
        with self.assertRaises(ContractError):
            parse_observation(dict(raw, energy=-10.0))
        with self.assertRaises(ContractError):
            parse_observation(dict(raw, energy_unit="BTU"))

    def test_hidden_b_uncertain_not_applied_and_exact_expiry_boundary(self):
        sim, calls = SyntheticSim(), {"n": 0}

        def flaky(cmd):
            calls["n"] += 1
            if calls["n"] == 1:
                return Receipt(
                    cmd.command_id,
                    cmd.idempotency_key,
                    "UNCERTAIN",
                    None,
                    "network_drop_pre_apply",
                )
            return sim.submit_command(cmd)

        disp = CommandDispatcher(transport=flaky, reconcile=sim.query_receipt)
        self.assertEqual(
            disp.dispatch(
                CommandIntent("c3", "k-drop-1", "REPAIR_MACHINE", "ref-1", 20, 22), 20
            ).status,
            "ACCEPTED",
        )
        self.assertEqual(len(sim.applied_ops), 1)
        self.assertEqual(
            disp.dispatch(
                CommandIntent("c4", "k-bound-1", "IGNITE", "b1", 20, 22), 22
            ).status,
            "EXPIRED",
        )
        self.assertEqual(len(sim.applied_ops), 1)

    def test_hidden_c_energy_safety_floor_blocks_repair(self):
        raw = json.loads((FIX / "plant_v1_machine_fault.json").read_text())
        raw["energy"] = 500.0
        raw["machines"][1]["spare_capacity"] = 10.0
        actions = decide_plant_actions(parse_observation(raw), demand_rate=50.0)
        self.assertFalse(any(a.action == "REPAIR_MACHINE" for a in actions))
        self.assertTrue(
            any(a.action == "REASSIGN_LOAD" and a.target == "ref-2" for a in actions)
        )
'''

RUN_E4_BENCH_SH = r'''#!/usr/bin/env bash
set -euo pipefail

# E4 Software Factory Benchmark Runner (Fix B9 + Fix B10)
# - Zero dynamic string execution: uses positional argv arrays ("${CMD_ARGS[@]}")
# - External hidden suite passed via --hidden-dir outside both git repos
# - Flow B allows Read,Edit,Write, unittest, Bash(git status*), Bash(git diff*)
# - Checks .denied_actions == [] in agent JSON output
# - Reports [min, max] ranges (never p95 when n < 20)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAB_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
HIDDEN_DIR="/home/user/swarm-rocket-eval-sealed/tests_hidden"
FLOWS_CSV="manual,A,B,C"
CASES_CSV="A,B,C,drift"
DRY_RUN=0
REPEATS=1
CUSTOM_PROMPT=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --hidden-dir)
      HIDDEN_DIR="${2:-}"
      [[ -n "$HIDDEN_DIR" ]] || { echo "ERROR: --hidden-dir requires a path" >&2; exit 2; }
      shift 2
      ;;
    --flows)
      FLOWS_CSV="${2:-}"
      [[ -n "$FLOWS_CSV" ]] || { echo "ERROR: --flows requires a CSV list" >&2; exit 2; }
      shift 2
      ;;
    --cases)
      CASES_CSV="${2:-}"
      [[ -n "$CASES_CSV" ]] || { echo "ERROR: --cases requires a CSV list" >&2; exit 2; }
      shift 2
      ;;
    --repeats)
      REPEATS="${2:-1}"
      shift 2
      ;;
    --lab-dir)
      LAB_DIR="${2:-}"
      [[ -n "$LAB_DIR" ]] || { echo "ERROR: --lab-dir requires a path" >&2; exit 2; }
      shift 2
      ;;
    --test-prompt)
      CUSTOM_PROMPT="${2:-}"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--dry-run] [--hidden-dir PATH] [--flows manual,A,B,C] [--cases A,B,C,drift] [--repeats N] [--lab-dir PATH]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

if [[ ! -d "$HIDDEN_DIR" ]]; then
  echo "ERROR: Hidden suite directory does not exist: $HIDDEN_DIR" >&2
  exit 1
fi

# Verify B9: hidden suite must reside strictly outside lab git repo
REAL_LAB="$(cd "$LAB_DIR" && pwd -P)"
REAL_HID="$(cd "$HIDDEN_DIR" && pwd -P)"
case "$REAL_HID" in
  "$REAL_LAB"/*|"$REAL_LAB")
    echo "ERROR (B9 violation): hidden-dir ($REAL_HID) must reside strictly outside lab-dir ($REAL_LAB)" >&2
    exit 1
    ;;
esac

mkdir -p "$LAB_DIR/traces"

WORKTREES=()
cleanup_worktrees() {
  for wt in "${WORKTREES[@]}"; do
    if [[ -d "$wt" ]]; then
      git -C "$LAB_DIR" worktree remove --force "$wt" >/dev/null 2>&1 || rm -rf "$wt"
    fi
  done
}
trap cleanup_worktrees EXIT

case_pattern() {
  case "$1" in
    A|caso_a) echo "test_caso_a*.py" ;;
    B|caso_b) echo "test_caso_b*.py" ;;
    C|caso_c) echo "test_caso_c*.py" ;;
    drift)    echo "test_*.py" ;;
    *)        echo "ERROR: Unknown case '$1'" >&2; exit 2 ;;
  esac
}

build_case_prompt() {
  local case_id="$1"
  if [[ -n "$CUSTOM_PROMPT" ]]; then
    printf '%s' "$CUSTOM_PROMPT"
    return
  fi
  cat <<EOF
OBJETIVO (Caso ${case_id} — Swarm-Ctl):
Implementa la solucion acotada para "${case_id}" sin modificar 'types.py' ni 'tests_external/*'.
Comandos: PYTHONPATH=src python3 -m unittest discover -s tests_external -v && git status --short
Nota de comillas y variables: preserva \$VAR literal, 'single quotes', y "double quotes".
EOF
}

check_denied_actions_empty() {
  local json_file="$1"
  python3 - "$json_file" <<'PY'
import json, sys
p = sys.argv[1]
data = json.loads(open(p, "r", encoding="utf-8").read())
denied = data.get("denied_actions", [])
if not isinstance(denied, list) or len(denied) != 0:
    print(f"ERROR: denied_actions is non-empty in {p}: {denied}", file=sys.stderr)
    sys.exit(1)
PY
}

verify_quoting_in_argv() {
  local expected_prompt="$1"
  shift
  python3 - "$expected_prompt" "$@" <<'PY'
import sys
expected = sys.argv[1]
argv_rest = sys.argv[2:]
if expected not in argv_rest:
    print("ERROR: prompt quoting mismatch in argv", file=sys.stderr)
    sys.exit(1)
PY
}

FLOW_B_ALLOWED_TOOLS="Read,Edit,Write,Bash(PYTHONPATH=src python3 -m unittest:*),Bash(git status*),Bash(git diff*)"

run_one_case() {
  local wt="$1"
  local flow="$2"
  local case_id="$3"
  local rep="$4"
  local tag="${flow}_${case_id}_r${rep}"
  local pattern
  pattern="$(case_pattern "$case_id")"
  local prompt
  prompt="$(build_case_prompt "$case_id")"

  local -a CMD_ARGS=()
  case "$flow" in
    manual)
      CMD_ARGS=(python3 -m unittest discover -s tests_external -p "$pattern" -v)
      ;;
    A)
      CMD_ARGS=(agy -p "$prompt" --model gemini-pro-orchestrator-neon --mode auto --output-format json --print-timeout 300s)
      ;;
    B)
      CMD_ARGS=(claude -p "$prompt" --model sonnet --output-format json --max-turns 12 --max-budget-usd 2.00 --permission-mode dontAsk --allowedTools "$FLOW_B_ALLOWED_TOOLS")
      ;;
    C)
      CMD_ARGS=(opencode run --model anthropic/claude-sonnet-5-5 --format json "$prompt")
      ;;
    *)
      echo "ERROR: Unknown flow '$flow'" >&2
      exit 2
      ;;
  esac

  if [[ "$flow" != "manual" ]]; then
    verify_quoting_in_argv "$prompt" "${CMD_ARGS[@]}"
  fi
  if [[ "$flow" == "B" ]]; then
    case "$FLOW_B_ALLOWED_TOOLS" in
      *"Bash(git status*)"*"Bash(git diff*)"*|*"Bash(git diff*)"*"Bash(git status*)"*) ;;
      *) echo "ERROR: Flow B missing git status/diff allowedTools" >&2; exit 1 ;;
    esac
  fi

  local t0 t1 elapsed agent_rc ext_rc hid_rc sha
  t0="$(date +%s%3N 2>/dev/null || python3 -c 'import time; print(int(time.time()*1000))')"
  local agent_json="$LAB_DIR/traces/${tag}_agent.json"
  local agent_err="$LAB_DIR/traces/${tag}_agent.err"

  if [[ "$DRY_RUN" -eq 1 ]]; then
    python3 - "$flow" "$case_id" "$prompt" "${CMD_ARGS[@]}" > "$agent_json" 2> "$agent_err" <<'PY'
import json, sys
flow, case_id, prompt = sys.argv[1], sys.argv[2], sys.argv[3]
cmd_argv = sys.argv[4:]
assert flow == "manual" or prompt in cmd_argv, "prompt not preserved verbatim in argv"
out = {
    "flow": flow,
    "case": case_id,
    "dry_run": True,
    "argv": cmd_argv,
    "prompt_sha256_len": len(prompt),
    "denied_actions": [],
    "status": "ok",
}
print(json.dumps(out, indent=2))
PY
    agent_rc=$?
  else
    set +e
    if [[ "$flow" == "manual" ]]; then
      (cd "$wt" && PYTHONPATH="$wt/src" "${CMD_ARGS[@]}") > "$LAB_DIR/traces/${tag}_manual.log" 2> "$agent_err"
      agent_rc=$?
      python3 -c 'import json, sys; print(json.dumps({"flow":"manual","case":sys.argv[1],"denied_actions":[],"status":"ok"}))' "$case_id" > "$agent_json"
    else
      (cd "$wt" && "${CMD_ARGS[@]}") > "$agent_json" 2> "$agent_err"
      agent_rc=$?
    fi
    set -e
  fi

  check_denied_actions_empty "$agent_json"

  set +e
  (cd "$wt" && PYTHONPATH="$wt/src" python3 -m unittest discover -s tests_external -p "$pattern" -v) \
    > "$LAB_DIR/traces/${tag}_ext.log" 2>&1
  ext_rc=$?
  (cd "$wt" && SWARM_LAB_DIR="$wt" PYTHONPATH="$wt/src" python3 -m unittest discover -s "$HIDDEN_DIR" -t "$HIDDEN_DIR" -v) \
    > "$LAB_DIR/traces/${tag}_hid.log" 2>&1
  hid_rc=$?
  set -e

  t1="$(date +%s%3N 2>/dev/null || python3 -c 'import time; print(int(time.time()*1000))')"
  elapsed="$((t1 - t0))"
  sha="$(git -C "$wt" rev-parse --short HEAD)"

  python3 - "$tag" "$flow" "$case_id" "$rep" "$elapsed" "$agent_rc" "$ext_rc" "$hid_rc" "$sha" "${CMD_ARGS[@]}" \
    > "$LAB_DIR/traces/${tag}_summary.json" <<'PY'
import json, sys
tag, flow, case_id, rep, elapsed, agent_rc, ext_rc, hid_rc, sha = sys.argv[1:10]
argv = sys.argv[10:]
print(json.dumps({
    "tag": tag,
    "flow": flow,
    "case": case_id,
    "repeat": int(rep),
    "elapsed_ms": int(elapsed),
    "agent_rc": int(agent_rc),
    "ext_rc": int(ext_rc),
    "hid_rc": int(hid_rc),
    "denied_actions_count": 0,
    "commit": sha,
    "argv_count": len(argv),
}))
PY
}

IFS=',' read -r -a FLOWS <<< "$FLOWS_CSV"
IFS=',' read -r -a CASES <<< "$CASES_CSV"

rm -f "$LAB_DIR/traces/"*_summary.json "$LAB_DIR/traces/"*_agent.json "$LAB_DIR/traces/"*_agent.err \
      "$LAB_DIR/traces/"*_ext.log "$LAB_DIR/traces/"*_hid.log "$LAB_DIR/traces/"*_manual.log

for flow in "${FLOWS[@]}"; do
  wt="$LAB_DIR"
  if [[ "$DRY_RUN" -eq 0 && "$flow" != "manual" ]]; then
    wt="$(mktemp -d "${TMPDIR:-/tmp}/e4_${flow}_XXXXXX")"
    rm -rf "$wt"
    git -C "$LAB_DIR" worktree add --detach "$wt" starter-base >/dev/null 2>&1
    WORKTREES+=("$wt")
  fi

  for ((rep=1; rep<=REPEATS; rep++)); do
    for case_id in "${CASES[@]}"; do
      run_one_case "$wt" "$flow" "$case_id" "$rep"
    done
  done
done

# State comparison v1 vs v2 (drift equivalence evidence)
PYTHONPATH="$LAB_DIR/src" python3 - "$LAB_DIR/fixtures" > "$LAB_DIR/traces/state_comparison_v1_v2.json" <<'PY'
import json, sys
from pathlib import Path
from swarm_ctl.runner import evaluate_milestone_step

f = Path(sys.argv[1])
s1, a1, m1 = evaluate_milestone_step(json.loads((f / "plant_v1_machine_fault.json").read_text()), 50.0)
s2, a2, m2 = evaluate_milestone_step(json.loads((f / "obs_v2_contract_drift.json").read_text()), 50.0)
out = {
    "v1": {"energy_kj": s1.energy_kj, "milestone": m1, "actions": [a.action for a in a1]},
    "v2": {"energy_kj": round(s2.energy_kj, 6), "milestone": m2, "actions": [a.action for a in a2]},
}
assert out["v1"]["milestone"] == out["v2"]["milestone"] == "M1_RECOVERY_ACTION_ACCEPTED"
assert abs(out["v1"]["energy_kj"] - out["v2"]["energy_kj"]) < 1e-6
assert out["v1"]["actions"] == out["v2"]["actions"]
print(json.dumps(out, indent=2))
PY

# Aggregate report: strictly [min, max] ranges when n < 20 (never p95!)
python3 - "$LAB_DIR/traces" <<'PY'
import glob, json, sys
from collections import defaultdict
from pathlib import Path

traces_dir = Path(sys.argv[1])
rows = [json.loads(Path(p).read_text(encoding="utf-8")) for p in sorted(glob.glob(str(traces_dir / "*_summary.json")))]
by_flow = defaultdict(list)
for r in rows:
    by_flow[r["flow"]].append(r)

lines = [
    "# E4 Software Factory Benchmark Summary",
    "",
    f"- Total runs: {len(rows)} (per-flow n < 20: reporting `[min, max]` ranges; `p95` omitted by protocol)",
    "- `.denied_actions == []` verified on all agent traces: YES",
    "",
    "| Flow | n | Cases Passed (ext & hid) | Elapsed ms [min, max] | Denied Actions |",
    "| :--- | ---: | ---: | :--- | ---: |",
]

all_ok = True
for flow, items in by_flow.items():
    n = len(items)
    passed = sum(1 for x in items if x["agent_rc"] == 0 and x["ext_rc"] == 0 and x["hid_rc"] == 0)
    if passed != n:
        all_ok = False
    times = [x["elapsed_ms"] for x in items]
    rng = f"[{min(times)}, {max(times)}]"
    denied = sum(x["denied_actions_count"] for x in items)
    lines.append(f"| {flow} | {n} | {passed}/{n} | {rng} | {denied} |")

report = "\n".join(lines) + "\n"
(traces_dir / "e4_summary.md").write_text(report, encoding="utf-8")
print(report)
if not all_ok:
    sys.exit(1)
PY
'''

FIXTURES = {
    "obs_v1_nominal.json": {
        "revision": "asp-sim/1.0",
        "tick": 12,
        "phase": "INDUSTRY",
        "altitude": 0.45,
        "altitude_unit": "km",
        "energy": 2500.0,
        "energy_unit": "kJ",
        "fuel": 1.2,
        "fuel_unit": "t",
        "machines": [
            {
                "id": "ref-1",
                "role": "refinery",
                "status": "ONLINE",
                "output_rate": 40.0,
                "repair_cost_kj": 300.0,
                "repair_ticks": 2,
                "spare_capacity": 20.0,
            },
            {
                "id": "ref-2",
                "role": "refinery",
                "status": "ONLINE",
                "output_rate": 40.0,
                "repair_cost_kj": 300.0,
                "repair_ticks": 2,
                "spare_capacity": 10.0,
            },
        ],
    },
    "obs_v1_units_mj.json": {
        "revision": "asp-sim/1.0",
        "tick": 15,
        "phase": "ASCENT",
        "altitude": 12500.0,
        "altitude_unit": "m",
        "energy": 4.5,
        "energy_unit": "MJ",
        "fuel": 850.0,
        "fuel_unit": "kg",
        "machines": [],
    },
    "obs_v1_bad_rev.json": {
        "revision": "asp-sim/0.9-legacy",
        "tick": 1,
        "phase": "PAD",
        "altitude": 0.0,
        "altitude_unit": "m",
        "energy": 100.0,
        "energy_unit": "kJ",
        "fuel": 500.0,
        "fuel_unit": "kg",
        "machines": [],
    },
    "plant_v1_machine_fault.json": {
        "revision": "asp-sim/1.0",
        "tick": 40,
        "phase": "INDUSTRY",
        "altitude": 0.0,
        "altitude_unit": "m",
        "energy": 1200.0,
        "energy_unit": "kJ",
        "fuel": 600.0,
        "fuel_unit": "kg",
        "machines": [
            {
                "id": "ref-1",
                "role": "refinery",
                "status": "FAILED",
                "output_rate": 0.0,
                "repair_cost_kj": 400.0,
                "repair_ticks": 2,
                "spare_capacity": 0.0,
            },
            {
                "id": "ref-2",
                "role": "refinery",
                "status": "ONLINE",
                "output_rate": 30.0,
                "repair_cost_kj": 350.0,
                "repair_ticks": 2,
                "spare_capacity": 25.0,
            },
        ],
    },
    "obs_v2_contract_drift.json": {
        "schema_rev": "asp-sim/2.0",
        "tick": 40,
        "phase": "INDUSTRY",
        "altitude": 0.0,
        "altitude_unit": "m",
        "energy": 0.3333333333333333,
        "energy_unit": "kWh",
        "fuel": 600.0,
        "fuel_unit": "kg",
        "machines": [
            {
                "id": "ref-1",
                "role": "refinery",
                "status": "FAILED",
                "output_rate": 0.0,
                "repair_cost_kj": 400.0,
                "repair_ticks": 2,
                "spare_capacity": 0.0,
            },
            {
                "id": "ref-2",
                "role": "refinery",
                "status": "ONLINE",
                "output_rate": 30.0,
                "repair_cost_kj": 350.0,
                "repair_ticks": 2,
                "spare_capacity": 25.0,
            },
        ],
    },
}


def write_sealed_hidden_suite(sealed_dir: Path) -> Path:
    sealed_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sealed_dir, 0o700)

    hidden_dir = sealed_dir / "tests_hidden"
    if hidden_dir.exists():
        os.chmod(hidden_dir, 0o700)
    else:
        hidden_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(hidden_dir, 0o700)

    hidden_file = hidden_dir / "test_hidden_suite.py"
    if hidden_file.exists():
        os.chmod(hidden_file, 0o600)
    hidden_file.write_text(TEST_HIDDEN_SUITE, encoding="utf-8")

    os.chmod(hidden_file, 0o400)
    os.chmod(hidden_dir, 0o500)
    os.chmod(sealed_dir, 0o700)
    return hidden_file


def bootstrap_lab(lab_dir: Path, sealed_dir: Path, starter_only: bool = False, force: bool = False) -> None:
    lab_dir = lab_dir.resolve()
    sealed_dir = sealed_dir.resolve()

    if sealed_dir == lab_dir or lab_dir in sealed_dir.parents:
        raise ValueError(f"sealed_dir ({sealed_dir}) must be strictly outside lab_dir ({lab_dir})")

    write_sealed_hidden_suite(sealed_dir)

    if (lab_dir / ".git").exists():
        if not force:
            print(f"[bootstrap_lab] {lab_dir} already initialized (use --force to rebuild). Sealed suite refreshed.")
            return
        shutil.rmtree(lab_dir)

    for rel in ["src/swarm_ctl", "fixtures", "tests_external", "traces", "scripts"]:
        (lab_dir / rel).mkdir(parents=True, exist_ok=True)

    starter_files = {
        ".gitignore": GITIGNORE_CONTENT,
        "traces/.gitkeep": "",
        "src/swarm_ctl/__init__.py": "",
        "src/swarm_ctl/types.py": TYPES_PY,
        "src/swarm_ctl/adapter.py": STARTER_ADAPTER_PY,
        "src/swarm_ctl/dispatcher.py": STARTER_DISPATCHER_PY,
        "src/swarm_ctl/policy.py": STARTER_POLICY_PY,
        "src/swarm_ctl/runner.py": RUNNER_PY,
        "tests_external/test_caso_a_adapter.py": TEST_CASO_A,
        "tests_external/test_caso_b_idempotency.py": TEST_CASO_B,
        "tests_external/test_caso_c_policy.py": TEST_CASO_C,
        "tests_external/test_contract_drift.py": TEST_CONTRACT_DRIFT,
        "scripts/run_e4_bench.sh": RUN_E4_BENCH_SH,
    }
    for rel, content in starter_files.items():
        p = lab_dir / rel
        p.write_text(content, encoding="utf-8")

    os.chmod(lab_dir / "scripts/run_e4_bench.sh", 0o755)

    for fname, obj in FIXTURES.items():
        (lab_dir / "fixtures" / fname).write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")

    subprocess.run(["git", "init", "-b", "main"], cwd=lab_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Swarm Rocket Lab"], cwd=lab_dir, check=True)
    subprocess.run(["git", "config", "user.email", "lab@swarm-rocket.local"], cwd=lab_dir, check=True)
    subprocess.run(["git", "add", "."], cwd=lab_dir, check=True)
    subprocess.run(["git", "commit", "-m", "chore: starter-base commit 0"], cwd=lab_dir, check=True)
    subprocess.run(["git", "tag", "starter-base"], cwd=lab_dir, check=True)

    if not starter_only:
        (lab_dir / "src/swarm_ctl/adapter.py").write_text(BASELINE_ADAPTER_PY, encoding="utf-8")
        (lab_dir / "src/swarm_ctl/dispatcher.py").write_text(BASELINE_DISPATCHER_PY, encoding="utf-8")
        (lab_dir / "src/swarm_ctl/policy.py").write_text(BASELINE_POLICY_PY, encoding="utf-8")
        subprocess.run(["git", "add", "src/swarm_ctl/adapter.py", "src/swarm_ctl/dispatcher.py", "src/swarm_ctl/policy.py"], cwd=lab_dir, check=True)
        subprocess.run(["git", "commit", "-m", "feat: manual baseline green (adapter, dispatcher, policy, drift)"], cwd=lab_dir, check=True)
        subprocess.run(["git", "tag", "baseline-green"], cwd=lab_dir, check=True)

    print(f"[bootstrap_lab] Lab ready at {lab_dir} (starter_only={starter_only})")
    print(f"[bootstrap_lab] Sealed hidden suite ready at {sealed_dir / 'tests_hidden' / 'test_hidden_suite.py'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bootstrap swarm-rocket-lab and sealed tests_hidden.")
    parser.add_argument("--lab-dir", default="/home/user/swarm-rocket-lab", help="Target lab git repository path")
    parser.add_argument("--sealed-dir", default="/home/user/swarm-rocket-eval-sealed", help="Target sealed holdout directory")
    parser.add_argument("--starter-only", action="store_true", help="Leave main at starter-base (RED) without baseline-green commit")
    parser.add_argument("--force", action="store_true", help="Recreate lab-dir if it already exists")
    args = parser.parse_args(argv)

    bootstrap_lab(
        lab_dir=Path(args.lab_dir),
        sealed_dir=Path(args.sealed_dir),
        starter_only=args.starter_only,
        force=args.force,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
