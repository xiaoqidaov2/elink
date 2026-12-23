# Copyright (c) 2026 Elink contributors
"""Windows 输入事件捕获（低级钩子）.

用 ``WH_KEYBOARD_LL`` / ``WH_MOUSE_LL`` 全局低级钩子采集键鼠事件：

- 钩子回调必须**极快返回**，否则系统会注入延迟甚至移除钩子 —— 所以回调里
  只做「翻译成 InputEvent 并塞进队列」，不做任何 I/O；
- 钩子必须跑在有消息循环的线程上，因此用独立线程 + ``GetMessage`` 循环，
  退出时用 ``PostThreadMessage(WM_QUIT)`` 唤醒；
- 低级钩子看得到系统所有输入，包括发给自己进程的——远端回放时要避免
  「自己的注入被自己捕获」形成回环，用 ``injected`` 标记过滤。
"""

from __future__ import annotations

import ctypes
import queue
import threading
import time
from ctypes import wintypes
from typing import TYPE_CHECKING, Self

from backend.control_channel import protocol
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import TracebackType

logger = get_logger(__name__)

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0203
WM_RBUTTONUP = 0x0204
WM_MBUTTONDOWN = 0x0205
WM_MBUTTONUP = 0x0206
WM_MOUSEWHEEL = 0x020A
WM_QUIT = 0x0012
LLKHF_INJECTED = 0x00000010
LLMHF_INJECTED = 0x00000001

