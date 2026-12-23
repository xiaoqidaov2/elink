"""依次运行全部回归测试（测试文件自带 ``main()``，不依赖 pytest）。

打包脚本调用它：任一套失败就以非零退出，避免把坏包发出去。

每组测试使用独立进程，避免 Qt 应用和后台线程跨组共享生命周期。
"""

from __future__ import annotations

import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    "tests/test_wire_contract.py",
    "tests/test_platform_client.py",
    "tests/test_linux_remote.py",
    "tests/test_linux_portal.py",
    "tests/test_network_access.py",
    "tests/test_mpegts_roundtrip.py",
    "tests/test_protocols.py",
    "tests/test_signaling.py",
    "tests/test_audio_and_session.py",
    "tests/test_device_ui.py",
    "tests/test_network_discovery.py",
    "tests/test_desktop_connection.py",
    "tests/test_desktop_settings.py",
    "tests/test_remote_input.py",
    "tests/test_stream_latency.py",
    "tests/test_stream_throughput.py",
    "tests/test_video_filters.py",
    "tests/test_resource_adaptation.py",
    "tests/test_codec_selection.py",
    "tests/test_error_report.py",
    "tests/test_packaging.py",
    "tests/test_release.py",
    "tests/test_updates.py",
    "tests/test_windows_privileges.py",
    "tests/test_elinkpad.py",
)


WINDOWS_ONLY = {
    "tests/test_windows_privileges.py": "Windows 提权与进程交接",
    "tests/test_elinkpad.py": "Windows 虚拟手柄驱动",
    "tests/test_remote_input.py": "Windows Raw Input 与键鼠接管",
}


def suite_errors(root: Path, suites: tuple[str, ...], windows_only: dict[str, str]) -> list[str]:
    files = {
        path.relative_to(root).as_posix()
        for path in (root / "tests").rglob("test_*.py")
        if path.is_file()
    }
    counts = Counter(suites)
    errors = [f"未登记: {name}" for name in sorted(files - counts.keys())]
    errors.extend(f"文件缺失: {name}" for name in sorted(counts.keys() - files))
    errors.extend(f"重复登记: {name}" for name, count in counts.items() if count > 1)
    for name, reason in windows_only.items():
        if name not in counts or not reason.strip():
            errors.append(f"平台跳过配置无效: {name}")
    return errors


def run(suites: tuple[str, ...] | None = None) -> int:
    errors = []
    if suites is None:
        errors = suite_errors(ROOT, SUITES, WINDOWS_ONLY)
        for error in errors:
            print(f"[FAIL] {error}", flush=True)
        suites = tuple(dict.fromkeys(SUITES))
    failures: list[str] = []
    for name in suites:
        if sys.platform != "win32" and name in WINDOWS_ONLY:
            print(f"[SKIP] {name}: {WINDOWS_ONLY[name]}")
            continue
        path = ROOT / name
        if not path.is_file():
            failures.append(name)
            print(f"[FAIL] {name} 不存在")
            continue
        print(f"[RUN ] {name}", flush=True)
        result = subprocess.run([sys.executable, str(path)], cwd=ROOT)
        if result.returncode:
            failures.append(name)
            print(f"[FAIL] {name} (exit={result.returncode})", flush=True)
        else:
            print(f"[ OK ] {name}", flush=True)

    print(f"\n{len(failures)} suite(s) failed")
    for name in failures:
        print(f" - {name}")
    return 1 if failures or errors else 0


if __name__ == "__main__":
    sys.exit(run())
