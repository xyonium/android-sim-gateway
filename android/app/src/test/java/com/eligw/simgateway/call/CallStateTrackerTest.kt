package com.eligw.simgateway.call

import com.eligw.simgateway.call.CallStateTracker.RawCallState
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class CallStateTrackerTest {

    @Test
    fun `initial state is idle and initial IDLE notification is deduplicated`() {
        val tracker = CallStateTracker()
        val initial = tracker.currentState()
        assertEquals("idle", initial.state)
        assertEquals("", initial.number)
        assertNull(initial.slotIndex)
        assertNull(initial.subId)
        assertEquals("unknown", initial.direction)
        assertNull(initial.startedAt)

        assertNull(tracker.onCallState(RawCallState.IDLE, slotIndex = 0, subId = 2, nowMs = 1000L))
    }

    @Test
    fun `incoming call idle to ringing to offhook to idle preserves fields and resets on idle`() {
        val tracker = CallStateTracker()

        val ringing = tracker.onCallState(
            RawCallState.RINGING,
            number = "+15551234567",
            slotIndex = 0,
            subId = 2,
            nowMs = 10_000L
        )
        assertNotNull(ringing)
        assertEquals("ringing", ringing!!.state)
        assertEquals("+15551234567", ringing.number)
        assertEquals(0, ringing.slotIndex)
        assertEquals(2, ringing.subId)
        assertEquals("in", ringing.direction)
        assertEquals(10_000L, ringing.startedAt)

        // Repeated ringing notifications without new info are deduplicated
        assertNull(tracker.onCallState(RawCallState.RINGING, number = "+15551234567", slotIndex = 0, subId = 2, nowMs = 10_100L))
        assertNull(tracker.onCallState(RawCallState.RINGING, number = "", slotIndex = null, subId = null, nowMs = 10_200L))

        val offhook = tracker.onCallState(
            RawCallState.OFFHOOK,
            number = "",
            slotIndex = 0,
            subId = 2,
            nowMs = 15_000L
        )
        assertNotNull(offhook)
        assertEquals("offhook", offhook!!.state)
        assertEquals("+15551234567", offhook.number)
        assertEquals(0, offhook.slotIndex)
        assertEquals(2, offhook.subId)
        assertEquals("in", offhook.direction)
        assertEquals(10_000L, offhook.startedAt)

        // Duplicate offhook is deduplicated
        assertNull(tracker.onCallState(RawCallState.OFFHOOK, number = "+15551234567", slotIndex = null, subId = null, nowMs = 15_500L))

        val idle = tracker.onCallState(
            RawCallState.IDLE,
            number = "",
            slotIndex = 0,
            subId = 2,
            nowMs = 25_000L
        )
        assertNotNull(idle)
        assertEquals("idle", idle!!.state)
        assertEquals("+15551234567", idle.number)
        assertEquals(0, idle.slotIndex)
        assertEquals(2, idle.subId)
        assertEquals("in", idle.direction)
        assertEquals(10_000L, idle.startedAt)

        // Duplicate idle is deduplicated
        assertNull(tracker.onCallState(RawCallState.IDLE, number = "", slotIndex = null, subId = null, nowMs = 25_100L))

        // Tracked active call is reset
        val afterReset = tracker.currentState()
        assertEquals("idle", afterReset.state)
        assertEquals("", afterReset.number)
        assertNull(afterReset.slotIndex)
        assertNull(afterReset.subId)
        assertEquals("unknown", afterReset.direction)
        assertNull(afterReset.startedAt)
    }

    @Test
    fun `outbound call via call_dial populates number slot subId and direction on offhook`() {
        val tracker = CallStateTracker()
        tracker.recordOutboundDial(
            number = " +447700900123 ",
            slotIndex = 1,
            subId = 5,
            startedAt = 50_000L
        )

        // TelephonyCallback fires OFFHOOK without number
        val offhook = tracker.onCallState(
            RawCallState.OFFHOOK,
            number = null,
            slotIndex = 1,
            subId = 5,
            nowMs = 50_200L
        )
        assertNotNull(offhook)
        assertEquals("offhook", offhook!!.state)
        assertEquals("+447700900123", offhook.number)
        assertEquals(1, offhook.slotIndex)
        assertEquals(5, offhook.subId)
        assertEquals("out", offhook.direction)
        assertEquals(50_200L, offhook.startedAt)

        // Broadcast arrives with same number -> deduplicated
        assertNull(
            tracker.onCallState(
                RawCallState.OFFHOOK,
                number = "+447700900123",
                slotIndex = null,
                subId = null,
                nowMs = 50_250L
            )
        )

        val idle = tracker.onCallState(RawCallState.IDLE, nowMs = 60_000L)
        assertNotNull(idle)
        assertEquals("idle", idle!!.state)
        assertEquals("+447700900123", idle.number)
        assertEquals(1, idle.slotIndex)
        assertEquals(5, idle.subId)
        assertEquals("out", idle.direction)
        assertEquals(50_200L, idle.startedAt)

        val reset = tracker.currentState()
        assertEquals("idle", reset.state)
        assertEquals("", reset.number)
        assertEquals("unknown", reset.direction)
        assertNull(reset.startedAt)
    }

    @Test
    fun `enriches caller number and slot when TelephonyCallback and broadcast arrive separately`() {
        val tracker = CallStateTracker()

        // 1) Per-sub TelephonyCallback arrives first (no number)
        val first = tracker.onCallState(
            RawCallState.RINGING,
            number = null,
            slotIndex = 0,
            subId = 2,
            nowMs = 1_000L
        )
        assertNotNull(first)
        assertEquals("", first!!.number)
        assertEquals(0, first.slotIndex)
        assertEquals(2, first.subId)

        // 2) Broadcast without READ_CALL_LOG or pre-number broadcast arrives -> still empty -> deduplicated
        assertNull(tracker.onCallState(RawCallState.RINGING, number = "", slotIndex = null, subId = null, nowMs = 1_010L))

        // 3) Broadcast with real number arrives -> enriches number while keeping slot/sub/startedAt
        val enriched = tracker.onCallState(
            RawCallState.RINGING,
            number = "+15559876543",
            slotIndex = null,
            subId = null,
            nowMs = 1_020L
        )
        assertNotNull(enriched)
        assertEquals("ringing", enriched!!.state)
        assertEquals("+15559876543", enriched.number)
        assertEquals(0, enriched.slotIndex)
        assertEquals(2, enriched.subId)
        assertEquals("in", enriched.direction)
        assertEquals(1_000L, enriched.startedAt)

        // 4) Reverse order: broadcast with number arrives first, then per-sub callback enriches slot/sub
        tracker.onCallState(RawCallState.IDLE, nowMs = 2_000L)
        val fromBroadcast = tracker.onCallState(
            RawCallState.RINGING,
            number = "+15550009999",
            slotIndex = null,
            subId = null,
            nowMs = 3_000L
        )
        assertNotNull(fromBroadcast)
        assertEquals("+15550009999", fromBroadcast!!.number)
        assertNull(fromBroadcast.slotIndex)

        val enrichedSub = tracker.onCallState(
            RawCallState.RINGING,
            number = null,
            slotIndex = 1,
            subId = 4,
            nowMs = 3_015L
        )
        assertNotNull(enrichedSub)
        assertEquals("+15550009999", enrichedSub!!.number)
        assertEquals(1, enrichedSub.slotIndex)
        assertEquals(4, enrichedSub.subId)
        assertEquals(3_000L, enrichedSub.startedAt)
    }

    @Test
    fun `expired outbound hint is ignored on subsequent manual dial`() {
        val tracker = CallStateTracker()
        tracker.recordOutboundDial(
            number = "+15551112222",
            slotIndex = 0,
            subId = 2,
            startedAt = 1_000L
        )

        val manualOffhook = tracker.onCallState(
            RawCallState.OFFHOOK,
            number = "+15553334444",
            slotIndex = 1,
            subId = 3,
            nowMs = 1_000L + CallStateTracker.OUTBOUND_HINT_TTL_MS + 1L
        )
        assertNotNull(manualOffhook)
        assertEquals("offhook", manualOffhook!!.state)
        assertEquals("+15553334444", manualOffhook.number)
        assertEquals(1, manualOffhook.slotIndex)
        assertEquals(3, manualOffhook.subId)
        assertEquals("out", manualOffhook.direction)
    }
}
