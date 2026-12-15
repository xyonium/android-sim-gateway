package com.eligw.simgateway.sms

import android.content.Context
import com.eligw.simgateway.protocol.SmsReceivedEvent
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.charset.StandardCharsets
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption

class SmsOutbox(
    private val file: File,
    private val maxItems: Int = DEFAULT_MAX_ITEMS
) {
    private val lock = Any()
    private val queue = ArrayList<SmsReceivedEvent>()

    init {
        loadFromDisk()
    }

    fun enqueue(event: SmsReceivedEvent) {
        synchronized(lock) {
            while (queue.size >= maxItems) {
                queue.removeAt(0)
            }
            queue.add(event)
            persistLocked()
        }
    }

    fun peekFirst(): SmsReceivedEvent? = synchronized(lock) {
        queue.firstOrNull()
    }

    fun removeFirstIfMatches(event: SmsReceivedEvent): Boolean = synchronized(lock) {
        val first = queue.firstOrNull()
        if (first == event) {
            queue.removeAt(0)
            persistLocked()
            return true
        }
        val idx = queue.indexOf(event)
        if (idx >= 0) {
            queue.removeAt(idx)
            persistLocked()
            return true
        }
        false
    }

    fun snapshot(): List<SmsReceivedEvent> = synchronized(lock) {
        queue.toList()
    }

    fun size(): Int = synchronized(lock) {
        queue.size
    }

    fun clear() {
        synchronized(lock) {
            queue.clear()
            persistLocked()
        }
    }

    private fun loadFromDisk() {
        synchronized(lock) {
            queue.clear()
            if (!file.exists()) return
            try {
                val raw = file.readText(StandardCharsets.UTF_8).trim()
                if (raw.isEmpty()) return
                val arr = JSONArray(raw)
                val startIdx = (arr.length() - maxItems).coerceAtLeast(0)
                for (i in startIdx until arr.length()) {
                    val obj = arr.optJSONObject(i) ?: continue
                    val address = obj.optString("address", "")
                    val body = obj.optString("body", "")
                    val receivedAt = obj.optLong("received_at", 0L)
                    val slotIndex = if (obj.has("slot_index") && !obj.isNull("slot_index")) {
                        obj.optInt("slot_index")
                    } else {
                        null
                    }
                    val subId = if (obj.has("sub_id") && !obj.isNull("sub_id")) {
                        obj.optInt("sub_id")
                    } else {
                        null
                    }
                    val systemSmsId = if (obj.has("system_sms_id") && !obj.isNull("system_sms_id")) {
                        obj.optLong("system_sms_id")
                    } else {
                        null
                    }
                    queue.add(
                        SmsReceivedEvent(
                            slotIndex = slotIndex,
                            subId = subId,
                            address = address,
                            body = body,
                            receivedAt = receivedAt,
                            systemSmsId = systemSmsId
                        )
                    )
                }
            } catch (_: Exception) {
                queue.clear()
            }
        }
    }

    private fun persistLocked() {
        val parent = file.parentFile
        if (parent != null && !parent.exists()) {
            parent.mkdirs()
        }
        val arr = JSONArray()
        for (item in queue) {
            arr.put(
                JSONObject().apply {
                    put("slot_index", item.slotIndex ?: JSONObject.NULL)
                    put("sub_id", item.subId ?: JSONObject.NULL)
                    put("address", item.address)
                    put("body", item.body)
                    put("received_at", item.receivedAt)
                    put("system_sms_id", item.systemSmsId ?: JSONObject.NULL)
                }
            )
        }
        val bytes = arr.toString().toByteArray(StandardCharsets.UTF_8)
        val tmp = File(parent ?: file.absoluteFile.parentFile, "${file.name}.tmp")
        FileOutputStream(tmp).use { fos ->
            fos.write(bytes)
            fos.flush()
            try {
                fos.fd.sync()
            } catch (_: Exception) {
            }
        }
        try {
            Files.move(
                tmp.toPath(),
                file.toPath(),
                StandardCopyOption.REPLACE_EXISTING,
                StandardCopyOption.ATOMIC_MOVE
            )
        } catch (_: AtomicMoveNotSupportedException) {
            Files.move(
                tmp.toPath(),
                file.toPath(),
                StandardCopyOption.REPLACE_EXISTING
            )
        } catch (_: Exception) {
            if (!tmp.renameTo(file)) {
                file.writeBytes(bytes)
                tmp.delete()
            }
        }
    }

    companion object {
        const val DEFAULT_MAX_ITEMS = 200
        private const val FILE_NAME = "sms_outbox.json"
        @Volatile
        private var instance: SmsOutbox? = null

        fun getInstance(context: Context): SmsOutbox {
            return instance ?: synchronized(this) {
                instance ?: SmsOutbox(File(context.applicationContext.filesDir, FILE_NAME)).also {
                    instance = it
                }
            }
        }
    }
}
