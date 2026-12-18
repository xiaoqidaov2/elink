package com.elink.client

import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import org.junit.Assert.*
import org.junit.Test

class DisplaySettingsTest {
    @Test fun qualityPresetsResolveAndRoundTripWithinTheSupportedRange() {
        assertEquals(Picture(1280, 720, 30, 4000), DisplaySettings().resolve())
        assertEquals(Picture(960, 540, 24, 2000), DisplaySettings(540, 24, 2000).resolve())
        assertEquals(Picture(640, 360, 15, 1000), Picture.read(DisplaySettings(360, 15, 1000).resolve().json()))
        assertThrows(IllegalArgumentException::class.java) { DisplaySettings(480, 30, 4000) }
        assertThrows(IllegalArgumentException::class.java) { Picture(1280, 720, 60, 4000) }
        assertThrows(IllegalArgumentException::class.java) {
            Picture.read(buildJsonObject {
                put("width", "1280")
                put("height", 720)
                put("fps", 30)
                put("bitrate_kbps", 4000)
            })
        }
    }

    @Test fun aspectFitCentersTheVideoAndZoomKeepsTheGestureAnchor() {
        val width = 1000
        val height = 1000
        val aspect = 16f / 9f
        val fitted = Viewport().bounds(width, height, aspect)
        assertEquals(1000, fitted.width)
        assertEquals(563, fitted.height)
        assertEquals(0, fitted.left)
        assertEquals(218, fitted.top)

        val centerX = width / 2f
        val centerY = height / 2f
        val zoomed = Viewport().transform(width, height, aspect, centerX, centerY, 0f, 0f, 2f)
        val bounds = zoomed.bounds(width, height, aspect)
        val sourceX = (centerX - fitted.left) * bounds.width / fitted.width + bounds.left
        val sourceY = (centerY - fitted.top) * bounds.height / fitted.height + bounds.top
        assertEquals(centerX, sourceX, 1f)
        assertEquals(centerY, sourceY, 1f)
    }

    @Test fun zoomAndPanStayInsideTheViewport() {
        val zoomed = Viewport().transform(1000, 600, 16f / 9f, 500f, 300f, 5000f, -5000f, 8f)
        assertEquals(4f, zoomed.zoom)
        val bounds = zoomed.bounds(1000, 600, 16f / 9f)
        assertEquals(0, bounds.left)
        assertEquals(600 - bounds.height, bounds.top)
        assertEquals(1280, DisplaySettings().resolve().width)
    }
}
