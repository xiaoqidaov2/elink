package com.elink.client

import android.content.Context
import android.content.RestrictionsManager
import android.os.Build
import android.security.KeyChain
import java.net.InetSocketAddress
import java.net.Socket
import java.security.KeyStore
import java.security.Principal
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import javax.net.ssl.*

/** An administrator grants this app a client key and an Elink-only CA, not per-host pins. */
internal class DesktopTls(private val context: Context, private val peer: Peer) {
    private val raw = Socket()
    private val alias = "elink-tls-client-v1"
    var identityError: String? = null
        private set
    fun close() = raw.close()

    // Called on Dispatchers.IO. KeyChain reads only an already granted key; never launch a picker.
    private fun identity(): X509KeyManager {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val managed = store.getCertificateChain(alias)?.size?.let { it > 1 } == true
        val chain = if (managed) store.getCertificateChain(alias).map { it as X509Certificate }.toTypedArray()
            else KeyChain.getCertificateChain(context, alias) ?: throw SSLHandshakeException("缺少受管证书")
        val key = if (managed) store.getKey(alias, null) as java.security.PrivateKey
            else KeyChain.getPrivateKey(context, alias) ?: throw SSLHandshakeException("缺少受管身份")
        chain.first().checkValidity()
        return object : X509KeyManager {
            override fun chooseClientAlias(types: Array<out String>, issuers: Array<out Principal>?, socket: Socket?) =
                alias.takeIf { key.algorithm in types }
            override fun getClientAliases(type: String, issuers: Array<out Principal>?) =
                if (type == key.algorithm) arrayOf(alias) else null
            override fun getCertificateChain(name: String) = if (name == alias) chain else null
            override fun getPrivateKey(name: String) = if (name == alias) key else null
            override fun getServerAliases(type: String, issuers: Array<out Principal>?) = null
            override fun chooseServerAlias(type: String, issuers: Array<out Principal>?, socket: Socket?) = null
        }
    }

    private fun managedContext(): SSLContext {
        val policy = context.getSystemService(RestrictionsManager::class.java).applicationRestrictions
        val pem = policy.getString("elink_ca_pem") ?: throw SSLHandshakeException("缺少受管信任根")
        val ca = CertificateFactory.getInstance("X.509").generateCertificate(pem.byteInputStream()) as X509Certificate
        ca.checkValidity()
        require(ca.basicConstraints >= 0)
        val roots = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
            load(null, null)
            setCertificateEntry("elink", ca)
        }
        val trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm()).apply { init(roots) }
        return SSLContext.getInstance("TLS").apply { init(arrayOf(identity()), trust.trustManagers, null) }
    }

    fun connect(): SSLSocket {
        check(Build.VERSION.SDK_INT >= 31) { "远控需要 Android 12 或更高版本" }
        val tls = try { managedContext() } catch (e: Exception) {
            identityError = "没有可用的受管设备证书或信任根"
            throw SSLHandshakeException(identityError).apply { initCause(e) }
        }
        raw.connect(InetSocketAddress(peer.address, peer.port), 5000)
        raw.tcpNoDelay = true
        val socket = tls.socketFactory.createSocket(raw, peer.address, peer.port, true) as SSLSocket
        socket.enabledProtocols = arrayOf("TLSv1.3")
        socket.soTimeout = 8000
        socket.startHandshake()
        val cert = socket.session.peerCertificates.first() as X509Certificate
        // The discovery address can change; only the signed URI identifies the selected host.
        if (!matchesDesktop(cert.subjectAlternativeNames, peer.id)) {
            identityError = "电脑证书与目标设备不匹配"
            socket.close()
            throw SSLHandshakeException(identityError)
        }
        socket.soTimeout = 30000
        return socket
    }
}

internal fun matchesDesktop(names: Collection<List<*>>?, id: String): Boolean =
    id.isNotEmpty() && names?.any { it.size == 2 && it[0] == 6 && it[1] == "urn:elink:host:$id" } == true
