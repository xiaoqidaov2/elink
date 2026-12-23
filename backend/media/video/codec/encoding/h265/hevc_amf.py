# Copyright (c) 2026 Elink contributors
"""AMD AMF 硬件编码（HEVC，``-c:v hevc_amf``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegAmfEncoder


class HevcAmfEncoder(FfmpegAmfEncoder):
    """以 AMF 的超低延迟模式编码 HEVC，使用恒定码率并关闭预分析."""

    name = "hevc_amf"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (
        ("-usage", "ultralowlatency"),
        ("-quality", "speed"),
        ("-rc", "cbr"),
        ("-preanalysis", "0"),
    )
