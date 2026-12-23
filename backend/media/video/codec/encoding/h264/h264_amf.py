# Copyright (c) 2026 Elink contributors
"""AMD AMF 硬件编码（``-c:v h264_amf``）.

AMF 的编解码同名接口，参数名与 x264 不同：质量用 ``-quality``、
低延迟用 ``-usage ultralowlatency``。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegAmfEncoder


class H264AmfEncoder(FfmpegAmfEncoder):
    """使用 AMF 的超低延迟模式编码 H.264，优先保证速度并关闭预分析."""

    name = "h264_amf"
    codec = CodecId.H264.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (
        ("-usage", "ultralowlatency"),
        ("-quality", "speed"),
        ("-rc", "cbr"),
        ("-preanalysis", "0"),
    )
