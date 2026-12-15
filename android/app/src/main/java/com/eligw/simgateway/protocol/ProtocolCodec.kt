package com.eligw.simgateway.protocol

import com.eligw.simgateway.adb.AdbWifiWindow
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject

object ProtocolCodec {

    const val DEFAULT_MICRO_DATA_PING_URL = "https://connectivitycheck.gstatic.com/generate_204"
    const val DEFAULT_MICRO_DATA_TIMEOUT_MS = 20_000L
    const val MIN_MICRO_DATA_TIMEOUT_MS = 5_000L
    const val MAX_MICRO_DATA_TIMEOUT_MS = 60_000L

    const val DEFAULT_DIAL_RING_SECS = 8
    const val MIN_DIAL_RING_SECS = 3
    const val MAX_DIAL_RING_SECS = 30

    const val DEFAULT_ADB_WIFI_TTL_SECS = 0
    const val MIN_ADB_WIFI_TTL_SECS = AdbWifiWindow.MIN_TTL_SECONDS
    const val MAX_ADB_WIFI_TTL_SECS = AdbWifiWindow.MAX_TTL_SECONDS

    val SUPPORTED_COMMANDS = setOf(
        "get_status",
        "list_profiles",
        "enable_profile",
        "set_nickname",
        "download_profile",
        "sync_sms",
        "send_sms",
        "micro_data_ping",
        "dial_hangup",
        "call_dial",
        "call_answer",
        "call_hangup",
        "get_call_state",
        "get_adb_wifi",
        "set_wireless_adb"
    )

    fun encodeEnvelope(
        type: String,
        payload: JSONObject = JSONObject(),
        id: String? = null,
        ts: Long = System.currentTimeMillis()
    ): String {
        val root = JSONObject()
        root.put("type", type)
        if (!id.isNullOrEmpty()) {
            root.put("id", id)
        }
        root.put("ts", ts)
        root.put("payload", payload)
        return root.toString()
    }

    fun encodePing(ts: Long = System.currentTimeMillis()): String =
        encodeEnvelope("ping", JSONObject(), null, ts)

    fun encodePong(ts: Long = System.currentTimeMillis()): String =
        encodeEnvelope("pong", JSONObject(), null, ts)

    fun encodeSlot(slot: SlotInfo): JSONObject = JSONObject().apply {
        put("slot_index", slot.slotIndex)
        put("sub_id", slot.subId ?: JSONObject.NULL)
        put("sim_state", slot.simState)
        put("carrier", slot.carrier ?: JSONObject.NULL)
        put("iso", slot.iso ?: JSONObject.NULL)
        put("mcc", slot.mcc ?: JSONObject.NULL)
        put("mnc", slot.mnc ?: JSONObject.NULL)
        put("network_type", slot.networkType)
        put("is_vowifi", slot.isVoWifi)
        put("has_omapi", slot.hasOmapi)
    }

    fun encodeSlots(slots: List<SlotInfo>): JSONArray = JSONArray().apply {
        slots.forEach { put(encodeSlot(it)) }
    }

    fun encodeHello(info: HelloInfo, ts: Long = System.currentTimeMillis()): String {
        val payload = JSONObject().apply {
            put("device_id", info.deviceId)
            put("model", info.model)
            put("market_name", info.marketName)
            put("android_version", info.androidVersion)
            put("sdk_int", info.sdkInt)
            put("app_version", info.appVersion)
            put("signing_sha1", info.signingSha1)
            put("battery_pct", info.batteryPct)
            put("charging", info.charging)
            put("slots", encodeSlots(info.slots))
        }
        return encodeEnvelope("hello", payload, null, ts)
    }

    fun encodeStatus(status: StatusSnapshot, ts: Long = System.currentTimeMillis()): String =
        encodeEnvelope("status", encodeStatusData(status), null, ts)

