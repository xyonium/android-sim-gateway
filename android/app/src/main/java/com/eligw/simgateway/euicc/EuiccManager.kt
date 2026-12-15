package com.eligw.simgateway.euicc

import android.content.Context
import android.os.SystemClock
import android.se.omapi.SEService
import android.util.Log
import com.eligw.simgateway.device.DeviceStatusHelper
import com.eligw.simgateway.protocol.EnableProfileResult
import com.eligw.simgateway.protocol.GatewayCommandException
import com.eligw.simgateway.protocol.ListProfilesResult
import com.eligw.simgateway.protocol.ProfileEntry
import com.eligw.simgateway.protocol.SecureElementInfo
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.TimeoutCancellationException
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeout
import net.typeblog.lpac_jni.LocalProfileAssistant
import net.typeblog.lpac_jni.LocalProfileInfo
import net.typeblog.lpac_jni.LocalProfileNotification
import net.typeblog.lpac_jni.ProfileClass
import net.typeblog.lpac_jni.ProfileDownloadCallback
import net.typeblog.lpac_jni.ProfileDownloadInput
import net.typeblog.lpac_jni.ProfileDownloadState
import net.typeblog.lpac_jni.impl.HttpInterfaceImpl
import net.typeblog.lpac_jni.impl.LocalProfileAssistantImpl
import java.util.NoSuchElementException
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors

class EuiccManager(private val context: Context) {

    private val lpaMutex = Mutex()
    private val seServiceMutex = Mutex()
    private val omapiExecutor = Executors.newSingleThreadExecutor()
    private val cachedOmapiReaders = ConcurrentHashMap<Int, Pair<Boolean, Long>>()

    @Volatile
    private var seService: SEService? = null

    private suspend fun ensureSEService(forceReconnect: Boolean = false): SEService =
        seServiceMutex.withLock {
            val current = seService
            if (!forceReconnect && current != null && current.isConnected) {
                return@withLock current
            }
            if (current != null) {
                try {
                    current.shutdown()
                } catch (_: Exception) {
                }
                seService = null
                cachedOmapiReaders.clear()
            }

            val connected = CompletableDeferred<SEService>()
            var createdService: SEService? = null
            val lock = Any()
            val service = SEService(context.applicationContext, omapiExecutor) {
                synchronized(lock) {
                    val svc = createdService
                    if (svc != null && !connected.isCompleted) {
                        connected.complete(svc)
                    }
                }
            }
            synchronized(lock) {
                createdService = service
                if (service.isConnected && !connected.isCompleted) {
                    connected.complete(service)
                }
            }

            val ready = try {
                withTimeout(OMAPI_CONNECT_TIMEOUT_MS) {
                    connected.await()
                }
            } catch (e: Exception) {
                try {
                    service.shutdown()
                } catch (_: Exception) {
                }
                throw GatewayCommandException(
                    "OMAPI_UNAVAILABLE",
                    "Timed out connecting to Android OMAPI SEService: ${e.message}"
                )
            }
            if (!ready.isConnected) {
                try {
                    ready.shutdown()
                } catch (_: Exception) {
                }
                throw GatewayCommandException("OMAPI_UNAVAILABLE", "OMAPI SEService failed to connect")
            }
            seService = ready
            cachedOmapiReaders.clear()
            ready
        }

    fun isServiceConnected(): Boolean = seService?.isConnected == true

    fun hasOmapiReader(slotIndex: Int): Boolean {
        val svc = seService
        if (svc == null || !svc.isConnected) {
            cachedOmapiReaders.clear()
            return false
        }
        val now = SystemClock.elapsedRealtime()
        cachedOmapiReaders[slotIndex]?.let { (present, ts) ->
            if (now - ts < OMAPI_READER_CACHE_TTL_MS) {
                return present
            }
        }
        return try {
            val reader = svc.getUiccReaderForSlot(slotIndex)
            val present = reader != null && reader.isSecureElementPresent
            cachedOmapiReaders[slotIndex] = present to now
            present
        } catch (_: IllegalStateException) {
            cachedOmapiReaders.remove(slotIndex)
            false
        } catch (_: Exception) {
            false
        }
    }

    suspend fun ensureOmapiReadyForStatus(): Boolean = withContext(Dispatchers.IO) {
        try {
            ensureSEService()
            true
        } catch (_: Exception) {
            false
        }
    }

