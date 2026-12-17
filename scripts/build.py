"""PyInstaller 构建：产出 ``dist/Elink/Elink.exe``（onedir）。

为什么用 onedir 而不是 onefile：

- 启动快（onefile 每次都要解压到临时目录，Qt 应用第一次启动要好几秒）；
- 升级只替换变化的文件；
- 出错时磁盘上的文件可以直接看，便于排障。

``--collect-submodules backend`` 是必须的：注册表按「模块路径字符串」动态
导入各平台后端，PyInstaller 的静态分析看不到这些引用。
"""

from __future__ import annotations

import importlib.metadata
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_NAME = "Elink"


def _venv_python() -> str:
    return sys.executable


def build_d3d11(directory: Path) -> Path:
    import hashlib
    import urllib.request

    directory = directory.resolve()
    directory.mkdir(parents=True, exist_ok=True)
    header = directory / "nvEncodeAPI.h"
    digest = "dbdaa8bcbc2b9325bd24bc68b36170a8432411518040e8d4c8421608cf217425"
    if not header.exists():
        url = "https://raw.githubusercontent.com/FFmpeg/nv-codec-headers/n12.1.14.0/include/ffnvcodec/nvEncodeAPI.h"
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise RuntimeError("Invalid NVENC SDK download")
        header.write_bytes(data)
    if hashlib.sha256(header.read_bytes()).hexdigest() != digest:
        raise RuntimeError("Unexpected nvEncodeAPI.h checksum")
    finder = Path(os.environ["ProgramFiles(x86)"]) / "Microsoft Visual Studio/Installer/vswhere.exe"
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
    env = Path(tools) / "VC/Auxiliary/Build/vcvars64.bat"
    source = ROOT / "backend/media/video/codec/d3d11_encoder.cpp"
    dll = directory / "elink_d3d11.dll"
    # Import the MSVC environment into this build only.
    variables = subprocess.check_output(
        f'call "{env}" >nul && set', shell=True, encoding="mbcs", errors="replace"
    )
    build_env = dict(
        line.split("=", 1)
        for line in variables.splitlines()
        if "=" in line and not line.startswith("=")
    )
    compiler = shutil.which(
        "cl.exe", path=next(v for k, v in build_env.items() if k.lower() == "path")
    )
    if not compiler:
        raise RuntimeError("MSVC x64 not found")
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


def build(dist_dir: Path | None = None, *, clean: bool = True, console: bool = False) -> Path:
    dist = (ROOT / (dist_dir or "dist")).resolve()
    output = dist / APP_NAME
    resources = ROOT / "frontend" / "desktop" / "resources"
    ffmpeg_dir = _ffmpeg_source() if os.name == "nt" else None
    qt_runtime = _find_qt_runtime_dlls() if os.name == "nt" else {}
    build_env = os.environ.copy()
    if os.name == "nt":
        windows = Path(build_env.get("SystemRoot", r"C:\Windows"))
        build_env["PATH"] = os.pathsep.join(
            str(path)
            for path in (
                Path(sys.executable).resolve().parent,
                windows / "System32",
                windows,
                windows / "System32" / "Wbem",
            )
        )
    if clean and output.exists():
        shutil.rmtree(output)

    args = [
        _venv_python(),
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

    print("PyInstaller:", " ".join(args))
    subprocess.run(args, cwd=ROOT, check=True, env=build_env)

    _place_qt_runtime_dlls(output, qt_runtime)
    _copy_extras(output)
    if ffmpeg_dir is not None:
        _copy_ffmpeg(ffmpeg_dir, output)
    _write_build_info(output)
    executable = output / (f"{APP_NAME}.exe" if os.name == "nt" else APP_NAME)
    print(executable)
    return executable


def _find_qt_runtime_dlls() -> dict[str, Path]:
    """Locate the unsuffixed ICU runtime required by the current QtCore build."""
    windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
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


def _ffmpeg_source() -> Path:
    configured = os.environ.get("ELINK_FFMPEG_DIR")
    found = shutil.which("ffmpeg")
    source = Path(configured).resolve() if configured else None
    if source is None and found:
        source = Path(found).resolve().parent
    if source is None or not (source / "ffmpeg.exe").is_file():
        raise RuntimeError("Set ELINK_FFMPEG_DIR to a real ffmpeg distribution bin directory")
    # Chocolatey shims are launchers and must never become the bundled dependency.
    if (source / "ffmpeg.exe").stat().st_size < 1024 * 1024:
        raise RuntimeError(
            "ffmpeg.exe is a launcher; set ELINK_FFMPEG_DIR to the actual distribution"
        )
    return source


def _copy_ffmpeg(source: Path, output: Path) -> None:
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
        raise RuntimeError("ffmpeg distribution is missing its license")
    for path in notices:
        shutil.copy2(path, target / path.name)


def _copy_extras(output: Path) -> None:
    """把用户可见的文档、移动端页面一并放进产物。"""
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
    from frontend.desktop import __version__

    versions: dict[str, str] = {}
    wanted = (
        "PySide6",
        "pyinstaller",
        "av",
        "aiortc",
        "aioice",
        "pylibsrtp",
        "pyOpenSSL",
        "cryptography",
        "soundcard",
        "sounddevice",
        "dxcam",
    )
    for name in wanted:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "未安装"

    try:
        from cryptography.hazmat.backends.openssl.backend import backend

        versions["cryptography_openssl"] = backend.openssl_version_text()
    except Exception as exc:
        versions["cryptography_openssl"] = f"不可用: {type(exc).__name__}: {exc}"

    info = {
        "elink": __version__,
        "python": sys.version,
        "platform": sys.platform,
        "packages": versions,
        "ffmpeg_bundled": (output / "ffmpeg" / "ffmpeg.exe").is_file(),
    }
    (output / "build-info.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, default=None)
    parser.add_argument("--console", action="store_true", help="保留控制台窗口（调试用）")
    build(parser.parse_args().dist_dir, console=parser.parse_args().console)
