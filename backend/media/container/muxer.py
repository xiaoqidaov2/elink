# Copyright (c) 2026 Elink contributors
"""封装器抽象.

封装层只做一件事：把 :class:`~backend.media.packet.Packet` 序列化成字节流，
写入一个「可写的二进制 sink」。sink 是文件还是网络通道由上层决定，封装层
不感知传输细节。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from contextlib import suppress
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from typing import BinaryIO

    from backend.media.packet import Packet
    from backend.media.stream import StreamInfo


class Muxer(ABC):
    """封装器接口."""

    format: str = ""

    def __init__(self, sink: BinaryIO) -> None:
        """借用输出流，关闭责任保留给调用方."""
        self.sink = sink
        self.streams: list[StreamInfo] = []
        self._opened = False

    @abstractmethod
    def open(self, streams: list[StreamInfo]) -> None:
        """写入文件头和表结构，之后才可以 write."""

    @abstractmethod
    def write(self, packet: Packet) -> int:
        """写入一个包，返回写入的字节数."""

    def close(self) -> None:
        """冲刷输出，兼容没有刷新操作或已关闭的输出流."""
        self._opened = False
        with suppress(AttributeError, ValueError):
            self.sink.flush()

    def __enter__(self) -> Self:
        """由调用方提供流信息后打开.

        Returns:
            当前封装器。

        """
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """退出时冲刷输出缓冲区."""
        self.close()
