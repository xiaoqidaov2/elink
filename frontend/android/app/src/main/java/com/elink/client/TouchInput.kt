package com.elink.client

import android.view.MotionEvent

internal enum class InputMode(val label: String) {
    SCREEN_TOUCH("屏幕触控"),
    TABLET_TOUCH("平板触控"),
    POINTER("鼠标指针")
}


/** Sends complete, ordered contact snapshots for Windows touch injection. */
internal class TouchInput(private val input: InputChannel) {
    private data class Active(val x: Int, val y: Int)

    private val contacts = linkedMapOf<Int, Active>()

    fun cancel() {
        if (contacts.isEmpty()) return
        input.touch(contacts.map { (id, point) -> TouchContact(id, point.x, point.y, "cancel") })
        contacts.clear()
    }

    fun onEvent(event: MotionEvent, geometry: VideoGeometry, width: Int, height: Int): Boolean {
        if (!input.active) {
            cancel()
            return false
        }
        when (event.actionMasked) {
            MotionEvent.ACTION_DOWN, MotionEvent.ACTION_POINTER_DOWN -> {
                val actionIndex = event.actionIndex
                val pointerId = event.getPointerId(actionIndex)
                val point = position(event, actionIndex, geometry, width, height) ?: run {
                    cancel()
                    return true
                }
                if (pointerId in contacts || contacts.size >= MAX_CONTACTS) {
                    cancel()
                    return true
                }
                updateActivePointers(event, geometry, width, height) ?: run {
                    cancel()
                    return true
                }
                contacts[pointerId] = Active(point.x, point.y)
                input.touch(snapshot { id -> if (id == pointerId) "down" else "move" })
                return true
            }

            MotionEvent.ACTION_MOVE -> {
                if (contacts.isEmpty()) return true
                if (updateActivePointers(event, geometry, width, height) == null) {
                    cancel()
                    return true
                }
                input.touch(snapshot { "move" })
                return true
            }

            MotionEvent.ACTION_POINTER_UP, MotionEvent.ACTION_UP -> {
                val actionIndex = event.actionIndex.coerceIn(0, event.pointerCount - 1)
                val pointerId = event.getPointerId(actionIndex)
                if (pointerId !in contacts) return true
                if (updateActivePointers(event, geometry, width, height, excludedId = pointerId) == null) {
                    cancel()
                    return true
                }
                input.touch(snapshot { id -> if (id == pointerId) "up" else "move" })
                contacts.remove(pointerId)
                return true
            }

            MotionEvent.ACTION_CANCEL, MotionEvent.ACTION_OUTSIDE -> {
                cancel()
                return true
            }
        }
        return true
    }

    private fun updateActivePointers(
        event: MotionEvent,
        geometry: VideoGeometry,
        width: Int,
        height: Int,
        excludedId: Int? = null
    ): Boolean? {
        for (index in 0 until event.pointerCount) {
            val id = event.getPointerId(index)
            if (id !in contacts || id == excludedId) continue
            val point = position(event, index, geometry, width, height) ?: return null
            contacts[id] = Active(point.x, point.y)
        }
        return true
    }

    private fun position(
        event: MotionEvent,
        index: Int,
        geometry: VideoGeometry,
        width: Int,
        height: Int
    ): Position? = geometry.position(event.getX(index), event.getY(index), width, height)

    private fun snapshot(phase: (Int) -> String): List<TouchContact> =
        contacts.map { (id, point) -> TouchContact(id, point.x, point.y, phase(id)) }

    private companion object {
        const val MAX_CONTACTS = 10
    }
}
