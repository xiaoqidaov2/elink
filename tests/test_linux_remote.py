import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises

from backend.bootstrap import build_capture
from backend.config.schema import AppConfig
from backend.control_channel.protocol import EventType, InputEvent
from backend.input_injection.linux.xtest_inject import (
    _MOUSE_BUTTON,
    InjectionError,
    XTestInjector,
    _absolute_position,
    _key_sym,
)
from backend.media.device.display import _list_x11_displays
from backend.media.video.capture.linux.pipewire import CaptureError, X11GrabCapture
from backend.media.video.codec.probe import resolve_ffmpeg_path
from backend.platform import Platform
from frontend.desktop.service import SessionService
from io import BytesIO
from unittest.mock import Mock, PropertyMock, call, patch
from backend.input_injection.linux.xtest_inject import InjectionError, XTestInjector, key_sym
from backend.media.device.display import list_x11_displays
from backend.platform import Platform, PlatformInfo


class LinuxRemoteTests(unittest.TestCase):
    def test_x11_host_probe_uses_resolved_ffmpeg(self):
        from backend.platform import _linux_x11_host_session

        with (
            patch("backend.input_injection.linux.xtest_inject.XTestInjector"),
            patch(
                "backend.media.video.codec.probe.resolve_ffmpeg_path",
                return_value="/venv/bin/ffmpeg",
            ),
            patch("subprocess.run") as run,
        ):
            run.return_value = Mock(returncode=0, stdout=b"D x11grab")
            self.assertTrue(_linux_x11_host_session.__wrapped__())
            self.assertEqual(run.call_args.args[0][0], "/venv/bin/ffmpeg")
            run.return_value.stdout = b""
            self.assertFalse(_linux_x11_host_session.__wrapped__())

    def test_linux_venv_ffmpeg_only_when_default_missing_from_path(self):
        with (
            patch.object(sys, "platform", "linux"),
            patch.object(sys, "prefix", "/venv"),
            patch("shutil.which") as which,
        ):
            self.assertEqual(resolve_ffmpeg_path("/custom/ffmpeg"), "/custom/ffmpeg")
            which.assert_not_called()
            which.return_value = "/usr/bin/ffmpeg"
            self.assertEqual(resolve_ffmpeg_path(), "ffmpeg")
            which.assert_called_once_with("ffmpeg")
            which.side_effect = [None, "/venv/bin/ffmpeg", None, None]
            self.assertEqual(resolve_ffmpeg_path(), "/venv/bin/ffmpeg")
            which.assert_called_with("ffmpeg", path=str(Path("/venv") / "bin"))
            self.assertEqual(resolve_ffmpeg_path(), "ffmpeg")

    def test_xtest_releases_held_keys_and_buttons_on_close(self):
        injector = XTestInjector(region=(0, 0, 640, 480))
        injector._display, injector._x11, injector._xtst = 1, Mock(), Mock()
        injector._x11.XKeysymToKeycode.return_value = 38
        injector.inject(InputEvent(EventType.KEY, key_code=65, pressed=True))
        injector.inject(InputEvent(EventType.MOUSE_BUTTON, button=2, pressed=True))
        injector._xtst.XTestFakeMotionEvent.return_value = 0
        with self.assertRaises(InjectionError):
            injector.inject(InputEvent(EventType.MOUSE_MOVE, x=1, y=2))
        injector.close()
        injector.close()
        injector._xtst.XTestFakeKeyEvent.assert_called_with(1, 38, 0, 0)
        injector._xtst.XTestFakeButtonEvent.assert_called_with(1, 3, 0, 0)
        injector._x11.XCloseDisplay.assert_called_once_with(1)

    def test_x11_failed_switch_keeps_working_capture(self):
        capture = X11GrabCapture((0, 0, 640, 480))
        original = capture._proc = Mock()
        with (
            patch.object(X11GrabCapture, "open"),
            patch.object(X11GrabCapture, "read", side_effect=CaptureError("EOF")),
        ):
            with self.assertRaises(CaptureError):
                capture.reconfigure(320, 240, 45)
        self.assertIs(capture._proc, original)
        self.assertEqual(capture.config.fps, 30)
        original.terminate.assert_not_called()
        capture.close()
        original.stdout.close.assert_called_once()

    def test_x11_short_reads_and_eof(self):
        from io import BytesIO

        capture = X11GrabCapture((0, 0, 2, 2))
        capture._proc = Mock(stdout=BytesIO(bytes(23)))
        capture._frame_bytes, capture._width, capture._height = 16, 2, 2
        with patch("select.select", return_value=([1], [], [])):
            self.assertEqual(capture.read().size, 16)
            with self.assertRaises(CaptureError):
                capture.read()
        capture.close()

    def test_failed_xtest_open_is_not_cached(self):
        from types import SimpleNamespace

        info = SimpleNamespace(platform=Platform.LINUX, desktop_roles=("host",))
        service = SessionService()
        with (
            patch("frontend.desktop.service.detect", return_value=info),
            patch.object(service, "_input_failure"),
            patch.object(XTestInjector, "open", side_effect=InjectionError("unavailable")),
        ):
            self.assertFalse(service._ensure_remote_injector())
            self.assertIsNone(service._injector)

    def test_build_capture_selects_x11_backend_with_session_config(self):
        config = AppConfig(mode="send")
        config.capture.backend = "auto"
        config.capture.fps = 45
        config.capture.region = (100, 40, 1280, 720)
        config.encode.ffmpeg_path = "/usr/bin/ffmpeg"
        with (
            patch("backend.bootstrap.os.name", "posix"),
            patch("backend.bootstrap.sys.platform", "linux"),
        ):
            capture = build_capture(config)
        self.assertEqual(capture.backend, "x11grab")
        self.assertEqual(capture.region, (100, 40, 1280, 720))
        self.assertEqual(capture.config.fps, 45)
        self.assertEqual(capture.config.backend, "x11grab")
        self.assertEqual(capture.ffmpeg_path, "/usr/bin/ffmpeg")

    def test_key_translation_handles_common_and_extended_keys(self):
        self.assertEqual(_key_sym(ord("A")), ord("a"))
        self.assertEqual(_key_sym(ord("7")), ord("7"))
        self.assertEqual(_key_sym(0x70), 0xFFBE)  # F1
        self.assertEqual(_key_sym(0x25), 0xFF51)  # Left
        self.assertEqual(_key_sym(0x0D), 0xFF0D)  # Return

    def test_mouse_coordinates_map_to_selected_monitor_and_clamp(self):
        region = (100, 50, 1280, 720)
        self.assertEqual(
            _absolute_position(0, 0, "normalized", region, (0, 0), (1920, 1080)), (100, 50)
        )
        self.assertEqual(
            _absolute_position(65535, 65535, "normalized", region, (0, 0), (1920, 1080)),
            (1379, 769),
        )
        self.assertEqual(
            _absolute_position(4, -3, "relative", region, (20, 30), (1920, 1080)), (24, 27)
        )
        self.assertEqual(
            _absolute_position(9999, 9999, "pixels", region, (0, 0), (640, 480)), (639, 479)
        )

    def test_capture_and_injector_refuse_wayland(self):
        with patch.dict(
            os.environ,
            {"DISPLAY": ":0", "WAYLAND_DISPLAY": "wayland-0", "XDG_SESSION_TYPE": "wayland"},
        ):
            with self.assertRaises(CaptureError):
                X11GrabCapture().open()
            with self.assertRaises(InjectionError):
                XTestInjector().open()

    def test_protocol_mouse_buttons_map_to_x11_button_numbers(self):
        self.assertEqual(_MOUSE_BUTTON, {1: 1, 2: 3, 3: 2})

    def test_linux_host_uses_x_test_injector_and_opens_it_before_injection(self):
        from types import SimpleNamespace

        service = SessionService()
        service._capture_region = (0, 0, 1280, 720)
        info = SimpleNamespace(
            platform=Platform.LINUX, desktop_roles=("host", "viewer", "controller")
        )
        with (
            patch("frontend.desktop.service.detect", return_value=info),
            patch("backend.input_injection.linux.xtest_inject.XTestInjector") as injector_type,
        ):
            injector_type.return_value.inject.return_value = True
            self.assertTrue(
                service._inject_remote_input(InputEvent(EventType.MOUSE_MOVE, x=1, y=2))
            )
            injector_type.assert_called_once_with(region=(0, 0, 1280, 720))
            injector_type.return_value.open.assert_called_once_with()
            injector_type.return_value.inject.assert_called_once()
            self.assertEqual(service.stats.injected_events, 1)
        service._finish()

    def test_xrandr_outputs_are_enumerated_primary_first(self):
        output = """Screen 0: minimum 1 x 1, current 3840 x 1080
DP-1 connected 1920x1080+1920+0 (normal)
eDP-1 connected primary 1920x1080+0+0 (normal)
"""
        completed = type("Result", (), {"stdout": output})()
        with (
            patch.dict(os.environ, {"DISPLAY": ":0", "WAYLAND_DISPLAY": ""}),
            patch("shutil.which", return_value="/usr/bin/xrandr"),
            patch("subprocess.run", return_value=completed),
        ):
            displays = _list_x11_displays()
        self.assertEqual(
            [(item.name, item.region, item.primary) for item in displays],
            [
                ("eDP-1", (0, 0, 1920, 1080), True),
                ("DP-1", (1920, 0, 1920, 1080), False),
            ],
        )

    def _open_xtest(
        self,
        region: tuple[int, int, int, int] = (0, 0, 640, 480),
        screen: tuple[int, int] = (640, 480),
    ) -> tuple[XTestInjector, Mock, Mock]:
        x11, xtst = Mock(), Mock()
        x11.XOpenDisplay.return_value = 1
        x11.XDisplayWidth.return_value, x11.XDisplayHeight.return_value = screen
        x11.XKeysymToKeycode.return_value = 38
        with (
            patch.dict(os.environ, {"DISPLAY": ":0"}),
            patch("backend.input_injection.linux.xtest_inject.native_x11", return_value=True),
            patch("ctypes.util.find_library", side_effect=["X11", "Xtst"]),
            patch("ctypes.CDLL", side_effect=[x11, xtst]),
        ):
            injector = self.enterContext(XTestInjector(region=region))
        return injector, x11, xtst

    def _open_x11(self, *sources: BytesIO) -> X11GrabCapture:
        self.enterContext(patch.dict(os.environ, {"DISPLAY": ":0"}))
        self.enterContext(
            patch("backend.media.video.capture.linux.pipewire.native_x11", return_value=True),
        )
        self.enterContext(patch("shutil.which", return_value="/usr/bin/ffmpeg"))
        self.enterContext(patch("select.select", return_value=([1], [], [])))
        processes = [Mock(stdout=source, stderr=None, stdin=None) for source in sources]
        self.enterContext(patch("subprocess.Popen", side_effect=processes))
        return self.enterContext(X11GrabCapture((0, 0, 4, 2)))

    def _linux_host(self, *roles: str) -> _LinuxHost:
        info = PlatformInfo(Platform.LINUX, "x86_64")
        self.enterContext(patch("frontend.desktop.service.detect", return_value=info))
        self.enterContext(
            patch.object(
                PlatformInfo,
                "desktop_roles",
                new_callable=PropertyMock,
                return_value=roles,
            ),
        )
        service = _LinuxHost()
        self.addCleanup(service.end_session)
        return service


class _LinuxHost(SessionService):
    def open_input(self) -> bool:
        return self._ensure_remote_injector()

    @property
    def has_input_device(self) -> bool:
        return self._injector is not None

    def move_pointer(self, region: tuple[int, int, int, int]) -> bool:
        self._capture_region = region
        return self._inject_remote_input(InputEvent(EventType.MOUSE_MOVE, x=1, y=2))

    def end_session(self) -> None:
        self._finish()

if __name__ == "__main__":
    unittest.main()
