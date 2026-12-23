# Copyright (c) 2026 Elink contributors
"""Linux 输入捕获（libinput / Wayland）.

Wayland 下应用拿不到全局输入，但 ``libinput`` 可以从设备层读到原始事件；
再往上是合成器（通过 portal/RemoteDesktop 接口转发）。本文件走的是前者：
调用 ``libinput debug-events`` 并解析它的文本输出。

为什么用子进程而不是绑 libinput 的 C API：libinput 是面向事件循环的回调式
库，绑定它的成本远高于解析 ``debug-events`` 的稳定文本格式；而且
``libinput`` 本体必须由有权限的进程（通常是 root 或 input 组）启动，
子进程模型反而更贴合这一点。
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Self

from backend.capture_process import stop_capture_process
from backend.control_channel import protocol
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger

logger = get_logger(__name__)
_KEY_CODES = {"KEY_A": 30, "KEY_ENTER": 28, "KEY_ESC": 1}


class CaptureError(ElinkError):
    """The system utility could not be started."""

    code = ErrorCode.IO


class LibinputCapture:
    """解析 ``libinput debug-events`` 的文本输出."""

    backend = "libinput"

    def __init__(self) -> None:
        """Initialize relative pointer tracking without starting the reader."""
        self._proc: subprocess.Popen[str] | None = None
        self._x = 0
        self._y = 0

    def open(self) -> None:
        """Start one event reader.

        Raises:
            CaptureError: The system tool is missing or cannot start.

        """
        if self._proc is not None:
            return
        binary = shutil.which("libinput")
        if not binary:
            message = "未找到 libinput 命令（Debian/Ubuntu: apt install libinput-tools）"
            raise CaptureError(message)
        try:
            self._proc = subprocess.Popen(
                [binary, "debug-events"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            message = "启动 libinput debug-events 失败"
            raise CaptureError(message, detail=str(exc)) from exc
        logger.info("libinput 采集就绪（Wayland/X11 均可）")

    def close(self) -> None:
        """Stop the reader before releasing its output stream."""
        proc = self._proc
        if proc is None:
            return
        stop_capture_process(proc)
        self._proc = None
        self._x = self._y = 0

    def read(self) -> list[protocol.InputEvent]:
        """Read a single line from the running program.

        Returns:
            One parsed event or an empty list for EOF, closed or unrecognized input.

        """
        proc = self._proc
        if proc is None or proc.stdout is None:
            return []
        event = self._parse_line(proc.stdout.readline().strip())
        return [] if event is None else [event]

    def _parse_line(self, line: str) -> protocol.InputEvent | None:
        if "POINTER_MOTION" in line:
            return self._motion(line)

        if "POINTER_BUTTON" in line:
            pressed = "pressed" in line
            button_code = 1
            if "BTN_RIGHT" in line:
                button_code = 2
            elif "BTN_MIDDLE" in line:
                button_code = 3
            return protocol.InputEvent(
                event_type=protocol.EventType.MOUSE_BUTTON,
                x=self._x,
                y=self._y,
                button=button_code,
                pressed=pressed,
            )

        if "POINTER_AXIS" in line or "SCROLL" in line:
            return protocol.InputEvent(
                event_type=protocol.EventType.MOUSE_WHEEL,
                x=self._x,
                y=self._y,
                delta=120 if "vertical" in line else -120,
            )

        if "KEYBOARD_KEY" in line:
            key_code = 0
            for token in line.split():
                key_code = _KEY_CODES.get(token, key_code)
            return protocol.InputEvent(
                event_type=protocol.EventType.KEY,
                key_code=key_code,
                pressed="pressed" in line,
            )

        return None

    def _motion(self, line: str) -> protocol.InputEvent | None:
        # The last tab-separated field contains both relative axes, e.g. -3.00/ 1.00.
        delta = line.rsplit("\t", 1)[-1].strip()
        try:
            dx, dy = (int(float(part)) for part in delta.replace(" ", "").split("/"))
        except (ValueError, OverflowError):
            return None
        self._x += dx
        self._y += dy
        return protocol.InputEvent(
            event_type=protocol.EventType.MOUSE_MOVE,
            x=self._x,
            y=self._y,
        )

    def __enter__(self) -> Self:
        """Start the event reader.

        Returns:
            This capture with its input process running.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Reap the event reader."""
        self.close()
