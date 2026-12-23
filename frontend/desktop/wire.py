"""Elink v1 discovery datagrams and newline-delimited session messages."""

import json
import re
from collections.abc import Iterator

DISCOVERY_PROTOCOL = "elink-discovery-v1"
SESSION_PROTOCOL = "elink-session-v1"
MAX_DATAGRAM = 2048
MAX_MESSAGE = 131072


def valid_id(value) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{8,64}", value) is not None


def valid_discovery(message) -> bool:
    if not isinstance(message, dict) or message.get("proto") != DISCOVERY_PROTOCOL:
        return False
    if message.get("kind") not in ("query", "announce") or not valid_id(message.get("id")):
        return False
    name = message.get("name")
    if not isinstance(name, str) or not 0 < len(name) <= 80:
        return False
    for key, limit in (("platform", 40), ("version", 24)):
        text = message.get(key, "")
        if not isinstance(text, str) or len(text) > limit:
            return False
    port = message.get("session_port", 0)
    roles = message.get("roles", [])
    return (
        type(port) is int
        and 0 <= port <= 65535
        and isinstance(message.get("hosting"), bool)
        and isinstance(message.get("busy", False), bool)
        and isinstance(message.get("probe_only", False), bool)
        and isinstance(message.get("mobile_session_v1", False), bool)
        and isinstance(message.get("mobile_owner_v1", False), bool)
        and isinstance(roles, list)
        and all(isinstance(role, str) for role in roles)
    )


def discovery_bytes(message: dict) -> bytes:
    data = json.dumps(message, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_DATAGRAM:
        raise ValueError("发现消息过长")
    return data


def decode_discovery(data: bytes) -> dict:
    if len(data) > MAX_DATAGRAM:
        raise ValueError("发现消息过长")
    try:
        message = json.loads(data.decode("utf-8"))
    except RecursionError as exc:
        raise ValueError("发现消息嵌套过深") from exc
    if not valid_discovery(message):
        raise ValueError("发现消息无效")
    return message


def encode_session(kind: str, **values) -> bytes:
    data = json.dumps({"proto": SESSION_PROTOCOL, "kind": kind, **values}).encode("utf-8")
    if len(data) > MAX_MESSAGE:
        raise ValueError("会话消息过长")
    return data + b"\n"


def session_messages(buffer: bytearray, data: bytes) -> Iterator[dict]:
    buffer.extend(data)
    while (end := buffer.find(b"\n")) != -1:
        if end > MAX_MESSAGE:
            raise ValueError("会话消息过长")
        raw = buffer[:end]
        del buffer[: end + 1]
        try:
            message = json.loads(raw.decode("utf-8"))
        except RecursionError as exc:
            raise ValueError("会话消息嵌套过深") from exc
        if (
            not isinstance(message, dict)
            or message.get("proto") != SESSION_PROTOCOL
            or not isinstance(message.get("kind"), str)
            or not message["kind"]
        ):
            raise ValueError("会话协议不匹配")
        yield message
    if len(buffer) > MAX_MESSAGE:
        raise ValueError("会话消息过长")
