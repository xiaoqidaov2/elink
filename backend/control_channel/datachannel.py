# Copyright (c) 2026 Elink contributors
"""WebRTC DataChannel 控制通道.

DataChannel 本身是「消息型」的（不会粘包），但不同实现有两种风格：

- 同步回调风格（大多数 Python 绑定）：``send(bytes)`` + ``on_message`` 回调；
- 异步风格：``send`` 返回可等待的对象。

这里用「鸭子类型 + 适配器」把两种都接上：只要能 ``send``、并且能被挂上
消息回调，就是合法后端。底层框架的差异不该污染控制协议。
"""

from __future__ import annotations

import asyncio
import inspect
from concurrent.futures import CancelledError as FutureCancelledError
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar

from backend.control_channel import protocol
from backend.control_channel.base import ChannelState, ControlChannel
from backend.control_channel.udp_motion import GamepadOrder
from backend.errors.network import TransportClosedError
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from aiortc import RTCDataChannel

    from backend.event.bus import EventBus

_PENDING_LIMIT = 512
_BUFFER_LIMIT = 256 * 1024

logger = get_logger(__name__)


class DataChannelControlChannel(ControlChannel):
    """适配同步或异步发送，以及两种消息回调签名."""

    kind: ClassVar[str] = "datachannel"

    def __init__(
        self,
        channel: object,
        *,
        bus: EventBus | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        """显式传入的事件循环由调用方管理."""
        super().__init__(bus)
        self.channel = channel
        self._loop = loop
        self._decoder = protocol.FrameDecoder()
        self._sends: set[asyncio.Future[object]] = set()
        self._closed = False

    def open(self) -> None:
        """绑定消息回调.

        Raises:
            TransportClosedError: 底层没有提供监听接口。

        """
        attach: Callable[[str, Callable[..., None]], object] | None = getattr(
            self.channel,
            "on",
            None,
        ) or getattr(self.channel, "set_listener", None)
        if not callable(attach):
            message = "DataChannel 后端缺少消息回调接口（需要 on/set_listener）"
            raise TransportClosedError(message)
        with self._lock:
            if self._closed:
                message = "DataChannel 已关闭"
                raise TransportClosedError(message)
            if self.state == ChannelState.OPEN:
                return
            attach("message", self._on_channel_message)
            self.state = ChannelState.OPEN

    def close(self) -> None:
        """停止待发送任务，底层关闭失败也不再接受新消息."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self.state = ChannelState.CLOSED
            pending = tuple(self._sends)
        current = _running_loop()
        for task in pending:
            loop = task.get_loop()
            if task.done() or loop.is_closed():
                continue
            if loop is current or not loop.is_running():
                task.cancel()
            else:
                # The owner can close the loop between is_running() and scheduling.
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(task.cancel)
        close: Callable[[], object] | None = getattr(self.channel, "close", None)
        if callable(close):
            close()

    def _write(self, data: bytes) -> None:
        send: Callable[[bytes], object] | None = getattr(self.channel, "send", None)
        if not callable(send):
            message = "DataChannel 后端缺少 send 接口"
            raise TransportClosedError(message)
        try:
            result = send(data)
            if inspect.isawaitable(result):
                self._submit(result)
        except (OSError, RuntimeError, FutureCancelledError) as exc:
            with self._lock:
                if not self._closed:
                    self.state = ChannelState.FAILED
            message = "DataChannel 发送失败"
            raise TransportClosedError(message, detail=str(exc)) from exc

    def _submit(self, result: Awaitable[object]) -> None:
        current = _running_loop()
        loop = self._loop or current
        if loop is None:
            asyncio.run(self._wait_send(result))
        elif loop is current:
            self._schedule(result).add_done_callback(self._sent)
        elif loop.is_running():
            self._send_threadsafe(result, loop)
        elif current is None and not loop.is_closed():
            loop.run_until_complete(self._wait_send(result))
        else:
            if inspect.iscoroutine(result):
                result.close()
            message = "DataChannel 发送循环未运行"
            raise RuntimeError(message)

    def _send_threadsafe(
        self,
        result: Awaitable[object],
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        wait = self._wait_send(result)
        try:
            future = asyncio.run_coroutine_threadsafe(wait, loop)
        except RuntimeError:
            wait.close()
            if inspect.iscoroutine(result):
                result.close()
            raise
        try:
            future.result(timeout=5)
        except TimeoutError:
            future.cancel()
            raise

    def _schedule(self, result: Awaitable[object]) -> asyncio.Future[object]:
        # Schedule the actual coroutine. Cancelling a wrapper before its first
        # step would leave the nested send coroutine unawaited.
        task = asyncio.ensure_future(result)
        with self._lock:
            if self.state != ChannelState.OPEN:
                task.cancel()
            self._sends.add(task)
        return task

    async def _wait_send(self, result: Awaitable[object]) -> None:
        task = self._schedule(result)
        try:
            await task
        finally:
            with self._lock:
                self._sends.discard(task)

    def _sent(self, task: asyncio.Future[object]) -> None:
        with self._lock:
            self._sends.discard(task)
            if not task.cancelled() and (error := task.exception()) is not None:
                if self.state == ChannelState.OPEN:
                    self.state = ChannelState.FAILED
                logger.error("DataChannel 异步发送失败", exc_info=error)

    def _on_channel_message(self, *args: object) -> None:
        if self.state != ChannelState.OPEN:
            return
        data = _message_bytes(args[-1]) if args else None
        if data is None:
            return
        if not self._decoder.pending and data.lstrip().startswith(b"{"):
            self._dispatch(data)
            return
        self._dispatch_frames(data)

    def _dispatch_frames(self, data: bytes) -> None:
        try:
            frames = self._decoder.push(data)
        except protocol.ProtocolError:
            logger.warning("忽略无效 DataChannel 帧")
            return
        for frame_type, body in frames:
            if frame_type is protocol.FrameType.JSON:
                self._dispatch(body)


def _message_bytes(payload: object) -> bytes | None:
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, bytearray):
        return bytes(payload)
    return None


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


@dataclass(slots=True)
class _MotionStats:
    epoch: int | None
    queued: int = 0
    merged: int = 0
    submitted: int = 0
    dropped: int = 0

    def record_submission(self, *, sent: bool) -> None:
        if sent:
            self.submitted += 1
        else:
            self.dropped += 1


@dataclass(slots=True)
class _PendingMove:
    stats: _MotionStats
    data: bytes


class RtcControlChannel(ControlChannel):
    """aiortc channels are owned exclusively by their asyncio thread."""

    kind: ClassVar[str] = "webrtc"

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        failure: Callable[[Exception], None],
    ) -> None:
        """Keep one ordered control stream and one movement stream per peer."""
        super().__init__()
        self.loop, self.failure = loop, failure
        self.state = ChannelState.CONNECTING
        self.channels: dict[str, RTCDataChannel] = {}
        self._pending = 0
        self._latest_move: _PendingMove | None = None
        self._motion_stats: _MotionStats | None = None
        self._submitted = {"control": 0, "motion": 0}
        self._received = {"control": 0, "motion": 0}
        self.order = GamepadOrder()

    def attach(self, channel: RTCDataChannel) -> None:
        """Register a negotiated channel on the asyncio thread.

        Raises:
            TransportClosedError: A channel is duplicated or has an unknown label.

        """
        label = channel.label
        with self._lock:
            if self.state == ChannelState.CLOSED:
                channel.close()
                return
            if label not in self._received or label in self.channels:
                message = "无效或重复的数据通道"
                raise TransportClosedError(message)
            self.channels[label] = channel

        def receive(data: bytes | str) -> None:
            self._message(data, label)

        channel.on("message", receive)
        channel.on("close", self.close)
        channel.on("open", self.open)
        self.open()

    def open(self) -> None:
        """Enable dispatch once both streams are connected."""
        with self._lock:
            if self.state != ChannelState.CONNECTING:
                return
            if self.channels.keys() == self._received.keys() and all(
                channel.readyState == "open" for channel in self.channels.values()
            ):
                self.state = ChannelState.OPEN

    def _message(self, data: bytes | str, label: str) -> None:
        if not isinstance(data, bytes):
            return
        with self._lock:
            if self.state != ChannelState.OPEN:
                return
            self._received[label] += 1
        try:
            frames = protocol.FrameDecoder().push(data)
        except protocol.ProtocolError:
            logger.warning("忽略无效 WebRTC 控制帧")
            return
        for kind, payload in frames:
            if kind is not protocol.FrameType.JSON:
                continue
            try:
                event = protocol.decode_json(payload)
            except protocol.ProtocolError:
                logger.warning("忽略无效 WebRTC 控制消息")
                continue
            if self.order.accept(event):
                self._deliver(event, len(payload))

    def snapshot(self) -> dict[str, object]:
        """Sample both streams under the same lock.

        Returns:
            Detached counters and, when available, the current motion epoch's totals.

        """
        with self._lock:
            snapshot: dict[str, object] = {
                "pending": self._pending,
                "tx": self._submitted.copy(),
                "rx": self._received.copy(),
                "buffered": {k: v.bufferedAmount for k, v in self.channels.items()},
            }
            stats = self._motion_stats
            if stats is not None:
                snapshot.update(
                    epoch=stats.epoch,
                    queued=stats.queued,
                    merged=stats.merged,
                    submitted=stats.submitted,
                    dropped=stats.dropped,
                )
            return snapshot

    def _send(
        self,
        label: str,
        data: bytes,
        *,
        move: protocol.InputEvent | None = None,
    ) -> None:
        with self._lock:
            if self.state != ChannelState.OPEN:
                message = "WebRTC 控制通道未连接"
                raise TransportClosedError(message)
            if move is None:
                self._queue(label, data)
                return
            epoch = move.extra.get("epoch")
            stats = self._motion_stats
            if stats is None or stats.epoch != epoch:
                stats = self._motion_stats = _MotionStats(epoch)
            slot = None
            if label == "motion" and move.extra.get("coordinates") == "normalized":
                previous = self._latest_move
                if previous is not None and previous.stats is stats:
                    previous.data = data
                    stats.merged += 1
                    return
                slot = _PendingMove(stats, data)
            self._queue(label, data, slot, stats)

    def _queue(
        self,
        label: str,
        data: bytes,
        slot: _PendingMove | None = None,
        stats: _MotionStats | None = None,
    ) -> None:
        if self._pending >= _PENDING_LIMIT:
            message = "可靠控制消息积压超限"
            raise TransportClosedError(message)
        # A reliable event or a relative move ends the previous coalescing interval.
        self._latest_move = slot
        self._pending += 1
        if stats is not None:
            stats.queued += 1
        try:
            self.loop.call_soon_threadsafe(lambda: self._submit(label, data, slot, stats))
        except RuntimeError as exc:
            self._pending -= 1
            self._latest_move = None
            if stats is not None:
                stats.queued -= 1
            self.state = ChannelState.FAILED
            message = "WebRTC 发送循环已关闭"
            raise TransportClosedError(message) from exc

    def _submit(
        self,
        label: str,
        data: bytes,
        slot: _PendingMove | None,
        stats: _MotionStats | None,
    ) -> None:
        try:
            with self._lock:
                sent = self._transmit(label, data, slot)
                if stats is not None:
                    stats.record_submission(sent=sent)
        except Exception as exc:
            with self._lock:
                if self.state == ChannelState.CLOSED:
                    return
                self.state = ChannelState.FAILED
            logger.debug("WebRTC 发送失败", exc_info=True)
            self.failure(exc)
        finally:
            with self._lock:
                self._pending -= 1

    def _transmit(self, label: str, data: bytes, slot: _PendingMove | None) -> bool:
        if self.state != ChannelState.OPEN:
            return False
        if slot is not None:
            data = slot.data
            if self._latest_move is slot:
                self._latest_move = None
        channel = self.channels[label]
        overloaded = channel.bufferedAmount > _BUFFER_LIMIT
        if label == "motion" and overloaded:
            return False
        if channel.readyState != "open":
            message = "WebRTC 控制通道已关闭"
            raise TransportClosedError(message)
        if overloaded:
            message = "可靠控制缓冲超限"
            raise TransportClosedError(message)
        channel.send(data)
        self._submitted[label] += 1
        return True

    def _write(self, data: bytes) -> None:
        self._send("control", data)

    def send_command(self, command: protocol.ControlCommand) -> None:
        """Duplicate only epoch-checked focus recovery retries on the second stream."""
        data = protocol.encode_json(command)
        self.send_raw(data)
        # An ordered SCTP stream may hold every retry behind a missing message.
        if command.name == "input_focus" and _is_focus_retry(command.args):
            self._send("motion", data)

    def send_event(self, event: protocol.InputEvent) -> None:
        """Keep motion independent from the ordered button and keyboard stream."""
        event = self.order.prepare(event)
        label = (
            "motion"
            if event.event_type in {protocol.EventType.MOUSE_MOVE, protocol.EventType.GAMEPAD}
            else "control"
        )
        self._send(
            label,
            protocol.encode_json(event),
            move=event if event.event_type == protocol.EventType.MOUSE_MOVE else None,
        )

    def send_reliable_event(self, event: protocol.InputEvent) -> None:
        """Force an event onto the ordered stream."""
        self._send("control", protocol.encode_json(event), move=event)

    def send_ping(self) -> None:
        """SCTP manages its own liveness without application pings."""

    def close(self) -> None:
        """Stop queued delivery before scheduling transport shutdown."""
        with self._lock:
            if self.state == ChannelState.CLOSED:
                return
            self.state = ChannelState.CLOSED
            self._latest_move = None
            channels = tuple(self.channels.values())
        if not self.loop.is_closed():
            for channel in channels:
                if channel.readyState != "closed":
                    with suppress(RuntimeError):
                        self.loop.call_soon_threadsafe(channel.close)


def _is_focus_retry(args: object) -> bool:
    match args:
        case dict({"epoch": int() as epoch, "retry": True, "recover": True, "active": True}):
            return type(epoch) is int
        case _:
            return False
