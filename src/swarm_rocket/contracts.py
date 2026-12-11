"""Canonical contracts, SI unit conversions, enums, and action taxonomy for Swarm-rocket."""

from __future__ import annotations

import dataclasses
import enum
import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

# ---------------------------------------------------------------------------
# SI Unit Constants
# ---------------------------------------------------------------------------
ALTITUDE_KM_TO_M: float = 1000.0
ENERGY_KWH_TO_KJ: float = 3600.0
ENERGY_MJ_TO_KJ: float = 1000.0
ENERGY_J_TO_KJ: float = 0.001
MASS_T_TO_KG: float = 1000.0


class ContractError(ValueError):
    """Raised when contract invariants, SI units, or physical quantities are invalid."""


def _validate_non_negative_finite(value: float, name: str = "value") -> float:
    if isinstance(value, bool):
        raise ContractError(f"Boolean is not a valid physical {name}: {value!r}")
    v = float(value)
    if v != v or v in (float("inf"), float("-inf")):
        raise ContractError(f"Non-finite physical {name}: {value!r}")
    if v < 0.0:
        raise ContractError(f"Negative physical {name} not allowed: {value!r}")
    return v


def to_kj(value: float, unit: str) -> float:
    """Convert energy quantity in {kJ, J, MJ, kWh} to canonical kJ."""
    v = _validate_non_negative_finite(value, "energy")
    u = unit.strip()
    if u in ("kJ", "kj"):
        return v
    if u in ("J", "j"):
        return v * ENERGY_J_TO_KJ
    if u in ("MJ", "mj"):
        return v * ENERGY_MJ_TO_KJ
    if u in ("kWh", "kwh", "KWH"):
        return v * ENERGY_KWH_TO_KJ
    raise ContractError(f"Unknown energy unit: {unit!r}")


def to_m(value: float, unit: str) -> float:
    """Convert length/altitude quantity in {m, km, mm, cm} to canonical meters."""
    v = _validate_non_negative_finite(value, "length")
    u = unit.strip()
    if u == "m":
        return v
    if u == "km":
        return v * ALTITUDE_KM_TO_M
    if u == "cm":
        return v * 0.01
    if u == "mm":
        return v * 0.001
    raise ContractError(f"Unknown length unit: {unit!r}")


def to_kg(value: float, unit: str) -> float:
    """Convert mass/fuel quantity in {kg, g, t, ton, tonne} to canonical kg."""
    v = _validate_non_negative_finite(value, "mass")
    u = unit.strip()
    if u == "kg":
        return v
    if u == "g":
        return v * 0.001
    if u in ("t", "ton", "tonne", "metric_ton"):
        return v * MASS_T_TO_KG
    raise ContractError(f"Unknown mass unit: {unit!r}")


# ---------------------------------------------------------------------------
# Deterministic Action ID
# ---------------------------------------------------------------------------
def make_action_id(
    match_id: str,
    base_rev: int,
    origin: str,
    asset_id: str,
    action_type: str,
    attempt: int = 0,
) -> str:
    """Deterministic SHA-256 prefixed action_id ('act-' + 16 hex chars)."""
    att = int(attempt)
    if att < 0:
        raise ContractError(f"attempt must be >= 0, got {attempt!r}")
    raw = f"{match_id}:{base_rev}:{origin}:{asset_id}:{action_type}"
    if att > 0:
        raw = f"{raw}:att{att}"
    return "act-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Enums & 5-State Action Taxonomy
# ---------------------------------------------------------------------------
class AssetAvailability(str, enum.Enum):
    IDLE = "IDLE"
    BUSY = "BUSY"
    COOLDOWN = "COOLDOWN"
    LOCKED = "LOCKED"
    FAULTED = "FAULTED"
    DAMAGED = "DAMAGED"
    OFFLINE = "OFFLINE"
    UNKNOWN = "UNKNOWN"


class AckStatus(str, enum.Enum):
    FEASIBLE = "FEASIBLE"
    LOCAL_REJECT_STALE = "LOCAL_REJECT_STALE"
    LOCAL_REJECT_INVALID = "LOCAL_REJECT_INVALID"
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED_STALE = "REJECTED_STALE"
    REJECTED_CONFLICT = "REJECTED_CONFLICT"
    REJECTED_INVALID = "REJECTED_INVALID"
    EXPIRED = "EXPIRED"
    UNCERTAIN_TRANSPORT = "UNCERTAIN_TRANSPORT"
    RECONCILED_APPLIED = "RECONCILED_APPLIED"
    COMMITTED = "COMMITTED"
    RECONCILED_NOT_APPLIED = "RECONCILED_NOT_APPLIED"
    AMBIGUOUS_HALT = "AMBIGUOUS_HALT"


class ActionLifecycle(str, enum.Enum):
    FEASIBLE = "FEASIBLE"
    ACCEPTED = "ACCEPTED"
    RECONCILED_APPLIED = "RECONCILED_APPLIED"
    REJECTED = "REJECTED"
    UNCERTAIN = "UNCERTAIN"


