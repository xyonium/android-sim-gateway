package com.eligw.simgateway.device

import android.telephony.ServiceState
import android.telephony.TelephonyManager
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class DeviceStatusMappingTest {

    @Test
    fun `separates network_type from is_vowifi`() {
        val viaVoice = DeviceStatusMapping.resolveNetworkStatus(
            dataNetworkType = TelephonyManager.NETWORK_TYPE_LTE,
            voiceNetworkType = TelephonyManager.NETWORK_TYPE_IWLAN
        )
        assertEquals("LTE", viaVoice.networkType)
        assertTrue(viaVoice.isVoWifi)

        val viaWlanCs = DeviceStatusMapping.resolveNetworkStatus(
            dataNetworkType = TelephonyManager.NETWORK_TYPE_NR,
            voiceNetworkType = TelephonyManager.NETWORK_TYPE_LTE,
            voiceRegState = ServiceState.STATE_IN_SERVICE,
            wlanCsRegistered = true,
            wlanIwlanRegistered = true,
            wwanCsRegistered = false
        )
        assertEquals("NR", viaWlanCs.networkType)
        assertTrue(viaWlanCs.isVoWifi)

        val voiceOnlyFallback = DeviceStatusMapping.resolveNetworkStatus(
            dataNetworkType = TelephonyManager.NETWORK_TYPE_UNKNOWN,
            voiceNetworkType = TelephonyManager.NETWORK_TYPE_IWLAN
        )
        assertEquals("IWLAN", voiceOnlyFallback.networkType)
        assertTrue(voiceOnlyFallback.isVoWifi)
    }

    @Test
    fun `recognizes real Redmi Note 15 T-Mobile HyperOS VoWiFi signature`() {
        // Real Redmi Note 15 log:
        // mVoiceRegState=0(IN_SERVICE), getRilDataRadioTechnology=18(IWLAN),
        // domain=PS transportType=WLAN registrationState=HOME accessNetworkTechnology=IWLAN,
        // while domain=CS on WWAN is NOT_REG_SEARCHING.
        val redmiTMo = DeviceStatusMapping.resolveNetworkStatus(
            dataNetworkType = TelephonyManager.NETWORK_TYPE_IWLAN,
            voiceNetworkType = TelephonyManager.NETWORK_TYPE_UNKNOWN,
            voiceRegState = ServiceState.STATE_IN_SERVICE,
            wlanCsRegistered = false,
            wlanIwlanRegistered = true,
            wwanCsRegistered = false
        )
        assertEquals("IWLAN", redmiTMo.networkType)
        assertTrue(redmiTMo.isVoWifi)
    }

    @Test
    fun `does not false-positive VoWiFi on PS-only IWLAN when WWAN CS is registered`() {
        val psOnlyWlan = DeviceStatusMapping.resolveNetworkStatus(
            dataNetworkType = TelephonyManager.NETWORK_TYPE_IWLAN,
            voiceNetworkType = TelephonyManager.NETWORK_TYPE_LTE,
            voiceRegState = ServiceState.STATE_IN_SERVICE,
            wlanCsRegistered = false,
            wlanIwlanRegistered = true,
            wwanCsRegistered = true
        )
        assertEquals("IWLAN", psOnlyWlan.networkType)
        assertFalse(psOnlyWlan.isVoWifi)

        val cellularOnly = DeviceStatusMapping.resolveNetworkStatus(
            dataNetworkType = TelephonyManager.NETWORK_TYPE_NR,
            voiceNetworkType = TelephonyManager.NETWORK_TYPE_LTE,
            voiceRegState = ServiceState.STATE_IN_SERVICE,
            wlanCsRegistered = false,
            wlanIwlanRegistered = false,
            wwanCsRegistered = true
        )
        assertEquals("NR", cellularOnly.networkType)
        assertFalse(cellularOnly.isVoWifi)
    }

    @Test
    fun `maps SIM states and SHA-1 formatting accurately`() {
        assertEquals("LOADED", DeviceStatusMapping.mapSimState(DeviceStatusMapping.SIM_STATE_LOADED_VALUE))
        assertEquals("ABSENT", DeviceStatusMapping.mapSimState(TelephonyManager.SIM_STATE_ABSENT))
        assertEquals("READY", DeviceStatusMapping.mapSimState(TelephonyManager.SIM_STATE_READY))

        val formatted = DeviceStatusMapping.formatSha1Hex(byteArrayOf(0x0A, 0xCF.toByte(), 0x10, 0xBD.toByte()))
        assertEquals("0ACF10BD", formatted)
    }

    @Test
    fun `parsePlmn preserves leading zeros and zero-valued MNCs`() {
        // CSL HK: 454 / 00 via simOperator fallback
        assertEquals("454" to "00", DeviceStatusMapping.parsePlmn("45400", null, null))
        // T-Mobile US: 310 / 240 via simOperator
        assertEquals("310" to "240", DeviceStatusMapping.parsePlmn("310240", null, null))
        // 3 UK: 234 / 20 via simOperator
        assertEquals("234" to "20", DeviceStatusMapping.parsePlmn("23420", null, null))
        // Explicit 3-digit zero-valued MNC via mccString/mncString
        assertEquals("454" to "000", DeviceStatusMapping.parsePlmn(null, "454", "000"))
        // Preferred mccString/mncString over simOperator
        assertEquals("454" to "00", DeviceStatusMapping.parsePlmn("310240", "454", "00"))
        // Fallback to simOperator when mccString/mncString is incomplete or invalid
        assertEquals("454" to "00", DeviceStatusMapping.parsePlmn("45400", "454", "0"))
        assertEquals("454" to "00", DeviceStatusMapping.parsePlmn("45400", "abc", "00"))
    }

    @Test
    fun `parsePlmn rejects malformed and non-digit inputs`() {
        assertEquals(null to null, DeviceStatusMapping.parsePlmn(null, null, null))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn("", "", ""))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn("1234", null, null))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn("1234567", null, null))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn("454ab", null, null))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn("454-00", null, null))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn(null, "45", "00"))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn(null, "454", "1"))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn(null, "454", "1234"))
        assertEquals(null to null, DeviceStatusMapping.parsePlmn(null, "454", "0a"))
    }
}
