package com.elink.client

import android.content.Context
import android.content.pm.ApplicationInfo
import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.SystemClock
import java.io.IOException
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.Inet4Address
import java.net.InetAddress
import java.net.Socket
import java.net.SocketTimeoutException
import kotlinx.coroutines.*

internal fun isDebugAvd(debuggable: Boolean, hardware: String, product: String): Boolean =
    debuggable && hardware == "ranchu" && product.startsWith("sdk_gphone")

internal fun discoveryGateway(gateways: Sequence<InetAddress?>): InetAddress? =
    gateways.firstOrNull {
        it is Inet4Address && !it.isAnyLocalAddress && !it.isLoopbackAddress &&
            !it.isMulticastAddress && it.hostAddress != "255.255.255.255"
    }

internal class RouteChanged : IOException() {
    override val message: String = "网络已变化，请重新选择在线设备"
}

// Local routing metadata only. Never accept a network handle or an identity from an announcement.
internal class DiscoveryRoute(val handle: Long, val nonVpn: Boolean, val gateway: InetAddress? = null) {
    @Volatile var active = true
        private set

    fun invalidate() { active = false }
    fun checkActive() { if (!active) throw RouteChanged() }

    // Preserve Android's default split routing when a VPN is active, including LAN broadcasts.
    fun bind(socket: DatagramSocket) {
        checkActive()
        if (nonVpn) Network.fromNetworkHandle(handle).bindSocket(socket)
    }

    fun bind(socket: Socket) {
        checkActive()
        if (nonVpn) Network.fromNetworkHandle(handle).bindSocket(socket)
    }
}

// Android delivers these callbacks serially. A new address on the same network also retires the socket.
private class DefaultNetwork : ConnectivityManager.NetworkCallback() {
    @Volatile var route: DiscoveryRoute? = null
        private set
    private var network: Network? = null
    private var nonVpn: Boolean? = null
    private var links: LinkProperties? = null

    override fun onAvailable(network: Network) {
        route?.invalidate()
        route = null
        this.network = network
        nonVpn = null
        links = null
    }

    override fun onLost(network: Network) {
        if (network != this.network) return
        route?.invalidate()
        route = null
        this.network = null
    }

    override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
        if (network != this.network) return
        val next = caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_VPN)
        if (next == nonVpn) return
        nonVpn = next
        refresh(network)
    }

    override fun onLinkPropertiesChanged(network: Network, properties: LinkProperties) {
        if (network != this.network) return
        val previous = links
        links = properties
        if (previous != null && previous.interfaceName == properties.interfaceName &&
            previous.linkAddresses == properties.linkAddresses && previous.routes == properties.routes) return
        refresh(network)
    }

    private fun refresh(network: Network) {
        val current = links ?: return
        val direct = nonVpn ?: return
        val gateway = discoveryGateway(current.routes.asSequence().filter { it.isDefaultRoute }.map { it.gateway })
        route?.invalidate()
        route = DiscoveryRoute(network.networkHandle, direct, gateway)
    }
}

internal class DiscoveryPaths {
    private data class Path(val id: String, val network: Long, val address: String)
    private data class Seen(val peer: Peer, val time: Long)
    private val paths = mutableMapOf<Path, Seen>()

    fun remember(route: DiscoveryRoute, peer: Peer, nowMs: Long) {
        if (!route.active) return
        val key = Path(peer.id, route.handle, peer.address)
        paths[key] = Seen(peer.copy(route = route), nowMs)
    }

    fun devices(nowMs: Long): List<Peer> {
        paths.entries.removeAll { nowMs - it.value.time > 60_000 }
        fun online(seen: Seen) = seen.peer.route?.active == true && nowMs - seen.time <= 15_000
        // Pick one whole announcement, never combine a port, capabilities or busy state from other paths.
        val preference = compareBy<Seen>({ online(it) }, { it.peer.remoteError == null },
            { it.peer.unavailable == null }, { it.time })
        return paths.values.groupBy { it.peer.id }.values.map { records ->
            val selected = records.maxWith(preference)
            selected.peer.copy(online = online(selected))
        }.sortedBy { it.name }
    }
}

internal class DiscoveryClient(private val local: String, private val context: Context) {
    private val debugAvd = isDebugAvd(
        context.applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0,
        Build.HARDWARE, Build.PRODUCT
    )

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
    private fun queryEmulatorHost(route: DiscoveryRoute, payload: ByteArray, buffer: ByteArray): Peer? {
        if (!debugAvd || !route.nonVpn) return null
        return try {
            val gateway = route.gateway ?: return null
            DatagramSocket().use { socket ->
                route.bind(socket)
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

    suspend fun discover(update: (List<Peer>, String) -> Unit) = withContext(Dispatchers.IO) {
        val payload = Wire.query(local)
        val broadcast = InetAddress.getByName("255.255.255.255")
        val buffer = ByteArray(Wire.DATAGRAM + 1)
        val peers = DiscoveryPaths()
        val manager = context.getSystemService(ConnectivityManager::class.java) ?: throw IOException()
        val networks = DefaultNetwork()
        var previous = emptyList<Peer>()
        var previousError = ""
        suspend fun publish(error: String = "") {
            val current = peers.devices(SystemClock.elapsedRealtime())
            if (current != previous || error != previousError) {
                withContext(Dispatchers.Main.immediate) { update(current, error) }
                previous = current
                previousError = error
            }
        }
        manager.registerDefaultNetworkCallback(networks)
        try {
            while (isActive) {
                val route = networks.route
                if (route == null || !route.active) {
                    delay(400)
                    if (networks.route == null) publish("当前没有可用网络，正在等待重新连接")
                    continue
                }
                try {
                    DatagramSocket().use { socket ->
                        route.bind(socket)
                        socket.broadcast = true
                        socket.soTimeout = 400
                        var nextQuery = 0L
                        while (isActive && route.active) {
                            val now = SystemClock.elapsedRealtime()
                            if (now >= nextQuery) {
                                socket.send(DatagramPacket(payload, payload.size, broadcast, 49320))
                                queryEmulatorHost(route, payload, buffer)?.let {
                                    peers.remember(route, it, SystemClock.elapsedRealtime())
                                }
                                nextQuery = now + 4000
                            }
                            try {
                                receive(socket, buffer)?.let { peers.remember(route, it, SystemClock.elapsedRealtime()) }
                            } catch (_: SocketTimeoutException) { /* Expire idle paths. */ }
                            publish()
                        }
                    }
                } catch (_: IOException) {
                    // A network can disappear before onLost arrives. Keep listening for its replacement.
                    if (route.active) {
                        publish("无法发现设备，请检查局域网连接")
                        delay(1000)
                    }
                }
            }
        } finally {
            manager.unregisterNetworkCallback(networks)
            networks.route?.invalidate()
        }
    }
}