    private suspend inline fun <T> withLpaLock(
        waitTimeoutMs: Long,
        operation: String,
        crossinline block: suspend () -> T
    ): T {
        if (waitTimeoutMs <= 0L) {
            if (!lpaMutex.tryLock()) {
                throw GatewayCommandException(
                    "OMAPI_BUSY",
                    "Another eUICC operation is currently in progress ($operation)"
                )
            }
        } else {
            var acquired = false
            try {
                withTimeout(waitTimeoutMs) {
                    lpaMutex.lock()
                    acquired = true
                }
            } catch (_: TimeoutCancellationException) {
                if (acquired) {
                    lpaMutex.unlock()
                }
                throw GatewayCommandException(
                    "OMAPI_BUSY",
                    "eUICC busy; timed out waiting for lock ($operation)"
                )
            }
        }
        return try {
            block()
        } finally {
            lpaMutex.unlock()
        }
    }

    suspend fun listProfiles(slotIndex: Int): ListProfilesResult =
        withLpaLock(LIST_PROFILES_LOCK_WAIT_MS, "list_profiles") {
            withContext(Dispatchers.IO) {
                listProfilesLocked(slotIndex)
            }
        }

    suspend fun enableProfile(
        slotIndex: Int,
        seIndex: Int,
        iccid: String,
        statusHelper: DeviceStatusHelper,
        logCallback: ((String) -> Unit)? = null
    ): EnableProfileResult = withLpaLock(0L, "enable_profile") {
        withContext(Dispatchers.IO) {
            val targetIccid = iccid.trim()
            if (targetIccid.isEmpty()) {
                throw GatewayCommandException("INVALID_ARGS", "iccid is required")
            }
            cachedOmapiReaders.clear()
            val service = ensureSEService()
            val isEstk = probeIsEstkCard(service, slotIndex)
            val candidates = EstkAidDiscovery.orderedAidsForTarget(isEstk, seIndex)
            if (candidates.isEmpty()) {
                throw GatewayCommandException(
                    "INVALID_SE",
                    "SE$seIndex is not available on slot $slotIndex (isEstk=$isEstk)"
                )
            }

            val preSwitchSubId = statusHelper.collectSlots().firstOrNull { it.slotIndex == slotIndex }?.subId
            val preEnabledBySe = snapshotEnabledProfilesBySe(service, slotIndex, isEstk)

            var targetAid: EstkAidDiscovery.AidCandidate? = null
            var profileBefore: LocalProfileInfo? = null
            var lastError: Throwable? = null
            var alreadyEnabledNoOp = false

            for (candidate in candidates) {
                var lpa: LocalProfileAssistant? = null
                try {
                    lpa = openLpa(service, slotIndex, candidate.aidBytes)
                    val found = lpa.profiles.firstOrNull { it.iccid == targetIccid }
                    if (found != null) {
                        targetAid = candidate
                        profileBefore = found
                        val ok = lpa.enableProfile(targetIccid, refresh = true)
                        if (!ok) {
                            if (found.state == LocalProfileInfo.State.Enabled) {
                                Log.w(
                                    TAG,
                                    "Profile $targetIccid on SE$seIndex returned non-zero for enable while already Enabled"
                                )
                                alreadyEnabledNoOp = true
                            } else {
                                throw GatewayCommandException(
                                    "ENABLE_FAILED",
                                    "eUICC refused enabling profile $targetIccid on SE$seIndex"
                                )
                            }
                        }
                        break
                    }
                } catch (e: GatewayCommandException) {
                    throw e
                } catch (e: Exception) {
                    lastError = e
                    Log.w(TAG, "Candidate ${candidate.aidHex} error during enableProfile: ${e.message}")
                } finally {
                    try {
                        lpa?.close()
                    } catch (_: Exception) {
                    }
                }
            }

            if (targetAid == null || profileBefore == null) {
                if (lastError != null) {
                    throw mapOmapiException(lastError, slotIndex)
                }
                throw GatewayCommandException(
                    "PROFILE_NOT_FOUND",
                    "Profile $targetIccid not found on slot $slotIndex SE$seIndex"
                )
            }

            if (alreadyEnabledNoOp) {
                val stillEnabled = confirmProfileEnabledOnFreshSession(slotIndex, targetAid.aidBytes, targetIccid)
                if (!stillEnabled) {
                    throw GatewayCommandException(
                        "ENABLE_FAILED",
                        "Profile $targetIccid was not enabled after no-op response on slot $slotIndex SE$seIndex"
                    )
                }
                logCallback?.invoke(
                    "Profile $targetIccid on SE$seIndex already Enabled (confirmed no-op; reconnected=false)"
                )
                return@withContext EnableProfileResult(
                    slotIndex = slotIndex,
                    seIndex = seIndex,
                    iccid = targetIccid,
                    reconnected = false,
                    slots = statusHelper.collectSlots()
                )
            }

            logCallback?.invoke(
                "enableProfile($targetIccid, SE$seIndex, refresh=true, preSubId=${preSwitchSubId ?: "-"}, " +
                    "preEnabled=$preEnabledBySe) sent; waiting for SIM reload..."
            )

            // Close/allow SIM refresh to tear down and reload modem + OMAPI
            delay(SIM_REFRESH_INITIAL_WAIT_MS)
            val reconnected = waitForSimAndOmapiReconnect(
                slotIndex = slotIndex,
                expectedAid = targetAid.aidBytes,
                expectedIccid = targetIccid,
                statusHelper = statusHelper
            )

            // Verify cross-SE visibility on ESTKme dual-SE cards after refresh
            if (isEstk) {
                val otherSeIndex = if (seIndex == 0) 1 else 0
                val otherPrevEnabled = preEnabledBySe[otherSeIndex].orEmpty()
                if (otherPrevEnabled.isNotEmpty()) {
                    logCrossSePostSwitchState(slotIndex, otherSeIndex, otherPrevEnabled, logCallback)
                }
            }

            val updatedSlots = statusHelper.collectSlots()
            val postSwitchSubId = updatedSlots.firstOrNull { it.slotIndex == slotIndex }?.subId
            logCallback?.invoke(
                "enableProfile finished: reconnected=$reconnected preSubId=${preSwitchSubId ?: "-"} " +
                    "postSubId=${postSwitchSubId ?: "-"}"
            )

            EnableProfileResult(
                slotIndex = slotIndex,
                seIndex = seIndex,
                iccid = targetIccid,
                reconnected = reconnected,
                slots = updatedSlots
            )
        }
    }

