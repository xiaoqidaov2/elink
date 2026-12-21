"""在 Windows 交互桌面验证同屏显卡路由。只输出技术元数据，不保存或发送画面。"""

from __future__ import annotations

import argparse
import ctypes as ct
import json
import subprocess
import sys
import time
from contextlib import closing
from dataclasses import asdict, replace
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.config.schema import WINDOWS_CAPTURE_BACKENDS, CaptureConfig


def _preference_orders(factory):
    """只对照 IDXGIFactory6 的枚举顺序，不用它决定实际采集设备。"""
    from backend.media.video.capture.windows import dxgi_capture as dx
    from backend.media.video.capture.windows.wgc_capture import CaptureDenied

    factory6 = dx._PTR()
    orders = {}
    try:
        factory6 = dx._query(factory, "c1b6694f-ff09-44a9-b03c-77900a0a1d17")
        iid = dx._guid("29038f61-3839-4626-91fd-086879011a05")  # IDXGIAdapter1
        for preference, name in enumerate(("default", "power", "performance")):
            orders[name] = []
            index = 0
            while True:
                adapter = dx._PTR()
                result = dx._call(
                    factory6,
                    29,
                    dx._HR,
                    (ct.c_uint, ct.c_uint, dx._PTR, dx._OUT),
                    index,
                    preference,
                    ct.byref(iid),
                    ct.byref(adapter),
                )
                if result & 0xFFFFFFFF == dx._NOT_FOUND:
                    break
                dx._check(result, "EnumAdapterByGpuPreference")
                try:
                    desc = dx._adapter_desc(adapter)
                    if not desc.flags & 2:
                        orders[name].append((desc.luid_high, desc.luid_low))
                finally:
                    dx._release(adapter)
                index += 1
    except CaptureDenied:
        raise
    except dx.CaptureError as exc:
        orders["error"] = str(exc)  # 旧系统不一定支持 IDXGIFactory6。
    finally:
        dx._release(factory6)
    return orders


def _inventory():
    from backend.media.video.capture.windows import dxgi_capture as dx
    from backend.media.video.capture.windows.wgc_capture import CaptureDenied

    result = []
    factory = dx._create_factory()
    try:
        orders = _preference_orders(factory)
        with closing(dx._enumerate(factory, 12, "EnumAdapters1")) as adapters:
            for i, adapter in adapters:
                desc = dx._adapter_desc(adapter)
                if desc.flags & 2:
                    continue
                item = dict(
                    index=i, gpu=desc.name, luid=(desc.luid_high, desc.luid_low), outputs=[]
                )
                result.append(item)
                try:
                    device, context = dx.create_device(adapter)
                    try:
                        item["explicit_device"] = dx.device_luid(device)
                    finally:
                        dx._release(context)
                        dx._release(device)
                except CaptureDenied:
                    raise
                except dx.CaptureError as exc:
                    item["device_error"] = str(exc)
                with closing(dx._enumerate(adapter, 7, "EnumOutputs")) as outputs:
                    for index, output in outputs:
                        info = dx._OutputDesc()
                        dx._check(
                            dx._call(output, 7, dx._HR, (dx._PTR,), ct.byref(info)), "GetDesc"
                        )
                        item["outputs"].append(
                            (index, info.name, dx._region(info), bool(info.attached))
                        )
    finally:
        dx._release(factory)
    return result, orders


def _samples(result, first, read, start, target):
    result.update(
        first_ms=round((time.perf_counter() - start) * 1000, 1),
        size=(first.width, first.height),
        format=first.pixel_format.value,
        following=0,
    )
    for i in range(7):
        if i:
            time.sleep(1 / 30)
        frame = read() if i else first
        if (frame.width, frame.height) != target.region[2:] or not frame.size:
            raise ValueError("无效帧或目标分辨率不匹配")
        frame.to_av()
        result["following"] = i


def _matrix(profile, target, owner):
    from backend.media.video.capture.windows import dxgi_capture as dx
    from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
    from backend.media.video.capture.windows.wgc_capture import CaptureDenied

    default = dx.default_device_luid()
    adapters, orders = _inventory()
    report = dict(
        profile=profile,
        adapters=adapters,
        preference_orders=orders,
        default_device=default,
        results=[],
    )
    for route in dx.copy_outputs(target):
        route = replace(route, profile=profile)
        for backend in WINDOWS_CAPTURE_BACKENDS:
            item = dict(request=backend, route=asdict(route))
            report["results"].append(item)
            if backend == "d3d11" and route.luid != default:
                item["skipped"] = "本进程 ddagrab 默认设备不对应该输出"
                continue
            cap = DesktopCapture(CaptureConfig(backend=backend, region=target.region))
            cap._target, cap._target_luid = target, owner
            cap._start = time.perf_counter()
            try:
                frame = cap._open_local(backend, route)
                _samples(item, frame, lambda: cap._read_native(backend), cap._start, target)
                item["actual"] = backend
            except CaptureDenied:
                raise
            except Exception as exc:
                item["error"] = str(exc)
            finally:
                cap.close()
    return report


