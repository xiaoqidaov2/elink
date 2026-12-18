package com.elink.client

import android.content.Context
import android.os.SystemClock
import android.os.Handler
import android.os.Looper
import java.nio.ByteBuffer
import org.webrtc.*

/** All Android and native ownership changes run on the main thread, never in a WebRTC callback. */
internal class RtcReceiver(
    private val context: Context,
    private val answer: (String) -> Unit,
    private val rendered: () -> Unit,
    private val dimensions: (Int, Int, Int) -> Unit,
    private val opened: () -> Unit,
    private val feedback: (ByteArray) -> Unit,
    private val profiles: List<DecoderProfile>,
    private val stats: (String) -> Unit,
    private val sound: (String) -> Unit,
    private val failure: (String) -> Unit
) : PeerConnection.Observer {
    private val main = Handler(Looper.getMainLooper())
    private var closed = false
    private var answered = false
    private var localSet = false
    private var gathered = false
    private var track: VideoTrack? = null
    private val audio = AudioReceiver(sound)
    private var audioAllowed = false
    private var started = 0L
    private var firstMs = -1L
    private var previousAt = 0L
    private var previousDecoded = 0L
    private var renderedCount = 0L
    private var collecting = false
    private var playing = false
    private var previousAudio = 0L
    private var silentPolls = 0
    private val presentation = object : EglRenderer.FrameListener {
        override fun onFrame(bitmap: android.graphics.Bitmap?) = post {
            renderedCount++
            if (firstMs < 0 && started > 0) {
                firstMs = SystemClock.elapsedRealtime() - started
                rendered()
            }
            view?.addFrameListener(this, 0f)
        }
    }
    private var egl: EglBase? = null
    private var factory: PeerConnectionFactory? = null
    private var pc: PeerConnection? = null
    private val channels = mutableMapOf<String, DataChannel>()
    var view: SurfaceViewRenderer? = null
        private set

    private fun post(action: () -> Unit) {
        main.post {
            if (!closed) try { action() } catch (_: RuntimeException) { failure("媒体处理失败") }
        }
    }

    fun prepare() {
        val app = context.applicationContext
        if (!initialized) {
            PeerConnectionFactory.initialize(PeerConnectionFactory.InitializationOptions.builder(app)
                .setEnableInternalTracer(false).createInitializationOptions())
            initialized = true
        }
        val shared = EglBase.create().also { egl = it }.eglBaseContext
        val decoders = DefaultVideoDecoderFactory(shared)
        check(decoders.supportedCodecs.any { it.name.equals("H264", true) }) { "本机没有可用的 H.264 解码器" }
        factory = PeerConnectionFactory.builder()
            .setOptions(PeerConnectionFactory.Options().apply { disableNetworkMonitor = true })
            .setVideoDecoderFactory(decoders).createPeerConnectionFactory()
        val renderer = SurfaceViewRenderer(context)
        view = renderer
        renderer.init(shared, object : RendererCommon.RendererEvents {
            override fun onFirstFrameRendered() = Unit
            override fun onFrameResolutionChanged(width: Int, height: Int, rotation: Int) =
                post { dimensions(width, height, rotation) }
        })
        renderer.setScalingType(RendererCommon.ScalingType.SCALE_ASPECT_FIT)
        // Scale zero signals presentation without copying a bitmap of the desktop.
        renderer.addFrameListener(presentation, 0f)
        renderer.setEnableHardwareScaler(true)
    }

    fun offer(sdp: String) {
        check(pc == null && sdp.length in 1..100000)
        val config = PeerConnection.RTCConfiguration(emptyList()).apply {
            sdpSemantics = PeerConnection.SdpSemantics.UNIFIED_PLAN
            audioJitterBufferFastAccelerate = true
        }
        val connection = checkNotNull(factory?.createPeerConnection(config, this))
        pc = connection
        connection.setAudioPlayout(false)
        started = SystemClock.elapsedRealtime()
        previousAt = started
        connection.setRemoteDescription(object : DescriptionObserver() {
            override fun onSetSuccess() = post {
                connection.createAnswer(object : DescriptionObserver() {
                    override fun onCreateSuccess(description: SessionDescription) = post {
                        connection.setLocalDescription(object : DescriptionObserver() {
                            override fun onSetSuccess() = post { localSet = true; sendAnswer() }
                        }, description)
                    }
                }, MediaConstraints())
            }
        }, SessionDescription(SessionDescription.Type.OFFER, sdp))
    }

    private fun sendAnswer() {
        if (!localSet || !gathered || answered) return
        val sdp = checkNotNull(pc?.localDescription).description
        if (sdp.length > 100000 || !sdp.contains("H264/90000", ignoreCase = true) ||
            !sdp.contains("packetization-mode=1") || !sdp.contains("profile-level-id=42e01f", ignoreCase = true)) {
            failure("本机无法协商 H.264 Baseline 3.1 视频")
            return
        }
        answered = true
        answer(sdp)
    }

    private open inner class DescriptionObserver : SdpObserver {
        override fun onCreateSuccess(description: SessionDescription) = Unit
        override fun onSetSuccess() = Unit
        override fun onCreateFailure(reason: String) = post { failure("生成 WebRTC 应答失败") }
        override fun onSetFailure(reason: String) = post { failure("应用 WebRTC 会话描述失败") }
    }

    override fun onIceGatheringChange(state: PeerConnection.IceGatheringState) {
        if (state == PeerConnection.IceGatheringState.COMPLETE) post { gathered = true; sendAnswer() }
    }
    override fun onConnectionChange(state: PeerConnection.PeerConnectionState) {
        if (state == PeerConnection.PeerConnectionState.FAILED || state == PeerConnection.PeerConnectionState.CLOSED) {
            post { failure("WebRTC 连接已断开") }
        }
    }
    override fun onTrack(transceiver: RtpTransceiver) {
        when (val remoteTrack = transceiver.receiver.track()) {
            is VideoTrack -> post {
                check(track == null)
                track = remoteTrack
                remoteTrack.addSink(checkNotNull(view))
            }
            is AudioTrack -> post {
                if (audioAllowed) audio.attach(remoteTrack) else remoteTrack.setEnabled(false)
            }
        }
    }
    fun setPlayback(allowed: Boolean, level: Int, foreground: Boolean) {
        audioAllowed = allowed
        playing = allowed && foreground && level > 0
        audio.update(level, playing)
        runCatching { pc?.setAudioPlayout(playing) }.onFailure { sound("系统声音不可用") }
    }
    fun poll() {
        val current = pc ?: return
        if (closed || collecting) return
        collecting = true
        current.getStats(RTCStatsCollectorCallback { report -> post {
            collecting = false
            val now = SystemClock.elapsedRealtime()
            val elapsed = (now - previousAt).coerceAtLeast(1)
            val inbound = report.statsMap.values.filter { it.type == "inbound-rtp" }.map { it.members }
            if (playing) {
                val bytes = (inbound.find { it["kind"] == "audio" }?.get("bytesReceived") as? Number)?.toLong() ?: 0L
                if (bytes == previousAudio) silentPolls++ else {
                    if (silentPolls >= 3) sound("声音已恢复")
                    silentPolls = 0
                }
                if (silentPolls == 3) sound("未收到系统声音，继续显示画面")
                previousAudio = bytes
            }
            val video = inbound.find { it["kind"] == "video" || it["mediaType"] == "video" } ?: return@post
            fun number(key: String) = (video[key] as? Number)?.toDouble() ?: 0.0
            val decoded = number("framesDecoded").toLong()
            val name = video["decoderImplementation"]?.toString().orEmpty()
            val match = profiles.firstOrNull { it.name.equals(name, true) }
            val path = when {
                name.contains("goldfish", true) || name.contains("ranchu", true) -> "模拟器 $name"
                match?.hardware == true -> "硬解 $name"
                match != null || name.contains("openh264", true) -> "软解（硬解不可用或已回退）$name"
                else -> "解码路径未确认 $name"
            }
            val buffer = 1000 * number("jitterBufferDelay") / number("jitterBufferEmittedCount").coerceAtLeast(1.0)
            stats("$path · 首帧 $firstMs ms\n解码 ${(decoded-previousDecoded)*1000/elapsed} / 渲染 ${renderedCount*1000/elapsed} fps · " +
                "抖动 ${(number("jitter")*1000).toInt()} ms · 缓冲均值 ${buffer.toInt()} ms · 丢包 ${number("packetsLost").toLong()}")
            previousAt = now
            previousDecoded = decoded
            renderedCount = 0
        } })
    }
    override fun onRemoveTrack(receiver: RtpReceiver) {
        if (receiver.track() is AudioTrack) post { audio.detach(); sound("电脑已停止共享声音") }
        if (receiver.track() is VideoTrack) post { failure("电脑已停止共享画面") }
    }
    override fun onDataChannel(channel: DataChannel) {
        val label = channel.label()
        main.post {
            if (closed || label !in setOf("control", "motion") || channels.containsKey(label)) {
                channel.dispose()
                if (!closed) failure("数据通道无效")
                return@post
            }
            channels[label] = channel
            channel.registerObserver(object : DataChannel.Observer {
                override fun onBufferedAmountChange(previous: Long) = Unit
                override fun onStateChange() = post { checkChannels() }
                override fun onMessage(buffer: DataChannel.Buffer) {
                    if (!buffer.binary || buffer.data.remaining() !in 8..4194312) return
                    val bytes = ByteArray(buffer.data.remaining())
                    buffer.data.get(bytes)
                    post { feedback(bytes) }
                }
            })
            checkChannels()
        }
    }
    private fun checkChannels() {
        if (channels.values.any { it.state() in listOf(DataChannel.State.CLOSED, DataChannel.State.CLOSING) }) {
            failure("数据通道已断开")
        } else if (channels.size == 2 && channels.values.all { it.state() == DataChannel.State.OPEN }) opened()
    }
    fun send(label: String, bytes: ByteBuffer): Boolean {
        val channel = channels[label] ?: return false
        if (closed || channel.state() != DataChannel.State.OPEN) return false
        if (channel.bufferedAmount() > (if (label == "motion") 16384 else 262144)) return false
        return channel.send(DataChannel.Buffer(bytes, true))
    }
    fun close() {
        if (closed) return
        closed = true
        view?.let { track?.removeSink(it) }
        audio.detach()
        channels.values.forEach { it.unregisterObserver(); it.dispose() }
        channels.clear()
        pc?.dispose()
        view?.release()
        factory?.dispose()
        egl?.release()
        view = null
    }
    override fun onSignalingChange(state: PeerConnection.SignalingState) = Unit
    override fun onIceConnectionChange(state: PeerConnection.IceConnectionState) = Unit
    override fun onIceConnectionReceivingChange(receiving: Boolean) = Unit
    override fun onIceCandidate(candidate: IceCandidate) = Unit
    override fun onIceCandidatesRemoved(candidates: Array<out IceCandidate>) = Unit
    override fun onAddStream(stream: MediaStream) = Unit
    override fun onRemoveStream(stream: MediaStream) = Unit
    override fun onRenegotiationNeeded() = Unit

    companion object { private var initialized = false }
}
