# Copyright (c) 2026 Elink contributors
"""Windows Raw Input mouse deltas and DPI-aware cursor confinement."""

from __future__ import annotations

import ctypes as c
import math
import os
from ctypes import wintypes as w

_WM_INPUT = 0xFF
_RID_INPUT = 0x10000003
_UINT_ERROR = 0xFFFFFFFF
_MAX_RAW_BYTES = 65536


class _RawInputDevice(c.Structure):
    page: int
    usage: int
    flags: int
    target: int | None

    _fields_ = [("page", w.USHORT), ("usage", w.USHORT), ("flags", w.DWORD), ("target", w.HWND)]


class _RawInputHeader(c.Structure):
    kind: int
    size: int
    device: int | None
    wparam: int

    _fields_ = [("kind", w.DWORD), ("size", w.DWORD), ("device", w.HANDLE), ("wparam", w.WPARAM)]


class _RawMouse(c.Structure):
    flags: int
    buttons: int
    data: int
    reserved: int
    raw_buttons: int
    x: int
    y: int
    extra: int

    _fields_ = [
        ("flags", w.USHORT),
        ("buttons", w.USHORT),
        ("data", w.USHORT),
        ("reserved", w.USHORT),
        ("raw_buttons", w.ULONG),
        ("x", w.LONG),
        ("y", w.LONG),
        ("extra", w.ULONG),
    ]


class _RawInput(c.Structure):
    header: _RawInputHeader
    mouse: _RawMouse

    _fields_ = [("header", _RawInputHeader), ("mouse", _RawMouse)]


class CursorConfinement:
    """Track the native cursor rectangle owned by the current preview."""

    def __init__(self) -> None:
        """Bind the cursor API only on Windows."""
        self._bounds: tuple[int, int, int, int] | None = None
        self._user: c.WinDLL | None = None
        if os.name == "nt":
            user = c.WinDLL("user32", use_last_error=True)
            rect = c.POINTER(w.RECT)
            user.GetClientRect.argtypes, user.GetClientRect.restype = [w.HWND, rect], w.BOOL
            user.ClientToScreen.argtypes = [w.HWND, c.POINTER(w.POINT)]
            user.ClientToScreen.restype = w.BOOL
            user.ClipCursor.argtypes, user.ClipCursor.restype = [rect], w.BOOL
            user.GetClipCursor.argtypes, user.GetClipCursor.restype = [rect], w.BOOL
            self._user = user

    def confine(self, hwnd: int, bounds: tuple[int, int, int, int], size: tuple[int, int]) -> None:
        """Map the logical preview rectangle to desktop pixels and clip the cursor.

        Raises:
            WinError: The native window or cursor operation failed.

        """
        if self._user is None:
            return
        client, origin = w.RECT(), w.POINT()
        if not self._user.GetClientRect(hwnd, c.byref(client)) or not self._user.ClientToScreen(
            hwnd,
            c.byref(origin),
        ):
            raise c.WinError(c.get_last_error())
        x, y, width, height = bounds
        if width <= 0 or height <= 0:
            self.release()
            return
        sx, sy = client.right / max(1, size[0]), client.bottom / max(1, size[1])
        rect = w.RECT(
            origin.x + math.floor(x * sx),
            origin.y + math.floor(y * sy),
            origin.x + math.ceil((x + width) * sx),
            origin.y + math.ceil((y + height) * sy),
        )
        if not self._user.ClipCursor(c.byref(rect)):
            raise c.WinError(c.get_last_error())
        actual = w.RECT()
        if not self._user.GetClipCursor(c.byref(actual)):
            error = c.get_last_error()
            self._user.ClipCursor(None)
            self._bounds = None
            raise c.WinError(error)
        self._bounds = (actual.left, actual.top, actual.right, actual.bottom)

    def release(self) -> None:
        """Release the clip only if another window has not replaced it."""
        if self._user is not None and self._bounds is not None:
            rect = w.RECT()
            if (
                self._user.GetClipCursor(c.byref(rect))
                and (rect.left, rect.top, rect.right, rect.bottom) == self._bounds
            ):
                self._user.ClipCursor(None)
            self._bounds = None


class RawMouseInput:
    """Read relative mouse motion for a registered Windows target."""

    def __init__(self) -> None:
        """Start without a registered target."""
        self.active = False
        self._user: c.WinDLL | None = None

    def start(self, hwnd: int) -> bool:
        """Register the target window for raw mouse input.

        Returns:
            Whether a valid Windows target is registered.

        Raises:
            WinError: The raw input registration failed.

        """
        if os.name != "nt" or not hwnd:
            return False
        if self.active:
            return True
        user = c.WinDLL("user32", use_last_error=True)
        user.RegisterRawInputDevices.argtypes = [c.POINTER(_RawInputDevice), w.UINT, w.UINT]
        user.RegisterRawInputDevices.restype = w.BOOL
        user.GetRawInputData.argtypes = [
            w.HANDLE,
            w.UINT,
            c.c_void_p,
            c.POINTER(w.UINT),
            w.UINT,
        ]
        user.GetRawInputData.restype = w.UINT
        device = _RawInputDevice(1, 2, 0x100, hwnd)
        if not user.RegisterRawInputDevices(c.byref(device), 1, c.sizeof(device)):
            raise c.WinError(c.get_last_error())
        self._user = user
        self.active = True
        return True

    def stop(self) -> None:
        """Remove the registration and drop the native API reference."""
        if self._user is not None:
            device = _RawInputDevice(1, 2, 1, None)
            self._user.RegisterRawInputDevices(c.byref(device), 1, c.sizeof(device))
            self._user = None
        self.active = False

    @staticmethod
    def _relative_delta(raw: _RawInput) -> tuple[int, int] | None:
        if raw.header.kind != 0 or raw.mouse.flags & 1:
            return None
        return raw.mouse.x, raw.mouse.y

    def delta(self, message: int | None) -> tuple[int, int] | None:
        """Decode a native window message while the target is registered.

        Returns:
            Signed relative motion, or None for unrelated or invalid input.

        """
        user = self._user
        if user is None or message is None:
            return None
        msg = c.cast(int(message), c.POINTER(w.MSG)).contents
        if msg.message != _WM_INPUT:
            return None
        size = w.UINT()
        header_size = c.sizeof(_RawInputHeader)
        handle = w.HANDLE(msg.lParam)
        status: int = user.GetRawInputData(handle, _RID_INPUT, None, c.byref(size), header_size)
        if status == _UINT_ERROR:
            return None
        minimum = c.sizeof(_RawInput)
        if not minimum <= size.value <= _MAX_RAW_BYTES:
            return None
        buffer = (c.c_ubyte * size.value)()
        result: int = user.GetRawInputData(handle, _RID_INPUT, buffer, c.byref(size), header_size)
        if result == _UINT_ERROR or result < minimum:
            return None
        return self._relative_delta(c.cast(buffer, c.POINTER(_RawInput)).contents)
