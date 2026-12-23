"""Packaging must reject incomplete dependencies and abnormal process exits."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from packaging.markers import default_environment
from packaging.requirements import Requirement
from packaging.version import Version

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises

from backend.media.video.codec.probe import resolve_ffmpeg_path
from scripts.build import copy_ffmpeg, ffmpeg_source, build
from scripts.package_windows import run_self_test
import io
import tarfile
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from itertools import pairwise
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch
from packaging.requirements import InvalidRequirement, Requirement
from backend.platform import Platform, PlatformInfo
from frontend.desktop import __version__
from frontend.desktop.paths import resource_dir
from scripts import package_linux
from scripts.build import build, copy_ffmpeg, ffmpeg_source


class PackagingTests(unittest.TestCase):
    def test_suite_registration_includes_nested_tests_and_valid_skip_reasons(self):
        from scripts.check import suite_errors

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            name = "tests/nested/test_example.py"
            (root / name).parent.mkdir(parents=True)
            (root / name).touch()
            self.assertEqual(suite_errors(root, (name,), {name: "系统接口"}), [])
            self.assertEqual(suite_errors(root, (), {}), [f"未登记: {name}"])
            self.assertEqual(suite_errors(root, (name, name), {}), [f"重复登记: {name}"])
            self.assertIn("文件缺失: missing", suite_errors(root, (name, "missing"), {}))
            self.assertEqual(len(suite_errors(root, (name,), {name: " ", "other": "原因"})), 2)

    def test_installed_cryptography_matches_project_constraints(self):
        from importlib.metadata import PackageNotFoundError, version

        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        try:
            import tomllib

            data = tomllib.loads(project.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.fail(f"无法读取 pyproject.toml 中的依赖约束: {exc}")

        constraints = []
        environment = default_environment()
        for raw_requirement in data["project"].get("dependencies", []):
            try:
                requirement = Requirement(raw_requirement)
            except Exception as exc:
                self.fail(f"无法解析项目依赖约束 {raw_requirement!r}: {exc}")
            if requirement.name.lower().replace("_", "-") != "cryptography":
                continue
            if requirement.marker is None or requirement.marker.evaluate(environment):
                constraints.append(requirement.specifier)

        if not constraints:
            self.skipTest("当前平台的项目依赖未声明 cryptography 约束")
        try:
            installed = Version(version("cryptography"))
        except PackageNotFoundError:
            self.fail("项目约束要求安装 cryptography，但当前环境未安装")

        for specifier in constraints:
            if installed not in specifier:
                self.fail(
                    f"cryptography {installed} 不符合 pyproject.toml 约束 {specifier}; "
                    "请按项目依赖重新安装当前平台的依赖"
                )

    def test_update_helper_is_in_existing_collected_resources(self):
        from frontend.desktop.paths import resource_dir

        self.assertTrue((resource_dir() / "apply-update.ps1").is_file())
        source = (Path(__file__).resolve().parents[1] / "scripts/build.py").read_text(
            encoding="utf-8"
        )
        self.assertIn('f"{resources}{os.pathsep}frontend/desktop/resources"', source)

    def test_windows_runtime_imports_initialize_capture_before_audio(self):
        from backend.platform import Platform, PlatformInfo
        from frontend.desktop.diagnostics import _runtime_imports

        with patch(
            "frontend.desktop.diagnostics.detect",
            return_value=PlatformInfo(Platform.WINDOWS, "x86_64"),
        ):
            with patch("importlib.import_module") as load:
                report = _runtime_imports()
        imports = [call.args[0] for call in load.call_args_list]
        self.assertLess(imports.index("dxcam"), imports.index("soundcard"))
        self.assertIn("backend.media.video.capture.windows.wgc_capture", imports)
        self.assertIn("backend.media.video.codec.d3d11_encoder", imports)
        self.assertTrue(all(value == "ok" for value in report.values()))

    @unittest.skipUnless(sys.platform == "win32", "Windows bridge")
    def test_frozen_self_test_checks_bridge_exports_without_opening_hardware(self):
        from backend.media.video.codec import d3d11_encoder as bridge
        from frontend.desktop.diagnostics import _runtime_imports

        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(bridge, "load_bridge") as load,
            patch("importlib.import_module"),
        ):
            self.assertEqual(_runtime_imports()["elink_d3d11.dll"], "ok")
            load.assert_called_once_with()
            load.side_effect = OSError("missing bridge")
            with self.assertRaises(OSError):
                _runtime_imports()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.exe = self.root / "Elink.exe"
        self.ffmpeg = self.root / "ffmpeg" / "ffmpeg.exe"
        self.ffmpeg.parent.mkdir()
        self.ffmpeg.touch()

    def report(self, **changes):
        report = {
            "ok": True,
            "version": __version__,
            "frozen": True,
            "ffmpeg": {"path": str(self.ffmpeg), "has_libx264": True},
            "registry": {"module_import": "ok"},
            "ui": {"pages": 4, "grab_saved": True},
            "media": {"decoded_frames": 12, "lossless": True},
        }
        report.update(changes)
        (self.root / "self-test.json").write_text(json.dumps(report), encoding="utf-8")

    def process(self, returncode=0, **changes):
        def run(args, **kwargs):
            if "-protocols" in args:
                return subprocess.CompletedProcess(args, 0, "Input:\nsrt\nOutput:\nsrt", "")
            self.assertNotIn(str(self.ffmpeg.parent), kwargs["env"]["PATH"].split(os.pathsep))
            self.assertNotEqual(kwargs["env"]["PATH"], os.environ["PATH"])
            self.assertTrue(Path(kwargs["env"]["ELINK_DATA_DIR"]).is_dir())
            self.assertEqual(kwargs["cwd"], kwargs["env"]["ELINK_DATA_DIR"])
            self.report(**changes)
            return subprocess.CompletedProcess(args, returncode, "", "")

        return run

    def test_success_requires_bundled_dependency_and_isolation(self):
        with patch("scripts.package_windows.subprocess.run", side_effect=self.process()):
            report = run_self_test(self.exe)
        self.assertEqual(report["exit_code"], 0)
        self.assertTrue(report["system_ffmpeg_excluded"])

    def test_success_report_cannot_hide_crash(self):
        with patch("scripts.package_windows.subprocess.run", side_effect=self.process(-1073741819)):
            with self.assertRaisesRegex(RuntimeError, "-1073741819"):
                run_self_test(self.exe)

    def test_external_ffmpeg_report_rejected(self):
        with patch(
            "scripts.package_windows.subprocess.run",
            side_effect=self.process(
                ffmpeg={"path": "C:/external/ffmpeg.exe", "has_libx264": True}
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "bundled"):
                run_self_test(self.exe)

    def test_missing_dependency_rejected(self):
        self.ffmpeg.unlink()
        with self.assertRaisesRegex(RuntimeError, "missing"):
            run_self_test(self.exe)

    def test_runtime_ignores_old_path_only_when_frozen(self):
        with (
            patch.object(sys, "frozen", True, create=True),
            patch.object(sys, "platform", "win32"),
            patch.object(sys, "executable", str(self.exe)),
        ):
            self.assertEqual(resolve_ffmpeg_path("C:/old/ffmpeg.exe"), str(self.ffmpeg))
        self.assertEqual(resolve_ffmpeg_path("custom-ffmpeg"), "custom-ffmpeg")

    def test_launcher_rejected(self):
        with patch.dict(os.environ, {"ELINK_FFMPEG_DIR": str(self.ffmpeg.parent)}):
            with self.assertRaisesRegex(RuntimeError, "launcher"):
                ffmpeg_source()

    def test_bundle_includes_dlls_and_notices(self):
        source = self.root / "distribution" / "bin"
        source.mkdir(parents=True)
        (source / "ffmpeg.exe").touch()
        (source / "avcodec.dll").touch()
        (source.parent / "LICENSE").write_text("License", encoding="ascii")
        (source.parent / "README.txt").write_text("Build information", encoding="ascii")
        output = self.root / "output"
        copy_ffmpeg(source, output)
        for name in ("ffmpeg.exe", "avcodec.dll", "LICENSE", "README.txt"):
            self.assertTrue((output / "ffmpeg" / name).is_file())

    def test_bundle_requires_license(self):
        with self.assertRaisesRegex(RuntimeError, "license"):
            copy_ffmpeg(self.ffmpeg.parent, self.root / "output")

    @patch("scripts.build.build_d3d11", return_value=Path("elink_d3d11.dll"))
    def test_build_collects_pyav_native_dependencies(self, native):
        with (
            patch("scripts.build.ffmpeg_source", return_value=self.ffmpeg.parent),
            patch("scripts.build.subprocess.run") as run,
            patch("scripts.build.shutil.copy2"),
            patch("scripts.build._copy_extras"),
            patch("scripts.build.copy_ffmpeg"),
            patch("scripts.build._write_build_info"),
        ):
            build(self.root / "dist")
        args = run.call_args.args[0]
        if sys.platform == "win32":
            native.assert_called_once()
            self.assertIn("--add-binary", args)
        self.assertIn("av", args)
        for index, flag in enumerate(args):
            if flag == "--hidden-import":
                self.assertFalse(args[index + 1].startswith("--"))
        self.assertEqual("dxcam" in args, sys.platform == "win32")
        self.assertEqual("--icon" in args, sys.platform == "win32")
        for library in ("aiortc", "aioice", "pylibsrtp", "soundcard", "sounddevice"):
            self.assertIn(library, args)
        self.assertEqual(args[args.index("--collect-all") + 1], "av")

    def test_linux_package_rejects_wrong_host_before_build(self):
        from scripts import package_linux

        with patch("scripts.build.build") as build_app:
            for host, arch in [("win32", "AMD64"), ("linux", "aarch64")]:
                with (
                    patch.object(sys, "platform", host),
                    patch("platform.machine", return_value=arch),
                ):
                    with self.assertRaises(RuntimeError):
                        package_linux.package(self.root)
            build_app.assert_not_called()

    def _cryptography_constraints(self) -> list["SpecifierSet"]:
        project = Path(__file__).resolve().parents[1] / "pyproject.toml"
        try:
            data = tomllib.loads(project.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self.fail(f"无法读取 pyproject.toml 中的依赖约束: {exc}")

        constraints: list[SpecifierSet] = []
        for raw_requirement in data["project"].get("dependencies", []):
            try:
                requirement = Requirement(raw_requirement)
            except InvalidRequirement as exc:
                self.fail(f"无法解析项目依赖约束 {raw_requirement!r}: {exc}")
            if requirement.name.lower().replace("_", "-") != "cryptography":
                continue
            if requirement.marker is None or requirement.marker.evaluate():
                constraints.append(requirement.specifier)
        return constraints

    def test_success_report_cannot_hide_missing_screenshot_or_incomplete_media(self) -> None:
        for section, fields, reason in (
            ("registry", {"module_import": "broken"}, "后端"),
            ("ui", {"pages": 4, "grab_saved": False}, "截图"),
            ("ui", {"pages": 3, "grab_saved": True}, "页面"),
            ("media", {"decoded_frames": 12, "lossless": False}, "时间戳"),
            ("media", {"decoded_frames": 11, "lossless": True}, "12 帧"),
            ("media", {"decoded_frames": 13, "lossless": True}, "12 帧"),
            ("media", {"decoded_frames": 12.0, "lossless": True}, "12 帧"),
        ):
            with (
                self.subTest(section=section, fields=fields),
                patch("scripts.package_windows.subprocess.run", self.process(**{section: fields})),
                raises(RuntimeError, match=reason),
            ):
                run_self_test(self.exe)

    def test_linux_archive_rejects_path_traversal(self) -> None:
        archive_path = self.root / "malicious.tar"
        with tarfile.open(archive_path, "w") as archive:
            escape = tarfile.TarInfo("../escape.txt")
            escape_data = b"must not be extracted"
            escape.size = len(escape_data)
            archive.addfile(escape, fileobj=io.BytesIO(escape_data))
        destination = self.root / "portable"
        with (
            tarfile.open(archive_path) as archive,
            raises(tarfile.OutsideDestinationError),
        ):
            package_linux.extract_tar_safely(archive, destination)
        self.assertFalse((self.root / "escape.txt").exists())

    @unittest.skipIf(os.name == "nt", "POSIX symbolic links")
    def test_linux_archive_keeps_internal_links(self) -> None:
        source = self.root / "Elink"
        source.mkdir()
        (source / "module.so").write_bytes(b"shared library")
        (source / "alias.so").symlink_to("module.so")
        archive_path = self.root / "portable.tar"
        with tarfile.open(archive_path, "w") as archive:
            archive.add(source, arcname="Elink")
        destination = self.root / "portable"
        with tarfile.open(archive_path) as archive:
            package_linux.extract_tar_safely(archive, destination)
        alias = destination / "Elink" / "alias.so"
        self.assertTrue(alias.is_symlink())
        self.assertEqual(alias.read_bytes(), b"shared library")


@dataclass(slots=True)
class _ProcessResult:
    args: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""

if __name__ == "__main__":
    unittest.main()
