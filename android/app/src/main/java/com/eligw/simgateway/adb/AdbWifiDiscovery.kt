package com.eligw.simgateway.adb

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Build
import com.eligw.simgateway.service.GatewayEventBus
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.selects.onTimeout
import kotlinx.coroutines.selects.select
import kotlinx.coroutines.suspendCancellableCoroutine
import kotlinx.coroutines.withTimeoutOrNull
import java.net.InetAddress
import java.util.Collections
import java.util.concurrent.Executor
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.coroutines.resume

data class AdbEndpoint(
    val ip: String,
    val port: Int,
    val instanceName: String?
)

object AdbWifiDiscovery {

    const val SERVICE_TYPE = "_adb-tls-connect._tcp"
    const val ADB_INSTANCE_PREFIX = "adb-"

    private const val DEFAULT_DISCOVER_TIMEOUT_MS = 15_000L
    private const val RETRY_ATTEMPT_TIMEOUT_MS = 3_500L
    private const val RESOLVE_TIMEOUT_MS = 2_500L
    private const val SETTLE_WINDOW_MS = 1_500L
    private const val PORT_PROBE_TIMEOUT_MS = 600

    private val callbackExecutor: Executor by lazy {
        Executors.newSingleThreadExecutor { runnable ->
            Thread(runnable, "asgw-nsd").apply { isDaemon = true }
        }
    }

    suspend fun discover(context: Context, timeoutMs: Long = DEFAULT_DISCOVER_TIMEOUT_MS): AdbEndpoint? {
        if (timeoutMs <= 0L) return null
        return try {
            withTimeoutOrNull(timeoutMs) {
                discoverInternal(context.applicationContext, timeoutMs)
            }
        } catch (ce: CancellationException) {
            throw ce
        } catch (_: Throwable) {
            null
        }
    }

    suspend fun discoverWithRetry(
        context: Context,
        attempts: Int = 5,
        delayMs: Long = 800L
    ): AdbEndpoint? {
        val safeAttempts = attempts.coerceAtLeast(1)
        val safeDelayMs = delayMs.coerceAtLeast(0L)
        for (attempt in 1..safeAttempts) {
            if (!currentCoroutineContext().isActive) return null
            val found = discover(context, timeoutMs = RETRY_ATTEMPT_TIMEOUT_MS)
            if (found != null) {
                return found
            }
            if (attempt < safeAttempts && safeDelayMs > 0L) {
                try {
                    delay(safeDelayMs)
                } catch (ce: CancellationException) {
                    throw ce
                } catch (_: Throwable) {
                    return null
                }
            }
        }
        return null
    }

    internal fun selectBestEndpoint(
        candidates: List<AdbEndpoint>,
        localWifiIp: String?
    ): AdbEndpoint? {
        val valid = candidates
            .mapNotNull { candidate ->
                val ip = candidate.ip.trim()
                val name = candidate.instanceName?.trim()?.ifEmpty { null }
                if (ip.isEmpty() || candidate.port !in 1..65535) {
                    null
                } else {
                    AdbEndpoint(ip = ip, port = candidate.port, instanceName = name)
                }
            }
            .sortedByDescending { it.instanceName?.startsWith(ADB_INSTANCE_PREFIX) == true }
            .distinctBy { it.ip to it.port }

        if (valid.isEmpty()) return null

        val normalizedLocalIp = localWifiIp?.trim()?.ifEmpty { null }

        if (normalizedLocalIp != null) {
            val prefixAndIpMatches = valid.filter {
                it.instanceName?.startsWith(ADB_INSTANCE_PREFIX) == true &&
                    it.ip == normalizedLocalIp
            }
            if (prefixAndIpMatches.size == 1) return prefixAndIpMatches.first()
            if (prefixAndIpMatches.size > 1) return null

            val ipMatches = valid.filter { it.ip == normalizedLocalIp }
            if (ipMatches.size == 1) return ipMatches.first()
            if (ipMatches.size > 1) return null
        } else {
            val prefixMatches = valid.filter {
                it.instanceName?.startsWith(ADB_INSTANCE_PREFIX) == true
            }
            if (prefixMatches.size == 1) return prefixMatches.first()
            if (prefixMatches.size > 1) return null
        }

        if (normalizedLocalIp != null) return null
        if (valid.size == 1) return valid.first()
        return null
    }

