import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, PropertyMock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWidgets import QApplication

from backend.config.schema import CaptureConfig
from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
from backend.input_injection.linux.portal_input import InjectionError, PortalInjector
from backend.input_injection.session import InputSession
from backend.media.video.capture.linux import portal
from backend.platform import Platform, PlatformInfo
from frontend.desktop.connection import DesktopConnection, saved_picture
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings
from scripts.benchmark_remote import isolated_identities
import select
import socket
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, Mock, PropertyMock, call, patch
from backend.input_injection.linux.portal_input import PortalInjector
from backend.input_injection.linux.xtest_inject import InjectionError
from backend.media.video.capture.linux import portal, portal_worker

APP = QApplication.instance() or QApplication([])


class PortalTests(unittest.TestCase):
    def test_separate_grant_and_media_errors(self):
        session = object.__new__(portal.PortalSession)
        session._proc = session._channel = Mock()
        session.size = None
        with patch.object(portal.select, "select", return_value=([1], [], [])):
            for code, expected in [(b"media", "PipeWire"), (b"denied", "未授予")]:
                session._channel.recv.return_value = code
                with self.assertRaisesRegex(portal.CaptureError, expected):
                    session.poll()

    def test_wayland_requires_real_socket_and_system_support(self):
        info = PlatformInfo(Platform.LINUX, "x86_64")
        with (
            patch.dict(
                os.environ,
                WAYLAND_DISPLAY="wayland-0",
                XDG_SESSION_TYPE="wayland",
                XDG_RUNTIME_DIR="/run/user/test",
                QT_QPA_PLATFORM="wayland",
                ELINK_SELF_TEST="",
            ),
            patch.object(Path, "is_socket", return_value=False) as socket,
            patch.object(portal, "probe", return_value="none") as probe,
        ):
            self.assertNotIn("host", info.desktop_roles)
            probe.assert_not_called()
            socket.return_value = True
            self.assertNotIn("host", info.desktop_roles)
            probe.return_value = "view"
            self.assertIn("host", info.desktop_roles)
            for env in (dict(ELINK_SELF_TEST="1"), dict(QT_QPA_PLATFORM="offscreen")):
                with patch.dict(os.environ, env):
                    self.assertNotIn("host", info.desktop_roles)

    def test_worker_does_not_load_bundled_libraries(self):
        with patch.dict(
            os.environ,
            LD_LIBRARY_PATH="bundle",
            LD_LIBRARY_PATH_ORIG="system",
            GI_TYPELIB_PATH="bundle",
            PYTHONPATH="bundle",
        ):
            env = portal._system_env()
            self.assertEqual(env["LD_LIBRARY_PATH"], "system")
            self.assertNotIn("GI_TYPELIB_PATH", env)
            self.assertNotIn("PYTHONPATH", env)

    def test_watch_cannot_create_injector(self):
        with self.assertRaises(InjectionError):
            PortalInjector(Mock(control=False, size=(4, 4)))

    def test_coordinate_wheel_focus_and_revoke(self):
        grant = Mock(control=True, size=(1920, 1080))
        injector = PortalInjector(grant)
        inputs = InputSession(injector.inject)
        inputs.receive(ControlCommand("input_focus", dict(active=True, epoch=1)))
        for kind, args in [
            (EventType.MOUSE_MOVE, dict(x=1919, y=1079)),
            (EventType.MOUSE_WHEEL, dict(delta=60)),
            (EventType.MOUSE_WHEEL, dict(delta=60)),
            (EventType.KEY, dict(key_code=65, pressed=True)),
        ]:
            self.assertTrue(inputs.receive(InputEvent(kind, extra={"epoch": 1}, **args)))
        inputs.release()
        injector.inject(
            InputEvent(EventType.MOUSE_MOVE, x=-5, y=8, extra={"coordinates": "relative"})
        )
        injector.inject(
            InputEvent(EventType.MOUSE_BUTTON, button=2, pressed=False, extra={"positioned": True})
        )
        self.assertEqual(
            grant.send_input.call_args_list,
            [
                call("position", 65535, 65535),
                call("wheel", 1, 0),
                call("key", 97, True),
                call("key", 97, False),
                call("motion", -5, 8),
                call("button", 0x111, False),
            ],
        )
        grant.control = False
        with self.assertRaises(InjectionError):
            injector.inject(InputEvent(EventType.KEY, key_code=65))

    def test_capture_can_restart_without_reusing_a_revoked_grant(self):
        grant = Mock(size=(64, 48), control=False)
        grant.frame.return_value = bytes(64 * 48 * 4)
        capture = portal.PortalCapture(grant, CaptureConfig())
        capture.open()
        self.assertEqual(capture.read().size, 64 * 48 * 4)
        self.assertEqual(capture.reconfigure(32, 24, 45).to_av().width, 32)
        with self.assertRaises(portal.CaptureError):
            capture.reconfigure(128, 96, 60)
        self.assertEqual(capture.config.fps, 45)
        capture.close()
        grant.close.assert_not_called()
        capture.open()
        grant.size = None
        with self.assertRaises(portal.CaptureError):
            capture.read()

    @unittest.skipUnless(sys.platform == "linux", "Linux memfd and SOCK_SEQPACKET required")
    def test_worker_ipc_static_frame_invalid_grant_eof_and_close(self):
        import socket

        def spawn(*args, pass_fds, **kwargs):
            self.assertEqual(args[0], [*portal.WORKER, "view", *map(str, pass_fds)])
            self.peer = socket.socket(fileno=os.dup(pass_fds[0]))
            self.addCleanup(self.peer.close)
            os.pwrite(pass_fds[1], bytes(64), 0)
            return Mock(poll=Mock(return_value=None))

        with patch.object(portal.subprocess, "Popen", side_effect=spawn):
            grant = portal.PortalSession(False)
            self.addCleanup(grant.close)
            self.assertFalse(grant.poll())
            for packet in (b"[4,4,true]", b"[4,8,false]", b"[4,4,0]"):
                self.peer.send(packet)
                with self.assertRaises(portal.CaptureError):
                    grant.poll()
            self.peer.send(b"[4,4,false]")
            self.assertTrue(grant.poll())
            self.peer.send(b"ok")
            pixels = grant.frame()
            self.assertEqual(self.peer.recv(64), b"frame")
            self.peer.send(b"same")
            self.assertIs(grant.frame(), pixels)
            self.peer.close()
            with self.assertRaises(portal.CaptureError):
                grant.frame()
            grant.close()
            grant.close()
            self.assertIsNone(grant.size)

    def test_worker_releases_stream_and_watches_before_first_frame(self) -> None:
        api = Mock()
        api.glib.IO_IN, api.glib.IO_HUP, api.glib.IO_ERR = 1, 2, 4
        api.glib.io_add_watch.return_value = 1
        api.glib.timeout_add.return_value = 2
        io_watch, timer = Mock(), Mock()
        context = api.glib.MainContext.default.return_value
        context.find_source_by_id.side_effect = {1: io_watch, 2: timer}.__getitem__
        session = Mock()
        session.get_streams.return_value.unpack.return_value = [(42, {"size": (64, 48)})]
        session.open_pipewire_remote.return_value = 11
        portal_api = api.xdp.Portal.new.return_value
        portal_api.create_screencast_session_finish.return_value = session
        channel = Mock(spec=socket.socket)
        with (
            patch.object(portal_worker, "_bindings", return_value=api),
            patch.object(portal_worker, "os") as worker_os,
        ):
            worker = portal_worker.Worker(channel, 10, control=False)

            def start_stream() -> None:
                worker.created(portal_api, object())
                worker.started(session, object())

            api.glib.MainLoop.return_value.run.side_effect = start_stream
            worker.run()
        timer.destroy.assert_called_once()
        io_watch.destroy.assert_called_once()
        pipeline = api.gst.parse_launch.return_value
        pipeline.get_bus.return_value.remove_signal_watch.assert_called_once()
        pipeline.set_state.assert_called_with(api.gst.State.NULL)
        worker_os.close.assert_called_once_with(11)
        session.close.assert_called_once()
        self.assertEqual(channel.send.call_args_list, [call(b"media")])


