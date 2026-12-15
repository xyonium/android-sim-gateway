package com.eligw.simgateway.adb

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.wifi.WifiInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.provider.Settings
import java.net.Inet4Address
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Socket

object AdbWifiHelper {

    const val SETTING_ADB_WIFI_ENABLED = "adb_wifi_enabled"

    fun isSecureSettingsGranted(context: Context): Boolean {
        return try {
            context.applicationContext.checkSelfPermission(Manifest.permission.WRITE_SECURE_SETTINGS) ==
                PackageManager.PERMISSION_GRANTED
        } catch (_: Throwable) {
            false
        }
    }

    fun isWirelessAdbEnabled(context: Context): Boolean {
        return try {
            Settings.Global.getInt(
                context.applicationContext.contentResolver,
                SETTING_ADB_WIFI_ENABLED,
                0
            ) > 0
        } catch (_: Throwable) {
            false
        }
    }

    fun setWirelessAdbEnabled(context: Context, enabled: Boolean): Result<Unit> {
        return try {
            val wrote = Settings.Global.putInt(
                context.applicationContext.contentResolver,
                SETTING_ADB_WIFI_ENABLED,
                if (enabled) 1 else 0
            )
            if (wrote) {
                Result.success(Unit)
            } else {
                Result.failure(IllegalStateException("写入 adb_wifi_enabled 失败"))
            }
        } catch (e: SecurityException) {
            Result.failure(SecurityException("未授予 WRITE_SECURE_SETTINGS", e))
        } catch (e: Throwable) {
            Result.failure(e)
        }
    }

    /**
     * Quick TCP probe: is something actually listening on [host]:[port]?
     * Used to reject stale mDNS records after adbd restarts on a new random port.
     */
    fun isPortReachable(host: String, port: Int, timeoutMs: Int = 700): Boolean {
        if (host.isBlank() || port !in 1..65535) return false
        return try {
            Socket().use { socket ->
                socket.connect(InetSocketAddress(host, port), timeoutMs.coerceAtLeast(50))
                true
            }
        } catch (_: Throwable) {
            false
        }
    }

    fun grantCommand(pkg: String): String =
        "adb shell pm grant $pkg android.permission.WRITE_SECURE_SETTINGS"

    fun wifiIpAddress(context: Context): String? {
        return try {
            val appContext = context.applicationContext
            val cm = appContext.getSystemService(ConnectivityManager::class.java) ?: return null
            val wifiNetwork = findWifiNetwork(cm) ?: return null
            val addresses = cm.getLinkProperties(wifiNetwork)
                ?.linkAddresses
                ?.mapNotNull { it.address }
                .orEmpty()
            selectWifiIpv4(addresses)
        } catch (_: Throwable) {
            null
        }
    }

    fun wifiSsid(context: Context): String? {
        return try {
            val appContext = context.applicationContext
            val cm = appContext.getSystemService(ConnectivityManager::class.java)
            if (cm != null && Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                val wifiNetwork = findWifiNetwork(cm)
                val transportInfo = wifiNetwork?.let { cm.getNetworkCapabilities(it)?.transportInfo }
                if (transportInfo is WifiInfo) {
                    val normalized = normalizeSsid(transportInfo.ssid)
                    if (normalized != null) {
                        return normalized
                    }
                }
            }
            val wm = appContext.getSystemService(WifiManager::class.java) ?: return null
            @Suppress("DEPRECATION")
            normalizeSsid(wm.connectionInfo?.ssid)
        } catch (_: Throwable) {
            null
        }
    }

    internal fun selectWifiIpv4(addresses: List<InetAddress>): String? {
        val ipv4 = addresses.filterIsInstance<Inet4Address>()
            .filter { !it.isLoopbackAddress && !it.isMulticastAddress }
        val preferred = ipv4.firstOrNull { !it.isLinkLocalAddress } ?: ipv4.firstOrNull()
        return preferred?.hostAddress
    }

    internal fun normalizeSsid(rawSsid: String?): String? {
        val trimmed = rawSsid?.trim() ?: return null
        if (trimmed.isEmpty()) return null
        val unquoted = if (trimmed.length >= 2 && trimmed.startsWith("\"") && trimmed.endsWith("\"")) {
            trimmed.substring(1, trimmed.length - 1).trim()
        } else {
            trimmed
        }
        if (unquoted.isEmpty()) return null
        if (unquoted.equals("<unknown ssid>", ignoreCase = true) || unquoted == "0x") {
            return null
        }
        return unquoted
    }

    @SuppressLint("MissingPermission")
    private fun findWifiNetwork(cm: ConnectivityManager): Network? {
        val active = cm.activeNetwork
        if (active != null) {
            val activeCaps = cm.getNetworkCapabilities(active)
            if (activeCaps != null &&
                activeCaps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) &&
                !activeCaps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
            ) {
                return active
            }
        }

        @Suppress("DEPRECATION")
        val all = cm.allNetworks
        var vpnFallback: Network? = null
        for (net in all) {
            val caps = cm.getNetworkCapabilities(net) ?: continue
            if (!caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) continue
            if (!caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) {
                return net
            }
            if (vpnFallback == null) {
                vpnFallback = net
            }
        }
        return vpnFallback
    }
}
