package com.elink.client

import android.Manifest
import android.content.Context
import android.content.pm.ApplicationInfo
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Build
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.SocketTimeoutException
import kotlinx.coroutines.*

internal fun isDebugAvd(debuggable: Boolean, hardware: String, product: String): Boolean =
    debuggable && hardware == "ranchu" && product.startsWith("sdk_gphone")

internal fun discoveryGateway(gateways: Sequence<InetAddress?>): InetAddress? =
    gateways.firstOrNull {
        it is Inet4Address && !it.isAnyLocalAddress && !it.isLoopbackAddress &&
            !it.isMulticastAddress && it.hostAddress != "255.255.255.255"
    }

internal class DiscoveryClient(private val local: String, private val context: Context) {
    private val debugAvd = isDebugAvd(
        context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0,
        Build.HARDWARE, Build.PRODUCT
    )

    private fun emulatorGateway(): InetAddress? {
        if (context.checkSelfPermission(Manifest.permission.ACCESS_NETWORK_STATE) !=
            PackageManager.PERMISSION_GRANTED) return null
        val manager = context.getSystemService(ConnectivityManager::class.java) ?: return null
        val network = manager.activeNetwork ?: return null
        val capabilities = manager.getNetworkCapabilities(network) ?: return null
        if (!capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)) return null
        val links = manager.getLinkProperties(network) ?: return null
        return discoveryGateway(links.routes.asSequence().filter { it.isDefaultRoute }.map { it.gateway })
    }

    private fun receive(socket: DatagramSocket, buffer: ByteArray, expected: InetAddress? = null): Peer? {
        val packet = DatagramPacket(buffer, buffer.size)
        socket.receive(packet)
        if (expected != null && packet.address != expected) return null
        val source = packet.address.hostAddress ?: return null
        return try {
            Wire.announcement(buffer.copyOf(packet.length), source)?.takeIf { it.id != local }
        } catch (_: java.nio.charset.CharacterCodingException) { null }
        catch (_: RuntimeException) { null }
    }

    // AVD 广播和单播复用源端口时，回包可能丢失。独立查询不改变广播接收路径。
    private fun queryEmulatorHost(payload: ByteArray, buffer: ByteArray): Peer? {
        if (!debugAvd) return null
        return try {
            val gateway = emulatorGateway() ?: return null
            DatagramSocket().use { socket ->
                socket.soTimeout = 400
                socket.send(DatagramPacket(payload, payload.size, gateway, 49320))
                receive(socket, buffer, gateway)
            }
        } catch (_: SecurityException) {
            null // 网络权限不可用时仍接收原广播的回复。
        } catch (_: IOException) {
            null // 超时或网络切换后，在下一轮重新获取路由。
        }
    }

    suspend fun discover(update: (List<Peer>) -> Unit) = withContext(Dispatchers.IO) {
        val payload = Wire.query(local)
        val broadcast = InetAddress.getByName("255.255.255.255")
        val buffer = ByteArray(Wire.DATAGRAM + 1)
        val peers = mutableMapOf<String, Pair<Peer, Long>>()
        var lastQuery: Long? = null
        var previous = emptyList<Peer>()
        DatagramSocket().use { socket ->
            socket.broadcast = true
            socket.soTimeout = 400
            while (isActive) {
                val now = System.nanoTime()
                if (lastQuery == null || now - lastQuery >= 4_000_000_000L) {
                    socket.send(DatagramPacket(payload, payload.size, broadcast, 49320))
                    queryEmulatorHost(payload, buffer)?.let { peers[it.id] = it to System.nanoTime() }
                    lastQuery = now
                }
                try {
                    receive(socket, buffer)?.let { peers[it.id] = it to System.nanoTime() }
                } catch (_: SocketTimeoutException) { /* Check expiry even on an idle network. */ }
                val time = System.nanoTime()
                peers.entries.removeAll { time - it.value.second > 60_000_000_000L }
                val current = peers.values.map { (peer, seen) ->
                    peer.copy(online = time - seen <= 15_000_000_000L)
                }.sortedBy { it.name }
                if (current != previous) {
                    withContext(Dispatchers.Main.immediate) { update(current) }
                    previous = current
                }
            }
        }
    }
}
