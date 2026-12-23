# Copyright (c) 2026 Elink contributors
"""NVIDIA NVENC 硬件编码（HEVC，``-c:v hevc_nvenc``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class HevcNvencEncoder(FfmpegEncoderBase):
    """使用 NVENC 的超低延迟调优编码 HEVC，关闭前瞻并启用恒定码率."""

    name = "hevc_nvenc"
    codec = CodecId.H265.value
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
