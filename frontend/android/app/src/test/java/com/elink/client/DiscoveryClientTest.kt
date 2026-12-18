package com.elink.client

import java.net.InetAddress
import org.junit.Assert.*
import org.junit.Test

class DiscoveryClientTest {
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