    fun encodeStatusData(status: StatusSnapshot): JSONObject = JSONObject().apply {
        put("battery_pct", status.batteryPct)
        put("charging", status.charging)
        put("slots", encodeSlots(status.slots))
        if (!status.signingSha1.isNullOrEmpty()) {
            put("signing_sha1", status.signingSha1)
        }
        if (status.adbWifi != null) {
            put("adb_wifi", encodeAdbWifiData(status.adbWifi))
        }
    }

    fun encodeAdbWifiData(state: AdbWifiState): JSONObject = JSONObject().apply {
        put("granted", state.granted)
        put("enabled", state.enabled)
        put("ip", state.ip ?: JSONObject.NULL)
        put("port", state.port ?: JSONObject.NULL)
        put("ssid", state.ssid ?: JSONObject.NULL)
        put("updated_at", state.updatedAt)
        put("reason", state.reason ?: JSONObject.NULL)
        put("grant_command", state.grantCommand)
        put("window_remaining_secs", state.windowRemainingSecs.coerceAtLeast(0))
    }

    fun encodeSmsReceived(event: SmsReceivedEvent, ts: Long = System.currentTimeMillis()): String {
        val payload = JSONObject().apply {
            put("slot_index", event.slotIndex ?: JSONObject.NULL)
            put("sub_id", event.subId ?: JSONObject.NULL)
            put("address", event.address)
            put("body", event.body)
            put("received_at", event.receivedAt)
            put("system_sms_id", event.systemSmsId ?: JSONObject.NULL)
        }
        return encodeEnvelope("sms_received", payload, null, ts)
    }

    fun encodeSuccessResponse(
        id: String,
        data: JSONObject,
        ts: Long = System.currentTimeMillis()
    ): String {
        val payload = JSONObject().apply {
            put("ok", true)
            put("data", data)
        }
        return encodeEnvelope("response", payload, id, ts)
    }

    fun encodeErrorResponse(
        id: String,
        error: String,
        code: String,
        ts: Long = System.currentTimeMillis()
    ): String {
        val payload = JSONObject().apply {
            put("ok", false)
            put("error", error)
            put("code", code)
        }
        return encodeEnvelope("response", payload, id, ts)
    }

    fun encodeListProfilesData(result: ListProfilesResult): JSONObject = JSONObject().apply {
        put("slot_index", result.slotIndex)
        put("is_estk_dual_se", result.isEstkDualSe)
        put("ses", JSONArray().apply {
            result.ses.forEach { se ->
                put(JSONObject().apply {
                    put("se_index", se.seIndex)
                    put("isdr_aid", se.isdrAid)
                    put("eid", se.eid)
                    put("profiles", JSONArray().apply {
                        se.profiles.forEach { prof ->
                            put(JSONObject().apply {
                                put("iccid", prof.iccid)
                                put("state", prof.state)
                                put("nickname", prof.nickname?.takeIf { it.isNotEmpty() } ?: JSONObject.NULL)
                                put("provider_name", prof.providerName?.takeIf { it.isNotEmpty() } ?: JSONObject.NULL)
                                put("profile_name", prof.profileName?.takeIf { it.isNotEmpty() } ?: JSONObject.NULL)
                                put("profile_class", prof.profileClass)
                            })
                        }
                    })
                })
            }
        })
    }

    fun encodeEnableProfileData(result: EnableProfileResult): JSONObject = JSONObject().apply {
        put("slot_index", result.slotIndex)
        put("se_index", result.seIndex)
        put("iccid", result.iccid)
        put("reconnected", result.reconnected)
        put("slots", encodeSlots(result.slots))
    }

    fun encodeSetNicknameData(updated: Boolean = true): JSONObject = JSONObject().apply {
        put("updated", updated)
    }

    fun encodeDownloadProfileData(iccid: String, downloaded: Boolean = true): JSONObject = JSONObject().apply {
        put("downloaded", downloaded)
        put("iccid", iccid)
    }

    fun encodeSyncSmsData(result: SyncSmsResult): JSONObject =
        encodeSyncSmsData(
            messages = result.messages,
            hasMore = result.hasMore,
            oldestTs = result.oldestTs,
            oldestId = result.oldestId
        )

