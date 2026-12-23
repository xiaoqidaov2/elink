import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests._raises import raises

from frontend.desktop import settings
from frontend.desktop.service import ViewerSettings, _host_config
from types import SimpleNamespace
from backend.config.loader import merge_cli_overrides
from backend.config.schema import AppConfig, ConfigError
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings


class LegacyAccessSettingsTests(unittest.TestCase):
    def test_obsolete_access_switch_is_ignored_and_not_saved(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "desktop.json"
            self.enterContext(patch.object(settings, "settings_file", return_value=path))
            for value in (True, False, "true", 1):
                with self.subTest(value=value):
                    old = {"ui": {"free_control": value, "device_name": "工作电脑"}}
                    path.write_text(json.dumps(old), encoding="utf-8")
                    ui = settings.load_ui()
                    self.assertFalse(hasattr(ui, "free_control"))
                    self.assertTrue(settings.save(*settings.load(), ui))
                    saved = json.loads(path.read_text(encoding="utf-8"))["ui"]
                    self.assertNotIn("free_control", saved)
                    self.assertEqual(saved["device_name"], "工作电脑")


class DeviceNameSettingsTests(unittest.TestCase):
    def test_custom_name_round_trips_with_whitespace_trimmed(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(
                settings, "settings_file", return_value=Path(folder) / "config" / "desktop.json"
            ),
        ):
            host, viewer = settings.load()
            self.assertTrue(
                settings.save(host, viewer, settings.UiSettings(device_name="  工作电脑  "))
            )
            self.assertEqual(settings.load_ui().device_name, "工作电脑")

    def test_old_and_invalid_values_use_default_name(self):
        for values in (
            {},
            {"device_name": None},
            {"device_name": 9},
            {"device_name": "  "},
            {"device_name": "x" * 81},
        ):
            with (
                self.subTest(values=values),
                patch.object(settings, "_read", return_value={"ui": values}),
            ):
                self.assertEqual(settings.load_ui().device_name, "")
        self.assertEqual(settings.normalize_device_name("x" * 80), "x" * 80)

    def test_failed_replace_preserves_previous_settings(self) -> None:
        self.write_settings(ui={"device_name": "工作电脑"})
        host, viewer = settings.load()
        with patch.object(Path, "replace", side_effect=OSError("read only")):
            self.assertFalse(settings.save(host, viewer))
        self.assertEqual(settings.load_ui().device_name, "工作电脑")
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_invalid_scalars_do_not_replace_typed_defaults(self) -> None:
        self.write_settings(
            ui={"admin_startup": "false", "update_previews": 0},
            host={"width": True, "fps": 60, "allow_inject": False},
            viewer={"decoder": [], "stream_fps": 10**400, "mouse_sensitivity": "1.5"},
        )
        self.assertEqual(settings.load_ui(), settings.UiSettings())
        host, viewer = settings.load()
        self.assertEqual(host.width, HostSettings().width)
        self.assertEqual(host.fps, 60)
        self.assertFalse(host.allow_inject)
        self.assertEqual(viewer.decoder, ViewerSettings().decoder)
        self.assertEqual(viewer.stream_fps, ViewerSettings().stream_fps)
        self.assertEqual(viewer.mouse_sensitivity, 1.5)


class DevicePictureSettingsTests(unittest.TestCase):
    def test_session_fields_are_not_restored_or_persisted(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(
                settings, "settings_file", return_value=Path(folder) / "desktop.json"
            ) as path,
        ):
            transient = {"session_token": "temporary", "motion_port": 12345}
            path.return_value.write_text(json.dumps({"host": transient, "viewer": transient}))
            host, viewer = settings.load()
            for item in (host, viewer):
                self.assertEqual((item.session_token, item.motion_port), ("", 0))
                item.session_token, item.motion_port = "current", 23456
            self.assertTrue(settings.save(host, viewer))
            saved = json.loads(path.return_value.read_text(encoding="utf-8"))
            for role in ("host", "viewer"):
                self.assertTrue(transient.keys().isdisjoint(saved[role]))
            self.assertEqual(viewer.session_token, "current")

    def test_invalid_codec_does_not_partially_save_picture(self):
        viewer = ViewerSettings()
        original = settings.saved_picture(viewer)
        settings.remember_device_preferences(viewer, "a", original, {"codec": "h264"})
        with self.assertRaises(ValueError):
            settings.remember_device_preferences(
                viewer, "a", {**original, "fps": 90}, {"codec": "bad"}
            )
        self.assertEqual(viewer.picture_preferences, {"a": original})
        self.assertEqual(viewer.codec_preferences, {"a": {"codec": "h264"}})

    def test_malformed_gamepad_backend_falls_back(self):
        with patch.object(settings, "_read", return_value={"host": {"gamepad_backend": []}}):
            self.assertEqual(settings.load()[0].gamepad_backend, "vigem")

    def test_service_imports_keep_the_same_settings_types(self):
        from frontend.desktop.service import HostSettings

        self.assertIs(settings.HostSettings, HostSettings)
        self.assertIs(settings.ViewerSettings, ViewerSettings)

    def test_codec_modes_round_trip_independently_and_legacy_defaults_to_auto(self):
        preferences = {
            "device-a": {"codec": "h264", "encoder_device": "cpu", "decoder_device": "gpu"},
            "device-b": {"codec": "hevc", "encoder": "libx265", "decoder": "hevc"},
        }
        with (
            TemporaryDirectory() as folder,
            patch.object(
                settings, "settings_file", return_value=Path(folder) / "config" / "desktop.json"
            ),
        ):
            host, viewer = settings.load()
            picture = {"width": 1280, "height": 720, "fps": 60, "bitrate_kbps": 8000}
            for peer, preference in preferences.items():
                settings.remember_device_preferences(viewer, peer, picture, preference)
            self.assertTrue(settings.save(host, viewer))
            _, saved = settings.load()
            self.assertEqual(saved.codec_preferences, preferences)
            self.assertEqual(saved.picture_preferences["device-b"], picture)

    def test_device_capture_isolation_and_legacy_hevc_preferences(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(settings, "settings_file", return_value=Path(folder) / "desktop.json"),
        ):
            host, viewer = settings.load()
            host.capture_backend = "d3d11"
            viewer.capture_preferences = {"a": "wgc", "b": "dxgi", "c": "gdi", "": "auto", "d": []}
            viewer.decoder = "hevc_pyav"
            viewer.codec_preferences = {"a": {"codec": "hevc", "decoder": "hevc_pyav"}}
            self.assertTrue(settings.save(host, viewer))
            host, viewer = settings.load()
            self.assertEqual(host.capture_backend, "d3d11")
            self.assertEqual(viewer.capture_preferences, {"a": "wgc", "b": "dxgi"})
            self.assertEqual(viewer.decoder, "hevc")
            self.assertEqual(viewer.codec_preferences["a"]["decoder"], "hevc")

    def test_capture_backend_round_trips_and_reaches_host_config(self):
        with (
            TemporaryDirectory() as folder,
            patch.object(settings, "settings_file", return_value=Path(folder) / "desktop.json"),
            patch("frontend.desktop.service._display_region", return_value=None),
        ):
            host, viewer = settings.load()
            self.assertEqual(host.capture_backend, "auto")
            host.capture_backend = "dxgi"
            self.assertTrue(settings.save(host, viewer))
            saved = settings.load()[0]
            self.assertEqual(saved.capture_backend, "dxgi")
            self.assertEqual(_host_config(saved)[0].capture.backend, "dxgi")
            host.capture_backend = "wgc"
            self.assertTrue(settings.save(host, viewer))
            self.assertEqual(_host_config(settings.load()[0])[0].capture.backend, "wgc")

    def test_removed_capture_backends_migrate_to_auto(self):
        for value in ("gdi", "unknown", ["dxgi"], None):
            with (
                self.subTest(value=value),
                patch.object(
                    settings,
                    "_read",
                    return_value={
                        "host": {"capture_backend": value},
                    },
                ),
            ):
                self.assertEqual(settings.load()[0].capture_backend, "auto")

    def test_volume_migrates_legacy_mute(self):
        for raw, expected in (({"muted": True}, 0), ({"muted": True, "volume": 35}, 35), ({}, 100)):
            with patch.object(settings, "_read", return_value={"viewer": raw}):
                self.assertEqual(settings.load()[1].volume, expected)

    def test_devices_use_independent_picture_values(self):
        viewer = ViewerSettings()
        device_a = settings.for_device(viewer, "device-a")
        device_a.stream_width = 1280
        settings.remember_device_picture(viewer, "device-a", device_a)

        self.assertEqual(settings.for_device(viewer, "device-a").stream_width, 1280)
        self.assertEqual(settings.for_device(viewer, "device-b").stream_width, 1920)

    def test_invalid_device_picture_falls_back_to_defaults(self):
        with patch(
            "frontend.desktop.settings._read",
            return_value={
                "viewer": {
                    "picture_preferences": {
                        "device-a": {"width": 321, "height": 1080, "fps": 60, "bitrate_kbps": 4000}
                    }
                }
            },
        ):
            _host, viewer = settings.load()

        self.assertEqual(viewer.picture_preferences, {})
        self.assertEqual(settings.for_device(viewer, "device-a").stream_width, 1920)

    def test_bad_codec_does_not_partially_update_picture(self) -> None:
        viewer = ViewerSettings()
        picture = {"width": 1280, "height": 720, "fps": 60, "bitrate_kbps": 8000}
        with raises(ValueError, match="无效编解码选项"):
            settings.remember_device_preferences(viewer, "peer", picture, {"codec": "bad"})
        self.assertEqual(viewer.picture_preferences, {})
        self.assertEqual(viewer.codec_preferences, {})

    def test_malformed_preferences_do_not_discard_legacy_codec(self) -> None:
        """单个设备配置损坏时仍保留其他设备的旧格式偏好。"""
        raw: dict[str, object] = {
            "codec_preferences": {
                "legacy": {"decoder": "h264_pyav", "encoder": "auto"},
                "invalid": {"codec": "hevc", "decoder": "h264"},
                "malformed": False,
                "x" * 129: {"codec": "av1"},
            },
            "picture_preferences": None,
            "capture_preferences": ["dxgi"],
        }
        self.write_settings(viewer=raw)
        _, viewer = settings.load()
        saved = viewer
        self.assertEqual(saved.codec_preferences, {"legacy": {"codec": "h264", "decoder": "h264"}})
        self.assertEqual(saved.picture_preferences, {})
        self.assertEqual(saved.capture_preferences, {})


def _capture_backend(service: SessionService, host: HostSettings) -> str:
    # 让真实会话构建并校验推流配置，但不启动采集线程。
    platform = SimpleNamespace(desktop_roles=("host",), is_windows=True, portal_mode="none")
    with (
        patch("frontend.desktop.service.detect", return_value=platform),
        patch("frontend.desktop.service._display_region", return_value=None),
        patch("frontend.desktop.service.threading.Thread") as worker,
    ):
        service.start_host(host)
    worker.assert_called_once()
    config: AppConfig = worker.call_args.kwargs["args"][0]
    return config.capture.backend

class ConfigValueTests(unittest.TestCase):
    def test_invalid_section_and_cli_batch_leave_original_config_untouched(self) -> None:
        config = AppConfig()
        before = config.to_dict()
        with raises(ConfigError):
            config.override("capture", {"fps": 60, "region": [40]})
        self.assertEqual(config.to_dict(), before)
        with raises(ConfigError):
            merge_cli_overrides(config, {"capture.fps": 90, "mode": "send", "encode.gop": 0})
        self.assertEqual(config.to_dict(), before)
        result = merge_cli_overrides(
            config,
            {"capture.fps": 75, "mode": "send", "encode.gop": None},
        )
        self.assertIs(result, config)
        self.assertEqual((config.capture.fps, config.mode), (75, "send"))
        self.assertEqual(config.encode.gop, AppConfig().encode.gop)

    def test_numeric_fields_are_finite_and_boolean_is_not_a_number(self) -> None:
        for value in (True, "30", float("inf"), float("nan"), 10**400):
            with self.subTest(value=value), raises(ConfigError):
                AppConfig.from_dict({"capture": {"fps": value}})
        config = AppConfig.from_dict({"capture": {"fps": 60}})
        self.assertEqual(config.capture.fps, 60.0)
        self.assertIsInstance(config.capture.fps, float)

    def test_invalid_encode_rate_does_not_commit_other_overrides(self) -> None:
        config = AppConfig.from_dict({"encode": {"framerate": 24}})
        with raises(ConfigError, match=r"encode\.framerate"):
            merge_cli_overrides(config, {"capture.fps": 90, "encode.framerate": -1})
        self.assertEqual((config.capture.fps, config.encode.framerate), (30, 24))

    def test_region_is_detached_and_invalid_overrides_preserve_selection(self) -> None:
        bounds = [-1920, -200, 1919, 1079]
        config = AppConfig.from_dict({"capture": {"region": bounds}})
        bounds[0] = 0
        for invalid in ([1, 2, 3], [0, False, 16, 16], [0, 0, 16, 16.0], "1234"):
            with self.subTest(invalid=invalid), raises(ConfigError):
                config.override("capture.region", invalid)
            self.assertEqual(config.capture.region, (-1920, -200, 1919, 1079))
        config.override("capture.region", None)
        self.assertIsNone(config.capture.region)

class _SettingsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.path = Path(directory) / "config" / "desktop.json"
        self.enterContext(patch.object(settings, "settings_file", return_value=self.path))

    def write_settings(self, **sections: object) -> None:
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(sections), encoding="utf-8")

if __name__ == "__main__":
    unittest.main()
