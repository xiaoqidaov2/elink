"""界面与后端之间的桥。

界面（Qt）不直接碰 ffmpeg、socket、Win32：它只调用这里的两个方法
（:meth:`SessionService.start_host` / :meth:`start_viewer`）并监听信号。
所有阻塞操作用 ``threading.Thread`` 跑，信号跨线程发送由 Qt 自动排队，
因此不会卡住事件循环。

数据流：

    本地录制  采集 → [缩放] → 预览tap → 编码 → MPEG-TS 文件
              控制通道(TCP 服务端) → 输入注入

    本地播放  MPEG-TS 文件 → 解封装 → 解码 → 预览
              本机输入捕获 → 控制通道(TCP 客户端) → 对方
"""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal

from backend import clipboard as clipboard_backend
from backend.bootstrap import build_receive_resources, build_send_resources, prepare_environment
from backend.config.schema import WINDOWS_CAPTURE_BACKENDS, AppConfig
from backend.control_channel.base import ChannelState
from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
from backend.control_channel.tcp import TcpControlChannel
from backend.errors.base import ElinkError
from backend.input_capture.mouse import mouse_mode
from backend.input_injection.session import InputSession
from backend.logging.logger import get_logger
from backend.media.device.display import DisplayInfo, list_displays
from backend.media.device.enumerate import DeviceKind, enumerate_devices
from backend.media.frame import Frame
from backend.media.video.codec.probe import probe_video_codecs, public_capabilities, verify_backend
from backend.media.video.filter.pixel_format import BaseVideoFilter
from backend.media.video.filter.scaler import Scaler
from backend.platform import detect
from backend.qos.stats import VideoMetrics

from .error_report import error_details, remember, save_error
from .paths import resource_dir
from .performance import build_report
from .settings import PICTURE_KEYS, HostSettings, ViewerSettings

logger = get_logger(__name__)


def _diagnostic_settings(settings: HostSettings | ViewerSettings) -> dict:
    """只记录复现媒体配置所需字段，不复制运行时凭据和设备偏好。"""
    if isinstance(settings, HostSettings):
        mode = "host"
        keys = (*PICTURE_KEYS, "codec", "encoder", "preset", "capture_backend")
    else:
        mode = "viewer"
        keys = (
            *(f"stream_{key}" for key in PICTURE_KEYS),
            "stream_codec",
            "decoder",
            "control_enabled",
        )
    return {
        "mode": mode,
        "transport": settings.transport,
        **{key: getattr(settings, key) for key in keys},
    }


@dataclass
class SessionStats:
    """一次会话的累计统计（界面直接显示）。"""

    frames_in: int = 0
    frames_out: int = 0
    bytes_out: int = 0
    key_frames: int = 0
    media_seconds: float = 0.0
    bitrate_kbps: float = 0.0
    fps: float = 0.0
    injected_events: int = 0
    elapsed_s: float = 0.0
    extra: dict = field(default_factory=dict)


class _PreviewTap(BaseVideoFilter):
    """Forward to the latest-frame mailbox without a separate frame-rate cap."""

    name = "preview_tap"

    def __init__(self, emit: Callable[[Frame], None]) -> None:
        self._emit = emit
        self.frames = 0

    def process(self, frame: Frame) -> Frame:
        self.frames += 1
        self._emit(frame)
        return frame


class _QtRenderer:
    """接收侧的渲染器：把解码帧交给界面（替代写 PNG 的 ImageSink）。"""

    name = "qt_preview"
    native_frames = True

    def __init__(self, emit: Callable[[Frame], None]) -> None:
        self._emit = emit
        self.frames = 0
        self._condition = threading.Condition()
        self._pending = None
        self._closed = False
        self._worker = None
        self.prepare_ms = deque(maxlen=4096)
        self.metrics = None

    def open(self) -> None:
        self._worker = threading.Thread(target=self._loop, name="preview-prepare", daemon=True)
        self._worker.start()

    def render(self, frame: Frame) -> bool:
        self.frames += 1
        with self._condition:
            if not self._closed:
                if self.metrics and self._pending is not None:
                    self.metrics.record(counts={"preview_replaced": 1})
                self._pending = frame, time.perf_counter()
                self._condition.notify()
        return True

    def _loop(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._pending is not None)
                if self._closed:
                    return
                (frame, queued), self._pending = self._pending, None
            started = time.perf_counter()
            if self.metrics:
                self.metrics.record(preview_queue_ms=(started - queued) * 1000)
            try:
                self._emit(frame)
            except Exception:
                logger.exception("画面处理失败")
            self.prepare_ms.append((time.perf_counter() - started) * 1000)

    def close(self) -> None:
        with self._condition:
            self._closed = True
            self._pending = None
            self._condition.notify()
        if self._worker is not None:
            self._worker.join(timeout=5)


class ClipboardBridge:
    """轮询本机文本剪贴板并通过控制通道同步；防止自己写回时产生回声。"""

    def __init__(self, send, interval_s: float = 0.5) -> None:
        self._send = send
        self._interval = interval_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_seq = clipboard_backend.sequence()
        self._last_text = clipboard_backend.read_text()
        self._applied_text = ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running or not clipboard_backend.available():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="clipboard-sync", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread = None

    def apply_remote(self, text: str) -> None:
        if not text or len(text) > clipboard_backend.MAX_CLIPBOARD_CHARS:
            return
        if text == self._last_text and text == self._applied_text:
            return
        if clipboard_backend.write_text(text):
            self._applied_text = text
            self._last_text = text
            self._last_seq = clipboard_backend.sequence()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                seq = clipboard_backend.sequence()
                if seq == self._last_seq:
                    continue
                self._last_seq = seq
                text = clipboard_backend.read_text()
                if not text or text == self._last_text or text == self._applied_text:
                    continue
                self._last_text = text
                self._send(text)
            except Exception:
                continue


