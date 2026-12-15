"""Pydantic models — field names mirror PROTOCOL.md exactly."""

from __future__ import annotations

from typing import Any, Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _clean_text(value: str) -> str:
    """Trim surrounding whitespace only — never collapse inner newlines.

    Operation guides for ``reminder`` tasks are multi-line instructions; a
    ``.strip()`` on the whole string keeps them intact, while ``"".join(split())``
    would destroy the numbering.
    """
    return (value or "").strip()


def normalize_channel_ids(values: Optional[list[int]]) -> Optional[list[int]]:
    """Dedupe positive ints, keep first-seen order, ``[]`` → ``None``.

    ``None`` means "no explicit target" (all enabled keep-alive channels), which
    is exactly what an empty checkbox group should fall back to.
    """
    if not values:
        return None
    seen: set[int] = set()
    out: list[int] = []
    for raw in values:
        try:
            cid = int(raw)
        except (TypeError, ValueError):
            raise ValueError("推送渠道 ID 必须是整数") from None
        if cid <= 0:
            raise ValueError("推送渠道 ID 必须是正整数")
        if cid in seen:
            continue
        seen.add(cid)
        out.append(cid)
    return out or None


# --------------------------------------------------------------------------- agent
class SlotInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    slot_index: int = 0
    sub_id: Optional[int] = None
    sim_state: Optional[str] = None
    carrier: Optional[str] = None
    iso: Optional[str] = None
    # Phase 3: zero-preserving PLMN. ``mcc`` is 3 digits ("454"); ``mnc`` is
    # 2–3 digits as the modem reports it ("00", "05", "240") — the leading zero
    # MUST survive so the server can build mnc000 / mnc020 / mnc240 FQDNs.
    mcc: Optional[str] = None
    mnc: Optional[str] = None
    network_type: Optional[str] = None
    is_vowifi: bool = False
    has_omapi: bool = False

    @field_validator("mcc", "mnc", mode="before")
    @classmethod
    def _stringify_plmn(cls, v: Any) -> Optional[str]:
        # Some agents ship MCC/MNC as JSON numbers, which would silently drop
        # the zero in MNC 5 → 05. Accept both, always store the decimal string.
        if v is None:
            return None
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return str(v)
        text = str(v).strip()
        return text or None


class HelloPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    device_id: Optional[str] = None
    model: Optional[str] = None
    market_name: Optional[str] = None
    android_version: Optional[str] = None
    sdk_int: Optional[int] = None
    app_version: Optional[str] = None
    signing_sha1: Optional[str] = None
    battery_pct: Optional[int] = Field(None, ge=0, le=100)
    charging: Optional[bool] = None
    slots: list[SlotInfo] = Field(default_factory=list)
    adb_wifi: Optional[dict[str, Any]] = None


class StatusPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    battery_pct: Optional[int] = Field(None, ge=0, le=100)
    charging: Optional[bool] = None
    slots: list[SlotInfo] = Field(default_factory=list)
    signing_sha1: Optional[str] = None
    adb_wifi: Optional[dict[str, Any]] = None


class SmsReceivedPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    slot_index: Optional[int] = None
    sub_id: Optional[int] = None
    address: str = ""
    body: str = ""
    received_at: Optional[int] = None
    system_sms_id: Optional[int] = None


# --------------------------------------------------------------- phase 2b calls
#: PROTOCOL.md §4 ``call_state`` states and ``direction`` values.
CALL_STATES = ("idle", "ringing", "offhook")
CALL_DIRECTIONS = ("in", "out", "unknown")
CallState = Literal["idle", "ringing", "offhook"]
CallDirection = Literal["in", "out", "unknown"]

#: The only characters a DTMF key can be (ITU-T Q.23 0-9, *, #, A-D).
DTMF_DIGITS = "0123456789*#ABCD"


