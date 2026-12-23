# Copyright (c) 2026 Elink contributors
"""指针叠加：把光标图层合成到画面帧.

合成用「逐像素 alpha 混合」而不是覆盖，因为现代光标带抗锯齿边缘；
不留 alpha 混合会让光标边缘出现黑边。

性能：只遍历光标矩形范围内与其外接的行，不扫描整帧。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from backend.media.frame import PixelFormat

if TYPE_CHECKING:
    from numpy.typing import NDArray

    from backend.media.frame import Frame
    from backend.media.video.cursor.capture import CursorState


def _writable_canvas(frame: Frame, *, in_place: bool) -> Frame:
    if in_place and not isinstance(frame.data, bytearray):
        message = "原地合成需要独占的可写帧"
        raise ValueError(message)
    return frame if in_place else frame.with_data(bytearray(frame.cpu_buffer()))


def _blend(
    patch: NDArray[np.uint8],
    image: bytes,
    background: bytes | None,
    shape: tuple[int, int, int],
    indices: tuple[NDArray[np.intp], NDArray[np.intp]],
) -> None:
    source = np.frombuffer(image, np.uint8).reshape(shape)[indices].astype(np.int32)
    colors = patch[..., :3]
    if background:
        white = np.frombuffer(background, np.uint8).reshape(shape)[indices].astype(np.int32)
        colors[:] = np.clip(
            source[..., :3] + colors * (white[..., :3] - source[..., :3]) // 255,
            0,
            255,
        )
    else:
        alpha = source[..., 3:4]
        colors[:] = (source[..., :3] * alpha + colors * (255 - alpha)) // 255
    patch[..., 3] = 255


class CursorOverlay:
    """Composite a separately captured pointer onto a BGRA frame."""

    name = "cursor_overlay"

    def __init__(
        self,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        origin: tuple[int, int] = (0, 0),
    ) -> None:
        """Map screen coordinates to a scaled capture region."""
        self.scale_x = scale_x
        self.scale_y = scale_y
        self.origin = origin
        self._last_state: CursorState | None = None

    def capture_state(self, state: CursorState) -> None:
        """Store the latest immutable pointer state for the rendering thread."""
        self._last_state = state

    def process(self, frame: Frame) -> Frame:
        """Apply the most recent pointer state.

        Returns:
            The composited frame or the original when no pointer is available.

        """
        state = self._last_state
        if state is None:
            return frame
        return self.composite(frame, state)

    def composite(self, frame: Frame, state: CursorState, *, in_place: bool = False) -> Frame:
        """Blend only the visible part of a pointer, retaining row padding.

        Returns:
            A new frame unless drawing in place or the pointer is not visible.

        Raises:
            ValueError: Pixels are not BGRA or in-place access is not exclusive.

        """
        if state.is_empty or not state.image:
            return frame
        if frame.pixel_format is not PixelFormat.BGRA:
            message = "指针合成当前只支持 BGRA"
            raise ValueError(message)

        x = round((state.x - self.origin[0] - state.hotspot_x) * self.scale_x)
        y = round((state.y - self.origin[1] - state.hotspot_y) * self.scale_y)
        width, height = (
            max(1, round(state.width * self.scale_x)),
            max(1, round(state.height * self.scale_y)),
        )
        left = max(0, x)
        top = max(0, y)
        right = min(frame.width, x + width)
        bottom = min(frame.height, y + height)
        if left >= right or top >= bottom:
            return frame  # 完全在画面外，省一次拷贝

        rows = np.minimum(state.height - 1, np.arange(top - y, bottom - y) / self.scale_y).astype(
            int,
        )
        cols = np.minimum(state.width - 1, np.arange(left - x, right - x) / self.scale_x).astype(
            int,
        )
        canvas = _writable_canvas(frame, in_place=in_place)
        patch = canvas.packed_pixels()[top:bottom, left:right]
        _blend(
            patch,
            state.image,
            state.background,
            (state.height, state.width, 4),
            (rows[:, None], cols),
        )
        return canvas

    def close(self) -> None:
        """Release the saved pointer bitmaps."""
        self._last_state = None
