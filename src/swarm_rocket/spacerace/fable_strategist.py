"""Claude Fable 5.2 Strategist, OutcomeGrader, and DynamicWorkflowRunner for Space Race.

Implements the four official Anthropic architecture patterns adapted for Space Race
Ground-Segment operations while reusing ``swarm_rocket.advisor`` (``Claude5Client``,
``DurableProxyClient``, ``build_claude5_payload``, ``validate_claude5_payload``,
``extract_claude5_text``, ``AdvisorKillSwitch``) and ``swarm_rocket.verified_archive``
(``VerifiedArchive``, ``SessionContextManager``):

1. Prompting Claude Fable 5.2 (``prompting-claude-fable-5-2``):
   - Immutable ``system`` + ``tools`` + append-only message history across a session
     to guarantee Fable 5.2 preserved-thinking prefix-check compliance (no HTTP 400
     ``thinking-block-conversation-mismatch`` errors).
   - Mid-session instructions injected strictly into the newest user turn.
   - Calibrated effort selection (``low`` / ``medium`` / ``high`` / ``xhigh`` / ``max``).
   - Anti-early-stopping completion directives, explicit mission/code ownership,
     explicit routine autonomy boundaries, and ASD-STE100 clear handoff recaps.
   - No reasoning-extraction instructions in response text; graceful handling of
     ``stop_reason == "refusal"`` with secondary-model or deterministic fallback.

2. Plan-Big-Execute-Small (``managed-agents-cma-plan-big-execute-small``):
   - ``FableStrategist`` runs ``claude-fable-5-2`` asynchronously every 15-60 s or on
     crash / RFP / assay triggers against compact telemetry distilled from the local
     SQLite ``SpaceRaceStore`` (0 ms blocking on the 1 s deterministic control loop).
   - Per-tier token/cost metering with configurable session USD spend guardrail.
   - Defaults to disabled unless both ``ANTHROPIC_API_KEY`` and ``FABLE_ENABLED=true``
     are set, with full offline mock/transport injection for tests.

3. Verify-With-Outcome-Grader (``managed-agents-cma-verify-with-outcome-grader``):
   - ``OutcomeGrader`` is a stateless secondary rubric evaluator with zero access to
     the writer's internal context or shortcuts.
   - Evaluates flight/site VM scripts via ``vm_linter`` + ``rk4_twin`` + checkable
     rubric criteria, and validates strategic action batches via ``actions.validate_action``
     plus financial/weather safety invariants, inside a bounded grade-and-revise loop.

4. Dynamic Workflows (``claude-agent-sdk-08-dynamic-workflows``):
   - ``DynamicWorkflowRunner`` provides code-enforced ``parallel`` (barrier fan-out),
     ``pipeline`` (staged streaming), adversarial verification (verify -> skeptic on
     confirmed -> report), RK4 dispersion sweeps, and trajectory sweeps over a bounded
     asyncio worker pool (default 16, configurable 1..256).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import os
import re
import time
from dataclasses import dataclass, field
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

import anthropic
import httpx
import httpx2

from ..advisor import (
    ANTHROPIC_API_VERSION,
    AdvisorKillSwitch,
    Claude5Client,
    DurableProxyClient,
    Observation,
    _HttpxToHttpx2Transport,
    build_claude5_payload,
    extract_claude5_text,
    validate_claude5_payload,
)
from ..verified_archive import (
    SessionContextManager,
    VerifiedArchive,
    VerifiedArchiveProtocol,
    make_strategy_hash,
)

T = TypeVar("T")
R = TypeVar("R")

# ---------------------------------------------------------------------------
# Constants, Effort Levels & Environment Gating
# ---------------------------------------------------------------------------
FABLE_52_MODEL: str = "claude-fable-5-2"
SONNET_55_MODEL: str = "claude-sonnet-5-5"
HAIKU_55_MODEL: str = "claude-haiku-5-5"

FableEffort = Literal["low", "medium", "high", "xhigh", "max"]
FABLE_EFFORT_LEVELS: Tuple[FableEffort, ...] = ("low", "medium", "high", "xhigh", "max")

TriggerKind = Literal["periodic", "crash", "rfp", "assay", "manual"]

MIN_STRATEGIST_INTERVAL_S: float = 15.0
MAX_STRATEGIST_INTERVAL_S: float = 60.0
DEFAULT_STRATEGIST_INTERVAL_S: float = 30.0

DEFAULT_WORKFLOW_CONCURRENCY: int = 16
MAX_WORKFLOW_CONCURRENCY: int = 256
DEFAULT_MAX_TASKS_PER_RUN: int = 1000

# Public list rates ($ / MTok) used for transparent Plan-Big-Execute-Small metering
MODEL_PRICING_PER_MTOK: Dict[str, Dict[str, float]] = {
    "claude-fable-5-2": {"input": 10.0, "output": 50.0, "cache_read": 0.25},
    "claude-fable-5-1": {"input": 10.0, "output": 50.0, "cache_read": 0.25},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.20},
    "claude-haiku-5-5": {"input": 0.5, "output": 2.5, "cache_read": 0.05},
}

_TRUTHY_ENV: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV: frozenset[str] = frozenset({"0", "false", "no", "off"})


def is_fable_enabled() -> bool:
    """Return True iff BOTH ``FABLE_ENABLED=true`` and a non-empty ``ANTHROPIC_API_KEY`` are set."""
    flag = os.environ.get("FABLE_ENABLED", "").strip().lower()
    api_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    return flag in _TRUTHY_ENV and bool(api_key)


def _explicit_fable_disabled_in_env() -> bool:
    raw = os.environ.get("FABLE_ENABLED")
    if raw is None:
        return False
    return raw.strip().lower() in _FALSY_ENV


# ---------------------------------------------------------------------------
# 1. Prompting Claude Fable 5.2 (prompting-claude-fable-5-2)
# ---------------------------------------------------------------------------
_FABLE_OWNERSHIP_DIRECTIVE = (
    "You are the owner and long-term maintainer of this Space Race Ground-Segment "
    "campaign, its onboard flight/site VM programs, and its strategic action policy; "
    "their engineering quality, safety margins, and Net Economic Value (NEV) outcomes "
    "are yours to uphold."
)

_FABLE_FINISHING_WORK_DIRECTIVE = """# Finishing work
Please avoid stopping while you still owe a complete strategic directive, verified action batch, or corrected VM script. Be persistent and do not stop early unless a genuine hard blocker exists.

While concise status notes are welcome, carry on through the entire engineering diagnosis and synthesis without pausing to ask permission or listing unfinished steps. You may encounter ordinary obstacles such as missing optional telemetry fields, linter warnings, RK4 dispersion misses, or tight propellant margins. Diagnose them from the distilled SQLite telemetry and physics bounds, then produce a concrete verified fix rather than stopping prematurely.

Respect deliberate hard blockers: never bypass metered HITL stand fee gates ($2,000 flight / $750 autonomy), never emit unknown action fields (strict deny_unknown_fields), never launch through a scrubbed storm without explicit safety justification, and never touch restricted files or credentials. Report any hard blocker plainly and deliver the best safe alternative."""

_FABLE_AUTONOMY_BOUNDARY_DIRECTIVE = """# Autonomous scope vs. guarded actions
Act autonomously without asking for approval on:
- Analyzing local SQLite telemetry digests, flight playbacks, assay discoveries, and market quotes ($0 DSN cost).
- Designing and revising Python-subset step(telem, mem) and step_site(telem, mem) scripts for local linter and 0.5 s RK4 sweeps.
- Recommending idempotent propellant purchases, refueling batches, blueprint registrations, utility tariffs, and weather-clear launch parameters with explicit launch_azimuth_deg or tof_hours.

Flag explicitly for operator or gate verification before execution:
- Metered HITL stand runs (POST /v1/company/test-stand/flight or /autonomy) that spend $2,000 or $750 cash.
- Irreversible launches with weather_override=true or cash commitments exceeding 40% of liquid cash."""

_FABLE_COMMUNICATING_CLEARLY_DIRECTIVE = """# Communicating clearly
Before proposing changes, state in one opening sentence what telemetry signal triggered this review and what objective you are solving. Close with a short self-contained recap (what you observed, what actions or script patches you produced, and what the deterministic control plane should do next) so a floor judge or operator reading only the final summary has the full picture.

