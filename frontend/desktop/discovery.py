"""Device discovery over network interface broadcasts."""

from __future__ import annotations

import hashlib
import ipaddress
import platform
import socket
import time
import uuid
from typing import Any

from PySide6.QtCore import QByteArray, QObject, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket, QHostAddress, QNetworkProxy, QUdpSocket

from backend.platform import detect

from . import __version__
from .network_candidates import network_candidates
from .network_interfaces import network_interfaces
from .wire import DISCOVERY_PROTOCOL as PROTOCOL
from .wire import MAX_DATAGRAM, decode_discovery, discovery_bytes

DISCOVERY_PORT = 49320
DISCOVERY_PORTS = (DISCOVERY_PORT, 39220, 43220)
PEER_TTL_S = 15.0
QUERY_INTERVAL_S = 4.0
ANNOUNCE_INTERVAL_S = 4.0


class DiscoveryService(QObject):
    """Discover Elink peers and merge their live network paths."""

    peers_changed = Signal(list)
    status_changed = Signal(str)

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        port: int = DISCOVERY_PORT,
        instance_id: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._ports = DISCOVERY_PORTS if port == DISCOVERY_PORT else (port,)
        self._id = instance_id or _machine_id()
        self._name = socket.gethostname().strip()[:80] or "elink"
        self._platform = f"{platform.system()} {platform.release()}".strip()[:40]
        self._hosting = False
        self._session_port = 0
        self._busy = False
        self._running = False
        self._peers: dict[str, dict[str, Any]] = {}
        self._last_query = 0.0
        self._last_announce = 0.0
        self._last_fingerprint = ()
        self._interfaces: list[dict] = []
        self._bindings: dict[str, tuple[QUdpSocket, dict]] = {}
        self._candidates: list[dict] = []
        self._last_targeted_queries: dict[tuple[str, int], float] = {}
        self._status = ""

        self._socket = QUdpSocket(self)
        self._socket.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self._socket.readyRead.connect(self._read_datagrams)
        self._timer = QTimer(self)
        self._timer.setInterval(2000)
        self._timer.timeout.connect(self._tick)
        self._retry = QTimer(self)
        self._retry.setInterval(250)
        self._retry.timeout.connect(self._refresh_target)
        self._target = ""
        self._target_ip = ""
        self._target_deadline = 0.0

    # ---- 生命周期 ----
    @property
    def running(self) -> bool:
        return self._running

    @property
    def identity(self) -> str:
        return self._id

    @property
    def name(self) -> str:
        return self._name

    def set_name(self, name: str) -> None:
        if not name or name == self._name:
            return
        self._name = name
        if self._running:
            self._announce()
            data = QByteArray(discovery_bytes(self._payload("announce")))
            for paths in self._peers.values():
                for ip in paths:
                    self._send_to_ports(self._socket, data, QHostAddress(ip))

    def set_connection(self, port: int, busy: bool) -> None:
        state = (int(port), bool(busy))
        if state != (self._session_port, self._busy):
            self._session_port, self._busy = state
            if self._running:
                self._announce()

    def start(self) -> bool:
        if self._running:
            return True
        flags = QAbstractSocket.BindFlag.DontShareAddress
        for port in self._ports:
            if self._socket.bind(QHostAddress("0.0.0.0"), port, flags):
                break
        else:
            ports = "/".join(map(str, self._ports))
            message = f"设备发现不可用：UDP {ports} 无法监听（{self._socket.errorString()}）"
            self.status_changed.emit(message)
            return False
        self._running = True
        self._last_query = 0.0
        self._last_announce = 0.0
        self._timer.start()
        self.refresh()
        return True

    def stop(self) -> None:
        if not self._running:
            return
        self._timer.stop()
        self._retry.stop()
        self._target = ""
        for bound, _interface in self._bindings.values():
            bound.close()
            bound.deleteLater()
        self._bindings.clear()
        self._interfaces.clear()
        self._candidates.clear()
        self._last_targeted_queries.clear()
        self._status = ""
        self._socket.close()
        self._running = False
        self._peers.clear()
        self._publish(force=True)
        self.status_changed.emit("设备发现已关闭")

    def set_hosting(self, hosting: bool) -> None:
        """主机模式启动/停止时更新广播内容。"""
        hosting = bool(hosting)
        changed = hosting != self._hosting
        self._hosting = hosting
        if changed and self._running:
            self._announce()

    def refresh(self) -> None:
        """立即发一次查询与广播；定时器持续维护设备列表。"""
        if not self._running:
            return
        self._update_interfaces()
        self._send_query()
        self._announce()
        self._publish(force=True)

    def peers(self) -> list[dict[str, Any]]:
        return self._snapshot()

    def confirm_after_close(self, peer: dict) -> None:
        identifier = peer.get("id")
        if not self._running or not identifier:
            return
        self.cancel_other_refresh(identifier)
        now = time.monotonic()
        self._prune(now)
        # Only a new announcement may replace the pre-session idle state.
        for path in self._peers.get(identifier, {}).values():
            path["_pending"] = True
        self._target = identifier
        self._target_ip = peer["ip"]
        self._target_deadline = now + 2.0
        self._retry.start()
        self._publish()
        self._refresh_target()

    def cancel_other_refresh(self, identifier: str) -> None:
        if self._target and self._target != identifier:
            self._target = ""
            self._retry.stop()
            self._publish()

    def _refresh_target(self) -> None:
        if not self._target or not self._running:
            return
        if time.monotonic() >= self._target_deadline:
            self.cancel_other_refresh("")
            return
        data = QByteArray(discovery_bytes(self._payload("query", nonce=uuid.uuid4().hex[:12])))
        self._send_to_ports(self._socket, data, QHostAddress(self._target_ip))

    # ---- 定时器 ----
    def _tick(self) -> None:
        now = time.monotonic()
        self._update_interfaces()
        self._prune(now)
        if now - self._last_query >= QUERY_INTERVAL_S:
            self._send_query()
        if now - self._last_announce >= ANNOUNCE_INTERVAL_S:
            self._announce()
        self._publish()

    def _prune(self, now: float) -> None:
        for identifier, paths in list(self._peers.items()):
            for ip, peer in list(paths.items()):
                if now - peer["_seen"] > PEER_TTL_S:
                    del paths[ip]
            if not paths:
                del self._peers[identifier]

    def _update_interfaces(self) -> None:
        self._interfaces = network_interfaces()
        active = {}
        for interface in self._interfaces:
            if not interface["up"] or interface["loopback"]:
                continue
            for entry in interface["addresses"]:
                address = ipaddress.ip_address(entry["ip"])
                if address.version == 4 and not address.is_unspecified:
                    active[str(address)] = {**interface, **entry}
        for ip in self._bindings.keys() - active.keys():
            bound, _interface = self._bindings.pop(ip)
            bound.close()
            bound.deleteLater()
        for ip, interface in active.items():
            if ip in self._bindings:
                self._bindings[ip] = (self._bindings[ip][0], interface)
                continue
            bound = QUdpSocket(self)
            bound.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
            if bound.bind(QHostAddress(ip), 0):
                bound.readyRead.connect(lambda bound=bound: self._read_datagrams(bound))
                self._bindings[ip] = (bound, interface)
            else:
                self.status_changed.emit(
                    f"网卡 {interface['name']} 发现不可用：{bound.errorString()}"
                )
                bound.deleteLater()
        self._candidates = network_candidates(self._interfaces)
        targets = {(item["ip"], item["interface_index"]) for item in self._candidates}
        self._last_targeted_queries = {
            target: sent
            for target, sent in self._last_targeted_queries.items()
            if target in targets
        }
        self._publish_status()

    def _publish_status(self) -> None:
        message = f"自动发现 · UDP {self._socket.localPort()} · {len(self._bindings)} 个网络地址"
        if not self._bindings:
            message += " · 等待网络连接"
        if message != self._status:
            self._status = message
            self.status_changed.emit(message)

    # ---- 收发 ----
    def _read_datagrams(self, receiver: QUdpSocket | None = None) -> None:
        receiver = receiver or self._socket
        while receiver.hasPendingDatagrams():
            size = receiver.pendingDatagramSize()
            if size <= 0 or size > MAX_DATAGRAM:
                receiver.readDatagram(size)
                continue
            data, sender, source_port = receiver.readDatagram(size)
            try:
                message = decode_discovery(bytes(data))
            except (UnicodeDecodeError, ValueError):
                continue
            if message["id"] == self._id:
                continue
            ip = sender.toString()
            if not _valid_ip(ip):
                # Windows 上模拟器的查询可能来自回环地址。只回复，不登记为设备路径。
                if (
                    receiver is self._socket
                    and sender.protocol() == QAbstractSocket.NetworkLayerProtocol.IPv4Protocol
                    and sender.isLoopback()
                    and 0 < source_port <= 65535
                    and detect().is_windows
                    and message["kind"] == "query"
                    and message.get("platform") == "Android"
                    and not message["hosting"]
                    and message.get("session_port") == 0
                    and message.get("roles") == []
                ):
                    receiver.writeDatagram(
                        discovery_bytes(self._payload("announce")), sender, source_port
                    )
                continue
            if message["kind"] == "query":
                reply = discovery_bytes(self._payload("announce"))
                receiver.writeDatagram(reply, sender, source_port)
            else:
                interface = self._bindings.get(receiver.localAddress().toString())
                source = interface[1]["name"] if interface else self._source_for(ip)
                self._remember(message, ip, source)
            self._publish()

    def _send_query(self) -> None:
        self._last_query = time.monotonic()
        payload = self._payload("query", nonce=uuid.uuid4().hex[:12])
        self._broadcast(payload)
        data = QByteArray(discovery_bytes(payload))
        now = time.monotonic()
        bindings = {interface["index"]: bound for bound, interface in self._bindings.values()}
        for candidate in self._candidates:
            target = (candidate["ip"], candidate["interface_index"])
            bound = bindings.get(candidate["interface_index"])
            if bound is None or now - self._last_targeted_queries.get(target, 0) < QUERY_INTERVAL_S:
                continue
            self._send_to_ports(bound, data, QHostAddress(candidate["ip"]))
            self._last_targeted_queries[target] = now

    def _announce(self) -> None:
        self._last_announce = time.monotonic()
        self._broadcast(self._payload("announce"))

    def _send_to_ports(self, bound: QUdpSocket, data: QByteArray, target: QHostAddress) -> None:
        for port in self._ports:
            bound.writeDatagram(data, target, port)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        data = QByteArray(discovery_bytes(payload))
        for bound, interface in self._bindings.values():
            # /31 and /32 tunnels have no usable subnet broadcast.
            if (
                interface["can_broadcast"]
                and interface["broadcast"]
                and 0 <= interface["prefix"] < 31
            ):
                self._send_to_ports(bound, data, QHostAddress(interface["broadcast"]))

    def _payload(self, kind: str, **extra: Any) -> dict[str, Any]:
        roles = detect().desktop_roles
        if not self._session_port:
            roles = tuple(role for role in roles if role != "host")
        payload: dict[str, Any] = {
            "proto": PROTOCOL,
            "kind": kind,
            "id": self._id,
            "name": self._name,
            "platform": self._platform,
            "version": __version__,
            "hosting": self._hosting and "host" in roles,
            "session_port": self._session_port if "host" in roles else 0,
            "roles": list(roles),
            "probe_only": "host" in roles and self._session_port > 0,
            "desktop_tls": "host" in roles and self._session_port > 0,
            "mobile_session_v1": detect().is_windows and "host" in roles and self._session_port > 0,
            "busy": self._busy,
        }
        payload.update(extra)
        return payload

    # ---- 状态 ----
    def _source_for(self, ip: str) -> str:
        address = ipaddress.ip_address(ip)
        for local_ip, (_bound, interface) in self._bindings.items():
            if address in ipaddress.ip_network(f"{local_ip}/{interface['prefix']}", strict=False):
                return interface["name"]
        return ""

    def _remember(self, message: dict[str, Any], ip: str, interface: str = "") -> None:
        identifier = message["id"]
        if identifier == self._target and not message.get("busy"):
            self._retry.stop()
            self._target = ""
        paths = self._peers.setdefault(identifier, {})
        # Arrival order breaks ties on platforms with coarse monotonic clocks.
        paths.pop(ip, None)
        paths[ip] = {
            "id": identifier,
            "name": message["name"],
            "platform": message.get("platform", ""),
            "version": message.get("version", ""),
            "hosting": bool(message.get("hosting")),
            "session_port": int(message.get("session_port") or 0),
            "busy": bool(message.get("busy")),
            "roles": message.get("roles", ["host"] if message.get("session_port") else []),
            "probe_only": message.get("probe_only", False),
            "desktop_tls": message.get("desktop_tls") is True,
            "ip": ip,
            "interface": interface,
            "_seen": time.monotonic(),
        }

    def _snapshot(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        peers = []
        for paths in self._peers.values():
            live = [peer for peer in paths.values() if now - peer["_seen"] <= PEER_TTL_S]
            if not live:
                continue
            newest = live[-1]
            live.sort(key=lambda peer: peer["ip"])
            # Keep the stable address for display-only peers without a listener.
            item = {key: value for key, value in newest.items() if not key.startswith("_")}
            if not any(path["session_port"] for path in live):
                item.update(ip=live[0]["ip"], interface=live[0]["interface"])
            if newest.get("_pending"):
                item["confirmation"] = "pending" if self._target == item["id"] else "timeout"
            item["addresses"] = [
                {"ip": peer["ip"], "interface": peer["interface"]} for peer in live
            ]
            peers.append(item)
        peers.sort(key=lambda item: (item.get("name", "").casefold(), item.get("ip", "")))
        return peers

    def _publish(self, *, force: bool = False) -> None:
        peers = self._snapshot()
        fingerprint = tuple(tuple(sorted(peer.items())) for peer in peers)
        if force or fingerprint != self._last_fingerprint:
            self._last_fingerprint = fingerprint
            self.peers_changed.emit(peers)


def _machine_id() -> str:
    raw = f"elink-lite:{socket.gethostname()}:{uuid.getnode()}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _valid_ip(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value)
        return address.version == 4 and not (
            address.is_unspecified
            or address.is_loopback
            or address.is_multicast
            or value == "255.255.255.255"
        )
    except ValueError:
        return False


__all__ = ["DiscoveryService", "DISCOVERY_PORT"]
