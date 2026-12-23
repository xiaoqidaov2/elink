# Copyright (c) 2026 Elink contributors
"""Linux 渲染端（SDL 窗口，OpenGL 后端）.

实现方式：把 ``Frame`` 的 BGRA 原始数据喂给 ffmpeg 的 ``sdl`` 输出，
由 SDL 建窗口并用它的 GL 后端上屏。好处是不需要在 Python 里管理 GL 上下文
（必须在固定线程、且要处理 EGL/GLX 差异），坏处是多了进程边界——对
「验证链路 + 真上屏」这个阶段是划算的取舍。

需要 ffmpeg 编译时带 ``--enable-sdl2``；不带时 ``available()`` 返回 False，
能力协商阶段会回退到写图渲染端。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import PixelFormat
from backend.media.pipes import (
    close_device_process,
    open_media_process,
    query_device,
    write_video_frame,
)

if TYPE_CHECKING:
    from typing import Self

    from backend.media.frame import Frame
    from backend.media.pipes import MediaProcess

logger = get_logger(__name__)


class RenderError(ElinkError):
    """Report an SDL startup or display failure."""

    code = ErrorCode.IO


def sdl_available(ffmpeg_path: str = "ffmpeg") -> bool:
    """Probe the configured FFmpeg binary for SDL output.

    Returns:
        True if the muxer list includes SDL.

    """
    output = query_device(ffmpeg_path, "-hide_banner", "-muxers", timeout=10)
    return any(line.split()[1:2] == ["sdl"] for line in output.splitlines() if line.strip())


class OpenGLRenderer:
    """Stream raw pixels into an FFmpeg-managed SDL window."""

    name = "opengl"

    def __init__(self, title: str = "elink", ffmpeg_path: str = "ffmpeg") -> None:
        """Configure the window without spawning a process until the first frame."""
        self.title = title
        self.ffmpeg_path = ffmpeg_path
        self._proc: MediaProcess | None = None
        self._width = 0
        self._height = 0
        self._format: PixelFormat | None = None
        self._frames = 0

    @staticmethod
    def available() -> bool:
        """Check SDL support in the default FFmpeg installation.

        Returns:
            True if the default renderer can use the SDL muxer.

        """
        return sdl_available()

    def open(self) -> None:
        """Check the configured executable before accepting frames.

        Raises:
            RenderError: SDL output is unavailable.

        """
        if not sdl_available(self.ffmpeg_path):
            message = "当前 ffmpeg 未启用 SDL 输出，无法开窗渲染；请改用写图渲染端"
            raise RenderError(message)
        logger.info("等待首帧以确定窗口尺寸…")

    def render(self, frame: Frame) -> bool:
        """Stream one frame without sending row padding to the rawvideo demuxer.

        Returns:
            True when the complete frame was written.

        Raises:
            RenderError: The input format is unsupported or the SDL pipe failed.

        """
        pixel_format = frame.pixel_format
        if pixel_format is not PixelFormat.BGRA and pixel_format is not PixelFormat.RGBA:
            message = f"SDL 渲染需要 32 位像素格式，收到 {pixel_format}"
            raise RenderError(message)
        if (
            self._format is not pixel_format
            or self._width != frame.width
            or self._height != frame.height
        ):
            self.close()
            self._start(frame.width, frame.height, pixel_format)
        proc = self._proc
        if proc is None or proc.stdin is None:
            message = "SDL 渲染进程输入管道未打开"
            raise RenderError(message)
        try:
            write_video_frame(proc.stdin, frame)
        except (OSError, ValueError) as exc:
            self.close()
            message = "写入 SDL 窗口失败"
            raise RenderError(message, detail=str(exc)) from exc
        self._frames += 1
        return True

    def _start(self, width: int, height: int, pixel_format: PixelFormat) -> None:
        command = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "rawvideo",
            "-pix_fmt",
            pixel_format.value,
            "-video_size",
            f"{width}x{height}",
            "-i",
            "pipe:0",
            "-f",
            "sdl",
            self.title,
        ]
        try:
            self._proc = open_media_process(command, mode="playback")
        except OSError as exc:
            message = "启动 SDL 渲染进程失败"
            raise RenderError(message, detail=str(exc)) from exc
        self._width, self._height, self._format = width, height, pixel_format
        logger.info("SDL 渲染窗口就绪: %dx%d", width, height)

    def close(self) -> None:
        """Signal EOF, then reap the renderer even if it does not exit promptly."""
        proc, self._proc = self._proc, None
        self._format = None
        if proc is None:
            return
        close_device_process(proc, capture=False)
        logger.info("SDL 渲染窗口关闭，共显示 %d 帧", self._frames)

    def __enter__(self) -> Self:
        """Check availability for this context.

        Returns:
            The opened renderer.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Reap the window process on context exit."""
        self.close()
