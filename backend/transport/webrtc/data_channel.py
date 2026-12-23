# Copyright (c) 2026 Elink contributors
"""WebRTC DataChannel 封装.

DataChannel 是 SCTP 上的可靠/半可靠消息通道，这里把它包成本项目的
``ControlChannel``（见 ``control_channel/datachannel.py``），上层就能无视
「控制消息到底走 TCP、WS 还是 DataChannel」。

两种可靠性模式：

- ``ordered=True``：控制事件必须保序（键鼠顺序错乱会直接表现为错字）；
- ``max_retransmits``：给「指针位置」这类高频事件留半可靠模式，
  丢几个旧位置无所谓，但别为了重传堵住后面的新位置。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.control_channel.datachannel import DataChannelControlChannel
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger(__name__)


@dataclass
class DataChannelConfig:
    """协商时使用的标签、顺序、重传策略和子协议."""

    label: str = "control"
    ordered: bool = True
    max_retransmits: int = -1  # -1 表示完全可靠
    protocol: str = "elink-control"


class DataChannel:
    """持有底层 SCTP 通道的引用，统一收发接口."""

    def __init__(
        self,
        config: DataChannelConfig | None = None,
        backend: object | None = None,
    ) -> None:
        """初始化事件注册表，底层通道打开后由 notify_open 通知."""
        self.config = config or DataChannelConfig()
        self.backend = backend
        self._listeners: dict[str, tuple[Callable[..., None], ...]] = {}
        self._lock = threading.RLock()
        self.ready_state = "connecting"

    # ---- 事件 ----
    def on(self, event: str, callback: Callable[..., None]) -> None:
        """按事件注册回调，派发时允许回调修改订阅表."""
        with self._lock:
            self._listeners[event] = (*self._listeners.get(event, ()), callback)

    def _emit(self, event: str, *args: object) -> None:
        with self._lock:
            listeners = self._listeners.get(event, ())
        for listener in listeners:
            try:
                listener(*args)
            except Exception:
                logger.exception("DataChannel 事件回调异常: %s", event)

    # ---- 收发 ----
    def send(self, data: bytes | str) -> None:
        """把文本或二进制消息交给底层同步通道.

        Raises:
            RuntimeError: 通道未就绪或底层缺少发送接口。

        """
        if self.ready_state != "open":
            message = f"DataChannel 未就绪: {self.ready_state}"
            raise RuntimeError(message)
        if self.backend is None:
            message = "DataChannel 没有底层实现"
            raise RuntimeError(message)

        sender: Callable[[bytes], object] | None = getattr(self.backend, "send", None)
        if callable(sender):
            sender(data.encode() if isinstance(data, str) else data)
            return
        message = "底层实现缺少 send"
        raise RuntimeError(message)

    def close(self) -> None:
        """只通知一次关闭，并在底层释放失败后保留关闭状态."""
        with self._lock:
            if self.ready_state == "closed":
                return
            self.ready_state = "closed"
        try:
            closer: Callable[[], object] | None = getattr(self.backend, "close", None)
            if callable(closer):
                closer()
        finally:
            self._emit("close")

    # ---- 状态回调（由底层栈调用） ----
    def notify_open(self) -> None:
        """向监听方报告通道已就绪."""
        with self._lock:
            if self.ready_state != "connecting":
                return
            self.ready_state = "open"
        self._emit("open")

    def notify_message(self, payload: bytes | str) -> None:
        """将收到的消息交给当前监听方."""
        if self.ready_state == "open":
            self._emit("message", payload)

    def notify_error(self, error: Exception) -> None:
        """将原始异常交给错误监听方."""
        self._emit("error", error)

    def describe(self) -> str:
        """描述通道配置和就绪状态.

        Returns:
            不含消息内容的单行状态摘要。

        """
        return (
            f"DataChannel[{self.config.label}] ordered={self.config.ordered} "
            f"retransmits={self.config.max_retransmits} state={self.ready_state}"
        )


def create_control_channel(
    config: DataChannelConfig | None = None,
    backend: object | None = None,
) -> DataChannelControlChannel:
    """为底层实现配置 DataChannel 并包装控制协议.

    Returns:
        尚未绑定消息回调的控制通道适配器。

    """
    return DataChannelControlChannel(DataChannel(config, backend))
