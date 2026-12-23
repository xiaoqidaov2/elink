# Copyright (c) 2026 Elink contributors
"""将多路等长 PCM 帧叠加为一路.

用于「系统声音 + 麦克风」这类多源场景。叠加后按声道做饱和截断，不做自动增益，
否则会掩盖真实的电平问题；需要压限请在采集侧先做 AGC。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.errors.base import ElinkError, ErrorCode
from backend.media.audio.filter.pcm import little_endian, read_s16

if TYPE_CHECKING:
    from backend.media.frame import Frame


class MixerError(ElinkError):
    """输入路数、采样参数或帧长度不满足混音要求."""

    code = ErrorCode.INVALID_ARGUMENT


class AudioMixer:
    """同格式帧逐样本叠加，仅在求和后限幅."""

    name = "mixer"

    def __init__(self, max_inputs: int = 4) -> None:
        """限制同时参与混音的输入路数."""
        self.max_inputs = max_inputs

    def mix(self, frames: list[Frame]) -> Frame:
        """按原声道顺序累加样本，不进行隐式格式转换.

        Returns:
            沿用首帧时间戳和采样参数的混音帧。

        Raises:
            MixerError: 输入路数无效，或帧参数、长度不一致。

        """
        if not frames:
            message = "混音需要至少一路输入"
            raise MixerError(message)
        if len(frames) > self.max_inputs:
            message = f"输入路数超过上限 {self.max_inputs}"
            raise MixerError(message, detail=str(len(frames)))

        inputs = iter(frames)
        base = next(inputs)
        size = _byte_length(base)
        for frame in inputs:
            _check_format(base, frame)
            length = _byte_length(frame)
            if length != size:
                message = "混音输入长度不一致"
                raise MixerError(message, detail=f"{size} != {length}")

        mixed = read_s16(base.data)
        if len(frames) > 1:
            others = [read_s16(frames[i].data) for i in range(1, len(frames))]
            for index, value in enumerate(mixed):
                total = value
                for samples in others:
                    total += samples[index]
                mixed[index] = max(-32768, min(32767, total))
        return base.with_data(little_endian(mixed))

    @staticmethod
    def process(frame: Frame) -> Frame:
        """单路输入时返回原帧，便于放进滤镜链.

        Returns:
            未修改的输入帧。

        """
        return frame

    def close(self) -> None:
        """无跨帧缓冲，无需释放资源."""


def _byte_length(frame: Frame) -> int:
    data = frame.data
    return data.nbytes if isinstance(data, memoryview) else len(data)


def _check_format(base: Frame, frame: Frame) -> None:
    if (
        frame.sample_rate != base.sample_rate
        or frame.channels != base.channels
        or (frame.sample_format or "s16") != (base.sample_format or "s16")
    ):
        message = "混音输入参数不一致"
        raise MixerError(
            message,
            detail=(
                f"{base.sample_rate}Hz/{base.channels}ch/"
                f"{base.sample_format} vs "
                f"{frame.sample_rate}Hz/{frame.channels}ch/{frame.sample_format}"
            ),
        )
