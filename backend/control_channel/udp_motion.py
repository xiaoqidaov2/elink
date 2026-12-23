# Copyright (c) 2026 Elink contributors
"""Authenticated, sequenced motion for an already negotiated SRT session."""

from __future__ import annotations

import hmac
import socket
import threading
from contextlib import suppress
from dataclasses import KW_ONLY, InitVar, dataclass, replace
from typing import TYPE_CHECKING

from backend.errors.network import TransportClosedError

from .protocol import (
    HEADER,
    MAGIC,
    VERSION,
    EventType,
    FrameType,
    InputEvent,
    ProtocolError,
    decode_json,
    encode_json,
)

if TYPE_CHECKING:
    from collections.abc import Callable

_MAC_SIZE = 32
_MAX_MOTION_BYTES = 4096


class MotionSender:
    """Maintain the cumulative relative displacement for one capture epoch."""

    def __init__(self) -> None:
        """Start without a cached movement."""
        self.epoch: int | None = None
        self.sequence = 0
        self.total = [0, 0]
        self.latest: InputEvent | None = None

    def prepare(self, event: InputEvent) -> InputEvent:
        """Advance the movement sequence, resetting displacement on epoch changes.

        Returns:
            A numbered event with cumulative displacement for relative coordinates.

        """
        epoch = event.extra.get("epoch")
        if epoch != self.epoch:
            self.epoch = epoch
            self.sequence = 0
            self.total = [0, 0]
        self.sequence += 1
        extra = {**event.extra, "motion_seq": self.sequence}
        if event.extra.get("coordinates") == "relative":
            self.total[0] += event.x
            self.total[1] += event.y
            extra["motion_total"] = list(self.total)
        self.latest = replace(event, extra=extra)
        return self.latest


class GamepadOrder:
    """Track the most recent controller state independently for each device."""

    def __init__(self) -> None:
        """Use distinct counters for transmitted and received states."""
        self.sequence = 0
        self.received: dict[int, int] = {}

    def prepare(self, event: InputEvent) -> InputEvent:
        """Advance the transmit sequence only for gamepad events.

        Returns:
            A numbered controller state or the original non-gamepad event.

        """
        if event.event_type == EventType.GAMEPAD:
            self.sequence += 1
            return replace(event, extra={**event.extra, "state_seq": self.sequence})
        return event

    def accept(self, event: object) -> bool:
        """Record the newest valid sequence per controller.

        Returns:
            False for malformed or stale controller states, True for other messages.

        """
        if not isinstance(event, InputEvent) or event.event_type != EventType.GAMEPAD:
            return True
        sequence, index = event.extra.get("state_seq"), event.extra.get("index", 0)
        if (
            type(sequence) is not int
            or type(index) is not int
            or sequence <= self.received.get(index, 0)
        ):
            return False
        self.received[index] = sequence
        return True


@dataclass(eq=False, repr=False)
class UdpMotionChannel:
    """Carry authenticated pointer and controller events for a single session."""

    host: str
    port: int
    token: InitVar[str]
    receive: Callable[[InputEvent], None]
    _: KW_ONLY
    server: bool = False
    peer: str | None = None

    def __post_init__(self, token: str) -> None:
        """Encode the token once for this session and initialize packet ordering."""
        self.key = token.encode("ascii")
        self.socket: socket.socket | None = None
        self.closed = threading.Event()
        self.worker: threading.Thread | None = None
        self.order = GamepadOrder()
        self._lock = threading.Lock()

    def open(self) -> None:
        """Open the session socket and start its single receiver.

        Raises:
            TransportClosedError: The motion channel has already been closed.
            OSError: The local socket could not be bound or configured.
            OverflowError: The port is outside the range accepted by the socket.
            ValueError: An address or socket parameter is invalid.
            RuntimeError: The receiver thread could not start.

        """
        with self._lock:
            if self.socket is not None:
                return
            if self.closed.is_set():
                message = "移动通道已关闭"
                raise TransportClosedError(message)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.bind((self.host, self.port) if self.server else ("", 0))
                sock.settimeout(0.2)
                worker = threading.Thread(
                    target=self._read,
                    args=(sock,),
                    name="udp-motion",
                    daemon=True,
                )
                self.socket = sock
                worker.start()
            except (OSError, RuntimeError, OverflowError, ValueError):
                self.socket = None
                with suppress(OSError):
                    sock.close()
                raise
            self.worker = worker

    def send_event(self, event: InputEvent) -> None:
        """Send one complete event per datagram.

        Raises:
            TransportClosedError: The session socket is not open.
            ValueError: The encoded message exceeds the datagram budget.

        """
        sock = self.socket
        if sock is None:
            message = "移动通道未连接"
            raise TransportClosedError(message)
        data = encode_json(self.order.prepare(event))
        if len(data) > _MAX_MOTION_BYTES:
            message = "移动消息过长"
            raise ValueError(message)
        sock.sendto(hmac.digest(self.key, data, "sha256") + data, (self.host, self.port))

    def _decode(self, data: bytes) -> InputEvent | None:
        if not _MAC_SIZE + HEADER.size <= len(data) <= _MAC_SIZE + _MAX_MOTION_BYTES:
            return None
        frame = memoryview(data)[_MAC_SIZE:]
        if not hmac.compare_digest(data[:_MAC_SIZE], hmac.digest(self.key, frame, "sha256")):
            return None
        magic, version, kind, _, length = HEADER.unpack_from(frame)
        if (magic, version, kind) != (MAGIC, VERSION, FrameType.JSON):
            return None
        if length != len(frame) - HEADER.size:
            return None
        event = decode_json(data[_MAC_SIZE + HEADER.size :])
        if not isinstance(event, InputEvent) or event.event_type not in {
            EventType.MOUSE_MOVE,
            EventType.GAMEPAD,
        }:
            return None
        return event if self.order.accept(event) else None

    def _read(self, sock: socket.socket) -> None:
        while not self.closed.is_set():
            try:
                data, address = sock.recvfrom(8192)
            except TimeoutError:
                continue
            except OSError:
                break
            if self.peer and address[0] != self.peer:
                continue
            try:
                event = self._decode(data)
            except ProtocolError:
                continue
            if event is not None and not self.closed.is_set():
                self.receive(event)

    def close(self) -> None:
        """Stop receiving and detach the socket before joining the worker."""
        with self._lock:
            self.closed.set()
            sock, self.socket = self.socket, None
            worker = self.worker
        try:
            if sock is not None:
                sock.close()
        finally:
            if worker is not None and worker is not threading.current_thread():
                worker.join(timeout=1)
