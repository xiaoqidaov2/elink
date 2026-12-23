# Copyright (c) 2026 Elink contributors
"""Windows ElinkPad v1 IOCTL client and bounded input worker. No installer."""

from __future__ import annotations

import ctypes as c
import struct
import threading
import time
import uuid
from ctypes import wintypes as w
from typing import TYPE_CHECKING, Literal, Protocol, TypedDict

from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

logger = get_logger(__name__)

VERSION = 1
QUERY, CLAIM, UPDATE, POLL, RELEASE = (0x83376000, 0x8337E004, 0x8337E008, 0x8337E00C, 0x8337E010)
HEADER = struct.pack("<II", VERSION, 8)
INPUT = struct.Struct("<IIQHBBhhhh")
FEEDBACK = struct.Struct("<IIIHH")
_INFO = struct.Struct("<IIII")
_BUFFER_SMALL = 0x1A
_MAX_PATH_CHARS = 65536
_IO_PENDING = 997
_NEUTRAL = (0,) * 7
_INPUT_TIMEOUT = 0.5
_KEEPALIVE = 0.1


class _Rumble(TypedDict):
    type: Literal["rumble"]
    index: int
    left: int
    right: int


class _PadDevice(Protocol):
    def update(self, values: tuple[int, ...], /) -> None: ...
    def poll(self) -> tuple[int, int, int]: ...
    def close(self) -> None: ...


class Overlapped(c.Structure):
    """Native OVERLAPPED storage retained until I/O completion."""

    internal: int
    internal_high: int
    offset: int
    offset_high: int
    event: int | None

    _fields_ = [
        ("internal", c.c_size_t),
        ("internal_high", c.c_size_t),
        ("offset", w.DWORD),
        ("offset_high", w.DWORD),
        ("event", w.HANDLE),
    ]


def _load_kernel() -> c.WinDLL:
    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        w.LPCWSTR,
        w.DWORD,
        w.DWORD,
        c.c_void_p,
        w.DWORD,
        w.DWORD,
        w.HANDLE,
    ]
    kernel.CreateFileW.restype = w.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [w.HANDLE], w.BOOL
    kernel.CreateEventW.argtypes = [c.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]
    kernel.CreateEventW.restype = w.HANDLE
    operation = c.POINTER(Overlapped)
    count = c.POINTER(w.DWORD)
    kernel.DeviceIoControl.argtypes = [
        w.HANDLE,
        w.DWORD,
        c.c_void_p,
        w.DWORD,
        c.c_void_p,
        w.DWORD,
        count,
        operation,
    ]
    kernel.DeviceIoControl.restype = w.BOOL
    kernel.GetOverlappedResultEx.argtypes = [w.HANDLE, operation, count, w.DWORD, w.BOOL]
    kernel.GetOverlappedResultEx.restype = w.BOOL
    kernel.CancelIoEx.argtypes, kernel.CancelIoEx.restype = [w.HANDLE, operation], w.BOOL
    kernel.GetOverlappedResult.argtypes = [w.HANDLE, operation, count, w.BOOL]
    kernel.GetOverlappedResult.restype = w.BOOL
    return kernel


