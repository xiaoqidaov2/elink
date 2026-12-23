# Copyright (c) 2026 Elink contributors
"""缩放（最近邻 / 双线性）.

窗口缩放这种「下行链路」场景用最近邻就够（快、无振铃）；需要保真时用双线性。
两种模式都使用 NumPy 批量索引，避免在视频帧路径执行 Python 逐像素循环。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from backend.media.video.filter.pixel_format import BaseVideoFilter

if TYPE_CHECKING:
    from numpy.typing import NDArray

    from backend.media.frame import Frame


def _linear_axis(
    source: int,
    target: int,
) -> tuple[NDArray[np.intp], NDArray[np.intp], NDArray[np.float64]]:
    positions = (np.arange(target) + 0.5) * source / target - 0.5
    np.maximum(positions, 0, out=positions)
    start = positions.astype(np.intp)
    return start, np.minimum(source - 1, start + 1), positions - start


def _bilinear(pixels: NDArray[np.uint8], width: int, height: int) -> NDArray[np.uint8]:
    x0, x1, wx = _linear_axis(pixels.shape[1], width)
    y0, y1, wy = _linear_axis(pixels.shape[0], height)
    wx = wx[:, None]
    wy = wy[:, None, None]
    left = 1 - wx
    out = np.empty((height, width, 4), dtype=np.uint8)
    # Limit floating-point scratch memory to a band of output rows.
    for start in range(0, height, 64):
        band = slice(start, start + 64)
        top = pixels[y0[band, None], x0] * left
        top += pixels[y0[band, None], x1] * wx
        bottom = pixels[y1[band, None], x0] * left
        bottom += pixels[y1[band, None], x1] * wx
        top *= 1 - wy[band]
        bottom *= wy[band]
        top += bottom
        out[band] = top
    return out


class Scaler(BaseVideoFilter):
    """Resize video with nearest-neighbor or bilinear sampling."""

    name = "scaler"

    def __init__(
        self,
        width: int,
        height: int,
        *,
        bilinear: bool = False,
        keep_aspect: bool = False,
    ) -> None:
        """Select the output bounds and interpolation policy.

        Raises:
            ValueError: A target dimension is nonpositive.

        """
        if width <= 0 or height <= 0:
            message = "缩放目标尺寸必须大于 0"
            raise ValueError(message)
        self.width = width
        self.height = height
        self.bilinear = bilinear
        self.keep_aspect = keep_aspect

    def _target_size(self, frame: Frame) -> tuple[int, int]:
        if not self.keep_aspect:
            return self.width, self.height
        source_ratio = frame.width / frame.height
        target_ratio = self.width / self.height
        if source_ratio > target_ratio:
            return self.width, max(2, int(self.width / source_ratio))
        return max(2, int(self.height * source_ratio)), self.height

    def process(self, frame: Frame) -> Frame:
        """Sample visible pixels at the requested dimensions.

        Returns:
            The original frame at native size, otherwise packed BGRA.

        """
        target_width, target_height = self._target_size(frame)
        if (target_width, target_height) == (frame.width, frame.height):
            return frame
        frame = frame.bgra()

        pixels = frame.packed_pixels()
        if not self.bilinear:
            xs = np.minimum(
                (np.arange(target_width) * (frame.width / target_width)).astype(int),
                frame.width - 1,
            )
            ys = np.minimum(
                (np.arange(target_height) * (frame.height / target_height)).astype(int),
                frame.height - 1,
            )
            out = pixels[ys[:, None], xs]
        else:
            out = _bilinear(pixels, target_width, target_height)

        return frame.with_data(
            out.data.cast("B"),
            width=target_width,
            height=target_height,
            linesize=target_width * 4,
        )
