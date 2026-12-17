"""WebRTC DataChannel 控制通道。

DataChannel 本身是「消息型」的（不会粘包），但不同实现有两种风格：

- 同步回调风格（大多数 Python 绑定）：``send(bytes)`` + ``on_message`` 回调；
- 异步风格（aiortc 等）：``send`` 是协程。

这里用「鸭子类型 + 适配器」把两种都接上：只要能 ``send``、并且能被挂上
消息回调，就是合法后端。底层框架的差异不该污染控制协议。
"""

from __future__ import annotations

import asyncio
import inspect
import threading

from backend.control_channel import protocol
from backend.control_channel.base import ChannelState, ControlChannel
from backend.errors.network import TransportClosedError
from backend.event.bus import EventBus
from backend.logging.logger import get_logger

logger = get_logger(__name__)


class DataChannelControlChannel(ControlChannel):
    kind = "datachannel"

    def __init__(
        self, channel, *, bus: EventBus | None = None, loop: asyncio.AbstractEventLoop | None = None
    ) -> None:
        super().__init__(bus)
        self.channel = channel
        self._loop = loop
        self._decoder = protocol.FrameDecoder()

    def open(self) -> None:
        attach = getattr(self.channel, "on", None) or getattr(self.channel, "set_listener", None)
        if attach is None:
            raise TransportClosedError("DataChannel 后端缺少消息回调接口（需要 on/set_listener）")
        attach("message", self._on_channel_message)
        self.state = ChannelState.OPEN
        logger.info("DataChannel 控制通道已就绪")

    def close(self) -> None:
        close = getattr(self.channel, "close", None)
        if callable(close):
            close()
        self.state = ChannelState.CLOSED

    def _write(self, data: bytes) -> None:
        """DataChannel 是消息型的，data 已经是完整协议帧，直接交给后端。"""
        self.send_raw(data)

    def send_raw(self, data: bytes) -> None:
        """DataChannel 是消息型的，直接发协议帧即可（无需再包一层长度）。"""
        if self.state != ChannelState.OPEN:
            raise protocol.ProtocolError(f"控制通道未就绪: {self.state}")
        send = getattr(self.channel, "send", None)
        if send is None:
            raise TransportClosedError("DataChannel 后端缺少 send 接口")
        try:
            result = send(data)
        except OSError as exc:
            self.state = ChannelState.FAILED
            raise TransportClosedError("DataChannel 发送失败", detail=str(exc)) from exc
        if inspect.isawaitable(result):
            loop = self._loop or _get_loop()
            if loop.is_running():
                asyncio.run_coroutine_threadsafe(result, loop).result(timeout=5)
            else:  # 没有运行中的事件循环：直接跑完
                asyncio.run(_await(result))
        self.sent_bytes += len(data)

    def _on_channel_message(self, *args) -> None:
        """兼容 ``(message)`` / ``(channel, message)`` 两种回调签名。"""
        payload = args[-1] if args else b""
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        if not isinstance(payload, (bytes, bytearray)):
            logger.debug("忽略非字节消息: %r", type(payload))
            return

        frames = self._decoder.push(bytes(payload))
        if frames:
            for frame_type, data in frames:
                if frame_type is protocol.FrameType.JSON:
                    self._dispatch(data)
        else:
            # 对端可能直接发裸 JSON（不是我们的帧格式）：兜底当 JSON 处理
            try:
                self._dispatch(bytes(payload))
            except protocol.ProtocolError:
                logger.debug("无法解析的 DataChannel 消息，已忽略")


def _get_loop() -> asyncio.AbstractEventLoop:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        threading.Thread(target=loop.run_forever, name="datachannel-loop", daemon=True).start()
        return loop


async def _await(awaitable):
    return await awaitable


