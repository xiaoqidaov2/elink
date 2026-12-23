# Copyright (c) 2026 Elink contributors
"""在 s16、s32 和 f32 格式间转换交错 PCM."""

from __future__ import annotations

import array
import sys
from typing import TYPE_CHECKING

from backend.media.audio.filter.pcm import little_endian, read_s16
from backend.media.frame import contiguous

if TYPE_CHECKING:
    from backend.media.audio.filter.pcm import PcmData
    from backend.media.frame import Frame

#: 归一化系数
_INT16_MAX = 32767.0
_INT32_MAX = 2147483647.0


def _read_s32(data: PcmData) -> array.array[int]:
    samples = array.array("i")
    samples.frombytes(contiguous(data))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def _read_f32(data: PcmData) -> array.array[float]:
    samples = array.array("f")
    samples.frombytes(contiguous(data))
    return samples


def _s16_to_f32(data: PcmData) -> bytes:
    return array.array("f", (value / _INT16_MAX for value in read_s16(data))).tobytes()


def _f32_to_s16(data: PcmData) -> bytes:
    out = array.array("h", (max(-32768, min(32767, int(v * _INT16_MAX))) for v in _read_f32(data)))
    return little_endian(out)


def _s16_to_s32(data: PcmData) -> bytes:
    return little_endian(array.array("i", (value << 16 for value in read_s16(data))))


def _s32_to_s16(data: PcmData) -> bytes:
    return little_endian(array.array("h", (value >> 16 for value in _read_s32(data))))


def _f32_to_s32(data: PcmData) -> bytes:
    out = array.array(
        "i",
        (max(-2147483648, min(2147483647, int(value * _INT32_MAX))) for value in _read_f32(data)),
    )
    return out.tobytes()


def _s32_to_f32(data: PcmData) -> bytes:
    return array.array("f", (value / _INT32_MAX for value in _read_s32(data))).tobytes()


_CONVERTERS = {
    ("s16", "f32"): _s16_to_f32,
    ("f32", "s16"): _f32_to_s16,
    ("s16", "s32"): _s16_to_s32,
    ("s32", "s16"): _s32_to_s16,
    ("f32", "s32"): _f32_to_s32,
    ("s32", "f32"): _s32_to_f32,
}

#: 每种格式一个样本的字节数
BYTES_PER_SAMPLE = {"s16": 2, "s32": 4, "f32": 4}


class SampleFormatConverter:
    """转换 PCM 样本表示，保留原采样率、声道数和样本数."""

    name = "sample_format"

    def __init__(self, target: str = "s16") -> None:
        """指定目标样本表示.

        Raises:
            ValueError: 不支持目标格式。

        """
        if target not in BYTES_PER_SAMPLE:
            message = f"不支持的采样格式: {target}"
            raise ValueError(message)
        self.target = target

    def process(self, frame: Frame) -> Frame:
        """用源格式和目标格式选择直接转换路径.

        Returns:
            格式相同时返回原帧，否则替换采样数据和格式。

        Raises:
            ValueError: 不支持该格式组合。

        """
        source = frame.sample_format or "s16"
        if source == self.target:
            return frame

        converter = _CONVERTERS.get((source, self.target))
        if converter is None:
            message = f"不支持的转换: {source} -> {self.target}"
            raise ValueError(message)

        data = converter(frame.data)
        return frame.with_data(data, sample_format=self.target)

    def close(self) -> None:
        """无跨帧缓冲，无需释放资源."""
