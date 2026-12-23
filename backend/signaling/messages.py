# Copyright (c) 2026 Elink contributors
"""信令消息定义与编解码.

所有消息都是不可变数据对象，序列化成单层 JSON（``{"type": ..., "payload": ...}``）。
类型注册表让「加一种消息」只需要在 :data:`MESSAGE_TYPES` 里登记一次，
避免收发两侧各自 if/else 到不一致。
"""

from __future__ import annotations

import json
import struct
import time
import uuid
from dataclasses import dataclass, field, fields
from typing import TYPE_CHECKING, Self, TypeGuard, cast

from backend.errors.base import ElinkError, ErrorCode
from backend.errors.network import NetworkError

if TYPE_CHECKING:
    import socket
    from collections.abc import Callable

MAX_FRAME = 8 * 1024 * 1024
_LENGTH = struct.Struct("!I")


class SignalingError(ElinkError):
    """信令帧完整，但负载无法解析."""

    code = ErrorCode.NETWORK


@dataclass(frozen=True)
class Message:
    """信令消息基类."""

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    timestamp: float = field(default_factory=time.time)

    @property
    def type(self) -> str:
        """协议注册表中的消息名称."""
        return type(self).__name__

    def to_json(self) -> str:
        """按信令协议封装为紧凑 JSON.

        Returns:
            包含消息类型及载荷的 JSON 文本，不转义非 ASCII 字符。

        """
        return json.dumps(
            {"type": self.type, "payload": vars(self)},
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> Self:
        """校验并构造消息，缺失字段沿用该消息的默认值.

        遇到未声明或类型不匹配的字段时，字段校验器会抛出 SignalingError。

        Returns:
            当前类型的消息，能力列表转换为不可变元组。

        """
        schema = _schema(cls)
        values = {key: _field_value(schema.get(key), value) for key, value in payload.items()}
        # The concrete dataclass constructor accepts exactly the fields validated above.
        factory = cast("Callable[..., Self]", cls)
        return factory(**values)


@dataclass(frozen=True)
class Hello(Message):
    """握手：声明身份、角色与能力摘要."""

    client_id: str = ""
    role: str = "publisher"  # publisher / subscriber / both
    version: str = "1"


@dataclass(frozen=True)
class Join(Message):
    """加入会话（房间）."""

    session_id: str = ""
    token: str = field(default="", repr=False)


@dataclass(frozen=True)
class Leave(Message):
    """退出当前房间，保留信令连接."""

    session_id: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Offer(Message):
    """发起媒体协商."""

    sdp: str = ""
    session_id: str = ""


@dataclass(frozen=True)
class Answer(Message):
    """答复媒体协商."""

    sdp: str = ""
    session_id: str = ""


@dataclass(frozen=True)
class IceCandidate(Message):
    """为指定媒体流补充 ICE 候选."""

    candidate: str = ""
    sdp_mid: str = "0"
    sdp_m_line_index: int = 0


@dataclass(frozen=True)
class CapabilityOffer(Message):
    """SRT 等无 SDP 的通道用它交换能力."""

    codecs: tuple[str, ...] = ()
    max_width: int = 0
    max_height: int = 0
    max_fps: int = 0
    encoders: tuple[str, ...] = ()


@dataclass(frozen=True)
class CapabilityAnswer(Message):
    """接受或拒绝能力提议."""

    codec: str = ""
    encoder: str = ""
    width: int = 0
    height: int = 0
    fps: int = 0
    rejected_reason: str = ""


@dataclass(frozen=True)
class Bye(Message):
    """通知房间内其他成员会话结束."""

    session_id: str = ""
    reason: str = "normal"


@dataclass(frozen=True)
class ErrorMessage(Message):
    """携带稳定错误码和连接是否应当关闭的标记."""

    code: str = ""
    message: str = ""
    fatal: bool = False


@dataclass(frozen=True)
class Ping(Message):
    """发起心跳探测."""

    nonce: str = ""


@dataclass(frozen=True)
class Pong(Message):
    """回应同一随机标识的心跳."""

    nonce: str = ""
    latency_ms: float = 0.0


MESSAGE_TYPES: dict[str, type[Message]] = {
    cls.__name__: cls
    for cls in (
        Hello,
        Join,
        Leave,
        Offer,
        Answer,
        IceCandidate,
        CapabilityOffer,
        CapabilityAnswer,
        Bye,
        ErrorMessage,
        Ping,
        Pong,
    )
}


def _json_object(value: object) -> TypeGuard[dict[str, object]]:
    # json.loads only produces string keys for objects.
    return isinstance(value, dict)


_SCHEMAS: dict[type[Message], dict[str, type[object]]] = {}


def _schema(cls: type[Message]) -> dict[str, type[object]]:
    if cls in _SCHEMAS:
        return _SCHEMAS[cls]
    # Only id and timestamp have dynamic defaults; the remaining fields use wire literals.
    schema: dict[str, type[object]] = {item.name: type(item.default) for item in fields(cls)}
    schema.update(id=str, timestamp=float)
    _SCHEMAS[cls] = schema
    return schema


def _sequence(value: object) -> TypeGuard[list[object] | tuple[object, ...]]:
    return isinstance(value, (list, tuple))


def _field_value(expected: type[object] | None, value: object) -> object:
    if expected is tuple:
        if _sequence(value) and all(isinstance(item, str) for item in value):
            return tuple(value)
    elif type(value) is expected or (expected is float and type(value) is int):
        return value
    reason = "信令字段类型不匹配"
    raise SignalingError(reason)


def encode(message: Message) -> str:
    """将消息序列化为无帧头的文本.

    Returns:
        可直接交给信令帧编码器的 JSON 文本。

    """
    return message.to_json()


def decode(text: str | bytes) -> Message:
    """反序列化已注册的信令消息，不将损坏的字段替换为默认值.

    Returns:
        由 type 指定、通过字段校验的消息。

    Raises:
        SignalingError: JSON 无效、消息类型未知或载荷不符合消息定义。

    """
    try:
        data: object = json.loads(text)
    except (ValueError, RecursionError) as exc:
        reason = "信令消息不是合法 JSON"
        raise SignalingError(reason) from exc
    if not _json_object(data) or not isinstance(message_type := data.get("type"), str):
        reason = "信令消息缺少有效的 type 字段"
        raise SignalingError(reason)
    cls = MESSAGE_TYPES.get(message_type)
    if cls is None:
        reason = "未知信令消息类型"
        raise SignalingError(reason)
    payload = data.get("payload", {})
    if not _json_object(payload):
        reason = "payload 必须是对象"
        raise SignalingError(reason)
    try:
        return cls.from_payload(payload)
    except TypeError as exc:
        reason = f"消息字段不匹配: {message_type}"
        raise SignalingError(reason) from exc


def encode_frame(message: Message) -> bytes:
    """将消息编码为四字节大端长度和 UTF-8 正文.

    Returns:
        可直接写入信令连接的完整帧。

    Raises:
        NetworkError: 正文不能编码为 UTF-8 或超过单帧上限。

    """
    try:
        payload = encode(message).encode()
    except UnicodeEncodeError as exc:
        reason = "信令消息无法编码为 UTF-8"
        raise NetworkError(reason) from exc
    if len(payload) > MAX_FRAME:
        reason = "信令消息过大"
        raise NetworkError(reason, detail=str(len(payload)))
    return _LENGTH.pack(len(payload)) + payload


def _recv_exact(sock: socket.socket, size: int) -> bytes | None:
    data = sock.recv(size)
    if len(data) == size:
        return data
    if not data:
        return None
    chunks = bytearray(data)
    while len(chunks) < size:
        chunk = sock.recv(size - len(chunks))
        if not chunk:
            return None
        chunks.extend(chunk)
    return bytes(chunks)


def read_frame(sock: socket.socket) -> Message | None:
    """读取一帧，不把断开前的残缺数据当成有效消息.

    读取失败会传播 OSError；正文无效会抛出 SignalingError，此时仍可读取下一帧。

    Returns:
        已解码的完整消息，读取帧头或正文时遇到 EOF 则返回 None。

    Raises:
        NetworkError: 帧长度无效，不能继续在该连接上解码。

    """
    header = _recv_exact(sock, _LENGTH.size)
    if header is None:
        return None
    length = int.from_bytes(header, "big")
    if not 0 < length <= MAX_FRAME:
        reason = "非法信令帧长度"
        raise NetworkError(reason, detail=str(length))
    payload = _recv_exact(sock, length)
    return decode(payload) if payload is not None else None


def is_control_message(message: Message) -> bool:
    """判断是否为不携带协商内容的控制消息.

    Returns:
        属于握手、成员管理、心跳或错误消息时为 True。

    """
    return isinstance(message, (Hello, Join, Leave, Bye, Ping, Pong, ErrorMessage))
