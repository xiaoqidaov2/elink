"""仅在混合显卡需要另一种 DXGI 输出视图时，隔离采集设备和进程级 GPU 偏好。"""

from __future__ import annotations

import ctypes as ct
import multiprocessing as mp
import sys
import time
from ctypes import wintypes as wt
from dataclasses import replace

from backend.config.schema import CaptureConfig
from backend.media.device.display import DisplayInfo
from backend.media.frame import Frame, PixelFormat

from .dxgi_capture import (
    CopyOutput,
    _active_luid,
    _Luid,
    copy_outputs,
    default_device_luid,
    target_display,
)
from .dxgi_desktop_duplication import CaptureError, DesktopCapture
from .wgc_capture import CaptureDenied


class _HybridList(ct.Structure):
    # d3dkmthk.h: D3DKMT_HYBRID_LIST (WDDM 2.6+). 状态值与 DXGI_GPU_PREFERENCE 顺序相反。
    _fields_ = [("state", wt.UINT), ("adapter", _Luid), ("user", wt.BOOL), ("kind", wt.UINT)]


def init_profile(profile: str) -> None:
    """只供新建的采集子进程调用。初始化一次，退出即失效，不写系统设置。"""
    if profile == "default":
        return
    state = {"power": 2, "performance": 1}[profile]
    gdi = ct.WinDLL("gdi32")
    if sys.getwindowsversion().build < 18362 or not all(
        hasattr(gdi, name)
        for name in ("D3DKMTGetCachedHybridQueryValue", "D3DKMTCacheHybridQueryValue")
    ):
        raise CaptureError("系统不提供独立进程 GPU 偏好缓存")
    query = _HybridList(0, _Luid(), True, 2)
    if gdi.D3DKMTGetCachedHybridQueryValue(ct.byref(query)) or query.state != 0:
        raise CaptureError("子进程已初始化 GPU，无法选择采集设备")
    query.state = state
    status = gdi.D3DKMTCacheHybridQueryValue(ct.byref(query))
    if status:
        raise CaptureError(f"初始化采集 GPU 失败 (0x{status & 0xFFFFFFFF:08X})")
    query.state = 0
    if gdi.D3DKMTGetCachedHybridQueryValue(ct.byref(query)) or query.state != state:
        raise CaptureError("采集进程 GPU 偏好未生效")


