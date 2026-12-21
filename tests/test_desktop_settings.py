import json
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from frontend.desktop import settings
from frontend.desktop.service import ViewerSettings, _host_config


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


if __name__ == "__main__":
    unittest.main()
