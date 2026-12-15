"""Application-level glue: SMS persistence & dedupe, audit log, live broadcasts.

``LiveService`` sits between the WebSocket hub and SQLite:

* ``sms_received``  → dedupe (system_sms_id / content+ts / body fingerprint) →
  persist → broadcast to ``/ws/ui`` → asynchronously dispatch notification channels.
* every API action   → ``audit_events`` row + ``audit`` push to open tabs.
* ``status`` events  → ``status`` push to open tabs.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import Optional

from .db import Database, now_ms
from .notifications import Notifier
from .ws_hub import ConnectionHub, _resolve_slot_index

log = logging.getLogger("asgw.live")

DEDUPE_WINDOW_MS = 30 * 60 * 1000  # same body from same sender within 30 min = one SMS
OUTBOUND_MERGE_WINDOW_MS = 86_400_000  # match API/keepalive outbound row with Android _id within 24h

UNKNOWN_SLOT_LABEL = "未知卡槽"


def slot_label(slot_index: Optional[int]) -> str:
    """Human label for a slot index; never pretend an unknown slot is SIM1."""
    if slot_index is None:
        return UNKNOWN_SLOT_LABEL
    try:
        return f"卡槽{int(slot_index) + 1}"
    except (TypeError, ValueError):
        return UNKNOWN_SLOT_LABEL


def _norm(value: Optional[str]) -> str:
    return "".join(ch for ch in (value or "") if ch.isdigit() or ch == "+")


def body_fingerprint(slot_index: Optional[int], address: Optional[str], body: Optional[str], ts: int) -> str:
    minute = int(ts) // DEDUPE_WINDOW_MS
    raw = f"{slot_index}|{_norm(address)}|{(body or '').strip()}|{minute}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class LiveService:
    def __init__(self, db: Database, hub: ConnectionHub, notifier: Notifier) -> None:
        self.db = db
        self.hub = hub
        self.notifier = notifier
        self._background: set[asyncio.Task] = set()

    # ------------------------------------------------------------ background
    def spawn(self, coro) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    def broadcast_soon(self, msg_type: str, payload: dict) -> Optional[asyncio.Task]:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # no running loop (unit contexts): just drop it
            return None
        task = loop.create_task(self.hub.broadcast(msg_type, payload))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    async def drain(self, timeout: float = 10.0) -> None:
        """Wait for queued background work (notifications) to finish."""
        pending = [t for t in self._background if not t.done()]
        if pending:
            await asyncio.wait(pending, timeout=timeout)

    # ------------------------------------------------------------------ audit
    def audit(
        self,
        category: str,
        action: str,
        *,
        status: str = "ok",
        slot_index: Optional[int] = None,
        se_index: Optional[int] = None,
        iccid: Optional[str] = None,
        message: Optional[str] = None,
        detail: Optional[str] = None,
        actor: str = "webui",
        related_id: Optional[int] = None,
        broadcast: bool = True,
    ) -> dict:
        ts = now_ms()
        event_id = self.db.execute(
            "INSERT INTO audit_events(ts, category, action, status, slot_index, se_index, iccid,"
            " message, detail, actor, related_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (ts, category, action, status, slot_index, se_index, iccid, message, detail, actor, related_id),
        )
        event = {
            "id": event_id,
            "ts": ts,
            "category": category,
            "action": action,
            "status": status,
            "slot_index": slot_index,
            "se_index": se_index,
            "iccid": iccid,
            "message": message,
            "detail": detail,
            "actor": actor,
            "related_id": related_id,
        }
        if broadcast:
            self.broadcast_soon("audit", {"event": "audit", "audit": event})
        return event

    # -------------------------------------------------------------------- sms
    def _find_sid_duplicate(self, record: dict) -> Optional[dict]:
        """Match an already-stored row sharing ``(direction, system_sms_id, address)``
        within ``±DEDUPE_WINDOW_MS``.

        Bounding by ``ts`` prevents silently dropping new SMS after a phone
        factory reset reuses ``_id`` values, while still matching minor SMSC vs
        provider clock drift and keeping the DB UNIQUE index as a fallback guard.
        """
        sid = record.get("system_sms_id")
        if sid is None:
            return None
        direction = record.get("direction", "in")
        address = record.get("address", "")
        ts = int(record.get("ts") or now_ms())
        return self.db.query_one(
            "SELECT * FROM sms_messages"
            " WHERE direction=? AND system_sms_id = ? AND address = ? AND ts BETWEEN ? AND ?"
            " LIMIT 1",
            (direction, sid, address, ts - DEDUPE_WINDOW_MS, ts + DEDUPE_WINDOW_MS),
        )

    def _find_merge_candidate(self, record: dict) -> Optional[dict]:
        """Find a ``system_sms_id IS NULL`` predecessor to merge ``system_sms_id`` into.

        Covers two asymmetric paths exposed by backfill:
        * outbound SMS recorded by API/keepalive (``source IN ('api','keepalive')``,
          ``±86_400_000 ms``);
        * real-time ``sms_received`` delivered without ``system_sms_id``
          (``direction='in'``, ``±DEDUPE_WINDOW_MS``).
        Allows ``slot_index`` to match when equal or when either side is ``NULL``
        (e.g. SIM switched or subscription deactivated before backfill).
        """
        sid = record.get("system_sms_id")
        if sid is None:
            return None
        direction = record.get("direction", "in")
        address = record.get("address", "")
        body = record.get("body", "")
        slot = record.get("slot_index")
        ts = int(record.get("ts") or now_ms())
        window = OUTBOUND_MERGE_WINDOW_MS if direction == "out" else DEDUPE_WINDOW_MS
        source_clause = " AND source IN ('api', 'keepalive')" if direction == "out" else ""
        return self.db.query_one(
            "SELECT * FROM sms_messages"
            " WHERE direction=? AND system_sms_id IS NULL AND address=? AND body=?"
            " AND (slot_index IS ? OR slot_index IS NULL OR ? IS NULL)"
            f" AND ts BETWEEN ? AND ?{source_clause}"
            " ORDER BY ABS(ts - ?) ASC, id ASC LIMIT 1",
            (direction, address, body, slot, slot, ts - window, ts + window, ts),
        )

    def find_duplicate(self, record: dict) -> Optional[dict]:
        """Return the already-stored copy of ``record``, if any.

        Rules (in order):

        1. An explicit ``system_sms_id`` matches ``(direction, system_sms_id,
           address)`` inside ``±DEDUPE_WINDOW_MS`` (so factory-reset ``_id``
           reuse is not dropped). If none exists, it also checks for a sid-less
           predecessor row eligible for in-place merge.
        2. Outgoing messages without ``system_sms_id`` are never content-deduped
           — two identical texts to the same number are two real sends.
           ``(direction, slot, address, body, ts)`` guards against a literal
           UNIQUE violation.
        3. Incoming messages without a system id fall back to content/fingerprint
           matching inside ``±DEDUPE_WINDOW_MS``.
        """
        slot = record.get("slot_index")
        direction = record.get("direction", "in")
        sid = record.get("system_sms_id")
        address = record.get("address", "")
        ts = int(record.get("ts") or now_ms())
        if sid is not None:
            row = self._find_sid_duplicate(record)
            if row is not None:
                return row
            return self._find_merge_candidate(record)
        if direction == "out":
            return self.db.query_one(
                "SELECT * FROM sms_messages WHERE direction='out' AND slot_index IS ? AND address=? AND body=?"
                " AND ts=? LIMIT 1",
                (slot, address, record.get("body", ""), ts),
            )
        row = self.db.query_one(
            "SELECT * FROM sms_messages WHERE direction=?"
            " AND (slot_index IS ? OR slot_index IS NULL OR ? IS NULL)"
            " AND address=? AND body=? AND ts BETWEEN ? AND ? LIMIT 1",
            (direction, slot, slot, address, record.get("body", ""), ts - DEDUPE_WINDOW_MS, ts + DEDUPE_WINDOW_MS),
        )
        if row:
            return row
        fp = body_fingerprint(slot, address, record.get("body"), ts)
        row = self.db.query_one(
            "SELECT * FROM sms_messages WHERE direction=? AND slot_index IS ? AND fingerprint=?"
            " AND ts BETWEEN ? AND ? LIMIT 1",
            (direction, slot, fp, ts - DEDUPE_WINDOW_MS, ts + DEDUPE_WINDOW_MS),
        )
        return row

    def insert_or_merge_sms(self, record: dict) -> tuple[Optional[dict], str]:
        """Insert an SMS, merge into a sid-less predecessor, or skip if duplicate.

        Returns ``(row, status)`` where ``status`` is ``"inserted"``,
        ``"merged"``, or ``"duplicate"`` (with ``row=None``).
        """
        record = self._normalize(record)
        sid = record.get("system_sms_id")
        if sid is not None:
            if self._find_sid_duplicate(record) is not None:
                return None, "duplicate"
            candidate = self._find_merge_candidate(record)
            if candidate is not None:
                merged_slot = candidate.get("slot_index")
                if merged_slot is None:
                    merged_slot = record.get("slot_index")
                merged_sub = candidate.get("sub_id")
                if merged_sub is None:
                    merged_sub = record.get("sub_id")
                merged_received_at = candidate.get("received_at")
                if merged_received_at is None:
                    merged_received_at = record.get("received_at")
                fp = body_fingerprint(merged_slot, record["address"], record["body"], record["ts"])
                try:
                    self.db.execute(
                        "UPDATE sms_messages SET system_sms_id=?, ts=?, received_at=?,"
                        " slot_index=?, sub_id=?, fingerprint=? WHERE id=?",
                        (
                            sid,
                            record["ts"],
                            merged_received_at,
                            merged_slot,
                            merged_sub,
                            fp,
                            candidate["id"],
                        ),
                    )
                except Exception as exc:  # UNIQUE constraint races → treat as duplicate
                    log.info("sms merge skipped: %s", exc)
                    return None, "duplicate"
                return self.db.query_one("SELECT * FROM sms_messages WHERE id = ?", (candidate["id"],)), "merged"
        elif self.find_duplicate(record) is not None:
            return None, "duplicate"

        try:
            new_id = self.db.execute(
                "INSERT INTO sms_messages(direction, slot_index, sub_id, address, body, ts, received_at,"
                " system_sms_id, read, source, profile_iccid, fingerprint, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record["direction"],
                    record.get("slot_index"),
                    record.get("sub_id"),
                    record["address"],
                    record["body"],
                    record["ts"],
                    record.get("received_at"),
                    sid,
                    int(bool(record.get("read", False))),
                    record.get("source", "agent"),
                    record.get("profile_iccid"),
                    body_fingerprint(record.get("slot_index"), record["address"], record["body"], record["ts"]),
                    now_ms(),
                ),
            )
        except Exception as exc:  # UNIQUE constraint races → treat as duplicate
            log.info("sms insert skipped: %s", exc)
            return None, "duplicate"
        return self.db.query_one("SELECT * FROM sms_messages WHERE id = ?", (new_id,)), "inserted"

    def insert_sms(self, record: dict) -> Optional[dict]:
        """Insert an SMS unless it is a duplicate.

        When an incoming record carries a ``system_sms_id`` matching a sid-less
        predecessor row, updates that row in place and returns the updated row
        (preserving its existing ``id``).
        """
        row, _ = self.insert_or_merge_sms(record)
        return row

    def _normalize(self, record: dict) -> dict:
        out = dict(record)
        out["direction"] = "out" if str(record.get("direction", "in")).lower() == "out" else "in"
        out["address"] = str(record.get("address") or "").strip()
        out["body"] = str(record.get("body") or "")
        out["ts"] = int(record.get("ts") or now_ms())
        for key in ("slot_index", "sub_id", "system_sms_id", "received_at"):
            if out.get(key) is not None:
                try:
                    out[key] = int(out[key])
                except (TypeError, ValueError):
                    out[key] = None
        if out.get("slot_index") is None and out.get("sub_id") is not None:
            # Resolve sub_id → slot_index from the freshest agent snapshot.
            resolved = _resolve_slot_index(getattr(self.hub.state, "slots", []) or [], out["sub_id"])
            if resolved is not None:
                out["slot_index"] = resolved
        return out


    def active_profile(self, slot_index: Optional[int]) -> Optional[str]:
        if slot_index is None:
            return None
        row = self.db.query_one(
            "SELECT iccid FROM esim_profiles WHERE slot_index = ? AND lower(state) = 'enabled'"
            " ORDER BY se_index LIMIT 1",
            (slot_index,),
        )
        return row["iccid"] if row else None

    def record_outgoing(
        self,
        *,
        slot_index: int,
        address: str,
        body: str,
        sub_id: Optional[int] = None,
        iccid: Optional[str] = None,
        source: str = "api",
        status: str = "ok",
    ) -> Optional[dict]:
        row = self.insert_sms(
            {
                "direction": "out",
                "slot_index": slot_index,
                "sub_id": sub_id,
                "address": address,
                "body": body,
                "ts": now_ms(),
                "read": True,
                "source": source,
                "profile_iccid": iccid or self.active_profile(slot_index),
            }
        )
        if row is not None:
            self.broadcast_soon("sms_sent", {"message": row})
        if source == "api":
            self.audit(
                "sms",
                "send_sms",
                status=status,
                slot_index=slot_index,
                iccid=row.get("profile_iccid") if row else iccid,
                message=f"向 {address} 发送短信",
                detail=body[:200],
                related_id=row["id"] if row else None,
            )
        elif source == "keepalive":
            self.audit(
                "sms",
                "keepalive_sms",
                status=status,
                slot_index=slot_index,
                iccid=row.get("profile_iccid") if row else iccid,
                message=f"保号短信已发送至 {address}",
                detail=body[:200],
                related_id=row["id"] if row else None,
                actor="scheduler",
            )
        return row

    # ------------------------------------------------------------- hub hooks
    async def on_sms(self, record: dict) -> None:
        row, status = self.insert_or_merge_sms(record)
        if row is None or status != "inserted":
            log.info("duplicate/merged sms_received ignored (status=%s, sid=%s)", status, record.get("system_sms_id"))
            return
        # Hub ingress is latency sensitive: never block the agent receive loop
        # on sleeping browser tabs.
        self.broadcast_soon("sms_received", row)
        self.spawn(self._notify_sms(row))

    async def _notify_sms(self, row: dict) -> None:
        title = f"📩 新短信 · {row.get('address')}"
        body = f"{slot_label(row.get('slot_index'))}\n{row.get('body', '')[:1500]}"
        try:
            results = await self.notifier.notify_event("sms", title, body)
            if any(r["ok"] for r in results):
                self.broadcast_soon("notification", {"event": "sms_notified", "results": results})
        except Exception:  # pragma: no cover - defensive
            log.exception("sms notification dispatch failed")

    async def on_status(self, payload: dict) -> None:
        # Fire-and-forget: the hub calls this from the agent receive loop.
        self.broadcast_soon("status", payload)

    async def on_agent_change(self, payload: dict) -> None:
        self.broadcast_soon("agent", payload)


    # ------------------------------------------------------------ esim cache
    def cache_profiles(self, slot_index: int, data: dict) -> None:
        rows = []
        now = now_ms()
        dual = bool(data.get("is_estk_dual_se"))
        for se in data.get("ses") or []:
            for prof in se.get("profiles") or []:
                iccid = str(prof.get("iccid") or "")
                if not iccid:
                    continue
                rows.append(
                    (
                        slot_index,
                        int(se.get("se_index", 0)),
                        se.get("eid"),
                        se.get("isdr_aid"),
                        iccid,
                        prof.get("state"),
                        prof.get("nickname"),
                        prof.get("provider_name"),
                        prof.get("profile_name"),
                        prof.get("profile_class"),
                        int(dual),
                        now,
                    )
                )
        if rows:
            self.db.execute_many(
                "INSERT INTO esim_profiles(slot_index, se_index, eid, isdr_aid, iccid, state, nickname,"
                " provider_name, profile_name, profile_class, is_estk_dual_se, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(slot_index, se_index, iccid) DO UPDATE SET eid=excluded.eid,"
                " isdr_aid=excluded.isdr_aid, state=excluded.state,"
                " nickname=COALESCE(excluded.nickname, esim_profiles.nickname),"
                " provider_name=COALESCE(excluded.provider_name, esim_profiles.provider_name),"
                " profile_name=COALESCE(excluded.profile_name, esim_profiles.profile_name),"
                " profile_class=COALESCE(excluded.profile_class, esim_profiles.profile_class),"
                " is_estk_dual_se=excluded.is_estk_dual_se, updated_at=excluded.updated_at",
                rows,
            )

    def cached_profiles(self, slot_index: int) -> dict:
        rows = self.db.query(
            "SELECT * FROM esim_profiles WHERE slot_index = ? ORDER BY se_index, id", (slot_index,)
        )
        ses: dict[int, dict] = {}
        for row in rows:
            se = ses.setdefault(
                int(row["se_index"]),
                {
                    "se_index": int(row["se_index"]),
                    "isdr_aid": row.get("isdr_aid"),
                    "eid": row.get("eid"),
                    "profiles": [],
                    "updated_at": row.get("updated_at"),
                },
            )
            if row.get("eid"):
                se["eid"] = row["eid"]
            se["profiles"].append(
                {
                    "iccid": row["iccid"],
                    "state": row.get("state"),
                    "nickname": row.get("nickname"),
                    "provider_name": row.get("provider_name"),
                    "profile_name": row.get("profile_name"),
                    "profile_class": row.get("profile_class"),
                }
            )
        return {
            "slot_index": slot_index,
            "is_estk_dual_se": any(bool(r.get("is_estk_dual_se")) for r in rows),
            "ses": [ses[k] for k in sorted(ses)],
            "cached": True,
        }

    def update_cached_nickname(self, slot_index: int, se_index: int, iccid: str, nickname: str) -> None:
        self.db.execute(
            "UPDATE esim_profiles SET nickname=?, updated_at=? WHERE slot_index=? AND se_index=? AND iccid=?",
            (nickname, now_ms(), slot_index, se_index, iccid),
        )

    def mark_enabled(self, slot_index: int, se_index: int, iccid: str) -> None:
        """After a successful switch, reflect the new state in the cache.

        The ESTKme Max presents both SEs under one slot, so a switch is
        slot-wide: every other profile in the slot is marked disabled.
        """
        self.db.execute(
            "UPDATE esim_profiles SET state = CASE WHEN se_index=? AND iccid=? THEN 'enabled' ELSE 'disabled' END,"
            " updated_at=? WHERE slot_index=?",
            (se_index, iccid, now_ms(), slot_index),
        )

    def sync_enabled_state(self, slot_index: int, se_index: int, iccid: str) -> None:
        """Keep the DB cache **and** the in-memory slot list in sync.

        Used by every switch path (manual API + keep-alive) so the two views
        never disagree about which profile is active.
        """
        self.mark_enabled(slot_index, se_index, iccid)
        slots = getattr(self.hub.state, "slots", None)
        if not slots:
            return
        changed = False
        for slot in slots:
            if not isinstance(slot, dict):
                continue
            try:
                if int(slot.get("slot_index")) != int(slot_index):
                    continue
            except (TypeError, ValueError):
                continue
            for key, value in (("enabled_iccid", iccid), ("enabled_iccid_se_index", se_index)):
                if slot.get(key) != value:
                    slot[key] = value
                    changed = True
        if changed:
            try:
                self.broadcast_soon("status", self.hub.status_snapshot())
            except Exception:  # pragma: no cover - defensive
                log.exception("failed to broadcast slot sync")

