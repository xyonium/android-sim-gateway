package com.eligw.simgateway.service

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.NetworkRequest
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import android.telephony.PhoneStateListener
import android.telephony.ServiceState
import android.telephony.SubscriptionManager
import android.telephony.TelephonyCallback
import android.telephony.TelephonyManager
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleService
import androidx.lifecycle.lifecycleScope
import com.eligw.simgateway.AgentApp
import com.eligw.simgateway.R
import com.eligw.simgateway.adb.AdbWifiSupervisor
import com.eligw.simgateway.call.CallHelper
import com.eligw.simgateway.call.CallStateMonitor
import com.eligw.simgateway.config.GatewayPrefs
import com.eligw.simgateway.config.WebSocketUrlBuilder
import com.eligw.simgateway.device.DeviceStatusHelper
import com.eligw.simgateway.euicc.EuiccManager
import com.eligw.simgateway.net.MicroDataHelper
import com.eligw.simgateway.protocol.AdbWifiState
import com.eligw.simgateway.protocol.CallStateEvent
import com.eligw.simgateway.protocol.CommandPayload
import com.eligw.simgateway.protocol.GatewayCommandException
import com.eligw.simgateway.protocol.IncomingMessage
import com.eligw.simgateway.protocol.ProtocolCodec
import com.eligw.simgateway.sms.SmsHelper
import com.eligw.simgateway.sms.SmsOutbox
import com.eligw.simgateway.ui.MainActivity
import kotlinx.coroutines.CompletableDeferred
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
import kotlinx.coroutines.withTimeoutOrNull
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong

class GatewayService : LifecycleService() {

    private lateinit var prefs: GatewayPrefs
    private lateinit var euiccManager: EuiccManager
    private lateinit var smsOutbox: SmsOutbox
    private lateinit var statusHelper: DeviceStatusHelper
    private lateinit var smsHelper: SmsHelper
    private lateinit var microDataHelper: MicroDataHelper
    private lateinit var callHelper: CallHelper
    private lateinit var callStateMonitor: CallStateMonitor
    private lateinit var adbWifiSupervisor: AdbWifiSupervisor
    private lateinit var httpClient: OkHttpClient

    private val stopping = AtomicBoolean(false)
    private val wsLock = Any()
    private val wakeWifiLockGuard = Any()
    private val smsFlushMutex = Mutex()
    private val sessionGeneration = AtomicLong(0L)

    @Volatile
    private var currentSession: ConnectionSession? = null

    private var persistentWakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    private var connectLoopJob: Job? = null
    private var stopJob: Job? = null
    private var smsCollectorJob: Job? = null
    private var statusDebounceJob: Job? = null

    private var networkCallback: ConnectivityManager.NetworkCallback? = null
    private var simReceiver: BroadcastReceiver? = null
    private var subsListener: SubscriptionManager.OnSubscriptionsChangedListener? = null
    private val telephonyCallbacks = mutableListOf<Any>()

    private data class SessionResult(
        val didOpen: Boolean,
        val wasAuthFailure: Boolean,
        val reason: String
    )

