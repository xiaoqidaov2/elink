# Copyright (c) 2026 Elink contributors
"""Intel Quick Sync 硬件编码（HEVC，``-c:v hevc_qsv``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class HevcQsvEncoder(FfmpegEncoderBase):
    """用 Quick Sync 编码 HEVC，关闭前瞻以减少输入帧等待."""

    name = "hevc_qsv"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = True
    private_params = (("-look_ahead", "0"),)
