package com.elink.client

import android.content.Context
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
    private val failure: (String) -> Unit
) : PeerConnection.Observer {
    private val main = Handler(Looper.getMainLooper())
    private var closed = false
    private var answered = false
    private var localSet = false
    private var gathered = false
    private var track: VideoTrack? = null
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
        renderer.addFrameListener({ post { rendered() } }, 0f)
    }

    fun offer(sdp: String) {
        check(pc == null && sdp.length in 1..100000)
        val config = PeerConnection.RTCConfiguration(emptyList()).apply {
            sdpSemantics = PeerConnection.SdpSemantics.UNIFIED_PLAN
        }
        val connection = checkNotNull(factory?.createPeerConnection(config, this))
        pc = connection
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
        val video = transceiver.receiver.track() as? VideoTrack ?: return
        post {
            check(track == null)
            track = video
            video.addSink(checkNotNull(view))
        }
    }
    override fun onRemoveTrack(receiver: RtpReceiver) {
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
