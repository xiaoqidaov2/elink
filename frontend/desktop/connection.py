"""Persistent desktop session negotiation; media runs only for an active request."""

from __future__ import annotations

import time
import uuid
from dataclasses import replace

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket, QHostAddress, QNetworkProxy, QTcpServer, QTcpSocket

from backend.config.schema import WINDOWS_CAPTURE_BACKENDS
from backend.media.video.codec.probe import (
    CODEC_DEVICE_KEYS,
    checked_capabilities,
    codec_options,
    compatible_choices,
)
from backend.platform import detect

from . import settings as user_settings
from .access import DesktopIdentity, DesktopTLS, OwnerCheck
from .error_report import remote_details, remote_message, save_error
from .service import HostSettings, SessionService, ViewerSettings
from .settings import PICTURE_KEYS, picture_settings, saved_picture, stream_fields
from .wire import SESSION_PROTOCOL, encode_session, session_messages, valid_id

PROTOCOL = SESSION_PROTOCOL
SESSION_PORT = 49321
TIMEOUT_S = 30.0


class DesktopConnection(QObject):
    changed = Signal()
    error = Signal(str)
    connected = Signal(object)
    picture_applied = Signal(dict)
    picture_preferred = Signal()
    mode_applied = Signal(bool)
    finished = Signal()
    capabilities_changed = Signal()
    capture_changed = Signal()
    codec_selection_required = Signal()

    def __init__(
        self,
        service: SessionService,
        identity: str,
        host: HostSettings,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.service, self.identity, self.host = service, identity, host
        self.server = QTcpServer(self)
        self.server.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.server.newConnection.connect(self._accept)
        self.socket: QTcpSocket | None = None
        self._connection_context: dict = {}
        self.role = ""
        self.phase = "idle"
        self._buffer = bytearray()
        self._last_rx = self._started = time.monotonic()
        self._picture: dict = {}
        self._previous: dict | None = None
        self._control = True
        self._mobile = False
        self._mobile_audio = self._mobile_touch = self._mobile_picture = False
        self._picture_seq = 0
        self._mobile_answered = False
        self.credentials = DesktopIdentity(user_settings.data_dir())
        self._owner_check: OwnerCheck | None = None
        self._tls = None
        self._visitor = ""
        self._share_allowed = False
        self._incoming_format = None
        self._portal = None
        self._control_granted = False
        self._peer: dict = {}
        self._viewer = ViewerSettings()
        self._pending_action = None
        self._session_id = ""
        self._stop_deadline = 0.0
        self._ping_token = None
        self._closing = False
        self._remote_close_pending = False
        self._remote_close_timer = QTimer(self)
        self._remote_close_timer.setSingleShot(True)
        self._remote_close_timer.setInterval(25)
        self._remote_close_timer.timeout.connect(self._finish_remote_close)
        self._codec_enabled = False
        self._peer_caps = None
        self._selection = None
        self._prior_selection = None
        self._preferences = codec_options({})
        self._applied_options = codec_options({})
        self._desired_picture = {}
        self._desired_options = codec_options({})
        self._queued_picture = None
        self._initial_fallback = False
        self._rejected_implementations = set()
        self._choices = []
        self._revision = 0
        self._offer_sent = False
        self._rollback = False
        self._host_attempted = False
        self._live_enabled = False
        self._live = None
        self._live_committing = False
        self._reset_capture()
        self.fault_id = ""
        self._fault_source = "local"
        self.changed.connect(self._update_error_context)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        service.host_prepared.connect(self._host_prepared)
        if detect().is_windows:
            service.frame_ready.connect(self.frame_presented)
        service.state_changed.connect(self._service_state)
        if hasattr(service, "rtc_signal"):
            service.rtc_signal.connect(
                lambda value: self._send("rtc", description=value)
                if self.phase not in {"idle", "stopping"}
                else None
            )
        if hasattr(service, "refresh_codecs"):
            service.capabilities_changed.connect(self._capabilities_ready)
            service.codec_validated.connect(self._codec_validated)
        if hasattr(service, "live_updated"):
            service.live_updated.connect(self._live_updated)

    @property
    def codec_capabilities(self):
        local = getattr(self.service, "codec_capabilities", None)
        return self._peer_caps, local

    @property
    def picture_preferences(self):
        return dict(self._desired_picture), dict(self._desired_options)

    def merge_device_preferences(self, defaults: ViewerSettings) -> ViewerSettings:
        """只合并当前设备的选择，不将协商参数作为下一台设备的默认值。"""
        if not self._peer.get("id"):
            return defaults
        peer_id = str(self._peer["id"])
        changes = {}
        for name in ("picture_preferences", "codec_preferences", "capture_preferences"):
            current = getattr(self._viewer, name)
            if peer_id in current:
                changes[name] = {**getattr(defaults, name), peer_id: current[peer_id]}
        return replace(defaults, **changes)

    def remember_initial_picture(self, defaults: ViewerSettings) -> bool:
        if not self._peer.get("id"):
            return False
        peer_id = str(self._peer["id"])
        if peer_id in defaults.picture_preferences:
            return False
        user_settings.remember_device_picture(defaults, peer_id, self._viewer)
        return peer_id in defaults.picture_preferences

    def _reset_capture(self):
        self.capture_choices = ()
        self.capture_policy = self._desired_capture = self._starting_capture = "auto"
        self.capture_actual = ""
        self.capture_error = ""
        self._legacy_hevc = False

    def _capture_status(self):
        if not self.capture_choices or self.role != "host":
            return {}
        return dict(
            capture_backend=self._starting_capture,
            capture_actual=getattr(self.service, "actual_capture", ""),
        )

    def _read_capture_status(self, message):
        actual = message.get("capture_actual")
        if (
            actual in (*WINDOWS_CAPTURE_BACKENDS, "gdi", "x11grab", "pipewire")
            and actual != self.capture_actual
        ):
            self.capture_actual = actual
            self.capture_changed.emit()

    @property
    def requested_capture(self):
        return self._desired_capture

    @property
    def capture_pending(self):
        return (
            self._desired_capture != self.capture_policy
            or self._starting_capture != self.capture_policy
            or bool(self._live and self._live.get("capture_backend") is not None)
        )

    def _capabilities_ready(self):
        self.capabilities_changed.emit()
        if not self._codec_enabled:
            return
        local = getattr(self.service, "codec_capabilities", None)
        if local is None:
            return
        if self.role == "host" and self.phase == "negotiating" and not self._offer_sent:
            self._offer_sent = True
            self._send(
                "capabilities",
                capabilities=local,
                **({"capture_backends": self.capture_choices} if self.capture_choices else {}),
                live_settings=not self._mobile and hasattr(self.service, "update_live"),
            )
        elif self.role == "viewer" and self.phase == "negotiating" and self._peer_caps is not None:
            self._begin_choices()

    def refresh_codecs(self):
        if self.role != "viewer" or self.phase != "active" or not self._codec_enabled:
            return
        self._preferences = dict(self._applied_options)
        self._peer_caps = None
        self.service.codec_capabilities = None
        self._host_attempted = False
        self.phase = "negotiating"
        self._started = time.monotonic()
        self._send("refresh_codecs")
        self._stop_then(lambda: self.service.refresh_codecs(self._viewer.ffmpeg_path, refresh=True))
        self.capabilities_changed.emit()
        self.changed.emit()

    def _begin_choices(self):
        if self._revision == 0:
            self._queued_picture = None
        try:
            self._choices = [
                choice
                for choice in compatible_choices(
                    self._peer_caps, self.service.codec_capabilities, self._preferences
                )
                if not any(choice[key] == name for key, name in self._rejected_implementations)
            ]
        except ValueError as exc:
            if self._fallback_initial_choice(str(exc)):
                return
            if self.service.running:
                if self._previous is not None:
                    self._picture, self._previous = self._previous, None
                self._preferences = dict(self._applied_options)
                self.phase = "active"
                self.error.emit(str(exc))
                self.changed.emit()
                self._apply_queued_picture()
            else:
                self.phase = "selection"
                self._send("selection_pending")
                self.error.emit(str(exc))
                self.changed.emit()
                if self._queued_picture is None:
                    self.codec_selection_required.emit()
                self._apply_queued_picture()
            return
        self._try_choice()

    def _try_choice(self):
        if not self._choices:
            if self._fallback_initial_choice("所选编解码组合未能启动"):
                return
            if not self._host_attempted and self.service.running:
                if self._previous is not None:
                    self._picture, self._previous = self._previous, None
                self._selection, self._prior_selection = self._prior_selection, None
                self._preferences = dict(self._applied_options)
                self.phase = "active"
                self.changed.emit()
                self._apply_queued_picture()
                return
            self._send("restore")
            self.phase = "updating"
            self._started = time.monotonic()
            return
        self._selection = self._choices.pop(0)
        self._revision += 1
        self.phase = "validating"
        self._started = time.monotonic()
        self.service.validate_codec(
            self._revision, "decoder", self._selection, self._picture, self._viewer.ffmpeg_path
        )
        self.changed.emit()

    def _fallback_initial_choice(self, reason):
        if (
            self._previous is not None
            or self._initial_fallback
            or all(
                self._preferences.get(axis, "auto") == "auto"
                for axis in ("encoder", "decoder", *CODEC_DEVICE_KEYS)
            )
        ):
            return False
        self._initial_fallback = True
        codec = self._preferences["codec"]
        options = codec_options({"codec": codec})
        try:
            compatible_choices(self._peer_caps, self.service.codec_capabilities, options)
        except ValueError:
            options = codec_options({})
        self._preferences = options
        self.error.emit(f"{reason}，本次连接改用自动编解码")
        self._begin_choices()
        return True

    def _codec_validated(self, revision, reason):
        if revision != self._revision or self.phase != "validating":
            return
        if reason:
            if self.role == "viewer":
                self._rejected_implementations.add(("decoder", self._selection["decoder"]))
                if self._preferences["decoder"] == "auto":
                    self._choices = [
                        item
                        for item in self._choices
                        if item["decoder"] != self._selection["decoder"]
                    ]
                else:
                    self._choices = []
                if not self._choices:
                    self.error.emit(f"解码器验证失败：{reason}")
                self._try_choice()
            else:
                self.phase = "active" if self.service.running else "negotiating"
                self._send(
                    "candidate_failed",
                    message=f"编码器验证失败：{reason}",
                    backend="encoder",
                    revision=self._revision,
                )
            return
        if self.role == "viewer":
            self.phase = "updating"
            self._host_attempted = True
            self._send(
                "select",
                picture=self._picture,
                selection=self._selection,
                **({"capture_backend": self._starting_capture} if self.capture_choices else {}),
                preference=self._preferences,
                capabilities=self.service.codec_capabilities,
                revision=self._revision,
                transport="webrtc",
            )
        elif self.service.running:
            self.phase = "updating"
            self._request_media_stop()
        else:
            self._start_host()
        self.changed.emit()

    def _restore_codecs(self):
        if self._previous is None:
            self._fail("所选编解码组合未能启动，请选择其他可用选项")
            return
        self._picture, self._previous = self._previous, None
        self._selection, self._prior_selection = self._prior_selection, None
        self._rollback = True
        self._send("rollback", message="编解码设置失败，恢复此前参数")
        self.phase = "updating"
        self._started = time.monotonic()
        self._request_media_stop()

    @property
    def busy(self) -> bool:
        return self.phase != "idle" or self.service.running

    def start(self, port: int = SESSION_PORT) -> bool:
        if "host" not in detect().desktop_roles:
            return False
        if self.server.isListening():
            return True
        if not self.server.listen(QHostAddress.SpecialAddress.AnyIPv4, port):
            detail = f"连接监听失败：{self.server.errorString()}"
            self._report(detail)
            self.error.emit(detail)
            return False
        self.changed.emit()
        return True

    def close(self) -> None:
        self.server.close()
        self._closing = True
        if hasattr(self.service, "cancel_codec_validation"):
            self.service.cancel_codec_validation(include_probe=True)
        self.disconnect()
        if self.phase == "idle":
            self._timer.stop()

    def _attach(self, sock: QTcpSocket, role: str) -> None:
        self._tls = None
        self._incoming_format = None
        self._mobile = False
        self._mobile_audio = self._mobile_touch = self._mobile_picture = False
        self._picture_seq = 0
        self._mobile_answered = False
        self._visitor = ""
        self._share_allowed = False
        self._control_granted = False
        self._reset_capture()
        self.socket, self.role = sock, role
        self._remote_close_timer.stop()
        self._remote_close_pending = False
        if role == "viewer":
            self._connection_context = {
                "peer": self._peer["ip"],
                "target_ip": self._peer["ip"],
                "target_port": int(self._peer["session_port"]),
                "proxy_type": sock.proxy().type().name,
            }
            sock.connected.connect(lambda: self._record_endpoints(sock))
        else:
            # Accepted sockets report DefaultProxy even for an explicitly direct listener.
            self._connection_context = {"proxy_type": self.server.proxy().type().name}
            self._record_endpoints(sock)
        self._clear_failure()
        self.service.failure_id = ""
        self.service.failure_message = ""
        self._buffer.clear()
        self._last_rx = self._started = time.monotonic()
        self.phase = "connecting"
        self._session_id = uuid.uuid4().hex if role == "viewer" else ""
        self._stop_deadline = 0.0
        self._ping_token = None
        self._codec_enabled = False
        self._live_enabled = False
        self._live = None
        self._live_committing = False
        self._peer_caps = None
        self._selection = self._prior_selection = None
        self._revision = 0
        self._offer_sent = self._rollback = self._host_attempted = False
        self._queued_picture = None
        self._initial_fallback = False
        self._rejected_implementations.clear()
        sock.readyRead.connect(lambda: self._read() if sock is self.socket else None)
        sock.disconnected.connect(lambda: self._disconnected(sock))
        sock.errorOccurred.connect(lambda error: self._socket_error(sock, error))
        sock.disconnected.connect(lambda: self._flush_remote_close(sock))
        self.changed.emit()

    def _record_endpoints(self, sock: QTcpSocket) -> None:
        if sock is not self.socket:
            return
        # Qt can clear both endpoints before the final disconnect report is written.
        self._connection_context.update(
            local_ip=sock.localAddress().toString(),
            local_port=sock.localPort(),
            peer=sock.peerAddress().toString() or self._connection_context.get("peer", ""),
            peer_port=sock.peerPort(),
        )
        self._update_error_context()

    def _accept(self) -> None:
        while self.server.hasPendingConnections():
            sock = self.server.nextPendingConnection()
            if self.busy:
                # A short-lived rejection socket must flush its final protocol frame
                # before closing, otherwise the requester sees only a generic TCP reset.
                sock.disconnected.connect(sock.deleteLater)
                sock.write(self._encode("error", message="设备正在使用中"))
                sock.flush()
                sock.disconnectFromHost()
                continue
            self._attach(sock, "host")

    def connect_peer(self, peer: dict, viewer: ViewerSettings, control: bool) -> None:
        if (
            "controller" if control else "viewer"
        ) not in detect().desktop_roles or "host" not in peer.get("roles", ["host"]):
            self.error.emit("当前设备不支持此连接模式")
            return
        if self.busy:
            self.error.emit("已有会话正在连接或运行")
            return
        self._clear_failure()
        try:
            if peer.get("desktop_tls") is not True:
                raise ValueError("对方不支持加密连接，无法共享桌面")
            viewer = user_settings.for_device(viewer, str(peer["id"]))
            picture = saved_picture(viewer)
            port = int(peer["session_port"])
            if not 0 < port <= 65535:
                raise ValueError("连接端口无效")
        except (KeyError, ValueError, TypeError, OSError) as exc:
            self._report(exc)
            self.error.emit(str(exc))
            return
        if self.credentials.managed is None:
            # Discovery can suggest a path, never the authorization decision.
            for route in peer.get("addresses", ()):
                if str(route.get("interface", "")).lower() in (
                    "tailscale",
                    "tailscale0",
                ) and route.get("ip"):
                    peer = dict(peer, ip=route["ip"])
                    break
        self._peer, self._viewer = dict(peer), replace(viewer)
        self._picture, self._previous, self._control = picture, None, control
        if hasattr(self.service, "refresh_codecs"):
            self.service.refresh_codecs(viewer.ffmpeg_path)
        try:
            default = (
                {"codec": "h264"} if detect().is_windows else {"codec": "h264", "decoder": "h264"}
            )
            self._preferences = codec_options(
                viewer.codec_preferences.get(str(peer["id"]), default)
            )
        except (ValueError, AttributeError):
            self._preferences = codec_options({})
        self._desired_picture, self._desired_options = dict(picture), dict(self._preferences)
        self._applied_options = codec_options({})
        sock = QTcpSocket(self)
        sock.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self._attach(sock, "viewer")

        def connected():
            if sock is self.socket and self.phase == "connecting":
                try:
                    self._tls = DesktopTLS(self.credentials, server=False, target=self._peer["id"])
                    self._tls.receive(sock, b"")
                except Exception:
                    self._fail("无法初始化加密连接，请检查本机身份文件和系统时间", notify=False)

        sock.connected.connect(connected)
        sock.connectToHost(peer["ip"], port)

    def _send_request(self):
        self._update_viewer_control(self._control and self._tls.mode == "control")
        self._send(
            "request",
            target=self._peer["id"],
            control=self._control,
            picture=self._picture,
            codec_selection=hasattr(self.service, "refresh_codecs"),
            capture_selection=hasattr(self.service, "update_live"),
            transport="webrtc",
            live_settings=hasattr(self.service, "update_live"),
        )

    _encode = staticmethod(encode_session)

    def _send(self, kind: str, **values) -> None:
        if self.socket is not None:
            if isinstance(values.get("message"), str):
                values["message"] = remote_message(values["message"])
            if kind in {"error", "media_failed", "candidate_failed", "rollback"}:
                values["diagnostic"] = remote_details(getattr(self.service, "failure_details", {}))
                if self.fault_id:
                    values.setdefault("fault_id", self.fault_id)
                values.setdefault("source", self.identity)
            if self._codec_enabled:
                values.setdefault("revision", self._revision)
            if self._mobile and self._visitor:
                values.setdefault("target", self._visitor)
            data = self._encode(kind, id=self.identity, session=self._session_id, **values)
            if self._tls is None:
                self.socket.write(data)
            elif self._tls.established and self._tls.mode:
                self._tls.send(self.socket, data)

    def _receive(self, sock, data):
        if self.role == "host" and self._incoming_format is None and data:
            # Select exactly once, even when the first TLS record or JSON line is fragmented.
            self._incoming_format = "tls" if data[0] == 0x16 else "json"
            if self._incoming_format == "tls":
                self._tls = DesktopTLS(self.credentials, server=True)
        if self._tls is None:
            return data
        starting = not self._tls.established
        if self.role == "viewer" and starting and self._incoming_format is None and data:
            # A busy listener closes before TLS. Only its exact rejection is valid here.
            if self._buffer or data.startswith(b"{"):
                self._buffer.extend(data)
                busy = self._encode("error", message="设备正在使用中")
                if not busy.startswith(self._buffer):
                    raise ValueError("无效的握手前响应")
                if self._buffer == busy:
                    self._buffer.clear()
                    return busy
                return b""
            self._incoming_format = "tls"
        plain = self._tls.receive(sock, data)
        if starting and self._tls.established:
            if not self._tls.managed:
                check = self._owner_check = OwnerCheck(sock)
                check.checked.connect(lambda ok: self._owner_checked(sock, check, ok, plain))
                check.verify()
                return b""
            if self.role == "viewer":
                self._send_request()
                self.changed.emit()
        return plain

    def _owner_checked(self, sock: QTcpSocket, check: OwnerCheck, ok: bool, plain: bytes) -> None:
        if self.socket is not sock or self._owner_check is not check or self.phase != "connecting":
            return
        self._owner_check = None
        if not ok or sock.state() != QAbstractSocket.SocketState.ConnectedState:
            self._fail("无法验证连接双方属于同一设备所有者，请检查当前网络或受管证书", notify=False)
            return
        allow_input = self.host.allow_inject if self.role == "host" else self._control
        self._tls.mode = "control" if allow_input else "view"
        if self.role == "viewer":
            self._send_request()
            self.changed.emit()
        self._consume(sock, plain)
        if self.socket is sock and sock.bytesAvailable():
            self._read()

    def _read(self) -> None:
        sock = self.socket
        if sock is None or self._owner_check is not None:
            return
        try:
            data = self._receive(sock, bytes(sock.readAll()))
        except Exception as exc:
            detail = (
                str(exc)
                if isinstance(exc, ValueError) and str(exc).startswith(("被控端身份", "主控端证书"))
                else "加密连接失败，请核对设备身份和系统时间"
            )
            self._fail(detail, notify=False)
            return
        if data and self.socket is sock:
            self._consume(sock, data)

    def _consume(self, sock: QTcpSocket, data: bytes) -> None:
        try:
            for message in session_messages(self._buffer, data):
                self._last_rx = time.monotonic()
                self._message(message)
                if self.socket is not sock:
                    return
        except Exception as exc:
            self._report(exc)
            self._fail(str(exc))

    def _open_share(self, mode: str) -> None:
        portal_mode = detect().portal_mode
        self._control_granted = (
            self._control and mode == "control" and self.host.allow_inject and portal_mode != "view"
        )
        if portal_mode == "none":
            self._share_ready(self._control_granted)
            return
        from backend.media.video.capture.linux.portal import PortalSession

        self._started = time.monotonic()
        self._portal = PortalSession(self._control_granted)
        self.phase = "portal"
        self.changed.emit()

    def _share_ready(self, control: bool) -> None:
        self._share_allowed = True
        self._control_granted = self._control_granted and control and self.host.allow_inject
        if self._control and not self._control_granted:
            self._control = False
            self._send("mode", control=False)
        self._begin_host_request()

    def _begin_host_request(self):
        self._started = time.monotonic()
        if self._codec_enabled:
            self.phase = "negotiating"
            self.service.refresh_codecs(self.host.ffmpeg_path)
            self._capabilities_ready()
        else:
            self._start_host()
        self.changed.emit()

    def _message(self, message: dict) -> None:
        kind = message.get("kind")
        if kind == "secure" and self.phase == "connecting":
            raise ValueError("不支持此连接扩展，请从设备列表重新发起普通连接")
        if self.phase == "probing":
            if (
                kind != "bye"
                or message.get("session") != self._session_id
                or message.get("id") != self._probe_peer
                or message.get("target") != self.identity
            ):
                raise ValueError("连接验证已失效")
            self._send("bye_ack", target=self._probe_peer)
            self._finish_probe()
            return
        if kind == "probe":
            if self.phase != "connecting":
                return
            if (
                self.role != "host"
                or "host" not in detect().desktop_roles
                or self.service.running
                or message.get("target") != self.identity
                or not valid_id(message.get("id"))
                or not valid_id(message.get("session"))
                or message["id"] == self.identity
            ):
                raise ValueError("连接验证请求无效")
            self._probe_peer = message["id"]
            self._session_id = message["session"]
            self.phase = "probing"
            self._send("probe_ack", target=self._probe_peer, roles=list(detect().desktop_roles))
            return
        if self._mobile and (
            message.get("id") != self._visitor
            or message.get("session") != self._session_id
            or message.get("target") != self.identity
        ):
            raise ValueError("移动会话标识不匹配")
        if self._mobile:
            if kind == "mobile_picture" and self._mobile_picture:
                if (
                    self.phase == "active"
                    and type(message.get("revision")) is int
                    and message["revision"] == self._revision
                ):
                    self._apply_mobile_picture(message)
                return
            if kind not in {
                "select",
                "rtc",
                "active",
                "mode",
                "bye",
                "bye_ack",
                "ping",
                "pong",
                "error",
            }:
                raise ValueError("移动会话不支持该消息")
            if kind in {"rtc", "active", "mode"} and (
                type(message.get("revision")) is not int or message["revision"] != self._revision
            ):
                return
            if kind == "select" and self.phase != "negotiating":
                return
        if self._session_id and message.get("session", self._session_id) != self._session_id:
            return
        if kind == "live_applied" and (
            self._live is None
            or self._live.get("stage") != "host"
            or type(message.get("revision")) is not int
            or message["revision"] != self._revision
        ):
            return
        if kind in ("live_applied", "live_configure", "select", "ready") and self.capture_choices:
            if message.get("session") != self._session_id:
                return
        if kind == "live_configure" and (
            type(message.get("revision")) is not int
            or message["revision"] <= self._revision
            or self._live is not None
        ):
            return
        if (
            self._codec_enabled
            and kind
            in {
                "ready",
                "candidate_failed",
                "stop_media",
                "stopped",
                "active",
                "media_failed",
                "rtc",
            }
            and message.get("revision", self._revision) != self._revision
        ):
            return
        if self.phase == "stopping":
            if kind == "bye":
                self._send("bye_ack")
                self._complete_disconnect()
            elif kind == "bye_ack":
                self._complete_disconnect()
            return
        if (
            self._codec_enabled
            and self.role == "host"
            and self.phase == "negotiating"
            and kind in {"active", "media_failed"}
        ):
            # The peer may finish or fail while this attempt is already being replaced.
            return
        if kind == "rtc":
            if self.phase not in {"preparing", "receiving", "active"}:
                raise ValueError("WebRTC 信令与当前会话不匹配")
            if self._mobile:
                description = message.get("description")
                if (
                    self._mobile_answered
                    or not isinstance(description, dict)
                    or description.get("type") != "answer"
                    or not isinstance(description.get("sdp"), str)
                    or not 0 < len(description["sdp"]) <= 100000
                ):
                    raise ValueError("移动端 WebRTC 应答无效")
                self._mobile_answered = True
            self.service.receive_rtc(message["description"])
            return
        if kind == "error":
            self._remote_failure(message)
            self._fail(str(message.get("message", "连接失败")), notify=False)
        elif (
            kind == "remembered" and self.role == "viewer" and self.phase == "active" and self._tls
        ):
            if message.get("id") != self._peer["id"] or message.get("session") != self._session_id:
                raise ValueError("旧版授权回执与当前会话不匹配")
            # A legacy receipt cannot create or expand a local permission.
            return
        elif kind == "ping":
            self._send(
                "pong",
                token=message.get("token"),
                **(self._capture_status() if self.phase == "active" else {}),
            )
        elif kind == "pong":
            if message.get("token") == self._ping_token and self._ping_token is not None:
                if (
                    self.role == "viewer"
                    and self.capture_choices
                    and self.phase == "active"
                    and message.get("revision") == self._revision
                ):
                    self._read_capture_status(message)
                stats = getattr(self.service, "stats", None)
                if stats is not None:
                    stats.extra["rtt_ms"] = (time.monotonic() - self._ping_token) * 1000
                    stats.extra["rtt_sampled_at"] = time.monotonic()
                self._ping_token = None
        elif kind == "bye":
            self._pending_action = None
            self.phase = "stopping"
            self._started = time.monotonic()
            self._send("bye_ack")
            self._complete_disconnect()
        elif self.role == "host" and kind == "request" and self.phase == "connecting":
            if message.get("target") != self.identity or not message.get("id"):
                raise ValueError("目标设备不匹配")
            self._live_enabled = message.get("live_settings") is True and hasattr(
                self.service, "update_live"
            )
            mobile = message.get("mobile_session_v1", False)
            if type(mobile) is not bool or (
                mobile
                and not (
                    detect().is_windows
                    and self._tls
                    and self._tls.established
                    and message.get("codec_selection") is True
                    and hasattr(self.service, "refresh_codecs")
                    and not self._live_enabled
                )
            ):
                raise ValueError("移动会话需要加密连接与编解码协商")
            for feature in ("mobile_touch_v1", "mobile_picture_v1"):
                value = message.get(feature, False)
                if type(value) is not bool or (value and not mobile):
                    raise ValueError("移动能力声明无效")
            self._mobile_touch = message.get("mobile_touch_v1", False)
            self._mobile_picture = message.get("mobile_picture_v1", False) and hasattr(
                self.service, "mobile_picture"
            )
            mobile_audio = message.get("mobile_audio_v1", False)
            if type(mobile_audio) is not bool or (mobile_audio and not mobile):
                raise ValueError("移动音频能力声明无效")
            self._mobile = mobile
            self._mobile_audio = mobile_audio
            self._picture = picture_settings(message["picture"])
            if not isinstance(message.get("control"), bool):
                raise ValueError("会话模式无效")
            self._control = message["control"]
            if message.get("transport") != "webrtc":
                raise ValueError("对端版本不兼容：仅支持 WebRTC")
            if (
                "host" not in detect().desktop_roles
                or not valid_id(message.get("session"))
                or not valid_id(message["id"])
                or self.socket is None
            ):
                raise ValueError("当前桌面无法接受该共享请求")
            self._session_id = message["session"]
            self._previous = None
            self._prior_selection = None
            self._codec_enabled = message.get("codec_selection") is True and hasattr(
                self.service, "refresh_codecs"
            )
            if (
                self._codec_enabled
                and self._live_enabled
                and message.get("capture_selection") is True
            ):
                choices_for = getattr(self.service, "capture_backends_for", None)
                self.capture_choices = (
                    choices_for(self.host.display_index)
                    if choices_for is not None
                    else tuple(getattr(self.service, "capture_backends", ()))
                )
            self._visitor = message["id"]
            if not self._tls or not self._tls.established:
                raise ValueError("桌面共享需要加密连接，请检查两端版本")
            if mobile and not self._tls.managed:
                raise ValueError("移动会话需要受管设备证书")
            if self._tls.mode not in ("view", "control"):
                raise ValueError("无法验证主控端身份和访问范围")
            self._open_share(self._tls.mode)
        elif (
            kind == "capabilities"
            and self.role == "viewer"
            and self.phase in {"connecting", "negotiating"}
        ):
            self._codec_enabled = True
            self._live_enabled = message.get("live_settings") is True and hasattr(
                self.service, "update_live"
            )
            self._peer_caps = checked_capabilities(message["capabilities"])
            choices = message.get("capture_backends")
            if self._live_enabled and isinstance(choices, list) and "auto" in choices:
                self.capture_choices = tuple(
                    k for k in ("auto", *WINDOWS_CAPTURE_BACKENDS) if k in choices
                )
                if self._revision == 0:
                    saved = self._viewer.capture_preferences.get(str(self._peer["id"]))
                    self._starting_capture = self._desired_capture = (
                        saved if saved in self.capture_choices else "auto"
                    )
                self.capture_changed.emit()
            self.phase = "negotiating"
            self._capabilities_ready()
        elif (
            kind == "live_configure"
            and self.role == "host"
            and self.phase == "active"
            and self._live_enabled
        ):
            revision = message.get("revision")
            picture = picture_settings(message["picture"])
            selection = codec_options(message["selection"])
            choices = compatible_choices(
                self.service.codec_capabilities, self._peer_caps, selection
            )
            if selection not in choices or selection["codec"] != self._selection["codec"]:
                raise ValueError("会话内编解码组合无效")
            self._revision = revision
            capture = message.get("capture_backend")
            if "capture_backend" in message and capture not in self.capture_choices:
                self._send(
                    "live_applied",
                    message="被控端不支持此采集方式",
                    picture=self._picture,
                    **self._capture_status(),
                )
                return
            self._live = {"picture": picture, "selection": selection, "capture_backend": capture}
            self.phase = "updating"
            self._started = time.monotonic()
            try:
                self.service.update_live(
                    revision,
                    picture,
                    selection,
                    **({"capture_backend": capture} if capture else {}),
                )
            except (RuntimeError, ValueError) as exc:
                self._live_updated(revision, str(exc))
            self.changed.emit()
        elif kind == "live_applied" and self.role == "viewer" and self._live is not None:
            if message.get("revision") != self._revision:
                return
            capture = self._live.get("capture_backend")
            if (
                capture
                and not message.get("message")
                and (
                    message.get("capture_backend") != capture
                    or message.get("capture_actual")
                    not in (*WINDOWS_CAPTURE_BACKENDS, "gdi", "x11grab", "pipewire")
                    or (capture != "auto" and message["capture_actual"] != capture)
                )
            ):
                message = dict(message, message="被控端未确认采集方式")
            if self.capture_choices:
                self._read_capture_status(message)
            if message.get("message"):
                self._live["stage"] = "rollback"
                self._live["error"] = str(message["message"])
                self.service.update_live(
                    self._revision, self._picture, self._selection, self._viewer
                )
            else:
                self._commit_live()
        elif kind == "active" and self.role == "host" and self.phase == "active":
            return
        elif (
            kind == "select"
            and self.role == "host"
            and self._codec_enabled
            and self.phase in {"negotiating", "active", "validating", "selection"}
        ):
            revision = message.get("revision")
            if type(revision) is not int or revision <= self._revision:
                return
            picture = picture_settings(message["picture"])
            selection = codec_options(message["selection"])
            preference = codec_options(message["preference"])
            peer_caps = checked_capabilities(message["capabilities"])
            if self._mobile and (
                selection["codec"] != "h264" or selection["decoder"] != "h264_mediacodec"
            ):
                raise ValueError("移动会话仅支持 H.264")
            if self._mobile and (
                picture["width"] > 1280
                or picture["height"] > 720
                or picture["fps"] > 30
                or picture["bitrate_kbps"] > 4000
            ):
                raise ValueError("超出移动会话画面范围")
            self._legacy_hevc = message["selection"].get("decoder") == "hevc_pyav"
            if self.capture_choices:
                capture = message.get("capture_backend", "auto")
                if capture not in self.capture_choices or (
                    self.service.running and capture != self._starting_capture
                ):
                    self._send(
                        "candidate_failed",
                        message="采集方式无效",
                        backend="pair",
                        revision=revision,
                    )
                    return
                self._starting_capture = capture
            transport = message.get("transport", "webrtc")
            if transport != "webrtc":
                raise ValueError("对端版本不兼容：仅支持 WebRTC")
            choices = compatible_choices(self.service.codec_capabilities, peer_caps, preference)
            if selection not in choices:
                raise ValueError("所选编解码器未通过双方能力验证")
            if self.phase == "active" and self._previous is None:
                self._previous = dict(self._picture)
                self._prior_selection = dict(self._selection)
            self._rollback = False
            self._peer_caps = peer_caps
            self._picture, self._selection, self._preferences = picture, selection, preference
            self._revision = revision
            self.phase = "validating"
            self._started = time.monotonic()
            self.service.validate_codec(
                revision, "encoder", selection, picture, self.host.ffmpeg_path
            )
        elif kind == "candidate_failed" and self.role == "viewer" and self._codec_enabled:
            self._remote_failure(message)
            reason = str(message.get("message", "编解码器不可用"))
            axis = message.get("backend", "encoder")
            if axis not in {"encoder", "decoder", "pair"}:
                raise ValueError("无效编解码失败类型")
            if axis != "pair":
                self._rejected_implementations.add((axis, self._selection[axis]))
            if axis == "pair":
                pass
            elif self._preferences[axis] == "auto":
                self._choices = [
                    item for item in self._choices if item[axis] != self._selection[axis]
                ]
            else:
                self._choices = []
            if not self._choices:
                self.error.emit(reason)
            self._stop_then(self._try_choice) if self.service.running else self._try_choice()
        elif (
            kind == "restore"
            and self.role == "host"
            and self._codec_enabled
            and self.phase in {"negotiating", "active", "selection"}
        ):
            revision = message.get("revision")
            if type(revision) is not int or revision < self._revision:
                return
            self._revision = revision
            self._restore_codecs()
        elif (
            kind == "selection_pending"
            and self.role == "host"
            and self._codec_enabled
            and self.phase == "negotiating"
        ):
            self.phase = "selection"
        elif (
            kind == "refresh_codecs"
            and self.role == "host"
            and self._codec_enabled
            and self.phase == "active"
        ):
            self._previous = dict(self._picture)
            self._prior_selection = dict(self._selection)
            self._offer_sent = False
            self.service.codec_capabilities = None
            self.phase = "negotiating"
            self._started = time.monotonic()
            self._stop_then(
                lambda: self.service.refresh_codecs(self.host.ffmpeg_path, refresh=True)
            )
        elif self.role == "viewer" and kind == "ready" and self.phase in {"connecting", "updating"}:
            if message.get("id") != self._peer["id"]:
                raise ValueError("设备标识不匹配")
            self._picture = picture_settings(message["picture"])
            if message.get("transport") != "webrtc":
                raise ValueError("对端版本不兼容：仅支持 WebRTC")
            if self.capture_choices:
                if (
                    message.get("capture_backend") == "auto"
                    and self._starting_capture != "auto"
                    and message.get("capture_fallback") is True
                ):
                    if self._desired_capture == self._starting_capture:
                        self._desired_capture = "auto"
                    self._starting_capture = "auto"
                    self.capture_error = "上次选择的采集方式不可用，本次已改用自动"
                    self.error.emit(self.capture_error)
                if message.get("capture_backend") != self._starting_capture:
                    raise ValueError("被控端未确认采集方式")
                self._read_capture_status(message)
            if self._codec_enabled:
                self._selection = codec_options(message["selection"])
                if self._selection not in compatible_choices(
                    self._peer_caps, self.service.codec_capabilities, self._selection
                ):
                    raise ValueError("对端返回了无效编解码组合")
                self._rollback = message.get("rollback") is True
            self.phase = "receiving"
            self._started = time.monotonic()
            self._update_error_context()
            self._viewer = replace(
                self._viewer,
                transport="webrtc",
                control_enabled=self._control,
                session_token=self._session_id,
                clipboard_enabled=self._control and detect().is_windows,
                gamepad_enabled=self._control and detect().is_windows,
                **stream_fields(self._picture),
                **(
                    {
                        "stream_codec": self._selection["codec"],
                        "decoder": self._selection["decoder"],
                    }
                    if self._selection
                    else {"decoder": "h264"}
                ),
            )
            self.service.start_viewer(self._viewer)
            self.connected.emit(self._viewer)
            self.changed.emit()
        elif self.role == "host" and kind == "active" and self.phase == "preparing":
            if self._mobile and not self._mobile_answered:
                raise ValueError("移动端尚未完成 WebRTC 应答")
            self.phase = "active"
            if self._mobile and self._control_granted:
                self.service.set_host_control(True)
                self._send("mode", control=True)
            self._previous = None
            self._prior_selection = None
            self._clear_failure()
            self.changed.emit()
        elif self.role == "host" and kind == "configure" and self.phase == "active":
            self._clear_failure()
            try:
                picture = picture_settings(message["picture"])
            except ValueError as exc:
                self._send("rejected", message=str(exc))
                return
            self._previous, self._picture = self._picture, picture
            self.phase = "updating"
            self._started = time.monotonic()
            self._request_media_stop()
        elif (
            self.role == "viewer"
            and kind == "stop_media"
            and self.phase in {"active", "receiving", "updating"}
        ):
            self.phase = "updating"
            self._started = time.monotonic()
            self._stop_then(lambda: self._send("stopped"))
            self.changed.emit()
        elif self.role == "host" and kind == "stopped" and self.phase == "updating":
            self._stop_then(self._start_host)
        elif self.role == "host" and kind == "media_failed" and self.phase == "preparing":
            self._remote_failure(message)
            if self._codec_enabled and not self._rollback:
                self.phase = "negotiating"
                self._stop_then(
                    lambda: self._send(
                        "candidate_failed",
                        message=str(message.get("message", "画面接收失败")),
                        backend="pair",
                    )
                )
            else:
                self._failed_media(str(message.get("message", "画面接收失败")))
        elif (
            self.role == "host"
            and kind == "mode"
            and (self.phase == "active" or (self._mobile and self.phase == "updating"))
        ):
            if not isinstance(message.get("control"), bool):
                raise ValueError("会话模式无效")
            self._control_granted = (
                self._control_granted and self.host.allow_inject and message["control"]
            )
            self._control = self._control_granted
            self.service.set_host_control(self._control)
            self._send("mode", control=self._control)
            self.changed.emit()
        elif self.role == "viewer" and kind == "mode":
            if "controller" not in detect().desktop_roles:
                return
            if not isinstance(message.get("control"), bool):
                raise ValueError("会话模式无效")
            self._update_viewer_control(self._control and message["control"])
            self.mode_applied.emit(self._control)
        elif kind in {"rejected", "rollback"} and self.role == "viewer":
            self._remote_failure(message)
            self._report(str(message.get("message", "画面设置失败")))
            self.error.emit(str(message.get("message", "画面设置失败")))
            self._clear_failure()
            if kind == "rejected":
                self.phase = "active"
                self.changed.emit()
        else:
            raise ValueError("会话消息与当前状态不匹配")

    def _start_host(self) -> None:
        if not self._share_allowed or (self._control and not self._control_granted):
            raise ValueError("未获本机共享授权")
        self._mobile_answered = False
        self.phase = "preparing"
        self._started = time.monotonic()
        settings = replace(
            self.host,
            **{key: self._picture[key] for key in PICTURE_KEYS},
            transport="webrtc",
            capture_backend=self._starting_capture
            if self.capture_choices
            else self.host.capture_backend,
            # A mobile viewer may take focus only after its first rendered frame.
            mobile_session=self._mobile,
            mobile_audio=self._mobile_audio,
            mobile_touch=self._mobile_touch and self._control_granted,
            allow_inject=self._control and not self._mobile,
            session_token=self._session_id,
            clipboard_enabled=self._control and not self._mobile and detect().is_windows,
            gamepad_enabled=self._control and not self._mobile and detect().is_windows,
            **(
                {"codec": self._selection["codec"], "encoder": self._selection["encoder"]}
                if self._selection
                else {}
            ),
        )
        self._update_error_context()
        try:
            if self._portal is not None:
                self.service.start_host(settings, portal=self._portal)
            elif self.capture_choices and self._starting_capture != "auto":
                self.service.start_host(settings, preferred_capture=True)
            else:
                self.service.start_host(settings)
        except Exception as exc:
            self._report(exc)
            self._failed_media(str(exc))
        self.changed.emit()

    def _host_prepared(self) -> None:
        if self.role == "host" and self.phase == "preparing":
            actual = getattr(self.service, "_host_live", None)
            fallback = (
                self.capture_choices
                and self._starting_capture != "auto"
                and actual is not None
                and actual.capture_backend == "auto"
            )
            if fallback:
                self._starting_capture = "auto"
            if actual is not None:
                self._picture = {**self._picture, "width": actual.width, "height": actual.height}
            # Older WebRTC clients validate these unused port fields.
            selection = self._selection
            if self._legacy_hevc and selection and selection["decoder"] == "hevc":
                selection = dict(selection, decoder="hevc_pyav")
            self._send(
                "ready",
                **(
                    {
                        "mobile_session_v1": True,
                        "control": self._control_granted,
                        "text_input": self._control_granted,
                        "mobile_audio_v1": self._mobile_audio,
                        "mobile_picture_v1": self._mobile_picture,
                        "mobile_touch_v1": self._mobile_touch
                        and self._control_granted
                        and getattr(self.service, "mobile_touch_available", lambda: False)(),
                    }
                    if self._mobile
                    else {}
                ),
                srt_port=9000,
                control_port=7000,
                transport="webrtc",
                **({"capture_fallback": True} if fallback else {}),
                **self._capture_status(),
                picture=self._picture,
                live_settings=not self._mobile and hasattr(self.service, "update_live"),
                **(
                    {"selection": selection, "revision": self._revision, "rollback": self._rollback}
                    if self._codec_enabled
                    else {}
                ),
            )

    def frame_presented(self, _frame) -> None:
        if self.role == "viewer" and self.phase == "receiving":
            if self._live_committing:
                expected = (self._picture["width"], self._picture["height"])
                if (
                    getattr(_frame, "width", expected[0]),
                    getattr(_frame, "height", expected[1]),
                ) != expected:
                    return
                self._live_committing = False
            self.phase = "active"
            self._previous = None
            self._prior_selection = None
            if self._codec_enabled and not self._rollback:
                self._applied_options = dict(self._preferences)
            elif self._rollback:
                self._preferences = dict(self._applied_options)
            self._clear_failure()
            self._send("active")
            self._viewer = replace(self._viewer, **stream_fields(self._picture))
            if self.capture_choices and self.capture_policy != self._starting_capture:
                self.capture_policy = self._starting_capture
                self._viewer.capture_preferences = {
                    **self._viewer.capture_preferences,
                    str(self._peer["id"]): self.capture_policy,
                }
                self.picture_preferred.emit()
                self.capture_changed.emit()
            self.picture_applied.emit(dict(self._picture))
            self.changed.emit()
            self._apply_queued_picture()

    def configure(self, picture: dict) -> None:
        if self.role != "viewer" or self.phase in {"idle", "stopping"}:
            return
        capture = self._desired_capture
        if "capture_backend" in picture:
            capture = picture["capture_backend"]
            if capture not in self.capture_choices:
                self.error.emit("被控端不支持此采集方式")
                return
            if len(picture) == 1:
                if capture != self._desired_capture:
                    self.capture_error = ""
                    self._desired_capture = capture
                    self.capture_changed.emit()
                    self._apply_queued_picture()
                return
        self._clear_failure()
        try:
            if "codec" in picture:
                options = codec_options(picture)
            else:
                options = codec_options({**self._desired_options, **picture})
            picture = picture_settings(picture)
        except ValueError as exc:
            self._report(exc)
            self.error.emit(str(exc))
            self._clear_failure()
            return
        self._desired_capture = capture
        self._desired_picture, self._desired_options = picture, options
        user_settings.remember_device_preferences(self._viewer, self._peer["id"], picture, options)
        self.picture_preferred.emit()
        if self.phase in {"connecting", "negotiating"} and self._revision == 0:
            self._picture, self._preferences = picture, options
            # An older peer may already be preparing the original request.
            self._queued_picture = (picture, options)
            return
        if self.phase not in {"active", "selection"}:
            self._queued_picture = (picture, options)
            return
        self._queued_picture = None
        self._apply_picture(picture, options)

    def _apply_queued_picture(self):
        if self.phase in {"active", "selection"} and self._queued_picture is not None:
            (picture, options), self._queued_picture = self._queued_picture, None
            self._apply_picture(picture, options)
        if self.phase == "active" and self._desired_capture != self.capture_policy:
            self._apply_picture(self._picture, self._applied_options)

    def _apply_picture(self, picture, options):
        capture = self._desired_capture if self._desired_capture != self.capture_policy else None
        if (
            self.phase == "active"
            and picture == self._picture
            and options == self._applied_options
            and not capture
        ):
            return
        if self._live_enabled and self.phase == "active":
            try:
                choices = compatible_choices(
                    self._peer_caps, self.service.codec_capabilities, options
                )
                selection = min(
                    choices,
                    key=lambda candidate: sum(
                        candidate[axis] != self._selection[axis]
                        for axis in ("encoder", "decoder")
                        if options.get(axis, "auto") == "auto"
                    ),
                )
                if selection["codec"] == self._selection["codec"]:
                    viewer = replace(
                        self._viewer, decoder=selection["decoder"], **stream_fields(picture)
                    )
                    self._revision += 1
                    self._live = {
                        "picture": picture,
                        "selection": selection,
                        "options": options,
                        "capture_backend": capture,
                        "viewer": viewer,
                        "stage": "viewer",
                    }
                    self.phase = "updating"
                    self._started = time.monotonic()
                    self.service.update_live(self._revision, picture, selection, viewer)
                    self.changed.emit()
                    return
            except (ValueError, IndexError, RuntimeError) as exc:
                if capture:
                    self.capture_error = str(exc)
                    self._desired_capture = self.capture_policy
                    self.capture_changed.emit()
                self._live = None
                self.phase = "active"
                self.error.emit(str(exc))
                self.changed.emit()
                return
        if self._codec_enabled:
            self._previous = dict(self._picture) if self.phase == "active" else None
            self._prior_selection = dict(self._selection) if self._selection else None
            self._picture, self._preferences = picture, options
            self._initial_fallback = False
            self._rejected_implementations.clear()
            self._rollback = False
            self._host_attempted = False
            self._begin_choices()
        else:
            self._send("configure", picture=picture)
            self.phase = "updating"
            self._started = time.monotonic()
            self.changed.emit()

    def _apply_mobile_picture(self, message: dict) -> None:
        seq = message.get("seq")
        if type(seq) is not int or not self._picture_seq < seq <= 2**53 or self._live:
            return
        self._picture_seq = seq
        try:
            raw = message.get("picture")
            limits = dict(width=1280, height=720, fps=30, bitrate_kbps=4000)
            if not isinstance(raw, dict) or any(
                type(raw.get(k)) is not int or raw[k] > limit for k, limit in limits.items()
            ):
                raise ValueError("超出移动会话画面范围")
            picture = self.service.mobile_picture(picture_settings(raw))
        except ValueError as exc:
            self._send("mobile_applied", seq=seq, message=str(exc), picture=self._picture)
            return
        self._live = {"picture": picture, "selection": self._selection, "seq": seq}
        self.phase = "updating"
        self._started = time.monotonic()
        try:
            self.service.update_live(self._revision, picture, self._selection)
        except (RuntimeError, ValueError) as exc:
            self._live_updated(self._revision, str(exc))

    def _live_updated(self, revision, reason):
        if revision != self._revision or self._live is None or self.phase != "updating":
            return
        pending = self._live
        if self.role == "host":
            if not reason:
                self._picture, self._selection = pending["picture"], pending["selection"]
                if pending.get("capture_backend"):
                    self._starting_capture = pending["capture_backend"]
            self._live = None
            self.phase = "active"
            if self._mobile:
                self._send(
                    "mobile_applied",
                    seq=pending["seq"],
                    message="画质调整失败，已保留原设置" if reason else "",
                    picture=self._picture,
                )
                self.changed.emit()
                return
            if reason:
                self.picture_applied.emit(dict(self._picture))
            self._send(
                "live_applied", message=reason, picture=self._picture, **self._capture_status()
            )
        elif pending["stage"] == "rollback" or reason:
            if pending.get("capture_backend") == self._desired_capture:
                self._desired_capture = self.capture_policy
                self.capture_error = reason or pending["error"]
            self.error.emit(reason or pending["error"])
            self._live = None
            self.phase = "active"
            self.picture_applied.emit(dict(self._picture))
        else:
            pending["stage"] = "host"
            self._started = time.monotonic()
            capture = pending.get("capture_backend")
            self._send(
                "live_configure",
                picture=pending["picture"],
                selection=pending["selection"],
                **({"capture_backend": capture} if capture else {}),
            )
        self.changed.emit()
        self._apply_queued_picture()

    def _commit_live(self):
        pending, self._live = self._live, None
        if pending.get("capture_backend"):
            self.capture_error = ""
            self._starting_capture = pending["capture_backend"]
        self._picture, self._selection = pending["picture"], pending["selection"]
        self._preferences = pending["options"]
        self._viewer = replace(
            pending["viewer"],
            codec_preferences=self._viewer.codec_preferences,
            picture_preferences=self._viewer.picture_preferences,
        )
        self._live_committing = True
        self.phase = "receiving"
        self._started = time.monotonic()
        self.changed.emit()

    def _update_viewer_control(self, enabled: bool) -> None:
        self._control = self._viewer.control_enabled = enabled
        # 画质更新可能在模式确认前发出，提交时不得恢复已撤销的控制状态。
        if self._live is not None and "viewer" in self._live:
            self._live["viewer"].control_enabled = enabled

    def set_control(self, enabled: bool) -> None:
        if (
            self.role == "viewer"
            and self.phase == "active"
            and "controller" in detect().desktop_roles
        ):
            if enabled and not self._control:
                self.mode_applied.emit(False)
                return
            self._update_viewer_control(enabled)
            self._send("mode", control=enabled)

    def _stop_then(self, action) -> None:
        self._pending_action = action
        expect_stop = getattr(self.service, "expect_stop", None)
        if expect_stop is not None:
            expect_stop()
        self.service.stop()

    def _request_media_stop(self) -> None:
        # Mark the host before the viewer can close its media connection.
        expect_stop = getattr(self.service, "expect_stop", None)
        if expect_stop is not None:
            expect_stop(stop_media=False)
        self._send("stop_media")

    def _service_state(self, state: str, detail: str) -> None:
        self._update_error_context()
        if state == "error" and self.socket is not None:
            self._failed_media(detail)

    def _failed_media(self, detail: str) -> None:
        if self.phase in {"stopping", "idle"}:
            return
        detail = getattr(self.service, "failure_message", "") or detail
        failure_type = getattr(self.service, "failure_details", {}).get("type")
        if failure_type == "FFmpegUnavailableError":
            side = "被控端" if self.role == "host" else "主控端"
            self._fail(f"{side}无法运行 FFmpeg，请检查该设备上的 FFmpeg 安装和路径后重试")
            return
        if self.role == "host" and failure_type == "CaptureError":
            self._fail(detail)
            return
        self._report(detail)
        if self._codec_enabled and not self._rollback:
            if self.role == "host" and self.phase == "preparing":
                self.phase = "negotiating"
                self._stop_then(
                    lambda: self._send(
                        "candidate_failed",
                        message=detail,
                        backend="encoder",
                        revision=self._revision,
                    )
                )
                return
            if self.role == "viewer" and self.phase == "receiving":
                self.phase = "updating"
                self._stop_then(
                    lambda: self._send(
                        "media_failed", message=detail, fault_id=self.fault_id, source=self.identity
                    )
                )
                return
        if self.role == "host" and self._previous is not None:
            self._picture, self._previous = self._previous, None
            self.phase = "updating"
            self._started = time.monotonic()
            self._send(
                "rollback",
                message=f"画面设置失败，恢复此前参数：{detail}",
                fault_id=self.fault_id,
                source=self.identity,
            )
            self._request_media_stop()
        elif self.role == "viewer" and self.phase == "receiving":
            self.phase = "updating"
            self._stop_then(
                lambda: self._send(
                    "media_failed", message=detail, fault_id=self.fault_id, source=self.identity
                )
            )
        else:
            self._fail(detail)

    def _tick(self) -> None:
        if self._pending_action is not None and not self.service.running:
            action, self._pending_action = self._pending_action, None
            action()
        now = time.monotonic()
        if self.phase == "portal" and now - self._started >= 25:
            self._fail("Wayland 系统共享授权超时")
            return
        if self._portal is not None:
            try:
                if self._portal.poll() and self.phase == "portal":
                    self._share_ready(self._portal.control)
            except Exception as exc:
                self._fail(str(exc))
                return
        if self.phase == "probing":
            if now - self._started > 5:
                self._finish_probe()
            return
        if self.phase == "stopping":
            if self.socket is not None and now >= self._stop_deadline:
                self._complete_disconnect()
            if self.socket is None and not self.service.running:
                self.phase, self.role, self._session_id = "idle", "", ""
                self._picture = {}
                self._buffer.clear()
                self.changed.emit()
                self.finished.emit()
                if self._closing:
                    self._timer.stop()
            return
        if self.socket is not None:
            # Queued idle notifications may belong to the pipeline being replaced.
            if self.phase in {"active", "preparing", "receiving"} and not self.service.running:
                self._failed_media("画面传输已结束")
            elif now - self._last_rx > TIMEOUT_S:
                self._fail(
                    "TCP 连接超时，请检查对端监听、路由和防火墙"
                    if self.phase == "connecting"
                    and self.socket.state() != QAbstractSocket.SocketState.ConnectedState
                    else "对端连接超时"
                )
            elif self.phase not in {"active", "selection"} and now - self._started > (
                120
                if self.phase == "negotiating"
                and getattr(self.service, "codec_capabilities", None) is None
                else TIMEOUT_S
            ):
                if self._codec_enabled and self.phase in {"preparing", "receiving"}:
                    self._failed_media("桌面会话启动超时")
                else:
                    self._fail("桌面会话启动超时")
            elif (
                self.phase != "connecting"
                and int(now) != int(now - 0.1)
                and (self._ping_token is None or now - self._ping_token > 3)
            ):
                self._ping_token = now
                self._send("ping", token=now)

    def _finish_probe(self) -> None:
        self.phase, self.role, self._session_id, self._probe_peer = "idle", "", "", ""
        self._buffer.clear()
        self._release_socket()
        self.changed.emit()

    def _end_share(self):
        self._share_allowed = False
        if self._mobile and self._control_granted:
            self.service.set_host_control(False)
        self._control_granted = False
        portal, self._portal = self._portal, None
        if portal is not None:
            try:
                self.service.set_host_control(False)
            finally:
                portal.close()

    def disconnect(self) -> None:
        self._end_share()
        if self.phase == "probing":
            self._finish_probe()
            return
        self._live = None
        self._live_committing = False
        if self.phase == "stopping":
            return
        self._pending_action = None
        if hasattr(self.service, "cancel_codec_validation"):
            self.service.cancel_codec_validation()
        focus = getattr(self.service, "set_input_focus", None)
        if focus is not None:
            focus(False)
        if self.phase == "idle" and self.socket is None:
            self.service.stop()
            return
        self.phase = "stopping"
        self._stop_deadline = time.monotonic() + 1.0
        expect_stop = getattr(self.service, "expect_stop", None)
        if expect_stop is not None:
            # Let the host see bye before closing the viewer's WebRTC channel.
            # Capture on a disconnecting host must still stop immediately.
            expect_stop(stop_media=self.role != "viewer")
        if self._tls is not None and (not self._tls.established or not self._tls.mode):
            self._complete_disconnect()
            return
        self._send("bye")
        if self.socket is None or not self._session_id:
            self._complete_disconnect()
        self.changed.emit()

    def _complete_disconnect(self) -> None:
        self._end_share()
        expect_stop = getattr(self.service, "expect_stop", None)
        if expect_stop is not None:
            expect_stop()
        self._release_socket()
        if self.phase != "idle":
            self.phase = "stopping"
        self.service.stop()
        self.changed.emit()

    def _release_socket(self) -> None:
        self._mobile = self._mobile_answered = False
        self._mobile_audio = self._mobile_touch = self._mobile_picture = False
        self._picture_seq = 0
        check, self._owner_check = self._owner_check, None
        if check is not None:
            check.kill()
        self._tls = None
        sock, self.socket = self.socket, None
        if sock is not None:
            sock.disconnectFromHost()
            if sock.state() == QTcpSocket.SocketState.UnconnectedState:
                sock.deleteLater()
            else:
                sock.disconnected.connect(sock.deleteLater)

    def _disconnected(self, sock: QTcpSocket) -> None:
        if sock is self.socket:
            if self.phase == "probing":
                self._finish_probe()
                return
            if self.phase == "stopping":
                self._complete_disconnect()
                return
            if self._remote_close_pending:
                self._flush_remote_close(sock)
                return
            self._report("对端会话连接意外断开")
            self.disconnect()

    def _flush_remote_close(self, sock: QTcpSocket) -> None:
        if sock is not self.socket or not self._remote_close_pending:
            return
        if sock.bytesAvailable():
            self._read()
            if sock is not self.socket or self.phase == "stopping":
                return
        if not self._remote_close_timer.isActive():
            self._remote_close_timer.start()

    def _finish_remote_close(self) -> None:
        sock = self.socket
        if sock is None or not self._remote_close_pending or self.phase == "stopping":
            return
        if sock.bytesAvailable():
            self._read()
            if sock is not self.socket or self.phase == "stopping":
                return
        self._remote_close_pending = False
        self._fail("对端已关闭会话连接", notify=False)

    def _socket_error(self, sock: QTcpSocket, error=None) -> None:
        if sock is self.socket:
            if self.phase == "stopping":
                self._complete_disconnect()
                return
            self._connection_context["socket_error"] = (
                error if error is not None else sock.error()
            ).name
            if error == QAbstractSocket.SocketError.RemoteHostClosedError:
                # Qt can report RemoteHostClosedError before delivering readyRead.
                # Defer teardown until disconnected, when all final bytes are readable.
                self._remote_close_pending = True
                self._flush_remote_close(sock)
                return
            self._fail(f"连接失败：{sock.errorString()}", notify=False)

    def _fail(self, detail: str, *, notify: bool = True) -> None:
        self._report(detail)
        if notify:
            self._send("error", message=detail, fault_id=self.fault_id, source=self.identity)
        self.error.emit(detail)
        self.disconnect()

    def _update_error_context(self) -> None:
        self.service.error_context = {
            "role": self.role,
            "phase": self.phase,
            "identity": self.identity,
            **self._connection_context,
            "picture": dict(self._picture),
            "codec_selection": self._selection,
            "codec_preference": self._preferences,
            "revision": self._revision,
        }

    def _clear_failure(self) -> None:
        self.fault_id = ""
        self._fault_source = "local"

    def _remote_failure(self, message: dict) -> None:
        fault_id = message.get("fault_id")
        if isinstance(fault_id, str) and 0 < len(fault_id) <= 64:
            self.fault_id = fault_id
        self._fault_source = "remote:host" if self.role == "viewer" else "remote:viewer"
        diagnostic = message.get("diagnostic")
        if isinstance(diagnostic, dict):
            self._update_error_context()
            self.fault_id = save_error(
                str(message.get("message", "远端会话错误")),
                fault_id=self.fault_id,
                source=self._fault_source,
                context=self.service.error_context,
                remote=diagnostic,
            )

    def _report(self, error: BaseException | str) -> None:
        self._update_error_context()
        fault_id = self.fault_id or getattr(self.service, "failure_id", "")
        self.fault_id = save_error(
            error, fault_id=fault_id, source=self._fault_source, context=self.service.error_context
        )
