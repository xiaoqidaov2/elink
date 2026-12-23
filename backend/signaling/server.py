# Copyright (c) 2026 Elink contributors
"""信令服务端.

职责边界：只做「转发 + 鉴权 + 房间管理」，不解析 SDP 内容、不做媒体处理。
转发规则是「同房间内除发送者之外全部转发」，这样 1 对 1 与 1 对多共用一套逻辑。
"""

from __future__ import annotations

import ipaddress
import socket
import socketserver
import ssl
import threading
from contextlib import ExitStack, suppress
from dataclasses import dataclass, field

from backend.errors.network import NetworkError
from backend.logging.logger import get_logger
from backend.security.auth import Authenticator, AuthError, TokenSigner
from backend.signaling import messages as msg

logger = get_logger(__name__)


@dataclass
class Peer:
    """跟踪一条连接，未加入房间时会话标识为空."""

    peer_id: str
    sock: socket.socket
    session_id: str = ""
    role: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)

    def send(self, message: msg.Message) -> bool:
        """串行写入一帧，防止不同发送线程交错写出.

        Returns:
            完整写入套接字时为 True，写入失败时为 False。

        """
        frame = msg.encode_frame(message)
        with self.lock:
            try:
                self.sock.sendall(frame)
            except OSError:
                return False
        return True

    def close(self) -> None:
        """唤醒阻塞中的读写并释放连接."""
        with suppress(OSError):
            self.sock.shutdown(socket.SHUT_RDWR)
        self.sock.close()