    fun encodeSyncSmsData(
        messages: List<SmsMessageRecord>,
        hasMore: Boolean = false,
        oldestTs: Long = messages.firstOrNull()?.ts ?: 0L,
        oldestId: Long = messages.firstOrNull()?.systemSmsId ?: 0L
    ): JSONObject = JSONObject().apply {
        put("messages", JSONArray().apply {
            messages.forEach { msg ->
                put(JSONObject().apply {
                    put("system_sms_id", msg.systemSmsId)
                    put("direction", msg.direction)
                    put("slot_index", msg.slotIndex ?: JSONObject.NULL)
                    put("sub_id", msg.subId ?: JSONObject.NULL)
                    put("address", msg.address)
                    put("body", msg.body)
                    put("ts", msg.ts)
                })
            }
        })
        put("has_more", hasMore)
        put("oldest_ts", oldestTs)
        put("oldest_id", oldestId)
    }

    fun encodeSendSmsData(result: SendSmsResult): JSONObject = JSONObject().apply {
        put("sent", true)
        put("slot_index", result.slotIndex)
        put("sub_id", result.subId)
        put("parts", result.parts)
    }

    fun encodeMicroDataPingData(result: MicroDataPingResult): JSONObject = JSONObject().apply {
        put("ok", result.ok)
        put("slot_index", result.slotIndex)
        put("sub_id", result.subId)
        put("http_status", result.httpStatus)
        put("elapsed_ms", result.elapsedMs)
        put("url", result.url)
    }

    fun encodeDialHangupData(result: DialHangupResult): JSONObject = JSONObject().apply {
        put("dialed", result.dialed)
        put("hung_up", result.hungUp)
        put("slot_index", result.slotIndex)
        put("sub_id", result.subId)
        put("elapsed_ms", result.elapsedMs)
    }

    fun encodeCallState(event: CallStateEvent, ts: Long = System.currentTimeMillis()): String =
        encodeEnvelope("call_state", encodeCallStateData(event), null, ts)

    fun encodeCallStateData(event: CallStateEvent): JSONObject = JSONObject().apply {
        put("state", event.state)
        put("number", event.number)
        put("slot_index", event.slotIndex ?: JSONObject.NULL)
        put("sub_id", event.subId ?: JSONObject.NULL)
        put("direction", event.direction)
        put("started_at", event.startedAt ?: JSONObject.NULL)
    }

    fun encodeCallDialData(result: CallDialResult): JSONObject = JSONObject().apply {
        put("dialed", result.dialed)
        put("slot_index", result.slotIndex)
        put("sub_id", result.subId)
    }

    fun encodeCallAnswerData(answered: Boolean = true): JSONObject = JSONObject().apply {
        put("answered", answered)
    }

    fun encodeCallHangupData(hungUp: Boolean = true): JSONObject = JSONObject().apply {
        put("hung_up", hungUp)
    }

    fun parseIncomingMessage(rawJson: String): IncomingMessage {
        val root = try {
            JSONObject(rawJson)
        } catch (e: JSONException) {
            throw GatewayCommandException("INVALID_JSON", "Malformed JSON frame: ${e.message}")
        }
        val type = root.optString("type", "").trim()
        if (type.isEmpty()) {
            throw GatewayCommandException("MISSING_TYPE", "Frame missing 'type'")
        }
        val ts = root.optLong("ts", System.currentTimeMillis())
        val id = if (root.has("id") && !root.isNull("id")) root.optString("id", "").ifEmpty { null } else null
        val payload = root.optJSONObject("payload") ?: JSONObject()

        return when (type) {
            "pong" -> IncomingMessage.Pong(ts)
            "ping" -> IncomingMessage.Ping(ts)
            in SUPPORTED_COMMANDS -> {
                if (id == null) {
                    throw GatewayCommandException("MISSING_ID", "Command '$type' missing request 'id'")
                }
                IncomingMessage.Command(type = type, id = id, ts = ts, payload = payload)
            }
            else -> IncomingMessage.Unknown(type = type, id = id, ts = ts)
        }
    }

