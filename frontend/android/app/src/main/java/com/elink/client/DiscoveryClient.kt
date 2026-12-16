package com.elink.client

import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetAddress
import java.net.SocketTimeoutException
import kotlinx.coroutines.*

internal class DiscoveryClient(private val local: String) {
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
                    lastQuery = now
                }
                val packet = DatagramPacket(buffer, buffer.size)
                try {
                    socket.receive(packet)
                    val peer = try {
                        Wire.announcement(buffer.copyOf(packet.length), packet.address.hostAddress ?: continue)
                    } catch (_: java.nio.charset.CharacterCodingException) { null }
                    catch (_: RuntimeException) { null }
                    if (peer != null && peer.id != local) peers[peer.id] = peer to System.nanoTime()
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
