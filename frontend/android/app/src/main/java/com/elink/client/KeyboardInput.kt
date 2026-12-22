package com.elink.client

import android.content.Context
import android.text.InputType
import android.view.*
import android.view.inputmethod.*

internal fun virtualKey(code: Int): Int? = when (code) {
    in KeyEvent.KEYCODE_A..KeyEvent.KEYCODE_Z -> 65 + code - KeyEvent.KEYCODE_A
    in KeyEvent.KEYCODE_0..KeyEvent.KEYCODE_9 -> 48 + code - KeyEvent.KEYCODE_0
    in KeyEvent.KEYCODE_F1..KeyEvent.KEYCODE_F12 -> 112 + code - KeyEvent.KEYCODE_F1
    KeyEvent.KEYCODE_DEL -> 8
    KeyEvent.KEYCODE_TAB -> 9
    KeyEvent.KEYCODE_ENTER, KeyEvent.KEYCODE_NUMPAD_ENTER -> 13
    KeyEvent.KEYCODE_SHIFT_LEFT, KeyEvent.KEYCODE_SHIFT_RIGHT -> 16
    KeyEvent.KEYCODE_CTRL_LEFT, KeyEvent.KEYCODE_CTRL_RIGHT -> 17
    KeyEvent.KEYCODE_ALT_LEFT, KeyEvent.KEYCODE_ALT_RIGHT -> 18
    KeyEvent.KEYCODE_ESCAPE -> 27
    KeyEvent.KEYCODE_SPACE -> 32
    KeyEvent.KEYCODE_PAGE_UP -> 33
    KeyEvent.KEYCODE_PAGE_DOWN -> 34
    KeyEvent.KEYCODE_MOVE_END -> 35
    KeyEvent.KEYCODE_MOVE_HOME -> 36
    KeyEvent.KEYCODE_DPAD_LEFT -> 37
    KeyEvent.KEYCODE_DPAD_UP -> 38
    KeyEvent.KEYCODE_DPAD_RIGHT -> 39
    KeyEvent.KEYCODE_DPAD_DOWN -> 40
    KeyEvent.KEYCODE_FORWARD_DEL -> 46
    KeyEvent.KEYCODE_SEMICOLON -> 186
    KeyEvent.KEYCODE_EQUALS -> 187
    KeyEvent.KEYCODE_COMMA -> 188
    KeyEvent.KEYCODE_MINUS -> 189
    KeyEvent.KEYCODE_PERIOD -> 190
    KeyEvent.KEYCODE_SLASH -> 191
    KeyEvent.KEYCODE_GRAVE -> 192
    KeyEvent.KEYCODE_LEFT_BRACKET -> 219
    KeyEvent.KEYCODE_BACKSLASH -> 220
    KeyEvent.KEYCODE_RIGHT_BRACKET -> 221
    KeyEvent.KEYCODE_APOSTROPHE -> 222
    else -> null
}

internal fun cancelCanvasInput(pointer: PointerInput, touch: TouchInput, input: InputChannel) {
    input.discardPendingMotion()
    pointer.cancel()
    touch.cancel()
    input.releaseKeys()
}

/** Only events delivered to the visible remote canvas are forwarded. */
internal class RemoteCanvas(context: Context, private val session: RemoteSession) : View(context) {
    private val input = session.input
    private val pointer = PointerInput(input, ViewConfiguration.get(context).scaledTouchSlop,
        ViewConfiguration.getLongPressTimeout(), 36f * resources.displayMetrics.density)
    private val touch = TouchInput(input)
    var inputMode: InputMode = InputMode.SCREEN_TOUCH
        set(value) {
            if (field != value) {
                cancelCanvasInput(pointer, touch, input)
                field = value
            }
        }
    private var editing = false
    private val ime get() = context.getSystemService(InputMethodManager::class.java)
    var geometry = session.video
        set(value) { if (field != value) { pointer.cancel(); touch.cancel() }; field = value }
    init {
        isFocusableInTouchMode = true
        isFocusable = true
        // The Windows capture owns the pointer. Avoid a second Android cursor over the video.
        pointerIcon = PointerIcon.getSystemIcon(context, PointerIcon.TYPE_NULL)
    }

