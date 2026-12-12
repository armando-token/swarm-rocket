"""5-stage SwarmAdapter with SI unit normalization and generic Nivel 0 reconciliation (Fix B1, B2)."""

from __future__ import annotations

from collections import deque
import inspect
from typing import Any, Callable, Deque, Dict, List, Literal, Mapping, Optional, Tuple

from .contracts import (
    AckStatus,
    ActionCommand,
    ActionProposal,
    AssetAvailability,
    AssetState,
    ENERGY_KWH_TO_KJ,
    ObservationEnvelope,
    REPAIR_ACTIONS,
    RawObservation,
    ReconcileOutcome,
    SubmitReceipt,
    coerce_asset_dict,
    make_action_id,
    to_kg,
    to_kj,
    to_m,
)
from .ledger import parse_attempt_from_proposal_id


def classify_lookup_result(
    found: Optional[Mapping[str, Any]],
    *,
    confirm_mode: Literal["next_obs", "receipt"] = "next_obs",
) -> Tuple[Literal["APPLIED", "NOT_APPLIED", "PENDING"], Optional[int]]:
    """Classify a GET /actions/{id} response strictly without trusting non-terminal or empty objects."""
    if not found:
        return "PENDING", None
    rev = found.get("server_revision", found.get("new_revision"))
    if found.get("applied") is False:
        return "NOT_APPLIED", rev
    st = str(found.get("state") or found.get("status") or "").strip().upper()
    if st in (
        "REJECTED_STALE",
        "REJECTED_CONFLICT",
        "REJECTED_INVALID",
        "REJECTED",
        "EXPIRED",
        "RECONCILED_NOT_APPLIED",
        "FAILED",
        "CANCELLED",
        "CANCELED",
        "NOT_APPLIED",
    ):
        return "NOT_APPLIED", rev
    if found.get("applied") is True or st in (
        "COMMITTED",
        "APPLIED",
        "RECONCILED_APPLIED",
        "COMPLETED",
        "SUCCEEDED",
    ):
        return "APPLIED", rev
    if st == "ACCEPTED" and confirm_mode == "receipt":
        return "APPLIED", rev
    return "PENDING", rev


def _normalize_resources_to_si(raw_resources: Mapping[str, Any], raw_state: Mapping[str, Any]) -> Dict[str, float]:
    """Normalize resource quantities into canonical SI keys (energy_kj, fuel_kg, propellant_kg)."""
    out: Dict[str, float] = {}

    # Copy scalar numeric resources first (except raw non-SI aliases handled below)
    skip_keys = {
        "energy",
        "energy_kwh",
        "energy_mj",
        "energy_j",
        "energy_cap",
        "energy_cap_kwh",
        "coarse_energy_kwh",
        "net_allocatable_kwh",
        "fuel",
        "fuel_t",
        "propellant_t",
        "outpost_energy",
    }
    for k, v in raw_resources.items():
        if k not in skip_keys and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)

    # Energy -> energy_kj
    if "energy_kj" in raw_resources:
        out["energy_kj"] = float(raw_resources["energy_kj"])
    elif "energy_kwh" in raw_resources:
        out["energy_kj"] = to_kj(float(raw_resources["energy_kwh"]), "kWh")
    elif "energy_mj" in raw_resources:
        out["energy_kj"] = to_kj(float(raw_resources["energy_mj"]), "MJ")
    elif "energy_j" in raw_resources:
        out["energy_kj"] = to_kj(float(raw_resources["energy_j"]), "J")
    elif "energy" in raw_resources:
        out["energy_kj"] = to_kj(float(raw_resources["energy"]), "kWh")
    elif "energy_kj" in raw_state:
        out["energy_kj"] = float(raw_state["energy_kj"])
    elif "energy_kwh" in raw_state:
        out["energy_kj"] = to_kj(float(raw_state["energy_kwh"]), "kWh")
    elif "energy" in raw_state:
        out["energy_kj"] = to_kj(float(raw_state["energy"]), "kWh")
    elif "outpost_energy" in raw_state:
        out["energy_kj"] = float(raw_state["outpost_energy"]) * ENERGY_KWH_TO_KJ

    # Energy capacity & net/coarse aliases -> kJ
    if "energy_cap_kj" in raw_resources:
        out["energy_cap_kj"] = float(raw_resources["energy_cap_kj"])
    elif "energy_cap_kwh" in raw_resources:
        out["energy_cap_kj"] = to_kj(float(raw_resources["energy_cap_kwh"]), "kWh")
    elif "energy_cap" in raw_state:
        out["energy_cap_kj"] = to_kj(float(raw_state["energy_cap"]), "kWh")

    if "coarse_energy_kj" in raw_resources:
        out["coarse_energy_kj"] = float(raw_resources["coarse_energy_kj"])
    elif "coarse_energy_kwh" in raw_resources:
        out["coarse_energy_kj"] = to_kj(float(raw_resources["coarse_energy_kwh"]), "kWh")

    if "net_allocatable_kj" in raw_resources:
        out["net_allocatable_kj"] = float(raw_resources["net_allocatable_kj"])
    elif "net_allocatable_kwh" in raw_resources:
        out["net_allocatable_kj"] = to_kj(float(raw_resources["net_allocatable_kwh"]), "kWh")

    # Mass / Fuel -> fuel_kg, propellant_kg
    if "fuel_kg" in raw_resources:
        out["fuel_kg"] = float(raw_resources["fuel_kg"])
    elif "fuel_t" in raw_resources:
        out["fuel_kg"] = to_kg(float(raw_resources["fuel_t"]), "t")
    elif "fuel" in raw_resources:
        out["fuel_kg"] = float(raw_resources["fuel"])
    elif "fuel_kg" in raw_state:
        out["fuel_kg"] = float(raw_state["fuel_kg"])
    elif "fuel" in raw_state:
        out["fuel_kg"] = float(raw_state["fuel"])

    if "propellant_kg" in raw_resources:
        out["propellant_kg"] = float(raw_resources["propellant_kg"])
    elif "propellant_t" in raw_resources:
        out["propellant_kg"] = to_kg(float(raw_resources["propellant_t"]), "t")

    # Copy industrial quantities from raw_state if absent in raw_resources
    for key in ("ore", "refined", "metal", "parts", "batches", "solar_arrays"):
        if key not in out and key in raw_state:
            out[key] = float(raw_state[key])

    return out