    internal fun pickResolvedHost(addresses: List<InetAddress>, localWifiIp: String?): String? {
        val normalizedLocalIp = localWifiIp?.trim()?.ifEmpty { null }
        if (normalizedLocalIp != null) {
            val exact = addresses.firstOrNull { it.hostAddress == normalizedLocalIp }
            if (exact != null) return normalizedLocalIp
        }
        return AdbWifiHelper.selectWifiIpv4(addresses)
            ?: addresses.firstOrNull { !it.isLoopbackAddress }?.hostAddress
    }

    private suspend fun discoverInternal(
        appContext: Context,
        timeoutMs: Long
    ): AdbEndpoint? = coroutineScope {
        val nsdManager = appContext.getSystemService(NsdManager::class.java) ?: return@coroutineScope null
        val localWifiIp = AdbWifiHelper.wifiIpAddress(appContext)

        val foundChannel = Channel<NsdServiceInfo>(Channel.UNLIMITED)
        val verifyChannel = Channel<AdbEndpoint>(Channel.UNLIMITED)
        val resolvedChannel = Channel<AdbEndpoint>(Channel.UNLIMITED)
        val discoveryFailed = CompletableDeferred<Unit>()
        val discoveryRegistered = AtomicBoolean(false)
        val callbacksClosed = AtomicBoolean(false)

        val serviceInfoCallbacks = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            Collections.synchronizedList(mutableListOf<NsdManager.ServiceInfoCallback>())
        } else {
            null
        }

        val discoveryListener = object : NsdManager.DiscoveryListener {
            override fun onStartDiscoveryFailed(serviceType: String?, errorCode: Int) {
                GatewayEventBus.log("NSD start discovery failed ($serviceType, err=$errorCode)")
                discoveryFailed.complete(Unit)
            }

            override fun onStopDiscoveryFailed(serviceType: String?, errorCode: Int) {
                // Ignore stop failures during cleanup
            }

            override fun onDiscoveryStarted(serviceType: String?) {
                // Active
            }

            override fun onDiscoveryStopped(serviceType: String?) {
                discoveryRegistered.set(false)
            }

            override fun onServiceFound(serviceInfo: NsdServiceInfo?) {
                if (serviceInfo != null) {
                    foundChannel.trySend(serviceInfo)
                }
            }

            override fun onServiceLost(serviceInfo: NsdServiceInfo?) {
                // Keep previously resolved candidates for selection within this short scan window
            }
        }

        var verifyJob: Job? = null
        var resolverJob: Job? = null
        try {
            try {
                nsdManager.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, discoveryListener)
                discoveryRegistered.set(true)
            } catch (e: Throwable) {
                GatewayEventBus.log("NSD discoverServices threw: ${e.message}")
                return@coroutineScope null
            }