class SessionService(QObject):
    """一次会话的生命周期 + 信号。"""

    frame_ready = Signal(object)  # Frame
    state_changed = Signal(str, str)  # (idle/running/stopping/error, 说明)
    log = Signal(str, str)  # (消息, level)
    stats_changed = Signal(object)  # SessionStats
    control_changed = Signal(str)  # 控制通道状态描述
    devices_changed = Signal(list)  # list[dict]
    host_prepared = Signal()
    input_available = Signal(bool)
    cursor_changed = Signal(object)
    input_recovery = Signal(object, object)
    _frame_pending = Signal(int)
    capabilities_changed = Signal()
    codec_validated = Signal(int, str)
    rtc_signal = Signal(dict)
    live_updated = Signal(int, str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._worker: threading.Thread | None = None
        self._stop = threading.Event()
        self._pipeline = None
        self._control: TcpControlChannel | None = None
        self._injector = None
        self._input_session: InputSession | None = None
        self._input_lock = threading.RLock()
        self._input_epoch = 0
        self._input_captured = False
        self._recovering = False
        self._pending_position = None
        self._moves_sent = 0
        self._progress_supported = False
        self._reset_input_progress()
        self._input_error_id = ""
        self._capture_region = None
        self._portal = None
        self._viewer_live: ViewerSettings | None = None
        self._clipboard: ClipboardBridge | None = None
        self._pads = None
        self._pad_poll = None
        self._settings_snapshot: dict | None = None
        self._stats = SessionStats()
        self._mode = ""
        self._started_at = 0.0
        self._devices_loading = False
        self._host_live: HostSettings | None = None
        self._stats_worker: threading.Thread | None = None
        self._control_worker: threading.Thread | None = None
        self.failure_id = ""
        self.failure_message = ""
        self.failure_details = {}
        self.error_context: dict = {}
        self._frame_lock = threading.Lock()
        self._frame_generation = 0
        self._submitted_frame = None
        self._latest_frame = None
        self._frame_notified = False
        self._presented = 0
        self._video_metrics = VideoMetrics()
        self._frame_pending.connect(self._deliver_frame, Qt.ConnectionType.QueuedConnection)
        self.log.connect(lambda message, level: remember(f"{level}: {message}"))
        self.codec_capabilities: dict | None = None
        self._capability_worker = None
        self._capability_cancel = threading.Event()
        self._validation_cancel = threading.Event()
        self._rtc_inbox = queue.Queue(maxsize=8)
        self._rtc_ready = threading.Event()
        self._expected_stop = threading.Event()
        self._audio_output = None
        self._session_audio = None
        self._rtc_runtime = None
        self._live_worker = None
        from backend.control_channel.udp_motion import MotionSender

        self._motion_sender = MotionSender()

    def refresh_codecs(self, ffmpeg_path="ffmpeg", *, refresh=False):
        if self._capability_worker is not None and self._capability_worker.is_alive():
            return
        if self.running and refresh:
            self.log.emit("正在传输画面，断开后可重新检测编解码能力", "info")
            return
        self.codec_capabilities = None
        self._capability_cancel = threading.Event()
        cancel = self._capability_cancel
        self.capabilities_changed.emit()

        def run():
            try:
                snapshot = probe_video_codecs(
                    ffmpeg_path, refresh=refresh, cancel=cancel, on_demand_keyframes=True
                )
                if not cancel.is_set():
                    self.codec_capabilities = public_capabilities(snapshot)
            except Exception as exc:
                self.codec_capabilities = {"encoders": {}, "decoders": {}}
                self.log.emit(f"编解码检测失败：{exc}", "warn")
            finally:
                if not cancel.is_set():
                    self.capabilities_changed.emit()

        self._capability_worker = threading.Thread(
            target=run, name="codec-capabilities", daemon=True
        )
        self._capability_worker.start()

    def validate_codec(self, revision, kind, selection, picture, ffmpeg_path="ffmpeg"):
        self._validation_cancel.set()
        cancel = self._validation_cancel = threading.Event()

        def run():
            from backend.config.schema import VideoEncodeConfig
            from backend.media.stream import CodecId, StreamInfo
            from backend.registry.codec_registry import build_default_registry

            try:
                registry = build_default_registry(ffmpeg_path)
                width, height = (
                    (picture["width"], picture["height"]) if kind == "encoder" else (320, 240)
                )
                config = VideoEncodeConfig(
                    codec=selection["codec"],
                    encoder=selection["encoder"],
                    decoder=selection["decoder"],
                    ffmpeg_path=ffmpeg_path,
                    bitrate_kbps=picture["bitrate_kbps"],
                    preset="ultrafast",
                    realtime=True,
                    on_demand_keyframes=True,
                )
                stream = StreamInfo(
                    codec=CodecId(selection["codec"]),
                    width=width,
                    height=height,
                    framerate=picture["fps"],
                )
                create = registry.create_encoder if kind == "encoder" else registry.create_decoder
                adapter = create(selection["codec"], selection[kind], stream, config)
                reason = verify_backend(
                    adapter,
                    width=width,
                    height=height,
                    cancel=cancel,
                    on_demand_keyframes=True,
                    cross_period=False,
                )
            except Exception as exc:
                reason = str(exc)
            if not cancel.is_set():
                self.codec_validated.emit(revision, reason or "")

        threading.Thread(target=run, name="codec-preflight", daemon=True).start()

    def cancel_codec_validation(self, *, include_probe=False):
        self._validation_cancel.set()
        if include_probe:
            self._capability_cancel.set()

    def _clear_frames(self) -> None:
        with self._frame_lock:
            self._frame_generation += 1
            self._submitted_frame = None
            self._latest_frame = None
            self._frame_notified = False

    def _frame_sink(self):
        generation = self._frame_generation

        def submit(frame):
            with self._frame_lock:
                if generation != self._frame_generation or self._stop.is_set():
                    return
                if self._latest_frame is not None:
                    self._video_metrics.record(counts={"ui_replaced": 1})
                self._latest_frame = (frame, time.perf_counter())
                if self._frame_notified:
                    return
                self._frame_notified = True
            self._frame_pending.emit(generation)

        return submit

    def _deliver_frame(self, generation: int) -> None:
        with self._frame_lock:
            if generation != self._frame_generation:
                return
            latest, self._latest_frame = self._latest_frame, None
            if latest is not None:
                self._submitted_frame = latest[0]
            metrics = self._video_metrics
            self._frame_notified = False
        if latest is not None:
            frame, entered = latest
            self._stats.extra["delivery_ms"] = (time.perf_counter() - entered) * 1000
            metrics.record("submitted", frame.pts, ui_queue_ms=self._stats.extra["delivery_ms"])
            self.frame_ready.emit(frame)

    def frame_presented(self) -> None:
        preview = self.sender()
        paint = getattr(preview, "last_paint", None)
        with self._frame_lock:
            if (
                paint is None
                or self._submitted_frame is None
                or self._stop.is_set()
                or getattr(preview, "_drawn_frame", None) is not self._submitted_frame
            ):
                return
            self._submitted_frame = None
            self._presented += 1
            pts, elapsed, total = paint
            self._video_metrics.record("drawn", pts, paint_ms=elapsed, submit_to_draw_ms=total)

    # ---- 查询 ----
    @property
    def running(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def stats(self) -> SessionStats:
        return self._stats

    @staticmethod
    def displays() -> list[DisplayInfo]:
        return list_displays()

    @staticmethod
    def devices() -> list[dict]:
        items: list[dict] = []
        for kind in (DeviceKind.DISPLAY, DeviceKind.CAMERA, DeviceKind.MICROPHONE):
            try:
                for device in enumerate_devices(kind):
                    items.append(
                        {
                            "kind": device.kind.value,
                            "name": device.name,
                            "id": device.identifier,
                            "default": device.is_default,
                        }
                    )
            except Exception:  # 单类枚举失败不影响其它类别
                continue
        return items

    def refresh_devices(self) -> None:
        self.devices_changed.emit(self.devices())

    def refresh_devices_async(self) -> None:
        """设备枚举可能卡在 ffmpeg dshow（最长 15s），放到后台线程避免窗口启动被拖住。"""
        if self._devices_loading:
            return
        self._devices_loading = True

        def run() -> None:
            try:
                items = self.devices()
            except Exception:
                items = []
            finally:
                self._devices_loading = False
            self.devices_changed.emit(items)

        threading.Thread(target=run, name="device-enum", daemon=True).start()

    # ---- 启动 ----
    def start_host(self, settings: HostSettings, *, preferred_capture=False, portal=None) -> None:
        if "host" not in detect().desktop_roles:
            self.log.emit("当前平台不支持本机推流", "warn")
            return
        if self.running:
            self.log.emit("已有会话在运行，请先停止", "warn")
            return
        if not detect().is_windows:
            settings = replace(
                settings, capture_backend="auto", clipboard_enabled=False, gamepad_enabled=False
            )
        if portal is not None:
            if (
                detect().portal_mode == "none"
                or not portal.size
                or not portal.poll()
                or settings.transport != "webrtc"
                or settings.allow_inject
                and not portal.control
            ):
                raise ValueError("系统共享权限与会话不匹配")
        elif detect().portal_mode != "none":
            raise ValueError("Wayland 共享需要有效的系统屏幕共享权限")
        config, filters = _host_config(settings, portal.size if portal else None)
        self._portal = portal
        self._settings_snapshot = _diagnostic_settings(settings)
        self._preferred_capture = preferred_capture
        self._host_live = settings
        self._begin("host")
        settings = replace(
            settings,
            width=config.encode.width or settings.width,
            height=config.encode.height or settings.height,
        )
        self._host_live = settings
        self._worker = threading.Thread(
            target=self._run_rtc if settings.transport == "webrtc" else self._run_host,
            args=(config, filters, settings),
            name="host-session",
            daemon=True,
        )
        self._worker.start()

    def start_viewer(self, settings: ViewerSettings) -> None:
        if "viewer" not in detect().desktop_roles:
            self.log.emit("当前平台不支持观看", "warn")
            return
        roles = detect().desktop_roles
        if "controller" not in roles:
            settings = replace(
                settings, control_enabled=False, clipboard_enabled=False, gamepad_enabled=False
            )
        elif detect().platform.value == "linux":
            # Linux keyboard/mouse input is supported, while clipboard and gamepad
            # transports remain Windows-only in this release.
            settings = replace(settings, clipboard_enabled=False, gamepad_enabled=False)
        if self.running:
            self.log.emit("已有会话在运行，请先停止", "warn")
            return
        self._settings_snapshot = _diagnostic_settings(settings)
        self._viewer_live = settings
        self._begin("viewer")
        config = _viewer_config(settings)
        self._worker = threading.Thread(
            target=self._run_rtc if settings.transport == "webrtc" else self._run_viewer,
            args=(config, [], settings) if settings.transport == "webrtc" else (config, settings),
            name="viewer-session",
            daemon=True,
        )
        self._worker.start()

    def expect_stop(self, *, stop_media=True) -> None:
        self._expected_stop.set()
        self.set_input_focus(False)
        if stop_media:
            self._stop.set()
        self._clear_frames()

    def stop(self) -> None:
        self.set_input_focus(False)
        self._clear_frames()
        if not self.running:
            self._stop_control()
            return
        self._stop.set()
        pipeline = self._pipeline
        self.state_changed.emit("stopping", "正在停止…")
        if pipeline is not None and hasattr(pipeline, "stop"):
            try:
                pipeline.stop()
            except Exception:
                pass
        self._stop_control()

    # ---- 内部：公共 ----
    def _begin(self, mode: str) -> None:
        self.failure_id = ""
        self.failure_message = ""
        self.failure_details = {}
        self._input_error_id = ""
        self._mode = mode
        self._progress_supported = False
        self._expected_stop.clear()
        self._stop.clear()
        self._clear_frames()
        self._presented = 0
        self._video_metrics = VideoMetrics()
        self._stats = SessionStats()
        while not self._rtc_inbox.empty():
            self._rtc_inbox.get_nowait()
        self._rtc_ready.clear()
        self._started_at = time.monotonic()
        self.state_changed.emit("running", "正在启动…")
        self.stats_changed.emit(self._stats)

    def _finish(self, reason: str = "") -> None:
        self._stop.set()
        if self._stats_worker is not None:
            self._stats_worker.join(timeout=2)
            self._stats_worker = None
        self._stop_clipboard()
        self._stop_gamepad()
        self._stop_control()
        if self._control_worker is not None:
            self._control_worker.join(timeout=2)
            self._control_worker = None
        self._input_session = None
        if self._injector is not None:
            self._injector.close()
            self._injector = None
        self._pipeline = None
        self._session_audio = None
        self._host_live = None
        self._portal = None
        self._viewer_live = None
        self._mode = ""
        self.state_changed.emit("idle", reason)
        if self._started_at:
            self._stats.elapsed_s = round(time.monotonic() - self._started_at, 1)
        self.stats_changed.emit(self._stats)

    def record_failure(self, error: BaseException | str) -> None:
        context = {
            **self.error_context,
            "role": self._mode,
            "settings": self._settings_snapshot,
            "codec": getattr(self._pipeline, "process_diagnostics", None),
        }
        self.failure_id = save_error(error, fault_id=self.failure_id, context=context)
        if not self.failure_message:
            self.failure_message = str(error)
            self.failure_details = error_details(error)

    def _stats_loop(self, source, *, is_host: bool) -> None:
        """每秒把管线统计搬到界面（读取失败不影响主流程）。"""
        previous_time = time.monotonic()
        previous_frames = previous_bytes = 0
        while not self._stop.wait(1.0):
            try:
                stats = getattr(source, "stats", None)
                if stats is None:
                    continue
                if is_host:
                    self._stats.frames_in = getattr(stats, "frames_captured", self._stats.frames_in)
                    self._stats.frames_out = getattr(
                        stats, "frames_encoded", self._stats.frames_out
                    )
                    self._stats.bytes_out = getattr(stats, "bytes_written", self._stats.bytes_out)
                    self._stats.key_frames = stats.keyframes
                else:
                    self._stats.frames_in = getattr(stats, "packets_read", self._stats.frames_in)
                    self._stats.frames_out = getattr(
                        stats, "frames_decoded", self._stats.frames_out
                    )
                    self._stats.key_frames = stats.keyframes
                    self._stats.bytes_out = stats.bytes_read
                now = time.monotonic()
                interval = max(0.001, now - previous_time)
                frames = self._stats.frames_out if is_host else self._presented
                self._stats.fps = (frames - previous_frames) / interval
                self._stats.bitrate_kbps = (
                    (self._stats.bytes_out - previous_bytes) * 8 / interval / 1000
                )
                previous_time, previous_frames, previous_bytes = now, frames, self._stats.bytes_out
                self._stats.extra["sampled_at"] = now
                self._stats.extra["encoder" if is_host else "decoder"] = stats.extra.get(
                    "encoder" if is_host else "decoder", "--"
                )
                self._stats.extra["codec"] = source.stream.codec.value if source.stream else "--"
                inprocess = "decode_call_ms" in stats.extra
                values = list(
                    stats.extra.get("decode_call_ms" if inprocess else "decode_output_ms", [])
                )
                self._stats.extra["decode_label"] = "解码" if inprocess else "输出等待"
                if values:
                    self._stats.extra["decode_ms"] = sum(values[-120:]) / len(values[-120:])
                if (
                    is_host
                    and self._control is not None
                    and self._control.state == ChannelState.OPEN
                ):
                    self._control.send_command(
                        ControlCommand(
                            "host_stats",
                            {
                                "encoder": stats.extra.get("encoder", "--"),
                            },
                        )
                    )
                self._stats.media_seconds = round(getattr(stats, "media_seconds", 0.0), 2)
                self._stats.elapsed_s = round(time.monotonic() - self._started_at, 1)
                self.stats_changed.emit(replace(self._stats, extra=dict(self._stats.extra)))
            except Exception:
                continue

    # ---- 内部：主机 ----
    def receive_rtc(self, description):
        try:
            self._rtc_inbox.put_nowait(description)
        except queue.Full:
            self.record_failure("WebRTC 信令积压超限")
            self.state_changed.emit("error", "WebRTC 信令积压超限")

    def _run_rtc(self, config, filters, settings):
        import asyncio

        from backend.transport.webrtc.peer_connection import RtcSession

        self._capture_region = config.capture.clamped_region()
        runtime = None

        async def run():
            nonlocal runtime
            renderer = _QtRenderer(self._frame_sink()) if self._mode == "viewer" else None
            runtime = RtcSession(self, config, settings, renderer)
            self._rtc_runtime = runtime
            if detect().is_windows and (
                (self._mode == "host" and settings.allow_inject)
                or (self._mode == "viewer" and settings.control_enabled)
            ):
                self._start_clipboard()
                self._start_gamepad_host() if self._mode == "host" else self._start_gamepad_viewer()
            try:
                await runtime.run()
            finally:
                if not runtime._closing:
                    await runtime.close()

        try:
            asyncio.run(run())
        except Exception as exc:
            # Runtime failures set the stop event to wake its loop.
            if not self._expected_stop.is_set() and (
                runtime is not None and runtime._failure or not self._stop.is_set()
            ):
                self.record_failure(exc)
                self.log.emit(f"WebRTC 会话失败：{exc}", "error")
                self.state_changed.emit("error", str(exc))
        finally:
            self._rtc_runtime = None
            self._finish("WebRTC 已停止")

    def _run_host(self, config: AppConfig, filters: list, settings: HostSettings) -> None:
        runtime = None
        self._capture_region = config.capture.clamped_region()
        try:
            _probe, registry = prepare_environment(config)
            runtime = build_send_resources(config, registry)
            pipeline = runtime.get("pipeline")
            self._pipeline = pipeline
            self._session_audio = runtime.get("audio")
            if self._stop.is_set():
                return

            tap = _PreviewTap(self._frame_sink())
            pipeline.filters.extend([*filters, tap])

            self.log.emit(
                f"主机模式已启动：{config.transport.kind} · {settings.width}x{settings.height}"
                f"@{settings.fps:g} · {settings.bitrate_kbps}kbps · 编码器 {config.encode.encoder}",
                "info",
            )
            self._stats_worker = threading.Thread(
                target=self._stats_loop, args=(pipeline,), kwargs={"is_host": True}, daemon=True
            )
            self._stats_worker.start()
            self.host_prepared.emit()

            stats = pipeline.run()
            self.log.emit(f"发送结束：{stats.summary()}", "info")
            self._stats.bytes_out = getattr(stats, "bytes_written", self._stats.bytes_out)
        except Exception as exc:
            if not self._stop.is_set():
                self.record_failure(exc)
                self.log.emit(f"主机模式失败：{exc}", "error")
                self.state_changed.emit("error", str(exc))
        finally:
            if runtime is not None:
                runtime.close()
            self._finish("发送已停止")

    def _run_viewer(self, config: AppConfig, settings: ViewerSettings) -> None:
        runtime = None
        try:
            _probe, registry = prepare_environment(config)
            runtime = build_receive_resources(config, registry)
            pipeline = runtime.get("pipeline")
            self._pipeline = pipeline
            self._session_audio = runtime.get("audio")
            if self._stop.is_set():
                return

            pipeline.renderer = _QtRenderer(self._frame_sink())

            self.log.emit(f"观看模式已启动：{settings.file_path}", "info")
            self._stats_worker = threading.Thread(
                target=self._stats_loop, args=(pipeline,), kwargs={"is_host": False}, daemon=True
            )
            self._stats_worker.start()

            stats = pipeline.run()
            self.log.emit(f"接收结束：{stats.summary()}", "info")
        except Exception as exc:
            if not self._stop.is_set():
                self.record_failure(exc)
                self.log.emit(f"观看模式失败：{exc}", "error")
                self.state_changed.emit("error", str(exc))
        finally:
            if runtime is not None:
                runtime.close()
            self._finish("接收已停止")

    @property
    def capture_backends(self) -> tuple[str, ...]:
        return self.capture_backends_for(self._host_live.display_index if self._host_live else 0)

    def capture_backends_for(self, display_index: int) -> tuple[str, ...]:
        info = detect()
        if "host" not in info.desktop_roles:
            return ()
        if not info.is_windows:
            return ("auto",)
        from backend.media.video.capture.windows.dxgi_capture import target_display

        # 协商时还未启动采集；会话中只看原区域，不能因显示器顺序变化而跳屏。
        region = self._capture_region if self._host_live else None
        if region is None:
            region = _display_region(display_index)
        # 当前进程的输出归属不能代表独立采集进程的能力。协商阶段不启动采集器。
        return ("auto", *WINDOWS_CAPTURE_BACKENDS) if target_display(region) else ("auto",)

    @property
    def actual_capture(self):
        return getattr(getattr(self._pipeline, "capture", None), "backend", "")

    def mobile_picture(self, picture: dict) -> dict:
        if not self._host_live or not self._host_live.mobile_session or not self._capture_region:
            raise ValueError("无法确定当前屏幕范围")
        width, height = mobile_dimensions(picture["width"], picture["height"], self._capture_region)
        return dict(picture, width=width, height=height)

    def update_live(self, revision, picture, selection, viewer=None, *, capture_backend=None):
        if self._live_worker is not None and self._live_worker.is_alive():
            raise RuntimeError("正在应用上一组设置")
        runtime, pipeline = self._rtc_runtime, self._pipeline
        mode = self._mode
        snapshot = {key: picture[key] for key in PICTURE_KEYS}
        if capture_backend is not None:
            if mode != "host" or runtime is None or capture_backend not in self.capture_backends:
                raise ValueError("当前屏幕不支持此采集方式")
            previous_capture = self.actual_capture
            snapshot["capture_backend"] = capture_backend

        def wait(future):
            try:
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if self._stop.is_set() or pipeline is not self._pipeline:
                        future.cancel()
                        raise RuntimeError("会话已结束")
                    try:
                        return future.result(timeout=0.1)
                    except TimeoutError:
                        if future.done():
                            raise
                raise TimeoutError()
            except TimeoutError:
                future.cancel()
                raise RuntimeError("会话内设置更新超时")

        def run():
            reason = ""
            try:
                if mode == "host":
                    unchanged = (
                        self._host_live is not None
                        and all(getattr(self._host_live, k) == v for k, v in snapshot.items())
                        and self._host_live.encoder == selection["encoder"]
                    )
                    if unchanged:
                        pass
                    elif runtime is not None:
                        import asyncio

                        wait(
                            asyncio.run_coroutine_threadsafe(
                                runtime.reconfigure(snapshot, selection), runtime.loop
                            )
                        )
                    else:
                        previous = self._host_live
                        old = {k: getattr(previous, k) for k in snapshot}
                        capture_changed = any(
                            old[k] != snapshot[k] for k in ("width", "height", "fps")
                        )
                        try:
                            if capture_changed:
                                wait(pipeline.request_update(snapshot))
                            stream = pipeline.stream.copy_with(
                                width=snapshot["width"],
                                height=snapshot["height"],
                                framerate=snapshot["fps"],
                            )
                            config = replace(
                                pipeline.encode_config,
                                width=snapshot["width"],
                                height=snapshot["height"],
                                framerate=snapshot["fps"],
                                bitrate_kbps=snapshot["bitrate_kbps"],
                                encoder=selection["encoder"],
                            )
                            wait(pipeline.encoder.request_update(stream, config))
                        except Exception:
                            if capture_changed:
                                wait(pipeline.request_update(old))
                            raise
                        pipeline.stream, pipeline.encode_config = stream, config
                        pipeline.stats.extra["encoder"] = selection["encoder"]
                        self._host_live = replace(
                            previous, **snapshot, encoder=selection["encoder"]
                        )
                else:
                    current = self._viewer_live
                    if selection["decoder"] != current.decoder:
                        from backend.registry.codec_registry import build_default_registry

                        registry = build_default_registry(current.ffmpeg_path)
                        decoder = (
                            runtime._receiver_cleanup.decoder
                            if runtime is not None
                            else pipeline._decoder
                        )
                        config = replace(decoder.config, decoder=selection["decoder"])
                        future = decoder.request_switch(
                            lambda: registry.create_decoder(
                                current.stream_codec, selection["decoder"], decoder.stream, config
                            )
                        )
                        if runtime is not None:
                            runtime._receiver_cleanup.request_keyframe()
                        wait(future)
                    self._viewer_live = viewer
                    pipeline.stats.extra["decoder"] = selection["decoder"]
                    if runtime is not None:
                        runtime.settings = viewer
            except Exception as exc:
                reason = str(exc)
                if capture_backend is not None:
                    logger.warning(
                        "切换采集方式至 %s 失败：%s", capture_backend, exc, exc_info=True
                    )
                    reason = "无法应用所选采集方式"
                    if previous_capture and self.actual_capture == previous_capture:
                        reason += "，已保留原采集方式"
                self.log.emit(f"设置未应用，保留原参数：{reason}", "warn")
            if pipeline is self._pipeline and not self._stop.is_set():
                self._live_worker = None
                self.live_updated.emit(revision, reason)

        self._live_worker = threading.Thread(target=run, name="session-settings", daemon=True)
        self._live_worker.start()

    def _start_control_server(self, settings: HostSettings) -> None:
        def run() -> None:
            try:
                channel = TcpControlChannel(
                    "0.0.0.0", settings.control_port, server_side=True, timeout_s=30.0
                )
                self._control = channel
                self._input_session = InputSession(
                    self._inject_remote_input, notify=channel.send_command
                )
                channel.on_message(
                    lambda message: self._on_remote_input(message, settings)
                    if self._control is channel and not self._stop.is_set()
                    else None
                )
                self.control_changed.emit(f"等待控制端连接 :{settings.control_port}")
                channel.open()
                if settings.motion_port and settings.session_token:
                    from backend.control_channel.udp_motion import UdpMotionChannel

                    motion = UdpMotionChannel(
                        "0.0.0.0",
                        settings.motion_port,
                        settings.session_token,
                        lambda event: self._on_remote_input(event, settings),
                        server=True,
                        peer=self.error_context.get("peer") or None,
                    )
                    motion.open()
                    channel.motion = motion
                self.control_changed.emit(f"控制端已接入 :{settings.control_port}")
                while not self._stop.wait(0.05) and channel.state == ChannelState.OPEN:
                    try:
                        capture = getattr(self._pipeline, "capture", None)
                        channel.send_command(
                            ControlCommand(
                                "cursor",
                                getattr(
                                    capture,
                                    "cursor_state",
                                    {
                                        "mode": getattr(capture, "cursor_mode", "smart"),
                                        "visible": getattr(capture, "cursor_visible", None),
                                    },
                                ),
                            )
                        )
                        if self._input_session is not None:
                            self._input_session.watchdog()
                    except Exception as exc:
                        self._input_failure(exc)
            except Exception as exc:
                if not self._stop.is_set():
                    save_error(
                        exc,
                        context={
                            **self.error_context,
                            "stage": "control",
                            "settings": self._settings_snapshot,
                        },
                    )
                    self.log.emit(f"控制通道异常：{exc}", "warn")
                    self.control_changed.emit("控制通道未连接")
            finally:
                self._release_remote_input()

        self._control_worker = threading.Thread(target=run, name="control-server", daemon=True)
        self._control_worker.start()

    def _start_control_client(self, settings: ViewerSettings) -> None:
        def run() -> None:
            try:
                deadline = time.monotonic() + 10.0
                while not self._stop.is_set():
                    channel = TcpControlChannel(
                        settings.control_host, settings.control_port, timeout_s=2.0
                    )
                    self._control = channel
                    channel.on_message(
                        lambda message: self._on_remote_event(message, settings)
                        if self._control is channel and not self._stop.is_set()
                        else None
                    )
                    try:
                        channel.open()
                        break
                    except Exception:
                        channel.close()
                        if time.monotonic() >= deadline:
                            raise
                        self._stop.wait(0.2)
                if self._stop.is_set():
                    return
                if settings.motion_port and settings.session_token:
                    from backend.control_channel.udp_motion import UdpMotionChannel

                    motion = UdpMotionChannel(
                        settings.control_host,
                        settings.motion_port,
                        settings.session_token,
                        lambda _: None,
                    )
                    motion.open()
                    channel.motion = motion
                self.control_changed.emit(
                    f"已连接控制通道 {settings.control_host}:{settings.control_port}"
                )
                self.input_available.emit(True)
                channel.send_command(
                    ControlCommand("mouse_mode", {"mode": mouse_mode(settings.mouse_mode)})
                )
                while not self._stop.wait(0.5) and channel.state == ChannelState.OPEN:
                    if not self.input_heartbeat(channel):
                        channel.send_ping()
            except Exception as exc:
                if not self._stop.is_set():
                    save_error(
                        exc,
                        context={
                            **self.error_context,
                            "stage": "control",
                            "settings": self._settings_snapshot,
                        },
                    )
                    self.log.emit(f"控制通道连接失败：{exc}", "warn")
                    self.control_changed.emit("控制通道未连接")
            finally:
                self.set_input_focus(False)
                self.input_available.emit(False)

        self._control_worker = threading.Thread(target=run, name="control-client", daemon=True)
        self._control_worker.start()

    def set_control_enabled(self, enabled: bool, settings: ViewerSettings) -> None:
        enabled = enabled and "controller" in detect().desktop_roles
        settings.control_enabled = enabled
        if self._viewer_live is not None:
            self._viewer_live.control_enabled = enabled
        if not enabled:
            self.set_input_focus(False)

    def set_host_control(self, enabled: bool) -> None:
        if self._host_live is not None:
            self._host_live.allow_inject = enabled
            desktop_extras = enabled and detect().is_windows and not self._host_live.mobile_session
            self._host_live.gamepad_enabled = desktop_extras
            self._host_live.clipboard_enabled = desktop_extras
            if desktop_extras:
                self._start_clipboard()
                self._start_gamepad_host()
            elif not enabled:
                self._release_remote_input()
                self._stop_clipboard()
                self._stop_gamepad()

    def _reset_input_progress(self):
        self._last_report = self._beat_at = self._motion_at = time.monotonic()
        self._last_seq = self._last_beat = self._moves_sent = 0
        self._last_motion = 0.0
        self._received_moves = self._merged_moves = 0
        self._retry_at = self._recover_until = 0.0
        self._recovery_started = self._recovery_attempts = 0
        self._stall_pending = False

    def _input_progress(self, progress):
        if not isinstance(progress, dict) or not all(
            type(progress.get(k)) is int for k in ("epoch", "seq", "beats")
        ):
            return
        with self._input_lock:
            self._progress_supported = True
            self._last_report = now = time.monotonic()
            self._stats.extra["input_remote"] = progress
            if self._input_captured and progress["epoch"] == self._input_epoch:
                if (
                    self._recovering
                    and progress.get("active") is True
                    and progress["beats"] > 0
                    and progress["seq"] == 0
                ):
                    self.input_recovery.emit(
                        self._control,
                        ControlCommand(
                            "input_ready",
                            {"epoch": self._input_epoch, "source": "progress", "received_at": now},
                        ),
                    )
                if progress["beats"] > self._last_beat:
                    self._last_beat, self._beat_at = progress["beats"], now
                if self._last_seq < progress["seq"] <= self._moves_sent:
                    self._last_seq, self._motion_at = progress["seq"], now

    def _input_stall(self, now):
        if not self._progress_supported:
            return None
        if now - self._last_report >= 2:
            return "进度回传中断"
        if now - self._beat_at >= 2:
            return "心跳无进展"
        if (
            self._moves_sent - self._last_seq >= 3
            and now - self._last_motion < 0.5
            and now - self._motion_at >= 1
        ):
            return "移动无进展"

    def input_heartbeat(self, channel) -> bool:
        with self._input_lock:
            if not self._input_captured or channel is not self._control:
                return False
            now = time.monotonic()
            if self._recovering:
                if now >= self._recover_until:
                    self._end_recovery(channel)
                    return False
                if now >= self._retry_at:
                    self._retry_at = now + (0.1 if now - self._recovery_started < 0.2 else 0.5)
                    self.input_recovery.emit(
                        channel, ControlCommand("input_retry", {"epoch": self._input_epoch})
                    )
                return True
            reason = self._input_stall(now)
            if reason and not self._stall_pending:
                self._stall_pending = True
                self.input_recovery.emit(
                    channel, ControlCommand("input_stalled", {"epoch": self._input_epoch})
                )
                return True
            channel.send_command(
                ControlCommand("input_focus", {"active": True, "epoch": self._input_epoch})
            )
            return True

    def _end_recovery(self, channel):
        self.set_input_focus(False)
        self.log.emit("输入恢复超时，已释放控制。点击画面可重新接管。", "warn")
        self.input_recovery.emit(
            channel, ControlCommand("input_timeout", {"epoch": self._input_epoch})
        )

    def recover_input(self, channel, message, allowed: bool) -> None:
        # The UI may have released capture or switched peers since the signal was queued.
        with self._input_lock:
            if (
                channel is not self._control
                or not self._input_captured
                or self._stop.is_set()
                or channel.state != ChannelState.OPEN
                or self._mode != "viewer"
                or message.args["epoch"] != self._input_epoch
            ):
                return
            if not allowed or not self._viewer_can_control():
                self.set_input_focus(False)
                return
            now = time.monotonic()
            if self._recovering and now >= self._recover_until:
                self._end_recovery(channel)
                return
            if message.name == "input_ready":
                if self._recovering:
                    received = message.args.get("received_at", now)
                    self._stats.extra["input_recovery"] = dict(
                        epoch=self._input_epoch,
                        attempts=self._recovery_attempts,
                        source=message.args.get("source", "ready"),
                        wait_ms=round((received - self._recovery_started) * 1000, 2),
                        ui_ms=round((now - received) * 1000, 2),
                    )
                    self._recovering = False
                    self._beat_at = self._motion_at = self._last_report = now
                    latest, self._pending_position = self._pending_position, None
                    logger.info("输入恢复成功 epoch=%d", self._input_epoch)
                    if latest is not None:
                        self.send_input(latest)
                return
            if message.name == "input_retry":
                if not self._recovering:
                    return
            else:
                if self._recovering:
                    return
                reason = self._input_stall(now) if message.name == "input_stalled" else "心跳超时"
                self._stall_pending = False
                if not reason:
                    return
                logger.info(
                    "重新申请接管 原因=%s 失效epoch=%d 已发移动=%d",
                    reason,
                    self._input_epoch,
                    self._moves_sent,
                )
                latest = self._motion_sender.latest
                if (
                    latest
                    and latest.extra.get("epoch") == self._input_epoch
                    and latest.extra.get("coordinates") == "normalized"
                    and self._moves_sent > self._last_seq
                ):
                    self._pending_position = latest
                self._input_epoch += 1
                self._reset_input_progress()
                self._recovering = True
                self._recovery_started = now
                self._recover_until = now + 2
                self._retry_at = now + (0.05 if message.name == "input_expired" else 0.125)
            try:
                self._recovery_attempts += 1
                args = {"active": True, "epoch": self._input_epoch, "recover": True}
                if self._recovery_attempts > 1:
                    args["retry"] = True
                channel.send_command(ControlCommand("input_focus", args))
            except (ElinkError, OSError, RuntimeError) as exc:
                self._input_send_failed(exc)

    def _active_viewer_channel(self, channel) -> bool:
        return (
            channel is not None
            and channel is self._control
            and channel.state == ChannelState.OPEN
            and self._mode == "viewer"
        )

    def _input_available(self) -> bool:
        return (
            self._active_viewer_channel(self._control)
            and not getattr(self, "stop_expected", False)
            and not self._stop.is_set()
        )

    def _viewer_can_control(self) -> bool:
        viewer = self._viewer_live
        return viewer is not None and viewer.control_enabled and self._input_available()

    def _input_send_failed(self, exc: Exception) -> None:
        # Release this epoch, not the channel. The UI can recapture after a transient failure.
        self.set_input_focus(False)
        self._input_failure(exc)
        self.input_available.emit(self._input_available())

    def input_released(self, channel) -> bool:
        with self._input_lock:
            return channel is self._control and not self._input_captured

    def input_snapshot(self) -> dict[str, int | bool]:
        with self._input_lock:
            return {
                "epoch": self._input_epoch,
                "generated": self._received_moves,
                "merged": self._merged_moves,
                "sent": self._moves_sent,
                "recovering": self._recovering,
            }

    def set_input_focus(self, active: bool) -> bool:
        with self._input_lock:
            channel = self._control
            if active and not self._viewer_can_control():
                return False
            if active == self._input_captured:
                return True
            if not active:
                logger.info("主控释放 epoch=%d 已发移动=%d", self._input_epoch, self._moves_sent)
            self._reset_input_progress()
            self._recovering = False
            self._pending_position = None
            self._input_captured = active
            self._input_epoch += 1
            if active:
                logger.info("主控接管 epoch=%d", self._input_epoch)
            try:
                if self._active_viewer_channel(channel):
                    channel.send_command(
                        ControlCommand(
                            "input_focus",
                            {
                                "active": active,
                                "epoch": self._input_epoch,
                            },
                        )
                    )
            except (ElinkError, OSError, RuntimeError) as exc:
                self._input_captured = False
                self._input_failure(exc)
                return False
            return True

    def send_input(self, event: InputEvent) -> bool:
        with self._input_lock:
            if not self._input_captured or self._control is None:
                return False
            if not self._viewer_can_control():
                self.set_input_focus(False)
                self.input_available.emit(self._input_available())
                return False
            if event.event_type == EventType.MOUSE_MOVE:
                self._received_moves += 1
            if self._recovering:
                if (
                    event.event_type == EventType.MOUSE_MOVE
                    and event.extra.get("coordinates") == "normalized"
                ):
                    self._merged_moves += int(self._pending_position is not None)
                    self._pending_position = event
                return True
            try:
                event.extra = {**event.extra, "epoch": self._input_epoch}
                send = self._control.send_event
                if event.event_type == EventType.MOUSE_MOVE:
                    now = time.monotonic()
                    if self._moves_sent == self._last_seq or now - self._last_motion >= 0.5:
                        self._motion_at = now
                    self._last_motion = now
                    event = self._motion_sender.prepare(event)
                    # The first absolute position must not overtake input_focus.
                    if (
                        event.extra["motion_seq"] == 1
                        and event.extra.get("coordinates") == "normalized"
                    ):
                        send = getattr(self._control, "send_reliable_event", send)
                elif event.event_type in {EventType.MOUSE_BUTTON, EventType.MOUSE_WHEEL}:
                    latest = self._motion_sender.latest
                    if latest is not None and latest.extra.get("epoch") == self._input_epoch:
                        reliable = getattr(
                            self._control, "send_reliable_event", self._control.send_event
                        )
                        reliable(latest)
                send(event)
                self._moves_sent += event.event_type == EventType.MOUSE_MOVE
                return True
            except (ElinkError, OSError, RuntimeError, TypeError, ValueError) as exc:
                logger.warning(
                    "输入发送失败 epoch=%d 已发移动=%d", self._input_epoch, self._moves_sent
                )
                self._input_send_failed(exc)
                return False

    def _input_failure(self, exc: Exception) -> None:
        self._input_error_id = save_error(
            exc, fault_id=self._input_error_id, context={**self.error_context, "stage": "input"}
        )
        self.log.emit(f"远控输入失败：{exc}", "warn")

    def _ensure_remote_injector(self) -> bool:
        if self._injector is not None:
            return True
        if "host" not in detect().desktop_roles:
            return False
        try:
            if detect().platform.value == "linux":
                if self._portal is not None:
                    from backend.input_injection.linux.portal_input import PortalInjector

                    self._injector = PortalInjector(self._portal)
                else:
                    from backend.input_injection.linux.xtest_inject import XTestInjector

                    injector = XTestInjector(region=self._capture_region)
                    injector.open()
                    self._injector = injector
            else:
                from backend.input_injection.windows.send_input import SendInputInjector

                self._injector = SendInputInjector(region=self._capture_region)
            return True
        except Exception as exc:
            self._input_failure(exc)
            return False

    def mobile_touch_available(self) -> bool:
        return (
            detect().is_windows
            and self._ensure_remote_injector()
            and self._injector.touch_available()
        )

    def _inject_remote_input(self, event: InputEvent) -> bool:
        if not self._ensure_remote_injector():
            return False
        injector = self._injector
        if injector is None:
            return False
        success = injector.inject(event)
        if success:
            self._stats.injected_events += 1
        return success

    def _release_remote_input(self) -> None:
        with self._input_lock:
            if self._input_session is not None:
                try:
                    self._input_session.release()
                except Exception as exc:
                    self._input_failure(exc)

    def _on_remote_input(self, message, settings: HostSettings) -> None:
        if self._host_live is not None:
            settings = self._host_live
        capture = getattr(self._pipeline, "capture", None)
        wake = getattr(capture, "wake", None)
        if settings.mobile_session:
            if not settings.allow_inject:
                return
            if isinstance(message, ControlCommand) and message.name != "input_focus":
                return
        if isinstance(message, ControlCommand):
            if message.name == "mouse_mode":
                capture = getattr(self._pipeline, "capture", None)
                if capture is not None:
                    capture.cursor_mode = mouse_mode(message.args.get("mode"))
                    if wake:
                        wake()
                return
            if (
                message.name == "input_focus"
                and isinstance(message.args, dict)
                and message.args.get("active") is True
                and settings.allow_inject
                and detect().platform.value == "linux"
                and not self._ensure_remote_injector()
            ):
                return
            if (
                self._input_session is not None
                and isinstance(message.args, dict)
                and (settings.allow_inject or not message.args.get("active"))
            ):
                try:
                    if (
                        self._input_session.receive(message)
                        and message.args.get("recover")
                        and wake
                    ):
                        wake()
                except Exception as exc:
                    self._input_failure(exc)
            return
        if not isinstance(message, InputEvent) or not settings.allow_inject:
            return
        if message.event_type is EventType.CLIPBOARD:
            if settings.clipboard_enabled and self._clipboard is not None:
                self._clipboard.apply_remote(message.text)
            return
        if message.event_type is EventType.GAMEPAD:
            if not settings.gamepad_enabled:
                return
            extra = message.extra or {}
            if "values" in extra and self._pads is not None:
                try:
                    self._pads.update(int(extra.get("index", 0)), list(extra["values"]))
                except Exception as exc:
                    self.log.emit(f"手柄注入失败：{exc}", "warn")
            return
        try:
            if self._input_session is not None:
                if self._input_session.receive(message) and wake:
                    wake()
        except Exception as exc:
            self._input_failure(exc)
            self._release_remote_input()

    # ---- 内部：剪贴板 ----
    def _start_clipboard(self) -> None:
        if not detect().is_windows:
            return
        if self._clipboard is not None and self._clipboard.running:
            return
        bridge = ClipboardBridge(self._send_clipboard)
        bridge.start()
        self._clipboard = bridge
        if bridge.running:
            self.log.emit("剪贴板同步已开启（仅文本，最多 64000 字符）", "info")

    def _stop_clipboard(self) -> None:
        bridge = self._clipboard
        self._clipboard = None
        if bridge is not None:
            bridge.stop()

    def set_clipboard_enabled(self, enabled: bool) -> None:
        if enabled and detect().is_windows:
            self._start_clipboard()
        else:
            self._stop_clipboard()

    def _send_clipboard(self, text: str) -> None:
        channel = self._control
        if channel is None:
            return
        try:
            channel.send_event(InputEvent(event_type=EventType.CLIPBOARD, text=text))
        except Exception:
            return

    def _on_remote_event(self, message, settings: ViewerSettings) -> None:
        if isinstance(message, ControlCommand):
            if message.name in {"input_expired", "input_ready"}:
                if isinstance(message.args, dict) and type(message.args.get("epoch")) is int:
                    self.input_recovery.emit(
                        self._control,
                        ControlCommand(
                            message.name,
                            {"epoch": message.args["epoch"], "received_at": time.monotonic()},
                        ),
                    )
            elif message.name == "cursor":
                self._input_progress(message.args.get("input_progress"))
                self.cursor_changed.emit(message.args)
            elif message.name == "host_stats":
                self._stats.extra["encoder"] = str(message.args.get("encoder", "--"))
                if isinstance(message.args.get("video"), dict):
                    self._stats.extra["host_video"] = message.args["video"]
                self._stats.extra["host_sampled_at"] = time.monotonic()
                rtt = message.args.get("rtt_ms")
                if isinstance(rtt, (int, float)) and rtt >= 0:
                    self._stats.extra.update(rtt_ms=rtt, rtt_sampled_at=time.monotonic())
            return
        if not isinstance(message, InputEvent):
            return
        if message.event_type is EventType.CLIPBOARD:
            if settings.clipboard_enabled and self._clipboard is not None:
                self._clipboard.apply_remote(message.text)
        elif message.event_type is EventType.GAMEPAD:
            extra = message.extra or {}
            poller = self._pad_poll
            if poller is not None and "left" in extra and "right" in extra:
                try:
                    poller.set_rumble(
                        int(extra.get("index", 0)), int(extra["left"]), int(extra["right"])
                    )
                except Exception:
                    pass

    # ---- 内部：手柄 ----
    def set_mouse_mode(self, mode: str) -> None:
        self.set_input_focus(False)
        channel = self._control
        if channel is not None and channel.state == ChannelState.OPEN:
            channel.send_command(ControlCommand("mouse_mode", {"mode": mouse_mode(mode)}))

    def _start_gamepad_host(self) -> None:
        if not sys.platform.startswith("win") or self._pads is not None:
            return
        try:
            if self._host_live is not None and self._host_live.gamepad_backend == "elinkpad":
                from backend.input_injection.windows.elinkpad import ElinkPads

                self._pads = ElinkPads(
                    feedback=lambda value: self._gamepad_feedback(
                        value["index"], value["left"], value["right"]
                    ),
                    notify=lambda message: self.log.emit(message, "info"),
                )
                self.log.emit("手柄注入使用 ElinkPad 实验后端（单手柄）", "info")
                return
            from backend.input_injection.windows.vigem import VirtualPads

            self._pads = VirtualPads(
                resource_dir() / "ViGEmClient.dll", feedback=self._gamepad_feedback
            )
            self.log.emit("手柄注入已开启（ViGEmBus / Xbox 360 兼容）", "info")
        except Exception as exc:
            self._pads = None
            self.log.emit(f"手柄注入不可用：{exc}", "warn")

    def _start_gamepad_viewer(self) -> None:
        if not sys.platform.startswith("win") or self._pad_poll is not None:
            return
        try:
            from backend.input_capture.windows.xinput import XInputPoller

            poller = XInputPoller(self._send_gamepad)
            if poller.start():
                self._pad_poll = poller
                self.log.emit("手柄转发已开启（XInput，最多 4 个手柄）", "info")
            else:
                self.log.emit("未找到 XInput 运行库，手柄转发不可用", "warn")
        except Exception as exc:
            self._pad_poll = None
            self.log.emit(f"手柄采集失败：{exc}", "warn")

    def _stop_gamepad(self) -> None:
        poller, self._pad_poll = self._pad_poll, None
        if poller is not None:
            try:
                poller.stop()
            except Exception:
                pass
        pads, self._pads = self._pads, None
        if pads is not None:
            try:
                pads.close()
            except Exception:
                pass

    def set_gamepad_enabled(self, enabled: bool, settings: ViewerSettings | HostSettings) -> None:
        if enabled and "controller" in detect().desktop_roles:
            if self._mode == "viewer":
                self._start_gamepad_viewer()
            elif self._mode == "host":
                self._start_gamepad_host()
        elif self._mode == "viewer":
            if self._pad_poll is not None:
                self._stop_gamepad()
        elif self._mode == "host":
            if self._pads is not None:
                self._stop_gamepad()

    def _send_gamepad(self, index: int, values: list[int]) -> None:
        channel = self._control
        if channel is None:
            return
        try:
            channel.send_event(
                InputEvent(
                    event_type=EventType.GAMEPAD,
                    extra={"index": int(index), "values": [int(value) for value in values]},
                )
            )
        except Exception:
            return

    def _gamepad_feedback(self, index: int, left: int, right: int) -> None:
        channel = self._control
        if channel is None:
            return
        try:
            channel.send_event(
                InputEvent(
                    event_type=EventType.GAMEPAD,
                    extra={"index": int(index), "left": int(left), "right": int(right)},
                )
            )
        except Exception:
            return

    def _stop_control(self) -> None:
        self.set_input_focus(False)
        self._release_remote_input()
        control = self._control
        self._control = None
        if control is not None:
            try:
                control.close()
            except Exception:
                pass
        self.input_available.emit(False)

    def set_volume(self, volume: int):
        if self._viewer_live is not None:
            self._viewer_live.volume = volume
        output = self._audio_output
        if output is not None:
            output.volume = volume / 100
        if self._session_audio is not None:
            self._session_audio.volume = volume / 100
            if self._session_audio.playback is not None:
                self._session_audio.playback.volume = volume / 100

    # ---- 性能报告 ----
    def performance_report(self) -> dict:
        pipeline_stats = getattr(self._pipeline, "stats", None)
        audio = self._session_audio
        channel = self._control
        return build_report(
            mode=self._mode,
            settings=self._settings_snapshot,
            session=asdict(self._stats),
            extra=getattr(pipeline_stats, "extra", {}),
            audio=(
                {"packets": audio.packets, "frames": audio.frames, "failure": audio.failure}
                if audio is not None
                else {}
            ),
            control=channel.stats() if channel is not None else {},
        )

    def export_performance(self, path: Path) -> Path:
        report = self.performance_report()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        self.log.emit(f"性能报告已导出：{path}", "info")
        return path


# ---- 配置构造 ----
def _display_region(index: int) -> tuple[int, int, int, int] | None:
    if not detect().is_windows:
        from backend.media.device.display import _list_x11_displays

        displays = _list_x11_displays()
        if not 0 <= index < len(displays):
            raise RuntimeError("无法获取所选 X11 屏幕，请检查显示器连接")
        return displays[index].region
    displays = list_displays()
    if not displays:
        return None
    chosen = displays[min(index, len(displays) - 1)]
    return chosen.region


def mobile_dimensions(width: int, height: int, region: tuple) -> tuple[int, int]:
    scale = min(1.0, width / region[2], height / region[3])
    width, height = (round(side * scale) & ~1 for side in region[2:])
    if width < 320 or height < 240:
        raise ValueError("所选屏幕比例超出移动会话支持范围")
    return width, height


def _host_config(settings: HostSettings, portal_size=None) -> tuple[AppConfig, list]:
    region = (0, 0, *portal_size) if portal_size else _display_region(settings.display_index)
    config = AppConfig(mode="send")
    config.capture.backend = settings.capture_backend
    from .paths import data_dir

    config.capture.preference_file = str(data_dir() / "config" / "capture-preference.json")
    config.capture.region = region
    config.capture.fps = settings.fps
    config.encode.encoder = settings.encoder
    config.encode.codec = settings.codec
    config.encode.h264_baseline_31 = settings.mobile_session
    config.encode.preset = (
        "ultrafast"
        if settings.transport != "file" and settings.preset == "veryfast"
        else settings.preset
    )
    config.encode.realtime = settings.transport != "file"
    config.encode.bitrate_kbps = settings.bitrate_kbps
    config.encode.ffmpeg_path = settings.ffmpeg_path
    if config.encode.realtime:
        config.encode.on_demand_keyframes = True
    else:
        config.encode.gop = max(1, int(settings.fps * 2))
    config.transport.kind = settings.transport
    config.transport.path = settings.file_path
    config.audio.enabled = (
        detect().is_windows
        and settings.transport != "file"
        and (not settings.mobile_session or settings.mobile_audio)
    )
    config.validate()

    filters: list = []
    if region is not None:
        width = min(settings.width, region[2]) & ~1
        height = min(settings.height, region[3]) & ~1
        if settings.mobile_session:
            width, height = mobile_dimensions(width, height, region)
        config.encode.width, config.encode.height = width, height
        config.capture.width, config.capture.height = width, height
        if detect().is_windows and (width, height) != (region[2], region[3]):
            filters.append(Scaler(width, height))
    return config, filters


def _viewer_config(settings: ViewerSettings) -> AppConfig:
    config = AppConfig(mode="receive")
    config.transport.kind = settings.transport
    config.transport.path = settings.file_path
    config.encode.ffmpeg_path = settings.ffmpeg_path
    config.encode.realtime = settings.transport != "file"
    config.encode.codec = settings.stream_codec
    config.encode.decoder = settings.decoder
    if settings.transport != "file":
        config.encode.width = settings.stream_width
        config.encode.height = settings.stream_height
        config.encode.framerate = settings.stream_fps
    config.capture.fps = settings.stream_fps
    config.audio.enabled = settings.transport != "file"
    config.audio.muted = settings.volume == 0
    config.validate()
    return config


def ensure_output_dir(path: str) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
