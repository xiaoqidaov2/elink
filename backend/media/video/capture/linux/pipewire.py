# Copyright (c) 2026 Elink contributors
"""Capture native X11 screens with FFmpeg; Wayland grants live in portal.py."""

from __future__ import annotations

import os
import select
import shutil
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Self, cast

from backend.config.schema import CaptureConfig
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.device.display import list_x11_displays
from backend.media.frame import Frame, PixelFormat
from backend.media.lifecycle import media_resources
from backend.media.pipes import close_device_process, open_media_process
from backend.media.timebase import Timebase
from backend.platform import native_x11

if TYPE_CHECKING:
    from collections.abc import Callable
    from io import FileIO

    from backend.media.pipes import MediaProcess

logger = get_logger(__name__)


class CaptureError(ElinkError):
    """The Linux desktop is unavailable or failed to deliver a frame."""

    code = ErrorCode.IO


class X11GrabCapture:
    """Read packed BGRA frames from the current native X11 desktop."""

    backend = "x11grab"
    pixel_format = PixelFormat.BGRA
    _accepted_backends = ("auto", backend)

    def __init__(
        self,
        region: tuple[int, int, int, int] | None = None,
        fps: float = 30.0,
        display: str = "",
        timebase: Timebase | None = None,
        ffmpeg_path: str = "ffmpeg",
    ) -> None:
        """Keep capture settings without accessing the desktop until open."""
        self.region = region
        self.config = CaptureConfig(backend=self.backend, fps=fps, region=region)
        self.display = display or os.environ.get("DISPLAY", "")
        self.cursor_mode = "smart"
        self.cursor_applied_mode: str = self.cursor_mode
        self.cursor_visible = True
        self.cursor_state: dict[str, object]
        self.wake: Callable[[], None] | None = None
        self.timebase = timebase or Timebase.mpegts()
        self.ffmpeg_path = ffmpeg_path
        self._proc: MediaProcess | None = None
        self._frame_bytes = 0
        self._width = 0
        self._height = 0
        self._start = 0.0

    @property
    def width(self) -> int:
        """Output width in pixels."""
        return self._width

    @property
    def height(self) -> int:
        """Output height in pixels."""
        return self._height

    def _capture_region(self) -> tuple[int, int, int, int]:
        x, y, width, height = self.region or (0, 0, 0, 0)
        if width <= 0 or height <= 0:
            displays = list_x11_displays()
            if not displays:
                message = "无法获取 X11 屏幕尺寸"
                raise CaptureError(message)
            x, y, width, height = displays[0].region
        return x, y, width - width % 2, height - height % 2

    def _prepare_x11grab(self) -> str:
        if not native_x11() or self.display != os.environ.get("DISPLAY"):
            message = "只能共享当前已登录的原生 X11 桌面"
            raise CaptureError(message)
        if self._proc is not None:
            message = "采集器已打开"
            raise CaptureError(message)
        ffmpeg = shutil.which(self.ffmpeg_path)
        if not ffmpeg:
            message = "未找到 ffmpeg，无法抓屏"
            raise CaptureError(message)
        return ffmpeg

    def open(self) -> None:
        """Start x11grab for the logged-in desktop only.

        Raises:
            CaptureError: The session, region or FFmpeg process is unavailable.

        """
        ffmpeg = self._prepare_x11grab()
        x, y, width, height = self._capture_region()
        out_w, out_h = self.config.width or width, self.config.height or height
        if not (0 < out_w <= width and 0 < out_h <= height and x >= 0 and y >= 0):
            message = "画面尺寸超出 X11 采集区域"
            raise CaptureError(message)
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "x11grab",
            "-draw_mouse",
            "0" if self.cursor_mode == "local" else "1",
            "-framerate",
            f"{self.config.fps:g}",
            "-video_size",
            f"{width}x{height}",
            "-i",
            f"{self.display}+{x},{y}",
            "-threads",
            "1",
            "-s",
            f"{out_w}x{out_h}",
            "-pix_fmt",
            "bgra",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
        try:
            self._proc = open_media_process(command, mode="capture")
        except OSError as exc:
            message = "启动 x11grab 失败"
            raise CaptureError(message, detail=str(exc)) from exc

        self.cursor_applied_mode = self.cursor_mode
        self._width = out_w
        self._height = out_h
        self._frame_bytes = out_w * out_h * 4
        self._start = 0.0
        logger.info("屏幕采集就绪(X11): 区域=(%d,%d) %dx%d", x, y, width, height)

    def close(self) -> None:
        """Reap FFmpeg and close its raw-video pipe, even if termination fails."""
        proc, self._proc = self._proc, None
        if proc is not None:
            close_device_process(proc, capture=True, timeout=1)

    def reconfigure(self, width: int, height: int, fps: float, **options: object) -> Frame:
        """Keep the working source until its replacement delivers a full frame.

        Returns:
            The first frame at the new settings.

        Raises:
            CaptureError: The backend is unsupported or the new source failed.

        """
        if options.get("backend", "auto") not in self._accepted_backends:
            message = "X11 不支持此采集方式"
            raise CaptureError(message)
        candidate = X11GrabCapture(self.region, fps, self.display, self.timebase, self.ffmpeg_path)
        candidate.config = replace(self.config, width=width, height=height, fps=fps)
        candidate.cursor_mode = self.cursor_mode
        with media_resources() as resources:
            resources.callback(candidate.close)
            candidate.open()
            first = candidate.read()
            self.close()
            self._proc, candidate._proc = candidate._proc, None
        self.config = candidate.config
        self._width, self._height = candidate.width, candidate.height
        self._frame_bytes, self._start = candidate._frame_bytes, candidate._start
        self.cursor_applied_mode = candidate.cursor_applied_mode
        return first

    def read(self) -> Frame:
        """Read a complete frame, restarting FFmpeg if cursor embedding changes.

        Returns:
            The next timestamped BGRA frame.

        Raises:
            CaptureError: Capture is closed or the pipe timed out or ended.

        """
        if self.cursor_mode != self.cursor_applied_mode:
            if self.cursor_mode == "local" or self.cursor_applied_mode == "local":
                return self.reconfigure(self.width, self.height, self.config.fps)
            self.cursor_applied_mode = self.cursor_mode
        proc = self._proc
        if proc is None or proc.stdout is None:
            message = "采集器未打开"
            raise CaptureError(message)

        # Popen(bufsize=0, stdout=PIPE) returns a raw binary FileIO, not buffered IO.
        buffer = self._read_pixels(cast("FileIO", proc.stdout))
        if not self._start:
            self._start = time.perf_counter()
        pts = self.timebase.ticks(time.perf_counter() - self._start)
        return Frame(
            data=buffer,
            timebase=self.timebase,
            pts=pts,
            width=self._width,
            height=self._height,
            pixel_format=self.pixel_format,
        )

    def _read_pixels(self, stdout: FileIO) -> bytearray:
        buffer = bytearray(self._frame_bytes)
        remaining = memoryview(buffer)
        deadline = time.monotonic() + 3
        while remaining:
            timeout = deadline - time.monotonic()
            if timeout <= 0 or not select.select([stdout], [], [], timeout)[0]:
                message = "X11 桌面采集超时"
                raise CaptureError(message)
            count = stdout.readinto(remaining)
            if not count:
                message = "x11grab 进程已退出"
                raise CaptureError(message)
            remaining = remaining[count:]
        return buffer

    def __enter__(self) -> Self:
        """Open this capture for the duration of the context.

        Returns:
            The active capture.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Release the capture on context exit."""
        self.close()


def create_capture(
    config: CaptureConfig | None = None,
    *,
    ffmpeg_path: str | None = None,
) -> X11GrabCapture:
    """Create an unopened capture for the registry or WebRTC host.

    Returns:
        A capture with its own copy of the session settings.

    """
    executable = ffmpeg_path or "ffmpeg"
    if config is None:
        return X11GrabCapture(ffmpeg_path=executable)
    capture = X11GrabCapture(region=config.region, fps=config.fps, ffmpeg_path=executable)
    capture.config = replace(config, backend=capture.backend)
    return capture
