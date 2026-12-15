package com.eligw.simgateway.adb

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.net.InetAddress

class AdbWifiDiscoveryTest {

    @Test
    fun `selectBestEndpoint prefers adb- prefix plus exact local IP match`() {
        val candidates = listOf(
            AdbEndpoint("192.168.1.50", 39001, "other-service"),
            AdbEndpoint("192.168.1.99", 41234, "adb-OTHER999"),
            AdbEndpoint("192.168.1.50", 37123, "adb-deadbeef")
        )
        val picked = AdbWifiDiscovery.selectBestEndpoint(candidates, localWifiIp = "192.168.1.50")
        assertEquals(AdbEndpoint("192.168.1.50", 37123, "adb-deadbeef"), picked)
    }

    @Test
    fun `selectBestEndpoint falls back to exact IP match when no adb- prefix`() {
        val candidates = listOf(
            AdbEndpoint("192.168.1.99", 41234, "adb-OTHER999"),
            AdbEndpoint("192.168.1.50", 37123, "custom-name")
        )
        val picked = AdbWifiDiscovery.selectBestEndpoint(candidates, localWifiIp = "192.168.1.50")
        assertEquals(AdbEndpoint("192.168.1.50", 37123, "custom-name"), picked)
    }

    @Test
    fun `selectBestEndpoint prefers adb- prefix when localWifiIp is null`() {
        val candidates = listOf(
            AdbEndpoint("192.168.1.20", 40001, "random-svc"),
            AdbEndpoint("192.168.1.50", 37123, "adb-deadbeef")
        )
        val picked = AdbWifiDiscovery.selectBestEndpoint(candidates, localWifiIp = null)
        assertEquals(AdbEndpoint("192.168.1.50", 37123, "adb-deadbeef"), picked)
    }

    @Test
    fun `selectBestEndpoint never picks a foreign IP when the local IP is known`() {
        val single = listOf(AdbEndpoint("192.168.1.77", 42222, null))
        // A single reachable candidate on ANOTHER device must not be used:
        // that would connect/install to the wrong phone on the same LAN.
        assertNull(AdbWifiDiscovery.selectBestEndpoint(single, localWifiIp = "192.168.1.50"))
        // Without a known local IP a single candidate is still accepted.
        assertEquals(
            AdbEndpoint("192.168.1.77", 42222, null),
            AdbWifiDiscovery.selectBestEndpoint(single, localWifiIp = null)
        )
    }

    @Test
    fun `selectBestEndpoint returns null when ambiguous or empty or invalid`() {
        assertNull(AdbWifiDiscovery.selectBestEndpoint(emptyList(), "192.168.1.50"))

        val invalidOnly = listOf(
            AdbEndpoint("", 37123, "adb-1"),
            AdbEndpoint("192.168.1.50", 0, "adb-2"),
            AdbEndpoint("192.168.1.50", 70000, "adb-3")
        )
        assertNull(AdbWifiDiscovery.selectBestEndpoint(invalidOnly, "192.168.1.50"))

        val ambiguousDifferentDevices = listOf(
            AdbEndpoint("192.168.1.60", 37123, "adb-DEV1"),
            AdbEndpoint("192.168.1.61", 37124, "adb-DEV2")
        )
        assertNull(AdbWifiDiscovery.selectBestEndpoint(ambiguousDifferentDevices, "192.168.1.50"))
        assertNull(AdbWifiDiscovery.selectBestEndpoint(ambiguousDifferentDevices, null))

        val ambiguousSameIp = listOf(
            AdbEndpoint("192.168.1.50", 37123, "adb-DEV1"),
            AdbEndpoint("192.168.1.50", 37124, "adb-DEV2")
        )
        assertNull(AdbWifiDiscovery.selectBestEndpoint(ambiguousSameIp, "192.168.1.50"))
    }

    @Test
    fun `selectBestEndpoint deduplicates identical ip and port while keeping adb- prefix`() {
        val dupes = listOf(
            AdbEndpoint("192.168.1.50", 37123, null),
            AdbEndpoint("192.168.1.50", 37123, "adb-deadbeef")
        )
        assertEquals(
            AdbEndpoint("192.168.1.50", 37123, "adb-deadbeef"),
            AdbWifiDiscovery.selectBestEndpoint(dupes, "192.168.1.50")
        )
    }

    @Test
    fun `pickResolvedHost prefers localWifiIp then IPv4 then non-loopback`() {
        val addrs = listOf(
            InetAddress.getByName("fe80::1234"),
            InetAddress.getByName("192.168.1.51"),
            InetAddress.getByName("192.168.1.50")
        )
        assertEquals("192.168.1.50", AdbWifiDiscovery.pickResolvedHost(addrs, "192.168.1.50"))
        assertEquals("192.168.1.51", AdbWifiDiscovery.pickResolvedHost(addrs, "10.0.0.2"))

        val ipv6Addr = InetAddress.getByName("2409:8a00::99")
        val ipv6Only = listOf(
            InetAddress.getByName("::1"),
            ipv6Addr
        )
        assertEquals(ipv6Addr.hostAddress, AdbWifiDiscovery.pickResolvedHost(ipv6Only, null))
    }
}
