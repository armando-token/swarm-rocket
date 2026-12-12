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
    FoundryDecisionClient,
    Observation,
    TypeSafeJevClient,
    _HttpxToHttpx2Transport,
    build_claude5_payload,
    extract_claude5_text,
    validate_claude5_payload,
)
from . import astro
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
JEV_MODEL: str = "jev-1.14.0"
FOUNDRY_DECISION_MODEL: str = "microsoft-decision-1.1"

FableEffort = Literal["low", "medium", "high", "xhigh", "max"]
FABLE_EFFORT_LEVELS: Tuple[FableEffort, ...] = ("low", "medium", "high", "xhigh", "max")

TriggerKind = Literal["periodic", "crash", "rfp", "assay", "manual"]
FastAdvisorProvider = Literal["none", "jev", "foundry", "haiku"]
FableSpeedMode = Literal["standard", "fast"]
ThinkingDisplayMode = Literal["omitted", "updates", "summarized"]

TRIGGER_PRIORITY: Dict[str, int] = {
    "crash": 3,
    "rfp": 2,
    "assay": 1,
    "manual": 1,
    "periodic": 0,
}

DEFAULT_EVENT_COOLDOWNS_S: Dict[str, float] = {
    "crash": 10.0,
    "rfp": 15.0,
    "assay": 10.0,
    "manual": 0.0,
}

ALL_FLIGHT_PHASES_5: Tuple[str, ...] = (
    "ascent",
    "booster_landing",
    "powered_descent",
    "atmospheric_reentry",
    "orbital_docking",
)

DEFAULT_SITE_SCENARIOS_7: Tuple[str, ...] = (
    "lunar_night",
    "cme_storm",
    "cryo_boiloff",
    "silica_glaze",
    "high_heat",
    "kessler_debris",
    "combined_stress",
)

MIN_STRATEGIST_INTERVAL_S: float = 15.0
MAX_STRATEGIST_INTERVAL_S: float = 60.0
DEFAULT_STRATEGIST_INTERVAL_S: float = 30.0
DEFAULT_CIRCUIT_COOLDOWN_S: float = 60.0
DEFAULT_FABLE_MAX_TOKENS: int = 8192
MIN_FABLE_MAX_TOKENS: int = 2048
MAX_FABLE_MAX_TOKENS: int = 32768

DEFAULT_WORKFLOW_CONCURRENCY: int = 16
MAX_WORKFLOW_CONCURRENCY: int = 256
DEFAULT_MAX_TASKS_PER_RUN: int = 1000

# Public list rates ($ / MTok) used for transparent Plan-Big-Execute-Small metering
MODEL_PRICING_PER_MTOK: Dict[str, Dict[str, float]] = {
    "claude-fable-5-2": {"input": 8.0, "output": 40.0, "cache_read": 0.20},
    "claude-fable-5-1": {"input": 8.0, "output": 40.0, "cache_read": 0.20},
    "claude-sonnet-5-5": {"input": 2.0, "output": 10.0, "cache_read": 0.10},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_read": 0.01},
    "jev-1.14.0": {"input": 0.042, "output": 0.0, "cache_read": 0.0},
    "microsoft-decision-1.1": {"input": 0.042, "output": 0.0, "cache_read": 0.0},
}

_TRUTHY_ENV: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV: frozenset[str] = frozenset({"0", "false", "no", "off"})


def get_strategist_model() -> str:
    raw = os.environ.get("STRATEGIST_MODEL", "").strip()
    return raw or FABLE_52_MODEL


def get_strategist_fallback_model() -> str:
    raw = os.environ.get("STRATEGIST_FALLBACK_MODEL", "").strip()
    return raw or SONNET_55_MODEL


def get_fast_advisor_provider() -> FastAdvisorProvider:
    raw = os.environ.get("FAST_ADVISOR_PROVIDER", "none").strip().lower()
    if raw in ("jev", "foundry", "haiku"):
        return raw  # type: ignore[return-value]
    return "none"


def get_fable_speed() -> FableSpeedMode:
    raw = os.environ.get("FABLE_SPEED", "standard").strip().lower()
    return "fast" if raw == "fast" else "standard"


def get_fable_max_tokens() -> int:
    raw = os.environ.get("FABLE_MAX_TOKENS", "").strip()
    if not raw:
        return DEFAULT_FABLE_MAX_TOKENS
    try:
        val = int(raw)
    except ValueError:
        return DEFAULT_FABLE_MAX_TOKENS
    return max(MIN_FABLE_MAX_TOKENS, min(MAX_FABLE_MAX_TOKENS, val))


def get_fable_thinking_display() -> ThinkingDisplayMode:
    raw = os.environ.get("FABLE_THINKING_DISPLAY", "updates").strip().lower()
    if raw in ("omitted", "updates", "summarized"):
        return raw  # type: ignore[return-value]
    return "updates"


def is_fable_compaction_enabled() -> bool:
    raw = os.environ.get("FABLE_COMPACTION_ENABLED")
    if raw is None or not raw.strip():
        return True
    return raw.strip().lower() not in _FALSY_ENV


def is_fable_advisor_tool_enabled() -> bool:
    raw = os.environ.get("FABLE_ADVISOR_TOOL_ENABLED", "").strip().lower()
    return raw in _TRUTHY_ENV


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
- Action batches must strictly obey POST /v1/company/actions schemas with zero unknown fields, max 64 actions per batch, and deterministic idempotency keys.
- In JSON output, emit each item of recommended_actions strictly as {"kind": "<action_kind>", "params_json": "<JSON object string of parameters>"} matching the strict output schema."""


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


def _select_thinking_for_model(
    model_id: str,
    *,
    has_tools: bool = False,
    thinking_display: ThinkingDisplayMode = "updates",
) -> Dict[str, Any]:
    """Select per-model Claude 5.x thinking configuration (adaptive / between_tools / disabled)."""
    low = str(model_id or "").lower()
    if "haiku" in low:
        return {"type": "disabled"}
    if "sonnet" in low:
        if has_tools:
            return {"type": "between_tools"}
        cfg: Dict[str, Any] = {"type": "adaptive"}
        if thinking_display:
            cfg["display"] = thinking_display
        return cfg
    cfg = {"type": "adaptive"}
    if thinking_display:
        cfg["display"] = thinking_display
    return cfg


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
        max_tokens: Optional[int] = None,
        output_schema: Optional[Dict[str, Any]] = None,
        cache_control: Optional[Dict[str, Any]] = None,
        speed: Optional[str] = None,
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

        eff_max_tokens = get_fable_max_tokens() if max_tokens is None else int(max_tokens)
        thinking_cfg = _select_thinking_for_model(
            self.model_id,
            has_tools=bool(self._frozen_tools),
            thinking_display=self.thinking_display,
        )

        sys_payload: Any = self.system_blocks
        if cache_control is not None and sys_payload:
            # Attach cache breakpoint on system block cleanly at session prefix (never mutable)
            sys_payload = copy.deepcopy(sys_payload)
            sys_payload[-1]["cache_control"] = dict(cache_control)

        payload = build_claude5_payload(
            model=self.model_id,
            messages=self.messages,
            max_tokens=eff_max_tokens,
            output_schema=output_schema,
            effort=effort,
            thinking=thinking_cfg,
            system=sys_payload,
            tools=self.tools_list if self._frozen_tools else None,
            speed=speed,
            cache_control=cache_control,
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

    if stop_reason == "refusal":
        err_code: Optional[str] = "refusal"
        is_ok = False
    elif stop_reason == "max_tokens":
        err_code = "max_tokens_truncated"
        is_ok = False
    else:
        err_code = text_err
        is_ok = text is not None

    usage = body.get("usage") if isinstance(body.get("usage"), Mapping) else {}
    return {
        "ok": is_ok,
        "text": text,
        "error_code": err_code,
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


def _extract_home_weather(state: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Read home_weather from state.home_weather or state.home_spaceport.weather, defaulting clearance to 'unknown'."""
    if not isinstance(state, Mapping):
        return {"clearance": "unknown"}
    raw_hw = state.get("home_weather")
    if isinstance(raw_hw, Mapping):
        hw = dict(raw_hw)
        if hw.get("clearance"):
            hw["clearance"] = str(hw["clearance"]).lower()
            return hw
        if hw.get("weather"):
            hw["clearance"] = str(hw["weather"]).lower()
            return hw
    elif isinstance(raw_hw, str) and raw_hw.strip():
        return {"clearance": raw_hw.strip().lower()}

    sp = state.get("home_spaceport")
    if isinstance(sp, Mapping):
        sp_w = sp.get("weather")
        if isinstance(sp_w, Mapping):
            hw = dict(sp_w)
            clr = hw.get("clearance") or hw.get("weather") or "unknown"
            hw["clearance"] = str(clr).lower()
            return hw
        if isinstance(sp_w, str) and sp_w.strip():
            return {"clearance": sp_w.strip().lower()}

    return {"clearance": "unknown"}


