package com.elink.client

import java.net.InetSocketAddress
import java.net.Socket
import java.io.IOException
import kotlinx.coroutines.*

internal class SessionClient(private val local: String, private val timeoutMs: Int = 4000) {
    suspend fun verify(peer: Peer) {
        require(peer.unavailable == null && peer.id != local)
        val session = Wire.newId()
        withTimeout(timeoutMs.toLong()) {
            // Closing the socket interrupts a blocking read even when the UI is stopped.
            val socket = Socket()
            try {
                val result = async(Dispatchers.IO) {
                    try {
                        peer.route?.bind(socket)
                        socket.soTimeout = timeoutMs
                        socket.connect(InetSocketAddress(peer.address, peer.port), timeoutMs)
                        val input = socket.getInputStream().buffered()
                        val output = socket.getOutputStream()
                        for (kind in listOf("probe", "bye")) {
                            ensureActive()
                            peer.route?.checkActive()
                            output.write(Wire.message(kind, local, peer.id, session))
                            Wire.checkAck(Wire.read(input), "${kind}_ack", peer.id, local, session)
                        }
                        peer.route?.checkActive()
                    } catch (e: IOException) {
                        ensureActive()
                        throw e
                    }
                }
                result.await()
            } finally {
                socket.close()
            }
        }
    }
}
