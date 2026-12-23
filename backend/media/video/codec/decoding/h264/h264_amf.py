# Copyright (c) 2026 Elink contributors
"""AMD AMF 硬件解码（``-c:v h264_amf``）.

AMF 编码解码同接口名；解码侧依赖 Windows 的 AMF 运行时。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class H264AmfDecoder(FfmpegDecoderBase):
    """将 Annex-B 包交给 AMF 的 H.264 解码接口，输出 BGRA 帧."""

    name = "h264_amf"
    codec = CodecId.H264.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "h264"
