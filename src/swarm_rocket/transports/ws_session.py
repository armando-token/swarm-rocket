"""Branch 2: Message session and async WebSocket transport with inbox correlation and reconnect backoff."""

from __future__ import annotations

import asyncio
import copy
import json
import uuid
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional

import websockets
from websockets.asyncio.client import connect as ws_connect

from ..contracts import AckStatus, ActionCommand, SubmitReceipt
from . import RateLimitError


class MessageSessionTransport:
    """Message-session transport maintaining inbox correlation and deterministic reconnect schedule."""

    def __init__(
        self,
        world: Any,
        supports_action_lookup: bool = False,
        base_backoff_s: float = 0.05,
        max_backoff_s: float = 2.0,
    ):
        self._world = world
        self.supports_action_lookup = supports_action_lookup
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.inbox: Deque[Dict[str, Any]] = deque(maxlen=5000)
        self.ack_by_action_id: Dict[str, Dict[str, Any]] = {}
        self.connected: bool = True
        self.reconnect_attempts: int = 0

    def reconnect_delay_s(self, attempt: int) -> float:
        exp = min(self.max_backoff_s, self.base_backoff_s * (2 ** max(0, attempt - 1)))
        return round(exp, 6)

    def reconnect(self) -> float:
        self.reconnect_attempts += 1
        delay = self.reconnect_delay_s(self.reconnect_attempts)
        self.connected = True
        return delay

    def observe(self, unit_id: str) -> Dict[str, Any]:
        if not self.connected:
            raise ConnectionResetError("session_disconnected")
        obs = self._world.observe(unit_id)
        self.inbox.append({"type": "state_snapshot", "payload": copy.deepcopy(obs)})
        return obs

    def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        if not self.connected:
            raise ConnectionResetError("session_disconnected")
        rec: SubmitReceipt = self._world.apply(cmd)
        payload = rec.to_dict()
        self.ack_by_action_id[cmd.action_id] = payload
        self.inbox.append({"type": "command_ack", "action_id": cmd.action_id, "payload": payload})
        return rec

    def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup:
            return None
        return self.ack_by_action_id.get(action_id)


