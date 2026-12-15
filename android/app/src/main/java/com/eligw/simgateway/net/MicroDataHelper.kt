package com.eligw.simgateway.net

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.os.SystemClock
import android.telephony.SubscriptionInfo
import android.telephony.SubscriptionManager
import androidx.core.content.ContextCompat
import com.eligw.simgateway.protocol.GatewayCommandException
import com.eligw.simgateway.protocol.MicroDataPingResult
import com.eligw.simgateway.protocol.ProtocolCodec
import com.eligw.simgateway.service.GatewayEventBus
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.net.HttpURLConnection
import java.net.URL

class MicroDataHelper(context: Context) {

    private val appContext = context.applicationContext

    @SuppressLint("MissingPermission")
    suspend fun ping(
        slotIndex: Int,
        url: String = ProtocolCodec.DEFAULT_MICRO_DATA_PING_URL,
        timeoutMs: Long = ProtocolCodec.DEFAULT_MICRO_DATA_TIMEOUT_MS
    ): MicroDataPingResult {
        if (slotIndex !in 0..1) {
            throw GatewayCommandException("INVALID_ARGS", "slot_index must be 0 or 1")
        }
        val trimmedUrl = url.trim()
        if (!(trimmedUrl.startsWith("https://") || trimmedUrl.startsWith("http://"))) {
            throw GatewayCommandException("INVALID_ARGS", "url must start with https:// or http://")
        }
        val parsedUrl = try {
            URL(trimmedUrl)
        } catch (e: Exception) {
            throw GatewayCommandException("INVALID_ARGS", "Invalid url: ${e.message}")
        }
        val clampedTimeoutMs = timeoutMs.coerceIn(
            ProtocolCodec.MIN_MICRO_DATA_TIMEOUT_MS,
            ProtocolCodec.MAX_MICRO_DATA_TIMEOUT_MS
        )

        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.READ_PHONE_STATE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("PERMISSION_DENIED", "READ_PHONE_STATE permission not granted")
        }
        if (ContextCompat.checkSelfPermission(appContext, Manifest.permission.CHANGE_NETWORK_STATE) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            throw GatewayCommandException("PERMISSION_DENIED", "CHANGE_NETWORK_STATE permission not granted")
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

        val defaultDataSubId = SubscriptionManager.getDefaultDataSubscriptionId()
        if (defaultDataSubId != SubscriptionManager.INVALID_SUBSCRIPTION_ID &&
            defaultDataSubId >= 0 &&
            defaultDataSubId != subId
        ) {
            val otherDataSub = subs.firstOrNull { it.subscriptionId == defaultDataSubId }
            if (otherDataSub != null) {
                val msg = "Cellular data is assigned to slot ${otherDataSub.simSlotIndex} (subId=$defaultDataSubId), " +
                    "not slot $slotIndex (subId=$subId). Non-root requestNetwork(TRANSPORT_CELLULAR) uses the " +
                    "system's active data SIM; switch mobile data to slot $slotIndex first."
                GatewayEventBus.log("micro_data_ping warning: $msg")
                throw GatewayCommandException("DATA_SIM_MISMATCH", msg)
            } else {
                GatewayEventBus.log(
                    "micro_data_ping warning: defaultDataSubId=$defaultDataSubId differs from slot $slotIndex subId=$subId"
                )
            }
        }

        val cm = appContext.getSystemService(ConnectivityManager::class.java)
            ?: throw GatewayCommandException("CELLULAR_UNAVAILABLE", "ConnectivityManager unavailable")

        val startMs = SystemClock.elapsedRealtime()
        val request = NetworkRequest.Builder()
            .addTransportType(NetworkCapabilities.TRANSPORT_CELLULAR)
            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
            .build()

        val networkDeferred = CompletableDeferred<Network>()
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) {
                networkDeferred.complete(network)
            }

            override fun onUnavailable() {
                networkDeferred.completeExceptionally(
                    GatewayCommandException(
                        "CELLULAR_UNAVAILABLE",
                        "无法建立蜂窝数据连接：请确认手机已开启移动数据（漫游卡需开启数据漫游）"
                    )
                )
            }
        }

        var registered = false
        try {
            try {
                cm.requestNetwork(request, callback, clampedTimeoutMs.toInt())
                registered = true
            } catch (e: SecurityException) {
                throw GatewayCommandException("CELLULAR_UNAVAILABLE", "requestNetwork denied: ${e.message}")
            } catch (e: Exception) {
                throw GatewayCommandException("CELLULAR_UNAVAILABLE", "requestNetwork failed: ${e.message}")
            }

            val network = withTimeoutOrNull(clampedTimeoutMs + 1_000L) {
                networkDeferred.await()
            } ?: throw GatewayCommandException(
                "CELLULAR_UNAVAILABLE",
                "无法建立蜂窝数据连接：请确认手机已开启移动数据（漫游卡需开启数据漫游）"
            )

            val status = withContext(Dispatchers.IO) {
                var conn: HttpURLConnection? = null
                try {
                    conn = (network.openConnection(parsedUrl) as HttpURLConnection).apply {
                        requestMethod = "HEAD"
                        instanceFollowRedirects = false
                        connectTimeout = HTTP_CONNECT_TIMEOUT_MS
                        readTimeout = HTTP_READ_TIMEOUT_MS
                        useCaches = false
                    }
                    val code = conn.responseCode
                    val stream = try {
                        conn.inputStream
                    } catch (_: Exception) {
                        conn.errorStream
                    }
                    if (stream != null) {
                        stream.use { input ->
                            val buf = ByteArray(1024)
                            input.read(buf)
                        }
                    }
                    code
                } catch (e: GatewayCommandException) {
                    throw e
                } catch (e: Exception) {
                    throw GatewayCommandException(
                        "HTTP_PING_FAILED",
                        "Cellular HTTP HEAD failed (${e.javaClass.simpleName}): ${e.message ?: "unknown error"}"
                    )
                } finally {
                    conn?.disconnect()
                }
            }

            val elapsedMs = (SystemClock.elapsedRealtime() - startMs).coerceAtLeast(0L)
            GatewayEventBus.log(
                "micro_data_ping slot=$slotIndex subId=$subId status=$status elapsed=${elapsedMs}ms"
            )
            return MicroDataPingResult(
                ok = status in 100..499,
                slotIndex = slotIndex,
                subId = subId,
                httpStatus = status,
                elapsedMs = elapsedMs,
                url = trimmedUrl
            )
        } finally {
            if (registered) {
                runCatching { cm.unregisterNetworkCallback(callback) }
            }
        }
    }

    companion object {
        private const val HTTP_CONNECT_TIMEOUT_MS = 10_000
        private const val HTTP_READ_TIMEOUT_MS = 10_000
    }
}
