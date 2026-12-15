package com.eligw.simgateway.sms

import com.eligw.simgateway.protocol.SmsReceivedEvent
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File

class SmsOutboxTest {

    @get:Rule
    val tempFolder = TemporaryFolder()

    @Test
    fun `persists enqueued events across reload and removes only delivered items`() {
        val file = File(tempFolder.root, "sms_outbox.json")
        val outbox1 = SmsOutbox(file)

        val e1 = SmsReceivedEvent(0, 2, "+15550001", "Code 1111", 1000L, 10L)
        val e2 = SmsReceivedEvent(1, 3, "+15550002", "Code 2222", 2000L, 11L)
        val e3 = SmsReceivedEvent(null, null, "+15550003", "Code 3333", 3000L, null)

        outbox1.enqueue(e1)
        outbox1.enqueue(e2)
        outbox1.enqueue(e3)
        assertEquals(3, outbox1.size())

        // Simulate process restart
        val outbox2 = SmsOutbox(file)
        assertEquals(listOf(e1, e2, e3), outbox2.snapshot())

        // Simulate flushing e1 succeeds, e2 fails -> e2 & e3 remain persisted
        assertEquals(e1, outbox2.peekFirst())
        assertTrue(outbox2.removeFirstIfMatches(e1))
        assertEquals(e2, outbox2.peekFirst())

        val outbox3 = SmsOutbox(file)
        assertEquals(listOf(e2, e3), outbox3.snapshot())
    }

    @Test
    fun `enforces maxItems cap dropping oldest events`() {
        val file = File(tempFolder.root, "sms_outbox_cap.json")
        val outbox = SmsOutbox(file, maxItems = 3)
        for (i in 1..5) {
            outbox.enqueue(SmsReceivedEvent(0, 2, "+1555", "msg-$i", i * 100L, i.toLong()))
        }
        assertEquals(3, outbox.size())
        assertEquals(listOf("msg-3", "msg-4", "msg-5"), outbox.snapshot().map { it.body })

        val reloaded = SmsOutbox(file, maxItems = 3)
        assertEquals(listOf("msg-3", "msg-4", "msg-5"), reloaded.snapshot().map { it.body })
    }

    @Test
    fun `recovers gracefully from corrupt json`() {
        val file = File(tempFolder.root, "sms_outbox_corrupt.json")
        file.writeText("{not valid json")
        val outbox = SmsOutbox(file)
        assertEquals(0, outbox.size())
        val ev = SmsReceivedEvent(0, 2, "+1555", "fresh", 5000L, 99L)
        outbox.enqueue(ev)
        assertEquals(listOf(ev), SmsOutbox(file).snapshot())
    }

    @Test
    fun `SubIdSlotHistory persists seen subIds and returns null for unknown`() {
        val file = File(tempFolder.root, "sub_history.json")
        val history1 = SubIdSlotHistory(file)
        history1.recordAll(mapOf(2 to 0, 5 to 1))
        assertEquals(0, history1.lookup(2))
        assertEquals(1, history1.lookup(5))
        assertNull(history1.lookup(99))

        val history2 = SubIdSlotHistory(file)
        assertEquals(0, history2.lookup(2))
        assertEquals(1, history2.lookup(5))
        assertNull(history2.lookup(99))
    }
}
