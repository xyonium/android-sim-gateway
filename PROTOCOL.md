# Android SIM Gateway — Agent ↔ Server Protocol (v1)

## Transport & Authentication

- Endpoint: `ws://<server-host>:<port>/ws/agent?token=<AGENT_TOKEN>`
  - Server also accepts `Authorization: Bearer <AGENT_TOKEN>` header.
  - Default local port: `8787`.
  - Works over LAN Wi-Fi (`ws://192.168.x.x:8787/ws/agent`) OR USB `adb reverse tcp:8787 tcp:8787` (`ws://127.0.0.1:8787/ws/agent`).
- Framing: UTF-8 JSON text frames.
- Envelope:
  ```json
  {
    "type": "<message_type>",
    "id": "<optional-uuid-for-request-response>",
    "ts": 1796000000000,
    "payload": {}
  }
  ```

## Heartbeat

- Agent sends `{"type":"ping","ts":...,"payload":{}}` every 20s; server replies `{"type":"pong","ts":...,"payload":{}}`.
- Agent reconnects with exponential backoff (1s → 2s → 5s → 10s max).

---

## Agent → Server Events

### 1. `hello` (sent immediately after WebSocket connect)
```json
{
  "type": "hello",
  "ts": 1796000000000,
  "payload": {
    "device_id": "deadbeef",
    "model": "TESTMODEL",
    "market_name": "REDMI Note 15",
    "android_version": "16",
    "sdk_int": 36,
    "app_version": "0.1.0",
    "signing_sha1": "AABBCC...",
    "battery_pct": 85,
    "charging": true,
    "slots": [
      {
        "slot_index": 0,
        "sub_id": 2,
        "sim_state": "LOADED",
        "carrier": "T-Mobile",
        "iso": "us",
        "mcc": "310",
        "mnc": "240",
        "network_type": "IWLAN",
        "is_vowifi": true,
        "has_omapi": true
      }
    ]
  }
}
```

### 2. `status` (sent every 30s, on SIM / network / VoWiFi change, and on `adb_wifi` state change)
Same `battery_pct`, `charging`, and `slots` array as `hello`, plus optional `signing_sha1` and optional additive `adb_wifi` object (same shape as `get_adb_wifi` response `data`). Older servers ignore the extra `adb_wifi` field.

### 3. `sms_received` (real-time incoming SMS via `BroadcastReceiver`)
```json
{
  "type": "sms_received",
  "ts": 1796000000000,
  "payload": {
    "slot_index": 0,
    "sub_id": 2,
    "address": "+15551234567",
    "body": "Your verification code is 123456",
    "received_at": 1796000000000,
    "system_sms_id": 137
  }
}
```

### 4. `call_state` (Phase 2B — real-time call state event via `TelephonyCallback.CallStateListener`)
```json
{
  "type": "call_state",
  "ts": 1796091000000,
  "payload": {
    "state": "ringing",
    "number": "+15551234567",
    "slot_index": 0,
    "sub_id": 2,
    "direction": "in",
    "started_at": 1796091000000
  }
}
```
- `state`: `"idle"` | `"ringing"` | `"offhook"`
- `direction`: `"in"` | `"out"` | `"unknown"`
- `number`: Caller/callee number when `READ_CALL_LOG` is granted (or `""` if withheld/unavailable).

### 5. `response` (reply to any Server → Agent command, echoing `id`)
Success:
```json
{
  "type": "response",
  "id": "req-uuid-123",
  "ts": 1796000000000,
  "payload": {
    "ok": true,
    "data": {}
  }
}
```
Error:
```json
{
  "type": "response",
  "id": "req-uuid-123",
  "ts": 1796000000000,
  "payload": {
    "ok": false,
    "error": "human readable reason",
    "code": "OMAPI_DENIED"
  }
}
```

---

## Server → Agent Commands

