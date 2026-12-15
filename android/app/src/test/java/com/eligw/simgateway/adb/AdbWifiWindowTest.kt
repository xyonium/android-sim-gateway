package com.eligw.simgateway.adb

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AdbWifiWindowTest {

    @Test
    fun `clampTtlSeconds bounds values to 0 through 3600`() {
        assertEquals(0, AdbWifiWindow.clampTtlSeconds(-100))
        assertEquals(0, AdbWifiWindow.clampTtlSeconds(-1))
        assertEquals(0, AdbWifiWindow.clampTtlSeconds(0))
        assertEquals(1, AdbWifiWindow.clampTtlSeconds(1))
        assertEquals(300, AdbWifiWindow.clampTtlSeconds(300))
        assertEquals(3600, AdbWifiWindow.clampTtlSeconds(3600))
        assertEquals(3600, AdbWifiWindow.clampTtlSeconds(3601))
        assertEquals(3600, AdbWifiWindow.clampTtlSeconds(99999))
    }

    @Test
    fun `computeExpiryWallMs handles zero negative valid and over-max ttl`() {
        val now = 1_796_091_000_000L
        assertEquals(0L, AdbWifiWindow.computeExpiryWallMs(now, 0))
        assertEquals(0L, AdbWifiWindow.computeExpiryWallMs(now, -30))
        assertEquals(now + 300_000L, AdbWifiWindow.computeExpiryWallMs(now, 300))
        assertEquals(now + 3_600_000L, AdbWifiWindow.computeExpiryWallMs(now, 7200))
    }

    @Test
    fun `isWindowActive and isWindowExpired cover none active boundary and past`() {
        val now = 1_796_091_000_000L
        assertFalse(AdbWifiWindow.isWindowActive(0L, now))
        assertFalse(AdbWifiWindow.isWindowExpired(0L, now))

        val futureExpiry = now + 10_000L
        assertTrue(AdbWifiWindow.isWindowActive(futureExpiry, now))
        assertFalse(AdbWifiWindow.isWindowExpired(futureExpiry, now))

        // Exact boundary counts as expired
        assertFalse(AdbWifiWindow.isWindowActive(now, now))
        assertTrue(AdbWifiWindow.isWindowExpired(now, now))

        val pastExpiry = now - 1L
        assertFalse(AdbWifiWindow.isWindowActive(pastExpiry, now))
        assertTrue(AdbWifiWindow.isWindowExpired(pastExpiry, now))
    }

    @Test
    fun `remainingSeconds uses ceiling rounding while active and 0 when inactive or expired`() {
        val now = 1_796_091_000_000L
        val expiry = now + 300_000L

        assertEquals(300, AdbWifiWindow.remainingSeconds(expiry, now))
        assertEquals(300, AdbWifiWindow.remainingSeconds(expiry, now + 1L))
        assertEquals(299, AdbWifiWindow.remainingSeconds(expiry, now + 1_000L))
        assertEquals(1, AdbWifiWindow.remainingSeconds(expiry, expiry - 1L))
        assertEquals(1, AdbWifiWindow.remainingSeconds(expiry, expiry - 999L))
        assertEquals(0, AdbWifiWindow.remainingSeconds(expiry, expiry))
        assertEquals(0, AdbWifiWindow.remainingSeconds(expiry, expiry + 5_000L))
        assertEquals(0, AdbWifiWindow.remainingSeconds(0L, now))
    }

    @Test
    fun `remainingDelayMs returns exact remaining millis or 0`() {
        val now = 1_796_091_000_000L
        val expiry = now + 45_123L
        assertEquals(45_123L, AdbWifiWindow.remainingDelayMs(expiry, now))
        assertEquals(0L, AdbWifiWindow.remainingDelayMs(expiry, expiry))
        assertEquals(0L, AdbWifiWindow.remainingDelayMs(expiry, expiry + 100L))
        assertEquals(0L, AdbWifiWindow.remainingDelayMs(0L, now))
    }

    @Test
    fun `formatCountdown formats M colon SS with zero-padded seconds`() {
        assertEquals("0:00", AdbWifiWindow.formatCountdown(-5))
        assertEquals("0:00", AdbWifiWindow.formatCountdown(0))
        assertEquals("0:05", AdbWifiWindow.formatCountdown(5))
        assertEquals("4:32", AdbWifiWindow.formatCountdown(272))
        assertEquals("60:00", AdbWifiWindow.formatCountdown(3600))
    }
}
