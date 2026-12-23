# Copyright (c) 2026 Elink contributors
"""Android MediaCodec 硬件编码（``-c:v h264_mediacodec``）.

部分 Adreno 设备上 H.264 的 color-format 配置可能失败，编码器可用性需实际探测。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class H264MediaCodecEncoder(FfmpegEncoderBase):
    """通过 MediaCodec 以恒定码率编码 H.264，不使用 x264 的预设."""

    name = "h264_mediacodec"
    codec = CodecId.H264.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (("-bitrate_mode", "cbr"),)