### 1. `get_status`
- Request payload: `{}`
- Response `data`: `{ "battery_pct": 85, "charging": true, "slots": [...] }`

### 2. `list_profiles`
- Request payload: `{ "slot_index": 0 }`
- Response `data`:
  ```json
  {
    "slot_index": 0,
    "is_estk_dual_se": true,
    "ses": [
      {
        "se_index": 0,
        "isdr_aid": "A06573746B6D65FFFF4953442D522030",
        "eid": "89033023...",
        "profiles": [
          {
            "iccid": "8901260...",
            "state": "enabled",
            "nickname": "1pSIM",
            "provider_name": "T-Mobile",
            "profile_name": "T-Mobile US",
            "profile_class": "operational"
          }
        ]
      }
    ]
  }
  ```

### 3. `enable_profile`
- Request payload: `{ "slot_index": 0, "se_index": 0, "iccid": "89..." }`
- Behavior:
  - Must NEVER leave 0 enabled profiles (enables target profile with `refresh = true`).
  - For ESTKme Max dual-SE (`se_index` 0 or 1), selects the target SE's ISD-R AID (`A06573746B6D65FFFF4953442D522030` / `...31`) and enables the target profile.
  - Closes OMAPI session after refresh and waits up to 25s for SIM reload & OMAPI reconnection.
- Response `data`: `{ "slot_index": 0, "se_index": 0, "iccid": "89...", "reconnected": true, "slots": [...] }`

### 4. `set_nickname`
- Request payload: `{ "slot_index": 0, "se_index": 0, "iccid": "89...", "nickname": "Lucky HK" }`
- Response `data`: `{ "updated": true }`

### 5. `download_profile`
- Request payload: `{ "slot_index": 0, "se_index": 0, "activation_code": "LPA:1$smdp$matchingId", "confirmation_code": "" }`
- Response `data`: `{ "downloaded": true, "iccid": "89..." }`

### 6. `sync_sms`
- Request payload: `{ "limit": 100, "since_ts": 0, "before_ts": 1796000000000, "before_id": 136 }`
  - `limit` (optional int, clamped `1..500`, default `50`).
  - `since_ts` (inclusive lower bound on SMS `date`, ms; default `0`, clamped `>= 0`).
  - `before_ts` (optional exclusive upper bound timestamp on SMS `date`, ms; default `0`, clamped `>= 0`).
  - `before_id` (optional int, default `0`, clamped `>= 0`; exclusive upper bound on `_id` when `before_ts > 0`; non-numeric values fail with `INVALID_ARGS`).
  - Composite cursor selection semantics: rows are matched when
    `date >= since_ts AND (before_ts <= 0 OR date < before_ts OR (date = before_ts AND _id < before_id))`
    (specifically, when `before_ts > 0` and `before_id <= 0`, it falls back to the legacy `date < before_ts` behaviour).
    The agent queries `ORDER BY date DESC, _id DESC` up to `limit + 1` rows (to determine `has_more` from the same scan), drops any `(limit + 1)`-th row, and returns the page in `messages` sorted **ascending** by `(date, _id)`.
- Response `data` (messages sorted **ascending** by `(date, _id)`):
  ```json
  {
    "messages": [
      {
        "system_sms_id": 136,
        "direction": "in",
        "slot_index": 0,
        "sub_id": 2,
        "address": "+15551234567",
        "body": "Hello",
        "ts": 1796000000000
      }
    ],
    "has_more": true,
    "oldest_ts": 1796000000000,
    "oldest_id": 136
  }
  ```
  - `has_more`: whether additional rows older than `(oldest_ts, oldest_id)` exist matching the selection (`date >= since_ts` and strictly before the oldest returned message in `(date, _id)` order).
  - `oldest_ts`: `ts` of the oldest message in the returned page (`messages[0].ts`), or `0` when `messages` is empty.
  - `oldest_id`: `system_sms_id` of the oldest message in the returned page (`messages[0].system_sms_id`), or `0` when `messages` is empty.
