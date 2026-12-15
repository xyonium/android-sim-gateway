package com.eligw.simgateway.protocol

import com.eligw.simgateway.adb.AdbWifiWindow
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

class ProtocolCodecTest {

    @Test
    fun `encodeHello conforms to PROTOCOL v1 envelope and fields`() {
        val hello = HelloInfo(
            deviceId = "deadbeef",
            model = "TESTMODEL",
            marketName = "REDMI Note 15",
            androidVersion = "16",
            sdkInt = 36,
            appVersion = "0.1.0",
            signingSha1 = "0ACF10BD423CBAEBA3779EA01E3EE337166324AD",
            batteryPct = 85,
            charging = true,
            slots = listOf(
                SlotInfo(
                    slotIndex = 0,
                    subId = 2,
                    simState = "LOADED",
                    carrier = "T-Mobile",
                    iso = "us",
                    networkType = "IWLAN",
                    isVoWifi = true,
                    hasOmapi = true,
                    mcc = "310",
                    mnc = "240"
                ),
                SlotInfo(
                    slotIndex = 1,
                    subId = null,
                    simState = "ABSENT",
                    carrier = null,
                    iso = null,
                    networkType = "UNKNOWN",
                    isVoWifi = false,
                    hasOmapi = false
                )
            )
        )

        val raw = ProtocolCodec.encodeHello(hello, ts = 1796000000000L)
        val root = JSONObject(raw)
        assertEquals("hello", root.getString("type"))
        assertFalse(root.has("id"))
        assertEquals(1796000000000L, root.getLong("ts"))

        val payload = root.getJSONObject("payload")
        assertEquals("deadbeef", payload.getString("device_id"))
        assertEquals("TESTMODEL", payload.getString("model"))
        assertEquals("REDMI Note 15", payload.getString("market_name"))
        assertEquals("16", payload.getString("android_version"))
        assertEquals(36, payload.getInt("sdk_int"))
        assertEquals("0.1.0", payload.getString("app_version"))
        assertEquals("0ACF10BD423CBAEBA3779EA01E3EE337166324AD", payload.getString("signing_sha1"))
        assertEquals(85, payload.getInt("battery_pct"))
        assertTrue(payload.getBoolean("charging"))

        val slots = payload.getJSONArray("slots")
        assertEquals(2, slots.length())
        val s0 = slots.getJSONObject(0)
        assertEquals(0, s0.getInt("slot_index"))
        assertEquals(2, s0.getInt("sub_id"))
        assertEquals("LOADED", s0.getString("sim_state"))
        assertEquals("T-Mobile", s0.getString("carrier"))
        assertEquals("us", s0.getString("iso"))
        assertEquals("310", s0.getString("mcc"))
        assertEquals("240", s0.getString("mnc"))
        assertEquals("IWLAN", s0.getString("network_type"))
        assertTrue(s0.getBoolean("is_vowifi"))
        assertTrue(s0.getBoolean("has_omapi"))

        val s1 = slots.getJSONObject(1)
        assertEquals(1, s1.getInt("slot_index"))
        assertTrue(s1.isNull("sub_id"))
        assertEquals("ABSENT", s1.getString("sim_state"))
        assertTrue(s1.isNull("mcc"))
        assertTrue(s1.isNull("mnc"))

        val zeroMncSlot = ProtocolCodec.encodeSlot(
            SlotInfo(
                slotIndex = 0,
                subId = 1,
                simState = "LOADED",
                carrier = "CSL",
                iso = "hk",
                networkType = "IWLAN",
                isVoWifi = true,
                hasOmapi = false,
                mcc = "454",
                mnc = "00"
            )
        )
        assertEquals("454", zeroMncSlot.getString("mcc"))
        assertEquals("00", zeroMncSlot.getString("mnc"))
    }