    fun parseCommandPayload(type: String, payload: JSONObject): CommandPayload = when (type) {
        "get_status" -> CommandPayload.GetStatus
        "list_profiles" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1, got $slotIndex")
            }
            CommandPayload.ListProfiles(slotIndex)
        }
        "enable_profile" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            val seIndex = payload.optInt("se_index", 0)
            val iccid = payload.optString("iccid", "").trim()
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
            }
            if (seIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "se_index must be 0 or 1")
            }
            if (iccid.isEmpty()) {
                throw GatewayCommandException("INVALID_ARGS", "iccid is required")
            }
            CommandPayload.EnableProfile(slotIndex, seIndex, iccid)
        }
        "set_nickname" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            val seIndex = payload.optInt("se_index", 0)
            val iccid = payload.optString("iccid", "").trim()
            if (!payload.has("nickname") || payload.isNull("nickname")) {
                throw GatewayCommandException("INVALID_ARGS", "nickname is required")
            }
            val rawNickname = payload.opt("nickname")
            if (rawNickname !is String) {
                throw GatewayCommandException("INVALID_ARGS", "nickname must be a string")
            }
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
            }
            if (seIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "se_index must be 0 or 1")
            }
            if (iccid.isEmpty()) {
                throw GatewayCommandException("INVALID_ARGS", "iccid is required")
            }
            CommandPayload.SetNickname(slotIndex, seIndex, iccid, rawNickname)
        }
        "download_profile" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            val seIndex = payload.optInt("se_index", 0)
            val activationCode = payload.optString("activation_code", "").trim()
            val confirmationCode = if (payload.has("confirmation_code") && !payload.isNull("confirmation_code")) {
                payload.optString("confirmation_code", "").trim()
            } else {
                ""
            }
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
            }
            if (seIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "se_index must be 0 or 1")
            }
            if (activationCode.isEmpty()) {
                throw GatewayCommandException("INVALID_ARGS", "activation_code is required")
            }
            CommandPayload.DownloadProfile(slotIndex, seIndex, activationCode, confirmationCode)
        }
        "sync_sms" -> {
            val limit = payload.optInt("limit", 50).coerceIn(1, 500)
            val sinceTs = parseOptionalNonNegativeLong(payload, "since_ts")
            val beforeTs = parseOptionalNonNegativeLong(payload, "before_ts")
            val beforeId = parseOptionalNonNegativeLong(payload, "before_id")
            CommandPayload.SyncSms(
                limit = limit,
                sinceTs = sinceTs,
                beforeTs = beforeTs,
                beforeId = beforeId
            )
        }
        "send_sms" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            val to = payload.optString("to", "").trim()
            val body = payload.optString("body", "")
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
            }
            if (to.isEmpty()) {
                throw GatewayCommandException("INVALID_ARGS", "to is required")
            }
            if (body.isBlank()) {
                throw GatewayCommandException("INVALID_ARGS", "body must not be blank")
            }
            CommandPayload.SendSms(slotIndex = slotIndex, to = to, body = body)
        }
        "micro_data_ping" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
            }
            val url = if (payload.has("url") && !payload.isNull("url")) {
                val raw = payload.opt("url")
                if (raw !is String) {
                    throw GatewayCommandException("INVALID_ARGS", "url must be a string")
                }
                raw.trim().ifEmpty { DEFAULT_MICRO_DATA_PING_URL }
            } else {
                DEFAULT_MICRO_DATA_PING_URL
            }
            if (!(url.startsWith("https://") || url.startsWith("http://"))) {
                throw GatewayCommandException("INVALID_ARGS", "url must start with https:// or http://")
            }
            val timeoutMs = payload.optLong("timeout_ms", DEFAULT_MICRO_DATA_TIMEOUT_MS)
                .coerceIn(MIN_MICRO_DATA_TIMEOUT_MS, MAX_MICRO_DATA_TIMEOUT_MS)
            CommandPayload.MicroDataPing(
                slotIndex = slotIndex,
                url = url,
                timeoutMs = timeoutMs
            )
        }
        "dial_hangup" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
            }
            if (!payload.has("to") || payload.isNull("to") || payload.opt("to") !is String) {
                throw GatewayCommandException("INVALID_ARGS", "to is required")
            }
            val to = payload.optString("to", "").trim()
            if (to.isEmpty()) {
                throw GatewayCommandException("INVALID_ARGS", "to is required")
            }
            val ringSecs = payload.optInt("ring_secs", DEFAULT_DIAL_RING_SECS)
                .coerceIn(MIN_DIAL_RING_SECS, MAX_DIAL_RING_SECS)
            CommandPayload.DialHangup(
                slotIndex = slotIndex,
                to = to,
                ringSecs = ringSecs
            )
        }
        "call_dial" -> {
            val slotIndex = payload.optInt("slot_index", 0)
            if (slotIndex !in 0..1) {
                throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
            }
            if (!payload.has("to") || payload.isNull("to") || payload.opt("to") !is String) {
                throw GatewayCommandException("INVALID_ARGS", "to is required")
            }
            val to = payload.optString("to", "").trim()
            if (to.isEmpty()) {
                throw GatewayCommandException("INVALID_ARGS", "to is required")
            }
            CommandPayload.CallDial(
                slotIndex = slotIndex,
                to = to
            )
        }
        "call_answer" -> CommandPayload.CallAnswer
        "call_hangup" -> CommandPayload.CallHangup
        "get_call_state" -> CommandPayload.GetCallState
        "get_adb_wifi" -> CommandPayload.GetAdbWifi
        "set_wireless_adb" -> {
            if (!payload.has("enabled") || payload.isNull("enabled")) {
                throw GatewayCommandException("INVALID_ARGS", "enabled is required")
            }
            val rawEnabled = payload.opt("enabled")
            if (rawEnabled !is Boolean) {
                throw GatewayCommandException("INVALID_ARGS", "enabled must be a boolean")
            }
            val rediscover = if (payload.has("rediscover") && !payload.isNull("rediscover")) {
                val rawRediscover = payload.opt("rediscover")
                if (rawRediscover !is Boolean) {
                    throw GatewayCommandException("INVALID_ARGS", "rediscover must be a boolean")
                }
                rawRediscover
            } else {
                true
            }
            val ttlSeconds = parseOptionalIntegerLong(payload, "ttl_seconds", DEFAULT_ADB_WIFI_TTL_SECS.toLong())
                .coerceIn(MIN_ADB_WIFI_TTL_SECS.toLong(), MAX_ADB_WIFI_TTL_SECS.toLong())
                .toInt()
            CommandPayload.SetWirelessAdb(
                enabled = rawEnabled,
                rediscover = rediscover,
                ttlSeconds = ttlSeconds
            )
        }
        else -> throw GatewayCommandException("UNKNOWN_COMMAND", "Unsupported command '$type'")
    }

    private fun parseOptionalNonNegativeLong(payload: JSONObject, key: String): Long =
        parseOptionalIntegerLong(payload, key, 0L).coerceAtLeast(0L)

    private fun parseOptionalIntegerLong(payload: JSONObject, key: String, defaultValue: Long): Long {
        if (!payload.has(key) || payload.isNull(key)) return defaultValue
        val raw = payload.opt(key)
        if (raw !is Number) {
            throw GatewayCommandException("INVALID_ARGS", "$key must be an integer")
        }
        return try {
            when (raw) {
                is Double -> {
                    if (!raw.isFinite() || raw % 1.0 != 0.0) {
                        throw GatewayCommandException("INVALID_ARGS", "$key must be an integer")
                    }
                    raw.toLong()
                }
                is Float -> {
                    if (!raw.isFinite() || raw % 1.0f != 0.0f) {
                        throw GatewayCommandException("INVALID_ARGS", "$key must be an integer")
                    }
                    raw.toLong()
                }
                is java.math.BigDecimal -> raw.longValueExact()
                is java.math.BigInteger -> raw.longValueExact()
                else -> raw.toLong()
            }
        } catch (_: ArithmeticException) {
            throw GatewayCommandException("INVALID_ARGS", "$key must be an integer")
        }
    }
}
