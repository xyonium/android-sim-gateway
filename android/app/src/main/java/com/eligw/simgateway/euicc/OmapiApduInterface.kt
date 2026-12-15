package com.eligw.simgateway.euicc

import android.os.Build
import android.se.omapi.Channel
import android.se.omapi.Reader
import android.se.omapi.SEService
import android.se.omapi.Session
import android.util.Log
import net.typeblog.lpac_jni.ApduInterface
import java.util.concurrent.atomic.AtomicInteger

@Suppress("DEPRECATION")
fun SEService.getUiccReaderForSlot(slotIndex: Int): Reader? {
    val slotNumber = slotIndex + 1
    return if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
        try {
            getUiccReader(slotNumber)
        } catch (_: IllegalArgumentException) {
            null
        }
    } else {
        readers.firstOrNull {
            it.name == "SIM$slotNumber" || (slotNumber == 1 && it.name == "SIM")
        }
    }
}

class OmapiApduInterface(
    private val service: SEService,
    private val slotIndex: Int,
    private val verboseLogging: Boolean = false
) : ApduInterface {

    private var session: Session? = null
    private val nextHandle = AtomicInteger(0)
    private val channels = mutableMapOf<Int, Channel>()

    override val valid: Boolean
        get() = service.isConnected && session?.let { !it.isClosed } == true

    override fun connect() {
        val reader = service.getUiccReaderForSlot(slotIndex)
            ?: throw IllegalStateException("OMAPI UICC reader missing for slot $slotIndex")
        if (!reader.isSecureElementPresent) {
            throw IllegalStateException("No SIM/secure element present in slot $slotIndex")
        }
        session = reader.openSession()
    }

    override fun disconnect() {
        val openChannels = synchronized(channels) {
            val copy = channels.values.toList()
            channels.clear()
            copy
        }
        for (ch in openChannels) {
            try {
                if (ch.isOpen) ch.close()
            } catch (_: Exception) {
            }
        }
        try {
            session?.close()
        } catch (_: Exception) {
        } finally {
            session = null
        }
    }

    override fun logicalChannelOpen(aid: ByteArray): Int {
        val s = session ?: throw IllegalStateException("OMAPI session is not connected")
        val channel = s.openLogicalChannel(aid)
            ?: throw IllegalStateException("Failed to open logical channel (${EstkAidDiscovery.encodeHex(aid)})")
        val handle = nextHandle.incrementAndGet()
        synchronized(channels) {
            channels[handle] = channel
        }
        return handle
    }

    override fun logicalChannelClose(handle: Int) {
        val channel = synchronized(channels) { channels.remove(handle) } ?: return
        try {
            if (channel.isOpen) channel.close()
        } catch (e: IllegalArgumentException) {
            Log.w(TAG, "Logical channel already closed by modem: ${e.message}")
        } catch (e: Exception) {
            Log.w(TAG, "Failed closing logical channel: ${e.message}")
        }
    }

    override fun transmit(handle: Int, tx: ByteArray): ByteArray {
        val channel = synchronized(channels) { channels[handle] }
            ?: throw IllegalStateException("Invalid logical channel handle $handle")
        if (verboseLogging) {
            Log.d(TAG, "APDU TX: ${EstkAidDiscovery.encodeHex(tx)}")
        }
        for (attempt in 0..MAX_CHECKSUM_RETRIES) {
            val res = channel.transmit(tx)
            if (verboseLogging) {
                Log.d(TAG, "APDU RX: ${EstkAidDiscovery.encodeHex(res)}")
            }
            if (res.size == 2 && res[0] == 0x66.toByte() && res[1] == 0x01.toByte()) {
                Log.d(TAG, "Checksum error 0x6601, retrying ($attempt/$MAX_CHECKSUM_RETRIES)")
                continue
            }
            return res
        }
        throw IllegalStateException("APDU retransmit attempts exhausted after repeated 0x6601 checksum errors")
    }

    companion object {
        private const val TAG = "OmapiApduInterface"
        private const val MAX_CHECKSUM_RETRIES = 10
    }
}
