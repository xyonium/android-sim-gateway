package com.eligw.simgateway.adb

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.assertNull
import org.junit.Test
import java.net.InetAddress

class AdbWifiHelperTest {

    @Test
    fun `grantCommand formats exact pm grant command`() {
        assertEquals(
            "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
            AdbWifiHelper.grantCommand("com.eligw.simgateway")
        )
    }

    @Test
    fun `normalizeSsid strips quotes and filters unknown placeholders`() {
        assertEquals("Home-5G", AdbWifiHelper.normalizeSsid("\"Home-5G\""))
        assertEquals("OfficeWifi", AdbWifiHelper.normalizeSsid(" OfficeWifi "))
        assertNull(AdbWifiHelper.normalizeSsid(null))
        assertNull(AdbWifiHelper.normalizeSsid(""))
        assertNull(AdbWifiHelper.normalizeSsid("   "))
        assertNull(AdbWifiHelper.normalizeSsid("\"\""))
        assertNull(AdbWifiHelper.normalizeSsid("<unknown ssid>"))
        assertNull(AdbWifiHelper.normalizeSsid("\"<unknown ssid>\""))
        assertNull(AdbWifiHelper.normalizeSsid("0x"))
    }

    @Test
    fun `selectWifiIpv4 prefers site-local IPv4 over IPv6 loopback and link-local`() {
        val mixed = listOf(
            InetAddress.getByName("127.0.0.1"),
            InetAddress.getByName("fe80::1"),
            InetAddress.getByName("169.254.10.20"),
            InetAddress.getByName("192.168.31.88")
        )
        assertEquals("192.168.31.88", AdbWifiHelper.selectWifiIpv4(mixed))

        val linkLocalOnly = listOf(
            InetAddress.getByName("::1"),
            InetAddress.getByName("169.254.10.20")
        )
        assertEquals("169.254.10.20", AdbWifiHelper.selectWifiIpv4(linkLocalOnly))

        val ipv6AndLoopbackOnly = listOf(
            InetAddress.getByName("127.0.0.1"),
            InetAddress.getByName("2409:8a00::1")
        )
        assertNull(AdbWifiHelper.selectWifiIpv4(ipv6AndLoopbackOnly))
        assertNull(AdbWifiHelper.selectWifiIpv4(emptyList()))
    }

    @Test
    fun `isPortReachable accepts a listening socket and rejects a closed port`() {
        val server = java.net.ServerSocket(0)
        try {
            val port = server.localPort
            assertTrue(AdbWifiHelper.isPortReachable("127.0.0.1", port, 300))
        } finally {
            server.close()
        }
        assertFalse(AdbWifiHelper.isPortReachable("127.0.0.1", 1, 200))
        assertFalse(AdbWifiHelper.isPortReachable("", 1234, 100))
        assertFalse(AdbWifiHelper.isPortReachable("127.0.0.1", 0, 100))
    }
}