    @Test
    fun `encodePing encodeSmsReceived encodeResponses match protocol`() {
        val ping = JSONObject(ProtocolCodec.encodePing(1796000001000L))
        assertEquals("ping", ping.getString("type"))
        assertEquals(1796000001000L, ping.getLong("ts"))
        assertEquals(0, ping.getJSONObject("payload").length())

        val smsRaw = ProtocolCodec.encodeSmsReceived(
            SmsReceivedEvent(
                slotIndex = 0,
                subId = 2,
                address = "+15551234567",
                body = "Your verification code is 123456",
                receivedAt = 1796000000000L,
                systemSmsId = 137L
            ),
            ts = 1796000000500L
        )
        val smsRoot = JSONObject(smsRaw)
        assertEquals("sms_received", smsRoot.getString("type"))
        val sp = smsRoot.getJSONObject("payload")
        assertEquals(0, sp.getInt("slot_index"))
        assertEquals(2, sp.getInt("sub_id"))
        assertEquals("+15551234567", sp.getString("address"))
        assertEquals("Your verification code is 123456", sp.getString("body"))
        assertEquals(1796000000000L, sp.getLong("received_at"))
        assertEquals(137L, sp.getLong("system_sms_id"))

        val okRaw = ProtocolCodec.encodeSuccessResponse(
            id = "req-uuid-123",
            data = ProtocolCodec.encodeSetNicknameData(true),
            ts = 1796000002000L
        )
        val okRoot = JSONObject(okRaw)
        assertEquals("response", okRoot.getString("type"))
        assertEquals("req-uuid-123", okRoot.getString("id"))
        assertTrue(okRoot.getJSONObject("payload").getBoolean("ok"))
        assertTrue(okRoot.getJSONObject("payload").getJSONObject("data").getBoolean("updated"))

        val errRaw = ProtocolCodec.encodeErrorResponse(
            id = "req-uuid-456",
            error = "human readable reason",
            code = "OMAPI_DENIED",
            ts = 1796000003000L
        )
        val errRoot = JSONObject(errRaw)
        assertEquals("response", errRoot.getString("type"))
        assertEquals("req-uuid-456", errRoot.getString("id"))
        assertFalse(errRoot.getJSONObject("payload").getBoolean("ok"))
        assertEquals("human readable reason", errRoot.getJSONObject("payload").getString("error"))
        assertEquals("OMAPI_DENIED", errRoot.getJSONObject("payload").getString("code"))
    }

    @Test
    fun `encodeListProfilesData and encodeEnableProfileData match server schema`() {
        val listData = ProtocolCodec.encodeListProfilesData(
            ListProfilesResult(
                slotIndex = 0,
                isEstkDualSe = true,
                ses = listOf(
                    SecureElementInfo(
                        seIndex = 0,
                        isdrAid = "A06573746B6D65FFFF4953442D522030",
                        eid = "89033023000000000000000000000001",
                        profiles = listOf(
                            ProfileEntry(
                                iccid = "8901260000000000001",
                                state = "enabled",
                                nickname = "1pSIM",
                                providerName = "T-Mobile",
                                profileName = "T-Mobile US",
                                profileClass = "operational"
                            )
                        )
                    )
                )
            )
        )
        assertEquals(0, listData.getInt("slot_index"))
        assertTrue(listData.getBoolean("is_estk_dual_se"))
        val se0 = listData.getJSONArray("ses").getJSONObject(0)
        assertEquals(0, se0.getInt("se_index"))
        assertEquals("A06573746B6D65FFFF4953442D522030", se0.getString("isdr_aid"))
        val p0 = se0.getJSONArray("profiles").getJSONObject(0)
        assertEquals("8901260000000000001", p0.getString("iccid"))
        assertEquals("enabled", p0.getString("state"))
        assertEquals("1pSIM", p0.getString("nickname"))
        assertEquals("T-Mobile", p0.getString("provider_name"))
        assertEquals("T-Mobile US", p0.getString("profile_name"))
        assertEquals("operational", p0.getString("profile_class"))

        val enData = ProtocolCodec.encodeEnableProfileData(
            EnableProfileResult(
                slotIndex = 0,
                seIndex = 1,
                iccid = "8901400000000000003",
                reconnected = true,
                slots = emptyList()
            )
        )
        assertEquals(0, enData.getInt("slot_index"))
        assertEquals(1, enData.getInt("se_index"))
        assertEquals("8901400000000000003", enData.getString("iccid"))
        assertTrue(enData.getBoolean("reconnected"))
        assertEquals(0, enData.getJSONArray("slots").length())
    }

