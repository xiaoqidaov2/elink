package com.elink.client

import android.view.KeyEvent
import kotlinx.serialization.json.*
import org.junit.Assert.*
import org.junit.Test

class RemoteInputTest {
    private val sent = mutableListOf<Pair<String, JsonObject>>()
    private var blocked = ""
    private val input = InputChannel { label, bytes ->
        if (blocked == label) false else {
            sent += label to ControlFrame.decode(bytes.array())
            true
        }
    }
    private val pointer = PointerInput(input, 8, 500, 60f)
    private val center = Position(32768, 32768)
    private fun events(kind: String) = sent.map { it.second }.filter { it["event_type"] == JsonPrimitive(kind) }
    private fun notify(name: String, epoch: Int) = input.feedback(ControlFrame.encode(buildJsonObject {
        put("kind", "command"); put("name", name); putJsonObject("args") { put("epoch", epoch) }
    }).array())

    @Test fun binaryFramingAndWatchOnly() {
        input.move(center); input.tapKey(65); input.commit("测试"); input.heartbeat(); input.stop()
        assertTrue(sent.isEmpty())
        input.start(false)
        input.commit("测试")
        assertEquals("control" to sample("focus"), sent.single())
        val expected = mobileCases.getValue("focus_hex").jsonPrimitive.content.chunked(2).map { it.toInt(16).toByte() }.toByteArray()
        assertArrayEquals(expected, ControlFrame.encode(sent.single().second).array())
        for (i in listOf(0, 1, 2, 3, 7)) {
            val corrupt = expected.clone().also { it[i] = (it[i] + 1).toByte() }
            assertThrows(IllegalArgumentException::class.java) { ControlFrame.decode(corrupt) }
        }
    }

    @Test fun endpointsRotationAndBars() {
        val g = VideoGeometry(1280, 720, 0)
        assertEquals(Position(0, 0), g.position(0f, 0f, 101, 51))
        assertEquals(Position(65535, 65535), g.position(100f, 50f, 101, 51))
        assertEquals(center, g.position(50f, 25f, 101, 51))
        assertEquals(Position(0, 65535), g.copy(rotation = 90).position(0f, 0f, 51, 101))
        assertEquals(Position(65535, 0), g.copy(rotation = 270).position(0f, 0f, 51, 101))
        assertNull(g.position(-1f, 0f, 100, 50))
        assertNull(g.position(0f, 50f, 100, 50))
        assertNull(g.position(Float.NaN, 0f, 100, 50))
    }

    @Test fun tapDoubleTapRightClickDragAndSecondFingerAreExclusive() {
        input.start(true)
        fun down() = pointer.down(1, 10f, 10f, 0L, center)
        repeat(2) { down(); pointer.up(90, center) }
        down(); pointer.up(501, center)
        down(); pointer.move(25f, 30f, 510, Position(50000, 50100)); pointer.cancel()
        down(); pointer.secondFinger(25f, center); pointer.up(600, center)
        down(); pointer.move(50f, 20f, 100, center); pointer.up(800, center)
        val buttons = events("mouse_button")
        assertEquals(listOf(1, 1, 1, 1, 2, 2, 1, 1), buttons.map { it.getValue("button").jsonPrimitive.int })
        assertEquals(List(8) { it % 2 == 0 }, buttons.map { it.getValue("pressed").jsonPrimitive.boolean })
        sent.forEachIndexed { index, (_, event) ->
            if (event["event_type"] == JsonPrimitive("mouse_button")) {
                assertEquals("control", sent[index - 1].first)
                assertEquals(JsonPrimitive("mouse_move"), sent[index - 1].second["event_type"])
            }
        }
    }

    @Test fun openingControlsCancelsDragAndModifiersWithoutRestartingTheSession() {
        val controls = RemoteControlsState()
        val touch = TouchInput(input)
        input.start(true)
        input.key(17, true)
        pointer.directDrag = true
        pointer.down(1, 0f, 0f, 0, center)
        pointer.move(50f, 40f, 100, center)
        cancelCanvasInput(pointer, touch, input)
        controls.show(ControlPage.PICTURE)
        cancelCanvasInput(pointer, touch, input) // View detach must be idempotent.
        pointer.up(200, center)
        assertEquals(listOf(true, false), events("mouse_button").map { it.getValue("pressed").jsonPrimitive.boolean })
        assertEquals(listOf(true, false), events("key").map { it.getValue("pressed").jsonPrimitive.boolean })
        assertTrue(input.active)
        assertFalse(controls.canvasEnabled(true))
        controls.close()
        assertTrue(controls.canvasEnabled(true))
        input.stop()
        val count = sent.size
        cancelCanvasInput(pointer, touch, input)
        input.tapKey(65)
        assertFalse(controls.canvasEnabled(false))
        assertEquals(count, sent.size)
    }

    @Test fun pendingMotionDoesNotLeakIntoThePanel() {
        input.start(true)
        input.move(center)
        blocked = "motion"
        input.move(Position(1, 1))
        cancelCanvasInput(pointer, TouchInput(input), input)
        blocked = ""
        input.flushMotion()
        assertEquals(1, events("mouse_move").size)
        assertTrue(input.active)
    }

    @Test fun onlyMotionCanBeCoalesced() {
        input.start(true); input.move(center)
        blocked = "motion"
        input.move(Position(1, 1)); input.move(Position(2, 2))
        blocked = ""; input.flushMotion()
        assertEquals("motion", sent.last().first)
        assertEquals(listOf(32768, 2), events("mouse_move").map { it.getValue("x").jsonPrimitive.int })
        blocked = "control"; input.tapKey(65)
        assertFalse(input.active)
    }

    @Test fun expiryDoesNotReplayHeldInputAndStopReleasesInReverseOrder() {
        input.start(true); input.key(17, true); notify("input_expired", 1)
        input.tapKey(65); notify("input_ready", 1); input.tapKey(66)
        assertEquals(1, events("key").size)
        assertEquals(JsonPrimitive(2), sent.last().second.getValue("args").jsonObject["epoch"])
        notify("input_ready", 2)
        input.key(16, true); input.key(37, true); input.stop(); input.stop()
        val keys = events("key")
        assertEquals(listOf(17, 16, 37, 37, 16), keys.map { it.getValue("key_code").jsonPrimitive.int })
        assertEquals(JsonPrimitive(true), keys[2].getValue("extra").jsonObject["extended"])
        assertEquals(JsonPrimitive(false), sent.last().second.getValue("args").jsonObject["active"])
    }

    @Test fun textSplitsByCodePointAndNeverSendsMalformedSurrogates() {
        input.start(true)
        val chunk = "😀".repeat(256)
        input.commit(chunk + "中a 1，\uD800\u0000\r\n\t")
        assertEquals(listOf(chunk, "中a 1，"), events("text").map { it.getValue("text").jsonPrimitive.content })
        assertEquals(listOf(13, 13, 9, 9), events("key").map { it.getValue("key_code").jsonPrimitive.int })
        assertEquals(65, virtualKey(KeyEvent.KEYCODE_A))
        assertEquals(123, virtualKey(KeyEvent.KEYCODE_F12))
        assertNull(virtualKey(KeyEvent.KEYCODE_BACK))
    }
}
