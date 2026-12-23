# Copyright (c) 2026 Elink contributors
"""Build and verify Linux x86_64 desktop archives and Debian packages."""

import argparse
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

from frontend.desktop import __version__
from scripts import build
from scripts.build import ROOT, report_object

CONFIG = ROOT / "packaging/linux"


class _Options(argparse.Namespace):
    dist_dir: Path | None
    skip_tests: bool
    portable_only: bool


class SelfTest(TypedDict):
    """Verification fields shared by the portable and installed Linux checks."""

    ok: bool
    frozen: bool
    exit_code: int
    backend_import: str
    roles: list[str]
    ui_pages: int
    grab_saved: bool
    decoded_frames: int
    lossless: bool
    ffmpeg: str
    qt_platform: str


def extract_tar_safely(archive: tarfile.TarFile, destination: Path) -> None:
    """Confine extraction to staging while preserving PyInstaller's internal links."""
    archive.extractall(destination, filter="data")


def _test_failure(report: dict[str, object], exit_code: int) -> RuntimeError:
    message = f"Linux self-test failed ({exit_code}): {report.get('error', report)}"
    return RuntimeError(message)


def _verified_roles(report: dict[str, object], exit_code: int) -> list[str]:
    roles = ["viewer", "controller"]
    if (
        exit_code
        or report.get("ok") is not True
        or report.get("frozen") is not True
        or report.get("desktop_roles") != roles
    ):
        raise _test_failure(report, exit_code)
    return roles


def _test_result(report: dict[str, object], exit_code: int) -> SelfTest:
    roles = _verified_roles(report, exit_code)
    pages, frames = build.self_test_counts(report)
    ffmpeg = report_object(report.get("ffmpeg"))
    version = ffmpeg.get("version")
    qt_platform = report.get("qt_platform")
    if (
        ffmpeg.get("has_libx264") is not True
        or not isinstance(version, str)
        or not isinstance(qt_platform, str)
    ):
        raise _test_failure(report, exit_code)
    return {
        "ok": True,
        "frozen": True,
        "exit_code": exit_code,
        "backend_import": "ok",
        "roles": roles,
        "ui_pages": pages,
        "grab_saved": True,
        "decoded_frames": frames,
        "lossless": True,
        "ffmpeg": version,
        "qt_platform": qt_platform,
    }


def self_test(executable: Path) -> SelfTest:
    """Run the relocated or installed Linux executable with isolated data.

    Returns:
        The verified runtime, UI and media results.

    Raises:
        RuntimeError: If the bundled portal helper differs from its source.

    """
    helper = Path("backend/media/video/capture/linux/portal_worker.py")
    if (executable.parent / "_internal" / helper).read_bytes() != (ROOT / helper).read_bytes():
        message = "Wayland portal helper does not match the source"
        raise RuntimeError(message)
    with tempfile.TemporaryDirectory(prefix="elink-test-") as data:
        report = Path(data) / "self-test.json"
        env = dict(os.environ, ELINK_DATA_DIR=data)
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [str(executable.resolve()), "--self-test", str(report)],
            env=env,
            cwd=data,
            timeout=180,
            check=False,
        )
        decoded: object = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
        return _test_result(report_object(decoded), result.returncode)


def _required_tool(name: str) -> str:
    executable = shutil.which(name)
    if not executable:
        message = f"Missing tool: {name}"
        raise RuntimeError(message)
    return str(Path(executable).resolve())