    @Test
    fun `parseIncomingMessage and parseCommandPayload parse all 7 commands`() {
        val pong = ProtocolCodec.parseIncomingMessage("""{"type":"pong","ts":123,"payload":{}}""")
        assertTrue(pong is IncomingMessage.Pong)

        val enableMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"enable_profile","id":"u1","ts":1,"payload":{"slot_index":0,"se_index":1,"iccid":"8901"}}"""
        ) as IncomingMessage.Command
        val enableCmd = ProtocolCodec.parseCommandPayload(enableMsg.type, enableMsg.payload)
            as CommandPayload.EnableProfile
        assertEquals(0, enableCmd.slotIndex)
        assertEquals(1, enableCmd.seIndex)
        assertEquals("8901", enableCmd.iccid)

        val nickMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"set_nickname","id":"u2","ts":1,"payload":{"slot_index":0,"se_index":0,"iccid":"8901","nickname":"Lucky HK"}}"""
        ) as IncomingMessage.Command
        val nickCmd = ProtocolCodec.parseCommandPayload(nickMsg.type, nickMsg.payload)
            as CommandPayload.SetNickname
        assertEquals("Lucky HK", nickCmd.nickname)

        val clearNickCmd = ProtocolCodec.parseCommandPayload(
            "set_nickname",
            JSONObject("""{"slot_index":0,"se_index":0,"iccid":"8901","nickname":""}""")
        ) as CommandPayload.SetNickname
        assertEquals("", clearNickCmd.nickname)

        val dlMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"download_profile","id":"u3","ts":1,"payload":{"slot_index":0,"se_index":1,"activation_code":"LPA:1${'$'}smdp.example${'$'}MATCH","confirmation_code":"1234"}}"""
        ) as IncomingMessage.Command
        val dlCmd = ProtocolCodec.parseCommandPayload(dlMsg.type, dlMsg.payload)
            as CommandPayload.DownloadProfile
        assertEquals(1, dlCmd.seIndex)
        assertEquals("LPA:1\$smdp.example\$MATCH", dlCmd.activationCode)
        assertEquals("1234", dlCmd.confirmationCode)

        val syncMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"sync_sms","id":"u4","ts":1,"payload":{"limit":100,"since_ts":1700000}}"""
        ) as IncomingMessage.Command
        val syncCmd = ProtocolCodec.parseCommandPayload(syncMsg.type, syncMsg.payload)
            as CommandPayload.SyncSms
        assertEquals(100, syncCmd.limit)
        assertEquals(1700000L, syncCmd.sinceTs)
        assertEquals(0L, syncCmd.beforeTs)
        assertEquals(0L, syncCmd.beforeId)

        val syncBeforeMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"sync_sms","id":"u4b","ts":1,"payload":{"limit":200,"since_ts":0,"before_ts":1796000000000,"before_id":136}}"""
        ) as IncomingMessage.Command
        val syncBeforeCmd = ProtocolCodec.parseCommandPayload(syncBeforeMsg.type, syncBeforeMsg.payload)
            as CommandPayload.SyncSms
        assertEquals(200, syncBeforeCmd.limit)
        assertEquals(0L, syncBeforeCmd.sinceTs)
        assertEquals(1796000000000L, syncBeforeCmd.beforeTs)
        assertEquals(136L, syncBeforeCmd.beforeId)

        val syncNullBefore = ProtocolCodec.parseCommandPayload(
            "sync_sms",
            JSONObject("""{"limit":50,"since_ts":0,"before_ts":null,"before_id":null}""")
        ) as CommandPayload.SyncSms
        assertEquals(0L, syncNullBefore.beforeTs)
        assertEquals(0L, syncNullBefore.beforeId)

        val syncNegativeBefore = ProtocolCodec.parseCommandPayload(
            "sync_sms",
            JSONObject("""{"limit":50,"since_ts":0,"before_ts":-10,"before_id":-7}""")
        ) as CommandPayload.SyncSms
        assertEquals(0L, syncNegativeBefore.beforeTs)
        assertEquals(0L, syncNegativeBefore.beforeId)

        for (badPayload in listOf(
            """{"limit":50,"since_ts":0,"before_ts":1000,"before_id":"abc"}""",
            """{"limit":50,"since_ts":0,"before_ts":1000,"before_id":"123"}""",
            """{"limit":50,"since_ts":0,"before_ts":1000,"before_id":true}""",
            """{"limit":50,"since_ts":0,"before_ts":1000,"before_id":{}}""",
            """{"limit":50,"since_ts":0,"before_ts":1000,"before_id":[]}""",
            """{"limit":50,"since_ts":0,"before_ts":1000,"before_id":12.5}"""
        )) {
            try {
                ProtocolCodec.parseCommandPayload("sync_sms", JSONObject(badPayload))
                fail("Expected INVALID_ARGS for $badPayload")
            } catch (e: GatewayCommandException) {
                assertEquals("INVALID_ARGS", e.code)
            }
        }

        val encodedSyncMore = ProtocolCodec.encodeSyncSmsData(
            SyncSmsResult(
                messages = listOf(
                    SmsMessageRecord(
                        systemSmsId = 136L,
                        direction = "in",
                        slotIndex = 0,
                        subId = 2,
                        address = "+15551234567",
                        body = "Hello",
                        ts = 1796000000000L
                    ),
                    SmsMessageRecord(
                        systemSmsId = 137L,
                        direction = "out",
                        slotIndex = null,
                        subId = null,
                        address = "+15559999999",
                        body = "Unknown slot",
                        ts = 1796000005000L
                    )
                ),
                hasMore = true,
                oldestTs = 1796000000000L,
                oldestId = 136L
            )
        )
        assertTrue(encodedSyncMore.getBoolean("has_more"))
        assertEquals(1796000000000L, encodedSyncMore.getLong("oldest_ts"))
        assertEquals(136L, encodedSyncMore.getLong("oldest_id"))
        assertEquals(2, encodedSyncMore.getJSONArray("messages").length())
        val firstEncodedMsg = encodedSyncMore.getJSONArray("messages").getJSONObject(0)
        assertEquals(136L, firstEncodedMsg.getLong("system_sms_id"))
        assertEquals(0, firstEncodedMsg.getInt("slot_index"))
        assertEquals(2, firstEncodedMsg.getInt("sub_id"))
        val secondEncodedMsg = encodedSyncMore.getJSONArray("messages").getJSONObject(1)
        assertTrue(secondEncodedMsg.has("slot_index"))
        assertTrue(secondEncodedMsg.isNull("slot_index"))
        assertTrue(secondEncodedMsg.has("sub_id"))
        assertTrue(secondEncodedMsg.isNull("sub_id"))

        val encodedSyncDone = ProtocolCodec.encodeSyncSmsData(emptyList(), hasMore = false)
        assertFalse(encodedSyncDone.getBoolean("has_more"))
        assertEquals(0L, encodedSyncDone.getLong("oldest_ts"))
        assertEquals(0L, encodedSyncDone.getLong("oldest_id"))
        assertEquals(0, encodedSyncDone.getJSONArray("messages").length())

        val sendMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"send_sms","id":"u5","ts":1,"payload":{"slot_index":1,"to":"+1555","body":"Keepalive"}}"""
        ) as IncomingMessage.Command
        val sendCmd = ProtocolCodec.parseCommandPayload(sendMsg.type, sendMsg.payload)
            as CommandPayload.SendSms
        assertEquals(1, sendCmd.slotIndex)
        assertEquals("+1555", sendCmd.to)
        assertEquals("Keepalive", sendCmd.body)
    }

    @Test
    fun `set_nickname rejects missing null or non-string nickname`() {
        val cases = listOf(
            """{"slot_index":0,"se_index":0,"iccid":"8901"}""",
            """{"slot_index":0,"se_index":0,"iccid":"8901","nickname":null}""",
            """{"slot_index":0,"se_index":0,"iccid":"8901","nickname":123}"""
        )
        for (raw in cases) {
            try {
                ProtocolCodec.parseCommandPayload("set_nickname", JSONObject(raw))
                fail("Expected INVALID_ARGS for $raw")
            } catch (e: GatewayCommandException) {
                assertEquals("INVALID_ARGS", e.code)
            }
        }
    }

    @Test(expected = GatewayCommandException::class)
    fun `parseIncomingMessage rejects command missing id`() {
        ProtocolCodec.parseIncomingMessage("""{"type":"get_status","ts":1,"payload":{}}""")
    }

    @Test(expected = GatewayCommandException::class)
    fun `parseCommandPayload rejects invalid slot_index`() {
        ProtocolCodec.parseCommandPayload("list_profiles", JSONObject().put("slot_index", 2))
    }

    @Test
    fun `micro_data_ping parsing defaults clamping validation and encoding`() {
        val msgDefault = ProtocolCodec.parseIncomingMessage(
            """{"type":"micro_data_ping","id":"u6","ts":1,"payload":{}}"""
        ) as IncomingMessage.Command
        val defaultCmd = ProtocolCodec.parseCommandPayload(msgDefault.type, msgDefault.payload)
            as CommandPayload.MicroDataPing
        assertEquals(0, defaultCmd.slotIndex)
        assertEquals("https://connectivitycheck.gstatic.com/generate_204", defaultCmd.url)
        assertEquals(20_000L, defaultCmd.timeoutMs)

        val customCmd = ProtocolCodec.parseCommandPayload(
            "micro_data_ping",
            JSONObject("""{"slot_index":1,"url":"http://example.com/ping","timeout_ms":1000}""")
        ) as CommandPayload.MicroDataPing
        assertEquals(1, customCmd.slotIndex)
        assertEquals("http://example.com/ping", customCmd.url)
        assertEquals(5_000L, customCmd.timeoutMs)

        val clampedHigh = ProtocolCodec.parseCommandPayload(
            "micro_data_ping",
            JSONObject("""{"slot_index":0,"timeout_ms":120000}""")
        ) as CommandPayload.MicroDataPing
        assertEquals(60_000L, clampedHigh.timeoutMs)

        val invalidPayloads = listOf(
            """{"slot_index":2}""",
            """{"url":"ftp://example.com"}""",
            """{"url":123}"""
        )
        for (raw in invalidPayloads) {
            try {
                ProtocolCodec.parseCommandPayload("micro_data_ping", JSONObject(raw))
                fail("Expected INVALID_ARGS for $raw")
            } catch (e: GatewayCommandException) {
                assertEquals("INVALID_ARGS", e.code)
            }
        }

        val encoded = ProtocolCodec.encodeMicroDataPingData(
            MicroDataPingResult(
                ok = true,
                slotIndex = 0,
                subId = 2,
                httpStatus = 204,
                elapsedMs = 420L,
                url = "https://connectivitycheck.gstatic.com/generate_204"
            )
        )
        assertTrue(encoded.getBoolean("ok"))
        assertEquals(0, encoded.getInt("slot_index"))
        assertEquals(2, encoded.getInt("sub_id"))
        assertEquals(204, encoded.getInt("http_status"))
        assertEquals(420L, encoded.getLong("elapsed_ms"))
        assertEquals("https://connectivitycheck.gstatic.com/generate_204", encoded.getString("url"))
    }

    @Test
    fun `dial_hangup parsing defaults clamping validation and encoding`() {
        val msgDefault = ProtocolCodec.parseIncomingMessage(
            """{"type":"dial_hangup","id":"u7","ts":1,"payload":{"to":"+447700900123"}}"""
        ) as IncomingMessage.Command
        val defaultCmd = ProtocolCodec.parseCommandPayload(msgDefault.type, msgDefault.payload)
            as CommandPayload.DialHangup
        assertEquals(0, defaultCmd.slotIndex)
        assertEquals("+447700900123", defaultCmd.to)
        assertEquals(8, defaultCmd.ringSecs)

        val clampedLow = ProtocolCodec.parseCommandPayload(
            "dial_hangup",
            JSONObject("""{"slot_index":1,"to":" +15551234567 ","ring_secs":1}""")
        ) as CommandPayload.DialHangup
        assertEquals(1, clampedLow.slotIndex)
        assertEquals("+15551234567", clampedLow.to)
        assertEquals(3, clampedLow.ringSecs)

        val clampedHigh = ProtocolCodec.parseCommandPayload(
            "dial_hangup",
            JSONObject("""{"to":"+15551234567","ring_secs":99}""")
        ) as CommandPayload.DialHangup
        assertEquals(30, clampedHigh.ringSecs)

        val invalidPayloads = listOf(
            """{"slot_index":0}""",
            """{"slot_index":0,"to":null}""",
            """{"slot_index":0,"to":"   "}""",
            """{"slot_index":0,"to":12345}""",
            """{"slot_index":2,"to":"+15551234567"}"""
        )
        for (raw in invalidPayloads) {
            try {
                ProtocolCodec.parseCommandPayload("dial_hangup", JSONObject(raw))
                fail("Expected INVALID_ARGS for $raw")
            } catch (e: GatewayCommandException) {
                assertEquals("INVALID_ARGS", e.code)
            }
        }

        val encoded = ProtocolCodec.encodeDialHangupData(
            DialHangupResult(
                dialed = true,
                hungUp = true,
                slotIndex = 0,
                subId = 2,
                elapsedMs = 8150L
            )
        )
        assertTrue(encoded.getBoolean("dialed"))
        assertTrue(encoded.getBoolean("hung_up"))
        assertEquals(0, encoded.getInt("slot_index"))
        assertEquals(2, encoded.getInt("sub_id"))
        assertEquals(8150L, encoded.getLong("elapsed_ms"))
    }

    @Test
    fun `phase 2b call_state and call control parsing validation and encoding`() {
        assertTrue(ProtocolCodec.SUPPORTED_COMMANDS.contains("call_dial"))
        assertTrue(ProtocolCodec.SUPPORTED_COMMANDS.contains("call_answer"))
        assertTrue(ProtocolCodec.SUPPORTED_COMMANDS.contains("call_hangup"))
        assertTrue(ProtocolCodec.SUPPORTED_COMMANDS.contains("get_call_state"))

        val activeEvent = CallStateEvent(
            state = "ringing",
            number = "+15551234567",
            slotIndex = 0,
            subId = 2,
            direction = "in",
            startedAt = 1796091000000L
        )
        val rawCallState = ProtocolCodec.encodeCallState(activeEvent, ts = 1796091000000L)
        val callStateRoot = JSONObject(rawCallState)
        assertEquals("call_state", callStateRoot.getString("type"))
        assertFalse(callStateRoot.has("id"))
        assertEquals(1796091000000L, callStateRoot.getLong("ts"))
        val cp = callStateRoot.getJSONObject("payload")
        assertEquals("ringing", cp.getString("state"))
        assertEquals("+15551234567", cp.getString("number"))
        assertEquals(0, cp.getInt("slot_index"))
        assertEquals(2, cp.getInt("sub_id"))
        assertEquals("in", cp.getString("direction"))
        assertEquals(1796091000000L, cp.getLong("started_at"))

        val idleData = ProtocolCodec.encodeCallStateData(
            CallStateEvent(
                state = "idle",
                number = "",
                slotIndex = null,
                subId = null,
                direction = "unknown",
                startedAt = null
            )
        )
        assertEquals("idle", idleData.getString("state"))
        assertEquals("", idleData.getString("number"))
        assertTrue(idleData.isNull("slot_index"))
        assertTrue(idleData.isNull("sub_id"))
        assertEquals("unknown", idleData.getString("direction"))
        assertTrue(idleData.isNull("started_at"))

        val dialMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"call_dial","id":"c1","ts":1,"payload":{"slot_index":1,"to":" +15551234567 "}}"""
        ) as IncomingMessage.Command
        val dialCmd = ProtocolCodec.parseCommandPayload(dialMsg.type, dialMsg.payload)
            as CommandPayload.CallDial
        assertEquals(1, dialCmd.slotIndex)
        assertEquals("+15551234567", dialCmd.to)

        val dialDefaultSlot = ProtocolCodec.parseCommandPayload(
            "call_dial",
            JSONObject("""{"to":"+15550001111"}""")
        ) as CommandPayload.CallDial
        assertEquals(0, dialDefaultSlot.slotIndex)
        assertEquals("+15550001111", dialDefaultSlot.to)

        val invalidDialPayloads = listOf(
            """{"slot_index":0}""",
            """{"slot_index":0,"to":null}""",
            """{"slot_index":0,"to":"   "}""",
            """{"slot_index":0,"to":123}""",
            """{"slot_index":2,"to":"+15551234567"}"""
        )
        for (raw in invalidDialPayloads) {
            try {
                ProtocolCodec.parseCommandPayload("call_dial", JSONObject(raw))
                fail("Expected INVALID_ARGS for $raw")
            } catch (e: GatewayCommandException) {
                assertEquals("INVALID_ARGS", e.code)
            }
        }

        val answerMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"call_answer","id":"c2","ts":1,"payload":{}}"""
        ) as IncomingMessage.Command
        assertTrue(ProtocolCodec.parseCommandPayload(answerMsg.type, answerMsg.payload) is CommandPayload.CallAnswer)

        val hangupMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"call_hangup","id":"c3","ts":1,"payload":{}}"""
        ) as IncomingMessage.Command
        assertTrue(ProtocolCodec.parseCommandPayload(hangupMsg.type, hangupMsg.payload) is CommandPayload.CallHangup)

        val getStateMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"get_call_state","id":"c4","ts":1,"payload":{}}"""
        ) as IncomingMessage.Command
        assertTrue(ProtocolCodec.parseCommandPayload(getStateMsg.type, getStateMsg.payload) is CommandPayload.GetCallState)

        val dialData = ProtocolCodec.encodeCallDialData(CallDialResult(dialed = true, slotIndex = 0, subId = 2))
        assertTrue(dialData.getBoolean("dialed"))
        assertEquals(0, dialData.getInt("slot_index"))
        assertEquals(2, dialData.getInt("sub_id"))

        val ansData = ProtocolCodec.encodeCallAnswerData(true)
        assertTrue(ansData.getBoolean("answered"))

        val hupData = ProtocolCodec.encodeCallHangupData(true)
        assertTrue(hupData.getBoolean("hung_up"))
    }

    @Test
    fun `adb_wifi commands parsing validation and null encoding`() {
        assertTrue(ProtocolCodec.SUPPORTED_COMMANDS.contains("get_adb_wifi"))
        assertTrue(ProtocolCodec.SUPPORTED_COMMANDS.contains("set_wireless_adb"))

        val getMsg = ProtocolCodec.parseIncomingMessage(
            """{"type":"get_adb_wifi","id":"a1","ts":1,"payload":{}}"""
        ) as IncomingMessage.Command
        assertTrue(ProtocolCodec.parseCommandPayload(getMsg.type, getMsg.payload) is CommandPayload.GetAdbWifi)

        val setDefaultRediscover = ProtocolCodec.parseIncomingMessage(
            """{"type":"set_wireless_adb","id":"a2","ts":1,"payload":{"enabled":true}}"""
        ) as IncomingMessage.Command
        val cmdDefault = ProtocolCodec.parseCommandPayload(
            setDefaultRediscover.type,
            setDefaultRediscover.payload
        ) as CommandPayload.SetWirelessAdb
        assertTrue(cmdDefault.enabled)
        assertTrue(cmdDefault.rediscover)
        assertEquals(0, cmdDefault.ttlSeconds)

        val cmdExplicit = ProtocolCodec.parseCommandPayload(
            "set_wireless_adb",
            JSONObject("""{"enabled":false,"rediscover":false,"ttl_seconds":0}""")
        ) as CommandPayload.SetWirelessAdb
        assertFalse(cmdExplicit.enabled)
        assertFalse(cmdExplicit.rediscover)
        assertEquals(0, cmdExplicit.ttlSeconds)

        val cmdValidTtl = ProtocolCodec.parseCommandPayload(
            "set_wireless_adb",
            JSONObject("""{"enabled":true,"rediscover":true,"ttl_seconds":300}""")
        ) as CommandPayload.SetWirelessAdb
        assertTrue(cmdValidTtl.enabled)
        assertTrue(cmdValidTtl.rediscover)
        assertEquals(300, cmdValidTtl.ttlSeconds)

        val cmdNegativeTtl = ProtocolCodec.parseCommandPayload(
            "set_wireless_adb",
            JSONObject("""{"enabled":true,"ttl_seconds":-25}""")
        ) as CommandPayload.SetWirelessAdb
        assertEquals(0, cmdNegativeTtl.ttlSeconds)

        val cmdOverMaxTtl = ProtocolCodec.parseCommandPayload(
            "set_wireless_adb",
            JSONObject("""{"enabled":true,"ttl_seconds":9999}""")
        ) as CommandPayload.SetWirelessAdb
        assertEquals(3600, cmdOverMaxTtl.ttlSeconds)

        val cmdNullRediscover = ProtocolCodec.parseCommandPayload(
            "set_wireless_adb",
            JSONObject("""{"enabled":true,"rediscover":null,"ttl_seconds":null}""")
        ) as CommandPayload.SetWirelessAdb
        assertTrue(cmdNullRediscover.enabled)
        assertTrue(cmdNullRediscover.rediscover)
        assertEquals(0, cmdNullRediscover.ttlSeconds)

        val invalidSetPayloads = listOf(
            """{}""",
            """{"enabled":null}""",
            """{"enabled":"true"}""",
            """{"enabled":1}""",
            """{"enabled":{}}""",
            """{"enabled":true,"rediscover":"false"}""",
            """{"enabled":true,"rediscover":0}""",
            """{"enabled":true,"rediscover":[]}""",
            """{"enabled":true,"ttl_seconds":"300"}""",
            """{"enabled":true,"ttl_seconds":"abc"}""",
            """{"enabled":true,"ttl_seconds":true}""",
            """{"enabled":true,"ttl_seconds":12.5}""",
            """{"enabled":true,"ttl_seconds":{}}""",
            """{"enabled":true,"ttl_seconds":[]}"""
        )
        for (raw in invalidSetPayloads) {
            try {
                ProtocolCodec.parseCommandPayload("set_wireless_adb", JSONObject(raw))
                fail("Expected INVALID_ARGS for $raw")
            } catch (e: GatewayCommandException) {
                assertEquals("INVALID_ARGS", e.code)
            }
        }

        val activeWindowRem = AdbWifiWindow.remainingSeconds(
            expiryWallMs = 1796091300000L,
            nowMs = 1796091015000L
        )
        val fullState = AdbWifiState(
            granted = true,
            enabled = true,
            ip = "192.168.1.50",
            port = 37123,
            ssid = "Office-5G",
            updatedAt = 1796091000000L,
            reason = null,
            grantCommand = "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
            windowRemainingSecs = activeWindowRem
        )
        val encodedFull = ProtocolCodec.encodeAdbWifiData(fullState)
        assertTrue(encodedFull.getBoolean("granted"))
        assertTrue(encodedFull.getBoolean("enabled"))
        assertEquals("192.168.1.50", encodedFull.getString("ip"))
        assertEquals(37123, encodedFull.getInt("port"))
        assertEquals("Office-5G", encodedFull.getString("ssid"))
        assertEquals(1796091000000L, encodedFull.getLong("updated_at"))
        assertTrue(encodedFull.has("reason"))
        assertTrue(encodedFull.isNull("reason"))
        assertEquals(
            "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
            encodedFull.getString("grant_command")
        )
        assertEquals(285, encodedFull.getInt("window_remaining_secs"))

        val expiredState = AdbWifiState(
            granted = true,
            enabled = false,
            ip = "192.168.1.50",
            port = null,
            ssid = "Office-5G",
            updatedAt = 1796091300000L,
            reason = "按需窗口已到期，无线调试已自动关闭",
            grantCommand = "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS",
            windowRemainingSecs = AdbWifiWindow.remainingSeconds(1796091300000L, 1796091300000L)
        )
        val encodedExpired = ProtocolCodec.encodeAdbWifiData(expiredState)
        assertFalse(encodedExpired.getBoolean("enabled"))
        assertTrue(encodedExpired.isNull("port"))
        assertEquals(0, encodedExpired.getInt("window_remaining_secs"))

        val nullState = AdbWifiState(
            granted = false,
            enabled = false,
            ip = null,
            port = null,
            ssid = null,
            updatedAt = 1796091005000L,
            reason = "未授予 WRITE_SECURE_SETTINGS",
            grantCommand = "adb shell pm grant com.eligw.simgateway android.permission.WRITE_SECURE_SETTINGS"
        )
        val encodedNulls = ProtocolCodec.encodeAdbWifiData(nullState)
        assertFalse(encodedNulls.getBoolean("granted"))
        assertFalse(encodedNulls.getBoolean("enabled"))
        assertTrue(encodedNulls.has("ip") && encodedNulls.isNull("ip"))
        assertTrue(encodedNulls.has("port") && encodedNulls.isNull("port"))
        assertTrue(encodedNulls.has("ssid") && encodedNulls.isNull("ssid"))
        assertEquals("未授予 WRITE_SECURE_SETTINGS", encodedNulls.getString("reason"))
        assertEquals(0, encodedNulls.getInt("window_remaining_secs"))

        val statusWithAdb = ProtocolCodec.encodeStatusData(
            StatusSnapshot(
                batteryPct = 90,
                charging = false,
                slots = emptyList(),
                signingSha1 = "AABB",
                adbWifi = fullState
            )
        )
        assertTrue(statusWithAdb.has("adb_wifi"))
        val adbObj = statusWithAdb.getJSONObject("adb_wifi")
        assertEquals(37123, adbObj.getInt("port"))
        assertEquals(285, adbObj.getInt("window_remaining_secs"))
        assertTrue(adbObj.has("reason") && adbObj.isNull("reason"))

        val statusWithoutAdb = ProtocolCodec.encodeStatusData(
            StatusSnapshot(batteryPct = 90, charging = false, slots = emptyList())
        )
        assertFalse(statusWithoutAdb.has("adb_wifi"))
    }
}
