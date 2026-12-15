package com.eligw.simgateway.adb

import java.util.Locale

/**
 * Pure wall-clock arithmetic and formatting helpers for the on-demand wireless ADB window.
 */
object AdbWifiWindow {

    const val MIN_TTL_SECONDS = 0
    const val MAX_TTL_SECONDS = 3600

    fun clampTtlSeconds(ttlSeconds: Int): Int =
        ttlSeconds.coerceIn(MIN_TTL_SECONDS, MAX_TTL_SECONDS)

    fun computeExpiryWallMs(nowMs: Long, ttlSeconds: Int): Long {
        val clamped = clampTtlSeconds(ttlSeconds)
        return if (clamped <= 0) 0L else nowMs + clamped * 1_000L
    }

    fun isWindowActive(expiryWallMs: Long, nowMs: Long): Boolean =
        expiryWallMs > 0L && nowMs < expiryWallMs

    fun isWindowExpired(expiryWallMs: Long, nowMs: Long): Boolean =
        expiryWallMs > 0L && nowMs >= expiryWallMs

    fun remainingSeconds(expiryWallMs: Long, nowMs: Long): Int {
        if (!isWindowActive(expiryWallMs, nowMs)) return 0
        val remainingMs = expiryWallMs - nowMs
        val wholeSecs = remainingMs / 1_000L
        val extra = if (remainingMs % 1_000L != 0L) 1L else 0L
        return (wholeSecs + extra).coerceIn(1L, Int.MAX_VALUE.toLong()).toInt()
    }

    fun remainingDelayMs(expiryWallMs: Long, nowMs: Long): Long =
        if (!isWindowActive(expiryWallMs, nowMs)) 0L else (expiryWallMs - nowMs)

    fun formatCountdown(remainingSecs: Int): String {
        val safe = remainingSecs.coerceAtLeast(0)
        val mins = safe / 60
        val secs = safe % 60
        return "%d:%02d".format(Locale.US, mins, secs)
    }
}