_STATUS_TO_LIFECYCLE: Dict[str, ActionLifecycle] = {
    AckStatus.FEASIBLE.value: ActionLifecycle.FEASIBLE,
    AckStatus.ACCEPTED.value: ActionLifecycle.ACCEPTED,
    AckStatus.RECONCILED_APPLIED.value: ActionLifecycle.RECONCILED_APPLIED,
    AckStatus.COMMITTED.value: ActionLifecycle.RECONCILED_APPLIED,
    AckStatus.LOCAL_REJECT_STALE.value: ActionLifecycle.REJECTED,
    AckStatus.LOCAL_REJECT_INVALID.value: ActionLifecycle.REJECTED,
    AckStatus.REJECTED_STALE.value: ActionLifecycle.REJECTED,
    AckStatus.REJECTED_CONFLICT.value: ActionLifecycle.REJECTED,
    AckStatus.REJECTED_INVALID.value: ActionLifecycle.REJECTED,
    AckStatus.EXPIRED.value: ActionLifecycle.REJECTED,
    AckStatus.RECONCILED_NOT_APPLIED.value: ActionLifecycle.REJECTED,
    AckStatus.PENDING.value: ActionLifecycle.UNCERTAIN,
    AckStatus.UNCERTAIN_TRANSPORT.value: ActionLifecycle.UNCERTAIN,
    AckStatus.AMBIGUOUS_HALT.value: ActionLifecycle.UNCERTAIN,
}


def classify_ack_status(status: str | AckStatus) -> ActionLifecycle:
    """Map an AckStatus string/enum into one of the 5 canonical ActionLifecycle classes."""
    key = status.value if isinstance(status, AckStatus) else str(status)
    if key not in _STATUS_TO_LIFECYCLE:
        raise ContractError(f"Unknown AckStatus: {status!r}")
    return _STATUS_TO_LIFECYCLE[key]


# ---------------------------------------------------------------------------
# Action Sets & Status Normalization
# ---------------------------------------------------------------------------
SAFETY_GATED_ACTIONS: frozenset[str] = frozenset(
    {
        "FABRICATE_PART",
        "LAUNCH_STAGE",
        "IGNITE_STAGE",
        "BURN_ESCAPE",
        "EXPAND_SOLAR",
        "PRODUCE_MAIN",
        "PRODUCE_AUX",
        "FAST_LAUNCH",
        "ECO_LAUNCH",
        "DIRECT_ESCAPE",
        "SAFE_RETURN_BURN",
        "DEPLOY_SEED",
        "fabricate_part",
        "launch",
        "ignite_stage",
        "burn_escape",
        "expand_solar",
        "reenter_and_land",
    }
)

REPAIR_ACTIONS: frozenset[str] = frozenset(
    {
        "REPAIR_ASSET",
        "INSPECT_AND_CONDITION",
        "REPAIR_MAIN",
        "REPAIR_MAIN_2",
        "REPAIR_THRUSTER",
        "REPAIR_MACHINE",
        "repair_asset",
    }
)

_ASSET_STATUS_MAP: Dict[str, str] = {
    "IDLE": "ACTIVE",
    "ACTIVE": "ACTIVE",
    "FAULTED": "DAMAGED",
    "DAMAGED": "DAMAGED",
    "BUSY": "BUSY",
    "COOLDOWN": "BUSY",
    "LOCKED": "BUSY",
    "OFFLINE": "OFFLINE",
    "UNKNOWN": "UNKNOWN",
}


def normalize_asset_status(availability: str) -> str:
    """Normalize simulator availability into canonical verifier status."""
    key = str(availability).upper()
    return _ASSET_STATUS_MAP.get(key, "UNKNOWN")


# ---------------------------------------------------------------------------
# Serialization Helper
# ---------------------------------------------------------------------------
def to_json_compatible(obj: Any) -> Any:
    """Recursively convert dataclasses, enums, and tuples to JSON-compatible structures."""
    if isinstance(obj, enum.Enum):
        return obj.value
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: to_json_compatible(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, Mapping):
        return {str(k): to_json_compatible(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_json_compatible(v) for v in obj]
    return obj


# ---------------------------------------------------------------------------
# Canonical Dataclasses
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RawObservation:
    """Raw transport payload before unit normalization by SwarmAdapter."""

    payload: Dict[str, Any] = field(default_factory=dict)
    schema_version: str = "raw/1.0"

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self.payload)