class CallStatePayload(BaseModel):
    """Agent → server ``call_state`` (PROTOCOL.md §4).

    Everything except ``state`` is optional: a withheld number arrives as ``""``
    and an unknown SIM as ``null``. ``extra="allow"`` keeps forward-compatible
    agent fields available to callers without breaking validation.
    """

    model_config = ConfigDict(extra="allow")

    state: CallState
    number: str = ""
    slot_index: Optional[int] = None
    sub_id: Optional[int] = None
    direction: CallDirection = "unknown"
    started_at: Optional[int] = None

    @field_validator("number")
    @classmethod
    def _clean_number(cls, v: str) -> str:
        return (v or "").strip()[:64]

    @field_validator("slot_index")
    @classmethod
    def _check_slot(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return None
        v = int(v)
        if v < 0 or v > 1:
            raise ValueError("slot_index 只能为 0 或 1")
        return v


class CallDialRequest(BaseModel):
    slot_index: int = Field(0, ge=0, le=1)
    to: str = Field(..., min_length=1, max_length=32)

    @field_validator("to")
    @classmethod
    def _clean_to(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("拨号号码不能为空")
        return v


class CallDtmfRequest(BaseModel):
    digit: str = Field(..., min_length=1, max_length=4)

    @field_validator("digit")
    @classmethod
    def _check_digit(cls, v: str) -> str:
        v = (v or "").strip().upper()
        if len(v) != 1 or v not in DTMF_DIGITS:
            raise ValueError("DTMF 按键只能是 0-9、*、#、A-D 中的单个字符")
        return v


class CallConfigRequest(BaseModel):
    """``POST /api/v1/calls/config`` — all fields optional, merged over the old value."""

    audio_backend: Optional[Literal["disabled", "loopback", "sounddevice"]] = None
    input_device: Optional[str] = Field(None, max_length=256)
    output_device: Optional[str] = Field(None, max_length=256)


class CallOfferRequest(BaseModel):
    """A browser's non-trickle WebRTC offer."""

    sdp: str = Field(..., min_length=1, max_length=200_000)
    type: str = Field("offer", max_length=16)

    @field_validator("type")
    @classmethod
    def _check_type(cls, v: str) -> str:
        v = (v or "offer").strip().lower()
        if v != "offer":
            raise ValueError("只接受 type=offer 的 SDP")
        return v


# ---------------------------------------------------------------- api requests
class LoginRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=256)
    username: Optional[str] = Field(None, max_length=64)


class AgentAdbRequest(BaseModel):
    enabled: bool
    rediscover: bool = True
    ttl_seconds: int = Field(0, ge=0, le=3600)


class EsimEnableRequest(BaseModel):
    slot_index: int = Field(0, ge=0, le=1)
    se_index: int = Field(0, ge=0, le=1)
    iccid: str = Field(..., min_length=1, max_length=40)

    @field_validator("iccid")
    @classmethod
    def _clean_iccid(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("iccid must not be empty")
        return v


class EsimNicknameRequest(EsimEnableRequest):
    nickname: str = Field("", max_length=64)


class EsimDownloadRequest(BaseModel):
    slot_index: int = Field(0, ge=0, le=1)
    se_index: int = Field(0, ge=0, le=1)
    activation_code: str = Field(..., min_length=1, max_length=512)
    confirmation_code: str = Field("", max_length=128)

    @field_validator("activation_code")
    @classmethod
    def _check_ac(cls, v: str) -> str:
        v = v.strip()
        if not v.upper().startswith("LPA:"):
            raise ValueError("activation_code 必须以 LPA: 开头，例如 LPA:1$smdp.example.com$MATCHING-ID")
        return v


class SmsSendRequest(BaseModel):
    slot_index: int = Field(0, ge=0, le=1)
    to: str = Field(..., min_length=1, max_length=32)
    body: str = Field(..., min_length=1, max_length=2000)

    @field_validator("to")
    @classmethod
    def _check_to(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("收件人不能为空")
        return v

    @field_validator("body")
    @classmethod
    def _check_body(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("短信内容不能为空")
        return v


class SmsSyncRequest(BaseModel):
    limit: int = Field(50, ge=1, le=500)
    since_ts: int = Field(0, ge=0)
    before_ts: int = Field(0, ge=0)
    before_id: int = Field(0, ge=0)
    full: bool = False

    @model_validator(mode="after")
    def _check_bounds(self):
        if self.before_ts > 0 and self.before_ts <= self.since_ts:
            raise ValueError("截止时间必须大于起始时间")
        return self


class NotificationCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    kind: Literal["webhook", "telegram", "bark", "nextcloud_talk"]
    config: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True


class NotificationUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=80)
    config: Optional[dict[str, Any]] = None
    enabled: Optional[bool] = None


#: Default cellular micro-data probe target: a 204-No-Content endpoint that is
#: tiny (<1 KiB), redirect-free and never cached, so one HEAD costs ~3-6 KB of
#: radio traffic — enough to keep a roaming SIM's validity alive.
DEFAULT_PING_URL = "https://connectivitycheck.gstatic.com/generate_204"

#: Micro-data probe HTTP timeout sent to the agent (PROTOCOL.md ``micro_data_ping``).
PING_TIMEOUT_MS = 20_000

KEEPALIVE_TASK_TYPES = ("sms", "reminder", "micro_data", "call")
KeepaliveTaskType = Literal["sms", "reminder", "micro_data", "call"]

#: Task types that drive the phone (switch eSIM + an agent RPC) and therefore
#: need the SIM lock, an online agent and a slot. ``reminder`` does not.
SIM_TASK_TYPES = ("sms", "micro_data", "call")


def check_ping_url(value: Optional[str]) -> str:
    """Validate a micro-data probe URL: http(s), host present, no spaces."""
    url = (value or "").strip()
    if not url:
        return DEFAULT_PING_URL
    if len(url) > 512:
        raise ValueError("探测 URL 过长（最多 512 个字符）")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("探测 URL 必须以 http:// 或 https:// 开头")
    if not parts.hostname:
        raise ValueError("探测 URL 缺少主机名")
    if any(ch.isspace() for ch in url):
        raise ValueError("探测 URL 不能包含空格")
    return url


class KeepaliveCreate(BaseModel):
    """New keep-alive task.

    Four types share one record shape:

    * ``sms``        — 自动切卡发短信。``to`` is required, ``slot_index`` defaults
      to ``0`` and the run switches/sends/restores on the phone.
    * ``reminder``   — 仅通知提醒。Never touches the phone: ``to`` is ignored,
      ``slot_index`` stays ``None`` and only ``sim_label`` + ``message`` (the
      human operation guide) matter.
    * ``micro_data`` — 自动切卡微流量。``ping_url`` (cellular HTTPS HEAD target)
      is the payload; ``to``/``message`` are optional.
    * ``call``       — 自动切卡短拨号振铃。``to`` is the number to dial and
      ``ring_secs`` how long to let it ring before hanging up.

    ``task_type`` defaults to ``"sms"`` so every pre-existing caller keeps working.
    """

    task_type: KeepaliveTaskType = "sms"
    name: str = Field("", max_length=80)
    enabled: bool = True
    interval_days: int = Field(0, ge=0, le=3650)
    interval_hours: int = Field(0, ge=0, le=87600)
    slot_index: Optional[int] = Field(None, ge=0, le=1)
    # canonical switch target (what gets toggled to and back from)
    keep_iccid: Optional[str] = Field(None, max_length=40)
    se_index: Optional[int] = Field(None, ge=0, le=1)
    iccid: Optional[str] = Field(None, max_length=40)
    # reminder-only
    sim_label: Optional[str] = Field(None, max_length=120)
    channel_ids: Optional[list[int]] = None
    to: str = Field("", max_length=64)
    message: str = Field("", max_length=4000)
    restore_previous: bool = True
    start_now: bool = False
    # micro_data-only probe target (http/https; defaults to the gstatic 204)
    ping_url: Optional[str] = Field(None, max_length=512)
    # call-only ring duration before the automatic hang-up
    ring_secs: int = Field(8, ge=3, le=30)

    @field_validator("channel_ids")
    @classmethod
    def _clean_channel_ids(cls, v: Optional[list[int]]) -> Optional[list[int]]:
        return normalize_channel_ids(v)

    @field_validator("ping_url")
    @classmethod
    def _check_ping_url(cls, v: Optional[str]) -> Optional[str]:
        # Filled in per task_type below; anything present must already be sane.
        if v is None or not v.strip():
            return None
        return check_ping_url(v)

    @model_validator(mode="after")
    def _normalize(self):
        self.keep_iccid = (self.keep_iccid or self.iccid or "").strip() or None
        # Only trim the edges: an operation guide keeps its inner newlines.
        self.message = _clean_text(self.message)
        self.to = (self.to or "").strip()
        if self.task_type == "reminder":
            # A reminder is about a card that is NOT in this phone: no message
            # content requirement (the guide is mandatory, though), no slot.
            if not self.message:
                raise ValueError("保号操作指南不能为空")
            self.to = ""
            self.slot_index = None
            self.sim_label = (self.sim_label or "").strip() or None
            self.channel_ids = normalize_channel_ids(self.channel_ids)
            self.ping_url = None
        elif self.task_type == "sms":
            if not self.message:
                raise ValueError("保号短信内容不能为空")
            if not self.to:
                raise ValueError("收件人号码不能为空")
            if self.slot_index is None:
                self.slot_index = 0
            self.sim_label = None
            self.channel_ids = None
            self.ping_url = None
        elif self.task_type == "micro_data":
            # The probe URL *is* the payload: no recipient, no SMS body.
            self.ping_url = check_ping_url(self.ping_url)
            if self.slot_index is None:
                self.slot_index = 0
            self.sim_label = None
            self.channel_ids = None
        else:  # call
            if not self.to:
                raise ValueError("拨打号码不能为空")
            if self.slot_index is None:
                self.slot_index = 0
            self.sim_label = None
            self.channel_ids = None
            self.ping_url = None
        interval = self.interval_days * 86400 + self.interval_hours * 3600
        if interval <= 0:
            raise ValueError("保号间隔必须大于 0（天或小时至少填写一项）")
        if interval < 60:
            raise ValueError("保号间隔至少 1 分钟")
        return self

    @property
    def interval_ms(self) -> int:
        return (self.interval_days * 86400 + self.interval_hours * 3600) * 1000

    @property
    def action_config(self) -> Optional[dict[str, Any]]:
        """Type-specific parameters, ready for ``keepalive_tasks.action_config``."""
        if self.task_type == "micro_data":
            return {"url": self.ping_url or DEFAULT_PING_URL, "timeout_ms": PING_TIMEOUT_MS}
        if self.task_type == "call":
            return {"ring_secs": int(self.ring_secs)}
        return None


class KeepaliveUpdate(BaseModel):
    """PATCH body for ``/api/v1/keepalive/{id}`` — every field optional.

    Cross-field rules (``to`` required once a task is/become ``sms`` or
    ``call``, interval sanity, channel normalisation) are enforced by
    ``KeepaliveService.update_task`` because only it knows the stored row each
    change is merged into.
    """

    task_type: Optional[KeepaliveTaskType] = None
    name: Optional[str] = Field(None, max_length=80)
    enabled: Optional[bool] = None
    interval_days: Optional[int] = Field(None, ge=0, le=3650)
    interval_hours: Optional[int] = Field(None, ge=0, le=87600)
    slot_index: Optional[int] = Field(None, ge=0, le=1)
    keep_iccid: Optional[str] = Field(None, max_length=40)
    se_index: Optional[int] = Field(None, ge=0, le=1)
    sim_label: Optional[str] = Field(None, max_length=120)
    channel_ids: Optional[list[int]] = None
    to: Optional[str] = Field(None, max_length=64)
    message: Optional[str] = Field(None, max_length=4000)
    restore_previous: Optional[bool] = None
    ping_url: Optional[str] = Field(None, max_length=512)
    ring_secs: Optional[int] = Field(None, ge=3, le=30)

    @field_validator("channel_ids")
    @classmethod
    def _clean_channel_ids(cls, v: Optional[list[int]]) -> Optional[list[int]]:
        return normalize_channel_ids(v)

    @field_validator("ping_url")
    @classmethod
    def _check_ping_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return check_ping_url(v)

    @model_validator(mode="after")
    def _strip(self):
        if self.message is not None:
            self.message = _clean_text(self.message)
            if not self.message:
                raise ValueError("保号操作指南/内容不能为空")
        if self.to is not None:
            self.to = self.to.strip()
        return self


# ------------------------------------------------------------- phase 3 egress
def _check_plmn(mcc: str, mnc: str) -> tuple[str, str]:
    mcc_s = str(mcc or "").strip()
    mnc_s = str(mnc or "").strip()
    if not mcc_s or len(mcc_s) != 3 or not mcc_s.isdigit():
        raise ValueError(f"MCC 必须是 3 位数字（例如 454 / 310 / 234），收到 {mcc!r}")
    if not mnc_s or len(mnc_s) > 3 or not mnc_s.isdigit():
        raise ValueError(f"MNC 必须是 2–3 位数字（例如 00 / 20 / 240），收到 {mnc!r}")
    return mcc_s, mnc_s


def _list_or_text(value: Optional[list[str] | str]) -> Optional[list[str]]:
    """Accept a JSON array *or* a newline separated textarea value."""
    if value is None:
        return None
    if isinstance(value, str):
        return [line for line in value.replace("\r", "\n").split("\n")]
    return [str(item) for item in value]


class EgressConfigRequest(BaseModel):
    """``POST /api/v1/egress/config`` — every field optional (merged over the old one).

    ``reload_command`` is deliberately absent: it can only be set through the
    server's ``GATEWAY_EGRESS_RELOAD_CMD`` env var, never from the browser.
    """

    enabled: Optional[bool] = None
    mode: Optional[Literal["auto", "manual", "direct", "block"]] = None
    manual_proxy_id: Optional[int] = Field(None, ge=1)
    default_action: Optional[Literal["direct", "block"]] = None
    bypass_china: Optional[bool] = None
    bypass_google: Optional[bool] = None
    bypass_xiaomi_apple: Optional[bool] = None
    custom_bypass_domains: Optional[list[str]] = Field(None, max_length=2000)
    custom_bypass_cidrs: Optional[list[str]] = Field(None, max_length=2000)
    lan_dns: Optional[str] = Field(None, max_length=253)
    remote_dns: Optional[str] = Field(None, max_length=253)
    tun_address: Optional[str] = Field(None, max_length=64)
    tproxy_port: Optional[int] = Field(None, ge=1, le=65535)
    dns_listen_port: Optional[int] = Field(None, ge=1, le=65535)
    inbound_mode: Optional[Literal["tproxy", "tun"]] = None
    config_output_path: Optional[str] = Field(None, max_length=512)

    @field_validator("custom_bypass_domains", "custom_bypass_cidrs", mode="before")
    @classmethod
    def _split_lists(cls, v):
        return _list_or_text(v)

    @field_validator("lan_dns", "remote_dns")
    @classmethod
    def _check_dns(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        text = v.strip()
        if not text:
            return ""
        if any(ch.isspace() for ch in text) or "/" in text:
            raise ValueError("DNS 只能填写 IP 地址或主机名")
        return text

    def changes(self) -> dict[str, Any]:
        """Only the fields the caller actually sent (safe for merge-update)."""
        return {k: getattr(self, k) for k in self.model_fields_set}


class EgressProxyCreate(BaseModel):
    """``POST /api/v1/egress/proxies`` — one PassWall SOCKS5 listener."""

    name: str = Field("", max_length=80)
    region: str = Field("", max_length=32)
    host: str = Field(..., max_length=253)
    port: int = Field(..., ge=1, le=65535)
    username: str = Field("", max_length=128)
    password: str = Field("", max_length=256)
    enabled: bool = True

    @model_validator(mode="after")
    def _normalize(self):
        from .egress import validate_socks_host

        self.host = validate_socks_host(self.host)
        self.name = (self.name or "").strip()
        self.region = (self.region or "").strip()
        self.username = (self.username or "").strip()
        if any(ch.isspace() for ch in self.username):
            raise ValueError("SOCKS5 账号不能包含空格")
        return self


class EgressProxyUpdate(BaseModel):
    """``PATCH /api/v1/egress/proxies/{id}`` — echoing the mask keeps the password."""

    name: Optional[str] = Field(None, max_length=80)
    region: Optional[str] = Field(None, max_length=32)
    host: Optional[str] = Field(None, max_length=253)
    port: Optional[int] = Field(None, ge=1, le=65535)
    username: Optional[str] = Field(None, max_length=128)
    password: Optional[str] = Field(None, max_length=256)
    enabled: Optional[bool] = None

    @field_validator("name", "region", "host", "username")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return None if v is None else str(v).strip()

    @model_validator(mode="after")
    def _normalize(self):
        from .egress import validate_socks_host

        if self.host:
            self.host = validate_socks_host(self.host)
        return self

    def changes(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.model_fields_set}


class EgressRuleCreate(BaseModel):
    """``POST /api/v1/egress/rules`` — bind one PLMN to one SOCKS5 node."""

    name: str = Field("", max_length=80)
    enabled: bool = True
    mcc: str = Field(..., max_length=8)
    mnc: str = Field(..., max_length=8)
    iccid: Optional[str] = Field(None, max_length=40)
    epdg_override: Optional[str] = Field(None, max_length=253)
    proxy_id: Optional[int] = Field(None, ge=1)
    fail_closed: bool = True
    auto_switch: bool = True

    @model_validator(mode="after")
    def _normalize(self):
        from .egress import validate_epdg_override

        self.mcc, self.mnc = _check_plmn(self.mcc, self.mnc)
        self.name = (self.name or "").strip()
        self.iccid = (self.iccid or "").strip() or None
        override = (self.epdg_override or "").strip().lower()
        self.epdg_override = validate_epdg_override(override) or None
        return self


class EgressRuleUpdate(BaseModel):
    """``PATCH /api/v1/egress/rules/{id}`` — PLMN is immutable (recreate instead).

    ``proxy_id: null`` explicitly detaches the rule from its SOCKS5 node.
    """

    name: Optional[str] = Field(None, max_length=80)
    enabled: Optional[bool] = None
    iccid: Optional[str] = Field(None, max_length=40)
    epdg_override: Optional[str] = Field(None, max_length=253)
    proxy_id: Optional[int] = Field(None, ge=1)
    fail_closed: Optional[bool] = None
    auto_switch: Optional[bool] = None

    @field_validator("name", "iccid", "epdg_override")
    @classmethod
    def _strip(cls, v: Optional[str]) -> Optional[str]:
        return None if v is None else str(v).strip()

    @model_validator(mode="after")
    def _normalize(self):
        from .egress import validate_epdg_override

        if self.epdg_override:
            self.epdg_override = validate_epdg_override(self.epdg_override)
        return self

    def changes(self) -> dict[str, Any]:
        """Only the fields the caller actually sent (safe for merge-update)."""
        return {k: getattr(self, k) for k in self.model_fields_set}
