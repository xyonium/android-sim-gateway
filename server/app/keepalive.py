"""Keep-alive (保号) jobs: CRUD, scheduling metadata and execution engine.

Four task types share one table and one scheduler.

Phone-bound types (``sms`` / ``micro_data`` / ``call``) all run the same
:meth:`KeepaliveService._execute_sim_action` pipeline under ``sim_lock``:

1. resolve the *keep* profile (explicit ``keep_iccid`` or the slot's current
   enabled profile),
2. switch to it via ``enable_profile`` + short settle delay,
3. run the type-specific RPC — ``send_sms`` **or** ``micro_data_ping`` **or**
   ``dial_hangup``,
4. (optional) switch back to the previous profile,
5. record a ``keepalive_runs`` row + an ``audit_events`` row.

``reminder`` (仅通知提醒) — the card lives *outside* this phone (another handset,
a drawer), so a run only pushes a notification containing the user's operation
guide: no ``sim_lock``, no agent RPC, no SIM slot, no eSIM profile.

Type-specific parameters (probe URL, ring duration) live in the nullable
``action_config`` JSON column so adding a fifth type never needs a migration.

Every step is appended to the run ``detail`` log so the WebUI can show exactly
what happened, including when the agent went offline mid-run.

Scheduling invariant
--------------------
A ``scheduled`` run always lands in one of two states:

* success → ``next_run_at = now + interval``;
* failure → ``next_run_at = now + min(interval, RETRY_MS)`` so one transient
  network blip can never push an 800-day keep-alive out by 800 days.

A ``manual`` run never pushes a long-term schedule out: a failed test leaves
``next_run_at`` exactly where it was.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import datetime
from typing import Awaitable, Callable, Optional

from .db import Database, now_ms
from .schemas import DEFAULT_PING_URL, PING_TIMEOUT_MS
from .ws_hub import COMMAND_TIMEOUTS, AgentError, AgentOffline, AgentTimeout, ConnectionHub

log = logging.getLogger("asgw.keepalive")

#: Every supported task type (PROTOCOL.md: phone-bound vs. notification-only).
TASK_TYPES = ("sms", "reminder", "micro_data", "call")

#: Types that drive the phone: they take ``sim_lock``, need a live agent and a
#: SIM slot. The one type not listed here (``reminder``) must work offline.
SIM_TASK_TYPES = ("sms", "micro_data", "call")

#: Upper bound for the automatic retry after a *scheduled* run failed. One hour
#: of patience beats waiting another full interval (up to 800 days!).
RETRY_MS = 3_600_000

#: Default ring duration for ``call`` tasks (PROTOCOL.md clamps 3–30 s).
DEFAULT_RING_SECS = 8
MIN_RING_SECS = 3
MAX_RING_SECS = 30

#: Appended to the run error when the phone could not be put back.
RESTORE_FAILED_NOTE = "⚠️ 卡可能停留在保号卡"

NO_REMINDER_CHANNEL_ERROR = (
    "未找到已启用的通知渠道，请先在「通知渠道」中添加并启用（如 Telegram）"
)


FIELDS = (
    "name",
    "enabled",
    "interval_ms",
    "task_type",
    "sim_label",
    "channel_ids",
    "slot_index",
    "se_index",
    "iccid",
    "keep_iccid",
    "to_address",
    "message",
    "restore_previous",
    "last_run_at",
    "last_status",
    "last_error",
    "next_run_at",
    "run_count",
    "created_at",
    "updated_at",
    "action_config",
)

#: Short human labels used in audit messages and run detail lines.
TYPE_LABELS = {
    "sms": "保号短信",
    "reminder": "保号提醒",
    "micro_data": "微流量探测",
    "call": "短拨号振铃",
}

#: Title of the "run finished" push notification, per type.
TYPE_NOTIFY_TITLES = {
    "sms": ("保号成功", "保号失败"),
    "micro_data": ("微流量保号成功", "微流量保号失败"),
    "call": ("短拨号保号成功", "短拨号保号失败"),
}


def task_type_of(row: dict) -> str:
    """Stored type, tolerant of legacy/NULL rows (they are all ``sms``)."""
    return (row.get("task_type") or "sms").strip() or "sms"


def is_sim_task(row: dict) -> bool:
    """True when the task mutates the SIM (needs the lock / a live agent)."""
    return task_type_of(row) in SIM_TASK_TYPES


def parse_action_config(raw) -> dict:
    """Decode the ``action_config`` column into a plain dict.

    Tolerates every historical shape (``NULL``, ``""``, a JSON string, an
    already-decoded dict) and never raises: a corrupt value degrades to ``{}``
    so one bad row cannot break the whole task list.
    """
    if raw is None or raw == "":
        return {}
    value = raw
    if isinstance(raw, (str, bytes)):
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
    if not isinstance(value, dict):
        return {}
    return dict(value)


def dump_action_config(config: Optional[dict]) -> Optional[str]:
    """Encode type-specific parameters; an empty/none config → ``NULL``."""
    if not config:
        return None
    clean = {k: v for k, v in config.items() if v is not None}
    return json.dumps(clean, ensure_ascii=False) if clean else None


def ping_url_of(row: dict) -> str:
    """Probe URL of a ``micro_data`` task (defaults to the gstatic 204)."""
    url = str(parse_action_config(row.get("action_config")).get("url") or "").strip()
    return url or DEFAULT_PING_URL


def ring_secs_of(row: dict) -> int:
    """Ring duration of a ``call`` task, clamped to the protocol range."""
    raw = parse_action_config(row.get("action_config")).get("ring_secs", DEFAULT_RING_SECS)
    try:
        secs = int(raw)
    except (TypeError, ValueError):
        secs = DEFAULT_RING_SECS
    return max(MIN_RING_SECS, min(MAX_RING_SECS, secs))


def ping_timeout_of(row: dict) -> int:
    """Probe HTTP timeout in ms (bounded so it always fits the RPC deadline)."""
    raw = parse_action_config(row.get("action_config")).get("timeout_ms", PING_TIMEOUT_MS)
    try:
        timeout = int(raw)
    except (TypeError, ValueError):
        timeout = PING_TIMEOUT_MS
    return max(1_000, min(120_000, timeout))


def next_run_after_finish(
    now: int,
    interval_ms: int,
    *,
    finish: str,
    trigger: str,
    enabled: bool,
    current_next_run_at: Optional[int],
) -> Optional[int]:
    """When the next run should happen, given how this one ended.

    * disabled task → ``None`` (nothing is due);
    * succeeded → ``now + interval`` (the keep-alive is fresh again);
    * failed scheduled run → ``now + min(interval, 1h)``: a transient network
      blip must never postpone an 800-day task by another 800 days;
    * failed *manual* run → keep the stored schedule untouched (a failed test
      is not evidence that the card stopped working).
    """
    if not enabled:
        return None
    interval_ms = max(0, int(interval_ms or 0))
    if finish == "ok":
        return now + interval_ms
    if trigger == "manual":
        return current_next_run_at if current_next_run_at is not None else now + interval_ms
    return now + min(interval_ms, RETRY_MS)


def retry_detail(interval_ms: int, now: int) -> str:
    """Human explanation of a scheduled-run retry, with the concrete ETA."""
    retry_ms = min(max(0, int(interval_ms or 0)), RETRY_MS)
    minutes = max(1, retry_ms // 60_000)
    try:
        eta = datetime.fromtimestamp((now + retry_ms) / 1000).strftime("%m-%d %H:%M")
        return f"定时任务失败，将在 {minutes} 分钟后自动重试（约 {eta}）"
    except (OverflowError, OSError, ValueError):  # pragma: no cover - exotic clocks
        return f"定时任务失败，将在 {minutes} 分钟后自动重试"


def parse_channel_ids(raw) -> list[int]:
    """Decode the ``channel_ids`` column (JSON list) into a clean int list."""
    if raw is None or raw == "":
        return []
    values = raw
    if isinstance(raw, str):
        try:
            values = json.loads(raw)
        except (TypeError, ValueError):
            return []
    if not isinstance(values, (list, tuple)):
        return []
    out: list[int] = []
    for item in values:
        try:
            cid = int(item)
        except (TypeError, ValueError):
            continue
        if cid > 0 and cid not in out:
            out.append(cid)
    return out


def dump_channel_ids(values) -> Optional[str]:
    """Encode channel ids for storage; empty/None → ``NULL`` (= all channels)."""
    ids = parse_channel_ids(list(values) if isinstance(values, (list, tuple, set)) else values)
    return json.dumps(ids) if ids else None


def interval_text(row: dict) -> str:
    interval_ms = int(row.get("interval_ms") or 0)
    days = interval_ms // 86_400_000
    hours = (interval_ms % 86_400_000) // 3_600_000
    return " ".join(x for x in (f"{days}天" if days else "", f"{hours}小时" if hours else "") if x)


def _default_name(data: dict) -> str:
    days = int(data.get("interval_days") or 0)
    hours = int(data.get("interval_hours") or 0)
    every = " ".join(x for x in (f"{days}天" if days else "", f"{hours}小时" if hours else "") if x) or "?"
    task_type = data.get("task_type") or "sms"
    if task_type == "reminder":
        label = (data.get("sim_label") or "").strip() or "保号提醒"
        return f"{label} · 每 {every}"
    suffix = {"micro_data": "微流量保号", "call": "短拨号保号"}.get(task_type, "保号")
    return f"SIM{int(data.get('slot_index') or 0) + 1} {suffix} · 每 {every}"


def reminder_body(row: dict) -> str:
    """The notification body for a ``reminder`` task (multi-line guide kept)."""
    lines = []
    label = (row.get("sim_label") or "").strip()
    if label:
        lines.append(f"目标卡：{label}")
    lines.append(f"周期：每 {interval_text(row)}")
    lines.append("操作指南：")
    lines.append(str(row.get("message") or ""))
    return "\n".join(lines)


def public_task(row: dict, active_runs: Optional[set[int]] = None) -> dict:
    task_type = task_type_of(row)
    slot_index = row.get("slot_index")
    if task_type == "reminder":
        # A reminder is not bound to a slot: never report a made-up SIM number.
        slot_index = None
    elif slot_index is None:
        slot_index = 0
    return {
        "id": row["id"],
        "name": row["name"],
        "task_type": task_type,
        "enabled": bool(row["enabled"]),
        "interval_days": int(row["interval_ms"]) // 86_400_000,
        "interval_hours": (int(row["interval_ms"]) % 86_400_000) // 3_600_000,
        "interval_ms": int(row["interval_ms"]),
        "sim_label": row.get("sim_label"),
        "channel_ids": parse_channel_ids(row.get("channel_ids")),
        "slot_index": slot_index,
        "se_index": row.get("se_index"),
        "keep_iccid": row.get("keep_iccid") or row.get("iccid"),
        "iccid": row.get("keep_iccid") or row.get("iccid"),
        "to": row.get("to_address") or "",
        "message": row["message"],
        "restore_previous": bool(row["restore_previous"]),
        # Type-specific parameters, always present so the WebUI never has to
        # branch on the raw JSON column.
        "ping_url": ping_url_of(row) if task_type == "micro_data" else None,
        "ring_secs": ring_secs_of(row) if task_type == "call" else None,
        "last_run_at": row.get("last_run_at"),
        "last_status": row.get("last_status"),
        "last_error": row.get("last_error"),
        "next_run_at": row.get("next_run_at"),
        "run_count": int(row.get("run_count") or 0),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "running": row["id"] in (active_runs or ()),
    }



class KeepaliveBusy(RuntimeError):
    pass


class KeepaliveService:
    def __init__(
        self,
        db: Database,
        hub: ConnectionHub,
        *,
        switch_settle_secs: float = 2.0,
        run_timeout_secs: float = 240.0,
        live_service=None,
        notifier=None,
        clock: Callable[[], int] = now_ms,
    ) -> None:
        self.db = db
        self.hub = hub
        self.switch_settle_secs = switch_settle_secs
        self.run_timeout_secs = run_timeout_secs
        self.live = live_service
        self.notifier = notifier
        self.clock = clock
        self._tasks: dict[int, asyncio.Task] = {}
        self._wake = asyncio.Event()
        # Task ids currently executing. Instance state (not a module global) so
        # two apps in one process can never see each other's runs.
        self.active_runs: set[int] = set()

    @property
    def ACTIVE_RUNS(self) -> set[int]:  # noqa: N802 - back-compat alias
        """Alias kept for older callers/tests; same live set as ``active_runs``."""
        return self.active_runs

    def _public(self, row: dict) -> dict:
        return public_task(row, self.active_runs)

    # ------------------------------------------------------------------- CRUD
    def list_tasks(self, include_disabled: bool = True) -> list[dict]:
        sql = "SELECT * FROM keepalive_tasks"
        if not include_disabled:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY id"
        return [self._public(r) for r in self.db.query(sql)]


    def get_row(self, task_id: int) -> Optional[dict]:
        return self.db.query_one("SELECT * FROM keepalive_tasks WHERE id = ?", (task_id,))

    def create_task(self, data: dict) -> dict:
        now = self.clock()
        interval_ms = int(data["interval_ms"])
        task_type = (data.get("task_type") or "sms").strip() or "sms"
        if task_type not in TASK_TYPES:
            raise ValueError(f"不支持的保号类型: {task_type}")
        keep_iccid = data.get("keep_iccid") or data.get("iccid")
        action_config = self._action_config_for(task_type, data, None)
        if task_type == "reminder":
            # A reminder stays unbound: no slot, no profile, no recipient.
            keep_iccid = None
            slot_index = None
            to_address = ""
            sim_label = (data.get("sim_label") or "").strip() or None
            channel_ids = dump_channel_ids(data.get("channel_ids"))
            se_index = None
        else:
            to_address = str(data.get("to") or "").strip()
            # ``call`` dials it, ``sms`` texts it; micro_data has no recipient.
            if not to_address and task_type in ("sms", "call"):
                raise ValueError("拨打号码不能为空" if task_type == "call" else "收件人号码不能为空")
            slot_index = int(data.get("slot_index") if data.get("slot_index") is not None else 0)
            sim_label = None
            channel_ids = None
            se_index = data.get("se_index")
        next_run = now + interval_ms
        if data.get("start_now"):
            next_run = now
        message = str(data.get("message") or "").strip()
        if task_type == "sms" and not message:
            raise ValueError("保号短信内容不能为空")
        if task_type == "reminder" and not message:
            raise ValueError("保号操作指南不能为空")
        new_id = self.db.execute(
            "INSERT INTO keepalive_tasks"
            "(name, enabled, interval_ms, task_type, sim_label, channel_ids, slot_index, se_index,"
            " iccid, keep_iccid, to_address, message, restore_previous, next_run_at, created_at,"
            " updated_at, action_config)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                (data.get("name") or "").strip() or _default_name({**data, "task_type": task_type}),
                int(bool(data.get("enabled", True))),
                interval_ms,
                task_type,
                sim_label,
                channel_ids,
                slot_index,
                se_index,
                keep_iccid,
                keep_iccid,
                to_address,
                message,
                int(bool(data.get("restore_previous", True))),
                next_run if data.get("enabled", True) else None,
                now,
                now,
                action_config,
            ),
        )
        if data.get("start_now"):
            self.wake()
        row = self.get_row(new_id)
        assert row is not None
        return self._public(row)

    @staticmethod
    def _action_config_for(
        task_type: str, changes: dict, existing: Optional[dict]
    ) -> Optional[str]:
        """Type-specific parameters as a JSON string (``None`` for sms/reminder).

        Unknown keys already stored for this type are preserved, so a value the
        API does not understand yet survives an edit from an older WebUI.
        """
        base = dict(parse_action_config((existing or {}).get("action_config")))
        if task_type == "micro_data":
            url = changes.get("ping_url")
            if url is None:
                url = base.get("url") or DEFAULT_PING_URL
            base.update({"url": str(url).strip() or DEFAULT_PING_URL,
                         "timeout_ms": ping_timeout_of({"action_config": json.dumps(base)})})
        elif task_type == "call":
            ring = changes.get("ring_secs")
            if ring is None:
                ring = base.get("ring_secs", DEFAULT_RING_SECS)
            try:
                ring = int(ring)
            except (TypeError, ValueError):
                raise ValueError("响铃秒数必须是整数") from None
            if not (MIN_RING_SECS <= ring <= MAX_RING_SECS):
                raise ValueError(f"响铃秒数需在 {MIN_RING_SECS}–{MAX_RING_SECS} 秒之间")
            base.update({"ring_secs": ring})
        else:
            return None
        return dump_action_config(base)

    def update_task(self, task_id: int, changes: dict) -> dict:
        row = self.get_row(task_id)
        if row is None:
            raise KeyError(task_id)
        previous_type = task_type_of(row)
        interval_ms = int(row["interval_ms"])
        interval_changed = False
        if changes.get("interval_days") is not None or changes.get("interval_hours") is not None:
            days = changes.get("interval_days", int(row["interval_ms"]) // 86_400_000)
            hours = changes.get("interval_hours", (int(row["interval_ms"]) % 86_400_000) // 3_600_000)
            interval_ms = (days * 86400 + hours * 3600) * 1000
            if interval_ms < 60_000:
                raise ValueError("保号间隔至少 1 分钟")
            interval_changed = interval_ms != int(row["interval_ms"])
        enabled = bool(row["enabled"]) if changes.get("enabled") is None else bool(changes["enabled"])

        # --- type switch ---------------------------------------------------
        task_type = (changes.get("task_type") or task_type_of(row)).strip() or "sms"
        if task_type not in TASK_TYPES:
            raise ValueError(f"不支持的保号类型: {task_type}")

        keep_iccid = row.get("keep_iccid")
        if changes.get("keep_iccid") is not None:
            keep_iccid = changes["keep_iccid"].strip() or keep_iccid
        if changes.get("message") is not None:
            message = str(changes["message"]).strip()  # keep inner newlines
            if not message:
                raise ValueError("保号操作指南/短信内容不能为空")
        else:
            message = row["message"]
        # A type switch is an explicit edit: its parameters come from the
        # request (or the type default), never from the previous type's blob.
        action_config = self._action_config_for(
            task_type, changes, row if task_type == previous_type else None
        )

        if task_type == "reminder":
            slot_index = None
            se_index = None
            to_address = ""
            sim_label = (
                changes["sim_label"].strip() or None
                if changes.get("sim_label") is not None
                else row.get("sim_label")
            )
            # "channel_ids" present (even empty/None) = set the target list;
            # absent = keep whatever the task already had.
            if "channel_ids" in changes:
                channel_ids = dump_channel_ids(changes.get("channel_ids"))
            else:
                channel_ids = row.get("channel_ids")
            if previous_type != "reminder":
                # leaving sms mode: forget the phone binding entirely
                keep_iccid = None
        else:
            slot_index = int(
                changes.get("slot_index")
                if changes.get("slot_index") is not None
                else (row.get("slot_index") or 0)
            )
            se_index = changes["se_index"] if changes.get("se_index") is not None else row.get("se_index")
            # Switching back re-validates the stored/changed recipient. A
            # micro_data probe needs none, and an omitted ``to`` must not wipe
            # the stored number (that is why this is not `changes["to"].strip()`).
            to_address = (
                changes["to"].strip() if changes.get("to") is not None else (row.get("to_address") or "")
            )
            if not to_address and task_type in ("sms", "call"):
                raise ValueError("拨打号码不能为空" if task_type == "call" else "收件人号码不能为空")
            sim_label = None
            channel_ids = None
        if task_type == "sms" and not message:
            raise ValueError("保号短信内容不能为空")
        if task_type == "reminder" and not message:
            raise ValueError("保号操作指南不能为空")

        now = self.clock()
        next_run = row.get("next_run_at")
        if changes.get("enabled") is not None:
            next_run = now + interval_ms if enabled else None
        elif interval_changed:
            # A new interval must take effect immediately — otherwise the task
            # keeps the schedule computed from the *old* interval.
            next_run = now + interval_ms if enabled else None
        elif enabled and next_run is None:
            next_run = now + interval_ms

        self.db.execute(
            "UPDATE keepalive_tasks SET name=?, enabled=?, interval_ms=?, task_type=?, sim_label=?,"
            " channel_ids=?, slot_index=?, se_index=?, iccid=?, keep_iccid=?, to_address=?, message=?,"
            " restore_previous=?, next_run_at=?, updated_at=?, action_config=? WHERE id=?",
            (
                (changes.get("name") or row["name"]).strip(),
                int(enabled),
                interval_ms,
                task_type,
                sim_label,
                channel_ids,
                slot_index,
                se_index,
                keep_iccid,
                keep_iccid,
                to_address,
                message,
                int(bool(changes.get("restore_previous", bool(row["restore_previous"])))),
                next_run,
                now,
                action_config,
                task_id,
            ),
        )
        self.wake()
        updated = self.get_row(task_id)
        assert updated is not None
        return self._public(updated)

    def delete_task(self, task_id: int) -> bool:
        if self.get_row(task_id) is None:
            return False
        self.db.execute("DELETE FROM keepalive_runs WHERE task_id = ?", (task_id,))
        self.db.execute("DELETE FROM keepalive_tasks WHERE id = ?", (task_id,))
        return True

    def history(self, task_id: int, limit: int = 20) -> list[dict]:
        return self.db.query(
            "SELECT * FROM keepalive_runs WHERE task_id = ? ORDER BY started_at DESC LIMIT ?",
            (task_id, limit),
        )

    # -------------------------------------------------------------- execution
    def _audit(self, **kw) -> None:
        if self.live is not None:
            self.live.audit(**kw)
            return
        self.db.execute(
            "INSERT INTO audit_events(ts, category, action, status, slot_index, se_index, iccid,"
            " message, detail, actor, related_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                kw.get("ts") or self.clock(),
                kw["category"],
                kw["action"],
                kw.get("status", "ok"),
                kw.get("slot_index"),
                kw.get("se_index"),
                kw.get("iccid"),
                kw.get("message"),
                kw.get("detail"),
                kw.get("actor", "scheduler"),
                kw.get("related_id"),
            ),
        )

    def _start_run(self, task_id: int, trigger: str) -> int:
        return self.db.execute(
            "INSERT INTO keepalive_runs(task_id, started_at, status, trigger) VALUES (?,?,?,?)",
            (task_id, self.clock(), "running", trigger),
        )

    def _finish_run(self, run_id: int, status: str, detail: list[str], error: Optional[str]) -> None:
        self.db.execute(
            "UPDATE keepalive_runs SET finished_at=?, status=?, detail=?, error=? WHERE id=?",
            (self.clock(), status, json.dumps(detail, ensure_ascii=False), error, run_id),
        )

    async def _list_slot_profiles(self, slot: int) -> list[dict]:
        """One ``list_profiles`` round-trip, flattened across SEs."""
        data = await self.hub.send_command("list_profiles", {"slot_index": slot})
        if self.live is not None:
            try:
                self.live.cache_profiles(
                    slot,
                    {
                        "slot_index": int(data.get("slot_index", slot)),
                        "is_estk_dual_se": bool(data.get("is_estk_dual_se")),
                        "ses": data.get("ses") or [],
                    },
                )
            except Exception:  # pragma: no cover - cache is best effort
                log.exception("failed to cache profiles during keepalive")
        profiles = []
        for se in data.get("ses") or []:
            for prof in se.get("profiles") or []:
                profiles.append({**prof, "se_index": se.get("se_index", 0)})
        return profiles

    @staticmethod
    def _enabled_of(profiles: list[dict]) -> Optional[dict]:
        for prof in profiles:
            if str(prof.get("state", "")).lower() == "enabled":
                return prof
        return None

    def _resolve_keep_profile(self, task: dict, profiles: list[dict], detail: list[str]) -> dict:
        slot = int(task["slot_index"])
        wanted = (task.get("keep_iccid") or "").strip()
        if wanted:
            for prof in profiles:
                if prof.get("iccid") == wanted:
                    detail.append(f"目标保号卡已定位: {wanted} (SE{prof['se_index']})")
                    return prof
            raise AgentError(f"未在卡槽 {slot + 1} 找到 ICCID {wanted}")
        enabled = self._enabled_of(profiles)
        if enabled is not None:
            detail.append(f"未指定保号卡，使用当前启用中的配置: {enabled.get('iccid')}")
            return enabled
        if task.get("iccid"):
            return {"iccid": task["iccid"], "se_index": task.get("se_index") or 0, "state": "unknown"}
        raise AgentError("该卡槽没有可用的 eSIM 配置")

    def _apply_switch(self, slot: int, se_index: int, iccid: str) -> None:
        """Centralised post-switch bookkeeping (DB cache + live slot snapshot)."""
        if self.live is not None:
            try:
                self.live.sync_enabled_state(slot, se_index, iccid)
            except Exception:  # pragma: no cover - defensive
                log.exception("failed to sync enabled state")

    async def execute(self, task_id: int, trigger: str = "manual") -> dict:
        """Run one keep-alive cycle synchronously; returns the run record."""
        task = self.get_row(task_id)
        if task is None:
            raise KeyError(task_id)
        if task_id in self.active_runs:
            raise KeepaliveBusy("该保号任务正在执行中")
        self.active_runs.add(task_id)
        try:
            if task_type_of(task) == "reminder":
                summary = await self._execute_reminder(task, trigger)
            else:
                summary = await self._execute_sim_action(task, trigger)
        finally:
            self.active_runs.discard(task_id)
        if self.live is not None:
            self.live.broadcast_soon("audit", {"event": "keepalive_run", "run": summary})
            self.live.broadcast_soon("keepalive", {"event": "run_finished", "run": summary})
        return summary

    def _record_run(
        self,
        task: dict,
        run_id: int,
        finish: str,
        detail: list[str],
        error: Optional[str],
        *,
        audit_action: str,
        audit_message: str,
        slot_index: Optional[int],
        trigger: str,
        iccid: Optional[str] = None,
        actor: Optional[str] = None,
    ) -> dict:
        """Shared run bookkeeping: run row, task counters, audit, summary."""
        task_id = int(task["id"])
        now = self.clock()
        self._finish_run(run_id, finish, detail, error)
        row = self.get_row(task_id) or {}
        interval = int(row.get("interval_ms") or 0)
        enabled = bool(row.get("enabled"))
        # The schedule after this run — see ``next_run_after_finish``. A failed
        # *scheduled* run retries in an hour instead of a full interval (an
        # 800-day task must not wait 800 more days for a network blip), while a
        # failed *manual* test leaves the long-term schedule exactly as it was.
        next_run = next_run_after_finish(
            now,
            interval,
            finish=finish,
            trigger=trigger,
            enabled=enabled,
            current_next_run_at=row.get("next_run_at"),
        )
        if finish != "ok" and trigger != "manual" and enabled:
            retry_line = retry_detail(interval, now)
            detail.append(retry_line)
            # Keep the persisted run log in sync with the returned summary.
            self._finish_run(run_id, finish, detail, error)
        self.db.execute(
            "UPDATE keepalive_tasks SET last_run_at=?, last_status=?, last_error=?, next_run_at=?,"
            " run_count=run_count+1, updated_at=? WHERE id=?",
            (now, finish, error, next_run, now, task_id),
        )
        self._audit(
            category="keepalive",
            action=audit_action,
            status=finish,
            slot_index=slot_index,
            iccid=iccid,
            message=error or audit_message,
            detail=json.dumps(detail, ensure_ascii=False),
            related_id=run_id,
            actor=actor or ("scheduler" if trigger != "manual" else "webui"),
        )
        return {
            "run_id": run_id,
            "task_id": task_id,
            "status": finish,
            "error": error,
            "detail": detail,
            "task": self._public(self.get_row(task_id) or {**task, "run_count": 0}),
        }

    async def _execute_reminder(self, task: dict, trigger: str = "manual") -> dict:
        """Push the operation guide to the notification channels.

        Deliberately touches *nothing* on the phone: no ``sim_lock``, no agent
        presence check, no eSIM/SMS RPC. It must work while the phone is
        offline or mid-switch, because the card is not expected to be here.
        """
        task_id = int(task["id"])
        run_id = self._start_run(task_id, trigger)
        detail: list[str] = []
        channel_ids = parse_channel_ids(task.get("channel_ids"))
        title = f"保号提醒：{task['name']}"
        body = reminder_body(task)
        status = "failed"
        error: Optional[str] = None
        results: list[dict] = []
        detail.append(f"周期：每 {interval_text(task)}")
        if task.get("sim_label"):
            detail.append(f"目标卡：{task['sim_label']}")
        if self.notifier is None:
            error = NO_REMINDER_CHANNEL_ERROR
            detail.append(f"失败: {error}")
        else:
            try:
                results = await self.notifier.notify_event(
                    "keepalive", title, body, channel_ids=channel_ids or None
                )
            except Exception as exc:  # pragma: no cover - defensive
                log.exception("reminder notification crashed")
                error = f"{type(exc).__name__}: {exc}"
                results = []
            if channel_ids:
                names = {int(r.get("channel_id") or 0): r.get("name") for r in results}
                detail.insert(0, "推送渠道：" + "、".join(f"{names.get(c) or '#' + str(c)}" for c in channel_ids))
            else:
                detail.insert(0, "推送渠道：全部已启用并订阅保号通知的渠道")
            for res in results:
                ok = bool(res.get("ok"))
                name = res.get("name") or f"#{res.get('channel_id')}"
                detail.append(
                    f"渠道 {name}: {'已推送' if ok else '失败 - ' + str(res.get('error') or '未知错误')}"
                )
            ok_results = [r for r in results if r.get("ok")]
            failed = [r for r in results if not r.get("ok")]
            if not results:
                error = NO_REMINDER_CHANNEL_ERROR
                detail.append(f"失败: {error}")
            elif ok_results:
                status = "ok"
                if failed:
                    error = "；".join(
                        f"{r.get('name') or r.get('channel_id')}: {r.get('error') or '推送失败'}" for r in failed
                    )
                    detail.append(f"部分渠道推送失败: {error}")
            else:
                error = "；".join(
                    f"{r.get('name') or r.get('channel_id')}: {r.get('error') or '推送失败'}" for r in failed
                ) or "所有通知渠道推送失败"
                detail.append(f"失败: {error}")

        finish = "ok" if status == "ok" else "failed"
        sent_names = "、".join(str(r.get("name") or r.get("channel_id")) for r in results if r.get("ok"))
        if finish == "ok":
            audit_message = f"保号提醒已推送（{sent_names}）" + (f"；部分失败: {error}" if error else "")
        else:
            audit_message = error or "保号提醒推送失败"
        summary = self._record_run(
            task,
            run_id,
            finish,
            detail,
            error,
            audit_action="reminder" if trigger == "manual" else "scheduled_reminder",
            audit_message=audit_message,
            # A reminder has no slot and no eSIM profile by design.
            slot_index=None,
            trigger=trigger,
        )
        summary["notifications"] = results
        # NOTE: no trailing "保号成功/失败" notification — the guide above *is*
        # the notification; a second push would duplicate every reminder.
        return summary

    async def _execute_sim_action(self, task: dict, trigger: str = "manual") -> dict:
        """One phone-bound keep-alive run (``sms`` / ``micro_data`` / ``call``).

        All three share the same shape — resolve → switch → settle → act on the
        keep card → optionally restore — and only differ in the middle RPC,
        which :meth:`_perform_action` picks from the task type.
        """
        task_id = int(task["id"])
        task_type = task_type_of(task)
        run_id = self._start_run(task_id, trigger)
        detail: list[str] = []
        status = "failed"
        error: Optional[str] = None
        slot = int(task["slot_index"] or 0)
        # Tracks the profile the phone is believed to be on, so a timeout mid
        # run can still try to put the original SIM back.
        plan: dict = {"slot": slot, "target": None, "previous": None, "switched": False}
        sim_lock = getattr(self.hub, "sim_lock", None)
        # Serialise with manual switches / downloads so two SIM mutations never
        # interleave; scheduled runs may wait, manual calls are rejected by the
        # API layer before reaching here.
        if sim_lock is not None:
            await sim_lock.acquire()
        try:
            status, error = await asyncio.wait_for(
                self._run_steps(task, detail, plan), timeout=self.run_timeout_secs
            )
        except asyncio.TimeoutError:
            error = f"保号流程超时（>{self.run_timeout_secs:g}s）"
            detail.append(error)
            if plan.get("switched") and task.get("restore_previous") and plan.get("previous"):
                detail.extend(await self._restore_after_timeout(plan))
        except (AgentOffline, AgentTimeout, AgentError) as exc:
            error = str(exc)
            detail.append(f"失败: {exc}")
        except Exception as exc:  # pragma: no cover - defensive
            log.exception("keepalive run crashed")
            error = f"{type(exc).__name__}: {exc}"
            detail.append(f"异常: {error}")
        finally:
            if sim_lock is not None and sim_lock.locked():
                sim_lock.release()
        finish = "ok" if status == "ok" else "failed"
        summary = self._record_run(
            task,
            run_id,
            finish,
            detail,
            error,
            audit_action="run" if trigger == "manual" else "scheduled_run",
            audit_message=self._success_message(task, task_type),
            slot_index=slot,
            trigger=trigger,
            iccid=(self.get_row(task_id) or {}).get("keep_iccid"),
        )
        if self.notifier is not None:
            ok_title, fail_title = TYPE_NOTIFY_TITLES.get(task_type, TYPE_NOTIFY_TITLES["sms"])
            if finish == "ok":
                body = self._success_message(task, task_type)
            else:
                body = error or f"{TYPE_LABELS.get(task_type, '保号')}失败"
            title = ok_title if finish == "ok" else fail_title
            summary["notifications"] = await self.notifier.notify_event(
                "keepalive", f"{title}：{task['name']}", body
            )
        return summary

    @staticmethod
    def _success_message(task: dict, task_type: str) -> str:
        """One-line, human-readable description of a successful run."""
        to = str(task.get("to_address") or "")
        if task_type == "micro_data":
            return f"微流量探测已完成（{ping_url_of(task)}）"
        if task_type == "call":
            return f"短拨号振铃已完成：{to}（{ring_secs_of(task)}s 后自动挂断）"
        return f"保号短信已发送至 {to}"

    async def _restore_after_timeout(self, plan: dict) -> list[str]:
        """Best effort: put the previous profile back after a timed-out run.

        The keep-alive timeout cancels ``_run_steps``, so without this the phone
        is left sitting on the keep card with no network for its owner.
        """
        previous = plan.get("previous") or {}
        iccid = previous.get("iccid")
        if not iccid:
            return []
        slot = int(plan.get("slot", 0))
        se_index = int(previous.get("se_index", 0) or 0)
        lines = [f"超时后尝试恢复原配置 {iccid} (SE{se_index})"]
        try:
            res = await asyncio.wait_for(
                self.hub.send_command("enable_profile", {"slot_index": slot, "se_index": se_index, "iccid": iccid}),
                timeout=COMMAND_TIMEOUTS.get("enable_profile", 90.0),
            )
        except Exception as exc:
            lines.append(f"恢复失败: {exc}")
            lines.append(RESTORE_FAILED_NOTE)
            self._audit(
                category="esim",
                action="enable_profile",
                status="failed",
                slot_index=slot,
                se_index=se_index,
                iccid=iccid,
                message=f"保号超时后恢复原配置失败: {exc}",
                actor="scheduler",
            )
            return lines
        lines.append(f"已恢复，reconnected={res.get('reconnected')}")
        self._apply_switch(slot, se_index, iccid)
        self._audit(
            category="esim",
            action="enable_profile",
            status="ok",
            slot_index=slot,
            se_index=se_index,
            iccid=iccid,
            message=f"保号超时后恢复至 {iccid}",
            actor="scheduler",
        )
        return lines

    async def _switch_to(self, task: dict, se_index: int, iccid: str, detail: list[str], why: str) -> dict:
        slot = int(task["slot_index"])
        res = await self.hub.send_command(
            "enable_profile", {"slot_index": slot, "se_index": se_index, "iccid": iccid}
        )
        detail.append(f"切卡完成，reconnected={res.get('reconnected')}")
        self._apply_switch(slot, se_index, iccid)
        self._audit(
            category="esim",
            action="enable_profile",
            status="ok",
            slot_index=slot,
            se_index=se_index,
            iccid=iccid,
            message=why,
            related_id=task["id"],
            actor="scheduler",
        )
        return res

    async def _run_steps(self, task: dict, detail: list[str], plan: Optional[dict] = None) -> tuple[str, Optional[str]]:
        slot = int(task["slot_index"])
        plan = plan if plan is not None else {}
        if not self.hub.connected:
            raise AgentOffline("Android 代理未连接，保号已跳过")
        if getattr(self.hub, "agent_stale", False):
            raise AgentOffline("Android 代理心跳超时，保号已跳过（请唤醒手机）")

        # A single list_profiles call serves both "what is active now" and
        # "where is the keep card" (this used to burn two round-trips).
        profiles = await self._list_slot_profiles(slot)
        previous = self._enabled_of(profiles)
        target = self._resolve_keep_profile(task, profiles, detail)
        target_iccid = str(target.get("iccid"))
        target_se = int(target.get("se_index", 0))
        prev_iccid = previous.get("iccid") if previous else None
        prev_se = int(previous.get("se_index", 0)) if previous else 0
        plan.update({"slot": slot, "target": target, "previous": previous})

        if target_iccid != prev_iccid or target_se != prev_se:
            detail.append(f"切换到 {target_iccid} (SE{target_se})")
            plan["switched"] = True
            await self._switch_to(task, target_se, target_iccid, detail, f"保号自动切换至 {target_iccid}")
            await asyncio.sleep(self.switch_settle_secs)
        else:
            detail.append(f"保号卡 {target_iccid} 已处于启用状态")

        await self._perform_action(task, slot, target_iccid, detail)

        if task.get("restore_previous") and prev_iccid and prev_iccid != target_iccid:
            detail.append(f"恢复原配置 {prev_iccid} (SE{prev_se})")
            try:
                await self._switch_to(task, prev_se, prev_iccid, detail, f"保号后恢复至 {prev_iccid}")
                plan["switched"] = False
            except (AgentError, AgentTimeout, AgentOffline) as exc:
                # The keep-alive action went out, but the phone is left on the
                # keep profile: say so loudly instead of a calm "成功".
                detail.append(f"恢复原配置失败: {exc}")
                detail.append(RESTORE_FAILED_NOTE)
                return "ok", (
                    f"{TYPE_LABELS.get(task_type_of(task), '保号')}已完成，"
                    f"但恢复原配置失败: {exc}；{RESTORE_FAILED_NOTE}"
                )
        return "ok", None

    async def _perform_action(self, task: dict, slot: int, iccid: str, detail: list[str]) -> None:
        """Run the type-specific RPC on the (now enabled) keep card."""
        task_type = task_type_of(task)
        if task_type == "micro_data":
            await self._action_micro_data(task, slot, detail)
        elif task_type == "call":
            await self._action_call(task, slot, detail)
        else:
            await self._action_sms(task, slot, iccid, detail)

    async def _action_sms(self, task: dict, slot: int, iccid: str, detail: list[str]) -> None:
        sent = await self.hub.send_command(
            "send_sms", {"slot_index": slot, "to": task["to_address"], "body": task["message"]}
        )
        detail.append(f"短信已发送，parts={sent.get('parts', 1)}")
        if self.live is not None:
            self.live.record_outgoing(
                slot_index=slot,
                address=task["to_address"],
                body=task["message"],
                sub_id=sent.get("sub_id"),
                iccid=iccid,
                source="keepalive",
            )

    async def _action_micro_data(self, task: dict, slot: int, detail: list[str]) -> None:
        """One cellular HTTPS HEAD (~3–6 KB) to prove the card is still alive."""
        url = ping_url_of(task)
        timeout_ms = ping_timeout_of(task)
        detail.append(f"微流量探测 {url}（超时 {timeout_ms // 1000}s）")
        res = await self.hub.send_command(
            "micro_data_ping", {"slot_index": slot, "url": url, "timeout_ms": timeout_ms}
        )
        detail.append(
            f"微流量探测完成: HTTP {res.get('http_status')} ({res.get('elapsed_ms')}ms)"
        )

    async def _action_call(self, task: dict, slot: int, detail: list[str]) -> None:
        """Short outgoing call: dial, let it ring, hang up automatically."""
        to = str(task.get("to_address") or "").strip()
        ring_secs = ring_secs_of(task)
        detail.append(f"拨打 {to}，振铃 {ring_secs}s 后自动挂断")
        res = await self.hub.send_command(
            "dial_hangup", {"slot_index": slot, "to": to, "ring_secs": ring_secs}
        )
        detail.append(f"短拨号振铃完成: {to} ({ring_secs}s, hung_up={res.get('hung_up')})")

    # --------------------------------------------------------------- scheduler
    def wake(self) -> None:
        with contextlib.suppress(RuntimeError):
            self._wake.set()

    def due_tasks(self, now: Optional[int] = None) -> list[dict]:
        now = now or self.clock()
        return self.db.query(
            "SELECT * FROM keepalive_tasks WHERE enabled = 1 AND next_run_at IS NOT NULL"
            " AND next_run_at <= ? ORDER BY next_run_at",
            (now,),
        )

    def claim_due(self) -> list[int]:
        """Atomically advance ``next_run_at`` for due tasks and return their ids."""
        claimed = []
        for row in self.due_tasks():
            task_id = int(row["id"])
            if task_id in self.active_runs:
                continue
            next_run = self.clock() + int(row["interval_ms"])
            self.db.execute(
                "UPDATE keepalive_tasks SET next_run_at=?, updated_at=? WHERE id=? AND next_run_at=?",
                (next_run, self.clock(), task_id, row["next_run_at"]),
            )
            claimed.append(task_id)
        return claimed

    async def tick(self) -> list[dict]:
        results = []
        for task_id in self.claim_due():
            try:
                results.append(await self.execute(task_id, trigger="scheduled"))
            except KeepaliveBusy:
                continue
            except Exception:  # pragma: no cover - defensive
                log.exception("scheduled keepalive %s failed", task_id)
        return results

    async def scheduler_loop(self, poll_secs: float = 30.0) -> None:
        log.info("keep-alive scheduler started (poll=%ss)", poll_secs)
        while True:
            try:
                await self.tick()
            except Exception:  # pragma: no cover - defensive
                log.exception("keep-alive scheduler tick failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=poll_secs)
            except asyncio.TimeoutError:
                continue
        log.info("keep-alive scheduler stopped")