class RtcControlChannel(ControlChannel):
    """aiortc channels are owned exclusively by their asyncio thread."""

    kind = "webrtc"

    def __init__(self, loop, failure):
        super().__init__()
        self.loop, self.failure = loop, failure
        self.channels = {}
        self._pending = 0
        self._latest_move = None
        self._motion_stats = {}
        self._submitted = {"control": 0, "motion": 0}
        self._received = {"control": 0, "motion": 0}
        from .udp_motion import GamepadOrder

        self.order = GamepadOrder()

    def attach(self, channel):
        if channel.label not in {"control", "motion"} or channel.label in self.channels:
            raise TransportClosedError("无效或重复的数据通道")
        self.channels[channel.label] = channel
        channel.on("message", lambda data: self._message(data, channel.label))
        channel.on("close", lambda: setattr(self, "state", ChannelState.CLOSED))
        channel.on("open", self.open)
        self.open()

    def open(self):
        if len(self.channels) == 2 and all(c.readyState == "open" for c in self.channels.values()):
            self.state = ChannelState.OPEN

    def _message(self, data, label):
        if not isinstance(data, bytes):
            return
        self._received[label] += 1
        for kind, payload in protocol.FrameDecoder().push(data):
            if kind == protocol.FrameType.JSON:
                event = protocol.decode_json(payload)
                if self.order.accept(event):
                    self._dispatch(payload)

    def snapshot(self):
        with self._lock:
            return dict(
                self._motion_stats,
                pending=self._pending,
                tx=self._submitted.copy(),
                rx=self._received.copy(),
                buffered={k: v.bufferedAmount for k, v in self.channels.items()},
            )

    def _send(self, label, data, *, move=None):
        if self.state != ChannelState.OPEN:
            raise TransportClosedError("WebRTC 控制通道未连接")
        with self._lock:
            stats = None
            absolute = (
                move is not None
                and label == "motion"
                and move.extra.get("coordinates") == "normalized"
            )
            if move is not None:
                epoch = move.extra.get("epoch")
                if self._motion_stats.get("epoch", -1) != epoch:
                    self._motion_stats = dict(
                        epoch=epoch, queued=0, merged=0, submitted=0, dropped=0
                    )
                stats = self._motion_stats
                if absolute and self._latest_move is not None and self._latest_move[0] is stats:
                    self._latest_move[1] = data
                    stats["merged"] += 1
                    return
            if self._pending >= 512:
                raise TransportClosedError("可靠控制消息积压超限")
            if stats is not None:
                stats["queued"] += 1
            # Do not merge movements across a reliable button/focus boundary.
            self._latest_move = [stats, data] if absolute else None
            slot = self._latest_move
            self._pending += 1

        def send():
            try:
                payload = data
                if absolute:
                    with self._lock:
                        payload = slot[1]
                        if self._latest_move is slot:
                            self._latest_move = None
                channel = self.channels[label]
                if channel.readyState != "open":
                    raise TransportClosedError("WebRTC 控制通道已关闭")
                if channel.bufferedAmount > 256 * 1024:
                    if label == "motion":
                        if stats is not None:
                            stats["dropped"] += 1
                        return
                    raise TransportClosedError("可靠控制缓冲超限")
                channel.send(payload)
                self._submitted[label] += 1
                if stats is not None:
                    stats["submitted"] += 1
            except Exception as exc:
                self.state = ChannelState.FAILED
                self.failure(exc)
            finally:
                with self._lock:
                    self._pending -= 1

        self.loop.call_soon_threadsafe(send)

    def _write(self, data):
        self._send("control", data)

    def send_command(self, command):
        super().send_command(command)
        # An ordered SCTP stream may hold every retry behind a missing message.
        # Only duplicate epoch-checked retries, never an ordinary focus change.
        args = command.args
        if (
            command.name == "input_focus"
            and isinstance(args, dict)
            and type(args.get("epoch")) is int
            and args.get("retry") is True
            and args.get("recover") is True
            and args.get("active") is True
        ):
            self._send("motion", protocol.encode_json(command))

    def send_event(self, event):
        event = self.order.prepare(event)
        label = (
            "motion"
            if event.event_type in (protocol.EventType.MOUSE_MOVE, protocol.EventType.GAMEPAD)
            else "control"
        )
        self._send(
            label,
            protocol.encode_json(event),
            move=event if event.event_type == protocol.EventType.MOUSE_MOVE else None,
        )

    def send_reliable_event(self, event):
        self._send("control", protocol.encode_json(event), move=event)

    def send_ping(self):
        pass

    def close(self):
        self.state = ChannelState.CLOSED
        for channel in self.channels.values():
            self.loop.call_soon_threadsafe(channel.close)
