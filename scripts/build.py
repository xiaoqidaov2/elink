# Copyright (c) 2026 Elink contributors
"""使用 PyInstaller 构建 Windows 和 Linux 的 onedir 程序目录.

为什么用 onedir 而不是 onefile：

- 启动快（onefile 每次都要解压到临时目录，Qt 应用第一次启动要好几秒）；
- 升级只替换变化的文件；
- 出错时磁盘上的文件可以直接看，便于排障。

``--collect-submodules backend`` 是必须的：注册表按「模块路径字符串」动态
导入各平台后端，PyInstaller 的静态分析看不到这些引用。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, TypeGuard

from backend.security.github_http import open_github
from frontend.desktop import __version__
from frontend.desktop.versions import MIN_UI_PAGES, SELF_TEST_FRAMES, package_versions
from scripts.release import checksum_lines, digest

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "Elink"


class _Options(argparse.Namespace):
    dist_dir: Path | None
    console: bool


class PackageAsset(TypedDict):
    """Record one built archive in a platform verification report."""

    name: str
    sha256: str
    size: int


def package_asset(path: Path) -> PackageAsset:
    """Inspect an archive once for both the verification report and checksum file.

    Returns:
        The release filename, SHA-256 digest and size in bytes.

    """
    return {"name": path.name, "sha256": digest(path), "size": path.stat().st_size}


def write_checksums(directory: Path, assets: Iterable[PackageAsset]) -> dict[str, str]:
    """Write the platform's ordered SHA256SUMS.txt manifest.

    Returns:
        The same filename-to-digest mapping for the package summary.

    """
    hashes = {item["name"]: item["sha256"] for item in assets}
    (directory / "SHA256SUMS.txt").write_text(
        "\n".join(checksum_lines(hashes)) + "\n",
        encoding="ascii",
    )
    return hashes


def write_summary(directory: Path, summary: Mapping[str, object], *, ensure_ascii: bool) -> None:
    """Publish the same summary in the version directory, its parent and the build log."""
    text = json.dumps(summary, ensure_ascii=ensure_ascii, indent=2)
    for folder in (directory, directory.parent):
        (folder / "package-summary.json").write_text(text, encoding="utf-8")
    sys.stdout.write(text + "\n")


def _is_json_object(value: object) -> TypeGuard[dict[str, object]]:
    # JSON decoders always produce string keys.
    return isinstance(value, dict)


def report_object(value: object) -> dict[str, object]:
    """Check a decoded self-test report or one of its nested sections.

    Returns:
        The original JSON object, including extra diagnostic fields.

    Raises:
        RuntimeError: If the report contains a non-object where a section is expected.

    """
    if not _is_json_object(value):
        message = "Expected an object in the self-test report"
        raise RuntimeError(message)
    return value


def self_test_counts(report: dict[str, object]) -> tuple[int, int]:
    """Require the frozen program to render and round-trip the entire test sequence.

    Returns:
        Validated UI page count and decoded frame count.

    Raises:
        RuntimeError: The version, backend, screenshot or media round trip failed.

    """
    backend = report_object(report.get("registry")).get("module_import")
    if report.get("version") != __version__ or backend != "ok":
        message = "产物自检失败：版本不符或后端导入失败"
        raise RuntimeError(message)
    ui = report_object(report.get("ui"))
    pages = ui.get("pages")
    if type(pages) is not int or pages < MIN_UI_PAGES or ui.get("grab_saved") is not True:
        message = "产物自检失败：界面页面不足或未保存截图"
        raise RuntimeError(message)
    media = report_object(report.get("media"))
    frames = media.get("decoded_frames")
    if type(frames) is not int or frames != SELF_TEST_FRAMES or media.get("lossless") is not True:
        message = f"产物自检失败：要求完整回读 {SELF_TEST_FRAMES} 帧并保留每个包的内容与时间戳"
        raise RuntimeError(message)
    return pages, frames


def _prepare_nvenc_header(header: Path) -> None:
    expected = "dbdaa8bcbc2b9325bd24bc68b36170a8432411518040e8d4c8421608cf217425"
    if not header.exists():
        url = (
            "https://raw.githubusercontent.com/FFmpeg/nv-codec-headers/"
            "n12.1.14.0/include/ffnvcodec/nvEncodeAPI.h"
        )
        with open_github(url, hosts=frozenset({"raw.githubusercontent.com"})) as response:
            data = response.read(1024 * 1024)
            if response.read(1):
                message = "Oversized NVENC SDK download"
                raise RuntimeError(message)
        if hashlib.sha256(data).hexdigest() != expected:
            message = "Invalid NVENC SDK download"
            raise RuntimeError(message)
        header.write_bytes(data)
    if digest(header) != expected:
        message = "Unexpected nvEncodeAPI.h checksum"
        raise RuntimeError(message)


def _msvc_environment() -> dict[str, str]:
    finder = Path(os.environ["PROGRAMFILES(X86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
    tools = subprocess.check_output(
        [
            str(finder),
            "-latest",
            "-products",
            "*",
            "-requires",
            "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
            "-property",
            "installationPath",
            "-utf8",
        ],
        encoding="utf-8",
    ).strip()
    installation = Path(tools)
    environment_dir = installation / "VC/Auxiliary/Build"
    if not installation.is_absolute() or not (environment_dir / "vcvars64.bat").is_file():
        message = "MSVC x64 setup script not found"
        raise RuntimeError(message)

    cmd = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/cmd.exe"
    # Keep the installation path out of cmd's parser, even if it contains shell metacharacters.
    variables = subprocess.run(
        [str(cmd), "/d", "/s", "/c", r"call .\vcvars64.bat >nul && set"],
        cwd=environment_dir,
        check=True,
        capture_output=True,
        encoding="mbcs",
        errors="replace",
    ).stdout
    build_env: dict[str, str] = {}
    for line in variables.splitlines():
        name, separator, value = line.partition("=")
        if name and separator:
            build_env[name.upper()] = value
    return build_env


def build_d3d11(directory: Path) -> Path:
    """Build the Windows x64 encoder bridge against a verified NVENC header.

    Returns:
        The compiled DLL path.

    Raises:
        RuntimeError: If the MSVC environment does not provide a compiler.

    """
    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    _prepare_nvenc_header(directory / "nvEncodeAPI.h")
    build_env = _msvc_environment()
    compiler = shutil.which("cl.exe", path=build_env["PATH"]) if "PATH" in build_env else None
    if not compiler:
        message = "MSVC x64 not found"
        raise RuntimeError(message)
    source = ROOT / "backend/media/video/codec/d3d11_encoder.cpp"
    dll = directory / "elink_d3d11.dll"
    subprocess.run(
        [
            compiler,
            "/nologo",
            "/O2",
            "/MT",
            "/EHsc",
            "/std:c++17",
            "/LD",
            "/I.",
            str(source),
            "/link",
            "/OUT:" + dll.name,
        ],
        cwd=directory,
        env=build_env,
        check=True,
    )
    return dll


def _pyinstaller_args(dist: Path, resources: Path, *, clean: bool, console: bool) -> list[str]:
    args = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--name",
        APP_NAME,
        "--onedir",
        "--distpath",
        str(dist),
        "--workpath",
        str(dist / "build"),
        "--specpath",
        str(dist),
        "--add-data",
        f"{resources}{os.pathsep}frontend/desktop/resources",
        "--collect-submodules",
        "backend",
        "--collect-submodules",
        "frontend",
        "--hidden-import",
        "PySide6.QtSvg",
        "--collect-all",
        "av",
        "--collect-all",
        "aiortc",
        "--collect-all",
        "aioice",
        "--collect-all",
        "pylibsrtp",
        "--collect-all",
        "soundcard",
        "--collect-all",
        "sounddevice",
        "--hidden-import",
        "PySide6.QtOpenGLWidgets",
        "--exclude-module",
        "pytest",
        "--exclude-module",
        "tests",
        "--exclude-module",
        "tkinter",
        "--exclude-module",
        "backend.media.video.capture.linux.portal_worker",
        str(ROOT / "main.py"),
    ]
    if clean:
        args.insert(3, "--clean")
    if sys.platform == "linux":
        folder = "backend/media/video/capture/linux"
        args[-1:-1] = ["--add-data", f"{ROOT / folder / 'portal_worker.py'}{os.pathsep}{folder}"]
    if os.name == "nt":
        dll = build_d3d11(dist / "build" / "d3d11")
        args[-1:-1] = [
            "--add-binary",
            f"{dll}{os.pathsep}backend/media/video/codec",
            "--collect-all",
            "dxcam",
            "--icon",
            str(resources / "elink.ico"),
        ]
    args.insert(3, "--console" if console else "--windowed")
    return args


def _prepare_windows_build(build_env: dict[str, str]) -> tuple[Path, dict[str, Path]] | None:
    if os.name != "nt":
        return None
    ffmpeg_dir = ffmpeg_source()
    qt_runtime = _find_qt_runtime_dlls()
    windows = Path(build_env.get("SYSTEMROOT", r"C:\Windows"))
    build_env["PATH"] = os.pathsep.join(
        str(path)
        for path in (
            Path(sys.executable).resolve().parent,
            windows / "System32",
            windows,
            windows / "System32" / "Wbem",
        )
    )
    return ffmpeg_dir, qt_runtime


def build(dist_dir: Path | None = None, *, clean: bool = True, console: bool = False) -> Path:
    """Freeze the application with the current interpreter and platform resources.

    Returns:
        The executable in the assembled application directory.

    """
    dist = (ROOT / (dist_dir or "dist")).resolve()
    output = dist / APP_NAME
    resources = ROOT / "frontend" / "desktop" / "resources"
    build_env = os.environ.copy()
    windows_runtime = _prepare_windows_build(build_env)
    if clean and output.exists():
        shutil.rmtree(output)

    args = _pyinstaller_args(dist, resources, clean=clean, console=console)
    sys.stdout.write(f"PyInstaller: {' '.join(args)}\n")
    subprocess.run(args, cwd=ROOT, check=True, env=build_env)

    _copy_extras(output)
    if windows_runtime is not None:
        ffmpeg_dir, qt_runtime = windows_runtime
        _place_qt_runtime_dlls(output, qt_runtime)
        copy_ffmpeg(ffmpeg_dir, output)
    _write_build_info(output)
    executable = output / (f"{APP_NAME}.exe" if os.name == "nt" else APP_NAME)
    sys.stdout.write(f"{executable}\n")
    return executable


def _find_qt_runtime_dlls() -> dict[str, Path]:
    """Locate the unsuffixed ICU runtime required by the current QtCore build.

    Returns:
        Runtime DLLs keyed by the filenames expected by Qt.

    """
    windows = Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
    candidates = [
        windows / "System32" / "icuuc.dll",
        Path(sys.executable).resolve().parent / "icuuc.dll",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return {"icuuc.dll": candidate.resolve()}
    return {}


def _place_qt_runtime_dlls(output: Path, sources: dict[str, Path]) -> None:
    """Keep Qt's non-system runtime DLLs beside the Qt binaries that load them."""
    if not sources:
        return
    target = output / "_internal" / "PySide6"
    target.mkdir(parents=True, exist_ok=True)
    for name, source in sources.items():
        if source.is_file():
            destination = target / name
            shutil.copyfile(source, destination)
            destination.chmod(0o666)
        root_copy = output / "_internal" / name
        if root_copy.exists() and root_copy.resolve() != (target / name).resolve():
            root_copy.chmod(0o666)
            root_copy.unlink()


