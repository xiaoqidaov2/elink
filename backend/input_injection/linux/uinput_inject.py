# Copyright (c) 2026 Elink contributors
"""Linux 输入注入（``/dev/uinput`` 虚拟设备）.

做法：创建一台虚拟键鼠设备（``uinput``），把 ``input_event`` 写进去，
内核就会像真实设备一样把事件分发给当前合成器/应用。这是 Wayland 下唯一
不依赖合成器接口的通用注入方式。

权限：需要 ``/dev/uinput`` 可写（``sudo usermod -aG input`` 或 udev 规则），
否则注入会失败——这是设计上的安全边界，不应该绕过。
"""

from __future__ import annotations

import os
import struct
import time
from contextlib import ExitStack
from importlib import import_module
from typing import TYPE_CHECKING, Self

from backend.control_channel import protocol
from backend.errors.base import ElinkError, ErrorCode
from backend.errors.permission import PermissionDeniedError
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    _Ioctl = Callable[[int, int, int], int]

logger = get_logger(__name__)

UINPUT_PATH = "/dev/uinput"

EV_SYN = 0x00
EV_KEY = 0x01
EV_REL = 0x02
SYN_REPORT = 0

REL_X = 0x00
REL_Y = 0x01
REL_WHEEL = 0x08
BTN_LEFT = 0x110
BTN_RIGHT = 0x111
BTN_MIDDLE = 0x112

UI_SET_EVBIT = 0x40045564
UI_SET_KEYBIT = 0x40045565
UI_SET_RELBIT = 0x40045566
UI_DEV_CREATE = 0x5501
UI_DEV_DESTROY = 0x5502

EVENT_STRUCT = struct.Struct("llHHi")
# uinput_user_dev: name, input_id, ff_effects_max, four zeroed arrays of 64 int32s.
_USER_DEV = struct.Struct("=80sHHHHI1024x")
_BUTTONS = {1: BTN_LEFT, 2: BTN_RIGHT, 3: BTN_MIDDLE}
_WHEEL_STEP = 120


class InjectionError(ElinkError):
    """The virtual device is unavailable or did not accept a complete record."""

    code = ErrorCode.IO


class UinputInjector:
    """Send relative pointer events to an explicitly authorized Linux device."""

    backend = "uinput"

    def __init__(self, device_name: str = "elink-virtual-input") -> None:
        """Delay opening the device until a session actually needs it."""
        self.device_name = device_name
        self._device: tuple[int, _Ioctl] | None = None
        self._wheel = 0
        self.injected = 0

    def open(self) -> None:
        """Publish the device only after all setup writes and ioctls succeed.

        Raises:
            InjectionError: The platform or device is unavailable.
            PermissionDeniedError: The operating system refused access.

        """
        if self._device is not None:
            return
        try:
            ioctl: _Ioctl = import_module("fcntl").ioctl
        except ImportError as exc:
            reason = "uinput 只支持 Linux"
            raise InjectionError(reason) from exc
        try:
            fd = os.open(UINPUT_PATH, os.O_WRONLY | getattr(os, "O_NONBLOCK", 0))
        except PermissionError as exc:
            reason = f"无权写入 {UINPUT_PATH}"
            raise PermissionDeniedError(reason, detail="请检查系统设备权限") from exc
        except OSError as exc:
            reason = f"无法打开 {UINPUT_PATH}"
            raise InjectionError(reason, detail=str(exc)) from exc

        with ExitStack() as rollback:
            rollback.callback(os.close, fd)
            ioctl(fd, UI_SET_EVBIT, EV_KEY)
            ioctl(fd, UI_SET_EVBIT, EV_REL)
            for code in _BUTTONS.values():
                ioctl(fd, UI_SET_KEYBIT, code)
            for code in (REL_X, REL_Y, REL_WHEEL):
                ioctl(fd, UI_SET_RELBIT, code)
            name = self.device_name.encode()[:79]
            _write(fd, _USER_DEV.pack(name, 0x03, 0x1234, 0x5678, 1, 0))
            ioctl(fd, UI_DEV_CREATE, 0)
            time.sleep(0.1)  # Wait for the udev node before sending the first event.
            self._device = fd, ioctl
            rollback.pop_all()
        logger.info("uinput 虚拟设备已创建: %s", self.device_name)

    def close(self) -> None:
        """Release the file descriptor even if the device was already removed."""
        if self._device is None:
            return
        fd, ioctl = self._device
        self._device = None
        self._wheel = 0
        try:
            ioctl(fd, UI_DEV_DESTROY, 0)
        except OSError as exc:
            logger.debug("uinput 设备销毁失败: %s", exc)
        finally:
            os.close(fd)

    def inject(self, event: protocol.InputEvent) -> bool:
        """Accept only events supported by the registered pointer capabilities.

        Returns:
            False for unsupported input, including unmapped text and keyboard codes.

        Raises:
            InjectionError: The virtual device is not open.

        """
        if self._device is None:
            reason = "uinput 设备未打开"
            raise InjectionError(reason)
        fd, _ = self._device
        if event.event_type == protocol.EventType.MOUSE_MOVE:
            if event.extra.get("coordinates") == "relative":
                dx, dy = event.x, event.y
            elif "dx" in event.extra or "dy" in event.extra:
                dx, dy = event.extra.get("dx", 0), event.extra.get("dy", 0)
            else:
                return False
            _emit(fd, EV_REL, REL_X, dx)
            _emit(fd, EV_REL, REL_Y, dy)
        elif event.event_type == protocol.EventType.MOUSE_BUTTON:
            button = _BUTTONS.get(event.button)
            if button is None:
                return False
            _emit(fd, EV_KEY, button, int(event.pressed))
        elif event.event_type == protocol.EventType.MOUSE_WHEEL:
            self._wheel += event.delta
            steps = int(self._wheel / _WHEEL_STEP)
            if not steps:
                return True
            _emit(fd, EV_REL, REL_WHEEL, steps)
            self._wheel -= steps * _WHEEL_STEP
        else:
            return False
        _emit(fd, EV_SYN, SYN_REPORT, 0)
        self.injected += 1
        return True

    def __enter__(self) -> Self:
        """Acquire the virtual device for this context.

        Returns:
            This injector with the virtual device open.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Release the device on context exit."""
        self.close()


def _write(fd: int, payload: bytes) -> None:
    if os.write(fd, payload) != len(payload):
        reason = "uinput 设备写入不完整"
        raise InjectionError(reason)


def _emit(fd: int, event_type: int, code: int, value: int) -> None:
    seconds, nanos = divmod(time.time_ns(), 1_000_000_000)
    _write(fd, EVENT_STRUCT.pack(seconds, nanos // 1000, event_type, code, value))
