package com.elink.client

import android.media.MediaCodecInfo.CodecProfileLevel
import android.media.MediaCodecList
import android.os.Build
import kotlin.math.*
import kotlinx.serialization.json.*

internal data class Picture(val width: Int = 1280, val height: Int = 720, val fps: Int = 30, val rate: Int = 4000) {
    init {
        require(width in 320..1280 && height in 240..720 && width % 2 == 0 && height % 2 == 0)
        require(fps in 5..30 && rate in 300..4000)
    }
    fun json() = buildJsonObject {
        put("width", width); put("height", height); put("fps", fps); put("bitrate_kbps", rate)
    }
    val summary get() = "${width}×$height · $fps fps · $rate kbps"
    companion object {
        fun read(data: JsonObject): Picture {
            fun number(key: String) = data.getValue(key).jsonPrimitive.also { require(!it.isString) }
            val fps = number("fps").double
            require(fps in 5.0..30.0)
            return Picture(number("width").int, number("height").int, fps.roundToInt(), number("bitrate_kbps").int)
        }
    }
}

internal data class DisplaySettings(val height: Int = 0, val fps: Int = 0, val rate: Int = 0) {
    init { require(height in heights && fps in rates && rate in bitrates) }
    fun resolve() = Picture(when (height) { 360 -> 640; 540 -> 960; else -> 1280 },
        height.takeIf { it > 0 } ?: 720, fps.takeIf { it > 0 } ?: 30, rate.takeIf { it > 0 } ?: 4000)
    companion object {
        val heights = listOf(0, 360, 540, 720)
        val rates = listOf(0, 15, 24, 30)
        val bitrates = listOf(0, 1000, 2000, 3000, 4000)
    }
}

internal data class DecoderProfile(val name: String, val hardware: Boolean, val supported: Set<Pair<Int, Int>>) {
    companion object {
        fun probe(): List<DecoderProfile> = MediaCodecList(MediaCodecList.REGULAR_CODECS).codecInfos
            .filter { !it.isEncoder && it.supportedTypes.contains("video/avc") }.mapNotNull { codec ->
                runCatching {
                    val caps = codec.getCapabilitiesForType("video/avc")
                    val video = checkNotNull(caps.videoCapabilities)
                    require(caps.profileLevels.any { it.level >= CodecProfileLevel.AVCLevel31 &&
                        it.profile in setOf(CodecProfileLevel.AVCProfileBaseline, CodecProfileLevel.AVCProfileConstrainedBaseline,
                            CodecProfileLevel.AVCProfileMain, CodecProfileLevel.AVCProfileHigh) })
                    val combinations = buildSet {
                        for (h in DisplaySettings.heights.drop(1)) for (fps in DisplaySettings.rates.drop(1)) {
                            val p = DisplaySettings(h, fps).resolve()
                            if (video.areSizeAndRateSupported(p.width, h, fps.toDouble())) add(h to fps)
                        }
                    }
                    DecoderProfile(codec.name, Build.VERSION.SDK_INT >= 29 && codec.isHardwareAccelerated, combinations)
                }.getOrNull()
            }
    }
}

/** Renderer and input share one child layout, including the inverse mapping for cropped video. */
internal data class Viewport(val zoom: Float = 1f, val panX: Float = 0f, val panY: Float = 0f) {
    fun bounds(w: Int, h: Int, aspect: Float): Bounds {
        val width = (min(w.toFloat(), h * aspect) * zoom).roundToInt().coerceAtLeast(1)
        val height = (width / aspect).roundToInt().coerceAtLeast(1)
        fun origin(frame: Int, view: Int, pan: Float) = if (frame <= view) (view-frame)/2
            else ((view-frame)/2f + pan).roundToInt().coerceIn(view-frame, 0)
        return Bounds(width, height, origin(width, w, panX), origin(height, h, panY))
    }
    fun transform(w: Int, h: Int, aspect: Float, x: Float, y: Float, dx: Float, dy: Float, scale: Float): Viewport {
        val z = (zoom * scale).coerceIn(1f, 4f)
        val before = bounds(w,h,aspect)
        val after = Viewport(z).bounds(w,h,aspect)
        fun axis(center: Float, delta: Float, origin: Int, old: Int, size: Int, view: Int): Float {
            val range = max(0f, (size-view)/2f)
            return (center + delta - (center-origin)*size/old + range).coerceIn(-range,range)
        }
        return Viewport(z, axis(x,dx,before.left,before.width,after.width,w), axis(y,dy,before.top,before.height,after.height,h))
    }
}
internal data class Bounds(val width: Int, val height: Int, val left: Int, val top: Int)
