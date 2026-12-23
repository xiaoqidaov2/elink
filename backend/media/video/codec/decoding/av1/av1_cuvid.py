# Copyright (c) 2026 Elink contributors
"""NVIDIA NVDEC 硬件解码（AV1，``-c:v av1_cuvid``）.

RTX 30 系及以上支持 AV1 解码（编码要 40 系）。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class Av1CuvidDecoder(FfmpegDecoderBase):
    """通过 CUVID 调用 NVDEC，将 AV1 OBU 解码到系统内存."""

    name = "av1_cuvid"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "obu"
