package com.eligw.simgateway.euicc

import com.eligw.simgateway.protocol.GatewayCommandException
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ActivationCodeParserTest {

    @Test
    fun `parses full LPA activation code`() {
        val parsed = ActivationCodeParser.parse("LPA:1\$smdp.example.com\$MATCH-123\$1.2.3.4\$1")
        assertEquals("smdp.example.com", parsed.smdpAddress)
        assertEquals("MATCH-123", parsed.matchingId)
        assertEquals("1.2.3.4", parsed.oid)
        assertTrue(parsed.confirmationCodeRequired)
    }

    @Test
    fun `parses LPA without matchingId`() {
        val parsed = ActivationCodeParser.parse("lpa:1\$smdp.carrier.net")
        assertEquals("smdp.carrier.net", parsed.smdpAddress)
        assertNull(parsed.matchingId)
        assertNull(parsed.oid)
        assertFalse(parsed.confirmationCodeRequired)
    }

    @Test(expected = GatewayCommandException::class)
    fun `rejects non-LPA string`() {
        ActivationCodeParser.parse("https://smdp.example.com")
    }

    @Test(expected = GatewayCommandException::class)
    fun `rejects empty SM-DP address`() {
        ActivationCodeParser.parse("LPA:1\$\$MATCH")
    }
}
