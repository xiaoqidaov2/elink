# Copyright (c) 2026 Elink contributors
"""旋转（90 / 180 / 270 度）.

只做 90 的整数倍：任意角度需要重采样且分辨率会变化，属于另一个量级的实现，
当前用不着。90/270 会交换宽高。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from backend.media.frame import PixelFormat
from backend.media.video.filter.pixel_format import BaseVideoFilter

if TYPE_CHECKING:
    from backend.media.frame import Frame


class Rotate(BaseVideoFilter):
    """Rotate BGRA frames clockwise in quarter turns."""

    name = "rotate"

    def __init__(self, degrees: int = 90) -> None:
        """Normalize the angle to a single turn.

        Raises:
            ValueError: The angle is not a multiple of 90 degrees.

        """
        if degrees % 90 != 0:
            message = "只支持 90 度的整数倍"
            raise ValueError(message)
        self.degrees = degrees % 360

    def process(self, frame: Frame) -> Frame:
        """Rotate only the visible pixels.

        Returns:
            The original frame for zero rotation or a packed rotated frame.

        Raises:
            ValueError: The rotation requires a BGRA source.

        """
        if self.degrees == 0:
            return frame
        if frame.pixel_format is not PixelFormat.BGRA:
            message = "Rotate 当前只支持 BGRA"
            raise ValueError(message)
        rotated = np.rot90(frame.packed_pixels(), k=-(self.degrees // 90))
        height, width = rotated.shape[:2]
        return frame.with_data(rotated.tobytes(), width=width, height=height, linesize=width * 4)