Write for an intelligent, low-context reader in ASD-STE100 Simplified Technical English: short active-voice sentences, one idea per sentence, plain words, and consistent names for assemblies, nodes, commodities, and programs. Put the key decision in the first two sentences. Do not invent abbreviations or undefined jargon. Return strictly valid JSON matching the requested schema."""

_FABLE_DOMAIN_CONTRACT_DIRECTIVE = """# Space Race Ground-Segment contract
- Never assume hosted autopilots: ascent requires explicit throttle=0.0 SECO inside a valid orbit using raw vis-viva calculations; booster_landing and powered_descent require explicit retrograde pitch_deg.
- Every Earth surface launch requires explicit launch_azimuth_deg inside the home spaceport's [min_azimuth_deg, max_azimuth_deg] corridor; every orbital or inter-body transfer requires explicit tof_hours from J2000 Lambert kinematics.
- Onboard VM scripts must obey the strict Python-subset grammar (import math only, == None instead of is, no try/lambda/class, <= 24,576 bytes, <= 4,000 ops/step flight, <= 2,400 ops/tick site).
- Action batches must strictly obey POST /v1/company/actions schemas with zero unknown fields, max 64 actions per batch, and deterministic idempotency keys."""


def build_fable_system_prompt(
    *,
    mission_scope: str = "full_ground_segment",
    include_ownership: bool = True,
    include_progress_updates: bool = True,
    custom_autonomous_actions: Optional[Sequence[str]] = None,
    custom_guardrails: Optional[Sequence[str]] = None,
) -> str:
    """Build an immutable Claude Fable 5.2 system prompt strictly aligned with prompting-claude-fable-5-2.

    Important Fable 5.2 invariants enforced by construction:
    - Never asks the model to reproduce internal reasoning in response text (prevents
      ``reasoning_extraction`` safeguard refusals).
    - Never injects a text token budget (which inflates token spend on Fable 5.2).
    - Never includes legacy anti-thinking phrases ("answer directly without deliberating")
      or "treat that answer as done" lines.
    - Built once per session and kept byte-identical for the lifetime of the session.
    """
    sections: List[str] = [
        f"Role: Space Race Ground-Segment Strategic Planner (scope={mission_scope})."
    ]
    if include_ownership:
        sections.append(_FABLE_OWNERSHIP_DIRECTIVE)
    sections.append(_FABLE_DOMAIN_CONTRACT_DIRECTIVE)
    sections.append(_FABLE_FINISHING_WORK_DIRECTIVE)

    autonomy_block = _FABLE_AUTONOMY_BOUNDARY_DIRECTIVE
    if custom_autonomous_actions:
        extra_auto = "\n".join(f"- {item}" for item in custom_autonomous_actions)
        autonomy_block += f"\n\nAdditional approved autonomous actions:\n{extra_auto}"
    if custom_guardrails:
        extra_guard = "\n".join(f"- {item}" for item in custom_guardrails)
        autonomy_block += f"\n\nAdditional hard guardrails:\n{extra_guard}"
    sections.append(autonomy_block)

    if include_progress_updates:
        sections.append(_FABLE_COMMUNICATING_CLEARLY_DIRECTIVE)

    return "\n\n".join(sections)


FABLE_52_SYSTEM_PROMPT: str = build_fable_system_prompt()


def calibrate_effort(
    trigger_kind: TriggerKind,
    *,
    complexity: Literal["routine", "standard", "hard", "extreme"] = "standard",
    prior_failures: int = 0,
) -> FableEffort:
    """Select calibrated Claude Fable 5.2 effort level per prompting-claude-fable-5-2.

    - ``low``: routine checks, high-volume triage, fast sub-checks.
    - ``medium``: standard 15-60 s periodic reviews, assay/RFP opportunity triage.
    - ``high``: default for hard unattended strategic runs, crash root-cause + VM synthesis.
    - ``xhigh``: repeated failures (>= 2) or extreme multi-body architectural overhauls.
    - ``max``: reserved for explicit open-ended ceiling analysis only.
    """
    if complexity == "extreme":
        return "xhigh"
    if trigger_kind == "crash":
        return "xhigh" if prior_failures >= 2 else "high"
    if complexity == "hard" or prior_failures >= 2:
        return "high"
    if trigger_kind in ("rfp", "assay"):
        return "medium" if complexity != "routine" else "low"
    if trigger_kind == "periodic":
        return "low" if complexity == "routine" else "medium"
    # Manual or unspecified strategic run defaults to high per Fable 5.2 guidance
    return "high"


class FablePrefixMutationError(ValueError):
    """Raised when caller attempts to mutate immutable system/tools/history in an active Fable 5.2 session."""


def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_system_blocks(system: Union[str, Sequence[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    if isinstance(system, str):
        return [{"type": "text", "text": system}]
    return [copy.deepcopy(dict(blk)) for blk in system]


@dataclass
class FableSessionState:
    """Append-only Claude Fable 5.2 conversation state enforcing prefix-check immutability.

    Once initialized, ``system`` and ``tools`` are frozen with a cryptographic SHA-256
    digest. Earlier turns in ``messages`` are never edited or deleted; any new runtime
    instructions are injected strictly into the newest ``user`` turn.
    """

    session_id: str
    system_prompt: str = FABLE_52_SYSTEM_PROMPT
    tools: Tuple[Dict[str, Any], ...] = ()
    model_id: str = FABLE_52_MODEL
    thinking_display: Literal["omitted", "updates", "summarized"] = "updates"
    _messages: List[Dict[str, Any]] = field(default_factory=list, init=False)
    _prefix_hash: str = field(default="", init=False)
    _frozen_system: List[Dict[str, Any]] = field(default_factory=list, init=False)
    _frozen_tools: List[Dict[str, Any]] = field(default_factory=list, init=False)
    _pending_instructions: List[str] = field(default_factory=list, init=False)
    turn_count: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self._frozen_system = _normalize_system_blocks(self.system_prompt)
        self._frozen_tools = [copy.deepcopy(dict(t)) for t in self.tools]
        self._prefix_hash = _canonical_hash(
            {"system": self._frozen_system, "tools": self._frozen_tools}
        )

    @property
    def prefix_hash(self) -> str:
        return self._prefix_hash

    @property
    def system_blocks(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self._frozen_system)

    @property
    def tools_list(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self._frozen_tools)

    @property
    def messages(self) -> List[Dict[str, Any]]:
        return copy.deepcopy(self._messages)

    def assert_prefix_unchanged(
        self,
        *,
        system: Optional[Union[str, Sequence[Mapping[str, Any]]]] = None,
        tools: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> None:
        """Verify candidate system/tools match the frozen session prefix or raise FablePrefixMutationError."""
        cand_sys = self._frozen_system if system is None else _normalize_system_blocks(system)
        cand_tools = (
            self._frozen_tools
            if tools is None
            else [copy.deepcopy(dict(t)) for t in tools]
        )
        cand_hash = _canonical_hash({"system": cand_sys, "tools": cand_tools})
        if cand_hash != self._prefix_hash:
            raise FablePrefixMutationError(
                "Refusing to mutate system prompt or tools mid-conversation on Claude Fable 5.2 "
                "(would trigger HTTP 400 thinking-block-conversation-mismatch). "
                "Inject new instructions via inject_instruction() into the newest user turn "
                "or start a new session."
            )

    def inject_instruction(self, instruction: str) -> None:
        """Queue a mid-conversation instruction to be appended strictly in the newest user turn."""
        clean = str(instruction).strip()
        if clean:
            self._pending_instructions.append(clean)

    def append_user_turn(self, content: Union[str, Mapping[str, Any]]) -> Dict[str, Any]:
        """Append a new user turn (incorporating any queued mid-session instructions) without editing prior turns."""
        if isinstance(content, Mapping):
            body_text = json.dumps(content, sort_keys=True, separators=(",", ":"))
        else:
            body_text = str(content)

        if self._pending_instructions:
            directives_txt = "\n".join(f"- {ins}" for ins in self._pending_instructions)
            body_text = f"[RUNTIME DIRECTIVE UPDATE]\n{directives_txt}\n\n{body_text}"
            self._pending_instructions.clear()

        msg: Dict[str, Any] = {"role": "user", "content": body_text}
        self._messages.append(msg)
        self.turn_count += 1
        return copy.deepcopy(msg)

    def append_assistant_turn(self, content: Union[str, Sequence[Mapping[str, Any]]]) -> Dict[str, Any]:
        """Append assistant response blocks verbatim (preserving any thinking blocks append-only)."""
        if isinstance(content, str):
            msg: Dict[str, Any] = {"role": "assistant", "content": content}
        else:
            msg = {"role": "assistant", "content": [copy.deepcopy(dict(b)) for b in content]}
        self._messages.append(msg)
        return copy.deepcopy(msg)

    def rollback_unanswered_user_turn(self) -> None:
        """Pop the trailing unanswered user turn if an API call failed before producing any assistant reply."""
        if self._messages and self._messages[-1].get("role") == "user":
            self._messages.pop()
            self.turn_count = max(0, self.turn_count - 1)

    def build_payload(
        self,
        *,
        effort: FableEffort = "high",
        max_tokens: int = 2048,
        output_schema: Optional[Dict[str, Any]] = None,
        cache_control: Optional[Dict[str, Any]] = None,
        system_override: Optional[Union[str, Sequence[Mapping[str, Any]]]] = None,
        tools_override: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Build a validated Claude 5.x (API 2026-10-21) payload guaranteeing immutable prefix compliance."""
        if effort not in FABLE_EFFORT_LEVELS:
            raise ValueError(f"Unsupported Fable 5.2 effort {effort!r}; expected one of {FABLE_EFFORT_LEVELS}")

        # Enforce Fable 5.2 immutable prefix check BEFORE hitting the wire
        self.assert_prefix_unchanged(system=system_override, tools=tools_override)

        if not self._messages:
            raise ValueError("Cannot build Fable 5.2 payload with empty messages; append a user turn first.")
        if self._messages[-1].get("role") != "user":
            raise ValueError("Claude 5.x forbids assistant prefill; newest message must have role='user'.")

        thinking_cfg: Dict[str, Any] = {"type": "adaptive"}
        if self.thinking_display != "omitted":
            thinking_cfg["display"] = self.thinking_display

        sys_payload: Any = self.system_blocks
        if cache_control is not None and sys_payload:
            # Attach cache breakpoint on system block cleanly at session prefix (never mutable)
            sys_payload = copy.deepcopy(sys_payload)
            sys_payload[-1]["cache_control"] = dict(cache_control)

        payload = build_claude5_payload(
            model=self.model_id,
            messages=self.messages,
            max_tokens=max_tokens,
            output_schema=output_schema,
            effort=effort,
            thinking=thinking_cfg,
            system=sys_payload,
            tools=self.tools_list if self._frozen_tools else None,
        )
        ok, errs = validate_claude5_payload(payload)
        if not ok:
            raise ValueError(f"Invalid Fable 5.2 payload: {', '.join(errs)}")
        return payload


