"""Real TCP session negotiation with deterministic media lifecycle doubles."""

from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket, QNetworkProxy, QNetworkProxyFactory, QTcpSocket
from PySide6.QtWidgets import QApplication

from backend.platform import Platform, PlatformInfo
from frontend.desktop.access import OwnerCheck, same_owner
from frontend.desktop.connection import PROTOCOL, DesktopConnection, picture_settings
from frontend.desktop.service import HostSettings, ViewerSettings
from frontend.desktop.settings import UiSettings, _merge
from scripts.benchmark_remote import isolated_identities
import asyncio
import secrets
from collections import OrderedDict, deque
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, ClassVar, Generic, Literal, NotRequired, Protocol, Self, TypedDict, TypeGuard, TypeVar, Unpack
from unittest.mock import AsyncMock, PropertyMock, patch
from aiortc import RTCDtlsTransport, RTCPeerConnection
from PySide6.QtCore import QByteArray, QObject, QTimer, Signal
from backend.bootstrap import FFmpegUnavailableError, prepare_environment
from backend.config.schema import AppConfig, CaptureConfig, VideoEncodeConfig
from backend.media.lifecycle import codec_diagnostics
from backend.media.stream import StreamInfo
from backend.media.video.codec.inprocess import InprocessEncoder
from backend.media.video.codec.probe import CodecCapabilities, CodecCapability, ProbeResult
from backend.qos.congestion_control import VideoAdaptation
from backend.qos.stats import VideoMetrics
from backend.transport.webrtc.ice import describe_runtime_ice
from backend.transport.webrtc.media_track import CaptureUpdate, EncodeAhead, VideoJitterBuffer
from backend.transport.webrtc.peer_connection import RtcSession
from frontend.desktop import error_report
from frontend.desktop import settings as desktop_settings
from frontend.desktop.access import AccessStore
from frontend.desktop.connection import DesktopConnection, saved_picture
from frontend.desktop.paths import error_dir
from frontend.desktop.service import HostSettings, SessionService, SessionStats, ViewerSettings
from frontend.desktop.wire import SESSION_PROTOCOL, encode_session
from scripts.benchmark_remote import run as benchmark_remote

APP = QApplication.instance() or QApplication([])


def setUpModule():
    global _test_data, _test_environment
    _test_data = tempfile.TemporaryDirectory()
    _test_environment = patch.dict(os.environ, ELINK_DATA_DIR=_test_data.name)
    _test_environment.start()


def tearDownModule():
    _test_environment.stop()
    _test_data.cleanup()


