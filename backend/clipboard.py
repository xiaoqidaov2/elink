# Copyright (c) 2026 Elink contributors
"""剪贴板文本桥（Windows 原生实现）.

只同步 **Unicode 文本**，不碰图片、文件、HTML 等格式；进入控制通道前会截断到
64000 字符，避免一次把控制通道塞满。读取使用 ``GetClipboardSequenceNumber``
判断变更，比轮询内容便宜，也能避免自己写回时触发回声。

这个模块不依赖 Qt：后台线程可以直接调用，Linux 目前返回“不可用”，
由界面在非 Windows 上隐藏/禁用同步开关。
"""

from __future__ import annotations

import os
import threading
import time

MAX_CLIPBOARD_CHARS = 64_000
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
_UTF16_UNIT = 2

_lock = threading.Lock()

if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.GetClipboardData.argtypes = [wintypes.UINT]
    _user32.GetClipboardData.restype = wintypes.HANDLE
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.GetClipboardSequenceNumber.argtypes = []
    _user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    _kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalLock.restype = ctypes.c_void_p
    _kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalUnlock.restype = wintypes.BOOL
    _kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    _kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalFree.restype = wintypes.HGLOBAL
    _kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    _kernel32.GlobalSize.restype = ctypes.c_size_t


def available() -> bool:
    """查询本机剪贴板同步支持情况.

    Returns:
        当前平台是否具备原生文本剪贴板实现。

    """
    return os.name == "nt"


def sequence() -> int:
    """读取剪贴板变更序号，无需打开剪贴板.

    Returns:
        系统序号，不可用或查询失败时为零。

    """
    if os.name != "nt":
        return 0
    try:
        return int(_user32.GetClipboardSequenceNumber())
    except OSError:
        return 0


def _open() -> bool:
    if os.name != "nt":
        return False
    for _ in range(3):
        if _user32.OpenClipboard(None):
            return True
        time.sleep(0.01)
    return False


def _read_unicode(handle: int) -> str:
    pointer: int | None = _kernel32.GlobalLock(handle)
    if not pointer:
        return ""
    try:
        size: int = _kernel32.GlobalSize(handle)
        units = min(size // _UTF16_UNIT, MAX_CLIPBOARD_CHARS + 1)
        if not units:
            return ""
        raw = ctypes.string_at(pointer, units * _UTF16_UNIT)
        text = raw.decode("utf-16-le", errors="replace").split("\x00", 1)[0]
        return text[:MAX_CLIPBOARD_CHARS]
    finally:
        _kernel32.GlobalUnlock(handle)


def read_text() -> str:
    """读取剪贴板中的 Unicode 文本.

    Returns:
        截断到同步长度上限的文本，不可用或剪贴板被占用时为空串。

    """
    if os.name != "nt":
        return ""
    with _lock:
        if not _open():
            return ""
        try:
            handle: int | None = _user32.GetClipboardData(CF_UNICODETEXT)
            return _read_unicode(handle) if handle else ""
        except (OSError, ValueError):
            return ""
        finally:
            _user32.CloseClipboard()


def _publish_unicode(value: str) -> bool:
    payload = value.encode("utf-16-le") + b"\x00\x00"
    handle: int | None = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
    if not handle:
        return False
    try:
        pointer: int | None = _kernel32.GlobalLock(handle)
        if not pointer:
            return False
        try:
            ctypes.memmove(pointer, payload, len(payload))
        finally:
            _kernel32.GlobalUnlock(handle)
        if not _user32.EmptyClipboard() or not _user32.SetClipboardData(CF_UNICODETEXT, handle):
            return False
        handle = None  # SetClipboardData 成功后由 Windows 释放。
        return True
    finally:
        if handle:
            _kernel32.GlobalFree(handle)


def write_text(value: object) -> bool:
    """仅接受非空字符串，用 Unicode 文本替换剪贴板内容.

    Returns:
        文本是否已交由系统剪贴板管理。

    """
    if os.name != "nt" or not isinstance(value, str) or not value:
        return False
    with _lock:
        if not _open():
            return False
        try:
            return _publish_unicode(value[:MAX_CLIPBOARD_CHARS])
        except (OSError, ValueError):
            return False
        finally:
            _user32.CloseClipboard()
