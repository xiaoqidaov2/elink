# Copyright (c) 2026 Elink contributors
"""TCP 控制通道.

TCP 是控制通道最直接的承载：可靠、保序、无需额外封装。代价是「没有应用层
心跳就会被中间设备静默断开」，所以这里内置 ping/pong 保活，并把超时视为断链。

发送侧使用独立线程和有界队列，可靠消息积压超限或写失败时关闭连接，
让上层走重连（``session/reconnect.py``）。
"""

from __future__ import annotations

import queue
import socket
import ssl
import threading
import time
from contextlib import suppress
from dataclasses import KW_ONLY, dataclass, replace
from typing import TYPE_CHECKING, ClassVar

from backend.control_channel import protocol
from backend.control_channel.base import ChannelState, ControlChannel
from backend.errors.network import TransportClosedError
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections import deque

    from backend.control_channel.udp_motion import UdpMotionChannel
    from backend.event.bus import EventBus

_Outgoing = protocol.InputEvent | bytes | None
_MOTION_LIMIT = 32767

logger = get_logger(__name__)


class _ControlQueue(queue.Queue[_Outgoing]):
    """Only adjacent motion in the same capture epoch may be combined."""

    queue: deque[_Outgoing]

    def discard_pending(self) -> None:
        """Release unsent items after shutdown has stopped all producers."""
        while True:
            try:
                self.get_nowait()
            except queue.Empty:
                return
            self.task_done()

    def _put(self, item: _Outgoing) -> None:
        if self.queue and isinstance(item, protocol.InputEvent):
            merged = self._merge(self.queue[-1], item)
            if merged is not None:
                self.queue[-1] = merged
                # Queue.put increments the counter even when no new item was appended.
                self.unfinished_tasks -= 1
                return
        super()._put(item)

    @staticmethod
    def _merge(previous: _Outgoing, item: protocol.InputEvent) -> protocol.InputEvent | None:
        if (
            item.event_type is not protocol.EventType.MOUSE_MOVE
            or not isinstance(previous, protocol.InputEvent)
            or previous.event_type is not protocol.EventType.MOUSE_MOVE
            or previous.extra != item.extra
        ):
            return None
        mode = item.extra.get("coordinates")
        if mode == "normalized":
            return item
        if mode == "relative":
            x, y = previous.x + item.x, previous.y + item.y
            if abs(x) <= _MOTION_LIMIT and abs(y) <= _MOTION_LIMIT:
                return replace(item, x=x, y=y)
        return None