    private class ConnectionSession(
        val generation: Long,
        val target: WebSocketUrlBuilder.ConnectTarget,
        val sessionScope: CoroutineScope,
        val closedSignal: CompletableDeferred<SessionResult> = CompletableDeferred()
    ) {
        @Volatile
        var webSocket: WebSocket? = null
        val opened = AtomicBoolean(false)
        val lastInboundElapsed = AtomicLong(0L)

        @Volatile
        var openTimeoutJob: Job? = null

        @Volatile
        var heartbeatJob: Job? = null

        @Volatile
        var statusLoopJob: Job? = null

        fun cancelJobs() {
            openTimeoutJob?.cancel()
            heartbeatJob?.cancel()
            statusLoopJob?.cancel()
            sessionScope.cancel()
        }

        fun completeIfNeeded(result: SessionResult) {
            if (!closedSignal.isCompleted) {
                closedSignal.complete(result)
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        val app = application as AgentApp
        prefs = GatewayPrefs(this)
        euiccManager = app.euiccManager
        smsOutbox = app.smsOutbox
        statusHelper = DeviceStatusHelper(this, euiccManager)
        smsHelper = SmsHelper(this)
        microDataHelper = MicroDataHelper(this)
        callHelper = CallHelper(this, app.callStateTracker)
        callStateMonitor = CallStateMonitor(this, app.callStateTracker) { event ->
            pushCallState(event)
        }
        adbWifiSupervisor = AdbWifiSupervisor(this) { state ->
            pushAdbWifiStatus(state)
        }
        httpClient = OkHttpClient.Builder()
            .pingInterval(PING_INTERVAL_SEC, TimeUnit.SECONDS)
            .connectTimeout(10, TimeUnit.SECONDS)
            .writeTimeout(15, TimeUnit.SECONDS)
            .readTimeout(0, TimeUnit.MILLISECONDS)
            .build()

        startAsForeground("Starting SIM Gateway Agent...")
        registerSignalWatchers()
        callStateMonitor.start()
        startIncomingSmsForwarder()
        adbWifiSupervisor.start()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        super.onStartCommand(intent, flags, startId)
        val action = intent?.action
        if (action == ACTION_STOP) {
            initiateGracefulStop("Stopped by user")
            return START_NOT_STICKY
        }
        if (action == ACTION_REFRESH_WATCHERS) {
            callStateMonitor.refreshSubscriptions()
            return START_STICKY
        }
        if (action == ACTION_SET_WIRELESS_ADB) {
            val enabled = intent.getBooleanExtra(EXTRA_WIRELESS_ADB_ENABLED, false)
            lifecycleScope.launch(Dispatchers.IO) {
                adbWifiSupervisor.setWirelessAdb(enabled = enabled, rediscover = true, ttlSeconds = 0)
            }
            return START_STICKY
        }

        stopJob?.cancel()
        stopJob = null
        stopping.set(false)
        prefs.serviceDesiredRunning = true
        acquirePersistentWakeLock()
        callStateMonitor.refreshSubscriptions()

        if (action == ACTION_RECONNECT) {
            GatewayEventBus.log("Reconnecting GatewayService with updated settings")
        }
        restartConnectionLoop()
        return START_STICKY
    }

    override fun onBind(intent: Intent): IBinder? {
        super.onBind(intent)
        return null
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        handleForegroundTimeout("onTimeout(startId=$startId, fgsType=$fgsType)")
    }

    @Deprecated("Deprecated in API 35")
    override fun onTimeout(startId: Int) {
        handleForegroundTimeout("onTimeout(startId=$startId)")
    }

    private fun handleForegroundTimeout(detail: String) {
        GatewayEventBus.log("FGS $detail reached; stopping GatewayService cleanly")
        stopping.set(true)
        stopJob?.cancel()
        connectLoopJob?.cancel()
        adbWifiSupervisor.stop()
        cancelActiveSession(reason = "foreground service timeout")
        releaseWifiLock()
        releasePersistentWakeLock()
        GatewayEventBus.setState(GatewayConnectionState.STOPPED, "Stopped on FGS timeout")
        GatewayEventBus.resetHeartbeatMetrics()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    override fun onDestroy() {
        stopping.set(true)
        stopJob?.cancel()
        connectLoopJob?.cancel()
        smsCollectorJob?.cancel()
        statusDebounceJob?.cancel()
        adbWifiSupervisor.stop()
        callStateMonitor.stop()
        unregisterSignalWatchers()
        cancelActiveSession(reason = "service destroyed")
        releaseWifiLock()
        releasePersistentWakeLock()
        httpClient.dispatcher.executorService.shutdown()
        GatewayEventBus.setState(GatewayConnectionState.STOPPED, "Service stopped")
        GatewayEventBus.resetHeartbeatMetrics()
        super.onDestroy()
    }

    private fun initiateGracefulStop(reason: String) {
        stopping.set(true)
        prefs.serviceDesiredRunning = false
        connectLoopJob?.cancel()
        connectLoopJob = null

        stopJob?.cancel()
        stopJob = lifecycleScope.launch(Dispatchers.IO) {
            gracefulCloseCurrentSession()
            releaseWifiLock()
            releasePersistentWakeLock()
            if (stopping.get()) {
                GatewayEventBus.setState(GatewayConnectionState.STOPPED, reason)
                GatewayEventBus.resetHeartbeatMetrics()
                GatewayEventBus.log("Gateway service stopped")
                launch(Dispatchers.Main) {
                    if (stopping.get()) {
                        stopForeground(STOP_FOREGROUND_REMOVE)
                        stopSelf()
                    }
                }
            }
        }
    }

    private fun startAsForeground(contentText: String) {
        val notification = buildNotification(contentText)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
            startForeground(
                NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE
            )
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
    }

    private fun updateNotification(contentText: String) {
        val nm = getSystemService(NotificationManager::class.java)
        nm?.notify(NOTIFICATION_ID, buildNotification(contentText))
    }

    private fun buildNotification(contentText: String): Notification {
        val tapIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val pi = PendingIntent.getActivity(
            this,
            0,
            tapIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        return NotificationCompat.Builder(this, AgentApp.CHANNEL_GATEWAY)
            .setSmallIcon(R.drawable.ic_stat_sim)
            .setContentTitle(getString(R.string.app_name))
            .setContentText(contentText)
            .setContentIntent(pi)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .build()
    }

    private fun acquirePersistentWakeLock() {
        synchronized(wakeWifiLockGuard) {
            val pm = getSystemService(PowerManager::class.java) ?: return
            val wl = persistentWakeLock ?: pm.newWakeLock(
                PowerManager.PARTIAL_WAKE_LOCK,
                "asgw:connection"
            ).apply {
                setReferenceCounted(false)
                persistentWakeLock = this
            }
            if (!wl.isHeld) {
                try {
                    wl.acquire()
                } catch (e: Exception) {
                    GatewayEventBus.log("Failed to acquire persistent WakeLock: ${e.message}")
                }
            }
            GatewayEventBus.setWakeLockHeld(wl.isHeld)
        }
    }

    private fun releasePersistentWakeLock() {
        synchronized(wakeWifiLockGuard) {
            try {
                if (persistentWakeLock?.isHeld == true) {
                    persistentWakeLock?.release()
                }
            } catch (_: Exception) {
            } finally {
                GatewayEventBus.setWakeLockHeld(false)
            }
        }
    }

    @Suppress("DEPRECATION")
    private fun acquireWifiLock() {
        synchronized(wakeWifiLockGuard) {
            val wm = applicationContext.getSystemService(WifiManager::class.java) ?: return
            val mode = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                WifiManager.WIFI_MODE_FULL_LOW_LATENCY
            } else {
                WifiManager.WIFI_MODE_FULL_HIGH_PERF
            }
            val wl = wifiLock ?: wm.createWifiLock(mode, "asgw:wifi").apply {
                setReferenceCounted(false)
                wifiLock = this
            }
            if (!wl.isHeld) {
                try {
                    wl.acquire()
                } catch (e: Exception) {
                    GatewayEventBus.log("Failed to acquire WifiLock: ${e.message}")
                }
            }
        }
    }

    private fun releaseWifiLock() {
        synchronized(wakeWifiLockGuard) {
            try {
                if (wifiLock?.isHeld == true) {
                    wifiLock?.release()
                }
            } catch (_: Exception) {
            }
        }
    }

    private fun restartConnectionLoop() {
        connectLoopJob?.cancel()
        cancelActiveSession(reason = "restarting connection loop")
        connectLoopJob = lifecycleScope.launch(Dispatchers.IO) {
            var attempt = 0
            while (isActive && !stopping.get()) {
                val rawUrl = prefs.wsUrl
                val rawToken = prefs.agentToken
                val target = try {
                    WebSocketUrlBuilder.build(rawUrl, rawToken)
                } catch (e: Exception) {
                    GatewayEventBus.setState(
                        GatewayConnectionState.RECONNECTING,
                        "Invalid WebSocket URL: ${e.message}"
                    )
                    GatewayEventBus.log("Invalid WS URL '$rawUrl': ${e.message}")
                    delay(BACKOFF_MS.last())
                    continue
                }

                GatewayEventBus.setState(
                    if (attempt == 0) GatewayConnectionState.CONNECTING else GatewayConnectionState.RECONNECTING,
                    "Connecting to ${target.redactedUrl}"
                )
                updateNotification("Connecting: ${target.redactedUrl}")
                GatewayEventBus.log("Connecting WS -> ${target.redactedUrl}")

                val result = connectAndWaitUntilClosed(target)
                if (stopping.get() || !isActive) break

                if (result.wasAuthFailure) {
                    GatewayEventBus.setState(
                        GatewayConnectionState.AUTH_FAILED,
                        "Authentication rejected (4401): check Agent Token"
                    )
                    updateNotification("Auth rejected (4401): check token")
                    GatewayEventBus.log("WS rejected (4401 invalid token), retrying in 10s")
                    attempt = BACKOFF_MS.lastIndex
                } else {
                    if (result.didOpen) {
                        attempt = 0
                    }
                    val waitMs = BACKOFF_MS[attempt.coerceAtMost(BACKOFF_MS.lastIndex)]
                    GatewayEventBus.setState(
                        GatewayConnectionState.RECONNECTING,
                        "Disconnected (${result.reason}); retrying in ${waitMs / 1000}s"
                    )
                    updateNotification("Reconnecting in ${waitMs / 1000}s...")
                    GatewayEventBus.log("WS disconnected (${result.reason}), backoff ${waitMs}ms")
                    attempt = (attempt + 1).coerceAtMost(BACKOFF_MS.lastIndex)
                    delay(waitMs)
                    continue
                }
                delay(BACKOFF_MS.last())
            }
        }
    }

    private suspend fun connectAndWaitUntilClosed(target: WebSocketUrlBuilder.ConnectTarget): SessionResult {
        val parentJob = kotlin.coroutines.coroutineContext[Job]
        val session = ConnectionSession(
            generation = sessionGeneration.incrementAndGet(),
            target = target,
            sessionScope = CoroutineScope(SupervisorJob(parentJob) + Dispatchers.IO)
        )

        val previous = synchronized(wsLock) {
            val prev = currentSession
            currentSession = session
            prev
        }
        if (previous != null) {
            previous.cancelJobs()
            previous.webSocket?.cancel()
            previous.completeIfNeeded(SessionResult(previous.opened.get(), false, "superseded"))
        }

        val reqBuilder = Request.Builder().url(target.url)
        target.bearerToken?.let { token ->
            reqBuilder.header("Authorization", "Bearer $token")
        }

        val listener = object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
                if (currentSession !== session || stopping.get()) {
                    webSocket.cancel()
                    return
                }
                session.openTimeoutJob?.cancel()
                session.opened.set(true)
                val nowElapsed = SystemClock.elapsedRealtime()
                session.lastInboundElapsed.set(nowElapsed)
                GatewayEventBus.recordOpen(nowElapsed)
                acquireWifiLock()

                GatewayEventBus.setState(
                    GatewayConnectionState.CONNECTED,
                    "Connected to ${target.redactedUrl}"
                )
                updateNotification("Connected to gateway")
                GatewayEventBus.log("WS connected (gen=${session.generation}); sending hello")

                session.sessionScope.launch {
                    if (currentSession !== session || stopping.get()) return@launch
                    val wasOmapiConnected = euiccManager.isServiceConnected()
                    val hello = statusHelper.collectHelloInfo()
                    val helloOk = sendFrame(session, ProtocolCodec.encodeHello(hello))
                    if (!helloOk) {
                        GatewayEventBus.log("Failed to send hello (gen=${session.generation}); cancelling socket")
                        forceFailSession(session, didOpen = true, reason = "hello send failed")
                        return@launch
                    }
                    flushPendingSms(session)
                    pushStatusNow(session)
                    startPerConnectionLoops(session)

                    // Warm up OMAPI asynchronously so initial hello never blocks on OMAPI bind
                    if (!wasOmapiConnected) {
                        launch {
                            val ready = euiccManager.ensureOmapiReadyForStatus()
                            if (ready && currentSession === session && !stopping.get()) {
                                pushStatusNow(session)
                            }
                        }
                    }
                }
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                if (currentSession !== session || stopping.get()) return
                val nowElapsed = SystemClock.elapsedRealtime()
                session.lastInboundElapsed.set(nowElapsed)
                GatewayEventBus.recordInbound(nowElapsed)
                handleIncomingText(session, text, nowElapsed)
            }

            override fun onClosing(webSocket: WebSocket, code: Int, reason: String) {
                if (currentSession !== session) return
                try {
                    webSocket.close(code, reason)
                } catch (_: Exception) {
                }
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                session.openTimeoutJob?.cancel()
                if (currentSession === session) {
                    cleanupSession(session)
                }
                session.completeIfNeeded(
                    SessionResult(
                        didOpen = session.opened.get(),
                        wasAuthFailure = code == 4401,
                        reason = "closed code=$code ${reason.ifBlank { "" }}".trim()
                    )
                )
            }

            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
                session.openTimeoutJob?.cancel()
                if (currentSession === session) {
                    cleanupSession(session)
                }
                val code = response?.code
                val msg = t.message ?: t.javaClass.simpleName
                session.completeIfNeeded(
                    SessionResult(
                        didOpen = session.opened.get(),
                        wasAuthFailure = code == 401 || code == 403,
                        reason = if (code != null) "HTTP $code: $msg" else msg
                    )
                )
            }
        }

        val ws = httpClient.newWebSocket(reqBuilder.build(), listener)
        session.webSocket = ws

        session.openTimeoutJob = session.sessionScope.launch {
            delay(OPEN_TIMEOUT_MS)
            if (!session.opened.get() && currentSession === session && !stopping.get()) {
                GatewayEventBus.log("WS open timed out after ${OPEN_TIMEOUT_MS}ms (gen=${session.generation}); cancelling")
                forceFailSession(session, didOpen = false, reason = "open timeout (15s)")
            }
        }

        return try {
            session.closedSignal.await()
        } finally {
            if (currentSession === session) {
                cleanupSession(session)
            } else {
                session.cancelJobs()
            }
        }
    }

