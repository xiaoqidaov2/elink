# Copyright (c) 2026 Elink contributors
"""TURN allocations, permissions and refreshes over UDP (RFC 5766).

只在 ICE 直连与打洞都失败时才用中继，所以这里只实现必要动作：

1. ``Allocate``：申请中继地址（先收 401 挑战，再用长期凭证重发）；
2. ``CreatePermission``：允许某个对端 IP 通过中继；
3. ``Refresh``：续租（lifetime 到期前刷新）。

首次分配从服务器取得 realm 和 nonce 后再发认证请求。后续请求沿用该挑战，
遇到过期的 nonce 时更新后重试。未实现 ChannelData。
"""

from __future__ import annotations

import socket
import struct
import time
from contextlib import ExitStack
from dataclasses import dataclass

from backend.errors.network import NetworkError
from backend.logging.logger import get_logger
from backend.nat.stun import (
    ATTR_DATA,
    ATTR_LIFETIME,
    ATTR_NONCE,
    ATTR_REALM,
    ATTR_REQUESTED_TRANSPORT,
    ATTR_USERNAME,
    ATTR_XOR_PEER_ADDRESS,
    ATTR_XOR_RELAYED_ADDRESS,
    CLASS_INDICATION,
    CLASS_REQUEST,
    CLASS_SUCCESS,
    METHOD_ALLOCATE,
    METHOD_CREATE_PERMISSION,
    METHOD_DATA,
    METHOD_REFRESH,
    METHOD_SEND,
    StunError,
    StunMessage,
    build_binding_request,
    exchange,
    long_term_key,
    new_transaction_id,
    parse_address,
    resolve_endpoint,
    responses,
    validate_limits,
    xor_address,
)

logger = get_logger(__name__)


_LIFETIME = struct.Struct("!I")
_DEFAULT_LIFETIME = 600
_CHALLENGES = frozenset({401, 438})


class TurnError(NetworkError):
    """A TURN request failed or returned an invalid allocation."""


def _peer_reply(indication: StunMessage, peer: tuple[str, int]) -> StunMessage | None:
    if indication.method != METHOD_DATA or indication.message_class != CLASS_INDICATION:
        return None
    source = indication.get(ATTR_XOR_PEER_ADDRESS)
    data = indication.get(ATTR_DATA)
    if not source or not data:
        return None
    try:
        origin = parse_address(source, indication.transaction_id, xored=True)
        if origin != peer:
            return None
        return StunMessage.unpack(data)
    except StunError:
        return None


