# Copyright (c) 2026 Elink contributors
"""像素格式转换.

滤镜层的共同契约（同目录下 scaler / crop / rotate 等都实现它）：

    ``process(frame: Frame) -> Frame``

只做数据形态变换，不改变时间戳语义（默认沿用输入的 pts/duration）。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING

import numpy as np

from backend.logging.logger import get_logger
from backend.media.frame import PixelFormat

if TYPE_CHECKING:
    from numpy.typing import NDArray

    from backend.media.frame import Frame

logger = get_logger(__name__)
_FORMATS = frozenset({PixelFormat.BGRA, PixelFormat.RGBA, PixelFormat.RGB})


class BaseVideoFilter(ABC):
    """Transform one frame without changing its timestamp semantics."""

    name: str = ""

    @abstractmethod
    def process(self, frame: Frame) -> Frame:
        """Filter a single frame."""

    def close(self) -> None:
        """Record filter shutdown after subclasses release any retained frames."""
        logger.debug("关闭视频滤镜: %s", self.name)


def rgb_pixels(frame: Frame) -> NDArray[np.uint8]:
    """Select the RGB channels of an RGB, RGBA or BGRA frame.

    Returns:
        The color channels in RGB order, without copying the alpha channel.

    """
    pixels = frame.packed_pixels()
    return pixels[..., 2::-1] if frame.pixel_format is PixelFormat.BGRA else pixels[..., :3]


class PixelFormatConverter(BaseVideoFilter):
    """Convert between BGRA, RGBA and RGB."""

    name = "pixel_format"

    def __init__(self, target: PixelFormat) -> None:
        """Choose the packed output format.

        Raises:
            ValueError: The target is not a supported RGB layout.

        """
        if target not in _FORMATS:
            message = f"不支持的转换目标: {target}"
            raise ValueError(message)
        self.target = target

    def process(self, frame: Frame) -> Frame:
        """Convert the channels while ignoring any padding in the source rows.

        Returns:
            The original frame for an identity conversion or a packed result.

        Raises:
            ValueError: The input layout is unsupported or missing required alpha.

        """
        source = frame.pixel_format
        if source is self.target:
            return frame
        if source not in _FORMATS:
            message = f"不支持的源像素格式: {source}"
            raise ValueError(message)
        if self.target is PixelFormat.RGB:
            out: bytes | memoryview = rgb_pixels(frame).tobytes()
        else:
            if source is PixelFormat.RGB:
                message = "RGB -> BGRA/RGBA 请先补齐 alpha 通道"
                raise ValueError(message)
            pixels = frame.packed_pixels()
            # BGRA <-> RGBA changes red and blue only. Keep the original alpha byte.
            converted = np.empty_like(pixels, order="C")
            converted[..., :3] = pixels[..., 2::-1]
            converted[..., 3] = pixels[..., 3]
            out = converted.data.cast("B")
        return frame.with_data(out, pixel_format=self.target, linesize=0)