- Migration note: older agents that do not support `before_id` or omit `oldest_ts`/`oldest_id` remain compatible — the server treats missing `oldest_*` fields as `0` and falls back to the timestamp-only (`before_ts`) cursor.

### 7. `send_sms`
- Request payload: `{ "slot_index": 0, "to": "+15551234567", "body": "Keepalive" }`
- Response `data`: `{ "sent": true, "slot_index": 0, "sub_id": 2, "parts": 1 }`

### 8. `micro_data_ping` (Phase 2A — Cellular Micro-Data Keep-Alive)
- Request payload: `{ "slot_index": 0, "url": "https://connectivitycheck.gstatic.com/generate_204", "timeout_ms": 20000 }`
- Behavior:
  - Uses `ConnectivityManager.requestNetwork()` requesting `TRANSPORT_CELLULAR` + `NET_CAPABILITY_INTERNET` (and verifying active default/cellular data subscription matches `slot_index` where detectable) while keeping Wi-Fi connected.
  - Opens a single non-redirecting HTTPS `HEAD` request bound to that cellular `Network`, consumes at most 1 KiB (normally 0 bytes), disconnects immediately, and unregisters the `NetworkCallback`.
- Response `data`: `{ "ok": true, "slot_index": 0, "sub_id": 2, "http_status": 204, "elapsed_ms": 420, "url": "https://..." }`

### 9. `dial_hangup` (Phase 2A — Short Dial & Auto-Hangup Keep-Alive)
- Request payload: `{ "slot_index": 0, "to": "+44...", "ring_secs": 8 }`
- Behavior:
  - Requires `CALL_PHONE` + `ANSWER_PHONE_CALLS` runtime permissions.
  - Places an outgoing call via `TelecomManager.placeCall(...)` targeting the phone account for `slot_index` (if resolvable), waits `ring_secs` seconds (clamped 3–30s), then invokes `TelecomManager.endCall()` to hang up automatically.
- Response `data`: `{ "dialed": true, "hung_up": true, "slot_index": 0, "sub_id": 2, "elapsed_ms": 8150 }`

### 10. `call_dial` (Phase 2B — Place Outgoing Call)
- Request payload: `{ "slot_index": 0, "to": "+15551234567" }`
- Behavior: Blocks emergency numbers (`EMERGENCY_BLOCKED`); places call via `TelecomManager.placeCall(...)` targeting `slot_index`'s `PhoneAccountHandle`.
- Response `data`: `{ "dialed": true, "slot_index": 0, "sub_id": 2 }`

### 11. `call_answer` (Phase 2B — Answer Incoming Call)
- Request payload: `{}`
- Behavior: Requires `ANSWER_PHONE_CALLS`; invokes `TelecomManager.acceptRingingCall()`.
- Response `data`: `{ "answered": true }`

### 12. `call_hangup` (Phase 2B — End Active/Ringing Call)
- Request payload: `{}`
- Behavior: Requires `ANSWER_PHONE_CALLS`; invokes `TelecomManager.endCall()`.
- Response `data`: `{ "hung_up": true }`

### 13. `get_call_state` (Phase 2B — Query Current Call State)
- Request payload: `{}`
- Response `data`: `{ "state": "idle", "number": "", "slot_index": null, "sub_id": null, "direction": "unknown", "started_at": null }`

### 14. `get_adb_wifi` (On-Demand Wireless ADB Window & Port Reporting)
- Request payload: `{}`
- Response `data`:
  ```json
  {
    "granted": true,
    "enabled": true,
    "ip": "192.168.1.50",
    "port": 37123,
    "ssid": "MyWiFi",
    "updated_at": 1796091000000,
    "reason": null,
    "grant_command": "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
    "window_remaining_secs": 285
  }
  ```
