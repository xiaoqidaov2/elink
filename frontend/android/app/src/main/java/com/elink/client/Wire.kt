package com.elink.client

import java.io.ByteArrayOutputStream
import java.io.EOFException
import java.io.InputStream
import java.util.UUID
import kotlinx.serialization.json.*

internal data class Peer(
    val id: String, val name: String, val address: String, val port: Int,
    val platform: String, val host: Boolean, val busy: Boolean, val probe: Boolean,
    val online: Boolean = true, val mobile: Boolean = false, val mobileOwner: Boolean = false,
    val route: DiscoveryRoute? = null
) {
    val unavailable: String? get() = commonError ?: if (!probe) "对端版本不支持连接验证" else null
    val remoteError: String? get() = commonError ?: if (!mobile) "电脑端暂不支持手机远控" else null
    private val commonError: String? get() = when {
        !online -> "已离线"
        busy -> "设备正在使用中"
        !host || port == 0 -> "未开放桌面共享"
        !platform.startsWith("Windows", ignoreCase = true) -> "仅支持 Windows 被控端"
        else -> null
    }
}

internal object Wire {
    const val DATAGRAM = 2048
    const val LINE = 131072
    private const val DISCOVERY = "elink-discovery-v1"
    private const val SESSION = "elink-session-v1"
    private val idPattern = Regex("[0-9a-f]{8,64}")
    fun newId() = UUID.randomUUID().toString().replace("-", "")

    private fun JsonElement.text() = jsonPrimitive.also { require(it.isString) }.content
    private fun JsonObject.string(key: String) = getValue(key).text()
    private fun JsonObject.flag(key: String): Boolean = getValue(key).jsonPrimitive.run {
        require(!isString)
        boolean
    }
    private fun JsonObject.roles() = getValue("roles").jsonArray.map { it.text() }
    private fun decode(bytes: ByteArray) = Json.parseToJsonElement(
        bytes.decodeToString(throwOnInvalidSequence = true)
    ).jsonObject

    fun query(id: String) = buildJsonObject {
        put("proto", DISCOVERY)
        put("kind", "query")
        put("id", id)
        put("name", "Elink Android")
        put("platform", "Android")
        put("hosting", false)
        put("session_port", 0)
        putJsonArray("roles") {}
    }.toString().encodeToByteArray()

    fun announcement(bytes: ByteArray, source: String): Peer? {
        require(bytes.size <= DATAGRAM)
        val m = decode(bytes)
        require(m.string("proto") == DISCOVERY)
        val kind = m.string("kind")
        require(kind == "announce" || kind == "query")
        val id = m.string("id")
        require(idPattern.matches(id))
        val name = m.string("name")
        val platform = m["platform"]?.text().orEmpty()
        val version = m["version"]?.text().orEmpty()
        require(name.codePointCount(0, name.length) in 1..80)
        require(platform.codePointCount(0, platform.length) <= 40)
        require(version.codePointCount(0, version.length) <= 24)
        m.flag("hosting")
        val port = m["session_port"]?.jsonPrimitive?.run {
            require(!isString && content.matches(Regex("0|[1-9][0-9]{0,4}")))
            int
        } ?: 0
        require(port in 0..65535)
        val host = if ("roles" in m) "host" in m.roles() else port > 0
        val busy = "busy" in m && m.flag("busy")
        val probe = "probe_only" in m && m.flag("probe_only")
        val mobile = "mobile_session_v1" in m && m.flag("mobile_session_v1") && m["desktop_tls"] == JsonPrimitive(true)
        val owner = "mobile_owner_v1" in m && m.flag("mobile_owner_v1")
        return if (kind == "query") null else Peer(
            id, name, source, port, platform, host, busy, probe, mobile = mobile,
            mobileOwner = owner && mobile && host && port > 0 && platform.startsWith("Windows", ignoreCase = true)
        )
    }

    fun message(kind: String, sender: String, target: String, session: String): ByteArray {
        require(kind == "probe" || kind == "bye")
        require(listOf(sender, target, session).all { idPattern.matches(it) })
        return (buildJsonObject {
            put("proto", SESSION)
            put("kind", kind)
            put("id", sender)
            put("target", target)
            put("session", session)
        }.toString() + "\n").encodeToByteArray()
    }

    fun read(input: InputStream): JsonObject {
        val line = ByteArrayOutputStream()
        while (true) {
            val byte = input.read()
            if (byte < 0) throw EOFException("对端提前断开")
            if (byte == 10) break
            require(line.size() < LINE) { "信令消息过长" }
            line.write(byte)
        }
        val m = decode(line.toByteArray())
        require(m.string("proto") == SESSION && m.string("kind").isNotEmpty())
        return m
    }

    fun checkAck(m: JsonObject, kind: String, peer: String, local: String, session: String) {
        if (m.string("kind") == "error") {
            error(if (m["message"] == JsonPrimitive("设备正在使用中")) "设备正在使用中" else "对端拒绝验证")
        }
        require(m.string("kind") == kind && m.string("id") == peer && m.string("target") == local
            && m.string("session") == session) { "信令确认与本次连接不匹配" }
        if (kind == "probe_ack") require("host" in m.roles())
    }
}
