# Copyright (c) 2026 Elink contributors
"""STUN UDP messages and bounded request transactions (RFC 5389/8489).

用途只有两个：探测公网映射地址（srflx 候选）、给 ICE 连通性检查发 Binding 请求。

支持 Binding、XOR-MAPPED-ADDRESS、MESSAGE-INTEGRITY 和 ERROR-CODE。
未实现：TURN 的 ChannelData、STUN over TCP（UDP 足够覆盖 srflx 与连通性检查）。

时间与重传：UDP 会丢包，所以按「指数退避 + 有界重试」发送，绝不允许无限等待。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import socket
import struct
import time
from dataclasses import dataclass, field
from itertools import starmap
from typing import TYPE_CHECKING

from backend.errors.network import NetworkError
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import TypedDict, Unpack

    class _RetryLimits(TypedDict):
        timeout_s: float
        retries: int


logger = get_logger(__name__)

MAGIC_COOKIE = 0x2112A442
_HEADER = struct.Struct("!HHI12s")
_ATTRIBUTE = struct.Struct("!HH")
HEADER_SIZE = _HEADER.size
_TRANSACTION_BYTES = 12
_CLASS_MASK = 0x0110
_MAX_METHOD = 0x0FFF
_MAX_TYPE = 0x3FFF
_MAX_LENGTH = 0xFFFF
_IPV4 = 1
_IPV6 = 2
_ADDRESS_LENGTH = {_IPV4: 8, _IPV6: 20}
_COOKIE = MAGIC_COOKIE.to_bytes(4, "big")
_ERROR_HEADER_SIZE = 4
_MIN_ERROR_CLASS = 3
_MAX_ERROR_CLASS = 6
_ENDPOINT_FIELDS = 2
_MAX_ATTEMPTS = 10
_MAX_INTERVAL_S = 3600
_MAX_ERROR_NUMBER = 99
_INTEGRITY_SIZE = 20

CLASS_REQUEST = 0x000
CLASS_INDICATION = 0x010
CLASS_SUCCESS = 0x100
CLASS_ERROR = 0x110

METHOD_BINDING = 0x001
METHOD_ALLOCATE = 0x003
METHOD_REFRESH = 0x004
METHOD_SEND = 0x006
METHOD_DATA = 0x007
METHOD_CREATE_PERMISSION = 0x008

ATTR_MAPPED_ADDRESS = 0x0001
ATTR_USERNAME = 0x0006
ATTR_MESSAGE_INTEGRITY = 0x0008
ATTR_ERROR_CODE = 0x0009
ATTR_LIFETIME = 0x000D
ATTR_XOR_PEER_ADDRESS = 0x0012
ATTR_DATA = 0x0013
ATTR_REALM = 0x0014
ATTR_NONCE = 0x0015
ATTR_XOR_RELAYED_ADDRESS = 0x0016
ATTR_REQUESTED_TRANSPORT = 0x0019
ATTR_XOR_MAPPED_ADDRESS = 0x0020
ATTR_RESPONSE_ORIGIN = 0x802B
ATTR_FINGERPRINT = 0x8028


class StunError(NetworkError):
    """Invalid STUN message, negative response or expired transaction."""


def new_transaction_id() -> bytes:
    """Generate a STUN transaction identifier.

    Returns:
        Twelve random bytes for a new request.

    """
    return os.urandom(_TRANSACTION_BYTES)


def encode_message_type(method: int, message_class: int) -> int:
    """Interleave the twelve method bits with the two wire-positioned class bits.

    Returns:
        The message type field for a STUN header.

    Raises:
        StunError: The method or class does not fit the STUN header.

    """
    if (
        type(method) is not int
        or type(message_class) is not int
        or not 0 <= method <= _MAX_METHOD
        or message_class & ~_CLASS_MASK
    ):
        reason = "非法 STUN 方法或类别"
        raise StunError(reason)
    return (method & 0x000F) | ((method & 0x0070) << 1) | ((method & 0x0F80) << 2) | message_class


def decode_message_type(value: int) -> tuple[int, int]:
    """Split a wire type into its method and class without shifting C0 or C1.

    Returns:
        The method number and the class mask in wire position.

    Raises:
        StunError: The reserved header bits are nonzero.

    """
    if type(value) is not int or not 0 <= value <= _MAX_TYPE:
        reason = "非法 STUN 消息类型"
        raise StunError(reason)
    method = (value & 0x000F) | ((value & 0x00E0) >> 1) | ((value & 0x3E00) >> 2)
    return method, value & _CLASS_MASK


def pack_attribute(attr_type: int, value: bytes) -> bytes:
    """Encode one attribute with padding excluded from its declared length.

    Returns:
        The attribute header, value and alignment padding.

    Raises:
        StunError: The type or value length exceeds its wire field.

    """
    if (
        type(attr_type) is not int
        or not 0 <= attr_type <= _MAX_LENGTH
        or type(value) is not bytes
        or len(value) > _MAX_LENGTH
    ):
        reason = "STUN 属性超出范围"
        raise StunError(reason)
    return _ATTRIBUTE.pack(attr_type, len(value)) + value + bytes(-len(value) % 4)


def _masked_address(packed: bytes, transaction_id: bytes) -> bytes:
    if len(packed) == len(_COOKIE):
        mask = _COOKIE
    else:
        if type(transaction_id) is not bytes or len(transaction_id) != _TRANSACTION_BYTES:
            reason = "IPv6 地址需要 12 字节事务 ID"
            raise StunError(reason)
        mask = _COOKIE + transaction_id
    return bytes(a ^ b for a, b in zip(packed, mask, strict=True))


def xor_address(address: str, port: int, transaction_id: bytes) -> bytes:
    """Encode an IPv4 or IPv6 XOR address for the enclosing transaction.

    Returns:
        The address attribute value with the port and address masked.

    Raises:
        StunError: The port or literal address is invalid.

    """
    if type(port) is not int or not 0 <= port <= _MAX_LENGTH:
        reason = "STUN 地址端口超出范围"
        raise StunError(reason)
    if type(address) is not str or not address:
        reason = "无效的 STUN 地址"
        raise StunError(reason)
    family = _IPV6 if ":" in address else _IPV4
    try:
        packed = socket.inet_pton(socket.AF_INET6 if family == _IPV6 else socket.AF_INET, address)
    except (OSError, ValueError) as exc:
        reason = "无效的 STUN 地址"
        raise StunError(reason) from exc
    header = struct.pack("!BBH", 0, family, port ^ (MAGIC_COOKIE >> 16))
    return header + _masked_address(packed, transaction_id)


def parse_address(value: bytes, transaction_id: bytes, *, xored: bool) -> tuple[str, int]:
    """Decode a mapped, peer or relayed address of exactly the family-specific size.

    Returns:
        The numeric IP address and port in host byte order.

    Raises:
        StunError: The address is incomplete or its family is unsupported.

    """
    if len(value) < _ATTRIBUTE.size or len(value) != _ADDRESS_LENGTH.get(value[1]):
        reason = "STUN 地址属性长度或地址族错误"
        raise StunError(reason)
    family = socket.AF_INET6 if value[1] == _IPV6 else socket.AF_INET
    port = int.from_bytes(value[2:4], "big")
    packed = value[4:]
    if xored:
        port ^= MAGIC_COOKIE >> 16
        packed = _masked_address(packed, transaction_id)
    return socket.inet_ntop(family, packed), port


@dataclass
class StunMessage:
    """One STUN datagram with attributes in wire order."""

    method: int
    message_class: int
    transaction_id: bytes
    attributes: list[tuple[int, bytes]] = field(default_factory=list[tuple[int, bytes]])

    def get(self, attr_type: int) -> bytes | None:
        """Look up an attribute in wire order.

        Returns:
            The first matching value, or None if absent.

        """
        for key, value in self.attributes:
            if key == attr_type:
                return value
        return None

    def add(self, attr_type: int, value: bytes) -> None:
        """Append the unpadded value of an attribute."""
        self.attributes.append((attr_type, value))

    def pack(self, integrity_key: bytes | None = None) -> bytes:
        """Serialize a message, optionally appending the RFC 5389 integrity attribute.

        Returns:
            A complete STUN datagram with aligned attributes.

        Raises:
            StunError: The transaction ID or total body length is invalid.

        """
        if type(self.transaction_id) is not bytes or len(self.transaction_id) != _TRANSACTION_BYTES:
            reason = "STUN 事务 ID 必须为 12 字节"
            raise StunError(reason)
        if integrity_key is not None and self.get(ATTR_MESSAGE_INTEGRITY) is not None:
            reason = "STUN 报文已有完整性校验"
            raise StunError(reason)
        wire_type = encode_message_type(self.method, self.message_class)
        body = b"".join(starmap(pack_attribute, self.attributes))
        length = len(body) + (_ATTRIBUTE.size + _INTEGRITY_SIZE if integrity_key is not None else 0)
        if length > _MAX_LENGTH:
            reason = "STUN 报文过长"
            raise StunError(reason)
        data = _HEADER.pack(wire_type, length, MAGIC_COOKIE, self.transaction_id) + body
        if integrity_key is None:
            return data
        # RFC 5389 section 15.4 includes the attribute in length, not in the HMAC input.
        digest = hmac.digest(integrity_key, data, "sha1")
        return data + pack_attribute(ATTR_MESSAGE_INTEGRITY, digest)

    @classmethod
    def unpack(cls, data: bytes, *, integrity_key: bytes | None = None) -> StunMessage:
        """Parse one complete UDP datagram, including aligned attribute boundaries.

        Returns:
            The decoded message with attributes through MESSAGE-INTEGRITY, if present.

        Raises:
            StunError: Header, padding or a declared attribute length is invalid.

        """
        if len(data) < HEADER_SIZE:
            reason = "STUN 报文过短"
            raise StunError(reason)
        message_type, length, cookie, transaction_id = _HEADER.unpack_from(data)
        if cookie != MAGIC_COOKIE or length % 4 or HEADER_SIZE + length != len(data):
            reason = "STUN 报文标识或长度错误"
            raise StunError(reason)
        method, message_class = decode_message_type(message_type)
        message = cls(method, message_class, transaction_id)
        for key, value in _attributes(data, integrity_key):
            message.add(key, value)
        return message

    def mapped_address(self) -> tuple[str, int] | None:
        """Prefer XOR-MAPPED-ADDRESS and accept legacy MAPPED-ADDRESS.

        Returns:
            The mapped address and port, or None if neither attribute is present.

        """
        value = self.get(ATTR_XOR_MAPPED_ADDRESS)
        if value is not None:
            return parse_address(value, self.transaction_id, xored=True)
        value = self.get(ATTR_MAPPED_ADDRESS)
        if value is not None:
            return parse_address(value, self.transaction_id, xored=False)
        return None

    def error(self) -> tuple[int, str] | None:
        """Read the error response status.

        Returns:
            The numeric code and reason, or None if ERROR-CODE is absent.

        Raises:
            StunError: The error attribute is incomplete or outside the STUN range.

        """
        value = self.get(ATTR_ERROR_CODE)
        if value is None:
            return None
        if (
            len(value) < _ERROR_HEADER_SIZE
            or not _MIN_ERROR_CLASS <= (value[2] & 7) <= _MAX_ERROR_CLASS
            or value[3] > _MAX_ERROR_NUMBER
        ):
            reason = "STUN 错误码属性无效"
            raise StunError(reason)
        code = (value[2] & 0x07) * 100 + value[3]
        reason = value[4:].decode("utf-8", "replace")
        return code, reason

    def is_response_to(self, request: StunMessage) -> bool:
        """Match a response to its originating request.

        Returns:
            True for success or error replies with the same transaction ID and method.

        """
        return (
            self.transaction_id == request.transaction_id
            and self.method == request.method
            and self.message_class in {CLASS_SUCCESS, CLASS_ERROR}
        )


def _attribute_bounds(
    data: bytes,
    offset: int,
    *,
    integrity_seen: bool,
) -> tuple[int, int, int, int]:
    attr_type, length = _ATTRIBUTE.unpack_from(data, offset)
    start = offset + _ATTRIBUTE.size
    end = start + length
    padded_end = end + (-length % 4)
    if padded_end > len(data):
        reason = "STUN 属性填充超出报文边界"
        raise StunError(reason)
    if attr_type == ATTR_MESSAGE_INTEGRITY and (integrity_seen or length != _INTEGRITY_SIZE):
        reason = "STUN MESSAGE-INTEGRITY 重复或长度无效"
        raise StunError(reason)
    return attr_type, start, end, padded_end


def _attributes(data: bytes, integrity_key: bytes | None) -> Iterator[tuple[int, bytes]]:
    offset = HEADER_SIZE
    integrity_seen = False
    while offset < len(data):
        attr_type, start, end, padded_end = _attribute_bounds(
            data,
            offset,
            integrity_seen=integrity_seen,
        )
        if attr_type == ATTR_MESSAGE_INTEGRITY:
            if integrity_key is not None:
                # RFC 5389 §15.4: include the original padding and adjust the header length.
                signed = data[:2] + (end - HEADER_SIZE).to_bytes(2, "big") + data[4:offset]
                digest = hmac.digest(integrity_key, signed, "sha1")
                if not hmac.compare_digest(digest, data[start:end]):
                    reason = "STUN 响应完整性校验失败"
                    raise StunError(reason)
            integrity_seen = True
        # RFC 5389 §15.4: trailing attributes are not part of the authenticated message.
        if not integrity_seen or attr_type == ATTR_MESSAGE_INTEGRITY:
            yield attr_type, data[start:end]
        offset = padded_end
    if integrity_key is not None and not integrity_seen:
        reason = "STUN 响应缺少完整性校验"
        raise StunError(reason)


def build_binding_request(
    username: str | None = None,
    transaction_id: bytes | None = None,
) -> StunMessage:
    """Build a Binding request, preserving an explicitly supplied transaction ID.

    Returns:
        An unpacked request with the optional USERNAME attribute.

    """
    message = StunMessage(
        method=METHOD_BINDING,
        message_class=CLASS_REQUEST,
        transaction_id=new_transaction_id() if transaction_id is None else transaction_id,
    )
    if username:
        message.add(ATTR_USERNAME, username.encode("utf-8"))
    return message


def long_term_key(username: str, realm: str, password: str) -> bytes:
    """Derive the legacy long-term HMAC key defined by RFC 5389.

    Returns:
        The binary digest of the username, realm and password tuple.

    """
    # RFC 5389 defines this legacy MD5 derivation for long-term credentials;
    # it is not used as a general-purpose password hash.
    return hashlib.md5(
        f"{username}:{realm}:{password}".encode(),
        usedforsecurity=False,
    ).digest()


def validate_limits(timeout_s: float, retries: int) -> None:
    """Require a positive bounded retransmission schedule.

    Raises:
        ValueError: A timeout is invalid or too large for the final socket call.

    """
    if type(retries) is not int or not 1 <= retries <= _MAX_ATTEMPTS:
        reason = "STUN 重试次数必须为 1 至 10 的整数"
        raise ValueError(reason)
    if type(timeout_s) not in {int, float} or not 0 < timeout_s <= _MAX_INTERVAL_S / (
        1 << (retries - 1)
    ):
        reason = "STUN 超时必须为正，单次等待不能超过 1 小时"
        raise ValueError(reason)


def resolve_endpoint(
    server: tuple[str, int],
    family: int = socket.AF_UNSPEC,
) -> tuple[str, int]:
    """Resolve a UDP endpoint once per transaction or persistent allocation.

    Returns:
        A numeric host and port, suitable for both source checks and sendto.

    Raises:
        StunError: The endpoint does not identify a usable UDP port.

    """
    if type(server) is not tuple or len(server) != _ENDPOINT_FIELDS:
        reason = "STUN 服务器地址必须包含主机和端口"
        raise StunError(reason)
    host, port = server
    if type(host) is not str or not host or type(port) is not int or not 0 < port <= _MAX_LENGTH:
        reason = "STUN 服务器地址或端口无效"
        raise StunError(reason)
    try:
        address = socket.getaddrinfo(host, port, family, socket.SOCK_DGRAM)[0][4]
    except (IndexError, OSError, UnicodeError) as exc:
        reason = f"STUN 服务器无法解析: {host}:{port}"
        raise StunError(reason) from exc
    return str(address[0]), port


def exchange(
    sock: socket.socket,
    destination: tuple[str, int],
    payload: bytes,
    *,
    integrity_key: bytes | None = None,
    **limits: Unpack[_RetryLimits],
) -> Iterator[StunMessage]:
    """Exchange datagrams with one endpoint under a fixed deadline per attempt.

    Yields:
        Valid STUN messages from the destination before each attempt expires.

    """
    validate_limits(**limits)
    timeout_s = limits["timeout_s"]
    for attempt in range(limits["retries"]):
        interval = timeout_s * (1 << attempt)
        sock.settimeout(interval)
        sock.sendto(payload, destination)
        deadline = time.monotonic() + interval
        while (remaining := deadline - time.monotonic()) > 0:
            sock.settimeout(remaining)
            try:
                data, source = sock.recvfrom(_MAX_LENGTH)
            except TimeoutError:
                break
            if source[:2] != destination:
                continue
            try:
                message = StunMessage.unpack(data, integrity_key=integrity_key)
            except StunError:
                continue
            yield message


def responses(
    sock: socket.socket,
    server: tuple[str, int],
    request: StunMessage,
    *,
    integrity_key: bytes | None = None,
    **limits: Unpack[_RetryLimits],
) -> Iterator[StunMessage]:
    """Filter replies to this UDP transaction within each retry's fixed deadline.

    The caller supplies the resolved UDP address and owns the socket and its timeout.

    Yields:
        Matching success and error replies from the specified server.

    """
    payload = request.pack(integrity_key)
    for reply in exchange(sock, server, payload, integrity_key=integrity_key, **limits):
        if reply.is_response_to(request):
            yield reply


class StunClient:
    """Discover a server-reflexive address over UDP."""

    def __init__(self, timeout_s: float = 0.5, retries: int = 3) -> None:
        """Set the initial response timeout and bounded attempt count."""
        validate_limits(timeout_s, retries)
        self.timeout_s = timeout_s
        self.retries = retries

    def binding(
        self,
        server: tuple[str, int],
        sock: socket.socket | None = None,
    ) -> tuple[str, int]:
        """Discover the mapped address without changing a caller's socket mode.

        Returns:
            The public IP address and port reported by the server.

        """
        endpoint = resolve_endpoint(server, socket.AF_UNSPEC if sock is None else sock.family)
        if sock is None:
            family = socket.AF_INET6 if ":" in endpoint[0] else socket.AF_INET
            with socket.socket(family, socket.SOCK_DGRAM) as owned:
                return self._binding(endpoint, owned)
        previous = sock.gettimeout()
        try:
            return self._binding(endpoint, sock)
        finally:
            sock.settimeout(previous)

    def _binding(self, server: tuple[str, int], sock: socket.socket) -> tuple[str, int]:
        for reply in responses(
            sock,
            server,
            build_binding_request(),
            timeout_s=self.timeout_s,
            retries=self.retries,
        ):
            if reply.message_class == CLASS_ERROR:
                reason = f"STUN 错误响应: {reply.error()}"
                raise StunError(reason)
            try:
                mapped = reply.mapped_address()
            except StunError:
                continue
            if mapped is not None and mapped[1]:
                return mapped
        reason = f"STUN 无响应: {server}"
        raise StunError(reason)


DEFAULT_STUN_SERVERS = [
    ("stun.l.google.com", 19302),
    ("stun1.l.google.com", 19302),
]


def discover_public_address(
    servers: list[tuple[str, int]] | None = None,
    timeout_s: float = 0.5,
) -> tuple[str, int, tuple[str, int]] | None:
    """Try the configured STUN servers in order.

    Returns:
        The first mapped IP, port and reporting server, or None if all attempts fail.

    """
    for server in DEFAULT_STUN_SERVERS if servers is None else servers:
        try:
            mapped = StunClient(timeout_s=timeout_s).binding(server)
        except (StunError, OSError) as exc:
            logger.debug("STUN %s 探测失败: %s", server[0], exc)
            continue
        return mapped[0], mapped[1], server
    return None


__all__ = [
    "ATTR_DATA",
    "ATTR_ERROR_CODE",
    "ATTR_LIFETIME",
    "ATTR_MESSAGE_INTEGRITY",
    "ATTR_NONCE",
    "ATTR_REALM",
    "ATTR_REQUESTED_TRANSPORT",
    "ATTR_USERNAME",
    "ATTR_XOR_MAPPED_ADDRESS",
    "ATTR_XOR_PEER_ADDRESS",
    "ATTR_XOR_RELAYED_ADDRESS",
    "CLASS_ERROR",
    "CLASS_INDICATION",
    "CLASS_REQUEST",
    "CLASS_SUCCESS",
    "HEADER_SIZE",
    "METHOD_ALLOCATE",
    "METHOD_BINDING",
    "METHOD_CREATE_PERMISSION",
    "METHOD_DATA",
    "METHOD_REFRESH",
    "METHOD_SEND",
    "StunClient",
    "StunError",
    "StunMessage",
    "build_binding_request",
    "decode_message_type",
    "discover_public_address",
    "encode_message_type",
    "exchange",
    "long_term_key",
    "new_transaction_id",
    "parse_address",
    "resolve_endpoint",
    "responses",
    "validate_limits",
    "xor_address",
]
