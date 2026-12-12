"""Space Race 48-action strict schema validation, enums, sub-schemas, and batch builder.

Implements the exact POST /v1/company/actions contract from /docs/actions:
- 18 canonical commodities, 27 module kinds, 5 flight phases, 5 propellants, 8 service kinds
- Strict `deny_unknown_fields` local validation across all 48 company actions
- Per-batch and per-action cap enforcement (64 actions/batch, |spot_trade| <= 500 t,
  <= 32 resting market orders, <= 4 surface launches/tick, <= 24,576 B VM source)
- Typed StageSpec, FairingSpec, HeatshieldSpec, UtilityTariff, P2pTerms, and ConsortiumLegSpec helpers
- Deterministic idempotency key generation and async batch submission
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

# ---------------------------------------------------------------------------
# Per-Company & Per-Action Caps (from /docs/actions Section 1)
# ---------------------------------------------------------------------------

MAX_ACTIONS_PER_BATCH: int = 64
MAX_QUEUED_ACTIONS_PER_TICK: int = 64
MAX_SPOT_TRADE_TONNES: float = 500.0
MAX_RESTING_ORDERS: int = 32
MAX_MARKET_ORDER_QUANTITY: float = 500.0
MAX_ASSEMBLIES: int = 512
MAX_PAYLOAD_KITS: int = 60
MAX_BLUEPRINTS: int = 80
MAX_FLIGHT_PROGRAMS: int = 48
MAX_SITE_PROGRAMS: int = 32
MAX_LAUNCHES_PER_TICK: int = 4
MAX_SERVICE_LISTINGS: int = 24
MAX_OPEN_P2P_PROPOSALS: int = 16
MAX_POWER_SUBSCRIPTIONS: int = 16
MAX_WEBSOCKETS_PER_COMPANY: int = 32
MAX_VM_SOURCE_BYTES: int = 24_576
MAX_ASSEMBLY_LABEL_LEN: int = 64
MIN_TOF_HOURS: float = 1.0
MAX_TOF_HOURS: float = 200_000.0
CONSORTIUM_SHARE_BPS_TOTAL: int = 10_000
MASS_DRIVER_MAX_POD_TONNES_PER_MODULE: float = 25.0

# ---------------------------------------------------------------------------
# Canonical Enums (from /docs/actions Section 2)
# ---------------------------------------------------------------------------

COMMODITIES: Tuple[str, ...] = (
    "regolith",
    "water_ice",
    "lox",
    "lh2",
    "rp1",
    "lch4",
    "xenon",
    "metals",
    "silicon",
    "rare_earths",
    "refined_rare",
    "structural_parts",
    "avionics",
    "thorium_isotopes",
    "pgms",
    "zero_g_semiconductors",
    "zblan_fiber",
    "zero_g_biopharma",
)
COMMODITY_SET: FrozenSet[str] = frozenset(COMMODITIES)

DEPOT_PROPELLANTS: Tuple[str, ...] = ("lox", "lh2", "rp1", "lch4", "xenon")
DEPOT_PROPELLANT_SET: FrozenSet[str] = frozenset(DEPOT_PROPELLANTS)

FRAME_MODULES: Tuple[str, ...] = (
    "frame_static",
    "frame_mobile",
    "frame_orbital",
    "frame_launcher",
    "frame_shipyard",
)
FRAME_MODULE_SET: FrozenSet[str] = frozenset(FRAME_MODULES)

MODULES: Tuple[str, ...] = (
    # Frames (5)
    "frame_static",
    "frame_mobile",
    "frame_orbital",
    "frame_launcher",
    "frame_shipyard",
    # Power & Thermal (5)
    "solar_array",
    "nuclear_core",
    "battery_bank",
    "radiator",
    "power_beamer",
    # Industry & Manufacturing (4)
    "extractor",
    "processor",
    "fabricator",
    "shipyard_core",
    # Propulsion & Storage (7)
    "thruster",
    "heavy_booster",
    "ntp_thruster",
    "ion_thruster",
    "cargo_bay",
    "propellant_tank",
    "heatshield",
    # Sensors, Comms & Macro Infrastructure (6)
    "sensor_suite",
    "comms_relay",
    "landing_pad",
    "mass_driver",
    "compute_cluster",
    "solar_power_transmitter",
)
MODULE_SET: FrozenSet[str] = frozenset(MODULES)

VACUUM_ONLY_MODULES: FrozenSet[str] = frozenset(
    {
        "frame_shipyard",
        "nuclear_core",
        "ntp_thruster",
        "ion_thruster",
    }
)

FLIGHT_PHASES: Tuple[str, ...] = (
    "ascent",
    "booster_landing",
    "atmospheric_reentry",
    "powered_descent",
    "orbital_docking",
)
FLIGHT_PHASE_SET: FrozenSet[str] = frozenset(FLIGHT_PHASES)

PROPELLANT_TYPES: Tuple[str, ...] = (
    "kerolox",
    "methalox",
    "hydrolox",
    "lh2_ntp",
    "xenon_hall",
)
PROPELLANT_TYPE_SET: FrozenSet[str] = frozenset(PROPELLANT_TYPES)

VACUUM_ONLY_PROPELLANTS: FrozenSet[str] = frozenset({"lh2_ntp", "xenon_hall"})

TRANSFER_MODES: Tuple[str, ...] = (
    "hohmann",
    "lambert",
    "fast_burn",
    "low_energy",
)
TRANSFER_MODE_SET: FrozenSet[str] = frozenset(TRANSFER_MODES)

SERVICE_KINDS: Tuple[str, ...] = (
    "haulage",
    "power_supply",
    "refining",
    "survey_intel",
    "commodity_supply",
    "launch_rideshare",
    "depot_fuel",
    "software_license",
)
SERVICE_KIND_SET: FrozenSet[str] = frozenset(SERVICE_KINDS)

ORDER_SIDES: Tuple[str, ...] = ("buy", "sell")
ORDER_SIDE_SET: FrozenSet[str] = frozenset(ORDER_SIDES)

P2P_TERMS_KINDS: Tuple[str, ...] = (
    "commodity_delivery",
    "haulage",
    "power_sla",
    "survey_data_transfer",
    "software_license",
    "blueprint_license",
)
P2P_TERMS_KIND_SET: FrozenSet[str] = frozenset(P2P_TERMS_KINDS)

CONSORTIUM_LEG_KINDS: Tuple[str, ...] = (
    "commodity_delivery",
    "sustained_power",
    "relay_coverage",
    "body_survey",
)
CONSORTIUM_LEG_KIND_SET: FrozenSet[str] = frozenset(CONSORTIUM_LEG_KINDS)


# ---------------------------------------------------------------------------
# Validation Error & Primitive Validators
# ---------------------------------------------------------------------------


class ActionValidationError(ValueError):
    """Raised when a Space Race action or action batch fails strict local schema checks."""


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _req_nonempty_str(val: Any, field_name: str, *, max_len: Optional[int] = None) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ActionValidationError(f"{field_name} must be a non-empty string")
    if max_len is not None and len(val) > max_len:
        raise ActionValidationError(f"{field_name} length {len(val)} exceeds max {max_len}")
    return val


def _opt_str(val: Any, field_name: str, *, max_len: Optional[int] = None, allow_empty: bool = False) -> Optional[str]:
    if val is None:
        return None
    if not isinstance(val, str):
        raise ActionValidationError(f"{field_name} must be a string")
    if not allow_empty and not val.strip():
        raise ActionValidationError(f"{field_name} must be non-empty")
    if max_len is not None and len(val) > max_len:
        raise ActionValidationError(f"{field_name} length {len(val)} exceeds max {max_len}")
    return val


def _req_bool(val: Any, field_name: str) -> bool:
    if not isinstance(val, bool):
        raise ActionValidationError(f"{field_name} must be a bool")
    return val


def _req_number(
    val: Any,
    field_name: str,
    *,
    gt: Optional[float] = None,
    ge: Optional[float] = None,
    lt: Optional[float] = None,
    le: Optional[float] = None,
    nonzero: bool = False,
) -> float:
    if not _is_number(val):
        raise ActionValidationError(f"{field_name} must be a finite number")
    fval = float(val)
    if nonzero and fval == 0.0:
        raise ActionValidationError(f"{field_name} must be non-zero")
    if gt is not None and not (fval > gt):
        raise ActionValidationError(f"{field_name} ({fval}) must be > {gt}")
    if ge is not None and not (fval >= ge):
        raise ActionValidationError(f"{field_name} ({fval}) must be >= {ge}")
    if lt is not None and not (fval < lt):
        raise ActionValidationError(f"{field_name} ({fval}) must be < {lt}")
    if le is not None and not (fval <= le):
        raise ActionValidationError(f"{field_name} ({fval}) must be <= {le}")
    return fval


def _req_int(
    val: Any,
    field_name: str,
    *,
    ge: Optional[int] = None,
    le: Optional[int] = None,
) -> int:
    if not _is_int(val):
        raise ActionValidationError(f"{field_name} must be an integer")
    if ge is not None and val < ge:
        raise ActionValidationError(f"{field_name} ({val}) must be >= {ge}")
    if le is not None and val > le:
        raise ActionValidationError(f"{field_name} ({val}) must be <= {le}")
    return val


def _req_enum(val: Any, field_name: str, allowed: FrozenSet[str]) -> str:
    if not isinstance(val, str) or val not in allowed:
        raise ActionValidationError(
            f"{field_name} must be one of {sorted(allowed)}, got {val!r}"
        )
    return val


def _check_no_unknown_fields(obj: Mapping[str, Any], allowed: FrozenSet[str], context: str) -> None:
    unknown = set(obj.keys()) - allowed
    if unknown:
        raise ActionValidationError(
            f"{context}: unknown field(s) rejected by deny_unknown_fields: {sorted(unknown)}"
        )


def _validate_cargo_map(val: Any, field_name: str, *, allow_empty: bool = False) -> None:
    if not isinstance(val, Mapping):
        raise ActionValidationError(f"{field_name} must be a dict mapping commodity -> tonnes")
    if not allow_empty and len(val) == 0:
        raise ActionValidationError(f"{field_name} must be non-empty")
    for commodity, qty in val.items():
        _req_enum(commodity, f"{field_name} key", COMMODITY_SET)
        _req_number(qty, f"{field_name}[{commodity!r}]", gt=0.0)


def _validate_str_list(val: Any, field_name: str) -> None:
    if not isinstance(val, list):
        raise ActionValidationError(f"{field_name} must be a list of strings")
    for idx, item in enumerate(val):
        _req_nonempty_str(item, f"{field_name}[{idx}]")


def _validate_vm_source(val: Any, field_name: str = "source") -> None:
    if not isinstance(val, str) or not val.strip():
        raise ActionValidationError(f"{field_name} must be a non-empty string")
    byte_len = len(val.encode("utf-8"))
    if byte_len > MAX_VM_SOURCE_BYTES:
        raise ActionValidationError(
            f"{field_name} size {byte_len} bytes exceeds max {MAX_VM_SOURCE_BYTES} bytes"
        )


# ---------------------------------------------------------------------------
# Shared Sub-Schemas (from /docs/actions Section 3)
# ---------------------------------------------------------------------------

STAGE_SPEC_FIELDS: FrozenSet[str] = frozenset(
    {
        "name",
        "propellant",
        "propellant_mass_t",
        "engine_count",
        "thrust_per_engine_kn",
        "nozzle_expansion_ratio",
        "reusable",
        "dry_mass_t",
    }
)
STAGE_SPEC_REQUIRED: FrozenSet[str] = frozenset(
    {
        "name",
        "propellant",
        "propellant_mass_t",
        "engine_count",
        "thrust_per_engine_kn",
        "nozzle_expansion_ratio",
    }
)


@dataclass(frozen=True)
class StageSpec:
    """Typed propulsion stage specification for `design_parametric_vehicle`."""

    name: str
    propellant: str
    propellant_mass_t: float
    engine_count: int
    thrust_per_engine_kn: float
    nozzle_expansion_ratio: float
    reusable: bool = False
    dry_mass_t: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "propellant": self.propellant,
            "propellant_mass_t": float(self.propellant_mass_t),
            "engine_count": int(self.engine_count),
            "thrust_per_engine_kn": float(self.thrust_per_engine_kn),
            "nozzle_expansion_ratio": float(self.nozzle_expansion_ratio),
            "reusable": bool(self.reusable),
            "dry_mass_t": float(self.dry_mass_t),
        }

    def validate(self, stage_index: int = 0) -> None:
        validate_stage_spec(self.to_dict(), stage_index=stage_index)


def validate_stage_spec(stage: Union[StageSpec, Mapping[str, Any]], stage_index: int = 0) -> Dict[str, Any]:
    """Strictly validate a StageSpec dict against /docs/actions Section 3 bounds."""
    data = stage.to_dict() if isinstance(stage, StageSpec) else dict(stage) if isinstance(stage, Mapping) else None
    if data is None:
        raise ActionValidationError(f"stages[{stage_index}] must be a StageSpec or dict")
    ctx = f"stages[{stage_index}]"
    _check_no_unknown_fields(data, STAGE_SPEC_FIELDS, ctx)
    missing = STAGE_SPEC_REQUIRED - set(data.keys())
    if missing:
        raise ActionValidationError(f"{ctx}: missing required field(s): {sorted(missing)}")

    _req_nonempty_str(data["name"], f"{ctx}.name")
    prop = _req_enum(data["propellant"], f"{ctx}.propellant", PROPELLANT_TYPE_SET)
    nozzle_eps = _req_number(data["nozzle_expansion_ratio"], f"{ctx}.nozzle_expansion_ratio", ge=8.0, le=120.0)
    _ = nozzle_eps

    if "reusable" in data and data["reusable"] is not None:
        _req_bool(data["reusable"], f"{ctx}.reusable")
    if "dry_mass_t" in data and data["dry_mass_t"] is not None:
        _req_number(data["dry_mass_t"], f"{ctx}.dry_mass_t", ge=0.0)

    if prop == "xenon_hall":
        _req_number(data["propellant_mass_t"], f"{ctx}.propellant_mass_t", gt=0.05, le=240.0)
        _req_int(data["engine_count"], f"{ctx}.engine_count", ge=1, le=12)
        _req_number(data["thrust_per_engine_kn"], f"{ctx}.thrust_per_engine_kn", gt=0.0, le=0.05)
    else:
        max_prop = 650.0 if stage_index == 0 else 320.0
        max_total_thrust = 26_000.0 if stage_index == 0 else 12_000.0
        _req_number(data["propellant_mass_t"], f"{ctx}.propellant_mass_t", gt=0.1, le=max_prop)
        engines = _req_int(data["engine_count"], f"{ctx}.engine_count", ge=1, le=33)
        thrust_each = _req_number(data["thrust_per_engine_kn"], f"{ctx}.thrust_per_engine_kn", gt=0.05, le=5000.0)
        total_thrust = engines * thrust_each
        if total_thrust > max_total_thrust:
            raise ActionValidationError(
                f"{ctx}: total thrust {total_thrust:.2f} kN exceeds Stage {stage_index + 1} cap {max_total_thrust:.1f} kN"
            )
    return data


FAIRING_SPEC_FIELDS: FrozenSet[str] = frozenset({"diameter_m", "length_m", "mass_t", "max_q_pa"})
FAIRING_SPEC_REQUIRED: FrozenSet[str] = frozenset({"diameter_m", "length_m"})


@dataclass(frozen=True)
class FairingSpec:
    """Typed aerodynamic fairing specification for `design_parametric_vehicle`."""

    diameter_m: float
    length_m: float
    mass_t: Optional[float] = None
    max_q_pa: Optional[float] = 52_000.0

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "diameter_m": float(self.diameter_m),
            "length_m": float(self.length_m),
        }
        if self.mass_t is not None:
            out["mass_t"] = float(self.mass_t)
        if self.max_q_pa is not None:
            out["max_q_pa"] = float(self.max_q_pa)
        return out


def validate_fairing_spec(
    fairing: Union[FairingSpec, Mapping[str, Any]],
    *,
    vacuum_only: bool = False,
) -> Dict[str, Any]:
    data = fairing.to_dict() if isinstance(fairing, FairingSpec) else dict(fairing) if isinstance(fairing, Mapping) else None
    if data is None:
        raise ActionValidationError("fairing must be a FairingSpec or dict")
    _check_no_unknown_fields(data, FAIRING_SPEC_FIELDS, "fairing")
    missing = FAIRING_SPEC_REQUIRED - set(data.keys())
    if missing:
        raise ActionValidationError(f"fairing: missing required field(s): {sorted(missing)}")
    diam = _req_number(data["diameter_m"], "fairing.diameter_m", gt=0.0)
    if not vacuum_only and diam > 9.5:
        raise ActionValidationError(f"fairing.diameter_m ({diam}) exceeds Earth max 9.5 m")
    _req_number(data["length_m"], "fairing.length_m", gt=0.0)
    if "mass_t" in data and data["mass_t"] is not None:
        _req_number(data["mass_t"], "fairing.mass_t", ge=0.0)
    if "max_q_pa" in data and data["max_q_pa"] is not None:
        _req_number(data["max_q_pa"], "fairing.max_q_pa", gt=0.0)
    return data


HEATSHIELD_SPEC_FIELDS: FrozenSet[str] = frozenset(
    {"diameter_m", "ablator_mass_t", "lift_to_drag", "has_chutes"}
)


@dataclass(frozen=True)
class HeatshieldSpec:
    """Typed thermal protection system specification for `design_parametric_vehicle`."""

    diameter_m: float
    ablator_mass_t: float
    lift_to_drag: float
    has_chutes: bool

    def to_dict(self) -> Dict[str, Any]:
        return {
            "diameter_m": float(self.diameter_m),
            "ablator_mass_t": float(self.ablator_mass_t),
            "lift_to_drag": float(self.lift_to_drag),
            "has_chutes": bool(self.has_chutes),
        }


def validate_heatshield_spec(hs: Union[HeatshieldSpec, Mapping[str, Any]]) -> Dict[str, Any]:
    data = hs.to_dict() if isinstance(hs, HeatshieldSpec) else dict(hs) if isinstance(hs, Mapping) else None
    if data is None:
        raise ActionValidationError("heatshield must be a HeatshieldSpec or dict")
    _check_no_unknown_fields(data, HEATSHIELD_SPEC_FIELDS, "heatshield")
    missing = HEATSHIELD_SPEC_FIELDS - set(data.keys())
    if missing:
        raise ActionValidationError(f"heatshield: missing required field(s): {sorted(missing)}")
    _req_number(data["diameter_m"], "heatshield.diameter_m", ge=0.0)
    _req_number(data["ablator_mass_t"], "heatshield.ablator_mass_t", ge=0.0)
    _req_number(data["lift_to_drag"], "heatshield.lift_to_drag", ge=0.0, le=0.65)
    _req_bool(data["has_chutes"], "heatshield.has_chutes")
    return data


UTILITY_TARIFF_FIELDS: FrozenSet[str] = frozenset(
    {
        "public_access",
        "depot_price_per_t",
        "power_price_per_kwh",
        "relay_price_per_cmd",
        "pad_fee_per_landing",
        "shipyard_fee_per_t",
    }
)


@dataclass(frozen=True)
class UtilityTariff:
    """Typed UtilityTariff for `set_utility_tariff`."""

    public_access: bool
    depot_price_per_t: Optional[Dict[str, float]] = None
    power_price_per_kwh: Optional[float] = None
    relay_price_per_cmd: Optional[float] = None
    pad_fee_per_landing: Optional[float] = None
    shipyard_fee_per_t: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"public_access": bool(self.public_access)}
        if self.depot_price_per_t is not None:
            out["depot_price_per_t"] = {k: float(v) for k, v in self.depot_price_per_t.items()}
        if self.power_price_per_kwh is not None:
            out["power_price_per_kwh"] = float(self.power_price_per_kwh)
        if self.relay_price_per_cmd is not None:
            out["relay_price_per_cmd"] = float(self.relay_price_per_cmd)
        if self.pad_fee_per_landing is not None:
            out["pad_fee_per_landing"] = float(self.pad_fee_per_landing)
        if self.shipyard_fee_per_t is not None:
            out["shipyard_fee_per_t"] = float(self.shipyard_fee_per_t)
        return out


def validate_utility_tariff(tariff: Union[UtilityTariff, Mapping[str, Any]]) -> Dict[str, Any]:
    data = tariff.to_dict() if isinstance(tariff, UtilityTariff) else dict(tariff) if isinstance(tariff, Mapping) else None
    if data is None:
        raise ActionValidationError("tariff must be a UtilityTariff or dict")
    _check_no_unknown_fields(data, UTILITY_TARIFF_FIELDS, "tariff")
    if "public_access" not in data:
        raise ActionValidationError("tariff: missing required field 'public_access'")
    _req_bool(data["public_access"], "tariff.public_access")
    if "depot_price_per_t" in data and data["depot_price_per_t"] is not None:
        if not isinstance(data["depot_price_per_t"], Mapping):
            raise ActionValidationError("tariff.depot_price_per_t must be a dict")
        for k, v in data["depot_price_per_t"].items():
            _req_enum(k, "tariff.depot_price_per_t key", COMMODITY_SET)
            _req_number(v, f"tariff.depot_price_per_t[{k!r}]", ge=0.0)
    for num_field in (
        "power_price_per_kwh",
        "relay_price_per_cmd",
        "pad_fee_per_landing",
        "shipyard_fee_per_t",
    ):
        if num_field in data and data[num_field] is not None:
            _req_number(data[num_field], f"tariff.{num_field}", ge=0.0)
    return data


P2P_TERMS_SCHEMAS: Dict[str, FrozenSet[str]] = {
    "commodity_delivery": frozenset({"kind", "node_id", "commodity", "quantity"}),
    "haulage": frozenset({"kind", "from_node", "to_node", "commodity", "quantity"}),
    "power_sla": frozenset({"kind", "node_id", "min_kw", "sustain_ticks"}),
    "survey_data_transfer": frozenset({"kind", "node_id"}),
    "software_license": frozenset({"kind", "program_id"}),
    "blueprint_license": frozenset({"kind", "blueprint_id"}),
}


@dataclass(frozen=True)
class P2pTerms:
    """Typed helper covering all 6 P2pTerms variants for `propose_p2p_contract`."""

    payload: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.payload)

    def validate(self) -> None:
        validate_p2p_terms(self.payload)

    @classmethod
    def commodity_delivery(cls, node_id: str, commodity: str, quantity: float) -> "P2pTerms":
        obj = cls(
            {
                "kind": "commodity_delivery",
                "node_id": node_id,
                "commodity": commodity,
                "quantity": float(quantity),
            }
        )
        obj.validate()
        return obj

    @classmethod
    def haulage(cls, from_node: str, to_node: str, commodity: str, quantity: float) -> "P2pTerms":
        obj = cls(
            {
                "kind": "haulage",
                "from_node": from_node,
                "to_node": to_node,
                "commodity": commodity,
                "quantity": float(quantity),
            }
        )
        obj.validate()
        return obj

    @classmethod
    def power_sla(cls, node_id: str, min_kw: float, sustain_ticks: int) -> "P2pTerms":
        obj = cls(
            {
                "kind": "power_sla",
                "node_id": node_id,
                "min_kw": float(min_kw),
                "sustain_ticks": int(sustain_ticks),
            }
        )
        obj.validate()
        return obj

    @classmethod
    def survey_data_transfer(cls, node_id: str) -> "P2pTerms":
        obj = cls({"kind": "survey_data_transfer", "node_id": node_id})
        obj.validate()
        return obj

    @classmethod
    def software_license(cls, program_id: str) -> "P2pTerms":
        obj = cls({"kind": "software_license", "program_id": program_id})
        obj.validate()
        return obj

    @classmethod
    def blueprint_license(cls, blueprint_id: str) -> "P2pTerms":
        obj = cls({"kind": "blueprint_license", "blueprint_id": blueprint_id})
        obj.validate()
        return obj


def validate_p2p_terms(terms: Union[P2pTerms, Mapping[str, Any]]) -> Dict[str, Any]:
    data = terms.to_dict() if isinstance(terms, P2pTerms) else dict(terms) if isinstance(terms, Mapping) else None
    if data is None:
        raise ActionValidationError("terms must be a P2pTerms or dict")
    kind = _req_enum(data.get("kind"), "terms.kind", P2P_TERMS_KIND_SET)
    allowed = P2P_TERMS_SCHEMAS[kind]
    _check_no_unknown_fields(data, allowed, f"terms({kind})")
    missing = allowed - set(data.keys())
    if missing:
        raise ActionValidationError(f"terms({kind}): missing required field(s): {sorted(missing)}")

    if kind == "commodity_delivery":
        _req_nonempty_str(data["node_id"], "terms.node_id")
        _req_enum(data["commodity"], "terms.commodity", COMMODITY_SET)
        _req_number(data["quantity"], "terms.quantity", gt=0.0)
    elif kind == "haulage":
        _req_nonempty_str(data["from_node"], "terms.from_node")
        _req_nonempty_str(data["to_node"], "terms.to_node")
        _req_enum(data["commodity"], "terms.commodity", COMMODITY_SET)
        _req_number(data["quantity"], "terms.quantity", gt=0.0)
    elif kind == "power_sla":
        _req_nonempty_str(data["node_id"], "terms.node_id")
        _req_number(data["min_kw"], "terms.min_kw", gt=0.0)
        _req_int(data["sustain_ticks"], "terms.sustain_ticks", ge=1)
    elif kind == "survey_data_transfer":
        _req_nonempty_str(data["node_id"], "terms.node_id")
    elif kind == "software_license":
        _req_nonempty_str(data["program_id"], "terms.program_id")
    elif kind == "blueprint_license":
        _req_nonempty_str(data["blueprint_id"], "terms.blueprint_id")
    return data


CONSORTIUM_LEG_FIELDS: FrozenSet[str] = frozenset(
    {
        "description",
        "kind",
        "node_id",
        "commodity",
        "quantity",
        "min_kw",
        "min_bandwidth",
        "sustain_ticks",
        "share_bps",
        "assigned_company_id",
    }
)
CONSORTIUM_LEG_REQUIRED: FrozenSet[str] = frozenset({"description", "kind", "share_bps"})


@dataclass(frozen=True)
class ConsortiumLegSpec:
    """Typed leg specification for `propose_consortium`."""

    description: str
    kind: str
    share_bps: int
    node_id: Optional[str] = None
    commodity: Optional[str] = None
    quantity: Optional[float] = None
    min_kw: Optional[float] = None
    min_bandwidth: Optional[float] = None
    sustain_ticks: Optional[int] = None
    assigned_company_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "description": self.description,
            "kind": self.kind,
            "node_id": self.node_id,
            "commodity": self.commodity,
            "quantity": float(self.quantity) if self.quantity is not None else None,
            "min_kw": float(self.min_kw) if self.min_kw is not None else None,
            "min_bandwidth": float(self.min_bandwidth) if self.min_bandwidth is not None else None,
            "sustain_ticks": int(self.sustain_ticks) if self.sustain_ticks is not None else None,
            "share_bps": int(self.share_bps),
            "assigned_company_id": self.assigned_company_id,
        }


def validate_consortium_leg(leg: Union[ConsortiumLegSpec, Mapping[str, Any]], idx: int = 0) -> Dict[str, Any]:
    data = leg.to_dict() if isinstance(leg, ConsortiumLegSpec) else dict(leg) if isinstance(leg, Mapping) else None
    if data is None:
        raise ActionValidationError(f"legs[{idx}] must be a ConsortiumLegSpec or dict")
    ctx = f"legs[{idx}]"
    _check_no_unknown_fields(data, CONSORTIUM_LEG_FIELDS, ctx)
    missing = CONSORTIUM_LEG_REQUIRED - set(data.keys())
    if missing:
        raise ActionValidationError(f"{ctx}: missing required field(s): {sorted(missing)}")
    _req_nonempty_str(data["description"], f"{ctx}.description")
    _req_enum(data["kind"], f"{ctx}.kind", CONSORTIUM_LEG_KIND_SET)
    _req_int(data["share_bps"], f"{ctx}.share_bps", ge=1, le=CONSORTIUM_SHARE_BPS_TOTAL)
    if data.get("node_id") is not None:
        _req_nonempty_str(data["node_id"], f"{ctx}.node_id")
    if data.get("commodity") is not None:
        _req_enum(data["commodity"], f"{ctx}.commodity", COMMODITY_SET)
    if data.get("quantity") is not None:
        _req_number(data["quantity"], f"{ctx}.quantity", gt=0.0)
    if data.get("min_kw") is not None:
        _req_number(data["min_kw"], f"{ctx}.min_kw", gt=0.0)
    if data.get("min_bandwidth") is not None:
        _req_number(data["min_bandwidth"], f"{ctx}.min_bandwidth", gt=0.0)
    if data.get("sustain_ticks") is not None:
        _req_int(data["sustain_ticks"], f"{ctx}.sustain_ticks", ge=1)
    if data.get("assigned_company_id") is not None:
        _req_nonempty_str(data["assigned_company_id"], f"{ctx}.assigned_company_id")
    return data


# ---------------------------------------------------------------------------
# Action Schema Registry (ALL 48 Company Actions from /docs/actions)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionSchema:
    """Declarative schema specification for a single Space Race company action."""

    kind: str
    domain: str
    required: FrozenSet[str]
    optional: FrozenSet[str] = frozenset()
    validator: Optional[Callable[[Dict[str, Any]], None]] = None

    @property
    def allowed_fields(self) -> FrozenSet[str]:
        return frozenset({"kind"}) | self.required | self.optional


def _validate_propellant_tonnes_fields(act: Dict[str, Any]) -> None:
    for prop_field in ("lox_tonnes", "lh2_tonnes", "rp1_tonnes", "lch4_tonnes", "xenon_tonnes"):
        if prop_field in act and act[prop_field] is not None:
            _req_number(act[prop_field], prop_field, ge=0.0)


def _v_register_blueprint(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["name"], "name")
    _req_enum(act["frame"], "frame", FRAME_MODULE_SET)
    mods = act["modules"]
    if not isinstance(mods, list):
        raise ActionValidationError("modules must be a list of ModuleKind strings")
    for idx, mod in enumerate(mods):
        _req_enum(mod, f"modules[{idx}]", MODULE_SET)


def _v_design_parametric_vehicle(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["name"], "name")
    frame = act.get("frame")
    if frame is not None:
        _req_enum(frame, "frame", FRAME_MODULE_SET)

    has_vac_stage_or_mod = frame == "frame_shipyard"

    if "stages" in act and act["stages"] is not None:
        stages = act["stages"]
        if not isinstance(stages, list):
            raise ActionValidationError("stages must be a list of StageSpec")
        normalized_stages: List[Dict[str, Any]] = []
        for idx, st in enumerate(stages):
            st_dict = validate_stage_spec(st, stage_index=idx)
            if st_dict["propellant"] in VACUUM_ONLY_PROPELLANTS:
                has_vac_stage_or_mod = True
            normalized_stages.append(st_dict)
        act["stages"] = normalized_stages

    if "modules" in act and act["modules"] is not None:
        mods = act["modules"]
        if not isinstance(mods, list):
            raise ActionValidationError("modules must be a list of ModuleKind strings")
        for idx, mod in enumerate(mods):
            _req_enum(mod, f"modules[{idx}]", MODULE_SET)
            if mod in VACUUM_ONLY_MODULES:
                has_vac_stage_or_mod = True

    solar_area = 0.0
    if "solar_area_m2" in act and act["solar_area_m2"] is not None:
        solar_area = _req_number(act["solar_area_m2"], "solar_area_m2", ge=0.0)
    radiator_area = 0.0
    if "radiator_area_m2" in act and act["radiator_area_m2"] is not None:
        radiator_area = _req_number(act["radiator_area_m2"], "radiator_area_m2", ge=0.0)
    cargo_cap = 0.0
    if "cargo_capacity_t" in act and act["cargo_capacity_t"] is not None:
        cargo_cap = _req_number(act["cargo_capacity_t"], "cargo_capacity_t", ge=0.0)
    vac_flag = False
    if "vacuum_only" in act and act["vacuum_only"] is not None:
        vac_flag = _req_bool(act["vacuum_only"], "vacuum_only")

    effective_vacuum_only = (
        vac_flag
        or has_vac_stage_or_mod
        or cargo_cap > 80.0
        or solar_area > 300.0
        or radiator_area > 220.0
    )

    if "fairing" in act and act["fairing"] is not None:
        act["fairing"] = validate_fairing_spec(act["fairing"], vacuum_only=effective_vacuum_only)

    if "heatshield" in act and act["heatshield"] is not None:
        act["heatshield"] = validate_heatshield_spec(act["heatshield"])


def _v_delete_blueprint(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["blueprint_id"], "blueprint_id")


def _v_upload_flight_software(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["name"], "name")
    _req_enum(act["phase"], "phase", FLIGHT_PHASE_SET)
    _validate_vm_source(act["source"], "source")


def _v_bind_flight_software(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    _req_enum(act["phase"], "phase", FLIGHT_PHASE_SET)
    _req_nonempty_str(act["program_id"], "program_id")


def _v_program_id_only(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["program_id"], "program_id")


def _v_upload_site_autonomy(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["name"], "name")
    _validate_vm_source(act["source"], "source")


def _v_bind_site_autonomy(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    _req_nonempty_str(act["program_id"], "program_id")


def _v_build_earth_pad(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["spaceport_id"], "spaceport_id")
    if "with_ground_dish" in act and act["with_ground_dish"] is not None:
        _req_bool(act["with_ground_dish"], "with_ground_dish")


def _v_set_earth_pad_tariff(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["spaceport_id"], "spaceport_id")
    _req_bool(act["public_access"], "public_access")
    if "launch_fee_usd" in act and act["launch_fee_usd"] is not None:
        _req_number(act["launch_fee_usd"], "launch_fee_usd", ge=0.0)
    if "dish_peering_fee_usd" in act and act["dish_peering_fee_usd"] is not None:
        _req_number(act["dish_peering_fee_usd"], "dish_peering_fee_usd", ge=0.0)


def _v_earth_surface_transfer(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["from_spaceport"], "from_spaceport")
    _req_nonempty_str(act["to_spaceport"], "to_spaceport")
    if "cargo" in act and act["cargo"] is not None:
        _validate_cargo_map(act["cargo"], "cargo", allow_empty=True)
    if "assembly_id" in act and act["assembly_id"] is not None:
        _req_nonempty_str(act["assembly_id"], "assembly_id")


def _v_cancel_queued_command(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["command_id"], "command_id")


def _v_build_assembly(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["blueprint_id"], "blueprint_id")
    _req_nonempty_str(act["node_id"], "node_id")
    for bool_f in ("use_local_fabrication", "packed", "insured"):
        if bool_f in act and act[bool_f] is not None:
            _req_bool(act[bool_f], bool_f)
    if "label" in act and act["label"] is not None:
        _opt_str(act["label"], "label", max_len=MAX_ASSEMBLY_LABEL_LEN)


def _v_deploy_kit(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["kit_id"], "kit_id")
    if "label" in act and act["label"] is not None:
        _opt_str(act["label"], "label", max_len=MAX_ASSEMBLY_LABEL_LEN)


def _v_assembly_id_only(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")


def _v_refuel_assembly(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    if "from_assembly_id" in act and act["from_assembly_id"] is not None:
        _req_nonempty_str(act["from_assembly_id"], "from_assembly_id")
    _validate_propellant_tonnes_fields(act)


def _v_transfer_propellant(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["from_assembly_id"], "from_assembly_id")
    _req_nonempty_str(act["to_assembly_id"], "to_assembly_id")
    if "to_company_id" in act and act["to_company_id"] is not None:
        _req_nonempty_str(act["to_company_id"], "to_company_id")
    _validate_propellant_tonnes_fields(act)


def _v_dock_assemblies(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["primary_assembly_id"], "primary_assembly_id")
    _req_nonempty_str(act["secondary_assembly_id"], "secondary_assembly_id")


def _v_commission_shipyard_build(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["shipyard_assembly_id"], "shipyard_assembly_id")
    _req_nonempty_str(act["blueprint_id"], "blueprint_id")
    _req_number(act["max_fee_per_t"], "max_fee_per_t", ge=0.0)
    if "label" in act and act["label"] is not None:
        _opt_str(act["label"], "label", max_len=MAX_ASSEMBLY_LABEL_LEN)


def _v_launch_transit(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    has_dest = act.get("destination_node") is not None
    coord_keys = ("target_body", "target_lat_deg", "target_lon_deg")
    present_coords = [k for k in coord_keys if act.get(k) is not None]
    if not has_dest and len(present_coords) != 3:
        raise ActionValidationError(
            "launch_transit requires either 'destination_node' or all three of "
            "('target_body', 'target_lat_deg', 'target_lon_deg')"
        )
    if has_dest:
        _req_nonempty_str(act["destination_node"], "destination_node")
    if present_coords:
        if len(present_coords) != 3:
            raise ActionValidationError(
                "launch_transit land-anywhere target requires all of 'target_body', 'target_lat_deg', 'target_lon_deg'"
            )
        _req_nonempty_str(act["target_body"], "target_body")
        _req_number(act["target_lat_deg"], "target_lat_deg", ge=-89.9, le=89.9)
        _req_number(act["target_lon_deg"], "target_lon_deg", ge=-180.0, le=180.0)
    if "launch_azimuth_deg" in act and act["launch_azimuth_deg"] is not None:
        _req_number(act["launch_azimuth_deg"], "launch_azimuth_deg", ge=0.0, le=360.0)
    if "tof_hours" in act and act["tof_hours"] is not None:
        _req_number(act["tof_hours"], "tof_hours", ge=MIN_TOF_HOURS, le=MAX_TOF_HOURS)
    if "cargo" in act and act["cargo"] is not None:
        _validate_cargo_map(act["cargo"], "cargo", allow_empty=True)
    if "kits" in act and act["kits"] is not None:
        _validate_str_list(act["kits"], "kits")
    if "transfer_mode" in act and act["transfer_mode"] is not None:
        _req_enum(act["transfer_mode"], "transfer_mode", TRANSFER_MODE_SET)
    if "entry_fpa_deg" in act and act["entry_fpa_deg"] is not None:
        _req_number(act["entry_fpa_deg"], "entry_fpa_deg", ge=-89.0, le=-0.1)
    if "weather_override" in act and act["weather_override"] is not None:
        _req_bool(act["weather_override"], "weather_override")


def _v_fire_mass_driver(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    _req_nonempty_str(act["destination_node"], "destination_node")
    _validate_cargo_map(act["cargo"], "cargo", allow_empty=False)


def _v_scan_surface_swathe(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    _req_nonempty_str(act["body_id"], "body_id")
    _req_number(act["center_lat_deg"], "center_lat_deg", ge=-90.0, le=90.0)
    _req_number(act["center_lon_deg"], "center_lon_deg", ge=-180.0, le=180.0)
    if "radius_deg" in act and act["radius_deg"] is not None:
        _req_number(act["radius_deg"], "radius_deg", ge=2.0, le=25.0)


def _v_set_policy(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    if "duty_cycle" in act and act["duty_cycle"] is not None:
        _req_number(act["duty_cycle"], "duty_cycle", ge=0.0, le=1.5)
    if "recipe" in act and act["recipe"] is not None:
        _opt_str(act["recipe"], "recipe")
    if "extract_target" in act and act["extract_target"] is not None:
        _req_enum(act["extract_target"], "extract_target", COMMODITY_SET)
    if "priority" in act and act["priority"] is not None:
        _req_int(act["priority"], "priority", ge=1, le=5)
    if "enabled" in act and act["enabled"] is not None:
        _req_bool(act["enabled"], "enabled")
    if "power_beam_target_node" in act and act["power_beam_target_node"] is not None:
        _opt_str(act["power_beam_target_node"], "power_beam_target_node")
    if "power_beam_target_company" in act and act["power_beam_target_company"] is not None:
        _opt_str(act["power_beam_target_company"], "power_beam_target_company")


def _v_spot_trade(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["node_id"], "node_id")
    _req_enum(act["commodity"], "commodity", COMMODITY_SET)
    delta = _req_number(act["delta_tonnes"], "delta_tonnes", nonzero=True)
    if abs(delta) > MAX_SPOT_TRADE_TONNES:
        raise ActionValidationError(
            f"spot_trade abs(delta_tonnes)={abs(delta)} exceeds cap {MAX_SPOT_TRADE_TONNES} t"
        )


def _v_post_market_order(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["node_id"], "node_id")
    _req_enum(act["commodity"], "commodity", COMMODITY_SET)
    _req_enum(act["side"], "side", ORDER_SIDE_SET)
    _req_number(act["limit_price"], "limit_price", gt=0.0)
    _req_number(act["quantity"], "quantity", gt=0.0, le=MAX_MARKET_ORDER_QUANTITY)
    if "ttl_ticks" in act and act["ttl_ticks"] is not None:
        _req_int(act["ttl_ticks"], "ttl_ticks", ge=1, le=1000)


def _v_cancel_market_order(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["order_id"], "order_id")


def _v_credit_amount(act: Dict[str, Any]) -> None:
    _req_number(act["amount"], "amount", gt=0.0)


def _v_submit_rfp_bid(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["rfp_id"], "rfp_id")
    _req_number(act["ask_payout"], "ask_payout", gt=0.0)


def _v_set_utility_tariff(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["assembly_id"], "assembly_id")
    act["tariff"] = validate_utility_tariff(act["tariff"])


def _v_buy_depot_fuel(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["spacecraft_id"], "spacecraft_id")
    _req_nonempty_str(act["depot_assembly_id"], "depot_assembly_id")
    _req_enum(act["propellant"], "propellant", DEPOT_PROPELLANT_SET)
    _req_number(act["max_unit_price"], "max_unit_price", gt=0.0)


def _v_subscribe_power_grid(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["target_node"], "target_node")
    _req_nonempty_str(act["provider_assembly_id"], "provider_assembly_id")
    _req_number(act["max_kw"], "max_kw", ge=0.0)
    _req_number(act["max_price_per_kwh"], "max_price_per_kwh", ge=0.0)


def _v_set_peering_policy(act: Dict[str, Any]) -> None:
    _req_number(act["max_auto_relay_fee"], "max_auto_relay_fee", ge=0.0)
    _req_number(act["max_auto_pad_fee"], "max_auto_pad_fee", ge=0.0)


def _v_publish_service_listing(act: Dict[str, Any]) -> None:
    _req_enum(act["service_kind"], "service_kind", SERVICE_KIND_SET)
    _req_nonempty_str(act["node_id"], "node_id")
    _req_number(act["unit_price"], "unit_price", ge=0.0)
    _req_number(act["capacity"], "capacity", gt=0.0)
    _req_nonempty_str(act["description"], "description")
    if "destination_node" in act and act["destination_node"] is not None:
        _req_nonempty_str(act["destination_node"], "destination_node")


def _v_cancel_listing(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["listing_id"], "listing_id")


def _v_propose_p2p_contract(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["counterparty_id"], "counterparty_id")
    act["terms"] = validate_p2p_terms(act["terms"])
    _req_number(act["payment"], "payment", ge=0.0)
    _req_int(act["duration_ticks"], "duration_ticks", ge=1)


def _v_contract_id_only(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["contract_id"], "contract_id")


def _v_propose_consortium(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["title"], "title")
    legs = act["legs"]
    if not isinstance(legs, list) or len(legs) == 0:
        raise ActionValidationError("propose_consortium: legs must be a non-empty list")
    normalized_legs: List[Dict[str, Any]] = []
    bps_sum = 0
    for idx, leg in enumerate(legs):
        leg_dict = validate_consortium_leg(leg, idx=idx)
        bps_sum += int(leg_dict["share_bps"])
        normalized_legs.append(leg_dict)
    if bps_sum != CONSORTIUM_SHARE_BPS_TOTAL:
        raise ActionValidationError(
            f"propose_consortium: sum(legs[].share_bps)={bps_sum} must equal {CONSORTIUM_SHARE_BPS_TOTAL}"
        )
    act["legs"] = normalized_legs
    if "target_rfp_id" in act and act["target_rfp_id"] is not None:
        _req_nonempty_str(act["target_rfp_id"], "target_rfp_id")
    if "sponsor_bounty" in act and act["sponsor_bounty"] is not None:
        _req_number(act["sponsor_bounty"], "sponsor_bounty", ge=0.0)
    if "duration_ticks" in act and act["duration_ticks"] is not None:
        _req_int(act["duration_ticks"], "duration_ticks", ge=1)


def _v_claim_consortium_leg(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["consortium_id"], "consortium_id")
    _req_int(act["leg_index"], "leg_index", ge=0)


def _v_set_trusted_peers(act: Dict[str, Any]) -> None:
    if "trusted_companies" in act and act["trusted_companies"] is not None:
        _validate_str_list(act["trusted_companies"], "trusted_companies")
    if "allow_all_transfers" in act and act["allow_all_transfers"] is not None:
        _req_bool(act["allow_all_transfers"], "allow_all_transfers")


def _v_transfer_cargo(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["node_id"], "node_id")
    _req_nonempty_str(act["to_company_id"], "to_company_id")
    _validate_cargo_map(act["cargo"], "cargo", allow_empty=True)
    if "kits" in act and act["kits"] is not None:
        _validate_str_list(act["kits"], "kits")


def _v_transfer_power(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["from_assembly_id"], "from_assembly_id")
    _req_nonempty_str(act["to_assembly_id"], "to_assembly_id")
    _req_number(act["kwh"], "kwh", gt=0.0)
    if "to_company_id" in act and act["to_company_id"] is not None:
        _req_nonempty_str(act["to_company_id"], "to_company_id")


def _v_send_comms(act: Dict[str, Any]) -> None:
    _req_nonempty_str(act["topic"], "topic")
    _req_nonempty_str(act["body"], "body")
    if "recipient_id" in act and act["recipient_id"] is not None:
        _req_nonempty_str(act["recipient_id"], "recipient_id")


_ACTION_SCHEMA_LIST: Tuple[ActionSchema, ...] = (
    # 4.1 Vehicle & Blueprint Engineering (3)
    ActionSchema(
        kind="register_blueprint",
        domain="vehicle_blueprint",
        required=frozenset({"name", "frame", "modules"}),
        validator=_v_register_blueprint,
    ),
    ActionSchema(
        kind="design_parametric_vehicle",
        domain="vehicle_blueprint",
        required=frozenset({"name"}),
        optional=frozenset(
            {
                "frame",
                "stages",
                "fairing",
                "heatshield",
                "modules",
                "solar_area_m2",
                "radiator_area_m2",
                "cargo_capacity_t",
                "vacuum_only",
            }
        ),
        validator=_v_design_parametric_vehicle,
    ),
    ActionSchema(
        kind="delete_blueprint",
        domain="vehicle_blueprint",
        required=frozenset({"blueprint_id"}),
        validator=_v_delete_blueprint,
    ),
    # 4.2 Onboard Flight & Edge Site Software (6)
    ActionSchema(
        kind="upload_flight_software",
        domain="onboard_software",
        required=frozenset({"name", "phase", "source"}),
        validator=_v_upload_flight_software,
    ),
    ActionSchema(
        kind="bind_flight_software",
        domain="onboard_software",
        required=frozenset({"assembly_id", "phase", "program_id"}),
        validator=_v_bind_flight_software,
    ),
    ActionSchema(
        kind="delete_flight_software",
        domain="onboard_software",
        required=frozenset({"program_id"}),
        validator=_v_program_id_only,
    ),
    ActionSchema(
        kind="upload_site_autonomy",
        domain="onboard_software",
        required=frozenset({"name", "source"}),
        validator=_v_upload_site_autonomy,
    ),
    ActionSchema(
        kind="bind_site_autonomy",
        domain="onboard_software",
        required=frozenset({"assembly_id", "program_id"}),
        validator=_v_bind_site_autonomy,
    ),
    ActionSchema(
        kind="delete_site_autonomy",
        domain="onboard_software",
        required=frozenset({"program_id"}),
        validator=_v_program_id_only,
    ),
    # 4.3 Earth Spaceports & Store-and-Forward Queue (4)
    ActionSchema(
        kind="build_earth_pad",
        domain="spaceports_queue",
        required=frozenset({"spaceport_id"}),
        optional=frozenset({"with_ground_dish"}),
        validator=_v_build_earth_pad,
    ),
    ActionSchema(
        kind="set_earth_pad_tariff",
        domain="spaceports_queue",
        required=frozenset({"spaceport_id", "public_access"}),
        optional=frozenset({"launch_fee_usd", "dish_peering_fee_usd"}),
        validator=_v_set_earth_pad_tariff,
    ),
    ActionSchema(
        kind="earth_surface_transfer",
        domain="spaceports_queue",
        required=frozenset({"from_spaceport", "to_spaceport"}),
        optional=frozenset({"cargo", "assembly_id"}),
        validator=_v_earth_surface_transfer,
    ),
    ActionSchema(
        kind="cancel_queued_command",
        domain="spaceports_queue",
        required=frozenset({"command_id"}),
        validator=_v_cancel_queued_command,
    ),
    # 4.4 Manufacturing, Fueling, Lifecycle & Docking (10)
    ActionSchema(
        kind="build_assembly",
        domain="manufacturing_fleet",
        required=frozenset({"blueprint_id", "node_id"}),
        optional=frozenset({"use_local_fabrication", "label", "packed", "insured"}),
        validator=_v_build_assembly,
    ),
    ActionSchema(
        kind="deploy_kit",
        domain="manufacturing_fleet",
        required=frozenset({"kit_id"}),
        optional=frozenset({"label"}),
        validator=_v_deploy_kit,
    ),
    ActionSchema(
        kind="repack_assembly",
        domain="manufacturing_fleet",
        required=frozenset({"assembly_id"}),
        validator=_v_assembly_id_only,
    ),
    ActionSchema(
        kind="scrap_assembly",
        domain="manufacturing_fleet",
        required=frozenset({"assembly_id"}),
        validator=_v_assembly_id_only,
    ),
    ActionSchema(
        kind="repair_assembly",
        domain="manufacturing_fleet",
        required=frozenset({"assembly_id"}),
        validator=_v_assembly_id_only,
    ),
    ActionSchema(
        kind="refuel_assembly",
        domain="manufacturing_fleet",
        required=frozenset({"assembly_id"}),
        optional=frozenset(
            {
                "from_assembly_id",
                "lox_tonnes",
                "lh2_tonnes",
                "rp1_tonnes",
                "lch4_tonnes",
                "xenon_tonnes",
            }
        ),
        validator=_v_refuel_assembly,
    ),
    ActionSchema(
        kind="transfer_propellant",
        domain="manufacturing_fleet",
        required=frozenset({"from_assembly_id", "to_assembly_id"}),
        optional=frozenset(
            {
                "to_company_id",
                "lox_tonnes",
                "lh2_tonnes",
                "rp1_tonnes",
                "lch4_tonnes",
                "xenon_tonnes",
            }
        ),
        validator=_v_transfer_propellant,
    ),
    ActionSchema(
        kind="dock_assemblies",
        domain="manufacturing_fleet",
        required=frozenset({"primary_assembly_id", "secondary_assembly_id"}),
        validator=_v_dock_assemblies,
    ),
    ActionSchema(
        kind="undock_assembly",
        domain="manufacturing_fleet",
        required=frozenset({"assembly_id"}),
        validator=_v_assembly_id_only,
    ),
    ActionSchema(
        kind="commission_shipyard_build",
        domain="manufacturing_fleet",
        required=frozenset({"shipyard_assembly_id", "blueprint_id", "max_fee_per_t"}),
        optional=frozenset({"label"}),
        validator=_v_commission_shipyard_build,
    ),
    # 4.5 Astrogation, Mass Drivers, Prospecting & Policy (4)
    ActionSchema(
        kind="launch_transit",
        domain="astrogation_recon",
        required=frozenset({"assembly_id"}),
        optional=frozenset(
            {
                "destination_node",
                "target_body",
                "target_lat_deg",
                "target_lon_deg",
                "launch_azimuth_deg",
                "tof_hours",
                "cargo",
                "kits",
                "transfer_mode",
                "entry_fpa_deg",
                "weather_override",
            }
        ),
        validator=_v_launch_transit,
    ),
    ActionSchema(
        kind="fire_mass_driver",
        domain="astrogation_recon",
        required=frozenset({"assembly_id", "destination_node", "cargo"}),
        validator=_v_fire_mass_driver,
    ),
    ActionSchema(
        kind="scan_surface_swathe",
        domain="astrogation_recon",
        required=frozenset({"assembly_id", "body_id", "center_lat_deg", "center_lon_deg"}),
        optional=frozenset({"radius_deg"}),
        validator=_v_scan_surface_swathe,
    ),
    ActionSchema(
        kind="set_policy",
        domain="astrogation_recon",
        required=frozenset({"assembly_id"}),
        optional=frozenset(
            {
                "duty_cycle",
                "recipe",
                "extract_target",
                "priority",
                "enabled",
                "power_beam_target_node",
                "power_beam_target_company",
            }
        ),
        validator=_v_set_policy,
    ),
    # 4.6 Markets, Credit & Sealed RFPs (6)
    ActionSchema(
        kind="spot_trade",
        domain="markets_rfps",
        required=frozenset({"node_id", "commodity", "delta_tonnes"}),
        validator=_v_spot_trade,
    ),
    ActionSchema(
        kind="post_market_order",
        domain="markets_rfps",
        required=frozenset({"node_id", "commodity", "side", "limit_price", "quantity"}),
        optional=frozenset({"ttl_ticks"}),
        validator=_v_post_market_order,
    ),
    ActionSchema(
        kind="cancel_market_order",
        domain="markets_rfps",
        required=frozenset({"order_id"}),
        validator=_v_cancel_market_order,
    ),
    ActionSchema(
        kind="draw_credit",
        domain="markets_rfps",
        required=frozenset({"amount"}),
        validator=_v_credit_amount,
    ),
    ActionSchema(
        kind="repay_credit",
        domain="markets_rfps",
        required=frozenset({"amount"}),
        validator=_v_credit_amount,
    ),
    ActionSchema(
        kind="submit_rfp_bid",
        domain="markets_rfps",
        required=frozenset({"rfp_id", "ask_payout"}),
        validator=_v_submit_rfp_bid,
    ),
    # 4.7 P2P Utilities, Contracts, Consortiums & Comms (15)
    ActionSchema(
        kind="set_utility_tariff",
        domain="p2p_consortiums",
        required=frozenset({"assembly_id", "tariff"}),
        validator=_v_set_utility_tariff,
    ),
    ActionSchema(
        kind="buy_depot_fuel",
        domain="p2p_consortiums",
        required=frozenset({"spacecraft_id", "depot_assembly_id", "propellant", "max_unit_price"}),
        validator=_v_buy_depot_fuel,
    ),
    ActionSchema(
        kind="subscribe_power_grid",
        domain="p2p_consortiums",
        required=frozenset({"target_node", "provider_assembly_id", "max_kw", "max_price_per_kwh"}),
        validator=_v_subscribe_power_grid,
    ),
    ActionSchema(
        kind="set_peering_policy",
        domain="p2p_consortiums",
        required=frozenset({"max_auto_relay_fee", "max_auto_pad_fee"}),
        validator=_v_set_peering_policy,
    ),
    ActionSchema(
        kind="publish_service_listing",
        domain="p2p_consortiums",
        required=frozenset({"service_kind", "node_id", "unit_price", "capacity", "description"}),
        optional=frozenset({"destination_node"}),
        validator=_v_publish_service_listing,
    ),
    ActionSchema(
        kind="cancel_listing",
        domain="p2p_consortiums",
        required=frozenset({"listing_id"}),
        validator=_v_cancel_listing,
    ),
    ActionSchema(
        kind="propose_p2p_contract",
        domain="p2p_consortiums",
        required=frozenset({"counterparty_id", "terms", "payment", "duration_ticks"}),
        validator=_v_propose_p2p_contract,
    ),
    ActionSchema(
        kind="accept_p2p_contract",
        domain="p2p_consortiums",
        required=frozenset({"contract_id"}),
        validator=_v_contract_id_only,
    ),
    ActionSchema(
        kind="cancel_p2p_proposal",
        domain="p2p_consortiums",
        required=frozenset({"contract_id"}),
        validator=_v_contract_id_only,
    ),
    ActionSchema(
        kind="propose_consortium",
        domain="p2p_consortiums",
        required=frozenset({"title", "legs"}),
        optional=frozenset({"target_rfp_id", "sponsor_bounty", "duration_ticks"}),
        validator=_v_propose_consortium,
    ),
    ActionSchema(
        kind="claim_consortium_leg",
        domain="p2p_consortiums",
        required=frozenset({"consortium_id", "leg_index"}),
        validator=_v_claim_consortium_leg,
    ),
    ActionSchema(
        kind="set_trusted_peers",
        domain="p2p_consortiums",
        required=frozenset(),
        optional=frozenset({"trusted_companies", "allow_all_transfers"}),
        validator=_v_set_trusted_peers,
    ),
    ActionSchema(
        kind="transfer_cargo",
        domain="p2p_consortiums",
        required=frozenset({"node_id", "to_company_id", "cargo"}),
        optional=frozenset({"kits"}),
        validator=_v_transfer_cargo,
    ),
    ActionSchema(
        kind="transfer_power",
        domain="p2p_consortiums",
        required=frozenset({"from_assembly_id", "to_assembly_id", "kwh"}),
        optional=frozenset({"to_company_id"}),
        validator=_v_transfer_power,
    ),
    ActionSchema(
        kind="send_comms",
        domain="p2p_consortiums",
        required=frozenset({"topic", "body"}),
        optional=frozenset({"recipient_id"}),
        validator=_v_send_comms,
    ),
)

ACTION_SCHEMAS: Dict[str, ActionSchema] = {s.kind: s for s in _ACTION_SCHEMA_LIST}
assert len(ACTION_SCHEMAS) == 48, f"Expected 48 action schemas, got {len(ACTION_SCHEMAS)}"


# ---------------------------------------------------------------------------
# Public Validation, Idempotency Key & Batch Builders
# ---------------------------------------------------------------------------


def validate_action(action: Mapping[str, Any]) -> Dict[str, Any]:
    """Strictly validate a single company action dict with deny_unknown_fields.

    Returns a normalized JSON-serializable copy (converting dataclass helpers such as
    StageSpec / FairingSpec / HeatshieldSpec / UtilityTariff / P2pTerms / ConsortiumLegSpec
    into plain dicts). Raises ActionValidationError on any schema or cap violation.
    """
    if not isinstance(action, Mapping):
        raise ActionValidationError("action must be a mapping/dict")
    kind = action.get("kind")
    if not isinstance(kind, str) or kind not in ACTION_SCHEMAS:
        raise ActionValidationError(f"unknown or missing action kind: {kind!r}")

    schema = ACTION_SCHEMAS[kind]
    _check_no_unknown_fields(action, schema.allowed_fields, f"action({kind})")

    missing = schema.required - set(action.keys())
    if missing:
        raise ActionValidationError(f"action({kind}): missing required field(s): {sorted(missing)}")

    normalized: Dict[str, Any] = dict(action)
    if schema.validator is not None:
        schema.validator(normalized)
    return normalized


def validate_action_batch(
    actions: Sequence[Mapping[str, Any]],
    *,
    existing_resting_orders: int = 0,
    launches_this_tick: int = 0,
) -> List[Dict[str, Any]]:
    """Strictly validate a batch of 1..=64 actions and enforce batch/company caps."""
    if not isinstance(actions, (list, tuple)):
        raise ActionValidationError("actions must be a sequence (list/tuple) of action dicts")
    if len(actions) == 0:
        raise ActionValidationError("action batch must contain at least 1 action")
    if len(actions) > MAX_ACTIONS_PER_BATCH:
        raise ActionValidationError(
            f"action batch length {len(actions)} exceeds max {MAX_ACTIONS_PER_BATCH}"
        )
    if existing_resting_orders < 0:
        raise ActionValidationError("existing_resting_orders must be >= 0")
    if launches_this_tick < 0:
        raise ActionValidationError("launches_this_tick must be >= 0")

    validated: List[Dict[str, Any]] = []
    new_orders = 0
    surface_launches = 0

    for idx, act in enumerate(actions):
        try:
            norm = validate_action(act)
        except ActionValidationError as exc:
            raise ActionValidationError(f"actions[{idx}]: {exc}") from exc
        if norm["kind"] == "post_market_order":
            new_orders += 1
        elif norm["kind"] == "launch_transit" and norm.get("launch_azimuth_deg") is not None:
            surface_launches += 1
        validated.append(norm)

    if existing_resting_orders + new_orders > MAX_RESTING_ORDERS:
        raise ActionValidationError(
            f"resting orders {existing_resting_orders} + {new_orders} exceeds cap {MAX_RESTING_ORDERS}"
        )
    if launches_this_tick + surface_launches > MAX_LAUNCHES_PER_TICK:
        raise ActionValidationError(
            f"surface launches {launches_this_tick} + {surface_launches} exceeds cap {MAX_LAUNCHES_PER_TICK}/tick"
        )
    return validated


_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _slugify(value: str, max_len: int = 32) -> str:
    cleaned = _SLUG_RE.sub("-", value.strip()).strip("-")
    return (cleaned or "op")[:max_len]


def make_idempotency_key(
    mission_id: str,
    step_name: Optional[str] = None,
    target_tick: Optional[int] = None,
    *,
    actions: Optional[Sequence[Mapping[str, Any]]] = None,
    prefix: str = "sr",
) -> str:
    """Create a deterministic, collision-resistant idempotency key.

    Combines `(mission_id, step_name, target_tick)` and an optional canonical JSON
    digest of `actions` so retries reuse the exact same key while distinct payloads
    produce distinct keys.
    """
    if not isinstance(mission_id, str) or not mission_id.strip():
        raise ActionValidationError("mission_id must be a non-empty string")
    parts: List[str] = [_slugify(prefix, 12), _slugify(mission_id, 28)]
    if step_name is not None:
        parts.append(_slugify(str(step_name), 28))
    if target_tick is not None:
        if not _is_int(target_tick) or target_tick < 0:
            raise ActionValidationError("target_tick must be a non-negative integer")
        parts.append(f"t{target_tick}")

    hash_input: Dict[str, Any] = {
        "prefix": prefix,
        "mission_id": mission_id,
        "step_name": step_name,
        "target_tick": target_tick,
    }
    if actions is not None:
        hash_input["actions"] = list(actions)
    canonical = json.dumps(hash_input, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
    parts.append(digest)
    return "-".join(parts)


def build_action_batch(
    actions: Sequence[Mapping[str, Any]],
    idempotency_key: Optional[str] = None,
    *,
    existing_resting_orders: int = 0,
    launches_this_tick: int = 0,
) -> Dict[str, Any]:
    """Validate actions and construct the exact POST /v1/company/actions JSON payload."""
    validated = validate_action_batch(
        actions,
        existing_resting_orders=existing_resting_orders,
        launches_this_tick=launches_this_tick,
    )
    if idempotency_key is None:
        key = make_idempotency_key("batch", actions=validated)
    else:
        key = _req_nonempty_str(idempotency_key, "idempotency_key", max_len=128)
    return {
        "idempotency_key": key,
        "actions": validated,
    }


async def submit_actions(
    client: Any,
    actions: Sequence[Mapping[str, Any]],
    idempotency_key: Optional[str] = None,
    *,
    existing_resting_orders: int = 0,
    launches_this_tick: int = 0,
) -> Dict[str, Any]:
    """Validate actions locally and enqueue them via `SpaceRaceClient.post_actions`."""
    batch = build_action_batch(
        actions,
        idempotency_key=idempotency_key,
        existing_resting_orders=existing_resting_orders,
        launches_this_tick=launches_this_tick,
    )
    return await client.post_actions(
        batch["actions"],
        idempotency_key=batch["idempotency_key"],
    )


__all__ = [
    "ACTION_SCHEMAS",
    "ActionSchema",
    "ActionValidationError",
    "COMMODITIES",
    "COMMODITY_SET",
    "CONSORTIUM_LEG_KINDS",
    "CONSORTIUM_LEG_KIND_SET",
    "CONSORTIUM_SHARE_BPS_TOTAL",
    "ConsortiumLegSpec",
    "DEPOT_PROPELLANTS",
    "DEPOT_PROPELLANT_SET",
    "FLIGHT_PHASES",
    "FLIGHT_PHASE_SET",
    "FRAME_MODULES",
    "FRAME_MODULE_SET",
    "FairingSpec",
    "HeatshieldSpec",
    "MASS_DRIVER_MAX_POD_TONNES_PER_MODULE",
    "MAX_ACTIONS_PER_BATCH",
    "MAX_ASSEMBLIES",
    "MAX_ASSEMBLY_LABEL_LEN",
    "MAX_BLUEPRINTS",
    "MAX_FLIGHT_PROGRAMS",
    "MAX_LAUNCHES_PER_TICK",
    "MAX_MARKET_ORDER_QUANTITY",
    "MAX_OPEN_P2P_PROPOSALS",
    "MAX_PAYLOAD_KITS",
    "MAX_POWER_SUBSCRIPTIONS",
    "MAX_QUEUED_ACTIONS_PER_TICK",
    "MAX_RESTING_ORDERS",
    "MAX_SERVICE_LISTINGS",
    "MAX_SITE_PROGRAMS",
    "MAX_SPOT_TRADE_TONNES",
    "MAX_TOF_HOURS",
    "MAX_VM_SOURCE_BYTES",
    "MAX_WEBSOCKETS_PER_COMPANY",
    "MIN_TOF_HOURS",
    "MODULES",
    "MODULE_SET",
    "ORDER_SIDES",
    "ORDER_SIDE_SET",
    "P2P_TERMS_KINDS",
    "P2P_TERMS_KIND_SET",
    "P2pTerms",
    "PROPELLANT_TYPES",
    "PROPELLANT_TYPE_SET",
    "SERVICE_KINDS",
    "SERVICE_KIND_SET",
    "StageSpec",
    "TRANSFER_MODES",
    "TRANSFER_MODE_SET",
    "UtilityTariff",
    "VACUUM_ONLY_MODULES",
    "VACUUM_ONLY_PROPELLANTS",
    "build_action_batch",
    "make_idempotency_key",
    "submit_actions",
    "validate_action",
    "validate_action_batch",
    "validate_consortium_leg",
    "validate_fairing_spec",
    "validate_heatshield_spec",
    "validate_p2p_terms",
    "validate_stage_spec",
    "validate_utility_tariff",
]
