"""Build and verify Linux x86_64 desktop archives and Debian packages."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from frontend.desktop import __version__
from scripts.build import ROOT

CONFIG = ROOT / "packaging/linux"


def self_test(executable: Path) -> dict:
    helper = Path("backend/media/video/capture/linux/portal_worker.py")
    if (executable.parent / "_internal" / helper).read_bytes() != (ROOT / helper).read_bytes():
        raise RuntimeError("Wayland portal helper does not match the source")
    with tempfile.TemporaryDirectory(prefix="elink-test-") as data:
        report = Path(data) / "self-test.json"
        env = dict(os.environ, ELINK_DATA_DIR=data)
        env.pop("PYTHONPATH", None)
        result = subprocess.run(
            [str(executable.resolve()), "--self-test", str(report)], env=env, cwd=data, timeout=180
        )
        r = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
        if (
            result.returncode
            or not r.get("ok")
            or not r.get("frozen")
            or r["version"] != __version__
            or r["desktop_roles"] != ["viewer", "controller"]
            or r["registry"]["module_import"] != "ok"
            or r["ui"]["pages"] < 4
            or r["media"]["decoded_frames"] < 1
            or not r["ffmpeg"]["has_libx264"]
        ):
            raise RuntimeError(f"Linux self-test failed ({result.returncode}): {r.get('error', r)}")
        return dict(
            ok=True,
            frozen=True,
            exit_code=0,
            backend_import="ok",
            roles=r["desktop_roles"],
            ui_pages=r["ui"]["pages"],
            decoded_frames=r["media"]["decoded_frames"],
            ffmpeg=r["ffmpeg"]["version"],
            qt_platform=r["qt_platform"],
        )


def make_deb(folder: Path, target: Path, root: Path) -> None:
    control = root / "DEBIAN/control"
    desktop = root / "usr/share/applications/elink.desktop"
    icon = root / "usr/share/icons/hicolor/scalable/apps/elink.svg"
    for path in (control, desktop, icon):
        path.parent.mkdir(parents=True, exist_ok=True)
    control.write_text(
        f"""Package: elink
Version: {__version__}
Architecture: amd64
Maintainer: Elink <yuyuyu501@users.noreply.github.com>
Section: net
Priority: optional
Depends: libc6 (>= {platform.libc_ver()[1]}), ffmpeg, libgl1, libegl1, libxkbcommon-x11-0, libxcb-cursor0, libxcb-icccm4, libxcb-keysyms1, libxcb-image0, libxcb-render-util0, libxcb-xinerama0, libxcb-randr0, libxcb-shape0, libxcb-xkb1, libx11-xcb1, libxtst6, libwayland-client0, libpulse0, libportaudio2, libfontconfig1, libdbus-1-3
Suggests: python3-gi, gir1.2-xdp-1.0, gir1.2-gstreamer-1.0, gir1.2-gst-plugins-base-1.0, gstreamer1.0-pipewire, gstreamer1.0-plugins-base, xdg-desktop-portal
Description: Elink remote desktop client with optional X11 and Wayland sharing
""",
        encoding="utf-8",
    )
    desktop.write_text(
        (CONFIG / "elink.desktop").read_text(encoding="utf-8").replace("@VERSION@", __version__),
        encoding="utf-8",
    )
    subprocess.run(["desktop-file-validate", str(desktop)], check=True)
    shutil.copy2(CONFIG / "elink.svg", icon)
    shutil.copytree(folder, root / "opt/elink", symlinks=True)
    subprocess.run(
        ["dpkg-deb", "--root-owner-group", "-Zgzip", "--build", str(root), str(target)], check=True
    )


def package(dist_dir: Path | None = None, *, run_tests=True, portable_only=False) -> dict:
    if sys.platform != "linux" or platform.machine() != "x86_64":
        raise RuntimeError("Linux x86_64 required")
    for tool in ["ffmpeg"] if portable_only else ["ffmpeg", "dpkg-deb", "desktop-file-validate"]:
        if not shutil.which(tool):
            raise RuntimeError(f"Missing tool: {tool}")
    from scripts.build import build

    dist = (ROOT / (dist_dir or "dist")).resolve()
    if run_tests:
        subprocess.run([sys.executable, "-m", "scripts.check"], cwd=ROOT, check=True)
    folder = build(dist).parent
    out = dist / __version__
    out.mkdir(exist_ok=True)
    archive = out / f"Elink-{__version__}-linux-x64.tar.gz"
    deb = out / f"Elink-{__version__}-linux-amd64.deb"
    with tarfile.open(archive, "w:gz", compresslevel=6) as tar:
        tar.add(folder, arcname="Elink")
    assets = {"tar": archive}
    report = dict(
        app="Elink",
        version=__version__,
        platform="linux-x64",
        built_at=datetime.now(timezone.utc).isoformat(),
        commit=os.getenv("GITHUB_SHA"),
        run_id=os.getenv("GITHUB_RUN_ID"),
        run_attempt=os.getenv("GITHUB_RUN_ATTEMPT"),
    )
    with tempfile.TemporaryDirectory(dir=dist / "build") as tmp:
        work = Path(tmp)
        with tarfile.open(archive) as tar:
            tar.extractall(work / "portable", filter="data")
        report["self_test"] = self_test(work / "portable/Elink/Elink")
        if not portable_only:
            make_deb(folder, deb, work / "root")
            subprocess.run(["dpkg-deb", "-x", str(deb), str(work / "deb")], check=True)
            report["deb_test"] = self_test(work / "deb/opt/elink/Elink")
            assets["deb"] = deb
    hashes = {}
    for key, path in assets.items():
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        hashes[path.name] = digest
        report[key] = dict(name=path.name, sha256=digest, size=path.stat().st_size)
    (out / "SHA256SUMS.txt").write_text(
        "".join(f"{h}  {n}\n" for n, h in hashes.items()), encoding="ascii"
    )
    (out / "verification.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    summary = dict(report, hashes=hashes, package_dir=str(out))
    for directory in (out, dist):
        (directory / "package-summary.json").write_text(
            json.dumps(summary, indent=2), encoding="utf-8"
        )
    print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path)
    parser.add_argument("--skip-tests", action="store_true")
    parser.add_argument("--portable-only", action="store_true")
    options = parser.parse_args()
    package(options.dist_dir, run_tests=not options.skip_tests, portable_only=options.portable_only)
