# Copyright (c) 2026 Elink contributors
"""Intel Quick Sync 硬件解码（AV1，``-c:v av1_qsv``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class Av1QsvDecoder(FfmpegDecoderBase):
    """让 Quick Sync 按 OBU 格式读取 AV1 码流，输出固定尺寸的 BGRA 帧."""

    name = "av1_qsv"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "obu"
