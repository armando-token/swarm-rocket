"""Live async runner CLI, Kickoff SchemaSniffer, WAL startup reconciliation, and graceful shutdown."""

from __future__ import annotations

import argparse
import asyncio
import copy
import inspect
import json
import os
import signal
import statistics
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Mapping, Optional, Sequence, Tuple

from .adapter import SwarmAdapter
from .contracts import (
    AckStatus,
    ActionProposal,
    AssetAvailability,
    ENERGY_J_TO_KJ,
    ENERGY_KWH_TO_KJ,
    ENERGY_MJ_TO_KJ,
    MASS_T_TO_KG,
    ObservationEnvelope,
    REPAIR_ACTIONS,
)
from .coordinator import AdapterEnvWrapper, create_coordinator
from .fsm_rules import FSMRulesPolicy, dispatch_act_batch
from .ledger import DurableLedger
from .sim_lab import ScenarioAMilestones, ScenarioBSharedClock, ScenarioCIndustrialOps, milestone_policy
from .transports.local_sim import LocalSimTransport
from .transports.sdk_http import AsyncSDKHttpTransport
from .transports.ws_session import AsyncWebSocketTransport


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _resolve_auth_token(auth_token: Optional[str] = None) -> Optional[str]:
    return auth_token if auth_token is not None else os.environ.get("SWARM_AUTH_TOKEN")


