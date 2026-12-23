# Copyright (c) 2026 Elink contributors
"""色彩空间转换（BGRA <-> YUV420P，BT.601 / BT.709）.

为什么需要它：采集和渲染在 RGB 域，而 H.264 编码在 YUV 域。实时链路里通常
交给编码器内部转换（省一次拷贝），但当需要「编码前做 YUV 域处理」或
「确认色彩矩阵」时，必须显式转换——矩阵用错的表现就是肤色偏绿/偏红。

使用 NumPy 按批计算。奇数尺寸的色度采样复用最右一列或最下一行像素。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
from av import VideoFrame

from backend.media.frame import PixelFormat
from backend.media.video.filter.pixel_format import BaseVideoFilter

if TYPE_CHECKING:
    from av.video.plane import VideoPlane
    from numpy.typing import NDArray

    from backend.media.frame import Frame

    _Plane = NDArray[np.uint8]

#: BT.601（SD）与 BT.709（HD）的 YUV 系数
_MATRIX = {
    "bt601": (0.299, 0.587, 0.114),
    "bt709": (0.2126, 0.7152, 0.0722),
}


def _block_means(pixels: _Plane) -> NDArray[np.float64]:
    height, width = pixels.shape[:2]
    if height % 2 or width % 2:
        pixels = np.pad(pixels, ((0, height % 2), (0, width % 2), (0, 0)), mode="edge")
    rgb = pixels[..., :3]
    sums: NDArray[np.uint16] = np.add(rgb[::2, ::2], rgb[1::2, ::2], dtype=np.uint16)
    sums += rgb[::2, 1::2]
    sums += rgb[1::2, 1::2]
    means: NDArray[np.float64] = sums.transpose(2, 0, 1) * 0.25
    return means


def _visible_plane(plane: VideoPlane) -> _Plane:
    rows = np.frombuffer(memoryview(plane), dtype=np.uint8).reshape(plane.height, plane.line_size)
    return rows[:, : plane.width]


def _yuv_planes(frame: Frame) -> tuple[_Plane, _Plane, _Plane]:
    if isinstance(frame.owner, VideoFrame):
        # Native frames expose only Y in Frame.data, and each plane has its own stride.
        y, u, v = frame.owner.planes
        return _visible_plane(y), _visible_plane(u), _visible_plane(v)
    source = np.frombuffer(frame.cpu_buffer(), dtype=np.uint8)
    width, height = frame.width, frame.height
    half_width, half_height = (width + 1) // 2, (height + 1) // 2
    y_size = width * height
    u_size = half_width * half_height
    return (
        source[:y_size].reshape(height, width),
        source[y_size : y_size + u_size].reshape(half_height, half_width),
        source[y_size + u_size : y_size + 2 * u_size].reshape(half_height, half_width),
    )


class ColorSpace:
    """Color matrix identifiers."""

    BT601 = "bt601"
    BT709 = "bt709"


class ColorSpaceConverter(BaseVideoFilter):
    """Convert between BGRA and YUV420P."""

    name = "colorspace"

    def __init__(self, target: PixelFormat = PixelFormat.YUV420P, matrix: str = "bt709") -> None:
        """Select the destination format and matrix.

        Raises:
            ValueError: The matrix or output format is unsupported.

        """
        if matrix not in _MATRIX:
            message = f"未知色彩矩阵: {matrix}"
            raise ValueError(message)
        if target not in {PixelFormat.YUV420P, PixelFormat.BGRA}:
            message = f"不支持的目标格式: {target}"
            raise ValueError(message)
        self.target = target
        self.matrix = matrix

    def process(self, frame: Frame) -> Frame:
        """Apply the selected color conversion.

        Returns:
            The original frame or a converted frame with the original timing.

        Raises:
            ValueError: The source and destination do not form a supported pair.

        """
        if frame.pixel_format is self.target:
            return frame
        if frame.pixel_format is PixelFormat.BGRA and self.target is PixelFormat.YUV420P:
            return self.bgra_to_yuv420p(frame)
        if frame.pixel_format is PixelFormat.YUV420P and self.target is PixelFormat.BGRA:
            return self.yuv420p_to_bgra(frame)
        message = f"不支持 {frame.pixel_format} -> {self.target}"
        raise ValueError(message)

    def bgra_to_yuv420p(self, frame: Frame) -> Frame:
        """Subsample chroma over two-by-two blocks with repeated edge pixels.

        Returns:
            A frame containing the packed Y, U and V planes in order.

        """
        kr, kg, kb = _MATRIX[self.matrix]
        kb_coeff = 0.5 / (1 - kb)
        kr_coeff = 0.5 / (1 - kr)
        pixels = frame.packed_pixels()
        luma = kr * pixels[..., 2]
        luma += kg * pixels[..., 1]
        luma += kb * pixels[..., 0]
        blue, green, red = _block_means(pixels)
        block_luma = kr * red + kg * green + kb * blue
        # Write into the three contiguous planes without allocating and joining byte strings.
        data = np.empty(luma.size + 2 * block_luma.size, dtype=np.uint8)
        np.clip(luma, 0, 255, out=data[: luma.size].reshape(luma.shape), casting="unsafe")
        for plane, channel, gain in ((0, blue, kb_coeff), (1, red, kr_coeff)):
            channel[...] -= block_luma
            channel[...] *= gain
            channel[...] += 128
            start = luma.size + plane * channel.size
            target = data[start : start + channel.size].reshape(channel.shape)
            np.clip(channel, 0, 255, out=target, casting="unsafe")
        return frame.with_data(data.data, pixel_format=PixelFormat.YUV420P, linesize=frame.width)

    def yuv420p_to_bgra(self, frame: Frame) -> Frame:
        """Expand chroma samples over their corresponding luma blocks.

        Returns:
            A tightly packed, opaque BGRA frame.

        """
        kr, kg, kb = _MATRIX[self.matrix]
        y_plane, u_plane, v_plane = _yuv_planes(frame)
        rows = np.arange(frame.height)[:, None] // 2
        cols = np.arange(frame.width) // 2
        u = u_plane[rows, cols] - 128.0
        v = v_plane[rows, cols] - 128.0

        red = y_plane + (2 - 2 * kr) * v
        blue = y_plane + (2 - 2 * kb) * u
        green = (y_plane - kr * red - kb * blue) / kg
        out = np.empty((frame.height, frame.width, 4), dtype=np.uint8)
        for index, channel in enumerate((blue, green, red)):
            np.clip(channel, 0, 255, out=out[..., index], casting="unsafe")
        out[:, :, 3] = 255

        return frame.with_data(
            out.data.cast("B"),
            pixel_format=PixelFormat.BGRA,
            linesize=frame.width * 4,
        )


__all__ = ["ColorSpace", "ColorSpaceConverter"]