    suspend fun setNickname(
        slotIndex: Int,
        seIndex: Int,
        iccid: String,
        nickname: String
    ) = withLpaLock(SET_NICKNAME_LOCK_WAIT_MS, "set_nickname") {
        withContext(Dispatchers.IO) {
            val service = ensureSEService()
            val isEstk = probeIsEstkCard(service, slotIndex)
            val candidates = EstkAidDiscovery.orderedAidsForTarget(isEstk, seIndex)
            if (candidates.isEmpty()) {
                throw GatewayCommandException(
                    "INVALID_SE",
                    "SE$seIndex is not available on slot $slotIndex"
                )
            }

            var lastError: Throwable? = null
            for (candidate in candidates) {
                var lpa: LocalProfileAssistant? = null
                try {
                    lpa = openLpa(service, slotIndex, candidate.aidBytes)
                    if (lpa.profiles.none { it.iccid == iccid }) {
                        continue
                    }
                    lpa.setNickname(iccid, nickname)
                    return@withContext
                } catch (e: LocalProfileAssistant.ProfileNameTooLongException) {
                    throw GatewayCommandException("NICKNAME_TOO_LONG", "Nickname exceeds 64 UTF-8 bytes")
                } catch (e: LocalProfileAssistant.ProfileNameIsInvalidUTF8Exception) {
                    throw GatewayCommandException("INVALID_NICKNAME", "Nickname is not valid UTF-8")
                } catch (e: LocalProfileAssistant.ProfileRenameException) {
                    throw GatewayCommandException("RENAME_FAILED", "Failed to set nickname on eUICC")
                } catch (e: Exception) {
                    lastError = e
                } finally {
                    try {
                        lpa?.close()
                    } catch (_: Exception) {
                    }
                }
            }
            if (lastError != null) {
                throw mapOmapiException(lastError, slotIndex)
            }
            throw GatewayCommandException(
                "PROFILE_NOT_FOUND",
                "Profile $iccid not found on slot $slotIndex SE$seIndex"
            )
        }
    }