def make_deb(folder: Path, target: Path, root: Path, *, validator: str, dpkg: str) -> None:
    """Validate the desktop entry and build a Debian package preserving internal links."""
    control = root / "DEBIAN/control"
    desktop = root / "usr/share/applications/elink.desktop"
    icon = root / "usr/share/icons/hicolor/scalable/apps/elink.svg"
    for path in (control, desktop, icon):
        path.parent.mkdir(parents=True, exist_ok=True)
    dependencies = (
        f"libc6 (>= {platform.libc_ver()[1]}), ffmpeg, libgl1, libegl1, libxkbcommon-x11-0, "
        "libxcb-cursor0, libxcb-icccm4, libxcb-keysyms1, libxcb-image0, libxcb-render-util0, "
        "libxcb-xinerama0, libxcb-randr0, libxcb-shape0, libxcb-xkb1, libx11-xcb1, libxtst6, "
        "libwayland-client0, libpulse0, libportaudio2, libfontconfig1, libdbus-1-3"
    )
    suggests = (
        "python3-gi, gir1.2-xdp-1.0, gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, "
        "gstreamer1.0-pipewire, gstreamer1.0-plugins-base, xdg-desktop-portal"
    )
    control.write_text(
        f"""Package: elink
Version: {__version__}
Architecture: amd64
Maintainer: Elink <yuyuyu501@users.noreply.github.com>
Section: net
Priority: optional
Depends: {dependencies}
Suggests: {suggests}
Description: Elink remote desktop client with optional X11 and Wayland sharing
""",
        encoding="utf-8",
    )
    desktop.write_text(
        (CONFIG / "elink.desktop").read_text(encoding="utf-8").replace("@VERSION@", __version__),
        encoding="utf-8",
    )
    subprocess.run([validator, str(desktop)], check=True)
    shutil.copy2(CONFIG / "elink.svg", icon)
    shutil.copytree(folder, root / "opt/elink", symlinks=True)
    subprocess.run(
        [dpkg, "--root-owner-group", "-Zgzip", "--build", str(root), str(target)],
        check=True,
    )


def package(
    dist_dir: Path | None = None,
    *,
    run_tests: bool = True,
    portable_only: bool = False,
) -> dict[str, object]:
    """Build Linux packages and test them after extraction.

    Returns:
        The package summary including verification results and checksums.

    Raises:
        RuntimeError: If the host or installed tools cannot build the requested formats.

    """
    if sys.platform != "linux" or platform.machine() != "x86_64":
        message = "Linux x86_64 required"
        raise RuntimeError(message)
    _required_tool("ffmpeg")
    deb_tools = (
        None
        if portable_only
        else (
            _required_tool("desktop-file-validate"),
            _required_tool("dpkg-deb"),
        )
    )

    dist = (ROOT / (dist_dir or "dist")).resolve()
    if run_tests:
        subprocess.run([sys.executable, "-m", "scripts.check"], cwd=ROOT, check=True)
    folder = build.build(dist).parent
    out = dist / __version__
    out.mkdir(exist_ok=True)
    archive = out / f"Elink-{__version__}-linux-x64.tar.gz"
    deb = out / f"Elink-{__version__}-linux-amd64.deb"
    with tarfile.open(archive, "w:gz", compresslevel=6) as tar:
        tar.add(folder, arcname="Elink")
    assets = {"tar": archive}
    report: dict[str, object] = {
        "app": build.APP_NAME,
        "version": __version__,
        "platform": "linux-x64",
        "built_at": datetime.now(UTC).isoformat(),
        "commit": os.getenv("GITHUB_SHA"),
        "run_id": os.getenv("GITHUB_RUN_ID"),
        "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
    }
    with tempfile.TemporaryDirectory(dir=dist / "build") as tmp:
        work = Path(tmp)
        with tarfile.open(archive) as tar:
            extract_tar_safely(tar, work / "portable")
        report["self_test"] = self_test(work / "portable/Elink/Elink")
        if deb_tools is not None:
            validator, dpkg = deb_tools
            make_deb(folder, deb, work / "root", validator=validator, dpkg=dpkg)
            subprocess.run([dpkg, "-x", str(deb), str(work / "deb")], check=True)
            report["deb_test"] = self_test(work / "deb/opt/elink/Elink")
            assets["deb"] = deb
    records = {key: build.package_asset(path) for key, path in assets.items()}
    report.update(records)
    hashes = build.write_checksums(out, records.values())
    (out / "verification.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    summary = {**report, "hashes": hashes, "package_dir": str(out)}
    build.write_summary(out, summary, ensure_ascii=True)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path)
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--portable-only", action="store_true")
    options = parser.parse_args(namespace=_Options())
    package(options.dist_dir, run_tests=not options.skip_tests, portable_only=options.portable_only)
