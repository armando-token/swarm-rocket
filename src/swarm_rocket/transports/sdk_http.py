"""Branch 1: REST/HTTP SDK transport (sync & async) and declarative GoalCompiler."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

import httpx

from ..contracts import (
    AckStatus,
    ActionCommand,
    ActionProposal,
    ObservationEnvelope,
    SubmitReceipt,
)
from . import RateLimitError


class GoalCompiler:
    """Compiles high-level declarative goals (set_goal / keep_goal) into ActionProposals."""

    def __init__(self, default_ttl_ms: int = 2000):
        self.default_ttl_ms = default_ttl_ms
        self.active_goals: Dict[str, Dict[str, Any]] = {}

    def set_goal(self, goal_id: str, target: str, params: Optional[Dict[str, Any]] = None) -> None:
        self.active_goals[goal_id] = {"mode": "set_goal", "target": target, "params": dict(params or {})}

    def keep_goal(self, goal_id: str, invariant: str, params: Optional[Dict[str, Any]] = None) -> None:
        self.active_goals[goal_id] = {"mode": "keep_goal", "invariant": invariant, "params": dict(params or {})}

    def compile(self, obs: ObservationEnvelope) -> List[ActionProposal]:
        proposals: List[ActionProposal] = []
        for goal_id, spec in sorted(self.active_goals.items()):
            target = spec.get("target") or spec.get("invariant") or ""
            if target == "LAUNCH" and obs.phase == "PRE_LAUNCH":
                action_type = "launch" if obs.raw_state.get("vehicle_ready", True) else "build_vehicle"
                asset_id = "swarm-hq" if "swarm-hq" in obs.assets else "rocket-1"
                proposals.append(
                    ActionProposal(
                        proposal_id=f"goal-{goal_id}-r{obs.state_rev}",
                        origin=obs.unit_id,
                        asset_id=asset_id,
                        action_type=action_type,
                        expected_rev=obs.state_rev,
                        expires_at_tick=obs.world_tick + 2,
                        ttl_ms=self.default_ttl_ms,
                        priority=80,
                        evidence={"goal_id": goal_id, "mode": spec["mode"]},
                    )
                )
            elif target == "ORBITAL_ESCAPE" and obs.phase == "LEO":
                asset_id = "swarm-hq" if "swarm-hq" in obs.assets else "rocket-1"
                proposals.append(
                    ActionProposal(
                        proposal_id=f"goal-{goal_id}-r{obs.state_rev}",
                        origin=obs.unit_id,
                        asset_id=asset_id,
                        action_type="burn_escape",
                        expected_rev=obs.state_rev,
                        expires_at_tick=obs.world_tick + 2,
                        ttl_ms=self.default_ttl_ms,
                        priority=85,
                        evidence={"goal_id": goal_id, "mode": spec["mode"]},
                    )
                )
        return proposals


def _build_default_headers(
    auth_token: Optional[str],
    headers: Optional[Mapping[str, str]],
) -> Dict[str, str]:
    merged = dict(headers or {})
    if auth_token and "Authorization" not in merged and "authorization" not in merged:
        merged["Authorization"] = f"Bearer {auth_token}"
    return merged


def _parse_http_submit_response(resp: httpx.Response, cmd: ActionCommand) -> SubmitReceipt:
    if resp.status_code == 429:
        retry_ms: Optional[int] = None
        ra = resp.headers.get("Retry-After")
        if ra:
            try:
                retry_ms = int(float(ra) * 1000.0)
            except ValueError:
                retry_ms = None
        raise RateLimitError("http_429_submit", retry_after_ms=retry_ms)

    if resp.status_code >= 500:
        return SubmitReceipt(
            match_id=cmd.match_id,
            action_id=cmd.action_id,
            state=AckStatus.UNCERTAIN_TRANSPORT.value,
            reason_code=f"http_{resp.status_code}",
            ack_ts_ms=cmd.created_at_world_ms,
            retryable=False,
        )

    if resp.status_code in (400, 409, 422):
        try:
            data = resp.json()
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}
        reason_raw = data.get("reason_code", data.get("reason", data.get("detail", data.get("error"))))
        reason_str = str(reason_raw) if reason_raw is not None else f"http_{resp.status_code}"
        explicit_state = data.get("state", data.get("ack_status"))
        if explicit_state:
            state = str(explicit_state)
        elif resp.status_code == 400:
            state = AckStatus.REJECTED_INVALID.value
        elif resp.status_code == 409:
            rl = reason_str.lower()
            state = AckStatus.REJECTED_STALE.value if ("stale" in rl or "revision" in rl) else AckStatus.REJECTED_CONFLICT.value
        else:  # 422
            rl = reason_str.lower()
            state = AckStatus.REJECTED_STALE.value if ("stale" in rl or "revision" in rl) else AckStatus.REJECTED_INVALID.value
        return SubmitReceipt(
            match_id=str(data.get("match_id", cmd.match_id)),
            action_id=str(data.get("action_id", cmd.action_id)),
            state=state,
            reason_code=reason_str,
            server_revision=data.get("server_revision"),
            server_world_tick=data.get("server_world_tick"),
            ack_ts_ms=int(data.get("ack_ts_ms", cmd.created_at_world_ms)),
            applied_delta=data.get("applied_delta"),
            retryable=bool(data.get("retryable", False)),
        )

    resp.raise_for_status()
    data = resp.json()
    return SubmitReceipt(
        match_id=str(data.get("match_id", cmd.match_id)),
        action_id=str(data.get("action_id", cmd.action_id)),
        state=str(data.get("state", data.get("ack_status", AckStatus.ACCEPTED.value))),
        reason_code=data.get("reason_code", data.get("reason")),
        server_revision=data.get("server_revision"),
        server_world_tick=data.get("server_world_tick"),
        ack_ts_ms=int(data.get("ack_ts_ms", cmd.created_at_world_ms)),
        applied_delta=data.get("applied_delta"),
        retryable=bool(data.get("retryable", False)),
    )


class SDKHttpTransport:
    """REST/HTTP transport using httpx.Client (supports MockTransport for offline testing)."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        timeout_s: float = 2.0,
        client: Optional[httpx.Client] = None,
        supports_action_lookup: bool = True,
        auth_token: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        observe_path: str = "/observations/{unit_id}",
        submit_path: str = "/actions",
        lookup_path: str = "/actions/{action_id}",
        schema_mapper: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.supports_action_lookup = supports_action_lookup
        self.default_headers = _build_default_headers(auth_token, headers)
        self.observe_path = observe_path
        self.submit_path = submit_path
        self.lookup_path = lookup_path
        self.schema_mapper = schema_mapper
        self._owns_client = client is None
        self._client = client or httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout_s,
            headers=self.default_headers,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def observe(self, unit_id: str) -> Dict[str, Any]:
        path = self.observe_path.format(unit_id=unit_id)
        try:
            resp = self._client.get(f"{self.base_url}{path}", headers=self.default_headers or None)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except httpx.ConnectError as exc:
            raise ConnectionResetError(str(exc)) from exc
        if resp.status_code == 429:
            raise RateLimitError("http_429_observe")
        resp.raise_for_status()
        data = dict(resp.json())
        if self.schema_mapper is not None:
            data = self.schema_mapper(data)
        return data

    def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        headers = {**self.default_headers, "Idempotency-Key": cmd.idempotency_key or cmd.action_id}
        payload = cmd.to_dict()
        path = self.submit_path
        try:
            resp = self._client.post(f"{self.base_url}{path}", json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except httpx.ConnectError as exc:
            raise ConnectionResetError(str(exc)) from exc
        return _parse_http_submit_response(resp, cmd)

    def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup:
            return None
        path = self.lookup_path.format(action_id=action_id)
        try:
            resp = self._client.get(f"{self.base_url}{path}", headers=self.default_headers or None)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except httpx.ConnectError as exc:
            raise ConnectionResetError(str(exc)) from exc
        if resp.status_code == 404:
            return None
        if resp.status_code == 429:
            raise RateLimitError("http_429_lookup")
        resp.raise_for_status()
        return dict(resp.json())


class AsyncSDKHttpTransport:
    """Async REST/HTTP transport using httpx.AsyncClient with connection pooling and 4xx parsing."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        timeout_s: float = 2.0,
        client: Optional[httpx.AsyncClient] = None,
        limits: Optional[httpx.Limits] = None,
        supports_action_lookup: bool = True,
        auth_token: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        observe_path: str = "/observations/{unit_id}",
        submit_path: str = "/actions",
        lookup_path: str = "/actions/{action_id}",
        schema_mapper: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        self.supports_action_lookup = supports_action_lookup
        self.default_headers = _build_default_headers(auth_token, headers)
        self.observe_path = observe_path
        self.submit_path = submit_path
        self.lookup_path = lookup_path
        self.schema_mapper = schema_mapper
        self._owns_client = client is None
        eff_limits = limits or httpx.Limits(max_connections=32, max_keepalive_connections=16)
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=self.timeout_s,
            limits=eff_limits,
            headers=self.default_headers,
        )

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "AsyncSDKHttpTransport":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def observe(self, unit_id: str) -> Dict[str, Any]:
        path = self.observe_path.format(unit_id=unit_id)
        try:
            resp = await self._client.get(f"{self.base_url}{path}", headers=self.default_headers or None)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except httpx.ConnectError as exc:
            raise ConnectionResetError(str(exc)) from exc
        if resp.status_code == 429:
            raise RateLimitError("http_429_observe")
        resp.raise_for_status()
        data = dict(resp.json())
        if self.schema_mapper is not None:
            data = self.schema_mapper(data)
        return data

    async def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        headers = {**self.default_headers, "Idempotency-Key": cmd.idempotency_key or cmd.action_id}
        payload = cmd.to_dict()
        path = self.submit_path
        try:
            resp = await self._client.post(f"{self.base_url}{path}", json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except httpx.ConnectError as exc:
            raise ConnectionResetError(str(exc)) from exc
        return _parse_http_submit_response(resp, cmd)

    async def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup:
            return None
        path = self.lookup_path.format(action_id=action_id)
        try:
            resp = await self._client.get(f"{self.base_url}{path}", headers=self.default_headers or None)
        except httpx.TimeoutException as exc:
            raise TimeoutError(str(exc)) from exc
        except httpx.ConnectError as exc:
            raise ConnectionResetError(str(exc)) from exc
        if resp.status_code == 404:
            return None
        if resp.status_code == 429:
            raise RateLimitError("http_429_lookup")
        resp.raise_for_status()
        return dict(resp.json())