    suspend fun downloadProfile(
        slotIndex: Int,
        seIndex: Int,
        activationCode: String,
        confirmationCode: String,
        logCallback: ((String) -> Unit)? = null
    ): String = withLpaLock(0L, "download_profile") {
        withContext(Dispatchers.IO) {
            val parsed = ActivationCodeParser.parse(activationCode)
            if (parsed.confirmationCodeRequired && confirmationCode.isBlank()) {
                throw GatewayCommandException(
                    "CONFIRMATION_CODE_REQUIRED",
                    "Activation code requires a confirmation code"
                )
            }

            cachedOmapiReaders.clear()
            val service = ensureSEService()
            val isEstk = probeIsEstkCard(service, slotIndex)
            val candidates = EstkAidDiscovery.orderedAidsForTarget(isEstk, seIndex)
            if (candidates.isEmpty()) {
                throw GatewayCommandException(
                    "INVALID_SE",
                    "SE$seIndex is not available on slot $slotIndex"
                )
            }

            var lastError: Throwable? = null
            for (candidate in candidates) {
                var lpa: LocalProfileAssistant? = null
                try {
                    lpa = openLpa(service, slotIndex, candidate.aidBytes)
                    val existingIccids = lpa.profiles.map { it.iccid }.toSet()
                    var downloadedIccid: String? = null

                    val input = ProfileDownloadInput(
                        address = parsed.smdpAddress,
                        matchingId = parsed.matchingId,
                        imei = null,
                        confirmationCode = confirmationCode.ifBlank { null }
                    )

                    val callback = ProfileDownloadCallback { state ->
                        when (state) {
                            is ProfileDownloadState.Preparing -> logCallback?.invoke("Download: preparing")
                            is ProfileDownloadState.Connecting -> logCallback?.invoke("Download: connecting to ${parsed.smdpAddress}")
                            is ProfileDownloadState.Authenticating -> logCallback?.invoke("Download: authenticating")
                            is ProfileDownloadState.ConfirmingDownload -> {
                                downloadedIccid = state.metadata?.iccid?.takeIf { it.isNotBlank() }
                                if (confirmationCode.isNotBlank()) {
                                    state.confirmationCode = confirmationCode
                                }
                                logCallback?.invoke("Download: confirming (iccid=${downloadedIccid ?: "?"})")
                            }
                            is ProfileDownloadState.Downloading -> logCallback?.invoke("Download: downloading BPP")
                            is ProfileDownloadState.Finalizing -> logCallback?.invoke("Download: loading profile onto SE$seIndex")
                        }
                        true
                    }

                    lpa.downloadProfile(input, callback)

                    val resolvedIccid = downloadedIccid
                        ?: lpa.profiles.firstOrNull { it.iccid !in existingIccids }?.iccid
                        ?: ""

                    if (resolvedIccid.isEmpty()) {
                        throw GatewayCommandException(
                            "DOWNLOAD_VERIFY_FAILED",
                            "Download finished without verifiable ICCID"
                        )
                    }

                    // Best-effort install notification delivery
                    try {
                        val installNote = lpa.notifications.firstOrNull {
                            it.iccid == resolvedIccid &&
                                it.profileManagementOperation == LocalProfileNotification.Operation.Install
                        }
                        if (installNote != null && lpa.handleNotification(installNote.seqNumber)) {
                            lpa.deleteNotification(installNote.seqNumber)
                        }
                    } catch (e: Exception) {
                        Log.w(TAG, "Best-effort install notification skipped: ${e.message}")
                    }

                    return@withContext resolvedIccid
                } catch (e: LocalProfileAssistant.ProfileDownloadException) {
                    val detail = buildString {
                        append(e.lpaErrorReason)
                        e.lastHttpResponse?.let { append(" (HTTP ${it.rcode})") }
                        e.lastHttpException?.let { append(" (${it.javaClass.simpleName}: ${it.message})") }
                        e.lastApduException?.let { append(" (APDU: ${it.message})") }
                    }
                    throw GatewayCommandException("DOWNLOAD_FAILED", detail)
                } catch (e: GatewayCommandException) {
                    throw e
                } catch (e: Exception) {
                    lastError = e
                } finally {
                    try {
                        lpa?.close()
                    } catch (_: Exception) {
                    }
                }
            }
            throw mapOmapiException(
                lastError ?: IllegalStateException("Failed to open eUICC channel on slot $slotIndex SE$seIndex"),
                slotIndex
            )
        }
    }

