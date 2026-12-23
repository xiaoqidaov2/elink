# Copyright (c) 2026 Elink contributors
"""帧率调整（丢帧 / 补帧）.

远端屏幕静止时采集端仍会以固定频率出帧，全部编码会浪费码率；这里按目标帧率
决定这一帧是「送」还是「丢」，并保证时间戳单调递增。

补帧只在目标帧率高于源帧率时才会发生，且必须是「上一个已发出的帧」——
用未来帧补会破坏时间顺序。
"""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from backend.media.video.filter.pixel_format import BaseVideoFilter

if TYPE_CHECKING:
    from backend.media.frame import Frame


class FrameRateAdapter(BaseVideoFilter):
    """Track the last emitted frame and the next target presentation time."""

    name = "framerate"

    def __init__(self, target_fps: float, *, allow_duplicate: bool = False) -> None:
        """Configure the target cadence and optional gap filling.

        Raises:
            ValueError: The target rate is nonpositive or nonfinite.

        """
        if not math.isfinite(target_fps) or target_fps <= 0:
            message = "目标帧率必须是有限正数"
            raise ValueError(message)
        self.target_fps = target_fps
        self.allow_duplicate = allow_duplicate
        self._origin_pts = 0
        self._last_input_pts = 0
        self._last_slot = -1
        self._last_frame: Frame | None = None
        self._dropped = 0
        self._duplicated = 0

    @property
    def stats(self) -> dict[str, int]:
        """Counts of skipped inputs and generated frames."""
        return {"dropped": self._dropped, "duplicated": self._duplicated}

    def _continuous(self, frame: Frame, last: Frame) -> bool:
        return (
            frame.pts >= self._last_input_pts
            and frame.timebase == last.timebase
            and frame.width == last.width
            and frame.height == last.height
            and frame.pixel_format is last.pixel_format
            and frame.domain is last.domain
            and frame.stream_id == last.stream_id
        )

    def process(self, frame: Frame) -> Frame:
        """Select the frame for the next presentation time.

        Returns:
            The last emitted frame for a skipped input, otherwise the input.

        """
        held = self._last_frame or frame
        return self.select(frame) or held

    def select(self, frame: Frame) -> Frame | None:
        """Choose the next frame for encoding without repeating a held image.

        Returns:
            The input on a new presentation slot, or None when it is too early.

        """
        last = self._last_frame
        if last is None or not self._continuous(frame, last):
            self._origin_pts = frame.pts
            self._last_slot = -1
        self._last_input_pts = frame.pts
        slot = self._slot(frame)
        if slot <= self._last_slot:
            self._dropped += 1
            return None
        self._last_slot = slot
        self._last_frame = frame
        return frame

    def _slot(self, frame: Frame) -> int:
        # Anchor the grid once. Half a tick accounts for rounded capture timestamps.
        elapsed = frame.pts - self._origin_pts
        return int((elapsed + 0.5) * self.target_fps * frame.timebase.num / frame.timebase.den)

    def duplicate_if_needed(self, frame: Frame) -> list[Frame]:
        """Fill gaps with earlier pixels, never with the future frame.

        Returns:
            Up to four duplicates followed by the input frame.

        """
        last = self._last_frame
        if not self.allow_duplicate or last is None or not self._continuous(frame, last):
            return [frame]
        copies = min(4, self._slot(frame) - self._last_slot - 1)
        if copies <= 0:
            return [frame]
        # Native planes stay attached to their owner. Snapshot mutable CPU buffers once.
        data = last.data
        if last.owner is None and not isinstance(data, bytes):
            data = bytes(data)
        output: list[Frame] = []
        for slot in range(self._last_slot + 1, self._last_slot + copies + 1):
            pts = self._origin_pts + frame.timebase.ticks(slot / self.target_fps)
            previous = output[-1] if output else last
            if previous.pts < pts < frame.pts:
                output.append(last.with_data(data, pts=pts))
        self._duplicated += len(output)
        output.append(frame)
        return output

    def close(self) -> None:
        """Release the retained frame and reset the presentation grid."""
        self._last_frame = None
        super().close()
