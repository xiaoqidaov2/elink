# Copyright (c) 2026 Elink contributors
"""AMD AV1 硬件编码（``-c:v av1_amf``）.

需要 RDNA 3 及以上（RX 7000 系 / 7040 系核显）。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegAmfEncoder


class Av1AmfEncoder(FfmpegAmfEncoder):
    """在选定的 D3D11 适配器上以恒定码率编码 AV1，关闭预分析."""

    name = "av1_amf"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (
        ("-usage", "ultralowlatency"),
        ("-quality", "speed"),
        ("-rc", "cbr"),
        ("-preanalysis", "0"),
    )
