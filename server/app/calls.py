"""Voice call state machine, call logs, notification alerts, and audio/WebRTC facade (Phase 2B)."""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

from .audio_bridge import (
    AUDIO_BACKENDS,
    AudioBridge,
    WebRtcManager,
    is_aiortc_available,
    is_sounddevice_available,
    list_devices,
)
from .db import CALLS_CONFIG_KEY, Database, now_ms
from .live import LiveService, slot_label
from .notifications import Notifier
from .schemas import DTMF_DIGITS, CallConfigRequest

log = logging.getLogger("asgw.calls")

DEFAULT_AUDIO_CONFIG = {
    "audio_backend": "disabled",
    "input_device": None,
    "output_device": None,
}


def _idle_call() -> dict[str, Any]:
    return {
        "state": "idle",
        "number": "",
        "slot_index": None,
        "sub_id": None,
        "direction": "unknown",
        "started_at": None,
        "answered_at": None,
        "log_id": None,
    }


class CallService:
    """Owns live call state, SQLite ``call_logs``, audio config, and WebRTC."""

    def __init__(
        self,
        db: Database,
        hub,
        live: LiveService,
        notifier: Notifier,
        *,
        clock: Callable[[], int] = now_ms,
    ) -> None:
        self.db = db
        self.hub = hub
        self.live = live
        self.notifier = notifier
        self.clock = clock
        self._call: dict[str, Any] = _idle_call()

        cfg = self._load_config()
        self.bridge = AudioBridge(
            backend=cfg["audio_backend"],
            input_device=cfg["input_device"],
            output_device=cfg["output_device"],
        )
        self.webrtc = WebRtcManager(self.bridge)

    # ------------------------------------------------------------------ config
    def _load_config(self) -> dict[str, Any]:
        raw = self.db.get_meta_json(CALLS_CONFIG_KEY)
        backend = raw.get("audio_backend")
        if backend not in AUDIO_BACKENDS:
            backend = "disabled"
        in_dev = raw.get("input_device")
        out_dev = raw.get("output_device")
        return {
            "audio_backend": backend,
            "input_device": str(in_dev).strip() or None if in_dev else None,
            "output_device": str(out_dev).strip() or None if out_dev else None,
        }

    def get_config(self) -> dict[str, Any]:
        return {
            "audio_backend": self.bridge.backend,
            "input_device": self.bridge.input_device,
            "output_device": self.bridge.output_device,
        }

    async def update_config(
        self, body: CallConfigRequest, *, actor: str = "webui"
    ) -> dict[str, Any]:
        cur = self.get_config()
        fields_set = getattr(body, "model_fields_set", set())
        if body.audio_backend is not None:
            cur["audio_backend"] = body.audio_backend
        if "input_device" in fields_set:
            cur["input_device"] = (body.input_device or "").strip() or None
        if "output_device" in fields_set:
            cur["output_device"] = (body.output_device or "").strip() or None

        await self.db.write(lambda: self.db.set_meta_json(CALLS_CONFIG_KEY, cur))
        self.bridge.configure(
            backend=cur["audio_backend"],
            input_device=cur["input_device"],
            output_device=cur["output_device"],
            clear_input=cur["input_device"] is None,
            clear_output=cur["output_device"] is None,
        )
        # If WebRTC is already connected and the user switched away from "disabled",
        # start the newly selected backend immediately without requiring a reconnect.
        if (
            self.webrtc.state in ("connecting", "connected")
            and self.bridge.backend != "disabled"
            and not self.bridge.active
        ):
            self.bridge.start()
        self.live.audit(
            "call",
            "config",
            message=f"更新通话音频配置：{cur['audio_backend']}",
            detail=f"in={cur['input_device'] or 'default'}, out={cur['output_device'] or 'default'}",
            actor=actor,
        )
        return self.status()

    # ------------------------------------------------------------------ state
    def current_call(self) -> dict[str, Any]:
        return dict(self._call)

    def devices(self) -> dict[str, Any]:
        return {"ok": True, **list_devices()}

    def status(self) -> dict[str, Any]:
        cfg = self.get_config()
        return {
            "ok": True,
            "configured": True,
            "phase": 2,
            "status": "ready",
            "call": self.current_call(),
            "audio": {
                **cfg,
                "backend": cfg["audio_backend"],
                "active": self.bridge.active,
                "last_error": self.bridge.last_error,
                "pipewire_telephony_available": self.bridge.pipewire_telephony_available,
            },
            "webrtc_state": self.webrtc.state,
            "aiortc_available": is_aiortc_available(),
            "sounddevice_available": is_sounddevice_available(),
            "logs": self.list_logs(limit=20)["logs"],
        }

    # ------------------------------------------------------------- call_state
    async def on_call_state(self, payload: dict[str, Any]) -> None:
        """Process an Agent → Server ``call_state`` event."""
        new_state = str(payload.get("state") or "idle").strip().lower()
        if new_state not in ("idle", "ringing", "offhook"):
            return

        ts = int(payload.get("ts") or self.clock())
        started_at = int(payload.get("started_at") or ts)
        number = str(payload.get("number") or "").strip()
        slot_index = payload.get("slot_index")
        sub_id = payload.get("sub_id")
        direction = str(payload.get("direction") or "unknown").strip().lower()
        if direction not in ("in", "out", "unknown"):
            direction = "unknown"

        prev_state = self._call["state"]
        notify_ringing: Optional[dict[str, Any]] = None

        def _apply_db() -> None:
            nonlocal notify_ringing
            if new_state == "ringing":
                if prev_state == "ringing" and self._call.get("log_id") is not None:
                    # Repeated ringing update (e.g. caller ID arrived late): update in place, do not re-notify.
                    log_id = int(self._call["log_id"])
                    merged_number = number or self._call["number"]
                    merged_slot = slot_index if slot_index is not None else self._call["slot_index"]
                    merged_sub = sub_id if sub_id is not None else self._call["sub_id"]
                    merged_dir = direction if direction != "unknown" else self._call["direction"]
                    self.db.execute(
                        "UPDATE call_logs SET number=?, slot_index=?, sub_id=?, direction=? WHERE id=?",
                        (merged_number, merged_slot, merged_sub, merged_dir, log_id),
                    )
                    self._call.update(
                        number=merged_number,
                        slot_index=merged_slot,
                        sub_id=merged_sub,
                        direction=merged_dir,
                    )
                    return

                # Close an orphaned live call if we jumped straight into a new ringing call.
                if self._call.get("log_id") is not None:
                    old_id = int(self._call["log_id"])
                    old_ans = self._call.get("answered_at") or self._call.get("started_at") or ts
                    old_dur = max(0, int(round((ts - int(old_ans)) / 1000.0))) if prev_state == "offhook" else 0
                    old_status = "ended" if prev_state == "offhook" else "missed"
                    self.db.execute(
                        "UPDATE call_logs SET status=?, ended_at=?, duration_sec=? WHERE id=?",
                        (old_status, ts, old_dur, old_id),
                    )

                eff_dir = "in" if direction == "unknown" else direction
                log_id = self.db.execute(
                    "INSERT INTO call_logs(direction, number, slot_index, sub_id, status,"
                    " started_at, answered_at, ended_at, duration_sec, created_at)"
                    " VALUES (?,?,?,?,?, ?,NULL,NULL,0,?)",
                    (eff_dir, number, slot_index, sub_id, "ringing", started_at, ts),
                )
                self._call = {
                    "state": "ringing",
                    "number": number,
                    "slot_index": slot_index,
                    "sub_id": sub_id,
                    "direction": eff_dir,
                    "started_at": started_at,
                    "answered_at": None,
                    "log_id": log_id,
                }
                notify_ringing = dict(self._call)
                return

            if new_state == "offhook":
                if self._call.get("log_id") is not None and prev_state in ("ringing", "offhook"):
                    log_id = int(self._call["log_id"])
                    merged_number = number or self._call["number"]
                    merged_slot = slot_index if slot_index is not None else self._call["slot_index"]
                    merged_sub = sub_id if sub_id is not None else self._call["sub_id"]
                    merged_dir = direction if direction != "unknown" else self._call["direction"]
                    answered_at = self._call.get("answered_at") or ts
                    self.db.execute(
                        "UPDATE call_logs SET status='active', number=?, slot_index=?, sub_id=?,"
                        " direction=?, answered_at=COALESCE(answered_at, ?) WHERE id=?",
                        (merged_number, merged_slot, merged_sub, merged_dir, answered_at, log_id),
                    )
                    self._call.update(
                        state="offhook",
                        number=merged_number,
                        slot_index=merged_slot,
                        sub_id=merged_sub,
                        direction=merged_dir,
                        answered_at=answered_at,
                    )
                    return

                # Direct transition idle → offhook (outgoing call, or answered without ringing event).
                log_id = self.db.execute(
                    "INSERT INTO call_logs(direction, number, slot_index, sub_id, status,"
                    " started_at, answered_at, ended_at, duration_sec, created_at)"
                    " VALUES (?,?,?,?,?, ?,?,NULL,0,?)",
                    (direction, number, slot_index, sub_id, "active", started_at, ts, ts),
                )
                self._call = {
                    "state": "offhook",
                    "number": number,
                    "slot_index": slot_index,
                    "sub_id": sub_id,
                    "direction": direction,
                    "started_at": started_at,
                    "answered_at": ts,
                    "log_id": log_id,
                }
                return

            # new_state == "idle"
            if self._call.get("log_id") is not None:
                log_id = int(self._call["log_id"])
                if prev_state == "ringing" or self._call.get("answered_at") is None:
                    self.db.execute(
                        "UPDATE call_logs SET status='missed', ended_at=?, duration_sec=0 WHERE id=?",
                        (ts, log_id),
                    )
                else:
                    ans = int(self._call["answered_at"])
                    duration_sec = max(0, int(round((ts - ans) / 1000.0)))
                    self.db.execute(
                        "UPDATE call_logs SET status='ended', ended_at=?, duration_sec=? WHERE id=?",
                        (ts, duration_sec, log_id),
                    )
            self._call = _idle_call()

        await self.db.write(_apply_db)
        self.live.broadcast_soon("call_state", self.current_call())

        if notify_ringing is not None:
            caller = notify_ringing.get("number") or "未知号码"
            title = f"📞 来电 · {caller}"
            body = f"{slot_label(notify_ringing.get('slot_index'))} 来电振铃中"
            try:
                results = await self.notifier.notify_event("call", title, body)
                if any(r.get("ok") for r in results):
                    self.live.broadcast_soon(
                        "notification", {"event": "call_notified", "results": results}
                    )
            except Exception:  # pragma: no cover - defensive
                log.exception("call notification dispatch failed")

    # --------------------------------------------------------------- control
    async def dial(self, slot_index: int, to: str, *, actor: str = "webui") -> dict[str, Any]:
        try:
            data = await self.hub.send_command("call_dial", {"slot_index": slot_index, "to": to})
        except Exception as exc:
            self.live.audit(
                "call",
                "call_dial",
                status="failed",
                slot_index=slot_index,
                message=f"拨打 {to} 失败",
                detail=str(exc),
                actor=actor,
            )
            raise
        self.live.audit(
            "call",
            "call_dial",
            status="ok",
            slot_index=slot_index,
            message=f"发起通话：拨打 {to}",
            actor=actor,
        )
        return {"ok": True, "data": data, "call": self.current_call()}

    async def answer(self, *, actor: str = "webui") -> dict[str, Any]:
        slot = self._call.get("slot_index")
        try:
            data = await self.hub.send_command("call_answer", {})
        except Exception as exc:
            self.live.audit(
                "call",
                "call_answer",
                status="failed",
                slot_index=slot,
                message="接听来电失败",
                detail=str(exc),
                actor=actor,
            )
            raise
        self.live.audit(
            "call",
            "call_answer",
            status="ok",
            slot_index=slot,
            message=f"接听来电 {self._call.get('number') or ''}".strip(),
            actor=actor,
        )
        return {"ok": True, "data": data, "call": self.current_call()}

    async def hangup(self, *, actor: str = "webui") -> dict[str, Any]:
        slot = self._call.get("slot_index")
        try:
            data = await self.hub.send_command("call_hangup", {})
        except Exception as exc:
            self.live.audit(
                "call",
                "call_hangup",
                status="failed",
                slot_index=slot,
                message="挂断通话失败",
                detail=str(exc),
                actor=actor,
            )
            raise
        self.live.audit(
            "call",
            "call_hangup",
            status="ok",
            slot_index=slot,
            message="挂断通话",
            actor=actor,
        )
        return {"ok": True, "data": data, "call": self.current_call()}

    async def dtmf(self, digit: str, *, actor: str = "webui") -> dict[str, Any]:
        clean = (digit or "").strip().upper()
        if len(clean) != 1 or clean not in DTMF_DIGITS:
            raise ValueError("DTMF 按键只能是 0-9、*、#、A-D 中的单个字符")
        res = self.bridge.inject_dtmf(clean)
        self.live.audit(
            "call",
            "dtmf",
            status="ok",
            slot_index=self._call.get("slot_index"),
            message=f"发送 DTMF 按键 {clean}",
            detail=f"backend={res['backend']}, method={res['method']}",
            actor=actor,
        )
        return {"ok": True, **res}

    async def offer(self, sdp: str, sdp_type: str = "offer", *, actor: str = "webui") -> dict[str, Any]:
        ans = await self.webrtc.handle_offer(sdp, sdp_type)
        self.live.audit(
            "call",
            "webrtc_offer",
            status="ok",
            message=f"建立网页语音连接（{self.bridge.backend}）",
            actor=actor,
        )
        return {"ok": True, **ans, "webrtc_state": self.webrtc.state}

    async def close_webrtc(self) -> dict[str, Any]:
        await self.webrtc.close()
        return {"ok": True, "webrtc_state": self.webrtc.state}

    # ------------------------------------------------------------------ logs
    def list_logs(self, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        lim = max(1, min(int(limit), 200))
        off = max(0, int(offset))
        total = int(self.db.scalar("SELECT COUNT(*) FROM call_logs") or 0)
        rows = self.db.query(
            "SELECT * FROM call_logs ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
            (lim, off),
        )
        return {"ok": True, "logs": rows, "total": total, "limit": lim, "offset": off}

    async def shutdown(self) -> None:
        await self.webrtc.close()
        self.bridge.stop()
