"""Windows desktop capture backend selection."""

from __future__ import annotations

import ctypes
import json
import math
import sys
import time
from pathlib import Path

from backend.config.schema import WINDOWS_CAPTURE_BACKENDS, CaptureConfig
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import Frame
from backend.media.timebase import Timebase

logger = get_logger(__name__)

if not hasattr(ctypes, "WinDLL"):  # pragma: no cover - 非 Windows 平台直接拒绝
    raise ImportError("Windows 桌面采集只能在 Windows 上导入")

user32 = ctypes.WinDLL("user32", use_last_error=True)
SM_CXSCREEN = 0
SM_CYSCREEN = 1
user32.GetSystemMetrics.restype = ctypes.c_int
user32.GetSystemMetrics.argtypes = [ctypes.c_int]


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
        self.preferred_start = False
        self._last = None
        self._start = 0
        self._draw_mouse = False
        self._retry_at = 0.0
        self._gpu = None
        self._last_cursor = None
        self.dxgi_sample = None
        self.wgc_sample = None
        self.gpu_enabled = False
        self._preference = None
        self._cooldown = {}
        self._performance_retry = 0.0
        self._samples = []
        self._slow_windows = 0
        self._window_start = 0.0
        self.switch_reason = None
        self._stable = 0

    def _candidates(self):
        if self.config.backend != "auto":
            return (self.config.backend,)
        order = list(WINDOWS_CAPTURE_BACKENDS)
        if self.config.preference_file:
            from backend.media.video.codec.probe import _device_signature

            devices = _device_signature()
            key = json.dumps(
                (self._target.name, self._target.region, devices, sys.getwindowsversion().build)
            )
            path = Path(self.config.preference_file)
            if self._preference and self._preference[1] != key:
                self._cooldown.clear()
            self._preference = path, key
            preferred = None
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if saved["key"] == key and 0 <= time.time() - saved["time"] < 86400:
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
        return [b for b in order if self._cooldown.get(b, 0) <= time.monotonic()] + ["gdi"]

    def _save_preference(self, backend):
        if not self._preference or self.config.backend != "auto":
            return
        path, key = self._preference
        now, wall = time.monotonic(), time.time()
        failed = {
            name: wall + (until - now) for name, until in self._cooldown.items() if until > now
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(dict(key=key, backend=backend, time=wall, failed=failed)),
                encoding="utf-8",
            )
        except OSError:
            logger.debug("无法保存采集偏好", exc_info=True)

    def _remember(self):
        if not self._preference or self.backend == "gdi" or self._stable >= 90:
            return
        if self._source is not None and getattr(self._source, "reused", False):
            return
        self._stable += 1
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
        from dataclasses import replace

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
                return self.read()
        except CaptureDenied:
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
        from .dxgi_capture import target_display

        self._target = target_display(self.config.clamped_region())
        if expected and self._target != expected:
            raise CaptureDenied("目标显示器已改变")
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
                    "屏幕采集就绪: 后端=%s 输出=%s 适配器=%s LUID=%s 先前尝试=%s",
                    self.backend,
                    getattr(self._source, "output_name", None),
                    getattr(self._source, "adapter_name", None),
                    getattr(self._source, "adapter_luid", None),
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
            from dataclasses import replace

            self._cooldown[self.config.backend] = time.monotonic() + 30
            self.config = replace(self.config, backend="auto")
            return self.open(self._target)
        raise CaptureError(
            "桌面采集初始化失败",
            detail="; ".join(self.failures),
        )

    def _open_backend(self, backend):
        region = self.config.clamped_region()
        self._draw_mouse = self.cursor_mode != "local"
        if self._target is not None:
            from .dxgi_capture import target_display

            if target_display(region) != self._target:
                from .wgc_capture import CaptureDenied

                raise CaptureDenied("目标显示器已改变")
        if backend == "wgc":
            from .wgc_capture import WgcCapture

            size = self.config.width, self.config.height
            self._source = WgcCapture(
                region,
                self._target,
                self._draw_mouse,
                self.gpu_enabled and size == self._target.region[2:],
            )
            self._last = self._source.open(
                timeout=max(0.05, min(1.0, 3 - (time.perf_counter() - self._start)))
            )
        elif backend == "gdi":
            from .gdi_capture import GdiCapture

            if self.config.backend != "auto" or self._target is None:
                raise CaptureError("无法唯一确定 GDI 目标显示器")
            self._source = GdiCapture(region, self._target)
            self._last = self._source.open()
        elif backend == "d3d11":
            if not self._target or not self._target.primary:
                raise CaptureError("D3D11 默认输出不是目标显示器")
            width = self.config.width or (
                region[2] if region else user32.GetSystemMetrics(SM_CXSCREEN)
            )
            height = self.config.height or (
                region[3] if region else user32.GetSystemMetrics(SM_CYSCREEN)
            )
            self._gpu = _D3D11Source(width, height, self._draw_mouse, region)
            self._last = Frame.from_av(self._gpu.read(), native=True)
        elif backend == "dxcam":
            from .dxgi_capture import dxcam_output

            result = ctypes.windll.ole32.CoInitializeEx(None, 2)
            if result not in (0, 1, -2147417850):
                raise OSError(f"CoInitializeEx 失败: 0x{result & 0xFFFFFFFF:08x}")
            try:
                import dxcam

                device, output, left, top = dxcam_output(
                    region, self._target.name if self._target else None
                )
                self._source = dxcam.create(
                    device_idx=device, output_idx=output, output_color="BGRA", max_buffer_len=2
                )
                dxcam_region = None
                if region:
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
            self._source.open()
        else:
            raise CaptureError(f"未知采集方式: {backend}")
        self.backend = backend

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
        region = self.config.clamped_region()
        if (
            pixels is None
            or pixels.ndim != 3
            or pixels.shape[2] != 4
            or not pixels.size
            or region
            and pixels.shape[:2] != (region[3], region[2])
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

    def read(self):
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
                    return self.read()
                if self.backend == "wgc":
                    frame = self._source.read()
                    self.wgc_sample = dict(self._source.timings)
                else:
                    frame = Frame.from_av(self._gpu.read(), native=True)
            elif self.backend == "dxcam":
                frame = self._read_dxcam()
            elif self.backend == "gdi":
                frame = self._source.read()
                cursor_start = time.perf_counter()
            elif self.backend == "dxgi":
                frame = self._source.read()
                self.dxgi_sample = (self._source.reused, self._source.wait_ms, self._source.copy_ms)
            else:
                raise CaptureError("采集器未打开")
            if self.backend in {"dxcam", "dxgi", "gdi", "wgc"}:
                from backend.media.video.cursor.capture import CursorCapture
                from backend.media.video.cursor.overlay import CursorOverlay

                if not hasattr(self, "cursor"):
                    self.cursor = CursorCapture()
                self.cursor.include_image = mode != "local" and self.backend != "wgc"
                state = self.cursor.read()
                self.cursor_visible = state.visible
                if not state.is_empty and mode != "local" and self.backend != "wgc":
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
            if self.backend == "gdi" or time.monotonic() < self._retry_at:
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
        self._last = self._dxcam_frame = None
        self._last_cursor = None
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

    def __init__(self, width, height, draw_mouse, region):
        self.width, self.height, self.draw_mouse, self.region = width, height, draw_mouse, region
        self.pending = True
        self.next_calibration = 0
        self._build(reference=True)

    def _build(self, reference=False):
        import av

        self.graph = av.filter.Graph()
        args = f"framerate=1000:dup_frames=1:draw_mouse={int(self.draw_mouse)}"
        if self.region:
            x, y, width, height = self.region
            args += f":offset_x={x}:offset_y={y}:video_size={width}x{height}"
        source = self.graph.add("ddagrab", args)
        if reference:
            splitter = self.graph.add("split", "outputs=2")
            source.link_to(splitter)
            source = splitter
            download = self.graph.add("hwdownload")
            splitter.link_to(download, 1)
            fmt = self.graph.add("format", "pix_fmts=bgra")
            download.link_to(fmt)
            self.reference = self.graph.add("buffersink")
            fmt.link_to(self.reference)
        stages = [
            source,
            self.graph.add("scale_d3d11", f"width={self.width}:height={self.height}:format=nv12"),
            self.graph.add("hwdownload"),
            self.graph.add("format", "pix_fmts=nv12"),
            self.graph.add("buffersink"),
        ]
        for left, right in zip(stages, stages[1:]):
            left.link_to(right)
        self.graph.configure()
        self.sink = stages[-1]

    def read(self):
        frame = self.sink.pull()
        if self.pending:
            reference = self.reference.pull()
            if frame.pts != reference.pts:
                raise RuntimeError("D3D11 校准画面时间戳不一致")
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
