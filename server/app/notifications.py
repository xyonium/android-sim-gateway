"""Notification channel CRUD + dispatch.

Supported kinds
---------------
* ``webhook``        — generic HTTP POST with a JSON payload
* ``telegram``       — Telegram Bot API ``sendMessage``
* ``bark``           — Bark push (``<server>/<device_key>/<msg>?title=...``)
* ``nextcloud_talk`` — Nextcloud Talk OCS chat message API

A missing/dangling channel row is impossible (FK-less table, checked here), and
mute flags (``notify_sms``, ``notify_keepalive``, ``notify_call``) let a channel
opt out of one event class.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

import httpx

from .db import Database, now_ms
from .ssrf import ensure_safe_url_async

log = logging.getLogger("asgw.notify")

KINDS = ("webhook", "telegram", "bark", "nextcloud_talk")
REQUIRED_FIELDS = {
    "webhook": ("url",),
    "telegram": ("bot_token", "chat_id"),
    "bark": ("device_key",),
    "nextcloud_talk": ("server_url", "username", "password", "room_token"),
}
SECRET_FIELDS = {
    "telegram": ("bot_token",),
    "nextcloud_talk": ("password",),
    "webhook": ("url",),
    # Bark device keys and Talk room tokens are bearer credentials too: anyone
    # holding them can push messages / post into the chat.
    "bark": ("device_key",),
}
MASK = "••••••••"

# Fields that are bearer-ish but still shown masked-in-place in the UI.
ALWAYS_MASKED = ("bot_token", "password", "device_key", "room_token")


def mask_secret(value: str) -> str:
    """Same masking style the agent token uses (prefix + bullets)."""
    if not value:
        return ""
    if len(value) <= 4:
        return "•" * max(len(value), 4)
    return value[:4] + "•" * max(4, len(value) - 4)


class NotificationError(ValueError):
    pass


def redact_config(kind: str, config: dict) -> dict:
    out = {k: v for k, v in (config or {}).items() if k not in SECRET_FIELDS.get(kind, ()) or not v}
    for field in SECRET_FIELDS.get(kind, ()):
        if config.get(field):
            out[field] = MASK
    for key in ALWAYS_MASKED:
        if config.get(key):
            out[key] = mask_secret(str(config[key]))
    return out


def mask_url(url: str) -> str:
    if not url:
        return ""
    if len(url) <= 18:
        return url[:4] + "…"
    return url[:14] + "…" + url[-6:]


def public_channel(row: dict) -> dict:
    cfg = json.loads(row.get("config") or "{}")
    kind = row.get("kind") or "webhook"
    redacted = redact_config(kind, cfg)
    if cfg.get("url"):
        redacted["url"] = mask_url(str(cfg["url"]))
    redacted["_secret_set"] = {f: bool(cfg.get(f)) for f in SECRET_FIELDS.get(kind, ())}
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": kind,
        "config": redacted,
        "enabled": bool(row["enabled"]),
        "last_status": row.get("last_status"),
        "last_error": row.get("last_error"),
        "last_sent_at": row.get("last_sent_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def validate_config(kind: str, config: dict) -> dict:
    if kind not in KINDS:
        raise NotificationError(f"不支持的通知渠道类型: {kind}")
    if not isinstance(config, dict):
        raise NotificationError("config 必须是 JSON 对象")
    clean = {k: (v.strip() if isinstance(v, str) else v) for k, v in config.items()}
    missing = [f for f in REQUIRED_FIELDS[kind] if not clean.get(f)]
    if missing:
        labels = {
            "url": "Webhook URL",
            "bot_token": "Bot Token",
            "chat_id": "Chat ID",
            "device_key": "设备 Key",
            "server_url": "服务器地址",
            "username": "用户名",
            "password": "密码/App 密码",
            "room_token": "会话 Token",
        }
        raise NotificationError("缺少必填字段: " + "、".join(labels.get(m, m) for m in missing))
    for field in ("url", "server_url"):
        if clean.get(field):
            if not str(clean[field]).startswith(("http://", "https://")):
                raise NotificationError(f"{field} 必须以 http:// 或 https:// 开头")
    if kind == "bark":
        clean.setdefault("server", "https://api.day.app")
    if kind == "nextcloud_talk":
        clean["server_url"] = str(clean["server_url"]).rstrip("/")
    if kind == "telegram":
        clean.setdefault("api_base", "https://api.telegram.org")
    # Mute flags default to "notify everything". Existing rows were written
    # before ``notify_call`` existed, so the read path must apply the same
    # default (``.get(flag, True)``) to keep them alerting on incoming calls.
    clean.setdefault("notify_sms", True)
    clean.setdefault("notify_keepalive", True)
    clean.setdefault("notify_call", True)
    clean.setdefault("title_template", "")
    return clean


def _is_mask(value: Any) -> bool:
    """True when the UI echoed a redacted value instead of a real secret."""
    if not isinstance(value, str):
        return False
    return value == MASK or ("•" in value) or value.endswith("…")


def merge_config(kind: str, old: dict, new: dict) -> dict:
    """Preserve secret fields when the UI sends the mask placeholder back."""
    merged = dict(old)
    protected = set(SECRET_FIELDS.get(kind, ())) | {"room_token"}
    for key, value in (new or {}).items():
        if key in protected and _is_mask(value):
            continue
        merged[key] = value
    return merged


def build_request(kind: str, config: dict, title: str, body: str) -> tuple[str, str, dict | None, dict]:
    """Return ``(method, url, json_body, headers)`` for a dispatch."""
    if kind == "webhook":
        url = config["url"]
        payload = {
            "title": title,
            "body": body,
            "text": f"{title}\n{body}",
            "source": "android-sim-gateway",
            "ts": now_ms(),
        }
        headers = {"Content-Type": "application/json"}
        extra_headers = config.get("headers")
        if isinstance(extra_headers, dict):
            headers.update({str(k): str(v) for k, v in extra_headers.items()})
        return "POST", url, payload, headers

    if kind == "telegram":
        base = str(config.get("api_base") or "https://api.telegram.org").rstrip("/")
        url = f"{base}/bot{config['bot_token']}/sendMessage"
        payload = {
            "chat_id": config["chat_id"],
            "text": f"{title}\n{body}" if title else body,
            "disable_web_page_preview": True,
        }
        if config.get("parse_mode"):
            payload["parse_mode"] = config["parse_mode"]
        return "POST", url, payload, {}

    if kind == "bark":
        server = str(config.get("server") or "https://api.day.app").rstrip("/")
        key = config["device_key"]
        from urllib.parse import quote

        url = f"{server}/{quote(key, safe='')}/{quote(body, safe='')}"
        params = []
        if config.get("bark_title") or title:
            params.append(f"title={quote(str(config.get('bark_title') or title), safe='')}")
        if config.get("group"):
            params.append(f"group={quote(str(config['group']), safe='')}")
        if config.get("sound"):
            params.append(f"sound={quote(str(config['sound']), safe='')}")
        if config.get("level"):
            params.append(f"level={quote(str(config['level']), safe='')}")
        if params:
            url += "?" + "&".join(params)
        return "POST", url, None, {}

    if kind == "nextcloud_talk":
        server = str(config["server_url"]).rstrip("/")
        room = config["room_token"]
        url = f"{server}/ocs/v2.php/apps/spreed/api/v1/chat/{room}"
        message = f"{title}\n{body}" if title else body
        return (
            "POST",
            url,
            {"message": message},
            {"OCS-APIRequest": "true", "Accept": "application/json"},
        )

    raise NotificationError(f"不支持的通知渠道类型: {kind}")


class Notifier:
    def __init__(self, db: Database, *, timeout: float = 15.0, allow_private: bool = False) -> None:
        self.db = db
        self.timeout = timeout
        self.allow_private = allow_private

    # ------------------------------------------------------------------- CRUD
    def list_channels(self, include_disabled: bool = True) -> list[dict]:
        sql = "SELECT * FROM notification_channels"
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id"
        return [public_channel(r) for r in self.db.query(sql)]

    def get_row(self, channel_id: int) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM notification_channels WHERE id = ?", (channel_id,))

    def create_channel(self, name: str, kind: str, config: dict, enabled: bool = True) -> dict:
        clean = validate_config(kind, config)
        now = now_ms()
        new_id = self.db.execute(
            "INSERT INTO notification_channels(name, kind, config, enabled, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (name.strip(), kind, json.dumps(clean, ensure_ascii=False), int(bool(enabled)), now, now),
        )
        row = self.get_row(new_id)
        assert row is not None
        return public_channel(row)

    def update_channel(
        self,
        channel_id: int,
        *,
        name: Optional[str] = None,
        config: Optional[dict] = None,
        enabled: Optional[bool] = None,
    ) -> dict:
        row = self.get_row(channel_id)
        if row is None:
            raise KeyError(channel_id)
        kind = row["kind"]
        old_cfg = json.loads(row.get("config") or "{}")
        if config is not None:
            merged = merge_config(kind, old_cfg, config)
            new_cfg = validate_config(kind, merged)
        else:
            new_cfg = old_cfg
        self.db.execute(
            "UPDATE notification_channels SET name=?, config=?, enabled=?, updated_at=? WHERE id=?",
            (
                (name or row["name"]).strip(),
                json.dumps(new_cfg, ensure_ascii=False),
                int(bool(row["enabled"]) if enabled is None else bool(enabled)),
                now_ms(),
                channel_id,
            ),
        )
        updated = self.get_row(channel_id)
        assert updated is not None
        return public_channel(updated)

    def delete_channel(self, channel_id: int) -> bool:
        if self.get_row(channel_id) is None:
            return False
        self.db.execute("DELETE FROM notification_channels WHERE id = ?", (channel_id,))
        return True

    # --------------------------------------------------------------- dispatch
    async def dispatch(self, channel_id: int, title: str, body: str) -> dict:
        row = self.get_row(channel_id)
        if row is None:
            raise KeyError(channel_id)
        return await self.dispatch_row(row, title, body)

    async def dispatch_row(self, row: dict, title: str, body: str) -> dict:
        kind = row["kind"]
        config = json.loads(row.get("config") or "{}")
        try:
            method, url, payload, headers = build_request(kind, config, title, body)
            await ensure_safe_url_async(url, allow_private=self.allow_private)
            async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=False) as client:
                resp = await client.request(method, url, json=payload, headers=headers)
            ok = 200 <= resp.status_code < 300
            detail = resp.text[:300] if resp.text else ""
            result = {
                "ok": ok,
                "status_code": resp.status_code,
                "error": None if ok else f"HTTP {resp.status_code}: {detail}",
            }
        except (httpx.HTTPError, ValueError, NotificationError) as exc:
            result = {"ok": False, "status_code": None, "error": f"{type(exc).__name__}: {exc}"}

        self.db.execute(
            "UPDATE notification_channels SET last_status=?, last_error=?, last_sent_at=? WHERE id=?",
            ("ok" if result["ok"] else "error", result.get("error"), now_ms(), row["id"]),
        )
        return result

    async def notify_event(
        self,
        event: str,
        title: str,
        body: str,
        *,
        channel_ids: Optional[list[int]] = None,
    ) -> list[dict]:
        """Dispatch to every enabled channel that subscribes to ``event``.

        ``channel_ids`` pins the destination instead of broadcasting:

        * ``None``/empty → all enabled channels whose event flag allows it
          (``notify_sms`` for ``sms``, ``notify_call`` for ``call``,
          ``notify_keepalive`` otherwise). A flag missing from an older row
          counts as *enabled*.
        * a non-empty list → exactly those channels, **in the given order**, as
          long as they are ``enabled = 1``. An explicitly targeted channel is
          delivered to even when its ``notify_keepalive`` flag is off: targeting
          is a per-task opt-in and the user who picked the channel wants it.
          Disabled channels are still skipped, and ids that no longer exist are
          reported as failures so the run is not silently "ok".
        """
        # ``call`` alerts about a ringing handset, so it is urgent by nature;
        # every other event class keeps the keep-alive flag.
        flag = {"sms": "notify_sms", "call": "notify_call"}.get(event, "notify_keepalive")
        wanted = [int(c) for c in (channel_ids or []) if int(c) > 0]
        results: list[dict] = []
        if not wanted:
            for row in self.db.query("SELECT * FROM notification_channels WHERE enabled = 1 ORDER BY id"):
                cfg = json.loads(row.get("config") or "{}")
                if not cfg.get(flag, True):
                    continue
                res = await self.dispatch_row(row, title, body)
                results.append({"channel_id": row["id"], "name": row["name"], "kind": row["kind"], **res})
            return results

        # Keep the caller's order: ids in (…) has no ORDER BY guarantee.
        by_id = {
            int(row["id"]): row
            for row in self.db.query(
                f"SELECT * FROM notification_channels WHERE id IN ({','.join('?' for _ in wanted)})",
                wanted,
            )
        }
        for channel_id in wanted:
            row = by_id.get(channel_id)
            if row is None:
                results.append({
                    "channel_id": channel_id,
                    "name": f"#{channel_id}",
                    "kind": "",
                    "ok": False,
                    "status_code": None,
                    "error": "通知渠道不存在（可能已被删除）",
                })
                continue
            if not row["enabled"]:
                results.append({
                    "channel_id": channel_id,
                    "name": row["name"],
                    "kind": row["kind"],
                    "ok": False,
                    "status_code": None,
                    "error": "通知渠道已停用",
                })
                continue
            res = await self.dispatch_row(row, title, body)
            results.append({"channel_id": row["id"], "name": row["name"], "kind": row["kind"], **res})
        return results
