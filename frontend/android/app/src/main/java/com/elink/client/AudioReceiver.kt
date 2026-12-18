package com.elink.client

import org.webrtc.AudioTrack

/** The PeerConnection owns this track and WebRTC owns Android AudioTrack playout. */
internal class AudioReceiver(private val status: (String) -> Unit) {
    private var track: AudioTrack? = null
    private var volume = 0
    private var enabled = false
    fun attach(value: AudioTrack) {
        detach()
        track = value
        update(volume, enabled)
    }
    fun update(level: Int, play: Boolean) {
        volume = level.coerceIn(0, 100)
        enabled = play
        val current = track ?: return
        runCatching {
            current.setVolume(volume / 100.0)
            check(current.setEnabled(enabled && volume > 0))
            status(if (volume == 0) "已静音" else if (enabled) "声音 $volume%" else "声音暂停")
        }.onFailure { detach(); status("音频播放失败，继续显示画面") }
    }
    fun detach() {
        runCatching { track?.setEnabled(false) }
        track = null
    }
}
