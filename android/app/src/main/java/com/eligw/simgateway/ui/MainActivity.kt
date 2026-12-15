package com.eligw.simgateway.ui

import android.Manifest
import android.annotation.SuppressLint
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ComponentName
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.os.SystemClock
import android.provider.Settings
import android.view.View
import android.widget.Toast
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.lifecycleScope
import androidx.lifecycle.repeatOnLifecycle
import com.eligw.simgateway.AgentApp
import com.eligw.simgateway.BuildConfig
import com.eligw.simgateway.R
import com.eligw.simgateway.adb.AdbWifiDiscovery
import com.eligw.simgateway.adb.AdbWifiHelper
import com.eligw.simgateway.adb.AdbWifiWindow
import com.eligw.simgateway.config.GatewayPrefs
import com.eligw.simgateway.config.WebSocketUrlBuilder
import com.eligw.simgateway.databinding.ActivityMainBinding
import com.eligw.simgateway.device.DeviceStatusHelper
import com.eligw.simgateway.euicc.EuiccManager
import com.eligw.simgateway.protocol.AdbWifiState
import com.eligw.simgateway.protocol.GatewayCommandException
import com.eligw.simgateway.service.GatewayConnectionState
import com.eligw.simgateway.service.GatewayEventBus
import com.eligw.simgateway.service.GatewayService
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

class MainActivity : AppCompatActivity() {

    private lateinit var binding: ActivityMainBinding
    private lateinit var prefs: GatewayPrefs
    private lateinit var euiccManager: EuiccManager
    private lateinit var statusHelper: DeviceStatusHelper

    private var updatingSwitchProgrammatically = false
    private var togglingWirelessAdb = false

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { results ->
        val denied = results.filterValues { !it }.keys
        if (denied.isEmpty()) {
            GatewayEventBus.log("All requested permissions granted")
            Toast.makeText(this, "All permissions granted", Toast.LENGTH_SHORT).show()
        } else {
            GatewayEventBus.log("Denied permissions: ${denied.joinToString()}")
            Toast.makeText(this, "Missing: ${denied.joinToString { it.substringAfterLast('.') }}", Toast.LENGTH_LONG).show()
        }
        refreshPermissionStatus()
        refreshSimSummary()
        GatewayService.refreshWatchersIfRunning(this)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)

