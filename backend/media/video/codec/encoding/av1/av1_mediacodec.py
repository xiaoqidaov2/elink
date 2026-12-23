# Copyright (c) 2026 Elink contributors
"""Android MediaCodec AV1 硬件编码（``-c:v av1_mediacodec``）.

设备支持 AV1 解码并不意味着具备硬件编码能力。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class Av1MediaCodecEncoder(FfmpegEncoderBase):
    """使用 MediaCodec 的 CBR 模式编码 AV1，不传通用预设."""

    name = "av1_mediacodec"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (("-bitrate_mode", "cbr"),)
