package com.eligw.simgateway.sms

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.provider.Telephony
import android.telephony.SubscriptionManager
import com.eligw.simgateway.protocol.SmsReceivedEvent
import com.eligw.simgateway.service.GatewayEventBus
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull

class SmsBroadcastReceiver : BroadcastReceiver() {

    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != Telephony.Sms.Intents.SMS_RECEIVED_ACTION) return

        val messages = Telephony.Sms.Intents.getMessagesFromIntent(intent)
        if (messages.isNullOrEmpty()) return

        val appContext = context.applicationContext
        val smsHelper = SmsHelper(appContext)
        val subToSlot = smsHelper.buildSubIdToSlotMap()
        val subHistory = SubIdSlotHistory.getInstance(appContext)
        val outbox = SmsOutbox.getInstance(appContext)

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

        // Cross-check rawSlot vs active subId -> slot mapping; prefer active subId -> slot
        // when rawSubId is valid and active to avoid contradictory (slotIndex, subId) pairs.
        val activeSlotForRawSub = rawSubId?.let { subToSlot[it] }
        val resolvedSub: Int?
        val resolvedSlot: Int?
        if (rawSubId != null && activeSlotForRawSub != null) {
            resolvedSub = rawSubId
            resolvedSlot = activeSlotForRawSub
        } else if (rawSubId != null) {
            resolvedSub = rawSubId
            resolvedSlot = smsHelper.resolveSlotIndexForSubId(rawSubId, subToSlot) ?: rawSlot
            if (resolvedSlot != null) {
                subHistory.recordAll(mapOf(rawSubId to resolvedSlot))
            }
        } else {
            resolvedSlot = rawSlot
            resolvedSub = if (resolvedSlot != null) {
                subToSlot.entries.firstOrNull { it.value == resolvedSlot }?.key
            } else {
                null
            }
        }

        // Reassemble multipart SMS grouped by sender address
        val grouped = LinkedHashMap<String, MutableList<android.telephony.SmsMessage>>()
        for (msg in messages) {
            val sender = msg.displayOriginatingAddress ?: msg.originatingAddress ?: ""
            grouped.getOrPut(sender) { mutableListOf() }.add(msg)
        }

        val pendingResult = goAsync()
        scope.launch {
            try {
                // Give the default SMS app a brief moment to insert into content://sms/inbox
                delay(350L)
                for ((sender, parts) in grouped) {
                    val fullBody = parts.joinToString("") { it.displayMessageBody ?: it.messageBody ?: "" }
                    val receivedAt = parts.firstOrNull()?.timestampMillis?.takeIf { it > 0L }
                        ?: System.currentTimeMillis()
                    val systemSmsId = withTimeoutOrNull(1500L) {
                        smsHelper.findLatestIncomingSmsId(sender, fullBody, receivedAt)
                    }
                    val event = SmsReceivedEvent(
                        slotIndex = resolvedSlot,
                        subId = resolvedSub,
                        address = sender,
                        body = fullBody,
                        receivedAt = receivedAt,
                        systemSmsId = systemSmsId
                    )
                    outbox.enqueue(event)
                    GatewayEventBus.log(
                        "SMS_RECEIVED slot=${resolvedSlot ?: "?"} sub=${resolvedSub ?: "?"} from=$sender len=${fullBody.length} sid=${systemSmsId ?: "null"}"
                    )
                    GatewayEventBus.emitIncomingSms(event)
                }
            } finally {
                pendingResult.finish()
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun extractIntExtra(intent: Intent, vararg keys: String): Int? {
        val extras = intent.extras ?: return null
        for (key in keys) {
            if (!extras.containsKey(key)) continue
            val value = extras.get(key)
            when (value) {
                is Int -> return value
                is Long -> return value.toInt()
                is String -> value.toIntOrNull()?.let { return it }
            }
        }
        return null
    }

    companion object {
        private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    }
}
