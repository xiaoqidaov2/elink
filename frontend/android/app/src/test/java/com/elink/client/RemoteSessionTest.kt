package com.elink.client

import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test

internal val mobileCases = Json.parseToJsonElement(
    requireNotNull(Wire::class.java.getResourceAsStream("/v1.json")).bufferedReader().use { it.readText() }
).jsonObject.getValue("mobile").jsonObject

internal fun sample(key: String) = mobileCases.getValue(key).jsonObject

class RemoteSessionTest {
    private val peer = Wire.announcement(sample("announcement").toString().encodeToByteArray(), "192.0.2.1")!!
    private fun session(control: Boolean = true) = Negotiation("bbbbbbbb", peer, control)
    private fun Negotiation.message(key: String) = JsonObject(sample(key) + ("session" to JsonPrimitive(id)))

    @Test fun ownerAnnouncementAloneNeverSuppliesAnIdentityOrOverridesBrokenPolicy() {
        val advertised = Wire.announcement(sample("owner_announcement").toString().encodeToByteArray(), "192.0.2.2")!!
        val legacy = assertThrows(IdentityFailure::class.java) { managedRoot(null, peer.mobileOwner) }
        assertTrue(legacy.reason.contains("电脑端不支持个人设备直连"))
        val unverified = assertThrows(IdentityFailure::class.java) { managedRoot(null, advertised.mobileOwner) }
        assertTrue(unverified.reason.contains("无法独立核验设备归属"))
        for (owner in listOf(false, true)) {
            for (broken in listOf("", "not-a-certificate")) {
                val failure = assertThrows(IdentityFailure::class.java) { managedRoot(broken, owner) }
                assertEquals("受管信任根无效或已过期", failure.reason)
            }
        }
    }

    @Test fun retiredNetworkCannotSendWatchOrControlRequests() {
        for (control in listOf(false, true)) {
            val route = DiscoveryRoute(1, true)
            val n = Negotiation("bbbbbbbb", peer.copy(route = route), control)
            route.invalidate()
            assertThrows(RouteChanged::class.java) { n.request() }
            assertFalse(n.ready || n.active || n.control)
        }
    }

    @Test fun desktopIdentityMustMatchSignedUriExactly() {
        val uri = "urn:elink:host:${peer.id}"
        assertTrue(matchesDesktop(listOf(listOf(6, uri)), peer.id))
        assertFalse(matchesDesktop(listOf(listOf(2, uri)), peer.id))
        assertFalse(matchesDesktop(listOf(listOf(6, uri + "a")), peer.id))
        assertFalse(matchesDesktop(null, peer.id))
    }

    @Test fun freshSessionMatchesSharedRequestAndSelection() {
        val n = session()
        assertNotEquals(n.id, session().id)
        assertEquals(n.message("request"), Wire.read(n.request().inputStream()))
        n.capabilities(sample("capabilities"))
        assertEquals(n.message("select"), Wire.read(n.select().inputStream()))
        n.checkPeer(n.message("ready"))
        assertThrows(IllegalArgumentException::class.java) { n.checkPeer(sample("wrong_session")) }
        assertThrows(IllegalArgumentException::class.java) { n.checkPeer(session().message("closed")) }
        assertThrows(IllegalArgumentException::class.java) { n.accept(sample("stale")) }
        assertThrows(IllegalArgumentException::class.java) { n.firstFrame() }
        assertFalse(n.control)
    }

    @Test fun trustedInitialAndRepeatSessionsNegotiateOnceWithoutAnApprovalMessage() {
        repeat(2) {
            val n = session()
            val request = Wire.read(n.request().inputStream())
            assertFalse("pinned" in request)
            n.capabilities(sample("capabilities"))
            assertEquals(n.message("select"), Wire.read(n.select().inputStream()))
            assertThrows(IllegalArgumentException::class.java) { n.capabilities(sample("capabilities")) }
            assertEquals(1, n.revision)
            assertFalse(n.active || n.control)
        }
    }

    @Test fun actualFrameThenHostModeRequiredForInput() {
        val n = session()
        n.capabilities(sample("capabilities"))
        n.select()
        n.accept(sample("ready"))
        assertThrows(IllegalArgumentException::class.java) { n.mode(true) }
        assertFalse(n.control)
        n.firstFrame()
        assertEquals(n.message("active"), Wire.read(n.frame("active").inputStream()))
        assertFalse(n.control)
        n.mode(true)
        assertTrue(n.control && n.text)
        n.mode(false)
        n.mode(true)
        assertFalse(n.control || n.text)
        assertThrows(IllegalArgumentException::class.java) { n.firstFrame() }
        assertThrows(IllegalStateException::class.java) { n.select() }
    }

    @Test fun watchingDowngradeAndMissingGrantsNeverEnableInput() {
        for (case in listOf("watch", "downgrade", "missing", "invalid")) {
            val n = session(case != "watch")
            if (case == "watch") assertEquals(n.message("watch"), Wire.read(n.request().inputStream()))
            if (case == "downgrade") n.mode(sample(case).getValue("control").jsonPrimitive.boolean)
            n.capabilities(sample("capabilities"))
            n.select()
            val ready = sample("ready")
            n.accept(when (case) {
                "missing" -> JsonObject(ready - "control")
                "invalid" -> JsonObject(ready + ("control" to JsonPrimitive("true")))
                else -> ready
            })
            n.firstFrame()
            n.mode(true)
            assertFalse(n.control || n.text)
        }
    }

    @Test fun retriesUseFreshRevisionAndOnlyAdvertisedEncoders() {
        val n = session()
        n.capabilities(sample("capabilities"))
        n.select()
        val retry = Wire.read(n.select().inputStream())
        assertEquals(JsonPrimitive(2), retry["revision"])
        assertEquals(JsonPrimitive("libx264"), retry.getValue("selection").jsonObject["encoder"])
        assertThrows(IllegalArgumentException::class.java) { n.accept(sample("ready")) }
        assertThrows(IllegalStateException::class.java) { n.select() }
        assertFalse(n.active)
    }

    @Test fun invalidPictureOrDecoderAndUnsupportedPeerFailClosed() {
        val n = session()
        n.capabilities(sample("capabilities"))
        n.select()
        val ready = sample("ready")
        val picture = ready.getValue("picture").jsonObject
        for ((key, bad) in mapOf("width" to 721, "fps" to 0, "bitrate_kbps" to 50001)) {
            val invalid = JsonObject(picture + (key to JsonPrimitive(bad)))
            assertThrows(IllegalArgumentException::class.java) { n.accept(JsonObject(ready + ("picture" to invalid))) }
        }
        assertThrows(IllegalArgumentException::class.java) { n.accept(JsonObject(ready - "selection")) }
        assertThrows(IllegalStateException::class.java) { Negotiation("bbbbbbbb", peer.copy(mobile = false), true).request() }
        assertFalse(n.ready)
    }
}