    private fun startPerConnectionLoops(session: ConnectionSession) {
        session.heartbeatJob?.cancel()
        session.statusLoopJob?.cancel()

        session.heartbeatJob = session.sessionScope.launch {
            var lastPingElapsed = SystemClock.elapsedRealtime()
            while (isActive && !stopping.get() && currentSession === session) {
                delay(HEARTBEAT_WATCHDOG_TICK_MS)
                if (currentSession !== session || stopping.get()) break

                val nowElapsed = SystemClock.elapsedRealtime()
                val silentMs = nowElapsed - session.lastInboundElapsed.get()
                if (silentMs > STALE_SOCKET_TIMEOUT_MS) {
                    GatewayEventBus.log(
                        "WS heartbeat timed out (${silentMs}ms silent, gen=${session.generation}); cancelling socket"
                    )
                    GatewayEventBus.setState(
                        GatewayConnectionState.RECONNECTING,
                        "Heartbeat timed out; reconnecting"
                    )
                    updateNotification("Heartbeat timed out; reconnecting...")
                    forceFailSession(
                        session = session,
                        didOpen = true,
                        reason = "heartbeat timeout (${silentMs}ms silent)"
                    )
                    break
                }

                if (nowElapsed - lastPingElapsed >= HEARTBEAT_INTERVAL_MS) {
                    lastPingElapsed = nowElapsed
                    sendFrame(session, ProtocolCodec.encodePing())
                }
            }
        }

        session.statusLoopJob = session.sessionScope.launch {
            while (isActive && !stopping.get() && currentSession === session) {
                delay(STATUS_INTERVAL_MS)
                if (currentSession !== session || stopping.get()) break
                pushStatusNow(session)
            }
        }
    }

