# Copyright (c) 2026 Elink contributors
"""Windows 打包：构建 → 产物自检 → 便携 ZIP →（可选）Inno Setup 安装包.

自检用**打包后的 exe**跑 ``--self-test``：只有产物自己能证明 Qt 插件、
图标资源、ffmpeg 通路都在位。自检不通过就直接失败，绝不产出「看起来能装、
装完打不开」的安装包。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from frontend.desktop import __version__
from scripts import build
from scripts.build import APP_NAME, ROOT, report_object
from scripts.release import digest as sha256

# Windows runners may default to cp1252, which cannot represent the build log.
for stream in (sys.stdout, sys.stderr):
    if isinstance(stream, io.TextIOWrapper):
        stream.reconfigure(encoding="utf-8", errors="replace")

ISCC_CANDIDATES = [
    Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
    / "Inno Setup 6"
    / "ISCC.exe",
    Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")) / "Inno Setup 6" / "ISCC.exe",
]
if os.environ.get("ELINK_ISCC"):
    ISCC_CANDIDATES.insert(0, Path(os.environ["ELINK_ISCC"]))


class _Options(argparse.Namespace):
    dist_dir: Path | None
    no_installer: bool
    skip_tests: bool


def _run_isolated(
    executable: Path,
    report_path: Path,
    timeout: float,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    windows = Path(env.get("SYSTEMROOT", r"C:\Windows"))
    env["PATH"] = os.pathsep.join(str(windows / part) for part in ("System32", "", "System32/Wbem"))
    if env.get("CI") or env.get("ELINK_SELFTEST_HEADLESS") == "1":
        # GitHub Actions 的 Windows runner 没有交互式桌面；真实 windows 平台插件
        # 在服务会话里无法初始化。CI 下强制 offscreen，只验证页面/媒体/后端。
        env["ELINK_SELFTEST_HEADLESS"] = "1"
    try:
        with tempfile.TemporaryDirectory(prefix="elink-selftest-") as data:
            env["ELINK_DATA_DIR"] = data
            return subprocess.run(
                [str(executable), "--self-test", str(report_path)],
                timeout=timeout,
                capture_output=True,
                text=True,
                check=False,
                env=env,
                cwd=data,
            )
    except subprocess.TimeoutExpired as exc:
        message = f"产物自检超时（{timeout}s）"
        raise RuntimeError(message) from exc


def _verify_bundled_media(report: dict[str, object], bundled_ffmpeg: Path) -> None:
    ffmpeg = report_object(report.get("ffmpeg", {}))
    path = ffmpeg.get("path")
    if (
        report.get("frozen") is not True
        or not isinstance(path, str)
        or Path(path).resolve() != bundled_ffmpeg.resolve()
    ):
        message = "Self-test did not use the bundled application and ffmpeg"
        raise RuntimeError(message)
    if ffmpeg.get("has_libx264") is not True:
        message = "Bundled ffmpeg is missing libx264"
        raise RuntimeError(message)


def _read_self_test_report(
    process: subprocess.CompletedProcess[str],
    report_path: Path,
) -> dict[str, object]:
    if process.returncode or not report_path.is_file():
        reason = (
            f"Self-test exited with {process.returncode}"
            if process.returncode
            else "产物没有生成自检报告"
        )
        message = f"{reason}\nstdout={process.stdout[-2000:]}\nstderr={process.stderr[-2000:]}"
        raise RuntimeError(message)
    report = report_object(json.loads(report_path.read_text(encoding="utf-8")))
    if report.get("ok") is not True:
        message = f"产物自检未通过: {report.get('error', report)}"
        raise RuntimeError(message)
    return report


def run_self_test(executable: Path, timeout: float = 180.0) -> dict[str, object]:
    """Verify the frozen Windows executable without access to a system FFmpeg.

    Returns:
        The full self-test report with the process exit code and isolation result.

    Raises:
        RuntimeError: If the executable, its bundled dependencies or the media test fails.

    """
    report_path = executable.parent / "self-test.json"
    report_path.unlink(missing_ok=True)
    sys.stdout.write(f"自检: {executable}\n")
    bundled_ffmpeg = executable.parent / "ffmpeg" / "ffmpeg.exe"
    if not bundled_ffmpeg.is_file():
        message = "Bundled ffmpeg.exe is missing"
        raise RuntimeError(message)
    process = _run_isolated(executable, report_path, timeout)
    report = _read_self_test_report(process, report_path)
    _verify_bundled_media(report, bundled_ffmpeg)
    pages, frames = build.self_test_counts(report)
    report["exit_code"] = process.returncode
    report["system_ffmpeg_excluded"] = True
    sys.stdout.write(f"自检通过: ui={pages} 页 媒体帧={frames}\n")
    return report


def make_zip(folder: Path, version: str, out_dir: Path) -> Path:
    """Archive the complete portable folder, including the top-level directory.

    Returns:
        The path of the Windows x64 ZIP file.

    """
    target = out_dir / f"Elink-{version}-windows-x64.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                archive.write(path, Path(folder.name) / path.relative_to(folder))
    sys.stdout.write(f"便携包: {target} ({target.stat().st_size / 1024 / 1024:.1f} MB)\n")
    return target


def make_installer(folder: Path, version: str, out_dir: Path) -> Path:
    """Build the Windows installer with the project's Inno Setup script.

    Returns:
        The generated installer path.

    Raises:
        RuntimeError: If the compiler or expected installer is missing.

    """
    iscc = next((path for path in ISCC_CANDIDATES if path.is_file()), None)
    if iscc is None:
        found = shutil.which("iscc") or shutil.which("ISCC")
        iscc = Path(found) if found else None
    if iscc is None:
        message = "Inno Setup (ISCC.exe) is required; use --no-installer for a portable-only build"
        raise RuntimeError(message)

    script = ROOT / "packaging" / "windows" / "elink.iss"
    args = [
        str(iscc),
        f"/DMyAppVersion={version}",
        f"/DSourceDir={folder}",
        f"/DOutputDir={out_dir}",
        str(script),
    ]
    sys.stdout.write(f"ISCC: {' '.join(args)}\n")
    subprocess.run(args, cwd=ROOT, check=True)
    target = out_dir / f"Elink-{version}-windows-x64-setup.exe"
    if not target.is_file():
        message = f"ISCC did not produce {target.name}"
        raise RuntimeError(message)
    sys.stdout.write(f"安装包: {target}\n")
    return target


def package(
    dist_dir: Path | None = None,
    *,
    installer: bool = True,
    run_tests: bool = True,
) -> dict[str, object]:
    """Build and verify the Windows ZIP and optional installer.

    Returns:
        The package paths, checksums and verified self-test summary.

    Raises:
        RuntimeError: If the host, frozen version or backend is incorrect.

    """
    if os.name != "nt":
        message = "该脚本只在 Windows 上使用；Linux 见 scripts/package_linux.py"
        raise RuntimeError(message)

    dist = (ROOT / (dist_dir or "dist")).resolve()

    if run_tests:
        sys.stdout.write("运行回归测试…\n")
        subprocess.run([sys.executable, "-m", "scripts.check"], cwd=ROOT, check=True)

    executable = build.build(dist)
    report = run_self_test(executable)
    ui = report_object(report["ui"])
    media = report_object(report["media"])

    out_dir = dist / __version__
    out_dir.mkdir(parents=True, exist_ok=True)
    built_at = datetime.now(UTC).isoformat()
    assets = {"zip": make_zip(executable.parent, __version__, out_dir)}
    if installer:
        assets["installer"] = make_installer(executable.parent, __version__, out_dir)

    records = {key: build.package_asset(path) for key, path in assets.items()}
    hashes = build.write_checksums(out_dir, records.values())
    verification = {
        "app": APP_NAME,
        "platform": "windows-x64",
        "commit": os.getenv("GITHUB_SHA"),
        "run_id": os.getenv("GITHUB_RUN_ID"),
        "run_attempt": os.getenv("GITHUB_RUN_ATTEMPT"),
        "version": __version__,
        "built_at": built_at,
        "format": "portable-folder+inno-setup" if installer else "portable-folder",
        "channel": "preview",
        "signed": False,
        "zip": records["zip"],
        "installer": records.get("installer"),
        "self_test": {
            "ok": report["ok"],
            "ui_pages": ui["pages"],
            "grab_saved": ui["grab_saved"],
            "decoded_frames": media["decoded_frames"],
            "lossless": media["lossless"],
            "ffmpeg": report_object(report["ffmpeg"]).get("version"),
            "frozen": report["frozen"],
            "backend_import": report_object(report["registry"])["module_import"],
            "exit_code": report["exit_code"],
            "system_ffmpeg_excluded": report["system_ffmpeg_excluded"],
        },
        "bundled_ffmpeg": {
            "path": "ffmpeg/ffmpeg.exe",
            "sha256": sha256(executable.parent / "ffmpeg" / "ffmpeg.exe"),
        },
        "limitations": [
            "installer is not code-signed; SmartScreen may warn",
        ],
    }
    verification_path = out_dir / "verification.json"
    verification_path.write_text(
        json.dumps(verification, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    summary: dict[str, object] = {
        "version": __version__,
        "built_at": built_at,
        "exe": str(executable),
        "zip": str(assets["zip"]),
        "installer": str(assets.get("installer", "")),
        "package_dir": str(out_dir),
        "hashes": hashes,
        "self_test": verification["self_test"],
    }
    build.write_summary(out_dir, summary, ensure_ascii=False)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, default=None)
    parser.add_argument("--no-installer", action="store_true")
    parser.add_argument("--skip-tests", action="store_true")
    options = parser.parse_args(namespace=_Options())
    package(options.dist_dir, installer=not options.no_installer, run_tests=not options.skip_tests)
