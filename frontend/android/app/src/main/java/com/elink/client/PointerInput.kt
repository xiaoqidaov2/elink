package com.elink.client

import android.view.InputDevice
import android.view.MotionEvent
import kotlin.math.*

internal data class VideoGeometry(val width: Int, val height: Int, val rotation: Int) {
    val aspect get() = if (rotation % 180 == 0) width.toFloat() / height else height.toFloat() / width

    // The view is already aspect-fitted and centered; outer bars never enter this mapping.
    fun position(x: Float, y: Float, w: Int, h: Int): Position? {
        if (!x.isFinite() || !y.isFinite() || w < 2 || h < 2 || x < 0 || y < 0 || x >= w || y >= h) return null
        val u = (x * 65535 / (w - 1)).roundToInt().coerceIn(0, 65535)
        val v = (y * 65535 / (h - 1)).roundToInt().coerceIn(0, 65535)
        return when (rotation) {
            90 -> Position(v, 65535 - u)
            180 -> Position(65535 - u, 65535 - v)
            270 -> Position(65535 - v, u)
            else -> Position(u, v)
        }
    }
}

internal class PointerInput(
    private val input: InputChannel, private val slop: Int, private val holdMs: Int,
    private val wheelStep: Float
) {
    var directDrag = false
    private enum class Gesture { IDLE, TAP, MOVE, DRAG, SCROLL }
    private var state = Gesture.IDLE
    private var pointer = -1
    private var start: Position? = null
    private var mouseButtons = 0
    private var startX = 0f
    private var startY = 0f
    private var startTime = 0L
    private var scrollY = 0f
    private var wheel = 0f

    fun cancel() {
        input.releaseButtons()
        state = Gesture.IDLE
        mouseButtons = 0
        wheel = 0f
    }
    fun down(id: Int, x: Float, y: Float, time: Long, point: Position) {
        cancel()
        pointer = id; startX = x; startY = y; startTime = time; start = point
        state = Gesture.TAP
    }
    fun move(x: Float, y: Float, time: Long, point: Position) {
        if (state == Gesture.TAP && hypot(x - startX, y - startY) > slop) {
            if (directDrag || time - startTime >= holdMs) {
                input.move(checkNotNull(start), true); input.button(1, true)
                state = Gesture.DRAG
            } else state = Gesture.MOVE
        }
        if (state == Gesture.MOVE || state == Gesture.DRAG) input.move(point)
    }
    fun up(time: Long, point: Position) {
        when (state) {
            Gesture.TAP -> {
                input.move(point, true)
                val button = if (time - startTime >= holdMs) 2 else 1
                input.button(button, true); input.button(button, false)
            }
            Gesture.DRAG, Gesture.MOVE -> input.move(point, true)
            else -> Unit
        }
        cancel()
    }
    fun secondFinger(y: Float, point: Position) {
        cancel(); input.move(point, true)
        scrollY = y; state = Gesture.SCROLL
    }
    private fun scroll(steps: Float) {
        wheel += steps
        val whole = wheel.toInt()
        if (whole != 0) { input.scroll(whole * 120); wheel -= whole }
    }
    fun onEvent(e: MotionEvent, video: VideoGeometry, w: Int, h: Int): Boolean {
        if (!input.active) return false
        val action = e.actionMasked
        if (action == MotionEvent.ACTION_CANCEL || action == MotionEvent.ACTION_OUTSIDE) {
            cancel(); return true
        }
        if (e.isFromSource(InputDevice.SOURCE_MOUSE) || e.actionMasked == MotionEvent.ACTION_SCROLL) {
            val pos = video.position(e.x, e.y, w, h) ?: run { cancel(); return true }
            input.move(pos)
            if (action == MotionEvent.ACTION_SCROLL) scroll(e.getAxisValue(MotionEvent.AXIS_VSCROLL))
            val next = if (action == MotionEvent.ACTION_UP) 0 else e.buttonState
            for (index in 0..2) {
                val mask = 1 shl index
                if ((next xor mouseButtons) and mask != 0) input.button(index + 1, next and mask != 0)
            }
            mouseButtons = next
            return true
        }
        if (action == MotionEvent.ACTION_DOWN) {
            val point = video.position(e.x, e.y, w, h) ?: return false
            down(e.getPointerId(0), e.x, e.y, e.eventTime, point)
            return true
        }
        if (state == Gesture.IDLE) return true
        if (action == MotionEvent.ACTION_POINTER_UP || e.pointerCount > 2) {
            cancel(); return true
        }
        if (e.pointerCount == 2) {
            val y = (e.getY(0) + e.getY(1)) / 2
            val center = video.position((e.getX(0) + e.getX(1)) / 2, y, w, h)
            if (center == null) cancel()
            else if (action == MotionEvent.ACTION_POINTER_DOWN) secondFinger(y, center)
            else if (state == Gesture.SCROLL) { scroll((y - scrollY) / wheelStep); scrollY = y }
            return true
        }
        val i = e.findPointerIndex(pointer)
        if (i < 0) { cancel(); return true }
        val point = video.position(e.getX(i), e.getY(i), w, h) ?: run { cancel(); return true }
        move(e.getX(i), e.getY(i), e.eventTime, point)
        if (action == MotionEvent.ACTION_UP) up(e.eventTime, point)
        return true
    }
}
