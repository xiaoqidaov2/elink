# Copyright (c) 2026 Elink contributors
"""Intel Quick Sync 硬件解码（``-c:v h264_qsv``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class H264QsvDecoder(FfmpegDecoderBase):
    """让 Quick Sync 解码 H.264 基本流，按输入包顺序为 BGRA 帧关联时间戳."""

    name = "h264_qsv"
    codec = CodecId.H264.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "h264"
