import asyncio
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtNetwork import QHostAddress, QNetworkProxy, QTcpServer
from PySide6.QtWidgets import QApplication

from backend.platform import Platform, detect
from backend.transport.webrtc.peer_connection import RtcSession
from frontend.desktop.access import DesktopTLS
from frontend.desktop.connection import DesktopConnection, saved_picture
from frontend.desktop.diagnostics import _runtime_imports, _synthetic_frame
from frontend.desktop.discovery import DiscoveryService
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings
from frontend.desktop.ui.settings_page import SettingsPage
from frontend.desktop.ui.stream_window import StreamWindow
from frontend.desktop.wire import encode_session
from scripts.benchmark_remote import isolated_identities
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock, PropertyMock, patch
from aiortc.rtcrtpreceiver import RemoteStreamTrack
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from backend.config.schema import AppConfig
from backend.control_channel.protocol import EventType, InputEvent
from backend.media.device.display import primary_display, virtual_desktop_region
from backend.media.video.capture.linux.pipewire import X11GrabCapture
from frontend.desktop.diagnostics import HEIGHT, WIDTH
from frontend.desktop.ui.preview import PreviewWidget
from frontend.desktop.ui.window import MainWindow

APP = QApplication.instance() or QApplication([])


class CaptureProcessTests(unittest.TestCase):
    def test_close_waits_after_kill_and_can_retry(self):
        from backend.input_capture.android.input_event_capture import InputEventCapture
        from backend.input_capture.linux.libinput_capture import LibinputCapture
        from backend.media.audio.capture.linux.pipewire_capture import PipeWireCapture

        for cls in (InputEventCapture, LibinputCapture, PipeWireCapture):
            with self.subTest(cls=cls):
                capture = cls()
                proc = capture._proc = Mock()
                timeout = subprocess.TimeoutExpired("capture", 3)
                proc.wait.side_effect = [timeout, timeout, 0]
                with self.assertRaises(subprocess.TimeoutExpired):
                    capture.close()
                self.assertIs(capture._proc, proc)
                self.assertEqual(
                    proc.method_calls,
                    [call.terminate(), call.wait(timeout=3), call.kill(), call.wait(timeout=3)],
                )
                capture.close()
                capture.close()
                self.assertIsNone(capture._proc)
                self.assertEqual(proc.terminate.call_count, 2)
                proc.kill.assert_called_once_with()


