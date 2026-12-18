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
    private val picture = buildJsonObject {
        put("width", 1280); put("height", 720); put("fps", 30); put("bitrate_kbps", 4000)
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
            put("mobile_session_v1", true); put("pinned", pinned)
            put("control", requested); put("picture", picture)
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
            put("transport", "webrtc"); put("picture", picture); put("selection", selection())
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
        val actual = m.getValue("picture").jsonObject
        for ((key, range) in listOf("width" to 320..1280, "height" to 240..720)) {
            val dim = actual.getValue(key).jsonPrimitive
            require(!dim.isString && dim.int in range && dim.int % 2 == 0)
        }
        val fps = actual.getValue("fps").jsonPrimitive
        val rate = actual.getValue("bitrate_kbps").jsonPrimitive
        require(!fps.isString && fps.double in 5.0..30.0 && !rate.isString && rate.int in 300..4000)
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
        deadline(15000, "加密连接超时")
        scope.launch {
            try {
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
                finish(e.message?.takeIf { it == "电脑没有可用的 H.264 编码器" } ?: "连接协商失败")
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
            rtc = RtcReceiver(context, answer = { sdp ->
                send(wire.frame("rtc") { putJsonObject("description") { put("type", "answer"); put("sdp", sdp) } })
            }, rendered = {
                if (!stopping && offered && !showing) {
                    wire.firstFrame()
                    showing = true
                    deadline(10000, "数据通道未能建立")
                    send(wire.frame("active"))
                    updateFocus()
                }
            }, dimensions = { w, h, rotation ->
                video = VideoGeometry(w, h, rotation)
            }, opened = { channels = true; updateFocus() }, feedback = input::feedback,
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
                status = "等待桌面首帧…"
            }
            "rtc" -> {
                require(wire.ready && !offered)
                val desc = m.getValue("description").jsonObject
                require(desc["type"] == JsonPrimitive("offer") && desc.getValue("sdp").jsonPrimitive.isString)
                offered = true
                rtc!!.offer(desc.getValue("sdp").jsonPrimitive.content)
            }
            "remembered" -> if (wire.active && confirmed) tls.remember()
            "mode" -> {
                val control = m["control"]
                require(control == JsonPrimitive(false) || control == JsonPrimitive(true))
                wire.mode(control == JsonPrimitive(true)); updateFocus()
            }
            "bye" -> {
                stopping = true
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