    private fun forceFailSession(session: ConnectionSession, didOpen: Boolean, reason: String) {
        cleanupSession(session)
        try {
            session.webSocket?.cancel()
        } catch (_: Exception) {
        }
        session.completeIfNeeded(
            SessionResult(
                didOpen = didOpen,
                wasAuthFailure = false,
                reason = reason
            )
        )
    }

    private fun cleanupSession(session: ConnectionSession) {
        synchronized(wsLock) {
            if (currentSession === session) {
                currentSession = null
            }
        }
        session.cancelJobs()
        releaseWifiLock()
    }

    private fun cancelActiveSession(reason: String) {
        val prev = synchronized(wsLock) {
            val cur = currentSession
            currentSession = null
            cur
        } ?: return
        prev.cancelJobs()
        try {
            prev.webSocket?.cancel()
        } catch (_: Exception) {
        }
        releaseWifiLock()
        prev.completeIfNeeded(SessionResult(prev.opened.get(), false, reason))
    }

    private suspend fun gracefulCloseCurrentSession() {
        val prev = synchronized(wsLock) {
            val cur = currentSession
            currentSession = null
            cur
        } ?: return

        prev.openTimeoutJob?.cancel()
        prev.heartbeatJob?.cancel()
        prev.statusLoopJob?.cancel()

        val ws = prev.webSocket
        if (ws != null) {
            val closedGracefully = try {
                ws.close(1000, "agent stopping")
            } catch (_: Exception) {
                false
            }
            if (closedGracefully) {
                withTimeoutOrNull(GRACEFUL_CLOSE_TIMEOUT_MS) {
                    prev.closedSignal.await()
                }
            }
            if (!prev.closedSignal.isCompleted) {
                try {
                    ws.cancel()
                } catch (_: Exception) {
                }
            }
        }
        prev.cancelJobs()
        prev.completeIfNeeded(SessionResult(prev.opened.get(), false, "stopped by user"))
    }

