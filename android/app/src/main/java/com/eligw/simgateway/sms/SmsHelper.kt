package com.eligw.simgateway.sms

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.ContentResolver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.database.Cursor
import android.database.sqlite.SQLiteException
import android.os.Build
import android.os.Bundle
import android.provider.Telephony
import android.telephony.SmsManager
import android.telephony.SubscriptionInfo
import android.telephony.SubscriptionManager
import androidx.core.content.ContextCompat
import com.eligw.simgateway.protocol.GatewayCommandException
import com.eligw.simgateway.protocol.SendSmsResult
import com.eligw.simgateway.protocol.SmsMessageRecord
import com.eligw.simgateway.protocol.SyncSmsResult
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import java.util.UUID
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

class SmsHelper(private val context: Context) {

    private val appContext = context.applicationContext
    private val subHistory = SubIdSlotHistory.getInstance(appContext)

    @SuppressLint("MissingPermission")
    fun buildSubIdToSlotMap(): Map<Int, Int> {
        val hasPhoneState = ContextCompat.checkSelfPermission(
            appContext,
            Manifest.permission.READ_PHONE_STATE
        ) == PackageManager.PERMISSION_GRANTED
        if (!hasPhoneState) return emptyMap()
        val sm = appContext.getSystemService(SubscriptionManager::class.java) ?: return emptyMap()
        return try {
            val activeMap = filterValidSubSlotPairs(
                (sm.activeSubscriptionInfoList ?: emptyList())
                    .map { it.subscriptionId to it.simSlotIndex }
            )
            subHistory.recordAll(activeMap)
            activeMap
        } catch (_: SecurityException) {
            emptyMap()
        }
    }

    fun resolveSlotIndexForSubId(subId: Int?, map: Map<Int, Int>): Int? {
        if (subId == null || subId < 0 || subId == SubscriptionManager.INVALID_SUBSCRIPTION_ID) return null
        return (map[subId] ?: subHistory.lookup(subId))?.takeIf { it in 0..1 }
    }

    suspend fun syncSms(
        limit: Int,
        sinceTs: Long,
        beforeTs: Long = 0L,
        beforeId: Long = 0L
    ): SyncSmsResult = withContext(Dispatchers.IO) {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.READ_SMS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("SMS_PERMISSION_DENIED", "READ_SMS permission not granted")
        }

        val clampedLimit = limit.coerceIn(1, 500)
        val subToSlot = buildSubIdToSlotMap()
        val results = mutableListOf<SmsMessageRecord>()

        val baseProjection = arrayOf(
            Telephony.Sms._ID,
            Telephony.Sms.TYPE,
            Telephony.Sms.ADDRESS,
            Telephony.Sms.BODY,
            Telephony.Sms.DATE
        )
        val withSubProjection = baseProjection + "sub_id"

        val query = buildSyncSmsQuery(sinceTs = sinceTs, beforeTs = beforeTs, beforeId = beforeId)
        val selectionArgs = query.selectionArgs.toTypedArray()
        val queryLimit = clampedLimit + 1

        val cursor = try {
            querySmsCursor(
                projection = withSubProjection,
                selection = query.selection,
                selectionArgs = selectionArgs,
                sortOrder = query.sortOrder,
                queryLimit = queryLimit
            )
        } catch (e: Exception) {
            if (e is IllegalArgumentException || e is SQLiteException) {
                querySmsCursor(
                    projection = baseProjection,
                    selection = query.selection,
                    selectionArgs = selectionArgs,
                    sortOrder = query.sortOrder,
                    queryLimit = queryLimit
                )
            } else {
                throw e
            }
        }

