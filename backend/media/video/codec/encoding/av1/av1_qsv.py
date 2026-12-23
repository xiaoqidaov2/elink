# Copyright (c) 2026 Elink contributors
"""Intel AV1 硬件编码（``-c:v av1_qsv``）.

需要 Arc 独显或 Meteor Lake 及以上的核显。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class Av1QsvEncoder(FfmpegEncoderBase):
    """让 Quick Sync 以 veryfast 预设编码 AV1，不缓存前瞻帧."""

    name = "av1_qsv"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = True
    private_params = (("-look_ahead", "0"),)
