# Copyright (c) 2026 Elink contributors
"""鼠标指针捕获.

指针作为**独立图层**处理（见 PROJECT_STRUCTURE）：采集端拿指针位图与坐标，
``cursor/overlay.py`` 负责合成。好处是远端可以选择「只用本地指针」而不必
传回指针图像，省带宽也避免双指针。

Windows 实现：``GetCursorInfo`` 拿句柄与位置，``GetIconInfo`` 拿热点，
``DrawIconEx`` 把指针画到 32bpp DIB 上，得到带 alpha 的 BGRA 位图。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.errors.base import ElinkError, ErrorCode
from backend.media.lifecycle import media_resources

if TYPE_CHECKING:
    from typing import Self, TypeAlias

    _Shape: TypeAlias = tuple[int, int, int, int, bytes, bytes]

_MAX_CURSOR_SIZE = 1024
_CURSOR_SHOWING = 0x00000001
_DI_NORMAL = 0x0003


class BitmapInfoHeader(ctypes.Structure):
    """Fixed-width Win32 BITMAPINFOHEADER layout."""

    width: int
    height: int
    bit_count: int
    _fields_ = [
        ("size", wintypes.DWORD),
        ("width", wintypes.LONG),
        ("height", wintypes.LONG),
        ("planes", wintypes.WORD),
        ("bit_count", wintypes.WORD),
        ("compression", wintypes.DWORD),
        ("image_size", wintypes.DWORD),
        ("x_pixels_per_meter", wintypes.LONG),
        ("y_pixels_per_meter", wintypes.LONG),
        ("colors_used", wintypes.DWORD),
        ("colors_important", wintypes.DWORD),
    ]


class BitmapInfo(ctypes.Structure):
    """Win32 DIB layout shared by cursor capture, desktop capture and presentation."""

    header: BitmapInfoHeader
    _fields_ = [("header", BitmapInfoHeader), ("colors", wintypes.DWORD * 3)]

    @classmethod
    def top_down(cls, width: int, height: int) -> Self:
        """Describe an uncompressed 32-bit bitmap.

        Returns:
            A DIB header with negative height to put the first row at the top.

        """
        return cls(
            header=BitmapInfoHeader(
                size=ctypes.sizeof(BitmapInfoHeader),
                width=width,
                height=-height,
                planes=1,
                bit_count=32,
            ),
        )


class _CursorInfo(ctypes.Structure):
    flags: int
    handle: int | None
    position: wintypes.POINT
    _fields_ = [
        ("size", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("handle", wintypes.HANDLE),
        ("position", wintypes.POINT),
    ]


class _IconInfo(ctypes.Structure):
    hotspot_x: int
    hotspot_y: int
    mask: int | None
    color: int | None
    _fields_ = [
        ("icon", wintypes.BOOL),
        ("hotspot_x", wintypes.DWORD),
        ("hotspot_y", wintypes.DWORD),
        ("mask", wintypes.HBITMAP),
        ("color", wintypes.HBITMAP),
    ]


class _Bitmap(ctypes.Structure):
    width: int
    height: int
    _fields_ = [
        ("type", wintypes.LONG),
        ("width", wintypes.LONG),
        ("height", wintypes.LONG),
        ("stride", wintypes.LONG),
        ("planes", wintypes.WORD),
        ("bits", wintypes.WORD),
        ("data", ctypes.c_void_p),
    ]


if hasattr(ctypes, "WinDLL"):
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetCursorInfo.argtypes = [ctypes.POINTER(_CursorInfo)]
    user32.GetCursorInfo.restype = wintypes.BOOL
    user32.GetIconInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_IconInfo)]
    user32.GetIconInfo.restype = wintypes.BOOL
    user32.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetPhysicalCursorPos.restype = wintypes.BOOL
    user32.DrawIconEx.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
        wintypes.HBRUSH,
        wintypes.UINT,
    ]
    user32.DrawIconEx.restype = wintypes.BOOL
    gdi32.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
    gdi32.GetObjectW.restype = ctypes.c_int
    gdi32.GdiFlush.argtypes, gdi32.GdiFlush.restype = [], wintypes.BOOL
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(BitmapInfo),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
    gdi32.SelectObject.restype = wintypes.HANDLE
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL


def _cursor_info() -> _CursorInfo | None:
    if not hasattr(ctypes, "WinDLL"):
        return None
    info = _CursorInfo(size=ctypes.sizeof(_CursorInfo))
    return info if user32.GetCursorInfo(ctypes.byref(info)) else None


def cursor_visible() -> bool | None:
    """只查询系统指针是否可见；暂时读不到状态时不推断为隐藏."""
    info = _cursor_info()
    return bool(info.flags & _CURSOR_SHOWING) if info is not None else None


class CursorError(ElinkError):
    """Report a failure to query or render the system pointer."""

    code = ErrorCode.IO


@dataclass(frozen=True)
class CursorState:
    """一帧指针状态."""

    x: int
    y: int
    width: int = 0
    height: int = 0
    hotspot_x: int = 0
    hotspot_y: int = 0
    visible: bool = True
    image: bytes | None = None
    background: bytes | None = None

    @property
    def is_empty(self) -> bool:
        """Indicate whether this state has no drawable cursor."""
        return not self.visible or not self.width or not self.height


def _render_cursor(handle: int, width: int, height: int) -> tuple[bytes, bytes]:
    with media_resources() as resources:
        dc: int | None = gdi32.CreateCompatibleDC(None)
        if not dc:
            message = "光标位图创建失败"
            raise CursorError(message)
        resources.callback(gdi32.DeleteDC, dc)
        header = BitmapInfo.top_down(width, height)
        bits = ctypes.c_void_p()
        dib: int | None = gdi32.CreateDIBSection(
            dc,
            ctypes.byref(header),
            0,
            ctypes.byref(bits),
            None,
            0,
        )
        if dib:
            resources.callback(gdi32.DeleteObject, dib)
        if not dib or not bits:
            message = "光标位图创建失败"
            raise CursorError(message)
        previous: int | None = gdi32.SelectObject(dc, dib)
        if not previous or previous == ctypes.c_void_p(-1).value:
            message = "光标位图选择失败"
            raise CursorError(message)
        resources.callback(gdi32.SelectObject, dc, previous)
        size = width * height * 4

        def draw(fill: int) -> bytes:
            ctypes.memset(bits, fill, size)
            if not user32.DrawIconEx(dc, 0, 0, handle, width, height, 0, None, _DI_NORMAL):
                message = "光标绘制失败"
                raise CursorError(message)
            gdi32.GdiFlush()
            return ctypes.string_at(bits, size)

        # Black and white backgrounds preserve alpha and AND/XOR cursors.
        return draw(0), draw(255)


def _read_shape(handle: int) -> _Shape | None:
    icon = _IconInfo()
    if not user32.GetIconInfo(handle, ctypes.byref(icon)):
        return None
    with media_resources() as resources:
        for obj in (icon.mask, icon.color):
            if obj:
                resources.callback(gdi32.DeleteObject, obj)
        bitmap = _Bitmap()
        if not gdi32.GetObjectW(
            icon.color or icon.mask,
            ctypes.sizeof(bitmap),
            ctypes.byref(bitmap),
        ):
            return None
        # A monochrome mask stacks the AND and XOR planes vertically.
        width = bitmap.width
        height = bitmap.height if icon.color else bitmap.height // 2
        if not (0 < width <= _MAX_CURSOR_SIZE and 0 < height <= _MAX_CURSOR_SIZE):
            return None
        image, background = _render_cursor(handle, width, height)
        return width, height, icon.hotspot_x, icon.hotspot_y, image, background


class CursorCapture:
    """读取当前指针位置与位图（Windows）."""

    backend = "win32"

    def __init__(self, *, include_image: bool = True) -> None:
        """Cache the most recent shape only when bitmap capture is requested."""
        self.include_image = include_image
        self._handle: int | None = None
        self._shape: _Shape | None = None

    def read(self) -> CursorState:
        """Read the pointer on the current input desktop.

        Returns:
            Visibility, physical coordinates and the shape when available.

        Raises:
            CursorError: Windows capture is unavailable or a native operation failed.

        """
        if not hasattr(ctypes, "WinDLL"):
            message = "指针捕获当前只实现了 Windows 路径"
            raise CursorError(message)

        return self._read_win32()

    def _read_win32(self) -> CursorState:
        info = _CursorInfo(size=ctypes.sizeof(_CursorInfo))
        if not user32.GetCursorInfo(ctypes.byref(info)):
            message = "GetCursorInfo 失败"
            raise CursorError(message, detail=ctypes.get_last_error())
        if not info.flags & _CURSOR_SHOWING:
            return CursorState(x=0, y=0, visible=False)

        user32.GetPhysicalCursorPos(ctypes.byref(info.position))
        x, y = info.position.x, info.position.y
        if not self.include_image or not info.handle:
            return CursorState(x=x, y=y)
        if info.handle != self._handle or self._shape is None:
            shape = _read_shape(info.handle)
            if shape is None:
                return CursorState(x=x, y=y)
            self._handle, self._shape = info.handle, shape
        width, height, hx, hy, image, background = self._shape
        return CursorState(x, y, width, height, hx, hy, image=image, background=background)

    def close(self) -> None:
        """Discard the captured bitmap and its borrowed cursor handle."""
        self._shape = self._handle = None
