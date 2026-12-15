package com.eligw.simgateway.config

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Test

class WebSocketUrlBuilderTest {

    @Test
    fun `puts token only in Authorization Bearer header and strips token query param`() {
        val t1 = WebSocketUrlBuilder.build("ws://127.0.0.1:8787/ws/agent", "my-secret")
        assertEquals("ws://127.0.0.1:8787/ws/agent", t1.url)
        assertEquals("ws://127.0.0.1:8787/ws/agent", t1.redactedUrl)
        assertEquals("my-secret", t1.bearerToken)
        assertFalse(t1.url.contains("token="))

        val t2 = WebSocketUrlBuilder.build(
            "wss://gw.example.com/ws/agent?foo=1&token=old-secret&bar=2",
            "new-secret"
        )
        assertEquals("wss://gw.example.com/ws/agent?foo=1&bar=2", t2.url)
        assertEquals("wss://gw.example.com/ws/agent?foo=1&bar=2", t2.redactedUrl)
        assertEquals("new-secret", t2.bearerToken)
    }

    @Test
    fun `adds default ws scheme and path for bare host port`() {
        val target = WebSocketUrlBuilder.build("192.168.1.10:8787", "tok+1")
        assertEquals("ws://192.168.1.10:8787/ws/agent", target.url)
        assertEquals("tok+1", target.bearerToken)
    }

    @Test
    fun `preserves and redacts embedded query token only when header token is blank`() {
        val target = WebSocketUrlBuilder.build("wss://gw.example.com/ws/agent?token=abc&v=1", "")
        assertEquals("wss://gw.example.com/ws/agent?token=abc&v=1", target.url)
        assertEquals("wss://gw.example.com/ws/agent?token=***&v=1", target.redactedUrl)
        assertNull(target.bearerToken)
    }

    @Test(expected = IllegalArgumentException::class)
    fun `rejects http scheme`() {
        WebSocketUrlBuilder.build("http://127.0.0.1:8787/ws/agent", "secret")
    }

    @Test(expected = IllegalArgumentException::class)
    fun `rejects https scheme`() {
        WebSocketUrlBuilder.build("https://gw.example.com/ws/agent", "secret")
    }

    @Test(expected = IllegalArgumentException::class)
    fun `rejects ftp scheme`() {
        WebSocketUrlBuilder.build("ftp://gw.example.com/ws/agent", "secret")
    }

    @Test(expected = IllegalArgumentException::class)
    fun `rejects url without host`() {
        WebSocketUrlBuilder.build("ws:///ws/agent", "secret")
    }
}
