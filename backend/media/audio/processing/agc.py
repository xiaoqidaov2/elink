# Copyright (c) 2026 Elink contributors
"""自动增益控制（AGC）.

思路：以块为单位算 RMS，与目标电平比较得到「想要的增益」，再用攻击/释放两条
不同的时间常数平滑，避免忽大忽小。最终增益夹在 ``[min_gain, max_gain]`` 之间，
放大时会带上「防止削顶」的限幅，不会出现爆音。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from backend.media.audio.filter.pcm import frame_samples, scale_s16

if TYPE_CHECKING:
    from backend.media.frame import Frame


class AutomaticGainControl:
    """根据帧内均方根电平，以独立的攻击和释放时间平滑增益."""

    name = "agc"

    def __init__(
        self,
        target_dbfs: float = -18.0,
        attack_ms: float = 5.0,
        release_ms: float = 200.0,
        max_gain_db: float = 30.0,
        min_gain_db: float = -6.0,
    ) -> None:
        """配置目标电平、时间常数及增益范围."""
        self.target_dbfs = target_dbfs
        self.attack_ms = attack_ms
        self.release_ms = release_ms
        self.max_gain_db = max_gain_db
        self.min_gain_db = min_gain_db
        self._gain = 1.0

    def process(self, frame: Frame) -> Frame:
        """估计本帧电平，更新并施加增益.

        Returns:
            经过平滑增益和限幅的帧；空帧原样返回。

        """
        samples = frame_samples(frame, "AGC")
        if not samples:
            return frame

        rms = (sum(float(value) * value for value in samples) / len(samples)) ** 0.5
        rms_dbfs = 20 * math.log10(max(rms, 1e-6) / 32768.0)
        error_db = self.target_dbfs - rms_dbfs

        desired_db = max(self.min_gain_db, min(self.max_gain_db, error_db))
        desired = 10 ** (desired_db / 20.0)

        # 增益下降（信号变响）走攻击，增益上升走释放
        sample_rate = frame.sample_rate or 48_000
        block_ms = 1000.0 * len(samples) / (sample_rate * max(1, frame.channels))
        if desired < self._gain:
            smoothing = _alpha(self.attack_ms, block_ms)
        else:
            smoothing = _alpha(self.release_ms, block_ms)
        self._gain += (desired - self._gain) * smoothing

        return frame.with_data(scale_s16(samples, self._gain))

    @property
    def gain(self) -> float:
        """当前实际施加的线性增益."""
        return self._gain

    def close(self) -> None:
        """将增益恢复为一倍."""
        self._gain = 1.0


def _alpha(time_ms: float, block_ms: float) -> float:
    """按块时长占时间常数的比例计算一阶平滑系数.

    Returns:
        本帧向目标增益靠近的比例，最多为一。

    """
    if time_ms <= 0:
        return 1.0
    return min(1.0, block_ms / time_ms)