def wait_until(predicate, timeout=3, detail=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        APP.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(f"Timed out waiting for session state: {detail() if detail else ''}")


class Media(QObject):
    host_prepared = Signal()
    frame_ready = Signal(object)
    state_changed = Signal(str, str)

    def __init__(self):
        super().__init__()
        self.running = False
        self.starts = []
        self.mode = ""
        self.inject = False
        self.fail_next = False
        self.expected_stop = False

    def expect_stop(self, *, stop_media=True):
        self.expected_stop = True

    def start_host(self, settings, *, preferred_capture=False):
        self.expected_stop = False
        self.running, self.mode = True, "host"
        self.inject = settings.allow_inject
        self.starts.append(settings)
        if self.fail_next:
            self.fail_next = False
            QTimer.singleShot(0, lambda: self.state_changed.emit("error", "encoder unavailable"))
        else:
            QTimer.singleShot(0, self.host_prepared.emit)

    def start_viewer(self, settings):
        self.expected_stop = False
        self.running, self.mode = True, "viewer"
        self.starts.append(settings)
        QTimer.singleShot(0, lambda: self.frame_ready.emit(object()))

    def stop(self):
        if self.running:
            self.running, self.mode = False, ""
            QTimer.singleShot(0, lambda: self.state_changed.emit("idle", "stopped"))

    def set_host_control(self, enabled):
        self.inject = enabled

    def host_start(self, index: int) -> HostSettings:
        start = self.starts[index]
        assert isinstance(start, HostSettings)
        return start

    def viewer_start(self, index: int) -> ViewerSettings:
        start = self.starts[index]
        assert isinstance(start, ViewerSettings)
        return start

    def source_failure(self) -> None:
        source = _FailingSource()
        try:
            source.read()
        except OSError as exc:
            codec_diagnostics(source, exc)
            self.failure_id = error_report.save_error(exc)
            self.failure_message = str(exc)
            self.failure_details = error_report.error_details(exc)
        self.state_changed.emit("error", self.failure_message)


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        # These two in-process doubles model a full Windows host/controller pair.
        if sys.platform != "win32":
            self.enterContext(
                patch(
                    "frontend.desktop.connection.detect",
                    return_value=PlatformInfo(Platform.WINDOWS, "x86_64"),
                )
            )
        self.host_media, self.viewer_media = Media(), Media()
        self.host = DesktopConnection(self.host_media, "host", HostSettings())
        self.viewer = DesktopConnection(self.viewer_media, "aaaaaaaa", HostSettings())
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host.credentials, self.viewer.credentials = isolated_identities(
            self.root, self.host.identity, "control"
        )
        self.assertTrue(self.host.start(0))
        self.assertTrue(self.viewer.start(0))
        self.peer = {
            "id": "host",
            "ip": "127.0.0.1",
            "session_port": self.host.server.serverPort(),
            "desktop_tls": True,
        }
        self.applied, self.errors, self.modes = [], [], []
        self.viewer.picture_applied.connect(self.applied.append)
        self.viewer.error.connect(self.errors.append)
        self.viewer.mode_applied.connect(self.modes.append)

    def tearDown(self):
        self.viewer.close()
        self.host.close()
        APP.processEvents()
        self.viewer.deleteLater()
        self.host.deleteLater()
        APP.processEvents()

    def connect(self, control=True):
        self.viewer.connect_peer(self.peer, ViewerSettings(), control)
        wait_until(lambda: self.viewer.phase == self.host.phase == "active")

    def probe_socket(self):
        client = QTcpSocket()
        client.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        client.connectToHost("127.0.0.1", self.peer["session_port"])
        self.assertTrue(client.waitForConnected(1000))
        self.addCleanup(client.abort)
        client.write(self.host._encode("probe", id="bbbbbbbb", target="host", session="cccccccc"))
        wait_until(client.canReadLine)
        return client, json.loads(bytes(client.readLine()))

    def hangup(self):
        self.viewer.disconnect()
        wait_until(lambda: self.host.phase == self.viewer.phase == "idle")

    def test_first_session_and_reconnect_need_no_interaction_or_writes(self):
        phases = []
        self.host.changed.connect(lambda: phases.append(self.host.phase))
        old = [c.credentials.directory / "permissions" for c in (self.host, self.viewer)]
        self.assertFalse(any(path.parent.exists() for path in old))
        with patch("backend.network_access.grant") as grant:
            self.connect()
            self.assertTrue(self.host_media.inject)
            self.host._send("remembered")
            self.host._send("mode", control=True)
            wait_until(lambda: bool(self.modes))
            self.hangup()
            self.assertFalse(any(path.exists() for path in old))
            old[0].parent.mkdir(parents=True)
            old[0].write_bytes(b"corrupt legacy permissions")
            self.peer["ip"] = "localhost"
            self.connect(False)
            self.assertFalse(self.host_media.inject)
            self.hangup()
            grant.assert_not_called()
        self.assertNotIn("authorizing", phases)
        self.assertFalse(self.errors)
        self.assertEqual(old[0].read_bytes(), b"corrupt legacy permissions")
        self.assertFalse(old[1].exists())

    def test_untrusted_issuer_or_missing_identity_never_starts_media(self):
        _, other = isolated_identities(self.root / "other", self.host.identity, "control")
        for invalid in (other.managed, self.root / "missing"):
            with self.subTest(path=invalid), patch.object(OwnerCheck, "verify") as query:
                self.viewer.credentials.managed = invalid
                self.errors.clear()
                self.viewer.connect_peer(self.peer, ViewerSettings(), True)
                wait_until(lambda: self.errors and self.host.phase == self.viewer.phase == "idle")
                self.assertFalse(self.host_media.starts or self.viewer_media.starts)
                query.assert_not_called()

    def test_invalid_permission_is_not_a_grant(self):
        self.host.credentials, self.viewer.credentials = isolated_identities(
            self.root, self.host.identity, "unknown"
        )
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        wait_until(lambda: self.errors and self.viewer.phase == self.host.phase == "idle")
        self.assertFalse(self.host_media.starts or self.viewer_media.starts)

    def test_unmanaged_loopback_does_not_grant_desktop_access(self):
        for endpoint in (self.viewer, self.host):
            endpoint.credentials.managed = None
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        wait_until(lambda: self.errors and self.viewer.phase == self.host.phase == "idle")
        self.assertFalse(self.host_media.starts or self.viewer_media.starts)
        self.assertFalse(list(self.root.rglob("permissions")))
        for endpoint in (self.viewer, self.host):
            identity = endpoint.credentials.directory / "identity"
            self.assertTrue(identity.is_file())
            if sys.platform == "linux":
                self.assertEqual(identity.stat().st_mode & 0o777, 0o600)

    def test_pending_identity_cannot_start_media_or_authorize_a_new_socket(self):
        self.viewer.credentials.managed = self.host.credentials.managed = None
        with patch.object(OwnerCheck, "verify", autospec=True):
            self.viewer.connect_peer(self.peer, ViewerSettings(), True)
            wait_until(lambda: self.host._owner_check and self.viewer._owner_check)
            check, sock = self.host._owner_check, self.host.socket
            self.assertFalse(self.host_media.starts or self.viewer_media.starts)
            self.viewer.disconnect()
            wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
            self.viewer.connect_peer(self.peer, ViewerSettings(), True)
            wait_until(lambda: self.host._owner_check and self.viewer._owner_check)
            self.host._owner_checked(sock, check, True, b"")
            self.assertFalse(
                self.host._tls.mode or self.host_media.starts or self.viewer_media.starts
            )
            self.host._owner_check.checked.emit(False)
            wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
            self.assertFalse(self.host_media.starts or self.viewer_media.starts)

    def test_owner_callbacks_gate_buffered_request_and_preserve_view_mode(self):
        # Exercise callback ordering only, not a real network ownership decision.
        self.viewer.credentials.managed = self.host.credentials.managed = None
        with patch.object(OwnerCheck, "verify", autospec=True):
            for control in (True, False):
                with self.subTest(control=control):
                    self.viewer.connect_peer(self.peer, ViewerSettings(), control)
                    wait_until(lambda: self.host._owner_check and self.viewer._owner_check)
                    self.viewer._owner_check.checked.emit(True)
                    wait_until(lambda: self.host.socket.bytesAvailable() > 0)
                    self.assertFalse(self.host_media.running or self.viewer_media.running)
                    self.assertFalse(self.host._share_allowed)
                    self.host._owner_check.checked.emit(True)
                    wait_until(lambda: self.viewer.phase == self.host.phase == "active")
                    self.assertEqual(self.host_media.inject, control)
                    self.hangup()
        self.assertFalse(self.errors)
        self.assertFalse(list(self.root.rglob("permissions")))

    def test_live_identity_requires_distinct_direct_nodes_of_one_owner(self):
        def node(address):
            return dict(
                ID=address,
                UserID=7,
                TailscaleIPs=[address],
                AllowedIPs=[address + "/32"],
                Online=True,
                InNetworkMap=True,
            )

        local, remote = "100.64.1.1", "100.64.1.2"
        status = dict(
            BackendState="Running",
            TUN=True,
            Self=node(local),
            User={"7": {"ID": 7}},
            Peer={"n": node(remote)},
        )
        self.assertTrue(same_owner(status, local, remote))
        for changed in (
            dict(UserID=8),
            dict(Tags=["tag:server"]),
            dict(ShareeNode=True),
            dict(Expired=True),
            dict(KeyExpiry="2020-01-01T00:00:00Z"),
            dict(Online=False),
            dict(InNetworkMap=False),
            dict(AllowedIPs=["100.64.1.0/24"]),
        ):
            with self.subTest(changed=changed):
                self.assertFalse(
                    same_owner(
                        dict(status, Peer={"n": dict(node(remote), **changed)}), local, remote
                    )
                )
        for invalid in (
            dict(BackendState="Stopped"),
            dict(TUN=False),
            dict(Peer={}),
            dict(Self=node(remote)),
        ):
            self.assertFalse(same_owner(dict(status, **invalid), local, remote))
        self.assertFalse(same_owner(status, remote, local))
        self.assertFalse(same_owner(status, local, local))
        for broken in ({}, None, dict(status, User={}), dict(status, Peer={"n": None})):
            self.assertFalse(same_owner(broken, local, remote))

    def test_view_only_and_disabled_input_cannot_be_upgraded(self):
        for limit in ("certificate", "input"):
            with self.subTest(limit=limit):
                mode = "view" if limit == "certificate" else "control"
                self.host.credentials, self.viewer.credentials = isolated_identities(
                    self.root, self.host.identity, mode
                )
                self.host.host.allow_inject = limit != "input"
                self.connect(True)
                self.assertFalse(self.host_media.inject or self.viewer._control)
                self.assertFalse(self.viewer_media.starts[-1].control_enabled)
                self.viewer._send("mode", control=True)
                count = len(self.modes)
                wait_until(lambda: len(self.modes) > count)
                self.assertFalse(self.modes[-1] or self.host_media.inject)
                self.hangup()

    def test_legacy_discovery_never_falls_back_to_cleartext(self):
        with patch.object(QTcpSocket, "connectToHost") as connect:
            for advertised in (False, None, "true"):
                self.viewer.connect_peer(
                    dict(self.peer, desktop_tls=advertised), ViewerSettings(), True
                )
                self.assertIn("加密连接", self.errors[-1])
                self.assertFalse(self.viewer.busy)
            connect.assert_not_called()

    def test_plaintext_request_is_rejected_even_for_a_known_device_id(self):
        sock = QTcpSocket()
        self.addCleanup(sock.abort)
        sock.connectToHost("127.0.0.1", self.peer["session_port"])
        self.assertTrue(sock.waitForConnected(1000))
        sock.write(
            self.host._encode(
                "request",
                id=self.viewer.identity,
                target=self.host.identity,
                session="cccccccc",
                control=True,
                transport="webrtc",
                picture=dict(width=1280, height=720, fps=30, bitrate_kbps=4000),
            )
        )
        wait_until(sock.canReadLine)
        reply = json.loads(bytes(sock.readLine()))
        self.assertEqual(reply["kind"], "error")
        self.assertIn("加密连接", reply["message"])
        self.assertFalse(self.host_media.starts)

    def test_probe_is_signaling_only_and_releases_immediately(self):
        client, ack = self.probe_socket()
        self.assertEqual(ack["kind"], "probe_ack")
        self.assertEqual((ack["target"], ack["session"]), ("bbbbbbbb", "cccccccc"))
        self.assertIn("host", ack["roles"])
        client.write(self.host._encode("bye", id="bbbbbbbb", target="host", session="cccccccc"))
        wait_until(client.canReadLine)
        self.assertEqual(json.loads(bytes(client.readLine()))["kind"], "bye_ack")
        self.assertFalse(self.host.busy)
        self.assertFalse(self.host_media.starts or self.host_media.expected_stop)
        self.connect(False)
        self.assertFalse(self.host_media.inject)
        _, rejection = self.probe_socket()
        self.assertEqual(rejection["kind"], "error")
        self.assertEqual(self.host.phase, "active")
        self.assertEqual(len(self.host_media.starts), 1)

    def test_cancel_and_timeout_never_start_media(self):
        client, _ = self.probe_socket()
        client.abort()
        wait_until(lambda: not self.host.busy)
        client, _ = self.probe_socket()
        self.host._started -= 6
        self.host._tick()
        self.assertFalse(self.host.busy or self.host_media.starts)

    def test_capture_failure_is_terminal_and_preserves_original_detail(self):
        detail = "DXGI DuplicateOutput 0x887A0004"

        def fail_capture(settings):
            self.host_media.running = True
            self.host_media.failure_message = detail
            self.host_media.failure_details = {"type": "CaptureError", "detail": detail}
            self.host._codec_enabled = True
            self.host_media.state_changed.emit("error", "track ended")

        with patch.object(self.host_media, "start_host", side_effect=fail_capture) as start:
            self.viewer.connect_peer(self.peer, ViewerSettings(), True)
            wait_until(lambda: self.errors and self.host.phase == self.viewer.phase == "idle")
            start.assert_called_once()
            self.assertEqual(self.errors, [detail])
            self.assertFalse(self.host_media.running)

    def test_session_bypasses_application_proxy_before_listen_and_connect(self):
        if QNetworkProxyFactory.usesSystemConfiguration():
            self.addCleanup(QNetworkProxyFactory.setUseSystemConfiguration, True)
        else:
            self.addCleanup(QNetworkProxy.setApplicationProxy, QNetworkProxy.applicationProxy())
        types = QNetworkProxy.ProxyType
        connect = QTcpSocket.connectToHost

        def check_connect(sock, *args):
            self.assertEqual(sock.proxy().type(), types.NoProxy)
            return connect(sock, *args)

        with socket.socket() as proxy, patch.object(QTcpSocket, "connectToHost", check_connect):
            proxy.bind(("127.0.0.1", 0))
            proxy.listen()
            proxy.setblocking(False)
            for kind in (types.HttpProxy, types.Socks5Proxy, types.NoProxy):
                with self.subTest(proxy=kind):
                    QNetworkProxy.setApplicationProxy(QNetworkProxy(kind, *proxy.getsockname()))
                    self.host.server.close()
                    self.assertEqual(self.host.server.proxy().type(), types.NoProxy)
                    self.assertTrue(self.host.start(0))
                    self.peer["session_port"] = self.host.server.serverPort()
                    self.connect()
                    self.assertEqual(self.host_media.error_context["proxy_type"], "NoProxy")
                    self.assertEqual(
                        self.viewer_media.error_context["peer_port"], self.peer["session_port"]
                    )
                    self.viewer.disconnect()
                    wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
                    self.assertEqual(QNetworkProxy.applicationProxy().type(), kind)
                    with self.assertRaises(BlockingIOError):
                        proxy.accept()

    def test_endpoint_survives_close_and_is_reset_before_next_connection(self):
        self.connect()
        local_port = self.viewer.socket.localPort()
        self.assertEqual(self.host_media.error_context["peer_port"], local_port)
        with patch("frontend.desktop.connection.save_error", return_value="test") as report:
            self.host.socket.abort()
            wait_until(lambda: bool(self.errors))
            context = next(
                call.kwargs["context"]
                for call in report.call_args_list
                if call.kwargs["context"]["role"] == "viewer"
            )
        self.assertEqual(context["phase"], "active")
        self.assertEqual(context["socket_error"], "RemoteHostClosedError")
        self.assertEqual(context["peer"], self.peer["ip"])
        self.assertEqual(context["peer_port"], self.peer["session_port"])
        self.assertEqual(context["local_ip"], "127.0.0.1")
        self.assertEqual(context["local_port"], local_port)
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        other = {**self.peer, "ip": "192.0.2.10", "session_port": 49321}
        with (
            patch.object(QTcpSocket, "connectToHost"),
            patch("frontend.desktop.connection.save_error", return_value="test") as report,
        ):
            self.viewer.connect_peer(other, ViewerSettings(), True)
            self.viewer.socket.errorOccurred.emit(
                QAbstractSocket.SocketError.ConnectionRefusedError
            )
            context = report.call_args.kwargs["context"]
        self.assertEqual(context["phase"], "connecting")
        self.assertEqual(context["peer"], other["ip"])
        self.assertEqual(context["target_port"], other["session_port"])
        self.assertEqual(context["socket_error"], "ConnectionRefusedError")
        self.assertNotIn("local_port", context)

    def test_idle_listener_does_not_start_media_and_connection_starts_both_sides(self):
        self.assertFalse(self.host_media.starts)
        self.connect()
        self.assertTrue(self.host_media.inject)
        self.assertEqual(self.host_media.starts[0].transport, "webrtc")
        self.assertEqual(self.viewer_media.starts[0].transport, "webrtc")
        self.assertEqual(len(self.applied), 1)

    def test_watch_downgrade_reaches_active_and_pending_picture(self):
        self.connect(True)
        self.assertTrue(self.viewer._viewer.control_enabled)
        self.viewer.set_control(False)
        self.assertFalse(self.viewer._viewer.control_enabled)
        pending = ViewerSettings(control_enabled=True)
        self.viewer._live = {"viewer": pending}
        wait_until(lambda: self.modes == [False])
        self.assertFalse(self.viewer._viewer.control_enabled)
        self.assertFalse(pending.control_enabled)
        self.assertFalse(self.host_media.inject)

    def test_watch_cannot_upgrade_on_either_peer(self):
        self.connect(False)
        self.assertFalse(self.host_media.inject)
        self.viewer.set_control(True)
        self.assertEqual(self.modes, [False])
        self.viewer._send("mode", control=True)
        wait_until(lambda: self.modes == [False, False])
        self.host._send("mode", control=True)
        wait_until(lambda: len(self.modes) == 3)
        self.assertFalse(self.viewer._control or self.modes[-1])
        self.assertFalse(self.host_media.inject)
        self.assertEqual(len(self.host_media.starts), 1)

    def test_revoked_permission_is_checked_again_on_reconnect(self):
        self.connect()
        self.hangup()
        replacement, _ = isolated_identities(self.root / "rotated", self.host.identity, "control")
        self.host.credentials = replacement
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        wait_until(lambda: self.errors and self.host.phase == self.viewer.phase == "idle")
        self.assertFalse(self.host_media.running)
        self.assertEqual(len(self.host_media.starts), 1)
        self.host.credentials, self.viewer.credentials = isolated_identities(
            self.root, self.host.identity, "view"
        )
        self.connect()
        self.assertFalse(self.host_media.inject)

    def test_unsupported_handshake_closes_without_request_or_media(self):
        sock = QTcpSocket()
        self.addCleanup(sock.abort)
        sock.connectToHost("127.0.0.1", self.peer["session_port"])
        self.assertTrue(sock.waitForConnected(1000))
        sock.write(
            self.host._encode("secure", id="aaaaaaaa", target="host", session="bbbbbbbb", pair=True)
        )
        wait_until(sock.canReadLine)
        self.assertEqual(json.loads(bytes(sock.readLine()))["kind"], "error")
        wait_until(lambda: not self.host.busy)
        self.assertFalse(self.host_media.starts)

    def test_picture_restart_preserves_session_and_commits_after_frames(self):
        from frontend.desktop.paths import error_dir

        reports = set(error_dir().glob("*.txt"))
        self.connect()
        old_socket = self.viewer.socket
        picture = {"width": 1280, "height": 720, "fps": 60, "bitrate_kbps": 6500}
        self.viewer.configure(picture)
        wait_until(lambda: len(self.applied) == 2)
        self.assertEqual(self.applied[-1], picture)
        self.assertIs(self.viewer.socket, old_socket)
        self.assertEqual(len(self.host_media.starts), 2)
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        new_reports = set(error_dir().glob("*.txt")) - reports
        self.assertFalse(
            new_reports, "\n".join(path.read_text(encoding="utf-8") for path in new_reports)
        )

    def test_host_is_marked_before_viewer_closes_and_restart_waits_for_host_worker(self):
        self.connect()
        original_stop = self.viewer_media.stop
        checked = []

        def stop_viewer():
            checked.append(self.host_media.expected_stop)
            original_stop()

        with patch.object(self.viewer_media, "stop", side_effect=stop_viewer):
            self.viewer.configure({"width": 1280, "height": 720, "fps": 120, "bitrate_kbps": 4000})
            wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        self.assertTrue(checked)
        self.assertTrue(all(checked))
        self.assertFalse(self.errors)

    def test_invalid_picture_does_not_stop_current_session(self):
        self.connect()
        self.viewer.configure({"width": 0})
        self.assertTrue(self.errors)
        self.assertEqual(self.viewer.phase, "active")
        self.assertEqual(len(self.host_media.starts), 1)

    def test_remote_protocol_error_is_kept_when_peer_closes_immediately(self):
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        sock = self.viewer.socket
        message = self.viewer._encode("error", message="远端编码器初始化失败")
        with (
            patch.object(sock, "bytesAvailable", return_value=len(message)),
            patch.object(
                self.viewer, "_read", side_effect=lambda: self.viewer._message(json.loads(message))
            ),
        ):
            self.viewer._socket_error(sock, QAbstractSocket.SocketError.RemoteHostClosedError)
            self.viewer._flush_remote_close(sock)
            self.viewer._finish_remote_close()
        self.assertIn("远端编码器初始化失败", self.errors)
        self.assertNotIn("对端已关闭会话连接", self.errors)

    def test_remote_host_closed_without_final_frame_keeps_generic_message(self):
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        sock = self.viewer.socket
        self.viewer._socket_error(sock, QAbstractSocket.SocketError.RemoteHostClosedError)
        self.viewer._flush_remote_close(sock)
        self.viewer._finish_remote_close()
        self.assertIn("对端已关闭会话连接", self.errors)

    def test_busy_host_rejection_reaches_viewer(self):
        self.host.phase = "active"
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        wait_until(lambda: bool(self.errors))
        self.assertIn("设备正在使用中", self.errors)
        self.assertNotIn("对端已关闭会话连接", self.errors)

    def test_picture_applies_50_mbps_to_both_sides(self):
        self.connect()
        picture = {"width": 1920, "height": 1080, "fps": 90, "bitrate_kbps": 50000}
        self.viewer.configure(picture)
        wait_until(lambda: len(self.applied) == 2)
        self.assertEqual(self.applied[-1], picture)
        self.assertEqual(self.host_media.starts[-1].bitrate_kbps, 50000)
        self.assertEqual(self.viewer_media.starts[-1].stream_bitrate_kbps, 50000)
        self.assertFalse(self.errors)

    def test_delayed_idle_from_previous_pipeline_does_not_stop_current_media(self):
        self.connect()
        self.viewer._service_state("idle", "previous pipeline stopped")
        self.viewer._tick()
        self.assertEqual(self.viewer.phase, "active")
        self.assertFalse(self.errors)
        self.viewer_media.running = False
        self.viewer._tick()
        self.assertEqual(self.viewer.phase, "stopping")

    def test_failed_update_rolls_back_previous_picture(self):
        self.connect()
        original = self.applied[-1]
        self.host_media.fail_next = True
        self.viewer.configure({"width": 1280, "height": 720, "fps": 60, "bitrate_kbps": 6500})
        wait_until(lambda: len(self.applied) == 2)
        self.assertEqual(self.applied[-1], original)
        self.assertTrue(self.errors)
        self.assertEqual(self.host_media.starts[-1].width, original["width"])

    def test_viewer_waits_for_bye_ack_but_host_stops_capture_immediately(self):
        self.connect(False)
        with patch.object(
            self.viewer_media, "expect_stop", wraps=self.viewer_media.expect_stop
        ) as stop:
            self.viewer.disconnect()
            stop.assert_called_once_with(stop_media=False)
            wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
            stop.assert_called_with()
            self.assertFalse(self.viewer_media.running)
        self.connect(False)
        with patch.object(
            self.host_media, "expect_stop", wraps=self.host_media.expect_stop
        ) as stop:
            self.host.disconnect()
            stop.assert_called_once_with(stop_media=True)
            wait_until(lambda: self.viewer.phase == self.host.phase == "idle")

    def test_disconnect_releases_media_and_listener_accepts_next_connection(self):
        self.connect()
        self.viewer.disconnect()
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        self.assertFalse(self.host_media.running)
        self.assertFalse(self.viewer_media.running)
        self.assertTrue(self.host.server.isListening())
        self.connect(False)

    def test_remote_failure_links_local_diagnostic_without_sending_stderr(self):
        from frontend.desktop import error_report
        from frontend.desktop.paths import error_dir

        self.connect()
        try:
            raise OSError(22, "host source failure")
        except OSError as exc:
            exc.process_diagnostics = {"exit_code": 22, "stderr": "host stderr"}
            self.host_media.failure_id = error_report.save_error(exc)
            self.host_media.failure_message = str(exc)
            self.host_media.failure_details = error_report.error_details(exc)
        with patch.object(
            self.viewer, "_remote_failure", wraps=self.viewer._remote_failure
        ) as receive:
            self.host_media.state_changed.emit("error", self.host_media.failure_message)
            wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        message = receive.call_args.args[0]
        self.assertEqual(message["diagnostic"], {"type": "OSError", "code": "unknown"})
        self.assertNotIn("host stderr", json.dumps(message))
        self.assertEqual(self.viewer.fault_id, self.host_media.failure_id)
        reports = "\n".join(path.read_text(encoding="utf-8") for path in error_dir().glob("*.txt"))
        self.assertIn('"remote"', reports)
        self.assertIn("host source failure", reports)
        self.assertIn("host stderr", reports)

    def test_either_side_and_simultaneous_close_are_normal_and_reconnectable(self):
        from frontend.desktop.paths import error_dir

        reports = set(error_dir().glob("*.txt"))
        host_errors = []
        self.host.error.connect(host_errors.append)
        for initiator in ("host", "viewer", "both"):
            self.connect()
            session_id = self.viewer._session_id
            self.assertTrue(session_id)
            self.assertEqual(session_id, self.host._session_id)
            if initiator in ("viewer", "both"):
                self.viewer.disconnect()
            if initiator in ("host", "both"):
                self.host.disconnect()
            # Late media errors during an acknowledged shutdown are expected.
            for connection in (self.viewer, self.host):
                if connection.phase == "stopping":
                    connection._service_state("error", "closed")
            wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
            self.assertFalse(self.viewer_media.running or self.host_media.running)
        self.assertFalse(self.errors or host_errors)
        self.assertEqual(set(error_dir().glob("*.txt")), reports)

    def test_cancel_while_connecting_or_updating_does_not_restart_media(self):
        from frontend.desktop.paths import error_dir

        reports = set(error_dir().glob("*.txt"))
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        self.connect()
        self.viewer.configure({"width": 1280, "height": 720, "fps": 120, "bitrate_kbps": 6500})
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        starts = len(self.host_media.starts)
        for _ in range(5):
            APP.processEvents()
        self.assertEqual(len(self.host_media.starts), starts)
        self.assertEqual(set(error_dir().glob("*.txt")), reports)
        self.assertFalse(self.errors)

    def test_unexpected_socket_loss_is_reported_and_old_session_messages_are_ignored(self):
        self.connect()
        self.viewer._message({"kind": "bye", "session": "old-session"})
        self.assertEqual(self.viewer.phase, "active")
        self.viewer.socket.abort()
        wait_until(lambda: self.host.phase == self.viewer.phase == "idle")
        self.assertTrue(self.viewer.fault_id or self.host.fault_id)

    def test_wrong_target_is_rejected_without_starting_media(self):
        self.viewer.connect_peer({**self.peer, "id": "wrong"}, ViewerSettings(), True)
        wait_until(lambda: bool(self.errors))
        self.assertFalse(self.host_media.starts)

    def test_busy_host_rejects_second_connection(self):
        self.connect()
        other = DesktopConnection(Media(), "other", HostSettings())
        errors = []
        other.error.connect(errors.append)
        try:
            other.connect_peer(self.peer, ViewerSettings(), True)
            wait_until(lambda: bool(errors))
            self.assertEqual(len(self.host_media.starts), 1)
        finally:
            other.close()
            other.deleteLater()

    def test_fragmented_request_and_invalid_message_cleanup(self):
        with patch.object(self.viewer, "_send_request") as send:
            self.viewer.connect_peer(self.peer, ViewerSettings(), False)
            wait_until(lambda: send.called)
        sock, tls = self.viewer.socket, self.viewer._tls
        payload = self.viewer._encode(
            "request",
            id=self.viewer.identity,
            session=self.viewer._session_id,
            target=self.host.identity,
            control=False,
            transport="webrtc",
            picture={"width": 1280, "height": 720, "fps": 30, "bitrate_kbps": 4000},
        )
        tls.send(sock, payload[:18])
        wait_until(lambda: bool(self.host._buffer))
        self.assertFalse(self.host_media.starts)
        tls.send(sock, payload[18:])
        wait_until(lambda: bool(self.host_media.starts))
        tls.send(sock, b"not json\n")
        wait_until(lambda: self.host.phase == "idle")
        self.assertFalse(self.host_media.running)

    def test_srt_only_peer_is_rejected_before_media_starts(self):
        sock = QTcpSocket()
        sock.connectToHost("127.0.0.1", self.peer["session_port"])
        wait_until(lambda: self.host.socket is not None)
        sock.write(
            DesktopConnection._encode(
                "request",
                id="legacy",
                target="host",
                control=False,
                transport="srt",
                picture={"width": 1280, "height": 720, "fps": 30, "bitrate_kbps": 4000},
            )
        )
        wait_until(lambda: self.host.phase == "idle" and sock.canReadLine())
        replies = [json.loads(line) for line in bytes(sock.readAll()).splitlines()]
        reply = next(item for item in replies if item["kind"] == "error")
        self.assertIn("WebRTC", reply["message"])
        self.assertFalse(self.host_media.starts)
        sock.abort()

    def test_timeout_stops_both_sides(self):
        self.connect()
        self.viewer._last_rx = time.monotonic() - 60
        self.viewer._tick()
        wait_until(lambda: self.host.phase == self.viewer.phase == "idle")
        self.assertTrue(any("超时" in error for error in self.errors))
        self.assertTrue(self.viewer.fault_id)
        self.assertEqual(self.host.fault_id, self.viewer.fault_id)
        from frontend.desktop.paths import error_dir

        text = "\n".join(path.read_text(encoding="utf-8") for path in error_dir().glob("*.txt"))
        self.assertIn('"source": "remote:viewer"', text)
        self.assertNotIn(f'"source": "remote:{self.viewer.identity}"', text)

    def test_recovery_starts_a_new_fault_after_rollback(self):
        from frontend.desktop.paths import error_dir

        self.connect()
        self.host_media.fail_next = True
        picture = {"width": 1280, "height": 720, "fps": 30, "bitrate_kbps": 4000}
        self.viewer.configure(picture)
        wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        previous_reports = set(error_dir().glob("*.txt"))
        self.assertEqual(self.host.fault_id, "")
        self.assertEqual(self.viewer.fault_id, "")
        self.assertEqual(self.host._fault_source, "local")
        self.viewer._last_rx = time.monotonic() - 60
        self.viewer._tick()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        self.assertEqual(len(set(error_dir().glob("*.txt")) - previous_reports), 1)

    def test_failed_start_releases_both_sides(self):
        self.host_media.fail_next = True
        self.viewer.connect_peer(self.peer, ViewerSettings(), True)
        wait_until(lambda: self.host.phase == self.viewer.phase == "idle")
        self.assertTrue(self.errors)
        self.assertFalse(self.host_media.running)

    def secure_pair(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.host.access = AccessStore(self.root / "host")
        self.viewer.access = AccessStore(self.root / "viewer")
        self.peer["desktop_tls"] = True
        self.remember = True

    def test_tls_reconnect_and_revocation(self) -> None:
        self.secure_pair()
        with patch("backend.network_access.grant") as grant:
            self.connect()
            wait_until(self.viewer.access.file.exists)
            self.assertTrue(self.host.verification_code)
            self.assertEqual(self.host.verification_code, self.viewer.verification_code)
            if sys.platform == "linux":
                for file in (self.host.access.directory / "identity", self.host.access.file):
                    self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            self.hangup()
            self.host.access = AccessStore(self.root / "host")
            self.viewer.access = AccessStore(self.root / "viewer")
            self.choice = "deny"
            self.connect()
            self.assertEqual(len(self.approvals), 1)
            self.assertTrue(self.host_media.inject)
            self.host.forget_access()
            self.wait_idle()
            self.assertFalse(self.host.access.file.exists())
            self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)
            wait_until(lambda: len(self.approvals) == 2 and self.viewer.phase == "idle")
            self.assertFalse(self.host.access.file.exists())
            grant.assert_not_called()

    def test_tls_watch_scope_and_single_use(self) -> None:
        self.secure_pair()
        self.remember = False
        self.connect()
        self.hangup()
        self.assertFalse(self.host.access.file.exists())
        self.remember = True
        self.choice = "view"
        self.connect()
        self.hangup()
        self.connect(control=False)
        self.assertFalse(self.host_media.inject)
        self.assertEqual(len(self.approvals), 2)
        self.hangup()
        self.connect(control=True)
        self.assertEqual(len(self.approvals), 3)
        self.assertFalse(self.host_media.inject)

    def test_tls_changed_identity_and_downgrade_fail_closed(self) -> None:
        self.secure_pair()
        self.connect()
        wait_until(self.viewer.access.file.exists)
        self.hangup()
        original = self.viewer.access
        self.viewer.access = AccessStore(self.root / "other")
        self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)
        self.wait_idle()
        self.assertEqual(len(self.host_media.starts), 1)
        self.assertEqual(len(self.approvals), 1)
        self.viewer.access = original
        self.viewer.connect_peer(dict(self.peer, desktop_tls=False), ViewerSettings(), control=True)
        self.wait_idle()
        self.assertEqual(len(self.approvals), 1)
        self.assertTrue(any("加密连接" in error for error in self.errors))

    def test_reconnect_requires_fresh_consent_after_rejection_and_cancel(self) -> None:
        self.choice = None
        for i in range(3):
            self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)

            def received(expected: int = i + 1) -> bool:
                return len(self.approvals) == expected

            wait_until(received)
            token, allowed = self.approvals[-1]
            self.assertTrue(allowed)
            self.assertFalse(self.host_media.starts)
            if i == 0:
                self.host.answer_share(token, "deny")
            elif i == 1:
                self.viewer.disconnect_session()
            else:
                self.host.answer_share(self.approvals[1][0], "control")
                self.assertFalse(self.host_media.starts)
                self.host.answer_share(token, "view")
                wait_until(lambda: self.host.phase == self.viewer.phase == "active")
                self.assertFalse(self.host_media.inject or self.viewer.control_enabled)
                self.host.disconnect_session()
            wait_until(lambda: not self.host.busy and not self.viewer.busy)


