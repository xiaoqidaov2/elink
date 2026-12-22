"""Windows desktop capture backend selection."""

from __future__ import annotations

import ctypes
import json
import math
import sys
import time
from dataclasses import replace
from pathlib import Path

from backend.config.schema import WINDOWS_CAPTURE_BACKENDS, CaptureConfig
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import Frame
from backend.media.timebase import Timebase

logger = get_logger(__name__)

if not hasattr(ctypes, "WinDLL"):  # pragma: no cover - 非 Windows 平台直接拒绝
    raise ImportError("Windows 桌面采集只能在 Windows 上导入")


class CaptureError(ElinkError):
    code = ErrorCode.IO


class DesktopCapture:
    """Select a desktop capture backend and normalize its frames."""

    def __init__(self, config=None, timebase=None):
        self.config = config or CaptureConfig()
        self.timebase = timebase or Timebase.mpegts()
        self.cursor_mode = self.cursor_applied_mode = "smart"
        self.cursor_visible = None
        self.backend = ""
        self.failures = []
        self._source = None
        self._target = None
        self._target_luid = None
        self.preferred_start = False
        self._last = None
        self._start = 0
        self._draw_mouse = False
        self._retry_at = 0.0
        self._gpu = None
        self._last_cursor = None
        self._cursor_misses = 0
        self.dxgi_sample = None
        self.wgc_sample = None
        self.gpu_enabled = False
        self.route = None
        self._routes = {}
        self._pending_frame = None
        self._preference = None
        self._cooldown = {}
        self._performance_retry = 0.0
        self._samples = []
        self._slow_windows = 0
        self._window_start = 0.0
        self.switch_reason = None
        self._stable = 0

    def _candidates(self):
        order = list(WINDOWS_CAPTURE_BACKENDS)
        if self.config.preference_file and self._target is not None:
            from backend.media.device.display import list_displays
            from backend.media.video.codec.probe import _device_signature

            devices = _device_signature()
            topology = [(d.name, d.region, d.primary, d.scale) for d in list_displays()]
            key = json.dumps(
                (
                    self._target.name,
                    self._target.region,
                    self._target_luid,
                    topology,
                    devices,
                    sys.getwindowsversion().build,
                )
            )
            path = Path(self.config.preference_file)
            if self._preference and self._preference[1] != key:
                self._cooldown.clear()
            self._preference = path, key
            self._routes = {}
            preferred = None
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if saved["key"] == key:
                    if isinstance(saved.get("routes"), dict):
                        self._routes = saved["routes"]
                    if 0 <= time.time() - saved["time"] < 86400:
                        preferred = saved["backend"]
                        for name, until in saved.get("failed", {}).items():
                            remaining = until - time.time()
                            if name in order and 0 < remaining <= 30:
                                self._cooldown[name] = max(
                                    self._cooldown.get(name, 0), time.monotonic() + remaining
                                )
            except (OSError, ValueError, TypeError, KeyError, AttributeError):
                pass
            vendors = {
                name.upper().split("&")[0]
                for name, _, _ in devices
                if name.upper().startswith("PCI\\VEN_")
            }
            if preferred not in order and len(vendors) > 1:
                preferred = "wgc"
            if preferred in order:
                order.remove(preferred)
                order.insert(0, preferred)
        if self.config.backend != "auto":
            return (self.config.backend,)
        return [b for b in order if self._cooldown.get(b, 0) <= time.monotonic()] + ["gdi"]

    def _save_preference(self, backend, *, route_only=False):
        if not self._preference or (not route_only and self.config.backend != "auto"):
            return
        path, key = self._preference
        now, wall = time.monotonic(), time.time()
        failed = {
            name: wall + (until - now) for name, until in self._cooldown.items() if until > now
        }
        # 手动切换只更新已验证的路由，不改自动模式的后端、时间或失败冷却。
        saved = dict(key=key, backend=backend, time=wall, failed=failed)
        if route_only:
            saved = dict(key=key)
            try:
                previous = json.loads(path.read_text(encoding="utf-8"))
                if previous.get("key") == key:
                    saved = previous
            except (OSError, ValueError, AttributeError):
                pass
        saved["routes"] = self._routes
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(saved), encoding="utf-8")
        except OSError:
            logger.debug("无法保存采集偏好", exc_info=True)

    def _remember(self):
        if not self._preference or self.backend == "gdi" or self._stable >= 90:
            return
        if self._source is not None and getattr(self._source, "reused", False):
            return
        self._stable += 1
        if self._stable == 2 and self.route is not None:
            key = self.route.cache_key()
            if self._routes.get(self.backend) != key:
                self._routes[self.backend] = key
                self._save_preference(None, route_only=True)
        if self._stable == 90:
            self._save_preference(self.backend)

    def _over_budget(self, now, cost_ms):
        if self.config.backend != "auto" or self.backend not in ("wgc", "dxgi", "dxcam"):
            return False
        if not getattr(self._source, "reused", False):
            self._samples.append(cost_ms)
        elapsed = now - self._window_start
        if elapsed < 1:
            return False
        samples, self._samples, self._window_start = self._samples, [], now
        if len(samples) < 10 * elapsed or now < self._performance_retry:
            self._slow_windows = 0
            return False
        p95 = sorted(samples)[math.ceil(0.95 * len(samples)) - 1]
        slow = (
            p95 > max(16, 1000 / self.config.fps)
            and len(samples) < 0.85 * self.config.fps * elapsed
        )
        self._slow_windows = self._slow_windows + 1 if slow else 0
        if self._slow_windows < 3:
            return False
        self._performance_retry = now + 30
        self._slow_windows = 0
        if not any(
            b != self.backend and self._cooldown.get(b, 0) <= time.monotonic()
            for b in WINDOWS_CAPTURE_BACKENDS
        ):
            return False
        self.switch_reason = (
            f"{self.backend}: capture P95={p95:.2f}ms, new={len(samples) / elapsed:.1f}fps"
        )
        return True

    def reconfigure(
        self, width, height, fps, *, backend=None, gpu_enabled=None, restore_backend=None
    ):
        from .wgc_capture import CaptureDenied

        previous, actual, gpu = self.config, self.backend, self.gpu_enabled
        previous_start, target = self._start, self._target
        if backend is not None and backend not in ("auto", *WINDOWS_CAPTURE_BACKENDS):
            raise ValueError("不支持此采集方式")
        if backend is not None and target is None:
            raise CaptureError("无法确认原显示器")
        self.config = replace(
            previous,
            width=width,
            height=height,
            fps=fps,
            backend=previous.backend if backend is None else backend,
        )
        if gpu_enabled is not None:
            self.gpu_enabled = gpu_enabled
        try:
            if backend is None and actual == "wgc":
                self._source.set_gpu(self.gpu_enabled and (width, height) == target.region[2:])
                return
            if backend is None and actual in ("dxgi", "gdi"):
                return
            self.open(target, restore_backend=restore_backend)
            if backend is not None:
                # 切换首帧失败只走下方回滚，不走运行时重开同一采集器的路径。
                frame = self.read(retry=False)
                self._check_target()
                return frame
        except CaptureDenied:
            self.config, self.gpu_enabled = previous, gpu
            self.close()
            raise
        except Exception:
            self.config, self.gpu_enabled = previous, gpu
            self.open(target, restore_backend=actual)
            raise
        finally:
            self._start = previous_start

    def open(self, expected=None, *, last_accelerated=None, restore_backend=None):
        from .wgc_capture import CaptureDenied

        preferred, self.preferred_start = self.preferred_start, False
        self.close()
        self._stable = 0
        self._start = time.perf_counter()
        self.failures.clear()
        from .dxgi_capture import _active_luid, target_display

        self._target = target_display(self.config.clamped_region())
        if expected and self._target != expected:
            raise CaptureDenied("目标显示器已改变")
        owner = _active_luid(self._target.name) if self._target else None
        if expected and self._target_luid is not None and owner not in (None, self._target_luid):
            raise CaptureDenied("目标显示器的活动显示源已改变")
        if not expected or owner is not None:
            self._target_luid = owner
        if self.config.backend in ("auto", "wgc") and self._target is None:
            raise CaptureError("无法唯一确定目标显示器或采集区域越界")
        backends = [restore_backend] if restore_backend else self._candidates()
        if last_accelerated:
            if last_accelerated in backends:
                backends.remove(last_accelerated)
            backends.insert(-1, last_accelerated)
        for backend in backends:
            if (
                self.config.backend == "auto"
                and backend not in ("gdi", last_accelerated)
                and time.perf_counter() - self._start > 3
            ):
                self.failures.append(f"{backend}: 首帧总预算已用完")
                continue
            try:
                self._open_backend(backend)
                self._samples.clear()
                self._window_start, self._slow_windows = time.perf_counter(), 0
                self._cooldown.pop(backend, None)
                if self.failures or last_accelerated:
                    self._save_preference(None)
                self.first_ms = round((time.perf_counter() - self._start) * 1000, 2)
                logger.info(
                    "屏幕采集就绪: 后端=%s 输出=%s 索引=%s 适配器=%s LUID=%s 活动源=%s 进程=%s 首帧=%sms 先前尝试=%s",
                    self.backend,
                    getattr(self._target, "name", None),
                    getattr(self.route, "output_index", None),
                    getattr(self.route, "adapter_name", None),
                    getattr(self.route, "luid", None),
                    self._target_luid,
                    getattr(self.route, "profile", "default"),
                    self.first_ms,
                    self.failures,
                )
                return
            except CaptureDenied:
                self.close()
                raise
            except Exception as exc:
                self.close()
                self.failures.append(f"{backend}: {exc}")
                if self._preference and self.config.backend == "auto" and backend != "gdi":
                    self._cooldown[backend] = time.monotonic() + 30
        logger.warning(
            "桌面采集初始化失败 region=%s: %s", self.config.clamped_region(), self.failures
        )
        if preferred and self._target is not None and self.config.backend != "auto":
            self._cooldown[self.config.backend] = time.monotonic() + 30
            self.config = replace(self.config, backend="auto")
            return self.open(self._target)
        raise CaptureError(
            "桌面采集初始化失败",
            detail="; ".join(self.failures),
        )

    def _check_target(self):
        from .dxgi_capture import target_display
        from .wgc_capture import CaptureDenied

        if self._target is None or target_display(self.config.clamped_region()) != self._target:
            raise CaptureDenied("目标显示器已改变")
        if self._target_luid is not None:
            from .dxgi_capture import _active_luid

            if _active_luid(self._target.name) not in (None, self._target_luid):
                raise CaptureDenied("目标显示器的活动显示源已改变")

    def _routes_for(self, backend):
        from .dxgi_capture import copy_outputs, default_device_luid

        outputs = copy_outputs(self._target)
        owner = self._target_luid
        candidates = []
        # ddagrab 只能使用它所在进程的默认 D3D11 设备，不能跨卡套用 output_idx。
        default = default_device_luid() if backend == "d3d11" else None
        isolated = []
        if backend != "wgc" and owner is not None and not any(o.luid == owner for o in outputs):
            isolated.append(owner)
        for output in outputs:
            if default is not None and output.luid != default:
                if output.luid not in isolated:
                    isolated.append(output.luid)
            else:
                candidates.append(("default", output.luid, output))
        for luid in isolated:
            for profile in ("power", "performance"):
                candidates.append((profile, luid, None))

        def rank(candidate):
            profile, luid, output = candidate
            return not self._cached_route(backend, profile, luid, output), luid != owner

        return sorted(candidates, key=rank)

    def _cached_route(self, backend, profile, luid, output):
        cached = self._routes.get(backend)
        # 子进程会重新枚举；缓存的输出编号只在该进程内用于调整顺序。
        return (
            isinstance(cached, list)
            and len(cached) == 4
            and cached[:3] == [profile, *luid]
            and (output is None or cached[3] == output.output_index)
        )

    def _open_backend(self, backend):
        from .wgc_capture import CaptureDenied

        self._draw_mouse = self.cursor_mode != "local"
        self._check_target()
        if backend == "gdi":
            from .gdi_capture import GdiCapture

            if self.config.backend != "auto":
                raise CaptureError("无法唯一确定 GDI 目标显示器")
            self._source = GdiCapture(self.config.clamped_region(), self._target)
            self._last = self._source.open()
            self.backend = backend
            return

        failures, attempted = [], set()
        for _ in range(2):  # 热插拔或驱动刷新：只重枚举一次，不重试相同失败组合。
            for profile, luid, output in self._routes_for(backend):
                index = output.output_index if output else None
                key = profile, luid, index
                if key in attempted:
                    continue
                attempted.add(key)
                budget = (3 if self.config.backend == "auto" else 8) - (
                    time.perf_counter() - self._start
                )
                if budget <= 0:
                    raise CaptureError("采集路由首帧超时", detail="; ".join(failures))
                cached = self._cached_route(backend, profile, luid, output)
                try:
                    if output is not None:
                        self._pending_frame = self._open_local(backend, output)
                        self.route = output
                    else:
                        from .gpu_worker import WorkerSource

                        self._source = WorkerSource(
                            replace(self.config, backend=backend, preference_file=""),
                            self._target,
                            self._target_luid,
                            luid,
                            profile,
                            self._draw_mouse,
                            preferred_output=self._routes[backend][3] if cached else None,
                        )
                        self._pending_frame = self._source.read(timeout=min(3, budget))
                        self.route = self._source.route
                    self._check_target()
                    self.backend = backend
                    self.failures.extend(failures)
                    return
                except CaptureDenied:
                    self.close()
                    raise
                except Exception as exc:
                    self.close()
                    failures.append(f"{backend} {profile} LUID={luid} 输出={index}: {exc}")
                    self._check_target()
                    if cached:
                        del self._routes[backend]
                        self._save_preference(None, route_only=True)
        raise CaptureError("目标屏幕没有可用的采集路由", detail="; ".join(failures))

    def _open_local(self, backend, output):
        from .dxgi_capture import _check, device_luid
        from .wgc_capture import CaptureDenied

        self._check_target()
        region = self.config.clamped_region()
        if backend == "wgc":
            from .wgc_capture import WgcCapture

            size = self.config.width, self.config.height
            self._source = WgcCapture(
                region,
                self._target,
                self._draw_mouse,
                self.gpu_enabled and size == self._target.region[2:],
                route=output,
            )
            self._last = self._source.open(
                timeout=max(0.05, min(1.0, 3 - (time.perf_counter() - self._start)))
            )
        elif backend == "d3d11":
            x, y, width, height = region or self._target.region
            self._gpu = _D3D11Source(
                self.config.width or width,
                self.config.height or height,
                self._draw_mouse,
                (x - self._target.x, y - self._target.y, width, height),
                self._target.name,
                output,
            )
            self._last = Frame.from_av(self._gpu.read(), native=True)
        elif backend == "dxcam":
            result = ctypes.windll.ole32.CoInitializeEx(None, 2)
            if result not in (0, 1, -2147417850):
                raise OSError(f"CoInitializeEx 失败: 0x{result & 0xFFFFFFFF:08x}")
            try:
                import dxcam

                try:
                    self._source = dxcam.create(
                        device_idx=output.device_index,
                        output_idx=output.output_index,
                        output_color="BGRA",
                        max_buffer_len=2,
                    )
                except Exception as exc:
                    if hasattr(exc, "hresult"):
                        _check(exc.hresult, "DXCam DuplicateOutput")
                    raise
                selected = self._source._output
                bounds = selected.desc.DesktopCoordinates
                if (
                    not selected.attached_to_desktop
                    or selected.devicename != self._target.name
                    or (bounds.left, bounds.top, *selected.resolution) != self._target.region
                ):
                    raise CaptureDenied("DXCam 目标显示器已改变")
                if device_luid(self._source._device.device) != output.luid:
                    raise CaptureError("DXCam 设备与目标适配器不匹配")
                dxcam_region = None
                if region:
                    left, top = self._target.x, self._target.y
                    x, y, width, height = region
                    dxcam_region = (x - left, y - top, x - left + width, y - top + height)
                # Never accept DXCam's video_mode duplicate of an uninitialized buffer.
                self._source.start(
                    region=dxcam_region, target_fps=round(self.config.fps), video_mode=False
                )
                self._last = self._read_dxcam(first=True)
            finally:
                if result in (0, 1):
                    ctypes.windll.ole32.CoUninitialize()
        elif backend == "dxgi":
            from .dxgi_capture import DxgiCapture

            self._source = DxgiCapture(region)
            self._source.open(self._target, route=output)
        else:
            raise CaptureError(f"未知采集方式: {backend}")
        # DXGI/WGC 第一次 read 交付 open 已取得的首帧；再读一次验证后续取帧。
        if backend in ("dxgi", "wgc"):
            self._source.read()
        frame = self._read_native(backend)
        self._check_target()
        return frame

    def _read_native(self, backend):
        if self.route is not None and self.route.profile != "default":
            return self._source.read()
        if backend == "d3d11":
            return Frame.from_av(self._gpu.read(), native=True)
        if backend == "dxcam":
            return self._read_dxcam()
        return self._source.read()

    def _read_dxcam(self, first=False):
        import numpy as np

        available = self._source._DXCamera__frame_available
        if not available.wait(1 if first else 1 / max(1, self.config.fps)):
            if first or not self._source.is_capturing:
                raise CaptureError("DXCam 未能取得画面")
            from .dxgi_capture import target_display

            if self._target is None or target_display(self.config.clamped_region()) != self._target:
                raise CaptureError("DXCam 目标显示器已改变")
            self._source.reused = True
            return self._dxcam_frame.with_data(self._dxcam_frame.data)
        self._source.reused = False
        pixels = self._source.get_latest_frame()
        region = self.config.clamped_region() or self._target.region
        if (
            pixels is None
            or pixels.ndim != 3
            or pixels.shape[2] != 4
            or not pixels.size
            or pixels.shape[:2] != (region[3], region[2])
        ):
            raise CaptureError("DXCam 没有有效画面")
        pixels = np.ascontiguousarray(pixels)
        self._dxcam_frame = Frame(
            data=memoryview(pixels).cast("B"),
            width=pixels.shape[1],
            height=pixels.shape[0],
            owner=pixels,
        )
        return self._dxcam_frame

    def read(self, *, retry=True):
        import av

        from .wgc_capture import CaptureDenied

        self.dxgi_sample = None
        self.gdi_sample = None
        self.wgc_sample = None
        mode = self.cursor_mode
        begin = time.perf_counter()
        try:
            if self.backend in ("d3d11", "wgc"):
                if self._draw_mouse != (mode != "local"):
                    start = self._start
                    try:
                        self.open(self._target)
                    finally:
                        self._start = start
                    return self.read(retry=retry)
            if not self.backend:
                raise CaptureError("采集器未打开")
            frame, self._pending_frame = self._pending_frame, None
            if frame is None:
                frame = self._read_native(self.backend)
            if self.backend == "wgc":
                self.wgc_sample = dict(self._source.timings)
            elif self.backend == "gdi":
                cursor_start = time.perf_counter()
            elif self.backend == "dxgi":
                self.dxgi_sample = (self._source.reused, self._source.wait_ms, self._source.copy_ms)
            if self.backend in ("d3d11", "wgc"):
                # 原生采集器已按模式绘制指针，仍需同步显隐供主控切换绝对/相对移动。
                from backend.media.video.cursor.capture import cursor_visible

                self.cursor_visible = cursor_visible()
            elif self.backend in {"dxcam", "dxgi", "gdi"}:
                from backend.media.video.cursor.capture import CursorCapture, CursorError
                from backend.media.video.cursor.overlay import CursorOverlay

                if not hasattr(self, "cursor"):
                    self.cursor = CursorCapture()
                self.cursor.include_image = mode != "local"
                try:
                    state = self.cursor.read()
                except CursorError:
                    state = None
                self.cursor_visible = state.visible if state is not None else None
                # GetCursorInfo 或图标位图偶发缺失时最多沿用两帧。已知位置仍跟随本帧，
                # 真实隐藏或切换到本机绘制时则立即清空，不能把旧指针留在桌面上。
                if mode != "local" and (state is None or (state.visible and state.is_empty)):
                    self._cursor_misses += 1
                    if self._last_cursor is not None and self._cursor_misses <= 2:
                        state = (
                            self._last_cursor
                            if state is None
                            else replace(self._last_cursor, x=state.x, y=state.y)
                        )
                else:
                    self._cursor_misses = 0
                if state is not None and not state.is_empty and mode != "local":
                    if (
                        self.dxgi_sample
                        and self.dxgi_sample[0]
                        and self._last is not None
                        and state == self._last_cursor
                    ):
                        frame = self._last.with_data(self._last.data)
                    else:
                        region = self.config.clamped_region()
                        overlay = CursorOverlay(origin=region[:2] if region else (0, 0))
                        frame = overlay.composite(frame, state, in_place=self.backend == "gdi")
                    self._last_cursor = state
                else:
                    self._last_cursor = None
            if self.backend == "gdi":
                self.gdi_sample = dict(
                    self._source.timings, gdi_cursor_ms=(time.perf_counter() - cursor_start) * 1000
                )
            now = time.perf_counter()
            if self._over_budget(now, (now - begin) * 1000):
                previous, start = self.backend, self._start
                self._cooldown[previous] = time.monotonic() + 30
                try:
                    self.open(self._target, last_accelerated=previous)
                finally:
                    self._start = start
                return self.read()
            frame.pts = self.timebase.ticks(now - self._start)
            self.cursor_applied_mode = mode
            self._last = frame
            self._remember()
            return frame
        except CaptureDenied:
            self.close()
            raise
        except (OSError, av.FFmpegError, CaptureError) as exc:
            if not retry or self.backend == "gdi" or time.monotonic() < self._retry_at:
                self.close()
                raise
            self._retry_at = time.monotonic() + 1
            self.switch_reason = f"{self.backend}: {exc}"
            self._cooldown[self.backend] = time.monotonic() + 30
            self._save_preference(None)
            start, target = self._start, self._target
            try:
                from .dxgi_capture import target_display

                if target and target_display(self.config.clamped_region()) != target:
                    self.close()
                    raise CaptureError("目标显示器已改变")
                self.open(target)
            finally:
                self._start = start
            return self.read()

    def close(self):
        source, self._source = self._source, None
        self.backend = ""
        self.route = self._pending_frame = None
        self._last = self._dxcam_frame = None
        self._last_cursor = None
        self._cursor_misses = 0
        self.cursor_visible = None
        if self._gpu is not None:
            self._gpu.close()
            self._gpu = None
        if source is not None:
            if hasattr(source, "release"):
                source.release()
            else:
                source.close()
        if hasattr(self, "cursor"):
            self.cursor.close()


