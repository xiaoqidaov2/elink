# Copyright (c) 2026 Elink contributors
"""libx265 软件编码（HEVC）.

输出为 HEVC 基本流（Annex-B），封装侧按 stream_type 0x24 写入 TS。
``aud=1`` 与 ``repeat-headers=1`` 的语义同 libx264。
"""

from __future__ import annotations

from backend.media.stream import CodecId
from backend.media.video.codec.base import FfmpegEncoderBase


class Libx265Encoder(FfmpegEncoderBase):
    """以零延迟模式编码 HEVC，写入访问单元分隔符并重复发送参数集."""

    name = "libx265"
    codec = CodecId.H265.value
    hardware = False

    ffmpeg_encoder = name
    preset_supported = True
    tune = "zerolatency"
    private_params = (("-x265-params", "aud=1:repeat-headers=1"),)
