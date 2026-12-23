package com.elink.client

import android.content.Context
import android.content.RestrictionsManager
import android.os.Build
import android.security.KeyChain
import java.net.InetSocketAddress
import java.net.Socket
import java.security.KeyStore
import java.security.Principal
import java.security.PrivateKey
import java.security.cert.CertificateException
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import javax.net.ssl.*

// Only these local, fixed messages can reach the status bar. Never display a provider's exception.
internal class IdentityFailure(val reason: String) : SSLHandshakeException(reason)

private inline fun <T> managedPart(error: String, load: () -> T): T = try {
    load()
} catch (e: InterruptedException) {
    Thread.currentThread().interrupt()
    throw e
} catch (_: Exception) {
    throw IdentityFailure(error)
}

internal fun managedRoot(pem: String?, ownerAdvertised: Boolean): X509Certificate {
    if (pem == null) {
        val reason = if (ownerAdvertised) "手机无法独立核验设备归属" else "电脑端不支持个人设备直连"
        throw IdentityFailure("$reason，手机未配置受管信任根")
    }
    return managedPart("受管信任根无效或已过期") {
        val ca = CertificateFactory.getInstance("X.509").generateCertificate(pem.byteInputStream()) as X509Certificate
        ca.checkValidity()
        require(ca.basicConstraints >= 0)
        ca
    }
}

/** An administrator grants this app a client key and an Elink-only CA, not per-host pins. */
internal class DesktopTls(private val context: Context, private val peer: Peer) {
    private val raw = Socket()
    private val alias = "elink-tls-client-v1"
    fun close() = raw.close()

    // Called on Dispatchers.IO. KeyChain reads only an already granted key; never launch a picker.
    private fun identity(): X509KeyManager {
        val store = managedPart("无法读取手机受管密钥库") {
            KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        }
        val stored = managedPart("无法读取受管设备证书") { store.getCertificateChain(alias)?.takeIf { it.size > 1 } }
        val chain = managedPart("缺少受管设备证书或未获读取权限") {
            stored?.map { it as X509Certificate }?.toTypedArray()
                ?: requireNotNull(KeyChain.getCertificateChain(context, alias)?.takeIf { it.isNotEmpty() })
        }
        managedPart("受管设备证书已过期或尚未生效") { chain.forEach { it.checkValidity() } }
        val key = managedPart("缺少受管设备私钥或未获使用权限") {
            if (stored != null) store.getKey(alias, null) as PrivateKey
            else requireNotNull(KeyChain.getPrivateKey(context, alias))
        }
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
        val pem = managedPart("无法读取手机受管配置") {
            val policy = requireNotNull(context.getSystemService(RestrictionsManager::class.java)).applicationRestrictions
            if (policy.containsKey("elink_ca_pem")) policy.getString("elink_ca_pem").orEmpty() else null
        }
        val ca = managedRoot(pem, peer.mobileOwner)
        val client = identity()
        return managedPart("无法初始化受管加密连接") {
            val roots = KeyStore.getInstance(KeyStore.getDefaultType()).apply {
                load(null, null)
                setCertificateEntry("elink", ca)
            }
            val trust = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm()).apply { init(roots) }
            SSLContext.getInstance("TLS").apply { init(arrayOf(client), trust.trustManagers, null) }
        }
    }

    fun connect(): SSLSocket {
        check(Build.VERSION.SDK_INT >= 31) { "远控需要 Android 12 或更高版本" }
        peer.route?.checkActive()
        val tls = managedContext()
        peer.route?.bind(raw)
        raw.connect(InetSocketAddress(peer.address, peer.port), 5000)
        raw.tcpNoDelay = true
        val socket = tls.socketFactory.createSocket(raw, peer.address, peer.port, true) as SSLSocket
        socket.enabledProtocols = arrayOf("TLSv1.3")
        socket.soTimeout = 8000
        try {
            socket.startHandshake()
        } catch (failure: SSLHandshakeException) {
            if (failure.cause is CertificateException) {
                throw IdentityFailure("电脑证书验证失败，请检查受管信任根和证书有效期")
            }
            throw failure
        }
        peer.route?.checkActive()
        val cert = socket.session.peerCertificates.first() as X509Certificate
        // The discovery address can change; only the signed URI identifies the selected host.
        if (!matchesDesktop(cert.subjectAlternativeNames, peer.id)) {
            socket.close()
            throw IdentityFailure("电脑证书与目标设备不匹配")
        }
        socket.soTimeout = 30000
        return socket
    }
}

internal fun matchesDesktop(names: Collection<List<*>>?, id: String): Boolean =
    id.isNotEmpty() && names?.any { it.size == 2 && it[0] == 6 && it[1] == "urn:elink:host:$id" } == true
