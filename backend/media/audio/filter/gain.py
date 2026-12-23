# Copyright (c) 2026 Elink contributors
"""固定增益滤镜（dB）.

与 ``volume.py`` 的分工：``gain`` 是链路里的固定校准（例如统一不同采集设备的
电平），一次设定不再变化；``volume`` 是用户可随时调的可变音量。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from backend.media.audio.filter.pcm import frame_samples, scale_s16

if TYPE_CHECKING:
    from backend.media.frame import Frame


def db_to_linear(db: float) -> float:
    """将分贝转换为线性振幅系数.

    Returns:
        用于乘以 PCM 采样值的振幅比。

    """
    return math.pow(10.0, db / 20.0)


class GainFilter:
    """按分贝放大或衰减 s16 PCM."""

    name = "gain"

    def __init__(self, gain_db: float = 0.0) -> None:
        """预先计算增益，避免逐帧求幂."""
        self.set_gain_db(gain_db)

    def set_gain_db(self, gain_db: float) -> None:
        """更新校准电平及其线性系数."""
        self.gain_db = gain_db
        self._factor = db_to_linear(gain_db)

    def process(self, frame: Frame) -> Frame:
        """对整帧应用同一增益并限幅.

        Returns:
            保持输入声道布局的 s16 帧。

        """
        samples = frame_samples(frame, "GainFilter")
        return frame.with_data(scale_s16(samples, self._factor))

    def close(self) -> None:
        """无跨帧缓冲，无需释放资源."""
