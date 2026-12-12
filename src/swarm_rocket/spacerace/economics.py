"""Space Race Net Economic Value (NEV), multi-stage blueprint optimizer, and market evaluator.

All physical propellant tables, dry-mass floors, nozzle backpressure equations,
StageSpec/FairingSpec/vacuum_only caps, 62% first-stage recovery rebuild discount,
NEV multipliers, AMM impact coefficients, elastic civilizational export curves,
50 bps uniform-price batch orderbook clearing, and sealed-bid RFP rules match
`/docs/physics` and `/docs/actions` verbatim.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Sequence, Tuple, Union

from .actions import (
    MASS_DRIVER_MAX_POD_TONNES_PER_MODULE,
    UtilityTariff,
    validate_utility_tariff,
)
from .astro import (
    BODY_ALIASES,
    G0_MS2,
    PLANETARY_BODIES,
    SIM_HOURS_PER_TICK,
    STANDARD_MATCH_TICKS,
    CatalogModule,
    CatalogRecipe,
    SpaceRaceCatalog,
    Spaceport,
    parse_catalog,
    sep_jet_power_thrust_kn,
)

# ---------------------------------------------------------------------------
# 1. Exact Constants from /docs/physics & /docs/actions
# ---------------------------------------------------------------------------

# NEV valuation constants (/docs/physics Section 6)
NEV_ACTIVE_OFF_EARTH_MULT: float = 1.10
NEV_WRECK_MULT: float = 0.05
WRECK_HEALTH_THRESHOLD: float = 0.05

# Infrastructure & recovery economics (/docs/actions Sections 4.3, 4.4, 4.6)
EARTH_PAD_COST_USD: float = 650_000.0
EARTH_DISH_COST_USD: float = 250_000.0
FIRST_STAGE_RECOVERY_DISCOUNT: float = 0.62
INSURANCE_PREMIUM_RATE: float = 0.08
INSURANCE_RUD_PAYOUT_RATE: float = 0.45

# Venture Credit (/docs/actions Section 4.6)
CREDIT_BASE_CEILING_USD: float = 1_000_000.0
CREDIT_POST_ORBIT_CEILING_USD: float = 2_500_000.0
CREDIT_ORIGINATION_FEE_RATE: float = 0.02
CREDIT_INTEREST_PER_TICK: float = 0.00015

# Market & AMM mechanics (/docs/physics Section 6 & /docs/actions Section 1, 4.6)
SPOT_MAX_DELTA_TONNES: float = 500.0
SPOT_ASK_MULT: float = 1.07  # 1 + bid_ask_spread / 2 = 1.07x mid
AMM_K_CHEMICAL_PROPELLANT: float = 0.00026
AMM_K_SPECIALTY: float = 0.0052
NON_EXPORT_SCRAP_HAIRCUT: float = 0.50
MACRO_DEMAND_ELASTICITY: float = 0.65
P2P_CLEARING_FEE_BPS: int = 50
P2P_CLEARING_FEE_RATE: float = P2P_CLEARING_FEE_BPS / 10_000.0
P2P_MAX_RESTING_ORDERS: int = 32
P2P_MAX_ORDER_QUANTITY_T: float = 500.0
RFP_MIN_BID_FRAC: float = 0.35
RFP_MAX_BID_FRAC: float = 1.00
RFP_PERFORMANCE_BOND_FRAC: float = 0.10

# Stage & parametric vehicle caps (/docs/actions Section 3 & 4.1)
STAGE1_MAX_PROP_T: float = 650.0
UPPER_STAGE_MAX_PROP_T: float = 320.0
XENON_STAGE_MAX_PROP_T: float = 240.0
STAGE1_MAX_THRUST_KN: float = 26_000.0
UPPER_STAGE_MAX_THRUST_KN: float = 12_000.0
MIN_NOZZLE_EXPANSION_RATIO: float = 8.0
MAX_NOZZLE_EXPANSION_RATIO: float = 120.0
EARTH_MAX_FAIRING_DIAMETER_M: float = 9.5
EARTH_MAX_CARGO_CAPACITY_T: float = 80.0
EARTH_MAX_SOLAR_AREA_M2: float = 300.0
EARTH_MAX_RADIATOR_AREA_M2: float = 220.0
DEFAULT_FAIRING_MAX_Q_PA: float = 52_000.0

CHEMICAL_PROPELLANT_COMMODITIES = frozenset({"lox", "lh2", "rp1", "lch4"})
VACUUM_ONLY_PROPELLANTS = frozenset({"lh2_ntp", "xenon_hall"})
VACUUM_ONLY_MODULES = frozenset({"frame_shipyard", "nuclear_core", "ntp_thruster", "ion_thruster"})

# Cryo boiling points (K) & latent heats (kWh/t) (/docs/physics Section 5)
CRYO_BOIL_TEMP_K: Dict[str, float] = {"lox": 90.2, "lh2": 20.3, "lch4": 111.6}
CRYO_LATENT_HEAT_KWH_PER_T: Dict[str, float] = {"lox": 59.2, "lh2": 123.9, "lch4": 141.7}


@dataclass(frozen=True)
class PropellantSpec:
    """Propellant chemistry specification matching /docs/physics Section 3 table."""

    name: str
    base_vac_isp_s: float
    tank_mass_frac: float
    lox_frac: float
    fuel_commodity: str
    vacuum_only: bool
    max_engine_count: int
    min_thrust_per_engine_kn: float
    max_thrust_per_engine_kn: float
    min_prop_t: float
    max_stage1_prop_t: float
    max_upper_prop_t: float
    stage_cost_per_dry_t_usd: float


PROPELLANT_SPECS: Dict[str, PropellantSpec] = {
    "kerolox": PropellantSpec(
        name="kerolox",
        base_vac_isp_s=342.0,
        tank_mass_frac=0.042,
        lox_frac=0.720,
        fuel_commodity="rp1",
        vacuum_only=False,
        max_engine_count=33,
        min_thrust_per_engine_kn=0.05,
        max_thrust_per_engine_kn=5_000.0,
        min_prop_t=0.1,
        max_stage1_prop_t=650.0,
        max_upper_prop_t=320.0,
        stage_cost_per_dry_t_usd=36_000.0,
    ),
    "methalox": PropellantSpec(
        name="methalox",
        base_vac_isp_s=378.0,
        tank_mass_frac=0.048,
        lox_frac=0.780,
        fuel_commodity="lch4",
        vacuum_only=False,
        max_engine_count=33,
        min_thrust_per_engine_kn=0.05,
        max_thrust_per_engine_kn=5_000.0,
        min_prop_t=0.1,
        max_stage1_prop_t=650.0,
        max_upper_prop_t=320.0,
        stage_cost_per_dry_t_usd=40_000.0,
    ),
    "hydrolox": PropellantSpec(
        name="hydrolox",
        base_vac_isp_s=455.0,
        tank_mass_frac=0.075,
        lox_frac=0.857,
        fuel_commodity="lh2",
        vacuum_only=False,
        max_engine_count=33,
        min_thrust_per_engine_kn=0.05,
        max_thrust_per_engine_kn=5_000.0,
        min_prop_t=0.1,
        max_stage1_prop_t=650.0,
        max_upper_prop_t=320.0,
        stage_cost_per_dry_t_usd=48_000.0,
    ),
    "lh2_ntp": PropellantSpec(
        name="lh2_ntp",
        base_vac_isp_s=880.0,
        tank_mass_frac=0.115,
        lox_frac=0.000,
        fuel_commodity="lh2",
        vacuum_only=True,
        max_engine_count=33,
        min_thrust_per_engine_kn=0.05,
        max_thrust_per_engine_kn=5_000.0,
        min_prop_t=0.1,
        max_stage1_prop_t=650.0,
        max_upper_prop_t=320.0,
        stage_cost_per_dry_t_usd=135_000.0,
    ),
    "xenon_hall": PropellantSpec(
        name="xenon_hall",
        base_vac_isp_s=2_900.0,
        tank_mass_frac=0.110,
        lox_frac=0.000,
        fuel_commodity="xenon",
        vacuum_only=True,
        max_engine_count=12,
        min_thrust_per_engine_kn=1e-4,
        max_thrust_per_engine_kn=0.05,
        min_prop_t=0.05,
        max_stage1_prop_t=240.0,
        max_upper_prop_t=240.0,
        stage_cost_per_dry_t_usd=160_000.0,
    ),
}

# Default Earth spot mid-prices ($/tonne) for offline planning when catalog not passed
DEFAULT_EARTH_SPOT_PRICES_USD: Dict[str, float] = {
    "regolith": 40.0,
    "water_ice": 250.0,
    "lox": 240.0,
    "rp1": 950.0,
    "lch4": 780.0,
    "lh2": 4_200.0,
    "xenon": 32_000.0,
    "metals": 3_200.0,
    "silicon": 4_500.0,
    "rare_earths": 14_000.0,
    "refined_rare": 58_500.0,
    "structural_parts": 12_000.0,
    "avionics": 65_000.0,
    "thorium_isotopes": 92_000.0,
    "pgms": 105_000.0,
    "zero_g_semiconductors": 137_700.0,
    "zblan_fiber": 175_000.0,
    "zero_g_biopharma": 241_800.0,
}


@dataclass(frozen=True)
class MacroDemandCurve:
    """Elastic civilizational Earth export demand curve (/docs/physics Section 6).

    P(Q_world) = P_base / (1.0 + 0.65 * (Q_world / Q_cap(tick)))
    """

    sector: str
    unit: str
    base_price_usd: float
    q_cap_start: float
    q_cap_end: float
    commodity_base_prices: Mapping[str, float] = field(default_factory=dict)

    def q_cap_at_tick(self, tick: float = 0.0) -> float:
        frac = max(0.0, min(1.0, float(tick) / float(STANDARD_MATCH_TICKS)))
        return self.q_cap_start + (self.q_cap_end - self.q_cap_start) * frac

    def price_at(
        self,
        q_world: float,
        *,
        q_cap: Optional[float] = None,
        tick: float = 0.0,
        commodity: Optional[str] = None,
    ) -> float:
        p0 = (
            float(self.commodity_base_prices[commodity])
            if (commodity is not None and commodity in self.commodity_base_prices)
            else self.base_price_usd
        )
        cap = float(q_cap) if (q_cap is not None and q_cap > 0.0) else self.q_cap_at_tick(tick)
        return p0 / (1.0 + MACRO_DEMAND_ELASTICITY * (max(0.0, float(q_world)) / max(1e-9, cap)))


MACRO_DEMAND_CURVES: Dict[str, MacroDemandCurve] = {
    "beamed_energy": MacroDemandCurve(
        sector="beamed_energy",
        unit="MWh/tick",
        base_price_usd=480.0,
        q_cap_start=115.0,
        q_cap_end=161.0,
    ),
    "orbital_compute": MacroDemandCurve(
        sector="orbital_compute",
        unit="PFLOP-tick",
        base_price_usd=620.0,
        q_cap_start=90.0,
        q_cap_end=128.0,
    ),
    "zero_g_manufacturing": MacroDemandCurve(
        sector="zero_g_manufacturing",
        unit="t",
        base_price_usd=175_000.0,
        q_cap_start=62.0,
        q_cap_end=223.0,
        commodity_base_prices={
            "zero_g_semiconductors": 137_700.0,
            "zblan_fiber": 175_000.0,
            "zero_g_biopharma": 241_800.0,
        },
    ),
    "rare_metals": MacroDemandCurve(
        sector="rare_metals",
        unit="t",
        base_price_usd=105_000.0,
        q_cap_start=135.0,
        q_cap_end=432.0,
        commodity_base_prices={
            "refined_rare": 58_500.0,
            "thorium_isotopes": 92_000.0,
            "pgms": 105_000.0,
        },
    ),
}

EXPORT_COMMODITY_TO_SECTOR: Dict[str, str] = {
    "zero_g_semiconductors": "zero_g_manufacturing",
    "zblan_fiber": "zero_g_manufacturing",
    "zero_g_biopharma": "zero_g_manufacturing",
    "refined_rare": "rare_metals",
    "thorium_isotopes": "rare_metals",
    "pgms": "rare_metals",
}


# ---------------------------------------------------------------------------
# 2. Exact Net Economic Value (NEV) & Venture Credit (/docs/physics Section 6)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AssetValuation:
    """Single company asset entry for exact NEV appraisal."""

    asset_id: str
    base_value_usd: float
    health: float = 1.0
    category: Literal[
        "off_earth_infra",
        "fleet",
        "stowed_kit",
        "recovered_booster",
        "secondary_earth_pad",
    ] = "off_earth_infra"


@dataclass(frozen=True)
class NEVBreakdown:
    """Exact Net Economic Value breakdown matching /docs/physics Section 6.

    NEV = Liquid Cash + Escrowed Cash
        + Appraised Active Off-Earth Infrastructure (1.10x active; <= 5% health wrecks 0.05x)
        + Active Fleets, Stowed Kits, Recovered Boosters & Secondary Earth Pads
        + Conservative Hub Stockpiles
        - Credit Debt
    """

    liquid_cash_usd: float
    escrowed_cash_usd: float
    off_earth_active_infra_usd: float
    off_earth_wreck_infra_usd: float
    appraised_off_earth_infrastructure_usd: float
    active_fleets_usd: float
    stowed_kits_usd: float
    recovered_boosters_usd: float
    secondary_earth_pads_usd: float
    conservative_hub_stockpiles_usd: float
    credit_debt_usd: float
    net_economic_value_usd: float


def appraise_off_earth_asset_usd(base_value_usd: float, health: float = 1.0) -> float:
    """Appraise a single off-Earth infrastructure asset: 1.10x if health > 0.05, else 0.05x."""
    val = max(0.0, float(base_value_usd))
    if float(health) <= WRECK_HEALTH_THRESHOLD:
        return val * NEV_WRECK_MULT
    return val * NEV_ACTIVE_OFF_EARTH_MULT


def compute_nev(
    *,
    liquid_cash_usd: float = 0.0,
    escrowed_cash_usd: float = 0.0,
    off_earth_infra: Sequence[AssetValuation] = (),
    fleets: Sequence[AssetValuation] = (),
    stowed_kits: Sequence[AssetValuation] = (),
    recovered_boosters: Sequence[AssetValuation] = (),
    secondary_earth_pads: Sequence[AssetValuation] = (),
    off_earth_active_base_usd: float = 0.0,
    off_earth_wreck_base_usd: float = 0.0,
    active_fleets_usd: float = 0.0,
    stowed_kits_usd: float = 0.0,
    recovered_boosters_usd: float = 0.0,
    secondary_earth_pads_usd: float = 0.0,
    conservative_hub_stockpiles_usd: float = 0.0,
    credit_debt_usd: float = 0.0,
) -> NEVBreakdown:
    """Compute exact Space Race Net Economic Value (NEV) from asset lists and/or scalars."""
    oe_active = max(0.0, float(off_earth_active_base_usd)) * NEV_ACTIVE_OFF_EARTH_MULT
    oe_wreck = max(0.0, float(off_earth_wreck_base_usd)) * NEV_WRECK_MULT

    for item in off_earth_infra:
        val = max(0.0, float(item.base_value_usd))
        if item.health <= WRECK_HEALTH_THRESHOLD:
            oe_wreck += val * NEV_WRECK_MULT
        else:
            oe_active += val * NEV_ACTIVE_OFF_EARTH_MULT

    fleets_val = max(0.0, float(active_fleets_usd))
    for item in fleets:
        val = max(0.0, float(item.base_value_usd))
        fleets_val += val * (NEV_WRECK_MULT if item.health <= WRECK_HEALTH_THRESHOLD else 1.0)

    kits_val = max(0.0, float(stowed_kits_usd)) + sum(max(0.0, float(k.base_value_usd)) for k in stowed_kits)
    boosters_val = max(0.0, float(recovered_boosters_usd)) + sum(
        max(0.0, float(b.base_value_usd)) for b in recovered_boosters
    )
    pads_val = max(0.0, float(secondary_earth_pads_usd)) + sum(
        max(0.0, float(p.base_value_usd)) for p in secondary_earth_pads
    )

    oe_total = oe_active + oe_wreck
    cash = float(liquid_cash_usd)
    escrow = max(0.0, float(escrowed_cash_usd))
    stockpiles = max(0.0, float(conservative_hub_stockpiles_usd))
    debt = max(0.0, float(credit_debt_usd))

    nev = cash + escrow + oe_total + fleets_val + kits_val + boosters_val + pads_val + stockpiles - debt
    return NEVBreakdown(
        liquid_cash_usd=cash,
        escrowed_cash_usd=escrow,
        off_earth_active_infra_usd=oe_active,
        off_earth_wreck_infra_usd=oe_wreck,
        appraised_off_earth_infrastructure_usd=oe_total,
        active_fleets_usd=fleets_val,
        stowed_kits_usd=kits_val,
        recovered_boosters_usd=boosters_val,
        secondary_earth_pads_usd=pads_val,
        conservative_hub_stockpiles_usd=stockpiles,
        credit_debt_usd=debt,
        net_economic_value_usd=nev,
    )


def compute_nev_from_state(
    company_state: Mapping[str, Any],
    *,
    spot_prices: Optional[Mapping[str, float]] = None,
    catalog: Optional[Union[Mapping[str, Any], SpaceRaceCatalog]] = None,
    conservative_stockpile_haircut: float = NON_EXPORT_SCRAP_HAIRCUT,
) -> NEVBreakdown:
    """Compute NEV directly from a /v1/company/state or /v1/company/telemetry payload."""
    if spot_prices is not None:
        prices = spot_prices
    elif catalog is not None:
        parsed_cat = catalog if isinstance(catalog, SpaceRaceCatalog) else parse_catalog(catalog)
        prices = {**DEFAULT_EARTH_SPOT_PRICES_USD, **parsed_cat.get_spot_prices("earth")}
    else:
        prices = DEFAULT_EARTH_SPOT_PRICES_USD
    cash = float(company_state.get("cash", company_state.get("cash_usd", 0.0)))
    escrow = float(company_state.get("escrowed_cash", company_state.get("escrowed_cash_usd", 0.0)))
    debt = float(company_state.get("credit_debt", company_state.get("credit_debt_usd", 0.0)))
    home_pad = str(company_state.get("home_spaceport_id", ""))

    oe_infra: List[AssetValuation] = []
    fleets: List[AssetValuation] = []
    for asm in company_state.get("assemblies", ()):
        if not isinstance(asm, Mapping):
            continue
        aid = str(asm.get("assembly_id", asm.get("id", "")))
        node_id = str(asm.get("node_id", ""))
        in_transit = bool(asm.get("in_transit", False))
        health = float(asm.get("health", 1.0))
        base_val = float(asm.get("appraised_value_usd", asm.get("build_cost_usd", 0.0)))
        is_earth = node_id.startswith("earth_") or node_id == "earth"
        is_fleet = in_transit or bool(asm.get("is_spacecraft", False)) or (
            str(asm.get("frame", "")) in ("frame_launcher", "frame_mobile")
        )
        if not is_earth and not is_fleet:
            oe_infra.append(AssetValuation(aid, base_val, health=health, category="off_earth_infra"))
        else:
            fleets.append(AssetValuation(aid, base_val, health=health, category="fleet"))

    kits: List[AssetValuation] = []
    for kit in company_state.get("kits", company_state.get("stowed_kits", ())):
        if isinstance(kit, Mapping):
            kits.append(
                AssetValuation(
                    str(kit.get("kit_id", kit.get("id", ""))),
                    float(kit.get("appraised_value_usd", kit.get("build_cost_usd", 0.0))),
                    category="stowed_kit",
                )
            )

    boosters: List[AssetValuation] = []
    for core in company_state.get("recovered_boosters", ()):
        if isinstance(core, Mapping):
            val = float(core.get("appraised_value_usd", 0.0))
            if val <= 0.0 and "stage1_build_cost_usd" in core:
                val = float(core["stage1_build_cost_usd"]) * FIRST_STAGE_RECOVERY_DISCOUNT
            boosters.append(
                AssetValuation(
                    str(core.get("id", core.get("blueprint_id", ""))),
                    val,
                    category="recovered_booster",
                )
            )

    sec_pads: List[AssetValuation] = []
    for pad in company_state.get("pads", company_state.get("earth_pads", ())):
        if isinstance(pad, Mapping):
            sp_id = str(pad.get("spaceport_id", pad.get("id", "")))
            if sp_id == home_pad and not bool(pad.get("include_home_pad", False)):
                continue
            has_dish = bool(pad.get("has_ground_dish", pad.get("with_ground_dish", False)))
            default_pad_val = EARTH_PAD_COST_USD + (EARTH_DISH_COST_USD if has_dish else 0.0)
            sec_pads.append(
                AssetValuation(
                    sp_id,
                    float(pad.get("appraised_value_usd", default_pad_val)),
                    category="secondary_earth_pad",
                )
            )

    stockpiles_usd = 0.0
    inventories = company_state.get("inventories", {})
    if isinstance(inventories, Mapping):
        for _node, inv in inventories.items():
            if not isinstance(inv, Mapping):
                continue
            for comm, qty in inv.items():
                q = max(0.0, float(qty))
                mid = float(prices.get(str(comm), 0.0))
                stockpiles_usd += q * mid * conservative_stockpile_haircut

    return compute_nev(
        liquid_cash_usd=cash,
        escrowed_cash_usd=escrow,
        off_earth_infra=oe_infra,
        fleets=fleets,
        stowed_kits=kits,
        recovered_boosters=boosters,
        secondary_earth_pads=sec_pads,
        conservative_hub_stockpiles_usd=stockpiles_usd,
        credit_debt_usd=debt,
    )


def compute_venture_credit_cost(
    principal_usd: float,
    hold_ticks: int,
    *,
    reached_orbit: bool = False,
) -> Dict[str, Any]:
    """Evaluate exact Venture Credit ceiling, 2% origination fee, and 0.00015/tick interest."""
    p = max(0.0, float(principal_usd))
    ticks = max(0, int(hold_ticks))
    ceiling = CREDIT_POST_ORBIT_CEILING_USD if reached_orbit else CREDIT_BASE_CEILING_USD
    origination = p * CREDIT_ORIGINATION_FEE_RATE
    interest = p * CREDIT_INTEREST_PER_TICK * ticks
    return {
        "principal_usd": p,
        "ceiling_usd": ceiling,
        "within_ceiling": p <= ceiling + 1e-6,
        "origination_fee_usd": origination,
        "interest_usd": interest,
        "total_financing_cost_usd": origination + interest,
        "net_proceeds_usd": p - origination,
    }


# ---------------------------------------------------------------------------
# 3. Stage Physics & Multi-Stage Blueprint Optimizer (/docs/physics + /actions)
# ---------------------------------------------------------------------------


def nozzle_isp_and_efficiency(
    propellant: str,
    nozzle_expansion_ratio: float,
    p_amb_pa: float = 0.0,
) -> Tuple[float, float, float]:
    """Exact nozzle backpressure & Isp model from /docs/physics Section 4.2.

    Returns `(isp_vac_s, eta_p, isp_eff_s)`.
    """
    if propellant not in PROPELLANT_SPECS:
        raise ValueError(f"Unknown propellant {propellant!r}; expected one of {sorted(PROPELLANT_SPECS)}")
    spec = PROPELLANT_SPECS[propellant]
    eps = max(MIN_NOZZLE_EXPANSION_RATIO, min(MAX_NOZZLE_EXPANSION_RATIO, float(nozzle_expansion_ratio)))
    eps_norm = max(0.0, min(1.0, math.log(eps / 8.0) / math.log(15.0)))
    isp_vac = spec.base_vac_isp_s * (0.91 + 0.13 * eps_norm)
    loss = max(0.0, min(0.72, (max(0.0, float(p_amb_pa)) / 101_325.0) * (0.045 + 0.0072 * eps)))
    eta_p = max(0.20, 1.0 - loss)
    return float(isp_vac), float(eta_p), float(isp_vac * eta_p)


def compute_stage_dry_mass_t(
    propellant: str,
    propellant_mass_t: float,
    engine_count: int,
    thrust_per_engine_kn: float,
    nozzle_expansion_ratio: float,
    *,
    reusable: bool = False,
    vacuum_built: bool = False,
) -> float:
    """Exact physical stage dry-mass floor (tonnes) from /docs/physics Section 3.

    m_dry = max(0.6, m_prop * tank_mass_frac * (0.82 if vacuum_built else 1.0)
                     + m_engines + 0.004 * (eps - 8) + m_reusable + 0.45)
    """
    if propellant not in PROPELLANT_SPECS:
        raise ValueError(f"Unknown propellant {propellant!r}")
    spec = PROPELLANT_SPECS[propellant]
    m_prop = float(propellant_mass_t)
    n_eng = int(engine_count)
    f_total_kn = n_eng * float(thrust_per_engine_kn)
    eps = float(nozzle_expansion_ratio)

    if propellant == "lh2_ntp":
        m_engines = 3.2 + f_total_kn / 95.0
    elif propellant == "xenon_hall":
        m_engines = 0.8 + 0.45 * f_total_kn
    else:
        m_engines = max(f_total_kn / 1_150.0, 0.08 * n_eng)

    m_reusable = min(4.5, 0.6 + 0.012 * m_prop) if reusable else 0.0
    tank_factor = 0.82 if vacuum_built else 1.0
    raw = m_prop * spec.tank_mass_frac * tank_factor + m_engines + 0.004 * (eps - 8.0) + m_reusable + 0.45
    return float(max(0.6, raw))


def compute_propellant_split(propellant: str, propellant_mass_t: float) -> Dict[str, float]:
    """Return exact stoichiometric commodity breakdown (tonnes) for a stage."""
    if propellant not in PROPELLANT_SPECS:
        raise ValueError(f"Unknown propellant {propellant!r}")
    spec = PROPELLANT_SPECS[propellant]
    m = max(0.0, float(propellant_mass_t))
    out: Dict[str, float] = {}
    if spec.lox_frac > 0.0:
        out["lox"] = round(m * spec.lox_frac, 6)
    fuel_qty = m * (1.0 - spec.lox_frac)
    if fuel_qty > 0.0:
        out[spec.fuel_commodity] = round(fuel_qty, 6)
    return out


def radiator_rejection_kw(
    p_rad_cap_kw: float,
    t_bus_k: float = 320.0,
    t_sink_k: float = 200.0,
) -> float:
    """Stefan-Boltzmann T^4 thermal radiator rejection matching /docs/physics Section 5.

    Q_rad = P_rad_cap * louver(T_bus) * (T_bus^4 - T_sink^4) / 9.190e9
    with louver = clamp((T_bus - 268) / 18, 0.045, 1.0).
    """
    louver = max(0.045, min(1.0, (float(t_bus_k) - 268.0) / 18.0))
    return float(max(0.0, float(p_rad_cap_kw)) * louver * (float(t_bus_k) ** 4 - float(t_sink_k) ** 4) / 9.190e9)


def carnot_zbo_power_kw(
    commodity: Literal["lox", "lh2", "lch4"],
    q_leak_kw: float,
    t_hot_k: float = 300.0,
) -> Tuple[float, float]:
    """Second-Law Carnot ZBO cryocooler COP and electrical draw (/docs/physics Sec. 5).

    Returns `(cop, p_zbo_elec_kw)`.
    """
    if commodity not in CRYO_BOIL_TEMP_K:
        raise ValueError(f"Cryo commodity must be one of {sorted(CRYO_BOIL_TEMP_K)}, got {commodity!r}")
    t_boil = CRYO_BOIL_TEMP_K[commodity]
    cop = max(0.005, min(1.20, 0.28 * t_boil / max(15.0, float(t_hot_k) - t_boil)))
    p_elec = max(0.0, float(q_leak_kw)) / cop
    return float(cop), float(p_elec)


@dataclass(frozen=True)
class DesignedStage:
    """Single Space Race parametric stage specification + engineering breakdown."""

    stage_index: int
    name: str
    propellant: str
    propellant_mass_t: float
    usable_propellant_t: float
    recovery_reserve_t: float
    dry_mass_t: float
    engine_count: int
    thrust_per_engine_kn: float
    total_thrust_vac_kn: float
    nozzle_expansion_ratio: float
    reusable: bool
    isp_vac_s: float
    isp_eff_s: float
    twr_initial: float
    m0_t: float
    mf_t: float
    delta_v_ms: float
    stage_build_cost_usd: float
    propellant_cost_usd: float
    propellant_split_t: Mapping[str, float]

    def to_stage_spec_dict(self) -> Dict[str, Any]:
        """Return exact StageSpec JSON dict matching /docs/actions Section 3."""
        return {
            "name": self.name,
            "propellant": self.propellant,
            "propellant_mass_t": round(self.propellant_mass_t, 3),
            "engine_count": int(self.engine_count),
            "thrust_per_engine_kn": round(self.thrust_per_engine_kn, 4),
            "nozzle_expansion_ratio": round(self.nozzle_expansion_ratio, 2),
            "reusable": bool(self.reusable),
            "dry_mass_t": 0.0,  # Let server enforce exact physical dry-mass floor
        }


@dataclass(frozen=True)
class VehicleBlueprintDesign:
    """Optimized multi-stage Space Race vehicle blueprint with NEV/reuse economics."""

    feasible: bool
    name: str
    frame: str
    mission_regime: str
    vacuum_only: bool
    stages: Tuple[DesignedStage, ...]
    fairing: Optional[Dict[str, float]]
    heatshield: Optional[Dict[str, Any]]
    modules: Tuple[str, ...]
    cargo_capacity_t: float
    solar_area_m2: float
    radiator_area_m2: float
    wet_mass_t: float
    dry_mass_t: float
    total_propellant_t: float
    propellant_totals_t: Mapping[str, float]
    total_delta_v_ms: float
    required_delta_v_ms: float
    first_stage_reusable: bool
    initial_build_cost_usd: float
    recovered_rebuild_cost_usd: float
    first_stage_recovery_savings_usd: float
    propellant_cost_per_flight_usd: float
    amortized_cost_per_flight_usd: float
    cost_per_kg_payload_usd: float
    solve_time_ms: float
    candidates_evaluated: int
    reason: str = "ok"

    def to_action_dict(self) -> Dict[str, Any]:
        """Emit strict deny_unknown_fields `design_parametric_vehicle` action dict."""
        payload: Dict[str, Any] = {
            "kind": "design_parametric_vehicle",
            "name": self.name,
            "frame": self.frame,
            "stages": [s.to_stage_spec_dict() for s in self.stages],
            "solar_area_m2": round(self.solar_area_m2, 2),
            "radiator_area_m2": round(self.radiator_area_m2, 2),
            "cargo_capacity_t": round(self.cargo_capacity_t, 3),
            "vacuum_only": bool(self.vacuum_only),
        }
        if self.fairing is not None:
            payload["fairing"] = dict(self.fairing)
        if self.heatshield is not None:
            payload["heatshield"] = dict(self.heatshield)
        if self.modules:
            payload["modules"] = list(self.modules)
        return payload


def _infer_vacuum_only(
    *,
    frame: str,
    stage_propellants: Sequence[str],
    modules: Sequence[str],
    cargo_capacity_t: float,
    solar_area_m2: float,
    radiator_area_m2: float,
    explicit_vacuum_only: bool = False,
) -> bool:
    """Exact /docs/actions Section 4.1 vacuum_only enforcement rule."""
    if explicit_vacuum_only:
        return True
    if frame == "frame_shipyard":
        return True
    if cargo_capacity_t > EARTH_MAX_CARGO_CAPACITY_T:
        return True
    if solar_area_m2 > EARTH_MAX_SOLAR_AREA_M2:
        return True
    if radiator_area_m2 > EARTH_MAX_RADIATOR_AREA_M2:
        return True
    if any(p in VACUUM_ONLY_PROPELLANTS for p in stage_propellants):
        return True
    if any(m in VACUUM_ONLY_MODULES for m in modules):
        return True
    return False


def _stage_engine_layout(
    propellant: str,
    required_thrust_vac_kn: float,
    stage_idx: int,
) -> Optional[Tuple[int, float]]:
    """Select legal (engine_count, thrust_per_engine_kn) within /docs/actions caps."""
    spec = PROPELLANT_SPECS[propellant]
    max_total = STAGE1_MAX_THRUST_KN if stage_idx == 0 else UPPER_STAGE_MAX_THRUST_KN
    if propellant == "xenon_hall":
        max_total = min(max_total, spec.max_engine_count * spec.max_thrust_per_engine_kn)
    if required_thrust_vac_kn > max_total + 1e-6:
        return None
    req = max(spec.min_thrust_per_engine_kn, required_thrust_vac_kn)

    if propellant == "xenon_hall":
        n_eng = max(1, min(spec.max_engine_count, int(math.ceil(req / spec.max_thrust_per_engine_kn))))
        t_per = max(spec.min_thrust_per_engine_kn, min(spec.max_thrust_per_engine_kn, req / n_eng))
        return n_eng, t_per

    # Preferred engine counts: 9/7/5/3/1 on booster, 1/2/3 on upper stages
    target_per_engine = 950.0 if (stage_idx == 0 and propellant != "lh2_ntp") else (500.0 if propellant != "lh2_ntp" else 220.0)
    n_eng = max(1, min(spec.max_engine_count, int(round(req / target_per_engine)) or 1))
    t_per = req / n_eng
    if t_per > spec.max_thrust_per_engine_kn:
        n_eng = int(math.ceil(req / spec.max_thrust_per_engine_kn))
        if n_eng > spec.max_engine_count:
            return None
        t_per = req / n_eng
    if t_per < spec.min_thrust_per_engine_kn:
        n_eng = 1
        t_per = spec.min_thrust_per_engine_kn
    return n_eng, t_per


def _size_single_stage(
    *,
    stage_idx: int,
    propellant: str,
    dv_ms: float,
    upper_mass_t: float,
    target_twr: float,
    g_local_ms2: float,
    eps: float,
    p_amb_avg_pa: float,
    p_amb_liftoff_pa: float,
    reusable: bool,
    recovery_reserve_frac: float,
    vacuum_built: bool,
) -> Optional[Tuple[float, float, int, float, float, float, float, float]]:
    """Fixed-point stage sizing solving exact dry-mass floor + Tsiolkovsky equation.

    Returns `(m_prop_t, m_dry_t, n_eng, thrust_per_kn, isp_vac, isp_eff, m0_t, reserve_t)`
    or None if physically infeasible / exceeds Space Race propellant or thrust caps.
    """
    spec = PROPELLANT_SPECS[propellant]
    isp_vac, _, isp_eff = nozzle_isp_and_efficiency(propellant, eps, p_amb_avg_pa)
    _, eta_liftoff, _ = nozzle_isp_and_efficiency(propellant, eps, p_amb_liftoff_pa)
    ve = isp_eff * G0_MS2
    if dv_ms <= 0.0:
        return None
    arg = dv_ms / ve
    if arg > 6.5:
        return None
    mass_ratio = math.exp(arg)  # m0 / (m0 - usable_prop)
    usable_frac_of_m0 = 1.0 - 1.0 / mass_ratio
    reserve_frac = recovery_reserve_frac if reusable else 0.0
    max_prop = spec.max_stage1_prop_t if stage_idx == 0 else spec.max_upper_prop_t

    # Fixed-point iteration on (m_prop, m_dry)
    m_dry = max(1.0, 0.10 * upper_mass_t)
    m_prop = max(spec.min_prop_t, upper_mass_t * (mass_ratio - 1.0))

    n_eng = 1
    thrust_per = spec.min_thrust_per_engine_kn
    m0 = upper_mass_t + m_dry + m_prop

    for _ in range(32):
        # m_prop = usable + reserve, reserve = reserve_frac * m_prop => usable = (1 - reserve_frac) * m_prop
        # usable = usable_frac_of_m0 * (upper_mass_t + m_dry + m_prop)
        denom = (1.0 - reserve_frac) - usable_frac_of_m0
        if denom <= 0.01:
            return None
        m_prop_new = (usable_frac_of_m0 * (upper_mass_t + m_dry)) / denom
        if m_prop_new < spec.min_prop_t:
            m_prop_new = spec.min_prop_t
        if m_prop_new > max_prop:
            return None

        m0_new = upper_mass_t + m_dry + m_prop_new
        # Required vacuum thrust to achieve target_twr at liftoff/ignition
        req_thrust_sl_kn = target_twr * m0_new * g_local_ms2
        req_thrust_vac_kn = req_thrust_sl_kn / max(0.20, eta_liftoff)
        layout = _stage_engine_layout(propellant, req_thrust_vac_kn, stage_idx)
        if layout is None:
            return None
        n_eng, thrust_per = layout
        m_dry_new = compute_stage_dry_mass_t(
            propellant,
            m_prop_new,
            n_eng,
            thrust_per,
            eps,
            reusable=reusable,
            vacuum_built=vacuum_built,
        )
        if abs(m_prop_new - m_prop) < 1e-4 and abs(m_dry_new - m_dry) < 1e-4:
            m_prop, m_dry = m_prop_new, m_dry_new
            m0 = upper_mass_t + m_dry + m_prop
            break
        m_prop = 0.6 * m_prop_new + 0.4 * m_prop
        m_dry = 0.6 * m_dry_new + 0.4 * m_dry
        m0 = upper_mass_t + m_dry + m_prop

    if m_prop > max_prop or m_prop < spec.min_prop_t:
        return None
    reserve_t = m_prop * reserve_frac
    usable_t = m_prop - reserve_t
    mf = m0 - usable_t
    if mf <= 0.0 or m0 <= mf:
        return None
    dv_check = isp_eff * G0_MS2 * math.log(m0 / mf)
    if dv_check + 1.0 < dv_ms:
        return None
    return m_prop, m_dry, n_eng, thrust_per, isp_vac, isp_eff, m0, reserve_t


def design_stage_blueprint(
    payload_mass_t: float,
    delta_v_req_ms: float,
    *,
    mission_regime: Literal["earth_ascent", "orbital_transfer", "deep_space", "lunar_lander"] = "earth_ascent",
    name: str = "sr-custom-vehicle",
    frame: str = "frame_launcher",
    stage_counts: Sequence[int] = (1, 2, 3),
    allow_reusable_stage1: bool = True,
    expected_reuses: int = 5,
    recovery_probability: float = 0.90,
    recovery_propellant_reserve_frac: float = 0.08,
    vacuum_built: bool = False,
    spaceport: Optional[Union[Spaceport, Mapping[str, Any]]] = None,
    spot_prices: Optional[Mapping[str, float]] = None,
    fairing_diameter_m: Optional[float] = None,
    fairing_length_m: Optional[float] = None,
    max_q_pa: float = DEFAULT_FAIRING_MAX_Q_PA,
    heatshield: Optional[Mapping[str, Any]] = None,
    modules: Sequence[str] = (),
    solar_area_m2: Optional[float] = None,
    radiator_area_m2: Optional[float] = None,
    allowed_propellants: Optional[Sequence[str]] = None,
    objective: Literal["min_amortized_cost", "min_initial_cost", "min_mass"] = "min_amortized_cost",
    insured: bool = False,
    local_gravity_ms2: Optional[float] = None,
) -> VehicleBlueprintDesign:
    """Optimize a multi-stage Space Race vehicle blueprint across engines, propellants, fairings & radiators.

    Enforces exact `/docs/physics` dry-mass floors, nozzle backpressure, vacuum-only gates
    (`lh2_ntp`, `xenon_hall`, oversized cargo/solar/radiators), Space Race stage caps,
    spaceport cost multipliers, and the exact 62% first-stage recovery rebuild discount.
    """
    t0 = time.perf_counter()
    if payload_mass_t <= 0.0:
        raise ValueError(f"payload_mass_t must be > 0, got {payload_mass_t}")
    if delta_v_req_ms <= 0.0:
        raise ValueError(f"delta_v_req_ms must be > 0, got {delta_v_req_ms}")

    is_earth_ascent = mission_regime == "earth_ascent"
    is_vacuum_mission = mission_regime in ("orbital_transfer", "deep_space") or vacuum_built
    prices = spot_prices if spot_prices is not None else DEFAULT_EARTH_SPOT_PRICES_USD

    if spaceport is not None:
        sp = spaceport if isinstance(spaceport, Spaceport) else Spaceport.from_dict(spaceport)
        mfg_mult = sp.manufacturing_cost_mult
        prop_mult = sp.propellant_cost_mult
    else:
        mfg_mult = 1.0
        prop_mult = 1.0

    if local_gravity_ms2 is not None:
        g_local = float(local_gravity_ms2)
    elif mission_regime == "lunar_lander":
        g_local = 1.625
    else:
        g_local = G0_MS2

    # Fairing sizing for atmospheric ascent
    fairing_dict: Optional[Dict[str, float]] = None
    fairing_mass_t = 0.0
    if is_earth_ascent:
        f_diam = float(fairing_diameter_m) if fairing_diameter_m is not None else min(
            EARTH_MAX_FAIRING_DIAMETER_M, max(3.6, 3.2 + 0.12 * payload_mass_t)
        )
        if f_diam > EARTH_MAX_FAIRING_DIAMETER_M:
            raise ValueError(
                f"Earth fairing diameter_m ({f_diam}) exceeds max {EARTH_MAX_FAIRING_DIAMETER_M} m"
            )
        f_len = float(fairing_length_m) if fairing_length_m is not None else max(9.0, 2.5 * f_diam)
        fairing_mass_t = max(0.8, 0.022 * f_diam * f_len)
        fairing_dict = {
            "diameter_m": round(f_diam, 2),
            "length_m": round(f_len, 2),
            "mass_t": round(fairing_mass_t, 3),
            "max_q_pa": float(max_q_pa),
        }

    hs_dict: Optional[Dict[str, Any]] = dict(heatshield) if heatshield is not None else None
    hs_mass_t = float(hs_dict.get("ablator_mass_t", 0.0)) if hs_dict is not None else 0.0

    # Candidate propellants per stage
    if allowed_propellants is not None:
        prop_pool = [p for p in allowed_propellants if p in PROPELLANT_SPECS]
    elif is_earth_ascent:
        prop_pool = ["kerolox", "methalox", "hydrolox"]
    elif mission_regime == "lunar_lander":
        prop_pool = ["methalox", "hydrolox"]
    else:
        prop_pool = ["methalox", "hydrolox", "lh2_ntp", "xenon_hall"]

    # Enforce atmospheric vacuum-only gate: Earth launch stage 1 cannot use vacuum-only propulsion
    # and Earth-launched non-vacuum-only vehicles cannot carry vacuum-only stages at all.
    def _eligible_props(stage_idx: int) -> List[str]:
        if is_earth_ascent and not vacuum_built:
            return [p for p in prop_pool if not PROPELLANT_SPECS[p].vacuum_only]
        if mission_regime == "lunar_lander":
            return [p for p in prop_pool if p != "xenon_hall"]
        if stage_idx == 0 and is_earth_ascent:
            return [p for p in prop_pool if not PROPELLANT_SPECS[p].vacuum_only]
        return list(prop_pool)

    # Candidate delta-v split templates per stage count
    dv_splits_by_n: Dict[int, List[Tuple[float, ...]]] = {
        1: [(1.0,)],
        2: [(0.34, 0.66), (0.40, 0.60), (0.46, 0.54), (0.52, 0.48)],
        3: [(0.28, 0.36, 0.36), (0.34, 0.36, 0.30), (0.40, 0.35, 0.25)],
    }

    reusable_options = [False, True] if (allow_reusable_stage1 and is_earth_ascent) else [False]
    if allow_reusable_stage1 and not is_earth_ascent:
        reusable_options = [False, True]

    best_score = float("inf")
    best_design: Optional[VehicleBlueprintDesign] = None
    candidates_evaluated = 0

    for n_stages in stage_counts:
        if n_stages not in dv_splits_by_n:
            continue
        stage_pools = [_eligible_props(k) for k in range(n_stages)]
        if any(not pool for pool in stage_pools):
            continue

        # Generate monotonically non-decreasing Isp combos (prune dominated combinations)
        combos: List[Tuple[str, ...]] = [()]
        for k in range(n_stages):
            nxt: List[Tuple[str, ...]] = []
            for pref in combos:
                for p in stage_pools[k]:
                    if pref and PROPELLANT_SPECS[p].base_vac_isp_s < 0.95 * PROPELLANT_SPECS[pref[-1]].base_vac_isp_s:
                        continue
                    nxt.append(pref + (p,))
            combos = nxt

        for combo in combos:
            has_sep = any(p == "xenon_hall" for p in combo)
            has_ntp = any(p == "lh2_ntp" for p in combo)

            # Determine solar & radiator areas respecting Earth caps when not vacuum-only
            if solar_area_m2 is not None:
                sol_area = float(solar_area_m2)
            elif has_sep:
                sol_area = 420.0  # High-power solar array for SEP (~120 kWe at 1 AU)
            elif is_earth_ascent:
                sol_area = min(EARTH_MAX_SOLAR_AREA_M2, max(12.0, 0.8 * payload_mass_t))
            else:
                sol_area = max(24.0, 1.2 * payload_mass_t)

            if radiator_area_m2 is not None:
                rad_area = float(radiator_area_m2)
            elif has_ntp:
                rad_area = 260.0  # High-capacity nuclear thermal cooldown radiator
            elif has_sep:
                rad_area = 180.0  # Reject 35% SEP PPU waste heat
            elif is_earth_ascent:
                rad_area = min(EARTH_MAX_RADIATOR_AREA_M2, max(10.0, 0.7 * payload_mass_t))
            else:
                rad_area = max(20.0, 1.0 * payload_mass_t)

            vac_only = _infer_vacuum_only(
                frame=frame,
                stage_propellants=combo,
                modules=modules,
                cargo_capacity_t=payload_mass_t,
                solar_area_m2=sol_area,
                radiator_area_m2=rad_area,
                explicit_vacuum_only=vacuum_built and is_vacuum_mission,
            )
            # Earth surface launches CANNOT be vacuum_only!
            if is_earth_ascent and vac_only:
                continue

            # Extra bus mass from solar + radiator panels
            bus_overhead_t = 0.008 * sol_area + 0.012 * rad_area

            for s1_reusable in reusable_options:
                if s1_reusable and combo[0] in VACUUM_ONLY_PROPELLANTS:
                    continue
                for split in dv_splits_by_n[n_stages]:
                    candidates_evaluated += 1
                    upper_mass = float(payload_mass_t) + hs_mass_t + bus_overhead_t
                    sized_rev: List[DesignedStage] = []
                    feasible = True

                    for k in range(n_stages - 1, -1, -1):
                        prop_k = combo[k]
                        dv_k = delta_v_req_ms * split[k]
                        is_s1 = k == 0
                        reus_k = bool(s1_reusable and is_s1)

                        # Choose nozzle expansion ratio & ambient pressure per stage
                        if is_earth_ascent and is_s1:
                            eps_k = 18.0
                            p_liftoff = 101_325.0
                            p_avg = 32_000.0  # Effective ascent-averaged backpressure
                            twr_k = 1.28
                        elif prop_k == "xenon_hall":
                            eps_k = 100.0
                            p_liftoff = 0.0
                            p_avg = 0.0
                            # SEP is thrust-capped at <= 0.05 kN/engine (<= 0.6 kN total)
                            twr_k = 0.00025
                        elif prop_k == "lh2_ntp":
                            eps_k = 100.0
                            p_liftoff = 0.0
                            p_avg = 0.0
                            twr_k = 0.35
                        elif mission_regime == "lunar_lander":
                            eps_k = 80.0
                            p_liftoff = 0.0
                            p_avg = 0.0
                            twr_k = 2.2 if is_s1 else 1.4
                        else:
                            eps_k = 82.0
                            p_liftoff = 0.0
                            p_avg = 0.0
                            twr_k = 0.65 if is_s1 else 0.55

                        # Fairing rides on lower stages, jettisoned during upper stage ascent
                        stage_upper = upper_mass + (fairing_mass_t if (is_earth_ascent and k == n_stages - 1) else 0.0)
                        sized = _size_single_stage(
                            stage_idx=k,
                            propellant=prop_k,
                            dv_ms=dv_k,
                            upper_mass_t=stage_upper,
                            target_twr=twr_k,
                            g_local_ms2=g_local,
                            eps=eps_k,
                            p_amb_avg_pa=p_avg,
                            p_amb_liftoff_pa=p_liftoff,
                            reusable=reus_k,
                            recovery_reserve_frac=recovery_propellant_reserve_frac if (is_earth_ascent and reus_k) else 0.0,
                            vacuum_built=vacuum_built,
                        )
                        if sized is None:
                            feasible = False
                            break

                        m_prop_k, m_dry_k, n_eng_k, t_per_k, isp_vac_k, isp_eff_k, m0_k, res_k = sized

                        # For SEP, enforce jet-power thrust cap against solar array power (~0.30 kWe/m^2 at 1 AU)
                        # and recompute exact dry-mass floor & actual TWR so physics remains 100% consistent.
                        if prop_k == "xenon_hall":
                            p_avail_kw = sol_area * 0.30
                            f_cap_kn = sep_jet_power_thrust_kn(p_avail_kw, isp_vac_k)
                            if n_eng_k * t_per_k > f_cap_kn:
                                spec_sep = PROPELLANT_SPECS[prop_k]
                                n_eng_k = max(
                                    1,
                                    min(spec_sep.max_engine_count, int(math.ceil(f_cap_kn / spec_sep.max_thrust_per_engine_kn))),
                                )
                                t_per_k = max(
                                    spec_sep.min_thrust_per_engine_kn,
                                    min(spec_sep.max_thrust_per_engine_kn, f_cap_kn / n_eng_k),
                                )
                                m_dry_k = compute_stage_dry_mass_t(
                                    prop_k,
                                    m_prop_k,
                                    n_eng_k,
                                    t_per_k,
                                    eps_k,
                                    reusable=reus_k,
                                    vacuum_built=vacuum_built,
                                )
                                m0_k = stage_upper + m_dry_k + m_prop_k

                        split_map = compute_propellant_split(prop_k, m_prop_k)
                        prop_cost_k = sum(
                            qty * float(prices.get(comm, 0.0)) * SPOT_ASK_MULT * prop_mult
                            for comm, qty in split_map.items()
                        )
                        # Hardware build cost scaled by dry mass, engine count, reusability, and spaceport mfg_mult
                        spec_k = PROPELLANT_SPECS[prop_k]
                        raw_hw_cost = (
                            m_dry_k * spec_k.stage_cost_per_dry_t_usd
                            + n_eng_k * (42_000.0 if not spec_k.vacuum_only else 110_000.0)
                            + (165_000.0 if reus_k else 0.0)
                        )
                        stage_build_cost_k = raw_hw_cost * (1.0 if vacuum_built else mfg_mult)
                        usable_k = m_prop_k - res_k
                        mf_k = m0_k - usable_k
                        dv_actual_k = isp_eff_k * G0_MS2 * math.log(m0_k / mf_k)
                        _, eta_lo, _ = nozzle_isp_and_efficiency(prop_k, eps_k, p_liftoff)
                        twr_actual_k = (n_eng_k * t_per_k * eta_lo) / max(1e-6, m0_k * g_local)

                        sized_rev.append(
                            DesignedStage(
                                stage_index=k,
                                name=f"{'Booster' if is_s1 else 'Upper'}-S{k + 1}",
                                propellant=prop_k,
                                propellant_mass_t=m_prop_k,
                                usable_propellant_t=usable_k,
                                recovery_reserve_t=res_k,
                                dry_mass_t=m_dry_k,
                                engine_count=n_eng_k,
                                thrust_per_engine_kn=t_per_k,
                                total_thrust_vac_kn=n_eng_k * t_per_k,
                                nozzle_expansion_ratio=eps_k,
                                reusable=reus_k,
                                isp_vac_s=isp_vac_k,
                                isp_eff_s=isp_eff_k,
                                twr_initial=twr_actual_k,
                                m0_t=m0_k,
                                mf_t=mf_k,
                                delta_v_ms=dv_actual_k,
                                stage_build_cost_usd=stage_build_cost_k,
                                propellant_cost_usd=prop_cost_k,
                                propellant_split_t=split_map,
                            )
                        )
                        upper_mass = m0_k

                    if not feasible:
                        continue

                    stages_ordered = tuple(reversed(sized_rev))
                    bus_cost = (
                        (fairing_mass_t * 35_000.0 + hs_mass_t * 55_000.0 + sol_area * 1_200.0 + rad_area * 950.0)
                        * (1.0 if vacuum_built else mfg_mult)
                    )
                    initial_build = sum(s.stage_build_cost_usd for s in stages_ordered) + bus_cost
                    s1_cost = stages_ordered[0].stage_build_cost_usd
                    s1_discount = s1_cost * FIRST_STAGE_RECOVERY_DISCOUNT if s1_reusable else 0.0
                    recovered_rebuild = initial_build - s1_discount
                    prop_cost_total = sum(s.propellant_cost_usd for s in stages_ordered)

                    n_flights = max(1, int(expected_reuses))
                    p_rec = max(0.0, min(1.0, float(recovery_probability))) if s1_reusable else 0.0
                    # Flight 1 pays full initial_build; flights 2..N pay recovered_rebuild w.p. p_rec else initial_build
                    expected_hw_per_flight = (
                        initial_build
                        + (n_flights - 1) * (p_rec * recovered_rebuild + (1.0 - p_rec) * initial_build)
                    ) / float(n_flights)
                    ins_cost = (initial_build * INSURANCE_PREMIUM_RATE) if insured else 0.0
                    amortized_flight = expected_hw_per_flight + prop_cost_total + ins_cost

                    wet_mass = stages_ordered[0].m0_t
                    dry_mass_tot = sum(s.dry_mass_t for s in stages_ordered) + fairing_mass_t + hs_mass_t + bus_overhead_t
                    prop_tot = sum(s.propellant_mass_t for s in stages_ordered)
                    dv_tot = sum(s.delta_v_ms for s in stages_ordered)

                    if objective == "min_mass":
                        score = wet_mass
                    elif objective == "min_initial_cost":
                        score = initial_build + prop_cost_total
                    else:
                        score = amortized_flight

                    if score < best_score:
                        best_score = score
                        prop_totals: Dict[str, float] = {}
                        for st in stages_ordered:
                            for comm, qty in st.propellant_split_t.items():
                                prop_totals[comm] = round(prop_totals.get(comm, 0.0) + qty, 6)

                        best_design = VehicleBlueprintDesign(
                            feasible=True,
                            name=name,
                            frame=frame,
                            mission_regime=mission_regime,
                            vacuum_only=vac_only,
                            stages=stages_ordered,
                            fairing=fairing_dict,
                            heatshield=hs_dict,
                            modules=tuple(modules),
                            cargo_capacity_t=float(payload_mass_t),
                            solar_area_m2=sol_area,
                            radiator_area_m2=rad_area,
                            wet_mass_t=wet_mass,
                            dry_mass_t=dry_mass_tot,
                            total_propellant_t=prop_tot,
                            propellant_totals_t=prop_totals,
                            total_delta_v_ms=dv_tot,
                            required_delta_v_ms=float(delta_v_req_ms),
                            first_stage_reusable=bool(s1_reusable),
                            initial_build_cost_usd=initial_build,
                            recovered_rebuild_cost_usd=recovered_rebuild,
                            first_stage_recovery_savings_usd=s1_discount,
                            propellant_cost_per_flight_usd=prop_cost_total,
                            amortized_cost_per_flight_usd=amortized_flight,
                            cost_per_kg_payload_usd=amortized_flight / (payload_mass_t * 1_000.0),
                            solve_time_ms=(time.perf_counter() - t0) * 1_000.0,
                            candidates_evaluated=candidates_evaluated,
                            reason="ok",
                        )

    elapsed_ms = (time.perf_counter() - t0) * 1_000.0
    if best_design is None:
        return VehicleBlueprintDesign(
            feasible=False,
            name=name,
            frame=frame,
            mission_regime=mission_regime,
            vacuum_only=bool(vacuum_built),
            stages=(),
            fairing=fairing_dict,
            heatshield=hs_dict,
            modules=tuple(modules),
            cargo_capacity_t=float(payload_mass_t),
            solar_area_m2=float(solar_area_m2 or 0.0),
            radiator_area_m2=float(radiator_area_m2 or 0.0),
            wet_mass_t=float("inf"),
            dry_mass_t=float("inf"),
            total_propellant_t=float("inf"),
            propellant_totals_t={},
            total_delta_v_ms=0.0,
            required_delta_v_ms=float(delta_v_req_ms),
            first_stage_reusable=False,
            initial_build_cost_usd=float("inf"),
            recovered_rebuild_cost_usd=float("inf"),
            first_stage_recovery_savings_usd=0.0,
            propellant_cost_per_flight_usd=float("inf"),
            amortized_cost_per_flight_usd=float("inf"),
            cost_per_kg_payload_usd=float("inf"),
            solve_time_ms=elapsed_ms,
            candidates_evaluated=candidates_evaluated,
            reason="no_feasible_stage_configuration_within_caps",
        )

    return VehicleBlueprintDesign(
        feasible=best_design.feasible,
        name=best_design.name,
        frame=best_design.frame,
        mission_regime=best_design.mission_regime,
        vacuum_only=best_design.vacuum_only,
        stages=best_design.stages,
        fairing=best_design.fairing,
        heatshield=best_design.heatshield,
        modules=best_design.modules,
        cargo_capacity_t=best_design.cargo_capacity_t,
        solar_area_m2=best_design.solar_area_m2,
        radiator_area_m2=best_design.radiator_area_m2,
        wet_mass_t=best_design.wet_mass_t,
        dry_mass_t=best_design.dry_mass_t,
        total_propellant_t=best_design.total_propellant_t,
        propellant_totals_t=best_design.propellant_totals_t,
        total_delta_v_ms=best_design.total_delta_v_ms,
        required_delta_v_ms=best_design.required_delta_v_ms,
        first_stage_reusable=best_design.first_stage_reusable,
        initial_build_cost_usd=best_design.initial_build_cost_usd,
        recovered_rebuild_cost_usd=best_design.recovered_rebuild_cost_usd,
        first_stage_recovery_savings_usd=best_design.first_stage_recovery_savings_usd,
        propellant_cost_per_flight_usd=best_design.propellant_cost_per_flight_usd,
        amortized_cost_per_flight_usd=best_design.amortized_cost_per_flight_usd,
        cost_per_kg_payload_usd=best_design.cost_per_kg_payload_usd,
        solve_time_ms=elapsed_ms,
        candidates_evaluated=candidates_evaluated,
        reason="ok",
    )


# ---------------------------------------------------------------------------
# 4. Market Pricing, Orderbook Clearing & Opportunity Ranking (/docs/physics Sec. 6)
# ---------------------------------------------------------------------------


def amm_impact_k(commodity: str) -> float:
    """Exact exponential AMM impact coefficient k from /docs/physics Section 6."""
    if commodity in CHEMICAL_PROPELLANT_COMMODITIES or commodity in ("water_ice", "regolith"):
        return AMM_K_CHEMICAL_PROPELLANT
    return AMM_K_SPECIALTY


def macro_export_price(
    sector_or_commodity: str,
    q_world: float = 0.0,
    *,
    q_cap: Optional[float] = None,
    tick: float = 0.0,
) -> float:
    """Exact elastic civilizational demand curve P(Q_world) = P_base / (1 + 0.65 * Q_world / Q_cap)."""
    if sector_or_commodity in MACRO_DEMAND_CURVES:
        curve = MACRO_DEMAND_CURVES[sector_or_commodity]
        return curve.price_at(q_world, q_cap=q_cap, tick=tick)
    if sector_or_commodity in EXPORT_COMMODITY_TO_SECTOR:
        sector = EXPORT_COMMODITY_TO_SECTOR[sector_or_commodity]
        curve = MACRO_DEMAND_CURVES[sector]
        return curve.price_at(q_world, q_cap=q_cap, tick=tick, commodity=sector_or_commodity)
    raise ValueError(f"Unknown macro export sector or commodity: {sector_or_commodity!r}")


@dataclass(frozen=True)
class SpotQuote:
    """Path-independent terrestrial spot_trade price quote."""

    commodity: str
    delta_tonnes: float
    mid_price_usd: float
    effective_unit_price_usd: float
    total_cashflow_usd: float  # negative for buys (cash outflow), positive for sells (revenue)
    amm_multiplier: float
    regional_multiplier: float
    pricing_regime: Literal["earth_buy_amm", "macro_export_curve", "earth_scrap_haircut"]


def quote_spot_trade(
    commodity: str,
    delta_tonnes: float,
    mid_price_usd: Optional[float] = None,
    *,
    spaceport: Optional[Union[Spaceport, Mapping[str, Any]]] = None,
    pool_q_tonnes: float = 0.0,
    is_export_provenance: bool = False,
    macro_q_world: float = 0.0,
    macro_q_cap: Optional[float] = None,
    tick: float = 0.0,
) -> SpotQuote:
    """Quote exact terrestrial `spot_trade` cashflow matching /docs/physics Section 6.

    - Buys (`delta_tonnes > 0`): `1.07 * mid * regional_mult` integrated across
      continuous path-independent exponential AMM `exp(k * q)`.
    - Sells (`delta_tonnes < 0`): provenance-backed space exports price on the
      4 elastic macro demand curves; non-exports take the exact 0.50x scrap haircut.
    """
    dq = float(delta_tonnes)
    if abs(dq) > SPOT_MAX_DELTA_TONNES + 1e-9:
        raise ValueError(f"spot_trade abs(delta_tonnes)={abs(dq)} exceeds cap {SPOT_MAX_DELTA_TONNES}")
    if abs(dq) <= 1e-12:
        raise ValueError("delta_tonnes must be non-zero")

    mid = float(mid_price_usd) if mid_price_usd is not None else float(DEFAULT_EARTH_SPOT_PRICES_USD.get(commodity, 0.0))
    if spaceport is not None:
        sp = spaceport if isinstance(spaceport, Spaceport) else Spaceport.from_dict(spaceport)
        reg_mult = (
            sp.propellant_cost_mult
            if (commodity in CHEMICAL_PROPELLANT_COMMODITIES or commodity == "xenon")
            else sp.manufacturing_cost_mult
        )
    else:
        reg_mult = 1.0

    if dq > 0.0:
        k = amm_impact_k(commodity)
        q0 = max(0.0, float(pool_q_tonnes))
        # Path-independent integral of exp(k * q) from q0 to q0 + dq
        integral = (math.exp(k * (q0 + dq)) - math.exp(k * q0)) / k
        amm_mult = integral / dq
        unit_price = mid * SPOT_ASK_MULT * reg_mult * amm_mult
        return SpotQuote(
            commodity=commodity,
            delta_tonnes=dq,
            mid_price_usd=mid,
            effective_unit_price_usd=unit_price,
            total_cashflow_usd=-(unit_price * dq),
            amm_multiplier=amm_mult,
            regional_multiplier=reg_mult,
            pricing_regime="earth_buy_amm",
        )

    # Selling to Earth (dq < 0)
    sell_qty = -dq
    if is_export_provenance and commodity in EXPORT_COMMODITY_TO_SECTOR:
        sector = EXPORT_COMMODITY_TO_SECTOR[commodity]
        curve = MACRO_DEMAND_CURVES[sector]
        cap = float(macro_q_cap) if (macro_q_cap is not None and macro_q_cap > 0.0) else curve.q_cap_at_tick(tick)
        # Exact integral of P_base / (1 + 0.65 * q / cap) over [q_world, q_world + sell_qty]
        p0 = float(curve.commodity_base_prices[commodity])
        q_start = max(0.0, float(macro_q_world))
        a_coeff = MACRO_DEMAND_ELASTICITY / max(1e-9, cap)
        revenue = (p0 / a_coeff) * math.log((1.0 + a_coeff * (q_start + sell_qty)) / (1.0 + a_coeff * q_start))
        unit_price = revenue / sell_qty
        return SpotQuote(
            commodity=commodity,
            delta_tonnes=dq,
            mid_price_usd=p0,
            effective_unit_price_usd=unit_price,
            total_cashflow_usd=revenue,
            amm_multiplier=unit_price / max(1e-9, p0),
            regional_multiplier=1.0,
            pricing_regime="macro_export_curve",
        )

    unit_price = mid * NON_EXPORT_SCRAP_HAIRCUT
    return SpotQuote(
        commodity=commodity,
        delta_tonnes=dq,
        mid_price_usd=mid,
        effective_unit_price_usd=unit_price,
        total_cashflow_usd=unit_price * sell_qty,
        amm_multiplier=NON_EXPORT_SCRAP_HAIRCUT,
        regional_multiplier=1.0,
        pricing_regime="earth_scrap_haircut",
    )


def clear_uniform_price_batch(
    bids: Sequence[Tuple[float, float]],
    asks: Sequence[Tuple[float, float]],
    *,
    fee_bps: int = P2P_CLEARING_FEE_BPS,
) -> Dict[str, float]:
    """Compute volume-maximizing uniform clearing price P* for Stage 7 P2P batch auction.

    Args:
        bids: Sequence of `(limit_price, quantity)` buy orders.
        asks: Sequence of `(limit_price, quantity)` sell orders.
        fee_bps: Clearing fee in basis points (default 50 bps = 0.5%).

    Returns:
        Dict with `clearing_price`, `cleared_volume`, `fee_rate`, `fee_per_unit`.
    """
    if not bids or not asks:
        return {"clearing_price": 0.0, "cleared_volume": 0.0, "fee_rate": fee_bps / 10_000.0, "fee_per_unit": 0.0}

    candidate_prices = sorted({float(p) for p, q in bids if q > 0.0} | {float(p) for p, q in asks if q > 0.0})
    best_vol = 0.0
    best_prices: List[float] = []

    for price in candidate_prices:
        demand = sum(float(q) for p, q in bids if float(p) >= price - 1e-12 and q > 0.0)
        supply = sum(float(q) for p, q in asks if float(p) <= price + 1e-12 and q > 0.0)
        vol = min(demand, supply)
        if vol > best_vol + 1e-9:
            best_vol = vol
            best_prices = [price]
        elif vol > 0.0 and abs(vol - best_vol) <= 1e-9:
            best_prices.append(price)

    if best_vol <= 0.0 or not best_prices:
        return {"clearing_price": 0.0, "cleared_volume": 0.0, "fee_rate": fee_bps / 10_000.0, "fee_per_unit": 0.0}

    p_star = 0.5 * (min(best_prices) + max(best_prices))
    fee_rate = fee_bps / 10_000.0
    return {
        "clearing_price": float(p_star),
        "cleared_volume": float(best_vol),
        "fee_rate": float(fee_rate),
        "fee_per_unit": float(p_star * fee_rate),
    }


@dataclass(frozen=True)
class MarketOpportunity:
    """Ranked commercial opportunity across spot_trade, P2P orderbook, or sealed RFPs."""

    channel: Literal["spot_trade", "p2p_orderbook", "rfp"]
    opportunity_id: str
    node_id: str
    commodity: str
    side: Literal["buy", "sell", "bid"]
    quantity: float
    unit_price_usd: float
    unit_cost_usd: float
    gross_revenue_usd: float
    total_cost_usd: float
    fees_usd: float
    expected_profit_usd: float
    margin_pct: float
    capital_required_usd: float
    roi: float
    win_probability: float
    score: float
    recommended_action: Dict[str, Any]
    notes: str = ""


def evaluate_market_opportunities(
    *,
    spot_inventory_exports: Optional[Mapping[str, float]] = None,
    macro_state: Optional[Mapping[str, Any]] = None,
    orderbook: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]] = None,
    rfps: Optional[Union[Mapping[str, Any], Sequence[Mapping[str, Any]]]] = None,
    cost_basis_by_commodity: Optional[Mapping[str, float]] = None,
    node_reference_prices: Optional[Mapping[Tuple[str, str], float]] = None,
    company_inventories: Optional[Mapping[str, Mapping[str, float]]] = None,
    rfp_delivery_costs: Optional[Mapping[str, float]] = None,
    spot_prices: Optional[Mapping[str, float]] = None,
    catalog: Optional[Union[Mapping[str, Any], SpaceRaceCatalog]] = None,
    spaceport: Optional[Union[Spaceport, Mapping[str, Any]]] = None,
    company_id: Optional[str] = None,
    available_cash_usd: float = float("inf"),
    current_tick: int = 0,
    min_margin_pct: float = 0.02,
    min_profit_usd: float = 0.0,
) -> List[MarketOpportunity]:
    """Evaluate and rank opportunities across Earth spot_trade, P2P orderbooks, and sealed RFPs.

    Accounts for:
    - Exact elastic macro export curves `P(Q_world) = P_base / (1 + 0.65 * Q_world / Q_cap)`
    - Exact 50 bps P2P clearing fee, self-trade prevention, and 500 t per-order cap
    - Exact RFP 35%..100% ceiling bid bounds, 10% escrowed performance bond, and
      competition-adjusted win probability from `bid_count`.
    """
    opportunities: List[MarketOpportunity] = []
    parsed_cat: Optional[SpaceRaceCatalog] = None
    if catalog is not None:
        parsed_cat = catalog if isinstance(catalog, SpaceRaceCatalog) else parse_catalog(catalog)
    if spot_prices is not None:
        prices = spot_prices
    elif parsed_cat is not None:
        prices = {**DEFAULT_EARTH_SPOT_PRICES_USD, **parsed_cat.get_spot_prices("earth")}
    else:
        prices = DEFAULT_EARTH_SPOT_PRICES_USD
    if macro_state is None and parsed_cat is not None and parsed_cat.macro_economy:
        macro_state = parsed_cat.macro_economy
    costs = cost_basis_by_commodity or {}
    ref_prices = node_reference_prices or {}
    inv_by_node = company_inventories or {}

    # Extract macro curve live Q_world / Q_cap if supplied from GET /v1/market/macro
    macro_curves_live: Dict[str, Mapping[str, Any]] = {}
    if isinstance(macro_state, Mapping):
        raw_macro = macro_state.get("macro_economy", macro_state.get("curves", macro_state))
        if isinstance(raw_macro, Mapping):
            for k, v in raw_macro.items():
                if isinstance(v, Mapping):
                    macro_curves_live[str(k)] = v

    # ------------------------------------------------------------------
    # Channel 1: Earth spot_trade (provenance-backed space exports)
    # ------------------------------------------------------------------
    if spot_inventory_exports:
        for comm, raw_qty in sorted(spot_inventory_exports.items()):
            qty = min(SPOT_MAX_DELTA_TONNES, max(0.0, float(raw_qty)))
            if qty <= 1e-6 or comm not in EXPORT_COMMODITY_TO_SECTOR:
                continue
            sector = EXPORT_COMMODITY_TO_SECTOR[comm]
            live_sec = macro_curves_live.get(sector, {})
            q_world = float(live_sec.get("q_world", live_sec.get("volume_world", 0.0)))
            q_cap = live_sec.get("q_cap")
            q_cap_val = float(q_cap) if q_cap is not None else None

            quote = quote_spot_trade(
                comm,
                -qty,
                mid_price_usd=prices.get(comm),
                spaceport=spaceport,
                is_export_provenance=True,
                macro_q_world=q_world,
                macro_q_cap=q_cap_val,
                tick=current_tick,
            )
            unit_cost = float(costs.get(comm, 0.45 * quote.effective_unit_price_usd))
            revenue = quote.total_cashflow_usd
            total_cost = unit_cost * qty
            profit = revenue - total_cost
            margin = profit / max(1e-9, revenue)
            if margin >= min_margin_pct and profit >= min_profit_usd:
                cap_req = max(1.0, total_cost)
                roi = profit / cap_req
                score = profit * (1.0 + max(0.0, margin))
                opportunities.append(
                    MarketOpportunity(
                        channel="spot_trade",
                        opportunity_id=f"spot:earth:{comm}",
                        node_id="earth",
                        commodity=comm,
                        side="sell",
                        quantity=qty,
                        unit_price_usd=quote.effective_unit_price_usd,
                        unit_cost_usd=unit_cost,
                        gross_revenue_usd=revenue,
                        total_cost_usd=total_cost,
                        fees_usd=0.0,
                        expected_profit_usd=profit,
                        margin_pct=margin,
                        capital_required_usd=total_cost,
                        roi=roi,
                        win_probability=1.0,
                        score=score,
                        recommended_action={
                            "kind": "spot_trade",
                            "node_id": "earth",
                            "commodity": comm,
                            "delta_tonnes": round(-qty, 4),
                        },
                        notes=f"Macro export curve ({sector}), q_world={q_world:.1f}",
                    )
                )

    # ------------------------------------------------------------------
    # Channel 2: Uniform-Price Batch P2P Orderbook
    # ------------------------------------------------------------------
    if orderbook is not None:
        raw_orders = (
            orderbook.get("orders", ())
            if isinstance(orderbook, Mapping)
            else orderbook
        )
        for idx, ord_item in enumerate(raw_orders):
            if not isinstance(ord_item, Mapping):
                continue
            # Self-trade is blocked by server
            owner = ord_item.get("company_id")
            if company_id is not None and owner is not None and str(owner) == str(company_id):
                continue
            node_id = str(ord_item.get("node_id", ""))
            comm = str(ord_item.get("commodity", ""))
            book_side = str(ord_item.get("side", "")).lower()
            limit_price = float(ord_item.get("limit_price", ord_item.get("price", 0.0)))
            rem_qty = float(ord_item.get("remaining_quantity", ord_item.get("quantity", 0.0)))
            if not node_id or not comm or limit_price <= 0.0 or rem_qty <= 1e-6:
                continue

            if book_side == "buy":
                # Resting bid we can fill by posting a matching sell order if we hold inventory at node_id
                avail_inv = float(inv_by_node.get(node_id, {}).get(comm, 0.0))
                if avail_inv <= 1e-6:
                    continue
                qty = min(P2P_MAX_ORDER_QUANTITY_T, rem_qty, avail_inv)
                unit_cost = float(
                    ref_prices.get((node_id, comm), costs.get(comm, float(prices.get(comm, 0.0))))
                )
                gross_rev = limit_price * qty
                fees = gross_rev * P2P_CLEARING_FEE_RATE
                total_cost = unit_cost * qty
                profit = gross_rev - fees - total_cost
                margin = profit / max(1e-9, gross_rev)
                if margin >= min_margin_pct and profit >= min_profit_usd:
                    cap_req = max(1.0, total_cost)
                    roi = profit / cap_req
                    score = profit * (1.0 + max(0.0, margin))
                    opportunities.append(
                        MarketOpportunity(
                            channel="p2p_orderbook",
                            opportunity_id=str(ord_item.get("order_id", ord_item.get("id", f"p2p-sell-{idx}"))),
                            node_id=node_id,
                            commodity=comm,
                            side="sell",
                            quantity=qty,
                            unit_price_usd=limit_price,
                            unit_cost_usd=unit_cost,
                            gross_revenue_usd=gross_rev,
                            total_cost_usd=total_cost,
                            fees_usd=fees,
                            expected_profit_usd=profit,
                            margin_pct=margin,
                            capital_required_usd=total_cost,
                            roi=roi,
                            win_probability=0.95,
                            score=score * 0.95,
                            recommended_action={
                                "kind": "post_market_order",
                                "node_id": node_id,
                                "commodity": comm,
                                "side": "sell",
                                "limit_price": round(limit_price, 4),
                                "quantity": round(qty, 4),
                                "ttl_ticks": 8,
                            },
                            notes="Hit resting P2P buy order (50 bps fee included)",
                        )
                    )
            elif book_side == "sell":
                # Resting ask we can buy if priced below our reference value at node_id
                ref_val = float(ref_prices.get((node_id, comm), float(prices.get(comm, 0.0))))
                if ref_val <= 0.0:
                    continue
                qty = min(P2P_MAX_ORDER_QUANTITY_T, rem_qty)
                max_afford = available_cash_usd / max(1e-9, limit_price * (1.0 + P2P_CLEARING_FEE_RATE))
                qty = min(qty, max_afford)
                if qty <= 1e-6:
                    continue
                gross_cost = limit_price * qty
                fees = gross_cost * P2P_CLEARING_FEE_RATE
                fair_value = ref_val * qty
                profit = fair_value - gross_cost - fees
                margin = profit / max(1e-9, fair_value)
                if margin >= min_margin_pct and profit >= min_profit_usd:
                    cap_req = gross_cost + fees
                    roi = profit / max(1.0, cap_req)
                    score = profit * (1.0 + max(0.0, margin))
                    opportunities.append(
                        MarketOpportunity(
                            channel="p2p_orderbook",
                            opportunity_id=str(ord_item.get("order_id", ord_item.get("id", f"p2p-buy-{idx}"))),
                            node_id=node_id,
                            commodity=comm,
                            side="buy",
                            quantity=qty,
                            unit_price_usd=limit_price,
                            unit_cost_usd=limit_price * (1.0 + P2P_CLEARING_FEE_RATE),
                            gross_revenue_usd=fair_value,
                            total_cost_usd=gross_cost,
                            fees_usd=fees,
                            expected_profit_usd=profit,
                            margin_pct=margin,
                            capital_required_usd=cap_req,
                            roi=roi,
                            win_probability=0.95,
                            score=score * 0.95,
                            recommended_action={
                                "kind": "post_market_order",
                                "node_id": node_id,
                                "commodity": comm,
                                "side": "buy",
                                "limit_price": round(limit_price, 4),
                                "quantity": round(qty, 4),
                                "ttl_ticks": 8,
                            },
                            notes="Lift discounted P2P ask below node reference value (50 bps fee included)",
                        )
                    )

    # ------------------------------------------------------------------
    # Channel 3: Sealed Reverse-Auction RFPs
    # ------------------------------------------------------------------
    if rfps is not None:
        raw_rfps = rfps.get("rfps", ()) if isinstance(rfps, Mapping) else rfps
        for idx, rfp in enumerate(raw_rfps):
            if not isinstance(rfp, Mapping):
                continue
            status = str(rfp.get("status", "open")).lower()
            if status not in ("open", "bidding", "active"):
                continue
            deadline = rfp.get("bid_deadline_tick")
            if deadline is not None and int(deadline) <= int(current_tick):
                continue

            rfp_id = str(rfp.get("rfp_id", rfp.get("id", f"rfp-{idx}")))
            node_id = str(rfp.get("node_id", rfp.get("target_node", "")))
            comm = str(rfp.get("commodity", rfp.get("kind", "service")))
            qty = float(rfp.get("quantity", 1.0))
            ceiling = float(rfp.get("ceiling_payout", rfp.get("max_payout_usd", rfp.get("payout_ceiling", 0.0))))
            if ceiling <= 0.0:
                continue
            bid_count = max(0, int(rfp.get("bid_count", 0)))

            # Estimate execution cost from explicit table or commodity cost basis
            if rfp_delivery_costs is not None and rfp_id in rfp_delivery_costs:
                est_cost = float(rfp_delivery_costs[rfp_id])
            elif "estimated_cost_usd" in rfp:
                est_cost = float(rfp["estimated_cost_usd"])
            else:
                unit_c = float(costs.get(comm, float(prices.get(comm, 0.0))))
                est_cost = unit_c * qty

            # Sealed reverse-auction optimal ask_payout clamped to [35%, 100%] of ceiling
            # Target markup shades down smoothly as competing bid_count increases
            target_markup = 1.0 + max(0.12, 0.40 / (1.0 + 0.55 * bid_count))
            desired_bid = est_cost * target_markup
            min_legal = ceiling * RFP_MIN_BID_FRAC
            max_legal = ceiling * RFP_MAX_BID_FRAC
            ask_payout = max(min_legal, min(max_legal, desired_bid))

            # If even max legal payout doesn't clear margin, skip
            bond_escrow = ask_payout * RFP_PERFORMANCE_BOND_FRAC
            if bond_escrow > available_cash_usd:
                continue

            gross_profit = ask_payout - est_cost
            margin = gross_profit / max(1e-9, ask_payout)
            if margin < min_margin_pct or gross_profit < min_profit_usd:
                continue

            # Competitive win probability: lower fraction of ceiling beats more rivals
            bid_ratio = ask_payout / ceiling  # in [0.35, 1.0]
            single_rival_beat_p = max(0.08, min(0.96, 1.15 - 0.85 * bid_ratio))
            win_prob = single_rival_beat_p ** max(1, bid_count + 1) if bid_count > 0 else min(0.95, single_rival_beat_p)
            exp_profit = gross_profit * win_prob
            cap_req = est_cost + bond_escrow
            roi = exp_profit / max(1.0, cap_req)
            score = exp_profit * (1.0 + max(0.0, margin))

            opportunities.append(
                MarketOpportunity(
                    channel="rfp",
                    opportunity_id=rfp_id,
                    node_id=node_id,
                    commodity=comm,
                    side="bid",
                    quantity=qty,
                    unit_price_usd=ask_payout / max(1e-9, qty),
                    unit_cost_usd=est_cost / max(1e-9, qty),
                    gross_revenue_usd=ask_payout,
                    total_cost_usd=est_cost,
                    fees_usd=0.0,
                    expected_profit_usd=exp_profit,
                    margin_pct=margin,
                    capital_required_usd=cap_req,
                    roi=roi,
                    win_probability=win_prob,
                    score=score,
                    recommended_action={
                        "kind": "submit_rfp_bid",
                        "rfp_id": rfp_id,
                        "ask_payout": round(ask_payout, 2),
                    },
                    notes=f"Sealed RFP bid {bid_ratio * 100:.1f}% of ${ceiling:,.0f} ceiling ({bid_count} prior bids, 10% bond=${bond_escrow:,.0f})",
                )
            )

    opportunities.sort(
        key=lambda o: (-o.score, -o.expected_profit_usd, -o.margin_pct, o.opportunity_id)
    )
    return opportunities


# ---------------------------------------------------------------------------
# 5. Industrial Modules (Mass Driver, Compute, Solar Tx), UtilityTariff & Catalog
# ---------------------------------------------------------------------------

DEFAULT_MASS_DRIVER_EFFICIENCY: float = 0.60
DEFAULT_MASS_DRIVER_CAPEX_PER_LAUNCH_USD: float = 1_500.0
DEFAULT_COMPUTE_PFLOPS_PER_MODULE: float = 12.0
DEFAULT_COMPUTE_POWER_KW_PER_MODULE: float = 48.0
SOLAR_CONSTANT_KW_PER_M2_1AU: float = 1.361
DEFAULT_SOLAR_TX_AREA_M2_PER_MODULE: float = 120.0
DEFAULT_SOLAR_CELL_EFFICIENCY: float = 0.28
DEFAULT_BEAM_TX_EFFICIENCY: float = 0.62


@dataclass(frozen=True)
class MassDriverQuote:
    """Physical and economic evaluation of a surface `mass_driver` cargo pod launch."""

    feasible: bool
    body_id: str
    destination_node: str
    module_count: int
    max_pod_tonnes: float
    cargo_tonnes: float
    v_launch_ms: float
    kinetic_energy_kwh: float
    electrical_energy_kwh: float
    recharge_ticks: float
    energy_cost_usd: float
    amortized_capex_usd: float
    total_cost_usd: float
    cost_per_kg_usd: float
    reason: str = "ok"
    recommended_action: Optional[Dict[str, Any]] = None


def evaluate_mass_driver_launch(
    cargo: Mapping[str, float],
    *,
    body_id: str = "moon",
    module_count: int = 1,
    dv_launch_ms: Optional[float] = None,
    target_v_inf_ms: float = 0.0,
    efficiency: float = DEFAULT_MASS_DRIVER_EFFICIENCY,
    available_power_kw: float = 200.0,
    power_price_per_kwh: float = 0.12,
    capex_per_launch_usd: float = DEFAULT_MASS_DRIVER_CAPEX_PER_LAUNCH_USD,
    assembly_id: str = "",
    destination_node: str = "",
) -> MassDriverQuote:
    """Model a surface `mass_driver` launch against the 25 t/module pod limit & kinetic energy."""
    mods = max(1, int(module_count))
    max_pod_t = mods * MASS_DRIVER_MAX_POD_TONNES_PER_MODULE
    cargo_clean = {str(k): float(v) for k, v in cargo.items() if float(v) > 0.0}
    total_t = sum(cargo_clean.values())

    raw_b = str(body_id).strip().lower()
    canon_b = BODY_ALIASES.get(raw_b, raw_b)
    pbody = PLANETARY_BODIES.get(canon_b)

    if total_t <= 0.0:
        return MassDriverQuote(
            feasible=False,
            body_id=canon_b,
            destination_node=destination_node,
            module_count=mods,
            max_pod_tonnes=max_pod_t,
            cargo_tonnes=0.0,
            v_launch_ms=0.0,
            kinetic_energy_kwh=0.0,
            electrical_energy_kwh=0.0,
            recharge_ticks=0.0,
            energy_cost_usd=0.0,
            amortized_capex_usd=0.0,
            total_cost_usd=0.0,
            cost_per_kg_usd=0.0,
            reason="cargo_must_be_positive",
        )

    if dv_launch_ms is not None:
        v_launch = max(0.0, float(dv_launch_ms))
    elif pbody is not None:
        v_esc_ms = math.sqrt(2.0 * pbody.mu_km3_s2 * 1e9 / (pbody.radius_km * 1_000.0))
        v_launch = math.hypot(v_esc_ms, max(0.0, float(target_v_inf_ms)))
    else:
        v_launch = max(500.0, float(target_v_inf_ms))

    eta = max(0.05, min(0.98, float(efficiency)))
    e_kin_kwh = (0.5 * (total_t * 1_000.0) * (v_launch ** 2)) / 3_600_000.0
    e_elec_kwh = e_kin_kwh / eta
    recharge_t = (
        e_elec_kwh / (float(available_power_kw) * SIM_HOURS_PER_TICK)
        if available_power_kw > 0.0
        else float("inf")
    )
    e_cost = e_elec_kwh * max(0.0, float(power_price_per_kwh))
    capex = max(0.0, float(capex_per_launch_usd))
    tot_cost = e_cost + capex
    cost_kg = tot_cost / (total_t * 1_000.0)

    feasible = True
    reason = "ok"
    if pbody is not None and pbody.rho0_kg_m3 > 0.1:
        feasible = False
        reason = "dense_atmosphere_blocks_mass_driver"
    elif total_t > max_pod_t + 1e-9:
        feasible = False
        reason = f"cargo_tonnes_{total_t:.2f}_exceeds_cap_{max_pod_t:.2f}"

    action = (
        {
            "kind": "fire_mass_driver",
            "assembly_id": assembly_id,
            "destination_node": destination_node,
            "cargo": cargo_clean,
        }
        if (feasible and assembly_id and destination_node)
        else None
    )
    return MassDriverQuote(
        feasible=feasible,
        body_id=canon_b,
        destination_node=destination_node,
        module_count=mods,
        max_pod_tonnes=max_pod_t,
        cargo_tonnes=total_t,
        v_launch_ms=v_launch,
        kinetic_energy_kwh=e_kin_kwh,
        electrical_energy_kwh=e_elec_kwh,
        recharge_ticks=recharge_t,
        energy_cost_usd=e_cost,
        amortized_capex_usd=capex,
        total_cost_usd=tot_cost,
        cost_per_kg_usd=cost_kg,
        reason=reason,
        recommended_action=action,
    )


@dataclass(frozen=True)
class ComputeClusterQuote:
    """Thermally and power-constrained orbital `compute_cluster` per-tick economics."""

    module_count: int
    requested_duty_cycle: float
    effective_duty_cycle: float
    pflops_per_tick: float
    power_draw_kw: float
    heat_generated_kw: float
    radiator_capacity_kw: float
    power_throttled: bool
    thermal_throttled: bool
    unit_price_usd_per_pflop_tick: float
    gross_revenue_per_tick_usd: float
    power_cost_per_tick_usd: float
    net_profit_per_tick_usd: float


def evaluate_compute_cluster(
    *,
    module_count: int = 1,
    pflops_per_module: float = DEFAULT_COMPUTE_PFLOPS_PER_MODULE,
    power_kw_per_module: float = DEFAULT_COMPUTE_POWER_KW_PER_MODULE,
    available_power_kw: Optional[float] = None,
    radiator_cap_kw: float = 120.0,
    t_bus_k: float = 315.0,
    t_sink_k: float = 200.0,
    duty_cycle: float = 1.0,
    link_uptime: float = 1.0,
    q_world: Optional[float] = None,
    q_cap: Optional[float] = None,
    tick: float = 0.0,
    power_price_per_kwh: float = 0.0,
    macro_state: Optional[Mapping[str, Any]] = None,
    catalog: Optional[Union[Mapping[str, Any], SpaceRaceCatalog]] = None,
) -> ComputeClusterQuote:
    """Evaluate `compute_cluster` revenue on `orbital_compute` curve with thermal & power limits."""
    mods = max(1, int(module_count))
    duty_req = max(0.0, min(1.5, float(duty_cycle)))
    uptime = max(0.0, min(1.0, float(link_uptime)))

    # Optionally override module specs from catalog .modules[]
    parsed_cat = catalog if isinstance(catalog, SpaceRaceCatalog) else (parse_catalog(catalog) if catalog is not None else None)
    if parsed_cat is not None:
        cmod = parsed_cat.get_module("compute_cluster")
        if cmod is not None:
            if cmod.power_kw > 0.0:
                power_kw_per_module = cmod.power_kw
            if "pflops" in cmod.raw:
                pflops_per_module = float(cmod.raw["pflops"])
        if macro_state is None and parsed_cat.macro_economy:
            macro_state = parsed_cat.macro_economy

    raw_power_kw = mods * float(power_kw_per_module) * duty_req
    p_ratio = 1.0
    power_throttled = False
    if available_power_kw is not None and raw_power_kw > max(0.0, float(available_power_kw)):
        p_ratio = max(0.0, float(available_power_kw)) / max(1e-9, raw_power_kw)
        power_throttled = True

    rad_cap = radiator_rejection_kw(radiator_cap_kw, t_bus_k=t_bus_k, t_sink_k=t_sink_k)
    heat_after_p = raw_power_kw * p_ratio
    t_ratio = 1.0
    thermal_throttled = False
    if heat_after_p > rad_cap + 1e-9:
        t_ratio = max(0.0, rad_cap) / max(1e-9, heat_after_p)
        thermal_throttled = True

    eff_duty = duty_req * p_ratio * t_ratio
    eff_power_kw = raw_power_kw * p_ratio * t_ratio
    pflops_out = mods * float(pflops_per_module) * eff_duty * uptime

    live_sec: Mapping[str, Any] = {}
    if isinstance(macro_state, Mapping):
        raw_macro = macro_state.get("macro_economy", macro_state.get("curves", macro_state))
        if isinstance(raw_macro, Mapping) and isinstance(raw_macro.get("orbital_compute"), Mapping):
            live_sec = raw_macro["orbital_compute"]

    qw = float(q_world) if q_world is not None else float(live_sec.get("q_world", live_sec.get("volume_world", 0.0)))
    qc = float(q_cap) if q_cap is not None else (float(live_sec["q_cap"]) if live_sec.get("q_cap") is not None else None)
    unit_px = macro_export_price("orbital_compute", qw, q_cap=qc, tick=tick)

    gross_rev = pflops_out * unit_px
    power_cost = eff_power_kw * SIM_HOURS_PER_TICK * max(0.0, float(power_price_per_kwh))
    net_profit = gross_rev - power_cost

    return ComputeClusterQuote(
        module_count=mods,
        requested_duty_cycle=duty_req,
        effective_duty_cycle=eff_duty,
        pflops_per_tick=pflops_out,
        power_draw_kw=eff_power_kw,
        heat_generated_kw=eff_power_kw,
        radiator_capacity_kw=rad_cap,
        power_throttled=power_throttled,
        thermal_throttled=thermal_throttled,
        unit_price_usd_per_pflop_tick=unit_px,
        gross_revenue_per_tick_usd=gross_rev,
        power_cost_per_tick_usd=power_cost,
        net_profit_per_tick_usd=net_profit,
    )


@dataclass(frozen=True)
class SolarPowerTransmitterQuote:
    """Orbital `solar_power_transmitter` generation, beaming efficiency & revenue quote."""

    module_count: int
    solar_area_m2: float
    r_au: float
    range_km: float
    dc_power_kw: float
    beaming_efficiency: float
    delivered_kw: float
    delivered_mwh_per_tick: float
    waste_heat_kw: float
    radiator_capacity_kw: float
    thermal_ok: bool
    target_mode: Literal["beamed_energy", "p2p_grid"]
    unit_price_usd: float
    gross_revenue_per_tick_usd: float
    recommended_action: Optional[Dict[str, Any]] = None


def evaluate_solar_power_transmitter(
    *,
    module_count: int = 1,
    solar_area_m2: Optional[float] = None,
    r_au: float = 1.0,
    range_km: float = 35_786.0,
    cell_efficiency: float = DEFAULT_SOLAR_CELL_EFFICIENCY,
    beam_efficiency: float = DEFAULT_BEAM_TX_EFFICIENCY,
    target_mode: Literal["beamed_energy", "p2p_grid"] = "beamed_energy",
    power_price_per_kwh: float = 0.18,
    q_world: Optional[float] = None,
    q_cap: Optional[float] = None,
    tick: float = 0.0,
    radiator_cap_kw: float = 120.0,
    t_bus_k: float = 320.0,
    t_sink_k: float = 200.0,
    assembly_id: str = "",
    target_node: str = "",
    target_company: str = "",
    macro_state: Optional[Mapping[str, Any]] = None,
    catalog: Optional[Union[Mapping[str, Any], SpaceRaceCatalog]] = None,
) -> SolarPowerTransmitterQuote:
    """Evaluate `solar_power_transmitter` output on `beamed_energy` macro curve or P2P grid."""
    mods = max(1, int(module_count))
    parsed_cat = catalog if isinstance(catalog, SpaceRaceCatalog) else (parse_catalog(catalog) if catalog is not None else None)
    if parsed_cat is not None:
        if macro_state is None and parsed_cat.macro_economy:
            macro_state = parsed_cat.macro_economy

    area = float(solar_area_m2) if solar_area_m2 is not None else mods * DEFAULT_SOLAR_TX_AREA_M2_PER_MODULE
    flux_kw_m2 = SOLAR_CONSTANT_KW_PER_M2_1AU / max(0.05, float(r_au) ** 2)
    dc_kw = max(0.0, area) * flux_kw_m2 * max(0.01, min(0.95, float(cell_efficiency)))

    atten = 1.0 / (1.0 + ((max(0.0, float(range_km)) / 100_000.0) ** 2) * 0.15)
    eff_tx = max(0.05, min(0.98, float(beam_efficiency))) * atten
    deliv_kw = dc_kw * eff_tx
    waste_kw = dc_kw * (1.0 - max(0.05, min(0.98, float(beam_efficiency))))
    rad_cap = radiator_rejection_kw(radiator_cap_kw, t_bus_k=t_bus_k, t_sink_k=t_sink_k)
    mwh_tick = (deliv_kw * SIM_HOURS_PER_TICK) / 1_000.0

    if target_mode == "beamed_energy":
        live_sec: Mapping[str, Any] = {}
        if isinstance(macro_state, Mapping):
            raw_macro = macro_state.get("macro_economy", macro_state.get("curves", macro_state))
            if isinstance(raw_macro, Mapping) and isinstance(raw_macro.get("beamed_energy"), Mapping):
                live_sec = raw_macro["beamed_energy"]
        qw = float(q_world) if q_world is not None else float(live_sec.get("q_world", live_sec.get("volume_world", 0.0)))
        qc = float(q_cap) if q_cap is not None else (float(live_sec["q_cap"]) if live_sec.get("q_cap") is not None else None)
        unit_px = macro_export_price("beamed_energy", qw, q_cap=qc, tick=tick)
        gross_rev = mwh_tick * unit_px
    else:
        unit_px = max(0.0, float(power_price_per_kwh))
        gross_rev = deliv_kw * SIM_HOURS_PER_TICK * unit_px

    rec_act: Optional[Dict[str, Any]] = None
    if assembly_id and target_node:
        rec_act = {
            "kind": "set_policy",
            "assembly_id": assembly_id,
            "power_beam_target_node": target_node,
        }
        if target_company:
            rec_act["power_beam_target_company"] = target_company

    return SolarPowerTransmitterQuote(
        module_count=mods,
        solar_area_m2=area,
        r_au=float(r_au),
        range_km=float(range_km),
        dc_power_kw=dc_kw,
        beaming_efficiency=eff_tx,
        delivered_kw=deliv_kw,
        delivered_mwh_per_tick=mwh_tick,
        waste_heat_kw=waste_kw,
        radiator_capacity_kw=rad_cap,
        thermal_ok=(waste_kw <= rad_cap + 1e-9),
        target_mode=target_mode,
        unit_price_usd=unit_px,
        gross_revenue_per_tick_usd=gross_rev,
        recommended_action=rec_act,
    )


@dataclass(frozen=True)
class UtilityTariffAnalysis:
    """Expected per-tick commercial cashflow evaluation for a `UtilityTariff`."""

    public_access: bool
    depot_revenue_usd: float
    power_revenue_usd: float
    relay_revenue_usd: float
    pad_revenue_usd: float
    shipyard_revenue_usd: float
    total_revenue_per_tick_usd: float
    total_cost_per_tick_usd: float
    net_profit_per_tick_usd: float
    tariff_dict: Dict[str, Any]


def evaluate_utility_tariff(
    tariff: Union[UtilityTariff, Mapping[str, Any]],
    *,
    depot_sales_t_per_tick: Optional[Mapping[str, float]] = None,
    depot_cost_per_t: Optional[Mapping[str, float]] = None,
    power_sales_kwh_per_tick: float = 0.0,
    power_cost_per_kwh: float = 0.05,
    relay_cmds_per_tick: float = 0.0,
    pad_landings_per_tick: float = 0.0,
    shipyard_tonnes_per_tick: float = 0.0,
    shipyard_cost_per_t: float = 12_000.0,
) -> UtilityTariffAnalysis:
    """Validate and score a `UtilityTariff` across depot, power, relay, pad, and shipyard fees."""
    t_dict = validate_utility_tariff(tariff)
    pub = bool(t_dict["public_access"])
    if not pub:
        return UtilityTariffAnalysis(
            public_access=False,
            depot_revenue_usd=0.0,
            power_revenue_usd=0.0,
            relay_revenue_usd=0.0,
            pad_revenue_usd=0.0,
            shipyard_revenue_usd=0.0,
            total_revenue_per_tick_usd=0.0,
            total_cost_per_tick_usd=0.0,
            net_profit_per_tick_usd=0.0,
            tariff_dict=t_dict,
        )

    depot_prices = t_dict.get("depot_price_per_t") or {}
    d_sales = depot_sales_t_per_tick or {}
    d_costs = depot_cost_per_t or {}
    depot_rev = 0.0
    depot_cost = 0.0
    for comm, qty in d_sales.items():
        q = max(0.0, float(qty))
        if q > 0.0 and comm in depot_prices:
            depot_rev += q * float(depot_prices[comm])
            depot_cost += q * float(d_costs.get(comm, DEFAULT_EARTH_SPOT_PRICES_USD.get(comm, 0.0)))

    pwr_price = float(t_dict.get("power_price_per_kwh") or 0.0)
    pwr_qty = max(0.0, float(power_sales_kwh_per_tick))
    pwr_rev = pwr_qty * pwr_price if "power_price_per_kwh" in t_dict else 0.0
    pwr_cost = pwr_qty * max(0.0, float(power_cost_per_kwh))

    relay_rev = max(0.0, float(relay_cmds_per_tick)) * float(t_dict.get("relay_price_per_cmd") or 0.0)
    pad_rev = max(0.0, float(pad_landings_per_tick)) * float(t_dict.get("pad_fee_per_landing") or 0.0)
    ship_qty = max(0.0, float(shipyard_tonnes_per_tick))
    ship_rev = ship_qty * float(t_dict.get("shipyard_fee_per_t") or 0.0)
    ship_cost = ship_qty * max(0.0, float(shipyard_cost_per_t)) if ship_rev > 0.0 else 0.0

    tot_rev = depot_rev + pwr_rev + relay_rev + pad_rev + ship_rev
    tot_cost = depot_cost + pwr_cost + ship_cost
    return UtilityTariffAnalysis(
        public_access=True,
        depot_revenue_usd=depot_rev,
        power_revenue_usd=pwr_rev,
        relay_revenue_usd=relay_rev,
        pad_revenue_usd=pad_rev,
        shipyard_revenue_usd=ship_rev,
        total_revenue_per_tick_usd=tot_rev,
        total_cost_per_tick_usd=tot_cost,
        net_profit_per_tick_usd=tot_rev - tot_cost,
        tariff_dict=t_dict,
    )


def recommend_utility_tariff(
    assembly_id: str,
    *,
    public_access: bool = True,
    depot_cost_per_t: Optional[Mapping[str, float]] = None,
    depot_margin_mult: float = 1.35,
    power_price_per_kwh: Optional[float] = 0.22,
    relay_price_per_cmd: Optional[float] = 1_200.0,
    pad_fee_per_landing: Optional[float] = 18_000.0,
    shipyard_fee_per_t: Optional[float] = 24_000.0,
) -> Tuple[UtilityTariff, Dict[str, Any]]:
    """Build a schema-validated `UtilityTariff` and ready `set_utility_tariff` action dict."""
    depot_map: Optional[Dict[str, float]] = None
    if depot_cost_per_t:
        mult = max(1.0, float(depot_margin_mult))
        depot_map = {str(k): round(max(0.0, float(v)) * mult, 2) for k, v in depot_cost_per_t.items()}
    tariff = UtilityTariff(
        public_access=bool(public_access),
        depot_price_per_t=depot_map,
        power_price_per_kwh=float(power_price_per_kwh) if power_price_per_kwh is not None else None,
        relay_price_per_cmd=float(relay_price_per_cmd) if relay_price_per_cmd is not None else None,
        pad_fee_per_landing=float(pad_fee_per_landing) if pad_fee_per_landing is not None else None,
        shipyard_fee_per_t=float(shipyard_fee_per_t) if shipyard_fee_per_t is not None else None,
    )
    validated_dict = validate_utility_tariff(tariff)
    action = {
        "kind": "set_utility_tariff",
        "assembly_id": assembly_id,
        "tariff": validated_dict,
    }
    return tariff, action


@dataclass(frozen=True)
class RecipeProfitability:
    """Economic evaluation of one catalog `.recipes[]` industrial conversion."""

    recipe_id: str
    module: str
    duration_ticks: float
    input_cost_usd: float
    power_cost_usd: float
    output_value_usd: float
    net_profit_usd: float
    net_profit_per_tick_usd: float
    margin_pct: float
    value_added_per_kwh_usd: float


def evaluate_recipe_profitability(
    recipe: Union[CatalogRecipe, Mapping[str, Any]],
    *,
    spot_prices: Optional[Mapping[str, float]] = None,
    macro_state: Optional[Mapping[str, Any]] = None,
    power_cost_per_kwh: float = 0.08,
    tick: float = 0.0,
    is_export_provenance: bool = True,
) -> RecipeProfitability:
    """Evaluate net value added and per-tick profitability for a catalog recipe."""
    rec = recipe if isinstance(recipe, CatalogRecipe) else CatalogRecipe.from_dict(recipe)
    prices = spot_prices if spot_prices is not None else DEFAULT_EARTH_SPOT_PRICES_USD

    macro_curves_live: Dict[str, Mapping[str, Any]] = {}
    if isinstance(macro_state, Mapping):
        raw_macro = macro_state.get("macro_economy", macro_state.get("curves", macro_state))
        if isinstance(raw_macro, Mapping):
            for k, v in raw_macro.items():
                if isinstance(v, Mapping):
                    macro_curves_live[str(k)] = v

    input_cost = 0.0
    for comm, qty in rec.inputs.items():
        q = max(0.0, float(qty))
        input_cost += q * float(prices.get(comm, DEFAULT_EARTH_SPOT_PRICES_USD.get(comm, 0.0)))

    output_val = 0.0
    for comm, qty in rec.outputs.items():
        q = max(0.0, float(qty))
        if is_export_provenance and comm in EXPORT_COMMODITY_TO_SECTOR:
            sec = EXPORT_COMMODITY_TO_SECTOR[comm]
            live_sec = macro_curves_live.get(sec, {})
            qw = float(live_sec.get("q_world", live_sec.get("volume_world", 0.0)))
            qc_raw = live_sec.get("q_cap")
            qc = float(qc_raw) if qc_raw is not None else None
            unit_px = macro_export_price(comm, qw, q_cap=qc, tick=tick)
        else:
            unit_px = float(prices.get(comm, DEFAULT_EARTH_SPOT_PRICES_USD.get(comm, 0.0)))
        output_val += q * unit_px

    total_kwh = (
        rec.energy_kwh
        if rec.energy_kwh > 0.0
        else rec.power_kw * SIM_HOURS_PER_TICK * rec.duration_ticks
    )
    pwr_cost = total_kwh * max(0.0, float(power_cost_per_kwh))
    net = output_val - input_cost - pwr_cost
    net_per_tick = net / max(1e-6, rec.duration_ticks)
    margin = net / max(1e-9, output_val) if output_val > 0.0 else 0.0
    va_per_kwh = net / total_kwh if total_kwh > 0.0 else net

    return RecipeProfitability(
        recipe_id=rec.recipe_id,
        module=rec.module,
        duration_ticks=rec.duration_ticks,
        input_cost_usd=input_cost,
        power_cost_usd=pwr_cost,
        output_value_usd=output_val,
        net_profit_usd=net,
        net_profit_per_tick_usd=net_per_tick,
        margin_pct=margin,
        value_added_per_kwh_usd=va_per_kwh,
    )


def evaluate_catalog_recipes(
    catalog: Union[Mapping[str, Any], SpaceRaceCatalog],
    *,
    hub_id: str = "earth",
    power_cost_per_kwh: float = 0.08,
    tick: float = 0.0,
    is_export_provenance: bool = True,
) -> List[RecipeProfitability]:
    """Parse `/v1/catalog` recipes and rank them descending by `net_profit_per_tick_usd`."""
    parsed = catalog if isinstance(catalog, SpaceRaceCatalog) else parse_catalog(catalog)
    prices = {**DEFAULT_EARTH_SPOT_PRICES_USD, **parsed.get_spot_prices(hub_id)}
    results = [
        evaluate_recipe_profitability(
            rec,
            spot_prices=prices,
            macro_state=parsed.macro_economy,
            power_cost_per_kwh=power_cost_per_kwh,
            tick=tick,
            is_export_provenance=is_export_provenance,
        )
        for rec in parsed.recipes.values()
    ]
    results.sort(key=lambda r: (-r.net_profit_per_tick_usd, -r.margin_pct, r.recipe_id))
    return results


@dataclass(frozen=True)
class CatalogEconomics:
    """Integrated economic view parsed from `/v1/catalog`."""

    catalog: SpaceRaceCatalog
    spot_prices_by_hub: Dict[str, Dict[str, float]]
    macro_economy: Dict[str, Any]
    modules: Dict[str, CatalogModule]
    ranked_recipes: Tuple[RecipeProfitability, ...]


def extract_catalog_economics(
    catalog: Union[Mapping[str, Any], SpaceRaceCatalog],
    *,
    hub_id: str = "earth",
    power_cost_per_kwh: float = 0.08,
    tick: float = 0.0,
) -> CatalogEconomics:
    """Build a unified `CatalogEconomics` bundle from `/v1/catalog`."""
    parsed = catalog if isinstance(catalog, SpaceRaceCatalog) else parse_catalog(catalog)
    ranked = tuple(
        evaluate_catalog_recipes(
            parsed,
            hub_id=hub_id,
            power_cost_per_kwh=power_cost_per_kwh,
            tick=tick,
        )
    )
    return CatalogEconomics(
        catalog=parsed,
        spot_prices_by_hub={k: dict(v) for k, v in parsed.spot_prices_by_hub.items()},
        macro_economy=dict(parsed.macro_economy),
        modules=dict(parsed.modules),
        ranked_recipes=ranked,
    )


__all__ = [
    # Constants
    "NEV_ACTIVE_OFF_EARTH_MULT",
    "NEV_WRECK_MULT",
    "WRECK_HEALTH_THRESHOLD",
    "EARTH_PAD_COST_USD",
    "EARTH_DISH_COST_USD",
    "FIRST_STAGE_RECOVERY_DISCOUNT",
    "INSURANCE_PREMIUM_RATE",
    "INSURANCE_RUD_PAYOUT_RATE",
    "CREDIT_BASE_CEILING_USD",
    "CREDIT_POST_ORBIT_CEILING_USD",
    "CREDIT_ORIGINATION_FEE_RATE",
    "CREDIT_INTEREST_PER_TICK",
    "SPOT_MAX_DELTA_TONNES",
    "SPOT_ASK_MULT",
    "AMM_K_CHEMICAL_PROPELLANT",
    "AMM_K_SPECIALTY",
    "NON_EXPORT_SCRAP_HAIRCUT",
    "MACRO_DEMAND_ELASTICITY",
    "P2P_CLEARING_FEE_BPS",
    "P2P_CLEARING_FEE_RATE",
    "P2P_MAX_RESTING_ORDERS",
    "P2P_MAX_ORDER_QUANTITY_T",
    "RFP_MIN_BID_FRAC",
    "RFP_MAX_BID_FRAC",
    "RFP_PERFORMANCE_BOND_FRAC",
    "STAGE1_MAX_PROP_T",
    "UPPER_STAGE_MAX_PROP_T",
    "XENON_STAGE_MAX_PROP_T",
    "STAGE1_MAX_THRUST_KN",
    "UPPER_STAGE_MAX_THRUST_KN",
    "MIN_NOZZLE_EXPANSION_RATIO",
    "MAX_NOZZLE_EXPANSION_RATIO",
    "EARTH_MAX_FAIRING_DIAMETER_M",
    "EARTH_MAX_CARGO_CAPACITY_T",
    "EARTH_MAX_SOLAR_AREA_M2",
    "EARTH_MAX_RADIATOR_AREA_M2",
    "DEFAULT_FAIRING_MAX_Q_PA",
    "CHEMICAL_PROPELLANT_COMMODITIES",
    "VACUUM_ONLY_PROPELLANTS",
    "VACUUM_ONLY_MODULES",
    "CRYO_BOIL_TEMP_K",
    "CRYO_LATENT_HEAT_KWH_PER_T",
    "PropellantSpec",
    "PROPELLANT_SPECS",
    "DEFAULT_EARTH_SPOT_PRICES_USD",
    "MacroDemandCurve",
    "MACRO_DEMAND_CURVES",
    "EXPORT_COMMODITY_TO_SECTOR",
    # NEV & Credit
    "AssetValuation",
    "NEVBreakdown",
    "appraise_off_earth_asset_usd",
    "compute_nev",
    "compute_nev_from_state",
    "compute_venture_credit_cost",
    # Stage Physics & Blueprint Optimizer
    "nozzle_isp_and_efficiency",
    "compute_stage_dry_mass_t",
    "compute_propellant_split",
    "radiator_rejection_kw",
    "carnot_zbo_power_kw",
    "DesignedStage",
    "VehicleBlueprintDesign",
    "design_stage_blueprint",
    # Market & Opportunity Evaluator
    "amm_impact_k",
    "macro_export_price",
    "SpotQuote",
    "quote_spot_trade",
    "clear_uniform_price_batch",
    "MarketOpportunity",
    "evaluate_market_opportunities",
    # Industrial Modules, UtilityTariff & Catalog Economics
    "DEFAULT_MASS_DRIVER_EFFICIENCY",
    "DEFAULT_MASS_DRIVER_CAPEX_PER_LAUNCH_USD",
    "DEFAULT_COMPUTE_PFLOPS_PER_MODULE",
    "DEFAULT_COMPUTE_POWER_KW_PER_MODULE",
    "SOLAR_CONSTANT_KW_PER_M2_1AU",
    "DEFAULT_SOLAR_TX_AREA_M2_PER_MODULE",
    "DEFAULT_SOLAR_CELL_EFFICIENCY",
    "DEFAULT_BEAM_TX_EFFICIENCY",
    "UtilityTariff",
    "validate_utility_tariff",
    "MassDriverQuote",
    "evaluate_mass_driver_launch",
    "ComputeClusterQuote",
    "evaluate_compute_cluster",
    "SolarPowerTransmitterQuote",
    "evaluate_solar_power_transmitter",
    "UtilityTariffAnalysis",
    "evaluate_utility_tariff",
    "recommend_utility_tariff",
    "RecipeProfitability",
    "evaluate_recipe_profitability",
    "evaluate_catalog_recipes",
    "CatalogEconomics",
    "extract_catalog_economics",
]
