# Copyright (c) 2026 Elink contributors
"""Linux VA-API 硬件编码（HEVC，``-c:v hevc_vaapi``）.

同 H.264 版本：只接受显存帧，CPU 帧需先 ``hwupload``。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class HevcVaapiEncoder(FfmpegEncoderBase):
    """先把 NV12 帧上传至显存，再由 VA-API 编码为 HEVC."""

    name = "hevc_vaapi"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (("-vf", "format=nv12,hwupload"),)
