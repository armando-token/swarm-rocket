"""Deterministic Flight-1 fleet planning helpers (no LLM, no HTTP).

Pure functions used by the daemon to:

1. Normalize live v18.x telemetry collections. ``GET /v1/company/telemetry`` returns
   ``assemblies`` / ``blueprints`` / ``payload_kits`` / ``earth_pads`` as **dicts keyed by id**
   (older fixtures used lists). :func:`as_entity_list` accepts both.
2. Size propellant loads from the blueprint's real stage list (stoichiometric split per
   propellant family) instead of hard-coded tonnages.
3. Describe the revenue payload carried on Flight 1 (a packed ``solar_power_transmitter``
   satellite kit) and pick an Earth orbital shell for it from the spaceport's azimuth
   corridor, power coupling and live node collision risk.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from .astro import EARTH_ORBITAL_SHELLS, Spaceport, compute_launch_azimuth

__all__ = [
    "STARTER_ASSEMBLY_ID",
    "STARTER_STAGES",
    "PROPELLANT_SPLITS",
    "PayloadKitPlan",
    "as_entity_list",
    "find_entity",
    "blueprint_for_assembly",
    "stoichiometric_fill",
    "propellant_purchase_plan",
    "blueprint_has_reusable_booster",
    "build_power_sat_plan",
    "select_payload_destination",
    "module_mass_t",
]

STARTER_ASSEMBLY_ID = "asm_starter_lifter_1"

# Starter Lifter Mk-I stage list (matches live blueprint bp_starter_lifter_mk1).
STARTER_STAGES: Tuple[Dict[str, Any], ...] = (
    {"name": "Booster-S1", "propellant": "methalox", "propellant_mass_t": 410.0, "reusable": True},
    {"name": "Upper-S2", "propellant": "hydrolox", "propellant_mass_t": 110.0, "reusable": False},
)

# (oxidizer fraction, fuel commodity) per SKILL.md propellant table.
PROPELLANT_SPLITS: Dict[str, Tuple[float, str]] = {
    "kerolox": (0.720, "rp1"),
    "methalox": (0.780, "lch4"),
    "hydrolox": (0.857, "lh2"),
    "lh2_ntp": (0.0, "lh2"),
    "xenon_hall": (0.0, "xenon"),
}

# Fallback module masses (t) when the live catalog is unavailable (live /v1/catalog values).
FALLBACK_MODULE_MASS_T: Dict[str, float] = {
    "frame_orbital": 3.0,
    "solar_power_transmitter": 3.8,
    "radiator": 1.0,
    "solar_array": 0.85,
    "battery_bank": 2.0,
    "comms_relay": 0.9,
    "compute_cluster": 2.6,
}

# Fallback heat figures (kW) for the thermal sanity check (live /v1/catalog values).
FALLBACK_MODULE_HEAT_KW: Dict[str, Tuple[float, float]] = {
    # module: (heat_gen_kw, heat_reject_kw)
    "frame_orbital": (3.0, 6.0),
    "solar_power_transmitter": (68.0, 36.0),
    "radiator": (0.0, 180.0),
    "solar_array": (4.0, 0.0),
    "battery_bank": (2.0, 0.0),
    "comms_relay": (7.0, 0.0),
}

# Beamed-energy coupling per shell (SKILL.md: geo 1.00, meo/sso 0.88, LEO 0.62).
SHELL_POWER_COUPLING: Dict[str, float] = {
    "geo_ring": 1.00,
    "meo_ring": 0.88,
    "sso_polar": 0.88,
    "leo_return": 0.62,
    "leo_equatorial": 0.62,
    "leo_freeflyer": 0.62,
}

# Shells the Starter Lifter reaches by direct ascent (Earth launches stage through LEO).
DIRECT_ASCENT_SHELLS: Tuple[str, ...] = ("leo_return", "leo_equatorial", "leo_freeflyer", "sso_polar")


def as_entity_list(obj: Any, *, id_keys: Sequence[str] = ("assembly_id", "id")) -> List[Dict[str, Any]]:
    """Return a list of entity dicts from a dict-keyed-by-id OR a list collection.

    For dict input the key is injected as ``id`` (and the first ``id_keys`` entry) when absent.
    Non-mapping members are skipped.
    """
    out: List[Dict[str, Any]] = []
    if isinstance(obj, Mapping):
        for key, val in obj.items():
            if not isinstance(val, Mapping):
                continue
            item = dict(val)
            item.setdefault("id", str(key))
            if id_keys:
                item.setdefault(id_keys[0], str(key))
            out.append(item)
    elif isinstance(obj, (list, tuple)):
        for val in obj:
            if isinstance(val, Mapping):
                out.append(dict(val))
    return out


def find_entity(obj: Any, entity_id: str, *, id_keys: Sequence[str] = ("assembly_id", "id", "label")) -> Optional[Dict[str, Any]]:
    """Find one entity by id (or label) in a dict-or-list collection."""
    if isinstance(obj, Mapping) and isinstance(obj.get(entity_id), Mapping):
        item = dict(obj[entity_id])
        item.setdefault("id", entity_id)
        return item
    for item in as_entity_list(obj):
        if any(str(item.get(k) or "") == entity_id for k in id_keys):
            return item
    return None


def _state_root(state: Mapping[str, Any]) -> Mapping[str, Any]:
    """Telemetry carries some collections both at top level and under ``company``."""
    comp = state.get("company")
    return comp if isinstance(comp, Mapping) else {}


def blueprint_for_assembly(state: Mapping[str, Any], assembly_id: str) -> Optional[Dict[str, Any]]:
    """Resolve the blueprint dict of ``assembly_id`` from a telemetry snapshot."""
    asm = find_entity(state.get("assemblies"), assembly_id) or find_entity(
        _state_root(state).get("assemblies"), assembly_id
    )
    if asm is None:
        return None
    bp_id = str(asm.get("blueprint_id") or "")
    if not bp_id:
        return None
    for source in (state.get("blueprints"), _state_root(state).get("blueprints")):
        bp = find_entity(source, bp_id, id_keys=("id", "blueprint_id", "name"))
        if bp is not None:
            return bp
    return None


def _stages_of(blueprint: Optional[Mapping[str, Any]]) -> Sequence[Mapping[str, Any]]:
    if blueprint is not None:
        stages = blueprint.get("stages")
        if isinstance(stages, (list, tuple)) and stages:
            return [s for s in stages if isinstance(s, Mapping)]
    return STARTER_STAGES


def blueprint_has_reusable_booster(blueprint: Optional[Mapping[str, Any]]) -> bool:
    """True when stage 1 is reusable (booster_landing program should be bound)."""
    stages = _stages_of(blueprint)
    return bool(stages) and bool(stages[0].get("reusable", False))


def stoichiometric_fill(blueprint: Optional[Mapping[str, Any]] = None) -> Dict[str, float]:
    """Full-tank load per commodity (t) from the blueprint stage list (defaults to Starter Lifter).

    Values are rounded DOWN to 0.01 t so we never request more than tank capacity.
    """
    totals: Dict[str, float] = {}
    for stage in _stages_of(blueprint):
        prop = str(stage.get("propellant") or "").lower()
        mass = float(stage.get("propellant_mass_t") or 0.0)
        if prop not in PROPELLANT_SPLITS or mass <= 0.0:
            continue
        lox_frac, fuel = PROPELLANT_SPLITS[prop]
        if lox_frac > 0.0:
            totals["lox"] = totals.get("lox", 0.0) + mass * lox_frac
        totals[fuel] = totals.get(fuel, 0.0) + mass * (1.0 - lox_frac)
    return {k: math.floor(v * 100.0) / 100.0 for k, v in totals.items() if v > 0.0}


def propellant_purchase_plan(
    *,
    assembly_id: str,
    trade_node: str,
    blueprint: Optional[Mapping[str, Any]] = None,
    already_loaded_t: Optional[Mapping[str, float]] = None,
    node_inventory_t: Optional[Mapping[str, float]] = None,
    purchase_margin_t: float = 0.05,
) -> List[Dict[str, Any]]:
    """Build ``spot_trade`` buys + one ``refuel_assembly`` to top the vehicle up to full tanks.

    Buys only the deficit not covered by existing node inventory (avoids double-buying on retry).
    """
    fill = stoichiometric_fill(blueprint)
    loaded = {k: float(v or 0.0) for k, v in (already_loaded_t or {}).items()}
    inventory = {k: float(v or 0.0) for k, v in (node_inventory_t or {}).items()}
    actions: List[Dict[str, Any]] = []
    refuel: Dict[str, Any] = {"kind": "refuel_assembly", "assembly_id": assembly_id}
    for commodity in sorted(fill):
        need = max(0.0, fill[commodity] - loaded.get(commodity, 0.0))
        if need < 0.01:
            continue
        need = math.floor(need * 100.0) / 100.0
        deficit = need - inventory.get(commodity, 0.0)
        if deficit > 0.0:
            buy = math.ceil((deficit + purchase_margin_t) * 10.0) / 10.0
            actions.append({"kind": "spot_trade", "node_id": trade_node, "commodity": commodity, "delta_tonnes": buy})
        refuel[f"{commodity}_tonnes"] = need
    if len(refuel) > 2:
        actions.append(refuel)
    return actions


def _catalog_modules(catalog: Optional[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    if not isinstance(catalog, Mapping):
        return {}
    mods = catalog.get("modules")
    if isinstance(mods, Mapping):
        return {str(k): v for k, v in mods.items() if isinstance(v, Mapping)}
    out: Dict[str, Mapping[str, Any]] = {}
    if isinstance(mods, (list, tuple)):
        for m in mods:
            if isinstance(m, Mapping) and (m.get("kind") or m.get("id")):
                out[str(m.get("kind") or m.get("id"))] = m
    return out


def module_mass_t(kind: str, catalog: Optional[Mapping[str, Any]] = None) -> float:
    mod = _catalog_modules(catalog).get(kind)
    if mod is not None and mod.get("mass_t") is not None:
        return float(mod["mass_t"])
    return float(FALLBACK_MODULE_MASS_T.get(kind, 0.0))


def _module_heat(kind: str, catalog: Optional[Mapping[str, Any]]) -> Tuple[float, float]:
    mod = _catalog_modules(catalog).get(kind)
    if mod is not None:
        return float(mod.get("heat_gen_kw") or 0.0), float(mod.get("heat_reject_kw") or 0.0)
    return FALLBACK_MODULE_HEAT_KW.get(kind, (0.0, 0.0))


@dataclass(frozen=True)
class PayloadKitPlan:
    """A packed payload kit to build on Earth and carry inside ``launch_transit.kits``."""

    blueprint_name: str
    frame: str
    modules: Tuple[str, ...]
    label: str
    mass_t: float
    heat_gen_kw: float
    heat_reject_kw: float
    destination_node: str
    target_inc_deg: float
    notes: Dict[str, Any] = field(default_factory=dict)

    @property
    def thermally_balanced(self) -> bool:
        return self.heat_reject_kw >= self.heat_gen_kw * 1.25

    def register_action(self) -> Dict[str, Any]:
        return {
            "kind": "register_blueprint",
            "name": self.blueprint_name,
            "frame": self.frame,
            "modules": list(self.modules),
        }

    def build_action(self, node_id: str) -> Dict[str, Any]:
        return {
            "kind": "build_assembly",
            "blueprint_id": self.blueprint_name,
            "node_id": node_id,
            "packed": True,
            "label": self.label,
        }

    def to_metadata(self) -> Dict[str, Any]:
        return {
            "blueprint_name": self.blueprint_name,
            "frame": self.frame,
            "modules": list(self.modules),
            "label": self.label,
            "mass_t": self.mass_t,
            "heat_gen_kw": self.heat_gen_kw,
            "heat_reject_kw": self.heat_reject_kw,
            "destination_node": self.destination_node,
            "target_inc_deg": self.target_inc_deg,
        }


def build_power_sat_plan(
    *,
    destination_node: str,
    target_inc_deg: float,
    catalog: Optional[Mapping[str, Any]] = None,
    max_payload_t: float = 10.0,
    max_transmitters: int = 2,
    label: str = "sr-power-sat-1",
    blueprint_name: str = "sr_power_sat_v1",
) -> PayloadKitPlan:
    """Largest thermally balanced beamed-energy satellite that fits ``max_payload_t``.

    Bus: ``frame_orbital`` + N x ``solar_power_transmitter`` + ``radiator``.
    """
    best: Optional[PayloadKitPlan] = None
    for n_tx in range(1, max(1, int(max_transmitters)) + 1):
        modules = tuple(["solar_power_transmitter"] * n_tx + ["radiator"])
        parts = ("frame_orbital",) + modules
        mass = round(sum(module_mass_t(k, catalog) for k in parts), 3)
        gen = sum(_module_heat(k, catalog)[0] for k in parts)
        rej = sum(_module_heat(k, catalog)[1] for k in parts)
        plan = PayloadKitPlan(
            blueprint_name=blueprint_name,
            frame="frame_orbital",
            modules=modules,
            label=label,
            mass_t=mass,
            heat_gen_kw=round(gen, 2),
            heat_reject_kw=round(rej, 2),
            destination_node=destination_node,
            target_inc_deg=float(target_inc_deg),
            notes={"transmitters": n_tx},
        )
        if mass <= max_payload_t and plan.thermally_balanced:
            best = plan
    if best is None:
        raise ValueError(f"no power-sat configuration fits max_payload_t={max_payload_t}")
    return best


def _node_collision_risk(catalog: Optional[Mapping[str, Any]], node_id: str) -> Optional[float]:
    if not isinstance(catalog, Mapping):
        return None
    nodes = catalog.get("nodes")
    for n in as_entity_list(nodes, id_keys=("id",)):
        if str(n.get("id") or "") == node_id and n.get("collision_risk_pct") is not None:
            return float(n["collision_risk_pct"])
    return None


def select_payload_destination(
    spaceport: Union[Spaceport, Mapping[str, Any]],
    *,
    catalog: Optional[Mapping[str, Any]] = None,
    candidates: Iterable[str] = DIRECT_ASCENT_SHELLS,
    max_plane_change_ms: float = 150.0,
    risk_weight: float = 0.5,
    default_risk_pct: float = 50.0,
) -> Tuple[str, float, List[Dict[str, Any]]]:
    """Pick the direct-ascent shell maximizing ``coupling * (1 - risk_weight * collision_risk)``.

    Only shells inside the spaceport azimuth corridor with <= ``max_plane_change_ms`` plane-change
    cost are eligible. Returns ``(shell_id, inclination_deg, ranking)``; falls back to the cheapest
    reachable shell when none is eligible.
    """
    ranking: List[Dict[str, Any]] = []
    for shell_id in candidates:
        shell = EARTH_ORBITAL_SHELLS.get(shell_id)
        if shell is None:
            continue
        az = compute_launch_azimuth(spaceport, shell.inclination_deg)
        risk = _node_collision_risk(catalog, shell_id)
        risk_pct = default_risk_pct if risk is None else max(0.0, min(100.0, risk))
        coupling = SHELL_POWER_COUPLING.get(shell_id, 0.62)
        eligible = bool(az.corridor_feasible) and float(az.dv_plane_ms) <= max_plane_change_ms
        score = coupling * (1.0 - risk_weight * risk_pct / 100.0)
        ranking.append(
            {
                "shell_id": shell_id,
                "inclination_deg": float(shell.inclination_deg),
                "launch_azimuth_deg": round(float(az.launch_azimuth_deg), 3),
                "dv_plane_ms": round(float(az.dv_plane_ms), 2),
                "corridor_feasible": bool(az.corridor_feasible),
                "collision_risk_pct": round(risk_pct, 2),
                "coupling": coupling,
                "eligible": eligible,
                "score": round(score, 5) if eligible else -1.0,
                "effective_dv_cost_ms": round(float(az.effective_dv_cost_ms), 2),
            }
        )
    if not ranking:
        raise ValueError("no candidate shells")
    eligible_rows = [r for r in ranking if r["eligible"]]
    if eligible_rows:
        best = max(eligible_rows, key=lambda r: (r["score"], -r["dv_plane_ms"]))
    else:
        best = min(ranking, key=lambda r: (0 if r["corridor_feasible"] else 1, r["effective_dv_cost_ms"]))
    ranking.sort(key=lambda r: -r["score"])
    return str(best["shell_id"]), float(best["inclination_deg"]), ranking