class Device:
    """Own the file handle and claim for a single ElinkPad device."""

    def __init__(self) -> None:
        """Open the sole matching interface and verify the protocol before claiming it.

        Raises:
            WinError: Windows could not open the interface.
            RuntimeError: No unique device is available or the protocol differs.

        """
        self.handle: int | None = None
        self.sequence = 0
        self.kernel = _load_kernel()
        paths = self.paths()
        if len(paths) != 1:
            message = (
                "ElinkPad 实验设备未就绪或存在多个设备；"
                "需在测试系统加载驱动，并只保留一个 ElinkPadDevice。"
            )
            raise RuntimeError(message)
        handle: int = self.kernel.CreateFileW(paths[0], 0xC0000000, 3, None, 3, 0x40000000, None)
        if handle == c.c_void_p(-1).value:
            raise c.WinError(c.get_last_error())
        self.handle = handle
        try:
            self._claim()
        except BaseException:
            self.handle = None
            self.kernel.CloseHandle(handle)
            raise

    def _claim(self) -> None:
        info = self.ioctl(QUERY, output_size=_INFO.size)
        if len(info) != _INFO.size or _INFO.unpack(info) != (VERSION, _INFO.size, 1, 500):
            message = "ElinkPad 驱动协议版本或能力不匹配。"
            raise RuntimeError(message)
        self.ioctl(CLAIM, HEADER)

    @staticmethod
    def paths() -> list[str]:
        """Enumerate device interfaces using the ElinkPad interface GUID.

        Returns:
            The nonempty paths in the Windows multi-string.

        Raises:
            RuntimeError: The interface list could not be read consistently.

        """
        manager = c.WinDLL("cfgmgr32")
        guid = c.create_string_buffer(
            uuid.UUID("654cd75a-921d-434f-94bb-807daa86b076").bytes_le,
            16,
        )
        size_fn = manager.CM_Get_Device_Interface_List_SizeW
        size_fn.argtypes = [c.POINTER(w.ULONG), c.c_void_p, w.LPCWSTR, w.ULONG]
        size_fn.restype = w.ULONG
        list_fn = manager.CM_Get_Device_Interface_ListW
        list_fn.argtypes = [c.c_void_p, w.LPCWSTR, w.LPWSTR, w.ULONG, w.ULONG]
        list_fn.restype = w.ULONG
        for _ in range(3):
            length = w.ULONG()
            if size_fn(c.byref(length), guid, None, 0) or not 1 <= length.value <= _MAX_PATH_CHARS:
                message = "无法枚举 ElinkPad 设备接口。"
                raise RuntimeError(message)
            buffer = c.create_unicode_buffer(length.value)
            result: int = list_fn(guid, None, buffer, length.value, 0)
            if result == 0:
                paths = c.wstring_at(buffer, length.value)
                return [path for path in paths.split("\0") if path]
            if result != _BUFFER_SMALL:
                break
        message = "ElinkPad 设备列表在枚举期间发生变化，请重试。"
        raise RuntimeError(message)

    def ioctl(self, code: int, data: bytes = b"", output_size: int = 0) -> bytes:
        """Perform one overlapped control request with a bounded wait.

        Returns:
            Exactly the number of bytes reported by the driver.

        Raises:
            WinError: Windows could not complete the request.
            RuntimeError: The driver reported an invalid result length.

        """
        incoming = c.create_string_buffer(data) if data else None
        outgoing = c.create_string_buffer(output_size) if output_size else None
        count = w.DWORD()
        event: int | None = self.kernel.CreateEventW(None, 1, 0, None)
        if not event:
            raise c.WinError(c.get_last_error())
        try:
            operation = Overlapped(event=event)
            ok: int = self.kernel.DeviceIoControl(
                self.handle,
                code,
                incoming,
                len(data),
                outgoing,
                output_size,
                c.byref(count),
                c.byref(operation),
            )
            if not ok:
                self._wait_for_completion(operation, count)
            if count.value > output_size:
                message = "ElinkPad 返回长度无效。"
                raise RuntimeError(message)
            return c.string_at(outgoing, count.value) if outgoing is not None else b""
        finally:
            self.kernel.CloseHandle(event)

    def _wait_for_completion(self, operation: Overlapped, count: w.DWORD) -> None:
        error = c.get_last_error()
        if error != _IO_PENDING:
            raise c.WinError(error)
        operation_ptr, count_ptr = c.byref(operation), c.byref(count)
        if self.kernel.GetOverlappedResultEx(self.handle, operation_ptr, count_ptr, 500, 0):
            return
        error = c.get_last_error()
        self.kernel.CancelIoEx(self.handle, operation_ptr)
        # Keep buffers/OVERLAPPED alive until WDF acknowledges cancellation.
        self.kernel.GetOverlappedResult(self.handle, operation_ptr, count_ptr, 1)
        raise c.WinError(error)

    def update(self, values: Iterable[int]) -> None:
        """Send a controller report with the next sequence number."""
        self.sequence += 1
        self.ioctl(UPDATE, INPUT.pack(VERSION, INPUT.size, self.sequence, *values))

    def poll(self) -> tuple[int, int, int]:
        """Read the latest feedback report.

        Returns:
            Feedback serial and left and right motor levels.

        Raises:
            RuntimeError: The feedback size or version is invalid.

        """
        raw = self.ioctl(POLL, output_size=FEEDBACK.size)
        if len(raw) != FEEDBACK.size:
            message = "ElinkPad 震动反馈长度无效。"
            raise RuntimeError(message)
        report: tuple[int, int, int, int, int] = FEEDBACK.unpack(raw)
        version, size, serial, left, right = report
        if (version, size) != (VERSION, FEEDBACK.size):
            message = "ElinkPad 震动反馈版本无效。"
            raise RuntimeError(message)
        return serial, left, right

    def close(self) -> None:
        """Drop the claim and close the file even if the release request fails."""
        handle = self.handle
        if handle is not None:
            try:
                self.ioctl(RELEASE, HEADER)
            finally:
                self.handle = None
                self.kernel.CloseHandle(handle)


