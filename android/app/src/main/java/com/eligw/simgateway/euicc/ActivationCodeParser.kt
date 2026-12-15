package com.eligw.simgateway.euicc

import com.eligw.simgateway.protocol.GatewayCommandException

data class ParsedActivationCode(
    val smdpAddress: String,
    val matchingId: String?,
    val oid: String?,
    val confirmationCodeRequired: Boolean
)

object ActivationCodeParser {
    fun parse(raw: String): ParsedActivationCode {
        val trimmed = raw.trim()
        if (!trimmed.startsWith("LPA:", ignoreCase = true)) {
            throw GatewayCommandException(
                "INVALID_ACTIVATION_CODE",
                "Activation code must start with LPA:"
            )
        }
        val body = trimmed.substring(4)
        val parts = body.split("$")
        if (parts.size < 2) {
            throw GatewayCommandException(
                "INVALID_ACTIVATION_CODE",
                "Activation code must follow LPA:1\$smdp\$matchingId"
            )
        }
        val format = parts[0].trim()
        if (format != "1") {
            throw GatewayCommandException(
                "INVALID_ACTIVATION_CODE",
                "Unsupported LPA format '$format' (expected '1')"
            )
        }
        val smdp = parts[1].trim()
        if (smdp.isEmpty()) {
            throw GatewayCommandException(
                "INVALID_ACTIVATION_CODE",
                "SM-DP+ address is empty in activation code"
            )
        }
        val matchingId = parts.getOrNull(2)?.trim()?.ifEmpty { null }
        val oid = parts.getOrNull(3)?.trim()?.ifEmpty { null }
        val confRequired = parts.getOrNull(4)?.trim() == "1"
        return ParsedActivationCode(
            smdpAddress = smdp,
            matchingId = matchingId,
            oid = oid,
            confirmationCodeRequired = confRequired
        )
    }
}
