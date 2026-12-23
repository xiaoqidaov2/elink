# Copyright (c) 2026 Elink contributors
"""AAC 编码（``-c:a aac -f adts``）.

ADTS 每帧自带长度字段，因此可以精确切包：从头里读出 ``frame_length`` 与
``number_of_raw_data_blocks``，一帧就是 ``1024 * blocks`` 个采样。
"""

from __future__ import annotations

from backend.media.audio.codec.base import FfmpegAudioEncoderBase
from backend.media.stream import CodecId

_ADTS_HEADER_SIZE = 7
_SYNC_PREFIX = 0xFF
_SYNC_MASK = 0xF0


def split_adts_frames(buffer: bytearray) -> list[tuple[bytes, int]]:
    """消费完整 ADTS 帧，按每帧的原始数据块数计算采样数.

    Returns:
        按码流顺序排列的帧数据及其每声道采样数。

    """
    frames: list[tuple[bytes, int]] = []

    while len(buffer) >= _ADTS_HEADER_SIZE:
        if buffer[0] != _SYNC_PREFIX or (buffer[1] & _SYNC_MASK) != _SYNC_MASK:
            # 失步：跳到下一个同步字，丢弃前导垃圾字节
            index = buffer.find(b"\xff")
            while 0 <= index < len(buffer) - 1 and (buffer[index + 1] & _SYNC_MASK) != _SYNC_MASK:
                index = buffer.find(b"\xff", index + 1)
            if index < 0:
                buffer.clear()
                return frames
            del buffer[:index]
            continue

        frame_length = ((buffer[3] & 0x03) << 11) | (buffer[4] << 3) | (buffer[5] >> 5)
        if frame_length < _ADTS_HEADER_SIZE:
            del buffer[:1]
            continue
        if len(buffer) < frame_length:
            break

        blocks = (buffer[6] & 0x03) + 1
        frames.append((bytes(memoryview(buffer)[:frame_length]), 1024 * blocks))
        del buffer[:frame_length]

    return frames


class AacEncoder(FfmpegAudioEncoderBase):
    """封装为带有独立长度字段的 ADTS 帧."""

    name = "aac"
    codec = CodecId.AAC.value

    ffmpeg_encoder = "aac"
    output_format = "adts"

    split_packets = staticmethod(split_adts_frames)
