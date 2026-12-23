# Copyright (c) 2026 Elink contributors
"""Android MediaCodec 硬件解码（AV1，``-c:v av1_mediacodec``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class Av1MediaCodecDecoder(FfmpegDecoderBase):
    """由 FFmpeg 调用 MediaCodec 解码 AV1 OBU，输出 BGRA 而非 Surface."""

    name = "av1_mediacodec"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "obu"
