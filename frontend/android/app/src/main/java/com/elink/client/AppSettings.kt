package com.elink.client

import android.content.Context

internal class AppSettings(context: Context) {
    private val prefs = context.getSharedPreferences("display", Context.MODE_PRIVATE)
    var picture: DisplaySettings
        get() = runCatching { DisplaySettings(prefs.getInt("height",0), prefs.getInt("fps",0), prefs.getInt("rate",0)) }.getOrDefault(DisplaySettings())
        set(value) { prefs.edit().putInt("height",value.height).putInt("fps",value.fps).putInt("rate",value.rate).apply() }
    var volume: Int
        get() = prefs.getInt("volume", 100).coerceIn(0, 100)
        set(value) { prefs.edit().putInt("volume", value).apply() }
    var mode: InputMode
        get() = InputMode.entries.firstOrNull { it.name == prefs.getString("input", null) } ?: InputMode.SCREEN_TOUCH
        set(value) { prefs.edit().putString("input", value.name).apply() }
    var fullscreen: Boolean
        get() = prefs.getBoolean("fullscreen", true)
        set(value) { prefs.edit().putBoolean("fullscreen", value).apply() }
    var ball: BallPosition
        get() = BallPosition(prefs.getFloat("ballX", 1f), prefs.getFloat("ballY", 1f)).bounded()
        set(value) {
            val point = value.bounded()
            prefs.edit().putFloat("ballX", point.x).putFloat("ballY", point.y).apply()
        }
    var orientation: Int
        get() = prefs.getInt("orientation", 0).coerceIn(0, 2)
        set(value) { prefs.edit().putInt("orientation", value).apply() }
}