    private fun sendFrame(session: ConnectionSession, json: String): Boolean {
        if (currentSession !== session || stopping.get()) return false
        val ws = session.webSocket ?: return false
        val ok = try {
            ws.send(json)
        } catch (_: Exception) {
            false
        }
        if (!ok) {
            GatewayEventBus.log("WS send() failed/dropped frame (gen=${session.generation})")
        }
        return ok
    }

    private fun startIncomingSmsForwarder() {
        smsCollectorJob?.cancel()
        smsCollectorJob = lifecycleScope.launch(Dispatchers.IO) {
            GatewayEventBus.incomingSms.collect {
                currentSession?.let { session ->
                    flushPendingSms(session)
                }
            }
        }
    }

    private suspend fun flushPendingSms(session: ConnectionSession) {
        smsFlushMutex.withLock {
            while (currentSession === session && session.webSocket != null && !stopping.get()) {
                val nextSms = smsOutbox.peekFirst() ?: break
                val sent = sendFrame(session, ProtocolCodec.encodeSmsReceived(nextSms))
                if (sent) {
                    smsOutbox.removeFirstIfMatches(nextSms)
                } else {
                    GatewayEventBus.log("SMS outbox flush paused (${smsOutbox.size()} pending)")
                    break
                }
            }
        }
    }

    private fun pushStatusNow(session: ConnectionSession) {
        if (currentSession !== session || stopping.get()) return
        val snapshot = statusHelper.collectStatusSnapshot(adbWifiSupervisor.snapshot())
        sendFrame(session, ProtocolCodec.encodeStatus(snapshot))
    }

    private fun pushAdbWifiStatus(state: AdbWifiState) {
        val session = currentSession ?: return
        if (!session.opened.get() || stopping.get()) return
        session.sessionScope.launch {
            if (currentSession !== session || !session.opened.get() || stopping.get()) return@launch
            val snapshot = statusHelper.collectStatusSnapshot(state)
            sendFrame(session, ProtocolCodec.encodeStatus(snapshot))
        }
    }

