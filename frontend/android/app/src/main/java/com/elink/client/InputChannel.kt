package com.elink.client

import java.nio.ByteBuffer
import kotlinx.serialization.json.*

internal object ControlFrame {
    private const val HEADER = 0xE1010100.toInt()
    private const val LIMIT = 4 * 1024 * 1024

    fun encode(message: JsonObject): ByteBuffer {
        val body = message.toString().encodeToByteArray()
        require(body.size <= LIMIT)
        return ByteBuffer.allocate(8 + body.size).apply {
            putInt(HEADER); putInt(body.size); put(body); flip()
        }
    }

    fun decode(bytes: ByteArray): JsonObject {
        require(bytes.size in 8..LIMIT + 8)
        val data = ByteBuffer.wrap(bytes)
        require(data.int == HEADER && data.int == data.remaining())
        return Json.parseToJsonElement(bytes.decodeToString(8, bytes.size, true)).jsonObject
    }
}

internal data class Position(val x: Int, val y: Int) {
    init { require(x in 0..65535 && y in 0..65535) }
}

internal data class TouchContact(val id: Int, val x: Int, val y: Int, val phase: String) {
    init {
        require(id in 0..31 && x in 0..65535 && y in 0..65535)
        require(phase in setOf("down", "move", "up", "cancel"))
    }
}

internal fun extendedKey(vk: Int) = vk in 33..40 || vk == 46

/** Main-thread only. The input epoch is independent of the video revision. */
internal class InputChannel(private val write: (String, ByteBuffer) -> Boolean) {
    private var epoch = 0L
    private var sequence = 0L
    private var touchSequence = 0L
    var onTouchFailure: () -> Unit = {}
    private var position: Position? = null
    private val keys = linkedSetOf<Pair<Int, Boolean>>()
    private val buttons = linkedSetOf<Int>()
    private var pending: Position? = null
    private var recovering = false
    private var textAllowed = false
    var active = false
        private set

    private fun send(message: JsonObject, motion: Boolean = false) {
        if (!write(if (motion) "motion" else "control", ControlFrame.encode(message))) {
            if (motion) pending = position else reset()
        }
    }

    private fun focus(enabled: Boolean) {
        send(buildJsonObject {
            put("kind", "command"); put("name", "input_focus")
            putJsonObject("args") {
                put("active", enabled); put("epoch", epoch)
                if (recovering && enabled) put("recover", true)
            }
        })
    }

    fun start(text: Boolean) {
        if (active) return
        epoch++
        active = true
        textAllowed = text
        focus(true)
    }

    fun heartbeat() {
        if (active) focus(true)
    }

    fun feedback(bytes: ByteArray) = feedback(ControlFrame.decode(bytes))
    fun feedback(msg: JsonObject) {
        if (!active) return
        if (msg["kind"] != JsonPrimitive("command")) return
        val args = msg["args"] as? JsonObject ?: return
        val name = msg["name"]?.jsonPrimitive?.content
        if (name == "cursor") {
            val progress = args["input_progress"] as? JsonObject ?: return
            if (progress["epoch"] == JsonPrimitive(epoch) && progress["active"] == JsonPrimitive(true)) {
                recovering = false
            }
        } else if (args["epoch"] == JsonPrimitive(epoch)) {
            when (name) {
                "input_expired" -> {
                    // Never replay pressed keys or clicks after a watchdog release.
                    reset(); recovering = true; start(textAllowed)
                }
                "input_ready" -> recovering = false
                "touch_failed" -> onTouchFailure()
            }
        }
    }

    private fun event(type: String, motion: Boolean = false, extended: Boolean = false, fields: JsonObjectBuilder.() -> Unit) {
        if (!active || recovering) return
        send(buildJsonObject {
            put("kind", "input"); put("event_type", type)
            fields()
            putJsonObject("extra") {
                put("epoch", epoch)
                when (type) {
                    "mouse_move" -> { put("coordinates", "normalized"); put("motion_seq", ++sequence) }
                    "key" -> put("extended", extended)
                    "mouse_button" -> put("positioned", true)
                }
            }
        }, motion)
    }

    fun move(point: Position, reliable: Boolean = false) {
        if (!active || recovering) return
        position = point
        pending = null
        event("mouse_move", !reliable && sequence > 0) { put("x", point.x); put("y", point.y) }
    }

    fun flushMotion() { pending?.let { move(it) } }
    fun discardPendingMotion() { pending = null }

    fun button(button: Int, down: Boolean) {
        if (!active || recovering || button !in 1..3 || down == (button in buttons)) return
        val point = position ?: return
        move(point, reliable = true)
        if (!active) return
        if (down) buttons.add(button) else buttons.remove(button)
        event("mouse_button") { put("button", button); put("pressed", down) }
    }

    fun touch(contacts: List<TouchContact>) {
        if (!active || recovering || contacts.isEmpty() || contacts.size > 10) return
        val ids = contacts.map { it.id }
        if (ids.toSet().size != ids.size) return
        send(buildJsonObject {
            put("kind", "input"); put("event_type", "touch")
            putJsonObject("extra") {
                put("epoch", epoch)
                put("touch_seq", ++touchSequence)
                putJsonArray("contacts") {
                    contacts.forEach { contact ->
                        add(buildJsonObject {
                            put("id", contact.id)
                            put("x", contact.x)
                            put("y", contact.y)
                            put("phase", contact.phase)
                        })
                    }
                }
            }
        })
    }

    fun scroll(delta: Int) {
        if (delta == 0) return
        position?.let { move(it, reliable = true) } ?: return
        event("mouse_wheel") { put("delta", delta.coerceIn(-12000, 12000)) }
    }

    fun key(vk: Int, down: Boolean, extended: Boolean = extendedKey(vk)) {
        if (!active || recovering || vk !in 1..255) return
        val key = vk to extended
        if (down) keys.add(key) else if (!keys.remove(key)) return
        event("key", extended = extended) { put("key_code", vk); put("scan_code", 0); put("pressed", down) }
    }

    fun tapKey(vk: Int) { key(vk, true); key(vk, false) }

    fun commit(value: String) {
        if (!active || !textAllowed || recovering) return
        val part = StringBuilder()
        var count = 0
        fun flush() {
            if (part.isNotEmpty()) event("text") { put("text", part.toString()) }
            part.clear()
            count = 0
        }
        value.replace("\r\n", "\n").codePoints().forEach { code ->
            when (code) {
                9, 10, 13 -> { flush(); tapKey(if (code == 9) 9 else 13) }
                in 0..31, in 127..159, in 0xd800..0xdfff -> Unit
                else -> {
                    if (count == 256) flush()
                    count++
                    part.appendCodePoint(code)
                }
            }
        }
        flush()
    }

    fun releaseButtons() { buttons.toList().forEach { button(it, false) } }
    fun releaseKeys() { keys.toList().asReversed().forEach { (vk, ext) -> key(vk, false, ext) } }
    fun stop() {
        if (!active) return
        releaseButtons(); releaseKeys()
        if (active) focus(false)
        reset()
    }
    private fun reset() {
        keys.clear(); buttons.clear(); position = null; pending = null
        active = false; recovering = false; sequence = 0
    }
}
