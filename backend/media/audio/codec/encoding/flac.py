# Copyright (c) 2026 Elink contributors
"""FLAC 编码（``-c:a flac -f flac``）.

FLAC 帧没有长度字段，靠帧头的同步字（``0xFFF8`` 或 ``0xFFF9``）划定边界，
但块大小写在帧头里，因此 PTS 仍然可以精确推算。
"""

from __future__ import annotations

from backend.errors.codec import EncodeError
from backend.media.audio.codec.base import FfmpegAudioEncoderBase
from backend.media.stream import CodecId

_FLAC_SYNC_MASK = 0xFFFE
_FLAC_SYNC = 0xFFF8
_NUMBER_OFFSET = 4
_MIN_FRAME_SIZE = 9  # Fixed fields, frame number, CRC-8, subframe and CRC-16.


def _is_frame_sync(buffer: bytearray, index: int) -> bool:
    if index + 2 > len(buffer):
        return False
    word = (buffer[index] << 8) | buffer[index + 1]
    return (word & _FLAC_SYNC_MASK) == _FLAC_SYNC


def _find_sync(buffer: bytearray, start: int) -> int:
    index = buffer.find(b"\xff", start)
    while index >= 0:
        if _is_frame_sync(buffer, index):
            return index
        index = buffer.find(b"\xff", index + 1)
    return -1


def _block_size(buffer: bytearray) -> int:
    if len(buffer) < _MIN_FRAME_SIZE or not _is_frame_sync(buffer, 0):
        message = "FLAC 编码输出不完整"
        raise EncodeError(message)
    code = buffer[2] >> 4
    match code:
        case 1:
            return 192
        case 2 | 3 | 4 | 5:
            return 576 << (code - 2)
        case 0:
            message = "FLAC 帧头的块大小无效"
            raise EncodeError(message)
        case 6 | 7:
            return _explicit_size(buffer, code - 5)
        case _:
            return 256 << (code - 8)


def _explicit_size(buffer: bytearray, size_bytes: int) -> int:
    # Codes 6 and 7 store the block length minus one AFTER the UTF-8 frame/sample number.
    prefix = buffer[_NUMBER_OFFSET]
    number_bytes = max(1, 8 - (prefix ^ 0xFF).bit_length())
    start = _NUMBER_OFFSET + number_bytes
    end = start + size_bytes
    if end + 4 > len(buffer):
        message = "FLAC 帧头的块大小不完整"
        raise EncodeError(message)
    return int.from_bytes(buffer[start:end], "big") + 1


def split_flac_frames(buffer: bytearray) -> list[tuple[bytes, int]]:
    """按相邻同步字切出完整帧，将尾帧留在缓冲区.

    Returns:
        按码流顺序排列的帧数据及其每声道采样数。

    """
    frames: list[tuple[bytes, int]] = []

    while True:
        start = _find_sync(buffer, 0)
        if start < 0:
            break
        if start:
            del buffer[:start]

        next_start = _find_sync(buffer, 2)
        if next_start < 0:
            break  # 末帧可能还没收全

        samples = _block_size(buffer)
        frames.append((bytes(memoryview(buffer)[:next_start]), samples))
        del buffer[:next_start]

    return frames


class FlacEncoder(FfmpegAudioEncoderBase):
    """按 FLAC 帧头确定每包采样数."""

    name = "flac"
    codec = CodecId.FLAC.value

    ffmpeg_encoder = "flac"
    output_format = "flac"

    split_packets = staticmethod(split_flac_frames)

    def _flush_tail(self, buffer: bytearray) -> None:
        # Only FLAC uses the next frame's sync word or EOF to delimit a complete frame.
        self._queue_packet(bytes(buffer), _block_size(buffer))
