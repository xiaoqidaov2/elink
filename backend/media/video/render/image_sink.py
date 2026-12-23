# Copyright (c) 2026 Elink contributors
"""图片落盘渲染端.

无窗口 / 无 GPU 环境下验证「解码 -> Frame -> 输出」链路时使用：
把每帧写成 PNG，肉眼即可确认画面是否正确。窗口渲染器（D3D11/OpenGL）
实现同一套 ``open/render/close`` 契约，可在上层直接替换。
"""

from __future__ import annotations

import struct
import zlib
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import PixelFormat
from backend.media.video.filter.pixel_format import rgb_pixels

if TYPE_CHECKING:
    from typing import BinaryIO, Self

    from numpy.typing import NDArray

    from backend.media.frame import Frame

logger = get_logger(__name__)

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_RGB_FORMATS = frozenset({PixelFormat.RGB, PixelFormat.BGRA, PixelFormat.RGBA})


class RenderError(ElinkError):
    """Report an unsupported pixel layout or an unavailable image sink."""

    code = ErrorCode.IO


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(data, zlib.crc32(tag)))
    )


def write_png(path: str | Path, width: int, height: int, rgb: bytes, level: int = 1) -> Path:
    """Write packed 8-bit RGB as a PNG with unfiltered rows.

    Returns:
        The path of the completed file.

    Raises:
        RenderError: The supplied buffer is shorter than the image dimensions require.

    """
    size = width * height * 3
    if len(rgb) < size:
        message = "RGB 数据长度不足"
        raise RenderError(message, detail=f"{len(rgb)} < {size}")
    pixels = np.frombuffer(rgb, dtype=np.uint8, count=size).reshape(height, width, 3)
    return _write_png(Path(path), pixels, level)


def encode_png(frame: Frame, level: int = 1) -> bytes:
    """Encode visible RGB pixels without alpha or row padding.

    Returns:
        PNG bytes for the preview transport.

    """
    with BytesIO() as output:
        _encode_rows(output, _visible_rgb(frame), level)
        return output.getvalue()


def _visible_rgb(frame: Frame) -> NDArray[np.uint8]:
    if frame.pixel_format not in _RGB_FORMATS:
        message = f"渲染端不支持的像素格式: {frame.pixel_format}"
        raise RenderError(message)
    return rgb_pixels(frame)


def _write_png(target: Path, pixels: NDArray[np.uint8], level: int) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("wb") as file:
        _encode_rows(file, pixels, level)
    return target


def _encode_rows(file: BinaryIO, pixels: NDArray[np.uint8], level: int) -> None:
    height, width = pixels.shape[:2]
    raw = np.empty((height, width * 3 + 1), dtype=np.uint8)
    raw[:, 0] = 0
    raw[:, 1:].reshape(height, width, 3)[:] = pixels
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)

    file.write(_PNG_SIGNATURE)
    file.write(_png_chunk(b"IHDR", header))
    file.write(_png_chunk(b"IDAT", zlib.compress(raw.data, level)))
    file.write(_png_chunk(b"IEND", b""))


class ImageSinkRenderer:
    """Save sampled frames as sequentially numbered PNG files."""

    name = "image_sink"

    def __init__(self, output_dir: str | Path = "out/frames", every_n: int = 1) -> None:
        """Configure the destination directory and frame sampling interval."""
        self.output_dir = Path(output_dir)
        self.every_n = max(1, every_n)
        self._count = 0
        self._written = 0
        self._opened = False

    def open(self) -> None:
        """Create the output directory before accepting frames."""
        self.output_dir.mkdir(parents=True, exist_ok=True)
        logger.info("渲染输出目录: %s", self.output_dir.resolve())
        self._opened = True

    def render(self, frame: Frame) -> Path | None:
        """Write the next selected frame.

        Returns:
            The output path or None when the sampling interval skips this frame.

        Raises:
            RenderError: The sink is not open or the pixel format is unsupported.

        """
        if not self._opened:
            message = "渲染器尚未打开"
            raise RenderError(message)

        self._count += 1
        if (self._count - 1) % self.every_n:
            return None

        path = self.output_dir / f"frame_{self._written:06d}.png"
        _write_png(path, _visible_rgb(frame), 1)
        self._written += 1
        return path

    def close(self) -> None:
        """Stop accepting frames without resetting the output sequence."""
        if not self._opened:
            return
        self._opened = False
        logger.info("渲染输出完成: %d 帧", self._written)

    def __enter__(self) -> Self:
        """Open the output directory for this context.

        Returns:
            The opened renderer.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Close the renderer without suppressing processing errors."""
        self.close()