@dataclass(eq=False, repr=False)
class TurnClient:
    """Manage one allocation on a single UDP socket."""

    server: tuple[str, int]
    username: str = ""
    password: str = ""
    realm: str = ""
    timeout_s: float = 1.0
    retries: int = 3

    def __post_init__(self) -> None:
        """Validate the request budget without opening a socket."""
        validate_limits(self.timeout_s, self.retries)
        self._endpoint: tuple[str, int] | None = None
        self.nonce: bytes | None = None
        self.relayed: tuple[str, int] | None = None
        self.lifetime_s = _DEFAULT_LIFETIME
        self._initial_realm = self.realm
        self._socket: socket.socket | None = None
        self._expires_at = 0.0

    # ---- 生命周期 ----
    def open(self) -> tuple[str, int]:
        """Reuse a live allocation or create one with rollback on failure.

        Returns:
            The relayed IP address and port allocated by the server.

        Raises:
            TurnError: The server omitted the relayed address.

        """
        if self.relayed is not None:
            if time.monotonic() < self._expires_at:
                return self.relayed
            self.close()
        with ExitStack() as rollback:
            endpoint = resolve_endpoint(self.server)
            family = socket.AF_INET6 if ":" in endpoint[0] else socket.AF_INET
            self._socket = socket.socket(family, socket.SOCK_DGRAM)
            rollback.callback(self.close)
            self._endpoint = endpoint
            reply = self._authenticated_request(METHOD_ALLOCATE)
            attribute = reply.get(ATTR_XOR_RELAYED_ADDRESS)
            if attribute is None:
                reason = "Allocate 响应缺少 XOR-RELAYED-ADDRESS"
                raise TurnError(reason)
            address = parse_address(attribute, reply.transaction_id, xored=True)
            if not address[1]:
                reason = "TURN 中继端口不能为零"
                raise TurnError(reason)
            self._set_lifetime(reply)
            self.relayed = address
            rollback.pop_all()
        logger.info("TURN 中继就绪 (lifetime=%ds)", self.lifetime_s)
        return address

    def _set_lifetime(self, reply: StunMessage) -> None:
        value = reply.get(ATTR_LIFETIME)
        if value is not None:
            if len(value) != _LIFETIME.size or not any(value):
                reason = "TURN 中继有效期无效"
                raise TurnError(reason)
            self.lifetime_s = int.from_bytes(value, "big")
        self._expires_at = time.monotonic() + self.lifetime_s

    def close(self) -> None:
        """Drop the socket and challenge state, including after a failed allocation."""
        sock, self._socket = self._socket, None
        self._endpoint = None
        self.relayed = self.nonce = None
        self.realm = self._initial_realm
        self.lifetime_s = _DEFAULT_LIFETIME
        self._expires_at = 0.0
        if sock is not None:
            sock.close()

    def create_permission(self, peer_ip: str) -> None:
        """Permit traffic for the specified peer on this allocation.

        Raises:
            TurnError: The allocation has expired or was never opened.

        """
        remaining = self._expires_at - time.monotonic()
        if remaining <= 0:
            self.close()
            reason = "TURN 中继未打开或已过期"
            raise TurnError(reason)
        if remaining <= self.lifetime_s / 2:
            self.refresh()
        self._authenticated_request(METHOD_CREATE_PERMISSION, peer_ip=peer_ip)

    def check_binding(self, peer: tuple[str, int], timeout_s: float) -> bool:
        """Send a Binding request through this allocation, never directly to the peer.

        Returns:
            True only for a matching success inside a TURN Data indication.

        Raises:
            TurnError: There is no current allocation.

        """
        validate_limits(timeout_s, 1)
        sock, endpoint = self._socket, self._endpoint
        if sock is None or endpoint is None or self.relayed is None:
            reason = "TURN 中继尚未打开"
            raise TurnError(reason)
        self.create_permission(peer[0])
        request = build_binding_request()
        message = StunMessage(METHOD_SEND, CLASS_INDICATION, new_transaction_id())
        message.add(ATTR_XOR_PEER_ADDRESS, xor_address(*peer, message.transaction_id))
        message.add(ATTR_DATA, request.pack())
        for indication in exchange(sock, endpoint, message.pack(), timeout_s=timeout_s, retries=1):
            reply = _peer_reply(indication, peer)
            if reply is not None and reply.is_response_to(request):
                return reply.message_class == CLASS_SUCCESS
        return False

    def refresh(self) -> None:
        """Renew the allocation and honor the lifetime granted by the server."""
        self._set_lifetime(self._authenticated_request(METHOD_REFRESH))

    def _build(self, method: int, peer_ip: str | None) -> StunMessage:
        request = StunMessage(method, CLASS_REQUEST, new_transaction_id())
        if self.nonce is not None:
            request.add(ATTR_USERNAME, self.username.encode())
            request.add(ATTR_REALM, self.realm.encode())
            request.add(ATTR_NONCE, self.nonce)
        if method == METHOD_ALLOCATE:
            request.add(ATTR_REQUESTED_TRANSPORT, bytes((socket.IPPROTO_UDP, 0, 0, 0)))
        elif method == METHOD_REFRESH:
            request.add(ATTR_LIFETIME, _LIFETIME.pack(self.lifetime_s))
        elif peer_ip is not None:
            # IPv6 XOR masks depend on this request's ID, including after a challenge.
            request.add(ATTR_XOR_PEER_ADDRESS, xor_address(peer_ip, 0, request.transaction_id))
        return request

    def _accept_challenge(self, reply: StunMessage) -> None:
        error = reply.error()
        nonce = reply.get(ATTR_NONCE)
        realm = reply.get(ATTR_REALM)
        if not error or error[0] not in _CHALLENGES or not nonce or not (realm or self.realm):
            reason = f"TURN 错误响应: {error}"
            raise TurnError(reason)
        if realm:
            self.realm = realm.decode("utf-8", "replace")
        self.nonce = nonce

    def _authenticated_request(self, method: int, *, peer_ip: str | None = None) -> StunMessage:
        if self._socket is None or self._endpoint is None:
            reason = "TURN 中继尚未打开"
            raise TurnError(reason)
        for _ in range(3):
            request = self._build(method, peer_ip)
            key = (
                long_term_key(self.username, self.realm, self.password)
                if self.nonce is not None
                else None
            )
            replies = responses(
                self._socket,
                self._endpoint,
                request,
                timeout_s=self.timeout_s,
                retries=self.retries,
                integrity_key=key,
            )
            reply = next(replies, None)
            if reply is None:
                reason = f"TURN 请求超时: method=0x{method:X}"
                raise TurnError(reason)
            if reply.message_class == CLASS_SUCCESS:
                return reply
            self._accept_challenge(reply)
        reason = "TURN 认证失败（检查 username/password）"
        raise TurnError(reason)


def discover_relay(
    server: tuple[str, int],
    username: str,
    password: str,
    timeout_s: float = 1.0,
) -> tuple[str, int] | None:
    """Probe for a relay and always release the probe socket.

    Returns:
        The relay endpoint reported by the probe, or None if allocation failed.

    """
    client = TurnClient(server, username, password, timeout_s=timeout_s)
    try:
        return client.open()
    except (TurnError, StunError, OSError) as exc:
        logger.debug("TURN 中继申请失败: %s", exc)
        return None
    finally:
        client.close()


__all__ = ["TurnClient", "TurnError", "discover_relay"]
