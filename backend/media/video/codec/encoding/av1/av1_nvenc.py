# Copyright (c) 2026 Elink contributors
"""NVIDIA AV1 硬件编码（``-c:v av1_nvenc``）.

需要 RTX 40 系及以上（Ada 架构）才具备 AV1 编码单元；更早的卡只有 AV1 解码，
由 ``codec/probe.py`` 的探测结果决定是否回退到 H.264。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class Av1NvencEncoder(FfmpegEncoderBase):
    """用 NVENC 的 P1 预设编码 AV1，禁用码率控制前瞻."""

    name = "av1_nvenc"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (
        ("-preset", "p1"),
        ("-tune", "ull"),
        ("-rc", "cbr"),
        ("-rc-lookahead", "0"),
        ("-zerolatency", "1"),
    )