        ViewCompat.setOnApplyWindowInsetsListener(binding.root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars())
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            insets
        }

        prefs = GatewayPrefs(this)
        euiccManager = (application as AgentApp).euiccManager
        statusHelper = DeviceStatusHelper(this, euiccManager)

        setupHeaderAndSha1()
        setupInputsAndButtons()
        observeEventBus()
    }

    override fun onResume() {
        super.onResume()
        refreshPermissionStatus()
        refreshPowerStatus()
        refreshAdbWifiStatus()
        refreshSimSummary()
    }

    private fun setupHeaderAndSha1() {
        val sha1 = statusHelper.getSigningSha1()
        binding.tvSha1.text = sha1.ifEmpty { "(Unable to read APK SHA-1)" }
        binding.tvDeviceHeader.text =
            "${Build.MODEL} (${statusHelper.getMarketName()}) • Android ${Build.VERSION.RELEASE} (SDK ${Build.VERSION.SDK_INT}) • v${BuildConfig.VERSION_NAME}"

        binding.btnCopySha1.setOnClickListener {
            if (sha1.isNotEmpty()) {
                val cm = getSystemService(ClipboardManager::class.java)
                cm?.setPrimaryClip(ClipData.newPlainText("APK Signing SHA-1", sha1))
                Toast.makeText(this, "Copied SHA-1: $sha1", Toast.LENGTH_SHORT).show()
                GatewayEventBus.log("Copied signing SHA-1 to clipboard")
            }
        }
    }

    private fun setupInputsAndButtons() {
        binding.etWsUrl.setText(prefs.wsUrl)
        binding.etToken.setText(prefs.agentToken)
        binding.switchAutoStart.isChecked = prefs.autoStartOnBoot

        binding.switchAutoStart.setOnCheckedChangeListener { _, isChecked ->
            prefs.autoStartOnBoot = isChecked
        }

        binding.btnGrantPermissions.setOnClickListener {
            requestMissingPermissions()
        }

        binding.btnRefreshStatus.setOnClickListener {
            refreshSimSummary()
        }

        binding.btnTestOmapi.setOnClickListener {
            runLocalOmapiSelfTest()
        }

        binding.btnClearLog.setOnClickListener {
            GatewayEventBus.clearLogs()
        }

        binding.btnSaveReconnect.setOnClickListener {
            val target = saveDraftConfig() ?: return@setOnClickListener
            GatewayEventBus.log("Saved settings -> ${target.redactedUrl}; reconnecting")
            Toast.makeText(this, "Saved & reconnecting...", Toast.LENGTH_SHORT).show()
            GatewayService.reconnect(this)
        }

        binding.btnIgnoreBatteryOpt.setOnClickListener {
            openBatteryOptimizationSettings()
        }

        binding.btnHyperOsSettings.setOnClickListener {
            openHyperOsBackgroundSettings()
        }

        binding.btnInfoSha1.setOnClickListener {
            com.google.android.material.dialog.MaterialAlertDialogBuilder(this)
                .setTitle(R.string.info_sha1_title)
                .setMessage(R.string.info_sha1_message)
                .setPositiveButton(android.R.string.ok, null)
                .show()
        }

        binding.btnInfoPower.setOnClickListener {
            com.google.android.material.dialog.MaterialAlertDialogBuilder(this)
                .setTitle(R.string.info_power_title)
                .setMessage(R.string.info_power_message)
                .setPositiveButton(android.R.string.ok, null)
                .show()
        }

        binding.btnCopyAdbGrantCmd.setOnClickListener {
            val cmd = AdbWifiHelper.grantCommand(packageName)
            val cm = getSystemService(ClipboardManager::class.java)
            cm?.setPrimaryClip(ClipData.newPlainText("ADB Grant Command", cmd))
            Toast.makeText(this, "已复制授权命令", Toast.LENGTH_SHORT).show()
            GatewayEventBus.log("Copied ADB grant command to clipboard")
        }

        binding.btnToggleWirelessAdb.setOnClickListener {
            toggleWirelessAdbFromUi()
        }

        binding.switchGatewayService.setOnCheckedChangeListener { _, isChecked ->
            if (updatingSwitchProgrammatically) return@setOnCheckedChangeListener
            if (isChecked) {
                val target = saveDraftConfig()
                if (target == null) {
                    updatingSwitchProgrammatically = true
                    binding.switchGatewayService.isChecked = false
                    updatingSwitchProgrammatically = false
                    return@setOnCheckedChangeListener
                }
                GatewayEventBus.log("Starting GatewayService -> ${target.redactedUrl}")
                GatewayService.start(this)
            } else {
                GatewayEventBus.log("Stopping GatewayService")
                GatewayService.stop(this)
            }
        }
    }

    private fun saveDraftConfig(): WebSocketUrlBuilder.ConnectTarget? {
        val draftUrl = binding.etWsUrl.text?.toString()?.trim().orEmpty()
            .ifEmpty { GatewayPrefs.DEFAULT_WS_URL }
        val draftToken = binding.etToken.text?.toString()?.trim().orEmpty()
        val target = try {
            WebSocketUrlBuilder.build(draftUrl, draftToken)
        } catch (e: Exception) {
            val msg = "Invalid WebSocket URL: ${e.message}"
            Toast.makeText(this, msg, Toast.LENGTH_LONG).show()
            GatewayEventBus.log(msg)
            return null
        }
        prefs.wsUrl = draftUrl
        prefs.agentToken = draftToken
        return target
    }

    @SuppressLint("BatteryLife")
    private fun openBatteryOptimizationSettings() {
        val pkgUri = Uri.parse("package:$packageName")
        val candidates = listOf(
            Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, pkgUri),
            Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS),
            Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, pkgUri)
        )
        launchFirstResolvableIntent(candidates, "Unable to open battery optimization settings")
    }

    private fun openHyperOsBackgroundSettings() {
        val appLabel = getString(R.string.app_name)
        val autostartIntent = Intent().apply {
            component = ComponentName(
                "com.miui.securitycenter",
                "com.miui.permcenter.autostart.AutoStartManagementActivity"
            )
            putExtra("package_name", packageName)
            putExtra("package_label", appLabel)
        }
        val powerkeeperIntent = Intent().apply {
            component = ComponentName(
                "com.miui.powerkeeper",
                "com.miui.powerkeeper.ui.HiddenAppsConfigActivity"
            )
            putExtra("package_name", packageName)
            putExtra("package_label", appLabel)
        }
        val appDetailsIntent = Intent(
            Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
            Uri.parse("package:$packageName")
        )
        launchFirstResolvableIntent(
            listOf(autostartIntent, powerkeeperIntent, appDetailsIntent),
            "Unable to open HyperOS / app settings"
        )
    }

    private fun launchFirstResolvableIntent(intents: List<Intent>, errorMessage: String) {
        for (intent in intents) {
            if (intent.resolveActivity(packageManager) == null) continue
            try {
                startActivity(intent)
                return
            } catch (_: Exception) {
                // Try next fallback
            }
        }
        Toast.makeText(this, errorMessage, Toast.LENGTH_SHORT).show()
    }

    private fun observeEventBus() {
        lifecycleScope.launch {
            repeatOnLifecycle(Lifecycle.State.STARTED) {
                launch {
                    GatewayEventBus.connectionState.collect { state ->
                        updateConnectionBadge(state)
                        val shouldBeChecked = state != GatewayConnectionState.STOPPED
                        if (binding.switchGatewayService.isChecked != shouldBeChecked) {
                            updatingSwitchProgrammatically = true
                            binding.switchGatewayService.isChecked = shouldBeChecked
                            updatingSwitchProgrammatically = false
                        }
                        refreshPowerStatus()
                    }
                }
                launch {
                    GatewayEventBus.connectionDetail.collect { detail ->
                        binding.tvConnectionStatus.text = detail
                    }
                }
                launch {
                    GatewayEventBus.wakeLockHeld.collect {
                        refreshPowerStatus()
                    }
                }
                launch {
                    GatewayEventBus.lastPongElapsed.collect {
                        refreshPowerStatus()
                    }
                }
                launch {
                    while (isActive) {
                        refreshPowerStatus()
                        refreshAdbWifiStatus()
                        delay(1_000L)
                    }
                }
                launch {
                    GatewayEventBus.logs.collect { lines ->
                        binding.tvEventLog.text = lines.joinToString("\n")
                        binding.scrollLog.post {
                            binding.scrollLog.fullScroll(View.FOCUS_DOWN)
                        }
                    }
                }
                launch {
                    GatewayEventBus.adbWifiState.collect { state ->
                        togglingWirelessAdb = false
                        refreshAdbWifiStatus(state)
                    }
                }
            }
        }
    }

    private fun refreshPowerStatus() {
        val pm = getSystemService(PowerManager::class.java)
        val batteryExempt = pm?.isIgnoringBatteryOptimizations(packageName) == true
        val exemptText = if (batteryExempt) "YES" else "NO — lockscreen may disconnect!"

        val wakeHeld = GatewayEventBus.wakeLockHeld.value
        val wakeText = if (wakeHeld) "HELD" else "OFF"

        val state = GatewayEventBus.connectionState.value
        val lastPongElapsed = GatewayEventBus.lastPongElapsed.value
        val lastPongWall = GatewayEventBus.lastPongWallMs.value
        val pongText = when {
            state == GatewayConnectionState.STOPPED -> "-"
            lastPongElapsed <= 0L -> "awaiting..."
            else -> {
                val ageSec = ((SystemClock.elapsedRealtime() - lastPongElapsed).coerceAtLeast(0L)) / 1000L
                val wallStr = SimpleDateFormat("HH:mm:ss", Locale.US).format(Date(lastPongWall))
                if (ageSec > 45L) {
                    "STALE (${ageSec}s ago @ $wallStr)"
                } else {
                    "${ageSec}s ago ($wallStr)"
                }
            }
        }

        binding.tvPowerStatus.text =
            "Battery Opt Exempt: $exemptText\nWakeLock: $wakeText  |  Last pong: $pongText"
    }

    private fun updateConnectionBadge(state: GatewayConnectionState) {
        when (state) {
            GatewayConnectionState.CONNECTED -> {
                binding.tvConnectionBadge.text = "CONNECTED"
                binding.tvConnectionBadge.setBackgroundColor(Color.parseColor("#D1FAE5"))
                binding.tvConnectionBadge.setTextColor(Color.parseColor("#065F46"))
            }
            GatewayConnectionState.CONNECTING, GatewayConnectionState.RECONNECTING -> {
                binding.tvConnectionBadge.text = state.name
                binding.tvConnectionBadge.setBackgroundColor(Color.parseColor("#FEF3C7"))
                binding.tvConnectionBadge.setTextColor(Color.parseColor("#92400E"))
            }
            GatewayConnectionState.AUTH_FAILED -> {
                binding.tvConnectionBadge.text = "AUTH ERR"
                binding.tvConnectionBadge.setBackgroundColor(Color.parseColor("#FEE2E2"))
                binding.tvConnectionBadge.setTextColor(Color.parseColor("#991B1B"))
            }
            GatewayConnectionState.STOPPED -> {
                binding.tvConnectionBadge.text = "STOPPED"
                binding.tvConnectionBadge.setBackgroundColor(Color.parseColor("#E5E7EB"))
                binding.tvConnectionBadge.setTextColor(Color.parseColor("#374151"))
            }
        }
    }

    private fun requiredPermissions(): List<String> {
        val list = mutableListOf(
            Manifest.permission.READ_PHONE_STATE,
            Manifest.permission.READ_CALL_LOG,
            Manifest.permission.CALL_PHONE,
            Manifest.permission.ANSWER_PHONE_CALLS,
            Manifest.permission.RECEIVE_SMS,
            Manifest.permission.READ_SMS,
            Manifest.permission.SEND_SMS
        )
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            list.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        return list
    }

    private fun requestMissingPermissions() {
        val missing = requiredPermissions().filter {
            ContextCompat.checkSelfPermission(this, it) != PackageManager.PERMISSION_GRANTED
        }
        if (missing.isEmpty()) {
            Toast.makeText(this, "All required permissions already granted", Toast.LENGTH_SHORT).show()
            refreshPermissionStatus()
        } else {
            permissionLauncher.launch(missing.toTypedArray())
        }
    }

    private fun refreshPermissionStatus() {
        val statuses = requiredPermissions().map { perm ->
            val shortName = perm.substringAfterLast('.')
            val granted = ContextCompat.checkSelfPermission(this, perm) == PackageManager.PERMISSION_GRANTED
            if (granted) "$shortName: ✓" else "$shortName: ✗"
        }
        binding.tvPermStatus.text = statuses.joinToString("  |  ")
    }

    private fun toggleWirelessAdbFromUi() {
        val granted = AdbWifiHelper.isSecureSettingsGranted(this)
        if (!granted) {
            Toast.makeText(this, "未授予 WRITE_SECURE_SETTINGS", Toast.LENGTH_SHORT).show()
            refreshAdbWifiStatus()
            return
        }
        val targetEnabled = !AdbWifiHelper.isWirelessAdbEnabled(this)
        togglingWirelessAdb = true
        binding.btnToggleWirelessAdb.isEnabled = false

        if (GatewayService.setWirelessAdbFromUiIfRunning(this, targetEnabled)) {
            GatewayEventBus.log(
                "Requested wireless ADB ${if (targetEnabled) "enable (manual)" else "disable"} via GatewayService"
            )
            lifecycleScope.launch {
                delay(if (targetEnabled) 10_000L else 1_500L)
                if (togglingWirelessAdb) {
                    togglingWirelessAdb = false
                    refreshAdbWifiStatus()
                }
            }
            return
        }

        prefs.adbWifiWindowExpiryMs = 0L
        lifecycleScope.launch {
            try {
                val result = withContext(Dispatchers.IO) {
                    AdbWifiHelper.setWirelessAdbEnabled(this@MainActivity, targetEnabled)
                }
                if (result.isFailure) {
                    val msg = result.exceptionOrNull()?.message ?: "操作失败"
                    Toast.makeText(this@MainActivity, msg, Toast.LENGTH_LONG).show()
                    GatewayEventBus.log("Toggle wireless ADB failed: $msg")
                    return@launch
                }

                GatewayEventBus.log("Wireless ADB ${if (targetEnabled) "enabled (manual)" else "disabled"} from UI")
                val grantCmd = AdbWifiHelper.grantCommand(packageName)
                val ip = withContext(Dispatchers.IO) { AdbWifiHelper.wifiIpAddress(this@MainActivity) }
                val ssid = withContext(Dispatchers.IO) { AdbWifiHelper.wifiSsid(this@MainActivity) }
                GatewayEventBus.setAdbWifiState(
                    AdbWifiState(
                        granted = true,
                        enabled = targetEnabled,
                        ip = ip,
                        port = null,
                        ssid = ssid,
                        updatedAt = System.currentTimeMillis(),
                        reason = if (targetEnabled) "端口发现中..." else null,
                        grantCommand = grantCmd,
                        windowRemainingSecs = 0
                    )
                )
                refreshAdbWifiStatus()

                if (targetEnabled && ip != null) {
                    val endpoint = withContext(Dispatchers.IO) {
                        delay(2_000L)
                        AdbWifiDiscovery.discoverWithRetry(this@MainActivity, attempts = 4, delayMs = 1_500L)
                    }
                    val stillEnabled = AdbWifiHelper.isWirelessAdbEnabled(this@MainActivity)
                    GatewayEventBus.setAdbWifiState(
                        AdbWifiState(
                            granted = true,
                            enabled = stillEnabled,
                            ip = endpoint?.ip ?: AdbWifiHelper.wifiIpAddress(this@MainActivity),
                            port = if (stillEnabled) endpoint?.port else null,
                            ssid = AdbWifiHelper.wifiSsid(this@MainActivity),
                            updatedAt = System.currentTimeMillis(),
                            reason = if (endpoint == null && stillEnabled) "mDNS 端口发现超时" else null,
                            grantCommand = grantCmd,
                            windowRemainingSecs = 0
                        )
                    )
                }
            } finally {
                togglingWirelessAdb = false
                refreshAdbWifiStatus()
            }
        }
    }

    private fun refreshAdbWifiStatus(busState: AdbWifiState? = GatewayEventBus.adbWifiState.value) {
        val granted = AdbWifiHelper.isSecureSettingsGranted(this)
        val enabled = AdbWifiHelper.isWirelessAdbEnabled(this)
        val ip = AdbWifiHelper.wifiIpAddress(this)
        val ssid = AdbWifiHelper.wifiSsid(this)
        val port = if (enabled && ip != null && ip == busState?.ip) busState.port else null
        val remainingSecs = AdbWifiWindow.remainingSeconds(
            prefs.adbWifiWindowExpiryMs,
            System.currentTimeMillis()
        )
        val windowText = when {
            remainingSecs > 0 ->
                getString(R.string.adb_wifi_window_active, AdbWifiWindow.formatCountdown(remainingSecs))
            enabled ->
                getString(R.string.adb_wifi_window_manual)
            else ->
                getString(R.string.adb_wifi_window_closed)
        }

        val endpointText = when {
            !enabled -> "-"
            ip != null && port != null -> "$ip:$port"
            ip != null -> "$ip (等待/未发现端口)"
            else -> "Wi-Fi 未连接"
        }

        val summary = buildString {
            appendLine("WRITE_SECURE_SETTINGS: ${if (granted) "已授权 ✓" else "未授权 ✗"}")
            appendLine("无线调试: ${if (enabled) "已开启" else "已关闭"}")
            appendLine(windowText)
            append("地址: $endpointText")
            if (!ssid.isNullOrEmpty()) {
                append(" ($ssid)")
            }
            val reason = busState?.reason
            if (!reason.isNullOrBlank() && port == null) {
                appendLine()
                append("状态: $reason")
            }
        }

        binding.tvAdbWifiStatus.text = summary
        binding.btnToggleWirelessAdb.isEnabled = granted && !togglingWirelessAdb
        binding.btnToggleWirelessAdb.setText(
            if (enabled) R.string.disable_wireless_adb else R.string.enable_wireless_adb
        )
    }

    private fun refreshSimSummary() {
        lifecycleScope.launch {
            val summary = withContext(Dispatchers.IO) {
                euiccManager.ensureOmapiReadyForStatus()
                val (batt, charging) = statusHelper.getBatteryInfo()
                val slots = statusHelper.collectSlots()
                buildString {
                    appendLine("Battery: $batt% (${if (charging) "charging" else "discharging"})")
                    for (slot in slots) {
                        val plmnPart = if (!slot.mcc.isNullOrEmpty() && !slot.mnc.isNullOrEmpty()) {
                            ", ${slot.mcc}-${slot.mnc}"
                        } else {
                            ""
                        }
                        append(
                            "SIM${slot.slotIndex + 1}: state=${slot.simState}, subId=${slot.subId ?: "-"}, " +
                                "carrier=${slot.carrier ?: "-"} (${slot.iso ?: "-"}$plmnPart), " +
                                "net=${slot.networkType}${if (slot.isVoWifi) " [VoWiFi]" else ""}, " +
                                "OMAPI=${slot.hasOmapi}"
                        )
                        appendLine()
                    }
                }.trimEnd()
            }
            binding.tvSimSummary.text = summary
        }
    }

    private fun runLocalOmapiSelfTest() {
        binding.btnTestOmapi.isEnabled = false
        binding.tvOmapiResult.text = "Probing OMAPI readers and ESTKme SE0/SE1..."
        GatewayEventBus.log("Running local OMAPI / ESTKme self-test...")

        lifecycleScope.launch {
            val report = withContext(Dispatchers.IO) {
                euiccManager.ensureOmapiReadyForStatus()
                val slots = statusHelper.collectSlots()
                val slotIndices = if (slots.isEmpty()) listOf(0) else slots.map { it.slotIndex }

                buildString {
                    for (slotIdx in slotIndices) {
                        appendLine("=== SIM${slotIdx + 1} (slot_index=$slotIdx) ===")
                        try {
                            val res = euiccManager.listProfiles(slotIdx)
                            appendLine("is_estk_dual_se: ${res.isEstkDualSe}")
                            for (se in res.ses) {
                                appendLine("  SE${se.seIndex} | AID=${se.isdrAid}")
                                appendLine("  EID: ${se.eid}")
                                if (se.profiles.isEmpty()) {
                                    appendLine("  (0 profiles)")
                                } else {
                                    for (p in se.profiles) {
                                        val label = listOfNotNull(p.nickname, p.profileName, p.providerName)
                                            .firstOrNull().orEmpty()
                                        appendLine("  • [${p.state.uppercase()}] ${p.iccid} | $label (${p.profileClass})")
                                    }
                                }
                            }
                            GatewayEventBus.log(
                                "Local OMAPI SIM${slotIdx + 1}: OK (dualSE=${res.isEstkDualSe}, ses=${res.ses.size})"
                            )
                        } catch (e: GatewayCommandException) {
                            appendLine("ERROR [${e.code}]: ${e.message}")
                            GatewayEventBus.log("Local OMAPI SIM${slotIdx + 1}: ERR [${e.code}] ${e.message}")
                        } catch (e: Exception) {
                            appendLine("ERROR [${e.javaClass.simpleName}]: ${e.message}")
                            GatewayEventBus.log("Local OMAPI SIM${slotIdx + 1}: ${e.javaClass.simpleName}: ${e.message}")
                        }
                        appendLine()
                    }
                }.trimEnd()
            }
            binding.tvOmapiResult.text = report
            binding.btnTestOmapi.isEnabled = true
            refreshSimSummary()
        }
    }
}