def resolve_runtime_defaults(
    policy: Optional[str] = None,
    swarm_mode: Optional[str] = None,
    auth_token: Optional[str] = None,
    advisor_provider: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve CLI public defaults from env vars without exposing secret credentials."""
    planner_mode = os.environ.get("PLANNER_MODE", "hybrid").strip().lower()
    if policy is None:
        eff_policy = "v1" if planner_mode == "fsm_only" else "v2"
    else:
        eff_policy = str(policy).strip().lower()

    if swarm_mode is None:
        eff_swarm_mode = os.environ.get("SWARM_MODE", "single-async").strip().lower()
    else:
        eff_swarm_mode = str(swarm_mode).strip().lower()
    if eff_swarm_mode not in ("single-async", "swarm-3", "swarm-4"):
        raise ValueError(f"Unsupported SWARM_MODE / --swarm-mode: {eff_swarm_mode!r}")

    eff_prov = (advisor_provider or os.environ.get("ADVISOR_PROVIDER", "auto")).strip().lower()
    return {
        "policy": eff_policy,
        "swarm_mode": eff_swarm_mode,
        "planner_mode": planner_mode,
        "advisor_enabled": _env_bool("ADVISOR_ENABLED", default=False),
        "advisor_provider": eff_prov,
        "async_fable": _env_bool("ASYNC_FABLE", default=False),
        "durable_api_enabled": _env_bool("DURABLE_API_ENABLED", default=False),
        "auth_configured": bool(_resolve_auth_token(auth_token)),
    }


class _RunnerHybridPolicy:
    """Self-contained v2/v3/v5 mission+industry policy wrapper for live runner."""

    def __init__(self, variant_id: str = "V2_RHC_ASTAR", fsm_only: bool = False, tick_ms: int = 1000) -> None:
        self.variant_id = variant_id
        self.fsm_only = fsm_only
        self.tick_ms = max(1, int(tick_ms))
        self.max_stale_ticks = 0
        if fsm_only:
            self.mission_policy: Any = FSMRulesPolicy(tick_ms=self.tick_ms)
            self.industry_policy: Any = FSMRulesPolicy(tick_ms=self.tick_ms)
        else:
            from .planner_industry_milp import RHCMILPPolicy, ResidentMILPDaemon
            from .planner_mission_astar import RHCAStarPolicy

            self.mission_policy = RHCAStarPolicy(tick_ms=self.tick_ms)
            eff_milp_ms = min(200.0, 0.35 * float(self.tick_ms))
            daemon = ResidentMILPDaemon(time_limit_ms=eff_milp_ms, tick_ms=self.tick_ms)
            daemon.warmup()
            self.industry_policy = RHCMILPPolicy(variant_id=variant_id, tick_ms=self.tick_ms, daemon=daemon)

    def reset(
        self,
        scenario_meta: Optional[Dict[str, Any]] = None,
        seed: int = 0,
        cache_mode: str = "cold",
    ) -> None:
        self.mission_policy.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)
        self.industry_policy.reset(scenario_meta=scenario_meta, seed=seed, cache_mode=cache_mode)

    def _pick(self, obs: ObservationEnvelope) -> Any:
        if (
            obs.scenario_id in (
                "S3_IND_MAINT",
                "S5_HIDDEN_BREAKDOWN",
                "ScenarioC",
                "S10_PARALLEL_PLANT_M6_16",
                "S11_SHIPYARD_PRIVATE_CHANNELS",
            )
            or "fab-1" in obs.assets
            or "main_shop" in obs.assets
            or any(k.startswith(("line_", "bay_")) for k in obs.assets)
        ):
            return self.industry_policy
        return self.mission_policy

    def act_batch(
        self,
        obs: ObservationEnvelope,
        max_actions: Optional[int] = None,
    ) -> List[ActionProposal]:
        if max_actions is not None and int(max_actions) <= 0:
            return []
        sub = self._pick(obs)
        eff_tick = max(1, int(self.tick_ms))
        if hasattr(sub, "tick_ms"):
            sub.tick_ms = eff_tick
        if hasattr(sub, "daemon") and sub.daemon is not None:
            sub.daemon.tick_ms = eff_tick
            if getattr(sub, "_explicit_time_limit_ms", None) is None:
                eff_budget = min(200.0, 0.35 * float(eff_tick))
                sub.time_limit_ms = eff_budget
                sub.daemon.time_limit_ms = eff_budget
        if hasattr(sub, "max_stale_ticks"):
            sub.max_stale_ticks = self.max_stale_ticks
        props = dispatch_act_batch(sub, obs, max_actions=max_actions)
        if not props and (obs.scenario_id == "ScenarioA" or "swarm-hq" in obs.assets):
            fb = milestone_policy(obs)
            if fb is not None:
                props = [fb]
        return props

    def act(self, obs: ObservationEnvelope) -> Optional[ActionProposal]:
        batch = self.act_batch(obs, max_actions=1)
        return batch[0] if batch else None

    def on_receipt(self, receipt: Dict[str, Any]) -> None:
        self.mission_policy.on_receipt(receipt)
        self.industry_policy.on_receipt(receipt)

    def telemetry_snapshot(self) -> Dict[str, Any]:
        return {
            "variant_id": self.variant_id,
            "fsm_only": self.fsm_only,
            "mission": self.mission_policy.telemetry_snapshot(),
            "industry": self.industry_policy.telemetry_snapshot(),
        }


def build_runner_policy(
    policy_name: str,
    advisor_enabled: bool = False,
    *,
    tick_ms: int = 1000,
    advisor_provider: Optional[str] = None,
) -> Any:
    """Resolve --policy [v1|v2|v3|v4b|v5] into a concrete PolicyProtocol instance."""
    p = policy_name.strip().lower()
    eff_tick = max(1, int(tick_ms))
    if p == "v1":
        pol = FSMRulesPolicy(tick_ms=eff_tick)
        pol.variant_id = "V1_RULES_FSM"
        return pol
    if p == "v2":
        return _RunnerHybridPolicy(variant_id="V2_RHC_ASTAR", tick_ms=eff_tick)
    if p == "v3":
        return _RunnerHybridPolicy(variant_id="V3_SWARM_COORD", tick_ms=eff_tick)
    if p == "v4b":
        from .advisor import (
            Claude5Client,
            DeterministicLocalDouble,
            DurableProxyClient,
            FoundryDecisionClient,
            HybridAdvisorPolicy,
            SwarmAdvisor,
            TypeSafeJevClient,
        )

        if not advisor_enabled:
            adv: Any = DeterministicLocalDouble(
                fault_mode="nominal", model_id="jev-1.14.0-mock", bias_mode="state_aware"
            )
            pol = HybridAdvisorPolicy(advisor=adv, advisor_enabled=False, tick_ms=eff_tick)
            pol.advisor_backend = "disabled_mock"
            pol.durable_client = None
            return pol

        prov = (advisor_provider or os.environ.get("ADVISOR_PROVIDER", "auto")).strip().lower()
        backend = "mock"
        if prov == "jev" or (prov == "auto" and os.environ.get("TYPESAFE_API_KEY")):
            adv = TypeSafeJevClient(model_id=os.environ.get("TYPESAFE_JEV_MODEL", "jev-1.14.0"))
            backend = "jev"
        elif prov in ("claude", "anthropic") or (
            prov == "auto" and (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_FOUNDRY_API_KEY"))
        ):
            adv = Claude5Client(
                model_id=os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5"),
                base_url=os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com"),
                foundry_mode=_env_bool("ANTHROPIC_FOUNDRY_MODE", False),
            )
            backend = "claude"
        elif prov == "foundry" or (
            prov == "auto" and (os.environ.get("AZURE_FOUNDRY_ENDPOINT") or os.environ.get("FOUNDRY_ENDPOINT"))
        ):
            adv = FoundryDecisionClient(
                endpoint=os.environ.get("AZURE_FOUNDRY_ENDPOINT") or os.environ.get("FOUNDRY_ENDPOINT")
            )
            backend = "foundry"
        else:
            # DurableProxyClient lacks .advise() (commitment/approval checker only) and is never wired as SwarmAdvisor.
            adv = DeterministicLocalDouble(
                fault_mode="nominal", model_id="jev-1.14.0-mock", bias_mode="state_aware"
            )
            backend = "mock"

        if not isinstance(adv, SwarmAdvisor):
            adv = DeterministicLocalDouble(
                fault_mode="nominal", model_id="jev-1.14.0-mock", bias_mode="state_aware"
            )
            backend = "mock"

        pol = HybridAdvisorPolicy(advisor=adv, advisor_enabled=True, tick_ms=eff_tick)
        pol.advisor_backend = backend
        pol.durable_client = (
            DurableProxyClient()
            if (prov == "durable" or _env_bool("DURABLE_API_ENABLED", False))
            else None
        )
        return pol
    if p == "v5":
        return _RunnerHybridPolicy(variant_id="V5_FACTORY_SWARM", tick_ms=eff_tick)
    raise ValueError(f"Unsupported policy: {policy_name!r}")


class SchemaSniffer:
    """Captures up to first 10 raw observations, infers schema & SI units, probes Nivel 2/1/0, emits JSON report."""

    def __init__(
        self,
        max_samples: int = 10,
        timeout_s: float = 55.0,
        record_fixtures_path: Optional[str | Path] = None,
    ):
        self.max_samples = max(1, min(10, int(max_samples)))
        self.timeout_s = float(timeout_s)
        self.record_fixtures_path = Path(record_fixtures_path) if record_fixtures_path else None
        self.samples: List[Dict[str, Any]] = []
        self._start_ts: float = time.perf_counter()
        self._recorded_count: int = 0
        self._probe_lookup_result: Optional[bool] = None

    def observe_sample(self, raw: Mapping[str, Any]) -> None:
        if len(self.samples) >= self.max_samples:
            return
        snap = copy.deepcopy(dict(raw))
        self.samples.append(snap)
        if self.record_fixtures_path is not None:
            self.record_fixtures_path.parent.mkdir(parents=True, exist_ok=True)
            mode = "w" if self._recorded_count == 0 else "a"
            with self.record_fixtures_path.open(mode, encoding="utf-8") as f:
                f.write(json.dumps(snap, sort_keys=True) + "\n")
            self._recorded_count += 1

    @staticmethod
    def _infer_energy(sample: Mapping[str, Any]) -> Tuple[Optional[str], float]:
        res = sample.get("resources", {}) if isinstance(sample.get("resources"), Mapping) else {}
        st = sample.get("state", {}) if isinstance(sample.get("state"), Mapping) else {}
        candidates: List[Tuple[str, float]] = [
            ("energy_kj", 1.0),
            ("energy_kwh", ENERGY_KWH_TO_KJ),
            ("energy_mj", ENERGY_MJ_TO_KJ),
            ("energy_j", ENERGY_J_TO_KJ),
            ("energy", ENERGY_KWH_TO_KJ),
            ("outpost_energy", ENERGY_KWH_TO_KJ),
        ]
        for key, scale in candidates:
            if key in res or key in st:
                return key, scale
        for container in (res, st):
            for k in container:
                kl = str(k).lower()
                if "energy" in kl:
                    if "mj" in kl:
                        return str(k), ENERGY_MJ_TO_KJ
                    if "kj" in kl:
                        return str(k), 1.0
                    if "kwh" in kl:
                        return str(k), ENERGY_KWH_TO_KJ
                    if kl.endswith("_j"):
                        return str(k), ENERGY_J_TO_KJ
                    return str(k), 1.0
        return None, 1.0

    @staticmethod
    def _infer_fuel(sample: Mapping[str, Any]) -> Tuple[Optional[str], float]:
        res = sample.get("resources", {}) if isinstance(sample.get("resources"), Mapping) else {}
        st = sample.get("state", {}) if isinstance(sample.get("state"), Mapping) else {}
        tel = sample.get("telemetry", {}) if isinstance(sample.get("telemetry"), Mapping) else {}
        candidates: List[Tuple[str, float]] = [
            ("fuel_kg", 1.0),
            ("propellant_kg", 1.0),
            ("fuel_t", MASS_T_TO_KG),
            ("propellant_t", MASS_T_TO_KG),
            ("fuel", 1.0),
        ]
        for key, scale in candidates:
            if key in res or key in st or key in tel:
                return key, scale
        for container in (res, st, tel):
            for k in container:
                kl = str(k).lower()
                if "fuel" in kl or "propellant" in kl:
                    if kl.endswith("_t") or "tonne" in kl or "ton" in kl:
                        return str(k), MASS_T_TO_KG
                    if kl.endswith("_g"):
                        return str(k), 0.001
                    return str(k), 1.0
        return None, 1.0

    @staticmethod
    def _infer_rev_key(sample: Mapping[str, Any]) -> Optional[str]:
        for k in ("state_rev", "revision", "rev"):
            if k in sample:
                return k
        return None

    @staticmethod
    def _infer_tick_key(sample: Mapping[str, Any]) -> Optional[str]:
        for k in ("world_tick", "cycle", "tick"):
            if k in sample:
                return k
        return None

    def infer_empirical_tick_ms(self) -> int:
        if not self.samples:
            return 1000
        explicit_ticks = [int(s["tick_ms"]) for s in self.samples if isinstance(s.get("tick_ms"), (int, float)) and s["tick_ms"] > 0]
        deltas: List[float] = []
        tick_key = self._infer_tick_key(self.samples[0])
        for prev, cur in zip(self.samples, self.samples[1:]):
            t0 = prev.get("world_ts_ms", prev.get("ts_ms"))
            t1 = cur.get("world_ts_ms", cur.get("ts_ms"))
            if isinstance(t0, (int, float)) and isinstance(t1, (int, float)) and t1 > t0:
                if tick_key and isinstance(prev.get(tick_key), (int, float)) and isinstance(cur.get(tick_key), (int, float)):
                    dt = int(cur[tick_key]) - int(prev[tick_key])
                    if dt > 0:
                        deltas.append((float(t1) - float(t0)) / dt)
                        continue
                deltas.append(float(t1) - float(t0))
        if deltas:
            return max(1, int(round(statistics.median(deltas))))
        if explicit_ticks:
            return explicit_ticks[0]
        return 1000

    async def probe_transport_capabilities(self, transport: Any) -> Dict[str, bool]:
        has_lookup_attr = bool(getattr(transport, "supports_action_lookup", False))
        lookup_ok = False
        if has_lookup_attr and hasattr(transport, "lookup_action"):
            try:
                res = transport.lookup_action("__sniff_probe__")
                if inspect.isawaitable(res):
                    await asyncio.wait_for(res, timeout=min(5.0, self.timeout_s))
                lookup_ok = True
            except Exception:
                lookup_ok = False
        self._probe_lookup_result = lookup_ok

        sample = self.samples[0] if self.samples else {}
        rev_key = self._infer_rev_key(sample)
        supports_revision = rev_key is not None and isinstance(sample.get(rev_key), int)
        if hasattr(transport, "_world") and hasattr(transport._world, "support_revision"):
            supports_revision = bool(transport._world.support_revision)

        supports_idempotency = "last_applied_action_ids" in sample and (
            sample.get("last_ack") is not None
            or len(sample.get("last_applied_action_ids", ())) > 0
            or not (hasattr(transport, "_world") and getattr(transport._world, "support_idempotency", True) is False)
        )
        if hasattr(transport, "_world") and hasattr(transport._world, "support_idempotency"):
            supports_idempotency = bool(transport._world.support_idempotency)

        return {
            "supports_revision": bool(supports_revision),
            "supports_idempotency": bool(supports_idempotency),
            "supports_action_lookup": bool(lookup_ok),
        }

    def build_report(self, caps: Optional[Dict[str, bool]] = None) -> Dict[str, Any]:
        sample = self.samples[0] if self.samples else {}
        e_key, e_scale = self._infer_energy(sample)
        f_key, f_scale = self._infer_fuel(sample)
        rev_key = self._infer_rev_key(sample)
        tick_key = self._infer_tick_key(sample)

        asset_keys: set[str] = set()
        for s in self.samples:
            assets = s.get("assets")
            if isinstance(assets, Mapping):
                asset_keys.update(str(k) for k in assets.keys())

        if caps is None:
            supports_revision = rev_key is not None and isinstance(sample.get(rev_key), int)
            supports_idempotency = "last_applied_action_ids" in sample
            supports_lookup = bool(self._probe_lookup_result)
        else:
            supports_revision = bool(caps.get("supports_revision", False))
            supports_idempotency = bool(caps.get("supports_idempotency", False))
            supports_lookup = bool(caps.get("supports_action_lookup", False))

        nivel = 2 if (supports_revision and supports_idempotency) else (1 if supports_revision else 0)
        elapsed_s = round(time.perf_counter() - self._start_ts, 4)
        return {
            "samples_captured": len(self.samples),
            "sniff_elapsed_s": elapsed_s,
            "match_id": str(sample.get("match_id", "")),
            "scenario_id": str(sample.get("scenario_id", sample.get("scenario", ""))),
            "schema_rev": str(sample.get("schema_rev", "unknown")),
            "inferred_keys": {
                "energy_key": e_key,
                "energy_scale_to_kj": e_scale,
                "fuel_key": f_key,
                "fuel_scale_to_kg": f_scale,
                "revision_key": rev_key,
                "tick_key": tick_key,
                "asset_keys": sorted(asset_keys),
            },
            "empirical_tick_ms": self.infer_empirical_tick_ms(),
            "capabilities": {
                "nivel": nivel,
                "supports_revision": supports_revision,
                "supports_idempotency": supports_idempotency,
                "supports_action_lookup": supports_lookup,
            },
        }

    def make_schema_mapper(self) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
        """Return a normalization mapper translating drifted raw keys into canonical SwarmAdapter keys."""
        def _mapper(raw: Dict[str, Any]) -> Dict[str, Any]:
            out = copy.deepcopy(raw)
            if "state_rev" not in out:
                if "revision" in out:
                    out["state_rev"] = out["revision"]
                elif "rev" in out:
                    out["state_rev"] = out["rev"]
            if "world_tick" not in out:
                if "cycle" in out:
                    out["world_tick"] = out["cycle"]
                elif "tick" in out:
                    out["world_tick"] = out["tick"]
            if "world_ts_ms" not in out and "ts_ms" in out:
                out["world_ts_ms"] = out["ts_ms"]
            res = out.get("resources")
            if isinstance(res, dict):
                # Map non-standard energy/fuel keys to canonical or Adapter-recognized aliases
                for k in list(res.keys()):
                    kl = str(k).lower()
                    if kl not in ("energy_kj", "energy_kwh", "energy_mj", "energy_j", "energy") and "energy" in kl:
                        val = float(res[k])
                        if "mwh" in kl:
                            res["energy_kj"] = val * 3_600_000.0
                        elif "mj" in kl:
                            res["energy_mj"] = val
                        elif "kwh" in kl:
                            res["energy_kwh"] = val
                        elif "kj" in kl:
                            res["energy_kj"] = val
                    if kl not in ("fuel_kg", "fuel_t", "fuel", "propellant_kg", "propellant_t") and (
                        "fuel" in kl or "propellant" in kl
                    ):
                        val = float(res[k])
                        if kl.endswith("_t") or "tonne" in kl or "ton" in kl:
                            res["fuel_t"] = val
                        else:
                            res["fuel_kg"] = val
            return out

        return _mapper

    async def sniff_async(
        self,
        transport: Any,
        unit_id: str = "commander-1",
        step_fn: Optional[Callable[[], Any]] = None,
        n_samples: Optional[int] = None,
    ) -> Dict[str, Any]:
        target_n = self.max_samples if n_samples is None else max(1, min(self.max_samples, int(n_samples)))
        self._start_ts = time.perf_counter()
        for i in range(target_n):
            if (time.perf_counter() - self._start_ts) >= self.timeout_s:
                break
            raw = transport.observe(unit_id)
            if inspect.isawaitable(raw):
                raw = await asyncio.wait_for(raw, timeout=max(0.5, self.timeout_s - (time.perf_counter() - self._start_ts)))
            self.observe_sample(raw)
            if isinstance(raw, Mapping) and isinstance(raw.get("state"), Mapping) and raw["state"].get("done"):
                break
            if step_fn is not None and i + 1 < target_n:
                s_res = step_fn()
                if inspect.isawaitable(s_res):
                    await s_res
        caps = await self.probe_transport_capabilities(transport)
        return self.build_report(caps)


def _create_local_world(scenario: str, seed: int, match_id: str) -> Any:
    if scenario in ("ScenarioA", "A"):
        return ScenarioAMilestones(match_id=match_id, seed=seed)
    if scenario in ("ScenarioB1", "B1"):
        return ScenarioBSharedClock(match_id=match_id, seed=seed, variant="B1")
    if scenario in ("ScenarioB2", "B2"):
        return ScenarioBSharedClock(match_id=match_id, seed=seed, variant="B2")
    if scenario in ("ScenarioC", "C"):
        return ScenarioCIndustrialOps(match_id=match_id, seed=seed)
    from swarm_eval.fixtures import create_scenario_world

    return create_scenario_world(scenario, match_id, seed)


def _build_specialist_fns(
    policy: Any,
    obs: ObservationEnvelope,
    swarm_mode: str,
    max_actions_per_tick: Optional[int] = 1,
    precomputed_props: Optional[List[ActionProposal]] = None,
) -> Dict[str, Callable[..., List[ActionProposal]]]:
    props = (
        list(precomputed_props)
        if precomputed_props is not None
        else dispatch_act_batch(policy, obs, max_actions=max_actions_per_tick)
    )
    default_asset = next(iter(obs.assets.keys()), "swarm-hq")

    if swarm_mode == "single-async":
        def _single(ctx: Any = None) -> List[ActionProposal]:
            return list(props)

        return {"operations": _single}

    def _logistics(ctx: Any = None) -> List[ActionProposal]:
        return [
            ActionProposal(
                proposal_id=f"att-log-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}",
                origin="logistics",
                asset_id=default_asset,
                action_type="ATTEST_LOGISTICS",
                expected_rev=obs.state_rev,
                expires_at_tick=obs.world_tick + 2,
            )
        ]

    def _maintenance(ctx: Any = None) -> List[ActionProposal]:
        vetoed = tuple(
            aid
            for aid, st in obs.assets.items()
            if st.availability in (AssetAvailability.FAULTED.value, AssetAvailability.DAMAGED.value)
        )
        out: List[ActionProposal] = [
            ActionProposal(
                proposal_id=f"att-mnt-{obs.match_id}-r{obs.state_rev}-t{obs.world_tick}",
                origin="maintenance",
                asset_id=default_asset,
                action_type="ATTEST_MAINTENANCE",
                expected_rev=obs.state_rev,
                expires_at_tick=obs.world_tick + 2,
                veto_assets=vetoed,
            )
        ]
        for prop in props:
            if prop.action_type in REPAIR_ACTIONS:
                out.append(
                    ActionProposal(
                        proposal_id=prop.proposal_id,
                        origin="maintenance",
                        asset_id=prop.asset_id,
                        action_type=prop.action_type,
                        params=dict(prop.params),
                        resource_req=dict(prop.resource_req),
                        precondition=dict(prop.precondition),
                        expected_rev=obs.state_rev,
                        expires_at_tick=prop.expires_at_tick,
                        ttl_ms=prop.ttl_ms,
                        priority=max(95, prop.priority),
                        expected_post=dict(prop.expected_post),
                    )
                )
        return out

    _FLIGHT_ACTS = ("launch", "ignite_stage", "burn_escape", "reenter_and_land", "LAUNCH_STAGE", "BURN_ESCAPE", "SAFE_RETURN_BURN")

    def _operations(ctx: Any = None) -> List[ActionProposal]:
        out: List[ActionProposal] = []
        for prop in props:
            if prop.action_type in REPAIR_ACTIONS:
                continue
            if swarm_mode == "swarm-4" and prop.action_type in _FLIGHT_ACTS:
                continue
            out.append(
                ActionProposal(
                    proposal_id=prop.proposal_id,
                    origin="operations",
                    asset_id=prop.asset_id,
                    action_type=prop.action_type,
                    params=dict(prop.params),
                    resource_req=dict(prop.resource_req),
                    precondition=dict(prop.precondition),
                    expected_rev=obs.state_rev,
                    expires_at_tick=prop.expires_at_tick,
                    ttl_ms=prop.ttl_ms,
                    priority=prop.priority,
                    expected_post=dict(prop.expected_post),
                )
            )
        return out

    fns: Dict[str, Callable[..., List[ActionProposal]]] = {
        "logistics": _logistics,
        "maintenance": _maintenance,
        "operations": _operations,
    }
    if swarm_mode == "swarm-4":
        def _flight(ctx: Any = None) -> List[ActionProposal]:
            out: List[ActionProposal] = []
            for prop in props:
                if prop.action_type not in _FLIGHT_ACTS:
                    continue
                out.append(
                    ActionProposal(
                        proposal_id=prop.proposal_id,
                        origin="flight",
                        asset_id=prop.asset_id,
                        action_type=prop.action_type,
                        params=dict(prop.params),
                        resource_req=dict(prop.resource_req),
                        precondition=dict(prop.precondition),
                        expected_rev=obs.state_rev,
                        expires_at_tick=prop.expires_at_tick,
                        ttl_ms=prop.ttl_ms,
                        priority=prop.priority,
                        expected_post=dict(prop.expected_post),
                    )
                )
            return out

        fns["flight"] = _flight
    return fns


async def _dispatch_policy_async(
    policy: Any,
    obs: ObservationEnvelope,
    max_actions: Optional[int] = 1,
) -> List[ActionProposal]:
    """Use policy.act_async(obs) when available inside the async runner loop, else dispatch_act_batch."""
    if max_actions is not None and int(max_actions) <= 0:
        return []
    if (max_actions is None or int(max_actions) == 1) and hasattr(policy, "act_async") and callable(policy.act_async):
        prop = await policy.act_async(obs)
        return [prop] if prop is not None else []
    return dispatch_act_batch(policy, obs, max_actions=max_actions)


async def run_live(
    *,
    transport_type: str = "local",
    url: Optional[str] = None,
    scenario: str = "S1_TURN_MISSION",
    seed: int = 42,
    policy: Optional[str] = None,
    swarm_mode: Optional[str] = None,
    max_actions_per_tick: int = 1,
    ledger_dir: Optional[str | Path] = None,
    record_fixtures: Optional[str | Path] = None,
    sniff_only: bool = False,
    tick_ms: Optional[int] = None,
    max_ticks: int = 100,
    confirm_mode: Literal["next_obs", "receipt"] = "next_obs",
    auth_token: Optional[str] = None,
    match_id: Optional[str] = None,
    unit_id: Optional[str] = None,
    transport_instance: Any = None,
    install_signals: bool = True,
    async_fable: Optional[bool] = None,
    fable_advisor: Optional[Any] = None,
    fable_step_fn: Optional[Callable[..., Any]] = None,
    advisor_provider: Optional[str] = None,
) -> Dict[str, Any]:
    """Run live async control loop (or --sniff-only) with SchemaSniffer, WAL reconcile, and graceful shutdown."""
    eff_auth = _resolve_auth_token(auth_token)
    cfg = resolve_runtime_defaults(
        policy=policy,
        swarm_mode=swarm_mode,
        auth_token=eff_auth,
        advisor_provider=advisor_provider,
    )
    eff_async_fable = bool(cfg["async_fable"]) if async_fable is None else bool(async_fable)
    cfg["async_fable"] = eff_async_fable
    eff_match_id = match_id or f"live-{scenario}-s{seed}"
    is_ind = scenario in (
        "S3_IND_MAINT",
        "S5_HIDDEN_BREAKDOWN",
        "ScenarioC",
        "C",
        "S10_PARALLEL_PLANT_M6_16",
        "S11_SHIPYARD_PRIVATE_CHANNELS",
    )
    eff_unit_id = unit_id or ("coordinator" if is_ind else "commander-1")

    world: Any = None
    owns_transport = transport_instance is None
    sniffer = SchemaSniffer(max_samples=10, timeout_s=55.0, record_fixtures_path=record_fixtures)
    mapper = sniffer.make_schema_mapper()

    if transport_instance is not None:
        transport = transport_instance
    elif transport_type == "local":
        world = _create_local_world(scenario, seed, eff_match_id)
        if tick_ms is not None and hasattr(world, "clock"):
            world.clock.tick_ms = max(1, int(tick_ms))
        transport = LocalSimTransport(world, supports_action_lookup=False)
    elif transport_type == "http":
        if not url:
            raise ValueError("--url is required for --transport http")
        transport = AsyncSDKHttpTransport(
            base_url=url,
            auth_token=eff_auth,
            schema_mapper=mapper,
        )
    elif transport_type == "ws":
        if not url:
            raise ValueError("--url is required for --transport ws")
        transport = AsyncWebSocketTransport(
            url=url,
            auth_token=eff_auth,
            schema_mapper=mapper,
        )
    elif transport_type == "callback":
        raise ValueError("transport_instance must be provided for --transport callback programmatically")
    else:
        raise ValueError(f"Unsupported transport: {transport_type!r}")

    stop_event = asyncio.Event()
    installed_sigs: List[signal.Signals] = []
    loop = asyncio.get_running_loop()
    if install_signals:
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
                installed_sigs.append(sig)
            except (NotImplementedError, RuntimeError):
                pass

    tmp_ledger_ctx: Optional[tempfile.TemporaryDirectory[str]] = None
    if ledger_dir is None:
        tmp_ledger_ctx = tempfile.TemporaryDirectory(prefix="swarm_runner_ledger_")
        eff_ledger_dir = Path(tmp_ledger_ctx.name)
    else:
        eff_ledger_dir = Path(ledger_dir)
    eff_ledger_dir.mkdir(parents=True, exist_ok=True)
    ledger = DurableLedger(
        db_path=str(eff_ledger_dir / "ledger.sqlite"),
        jsonl_path=str(eff_ledger_dir / "ledger.jsonl"),
    )

    fable_archive: Any = None
    fable_worker: Any = None
    owns_fable_advisor = False
    eff_fable_advisor: Any = fable_advisor
    fable_submitted = 0
    fable_active_task: Optional[asyncio.Task[None]] = None
    policy_obj: Any = None

    try:
        step_fn = None
        if world is not None:
            if hasattr(world, "step_tick"):
                step_fn = world.step_tick
            elif hasattr(world, "advance_world"):
                step_fn = lambda: world.advance_world(tick_ms or getattr(world.clock, "tick_ms", 1000))

        if sniff_only:
            report = await sniffer.sniff_async(transport, unit_id=eff_unit_id, step_fn=step_fn)
            return {"mode": "sniff_only", "schema_report": report, "config": cfg}

        # Startup single-sample sniff (does not burn match ticks) + capability probe
        schema_report = await sniffer.sniff_async(transport, unit_id=eff_unit_id, n_samples=1)
        eff_tick_ms = max(1, int(tick_ms or schema_report.get("empirical_tick_ms") or 1000))
        cfg["tick_ms"] = eff_tick_ms
        caps = schema_report["capabilities"]
        if sniffer.samples:
            eff_match_id = str(sniffer.samples[0].get("match_id") or eff_match_id)

        adapter = SwarmAdapter(
            transport,
            tick_ms=eff_tick_ms,
            max_obs_age_ms=max(2000, eff_tick_ms * 4),
            server_supports_revision=caps["supports_revision"],
            server_supports_idempotency=caps["supports_idempotency"],
            server_supports_action_lookup=caps["supports_action_lookup"],
            clock_fn=(lambda: int(world.clock.world_ts_ms)) if world is not None else None,
            ledger=ledger,
            confirm_mode=confirm_mode,
        )
        env_wrapper = AdapterEnvWrapper(adapter, unit_id=eff_unit_id)
        quorum_roles = () if cfg["swarm_mode"] == "single-async" else ("logistics", "maintenance")
        coordinator = create_coordinator(
            cfg["swarm_mode"],
            env=env_wrapper,
            ledger=ledger,
            max_actions_per_cycle=max_actions_per_tick,
            required_quorum_roles=quorum_roles,
            confirm_mode=confirm_mode,
            unit_id=eff_unit_id,
            tick_ms=eff_tick_ms,
        )

        # Mandatory WAL startup reconciliation before entering tick loop
        startup_reconcile = await coordinator.reconcile_unresolved(eff_match_id, include_pre_dispatch=True)

        policy_obj = build_runner_policy(
            cfg["policy"],
            advisor_enabled=cfg["advisor_enabled"],
            tick_ms=eff_tick_ms,
            advisor_provider=cfg["advisor_provider"],
        )
        cfg["advisor_backend"] = getattr(policy_obj, "advisor_backend", None)
        policy_obj.reset({"scenario_id": scenario}, seed=seed, cache_mode="cold")

        if eff_async_fable:
            from .advisor import AsyncFableWorker, Claude5Client, envelope_to_advisor_observation
            from .verified_archive import VerifiedArchive

            fable_archive = VerifiedArchive(db_path=str(eff_ledger_dir / "fable_archive.sqlite"))
            if eff_fable_advisor is None:
                eff_fable_advisor = Claude5Client(
                    model_id="claude-fable-5-2",
                    mode="plan",
                    effort="low",
                    speed="fast",
                )
                owns_fable_advisor = True
            fable_worker = AsyncFableWorker(
                advisor=eff_fable_advisor,
                archive=fable_archive,
                enabled=True,
            )

        ticks_executed = 0
        polls_executed = 0
        max_polls = max(max_ticks * 8, max_ticks + 32)
        last_idle_sig: Optional[Tuple[int, int]] = None
        actions_approved = 0
        actions_rejected = 0
        reconciled_total: List[Tuple[str, str]] = list(startup_reconcile)
        last_obs: Optional[ObservationEnvelope] = None
        idle_sleep_s = min(0.05, max(0.005, float(eff_tick_ms) / 4000.0))

        while ticks_executed < max_ticks and polls_executed < max_polls and not stop_event.is_set():
            if world is not None and world.state.get("done", False):
                break
            polls_executed += 1
            raw_obs = transport.observe(eff_unit_id)
            if inspect.isawaitable(raw_obs):
                raw_obs = await raw_obs
            if isinstance(raw_obs, Mapping):
                sniffer.observe_sample(raw_obs)
            obs = adapter.normalize_observation(
                raw_obs,
                unit_id=eff_unit_id,
                current_world_ms=int(world.clock.world_ts_ms) if world is not None else None,
            )
            last_obs = obs
            if obs.raw_state.get("done", False):
                break

            cur_sig = (int(obs.world_tick), int(obs.state_rev))
            if world is None and last_idle_sig is not None and cur_sig == last_idle_sig:
                rec_outcomes = await coordinator.reconcile_unresolved(
                    eff_match_id, live_obs=obs, include_pre_dispatch=False
                )
                reconciled_total.extend(rec_outcomes)
                await asyncio.sleep(idle_sleep_s)
                continue

            if fable_worker is not None and (fable_active_task is None or fable_active_task.done()):
                from .advisor import envelope_to_advisor_observation

                adv_obs = envelope_to_advisor_observation(obs, fixture_id=eff_match_id)
                fable_active_task = fable_worker.submit(adv_obs)
                if fable_active_task is not None:
                    fable_submitted += 1

            pre_props = await _dispatch_policy_async(
                policy_obj,
                obs,
                max_actions=max_actions_per_tick,
            )
            spec_fns = _build_specialist_fns(
                policy_obj,
                obs,
                cfg["swarm_mode"],
                max_actions_per_tick=max_actions_per_tick,
                precomputed_props=pre_props,
            )
            cycle_res = await coordinator.execute_cycle(eff_match_id, spec_fns)
            approved_n = len(cycle_res.get("approved", ()))
            rejected_n = len(cycle_res.get("rejected", ()))
            actions_approved += approved_n
            actions_rejected += rejected_n
            for rcpt in cycle_res.get("receipts", ()):
                if hasattr(policy_obj, "on_receipt"):
                    policy_obj.on_receipt(rcpt)

            if world is not None and not world.state.get("done", False):
                if is_ind and hasattr(world, "step_tick"):
                    world.step_tick()
                elif hasattr(world, "step_tick") and not approved_n:
                    world.step_tick()
                elif not hasattr(world, "step_tick") and hasattr(world, "advance_world"):
                    if int(world.clock.world_tick) == int(obs.world_tick):
                        world.advance_world(eff_tick_ms)

            # Reconcile pending IN_FLIGHT_ACKED against post-action observation when confirm_mode == "next_obs"
            post_obs = await env_wrapper.snapshot()
            last_obs = post_obs
            rec_outcomes = await coordinator.reconcile_unresolved(
                eff_match_id, live_obs=post_obs, include_pre_dispatch=False
            )
            reconciled_total.extend(rec_outcomes)

            if fable_worker is not None:
                from .advisor import envelope_to_advisor_observation

                await asyncio.sleep(0)
                post_adv_obs = envelope_to_advisor_observation(post_obs, fixture_id=eff_match_id)
                fable_worker.poll_ready(post_adv_obs, step_fn=fable_step_fn)

            progressed = (
                world is not None
                or int(post_obs.world_tick) > int(obs.world_tick)
                or int(post_obs.state_rev) > int(obs.state_rev)
                or approved_n > 0
                or rejected_n > 0
            )
            if progressed:
                ticks_executed += 1
                last_idle_sig = None
            else:
                last_idle_sig = (int(post_obs.world_tick), int(post_obs.state_rev))
                await asyncio.sleep(idle_sleep_s)

        if fable_worker is not None and last_obs is not None:
            from .advisor import envelope_to_advisor_observation

            if fable_active_task is not None and fable_active_task.done():
                fable_worker.poll_ready(
                    envelope_to_advisor_observation(last_obs, fixture_id=eff_match_id),
                    step_fn=fable_step_fn,
                )

        final_report = sniffer.build_report(caps)
        async_fable_summary: Dict[str, Any] = {
            "enabled": eff_async_fable,
            "submitted": fable_submitted,
            "accepted": int(fable_worker.accepted_count) if fable_worker is not None else 0,
            "rejected": int(fable_worker.rejected_count) if fable_worker is not None else 0,
            "last_rejection_reason": fable_worker.last_rejection_reason if fable_worker is not None else None,
            "archive_entries": int(fable_archive.count(eff_match_id)) if fable_archive is not None else 0,
        }
        return {
            "mode": "run",
            "match_id": eff_match_id,
            "scenario": scenario,
            "seed": seed,
            "config": cfg,
            "confirm_mode": confirm_mode,
            "effective_tick_ms": eff_tick_ms,
            "ticks_executed": ticks_executed,
            "polls_executed": polls_executed,
            "world_tick_end": last_obs.world_tick if last_obs else 0,
            "actions_approved": actions_approved,
            "actions_rejected": actions_rejected,
            "startup_reconcile": startup_reconcile,
            "reconciled": reconciled_total,
            "unresolved_remaining": ledger.unresolved(eff_match_id),
            "quarantined": ledger.quarantined_assets(eff_match_id),
            "stopped_by_signal": stop_event.is_set(),
            "final_phase": last_obs.phase if last_obs else None,
            "final_milestones": list(last_obs.milestones) if last_obs else [],
            "success": bool(world.state.get("success")) if world is not None else None,
            "async_fable": async_fable_summary,
            "schema_report": final_report,
        }
    finally:
        if fable_worker is not None:
            for t in list(getattr(fable_worker, "_tasks", ())):
                if not t.done():
                    t.cancel()
            await fable_worker.wait_pending()
        if owns_fable_advisor and eff_fable_advisor is not None and hasattr(eff_fable_advisor, "aclose"):
            await eff_fable_advisor.aclose()
        if policy_obj is not None and hasattr(policy_obj, "advisor") and hasattr(policy_obj.advisor, "aclose"):
            await policy_obj.advisor.aclose()
        if (
            policy_obj is not None
            and getattr(policy_obj, "durable_client", None) is not None
            and hasattr(policy_obj.durable_client, "aclose")
        ):
            await policy_obj.durable_client.aclose()
        if fable_archive is not None:
            fable_archive.close()
        for sig in installed_sigs:
            try:
                loop.remove_signal_handler(sig)
            except Exception:
                pass
        ledger.close()
        if tmp_ledger_ctx is not None:
            tmp_ledger_ctx.cleanup()
        if owns_transport and hasattr(transport, "close"):
            c_res = transport.close()
            if inspect.isawaitable(c_res):
                await c_res


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Swarm-rocket live async runner & SchemaSniffer")
    parser.add_argument("--transport", default="local", choices=["local", "http", "ws", "callback"])
    parser.add_argument("--url", default=None)
    parser.add_argument("--scenario", default="S1_TURN_MISSION")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--policy", default=None, choices=["v1", "v2", "v3", "v4b", "v5"])
    parser.add_argument("--swarm-mode", default=None, choices=["single-async", "swarm-3", "swarm-4"])
    parser.add_argument("--max-actions-per-tick", type=int, default=1)
    parser.add_argument("--ledger-dir", default=None)
    parser.add_argument("--record-fixtures", default=None)
    parser.add_argument("--sniff-only", action="store_true")
    parser.add_argument("--tick-ms", type=int, default=None)
    parser.add_argument("--max-ticks", type=int, default=100)
    parser.add_argument("--confirm-mode", default="next_obs", choices=["next_obs", "receipt"])
    parser.add_argument("--auth-token", default=None)
    parser.add_argument("--advisor-provider", default=None, choices=["auto", "jev", "claude", "foundry", "durable", "mock"])
    parser.add_argument("--match-id", default=None)
    parser.add_argument("--unit-id", default=None)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = asyncio.run(
        run_live(
            transport_type=args.transport,
            url=args.url,
            scenario=args.scenario,
            seed=args.seed,
            policy=args.policy,
            swarm_mode=args.swarm_mode,
            max_actions_per_tick=args.max_actions_per_tick,
            ledger_dir=args.ledger_dir,
            record_fixtures=args.record_fixtures,
            sniff_only=args.sniff_only,
            tick_ms=args.tick_ms,
            max_ticks=args.max_ticks,
            confirm_mode=args.confirm_mode,
            auth_token=args.auth_token,
            advisor_provider=args.advisor_provider,
            match_id=args.match_id,
            unit_id=args.unit_id,
        )
    )
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