def _normalize_reserves_to_si(raw_reserves: Mapping[str, Any]) -> Dict[str, float]:
    out: Dict[str, float] = {}
    for k, v in raw_reserves.items():
        if k == "energy_kwh":
            out["energy_kj"] = to_kj(float(v), "kWh")
        elif k == "energy_mj":
            out["energy_kj"] = to_kj(float(v), "MJ")
        elif k == "energy_j":
            out["energy_kj"] = to_kj(float(v), "J")
        elif k == "fuel_t":
            out["fuel_kg"] = to_kg(float(v), "t")
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = float(v)
    return out


def _normalize_telemetry_to_si(raw_telemetry: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if raw_telemetry is None:
        return None
    out: Dict[str, Any] = {}
    for k, v in raw_telemetry.items():
        if k == "altitude_km":
            out["altitude_m"] = to_m(float(v), "km")
        elif k == "velocity_kms":
            out["velocity_ms"] = to_m(float(v), "km")
        elif k == "propellant_t":
            out["propellant_kg"] = to_kg(float(v), "t")
        else:
            out[k] = v
    return out


class SwarmAdapter:
    """5-stage execution pipeline: observe -> propose -> validate -> submit -> reconcile."""

    def __init__(
        self,
        transport: Any,
        tick_ms: int = 1000,
        max_obs_age_ms: int = 2000,
        server_supports_revision: bool = True,
        server_supports_idempotency: bool = True,
        server_supports_action_lookup: Optional[bool] = None,
        clock_fn: Optional[Callable[[], int]] = None,
        ledger: Optional[Any] = None,
        max_journal_entries: int = 2000,
        confirm_mode: Literal["next_obs", "receipt"] = "next_obs",
    ):
        if tick_ms <= 0:
            raise ValueError(f"tick_ms must be positive, got {tick_ms}")
        if confirm_mode not in ("next_obs", "receipt"):
            raise ValueError(f"confirm_mode must be 'next_obs' or 'receipt', got {confirm_mode!r}")
        self.transport = transport
        self.tick_ms = int(tick_ms)
        self.max_obs_age_ms = int(max_obs_age_ms)
        self.server_supports_revision = bool(server_supports_revision)
        self.server_supports_idempotency = bool(server_supports_idempotency)
        if server_supports_action_lookup is None:
            self.server_supports_action_lookup = bool(getattr(transport, "supports_action_lookup", False))
        else:
            self.server_supports_action_lookup = bool(server_supports_action_lookup)
        self.clock_fn = clock_fn
        self.ledger = ledger
        self.confirm_mode: Literal["next_obs", "receipt"] = confirm_mode
        self.in_flight: Dict[str, Dict[str, Any]] = {}
        self.journal: Deque[Dict[str, Any]] = deque(maxlen=max_journal_entries)

    def normalize_observation(
        self,
        raw: Dict[str, Any] | RawObservation | ObservationEnvelope,
        unit_id: str = "commander-1",
        current_world_ms: Optional[int] = None,
    ) -> ObservationEnvelope:
        """Convert a raw transport payload into a canonical SI ObservationEnvelope."""
        if isinstance(raw, ObservationEnvelope):
            if current_world_ms is not None:
                age = max(0, int(current_world_ms) - int(raw.observed_at_world_ms))
                return ObservationEnvelope(**{**raw.__dict__, "obs_age_ms": age})
            return raw

        data = raw.to_dict() if isinstance(raw, RawObservation) else dict(raw)
        raw_state = dict(data.get("state", {}))
        raw_resources = dict(data.get("resources", {}))
        resources = _normalize_resources_to_si(raw_resources, raw_state)
        reserves = _normalize_reserves_to_si(dict(data.get("reserves", {})))
        telemetry = _normalize_telemetry_to_si(data.get("telemetry"))
        if telemetry and "propellant_kg" in telemetry and "propellant_kg" not in resources:
            resources["propellant_kg"] = float(telemetry["propellant_kg"])

        world_tick = int(data.get("world_tick", data.get("cycle", 0)))
        world_ts_ms = int(data.get("world_ts_ms", world_tick * self.tick_ms))
        observed_at_ms = int(data.get("observed_at_world_ms", world_ts_ms))

        ref_ms: Optional[int] = current_world_ms
        if ref_ms is None and self.clock_fn is not None:
            ref_ms = int(self.clock_fn())
        if ref_ms is not None:
            obs_age_ms = max(0, int(ref_ms) - observed_at_ms)
        else:
            obs_age_ms = max(0, int(data.get("obs_age_ms", world_ts_ms - observed_at_ms)))

        raw_assets = data.get("assets", {})
        assets = coerce_asset_dict(raw_assets)
        phase = str(data.get("phase", raw_state.get("phase", "PRE_LAUNCH")))
        milestones = tuple(str(m) for m in data.get("milestones", raw_state.get("milestones", ())))
        sensor_ages = {str(k): int(v) for k, v in data.get("sensor_ages_ms", {}).items()}
        legal_options = tuple(str(x) for x in data.get("legal_options", ()))
        last_applied = tuple(str(x) for x in data.get("last_applied_action_ids", ()))
        state_rev = int(data.get("state_rev", data.get("revision", 1)))
        match_id = str(data.get("match_id", "match-unknown"))
        scenario_id = str(data.get("scenario_id", data.get("scenario", "ScenarioUnknown")))
        seed = int(data.get("seed", 0))
        episode_id = str(data.get("episode_id", f"{match_id}-s{seed}"))

        return ObservationEnvelope(
            match_id=match_id,
            episode_id=episode_id,
            scenario_id=scenario_id,
            seed=seed,
            schema_rev=str(data.get("schema_rev", "swarm-rocket/1.0")),
            state_rev=state_rev,
            world_tick=world_tick,
            world_ts_ms=world_ts_ms,
            wall_clock_s=float(data.get("wall_clock_s", world_ts_ms / 1000.0)),
            observed_at_world_ms=observed_at_ms,
            obs_age_ms=obs_age_ms,
            sensor_ages_ms=sensor_ages,
            unit_id=str(data.get("unit_id", unit_id)),
            phase=phase,
            milestones=milestones,
            resources=resources,
            reserves=reserves,
            assets=assets,
            queues=tuple(dict(q) for q in data.get("queues", ())),
            telemetry=telemetry,
            legal_options=legal_options,
            last_applied_action_ids=last_applied,
            last_ack=data.get("last_ack"),
            deadline_ms=int(data.get("deadline_ms", int(raw_state.get("max_ticks", 60)) * self.tick_ms)),
            budget_remaining={str(k): float(v) for k, v in data.get("budget_remaining", {}).items()},
            raw_state=raw_state,
        )

    def observe(self, unit_id: str, current_world_ms: Optional[int] = None) -> ObservationEnvelope:
        """Stage 1: Poll raw observation from transport and normalize to SI ObservationEnvelope."""
        raw = self.transport.observe(unit_id)
        return self.normalize_observation(raw, unit_id=unit_id, current_world_ms=current_world_ms)

    async def observe_async(self, unit_id: str, current_world_ms: Optional[int] = None) -> ObservationEnvelope:
        """Async Stage 1: Poll raw observation from sync/async transport and normalize to SI ObservationEnvelope."""
        raw = self.transport.observe(unit_id)
        if inspect.isawaitable(raw):
            raw = await raw
        return self.normalize_observation(raw, unit_id=unit_id, current_world_ms=current_world_ms)

    def propose(
        self,
        obs: ObservationEnvelope,
        policy_fn: Callable[[ObservationEnvelope], Optional[ActionProposal]],
    ) -> Optional[ActionProposal]:
        """Stage 2: Delegate proposal generation to deterministic or hybrid policy."""
        return policy_fn(obs)

    def validate(
        self,
        obs: ObservationEnvelope,
        prop: ActionProposal,
        current_world_ms: Optional[int] = None,
    ) -> Tuple[Optional[ActionCommand], Optional[SubmitReceipt]]:
        """Stage 3: Local freshness, asset, and single-flight checks; builds ActionCommand."""
        if current_world_ms is not None:
            ref_world_ms = int(current_world_ms)
            obs_age = max(0, ref_world_ms - int(obs.observed_at_world_ms))
        elif self.clock_fn is not None:
            ref_world_ms = int(self.clock_fn())
            obs_age = max(0, ref_world_ms - int(obs.observed_at_world_ms))
        else:
            ref_world_ms = int(obs.world_ts_ms)
            obs_age = max(int(obs.obs_age_ms), ref_world_ms - int(obs.observed_at_world_ms))

        if obs_age > self.max_obs_age_ms:
            rec = SubmitReceipt(
                match_id=obs.match_id,
                action_id="local-none",
                state=AckStatus.LOCAL_REJECT_STALE.value,
                reason_code=f"obs_age_ms={obs_age}>{self.max_obs_age_ms}",
                server_revision=obs.state_rev,
                server_world_tick=obs.world_tick,
                ack_ts_ms=ref_world_ms,
            )
            self.journal.append({"event": "validate_reject", "obs_age_ms": obs_age, "receipt": rec.to_dict()})
            return None, rec

        asset: Optional[AssetState] = obs.assets.get(prop.asset_id)
        if asset is None or (
            prop.action_type not in REPAIR_ACTIONS and asset.availability != AssetAvailability.IDLE.value
        ):
            rec = SubmitReceipt(
                match_id=obs.match_id,
                action_id="local-none",
                state=AckStatus.LOCAL_REJECT_INVALID.value,
                reason_code="asset_unavailable",
                server_revision=obs.state_rev,
                server_world_tick=obs.world_tick,
                ack_ts_ms=ref_world_ms,
            )
            self.journal.append({"event": "validate_reject", "receipt": rec.to_dict()})
            return None, rec

        if not self.server_supports_idempotency:
            for inf in self.in_flight.values():
                if inf["cmd"].asset_id == prop.asset_id and inf["status"] in (
                    AckStatus.PENDING.value,
                    AckStatus.UNCERTAIN_TRANSPORT.value,
                    AckStatus.ACCEPTED.value,
                ):
                    rec = SubmitReceipt(
                        match_id=obs.match_id,
                        action_id="local-none",
                        state=AckStatus.LOCAL_REJECT_INVALID.value,
                        reason_code="single_flight_asset_locked",
                        server_revision=obs.state_rev,
                        server_world_tick=obs.world_tick,
                        ack_ts_ms=ref_world_ms,
                    )
                    self.journal.append({"event": "validate_reject", "receipt": rec.to_dict()})
                    return None, rec
            if self.ledger is not None and self.ledger.has_active_intent(obs.match_id, prop.asset_id):
                rec = SubmitReceipt(
                    match_id=obs.match_id,
                    action_id="local-none",
                    state=AckStatus.LOCAL_REJECT_INVALID.value,
                    reason_code="single_flight_asset_locked",
                    server_revision=obs.state_rev,
                    server_world_tick=obs.world_tick,
                    ack_ts_ms=ref_world_ms,
                )
                self.journal.append({"event": "validate_reject", "receipt": rec.to_dict()})
                return None, rec

        base_rev = obs.state_rev if prop.expected_rev is None else int(prop.expected_rev)
        attempt = parse_attempt_from_proposal_id(prop.proposal_id)
        if attempt == 0 and isinstance(prop.evidence, Mapping) and "attempt" in prop.evidence:
            attempt = max(0, int(prop.evidence["attempt"]))
        action_id = make_action_id(
            obs.match_id,
            base_rev,
            prop.origin,
            prop.asset_id,
            prop.action_type,
            attempt=attempt,
        )
        ttl_ms = int(prop.ttl_ms)
        exp_ms = ref_world_ms + ttl_ms
        if ttl_ms > 0:
            exp_tick = exp_ms // self.tick_ms
        else:
            exp_tick = int(prop.expires_at_tick or (obs.world_tick + 1))

        energy_req_kj = float(prop.resource_req.get("energy_kj", 0.0))
        fingerprint_hint: Dict[str, Any] = {
            "asset_id": prop.asset_id,
            "pre_rev": obs.state_rev,
            "pre_world_tick": obs.world_tick,
            "pre_asset_availability": asset.availability,
            "pre_asset_fault_code": asset.fault_code,
            "pre_asset_health": asset.health,
            "pre_energy_kj": float(obs.resources.get("energy_kj", 0.0)),
            "pre_resources": dict(obs.resources),
            "pre_phase": obs.phase,
            "pre_milestones": list(obs.milestones),
            "pre_raw_state_watched": {
                k: obs.raw_state[k]
                for k in ("pad_locked_by", "vehicle_ready", "phase", "solar_arrays", "parts", "refined", "ore")
                if k in obs.raw_state
            },
            "expected_post": dict(prop.expected_post),
            "resource_req": dict(prop.resource_req),
            "energy_req_kj": energy_req_kj,
        }

        cmd = ActionCommand(
            match_id=obs.match_id,
            action_id=action_id,
            proposal_id=prop.proposal_id,
            origin=prop.origin,
            asset_id=prop.asset_id,
            action_type=prop.action_type,
            params=dict(prop.params),
            resource_req=dict(prop.resource_req),
            precondition=dict(prop.precondition),
            expected_rev=obs.state_rev if self.server_supports_revision else None,
            expires_at_tick=exp_tick,
            ttl_ms=ttl_ms,
            priority=prop.priority,
            veto_assets=tuple(prop.veto_assets),
            expected_post=dict(prop.expected_post),
            evidence=dict(prop.evidence),
            advisor_meta=dict(prop.advisor_meta),
            energy_cap_hint_kj=prop.energy_cap_hint_kj,
            created_at_world_ms=ref_world_ms,
            expires_at_ms=exp_ms,
            idempotency_key=action_id,
            expected_fingerprint_hint=fingerprint_hint,
        )
        return cmd, None

    def _finalize_submit(self, cmd: ActionCommand, rec: SubmitReceipt) -> SubmitReceipt:
        self.in_flight[cmd.action_id]["status"] = rec.state
        self.in_flight[cmd.action_id]["receipt"] = rec
        if self.ledger is not None:
            if rec.state == AckStatus.ACCEPTED.value:
                self.ledger.update_status(cmd.action_id, "IN_FLIGHT_ACKED", rec.server_revision, rec.to_dict())
            elif rec.state in (
                AckStatus.REJECTED_STALE.value,
                AckStatus.REJECTED_CONFLICT.value,
                AckStatus.REJECTED_INVALID.value,
                AckStatus.EXPIRED.value,
            ):
                self.ledger.update_status(
                    cmd.action_id,
                    AckStatus.RECONCILED_NOT_APPLIED.value,
                    rec.server_revision,
                    rec.to_dict(),
                )
        self.journal.append({"event": "submit", "cmd": cmd.to_dict(), "receipt": rec.to_dict()})
        return rec

    def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        """Stage 4: Dispatch command over transport; never swallow explicit RateLimitError."""
        self.in_flight[cmd.action_id] = {"cmd": cmd, "status": AckStatus.PENDING.value}
        if self.ledger is not None:
            self.ledger.ensure_in_flight(cmd)
        try:
            rec = self.transport.submit(cmd)
        except (ConnectionError, TimeoutError) as exc:
            rec = SubmitReceipt(
                match_id=cmd.match_id,
                action_id=cmd.action_id,
                state=AckStatus.UNCERTAIN_TRANSPORT.value,
                reason_code=str(exc),
                server_revision=None,
                server_world_tick=None,
                ack_ts_ms=cmd.created_at_world_ms,
                retryable=False,
            )
        return self._finalize_submit(cmd, rec)

    async def submit_async(self, cmd: ActionCommand) -> SubmitReceipt:
        """Async Stage 4: Dispatch command over sync/async transport; never swallow explicit RateLimitError."""
        self.in_flight[cmd.action_id] = {"cmd": cmd, "status": AckStatus.PENDING.value}
        if self.ledger is not None:
            self.ledger.ensure_in_flight(cmd)
        try:
            res = self.transport.submit(cmd)
            rec = await res if inspect.isawaitable(res) else res
        except (ConnectionError, TimeoutError) as exc:
            rec = SubmitReceipt(
                match_id=cmd.match_id,
                action_id=cmd.action_id,
                state=AckStatus.UNCERTAIN_TRANSPORT.value,
                reason_code=str(exc),
                server_revision=None,
                server_world_tick=None,
                ack_ts_ms=cmd.created_at_world_ms,
                retryable=False,
            )
        return self._finalize_submit(cmd, rec)

    def _matches_generic_nivel0_diff(self, cmd: ActionCommand, next_obs: ObservationEnvelope) -> Tuple[bool, Dict[str, Any]]:
        """Generic asset-scoped Nivel 0 state-diff check (Fix B2 & M3 solar/multi-action tolerance)."""
        hint = cmd.expected_fingerprint_hint
        asset_id = cmd.asset_id
        next_asset = next_obs.assets.get(asset_id)
        exp_post = cmd.expected_post or hint.get("expected_post", {})

        pre_e = float(hint.get("pre_energy_kj", 0.0))
        cur_e = float(next_obs.resources.get("energy_kj", pre_e))
        d_e = round(pre_e - cur_e, 3)
        req_e = float(hint.get("energy_req_kj", cmd.resource_req.get("energy_kj", 0.0)))

        pre_tick = int(hint.get("pre_world_tick", next_obs.world_tick))
        ticks_elapsed = max(0, int(next_obs.world_tick) - pre_tick)
        solar_arrays = float(next_obs.resources.get("solar_arrays", next_obs.raw_state.get("solar_arrays", 0.0)))
        solar_output = float(next_obs.raw_state.get("solar_output", next_obs.raw_state.get("solar_gen", 0.0)))
        solar_bound = max(0.0, solar_arrays * solar_output * ticks_elapsed * ENERGY_KWH_TO_KJ)
        rev_advanced = int(next_obs.state_rev) > int(hint.get("pre_rev", next_obs.state_rev))

        # 2. Target asset state transition (availability, fault_code, health)
        asset_deltas: Dict[str, Any] = {}
        if next_asset is not None:
            if next_asset.availability != hint.get("pre_asset_availability"):
                asset_deltas["availability"] = f"{hint.get('pre_asset_availability')}->{next_asset.availability}"
            if next_asset.fault_code != hint.get("pre_asset_fault_code"):
                asset_deltas["fault_code"] = f"{hint.get('pre_asset_fault_code')}->{next_asset.fault_code}"
            if abs(float(next_asset.health) - float(hint.get("pre_asset_health", 1.0))) > 1e-6:
                asset_deltas["health"] = next_asset.health

        # 3. Energy & resource consumption delta matching resource_req
        energy_exact = req_e > 0.0 and abs(d_e - req_e) < 1e-2
        energy_tolerant = req_e > 0.0 and (
            energy_exact or (d_e >= req_e - solar_bound - 1e-2)
        )

        pre_res = hint.get("pre_resources", {})
        res_deltas: Dict[str, float] = {}
        for rk, rv in cmd.resource_req.items():
            if rk == "energy_kj":
                continue
            pre_v = float(pre_res.get(rk, 0.0))
            cur_v = float(next_obs.resources.get(rk, pre_v))
            consumed = pre_v - cur_v
            if abs(consumed - float(rv)) < 1e-3 or (float(rv) > 0.0 and consumed >= float(rv) - 1e-3):
                res_deltas[rk] = consumed

        # 4. Generic watched state deltas scoped to action
        watched_deltas: Dict[str, Any] = {}
        for wk, wv in hint.get("pre_raw_state_watched", {}).items():
            if wk in next_obs.raw_state and next_obs.raw_state[wk] != wv:
                watched_deltas[wk] = next_obs.raw_state[wk]
        if next_obs.phase != hint.get("pre_phase"):
            watched_deltas["phase"] = next_obs.phase
        if list(next_obs.milestones) != list(hint.get("pre_milestones", [])):
            watched_deltas["milestones"] = list(next_obs.milestones)

        # 1. Explicit expected_post assertions scoped to asset / resources / state
        if exp_post:
            all_match = True
            for key, expected_val in exp_post.items():
                if key == "availability" and next_asset is not None:
                    if next_asset.availability != expected_val:
                        all_match = False
                elif key == "fault_code" and next_asset is not None:
                    if next_asset.fault_code != expected_val:
                        all_match = False
                elif key == "health" and next_asset is not None:
                    if abs(float(next_asset.health) - float(expected_val)) > 1e-6:
                        all_match = False
                elif key in next_obs.resources:
                    if abs(float(next_obs.resources[key]) - float(expected_val)) > 1e-3:
                        all_match = False
                elif key == "phase":
                    if next_obs.phase != expected_val:
                        all_match = False
                elif key in next_obs.raw_state:
                    if next_obs.raw_state[key] != expected_val:
                        all_match = False
                else:
                    all_match = False
            if all_match:
                if (
                    req_e <= 0.0
                    or energy_tolerant
                    or bool(asset_deltas)
                    or bool(res_deltas)
                    or bool(watched_deltas)
                    or rev_advanced
                    or (solar_arrays > 0.0 and ticks_elapsed > 0)
                ):
                    return True, {"via": "expected_post_match", "asset_id": asset_id, "energy_delta_kj": d_e}

        if energy_exact or asset_deltas or res_deltas or watched_deltas:
            # Ensure if energy_req_kj > 0 and no exact match, we still require credible non-energy
            # or solar/multi-action/revision evidence rather than matching unrelated drift.
            if (
                req_e > 0.0
                and not energy_exact
                and not asset_deltas
                and not res_deltas
                and not (
                    watched_deltas
                    and (energy_tolerant or rev_advanced or (solar_arrays > 0.0 and ticks_elapsed > 0))
                )
            ):
                return False, {}
            return True, {
                "via": "state_fingerprint_delta",
                "asset_id": asset_id,
                "asset_deltas": asset_deltas,
                "energy_delta_kj": d_e,
                "resource_deltas": res_deltas,
                "state_deltas": watched_deltas,
            }
        return False, {}

    @staticmethod
    def _lookup_found_state(
        found: Optional[Dict[str, Any]],
        confirm_mode: Literal["next_obs", "receipt"] = "next_obs",
    ) -> Tuple[str, Optional[int]]:
        return classify_lookup_result(found, confirm_mode=confirm_mode)

    def _reconcile_entry_common(
        self,
        aid: str,
        entry: Dict[str, Any],
        next_obs: ObservationEnvelope,
        lookup_result: Optional[Dict[str, Any]],
        did_lookup: bool,
    ) -> ReconcileOutcome:
        st = entry["status"]
        cmd: ActionCommand = entry["cmd"]

        if st == AckStatus.ACCEPTED.value and self.confirm_mode == "receipt":
            rec_obj: Optional[SubmitReceipt] = entry.get("receipt")
            outcome = ReconcileOutcome(
                action_id=aid,
                state=AckStatus.RECONCILED_APPLIED.value,
                reason_code="receipt_accepted",
                server_revision=rec_obj.server_revision if rec_obj else next_obs.state_rev,
                ack_ts_ms=next_obs.world_ts_ms,
                applied_in_rev=rec_obj.server_revision if rec_obj else next_obs.state_rev,
                state_diff_evidence={"via": "receipt_accepted"},
            )
            del self.in_flight[aid]
            if self.ledger is not None:
                self.ledger.update_status(aid, AckStatus.COMMITTED.value, outcome.applied_in_rev, outcome.to_dict())
            return outcome

        if st in (
            AckStatus.REJECTED_STALE.value,
            AckStatus.REJECTED_CONFLICT.value,
            AckStatus.REJECTED_INVALID.value,
            AckStatus.EXPIRED.value,
        ):
            outcome = ReconcileOutcome(
                action_id=aid,
                state=AckStatus.RECONCILED_NOT_APPLIED.value,
                reason_code=f"receipt:{st}",
                server_revision=next_obs.state_rev,
                ack_ts_ms=next_obs.world_ts_ms,
            )
            del self.in_flight[aid]
            if self.ledger is not None:
                self.ledger.update_status(aid, AckStatus.RECONCILED_NOT_APPLIED.value, next_obs.state_rev, outcome.to_dict())
            return outcome

        # Handles PENDING, UNCERTAIN_TRANSPORT, and ACCEPTED (when confirm_mode == "next_obs")
        if aid in next_obs.last_applied_action_ids:
            outcome = ReconcileOutcome(
                action_id=aid,
                state=AckStatus.RECONCILED_APPLIED.value,
                reason_code="obs_last_applied_action_ids",
                server_revision=next_obs.state_rev,
                ack_ts_ms=next_obs.world_ts_ms,
                applied_in_rev=next_obs.state_rev,
                state_diff_evidence={"via": "obs_last_applied_action_ids"},
            )
            del self.in_flight[aid]
            if self.ledger is not None:
                self.ledger.update_status(aid, AckStatus.COMMITTED.value, next_obs.state_rev, outcome.to_dict())
            return outcome

        if did_lookup:
            l_state, l_rev = classify_lookup_result(lookup_result, confirm_mode=self.confirm_mode)
            if l_state == "APPLIED":
                rev = l_rev if l_rev is not None else next_obs.state_rev
                outcome = ReconcileOutcome(
                    action_id=aid,
                    state=AckStatus.RECONCILED_APPLIED.value,
                    reason_code="server_lookup",
                    server_revision=rev,
                    ack_ts_ms=next_obs.world_ts_ms,
                    applied_in_rev=rev,
                    state_diff_evidence={"via": "server_lookup", **(lookup_result or {})},
                )
                del self.in_flight[aid]
                if self.ledger is not None:
                    self.ledger.update_status(aid, AckStatus.COMMITTED.value, rev, outcome.to_dict())
                return outcome
            if l_state == "NOT_APPLIED":
                rev = l_rev if l_rev is not None else next_obs.state_rev
                outcome = ReconcileOutcome(
                    action_id=aid,
                    state=AckStatus.RECONCILED_NOT_APPLIED.value,
                    reason_code="server_lookup_rejected",
                    server_revision=rev,
                    ack_ts_ms=next_obs.world_ts_ms,
                    state_diff_evidence={"via": "server_lookup_rejected", **(lookup_result or {})},
                )
                del self.in_flight[aid]
                if self.ledger is not None:
                    self.ledger.update_status(aid, AckStatus.RECONCILED_NOT_APPLIED.value, rev, outcome.to_dict())
                return outcome

        matched, evidence = self._matches_generic_nivel0_diff(cmd, next_obs)
        if matched:
            outcome = ReconcileOutcome(
                action_id=aid,
                state=AckStatus.RECONCILED_APPLIED.value,
                reason_code=str(evidence.get("via", "state_fingerprint_delta")),
                server_revision=next_obs.state_rev,
                ack_ts_ms=next_obs.world_ts_ms,
                applied_in_rev=next_obs.state_rev,
                state_diff_evidence=evidence,
            )
            del self.in_flight[aid]
            if self.ledger is not None:
                self.ledger.update_status(aid, AckStatus.COMMITTED.value, next_obs.state_rev, outcome.to_dict())
            return outcome

        if next_obs.world_tick > cmd.expires_at_tick:
            outcome = ReconcileOutcome(
                action_id=aid,
                state=AckStatus.RECONCILED_NOT_APPLIED.value,
                reason_code="expired_without_observed_effect",
                server_revision=next_obs.state_rev,
                ack_ts_ms=next_obs.world_ts_ms,
            )
            del self.in_flight[aid]
            if self.ledger is not None:
                self.ledger.update_status(aid, AckStatus.RECONCILED_NOT_APPLIED.value, next_obs.state_rev, outcome.to_dict())
            return outcome

        return ReconcileOutcome(
            action_id=aid,
            state=AckStatus.PENDING.value,
            reason_code="awaiting_expiry_or_effect",
            server_revision=next_obs.state_rev,
            ack_ts_ms=next_obs.world_ts_ms,
        )

    def reconcile(self, next_obs: ObservationEnvelope) -> List[ReconcileOutcome]:
        """Stage 5: Confirm physical outcome of in-flight commands via 3-level reconciliation."""
        outcomes: List[ReconcileOutcome] = []
        for aid, entry in list(self.in_flight.items()):
            st = entry["status"]
            did_lookup = False
            lookup_res: Optional[Dict[str, Any]] = None
            need_lookup = (
                (
                    st in (AckStatus.PENDING.value, AckStatus.UNCERTAIN_TRANSPORT.value)
                    or (st == AckStatus.ACCEPTED.value and self.confirm_mode == "next_obs")
                )
                and aid not in next_obs.last_applied_action_ids
                and self.server_supports_action_lookup
                and hasattr(self.transport, "lookup_action")
            )
            if need_lookup:
                did_lookup = True
                lookup_res = self.transport.lookup_action(aid)
            outcomes.append(self._reconcile_entry_common(aid, entry, next_obs, lookup_res, did_lookup))

        self.journal.append(
            {
                "event": "reconcile",
                "obs_revision": next_obs.state_rev,
                "obs_tick": next_obs.world_tick,
                "outcomes": [o.to_dict() for o in outcomes],
            }
        )
        return outcomes

    async def reconcile_async(self, next_obs: ObservationEnvelope) -> List[ReconcileOutcome]:
        """Async Stage 5: Confirm physical outcome of in-flight commands via 3-level reconciliation."""
        outcomes: List[ReconcileOutcome] = []
        for aid, entry in list(self.in_flight.items()):
            st = entry["status"]
            did_lookup = False
            lookup_res: Optional[Dict[str, Any]] = None
            need_lookup = (
                (
                    st in (AckStatus.PENDING.value, AckStatus.UNCERTAIN_TRANSPORT.value)
                    or (st == AckStatus.ACCEPTED.value and self.confirm_mode == "next_obs")
                )
                and aid not in next_obs.last_applied_action_ids
                and self.server_supports_action_lookup
                and hasattr(self.transport, "lookup_action")
            )
            if need_lookup:
                did_lookup = True
                res = self.transport.lookup_action(aid)
                lookup_res = await res if inspect.isawaitable(res) else res
            outcomes.append(self._reconcile_entry_common(aid, entry, next_obs, lookup_res, did_lookup))

        self.journal.append(
            {
                "event": "reconcile",
                "obs_revision": next_obs.state_rev,
                "obs_tick": next_obs.world_tick,
                "outcomes": [o.to_dict() for o in outcomes],
            }
        )
        return outcomes
