# Copyright (c) 2026 Elink contributors
"""显示器信息.

采集区域、指针坐标换算、多屏拼接都依赖这里：远端看到的是「某台显示器的
某块区域」，所以必须能枚举出每台显示器的物理坐标与分辨率，而不是只拿主屏尺寸。

Windows 用 ``EnumDisplayMonitors`` 枚举，X11 优先查 xrandr，失败时退回主屏尺寸。
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import re
import sys
from ctypes import wintypes
from dataclasses import dataclass, replace

from backend.logging.logger import get_logger
from backend.media.pipes import query_device

logger = get_logger(__name__)


@dataclass(frozen=True)
class DisplayInfo:
    """一台显示器（左上角坐标 + 尺寸，单位为物理像素）."""

    index: int
    name: str
    x: int
    y: int
    width: int
    height: int
    primary: bool = False
    scale: float = 1.0

    @property
    def region(self) -> tuple[int, int, int, int]:
        """按左、上、宽、高返回采集区域."""
        return (self.x, self.y, self.width, self.height)

    def describe(self) -> str:
        """生成设备选择列表中的显示名称.

        Returns:
            含主副屏、分辨率和偏移量的描述。

        """
        flag = "主屏" if self.primary else "副屏"
        return f"#{self.index} {self.name} ({flag}) {self.width}x{self.height}+{self.x}+{self.y}"


def list_displays() -> list[DisplayInfo]:
    """按平台枚举显示器.

    Returns:
        可用显示器列表；枚举失败时至少提供一台主屏。

    """
    if sys.platform.startswith("win"):
        displays = _list_windows_displays()
    elif sys.platform.startswith("linux"):
        displays = list_x11_displays()
    else:
        displays = []
    return displays or [_primary_display()]


def primary_display() -> DisplayInfo:
    """选择主显示器.

    Returns:
        系统标记的主屏，未标记时选择首台显示器。

    """
    displays = list_displays()
    return next((display for display in displays if display.primary), displays[0])


def _primary_display() -> DisplayInfo:
    width, height = 1920, 1080
    scale = 1.0
    if sys.platform.startswith("win"):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        width = user32.GetSystemMetrics(0) or width
        height = user32.GetSystemMetrics(1) or height
        try:
            scale = ctypes.WinDLL("shcore").GetScaleFactorForDevice(0) / 100.0
        except (OSError, AttributeError):
            scale = 1.0
    return DisplayInfo(
        index=0,
        name="primary",
        x=0,
        y=0,
        width=width,
        height=height,
        primary=True,
        scale=scale,
    )


def _list_windows_displays() -> list[DisplayInfo]:  # pragma: no cover - 平台相关
    class MonitorInfo(ctypes.Structure):
        size: int
        bounds: wintypes.RECT
        work: wintypes.RECT
        flags: int
        name: str

        _fields_ = [
            ("size", wintypes.DWORD),
            ("bounds", wintypes.RECT),
            ("work", wintypes.RECT),
            ("flags", wintypes.DWORD),
            ("name", wintypes.WCHAR * 32),
        ]

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    monitors: list[DisplayInfo] = []
    monitor_callback = ctypes.WINFUNCTYPE(
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.RECT),
        ctypes.c_ssize_t,
    )

    user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(MonitorInfo)]
    user32.GetMonitorInfoW.restype = ctypes.c_int
    user32.EnumDisplayMonitors.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.RECT),
        monitor_callback,
        ctypes.c_ssize_t,
    ]
    user32.EnumDisplayMonitors.restype = ctypes.c_int

    def callback(hmonitor: int, _hdc: int | None, _rect: object, _data: int) -> int:
        info = MonitorInfo()
        info.size = ctypes.sizeof(MonitorInfo)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            bounds = info.bounds
            monitors.append(
                DisplayInfo(
                    index=len(monitors),
                    name=info.name or f"monitor{len(monitors)}",
                    x=bounds.left,
                    y=bounds.top,
                    width=bounds.right - bounds.left,
                    height=bounds.bottom - bounds.top,
                    primary=bool(info.flags & 0x1),
                ),
            )
        return 1

    try:
        user32.EnumDisplayMonitors(None, None, monitor_callback(callback), 0)
    except OSError:
        logger.debug("EnumDisplayMonitors 失败", exc_info=True)
        return []

    if monitors and not any(monitor.primary for monitor in monitors):
        monitors[0] = replace(monitors[0], primary=True)
    return monitors


def virtual_desktop_region() -> tuple[int, int, int, int]:
    """计算多屏采集区域.

    Returns:
        包含所有显示器的最小矩形，按左、上、宽、高表示。

    """
    displays = list_displays()
    left = min(display.x for display in displays)
    top = min(display.y for display in displays)
    right = max(display.x + display.width for display in displays)
    bottom = max(display.y + display.height for display in displays)
    return (left, top, right - left, bottom - top)


def list_x11_displays() -> list[DisplayInfo]:  # pragma: no cover - requires X11
    """Enumerate connected outputs on the native X11 desktop.

    Returns:
        Active monitors, primary first, or the screen size if xrandr is unavailable.

    """
    display = os.environ.get("DISPLAY")
    if not display or os.environ.get("WAYLAND_DISPLAY"):
        return []
    outputs = _xrandr_outputs(query_device("xrandr", "--query", timeout=3))
    if outputs:
        return outputs
    try:
        size = _xlib_size(display)
    except (OSError, AttributeError):
        logger.debug("Xlib 屏幕尺寸探测失败", exc_info=True)
        size = None
    if size is None:
        output = query_device("xdpyinfo", "-display", display, timeout=3)
        dimensions = re.search(r"dimensions:\s+(\d+)x(\d+)", output)
        if not dimensions:
            return []
        size = int(dimensions[1]), int(dimensions[2])
    width, height = size
    return [DisplayInfo(0, "X11 screen", 0, 0, width, height, primary=True)]


def _xrandr_outputs(output: str) -> list[DisplayInfo]:
    pattern = r"^(\S+) connected( primary)? (\d+)x(\d+)([+-]\d+)([+-]\d+)"
    matches = sorted(re.finditer(pattern, output, re.MULTILINE), key=lambda item: not item[2])
    return [
        DisplayInfo(
            index=index,
            name=match[1],
            x=int(match[5]),
            y=int(match[6]),
            width=int(match[3]),
            height=int(match[4]),
            primary=index == 0,
        )
        for index, match in enumerate(matches)
    ]


def _xlib_size(display: str) -> tuple[int, int] | None:
    library = ctypes.util.find_library("X11")
    if not library:
        return None
    x11 = ctypes.CDLL(library)
    x11.XOpenDisplay.restype = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayWidth.restype = ctypes.c_int
    x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
    x11.XDisplayHeight.restype = ctypes.c_int
    x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
    handle = x11.XOpenDisplay(display.encode())
    if not handle:
        return None
    try:
        width = int(x11.XDisplayWidth(handle, 0))
        height = int(x11.XDisplayHeight(handle, 0))
    finally:
        x11.XCloseDisplay(handle)
    return (width, height) if width > 0 and height > 0 else None


def _list_x11_displays() -> list[DisplayInfo]:  # pragma: no cover - requires X11
    """Backward-compatible alias for X11 display enumeration."""
    return list_x11_displays()
