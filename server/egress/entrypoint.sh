#!/bin/sh
# =============================================================================
# android-sim-gateway — VoWiFi egress sidecar (dedicated single-phone gateway)
# =============================================================================
#
# Runs the transparent `sing-box` gateway for ONE phone:
#
#   ┌─────────┐  Static Wi-Fi IP, Gateway + DNS = $GATEWAY_IP
#   │ Android │───────────────┐
#   └─────────┘               ▼
#                     ┌──────────────┐        ┌──────────────────────────┐
#                     │   sing-box   │──────▶ │ OpenWrt PassWall SOCKS5   │
#                     │ TPROXY / TUN │  +UDP  │ 192.168.1.10:1081 (HK) │
#                     └──────────────┘        │  :1082 US / :1083 UK …    │
#                                             └──────────────────────────┘
#
# The config is generated and atomically rewritten by the gateway server at
# /data/egress/sing-box.json (0600) whenever the phone switches SIM, the user
# changes a rule, or a node fails its UDP probe (Fail-Closed). This script only
# has to (a) bring the TPROXY plumbing up, (b) start sing-box, and (c) reload it
# on every config change.
#
# Environment (all optional):
#   GATEWAY_IP            LAN IP of THIS host as seen by the phone (auto-detected)
#   PHONE_IP              restrict transparent capture to one phone (default: all)
#   LAN_IFACE             LAN interface name (default: the route to GATEWAY_IP)
#   EGRESS_CONFIG         config path          (default /data/egress/sing-box.json)
#   EGRESS_TPROXY_PORT    must equal config tproxy_port     (default 7895)
#   EGRESS_DNS_PORT       must equal config dns_listen_port (default 53)
#   EGRESS_INBOUND_MODE   tproxy (default) or tun
#   EGRESS_MARK           1..0x7FFFFFFF (default 0x2333)
#   EGRESS_TPROXY_TABLE   fwmark table  (default 100)
#   EGRESS_WATCH_INTERVAL seconds between config checks (default 2)
#
# Run it with the compose profile:
#   docker compose --profile egress up -d --build
# =============================================================================
set -eu

