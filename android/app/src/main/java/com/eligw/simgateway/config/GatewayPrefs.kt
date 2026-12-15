package com.eligw.simgateway.config

import android.content.Context
import android.content.SharedPreferences
import java.net.URI

object WebSocketUrlBuilder {
    data class ConnectTarget(
        val url: String,
        val redactedUrl: String,
        val bearerToken: String?
    )

    fun build(rawUrl: String, rawToken: String): ConnectTarget {
        val trimmedUrl = rawUrl.trim().ifEmpty { GatewayPrefs.DEFAULT_WS_URL }
        val withScheme = if (!trimmedUrl.contains("://")) {
            "ws://$trimmedUrl"
        } else {
            trimmedUrl
        }

        val uri = URI(withScheme)
        val scheme = uri.scheme?.lowercase()
        if (scheme != "ws" && scheme != "wss") {
            throw IllegalArgumentException("Only ws:// and wss:// URLs are supported (got '${uri.scheme ?: ""}')")
        }
        if (uri.rawAuthority.isNullOrBlank() || uri.host.isNullOrBlank()) {
            throw IllegalArgumentException("WebSocket URL is missing host")
        }

        val path = if (uri.rawPath.isNullOrEmpty() || uri.rawPath == "/") "/ws/agent" else uri.rawPath
        val token = rawToken.trim()

        val rawParams = uri.rawQuery
            ?.split("&")
            ?.filter { it.isNotEmpty() }
            .orEmpty()

        // Never leak the token in the URL query string when an Agent Token is configured;
        // send it only via the Authorization: Bearer header.
        val finalParams = if (token.isNotEmpty()) {
            rawParams.filterNot { it.startsWith("token=", ignoreCase = true) }
        } else {
            rawParams
        }

        val queryPart = finalParams.joinToString("&")
        val rebuilt = buildString {
            append(scheme).append("://").append(uri.rawAuthority).append(path)
            if (queryPart.isNotEmpty()) {
                append("?").append(queryPart)
            }
        }

        val redactedQuery = finalParams
            .joinToString("&") { part ->
                if (part.startsWith("token=", ignoreCase = true)) "token=***" else part
            }
        val redacted = buildString {
            append(scheme).append("://").append(uri.rawAuthority).append(path)
            if (redactedQuery.isNotEmpty()) {
                append("?").append(redactedQuery)
            }
        }

        return ConnectTarget(
            url = rebuilt,
            redactedUrl = redacted,
            bearerToken = token.ifEmpty { null }
        )
    }
}

class GatewayPrefs(context: Context) {
    private val prefs: SharedPreferences =
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    var wsUrl: String
        get() = prefs.getString(KEY_WS_URL, DEFAULT_WS_URL) ?: DEFAULT_WS_URL
        set(value) {
            prefs.edit().putString(KEY_WS_URL, value.trim()).apply()
        }

    var agentToken: String
        get() = prefs.getString(KEY_AGENT_TOKEN, "") ?: ""
        set(value) {
            prefs.edit().putString(KEY_AGENT_TOKEN, value.trim()).apply()
        }

    var serviceDesiredRunning: Boolean
        get() = prefs.getBoolean(KEY_SERVICE_RUNNING, false)
        set(value) {
            prefs.edit().putBoolean(KEY_SERVICE_RUNNING, value).apply()
        }

    var autoStartOnBoot: Boolean
        get() = prefs.getBoolean(KEY_AUTO_START_BOOT, false)
        set(value) {
            prefs.edit().putBoolean(KEY_AUTO_START_BOOT, value).apply()
        }

    var adbWifiWindowExpiryMs: Long
        get() = prefs.getLong(KEY_ADB_WIFI_WINDOW_EXPIRY_MS, 0L)
        set(value) {
            prefs.edit().putLong(KEY_ADB_WIFI_WINDOW_EXPIRY_MS, value.coerceAtLeast(0L)).apply()
        }

    companion object {
        const val PREFS_NAME = "sim_gateway_prefs"
        const val DEFAULT_WS_URL = "ws://127.0.0.1:8787/ws/agent"
        private const val KEY_WS_URL = "ws_url"
        private const val KEY_AGENT_TOKEN = "agent_token"
        private const val KEY_SERVICE_RUNNING = "service_running"
        private const val KEY_AUTO_START_BOOT = "auto_start_boot"
        private const val KEY_ADB_WIFI_WINDOW_EXPIRY_MS = "adb_wifi_window_expiry_ms"
    }
}
