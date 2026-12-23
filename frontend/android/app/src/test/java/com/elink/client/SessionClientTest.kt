package com.elink.client

import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import kotlinx.coroutines.*
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test

class SessionClientTest {
    private val local = "bbbbbbbb"
    private fun server() = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).apply { soTimeout = 3000 }
    private fun peer(server: ServerSocket) = Peer("aaaaaaaa", "PC", "127.0.0.1", server.localPort,
        "Windows 11", host = true, busy = false, probe = true)

    @Test fun verificationCannotDialAnAddressFromARetiredNetwork() = runBlocking {
        server().use { server ->
            val route = DiscoveryRoute(1, true).apply { invalidate() }
            val stale = peer(server).copy(route = route)
            assertTrue(runCatching { SessionClient(local).verify(stale) }.exceptionOrNull() is RouteChanged)
            server.soTimeout = 100
            assertThrows(java.net.SocketTimeoutException::class.java) { server.accept().close() }
            Unit
        }
    }

    private fun confirm(socket: Socket, stale: Boolean = false): String {
        socket.soTimeout = 3000
        val input = socket.getInputStream().buffered()
        var session = ""
        for (kind in listOf("probe", "bye")) {
            val request = Wire.read(input)
            assertEquals(JsonPrimitive(kind), request["kind"])
            assertEquals(JsonPrimitive(local), request["id"])
            assertEquals(JsonPrimitive("aaaaaaaa"), request["target"])
            if (kind == "probe") session = request.getValue("session").jsonPrimitive.content
            assertEquals(JsonPrimitive(session), request["session"])
            val reply = buildJsonObject {
                put("proto", "elink-session-v1")
                put("kind", "${kind}_ack")
                put("id", "aaaaaaaa")
                put("target", local)
                put("session", if (stale) "dddddddd" else session)
                putJsonArray("roles") { add("host") }
            }.toString() + "\n"
            val output = socket.getOutputStream()
            output.write(reply.take(7).encodeToByteArray())
            output.write(reply.drop(7).encodeToByteArray())
            if (stale) break
        }
        return session
    }

    @Test fun staleThenReconnect() = runBlocking {
        server().use { server ->
            val client = SessionClient(local)
            val host = async(Dispatchers.IO) {
                val first = server.accept().use { confirm(it, true) }
                val second = server.accept().use { confirm(it) }
                assertNotEquals(first, second)
            }
            val failure = runCatching { client.verify(peer(server)) }.exceptionOrNull()
            assertTrue(failure is IllegalArgumentException)
            client.verify(peer(server))
            host.await()
        }
    }

    @Test fun cancelClosesSocket() = runBlocking {
        server().use { server ->
            val job = launch(Dispatchers.IO) { SessionClient(local).verify(peer(server)) }
            server.accept().use { socket ->
                socket.soTimeout = 2000
                Wire.read(socket.getInputStream())
                job.cancelAndJoin()
                assertEquals(-1, socket.getInputStream().read())
            }
        }
    }

    @Test fun rejectBusyOrLegacy() = runBlocking {
        server().use { server ->
            val client = SessionClient(local)
            val host = async(Dispatchers.IO) {
                server.accept().use { socket ->
                    socket.soTimeout = 3000
                    Wire.read(socket.getInputStream())
                    socket.getOutputStream().write(("""{"proto":"elink-session-v1","kind":"error","message":"设备正在使用中"}""" + "\n").encodeToByteArray())
                }
            }
            val legacy = peer(server).copy(probe = false)
            assertTrue(runCatching { client.verify(legacy) }.exceptionOrNull() is IllegalArgumentException)
            assertEquals("设备正在使用中", runCatching { client.verify(peer(server)) }.exceptionOrNull()?.message)
            host.await()
        }
    }

    @Test fun timeoutClosesSocket() = runBlocking {
        server().use { server ->
            val client = SessionClient(local, 350)
            val result = runCatching { client.verify(peer(server)) }.exceptionOrNull()
            assertTrue(result is TimeoutCancellationException || result is java.net.SocketTimeoutException)
            server.accept().use { socket ->
                socket.soTimeout = 1500
                Wire.read(socket.getInputStream())
                assertEquals(-1, socket.getInputStream().read())
            }
        }
    }
}
