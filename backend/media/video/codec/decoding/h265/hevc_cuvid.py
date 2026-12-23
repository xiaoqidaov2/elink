# Copyright (c) 2026 Elink contributors
"""NVIDIA NVDEC 硬件解码（HEVC，``-c:v hevc_cuvid``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class HevcCuvidDecoder(FfmpegDecoderBase):
    """将 Annex-B 格式的 HEVC 包交给 NVDEC，通过 CUVID 取回 CPU 帧."""

    name = "hevc_cuvid"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "hevc"
