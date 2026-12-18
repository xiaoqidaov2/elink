package com.elink.client

import android.content.Context
import android.net.ssl.SSLSockets
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import java.net.InetSocketAddress
import java.net.Socket
import java.security.KeyPairGenerator
import java.security.KeyStore
import java.security.MessageDigest
import java.security.Principal
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import java.security.spec.ECGenParameterSpec
import javax.net.ssl.*
import javax.security.auth.x500.X500Principal

/** Only the current TLS channel can be approved. Discovery identifiers are not credentials. */
internal class DesktopTls(context: Context, private val peer: Peer) {
    private val pins = context.getSharedPreferences("desktop-pins", Context.MODE_PRIVATE)
    private val raw = Socket()
    private var fingerprint = ""
    var identityChanged = false
        private set
    var code = ""
        private set
    val known get() = fingerprint.isNotEmpty() && pins.getString(peer.id, null) == fingerprint
    fun remember() {
        check(fingerprint.isNotEmpty())
        pins.edit().putString(peer.id, fingerprint).apply()
    }
    fun close() = raw.close()

    private fun identity(): X509KeyManager {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val alias = "elink-tls-client-v1"
        if (!store.containsAlias(alias)) {
            val spec = KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_SIGN)
                .setAlgorithmParameterSpec(ECGenParameterSpec("secp256r1"))
                // Conscrypt signs the already hashed TLS transcript with NONEwithECDSA.
                .setDigests(KeyProperties.DIGEST_SHA256, KeyProperties.DIGEST_NONE)
                .setCertificateSubject(X500Principal("CN=Elink Android"))
                .build()
            KeyPairGenerator.getInstance("EC", "AndroidKeyStore").apply {
                initialize(spec)
                generateKeyPair()
            }
        }
        return object : X509KeyManager {
            override fun chooseClientAlias(types: Array<out String>, issuers: Array<out Principal>?, socket: Socket?) =
                alias.takeIf { "EC" in types }
            override fun getClientAliases(type: String, issuers: Array<out Principal>?) =
                if (type == "EC") arrayOf(alias) else null
            override fun getCertificateChain(name: String) = if (name == alias)
                arrayOf(store.getCertificate(alias) as X509Certificate) else null
            override fun getPrivateKey(name: String) = if (name == alias)
                store.getKey(alias, null) as java.security.PrivateKey else null
            override fun getServerAliases(type: String, issuers: Array<out Principal>?) = null
            override fun chooseServerAlias(type: String, issuers: Array<out Principal>?, socket: Socket?) = null
        }
    }

    fun connect(): SSLSocket {
        check(Build.VERSION.SDK_INT >= 31) { "远控需要 Android 12 或更高版本" }
        val trust = object : X509TrustManager {
            override fun getAcceptedIssuers() = emptyArray<X509Certificate>()
            override fun checkClientTrusted(chain: Array<X509Certificate>, auth: String) {
                throw CertificateException("Client only")
            }
            override fun checkServerTrusted(chain: Array<X509Certificate>, auth: String) {
                val cert = chain.singleOrNull() ?: throw CertificateException("无效证书链")
                cert.checkValidity()
                cert.verify(cert.publicKey)
                fingerprint = MessageDigest.getInstance("SHA-256").digest(cert.encoded).hex()
                if (pins.contains(peer.id) && !known) {
                    identityChanged = true
                    throw CertificateException("电脑身份已变化")
                }
            }
        }
        val tls = SSLContext.getInstance("TLS").apply {
            init(arrayOf(identity()), arrayOf(trust), null)
        }
        raw.connect(InetSocketAddress(peer.address, peer.port), 5000)
        raw.tcpNoDelay = true
        val socket = tls.socketFactory.createSocket(raw, peer.address, peer.port, true) as SSLSocket
        socket.enabledProtocols = arrayOf("TLSv1.3")
        socket.soTimeout = 8000
        socket.startHandshake()
        check(fingerprint.isNotEmpty() && SSLSockets.isSupportedSocket(socket))
        code = checkNotNull(SSLSockets.exportKeyingMaterial(socket, "EXPORTER-Elink-desktop-v1", null, 4))
            .hex().chunked(4).joinToString(" ")
        socket.soTimeout = 30000
        return socket
    }
    private fun ByteArray.hex() = joinToString("") { "%02X".format(it) }
}