class SettingsAndTransportTests(unittest.TestCase):
    def test_saved_disabled_input_preferences_and_decoder_are_migrated(self):
        from frontend.desktop.settings import load

        with patch(
            "frontend.desktop.settings._read",
            return_value={
                "host": {"clipboard_enabled": False, "gamepad_enabled": False},
                "viewer": {
                    "clipboard_enabled": False,
                    "gamepad_enabled": False,
                    "decoder": "h264_pyav",
                    "codec_preferences": {"peer": {"codec": "h264", "decoder": "h264_pyav"}},
                    "protocol_preferences": {"peer": "srt", "invalid": "other"},
                },
            },
        ):
            host, viewer = load()
        self.assertTrue(host.clipboard_enabled and host.gamepad_enabled)
        self.assertTrue(viewer.clipboard_enabled and viewer.gamepad_enabled)
        self.assertEqual(viewer.decoder, "h264")
        self.assertEqual(viewer.codec_preferences["peer"], {"codec": "h264", "decoder": "h264"})
        self.assertEqual(viewer.transport, "webrtc")
        self.assertFalse(hasattr(viewer, "protocol_preferences"))

    def test_legacy_upscale_fields_are_removed_when_settings_are_saved(self):
        from frontend.desktop import settings

        picture = {"width": 2560, "height": 1440, "fps": 120, "bitrate_kbps": 30000}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "desktop.json"
            path.write_text(
                json.dumps(
                    {
                        "viewer": {
                            "sr_enabled": True,
                            "sr_percent": 50,
                            "picture_preferences": {
                                "peer": {**picture, "sr_mode": "rtx", "sr_percent": 50}
                            },
                            "codec_preferences": {"peer": {"codec": "hevc"}},
                        }
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(settings, "settings_file", return_value=path):
                host, viewer = settings.load()
                device = settings.for_device(viewer, "peer")
                self.assertEqual(
                    (
                        device.stream_width,
                        device.stream_height,
                        device.stream_fps,
                        device.stream_bitrate_kbps,
                    ),
                    (2560, 1440, 120, 30000),
                )
                settings.save(host, viewer)
            saved = json.loads(path.read_text(encoding="utf-8"))["viewer"]
            self.assertNotIn("sr_enabled", saved)
            self.assertEqual(saved["picture_preferences"]["peer"], picture)
            self.assertEqual(saved["codec_preferences"]["peer"], {"codec": "hevc"})

    def test_legacy_switches_are_ignored(self):
        settings = _merge(
            UiSettings, {"allow_discovery": False, "auto_host": True, "close_to_tray": True}
        )
        self.assertTrue(settings.close_to_tray)
        self.assertFalse(hasattr(settings, "allow_discovery"))

    def test_invalid_picture_values_are_rejected(self):
        picture = {"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 4000}
        for update in (
            {"fps": float("nan")},
            {"width": 321},
            {"height": True},
            {"bitrate_kbps": "4000"},
        ):
            with self.assertRaises(ValueError):
                picture_settings({**picture, **update})

    def test_picture_accepts_120_fps_and_rejects_out_of_range(self):
        picture = {"width": 1920, "height": 1080, "fps": 120, "bitrate_kbps": 4000}
        self.assertEqual(picture_settings(picture)["fps"], 120)
        for value in (4, 121, float("inf")):
            with self.assertRaises(ValueError):
                picture_settings({**picture, "fps": value})

    def test_picture_bitrate_range_preserves_legacy_minimum(self):
        picture = {"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 50000}
        for value in (300, 1000, 50000):
            self.assertEqual(
                picture_settings({**picture, "bitrate_kbps": value})["bitrate_kbps"], value
            )
        for value in (299, 50001, float("inf")):
            with self.assertRaises(ValueError):
                picture_settings({**picture, "bitrate_kbps": value})

    def check_invalid_picture(self, picture: dict[str, object]) -> None:
        try:
            picture_settings(picture)
        except ValueError:
            return
        self.fail(f"Invalid picture accepted: {picture}")


class CapableMedia(Media):
    capabilities_changed = Signal()
    codec_validated = Signal(int, str)

    def __init__(self):
        super().__init__()
        self.codec_capabilities = {
            "encoders": {
                name: {"codec": codec, "state": "available"}
                for name, codec in (
                    ("h264_nvenc", "h264"),
                    ("libx264", "h264"),
                    ("libx265", "hevc"),
                    ("av1_nvenc", "av1"),
                )
            },
            "decoders": {
                name: {"codec": codec, "state": "available"}
                for name, codec in (
                    ("h264_qsv", "h264"),
                    ("h264", "h264"),
                    ("hevc", "hevc"),
                    ("av1", "av1"),
                )
            },
        }
        self.known_capabilities = self.codec_capabilities
        self.validation_failure = None
        self.validations = []
        self.delay_validation = False

    def refresh_codecs(self, _path="ffmpeg", *, refresh=False):
        if self.codec_capabilities is None:
            self.codec_capabilities = self.known_capabilities
        QTimer.singleShot(0, self.capabilities_changed.emit)

    def validate_codec(self, revision, kind, selection, picture, path):
        self.validations.append((revision, kind, dict(selection), dict(picture)))
        reason = (
            "hardware unavailable" if self.validation_failure == (kind, selection[kind]) else ""
        )
        if not self.delay_validation:
            QTimer.singleShot(0, lambda: self.codec_validated.emit(revision, reason))

    def cancel_codec_validation(self, **_):
        pass

    def start_viewer(self, settings):
        if self.fail_next:
            self.fail_next = False
            self.running, self.mode = True, "viewer"
            self.starts.append(settings)
            QTimer.singleShot(
                0, lambda: self.state_changed.emit("error", "decoder failed after preflight")
            )
        else:
            super().start_viewer(settings)

    @staticmethod
    def available(**codecs: str) -> dict[str, CodecCapability]:
        return {name: {"codec": codec, "state": "available"} for name, codec in codecs.items()}

    def negotiated_codecs(self) -> dict[str, object]:
        selection = self.error_context["codec_selection"]
        assert _is_record(selection)
        return selection


class CodecConnectionTests(unittest.TestCase):
    connect = ConnectionTests.connect
    tearDown = ConnectionTests.tearDown

    def setUp(self):
        with patch(f"{__name__}.Media", CapableMedia):
            ConnectionTests.setUp(self)

    def mobile_request(self, kind="request", *, scope="control", legacy=None, managed=True):
        path = Path(__file__).resolve().parents[1] / "protocol/fixtures/v1.json"
        samples = json.loads(path.read_text(encoding="utf-8"))["mobile"]
        self.host.identity = "aaaaaaaa"
        client = QTcpSocket()
        client.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        client.connectToHost("127.0.0.1", self.peer["session_port"])
        self.addCleanup(client.abort)
        wait_until(lambda: self.host.phase == "connecting")
        with self.assertRaises(ValueError):
            self.host._message(samples[kind])
        self.enterContext(
            patch.object(
                self.host, "_tls", unittest.mock.Mock(established=True, mode=scope, managed=managed)
            )
        )
        sent = self.enterContext(patch.object(self.host, "_send"))
        request = samples[kind] if legacy is None else dict(samples[kind], pinned=legacy)
        self.host._message(request)
        oversized = dict(samples["select"]["picture"], fps=60)
        with self.assertRaises(ValueError):
            self.host._message(dict(samples["select"], picture=oversized))
        self.host._message(samples["select"])
        wait_until(lambda: any(call.args[0] == "ready" for call in sent.call_args_list))
        ready = next(call.kwargs for call in sent.call_args_list if call.args[0] == "ready")
        self.assertTrue(ready["mobile_session_v1"])
        self.assertEqual(ready["text_input"], ready["control"])
        self.assertFalse(ready["live_settings"])
        settings = self.host_media.starts[-1]
        self.assertTrue(settings.mobile_session)
        self.assertEqual(settings.mobile_audio, samples[kind].get("mobile_audio_v1", False))
        self.assertFalse(
            settings.allow_inject or settings.clipboard_enabled or settings.gamepad_enabled
        )
        with self.assertRaises(ValueError):
            self.host._message(samples["active"])
        with patch.object(self.host_media, "receive_rtc", create=True):
            self.host._message(
                dict(samples["active"], kind="rtc", description={"type": "answer", "sdp": "v=0"})
            )
        for revision in (None, False, True, 0, 2):
            self.host._message(dict(samples["active"], revision=revision))
            self.assertEqual(self.host.phase, "preparing")
        with self.assertRaises(ValueError):
            self.host._message(dict(samples["active"], target="dddddddd"))
        self.host._message(samples["active"])
        self.assertEqual(self.host.phase, "active")
        return samples, ready["control"]

    def test_mobile_missing_scope_fails_before_negotiation(self):
        with self.assertRaisesRegex(ValueError, "无法验证主控端"):
            self.mobile_request(scope="")
        self.assertFalse(self.host_media.starts or self.host._control_granted)

    def test_desktop_owner_scope_does_not_grant_a_mobile_session(self):
        with self.assertRaisesRegex(ValueError, "移动会话需要受管设备证书"):
            self.mobile_request(managed=False)
        self.assertFalse(self.host_media.starts or self.host._control_granted)
        self.assertFalse(self.host_media.inject or self.host._share_allowed)

    def test_mobile_pin_alone_never_grants_access(self):
        with self.assertRaisesRegex(ValueError, "无法验证主控端"):
            self.mobile_request(scope=None, legacy=True)
        self.assertFalse(self.host_media.starts or self.host._control_granted)

    def test_mobile_viewer_cannot_automatically_gain_control(self):
        _, control = self.mobile_request(scope="view", legacy=True)
        self.assertFalse(control or self.host_media.inject)

    def test_mobile_first_frame_gates_control_and_revocation_is_final(self):
        samples, control = self.mobile_request()
        self.assertTrue(control and self.host_media.inject)
        for enabled in (False, True):
            self.host._message(dict(samples["active"], kind="mode", control=enabled))
            self.assertFalse(self.host_media.inject)
        self.host._message(samples["bye"])
        wait_until(lambda: self.host.phase == "idle")
        self.assertFalse(self.host._mobile or self.host._control_granted)
        self.assertFalse(_merge(HostSettings, {"mobile_session": True}).mobile_session)

    def test_mobile_watch_never_upgrades(self):
        samples, control = self.mobile_request("watch")
        self.assertFalse(control)
        self.host._message(dict(samples["active"], kind="mode", control=True))
        self.assertFalse(self.host_media.inject)

    def test_mobile_control_respects_host_input_switch(self):
        self.host.host.allow_inject = False
        _, control = self.mobile_request()
        self.assertFalse(control or self.host._control_granted)

    def test_initial_capability_exchange_prefers_verified_hardware(self):
        self.connect()
        self.assertEqual(self.host_media.starts[0].encoder, "h264_nvenc")
        self.assertEqual(self.viewer_media.starts[0].decoder, "h264_qsv")
        self.assertEqual(self.host._selection, self.viewer._selection)
        self.assertTrue(self.viewer._codec_enabled)

    def test_explicit_format_and_backends_apply_then_save(self):
        self.connect()
        options = {"codec": "hevc", "encoder": "libx265", "decoder": "hevc"}
        picture = {"width": 1280, "height": 720, "fps": 120, "bitrate_kbps": 6000}
        self.viewer.configure({**picture, **options})
        wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        self.assertEqual(self.applied[-1], picture)
        self.assertEqual(self.host_media.starts[-1].codec, "hevc")
        self.assertEqual(self.viewer_media.starts[-1].decoder, "hevc")
        self.assertEqual(self.viewer._viewer.codec_preferences["host"], options)

    def test_auto_preflight_failure_tries_next_encoder(self):
        self.host_media.validation_failure = ("encoder", "h264_nvenc")
        self.connect()
        self.assertEqual(self.host_media.starts[-1].encoder, "libx264")
        self.assertFalse(self.errors)

    def test_missing_host_ffmpeg_does_not_retry_codecs(self):
        from backend.bootstrap import FFmpegUnavailableError, prepare_environment
        from backend.config.schema import AppConfig
        from backend.media.video.codec.probe import ProbeResult
        from frontend.desktop import error_report

        def fail_start(settings):
            with patch(
                "backend.bootstrap.probe_ffmpeg", return_value=ProbeResult(error="not found")
            ):
                with self.assertRaises(FFmpegUnavailableError) as failure:
                    prepare_environment(AppConfig(mode="send"))
            self.host_media.failure_details = error_report.error_details(failure.exception)
            self.host_media.state_changed.emit("error", str(failure.exception))

        with patch.object(self.host_media, "start_host", side_effect=fail_start) as start:
            self.viewer.connect_peer(self.peer, ViewerSettings(), True)
            wait_until(lambda: self.errors and self.host.phase == self.viewer.phase == "idle")
            start.assert_called_once()
            self.assertEqual(len(self.errors), 1)
            self.assertIn("被控端无法运行 FFmpeg", self.errors[0])

    def test_auto_preflight_failure_tries_next_decoder(self):
        self.viewer_media.validation_failure = ("decoder", "h264_qsv")
        self.connect()
        self.assertEqual(self.viewer_media.starts[-1].decoder, "h264")
        self.assertFalse(self.errors)

    def test_decode_runtime_failure_tries_another_pair_and_reaches_first_frame(self):
        self.viewer_media.fail_next = True
        self.connect()
        self.assertEqual(len(self.viewer_media.starts), 2)
        self.assertEqual(self.viewer_media.starts[-1].decoder, "h264")
        self.assertFalse(self.errors)

    def test_explicit_failure_restores_previous_picture_and_keeps_new_preference(self):
        self.connect()
        original = dict(self.applied[-1])
        self.host_media.validation_failure = ("encoder", "libx265")
        self.viewer.configure(
            {**original, "codec": "hevc", "encoder": "libx265", "decoder": "hevc"}
        )
        wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        self.assertEqual(self.applied[-1], original)
        self.assertEqual(self.host_media.starts[-1].encoder, "h264_nvenc")
        self.assertEqual(
            self.viewer._viewer.codec_preferences["host"],
            {"codec": "hevc", "encoder": "libx265", "decoder": "hevc"},
        )
        self.assertTrue(self.errors)

    def test_local_preflight_rejection_keeps_existing_host_and_selection(self):
        self.connect()
        original = dict(self.viewer._selection)
        self.viewer_media.validation_failure = ("decoder", "hevc")
        picture = dict(self.applied[-1], width=1280)
        self.viewer.configure({**picture, "codec": "hevc", "encoder": "libx265", "decoder": "hevc"})
        wait_until(lambda: self.viewer.phase == "active")
        self.assertEqual(len(self.host_media.starts), 1)
        self.assertEqual(self.viewer._selection, original)
        self.assertEqual(self.viewer._picture, self.applied[-1])

    def test_new_viewer_connects_to_old_host_without_codec_extension(self):
        self.host.close()
        self.host.deleteLater()
        self.host_media = Media()
        self.host = DesktopConnection(self.host_media, "host", HostSettings())
        self.host.credentials, self.viewer.credentials = isolated_identities(
            self.root, self.host.identity, "control"
        )
        self.assertTrue(self.host.start(0))
        self.peer["session_port"] = self.host.server.serverPort()
        self.connect()
        self.assertFalse(self.viewer._codec_enabled)
        self.assertEqual(self.viewer_media.starts[-1].decoder, "h264")

    def test_disconnect_during_host_validation_and_stale_callback(self):
        self.connect()
        self.host_media.delay_validation = True
        self.viewer.configure(
            dict(self.applied[-1], codec="hevc", encoder="libx265", decoder="hevc")
        )
        wait_until(lambda: self.host.phase == "validating")
        revision = self.host._revision
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        self.host_media.codec_validated.emit(revision, "")
        self.assertEqual(len(self.host_media.starts), 1)

    def test_refresh_stops_media_then_exchanges_capabilities_and_restarts(self):
        self.connect()
        self.viewer.refresh_codecs()
        wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        self.assertEqual(len(self.host_media.starts), 2)
        self.assertFalse(self.errors)

    def test_stale_revision_and_late_validation_after_disconnect_are_ignored(self):
        self.connect()
        self.viewer._message(
            {
                "kind": "ready",
                "session": self.viewer._session_id,
                "revision": self.viewer._revision - 1,
            }
        )
        self.viewer._message(
            {
                "kind": "rtc",
                "session": self.viewer._session_id,
                "revision": self.viewer._revision - 1,
            }
        )
        self.assertEqual(self.viewer.phase, "active")
        self.viewer_media.delay_validation = True
        self.viewer.configure({**self.applied[-1], "fps": 90})
        self.assertEqual(self.viewer.phase, "validating")
        revision = self.viewer._revision
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        self.viewer_media.codec_validated.emit(revision, "")
        self.assertEqual(self.viewer.phase, "idle")
        self.assertEqual(len(self.host_media.starts), 1)

    def test_peer_notifications_during_encoder_failure_keep_recovery_pending(self):
        self.connect()
        self.host.phase = "preparing"
        self.host._failed_media("encoder failed")
        pending = self.host._pending_action
        self.assertEqual(self.host.phase, "negotiating")
        self.assertIsNotNone(pending)
        for kind in ("media_failed", "active"):
            self.host._message(
                {
                    "kind": kind,
                    "session": self.host._session_id,
                    "revision": self.host._revision,
                    "message": "receiver closed",
                }
            )
            self.assertEqual(self.host.phase, "negotiating")
            self.assertIs(self.host._pending_action, pending)

    def test_unavailable_saved_choice_falls_back_without_overwriting_it(self):
        options = {"codec": "hevc", "encoder": "hevc_amf", "decoder": "hevc"}
        settings = ViewerSettings(codec_preferences={"host": options})
        self.viewer.connect_peer(self.peer, settings, True)
        wait_until(lambda: self.viewer.phase == self.host.phase == "active")
        self.assertEqual(self.viewer._viewer.codec_preferences["host"], options)
        self.assertEqual(self.host_media.starts[-1].encoder, "libx265")
        self.assertTrue(self.errors)

    def test_preferences_chosen_before_and_during_validation(self):
        self.viewer_media.delay_validation = True
        settings = ViewerSettings()
        self.viewer.connect_peer(self.peer, settings, True)
        self.viewer.configure({**self.viewer._picture, "fps": 60})
        wait_until(lambda: self.viewer.phase == "validating")
        self.assertEqual(self.viewer._picture["fps"], 60)
        for fps in (90, 120):
            self.viewer.configure({**self.viewer._picture, "fps": fps})
        self.assertEqual(self.viewer._picture["fps"], 60)
        self.assertEqual(self.viewer._viewer.picture_preferences["host"]["fps"], 120)
        self.viewer_media.delay_validation = False
        self.viewer_media.codec_validated.emit(self.viewer._revision, "")
        wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        self.assertEqual([p["fps"] for p in self.applied], [60, 120])

    def test_capture_failure_is_terminal_and_preserves_original_detail(self) -> None:
        detail = "DXGI DuplicateOutput 0x887A0004"

        def fail_capture(_settings: HostSettings) -> None:
            self.host_media.running = True
            self.host_media.failure_message = detail
            self.host_media.failure_details = {"type": "CaptureError", "detail": detail}
            self.host_media.state_changed.emit("error", "track ended")

        with patch.object(self.host_media, "start_host", side_effect=fail_capture) as start:
            self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)
            wait_until(lambda: bool(self.errors) and self.host.phase == self.viewer.phase == "idle")
            start.assert_called_once()
            self.assertTrue(self.host_media.validations)
            self.assertEqual(self.errors, [detail])
            self.assertFalse(self.host_media.running)


class LiveMedia(CapableMedia):
    live_updated = Signal(int, str)
    capture_backends = ("auto", "dxgi", "dxcam", "wgc")
    actual_capture = "dxgi"

    def __init__(self):
        super().__init__()
        self.updates = []
        self.capture_updates = []
        self.fail_update = False

    def update_live(self, revision, picture, selection, viewer=None, *, capture_backend=None):
        if capture_backend:
            self.capture_updates.append(capture_backend)
            if not self.fail_update:
                self.actual_capture = "dxgi" if capture_backend == "auto" else capture_backend
        self.updates.append((dict(picture), dict(selection), viewer))
        reason = "live update rejected" if self.fail_update else ""
        self.fail_update = False
        QTimer.singleShot(0, lambda: self.live_updated.emit(revision, reason))


class LiveConnectionTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows desktop capture")
    def test_windows_hybrid_choices_do_not_probe_or_send_routes_during_negotiation(self):
        from backend.config.schema import WINDOWS_CAPTURE_BACKENDS
        from backend.media.video.capture.windows import dxgi_capture as dx
        from frontend.desktop.service import SessionService

        region = (0, 0, 1920, 1080)
        service = SessionService()
        with (
            patch("frontend.desktop.service._display_region", return_value=region),
            patch.object(dx, "target_display", return_value=object()) as selected,
            patch.object(dx, "copy_outputs") as probe,
            patch.object(
                self.host_media,
                "capture_backends_for",
                create=True,
                side_effect=service.capture_backends_for,
            ),
        ):
            self.connect()
            selected.assert_called_with(region)
            probe.assert_not_called()
            self.assertEqual(self.viewer.capture_choices, ("auto", *WINDOWS_CAPTURE_BACKENDS))
            self.assertEqual(
                set(self.host._capture_status()), {"capture_backend", "capture_actual"}
            )
            self.viewer.configure({"capture_backend": "d3d11"})
            self.deliver_live_frame(self.applied[-1]["width"], self.applied[-1]["height"])
            self.assertEqual(self.viewer.capture_actual, "d3d11")
            self.assertEqual(self.viewer._viewer.capture_preferences, {"host": "d3d11"})

    def test_host_negotiates_selected_display_without_overwriting_saved_choice(self):
        self.host.host.display_index = 1
        self.host_media.actual_capture = "wgc"
        settings = ViewerSettings(capture_preferences={"host": "dxgi"})
        with patch.object(
            self.host_media, "capture_backends_for", create=True, return_value=("auto", "wgc")
        ) as choices:
            self.viewer.connect_peer(self.peer, settings, True)
            wait_until(lambda: self.viewer.phase == self.host.phase == "active")
            choices.assert_called_once_with(1)
        self.assertEqual(self.viewer.capture_choices, ("auto", "wgc"))
        self.assertEqual(self.host_media.starts[-1].capture_backend, "auto")
        self.assertEqual(self.viewer.capture_actual, "wgc")
        self.viewer.configure({"capture_backend": "dxgi"})
        self.assertFalse(self.host_media.capture_updates)
        self.assertEqual(self.viewer._viewer.capture_preferences, {"host": "dxgi"})

    def test_manual_switch_rejection_preserves_wgc_picture_control_and_preference(self):
        self.connect()
        picture = dict(self.applied[-1])
        self.viewer.configure({"capture_backend": "wgc"})
        self.deliver_live_frame(picture["width"], picture["height"])
        self.host_media.fail_update = True
        self.viewer.configure({"capture_backend": "dxgi"})
        wait_until(lambda: self.errors and self.viewer.phase == self.host.phase == "active")
        self.assertEqual(self.host_media.capture_updates, ["wgc", "dxgi"])
        self.assertEqual(self.viewer.capture_actual, "wgc")
        self.assertEqual(self.viewer.capture_policy, "wgc")
        self.assertEqual(self.viewer.requested_capture, "wgc")
        self.assertFalse(self.viewer.capture_pending)
        self.assertEqual(self.viewer._viewer.capture_preferences, {"host": "wgc"})
        self.assertEqual(self.host._picture, picture)
        self.assertTrue(self.host_media.inject and self.host_media.running)
        self.assertEqual(len(self.host_media.starts), 1)

    @unittest.skipUnless(sys.platform == "win32", "Windows desktop capture")
    def test_capture_switch_diagnostics_stay_on_host(self):
        from concurrent.futures import Future
        from unittest.mock import Mock

        from backend.media.video.capture.windows.dxgi_desktop_duplication import CaptureError
        from frontend.desktop.service import SessionService
        from frontend.desktop.settings import PICTURE_KEYS

        service = SessionService()
        service._mode, service._pipeline, service._rtc_runtime = "host", Mock(), Mock()
        service._pipeline.capture.backend = "wgc"
        settings = service._host_live = HostSettings(capture_backend="wgc")
        picture = {key: getattr(settings, key) for key in PICTURE_KEYS}
        results = []
        service.live_updated.connect(lambda seq, reason: results.append((seq, reason)))
        future = Future()
        future.set_exception(CaptureError("DuplicateOutput", detail="0x887A0004"))
        with (
            patch.object(service, "capture_backends_for", return_value=("auto", "dxgi", "wgc")),
            patch("asyncio.run_coroutine_threadsafe", return_value=future),
            self.assertLogs("elink.frontend.desktop.service", level="WARNING") as logs,
        ):
            service.update_live(3, picture, {"encoder": settings.encoder}, capture_backend="dxgi")
            wait_until(lambda: results)
        self.assertIn("0x887A0004", logs.output[0])
        self.assertEqual(results, [(3, "无法应用所选采集方式，已保留原采集方式")])
        self.assertEqual(service.actual_capture, "wgc")

    def test_unavailable_saved_capture_falls_back_without_overwriting_preference(self):
        settings = ViewerSettings(capture_preferences={"host": "wgc"})
        self.host_media._host_live = HostSettings(capture_backend="auto")
        self.viewer.connect_peer(self.peer, settings, True)
        wait_until(lambda: self.viewer.phase == self.host.phase == "active")
        self.assertEqual(self.host_media.starts[-1].capture_backend, "wgc")
        self.assertEqual(self.viewer.capture_policy, "auto")
        self.assertFalse(self.viewer.capture_pending)
        self.assertEqual(self.viewer._viewer.capture_preferences, {"host": "wgc"})
        self.assertIn("自动", self.errors[-1])

    def test_capture_queues_latest_rejects_stale_confirmation_and_reconnects(self):
        self.host.host.capture_backend = "dxcam"
        self.connect()
        self.assertEqual(self.host_media.starts[-1].capture_backend, "auto")
        picture = self.applied[-1]
        self.viewer.configure({"capture_backend": "wgc"})
        self.viewer.configure({"capture_backend": "dxcam"})
        self.viewer.configure({"capture_backend": "dxgi"})
        self.viewer.configure(dict(picture, bitrate_kbps=9000))
        wait_until(lambda: self.viewer.phase == "receiving")
        self.assertEqual(self.viewer._viewer.capture_preferences, {})
        self.viewer_media.frame_ready.emit(object())
        self.assertEqual(self.viewer.capture_policy, "wgc")
        self.viewer._message(
            dict(
                proto=PROTOCOL,
                kind="live_applied",
                session=self.viewer._session_id,
                revision=self.viewer._revision - 1,
                capture_backend="dxcam",
            )
        )
        self.deliver_live_frame(picture["width"], picture["height"])
        self.assertEqual(self.host_media.capture_updates, ["wgc", "dxgi"])
        self.assertEqual(self.host_media.updates[0][0], picture)
        self.assertEqual(self.host_media.updates[1][0]["bitrate_kbps"], 9000)
        self.assertEqual(self.host.host.capture_backend, "dxcam")
        self.assertEqual(len(self.host_media.starts), 1)
        saved = self.viewer._viewer
        self.assertEqual(saved.capture_preferences, {"host": "dxgi"})
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        self.viewer.connect_peer(self.peer, saved, True)
        wait_until(lambda: self.viewer.phase == self.host.phase == "active")
        self.assertEqual(self.host_media.starts[-1].capture_backend, "dxgi")
        self.assertFalse(self.errors)

    def test_capture_rejection_preserves_policy_and_auto_reports_fallback(self):
        self.connect()
        self.host_media.actual_capture = "gdi"
        self.viewer._ping_token = time.monotonic()
        self.viewer._send("ping", token=self.viewer._ping_token)
        wait_until(lambda: self.viewer.capture_actual == "gdi")
        self.host_media.fail_update = True
        self.viewer.configure({"capture_backend": "wgc"})
        wait_until(lambda: self.errors and self.viewer.phase == "active")
        self.assertFalse(self.viewer.capture_pending)
        self.assertEqual(self.viewer.capture_policy, "auto")
        self.assertFalse(self.viewer._viewer.capture_preferences)
        self.viewer.configure({"capture_backend": "gdi"})
        self.assertEqual(self.host_media.capture_updates, ["wgc"])
        self.assertTrue(self.host_media.inject and self.host_media.running)

    def test_legacy_host_keeps_local_capture(self):
        self.host_media.capture_backends = ()
        self.host.host.capture_backend = "dxcam"
        self.connect()
        self.assertFalse(self.viewer.capture_choices)
        self.assertEqual(self.host_media.starts[-1].capture_backend, "dxcam")

    connect = ConnectionTests.connect
    tearDown = ConnectionTests.tearDown

    def setUp(self):
        with patch(f"{__name__}.Media", LiveMedia):
            ConnectionTests.setUp(self)

    def deliver_live_frame(self, width, height):
        from types import SimpleNamespace

        wait_until(lambda: self.viewer.phase == "receiving", detail=lambda: self.errors)
        self.viewer_media.frame_ready.emit(SimpleNamespace(width=width, height=height))
        self.assertEqual(self.viewer.phase, "active")

    def test_live_device_modes_save_on_selection_and_reconnect(self):
        self.connect()
        picture = self.applied[-1]
        preference = {"codec": "h264", "encoder_device": "cpu", "decoder_device": "gpu"}
        self.viewer.configure({**picture, **preference})
        self.assertEqual(self.viewer._viewer.codec_preferences["host"], preference)
        self.deliver_live_frame(picture["width"], picture["height"])
        self.assertEqual(self.host_media.updates[-1][1]["encoder"], "libx264")
        self.assertEqual(self.viewer_media.updates[-1][1]["decoder"], "h264_qsv")
        self.assertEqual(self.viewer._viewer.codec_preferences["host"], preference)

        self.host_media.fail_update = True
        self.viewer.configure({**picture, **preference, "decoder_device": "cpu"})
        wait_until(lambda: self.viewer.phase == self.host.phase == "active")
        self.assertTrue(self.errors)
        self.assertEqual(self.viewer._selection["decoder"], "h264_qsv")
        self.assertEqual(
            self.viewer._viewer.codec_preferences["host"], {**preference, "decoder_device": "cpu"}
        )

        settings = self.viewer._viewer
        self.viewer.disconnect()
        wait_until(lambda: self.viewer.phase == self.host.phase == "idle")
        self.viewer.connect_peer(self.peer, settings, True)
        wait_until(lambda: self.viewer.phase == self.host.phase == "active")
        self.assertEqual(self.host_media.starts[-1].encoder, "libx264")
        self.assertEqual(self.viewer_media.starts[-1].decoder, "h264")

    def test_unchanged_picture_does_nothing_and_live_update_keeps_media(self):
        self.connect()
        self.viewer.configure(self.applied[-1])
        self.assertFalse(self.viewer_media.updates)
        picture = dict(self.applied[-1], width=640, height=360, fps=120)
        self.viewer.configure(picture)
        self.deliver_live_frame(640, 360)
        self.assertEqual(len(self.applied), 2)
        self.assertEqual(self.applied[-1], picture)
        self.assertEqual(len(self.host_media.starts), 1)
        self.assertEqual(len(self.viewer_media.starts), 1)
        self.assertEqual(len(self.host_media.updates), 1)
        self.assertFalse(self.errors)

    def test_host_failure_restores_viewer_and_keeps_connection(self):
        self.connect()
        previous = dict(self.applied[-1])
        self.host_media.fail_update = True
        self.viewer.configure(dict(previous, fps=120))
        wait_until(lambda: bool(self.errors) and self.viewer.phase == "active")
        self.assertEqual(self.viewer._picture, previous)
        self.assertEqual(len(self.viewer_media.updates), 2)
        self.assertTrue(self.viewer_media.running and self.host_media.running)
        self.assertEqual(len(self.host_media.starts), 1)

    def test_local_decoder_switch_does_not_restart_media(self):
        self.connect()
        picture = self.applied[-1]
        self.viewer.configure(dict(picture, codec="h264", encoder="h264_nvenc", decoder="h264"))
        self.deliver_live_frame(picture["width"], picture["height"])
        self.assertEqual(len(self.applied), 2)
        self.assertEqual(self.viewer._selection["decoder"], "h264")
        self.assertEqual(len(self.host_media.starts), 1)
        self.assertEqual(len(self.viewer_media.starts), 1)
        self.assertFalse(self.errors)

    def test_preferences_edited_during_live_update_survive_first_frame(self) -> None:
        self.connect()
        picture = dict(self.applied[-1], width=640, height=360)
        self.viewer.configure(picture)
        self.assertTrue(self.viewer.live_update_active)
        self.assertTrue(self.viewer.set_viewer_preference("volume", 37))
        self.assertTrue(self.viewer.set_viewer_preference("clipboard_enabled", value=False))
        self.assertFalse(self.viewer.set_viewer_preference("stream_width", 1))
        self.deliver_live_frame(640, 360)
        settings = self.viewer.viewer_settings
        self.assertEqual((settings.volume, settings.stream_width), (37, 640))
        self.assertFalse(settings.clipboard_enabled)
        self.assertFalse(self.viewer.live_update_active)


class AdaptiveConnectionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        import asyncio
        from types import SimpleNamespace

        from backend.qos.congestion_control import VideoAdaptation
        from backend.transport.webrtc.peer_connection import RtcSession

        self.rtc = RtcSession.__new__(RtcSession)
        self.rtc._update_lock = asyncio.Lock()
        self.rtc._closing = False
        self.rtc._adaptation = VideoAdaptation(60, 10000)
        self.rtc.settings = HostSettings(fps=60, bitrate_kbps=10000)
        self.rtc.encoder = SimpleNamespace(stream=SimpleNamespace(width=1920, height=1080))
        self.rtc.service = SimpleNamespace(
            _stop=threading.Event(), _host_live=self.rtc.settings, stats=SimpleNamespace(extra={})
        )

    async def test_manual_picture_replaces_previous_recovery_and_reconnect_starts_clean(self):
        from unittest.mock import AsyncMock

        rtc = self.rtc
        rtc._apply_picture = AsyncMock()
        old = rtc._adaptation
        await rtc._adjust_video(old, 45, 8000, "resource")
        self.assertEqual(
            (rtc.service._host_live.fps, rtc.service._host_live.bitrate_kbps), (60, 10000)
        )
        await rtc.reconfigure(
            dict(width=1920, height=1080, fps=30, bitrate_kbps=4000), {"encoder": "libx264"}
        )
        await rtc._adjust_video(old, 60, 10000, "recover")
        self.assertEqual(rtc._apply_picture.await_count, 2)
        self.assertEqual((rtc._adaptation.target_fps, rtc._adaptation.target_kbps), (30, 4000))
        self.assertNotIn("adaptation_reason", rtc.service.stats.extra)
        rtc.service._stop.set()
        await rtc._adjust_video(rtc._adaptation, 20, 3000, "network")
        self.assertEqual(rtc._apply_picture.await_count, 2)

    async def test_capture_only_keeps_adaptive_limits_and_restores_backend_after_encoder_failure(
        self,
    ):
        from concurrent.futures import Future
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import Mock

        from backend.config.schema import VideoEncodeConfig
        from backend.media.stream import StreamInfo

        rtc = self.rtc
        rtc._effective_fps = 30
        rtc.config = SimpleNamespace(encode=VideoEncodeConfig(bitrate_kbps=5000))
        rtc._encode_ahead = SimpleNamespace(ordered_update=nullcontext)
        success, failure = Future(), Future()
        success.set_result(None)
        failure.set_exception(RuntimeError("keyframe missing"))
        rtc.encoder.stream = StreamInfo(width=1920, height=1080, framerate=30)
        rtc.encoder.request_update = Mock(return_value=failure)
        capture = SimpleNamespace(
            backend="dxgi", config=SimpleNamespace(backend="auto"), gpu_enabled=False
        )
        video = SimpleNamespace(
            kind="video", capture=capture, request_update=Mock(return_value=success)
        )
        rtc.tracks = [video]
        with self.assertRaisesRegex(RuntimeError, "keyframe missing"):
            await rtc.reconfigure(
                dict(width=1920, height=1080, fps=60, bitrate_kbps=10000, capture_backend="wgc"),
                {"encoder": "libx264"},
            )
        change, restore = [c.args[0] for c in video.request_update.call_args_list]
        self.assertEqual(
            (change["fps"], change["bitrate_kbps"], change["capture_backend"]), (30, 5000, "wgc")
        )
        self.assertEqual((restore["capture_backend"], restore["restore_backend"]), ("auto", "dxgi"))
        self.assertFalse(restore["gpu_enabled"])
        self.assertTrue(rtc.encoder.force_keyframe)
        self.assertEqual(rtc.settings.capture_backend, "auto")
        self.assertFalse(rtc.service._stop.is_set())

    async def test_failed_downshift_rolls_back_capture_without_stopping_control(self):
        from concurrent.futures import Future
        from contextlib import nullcontext
        from types import SimpleNamespace
        from unittest.mock import Mock

        from backend.config.schema import VideoEncodeConfig
        from backend.media.stream import StreamInfo

        rtc = self.rtc
        rtc._effective_fps = 60
        rtc.config = SimpleNamespace(encode=VideoEncodeConfig(bitrate_kbps=10000))
        rtc._encode_ahead = SimpleNamespace(ordered_update=nullcontext)
        success, failure = Future(), Future()
        success.set_result(None)
        failure.set_exception(RuntimeError("encoder refused new settings"))
        rtc.encoder.stream = StreamInfo(width=1920, height=1080, framerate=60)
        rtc.encoder.request_update = Mock(return_value=failure)
        video = SimpleNamespace(kind="video", request_update=Mock(return_value=success))
        rtc.tracks = [video]
        await rtc._adjust_video(rtc._adaptation, 45, 8000, "resource")
        self.assertEqual(
            [call.args[0]["fps"] for call in video.request_update.call_args_list], [45, 60]
        )
        self.assertEqual((rtc._effective_fps, rtc.config.encode.bitrate_kbps), (60, 10000))
        self.assertFalse(rtc.service._stop.is_set())
        self.assertEqual(rtc.service.stats.extra["adaptation_reason"], "resource-failed")

    def failing_update(
        self,
        fps: float,
        kbps: int,
        message: str,
        *,
        capture: _Capture | None = None,
    ) -> _VideoTrack:
        self.rtc.apply_limits(fps, kbps)
        failure: Future[None] = Future()
        failure.set_exception(RuntimeError(message))
        video = _VideoTrack(capture)
        self.enterContext(patch.object(self.rtc, "tracks", [video]))
        self.enterContext(patch.object(EncodeAhead, "ordered_update", return_value=nullcontext()))
        self.enterContext(patch.object(self.rtc.encoder, "request_update", return_value=failure))
        return video


requires_host = unittest.skipUnless(sys.platform == "win32", "实媒体双端集成需要 Windows 被控服务")


class MediaIntegrationTests(unittest.TestCase):
    @requires_host
    def test_live_pressure_keeps_cursor_and_manual_update_on_same_connection(self):
        from dataclasses import replace

        from backend.qos.congestion_control import VideoAdaptation
        from scripts.benchmark_remote import run

        decide = VideoAdaptation.decide
        applied = []

        def pressure(controller, sample, fps, kbps):
            applied.append((fps, kbps))
            return decide(controller, replace(sample, available_mb=500, encode_ms=70), fps, kbps)

        with patch.object(VideoAdaptation, "decide", pressure):
            result = run(
                seconds=3.6,
                width=320,
                height=240,
                fps=60,
                bitrate=4,
                synthetic=True,
                warmup=0,
                display="cpu",
                decoder="h264",
                updates=[(320, 240, 30)],
            )
        self.assertFalse(result["errors"])
        self.assertIn((45, 3200), applied)
        self.assertGreater(result["cursor"]["pts"], 90000 * 2)
        (change,) = result["updates"]
        self.assertTrue(change["control_preserved"] and change["transport_preserved"])
        self.assertEqual(change["applied"]["fps"], 30)
        self.assertTrue(change["pts_monotonic"])
        self.assertTrue(result["closed_cleanly"] and result["workers_stopped"])

    @requires_host
    def test_webrtc_handshake_reports_transport_state(self):
        from aiortc import RTCPeerConnection

        from scripts.benchmark_remote import run

        channels = {}
        create = RTCPeerConnection.createDataChannel

        def record(pc, label, **options):
            channel = create(pc, label, **options)
            channels[label] = (channel.ordered, channel.maxRetransmits, channel.maxPacketLifeTime)
            return channel

        with patch.object(RTCPeerConnection, "createDataChannel", record):
            result = run(
                seconds=0.1,
                width=320,
                height=240,
                fps=30,
                synthetic=True,
                warmup=0,
                display="cpu",
                decoder="h264",
            )
        self.assertFalse(result["errors"], result)
        self.assertEqual(channels["control"], (True, None, None))
        self.assertEqual(channels["motion"], (False, None, None))
        reports = {
            side: result[side]["session"]["extra"].get("rtc_transport")
            for side in ("host", "viewer")
        }
        for side, transport in reports.items():
            self.assertIsInstance(transport, dict, f"{side}: {result[side]}")
            self.assertEqual(transport.get("connection_state"), "connected", reports)
            self.assertEqual(transport.get("ice_state"), "completed", reports)
            self.assertEqual(transport.get("dtls_state"), "connected", reports)
            self.assertTrue(transport.get("selected_pairs"), reports)

    def test_webrtc_transport_diagnostic_handles_failed_closed_and_unselected_ice(self):
        from types import SimpleNamespace

        from backend.transport.webrtc.ice import describe_runtime_ice
        from backend.transport.webrtc.peer_connection import RtcSession

        class Service:
            def __init__(self):
                self.stats = SimpleNamespace(extra={})
                self._stop = threading.Event()
                self._expected_stop = threading.Event()

        for connection, ice, dtls, peer_closed in (
            ("failed", "failed", "failed", False),
            ("closed", "closed", "closed", True),
            ("connecting", "checking", "connecting", False),
        ):
            service = Service()
            session = RtcSession.__new__(RtcSession)
            session.service = service
            ice_transport = SimpleNamespace(
                _connection=SimpleNamespace(_nominated={}),
                iceGatherer=SimpleNamespace(getLocalCandidates=lambda: []),
            )
            dtls_transport = SimpleNamespace(state=dtls, transport=ice_transport)
            transceiver = SimpleNamespace(sender=SimpleNamespace(transport=dtls_transport))
            session.pc = SimpleNamespace(
                connectionState=connection,
                iceConnectionState=ice,
                getTransceivers=lambda: [transceiver],
                sctp=None,
            )
            session._closing = False
            session.fail = lambda exc: setattr(session, "_failure", exc)
            session._failure = None
            # Diagnostic refresh is expected to tolerate absent nominated pairs,
            # including transports already closed by aiortc.
            describe_runtime_ice(session.pc)
            diagnostic = session._transport_snapshot()
            self.assertIsInstance(diagnostic, dict, connection)
            self.assertEqual(diagnostic["connection_state"], connection)
            self.assertEqual(diagnostic["ice_state"], ice)
            self.assertEqual(diagnostic["dtls_state"], dtls)
            self.assertEqual(diagnostic["selected_pairs"], [])
            self.assertEqual(diagnostic["local_candidates"], [])
            self.assertEqual(service.stats.extra["rtc_transport"], diagnostic)
            if peer_closed:
                self.assertTrue(diagnostic["local_candidates"] == [])

    @requires_host
    def test_webrtc_reconfigures_real_media_and_recovers_failed_encoder(self):
        from backend.media.video.codec.inprocess import InprocessEncoder
        from scripts.benchmark_remote import run

        original = InprocessEncoder.encode

        def encode(adapter, frame):
            if adapter.stream.width == 352 and threading.current_thread().name.startswith(
                "asyncio"
            ):
                raise RuntimeError("injected encoder failure")
            return original(adapter, frame)

        with patch.object(InprocessEncoder, "encode", encode):
            result = run(
                seconds=0.2,
                width=320,
                height=240,
                fps=60,
                synthetic=True,
                warmup=0,
                display="cpu",
                updates=[(640, 360, 120), (352, 240, 90), (320, 240, 30)],
            )
        self.assertEqual(len(result["updates"]), 3, result)
        for change, size in zip(result["updates"], ([640, 360], [640, 360], [320, 240])):
            self.assertEqual(change["phases"], ["active", "active"], change)
            self.assertEqual(change["last_frame_size"], size)
            self.assertGreaterEqual(change["frames"], 10)
            self.assertTrue(change["transport_preserved"])
            self.assertTrue(change["control_preserved"])
            self.assertTrue(change["audio_preserved"])
            self.assertTrue(change["pts_monotonic"])
        self.assertTrue(result["closed_cleanly"])
        self.assertTrue(result["workers_stopped"])
        self.assertTrue(
            any("injected encoder failure" in error for error in result["errors"]), result["errors"]
        )

    @requires_host
    def test_webrtc_missing_packet_recovers_on_same_session_and_paints(self):
        from backend.qos.stats import VideoMetrics
        from backend.transport.webrtc.media_track import VideoJitterBuffer
        from scripts.benchmark_remote import run

        original_add = VideoJitterBuffer.add
        original_record = VideoMetrics.record
        dropped, recovered, painted = [], [], []

        def drop_once(buffer, packet):
            if not dropped and buffer.queue.last_output is not None:
                dropped.append((buffer, time.monotonic()))
                return False, None  # Permanent hole after aiortc NACK processing.
            return original_add(buffer, packet)

        def record(metrics, stage=None, pts=None, **options):
            original_record(metrics, stage, pts, **options)
            if dropped and dropped[0][0].metrics is metrics and dropped[0][0].queue.generation:
                if stage == "decoded":
                    recovered.append(pts)
                if stage == "drawn" and pts in recovered:
                    painted.append(time.monotonic())

        with (
            patch.object(VideoJitterBuffer, "add", drop_once),
            patch.object(VideoMetrics, "record", record),
        ):
            result = run(
                seconds=1.5,
                width=320,
                height=240,
                fps=30,
                synthetic=True,
                warmup=0,
                display="cpu",
                decoder="h264",
                updates=[(320, 240, 60)],
            )
        self.assertFalse(result["errors"], result["errors"])
        self.assertTrue(painted, "recovery must reach the preview, not just the decoder")
        self.assertLess(painted[0] - dropped[0][1], 5)
        self.assertTrue(result["closed_cleanly"] and result["workers_stopped"])
        change = result["updates"][0]
        self.assertTrue(
            change["control_preserved"]
            and change["audio_preserved"]
            and change["transport_preserved"]
        )

    @requires_host
    def test_webrtc_uses_real_media_and_stops_workers(self):
        from scripts.benchmark_remote import run

        result = run(
            seconds=0.5,
            width=320,
            height=240,
            fps=60,
            synthetic=True,
            warmup=0,
            display="cpu",
            decoder="h264",
        )
        self.assertFalse(result["errors"])
        self.assertGreater(result["frames"], 10)
        self.assertTrue(result["closed_cleanly"])
        self.assertTrue(result["workers_stopped"])
        self.assertEqual(result["host"]["settings"]["transport"], "webrtc")
        self.assertEqual(result["viewer"]["settings"]["decoder"], "h264")
        measurement = result["measurement"]
        self.assertEqual(measurement["display_mode"], "cpu")
        self.assertGreater(measurement["drawn_fps"], 0)
        self.assertLessEqual(measurement["drawn_fps"], measurement["delivered_fps"] + 2)

    async def check_transport_failure(self, connection: str, ice: str, dtls: str) -> None:
        service = SessionService()
        session = RtcSession(service, AppConfig(), HostSettings())
        try:
            session.pc.addTransceiver("video")
            self.assertEqual(describe_runtime_ice(session.pc), [])
            with (
                patch.object(
                    RTCPeerConnection,
                    "connectionState",
                    PropertyMock(return_value=connection),
                ),
                patch.object(
                    RTCPeerConnection,
                    "iceConnectionState",
                    PropertyMock(return_value=ice),
                ),
                patch.object(RTCDtlsTransport, "state", PropertyMock(return_value=dtls)),
            ):
                session.fail(RuntimeError("transport interrupted"))
            diagnostic = service.stats.extra["rtc_transport"]
            self.assertIsInstance(diagnostic, dict, connection)
            assert _is_record(diagnostic)
            self.assertEqual(diagnostic["connection_state"], connection)
            self.assertEqual(diagnostic["ice_state"], ice)
            self.assertEqual(diagnostic["dtls_state"], dtls)
            self.assertEqual(diagnostic["selected_pairs"], [])
            self.assertEqual(diagnostic["local_candidates"], [])
            report: _PerformanceReport = json.loads(json.dumps(service.performance_report()))
            self.assertEqual(report["session"]["extra"]["rtc_transport"], diagnostic)
        finally:
            await session.close()

    def test_performance_report_exports_detached_live_timing_samples(self) -> None:
        service = SessionService()
        samples: deque[float] = deque([1.0, 2.0], maxlen=2)
        counts = {"frames": 2}
        service.stats.extra.update(decode_call_ms=samples, video_window={"counts": counts})
        report = service.performance_report()
        samples.append(3.0)
        counts["frames"] += 1
        exported: _PerformanceReport = json.loads(json.dumps(report))
        snapshot = exported["session"]["extra"]
        self.assertEqual(snapshot["decode_call_ms"], [1.0, 2.0])
        window = snapshot["video_window"]
        assert _is_record(window)
        self.assertEqual(window["counts"], {"frames": 2})
        self.assertEqual(exported["stages"]["decode_call"]["p95_ms"], 2.0)

    def test_performance_report_detaches_lists_before_nested_updates(self) -> None:
        service = SessionService()
        history: list[dict[str, int]] = []

        class Window(OrderedDict[str, int]):
            def copy(self) -> Self:
                history.append({"frames": 3})
                return super().copy()

        history.append(Window(frames=2))
        service.stats.extra["history"] = history
        timings: deque[float] = deque([3.0, -1.0, 1.0, 2.0, float("nan")])
        pipeline = _Pipeline(SessionStats(extra={"capture_ms": timings}))
        with patch.object(service, "_pipeline", pipeline):
            report: _PerformanceReport = json.loads(
                json.dumps(service.performance_report(), allow_nan=False),
            )
        self.assertEqual(report["session"]["extra"]["history"], [{"frames": 2}])
        self.assertEqual(report["stages"]["capture"]["samples"], 3)
        self.assertEqual(report["stages"]["capture"]["p50_ms"], 2.0)
        self.assertEqual(report["stages"]["capture"]["max_ms"], 3.0)

    def test_viewer_diagnostics_do_not_retain_join_token_or_settings_references(self) -> None:
        service = SessionService()
        settings = ViewerSettings(
            session_token=secrets.token_hex(16),
            picture_preferences={"one": {"fps": 30}},
        )
        with patch.object(threading.Thread, "start"):
            service.start_viewer(settings)
        before = service.performance_report()["settings"]
        assert _is_record(before)
        self.assertNotIn("session_token", before)
        preferences = before["picture_preferences"]
        assert _is_record(preferences)
        picture = preferences["one"]
        assert _is_record(picture)
        picture["fps"] = 1
        exported: _PerformanceReport = json.loads(json.dumps(service.performance_report()))
        after = exported["settings"]
        assert after is not None
        self.assertEqual(after["picture_preferences"]["one"]["fps"], 30)


class _FailingSource:
    @staticmethod
    def read() -> None:
        raise OSError(22, "host source failure")

    @staticmethod
    def diagnostics() -> dict[str, object]:
        return {"exit_code": 22, "stderr": "host stderr"}

class _Peer(TypedDict):
    id: str
    ip: str
    session_port: int
    desktop_tls: NotRequired[bool]

class _Reply(TypedDict):
    kind: str
    target: NotRequired[str]
    session: NotRequired[str]
    roles: NotRequired[list[str]]
    message: NotRequired[str]

def _deliver(sock: QTcpSocket | None, kind: str, **fields: object) -> None:
    """Deliver a complete record before processing the next queued Qt event."""
    assert sock is not None
    data = QByteArray(encode_session(kind, **fields))
    with patch.object(sock, "readAll", return_value=data):
        sock.readyRead.emit()

class _Connection(DesktopConnection):
    def poll_after(self, seconds: float = 0) -> None:
        now = time.monotonic() + seconds
        with patch("frontend.desktop.connection.time") as clock:
            clock.monotonic.return_value = now
            self._tick()

    @contextmanager
    def pending_recovery(self) -> Generator[None, None, None]:
        retry = self._pending_action
        assert retry is not None
        try:
            yield
        finally:
            assert self._pending_action is retry

class _ConnectionCase(unittest.TestCase, Generic[_MediaT]):
    media_type: type[_MediaT]

    def setUp(self) -> None:
        # These two in-process doubles model a full Windows host/controller pair.
        if sys.platform != "win32":
            self.enterContext(
                patch(
                    "frontend.desktop.connection.detect",
                    return_value=PlatformInfo(Platform.WINDOWS, "x86_64"),
                ),
            )
        self.host_media = self.media_type()
        self.viewer_media = self.media_type()
        self.host = _Connection(self.host_media, "host", HostSettings())
        self.viewer = _Connection(self.viewer_media, "aaaaaaaa", HostSettings())
        self.approvals: list[tuple[object, bool]] = []
        self.choice: Literal["control", "view", "deny"] | None = "control"
        self.remember = False
        self.host.approval_requested.connect(self.answer)
        self.assertTrue(self.host.start(0))
        self.assertTrue(self.viewer.start(0))
        self.peer: _Peer = {
            "id": "host",
            "ip": "127.0.0.1",
            "session_port": self.host.server.serverPort(),
        }
        self.applied: list[_Picture] = []
        self.errors: list[str] = []
        self.modes: list[bool] = []
        self.viewer.picture_applied.connect(self.applied.append)
        self.viewer.error.connect(self.errors.append)
        self.viewer.mode_applied.connect(self.modes.append)

    def answer(self, token: object, control: object) -> None:
        assert isinstance(control, bool)
        self.approvals.append((token, control))
        if self.choice:
            self.host.answer_share(token, self.choice, remember=self.remember)

    def tearDown(self) -> None:
        self.viewer.close()
        self.host.close()
        APP.processEvents()
        self.viewer.deleteLater()
        self.host.deleteLater()
        APP.processEvents()

    def connect(self, *, control: bool = True, viewer: ViewerSettings | None = None) -> None:
        if viewer is None:
            viewer = ViewerSettings()
        self.viewer.connect_peer(self.peer, viewer, control=control)
        wait_until(lambda: self.viewer.phase == self.host.phase == "active")

    @staticmethod
    def read_reply(client: QTcpSocket) -> _Reply:
        wait_until(client.canReadLine)
        reply: _Reply = json.loads(bytes(client.readLine().data()))
        return reply

    def wait_idle(self) -> None:
        wait_until(lambda: self.host.phase == self.viewer.phase == "idle")

    def hangup(self) -> None:
        self.viewer.disconnect_session()
        self.wait_idle()

class MediaLifecycleTests(_ConnectionCase[Media]):
    media_type = Media

    def test_picture_restart_preserves_session_and_commits_after_frames(self) -> None:
        reports = set(error_dir().glob("*.txt"))
        self.connect()
        old_socket = self.viewer.socket
        picture = {"width": 1280, "height": 720, "fps": 60, "bitrate_kbps": 6500}
        self.viewer.configure(picture)
        wait_until(lambda: len(self.applied) == 2)
        self.assertEqual(self.applied[-1], picture)
        self.assertIs(self.viewer.socket, old_socket)
        self.assertEqual(len(self.host_media.starts), 2)
        self.hangup()
        new_reports = set(error_dir().glob("*.txt")) - reports
        self.assertFalse(
            new_reports,
            "\n".join(path.read_text(encoding="utf-8") for path in new_reports),
        )

    def test_host_is_marked_before_viewer_closes_and_restart_waits_for_host_worker(self) -> None:
        self.connect()
        original_stop = self.viewer_media.stop
        checked: list[bool] = []

        def stop_viewer() -> None:
            checked.append(self.host_media.expected_stop)
            original_stop()

        with patch.object(self.viewer_media, "stop", side_effect=stop_viewer):
            self.viewer.configure({"width": 1280, "height": 720, "fps": 120, "bitrate_kbps": 4000})
            wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        self.assertTrue(checked)
        self.assertTrue(all(checked))
        self.assertFalse(self.errors)

    def test_invalid_picture_does_not_stop_current_session(self) -> None:
        self.connect()
        self.viewer.configure({"width": 0})
        self.assertTrue(self.errors)
        self.assertEqual(self.viewer.phase, "active")
        self.assertEqual(len(self.host_media.starts), 1)

    def remote_close(self, final: bytes = b"") -> None:
        # Deliver RemoteHostClosedError before readyRead, as Qt can on Windows.
        self.host.server.pauseAccepting()
        self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)
        sock = self.viewer.socket
        assert sock is not None
        with (
            patch.object(sock, "bytesAvailable", return_value=len(final)),
            patch.object(sock, "readAll", return_value=QByteArray(final)),
        ):
            sock.errorOccurred.emit(QAbstractSocket.SocketError.RemoteHostClosedError)
            sock.disconnected.emit()
        wait_until(lambda: bool(self.errors))

    def test_remote_protocol_error_is_kept_when_peer_closes_immediately(self) -> None:
        self.remote_close(encode_session("error", message="远端编码器初始化失败"))
        self.assertIn("远端编码器初始化失败", self.errors)
        self.assertNotIn("对端已关闭会话连接", self.errors)

    def test_remote_host_closed_without_final_frame_keeps_generic_message(self) -> None:
        self.remote_close()
        self.assertIn("对端已关闭会话连接", self.errors)

    def test_busy_host_rejection_reaches_viewer(self) -> None:
        self.host.phase = "active"
        self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)
        wait_until(lambda: bool(self.errors))
        self.assertIn("设备正在使用中", self.errors)
        self.assertNotIn("对端已关闭会话连接", self.errors)

    def test_picture_applies_50_mbps_to_both_sides(self) -> None:
        self.connect()
        picture = {"width": 1920, "height": 1080, "fps": 90, "bitrate_kbps": 50000}
        self.viewer.configure(picture)
        wait_until(lambda: len(self.applied) == 2)
        self.assertEqual(self.applied[-1], picture)
        self.assertEqual(self.host_media.host_start(-1).bitrate_kbps, 50000)
        self.assertEqual(self.viewer_media.viewer_start(-1).stream_bitrate_kbps, 50000)
        self.assertFalse(self.errors)

    def test_delayed_idle_from_previous_pipeline_does_not_stop_current_media(self) -> None:
        self.connect()
        self.viewer_media.state_changed.emit("idle", "previous pipeline stopped")
        self.viewer.poll_after()
        self.assertEqual(self.viewer.phase, "active")
        self.assertFalse(self.errors)
        self.viewer_media.running = False
        self.viewer.poll_after()
        self.assertEqual(self.viewer.phase, "stopping")

    def test_failed_update_rolls_back_previous_picture(self) -> None:
        self.connect()
        original = self.applied[-1]
        self.host_media.fail_next = True
        self.viewer.configure({"width": 1280, "height": 720, "fps": 60, "bitrate_kbps": 6500})
        wait_until(lambda: len(self.applied) == 2)
        self.assertEqual(self.applied[-1], original)
        self.assertTrue(self.errors)
        self.assertEqual(self.host_media.host_start(-1).width, original["width"])

    def test_viewer_waits_for_bye_ack_but_host_stops_capture_immediately(self) -> None:
        self.connect(control=False)
        with patch.object(
            self.viewer_media,
            "expect_stop",
            wraps=self.viewer_media.expect_stop,
        ) as stop:
            self.viewer.disconnect_session()
            stop.assert_called_once_with(stop_media=False)
            self.assertFalse(self.viewer_media.stop_media)
            self.wait_idle()
            stop.assert_called_with()
            self.assertFalse(self.viewer_media.running)
        self.connect(control=False)
        with patch.object(
            self.host_media,
            "expect_stop",
            wraps=self.host_media.expect_stop,
        ) as stop:
            self.host.disconnect_session()
            stop.assert_called_once_with(stop_media=True)
            self.assertTrue(self.host_media.stop_media)
            self.wait_idle()

    def test_disconnect_releases_media_and_listener_accepts_next_connection(self) -> None:
        self.connect()
        self.viewer.disconnect_session()
        self.hangup()
        self.assertFalse(self.host_media.running)
        self.assertFalse(self.viewer_media.running)
        self.assertTrue(self.host.server.isListening())
        self.connect(control=False)

    def test_remote_failure_transmits_original_diagnostic_under_same_fault_id(self) -> None:
        self.connect()
        self.host_media.source_failure()
        self.wait_idle()
        self.assertEqual(self.viewer.fault_id, self.host_media.failure_id)
        reports = "\n".join(path.read_text(encoding="utf-8") for path in error_dir().glob("*.txt"))
        self.assertIn('"remote"', reports)
        self.assertIn("host source failure", reports)
        self.assertIn("host stderr", reports)

    def test_either_side_and_simultaneous_close_are_normal_and_reconnectable(self) -> None:
        reports = set(error_dir().glob("*.txt"))
        host_errors: list[str] = []
        self.host.error.connect(host_errors.append)
        for initiator in ("host", "viewer", "both"):
            self.connect()
            session_id = self.viewer_media.viewer_start(-1).session_token
            self.assertTrue(session_id)
            self.assertEqual(session_id, self.host_media.host_start(-1).session_token)
            if initiator in {"viewer", "both"}:
                self.viewer.disconnect_session()
            if initiator in {"host", "both"}:
                self.host.disconnect_session()
            # Late media errors during an acknowledged shutdown are expected.
            for connection, media in (
                (self.viewer, self.viewer_media),
                (self.host, self.host_media),
            ):
                if connection.phase == "stopping":
                    media.state_changed.emit("error", "closed")
            self.wait_idle()
            self.assertFalse(self.viewer_media.running or self.host_media.running)
        self.assertFalse(self.errors or host_errors)
        self.assertEqual(set(error_dir().glob("*.txt")), reports)

    def test_cancel_while_connecting_or_updating_does_not_restart_media(self) -> None:
        reports = set(error_dir().glob("*.txt"))
        self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)
        self.hangup()
        self.connect()
        self.viewer.configure({"width": 1280, "height": 720, "fps": 120, "bitrate_kbps": 6500})
        self.hangup()
        starts = len(self.host_media.starts)
        for _ in range(5):
            APP.processEvents()
        self.assertEqual(len(self.host_media.starts), starts)
        self.assertEqual(set(error_dir().glob("*.txt")), reports)
        self.assertFalse(self.errors)

class SignalingFailureTests(_ConnectionCase[Media]):
    media_type = Media

    def test_unexpected_socket_loss_is_reported_and_old_session_messages_are_ignored(self) -> None:
        self.connect()
        _deliver(self.viewer.socket, "bye", session="old-session")
        self.assertEqual(self.viewer.phase, "active")
        assert self.viewer.socket is not None
        self.viewer.socket.abort()
        self.wait_idle()
        self.assertTrue(self.viewer.fault_id or self.host.fault_id)

    def test_wrong_target_is_rejected_without_starting_media(self) -> None:
        self.viewer.connect_peer({**self.peer, "id": "wrong"}, ViewerSettings(), control=True)
        wait_until(lambda: bool(self.errors))
        self.assertFalse(self.host_media.starts)

    def test_busy_host_rejects_second_connection(self) -> None:
        self.connect()
        other = DesktopConnection(Media(), "other", HostSettings())
        errors: list[str] = []
        other.error.connect(errors.append)
        try:
            other.connect_peer(self.peer, ViewerSettings(), control=True)
            wait_until(lambda: bool(errors))
            self.assertEqual(len(self.host_media.starts), 1)
        finally:
            other.close()
            other.deleteLater()

    def test_fragmented_request_and_invalid_message_cleanup(self) -> None:
        sock = QTcpSocket()
        sock.connectToHost("127.0.0.1", self.peer["session_port"])
        wait_until(lambda: self.host.socket is not None)
        payload = (
            json.dumps({
                "proto": SESSION_PROTOCOL,
                "kind": "request",
                "id": "aaaaaaaa",
                "session": "bbbbbbbb",
                "target": "host",
                "control": False,
                "transport": "webrtc",
                "picture": {"width": 1280, "height": 720, "fps": 30, "bitrate_kbps": 4000},
            }).encode()
            + b"\n"
        )
        sock.write(payload[:18])
        for _ in range(5):
            APP.processEvents()
        self.assertFalse(self.host_media.starts)
        sock.write(payload[18:])
        wait_until(lambda: bool(self.host_media.starts))
        sock.write(b"not json\n")
        wait_until(lambda: self.host.phase == "idle")
        self.assertFalse(self.host_media.running)
        sock.abort()

    def test_srt_only_peer_is_rejected_before_media_starts(self) -> None:
        sock = QTcpSocket()
        sock.connectToHost("127.0.0.1", self.peer["session_port"])
        wait_until(lambda: self.host.socket is not None)
        sock.write(
            encode_session(
                "request",
                id="legacy",
                target="host",
                control=False,
                transport="srt",
                picture={"width": 1280, "height": 720, "fps": 30, "bitrate_kbps": 4000},
            ),
        )
        wait_until(lambda: self.host.phase == "idle" and sock.canReadLine())
        replies: list[_Reply] = [
            json.loads(line) for line in bytes(sock.readAll().data()).splitlines()
        ]
        reply = next(item for item in replies if item["kind"] == "error")
        assert "message" in reply
        self.assertIn("WebRTC", reply["message"])
        self.assertFalse(self.host_media.starts)
        sock.abort()

    def timeout_viewer(self) -> None:
        self.viewer.poll_after(60)
        self.wait_idle()

    def test_timeout_stops_both_sides(self) -> None:
        self.connect()
        self.timeout_viewer()
        self.assertTrue(any("超时" in error for error in self.errors))
        self.assertTrue(self.viewer.fault_id)
        self.assertEqual(self.host.fault_id, self.viewer.fault_id)

        text = "\n".join(path.read_text(encoding="utf-8") for path in error_dir().glob("*.txt"))
        self.assertIn(f'"source": "remote:{self.viewer.identity}"', text)

    def test_recovery_starts_a_new_fault_after_rollback(self) -> None:
        self.connect()
        self.host_media.fail_next = True
        picture = {"width": 1280, "height": 720, "fps": 30, "bitrate_kbps": 4000}
        self.viewer.configure(picture)
        wait_until(lambda: len(self.applied) == 2 and self.host.phase == "active")
        previous_reports = set(error_dir().glob("*.txt"))
        self.assertEqual(self.host.fault_id, "")
        self.assertEqual(self.viewer.fault_id, "")
        self.assertEqual(self.host.fault_source, "local")
        self.timeout_viewer()
        self.assertEqual(len(set(error_dir().glob("*.txt")) - previous_reports), 1)

    def test_failed_start_releases_both_sides(self) -> None:
        self.host_media.fail_next = True
        self.viewer.connect_peer(self.peer, ViewerSettings(), control=True)
        self.wait_idle()
        self.assertTrue(self.errors)
        self.assertFalse(self.host_media.running)

@dataclass
class _FrameSize:
    width: int
    height: int

@dataclass
class _Capture:
    backend: str = "dxgi"
    config: CaptureConfig = field(default_factory=CaptureConfig)
    gpu_enabled: bool = False

@dataclass
class _VideoTrack:
    kind: ClassVar[str] = "video"
    capture: _Capture | None
    updates: list[CaptureUpdate] = field(default_factory=list[CaptureUpdate])

    def request_update(self, picture: CaptureUpdate) -> Future[None]:
        self.updates.append(picture)
        success: Future[None] = Future()
        success.set_result(None)
        return success

class _AdaptiveHost(RtcSession):
    """Exercise the session's update path without opening a capture device or encoder."""

    def __init__(self) -> None:
        settings = HostSettings(fps=60, bitrate_kbps=10000)
        config = AppConfig(encode=VideoEncodeConfig(bitrate_kbps=settings.bitrate_kbps))
        super().__init__(SessionService(), config, settings)
        self.service.live_host = settings
        self._adaptation = VideoAdaptation(settings.fps, settings.bitrate_kbps)
        self._effective_fps = settings.fps
        self.encoder = InprocessEncoder(
            StreamInfo(width=settings.width, height=settings.height, framerate=settings.fps),
            config.encode,
        )
        self._encode_ahead = EncodeAhead(self.pc.addTransceiver("video").sender)

    def plan_adjustment(self, fps: float, kbps: int, reason: str) -> Callable[[], Awaitable[None]]:
        # The sampler schedules work against its current controller. Manual changes replace it.
        controller = self._adaptation
        return lambda: self._adjust_video(controller, fps, kbps, reason)

    @property
    def target_rate(self) -> tuple[float, int]:
        return self._adaptation.target_fps, self._adaptation.target_kbps

    @property
    def effective_rate(self) -> tuple[float, int]:
        return self._effective_fps, self.config.encode.bitrate_kbps

    def apply_limits(self, fps: float, kbps: int) -> None:
        assert self.encoder is not None
        self.encoder.stream.framerate = self._effective_fps = fps
        self.config.encode.bitrate_kbps = kbps

def _is_record(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)

class _ReportSettings(TypedDict):
    picture_preferences: dict[str, _Picture]

class _ReportSession(TypedDict):
    extra: dict[str, object]

class _PerformanceReport(TypedDict):
    session: _ReportSession
    stages: dict[str, dict[str, float]]
    settings: _ReportSettings | None

@dataclass
class _Pipeline:
    stats: SessionStats

def _benchmark(
    *,
    seconds: float,
    fps: int,
    decoder: str = "h264",
    bitrate: int = 12,
    updates: Sequence[Sequence[int]] = (),
) -> BenchmarkResult:
    return benchmark_remote(
        seconds=seconds,
        width=320,
        height=240,
        fps=fps,
        bitrate=bitrate,
        synthetic=True,
        warmup=0,
        display="cpu",
        decoder=decoder,
        updates=updates,
    )

class _RecoveryQueue(Protocol):
    last_output: float | None
    generation: int

class _ChannelOptions(TypedDict, total=False):
    maxPacketLifeTime: int | None
    maxRetransmits: int | None
    ordered: bool
    protocol: str
    negotiated: bool
    id: int | None

if __name__ == "__main__":
    unittest.main()