        var hasMore = false
        cursor?.use { c ->
            val idCol = c.getColumnIndexOrThrow(Telephony.Sms._ID)
            val typeCol = c.getColumnIndexOrThrow(Telephony.Sms.TYPE)
            val addrCol = c.getColumnIndexOrThrow(Telephony.Sms.ADDRESS)
            val bodyCol = c.getColumnIndexOrThrow(Telephony.Sms.BODY)
            val dateCol = c.getColumnIndexOrThrow(Telephony.Sms.DATE)
            val subCol = c.getColumnIndex("sub_id")

            while (c.moveToNext()) {
                if (results.size >= clampedLimit) {
                    hasMore = true
                    break
                }
                val id = c.getLong(idCol)
                val type = c.getInt(typeCol)
                val direction = if (type == Telephony.Sms.MESSAGE_TYPE_SENT) "out" else "in"
                val address = c.getString(addrCol) ?: ""
                val body = c.getString(bodyCol) ?: ""
                val ts = c.getLong(dateCol)
                val subId = if (subCol >= 0 && !c.isNull(subCol)) {
                    c.getInt(subCol).takeIf { it >= 0 }
                } else {
                    null
                }
                val slotIndex = resolveSlotIndexForSubId(subId, subToSlot)

                results.add(
                    SmsMessageRecord(
                        systemSmsId = id,
                        direction = direction,
                        slotIndex = slotIndex,
                        subId = subId,
                        address = address,
                        body = body,
                        ts = ts
                    )
                )
            }
        }

