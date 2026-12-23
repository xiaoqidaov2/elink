# Copyright (c) 2026 Elink contributors
"""Same-monitor Windows fallback, used only after desktop duplication fails."""

from __future__ import annotations

import ctypes as ct
import time
from ctypes import wintypes as wt
from typing import TYPE_CHECKING

from backend.media.frame import Frame
from backend.media.lifecycle import media_resources
from backend.media.video.cursor.capture import BitmapInfo, gdi32, user32

from .dxgi_capture import target_display
from .errors import CaptureError

if TYPE_CHECKING:
    from backend.media.device.display import DisplayInfo

    from .dxgi_capture import CaptureRegion


class MonitorInfo(ct.Structure):
    """Win32 MONITORINFOEXW shared by GDI and Windows Graphics Capture."""

    size: int
    bounds: wt.RECT
    work: wt.RECT
    flags: int
    name: str

    _fields_ = [
        ("size", wt.DWORD),
        ("bounds", wt.RECT),
        ("work", wt.RECT),
        ("flags", wt.DWORD),
        ("name", wt.WCHAR * 32),
    ]

    def matches(self, target: DisplayInfo) -> bool:
        """Compare the physical monitor to the selected target.

        Returns:
            True only if both the device name and desktop bounds still match.

        """
        r = self.bounds
        return (
            self.name == target.name
            and (
                r.left,
                r.top,
                r.right - r.left,
                r.bottom - r.top,
            )
            == target.region
        )


user32.GetDC.argtypes, user32.GetDC.restype = [wt.HWND], wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.MonitorFromPoint.argtypes, user32.MonitorFromPoint.restype = [wt.POINT, wt.DWORD], wt.HANDLE
user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ct.POINTER(MonitorInfo)]
user32.OpenInputDesktop.argtypes, user32.OpenInputDesktop.restype = (
    [wt.DWORD, wt.BOOL, wt.DWORD],
    wt.HANDLE,
)
user32.CloseDesktop.argtypes = [wt.HANDLE]
gdi32.BitBlt.argtypes = [
    wt.HDC,
    ct.c_int,
    ct.c_int,
    ct.c_int,
    ct.c_int,
    wt.HDC,
    ct.c_int,
    ct.c_int,
    wt.DWORD,
]
gdi32.BitBlt.restype = wt.BOOL
gdi32.GdiFlush.argtypes, gdi32.GdiFlush.restype = [], wt.BOOL


class GdiCapture:
    """Capture a fixed physical display region using a reusable top-down DIB."""

    def __init__(self, region: CaptureRegion | None, target: DisplayInfo) -> None:
        """Keep the selected output identity even when capturing a subregion."""
        self.target = target
        self.region = region or target.region
        self.output_name = target.name
        self.monitor: int | None = None
        self.screen: int | None = None
        self.dc: int | None = None
        self.bitmap: int | None = None
        self.previous: int | None = None
        self.bits = ct.c_void_p()
        self.timings: dict[str, float] = {}

    def open(self) -> Frame:
        """Acquire the device contexts and verify the first frame.

        Returns:
            The first owned BGRA frame.

        Raises:
            CaptureError: The output changed or a GDI resource is unavailable.

        """
        self.close()
        if target_display(self.region) != self.target:
            message = "GDI 目标显示器已改变"
            raise CaptureError(message)
        x, y, width, height = self.region
        with media_resources() as resources:
            resources.callback(self.close)
            self.monitor = user32.MonitorFromPoint(wt.POINT(x, y), 0)
            self.screen = user32.GetDC(None)
            if not self.screen:
                message = "GDI 无法取得屏幕设备上下文"
                raise CaptureError(message)
            self.dc = gdi32.CreateCompatibleDC(self.screen)
            if not self.dc:
                message = "GDI 无法创建内存设备上下文"
                raise CaptureError(message)
            self._select_bitmap(width, height)
            first = self.read()
            resources.pop_all()
            return first

    def _select_bitmap(self, width: int, height: int) -> None:
        info = BitmapInfo.top_down(width, height)
        self.bitmap = gdi32.CreateDIBSection(
            self.dc,
            ct.byref(info),
            0,
            ct.byref(self.bits),
            None,
            0,
        )
        if not self.bitmap or not self.bits:
            message = "GDI 无法创建位图"
            raise CaptureError(message)
        previous: int | None = gdi32.SelectObject(self.dc, self.bitmap)
        if not previous or previous == ct.c_void_p(-1).value:
            message = "GDI 无法选择位图"
            raise CaptureError(message)
        self.previous = previous

    def _check_monitor(self) -> None:
        info = MonitorInfo(size=ct.sizeof(MonitorInfo))
        if not self.monitor or not user32.GetMonitorInfoW(self.monitor, ct.byref(info)):
            message = "GDI 目标显示器已移除"
            raise CaptureError(message)
        if not info.matches(self.target):
            message = "GDI 目标显示器已改变"
            raise CaptureError(message)

    def read(self) -> Frame:
        """Read the original output only while the input desktop is accessible.

        Returns:
            A writable frame independent of subsequent captures.

        Raises:
            CaptureError: The display, desktop or bitmap is unavailable.

        """
        start = time.perf_counter()
        address = self.bits.value
        if address is None:
            message = "GDI 目标显示器已移除"
            raise CaptureError(message)
        self._check_monitor()
        # DESKTOP_READOBJECTS; never switch desktops.
        desktop: int | None = user32.OpenInputDesktop(0, 0, 1)
        if not desktop:
            message = "GDI 交互桌面不可访问"
            raise CaptureError(message)
        try:
            x, y, w, h = self.region
            checked = time.perf_counter()
            if (
                not gdi32.BitBlt(self.dc, 0, 0, w, h, self.screen, x, y, 0x40CC0020)
                or not gdi32.GdiFlush()
            ):
                message = "GDI 桌面复制失败"
                raise CaptureError(message, detail=str(ct.WinError(ct.get_last_error())))
            blitted = time.perf_counter()
            # Copy the reusable DIB once; only this frame owns the writable pixels.
            pixels = bytearray((ct.c_ubyte * (w * h * 4)).from_address(address))
            self.timings = {
                "gdi_check_ms": (checked - start) * 1000,
                "gdi_blit_ms": (blitted - checked) * 1000,
                "gdi_copy_ms": (time.perf_counter() - blitted) * 1000,
            }
            return Frame(pixels, width=w, height=h, linesize=w * 4)
        finally:
            user32.CloseDesktop(desktop)

    def close(self) -> None:
        """Restore the borrowed bitmap before deleting the DIB and releasing both DCs."""
        with media_resources() as resources:
            if self.screen:
                resources.callback(user32.ReleaseDC, None, self.screen)
            if self.dc:
                resources.callback(gdi32.DeleteDC, self.dc)
            if self.bitmap:
                resources.callback(gdi32.DeleteObject, self.bitmap)
            if self.previous:
                resources.callback(gdi32.SelectObject, self.dc, self.previous)
            self.screen = self.dc = self.bitmap = self.previous = self.monitor = None
            self.bits.value = None