    private fun pushCallState(event: CallStateEvent) {
        val session = currentSession ?: return
        if (!session.opened.get() || stopping.get()) return
        sendFrame(session, ProtocolCodec.encodeCallState(event))
    }

    private fun scheduleDebouncedStatusPush() {
        statusDebounceJob?.cancel()
        statusDebounceJob = lifecycleScope.launch(Dispatchers.IO) {
            delay(1_200L)
            currentSession?.let { session ->
                if (session.opened.get()) {
                    pushStatusNow(session)
                }
            }
        }
    }

    private fun handleIncomingText(session: ConnectionSession, raw: String, nowElapsed: Long) {
        if (currentSession !== session) return
        val incoming = try {
            ProtocolCodec.parseIncomingMessage(raw)
        } catch (e: GatewayCommandException) {
            GatewayEventBus.log("Ignored malformed frame: ${e.message}")
            return
        }

        when (incoming) {
            is IncomingMessage.Pong -> {
                GatewayEventBus.recordPong(nowElapsed, System.currentTimeMillis())
            }
            is IncomingMessage.Ping -> {
                sendFrame(session, ProtocolCodec.encodePong())
            }
            is IncomingMessage.Unknown -> {
                GatewayEventBus.log("Unknown message type '${incoming.type}'")
                incoming.id?.let { id ->
                    sendFrame(
                        session,
                        ProtocolCodec.encodeErrorResponse(
                            id,
                            "Unsupported command '${incoming.type}'",
                            "UNKNOWN_COMMAND"
                        )
                    )
                }
            }
            is IncomingMessage.Command -> {
                GatewayEventBus.log("CMD <- ${incoming.type} (id=${incoming.id.take(8)})")
                session.sessionScope.launch {
                    executeCommand(session, incoming)
                }
            }
        }
    }

    private suspend fun executeCommand(session: ConnectionSession, cmd: IncomingMessage.Command) {
        try {
            val parsed = ProtocolCodec.parseCommandPayload(cmd.type, cmd.payload)
            val data = withOperationWakeLock("asgw:${cmd.type}") {
                when (parsed) {
                    is CommandPayload.GetStatus -> {
                        euiccManager.ensureOmapiReadyForStatus()
                        ProtocolCodec.encodeStatusData(
                            statusHelper.collectStatusSnapshot(adbWifiSupervisor.snapshotCheckingExpiry())
                        )
                    }
                    is CommandPayload.ListProfiles -> {
                        val res = euiccManager.listProfiles(parsed.slotIndex)
                        ProtocolCodec.encodeListProfilesData(res)
                    }
                    is CommandPayload.EnableProfile -> {
                        val res = euiccManager.enableProfile(
                            slotIndex = parsed.slotIndex,
                            seIndex = parsed.seIndex,
                            iccid = parsed.iccid,
                            statusHelper = statusHelper
                        ) { msg -> GatewayEventBus.log(msg) }
                        ProtocolCodec.encodeEnableProfileData(res)
                    }
                    is CommandPayload.SetNickname -> {
                        euiccManager.setNickname(
                            slotIndex = parsed.slotIndex,
                            seIndex = parsed.seIndex,
                            iccid = parsed.iccid,
                            nickname = parsed.nickname
                        )
                        ProtocolCodec.encodeSetNicknameData(true)
                    }
                    is CommandPayload.DownloadProfile -> {
                        val iccid = euiccManager.downloadProfile(
                            slotIndex = parsed.slotIndex,
                            seIndex = parsed.seIndex,
                            activationCode = parsed.activationCode,
                            confirmationCode = parsed.confirmationCode
                        ) { msg -> GatewayEventBus.log(msg) }
                        ProtocolCodec.encodeDownloadProfileData(iccid = iccid, downloaded = true)
                    }
                    is CommandPayload.SyncSms -> {
                        val res = smsHelper.syncSms(
                            limit = parsed.limit,
                            sinceTs = parsed.sinceTs,
                            beforeTs = parsed.beforeTs,
                            beforeId = parsed.beforeId
                        )
                        ProtocolCodec.encodeSyncSmsData(res)
                    }
                    is CommandPayload.SendSms -> {
                        val res = smsHelper.sendSms(parsed.slotIndex, parsed.to, parsed.body)
                        ProtocolCodec.encodeSendSmsData(res)
                    }
                    is CommandPayload.MicroDataPing -> {
                        val res = microDataHelper.ping(
                            slotIndex = parsed.slotIndex,
                            url = parsed.url,
                            timeoutMs = parsed.timeoutMs
                        )
                        ProtocolCodec.encodeMicroDataPingData(res)
                    }
                    is CommandPayload.DialHangup -> {
                        val res = callHelper.dialAndHangup(
                            slotIndex = parsed.slotIndex,
                            to = parsed.to,
                            ringSecs = parsed.ringSecs
                        )
                        ProtocolCodec.encodeDialHangupData(res)
                    }
                    is CommandPayload.CallDial -> {
                        val res = callHelper.dial(
                            slotIndex = parsed.slotIndex,
                            to = parsed.to
                        )
                        ProtocolCodec.encodeCallDialData(res)
                    }
                    is CommandPayload.CallAnswer -> {
                        val answered = callHelper.answer()
                        ProtocolCodec.encodeCallAnswerData(answered)
                    }
                    is CommandPayload.CallHangup -> {
                        val hungUp = callHelper.hangup()
                        ProtocolCodec.encodeCallHangupData(hungUp)
                    }
                    is CommandPayload.GetCallState -> {
                        val state = callHelper.getCurrentCallState()
                        ProtocolCodec.encodeCallStateData(state)
                    }
                    is CommandPayload.GetAdbWifi -> {
                        ProtocolCodec.encodeAdbWifiData(adbWifiSupervisor.snapshotCheckingExpiry())
                    }
                    is CommandPayload.SetWirelessAdb -> {
                        val state = adbWifiSupervisor.setWirelessAdb(
                            enabled = parsed.enabled,
                            rediscover = parsed.rediscover,
                            ttlSeconds = parsed.ttlSeconds
                        )
                        ProtocolCodec.encodeAdbWifiData(state)
                    }
                }
            }
            GatewayEventBus.log("CMD -> ${cmd.type} OK")
            sendFrame(session, ProtocolCodec.encodeSuccessResponse(cmd.id, data))
        } catch (e: GatewayCommandException) {
            GatewayEventBus.log("CMD -> ${cmd.type} ERR [${e.code}]: ${e.message}")
            sendFrame(session, ProtocolCodec.encodeErrorResponse(cmd.id, e.message, e.code))
        } catch (e: Throwable) {
            val msg = "${e.javaClass.simpleName}: ${e.message ?: "unexpected error"}"
            GatewayEventBus.log("CMD -> ${cmd.type} EXCEPTION: $msg")
            sendFrame(session, ProtocolCodec.encodeErrorResponse(cmd.id, msg, "AGENT_ERROR"))
        }
    }