# 左右修饰键分别匹配按下/抬起，判断 Elink 保留组合时才按同一种修饰键处理。
_MODIFIERS = {
    0x10: "shift",
    0xA0: "shift",
    0xA1: "shift",
    0x11: "ctrl",
    0xA2: "ctrl",
    0xA3: "ctrl",
    0x12: "alt",
    0xA4: "alt",
    0xA5: "alt",
    0x5B: "win",
    0x5C: "win",
}
_LOCAL_ACTIONS = {ord("Z"): "release", ord("Q"): "disconnect"}
_VK_TAB = 0x09
_MOUSE_BUTTONS = {
    WM_LBUTTONDOWN: (1, True),
    WM_LBUTTONUP: (1, False),
    WM_RBUTTONDOWN: (2, True),
    WM_RBUTTONUP: (2, False),
    WM_MBUTTONDOWN: (3, True),
    WM_MBUTTONUP: (3, False),
}

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    flags: int
    time: int

    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    pt: wintypes.POINT
    flags: int
    time: int

    _fields_ = [
        ("pt", wintypes.POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

user32.GetForegroundWindow.restype = wintypes.HWND
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.GetMessageW.argtypes = [
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
]
user32.PostThreadMessageW.argtypes = [
    wintypes.DWORD,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
]

# 64 位下句柄必须声明为指针宽度，否则会被截断成 32 位
kernel32.GetCurrentThreadId.restype = wintypes.DWORD
kernel32.GetModuleHandleW.restype = ctypes.c_void_p
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]


class HookError(ElinkError):
    """低级钩子安装或启动失败."""

    code = ErrorCode.IO


class SendInputHookCapture:
    """全局键鼠捕获：``read()`` 从队列取事件."""

    backend = "lowlevel_hook"

    def __init__(
        self,
        *,
        capture_injected: bool = False,
        keyboard_only: bool = False,
        active: Callable[[], bool] = lambda: True,
        foreground_window: int | None = None,
    ) -> None:
        """保存过滤条件及原生回调引用，打开时再安装钩子."""
        self.capture_injected = capture_injected
        self.keyboard_only = keyboard_only
        self.active = active
        self._error: Exception | None = None
        self._alt_down = False
        self._foreground_window = foreground_window
        self._shortcut_down: set[int] = set()
        self._qt_down: set[int] = set()
        self._queue: queue.Queue[protocol.InputEvent] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._keyboard_hook: int | None = None
        self._mouse_hook: int | None = None
        self._running = threading.Event()
        self._closing = threading.Event()
        self._keyboard_proc = HOOKPROC(self._keyboard_callback)
        self._mouse_proc = HOOKPROC(self._mouse_callback)
        self.modifiers = 0

    # ---- 生命周期 ----
    def open(self) -> None:
        """启动消息循环并等待钩子就绪，安装异常原样交给调用方."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._running.clear()
        self._closing.clear()
        self._error = None
        thread = threading.Thread(target=self._run, name="input-hook", daemon=True)
        thread.start()
        self._thread = thread
        self._wait_ready()
        logger.info("输入捕获已启动（后端=%s）", self.backend)

    def _wait_ready(self) -> None:
        if not self._running.wait(3):
            self.close()
            message = "低级钩子安装超时"
            raise HookError(message)
        if self._error is not None:
            error = self._error
            self.close()
            raise error

    def close(self) -> None:
        """通知消息循环退出，由安装线程释放钩子."""
        thread = self._thread
        if thread is None:
            return
        self._closing.set()
        thread_id = self._thread_id
        if thread_id:
            user32.PostThreadMessageW(thread_id, WM_QUIT, 0, 0)
        if thread is threading.current_thread():
            return
        thread.join(timeout=3)
        if not thread.is_alive():
            self._thread = None
            self._running.clear()
        self._shortcut_down.clear()
        self._qt_down.clear()
        if self.keyboard_only:
            self.read_all()

    # ---- 读取 ----
    def read(self, timeout_s: float | None = 1.0) -> protocol.InputEvent | None:
        """等待一个队列事件.

        Returns:
            捕获的事件，等待超时则为 None。

        """
        try:
            return self._queue.get(timeout=timeout_s)
        except queue.Empty:
            return None

    def read_all(self) -> list[protocol.InputEvent]:
        """按入队顺序取出当前可读的全部事件.

        Returns:
            已取出的事件列表。

        """
        events: list[protocol.InputEvent] = []
        while True:
            try:
                events.append(self._queue.get_nowait())
            except queue.Empty:
                return events

    # ---- 钩子线程 ----
    def _install_hooks(self) -> None:
        module: int | None = kernel32.GetModuleHandleW(None)

        self._keyboard_hook = user32.SetWindowsHookExW(
            WH_KEYBOARD_LL,
            self._keyboard_proc,
            module,
            0,
        )
        if not self.keyboard_only:
            self._mouse_hook = user32.SetWindowsHookExW(
                WH_MOUSE_LL,
                self._mouse_proc,
                module,
                0,
            )
        if not self._keyboard_hook or (not self.keyboard_only and not self._mouse_hook):
            message = "钩子安装失败"
            raise HookError(message, detail={"win32": ctypes.get_last_error()})

    def _message_loop(self) -> None:
        message = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)
        self._thread_id = kernel32.GetCurrentThreadId()
        self._running.set()
        message_ptr = ctypes.byref(message)
        while not self._closing.is_set() and user32.GetMessageW(message_ptr, None, 0, 0) > 0:
            user32.TranslateMessage(message_ptr)
            user32.DispatchMessageW(message_ptr)

    def _run(self) -> None:
        try:
            self._install_hooks()
            self._message_loop()
        except Exception as exc:
            self._error = exc
            logger.debug("输入钩子线程异常退出", exc_info=True)
        finally:
            self._thread_id = 0
            if self._keyboard_hook:
                user32.UnhookWindowsHookEx(self._keyboard_hook)
            if self._mouse_hook:
                user32.UnhookWindowsHookEx(self._mouse_hook)
            self._keyboard_hook = self._mouse_hook = None
            self._running.set()

    def _shortcut_route(self, vk: int, pressed: bool) -> str:
        # 一个物理按键从按下到抬起只走一条路径，即使先松修饰键或中途按下修饰键。
        if not pressed:
            self._qt_down.discard(vk)
            if vk not in self._shortcut_down:
                return "qt"
            self._shortcut_down.remove(vk)
            return "remote"
        if vk in self._shortcut_down:
            return "repeat"
        modifiers = {_MODIFIERS[k] for k in self._shortcut_down if k in _MODIFIERS}
        if vk in self._qt_down or (vk not in _MODIFIERS and not modifiers):
            self._qt_down.add(vk)
            return "qt"
        self._shortcut_down.add(vk)
        if modifiers == {"ctrl", "alt", "shift"} and vk in _LOCAL_ACTIONS:
            return _LOCAL_ACTIONS[vk]
        return "remote"

    def _keyboard_callback(self, code: int, wparam: int, lparam: int) -> int:
        if (
            code >= 0
            and self.active()
            and (
                self._foreground_window is None
                or user32.GetForegroundWindow() == self._foreground_window
            )
        ):
            data = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
            injected = bool(data.flags & LLKHF_INJECTED)
            if self.capture_injected or not injected:
                pressed = wparam in {WM_KEYDOWN, WM_SYSKEYDOWN}
                vk: int = data.vkCode
                extra = {"injected": injected, "extended": bool(data.flags & 1)}
                if self.keyboard_only:
                    route = self._shortcut_route(vk, pressed)
                    if route == "qt":
                        return int(user32.CallNextHookEx(None, code, wparam, lparam))
                    if route == "repeat":
                        return 1
                    if route != "remote":
                        # UI 线程按队列顺序执行本机操作，然后丢弃本次接管剩余事件。
                        extra["local_shortcut"] = route
                self._enqueue(
                    protocol.InputEvent(
                        event_type=protocol.EventType.KEY,
                        timestamp_ms=int(time.time() * 1000),
                        key_code=vk,
                        scan_code=int(data.scanCode),
                        pressed=pressed,
                        modifiers=self.modifiers,
                        extra=extra,
                    ),
                )
                if self.keyboard_only:
                    return 1
        return int(user32.CallNextHookEx(None, code, wparam, lparam))

    def _mouse_callback(self, code: int, wparam: int, lparam: int) -> int:
        if code >= 0:
            data = ctypes.cast(lparam, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
            injected = bool(data.flags & LLMHF_INJECTED)
            if self.capture_injected or not injected:
                event = self._translate_mouse(wparam, data, injected=injected)
                if event is not None:
                    self._enqueue(event)
        return int(user32.CallNextHookEx(None, code, wparam, lparam))

    @staticmethod
    def _translate_mouse(
        message: int,
        data: _MSLLHOOKSTRUCT,
        *,
        injected: bool,
    ) -> protocol.InputEvent | None:
        now = int(time.time() * 1000)
        x, y = data.pt.x, data.pt.y
        extra = {"injected": injected}

        if message == WM_MOUSEMOVE:
            return protocol.InputEvent(
                event_type=protocol.EventType.MOUSE_MOVE,
                timestamp_ms=now,
                x=x,
                y=y,
                extra=extra,
            )
        if message == WM_MOUSEWHEEL:
            mouse_data: int = data.mouseData
            delta = ctypes.c_short((mouse_data >> 16) & 0xFFFF).value
            return protocol.InputEvent(
                event_type=protocol.EventType.MOUSE_WHEEL,
                timestamp_ms=now,
                x=x,
                y=y,
                delta=int(delta),
                extra=extra,
            )

        mapping = _MOUSE_BUTTONS.get(message)
        if mapping is None:
            return None
        button, pressed = mapping
        return protocol.InputEvent(
            event_type=protocol.EventType.MOUSE_BUTTON,
            timestamp_ms=now,
            x=x,
            y=y,
            button=button,
            pressed=pressed,
            extra=extra,
        )

    def _enqueue(self, event: protocol.InputEvent) -> None:
        # 控制事件不丢：队列无界，回调内只做入队
        self._queue.put(event)

    def __enter__(self) -> Self:
        """打开捕获会话.

        Returns:
            当前捕获实例。

        """
        self.open()
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _traceback: TracebackType | None,
    ) -> None:
        """退出时释放钩子."""
        self.close()