@dataclass(frozen=True)
class AssetState:
    asset_id: str
    kind: str
    availability: str = AssetAvailability.IDLE.value
    cooldown_until_tick: int = 0
    fault_code: Optional[str] = None
    health: float = 1.0
    thermal_drift_mm: float = 0.0
    capacity: int = 1
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class ObservationEnvelope:
    match_id: str
    episode_id: str
    scenario_id: str
    seed: int
    schema_rev: str = "swarm-rocket/1.0"
    state_rev: int = 1
    world_tick: int = 0
    world_ts_ms: int = 0
    wall_clock_s: float = 0.0
    observed_at_world_ms: int = 0
    obs_age_ms: int = 0
    sensor_ages_ms: Dict[str, int] = field(default_factory=dict)
    unit_id: str = "commander-1"
    phase: str = "PRE_LAUNCH"
    milestones: Tuple[str, ...] = ()
    resources: Dict[str, float] = field(default_factory=dict)
    reserves: Dict[str, float] = field(default_factory=dict)
    assets: Dict[str, AssetState] = field(default_factory=dict)
    queues: Tuple[Dict[str, Any], ...] = ()
    telemetry: Optional[Dict[str, Any]] = None
    legal_options: Tuple[str, ...] = ()
    last_applied_action_ids: Tuple[str, ...] = ()
    last_ack: Optional[Dict[str, Any]] = None
    deadline_ms: int = 0
    budget_remaining: Dict[str, float] = field(default_factory=dict)
    raw_state: Dict[str, Any] = field(default_factory=dict)

    @property
    def revision(self) -> int:
        return self.state_rev

    @property
    def state(self) -> Dict[str, Any]:
        return self.raw_state

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class ActionProposal:
    proposal_id: str
    origin: str
    asset_id: str
    action_type: str
    params: Dict[str, Any] = field(default_factory=dict)
    resource_req: Dict[str, float] = field(default_factory=dict)
    precondition: Dict[str, Any] = field(default_factory=dict)
    expected_rev: Optional[int] = None
    expires_at_tick: int = 0
    ttl_ms: int = 2000
    priority: int = 50
    veto_assets: Tuple[str, ...] = ()
    expected_post: Dict[str, Any] = field(default_factory=dict)
    evidence: Dict[str, Any] = field(default_factory=dict)
    advisor_meta: Dict[str, Any] = field(default_factory=dict)
    energy_cap_hint_kj: Optional[float] = None

    @property
    def unit_id(self) -> str:
        return self.origin

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class ActionCommand:
    match_id: str
    action_id: str
    proposal_id: str
    origin: str
    asset_id: str
    action_type: str
    params: Dict[str, Any] = field(default_factory=dict)
    resource_req: Dict[str, float] = field(default_factory=dict)
    precondition: Dict[str, Any] = field(default_factory=dict)
    expected_rev: Optional[int] = None
    expires_at_tick: int = 0
    ttl_ms: int = 2000
    priority: int = 50
    veto_assets: Tuple[str, ...] = ()
    expected_post: Dict[str, Any] = field(default_factory=dict)
    evidence: Dict[str, Any] = field(default_factory=dict)
    advisor_meta: Dict[str, Any] = field(default_factory=dict)
    energy_cap_hint_kj: Optional[float] = None
    created_at_world_ms: int = 0
    expires_at_ms: int = 0
    idempotency_key: str = ""
    expected_fingerprint_hint: Dict[str, Any] = field(default_factory=dict)

    @property
    def unit_id(self) -> str:
        return self.origin

    @property
    def expected_revision(self) -> Optional[int]:
        return self.expected_rev

    @property
    def base_revision(self) -> int:
        return 0 if self.expected_rev is None else int(self.expected_rev)

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class SubmitReceipt:
    match_id: str
    action_id: str
    state: str
    reason_code: Optional[str] = None
    server_revision: Optional[int] = None
    server_world_tick: Optional[int] = None
    ack_ts_ms: int = 0
    applied_delta: Optional[Dict[str, Any]] = None
    retryable: bool = False

    @property
    def ack_status(self) -> str:
        return self.state

    @property
    def reason(self) -> Optional[str]:
        return self.reason_code

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


@dataclass(frozen=True)
class ReconcileOutcome:
    action_id: str
    state: str
    reason_code: str
    server_revision: Optional[int] = None
    ack_ts_ms: int = 0
    applied_in_rev: Optional[int] = None
    state_diff_evidence: Dict[str, Any] = field(default_factory=dict)
    quarantined_asset: Optional[str] = None
    retryable: bool = False

    @property
    def final_status(self) -> str:
        return self.state

    @property
    def proof(self) -> str:
        return self.reason_code

    def to_dict(self) -> Dict[str, Any]:
        return to_json_compatible(self)


def coerce_asset_dict(assets: Mapping[str, AssetState | Mapping[str, Any]]) -> Dict[str, AssetState]:
    """Normalize asset dict values into AssetState objects."""
    out: Dict[str, AssetState] = {}
    for key, val in assets.items():
        if isinstance(val, AssetState):
            out[key] = val
        else:
            out[key] = AssetState(
                asset_id=str(val.get("asset_id", key)),
                kind=str(val.get("kind", "generic")),
                availability=str(val.get("availability", AssetAvailability.IDLE.value)),
                cooldown_until_tick=int(val.get("cooldown_until_tick", 0)),
                fault_code=val.get("fault_code"),
                health=float(val.get("health", 1.0)),
                thermal_drift_mm=float(val.get("thermal_drift_mm", 0.0)),
                capacity=int(val.get("capacity", 1)),
                extra=dict(val.get("extra", {})),
            )
    return out


def normalize_action_proposal_list(items: Iterable[ActionProposal]) -> List[ActionProposal]:
    return list(items)
