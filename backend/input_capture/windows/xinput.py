# Copyright (c) 2026 Elink contributors
"""XInput 手柄采集（Windows）.

轮询最多 4 个物理手柄，状态变化时回调 ``(index, values)``；values 与
``input_injection/windows/vigem.py`` 的 ``_Pad`` 字段顺序一致：

    buttons, left_trigger, right_trigger, left_x, left_y, right_x, right_y

只做本机读取，不写注册表、不安装驱动。无手柄时线程静默等待。
"""

from __future__ import annotations

import ctypes as c
import os
import threading
from ctypes import wintypes as w
from typing import TYPE_CHECKING

from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

logger = get_logger(__name__)


class _Pad(c.Structure):
    buttons: int
    lt: int
    rt: int
    lx: int
    ly: int
    rx: int
    ry: int

    _fields_ = [
        ("buttons", c.c_ushort),
        ("lt", c.c_ubyte),
        ("rt", c.c_ubyte),
        ("lx", c.c_short),
        ("ly", c.c_short),
        ("rx", c.c_short),
        ("ry", c.c_short),
    ]


class _PadState(c.Structure):
    packet: int
    pad: _Pad

    _fields_ = [("packet", w.DWORD), ("pad", _Pad)]


class _Vibration(c.Structure):
    left: int
    right: int

    _fields_ = [("left", c.c_ushort), ("right", c.c_ushort)]


def available() -> bool:
    """判断平台是否支持 XInput，不加载系统库.

    Returns:
        当前是否运行在 Windows 上。

    """
    return os.name == "nt"


class XInputPoller:
    """独立线程轮询 XInput；仅在状态变化时回调，默认 60Hz."""

    def __init__(
        self,
        on_state: Callable[[int, list[int]], None],
        indices: Iterable[int] = range(4),
        interval_s: float = 1 / 60,
    ) -> None:
        """记录轮询参数，启动前不加载系统库."""
        self._on_state = on_state
        self._indices = tuple(indices)
        self._interval = interval_s
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None
        self._dll: c.WinDLL | None = None

    @property
    def running(self) -> bool:
        """当前轮询线程是否存活."""
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """按优先顺序加载 XInput 运行库并启动轮询.

        Returns:
            仅在本次启动了新线程时返回真。

        """
        if self.running or not available():
            return False
        for name in ("xinput1_4", "xinput9_1_0"):
            try:
                dll = c.WinDLL(name)
            except OSError:
                continue
            break
        else:
            return False
        dll.XInputGetState.argtypes = [w.DWORD, c.POINTER(_PadState)]
        dll.XInputGetState.restype = w.DWORD
        dll.XInputSetState.argtypes = [w.DWORD, c.POINTER(_Vibration)]
        dll.XInputSetState.restype = w.DWORD
        self._dll = dll
        # 每轮使用独立的停止信号，立即重启时不得重新唤醒旧线程。
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._loop,
            args=(dll, self._stop),
            name="xinput-poller",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        """通知当前轮询线程退出，不阻塞调用方."""
        if self._stop is not None:
            self._stop.set()
            self._stop = None
        self._thread = None

    def set_rumble(self, index: int, left: int, right: int) -> None:
        """限制两个马达的强度并尝试发送震动反馈."""
        if self._dll is None:
            return
        try:
            left_value = max(0, min(65535, int(left)))
            right_value = max(0, min(65535, int(right)))
            self._dll.XInputSetState(int(index), c.byref(_Vibration(left_value, right_value)))
        except (OSError, c.ArgumentError, TypeError, ValueError, OverflowError):
            logger.debug("XInput 震动反馈失败", exc_info=True)

    def _loop(self, dll: c.WinDLL, stop: threading.Event) -> None:
        last: dict[int, tuple[int, ...]] = {}
        state = _PadState()
        while not stop.wait(self._interval):
            for index in self._indices:
                if stop.is_set():
                    return
                try:
                    if dll.XInputGetState(index, c.byref(state)) != 0:
                        continue
                except (OSError, c.ArgumentError):
                    continue
                pad = state.pad
                values = (pad.buttons, pad.lt, pad.rt, pad.lx, pad.ly, pad.rx, pad.ry)
                if last.get(index) == values:
                    continue
                last[index] = values
                try:
                    self._on_state(index, list(values))
                except Exception:
                    logger.debug("XInput 状态回调失败", exc_info=True)