- Notes:
  - Default state is OFF: the agent does NOT keep wireless debugging open permanently or re-enable it on Wi-Fi reconnect unless an explicit on-demand window is active. On service start/restart, if `adb_wifi_enabled` is `1` with no active unexpired window, the agent writes `adb_wifi_enabled = 0`.
  - `window_remaining_secs` (`int`, `>= 0`): `> 0` (ceiling seconds until automatic shutoff) when an on-demand timed window is active; `0` when no timed window is active (including when wireless debugging is off, expired, or enabled in manual no-expiry mode where `enabled: true, window_remaining_secs: 0`).
  - `port` is `null` when wireless debugging is disabled, Wi-Fi is disconnected, or mDNS discovery (`_adb-tls-connect._tcp`) did not resolve an unambiguous endpoint.
  - `ssid` is best-effort and may be `null` without location permission.
  - Older servers that do not inspect `adb_wifi` on `status` or issue `get_adb_wifi` ignore the extra fields.

### 15. `set_wireless_adb` (Open/Extend On-Demand Wireless ADB Window or Toggle Manually)
- Request payload: `{ "enabled": true, "rediscover": true, "ttl_seconds": 300 }`
  - `enabled` (required `boolean`).
  - `rediscover` (optional `boolean`, default `true`): when `true` and `enabled` is `true`, triggers immediate mDNS rediscovery after writing `adb_wifi_enabled`.
  - `ttl_seconds` (optional `int`, default `0`, clamped to `0..3600`):
    - `> 0` with `enabled: true`: opens (or replaces/extends) a wall-clock-based on-demand window expiring at `now + ttl_seconds`. The window expiry persists across service restarts; during the active window Wi-Fi reconnects re-enable `adb_wifi_enabled` (after 3s debounce) and rediscover the port, while Wi-Fi drops keep the wall-clock countdown running. When the window expires, the agent automatically writes `adb_wifi_enabled = 0` and pushes a `status` event with `enabled: false`, `port: null`, and `window_remaining_secs: 0`.
    - `<= 0` with `enabled: true` (including omitted/`null` for legacy servers): enables wireless debugging in manual no-expiry mode (`window_remaining_secs: 0`, no automatic shutoff timer; not persisted across service restarts).
    - `enabled: false`: immediately disables `adb_wifi_enabled = 0` and clears any active window (`window_remaining_secs: 0`).
  - Wrong types (e.g. non-boolean `enabled`/`rediscover`, non-integer `ttl_seconds`) or missing `enabled` fail with `INVALID_ARGS`.
- Behavior:
  - Writes `Settings.Global.adb_wifi_enabled` (`1` or `0`), which requires `WRITE_SECURE_SETTINGS`.
  - If `WRITE_SECURE_SETTINGS` is not granted (e.g. `enabled: true` without grant), clears any window and returns `ok: true` with `granted: false`, `window_remaining_secs: 0`, and an explanatory `reason` + `grant_command` (rather than an error code) so the server can render one-time `adb shell pm grant` guidance.
- Response `data`: Same shape as `get_adb_wifi` (including `window_remaining_secs`), reflecting the post-action state.

---

## Phase 3 — VoWiFi Egress Proxy Management (Server-Side)

- `SlotInfo` includes optional zero-preserving `mcc` (3 digits, e.g. `"454"`) and `mnc` (2–3 digits, e.g. `"00"`, `"240"`) strings so the server automatically derives the 3GPP TS 23.003 ePDG FQDN: `epdg.epc.mnc<3-digit-zero-padded>.mcc<3-digit>.pub.3gppnetwork.org` (never stripping zero-valued MNCs such as `00` -> `mnc000`).
- Server exposes `/api/v1/egress/*` to manage side-router (`mihomo` / Clash Meta / `sing-box` Clash API) proxy group selection per SIM/PLMN, probe ePDG DNS + UDP 4500/500 & proxy delay, auto-sync node selection on SIM switch, and export Fail-Closed `mihomo` YAML / `sing-box` JSON snippets.
