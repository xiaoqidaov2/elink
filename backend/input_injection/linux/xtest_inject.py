# Copyright (c) 2026 Elink contributors
"""Linux X11 键鼠注入，通过 XTest 扩展发送受控输入."""

from __future__ import annotations

import ctypes
import ctypes.util
import os
from typing import Self

from backend.control_channel import protocol
from backend.errors.base import ElinkError, ErrorCode
from backend.platform import native_x11

_WHEEL_STEP = 120


class InjectionError(ElinkError):
    """The X server cannot deliver an authorized event."""

    code = ErrorCode.IO


# Control-channel key codes are Windows virtual-key values. Translate common
# desktop keys to X keysyms so Windows and Linux controllers share the protocol.
_VK_KEYSYM = {
    0x08: 0xFF08,
    0x09: 0xFF09,
    0x0D: 0xFF0D,
    0x1B: 0xFF1B,
    0x20: 0x20,
    0x21: 0xFF55,
    0x22: 0xFF56,
    0x23: 0xFF57,
    0x24: 0xFF50,
    0x25: 0xFF51,
    0x26: 0xFF52,
    0x27: 0xFF53,
    0x28: 0xFF54,
    0x2D: 0xFF63,
    0x2E: 0xFFFF,
    0x10: 0xFFE1,
    0x11: 0xFFE3,
    0x12: 0xFFE9,
    0x5B: 0xFFEB,
    0x5C: 0xFFEC,
    0x5D: 0xFF67,
    0xA0: 0xFFE1,
    0xA1: 0xFFE2,
    0xA2: 0xFFE3,
    0xA3: 0xFFE4,
    0xA4: 0xFFE9,
    0xA5: 0xFFEA,
    0x14: 0xFFE5,
    0x90: 0xFF7F,
    186: 59,
    187: 61,
    188: 44,
    189: 45,
    190: 46,
    191: 47,
    192: 96,
    219: 91,
    220: 92,
    221: 93,
    222: 39,
}
_VK_KEYSYM.update({0x70 + i: 0xFFBE + i for i in range(12)})
_VK_KEYSYM.update({0x60 + i: 0xFFB0 + i for i in range(10)})
_MOUSE_BUTTON = {1: 1, 2: 3, 3: 2}  # protocol left/right/middle -> X buttons


def key_sym(vk: int) -> int:
    """Translate a protocol virtual key for XTest and the desktop portal.

    Returns:
        The X11 keysym, or zero for a key without a known mapping.

    """
    if ord("A") <= vk <= ord("Z"):
        return vk + 0x20  # lowercase keysym; Shift is delivered independently
    if ord("0") <= vk <= ord("9"):
        return vk
    return _VK_KEYSYM.get(vk, 0)


def _key_sym(vk: int) -> int:
    """Backward-compatible alias for the shared keysym translation."""
    return key_sym(vk)


def _absolute_position(
    x: int,
    y: int,
    coordinates: str,
    region: tuple[int, int, int, int],
    current: tuple[int, int],
    screen: tuple[int, int],
) -> tuple[int, int]:
    """Map a protocol pointer position into clamped screen pixels."""
    ox, oy, width, height = region
    sw, sh = screen
    if coordinates == "normalized":
        x = ox + round(x * max(0, width - 1) / 65535)
        y = oy + round(y * max(0, height - 1) / 65535)
    elif coordinates == "relative":
        x, y = current[0] + x, current[1] + y
    return max(0, min(sw - 1, x)), max(0, min(sh - 1, y))


