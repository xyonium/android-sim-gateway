package com.eligw.simgateway.service

import com.eligw.simgateway.protocol.AdbWifiState
import com.eligw.simgateway.protocol.SmsReceivedEvent
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

enum class GatewayConnectionState {
    STOPPED,
    CONNECTING,
    CONNECTED,
    RECONNECTING,
    AUTH_FAILED
}

object GatewayEventBus {
    private const val MAX_LOG_LINES = 250
    private val timeFormat = ThreadLocal.withInitial {
        SimpleDateFormat("HH:mm:ss", Locale.US)
    }

    private val _connectionState = MutableStateFlow(GatewayConnectionState.STOPPED)
    val connectionState: StateFlow<GatewayConnectionState> = _connectionState.asStateFlow()

    private val _connectionDetail = MutableStateFlow("Service stopped")
    val connectionDetail: StateFlow<String> = _connectionDetail.asStateFlow()

    private val _wakeLockHeld = MutableStateFlow(false)
    val wakeLockHeld: StateFlow<Boolean> = _wakeLockHeld.asStateFlow()

    private val _lastOpenElapsed = MutableStateFlow(0L)
    val lastOpenElapsed: StateFlow<Long> = _lastOpenElapsed.asStateFlow()

    private val _lastInboundElapsed = MutableStateFlow(0L)
    val lastInboundElapsed: StateFlow<Long> = _lastInboundElapsed.asStateFlow()

    private val _lastPongElapsed = MutableStateFlow(0L)
    val lastPongElapsed: StateFlow<Long> = _lastPongElapsed.asStateFlow()

    private val _lastPongWallMs = MutableStateFlow(0L)
    val lastPongWallMs: StateFlow<Long> = _lastPongWallMs.asStateFlow()

    private val _logs = MutableStateFlow<List<String>>(emptyList())
    val logs: StateFlow<List<String>> = _logs.asStateFlow()

    private val _adbWifiState = MutableStateFlow<AdbWifiState?>(null)
    val adbWifiState: StateFlow<AdbWifiState?> = _adbWifiState.asStateFlow()

    private val _incomingSms = MutableSharedFlow<SmsReceivedEvent>(extraBufferCapacity = 64)
    val incomingSms: SharedFlow<SmsReceivedEvent> = _incomingSms.asSharedFlow()

    private val logLock = Any()

    fun setState(state: GatewayConnectionState, detail: String) {
        _connectionState.value = state
        _connectionDetail.value = detail
    }

    fun setWakeLockHeld(held: Boolean) {
        _wakeLockHeld.value = held
    }

    fun setAdbWifiState(state: AdbWifiState) {
        _adbWifiState.value = state
    }

    fun recordOpen(elapsedMs: Long) {
        _lastOpenElapsed.value = elapsedMs
        _lastInboundElapsed.value = elapsedMs
    }

    fun recordInbound(elapsedMs: Long) {
        _lastInboundElapsed.value = elapsedMs
    }

    fun recordPong(elapsedMs: Long, wallMs: Long) {
        _lastInboundElapsed.value = elapsedMs
        _lastPongElapsed.value = elapsedMs
        _lastPongWallMs.value = wallMs
    }

    fun resetHeartbeatMetrics() {
        _lastOpenElapsed.value = 0L
        _lastInboundElapsed.value = 0L
        _lastPongElapsed.value = 0L
        _lastPongWallMs.value = 0L
    }

    fun log(message: String) {
        val ts = timeFormat.get()?.format(Date()) ?: ""
        val line = "[$ts] $message"
        synchronized(logLock) {
            val next = (_logs.value + line).takeLast(MAX_LOG_LINES)
            _logs.value = next
        }
    }

    fun clearLogs() {
        synchronized(logLock) {
            _logs.value = emptyList()
        }
    }

    fun emitIncomingSms(event: SmsReceivedEvent) {
        _incomingSms.tryEmit(event)
    }
}