class ElinkPads:
    """Single target; slow device operations never run on the media event loop."""

    def __init__(
        self,
        feedback: Callable[[_Rumble], None],
        notify: Callable[[str], None] = lambda _message: None,
        *,
        device_factory: Callable[[], _PadDevice] = Device,
    ) -> None:
        """Create an idle controller worker without opening a device."""
        self.feedback, self.notify, self.device_factory = feedback, notify, device_factory
        self.lock = threading.Lock()
        self.wake, self.stop = threading.Event(), threading.Event()
        self.index: int | None = None
        self.values: tuple[int, ...] = _NEUTRAL
        self.updated = 0.0
        self.error = ""
        self.thread: threading.Thread | None = None

    def update(self, index: int, values: Iterable[int]) -> None:
        """Publish the latest input state and start the worker on first use.

        Raises:
            RuntimeError: The session is unavailable or a second controller is active.

        """
        with self.lock:
            if self.stop.is_set():
                message = "ElinkPad 会话已关闭。"
                raise RuntimeError(message)
            if self.error:
                raise RuntimeError(self.error)
            if self.index is not None and self.index != index:
                if any(values):
                    message = "ElinkPad 实验后端只支持一个手柄；请仅连接一个控制端手柄。"
                    raise RuntimeError(message)
                return
            self.index = index
            self.values, self.updated = tuple(values), time.monotonic()
            if self.thread is None:
                thread = threading.Thread(target=self.run, name="ElinkPad", daemon=True)
                thread.start()
                self.thread = thread
        self.wake.set()

    def run(self) -> None:
        """Own device I/O and reset feedback when the worker exits."""
        device = None
        try:
            device = self.device_factory()
            self.notify("ElinkPad 实验设备已取得控制权（不代表游戏兼容性已验证）。")
            self._poll_device(device)
        except Exception as exc:
            logger.debug("ElinkPad 工作线程异常退出", exc_info=True)
            with self.lock:
                self.error = f"ElinkPad 不可用：{exc}；画面、声音和键鼠仍可使用。"
            self.notify(self.error)
        finally:
            if device is not None:
                try:
                    device.close()
                except Exception as exc:
                    logger.debug("ElinkPad 释放失败", exc_info=True)
                    self.notify(f"ElinkPad 释放失败，驱动将超时归零：{exc}")
            if self.index is not None:
                self.feedback({"type": "rumble", "index": self.index, "left": 0, "right": 0})

    def _poll_device(self, device: _PadDevice) -> None:
        serial: tuple[int, bool] | None = None
        last_send = 0.0
        previous: tuple[int, ...] | None = None
        while not self.stop.is_set():
            self.wake.wait(0.008)
            self.wake.clear()
            if self.stop.is_set():
                break
            with self.lock:
                now = time.monotonic()
                fresh = now - self.updated < _INPUT_TIMEOUT
                values = self.values if fresh else _NEUTRAL
                index = self.index
            if values != previous or now - last_send >= _KEEPALIVE:
                device.update(values)
                previous, last_send = values, now
            current, left, right = device.poll()
            rumble_state = (current, fresh)
            if rumble_state != serial and index is not None:
                serial = rumble_state
                if not fresh:
                    left = right = 0
                self.feedback({"type": "rumble", "index": index, "left": left, "right": right})

    def close(self) -> None:
        """Wake the worker and wait up to two seconds for device release."""
        with self.lock:
            self.stop.set()
            thread = self.thread
        self.wake.set()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)
            if thread.is_alive():
                self.notify("ElinkPad I/O 尚未退出，驱动超时归零保护仍生效。")
