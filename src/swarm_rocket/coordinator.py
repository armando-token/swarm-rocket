"""SingleWriterCoordinator, 3-level crash reconciler, and mode factory (Fix B5, B6, B7, B8)."""

from __future__ import annotations

from dataclasses import replace
import asyncio
import inspect
import json
from typing import Any, Callable, Coroutine, Dict, List, Literal, Mapping, Optional, Protocol, Set, Tuple

from .adapter import classify_lookup_result
from .contracts import (
    AckStatus,
    ActionCommand,
    ActionProposal,
    ENERGY_KWH_TO_KJ,
    MASS_T_TO_KG,
    ObservationEnvelope,
    REPAIR_ACTIONS,
    SAFETY_GATED_ACTIONS,
    SubmitReceipt,
    make_action_id,
    to_json_compatible,
)
from .ledger import DurableLedger, parse_attempt_from_proposal_id
from .transports import RateLimitError


class EnvAdapter(Protocol):
    supports_idempotency: bool
    supports_action_lookup: bool

    async def snapshot(self) -> Dict[str, Any] | ObservationEnvelope: ...

    async def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]: ...

    async def commit(self, cmd: ActionCommand) -> SubmitReceipt | Dict[str, Any]: ...


class AdapterEnvWrapper:
    """Async EnvAdapter wrapper around a synchronous SwarmAdapter."""

    def __init__(self, adapter: Any, unit_id: str = "coordinator"):
        self.adapter = adapter
        self.unit_id = unit_id

    @property
    def supports_idempotency(self) -> bool:
        return bool(self.adapter.server_supports_idempotency)

    @property
    def supports_action_lookup(self) -> bool:
        return bool(self.adapter.server_supports_action_lookup)

    async def snapshot(self) -> ObservationEnvelope:
        if hasattr(self.adapter, "observe_async"):
            return await self.adapter.observe_async(self.unit_id)
        res = self.adapter.observe(self.unit_id)
        return await res if inspect.isawaitable(res) else res

    async def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup or not hasattr(self.adapter.transport, "lookup_action"):
            return None
        res = self.adapter.transport.lookup_action(action_id)
        return await res if inspect.isawaitable(res) else res

    async def commit(self, cmd: ActionCommand) -> SubmitReceipt:
        # Route through SwarmAdapter.submit/submit_async so in_flight tracking, journal,
        # RateLimitError propagation, and UNCERTAIN_TRANSPORT handling remain consistent.
        if hasattr(self.adapter, "submit_async"):
            return await self.adapter.submit_async(cmd)
        res = self.adapter.submit(cmd)
        return await res if inspect.isawaitable(res) else res


def _extract_energy_kj(data: Dict[str, Any]) -> float:
    """Extract canonical SI energy_kj (Fix B5: zero bare energy_kwh lookups)."""
    resources = data.get("resources", {})
    for src in (resources, data):
        for key in ("energy_kj", "net_allocatable_kj", "coarse_energy_kj"):
            if key in src and src[key] is not None:
                return float(src[key])
    return 0.0