class LinuxViewerTests(unittest.TestCase):
    def test_fallback_display_is_enumerable(self):
        from backend.media.device.display import primary_display, virtual_desktop_region

        with patch("sys.platform", "linux"):
            (display,) = SessionService.displays()
            self.assertTrue(display.primary)
            self.assertEqual(primary_display(), display)
            self.assertEqual(virtual_desktop_region(), display.region)

    def setUp(self):
        self.enterContext(patch("backend.platform.detect_platform", return_value=Platform.LINUX))
        self.enterContext(
            patch.dict(
                os.environ,
                {"DISPLAY": "", "WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland"},
            )
        )
        detect.cache_clear()
        self.addCleanup(detect.cache_clear)
        self.service = SessionService()
        self.connection = DesktopConnection(self.service, "bbbbbbbb", HostSettings())
        self.addCleanup(self.connection.close)

    def test_headless_has_no_desktop_roles(self):
        with patch.dict(os.environ, DISPLAY="", WAYLAND_DISPLAY=""):
            self.assertEqual(detect().desktop_roles, ())

    def test_no_listener_or_local_host(self):
        self.service.start_host(HostSettings())
        self.assertFalse(self.service.running)
        self.assertFalse(self.service._inject_remote_input(None))
        self.assertFalse(self.connection.start(0))
        self.assertFalse(self.connection.server.isListening())
        discovery = DiscoveryService(instance_id="bbbbbbbb")
        discovery.set_connection(49321, False)
        msg = discovery._payload("announce")
        self.assertEqual(msg["roles"], ["viewer", "controller"])
        self.assertFalse(msg["session_port"] or msg["probe_only"])
        self.assertFalse(self.connection.start(0))
        self.assertFalse(self.service.capture_backends)
        self.connection.connect_peer({}, ViewerSettings(), True)
        self.assertIsNone(self.connection.socket)
        self.assertFalse({"soundcard", "sounddevice", "dxcam"} & _runtime_imports().keys())

    def test_native_x11_advertises_host_role(self):
        with (
            patch.dict(
                os.environ,
                {
                    "DISPLAY": ":0",
                    "WAYLAND_DISPLAY": "",
                    "XDG_SESSION_TYPE": "x11",
                    "QT_QPA_PLATFORM": "xcb",
                    "ELINK_SELF_TEST": "",
                },
            ),
            patch("backend.platform._linux_x11_host_session", return_value=True),
        ):
            detect.cache_clear()
            self.assertEqual(detect().desktop_roles, ("host", "viewer", "controller"))
            discovery = DiscoveryService(instance_id="bbbbbbbb")
            discovery.set_connection(49321, True)
            message = discovery._payload("announce")
            self.assertIn("host", message["roles"])
            self.assertTrue(message["probe_only"])
            detect.cache_clear()

    def test_xwayland_does_not_advertise_linux_host(self):
        with patch.dict(
            os.environ,
            {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland"},
        ):
            detect.cache_clear()
            self.assertEqual(detect().desktop_roles, ("viewer", "controller"))
            detect.cache_clear()

    def request_share(self, control=True, mode="control"):
        self.enterContext(patch("backend.platform.native_x11", return_value=True))
        self.enterContext(patch("backend.platform._linux_x11_host_session", return_value=True))
        conn = self.connection
        conn.role, conn.phase = "host", "connecting"
        conn.socket = Mock()
        self.addCleanup(setattr, conn, "socket", None)
        self.start = self.enterContext(patch.object(self.service, "start_host"))
        conn._tls = Mock(established=True, mode=mode)
        conn._message(
            dict(
                kind="request",
                target=conn.identity,
                session="cccccccc",
                id="aaaaaaaa",
                control=control,
                transport="webrtc",
                picture=saved_picture(ViewerSettings()),
            )
        )
        self.start.assert_called_once()
        self.assertEqual(conn.phase, "preparing")

    def test_view_grant_downgrades_once_and_watch_cannot_escalate(self):
        self.request_share(mode="view")
        conn = self.connection
        self.assertFalse(self.start.call_args.args[0].allow_inject)
        self.assertIs(json.loads(conn._tls.send.call_args.args[1])["control"], False)
        conn.phase = "active"
        conn._message(dict(kind="mode", control=True, session="cccccccc"))
        self.assertFalse(conn._control)

    def test_host_rejects_without_verified_session_scope(self):
        with self.assertRaisesRegex(ValueError, "无法验证主控端"):
            self.request_share(mode=None)
        self.start.assert_not_called()
        self.assertFalse(self.connection._share_allowed)

    def test_no_control_for_watch_request(self):
        self.request_share(False)
        self.assertFalse(self.start.call_args.args[0].allow_inject)

    def test_explicit_control_excludes_clipboard_and_gamepads(self):
        self.request_share()
        settings = self.start.call_args.args[0]
        self.assertTrue(settings.allow_inject)
        self.assertFalse(settings.clipboard_enabled or settings.gamepad_enabled)
        self.assertEqual(self.service.capture_backends, ("auto",))

    def test_sharing_keeps_portal_and_host_notices_until_exit(self):
        from frontend.desktop.ui.window import MainWindow

        window = MainWindow(auto_refresh=False)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.connection.close)
        self.addCleanup(window.discovery.stop)
        conn = window.connection
        window.host_page.allow_inject.setChecked(True)
        conn.role, conn.phase = "host", "portal"
        conn.changed.emit()
        self.assertIn("等待系统授权", window.notice_bar._message)
        self.assertFalse(hasattr(window, "_share_request"))
        self.assertFalse(hasattr(window, "stop_sharing"))
        conn.phase = "active"
        for conn._control, label in ((False, "仅观看"), (True, "允许控制")):
            conn.changed.emit()
            self.assertIn("正在共享桌面", window.notice_bar._message)
            self.assertIn(label, window.notice_bar._message)
        with (
            patch("frontend.desktop.ui.window.user_settings.save"),
            patch.object(conn, "disconnect", wraps=conn.disconnect) as disconnect,
        ):
            window.request_exit()
            disconnect.assert_called_once()
        self.assertEqual(conn.phase, "idle")

    def test_linux_controller_does_not_send_native_x11_scans(self):
        from PySide6.QtCore import Qt

        from frontend.desktop.ui.preview import PreviewWidget

        preview = PreviewWidget()
        self.addCleanup(preview.close)
        events = []
        preview.bind_input(lambda e: events.append(e) or True, lambda _: True)
        preview.captured = True
        for key in (
            Qt.Key.Key_A,
            Qt.Key.Key_Left,
            Qt.Key.Key_Control,
            Qt.Key.Key_Semicolon,
            Qt.Key.Key_Right,
            Qt.Key.Key_Insert,
            Qt.Key.Key_Delete,
            Qt.Key.Key_Exclam,
        ):
            event = Mock()
            event.key.return_value = key
            event.isAutoRepeat.return_value = False
            preview._key(event, True)
        self.assertEqual(
            [(e.key_code, e.scan_code) for e in events],
            [(65, 0), (37, 0), (17, 0), (186, 0), (39, 0), (45, 0), (46, 0), (49, 0)],
        )

    def test_watch_mode_preserves_live_decoder_and_session(self):
        live = ViewerSettings(control_enabled=True, decoder="hevc", session_token="transient")
        self.service._viewer_live = live
        defaults = ViewerSettings(control_enabled=True)
        with patch.object(self.service, "set_input_focus") as focus:
            self.service.set_control_enabled(False, defaults)
            focus.assert_called_once_with(False)
        self.assertEqual(self.service._viewer_live.decoder, "hevc")
        self.assertEqual(self.service._viewer_live.session_token, "transient")
        self.assertFalse(live.control_enabled or defaults.control_enabled)
        self.assertEqual(defaults.session_token, "")

    def test_remote_control_role_is_available_without_linux_hosting(self):
        settings = ViewerSettings(control_enabled=True)
        with patch("frontend.desktop.service.threading.Thread"):
            self.service.start_viewer(settings)
            live = self.service._viewer_live
            self.assertTrue(live.control_enabled)
            self.assertFalse(live.clipboard_enabled)
            self.service.set_control_enabled(True, live)
            self.assertTrue(live.control_enabled)
        page = SettingsPage(Path.cwd())
        self.assertFalse(page.check_update.isEnabled() or page.admin_row.toggle.isEnabled())
        page.deleteLater()

    def test_first_paint_then_continuous_video(self):
        stream = StreamWindow()
        self.addCleanup(stream.close)
        conn = self.connection
        conn.role, conn.phase = "viewer", "receiving"
        conn._viewer = ViewerSettings(control_enabled=True)
        conn._picture = saved_picture(conn._viewer)
        stream.apply_settings(conn._viewer)
        stream.set_input_available(True)
        stream.set_session_active(True)
        self.assertFalse(stream.volume_menu.menuAction().isEnabled())
        self.assertTrue(stream.mouse_menu.menuAction().isEnabled())
        self.assertTrue(stream.preview.control_enabled)
        self.assertIsNone(stream.preview._raw_mouse)
        self.assertEqual([a.data() for a in stream.display_choices.actions()], ["cpu"])
        stream.preview.frame_presented.connect(conn.frame_presented)
        self.service.frame_ready.connect(stream.set_frame)
        self.service.frame_ready.emit(_synthetic_frame(0))
        self.assertEqual(conn.phase, "receiving")
        stream.show()
        APP.processEvents()
        self.assertEqual(conn.phase, "active")
        self.assertEqual(stream.preview.actual_display_mode, "cpu")
        self.service.frame_ready.emit(_synthetic_frame(1))
        APP.processEvents()
        self.assertGreater(stream.preview.last_paint[0], 0)
        conn.disconnect()
        conn._tick()
        self.assertFalse(conn.busy)

    def test_linux_window_rechecks_availability_after_close(self):
        from frontend.desktop.ui.window import MainWindow

        window = MainWindow(auto_refresh=False)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.discovery.stop)
        self.addCleanup(window.connection.close)
        ds = window.discovery
        ds._running = True
        msg = dict(id="aaaaaaaa", name="test", session_port=40000)
        ds._remember(msg, "192.168.1.10")
        (peer,) = ds.peers()
        window.connection._peer = peer
        window._viewer_from_devices = True
        with (
            patch.object(ds, "_send_to_ports"),
            patch.object(window.connection, "connect_peer") as request,
        ):
            window._session_finished()
            window._connect_peer(peer, False)
            request.assert_not_called()
            ds._remember(msg, peer["ip"])
            window._connect_peer(peer, False)
            request.assert_called_once()

    def test_tls_watch_request_disconnect_and_reconnect_without_codec_extension(self):
        def wait(predicate):
            deadline = time.monotonic() + 2
            while not predicate():
                APP.processEvents()
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.002)

        server = QTcpServer()
        server.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.assertTrue(server.listen(QHostAddress.SpecialAddress.LocalHost, 0))
        self.addCleanup(server.close)
        peer = dict(
            id="aaaaaaaa", ip="127.0.0.1", session_port=server.serverPort(), desktop_tls=True
        )
        conn = self.connection
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        remote, conn.credentials = isolated_identities(root, peer["id"])
        self.enterContext(patch.object(self.service, "refresh_codecs"))
        start = self.enterContext(patch.object(self.service, "start_viewer"))
        running = self.enterContext(
            patch.object(SessionService, "running", new_callable=PropertyMock)
        )
        running.return_value = False
        for roles in ({}, {"roles": ["host"]}):
            conn.connect_peer({**peer, **roles}, ViewerSettings(control_enabled=True), False)
            wait(server.hasPendingConnections)
            sock = server.nextPendingConnection()
            tls = DesktopTLS(remote, server=True)
            buffer = bytearray()

            def read_line():
                buffer.extend(tls.receive(sock, bytes(sock.readAll())))
                return b"\n" in buffer

            wait(read_line)
            request = json.loads(buffer)
            buffer.clear()
            self.assertIs(request["control"], False)
            self.assertEqual(request["kind"], "request")
            self.assertEqual(conn._preferences["decoder"], "h264")
            route = dict(id=peer["id"], session=request["session"])
            running.return_value = True
            tls.send(
                sock,
                encode_session("ready", **route, picture=request["picture"], transport="webrtc"),
            )
            wait(lambda: conn.phase == "receiving")
            self.assertFalse(start.call_args.args[0].control_enabled)
            conn.frame_presented(_synthetic_frame(0))
            wait(read_line)
            self.assertEqual(json.loads(buffer)["kind"], "active")
            conn.set_control(True)
            self.assertFalse(conn._control)
            tls.send(sock, encode_session("bye", **route))
            wait(lambda: conn.phase == "stopping")
            running.return_value = False
            wait(lambda: not conn.busy)
            sock.close()

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux desktop media integration")
    def test_linux_authorized_watch_with_synthetic_capture_over_webrtc(self):
        from backend.media.video.capture.linux.pipewire import X11GrabCapture
        from frontend.desktop.diagnostics import HEIGHT, WIDTH

        self.enterContext(patch("backend.platform.native_x11", return_value=True))
        self.enterContext(patch("backend.platform._linux_x11_host_session", return_value=True))
        self.enterContext(
            patch("frontend.desktop.service._display_region", return_value=(0, 0, WIDTH, HEIGHT))
        )
        opened = self.enterContext(patch.object(X11GrabCapture, "open"))
        closed = self.enterContext(patch.object(X11GrabCapture, "close"))
        self.enterContext(
            patch.object(X11GrabCapture, "read", side_effect=lambda: _synthetic_frame(1))
        )
        host = self.connection
        self.assertTrue(host.server.listen(QHostAddress("127.0.0.1"), 0))
        viewer = DesktopConnection(SessionService(), "aaaaaaaa", HostSettings())
        self.addCleanup(viewer.close)
        errors, frames = [], []
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        host.credentials, viewer.credentials = isolated_identities(root, host.identity)
        host.error.connect(errors.append)
        viewer.error.connect(errors.append)
        viewer.service.frame_ready.connect(frames.append)
        viewer.service.frame_ready.connect(viewer.frame_presented)

        def wait(predicate):
            deadline = time.monotonic() + 20
            while not predicate():
                APP.processEvents()
                self.assertFalse(errors, errors)
                self.assertLess(time.monotonic(), deadline, (host.phase, viewer.phase))
                time.sleep(0.005)

        settings = ViewerSettings(
            stream_width=WIDTH,
            stream_height=HEIGHT,
            codec_preferences={
                host.identity: dict(codec="h264", encoder="libx264", decoder="h264")
            },
        )
        viewer.connect_peer(
            dict(
                id=host.identity,
                ip="127.0.0.1",
                session_port=host.server.serverPort(),
                desktop_tls=True,
            ),
            settings,
            True,
        )
        opened.assert_not_called()
        wait(lambda: host.phase == viewer.phase == "active" and len(frames) >= 3)
        self.assertFalse(
            host.service._host_live.allow_inject or viewer.service._viewer_live.control_enabled
        )
        self.assertEqual(viewer.capture_actual, "x11grab")
        self.assertFalse(viewer.service.set_input_focus(True))
        host.disconnect()
        wait(lambda: not host.busy and not viewer.busy)
        closed.assert_called_once()
        self.assertFalse(errors)

    def test_audio_is_drained_without_windows_playback(self):
        stop = threading.Event()
        samples = []

        async def recv():
            samples.append(1)
            if len(samples) == 3:
                stop.set()

        session = SimpleNamespace(service=SimpleNamespace(_stop=stop))
        with patch.dict(
            sys.modules, {"backend.media.audio.playback.windows.wasapi_playback": None}
        ):
            asyncio.run(RtcSession._consume(session, SimpleNamespace(kind="audio", recv=recv)))
        self.assertEqual(len(samples), 3)

    def test_share_approval_is_single_use_and_watch_cannot_escalate(self) -> None:
        token = self.request_share()
        conn = self.connection
        conn.answer_share(object(), "control")
        self.start.assert_not_called()
        conn.answer_share(token, "view")
        self.assertFalse(self.start.call_args.args[0].allow_inject)
        assert json.loads(self.share_socket.write.call_args.args[0])["control"] is False
        conn.answer_share(token, "control")
        self.start.assert_called_once()
        conn.phase = "active"
        conn.receive(kind="mode", control=True, session="cccccccc")
        self.assertFalse(conn.control_enabled)

    def test_host_rejects_request_or_late_consent(self) -> None:
        token = self.request_share()
        self.connection.elapse(26)
        with patch.object(self.connection, "_report"):
            self.connection.answer_share(token, "control")
        self.assertEqual(self.connection.phase, "stopping")
        self.start.assert_not_called()

    def test_share_prompt_defaults_to_deny_and_stop_button_disconnects(self) -> None:
        window = _SharingWindow(auto_refresh=False)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.connection.close)
        self.addCleanup(window.discovery.stop)
        conn = window.connection
        window.host_page.allow_inject.setChecked(True)
        with patch.object(conn, "socket", Mock()), patch.object(conn, "answer_share") as answer:
            conn.role, conn.phase = "host", "authorizing"
            for selected, choice in [(None, "deny"), ("仅观看", "view"), ("允许控制", "control")]:
                token = object()
                prompt = window.request_approval(token, control=True)
                default = prompt.defaultButton()
                assert default is not None
                self.assertEqual(default.text(), "拒绝")
                if selected:
                    next(b for b in prompt.buttons() if b.text() == selected).click()
                else:
                    prompt.close()
                answer.assert_called_with(token, choice)
                self.assertIsNone(window.pending_approval)
            prompt = window.request_approval(object(), control=False)
            self.assertNotIn("允许控制", [b.text() for b in prompt.buttons()])
            conn.phase = "active"
            conn.changed.emit()
            self.assertIsNone(window.pending_approval)
            self.assertEqual(answer.call_count, 3)
            self.assertFalse(window.stop_sharing.isHidden())
            with patch.object(conn, "disconnect_session") as disconnect:
                window.stop_sharing.click()
                disconnect.assert_called_once()
            conn.phase, conn.role = "idle", ""

    def test_legacy_watch_request_disconnect_and_reconnect(self) -> None:
        def wait(predicate: Callable[[], bool]) -> None:
            deadline = time.monotonic() + 2
            while not predicate():
                APP.processEvents()
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.002)

        server = QTcpServer()
        server.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.assertTrue(server.listen(QHostAddress.SpecialAddress.LocalHost, 0))
        self.addCleanup(server.close)
        peer = {"id": "aaaaaaaa", "ip": "127.0.0.1", "session_port": server.serverPort()}
        conn = self.connection
        self.enterContext(patch.object(self.service, "refresh_codecs"))
        start = self.enterContext(patch.object(self.service, "start_viewer"))
        running = self.enterContext(
            patch.object(SessionService, "running", new_callable=PropertyMock),
        )
        running.return_value = False
        for roles in ({}, {"roles": ["host"]}):
            conn.connect_peer(
                {**peer, **roles},
                ViewerSettings(control_enabled=True),
                control=False,
            )
            wait(server.hasPendingConnections)
            sock = server.nextPendingConnection()
            wait(sock.canReadLine)
            request = json.loads(bytes(sock.readLine().data()))
            assert request["control"] is False
            self.assertEqual(request["kind"], "request")
            self.assertEqual(conn.codec_preferences["decoder"], "h264")
            route = {"id": peer["id"], "session": request["session"]}
            running.return_value = True
            sock.write(
                encode_session("ready", **route, picture=request["picture"], transport="webrtc"),
            )
            wait(lambda: conn.phase == "receiving")
            self.assertFalse(start.call_args.args[0].control_enabled)
            conn.frame_presented(_synthetic_frame(0))
            wait(sock.canReadLine)
            self.assertEqual(json.loads(bytes(sock.readLine().data()))["kind"], "active")
            conn.set_control(enabled=True)
            self.assertFalse(conn.control_enabled)
            sock.write(encode_session("bye", **route))
            wait(lambda: conn.phase == "stopping")
            running.return_value = False
            wait(lambda: not conn.busy)
            sock.close()


