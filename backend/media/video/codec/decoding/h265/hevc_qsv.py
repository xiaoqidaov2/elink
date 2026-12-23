# Copyright (c) 2026 Elink contributors
"""Intel Quick Sync 硬件解码（HEVC，``-c:v hevc_qsv``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class HevcQsvDecoder(FfmpegDecoderBase):
    """通过 Quick Sync 解码 HEVC，按指定宽高切分 BGRA 输出."""

    name = "hevc_qsv"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "hevc"