log() { printf '%s [egress] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2; }
die() { log "FATAL: $*"; exit 1; }

EGRESS_CONFIG="${EGRESS_CONFIG:-/data/egress/sing-box.json}"
EGRESS_TPROXY_PORT="${EGRESS_TPROXY_PORT:-7895}"
EGRESS_DNS_PORT="${EGRESS_DNS_PORT:-53}"
EGRESS_INBOUND_MODE="${EGRESS_INBOUND_MODE:-tproxy}"
EGRESS_MARK="${EGRESS_MARK:-0x2333}"
EGRESS_TPROXY_TABLE="${EGRESS_TPROXY_TABLE:-100}"
EGRESS_WATCH_INTERVAL="${EGRESS_WATCH_INTERVAL:-2}"
PHONE_IP="${PHONE_IP:-}"
LAN_IFACE="${LAN_IFACE:-}"

# ------------------------------------------------------------------ helpers
# Default LAN IP of this host: the source address of the route towards the
# home network (the PassWall router is a good probe; fall back to 8.8.8.8).
detect_gateway_ip() {
    [ -n "${GATEWAY_IP:-}" ] && { echo "$GATEWAY_IP"; return; }
    ip -4 route get 1.1.1.1 2>/dev/null \
        | awk '{for (i=1;i<NF;i++) if ($i=="src") {print $(i+1); exit}}'
}

detect_lan_iface() {
    [ -n "$LAN_IFACE" ] && { echo "$LAN_IFACE"; return; }
    ip -4 route get 1.1.1.1 2>/dev/null \
        | awk '{for (i=1;i<NF;i++) if ($i=="dev") {print $(i+1); exit}}'
}

wait_for_config() {
    # The gateway server may start after the sidecar (or the user has not
    # enabled the egress tab yet). Never crash — wait and reload later.
    n=0
    while [ ! -s "$EGRESS_CONFIG" ]; do
        n=$((n + 1))
        [ "$n" = 1 ] && log "waiting for $EGRESS_CONFIG (enable the VoWiFi egress tab)…"
        sleep 2
    done
    log "config found: $EGRESS_CONFIG"
}

# Track the exact source-IP qualifier passed to PREROUTING so teardown()
# removes the same rule (whether PHONE_IP is set or empty).
SRC_SPEC=""

# ------------------------------------------------------------------ iptables
# Transparent interception. Only packets of THIS phone are captured, so the
# rest of the home LAN is never affected — exactly like pointing one phone's
# Static Wi-Fi gateway at this box.
#
#     phone ──▶ PREROUTING (mangle)
#                ├─ DNS   (udp/tcp 53)  ──▶ REDIRECT :EGRESS_DNS_PORT (dns-in)
#                └─ TCP+UDP             ──▶ TPROXY   :EGRESS_TPROXY_PORT
#     sing-box ──▶ OUTPUT (mangle) mark 0x2333 ──▶ routing table 100 (local)
#
# The mark + table keep sing-box's own upstream sockets (the SOCKS5 dial to
# PassWall) OUT of the proxy loop; without it they would be re-captured.
hook_prerouting() {
    table="$1"
    target="$2"
    if [ -n "$SRC_SPEC" ]; then
        set -- -s "${SRC_SPEC#-s }" -j "$target"
    else
        set -- -j "$target"
    fi
    iptables -t "$table" -C PREROUTING "$@" 2>/dev/null \
        || iptables -t "$table" -A PREROUTING "$@"
}

del_ipt_rule() {
    table="$1"
    chain="$2"
    shift 2
    # Check with -C first so absent variants stay quiet; loop to clean any duplicates.
    while iptables -t "$table" -C "$chain" "$@" 2>/dev/null; do
        if ! iptables -t "$table" -D "$chain" "$@" 2>/dev/null; then
            log "teardown: failed to delete $table $chain rule ($*)"
            return 1
        fi
    done
}

del_ipt_chain() {
    table="$1"
    chain="$2"
    iptables -t "$table" -L "$chain" -n >/dev/null 2>&1 || return 0
    iptables -t "$table" -F "$chain" 2>/dev/null \
        || log "teardown: failed to flush $table $chain"
    iptables -t "$table" -X "$chain" 2>/dev/null \
        || log "teardown: failed to delete $table $chain"
}

setup_tproxy() {
    command -v iptables >/dev/null 2>&1 || die "iptables not found (use EGRESS_INBOUND_MODE=tun)"

    LAN_IP="$(detect_gateway_ip)"
    [ -n "$LAN_IP" ] || die "cannot detect GATEWAY_IP; set it explicitly"
    LAN_IFACE="$(detect_lan_iface)"
    [ -n "$LAN_IFACE" ] || die "cannot detect LAN_IFACE; set it explicitly"
    if [ -n "$PHONE_IP" ]; then
        SRC_SPEC="-s $PHONE_IP"
    else
        SRC_SPEC=""
    fi
    log "TPROXY on $LAN_IFACE ($LAN_IP) → tcp/udp :$EGRESS_TPROXY_PORT, dns :$EGRESS_DNS_PORT, phone=${PHONE_IP:-any}"

    # --- route policy: marked packets are delivered locally (TPROXY) --------
    ip rule add fwmark "$EGRESS_MARK" lookup "$EGRESS_TPROXY_TABLE" 2>/dev/null || true
    ip route add local 0.0.0.0/0 dev lo table "$EGRESS_TPROXY_TABLE" 2>/dev/null || true

    # --- DNS: redirect the phone's DNS to the local dns-in listener ---------
    iptables -t nat -N ASGW_DNS 2>/dev/null || true
    iptables -t nat -F ASGW_DNS
    iptables -t nat -A ASGW_DNS -p udp --dport 53 -j REDIRECT --to-ports "$EGRESS_DNS_PORT"
    iptables -t nat -A ASGW_DNS -p tcp --dport 53 -j REDIRECT --to-ports "$EGRESS_DNS_PORT"

    # --- transparent TCP + UDP (IKEv2 500/4500 included via UDP) ------------
    iptables -t mangle -N ASGW_TPROXY 2>/dev/null || true
    iptables -t mangle -F ASGW_TPROXY
    for proto in tcp udp; do
        if [ -n "$SRC_SPEC" ]; then
            # only the one handset this gateway exists for
            set -- -s "${SRC_SPEC#-s }" -p "$proto"
        else
            # the phone uses this host as its gateway → only its packets arrive here
            set -- -p "$proto"
        fi
        iptables -t mangle -A ASGW_TPROXY "$@" -j TPROXY \
            --on-port "$EGRESS_TPROXY_PORT" --tproxy-mark "$EGRESS_MARK"
    done

    # --- hook the chains (idempotent: -C first) ----------------------------
    hook_prerouting nat ASGW_DNS
    hook_prerouting mangle ASGW_TPROXY
    # never touch the gateway's own upstream sockets
    iptables -t mangle -C PREROUTING -m mark --mark "$EGRESS_MARK" -j RETURN 2>/dev/null \
        || iptables -t mangle -I PREROUTING 1 -m mark --mark "$EGRESS_MARK" -j RETURN
    # and keep the sidecar's own outbound traffic unmarked → it exits normally
    iptables -t mangle -C OUTPUT -m mark --mark "$EGRESS_MARK" -j ACCEPT 2>/dev/null \
        || iptables -t mangle -I OUTPUT 1 -m mark --mark "$EGRESS_MARK" -j ACCEPT

    # forwarded (routed) traffic needs IP forwarding
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
    log "TPROXY rules installed"
}

teardown() {
    # Always remove the hooks on exit so a restart never stacks rules.
    command -v iptables >/dev/null 2>&1 || return 0
    if [ -n "$SRC_SPEC" ]; then
        del_ipt_rule nat PREROUTING -s "${SRC_SPEC#-s }" -j ASGW_DNS || true
        del_ipt_rule mangle PREROUTING -s "${SRC_SPEC#-s }" -j ASGW_TPROXY || true
    fi
    if [ -n "$PHONE_IP" ] && [ "$SRC_SPEC" != "-s $PHONE_IP" ]; then
        del_ipt_rule nat PREROUTING -s "$PHONE_IP" -j ASGW_DNS || true
        del_ipt_rule mangle PREROUTING -s "$PHONE_IP" -j ASGW_TPROXY || true
    fi
    # Also sweep bare jumps (and legacy -s 0.0.0.0 if any) so older runs are cleaned up.
    del_ipt_rule nat PREROUTING -j ASGW_DNS || true
    del_ipt_rule nat PREROUTING -s 0.0.0.0 -j ASGW_DNS || true
    del_ipt_rule mangle PREROUTING -j ASGW_TPROXY || true
    del_ipt_rule mangle PREROUTING -s 0.0.0.0 -j ASGW_TPROXY || true
    del_ipt_rule mangle PREROUTING -m mark --mark "$EGRESS_MARK" -j RETURN || true
    del_ipt_rule mangle OUTPUT -m mark --mark "$EGRESS_MARK" -j ACCEPT || true
    del_ipt_chain nat ASGW_DNS || true
    del_ipt_chain mangle ASGW_TPROXY || true
    ip rule del fwmark "$EGRESS_MARK" lookup "$EGRESS_TPROXY_TABLE" 2>/dev/null || true
    ip route flush table "$EGRESS_TPROXY_TABLE" 2>/dev/null || true
}

# ------------------------------------------------------------------ sing-box
CONFIG_STAMP=""
FAILED_STAMP=""
SINGBOX_PID=""

get_config_stamp() {
    cksum < "$EGRESS_CONFIG" 2>/dev/null || echo none
}

set_stamp() {
    CONFIG_STAMP="${1:-$(get_config_stamp)}"
    FAILED_STAMP=""
}

start_singbox() {
    # `sing-box check` refuses to start on a torn / invalid file; the server
    # writes atomically, but a hand edit can still be wrong.
    if ! sing-box check -c "$EGRESS_CONFIG" >&2; then
        log "invalid config, NOT starting/reloading (keeping the running gateway)"
        return 1
    fi
    sing-box run -c "$EGRESS_CONFIG" &
    SINGBOX_PID=$!
    log "sing-box started (pid $SINGBOX_PID)"
}

reload_singbox() {
    # SIGHUP is sing-box's config reload: it re-reads the file and swaps
    # rule-sets/outbounds *without* tearing down existing SOCKS connections or
    # the TPROXY listener — which is what keeps VoWiFi IKEv2 associations alive
    # across a SIM switch.
    new_stamp="$(get_config_stamp)"
    if ! sing-box check -c "$EGRESS_CONFIG" >&2; then
        log "invalid config, NOT reloading (keeping the running gateway)"
        FAILED_STAMP="$new_stamp"
        return 1
    fi
    if [ -n "$SINGBOX_PID" ] && kill -0 "$SINGBOX_PID" 2>/dev/null; then
        log "config changed → SIGHUP"
        if kill -HUP "$SINGBOX_PID" 2>/dev/null; then
            set_stamp "$new_stamp"
            return 0
        fi
    fi
    if restart_singbox; then
        set_stamp "$new_stamp"
        return 0
    fi
    FAILED_STAMP="$new_stamp"
    return 1
}

restart_singbox() {
    if [ -n "$SINGBOX_PID" ]; then
        kill "$SINGBOX_PID" 2>/dev/null || true
        wait "$SINGBOX_PID" 2>/dev/null || true
    fi
    SINGBOX_PID=""
    start_singbox
}

on_term() {
    log "shutting down"
    if [ -n "$SINGBOX_PID" ]; then
        kill "$SINGBOX_PID" 2>/dev/null || true
    fi
    if [ "$EGRESS_INBOUND_MODE" = "tproxy" ]; then
        teardown || true
    fi
    exit 0
}
trap on_term INT TERM

# --------------------------------------------------------------------- main
log "android-sim-gateway egress sidecar (inbound=$EGRESS_INBOUND_MODE)"

# The sidecar waits for its config first: the server may still be booting.
wait_for_config

if [ "$EGRESS_INBOUND_MODE" = "tproxy" ]; then
    setup_tproxy
elif [ "$EGRESS_INBOUND_MODE" = "tun" ]; then
    [ -c /dev/net/tun ] || die "EGRESS_INBOUND_MODE=tun requires /dev/net/tun (add devices: [\"/dev/net/tun:/dev/net/tun\"] in docker-compose.yml)"
    log "inbound mode=tun: sing-box creates its own TUN interface"
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true
else
    die "unsupported EGRESS_INBOUND_MODE='$EGRESS_INBOUND_MODE' (expected 'tproxy' or 'tun')"
fi

boot_stamp="$(get_config_stamp)"
if start_singbox; then
    set_stamp "$boot_stamp"
else
    FAILED_STAMP="$boot_stamp"
fi

# Watch the config file. The server rewrites it atomically (temp + rename), so
# `cksum` changes exactly once per apply — no reload storms on heartbeats.
while :; do
    sleep "$EGRESS_WATCH_INTERVAL"
    if [ ! -s "$EGRESS_CONFIG" ]; then
        continue
    fi
    NEW_STAMP="$(get_config_stamp)"
    if [ "$NEW_STAMP" != "$CONFIG_STAMP" ] && [ "$NEW_STAMP" != "$FAILED_STAMP" ]; then
        reload_singbox || true
    fi
done