class SignalingServer:
    """在每个客户端独立的线程内完成握手和消息处理."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8443,
        *,
        authenticator: Authenticator | None = None,
        tls_context: ssl.SSLContext | None = None,
        require_join_auth: bool = True,
    ) -> None:
        """仅在显式指定对外地址时允许远程接入."""
        self.host = "127.0.0.1" if host.lower() == "localhost" else host
        self.port = port
        self.authenticator = authenticator
        self.tls_context = tls_context
        self.require_join_auth = require_join_auth

        self._peers: dict[str, Peer] = {}
        self._lock = threading.RLock()
        self._server: socketserver.ThreadingTCPServer | None = None

    # ---- 生命周期 ----
    def start(self) -> tuple[str, int]:
        """验证监听策略并启动接收线程.

        远程监听未要求非匿名认证时，监听策略会抛出 AuthError。

        Returns:
            实际绑定的地址和端口，允许调用方请求系统分配端口。

        Raises:
            NetworkError: 服务已启动或远程监听未启用 TLS。
            RuntimeError: 无法启动监听线程。
            OSError: 地址绑定或监听失败。

        """
        self._validate_listener()
        with self._lock:
            if self._server is not None:
                reason = "信令服务已启动"
                raise NetworkError(reason)
            server = socketserver.ThreadingTCPServer((self.host, self.port), _make_handler(self))
            server.daemon_threads = True
            try:
                thread = threading.Thread(
                    target=server.serve_forever,
                    name="signaling-server",
                    daemon=True,
                )
                thread.start()
            except (RuntimeError, OSError):
                server.server_close()
                raise
            # register 也持有这把锁，接收线程不会在发布监听器前接纳连接。
            self._server = server
            address = server.server_address
            host, port = address[0], address[1]
        logger.info("信令服务已启动: %s:%d (TLS=%s)", host, port, self.tls_context is not None)
        return str(host), port

    def _validate_listener(self) -> None:
        try:
            if ipaddress.ip_address(self.host).is_loopback:
                return
        except ValueError:
            # Treat hostnames and wildcard listeners as external, without a DNS lookup.
            pass
        if self.tls_context is None:
            reason = "远程信令服务必须启用 TLS"
            raise NetworkError(reason)
        if (
            not self.require_join_auth
            or self.authenticator is None
            or self.authenticator.allow_anonymous
        ):
            reason = "远程信令服务必须配置拒绝匿名的 Join 认证"
            raise AuthError(reason)

    def stop(self) -> None:
        """关闭监听器及全部连接，包括尚未加入或已经退出房间的客户端."""
        with self._lock:
            server, self._server = self._server, None
            peers = tuple(self._peers.values())
            self._peers.clear()
        with ExitStack() as cleanup:
            for peer in peers:
                cleanup.callback(peer.close)
            if server is not None:
                cleanup.callback(server.server_close)
                server.shutdown()
        logger.info("信令服务已停止")

    # ---- 房间与转发 ----
    def register(self, peer: Peer, listener: socketserver.BaseServer | None = None) -> bool:
        """将连接绑定到当前监听器，拒绝停止或重启前遗留的回调.

        Returns:
            连接被当前监听器接纳并登记时为 True。

        """
        with self._lock:
            if listener is not None and listener is not self._server:
                return False
            self._peers[peer.peer_id] = peer
            return True

    def unregister(self, peer: Peer) -> None:
        """仅移除本次连接，保留复用同一端口的新连接."""
        with self._lock:
            peer.session_id = ""
            if self._peers.get(peer.peer_id) is peer:
                del self._peers[peer.peer_id]

    def peers_in(self, session_id: str) -> list[Peer]:
        """取得已入会成员的快照，不持锁执行网络 I/O.

        Returns:
            指定非空房间的成员列表；未入会连接不包含在内。

        """
        if not session_id:
            return []
        with self._lock:
            return [peer for peer in self._peers.values() if peer.session_id == session_id]

    def relay(self, sender: Peer, message: msg.Message, *, include_sender: bool = False) -> int:
        """仅转发给发送方当前所在房间的成员.

        Returns:
            成功发送的对端数量；发送方未入会时为零。

        """
        if not sender.session_id:
            sender.send(msg.ErrorMessage(code="not_joined", message="请先 Join"))
            return 0

        sent = 0
        for peer in self.peers_in(sender.session_id):
            if peer is sender and not include_sender:
                continue
            if peer.send(message):
                sent += 1
        logger.debug("转发 %s 到 %d 个对端", message.type, sent)
        return sent

    # ---- 消息处理 ----
    def handle(self, peer: Peer, message: msg.Message) -> None:
        """将连接生命周期与房间成员资格分开维护."""
        if isinstance(message, msg.Hello):
            peer.role = message.role
            peer.send(msg.Hello(client_id=peer.peer_id, role="server"))
        elif isinstance(message, msg.Join):
            self._join(peer, message)
        elif isinstance(message, (msg.Leave, msg.Bye)):
            if isinstance(message, msg.Bye):
                self.relay(peer, message)
            with self._lock:
                peer.session_id = ""
        elif isinstance(message, msg.Ping):
            peer.send(msg.Pong(nonce=message.nonce))
        elif isinstance(
            message,
            (msg.Offer, msg.Answer, msg.IceCandidate, msg.CapabilityOffer, msg.CapabilityAnswer),
        ):
            self.relay(peer, message)
        else:
            reason = f"未处理的消息类型: {message.type}"
            peer.send(msg.ErrorMessage(code="unsupported", message=reason))

    def _join(self, peer: Peer, message: msg.Join) -> None:
        room = message.session_id or "default"
        try:
            self._authorize(message.token, room)
        except AuthError as exc:
            self.unregister(peer)
            try:
                peer.send(msg.ErrorMessage(code="auth_failed", message=str(exc), fatal=True))
            finally:
                peer.close()
            return
        with self._lock:
            if self._peers.get(peer.peer_id) is not peer:
                return
            peer.session_id = room
        if not peer.send(msg.Join(session_id=room)):
            self.unregister(peer)
            peer.close()
            return
        for other in self.peers_in(room):
            if other is not peer:
                other.send(msg.Hello(client_id=peer.peer_id, role=peer.role))

    def _authorize(self, token: str, room: str) -> None:
        if not self.require_join_auth:
            return
        if self.authenticator is None:
            reason = "信令服务未配置认证"
            raise AuthError(reason)
        claims = self.authenticator.authenticate(token)
        if claims.session_id and claims.session_id != room:
            reason = "令牌不适用于该会话"
            raise AuthError(reason)


def _read_messages(server: SignalingServer, peer: Peer) -> None:
    sock = peer.sock
    if isinstance(sock, ssl.SSLSocket):
        sock.settimeout(10)
        sock.do_handshake()
        sock.settimeout(None)
    while sock.fileno() >= 0:
        try:
            message = msg.read_frame(sock)
        except msg.SignalingError as exc:
            if not peer.send(msg.ErrorMessage(code="bad_message", message=str(exc))):
                break
            continue
        if message is None:
            break
        server.handle(peer, message)


def _make_handler(server: SignalingServer) -> type[socketserver.BaseRequestHandler]:
    class Handler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            sock: socket.socket = self.request
            tls = server.tls_context
            if tls is not None:
                # Never block the accept loop while waiting for a TLS client.
                sock = tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
            peer = Peer(peer_id=f"{self.client_address[0]}:{self.client_address[1]}", sock=sock)
            try:
                if not server.register(peer, self.server):
                    return
                _read_messages(server, peer)
            except (OSError, NetworkError) as exc:
                logger.debug("信令对端断开 %s: %s", peer.peer_id, exc)
            finally:
                server.unregister(peer)
                peer.close()

    return Handler


def create_authenticator(secret: str, *, allow_anonymous: bool = False) -> Authenticator:
    """用共享密钥构造令牌校验器.

    Returns:
        按指定匿名策略校验令牌的认证器。

    """
    return Authenticator(TokenSigner(secret), allow_anonymous=allow_anonymous)


__all__ = ["Peer", "SignalingServer", "create_authenticator"]