def build_fable_user_turn(
    digest: Mapping[str, Any],
    *,
    trigger_kind: TriggerKind,
    objective: str,
    verified_top_k: Optional[Sequence[Mapping[str, Any]]] = None,
    additional_instructions: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Construct a structured user-turn payload for Fable 5.2 from distilled local SQLite telemetry."""
    payload: Dict[str, Any] = {
        "trigger_kind": trigger_kind,
        "objective": objective,
        "telemetry_digest": copy.deepcopy(dict(digest)),
    }
    if verified_top_k:
        payload["verified_archive_top_k"] = [copy.deepcopy(dict(e)) for e in verified_top_k]
    if additional_instructions:
        payload["turn_instructions"] = [str(x) for x in additional_instructions]
    return payload


def extract_fable_response(body: Mapping[str, Any]) -> Dict[str, Any]:
    """Parse a Claude Fable 5.2 Messages response including progress thinking blocks and refusal details."""
    stop_reason = str(body.get("stop_reason") or "end_turn")
    stop_details = body.get("stop_details") if isinstance(body.get("stop_details"), Mapping) else {}
    refusal_category: Optional[str] = None
    if stop_reason == "refusal":
        raw_cat = stop_details.get("category")
        refusal_category = str(raw_cat) if raw_cat is not None else "unspecified"

    text, text_err = extract_claude5_text(body)
    progress_updates: List[str] = []
    content = body.get("content")
    if isinstance(content, Sequence) and not isinstance(content, (str, bytes)):
        for blk in content:
            if isinstance(blk, Mapping) and blk.get("type") == "thinking":
                t_txt = blk.get("thinking") or blk.get("text")
                if isinstance(t_txt, str) and t_txt.strip():
                    progress_updates.append(t_txt.strip())

    usage = body.get("usage") if isinstance(body.get("usage"), Mapping) else {}
    return {
        "ok": stop_reason != "refusal" and text is not None,
        "text": text,
        "error_code": "refusal" if stop_reason == "refusal" else text_err,
        "stop_reason": stop_reason,
        "refusal_category": refusal_category,
        "progress_updates": progress_updates,
        "resolved_model_id": str(body.get("model") or FABLE_52_MODEL),
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cache_read_input_tokens": int(usage.get("cache_read_input_tokens") or 0),
        "cache_creation_input_tokens": int(usage.get("cache_creation_input_tokens") or 0),
        "raw_content": list(content) if isinstance(content, Sequence) and not isinstance(content, (str, bytes)) else [],
    }


# ---------------------------------------------------------------------------
# 2. Verify-With-Outcome-Grader (managed-agents-cma-verify-with-outcome-grader)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RubricCriterion:
    """Single checkable rubric item requiring concrete evidence."""

    name: str
    requirement: str
    evidence_expected: str
    critical: bool = True


@dataclass(frozen=True)
class OutcomeRubric:
    """Explicit grading rubric separating checkable criteria from out-of-bounds style nits."""

    name: str
    artifact_kind: Literal["flight_vm", "site_vm", "action_batch", "generic"]
    criteria: Tuple[RubricCriterion, ...]
    no_fire_list: Tuple[str, ...] = (
        "Do not reject for cosmetic whitespace, comments, or variable naming preferences.",
        "Do not demand refactors outside the stated mission objective.",
    )
    feedback_format: str = (
        "Line 1: Criteria N/M passed. Then one bullet per failed criterion with "
        "'Item <name> - FAILED. <concrete reason and remediation>' (one sentence max)."
    )


DEFAULT_FLIGHT_VM_RUBRIC = OutcomeRubric(
    name="space_race_flight_vm_rubric",
    artifact_kind="flight_vm",
    criteria=(
        RubricCriterion(
            name="vm_grammar_and_budgets",
            requirement="Source compiles under Python-subset AST whitelist with entry def step(telem, mem), <= 24,576 bytes, <= 4,000 ops/step, <= 65,536 B mem.",
            evidence_expected="vm_linter.lint_vm_source(source, mode='flight') returns ok=True with zero errors.",
        ),
        RubricCriterion(
            name="explicit_seco_or_attitude",
            requirement="Flight script explicitly commands throttle=0.0 for SECO (ascent) or explicit pitch_deg (landing/descent) without assuming a hosted autopilot.",
            evidence_expected="Source contains explicit throttle and pitch_deg actuator assignments verified during RK4 rollout.",
        ),
        RubricCriterion(
            name="rk4_dispersion_pass",
            requirement="Simulated 0.5 s polar RK4 rollout achieves target outcome across all tested weather/dispersion seeds without exceeding Max-Q or G-load limits.",
            evidence_expected="rk4_twin.simulate_flight_rk4 returns success=True on 100% of seeds.",
        ),
    ),
)

DEFAULT_SITE_VM_RUBRIC = OutcomeRubric(
    name="space_race_site_vm_rubric",
    artifact_kind="site_vm",
    criteria=(
        RubricCriterion(
            name="vm_grammar_and_budgets",
            requirement="Source compiles under Python-subset AST whitelist with entry def step_site(telem, mem), <= 24,576 bytes, <= 2,400 ops/tick, <= 16,384 B mem.",
            evidence_expected="vm_linter.lint_vm_source(source, mode='site') returns ok=True with zero errors.",
        ),
        RubricCriterion(
            name="site_fdir_survival",
            requirement="Site controller survives lunar night, CME storm, 395 K radiator thermal limit, LH2 boiloff, and SEL latch faults.",
            evidence_expected="rk4_twin.simulate_site_autonomy returns survived=True / ok=True with peak_temp_k < 395.0.",
        ),
    ),
)

DEFAULT_ACTION_BATCH_RUBRIC = OutcomeRubric(
    name="space_race_action_batch_rubric",
    artifact_kind="action_batch",
    criteria=(
        RubricCriterion(
            name="batch_size_cap",
            requirement="Batch contains 1..=64 actions (never 0 or >64).",
            evidence_expected="1 <= len(actions) <= 64.",
        ),
        RubricCriterion(
            name="strict_action_schema",
            requirement="Every action passes actions.validate_action with strict deny_unknown_fields and cap validation.",
            evidence_expected="Zero validation errors across all actions in batch.",
        ),
        RubricCriterion(
            name="explicit_astrodynamics",
            requirement="Every launch_transit carries explicit launch_azimuth_deg (Earth surface) or tof_hours (orbital/inter-body).",
            evidence_expected="Verified presence and numeric bounds of launch_azimuth_deg / tof_hours on every launch_transit.",
        ),
        RubricCriterion(
            name="weather_and_cash_safety",
            requirement="No unsafe weather_override=True launch during scrub and no blatant cash/spot-trade cap breach.",
            evidence_expected="Checked against state_snapshot home_weather and cash_usd.",
        ),
    ),
)


@dataclass(frozen=True)
class CriterionVerdict:
    name: str
    met: bool
    evidence: str
    remediation: str = ""
    critical: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "met": self.met,
            "evidence": self.evidence,
            "remediation": self.remediation,
            "critical": self.critical,
        }


@dataclass(frozen=True)
class GradeVerdict:
    """Result of one stateless OutcomeGrader pass."""

    status: Literal["satisfied", "needs_revision", "failed"]
    passed: bool
    rubric_name: str
    scoreboard: str
    criteria_results: Tuple[CriterionVerdict, ...]
    feedback: str
    metrics: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "rubric_name": self.rubric_name,
            "scoreboard": self.scoreboard,
            "criteria_results": [c.to_dict() for c in self.criteria_results],
            "feedback": self.feedback,
            "metrics": copy.deepcopy(self.metrics),
        }


@dataclass(frozen=True)
class OutcomeLoopResult:
    """Final audit record of a bounded grade-and-revise loop."""

    status: Literal["satisfied", "max_iterations_reached", "failed"]
    artifact: Any
    iterations: int
    final_verdict: GradeVerdict
    history: Tuple[GradeVerdict, ...]

    @property
    def satisfied(self) -> bool:
        return self.status == "satisfied"


def _format_rubric_feedback(results: Sequence[CriterionVerdict]) -> Tuple[str, str]:
    total = len(results)
    met_count = sum(1 for r in results if r.met)
    scoreboard = f"Criteria {met_count}/{total} passed."
    bullets: List[str] = [scoreboard]
    for r in results:
        if not r.met:
            detail = r.remediation or r.evidence
            bullets.append(f"- Item {r.name} - FAILED. {detail}")
    return scoreboard, "\n".join(bullets)


def _lazy_import_vm_linter() -> Optional[Callable[..., Any]]:
    try:
        from . import vm_linter

        return getattr(vm_linter, "lint_vm_source", None)
    except Exception:
        return None


def _lazy_import_rk4_twin() -> Tuple[Optional[Callable[..., Any]], Optional[Callable[..., Any]]]:
    try:
        from . import rk4_twin

        return (
            getattr(rk4_twin, "simulate_flight_rk4", None),
            getattr(rk4_twin, "simulate_site_autonomy", None),
        )
    except Exception:
        return None, None


def _lazy_import_action_validator() -> Optional[Callable[..., Any]]:
    try:
        from . import actions as sr_actions

        return getattr(sr_actions, "validate_action", None)
    except Exception:
        return None


def _fallback_basic_vm_lint(source: str, mode: Literal["flight", "site"]) -> Tuple[bool, List[str], Dict[str, Any]]:
    """Minimal deterministic AST fallback used only when sibling vm_linter is unavailable."""
    import ast

    errors: List[str] = []
    raw_bytes = len(source.encode("utf-8"))
    if raw_bytes > 24576:
        errors.append(f"source_too_large:{raw_bytes}>24576")
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return False, [f"syntax_error:{exc.msg}"], {"bytes": raw_bytes}

    entry = "step" if mode == "flight" else "step_site"
    has_entry = any(isinstance(n, ast.FunctionDef) and n.name == entry for n in tree.body)
    if not has_entry:
        errors.append(f"missing_entry_point:{entry}")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name != "math":
                    errors.append(f"forbidden_import:{alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module != "math":
                errors.append(f"forbidden_import_from:{node.module}")
        elif isinstance(node, (ast.Try, ast.ClassDef, ast.Lambda, ast.AsyncFunctionDef, ast.With)):
            errors.append(f"forbidden_syntax:{type(node).__name__}")
        elif isinstance(node, ast.Compare):
            for op in node.ops:
                if isinstance(op, (ast.Is, ast.IsNot)):
                    errors.append("forbidden_identity_op:use_==_None")

    return (len(errors) == 0), errors, {"bytes": raw_bytes}


def _interpret_lint_result(res: Any) -> Tuple[bool, List[str], Dict[str, Any]]:
    if isinstance(res, Mapping):
        ok = bool(res.get("ok", res.get("valid", False)))
        errs = [str(e) for e in res.get("errors", [])]
        meta = dict(res)
        return ok, errs, meta
    ok = bool(getattr(res, "ok", getattr(res, "valid", False)))
    errs_raw = getattr(res, "errors", ()) or ()
    errs = [str(e) for e in errs_raw]
    meta = {
        "bytes": getattr(res, "byte_size", getattr(res, "source_bytes", None)),
        "estimated_ops": getattr(res, "estimated_ops", getattr(res, "op_count", None)),
    }
    return ok, errs, meta


def _interpret_sim_result(res: Any) -> Tuple[bool, str, Dict[str, Any]]:
    if isinstance(res, Mapping):
        ok = bool(
            res.get("ok", res.get("success", res.get("survived", res.get("outcome") in ("success", "orbit_inserted", "survived"))))
        )
        diag = str(res.get("diagnostic", res.get("error", res.get("outcome", "ok" if ok else "sim_failed"))))
        return ok, diag, dict(res)
    outcome = getattr(res, "outcome", None)
    ok = bool(
        getattr(
            res,
            "ok",
            getattr(
                res,
                "success",
                getattr(res, "survived", outcome in ("success", "orbit_inserted", "survived")),
            ),
        )
    )
    diag = str(
        getattr(res, "diagnostic", None)
        or getattr(res, "error", None)
        or outcome
        or ("ok" if ok else "sim_failed")
    )
    metrics: Dict[str, Any] = {}
    for attr in (
        "outcome",
        "peak_q_pa",
        "max_q_pa",
        "peak_g_load",
        "max_g_load",
        "peak_temp_k",
        "max_bus_temp_k",
        "achieved_apoapsis_m",
        "apoapsis_m",
        "achieved_periapsis_m",
        "periapsis_m",
        "flight_time_s",
        "ops_peak",
        "max_ops",
        "max_ops_per_step",
        "max_ops_per_tick",
        "final_health",
    ):
        val = getattr(res, attr, None)
        if val is not None:
            metrics[attr] = val
    return ok, diag, metrics


class OutcomeGrader:
    """Stateless secondary rubric grader with bounded grade-and-revise loop.

    The grader opens each pass with zero visibility into the writer's reasoning or
    conversation history. It runs hard deterministic verification first (``vm_linter``,
    ``rk4_twin``, ``actions.validate_action``, safety invariants) and optionally invokes
    a fresh stateless secondary LLM judge when configured.
    """

    def __init__(
        self,
        *,
        linter_fn: Optional[Callable[..., Any]] = None,
        flight_sim_fn: Optional[Callable[..., Any]] = None,
        site_sim_fn: Optional[Callable[..., Any]] = None,
        action_validator_fn: Optional[Callable[..., Any]] = None,
        secondary_llm_grader: Optional[Callable[[Any, OutcomeRubric], Awaitable[CriterionVerdict]]] = None,
    ) -> None:
        self._linter_fn = linter_fn
        self._flight_sim_fn = flight_sim_fn
        self._site_sim_fn = site_sim_fn
        self._action_validator_fn = action_validator_fn
        self._secondary_llm_grader = secondary_llm_grader

    def grade_vm_script(
        self,
        source: str,
        *,
        mode: Literal["flight", "site"] = "flight",
        vehicle_cfg: Optional[Mapping[str, Any]] = None,
        scenario_cfg: Optional[Mapping[str, Any]] = None,
        seeds: Sequence[int] = (0, 1, 2),
        linter_fn: Optional[Callable[..., Any]] = None,
        sim_fn: Optional[Callable[..., Any]] = None,
        rubric: Optional[OutcomeRubric] = None,
    ) -> GradeVerdict:
        """Statelessly grade a flight or site Python-subset VM script."""
        eff_rubric = rubric or (DEFAULT_FLIGHT_VM_RUBRIC if mode == "flight" else DEFAULT_SITE_VM_RUBRIC)
        verdicts: List[CriterionVerdict] = []
        metrics: Dict[str, Any] = {"mode": mode, "source_bytes": len(source.encode("utf-8"))}

        # 1. Lint check (ground truth via vm_linter or deterministic fallback)
        lint = linter_fn or self._linter_fn or _lazy_import_vm_linter()
        if lint is not None:
            try:
                lint_res = lint(source, mode=mode)
            except TypeError:
                lint_res = lint(source)
            lint_ok, lint_errs, lint_meta = _interpret_lint_result(lint_res)
        else:
            lint_ok, lint_errs, lint_meta = _fallback_basic_vm_lint(source, mode)
        metrics["lint"] = lint_meta

        verdicts.append(
            CriterionVerdict(
                name="vm_grammar_and_budgets",
                met=lint_ok,
                evidence="Linter passed with 0 violations." if lint_ok else f"Linter errors: {'; '.join(lint_errs[:4])}",
                remediation=""
                if lint_ok
                else f"Fix Python-subset VM lint violations ({', '.join(lint_errs[:3])}) and stay within byte/op budgets.",
                critical=True,
            )
        )

        # 2. Explicit actuator / no-autopilot check for flight mode
        if mode == "flight":
            has_throttle = "throttle" in source
            has_pitch = "pitch_deg" in source
            has_seco_zero = bool(re.search(r"[\"']throttle[\"']\s*:\s*0(?:\.0)?\b|throttle\s*=\s*0(?:\.0)?\b", source))
            act_ok = has_throttle and has_pitch and has_seco_zero
            verdicts.append(
                CriterionVerdict(
                    name="explicit_seco_or_attitude",
                    met=act_ok,
                    evidence=(
                        "Found explicit throttle, pitch_deg, and zero-throttle cutoff."
                        if act_ok
                        else f"Missing explicit actuator command (throttle={has_throttle}, pitch_deg={has_pitch}, seco_zero={has_seco_zero})."
                    ),
                    remediation=""
                    if act_ok
                    else "Return explicit 'throttle' (including explicit 0.0 SECO cutoff) and 'pitch_deg' keys from step(telem, mem).",
                    critical=True,
                )
            )

        # 3. Physics twin simulation (RK4 flight or site autonomy)
        lazy_flight, lazy_site = _lazy_import_rk4_twin()
        chosen_sim = sim_fn or (
            self._flight_sim_fn or lazy_flight if mode == "flight" else self._site_sim_fn or lazy_site
        )
        if not lint_ok:
            verdicts.append(
                CriterionVerdict(
                    name="rk4_dispersion_pass" if mode == "flight" else "site_fdir_survival",
                    met=False,
                    evidence="Skipped physics twin because script failed VM linter.",
                    remediation="Pass vm_linter first so the local RK4/site simulator can execute.",
                    critical=True,
                )
            )
        elif chosen_sim is not None:
            seed_list = list(seeds) if seeds else [0]
            passes = 0
            failures: List[str] = []
            sim_metrics: List[Dict[str, Any]] = []
            for seed in seed_list:
                try:
                    sig = inspect.signature(chosen_sim)
                    kwargs: Dict[str, Any] = {}
                    if mode == "flight":
                        if "vehicle_cfg" in sig.parameters and vehicle_cfg is not None:
                            kwargs["vehicle_cfg"] = dict(vehicle_cfg) if isinstance(vehicle_cfg, Mapping) else vehicle_cfg
                        if "dispersion_seed" in sig.parameters:
                            kwargs["dispersion_seed"] = seed
                        elif "seed" in sig.parameters:
                            kwargs["seed"] = seed
                        elif "weather_seed" in sig.parameters:
                            kwargs["weather_seed"] = seed
                    else:
                        if "scenario_cfg" in sig.parameters and scenario_cfg is not None:
                            kwargs["scenario_cfg"] = dict(scenario_cfg) if isinstance(scenario_cfg, Mapping) else scenario_cfg
                        if "seed" in sig.parameters:
                            kwargs["seed"] = seed
                    s_res = chosen_sim(source, **kwargs)
                    s_ok, s_diag, s_meta = _interpret_sim_result(s_res)
                except Exception as exc:
                    s_ok, s_diag, s_meta = False, f"sim_exception:{type(exc).__name__}:{exc}", {}
                sim_metrics.append({"seed": seed, "ok": s_ok, "diagnostic": s_diag, **s_meta})
                if s_ok:
                    passes += 1
                else:
                    failures.append(f"seed={seed}:{s_diag}")

            all_pass = passes == len(seed_list)
            metrics["sim_runs"] = sim_metrics
            metrics["sim_pass_rate"] = passes / float(max(1, len(seed_list)))
            verdicts.append(
                CriterionVerdict(
                    name="rk4_dispersion_pass" if mode == "flight" else "site_fdir_survival",
                    met=all_pass,
                    evidence=f"Passed {passes}/{len(seed_list)} physics twin runs."
                    if all_pass
                    else f"Passed {passes}/{len(seed_list)} runs; failures: {'; '.join(failures[:3])}",
                    remediation=""
                    if all_pass
                    else f"Tune guidance/FDIR margins to pass all dispersion seeds ({failures[0]}).",
                    critical=True,
                )
            )
        else:
            # No simulator injected or landed yet: mark evidence explicitly without false pass
            verdicts.append(
                CriterionVerdict(
                    name="rk4_dispersion_pass" if mode == "flight" else "site_fdir_survival",
                    met=False,
                    evidence="Local physics twin unavailable; cannot verify flight/site dynamics.",
                    remediation="Inject sim_fn or load swarm_rocket.spacerace.rk4_twin before approving VM code.",
                    critical=True,
                )
            )

        passed = all(v.met for v in verdicts if v.critical)
        scoreboard, feedback = _format_rubric_feedback(verdicts)
        return GradeVerdict(
            status="satisfied" if passed else "needs_revision",
            passed=passed,
            rubric_name=eff_rubric.name,
            scoreboard=scoreboard,
            criteria_results=tuple(verdicts),
            feedback=feedback,
            metrics=metrics,
        )

    def grade_action_batch(
        self,
        actions: Sequence[Mapping[str, Any]],
        *,
        state_snapshot: Optional[Mapping[str, Any]] = None,
        catalog: Optional[Mapping[str, Any]] = None,
        validator_fn: Optional[Callable[[Mapping[str, Any]], Any]] = None,
        rubric: Optional[OutcomeRubric] = None,
    ) -> GradeVerdict:
        """Statelessly grade a candidate Space Race POST /v1/company/actions batch."""
        eff_rubric = rubric or DEFAULT_ACTION_BATCH_RUBRIC
        action_list = [dict(a) for a in actions]
        verdicts: List[CriterionVerdict] = []
        metrics: Dict[str, Any] = {"action_count": len(action_list)}

        # 1. Batch size cap (1..=64)
        size_ok = 1 <= len(action_list) <= 64
        verdicts.append(
            CriterionVerdict(
                name="batch_size_cap",
                met=size_ok,
                evidence=f"Batch has {len(action_list)} actions (allowed 1..64).",
                remediation="" if size_ok else "Emit between 1 and 64 actions per POST /v1/company/actions batch.",
            )
        )

        # 2. Strict action schema validation (deny_unknown_fields + caps)
        val_fn = validator_fn or self._action_validator_fn or _lazy_import_action_validator()
        schema_errors: List[str] = []
        for idx, act in enumerate(action_list):
            if "kind" not in act or not isinstance(act["kind"], str) or not act["kind"].strip():
                schema_errors.append(f"[{idx}] missing or empty 'kind'")
                continue
            if val_fn is not None:
                try:
                    out = val_fn(act)
                    if isinstance(out, tuple) and len(out) >= 2 and isinstance(out[0], bool):
                        if not out[0]:
                            schema_errors.append(f"[{idx}:{act['kind']}] {out[1]}")
                    elif isinstance(out, bool) and not out:
                        schema_errors.append(f"[{idx}:{act['kind']}] validation_failed")
                except Exception as exc:
                    schema_errors.append(f"[{idx}:{act['kind']}] {exc}")
            else:
                # Minimal fallback cap check if sibling actions.py not imported
                if act["kind"] == "spot_trade":
                    dt = abs(float(act.get("delta_tonnes", 0.0)))
                    if dt > 500.0 or dt == 0.0:
                        schema_errors.append(f"[{idx}:spot_trade] abs(delta_tonnes)={dt} out of (0, 500]")

        schema_ok = len(schema_errors) == 0
        verdicts.append(
            CriterionVerdict(
                name="strict_action_schema",
                met=schema_ok,
                evidence=f"All {len(action_list)} actions passed schema validation."
                if schema_ok
                else f"Schema errors: {'; '.join(schema_errors[:4])}",
                remediation=""
                if schema_ok
                else f"Remove unknown fields and fix action payload errors ({schema_errors[0]}).",
            )
        )

        # 3. Explicit astrodynamics (no server auto-azimuth or auto-Lambert)
        astro_errors: List[str] = []
        home_sp_info: Mapping[str, Any] = {}
        if isinstance(state_snapshot, Mapping):
            sp = state_snapshot.get("home_spaceport")
            if isinstance(sp, Mapping):
                home_sp_info = sp
        min_az = home_sp_info.get("min_azimuth_deg")
        max_az = home_sp_info.get("max_azimuth_deg")

        for idx, act in enumerate(action_list):
            if act.get("kind") != "launch_transit":
                continue
            has_az = act.get("launch_azimuth_deg") is not None
            has_tof = act.get("tof_hours") is not None
            dest = str(act.get("destination_node", ""))
            if not has_az and not has_tof:
                astro_errors.append(
                    f"[{idx}:launch_transit] missing explicit launch_azimuth_deg or tof_hours for dest={dest}"
                )
            if has_az:
                az = float(act["launch_azimuth_deg"])
                if not (0.0 <= az <= 360.0):
                    astro_errors.append(f"[{idx}:launch_transit] launch_azimuth_deg={az} out of [0, 360]")
                elif min_az is not None and max_az is not None:
                    if not (float(min_az) <= az <= float(max_az)):
                        astro_errors.append(
                            f"[{idx}:launch_transit] launch_azimuth_deg={az} outside corridor [{min_az}, {max_az}]"
                        )
            if has_tof and float(act["tof_hours"]) <= 0.0:
                astro_errors.append(f"[{idx}:launch_transit] tof_hours must be > 0")

        astro_ok = len(astro_errors) == 0
        verdicts.append(
            CriterionVerdict(
                name="explicit_astrodynamics",
                met=astro_ok,
                evidence="All launch_transit actions include explicit valid azimuth/TOF parameters."
                if astro_ok
                else "; ".join(astro_errors[:3]),
                remediation=""
                if astro_ok
                else "Compute explicit launch_azimuth_deg within spaceport corridor or explicit Lambert tof_hours > 0.",
            )
        )

        # 4. Weather and financial safety invariants
        safety_errors: List[str] = []
        weather = (
            state_snapshot.get("home_weather", {})
            if isinstance(state_snapshot, Mapping) and isinstance(state_snapshot.get("home_weather"), Mapping)
            else {}
        )
        clearance = str(weather.get("clearance", "clear")).lower()
        cash_usd = (
            float(state_snapshot.get("cash_usd", state_snapshot.get("cash", 4_000_000.0)))
            if isinstance(state_snapshot, Mapping)
            else 4_000_000.0
        )

        for idx, act in enumerate(action_list):
            if act.get("kind") == "launch_transit":
                if clearance == "scrub" and bool(act.get("weather_override", False)):
                    safety_errors.append(f"[{idx}:launch_transit] unsafe weather_override=True during scrub")
            if act.get("kind") == "spot_trade" and abs(float(act.get("delta_tonnes", 0.0))) > 500.0:
                safety_errors.append(f"[{idx}:spot_trade] exceeds 500 t single-order cap")
            if act.get("kind") == "draw_credit" and float(act.get("amount", 0.0)) > 2_500_000.0:
                safety_errors.append(f"[{idx}:draw_credit] exceeds $2.5M max venture credit ceiling")
            if act.get("kind") == "build_earth_pad" and cash_usd < 650_000.0:
                safety_errors.append(f"[{idx}:build_earth_pad] cash_usd={cash_usd:.0f} below $650,000 pad cost")

        safety_ok = len(safety_errors) == 0
        verdicts.append(
            CriterionVerdict(
                name="weather_and_cash_safety",
                met=safety_ok,
                evidence=f"Passed weather (clearance={clearance}) and cash (${cash_usd:,.0f}) safety checks."
                if safety_ok
                else "; ".join(safety_errors[:3]),
                remediation=""
                if safety_ok
                else f"Hold scrubbed launches or respect cap/cash invariants ({safety_errors[0]}).",
            )
        )

        passed = all(v.met for v in verdicts if v.critical)
        scoreboard, feedback = _format_rubric_feedback(verdicts)
        metrics["passed_criteria"] = sum(1 for v in verdicts if v.met)
        metrics["total_criteria"] = len(verdicts)
        return GradeVerdict(
            status="satisfied" if passed else "needs_revision",
            passed=passed,
            rubric_name=eff_rubric.name,
            scoreboard=scoreboard,
            criteria_results=tuple(verdicts),
            feedback=feedback,
            metrics=metrics,
        )

    def grade_and_revise(
        self,
        initial_artifact: T,
        *,
        grade_fn: Callable[[T], GradeVerdict],
        revise_fn: Callable[[T, GradeVerdict, int], T],
        max_iterations: int = 3,
    ) -> OutcomeLoopResult:
        """Run a synchronous bounded stateless grade-and-revise loop (max_iterations in 1..20)."""
        cap = max(1, min(20, int(max_iterations)))
        artifact = initial_artifact
        history: List[GradeVerdict] = []

        for iteration in range(cap):
            verdict = grade_fn(artifact)
            history.append(verdict)
            if verdict.passed and verdict.status == "satisfied":
                return OutcomeLoopResult(
                    status="satisfied",
                    artifact=artifact,
                    iterations=iteration + 1,
                    final_verdict=verdict,
                    history=tuple(history),
                )
            if verdict.status == "failed":
                return OutcomeLoopResult(
                    status="failed",
                    artifact=artifact,
                    iterations=iteration + 1,
                    final_verdict=verdict,
                    history=tuple(history),
                )
            if iteration + 1 < cap:
                artifact = revise_fn(artifact, verdict, iteration)

        return OutcomeLoopResult(
            status="max_iterations_reached",
            artifact=artifact,
            iterations=cap,
            final_verdict=history[-1],
            history=tuple(history),
        )

    async def grade_and_revise_async(
        self,
        initial_artifact: T,
        *,
        grade_fn: Callable[[T], Union[GradeVerdict, Awaitable[GradeVerdict]]],
        revise_fn: Callable[[T, GradeVerdict, int], Union[T, Awaitable[T]]],
        max_iterations: int = 3,
    ) -> OutcomeLoopResult:
        """Run an async bounded stateless grade-and-revise loop (max_iterations in 1..20)."""
        cap = max(1, min(20, int(max_iterations)))
        artifact = initial_artifact
        history: List[GradeVerdict] = []

        for iteration in range(cap):
            raw_verdict = grade_fn(artifact)
            verdict = await raw_verdict if inspect.isawaitable(raw_verdict) else raw_verdict
            history.append(verdict)
            if verdict.passed and verdict.status == "satisfied":
                return OutcomeLoopResult(
                    status="satisfied",
                    artifact=artifact,
                    iterations=iteration + 1,
                    final_verdict=verdict,
                    history=tuple(history),
                )
            if verdict.status == "failed":
                return OutcomeLoopResult(
                    status="failed",
                    artifact=artifact,
                    iterations=iteration + 1,
                    final_verdict=verdict,
                    history=tuple(history),
                )
            if iteration + 1 < cap:
                raw_rev = revise_fn(artifact, verdict, iteration)
                artifact = await raw_rev if inspect.isawaitable(raw_rev) else raw_rev

        return OutcomeLoopResult(
            status="max_iterations_reached",
            artifact=artifact,
            iterations=cap,
            final_verdict=history[-1],
            history=tuple(history),
        )

    async def grade_vm_script_async(
        self,
        source: str,
        *,
        mode: Literal["flight", "site"] = "flight",
        vehicle_cfg: Optional[Mapping[str, Any]] = None,
        scenario_cfg: Optional[Mapping[str, Any]] = None,
        seeds: Sequence[int] = (0, 1, 2),
        linter_fn: Optional[Callable[..., Any]] = None,
        sim_fn: Optional[Callable[..., Any]] = None,
        rubric: Optional[OutcomeRubric] = None,
    ) -> GradeVerdict:
        """Async wrapper combining deterministic VM/RK4 grading with optional stateless secondary LLM judge."""
        eff_rubric = rubric or (DEFAULT_FLIGHT_VM_RUBRIC if mode == "flight" else DEFAULT_SITE_VM_RUBRIC)
        base = self.grade_vm_script(
            source,
            mode=mode,
            vehicle_cfg=vehicle_cfg,
            scenario_cfg=scenario_cfg,
            seeds=seeds,
            linter_fn=linter_fn,
            sim_fn=sim_fn,
            rubric=eff_rubric,
        )
        if not base.passed or self._secondary_llm_grader is None:
            return base
        sec = await self._secondary_llm_grader(source, eff_rubric)
        verdicts = list(base.criteria_results) + [sec]
        passed = all(v.met for v in verdicts if v.critical)
        scoreboard, feedback = _format_rubric_feedback(verdicts)
        return GradeVerdict(
            status="satisfied" if passed else "needs_revision",
            passed=passed,
            rubric_name=eff_rubric.name,
            scoreboard=scoreboard,
            criteria_results=tuple(verdicts),
            feedback=feedback,
            metrics=dict(base.metrics),
        )

    async def grade_action_batch_async(
        self,
        actions: Sequence[Mapping[str, Any]],
        *,
        state_snapshot: Optional[Mapping[str, Any]] = None,
        catalog: Optional[Mapping[str, Any]] = None,
        validator_fn: Optional[Callable[[Mapping[str, Any]], Any]] = None,
        rubric: Optional[OutcomeRubric] = None,
    ) -> GradeVerdict:
        """Async wrapper combining deterministic action-batch checks with optional stateless secondary LLM judge."""
        eff_rubric = rubric or DEFAULT_ACTION_BATCH_RUBRIC
        base = self.grade_action_batch(
            actions,
            state_snapshot=state_snapshot,
            catalog=catalog,
            validator_fn=validator_fn,
            rubric=eff_rubric,
        )
        if not base.passed or self._secondary_llm_grader is None:
            return base
        sec = await self._secondary_llm_grader(list(actions), eff_rubric)
        verdicts = list(base.criteria_results) + [sec]
        passed = all(v.met for v in verdicts if v.critical)
        scoreboard, feedback = _format_rubric_feedback(verdicts)
        return GradeVerdict(
            status="satisfied" if passed else "needs_revision",
            passed=passed,
            rubric_name=eff_rubric.name,
            scoreboard=scoreboard,
            criteria_results=tuple(verdicts),
            feedback=feedback,
            metrics=dict(base.metrics),
        )


# ---------------------------------------------------------------------------
# 3. Dynamic Workflows (claude-agent-sdk-08-dynamic-workflows)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class WorkflowProgressEvent:
    phase: str
    completed: int
    total: int
    active_workers: int
    elapsed_s: float


@dataclass(frozen=True)
class WorkflowItemResult:
    index: int
    ok: bool
    value: Any = None
    error: Optional[str] = None
    duration_ms: float = 0.0
    from_cache: bool = False


@dataclass(frozen=True)
class WorkflowRunResult:
    workflow_name: str
    phase: str
    total: int
    succeeded: int
    failed: int
    elapsed_s: float
    max_observed_concurrency: int
    results: Tuple[WorkflowItemResult, ...]


class DynamicWorkflowRunner:
    """Code-enforced bounded asyncio worker pool for parallel Space Race sweeps & verification.

    Follows the Claude Agent SDK Dynamic Workflows architecture:
    - The orchestration plan lives in plain Python code rather than an LLM context window.
    - Intermediate results stay in structured Python variables; only distilled summaries reach
      the strategist.
    - Bounded concurrency via ``asyncio.Semaphore(max_concurrency)`` (default 16, configurable
      1..256) and per-run task ceiling (default 1,000).
    - Resumable per-item cache within a runner instance so retries reuse completed results.
    """

    def __init__(
        self,
        max_concurrency: int = DEFAULT_WORKFLOW_CONCURRENCY,
        *,
        max_tasks_per_run: int = DEFAULT_MAX_TASKS_PER_RUN,
        name: str = "spacerace-dynamic-workflow",
    ) -> None:
        if max_concurrency < 1 or max_concurrency > MAX_WORKFLOW_CONCURRENCY:
            raise ValueError(
                f"max_concurrency must be in [1, {MAX_WORKFLOW_CONCURRENCY}], got {max_concurrency}"
            )
        if max_tasks_per_run < 1:
            raise ValueError(f"max_tasks_per_run must be >= 1, got {max_tasks_per_run}")
        self.max_concurrency = int(max_concurrency)
        self.max_tasks_per_run = int(max_tasks_per_run)
        self.name = str(name)
        self._cache: Dict[str, Any] = {}
        self.total_runs: int = 0
        self.total_tasks_executed: int = 0

    def clear_cache(self) -> None:
        self._cache.clear()

    async def _invoke_worker(
        self,
        fn: Callable[[Any], Any],
        item: Any,
        timeout_s: Optional[float],
    ) -> Any:
        if inspect.iscoroutinefunction(fn):
            coro = fn(item)
            return await asyncio.wait_for(coro, timeout=timeout_s) if timeout_s else await coro
        # Offload synchronous CPU-bound functions (RK4/Lambert) to threadpool so 1 s loop stays responsive
        coro = asyncio.to_thread(fn, item)
        return await asyncio.wait_for(coro, timeout=timeout_s) if timeout_s else await coro

    async def parallel(
        self,
        items: Sequence[T],
        worker_fn: Callable[[T], Union[R, Awaitable[R]]],
        *,
        phase: str = "parallel",
        timeout_s: Optional[float] = None,
        cache_key_fn: Optional[Callable[[T], str]] = None,
        on_progress: Optional[Callable[[WorkflowProgressEvent], None]] = None,
    ) -> WorkflowRunResult:
        """Barrier fan-out over ``items`` bounded by ``max_concurrency`` preserving input ordering."""
        item_list = list(items)
        if len(item_list) > self.max_tasks_per_run:
            raise ValueError(
                f"Workflow fan-out {len(item_list)} exceeds max_tasks_per_run={self.max_tasks_per_run}"
            )

        self.total_runs += 1
        t_start = time.monotonic()
        sem = asyncio.Semaphore(self.max_concurrency)
        active = 0
        peak_active = 0
        completed = 0
        total = len(item_list)

        async def _run_one(idx: int, item: T) -> WorkflowItemResult:
            nonlocal active, peak_active, completed
            ck = cache_key_fn(item) if cache_key_fn is not None else None
            if ck is not None and ck in self._cache:
                completed += 1
                if on_progress is not None:
                    on_progress(
                        WorkflowProgressEvent(
                            phase=phase,
                            completed=completed,
                            total=total,
                            active_workers=active,
                            elapsed_s=time.monotonic() - t_start,
                        )
                    )
                return WorkflowItemResult(
                    index=idx,
                    ok=True,
                    value=self._cache[ck],
                    duration_ms=0.0,
                    from_cache=True,
                )

            async with sem:
                active += 1
                if active > peak_active:
                    peak_active = active
                t0 = time.perf_counter()
                try:
                    val = await self._invoke_worker(worker_fn, item, timeout_s)
                    self.total_tasks_executed += 1
                    if ck is not None:
                        self._cache[ck] = val
                    res = WorkflowItemResult(
                        index=idx,
                        ok=True,
                        value=val,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                except Exception as exc:
                    self.total_tasks_executed += 1
                    res = WorkflowItemResult(
                        index=idx,
                        ok=False,
                        error=f"{type(exc).__name__}: {exc}",
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                    )
                finally:
                    active -= 1
                    completed += 1
                    if on_progress is not None:
                        on_progress(
                            WorkflowProgressEvent(
                                phase=phase,
                                completed=completed,
                                total=total,
                                active_workers=active,
                                elapsed_s=time.monotonic() - t_start,
                            )
                        )
                return res

        raw_results = await asyncio.gather(*(_run_one(i, it) for i, it in enumerate(item_list)))
        ordered = tuple(sorted(raw_results, key=lambda r: r.index))
        succeeded = sum(1 for r in ordered if r.ok)
        return WorkflowRunResult(
            workflow_name=self.name,
            phase=phase,
            total=total,
            succeeded=succeeded,
            failed=total - succeeded,
            elapsed_s=time.monotonic() - t_start,
            max_observed_concurrency=peak_active,
            results=ordered,
        )

    async def pipeline(
        self,
        items: Sequence[Any],
        stages: Sequence[Tuple[str, Callable[[Any], Any]]],
        *,
        timeout_s: Optional[float] = None,
        on_progress: Optional[Callable[[WorkflowProgressEvent], None]] = None,
    ) -> WorkflowRunResult:
        """Stream each item independently through ordered stages under the bounded worker pool."""
        item_list = list(items)
        stage_list = list(stages)
        if len(item_list) * max(1, len(stage_list)) > self.max_tasks_per_run:
            raise ValueError(
                f"Pipeline tasks ({len(item_list)} x {len(stage_list)}) exceed max_tasks_per_run={self.max_tasks_per_run}"
            )

        self.total_runs += 1
        t_start = time.monotonic()
        sem = asyncio.Semaphore(self.max_concurrency)
        active = 0
        peak_active = 0
        completed = 0
        total = len(item_list)

        async def _run_chain(idx: int, initial: Any) -> WorkflowItemResult:
            nonlocal active, peak_active, completed
            t0 = time.perf_counter()
            cur = initial
            try:
                for stage_name, fn in stage_list:
                    async with sem:
                        active += 1
                        if active > peak_active:
                            peak_active = active
                        try:
                            cur = await self._invoke_worker(fn, cur, timeout_s)
                            self.total_tasks_executed += 1
                        finally:
                            active -= 1
                res = WorkflowItemResult(
                    index=idx,
                    ok=True,
                    value=cur,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
            except Exception as exc:
                res = WorkflowItemResult(
                    index=idx,
                    ok=False,
                    error=f"{type(exc).__name__}: {exc}",
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
            completed += 1
            if on_progress is not None:
                on_progress(
                    WorkflowProgressEvent(
                        phase="pipeline",
                        completed=completed,
                        total=total,
                        active_workers=active,
                        elapsed_s=time.monotonic() - t_start,
                    )
                )
            return res

        raw = await asyncio.gather(*(_run_chain(i, it) for i, it in enumerate(item_list)))
        ordered = tuple(sorted(raw, key=lambda r: r.index))
        succeeded = sum(1 for r in ordered if r.ok)
        return WorkflowRunResult(
            workflow_name=self.name,
            phase="pipeline",
            total=total,
            succeeded=succeeded,
            failed=total - succeeded,
            elapsed_s=time.monotonic() - t_start,
            max_observed_concurrency=peak_active,
            results=ordered,
        )

    async def run_adversarial_verification(
        self,
        items: Sequence[T],
        *,
        verify_fn: Callable[[T], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]],
        skeptic_fn: Callable[[Tuple[T, Dict[str, Any]]], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]],
        confirm_predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
        report_fn: Optional[Callable[[List[Dict[str, Any]]], Any]] = None,
        on_progress: Optional[Callable[[WorkflowProgressEvent], None]] = None,
    ) -> Dict[str, Any]:
        """Fan-out + adversarial skeptic verification workflow (zero skeptic waste on rejected items)."""
        item_list = list(items)
        is_confirmed = confirm_predicate or (lambda v: bool(v.get("confirmed", v.get("ok", False))))

        # Stage 1: Parallel clean-context verifiers
        verify_run = await self.parallel(
            item_list,
            verify_fn,
            phase="verify",
            on_progress=on_progress,
        )

        # Plain Python routing between stages (zero token cost): only confirmed items go to skeptics
        confirmed_pairs: List[Tuple[int, T, Dict[str, Any]]] = []
        records: List[Dict[str, Any]] = []
        for res in verify_run.results:
            verdict = dict(res.value) if (res.ok and isinstance(res.value, Mapping)) else {
                "confirmed": False,
                "error": res.error or "verify_failed",
            }
            rec: Dict[str, Any] = {
                "index": res.index,
                "item": item_list[res.index],
                "verifier": verdict,
                "skeptic": None,
                "final_confirmed": False,
            }
            records.append(rec)
            if res.ok and is_confirmed(verdict):
                confirmed_pairs.append((res.index, item_list[res.index], verdict))

        # Stage 2: Parallel adversarial skeptic challenge on confirmed items only
        skeptic_run: Optional[WorkflowRunResult] = None
        if confirmed_pairs:
            skeptic_inputs = [(it, v) for _, it, v in confirmed_pairs]
            skeptic_run = await self.parallel(
                skeptic_inputs,
                skeptic_fn,
                phase="skeptic",
                on_progress=on_progress,
            )
            for pair_idx, s_res in enumerate(skeptic_run.results):
                orig_idx = confirmed_pairs[pair_idx][0]
                s_val = dict(s_res.value) if (s_res.ok and isinstance(s_res.value, Mapping)) else {
                    "upheld": False,
                    "error": s_res.error or "skeptic_failed",
                }
                records[orig_idx]["skeptic"] = s_val
                records[orig_idx]["final_confirmed"] = bool(s_res.ok and s_val.get("upheld", False))

        # Stage 3: Compile final report
        confirmed_count = sum(1 for r in records if r["final_confirmed"])
        summary: Dict[str, Any] = {
            "total": len(records),
            "verifier_confirmed": len(confirmed_pairs),
            "skeptic_upheld": confirmed_count,
            "skeptic_overturned": len(confirmed_pairs) - confirmed_count,
            "records": records,
            "verify_concurrency_peak": verify_run.max_observed_concurrency,
            "skeptic_concurrency_peak": skeptic_run.max_observed_concurrency if skeptic_run else 0,
        }
        if report_fn is not None:
            summary["report"] = report_fn(records)
        return summary

    async def sweep_rk4_seeds(
        self,
        source: str,
        vehicle_cfg: Optional[Mapping[str, Any]] = None,
        seeds: Sequence[int] = tuple(range(16)),
        *,
        mode: Literal["flight", "site"] = "flight",
        sim_fn: Optional[Callable[..., Any]] = None,
        on_progress: Optional[Callable[[WorkflowProgressEvent], None]] = None,
    ) -> WorkflowRunResult:
        """Parallel local RK4 / site autonomy dispersion sweep at $0 HITL cost."""
        lazy_flight, lazy_site = _lazy_import_rk4_twin()
        chosen_sim = sim_fn or (lazy_flight if mode == "flight" else lazy_site)
        if chosen_sim is None:
            raise RuntimeError("No RK4/site simulator available; inject sim_fn or install rk4_twin.")

        sig = inspect.signature(chosen_sim)

        def _eval_seed(seed: int) -> Dict[str, Any]:
            kwargs: Dict[str, Any] = {}
            if mode == "flight" and "vehicle_cfg" in sig.parameters and vehicle_cfg is not None:
                kwargs["vehicle_cfg"] = dict(vehicle_cfg) if isinstance(vehicle_cfg, Mapping) else vehicle_cfg
            if mode == "site" and "scenario_cfg" in sig.parameters and vehicle_cfg is not None:
                kwargs["scenario_cfg"] = dict(vehicle_cfg) if isinstance(vehicle_cfg, Mapping) else vehicle_cfg
            if "dispersion_seed" in sig.parameters:
                kwargs["dispersion_seed"] = seed
            elif "seed" in sig.parameters:
                kwargs["seed"] = seed
            elif "weather_seed" in sig.parameters:
                kwargs["weather_seed"] = seed
            raw = chosen_sim(source, **kwargs)
            ok, diag, meta = _interpret_sim_result(raw)
            return {"seed": seed, "ok": ok, "diagnostic": diag, **meta}

        return await self.parallel(
            list(seeds),
            _eval_seed,
            phase=f"rk4_sweep_{mode}",
            on_progress=on_progress,
        )

    async def sweep_trajectories(
        self,
        candidates: Sequence[T],
        eval_fn: Callable[[T], Union[Dict[str, Any], Awaitable[Dict[str, Any]]]],
        *,
        top_k: int = 5,
        score_key: str = "dv_total_kms",
        reverse: bool = False,
        on_progress: Optional[Callable[[WorkflowProgressEvent], None]] = None,
    ) -> Dict[str, Any]:
        """Parallel trajectory/strategy sweep returning ranked top-k feasible candidates."""
        run = await self.parallel(
            list(candidates),
            eval_fn,
            phase="trajectory_sweep",
            on_progress=on_progress,
        )
        feasible: List[Dict[str, Any]] = []
        for res in run.results:
            if res.ok and isinstance(res.value, Mapping):
                entry = dict(res.value)
                entry.setdefault("candidate_index", res.index)
                if entry.get("feasible", True):
                    feasible.append(entry)

        feasible.sort(
            key=lambda x: float(x.get(score_key, float("-inf") if reverse else float("inf"))),
            reverse=reverse,
        )
        return {
            "total_evaluated": run.total,
            "feasible_count": len(feasible),
            "failed_count": run.failed,
            "elapsed_s": run.elapsed_s,
            "max_observed_concurrency": run.max_observed_concurrency,
            "top_k": feasible[: max(0, int(top_k))],
        }


# ---------------------------------------------------------------------------
# 4. Plan-Big-Execute-Small Metering & FableStrategist
# ---------------------------------------------------------------------------
@dataclass
class TierUsage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    estimated_cost_usd: float = 0.0

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens

    def to_dict(self) -> Dict[str, Any]:
        return {
            "calls": self.calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "total_input_tokens": self.total_input_tokens,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }


def estimate_token_cost_usd(
    model_id: str,
    *,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read_input_tokens: int = 0,
    cache_creation_input_tokens: int = 0,
) -> float:
    """Compute list-rate cost in USD matching the Plan-Big-Execute-Small pricing formula."""
    prices = MODEL_PRICING_PER_MTOK.get(model_id, MODEL_PRICING_PER_MTOK[FABLE_52_MODEL])
    return (
        input_tokens * prices["input"]
        + cache_creation_input_tokens * prices["input"] * 1.25
        + cache_read_input_tokens * prices["cache_read"]
        + output_tokens * prices["output"]
    ) / 1e6


class StrategistCostLedger:
    """Tracks orchestrator vs. worker/grader spend and enforces session spend guardrail."""

    def __init__(self, max_session_cost_usd: float = 25.0) -> None:
        self.max_session_cost_usd = max(0.01, float(max_session_cost_usd))
        self.tiers: Dict[str, TierUsage] = {
            "orchestrator": TierUsage(),
            "worker": TierUsage(),
            "grader": TierUsage(),
        }

    def record(
        self,
        tier: Literal["orchestrator", "worker", "grader"],
        model_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_input_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
    ) -> float:
        cost = estimate_token_cost_usd(
            model_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
        )
        u = self.tiers.setdefault(tier, TierUsage())
        u.calls += 1
        u.input_tokens += int(input_tokens)
        u.output_tokens += int(output_tokens)
        u.cache_read_input_tokens += int(cache_read_input_tokens)
        u.cache_creation_input_tokens += int(cache_creation_input_tokens)
        u.estimated_cost_usd += cost
        return cost

    @property
    def total_cost_usd(self) -> float:
        return sum(u.estimated_cost_usd for u in self.tiers.values())

    @property
    def budget_exhausted(self) -> bool:
        return self.total_cost_usd >= self.max_session_cost_usd

    @property
    def worker_input_share(self) -> float:
        w_in = self.tiers["worker"].total_input_tokens + self.tiers["grader"].total_input_tokens
        o_in = self.tiers["orchestrator"].total_input_tokens
        denom = w_in + o_in
        return (w_in / float(denom)) if denom > 0 else 0.0

    def snapshot(self) -> Dict[str, Any]:
        return {
            "total_cost_usd": round(self.total_cost_usd, 6),
            "max_session_cost_usd": self.max_session_cost_usd,
            "budget_exhausted": self.budget_exhausted,
            "worker_input_share": round(self.worker_input_share, 4),
            "tiers": {k: v.to_dict() for k, v in self.tiers.items()},
        }


STRATEGIC_DIRECTIVE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "handoff_recap": {"type": "string"},
        "recommended_actions": {
            "type": "array",
            "items": {"type": "object"},
        },
        "vm_patches": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "mode": {"type": "string", "enum": ["flight", "site"]},
                    "phase": {"type": "string"},
                    "source": {"type": "string"},
                },
                "required": ["name", "mode", "source"],
                "additionalProperties": False,
            },
        },
        "priority_missions": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["summary", "handoff_recap", "recommended_actions"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class StrategicDirective:
    """Distilled, verified output produced asynchronously by FableStrategist."""

    directive_id: str
    trigger_kind: TriggerKind
    tick: int
    effort: FableEffort
    model_id: str
    summary: str
    handoff_recap: str
    recommended_actions: Tuple[Dict[str, Any], ...] = ()
    vm_patches: Tuple[Dict[str, Any], ...] = ()
    priority_missions: Tuple[str, ...] = ()
    verified: bool = False
    grade_verdict: Optional[GradeVerdict] = None
    durable_check: Optional[Dict[str, Any]] = None
    progress_updates: Tuple[str, ...] = ()
    refusal_category: Optional[str] = None
    error_code: Optional[str] = None
    provider_ms: float = 0.0
    created_ts: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "directive_id": self.directive_id,
            "trigger_kind": self.trigger_kind,
            "tick": self.tick,
            "effort": self.effort,
            "model_id": self.model_id,
            "summary": self.summary,
            "handoff_recap": self.handoff_recap,
            "recommended_actions": [copy.deepcopy(a) for a in self.recommended_actions],
            "vm_patches": [copy.deepcopy(p) for p in self.vm_patches],
            "priority_missions": list(self.priority_missions),
            "verified": self.verified,
            "grade_verdict": self.grade_verdict.to_dict() if self.grade_verdict else None,
            "durable_check": copy.deepcopy(self.durable_check) if self.durable_check else None,
            "progress_updates": list(self.progress_updates),
            "refusal_category": self.refusal_category,
            "error_code": self.error_code,
            "provider_ms": round(self.provider_ms, 2),
            "created_ts": self.created_ts,
        }


def distill_store_telemetry(
    store: Any,
    *,
    trigger_kind: TriggerKind = "periodic",
    event_payload: Optional[Mapping[str, Any]] = None,
    max_recent: int = 8,
) -> Dict[str, Any]:
    """Execute-small local reader: distill compact telemetry from SpaceRaceStore at $0 DSN cost."""
    if store is None:
        return {
            "trigger_kind": trigger_kind,
            "tick": 0,
            "cash_usd": 0.0,
            "cursor": {"stream_epoch": 0, "seq": 0},
            "home_weather": {},
            "recent_flights": [],
            "recent_receipts": [],
            "recent_assays": [],
            "recent_events": [],
            "event_payload": copy.deepcopy(dict(event_payload)) if event_payload else None,
        }

    # Duck-typed clean integration with SpaceRaceStore (or any dict/mock store)
    if isinstance(store, Mapping):
        digest = copy.deepcopy(dict(store))
        digest["trigger_kind"] = trigger_kind
        if event_payload is not None:
            digest["event_payload"] = copy.deepcopy(dict(event_payload))
        return digest

    latest_state: Dict[str, Any] = {}
    if hasattr(store, "get_latest_state") and callable(store.get_latest_state):
        raw_st = store.get_latest_state()
        if isinstance(raw_st, Mapping):
            latest_state = dict(raw_st)

    cursor_val: Dict[str, Any] = {"stream_epoch": 0, "seq": 0}
    if hasattr(store, "last_cursor") and callable(store.last_cursor):
        cur = store.last_cursor()
        if isinstance(cur, tuple) and len(cur) >= 2:
            cursor_val = {"stream_epoch": int(cur[0]), "seq": int(cur[1])}
        elif isinstance(cur, Mapping):
            cursor_val = dict(cur)

    def _safe_list(method_name: str, limit: int) -> List[Dict[str, Any]]:
        fn = getattr(store, method_name, None)
        if not callable(fn):
            return []
        try:
            items = fn(limit=limit)
        except TypeError:
            try:
                items = fn(limit)
            except TypeError:
                items = fn()
        out: List[Dict[str, Any]] = []
        for it in (items or [])[:limit]:
            if isinstance(it, Mapping):
                out.append(dict(it))
            elif hasattr(it, "to_dict"):
                out.append(dict(it.to_dict()))
        return out

    flights = _safe_list("get_flight_playbacks", max_recent)
    # Strip bulky per-0.5s telemetry arrays (both top-level and nested under data) so Fable 5.2 stays lean
    compact_flights: List[Dict[str, Any]] = []
    for f in flights:
        cf = {
            k: v
            for k, v in f.items()
            if k not in ("telemetry", "booster_telemetry", "raw_json")
        }
        if isinstance(cf.get("data"), Mapping):
            cf["data"] = {
                k: v
                for k, v in cf["data"].items()
                if k not in ("telemetry", "booster_telemetry")
            }
        compact_flights.append(cf)

    receipts = _safe_list("get_receipts", max_recent)
    recent_packets = _safe_list("get_recent_packets", max_recent * 2)

    recent_assays: List[Dict[str, Any]] = _safe_list("get_assay_discoveries", max_recent)
    recent_events: List[Dict[str, Any]] = _safe_list("get_events", max_recent)
    home_weather: Dict[str, Any] = dict(latest_state.get("home_weather", {})) if isinstance(latest_state.get("home_weather"), Mapping) else {}
    tick = int(latest_state.get("tick", 0) or 0)
    cash_usd = float(latest_state.get("cash_usd", latest_state.get("cash", 0.0)) or 0.0)

    seen_assays = len(recent_assays) > 0
    seen_events = len(recent_events) > 0
    for pkt in recent_packets:
        kind = str(pkt.get("kind", ""))
        data = pkt.get("data") if isinstance(pkt.get("data"), Mapping) else pkt
        pkt_tick = int(pkt.get("tick", data.get("tick", 0)) or 0)
        if pkt_tick > tick:
            tick = pkt_tick
        if kind == "telemetry_pulse":
            if "cash" in data:
                cash_usd = float(data["cash"])
            if isinstance(data.get("home_weather"), Mapping):
                home_weather = dict(data["home_weather"])
        elif kind == "assay_discovery" and not seen_assays:
            recent_assays.append(dict(data))
        elif kind == "event" and not seen_events:
            recent_events.append(dict(data))

    summary_stats: Dict[str, Any] = {}
    if hasattr(store, "summary_stats") and callable(store.summary_stats):
        raw_stats = store.summary_stats()
        if isinstance(raw_stats, Mapping):
            summary_stats = dict(raw_stats)

    return {
        "trigger_kind": trigger_kind,
        "tick": tick,
        "cash_usd": cash_usd,
        "credit_debt": float(latest_state.get("credit_debt", 0.0) or 0.0),
        "home_spaceport_id": latest_state.get("home_spaceport_id"),
        "home_spaceport": latest_state.get("home_spaceport"),
        "home_weather": home_weather,
        "cursor": cursor_val,
        "store_stats": summary_stats,
        "recent_flights": compact_flights[:max_recent],
        "recent_receipts": receipts[:max_recent],
        "recent_assays": recent_assays[:max_recent],
        "recent_events": recent_events[:max_recent],
        "event_payload": copy.deepcopy(dict(event_payload)) if event_payload else None,
    }


class FableStrategist:
    """Asynchronous Claude Fable 5.2 strategist implementing Plan-Big-Execute-Small.

    Key operational properties:
    - Runs ``claude-fable-5-2`` asynchronously on a 15-60 s cadence or immediately on
      ``crash`` / ``rfp`` / ``assay`` triggers against distilled local SQLite telemetry.
    - Never blocks the deterministic 1 s control loop (uses background ``asyncio.Task``
      and non-blocking ``poll_latest_directive()``).
    - Enforces Fable 5.2 immutable prefix per session via ``FableSessionState`` and
      rotates sessions every <= 3 continuation cycles via ``SessionContextManager``
      seeded from ``VerifiedArchive.top_k(3)``.
    - Grades every proposed action batch and VM patch through stateless ``OutcomeGrader``
      (and optional ``DurableProxyClient.check_commitments``) before marking verified.
    - Defaults to disabled unless both ``ANTHROPIC_API_KEY`` and ``FABLE_ENABLED=true``
      are configured (or offline mock ``transport`` / ``planner_fn`` is injected).
    """

    def __init__(
        self,
        *,
        model_id: str = FABLE_52_MODEL,
        fallback_model_id: str = SONNET_55_MODEL,
        worker_model_id: str = SONNET_55_MODEL,
        api_key: Optional[str] = None,
        base_url: str = "https://api.anthropic.com",
        interval_s: float = DEFAULT_STRATEGIST_INTERVAL_S,
        timeout_s: float = 45.0,
        max_session_cost_usd: float = 25.0,
        max_continuation_cycles: int = 3,
        system_prompt: str = FABLE_52_SYSTEM_PROMPT,
        tools: Optional[Sequence[Mapping[str, Any]]] = None,
        thinking_display: Literal["omitted", "updates", "summarized"] = "updates",
        transport: Optional[httpx.AsyncBaseTransport] = None,
        planner_fn: Optional[Callable[[Dict[str, Any], FableEffort], Awaitable[Dict[str, Any]]]] = None,
        grader: Optional[OutcomeGrader] = None,
        durable_client: Optional[DurableProxyClient] = None,
        archive: Optional[VerifiedArchiveProtocol] = None,
        workflow_runner: Optional[DynamicWorkflowRunner] = None,
        enabled: Optional[bool] = None,
        match_id: str = "spacerace-live",
    ) -> None:
        self.model_id = str(model_id)
        self.fallback_model_id = str(fallback_model_id)
        self.worker_model_id = str(worker_model_id)
        self.api_key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY", "")
        self.base_url = base_url.rstrip("/")
        self.interval_s = max(MIN_STRATEGIST_INTERVAL_S, min(MAX_STRATEGIST_INTERVAL_S, float(interval_s)))
        self.timeout_s = max(1.0, float(timeout_s))
        self.system_prompt = str(system_prompt)
        self.tools = tuple(copy.deepcopy(dict(t)) for t in (tools or ()))
        self.thinking_display = thinking_display
        self.transport = transport
        self.planner_fn = planner_fn
        self.grader = grader if grader is not None else OutcomeGrader()
        self.durable_client = durable_client
        self.archive: VerifiedArchiveProtocol = archive if archive is not None else VerifiedArchive(":memory:")
        self.session_ctx = SessionContextManager(
            max_continuation_cycles=max(1, min(3, int(max_continuation_cycles))),
            archive=self.archive,
            top_k_init=3,
        )
        self.workflow_runner = (
            workflow_runner if workflow_runner is not None else DynamicWorkflowRunner(max_concurrency=DEFAULT_WORKFLOW_CONCURRENCY)
        )
        self.cost_ledger = StrategistCostLedger(max_session_cost_usd=max_session_cost_usd)
        self.kill_switch = AdvisorKillSwitch(window_size=50)
        self._explicit_enabled = enabled
        self.match_id = str(match_id)

        # Reusable Claude5Client instances from swarm_rocket.advisor (primary + fallback worker)
        self.primary_client = Claude5Client(
            model_id=self.model_id,
            base_url=self.base_url,
            api_key=self.api_key,
            effort="high",
            mode="plan",
            transport=self.transport,
            tools=list(self.tools) if self.tools else None,
        )
        self.worker_client = Claude5Client(
            model_id=self.worker_model_id,
            base_url=self.base_url,
            api_key=self.api_key,
            effort="low",
            mode="plan",
            transport=self.transport,
        )

        self._session: Optional[FableSessionState] = None
        self._sdk_client: Optional[anthropic.AsyncAnthropic] = None
        self._sdk_loop: Optional[asyncio.AbstractEventLoop] = None
        self._active_task: Optional[asyncio.Task[StrategicDirective]] = None
        self._completed: List[StrategicDirective] = []
        self._latest_directive: Optional[StrategicDirective] = None
        self._last_trigger_ts: float = 0.0
        self._run_seq: int = 0
        self._consecutive_failures: int = 0
        self._refusal_count: int = 0

    def is_enabled(self) -> bool:
        """Return True when strategist is allowed to invoke Claude Fable 5.2 (or injected offline mock)."""
        if self._explicit_enabled is not None:
            return bool(self._explicit_enabled)
        if self.transport is not None or self.planner_fn is not None:
            return not _explicit_fable_disabled_in_env()
        return is_fable_enabled()

    @property
    def active_session(self) -> Optional[FableSessionState]:
        return self._session

    def _get_anthropic_client(self) -> anthropic.AsyncAnthropic:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if self._sdk_client is not None and self._sdk_loop is loop:
            return self._sdk_client
        http_client: Optional[httpx2.AsyncClient] = None
        if self.transport is not None:
            http_client = httpx2.AsyncClient(
                base_url=self.base_url,
                transport=_HttpxToHttpx2Transport(self.transport),
            )
        self._sdk_client = anthropic.AsyncAnthropic(
            api_key=self.api_key or "offline-mock-key",
            base_url=self.base_url,
            max_retries=0,
            default_headers={"anthropic-version": ANTHROPIC_API_VERSION},
            http_client=http_client,
        )
        self._sdk_loop = loop
        return self._sdk_client

    async def aclose(self) -> None:
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()
            try:
                await self._active_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._sdk_client is not None:
            await self._sdk_client.close()
            self._sdk_client = None
            self._sdk_loop = None
        await self.primary_client.aclose()
        await self.worker_client.aclose()
        if self.durable_client is not None:
            await self.durable_client.aclose()

    def inject_runtime_instruction(self, instruction: str) -> None:
        """Safely inject a new mid-session instruction into the newest user turn without mutating prefix."""
        if self._session is None:
            self._session = FableSessionState(
                session_id=f"fable-sess-{self._run_seq + 1}",
                system_prompt=self.system_prompt,
                tools=self.tools,
                model_id=self.model_id,
                thinking_display=self.thinking_display,
            )
        self._session.inject_instruction(instruction)

    def should_trigger(
        self,
        *,
        now_s: Optional[float] = None,
        event_kind: Optional[TriggerKind] = None,
    ) -> Tuple[bool, str]:
        """Check whether a new asynchronous Fable 5.2 run should be launched now."""
        if not self.is_enabled():
            return False, "fable_disabled"
        if self.kill_switch.tripped:
            return False, f"kill_switch:{self.kill_switch.trip_reason}"
        if self.cost_ledger.budget_exhausted:
            return False, "session_budget_exhausted"
        if self._active_task is not None and not self._active_task.done():
            return False, "in_flight"

        if event_kind in ("crash", "rfp", "assay", "manual"):
            return True, f"event_trigger:{event_kind}"

        now = time.monotonic() if now_s is None else float(now_s)
        if self._last_trigger_ts == 0.0 or (now - self._last_trigger_ts) >= self.interval_s:
            return True, "periodic_interval"
        return False, "cooldown"

    async def _call_messages_api(
        self,
        payload: Dict[str, Any],
        *,
        tier: Literal["orchestrator", "worker", "grader"] = "orchestrator",
    ) -> Tuple[Dict[str, Any], float]:
        t0 = time.perf_counter()
        client = self._get_anthropic_client()
        create_kwargs: Dict[str, Any] = {
            "model": payload["model"],
            "max_tokens": payload["max_tokens"],
            "thinking": payload["thinking"],
            "messages": payload["messages"],
            "timeout": self.timeout_s,
        }
        for opt_key in ("output_config", "system", "tools", "tool_choice", "cache_control"):
            if opt_key in payload:
                create_kwargs[opt_key] = payload[opt_key]
        if isinstance(payload.get("thinking"), Mapping) and payload["thinking"].get("display") == "updates":
            create_kwargs["extra_headers"] = {"anthropic-beta": "thinking-display-updates-2026-08-18"}

        try:
            raw_resp = await client.messages.with_raw_response.create(**create_kwargs)
            body = await raw_resp.json()
        except anthropic.APITimeoutError:
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.kill_switch.record(latency_ms=elapsed, deadline_ms=self.timeout_s * 1000.0, is_timeout_or_429=True)
            return {"ok": False, "error_code": "timeout"}, elapsed
        except anthropic.RateLimitError:
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.kill_switch.record(latency_ms=elapsed, deadline_ms=self.timeout_s * 1000.0, is_timeout_or_429=True)
            return {"ok": False, "error_code": "http_429"}, elapsed
        except anthropic.APIStatusError as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.kill_switch.record(
                latency_ms=elapsed,
                deadline_ms=self.timeout_s * 1000.0,
                is_timeout_or_429=(exc.status_code == 429),
            )
            return {"ok": False, "error_code": f"http_{exc.status_code}"}, elapsed
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            return {"ok": False, "error_code": f"transport_error:{type(exc).__name__}"}, elapsed

        elapsed = (time.perf_counter() - t0) * 1000.0
        parsed = extract_fable_response(body)
        self.cost_ledger.record(
            tier,
            parsed["resolved_model_id"],
            input_tokens=parsed["input_tokens"],
            output_tokens=parsed["output_tokens"],
            cache_read_input_tokens=parsed["cache_read_input_tokens"],
            cache_creation_input_tokens=parsed["cache_creation_input_tokens"],
        )
        self.kill_switch.record(
            latency_ms=elapsed,
            deadline_ms=self.timeout_s * 1000.0,
            is_timeout_or_429=False,
            model_correct=parsed["ok"],
        )
        return parsed, elapsed

    def _objective_for_trigger(self, trigger_kind: TriggerKind) -> str:
        mapping = {
            "crash": (
                "Diagnose the flight failure or thermal/hardware anomaly in the distilled telemetry, "
                "produce a corrected Python-subset VM patch or recovery action batch, and provide a "
                "clear handoff recap."
            ),
            "rfp": (
                "Evaluate open sealed-bid RFPs and market margins against current cash and fleet assets, "
                "and propose an idempotent action batch if positive NEV."
            ),
            "assay": (
                "Analyze newly revealed mineral assays and geoscan deposits to prioritize expansion "
                "targets, blueprint deployments, or propellant logistics."
            ),
            "manual": (
                "Perform a comprehensive Ground-Segment strategic review and produce a verified action "
                "batch and operational handoff."
            ),
            "periodic": (
                "Review current Space Race company state, weather clearance, fleet health, and market "
                "opportunities; emit only strictly verified high-NEV actions."
            ),
        }
        return mapping.get(trigger_kind, mapping["periodic"])

    def _ensure_session(self) -> Tuple[FableSessionState, List[Dict[str, Any]]]:
        ctx = self.session_ctx.begin_cycle("fable_strategist", match_id=self.match_id)
        if ctx["reset"] or self._session is None:
            self._session = FableSessionState(
                session_id=f"fable-s{ctx['reset_count']}-{self._run_seq + 1}",
                system_prompt=self.system_prompt,
                tools=self.tools,
                model_id=self.model_id,
                thinking_display=self.thinking_display,
            )
        return self._session, list(ctx.get("top_k_context", []))

    async def run_once(
        self,
        store: Any,
        *,
        trigger_kind: TriggerKind = "periodic",
        event_payload: Optional[Mapping[str, Any]] = None,
        complexity: Literal["routine", "standard", "hard", "extreme"] = "standard",
        now_s: Optional[float] = None,
    ) -> StrategicDirective:
        """Execute one complete Plan-Big-Execute-Small strategic cycle with stateless OutcomeGrader verification."""
        self._run_seq += 1
        directive_id = f"dir-{self._run_seq:04d}-{trigger_kind}"
        self._last_trigger_ts = time.monotonic() if now_s is None else float(now_s)

        # Execute Small: distill compact telemetry from local SQLite store ($0 DSN)
        digest = distill_store_telemetry(store, trigger_kind=trigger_kind, event_payload=event_payload)
        tick = int(digest.get("tick", 0) or 0)
        effort = calibrate_effort(
            trigger_kind,
            complexity=complexity,
            prior_failures=self._consecutive_failures,
        )

        if not self.is_enabled():
            return StrategicDirective(
                directive_id=directive_id,
                trigger_kind=trigger_kind,
                tick=tick,
                effort=effort,
                model_id=self.model_id,
                summary="FableStrategist is disabled (set ANTHROPIC_API_KEY and FABLE_ENABLED=true).",
                handoff_recap="Deterministic 1 s control loop continues autonomously without LLM calls.",
                verified=False,
                error_code="fable_disabled",
            )

        session, top_k_ctx = self._ensure_session()
        user_turn_data = build_fable_user_turn(
            digest,
            trigger_kind=trigger_kind,
            objective=self._objective_for_trigger(trigger_kind),
            verified_top_k=top_k_ctx,
        )
        session.append_user_turn(user_turn_data)

        # Plan Big: invoke custom planner_fn or Claude Fable 5.2 via API 2026-10-21
        provider_ms = 0.0
        resolved_model = self.model_id
        progress_updates: List[str] = []
        refusal_category: Optional[str] = None
        parsed_json: Optional[Dict[str, Any]] = None
        error_code: Optional[str] = None

        if self.planner_fn is not None:
            t0 = time.perf_counter()
            try:
                raw_out = await self.planner_fn(user_turn_data, effort)
                provider_ms = (time.perf_counter() - t0) * 1000.0
                if isinstance(raw_out, Mapping):
                    parsed_json = dict(raw_out)
                    session.append_assistant_turn(json.dumps(parsed_json, sort_keys=True))
                else:
                    error_code = "out_of_schema"
            except Exception as exc:
                provider_ms = (time.perf_counter() - t0) * 1000.0
                error_code = f"planner_error:{type(exc).__name__}"
        else:
            payload = session.build_payload(
                effort=effort,
                max_tokens=2048,
                output_schema=STRATEGIC_DIRECTIVE_SCHEMA,
                cache_control={"type": "ephemeral"},
            )
            resp, provider_ms = await self._call_messages_api(payload, tier="orchestrator")
            resolved_model = str(resp.get("resolved_model_id", self.model_id))
            progress_updates = list(resp.get("progress_updates", []))

            # Handle Fable 5.2 safeguard refusal cleanly by retrying on fallback_model_id
            if resp.get("error_code") == "refusal":
                self._refusal_count += 1
                refusal_category = resp.get("refusal_category")
                # Start a clean Fable session next turn so no unanswered turn lingers
                session.rollback_unanswered_user_turn()
                self._session = None
                fb_payload = build_claude5_payload(
                    model=self.fallback_model_id,
                    messages=[{"role": "user", "content": json.dumps(user_turn_data, sort_keys=True)}],
                    max_tokens=1536,
                    output_schema=STRATEGIC_DIRECTIVE_SCHEMA,
                    effort="medium",
                    system=session.system_blocks,
                )
                fb_resp, fb_ms = await self._call_messages_api(fb_payload, tier="worker")
                provider_ms += fb_ms
                if fb_resp.get("ok") and fb_resp.get("text"):
                    resp = fb_resp
                    resolved_model = str(fb_resp.get("resolved_model_id", self.fallback_model_id))
                else:
                    error_code = f"refusal:{refusal_category}"

            if error_code is None:
                if not resp.get("ok") or not resp.get("text"):
                    session.rollback_unanswered_user_turn()
                    error_code = str(resp.get("error_code") or "provider_error")
                else:
                    # Preserve full assistant blocks append-only when the active Fable session succeeded
                    if self._session is session:
                        raw_blocks = resp.get("raw_content") or [{"type": "text", "text": resp["text"]}]
                        session.append_assistant_turn(raw_blocks)
                    try:
                        cand = json.loads(resp["text"])
                        if isinstance(cand, Mapping):
                            parsed_json = dict(cand)
                        else:
                            error_code = "out_of_schema"
                    except json.JSONDecodeError:
                        error_code = "out_of_schema"

        if error_code is not None or parsed_json is None:
            self._consecutive_failures += 1
            directive = StrategicDirective(
                directive_id=directive_id,
                trigger_kind=trigger_kind,
                tick=tick,
                effort=effort,
                model_id=resolved_model,
                summary=f"Strategic cycle failed ({error_code}); deterministic control plane retained.",
                handoff_recap="No unsafe actions emitted; fast deterministic loop continues.",
                verified=False,
                progress_updates=tuple(progress_updates),
                refusal_category=refusal_category,
                error_code=error_code or "unknown_error",
                provider_ms=provider_ms,
            )
            self._latest_directive = directive
            self._completed.append(directive)
            return directive

        rec_actions = [dict(a) for a in parsed_json.get("recommended_actions", []) if isinstance(a, Mapping)]
        vm_patches = [dict(p) for p in parsed_json.get("vm_patches", []) if isinstance(p, Mapping)]
        priority_missions = [str(m) for m in parsed_json.get("priority_missions", [])]
        summary = str(parsed_json.get("summary", "Strategic review completed."))
        handoff = str(parsed_json.get("handoff_recap", summary))

        # Stateless OutcomeGrader verification before any directive is marked verified
        grade_verdict: Optional[GradeVerdict] = None
        verified = True
        if rec_actions:
            grade_verdict = self.grader.grade_action_batch(rec_actions, state_snapshot=digest)
            verified = grade_verdict.passed

        for patch in vm_patches:
            p_mode: Literal["flight", "site"] = "site" if patch.get("mode") == "site" else "flight"
            p_verdict = self.grader.grade_vm_script(str(patch.get("source", "")), mode=p_mode)
            if not p_verdict.passed:
                verified = False
                if grade_verdict is None or grade_verdict.passed:
                    grade_verdict = p_verdict

        # Optional Durable Intelligence commitment check
        durable_check: Optional[Dict[str, Any]] = None
        if verified and rec_actions and self.durable_client is not None:
            obs = Observation(
                fixture_id=self.match_id,
                revision=tick,
                remaining_time_s=60.0,
                phase=trigger_kind,
                state={"tick": tick, "cash_usd": digest.get("cash_usd", 0.0)},
                legal_options=[str(a.get("kind", "")) for a in rec_actions],
                deadline_ms=500,
            )
            durable_check = await self.durable_client.check_commitments(
                obs,
                [str(a.get("kind", "")) for a in rec_actions],
                timeout_ms=250,
            )
            if durable_check.get("error_code") not in (None, "durable_api_disabled") and not durable_check.get("ok", False):
                verified = False

        if verified:
            self._consecutive_failures = 0
            # Persist strictly structured verified facts into VerifiedArchive (zero prose!)
            step_tokens = [
                re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(a.get("kind", "noop")))[:64]
                for a in rec_actions
            ] or ["review_hold"]
            self.archive.record_verified(
                match_id=self.match_id,
                milestone=max(0, tick),
                cycles=len(step_tokens),
                energy_margin_kj=float(digest.get("cash_usd", 0.0)),
                strategy_hash=make_strategy_hash(step_tokens),
                verified_steps=step_tokens,
                extra={
                    "trigger": trigger_kind,
                    "effort": effort,
                    "actions_n": len(rec_actions),
                    "patches_n": len(vm_patches),
                },
            )
        else:
            self._consecutive_failures += 1

        directive = StrategicDirective(
            directive_id=directive_id,
            trigger_kind=trigger_kind,
            tick=tick,
            effort=effort,
            model_id=resolved_model,
            summary=summary,
            handoff_recap=handoff,
            recommended_actions=tuple(rec_actions) if verified else (),
            vm_patches=tuple(vm_patches) if verified else (),
            priority_missions=tuple(priority_missions),
            verified=verified,
            grade_verdict=grade_verdict,
            durable_check=durable_check,
            progress_updates=tuple(progress_updates),
            refusal_category=refusal_category,
            error_code=None if verified else "grade_rejected",
            provider_ms=provider_ms,
        )
        self._latest_directive = directive
        self._completed.append(directive)
        return directive

    def submit_async(
        self,
        store: Any,
        *,
        trigger_kind: TriggerKind = "periodic",
        event_payload: Optional[Mapping[str, Any]] = None,
        complexity: Literal["routine", "standard", "hard", "extreme"] = "standard",
        now_s: Optional[float] = None,
    ) -> Optional[asyncio.Task[StrategicDirective]]:
        """Launch non-blocking background asyncio.Task (0 ms blocking on 1 s control loop)."""
        ok, _ = self.should_trigger(now_s=now_s, event_kind=trigger_kind)
        if not ok:
            return None
        self._last_trigger_ts = time.monotonic() if now_s is None else float(now_s)
        task = asyncio.create_task(
            self.run_once(
                store,
                trigger_kind=trigger_kind,
                event_payload=event_payload,
                complexity=complexity,
                now_s=self._last_trigger_ts,
            )
        )
        self._active_task = task
        return task

    def maybe_trigger(
        self,
        store: Any,
        *,
        now_s: Optional[float] = None,
        event_kind: Optional[TriggerKind] = None,
        event_payload: Optional[Mapping[str, Any]] = None,
    ) -> Optional[asyncio.Task[StrategicDirective]]:
        """Convenience hook called every 1 s tick; immediately returns None unless triggered."""
        kind: TriggerKind = event_kind or "periodic"
        return self.submit_async(store, trigger_kind=kind, event_payload=event_payload, now_s=now_s)

    def poll_latest_directive(self) -> Optional[StrategicDirective]:
        """Non-blocking retrieval of the next completed StrategicDirective (if any)."""
        if self._completed:
            return self._completed.pop(0)
        return None

    async def wait_active(self) -> Optional[StrategicDirective]:
        if self._active_task is not None:
            return await self._active_task
        return self._latest_directive

    def status_snapshot(self) -> Dict[str, Any]:
        """Safe read-only status dictionary for /status telemetry (never exposes API keys)."""
        return {
            "enabled": self.is_enabled(),
            "model_id": self.model_id,
            "fallback_model_id": self.fallback_model_id,
            "interval_s": self.interval_s,
            "in_flight": bool(self._active_task is not None and not self._active_task.done()),
            "runs_total": self._run_seq,
            "consecutive_failures": self._consecutive_failures,
            "refusal_count": self._refusal_count,
            "session_id": self._session.session_id if self._session else None,
            "session_prefix_hash": self._session.prefix_hash[:16] if self._session else None,
            "session_turns": self._session.turn_count if self._session else 0,
            "cost_ledger": self.cost_ledger.snapshot(),
            "kill_switch": self.kill_switch.status(),
            "latest_directive": (
                {
                    "directive_id": self._latest_directive.directive_id,
                    "trigger_kind": self._latest_directive.trigger_kind,
                    "tick": self._latest_directive.tick,
                    "effort": self._latest_directive.effort,
                    "verified": self._latest_directive.verified,
                    "summary": self._latest_directive.summary,
                    "error_code": self._latest_directive.error_code,
                    "provider_ms": round(self._latest_directive.provider_ms, 2),
                }
                if self._latest_directive
                else None
            ),
        }


__all__ = [
    "DEFAULT_ACTION_BATCH_RUBRIC",
    "DEFAULT_FLIGHT_VM_RUBRIC",
    "DEFAULT_MAX_TASKS_PER_RUN",
    "DEFAULT_SITE_VM_RUBRIC",
    "DEFAULT_STRATEGIST_INTERVAL_S",
    "DEFAULT_WORKFLOW_CONCURRENCY",
    "FABLE_52_MODEL",
    "FABLE_52_SYSTEM_PROMPT",
    "FABLE_EFFORT_LEVELS",
    "HAIKU_55_MODEL",
    "MAX_STRATEGIST_INTERVAL_S",
    "MAX_WORKFLOW_CONCURRENCY",
    "MIN_STRATEGIST_INTERVAL_S",
    "MODEL_PRICING_PER_MTOK",
    "SONNET_55_MODEL",
    "STRATEGIC_DIRECTIVE_SCHEMA",
    "CriterionVerdict",
    "DynamicWorkflowRunner",
    "FableEffort",
    "FablePrefixMutationError",
    "FableSessionState",
    "FableStrategist",
    "GradeVerdict",
    "OutcomeGrader",
    "OutcomeLoopResult",
    "OutcomeRubric",
    "RubricCriterion",
    "StrategicDirective",
    "StrategistCostLedger",
    "TierUsage",
    "TriggerKind",
    "WorkflowItemResult",
    "WorkflowProgressEvent",
    "WorkflowRunResult",
    "build_fable_system_prompt",
    "build_fable_user_turn",
    "calibrate_effort",
    "distill_store_telemetry",
    "estimate_token_cost_usd",
    "extract_fable_response",
    "is_fable_enabled",
]
