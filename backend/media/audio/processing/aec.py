# Copyright (c) 2026 Elink contributors
"""回声消除（NLMS 自适应滤波）.

原理：把「扬声器参考信号」当作输入，把「麦克风信号」当作期望信号，用 NLMS
估计房间的冲激响应，再从麦克风信号里减掉它的预测值，剩下的就是近端语音。

约束与取舍：

- 逐样本处理，无块延迟，适合实时链路；
- ``filter_length`` 决定可消除的回声时延（16kHz 下 256 taps ≈ 16ms），
  房间混响较长时需要加大，代价是算力；
- 只在单声道参考下工作最好；立体声会按声道各自独立自适应。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.media.audio.filter.pcm import frame_samples, little_endian

if TYPE_CHECKING:
    from backend.media.frame import Frame


class EchoCanceller:
    """按声道独立更新扬声器参考信号的回声模型."""

    name = "aec"

    def __init__(
        self,
        filter_length: int = 256,
        step_size: float = 0.3,
        channels: int = 1,
    ) -> None:
        """配置滤波器抽头数、步长和参与自适应的声道数.

        Raises:
            ValueError: 滤波器长度不是正数。

        """
        if filter_length <= 0:
            message = "filter_length 必须大于 0"
            raise ValueError(message)
        self.filter_length = filter_length
        self.step_size = step_size
        self.channels = max(1, channels)
        self.reset()

    def process(self, near_end: Frame, far_end: Frame | None = None) -> Frame:
        """用远端播放参考消除麦克风信号中的回声.

        Returns:
            保留未参与自适应的声道；没有参考信号时返回原帧。

        """
        if far_end is None:
            return near_end

        near = frame_samples(near_end, "EchoCanceller")
        far = frame_samples(far_end, "EchoCanceller")
        near_channels = near_end.channels or 1
        far_channels = far_end.channels or 1
        channels = min(self.channels, near_channels, far_channels)
        frames = min(len(near), len(far)) // max(1, near_channels)
        if frames == 0:
            return near_end

        # 在独立的近端副本上修改参与自适应的声道，保留原交错顺序。
        del near[frames * near_channels :]

        for channel in range(channels):
            weights = self._weights[channel]
            history = self._history[channel]

            for index in range(frames):
                reference = far[index * far_channels + channel]
                history.insert(0, reference)
                history.pop()

                predicted = energy = 0.0
                for tap in range(self.filter_length):
                    sample = history[tap]
                    predicted += weights[tap] * sample
                    energy += sample * sample

                position = index * near_channels + channel
                error = near[position] - predicted
                # NLMS：按参考能量归一化步长。
                adjustment = self.step_size / (energy + 1e-6) * error
                for tap in range(self.filter_length):
                    weights[tap] += adjustment * history[tap]

                near[position] = max(-32768, min(32767, int(error)))

        return near_end.with_data(little_endian(near))

    def reset(self) -> None:
        """清除各声道的权重和参考历史."""
        self._weights = [[0.0] * self.filter_length for _ in range(self.channels)]
        self._history = [[0.0] * self.filter_length for _ in range(self.channels)]

    def close(self) -> None:
        """丢弃当前回声模型."""
        self.reset()
