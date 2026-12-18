"""Native Windows multi-touch injection with a truthful mouse fallback."""

from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

from backend.control_channel import protocol
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger

logger = get_logger(__name__)

PT_TOUCH = 2
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_CANCELED = 0x00008000
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000
TOUCH_MASK_CONTACTAREA = 0x0001
TOUCH_MASK_PRESSURE = 0x0004
TOUCH_FEEDBACK_DEFAULT = 0x1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


class TouchInjectionError(ElinkError):
    code = ErrorCode.IO


class _POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class _POINTER_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerType", wintypes.DWORD),
        ("pointerId", wintypes.UINT),
        ("frameId", wintypes.UINT),
        ("pointerFlags", wintypes.DWORD),
        ("sourceDevice", wintypes.HANDLE),
        ("hwndTarget", wintypes.HWND),
        ("ptPixelLocation", _POINT),
        ("ptHimetricLocation", _POINT),
        ("ptPixelLocationRaw", _POINT),
        ("ptHimetricLocationRaw", _POINT),
        ("dwTime", wintypes.DWORD),
        ("historyCount", wintypes.UINT),
        ("InputData", wintypes.LONG),
        ("dwKeyStates", wintypes.DWORD),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", wintypes.DWORD),
    ]


class _POINTER_TOUCH_INFO(ctypes.Structure):
    _fields_ = [
        ("pointerInfo", _POINTER_INFO),
        ("touchFlags", wintypes.DWORD),
        ("touchMask", wintypes.DWORD),
        ("rcContact", _RECT),
        ("rcContactRaw", _RECT),
        ("orientation", wintypes.UINT),
        ("pressure", wintypes.UINT),
    ]


def _load_user32():
    if not hasattr(ctypes, "WinDLL"):
        return None
    api = ctypes.WinDLL("user32", use_last_error=True)
    if not hasattr(api, "InitializeTouchInjection") or not hasattr(api, "InjectTouchInput"):
        return None
    api.InitializeTouchInjection.argtypes = [wintypes.UINT, wintypes.DWORD]
    api.InitializeTouchInjection.restype = wintypes.BOOL
    api.InjectTouchInput.argtypes = [wintypes.UINT, ctypes.POINTER(_POINTER_TOUCH_INFO)]
    api.InjectTouchInput.restype = wintypes.BOOL
    api.GetSystemMetrics.argtypes = [ctypes.c_int]
    api.GetSystemMetrics.restype = ctypes.c_int
    return api


user32 = _load_user32()


class NativeTouchInjector:
    """Inject complete frames of normalized contacts into the Windows desktop."""

    backend = "windows-touch"

    def __init__(self, region: tuple[int, int, int, int] | None = None, api=None) -> None:
        self.region = region
        self.api = user32 if api is None else api
        self.active: dict[int, tuple[int, int]] = {}
        if self.api is None:
            self.available = False
        else:
            try:
                self.available = bool(self.api.InitializeTouchInjection(10, TOUCH_FEEDBACK_DEFAULT))
            except (AttributeError, OSError):
                self.available = False
        if not self.available:
            logger.info("Windows 原生触控注入不可用，将使用鼠标兼容路径")

    def inject(self, event: protocol.InputEvent) -> bool:
        contacts = event.extra.get("contacts")
        if not self.available or not isinstance(contacts, list) or not 1 <= len(contacts) <= 10:
            return False
        seen: set[int] = set()
        items = (_POINTER_TOUCH_INFO * len(contacts))()
        next_active = self.active.copy()
        for index, contact in enumerate(contacts):
            if not isinstance(contact, dict):
                return False
            identifier, phase = contact.get("id"), contact.get("phase")
            if type(identifier) is not int or not 0 <= identifier <= 31 or identifier in seen:
                return False
            seen.add(identifier)
            try:
                point = self._screen_point(contact.get("x"), contact.get("y"))
            except (TypeError, ValueError, TouchInjectionError):
                return False
            previous = self.active.get(identifier)
            if phase == "down":
                if previous is not None:
                    return False
                # Windows rejects NEW and nonzero raw fields on injected contacts (error 87).
                flags = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_DOWN
                next_active[identifier] = point
            elif phase == "move":
                if previous is None:
                    return False
                flags = POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_UPDATE
                next_active[identifier] = point
            elif phase in {"up", "cancel"}:
                if previous is None or point != previous:
                    return False
                flags = POINTER_FLAG_UP
                if phase == "cancel":
                    flags |= POINTER_FLAG_CANCELED
                next_active.pop(identifier, None)
            else:
                return False
            info = _POINTER_INFO()
            info.pointerType = PT_TOUCH
            info.pointerId = identifier + 1
            info.pointerFlags = flags
            info.ptPixelLocation = _POINT(*point)
            items[index].pointerInfo = info
            items[index].touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_PRESSURE
            rect = _RECT(point[0] - 2, point[1] - 2, point[0] + 2, point[1] + 2)
            items[index].rcContact = rect
            items[index].pressure = 512
        # Every still-active contact must appear in each injected frame.
        if set(next_active) - seen:
            return False
        if not self._submit(items):
            self.close()
            self.available = False
            logger.warning("触控注入失败，通知主控切换至屏幕触控")
            return False
        self.active = next_active
        return True

    def _screen_point(self, x, y) -> tuple[int, int]:
        if type(x) is not int or type(y) is not int or not 0 <= x <= 65535 or not 0 <= y <= 65535:
            raise TouchInjectionError("触控坐标越界")
        left, top, width, height = self.region or (
            self.api.GetSystemMetrics(SM_XVIRTUALSCREEN),
            self.api.GetSystemMetrics(SM_YVIRTUALSCREEN),
            self.api.GetSystemMetrics(SM_CXVIRTUALSCREEN),
            self.api.GetSystemMetrics(SM_CYVIRTUALSCREEN),
        )
        if width <= 0 or height <= 0:
            raise TouchInjectionError("无法读取有效桌面尺寸")
        return (
            left + round(x * (width - 1) / 65535),
            top + round(y * (height - 1) / 65535),
        )

    def _submit(self, items) -> bool:
        # ERROR_NOT_READY: implicit timestamps may collide in the same time slot.
        for attempt in range(3):
            if self.api.InjectTouchInput(len(items), items):
                return True
            error = getattr(ctypes, "get_last_error", lambda: 0)()
            if error != 21 or attempt == 2:
                logger.warning("InjectTouchInput 失败，WinError=%d，触点数=%d", error, len(items))
                break
            time.sleep(0.001)
        return False

    def close(self) -> None:
        if not self.active:
            return
        items = (_POINTER_TOUCH_INFO * len(self.active))()
        for item, (identifier, point) in zip(items, self.active.items(), strict=True):
            info = item.pointerInfo
            info.pointerType = PT_TOUCH
            info.pointerId = identifier + 1
            info.pointerFlags = POINTER_FLAG_CANCELED | POINTER_FLAG_UP
            info.ptPixelLocation = _POINT(*point)
        if self._submit(items):
            self.active.clear()
