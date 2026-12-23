# Copyright (c) 2026 Elink contributors
"""共享交错 PCM 的缓冲区读取、字节序和限幅规则."""

from __future__ import annotations

import array
import sys
from typing import TYPE_CHECKING

from backend.media.frame import contiguous

if TYPE_CHECKING:
    from backend.media.frame import Frame

PcmData = bytes | bytearray | memoryview


def read_s16(data: PcmData) -> array.array[int]:
    """将小端 PCM 读入独立、可就地处理的本机整数数组.

    Returns:
        按原交错顺序排列的有符号 16 位采样值。

    """
    samples = array.array("h")
    samples.frombytes(contiguous(data))
    if sys.byteorder == "big":
        samples.byteswap()
    return samples


def frame_samples(frame: Frame, processor: str) -> array.array[int]:
    """读取以 s16 为默认格式的音频帧.

    Returns:
        按原声道顺序交错的采样值。

    Raises:
        ValueError: 帧声明了其他采样格式。

    """
    if (frame.sample_format or "s16") != "s16":
        message = f"{processor} 当前只支持 s16 采样格式"
        raise ValueError(message)
    return read_s16(frame.data)


def little_endian(samples: array.array[int]) -> bytes:
    """导出小端 PCM；大端机器会就地交换临时数组的字节序.

    Returns:
        保持整数位宽的 PCM 字节串。

    """
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def scale_s16(samples: array.array[int], gain: float) -> bytes:
    """就地施加线性增益，向零截断并限幅后导出小端 PCM.

    Returns:
        保留原采样顺序的 s16le 字节串。

    """
    for index, value in enumerate(samples):
        samples[index] = max(-32768, min(32767, int(value * gain)))
    return little_endian(samples)
