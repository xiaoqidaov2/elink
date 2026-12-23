# Copyright (c) 2026 Elink contributors
"""WebSocket 控制通道（RFC 6455 最小实现）.

为什么自己实现：控制通道的 WebSocket 只需要「二进制帧 + ping/pong + 关闭」，
引入第三方库对这样一个窄用途来说不划算，而且我们要在浏览器端复用同一份协议帧。

实现范围：客户端握手、掩码帧（客户端必须掩码）、分片重组、ping/pong、关闭。
不支持：扩展（permessage-deflate）、多子协议协商——用不到，也不必承担复杂度。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import os
import socket
import threading
from contextlib import ExitStack, suppress
from dataclasses import KW_ONLY, dataclass
from typing import TYPE_CHECKING, ClassVar

from typing_extensions import override

from backend.control_channel import protocol
from backend.control_channel.base import ChannelState, ControlChannel
from backend.errors.network import NetworkError, TransportClosedError
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterator

    from backend.event.bus import EventBus

logger = get_logger(__name__)

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LENGTH_16 = 126
_LENGTH_64 = 127
_MAX_RESPONSE = 8192


def is_loopback_host(host: str) -> bool:
    """Identify local hosts without performing DNS resolution.

    Returns:
        True for localhost or a loopback address literal.

    """
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


OP_CONTINUATION = 0x0
OP_TEXT = 0x1
OP_BINARY = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


def _mask(payload: bytes, mask_key: bytes) -> bytes:
    return bytes(byte ^ mask_key[index % 4] for index, byte in enumerate(payload))


def encode_frame(payload: bytes, *, opcode: int = OP_BINARY, masked: bool = True) -> bytes:
    """编码一个完整的 WebSocket 消息或控制帧.

    Returns:
        包含帧头及负载的字节串，客户端帧使用随机掩码。

    """
    header = bytearray([0x80 | opcode])
    length = len(payload)

    mask_bit = 0x80 if masked else 0x00
    if length < _LENGTH_16:
        header.append(mask_bit | length)
    elif length < (1 << 16):
        header.append(mask_bit | _LENGTH_16)
        header += length.to_bytes(2, "big")
    else:
        header.append(mask_bit | _LENGTH_64)
        header += length.to_bytes(8, "big")

    if masked:
        mask_key = os.urandom(4)
        header += mask_key
        return bytes(header) + _mask(payload, mask_key)
    return bytes(header) + payload


class FrameReader:
    """从 socket 读取单个 WebSocket 帧并解除掩码."""

    def __init__(self, sock: socket.socket) -> None:
        """绑定由通道管理的套接字."""
        self.sock = sock

    def _recv(self, size: int) -> bytes:
        chunk = self.sock.recv(size)
        if len(chunk) == size:
            return chunk
        chunks = bytearray()
        while chunk:
            chunks.extend(chunk)
            if len(chunks) == size:
                return bytes(chunks)
            chunk = self.sock.recv(size - len(chunks))
        message = "WebSocket 连接已关闭"
        raise TransportClosedError(message)

    def read(self) -> tuple[bool, int, bytes] | None:
        """读一帧，不合并后续分片.

        Returns:
            ``(fin, opcode, payload)``，收到关闭帧时返回 None。

        """
        first, second = self._recv(2)
        fin = bool(first & 0x80)
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F

        if length == _LENGTH_16:
            length = int.from_bytes(self._recv(2), "big")
        elif length == _LENGTH_64:
            length = int.from_bytes(self._recv(8), "big")

        mask_key = self._recv(4) if masked else b""
        payload = self._recv(length) if length else b""
        if masked:
            payload = _mask(payload, mask_key)

        if opcode == OP_CLOSE:
            return None
        return fin, opcode, payload


class _WebSocketChannel(ControlChannel):
    """客户端和服务端共用收发、分片和关闭逻辑，只有客户端发送掩码帧."""

    _masked: bool
    _reader_name: str
    _disconnected: str

    def __init__(self, bus: EventBus | None = None) -> None:
        super().__init__(bus)
        self._socket: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._send_lock = threading.Lock()

    def _start(self, sock: socket.socket) -> None:
        sock.settimeout(None)
        thread = threading.Thread(
            target=self._read_loop,
            args=(sock,),
            name=self._reader_name,
            daemon=True,
        )
        with self._lock:
            self._socket = sock
            self.state = ChannelState.OPEN
            try:
                thread.start()
            except RuntimeError:
                self._socket = None
                self.state = ChannelState.FAILED
                raise
            self._thread = thread

    def close(self) -> None:
        """只发送一次关闭帧，随后唤醒接收线程并释放连接."""
        with self._lock:
            sock, self._socket = self._socket, None
            self.state = ChannelState.CLOSED
        if sock is not None:
            try:
                # A blocked writer must not prevent shutdown from waking both directions.
                if self._send_lock.acquire(blocking=False):
                    try:
                        with suppress(OSError):
                            sock.sendall(encode_frame(b"", opcode=OP_CLOSE, masked=self._masked))
                    finally:
                        self._send_lock.release()
            finally:
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                with suppress(OSError):
                    sock.close()

    def _write(self, data: bytes) -> None:
        with self._send_lock:
            sock = self._socket
            if sock is None:
                raise TransportClosedError(self._disconnected)
            try:
                sock.sendall(encode_frame(data, masked=self._masked))
            except OSError as exc:
                with self._lock:
                    if self._socket is sock:
                        self.state = ChannelState.FAILED
                message = "WebSocket 发送失败"
                raise TransportClosedError(message, detail=str(exc)) from exc

    def _pong(self, sock: socket.socket, payload: bytes) -> None:
        with self._send_lock:
            if self._socket is sock:
                sock.sendall(encode_frame(payload, opcode=OP_PONG, masked=self._masked))

    def _next_frame(
        self,
        sock: socket.socket,
        reader: FrameReader,
    ) -> tuple[bool, int, bytes] | None:
        while self._socket is sock:
            frame = reader.read()
            if frame is None or self._socket is not sock:
                return None
            if frame[1] != OP_PING:
                return frame
            self._pong(sock, frame[2])
        return None

    def _messages(self, sock: socket.socket) -> Iterator[bytes]:
        reader = FrameReader(sock)
        fragment = bytearray()
        while (frame := self._next_frame(sock, reader)) is not None:
            fin, opcode, payload = frame
            if opcode in {OP_BINARY, OP_TEXT}:
                fragment.clear()
                if fin:
                    if payload:
                        yield payload
                    continue
            elif opcode != OP_CONTINUATION:
                continue
            fragment.extend(payload)
            if fin and fragment:
                yield bytes(fragment)
                fragment.clear()

    def _read_loop(self, sock: socket.socket) -> None:
        # 每条连接使用独立的解码器，WebSocket 消息和协议帧的边界可以不同。
        decoder = protocol.FrameDecoder()
        try:
            for message in self._messages(sock):
                for frame_type, data in decoder.push(message):
                    if frame_type is protocol.FrameType.JSON:
                        self._dispatch(data)
        except (OSError, TransportClosedError, protocol.ProtocolError) as exc:
            logger.debug("WebSocket 读循环结束: %s", exc)
        finally:
            with self._lock:
                if self._socket is sock:
                    self._socket = None
                    self.state = ChannelState.CLOSED
                    with suppress(OSError):
                        sock.close()


@dataclass(eq=False, repr=False)
class WebSocketControlChannel(_WebSocketChannel):
    """发起 WebSocket 握手并以掩码帧发送控制消息."""

    kind: ClassVar[str] = "websocket"
    _masked = True
    _reader_name = "ws-control-rx"
    _disconnected = "WebSocket 未连接"

    host: str
    port: int
    path: str = "/control"
    _: KW_ONLY
    tls_context: ssl.SSLContext | None = None
    timeout_s: float = 10.0
    bus: EventBus | None = None

    def __post_init__(self) -> None:
        """Initialize channel state before opening the client socket."""
        super().__init__(self.bus)

    def open(self) -> None:
        """完成客户端握手后启动接收线程.

        Raises:
            NetworkError: 非本机地址缺少 TLS 配置，或无法建立连接。
            OSError: 握手读写或套接字配置失败。
            OverflowError: 地址端口或超时时间超出系统范围。
            RuntimeError: 无法启动接收线程。
            ValueError: 连接参数或 TLS 配置无效。

        """
        if self.tls_context is None and not is_loopback_host(self.host):
            message = "WebSocket 远程连接必须提供 TLS 上下文"
            raise NetworkError(message, detail=f"拒绝未加密地址 {self.host!r}")
        self.state = ChannelState.CONNECTING
        try:
            with ExitStack() as pending:
                sock = self._connect(pending)
                self._handshake(sock)
                self._start(sock)
                pending.pop_all()
        except (OSError, NetworkError, RuntimeError, ValueError, OverflowError):
            self.state = ChannelState.FAILED
            raise
        scheme = "wss" if self.tls_context is not None else "ws"
        logger.info(
            "WebSocket 控制通道已建立: %s://%s:%d%s",
            scheme,
            self.host,
            self.port,
            self.path,
        )

    def _connect(self, pending: ExitStack) -> socket.socket:
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
            pending.callback(sock.close)
            if self.tls_context is not None:
                sock = self.tls_context.wrap_socket(sock, server_hostname=self.host)
                pending.callback(sock.close)
        except OSError as exc:
            message = f"WebSocket 连接失败 {self.host}:{self.port}"
            raise NetworkError(message, detail=str(exc)) from exc
        return sock

    def _handshake(self, sock: socket.socket) -> None:
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Protocol: elink-control\r\n"
            "\r\n"
        )
        sock.sendall(request.encode())
        lines = _read_response(sock)
        if "101" not in lines[0]:
            message = "WebSocket 握手失败"
            raise NetworkError(message, detail=lines[0])

        headers: dict[str, str] = {}
        for line in lines[1:]:
            name, separator, value = line.partition(":")
            if separator:
                headers[name.strip().lower()] = value.strip()
        expected = build_accept_key(key)
        if not hmac.compare_digest(headers.get("sec-websocket-accept", ""), expected):
            message = "WebSocket Accept 校验失败"
            raise NetworkError(message)


def _read_response(sock: socket.socket) -> list[str]:
    response = bytearray()
    while b"\r\n\r\n" not in response:
        chunk = sock.recv(1024)
        if not chunk:
            message = "WebSocket 握手被拒绝"
            raise NetworkError(message)
        response.extend(chunk)
        if len(response) > _MAX_RESPONSE:
            message = "WebSocket 握手响应异常"
            raise NetworkError(message)
    return response.decode("latin-1").splitlines()


def build_accept_key(client_key: str) -> str:
    """按 RFC 6455 计算握手响应.

    Returns:
        Base64 编码的 ``Sec-WebSocket-Accept`` 字段值。

    """
    # RFC 6455 mandates SHA-1 here; this is a handshake identifier, not a
    # password or signature.  ``usedforsecurity=False`` documents the intent
    # and prevents security scanners from treating it as a cryptographic hash.
    digest = hashlib.sha1((client_key + GUID).encode(), usedforsecurity=False).digest()
    return base64.b64encode(digest).decode()


class WebSocketServerChannel(_WebSocketChannel):
    """服务端一侧的 WebSocket 控制通道（浏览器 / 移动端用）.

    与客户端通道的差别只有两点：握手方向相反、发出的帧**不能掩码**
    （浏览器发来的帧则一定掩码，由 :class:`FrameReader` 处理）。
    """

    kind: ClassVar[str] = "websocket-server"
    _masked = False
    _reader_name = "ws-server-rx"
    _disconnected = "WebSocket 服务端通道未连接"

    def __init__(self, bus: EventBus | None = None) -> None:
        """等待上层提交已接入的连接."""
        super().__init__(bus)
        self.peer = ""

    def accept(self, sock: socket.socket, client_key: str, *, peer: str = "") -> None:
        """完成握手并把连接转入读循环.

        Raises:
            NetworkError: 客户端没有提供握手键。

        """
        if not client_key:
            message = "WebSocket 缺少 Sec-WebSocket-Key"
            raise NetworkError(message)
        response = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {build_accept_key(client_key)}\r\n"
            "Sec-WebSocket-Protocol: elink-control\r\n"
            "\r\n"
        )
        sock.sendall(response.encode("ascii"))
        self.peer = peer
        self._start(sock)
        logger.info("WebSocket 控制通道已接入: %s", peer or "<unknown>")

    @override
    def open(self) -> None:
        """拒绝没有客户端握手信息的主动连接.

        Raises:
            NetworkError: 服务端必须使用 accept。

        """
        message = "服务端通道请用 accept(sock, key) 建立连接"
        raise NetworkError(message)