class _CalibrationPending(RuntimeError):
    pass


def _color_blocks(pixels):
    size = max(16, min(pixels.shape[:2]) // 48)
    h, w = pixels.shape[0] // size, pixels.shape[1] // size
    return pixels[: h * size, : w * size].reshape(h, size, w, size, 3).mean(axis=(1, 3))


def _calibrated_color(frame, reference):
    import numpy as np

    expected = _color_blocks(
        reference.reformat(width=frame.width, height=frame.height, format="rgb24").to_ndarray()
    )
    colored = np.ptp(expected, axis=2) > 8
    if np.count_nonzero(colored) < 16:
        raise _CalibrationPending("桌面彩色样本不足")
    candidates = []
    for space, label in ((5, "ITU601"), (1, "ITU709")):
        for color_range in (1, 2):
            pixels = frame.to_ndarray(
                format="rgb24",
                src_colorspace=label,
                dst_colorspace="ITU601",
                src_color_range=color_range,
            )
            error = float(np.mean(np.abs(_color_blocks(pixels) - expected)[colored]))
            candidates.append((error, space, color_range))
    candidates.sort()
    if candidates[0][0] > 6:
        raise RuntimeError("D3D11 颜色校准失败")
    if candidates[1][0] - candidates[0][0] < 0.25:
        raise _CalibrationPending("D3D11 颜色校准样本不明确")
    return candidates[0][1:]


class _D3D11Source:
    """Ported GPU scaling and measured color calibration from the old capture."""

    def __init__(self, width, height, draw_mouse, region, output_name, output):
        self.width, self.height, self.draw_mouse, self.region = width, height, draw_mouse, region
        self.output_name, self.output_index = output_name, output.output_index
        self.adapter_name, self.adapter_luid = output.adapter_name, output.luid
        self.pending = True
        self.next_calibration = 0
        self._build(reference=True)

    def _build(self, reference=False):
        import av

        stage = "创建滤镜图"
        logs = []
        try:
            self.graph = av.filter.Graph()
            stage = "ddagrab"
            x, y, width, height = self.region
            args = (
                f"output_idx={self.output_index}:framerate=1000:dup_frames=1:"
                f"draw_mouse={int(self.draw_mouse)}:offset_x={x}:offset_y={y}:video_size={width}x{height}"
            )
            source = self.graph.add("ddagrab", args)
            if reference:
                stage = "校准分支 split/hwdownload"
                splitter = self.graph.add("split", "outputs=2")
                source.link_to(splitter)
                source = splitter
                download = self.graph.add("hwdownload")
                splitter.link_to(download, 1)
                fmt = self.graph.add("format", "pix_fmts=bgra")
                download.link_to(fmt)
                self.reference = self.graph.add("buffersink")
                fmt.link_to(self.reference)
            stage = "scale_d3d11"
            scaler = self.graph.add(
                "scale_d3d11", f"width={self.width}:height={self.height}:format=nv12"
            )
            source.link_to(scaler)
            stage = "hwdownload/nv12"
            download = self.graph.add("hwdownload")
            scaler.link_to(download)
            fmt = self.graph.add("format", "pix_fmts=nv12")
            download.link_to(fmt)
            self.sink = self.graph.add("buffersink")
            fmt.link_to(self.sink)
            stage = "滤镜图配置"
            # ddagrab 真正创建桌面复制会话是在 configure，而非 add 时。
            level = av.logging.get_level()
            try:
                if level is None:
                    av.logging.set_level(av.logging.ERROR)
                with av.logging.Capture(local=True) as logs:
                    self.graph.configure()
            finally:
                if level is None:
                    av.logging.set_level(None)
            self._first = True
        except Exception as exc:
            self.close()
            detail = [str(exc), *(f"{name}: {msg.strip()}" for _, name, msg in logs[-4:])]
            raise CaptureError(
                f"D3D11 {stage}失败 {self.output_name} LUID={self.adapter_luid} 输出索引={self.output_index}",
                detail="; ".join(detail),
            ) from exc

    def read(self):
        try:
            frame = self.sink.pull()
            if (frame.width, frame.height, frame.format.name) != (self.width, self.height, "nv12"):
                raise ValueError("缩放帧尺寸或格式不符")
            if self.pending:
                reference = self.reference.pull()
                if frame.pts != reference.pts:
                    raise ValueError("校准画面时间戳不一致")
        except Exception as exc:
            stage = "首帧" if self._first else "取帧"
            raise CaptureError(f"D3D11 {stage}失败", detail=str(exc)) from exc
        self._first = False
        if self.pending:
            if time.monotonic() >= self.next_calibration:
                try:
                    self.colorspace, self.color_range = _calibrated_color(frame, reference)
                except _CalibrationPending:
                    self.next_calibration = time.monotonic() + 0.25
                else:
                    self.close()
                    self._build()
                    self.pending = False
                    frame.colorspace, frame.color_range = self.colorspace, self.color_range
                    return frame
            frame = reference.reformat(
                width=self.width,
                height=self.height,
                format="nv12",
                dst_colorspace="ITU709",
                dst_color_range=1,
            )
            frame.colorspace, frame.color_range = 1, 1
        else:
            frame.colorspace, frame.color_range = self.colorspace, self.color_range
        return frame

    def close(self):
        self.graph = self.sink = self.reference = None
