package com.eligw.simgateway.call

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.telecom.PhoneAccountHandle
import android.telecom.TelecomManager
import android.telephony.PhoneNumberUtils
import android.telephony.SubscriptionInfo
import android.telephony.SubscriptionManager
import android.telephony.TelephonyManager
import androidx.core.content.ContextCompat
import com.eligw.simgateway.protocol.CallDialResult
import com.eligw.simgateway.protocol.CallStateEvent
import com.eligw.simgateway.protocol.DialHangupResult
import com.eligw.simgateway.protocol.GatewayCommandException
import com.eligw.simgateway.protocol.ProtocolCodec
import com.eligw.simgateway.service.GatewayEventBus
import kotlinx.coroutines.delay

class CallHelper(
    context: Context,
    private val callStateTracker: CallStateTracker = CallStateTracker()
) {

    private val appContext = context.applicationContext

    private data class PlacedCall(
        val subId: Int,
        val target: String,
        val telecomManager: TelecomManager,
        val startElapsedMs: Long
    )

    fun dial(slotIndex: Int, to: String): CallDialResult {
        val placed = placeOutboundCall(slotIndex = slotIndex, to = to, logPrefix = "call_dial")
        return CallDialResult(
            dialed = true,
            slotIndex = slotIndex,
            subId = placed.subId
        )
    }

    @SuppressLint("MissingPermission")
    fun answer(): Boolean {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.ANSWER_PHONE_CALLS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "ANSWER_PHONE_CALLS permission not granted")
        }
        val telecomManager = appContext.getSystemService(TelecomManager::class.java)
            ?: throw GatewayCommandException("NO_TELEPHONY", "TelecomManager unavailable")

        try {
            @Suppress("DEPRECATION")
            telecomManager.acceptRingingCall()
        } catch (e: SecurityException) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "acceptRingingCall permission denied: ${e.message}")
        } catch (e: Exception) {
            throw GatewayCommandException("CALL_FAILED", "acceptRingingCall failed: ${e.message}")
        }

        GatewayEventBus.log("call_answer accepted ringing call")
        return true
    }

    @SuppressLint("MissingPermission")
    suspend fun hangup(): Boolean {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.ANSWER_PHONE_CALLS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "ANSWER_PHONE_CALLS permission not granted")
        }
        val telecomManager = appContext.getSystemService(TelecomManager::class.java)
            ?: throw GatewayCommandException("NO_TELEPHONY", "TelecomManager unavailable")

        var hungUp = endCallOrThrow(telecomManager)
        if (!hungUp) {
            delay(HANGUP_RETRY_DELAY_MS)
            hungUp = endCallOrThrow(telecomManager)
        }
        GatewayEventBus.log("call_hangup hungUp=$hungUp")
        return hungUp
    }

    fun getCurrentCallState(): CallStateEvent = callStateTracker.currentState()

    @SuppressLint("MissingPermission")
    suspend fun dialAndHangup(
        slotIndex: Int,
        to: String,
        ringSecs: Int = ProtocolCodec.DEFAULT_DIAL_RING_SECS
    ): DialHangupResult {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.ANSWER_PHONE_CALLS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "ANSWER_PHONE_CALLS permission not granted")
        }

        val clampedRingSecs = ringSecs.coerceIn(
            ProtocolCodec.MIN_DIAL_RING_SECS,
            ProtocolCodec.MAX_DIAL_RING_SECS
        )

        val placed = placeOutboundCall(
            slotIndex = slotIndex,
            to = to,
            logPrefix = "dial_hangup",
            extraLogSuffix = " ringSecs=$clampedRingSecs"
        )

        delay(clampedRingSecs * 1000L)
        var hungUp = tryEndCall(placed.telecomManager)
        if (!hungUp) {
            delay(500L)
            hungUp = tryEndCall(placed.telecomManager)
        }

        val elapsedMs = (SystemClock.elapsedRealtime() - placed.startElapsedMs).coerceAtLeast(0L)
        GatewayEventBus.log(
            "dial_hangup complete slot=$slotIndex subId=${placed.subId} hungUp=$hungUp elapsed=${elapsedMs}ms"
        )

        return DialHangupResult(
            dialed = true,
            hungUp = hungUp,
            slotIndex = slotIndex,
            subId = placed.subId,
            elapsedMs = elapsedMs
        )
    }

    @SuppressLint("MissingPermission")
    private fun placeOutboundCall(
        slotIndex: Int,
        to: String,
        logPrefix: String,
        extraLogSuffix: String = ""
    ): PlacedCall {
        if (slotIndex !in 0..1) {
            throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
        }
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.CALL_PHONE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "CALL_PHONE permission not granted")
        }
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.READ_PHONE_STATE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "READ_PHONE_STATE permission not granted")
        }

        val target = to.trim()
        if (target.isEmpty()) {
            throw GatewayCommandException("INVALID_ARGS", "to is required")
        }

        val tm = appContext.getSystemService(TelephonyManager::class.java)
        if (isEmergencyTarget(tm, target)) {
            throw GatewayCommandException("EMERGENCY_BLOCKED", "Refusing to dial emergency number '$target'")
        }

        val sm = appContext.getSystemService(SubscriptionManager::class.java)
            ?: throw GatewayCommandException("NO_TELEPHONY", "SubscriptionManager unavailable")
        val subs: List<SubscriptionInfo> = try {
            sm.activeSubscriptionInfoList ?: emptyList()
        } catch (e: SecurityException) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "Cannot read subscriptions: ${e.message}")
        }
        val subInfo = subs.firstOrNull { it.simSlotIndex == slotIndex }
            ?: throw GatewayCommandException("NO_ACTIVE_SIM", "No active SIM subscription on slot $slotIndex")
        val subId = subInfo.subscriptionId

        val telecomManager = appContext.getSystemService(TelecomManager::class.java)
            ?: throw GatewayCommandException("NO_TELEPHONY", "TelecomManager unavailable")

        val matchedAccount = findPhoneAccountHandle(telecomManager, tm, subInfo)
        val extras = Bundle().apply {
            if (matchedAccount != null) {
                putParcelable(TelecomManager.EXTRA_PHONE_ACCOUNT_HANDLE, matchedAccount)
            }
        }

        val startElapsedMs = SystemClock.elapsedRealtime()
        val uri = Uri.fromParts("tel", target, null)
        callStateTracker.recordOutboundDial(
            number = target,
            slotIndex = slotIndex,
            subId = subId,
            startedAt = System.currentTimeMillis()
        )
        try {
            telecomManager.placeCall(uri, extras)
        } catch (e: SecurityException) {
            callStateTracker.clearOutboundDial()
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "placeCall permission denied: ${e.message}")
        } catch (e: Exception) {
            callStateTracker.clearOutboundDial()
            throw GatewayCommandException("CALL_FAILED", "placeCall failed: ${e.message}")
        }

        GatewayEventBus.log(
            "$logPrefix placed call slot=$slotIndex subId=$subId to=$target account=${matchedAccount?.id ?: "default"}$extraLogSuffix"
        )

        return PlacedCall(
            subId = subId,
            target = target,
            telecomManager = telecomManager,
            startElapsedMs = startElapsedMs
        )
    }

    private fun isEmergencyTarget(tm: TelephonyManager?, target: String): Boolean {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && tm != null) {
            val tmResult = runCatching { tm.isEmergencyNumber(target) }.getOrNull()
            if (tmResult == true) return true
        }
        @Suppress("DEPRECATION")
        return runCatching { PhoneNumberUtils.isEmergencyNumber(target) }.getOrDefault(false)
    }

    @SuppressLint("MissingPermission")
    private fun findPhoneAccountHandle(
        telecomManager: TelecomManager,
        telephonyManager: TelephonyManager?,
        subInfo: SubscriptionInfo
    ): PhoneAccountHandle? {
        val accounts = try {
            telecomManager.callCapablePhoneAccounts
        } catch (_: Exception) {
            emptyList()
        }
        if (accounts.isEmpty()) return null

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && telephonyManager != null) {
            val directHandle = runCatching {
                telephonyManager.createForSubscriptionId(subInfo.subscriptionId).phoneAccountHandle
            }.getOrNull()
            if (directHandle != null && accounts.contains(directHandle)) {
                return directHandle
            }
        }

        val subIdStr = subInfo.subscriptionId.toString()
        accounts.firstOrNull { it.id == subIdStr }?.let { return it }

        val iccId = subInfo.iccId?.trim().orEmpty()
        if (iccId.isNotEmpty()) {
            accounts.firstOrNull {
                it.id.equals(iccId, ignoreCase = true) || it.id.contains(iccId, ignoreCase = true)
            }?.let { return it }
        }
        return null
    }

    @Suppress("DEPRECATION")
    private fun endCallOrThrow(telecomManager: TelecomManager): Boolean {
        return try {
            telecomManager.endCall()
        } catch (e: SecurityException) {
            throw GatewayCommandException("CALL_PERMISSION_DENIED", "endCall permission denied: ${e.message}")
        } catch (e: Exception) {
            throw GatewayCommandException("CALL_FAILED", "endCall failed: ${e.message}")
        }
    }

    @Suppress("DEPRECATION")
    private fun tryEndCall(telecomManager: TelecomManager): Boolean {
        return try {
            telecomManager.endCall()
        } catch (e: SecurityException) {
            GatewayEventBus.log("dial_hangup endCall() SecurityException: ${e.message}")
            false
        } catch (e: Exception) {
            GatewayEventBus.log("dial_hangup endCall() error: ${e.message}")
            false
        }
    }

    companion object {
        private const val HANGUP_RETRY_DELAY_MS = 300L
    }
}
