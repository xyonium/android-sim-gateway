package com.eligw.simgateway.service

import android.app.ForegroundServiceStartNotAllowedException
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Build
import com.eligw.simgateway.config.GatewayPrefs

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        val action = intent?.action ?: return
        val isBoot = action == Intent.ACTION_BOOT_COMPLETED ||
            action == "android.intent.action.QUICKBOOT_POWERON"
        val isPackageReplaced = action == Intent.ACTION_MY_PACKAGE_REPLACED
        if (!isBoot && !isPackageReplaced) {
            return
        }
        val prefs = GatewayPrefs(context)
        val shouldStart = when {
            isPackageReplaced -> prefs.serviceDesiredRunning && prefs.wsUrl.isNotBlank()
            else -> (prefs.autoStartOnBoot || prefs.serviceDesiredRunning) && prefs.wsUrl.isNotBlank()
        }
        if (shouldStart) {
            val tag = if (isPackageReplaced) "MY_PACKAGE_REPLACED" else "BOOT_COMPLETED"
            GatewayEventBus.log("$tag: auto-starting GatewayService")
            try {
                GatewayService.start(context)
            } catch (e: Exception) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                    e is ForegroundServiceStartNotAllowedException
                ) {
                    GatewayEventBus.log("$tag: FGS start blocked by system (${e.message}); open app or exempt battery optimization")
                } else {
                    GatewayEventBus.log("$tag: failed to start GatewayService (${e.javaClass.simpleName}: ${e.message})")
                }
            }
        }
    }
}