    private suspend inline fun <T> withOperationWakeLock(
        tag: String,
        timeoutMs: Long = 120_000L,
        crossinline block: suspend () -> T
    ): T {
        val pm = getSystemService(PowerManager::class.java)
        val wl = pm?.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, tag)?.apply {
            setReferenceCounted(false)
            acquire(timeoutMs)
        }
        return try {
            block()
        } finally {
            try {
                if (wl?.isHeld == true) wl.release()
            } catch (_: Exception) {
            }
        }
    }

    @SuppressLint("MissingPermission")
    private fun registerSignalWatchers() {
        val cm = getSystemService(ConnectivityManager::class.java)
        if (cm != null) {
            val cb = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) = scheduleDebouncedStatusPush()
                override fun onLost(network: Network) = scheduleDebouncedStatusPush()
                override fun onCapabilitiesChanged(network: Network, nc: NetworkCapabilities) =
                    scheduleDebouncedStatusPush()
            }
            networkCallback = cb
            try {
                cm.registerNetworkCallback(NetworkRequest.Builder().build(), cb)
            } catch (_: Exception) {
            }
        }

        val receiver = object : BroadcastReceiver() {
            override fun onReceive(context: Context?, intent: Intent?) {
                scheduleDebouncedStatusPush()
            }
        }
        simReceiver = receiver
        val filter = IntentFilter().apply {
            addAction("android.intent.action.SIM_STATE_CHANGED")
            addAction("android.telephony.action.SIM_CARD_STATE_CHANGED")
            addAction("android.telephony.action.SIM_APPLICATION_STATE_CHANGED")
        }
        ContextCompat.registerReceiver(this, receiver, filter, ContextCompat.RECEIVER_EXPORTED)

        val sm = getSystemService(SubscriptionManager::class.java)
        if (sm != null && ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.READ_PHONE_STATE
            ) == PackageManager.PERMISSION_GRANTED
        ) {
            val listener = object : SubscriptionManager.OnSubscriptionsChangedListener() {
                override fun onSubscriptionsChanged() {
                    callStateMonitor.refreshSubscriptions()
                    scheduleDebouncedStatusPush()
                }
            }
            subsListener = listener
            try {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    sm.addOnSubscriptionsChangedListener(mainExecutor, listener)
                } else {
                    @Suppress("DEPRECATION")
                    sm.addOnSubscriptionsChangedListener(listener)
                }
            } catch (_: Exception) {
            }
        }

        val tm = getSystemService(TelephonyManager::class.java)
        if (tm != null && ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.READ_PHONE_STATE
            ) == PackageManager.PERMISSION_GRANTED
        ) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
                val tcb = object : TelephonyCallback(),
                    TelephonyCallback.ServiceStateListener,
                    TelephonyCallback.DisplayInfoListener {
                    override fun onServiceStateChanged(serviceState: ServiceState) =
                        scheduleDebouncedStatusPush()

                    override fun onDisplayInfoChanged(info: android.telephony.TelephonyDisplayInfo) =
                        scheduleDebouncedStatusPush()
                }
                try {
                    tm.registerTelephonyCallback(mainExecutor, tcb)
                    telephonyCallbacks.add(tcb)
                } catch (_: Exception) {
                }
            } else {
                @Suppress("DEPRECATION")
                val psl = object : PhoneStateListener() {
                    @Deprecated("Deprecated in Java")
                    override fun onServiceStateChanged(serviceState: ServiceState?) {
                        scheduleDebouncedStatusPush()
                    }
                }
                try {
                    @Suppress("DEPRECATION")
                    tm.listen(psl, PhoneStateListener.LISTEN_SERVICE_STATE)
                    telephonyCallbacks.add(psl)
                } catch (_: Exception) {
                }
            }
        }
    }

    private fun unregisterSignalWatchers() {
        networkCallback?.let { cb ->
            runCatching { getSystemService(ConnectivityManager::class.java)?.unregisterNetworkCallback(cb) }
        }
        networkCallback = null

        simReceiver?.let { r ->
            runCatching { unregisterReceiver(r) }
        }
        simReceiver = null

        subsListener?.let { l ->
            runCatching { getSystemService(SubscriptionManager::class.java)?.removeOnSubscriptionsChangedListener(l) }
        }
        subsListener = null

        val tm = getSystemService(TelephonyManager::class.java)
        if (tm != null) {
            for (cb in telephonyCallbacks) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S && cb is TelephonyCallback) {
                    runCatching { tm.unregisterTelephonyCallback(cb) }
                } else if (cb is PhoneStateListener) {
                    @Suppress("DEPRECATION")
                    runCatching { tm.listen(cb, PhoneStateListener.LISTEN_NONE) }
                }
            }
        }
        telephonyCallbacks.clear()
    }

    companion object {
        const val ACTION_START = "com.eligw.simgateway.action.START"
        const val ACTION_STOP = "com.eligw.simgateway.action.STOP"
        const val ACTION_RECONNECT = "com.eligw.simgateway.action.RECONNECT"
        const val ACTION_REFRESH_WATCHERS = "com.eligw.simgateway.action.REFRESH_WATCHERS"
        const val ACTION_SET_WIRELESS_ADB = "com.eligw.simgateway.action.SET_WIRELESS_ADB"
        const val EXTRA_WIRELESS_ADB_ENABLED = "enabled"

        private const val NOTIFICATION_ID = 1001
        private const val PING_INTERVAL_SEC = 20L
        private const val OPEN_TIMEOUT_MS = 15_000L
        private const val HEARTBEAT_INTERVAL_MS = 20_000L
        private const val HEARTBEAT_WATCHDOG_TICK_MS = 5_000L
        private const val STALE_SOCKET_TIMEOUT_MS = 45_000L
        private const val GRACEFUL_CLOSE_TIMEOUT_MS = 2_000L
        private const val STATUS_INTERVAL_MS = 30_000L
        private val BACKOFF_MS = longArrayOf(1_000L, 2_000L, 5_000L, 10_000L)

        fun start(context: Context) {
            val intent = Intent(context, GatewayService::class.java).apply {
                action = ACTION_START
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun reconnect(context: Context) {
            val intent = Intent(context, GatewayService::class.java).apply {
                action = ACTION_RECONNECT
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stop(context: Context) {
            val intent = Intent(context, GatewayService::class.java).apply {
                action = ACTION_STOP
            }
            context.startService(intent)
        }

        fun refreshWatchersIfRunning(context: Context) {
            if (GatewayEventBus.connectionState.value == GatewayConnectionState.STOPPED) return
            val intent = Intent(context, GatewayService::class.java).apply {
                action = ACTION_REFRESH_WATCHERS
            }
            runCatching { context.startService(intent) }
        }

        fun setWirelessAdbFromUiIfRunning(context: Context, enabled: Boolean): Boolean {
            if (GatewayEventBus.connectionState.value == GatewayConnectionState.STOPPED) return false
            val intent = Intent(context, GatewayService::class.java).apply {
                action = ACTION_SET_WIRELESS_ADB
                putExtra(EXTRA_WIRELESS_ADB_ENABLED, enabled)
            }
            return runCatching { context.startService(intent) }.isSuccess
        }
    }
}
