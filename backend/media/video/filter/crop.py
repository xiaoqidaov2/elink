# Copyright (c) 2026 Elink contributors
"""裁剪.

裁剪放在滤镜层而不是采集层，是为了「采整屏、只编感兴趣区域」这种用法：
采集一次可服务于多个裁剪视图（例如同时推整屏和某个窗口）。
区域越界时夹到画面内，不抛错——远端分辨率变化时链路不该中断。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.media.frame import PixelFormat
from backend.media.video.filter.pixel_format import BaseVideoFilter

if TYPE_CHECKING:
    from backend.media.frame import Frame


class Crop(BaseVideoFilter):
    """Clip a BGRA rectangle to even dimensions for encoding."""

    name = "crop"

    def __init__(self, x: int, y: int, width: int, height: int) -> None:
        """Set the rectangle relative to the top left of the frame.

        Raises:
            ValueError: A requested dimension is nonpositive.

        """
        if width <= 0 or height <= 0:
            message = "裁剪尺寸必须大于 0"
            raise ValueError(message)
        self.x = max(0, x)
        self.y = max(0, y)
        self.width = width
        self.height = height

    def process(self, frame: Frame) -> Frame:
        """Crop the visible pixels without copying source padding.

        Returns:
            A densely packed BGRA frame.

        Raises:
            ValueError: The source is not BGRA or the clipped area is empty.

        """
        if frame.pixel_format is not PixelFormat.BGRA:
            message = "Crop 当前只支持 BGRA"
            raise ValueError(message)

        x = min(self.x, max(0, frame.width - 2))
        y = min(self.y, max(0, frame.height - 2))
        width = min(self.width, frame.width - x) & ~1  # 偶数宽，保证编码器可用
        height = min(self.height, frame.height - y) & ~1
        if width <= 0 or height <= 0:
            message = (
                f"裁剪区域超出画面: ({x},{y}) {self.width}x{self.height} "
                f"in {frame.width}x{frame.height}"
            )
            raise ValueError(message)

        cropped = frame.packed_pixels()[y : y + height, x : x + width]
        return frame.with_data(cropped.tobytes(), width=width, height=height, linesize=width * 4)