        val ordered = results.reversed()
        val oldest = ordered.firstOrNull()
        SyncSmsResult(
            messages = ordered,
            hasMore = hasMore,
            oldestTs = oldest?.ts ?: 0L,
            oldestId = oldest?.systemSmsId ?: 0L
        )
    }

    private fun querySmsCursor(
        projection: Array<String>,
        selection: String,
        selectionArgs: Array<String>,
        sortOrder: String,
        queryLimit: Int
    ): Cursor? {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            try {
                val args = Bundle().apply {
                    putString(ContentResolver.QUERY_ARG_SQL_SELECTION, selection)
                    putStringArray(ContentResolver.QUERY_ARG_SQL_SELECTION_ARGS, selectionArgs)
                    putString(ContentResolver.QUERY_ARG_SQL_SORT_ORDER, sortOrder)
                    putInt(ContentResolver.QUERY_ARG_LIMIT, queryLimit)
                }
                return appContext.contentResolver.query(
                    Telephony.Sms.CONTENT_URI,
                    projection,
                    args,
                    null
                )
            } catch (_: Exception) {
                // Fall back to legacy 5-arg query() if provider rejects queryArgs Bundle
            }
        }
        return appContext.contentResolver.query(
            Telephony.Sms.CONTENT_URI,
            projection,
            selection,
            selectionArgs,
            sortOrder
        )
    }

    @SuppressLint("MissingPermission")
    fun findLatestIncomingSmsId(address: String, body: String, receivedAt: Long): Long? {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.READ_SMS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            return null
        }
        return try {
            val minTs = (receivedAt - 30_000L).coerceAtLeast(0L)
            val maxTs = receivedAt + 30_000L
            val targetAddr = address.trim()
            appContext.contentResolver.query(
                Telephony.Sms.Inbox.CONTENT_URI,
                arrayOf(
                    Telephony.Sms._ID,
                    Telephony.Sms.ADDRESS,
                    Telephony.Sms.BODY,
                    Telephony.Sms.DATE
                ),
                "${Telephony.Sms.DATE} >= ? AND ${Telephony.Sms.DATE} <= ?",
                arrayOf(minTs.toString(), maxTs.toString()),
                "${Telephony.Sms._ID} DESC"
            )?.use { c ->
                val idCol = c.getColumnIndexOrThrow(Telephony.Sms._ID)
                val addrCol = c.getColumnIndexOrThrow(Telephony.Sms.ADDRESS)
                val bodyCol = c.getColumnIndexOrThrow(Telephony.Sms.BODY)
                val dateCol = c.getColumnIndexOrThrow(Telephony.Sms.DATE)
                var checked = 0
                while (c.moveToNext() && checked < 15) {
                    checked++
                    val rowAddr = (c.getString(addrCol) ?: "").trim()
                    val rowBody = c.getString(bodyCol) ?: ""
                    val rowDate = c.getLong(dateCol)
                    if (rowBody == body &&
                        rowAddr == targetAddr &&
                        rowDate in minTs..maxTs
                    ) {
                        return@use c.getLong(idCol)
                    }
                }
                null
            }
        } catch (_: Exception) {
            null
        }
    }

    @SuppressLint("MissingPermission")
    suspend fun sendSms(slotIndex: Int, to: String, body: String): SendSmsResult {
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.SEND_SMS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("SMS_DENIED", "SEND_SMS permission not granted")
        }
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.READ_PHONE_STATE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("PERMISSION_DENIED", "READ_PHONE_STATE permission not granted")
        }

        val sm = appContext.getSystemService(SubscriptionManager::class.java)
            ?: throw GatewayCommandException("NO_TELEPHONY", "SubscriptionManager unavailable")
        val subs: List<SubscriptionInfo> = try {
            sm.activeSubscriptionInfoList ?: emptyList()
        } catch (e: SecurityException) {
            throw GatewayCommandException("PERMISSION_DENIED", "Cannot read subscriptions: ${e.message}")
        }
        val subInfo = subs.firstOrNull { it.simSlotIndex == slotIndex }
            ?: throw GatewayCommandException("NO_ACTIVE_SIM", "No active SIM subscription on slot $slotIndex")
        val subId = subInfo.subscriptionId

        @Suppress("DEPRECATION")
        val smsManager = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            appContext.getSystemService(SmsManager::class.java).createForSubscriptionId(subId)
        } else {
            SmsManager.getSmsManagerForSubscriptionId(subId)
        }

        val parts = smsManager.divideMessage(body).let {
            if (it.isNullOrEmpty()) arrayListOf(body) else it
        }
        val totalParts = parts.size
        val action = "com.eligw.simgateway.SMS_SENT.${UUID.randomUUID()}"
        val completed = CompletableDeferred<Unit>()
        val remaining = AtomicInteger(totalParts)
        val firstFailure = AtomicReference<GatewayCommandException?>(null)

        val sentReceiver = object : BroadcastReceiver() {
            override fun onReceive(ctx: Context?, intent: Intent?) {
                val code = resultCode
                if (code != Activity.RESULT_OK) {
                    val errCode = intent?.getIntExtra("errorCode", -1) ?: -1
                    val mapped = mapSmsSendError(code, errCode)
                    firstFailure.compareAndSet(null, mapped)
                }
                if (remaining.decrementAndGet() <= 0 && !completed.isCompleted) {
                    val failure = firstFailure.get()
                    if (failure != null) {
                        completed.completeExceptionally(failure)
                    } else {
                        completed.complete(Unit)
                    }
                }
            }
        }

        val filter = IntentFilter(action)
        ContextCompat.registerReceiver(
            appContext,
            sentReceiver,
            filter,
            ContextCompat.RECEIVER_NOT_EXPORTED
        )

        try {
            val piFlags = PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE
            val sentIntents = ArrayList<PendingIntent>(totalParts).apply {
                for (i in 0 until totalParts) {
                    val intent = Intent(action).setPackage(appContext.packageName)
                    add(PendingIntent.getBroadcast(appContext, i, intent, piFlags))
                }
            }

            if (totalParts == 1) {
                smsManager.sendTextMessage(to, null, parts[0], sentIntents[0], null)
            } else {
                smsManager.sendMultipartTextMessage(to, null, parts, sentIntents, null)
            }

            withTimeout(SMS_SEND_TIMEOUT_MS) {
                completed.await()
            }
        } catch (e: GatewayCommandException) {
            throw e
        } catch (e: SecurityException) {
            throw GatewayCommandException("SMS_DENIED", "SMS permission rejected: ${e.message}")
        } catch (e: Exception) {
            throw GatewayCommandException("SMS_FAILED", "Send SMS failed or timed out: ${e.message}")
        } finally {
            try {
                appContext.unregisterReceiver(sentReceiver)
            } catch (_: Exception) {
            }
        }

        return SendSmsResult(slotIndex = slotIndex, subId = subId, parts = totalParts)
    }

    private fun mapSmsSendError(resultCode: Int, errorCode: Int): GatewayCommandException {
        val suffix = if (errorCode >= 0) " (errorCode=$errorCode)" else ""
        return when (resultCode) {
            SmsManager.RESULT_ERROR_RADIO_OFF ->
                GatewayCommandException("SMS_FAILED", "RADIO_OFF$suffix")
            SmsManager.RESULT_ERROR_NO_SERVICE ->
                GatewayCommandException("SMS_FAILED", "NO_SERVICE$suffix")
            SmsManager.RESULT_ERROR_NULL_PDU ->
                GatewayCommandException("SMS_FAILED", "NULL_PDU$suffix")
            SmsManager.RESULT_ERROR_LIMIT_EXCEEDED ->
                GatewayCommandException("SMS_FAILED", "LIMIT_EXCEEDED$suffix")
            SmsManager.RESULT_ERROR_SHORT_CODE_NOT_ALLOWED,
            SmsManager.RESULT_ERROR_SHORT_CODE_NEVER_ALLOWED ->
                GatewayCommandException("SMS_DENIED", "SHORT_CODE_BLOCKED$suffix")
            SmsManager.RESULT_ERROR_GENERIC_FAILURE ->
                GatewayCommandException("SMS_FAILED", "GENERIC_FAILURE$suffix")
            else ->
                GatewayCommandException("SMS_FAILED", "SMS_ERROR_$resultCode$suffix")
        }
    }

    data class SyncSmsQuery(
        val selection: String,
        val selectionArgs: List<String>,
        val sortOrder: String
    )

    companion object {
        private const val SMS_SEND_TIMEOUT_MS = 45_000L

        fun filterValidSubSlotPairs(pairs: Iterable<Pair<Int, Int>>): Map<Int, Int> {
            val out = LinkedHashMap<Int, Int>()
            for ((subId, slotIndex) in pairs) {
                if (subId >= 0 && subId != SubscriptionManager.INVALID_SUBSCRIPTION_ID && slotIndex in 0..1) {
                    out[subId] = slotIndex
                }
            }
            return out
        }

        fun buildSyncSmsQuery(
            sinceTs: Long,
            beforeTs: Long = 0L,
            beforeId: Long = 0L
        ): SyncSmsQuery {
            val safeSince = sinceTs.coerceAtLeast(0L)
            val safeBeforeTs = beforeTs.coerceAtLeast(0L)
            val safeBeforeId = beforeId.coerceAtLeast(0L)

            val selectionBuilder = StringBuilder("${Telephony.Sms.TYPE} IN (1, 2) AND ${Telephony.Sms.DATE} >= ?")
            val args = mutableListOf(safeSince.toString())

            if (safeBeforeTs > 0L) {
                if (safeBeforeId > 0L) {
                    selectionBuilder.append(
                        " AND (${Telephony.Sms.DATE} < ? OR (${Telephony.Sms.DATE} = ? AND ${Telephony.Sms._ID} < ?))"
                    )
                    args.add(safeBeforeTs.toString())
                    args.add(safeBeforeTs.toString())
                    args.add(safeBeforeId.toString())
                } else {
                    selectionBuilder.append(" AND ${Telephony.Sms.DATE} < ?")
                    args.add(safeBeforeTs.toString())
                }
            }
            return SyncSmsQuery(
                selection = selectionBuilder.toString(),
                selectionArgs = args,
                sortOrder = "${Telephony.Sms.DATE} DESC, ${Telephony.Sms._ID} DESC"
            )
        }
    }
}
