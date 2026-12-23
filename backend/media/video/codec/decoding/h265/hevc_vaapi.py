# Copyright (c) 2026 Elink contributors
"""Linux VA-API 硬件解码（HEVC 原生解码器配合 ``-hwaccel vaapi``）.

显存帧需显式 ``hwdownload`` 才能进入 ``Frame``（内存域转换不隐式发生）。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class HevcVaapiDecoder(FfmpegDecoderBase):
    """以 VA-API 加速 HEVC 解码，在输出 BGRA 前显式下载硬件帧."""

    name = "hevc_vaapi"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_decoder = "hevc"
    input_format = "hevc"
    input_args = ("-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi")
    video_filters = ("hwdownload", "format=bgra")