def _switch(target, folder):
    from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
    from backend.media.video.capture.windows.wgc_capture import CaptureDenied

    results = []
    with TemporaryDirectory(dir=folder) as temp:
        config = CaptureConfig(
            backend="wgc",
            region=target.region,
            preference_file=str(Path(temp) / "capture-preference.json"),
        )
        for run in (1, 2):
            cap = DesktopCapture(config)
            try:
                for name in ("wgc", "d3d11", "wgc", "dxgi", "wgc", "dxcam", "auto"):
                    item = dict(run=run, request=name)
                    results.append(item)
                    start = time.perf_counter()
                    try:
                        if not cap.backend:
                            cap.open(target)
                            frame = cap.read()
                        else:
                            frame = cap.reconfigure(target.width, target.height, 30, backend=name)
                        if name != "auto" and name != cap.backend:
                            raise ValueError("实际后端与请求不一致")
                        item["cache_hit"] = bool(
                            cap.route and cap._routes.get(cap.backend) == cap.route.cache_key()
                        )
                        _samples(item, frame, cap.read, start, target)
                    except CaptureDenied:
                        raise
                    except Exception as exc:
                        item["error"] = str(exc)
                        if cap.backend:
                            recovered = cap.read()
                            item["restored"] = (recovered.width, recovered.height)
                    item.update(
                        actual=cap.backend,
                        route=asdict(cap.route) if cap.route else None,
                        attempts=cap.failures.copy(),
                    )
                    if not cap.backend:
                        break
            finally:
                cap.close()
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--display", type=int, help="目标屏幕索引，默认主屏")
    parser.add_argument(
        "--child", choices=("default", "power", "performance", "switch"), help=argparse.SUPPRESS
    )
    parser.add_argument("--target", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("仅限 Windows 交互桌面")
    from backend.media.device.display import list_displays
    from backend.media.video.capture.windows import dxgi_capture as dx
    from backend.media.video.capture.windows.gpu_worker import init_profile
    from backend.media.video.capture.windows.wgc_capture import CaptureDenied

    session = ct.c_ulong()
    ct.windll.kernel32.ProcessIdToSessionId(
        ct.windll.kernel32.GetCurrentProcessId(), ct.byref(session)
    )
    if not session.value:
        parser.error("不能在服务会话中采集")
    ct.WinDLL("user32").SetProcessDpiAwarenessContext(ct.c_void_p(-4))
    folder = Path("out/diagnostics") / date.today().strftime("%Y%m%d") / "capture-gpu-routing"
    if args.child and args.child != "switch":
        init_profile(args.child)
    screen = (
        next((d for d in list_displays() if d.index == args.display), None)
        if args.display is not None
        else dx.target_display(None)
    )
    if not screen or dx.target_display(screen.region) != screen:
        parser.error("无法唯一确定目标屏幕")
    owner = dx._active_luid(screen.name)
    identity = json.dumps([screen.name, screen.region, owner])
    if args.child:
        try:
            if args.target != identity:
                raise CaptureDenied("显示器或活动源已改变")
            result = (
                _switch(screen, folder)
                if args.child == "switch"
                else _matrix(args.child, screen, owner)
            )
        except CaptureDenied as exc:
            result = {"denied": str(exc)}
        print("RESULT=" + json.dumps(result), flush=True)
        return 0
    folder.mkdir(parents=True, exist_ok=True)
    report = dict(session=session.value, display=screen.name, region=screen.region, owner=owner)
    for mode in ("default", "power", "performance", "switch"):
        cmd = [
            sys.executable,
            "-X",
            "utf8",
            "-m",
            "scripts.probe_capture_gpu",
            "--child",
            mode,
            "--display",
            str(screen.index),
            "--target",
            identity,
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW
            )
            record = next(
                (line[7:] for line in proc.stdout.splitlines() if line.startswith(b"RESULT=")), None
            )
            report[mode] = (
                json.loads(record)
                if record
                else {
                    "error": f"exit={proc.returncode}",
                    "reason": proc.stderr.decode("utf8", "replace").strip().splitlines()[-1:],
                }
            )
        except subprocess.TimeoutExpired:
            report[mode] = {"error": "timeout"}
        (folder / "probe.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        if "denied" in report[mode]:
            return 1
    return int(
        not isinstance(report["switch"], list) or any("error" in row for row in report["switch"])
    )


if __name__ == "__main__":
    raise SystemExit(main())