@dataclass(eq=False, repr=False)
class TcpControlChannel(ControlChannel):
    """双向、保序的控制连接，单独的线程负责读写."""

    kind: ClassVar[str] = "tcp"

    host: str = "127.0.0.1"
    port: int = 7000
    _: KW_ONLY
    server_side: bool = False
    tls_context: ssl.SSLContext | None = None
    timeout_s: float = 10.0
    heartbeat_s: float = 5.0
    bus: EventBus | None = None

    def __post_init__(self) -> None:
        """Initialize the queue and worker state before connecting."""
        super().__init__(self.bus)
        self._socket: socket.socket | None = None
        self._listener: socket.socket | None = None
        self._reader: threading.Thread | None = None
        self._writer: threading.Thread | None = None
        self._outbox = _ControlQueue(maxsize=512)
        self.motion: UdpMotionChannel | None = None
        self._stopping = threading.Event()
        self._connected = threading.Event()
        self._listening = threading.Event()

    # ---- 生命周期 ----
    def open(self) -> None:
        """建立单次控制连接，握手成功后才启动读写线程.

        Raises:
            TransportClosedError: 连接已停止或无法建立。

        """
        with self._lock:
            if self._stopping.is_set() or self.state != ChannelState.CLOSED:
                message = "控制通道已停止或正在使用"
                raise TransportClosedError(message)
            self.state = ChannelState.CONNECTING
        try:
            sock = self._connect()
            # A blocking recv never reaches a post-read heartbeat check on a silent peer.
            sock.settimeout(self.heartbeat_s * 3 if self.heartbeat_s > 0 else None)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._start_io(sock)
        except TransportClosedError:
            self._shutdown(failed=not self._stopping.is_set())
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            self._shutdown(failed=not self._stopping.is_set())
            message = f"TCP 控制通道连接失败 {self.host}:{self.port}"
            raise TransportClosedError(message, detail=str(exc)) from exc
        logger.info("TCP 控制通道已建立: %s:%d", self.host, self.port)

    def _connect(self) -> socket.socket:
        sock = (
            self._open_server()
            if self.server_side
            else socket.create_connection(
                (self.host, self.port),
                timeout=self.timeout_s,
            )
        )
        with self._lock:
            if self._stopping.is_set():
                sock.close()
                message = "控制通道已停止"
                raise TransportClosedError(message)
            # Publish ownership before configuring TLS so open() can unwind every failure.
            self._socket = sock
            if self.tls_context is not None:
                sock.settimeout(self.timeout_s)
                sock = self.tls_context.wrap_socket(
                    sock,
                    server_side=self.server_side,
                    server_hostname=None if self.server_side else self.host,
                    do_handshake_on_connect=False,
                )
                self._socket = sock
        if isinstance(sock, ssl.SSLSocket):
            sock.do_handshake()
        return sock

    def _start_io(self, sock: socket.socket) -> None:
        with self._lock:
            if self._stopping.is_set():
                message = "控制通道已停止"
                raise TransportClosedError(message)
            self._reader = threading.Thread(
                target=self._read_loop,
                args=(sock,),
                name="tcp-control-rx",
                daemon=True,
            )
            self._writer = threading.Thread(
                target=self._write_loop,
                args=(sock,),
                name="tcp-control-tx",
                daemon=True,
            )
            self.state = ChannelState.OPEN
            self._writer.start()
            self._reader.start()
            self._connected.set()

    def _open_server(self) -> socket.socket:
        with self._lock:
            if self._stopping.is_set():
                message = "控制通道已停止"
                raise TransportClosedError(message)
            listener = self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((self.host, self.port))
            listener.listen(1)
            self.port = listener.getsockname()[1]
            return self._accept(listener)
        finally:
            self._listening.clear()
            with self._lock:
                self._listener = None
            with suppress(OSError):
                listener.close()

    def _accept(self, listener: socket.socket) -> socket.socket:
        listener.settimeout(0.2)
        self._listening.set()
        deadline = time.monotonic() + self.timeout_s
        while not self._stopping.is_set():
            try:
                client, address = listener.accept()
            except TimeoutError as exc:
                if time.monotonic() >= deadline:
                    message = "等待控制通道连接超时"
                    raise TransportClosedError(message) from exc
            else:
                logger.info("TCP 控制通道对端接入: %s", address)
                return client
        message = "控制通道已停止"
        raise TransportClosedError(message)

    def close(self) -> None:
        """关闭两条数据流并唤醒阻塞的读写线程."""
        self._shutdown(failed=False)

    def _shutdown(self, *, failed: bool) -> None:
        with self._lock:
            if self._stopping.is_set():
                if not failed:
                    self.state = ChannelState.CLOSED
                return
            self._stopping.set()
            self.state = ChannelState.FAILED if failed else ChannelState.CLOSED
            self._connected.clear()
            listener, self._listener = self._listener, None
            sock, self._socket = self._socket, None
            motion, self.motion = self.motion, None
        self._outbox.discard_pending()
        if self._writer is not None and self._writer is not threading.current_thread():
            self._outbox.put_nowait(None)
        if listener is not None:
            with suppress(OSError):
                listener.close()
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                sock.close()
        if motion is not None:
            motion.close()

    def wait_listening(self, timeout_s: float | None = None) -> bool:
        """等待服务端开始监听，端口为零时可通过 port 读取分配结果.

        Returns:
            是否在指定期限内进入监听状态。

        """
        return self._listening.wait(self.timeout_s if timeout_s is None else timeout_s)

    def wait_connected(self, timeout_s: float | None = None) -> bool:
        """等待连接握手完成并启动收发线程.

        Returns:
            是否在指定期限内建立连接。

        """
        return self._connected.wait(self.timeout_s if timeout_s is None else timeout_s)

    # ---- 收发 ----
    def attach_motion(self, motion: UdpMotionChannel) -> None:
        """接管已启动的移动通道，若连接已结束则立即释放.

        Raises:
            TransportClosedError: 控制连接已断开或移动通道已存在。

        """
        with self._lock:
            if self.state == ChannelState.OPEN and self.motion is None:
                self.motion = motion
                return
        motion.close()
        message = "控制通道无法接管移动通道"
        raise TransportClosedError(message)

    def send_event(self, event: protocol.InputEvent) -> None:
        """仅将移动与手柄事件交给已协商的独立通道."""
        motion = self.motion
        if motion is not None and event.event_type in {
            protocol.EventType.MOUSE_MOVE,
            protocol.EventType.GAMEPAD,
        }:
            motion.send_event(event)
            return
        self.send_reliable_event(event)

    def send_reliable_event(self, event: protocol.InputEvent) -> None:
        """将事件字段快照加入可靠发送队列."""
        self._enqueue(replace(event, extra=event.extra.copy()))

    def _enqueue(self, value: bytes | protocol.InputEvent) -> None:
        with self._lock:
            if self.state != ChannelState.OPEN or self._socket is None:
                message = "控制通道未连接"
                raise TransportClosedError(message)
            try:
                self._outbox.put_nowait(value)
            except queue.Full as exc:
                overflow = exc
            else:
                return
        self._shutdown(failed=True)
        message = "可靠控制消息积压超限"
        raise TransportClosedError(message) from overflow

    def _write(self, data: bytes) -> None:
        self._enqueue(data)

    def _write_loop(self, sock: socket.socket) -> None:
        while True:
            item = self._outbox.get()
            try:
                if item is None:
                    return
                if self._stopping.is_set():
                    continue
                sock.sendall(item if isinstance(item, bytes) else self._encode_event(item))
            except (OSError, ValueError, TypeError, protocol.ProtocolError) as exc:
                logger.debug("控制通道写失败: %s", exc)
                self._shutdown(failed=True)
                return
            finally:
                self._outbox.task_done()

    def _encode_event(self, event: protocol.InputEvent) -> bytes:
        data = protocol.encode_json(event)
        with self._lock:
            self.sent_bytes += len(data)
        return data

    def _read_loop(self, sock: socket.socket) -> None:
        failed = False
        try:
            self._receive(sock)
        except (OSError, TransportClosedError, protocol.ProtocolError) as exc:
            failed = True
            logger.debug("控制通道读循环结束: %s", exc)
        finally:
            if not self._stopping.is_set():
                self._shutdown(failed=failed)

    def _receive(self, sock: socket.socket) -> None:
        decoder = protocol.FrameDecoder()
        while not self._stopping.is_set():
            chunk = sock.recv(8192)
            if not chunk:
                return
            for frame_type, payload in decoder.push(chunk):
                if frame_type is protocol.FrameType.JSON:
                    self._dispatch(payload)
                elif frame_type is protocol.FrameType.PING:
                    self._enqueue(protocol.encode_frame(protocol.FrameType.PONG, payload))

    def send_ping(self) -> None:
        """将一次心跳排在既有可靠事件之后."""
        self._enqueue(protocol.encode_frame(protocol.FrameType.PING, b"ka"))
