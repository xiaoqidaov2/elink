# Copyright (c) 2026 Elink contributors
"""Linux VA-API 硬件解码（AV1 原生解码器配合 ``-hwaccel vaapi``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class Av1VaapiDecoder(FfmpegDecoderBase):
    """以原生 AV1 解码器驱动 VA-API，显式下载硬件帧并转换为 BGRA."""

    name = "av1_vaapi"
    codec = CodecId.AV1.value
    hardware = True

    ffmpeg_decoder = "av1"
    input_format = "obu"
    input_args = ("-hwaccel", "vaapi", "-hwaccel_output_format", "vaapi")
    video_filters = ("hwdownload", "format=bgra")