class XTestInjector:
    """X11 下的键鼠注入。只连接当前 DISPLAY，不提权或访问 /dev/input."""

    backend = "xtest"

    def __init__(self, display: str = "", region: tuple[int, int, int, int] | None = None) -> None:
        """Save the selected display and defer opening X11 until requested."""
        self.display_name = display or os.environ.get("DISPLAY", "")
        self.region = region
        self._wheel = 0
        self._display: int | None = None
        self._x11: ctypes.CDLL
        self._xtst: ctypes.CDLL
        self._screen: tuple[int, int] = (1920, 1080)
        self._position = (0, 0)
        self._held_keys: set[int] = set()
        self._held_buttons: set[int] = set()
        self.injected = 0

    def open(self) -> None:
        """Open the current X11 display once and verify XTest support.

        Raises:
            InjectionError: X11 or the required input extension is unavailable.
            OSError: A native library or display cannot be accessed.
            ArgumentError: A native call rejected its arguments.

        """
        if self._display is not None:
            return
        if not native_x11() or self.display_name != os.environ.get("DISPLAY"):
            reason = (
                "Linux 被控当前仅支持原生 X11 会话；Wayland/XWayland/会话未知时不启用 XTest 控制"
            )
            raise InjectionError(reason)
        if not self.display_name:
            reason = "未设置 DISPLAY，无法连接 X11 桌面"
            raise InjectionError(reason)
        x11_path, xtst_path = ctypes.util.find_library("X11"), ctypes.util.find_library("Xtst")
        if not x11_path or not xtst_path:
            reason = "缺少 X11/XTest 运行库"
            raise InjectionError(reason)
        self._x11, self._xtst = ctypes.CDLL(x11_path), ctypes.CDLL(xtst_path)
        self._x11.XOpenDisplay.restype = ctypes.c_void_p
        self._x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self._x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
        self._x11.XFlush.argtypes = [ctypes.c_void_p]
        self._x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._x11.XDisplayWidth.restype = ctypes.c_int
        self._x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self._x11.XDisplayHeight.restype = ctypes.c_int
        self._x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._x11.XKeysymToKeycode.restype = ctypes.c_ubyte
        self._xtst.XTestQueryExtension.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_int),
        ]
        self._xtst.XTestQueryExtension.restype = ctypes.c_int
        self._xtst.XTestFakeButtonEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self._xtst.XTestFakeKeyEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        self._xtst.XTestFakeMotionEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_ulong,
        ]
        display: int | None = self._x11.XOpenDisplay(self.display_name.encode())
        if not display:
            reason = f"无法打开 X display: {self.display_name}"
            raise InjectionError(reason)
        try:
            self._screen = self._screen_size(display)
        except (InjectionError, OSError, ctypes.ArgumentError):
            self._x11.XCloseDisplay(display)
            raise
        self._display = display
        x, y, width, height = self.region or (0, 0, self._screen[0], self._screen[1])
        self.region = (x, y, min(width, self._screen[0]), min(height, self._screen[1]))
        self._position = (x, y)

    def _screen_size(self, display: int) -> tuple[int, int]:
        event_base, error_base, major, minor = (ctypes.c_int() for _ in range(4))
        if not self._xtst.XTestQueryExtension(
            display,
            ctypes.byref(event_base),
            ctypes.byref(error_base),
            ctypes.byref(major),
            ctypes.byref(minor),
        ):
            reason = "当前 X11 服务未启用 XTest 扩展"
            raise InjectionError(reason)
        return (
            max(1, self._x11.XDisplayWidth(display, 0)),
            max(1, self._x11.XDisplayHeight(display, 0)),
        )

    def close(self) -> None:
        """Release held buttons and keys before disconnecting from X11."""
        if self._display is None:
            return
        try:
            for keycode in self._held_keys:
                self._xtst.XTestFakeKeyEvent(self._display, keycode, 0, 0)
            for button in self._held_buttons:
                self._xtst.XTestFakeButtonEvent(self._display, button, 0, 0)
            self._x11.XFlush(self._display)
        finally:
            self._held_keys.clear()
            self._held_buttons.clear()
            self._x11.XCloseDisplay(self._display)
            self._display = None

    def inject(self, event: protocol.InputEvent) -> bool:
        """Deliver one supported event to the authorized X11 display.

        Returns:
            False for unsupported buttons, keys or event types.

        Raises:
            InjectionError: The display has not been opened.

        """
        if self._display is None:
            reason = "XTest 未初始化"
            raise InjectionError(reason)
        kind = event.event_type
        if kind == protocol.EventType.MOUSE_MOVE:
            self._move_to_event(event)
        elif kind == protocol.EventType.MOUSE_BUTTON:
            button = _MOUSE_BUTTON.get(event.button)
            if button is None:
                return False
            if not event.extra.get("positioned"):
                self._move_to_event(event)
            self._button(button, pressed=event.pressed)
        elif kind == protocol.EventType.MOUSE_WHEEL:
            self._scroll(event.delta)
        elif kind == protocol.EventType.KEY:
            if not self._key(event):
                return False
        else:
            return False
        self._x11.XFlush(self._display)
        self.injected += 1
        return True

    def _button(self, button: int, *, pressed: bool) -> None:
        if not self._xtst.XTestFakeButtonEvent(self._display, button, int(pressed), 0):
            reason = "XTest 鼠标按键发送失败"
            if button in {4, 5}:
                reason = "XTest 滚轮发送失败" if pressed else "XTest 滚轮释放失败"
            raise InjectionError(reason)
        (self._held_buttons.add if pressed else self._held_buttons.discard)(button)

    def _scroll(self, delta: int) -> None:
        self._wheel += delta
        steps = int(self._wheel / _WHEEL_STEP)
        self._wheel -= steps * _WHEEL_STEP
        button = 4 if steps > 0 else 5
        for _ in range(min(100, abs(steps))):
            self._button(button, pressed=True)
            self._button(button, pressed=False)

    def _key(self, event: protocol.InputEvent) -> bool:
        keysym = key_sym(event.key_code)
        if not keysym:
            return False
        keycode = int(self._x11.XKeysymToKeycode(self._display, keysym))
        if not keycode:
            return False
        if not self._xtst.XTestFakeKeyEvent(self._display, keycode, int(event.pressed), 0):
            reason = "XTest 键盘按键发送失败"
            raise InjectionError(reason)
        (self._held_keys.add if event.pressed else self._held_keys.discard)(keycode)
        return True

    def _move_to_event(self, event: protocol.InputEvent) -> None:
        mode = event.extra.get("coordinates", "pixels")
        sw, sh = self._screen
        x, y = _absolute_position(
            event.x, event.y, mode, self.region or (0, 0, sw, sh), self._position, self._screen
        )
        if not self._xtst.XTestFakeMotionEvent(self._display, 0, x, y, 0):
            reason = "XTest 鼠标移动失败"
            raise InjectionError(reason)
        self._position = (x, y)

    def __enter__(self) -> Self:
        """Open the XTest connection.

        Returns:
            This injector, ready to accept events until the context exits.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Release inputs before closing the display."""
        self.close()
