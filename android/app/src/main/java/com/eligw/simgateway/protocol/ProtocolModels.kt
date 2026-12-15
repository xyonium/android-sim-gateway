package com.eligw.simgateway.protocol

import org.json.JSONObject

data class SlotInfo(
    val slotIndex: Int,
    val subId: Int?,
    val simState: String,
    val carrier: String?,
    val iso: String?,
    val networkType: String,
    val isVoWifi: Boolean,
    val hasOmapi: Boolean,
    val mcc: String? = null,
    val mnc: String? = null
)

data class HelloInfo(
    val deviceId: String,
    val model: String,
    val marketName: String,
    val androidVersion: String,
    val sdkInt: Int,
    val appVersion: String,
    val signingSha1: String,
    val batteryPct: Int,
    val charging: Boolean,
    val slots: List<SlotInfo>
)

data class AdbWifiState(
    val granted: Boolean,
    val enabled: Boolean,
    val ip: String?,
    val port: Int?,
    val ssid: String?,
    val updatedAt: Long,
    val reason: String?,
    val grantCommand: String = "",
    val windowRemainingSecs: Int = 0
)

data class StatusSnapshot(
    val batteryPct: Int,
    val charging: Boolean,
    val slots: List<SlotInfo>,
    val signingSha1: String? = null,
    val adbWifi: AdbWifiState? = null
)

data class SmsReceivedEvent(
    val slotIndex: Int?,
    val subId: Int?,
    val address: String,
    val body: String,
    val receivedAt: Long,
    val systemSmsId: Long?
)

data class ProfileEntry(
    val iccid: String,
    val state: String,
    val nickname: String?,
    val providerName: String?,
    val profileName: String?,
    val profileClass: String
)

data class SecureElementInfo(
    val seIndex: Int,
    val isdrAid: String,
    val eid: String,
    val profiles: List<ProfileEntry>
)

data class ListProfilesResult(
    val slotIndex: Int,
    val isEstkDualSe: Boolean,
    val ses: List<SecureElementInfo>
)

data class EnableProfileResult(
    val slotIndex: Int,
    val seIndex: Int,
    val iccid: String,
    val reconnected: Boolean,
    val slots: List<SlotInfo>
)

data class SmsMessageRecord(
    val systemSmsId: Long,
    val direction: String,
    val slotIndex: Int?,
    val subId: Int?,
    val address: String,
    val body: String,
    val ts: Long
)

data class SyncSmsResult(
    val messages: List<SmsMessageRecord>,
    val hasMore: Boolean,
    val oldestTs: Long = messages.firstOrNull()?.ts ?: 0L,
    val oldestId: Long = messages.firstOrNull()?.systemSmsId ?: 0L
)

data class SendSmsResult(
    val slotIndex: Int,
    val subId: Int,
    val parts: Int
)

data class MicroDataPingResult(
    val ok: Boolean,
    val slotIndex: Int,
    val subId: Int,
    val httpStatus: Int,
    val elapsedMs: Long,
    val url: String
)

data class DialHangupResult(
    val dialed: Boolean,
    val hungUp: Boolean,
    val slotIndex: Int,
    val subId: Int,
    val elapsedMs: Long
)

data class CallStateEvent(
    val state: String,
    val number: String,
    val slotIndex: Int?,
    val subId: Int?,
    val direction: String,
    val startedAt: Long?
)

data class CallDialResult(
    val dialed: Boolean,
    val slotIndex: Int,
    val subId: Int
)

sealed interface IncomingMessage {
    data class Pong(val ts: Long) : IncomingMessage
    data class Ping(val ts: Long) : IncomingMessage
    data class Command(
        val type: String,
        val id: String,
        val ts: Long,
        val payload: JSONObject
    ) : IncomingMessage
    data class Unknown(val type: String, val id: String?, val ts: Long) : IncomingMessage
}

sealed class CommandPayload {
    data object GetStatus : CommandPayload()
    data class ListProfiles(val slotIndex: Int) : CommandPayload()
    data class EnableProfile(val slotIndex: Int, val seIndex: Int, val iccid: String) : CommandPayload()
    data class SetNickname(
        val slotIndex: Int,
        val seIndex: Int,
        val iccid: String,
        val nickname: String
    ) : CommandPayload()
    data class DownloadProfile(
        val slotIndex: Int,
        val seIndex: Int,
        val activationCode: String,
        val confirmationCode: String
    ) : CommandPayload()
    data class SyncSms(
        val limit: Int,
        val sinceTs: Long,
        val beforeTs: Long = 0L,
        val beforeId: Long = 0L
    ) : CommandPayload()
    data class SendSms(val slotIndex: Int, val to: String, val body: String) : CommandPayload()
    data class MicroDataPing(val slotIndex: Int, val url: String, val timeoutMs: Long) : CommandPayload()
    data class DialHangup(val slotIndex: Int, val to: String, val ringSecs: Int) : CommandPayload()
    data class CallDial(val slotIndex: Int, val to: String) : CommandPayload()
    data object CallAnswer : CommandPayload()
    data object CallHangup : CommandPayload()
    data object GetCallState : CommandPayload()
    data object GetAdbWifi : CommandPayload()
    data class SetWirelessAdb(
        val enabled: Boolean,
        val rediscover: Boolean = true,
        val ttlSeconds: Int = 0
    ) : CommandPayload()
}

class GatewayCommandException(
    val code: String,
    override val message: String
) : RuntimeException(message)
