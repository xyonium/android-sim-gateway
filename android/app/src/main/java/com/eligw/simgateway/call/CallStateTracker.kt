package com.eligw.simgateway.call

import com.eligw.simgateway.protocol.CallStateEvent

class CallStateTracker {

    enum class RawCallState {
        IDLE,
        RINGING,
        OFFHOOK
    }

    private data class OutboundHint(
        val number: String,
        val slotIndex: Int,
        val subId: Int,
        val recordedAtMs: Long
    )

    private val lock = Any()

    private var state: String = STATE_IDLE
    private var number: String = ""
    private var slotIndex: Int? = null
    private var subId: Int? = null
    private var direction: String = DIRECTION_UNKNOWN
    private var startedAt: Long? = null
    private var pendingOutbound: OutboundHint? = null

    fun recordOutboundDial(
        number: String,
        slotIndex: Int,
        subId: Int,
        startedAt: Long = System.currentTimeMillis()
    ) {
        synchronized(lock) {
            pendingOutbound = OutboundHint(
                number = number.trim(),
                slotIndex = slotIndex,
                subId = subId,
                recordedAtMs = startedAt
            )
        }
    }

    fun clearOutboundDial() {
        synchronized(lock) {
            pendingOutbound = null
        }
    }

    fun currentState(): CallStateEvent = synchronized(lock) {
        snapshotLocked()
    }

    fun onCallState(
        rawState: RawCallState,
        number: String? = null,
        slotIndex: Int? = null,
        subId: Int? = null,
        nowMs: Long = System.currentTimeMillis()
    ): CallStateEvent? {
        val incomingNumber = number?.trim().orEmpty()
        synchronized(lock) {
            return when (rawState) {
                RawCallState.RINGING -> handleRingingLocked(incomingNumber, slotIndex, subId, nowMs)
                RawCallState.OFFHOOK -> handleOffhookLocked(incomingNumber, slotIndex, subId, nowMs)
                RawCallState.IDLE -> handleIdleLocked(incomingNumber, slotIndex, subId)
            }
        }
    }

    private fun handleRingingLocked(
        incomingNumber: String,
        incomingSlotIndex: Int?,
        incomingSubId: Int?,
        nowMs: Long
    ): CallStateEvent? {
        if (state == STATE_RINGING) {
            val nextNumber = if (number.isEmpty() && incomingNumber.isNotEmpty()) incomingNumber else number
            val nextSlot = slotIndex ?: incomingSlotIndex
            val nextSub = subId ?: incomingSubId
            if (nextNumber == number && nextSlot == slotIndex && nextSub == subId) {
                return null
            }
            number = nextNumber
            slotIndex = nextSlot
            subId = nextSub
            return snapshotLocked()
        }

        pendingOutbound = null
        state = STATE_RINGING
        direction = DIRECTION_IN
        number = incomingNumber
        slotIndex = incomingSlotIndex
        subId = incomingSubId
        startedAt = nowMs
        return snapshotLocked()
    }

    private fun handleOffhookLocked(
        incomingNumber: String,
        incomingSlotIndex: Int?,
        incomingSubId: Int?,
        nowMs: Long
    ): CallStateEvent? {
        if (state == STATE_OFFHOOK) {
            val nextNumber = if (number.isEmpty() && incomingNumber.isNotEmpty()) incomingNumber else number
            val nextSlot = slotIndex ?: incomingSlotIndex
            val nextSub = subId ?: incomingSubId
            if (nextNumber == number && nextSlot == slotIndex && nextSub == subId) {
                return null
            }
            number = nextNumber
            slotIndex = nextSlot
            subId = nextSub
            return snapshotLocked()
        }

        if (state == STATE_RINGING) {
            state = STATE_OFFHOOK
            direction = DIRECTION_IN
            if (number.isEmpty() && incomingNumber.isNotEmpty()) {
                number = incomingNumber
            }
            if (slotIndex == null) {
                slotIndex = incomingSlotIndex
            }
            if (subId == null) {
                subId = incomingSubId
            }
            if (startedAt == null) {
                startedAt = nowMs
            }
            return snapshotLocked()
        }

        // Transitioning from idle -> offhook
        val hint = pendingOutbound?.takeIf {
            val age = nowMs - it.recordedAtMs
            age in 0L..OUTBOUND_HINT_TTL_MS
        }
        pendingOutbound = null

        state = STATE_OFFHOOK
        direction = DIRECTION_OUT
        number = hint?.number?.takeIf { it.isNotEmpty() } ?: incomingNumber
        slotIndex = incomingSlotIndex ?: hint?.slotIndex
        subId = incomingSubId ?: hint?.subId
        if (startedAt == null) {
            startedAt = nowMs
        }
        return snapshotLocked()
    }

    private fun handleIdleLocked(
        incomingNumber: String,
        incomingSlotIndex: Int?,
        incomingSubId: Int?
    ): CallStateEvent? {
        if (state == STATE_IDLE) {
            return null
        }

        val event = CallStateEvent(
            state = STATE_IDLE,
            number = number.ifEmpty { incomingNumber },
            slotIndex = slotIndex ?: incomingSlotIndex,
            subId = subId ?: incomingSubId,
            direction = direction,
            startedAt = startedAt
        )

        state = STATE_IDLE
        number = ""
        slotIndex = null
        subId = null
        direction = DIRECTION_UNKNOWN
        startedAt = null
        pendingOutbound = null

        return event
    }

    private fun snapshotLocked(): CallStateEvent = CallStateEvent(
        state = state,
        number = number,
        slotIndex = slotIndex,
        subId = subId,
        direction = direction,
        startedAt = startedAt
    )

    companion object {
        const val STATE_IDLE = "idle"
        const val STATE_RINGING = "ringing"
        const val STATE_OFFHOOK = "offhook"

        const val DIRECTION_IN = "in"
        const val DIRECTION_OUT = "out"
        const val DIRECTION_UNKNOWN = "unknown"

        const val OUTBOUND_HINT_TTL_MS = 30_000L
    }
}
