package com.eligw.simgateway.call

import android.Manifest
import android.annotation.SuppressLint
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.os.Build
import android.telephony.PhoneStateListener
import android.telephony.SubscriptionManager
import android.telephony.TelephonyCallback
import android.telephony.TelephonyManager
import androidx.annotation.RequiresApi
import androidx.core.content.ContextCompat
import com.eligw.simgateway.protocol.CallStateEvent
import com.eligw.simgateway.service.GatewayEventBus

class CallStateMonitor(
    context: Context,
    private val tracker: CallStateTracker,
    private val onCallStateEvent: (CallStateEvent) -> Unit
) {
    private val appContext = context.applicationContext
    private val lock = Any()

    private sealed interface CallbackEntry {
        fun unregister()
    }

    @RequiresApi(Build.VERSION_CODES.S)
    private class Api31Entry(
        private val tm: TelephonyManager,
        private val callback: TelephonyCallback
    ) : CallbackEntry {
        override fun unregister() {
            runCatching { tm.unregisterTelephonyCallback(callback) }
        }
    }

    @Suppress("DEPRECATION")
    private class LegacyEntry(
        private val tm: TelephonyManager,
        private val listener: PhoneStateListener
    ) : CallbackEntry {
        override fun unregister() {
            runCatching { tm.listen(listener, PhoneStateListener.LISTEN_NONE) }
        }
    }

    @RequiresApi(Build.VERSION_CODES.S)
    private inner class SubCallStateCallback(
        private val slotIndex: Int?,
        private val subId: Int?
    ) : TelephonyCallback(), TelephonyCallback.CallStateListener {
        override fun onCallStateChanged(state: Int) {
            handleTelephonyState(state = state, number = null, slotIndex = slotIndex, subId = subId)
        }
    }

    private var phoneStateReceiver: BroadcastReceiver? = null
    private val callbackEntries = mutableListOf<CallbackEntry>()
    private var registeredSubs: Map<Int, Int>? = null
    private var started = false

    fun start() {
        synchronized(lock) {
            started = true
            ensureBroadcastReceiverRegisteredLocked()
            refreshSubscriptionsLocked(force = true)
        }
    }

    fun refreshSubscriptions() {
        synchronized(lock) {
            if (!started) return
            ensureBroadcastReceiverRegisteredLocked()
            refreshSubscriptionsLocked(force = false)
        }
    }

    fun stop() {
        synchronized(lock) {
            started = false
            unregisterTelephonyCallbacksLocked()
            phoneStateReceiver?.let { receiver ->
                runCatching { appContext.unregisterReceiver(receiver) }
            }
            phoneStateReceiver = null
            registeredSubs = null
        }
    }

    private fun ensureBroadcastReceiverRegisteredLocked() {
        if (phoneStateReceiver != null) return
        val receiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
                onPhoneStateBroadcast(intent)
            }
        }
        val filter = IntentFilter(TelephonyManager.ACTION_PHONE_STATE_CHANGED)
        try {
            ContextCompat.registerReceiver(
                appContext,
                receiver,
                filter,
                ContextCompat.RECEIVER_EXPORTED
            )
            phoneStateReceiver = receiver
        } catch (e: Exception) {
            GatewayEventBus.log("CallStateMonitor receiver register failed: ${e.message}")
        }
    }

    @SuppressLint("MissingPermission")
    private fun refreshSubscriptionsLocked(force: Boolean) {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.READ_PHONE_STATE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            unregisterTelephonyCallbacksLocked()
            registeredSubs = null
            return
        }

        val tm = appContext.getSystemService(TelephonyManager::class.java) ?: return
        val desiredSubs = readActiveSubMap()

        if (!force && registeredSubs == desiredSubs && callbackEntries.isNotEmpty()) {
            return
        }

        unregisterTelephonyCallbacksLocked()

        if (desiredSubs.isEmpty()) {
            registerSingleCallbackLocked(tm, slotIndex = null, subId = null)
        } else {
            for ((subId, slotIndex) in desiredSubs) {
                val targetTm = runCatching { tm.createForSubscriptionId(subId) }.getOrNull() ?: tm
                registerSingleCallbackLocked(targetTm, slotIndex = slotIndex, subId = subId)
            }
        }

        registeredSubs = desiredSubs
        GatewayEventBus.log(
            "CallStateMonitor registered ${callbackEntries.size} listener(s) subs=$desiredSubs"
        )
    }

    @SuppressLint("MissingPermission")
    private fun registerSingleCallbackLocked(
        tm: TelephonyManager,
        slotIndex: Int?,
        subId: Int?
    ) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            val cb = SubCallStateCallback(slotIndex = slotIndex, subId = subId)
            try {
                tm.registerTelephonyCallback(appContext.mainExecutor, cb)
                callbackEntries.add(Api31Entry(tm, cb))
            } catch (e: Exception) {
                GatewayEventBus.log(
                    "CallStateMonitor registerTelephonyCallback failed (sub=${subId ?: "default"}): ${e.message}"
                )
            }
        } else {
            @Suppress("DEPRECATION")
            val psl = object : PhoneStateListener() {
                @Deprecated("Deprecated in Java")
                override fun onCallStateChanged(state: Int, phoneNumber: String?) {
                    handleTelephonyState(
                        state = state,
                        number = phoneNumber,
                        slotIndex = slotIndex,
                        subId = subId
                    )
                }
            }
            try {
                @Suppress("DEPRECATION")
                tm.listen(psl, PhoneStateListener.LISTEN_CALL_STATE)
                callbackEntries.add(LegacyEntry(tm, psl))
            } catch (e: Exception) {
                GatewayEventBus.log(
                    "CallStateMonitor listen(CALL_STATE) failed (sub=${subId ?: "default"}): ${e.message}"
                )
            }
        }
    }

    private fun unregisterTelephonyCallbacksLocked() {
        for (entry in callbackEntries) {
            entry.unregister()
        }
        callbackEntries.clear()
    }

    @SuppressLint("MissingPermission")
    private fun readActiveSubMap(): Map<Int, Int> {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.READ_PHONE_STATE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return emptyMap()
        }
        val sm = appContext.getSystemService(SubscriptionManager::class.java) ?: return emptyMap()
        val subs = try {
            sm.activeSubscriptionInfoList.orEmpty()
        } catch (_: SecurityException) {
            emptyList()
        }
        return linkedMapOf<Int, Int>().apply {
            for (info in subs) {
                if (info.simSlotIndex in 0..1) {
                    put(info.subscriptionId, info.simSlotIndex)
                }
            }
        }
    }

    private fun onPhoneStateBroadcast(intent: Intent?) {
        if (intent?.action != TelephonyManager.ACTION_PHONE_STATE_CHANGED) return
        val stateStr = intent.getStringExtra(TelephonyManager.EXTRA_STATE) ?: return
        val rawState = when (stateStr) {
            TelephonyManager.EXTRA_STATE_IDLE -> CallStateTracker.RawCallState.IDLE
            TelephonyManager.EXTRA_STATE_RINGING -> CallStateTracker.RawCallState.RINGING
            TelephonyManager.EXTRA_STATE_OFFHOOK -> CallStateTracker.RawCallState.OFFHOOK
            else -> return
        }
        @Suppress("DEPRECATION")
        val number = intent.getStringExtra(TelephonyManager.EXTRA_INCOMING_NUMBER)?.trim().orEmpty()
        val (slotIndex, subId) = extractSlotAndSubId(intent)
        emitIfChanged(rawState = rawState, number = number, slotIndex = slotIndex, subId = subId)
    }

    private fun handleTelephonyState(
        state: Int,
        number: String?,
        slotIndex: Int?,
        subId: Int?
    ) {
        val rawState = when (state) {
            TelephonyManager.CALL_STATE_IDLE -> CallStateTracker.RawCallState.IDLE
            TelephonyManager.CALL_STATE_RINGING -> CallStateTracker.RawCallState.RINGING
            TelephonyManager.CALL_STATE_OFFHOOK -> CallStateTracker.RawCallState.OFFHOOK
            else -> return
        }
        emitIfChanged(rawState = rawState, number = number, slotIndex = slotIndex, subId = subId)
    }

    private fun emitIfChanged(
        rawState: CallStateTracker.RawCallState,
        number: String?,
        slotIndex: Int?,
        subId: Int?
    ) {
        val event = tracker.onCallState(
            rawState = rawState,
            number = number,
            slotIndex = slotIndex,
            subId = subId
        ) ?: return

        GatewayEventBus.log(
            "CALL_STATE state=${event.state} dir=${event.direction} slot=${event.slotIndex ?: "-"} sub=${event.subId ?: "-"} num=${event.number.ifEmpty { "-" }}"
        )
        onCallStateEvent(event)
    }

    private fun extractSlotAndSubId(intent: Intent): Pair<Int?, Int?> {
        val rawSubId = extractIntExtra(
            intent,
            "subscription",
            "android.telephony.extra.SUBSCRIPTION_INDEX",
            "sub_id"
        )?.takeIf { it >= 0 && it != SubscriptionManager.INVALID_SUBSCRIPTION_ID }

        val rawSlot = extractIntExtra(
            intent,
            "android.telephony.extra.SLOT_INDEX",
            "slot",
            "phone",
            "sim_slot"
        )?.takeIf { it in 0..1 }

        val activeSubMap = readActiveSubMap()
        if (rawSubId != null) {
            val activeSlot = activeSubMap[rawSubId]
            if (activeSlot != null) {
                return activeSlot to rawSubId
            }
            return rawSlot to rawSubId
        }
        if (rawSlot != null) {
            val matchedSub = activeSubMap.entries.firstOrNull { it.value == rawSlot }?.key
            return rawSlot to matchedSub
        }
        return null to null
    }

    @Suppress("DEPRECATION")
    private fun extractIntExtra(intent: Intent, vararg keys: String): Int? {
        val extras = intent.extras ?: return null
        for (key in keys) {
            if (!extras.containsKey(key)) continue
            when (val value = extras.get(key)) {
                is Int -> return value
                is Long -> return value.toInt()
                is String -> value.toIntOrNull()?.let { return it }
            }
        }
        return null
    }
}
