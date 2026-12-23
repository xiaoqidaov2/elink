# Copyright (c) 2026 Elink contributors
"""Android MediaCodec 硬件解码（``-c:v h264_mediacodec``）."""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegDecoderBase


class H264MediaCodecDecoder(FfmpegDecoderBase):
    """通过 FFmpeg 读取 MediaCodec 解出的 H.264 帧，不向下游传递 Surface."""

    name = "h264_mediacodec"
    codec = CodecId.H264.value
    hardware = True

    ffmpeg_decoder = name
    input_format = "h264"
