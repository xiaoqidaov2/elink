# Copyright (c) 2026 Elink contributors
"""AMD AMF 硬件解码（HEVC，``-c:v hevc_amf``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class HevcAmfDecoder(FfmpegDecoderBase):
    """以 HEVC 基本流为输入，指定 AMF 接口解码为 BGRA 帧."""

    name = "hevc_amf"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "hevc"
