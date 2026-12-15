package com.eligw.simgateway.sms

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class SmsHelperSelectionTest {

    @Test
    fun `buildSyncSmsQuery covers all combinations of since_ts before_ts and before_id`() {
        // 1. since_ts=0, before_ts=0, before_id=0
        val qDefault = SmsHelper.buildSyncSmsQuery(sinceTs = 0L, beforeTs = 0L, beforeId = 0L)
        assertEquals("type IN (1, 2) AND date >= ?", qDefault.selection)
        assertEquals(listOf("0"), qDefault.selectionArgs)
        assertEquals("date DESC, _id DESC", qDefault.sortOrder)

        // 2. since_ts>0, before_ts=0, before_id=0
        val qSinceOnly = SmsHelper.buildSyncSmsQuery(sinceTs = 1_796_000_000_000L, beforeTs = 0L, beforeId = 0L)
        assertEquals("type IN (1, 2) AND date >= ?", qSinceOnly.selection)
        assertEquals(listOf("1796000000000"), qSinceOnly.selectionArgs)

        // 3. before_ts>0, before_id=0 (legacy date < before_ts fallback)
        val qLegacyBefore = SmsHelper.buildSyncSmsQuery(sinceTs = 0L, beforeTs = 1_796_000_500_000L, beforeId = 0L)
        assertEquals("type IN (1, 2) AND date >= ? AND date < ?", qLegacyBefore.selection)
        assertEquals(listOf("0", "1796000500000"), qLegacyBefore.selectionArgs)

        // 4. since_ts>0, before_ts>0, before_id>0 (composite cursor)
        val qCompositeWithSince = SmsHelper.buildSyncSmsQuery(
            sinceTs = 1_796_000_000_000L,
            beforeTs = 1_796_000_500_000L,
            beforeId = 42L
        )
        assertEquals(
            "type IN (1, 2) AND date >= ? AND (date < ? OR (date = ? AND _id < ?))",
            qCompositeWithSince.selection
        )
        assertEquals(
            listOf("1796000000000", "1796000500000", "1796000500000", "42"),
            qCompositeWithSince.selectionArgs
        )

        // 5. since_ts=0, before_ts>0, before_id>0
        val qCompositeNoSince = SmsHelper.buildSyncSmsQuery(
            sinceTs = 0L,
            beforeTs = 1_796_000_500_000L,
            beforeId = 42L
        )
        assertEquals(
            "type IN (1, 2) AND date >= ? AND (date < ? OR (date = ? AND _id < ?))",
            qCompositeNoSince.selection
        )
        assertEquals(
            listOf("0", "1796000500000", "1796000500000", "42"),
            qCompositeNoSince.selectionArgs
        )

        // 6. before_id is ignored when before_ts<=0, and negative values clamp to 0
        val qIgnoredId = SmsHelper.buildSyncSmsQuery(sinceTs = -50L, beforeTs = 0L, beforeId = 99L)
        assertEquals("type IN (1, 2) AND date >= ?", qIgnoredId.selection)
        assertEquals(listOf("0"), qIgnoredId.selectionArgs)
    }

    @Test
    fun `filterValidSubSlotPairs rejects invalid slot indices like -1`() {
        val filtered = SmsHelper.filterValidSubSlotPairs(
            listOf(
                2 to 0,
                5 to 1,
                9 to -1,
                10 to 2,
                -1 to 0
            )
        )
        assertEquals(mapOf(2 to 0, 5 to 1), filtered)
        assertNull(filtered[9])
        assertNull(filtered[10])
    }
}
