# Copyright (c) 2026 Elink contributors
"""逐帧线性插值重采样.

线性插值不是高保真重采样（无抗混叠滤波），但延迟为 0、实现可预测，适合实时
语音/桌面音频。高保真场景应改用 ffmpeg 的 ``aresample``（本类保留为轻量路径）。

每帧独立插值；不跨帧保留相位。
"""

from __future__ import annotations

import array
from typing import TYPE_CHECKING

from backend.media.audio.filter.pcm import frame_samples, little_endian

if TYPE_CHECKING:
    from backend.media.frame import Frame


class Resampler:
    """按目标采样率独立重采样每帧，扩展声道时重复末声道."""

    name = "resampler"

    def __init__(self, target_rate: int, channels: int | None = None) -> None:
        """指定输出采样率以及可选的声道数.

        Raises:
            ValueError: 采样率不是正数。

        """
        if target_rate <= 0:
            message = "目标采样率必须大于 0"
            raise ValueError(message)
        self.target_rate = target_rate
        self.channels = channels

    def process(self, frame: Frame) -> Frame:
        """对相邻采样点插值，末尾不足时使用最后一个采样点.

        Returns:
            按目标采样率和声道排列的帧；没有完整采样时返回原帧。

        """
        source_rate = frame.sample_rate or 48_000
        source_channels = frame.channels or 1
        channels = self.channels or source_channels
        if source_rate == self.target_rate and channels == frame.channels:
            return frame
        samples = frame_samples(frame, "Resampler")
        source_frames = len(samples) // max(1, source_channels)
        if source_frames == 0:
            return frame

        ratio = self.target_rate / source_rate
        out, out_frames = _interpolate(samples, source_channels, source_frames, channels, ratio)
        return frame.with_data(
            out,
            sample_rate=self.target_rate,
            channels=channels,
            samples=out_frames,
        )


def _interpolate(
    samples: array.array[int],
    source_channels: int,
    source_frames: int,
    channels: int,
    ratio: float,
) -> tuple[bytes, int]:
    count = max(1, int(source_frames * ratio))
    out = array.array("h", [0]) * (count * channels)
    last = (source_frames - 1) * source_channels
    for index in range(count):
        position = index / ratio
        left = int(position)
        position -= left
        left *= source_channels
        right = min(left + source_channels, last)
        target = index * channels
        for channel in range(channels):
            offset = min(channel, source_channels - 1)
            value = samples[left + offset]
            # 两个 s16 样本的线性插值仍在 s16 范围内。
            out[target + channel] = int(value + (samples[right + offset] - value) * position)
    return little_endian(out), count