def _copy_nv12(image, storage, *, write):
    # PyAV 16 从 numpy_buffer 推断 NV12 高度时会截掉最后两行，显式按 Y/UV 步长复制。
    import numpy as np

    rows = np.frombuffer(storage, dtype=np.uint8).reshape(image.height * 3 // 2, image.width)
    offset = 0
    for plane in image.planes:
        pixels = np.ndarray(
            (plane.height, image.width), dtype=np.uint8, buffer=plane, strides=(plane.line_size, 1)
        )
        block = rows[offset : offset + plane.height]
        if write:
            block[:] = pixels
        else:
            pixels[:] = block
        offset += plane.height


def _serve(pipe, storage, config, target, owner, luid, profile, draw_mouse, preferred_output):
    # 先选择 GPU 再创建 DXGI 工厂。父进程只传屏幕身份，不传进程私有的设备编号。
    capture = DesktopCapture(config)
    try:
        init_profile(profile)
        ct.WinDLL("user32").SetProcessDpiAwarenessContext(ct.c_void_p(-4))
        if target_display(config.clamped_region()) != target or _active_luid(target.name) != owner:
            raise CaptureDenied("采集进程的目标显示器已改变")
        capture._target, capture._target_luid = target, owner
        capture._draw_mouse = draw_mouse
        capture._start = time.perf_counter()
        routes = [r for r in copy_outputs(target) if r.luid == luid]
        if not routes:
            raise CaptureError(f"{profile} 未在 LUID={luid} 上找到目标输出")
        if config.backend == "d3d11" and default_device_luid() != luid:
            raise CaptureError(f"{profile} 默认 D3D11 设备不对应 LUID={luid}")
        routes.sort(key=lambda route: route.output_index != preferred_output)
        errors = []
        for route in routes:
            try:
                frame = capture._open_local(config.backend, route)
                break
            except CaptureDenied:
                raise
            except Exception as exc:
                capture.close()
                errors.append(f"输出 {route.output_index}: {exc}")
        else:
            raise CaptureError("独立采集设备初始化失败", detail="; ".join(errors))

        # 一个请求对应一次写入；父进程复制完成才会发起下一次读取。无帧队列、无磁盘文件。
        shared = memoryview(storage).cast("B")
        selected = replace(route, profile=profile)
        while True:
            source = capture._source
            reused = bool(getattr(source, "reused", False)) and selected is None
            if not reused:
                if frame.pixel_format == PixelFormat.NV12:
                    _copy_nv12(frame.owner, shared, write=True)
                else:
                    if frame.size != len(shared):
                        raise CaptureError("采集子进程帧长度不匹配")
                    shared[:] = frame.data
            pipe.send(
                (
                    selected,
                    reused,
                    frame.colorspace,
                    frame.color_range,
                    getattr(source, "wait_ms", 0.0),
                    getattr(source, "copy_ms", 0.0),
                )
            )
            selected = None
            if not pipe.recv():
                break
            frame = capture._read_native(config.backend)
    except (EOFError, BrokenPipeError):
        pass
    except Exception as exc:
        try:
            pipe.send((isinstance(exc, CaptureDenied), str(exc)))
        except (EOFError, OSError):
            pass
    finally:
        capture.close()
        pipe.close()


class WorkerSource:
    """按需启动一个采集进程。编码仍留在主进程，不跨设备传递纹理指针。"""

    def __init__(
        self,
        config: CaptureConfig,
        target: DisplayInfo,
        owner: tuple[int, int] | None,
        luid: tuple[int, int],
        profile: str,
        draw_mouse: bool,
        *,
        preferred_output: int | None = None,
    ):
        self.output_name = target.name
        self.nv12 = config.backend == "d3d11"
        _, _, width, height = config.clamped_region() or target.region
        self.width = (config.width or width) if self.nv12 else width
        self.height = (config.height or height) if self.nv12 else height
        count = self.width * self.height
        ctx = mp.get_context("spawn")
        self.storage = ctx.RawArray("B", count * 3 // 2 if self.nv12 else count * 4)
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(
            target=_serve,
            daemon=True,
            name="elink-capture",
            args=(
                child,
                self.storage,
                config,
                target,
                owner,
                luid,
                profile,
                draw_mouse,
                preferred_output,
            ),
        )
        self.route: CopyOutput | None = None
        self._last = None
        try:
            self.process.start()
        except Exception:
            self.pipe.close()
            self.process.close()
            raise
        finally:
            child.close()

    def read(self, timeout: float = 1.0) -> Frame:
        try:
            if self.route is not None:
                self.pipe.send(True)
            if not self.pipe.poll(timeout):
                raise CaptureError("采集子进程取帧超时")
            message = self.pipe.recv()
        except (EOFError, OSError) as exc:
            raise CaptureError("采集子进程已退出") from exc
        if len(message) == 2:
            denied, error = message
            raise (CaptureDenied if denied else CaptureError)(error)
        route, self.reused, space, color_range, self.wait_ms, self.copy_ms = message
        if route is not None:
            self.route = route
            self.adapter_luid, self.adapter_name = route.luid, route.adapter_name
        if self.reused:
            return self._last.with_data(self._last.data)
        # 编码线程可能还在使用上一帧，不能把可覆盖的共享内存直接交给它。
        if self.nv12:
            import av

            image = av.VideoFrame(self.width, self.height, format="nv12")
            _copy_nv12(image, self.storage, write=False)
            image.colorspace, image.color_range = space, color_range
            self._last = Frame.from_av(image, native=True)
        else:
            self._last = Frame(
                data=memoryview(self.storage).tobytes(), width=self.width, height=self.height
            )
        return self._last

    def close(self) -> None:
        self.pipe.close()  # 子进程在下一次 recv 收到 EOF，正常释放复制会话。
        self.process.join(0.5)
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(1)
        self.process.close()
        self.storage = self._last = None