class PortalConnectionTests(unittest.TestCase):
    def setUp(self):
        info = PlatformInfo(Platform.LINUX, "x86_64")
        self.enterContext(patch.dict(os.environ, WAYLAND_DISPLAY="mock"))
        self.mode = self.enterContext(
            patch.object(
                PlatformInfo, "portal_mode", new_callable=PropertyMock, return_value="control"
            )
        )
        for module in ("connection", "service"):
            self.enterContext(patch(f"frontend.desktop.{module}.detect", return_value=info))
        self.factory = self.enterContext(patch.object(portal, "PortalSession"))
        self.grant = self.factory.return_value
        self.grant.poll.return_value = False
        self.grant.control = False
        self.host = DesktopConnection(SessionService(), "bbbbbbbb", HostSettings())
        self.addCleanup(self.host.close)

    def request(self, control=True):
        conn = self.host
        conn.role, conn.phase = "host", "connecting"
        conn.socket = Mock()
        self.addCleanup(setattr, conn, "socket", None)
        self.start = self.enterContext(patch.object(conn.service, "start_host"))
        self.enterContext(patch.object(conn, "_report"))
        conn._tls = Mock(established=True, mode="control")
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
        self.assertEqual(conn.phase, "portal")
        self.start.assert_not_called()

    def test_no_media_before_first_frame_and_permissions_downgrade(self):
        conn = self.host
        self.request()
        self.factory.assert_called_once_with(True)
        conn._tick()
        self.start.assert_not_called()
        self.grant.poll.return_value = True
        with patch.object(SessionService, "running", new_callable=PropertyMock, return_value=True):
            conn._tick()
        self.assertFalse(self.start.call_args.args[0].allow_inject)
        self.assertIs(self.start.call_args.kwargs["portal"], self.grant)
        self.assertIn(
            "mode", [json.loads(c.args[1])["kind"] for c in conn._tls.send.call_args_list]
        )
        conn.phase = "active"
        conn._message(dict(kind="mode", control=True))
        self.assertFalse(conn._control)
        self.grant.poll.side_effect = portal.CaptureError("revoked")
        conn._tick()
        self.grant.close.assert_called_once()
        self.assertEqual(conn.phase, "stopping")

    def test_only_screencast_available_and_cancel(self):
        self.mode.return_value = "view"
        self.request()
        self.factory.assert_called_once_with(False)
        self.host._message(dict(kind="bye"))
        self.grant.close.assert_called_once()
        self.start.assert_not_called()

    def test_timeout_does_not_restart_when_opening_portal(self):
        self.request(False)
        self.host._started -= 20
        self.factory.assert_called_once_with(False)
        self.host._started -= 6
        self.host._tick()
        self.grant.close.assert_called_once()
        self.start.assert_not_called()

    @unittest.skipUnless(sys.platform == "linux", "Linux WebRTC media integration")
    def test_synthetic_wayland_watch_over_webrtc(self):
        host = self.host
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
        self.grant.size = (640, 360)
        self.grant.frame.return_value = bytes(640 * 360 * 4)
        self.grant.poll.return_value = True

        def wait(predicate):
            deadline = time.monotonic() + 20
            while not predicate():
                APP.processEvents()
                self.assertFalse(errors, errors)
                self.assertLess(time.monotonic(), deadline, (host.phase, viewer.phase))
                time.sleep(0.01)

        settings = ViewerSettings(
            stream_width=640,
            stream_height=360,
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
        self.factory.assert_not_called()
        wait(lambda: host.phase == viewer.phase == "active" and len(frames) >= 3)
        self.assertEqual(viewer.capture_actual, "pipewire")
        self.assertFalse(
            host.service._host_live.allow_inject or viewer.service._viewer_live.control_enabled
        )
        self.assertFalse(viewer.service.set_input_focus(True))
        host.disconnect()
        wait(lambda: not host.busy and not viewer.busy)
        self.grant.close.assert_called_once()

    def _record_request(self, *approval: *tuple[object, bool]) -> None:
        self.approvals.append(approval)

    def _assert_grant_requested(self, *, control: bool) -> None:
        self.factory.assert_called_once_with(control=control)


class _Grant:
    def __init__(self, size: tuple[int, int] | None, *, control: bool) -> None:
        self.size = size
        self.control = control
        self.send_input = Mock()
        self.poll = Mock(return_value=True)
        self.frame = Mock()
        self.close = Mock()

class _Connection(DesktopConnection):
    """Drive the real signaling handlers with deterministic packets and elapsed time."""

    def receive(self, **message: object) -> None:
        self._message(message)

    def tick(self) -> None:
        self._tick()

    def elapse(self, seconds: float) -> None:
        self._started -= seconds

    @property
    def control_requested(self) -> bool:
        return self._control

if __name__ == "__main__":
    unittest.main()
