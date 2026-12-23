# Copyright (c) 2026 Elink contributors
"""Opus 编码（``-c:a libopus``）.

ffmpeg 的 opus 封装是 Ogg，所以包的边界是 Ogg 页。一页里可能有多条 Opus 包，
按 lacing 表（255 表示续包，<255 表示包尾）可以数出条数，再乘以每包 960 采样。
"""

from __future__ import annotations

from backend.media.audio.codec.base import FfmpegAudioEncoderBase
from backend.media.stream import CodecId

OGG_CAPTURE = b"OggS"
OPUS_SAMPLES_PER_PACKET = 960
_OGG_HEADER_SIZE = 27
_CONTINUATION = 255


def split_ogg_pages(buffer: bytearray) -> list[tuple[bytes, int]]:
    """切出完整 Ogg 页，以每页结束的 Opus 包数推算采样数.

    Returns:
        按码流顺序排列的页数据及其每声道采样数。

    """
    pages: list[tuple[bytes, int]] = []

    while len(buffer) >= _OGG_HEADER_SIZE:
        if not buffer.startswith(OGG_CAPTURE):
            index = buffer.find(OGG_CAPTURE)
            if index < 0:
                buffer.clear()
                break
            del buffer[:index]
            continue

        segments = buffer[_OGG_HEADER_SIZE - 1]
        header_end = _OGG_HEADER_SIZE + segments
        if len(buffer) < header_end:
            break
        with memoryview(buffer)[_OGG_HEADER_SIZE:header_end] as lacing:
            page_size = header_end + sum(lacing)
            if len(buffer) < page_size:
                break
            packets = max(1, sum(value < _CONTINUATION for value in lacing))
        pages.append((bytes(memoryview(buffer)[:page_size]), OPUS_SAMPLES_PER_PACKET * packets))
        del buffer[:page_size]

    return pages


class LibOpusEncoder(FfmpegAudioEncoderBase):
    """以 Ogg 页为输出包边界的 libopus 编码器."""

    name = "libopus"
    codec = CodecId.OPUS.value

    ffmpeg_encoder = "libopus"
    output_format = "ogg"

    split_packets = staticmethod(split_ogg_pages)
