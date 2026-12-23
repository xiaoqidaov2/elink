# Copyright (c) 2026 Elink contributors
r"""ViGEmBus 兼容手柄注入（Xbox 360 虚拟手柄）.

只做 Windows 本机注入：主播端把远端发来的手柄状态写入虚拟 Xbox 360 手柄。
依赖两样东西：

- ``ViGEmClient.dll``（随应用资源分发）；
- 系统已安装 **ViGEmBus** 驱动（未安装时构造失败，界面会提示，不影响键鼠/串流）。

与 ``E:\elink`` 的兼容模式保持相同的按钮/摇杆布局；震动反馈通过回调把
``left/right`` 强度发回调用方。
"""

from __future__ import annotations

import ctypes as c
import threading
from typing import TYPE_CHECKING

from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from _ctypes import CFuncPtr
    from collections.abc import Callable, Iterable
    from pathlib import Path

logger = get_logger(__name__)

VIGEM_ERROR_NONE = 0x20000000

_dll_type: type[c.CDLL] = c.WinDLL if hasattr(c, "WinDLL") else c.CDLL


class _Pad(c.Structure):
    buttons: int
    lt: int
    rt: int
    lx: int
    ly: int
    rx: int
    ry: int

    _fields_ = [
        ("buttons", c.c_ushort),
        ("lt", c.c_ubyte),
        ("rt", c.c_ubyte),
        ("lx", c.c_short),
        ("ly", c.c_short),
        ("rx", c.c_short),
        ("ry", c.c_short),
    ]


_FEEDBACK = c.CFUNCTYPE(None, c.c_void_p, c.c_void_p, c.c_ubyte, c.c_ubyte, c.c_ubyte, c.c_void_p)


def _load_dll(path: Path) -> c.CDLL:
    dll = _dll_type(str(path))
    pointer = c.c_void_p
    dll.vigem_alloc.argtypes, dll.vigem_alloc.restype = [], pointer
    dll.vigem_free.argtypes, dll.vigem_free.restype = [pointer], None
    dll.vigem_connect.argtypes, dll.vigem_connect.restype = [pointer], c.c_uint
    dll.vigem_disconnect.argtypes, dll.vigem_disconnect.restype = [pointer], None
    dll.vigem_target_x360_alloc.argtypes, dll.vigem_target_x360_alloc.restype = [], pointer
    dll.vigem_target_free.argtypes, dll.vigem_target_free.restype = [pointer], None
    dll.vigem_target_add.argtypes, dll.vigem_target_add.restype = [pointer, pointer], c.c_uint
    dll.vigem_target_remove.argtypes, dll.vigem_target_remove.restype = [pointer, pointer], c.c_uint
    dll.vigem_target_x360_update.argtypes = [pointer, pointer, _Pad]
    dll.vigem_target_x360_update.restype = c.c_uint
    dll.vigem_target_x360_get_user_index.argtypes = [pointer, pointer, c.POINTER(c.c_ulong)]
    dll.vigem_target_x360_get_user_index.restype = c.c_uint
    dll.vigem_target_x360_register_notification.argtypes = [pointer, pointer, pointer, pointer]
    dll.vigem_target_x360_register_notification.restype = c.c_uint
    dll.vigem_target_x360_unregister_notification.argtypes = [pointer]
    dll.vigem_target_x360_unregister_notification.restype = None
    return dll


class VirtualPads:
    """按索引维护一个或多个虚拟 Xbox 360 手柄."""

    def __init__(
        self,
        dll_path: Path,
        feedback: Callable[[int, int, int], None] | None = None,
    ) -> None:
        """加载本机客户端并连接驱动.

        Raises:
            RuntimeError: 找不到客户端或无法连接驱动。

        """
        self._lock = threading.Lock()
        self._client: int | None = None
        if not dll_path.is_file():
            message = f"缺少 ViGEmClient.dll：{dll_path}"
            raise RuntimeError(message)
        self._dll = _load_dll(dll_path)
        self._feedback = feedback
        self._targets: dict[int, tuple[int, CFuncPtr]] = {}
        client: int | None = self._dll.vigem_alloc()
        if client:
            try:
                if self._dll.vigem_connect(client) == VIGEM_ERROR_NONE:
                    self._client = client
                    return
            finally:
                if self._client is None:
                    self._dll.vigem_free(client)
        message = "手柄注入需要主机已安装 ViGEmBus 驱动；键鼠与串流仍可使用。"
        raise RuntimeError(message)

    @property
    def available(self) -> bool:
        """客户端是否仍连接到驱动."""
        return self._client is not None

    def update(self, index: int, values: Iterable[int]) -> None:
        """按需创建目标并发送完整的按钮、扳机和摇杆状态.

        Raises:
            RuntimeError: 无法创建或更新虚拟手柄。

        """
        if not self.available:
            return
        state = tuple(values)
        if len(state) != len(_Pad._fields_):
            return
        with self._lock:
            client = self._client
            if client is None:
                return
            if index not in self._targets:
                self._add_target(client, index)
            target = self._targets[index][0]
            if self._dll.vigem_target_x360_update(client, target, _Pad(*state)) != VIGEM_ERROR_NONE:
                message = "虚拟手柄状态更新失败。"
                raise RuntimeError(message)

    def _add_target(self, client: int, index: int) -> None:
        def feedback(
            _client: int | None,
            _pad: int | None,
            large: int,
            small: int,
            _led: int,
            _user: int | None,
        ) -> None:
            self._notify(index, large, small)

        callback = _FEEDBACK(feedback)
        target: int | None = self._dll.vigem_target_x360_alloc()
        message = "无法创建虚拟 Xbox 360 手柄。"
        if not target:
            raise RuntimeError(message)
        added = False
        try:
            added = self._dll.vigem_target_add(client, target) == VIGEM_ERROR_NONE
        finally:
            if not added:
                self._dll.vigem_target_free(target)
        if not added:
            raise RuntimeError(message)
        self._targets[index] = (target, callback)
        self._dll.vigem_target_x360_register_notification(client, target, callback, None)

    def _notify(self, index: int, large: int, small: int) -> None:
        if self._feedback is None:
            return
        try:
            self._feedback(index, int(large) * 257, int(small) * 257)
        except Exception:
            logger.debug("ViGEm 震动反馈回调失败", exc_info=True)

    def close(self) -> None:
        """归零并移除所有目标，再断开并释放客户端."""
        with self._lock:
            client, self._client = self._client, None
            if client is None:
                return
            for target, _callback in self._targets.values():
                self._cleanup(self._dll.vigem_target_x360_update, client, target, _Pad())
                self._cleanup(self._dll.vigem_target_x360_unregister_notification, target)
                self._cleanup(self._dll.vigem_target_remove, client, target)
                self._cleanup(self._dll.vigem_target_free, target)
            self._targets.clear()
            self._cleanup(self._dll.vigem_disconnect, client)
            self._cleanup(self._dll.vigem_free, client)

    @staticmethod
    def _cleanup(operation: CFuncPtr, *args: int | _Pad) -> None:
        try:
            operation(*args)
        except Exception:
            logger.debug("ViGEm 清理失败", exc_info=True)

    def __del__(self) -> None:  # pragma: no cover - 进程退出兜底
        """释放未显式关闭的客户端."""
        self.close()
