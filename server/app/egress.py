"""Phase 3 — VoWiFi egress through a dedicated single-phone transparent gateway.

The architecture
----------------
Android's native VoWiFi (IWLAN) tunnels IKEv2/IPsec to the carrier ePDG over
**UDP 500 + UDP 4500**. Those datagrams are emitted by the modem stack, not by
an app, so the only way to steer them is the *network path* of the handset.

Instead of the old (fragile) per-ePDG-domain whitelist on a shared side-router,
this module drives a **dedicated transparent gateway for exactly one phone**:

    ┌─────────┐   Static Wi-Fi IP, Gateway+DNS = GATEWAY_IP
    │ Android │──────────────┐
    └─────────┘              ▼
                    ┌──────────────────┐        ┌──────────────────────┐
                    │ sing-box sidecar │──────▶ │ OpenWrt PassWall      │
                    │ (TPROXY/TUN)     │  SOCKS5│ 192.168.1.10:1081  │
                    └──────────────────┘  +UDP  │  :1082 HK / :1083 US  │
                                               └──────────────────────┘

* The phone's *Static* Wi-Fi ``Gateway`` and ``DNS`` point at this gateway, so
  **all** of that one phone's traffic (including IKEv2 UDP 500/4500) is taken
  over — while ``TRANSPORT_WIFI`` stays untouched (native VoWiFi keeps working)
  and the rest of the home LAN never touches the gateway.
* Private LAN destinations (``ip_is_private``) are **always** ``direct`` so the
  Android agent WebSocket and ordinary LAN access keep working.
* A configurable *direct-bypass blacklist* (China / Google / Xiaomi+Apple /
  custom domains + CIDRs) is also sent ``direct`` to cut proxy load & latency.
* Everything else — ``route.final`` — goes to the **active SIM's PassWall
  SOCKS5 node** (``final = socks-<id>``), with the SOCKS5 ``network`` left empty
  so both TCP and **UDP ASSOCIATE** (IKEv2 500/4500) are carried.
* DNS is **real-IP through the active SOCKS5** — *zero Fake-IP*: a synthetic
  ``198.18.x.x`` answer would be addressed at a host the proxy never sees.
* **Fail-Closed**: when the bound node failed its UDP probe (or no proxy is
  resolvable) non-bypass traffic is rejected instead of leaking to the wrong
  country.

What this module contains
-------------------------
1. 3GPP TS 23.003 helpers (:func:`epdg_domain_for`) and the carrier hint table
   — still used for rule labels, the PassWall domain export and the optional
   per-SIM ePDG DNS/IKEv2 diagnostics.
2. A **real pure-Python RFC 1928 SOCKS5 TCP + UDP ASSOCIATE prober**
   (:func:`probe_socks5_proxy`), because a PassWall node that drops UDP
   silently breaks VoWiFi even though plain TCP browsing "works".
3. :class:`EgressService` — SOCKS5 pool CRUD, per-SIM rules, active target
   resolution, ``sing-box`` config generation, atomic apply, auto-switch on SIM
   change and PassWall domain export.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import os
import socket
import struct
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from .db import (
    DEFAULT_EGRESS_CONFIG,
    EGRESS_DEFAULT_ACTIONS,
    EGRESS_INBOUND_MODES,
    EGRESS_MODES,
    Database,
    now_ms,
)

log = logging.getLogger("asgw.egress")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
PHASE = 3
#: Placeholder shown in place of a stored SOCKS5 password. Echoing it back is
#: understood as "keep the stored secret".
MASK = "••••••••"

#: Timeout for the TCP connect + RFC 1928 handshake of a probe.
SOCKS5_TIMEOUT = 5.0
#: How long a proxied SOCKS5 UDP reply may take (DNS over UDP ASSOCIATE).
SOCKS5_UDP_TIMEOUT = 4.0

#: DNS name queried through the SOCKS5 UDP relay (any resolver answers it).
PROBE_DNS_NAME = "cloudflare.com"
#: Resolver the probe asks through the SOCKS5 UDP relay.
PROBE_DNS_SERVER = "1.1.1.1"
PROBE_DNS_PORT = 53

#: ePDG DNS resolution timeout (seconds) for the optional per-SIM diagnostics.
DNS_TIMEOUT = 5.0
#: UDP 4500 IKEv2 NAT-T probe timeout.
IKE_TIMEOUT = 2.0

#: mihomo / Clash Fake-IP pool. A Fake-IP answer for an ePDG hostname breaks
#: IKEv2, and the sing-box config this module emits never uses Fake-IP at all.
FAKE_IP_NET = ipaddress.IPv4Network("198.18.0.0/15")
FAKE_IP_WARNING = "⚠️ 检测到 Fake-IP (198.18.x.x)：本网关使用真实 IP DNS（无 Fake-IP），无需担心"

#: Standard ePDG suffix every 3GPP carrier shares.
EPDG_SUFFIX = "pub.3gppnetwork.org"

PROBE_HINT = (
    "注意：服务端 UDP 探针测试的是「服务器 → ePDG」的直连链路，"
    "手机真实 VoWiFi 流量走的是「手机 → 本网关 → PassWall SOCKS5 → ePDG」，两者路径不同，"
    "此结果仅用于判断 ePDG 与 UDP 4500 是否可达。"
)

#: sing-box tags the generated config uses.
TAG_DIRECT = "direct"
TAG_BLOCK = "block"  # never emitted as an outbound; Fail-Closed uses route reject
TAG_DNS_LOCAL = "dns-local"
TAG_DNS_REMOTE = "dns-remote"

#: ``meta`` key remembering the last applied target (survives a restart).
EGRESS_APPLIED_KEY = "egress_applied"


def socks_tag(proxy_id: int) -> str:
    """Outbound tag of one PassWall SOCKS5 node."""
    return f"socks-{int(proxy_id)}"


# ---------------------------------------------------------------------------
# Direct-bypass rule-sets (reduce proxy load & latency)
# ---------------------------------------------------------------------------
# Why ``rule_set`` and not hand-typed domain lists?
# ---------------------------------------------------------------------------
# A short hard-coded list always misses something (a CDN host, a regional
# mirror, a freshly registered domain), and every miss costs an overseas round
# trip. sing-box ships a first-class mechanism for this: **binary rule-sets**
# (``.srs``) generated from ``v2fly/domain-list-community`` and
# ``Loyalsoldier/geoip`` and published by SagerNet — exactly the
# ``geosite-*`` / ``geoip-cn`` strategy used by Karing and the sing-box GUI.
#
# They are ``type: "remote"`` ``format: "binary"`` entries that sing-box
# refreshes itself (``update_interval: 7d``) — no rebuild of this image is
# needed when the underlying lists change.
SRS_BASE_SITE = "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set"
SRS_BASE_IP = "https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set"

#: ``geosite-*`` / ``geoip-*`` rule-set names → official SagerNet ``.srs`` URL.
RULE_SET_SOURCES: dict[str, str] = {
    "geosite-cn": f"{SRS_BASE_SITE}/geosite-cn.srs",
    "geoip-cn": f"{SRS_BASE_IP}/geoip-cn.srs",
    "geosite-google": f"{SRS_BASE_SITE}/geosite-google.srs",
    "geosite-xiaomi": f"{SRS_BASE_SITE}/geosite-xiaomi.srs",
    "geosite-apple": f"{SRS_BASE_SITE}/geosite-apple.srs",
}

#: ``update_interval`` of every remote rule-set (sing-box duration syntax).
RULE_SET_UPDATE_INTERVAL = "7d"

#: Which rule-sets each bypass checkbox pulls in.
BYPASS_RULE_SETS: dict[str, tuple[str, ...]] = {
    "bypass_china": ("geosite-cn", "geoip-cn"),
    "bypass_google": ("geosite-google",),
    "bypass_xiaomi_apple": ("geosite-xiaomi", "geosite-apple"),
}

#: Tiny built-in fallback lists. They are **not** the routing mechanism (the
#: rule-sets above are); they only exist so the WebUI can show what a checkbox
#: roughly covers before the ``.srs`` files are downloaded.
BYPASS_CHINA_DOMAINS: tuple[str, ...] = (
    "qq.com",
    "weixin.qq.com",
    "wechat.com",
    "baidu.com",
    "taobao.com",
    "alicdn.com",
    "alipay.com",
    "jd.com",
    "bilibili.com",
    "douyin.com",
    "bytedance.com",
    "163.com",
    "126.com",
    "sina.com.cn",
    "zhihu.com",
    "meituan.com",
    "ctrip.com",
    "12306.cn",
)

#: Google / Android bulk traffic (never VoWiFi signalling).
BYPASS_GOOGLE_DOMAINS: tuple[str, ...] = (
    "googleapis.com",
    "googlevideo.com",
    "gvt1.com",
    "gvt2.com",
    "gstatic.com",
    "android.com",
    "google.com",
    "googleusercontent.com",
    "play.googleapis.com",
)

#: Xiaomi / HyperOS and Apple update + push infrastructure.
BYPASS_XIAOMI_APPLE_DOMAINS: tuple[str, ...] = (
    "miui.com",
    "xiaomi.com",
    "xiaomi.net",
    "mi.com",
    "apple.com",
    "icloud.com",
)


def enabled_rule_sets(cfg: dict[str, Any]) -> dict[str, list[str]]:
    """Rule-sets required by the enabled bypass switches, grouped by switch.

    Order is stable and duplicate-free (``bypass_china`` first) so the
    generated config, its sha256 and therefore the sidecar reload are
    deterministic.
    """
    out: dict[str, list[str]] = {}
    for toggle, names in BYPASS_RULE_SETS.items():
        if not cfg.get(toggle):
            continue
        out[toggle] = list(names)
    return out


def flat_rule_sets(cfg: dict[str, Any]) -> list[str]:
    """Every enabled rule-set name, deduplicated, in a stable order."""
    ordered: list[str] = []
    for names in enabled_rule_sets(cfg).values():
        for name in names:
            if name not in ordered:
                ordered.append(name)
    return ordered



# ---------------------------------------------------------------------------
# 1. 3GPP TS 23.003 ePDG FQDN builder (pure functions)
# ---------------------------------------------------------------------------
def normalize_plmn(mcc: str, mnc: str) -> tuple[str, str]:
    """Return ``(mcc3, mnc3)`` for a (MCC, MNC) pair.

    * ``mcc`` must be exactly 3 digits (``"454"``, ``"310"``, ``"234"``).
    * ``mnc`` is 1–3 digits and is **zero padded to 3**, never truncated:
      ``"00"`` → ``"000"`` (Lucky HK / CSL), ``"20"`` → ``"020"`` (3 UK),
      ``"240"`` → ``"240"`` (T-Mobile US).

    Raises :class:`ValueError` for anything that is not a valid PLMN, so a
    malformed database row can never silently produce a wrong FQDN.
    """
    mcc_s = str(mcc or "").strip()
    mnc_s = str(mnc or "").strip()
    if not mcc_s.isdigit() or len(mcc_s) != 3:
        raise ValueError(f"MCC 必须是 3 位数字（收到 {mcc!r}）")
    if not mnc_s.isdigit() or not (1 <= len(mnc_s) <= 3):
        raise ValueError(f"MNC 必须是 1–3 位数字（收到 {mnc!r}）")
    return mcc_s, mnc_s.zfill(3)


def epdg_domain_for(mcc: str, mnc: str, override: Optional[str] = None) -> str:
    """Build the 3GPP TS 23.003 ePDG FQDN for a PLMN.

    ``epdg.epc.mnc<3-digit-zero-padded>.mcc<3-digit>.pub.3gppnetwork.org``

    Zero-valued MNCs are **preserved**: ``("454", "00")`` →
    ``epdg.epc.mnc000.mcc454.pub.3gppnetwork.org``. When ``override`` is a
    non-empty string it wins (carriers occasionally publish a custom host).
    """
    if override is not None and str(override).strip():
        return str(override).strip().lower()
    mcc_s, mnc_s = normalize_plmn(mcc, mnc)
    return f"epdg.epc.mnc{mnc_s}.mcc{mcc_s}.{EPDG_SUFFIX}"


def plmn_key(mcc: Any, mnc: Any) -> Optional[str]:
    """Canonical ``"mcc-mnc"`` key, or ``None`` when either part is missing."""
    mcc_s = str(mcc or "").strip()
    mnc_s = str(mnc or "").strip()
    if not mcc_s or not mnc_s:
        return None
    return f"{mcc_s}-{mnc_s}"


def is_fake_ip(value: str) -> bool:
    """True when ``value`` is inside the Clash Fake-IP pool (198.18.0.0/15)."""
    try:
        ip = ipaddress.ip_address(str(value).strip())
    except ValueError:
        return False
    return isinstance(ip, ipaddress.IPv4Address) and ip in FAKE_IP_NET


#: Built-in carrier hints for common travel / overseas VoWiFi SIMs.
#: Keys are canonical ``"mcc-mnc"`` strings using the *unpadded* MNC exactly as
#: the agent reports it (``"454-00"``), so the UI can both label the current SIM
#: and quick-fill a new rule.
CARRIER_HINTS: tuple[dict[str, str], ...] = (
    {
        "plmn": "454-00",
        "label": "CSL / Lucky HK 香港",
        "operator": "CSL / Lucky",
        "region": "HK",
        "note": "香港 454-00（csl. / 1O1O / Lucky SIM），VoWiFi 走 mnc000",
    },
    {
        "plmn": "454-03",
        "label": "3HK 數碼通？(3 香港)",
        "operator": "3 Hong Kong",
        "region": "HK",
        "note": "3 香港 454-03",
    },
    {
        "plmn": "454-06",
        "label": "SmarTone 香港",
        "operator": "SmarTone",
        "region": "HK",
        "note": "SmarTone 454-06",
    },
    {
        "plmn": "454-12",
        "label": "CMHK 中国移动香港",
        "operator": "China Mobile HK",
        "region": "HK",
        "note": "中国移动香港 454-12",
    },
    {
        "plmn": "454-19",
        "label": "csl. 香港 (備用)",
        "operator": "csl.",
        "region": "HK",
        "note": "csl. 另一 MNC（454-19）",
    },
    {
        "plmn": "310-240",
        "label": "T-Mobile US / 1pSIM 美国",
        "operator": "T-Mobile US (1pSIM)",
        "region": "US",
        "note": "1pSIM / T-Mobile 预付费 MNC 240。VoWiFi 需正确 MNC 与 IPsec NAT-T",
    },
    {
        "plmn": "310-260",
        "label": "T-Mobile US",
        "operator": "T-Mobile US",
        "region": "US",
        "note": "T-Mobile 美国主 MNC 260",
    },
    {
        "plmn": "310-150",
        "label": "AT&T US",
        "operator": "AT&T",
        "region": "US",
        "note": "AT&T 美国",
    },
    {
        "plmn": "311-480",
        "label": "Verizon US",
        "operator": "Verizon",
        "region": "US",
        "note": "Verizon 美国（多为 311-480）",
    },
    {
        "plmn": "234-20",
        "label": "3UK 英国 Three",
        "operator": "3 UK",
        "region": "UK",
        "note": "3 英国 234-20，VoWiFi 走 mnc020",
    },
    {
        "plmn": "234-10",
        "label": "O2 / Giffgaff 英国",
        "operator": "O2 UK / Giffgaff",
        "region": "UK",
        "note": "O2 与 Giffgaff（MVNO）共用 234-10",
    },
    {
        "plmn": "234-30",
        "label": "EE 英国",
        "operator": "EE",
        "region": "UK",
        "note": "EE 英国 234-30",
    },
    {
        "plmn": "234-33",
        "label": "EE / CTExcel / 1pMobile 英国",
        "operator": "EE (MVNO)",
        "region": "UK",
        "note": "CTExcel、1pMobile 等 EE 虚拟运营商 234-33",
    },
    {
        "plmn": "234-15",
        "label": "Vodafone UK 英国",
        "operator": "Vodafone UK",
        "region": "UK",
        "note": "Vodafone 英国 234-15",
    },
    {
        "plmn": "515-66",
        "label": "DITO 菲律宾",
        "operator": "DITO Telecommunity",
        "region": "PH",
        "note": "DITO 菲律宾 515-66",
    },
    {
        "plmn": "515-01",
        "label": "Globe 菲律宾",
        "operator": "Globe",
        "region": "PH",
        "note": "Globe 菲律宾 515-01",
    },
    {
        "plmn": "520-03",
        "label": "AIS 泰国",
        "operator": "AIS",
        "region": "TH",
        "note": "AIS 泰国 520-03",
    },
    {
        "plmn": "440-10",
        "label": "NTT docomo 日本",
        "operator": "NTT docomo",
        "region": "JP",
        "note": "docomo 日本 440-10",
    },
    {
        "plmn": "440-20",
        "label": "SoftBank 日本",
        "operator": "SoftBank",
        "region": "JP",
        "note": "SoftBank 日本 440-20",
    },
    {
        "plmn": "440-50",
        "label": "au (KDDI) 日本",
        "operator": "KDDI au",
        "region": "JP",
        "note": "KDDI au 日本 440-50",
    },
    {
        "plmn": "460-00",
        "label": "中国移动 大陆",
        "operator": "China Mobile",
        "region": "CN",
        "note": "中国移动 460-00（大陆卡通常不开放 VoWiFi）",
    },
    {
        "plmn": "460-01",
        "label": "中国联通 大陆",
        "operator": "China Unicom",
        "region": "CN",
        "note": "中国联通 460-01",
    },
    {
        "plmn": "460-11",
        "label": "中国电信 大陆",
        "operator": "China Telecom",
        "region": "CN",
        "note": "中国电信 460-11",
    },
    {
        "plmn": "505-01",
        "label": "Telstra 澳洲",
        "operator": "Telstra",
        "region": "AU",
        "note": "Telstra 澳大利亚 505-01",
    },
)


def _hint_for(mcc: str, mnc: str) -> Optional[dict[str, str]]:
    key = plmn_key(mcc, mnc)
    if key is None:
        return None
    for hint in CARRIER_HINTS:
        if hint["plmn"] == key:
            return hint
    return None


def presets() -> list[dict[str, Any]]:
    """Carrier quick-fill presets for the WebUI (label + computed ePDG FQDN)."""
    out: list[dict[str, Any]] = []
    for hint in CARRIER_HINTS:
        mcc, _, mnc = hint["plmn"].partition("-")
        try:
            domain = epdg_domain_for(mcc, mnc)
        except ValueError:  # pragma: no cover - the table above is static
            domain = ""
        out.append(
            {
                "plmn": hint["plmn"],
                "mcc": mcc,
                "mnc": mnc,
                "label": hint["label"],
                "operator": hint["operator"],
                "region": hint["region"],
                "note": hint["note"],
                "epdg_domain": domain,
            }
        )
    return out


def by_domain(domains: Iterable[str]) -> list[str]:
    """Sanity-check a bypass domain list (lower-case, no scheme, no path).

    Returns the usable entries; anything that is obviously not a hostname is
    dropped instead of being written into a sing-box rule.
    """
    out: list[str] = []
    for raw in domains or ():
        host = str(raw or "").strip().lower().lstrip(".")
        if not host or "/" in host or " " in host or "://" in host:
            continue
        for ch in host:
            if not (ch.isalnum() or ch in ".-_*"):
                break
        else:
            if host not in out:
                out.append(host)
    return out


def by_cidr(cidrs: Iterable[str]) -> list[str]:
    """Sanity-check a bypass CIDR list (IPv4 / IPv6 prefixes and single IPs)."""
    out: list[str] = []
    for raw in cidrs or ():
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            net = ipaddress.ip_network(text, strict=False)
        except ValueError:
            continue
        value = str(net.network_address) if net.num_addresses == 1 else str(net)
        if value not in out:
            out.append(value)
    return out


# ---------------------------------------------------------------------------
# 2. RFC 1928 SOCKS5 client + TCP / UDP-Associate prober
# ---------------------------------------------------------------------------
SOCKS5_VERSION = 0x05
SOCKS5_AUTH_NONE = 0x00
SOCKS5_AUTH_USERPASS = 0x02
SOCKS5_AUTH_NO_ACCEPTABLE = 0xFF
SOCKS5_CMD_CONNECT = 0x01
SOCKS5_CMD_UDP_ASSOCIATE = 0x03
SOCKS5_ATYP_IPV4 = 0x01
SOCKS5_ATYP_DOMAIN = 0x03
SOCKS5_ATYP_IPV6 = 0x04

#: RFC 1928 §6 reply codes → human readable reason.
SOCKS5_REPLIES: dict[int, str] = {
    0x00: "成功",
    0x01: "general SOCKS server failure",
    0x02: "connection not allowed by ruleset",
    0x03: "network unreachable",
    0x04: "host unreachable",
    0x05: "connection refused",
    0x06: "TTL expired",
    0x07: "command not supported",
    0x08: "address type not supported",
}


class Socks5Error(RuntimeError):
    """A SOCKS5 handshake / UDP relay failed (message is user-facing Chinese)."""

    def __init__(self, message: str, *, stage: str = "socks5", code: Optional[int] = None) -> None:
        super().__init__(message)
        self.stage = stage
        self.code = code


def build_dns_query(name: str = PROBE_DNS_NAME, *, qtype: int = 1) -> bytes:
    """Minimal DNS query (``id=0``, RD=1, one question) used by the UDP probe."""
    labels = [part for part in str(name).strip(".").split(".") if part]
    qname = b"".join(bytes([len(part)]) + part.encode("ascii") for part in labels) + b"\x00"
    # id(2) flags(2)=0x0100 RD | qdcount(2)=1 | an/ns/ar = 0
    return struct.pack(">HHHHHH", 0, 0x0100, 1, 0, 0, 0) + qname + struct.pack(">HH", qtype, 1)


def is_dns_response(data: bytes) -> bool:
    """True when ``data`` looks like a DNS reply to a one-question query."""
    if len(data) < 12:
        return False
    qdcount = struct.unpack(">H", data[4:6])[0]
    return qr_flag(data) == 1 and qdcount >= 1


def qr_flag(data: bytes) -> int:
    """(data[2] >> 7) & 1 for a DNS message — 1 means "response"."""
    if len(data) < 3:
        return -1
    return (data[2] >> 7) & 1


def _encode_socks_addr(host: str, port: int = 0) -> tuple[bytes, int]:
    """ATYP + ADDR for a hostname / IPv4 / IPv6 literal, plus the ATYP byte."""
    text = str(host or "").strip()
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        raw = text.encode("idna") if text else b""
        if not raw or len(raw) > 255:
            raise Socks5Error(f"SOCKS5 主机名无效：{host!r}", stage="config") from None
        return bytes([SOCKS5_ATYP_DOMAIN, len(raw)]) + raw + struct.pack(">H", port & 0xFFFF), SOCKS5_ATYP_DOMAIN
    if isinstance(ip, ipaddress.IPv4Address):
        return bytes([SOCKS5_ATYP_IPV4]) + ip.packed + struct.pack(">H", port & 0xFFFF), SOCKS5_ATYP_IPV4
    return bytes([SOCKS5_ATYP_IPV6]) + ip.packed + struct.pack(">H", port & 0xFFFF), SOCKS5_ATYP_IPV6


def build_socks5_udp_packet(payload: bytes, host: str = PROBE_DNS_SERVER, port: int = PROBE_DNS_PORT) -> bytes:
    """RFC 1928 §7 UDP request header (``RSV RSV FRAG ATYP ADDR PORT``) + data."""
    addr, _atyp = _encode_socks_addr(host, port)
    return b"\x00\x00\x00" + addr + payload


async def _read_exact(reader: asyncio.StreamReader, size: int, stage: str) -> bytes:
    try:
        data = await asyncio.wait_for(reader.readexactly(size), timeout=SOCKS5_TIMEOUT)
    except asyncio.TimeoutError:
        raise Socks5Error(f"SOCKS5 {stage} 超时（{SOCKS5_TIMEOUT:g}s）", stage=stage) from None
    except asyncio.IncompleteReadError:
        raise Socks5Error(f"SOCKS5 {stage} 时对端提前断开连接", stage=stage) from None
    return data


async def socks5_udp_associate(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    host: str,
    port: int,
    *,
    username: str = "",
    password: str = "",
) -> tuple[str, int]:
    """Run the RFC 1928 handshake on an open connection and return the UDP relay.

    Steps: method negotiation → optional RFC 1929 username/password auth →
    ``UDP ASSOCIATE`` → ``BND.ADDR:BND.PORT``. A ``0.0.0.0`` / ``::`` bind
    address means "the relay is on the proxy host" (standard behaviour for
    PassWall / Xray / sing-box) and is substituted with the proxy's own host.
    """
    # ---- step 1: greeting (method negotiation) -------------------------
    use_auth = bool(username or password)
    methods = [SOCKS5_AUTH_NONE] + ([SOCKS5_AUTH_USERPASS] if use_auth else [])
    writer.write(bytes([SOCKS5_VERSION, len(methods), *methods]))
    await writer.drain()
    reply = await _read_exact(reader, 2, "method")
    if reply[0] != SOCKS5_VERSION:
        raise Socks5Error(f"SOCKS5 版本不匹配（返回 0x{reply[0]:02x}）", stage="method")
    method = reply[1]
    if method == SOCKS5_AUTH_NO_ACCEPTABLE:
        detail = "代理拒绝所有认证方式" if use_auth else "代理要求账号密码认证（请填写账号密码）"
        raise Socks5Error(f"SOCKS5 方法协商失败：{detail}", stage="method")
    if method == SOCKS5_AUTH_USERPASS:
        user = str(username or "").encode("utf-8")
        pwd = str(password or "").encode("utf-8")
        if len(user) > 255 or len(pwd) > 255:
            raise Socks5Error("SOCKS5 账号或密码过长", stage="auth")
        # ---- step 2: RFC 1929 username / password sub-negotiation ------
        writer.write(b"\x01" + bytes([len(user)]) + user + bytes([len(pwd)]) + pwd)
        await writer.drain()
        auth_reply = await _read_exact(reader, 2, "auth")
        if auth_reply[1] != 0x00:
            raise Socks5Error(
                "SOCKS5 账号或密码错误（RFC 1929 认证失败）", stage="auth", code=auth_reply[1]
            )
    elif method != SOCKS5_AUTH_NONE:
        raise Socks5Error(f"SOCKS5 返回了不支持的方法 0x{method:02x}", stage="method")

    # ---- step 3: UDP ASSOCIATE -----------------------------------------
    writer.write(
        bytes([SOCKS5_VERSION, SOCKS5_CMD_UDP_ASSOCIATE, 0x00, SOCKS5_ATYP_IPV4])
        + b"\x00\x00\x00\x00"
        + struct.pack(">H", 0)
    )
    await writer.drain()
    head = await _read_exact(reader, 4, "udp_associate")
    if head[0] != SOCKS5_VERSION:
        raise Socks5Error(f"SOCKS5 UDP ASSOCIATE 返回未知版本 0x{head[0]:02x}", stage="udp_associate")
    rep = head[1]
    if rep != 0x00:
        reason = SOCKS5_REPLIES.get(rep, f"未知错误码 0x{rep:02x}")
        raise Socks5Error(
            f"SOCKS5 UDP ASSOCIATE 被拒绝（{reason}）— 请在 PassWall Socks 配置中开启 UDP",
            stage="udp_associate",
            code=rep,
        )
    atyp = head[3]
    if atyp == SOCKS5_ATYP_IPV4:
        bnd_host = socket.inet_ntop(socket.AF_INET, await _read_exact(reader, 4, "udp_associate"))
    elif atyp == SOCKS5_ATYP_IPV6:
        bnd_host = socket.inet_ntop(socket.AF_INET6, await _read_exact(reader, 16, "udp_associate"))
    elif atyp == SOCKS5_ATYP_DOMAIN:
        length = (await _read_exact(reader, 1, "udp_associate"))[0]
        bnd_host = (await _read_exact(reader, length, "udp_associate")).decode("idna", "replace")
    else:
        raise Socks5Error(f"SOCKS5 UDP ASSOCIATE 返回未知地址类型 0x{atyp:02x}", stage="udp_associate")
    bnd_port = struct.unpack(">H", await _read_exact(reader, 2, "udp_associate"))[0]
    try:
        unspecified = ipaddress.ip_address(bnd_host).is_unspecified
    except ValueError:
        unspecified = bnd_host in ("", "0.0.0.0", "::")
    relay_host = host if unspecified or not bnd_host else bnd_host
    relay_port = bnd_port or port
    return relay_host, relay_port


async def socks5_udp_roundtrip(
    relay_host: str,
    relay_port: int,
    target_host: str = PROBE_DNS_SERVER,
    target_port: int = PROBE_DNS_PORT,
    *,
    payload: Optional[bytes] = None,
    timeout: float = SOCKS5_UDP_TIMEOUT,
) -> dict[str, Any]:
    """Send one SOCKS5-wrapped datagram to the relay and wait for a reply."""
    payload = build_dns_query() if payload is None else payload
    packet = build_socks5_udp_packet(payload, target_host, target_port)
    loop = asyncio.get_running_loop()
    # A connected UDP socket (``sock_connect``) also surfaces ICMP port
    # unreachable as ConnectionRefused instead of waiting for the timeout.
    infos = await loop.getaddrinfo(relay_host, relay_port, type=socket.SOCK_DGRAM)
    family, socktype, proto, _canon, sockaddr = infos[0]
    sock = socket.socket(family, socktype, proto)
    sock.setblocking(False)
    started = time.perf_counter()
    data = b""
    error: Optional[str] = None
    try:
        await loop.sock_connect(sock, sockaddr)
        await loop.sock_sendall(sock, packet)
        data = await asyncio.wait_for(loop.sock_recv(sock, 4096), timeout=timeout)
    except asyncio.TimeoutError:
        error = f"{timeout:g}s 内未收到 SOCKS5 UDP 回包"
    except ConnectionRefusedError:
        error = "UDP 中继端口不可达（ICMP port unreachable）"
    except (OSError, ValueError) as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            sock.close()
        except OSError:  # pragma: no cover
            pass
    elapsed = int((time.perf_counter() - started) * 1000)
    body = parse_socks5_udp_reply(data)
    return {
        "answered": bool(data),
        "payload": data,
        "dns_response": is_dns_response(body),
        "elapsed_ms": elapsed,
        "bytes": len(data),
        "error": error,
    }


def parse_socks5_udp_reply(datagram: bytes) -> bytes:
    """Strip the RFC 1928 §7 reply header (``RSV RSV FRAG ATYP ADDR PORT``)."""
    if len(datagram) < 4:
        return b""
    body = datagram[3:]
    atyp = body[0]
    if atyp == SOCKS5_ATYP_IPV4:
        skip = 1 + 4
    elif atyp == SOCKS5_ATYP_IPV6:
        skip = 1 + 16
    elif atyp == SOCKS5_ATYP_DOMAIN and len(body) > 1:
        skip = 2 + body[1]
    else:
        return b""
    return body[skip + 2:] if len(body) >= skip + 2 else b""


async def probe_socks5_proxy(
    host: str,
    port: int,
    *,
    username: str = "",
    password: str = "",
    timeout: float = SOCKS5_TIMEOUT,
    udp_timeout: float = SOCKS5_UDP_TIMEOUT,
    dns_server: str = PROBE_DNS_SERVER,
    dns_name: str = PROBE_DNS_NAME,
) -> dict[str, Any]:
    """Probe a PassWall SOCKS5 listener with a **real RFC 1928** conversation.

    Verifies exactly the two things VoWiFi needs and a plain TCP browse test
    does not:

    1. TCP connect + method negotiation (+ RFC 1929 auth when credentials are
       configured) — is the listener reachable and are the credentials right?
    2. ``UDP ASSOCIATE`` + an actual SOCKS5 UDP datagram carrying a DNS query
       for :data:`PROBE_DNS_NAME` to ``1.1.1.1:53`` — can the node carry UDP at
       all? IKEv2 (UDP 500/4500) needs this; a node without UDP cannot host
       VoWiFi, however good its TCP latency looks.

    Always returns a dict; never raises (network failures become ``ok=False``
    plus a human readable Chinese ``detail``).
    """
    started = time.perf_counter()
    result: dict[str, Any] = {
        "ok": False,
        "tcp_ok": False,
        "auth_ok": None,
        "udp_ok": False,
        "relay": None,
        "dns_ok": None,
        "ms": None,
        "error": None,
        "stage": None,
        "detail": "",
    }
    writer: Optional[asyncio.StreamWriter] = None
    try:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(str(host), int(port)), timeout=timeout
            )
        except asyncio.TimeoutError:
            result.update(stage="connect", error=f"连接 {host}:{port} 超时（{timeout:g}s）")
            raise
        except (ConnectionRefusedError, OSError) as exc:
            result.update(
                stage="connect", error=f"无法连接 {host}:{port}：{type(exc).__name__}: {exc}"
            )
            raise
        result["tcp_ok"] = True
        result["auth_ok"] = True
        try:
            relay_host, relay_port = await socks5_udp_associate(
                reader, writer, str(host), int(port), username=username, password=password
            )
        except Socks5Error as exc:
            result["stage"] = exc.stage
            result["error"] = str(exc)
            if exc.stage == "auth":
                result["auth_ok"] = False
            raise
        result["relay"] = f"{relay_host}:{relay_port}"
        try:
            udp = await socks5_udp_roundtrip(
                relay_host,
                relay_port,
                dns_server,
                PROBE_DNS_PORT,
                payload=build_dns_query(dns_name),
                timeout=udp_timeout,
            )
        except OSError as exc:
            udp = {"answered": False, "dns_response": False, "elapsed_ms": None, "error": str(exc)}
        result["ms"] = int((time.perf_counter() - started) * 1000)
        if udp.get("answered"):
            result["udp_ok"] = True
            result["dns_ok"] = bool(udp.get("dns_response"))
            result["ok"] = True
            extra = "DNS 响应正常" if result["dns_ok"] else "已收到 UDP 数据"
            result["detail"] = (
                f"TCP 握手正常 · SOCKS5 UDP 转发正常 ({dns_server}:{PROBE_DNS_PORT} {extra}, "
                f"{result['ms']}ms)"
            )
        else:
            result["udp_ok"] = False
            result["dns_ok"] = None
            result["stage"] = "udp"
            result["error"] = (
                f"SOCKS5 UDP ASSOCIATE 成功但 {dns_server}:{PROBE_DNS_PORT} 无回应"
                f"（{udp_timeout:g}s 超时）— 请在 PassWall Socks 配置中开启 UDP"
            )
            result["detail"] = result["error"]
    except Socks5Error as exc:
        result["ms"] = int((time.perf_counter() - started) * 1000)
        result["error"] = str(exc)
        result["stage"] = exc.stage
        if exc.stage in ("auth", "method"):
            result["detail"] = str(exc)
        else:
            # ``exc`` usually already carries the PassWall/UDP hint; only add
            # it for the rarer failure modes so the text never repeats itself.
            result["detail"] = f"TCP 连通但 UDP ASSOCIATE 失败 — {exc}"
            if "PassWall" not in str(exc):
                result["detail"] += (
                    "。请在 PassWall 的 Socks 配置中开启 UDP（VoWiFi 的 IKEv2 需要 UDP 500/4500）"
                )
    except Exception as exc:  # noqa: BLE001 - the probe must never raise
        result["ms"] = result.get("ms") or int((time.perf_counter() - started) * 1000)
        result["error"] = result.get("error") or f"{type(exc).__name__}: {exc}"
        if not result.get("detail"):
            result["detail"] = result["error"]
        result["stage"] = result.get("stage") or "connect"
    finally:
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
            except (OSError, asyncio.TimeoutError):
                pass
    if not result["detail"]:
        result["detail"] = result.get("error") or "探活失败"
    return result


# ---------------------------------------------------------------------------
# 3. Raw probes: DNS, IKEv2 NAT-T (per-SIM diagnostics, optional)
# ---------------------------------------------------------------------------
async def resolve_dns(
    domain: str,
    *,
    port: int = 4500,
    loop: Optional[asyncio.AbstractEventLoop] = None,
    timeout: float = DNS_TIMEOUT,
) -> dict[str, Any]:
    """Resolve ``domain`` (A/AAAA) through the server's resolver."""
    loop = loop or asyncio.get_running_loop()
    started = time.perf_counter()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(domain, port, type=socket.SOCK_DGRAM), timeout=timeout
        )
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "addresses": [],
            "error": f"DNS 解析超时（>{timeout:g}s）",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
    except (socket.gaierror, OSError, UnicodeError) as exc:
        return {
            "ok": False,
            "addresses": [],
            "error": f"DNS 解析失败：{exc}",
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
        }
    addresses: list[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in addresses:
            addresses.append(addr)
    return {
        "ok": bool(addresses),
        "addresses": addresses,
        "error": None if addresses else "DNS 无返回结果",
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


def build_ike_sa_init(spi_i: Optional[int] = None) -> bytes:
    """Minimal RFC 7296 IKE_SA_INIT payload: 28-byte header, no payloads."""
    initiator = spi_i if spi_i is not None else int.from_bytes(os.urandom(8), "big")
    return struct.pack(
        ">QQBBBBII",
        initiator & 0xFFFFFFFFFFFFFFFF,
        0,          # Responder SPI (zero in the first message)
        0,          # Next Payload = No Next Payload
        0x20,       # IKEv2 major version 2, minor 0
        0x08,       # Flags: Initiator
        34,         # Exchange Type: IKE_SA_INIT
        0,          # Message ID
        28,         # Total length
    )


async def probe_udp_ikev2(ip: str, *, port: int = 4500, timeout: float = IKE_TIMEOUT) -> dict[str, Any]:
    """Send ONE non-destructive IKE_SA_INIT probe over UDP 4500 (NAT-T)."""
    loop = asyncio.get_running_loop()
    started = time.perf_counter()
    # RFC 7296 §2.23: ESP-in-UDP datagrams carry a 4-byte non-ESP marker.
    packet = b"\x00\x00\x00\x00" + build_ike_sa_init()
    try:
        family = socket.AF_INET6 if ":" in str(ip) else socket.AF_INET
        infos = await loop.getaddrinfo(str(ip), port, family=family, type=socket.SOCK_DGRAM)
        if not infos:
            return {"ok": False, "status": "send_failed", "error": "无法构造 UDP 目标地址", "elapsed_ms": 0}
        family, socktype, proto, _canon, sockaddr = infos[0]
    except OSError as exc:
        return {"ok": False, "status": "send_failed", "error": f"地址解析失败：{exc}", "elapsed_ms": 0}
    sock = socket.socket(family, socktype, proto)
    sock.setblocking(False)
    try:
        try:
            await loop.sock_connect(sock, sockaddr)
            await loop.sock_sendall(sock, packet)
        except OSError as exc:
            return {
                "ok": False,
                "status": "send_failed",
                "error": f"UDP 包发送失败：{type(exc).__name__}: {exc}",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        try:
            data = await asyncio.wait_for(loop.sock_recv(sock, 2048), timeout=timeout)
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "status": "timeout",
                "error": f"UDP {port} 无响应（{timeout:g}s 内超时）：端口可能被过滤或 ePDG 未在本网段响应",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "bytes": len(packet),
            }
        except ConnectionRefusedError:
            return {
                "ok": False,
                "status": "icmp",
                "error": "收到 ICMP 端口不可达（ePDG 未响应 UDP 4500 UDP NAT-T 直连）",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "bytes": len(packet),
            }
        except OSError as exc:
            return {
                "ok": False,
                "status": "icmp",
                "error": f"UDP 接收套接字错误（ICMP？）：{type(exc).__name__}: {exc}",
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
            }
        return {
            "ok": True,
            "status": "answered",
            "error": None,
            "elapsed_ms": int((time.perf_counter() - started) * 1000),
            "bytes": len(data),
        }
    finally:
        try:
            sock.close()
        except OSError:  # pragma: no cover
            pass


# ---------------------------------------------------------------------------
# 4. Public (API) shapes
# ---------------------------------------------------------------------------
_PROXY_COLUMNS = (
    "id, name, region, host, port, username, password, enabled, last_probe_at,"
    " last_probe_ok, last_udp_ok, last_probe_ms, last_probe_detail, created_at, updated_at"
)

_RULE_COLUMNS = (
    "id, name, enabled, mcc, mnc, iccid, epdg_override, proxy_id, proxy_group, selected_node,"
    " fail_closed, auto_switch, last_probe_at, last_probe_ok, last_probe_ms,"
    " last_probe_detail, created_at, updated_at"
)


def _mask_secret(value: Optional[str]) -> str:
    if not value:
        return ""
    if len(value) <= 4:
        return MASK
    return f"{value[:2]}{MASK}{value[-2:]}" if len(value) > 8 else MASK


def _is_mask(value: Any) -> bool:
    return isinstance(value, str) and ("•" in value)


def public_proxy(row: dict, *, reveal: bool = False) -> dict[str, Any]:
    """SOCKS5 proxy row → API shape. The password is **always** masked.

    The only caller that passes ``reveal=True`` is the sing-box config
    generator, which has to hand the real credential to the sidecar.
    """
    out = dict(row)
    password = out.get("password") or ""
    out["enabled"] = bool(out.get("enabled"))
    for key in ("last_probe_ok", "last_udp_ok"):
        value = out.get(key)
        out[key] = None if value is None else bool(value)
    out["password"] = str(password)
    out["password_set"] = bool(password)
    out["password_masked"] = MASK if password else ""
    out["address"] = f"{out.get('host')}:{out.get('port')}"
    if not reveal:
        out["password"] = MASK if password else ""
    return out


def public_rule(row: dict, proxies: Optional[dict[int, dict]] = None) -> dict[str, Any]:
    """Rule row → API shape (booleans, computed ePDG domain, carrier label)."""
    out = dict(row)
    for key in ("enabled", "fail_closed", "auto_switch"):
        out[key] = bool(out.get(key))
    last_ok = out.get("last_probe_ok")
    out["last_probe_ok"] = None if last_ok is None else bool(last_ok)
    try:
        out["epdg_domain"] = epdg_domain_for(row.get("mcc"), row.get("mnc"), row.get("epdg_override"))
    except ValueError:
        out["epdg_domain"] = ""
    hint = _hint_for(str(row.get("mcc") or ""), str(row.get("mnc") or ""))
    out["carrier_label"] = hint["label"] if hint else ""
    out["plmn"] = plmn_key(row.get("mcc"), row.get("mnc"))
    proxy_id = out.get("proxy_id")
    out["proxy_id"] = None if proxy_id in (None, "") else int(proxy_id)
    proxy = (proxies or {}).get(out["proxy_id"]) if out["proxy_id"] else None
    out["proxy_name"] = (proxy or {}).get("name") or ""
    out["proxy_address"] = (proxy or {}).get("address") or ""
    out["proxy_available"] = bool(proxy and proxy.get("enabled"))
    return out


def public_config(config: dict[str, Any]) -> dict[str, Any]:
    """Full egress config (nothing secret lives here any more)."""
    out = dict(DEFAULT_EGRESS_CONFIG)
    out.update(config or {})
    return out


def slot_domain(slot: dict) -> Optional[str]:
    """Computed ePDG FQDN for one ``SlotInfo`` (``None`` when PLMN missing)."""
    key = plmn_key(slot.get("mcc"), slot.get("mnc"))
    if key is None:
        return None
    try:
        return epdg_domain_for(slot.get("mcc"), slot.get("mnc"))
    except ValueError:
        return None


def active_label(target: Optional[dict], proxies: Optional[dict[int, dict]] = None) -> str:
    """Human readable one-liner for the current egress ("HK SOCKS5 …")."""
    if not target:
        return "未知"
    if target.get("outbound") == "block":
        return "Fail-Closed 已阻断"
    if target.get("outbound") == "direct" or not target.get("proxy_id"):
        return "全部直连"
    proxy = (proxies or {}).get(target["proxy_id"]) or {}
    name = proxy.get("name") or f"#{target['proxy_id']}"
    address = proxy.get("address") or ""
    return f"PassWall {name} SOCKS5" + (f" ({address})" if address else "")


def validate_epdg_override(value: str) -> str:
    """Reject an obviously bogus custom ePDG hostname."""
    host = (value or "").strip().lower()
    if not host:
        return ""
    if len(host) > 253:
        raise ValueError("自定义 ePDG 域名过长（最多 253 个字符）")
    if any(ch.isspace() for ch in host):
        raise ValueError("自定义 ePDG 域名不能包含空格")
    allowed = set("abcdefghijklmnopqrstuvwxyz0123456789.-_")
    if not set(host) <= allowed:
        raise ValueError("自定义 ePDG 域名只能包含字母、数字、点、连字符")
    if ".." in host or host.startswith(".") or host.endswith("."):
        raise ValueError("自定义 ePDG 域名格式无效")
    return host


def validate_socks_host(value: str) -> str:
    """Validate a PassWall SOCKS5 host (LAN IP or hostname)."""
    host = (value or "").strip()
    if not host:
        raise ValueError("SOCKS5 主机地址不能为空")
    if len(host) > 253:
        raise ValueError("SOCKS5 主机地址过长（最多 253 个字符）")
    if any(ch.isspace() for ch in host) or "/" in host or "://" in host:
        raise ValueError("SOCKS5 主机地址不能包含空格、斜杠或协议前缀（只填 IP / 主机名）")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        allowed = set("abcdefghijklmnopqrstuvwxyz0123456789.-_")
        if not set(host.lower()) <= allowed:
            raise ValueError("SOCKS5 主机地址格式无效") from None
    return host


async def _await_if_needed(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


# ---------------------------------------------------------------------------
# 5. Service
# ---------------------------------------------------------------------------
class EgressService:
    """SOCKS5 pool CRUD + per-SIM rules + sing-box config apply + auto-switch."""

    def __init__(
        self,
        db: Database,
        hub,
        live,
        *,
        slot_provider: Optional[Callable[[], list[dict]]] = None,
        clock: Callable[[], int] = now_ms,
        dns_resolver: Optional[Callable[[str], Any]] = None,
        ike_prober: Optional[Callable[[str], Any]] = None,
        socks_prober: Optional[Callable[..., Any]] = None,
        config_dir: Optional[str | Path] = None,
    ) -> None:
        self.db = db
        self.hub = hub
        self.live = live
        self.clock = clock
        self._slot_provider = slot_provider
        self._dns_resolver = dns_resolver
        self._ike_prober = ike_prober
        self._socks_prober = socks_prober
        #: Directory the generated sidecar files land in (``<DATA_DIR>/egress``).
        self.config_dir = Path(config_dir) if config_dir else Path("data") / "egress"
        # The last effective target we wrote, as
        # ``(mode, mcc, mnc, outbound, proxy_id)`` — repeated heartbeats carry
        # the same slots and must never rewrite/reload the sidecar config.
        self._last_applied: Optional[tuple] = None
        self._switch_lock: Optional[asyncio.Lock] = None

    # ------------------------------------------------------------- config
    def get_config(self) -> dict[str, Any]:
        return self.db.get_egress_config()

    def save_config(self, updates: Any, *, actor: str = "webui") -> dict[str, Any]:
        """Merge a partial update (pydantic body or dict) into the stored config."""
        if hasattr(updates, "model_dump"):
            updates = updates.model_dump(exclude_none=True)
        cur = self.get_config()
        for key, _default in DEFAULT_EGRESS_CONFIG.items():
            if key not in (updates or {}):
                continue
            if key in ("custom_bypass_domains", "custom_bypass_cidrs"):
                continue  # handled below (needs the validators)
            cur[key] = (updates or {})[key]
        if "custom_bypass_domains" in (updates or {}):
            cur["custom_bypass_domains"] = by_domain(updates["custom_bypass_domains"])
        if "custom_bypass_cidrs" in (updates or {}):
            cur["custom_bypass_cidrs"] = by_cidr(updates["custom_bypass_cidrs"])
        if cur.get("mode") not in EGRESS_MODES:
            cur["mode"] = DEFAULT_EGRESS_CONFIG["mode"]
        if cur.get("default_action") not in EGRESS_DEFAULT_ACTIONS:
            cur["default_action"] = DEFAULT_EGRESS_CONFIG["default_action"]
        if cur.get("inbound_mode") not in EGRESS_INBOUND_MODES:
            cur["inbound_mode"] = DEFAULT_EGRESS_CONFIG["inbound_mode"]
        for key in ("lan_dns", "remote_dns"):
            cur[key] = str(cur.get(key) or "").strip() or DEFAULT_EGRESS_CONFIG[key]
        for key in ("tun_address", "config_output_path"):
            cur[key] = str(cur.get(key) or "").strip()
        if not cur["tun_address"]:
            cur["tun_address"] = DEFAULT_EGRESS_CONFIG["tun_address"]
        # ``reload_command`` is deliberately *not* taken from the request body:
        # it only ever comes from the GATEWAY_EGRESS_RELOAD_CMD env var, so the
        # WebUI can never turn itself into a shell.
        cur["reload_command"] = self.reload_command()
        manual = cur.get("manual_proxy_id")
        if manual is not None and self.get_proxy(int(manual)) is None:
            cur["manual_proxy_id"] = None
        saved = self.db.set_egress_config(cur)
        self.live.audit(
            "egress",
            "config",
            message=(
                f"{'启用' if saved['enabled'] else '停用'} VoWiFi 出口网关"
                f"（模式：{saved['mode']}，入站：{saved['inbound_mode']}）"
            ),
            detail=json.dumps(saved, ensure_ascii=False),
            actor=actor,
        )
        return saved

    @staticmethod
    def reload_command() -> str:
        """Operator-configured reload shell (env only — never from the WebUI)."""
        return (os.environ.get("GATEWAY_EGRESS_RELOAD_CMD") or "").strip()

    # ------------------------------------------------------------- helpers
    def _slots(self) -> list[dict]:
        if self._slot_provider is not None:
            try:
                return list(self._slot_provider() or [])
            except Exception:  # pragma: no cover - defensive
                return []
        state = getattr(self.hub, "state", None)
        if state is not None and getattr(state, "slots_known", False):
            return list(getattr(state, "slots", []) or [])
        try:
            return self.db.cached_slots()
        except Exception:  # pragma: no cover - defensive
            return []

    def _lock(self) -> asyncio.Lock:
        if self._switch_lock is None:
            self._switch_lock = asyncio.Lock()
        return self._switch_lock

    @staticmethod
    def _proxy_map(rows: Iterable[dict]) -> dict[int, dict]:
        """``{id: row}`` with derived ``address`` and tri-state probe booleans.

        The rows stay *raw* (real ``password``) because the generated sing-box
        config and every internal helper read them; :func:`public_proxy` is
        what masks them for the API. ``address`` is added here so helpers that
        only need a label never have to rebuild it.

        ``last_probe_ok`` / ``last_udp_ok`` are tri-state: ``None`` = never
        probed, ``True`` = passed, ``False`` = *explicitly* failed. Fail-Closed
        keys on the explicit ``False``, so the SQLite ``0``/``1`` integers are
        normalised exactly once, here.
        """
        out: dict[int, dict] = {}
        for row in rows:
            entry = dict(row)
            entry["address"] = f"{entry.get('host')}:{entry.get('port')}"
            entry["enabled"] = bool(entry.get("enabled"))
            for key in ("last_probe_ok", "last_udp_ok"):
                value = entry.get(key)
                entry[key] = None if value is None else bool(value)
            out[int(entry["id"])] = entry
        return out

    # ------------------------------------------------------------ proxies
    def list_proxies(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = f"SELECT {_PROXY_COLUMNS} FROM socks_proxies"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY region, name, id"
        return [public_proxy(r) for r in self.db.query(sql)]

    def get_proxy_row(self, proxy_id: int) -> Optional[dict[str, Any]]:
        return self.db.query_one(
            f"SELECT {_PROXY_COLUMNS} FROM socks_proxies WHERE id = ?", (proxy_id,)
        )

    def get_proxy(self, proxy_id: int, *, reveal: bool = False) -> Optional[dict[str, Any]]:
        row = self.get_proxy_row(proxy_id)
        return None if row is None else public_proxy(row, reveal=reveal)

    def create_proxy(self, data: dict[str, Any]) -> dict[str, Any]:
        host = validate_socks_host(data.get("host"))
        try:
            port = int(data.get("port"))
        except (TypeError, ValueError):
            raise ValueError(f"SOCKS5 端口必须是 1–65535 的整数（收到 {data.get('port')!r}）") from None
        if not (1 <= port <= 65535):
            raise ValueError(f"SOCKS5 端口必须是 1–65535 的整数（收到 {port}）")
        name = str(data.get("name") or "").strip() or f"{host}:{port}"
        now = self.clock()
        new_id = self.db.execute(
            "INSERT INTO socks_proxies(name, region, host, port, username, password, enabled,"
            " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                name,
                str(data.get("region") or "").strip(),
                host,
                port,
                str(data.get("username") or "").strip(),
                str(data.get("password") or ""),
                int(bool(data.get("enabled", True))),
                now,
                now,
            ),
        )
        row = self.get_proxy_row(new_id)
        assert row is not None
        return public_proxy(row)

    def update_proxy(self, proxy_id: int, changes: dict[str, Any]) -> dict[str, Any]:
        row = self.get_proxy_row(proxy_id)
        if row is None:
            raise KeyError(proxy_id)
        merged = dict(row)
        for key, value in (changes or {}).items():
            if key == "host":
                merged["host"] = validate_socks_host(value)
            elif key == "port":
                try:
                    port = int(value)
                except (TypeError, ValueError):
                    raise ValueError(f"SOCKS5 端口必须是 1–65535 的整数（收到 {value!r}）") from None
                if not (1 <= port <= 65535):
                    raise ValueError(f"SOCKS5 端口必须是 1–65535 的整数（收到 {port}）")
                merged["port"] = port
            elif key == "name":
                merged["name"] = str(value or "").strip() or merged["name"]
            elif key == "region":
                merged["region"] = str(value or "").strip()
            elif key == "username":
                merged["username"] = str(value or "").strip()
            elif key == "password":
                if _is_mask(value):
                    continue  # UI echoed the mask → keep the stored password
                merged["password"] = str(value or "")
            elif key == "enabled":
                merged["enabled"] = int(bool(value))
        self.db.execute(
            "UPDATE socks_proxies SET name=?, region=?, host=?, port=?, username=?, password=?,"
            " enabled=?, updated_at=? WHERE id=?",
            (
                merged["name"],
                merged.get("region") or "",
                merged["host"],
                int(merged["port"]),
                merged.get("username") or "",
                merged.get("password") or "",
                int(merged.get("enabled") or 0),
                self.clock(),
                proxy_id,
            ),
        )
        updated = self.get_proxy_row(proxy_id)
        assert updated is not None
        return public_proxy(updated)

    def store_probe_result(self, proxy_id: int, result: dict[str, Any]) -> dict[str, Any]:
        """Persist one probe outcome (``last_probe_*``) on the proxy row."""
        ok = bool(result.get("ok"))
        udp_ok = result.get("udp_ok")
        self.db.execute(
            "UPDATE socks_proxies SET last_probe_at=?, last_probe_ok=?, last_udp_ok=?,"
            " last_probe_ms=?, last_probe_detail=?, updated_at=? WHERE id=?",
            (
                self.clock(),
                1 if ok else 0,
                None if udp_ok is None else (1 if udp_ok else 0),
                result.get("ms"),
                str(result.get("detail") or "")[:2000],
                self.clock(),
                proxy_id,
            ),
        )
        row = self.get_proxy_row(proxy_id)
        assert row is not None
        return public_proxy(row)

    def delete_proxy(self, proxy_id: int) -> bool:
        """Delete a SOCKS5 node and detach every reference to it."""
        if self.get_proxy_row(proxy_id) is None:
            return False
        self.db.clear_proxy_references(proxy_id)
        self.db.execute("DELETE FROM socks_proxies WHERE id = ?", (proxy_id,))
        return True

    async def probe_proxy(self, proxy_id: int, *, actor: str = "webui") -> dict[str, Any]:
        """Run the real RFC 1928 TCP + UDP ASSOCIATE probe against one node."""
        row = self.get_proxy_row(proxy_id)
        if row is None:
            raise KeyError(proxy_id)
        result = await self.run_socks_probe(
            row["host"],
            int(row["port"]),
            username=row.get("username") or "",
            password=row.get("password") or "",
        )
        stored = self.store_probe_result(proxy_id, result)
        self.live.audit(
            "egress",
            "probe",
            status="ok" if result.get("ok") else "failed",
            related_id=proxy_id,
            message=(
                f"SOCKS5 探活 {row['host']}:{row['port']}：{'通过' if result.get('ok') else '失败'}"
                + (f"（{result.get('ms')}ms）" if result.get("ms") is not None else "")
            ),
            detail=str(result.get("detail") or "")[:500],
            actor=actor,
        )
        self.live.broadcast_soon(
            "egress",
            {"event": "probe", "proxy_id": proxy_id, "result": result, "proxy": stored},
        )
        return {"proxy": stored, "result": result}

    async def run_socks_probe(self, host: str, port: int, *, username: str = "", password: str = "") -> dict[str, Any]:
        """Dispatch on the (optional) injected ``socks_prober`` test hook."""
        if self._socks_prober is not None:
            value = self._socks_prober(host, port, username=username, password=password)
            result = await _await_if_needed(value)
            if not isinstance(result, dict):  # pragma: no cover - defensive
                result = {"ok": False, "tcp_ok": False, "udp_ok": False, "error": "探针返回无效结果",
                          "detail": "探针返回无效结果"}
            result.setdefault("detail", result.get("error") or "")
            return result
        return await probe_socks5_proxy(host, port, username=username, password=password)

    # -------------------------------------------------------------- rules
    def list_rules(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        sql = f"SELECT {_RULE_COLUMNS} FROM egress_rules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY mcc, mnc, id"
        proxies = self._proxy_map(self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies"))
        return [public_rule(r, proxies) for r in self.db.query(sql)]

    def get_row(self, rule_id: int) -> Optional[dict[str, Any]]:
        return self.db.query_one(f"SELECT {_RULE_COLUMNS} FROM egress_rules WHERE id = ?", (rule_id,))

    def get_rule(self, rule_id: int) -> Optional[dict[str, Any]]:
        row = self.get_row(rule_id)
        if row is None:
            return None
        proxies = self._proxy_map(self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies"))
        return public_rule(row, proxies)

    def _check_proxy_id(self, value: Any) -> Optional[int]:
        if value is None or value == "":
            return None
        try:
            proxy_id = int(value)
        except (TypeError, ValueError):
            raise ValueError(f"proxy_id 必须是整数（收到 {value!r}）") from None
        if self.get_proxy_row(proxy_id) is None:
            raise ValueError(f"SOCKS5 节点 #{proxy_id} 不存在")
        return proxy_id

    def create_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        mcc, mnc = self._clean_plmn(data.get("mcc"), data.get("mnc"))
        name = str(data.get("name") or "").strip() or self._default_name(mcc, mnc)
        override = str(data.get("epdg_override") or "").strip().lower() or None
        if override:
            validate_epdg_override(override)
        proxy_id = self._check_proxy_id(data.get("proxy_id"))
        now = self.clock()
        new_id = self.db.execute(
            "INSERT INTO egress_rules(name, enabled, mcc, mnc, iccid, epdg_override, proxy_id,"
            " proxy_group, selected_node, fail_closed, auto_switch, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                name,
                int(bool(data.get("enabled", True))),
                mcc,
                mnc,
                str(data.get("iccid") or "").strip() or None,
                override,
                proxy_id,
                str(data.get("proxy_group") or "").strip(),
                str(data.get("selected_node") or "").strip(),
                int(bool(data.get("fail_closed", True))),
                int(bool(data.get("auto_switch", True))),
                now,
                now,
            ),
        )
        rule = self.get_rule(new_id)
        assert rule is not None
        return rule

    def update_rule(self, rule_id: int, changes: dict[str, Any]) -> dict[str, Any]:
        row = self.get_row(rule_id)
        if row is None:
            raise KeyError(rule_id)
        merged = dict(row)
        for key, value in (changes or {}).items():
            if key in ("mcc", "mnc"):
                continue  # PLMN is the identity of the rule; recreate to change it
            if key == "epdg_override":
                override = str(value or "").strip().lower() or None
                if override:
                    validate_epdg_override(override)
                merged["epdg_override"] = override
            elif key in ("enabled", "fail_closed", "auto_switch"):
                merged[key] = int(bool(value))
            elif key == "proxy_id":
                merged["proxy_id"] = self._check_proxy_id(value)
            elif key == "name":
                merged["name"] = str(value or "").strip() or merged["name"]
            elif key == "iccid":
                merged["iccid"] = str(value or "").strip() or None
            elif key in ("proxy_group", "selected_node"):
                merged[key] = str(value or "").strip()
        merged["updated_at"] = self.clock()
        self.db.execute(
            "UPDATE egress_rules SET name=?, enabled=?, iccid=?, epdg_override=?, proxy_id=?,"
            " proxy_group=?, selected_node=?, fail_closed=?, auto_switch=?, updated_at=? WHERE id=?",
            (
                merged["name"],
                int(merged["enabled"]),
                merged.get("iccid"),
                merged.get("epdg_override"),
                merged.get("proxy_id"),
                merged.get("proxy_group") or "",
                merged.get("selected_node") or "",
                int(merged["fail_closed"]),
                int(merged["auto_switch"]),
                merged["updated_at"],
                rule_id,
            ),
        )
        rule = self.get_rule(rule_id)
        assert rule is not None
        return rule

    def delete_rule(self, rule_id: int) -> bool:
        if self.get_row(rule_id) is None:
            return False
        self.db.execute("DELETE FROM egress_rules WHERE id = ?", (rule_id,))
        return True

    @staticmethod
    def _clean_plmn(mcc: Any, mnc: Any) -> tuple[str, str]:
        mcc_s, _mnc3 = normalize_plmn(mcc, mnc)
        return mcc_s, str(mnc or "").strip()

    @staticmethod
    def _default_name(mcc: str, mnc: str) -> str:
        hint = _hint_for(mcc, mnc)
        return f"{hint['label']} ({mcc}-{mnc})" if hint else f"MCC {mcc} / MNC {mnc}"

    def find_rule_for(
        self,
        mcc: Any,
        mnc: Any,
        iccid: Optional[str] = None,
        *,
        enabled_only: bool = True,
    ) -> Optional[dict[str, Any]]:
        """Rule matching a PLMN (an ICCID-pinned rule wins over a generic one)."""
        key = plmn_key(mcc, mnc)
        if key is None:
            return None
        sql = (
            f"SELECT {_RULE_COLUMNS} FROM egress_rules WHERE mcc = ? AND mnc = ?"
            + (" AND enabled = 1" if enabled_only else "")
            + " ORDER BY id DESC"
        )
        proxies = self._proxy_map(self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies"))
        rows = [public_rule(r, proxies) for r in self.db.query(sql, (str(mcc).strip(), str(mnc).strip()))]
        if iccid:
            for row in rows:
                if row.get("iccid") and row["iccid"] == iccid:
                    return row
        for row in rows:
            if not row.get("iccid"):
                return row
        return rows[0] if rows else None

    def match_slots(self, slots: Iterable[dict]) -> list[dict[str, Any]]:
        """Which slots currently have a rule (``active_matches`` in /status)."""
        out: list[dict[str, Any]] = []
        for slot in slots or ():
            if not isinstance(slot, dict):
                continue
            key = plmn_key(slot.get("mcc"), slot.get("mnc"))
            if key is None:
                continue
            rule = self.find_rule_for(slot.get("mcc"), slot.get("mnc"))
            hint = _hint_for(str(slot.get("mcc") or ""), str(slot.get("mnc") or ""))
            out.append(
                {
                    "slot_index": slot.get("slot_index"),
                    "mcc": str(slot.get("mcc")),
                    "mnc": str(slot.get("mnc")),
                    "plmn": key,
                    "carrier": slot.get("carrier"),
                    "carrier_label": hint["label"] if hint else "",
                    "is_vowifi": bool(slot.get("is_vowifi")),
                    "network_type": slot.get("network_type"),
                    "epdg_domain": slot_domain(slot) or "",
                    "rule_id": rule["id"] if rule else None,
                    "rule_name": rule["name"] if rule else None,
                    "proxy_id": rule["proxy_id"] if rule else None,
                    "proxy_name": rule["proxy_name"] if rule else "",
                    "proxy_address": rule["proxy_address"] if rule else "",
                    "fail_closed": rule["fail_closed"] if rule else None,
                    "matched": rule is not None,
                }
            )
        return out

    # ----------------------------------------------------- active SIM
    def active_slot(self, slots: Iterable[dict]) -> Optional[dict]:
        """Pick the slot whose SIM is active (VoWiFi / IWLAN / LEODED) first."""
        candidates: list[dict] = []
        for pos, slot in enumerate(slots or ()):
            if not isinstance(slot, dict):
                continue
            state = str(slot.get("sim_state") or "").upper()
            if state and state not in ("LOADED", "PRESENT", "READY", "UNKNOWN"):
                continue
            if plmn_key(slot.get("mcc"), slot.get("mnc")) is None:
                continue
            candidates.append(slot)
        if not candidates:
            return None
        if len(candidates) == 1:
            return candidates[0]

        def _rank(slot: dict) -> tuple[int, int]:
            net = str(slot.get("network_type") or "").upper()
            live = bool(slot.get("is_vowifi")) or net in ("IWLAN", "LEODED")
            try:
                idx = int(slot.get("slot_index") or 0)
            except (TypeError, ValueError):
                idx = 0
            return (0 if live else 1, idx)

        return sorted(candidates, key=_rank)[0]

    # ------------------------------------------------------- resolution
    def resolve_active_target(
        self,
        slots: Optional[Iterable[dict]] = None,
        *,
        config: Optional[dict[str, Any]] = None,
        proxies: Optional[dict[int, dict]] = None,
        rules: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Decide which outbound carries the phone's non-bypass traffic, and why.

        Returns ``{outbound, proxy_id, proxy, action, rule, plmn, slot_index,
        fail_closed, detail}`` where ``outbound`` is ``"direct"``, ``"block"``
        or ``"socks-<id>"``. Pure function of (config, proxies, rules, slots),
        so the WebUI can explain the choice and tests can pin every branch.
        """
        cfg = config if config is not None else self.get_config()
        proxy_rows = proxies if proxies is not None else self._proxy_map(
            self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies")
        )
        rule_rows = rules if rules is not None else [
            public_rule(r, proxy_rows) for r in self.db.query(f"SELECT {_RULE_COLUMNS} FROM egress_rules")
        ]
        slot_list = list(slots) if slots is not None else self._slots()
        mode = cfg.get("mode") or "auto"
        target: dict[str, Any] = {
            "outbound": "direct",
            "proxy_id": None,
            "proxy": None,
            "action": "direct",
            "rule": None,
            "plmn": None,
            "slot_index": None,
            "fail_closed": False,
            "detail": "",
        }

        def _use_proxy(proxy_id: int, reason: str, fail_closed: bool) -> dict[str, Any]:
            proxy = proxy_rows.get(int(proxy_id))
            if proxy is None or not proxy.get("enabled"):
                # A rule pinned to a node that was deleted/disabled cannot be
                # honoured; Fail-Closed must never silently fall back to direct.
                outbound = "block" if fail_closed else "direct"
                target.update(
                    outbound=outbound,
                    proxy_id=int(proxy_id),
                    proxy=None,
                    action="block" if fail_closed else "direct",
                    fail_closed=fail_closed,
                    detail=(
                        "绑定的 SOCKS5 节点已删除或停用，已触发 Fail-Closed 阻断"
                        if fail_closed
                        else "绑定的 SOCKS5 节点已删除或停用，回落直连"
                    ),
                )
                return target
            if fail_closed and proxy.get("last_probe_ok") is False:
                target.update(
                    outbound="block",
                    proxy_id=int(proxy_id),
                    proxy=public_proxy(proxy),
                    action="block",
                    fail_closed=True,
                    detail="节点 UDP 探活失败，已触发 Fail-Closed 阻断",
                )
                return target
            target.update(
                outbound=socks_tag(proxy_id),
                proxy_id=int(proxy_id),
                proxy=public_proxy(proxy),
                action="proxy",
                fail_closed=fail_closed,
                detail=reason,
            )
            return target

        if not cfg.get("enabled"):
            target["detail"] = "出口网关未启用：全部直连"
            return target

        if mode == "direct":
            target["detail"] = "手动设为全部直连"
            return target

        if mode == "block":
            target.update(outbound="block", action="block", fail_closed=True,
                          detail="手动阻断（Fail-Closed）")
            return target

        if mode == "manual":
            manual = cfg.get("manual_proxy_id")
            if manual is None:
                target.update(
                    outbound="block",
                    action="block",
                    fail_closed=True,
                    detail="手动模式但未选择 SOCKS5 节点，已触发 Fail-Closed 阻断",
                )
                return target
            target["plmn"] = None
            return _use_proxy(int(manual), f"手动指定节点 #{manual}", True)

        # ---- auto: follow the active SIM -----------------------------------
        slot = self.active_slot(slot_list)
        if slot is not None:
            target["slot_index"] = slot.get("slot_index")
            target["plmn"] = plmn_key(slot.get("mcc"), slot.get("mnc"))
            plmn = target["plmn"]
            rule = next(
                (
                    r
                    for r in rule_rows
                    if r.get("enabled")
                    and r.get("auto_switch")
                    and plmn_key(r.get("mcc"), r.get("mnc")) == plmn
                ),
                None,
            )
            if rule is not None:
                target["rule"] = rule
                if rule.get("proxy_id") is not None:
                    carrier = rule.get("carrier_label") or ""
                    reason = f"自动跟随 {plmn}" + (f" ({carrier})" if carrier else "")
                    return _use_proxy(
                        int(rule["proxy_id"]),
                        f"{reason} → 规则「{rule.get('name')}」",
                        bool(rule.get("fail_closed", True)),
                    )
                fail_closed = bool(rule.get("fail_closed", True))
                if fail_closed:
                    target.update(
                        outbound="block",
                        action="block",
                        fail_closed=True,
                        detail=f"规则「{rule.get('name')}」未绑定 SOCKS5 节点，已触发 Fail-Closed 阻断",
                    )
                    return target
                target["detail"] = f"规则「{rule.get('name')}」未绑定 SOCKS5，回落直连"
                return target
            target["detail"] = f"当前 SIM {plmn} 无匹配规则"
        else:
            target["detail"] = "尚未收到 SIM 信息（等待 Agent 上报 MCC/MNC）"

        # no rule matched → default_action
        if (cfg.get("default_action") or "direct") == "block":
            target.update(
                outbound="block",
                action="block",
                fail_closed=True,
                detail=target["detail"] + " · 默认动作为阻断（Fail-Closed）",
            )
            return target
        target["detail"] = target["detail"] + " · 默认动作为直连"
        return target

    # --------------------------------------------------- sing-box config
    def output_path(self, config: Optional[dict[str, Any]] = None) -> Path:
        """Where ``sing-box.json`` is written (``config_output_path`` or default)."""
        cfg = config if config is not None else self.get_config()
        raw = str(cfg.get("config_output_path") or "").strip()
        if raw:
            return Path(raw).expanduser()
        return self.config_dir / "sing-box.json"

    def build_singbox_config(
        self,
        target: dict[str, Any],
        *,
        config: Optional[dict[str, Any]] = None,
        proxies: Optional[dict[int, dict]] = None,
    ) -> dict[str, Any]:
        """Generate a clean **sing-box 1.11+/1.12** JSON config for the sidecar.

        Guarantees enforced here (they are the whole point of the module):

        * **Zero Fake-IP** — both DNS servers are plain ``udp`` resolvers and
          there is not a single ``fakeip`` address anywhere.
        * ``ip_is_private → direct`` is the first routing rule after the DNS
          hijack, so LAN access and the Android agent WebSocket never leave
          the box.
        * Non-bypass traffic ends at ``route.final = socks-<id>`` (the active
          PassWall node) and DNS for it goes through that same node
          (``dns-remote … detour: socks-<id>``).
        * Fail-Closed is a catch-all ``{"action": "reject"}`` rule, never a
          legacy ``block`` outbound (removed in sing-box 1.11).
        """
        cfg = config if config is not None else self.get_config()
        proxy_rows = proxies if proxies is not None else self._proxy_map(
            self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies")
        )
        outbound = target.get("outbound") or "direct"
        active_id = target.get("proxy_id") if outbound.startswith("socks-") else None
        active_tag = socks_tag(active_id) if active_id else None
        lan_dns = str(cfg.get("lan_dns") or DEFAULT_EGRESS_CONFIG["lan_dns"])
        remote_dns = str(cfg.get("remote_dns") or DEFAULT_EGRESS_CONFIG["remote_dns"])
        dns_port = int(cfg.get("dns_listen_port") or 53)
        tproxy_port = int(cfg.get("tproxy_port") or 7895)

        # ---- DNS (real IP only) -------------------------------------------
        dns_servers: list[dict[str, Any]] = [
            {"type": "udp", "tag": TAG_DNS_LOCAL, "server": lan_dns, "detour": TAG_DIRECT},
        ]
        dns_rules: list[dict[str, Any]] = []
        if active_tag:
            dns_servers.append(
                {"type": "udp", "tag": TAG_DNS_REMOTE, "server": remote_dns, "detour": active_tag}
            )
            dns_final = TAG_DNS_REMOTE
        else:
            # No node: never invent one. All DNS goes to the LAN resolver so a
            # "direct" mode keeps working identically.
            dns_servers[0]["server"] = lan_dns
            dns_final = TAG_DNS_LOCAL

        # Direct-bypass domains resolve through the LAN resolver; everything
        # else ends up at dns-remote (i.e. the active PassWall node).
        rule_sets = flat_rule_sets(cfg)
        if rule_sets:
            dns_rules.append({"rule_set": rule_sets, "server": TAG_DNS_LOCAL})
        custom_domains = by_domain(cfg.get("custom_bypass_domains") or [])
        if custom_domains:
            dns_rules.append({"domain_suffix": custom_domains, "server": TAG_DNS_LOCAL})
        bypass_cidrs = by_cidr(cfg.get("custom_bypass_cidrs") or [])
        if bypass_cidrs:
            dns_rules.append({"ip_cidr": bypass_cidrs, "server": TAG_DNS_LOCAL})
        # Private LAN names resolve locally as well (the resolver is on-LAN).
        dns_rules.append({"ip_is_private": True, "server": TAG_DNS_LOCAL})

        dns: dict[str, Any] = {
            "servers": dns_servers,
            "rules": dns_rules,
            "final": dns_final,
            "strategy": "prefer_ipv4",
            "independent_cache": True,
        }

        # ---- inbounds -----------------------------------------------------
        inbounds: list[dict[str, Any]] = []
        if (cfg.get("inbound_mode") or "tproxy") == "tun":
            inbounds.append(
                {
                    "type": "tun",
                    "tag": "tun-in",
                    "address": [str(cfg.get("tun_address") or DEFAULT_EGRESS_CONFIG["tun_address"])],
                    "auto_route": True,
                    "strict_route": True,
                    "stack": "system",
                    "sniff": True,
                }
            )
        else:
            inbounds.append(
                {
                    "type": "direct",
                    "tag": "dns-in",
                    "listen": "0.0.0.0",
                    "listen_port": dns_port,
                    # The phone's Static Wi-Fi DNS points here → answered by
                    # dns-remote through the active SOCKS5 (real IPs only).
                }
            )
            inbounds.append(
                {
                    "type": "tproxy",
                    "tag": "tproxy-in",
                    "listen": "0.0.0.0",
                    "listen_port": tproxy_port,
                    "network": "tcp,udp",
                    "sniff": True,
                }
            )

        # ---- outbounds: direct + every enabled SOCKS5 node ----------------
        outbounds: list[dict[str, Any]] = [{"type": "direct", "tag": TAG_DIRECT}]
        for proxy_id in sorted(proxy_rows):
            proxy = proxy_rows[proxy_id]
            if not proxy.get("enabled"):
                continue
            entry: dict[str, Any] = {
                "type": "socks",
                "tag": socks_tag(proxy_id),
                "server": proxy["host"],
                "server_port": int(proxy["port"]),
                "version": "5",
                "udp_over_tcp": False,
            }
            if proxy.get("username"):
                entry["username"] = proxy["username"]
            if proxy.get("password"):
                entry["password"] = proxy["password"]
            outbounds.append(entry)

        # ---- route rules --------------------------------------------------
        route_rules: list[dict[str, Any]] = [{"protocol": "dns", "action": "hijack-dns"}]
        rules_after_dns: list[dict[str, Any]] = []
        # 1. ALWAYS first: private LAN stays local (agent WebSocket, SSH, …)
        rules_after_dns.append({"ip_is_private": True, "outbound": TAG_DIRECT})
        # 2. official bypass rule-sets, grouped by the switch that enables them
        #    (xiaomi/apple → google → china → custom), so the reason a packet
        #    was sent direct is obvious when reading the config.
        for toggle in ("bypass_xiaomi_apple", "bypass_google", "bypass_china"):
            names = enabled_rule_sets(cfg).get(toggle) or []
            if names:
                rules_after_dns.append({"rule_set": names, "outbound": TAG_DIRECT})
        # 3. user blacklists (custom domains / CIDRs) sit right next to them
        if custom_domains:
            rules_after_dns.append({"domain_suffix": custom_domains, "outbound": TAG_DIRECT})
        if bypass_cidrs:
            rules_after_dns.append({"ip_cidr": bypass_cidrs, "outbound": TAG_DIRECT})
        # 6. Fail-Closed: reject everything that is left
        if outbound == "block":
            rules_after_dns.append({"action": "reject"})
        route_rules.extend(rules_after_dns)

        if active_tag:
            final = active_tag
        elif outbound == "block":
            # every non-bypass packet was already rejected above; the final
            # outbound can only be hit by bypassed traffic, which is direct.
            final = TAG_DIRECT
        else:
            final = TAG_DIRECT

        route: dict[str, Any] = {
            "auto_detect_interface": True,
            "default_domain_resolver": TAG_DNS_LOCAL,
            "rules": route_rules,
            "final": final,
        }
        if rule_sets:
            # Binary `.srs` rule-sets from SagerNet (compiled from
            # v2fly/domain-list-community + geoip). They are downloaded through
            # the ACTIVE SOCKS5 node when one is selected, so the initial fetch
            # never leaks the home IP — and sing-box refreshes them itself.
            download_detour = active_tag or TAG_DIRECT
            route["rule_set"] = [
                {
                    "type": "remote",
                    "tag": name,
                    "format": "binary",
                    "url": RULE_SET_SOURCES[name],
                    "download_detour": download_detour,
                    "update_interval": RULE_SET_UPDATE_INTERVAL,
                }
                for name in rule_sets
            ]

        doc: dict[str, Any] = {
            # A short machine-readable header lets the sidecar (and `sing-box
            # check`) tell a gateway config from an unrelated file.
            "log": {"level": "warn", "timestamp": True},
            "dns": dns,
            "inbounds": inbounds,
            "outbounds": outbounds,
            "route": route,
        }
        return doc

    @staticmethod
    def bypass_domains(cfg: dict[str, Any]) -> list[str]:
        """Sample bypass domains for the UI/preview (routing uses rule-sets).

        The real routing decision is made by the official ``geosite-*`` /
        ``geoip-cn`` rule-sets; this helper only feeds documentation surfaces
        so they never duplicate a hand-typed list.
        """
        domains: list[str] = []
        if cfg.get("bypass_xiaomi_apple"):
            domains.extend(BYPASS_XIAOMI_APPLE_DOMAINS)
        if cfg.get("bypass_google"):
            domains.extend(BYPASS_GOOGLE_DOMAINS)
        if cfg.get("bypass_china"):
            domains.extend(BYPASS_CHINA_DOMAINS)
        domains.extend(by_domain(cfg.get("custom_bypass_domains") or []))
        out: list[str] = []
        for domain in domains:
            if domain not in out:
                out.append(domain)
        return out

    # ------------------------------------------------------------- apply
    def build_payload(self, *, trigger: str = "manual") -> dict[str, Any]:
        """Resolve the target and build both documents **without** writing."""
        cfg = self.get_config()
        slots = self._slots()
        proxies = self._proxy_map(self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies"))
        target = self.resolve_active_target(slots, config=cfg, proxies=proxies)
        doc = self.build_singbox_config(target, config=cfg, proxies=proxies)
        return {
            "config": cfg,
            "config_doc": doc,
            "active_target": target,
            "trigger": trigger,
            "active_matches": self.match_slots(slots),
            "proxies": proxies,
        }

    def apply_config(
        self,
        *,
        trigger: str = "manual",
        actor: str = "webui",
        force: bool = True,
    ) -> dict[str, Any]:
        """Resolve → generate → atomically write → (optionally) reload.

        Writes two files into :meth:`output_path`'s directory:

        ``sing-box.json``  the sidecar config (mode ``0600``: it can hold a
                          SOCKS5 password)
        ``active.json``    what was applied and *why* (the WebUI status bar)

        ``reload_command`` is only ever executed when the operator set
        ``GATEWAY_EGRESS_RELOAD_CMD`` in the environment — the WebUI can never
        inject a shell command.
        """
        payload = self.build_payload(trigger=trigger)
        cfg = payload["config"]
        target = payload["active_target"]
        path = self.output_path(cfg)
        doc = payload["config_doc"]
        body = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        meta = {
            "version": 1,
            "phase": PHASE,
            "written_at": self.clock(),
            "trigger": trigger,
            "enabled": bool(cfg.get("enabled")),
            "mode": cfg.get("mode"),
            "inbound_mode": cfg.get("inbound_mode"),
            "outbound": target.get("outbound"),
            "proxy_id": target.get("proxy_id"),
            "proxy_name": (target.get("proxy") or {}).get("name"),
            "proxy_address": (target.get("proxy") or {}).get("address"),
            "rule_id": (target.get("rule") or {}).get("id"),
            "rule_name": (target.get("rule") or {}).get("name"),
            "plmn": target.get("plmn"),
            "slot_index": target.get("slot_index"),
            "action": target.get("action"),
            "label": active_label(target, payload["proxies"]),
            "detail": target.get("detail"),
            "config_output_path": str(path),
            "reload_command_configured": bool(self.reload_command()),
            "dns_servers": [s.get("tag") for s in doc["dns"]["servers"]],
            "final": doc["route"]["final"],
        }

        def _write() -> dict[str, Any]:
            path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(path, body)
            meta_path = path.with_name("active.json")
            _atomic_write(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
            return {
                "path": str(path),
                "meta_path": str(meta_path),
                "bytes": len(body.encode("utf-8")),
                "sha256": _sha256(body.encode("utf-8")),
                "written_at": meta["written_at"],
                "doc": doc,
                "meta": meta,
            }

        # synchronous: apply_config runs in a worker thread, so the shared
        # SQLite connection is never re-entered from the event loop.
        written = self.db._write(_write)

        # Reloading is only ever driven by the operator's env var; in the API
        # server process it is normally empty (the sidecar does its own SIGHUP).
        reload_info = self._maybe_reload(trigger)

        signature = (
            cfg.get("mode"),
            target.get("plmn"),
            target.get("outbound"),
            target.get("proxy_id"),
            written["sha256"],
        )
        self._last_applied = signature
        self._remember_applied(meta, written)
        self.live.audit(
            "egress",
            "apply",
            status="ok",
            slot_index=target.get("slot_index"),
            related_id=(target.get("rule") or {}).get("id"),
            message=f"生成出口配置：{meta['label']}" + (f"（{target.get('detail')}）" if target.get("detail") else ""),
            detail=json.dumps(
                {
                    "trigger": trigger,
                    "outbound": meta["outbound"],
                    "plmn": meta["plmn"],
                    "path": written["path"],
                    "reload": reload_info,
                },
                ensure_ascii=False,
            ),
            actor=actor,
        )
        self.live.broadcast_soon(
            "egress",
            {
                "event": "applied",
                "trigger": trigger,
                "active_target": _public_target(target),
                "config_written_at": written["written_at"],
                "config_output_path": written["path"],
                "reload": reload_info,
            },
        )
        return {
            "ok": True,
            "trigger": trigger,
            "path": written["path"],
            "meta_path": written["meta_path"],
            "bytes": written["bytes"],
            "sha256": written["sha256"],
            "config_written_at": written["written_at"],
            "active_target": _public_target(target),
            "meta": meta,
            "reload": reload_info,
        }

    def _remember_applied(self, meta: dict[str, Any], written: dict[str, Any]) -> None:
        """Persist the effective target in ``meta`` (lock-protected).

        A synchronous ``UPDATE`` on the shared connection would raise
        "cannot start a transaction within a transaction" when a second task
        writes - notably ``EgressService`` and the agent's slot persist running
        as siblings in the same event loop.
        """
        try:
            self.db.set_meta(
                EGRESS_APPLIED_KEY, json.dumps({"meta": meta, "sha256": written["sha256"]},
                                               ensure_ascii=False)
            )
        except Exception:  # pragma: no cover - never break a successful apply
            log.exception("could not persist the applied egress target")

    def applied_snapshot(self) -> dict[str, Any]:
        """Last target this server applied (survives restarts)."""
        try:
            return json.loads(self.db.get_meta(EGRESS_APPLIED_KEY) or "{}")
        except (TypeError, ValueError):
            return {}

    def _maybe_reload(self, trigger: str) -> Optional[dict[str, Any]]:
        """Run the operator-configured reload command, if any (never raise)."""
        command = self.reload_command()
        if not command:
            return None
        import shlex
        import subprocess

        try:
            proc = subprocess.run(  # noqa: S603 - operator-configured, env only
                shlex.split(command), capture_output=True, text=True, timeout=10
            )
            return {
                "ok": proc.returncode == 0,
                "returncode": proc.returncode,
                "stdout": (proc.stdout or "")[:500],
                "stderr": (proc.stderr or "")[:500],
            }
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("egress reload command failed: %s", exc)
            return {"ok": False, "returncode": None, "error": f"{type(exc).__name__}: {exc}"}

    # ------------------------------------------------------- auto switch
    async def on_slots_updated(self, slots: Iterable[dict]) -> Optional[dict[str, Any]]:
        """Auto-apply the config when the phone switches SIMs.

        Called from the agent ``hello`` / ``status`` path. A repeated
        heartbeat with the same effective target is a no-op, so the sidecar
        config is only rewritten on a *real* SIM change (or when the target
        itself changed, e.g. a rule was edited or a node probe failed).
        """
        cfg = self.get_config()
        if not cfg.get("enabled") or cfg.get("mode") != "auto":
            return None
        slot_list = list(slots or [])
        proxy_rows = self._proxy_map(self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies"))
        target = self.resolve_active_target(slot_list, config=cfg, proxies=proxy_rows)
        key = (
            cfg.get("mode"),
            target.get("plmn"),
            target.get("slot_index"),
            target.get("outbound"),
            target.get("proxy_id"),
            (target.get("rule") or {}).get("id"),
        )
        async with self._lock():
            if self._last_applied == key:
                return None
            try:
                # thread executor: file writes/fsyncs never block the loop
                result = await asyncio.to_thread(
                    self.apply_config, trigger="auto_sim_switch", actor="agent"
                )
            except Exception as exc:  # noqa: BLE001 - agent loop must survive
                # Not remembered → the next heartbeat retries.
                log.warning("egress auto-apply failed: %s", exc)
                self.live.audit(
                    "egress",
                    "auto_switch",
                    status="failed",
                    slot_index=target.get("slot_index"),
                    related_id=(target.get("rule") or {}).get("id"),
                    message=f"SIM 切换后自动生成出口配置失败（{target.get('plmn') or '未知 PLMN'}）",
                    detail=f"{type(exc).__name__}: {exc}",
                    actor="agent",
                )
                self.live.broadcast_soon(
                    "egress", {"event": "auto_switch_failed", "error": f"{type(exc).__name__}: {exc}"}
                )
                return {"ok": False, "error": str(exc)}
            self._last_applied = key
        payload = {
            "event": "auto_switch",
            "slot_index": target.get("slot_index"),
            "mcc": target.get("plmn", "").partition("-")[0] if target.get("plmn") else None,
            "mnc": target.get("plmn", "").partition("-")[2] if target.get("plmn") else None,
            "plmn": target.get("plmn"),
            "rule_id": (target.get("rule") or {}).get("id"),
            "outbound": target.get("outbound"),
            "proxy_id": target.get("proxy_id"),
            "proxy_name": (target.get("proxy") or {}).get("name"),
            "label": result.get("meta", {}).get("label"),
            "detail": target.get("detail"),
        }
        self.live.audit(
            "egress",
            "auto_switch",
            status="ok",
            slot_index=target.get("slot_index"),
            related_id=(target.get("rule") or {}).get("id"),
            message=(
                f"检测到 SIM 切换（{target.get('plmn') or '未知'}），"
                f"已自动切换出口 → {payload['label']}"
            ),
            detail=json.dumps(payload, ensure_ascii=False),
            actor="agent",
        )
        self.live.broadcast_soon("egress", payload)
        return {"ok": True, **payload, "apply": result}

    # --------------------------------------------------------------- probe
    async def probe_rule(self, rule_id: int, *, actor: str = "webui") -> dict[str, Any]:
        """ePDG diagnostics for one SIM (DNS + optional UDP 4500 IKEv2)."""
        row = self.get_row(rule_id)
        if row is None:
            raise KeyError(rule_id)
        rule = self.get_rule(rule_id) or public_rule(row)
        at = self.clock()
        started = time.perf_counter()
        warnings: list[str] = []
        errors: list[str] = []
        domain = rule.get("epdg_domain") or ""
        dns: dict[str, Any]
        if not domain:
            dns = {"ok": False, "addresses": [], "error": "MCC/MNC 无效，无法计算 ePDG 域名"}
        else:
            try:
                resolver = self._dns_resolver or resolve_dns
                dns = await _await_if_needed(resolver(domain))
            except Exception as exc:  # pragma: no cover - resolver is guarded
                dns = {"ok": False, "addresses": [], "error": f"DNS 解析异常：{type(exc).__name__}: {exc}"}
        addresses = [str(a) for a in (dns.get("addresses") or [])]
        fake_ips = [a for a in addresses if is_fake_ip(a)]
        if fake_ips:
            warnings.append(FAKE_IP_WARNING)
        if not dns.get("ok"):
            errors.append(str(dns.get("error") or "DNS 解析失败"))
        udp: Optional[dict[str, Any]] = None
        primary = next((a for a in addresses if ":" not in a), None) or (addresses[0] if addresses else None)
        if primary:
            try:
                prober = self._ike_prober or probe_udp_ikev2
                udp = await _await_if_needed(prober(primary))
            except Exception as exc:  # pragma: no cover - prober is guarded
                udp = {"ok": False, "status": "send_failed", "error": f"{type(exc).__name__}: {exc}"}
            if not udp.get("ok"):
                warnings.append(f"UDP 4500 探针：{udp.get('error') or udp.get('status')}")
        ok = bool(dns.get("ok")) and bool((udp or {}).get("ok"))
        result: dict[str, Any] = {
            "ok": ok,
            "rule_id": rule_id,
            "plmn": rule.get("plmn"),
            "epdg_domain": domain,
            "at": at,
            "ms": int((time.perf_counter() - started) * 1000),
            "dns": dns,
            "fake_ip": bool(fake_ips),
            "fake_ips": fake_ips,
            "udp": udp,
            "warnings": warnings,
            "error": "; ".join(dict.fromkeys(errors)) if errors else None,
            "detail": "\n".join([PROBE_HINT, *warnings]),
            "hint": PROBE_HINT,
        }
        self.db.execute(
            "UPDATE egress_rules SET last_probe_at=?, last_probe_ok=?, last_probe_ms=?,"
            " last_probe_detail=? WHERE id=?",
            (at, 1 if ok else 0, result["ms"], json.dumps(result, ensure_ascii=False)[:8000], rule_id),
        )
        self.live.audit(
            "egress",
            "probe",
            status="ok" if ok else "failed",
            related_id=rule_id,
            message=(
                f"探活 {domain}：{'通过' if ok else '失败'}"
                + (f"（{result['ms']}ms）" if result.get("ms") is not None else "")
            ),
            detail="; ".join(warnings) or (result.get("error") or ""),
            actor=actor,
        )
        self.live.broadcast_soon("egress", {"event": "probe", "rule_id": rule_id, "result": result})
        return result

    # --------------------------------------------------------------- export
    def export_passwall_domains(self) -> str:
        """PassWall 分流域名清单: known ePDG FQDNs + what to do with them."""
        rules = self.list_rules(enabled_only=True)
        domains: list[str] = []
        for rule in rules:
            domain = rule.get("epdg_domain")
            if domain and domain not in domains:
                domains.append(domain)
        lines: list[str] = []
        add = lines.append
        add("# ===============================================================")
        add("# PassWall 分流域名清单 — android-sim-gateway (VoWiFi ePDG)")
        add("# ===============================================================")
        add("# 用途：如果你仍在 PassWall 里按域名分流（而不是本网关整机接管），")
        add("#       把下面的 ePDG 域名逐行填入：")
        add("#       PassWall → 分流 → 域名列表（Domain List）→ 新建或编辑列表")
        add("#       每条一行，不要 http:// 前缀，不要通配符。")
        add("#")
        add("# 重要提示：")
        add("#   1) ePDG 域名必须解析出【真实 IP】——分流所在节点/规则必须关闭 Fake-IP，")
        add("#      否则 IKEv2 (UDP 500/4500) 会被发往 198.18.x.x 合成地址而失败；")
        add("#   2) 所选 SOCKS/节点必须开启 UDP 转发（PassWall → Socks 配置里勾选 UDP），")
        add("#      否则 UDP 4500 无法通过，VoWiFi 注册失败；")
        add("#   3) 不同运营商还有自有 entitlement / ePDG 备用域名，按域名硬编码容易漏，")
        add("#      推荐直接使用本项目的「单机透明网关」模式整机接管这台手机。")
        add("#")
        add(f"# 共 {len(domains)} 个 ePDG 域名（来自 {len(rules)} 条启用规则）")
        add("")
        if not domains:
            add("# 尚未配置任何启用的按卡出口规则（请先在 WebUI 中添加）。")
            add(f"# 通用兜底：所有运营商的 ePDG 都在 {EPDG_SUFFIX} 下")
        for domain in domains:
            add(domain)
        add("")
        add(f"# 通用兜底（可选，部分 PassWall 版本支持后缀匹配）: *.{EPDG_SUFFIX}")
        return "\n".join(lines).rstrip() + "\n"

    def export_singbox(self) -> str:
        """The exact ``sing-box.json`` that would be written right now."""
        payload = self.build_payload(trigger="export")
        return json.dumps(payload["config_doc"], ensure_ascii=False, indent=2) + "\n"

    # --------------------------------------------------------------- status
    def status(self) -> dict[str, Any]:
        cfg = self.get_config()
        slots = self._slots()
        proxies = self._proxy_map(self.db.query(f"SELECT {_PROXY_COLUMNS} FROM socks_proxies"))
        rules = [public_rule(r, proxies) for r in self.db.query(f"SELECT {_RULE_COLUMNS} FROM egress_rules ORDER BY mcc, mnc, id")]
        target = self.resolve_active_target(slots, config=cfg, proxies=proxies, rules=rules)
        # The sidecar's companion file is authoritative; the ``meta`` snapshot
        # covers "applied but the file was moved/removed" and restart history.
        written = self.read_active_meta()
        fallback = self.applied_snapshot().get("meta") or {}
        return {
            "ok": True,
            "phase": PHASE,
            "status": "ready",
            "configured": bool(cfg.get("enabled")),
            "enabled": bool(cfg.get("enabled")),
            "config": public_config(cfg),
            "proxies": [public_proxy(r) for r in proxies.values()],
            "rules": rules,
            "active_target": _public_target(target),
            "active_label": active_label(target, proxies),
            "active_matches": self.match_slots(slots),
            "config_output_path": str(self.output_path(cfg)),
            "config_written_at": (written.get("written_at") or fallback.get("written_at")),
            "applied": written or fallback,
            "presets": presets(),
            "modes": list(EGRESS_MODES),
            "default_actions": list(EGRESS_DEFAULT_ACTIONS),
            "inbound_modes": list(EGRESS_INBOUND_MODES),
            "epdg_suffix": EPDG_SUFFIX,
            "reload_command_configured": bool(self.reload_command()),
            "bypass": {
                "china": list(BYPASS_CHINA_DOMAINS),
                "google": list(BYPASS_GOOGLE_DOMAINS),
                "xiaomi_apple": list(BYPASS_XIAOMI_APPLE_DOMAINS),
            },
            # Official SagerNet binary rule-sets actually used by the generator
            "rule_sets": {
                "sources": dict(RULE_SET_SOURCES),
                "toggles": {k: list(v) for k, v in BYPASS_RULE_SETS.items()},
                "active": flat_rule_sets(cfg),
                "update_interval": RULE_SET_UPDATE_INTERVAL,
            },
        }

    def read_active_meta(self) -> dict[str, Any]:
        """Read the companion ``active.json`` (what the sidecar is running)."""
        try:
            path = self.output_path().with_name("active.json")
        except Exception:  # pragma: no cover - defensive
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}


def _public_target(target: dict[str, Any]) -> dict[str, Any]:
    """Strip the full proxy row from the target (UI only needs the label bits)."""
    proxy = target.get("proxy") or None
    return {
        "outbound": target.get("outbound"),
        "action": target.get("action"),
        "proxy_id": target.get("proxy_id"),
        "proxy_name": (proxy or {}).get("name") or "",
        "proxy_address": (proxy or {}).get("address") or "",
        "rule_id": (target.get("rule") or {}).get("id"),
        "rule_name": (target.get("rule") or {}).get("name") or "",
        "plmn": target.get("plmn"),
        "slot_index": target.get("slot_index"),
        "fail_closed": bool(target.get("fail_closed")),
        "detail": target.get("detail") or "",
    }


def _sha256(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, text: str) -> None:
    """Write ``text`` to ``path`` atomically with ``0600`` permissions.

    The sidecar config can carry a SOCKS5 password, so nobody but the owner may
    read it; readers always see either the old or the new file, never a torn
    half-written JSON (sing-box refuses to reload a truncated config).
    """
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


__all__ = [
    "BYPASS_CHINA_DOMAINS",
    "BYPASS_GOOGLE_DOMAINS",
    "BYPASS_XIAOMI_APPLE_DOMAINS",
    "CARRIER_HINTS",
    "EPDG_SUFFIX",
    "EgressService",
    "FAKE_IP_NET",
    "FAKE_IP_WARNING",
    "MASK",
    "PHASE",
    "PROBE_DNS_NAME",
    "PROBE_DNS_SERVER",
    "PROBE_HINT",
    "SOCKS5_REPLIES",
    "SOCKS5_TIMEOUT",
    "SOCKS5_UDP_TIMEOUT",
    "SRS_BASE_IP",
    "SRS_BASE_SITE",
    "RULE_SET_SOURCES",
    "RULE_SET_UPDATE_INTERVAL",
    "BYPASS_RULE_SETS",
    "enabled_rule_sets",
    "flat_rule_sets",
    "parse_socks5_udp_reply",
    "Socks5Error",
    "TAG_DIRECT",
    "TAG_DNS_LOCAL",
    "TAG_DNS_REMOTE",
    "active_label",
    "build_dns_query",
    "build_ike_sa_init",
    "build_socks5_udp_packet",
    "by_cidr",
    "by_domain",
    "epdg_domain_for",
    "is_dns_response",
    "is_fake_ip",
    "normalize_plmn",
    "plmn_key",
    "presets",
    "probe_socks5_proxy",
    "probe_udp_ikev2",
    "public_config",
    "public_proxy",
    "public_rule",
    "resolve_dns",
    "slot_domain",
    "socks5_udp_associate",
    "socks5_udp_roundtrip",
    "socks_tag",
    "validate_epdg_override",
    "validate_socks_host",
]