def ffmpeg_source() -> Path:
    """Resolve the Windows FFmpeg distribution to bundle.

    Returns:
        The directory containing the real executable.

    Raises:
        RuntimeError: If no distribution is found or only a launcher is available.

    """
    configured = os.environ.get("ELINK_FFMPEG_DIR")
    source = Path(configured).resolve() if configured else None
    if source is None and (found := shutil.which("ffmpeg")):
        source = Path(found).resolve().parent
    if source is None or not (source / "ffmpeg.exe").is_file():
        message = "Set ELINK_FFMPEG_DIR to a real ffmpeg distribution bin directory"
        raise RuntimeError(message)
    # Chocolatey shims are launchers and must never become the bundled dependency.
    if (source / "ffmpeg.exe").stat().st_size < 1024 * 1024:
        message = "ffmpeg.exe is a launcher; set ELINK_FFMPEG_DIR to the actual distribution"
        raise RuntimeError(message)
    return source


def copy_ffmpeg(source: Path, output: Path) -> None:
    """Bundle the FFmpeg executable, sibling libraries and distribution notices.

    Raises:
        RuntimeError: If the distribution lacks a license.

    """
    target = output / "ffmpeg"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source / "ffmpeg.exe", target / "ffmpeg.exe")
    for dll in source.glob("*.dll"):
        shutil.copy2(dll, target / dll.name)
    notices = [
        path
        for folder in (source, source.parent)
        for path in folder.iterdir()
        if path.is_file() and path.name.lower().startswith(("license", "copying", "readme"))
    ]
    if not any(path.name.lower().startswith(("license", "copying")) for path in notices):
        message = "ffmpeg distribution is missing its license"
        raise RuntimeError(message)
    for path in notices:
        shutil.copy2(path, target / path.name)


