import asyncio
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PySide6.QtWidgets import QApplication
from PySide6.QtNetwork import QHostAddress, QNetworkProxy, QTcpServer
from backend.platform import Platform, detect
from backend.transport.webrtc.peer_connection import RtcSession
from frontend.desktop.connection import DesktopConnection, saved_picture
from frontend.desktop.diagnostics import _runtime_imports, _synthetic_frame
from frontend.desktop.discovery import DiscoveryService
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings
from frontend.desktop.wire import encode_session
from frontend.desktop.ui.stream_window import StreamWindow
from frontend.desktop.ui.settings_page import SettingsPage

APP = QApplication.instance() or QApplication([])


class LinuxViewerTests(unittest.TestCase):
    def test_fallback_display_is_enumerable(self):
        from backend.media.device.display import primary_display, virtual_desktop_region

        with patch('sys.platform', 'linux'):
            display, = SessionService.displays()
            self.assertTrue(display.primary)
            self.assertEqual(primary_display(), display)
            self.assertEqual(virtual_desktop_region(), display.region)

    def setUp(self):
        self.enterContext(patch('backend.platform.detect_platform', return_value=Platform.LINUX))
        detect.cache_clear()
        self.addCleanup(detect.cache_clear)
        self.service = SessionService()
        self.connection = DesktopConnection(self.service, 'bbbbbbbb', HostSettings())
        self.addCleanup(self.connection.close)

    def test_no_listener_or_local_host(self):
        self.assertFalse(self.connection.start(0))
        self.assertFalse(self.connection.server.isListening())
        discovery = DiscoveryService(instance_id='bbbbbbbb')
        discovery.set_connection(49321, False)
        msg = discovery._payload('announce')
        self.assertEqual(msg['roles'], ['viewer'])
        self.assertFalse(msg['session_port'] or msg['probe_only'])
        self.service.start_host(HostSettings())
        self.assertFalse(self.service.running)
        self.assertFalse(self.service.capture_backends)
        self.assertFalse(self.service._inject_remote_input(None))
        self.connection.connect_peer({}, ViewerSettings(), True)
        self.assertIsNone(self.connection.socket)
        self.assertFalse({'soundcard', 'sounddevice', 'dxcam'} & _runtime_imports().keys())

    def test_no_input_even_with_saved_preferences(self):
        settings = ViewerSettings(control_enabled=True)
        with patch('frontend.desktop.service.threading.Thread'):
            self.service.start_viewer(settings)
            live = self.service._viewer_live
            self.assertFalse(live.control_enabled or live.gamepad_enabled or live.clipboard_enabled)
            self.service.set_control_enabled(True, live)
            self.assertFalse(live.control_enabled)
        page = SettingsPage(Path.cwd())
        self.assertFalse(page.check_update.isEnabled() or page.admin_row.toggle.isEnabled())
        page.deleteLater()

    def test_first_paint_then_continuous_video(self):
        stream = StreamWindow()
        self.addCleanup(stream.close)
        conn = self.connection
        conn.role, conn.phase = 'viewer', 'receiving'
        conn._viewer = ViewerSettings(control_enabled=True)
        conn._picture = saved_picture(conn._viewer)
        stream.apply_settings(conn._viewer)
        stream.set_input_available(True)
        stream.set_session_active(True)
        self.assertFalse(stream.volume_menu.menuAction().isEnabled())
        self.assertFalse(stream.mouse_menu.menuAction().isEnabled())
        self.assertFalse(stream.preview.control_enabled)
        self.assertIsNone(stream.preview._raw_mouse)
        stream.preview.frame_presented.connect(conn.frame_presented)
        self.service.frame_ready.connect(stream.set_frame)
        self.service.frame_ready.emit(_synthetic_frame(0))
        self.assertEqual(conn.phase, 'receiving')
        stream.show()
        APP.processEvents()
        self.assertEqual(conn.phase, 'active')
        self.assertEqual(stream.preview.actual_display_mode, 'cpu')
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
        msg = dict(id='aaaaaaaa', name='test', session_port=40000)
        ds._remember(msg, '192.168.1.10')
        peer, = ds.peers()
        window.connection._peer = peer
        window._viewer_from_devices = True
        with patch.object(ds, '_send_to_ports'), patch.object(window.connection, 'connect_peer') as request:
            window._session_finished()
            window._connect_peer(peer, False)
            request.assert_not_called()
            ds._remember(msg, peer['ip'])
            window._connect_peer(peer, False)
            request.assert_called_once()

    def test_legacy_watch_request_disconnect_and_reconnect(self):
        def wait(predicate):
            deadline = time.monotonic() + 2
            while not predicate():
                APP.processEvents()
                self.assertLess(time.monotonic(), deadline)
                time.sleep(.002)

        server = QTcpServer()
        server.setProxy(QNetworkProxy(QNetworkProxy.ProxyType.NoProxy))
        self.assertTrue(server.listen(QHostAddress.SpecialAddress.LocalHost, 0))
        self.addCleanup(server.close)
        peer = dict(id='aaaaaaaa', ip='127.0.0.1', session_port=server.serverPort())
        conn = self.connection
        self.enterContext(patch.object(self.service, 'refresh_codecs'))
        start = self.enterContext(patch.object(self.service, 'start_viewer'))
        running = self.enterContext(patch.object(SessionService, 'running', new_callable=PropertyMock))
        running.return_value = False
        for roles in ({}, {'roles': ['host']}):
            conn.connect_peer({**peer, **roles}, ViewerSettings(control_enabled=True), False)
            wait(server.hasPendingConnections)
            sock = server.nextPendingConnection()
            wait(sock.canReadLine)
            request = json.loads(bytes(sock.readLine()))
            self.assertIs(request['control'], False)
            self.assertEqual(request['kind'], 'request')
            self.assertEqual(conn._preferences['decoder'], 'h264')
            route = dict(id=peer['id'], session=request['session'])
            running.return_value = True
            sock.write(encode_session('ready', **route, picture=request['picture'], transport='webrtc'))
            wait(lambda: conn.phase == 'receiving')
            self.assertFalse(start.call_args.args[0].control_enabled)
            conn.frame_presented(_synthetic_frame(0))
            wait(sock.canReadLine)
            self.assertEqual(json.loads(bytes(sock.readLine()))['kind'], 'active')
            conn.set_control(True)
            self.assertFalse(conn._control)
            sock.write(encode_session('bye', **route))
            wait(lambda: conn.phase == 'stopping')
            running.return_value = False
            wait(lambda: not conn.busy)
            sock.close()

    def test_audio_is_drained_without_windows_playback(self):
        stop = threading.Event()
        samples = []

        async def recv():
            samples.append(1)
            if len(samples) == 3:
                stop.set()

        session = SimpleNamespace(service=SimpleNamespace(_stop=stop))
        with patch.dict(sys.modules, {'backend.media.audio.playback.windows.wasapi_playback': None}):
            asyncio.run(RtcSession._consume(session, SimpleNamespace(kind='audio', recv=recv)))
        self.assertEqual(len(samples), 3)


if __name__ == '__main__':
    unittest.main()
