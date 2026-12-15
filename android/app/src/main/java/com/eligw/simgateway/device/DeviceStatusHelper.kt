package com.eligw.simgateway.device

import android.Manifest
import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.os.BatteryManager
import android.os.Build
import android.provider.Settings
import android.telephony.AccessNetworkConstants
import android.telephony.NetworkRegistrationInfo
import android.telephony.ServiceState
import android.telephony.SubscriptionInfo
import android.telephony.SubscriptionManager
import android.telephony.TelephonyManager
import androidx.core.content.ContextCompat
import com.eligw.simgateway.BuildConfig
import com.eligw.simgateway.euicc.EuiccManager
import com.eligw.simgateway.protocol.AdbWifiState
import com.eligw.simgateway.protocol.HelloInfo
import com.eligw.simgateway.protocol.SlotInfo
import com.eligw.simgateway.protocol.StatusSnapshot
import com.eligw.simgateway.sms.SubIdSlotHistory
import java.security.MessageDigest

class DeviceStatusHelper(
    private val context: Context,
    private val euiccManager: EuiccManager? = null
) {

    private val appContext = context.applicationContext

    fun getSigningSha1(): String {
        return try {
            val pkgInfo = appContext.packageManager.getPackageInfo(
                appContext.packageName,
                PackageManager.GET_SIGNING_CERTIFICATES
            )
            val signingInfo = pkgInfo.signingInfo
            val signatures = signingInfo?.apkContentsSigners
                ?: signingInfo?.signingCertificateHistory
            val cert = signatures?.firstOrNull() ?: return ""
            val digest = MessageDigest.getInstance("SHA-1").digest(cert.toByteArray())
            DeviceStatusMapping.formatSha1Hex(digest)
        } catch (_: Exception) {
            ""
        }
    }

    @SuppressLint("HardwareIds")
    fun getDeviceId(): String {
        val raw = try {
            Settings.Secure.getString(appContext.contentResolver, Settings.Secure.ANDROID_ID)
        } catch (_: Exception) {
            null
        }
        return raw?.take(8)?.ifBlank { null } ?: Build.MODEL.take(12)
    }

    fun getMarketName(): String {
        val candidates = listOfNotNull(
            getSystemProperty("ro.product.marketname"),
            getSystemProperty("ro.product.vendor.marketname"),
            runCatching {
                Settings.Global.getString(appContext.contentResolver, Settings.Global.DEVICE_NAME)
            }.getOrNull()
        )
        return candidates.firstOrNull { it.isNotBlank() }
            ?: "${Build.BRAND.uppercase()} ${Build.MODEL}"
    }

    fun getBatteryInfo(): Pair<Int, Boolean> {
        val sticky = try {
            appContext.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        } catch (_: Exception) {
            null
        }
        if (sticky != null) {
            val level = sticky.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
            val scale = sticky.getIntExtra(BatteryManager.EXTRA_SCALE, 100).coerceAtLeast(1)
            val status = sticky.getIntExtra(BatteryManager.EXTRA_STATUS, -1)
            val pct = if (level >= 0) ((level * 100) / scale).coerceIn(0, 100) else 0
            val charging = status == BatteryManager.BATTERY_STATUS_CHARGING ||
                status == BatteryManager.BATTERY_STATUS_FULL
            return pct to charging
        }
        val bm = appContext.getSystemService(BatteryManager::class.java)
        val pct = bm?.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)?.coerceIn(0, 100) ?: 0
        val charging = bm?.isCharging ?: false
        return pct to charging
    }

    fun getSlotSimState(slotIndex: Int): String {
        val tm = appContext.getSystemService(TelephonyManager::class.java) ?: return "UNKNOWN"
        return try {
            DeviceStatusMapping.mapSimState(tm.getSimState(slotIndex))
        } catch (_: Exception) {
            "UNKNOWN"
        }
    }

    @SuppressLint("MissingPermission")
    fun collectSlots(): List<SlotInfo> {
        val tm = appContext.getSystemService(TelephonyManager::class.java) ?: return emptyList()
        val sm = appContext.getSystemService(SubscriptionManager::class.java)

        val hasPhoneState = ContextCompat.checkSelfPermission(
            appContext,
            Manifest.permission.READ_PHONE_STATE
        ) == PackageManager.PERMISSION_GRANTED

        val activeSubs: List<SubscriptionInfo> = if (hasPhoneState && sm != null) {
            try {
                sm.activeSubscriptionInfoList ?: emptyList()
            } catch (_: SecurityException) {
                emptyList()
            }
        } else {
            emptyList()
        }

        if (activeSubs.isNotEmpty()) {
            SubIdSlotHistory.getInstance(appContext).recordAll(
                activeSubs.associate { it.subscriptionId to it.simSlotIndex }
            )
        }

        val modemCount = try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                tm.activeModemCount
            } else {
                @Suppress("DEPRECATION")
                tm.phoneCount
            }
        } catch (_: Exception) {
            1
        }
        val maxSubSlot = (activeSubs.maxOfOrNull { it.simSlotIndex } ?: -1) + 1
        val slotCount = maxOf(modemCount, maxSubSlot, 1).coerceAtMost(2)

        return (0 until slotCount).map { slotIdx ->
            val subInfo = activeSubs.firstOrNull { it.simSlotIndex == slotIdx }
            val subId = subInfo?.subscriptionId
            val simState = getSlotSimState(slotIdx)

            val subTm = if (subId != null) {
                try {
                    tm.createForSubscriptionId(subId)
                } catch (_: Exception) {
                    null
                }
            } else {
                null
            }

            val carrier = subInfo?.carrierName?.toString()?.takeIf { it.isNotBlank() }
                ?: runCatching { subTm?.simOperatorName?.takeIf { it.isNotBlank() } }.getOrNull()
            val iso = subInfo?.countryIso?.lowercase()?.takeIf { it.isNotBlank() }
                ?: runCatching { subTm?.simCountryIso?.lowercase()?.takeIf { it.isNotBlank() } }.getOrNull()
            val mccString = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                subInfo?.mccString
            } else {
                null
            }
            val mncString = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                subInfo?.mncString
            } else {
                null
            }
            val simOperator = runCatching { subTm?.simOperator }.getOrNull()
            val (mcc, mnc) = DeviceStatusMapping.parsePlmn(
                simOperator = simOperator,
                mccString = mccString,
                mncString = mncString
            )

            val networkResolution = if (hasPhoneState && subTm != null) {
                val dataType = runCatching { subTm.dataNetworkType }.getOrDefault(TelephonyManager.NETWORK_TYPE_UNKNOWN)
                val voiceType = runCatching { subTm.voiceNetworkType }.getOrDefault(TelephonyManager.NETWORK_TYPE_UNKNOWN)
                @Suppress("DEPRECATION")
                val serviceState = runCatching { subTm.serviceState }.getOrNull()
                val voiceRegState = serviceState?.state ?: ServiceState.STATE_OUT_OF_SERVICE
                val regInfos = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    serviceState?.networkRegistrationInfoList.orEmpty()
                } else {
                    emptyList()
                }
                val wlanCsRegistered = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    regInfos.any {
                        it.transportType == AccessNetworkConstants.TRANSPORT_TYPE_WLAN &&
                            it.isRegistered &&
                            (it.domain and NetworkRegistrationInfo.DOMAIN_CS) != 0
                    }
                } else {
                    false
                }
                val wlanIwlanRegistered = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    regInfos.any {
                        it.transportType == AccessNetworkConstants.TRANSPORT_TYPE_WLAN &&
                            it.isRegistered &&
                            it.accessNetworkTechnology == TelephonyManager.NETWORK_TYPE_IWLAN
                    }
                } else {
                    false
                }
                val wwanCsRegistered = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                    regInfos.any {
                        it.transportType == AccessNetworkConstants.TRANSPORT_TYPE_WWAN &&
                            it.isRegistered &&
                            (it.domain and NetworkRegistrationInfo.DOMAIN_CS) != 0
                    }
                } else {
                    false
                }
                DeviceStatusMapping.resolveNetworkStatus(
                    dataNetworkType = dataType,
                    voiceNetworkType = voiceType,
                    voiceRegState = voiceRegState,
                    wlanCsRegistered = wlanCsRegistered,
                    wlanIwlanRegistered = wlanIwlanRegistered,
                    wwanCsRegistered = wwanCsRegistered
                )
            } else {
                DeviceStatusMapping.NetworkResolution("UNKNOWN", false)
            }

            val hasOmapi = euiccManager?.hasOmapiReader(slotIdx) ?: false

            SlotInfo(
                slotIndex = slotIdx,
                subId = subId,
                simState = simState,
                carrier = carrier,
                iso = iso,
                networkType = networkResolution.networkType,
                isVoWifi = networkResolution.isVoWifi,
                hasOmapi = hasOmapi,
                mcc = mcc,
                mnc = mnc
            )
        }
    }

    fun collectStatusSnapshot(adbWifi: AdbWifiState? = null): StatusSnapshot {
        val (batteryPct, charging) = getBatteryInfo()
        return StatusSnapshot(
            batteryPct = batteryPct,
            charging = charging,
            slots = collectSlots(),
            signingSha1 = getSigningSha1().takeIf { it.isNotEmpty() },
            adbWifi = adbWifi
        )
    }

    fun collectHelloInfo(): HelloInfo {
        val (batteryPct, charging) = getBatteryInfo()
        return HelloInfo(
            deviceId = getDeviceId(),
            model = Build.MODEL,
            marketName = getMarketName(),
            androidVersion = Build.VERSION.RELEASE ?: Build.VERSION.SDK_INT.toString(),
            sdkInt = Build.VERSION.SDK_INT,
            appVersion = BuildConfig.VERSION_NAME,
            signingSha1 = getSigningSha1(),
            batteryPct = batteryPct,
            charging = charging,
            slots = collectSlots()
        )
    }

    private fun getSystemProperty(key: String): String? {
        return try {
            val proc = Runtime.getRuntime().exec(arrayOf("getprop", key))
            proc.inputStream.bufferedReader().use { it.readLine()?.trim() }?.takeIf { it.isNotEmpty() }
        } catch (_: Exception) {
            null
        }
    }
}
