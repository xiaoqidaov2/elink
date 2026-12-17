"""Linux 原生 X11 屏幕采集。Wayland 的授权流由 portal.py 处理。

当前实现用 ffmpeg 抓屏并输出 rawvideo，再由本类切帧成 ``Frame``：

- X11：``-f x11grab``，最直接、延迟最低；

选 ffmpeg 而不是 ctypes 绑 XGetImage：X11 的大块像素传输用 XGetImage 会让
服务端/客户端同步等待，ffmpeg 的 x11grab 已经处理了共享内存等优化。
"""

from __future__ import annotations

import os
import select
import shutil
import subprocess
import time
from dataclasses import replace

from backend.config.schema import CaptureConfig
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import Frame, FrameDomain, PixelFormat
from backend.media.timebase import Timebase
from backend.platform import native_x11

logger = get_logger(__name__)


class CaptureError(ElinkError):
    code = ErrorCode.IO


class X11GrabCapture:
    """``read()`` 产出一帧 BGRA 的 ``Frame``。"""

    backend = "x11grab"
    pixel_format = PixelFormat.BGRA

    def __init__(
        self,
        region: tuple[int, int, int, int] | None = None,
        fps: float = 30.0,
        display: str = "",
        timebase: Timebase | None = None,
        ffmpeg_path: str = "ffmpeg",
    ) -> None:
        self.region = region
        self.config = CaptureConfig(backend="x11grab", fps=fps, region=region)
        self.display = display or os.environ.get("DISPLAY", "")
        self.cursor_mode = self.cursor_applied_mode = "smart"
        self.cursor_visible = True
        self.timebase = timebase or Timebase.mpegts()
        self.ffmpeg_path = ffmpeg_path
        self._proc: subprocess.Popen[bytes] | None = None
        self._frame_bytes = 0
        self._width = 0
        self._height = 0
        self._origin = (0, 0)
        self._start = 0.0

    @property
    def width(self) -> int:
        return self._width

    @property
    def height(self) -> int:
        return self._height

    def open(self) -> None:
        if not native_x11() or self.display != os.environ.get("DISPLAY"):
            raise CaptureError("只能共享当前已登录的原生 X11 桌面")
        if self._proc is not None:
            raise CaptureError("采集器已打开")

        ffmpeg = shutil.which(self.ffmpeg_path)
        if not ffmpeg:
            raise CaptureError("未找到 ffmpeg，无法抓屏")

        x, y, width, height = self.region or (0, 0, 0, 0)
        if width <= 0 or height <= 0:
            from backend.media.device.display import _list_x11_displays

            displays = _list_x11_displays()
            if not displays:
                raise CaptureError("无法获取 X11 屏幕尺寸")
            x, y, width, height = displays[0].region
        width -= width % 2
        height -= height % 2

        out_w, out_h = self.config.width or width, self.config.height or height
        if not (0 < out_w <= width and 0 < out_h <= height and x >= 0 and y >= 0):
            raise CaptureError("画面尺寸超出 X11 采集区域")
        self.cursor_applied_mode = self.cursor_mode
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "x11grab",
            "-draw_mouse",
            "0" if self.cursor_applied_mode == "local" else "1",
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
            self._proc = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                bufsize=0,
            )
        except OSError as exc:
            raise CaptureError("启动 x11grab 失败", detail=str(exc)) from exc

        self._width = out_w
        self._height = out_h
        self._origin = (x, y)
        self._frame_bytes = out_w * out_h * 4
        self._start = 0.0
        logger.info("屏幕采集就绪(X11): 区域=(%d,%d) %dx%d", x, y, width, height)

    def close(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=1)
        except (subprocess.TimeoutExpired, OSError):
            proc.kill()
            proc.wait(timeout=1)
        finally:
            if proc.stdout:
                proc.stdout.close()
            self._proc = None

    def reconfigure(self, width, height, fps, **options):
        if options.get("backend", "auto") not in ("auto", "x11grab"):
            raise CaptureError("X11 不支持此采集方式")
        # Only replace a working source after the candidate delivers a full frame.
        candidate = X11GrabCapture(self.region, fps, self.display, self.timebase, self.ffmpeg_path)
        candidate.config = replace(self.config, width=width, height=height, fps=fps)
        candidate.cursor_mode = self.cursor_mode
        try:
            candidate.open()
            first = candidate.read()
        except Exception:
            candidate.close()
            raise
        self.close()
        self._proc, self.config = candidate._proc, candidate.config
        self._width, self._height = candidate.width, candidate.height
        self._frame_bytes, self._start = candidate._frame_bytes, candidate._start
        self.cursor_applied_mode = candidate.cursor_applied_mode
        return first

    def read(self) -> Frame:
        if self.cursor_mode != self.cursor_applied_mode:
            if "local" in (self.cursor_mode, self.cursor_applied_mode):
                return self.reconfigure(self.width, self.height, self.config.fps)
            self.cursor_applied_mode = self.cursor_mode
        proc = self._proc
        if proc is None or proc.stdout is None:
            raise CaptureError("采集器未打开")

        buffer = bytearray(self._frame_bytes)
        remaining = memoryview(buffer)
        deadline = time.monotonic() + 3
        while remaining:
            timeout = deadline - time.monotonic()
            if timeout <= 0 or not select.select([proc.stdout], [], [], timeout)[0]:
                raise CaptureError("X11 桌面采集超时")
            count = proc.stdout.readinto(remaining)
            if not count:
                raise CaptureError("x11grab 进程已退出")
            remaining = remaining[count:]

        if not self._start:
            self._start = time.perf_counter()
        pts = self.timebase.ticks(time.perf_counter() - self._start)
        return Frame(
            data=buffer,
            timebase=self.timebase,
            pts=pts,
            width=self._width,
            height=self._height,
            pixel_format=PixelFormat.BGRA,
            domain=FrameDomain.CPU,
        )

    def __enter__(self) -> "X11GrabCapture":
        self.open()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


def create_capture(config=None, *, ffmpeg_path: str | None = None) -> X11GrabCapture:
    """平台注册表及 WebRTC 主机共用的采集工厂。"""
    region = getattr(config, "region", None) if config else None
    fps = getattr(config, "fps", 30.0) if config else 30.0
    capture = X11GrabCapture(region=region, fps=fps, ffmpeg_path=ffmpeg_path or "ffmpeg")
    if config:
        capture.config = replace(config, backend="x11grab")
    return capture
