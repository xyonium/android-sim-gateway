package com.eligw.simgateway.euicc

object EstkAidDiscovery {
    const val ESTK_MGMT_AID_HEX = "A06573746B6D65FFFFFFFFFFFF6D6774"
    const val ESTK_SE0_AID_HEX = "A06573746B6D65FFFF4953442D522030"
    const val ESTK_SE1_AID_HEX = "A06573746B6D65FFFF4953442D522031"
    const val GSMA_DEFAULT_ISDR_AID_HEX = "A0000005591010FFFFFFFF8900000100"

    val ESTK_MGMT_AID: ByteArray = decodeHex(ESTK_MGMT_AID_HEX)
    val ESTK_SE0_AID: ByteArray = decodeHex(ESTK_SE0_AID_HEX)
    val ESTK_SE1_AID: ByteArray = decodeHex(ESTK_SE1_AID_HEX)
    val GSMA_DEFAULT_ISDR_AID: ByteArray = decodeHex(GSMA_DEFAULT_ISDR_AID_HEX)

    data class AidCandidate(
        val seIndex: Int,
        val aidHex: String,
        val aidBytes: ByteArray
    ) {
        override fun equals(other: Any?): Boolean {
            if (this === other) return true
            if (other !is AidCandidate) return false
            return seIndex == other.seIndex && aidHex == other.aidHex
        }

        override fun hashCode(): Int = 31 * seIndex + aidHex.hashCode()
    }

    data class DiscoveryPlan(
        val isEstkDualSe: Boolean,
        val candidates: List<AidCandidate>
    )

    fun decodeHex(hex: String): ByteArray {
        val clean = hex.replace(" ", "").trim()
        require(clean.length % 2 == 0) { "Hex string must have even length: $hex" }
        return ByteArray(clean.length / 2) { i ->
            clean.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
    }

    fun encodeHex(bytes: ByteArray): String =
        bytes.joinToString("") { "%02X".format(it) }

    /**
     * Resolves which ISD-R AIDs to enumerate for a slot after probing the ESTK management AID.
     *
     * @param isEstkPresent true if ESTK management AID (`A06573746B6D65FFFFFFFFFFFF6D6774`) opened.
     */
    fun planCandidates(isEstkPresent: Boolean): DiscoveryPlan {
        return if (isEstkPresent) {
            DiscoveryPlan(
                isEstkDualSe = true,
                candidates = listOf(
                    AidCandidate(seIndex = 0, aidHex = ESTK_SE0_AID_HEX, aidBytes = ESTK_SE0_AID),
                    AidCandidate(seIndex = 1, aidHex = ESTK_SE1_AID_HEX, aidBytes = ESTK_SE1_AID)
                )
            )
        } else {
            DiscoveryPlan(
                isEstkDualSe = false,
                candidates = listOf(
                    AidCandidate(
                        seIndex = 0,
                        aidHex = GSMA_DEFAULT_ISDR_AID_HEX,
                        aidBytes = GSMA_DEFAULT_ISDR_AID
                    )
                )
            )
        }
    }

    fun orderedAidsForTarget(isEstkPresent: Boolean, seIndex: Int): List<AidCandidate> {
        return if (isEstkPresent) {
            when (seIndex) {
                0 -> listOf(
                    AidCandidate(0, ESTK_SE0_AID_HEX, ESTK_SE0_AID),
                    AidCandidate(0, GSMA_DEFAULT_ISDR_AID_HEX, GSMA_DEFAULT_ISDR_AID)
                )
                1 -> listOf(
                    AidCandidate(1, ESTK_SE1_AID_HEX, ESTK_SE1_AID)
                )
                else -> emptyList()
            }
        } else {
            if (seIndex == 0) {
                listOf(AidCandidate(0, GSMA_DEFAULT_ISDR_AID_HEX, GSMA_DEFAULT_ISDR_AID))
            } else {
                emptyList()
            }
        }
    }
}
