# Copyright (c) 2026 Elink contributors
"""Android MediaCodec 硬件解码（HEVC，``-c:v hevc_mediacodec``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class HevcMediaCodecDecoder(FfmpegDecoderBase):
    """按 HEVC 基本流打开 MediaCodec，输出系统内存中的 BGRA 帧."""

    name = "hevc_mediacodec"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "hevc"
