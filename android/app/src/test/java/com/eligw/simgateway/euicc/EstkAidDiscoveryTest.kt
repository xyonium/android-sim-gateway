package com.eligw.simgateway.euicc

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class EstkAidDiscoveryTest {

    @Test
    fun `AID constants match ESTKme Max and GSMA SGP22 hex values`() {
        assertEquals("A06573746B6D65FFFFFFFFFFFF6D6774", EstkAidDiscovery.ESTK_MGMT_AID_HEX)
        assertEquals("A06573746B6D65FFFF4953442D522030", EstkAidDiscovery.ESTK_SE0_AID_HEX)
        assertEquals("A06573746B6D65FFFF4953442D522031", EstkAidDiscovery.ESTK_SE1_AID_HEX)
        assertEquals("A0000005591010FFFFFFFF8900000100", EstkAidDiscovery.GSMA_DEFAULT_ISDR_AID_HEX)

        assertEquals(16, EstkAidDiscovery.ESTK_MGMT_AID.size)
        assertEquals(16, EstkAidDiscovery.ESTK_SE0_AID.size)
        assertEquals(16, EstkAidDiscovery.ESTK_SE1_AID.size)
        assertEquals(16, EstkAidDiscovery.GSMA_DEFAULT_ISDR_AID.size)

        // Verify ASCII suffix "ISD-R 0" and "ISD-R 1"
        assertEquals("ISD-R 0", String(EstkAidDiscovery.ESTK_SE0_AID.copyOfRange(9, 16)))
        assertEquals("ISD-R 1", String(EstkAidDiscovery.ESTK_SE1_AID.copyOfRange(9, 16)))
    }

    @Test
    fun `planCandidates enumerates SE0 and SE1 when ESTK management AID present`() {
        val plan = EstkAidDiscovery.planCandidates(isEstkPresent = true)
        assertTrue(plan.isEstkDualSe)
        assertEquals(2, plan.candidates.size)
        assertEquals(0, plan.candidates[0].seIndex)
        assertEquals(EstkAidDiscovery.ESTK_SE0_AID_HEX, plan.candidates[0].aidHex)
        assertEquals(1, plan.candidates[1].seIndex)
        assertEquals(EstkAidDiscovery.ESTK_SE1_AID_HEX, plan.candidates[1].aidHex)
    }

    @Test
    fun `planCandidates falls back to GSMA default AID when not ESTK dual-SE`() {
        val plan = EstkAidDiscovery.planCandidates(isEstkPresent = false)
        assertFalse(plan.isEstkDualSe)
        assertEquals(1, plan.candidates.size)
        assertEquals(0, plan.candidates[0].seIndex)
        assertEquals(EstkAidDiscovery.GSMA_DEFAULT_ISDR_AID_HEX, plan.candidates[0].aidHex)
    }

    @Test
    fun `orderedAidsForTarget routes SE0 and SE1 properly`() {
        val se0 = EstkAidDiscovery.orderedAidsForTarget(isEstkPresent = true, seIndex = 0)
        assertEquals(EstkAidDiscovery.ESTK_SE0_AID_HEX, se0.first().aidHex)
        assertEquals(EstkAidDiscovery.GSMA_DEFAULT_ISDR_AID_HEX, se0[1].aidHex)

        val se1 = EstkAidDiscovery.orderedAidsForTarget(isEstkPresent = true, seIndex = 1)
        assertEquals(1, se1.size)
        assertEquals(EstkAidDiscovery.ESTK_SE1_AID_HEX, se1.first().aidHex)

        val nonEstkSe1 = EstkAidDiscovery.orderedAidsForTarget(isEstkPresent = false, seIndex = 1)
        assertTrue(nonEstkSe1.isEmpty())
    }

    @Test
    fun `hex decode and encode roundtrip`() {
        val bytes = EstkAidDiscovery.decodeHex("a0 65 73 74 6b 6d 65")
        assertArrayEquals(
            byteArrayOf(0xA0.toByte(), 0x65, 0x73, 0x74, 0x6B, 0x6D, 0x65),
            bytes
        )
        assertEquals("A06573746B6D65", EstkAidDiscovery.encodeHex(bytes))
    }
}
