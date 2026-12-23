# Copyright (c) 2026 Elink contributors
"""信令客户端.

只负责「与服务端交换 offer/answer/candidate」，不做 SDP 文本处理（那是
``sdp.py`` 的事），也不做重连决策（那是 ``session/reconnect.py`` 的事）。

帧格式：``4 字节大端长度 + JSON``。选长度前缀而不是 WebSocket，是因为信令
是自建服务，长连接 + 定长头最省心；WebSocket 留给浏览器客户端（见
``control_channel/websocket.py``）。
"""

from __future__ import annotations

import socket
import threading
from contextlib import ExitStack, suppress
from dataclasses import KW_ONLY, dataclass, field
from typing import TYPE_CHECKING, TypeVar

from backend.errors.network import NetworkError, TransportClosedError, TransportTimeoutError
from backend.logging.logger import get_logger
from backend.signaling import messages as msg

if TYPE_CHECKING:
    import ssl
    from collections.abc import Callable

logger = get_logger(__name__)
_Response = TypeVar("_Response", bound=msg.Message)


@dataclass
class _Pending:
    ready: threading.Event = field(default_factory=threading.Event)
    response: msg.Message | None = None

    def wait(self, expect: type[_Response], timeout_s: float) -> _Response:
        if not self.ready.wait(timeout_s):
            reason = f"等待 {expect.__name__} 超时"
            raise TransportTimeoutError(reason)
        if not isinstance(self.response, expect):
            reason = f"等待 {expect.__name__} 时信令连接断开"
            raise TransportClosedError(reason)
        return self.response


@dataclass(eq=False, repr=False)
class SignalingClient:
    """由独立读线程分发应答的信令客户端."""

    host: str
    port: int
    _: KW_ONLY
    tls_context: ssl.SSLContext | None = None
    server_hostname: str | None = None
    timeout_s: float = 10.0
    on_message: Callable[[msg.Message], None] | None = None
    on_disconnect: Callable[[str], None] | None = None

    def __post_init__(self) -> None:
        """确定 TLS 主机名并初始化连接和请求的同步状态."""
        self.server_hostname = self.server_hostname or self.host
        self._socket: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._lock = threading.Lock()
        self._pending: dict[str, _Pending] = {}

    def connect(self) -> None:
        """仅在连接及可选 TLS 握手成功后发布套接字.

        Raises:
            NetworkError: 建立连接失败或已有活动连接。

        """
        with ExitStack() as cleanup:
            try:
                sock = self._open_socket(cleanup)
                self._start_reader(sock)
            except OSError as exc:
                reason = f"无法连接信令服务 {self.host}:{self.port}"
                raise NetworkError(reason, detail=str(exc)) from exc
            cleanup.pop_all()
        logger.info("信令已连接: %s:%d", self.host, self.port)

    def _open_socket(self, cleanup: ExitStack) -> socket.socket:
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
        cleanup.callback(sock.close)
        if self.tls_context is not None:
            sock = self.tls_context.wrap_socket(sock, server_hostname=self.server_hostname)
            cleanup.callback(sock.close)
        sock.settimeout(None)
        return sock

    def _start_reader(self, sock: socket.socket) -> None:
        with self._lock:
            if self._socket is not None:
                reason = "信令通道已连接"
                raise NetworkError(reason)
            reader = threading.Thread(
                target=self._read_loop,
                args=(sock,),
                name="signaling-client",
                daemon=True,
            )
            self._socket = sock
            try:
                reader.start()
            except (RuntimeError, OSError):
                self._socket = None
                raise

    def close(self, reason: str = "client closed") -> None:
        """断开当前连接，唤醒未完成的请求并仅通知一次."""
        sock = self._socket
        if sock is not None:
            self._disconnect(sock, reason)

    def _disconnect(self, sock: socket.socket, reason: str) -> None:
        with self._lock:
            if self._socket is not sock:
                return
            self._socket = None
            for pending in self._pending.values():
                pending.ready.set()
            self._pending.clear()
        with suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
        try:
            sock.close()
        finally:
            if self.on_disconnect is not None:
                self.on_disconnect(reason)

    @property
    def connected(self) -> bool:
        """当前是否有可写的连接."""
        return self._socket is not None

    def _connection(self) -> socket.socket:
        sock = self._socket
        if sock is None:
            reason = "信令通道未连接"
            raise TransportClosedError(reason)
        return sock

    def send(self, message: msg.Message) -> None:
        """向当前连接写入一条信令消息."""
        self._send(self._connection(), message)

    def _send(self, sock: socket.socket, message: msg.Message) -> None:
        frame = msg.encode_frame(message)
        with self._send_lock:
            try:
                sock.sendall(frame)
            except OSError as exc:
                reason = "信令发送失败"
                raise TransportClosedError(reason, detail=str(exc)) from exc

    def request(
        self,
        message: msg.Message,
        expect: type[_Response],
        timeout_s: float = 10.0,
    ) -> _Response:
        """按类型等待第一条应答，同一连接不允许并发等待相同类型.

        连接关闭会抛出 TransportClosedError，逾期未收到应答则抛出 TransportTimeoutError。

        Returns:
            收到的指定类型消息；该消息也会传递给 on_message。

        Raises:
            NetworkError: 同类型请求尚未结束或消息无法编码。

        """
        key = expect.__name__
        pending = _Pending()
        with self._lock:
            sock = self._connection()
            if key in self._pending:
                reason = f"已有请求正在等待 {key}"
                raise NetworkError(reason)
            self._pending[key] = pending
        try:
            self._send(sock, message)
            return pending.wait(expect, timeout_s)
        finally:
            with self._lock:
                if self._pending.get(key) is pending:
                    del self._pending[key]

    def _read_loop(self, sock: socket.socket) -> None:
        try:
            self._read_messages(sock)
        except (OSError, NetworkError) as exc:
            logger.debug("信令读循环结束: %s", exc)
        finally:
            self._disconnect(sock, "remote closed")

    def _read_messages(self, sock: socket.socket) -> None:
        while self._socket is sock:
            try:
                message = msg.read_frame(sock)
            except msg.SignalingError:
                logger.warning("无法解析信令消息，已忽略")
                continue
            if message is None:
                return
            self._dispatch(sock, message)

    def _dispatch(self, sock: socket.socket, message: msg.Message) -> None:
        with self._lock:
            if self._socket is not sock:
                return
            pending = self._pending.get(message.type)
            if pending is not None and pending.response is None:
                pending.response = message
                pending.ready.set()
        if self.on_message is not None:
            self.on_message(message)
