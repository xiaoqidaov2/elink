# Copyright (c) 2026 Elink contributors
"""AMD AMF 硬件解码（AV1，``-c:v av1_amf``）.

AMF 的 AV1 解码需要 RDNA 2 及以上的 VCN 单元。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class Av1AmfDecoder(FfmpegDecoderBase):
    """指定 AMF 解码 AV1 OBU，按协商尺寸读取 BGRA 帧."""

    name = "av1_amf"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "obu"
