"""Agent connection hub: single Android agent socket, status cache, RPC, UI fan-out.

Responsibilities
----------------
* Validate ``/ws/agent`` authentication (``?token=`` or ``Authorization: Bearer``).
* Track the latest ``hello`` / ``status`` snapshot (battery, charging, SHA-1, slots).
* Answer heartbeat ``ping`` with ``pong``.
* Correlate server → agent commands with ``response`` frames via UUID ``id``.
* Handle ``sms_received`` (dedupe + persist + broadcast + notify).
* Fan out events to every open ``/ws/ui`` browser tab.

Reliability invariants
----------------------
* A reconnecting agent is bound **before** the old socket is closed, so the
  browser never sees a spurious "offline" flash (``CLOSE_REPLACED``).
* UI fan-out can never stall the agent receive loop: every browser send is
  bounded by :data:`UI_SEND_TIMEOUT` and browsers waiting on a blocked event
  loop are dropped after :data:`UI_STALL_LIMIT`.
* Silence for longer than :data:`STALE_AFTER_MS` marks the agent ``agent_stale``
  (commands fail fast with an actionable message) and the watchdog closes the
  socket after :data:`HEARTBEAT_TIMEOUT_MS`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Optional

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from . import __version__
from .auth import parse_bearer, safe_equals
from .db import Database, now_ms
from .schemas import CallStatePayload, HelloPayload, SmsReceivedPayload, StatusPayload

log = logging.getLogger("asgw.hub")

# Protocol command vocabulary (PROTOCOL.md → "Server → Agent Commands")
COMMAND_TYPES = {
    "get_status",
    "list_profiles",
    "enable_profile",
    "set_nickname",
    "download_profile",
    "sync_sms",
    "send_sms",
    # Phase 2A keep-alive primitives
    "micro_data_ping",  # cellular HTTPS HEAD, ≤1 KiB
    "dial_hangup",      # short outgoing call, auto hung up after ring_secs
    # Phase 2B call control
    "call_dial",        # place an outgoing call on a given slot
    "call_answer",      # accept the ringing call
    "call_hangup",      # end the active/ringing call
    "get_call_state",   # query the phone's current TelephonyCallback state
    # Wireless ADB & remote APK update
    "get_adb_wifi",     # query wireless ADB status / port / WRITE_SECURE_SETTINGS grant
    "set_wireless_adb", # toggle adb_wifi_enabled and rediscover mDNS port
}

# Commands that may legitimately take longer than the default RPC timeout
# (enable_profile waits up to 25 s for SIM reload + OMAPI reconnection).
# ``dial_hangup`` must outlive the ring itself (clamped at 30 s) plus dial
# setup, hence its own generous RPC deadline.
COMMAND_TIMEOUTS = {
    "enable_profile": 90.0,
    "download_profile": 300.0,
    "micro_data_ping": 45.0,
    "dial_hangup": 60.0,
    # TelecomManager.placeCall() returns as soon as the call is handed to the
    # dialer, so 30 s is plenty even on a cold start.
    "call_dial": 30.0,
}

CLOSE_BAD_TOKEN = 4401
CLOSE_REPLACED = 4001
CLOSE_HEARTBEAT_TIMEOUT = 4002

# When a browser tab leaves ``agent_stale`` go yellow, and when the watchdog
# gives up on a silent agent entirely.
STALE_AFTER_MS = 45_000
HEARTBEAT_TIMEOUT_MS = 60_000

# UI fan-out safety: one browser send may not take longer than this…
UI_SEND_TIMEOUT = 2.0
# …and a browser whose event loop is wedged (missed this many consecutive
# deadline probes) is dropped instead of accumulating coroutines forever.
UI_STALL_LIMIT = 3

WATCHDOG_TICK_SECS = 10.0

# How long the closing handshake of a replaced agent socket may take.
CLOSE_REPLACED_TIMEOUT = 2.0

STALE_AGENT_MESSAGE = "代理心跳超时（手机可能已锁屏休眠），请唤醒手机或检查电池无限制设置"


class AgentOffline(RuntimeError):
    """Raised when a command is requested while no agent is connected."""


class AgentTimeout(RuntimeError):
    """Raised when the agent does not answer a command in time."""


class AgentError(RuntimeError):
    """Raised when the agent answers ``ok: false``."""

    def __init__(self, message: str, code: Optional[str] = None) -> None:
        super().__init__(message)
        self.code = code


class AgentDisconnected(RuntimeError):
    """Raised when the socket drops while a command is in flight."""


class ServerBusy(RuntimeError):
    """Raised when another task holds the shared outbound-send lock.

    asyncio primitives are bound to one event loop; sending from a different
    loop cannot wait on the lock, so it fails fast instead of stalling.
    """


@dataclass
class PendingRequest:
    id: str
    type: str
    payload: dict
    future: asyncio.Future
    created_at: float = field(default_factory=time.time)


@dataclass
class AgentState:
    connected: bool = False
    connection_id: Optional[str] = None
    authenticated: bool = False
    connected_at: Optional[int] = None
    last_seen: Optional[int] = None
    device_id: Optional[str] = None
    model: Optional[str] = None
    market_name: Optional[str] = None
    android_version: Optional[str] = None
    sdk_int: Optional[int] = None
    app_version: Optional[str] = None
    signing_sha1: Optional[str] = None
    battery_pct: Optional[int] = None
    charging: Optional[bool] = None
    slots: list[dict] = field(default_factory=list)
    # True once the agent told us about its slots. Until then a cached
    # snapshot (possibly from another SIM/device) must not be shown.
    slots_known: bool = False
    hello_at: Optional[int] = None
    status_at: Optional[int] = None
    sms_received_count: int = 0
    call_state_count: int = 0
    last_call_state: Optional[dict] = None
    adb_wifi: Optional[dict] = None
    client_host: Optional[str] = None

    def device_info(self) -> dict:
        return {
            "device_id": self.device_id,
            "model": self.model,
            "market_name": self.market_name,
            "android_version": self.android_version,
            "sdk_int": self.sdk_int,
            "app_version": self.app_version,
            "signing_sha1": self.signing_sha1,
        }

    def snapshot(self) -> dict:
        data = asdict(self)
        data["device"] = self.device_info()
        # top-level convenience mirrors (same shape as GET /api/v1/status)
        data["battery_pct"] = self.battery_pct
        data["charging"] = self.charging
        data["signing_sha1"] = self.signing_sha1
        data["slots"] = list(self.slots)
        return data


def _extract_token(websocket: WebSocket) -> Optional[str]:
    token = websocket.query_params.get("token")
    if token:
        return token.strip()
    return parse_bearer(websocket.headers.get("authorization"))


def _msg(msg_type: str, payload: dict | None = None, msg_id: str | None = None) -> str:
    frame: dict[str, Any] = {"type": msg_type, "ts": now_ms(), "payload": payload or {}}
    if msg_id:
        frame["id"] = msg_id
    return json.dumps(frame, ensure_ascii=False)


def _client_host(websocket: WebSocket) -> Optional[str]:
    client = getattr(websocket, "client", None)
    if client is None:
        return None
    return getattr(client, "host", None)


def _resolve_slot_index(slots: Iterable[dict], sub_id: Optional[int]) -> Optional[int]:
    """Map an Android ``sub_id`` to the reported ``slot_index`` (or ``None``)."""
    if sub_id is None:
        return None
    for slot in slots or ():
        try:
            if slot.get("sub_id") is not None and int(slot["sub_id"]) == int(sub_id):
                idx = slot.get("slot_index")
                return int(idx) if idx is not None else None
        except (TypeError, ValueError):
            continue
    return None


class ConnectionHub:
    """Owns every WebSocket: one agent slot + N UI subscribers."""

    def __init__(
        self,
        settings,
        db: Database,
        *,
        on_sms: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_status: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_agent_change: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_call_state: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_slots: Optional[Callable[[list[dict]], Any]] = None,
        clock: Callable[[], int] = now_ms,
        logger: Optional[logging.Logger] = None,
        stale_after_ms: int = STALE_AFTER_MS,
        heartbeat_timeout_ms: int = HEARTBEAT_TIMEOUT_MS,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.log = logger or log
        self.state = AgentState()
        self.stale_after_ms = int(stale_after_ms)
        self.heartbeat_timeout_ms = int(heartbeat_timeout_ms)
        self._agent_ws: Optional[WebSocket] = None
        self._agent_send_lock: Optional[asyncio.Lock] = None
        self._agent_send_loop: Optional[asyncio.AbstractEventLoop] = None
        self._ui_clients: set[WebSocket] = set()
        self._ui_misses: dict[WebSocket, int] = {}
        self._pending: dict[str, PendingRequest] = {}
        self._on_sms = on_sms
        self._on_status = on_status
        self._on_agent_change = on_agent_change
        self._on_call_state = on_call_state
        self._on_slots = on_slots
        self._watchdog: Optional[asyncio.Task] = None
        # Serialises SIM-mutating operations (switch / download / keepalive).
        self.sim_lock = asyncio.Lock()

    # ------------------------------------------------------------- callbacks
    def set_callbacks(
        self,
        *,
        on_sms: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_status: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_agent_change: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_call_state: Optional[Callable[[dict], Awaitable[None]]] = None,
        on_slots: Optional[Callable[[list[dict]], Any]] = None,
    ) -> None:
        self._on_sms = on_sms or self._on_sms
        self._on_status = on_status or self._on_status
        self._on_agent_change = on_agent_change or self._on_agent_change
        self._on_call_state = on_call_state or self._on_call_state
        self._on_slots = on_slots or self._on_slots

    # ------------------------------------------------------------ watchdog
    def start_watchdog(self, interval: float = WATCHDOG_TICK_SECS) -> Optional[asyncio.Task]:
        """Start the heartbeat watchdog (idempotent)."""
        if self._watchdog is not None and not self._watchdog.done():
            return self._watchdog
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - no loop (unit contexts)
            return None
        self._watchdog = loop.create_task(self._watchdog_loop(interval))
        return self._watchdog

    async def stop_watchdog(self) -> None:
        task, self._watchdog = self._watchdog, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(BaseException):
            await task

    async def _watchdog_loop(self, interval: float) -> None:
        self.log.info("agent watchdog started (tick=%ss)", interval)
        try:
            while True:
                await asyncio.sleep(interval)
                try:
                    await self.check_heartbeat()
                except Exception:  # pragma: no cover - never kill the loop
                    self.log.exception("agent watchdog tick failed")
        except asyncio.CancelledError:  # pragma: no cover - shutdown path
            pass
        finally:
            self.log.info("agent watchdog stopped")

    def seconds_since_last_seen(self) -> Optional[float]:
        if self.state.last_seen is None:
            return None
        return max(0.0, (self.clock() - int(self.state.last_seen)) / 1000.0)

    @property
    def agent_stale(self) -> bool:
        """Connected but silent for longer than :data:`STALE_AFTER_MS`."""
        if not self.connected or self.state.last_seen is None:
            return False
        return (self.clock() - int(self.state.last_seen)) > self.stale_after_ms

    async def check_heartbeat(self) -> bool:
        """Close the agent socket if it has been silent past the timeout."""
        if not self.connected or self.state.last_seen is None:
            return False
        silent_ms = self.clock() - int(self.state.last_seen)
        if silent_ms <= self.heartbeat_timeout_ms:
            return False
        ws = self._agent_ws
        self.log.warning(
            "agent heartbeat timeout (silent %.0fs) — closing with %s",
            silent_ms / 1000.0,
            CLOSE_HEARTBEAT_TIMEOUT,
        )
        self.state.connected = False
        pending, self._pending = self._pending, {}
        for req in pending.values():
            if not req.future.done():
                req.future.set_exception(AgentDisconnected("agent heartbeat timeout"))
        if ws is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    ws.close(code=CLOSE_HEARTBEAT_TIMEOUT, reason="heartbeat timeout"), timeout=2.0
                )
        await self._notify_agent_change("heartbeat_timeout")
        return True

    # ------------------------------------------------------------- UI clients
    @property
    def ui_client_count(self) -> int:
        return len(self._ui_clients)

    async def handle_ui(self, websocket: WebSocket) -> None:
        await websocket.accept()
        self._ui_clients.add(websocket)
        self._ui_misses.pop(websocket, None)
        try:
            await asyncio.wait_for(
                websocket.send_text(
                    json.dumps(
                        {"type": "status", "ts": now_ms(), "payload": self.status_snapshot()},
                        ensure_ascii=False,
                    )
                ),
                timeout=UI_SEND_TIMEOUT,
            )
            while True:
                text = await websocket.receive_text()
                try:
                    frame = json.loads(text)
                except ValueError:
                    continue
                if isinstance(frame, dict) and frame.get("type") == "ping":
                    await websocket.send_text(_msg("pong"))
        except Exception:  # client closed / transport error
            pass
        finally:
            self._ui_clients.discard(websocket)
            self._ui_misses.pop(websocket, None)
            with contextlib.suppress(Exception):
                await websocket.close()

    def _drop_ui_client(self, ws: WebSocket) -> None:
        self._ui_clients.discard(ws)
        self._ui_misses.pop(ws, None)

    async def _probe_ui_client(self, ws: WebSocket) -> bool:
        """Report whether a UI client's event loop is still servicing sends.

        A wedged (sleeping / suspended) browser keeps its socket open but stops
        reading, so ``send_text`` inside *its* loop blocks forever. A bounded
        coroutine from *our* loop returns ``None`` when that happens.
        """
        loop = getattr(ws, "loop", None) or getattr(ws, "_loop", None)
        if loop is None or loop.is_closed():
            return True  # no loop handles (TestClient fakes etc.) → cannot probe
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover
            return True
        if loop is running:
            return True
        async def _noop() -> None:
            return None

        try:
            await asyncio.wait_for(asyncio.run_coroutine_threadsafe(_noop(), loop), timeout=UI_SEND_TIMEOUT)
            return True
        except Exception:
            return False

    async def broadcast(self, msg_type: str, payload: dict) -> int:
        """Push an event to every open UI tab. Returns number of clients reached.

        Every send is bounded by :data:`UI_SEND_TIMEOUT`; browsers whose loop is
        unresponsive for :data:`UI_STALL_LIMIT` consecutive broadcasts are
        discarded so a sleeping tab can never wedge the agent receive loop.
        """
        clients = list(self._ui_clients)
        if not clients:
            return 0
        text = _msg(msg_type, payload)
        tasks = [
            asyncio.ensure_future(asyncio.wait_for(ws.send_text(text), timeout=UI_SEND_TIMEOUT))
            for ws in clients
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        sent = 0
        for ws, result in zip(clients, results):
            if not isinstance(result, BaseException):
                sent += 1
                self._ui_misses.pop(ws, None)
                continue
            if isinstance(result, asyncio.CancelledError):  # pragma: no cover
                self._drop_ui_client(ws)
                continue
            # A timeout usually just means the tab is throttled; only a loop
            # that ignores several consecutive deadlines is really dead.
            if await self._probe_ui_client(ws) and isinstance(result, asyncio.TimeoutError):
                misses = self._ui_misses.get(ws, 0) + 1
                if misses < UI_STALL_LIMIT:
                    self._ui_misses[ws] = misses
                    self.log.debug("ui client slow (%s/%s) — kept", misses, UI_STALL_LIMIT)
                    continue
            self.log.info("dropping stalled ui client: %r", result)
            self._drop_ui_client(ws)
        return sent

    def broadcast_soon(self, msg_type: str, payload: dict) -> Optional[asyncio.Task]:
        """Schedule a broadcast without waiting for it (never blocks a loop)."""
        try:
            return asyncio.get_running_loop().create_task(self.broadcast(msg_type, payload))
        except RuntimeError:  # no running loop (unit contexts)
            return None

    # ---------------------------------------------------------- agent socket
    async def handle_agent(self, websocket: WebSocket) -> None:
        token = _extract_token(websocket)
        if not token or not safe_equals(token, self.settings.agent_token):
            self.log.warning("agent rejected from %s: bad token", _client_host(websocket))
            await websocket.close(code=CLOSE_BAD_TOKEN, reason="invalid agent token")
            return

        connection_id = uuid.uuid4().hex
        old = self._agent_ws
        # Bind the replacement *before* touching the previous socket: the new
        # agent must never wait for (or be confused by) a stalled old one, and
        # UIs must not flash "offline" while the hand-over happens.
        await websocket.accept()
        await self._bind_agent(websocket, connection_id)
        if old is not None and old is not websocket:
            self._fail_pending(AgentDisconnected("代理连接已重建"))
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    old.close(code=CLOSE_REPLACED, reason="replaced"), timeout=CLOSE_REPLACED_TIMEOUT
                )
        try:
            while True:
                raw = await websocket.receive_text()
                await self._on_agent_text(raw, websocket)
        except WebSocketDisconnect as exc:
            self.log.debug("agent socket closed: code=%s", getattr(exc, "code", "?"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # transport errors / agent-side failures
            self.log.warning("agent socket error: %r", exc)
        finally:
            await self._unbind_agent(websocket, connection_id)

    def _fail_pending(self, exc: Exception) -> None:
        pending, self._pending = self._pending, {}
        for req in pending.values():
            if not req.future.done():
                req.future.set_exception(exc)

    async def _bind_agent(self, websocket: WebSocket, connection_id: str) -> None:
        self._agent_ws = websocket
        # fresh lock each connection so the socket's loop always owns the sender
        self._agent_send_lock = asyncio.Lock()
        self._agent_send_loop = asyncio.get_running_loop()
        self.state.connected = True
        self.state.connection_id = connection_id
        self.state.authenticated = True
        self.state.connected_at = self.clock()
        self.state.last_seen = self.clock()
        self.state.client_host = _client_host(websocket)
        self.log.info("agent connected (conn=%s from %s)", connection_id, self.state.client_host)
        await self._notify_agent_change("connected")

    async def _unbind_agent(self, websocket: WebSocket, connection_id: str) -> None:
        if self._agent_ws is not websocket:
            return  # a newer socket replaced this one; keep its state intact
        self._agent_ws = None
        was_connected = self.state.connected
        self.state.connected = False
        self.state.connection_id = None
        self._fail_pending(AgentDisconnected("agent disconnected"))
        with contextlib.suppress(Exception):
            await websocket.close()
        self.log.info("agent disconnected (conn=%s)", connection_id)
        if was_connected:
            await self._notify_agent_change("disconnected")

    async def _notify_agent_change(self, event: str) -> None:
        if self._on_agent_change is not None:
            try:
                await self._on_agent_change({"event": event, "snapshot": self.state.snapshot()})
            except Exception:  # never let a callback kill the socket loop
                self.log.exception("on_agent_change callback failed")
        else:
            self.broadcast_soon("agent", {"event": event, "snapshot": self.state.snapshot()})
        self.broadcast_soon("status", self.status_snapshot())

    # ---------------------------------------------------------- frame router
    async def _on_agent_text(self, raw: str, websocket: WebSocket) -> None:
        try:
            frame = json.loads(raw)
        except ValueError:
            self.log.warning("agent sent non-JSON frame (ignored)")
            return
        if not isinstance(frame, dict):
            return
        msg_type = frame.get("type")
        payload = frame.get("payload") or {}
        if not isinstance(payload, dict):
            payload = {}
        self.state.last_seen = self.clock()

        if msg_type == "ping":
            await self._send_to_agent(_msg("pong"))
            return
        if msg_type == "pong":
            return
        if msg_type == "hello":
            await self._handle_hello(payload)
            return
        if msg_type == "status":
            await self._handle_status(payload)
            return
        if msg_type == "sms_received":
            await self._handle_sms(payload)
            return
        if msg_type == "call_state":
            await self._handle_call_state(payload)
            return
        if msg_type == "response":
            await self._handle_response(frame)
            return
        self.log.info("agent sent unknown message type %r (ignored)", msg_type)

    async def _handle_hello(self, payload: dict) -> None:
        try:
            hello = HelloPayload.model_validate(payload)
        except Exception as exc:
            self.log.warning("invalid hello payload: %s", exc)
            return
        self.state.device_id = hello.device_id
        self.state.model = hello.model
        self.state.market_name = hello.market_name
        self.state.android_version = hello.android_version
        self.state.sdk_int = hello.sdk_int
        self.state.app_version = hello.app_version
        if hello.signing_sha1:
            self.state.signing_sha1 = hello.signing_sha1
        if hello.battery_pct is not None:
            self.state.battery_pct = hello.battery_pct
        if hello.charging is not None:
            self.state.charging = hello.charging
        self.state.slots = [s.model_dump() for s in hello.slots]
        self.state.slots_known = True
        if "adb_wifi" in payload and isinstance(payload.get("adb_wifi"), dict):
            self.state.adb_wifi = dict(payload["adb_wifi"])
        self.state.hello_at = self.clock()
        self.state.status_at = self.state.hello_at
        await self._persist_slots(self.state.slots)
        self._notify_slots()
        self.log.info(
            "hello from %s %s (android %s, sdk %s, app %s)",
            hello.market_name or hello.model,
            hello.device_id,
            hello.android_version,
            hello.sdk_int,
            hello.app_version,
        )
        await self._emit_status()

    async def apply_status(self, payload: dict) -> None:
        """Public entry point to mirror an agent status reply into hub state."""
        await self._handle_status(payload)

    async def _handle_status(self, payload: dict) -> None:
        try:
            status = StatusPayload.model_validate(payload)
        except Exception as exc:
            self.log.warning("invalid status payload: %s", exc)
            return
        if status.battery_pct is not None:
            self.state.battery_pct = status.battery_pct
        if status.charging is not None:
            self.state.charging = status.charging
        if "slots" in payload and isinstance(payload.get("slots"), list):
            self.state.slots = [s.model_dump() for s in status.slots]
            self.state.slots_known = True
            await self._persist_slots(self.state.slots)
            self._notify_slots()
        if status.signing_sha1:
            self.state.signing_sha1 = status.signing_sha1
        if "adb_wifi" in payload and isinstance(payload.get("adb_wifi"), dict):
            self.state.adb_wifi = dict(payload["adb_wifi"])
        self.state.status_at = self.clock()
        await self._emit_status()

    def _notify_slots(self) -> None:
        """Hand the fresh slot list to the Phase 3 egress auto-sync hook.

        The hook is *synchronous and non-blocking* (it schedules its own task):
        a side-router HTTP call must never sit in the agent receive loop, which
        also carries the 20 s heartbeat and every command reply.
        """
        if self._on_slots is None:
            return
        try:
            self._on_slots(list(self.state.slots))
        except Exception:
            self.log.exception("on_slots callback failed")

    async def _persist_slots(self, slots: Iterable[dict]) -> None:
        try:
            await self.db.snapshot_slots(list(slots))
        except Exception:
            self.log.exception("failed to persist slot snapshot")

    async def _emit_status(self) -> None:
        payload = self.status_snapshot()
        if self._on_status is not None:
            # The callback may fan out to browsers / DB; hand it to a task so
            # the agent receive loop never waits on slow UI clients.
            try:
                coro = self._on_status(payload)
                loop = asyncio.get_running_loop()
                loop.create_task(self._run_callback(coro))
                return
            except Exception:
                self.log.exception("on_status callback failed")
        self.broadcast_soon("status", payload)

    async def _run_callback(self, coro) -> None:
        try:
            await coro
        except Exception:  # pragma: no cover - defensive
            self.log.exception("status callback failed")

    async def _handle_sms(self, payload: dict) -> None:
        try:
            sms = SmsReceivedPayload.model_validate(payload)
        except Exception as exc:
            self.log.warning("invalid sms_received payload: %s", exc)
            return
        self.state.sms_received_count += 1
        record = sms.model_dump()
        record["ts"] = int(record.get("received_at") or self.clock())
        record["source"] = "agent"
        record["direction"] = "in"
        # Android reports sub_id; the slot mapping lives in hello/status. Resolve
        # it when possible instead of silently assuming SIM1.
        if record.get("slot_index") is None and record.get("sub_id") is not None:
            resolved = _resolve_slot_index(self.state.slots, record.get("sub_id"))
            if resolved is not None:
                record["slot_index"] = resolved
        if self._on_sms is not None:
            try:
                await self._on_sms(record)
                return
            except Exception:
                self.log.exception("on_sms callback failed")
        self.broadcast_soon("sms_received", record)

    async def _handle_call_state(self, payload: dict) -> None:
        """Bridge an agent ``call_state`` event to the call service.

        The callback is deliberately *not* awaited: persisting a call row and
        (on ``ringing``) pushing Telegram / Bark / webhook alerts can take
        seconds, and the agent receive loop must stay free to answer the
        heartbeat and the next command. Both the fan-out broadcast and the
        callback therefore run in their own task.
        """
        try:
            call = CallStatePayload.model_validate(payload)
        except Exception as exc:
            self.log.warning("invalid call_state payload: %s", exc)
            return
        record = call.model_dump()
        # PROTOCOL.md omits started_at in some states; fall back to arrival time
        # so the call row always has a monotonic start.
        record["ts"] = self.clock()
        if not record.get("started_at"):
            record["started_at"] = record["ts"]
        if record.get("slot_index") is None and record.get("sub_id") is not None:
            resolved = _resolve_slot_index(self.state.slots, record.get("sub_id"))
            if resolved is not None:
                record["slot_index"] = resolved
        self.state.call_state_count += 1
        self.state.last_call_state = record
        self.broadcast_soon("call_state", record)
        if self._on_call_state is None:
            return
        try:
            coro = self._on_call_state(record)
            asyncio.get_running_loop().create_task(self._run_call_callback(coro))
        except Exception:  # pragma: no cover - defensive
            self.log.exception("on_call_state callback failed")

    async def _run_call_callback(self, coro) -> None:
        try:
            await coro
        except Exception:  # pragma: no cover - defensive
            self.log.exception("call_state callback failed")

    async def _handle_response(self, frame: dict) -> None:
        req_id = frame.get("id")
        if not isinstance(req_id, str):
            self.log.warning("response without id (ignored)")
            return
        req = self._pending.pop(req_id, None)
        if req is None:
            self.log.info("response for unknown/expired request %s (ignored)", req_id)
            return
        payload = frame.get("payload") or {}
        if not isinstance(payload, dict):
            payload = {}
        if req.future.done():
            return
        if payload.get("ok", False):
            req.future.set_result(payload.get("data") or {})
        else:
            req.future.set_exception(
                AgentError(str(payload.get("error") or "agent reported an error"), payload.get("code"))
            )

    # ------------------------------------------------------------------- RPC
    async def _send_to_agent(self, text: str, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        ws = self._agent_ws
        if ws is None:
            raise AgentOffline("agent offline")
        loop = loop or asyncio.get_running_loop()
        if self._agent_send_loop is not None and self._agent_send_loop is not loop:
            raise ServerBusy("agent socket is owned by another event loop")
        if self._agent_send_lock is None:
            self._agent_send_lock = asyncio.Lock()
            self._agent_send_loop = loop
        async with self._agent_send_lock:
            await ws.send_text(text)

    def _rpc_timeout(self, cmd_type: str, timeout: Optional[float]) -> float:
        if timeout is not None:
            return float(timeout)
        return COMMAND_TIMEOUTS.get(cmd_type, float(self.settings.default_rpc_timeout))

    async def send_command(
        self,
        cmd_type: str,
        payload: dict | None = None,
        timeout: Optional[float] = None,
    ) -> dict:
        """Send a command and wait for its correlated ``response``.

        Returns the response ``payload.data`` dict on success. Raises
        :class:`AgentOffline`, :class:`AgentTimeout`, :class:`AgentError` (with
        ``.code``) or :class:`AgentDisconnected`.
        """
        if self._agent_ws is None or not self.state.connected:
            raise AgentOffline("Android 代理未连接")
        if self.agent_stale:
            # talking to a sleeping phone only produces a 45 s timeout — fail fast
            raise AgentOffline(STALE_AGENT_MESSAGE)
        req_id = str(uuid.uuid4())
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        req = PendingRequest(id=req_id, type=cmd_type, payload=payload or {}, future=fut)
        self._pending[req_id] = req
        effective_timeout = self._rpc_timeout(cmd_type, timeout)
        loop = asyncio.get_running_loop()
        try:
            await self._send_to_agent(_msg(cmd_type, req.payload, req_id), loop=loop)
            return await asyncio.wait_for(fut, timeout=effective_timeout)
        except asyncio.TimeoutError:
            raise AgentTimeout(f"agent did not answer {cmd_type} within {effective_timeout:g}s") from None
        finally:
            self._pending.pop(req_id, None)

    # ---------------------------------------------------------------- status
    @property
    def connected(self) -> bool:
        return self.state.connected and self._agent_ws is not None

    def status_snapshot(self) -> dict:
        data = self.state.snapshot()
        stale = self.agent_stale
        data["agent_online"] = self.connected
        data["agent_stale"] = stale
        data["last_seen_age_ms"] = (
            None if self.state.last_seen is None else max(0, self.clock() - int(self.state.last_seen))
        )
        data["pending_commands"] = len(self._pending)
        data["ui_clients"] = len(self._ui_clients)
        data["sim_busy"] = self.sim_lock.locked()
        data["server_version"] = __version__
        return data

    async def close(self) -> None:
        """Shut down: close agent + UI sockets, fail pending requests."""
        await self.stop_watchdog()
        self._fail_pending(AgentDisconnected("server shutting down"))
        ws, self._agent_ws = self._agent_ws, None
        self.state.connected = False
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        for ui in list(self._ui_clients):
            with contextlib.suppress(Exception):
                await ui.close()
        self._ui_clients.clear()
        self._ui_misses.clear()


__all__ = [
    "AgentDisconnected",
    "AgentError",
    "AgentOffline",
    "AgentState",
    "AgentTimeout",
    "CLOSE_BAD_TOKEN",
    "CLOSE_HEARTBEAT_TIMEOUT",
    "CLOSE_REPLACED",
    "COMMAND_TIMEOUTS",
    "COMMAND_TYPES",
    "ConnectionHub",
    "HEARTBEAT_TIMEOUT_MS",
    "ServerBusy",
    "STALE_AFTER_MS",
    "STALE_AGENT_MESSAGE",
]
