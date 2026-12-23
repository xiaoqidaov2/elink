package com.elink.client

import java.net.InetAddress
import org.junit.Assert.*
import org.junit.Test

class DiscoveryClientTest {
    private val pc = Peer("aaaaaaaa", "PC", "192.0.2.1", 49321, "Windows 11",
        host = true, busy = false, probe = true, mobile = true)

    @Test fun oneRowUsesOneCompleteLiveAnnouncementAndExpiresEachAddress() {
        val paths = DiscoveryPaths()
        val route = DiscoveryRoute(1, true)
        val busy = pc.copy(address = "192.0.2.2", port = 49325, busy = true, probe = false, mobileOwner = true)
        paths.remember(route, pc, 0)
        paths.remember(route, busy, 8000)
        assertEquals(pc.copy(route = route), paths.devices(15000).single())
        assertEquals(busy.copy(route = route), paths.devices(15001).single())
        assertEquals(busy.copy(route = route, online = false), paths.devices(68000).single())
        assertTrue(paths.devices(68001).isEmpty())
    }

    @Test fun aNewAnnouncementReplacesAllFieldsOnlyOnItsOwnPath() {
        val paths = DiscoveryPaths()
        val route = DiscoveryRoute(1, true)
        val other = pc.copy(address = "192.0.2.10", port = 50200, probe = false)
        paths.remember(route, other, 0)
        paths.remember(route, pc, 2000)
        val replacement = pc.copy(name = "Changed", mobile = false, port = 50030)
        paths.remember(route, replacement, 3000)
        assertEquals(other.copy(route = route), paths.devices(3000).single())
        assertEquals(replacement.copy(route = route), paths.devices(15001).single())
    }

    @Test fun sameAddressOnTwoNetworksIsNotTheSamePath() {
        val paths = DiscoveryPaths()
        val first = DiscoveryRoute(1, true)
        val second = DiscoveryRoute(2, false)
        paths.remember(first, pc, 0)
        paths.remember(second, pc.copy(port = 55000), 1000)
        assertEquals(55000, paths.devices(1000).single().port)
        second.invalidate()
        assertEquals(pc.copy(route = first), paths.devices(1000).single())
        first.invalidate()
        assertFalse(paths.devices(1000).single().online)
        val reconnected = DiscoveryRoute(1, true)
        paths.remember(reconnected, pc.copy(port = 50001), 2000)
        paths.remember(first, pc, 3000) // A late response on a retired socket must not replace the new one.
        assertEquals(pc.copy(route = reconnected, port = 50001), paths.devices(3000).single())
    }

    @Test fun onlyDebugGooglePhoneEmulatorsUseExtraQuery() {
        assertTrue(isDebugAvd(true, "ranchu", "sdk_gphone64_x86_64"))
        assertFalse(isDebugAvd(false, "ranchu", "sdk_gphone64_x86_64"))
        assertFalse(isDebugAvd(true, "other", "sdk_gphone64_x86_64"))
        assertFalse(isDebugAvd(true, "ranchu", "physical"))
    }

    @Test fun gatewaySelectionFallsBackToBroadcastWithoutUsableIpv4() {
        val invalid = sequenceOf(null, "::1", "2001:db8::1", "127.0.0.1", "0.0.0.0",
            "224.0.0.1", "255.255.255.255").map { it?.let(InetAddress::getByName) }
        assertNull(discoveryGateway(emptySequence()))
        assertNull(discoveryGateway(invalid))
        val gateway = InetAddress.getByName("192.0.2.1")
        assertEquals(gateway, discoveryGateway(invalid + gateway))
    }
}
