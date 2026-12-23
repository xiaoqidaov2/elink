# Copyright (c) 2026 Elink contributors
"""支持线性斜坡平滑的音量滤镜.

直接跳变音量会产生爆音，所以音量变化在 ``ramp_ms`` 时间内线性过渡：
每个样本的增益都不同，按帧内位置插值。
"""

from __future__ import annotations

import array
from typing import TYPE_CHECKING

from backend.media.audio.filter.pcm import frame_samples, little_endian, scale_s16

if TYPE_CHECKING:
    from backend.media.frame import Frame

_VOLUME_EPSILON = 1e-4


class VolumeFilter:
    """用户可调音量，默认 1.0 表示不改变信号."""

    name = "volume"

    def __init__(self, volume: float = 1.0, ramp_ms: float = 20.0) -> None:
        """设置初始电平和音量变化的过渡时长."""
        self.set_volume(volume)
        self._applied = self._volume
        self.ramp_ms = ramp_ms

    @property
    def volume(self) -> float:
        """返回目标音量而非斜坡中的瞬时值."""
        return self._volume

    def set_volume(self, volume: float) -> None:
        """将目标音量限制在零到一之间."""
        self._volume = max(0.0, min(1.0, volume))

    def process(self, frame: Frame) -> Frame:
        """让同一采样时刻的所有声道使用相同的增益.

        Returns:
            按斜坡或固定电平调整后的音频帧。

        """
        samples = frame_samples(frame, "VolumeFilter")
        channels = max(1, frame.channels)
        frames_count = len(samples) // channels
        target = self._volume

        if abs(target - self._applied) < _VOLUME_EPSILON or frames_count == 0:
            self._applied = target
            if abs(target - 1.0) < _VOLUME_EPSILON:
                return frame
            return frame.with_data(scale_s16(samples, target))

        sample_rate = frame.sample_rate or 48_000
        ramp_len = min(frames_count, max(1, int(sample_rate * self.ramp_ms / 1000.0)))
        step = (target - self._applied) / ramp_len
        scaled = array.array("h", [0]) * len(samples)
        for index in range(frames_count):
            gain = self._applied if index >= ramp_len else self._applied + step * (index + 1)
            base = index * channels
            for channel in range(channels):
                value = samples[base + channel]
                scaled[base + channel] = max(-32768, min(32767, int(value * gain)))
        self._applied = target
        return frame.with_data(little_endian(scaled))

    def close(self) -> None:
        """无跨帧缓冲，无需释放资源."""