def _normalize_reserves_dict(raw_reserves: Mapping[str, Any]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for k, v in raw_reserves.items():
        if k == "energy_kwh":
            out["energy_kj"] = float(v) * ENERGY_KWH_TO_KJ
        elif k == "energy_mj":
            out["energy_kj"] = float(v) * 1000.0
        elif k == "energy_j":
            out["energy_kj"] = float(v) * 0.001
        elif k == "fuel_t":
            out["fuel_kg"] = float(v) * MASS_T_TO_KG
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[str(k)] = float(v)
    return out


def _extract_snapshot(live: ObservationEnvelope | Dict[str, Any]) -> Dict[str, Any]:
    if isinstance(live, ObservationEnvelope):
        return {
            "match_id": live.match_id,
            "state_rev": int(live.state_rev),
            "world_tick": int(live.world_tick),
            "resources": dict(live.resources),
            "reserves": dict(live.reserves),
            "energy_kj": _extract_energy_kj({"resources": live.resources}),
            "ore": float(live.resources.get("ore", live.resources.get("raw_ore", 0.0))),
            "assets": {k: v.to_dict() for k, v in live.assets.items()},
            "last_applied_action_ids": tuple(live.last_applied_action_ids),
            "raw_state": dict(live.raw_state),
            "phase": live.phase,
            "raw": live.to_dict(),
        }
    resources = dict(live.get("resources", {}))
    reserves = _normalize_reserves_dict(live.get("reserves", {}))
    raw_state = dict(live.get("state", {}))
    assets_raw = live.get("assets", {})
    assets: Dict[str, Dict[str, Any]] = {}
    for k, v in assets_raw.items():
        assets[k] = v.to_dict() if hasattr(v, "to_dict") else dict(v)
    return {
        "match_id": str(live.get("match_id", "")),
        "state_rev": int(live.get("state_rev", live.get("revision", 0))),
        "world_tick": int(live.get("world_tick", live.get("cycle", 0))),
        "resources": resources,
        "reserves": reserves,
        "energy_kj": _extract_energy_kj(live),
        "ore": float(resources.get("ore", resources.get("raw_ore", live.get("raw_ore", live.get("ore", 0.0))))),
        "assets": assets,
        "last_applied_action_ids": tuple(live.get("last_applied_action_ids", ())),
        "raw_state": raw_state,
        "phase": str(live.get("phase", raw_state.get("phase", ""))),
        "raw": dict(live),
    }


def _asset_view(snap: Dict[str, Any], asset_id: str) -> Dict[str, Any]:
    assets = snap.get("assets", {})
    a = assets.get(asset_id)
    if a is None:
        return {}
    return a.to_dict() if hasattr(a, "to_dict") else dict(a)


def _expected_post_matches(exp: Dict[str, Any], live: Dict[str, Any], asset_id: str) -> bool:
    if not exp:
        return True
    live_asset = _asset_view(live, asset_id)
    for k, v in exp.items():
        if k in live_asset:
            if live_asset[k] != v:
                return False
        elif k in live.get("resources", {}):
            if abs(float(live["resources"][k]) - float(v)) > 1e-3:
                return False
        elif k == "phase" and live.get("phase"):
            if live["phase"] != v:
                return False
        elif k in live.get("raw_state", {}):
            if live["raw_state"][k] != v:
                return False
        elif k in live.get("raw", {}):
            if live["raw"][k] != v:
                return False
        else:
            return False
    return True


class SingleWriterCoordinator:
    """Single-writer deterministic coordinator with durable WAL ledger and 3-level reconciler."""

    TRACKED_RESOURCES: Tuple[str, ...] = (
        "energy_kj",
        "fuel_kg",
        "propellant_kg",
        "ore",
        "refined",
        "metal",
        "parts",
    )

    def __init__(
        self,
        env: Any,
        ledger: DurableLedger,
        mode: str = "single-async",
        max_concurrency: int = 3,
        max_actions_per_cycle: int = 1,
        required_quorum_roles: Tuple[str, ...] = ("logistics", "maintenance"),
        quorum_window_ms: float = 25.0,
        auto_confirm_accepted: bool = True,
        unit_id: str = "coordinator",
        confirm_mode: Optional[Literal["next_obs", "receipt"]] = None,
        recipes: Optional[Mapping[str, Any]] = None,
        domain: Optional[Literal["mission", "industry"]] = None,
        tick_ms: int = 1000,
        max_stale_ticks: int = 0,
    ):
        if hasattr(env, "observe") and not hasattr(env, "snapshot"):
            self.env: EnvAdapter = AdapterEnvWrapper(env, unit_id=unit_id)
        else:
            self.env = env
        self.ledger = ledger
        self.mode = mode
        self.max_concurrency = max_concurrency
        self.sem = asyncio.Semaphore(max_concurrency)
        self.max_actions_per_cycle = max_actions_per_cycle
        self.required_quorum_roles = set(required_quorum_roles)
        self.quorum_window_ms = quorum_window_ms
        if confirm_mode == "next_obs":
            eff_auto_confirm = False
        elif confirm_mode == "receipt":
            eff_auto_confirm = True
        elif confirm_mode is None:
            eff_auto_confirm = bool(auto_confirm_accepted)
        else:
            raise ValueError(f"Unsupported confirm_mode: {confirm_mode!r}")
        self.auto_confirm_accepted = eff_auto_confirm
        self.confirm_mode: Literal["next_obs", "receipt"] = (
            confirm_mode if confirm_mode is not None else ("receipt" if eff_auto_confirm else "next_obs")
        )
        self.recipes: Optional[Dict[str, Any]] = dict(recipes) if recipes is not None else None
        self.domain = domain
        self.tick_ms = max(1, int(tick_ms))
        self.max_stale_ticks = max(0, int(max_stale_ticks))
        self._asset_locks: Dict[str, asyncio.Lock] = {}
        self._nivel0_lock = asyncio.Lock()

    def _clear_adapter_in_flight(self, action_id: str) -> None:
        adapter = getattr(self.env, "adapter", None)
        in_flight = getattr(adapter, "in_flight", None)
        if isinstance(in_flight, dict):
            in_flight.pop(action_id, None)

    def _get_asset_lock(self, asset_id: str) -> asyncio.Lock:
        lock = self._asset_locks.get(asset_id)
        if lock is None:
            lock = asyncio.Lock()
            self._asset_locks[asset_id] = lock
        return lock

    async def reconcile_unresolved(
        self,
        match_id: str,
        live_obs: Any = None,
        *,
        include_pre_dispatch: bool = True,
    ) -> List[Tuple[str, str]]:
        """3-level reconciler: pre-dispatch crash (B6) -> lookup/echo -> State-Diff (B5, B7) -> quarantine."""
        outcomes: List[Tuple[str, str]] = []
        rows = self.ledger.unresolved(match_id)
        if not rows:
            return outcomes

        for row in rows:
            aid = row["action_id"]
            asset_id = row["asset_id"]
            pre = json.loads(row["pre_state_json"])
            exp = json.loads(row["expected_post_json"])

            # Level 1 (Fix B6): Pre-network crash in INTENT_WRITTEN NEVER hit the wire.
            # Only close INTENT_WRITTEN when include_pre_dispatch=True (startup/crash recovery);
            # mid-batch reconciliation leaves queued sibling INTENT_WRITTEN intents untouched.
            if row["status"] == "INTENT_WRITTEN":
                if not include_pre_dispatch:
                    continue
                live = _extract_snapshot(live_obs if live_obs is not None else await self.env.snapshot())
                self.ledger.update_status(
                    aid,
                    AckStatus.RECONCILED_NOT_APPLIED.value,
                    live["state_rev"],
                    {"via": "CRASH_PRE_DISPATCH"},
                )
                self._clear_adapter_in_flight(aid)
                outcomes.append((aid, AckStatus.RECONCILED_NOT_APPLIED.value))
                continue

            live = _extract_snapshot(live_obs if live_obs is not None else await self.env.snapshot())
            live_rev = live["state_rev"]
            base_rev = int(row["base_revision"])

            # Level 2a: Action echo in live.last_applied_action_ids
            if aid in live["last_applied_action_ids"]:
                self.ledger.update_status(
                    aid,
                    AckStatus.COMMITTED.value,
                    live_rev,
                    {"via": "OBS_LAST_APPLIED_ACTION_IDS"},
                )
                self._clear_adapter_in_flight(aid)
                outcomes.append((aid, AckStatus.RECONCILED_APPLIED.value))
                continue

            # Level 2b: Server GET /actions/{id} lookup
            if getattr(self.env, "supports_action_lookup", False):
                found = await self.env.lookup_action(aid)
                l_state, l_rev = classify_lookup_result(found, confirm_mode=self.confirm_mode)
                if l_state == "APPLIED":
                    new_rev = l_rev if l_rev is not None else live_rev
                    self.ledger.update_status(
                        aid,
                        AckStatus.COMMITTED.value,
                        new_rev,
                        {"via": "SERVER_LOOKUP", **(found or {})},
                    )
                    self._clear_adapter_in_flight(aid)
                    outcomes.append((aid, AckStatus.RECONCILED_APPLIED.value))
                    continue
                if l_state == "NOT_APPLIED":
                    new_rev = l_rev if l_rev is not None else live_rev
                    self.ledger.update_status(
                        aid,
                        AckStatus.RECONCILED_NOT_APPLIED.value,
                        new_rev,
                        {"via": "SERVER_LOOKUP_REJECTED", **(found or {})},
                    )
                    self._clear_adapter_in_flight(aid)
                    outcomes.append((aid, AckStatus.RECONCILED_NOT_APPLIED.value))
                    continue

            # Level 0/1 State-Diff fallback (Fix B5: energy_kj, Fix B7 + M3: solar & multi-action tolerance)
            pre_e_kj = _extract_energy_kj(pre)
            live_e_kj = live["energy_kj"]
            d_energy_kj = round(pre_e_kj - live_e_kj, 3)
            energy_req_kj = float(row["energy_req_kj"])
            pre_asset = _asset_view(pre, asset_id)
            live_asset = _asset_view(live, asset_id)
            asset_changed = pre_asset != live_asset

            pre_res = pre.get("resources", {})
            live_res = live.get("resources", {})
            pre_raw_state = pre.get("raw_state", pre.get("state", {}))
            live_raw_state = live.get("raw_state", {})
            pre_phase = str(pre.get("phase") or pre_raw_state.get("phase") or "")
            live_phase = str(live.get("phase") or "")
            non_energy_changed = any(
                abs(float(pre_res.get(rk, 0.0)) - float(live_res.get(rk, 0.0))) > 1e-3
                for rk in ("fuel_kg", "propellant_kg", "ore", "refined", "metal", "parts", "solar_arrays", "batches")
                if rk in pre_res or rk in live_res
            )
            state_changed = (
                live_phase != pre_phase
                or non_energy_changed
                or live_raw_state.get("pad_locked_by") != pre_raw_state.get("pad_locked_by")
                or live_raw_state.get("vehicle_ready") != pre_raw_state.get("vehicle_ready")
            )
            exp_matched = _expected_post_matches(exp, live, asset_id)
            pre_snap_norm = pre if "raw_state" in pre else _extract_snapshot(pre)
            exp_changed = bool(exp) and exp_matched and not _expected_post_matches(exp, pre_snap_norm, asset_id)

            if (
                live_rev == base_rev
                and not asset_changed
                and not exp_changed
                and not state_changed
                and abs(d_energy_kj) < 1e-6
            ):
                if live["world_tick"] > int(row["expires_at_tick"]):
                    self.ledger.update_status(
                        aid,
                        AckStatus.RECONCILED_NOT_APPLIED.value,
                        live_rev,
                        {"via": "LEVEL0_EXPIRED"},
                    )
                    self._clear_adapter_in_flight(aid)
                    outcomes.append((aid, AckStatus.RECONCILED_NOT_APPLIED.value))
                else:
                    # Pre-expiry unchanged IN_FLIGHT/IN_FLIGHT_ACKED stays pending, preserving single-flight lock
                    outcomes.append((aid, AckStatus.PENDING.value))
                continue

            pre_tick = int(pre.get("world_tick", live["world_tick"]))
            ticks_elapsed = max(0, int(live["world_tick"]) - pre_tick)
            solar_arrays = float(live_res.get("solar_arrays", live.get("raw_state", {}).get("solar_arrays", 0.0)))
            solar_output = float(
                live.get("raw_state", {}).get("solar_output", live.get("raw_state", {}).get("solar_gen", 0.0))
            )
            solar_bound_kj = max(0.0, solar_arrays * solar_output * ticks_elapsed * ENERGY_KWH_TO_KJ)

            rev_advanced = live_rev > base_rev or (
                not getattr(self.env, "supports_idempotency", True) and live_rev >= base_rev
            )
            if energy_req_kj > 0.0:
                exact_e = abs(d_energy_kj - energy_req_kj) < 1e-2
                solar_or_multi_e = ((bool(exp) and exp_matched) or asset_changed or state_changed) and (
                    d_energy_kj >= energy_req_kj - solar_bound_kj - 1e-2
                    or (live_rev > base_rev)
                    or (solar_arrays > 0.0 and ticks_elapsed > 0)
                )
                energy_ok = exact_e or solar_or_multi_e
            else:
                energy_ok = True

            evidence_present = (
                bool(exp)
                or energy_req_kj > 0.0
                or asset_changed
                or state_changed
                or row["status"] == "IN_FLIGHT_ACKED"
            )
            post_ok = rev_advanced and exp_matched and energy_ok and evidence_present

            if post_ok:
                self.ledger.update_status(
                    aid,
                    AckStatus.COMMITTED.value,
                    live_rev,
                    {"via": "STATE_DIFF_POSTCONDITION_MATCH", "energy_delta_kj": d_energy_kj},
                )
                self._clear_adapter_in_flight(aid)
                outcomes.append((aid, AckStatus.RECONCILED_APPLIED.value))
            elif live["world_tick"] > int(row["expires_at_tick"]) and not asset_changed:
                self.ledger.update_status(
                    aid,
                    AckStatus.RECONCILED_NOT_APPLIED.value,
                    live_rev,
                    {"via": "EXPIRED_WITHOUT_OBSERVED_EFFECT"},
                )
                self._clear_adapter_in_flight(aid)
                outcomes.append((aid, AckStatus.RECONCILED_NOT_APPLIED.value))
            else:
                self.ledger.quarantine(
                    match_id,
                    asset_id,
                    aid,
                    f"AMBIGUOUS_DIFF:rev={base_rev}->{live_rev},dE_kj={d_energy_kj}",
                )
                self._clear_adapter_in_flight(aid)
                outcomes.append((aid, AckStatus.AMBIGUOUS_HALT.value))

        return outcomes

    def _to_verifier_snapshot(
        self,
        live_state: ObservationEnvelope | Dict[str, Any],
        snap: Dict[str, Any],
        eff_recipes: Dict[str, Any],
    ) -> Any:
        from .contracts import coerce_asset_dict
        from .verify_action import envelope_to_snapshot

        if isinstance(live_state, ObservationEnvelope):
            env = live_state
        else:
            raw = snap["raw"]
            env = ObservationEnvelope(
                match_id=snap["match_id"] or "match-unknown",
                episode_id=str(raw.get("episode_id", f"{snap['match_id']}-s0")),
                scenario_id=str(raw.get("scenario_id", raw.get("scenario", "ScenarioUnknown"))),
                seed=int(raw.get("seed", 0)),
                state_rev=snap["state_rev"],
                world_tick=snap["world_tick"],
                world_ts_ms=int(raw.get("world_ts_ms", snap["world_tick"] * self.tick_ms)),
                obs_age_ms=int(raw.get("obs_age_ms", 0)),
                sensor_ages_ms={str(k): int(v) for k, v in raw.get("sensor_ages_ms", {}).items()},
                phase=snap["phase"] or "PRE_LAUNCH",
                milestones=tuple(str(m) for m in raw.get("milestones", ())),
                resources=dict(snap["resources"]),
                reserves=dict(snap["reserves"]),
                assets=coerce_asset_dict(snap["assets"]),
                queues=tuple(dict(q) for q in raw.get("queues", ())),
                raw_state=dict(snap["raw_state"]),
            )
        if self.domain is not None:
            eff_domain: Literal["mission", "industry"] = self.domain
        else:
            ind_assets = {
                "fab-1", "main_shop", "main_shop_2", "miner-1", "refinery-1",
                "aux_unit", "assembler", "bay_1", "bay_2", "line_0", "ext_0", "ref_0", "fab_0",
            }
            if any(k in env.assets or k.startswith(("line_", "bay_")) for k in env.assets) or "batches" in env.resources:
                eff_domain = "industry"
            else:
                eff_domain = "mission"
        horizon_deadline = int(env.raw_state.get("max_ticks", max(env.world_tick + 10, 25)))
        return envelope_to_snapshot(
            env,
            tick_ms=self.tick_ms,
            domain=eff_domain,
            recipes=eff_recipes,
            horizon_deadline=horizon_deadline,
        )

    def arbitrate(
        self,
        proposals: List[ActionProposal],
        live_state: ObservationEnvelope | Dict[str, Any],
        *,
        recipes: Optional[Mapping[str, Any]] = None,
    ) -> Tuple[List[ActionCommand], List[Tuple[str, str]], int]:
        """Deterministic arbitration: quorum, revision freshness, maintenance veto (B8), SI reserves/resources (M6), disjoint assets."""
        snap = _extract_snapshot(live_state)
        match_id = snap["match_id"] or "match-unknown"
        live_rev = snap["state_rev"]
        live_tick = snap["world_tick"]

        seen_roles = {p.origin for p in proposals}
        prop_revs = [int(p.expected_rev) for p in proposals if p.expected_rev is not None]
        auth_rev = max([live_rev] + prop_revs)

        energy_cap_kj = snap["energy_kj"]
        vetoed: Set[str] = set()
        for q in self.ledger.quarantined_assets(match_id):
            vetoed.add(q["asset_id"])
        for p in proposals:
            if p.energy_cap_hint_kj is not None:
                energy_cap_kj = min(energy_cap_kj, float(p.energy_cap_hint_kj))
            vetoed.update(p.veto_assets)

        actionable = [p for p in proposals if not p.action_type.startswith("ATTEST_")]

        def _prop_action_id(p: ActionProposal) -> str:
            base_rev = live_rev if p.expected_rev is None else int(p.expected_rev)
            att = parse_attempt_from_proposal_id(p.proposal_id)
            return make_action_id(match_id, base_rev, p.origin, p.asset_id, p.action_type, attempt=att)

        actionable.sort(
            key=lambda p: (-int(p.priority), p.origin, p.asset_id, p.action_type, _prop_action_id(p))
        )

        approved: List[ActionCommand] = []
        rejected: List[Tuple[str, str]] = []
        used_assets: Set[str] = set()
        reserves_map: Dict[str, float] = dict(snap.get("reserves", {}))
        rem_resources: Dict[str, float] = {}
        for rk in self.TRACKED_RESOURCES:
            if rk == "energy_kj":
                rem_resources[rk] = float(energy_cap_kj)
            else:
                rem_resources[rk] = float(snap["resources"].get(rk, snap.get(rk, 0.0)))
        for rk, rv in snap["resources"].items():
            if rk not in rem_resources and isinstance(rv, (int, float)) and not isinstance(rv, bool):
                rem_resources[rk] = float(rv)

        eff_recipes: Optional[Dict[str, Any]] = (
            dict(recipes) if recipes is not None else (dict(self.recipes) if self.recipes is not None else None)
        )
        v_snap = self._to_verifier_snapshot(live_state, snap, eff_recipes) if eff_recipes is not None else None
        if eff_recipes is not None:
            from .verify_action import step_snapshot, verify_action

        quorum_ok = self.required_quorum_roles.issubset(seen_roles)

        for p in actionable:
            aid = _prop_action_id(p)
            if p.expires_at_tick > 0 and p.expires_at_tick < live_tick:
                rejected.append((aid, "EXPIRED"))
                continue
            if p.expected_rev is not None and int(p.expected_rev) < auth_rev:
                rejected.append((aid, f"STALE_REVISION:{p.expected_rev}<{auth_rev}"))
                continue
            # Fix B8: Apply quorum to ALL SAFETY_GATED_ACTIONS
            if p.action_type in SAFETY_GATED_ACTIONS and not quorum_ok:
                rejected.append((aid, "QUORUM_INCOMPLETE"))
                continue
            # Fix B8: Block ALL non-REPAIR_ACTIONS on any vetoed/quarantined asset
            if p.asset_id in vetoed and p.action_type not in REPAIR_ACTIONS:
                rejected.append((aid, "MAINTENANCE_VETO"))
                continue
            if p.asset_id in used_assets:
                rejected.append((aid, "ASSET_CONFLICT"))
                continue

            if "energy_kwh" in p.resource_req and "energy_kj" not in p.resource_req:
                raise KeyError("Non-canonical energy_kwh in proposal.resource_req; expected SI energy_kj")

            if eff_recipes is not None and v_snap is not None:
                vr = verify_action(v_snap, p.action_type, eff_recipes, max_stale_ticks=self.max_stale_ticks)
                if not vr.ok:
                    rejected.append((aid, f"VERIFIER_{vr.code}"))
                    continue

            allow_dip = bool(
                p.params.get("allow_reserve_dip")
                or p.precondition.get("allow_reserve_dip")
                or (
                    eff_recipes is not None
                    and p.action_type in eff_recipes
                    and getattr(eff_recipes[p.action_type], "allow_reserve_dip", False)
                )
            )

            req_norm: Dict[str, float] = {}
            for rk, rv in p.resource_req.items():
                norm_k = "ore" if rk == "raw_ore" else str(rk)
                req_norm[norm_k] = req_norm.get(norm_k, 0.0) + float(rv)

            res_rej_reason: Optional[str] = None
            check_keys = list(self.TRACKED_RESOURCES)
            for rk in req_norm:
                if rk not in check_keys:
                    check_keys.append(rk)
            for rk in check_keys:
                req_v = req_norm.get(rk, 0.0)
                if req_v <= 0.0:
                    continue
                avail = float(rem_resources.get(rk, 0.0))
                reserve = 0.0 if allow_dip else float(reserves_map.get(rk, 0.0))
                alloc = max(0.0, avail - reserve)
                if req_v > alloc + 1e-9:
                    if rk == "energy_kj":
                        res_rej_reason = "INSUFFICIENT_ENERGY_RESERVE"
                    else:
                        res_rej_reason = f"INSUFFICIENT_{rk.upper()}_RESERVE"
                    break
            if res_rej_reason is not None:
                rejected.append((aid, res_rej_reason))
                continue

            if len(approved) >= self.max_actions_per_cycle:
                rejected.append((aid, "TURN_ACTION_CAP"))
                continue

            base_rev = live_rev if p.expected_rev is None else int(p.expected_rev)
            created_ms = int(snap["raw"].get("world_ts_ms", live_tick * self.tick_ms))
            expires_ms = created_ms + int(p.ttl_ms)
            cmd = ActionCommand(
                match_id=match_id,
                action_id=aid,
                proposal_id=p.proposal_id,
                origin=p.origin,
                asset_id=p.asset_id,
                action_type=p.action_type,
                params=dict(p.params),
                resource_req=dict(p.resource_req),
                precondition=dict(p.precondition),
                expected_rev=base_rev,
                expires_at_tick=int(p.expires_at_tick or (live_tick + 2)),
                ttl_ms=int(p.ttl_ms),
                priority=int(p.priority),
                veto_assets=tuple(p.veto_assets),
                expected_post=dict(p.expected_post),
                evidence=dict(p.evidence),
                advisor_meta=dict(p.advisor_meta),
                energy_cap_hint_kj=p.energy_cap_hint_kj,
                created_at_world_ms=created_ms,
                expires_at_ms=expires_ms,
                idempotency_key=aid,
                expected_fingerprint_hint={
                    "asset_id": p.asset_id,
                    "pre_rev": live_rev,
                    "pre_world_tick": live_tick,
                    "pre_energy_kj": energy_cap_kj,
                    "pre_resources": dict(snap["resources"]),
                    "pre_phase": snap["phase"],
                    "expected_post": dict(p.expected_post),
                    "energy_req_kj": float(req_norm.get("energy_kj", 0.0)),
                },
            )
            approved.append(cmd)
            used_assets.add(p.asset_id)
            for rk, req_v in req_norm.items():
                if rk in rem_resources:
                    rem_resources[rk] = round(rem_resources[rk] - req_v, 6)
            if eff_recipes is not None and v_snap is not None and p.action_type in eff_recipes:
                v_snap = step_snapshot(v_snap, p.action_type, eff_recipes, advance_tick=False)

        return approved, rejected, auth_rev

    async def _commit_one(self, match_id: str, cmd: ActionCommand) -> Dict[str, Any]:
        """Dispatch single command with per-asset single-flight lock; retry ONLY pre-commit 429 (Fix B7, B8)."""
        asset_lock = self._get_asset_lock(cmd.asset_id)
        async with asset_lock:
            self.ledger.update_status(cmd.action_id, "IN_FLIGHT")
            for attempt in range(1, 4):
                try:
                    async with self.sem:
                        raw_rcpt = await self.env.commit(cmd)
                except RateLimitError:
                    # Fix B8: Only pre-commit HTTP 429 is safely retried with deterministic backoff
                    if attempt == 3:
                        self.ledger.update_status(
                            cmd.action_id,
                            AckStatus.RECONCILED_NOT_APPLIED.value,
                            receipt={"via": "RATE_LIMIT_RETRY_EXHAUSTED"},
                        )
                        return {"action_id": cmd.action_id, "status": "RETRY_EXHAUSTED"}
                    await asyncio.sleep(0.002 * (2 ** (attempt - 1)))
                    continue
                except (TimeoutError, ConnectionError) as exc:
                    # Fix B8: NEVER retry TimeoutError / ConnectionResetError after dispatch!
                    reconciled = await self.reconcile_unresolved(match_id, include_pre_dispatch=False)
                    return {
                        "action_id": cmd.action_id,
                        "status": AckStatus.UNCERTAIN_TRANSPORT.value,
                        "reason": str(exc),
                        "reconciled": reconciled,
                    }

                rcpt_dict = raw_rcpt.to_dict() if hasattr(raw_rcpt, "to_dict") else dict(raw_rcpt)
                status_val = str(rcpt_dict.get("state", rcpt_dict.get("ack_status", AckStatus.ACCEPTED.value)))
                new_rev = rcpt_dict.get("server_revision", rcpt_dict.get("new_revision"))

                if status_val == AckStatus.ACCEPTED.value:
                    cur_row = self.ledger.get_intent(cmd.action_id)
                    if cur_row is None or cur_row.get("status") != "IN_FLIGHT_ACKED":
                        self.ledger.update_status(cmd.action_id, "IN_FLIGHT_ACKED", new_rev, rcpt_dict)
                    if self.auto_confirm_accepted:
                        self.ledger.update_status(cmd.action_id, AckStatus.COMMITTED.value, new_rev, rcpt_dict)
                        self._clear_adapter_in_flight(cmd.action_id)
                    return rcpt_dict
                if status_val == AckStatus.UNCERTAIN_TRANSPORT.value:
                    reconciled = await self.reconcile_unresolved(match_id, include_pre_dispatch=False)
                    return {
                        "action_id": cmd.action_id,
                        "status": AckStatus.UNCERTAIN_TRANSPORT.value,
                        "reconciled": reconciled,
                    }

                # Explicit server rejection (STALE, CONFLICT, INVALID, EXPIRED)
                cur_row = self.ledger.get_intent(cmd.action_id)
                if cur_row is None or cur_row.get("status") != AckStatus.RECONCILED_NOT_APPLIED.value:
                    self.ledger.update_status(cmd.action_id, AckStatus.RECONCILED_NOT_APPLIED.value, new_rev, rcpt_dict)
                self._clear_adapter_in_flight(cmd.action_id)
                return rcpt_dict

        return {"action_id": cmd.action_id, "status": "RETRY_EXHAUSTED"}

    def _write_intent_or_retry(
        self, cmd: ActionCommand, pre_snap: Dict[str, Any]
    ) -> Tuple[ActionCommand, bool, str]:
        ok, reason = self.ledger.write_intent(cmd, pre_snap)
        if not ok and reason == "DUPLICATE_PROPOSAL_OR_ACTION":
            try:
                retry_cmd = self.ledger.prepare_retry(cmd)
            except ValueError:
                return cmd, ok, reason
            ok, reason = self.ledger.write_intent(retry_cmd, pre_snap)
            return retry_cmd, ok, reason
        return cmd, ok, reason

    async def execute_cycle(
        self,
        match_id: str,
        specialist_fns: Dict[str, Callable[[], Coroutine[Any, Any, List[ActionProposal]] | List[ActionProposal]]],
    ) -> Dict[str, Any]:
        """Reconcile any unresolved intents, gather proposals, arbitrate, persist WAL intent, and commit."""
        await self.reconcile_unresolved(match_id)
        live_raw = await self.env.snapshot()
        live = _extract_snapshot(live_raw)

        async def _guarded(fn: Callable[[], Any]) -> List[ActionProposal]:
            async with self.sem:
                res = fn()
                if inspect.isawaitable(res):
                    return await asyncio.wait_for(res, timeout=max(0.05, self.quorum_window_ms / 1000.0))
                return list(res)

        results = await asyncio.gather(*(_guarded(fn) for fn in specialist_fns.values()), return_exceptions=True)
        proposals = [p for batch in results if isinstance(batch, list) for p in batch]
        approved, rejected, auth_rev = self.arbitrate(proposals, live_raw)

        ready_ids: List[str] = []
        receipts: List[Dict[str, Any]] = []

        if not getattr(self.env, "supports_idempotency", True):
            # Fix B7: In Nivel 0/1 sequential dispatch, re-observe pre_snap & write_intent right before each commit
            # so cumulative energy deltas (E1 + E2) never falsely trigger AMBIGUOUS_HALT.
            async with self._nivel0_lock:
                for cmd in approved:
                    fresh_snap = _extract_snapshot(await self.env.snapshot())
                    cmd_seq = replace(cmd, expected_rev=fresh_snap["state_rev"])
                    cmd_seq, ok, reason = self._write_intent_or_retry(cmd_seq, fresh_snap)
                    if not ok:
                        rejected.append((cmd_seq.action_id, reason))
                        continue
                    ready_ids.append(cmd_seq.action_id)
                    receipts.append(await self._commit_one(match_id, cmd_seq))
        else:
            pre_raw = await self.env.snapshot() if auth_rev > live["state_rev"] else live_raw
            pre_snap = _extract_snapshot(pre_raw)

            ready: List[ActionCommand] = []
            for cmd in approved:
                cmd, ok, reason = self._write_intent_or_retry(cmd, pre_snap)
                if not ok:
                    rejected.append((cmd.action_id, reason))
                else:
                    ready.append(cmd)
            ready_ids = [c.action_id for c in ready]

            if self.max_actions_per_cycle > 1 and len(ready) > 1:
                receipts = list(await asyncio.gather(*(self._commit_one(match_id, c) for c in ready)))
            else:
                receipts = [await self._commit_one(match_id, c) for c in ready]

        return {
            "approved": ready_ids,
            "rejected": rejected,
            "receipts": receipts,
        }


SwarmCoordinator = SingleWriterCoordinator


def create_coordinator(mode: str = "single-async", **kwargs: Any) -> Any:
    """Factory hook routing single-async to SingleWriterCoordinator and swarm-3/4 lazily to coordinator_swarm."""
    if mode == "single-async":
        return SingleWriterCoordinator(mode=mode, **kwargs)
    if mode in ("swarm-3", "swarm-4"):
        from .coordinator_swarm import SequentialSwarmCoordinator

        return SequentialSwarmCoordinator(mode=mode, **kwargs)
    raise ValueError(f"Unsupported coordinator mode: {mode!r}")