class _ViewerService(SessionService):
    def accept_remote_motion(self) -> bool:
        return self._inject_remote_input(InputEvent(EventType.MOUSE_MOVE))

class _Discovery(DiscoveryService):
    def announcement(self) -> dict[str, object]:
        return self._payload("announce")

    def receive_announcement(self, message: dict[str, object], ip: str) -> None:
        self._running = True
        self._remember(message, ip)

class _Connection(DesktopConnection):
    def receive(self, **message: object) -> None:
        self._message(message)

    def begin_receiving(self, viewer: ViewerSettings) -> None:
        self.role, self.phase = "viewer", "receiving"
        self._viewer = viewer
        self._picture = saved_picture(viewer)

    def elapse(self, seconds: float) -> None:
        self._started -= seconds

    def disconnect_and_poll(self) -> None:
        self.disconnect_session()
        self._timer.timeout.emit()

class _SharingWindow(MainWindow):
    def request_approval(self, token: object, *, control: bool) -> QMessageBox:
        self.connection.approval_requested.emit(token, control)
        prompt = self.pending_approval
        assert prompt is not None
        return prompt

    @property
    def pending_approval(self) -> QMessageBox | None:
        return self._share_prompt

class _LinuxPreview(PreviewWidget):
    @property
    def has_raw_mouse(self) -> bool:
        return self._raw_mouse is not None

def _record_approvals(connection: DesktopConnection) -> list[tuple[object, bool]]:
    approvals: list[tuple[object, bool]] = []

    def record(*approval: *tuple[object, bool]) -> None:
        approvals.append(approval)

    connection.approval_requested.connect(record)
    return approvals

if __name__ == "__main__":
    unittest.main()