    private suspend fun listProfilesLocked(slotIndex: Int): ListProfilesResult {
        val service = ensureSEService()

        val reader = service.getUiccReaderForSlot(slotIndex)
            ?: throw GatewayCommandException("OMAPI_UNAVAILABLE", "No OMAPI UICC reader for slot $slotIndex")
        if (!reader.isSecureElementPresent) {
            throw GatewayCommandException("NO_SIM", "No SIM/eUICC present in slot $slotIndex")
        }

        val isEstk = probeIsEstkCard(service, slotIndex)
        val plan = EstkAidDiscovery.planCandidates(isEstk)

        val ses = mutableListOf<SecureElementInfo>()
        var lastError: Throwable? = null

        for (candidate in plan.candidates) {
            var lpa: LocalProfileAssistant? = null
            try {
                lpa = openLpa(service, slotIndex, candidate.aidBytes)
                val eid = lpa.eID
                val profiles = lpa.profiles.map { p ->
                    ProfileEntry(
                        iccid = p.iccid,
                        state = when (p.state) {
                            LocalProfileInfo.State.Enabled -> "enabled"
                            LocalProfileInfo.State.Disabled -> "disabled"
                        },
                        nickname = p.nickName.takeIf { it.isNotEmpty() },
                        providerName = p.providerName.takeIf { it.isNotEmpty() },
                        profileName = p.name.takeIf { it.isNotEmpty() },
                        profileClass = when (p.profileClass) {
                            ProfileClass.Testing -> "testing"
                            ProfileClass.Provisioning -> "provisioning"
                            ProfileClass.Operational -> "operational"
                        }
                    )
                }
                ses.add(
                    SecureElementInfo(
                        seIndex = candidate.seIndex,
                        isdrAid = candidate.aidHex,
                        eid = eid,
                        profiles = profiles
                    )
                )
            } catch (e: Exception) {
                lastError = e
                Log.w(TAG, "Failed reading SE${candidate.seIndex} (${candidate.aidHex}) on slot $slotIndex: ${e.message}")
            } finally {
                try {
                    lpa?.close()
                } catch (_: Exception) {
                }
            }
        }

        // If ESTK management AID was present but neither SE0/SE1 opened (unexpected), fall back to GSMA default
        var isDualSe = isEstk && ses.size > 1
        if (ses.isEmpty() && isEstk) {
            var lpa: LocalProfileAssistant? = null
            try {
                lpa = openLpa(service, slotIndex, EstkAidDiscovery.GSMA_DEFAULT_ISDR_AID)
                val eid = lpa.eID
                val profiles = lpa.profiles.map { p ->
                    ProfileEntry(
                        iccid = p.iccid,
                        state = if (p.state == LocalProfileInfo.State.Enabled) "enabled" else "disabled",
                        nickname = p.nickName.takeIf { it.isNotEmpty() },
                        providerName = p.providerName.takeIf { it.isNotEmpty() },
                        profileName = p.name.takeIf { it.isNotEmpty() },
                        profileClass = when (p.profileClass) {
                            ProfileClass.Testing -> "testing"
                            ProfileClass.Provisioning -> "provisioning"
                            ProfileClass.Operational -> "operational"
                        }
                    )
                }
                ses.add(
                    SecureElementInfo(
                        seIndex = 0,
                        isdrAid = EstkAidDiscovery.GSMA_DEFAULT_ISDR_AID_HEX,
                        eid = eid,
                        profiles = profiles
                    )
                )
                isDualSe = false
            } catch (e: Exception) {
                lastError = e
            } finally {
                try {
                    lpa?.close()
                } catch (_: Exception) {
                }
            }
        }

        if (ses.isEmpty()) {
            throw mapOmapiException(
                lastError ?: IllegalStateException("No accessible ISD-R AID on slot $slotIndex"),
                slotIndex
            )
        }

        return ListProfilesResult(
            slotIndex = slotIndex,
            isEstkDualSe = isDualSe || (isEstk && ses.any { it.seIndex == 1 }),
            ses = ses
        )
    }

