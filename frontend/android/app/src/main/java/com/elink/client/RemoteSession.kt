package com.elink.client

import android.content.Context
import androidx.compose.runtime.*
import java.net.SocketTimeoutException
import javax.net.ssl.SSLException
import kotlinx.coroutines.*
import kotlinx.coroutines.channels.Channel
import kotlinx.serialization.json.*

internal class Negotiation(val local: String, val peer: Peer, val requested: Boolean) {
    val id = Wire.newId()
    var revision = 0
        private set
    private var candidates = emptyList<String>()
    private var permitted = requested
    var text = false
        private set
    var control = false
        private set
    var ready = false
        private set
    var active = false
        private set
    var initial = Picture()
    var actual = Picture()
        private set
    var touch = false
        private set
    var audio = false
        private set
    var adjustable = false
        private set
    fun pictureChange(seq: Long, picture: Picture): ByteArray {
        check(active && adjustable && seq > 0)
        return frame("mobile_picture") { put("seq", seq); put("picture", picture.json()) }
    }

    fun frame(kind: String, fields: JsonObjectBuilder.() -> Unit = {}): ByteArray {
        val data = buildJsonObject {
            put("proto", "elink-session-v1"); put("kind", kind)
            put("id", local); put("target", peer.id); put("session", id); put("revision", revision)
            fields()
        }.toString().encodeToByteArray()
        require(data.size <= Wire.LINE)
        return data + 10.toByte()
    }
    fun request(pinned: Boolean = false): ByteArray {
        check(peer.remoteError == null && peer.id != local)
        return frame("request") {
            put("mobile_session_v1", true); put("mobile_audio_v1", true); put("pinned", pinned)
            put("control", requested); put("picture", initial.json())
            put("mobile_picture_v1", true); put("mobile_touch_v1", requested)
            put("transport", "webrtc"); put("codec_selection", true)
        }
    }
    fun checkPeer(m: JsonObject) {
        require(m["id"] == JsonPrimitive(peer.id) && m["target"] == JsonPrimitive(local) &&
            m["session"] == JsonPrimitive(id))
    }
    fun capabilities(m: JsonObject) {
        require(revision == 0 && candidates.isEmpty())
        val encoders = m.getValue("capabilities").jsonObject.getValue("encoders").jsonObject
        candidates = listOf("h264_nvenc", "h264_qsv", "h264_amf", "libx264").filter {
            val spec = encoders[it] as? JsonObject
            spec?.get("codec") == JsonPrimitive("h264") && spec["state"] == JsonPrimitive("available")
        }
        check(candidates.isNotEmpty()) { "电脑没有可用的 H.264 编码器" }
    }
    private fun selection() = buildJsonObject {
        put("encoder", candidates[revision - 1]); put("codec", "h264"); put("decoder", "h264_mediacodec")
    }
    fun select(): ByteArray {
        check(!active && revision < candidates.size) { "没有可启动的 H.264 编解码组合" }
        revision++
        ready = false
        return frame("select") {
            put("transport", "webrtc"); put("picture", initial.json()); put("selection", selection())
            putJsonObject("preference") { put("codec", "h264"); put("encoder", "auto"); put("decoder", "h264_mediacodec") }
            putJsonObject("capabilities") {
                putJsonObject("decoders") {
                    putJsonObject("h264_mediacodec") { put("codec", "h264"); put("state", "available") }
                }
            }
        }
    }
    fun accept(m: JsonObject) {
        require(!ready && revision > 0 && m["revision"] == JsonPrimitive(revision))
        require(m["mobile_session_v1"] == JsonPrimitive(true) && m["transport"] == JsonPrimitive("webrtc"))
        require(m["selection"] == selection())
        actual = Picture.read(m.getValue("picture").jsonObject)
        audio = m["mobile_audio_v1"] == JsonPrimitive(true)
        adjustable = m["mobile_picture_v1"] == JsonPrimitive(true)
        touch = permitted && m["control"] == JsonPrimitive(true) && m["mobile_touch_v1"] == JsonPrimitive(true)
        permitted = permitted && m["control"] == JsonPrimitive(true)
        text = permitted && m["text_input"] == JsonPrimitive(true)
        ready = true
    }
    fun firstFrame() {
        require(ready && !active)
        active = true
    }
    fun mode(enabled: Boolean) {
        if (enabled) require(active) else permitted = false
        control = active && permitted && enabled
        if (!permitted) text = false
    }
}

