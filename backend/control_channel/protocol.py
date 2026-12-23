# Copyright (c) 2026 Elink contributors
"""控制消息定义与协议编解码.

三条通道（TCP / WebSocket / DataChannel）共用这一份协议：消息定义在这里，
通道只负责搬字节。协议分成两类帧：

- **JSON 帧**：低频、可读、便于调试（键鼠事件、剪贴板、控制指令）；
- **二进制帧**：高频、低开销（滚轮连发、批量键鼠）。

帧头统一为 ``1 字节魔数 + 1 字节版本 + 1 字节类型 + 1 字节保留 + 4 字节长度``，
其中长度指负载长度；解析时先读头再读体，天然支持流式拆包。
"""

from __future__ import annotations

import enum
import json
import struct
from dataclasses import asdict, dataclass, field, fields
from typing import Any, TypeGuard

from backend.errors.base import ElinkError, ErrorCode

MAGIC = 0xE1
VERSION = 1
HEADER = struct.Struct("!BBBB I")
MAX_PAYLOAD = 4 * 1024 * 1024


class ProtocolError(ElinkError):
    """控制数据格式不符合协议."""

    code = ErrorCode.INVALID_STATE


class FrameType(enum.IntEnum):
    """线上二进制帧的类型字节."""

    JSON = 1
    BINARY = 2
    PING = 3
    PONG = 4


class EventType(enum.StrEnum):
    """采集端与执行端共用的输入事件类型."""

    MOUSE_MOVE = "mouse_move"
    MOUSE_BUTTON = "mouse_button"
    MOUSE_WHEEL = "mouse_wheel"
    KEY = "key"
    TEXT = "text"
    TOUCH = "touch"
    CLIPBOARD = "clipboard"
    GAMEPAD = "gamepad"
    CONTROL = "control"


@dataclass
class InputEvent:
    """一个标准化输入事件."""

    event_type: EventType
    timestamp_ms: int = 0
    x: int = 0
    y: int = 0
    button: int = 0
    pressed: bool = False
    delta: int = 0
    key_code: int = 0
    scan_code: int = 0
    modifiers: int = 0
    text: str = ""
    extra: dict[str, Any] = field(default_factory=dict[str, Any])

    def to_dict(self) -> dict[str, Any]:
        """生成可序列化的输入事件，枚举按协议值写出.

        Returns:
            包含协议事件名和独立扩展字段的字典。

        """
        data = asdict(self)
        data["event_type"] = self.event_type.value
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> InputEvent:
        """从字段字典构造事件，保留调用方的原始字典.

        Returns:
            事件名已转换为枚举的输入事件。

        """
        payload = dict(data)
        payload["event_type"] = EventType(payload["event_type"])
        return cls(**payload)


@dataclass
class ControlCommand:
    """独立于输入事件的控制命令."""

    name: str
    args: dict[str, Any] = field(default_factory=dict[str, Any])
    timestamp_ms: int = 0


Message = InputEvent | ControlCommand | dict[str, object]
_INPUT_FIELDS = tuple(item.name for item in fields(InputEvent))


def encode_frame(frame_type: FrameType, payload: bytes) -> bytes:
    """添加带版本号和字节长度的帧头.

    Returns:
        完整控制帧。

    Raises:
        ProtocolError: 载荷超出长度限制。

    """
    if len(payload) > MAX_PAYLOAD:
        message = "控制帧过大"
        raise ProtocolError(message, detail=f"{len(payload)} 字节")
    return HEADER.pack(MAGIC, VERSION, int(frame_type), 0, len(payload)) + payload


def encode_json(message: Message) -> bytes:
    """将输入、控制命令或扩展消息封装为 JSON 帧.

    Returns:
        包括类型、长度和 UTF-8 正文的完整控制帧。

    """
    body: dict[str, object]
    if isinstance(message, InputEvent):
        # JSON consumes the fields synchronously. Only to_dict() needs a deep snapshot.
        body = {"kind": "input"}
        for name in _INPUT_FIELDS:
            body[name] = getattr(message, name)
    elif isinstance(message, ControlCommand):
        body = {
            "kind": "command",
            "name": message.name,
            "args": message.args,
            "timestamp_ms": message.timestamp_ms,
        }
    else:
        body = message
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return encode_frame(FrameType.JSON, payload)


