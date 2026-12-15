"""FastAPI application factory for android-sim-gateway.

Route map
---------
Public:   GET  /                     (WebUI)
          GET  /static/*             (single-file frontend assets)
          GET  /api/v1/health        (basic health, unauthenticated)
          POST /api/v1/auth/login    (password → session cookie)
Agent:    WS   /ws/agent?token=…     (PROTOCOL.md v1)
Authed:   /api/v1/**                 (session cookie, X-Admin-Token or Bearer)
Live:     WS   /ws/ui                (status / sms_received / call_state / audit push)
Phase 2B: /api/v1/calls/*             (voice call control, WebRTC & audio bridge)
Phase 3:  /api/v1/egress/*            (single-phone VoWiFi gateway: PassWall SOCKS5 pool,
                                       per-SIM rules, sing-box config, PassWall export)
"""

from __future__ import annotations

import asyncio
import ipaddress
import contextlib
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError

from . import __version__
from .audio_bridge import AudioBridgeError
from .auth import COOKIE_NAME, AuthManager, Principal, sign_cookie, verify_cookie_signature
from .calls import CallService
from .config import Settings, load_settings
from .db import Database, now_ms
from .egress import EgressService, presets, slot_domain
from .keepalive import KeepaliveBusy, KeepaliveService, is_sim_task, public_task
from .live import LiveService
from .notifications import KINDS, NotificationError, Notifier, public_channel
from .schemas import (
    AgentAdbRequest,
    CallConfigRequest,
    CallDialRequest,
    CallDtmfRequest,
    CallOfferRequest,
    EgressConfigRequest,
    EgressProxyCreate,
    EgressProxyUpdate,
    EgressRuleCreate,
    EgressRuleUpdate,
    EsimDownloadRequest,
    EsimEnableRequest,
    EsimNicknameRequest,
    KeepaliveCreate,
    KeepaliveUpdate,
    LoginRequest,
    NotificationCreate,
    NotificationUpdate,
    SmsSendRequest,
    SmsSyncRequest,
)
from .ws_hub import (
    CLOSE_BAD_TOKEN,
    COMMAND_TYPES,
    STALE_AGENT_MESSAGE,
    AgentDisconnected,
    AgentError,
    AgentOffline,
    AgentTimeout,
    ConnectionHub,
)

log = logging.getLogger("asgw")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
STARTED_AT = time.time()


# --------------------------------------------------------------------- helpers
SIM_BUSY_BODY = {
    "ok": False,
    "code": "SIM_BUSY",
    "error": "另一个切卡或保号操作正在进行，请稍候",
}

# Agent-reported error codes (PROTOCOL.md) → what the user actually sees.
AGENT_ERROR_MESSAGES = {
    "OMAPI_DENIED": "estkme 授权被拒绝：App 签名 SHA-1 未加入 ARA 规则，或授权已过期",
    "OMAPI_UNAVAILABLE": "此卡槽的 OMAPI 不可用（未插入 eSIM 或未授权），无法切换 eSIM",
    "NO_SIM": "未检测到 SIM 卡，请检查卡槽是否插好",
    "PROFILE_NOT_FOUND": "在手机上未找到该 eSIM 配置，请刷新后重试",
    "ENABLE_FAILED": "eSIM 切换失败：手机侧启用配置时出错，请稍后重试",
    "SMS_DENIED": "短信权限被拒绝：请在手机上授予 Agent 短信权限",
    # Phase 2A / 2B call control
    "CALL_DENIED": "拨号/接听/挂断权限被拒绝：请在手机上授予 Agent 电话与接听权限",
    "DIAL_FAILED": "拨号失败：手机拒绝发起通话，请检查号码与默认拨号卡",
    "EMERGENCY_BLOCKED": "出于安全限制，禁止通过网关拨打紧急呼救号码",
    "CALL_FAILED": "通话操作失败，请检查手机通话状态",
    "DATA_DENIED": "移动数据不可用：请开启移动数据（漫游卡需同时开启数据漫游）",
    "NETWORK_UNAVAILABLE": "蜂窝网络不可用：手机当前没有可用的移动数据网络",
    "PING_FAILED": "微流量探测失败：请求未能通过蜂窝网络完成",
    "SIM_BUSY": "手机端 SIM 正忙（另一个切卡操作进行中），请稍候重试",
    "SERVER_BUSY": "服务端正忙，请稍候重试",
    "NOT_READY": "手机 Agent 尚未就绪，请稍候重试",
    "UNSUPPORTED": "手机端不支持该操作（需要 OMAPI / eUICC 支持）",
    "UNKNOWN_COMMAND": "手机端 Agent 版本较旧，不支持该指令",
    "DOWNLOAD_FAILED": "eSIM 下载失败：请检查激活码、网络与 SM-DP+ 地址",
}

AGENT_HTTP_STATUS = {
    "AGENT_OFFLINE": 503,
    "AGENT_STALE": 503,
    "AGENT_DISCONNECTED": 503,
    "AGENT_TIMEOUT": 504,
    "SIM_BUSY": 409,
}


def sim_busy_error() -> HTTPException:
    return HTTPException(status_code=409, detail=dict(SIM_BUSY_BODY))


def _agent_error_to_http(exc: Exception, action: str) -> HTTPException:
    """Map hub / agent failures onto HTTP responses with readable Chinese text."""
    if isinstance(exc, AgentOffline):
        message = str(exc) or "Android 代理未连接"
        if message == STALE_AGENT_MESSAGE or "心跳" in message:
            return HTTPException(
                status_code=503, detail={"ok": False, "error": STALE_AGENT_MESSAGE, "code": "AGENT_STALE"}
            )
        return HTTPException(status_code=503, detail={"ok": False, "error": "Android 代理未连接", "code": "AGENT_OFFLINE"})
    if isinstance(exc, AgentTimeout):
        message = f"手机响应超时（{action}）：可能已锁屏休眠或网络不稳，请唤醒手机后重试"
        return HTTPException(
            status_code=504,
            detail={"ok": False, "error": message, "code": "AGENT_TIMEOUT", "detail": str(exc)},
        )
    if isinstance(exc, AgentDisconnected):
        return HTTPException(
            status_code=503,
            detail={"ok": False, "error": "代理连接已断开，正在等待手机重连", "code": "AGENT_DISCONNECTED"},
        )
    if isinstance(exc, AgentError):
        code = exc.code or "AGENT_ERROR"
        friendly = AGENT_ERROR_MESSAGES.get(code)
        raw = str(exc) or f"{action} 失败"
        if friendly:
            message = f"{friendly}（{raw}）" if raw and raw != friendly else friendly
        else:
            message = raw
        return HTTPException(
            status_code=AGENT_HTTP_STATUS.get(code, 502),
            detail={"ok": False, "error": message, "code": code, "detail": raw},
        )
    log.exception("unexpected agent error during %s", action)
    return HTTPException(
        status_code=500, detail={"ok": False, "error": f"服务端内部错误：{type(exc).__name__}: {exc}"}
    )


def mask_secret(secret: Optional[str], visible: int = 4) -> str:
    if not secret:
        return ""
    if len(secret) <= visible:
        return "•" * len(secret)
    return secret[:visible] + "•" * max(4, len(secret) - visible)


def mask_iccid(iccid: Optional[str]) -> str:
    if not iccid:
        return ""
    if len(iccid) <= 8:
        return iccid[:2] + "•" * max(0, len(iccid) - 4) + iccid[-2:]
    return f"{iccid[:6]}••••••{iccid[-4:]}"


_FIELD_LABELS = {
    "password": "密码",
    "username": "用户名",
    "slot_index": "卡槽",
    "se_index": "安全元件 SE",
    "iccid": "ICCID",
    "nickname": "备注名",
    "activation_code": "激活码",
    "confirmation_code": "确认码",
    "to": "收件人",
    "body": "短信内容",
    "limit": "数量上限",
    "since_ts": "起始时间",
    "before_ts": "截止时间",
    "before_id": "截止消息 ID",
    "full": "全量回补",
    "name": "名称",
    "kind": "渠道类型",
    "config": "配置",
    "interval_days": "间隔（天）",
    "interval_hours": "间隔（小时）",
    "message": "短信内容",
    "enabled": "是否启用",
    "rediscover": "重新探测端口",
    "ttl_seconds": "窗口时长（秒）",
    "digit": "DTMF 按键",
    "sdp": "WebRTC SDP",
    "audio_backend": "音频后端",
    "input_device": "输入设备",
    "output_device": "输出设备",
}


def _validation_message(exc: ValidationError | RequestValidationError) -> str:
    """Turn pydantic errors into one readable Chinese sentence."""
    parts: list[str] = []
    for err in exc.errors()[:5]:
        loc = [str(x) for x in err.get("loc", ()) if x not in ("body", "query", "path")]
        field = loc[-1] if loc else ""
        label = _FIELD_LABELS.get(field, field or "参数")
        msg = str(err.get("msg") or "无效")
        msg = {
            "Field required": "不能为空",
            "value is not a valid integer": "必须是整数",
            "value is not a valid boolean": "必须是布尔值",
            "value is not a valid string": "必须是文本",
            "Input should be a valid integer": "必须是整数",
            "Input should be a valid string": "必须是文本",
            "Input should be a valid boolean": "必须是布尔值",
        }.get(msg, msg)
        if msg.startswith("String should have at most "):
            msg = f"长度不能超过 {msg.split(' at most ')[1].split(' ')[0]} 个字符"
        elif msg.startswith("String should have at least "):
            msg = f"长度不能少于 {msg.split(' at least ')[1].split(' ')[0]} 个字符"
        elif msg.startswith("Input should be greater than or equal to "):
            msg = f"不能小于 {msg.rsplit(' ', 1)[-1]}"
        elif msg.startswith("Input should be less than or equal to "):
            msg = f"不能大于 {msg.rsplit(' ', 1)[-1]}"
        elif msg.startswith("Value error, "):
            msg = msg[len("Value error, "):]
        parts.append(f"{label}：{msg}")
    return "请求参数有误 — " + "；".join(parts) if parts else "请求参数有误"


