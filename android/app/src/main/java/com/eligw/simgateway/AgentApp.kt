package com.eligw.simgateway

import android.app.Application
import android.app.NotificationChannel
import android.app.NotificationManager
import android.os.Build
import com.eligw.simgateway.call.CallStateTracker
import com.eligw.simgateway.euicc.EuiccManager
import com.eligw.simgateway.sms.SmsOutbox
import com.eligw.simgateway.sms.SubIdSlotHistory

class AgentApp : Application() {

    val euiccManager: EuiccManager by lazy { EuiccManager(this) }
    val smsOutbox: SmsOutbox by lazy { SmsOutbox.getInstance(this) }
    val subIdSlotHistory: SubIdSlotHistory by lazy { SubIdSlotHistory.getInstance(this) }
    val callStateTracker: CallStateTracker by lazy { CallStateTracker() }

    override fun onCreate() {
        super.onCreate()
        createNotificationChannel()
    }

    private fun createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val channel = NotificationChannel(
                CHANNEL_GATEWAY,
                getString(R.string.notification_channel_name),
                NotificationManager.IMPORTANCE_LOW
            ).apply {
                description = getString(R.string.notification_channel_desc)
                setShowBadge(false)
            }
            val nm = getSystemService(NotificationManager::class.java)
            nm?.createNotificationChannel(channel)
        }
    }

    companion object {
        const val CHANNEL_GATEWAY = "gateway_service"
    }
}
