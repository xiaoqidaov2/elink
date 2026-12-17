"""Same-monitor Windows fallback, used only after desktop duplication fails."""

import ctypes as ct
import time
from ctypes import wintypes as wt

from backend.media.frame import Frame
from backend.media.video.cursor.capture import _BitmapInfo, _BitmapInfoHeader, gdi32, user32

from .dxgi_capture import target_display
from .dxgi_desktop_duplication import CaptureError


class _Monitor(ct.Structure):
    _fields_ = [
        ("size", wt.DWORD),
        ("bounds", wt.RECT),
        ("work", wt.RECT),
        ("flags", wt.DWORD),
        ("name", wt.WCHAR * 32),
    ]


user32.GetDC.argtypes, user32.GetDC.restype = [wt.HWND], wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.MonitorFromPoint.argtypes, user32.MonitorFromPoint.restype = [wt.POINT, wt.DWORD], wt.HANDLE
user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ct.POINTER(_Monitor)]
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
    def __init__(self, region, target):
        self.target = target
        self.region = region or target.region
        self.output_name = target.name
        self.screen = self.dc = self.bitmap = self.previous = None
        self.bits = ct.c_void_p()

    def open(self):
        self.close()
        if target_display(self.region) != self.target:
            raise CaptureError("GDI 目标显示器已改变")
        x, y, width, height = self.region
        self.monitor = user32.MonitorFromPoint(wt.POINT(x, y), 0)
        try:
            self.screen = user32.GetDC(None)
            if not self.screen:
                raise CaptureError("GDI 无法取得屏幕设备上下文")
            self.dc = gdi32.CreateCompatibleDC(self.screen)
            if not self.dc:
                raise CaptureError("GDI 无法创建内存设备上下文")
            info = _BitmapInfo()
            info.bmiHeader = _BitmapInfoHeader(
                biSize=ct.sizeof(_BitmapInfoHeader),
                biWidth=width,
                biHeight=-height,
                biPlanes=1,
                biBitCount=32,
            )
            self.bitmap = gdi32.CreateDIBSection(
                self.dc, ct.byref(info), 0, ct.byref(self.bits), None, 0
            )
            if not self.bitmap or not self.bits:
                raise CaptureError("GDI 无法创建位图")
            previous = gdi32.SelectObject(self.dc, self.bitmap)
            if not previous or previous == ct.c_void_p(-1).value:
                raise CaptureError("GDI 无法选择位图")
            self.previous = previous
            return self.read()
        except Exception:
            self.close()
            raise

    def read(self):
        start = time.perf_counter()
        info = _Monitor(size=ct.sizeof(_Monitor))
        if not self.dc or not user32.GetMonitorInfoW(self.monitor, ct.byref(info)):
            raise CaptureError("GDI 目标显示器已移除")
        r = info.bounds
        if (
            info.name != self.output_name
            or (r.left, r.top, r.right - r.left, r.bottom - r.top) != self.target.region
        ):
            raise CaptureError("GDI 目标显示器已改变")
        desktop = user32.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS; never switch desktops
        if not desktop:
            raise CaptureError("GDI 交互桌面不可访问")
        try:
            x, y, w, h = self.region
            checked = time.perf_counter()
            if (
                not gdi32.BitBlt(self.dc, 0, 0, w, h, self.screen, x, y, 0x40CC0020)
                or not gdi32.GdiFlush()
            ):
                raise CaptureError("GDI 桌面复制失败", detail=str(ct.WinError(ct.get_last_error())))
            blitted = time.perf_counter()
            # Copy the reusable DIB once; only this frame owns the writable pixels.
            pixels = bytearray((ct.c_ubyte * (w * h * 4)).from_address(self.bits.value))
            self.timings = dict(
                gdi_check_ms=(checked - start) * 1000,
                gdi_blit_ms=(blitted - checked) * 1000,
                gdi_copy_ms=(time.perf_counter() - blitted) * 1000,
            )
            return Frame(pixels, width=w, height=h, linesize=w * 4)
        finally:
            user32.CloseDesktop(desktop)

    def close(self):
        if self.previous:
            gdi32.SelectObject(self.dc, self.previous)
        if self.bitmap:
            gdi32.DeleteObject(self.bitmap)
        if self.dc:
            gdi32.DeleteDC(self.dc)
        if self.screen:
            user32.ReleaseDC(None, self.screen)
        self.screen = self.dc = self.bitmap = self.previous = None
        self.bits = ct.c_void_p()