    private fun snapshotEnabledProfilesBySe(
        service: SEService,
        slotIndex: Int,
        isEstk: Boolean
    ): Map<Int, List<String>> {
        val result = LinkedHashMap<Int, List<String>>()
        val plan = EstkAidDiscovery.planCandidates(isEstk)
        for (candidate in plan.candidates) {
            var lpa: LocalProfileAssistant? = null
            try {
                lpa = openLpa(service, slotIndex, candidate.aidBytes)
                val enabled = lpa.profiles
                    .filter { it.state == LocalProfileInfo.State.Enabled }
                    .map { it.iccid }
                result[candidate.seIndex] = enabled
            } catch (e: Exception) {
                Log.w(TAG, "Pre-switch snapshot skipped SE${candidate.seIndex}: ${e.message}")
            } finally {
                try {
                    lpa?.close()
                } catch (_: Exception) {
                }
            }
        }
        return result
    }

    private suspend fun confirmProfileEnabledOnFreshSession(
        slotIndex: Int,
        aidBytes: ByteArray,
        targetIccid: String
    ): Boolean {
        var lpa: LocalProfileAssistant? = null
        return try {
            val svc = ensureSEService(forceReconnect = true)
            lpa = openLpa(svc, slotIndex, aidBytes)
            val match = lpa.profiles.firstOrNull { it.iccid == targetIccid }
            match != null && match.state == LocalProfileInfo.State.Enabled
        } catch (e: Exception) {
            Log.w(TAG, "Failed confirming no-op profile state for $targetIccid: ${e.message}")
            false
        } finally {
            try {
                lpa?.close()
            } catch (_: Exception) {
            }
        }
    }

    private suspend fun logCrossSePostSwitchState(
        slotIndex: Int,
        otherSeIndex: Int,
        previousEnabledIccids: List<String>,
        logCallback: ((String) -> Unit)?
    ) {
        val otherAid = EstkAidDiscovery.orderedAidsForTarget(isEstkPresent = true, seIndex = otherSeIndex)
            .firstOrNull() ?: return
        var lpa: LocalProfileAssistant? = null
        try {
            val svc = ensureSEService(forceReconnect = false)
            lpa = openLpa(svc, slotIndex, otherAid.aidBytes)
            val profiles = lpa.profiles
            for (prevIccid in previousEnabledIccids) {
                val state = profiles.firstOrNull { it.iccid == prevIccid }?.state?.name ?: "Missing"
                val msg = "Cross-SE check SE$otherSeIndex: previous profile $prevIccid is now $state"
                Log.i(TAG, msg)
                logCallback?.invoke(msg)
            }
        } catch (e: Exception) {
            val msg = "Cross-SE check SE$otherSeIndex failed: ${e.message}"
            Log.w(TAG, msg)
            logCallback?.invoke(msg)
        } finally {
            try {
                lpa?.close()
            } catch (_: Exception) {
            }
        }
    }

    private fun probeIsEstkCard(service: SEService, slotIndex: Int): Boolean {
        val reader = service.getUiccReaderForSlot(slotIndex)
            ?: throw GatewayCommandException("OMAPI_UNAVAILABLE", "No OMAPI UICC reader for slot $slotIndex")
        if (!reader.isSecureElementPresent) {
            throw GatewayCommandException("NO_SIM", "No SIM/eUICC present in slot $slotIndex")
        }
        val session = try {
            reader.openSession()
        } catch (e: Exception) {
            throw mapOmapiException(e, slotIndex)
        }
        var securityDeniedMgmt = false
        try {
            val mgmtChannel = try {
                session.openLogicalChannel(EstkAidDiscovery.ESTK_MGMT_AID)
            } catch (e: SecurityException) {
                securityDeniedMgmt = true
                null
            } catch (_: NoSuchElementException) {
                null
            }
            if (mgmtChannel != null) {
                try {
                    mgmtChannel.close()
                } catch (_: Exception) {
                }
                return true
            }
        } finally {
            try {
                session.close()
            } catch (_: Exception) {
            }
        }

        // If ESTK management AID threw SecurityException (e.g. ARA-M restricted to ISD-R AIDs or all denied),
        // check SE0 AID before giving up so we either discover ESTK or surface OMAPI_DENIED accurately.
        if (securityDeniedMgmt) {
            val retrySession = reader.openSession()
            try {
                val se0Channel = retrySession.openLogicalChannel(EstkAidDiscovery.ESTK_SE0_AID)
                if (se0Channel != null) {
                    se0Channel.close()
                    return true
                }
            } catch (e: SecurityException) {
                throw mapOmapiException(e, slotIndex)
            } catch (_: NoSuchElementException) {
                // Fall through to GSMA default probe
            } finally {
                try {
                    retrySession.close()
                } catch (_: Exception) {
                }
            }
        }
        return false
    }