    override fun onTouchEvent(event: MotionEvent): Boolean {
        if (event.actionMasked == MotionEvent.ACTION_DOWN) requestFocus()
        if (event.isFromSource(InputDevice.SOURCE_MOUSE) && inputMode != InputMode.POINTER) return false
        pointer.directDrag = inputMode == InputMode.SCREEN_TOUCH
        return if (inputMode == InputMode.TABLET_TOUCH) {
            touch.onEvent(event, geometry, width, height)
        } else {
            pointer.onEvent(event, geometry, width, height)
        }
    }
    override fun onGenericMotionEvent(event: MotionEvent): Boolean {
        return if (inputMode == InputMode.POINTER) pointer.onEvent(event, geometry, width, height) else false
    }
    override fun onHoverEvent(event: MotionEvent): Boolean {
        return if (inputMode == InputMode.POINTER) pointer.onEvent(event, geometry, width, height) else false
    }
    override fun onSizeChanged(w: Int, h: Int, oldw: Int, oldh: Int) {
        cancelCanvasInput(pointer, touch, input)
    }
    override fun onWindowFocusChanged(hasWindowFocus: Boolean) {
        super.onWindowFocusChanged(hasWindowFocus)
        if (!hasWindowFocus) cancelCanvasInput(pointer, touch, input)
    }
    fun cancelInput() {
        cancelCanvasInput(pointer, touch, input)
        hideKeyboard()
        clearFocus()
    }
    override fun onDetachedFromWindow() {
        cancelInput()
        super.onDetachedFromWindow()
    }
    override fun dispatchKeyEvent(event: KeyEvent): Boolean {
        if (!input.active) return super.dispatchKeyEvent(event)
        val vk = virtualKey(event.keyCode) ?: return super.dispatchKeyEvent(event)
        if (event.action == KeyEvent.ACTION_DOWN || event.action == KeyEvent.ACTION_UP) {
            val extended = when (event.keyCode) {
                KeyEvent.KEYCODE_CTRL_RIGHT, KeyEvent.KEYCODE_ALT_RIGHT, KeyEvent.KEYCODE_NUMPAD_ENTER -> true
                else -> extendedKey(vk)
            }
            input.key(vk, event.action == KeyEvent.ACTION_DOWN, extended)
            return true
        }
        return false
    }
    fun showKeyboard() {
        if (session.textAllowed && isAttachedToWindow && hasWindowFocus() && requestFocus()) {
            // A newly attached canvas takes hardware focus without automatically opening the IME.
            editing = true
            ime?.restartInput(this)
            ime?.showSoftInput(this, InputMethodManager.SHOW_IMPLICIT)
        }
    }
    fun hideKeyboard() {
        if (!editing) return
        editing = false
        ime?.hideSoftInputFromWindow(windowToken, 0)
    }
    override fun onCheckIsTextEditor() = editing && session.textAllowed
    private fun acceptsText() = onCheckIsTextEditor() && isAttachedToWindow && hasFocus()
    override fun onCreateInputConnection(info: EditorInfo): InputConnection? {
        if (!onCheckIsTextEditor()) return null
        info.inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_NO_SUGGESTIONS
        info.imeOptions = EditorInfo.IME_FLAG_NO_EXTRACT_UI or EditorInfo.IME_ACTION_NONE or
            EditorInfo.IME_FLAG_NO_PERSONALIZED_LEARNING
        return object : BaseInputConnection(this, true) {
            override fun commitText(text: CharSequence?, newCursorPosition: Int): Boolean {
                if (!acceptsText()) return false
                super.finishComposingText(); editable?.clear()
                input.commit(text?.toString().orEmpty())
                return true
            }
            override fun deleteSurroundingText(beforeLength: Int, afterLength: Int): Boolean {
                if (!acceptsText()) return false
                if (!editable.isNullOrEmpty()) return super.deleteSurroundingText(beforeLength, afterLength)
                repeat(beforeLength.coerceIn(0, 32)) { input.tapKey(8) }
                repeat(afterLength.coerceIn(0, 32)) { input.tapKey(46) }
                return true
            }
            override fun sendKeyEvent(event: KeyEvent) = acceptsText() && dispatchKeyEvent(event)
            override fun performEditorAction(actionCode: Int): Boolean {
                if (!acceptsText()) return false
                input.tapKey(13); return true
            }
        }
    }
}