def _extract_weather_clearance(state: Optional[Mapping[str, Any]]) -> str:
    return str(_extract_home_weather(state).get("clearance", "unknown")).lower()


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
        phase: Optional[str] = None,
        phases: Optional[Sequence[str]] = None,
        vehicle_cfg: Optional[Any] = None,
        scenario_cfg: Optional[Any] = None,
        sim_kwargs: Optional[Mapping[str, Any]] = None,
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

        # 2. Explicit actuator / no-autopilot check for flight mode (supports all 5 FlightPhase)
        if mode == "flight":
            phase_list_chk = list(phases) if phases else ([phase] if phase else ["ascent"])
            has_throttle = "throttle" in source
            has_pitch = "pitch_deg" in source
            has_seco_zero = bool(re.search(r"[\"']throttle[\"']\s*:\s*0(?:\.0)?\b|throttle\s*=\s*0(?:\.0)?\b", source))
            has_reentry_att = "aoa_cmd_deg" in source or "bank_deg" in source or has_pitch
            has_dock_rcs = "thrust_x" in source and "thrust_y" in source

            act_failures: List[str] = []
            for ph in phase_list_chk:
                if ph == "orbital_docking":
                    if not has_dock_rcs:
                        act_failures.append("orbital_docking requires explicit thrust_x and thrust_y")
                elif ph == "atmospheric_reentry":
                    if not (has_throttle and has_reentry_att):
                        act_failures.append("atmospheric_reentry requires explicit throttle and aoa_cmd_deg/bank_deg")
                elif ph in ("booster_landing", "powered_descent"):
                    if not (has_throttle and has_pitch):
                        act_failures.append(f"{ph} requires explicit throttle and retrograde pitch_deg")
                else:
                    if not (has_throttle and has_pitch and has_seco_zero):
                        act_failures.append(
                            f"Missing explicit actuator command (throttle={has_throttle}, pitch_deg={has_pitch}, seco_zero={has_seco_zero})"
                        )
            act_ok = len(act_failures) == 0
            verdicts.append(
                CriterionVerdict(
                    name="explicit_seco_or_attitude",
                    met=act_ok,
                    evidence=(
                        f"Found explicit phase actuator commands for {phase_list_chk}."
                        if act_ok
                        else "; ".join(act_failures[:2])
                    ),
                    remediation=""
                    if act_ok
                    else "Return explicit phase actuator keys (throttle+pitch_deg+0.0 SECO, aoa_cmd_deg/bank_deg, or thrust_x/thrust_y) from step(telem, mem).",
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
            total_runs = 0
            failures: List[str] = []
            sim_metrics: List[Dict[str, Any]] = []
            sig = inspect.signature(chosen_sim)

            if mode == "flight":
                target_phases: List[Optional[str]] = (
                    list(phases) if phases else ([phase] if phase is not None else [None])
                )
                metrics["phases_tested"] = [p or "ascent" for p in target_phases]
                for ph in target_phases:
                    for seed in seed_list:
                        total_runs += 1
                        try:
                            kwargs: Dict[str, Any] = {}
                            if sim_kwargs:
                                for k, v in sim_kwargs.items():
                                    if k in sig.parameters:
                                        kwargs[k] = v
                            if "phase" in sig.parameters and ph is not None:
                                kwargs["phase"] = ph
                            if "vehicle_cfg" in sig.parameters:
                                if vehicle_cfg is not None:
                                    kwargs["vehicle_cfg"] = (
                                        dict(vehicle_cfg) if isinstance(vehicle_cfg, Mapping) else vehicle_cfg
                                    )
                                elif ph is not None:
                                    kwargs["vehicle_cfg"] = self._default_vehicle_for_phase(ph)
                            if ph == "powered_descent" and "body_id" in sig.parameters and "body_id" not in kwargs:
                                kwargs["body_id"] = "moon"
                            if ph == "atmospheric_reentry" and "entry_fpa_deg" in sig.parameters and "entry_fpa_deg" not in kwargs:
                                kwargs["entry_fpa_deg"] = -2.8
                            if "dispersion_seed" in sig.parameters:
                                kwargs["dispersion_seed"] = seed
                            elif "seed" in sig.parameters:
                                kwargs["seed"] = seed
                            elif "weather_seed" in sig.parameters:
                                kwargs["weather_seed"] = seed
                            s_res = chosen_sim(source, **kwargs)
                            s_ok, s_diag, s_meta = _interpret_sim_result(s_res)
                        except Exception as exc:
                            s_ok, s_diag, s_meta = False, f"sim_exception:{type(exc).__name__}:{exc}", {}
                        sim_metrics.append({"phase": ph or "ascent", "seed": seed, "ok": s_ok, "diagnostic": s_diag, **s_meta})
                        if s_ok:
                            passes += 1
                        else:
                            failures.append(f"phase={ph or 'ascent'},seed={seed}:{s_diag}")
            else:
                if isinstance(scenario_cfg, Sequence) and not isinstance(scenario_cfg, (str, bytes)):
                    scenario_list: List[Any] = list(scenario_cfg)
                else:
                    scenario_list = [scenario_cfg]
                metrics["scenarios_tested"] = [
                    str(sc) if sc is not None else "lunar_night" for sc in scenario_list
                ]
                for sc in scenario_list:
                    for seed in seed_list:
                        total_runs += 1
                        try:
                            kwargs = {}
                            if sim_kwargs:
                                for k, v in sim_kwargs.items():
                                    if k in sig.parameters:
                                        kwargs[k] = v
                            if "scenario_cfg" in sig.parameters and sc is not None:
                                kwargs["scenario_cfg"] = dict(sc) if isinstance(sc, Mapping) else sc
                            if "seed" in sig.parameters:
                                kwargs["seed"] = seed
                            s_res = chosen_sim(source, **kwargs)
                            s_ok, s_diag, s_meta = _interpret_sim_result(s_res)
                        except Exception as exc:
                            s_ok, s_diag, s_meta = False, f"sim_exception:{type(exc).__name__}:{exc}", {}
                        sim_metrics.append({"scenario": sc or "lunar_night", "seed": seed, "ok": s_ok, "diagnostic": s_diag, **s_meta})
                        if s_ok:
                            passes += 1
                        else:
                            failures.append(f"scenario={sc or 'lunar_night'},seed={seed}:{s_diag}")

            all_pass = total_runs > 0 and passes == total_runs
            metrics["sim_runs"] = sim_metrics
            metrics["sim_pass_rate"] = passes / float(max(1, total_runs))
            verdicts.append(
                CriterionVerdict(
                    name="rk4_dispersion_pass" if mode == "flight" else "site_fdir_survival",
                    met=all_pass,
                    evidence=f"Passed {passes}/{total_runs} physics twin runs."
                    if all_pass
                    else f"Passed {passes}/{total_runs} runs; failures: {'; '.join(failures[:3])}",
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

    @staticmethod
    def _default_vehicle_for_phase(phase: str) -> Any:
        try:
            from . import rk4_twin

            if phase == "powered_descent":
                return rk4_twin.LUNAR_LANDER_CFG
            if phase == "orbital_docking":
                return rk4_twin.VACUUM_TUG_CFG
            if phase == "atmospheric_reentry":
                return rk4_twin.VehicleConfig(
                    name="reentry_capsule_mk1",
                    stages=(
                        rk4_twin.StageConfig(
                            name="Deorbit-S1",
                            propellant="methalox",
                            propellant_mass_t=4.0,
                            engine_count=2,
                            thrust_per_engine_kn=120.0,
                            nozzle_expansion_ratio=40.0,
                            reusable=True,
                            vacuum_built=True,
                        ),
                    ),
                    fairing_diameter_m=3.6,
                    fairing_length_m=5.0,
                    has_fairing=False,
                    bus_dry_mass_t=2.5,
                    heatshield_diameter_m=4.2,
                    ablator_mass_t=1.2,
                    lift_to_drag=0.35,
                    has_chutes=True,
                )
            return rk4_twin.STARTER_LIFTER_MK1_CFG
        except Exception:
            return None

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
                    if not astro._azimuth_in_corridor(az, float(min_az), float(max_az)):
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
        clearance = _extract_weather_clearance(state_snapshot)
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
        phase: Optional[str] = None,
        phases: Optional[Sequence[str]] = None,
        vehicle_cfg: Optional[Any] = None,
        scenario_cfg: Optional[Any] = None,
        sim_kwargs: Optional[Mapping[str, Any]] = None,
        seeds: Sequence[int] = (0, 1, 2),
        linter_fn: Optional[Callable[..., Any]] = None,
        sim_fn: Optional[Callable[..., Any]] = None,
        rubric: Optional[OutcomeRubric] = None,
    ) -> GradeVerdict:
        """Async wrapper combining deterministic VM/RK4 grading with optional stateless secondary LLM judge."""
        eff_rubric = rubric or (DEFAULT_FLIGHT_VM_RUBRIC if mode == "flight" else DEFAULT_SITE_VM_RUBRIC)
        base = await asyncio.to_thread(
            self.grade_vm_script,
            source,
            mode=mode,
            phase=phase,
            phases=phases,
            vehicle_cfg=vehicle_cfg,
            scenario_cfg=scenario_cfg,
            sim_kwargs=sim_kwargs,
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

    async def grade_flight_phases_async(
        self,
        source: str,
        *,
        phases: Sequence[str] = ALL_FLIGHT_PHASES_5,
        seeds: Sequence[int] = (0,),
        vehicle_cfg: Optional[Any] = None,
        sim_kwargs: Optional[Mapping[str, Any]] = None,
        linter_fn: Optional[Callable[..., Any]] = None,
        sim_fn: Optional[Callable[..., Any]] = None,
        rubric: Optional[OutcomeRubric] = None,
    ) -> GradeVerdict:
        """Grade a flight VM script across the specified FlightPhase values (defaults to all 5 phases)."""
        return await self.grade_vm_script_async(
            source,
            mode="flight",
            phases=phases,
            vehicle_cfg=vehicle_cfg,
            sim_kwargs=sim_kwargs,
            seeds=seeds,
            linter_fn=linter_fn,
            sim_fn=sim_fn,
            rubric=rubric,
        )

    async def grade_site_scenarios_async(
        self,
        source: str,
        *,
        scenarios: Sequence[str] = DEFAULT_SITE_SCENARIOS_7,
        seeds: Sequence[int] = (0,),
        sim_kwargs: Optional[Mapping[str, Any]] = None,
        linter_fn: Optional[Callable[..., Any]] = None,
        sim_fn: Optional[Callable[..., Any]] = None,
        rubric: Optional[OutcomeRubric] = None,
    ) -> GradeVerdict:
        """Grade a site autonomy VM script across all 7 HITL site scenarios by default."""
        return await self.grade_vm_script_async(
            source,
            mode="site",
            scenario_cfg=tuple(scenarios),
            sim_kwargs=sim_kwargs,
            seeds=seeds,
            linter_fn=linter_fn,
            sim_fn=sim_fn,
            rubric=rubric,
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
    speed: Optional[str] = None,
) -> float:
    """Compute list-rate cost in USD matching the Plan-Big-Execute-Small pricing formula."""
    prices = MODEL_PRICING_PER_MTOK.get(model_id, MODEL_PRICING_PER_MTOK[FABLE_52_MODEL])
    base_usd = (
        input_tokens * prices["input"]
        + cache_creation_input_tokens * prices["input"] * 1.25
        + cache_read_input_tokens * prices["cache_read"]
        + output_tokens * prices["output"]
    ) / 1e6
    mult = 2.0 if str(speed or "").lower() == "fast" else 1.0
    return base_usd * mult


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
        speed: Optional[str] = None,
    ) -> float:
        cost = estimate_token_cost_usd(
            model_id,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_input_tokens=cache_read_input_tokens,
            cache_creation_input_tokens=cache_creation_input_tokens,
            speed=speed,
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
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string"},
                    "params_json": {"type": "string"},
                },
                "required": ["kind", "params_json"],
                "additionalProperties": False,
            },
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


def _normalize_recommended_actions(raw_items: Any) -> List[Dict[str, Any]]:
    """Normalize recommended_actions accepting both strict {kind, params_json} envelopes
    and legacy direct action dicts (used by offline tests / mock planners).

    Fails closed by raising ValueError('out_of_schema:...') on malformed params_json.
    """
    if raw_items is None:
        return []
    if not isinstance(raw_items, Sequence) or isinstance(raw_items, (str, bytes)):
        raise ValueError("out_of_schema:recommended_actions_must_be_list")

    normalized: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            raise ValueError(f"out_of_schema:action_{idx}_not_object")
        raw_kind = item.get("kind")
        if not isinstance(raw_kind, str) or not raw_kind.strip():
            raise ValueError(f"out_of_schema:action_{idx}_missing_kind")
        kind = raw_kind.strip()

        if "params_json" in item:
            raw_params = item["params_json"]
            if not isinstance(raw_params, str):
                raise ValueError(f"out_of_schema:action_{idx}_params_json_not_string")
            try:
                decoded = json.loads(raw_params) if raw_params.strip() else {}
            except (json.JSONDecodeError, TypeError) as exc:
                raise ValueError(f"out_of_schema:action_{idx}_invalid_params_json:{exc}") from exc
            if not isinstance(decoded, Mapping):
                raise ValueError(f"out_of_schema:action_{idx}_params_json_not_object")
            merged = dict(decoded)
            if "kind" in merged and str(merged["kind"]).strip() != kind:
                raise ValueError(f"out_of_schema:action_{idx}_kind_mismatch")
            merged["kind"] = kind
            normalized.append(merged)
        else:
            legacy = dict(item)
            legacy["kind"] = kind
            normalized.append(legacy)
    return normalized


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


def _as_entity_seq(raw: Any, key_field: str = "id") -> List[Any]:
    """Normalize a live-telemetry collection to a list.

    v18.x compact telemetry returns assemblies/blueprints/kits as a DICT keyed by id;
    legacy fixtures use a list. A dict was silently treated as empty, so Fable saw an
    empty fleet and recommended no actions. Fold the key back in as ``id`` when absent.
    """
    if isinstance(raw, Mapping):
        out: List[Any] = []
        for k, v in raw.items():
            if isinstance(v, Mapping):
                vv = dict(v)
                vv.setdefault(key_field, k)
                vv.setdefault("id", k)
                out.append(vv)
            else:
                out.append(v)
        return out
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return list(raw)
    return []


def _compact_state_assemblies(raw_assemblies: Any, limit: int = 16) -> List[Dict[str, Any]]:
    seq = _as_entity_seq(raw_assemblies, key_field="assembly_id")
    if not seq:
        return []
    out: List[Dict[str, Any]] = []
    for item in seq[:limit]:
        if not isinstance(item, Mapping):
            continue
        compact: Dict[str, Any] = {}
        for k in (
            "assembly_id",
            "id",
            "name",
            "node_id",
            "location_node",
            "destination_node",
            "status",
            "state",
            "in_transit",
            "mass_t",
            "dry_mass_t",
            "fuel_lox_t",
            "fuel_lh2_t",
            "fuel_lch4_t",
            "health",
        ):
            if k in item and item[k] is not None:
                compact[k] = item[k]
        if isinstance(item.get("propellant"), Mapping):
            compact["propellant"] = dict(item["propellant"])
        if isinstance(item.get("modules"), Sequence) and not isinstance(item.get("modules"), (str, bytes)):
            compact["modules"] = [
                (m.get("id") or m.get("module_id") or m.get("kind")) if isinstance(m, Mapping) else str(m)
                for m in item["modules"][:12]
            ]
        out.append(compact)
    return out


def _compact_inventories(raw_inv: Any, limit: int = 16) -> Any:
    if isinstance(raw_inv, Mapping):
        comp: Dict[str, Any] = {}
        for node_or_comm, val in list(raw_inv.items())[:limit]:
            if isinstance(val, Mapping):
                sub = {str(k): v for k, v in val.items() if v not in (0, 0.0, None)}
                if sub:
                    comp[str(node_or_comm)] = sub
            elif val not in (0, 0.0, None):
                comp[str(node_or_comm)] = val
        return comp
    if isinstance(raw_inv, Sequence) and not isinstance(raw_inv, (str, bytes)):
        return [dict(x) if isinstance(x, Mapping) else x for x in raw_inv[:limit]]
    return {}


def _compact_named_items(raw_items: Any, limit: int = 16) -> List[Any]:
    seq = _as_entity_seq(raw_items)
    if not seq:
        return []
    out: List[Any] = []
    for item in seq[:limit]:
        if isinstance(item, Mapping):
            out.append(
                {
                    k: v
                    for k, v in item.items()
                    if k not in ("source", "telemetry", "booster_telemetry", "raw_json")
                }
            )
        else:
            out.append(item)
    return out


def _compact_market_snapshot(snap: Any, max_entries: int = 8) -> Optional[Dict[str, Any]]:
    if not isinstance(snap, Mapping):
        return None
    data = snap.get("data") if "data" in snap else snap.get("payload")
    tick = snap.get("tick")
    if isinstance(data, Mapping):
        compact_data: Dict[str, Any] = {}
        for k, v in data.items():
            if isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                compact_data[str(k)] = [
                    dict(x) if isinstance(x, Mapping) else x for x in v[:max_entries]
                ]
            else:
                compact_data[str(k)] = v
        return {"tick": tick, "data": compact_data}
    if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
        return {"tick": tick, "data": [dict(x) if isinstance(x, Mapping) else x for x in data[:max_entries]]}
    return {"tick": tick, "data": data}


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
            "home_weather": {"clearance": "unknown"},
            "assemblies": [],
            "inventories": {},
            "kits": [],
            "blueprints": [],
            "market_snapshots": {},
            "missions": [],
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
        if "home_weather" not in digest:
            digest["home_weather"] = _extract_home_weather(digest)
        if event_payload is not None:
            digest["event_payload"] = copy.deepcopy(dict(event_payload))
        return digest

    latest_state: Dict[str, Any] = {}
    if hasattr(store, "get_merged_company_state") and callable(store.get_merged_company_state):
        raw_st = store.get_merged_company_state()
        if isinstance(raw_st, Mapping):
            latest_state = dict(raw_st)
    elif hasattr(store, "get_latest_state") and callable(store.get_latest_state):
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
    home_weather: Dict[str, Any] = _extract_home_weather(latest_state)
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
            if "cash_usd" in data:
                cash_usd = float(data["cash_usd"])
            elif "cash" in data:
                cash_usd = float(data["cash"])
            if isinstance(data.get("home_weather"), Mapping):
                hw = dict(data["home_weather"])
                hw["clearance"] = str(hw.get("clearance") or hw.get("weather") or "unknown").lower()
                home_weather = hw
        elif kind == "assay_discovery" and not seen_assays:
            recent_assays.append(dict(data))
        elif kind == "event" and not seen_events:
            recent_events.append(dict(data))

    market_snapshots: Dict[str, Any] = {}
    if hasattr(store, "get_latest_market_snapshot") and callable(store.get_latest_market_snapshot):
        for m_kind in ("rfps", "macro", "orderbook"):
            try:
                raw_snap = store.get_latest_market_snapshot(m_kind)
            except Exception:
                raw_snap = None
            comp_snap = _compact_market_snapshot(raw_snap, max_entries=max_recent)
            if comp_snap is not None:
                market_snapshots[m_kind] = comp_snap

    missions_summary: List[Any] = []
    if hasattr(store, "list_missions") and callable(store.list_missions):
        missions_summary = _safe_list("list_missions", max_recent * 2)
    elif isinstance(latest_state.get("missions"), Sequence) and not isinstance(latest_state.get("missions"), (str, bytes)):
        missions_summary = _compact_named_items(latest_state.get("missions"), limit=max_recent * 2)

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
        "assemblies": _compact_state_assemblies(latest_state.get("assemblies")),
        "inventories": _compact_inventories(latest_state.get("inventories")),
        "kits": _compact_named_items(latest_state.get("kits")),
        "blueprints": _compact_named_items(latest_state.get("blueprints")),
        "market_snapshots": market_snapshots,
        "missions": missions_summary,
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
    - Runs ``claude-fable-5-2`` (or configured ``STRATEGIST_MODEL``) asynchronously on a
      15-60 s cadence or immediately on ``crash`` / ``rfp`` / ``assay`` triggers against
      distilled local SQLite telemetry.
    - Never blocks the deterministic 1 s control loop (uses background ``asyncio.Task``
      and non-blocking ``poll_latest_directive()``), with a 1-slot priority trigger queue.
    - Enforces Fable 5.2 immutable prefix per session via ``FableSessionState``, using
      long-context ``context_management`` + compaction when enabled (or rotating sessions
      every <= 3 cycles when compaction is disabled).
    - Grades every proposed action batch and VM patch through stateless ``OutcomeGrader``
      (via ``grade_and_revise_async``) and optional ``DurableProxyClient.check_commitments``
      before marking verified.
    - Defaults to disabled unless both ``ANTHROPIC_API_KEY`` and ``FABLE_ENABLED=true``
      are configured (or offline mock ``transport`` / ``planner_fn`` is injected).
    """

    def __init__(
        self,
        *,
        model_id: Optional[str] = None,
        fallback_model_id: Optional[str] = None,
        worker_model_id: str = FABLE_52_MODEL,
        api_key: Optional[str] = None,
        base_url: str = "https://api.anthropic.com",
        interval_s: float = DEFAULT_STRATEGIST_INTERVAL_S,
        timeout_s: float = 45.0,
        max_session_cost_usd: float = 25.0,
        max_continuation_cycles: int = 3,
        max_tokens: Optional[int] = None,
        system_prompt: str = FABLE_52_SYSTEM_PROMPT,
        tools: Optional[Sequence[Mapping[str, Any]]] = None,
        thinking_display: Optional[ThinkingDisplayMode] = None,
        speed: Optional[FableSpeedMode] = None,
        compaction_enabled: Optional[bool] = None,
        advisor_tool_enabled: Optional[bool] = None,
        advisor_tool_model: str = FABLE_52_MODEL,
        fast_advisor_provider: Optional[FastAdvisorProvider] = None,
        fast_transport: Optional[httpx.AsyncBaseTransport] = None,
        auto_failover: bool = True,
        max_grade_revisions: int = 2,
        circuit_cooldown_s: float = DEFAULT_CIRCUIT_COOLDOWN_S,
        event_cooldowns_s: Optional[Mapping[str, float]] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        planner_fn: Optional[Callable[[Dict[str, Any], FableEffort], Awaitable[Dict[str, Any]]]] = None,
        grader: Optional[OutcomeGrader] = None,
        durable_client: Optional[DurableProxyClient] = None,
        archive: Optional[VerifiedArchiveProtocol] = None,
        workflow_runner: Optional[DynamicWorkflowRunner] = None,
        enabled: Optional[bool] = None,
        match_id: str = "spacerace-live",
    ) -> None:
        self.model_id = str(model_id) if model_id is not None else get_strategist_model()
        self.fallback_model_id = (
            str(fallback_model_id) if fallback_model_id is not None else get_strategist_fallback_model()
        )
        self.worker_model_id = str(worker_model_id)
        self.api_key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY", "")
        self.base_url = base_url.rstrip("/")
        self.interval_s = max(MIN_STRATEGIST_INTERVAL_S, min(MAX_STRATEGIST_INTERVAL_S, float(interval_s)))
        self.timeout_s = max(1.0, float(timeout_s))
        raw_max_tok = get_fable_max_tokens() if max_tokens is None else int(max_tokens)
        self.max_tokens = max(MIN_FABLE_MAX_TOKENS, min(MAX_FABLE_MAX_TOKENS, raw_max_tok))
        self.fallback_max_tokens = max(4096, self.max_tokens // 2)
        self.system_prompt = str(system_prompt)
        self.tools = tuple(copy.deepcopy(dict(t)) for t in (tools or ()))
        self.thinking_display: ThinkingDisplayMode = (
            thinking_display if thinking_display is not None else get_fable_thinking_display()
        )
        self.speed_mode: FableSpeedMode = speed if speed is not None else get_fable_speed()
        self.compaction_enabled: bool = (
            bool(compaction_enabled) if compaction_enabled is not None else is_fable_compaction_enabled()
        )
        self.advisor_tool_enabled: bool = (
            bool(advisor_tool_enabled) if advisor_tool_enabled is not None else is_fable_advisor_tool_enabled()
        )
        self.advisor_tool_model = str(advisor_tool_model)
        self.fast_advisor_provider: FastAdvisorProvider = (
            fast_advisor_provider if fast_advisor_provider is not None else get_fast_advisor_provider()
        )
        self.auto_failover = bool(auto_failover)
        self.max_grade_revisions = max(1, min(5, int(max_grade_revisions)))
        self.circuit_cooldown_s = max(1.0, float(circuit_cooldown_s))
        self._event_cooldowns_s: Dict[str, float] = dict(DEFAULT_EVENT_COOLDOWNS_S)
        if event_cooldowns_s:
            for k, v in event_cooldowns_s.items():
                self._event_cooldowns_s[str(k)] = max(0.0, float(v))
        self.transport = transport
        self.fast_transport = fast_transport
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

        eff_tools: List[Dict[str, Any]] = [copy.deepcopy(t) for t in self.tools]
        if self.advisor_tool_enabled and not any(t.get("type") == "advisor_20260301" for t in eff_tools):
            from anthropic.types.beta import BetaAdvisorTool20260301Param

            eff_tools.append(
                dict(
                    BetaAdvisorTool20260301Param(
                        type="advisor_20260301",
                        name="advisor",
                        model=self.advisor_tool_model,
                    )
                )
            )
        self._effective_tools: Tuple[Dict[str, Any], ...] = tuple(eff_tools)

        # Opt-in multi-provider fast-lane advisor (OFF by default when FAST_ADVISOR_PROVIDER=none)
        self.fast_advisor: Optional[Any] = None
        eff_fast_transport = self.fast_transport if self.fast_transport is not None else self.transport
        if self.fast_advisor_provider == "jev":
            self.fast_advisor = TypeSafeJevClient(
                transport=eff_fast_transport,
                reversible_min_prob=0.65,
            )
        elif self.fast_advisor_provider == "foundry":
            self.fast_advisor = FoundryDecisionClient(transport=eff_fast_transport)
        elif self.fast_advisor_provider == "haiku":
            self.fast_advisor = Claude5Client(
                model_id=HAIKU_55_MODEL,
                base_url=self.base_url,
                api_key=self.api_key,
                mode="choice",
                transport=eff_fast_transport,
                thinking={"type": "disabled"},
            )

        self._session: Optional[FableSessionState] = None
        self._sdk_client: Optional[anthropic.AsyncAnthropic] = None
        self._sdk_loop: Optional[asyncio.AbstractEventLoop] = None
        self._active_task: Optional[asyncio.Task[StrategicDirective]] = None
        self._pending_trigger: Optional[Dict[str, Any]] = None
        self._completed: List[StrategicDirective] = []
        self._latest_directive: Optional[StrategicDirective] = None
        self._last_trigger_ts: float = 0.0
        self._last_trigger_ts_by_kind: Dict[str, float] = {}
        self._last_rfp_ids: Optional[frozenset[str]] = None
        self._last_now_s: Optional[float] = None
        self._run_seq: int = 0
        self._consecutive_failures: int = 0
        self._consecutive_api_errors: int = 0
        self._consecutive_5xx_errors: int = 0
        self._circuit_open_until_ts: float = 0.0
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
        self._pending_trigger = None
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
        if self.fast_advisor is not None and hasattr(self.fast_advisor, "aclose"):
            await self.fast_advisor.aclose()
        if self.durable_client is not None:
            await self.durable_client.aclose()

    def inject_runtime_instruction(self, instruction: str) -> None:
        """Safely inject a new mid-session instruction into the newest user turn without mutating prefix."""
        if self._session is None:
            self._session = FableSessionState(
                session_id=f"fable-sess-{self._run_seq + 1}",
                system_prompt=self.system_prompt,
                tools=self._effective_tools,
                model_id=self.model_id,
                thinking_display=self.thinking_display,
            )
        self._session.inject_instruction(instruction)

    def _effective_speed_for_trigger(self, trigger_kind: TriggerKind) -> FableSpeedMode:
        if self.speed_mode == "fast" and trigger_kind in ("crash", "rfp"):
            return "fast"
        return "standard"

    def _extract_rfp_ids(self, event_payload: Optional[Mapping[str, Any]]) -> Optional[frozenset[str]]:
        if not isinstance(event_payload, Mapping):
            return None
        raw = event_payload.get("rfp_ids")
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            ids = frozenset(str(x) for x in raw if x is not None and str(x))
            return ids if ids else None
        if event_payload.get("rfp_id"):
            return frozenset({str(event_payload["rfp_id"])})
        return None

    def _check_cooldown_only(
        self,
        *,
        now_s: Optional[float],
        event_kind: TriggerKind,
        event_payload: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[bool, str]:
        now = time.monotonic() if now_s is None else float(now_s)
        if event_kind == "periodic":
            last_ts = self._last_trigger_ts_by_kind.get("periodic")
            if last_ts is not None and (now - last_ts) < self.interval_s:
                return False, "cooldown"
            return True, "periodic_interval"

        if event_kind == "rfp":
            rfp_ids = self._extract_rfp_ids(event_payload)
            if rfp_ids is not None and rfp_ids != self._last_rfp_ids:
                return True, f"event_trigger:{event_kind}"

        cd = self._event_cooldowns_s.get(event_kind, 0.0)
        last_ts = self._last_trigger_ts_by_kind.get(event_kind)
        if last_ts is not None and cd > 0.0 and (now - last_ts) < cd:
            return False, "cooldown"
        return True, f"event_trigger:{event_kind}"

    def _record_api_outcome(
        self,
        error_code: Optional[str],
        *,
        now_s: Optional[float] = None,
    ) -> None:
        if error_code is None:
            self._consecutive_api_errors = 0
            self._consecutive_5xx_errors = 0
            self._circuit_open_until_ts = 0.0
            return

        if error_code in ("http_400", "http_401"):
            self.kill_switch.tripped = True
            self.kill_switch.trip_reason = f"fatal_api_error:{error_code}"

        is_5xx = error_code in ("http_500", "http_529") or (
            error_code.startswith("http_5") and len(error_code) == 8 and error_code[5:].isdigit()
        )
        if is_5xx:
            self._consecutive_5xx_errors += 1
            if self._consecutive_5xx_errors >= 3 and not self.kill_switch.tripped:
                self.kill_switch.tripped = True
                self.kill_switch.trip_reason = f"consecutive_server_errors:{error_code}"
        else:
            self._consecutive_5xx_errors = 0

        is_api_err = (
            error_code in ("http_400", "http_401", "http_403", "http_429", "timeout")
            or error_code.startswith("http_5")
            or error_code.startswith("transport_error")
        )
        if is_api_err:
            self._consecutive_api_errors += 1
            if self._consecutive_api_errors >= 3:
                base_now = self._last_now_s if self._last_now_s is not None else time.monotonic()
                now = float(now_s) if now_s is not None else base_now
                self._circuit_open_until_ts = now + self.circuit_cooldown_s

    def should_trigger(
        self,
        *,
        now_s: Optional[float] = None,
        event_kind: Optional[TriggerKind] = None,
        event_payload: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[bool, str]:
        """Check whether a new asynchronous Fable 5.2 run should be launched now."""
        if not self.is_enabled():
            return False, "fable_disabled"
        if self.kill_switch.tripped:
            return False, f"kill_switch:{self.kill_switch.trip_reason}"
        if self.cost_ledger.budget_exhausted:
            return False, "session_budget_exhausted"

        now = time.monotonic() if now_s is None else float(now_s)
        if self._circuit_open_until_ts > 0.0:
            if now < self._circuit_open_until_ts:
                return False, "circuit_open"
            self._circuit_open_until_ts = 0.0
            self._consecutive_api_errors = 0

        if self._active_task is not None and not self._active_task.done():
            return False, "in_flight"

        eff_kind: TriggerKind = event_kind or "periodic"
        return self._check_cooldown_only(
            now_s=now,
            event_kind=eff_kind,
            event_payload=event_payload,
        )

    def _build_context_management(self, thinking_cfg: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
        if not self.compaction_enabled:
            return None
        edits: List[Dict[str, Any]] = []
        if not isinstance(thinking_cfg, Mapping) or thinking_cfg.get("type") != "disabled":
            edits.append(
                {
                    "type": "clear_thinking_20251015",
                    "keep": {"type": "thinking_turns", "value": 2},
                }
            )
        edits.append({"type": "clear_tool_uses_20250919"})
        edits.append({"type": "compact_20260112"})
        return {"edits": edits}

    async def _call_messages_api(
        self,
        payload: Dict[str, Any],
        *,
        tier: Literal["orchestrator", "worker", "grader"] = "orchestrator",
        trigger_kind: TriggerKind = "periodic",
        speed: Optional[str] = None,
        record_errors: bool = True,
    ) -> Tuple[Dict[str, Any], float]:
        t0 = time.perf_counter()
        client = self._get_anthropic_client()
        eff_speed = speed or payload.get("speed")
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
        if eff_speed == "fast":
            create_kwargs["speed"] = "fast"

        ctx_mgmt = payload.get("context_management")
        if ctx_mgmt is None:
            ctx_mgmt = self._build_context_management(payload.get("thinking"))
        if ctx_mgmt is not None:
            create_kwargs["context_management"] = ctx_mgmt

        # Merge ALL active beta flags into a single betas=[...] kwarg; NEVER pass extra_headers["anthropic-beta"].
        active_betas: List[str] = []
        if isinstance(payload.get("thinking"), Mapping) and payload["thinking"].get("display") == "updates":
            active_betas.append("thinking-display-updates-2026-08-18")
        if isinstance(ctx_mgmt, Mapping):
            edits = ctx_mgmt.get("edits")
            if isinstance(edits, Sequence) and any(
                isinstance(e, Mapping) and e.get("type") == "compact_20260112" for e in edits
            ):
                if "compact-2026-01-12" not in active_betas:
                    active_betas.append("compact-2026-01-12")
            if "context-management-2025-06-27" not in active_betas:
                active_betas.append("context-management-2025-06-27")
        tools_list = payload.get("tools")
        has_advisor_tool = self.advisor_tool_enabled or (
            isinstance(tools_list, Sequence)
            and any(isinstance(t, Mapping) and t.get("type") == "advisor_20260301" for t in tools_list)
        )
        if has_advisor_tool and "advisor-tool-2026-03-01" not in active_betas:
            active_betas.append("advisor-tool-2026-03-01")
        if eff_speed == "fast" and "fast-mode-2026-02-01" not in active_betas:
            active_betas.append("fast-mode-2026-02-01")
        if active_betas:
            create_kwargs["betas"] = active_betas

        try:
            raw_resp = await client.beta.messages.with_raw_response.create(**create_kwargs)
            body = await raw_resp.json()
        except (anthropic.APITimeoutError, httpx.TimeoutException, httpx2.TimeoutException, asyncio.TimeoutError):
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.kill_switch.record(latency_ms=elapsed, deadline_ms=self.timeout_s * 1000.0, is_timeout_or_429=True)
            if record_errors:
                self._record_api_outcome("timeout")
            return {"ok": False, "error_code": "timeout"}, elapsed
        except anthropic.RateLimitError:
            elapsed = (time.perf_counter() - t0) * 1000.0
            self.kill_switch.record(latency_ms=elapsed, deadline_ms=self.timeout_s * 1000.0, is_timeout_or_429=True)
            if record_errors:
                self._record_api_outcome("http_429")
            return {"ok": False, "error_code": "http_429"}, elapsed
        except anthropic.APIStatusError as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            err_code = f"http_{exc.status_code}"
            self.kill_switch.record(
                latency_ms=elapsed,
                deadline_ms=self.timeout_s * 1000.0,
                is_timeout_or_429=(exc.status_code == 429),
            )
            if record_errors:
                self._record_api_outcome(err_code)
            return {"ok": False, "error_code": err_code}, elapsed
        except anthropic.APIConnectionError as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            cause = getattr(exc, "__cause__", None)
            if isinstance(cause, (httpx.TimeoutException, httpx2.TimeoutException, asyncio.TimeoutError)):
                self.kill_switch.record(latency_ms=elapsed, deadline_ms=self.timeout_s * 1000.0, is_timeout_or_429=True)
                if record_errors:
                    self._record_api_outcome("timeout")
                return {"ok": False, "error_code": "timeout"}, elapsed
            err_code = f"transport_error:{type(exc).__name__}"
            if record_errors:
                self._record_api_outcome(err_code)
            return {"ok": False, "error_code": err_code}, elapsed
        except Exception as exc:
            elapsed = (time.perf_counter() - t0) * 1000.0
            err_code = f"transport_error:{type(exc).__name__}"
            if record_errors:
                self._record_api_outcome(err_code)
            return {"ok": False, "error_code": err_code}, elapsed

        elapsed = (time.perf_counter() - t0) * 1000.0
        parsed = extract_fable_response(body)
        self.cost_ledger.record(
            tier,
            parsed["resolved_model_id"],
            input_tokens=parsed["input_tokens"],
            output_tokens=parsed["output_tokens"],
            cache_read_input_tokens=parsed["cache_read_input_tokens"],
            cache_creation_input_tokens=parsed["cache_creation_input_tokens"],
            speed=eff_speed,
        )
        self.kill_switch.record(
            latency_ms=elapsed,
            deadline_ms=self.timeout_s * 1000.0,
            is_timeout_or_429=False,
            model_correct=parsed["ok"],
        )
        if record_errors and parsed["ok"]:
            self._record_api_outcome(None)
        return parsed, elapsed

    async def triage_fast_choice(
        self,
        obs: Observation,
        *,
        timeout_ms: int = 800,
    ) -> Optional[Dict[str, Any]]:
        """Invoke opt-in FAST_ADVISOR_PROVIDER (jev/foundry/haiku) for rapid discrete System-1 triage."""
        if self.fast_advisor is None:
            return None
        res = await self.fast_advisor.advise(obs, timeout_ms)
        if res.input_tokens or res.output_tokens or res.ok:
            self.cost_ledger.record(
                "worker",
                res.resolved_model_id or getattr(self.fast_advisor, "model_id", HAIKU_55_MODEL),
                input_tokens=int(res.input_tokens or 0),
                output_tokens=int(res.output_tokens or 0),
                cache_read_input_tokens=int(res.cached_input_tokens or 0),
            )
        return res.to_dict()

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
        if self._session is None or (not self.compaction_enabled and ctx["reset"]):
            self._session = FableSessionState(
                session_id=f"fable-s{ctx['reset_count']}-{self._run_seq + 1}",
                system_prompt=self.system_prompt,
                tools=self._effective_tools,
                model_id=self.model_id,
                thinking_display=self.thinking_display,
            )
        return self._session, list(ctx.get("top_k_context", []))

    def _build_fallback_payload(
        self,
        *,
        user_turn_data: Mapping[str, Any],
        system_blocks: Sequence[Mapping[str, Any]],
        tools_list: Sequence[Mapping[str, Any]],
        max_tokens: Optional[int] = None,
    ) -> Dict[str, Any]:
        fb_tools = list(tools_list) if tools_list else None
        fb_thinking = _select_thinking_for_model(
            self.fallback_model_id,
            has_tools=bool(fb_tools),
            thinking_display=self.thinking_display,
        )
        return build_claude5_payload(
            model=self.fallback_model_id,
            messages=[{"role": "user", "content": json.dumps(user_turn_data, sort_keys=True)}],
            max_tokens=max_tokens if max_tokens is not None else self.fallback_max_tokens,
            output_schema=STRATEGIC_DIRECTIVE_SCHEMA,
            effort="medium",
            thinking=fb_thinking,
            system=list(system_blocks),
            tools=fb_tools,
            cache_control={"type": "ephemeral"},
        )

    async def _invoke_planner_turn(
        self,
        *,
        session: FableSessionState,
        user_turn_data: Dict[str, Any],
        effort: FableEffort,
        trigger_kind: TriggerKind,
        now_s: Optional[float],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str], str, List[str], Optional[str], float]:
        """Run one planner/LLM turn (with max_tokens retry and 429/5xx/timeout/refusal failover)."""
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
            return parsed_json, error_code, resolved_model, progress_updates, refusal_category, provider_ms

        eff_speed = self._effective_speed_for_trigger(trigger_kind)
        payload = session.build_payload(
            effort=effort,
            max_tokens=self.max_tokens,
            output_schema=STRATEGIC_DIRECTIVE_SCHEMA,
            cache_control={"type": "ephemeral"},
            speed="fast" if eff_speed == "fast" else None,
        )
        resp, provider_ms = await self._call_messages_api(
            payload,
            tier="orchestrator",
            trigger_kind=trigger_kind,
            speed=eff_speed,
            record_errors=False,
        )
        resolved_model = str(resp.get("resolved_model_id", self.model_id))
        progress_updates = list(resp.get("progress_updates", []))

        # Handle max_tokens truncation: roll back unanswered turn, record error_code, and retry once
        if resp.get("stop_reason") == "max_tokens" or resp.get("error_code") == "max_tokens_truncated":
            session.rollback_unanswered_user_turn()
            error_code = "max_tokens_truncated"
            if not self.cost_ledger.budget_exhausted:
                if self.max_tokens < 16384:
                    retry_budget = min(16384, max(4096, self.max_tokens * 2))
                    session.append_user_turn(user_turn_data)
                    retry_payload = session.build_payload(
                        effort=effort,
                        max_tokens=retry_budget,
                        output_schema=STRATEGIC_DIRECTIVE_SCHEMA,
                        cache_control={"type": "ephemeral"},
                        speed="fast" if eff_speed == "fast" else None,
                    )
                    retry_resp, retry_ms = await self._call_messages_api(
                        retry_payload,
                        tier="orchestrator",
                        trigger_kind=trigger_kind,
                        speed=eff_speed,
                        record_errors=False,
                    )
                    provider_ms += retry_ms
                    if retry_resp.get("ok") and retry_resp.get("text"):
                        resp = retry_resp
                        resolved_model = str(retry_resp.get("resolved_model_id", self.model_id))
                        progress_updates = list(retry_resp.get("progress_updates", []))
                        error_code = None
                    else:
                        session.rollback_unanswered_user_turn()
                        if retry_resp.get("stop_reason") == "max_tokens":
                            error_code = "max_tokens_truncated"
                        else:
                            error_code = str(retry_resp.get("error_code") or "max_tokens_truncated")
                elif self.auto_failover and self.fallback_model_id and self.fallback_model_id != self.model_id:
                    self._session = None
                    fb_payload = self._build_fallback_payload(
                        user_turn_data=user_turn_data,
                        system_blocks=session.system_blocks,
                        tools_list=session.tools_list,
                        max_tokens=max(4096, self.fallback_max_tokens),
                    )
                    fb_resp, fb_ms = await self._call_messages_api(
                        fb_payload,
                        tier="worker",
                        trigger_kind=trigger_kind,
                        speed="standard",
                        record_errors=False,
                    )
                    provider_ms += fb_ms
                    if fb_resp.get("ok") and fb_resp.get("text"):
                        resp = fb_resp
                        resolved_model = str(fb_resp.get("resolved_model_id", self.fallback_model_id))
                        progress_updates = list(fb_resp.get("progress_updates", []))
                        error_code = None

        # Handle refusal / 429 / 5xx / timeout failover to fallback_model_id (STRATEGIST_FALLBACK_MODEL)
        raw_err = str(resp.get("error_code") or "")
        is_failover_err = (
            raw_err in ("refusal", "http_429", "timeout")
            or raw_err.startswith("http_5")
        )
        if error_code is None and is_failover_err:
            if raw_err == "refusal":
                self._refusal_count += 1
                refusal_category = resp.get("refusal_category")
            if (
                self.auto_failover
                and self.fallback_model_id
                and self.fallback_model_id != self.model_id
                and not self.cost_ledger.budget_exhausted
            ):
                session.rollback_unanswered_user_turn()
                self._session = None
                fb_payload = self._build_fallback_payload(
                    user_turn_data=user_turn_data,
                    system_blocks=session.system_blocks,
                    tools_list=session.tools_list,
                )
                fb_resp, fb_ms = await self._call_messages_api(
                    fb_payload,
                    tier="worker",
                    trigger_kind=trigger_kind,
                    speed="standard",
                    record_errors=False,
                )
                provider_ms += fb_ms
                if fb_resp.get("ok") and fb_resp.get("text"):
                    resp = fb_resp
                    resolved_model = str(fb_resp.get("resolved_model_id", self.fallback_model_id))
                    if fb_resp.get("progress_updates"):
                        progress_updates = list(fb_resp.get("progress_updates", []))
                else:
                    if raw_err == "refusal":
                        error_code = f"refusal:{refusal_category}"
                    else:
                        error_code = str(fb_resp.get("error_code") or raw_err or "provider_error")

        if error_code is None:
            if not resp.get("ok") or not resp.get("text"):
                session.rollback_unanswered_user_turn()
                error_code = str(resp.get("error_code") or "provider_error")
            else:
                self._record_api_outcome(None, now_s=now_s)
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

        if error_code is not None:
            api_err_code = resp.get("error_code") if error_code.startswith("refusal:") else error_code
            self._record_api_outcome(api_err_code, now_s=now_s)

        return parsed_json, error_code, resolved_model, progress_updates, refusal_category, provider_ms

    async def _grade_vm_patch(self, patch: Mapping[str, Any]) -> GradeVerdict:
        p_mode: Literal["flight", "site"] = "site" if patch.get("mode") == "site" else "flight"
        source = str(patch.get("source", ""))
        if p_mode == "site":
            return await self.grader.grade_vm_script_async(
                source,
                mode="site",
                scenario_cfg=DEFAULT_SITE_SCENARIOS_7,
                seeds=(0,),
            )
        raw_phase = str(patch.get("phase") or "").strip().lower()
        if raw_phase == "all":
            return await self.grader.grade_flight_phases_async(
                source,
                phases=ALL_FLIGHT_PHASES_5,
                seeds=(0,),
            )
        eff_phase = raw_phase if raw_phase in ALL_FLIGHT_PHASES_5 else "ascent"
        return await self.grader.grade_vm_script_async(
            source,
            mode="flight",
            phase=eff_phase,
            seeds=(0,),
        )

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
        eff_now = time.monotonic() if now_s is None else float(now_s)
        self._last_now_s = float(now_s) if now_s is not None else None
        self._last_trigger_ts = eff_now
        self._last_trigger_ts_by_kind[trigger_kind] = eff_now
        if trigger_kind == "rfp":
            rfp_ids = self._extract_rfp_ids(event_payload)
            if rfp_ids is not None:
                self._last_rfp_ids = rfp_ids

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

        fast_hint: Optional[Dict[str, Any]] = None
        if self.fast_advisor is not None:
            raw_opts = None
            if isinstance(event_payload, Mapping) and isinstance(event_payload.get("legal_options"), Sequence):
                raw_opts = event_payload.get("legal_options")
            elif isinstance(digest.get("legal_options"), Sequence):
                raw_opts = digest.get("legal_options")
            if raw_opts and not isinstance(raw_opts, (str, bytes)):
                try:
                    triage_obs = Observation(
                        fixture_id=self.match_id,
                        revision=tick,
                        remaining_time_s=30.0,
                        phase=trigger_kind,
                        state=dict(digest),
                        legal_options=[str(o) for o in raw_opts],
                        deadline_ms=800,
                    )
                    fast_hint = await self.triage_fast_choice(triage_obs, timeout_ms=800)
                except Exception:
                    fast_hint = None

        session, top_k_ctx = self._ensure_session()
        extra_turn_instructions: Optional[List[str]] = None
        if fast_hint is not None and fast_hint.get("ok"):
            extra_turn_instructions = [
                f"Fast-lane advisor hint ({fast_hint.get('source')}): choice={fast_hint.get('choice')} conf={fast_hint.get('confidence')}"
            ]
        user_turn_data = build_fable_user_turn(
            digest,
            trigger_kind=trigger_kind,
            objective=self._objective_for_trigger(trigger_kind),
            verified_top_k=top_k_ctx,
            additional_instructions=extra_turn_instructions,
        )
        session.append_user_turn(user_turn_data)

        # Plan Big: invoke custom planner_fn or Claude Fable 5.2 via Beta Messages API
        parsed_json, error_code, resolved_model, progress_updates, refusal_category, provider_ms = (
            await self._invoke_planner_turn(
                session=session,
                user_turn_data=user_turn_data,
                effort=effort,
                trigger_kind=trigger_kind,
                now_s=now_s,
            )
        )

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

        # Normalize recommended_actions (supporting both strict {kind, params_json} and legacy direct dicts)
        try:
            rec_actions = _normalize_recommended_actions(parsed_json.get("recommended_actions", []))
        except ValueError:
            self._consecutive_failures += 1
            directive = StrategicDirective(
                directive_id=directive_id,
                trigger_kind=trigger_kind,
                tick=tick,
                effort=effort,
                model_id=resolved_model,
                summary="Strategic cycle rejected (out_of_schema: invalid recommended_actions envelope).",
                handoff_recap="No unsafe actions emitted; fast deterministic loop continues.",
                verified=False,
                progress_updates=tuple(progress_updates),
                refusal_category=refusal_category,
                error_code="out_of_schema",
                provider_ms=provider_ms,
            )
            self._latest_directive = directive
            self._completed.append(directive)
            return directive

        vm_patches = [dict(p) for p in parsed_json.get("vm_patches", []) if isinstance(p, Mapping)]
        priority_missions = [str(m) for m in parsed_json.get("priority_missions", [])]
        summary = str(parsed_json.get("summary", "Strategic review completed."))
        handoff = str(parsed_json.get("handoff_recap", summary))

        # Stateless OutcomeGrader verification via bounded grade_and_revise_async loop
        grade_verdict: Optional[GradeVerdict] = None
        verified = True

        async def _grade_candidate(cand_state: Dict[str, Any]) -> GradeVerdict:
            c_actions: List[Dict[str, Any]] = cand_state["actions"]
            c_patches: List[Dict[str, Any]] = cand_state["patches"]
            combined_criteria: List[CriterionVerdict] = []
            last_v: Optional[GradeVerdict] = None
            if c_actions:
                av = await self.grader.grade_action_batch_async(c_actions, state_snapshot=digest)
                combined_criteria.extend(av.criteria_results)
                last_v = av
            for patch in c_patches:
                pv = await self._grade_vm_patch(patch)
                combined_criteria.extend(pv.criteria_results)
                if last_v is None or not pv.passed:
                    last_v = pv
            if last_v is None:
                return GradeVerdict(
                    status="satisfied",
                    passed=True,
                    rubric_name="empty_directive",
                    scoreboard="Criteria 0/0 passed.",
                    criteria_results=(),
                    feedback="Criteria 0/0 passed.",
                )
            all_passed = all(c.met for c in combined_criteria if c.critical)
            sb, fb = _format_rubric_feedback(combined_criteria)
            return GradeVerdict(
                status="satisfied" if all_passed else "needs_revision",
                passed=all_passed,
                rubric_name=last_v.rubric_name,
                scoreboard=sb,
                criteria_results=tuple(combined_criteria),
                feedback=fb,
                metrics=dict(last_v.metrics),
            )

        async def _revise_candidate(
            cand_state: Dict[str, Any],
            verdict: GradeVerdict,
            iteration: int,
        ) -> Dict[str, Any]:
            nonlocal provider_ms, resolved_model, summary, handoff, priority_missions
            if self.cost_ledger.budget_exhausted:
                return cand_state
            rev_session = self._session if self._session is not None else session
            rev_turn = build_fable_user_turn(
                digest,
                trigger_kind=trigger_kind,
                objective=self._objective_for_trigger(trigger_kind),
                verified_top_k=top_k_ctx,
                additional_instructions=[
                    f"OutcomeGrader rejected revision {iteration + 1}: {verdict.feedback}",
                    "Fix every failed criterion and return a strictly valid JSON directive.",
                ],
            )
            rev_session.append_user_turn(rev_turn)
            rev_parsed, rev_err, rev_model, rev_prog, _, rev_ms = await self._invoke_planner_turn(
                session=rev_session,
                user_turn_data=rev_turn,
                effort=effort,
                trigger_kind=trigger_kind,
                now_s=now_s,
            )
            provider_ms += rev_ms
            if rev_prog:
                progress_updates.extend(rev_prog)
            if rev_err is not None or rev_parsed is None:
                return cand_state
            try:
                new_actions = _normalize_recommended_actions(rev_parsed.get("recommended_actions", []))
            except ValueError:
                return cand_state
            new_patches = [dict(p) for p in rev_parsed.get("vm_patches", []) if isinstance(p, Mapping)]
            resolved_model = rev_model
            summary = str(rev_parsed.get("summary", summary))
            handoff = str(rev_parsed.get("handoff_recap", handoff))
            if "priority_missions" in rev_parsed:
                priority_missions = [str(m) for m in rev_parsed.get("priority_missions", [])]
            return {"actions": new_actions, "patches": new_patches}

        if rec_actions or vm_patches:
            loop_res = await self.grader.grade_and_revise_async(
                {"actions": rec_actions, "patches": vm_patches},
                grade_fn=_grade_candidate,
                revise_fn=_revise_candidate,
                max_iterations=self.max_grade_revisions,
            )
            rec_actions = loop_res.artifact["actions"]
            vm_patches = loop_res.artifact["patches"]
            grade_verdict = loop_res.final_verdict
            verified = loop_res.satisfied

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
            if durable_check.get("error_code") != "durable_api_disabled" and not bool(durable_check.get("ok", False)):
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

    def _drain_pending_trigger(self) -> Optional[asyncio.Task[StrategicDirective]]:
        if self._pending_trigger is None:
            return None
        if self._active_task is not None and not self._active_task.done():
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return None
        pending = self._pending_trigger
        self._pending_trigger = None
        return self.submit_async(
            pending["store"],
            trigger_kind=pending["trigger_kind"],
            event_payload=pending["event_payload"],
            complexity=pending["complexity"],
            now_s=pending["now_s"],
        )

    def _on_active_task_done(self, _task: asyncio.Task[StrategicDirective]) -> None:
        self._drain_pending_trigger()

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
        if self._active_task is not None and self._active_task.done() and self._pending_trigger is not None:
            self._drain_pending_trigger()

        ok, reason = self.should_trigger(
            now_s=now_s,
            event_kind=trigger_kind,
            event_payload=event_payload,
        )
        if not ok:
            if reason == "in_flight" and trigger_kind in ("crash", "rfp", "assay", "manual"):
                cd_ok, _ = self._check_cooldown_only(
                    now_s=now_s,
                    event_kind=trigger_kind,
                    event_payload=event_payload,
                )
                if cd_ok:
                    prio = TRIGGER_PRIORITY.get(trigger_kind, 0)
                    queued_prio = int(self._pending_trigger["priority"]) if self._pending_trigger is not None else -1
                    if prio >= queued_prio:
                        self._pending_trigger = {
                            "store": store,
                            "trigger_kind": trigger_kind,
                            "event_payload": copy.deepcopy(dict(event_payload)) if event_payload is not None else None,
                            "complexity": complexity,
                            "now_s": now_s,
                            "priority": prio,
                        }
            return None

        eff_now = time.monotonic() if now_s is None else float(now_s)
        self._last_trigger_ts = eff_now
        self._last_trigger_ts_by_kind[trigger_kind] = eff_now
        if trigger_kind == "rfp":
            rfp_ids = self._extract_rfp_ids(event_payload)
            if rfp_ids is not None:
                self._last_rfp_ids = rfp_ids

        task = asyncio.create_task(
            self.run_once(
                store,
                trigger_kind=trigger_kind,
                event_payload=event_payload,
                complexity=complexity,
                now_s=now_s,
            )
        )
        self._active_task = task
        task.add_done_callback(self._on_active_task_done)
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
        self._drain_pending_trigger()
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
            "fast_advisor_provider": self.fast_advisor_provider,
            "speed_mode": self.speed_mode,
            "max_tokens": self.max_tokens,
            "compaction_enabled": self.compaction_enabled,
            "advisor_tool_enabled": self.advisor_tool_enabled,
            "interval_s": self.interval_s,
            "in_flight": bool(self._active_task is not None and not self._active_task.done()),
            "pending_trigger": self._pending_trigger["trigger_kind"] if self._pending_trigger else None,
            "runs_total": self._run_seq,
            "consecutive_failures": self._consecutive_failures,
            "consecutive_api_errors": self._consecutive_api_errors,
            "circuit_open": bool(self._circuit_open_until_ts > (self._last_now_s if self._last_now_s is not None else time.monotonic())),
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
    "ALL_FLIGHT_PHASES_5",
    "DEFAULT_ACTION_BATCH_RUBRIC",
    "DEFAULT_CIRCUIT_COOLDOWN_S",
    "DEFAULT_EVENT_COOLDOWNS_S",
    "DEFAULT_FABLE_MAX_TOKENS",
    "DEFAULT_FLIGHT_VM_RUBRIC",
    "DEFAULT_MAX_TASKS_PER_RUN",
    "DEFAULT_SITE_SCENARIOS_7",
    "DEFAULT_SITE_VM_RUBRIC",
    "DEFAULT_STRATEGIST_INTERVAL_S",
    "DEFAULT_WORKFLOW_CONCURRENCY",
    "FABLE_52_MODEL",
    "FABLE_52_SYSTEM_PROMPT",
    "FABLE_EFFORT_LEVELS",
    "FOUNDRY_DECISION_MODEL",
    "HAIKU_55_MODEL",
    "JEV_MODEL",
    "MAX_FABLE_MAX_TOKENS",
    "MAX_STRATEGIST_INTERVAL_S",
    "MAX_WORKFLOW_CONCURRENCY",
    "MIN_FABLE_MAX_TOKENS",
    "MIN_STRATEGIST_INTERVAL_S",
    "MODEL_PRICING_PER_MTOK",
    "SONNET_55_MODEL",
    "STRATEGIC_DIRECTIVE_SCHEMA",
    "TRIGGER_PRIORITY",
    "CriterionVerdict",
    "DynamicWorkflowRunner",
    "FableEffort",
    "FablePrefixMutationError",
    "FableSessionState",
    "FableSpeedMode",
    "FableStrategist",
    "FastAdvisorProvider",
    "GradeVerdict",
    "OutcomeGrader",
    "OutcomeLoopResult",
    "OutcomeRubric",
    "RubricCriterion",
    "StrategicDirective",
    "StrategistCostLedger",
    "ThinkingDisplayMode",
    "TierUsage",
    "TriggerKind",
    "WorkflowItemResult",
    "WorkflowProgressEvent",
    "WorkflowRunResult",
    "_normalize_recommended_actions",
    "build_fable_system_prompt",
    "build_fable_user_turn",
    "calibrate_effort",
    "distill_store_telemetry",
    "estimate_token_cost_usd",
    "extract_fable_response",
    "get_fable_max_tokens",
    "get_fable_speed",
    "get_fable_thinking_display",
    "get_fast_advisor_provider",
    "get_strategist_fallback_model",
    "get_strategist_model",
    "is_fable_advisor_tool_enabled",
    "is_fable_compaction_enabled",
    "is_fable_enabled",
]
