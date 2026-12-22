package com.elink.client

import androidx.compose.ui.unit.IntOffset
import org.junit.Assert.*
import org.junit.Test

class RemoteControlsTest {
    @Test fun defaultAndCornerDragsKeepTheWholeBallInsideTheSafeArea() {
        val start = BallPosition()
        assertEquals(IntOffset(300, 640), start.offset(300, 640))
        val topLeft = start.move(-500f, -900f, 300, 640)
        assertEquals(IntOffset.Zero, topLeft.offset(300, 640))
        assertEquals(IntOffset(300, 0), topLeft.move(450f, 0f, 300, 640).offset(300, 640))
        assertEquals(IntOffset(0, 640), topLeft.move(0f, 1000f, 300, 640).offset(300, 640))
        assertEquals(BallPosition(), BallPosition(Float.NaN, Float.POSITIVE_INFINITY).bounded())
    }

    @Test fun rotationAndImeDoNotOverwriteRelativePosition() {
        val position = BallPosition().move(-225f, -160f, 300, 640)
        assertEquals(IntOffset(75, 480), position.offset(300, 640))
        assertEquals(IntOffset(160, 225), position.offset(640, 300))
        assertEquals(IntOffset(75, 150), position.offset(300, 200))
        assertEquals(IntOffset.Zero, position.offset(-1, 0))
        assertEquals(position, position.move(50f, 50f, 0, -1))
        assertEquals(IntOffset(75, 480), position.offset(300, 640))
    }

    @Test fun watchOnlyHasNoInputPageOrCanvas() {
        assertEquals(listOf("画面", "显示", "输入", "声音"), ControlPage.available(true).map { it.title })
        assertEquals(listOf("画面", "显示", "声音"), ControlPage.available(false).map { it.title })
        val controls = RemoteControlsState()
        assertFalse(controls.canvasEnabled(false))
        for (page in ControlPage.available(false)) {
            controls.show(page)
            controls.keys()
            assertEquals(ControlLayer.PANEL, controls.layer)
            assertFalse(controls.canvasEnabled(false))
        }
        controls.close()
        assertFalse(controls.canvasEnabled(false))
    }

    @Test fun backDismissesOneLayerAtATimeAndNeverDisconnectsOnTabChange() {
        val state = RemoteControlsState()
        var hides = 0
        var disconnects = 0
        fun back(typing: Boolean = false) = state.back(typing, { hides++ }, { disconnects++ })
        state.show(ControlPage.INPUT)
        state.keys()
        back(true)
        assertEquals(1, hides)
        assertEquals(ControlLayer.KEYS, state.layer)
        back()
        assertEquals(ControlLayer.PANEL, state.layer)
        assertEquals(ControlPage.INPUT, state.page)
        state.keys()
        state.show(ControlPage.SOUND)
        assertEquals(ControlLayer.PANEL, state.layer)
        back()
        assertTrue(state.canvasEnabled(true))
        state.show(ControlPage.DISPLAY)
        state.zoom()
        assertFalse(state.panelOpen)
        assertFalse(state.canvasEnabled(true))
        back()
        assertTrue(state.canvasEnabled(true))
        assertEquals(0, disconnects)
        back()
        assertEquals(1, disconnects)
    }
}
