package com.eligw.simgateway.adb

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import com.eligw.simgateway.config.GatewayPrefs
import com.eligw.simgateway.protocol.AdbWifiState
import com.eligw.simgateway.service.GatewayEventBus
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

class AdbWifiSupervisor(
    context: Context,
    private val prefs: GatewayPrefs = GatewayPrefs(context),
    private val nowProvider: () -> Long = { System.currentTimeMillis() },
    private val onStateChanged: (AdbWifiState) -> Unit
) {

    private val appContext = context.applicationContext
    private val lock = Any()
    private val operationMutex = Mutex()
    private val activeWifiNetworks = linkedSetOf<Network>()

    private var scope: CoroutineScope? = null
    private var healJob: Job? = null
    private var periodicJob: Job? = null
    private var expiryJob: Job? = null
    private var networkCallback: ConnectivityManager.NetworkCallback? = null

    private var windowExpiryWallMs: Long = prefs.adbWifiWindowExpiryMs.coerceAtLeast(0L)
    private var manualMode: Boolean = false

    @Volatile
    private var started = false

    @Volatile
    private var currentState: AdbWifiState = readLiveBaseState(port = null, reason = null)

    fun start() {
        val activeExpiryToSchedule: Long
        synchronized(lock) {
            if (started) return
            started = true
            val supervisorScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
            scope = supervisorScope

            val maxLoaded = nowProvider() + AdbWifiWindow.MAX_TTL_SECONDS * 1_000L
            val loadedExpiry = prefs.adbWifiWindowExpiryMs.coerceIn(0L, maxLoaded)
            val now = nowProvider()
            if (AdbWifiWindow.isWindowActive(loadedExpiry, now)) {
                windowExpiryWallMs = loadedExpiry
                manualMode = false
                activeExpiryToSchedule = loadedExpiry
            } else {
                if (loadedExpiry > 0L) {
                    prefs.adbWifiWindowExpiryMs = 0L
                }
                windowExpiryWallMs = 0L
                manualMode = false
                activeExpiryToSchedule = 0L
            }

            val cm = appContext.getSystemService(ConnectivityManager::class.java)
            if (cm != null) {
                val cb = object : ConnectivityManager.NetworkCallback() {
                    override fun onAvailable(network: Network) {
                        onWifiAvailable(network)
                    }

                    override fun onLost(network: Network) {
                        onWifiLost(network)
                    }
                }
                networkCallback = cb
                try {
                    val request = NetworkRequest.Builder()
                        .addTransportType(NetworkCapabilities.TRANSPORT_WIFI)
                        .build()
                    cm.registerNetworkCallback(request, cb)
                } catch (e: Throwable) {
                    networkCallback = null
                    GatewayEventBus.log("AdbWifiSupervisor registerNetworkCallback failed: ${e.message}")
                }
            }

            supervisorScope.launch {
                runSafe("initial startup") {
                    handleStartupState()
                }
            }

            periodicJob = supervisorScope.launch {
                while (isActive && started) {
                    // While a window is open, re-heal quickly: an app update (adb
                    // install -r) restarts the agent and the framework may have
                    // zeroed adb_wifi_enabled in the meantime.
                    val windowActive = AdbWifiWindow.isWindowActive(currentWindowExpiry(), nowProvider())
                    delay(if (windowActive) WINDOW_REFRESH_MS else PERIODIC_REFRESH_MS)
                    if (!started) break
                    runSafe("periodic tick") {
                        handlePeriodicTick()
                    }
                }
            }
        }

        if (activeExpiryToSchedule > 0L) {
            scheduleExpiryJob(activeExpiryToSchedule)
        }
    }

    fun stop() {
        val scopeToCancel: CoroutineScope?
        val cbToUnregister: ConnectivityManager.NetworkCallback?
        synchronized(lock) {
            if (!started) return
            started = false
            healJob?.cancel()
            healJob = null
            periodicJob?.cancel()
            periodicJob = null
            expiryJob?.cancel()
            expiryJob = null
            val wasTimedWindow = !manualMode && windowExpiryWallMs > 0L
            if (wasTimedWindow) {
                // Leaving a timed window open would keep the adb port exposed
                // after the service stops — close it here.
                try {
                    AdbWifiHelper.setWirelessAdbEnabled(appContext, false)
                } catch (_: Throwable) {
                }
                windowExpiryWallMs = 0L
                prefs.adbWifiWindowExpiryMs = 0L
            }
            scopeToCancel = scope
            scope = null
            cbToUnregister = networkCallback
            networkCallback = null
            activeWifiNetworks.clear()
        }

        if (cbToUnregister != null) {
            runCatching {
                appContext.getSystemService(ConnectivityManager::class.java)
                    ?.unregisterNetworkCallback(cbToUnregister)
            }
        }
        scopeToCancel?.cancel()
    }

    fun snapshot(): AdbWifiState {
        val now = nowProvider()
        if (synchronized(lock) { AdbWifiWindow.isWindowExpired(windowExpiryWallMs, now) }) {
            val targetScope = synchronized(lock) { if (started) scope else null }
            targetScope?.launch {
                runSafe("snapshot expiry") {
                    expireWindowIfNeeded()
                }
            }
        }
        return buildSnapshotState(now)
    }

    suspend fun snapshotCheckingExpiry(): AdbWifiState {
        if (synchronized(lock) { AdbWifiWindow.isWindowExpired(windowExpiryWallMs, nowProvider()) }) {
            expireWindowIfNeeded()
        }
        return buildSnapshotState(nowProvider())
    }

    /**
     * Verify the cached port with a TCP probe and re-discover when it is stale.
     * adbd picks a new random port on every toggle/restart, so a cached port can
     * go dead at any time. [snapshot]/[snapshotCheckingExpiry] stay cheap; this
     * one is for the server-facing "give me the live port" query.
     */
    suspend fun freshSnapshot(): AdbWifiState {
        return operationMutex.withLock {
            if (AdbWifiWindow.isWindowExpired(currentWindowExpiry(), nowProvider())) {
                // NOTE: expireWindowLocked() already runs under operationMutex;
                // calling expireWindowIfNeeded() here would re-enter the
                // non-reentrant Mutex and deadlock the supervisor.
                return@withLock expireWindowLocked()
            }
            val now = nowProvider()
            val enabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
            val ip = AdbWifiHelper.wifiIpAddress(appContext)
            if (!enabled || ip == null) return@withLock buildSnapshotState(now)

            val cached = currentState.port
            if (cached != null && currentState.ip == ip &&
                AdbWifiHelper.isPortReachable(ip, cached)) {
                return@withLock buildSnapshotState(now)
            }

            val endpoint = AdbWifiDiscovery.discoverWithRetry(appContext, attempts = 4, delayMs = 700)
            val ssid = AdbWifiHelper.wifiSsid(appContext)
            val grantCmd = AdbWifiHelper.grantCommand(appContext.packageName)
            val stateNow = nowProvider()
            val remaining = currentWindowRemainingSecs(stateNow)
            val state = if (endpoint != null) {
                AdbWifiState(
                    granted = AdbWifiHelper.isSecureSettingsGranted(appContext),
                    enabled = true,
                    ip = endpoint.ip,
                    port = endpoint.port,
                    ssid = ssid,
                    updatedAt = stateNow,
                    reason = null,
                    grantCommand = grantCmd,
                    windowRemainingSecs = remaining
                )
            } else {
                AdbWifiState(
                    granted = AdbWifiHelper.isSecureSettingsGranted(appContext),
                    enabled = true,
                    ip = ip,
                    port = null,
                    ssid = ssid,
                    updatedAt = stateNow,
                    reason = "端口已失效，重新发现失败（adb 可能正在重启）",
                    grantCommand = grantCmd,
                    windowRemainingSecs = remaining
                )
            }
            publishState(state, forceNotify = true)
            state
        }
    }

    suspend fun setWirelessAdb(
        enabled: Boolean,
        rediscover: Boolean = true,
        ttlSeconds: Int = 0
    ): AdbWifiState {
        return operationMutex.withLock {
            synchronized(lock) {
                healJob?.cancel()
                healJob = null
            }

            val clampedTtl = AdbWifiWindow.clampTtlSeconds(ttlSeconds)
            val grantCmd = AdbWifiHelper.grantCommand(appContext.packageName)
            val granted = AdbWifiHelper.isSecureSettingsGranted(appContext)
            if (!granted) {
                clearWindowLocked()
                val curEnabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
                val ip = AdbWifiHelper.wifiIpAddress(appContext)
                val ssid = AdbWifiHelper.wifiSsid(appContext)
                val discoveredPort = if (curEnabled && rediscover && ip != null) {
                    AdbWifiDiscovery.discoverWithRetry(appContext)?.port
                } else if (curEnabled && ip != null && ip == currentState.ip) {
                    currentState.port
                } else {
                    null
                }
                val state = AdbWifiState(
                    granted = false,
                    enabled = curEnabled,
                    ip = ip,
                    port = discoveredPort,
                    ssid = ssid,
                    updatedAt = nowProvider(),
                    reason = "未授予 WRITE_SECURE_SETTINGS，请先通过 USB 执行一次: $grantCmd",
                    grantCommand = grantCmd,
                    windowRemainingSecs = 0
                )
                publishState(state, forceNotify = true)
                return@withLock state
            }

            if (!enabled) {
                clearWindowLocked()
                val writeResult = AdbWifiHelper.setWirelessAdbEnabled(appContext, false)
                if (writeResult.isFailure) {
                    val errMsg = writeResult.exceptionOrNull()?.message ?: "写入 adb_wifi_enabled 失败"
                    val state = readLiveBaseState(port = null, reason = errMsg)
                    publishState(state, forceNotify = true)
                    return@withLock state
                }
                GatewayEventBus.log("ADB Wi-Fi disabled (window cleared)")
                val state = readLiveBaseState(port = null, reason = null)
                publishState(state, forceNotify = true)
                return@withLock state
            }

            val wasAlreadyEnabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
            val writeResult = AdbWifiHelper.setWirelessAdbEnabled(appContext, true)
            if (writeResult.isFailure) {
                clearWindowLocked()
                val errMsg = writeResult.exceptionOrNull()?.message ?: "写入 adb_wifi_enabled 失败"
                val state = readLiveBaseState(port = null, reason = errMsg)
                publishState(state, forceNotify = true)
                return@withLock state
            }

            val now = nowProvider()
            if (clampedTtl > 0) {
                val expiry = AdbWifiWindow.computeExpiryWallMs(now, clampedTtl)
                synchronized(lock) {
                    windowExpiryWallMs = expiry
                    manualMode = false
                }
                prefs.adbWifiWindowExpiryMs = expiry
                scheduleExpiryJob(expiry)
                schedulePeriodicJob()
                GatewayEventBus.log("ADB Wi-Fi window opened for ${clampedTtl}s")
            } else {
                synchronized(lock) {
                    windowExpiryWallMs = 0L
                    manualMode = true
                    expiryJob?.cancel()
                    expiryJob = null
                }
                prefs.adbWifiWindowExpiryMs = 0L
                GatewayEventBus.log("ADB Wi-Fi enabled in manual mode (no auto-off)")
            }

            if (!rediscover) {
                val ipNow = AdbWifiHelper.wifiIpAddress(appContext)
                val preservedCandidate = if (wasAlreadyEnabled && ipNow != null && ipNow == currentState.ip) {
                    currentState.port
                } else {
                    null
                }
                val preservedPort = if (preservedCandidate != null && ipNow != null &&
                    AdbWifiHelper.isPortReachable(ipNow, preservedCandidate)
                ) preservedCandidate else null
                val state = readLiveBaseState(port = preservedPort, reason = null)
                publishState(state, forceNotify = true)
                return@withLock state
            }

            delay(POST_ENABLE_WAIT_MS)
            val ip = AdbWifiHelper.wifiIpAddress(appContext)
            val ssid = AdbWifiHelper.wifiSsid(appContext)
            val endpoint = if (ip != null) {
                AdbWifiDiscovery.discoverWithRetry(appContext)
            } else {
                null
            }

            val stateNow = nowProvider()
            if (clampedTtl > 0 && AdbWifiWindow.isWindowExpired(currentWindowExpiry(), stateNow)) {
                return@withLock expireWindowLocked()
            }

            val nowEnabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
            val remainingSecs = currentWindowRemainingSecs(stateNow)
            val state = if (endpoint != null && nowEnabled) {
                AdbWifiState(
                    granted = true,
                    enabled = true,
                    ip = endpoint.ip,
                    port = endpoint.port,
                    ssid = ssid,
                    updatedAt = stateNow,
                    reason = null,
                    grantCommand = grantCmd,
                    windowRemainingSecs = remainingSecs
                )
            } else {
                val failReason = when {
                    !nowEnabled -> "无线调试未能保持开启"
                    ip == null -> "Wi-Fi 未连接"
                    else -> "已开启无线调试，但 mDNS 端口发现失败"
                }
                AdbWifiState(
                    granted = true,
                    enabled = nowEnabled,
                    ip = ip,
                    port = null,
                    ssid = ssid,
                    updatedAt = stateNow,
                    reason = failReason,
                    grantCommand = grantCmd,
                    windowRemainingSecs = remainingSecs
                )
            }
            publishState(state, forceNotify = true)
            state
        }
    }

    private suspend fun handleStartupState() {
        operationMutex.withLock {
            val now = nowProvider()
            val expiry = currentWindowExpiry()
            val isManual = synchronized(lock) { manualMode }

            if (AdbWifiWindow.isWindowActive(expiry, now)) {
                val rem = AdbWifiWindow.remainingSeconds(expiry, now)
                GatewayEventBus.log("ADB Wi-Fi: resumed active window (${rem}s remaining)")
                val initial = buildSnapshotState(now)
                publishState(initial, forceNotify = true)
                if (initial.ip != null) {
                    synchronized(lock) {
                        healJob?.cancel()
                        healJob = null
                    }
                    performHealAndDiscoverLocked(forcePublish = true)
                }
                return
            }

            if (expiry > 0L) {
                clearWindowLocked()
            }

            val granted = AdbWifiHelper.isSecureSettingsGranted(appContext)
            val currentlyEnabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
            if (!isManual && currentlyEnabled && granted) {
                GatewayEventBus.log("ADB Wi-Fi: enforcing default OFF on service start (no active window)")
                val writeResult = AdbWifiHelper.setWirelessAdbEnabled(appContext, false)
                val errReason = writeResult.exceptionOrNull()?.message
                val state = readLiveBaseState(port = null, reason = errReason, nowMs = now)
                publishState(state, forceNotify = true)
            } else {
                val state = buildSnapshotState(now)
                publishState(state, forceNotify = true)
            }
        }
    }

    private suspend fun handlePeriodicTick() {
        operationMutex.withLock {
            val now = nowProvider()
            val expiry = currentWindowExpiry()
            if (AdbWifiWindow.isWindowExpired(expiry, now)) {
                expireWindowLocked()
                return
            }
            if (AdbWifiWindow.isWindowActive(expiry, now)) {
                performHealAndDiscoverLocked(forcePublish = true)
            }
        }
    }

    private suspend fun expireWindowIfNeeded() {
        operationMutex.withLock {
            val now = nowProvider()
            if (AdbWifiWindow.isWindowExpired(currentWindowExpiry(), now)) {
                expireWindowLocked()
            }
        }
    }

    private fun expireWindowLocked(): AdbWifiState {
        clearWindowLocked()
        val granted = AdbWifiHelper.isSecureSettingsGranted(appContext)
        val currentlyEnabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
        var reason: String? = "按需窗口已到期，无线调试已自动关闭"
        if (currentlyEnabled) {
            if (granted) {
                val writeResult = AdbWifiHelper.setWirelessAdbEnabled(appContext, false)
                if (writeResult.isFailure) {
                    reason = writeResult.exceptionOrNull()?.message ?: "窗口到期关闭 adb_wifi_enabled 失败"
                }
            } else {
                reason = "按需窗口已到期，但未授予 WRITE_SECURE_SETTINGS，无法关闭无线调试"
            }
        }
        GatewayEventBus.log("ADB Wi-Fi window expired; adb_wifi_enabled=0")
        val state = readLiveBaseState(port = null, reason = reason)
        publishState(state, forceNotify = true)
        return state
    }


    private fun schedulePeriodicJob() {
        val targetScope = synchronized(lock) { if (started) scope else null } ?: return
        synchronized(lock) {
            periodicJob?.cancel()
            periodicJob = targetScope.launch {
                while (isActive && started) {
                    val windowActive = AdbWifiWindow.isWindowActive(currentWindowExpiry(), nowProvider())
                    delay(if (windowActive) WINDOW_REFRESH_MS else PERIODIC_REFRESH_MS)
                    if (!started) break
                    runSafe("periodic tick") {
                        handlePeriodicTick()
                    }
                }
            }
        }
    }

    private fun scheduleExpiryJob(targetExpiryWallMs: Long) {
        val targetScope: CoroutineScope?
        synchronized(lock) {
            expiryJob?.cancel()
            expiryJob = null
            if (!started || targetExpiryWallMs <= 0L) return
            targetScope = scope
        }

        val launched = targetScope?.launch {
            runSafe("window expiry") {
                while (isActive && started) {
                    val now = nowProvider()
                    val currentExpiry = currentWindowExpiry()
                    if (currentExpiry <= 0L) return@runSafe
                    val remainingMs = AdbWifiWindow.remainingDelayMs(currentExpiry, now)
                    if (remainingMs <= 0L) {
                        expireWindowIfNeeded()
                        return@runSafe
                    }
                    delay(remainingMs)
                }
            }
        }

        synchronized(lock) {
            if (started && windowExpiryWallMs == targetExpiryWallMs) {
                expiryJob = launched
            } else {
                launched?.cancel()
            }
        }
    }

    private fun clearWindowLocked() {
        synchronized(lock) {
            windowExpiryWallMs = 0L
            manualMode = false
            expiryJob?.cancel()
            expiryJob = null
            healJob?.cancel()
            healJob = null
        }
        prefs.adbWifiWindowExpiryMs = 0L
    }

    private fun onWifiAvailable(network: Network) {
        val targetScope: CoroutineScope?
        synchronized(lock) {
            if (!started) return
            activeWifiNetworks.add(network)
            if (!AdbWifiWindow.isWindowActive(windowExpiryWallMs, nowProvider())) {
                healJob?.cancel()
                healJob = null
                return
            }
            healJob?.cancel()
            targetScope = scope
        }
        val launched = targetScope?.launch {
            runSafe("wifi available") {
                delay(WIFI_AVAILABLE_DEBOUNCE_MS)
                operationMutex.withLock {
                    val now = nowProvider()
                    val expiry = currentWindowExpiry()
                    if (AdbWifiWindow.isWindowExpired(expiry, now)) {
                        expireWindowLocked()
                    } else if (AdbWifiWindow.isWindowActive(expiry, now)) {
                        performHealAndDiscoverLocked(forcePublish = true)
                    }
                }
            }
        }
        synchronized(lock) {
            if (started && AdbWifiWindow.isWindowActive(windowExpiryWallMs, nowProvider())) {
                healJob = launched
            } else {
                launched?.cancel()
            }
        }
    }

    private fun onWifiLost(network: Network) {
        val targetScope: CoroutineScope?
        val allWifiLost: Boolean
        synchronized(lock) {
            if (!started) return
            activeWifiNetworks.remove(network)
            allWifiLost = activeWifiNetworks.isEmpty()
            if (allWifiLost) {
                healJob?.cancel()
                healJob = null
            }
            targetScope = scope
        }
        if (!allWifiLost) return

        targetScope?.launch {
            runSafe("wifi lost") {
                operationMutex.withLock {
                    if (AdbWifiWindow.isWindowExpired(currentWindowExpiry(), nowProvider())) {
                        expireWindowLocked()
                    } else {
                        val state = readLiveBaseState(port = null, reason = "Wi-Fi 已断开")
                        publishState(state, forceNotify = true)
                    }
                }
            }
        }
    }

    private suspend fun performHealAndDiscoverLocked(forcePublish: Boolean) {
        if (!hasActiveTimedWindow()) return

        val grantCmd = AdbWifiHelper.grantCommand(appContext.packageName)
        val granted = AdbWifiHelper.isSecureSettingsGranted(appContext)
        var enabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
        var ip = AdbWifiHelper.wifiIpAddress(appContext)
        var ssid = AdbWifiHelper.wifiSsid(appContext)

        if (ip == null) {
            val now = nowProvider()
            val state = AdbWifiState(
                granted = granted,
                enabled = enabled,
                ip = null,
                port = null,
                ssid = ssid,
                updatedAt = now,
                reason = "Wi-Fi 未连接",
                grantCommand = grantCmd,
                windowRemainingSecs = currentWindowRemainingSecs(now)
            )
            publishState(state, forceNotify = forcePublish)
            return
        }

        if (granted && !enabled) {
            GatewayEventBus.log("ADB Wi-Fi window active: re-enabling adb_wifi_enabled")
            val writeResult = AdbWifiHelper.setWirelessAdbEnabled(appContext, true)
            if (writeResult.isFailure) {
                val errMsg = writeResult.exceptionOrNull()?.message ?: "写入 adb_wifi_enabled 失败"
                val now = nowProvider()
                val state = AdbWifiState(
                    granted = true,
                    enabled = AdbWifiHelper.isWirelessAdbEnabled(appContext),
                    ip = ip,
                    port = null,
                    ssid = ssid,
                    updatedAt = now,
                    reason = errMsg,
                    grantCommand = grantCmd,
                    windowRemainingSecs = currentWindowRemainingSecs(now)
                )
                publishState(state, forceNotify = true)
                return
            }
            delay(POST_ENABLE_WAIT_MS)
            if (AdbWifiWindow.isWindowExpired(currentWindowExpiry(), nowProvider())) {
                expireWindowLocked()
                return
            }
            enabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
            ip = AdbWifiHelper.wifiIpAddress(appContext)
            ssid = AdbWifiHelper.wifiSsid(appContext)
        }

        if (!enabled) {
            val now = nowProvider()
            val reason = if (!granted) {
                "未授予 WRITE_SECURE_SETTINGS，无法自动开启无线调试"
            } else {
                "无线调试未开启"
            }
            val state = AdbWifiState(
                granted = granted,
                enabled = false,
                ip = ip,
                port = null,
                ssid = ssid,
                updatedAt = now,
                reason = reason,
                grantCommand = grantCmd,
                windowRemainingSecs = currentWindowRemainingSecs(now)
            )
            publishState(state, forceNotify = forcePublish)
            return
        }

        val cachedPort = currentState.port
        val endpoint = when {
            ip != null && cachedPort != null && currentState.ip == ip &&
                AdbWifiHelper.isPortReachable(ip, cachedPort) ->
                AdbEndpoint(ip = ip, port = cachedPort, instanceName = currentState.ip)
            ip != null -> AdbWifiDiscovery.discoverWithRetry(appContext)
            else -> null
        }
        val stateNow = nowProvider()
        if (AdbWifiWindow.isWindowExpired(currentWindowExpiry(), stateNow)) {
            expireWindowLocked()
            return
        }

        enabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
        ip = AdbWifiHelper.wifiIpAddress(appContext)
        ssid = AdbWifiHelper.wifiSsid(appContext)
        val remainingSecs = currentWindowRemainingSecs(stateNow)

        val state = if (endpoint != null && enabled) {
            GatewayEventBus.log("ADB Wi-Fi discovered ${endpoint.ip}:${endpoint.port}")
            AdbWifiState(
                granted = granted,
                enabled = true,
                ip = endpoint.ip,
                port = endpoint.port,
                ssid = ssid,
                updatedAt = stateNow,
                reason = null,
                grantCommand = grantCmd,
                windowRemainingSecs = remainingSecs
            )
        } else {
            val reason = when {
                !enabled -> "无线调试已关闭"
                ip == null -> "Wi-Fi 未连接"
                else -> "mDNS 端口发现失败（_adb-tls-connect._tcp）"
            }
            GatewayEventBus.log("ADB Wi-Fi discovery incomplete: $reason")
            AdbWifiState(
                granted = granted,
                enabled = enabled,
                ip = ip,
                port = null,
                ssid = ssid,
                updatedAt = stateNow,
                reason = reason,
                grantCommand = grantCmd,
                windowRemainingSecs = remainingSecs
            )
        }
        publishState(state, forceNotify = true)
    }

    private fun buildSnapshotState(now: Long): AdbWifiState {
        val prev = currentState
        val granted = AdbWifiHelper.isSecureSettingsGranted(appContext)
        val enabled = AdbWifiHelper.isWirelessAdbEnabled(appContext)
        val ip = AdbWifiHelper.wifiIpAddress(appContext)
        val ssid = AdbWifiHelper.wifiSsid(appContext)
        val grantCmd = AdbWifiHelper.grantCommand(appContext.packageName)
        val windowRemainingSecs = currentWindowRemainingSecs(now)

        // Never return a cached port if wireless ADB is off or Wi-Fi IP changed/dropped.
        val validPort = if (enabled && ip != null && ip == prev.ip) prev.port else null
        val reason = when {
            !enabled && !granted -> prev.reason ?: "未授予 WRITE_SECURE_SETTINGS，无法开启无线调试"
            !enabled -> if (prev.enabled) "无线调试已关闭" else prev.reason
            ip == null -> "Wi-Fi 未连接"
            validPort != null -> null
            else -> prev.reason
        }
        val updatedAt = if (
            prev.granted != granted ||
            prev.enabled != enabled ||
            prev.ip != ip ||
            prev.port != validPort ||
            prev.windowRemainingSecs != windowRemainingSecs
        ) {
            now
        } else {
            prev.updatedAt
        }

        return AdbWifiState(
            granted = granted,
            enabled = enabled,
            ip = ip,
            port = validPort,
            ssid = ssid,
            updatedAt = updatedAt,
            reason = reason,
            grantCommand = grantCmd,
            windowRemainingSecs = windowRemainingSecs
        )
    }

    private fun currentWindowExpiry(): Long = synchronized(lock) { windowExpiryWallMs }

    private fun hasActiveTimedWindow(nowMs: Long = nowProvider()): Boolean =
        synchronized(lock) { AdbWifiWindow.isWindowActive(windowExpiryWallMs, nowMs) }

    private fun currentWindowRemainingSecs(nowMs: Long = nowProvider()): Int =
        synchronized(lock) { AdbWifiWindow.remainingSeconds(windowExpiryWallMs, nowMs) }

    private fun readLiveBaseState(
        port: Int?,
        reason: String?,
        nowMs: Long = nowProvider()
    ): AdbWifiState {
        return AdbWifiState(
            granted = AdbWifiHelper.isSecureSettingsGranted(appContext),
            enabled = AdbWifiHelper.isWirelessAdbEnabled(appContext),
            ip = AdbWifiHelper.wifiIpAddress(appContext),
            port = port,
            ssid = AdbWifiHelper.wifiSsid(appContext),
            updatedAt = nowMs,
            reason = reason,
            grantCommand = AdbWifiHelper.grantCommand(appContext.packageName),
            windowRemainingSecs = currentWindowRemainingSecs(nowMs)
        )
    }

    private fun publishState(state: AdbWifiState, forceNotify: Boolean) {
        val prev = currentState
        currentState = state
        GatewayEventBus.setAdbWifiState(state)
        val changed = prev.granted != state.granted ||
            prev.enabled != state.enabled ||
            prev.ip != state.ip ||
            prev.port != state.port ||
            prev.ssid != state.ssid ||
            prev.reason != state.reason ||
            prev.windowRemainingSecs != state.windowRemainingSecs
        if (forceNotify || changed) {
            try {
                onStateChanged(state)
            } catch (e: Throwable) {
                GatewayEventBus.log("AdbWifiSupervisor listener error: ${e.message}")
            }
        }
    }

    private suspend inline fun runSafe(label: String, block: suspend () -> Unit) {
        try {
            block()
        } catch (ce: CancellationException) {
            throw ce
        } catch (e: Throwable) {
            GatewayEventBus.log("AdbWifiSupervisor [$label] error: ${e.message}")
        }
    }

    companion object {
        private const val WIFI_AVAILABLE_DEBOUNCE_MS = 3_000L
        private const val POST_ENABLE_WAIT_MS = 2_000L
        private const val PERIODIC_REFRESH_MS = 5 * 60_000L
        private const val WINDOW_REFRESH_MS = 20_000L
    }
}
