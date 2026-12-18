package com.elink.client

import org.junit.Assert.*
import org.junit.Test

class UpdateClientTest {
    @Test fun comparesReleaseVersionsNumerically() {
        assertTrue(UpdateClient.newer("0.7.10", "0.7.9"))
        assertTrue(UpdateClient.newer("0.8.0", "0.7.99"))
        assertFalse(UpdateClient.newer("0.7.7", "0.7.7"))
        assertFalse(UpdateClient.newer("0.7.6", "0.7.7"))
        assertFalse(UpdateClient.newer("0.7.x", "0.7.7"))
    }
}