def _escape_like(value: str) -> str:
    """Escape LIKE metacharacters so a search for "100%" matches literally."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _slot_entries(hub: ConnectionHub, db: Database) -> list[dict]:
    """Slot list for the UI.

    Live agent state wins as soon as the agent told us anything — even an empty
    list means "the phone reports no SIMs". Only a hub that never heard from an
    agent may fall back to the persisted snapshot (otherwise a stale snapshot
    resurrects "ghost" SIM cards after a SIM removal / factory reset).
    """
    if hub.state.slots_known:
        return list(hub.state.slots)
    return db.cached_slots()


DEFAULT_ADB_GRANT_COMMAND = (
    "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS"
)
ADB_WINDOW_TTL_SECS = 300
ADB_PORT_POLL_TIMEOUT_SECS = 15.0
ADB_PORT_POLL_INTERVAL_SECS = 1.0
_apk_sha256_cache: dict[tuple[str, int, int], str] = {}


def _compute_sha256_sync(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(262_144)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


async def _apk_metadata(settings: Settings) -> dict:
    """Resolve the configured agent APK path and compute cached file metadata."""
    apk_path = settings.agent_apk
    if apk_path is None or not apk_path.is_file():
        return {
            "apk_path": None,
            "apk_filename": apk_path.name if apk_path else "app-release.apk",
            "apk_available": False,
            "apk_size": None,
            "apk_sha256": None,
            "apk_mtime": None,
        }
    st = apk_path.stat()
    key = (str(apk_path), int(st.st_size), int(st.st_mtime_ns))
    digest = _apk_sha256_cache.get(key)
    if digest is None:
        digest = await asyncio.to_thread(_compute_sha256_sync, apk_path)
        if len(_apk_sha256_cache) > 16:
            _apk_sha256_cache.clear()
        _apk_sha256_cache[key] = digest
    return {
        "apk_path": apk_path,
        "apk_filename": apk_path.name,
        "apk_available": True,
        "apk_size": int(st.st_size),
        "apk_sha256": digest,
        "apk_mtime": int(st.st_mtime * 1000),
    }


def _resolve_adb_binary(settings: Settings) -> Optional[str]:
    if not settings.adb_path:
        return None
    return shutil.which(settings.adb_path)


def _is_unknown_command(exc: Exception) -> bool:
    if not isinstance(exc, AgentError):
        return False
    code = (exc.code or "").strip().upper()
    if code in ("UNKNOWN_COMMAND", "UNSUPPORTED"):
        return True
    msg = str(exc).lower()
    return "unknown command" in msg or "unknown_command" in msg


def _decode_output(raw: object) -> str:
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw).decode("utf-8", errors="replace").strip()[-4000:]
    return str(raw).strip()[-4000:]


async def _run_adb_step(argv: list[str], timeout: float) -> tuple[dict, bool]:
    """Run one ``adb`` invocation with an argv list (no shell) and bounded timeout."""
    cmd_str = shlex.join(argv)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        raw_out, raw_err = await asyncio.wait_for(proc.communicate(), timeout=max(0.1, float(timeout)))
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.communicate()
        return (
            {
                "cmd": cmd_str,
                "exit_code": -1,
                "stdout": "",
                "stderr": f"命令执行超时（超过 {max(1, int(round(timeout)))} 秒）",
            },
            True,
        )
    return (
        {
            "cmd": cmd_str,
            "exit_code": int(proc.returncode if proc.returncode is not None else -1),
            "stdout": _decode_output(raw_out),
            "stderr": _decode_output(raw_err),
        },
        False,
    )


ADB_GRANT_COMMAND_RE = re.compile(
    r"^adb shell pm grant ([A-Za-z0-9_.]+) android\.permission\.WRITE_SECURE_SETTINGS$"
)
_ADB_UPDATE_LOCK = asyncio.Lock()


def _sanitize_adb_host(raw) -> Optional[str]:
    """Accept only a literal IPv4/IPv6 address announced by the agent.

    The host ends up in an argv list and in a copy-pasteable shell command, so
    hostname/option injection (`-x`, `127.0.0.1`, ``;`` …) must never pass.
    """
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 64:
        return None
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if addr.is_loopback or addr.is_unspecified or addr.is_multicast:
        return None
    return str(addr)


def _adb_target(ip: Optional[str], port: Optional[int]) -> Optional[str]:
    if not ip or port is None:
        return None
    host = f"[{ip}]" if ":" in ip else ip
    return f"{host}:{port}"


def _is_valid_grant_command(cmd: str) -> bool:
    return bool(cmd) and bool(ADB_GRANT_COMMAND_RE.match(cmd.strip()))


def _build_adb_response(
    data: dict,
    meta: dict,
    settings: Settings,
    *,
    supported: bool,
    hint: Optional[str] = None,
    message: Optional[str] = None,
) -> dict:
    """Build the unified response shape for ``GET/POST /api/v1/agent/adb``."""
    base_meta = {
        "apk_available": meta["apk_available"],
        "apk_size": meta["apk_size"],
        "apk_sha256": meta["apk_sha256"],
        "apk_mtime": meta["apk_mtime"],
        "adb_binary": _resolve_adb_binary(settings),
        "update_enabled": bool(settings.allow_adb_update),
    }
    install_cmd = f"adb install -r {meta['apk_filename']}"
    if not supported:
        unsupported_msg = message or "当前手机端 Agent 版本较旧，不支持无线调试状态查询与远程开关，请先下载最新 APK 安装升级。"
        return {
            "ok": True,
            "supported": False,
            "granted": False,
            "enabled": False,
            "ip": None,
            "port": None,
            "ssid": None,
            "updated_at": None,
            "window_remaining_secs": 0,
            "reason": unsupported_msg,
            "message": unsupported_msg,
            "hint": unsupported_msg,
            "grant_command": DEFAULT_ADB_GRANT_COMMAND,
            "commands": {
                "connect": None,
                "install": install_cmd,
                "grant": DEFAULT_ADB_GRANT_COMMAND,
            },
            **base_meta,
        }

    granted = bool(data.get("granted", False))
    enabled = bool(data.get("enabled", False))
    raw_ip = data.get("ip")
    ip = _sanitize_adb_host(raw_ip)
    raw_port = data.get("port")
    port: Optional[int] = None
    if raw_port is not None and not isinstance(raw_port, bool):
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            port = None
    if port is not None and not (1 <= port <= 65535):
        port = None
    raw_remaining = data.get("window_remaining_secs")
    window_remaining_secs = 0
    if raw_remaining is not None and not isinstance(raw_remaining, bool):
        try:
            window_remaining_secs = max(0, int(raw_remaining))
        except (TypeError, ValueError):
            window_remaining_secs = 0
    agent_grant = str(data.get("grant_command") or "")
    grant_cmd = agent_grant if _is_valid_grant_command(agent_grant) else DEFAULT_ADB_GRANT_COMMAND
    connect_cmd = f"adb connect {_adb_target(ip, port)}" if ip and port is not None else None
    computed_hint = hint
    if not granted and not computed_hint:
        computed_hint = f"手机尚未授予 WRITE_SECURE_SETTINGS 权限，请通过 USB 连接电脑执行一次：{grant_cmd}"

    return {
        "ok": True,
        "supported": True,
        **data,
        "granted": granted,
        "enabled": enabled,
        "ip": ip,
        "port": port,
        "ssid": data.get("ssid"),
        "updated_at": data.get("updated_at"),
        "window_remaining_secs": window_remaining_secs,
        "reason": data.get("reason"),
        "grant_command": grant_cmd,
        "hint": computed_hint,
        "commands": {
            "connect": connect_cmd,
            "install": install_cmd,
            "grant": grant_cmd,
        },
        **base_meta,
    }


# ------------------------------------------------------------------ app build
def create_app(
    settings: Optional[Settings] = None,
    *,
    data_dir: Optional[str] = None,
    db_path: Optional[str] = None,
    admin_password: Optional[str] = None,
    agent_token: Optional[str] = None,
    enable_scheduler: Optional[bool] = None,
    testing: bool = False,
    egress_dns_resolver=None,
    egress_ike_prober=None,
    egress_socks_prober=None,
) -> FastAPI:
    settings = settings or load_settings(
        data_dir=data_dir,
        db_path=db_path,
        admin_password=admin_password,
        agent_token=agent_token,
        enable_scheduler=enable_scheduler,
        testing=testing,
    )

    db = Database(settings.db_path)
    db.connect()
    # Session rows store epoch *seconds*; purge the expired ones on boot.
    with contextlib.suppress(Exception):
        db.expire_sessions()
    # Phase 3 auto-switch tasks (agent slot updates → side-router PUT). Kept on
    # a private set so the event loop keeps a strong reference until they end.
    egress_tasks: set[asyncio.Task] = set()
    auth = AuthManager(db, settings)
    hub = ConnectionHub(settings, db)
    allow_private = (os.environ.get("GATEWAY_ALLOW_PRIVATE_NOTIFY_TARGETS") or "0").strip().lower()
    notifier = Notifier(db, allow_private=allow_private in ("1", "true", "yes", "on"))
    live = LiveService(db, hub, notifier)
    keepalive = KeepaliveService(db, hub, live_service=live, notifier=notifier)
    calls = CallService(db, hub, live, notifier)
    egress = EgressService(
        db,
        hub,
        live,
        slot_provider=lambda: _slot_entries(hub, db),
        # Generated sidecar files (`sing-box.json` + `active.json`) live under
        # DATA_DIR/egress — the same volume the egress sidecar mounts.
        config_dir=Path(settings.data_dir) / "egress",
        # Test hooks: stubs for the SOCKS5 / DNS / UDP probes. The suite must
        # never touch the real network, while production always uses the real
        # RFC 1928 prober in app/egress.py.
        dns_resolver=egress_dns_resolver,
        ike_prober=egress_ike_prober,
        socks_prober=egress_socks_prober,
    )
    # Runs from the agent's ``hello`` / ``status`` handler: a SIM change must
    # re-point the side-router, but the HTTP work may never block the agent
    # receive loop, so the hub gets a fire-and-forget hook.
    def _egress_slots_hook(slots: list[dict]):
        task = asyncio.get_running_loop().create_task(egress.on_slots_updated(list(slots)))
        egress_tasks.add(task)
        task.add_done_callback(egress_tasks.discard)
        return task

    hub.set_callbacks(
        on_sms=live.on_sms,
        on_status=live.on_status,
        on_agent_change=live.on_agent_change,
        on_call_state=calls.on_call_state,
        on_slots=_egress_slots_hook,
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info("android-sim-gateway server %s", __version__)
        log.info("SQLite: %s (journal_mode=%s)", settings.db_path, db.journal_mode())
        if settings.first_boot_credentials or settings.testing:
            log.warning("================ FIRST BOOT CREDENTIALS (store these safely) ================")
            log.warning("WebUI user      : %s", settings.default_username)
            log.warning("WebUI password  : %s", settings.admin_password)
            log.warning("Agent token     : %s", settings.agent_token)
            log.warning("Agent WS URL    : /ws/agent?token=%s", settings.agent_token)
            log.warning("These are persisted in %s (mode 0600); override via env vars.", settings.config_path)
            log.warning("=============================================================================")
        scheduler_task = None
        if settings.enable_scheduler:
            scheduler_task = asyncio.get_running_loop().create_task(
                keepalive.scheduler_loop(settings.keepalive_poll_secs)
            )
        app.state.scheduler_task = scheduler_task
        # Closes silent agent sockets (code 4002) so a locked phone shows up as
        # offline instead of "online but mute".
        watchdog_task = hub.start_watchdog()
        app.state.watchdog_task = watchdog_task
        try:
            yield
        finally:
            await hub.stop_watchdog()
            if scheduler_task is not None:
                scheduler_task.cancel()
                with contextlib.suppress(BaseException):
                    await scheduler_task
            await calls.shutdown()
            await hub.close()
            await live.drain(timeout=2.0)
            db.close()

    app = FastAPI(
        title="Android SIM Gateway",
        version=__version__,
        description="WebUI + REST + WebSocket bridge for the Android SIM agent (PROTOCOL.md v1).",
        lifespan=lifespan,
        docs_url="/api/docs",
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.settings = settings
    app.state.db = db
    app.state.auth = auth
    app.state.hub = hub
    app.state.notifier = notifier
    app.state.live = live
    app.state.keepalive = keepalive
    app.state.calls = calls
    app.state.egress = egress
    app.state.started_at = STARTED_AT
    app.state.config_path = settings.config_path
    app.state.db_path = settings.db_path

    def require_auth(request: Request) -> Principal:
        return auth.authenticate(request)

    def client_actor(request: Request, principal: Principal) -> str:
        return principal.method

    # ------------------------------------------------------------------ ws
    @app.websocket("/ws/agent")
    async def ws_agent(websocket: WebSocket) -> None:
        await hub.handle_agent(websocket)

    @app.websocket("/ws/ui")
    async def ws_ui(websocket: WebSocket) -> None:
        if auth.try_authenticate(websocket) is None:  # type: ignore[arg-type]
            # Accept first: closing a *rejected* handshake yields close code
            # 1006 in the browser, so the UI could never tell "logged out"
            # from "server crashed" and retried forever.
            with contextlib.suppress(Exception):
                await websocket.accept()
            with contextlib.suppress(Exception):
                await websocket.close(code=4401, reason="unauthorized")
            return
        await hub.handle_ui(websocket)

    # -------------------------------------------------------------- public
    @app.get("/api/v1/health")
    async def health() -> dict:
        ok = True
        try:
            ok = db.ping()
        except Exception:
            ok = False
        return {
            "ok": ok,
            "status": "ok" if ok else "degraded",
            "version": __version__,
            "uptime_secs": int(time.time() - app.state.started_at),
            "agent_online": hub.connected,
            "db": {"ok": ok, "journal_mode": db.journal_mode() if ok else None},
        }

    @app.post("/api/v1/auth/login")
    async def login(body: LoginRequest, request: Request, response: Response) -> dict:
        auth.check_throttle(request, settings.default_username)
        if not auth.verify_password(body.password):
            auth.note_failure(request, settings.default_username)
            log.warning("failed WebUI login from %s", request.client.host if request.client else "?")
            raise HTTPException(status_code=401, detail="密码错误")
        auth.note_success(request, settings.default_username)
        token, expires = auth.create_session(settings.default_username)
        cookie = sign_cookie(settings.session_secret, token)
        response.set_cookie(
            COOKIE_NAME,
            cookie,
            max_age=int(settings.session_ttl_secs),
            httponly=True,
            samesite="lax",
            secure=request.url.scheme == "https",
            path="/",
        )
        live.audit("auth", "login", message="WebUI 登录成功", actor="webui")
        return {"ok": True, "username": settings.default_username, "expires_at": expires}

    @app.post("/api/v1/auth/logout")
    async def logout(request: Request, response: Response) -> dict:
        cookie = request.cookies.get(COOKIE_NAME)
        if cookie:
            token = verify_cookie_signature(settings.session_secret, cookie)
            if token:
                auth.revoke_session(token)
        response.delete_cookie(COOKIE_NAME, path="/")
        return {"ok": True}

    @app.get("/api/v1/auth/session")
    async def session_info(request: Request) -> dict:
        principal = auth.try_authenticate(request)
        return {
            "authenticated": principal is not None,
            "username": principal.username if principal else None,
            "method": principal.method if principal else None,
        }

    # ------------------------------------------------------------ authed api
    api = APIRouter(prefix="/api/v1", dependencies=[Depends(require_auth)])

    @api.get("/status")
    async def get_status(request: Request) -> dict:
        settings_obj = settings
        slots = _slot_entries(hub, db)
        cache = {}
        for slot in slots:
            idx = slot.get("slot_index")
            if idx is None:
                continue
            cached = live.cached_profiles(int(idx))
            if cached["ses"]:
                cache[str(idx)] = {
                    "is_estk_dual_se": cached["is_estk_dual_se"],
                    "profile_count": sum(len(se["profiles"]) for se in cached["ses"]),
                    "enabled_iccid": next(
                        (p["iccid"] for se in cached["ses"] for p in se["profiles"]
                         if str(p.get("state", "")).lower() == "enabled"),
                        None,
                    ),
                }
        last_sms = db.query_one("SELECT ts, address, body FROM sms_messages ORDER BY ts DESC LIMIT 1")
        apk_meta = await _apk_metadata(settings_obj)
        return {
            "ok": True,
            "agent_online": hub.connected,
            "agent": hub.status_snapshot(),
            "device": hub.state.device_info(),
            "signing_sha1": hub.state.signing_sha1,
            "battery_pct": hub.state.battery_pct,
            "charging": hub.state.charging,
            "adb_wifi": hub.state.adb_wifi,
            "agent_apk": {
                "available": apk_meta["apk_available"],
                "size": apk_meta["apk_size"],
                "sha256": apk_meta["apk_sha256"],
                "mtime": apk_meta["apk_mtime"],
                "update_enabled": bool(settings_obj.allow_adb_update),
            },
            "slots": [
                {
                    **slot,
                    "is_vowifi": bool(slot.get("is_vowifi")),
                    "has_omapi": bool(slot.get("has_omapi")),
                    # Phase 3: zero-preserving PLMN + the derived ePDG FQDN so
                    # the Overview cards and the 出口 tab agree on one value.
                    "mcc": slot.get("mcc"),
                    "mnc": slot.get("mnc"),
                    "epdg_domain": slot_domain(slot) or "",
                }
                for slot in slots
            ],
            "profiles_cache": cache,
            "counts": {
                "sms_total": db.scalar("SELECT COUNT(*) FROM sms_messages") or 0,
                "sms_unread": db.scalar("SELECT COUNT(*) FROM sms_messages WHERE direction='in' AND read=0") or 0,
                "notifications": db.scalar("SELECT COUNT(*) FROM notification_channels") or 0,
                "keepalive": db.scalar("SELECT COUNT(*) FROM keepalive_tasks WHERE enabled=1") or 0,
            },
            "last_sms": last_sms,
            "call": calls.current_call(),
            "agent_endpoints": _agent_endpoints(settings_obj, request),
            "server": {"version": __version__, "time": now_ms(), "ui_clients": hub.ui_client_count},
        }

    @api.post("/status/refresh")
    async def refresh_status() -> dict:
        try:
            data = await hub.send_command("get_status", {})
        except Exception as exc:
            raise _agent_error_to_http(exc, "get_status") from exc
        # Mirror the agent's own reply into hub state so the UI sees it immediately.
        await hub.apply_status(data)
        return {"ok": True, "data": data, "agent": hub.status_snapshot()}

    # ----- agent wireless ADB + remote APK update
    async def _fetch_agent_adb(meta: dict, timeout: Optional[float] = None) -> dict:
        try:
            if timeout is None:
                data = await hub.send_command("get_adb_wifi", {})
            else:
                data = await hub.send_command("get_adb_wifi", {}, timeout=max(1.0, float(timeout)))
        except Exception as exc:
            if _is_unknown_command(exc):
                return _build_adb_response({}, meta, settings, supported=False)
            raise _agent_error_to_http(exc, "get_adb_wifi") from exc
        if isinstance(data, dict):
            hub.state.adb_wifi = dict(data)
        return _build_adb_response(data if isinstance(data, dict) else {}, meta, settings, supported=True)

    @api.get("/agent/adb")
    async def get_agent_adb() -> dict:
        meta = await _apk_metadata(settings)
        return await _fetch_agent_adb(meta)

    @api.post("/agent/adb")
    async def set_agent_adb(body: AgentAdbRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        meta = await _apk_metadata(settings)
        try:
            data = await hub.send_command(
                "set_wireless_adb",
                {
                    "enabled": body.enabled,
                    "rediscover": body.rediscover,
                    "ttl_seconds": body.ttl_seconds,
                },
            )
        except Exception as exc:
            if _is_unknown_command(exc):
                return _build_adb_response({}, meta, settings, supported=False)
            raise _agent_error_to_http(exc, "set_wireless_adb") from exc
        if isinstance(data, dict):
            hub.state.adb_wifi = dict(data)
        else:
            data = {}
        live.audit(
            "agent",
            "set_wireless_adb",
            message=f"{'开启' if body.enabled else '关闭'}手机无线调试",
            detail=(
                f"granted={data.get('granted')}, enabled={data.get('enabled')}, "
                f"port={data.get('port')}, ttl_seconds={body.ttl_seconds}, "
                f"window_remaining_secs={data.get('window_remaining_secs', 0)}"
            ),
            actor=client_actor(request, principal),
        )
        return _build_adb_response(data, meta, settings, supported=True)

    @api.get("/agent/apk")
    async def download_agent_apk() -> FileResponse:
        apk_path = settings.agent_apk
        if apk_path is None or not apk_path.is_file():
            raise HTTPException(status_code=404, detail="服务端未配置 Agent APK 或文件不存在")
        return FileResponse(
            apk_path,
            media_type="application/vnd.android.package-archive",
            filename="app-release.apk",
        )

    @api.post("/agent/update")
    async def update_agent_via_adb(request: Request) -> dict:
        principal = auth.authenticate(request)
        if _ADB_UPDATE_LOCK.locked():
            raise HTTPException(
                status_code=409,
                detail={
                    "ok": False,
                    "code": "ADB_UPDATE_BUSY",
                    "error": "另一个远程安装任务正在进行，请稍后再试",
                },
            )
        if not settings.allow_adb_update:
            raise HTTPException(
                status_code=403,
                detail={
                    "ok": False,
                    "code": "ADB_UPDATE_DISABLED",
                    "error": "远程 ADB 更新未启用，需在服务端设置环境变量 GATEWAY_ALLOW_ADB_UPDATE=1 后重启",
                },
            )
        meta = await _apk_metadata(settings)
        apk_path = meta["apk_path"]
        if apk_path is None or not meta["apk_available"]:
            raise HTTPException(status_code=404, detail="服务端未配置 Agent APK 或文件不存在")

        await _ADB_UPDATE_LOCK.acquire()
        try:
            return await _run_update_agent_via_adb(request, principal, meta, apk_path)
        finally:
            _ADB_UPDATE_LOCK.release()

    async def _run_update_agent_via_adb(
        request: Request, principal, meta: dict, apk_path
    ) -> dict:
        adb_info = await _fetch_agent_adb(meta)
        if not adb_info.get("supported"):
            raise HTTPException(
                status_code=409,
                detail={
                    "ok": False,
                    "code": "ADB_UNSUPPORTED",
                    "error": adb_info.get("reason") or "手机端 Agent 版本过旧，不支持无线调试端口查询",
                },
            )
        if not adb_info.get("granted"):
            grant_cmd = adb_info.get("grant_command") or DEFAULT_ADB_GRANT_COMMAND
            raise HTTPException(
                status_code=409,
                detail={
                    "ok": False,
                    "code": "ADB_NOT_GRANTED",
                    "error": f"手机尚未授予 WRITE_SECURE_SETTINGS 权限，无法自动开启无线调试。请先通过 USB 连接电脑执行一次 pm grant 授权：{grant_cmd}",
                },
            )

        if not settings.adb_path:
            raise HTTPException(
                status_code=503,
                detail={
                    "ok": False,
                    "code": "ADB_DISABLED",
                    "error": "ADB 路径已禁用（GATEWAY_ADB_PATH 为空），无法执行远程升级",
                },
            )

        adb_exe = _resolve_adb_binary(settings) or settings.adb_path
        timeout_secs = float(settings.adb_update_timeout)
        started = time.monotonic()
        steps: list[dict] = []
        timed_out = False
        window_opened = False
        window_closed = False
        ip = adb_info.get("ip")
        port = adb_info.get("port")
        target: Optional[str] = _adb_target(ip, port)
        pending_http_exc: Optional[HTTPException] = None

        def _remaining() -> float:
            return max(0.0, timeout_secs - (time.monotonic() - started))

        def _rpc_budget(cap: float = 45.0) -> float:
            return max(1.0, min(cap, _remaining() if _remaining() > 0 else cap))

        try:
            # A timed window that is about to expire could close mid-install;
            # extend it (manual no-TTL mode is left alone).
            rem_now = int(adb_info.get("window_remaining_secs") or 0)
            if adb_info.get("enabled") and ip and port is not None and 0 < rem_now < 60:
                try:
                    ext_data = await hub.send_command(
                        "set_wireless_adb",
                        {"enabled": True, "rediscover": False, "ttl_seconds": ADB_WINDOW_TTL_SECS},
                        timeout=_rpc_budget(),
                    )
                    if isinstance(ext_data, dict):
                        hub.state.adb_wifi = dict(ext_data)
                        window_opened = True
                except Exception as ext_exc:
                    log.warning("failed to extend wireless ADB window: %s", ext_exc)

            if not adb_info.get("enabled") or not ip or port is None:
                open_data = await hub.send_command(
                    "set_wireless_adb",
                    {
                        "enabled": True,
                        "rediscover": True,
                        "ttl_seconds": ADB_WINDOW_TTL_SECS,
                    },
                    timeout=_rpc_budget(),
                )
                window_opened = True
                if isinstance(open_data, dict):
                    hub.state.adb_wifi = dict(open_data)
                    parsed = _build_adb_response(open_data, meta, settings, supported=True)
                    ip = parsed.get("ip")
                    port = parsed.get("port")
                else:
                    ip = None
                    port = None

                poll_deadline = min(
                    time.monotonic() + ADB_PORT_POLL_TIMEOUT_SECS,
                    started + timeout_secs,
                )
                while not (ip and port is not None):
                    rem_poll = poll_deadline - time.monotonic()
                    if rem_poll <= 0:
                        break
                    await asyncio.sleep(min(ADB_PORT_POLL_INTERVAL_SECS, rem_poll))
                    polled = await _fetch_agent_adb(meta, timeout=_rpc_budget())
                    ip = polled.get("ip")
                    port = polled.get("port")

            if not ip or port is None:
                pending_http_exc = HTTPException(
                    status_code=409,
                    detail={
                        "ok": False,
                        "code": "ADB_PORT_UNKNOWN",
                        "error": "开启无线调试窗口后仍未获取到端口，请确认手机已连接 Wi-Fi 后重试",
                    },
                )
            else:
                target = _adb_target(ip, port)
                connect_step, timed_out = await _run_adb_step([adb_exe, "connect", target], _remaining())
                steps.append(connect_step)
                connect_out = (connect_step.get("stdout") or "") + (connect_step.get("stderr") or "")
                lowered = connect_out.lower()
                failed_words = (
                    "cannot connect", "failed to connect", "unable to connect",
                    "connection refused", "actively refused", "no connection could be made",
                )
                connect_ok = connect_step.get("exit_code") == 0 and not any(
                    w in lowered for w in failed_words
                )
                if not timed_out and not connect_ok:
                    pending_http_exc = HTTPException(
                        status_code=502,
                        detail={
                            "ok": False,
                            "code": "ADB_CONNECT_FAILED",
                            "error": f"adb connect 失败：{connect_out.strip()[:200] or '无输出'}",
                        },
                    )
                elif not timed_out and connect_ok:
                    rem = _remaining()
                    if rem <= 0:
                        timed_out = True
                        steps.append(
                            {
                                "cmd": shlex.join([adb_exe, "-s", target, "install", "-r", str(apk_path)]),
                                "exit_code": -1,
                                "stdout": "",
                                "stderr": f"命令执行超时（超过 {int(timeout_secs)} 秒）",
                            }
                        )
                    else:
                        install_step, timed_out = await _run_adb_step(
                            [adb_exe, "-s", target, "install", "-r", str(apk_path)],
                            rem,
                        )
                        steps.append(install_step)
        except FileNotFoundError:
            msg = f"未找到 adb 可执行文件（{adb_exe}），请安装 Android platform-tools 或设置 GATEWAY_ADB_PATH"
            pending_http_exc = HTTPException(
                status_code=503,
                detail={"ok": False, "code": "ADB_NOT_FOUND", "error": msg},
            )
        except Exception as exc:
            if isinstance(exc, HTTPException):
                pending_http_exc = exc
            else:
                pending_http_exc = _agent_error_to_http(exc, "set_wireless_adb")
        finally:
            # `adb install -r` restarts the agent process, so the socket is
            # usually down for a couple of seconds right after a successful
            # install. Retry the close command across that reconnect; a hard
            # agent error (e.g. ADB_CLOSE_FAILED) is not worth retrying.
            for _attempt in range(6):
                try:
                    close_data = await hub.send_command(
                        "set_wireless_adb", {"enabled": False}, timeout=10.0
                    )
                    if isinstance(close_data, dict):
                        hub.state.adb_wifi = dict(close_data)
                    window_closed = True
                    break
                except Exception as close_exc:
                    window_closed = False
                    retryable = isinstance(close_exc, (AgentOffline, AgentDisconnected))
                    log.warning(
                        "failed to close wireless ADB window after update (attempt %d/6, retryable=%s): %s",
                        _attempt + 1, retryable, close_exc,
                    )
                    if not retryable or _attempt == 5:
                        break
                    await asyncio.sleep(1.5)

        duration_ms = int((time.monotonic() - started) * 1000)
        installed = (
            (not timed_out)
            and (pending_http_exc is None)
            and len(steps) == 2
            and all(s["exit_code"] == 0 for s in steps)
        )
        audit_meta = (
            f"port={port}, installed={installed}, "
            f"window_opened={window_opened}, window_closed={window_closed}"
        )

        if pending_http_exc is not None:
            detail = pending_http_exc.detail
            if isinstance(detail, dict):
                detail["window_opened"] = window_opened
                detail["window_closed"] = window_closed
                detail.setdefault("duration_ms", duration_ms)
                err_msg = str(detail.get("error") or detail.get("code") or "ADB 更新失败")
            else:
                err_msg = str(detail)
            live.audit(
                "agent",
                "adb_update",
                status="failed",
                message=f"远程升级失败：{target or '未知端口'}",
                detail=f"{audit_meta} | {err_msg}"[:500],
                actor=client_actor(request, principal),
            )
            raise pending_http_exc

        if timed_out:
            live.audit(
                "agent",
                "adb_update",
                status="failed",
                message=f"远程升级超时：{target}",
                detail=f"{audit_meta} | timeout={int(timeout_secs)}s, steps={len(steps)}"[:500],
                actor=client_actor(request, principal),
            )
            raise HTTPException(
                status_code=504,
                detail={
                    "ok": False,
                    "code": "ADB_UPDATE_TIMEOUT",
                    "error": f"ADB 远程升级超时（超过 {int(timeout_secs)} 秒）",
                    "steps": steps,
                    "duration_ms": duration_ms,
                    "window_opened": window_opened,
                    "window_closed": window_closed,
                },
            )

        ok = installed
        summary_detail = " | ".join(f"{s['cmd']} -> rc={s['exit_code']}" for s in steps)
        live.audit(
            "agent",
            "adb_update",
            status="ok" if ok else "failed",
            message=f"远程 ADB 升级 Agent（{target}）：{'成功' if ok else '失败'}",
            detail=f"{audit_meta} | {summary_detail}"[:500],
            actor=client_actor(request, principal),
        )
        return {
            "ok": ok,
            "steps": steps,
            "duration_ms": duration_ms,
            "window_opened": window_opened,
            "window_closed": window_closed,
        }

    # ----- esim
    @api.get("/esim/profiles")
    async def esim_profiles(slot_index: int = 0, refresh: bool = True) -> dict:
        if slot_index not in (0, 1):
            raise HTTPException(status_code=422, detail="slot_index 只能为 0 或 1")
        if not refresh:
            cached = live.cached_profiles(slot_index)
            return {"ok": True, **cached, "agent_online": hub.connected}
        try:
            data = await hub.send_command("list_profiles", {"slot_index": slot_index})
        except Exception as exc:
            err = _agent_error_to_http(exc, "list_profiles")
            cached = live.cached_profiles(slot_index)
            if cached["ses"]:
                cached.update({"ok": True, "stale": True, "agent_online": hub.connected, "refresh_error": err.detail})
                return cached
            raise err from exc
        payload = {
            "slot_index": int(data.get("slot_index", slot_index)),
            "is_estk_dual_se": bool(data.get("is_estk_dual_se")),
            "ses": data.get("ses") or [],
        }
        live.cache_profiles(slot_index, payload)
        return {"ok": True, **payload, "agent_online": True, "cached": False}

    @api.post("/esim/enable")
    async def esim_enable(body: EsimEnableRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        # One SIM mutation at a time: a switch started while a keep-alive run
        # (or another switch) is in flight would leave the modem in limbo.
        if hub.sim_lock.locked():
            raise sim_busy_error()
        async with hub.sim_lock:
            try:
                data = await hub.send_command(
                    "enable_profile",
                    {"slot_index": body.slot_index, "se_index": body.se_index, "iccid": body.iccid},
                )
            except Exception as exc:
                err = _agent_error_to_http(exc, "enable_profile")
                live.audit(
                    "esim",
                    "enable_profile",
                    status="failed",
                    slot_index=body.slot_index,
                    se_index=body.se_index,
                    iccid=body.iccid,
                    message=str(err.detail.get("error") if isinstance(err.detail, dict) else err.detail),
                    actor=client_actor(request, principal),
                )
                raise err from exc
            # single source of truth for cache + live slot snapshot
            live.sync_enabled_state(body.slot_index, body.se_index, body.iccid)
        live.audit(
            "esim",
            "enable_profile",
            status="ok",
            slot_index=body.slot_index,
            se_index=body.se_index,
            iccid=body.iccid,
            message=f"切换 eSIM 至 {mask_iccid(body.iccid)}",
            detail=f"reconnected={data.get('reconnected')}",
            actor=client_actor(request, principal),
        )
        return {"ok": True, "data": data}

    @api.post("/esim/nickname")
    async def esim_nickname(body: EsimNicknameRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            data = await hub.send_command(
                "set_nickname",
                {
                    "slot_index": body.slot_index,
                    "se_index": body.se_index,
                    "iccid": body.iccid,
                    "nickname": body.nickname,
                },
            )
        except Exception as exc:
            raise _agent_error_to_http(exc, "set_nickname") from exc
        live.update_cached_nickname(body.slot_index, body.se_index, body.iccid, body.nickname)
        live.audit(
            "esim",
            "set_nickname",
            slot_index=body.slot_index,
            se_index=body.se_index,
            iccid=body.iccid,
            message=f"重命名 {mask_iccid(body.iccid)} 为「{body.nickname}」",
            actor=client_actor(request, principal),
        )
        return {"ok": True, "data": data}

    @api.post("/esim/download")
    async def esim_download(body: EsimDownloadRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        if hub.sim_lock.locked():
            raise sim_busy_error()
        async with hub.sim_lock:
            try:
                data = await hub.send_command(
                    "download_profile",
                    {
                        "slot_index": body.slot_index,
                        "se_index": body.se_index,
                        "activation_code": body.activation_code,
                        "confirmation_code": body.confirmation_code,
                    },
                    timeout=300.0,
                )
            except Exception as exc:
                err = _agent_error_to_http(exc, "download_profile")
                live.audit(
                    "esim",
                    "download_profile",
                    status="failed",
                    slot_index=body.slot_index,
                    se_index=body.se_index,
                    message="下载 eSIM 失败",
                    actor=client_actor(request, principal),
                )
                raise err from exc
        iccid = data.get("iccid")
        live.audit(
            "esim",
            "download_profile",
            slot_index=body.slot_index,
            se_index=body.se_index,
            iccid=iccid,
            message=f"下载新 eSIM {mask_iccid(iccid) if iccid else ''}".strip(),
            actor=client_actor(request, principal),
        )
        return {"ok": True, "data": data}

    # ----- sms
    @api.get("/sms")
    async def list_sms(
        slot_index: Optional[int] = None,
        slot_unknown: bool = False,
        direction: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        unread_only: bool = False,
    ) -> dict:
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where, params = [], []
        if slot_unknown:
            # messages the agent could not attribute to a SIM (sub_id unknown)
            where.append("slot_index IS NULL")
        elif slot_index is not None:
            where.append("slot_index = ?")
            params.append(slot_index)
        if direction in ("in", "out"):
            where.append("direction = ?")
            params.append(direction)
        if search:
            # '%' / '_' in the query are literals, not wildcards (ESCAPE '\')
            needle = f"%{_escape_like(search)}%"
            where.append("(address LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\')")
            params += [needle, needle]
        if unread_only:
            where.append("direction='in' AND read=0")
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        total = db.scalar(f"SELECT COUNT(*) FROM sms_messages {clause}", params) or 0
        rows = db.query(
            f"SELECT * FROM sms_messages {clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            params + [limit, offset],
        )
        return {"ok": True, "messages": rows, "total": total, "limit": limit, "offset": offset}

    def _parse_valid_sync_page(
        data: dict,
        cursor_ts: int,
        cursor_id: int,
    ) -> tuple[list[dict], bool, int, int, bool]:
        """Validate, filter, and extract composite cursor from a ``sync_sms`` reply."""
        raw_msgs = data.get("messages") or []
        if not isinstance(raw_msgs, list):
            raw_msgs = []
        page_has_more = bool(data.get("has_more", False))

        has_oldest_id = "oldest_id" in data and data.get("oldest_id") is not None
        if has_oldest_id:
            try:
                raw_oid = data.get("oldest_id")
                has_oldest_id = not isinstance(raw_oid, bool) and int(raw_oid) > 0
            except (TypeError, ValueError):
                has_oldest_id = False

        valid_msgs: list[dict] = []
        min_ts: Optional[int] = None
        min_pair: Optional[tuple[int, int]] = None

        for m in raw_msgs:
            if not isinstance(m, dict):
                continue
            raw_ts = m.get("ts")
            if raw_ts is None or isinstance(raw_ts, bool):
                continue
            try:
                msg_ts = int(raw_ts)
            except (TypeError, ValueError):
                continue
            if msg_ts < 0:
                continue

            raw_sid = m.get("system_sms_id")
            msg_sid: Optional[int] = None
            if raw_sid is not None and not isinstance(raw_sid, bool):
                try:
                    parsed_sid = int(raw_sid)
                    if parsed_sid >= 0:
                        msg_sid = parsed_sid
                except (TypeError, ValueError):
                    msg_sid = None
            sid_for_cursor = msg_sid if msg_sid is not None else 0

            if cursor_ts > 0:
                if cursor_id > 0:
                    if not (msg_ts < cursor_ts or (msg_ts == cursor_ts and sid_for_cursor < cursor_id)):
                        continue
                elif not (msg_ts < cursor_ts):
                    continue

            clean_msg = dict(m)
            clean_msg["ts"] = msg_ts
            if msg_sid is not None:
                clean_msg["system_sms_id"] = msg_sid
            valid_msgs.append(clean_msg)

            if min_ts is None or msg_ts < min_ts:
                min_ts = msg_ts
            pair = (msg_ts, sid_for_cursor)
            if min_pair is None or pair < min_pair:
                min_pair = pair

        if not valid_msgs or min_pair is None or min_ts is None:
            return [], False, 0, 0, page_has_more

        if has_oldest_id:
            next_ts, next_id = min_pair
        else:
            next_ts, next_id = min_ts, 0

        if next_ts <= 0:
            return valid_msgs, False, 0, 0, True

        if cursor_ts > 0 and (next_ts, next_id) >= (cursor_ts, cursor_id):
            return valid_msgs, False, 0, 0, True

        return valid_msgs, page_has_more, next_ts, next_id, False

    def _insert_synced_messages(
        messages: list[dict],
        *,
        mark_incoming_read: bool = False,
    ) -> tuple[int, int]:
        # Historical backfill marks incoming rows read=True on the server so
        # months of history never flood the unread badge; incremental syncs
        # keep incoming rows unread (read=False).
        added = 0
        merged = 0
        for msg in messages:
            direction = msg.get("direction", "in")
            record = {
                "direction": direction,
                "slot_index": msg.get("slot_index"),
                "sub_id": msg.get("sub_id"),
                "address": msg.get("address", ""),
                "body": msg.get("body", ""),
                "ts": msg.get("ts"),
                "received_at": msg.get("ts"),
                "system_sms_id": msg.get("system_sms_id"),
                "source": "agent",
                "read": True if (direction == "out" or mark_incoming_read) else False,
            }
            row, op = live.insert_or_merge_sms(record)
            if row is not None:
                if op == "inserted":
                    added += 1
                elif op == "merged":
                    merged += 1
        return added, merged

    @api.post("/sms/sync")
    async def sync_sms(request: Request, body: Optional[SmsSyncRequest] = None) -> dict:
        principal = auth.authenticate(request)
        body = body or SmsSyncRequest()

        async def _fetch_page(since_val: int, before_ts_val: int, before_id_val: int) -> dict:
            try:
                return await hub.send_command(
                    "sync_sms",
                    {
                        "limit": body.limit,
                        "since_ts": since_val,
                        "before_ts": before_ts_val,
                        "before_id": before_id_val,
                    },
                )
            except Exception as exc:
                raise _agent_error_to_http(exc, "sync_sms") from exc

        is_backfill = bool(body.full or body.before_ts > 0)
        inserted = 0
        merged = 0
        fetched = 0
        pages = 0
        has_more = False
        since_ts = body.since_ts
        cursor_ts = body.before_ts if is_backfill else 0
        cursor_id = body.before_id if (is_backfill and body.before_ts > 0) else 0
        next_before_ts = 0
        next_before_id = 0
        error_exc: Optional[HTTPException] = None

        try:
            if body.full:
                max_pages = max(1, min(200, int(getattr(settings, "sms_backfill_max_pages", 20))))
                for _ in range(max_pages):
                    data = await _fetch_page(since_ts, cursor_ts, cursor_id)
                    valid_msgs, page_has_more, next_ts, next_id, guarded = _parse_valid_sync_page(
                        data, cursor_ts, cursor_id
                    )
                    pages += 1
                    fetched += len(valid_msgs)
                    if valid_msgs:
                        page_added, page_merged = await db.write(
                            lambda msgs=valid_msgs: _insert_synced_messages(msgs, mark_incoming_read=True)
                        )
                        inserted += page_added
                        merged += page_merged
                    if guarded or not valid_msgs:
                        has_more = False
                        break
                    cursor_ts, cursor_id = next_ts, next_id
                    next_before_ts, next_before_id = next_ts, next_id
                    has_more = page_has_more
                    if not has_more:
                        break
            elif body.before_ts > 0:
                data = await _fetch_page(since_ts, cursor_ts, cursor_id)
                valid_msgs, page_has_more, next_ts, next_id, guarded = _parse_valid_sync_page(
                    data, cursor_ts, cursor_id
                )
                pages = 1
                fetched = len(valid_msgs)
                if valid_msgs:
                    page_added, page_merged = await db.write(
                        lambda msgs=valid_msgs: _insert_synced_messages(msgs, mark_incoming_read=True)
                    )
                    inserted += page_added
                    merged += page_merged
                if guarded or not valid_msgs:
                    has_more = False
                else:
                    has_more = page_has_more
                    next_before_ts, next_before_id = next_ts, next_id
            else:
                if since_ts == 0:
                    latest = db.scalar("SELECT MAX(ts) FROM sms_messages WHERE source='agent'") or 0
                    since_ts = max(0, int(latest) - 60_000) if latest else 0
                data = await _fetch_page(since_ts, 0, 0)
                valid_msgs, page_has_more, next_ts, next_id, guarded = _parse_valid_sync_page(data, 0, 0)
                pages = 1
                fetched = len(valid_msgs)
                if valid_msgs:
                    page_added, page_merged = await db.write(
                        lambda msgs=valid_msgs: _insert_synced_messages(msgs, mark_incoming_read=False)
                    )
                    inserted += page_added
                    merged += page_merged
                if guarded or not valid_msgs:
                    has_more = False
                else:
                    has_more = page_has_more
                    next_before_ts, next_before_id = next_ts, next_id
        except HTTPException as exc:
            error_exc = exc
            raise
        finally:
            final_ts = next_before_ts if next_before_ts > 0 else cursor_ts
            final_id = next_before_id if next_before_ts > 0 else cursor_id
            detail = (
                f"since_ts={since_ts}, before_ts={body.before_ts}, before_id={body.before_id}, "
                f"full={body.full}, pages={pages}, has_more={has_more}, "
                f"next_before_ts={final_ts}, next_before_id={final_id}, merged={merged}"
            )
            if error_exc is not None:
                err_detail = error_exc.detail
                err_msg = str(err_detail.get("error") if isinstance(err_detail, dict) else err_detail)
                detail = f"{detail}, error={err_msg}"
                audit_msg = (
                    f"回补历史短信中断：新增 {inserted} 条 / 拉取 {fetched} 条（{pages} 页）"
                    if is_backfill
                    else f"同步手机短信失败：{err_msg}"
                )
                live.audit(
                    "sms",
                    "sync_sms",
                    status="failed",
                    message=audit_msg,
                    detail=detail,
                    actor=principal.method,
                )
                if inserted > 0:
                    with contextlib.suppress(Exception):
                        await hub.broadcast(
                            "sms_synced",
                            {
                                "inserted": inserted,
                                "merged": merged,
                                "fetched": fetched,
                                "since_ts": since_ts,
                                "pages": pages,
                                "has_more": False,
                                "next_before_ts": final_ts,
                                "next_before_id": final_id,
                            },
                        )
            else:
                audit_msg = (
                    f"回补历史短信：新增 {inserted} 条 / 拉取 {fetched} 条（{pages} 页）"
                    if is_backfill
                    else f"同步手机短信：新增 {inserted} 条 / 拉取 {fetched} 条"
                )
                live.audit(
                    "sms",
                    "sync_sms",
                    message=audit_msg,
                    detail=detail,
                    actor=principal.method,
                )

        sync_payload = {
            "inserted": inserted,
            "merged": merged,
            "fetched": fetched,
            "since_ts": since_ts,
            "pages": pages,
            "has_more": has_more,
            "next_before_ts": next_before_ts,
            "next_before_id": next_before_id,
        }
        await hub.broadcast("sms_synced", sync_payload)
        return {"ok": True, **sync_payload}

    @api.post("/sms/send")
    async def send_sms(body: SmsSendRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        # Never fire an SMS into a modem that is mid eSIM switch: the message
        # would go out on (or fail on) the wrong profile.
        if hub.sim_lock.locked():
            raise sim_busy_error()
        async with hub.sim_lock:
            return await _send_sms_locked(body, request, principal)

    async def _send_sms_locked(body: SmsSendRequest, request: Request, principal: Principal) -> dict:
        try:
            data = await hub.send_command(
                "send_sms", {"slot_index": body.slot_index, "to": body.to, "body": body.body}, timeout=90.0
            )
        except Exception as exc:
            err = _agent_error_to_http(exc, "send_sms")
            live.audit(
                "sms",
                "send_sms",
                status="failed",
                slot_index=body.slot_index,
                message=f"向 {body.to} 发送短信失败",
                detail=str(err.detail.get("error") if isinstance(err.detail, dict) else err.detail),
                actor=principal.method,
            )
            raise err from exc
        record = live.record_outgoing(
            slot_index=body.slot_index,
            address=body.to,
            body=body.body,
            sub_id=data.get("sub_id"),
            source="api",
        )
        return {"ok": True, "data": data, "message": record}

    @api.post("/sms/{sms_id}/read")
    async def mark_read(sms_id: int) -> dict:
        row = db.query_one("SELECT id FROM sms_messages WHERE id = ?", (sms_id,))
        if row is None:
            raise HTTPException(status_code=404, detail="短信不存在")
        db.execute("UPDATE sms_messages SET read = 1 WHERE id = ?", (sms_id,))
        return {"ok": True}

    # ----- notifications
    @api.get("/notifications")
    async def list_notifications() -> dict:
        return {"ok": True, "channels": notifier.list_channels(), "kinds": list(KINDS)}

    @api.post("/notifications")
    async def create_notification(body: NotificationCreate) -> dict:
        try:
            channel = notifier.create_channel(body.name, body.kind, body.config, body.enabled)
        except NotificationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        live.audit("notification", "create", message=f"新增通知渠道「{channel['name']}」({channel['kind']})")
        return {"ok": True, "channel": channel}

    @api.post("/notifications/{channel_id}/test")
    async def test_notification(channel_id: int) -> dict:
        if notifier.get_row(channel_id) is None:
            raise HTTPException(status_code=404, detail="通知渠道不存在")
        result = await notifier.dispatch(
            channel_id, "✅ Android SIM Gateway 测试通知", f"通道 #{channel_id} 联通测试成功，时间是 {now_ms()}"
        )
        live.audit(
            "notification",
            "test",
            status="ok" if result["ok"] else "failed",
            related_id=channel_id,
            message=f"测试通知渠道 #{channel_id}",
            detail=result.get("error"),
        )
        if not result["ok"]:
            raise HTTPException(
                status_code=502, detail={"ok": False, "error": result.get("error") or "发送失败", **result}
            )
        return {"ok": True, "result": result}

    @api.patch("/notifications/{channel_id}")
    async def patch_notification(channel_id: int, body: NotificationUpdate) -> dict:
        if notifier.get_row(channel_id) is None:
            raise HTTPException(status_code=404, detail="通知渠道不存在")
        try:
            channel = notifier.update_channel(
                channel_id, name=body.name, config=body.config, enabled=body.enabled
            )
        except NotificationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "channel": channel}

    @api.delete("/notifications/{channel_id}")
    async def delete_notification(channel_id: int) -> dict:
        if not notifier.delete_channel(channel_id):
            raise HTTPException(status_code=404, detail="通知渠道不存在")
        live.audit("notification", "delete", related_id=channel_id, message=f"删除通知渠道 #{channel_id}")
        return {"ok": True}

    # ----- keepalive
    @api.get("/keepalive")
    async def list_keepalive() -> dict:
        tasks = keepalive.list_tasks()
        for task in tasks:
            task["history"] = keepalive.history(task["id"], limit=5)
        return {"ok": True, "tasks": tasks}

    @api.post("/keepalive")
    async def create_keepalive(body: KeepaliveCreate) -> dict:
        data = body.model_dump()
        data["interval_ms"] = body.interval_ms
        try:
            task = keepalive.create_task(data)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        live.audit("keepalive", "create", message=f"新增保号任务「{task['name']}」")
        result = {"ok": True, "task": task}
        if body.start_now:
            try:
                result["run"] = await keepalive.execute(task["id"], trigger="manual")
            except Exception as exc:  # pragma: no cover - defensive
                result["run"] = {"status": "failed", "error": str(exc)}
        return result

    @api.patch("/keepalive/{task_id}")
    async def patch_keepalive(task_id: int, body: KeepaliveUpdate) -> dict:
        if keepalive.get_row(task_id) is None:
            raise HTTPException(status_code=404, detail="保号任务不存在")
        changes = body.model_dump(exclude_none=True)
        # An explicit ``channel_ids: null`` means "push to every channel", which is
        # exactly how the UI sends an emptied checkbox group. ``exclude_none``
        # would drop it and silently keep the previously targeted channels.
        if "channel_ids" in body.model_fields_set:
            changes["channel_ids"] = body.channel_ids or []
        try:
            task = keepalive.update_task(task_id, changes)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"ok": True, "task": task}

    @api.delete("/keepalive/{task_id}")
    async def delete_keepalive(task_id: int) -> dict:
        if not keepalive.delete_task(task_id):
            raise HTTPException(status_code=404, detail="保号任务不存在")
        live.audit("keepalive", "delete", related_id=task_id, message=f"删除保号任务 #{task_id}")
        return {"ok": True}

    @api.post("/keepalive/{task_id}/run")
    async def run_keepalive(task_id: int) -> dict:
        row = keepalive.get_row(task_id)
        if row is None:
            raise HTTPException(status_code=404, detail="保号任务不存在")
        # Only phone-bound keep-alive (sms / micro_data / call) mutates the SIM.
        # A reminder task talks to nobody on the phone, so it may run mid-switch
        # and while the agent is offline.
        if is_sim_task(row) and hub.sim_lock.locked():
            raise sim_busy_error()
        try:
            summary = await keepalive.execute(task_id, trigger="manual")
        except KeepaliveBusy as exc:
            raise HTTPException(
                status_code=409, detail={"ok": False, "code": "KEEPALIVE_BUSY", "error": str(exc)}
            ) from exc
        if summary["status"] != "ok":
            raise HTTPException(
                status_code=502,
                detail={"ok": False, "error": summary.get("error") or "保号执行失败", "run": summary},
            )
        return {"ok": True, "run": summary}

    @api.get("/keepalive/{task_id}/runs")
    async def keepalive_runs(task_id: int, limit: int = 20) -> dict:
        if keepalive.get_row(task_id) is None:
            raise HTTPException(status_code=404, detail="保号任务不存在")
        return {"ok": True, "runs": keepalive.history(task_id, limit=max(1, min(limit, 200)))}

    # ----- audit
    @api.get("/audit")
    async def list_audit(
        category: Optional[str] = None,
        status_filter: Optional[str] = Query(None, alias="status"),
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        limit = max(1, min(int(limit), 500))
        where, params = [], []
        if category:
            where.append("category = ?")
            params.append(category)
        if status_filter:
            where.append("status = ?")
            params.append(status_filter)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        total = db.scalar(f"SELECT COUNT(*) FROM audit_events {clause}", params) or 0
        events = db.query(
            f"SELECT * FROM audit_events {clause} ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
            params + [limit, max(0, offset)],
        )
        return {"ok": True, "events": events, "total": total}

    # ----- phase 2b: voice calls, audio bridge & WebRTC softphone
    @api.get("/calls/status")
    async def calls_status() -> dict:
        return calls.status()

    @api.get("/calls/devices")
    async def calls_devices() -> dict:
        return calls.devices()

    @api.post("/calls/config")
    async def calls_config(body: CallConfigRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            return await calls.update_config(body, actor=client_actor(request, principal))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @api.post("/calls/dial")
    async def calls_dial(body: CallDialRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            return await calls.dial(body.slot_index, body.to, actor=client_actor(request, principal))
        except Exception as exc:
            raise _agent_error_to_http(exc, "call_dial") from exc

    @api.post("/calls/answer")
    async def calls_answer(request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            return await calls.answer(actor=client_actor(request, principal))
        except Exception as exc:
            raise _agent_error_to_http(exc, "call_answer") from exc

    @api.post("/calls/hangup")
    async def calls_hangup(request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            return await calls.hangup(actor=client_actor(request, principal))
        except Exception as exc:
            raise _agent_error_to_http(exc, "call_hangup") from exc

    @api.post("/calls/dtmf")
    async def calls_dtmf(body: CallDtmfRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            return await calls.dtmf(body.digit, actor=client_actor(request, principal))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @api.post("/calls/offer")
    async def calls_offer(body: CallOfferRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            return await calls.offer(body.sdp, body.type, actor=client_actor(request, principal))
        except AudioBridgeError as exc:
            raise HTTPException(
                status_code=503,
                detail={"ok": False, "code": "AUDIO_BRIDGE_ERROR", "error": str(exc)},
            ) from exc

    @api.delete("/calls/webrtc")
    async def calls_close_webrtc() -> dict:
        return await calls.close_webrtc()

    @api.get("/calls/logs")
    async def calls_logs(limit: int = 50, offset: int = 0) -> dict:
        return calls.list_logs(limit=limit, offset=offset)

    # ----- phase 3: VoWiFi egress through a dedicated single-phone gateway
    #
    # The phone's Static Wi-Fi gateway/DNS point at this host; a transparent
    # sing-box sidecar takes ALL of that one phone's traffic and routes it to
    # the active SIM's OpenWrt PassWall SOCKS5 node. These routes manage the
    # SOCKS5 pool, the per-SIM rules, the generated config and the PassWall
    # domain export.

    def _egress_proxy_or_404(proxy_id: int) -> dict:
        row = egress.get_proxy_row(proxy_id)
        if row is None:
            raise HTTPException(status_code=404, detail="SOCKS5 节点不存在")
        return row

    def _egress_rule_or_404(rule_id: int) -> dict:
        row = egress.get_row(rule_id)
        if row is None:
            raise HTTPException(status_code=404, detail="出口规则不存在")
        return row

    @api.get("/egress/status")
    async def egress_status() -> dict:
        return egress.status()

    @api.get("/egress/presets")
    async def egress_presets() -> dict:
        return {"ok": True, "presets": presets()}

    @api.post("/egress/config")
    async def egress_config(body: EgressConfigRequest, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            saved = egress.save_config(body.changes(), actor=client_actor(request, principal))
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        # Regenerate the sidecar config immediately when the gateway is on.
        applied = None
        if saved.get("enabled"):
            applied = await asyncio.to_thread(
                egress.apply_config, trigger="config", actor=client_actor(request, principal)
            )
        await hub.broadcast("egress", {"event": "config", "config": saved, "applied": bool(applied)})
        return {"ok": True, "config": egress.get_config(), "applied": applied}

    @api.get("/egress/proxies")
    async def egress_proxies() -> dict:
        return {"ok": True, "proxies": egress.list_proxies()}

    @api.post("/egress/proxies")
    async def egress_proxy_create(body: EgressProxyCreate, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            proxy = egress.create_proxy(body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        live.audit(
            "egress",
            "proxy_create",
            related_id=proxy["id"],
            message=f"新增 PassWall SOCKS5 节点「{proxy['name']}」({proxy['host']}:{proxy['port']})",
            actor=client_actor(request, principal),
        )
        await hub.broadcast("egress", {"event": "proxy_created", "proxy": proxy})
        return {"ok": True, "proxy": proxy}

    @api.patch("/egress/proxies/{proxy_id}")
    async def egress_proxy_update(proxy_id: int, body: EgressProxyUpdate, request: Request) -> dict:
        principal = auth.authenticate(request)
        _egress_proxy_or_404(proxy_id)
        try:
            proxy = egress.update_proxy(proxy_id, body.changes())
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="SOCKS5 节点不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        live.audit(
            "egress",
            "proxy_update",
            related_id=proxy_id,
            message=f"更新 SOCKS5 节点「{proxy['name']}」",
            detail=", ".join(sorted(body.changes())),
            actor=client_actor(request, principal),
        )
        await hub.broadcast("egress", {"event": "proxy_updated", "proxy": proxy})
        return {"ok": True, "proxy": proxy}

    @api.delete("/egress/proxies/{proxy_id}")
    async def egress_proxy_delete(proxy_id: int, request: Request) -> dict:
        principal = auth.authenticate(request)
        row = _egress_proxy_or_404(proxy_id)
        rules_cleared = egress.db.clear_proxy_references(proxy_id)
        if not egress.delete_proxy(proxy_id):
            raise HTTPException(status_code=404, detail="SOCKS5 节点不存在")
        live.audit(
            "egress",
            "proxy_delete",
            related_id=proxy_id,
            message=f"删除 SOCKS5 节点「{row['name']}」({row['host']}:{row['port']})",
            detail=f"解绑 {rules_cleared} 条规则",
            actor=client_actor(request, principal),
        )
        await hub.broadcast("egress", {"event": "proxy_deleted", "proxy_id": proxy_id})
        return {"ok": True, "rules_cleared": rules_cleared}

    @api.post("/egress/proxies/{proxy_id}/probe")
    async def egress_proxy_probe(proxy_id: int, request: Request) -> dict:
        """Real RFC 1928 SOCKS5 TCP handshake + UDP ASSOCIATE probe."""
        principal = auth.authenticate(request)
        _egress_proxy_or_404(proxy_id)
        try:
            result = await egress.probe_proxy(proxy_id, actor=client_actor(request, principal))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="SOCKS5 节点不存在") from exc
        return {"ok": bool(result["result"].get("ok")), **result}

    @api.get("/egress/rules")
    async def egress_rules() -> dict:
        return {"ok": True, "rules": egress.list_rules()}

    @api.post("/egress/rules")
    async def egress_rule_create(body: EgressRuleCreate, request: Request) -> dict:
        principal = auth.authenticate(request)
        try:
            rule = egress.create_rule(body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        live.audit(
            "egress",
            "rule_create",
            related_id=rule["id"],
            message=f"新增出口规则「{rule['name']}」({rule['plmn']} → {rule['proxy_name'] or '直连/阻断'})",
            actor=client_actor(request, principal),
        )
        await hub.broadcast("egress", {"event": "rule_created", "rule": rule})
        await _egress_refresh_if_enabled("rule_create", client_actor(request, principal))
        return {"ok": True, "rule": rule}

    @api.patch("/egress/rules/{rule_id}")
    async def egress_rule_update(rule_id: int, body: EgressRuleUpdate, request: Request) -> dict:
        principal = auth.authenticate(request)
        _egress_rule_or_404(rule_id)
        try:
            rule = egress.update_rule(rule_id, body.changes())
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="出口规则不存在") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        live.audit(
            "egress",
            "rule_update",
            related_id=rule_id,
            message=f"更新出口规则「{rule['name']}」",
            detail=", ".join(sorted(body.changes())),
            actor=client_actor(request, principal),
        )
        await hub.broadcast("egress", {"event": "rule_updated", "rule": rule})
        await _egress_refresh_if_enabled("rule_update", client_actor(request, principal))
        return {"ok": True, "rule": rule}

    @api.delete("/egress/rules/{rule_id}")
    async def egress_rule_delete(rule_id: int, request: Request) -> dict:
        principal = auth.authenticate(request)
        if not egress.delete_rule(rule_id):
            raise HTTPException(status_code=404, detail="出口规则不存在")
        live.audit(
            "egress",
            "rule_delete",
            related_id=rule_id,
            message=f"删除出口规则 #{rule_id}",
            actor=client_actor(request, principal),
        )
        await hub.broadcast("egress", {"event": "rule_deleted", "rule_id": rule_id})
        await _egress_refresh_if_enabled("rule_delete", client_actor(request, principal))
        return {"ok": True}

    async def _egress_refresh_if_enabled(trigger: str, actor: str):
        """Re-generate the sidecar config after a rule/proxy change."""
        if not egress.get_config().get("enabled"):
            return None
        try:
            return await asyncio.to_thread(egress.apply_config, trigger=trigger, actor=actor)
        except Exception as exc:  # noqa: BLE001 - never fail the CRUD call
            log.warning("egress config regeneration after %s failed: %s", trigger, exc)
            return None

    @api.post("/egress/apply")
    async def egress_apply(request: Request) -> dict:
        principal = auth.authenticate(request)
        return await asyncio.to_thread(
            egress.apply_config, trigger="manual", actor=client_actor(request, principal)
        )

    @api.post("/egress/rules/{rule_id}/probe")
    async def egress_rule_probe(rule_id: int, request: Request) -> dict:
        """ePDG DNS + (optional) UDP 4500 diagnostic for one SIM rule."""
        principal = auth.authenticate(request)
        _egress_rule_or_404(rule_id)
        try:
            result = await egress.probe_rule(rule_id, actor=client_actor(request, principal))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="出口规则不存在") from exc
        return {"ok": bool(result.get("ok")), "result": result, **result}

    @api.get("/egress/export")
    async def egress_export(format: str = "sing-box"):
        fmt = (format or "sing-box").strip().lower()
        if fmt in ("singbox", "sing_box"):
            fmt = "sing-box"
        if fmt not in ("sing-box", "passwall"):
            raise HTTPException(status_code=422, detail="format 只能是 sing-box 或 passwall")
        text = egress.export_singbox() if fmt == "sing-box" else egress.export_passwall_domains()
        # Both are plain text (JSON included) so the WebUI can show/copy them.
        return PlainTextResponse(
            text,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'inline; filename="vowifi-egress-{fmt}.txt"'},
        )

    app.include_router(api)

    # ------------------------------------------------------------ error shape
    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-XSS-Protection", "0")
        if request.url.path.startswith("/api/v1"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_exc_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={"ok": False, "code": "VALIDATION_ERROR", "error": _validation_message(exc)},
        )

    @app.exception_handler(HTTPException)
    async def http_exc_handler(request: Request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            body = {"ok": False, **detail}
        else:
            body = {"ok": False, "error": detail, "status": exc.status_code}
        if exc.headers:
            body["headers"] = exc.headers
        return JSONResponse(status_code=exc.status_code, content=body, headers=exc.headers)

    @app.exception_handler(NotificationError)
    async def notif_exc_handler(request: Request, exc: NotificationError):
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})

    # ---------------------------------------------------------------- static
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/", include_in_schema=False)
        async def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

        @app.get("/favicon.ico", include_in_schema=False)
        async def favicon() -> Response:
            svg = STATIC_DIR / "favicon.svg"
            if svg.exists():
                return FileResponse(svg, media_type="image/svg+xml")
            return Response(status_code=204)

    return app


def _agent_endpoints(settings: Settings, request: Request) -> dict:
    """Agent WS URL + masked token for the Overview tab.

    The browser itself holds an authenticated session, so the full token is
    returned for the eye-toggle; the masked form is what is shown by default.
    """
    base = settings.public_url
    if not base:
        base = str(request.base_url).rstrip("/")
    ws_base = base.replace("https://", "wss://").replace("http://", "ws://")
    return {
        "ws_url": f"{ws_base}/ws/agent?token={settings.agent_token}",
        "ws_url_masked": f"{ws_base}/ws/agent?token={mask_secret(settings.agent_token)}",
        "token": settings.agent_token,
        "token_masked": mask_secret(settings.agent_token),
        "adb_hint": "USB 调试：adb reverse tcp:8787 tcp:8787 后使用 ws://127.0.0.1:8787/ws/agent",
    }


__all__ = [
    "create_app",
    "mask_secret",
    "mask_iccid",
    "public_task",
    "is_sim_task",
    "public_channel",
    "COMMAND_TYPES",
    "AGENT_ERROR_MESSAGES",
    "SIM_BUSY_BODY",
]