def _copy_extras(output: Path) -> None:
    """把用户可见的文档、移动端页面一并放进产物."""
    for name in ("README.md", "THIRD_PARTY_NOTICES.md"):
        source = ROOT / name
        if source.is_file():
            shutil.copy2(source, output / name)
    licenses = ROOT / "licenses"
    if licenses.is_dir():
        shutil.copytree(licenses, output / "licenses", dirs_exist_ok=True)
    assets = ROOT / "assets"
    if assets.is_dir():
        shutil.copytree(assets, output / "assets", dirs_exist_ok=True)
    mobile = ROOT / "frontend" / "mobile"
    if mobile.is_dir():
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "__init__.py")
        shutil.copytree(mobile, output / "web" / "mobile", dirs_exist_ok=True, ignore=ignore)
        shutil.copytree(
            ROOT / "frontend" / "shared",
            output / "web" / "shared",
            dirs_exist_ok=True,
            ignore=ignore,
        )


def _write_build_info(output: Path) -> None:
    info = {
        "elink": __version__,
        "python": sys.version,
        "platform": sys.platform,
        "packages": package_versions(),
        "ffmpeg_bundled": (output / "ffmpeg" / "ffmpeg.exe").is_file(),
    }
    (output / "build-info.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, default=None)
    parser.add_argument("--console", action="store_true", help="保留控制台窗口（调试用）")
    options = parser.parse_args(namespace=_Options())
    build(options.dist_dir, console=options.console)
