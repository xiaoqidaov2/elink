# Copyright (c) 2026 Elink contributors
"""Windows 输入注入（``SendInput``）.

要点：

- 鼠标绝对定位要求把屏幕像素换算到 0~65535 的归一化坐标（``MOUSEEVENTF_ABSOLUTE``），
  并且默认是「虚拟桌面」坐标系，多屏时要用 ``MOUSEEVENTF_VIRTUALDESK``；
- 注入的事件会被低级钩子看到，所以必须带 ``LLKHF_INJECTED`` 标记，
  采集侧据此过滤，避免自己捕获自己的回放形成回环；
- 键盘注入用扫描码（``KEYEVENTF_SCANCODE``）更可靠：某些游戏只认扫描码，
  而远程控制场景经常包含游戏窗口。
"""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from backend.control_channel import protocol
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger

logger = get_logger(__name__)

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_SCANCODE = 0x0008
VK_PACKET = 0xE7

_BUTTON_FLAGS = {
    (1, True): MOUSEEVENTF_LEFTDOWN,
    (1, False): MOUSEEVENTF_LEFTUP,
    (2, True): MOUSEEVENTF_RIGHTDOWN,
    (2, False): MOUSEEVENTF_RIGHTUP,
    (3, True): MOUSEEVENTF_MIDDLEDOWN,
    (3, False): MOUSEEVENTF_MIDDLEUP,
}

user32 = ctypes.WinDLL("user32", use_last_error=True)