class AsyncWebSocketTransport:
    """Async WebSocket transport built on websockets>=13.0 with keepalive, reconnect backoff, and schema mapping."""

    def __init__(
        self,
        url: str,
        auth_token: Optional[str] = None,
        headers: Optional[Mapping[str, str]] = None,
        schema_mapper: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        ping_interval: float = 20.0,
        ping_timeout: float = 20.0,
        base_backoff_s: float = 0.05,
        max_backoff_s: float = 2.0,
        request_timeout_s: float = 5.0,
        max_reconnect_attempts: int = 5,
        supports_action_lookup: bool = True,
        connect_fn: Optional[Callable[..., Any]] = None,
    ):
        self.url = url
        self.auth_token = auth_token
        self.headers = dict(headers or {})
        self.schema_mapper = schema_mapper
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.base_backoff_s = base_backoff_s
        self.max_backoff_s = max_backoff_s
        self.request_timeout_s = request_timeout_s
        self.max_reconnect_attempts = max(1, int(max_reconnect_attempts))
        self.supports_action_lookup = supports_action_lookup
        self._connect_fn = connect_fn or ws_connect

        self.inbox: Deque[Dict[str, Any]] = deque(maxlen=5000)
        self.ack_by_action_id: Dict[str, Dict[str, Any]] = {}
        self.reconnect_attempts: int = 0
        self.connected: bool = False

        self._ws: Any = None
        self._closed: bool = False
        self._reader_task: Optional[asyncio.Task[None]] = None
        self._connect_lock = asyncio.Lock()
        self._pending_requests: Dict[str, asyncio.Future[Dict[str, Any]]] = {}
        self._pending_acks: Dict[str, asyncio.Future[Dict[str, Any]]] = {}
        self._pending_obs: List[asyncio.Future[Dict[str, Any]]] = []
        self._latest_obs: Optional[Dict[str, Any]] = None

    def _build_headers(self) -> Dict[str, str]:
        merged = dict(self.headers)
        if self.auth_token and "Authorization" not in merged and "authorization" not in merged:
            merged["Authorization"] = f"Bearer {self.auth_token}"
        return merged

    def reconnect_delay_s(self, attempt: int) -> float:
        exp = min(self.max_backoff_s, self.base_backoff_s * (2 ** max(0, attempt - 1)))
        return round(exp, 6)

    def _map_obs(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        payload = copy.deepcopy(raw)
        if self.schema_mapper is not None:
            return self.schema_mapper(payload)
        return payload

    def _fail_pending(self, exc: BaseException) -> None:
        for fut in list(self._pending_requests.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_requests.clear()
        for fut in list(self._pending_acks.values()):
            if not fut.done():
                fut.set_exception(exc)
        self._pending_acks.clear()
        for fut in self._pending_obs:
            if not fut.done():
                fut.set_exception(exc)
        self._pending_obs.clear()

    def _handle_incoming_message(self, msg: Dict[str, Any]) -> None:
        self.inbox.append(copy.deepcopy(msg))
        m_type = str(msg.get("type", "")).lower()
        req_id = msg.get("request_id")

        if m_type in ("command_ack", "ack", "receipt", "submit_receipt") or (
            "action_id" in msg and ("state" in msg or "ack_status" in msg)
        ):
            payload = dict(msg.get("payload")) if isinstance(msg.get("payload"), dict) else dict(msg)
            aid = str(payload.get("action_id", msg.get("action_id", "")))
            if aid:
                self.ack_by_action_id[aid] = payload
                fut_ack = self._pending_acks.pop(aid, None)
                if fut_ack is not None and not fut_ack.done():
                    fut_ack.set_result(payload)
            if req_id and req_id in self._pending_requests:
                fut_req = self._pending_requests.pop(str(req_id))
                if not fut_req.done():
                    fut_req.set_result(payload)
            return

        if m_type in ("lookup_result", "action_lookup"):
            if req_id and str(req_id) in self._pending_requests:
                fut_req = self._pending_requests.pop(str(req_id))
                if not fut_req.done():
                    fut_req.set_result(msg)
            return

        if m_type == "error":
            if req_id and str(req_id) in self._pending_requests:
                fut_req = self._pending_requests.pop(str(req_id))
                if not fut_req.done():
                    fut_req.set_result(msg)
            aid = msg.get("action_id")
            if aid and str(aid) in self._pending_acks:
                fut_ack = self._pending_acks.pop(str(aid))
                if not fut_ack.done():
                    fut_ack.set_result(msg)
            return

        # Observation / state snapshot frame
        raw_obs = msg.get("payload") if (m_type == "state_snapshot" and isinstance(msg.get("payload"), dict)) else msg
        if isinstance(raw_obs, dict) and (
            m_type in ("state_snapshot", "observation", "obs", "state")
            or "resources" in raw_obs
            or "world_tick" in raw_obs
            or "state_rev" in raw_obs
            or "revision" in raw_obs
        ):
            mapped = self._map_obs(raw_obs)
            self._latest_obs = mapped
            if req_id and str(req_id) in self._pending_requests:
                fut_req = self._pending_requests.pop(str(req_id))
                if not fut_req.done():
                    fut_req.set_result(mapped)
            for fut in self._pending_obs:
                if not fut.done():
                    fut.set_result(copy.deepcopy(mapped))
            self._pending_obs.clear()
            return

        if req_id and str(req_id) in self._pending_requests:
            fut_req = self._pending_requests.pop(str(req_id))
            if not fut_req.done():
                fut_req.set_result(msg)

    async def _reader_loop(self, ws: Any) -> None:
        try:
            async for raw in ws:
                if isinstance(raw, (bytes, bytearray)):
                    raw_text = raw.decode("utf-8")
                else:
                    raw_text = str(raw)
                try:
                    msg = json.loads(raw_text)
                except json.JSONDecodeError:
                    continue
                if isinstance(msg, dict):
                    self._handle_incoming_message(msg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.connected = False
            self._fail_pending(ConnectionResetError(f"ws_disconnected:{exc}"))
        finally:
            if self._ws is ws:
                self.connected = False
                self._ws = None
                self._fail_pending(ConnectionResetError("ws_connection_closed"))

    async def connect(self) -> None:
        async with self._connect_lock:
            if self._closed:
                raise ConnectionResetError("transport_closed")
            if self.connected and self._ws is not None:
                return
            last_exc: Optional[BaseException] = None
            for attempt in range(1, self.max_reconnect_attempts + 1):
                try:
                    headers = self._build_headers()
                    ws = await self._connect_fn(
                        self.url,
                        additional_headers=headers or None,
                        ping_interval=self.ping_interval,
                        ping_timeout=self.ping_timeout,
                    )
                    self._ws = ws
                    self.connected = True
                    self._reader_task = asyncio.create_task(self._reader_loop(ws))
                    return
                except Exception as exc:
                    last_exc = exc
                    self.reconnect_attempts += 1
                    if attempt < self.max_reconnect_attempts:
                        await asyncio.sleep(self.reconnect_delay_s(self.reconnect_attempts))
            raise ConnectionResetError(f"ws_connect_failed:{last_exc}")

    async def _ensure_connected(self) -> Any:
        if not self.connected or self._ws is None:
            await self.connect()
        return self._ws

    async def observe(self, unit_id: str) -> Dict[str, Any]:
        last_exc: Optional[BaseException] = None
        for _ in range(2):
            ws = await self._ensure_connected()
            loop = asyncio.get_running_loop()
            req_id = f"obs-{uuid.uuid4().hex[:12]}"
            fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
            obs_fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
            self._pending_requests[req_id] = fut
            self._pending_obs.append(obs_fut)
            try:
                await ws.send(json.dumps({"type": "observe", "unit_id": unit_id, "request_id": req_id}))
                done, _ = await asyncio.wait(
                    {fut, obs_fut},
                    timeout=self.request_timeout_s,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    raise TimeoutError("ws_observe_timeout")
                first = next(iter(done))
                return first.result()
            except ConnectionError as exc:
                last_exc = exc
                self.connected = False
                self._ws = None
                self.reconnect_attempts += 1
                await asyncio.sleep(self.reconnect_delay_s(self.reconnect_attempts))
            finally:
                self._pending_requests.pop(req_id, None)
                if obs_fut in self._pending_obs:
                    self._pending_obs.remove(obs_fut)
        raise ConnectionResetError(f"ws_observe_failed:{last_exc}")

    async def submit(self, cmd: ActionCommand) -> SubmitReceipt:
        ws = await self._ensure_connected()
        loop = asyncio.get_running_loop()
        req_id = f"sub-{uuid.uuid4().hex[:12]}"
        fut_req: asyncio.Future[Dict[str, Any]] = loop.create_future()
        fut_ack: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self._pending_requests[req_id] = fut_req
        self._pending_acks[cmd.action_id] = fut_ack
        envelope = {
            "type": "submit_action",
            "request_id": req_id,
            "action_id": cmd.action_id,
            "idempotency_key": cmd.idempotency_key or cmd.action_id,
            "payload": cmd.to_dict(),
        }
        try:
            await ws.send(json.dumps(envelope))
            done, _ = await asyncio.wait(
                {fut_req, fut_ack},
                timeout=self.request_timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise TimeoutError("ws_submit_timeout")
            data = next(iter(done)).result()
        except websockets.exceptions.ConnectionClosed as exc:
            self.connected = False
            self._ws = None
            raise ConnectionResetError(str(exc)) from exc
        finally:
            self._pending_requests.pop(req_id, None)
            self._pending_acks.pop(cmd.action_id, None)

        if data.get("status_code") == 429 or data.get("reason_code") == "rate_limited":
            raise RateLimitError(str(data.get("reason_code", "ws_429_rate_limit")))
        state = data.get("state", data.get("ack_status"))
        if not state and data.get("type") == "error":
            code = int(data.get("status_code", 400))
            reason = str(data.get("reason_code", data.get("reason", f"ws_{code}")))
            if code == 409:
                state = AckStatus.REJECTED_STALE.value if "stale" in reason.lower() else AckStatus.REJECTED_CONFLICT.value
            else:
                state = AckStatus.REJECTED_INVALID.value
        return SubmitReceipt(
            match_id=str(data.get("match_id", cmd.match_id)),
            action_id=str(data.get("action_id", cmd.action_id)),
            state=str(state or AckStatus.ACCEPTED.value),
            reason_code=data.get("reason_code", data.get("reason")),
            server_revision=data.get("server_revision"),
            server_world_tick=data.get("server_world_tick"),
            ack_ts_ms=int(data.get("ack_ts_ms", cmd.created_at_world_ms)),
            applied_delta=data.get("applied_delta"),
            retryable=bool(data.get("retryable", False)),
        )

    async def lookup_action(self, action_id: str) -> Optional[Dict[str, Any]]:
        if not self.supports_action_lookup:
            return None
        if action_id in self.ack_by_action_id and self._ws is None:
            return self.ack_by_action_id[action_id]
        ws = await self._ensure_connected()
        loop = asyncio.get_running_loop()
        req_id = f"lkp-{uuid.uuid4().hex[:12]}"
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        self._pending_requests[req_id] = fut
        try:
            await ws.send(json.dumps({"type": "lookup_action", "request_id": req_id, "action_id": action_id}))
            res = await asyncio.wait_for(fut, timeout=self.request_timeout_s)
        finally:
            self._pending_requests.pop(req_id, None)

        if res.get("found") is False or res.get("status_code") == 404:
            return None
        if isinstance(res.get("payload"), dict):
            return dict(res["payload"])
        if res.get("found") is True and "action" in res and isinstance(res["action"], dict):
            return dict(res["action"])
        if res.get("action_id") or res.get("server_revision") is not None or res.get("state"):
            return dict(res)
        return None

    async def close(self) -> None:
        self._closed = True
        self.connected = False
        task = self._reader_task
        self._reader_task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        ws = self._ws
        self._ws = None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
        self._fail_pending(ConnectionResetError("transport_closed"))

    async def __aenter__(self) -> "AsyncWebSocketTransport":
        await self.connect()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()