internal class RemoteSession(
    private val context: Context, local: String, val peer: Peer, control: Boolean,
    private val ended: (String) -> Unit
) {
    private val tls = DesktopTls(context, peer)
    private val wire = Negotiation(local, peer, control)
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private val outgoing = Channel<ByteArray>(32)
    private var rtc: RtcReceiver? = null
    private var timeout: Job? = null
    private var closed = false
    private var stopping = false
    private var offered = false
    var confirmed by mutableStateOf(false)
        private set
    private var hasCapabilities = false
    private var channels = false
    private var foreground = false
    private var connected = false
    var status by mutableStateOf("正在建立加密连接…")
        private set
    var code by mutableStateOf("")
        private set
    var renderer by mutableStateOf<org.webrtc.SurfaceViewRenderer?>(null)
        private set
    var video by mutableStateOf(VideoGeometry(1280, 720, 0))
        private set
    var showing by mutableStateOf(false)
        private set
    var controlling by mutableStateOf(false)
        private set
    val prefs = AppSettings(context)
    var volume by mutableIntStateOf(prefs.volume)
        private set
    var sound by mutableStateOf("等待声音协商")
        private set
    var runtimeInfo by mutableStateOf("")
        private set
    var metrics by mutableStateOf("等待首帧统计")
        private set
    var touchAvailable by mutableStateOf(false)
        private set
    var touchError by mutableStateOf("")
        private set
    val canAdjust get() = wire.adjustable
    val canPlay get() = wire.audio
    var quality by mutableStateOf(DisplaySettings())
        private set
    var actual by mutableStateOf(Picture())
        private set
    var qualityStatus by mutableStateOf("")
        private set
    var applying by mutableStateOf(false)
        private set
    private var pendingQuality = DisplaySettings()
    private var changeSeq = 0L
    private var profiles = emptyList<DecoderProfile>()
    fun supports(value: DisplaySettings): Boolean {
        val p = value.resolve()
        return profiles.isEmpty() || profiles.any { (p.height to p.fps) in it.supported }
    }
    fun configure(value: DisplaySettings) {
        if (!canAdjust || !showing || applying || !supports(value) || stopping || closed) return
        pendingQuality = value
        applying = true
        qualityStatus = "正在应用…"
        send(wire.pictureChange(++changeSeq, value.resolve()))
    }
    fun changeVolume(level: Int) {
        volume = level.coerceIn(0,100)
        prefs.volume = volume
        updatePlayback()
    }
    private fun updatePlayback() {
        rtc?.setPlayback(canPlay, volume, foreground && showing && !stopping)
    }
    val textAllowed get() = wire.text && controlling
    val input = InputChannel { label, bytes ->
        val ok = try {
            rtc?.send(label, bytes) == true
        } catch (_: IllegalStateException) {
            false
        }
        if (!ok && label == "control" && !stopping) {
            android.os.Handler(context.mainLooper).post { finish("控制通道不可用，已释放输入") }
        }
        ok
    }

    fun start() {
        input.onTouchFailure = {
            touchAvailable = false
            touchError = "电脑触控注入失败，已切回屏幕触控"
        }
        deadline(15000, "加密连接超时")
        scope.launch {
            try {
                profiles = withContext(Dispatchers.Default) { runCatching { DecoderProfile.probe() }.getOrDefault(emptyList()) }
                if (!supports(DisplaySettings())) {
                    val best = profiles.flatMap { it.supported }.maxByOrNull { it.first * it.second }
                        ?: error("本机不支持移动会话的 H.264 规格")
                    quality = DisplaySettings(best.first, best.second)
                    wire.initial = quality.resolve()
                }
                val socket = withContext(Dispatchers.IO) { tls.connect() }
                connected = true
                val output = socket.outputStream
                val source = socket.inputStream.buffered()
                scope.launch(Dispatchers.IO) {
                    try {
                        for (bytes in outgoing) { output.write(bytes); output.flush() }
                    } catch (_: Exception) {
                        withContext(Dispatchers.Main) { finish("信令发送失败") }
                    }
                }
                confirmed = tls.known
                code = tls.code
                status = "等待电脑确认…"
                deadline(30000, "等待电脑确认超时")
                send(wire.request(confirmed))
                while (isActive) {
                    val msg = withContext(Dispatchers.IO) { Wire.read(source) }
                    handle(msg)
                }
            } catch (_: CancellationException) {
                // Closed by the screen or the peer.
            } catch (_: SSLException) {
                finish(if (tls.identityChanged) "电脑身份已变化，已停止连接" else "电脑忙碌或加密连接失败，请检查设备身份和时间")
            } catch (_: SocketTimeoutException) {
                finish("连接超时，请检查电脑和网络")
            } catch (_: java.io.IOException) {
                finish(if (stopping) "已断开连接" else "连接失败或电脑已断开")
            } catch (e: IllegalStateException) {
                finish(e.message?.takeIf { it.contains("H.264") } ?: "连接协商失败")
            } catch (_: Exception) {
                finish("连接协商失败，请检查双方版本与解码能力")
            }
        }
        scope.launch {
            var tick = 0
            while (isActive) {
                delay(50)
                input.flushMotion()
                if (++tick % 10 == 0) input.heartbeat()
                if (tick % 40 == 0 && showing && foreground) rtc?.poll()
            }
        }
    }

    private fun deadline(ms: Long, reason: String) {
        timeout?.cancel()
        timeout = scope.launch { delay(ms); finish(reason) }
    }
    private fun send(bytes: ByteArray) {
        if (!closed && outgoing.trySend(bytes).isFailure) finish("信令队列已满")
    }
    fun confirm() {
        if (confirmed || stopping || closed || code.isEmpty()) return
        confirmed = true
        code = ""
        if (hasCapabilities) negotiate() else status = "等待电脑确认…"
    }
    private fun negotiate() {
        try {
            status = "正在协商 H.264 画面…"
            val next = wire.select()
            offered = false
            channels = false
            renderer = null
            rtc?.close()
            rtc = RtcReceiver(context, profiles = profiles, stats = { metrics = it }, sound = { sound = it }, answer = { sdp ->
                send(wire.frame("rtc") { putJsonObject("description") { put("type", "answer"); put("sdp", sdp) } })
            }, rendered = {
                if (!stopping && offered && !showing) {
                    wire.firstFrame()
                    showing = true
                    deadline(10000, "数据通道未能建立")
                    send(wire.frame("active"))
                    updateFocus()
                    val saved = prefs.picture
                    if (canAdjust && saved != quality && supports(saved)) configure(saved)
                }
            }, dimensions = { w, h, rotation ->
                video = VideoGeometry(w, h, rotation)
            }, opened = { channels = true; updateFocus() }, feedback = ::feedback,
                failure = { if (!stopping && !closed) finish(it) })
            rtc!!.prepare()
            renderer = rtc!!.view
            deadline(30000, "未收到可显示的桌面首帧")
            send(next)
        } catch (e: IllegalStateException) {
            finish(e.message?.takeIf { it.contains("H.264") } ?: "无法启动视频解码")
        } catch (_: LinkageError) {
            finish("本机无法加载 WebRTC 解码组件")
        } catch (_: Exception) {
            finish("初始化 WebRTC 失败")
        }
    }
    private fun feedback(bytes: ByteArray) {
        val frame = ControlFrame.decode(bytes)
        if (frame["name"] != JsonPrimitive("host_stats")) {
            input.feedback(frame)
            return
        }
        val args = frame["args"] as? JsonObject ?: return
        val video = args["video"] as? JsonObject ?: return
        fun value(key: String) = (video[key] as? JsonPrimitive)?.doubleOrNull?.toInt()?.toString() ?: "—"
        val rtt = (args["rtt_ms"] as? JsonPrimitive)?.doubleOrNull?.toInt()?.toString() ?: "—"
        runtimeInfo = "运行目标 ${value("effective_fps")} fps · ${value("effective_kbps")} kbps · RTT $rtt ms"
    }
    private fun handle(m: JsonObject) {
        val kind = m.getValue("kind").jsonPrimitive.content
        wire.checkPeer(m)
        if (kind == "error") {
            val reason = m["message"]?.jsonPrimitive?.content.orEmpty()
            finish(when {
                "使用中" in reason -> "电脑正在使用中"
                "超时" in reason -> "电脑确认或会话超时"
                "未允许" in reason -> "电脑未允许共享"
                else -> "电脑拒绝或未能启动共享"
            })
            return
        }
        if (stopping && kind != "bye" && kind != "bye_ack") return
        if (kind in setOf("ready", "candidate_failed", "rtc", "remembered", "mode") &&
            m["revision"] != JsonPrimitive(wire.revision)) return
        when (kind) {
            "ping" -> send(wire.frame("pong") { put("token", m.getValue("token")) })
            "pong" -> Unit
            "capabilities" -> {
                require(m["revision"] == JsonPrimitive(0))
                wire.capabilities(m)
                hasCapabilities = true
                status = "请核对本次连接码"
                if (confirmed) {
                    code = ""
                    negotiate()
                }
            }
            "candidate_failed" -> {
                require(confirmed && wire.revision > 0 && !showing)
                negotiate()
            }
            "ready" -> {
                wire.accept(m)
                touchAvailable = wire.touch
                actual = wire.actual
                sound = if (canPlay) "等待系统声音" else "电脑未协商系统声音"
                updatePlayback()
                status = "等待桌面首帧…"
            }
            "rtc" -> {
                require(wire.ready && !offered)
                val desc = m.getValue("description").jsonObject
                require(desc["type"] == JsonPrimitive("offer") && desc.getValue("sdp").jsonPrimitive.isString)
                offered = true
                rtc!!.offer(desc.getValue("sdp").jsonPrimitive.content)
            }
            "mobile_applied" -> {
                if (!applying || m["revision"] != JsonPrimitive(wire.revision) || m["seq"] != JsonPrimitive(changeSeq)) return
                applying = false
                val result = runCatching { Picture.read(m.getValue("picture").jsonObject) }.getOrNull()
                if (result != null && m["message"] == JsonPrimitive("")) {
                    actual = result
                    quality = pendingQuality
                    prefs.picture = quality
                    qualityStatus = "已应用"
                } else qualityStatus = "调整失败，保留上次画质"
            }
            "remembered" -> if (wire.active && confirmed) tls.remember()
            "mode" -> {
                val control = m["control"]
                require(control == JsonPrimitive(false) || control == JsonPrimitive(true))
                wire.mode(control == JsonPrimitive(true)); updateFocus()
            }
            "bye" -> {
                stopping = true
                updatePlayback()
                controlling = false
                input.stop()
                send(wire.frame("bye_ack"))
                deadline(300, "电脑已结束共享")
            }
            "bye_ack" -> { require(stopping); finish("已断开连接") }
            else -> error("消息与会话阶段不匹配")
        }
    }
    fun foreground(value: Boolean) { foreground = value; updateFocus() }
    private fun updateFocus() {
        if (closed || stopping) return
        updatePlayback()
        controlling = foreground && showing && wire.control && channels
        if (controlling) input.start(wire.text) else input.stop()
        if (showing && !channels) status = "正在建立数据通道…"
        if (showing && channels) {
            timeout?.cancel()
            status = if (controlling) "远程控制" else "仅观看"
        }
    }
    fun watchOnly() {
        if (!controlling) return
        wire.mode(false); updateFocus()
        send(wire.frame("mode") { put("control", false) })
    }
    fun disconnect() {
        if (closed || stopping) return
        if (!connected) return finish("已取消连接")
        stopping = true
        updatePlayback()
        controlling = false
        input.stop()
        send(wire.frame("bye"))
        deadline(1200, "已断开连接")
    }
    fun dispose() = finish("")
    private fun finish(reason: String) {
        if (closed) return
        closed = true
        stopping = true
        input.stop()
        scope.cancel()
        outgoing.close()
        runCatching { tls.close() }
        rtc?.close()
        renderer = null
        if (reason.isNotEmpty()) ended(reason)
    }
}
