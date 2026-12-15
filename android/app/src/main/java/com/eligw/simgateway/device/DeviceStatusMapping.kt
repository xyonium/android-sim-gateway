package com.eligw.simgateway.device

import android.telephony.ServiceState
import android.telephony.TelephonyManager

object DeviceStatusMapping {

    const val SIM_STATE_LOADED_VALUE = 10
    const val SIM_STATE_PRESENT_VALUE = 11

    fun mapSimState(state: Int): String = when (state) {
        TelephonyManager.SIM_STATE_ABSENT -> "ABSENT"
        TelephonyManager.SIM_STATE_PIN_REQUIRED -> "PIN_REQUIRED"
        TelephonyManager.SIM_STATE_PUK_REQUIRED -> "PUK_REQUIRED"
        TelephonyManager.SIM_STATE_NETWORK_LOCKED -> "NETWORK_LOCKED"
        TelephonyManager.SIM_STATE_READY -> "READY"
        TelephonyManager.SIM_STATE_NOT_READY -> "NOT_READY"
        TelephonyManager.SIM_STATE_PERM_DISABLED -> "PERM_DISABLED"
        TelephonyManager.SIM_STATE_CARD_IO_ERROR -> "CARD_IO_ERROR"
        TelephonyManager.SIM_STATE_CARD_RESTRICTED -> "CARD_RESTRICTED"
        SIM_STATE_LOADED_VALUE -> "LOADED"
        SIM_STATE_PRESENT_VALUE -> "PRESENT"
        else -> "UNKNOWN"
    }

    @Suppress("DEPRECATION")
    fun mapNetworkType(networkType: Int): String = when (networkType) {
        TelephonyManager.NETWORK_TYPE_NR -> "NR"
        TelephonyManager.NETWORK_TYPE_LTE -> "LTE"
        TelephonyManager.NETWORK_TYPE_IWLAN -> "IWLAN"
        TelephonyManager.NETWORK_TYPE_HSPAP -> "HSPAP"
        TelephonyManager.NETWORK_TYPE_HSPA -> "HSPA"
        TelephonyManager.NETWORK_TYPE_HSDPA -> "HSDPA"
        TelephonyManager.NETWORK_TYPE_HSUPA -> "HSUPA"
        TelephonyManager.NETWORK_TYPE_UMTS -> "UMTS"
        TelephonyManager.NETWORK_TYPE_EDGE -> "EDGE"
        TelephonyManager.NETWORK_TYPE_GPRS -> "GPRS"
        TelephonyManager.NETWORK_TYPE_CDMA -> "CDMA"
        TelephonyManager.NETWORK_TYPE_EVDO_0,
        TelephonyManager.NETWORK_TYPE_EVDO_A,
        TelephonyManager.NETWORK_TYPE_EVDO_B -> "EVDO"
        TelephonyManager.NETWORK_TYPE_1xRTT -> "1xRTT"
        TelephonyManager.NETWORK_TYPE_TD_SCDMA -> "TD_SCDMA"
        else -> "UNKNOWN"
    }

    data class NetworkResolution(
        val networkType: String,
        val isVoWifi: Boolean
    )

    /**
     * Resolves `network_type` and `is_vowifi` independently.
     *
     * VoWiFi (`is_vowifi = true`) is true when ANY of the following holds:
     * 1. `voiceNetworkType == NETWORK_TYPE_IWLAN`
     * 2. `ServiceState` has a registered `NetworkRegistrationInfo` on `TRANSPORT_TYPE_WLAN` with `DOMAIN_CS`
     * 3. Real-device Qualcomm/HyperOS VoWiFi signature (observed on Redmi Note 15 / T-Mobile):
     *    `voiceRegState == STATE_IN_SERVICE` (`mVoiceRegState=0(IN_SERVICE)`), `ServiceState` has
     *    a registered `TRANSPORT_TYPE_WLAN` entry with `accessNetworkTechnology == NETWORK_TYPE_IWLAN`
     *    (often reported under `DOMAIN_PS`), while WWAN `DOMAIN_CS` is NOT registered (`NOT_REG_SEARCHING`).
     */
    fun resolveNetworkStatus(
        dataNetworkType: Int,
        voiceNetworkType: Int,
        voiceRegState: Int = ServiceState.STATE_OUT_OF_SERVICE,
        wlanCsRegistered: Boolean = false,
        wlanIwlanRegistered: Boolean = false,
        wwanCsRegistered: Boolean = false
    ): NetworkResolution {
        val isVoWifi = (voiceNetworkType == TelephonyManager.NETWORK_TYPE_IWLAN) ||
            wlanCsRegistered ||
            (voiceRegState == ServiceState.STATE_IN_SERVICE && wlanIwlanRegistered && !wwanCsRegistered)

        val networkType = when {
            dataNetworkType != TelephonyManager.NETWORK_TYPE_UNKNOWN -> mapNetworkType(dataNetworkType)
            voiceNetworkType != TelephonyManager.NETWORK_TYPE_UNKNOWN -> mapNetworkType(voiceNetworkType)
            else -> "UNKNOWN"
        }
        return NetworkResolution(networkType = networkType, isVoWifi = isVoWifi)
    }

    /**
     * Parses PLMN (MCC, MNC) preserving leading zeros and zero-valued MNCs (e.g. "00", "000").
     *
     * Prefers [mccString] & [mncString] when both are valid ASCII digit strings
     * (3-digit MCC, 2-3 digit MNC), otherwise falls back to [simOperator] (5 or 6 ASCII digits).
     * Returns `null to null` if neither yields a valid MCC/MNC pair.
     */
    fun parsePlmn(
        simOperator: String?,
        mccString: String?,
        mncString: String?
    ): Pair<String?, String?> {
        val mccCandidate = mccString?.trim()
        val mncCandidate = mncString?.trim()
        if (mccCandidate != null && mncCandidate != null &&
            mccCandidate.length == 3 && mccCandidate.all { it in '0'..'9' } &&
            mncCandidate.length in 2..3 && mncCandidate.all { it in '0'..'9' }
        ) {
            return mccCandidate to mncCandidate
        }

        val op = simOperator?.trim()
        if (op != null && op.length in 5..6 && op.all { it in '0'..'9' }) {
            return op.substring(0, 3) to op.substring(3)
        }

        return null to null
    }

    fun formatSha1Hex(digestBytes: ByteArray): String =
        digestBytes.joinToString("") { "%02X".format(it) }
}
