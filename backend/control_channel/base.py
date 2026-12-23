# Copyright (c) 2026 Elink contributors
"""控制通道抽象.

TCP / WebSocket / DataChannel 三种承载共用这一份接口：上层只看到
``send_event`` / ``on_message``，不知道底下是 socket 还是 DataChannel。

语义约定（三种实现必须一致）：

- **可靠发送**：可靠控制队列积压超限时报告失败，不静默丢弃；
- **保序**：可靠流按调用顺序发送，独立移动流可合并相邻的位置更新；
- **粘包无关**：实现内部必须处理流式拆包（TCP/WS），上层收到的一定是完整帧。
"""

from __future__ import annotations

import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Self

from backend.control_channel import protocol
from backend.event.events import Event
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from backend.event.bus import EventBus

logger = get_logger(__name__)


class ChannelState:
    """通道生命周期中的公开状态值."""

    CLOSED = "closed"
    CONNECTING = "connecting"
    OPEN = "open"
    FAILED = "failed"


@dataclass(frozen=True)
class ControlEvent(Event):
    """向总线投递一条已解码的控制消息和来源通道."""

    channel: str = ""


class ControlChannel(ABC):
    """控制通道接口."""

    kind: ClassVar[str] = ""

    def __init__(self, bus: EventBus | None = None) -> None:
        """初始化回调表和流量计数器."""
        self.bus = bus
        self.state: str = ChannelState.CLOSED
        self._handlers: tuple[Callable[[protocol.Message], None], ...] = ()
        self._lock = threading.RLock()
        self.sent_bytes = 0
        self.received_bytes = 0

    # ---- 生命周期 ----
    @abstractmethod
    def open(self) -> None:
        """建立连接并开始接收数据."""

    @abstractmethod
    def close(self) -> None:
        """终止收发并释放传输资源."""

    # ---- 收发 ----
    @abstractmethod
    def _write(self, data: bytes) -> None: ...

    def send_event(self, event: protocol.InputEvent) -> None:
        """将输入事件作为 JSON 帧发送."""
        self.send_raw(protocol.encode_json(event))

    def send_command(self, command: protocol.ControlCommand) -> None:
        """在可靠通道发送一条控制命令."""
        self.send_raw(protocol.encode_json(command))

    def send_raw(self, data: bytes) -> None:
        """发送已编码的协议帧并统计字节数.

        Raises:
            protocol.ProtocolError: 通道尚未连接。

        """
        if self.state != ChannelState.OPEN:
            message = f"控制通道未就绪: {self.state}"
            raise protocol.ProtocolError(message)
        self._write(data)
        with self._lock:
            self.sent_bytes += len(data)

    def on_message(self, handler: Callable[[protocol.Message], None]) -> Callable[[], None]:
        """注册收包线程调用的消息回调.

        Returns:
            可重复调用的退订函数。

        """
        with self._lock:
            self._handlers += (handler,)

        def unsubscribe() -> None:
            with self._lock:
                try:
                    index = self._handlers.index(handler)
                except ValueError:
                    return
                self._handlers = self._handlers[:index] + self._handlers[index + 1 :]

        return unsubscribe

    def _dispatch(self, payload: bytes) -> None:
        try:
            message = protocol.decode_json(payload)
        except protocol.ProtocolError:
            logger.warning("忽略无效控制消息")
            return
        self._deliver(message, len(payload))

    def _deliver(self, message: protocol.Message, size: int) -> None:
        with self._lock:
            # A previous message in this same batch may have closed the channel.
            if self.state != ChannelState.OPEN:
                return
            self.received_bytes += size
            handlers = self._handlers
        if self.bus is not None:
            self.bus.publish(ControlEvent(channel=self.kind, payload=message))
        for handler in handlers:
            try:
                handler(message)
            except Exception:
                logger.exception("控制消息回调异常")

    # ---- 便捷 ----
    def __enter__(self) -> Self:
        """进入作用域时建立连接.

        Returns:
            当前通道，保留具体传输类型的接口。

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """退出作用域时关闭通道."""
        self.close()

    def stats(self) -> dict[str, int]:
        """在一次加锁期间采样收发计数器.

        Returns:
            已发送和已接收的累计字节数。

        """
        with self._lock:
            return {"sent_bytes": self.sent_bytes, "received_bytes": self.received_bytes}