    private fun openLpa(
        service: SEService,
        slotIndex: Int,
        isdrAid: ByteArray
    ): LocalProfileAssistant {
        val apdu = OmapiApduInterface(service, slotIndex)
        val http = HttpInterfaceImpl(flowOf(false), flowOf(false), flowOf(""))
        return try {
            LocalProfileAssistantImpl(isdrAid, apdu, http).also {
                it.setEs10xMss(DEFAULT_ES10X_MSS)
            }
        } catch (e: Exception) {
            try {
                apdu.disconnect()
            } catch (_: Exception) {
            }
            throw e
        }
    }

    private suspend fun waitForSimAndOmapiReconnect(
        slotIndex: Int,
        expectedAid: ByteArray,
        expectedIccid: String,
        statusHelper: DeviceStatusHelper
    ): Boolean {
        val deadlineElapsed = SystemClock.elapsedRealtime() + RECONNECT_TIMEOUT_MS
        // Always force a fresh SEService reconnect on the first check after SIM refresh wait
        // so we never validate against a stale cached OMAPI session.
        var forceServiceRefresh = true
        while (SystemClock.elapsedRealtime() < deadlineElapsed) {
            var lpa: LocalProfileAssistant? = null
            try {
                val svc = ensureSEService(forceReconnect = forceServiceRefresh)
                forceServiceRefresh = false
                lpa = openLpa(svc, slotIndex, expectedAid)
                val profiles = lpa.profiles
                val match = profiles.firstOrNull { it.iccid == expectedIccid }
                val simState = statusHelper.getSlotSimState(slotIndex)
                val slotInfo = statusHelper.collectSlots().firstOrNull { it.slotIndex == slotIndex }
                val omapiOk = lpa.eID.isNotEmpty() &&
                    match != null &&
                    match.state == LocalProfileInfo.State.Enabled
                val remainingMs = deadlineElapsed - SystemClock.elapsedRealtime()
                val simReady = simState == "LOADED" ||
                    (simState == "READY" && slotInfo?.subId != null) ||
                    (simState == "READY" && remainingMs < 10_000L)
                if (omapiOk && simReady) {
                    return true
                }
            } catch (e: Exception) {
                Log.d(TAG, "Waiting for slot $slotIndex SIM reload/OMAPI reconnect: ${e.message}")
                forceServiceRefresh = true
            } finally {
                try {
                    lpa?.close()
                } catch (_: Exception) {
                }
            }
            delay(RECONNECT_POLL_INTERVAL_MS)
        }
        return false
    }

    private fun mapOmapiException(err: Throwable, slotIndex: Int): GatewayCommandException {
        if (err is GatewayCommandException) return err
        val root = generateSequence(err) { it.cause }.firstOrNull { it is SecurityException } ?: err
        return if (root is SecurityException) {
            GatewayCommandException(
                "OMAPI_DENIED",
                "OMAPI SecurityException on slot $slotIndex: ${root.message ?: "access denied"}. Verify this APK's SHA-1 is added to the ESTKme ARA-M rule."
            )
        } else {
            GatewayCommandException(
                "OMAPI_ERROR",
                "OMAPI error on slot $slotIndex (${root.javaClass.simpleName}): ${root.message ?: "unknown"}"
            )
        }
    }

    fun close() {
        try {
            seService?.shutdown()
        } catch (_: Exception) {
        } finally {
            seService = null
            cachedOmapiReaders.clear()
        }
        omapiExecutor.shutdown()
    }

    companion object {
        private const val TAG = "EuiccManager"
        private const val DEFAULT_ES10X_MSS: Byte = 60
        private const val OMAPI_CONNECT_TIMEOUT_MS = 5_000L
        private const val OMAPI_READER_CACHE_TTL_MS = 10_000L
        private const val LIST_PROFILES_LOCK_WAIT_MS = 5_000L
        private const val SET_NICKNAME_LOCK_WAIT_MS = 3_000L
        private const val SIM_REFRESH_INITIAL_WAIT_MS = 1_500L
        private const val RECONNECT_TIMEOUT_MS = 25_000L
        private const val RECONNECT_POLL_INTERVAL_MS = 1_000L
    }
}
