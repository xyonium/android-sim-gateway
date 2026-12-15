package com.eligw.simgateway.sms

import android.content.Context
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.charset.StandardCharsets
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption

class SubIdSlotHistory(private val file: File) {
    private val lock = Any()
    private val map = LinkedHashMap<Int, Int>()

    init {
        loadFromDisk()
    }

    fun recordAll(activeSubToSlot: Map<Int, Int>) {
        if (activeSubToSlot.isEmpty()) return
        synchronized(lock) {
            var changed = false
            for ((subId, slotIndex) in activeSubToSlot) {
                if (subId >= 0 && slotIndex in 0..1 && map[subId] != slotIndex) {
                    map[subId] = slotIndex
                    changed = true
                }
            }
            if (changed) {
                persistLocked()
            }
        }
    }

    fun lookup(subId: Int): Int? = synchronized(lock) {
        map[subId]
    }

    fun snapshot(): Map<Int, Int> = synchronized(lock) {
        map.toMap()
    }

    private fun loadFromDisk() {
        synchronized(lock) {
            map.clear()
            if (!file.exists()) return
            try {
                val raw = file.readText(StandardCharsets.UTF_8).trim()
                if (raw.isEmpty()) return
                val obj = JSONObject(raw)
                val keys = obj.keys()
                while (keys.hasNext()) {
                    val key = keys.next()
                    val subId = key.toIntOrNull() ?: continue
                    val slot = obj.optInt(key, -1)
                    if (subId >= 0 && slot in 0..1) {
                        map[subId] = slot
                    }
                }
            } catch (_: Exception) {
                map.clear()
            }
        }
    }

    private fun persistLocked() {
        val parent = file.parentFile
        if (parent != null && !parent.exists()) {
            parent.mkdirs()
        }
        val obj = JSONObject()
        for ((subId, slot) in map) {
            obj.put(subId.toString(), slot)
        }
        val bytes = obj.toString().toByteArray(StandardCharsets.UTF_8)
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
        private const val FILE_NAME = "sub_history.json"
        @Volatile
        private var instance: SubIdSlotHistory? = null

        fun getInstance(context: Context): SubIdSlotHistory {
            return instance ?: synchronized(this) {
                instance ?: SubIdSlotHistory(File(context.applicationContext.filesDir, FILE_NAME)).also {
                    instance = it
                }
            }
        }
    }
}