class FrameDecoder:
    """按顺序拆出完整帧，只保留未收齐的尾部."""

    def __init__(self) -> None:
        """为一个独立字节流初始化接收缓存."""
        self._buffer = bytearray()
        self.dropped = 0

    def push(self, data: bytes) -> list[tuple[FrameType, bytes]]:
        """追加字节并按帧头重新同步，避免反复复制整个缓冲区.

        Returns:
            按接收顺序排列的完整帧。

        Raises:
            ProtocolError: 不支持的帧类型或长度超限。

        """
        buffer = self._buffer
        buffer.extend(data)
        frames: list[tuple[FrameType, bytes]] = []
        offset = 0
        while len(buffer) - offset >= HEADER.size:
            magic, version, kind, _reserved, length = HEADER.unpack_from(buffer, offset)
            if magic != MAGIC or version != VERSION:
                offset += 1
                self.dropped += 1
                continue
            if length > MAX_PAYLOAD:
                self.reset()
                message = "控制帧长度超限"
                raise ProtocolError(message, detail=str(length))
            end = offset + HEADER.size + length
            try:
                frame_type = FrameType(kind)
            except ValueError as exc:
                self.reset()
                message = "未知控制帧类型"
                raise ProtocolError(message, detail=str(kind)) from exc
            if end > len(buffer):
                break
            frames.append((frame_type, bytes(memoryview(buffer)[offset + HEADER.size : end])))
            offset = end
        if offset:
            del buffer[:offset]
        return frames

    @property
    def pending(self) -> bool:
        """返回流中是否还有未收齐的帧数据."""
        return bool(self._buffer)

    def reset(self) -> None:
        """舍弃未完成的帧，保留累计失步计数."""
        self._buffer.clear()


def _is_object(value: object) -> TypeGuard[dict[str, Any]]:
    # JSON 对象的键必为字符串，字段由具体消息类型验证。
    return isinstance(value, dict)


def decode_json(payload: bytes) -> Message:
    """将格式异常统一报告为协议错误，以便通道继续接收后续消息.

    Returns:
        输入事件、控制指令或扩展字段。

    Raises:
        ProtocolError: 载荷不是有效的消息对象。

    """
    try:
        data: object = json.loads(payload)
    except (ValueError, RecursionError) as exc:
        message = "控制帧不是合法 JSON"
        raise ProtocolError(message) from exc
    if not _is_object(data):
        message = "控制帧必须是 JSON 对象"
        raise ProtocolError(message)
    kind = data.pop("kind", "")
    try:
        return _message_from_fields(kind, data)
    except (KeyError, TypeError, ValueError) as exc:
        message = "控制消息字段无效"
        raise ProtocolError(message) from exc


def _message_from_fields(kind: object, data: dict[str, Any]) -> Message:
    if kind == "input":
        if "extra" in data and not _is_object(data["extra"]):
            raise TypeError
        return InputEvent.from_dict(data)
    if kind == "command":
        if not isinstance(data.get("name"), str) or (
            "args" in data and not _is_object(data["args"])
        ):
            raise TypeError
        return ControlCommand(**data)
    return data


def build_key_event(
    key_code: int,
    *,
    pressed: bool,
    scan_code: int = 0,
    modifiers: int = 0,
) -> InputEvent:
    """构造包含扫描码和修饰键的键盘事件.

    Returns:
        含虚拟键码、扫描码、修饰键和按下状态的事件。

    """
    return InputEvent(
        event_type=EventType.KEY,
        key_code=key_code,
        scan_code=scan_code,
        pressed=pressed,
        modifiers=modifiers,
    )


def build_mouse_move(x: int, y: int) -> InputEvent:
    """构造指针移动事件.

    Returns:
        指定横纵坐标的移动事件。

    """
    return InputEvent(event_type=EventType.MOUSE_MOVE, x=x, y=y)


def build_mouse_button(x: int, y: int, button: int, *, pressed: bool) -> InputEvent:
    """构造指针按键事件.

    Returns:
        指定位置、按键和按下状态的事件。

    """
    return InputEvent(event_type=EventType.MOUSE_BUTTON, x=x, y=y, button=button, pressed=pressed)


def build_mouse_wheel(x: int, y: int, delta: int) -> InputEvent:
    """构造带滚动增量的指针事件.

    Returns:
        指定位置和有符号增量的滚轮事件。

    """
    return InputEvent(event_type=EventType.MOUSE_WHEEL, x=x, y=y, delta=delta)
