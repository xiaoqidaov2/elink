# Copyright (c) 2026 Elink contributors
"""Windows 窗口渲染.

说明清楚当前实现边界：D3D11 **交换链**上屏（``IDXGISwapChain`` + 纹理拷贝）
需要完整的 COM/纹理封装，尚未接入；这里提供的是同一套 ``open/render/close``
契约下的 **GDI 窗口上屏**（``StretchDIBits``），用于把解码帧真实显示出来、
验证 ``Frame`` 契约与配色（BGRA 通道顺序、行序）是否正确。

``gpu_available`` 会探测 ``d3d11.dll``，交换链接入后只需替换 :meth:`render`
内部实现，上层管线不用改。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import TYPE_CHECKING

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import PixelFormat
from backend.media.lifecycle import media_resources
from backend.media.video.cursor.capture import BitmapInfo, gdi32, user32

if TYPE_CHECKING:
    from typing import Literal, Self

    from backend.media.frame import Frame

logger = get_logger(__name__)

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WS_OVERLAPPEDWINDOW = 0x00CF0000
WS_VISIBLE = 0x10000000
SW_SHOW = 5
CS_HREDRAW = 0x0002
CS_VREDRAW = 0x0001
COLOR_WINDOW = 5
DIB_RGB_COLORS = 0
SRCCOPY = 0x00CC0020
PM_REMOVE = 0x0001
WM_DESTROY = 0x0002
_WINDOW_FORMATS = frozenset({PixelFormat.BGRA, PixelFormat.RGBA})


class RenderError(ElinkError):
    """报告原生窗口创建或帧显示错误."""

    code = ErrorCode.IO


class _WNDCLASSEX(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


_WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_void_p,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEX)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_void_p
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.PeekMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.CreateWindowExW.restype = wintypes.HWND
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HMENU,
    wintypes.HINSTANCE,
    wintypes.LPVOID,
]
gdi32.GetStockObject.argtypes = [ctypes.c_int]
gdi32.GetStockObject.restype = wintypes.HGDIOBJ
gdi32.StretchDIBits.argtypes = [
    wintypes.HDC,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.POINTER(BitmapInfo),
    wintypes.UINT,
    wintypes.DWORD,
]


def runtime_available(runtime: Literal["d3d11", "d3d12"]) -> bool:
    """探测指定的 Direct3D 运行时.

    Returns:
        能加载系统 DLL 时返回真，不代表已接入交换链。

    """
    try:
        ctypes.WinDLL(runtime)
    except OSError:
        return False
    return True


def gpu_available() -> bool:
    """探测 D3D11 运行时.

    Returns:
        能加载系统 DLL 时返回真，不代表已接入交换链。

    """
    return runtime_available("d3d11")


class WindowPresenter:
    """把 ``Frame`` 画到原生窗口上."""

    name = "window_presenter"

    def __init__(self, title: str = "elink", width: int = 0, height: int = 0) -> None:
        """保存窗口参数并持有原生回调，直到窗口类注销."""
        self.title = title
        self.width = width
        self.height = height
        self._hwnd: int | None = None
        self._instance: int | None = None
        self._class_name = f"elink_render_{id(self)}"
        self._wndproc = _WNDPROC(self._on_message)
        self._message = wintypes.MSG()
        self._frames_rendered = 0

    def open(self) -> None:
        """注册窗口类并创建可见窗口.

        Raises:
            RenderError: 无法取得模块句柄、注册窗口类或创建窗口。

        """
        instance: int | None = kernel32.GetModuleHandleW(None)
        if not instance:
            message = "GetModuleHandleW 失败"
            raise RenderError(message, detail=ctypes.get_last_error())
        window_class = _WNDCLASSEX(
            cbSize=ctypes.sizeof(_WNDCLASSEX),
            style=CS_HREDRAW | CS_VREDRAW,
            lpfnWndProc=ctypes.cast(self._wndproc, ctypes.c_void_p),
            hInstance=instance,
            hbrBackground=gdi32.GetStockObject(COLOR_WINDOW),
            lpszClassName=self._class_name,
        )
        if not user32.RegisterClassExW(ctypes.byref(window_class)):
            message = "RegisterClassExW 失败"
            raise RenderError(message, detail=ctypes.get_last_error())

        self._instance = instance
        with media_resources() as resources:
            resources.callback(self.close)
            self._hwnd = user32.CreateWindowExW(
                0,
                self._class_name,
                self.title,
                WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                100,
                100,
                self.width or 640,
                self.height or 360,
                None,
                None,
                instance,
                None,
            )
            if not self._hwnd:
                message = "CreateWindowExW 失败"
                raise RenderError(message, detail=ctypes.get_last_error())
            user32.ShowWindow(self._hwnd, SW_SHOW)
            resources.pop_all()
        logger.info("渲染窗口就绪: %s (GPU 交换链未接入，当前 GDI 上屏)", self.title)

    def render(self, frame: Frame) -> bool:
        """将 32 位像素帧拉伸到窗口客户区并处理消息.

        Returns:
            已向 GDI 提交帧时返回真。

        Raises:
            RenderError: 窗口未打开、帧格式不兼容或无法取得设备上下文。

        """
        hwnd = self._hwnd
        if hwnd is None:
            message = "渲染器尚未打开"
            raise RenderError(message)
        if frame.pixel_format not in _WINDOW_FORMATS:
            message = f"窗口渲染需要 32 位像素格式，收到 {frame.pixel_format}"
            raise RenderError(message)

        rect = wintypes.RECT()
        user32.GetClientRect(hwnd, ctypes.byref(rect))
        client_width = max(1, rect.right - rect.left)
        client_height = max(1, rect.bottom - rect.top)

        info = BitmapInfo.top_down(frame.width, frame.height)
        device_context: int | None = user32.GetDC(hwnd)
        if not device_context:
            message = "GetDC 失败"
            raise RenderError(message)
        try:
            gdi32.StretchDIBits(
                device_context,
                0,
                0,
                client_width,
                client_height,
                0,
                0,
                frame.width,
                frame.height,
                ctypes.c_char_p(bytes(frame.data)),
                ctypes.byref(info),
                DIB_RGB_COLORS,
                SRCCOPY,
            )
        finally:
            user32.ReleaseDC(hwnd, device_context)

        self._frames_rendered += 1
        self.pump()
        return True

    def pump(self) -> None:
        """抽干消息队列，避免窗口「未响应」."""
        message = ctypes.byref(self._message)
        while user32.PeekMessageW(message, None, 0, 0, PM_REMOVE):
            user32.TranslateMessage(message)
            user32.DispatchMessageW(message)

    def close(self) -> None:
        """先销毁窗口，再注销引用回调的窗口类."""
        with media_resources() as resources:
            if self._instance is not None:
                resources.callback(user32.UnregisterClassW, self._class_name, self._instance)
                self._instance = None
            if self._hwnd is not None:
                resources.callback(user32.DestroyWindow, self._hwnd)
                self._hwnd = None
        logger.info("渲染窗口关闭，共显示 %d 帧", self._frames_rendered)

    def _on_message(self, hwnd: int, message: int, wparam: int, lparam: int) -> int | None:
        if message == WM_DESTROY:
            self._hwnd = None
        result: int | None = user32.DefWindowProcW(hwnd, message, wparam, lparam)
        return result

    def __enter__(self) -> Self:
        """打开原生窗口.

        Returns:
            已就绪的渲染器。

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """退出上下文时关闭窗口."""
        self.close()


class D3D11Renderer(WindowPresenter):
    """D3D11 渲染端（对外契约同窗口渲染，交换链尚未接入）."""

    name = "d3d11"

    @staticmethod
    def available() -> bool:
        """检查系统是否具备 D3D11 运行时.

        Returns:
            系统支持加载 D3D11 时返回真。

        """
        return gpu_available()