            resolverJob = launch(Dispatchers.IO) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
                    for (info in foundChannel) {
                        val cb = object : NsdManager.ServiceInfoCallback {
                            override fun onServiceInfoCallbackRegistrationFailed(errorCode: Int) {
                                // Ignore single service failure
                            }

                            override fun onServiceUpdated(serviceInfo: NsdServiceInfo) {
                                val ip = pickResolvedHost(serviceInfo.hostAddresses, localWifiIp)
                                val port = serviceInfo.port
                                if (ip != null && port in 1..65535) {
                                    verifyChannel.trySend(
                                        AdbEndpoint(
                                            ip = ip,
                                            port = port,
                                            instanceName = serviceInfo.serviceName
                                        )
                                    )
                                }
                            }

                            override fun onServiceLost() {
                                // Ignore
                            }

                            override fun onServiceInfoCallbackUnregistered() {
                                // Ignore
                            }
                        }
                        val list = serviceInfoCallbacks ?: continue
                        synchronized(list) {
                            if (callbacksClosed.get()) return@launch
                            list.add(cb)
                        }
                        try {
                            nsdManager.registerServiceInfoCallback(info, callbackExecutor, cb)
                        } catch (_: Throwable) {
                            synchronized(list) { list.remove(cb) }
                        }
                    }
                } else {
                    for (info in foundChannel) {
                        val resolved = withTimeoutOrNull(RESOLVE_TIMEOUT_MS) {
                            resolveLegacy(nsdManager, info, localWifiIp)
                        }
                        if (resolved != null) {
                            verifyChannel.trySend(resolved)
                        }
                    }
                }
            }

            verifyJob = launch(Dispatchers.IO) {
                val seen = HashSet<String>()
                for (cand in verifyChannel) {
                    val key = "${cand.ip}:${cand.port}"
                    if (!seen.add(key)) continue
                    // mDNS answers can be stale for a moment after adbd restarts;
                    // only accept a port that actually accepts a TCP connection.
                    if (AdbWifiHelper.isPortReachable(cand.ip, cand.port, PORT_PROBE_TIMEOUT_MS)) {
                        resolvedChannel.trySend(cand)
                    }
                }
            }

            val candidates = LinkedHashMap<String, AdbEndpoint>()
            var settleDeadlineNs: Long? = null

            while (isActive) {
                if (discoveryFailed.isCompleted && candidates.isEmpty()) {
                    return@coroutineScope null
                }

                val remainingSettleMs = settleDeadlineNs?.let { deadline ->
                    ((deadline - System.nanoTime()) / 1_000_000L).coerceAtLeast(0L)
                }
                if (remainingSettleMs != null && remainingSettleMs == 0L) {
                    break
                }

                var shouldBreak = false
                var immediateWinner: AdbEndpoint? = null

                @Suppress("OPT_IN_USAGE")
                select<Unit> {
                    resolvedChannel.onReceive { endpoint ->
                        val key = "${endpoint.instanceName.orEmpty()}|${endpoint.ip}:${endpoint.port}"
                        candidates[key] = endpoint
                        if (localWifiIp != null &&
                            endpoint.ip == localWifiIp &&
                            endpoint.instanceName?.startsWith(ADB_INSTANCE_PREFIX) == true
                        ) {
                            immediateWinner = endpoint
                        } else if (settleDeadlineNs == null) {
                            settleDeadlineNs = System.nanoTime() +
                                TimeUnit.MILLISECONDS.toNanos(minOf(SETTLE_WINDOW_MS, timeoutMs))
                        }
                    }
                    if (!discoveryFailed.isCompleted) {
                        discoveryFailed.onAwait {
                            if (candidates.isEmpty()) {
                                shouldBreak = true
                            }
                        }
                    }
                    if (remainingSettleMs != null) {
                        onTimeout(remainingSettleMs) {
                            shouldBreak = true
                        }
                    }
                }

                if (immediateWinner != null) {
                    return@coroutineScope immediateWinner
                }
                if (shouldBreak) {
                    break
                }
            }

            selectBestEndpoint(candidates.values.toList(), localWifiIp)
        } finally {
            resolverJob?.cancel()
            verifyJob?.cancel()
            foundChannel.close()
            verifyChannel.close()
            resolvedChannel.close()

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE && serviceInfoCallbacks != null) {
                val snapshot = synchronized(serviceInfoCallbacks) {
                    callbacksClosed.set(true)
                    serviceInfoCallbacks.toList().also { serviceInfoCallbacks.clear() }
                }
                for (cb in snapshot) {
                    runCatching { nsdManager.unregisterServiceInfoCallback(cb) }
                }
            }

            if (discoveryRegistered.compareAndSet(true, false)) {
                runCatching { nsdManager.stopServiceDiscovery(discoveryListener) }
            }
        }
    }

    @Suppress("DEPRECATION")
    private suspend fun resolveLegacy(
        nsdManager: NsdManager,
        serviceInfo: NsdServiceInfo,
        localWifiIp: String?
    ): AdbEndpoint? = suspendCancellableCoroutine { cont ->
        val listener = object : NsdManager.ResolveListener {
            override fun onResolveFailed(info: NsdServiceInfo?, errorCode: Int) {
                if (cont.isActive) cont.resume(null)
            }

            override fun onServiceResolved(info: NsdServiceInfo?) {
                if (!cont.isActive) return
                if (info == null) {
                    cont.resume(null)
                    return
                }
                val ip = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    pickResolvedHost(info.hostAddresses, localWifiIp)
                } else {
                    info.host?.let { pickResolvedHost(listOf(it), localWifiIp) }
                }
                val port = info.port
                if (ip != null && port in 1..65535) {
                    cont.resume(AdbEndpoint(ip = ip, port = port, instanceName = info.serviceName))
                } else {
                    cont.resume(null)
                }
            }
        }
        try {
            nsdManager.resolveService(serviceInfo, listener)
        } catch (_: Throwable) {
            if (cont.isActive) cont.resume(null)
        }
    }
}
