# Copyright (c) 2026 Elink contributors
"""Android MediaCodec 硬件编码（HEVC，``-c:v hevc_mediacodec``）.

部分设备只具备 HEVC 解码能力，FFmpeg 列出该编码器并不保证能打开硬件。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class HevcMediaCodecEncoder(FfmpegEncoderBase):
    """通过 MediaCodec 的恒定码率模式输出 HEVC 基本流."""

    name = "hevc_mediacodec"
    codec = CodecId.H265.value
    hardware = True

    ffmpeg_encoder = name
    preset_supported = False
    private_params = (("-bitrate_mode", "cbr"),)