class _MOUSEINPUT(ctypes.Structure):
    dx: int
    dy: int
    time: int

    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    mi: _MOUSEINPUT
    ki: _KEYBDINPUT
    hi: _HARDWAREINPUT

    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    type: int
    union: _INPUTUNION

    _fields_ = [("type", wintypes.DWORD), ("union", _INPUTUNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetPhysicalCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetPhysicalCursorPos.restype = wintypes.BOOL
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


class InjectionError(ElinkError):
    """Windows 未能写入指定数量的输入事件."""

    code = ErrorCode.IO


class SendInputInjector:
    """把 ``InputEvent`` 注入系统."""

    backend = "sendinput"

    def __init__(
        self,
        *,
        use_scan_codes: bool = True,
        region: tuple[int, int, int, int] | None = None,
    ) -> None:
        """设置键盘扫描码策略与归一化坐标对应的屏幕区域."""
        self.use_scan_codes = use_scan_codes
        self.region = region
        self.injected = 0
        self._motion_sample = None
        self._touch_injector = None
        self._touch_checked = False

    def touch_available(self) -> bool:
        """检查本机是否支持原生触控注入."""
        if not self._touch_checked:
            self._touch_checked = True
            try:
                from .touch_inject import NativeTouchInjector

                self._touch_injector = NativeTouchInjector(region=self.region)
            except (AttributeError, OSError):
                return False
        return self._touch_injector is not None and self._touch_injector.available

    # ---- 对外接口 ----
    def inject(self, event: protocol.InputEvent) -> bool:
        """按事件类型选择输入处理方法.

        Returns:
            事件是否已处理。

        """
        match event.event_type:
            case protocol.EventType.TOUCH:
                handler = self._touch
            case protocol.EventType.MOUSE_MOVE:
                handler = self._mouse_move
            case protocol.EventType.MOUSE_BUTTON:
                handler = self._mouse_button
            case protocol.EventType.MOUSE_WHEEL:
                handler = self._mouse_wheel
            case protocol.EventType.KEY:
                handler = self._key
            case protocol.EventType.TEXT:
                handler = self._text
            case protocol.EventType.CONTROL:
                handler = self._control
            case _:
                logger.debug("忽略不支持的注入类型: %s", event.event_type)
                return False
        return bool(handler(event))

    def close(self) -> None:
        """结束注入会话；SendInput 不持有设备句柄."""
        if self._touch_injector is not None:
            self._touch_injector.close()

    def _touch(self, event: protocol.InputEvent) -> bool:
        # Never replay a failed native gesture as an unexpected mouse click.
        if self.touch_available() and self._touch_injector.inject(event):
            self.injected += 1
            return True
        return False

    # ---- 鼠标 ----
    def _mouse_move(self, event: protocol.InputEvent) -> bool:
        mode = event.extra.get("coordinates", "pixels")
        if mode == "relative":
            self._motion_sample = None
            return self._send_mouse(flags=MOUSEEVENTF_MOVE, data=0, dx=event.x, dy=event.y)
        if mode == "normalized":
            region = self.region or (0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))
            x, y, width, height = region
            target = (
                x + round(event.x * max(0, width - 1) / 65535),
                y + round(event.y * max(0, height - 1) / 65535),
            )
            sent = self._absolute_move(*target)
            epoch = event.extra.get("epoch")
            if sent and type(epoch) is int:
                self._observe_motion(epoch, target)
            return sent
        return self._absolute_move(event.x, event.y)

    def _observe_motion(self, epoch: int, target: tuple[int, int]) -> None:
        # SendInput 成功只表示已入队。低频对比连续采样，不等光标到位，不重发输入。
        now = time.monotonic()
        previous = self._motion_sample
        if previous and previous[0] == epoch and now - previous[1] < 0.1:
            return
        point = wintypes.POINT()
        if not user32.GetPhysicalCursorPos(ctypes.byref(point)):
            self._motion_sample = epoch, now, target, None, 0
            return
        position = point.x, point.y
        stationary = 0
        if previous:
            last_epoch, when, requested, observed, count = previous
            if (
                last_epoch == epoch
                and now - when <= 0.35
                and target != requested
                and position == observed
            ):
                stationary = count + 1
                if stationary == 5:
                    logger.warning("连续移动已入队但系统指针位置未变 epoch=%d", epoch)
        self._motion_sample = epoch, now, target, position, stationary

    def _mouse_button(self, event: protocol.InputEvent) -> bool:
        flags = _BUTTON_FLAGS.get((event.button, event.pressed))
        if flags is None:
            return False

        # 先移动到目标点，避免「在旧位置点击」——这是远程控制里最常见的错位
        if not event.extra.get("positioned") and not self._absolute_move(event.x, event.y):
            return False
        return self._send_mouse(flags=flags, data=0)

    def _mouse_wheel(self, event: protocol.InputEvent) -> bool:
        return self._send_mouse(flags=MOUSEEVENTF_WHEEL, data=event.delta & 0xFFFFFFFF)

    def _absolute_move(self, x: int, y: int) -> bool:
        screen_x: int = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        screen_y: int = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        screen_w: int = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        screen_h: int = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)

        normalized_x = int((x - screen_x) * 65535 / max(1, screen_w - 1))
        normalized_y = int((y - screen_y) * 65535 / max(1, screen_h - 1))
        dx = max(0, min(65535, normalized_x))
        dy = max(0, min(65535, normalized_y))

        return self._send_mouse(
            flags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            data=0,
            dx=dx,
            dy=dy,
        )

    def _send_mouse(self, *, flags: int, data: int, dx: int = 0, dy: int = 0) -> bool:
        item = _INPUT()
        item.type = INPUT_MOUSE
        item.union.mi = _MOUSEINPUT(
            dx=dx,
            dy=dy,
            mouseData=data,
            dwFlags=flags,
            time=0,
            dwExtraInfo=0,
        )
        return self._send(item)

    # ---- 键盘 ----
    def _key(self, event: protocol.InputEvent) -> bool:
        flags = 0
        scan = 0
        vk = 0

        if self.use_scan_codes and event.scan_code:
            scan = event.scan_code & 0xFF
            flags |= KEYEVENTF_SCANCODE
        else:
            vk = event.key_code & 0xFF

        if event.extra.get("extended"):
            flags |= KEYEVENTF_EXTENDEDKEY
        if not event.pressed:
            flags |= KEYEVENTF_KEYUP

        item = _INPUT()
        item.type = INPUT_KEYBOARD
        item.union.ki = _KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
        return self._send(item)

    def _text(self, event: protocol.InputEvent) -> bool:
        """按字符逐个注入：非 ASCII 用 ``SendInput`` 的 VK_PACKET 通道.

        Returns:
            所有字符的按下与释放是否都成功。

        """
        success = True
        units = event.text.encode("utf-16-le")
        for offset in range(0, len(units), 2):
            # KEYEVENTF_UNICODE：wScan 直接放 UTF-16 码元，绕开键盘布局，
            # 这样中文/表情也能输入（VK 通道只能表达按键，不能表达字符）
            for flags in (KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP):
                item = _INPUT()
                item.type = INPUT_KEYBOARD
                item.union.ki = _KEYBDINPUT(
                    wVk=0,
                    wScan=int.from_bytes(units[offset : offset + 2], "little"),
                    dwFlags=flags,
                    time=0,
                    dwExtraInfo=0,
                )
                success = self._send(item) and success
            time.sleep(0.001)
        return success

    @staticmethod
    def _control(event: protocol.InputEvent) -> bool:
        action = event.extra.get("action", "")
        if action == "screenshot_pause":
            time.sleep(0.1)
            return True
        logger.debug("忽略未知控制注入: %s", action)
        return False

    def _send(self, item: _INPUT, count: int = 1) -> bool:
        sent: int = user32.SendInput(count, ctypes.byref(item), ctypes.sizeof(_INPUT))
        if sent != count:
            message = "Windows 输入注入失败"
            flags: int = (
                item.union.mi.dwFlags if item.type == INPUT_MOUSE else item.union.ki.dwFlags
            )
            raise InjectionError(
                message,
                detail={
                    "stage": "SendInput",
                    "sent": sent,
                    "expected": count,
                    "win32": ctypes.get_last_error(),
                    "input_type": item.type,
                    "flags": flags,
                },
            )
        self.injected += count
        return True
