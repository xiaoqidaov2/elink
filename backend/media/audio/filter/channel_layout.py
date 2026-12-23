# Copyright (c) 2026 Elink contributors
"""在单声道、立体声和 5.1 交错 PCM 之间转换声道布局."""

from __future__ import annotations

import array
import enum
from typing import TYPE_CHECKING

from backend.media.audio.filter.pcm import little_endian, read_s16

if TYPE_CHECKING:
    from backend.media.audio.filter.pcm import PcmData
    from backend.media.frame import Frame


class ChannelLayout(enum.StrEnum):
    """支持的声道排列."""

    __str__ = enum.Enum.__str__

    MONO = "mono"
    STEREO = "stereo"
    SURROUND_5_1 = "5.1"

    def __format__(self, format_spec: str) -> str:
        """沿用枚举名称的格式化规则.

        Returns:
            应用宽度和对齐等格式后的完整枚举名称。

        """
        return format(str(self), format_spec)

    @property
    def channels(self) -> int:
        """每个采样时刻的声道数."""
        return _CHANNELS[self]

    @classmethod
    def from_channels(cls, channels: int) -> ChannelLayout:
        """按声道数选择布局；未知布局沿用立体声默认值.

        Returns:
            对应的交错 PCM 声道布局。

        """
        return _LAYOUTS.get(channels, cls.STEREO)


_CHANNELS = {ChannelLayout.MONO: 1, ChannelLayout.STEREO: 2, ChannelLayout.SURROUND_5_1: 6}
_LAYOUTS = {count: layout for layout, count in _CHANNELS.items()}


def upmix_mono_to_stereo(data: PcmData) -> bytes:
    """复制单声道采样，生成左右交错的立体声.

    Returns:
        每个输入采样重复两次的 s16le 数据。

    """
    mono = read_s16(data)
    stereo = array.array("h", [0]) * (len(mono) * 2)
    stereo[0::2] = mono
    stereo[1::2] = mono
    return little_endian(stereo)


def downmix_stereo_to_mono(data: PcmData) -> bytes:
    """取左右声道的整数平均值，向下取整.

    Returns:
        每对输入采样对应一个单声道样本的 s16le 数据。

    """
    samples = read_s16(data)
    count = len(samples) // 2
    for index in range(count):
        samples[index] = (samples[2 * index] + samples[2 * index + 1]) // 2
    del samples[count:]
    return little_endian(samples)


class ChannelLayoutConverter:
    """转换单声道与立体声，或将 5.1 声道下混为立体声."""

    name = "channel_layout"

    def __init__(self, target: ChannelLayout) -> None:
        """指定目标声道排列."""
        self.target = target

    def process(self, frame: Frame) -> Frame:
        """转换声道并更新每声道采样数.

        Returns:
            声道布局相同时返回原帧，否则返回转换后的帧。

        Raises:
            ValueError: 不支持源布局到目标布局的转换。

        """
        source = ChannelLayout.from_channels(frame.channels)
        if source is self.target:
            return frame

        if source is ChannelLayout.MONO and self.target is ChannelLayout.STEREO:
            data = upmix_mono_to_stereo(frame.data)
        elif source is ChannelLayout.STEREO and self.target is ChannelLayout.MONO:
            data = downmix_stereo_to_mono(frame.data)
        elif source is ChannelLayout.SURROUND_5_1 and self.target is ChannelLayout.STEREO:
            data = _downmix_51_to_stereo(frame.data)
        else:
            message = f"暂不支持 {source.value} -> {self.target.value}"
            raise ValueError(message)

        channels = self.target.channels
        return frame.with_data(
            data,
            channels=channels,
            samples=len(data) // (2 * channels),
        )

    def close(self) -> None:
        """无跨帧缓冲，无需释放资源."""


def _downmix_51_to_stereo(data: PcmData) -> bytes:
    """前置左右声道分别混入一半中置与四分之一同侧环绕信号.

    Returns:
        限幅后的交错立体声 PCM。

    """
    samples = read_s16(data)
    frames = len(samples) // 6
    out = array.array("h", [0]) * (frames * 2)
    for index in range(frames):
        base = index * 6
        center = samples[base + 2] // 2
        left = samples[base] + center + samples[base + 4] // 4
        right = samples[base + 1] + center + samples[base + 5] // 4
        out[index * 2] = max(-32768, min(32767, left))
        out[index * 2 + 1] = max(-32768, min(32767, right))
    return little_endian(out)
