package net.typeblog.lpac_jni.impl

import android.net.Uri
import android.util.Log
import androidx.core.net.toUri
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import net.typeblog.lpac_jni.HttpInterface
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.URL
import java.net.URLConnection
import java.security.SecureRandom
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.TrustManager
import javax.net.ssl.TrustManagerFactory


class HttpInterfaceImpl(
    private val verboseLoggingFlow: Flow<Boolean>,
    private val ignoreTLSCertificateFlow: Flow<Boolean>,
    private val httpProxyFlow: Flow<String>
) : HttpInterface {
    companion object {
        private const val TAG = "HttpInterfaceImpl"
        private const val CONNECT_TIMEOUT_MS = 20_000
        private const val READ_TIMEOUT_MS = 45_000
    }

    private lateinit var trustManagers: Array<TrustManager>

    override fun transmit(
        url: String,
        tx: ByteArray,
        headers: Array<String>
    ): HttpInterface.HttpResponse {
        Log.d(TAG, "transmit(url = $url)")

        if (runBlocking { verboseLoggingFlow.first() }) {
            Log.d(TAG, "HTTP tx = ${tx.decodeToString(throwOnInvalidSequence = false)}")
        }

        val parsedUrl = URL(url)
        if (parsedUrl.protocol != "https") {
            throw IllegalArgumentException("SM-DP+ servers must use the HTTPS protocol")
        }

        var conn: HttpsURLConnection? = null
        try {
            val proxy = runBlocking { httpProxyFlow.first().toUri().normalizeScheme() }
            conn = (parsedUrl.openConnection(proxy) as HttpsURLConnection).apply {
                connectTimeout = CONNECT_TIMEOUT_MS
                readTimeout = READ_TIMEOUT_MS
                sslSocketFactory = getSocketFactory()
                requestMethod = "POST"
                doInput = true
                doOutput = true
            }

            for (h in headers) {
                val s = h.split(":", limit = 2)
                if (s.size == 2) {
                    conn.setRequestProperty(s[0], s[1])
                }
            }

            conn.outputStream.use { out ->
                out.write(tx)
                out.flush()
            }

            val code = conn.responseCode
            Log.d(TAG, "transmit responseCode = $code")

            val stream = if (code >= 400) conn.errorStream ?: conn.inputStream else conn.inputStream
            val bytes = (stream?.use { it.readBytes() } ?: ByteArray(0)).also {
                if (runBlocking { verboseLoggingFlow.first() }) {
                    Log.d(
                        TAG,
                        "HTTP response body = ${it.decodeToString(throwOnInvalidSequence = false)}"
                    )
                }
            }

            return HttpInterface.HttpResponse(code, bytes)
        } catch (e: Exception) {
            e.printStackTrace()
            throw e
        } finally {
            runCatching { conn?.disconnect() }
        }
    }

    private fun getSocketFactory(): SSLSocketFactory {
        val trustManagers =
            if (runBlocking { ignoreTLSCertificateFlow.first() }) {
                arrayOf(AllowAllTrustManager())
            } else {
                this.trustManagers
            }
        val sslContext = SSLContext.getInstance("TLS")
        sslContext.init(null, trustManagers, SecureRandom())
        return sslContext.socketFactory
    }

    private fun URL.openConnection(proxy: Uri): URLConnection {
        if (proxy.scheme == null || proxy.host == null || proxy.port == -1) return openConnection()
        val type = when (proxy.scheme) {
            "http", "https" -> Proxy.Type.HTTP
            "socks", "socks5" -> Proxy.Type.SOCKS
            "direct" -> return openConnection(Proxy.NO_PROXY)
            else -> return openConnection() // fallback to system proxy
        }
        val proxy = Proxy(type, /* sa = */ InetSocketAddress(/* hostname = */ proxy.host, proxy.port))
        return openConnection(proxy)
    }

    override fun usePublicKeyIds(pkids: Array<String>) {
        val trustManagerFactory = TrustManagerFactory.getInstance("PKIX").apply {
            init(keyIdToKeystore(pkids))
        }
        trustManagers = trustManagerFactory.trustManagers
    }
}
