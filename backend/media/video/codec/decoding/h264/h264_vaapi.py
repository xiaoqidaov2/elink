# Copyright (c) 2026 Elink contributors
"""Linux VA-API 硬件解码（原生解码器配合 ``-hwaccel vaapi``）.

VA-API 解出的帧在显存里，必须显式 ``hwdownload`` 到 CPU 才能装进 ``Frame``。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class H264VaapiDecoder(FfmpegDecoderBase):
    """用 VA-API 加速原生 H.264 解码，显式下载显存帧供 CPU 使用."""

    name = "h264_vaapi"
    codec = CodecId.H264.value
    hardware = True

    ffmpeg_decoder = "h264"
    input_format = "h264"
    input_args = ("-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi")
    video_filters = ("hwdownload", "format=bgra")
