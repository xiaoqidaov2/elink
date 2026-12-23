# Copyright (c) 2026 Elink contributors
"""Exercise an actual local remote session and record stage timings in out/."""

from __future__ import annotations

import argparse
import ctypes
import json
import math
import multiprocessing as mp
import socket
import sys
import tempfile
import threading
import time
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field, replace
from functools import partial, wraps
from itertools import islice, pairwise
from pathlib import Path
from statistics import mean
from typing import (
    TYPE_CHECKING,
    Literal,
    NotRequired,
    ParamSpec,
    Protocol,
    TypedDict,
    TypeGuard,
    TypeVar,
    runtime_checkable,
)
from unittest.mock import patch

import numpy as np
from PySide6.QtCore import QEvent, QPointF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QImage, QMouseEvent, QPainter, QSurfaceFormat
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWidgets import QApplication, QWidget

from backend.config.schema import VideoEncodeConfig
from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
from backend.media.frame import Frame, PixelFormat
from backend.media.lifecycle import media_resources
from backend.media.stream import CodecId, StreamInfo
from backend.media.video.codec import probe
from backend.media.video.codec.inprocess import InprocessDecoder, InprocessEncoder
from backend.media.video.codec.recovery import RecoveryPoint
from backend.pipeline.receive_pipeline import ReceivePipelineStats
from backend.pipeline.video_pipeline import VideoPipelineStats
from backend.registry.codec_registry import build_default_registry
from backend.transport.webrtc.media_track import DesktopTrack
from frontend.desktop.access import DesktopIdentity
from frontend.desktop.connection import DesktopConnection
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings
from frontend.desktop.ui.preview import PreviewWidget
from frontend.desktop.ui.video_surface import video_surface_format

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable, Iterator, Mapping, Sequence
    from multiprocessing.process import BaseProcess
    from multiprocessing.synchronize import Event
    from typing import TextIO

    from numpy.typing import NDArray

    from backend.config.schema import AppConfig
    from backend.control_channel.base import ControlChannel
    from backend.control_channel.protocol import Message
    from backend.media.packet import Packet
    from backend.media.video.codec.base import BaseDecoder, BaseEncoder
    from backend.transport.webrtc.media_track import ReceiverCleanup


def isolated_identities(
    root: Path, host_id: str, mode: str = "view"
) -> tuple[DesktopIdentity, DesktopIdentity]:
    """Issue an ephemeral issuer for one isolated benchmark.

    Returns:
        Host and viewer identities backed by certificates trusted only inside ``root``.

    """
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    now = datetime.now(UTC)
    issuer = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Elink loopback test CA")])
    template = (
        x509.CertificateBuilder()
        .issuer_name(name)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
    )
    ca = (
        template.subject_name(name)
        .public_key(issuer.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(issuer, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM

    def issue(role: str, scope: str) -> DesktopIdentity:
        store = DesktopIdentity(root / role)
        directory = store.managed = root / "issuer" / role
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = ec.generate_private_key(ec.SECP256R1())
        certificate = (
            template.subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, role)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .add_extension(
                x509.SubjectAlternativeName([x509.UniformResourceIdentifier("urn:elink:" + scope)]),
                critical=False,
            )
            .sign(issuer, hashes.SHA256())
        )
        (directory / "ca.pem").write_bytes(ca.public_bytes(pem))
        (directory / "cert.pem").write_bytes(certificate.public_bytes(pem))
        (directory / "key.pem").write_bytes(
            key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )
        (directory / "key.pem").chmod(0o600)
        return store

    return issue("host", "host:" + host_id), issue("viewer", mode)


class _Edge(TypedDict):
    edge: float
    mae: float


class _Group(TypedDict):
    mean_edge: float
    edge_range: list[float]
    mean_mae: float
    edge_jumps_over_5pct: int


class DirectResult(TypedDict):
    """Codec-only measurements, with timestamps in the stream time base."""

    codec: str
    encoder: str
    requested_fps: int
    resolution: list[int]
    target_mbps: int
    processing_fps: float
    encoded_mbps: float
    recovery_request_pts: int
    keyframe_pts: list[int | None]
    verified: bool
    quality: dict[str, _Group]


class _Counts(TypedDict):
    captured: int
    encoded: int
    decoded: int
    encoded_bytes: int


class Measurement(TypedDict, total=False):
    """Empty until the active measurement window completes."""

    captured_fps: float
    encoded_fps: float
    decoded_fps: float
    encoded_mbps: float
    delivered_fps: float
    drawn_fps: float
    draw_interval_p95_ms: float | None
    capture_backend: str | None
    encoder: str
    decoder: str
    display_mode: str | None
    display_refresh_hz: float


class PictureChange(TypedDict):
    """Requested and observed live picture change."""

    requested: list[int]
    applied: dict[str, int | float] | None
    last_frame_size: list[int] | None
    frames: int
    phases: list[str]
    transport_preserved: bool
    control_preserved: bool
    audio_preserved: bool
    pts_monotonic: bool


class _EncoderEvent(TypedDict):
    time: float
    pts: int
    target_bps: int
    requested_keyframe: bool
    keyframe: bool
    bytes: int


class _Quality(TypedDict):
    recovery_request_at: float | None
    recovery_keyframe_ms: float | None
    measurement_start: float | None
    encoder_events: list[_EncoderEvent]
    edge_samples: list[tuple[float, int, float]]


class _SessionReport(TypedDict):
    """WebRTC report, including the shutdown outcome recorded in finally."""

    transport: str
    codec: str
    resolution: list[int]
    requested_fps: int
    synthetic_capture: bool
    frames: int
    errors: list[str]
    phases: list[str]
    host: dict[str, object]
    viewer: dict[str, object]
    cursor: dict[str, object] | None
    last_frame_pts: int | None
    updates: list[PictureChange]
    bitrate_mbps: int
    requested_display: str
    measurement: Measurement
    delivered_fps: NotRequired[float]
    meets_target: NotRequired[bool]
    quality: NotRequired[_Quality]


class BenchmarkResult(_SessionReport):
    """Complete report including both shutdown checks."""

    closed_cleanly: bool
    workers_stopped: bool


_PressureKind = Literal["loaded", "guard", "unloaded"]


class PressureEvent(TypedDict):
    """Memory-pressure transition from the benchmark worker, in elapsed seconds."""

    kind: _PressureKind
    at: NotRequired[float]
    mb: NotRequired[int]
    peak_mb: NotRequired[int]
    free: NotRequired[int | None]
    commit: NotRequired[int | None]


class _PressureReader(Protocol):
    def poll(self) -> bool: ...
    def recv(self) -> PressureEvent: ...


class _Log(Protocol):
    def __call__(self, kind: str, **data: object) -> None: ...


class _Close(Protocol):
    def close(self) -> None: ...


class _PressureWriter(_Close, Protocol):
    def send(self, event: PressureEvent, /) -> None: ...


_T = TypeVar("_T")
_R = TypeVar("_R")
_P = ParamSpec("_P")


def _benchmark(
    options: Callable[_P, _T],
) -> Callable[[Callable[[_T], _R]], Callable[_P, _R]]:
    # Bind positional and keyword arguments with the original names, order and defaults.
    def bind(measure: Callable[[_T], _R]) -> Callable[_P, _R]:
        @wraps(measure)
        def invoke(*args: _P.args, **kwargs: _P.kwargs) -> _R:
            return measure(options(*args, **kwargs))

        return invoke

    return bind


def _required(value: _T | None) -> _T:
    if value is None:
        message = "Missing active benchmark resource"
        raise RuntimeError(message)
    return value


def _is_record(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, dict)


def _application() -> QApplication:
    app = QApplication.instance()
    if app is None:
        QSurfaceFormat.setDefaultFormat(video_surface_format())
        return QApplication([])
    if isinstance(app, QApplication):
        return app
    message = "The rendering benchmark requires QApplication"
    raise RuntimeError(message)


def _receiver(service: SessionService) -> ReceiverCleanup:
    receiver = _required(service.rtc_runtime).receiver
    if receiver is None:
        message = "No active video receiver"
        raise RuntimeError(message)
    return receiver


def _native_decoder(stream: StreamInfo) -> BaseDecoder:
    decoder = InprocessDecoder(stream)
    decoder.native_output = True
    return decoder


_ROI_TOP, _ROI_BOTTOM = 16, 160
_ROI_LEFT, _ROI_RIGHT = 16, 240


def _quality_roi(frame: Frame) -> NDArray[np.int16] | None:
    """Sample luma or packed green from the first plane, respecting row padding.

    Returns:
        Signed pixels for differencing, or None for an unsupported or incomplete plane.

    """
    if frame.pixel_format in {PixelFormat.BGRA, PixelFormat.RGBA}:
        step, channel = 4, 1
    elif frame.pixel_format in {PixelFormat.NV12, PixelFormat.YUV420P}:
        step, channel = 1, 0
    else:
        return None
    stride = frame.linesize
    if (
        frame.width < _ROI_RIGHT
        or frame.height < _ROI_BOTTOM
        or stride < _ROI_RIGHT * step
        or frame.size < stride * _ROI_BOTTOM
    ):
        return None
    rows = np.frombuffer(frame.data, dtype=np.uint8, count=stride * _ROI_BOTTOM)
    roi = rows.reshape(_ROI_BOTTOM, stride)[
        _ROI_TOP:,
        _ROI_LEFT * step + channel : _ROI_RIGHT * step : step,
    ]
    return roi.astype(np.int16)


def _edge_score(roi: NDArray[np.int16]) -> float:
    return float(np.abs(np.diff(roi, axis=1)).mean())


def _group_samples(samples: Sequence[_Edge]) -> _Group:
    edges = [frame["edge"] for frame in samples]
    average = mean(edges)
    return {
        "mean_edge": average,
        "edge_range": [min(edges), max(edges)],
        "mean_mae": mean(frame["mae"] for frame in samples),
        "edge_jumps_over_5pct": sum(abs(a - b) > average * 0.05 for a, b in pairwise(edges)),
    }


@dataclass(frozen=True)
class _DirectOptions:
    seconds: float
    width: int
    height: int
    fps: int
    bitrate: int
    codec: str
    encoder: str

    def select_encoder(self) -> str:
        if self.encoder != "auto":
            return self.encoder
        backends = probe.probe_video_codecs(on_demand_keyframes=True)["encoders"]
        for name, item in backends.items():
            if item["codec"] == self.codec and item["state"] == "available":
                return name
        message = f"No available {self.codec} encoder with on-demand keyframes"
        raise RuntimeError(message)


@runtime_checkable
class _KeyframeEncoder(Protocol):
    force_keyframe: bool


def _keyframe_control(source: BaseEncoder) -> _KeyframeEncoder:
    if isinstance(source, _KeyframeEncoder):
        return source
    message = "该编码后端不支持会话内请求关键帧"
    raise RuntimeError(message)


def _verify_recovery(stream: StreamInfo, packets: Iterable[Packet], recovery: int) -> None:
    tracker = RecoveryPoint()
    recovered: list[int | None] = []
    for packet in packets:
        tracker.observe(packet)
        point = tracker.recover(packet)
        if point is None:
            if packet.keyframe:
                message = "编码器输出了不可独立恢复的关键帧"
                raise RuntimeError(message)
            continue
        decoder = _native_decoder(stream)
        with media_resources() as resources:
            resources.callback(decoder.close)
            decoder.open()
            frames = decoder.decode(point)
            frames.extend(decoder.flush())
            if not any((f.width, f.height) == (stream.width, stream.height) for f in frames):
                message = "关键帧无法独立解码"
                raise RuntimeError(message)
        recovered.append(packet.pts)
    if recovered != [0, recovery]:
        message = f"关键帧未按请求产生：{recovered}"
        raise RuntimeError(message)


def _measure_codec(
    options: _DirectOptions,
    source: BaseEncoder,
    decoder: BaseDecoder,
    count: int,
    recovery: int,
) -> tuple[list[Packet], list[_Edge], float]:
    width, height = options.width, options.height
    patterns = [desktop_pattern(width, height, phase) for phase in range(24)]
    reference = _required(_quality_roi(Frame(data=patterns[0], width=width, height=height)))
    packets: list[Packet] = []
    samples: list[_Edge] = []

    def sample(frame: Frame) -> None:
        roi = _required(_quality_roi(frame))
        samples.append({
            "edge": round(_edge_score(roi), 4),
            "mae": round(float(np.abs(roi - reference).mean()), 4),
        })

    def decode(encoded: Iterable[Packet]) -> None:
        for item in encoded:
            packets.append(item)
            for frame in decoder.decode(item):
                sample(frame)

    with ExitStack() as resources:
        resources.callback(source.close)
        source.open()
        resources.callback(decoder.close)
        decoder.open()
        control = _keyframe_control(source)
        started = time.perf_counter()
        for i in range(count):
            pts = i * 90000 // options.fps
            phase = i // 4 % 24 if i >= count // 2 else 0
            control.force_keyframe = pts == recovery
            decode(source.encode(Frame(data=patterns[phase], width=width, height=height, pts=pts)))
        decode(source.flush())
        for frame in decoder.flush():
            sample(frame)
    return packets, samples, count / (time.perf_counter() - started)


@_benchmark(_DirectOptions)
def direct_quality(options: _DirectOptions) -> DirectResult:
    """Measure codec throughput and edge quality without transport.

    Returns:
        Codec counters, recovery timestamps and grouped image quality metrics.

    """
    # Keep the application alive while QPainter uses the desktop font database.
    _app = _application()
    encoder = options.select_encoder()
    stream = StreamInfo(
        codec=CodecId(options.codec),
        width=options.width,
        height=options.height,
        framerate=options.fps,
    )
    source = build_default_registry().create_encoder(
        options.codec,
        encoder,
        stream,
        VideoEncodeConfig(
            codec=options.codec,
            encoder=encoder,
            bitrate_kbps=options.bitrate * 1000,
            realtime=True,
            on_demand_keyframes=True,
        ),
    )
    count = round(options.seconds * options.fps)
    recovery = round((options.seconds / 2 + 0.5) * options.fps) * 90000 // options.fps
    packets, samples, processing_fps = _measure_codec(
        options,
        source,
        _native_decoder(stream),
        count,
        recovery,
    )
    _verify_recovery(stream, packets, recovery)
    keyframes = [packet.pts for packet in packets if packet.keyframe]
    groups = {
        name: _group_samples(group)
        for name, group in (("still", samples[: count // 2]), ("moving", samples[count // 2 :]))
        if group
    }
    return {
        "codec": options.codec,
        "encoder": encoder,
        "requested_fps": options.fps,
        "resolution": [options.width, options.height],
        "target_mbps": options.bitrate,
        "processing_fps": processing_fps,
        "encoded_mbps": sum(packet.size for packet in packets) * 8 / options.seconds / 1e6,
        "recovery_request_pts": recovery,
        "keyframe_pts": keyframes,
        "verified": len(samples) == count,
        "quality": groups,
    }


def frame_counts(host: SessionService, viewer: SessionService) -> _Counts:
    """Snapshot cumulative counters from the sending and receiving pipelines.

    Returns:
        Capture, encode, decode and byte counters.

    Raises:
        RuntimeError: The session has no active sending or receiving pipeline.

    """
    sent, received = host.pipeline_stats, viewer.pipeline_stats
    if isinstance(sent, VideoPipelineStats) and isinstance(received, ReceivePipelineStats):
        rtc = host.rtc_runtime
        captured = sent.frames_captured
        if rtc is not None:
            captured = next((t.frames for t in rtc.tracks if isinstance(t, DesktopTrack)), captured)
        return {
            "captured": captured,
            "encoded": sent.frames_encoded,
            "decoded": received.frames_decoded,
            "encoded_bytes": sent.bytes_written,
        }
    message = "Expected sending and receiving video counters"
    raise RuntimeError(message)


_PRESSURE_END = 54
_PRESSURE_START = 14
_MIN_FREE_MB = 1230
_MIN_COMMIT_MB = 3072
_LOAD_FREE_MB = 1470
_LOAD_COMMIT_MB = 3456
_MAX_BLOCKS = 80
_RELEASE_FREE_MB = 1340


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("load", ctypes.c_uint32),
        ("total", ctypes.c_uint64),
        ("available", ctypes.c_uint64),
        ("total_page_file", ctypes.c_uint64),
        ("available_page_file", ctypes.c_uint64),
        ("unused", ctypes.c_uint64 * 3),
    ]


def _pressure_memory() -> tuple[int | None, int | None]:
    if sys.platform != "win32":
        return None, None
    status = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return int(status.available) >> 20, int(status.available_page_file) >> 20
    return None, None


def _pressure_budget() -> tuple[int, int] | None:
    free, commit = _pressure_memory()
    if (
        free is None
        or free < _MIN_FREE_MB
        or commit is None
        or commit < _MIN_COMMIT_MB
        or Path("out/stop-pressure").exists()
    ):
        return None
    return free, commit


def _load_block(blocks: list[bytearray]) -> None:
    block = bytearray(64 << 20)
    # Touch one byte per page to commit the block.
    block[::4096] = bytes([1]) * 16384
    blocks.append(block)


def _can_load_block(elapsed: float, free: int, commit: int, count: int) -> bool:
    return (
        elapsed >= _PRESSURE_START
        and free > _LOAD_FREE_MB
        and commit > _LOAD_COMMIT_MB
        and count < _MAX_BLOCKS
    )


def _pressure(stop: Event, started: float, events: _PressureWriter) -> None:
    """Dedicated spawn worker. Only the media process writes the JSONL file."""

    def emit(kind: _PressureKind, *, mb: int, peak_mb: int | None = None) -> None:
        free, commit = _pressure_memory()
        event: PressureEvent = {
            "kind": kind,
            "at": round(time.monotonic() - started, 3),
            "free": free,
            "commit": commit,
            "mb": mb,
        }
        if peak_mb is not None:
            event["peak_mb"] = peak_mb
        events.send(event)

    parent = _required(mp.parent_process())
    blocks: list[bytearray] = []
    peak = 0
    try:
        while not stop.wait(0.15) and time.monotonic() - started < _PRESSURE_END:
            if not parent.is_alive():
                return
            budget = _pressure_budget()
            if budget is None:
                emit("guard", mb=len(blocks) * 64)
                break
            free, commit = budget
            if _can_load_block(time.monotonic() - started, free, commit, len(blocks)):
                _load_block(blocks)
                if not peak:
                    emit("loaded", mb=64)
                peak = max(peak, len(blocks) * 64)
            elif blocks and free < _RELEASE_FREE_MB:
                blocks.pop()
    finally:
        size = len(blocks) * 64
        blocks.clear()
        with closing(events):
            if parent.is_alive():
                emit("unloaded", mb=size, peak_mb=peak)


def border_times(scenario: str, seconds: float) -> list[int]:
    """Schedule cursor exits that leave a full second for re-entry.

    Returns:
        Exit times in seconds for border scenarios, otherwise an empty list.

    """
    if scenario not in {"border", "combined"}:
        return []
    return [t for t in (7, 31, 46, 69) if t + 1 <= seconds]


def worst_gap(times: Iterable[float], start: float, end: float) -> float:
    """Measure the longest quiet period between ordered observations.

    Returns:
        Milliseconds, including gaps at both edges of the requested window.

    """
    previous, worst = start, 0.0
    for stamp in times:
        if start <= stamp <= end:
            worst = max(worst, stamp - previous)
            previous = stamp
    return max(worst, end - previous) * 1000


def p95(values: Sequence[float]) -> float | None:
    """Calculate the nearest-rank 95th percentile.

    Returns:
        The observed value at that rank, or None when there are no samples.

    """
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def pressure_events(channel: _PressureReader) -> Iterator[PressureEvent]:
    """Read pending transitions without blocking after the worker exits.

    Yields:
        Every available event up to the first empty read or end of stream.

    """
    # Windows 3.11 can signal a closed writer from poll() as well as recv().
    try:
        while channel.poll():
            yield channel.recv()
    except (EOFError, BrokenPipeError):
        return


@contextmanager
def _pressure_worker(
    start: float,
    events: list[PressureEvent],
    log: _Log,
) -> Generator[BaseProcess, None, None]:
    ctx = mp.get_context("spawn")
    stop = ctx.Event()
    reader, writer = ctx.Pipe(duplex=False)
    with closing(reader), ExitStack() as resources:
        with closing(writer):
            worker = ctx.Process(target=_pressure, args=(stop, start, writer), daemon=True)
            resources.callback(worker.close)
            worker.start()
        try:
            yield worker
        finally:
            stop.set()
            worker.join(2)
            if worker.is_alive():
                worker.terminate()
                worker.join(2)
            if worker.is_alive():
                worker.kill()
                worker.join()
            for event in pressure_events(reader):
                events.append(event)
                log(**event)
            if worker.exitcode != 0:
                events.append({"kind": "guard"})
                log("worker_error", code=worker.exitcode)


def _load_time(events: Iterator[PressureEvent]) -> float | None:
    for event in events:
        kind = event["kind"]
        if kind == "loaded":
            return event.get("at")
        if kind in {"guard", "unloaded"}:
            return None
    return None


def pressure_ok(events: Sequence[PressureEvent], duration: float) -> bool:
    """Check that measured load and recovery were both observed.

    Returns:
        True for an ordered load and unload with a full recovery window and no guard.

    """
    pending = iter(events)
    start = _load_time(pending)
    if start is None:
        return False
    end = None
    # A failed worker can append a guard even after reporting its unload.
    for event in pending:
        kind = event["kind"]
        if kind == "guard":
            return False
        if kind == "unloaded" and end is None:
            end = event.get("at")
            if end is None or event.get("mb", 0) <= 0:
                return False
    return end is not None and start < end <= duration - 35


_MARKER_WIDTH = 1920
_MARKER_HEIGHT = 1080
_BLACK_MAX = 70
_WHITE_MIN = 180
_MARKER_PREFIX = 0xA5
_SEQUENCE_MASK = 0xFFFF


def _show_frame_marker() -> QWidget:
    class Marker(QWidget):
        sequence = 0

        def event(self, event: QEvent) -> bool:
            if event.type() != QEvent.Type.Paint:
                return super().event(event)
            self.sequence = (self.sequence + 1) & _SEQUENCE_MASK
            painter = QPainter(self)
            painter.scale(1 / self.devicePixelRatioF(), 1 / self.devicePixelRatioF())
            word = _MARKER_PREFIX | (self.sequence << 8) | ((self.sequence ^ _SEQUENCE_MASK) << 24)
            for i in range(40):
                painter.fillRect(i * 16, 0, 16, 32, QColor("white" if word & (1 << i) else "black"))
            painter.end()
            return True

    marker = Marker()
    marker.setWindowFlags(
        Qt.WindowType.Tool
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.WindowDoesNotAcceptFocus
        | Qt.WindowType.WindowTransparentForInput,
    )
    marker.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
    screen = _required(QApplication.primaryScreen())
    ratio = screen.devicePixelRatio()
    marker.setGeometry(
        screen.geometry().x(),
        screen.geometry().y() + round(400 / ratio),
        math.ceil(640 / ratio),
        math.ceil(32 / ratio),
    )
    marker.show()
    timer = QTimer(marker)
    timer.setTimerType(Qt.TimerType.PreciseTimer)
    timer.timeout.connect(marker.update)
    timer.start(5)
    return marker


def _marker_stride(frame: Frame) -> int | None:
    if (
        frame.width != _MARKER_WIDTH
        or frame.height != _MARKER_HEIGHT
        or frame.pixel_format not in {PixelFormat.BGRA, PixelFormat.NV12, PixelFormat.YUV420P}
    ):
        return None
    step = 4 if frame.pixel_format == PixelFormat.BGRA else 1
    if frame.linesize < frame.width * step or frame.size < frame.linesize * 417:
        return None
    return step


def frame_sequence(frame: Frame) -> int | None:
    """Read the sequence from 40 luma samples of a presented frame.

    Returns:
        The sequence number or None for a missing, obscured or damaged marker.

    """
    step = _marker_stride(frame)
    if step is None:
        return None
    offset = 416 * frame.linesize + 8 * step
    word = 0
    for i in range(40):
        pixel = frame.data[offset + i * 16 * step]
        if _BLACK_MAX < pixel < _WHITE_MIN:
            return None
        word |= (pixel >= _WHITE_MIN) << i
    sequence = (word >> 8) & _SEQUENCE_MASK
    if word & 255 == _MARKER_PREFIX and sequence ^ (word >> 24) == _SEQUENCE_MASK:
        return sequence
    return None


_PAUSE_START = 35
_PAUSE_END = 37.16
_STALL_MS = 1000
_MIN_UPDATE_FRAMES = 10


def _prepare_host(
    stack: ExitStack,
    capture_backend: str,
    frame_route: str,
    *,
    synthetic: bool,
    frame_marker: bool,
) -> None:
    if frame_route == "readback":
        stack.enter_context(
            patch("backend.media.video.codec.d3d11_encoder.available", return_value=False),
        )
    if frame_marker:
        marker = _show_frame_marker()
        stack.callback(marker.close)
    if capture_backend == "gdi" and not synthetic:
        stack.enter_context(
            patch(
                "backend.media.video.capture.windows.dxgi_desktop_duplication."
                "DesktopCapture._candidates",
                return_value=["gdi"],
            ),
        )
    if synthetic:
        patterns = [desktop_pattern(1920, 1080, i) for i in range(12)]

        class Pattern:
            backend = "synthetic"
            cursor_mode = cursor_applied_mode = "smart"
            cursor_visible = True
            index = 0

            def __init__(self, config: AppConfig) -> None:
                self.config = config.capture

            def open(self) -> None:
                pass

            def close(self) -> None:
                pass

            def read(self) -> Frame:
                self.index += 1
                return Frame(
                    data=patterns[self.index % len(patterns)],
                    width=1920,
                    height=1080,
                )

            def reconfigure(self, width: int, height: int, fps: int) -> None:
                self.config = replace(self.config, width=width, height=height, fps=fps)

        stack.enter_context(patch("backend.bootstrap.build_capture", Pattern))


def _check_route(issues: list[str], frame_route: str, routes: set[str]) -> None:
    texture_routes = {"d3d11-nvenc", "d3d11-nv12-nvenc"}
    if frame_route == "texture" and (not routes or not routes <= texture_routes):
        issues.append("texture_route_not_verified")
    if frame_route == "readback" and (not routes or routes & texture_routes):
        issues.append("readback_route_not_verified")


@dataclass(frozen=True)
class _PairedOptions:
    role: str
    port: int
    scenarios: Sequence[str]
    seconds: float
    pressure: bool
    synthetic: bool
    output: Path
    display: str
    capture_backend: str = "auto"
    frame_marker: bool = False
    frame_route: str = "auto"


@dataclass
class _Case:
    # Each callback retains its own case even if the GUI advances to the next one.
    number: int = 0
    name: str = ""
    start: float | None = None
    paused: bool = False
    generated: list[float] = field(default_factory=list[float])
    received: list[float] = field(default_factory=list[float])
    applied: list[float] = field(default_factory=list[float])
    replies: list[float] = field(default_factory=list[float])
    ack_times: list[float] = field(default_factory=list[float])
    frames: list[float] = field(default_factory=list[float])
    distinct: list[float] = field(default_factory=list[float])
    numbers: set[int] = field(default_factory=set[int])
    events: list[PressureEvent] = field(default_factory=list[PressureEvent])
    routes: set[str] = field(default_factory=set[str])
    offsets: tuple[int, int, int] = (0, 0, 0)

    def presented(self, frame: Frame, *, marker: bool) -> None:
        self.frames.append(time.monotonic())
        if marker and (number := frame_sequence(frame)) is not None and number not in self.numbers:
            self.numbers.add(number)
            self.distinct.append(self.frames[-1])

    def gap(self, times: list[float], offset: int, now: float) -> float:
        previous = times[offset - 1] if offset else _required(self.start)
        return worst_gap(islice(times, offset, None), previous, now)

    def _record_route(self, route: object) -> None:
        if isinstance(route, str) and route:
            self.routes.add(route)

    def sample(
        self,
        service: SessionService,
        now: float,
        log: _Log,
        *,
        host: bool,
        marker: bool,
    ) -> None:
        stats = service.stats
        extra = stats.extra
        video = extra.get("video_window")
        if host and _is_record(video):
            self._record_route(video.get("frame_route"))
        local = extra.get("input_local")
        recovery = extra.get("input_recovery")
        if host:
            recovery = local.get("recovery") if _is_record(local) else None
        applied, frames, replies = self.offsets
        self.offsets = len(self.applied), len(self.frames), len(self.replies)
        log(
            "sample",
            fps=stats.fps,
            kbps=stats.bitrate_kbps,
            video=video,
            load=extra.get("video_load"),
            hold=extra.get("adaptation_hold"),
            local=local,
            remote=extra.get("input_remote"),
            input_recovery=recovery,
            channel=extra.get("input_channel"),
            generated=len(self.generated),
            received=len(self.received),
            applied=self.offsets[0],
            replies=self.offsets[2],
            frames=self.offsets[1],
            distinct=len(self.distinct) if not host and marker else None,
            move_gap_ms=self.gap(self.applied, applied, now) if host else None,
            frame_gap_ms=self.gap(self.frames, frames, now) if not host else None,
            ack_p95_ms=p95(self.replies[replies : self.offsets[2]]),
            state=_required(service.rtc_runtime).pc.connectionState,
        )

    def _viewer_issues(
        self,
        session: _PairedRun,
        view: PreviewWidget,
        end: float,
        issues: list[str],
    ) -> tuple[float, float]:
        start = _required(self.start)
        service = session.service
        if session.options.frame_marker:
            self._check_markers(start, end, session.log, issues)
        frame_gap = worst_gap(self.frames, start, end)
        ack_gap = worst_gap(self.ack_times, start, end)
        if not self.frames or frame_gap >= _STALL_MS:
            issues.append("video_frozen")
        if not view.captured or service.recovering or not self.replies or ack_gap >= _STALL_MS:
            issues.append("input_stalled")
        if _receiver(service).status()["recovery_ms"] is not None:
            issues.append("video_not_recovered")
        return frame_gap, ack_gap

    def _check_markers(self, start: float, end: float, log: _Log, issues: list[str]) -> None:
        gap = worst_gap(self.distinct, start, end)
        rate = len(self.distinct) / (end - start)
        log("marker", distinct=len(self.distinct), fps=round(rate, 2), gap_ms=round(gap, 2))
        if not self.distinct or gap >= _STALL_MS:
            issues.append("marker_stalled")

    def finish(self, session: _PairedRun, end: float) -> bool:
        view, log = session.view, session.log
        options = session.options
        start = _required(self.start)
        issues: list[str] = []
        move_gap = frame_gap = ack_gap = None
        if view is None:
            move_gap = worst_gap(self.applied, start, end)
            _check_route(issues, options.frame_route, self.routes)
            if not self.applied or move_gap >= _STALL_MS:
                issues.append("input_stalled")
            if options.pressure and not pressure_ok(self.events, end - start):
                issues.append("pressure_incomplete")
        else:
            frame_gap, ack_gap = self._viewer_issues(session, view, end, issues)
        log(
            "end",
            generated=len(self.generated),
            received=len(self.received),
            applied=len(self.applied),
            replies=len(self.replies),
            frames=len(self.frames),
            move_gap_ms=move_gap,
            frame_gap_ms=frame_gap,
            ack_gap_ms=ack_gap,
            ack_p95_ms=p95(self.replies),
            passed=not issues,
            issues=issues,
        )
        return not issues


class _Recorder(SessionService):
    def __init__(self) -> None:
        super().__init__()
        self.case = _Case()
        self.peer_done = threading.Event()
        self.case_lock = threading.Lock()

    @property
    def recovering(self) -> bool:
        return self._recovering

    def _start_clipboard(self) -> None:
        pass

    def _start_gamepad_host(self) -> None:
        pass

    def _start_gamepad_viewer(self) -> None:
        pass

    def _on_remote_input(self, message: Message, settings: HostSettings) -> None:
        if isinstance(message, ControlCommand) and message.name == "bench_done":
            self.peer_done.set()
            return
        if isinstance(message, InputEvent) and "probe" in message.extra:
            with self.case_lock:
                if message.extra.get("case_id") != self.case.number:
                    return
                self.case.received.append(time.monotonic())
        super()._on_remote_input(message, settings)

    def _inject_remote_input(self, event: InputEvent) -> bool:
        index = event.extra.get("probe")
        if event.event_type != EventType.MOUSE_MOVE or type(index) is not int:
            return False
        with self.case_lock:
            case = self.case
            if event.extra.get("case_id") != case.number:
                return False
            case.applied.append(time.monotonic())
        if index % 5 == 0:
            _required(self._control).send_command(
                ControlCommand("bench_ack", {"index": index, "case_id": case.number}),
            )
        return True

    def _on_remote_event(self, message: Message, settings: ViewerSettings) -> None:
        if isinstance(message, ControlCommand) and message.name == "bench_done":
            self.peer_done.set()
            return
        if isinstance(message, ControlCommand) and message.name == "bench_ack":
            index = message.args.get("index")
            with self.case_lock:
                case = self.case
                if (
                    message.args.get("case_id") == case.number
                    and type(index) is int
                    and 0 <= index < len(case.generated)
                ):
                    now = time.monotonic()
                    case.ack_times.append(now)
                    case.replies.append((now - case.generated[index]) * 1000)
            return
        super()._on_remote_event(message, settings)

    def input_heartbeat(self, channel: ControlChannel) -> bool:
        with self.case_lock:
            paused = self.case.paused
        return paused or super().input_heartbeat(channel)

    def move(self, event: InputEvent) -> bool:
        if event.event_type != EventType.MOUSE_MOVE:
            return True
        with self.case_lock:
            case = self.case
            event.extra.update(probe=len(case.generated), case_id=case.number)
            case.generated.append(time.monotonic())
        return self.send_input(event)

    def confirm(self) -> None:
        _required(self._control).send_command(ControlCommand("bench_done"))


class _PairedConnection(DesktopConnection):
    def log_active(self, log: _Log) -> None:
        log("active", picture=self._picture, selection=self._selection, sink="recorder")


def _move_pointer(view: PreviewWidget, elapsed: float, bars: list[int], log: _Log) -> None:
    if bars and elapsed >= bars[0]:
        pos = QPointF(480, 5)
        log("border", at=bars.pop(0))
    else:
        pos = QPointF(480 + 300 * math.sin(4 * elapsed), 300 + 175 * math.cos(3 * elapsed))
    QApplication.sendEvent(
        view,
        QMouseEvent(
            QEvent.Type.MouseMove,
            pos,
            QPointF(view.mapToGlobal(pos.toPoint())),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )


def _drive_viewer(
    session: _PairedRun,
    view: PreviewWidget,
    elapsed: float,
    bars: list[int],
) -> None:
    service = session.service
    with service.case_lock:
        case = service.case
        case.paused = case.name in {"pause", "combined"} and _PAUSE_START <= elapsed < _PAUSE_END
    _move_pointer(view, elapsed, bars, session.log)


def _start_case_pressure(
    stack: ExitStack,
    session: _PairedRun,
    start: float,
    events: list[PressureEvent],
    *,
    host: bool,
) -> BaseProcess | None:
    if host and session.options.pressure:
        return stack.enter_context(_pressure_worker(start, events, session.log))
    return None


def _measure_case(session: _PairedRun) -> float | None:
    service, view, options = session.service, session.view, session.options
    case = service.case
    start = _required(case.start)
    seconds = options.seconds
    session.log("start", pressure=options.pressure, seconds=seconds)
    with ExitStack() as load:
        worker = _start_case_pressure(load, session, start, case.events, host=view is None)
        bars = border_times(case.name, seconds)
        last = tick = 0.0
        while time.monotonic() - start < seconds:
            QApplication.processEvents()
            now = time.monotonic()
            elapsed = now - start
            if session.errors or session.connection.phase != "active":
                return None
            if worker is not None and not worker.is_alive():
                load.close()
                worker = None
            if elapsed >= seconds:
                break
            if view is not None and now >= tick:
                _drive_viewer(session, view, elapsed, bars)
                tick = now + 0.008
            if now - last >= 1:
                last = now
                with service.case_lock:
                    case.sample(
                        service,
                        now,
                        session.log,
                        host=view is None,
                        marker=options.frame_marker,
                    )
            time.sleep(0.001)
        return time.monotonic()


def _await_focus(
    connection: DesktopConnection,
    view: PreviewWidget | None,
    errors: list[str],
) -> bool:
    deadline = time.monotonic() + 110
    while not errors and time.monotonic() < deadline:
        QApplication.processEvents()
        if connection.phase == "active" and (view is None or view.capture_input()):
            return True
        time.sleep(0.005)
    return False


def _wait_for_confirmation(service: _Recorder, connection: DesktopConnection) -> None:
    deadline = time.monotonic() + 5
    while (
        not service.peer_done.is_set()
        and connection.phase == "active"
        and time.monotonic() < deadline
    ):
        QApplication.processEvents()
        time.sleep(0.005)


def _confirm_completion(
    service: _Recorder,
    connection: DesktopConnection,
    errors: list[str],
    fail: Callable[[str], None],
    *,
    host: bool,
) -> None:
    # The viewer closes first. Wait for the host to acknowledge its queued send.
    if not host:
        service.confirm()
    _wait_for_confirmation(service, connection)
    if not service.peer_done.is_set():
        fail("Peer did not confirm measurement completion")
    elif not errors:
        service.expect_stop(stop_media=False)
        if host:
            service.confirm()
    if host:
        deadline = time.monotonic() + 2
        while connection.phase == "active" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.005)


class _PairedRun:
    def __init__(self, options: _PairedOptions, report: TextIO) -> None:
        self.options = options
        self.report = report
        self.host = options.role == "host"
        self.errors: list[str] = []
        self.failed_cases: list[int] = []
        self.service = _Recorder()
        self.view: PreviewWidget | None = None
        backend = options.capture_backend
        settings = HostSettings(capture_backend="auto" if backend == "gdi" else backend)
        self.connection = _PairedConnection(
            self.service,
            "bbbbbbbb" if self.host else "aaaaaaaa",
            settings,
        )
        if self.connection.credentials.managed is None:
            message = "回环转发双机基准需要独立的受管测试证书（ELINK_TLS_DIR）"
            raise ValueError(message)

    def presented(self, frame: Frame) -> None:
        with self.service.case_lock:
            self.service.case.presented(frame, marker=self.options.frame_marker)

    def log(self, kind: str, **data: object) -> None:
        case = self.service.case
        stamp = round(time.monotonic() - case.start, 3) if case.start is not None else None
        record = {"t": stamp, "case": case.name, "case_id": case.number, "kind": kind, **data}
        self.report.write(json.dumps(record, default=str) + "\n")

    def fail(self, message: str) -> None:
        self.errors.append(message)
        self.log("error", message=message)

    def log_message(self, text: str, level: str) -> None:
        self.log("message", text=text, level=level)

    def shutdown(self) -> None:
        if self.view is not None:
            self.view.release_input()
        self.connection.close()
        deadline = time.monotonic() + 7
        while self.connection.busy and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        if self.view is not None:
            self.view.close()
        self.log(
            "closed",
            busy=self.connection.busy,
            errors=self.errors,
            peer_done=self.service.peer_done.is_set(),
            failed_cases=self.failed_cases,
        )

    def listen(self, stack: ExitStack) -> None:
        options = self.options
        _prepare_host(
            stack,
            options.capture_backend,
            options.frame_route,
            synthetic=options.synthetic,
            frame_marker=options.frame_marker,
        )
        stack.callback(self.shutdown)
        server = self.connection.server
        if not server.listen(QHostAddress.SpecialAddress.LocalHost, options.port):
            raise RuntimeError(server.errorString())
        self.log(
            "listen",
            port=options.port,
            synthetic=options.synthetic,
            capture_backend=options.capture_backend,
            frame_route=options.frame_route,
        )

    def on_recovery(self, channel: ControlChannel, message: ControlCommand) -> None:
        view = _required(self.view)
        self.service.recover_input(channel, message, allowed=view.can_recover_input())
        if view.captured and self.service.input_released(channel):
            view.release_input(reason="接管条件已失效")

    def connect_viewer(self, stack: ExitStack) -> None:
        if QApplication.platformName() == "windows":
            hook = "backend.input_capture.windows.send_input_hook.SendInputHookCapture"
            stack.enter_context(patch(f"{hook}.open", return_value=None))
            stack.enter_context(patch(f"{hook}.read_all", return_value=[]))
        stack.callback(self.shutdown)
        self.view = view = PreviewWidget()
        view.resize(960, 600)
        view.set_display_mode(self.options.display)
        view.set_control_enabled(enabled=True)
        view.bind_input(self.service.move, self.service.set_input_focus)
        self.service.frame_ready.connect(view.set_frame)
        view.presented.connect(self.service.frame_presented)
        view.frame_presented.connect(self.presented)
        self.service.cursor_changed.connect(view.set_cursor_state)
        self.service.input_recovery.connect(self.on_recovery, Qt.ConnectionType.QueuedConnection)
        view.show()
        view.activateWindow()
        self.connection.connect_peer(
            {
                "id": "bbbbbbbb",
                "ip": "127.0.0.1",
                "session_port": self.options.port,
                "desktop_tls": True,
            },
            ViewerSettings(stream_fps=120, stream_bitrate_kbps=10000, volume=0),
            control=True,
        )

    def measure(self, stack: ExitStack) -> bool:
        self.connection.error.connect(self.fail)
        self.service.log.connect(self.log_message)
        stack.callback(self.connection.error.disconnect, self.fail)
        stack.callback(self.service.log.disconnect, self.log_message)
        if self.host:
            self.listen(stack)
        else:
            self.connect_viewer(stack)
        if not _await_focus(self.connection, self.view, self.errors):
            if not self.errors:
                self.fail("No active benchmark session or preview focus")
            return False
        self.connection.server.close()
        self.connection.log_active(self.log)
        for case_id, current in enumerate(self.options.scenarios, 1):
            with self.service.case_lock:
                self.service.case = _Case(case_id, current, time.monotonic())
            end = _measure_case(self)
            if end is None:
                self.fail("Session ended during measurement")
                return False
            with self.service.case_lock:
                if not self.service.case.finish(self, end):
                    self.failed_cases.append(case_id)
        _confirm_completion(self.service, self.connection, self.errors, self.fail, host=self.host)
        return True


@_benchmark(_PairedOptions)
def paired(options: _PairedOptions) -> bool:
    """One loopback signalling endpoint per machine, joined by local port forwarding.

    Returns:
        Whether every scenario passed and the connection stopped cleanly.

    """
    _app = _application()
    options.output.parent.mkdir(parents=True, exist_ok=True)
    with options.output.open("w", encoding="utf-8", buffering=1) as report, ExitStack() as stack:
        session = _PairedRun(options, report)
        if not session.measure(stack):
            return False
    return not session.errors and not session.failed_cases and not session.connection.busy


def _listen_local(host: DesktopConnection) -> None:
    # Reserve a session/control/media/motion group outside ephemeral ports.
    for port in range(24100, 24500, 4):
        probes: list[socket.socket] = []
        try:
            for offset in range(4):
                probe = socket.socket(
                    socket.AF_INET,
                    socket.SOCK_STREAM if offset in {0, 1} else socket.SOCK_DGRAM,
                )
                probes.append(probe)
                probe.bind(("127.0.0.1", port + offset))
        except OSError:
            continue
        finally:
            for probe in probes:
                probe.close()
        if host.server.listen(QHostAddress.SpecialAddress.LocalHost, port):
            break
    else:
        message = "没有可用的测试端口"
        raise RuntimeError(message)


class _BenchmarkService(SessionService):
    @property
    def control_channel(self) -> ControlChannel | None:
        return self._control

    @property
    def encoder(self) -> str:
        return _required(self.live_host).encoder

    @property
    def decoder(self) -> str:
        return _required(self.live_viewer).decoder


@dataclass(frozen=True)
class _SessionOptions:
    seconds: float = 5
    width: int = 1920
    height: int = 1080
    fps: int = 120
    encoder: str = "auto"
    decoder: str = "auto"
    synthetic: bool = False
    updates: Sequence[Sequence[int]] = ()
    bitrate: int = 12
    warmup: float = 3
    display: str = "gpu"
    codec: str = "h264"
    quality: bool = False

    @property
    def synthetic_capture(self) -> bool:
        return self.synthetic or self.quality

    def region(self) -> tuple[int, int, int, int]:
        width, height = self.width, self.height
        for w, h, _ in self.updates:
            width, height = max(width, w), max(height, h)
        return 0, 0, width, height

    def viewer_settings(self) -> ViewerSettings:
        return ViewerSettings(
            stream_width=self.width,
            stream_height=self.height,
            stream_fps=self.fps,
            stream_bitrate_kbps=self.bitrate * 1000,
            codec_preferences={
                "benchmark-host": {
                    "codec": self.codec,
                    "encoder": self.encoder,
                    "decoder": self.decoder,
                },
            },
        )


def _wait_for_update(session: _LocalSession, before: int, count: int, error_count: int) -> None:
    host, viewer, window = session.host, session.viewer, session.window
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        QApplication.processEvents()
        if (
            (len(window.applied) > count or len(window.errors) > error_count)
            and host.phase == viewer.phase == "active"
            and len(window.frames) >= before + _MIN_UPDATE_FRAMES
        ):
            break
        if viewer.phase in {"idle", "stopping", "selection"}:
            break
        time.sleep(0.001)


def _apply_updates(session: _LocalSession) -> list[PictureChange]:
    host, viewer, window = session.host, session.viewer, session.window
    changes: list[PictureChange] = []
    for new_width, new_height, new_fps in window.options.updates:
        if host.phase != "active" or viewer.phase != "active":
            break
        before, count = len(window.frames), len(window.applied)
        error_count = len(window.errors)
        runtime = _required(window.host.rtc_runtime)
        old_transport = runtime.pc
        old_control = window.host.control_channel
        old_audio = tuple(runtime.tracks)
        viewer.configure({
            "width": new_width,
            "height": new_height,
            "fps": new_fps,
            "bitrate_kbps": window.options.bitrate * 1000,
        })
        _wait_for_update(session, before, count, error_count)
        current_runtime = window.host.rtc_runtime
        changes.append({
            "requested": [new_width, new_height, new_fps],
            "applied": dict(window.applied[-1]) if len(window.applied) > count else None,
            "last_frame_size": list(window.frames[-1][2:]) if window.frames else None,
            "frames": len(window.frames) - before,
            "phases": [host.phase, viewer.phase],
            "transport_preserved": old_transport
            is (current_runtime.pc if current_runtime else None),
            "control_preserved": old_control is window.host.control_channel,
            "audio_preserved": current_runtime is not None
            and old_audio == tuple(current_runtime.tracks),
            "pts_monotonic": all(
                b[1] > a[1] for a, b in pairwise(islice(window.frames, max(0, before - 1), None))
            ),
        })

    return changes


def _measurement(window: _Window, preview: PreviewWidget) -> Measurement:
    host, viewer = window.host, window.viewer
    initial = _required(window.initial)
    start, end = _required(window.start), window.end
    counts = frame_counts(host, viewer)
    images = [stamp for stamp in window.drawn if start < stamp <= end]
    intervals = sorted((b - a) * 1000 for a, b in pairwise(images))
    duration = end - start
    return {
        "captured_fps": round((counts["captured"] - initial["captured"]) / duration, 2),
        "encoded_fps": round((counts["encoded"] - initial["encoded"]) / duration, 2),
        "decoded_fps": round((counts["decoded"] - initial["decoded"]) / duration, 2),
        "encoded_mbps": round(
            (counts["encoded_bytes"] - initial["encoded_bytes"]) * 8 / duration / 1e6,
            2,
        ),
        "delivered_fps": round(sum(start < item[0] <= end for item in window.frames) / duration, 2),
        "drawn_fps": round(len(images) / duration, 2),
        "draw_interval_p95_ms": round(intervals[int(0.95 * (len(intervals) - 1))], 3)
        if intervals
        else None,
        "capture_backend": host.actual_capture or None,
        "encoder": host.encoder,
        "decoder": viewer.decoder,
        "display_mode": preview.actual_display_mode,
        "display_refresh_hz": round(preview.screen().refreshRate(), 2),
    }


@dataclass
class _Window:
    options: _SessionOptions
    host: _BenchmarkService = field(default_factory=_BenchmarkService)
    viewer: _BenchmarkService = field(default_factory=_BenchmarkService)
    frames: list[tuple[float, int, int, int]] = field(
        default_factory=list[tuple[float, int, int, int]],
    )
    cursors: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    errors: list[str] = field(default_factory=list[str])
    applied: list[dict[str, int | float]] = field(default_factory=list[dict[str, int | float]])
    drawn: list[float] = field(default_factory=list[float])
    start: float | None = None
    initial: _Counts | None = None
    recovery_at: float | None = None
    end: float = 0.0

    def record_frame(self, frame: Frame) -> None:
        self.frames.append((time.perf_counter(), frame.pts, frame.width, frame.height))

    def record_draw(self) -> None:
        self.drawn.append(time.perf_counter())

    def _measure_active(self, active: float, now: float) -> bool:
        if self.start is None:
            if now - active < self.options.warmup:
                return False
            self.start = now
            self.initial = frame_counts(self.host, self.viewer)
        elapsed = now - self.start
        if (
            self.options.quality
            and self.recovery_at is None
            and elapsed >= self.options.seconds * 0.6
        ):
            self.recovery_at = now
            _receiver(self.viewer).request_keyframe()
        if elapsed < self.options.seconds:
            return False
        self.end = now
        return True

    def measure(self, host: DesktopConnection, viewer: DesktopConnection) -> bool:
        active: float | None = None
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not self.errors:
            QApplication.processEvents()
            now = time.perf_counter()
            if viewer.phase == host.phase == "active":
                if active is None:
                    active = now
                if self._measure_active(active, now):
                    return True
            time.sleep(0.001)
        return False


class _SyntheticCapture:
    backend = "synthetic"
    cursor_mode = cursor_applied_mode = "smart"
    cursor_visible = True

    def __init__(self, window: _Window, config: AppConfig) -> None:
        self.window = window
        self.config = config.capture
        self.index = 0
        self.patterns: dict[tuple[int, int, int], bytes] = {}

    def open(self) -> None:
        pass

    def read(self) -> Frame:
        options = self.window.options
        w, h = self.config.width or options.width, self.config.height or options.height
        self.cursor_applied_mode = self.cursor_mode
        phase = self.index % 4
        if options.quality:
            start = self.window.start
            moving = start is not None and time.perf_counter() - start >= options.seconds / 2
            phase = self.index // 4 % 24 if moving else 0
        self.index += 1
        key = (w, h, phase)
        if key not in self.patterns:
            if options.quality:
                self.patterns[key] = desktop_pattern(w, h, phase)
            else:
                offset = (phase * w) // 4
                row = bytes((32, 64, 192, 255)) * offset + bytes((160, 96, 32, 255)) * (w - offset)
                self.patterns[key] = row * h
        return Frame(data=self.patterns[key], width=w, height=h)

    def reconfigure(self, width: int, height: int, fps: int) -> None:
        self.config = replace(self.config, width=width, height=height, fps=fps)
        self.patterns.clear()

    def close(self) -> None:
        self.patterns.clear()


class _QualityTrace:
    def __init__(self, window: _Window) -> None:
        self.window = window
        self.samples: list[tuple[float, int, float]] = []
        self.events: list[_EncoderEvent] = []
        self.last_rate: int | None = None

    def install(self, patches: ExitStack) -> None:
        encode = InprocessEncoder.encode

        def trace_encode(instance: InprocessEncoder, frame: Frame) -> list[Packet]:
            requested = instance.force_keyframe
            stamp = time.perf_counter()
            rate = min(instance.target_bitrate, instance.config.bitrate_kbps * 1000)
            packets = encode(instance, frame)
            keyframe = any(packet.keyframe for packet in packets)
            if self.window.start is not None and (rate != self.last_rate or requested or keyframe):
                self.events.append({
                    "time": stamp,
                    "pts": frame.pts,
                    "target_bps": rate,
                    "requested_keyframe": requested,
                    "keyframe": keyframe,
                    "bytes": sum(len(packet.data) for packet in packets),
                })
            self.last_rate = rate
            return packets

        patches.enter_context(patch.object(InprocessEncoder, "encode", trace_encode))
        self.window.viewer.frame_ready.connect(self.sample)

    def sample(self, frame: Frame) -> None:
        if self.window.start is not None and (roi := _quality_roi(frame)) is not None:
            self.samples.append((time.perf_counter(), frame.pts, round(_edge_score(roi), 3)))

    def report(self) -> _Quality:
        recovery_at = self.window.recovery_at
        recovery_delay = next(
            (
                (event["time"] - recovery_at) * 1000
                for event in self.events
                if recovery_at is not None
                and event["time"] >= recovery_at
                and event["requested_keyframe"]
                and event["keyframe"]
            ),
            None,
        )
        return {
            "recovery_request_at": recovery_at,
            "recovery_keyframe_ms": recovery_delay,
            "measurement_start": self.window.start,
            "encoder_events": self.events,
            "edge_samples": self.samples,
        }


class _LocalSession:
    def __init__(self, options: _SessionOptions) -> None:
        self.window = _Window(options)
        self.host = DesktopConnection(self.window.host, "benchmark-host", HostSettings())
        self.viewer = DesktopConnection(self.window.viewer, "aaaaaaaa", HostSettings())
        self.preview = PreviewWidget()
        self.trace = _QualityTrace(self.window) if options.quality else None

    def prepare(self, patches: ExitStack) -> None:
        window = self.window
        options = window.options
        preview = self.preview
        preview.setWindowTitle("Elink benchmark")
        preview.resize(800, 490)
        preview.set_edge_padding(0)
        preview.set_display_mode(options.display)
        preview.show()
        window.viewer.frame_ready.connect(window.record_frame)
        window.viewer.frame_ready.connect(preview.set_frame)
        preview.presented.connect(window.record_draw)
        preview.presented.connect(window.viewer.frame_presented)
        self.viewer.picture_applied.connect(window.applied.append)
        window.viewer.cursor_changed.connect(window.cursors.append)
        self.host.error.connect(window.errors.append)
        self.viewer.error.connect(window.errors.append)
        root = Path(patches.enter_context(tempfile.TemporaryDirectory()))
        self.host.credentials, self.viewer.credentials = isolated_identities(
            root, self.host.identity
        )
        if options.synthetic_capture:
            patches.enter_context(
                patch("frontend.desktop.service._display_region", return_value=options.region()),
            )
            patches.enter_context(
                patch("backend.bootstrap.build_capture", partial(_SyntheticCapture, window)),
            )
        if self.trace is not None:
            self.trace.install(patches)

    def measure(self) -> _SessionReport:
        _listen_local(self.host)
        self.viewer.connect_peer(
            {
                "id": "benchmark-host",
                "ip": "127.0.0.1",
                "session_port": self.host.server.serverPort(),
                "desktop_tls": True,
            },
            self.window.options.viewer_settings(),
            control=False,
        )
        measurement: Measurement = {}
        if self.window.measure(self.host, self.viewer):
            measurement = _measurement(self.window, self.preview)
        return self.report(measurement, _apply_updates(self))

    def report(self, measurement: Measurement, changes: list[PictureChange]) -> _SessionReport:
        window = self.window
        options = window.options
        report: _SessionReport = {
            "transport": "webrtc",
            "codec": options.codec,
            "resolution": [options.width, options.height],
            "requested_fps": options.fps,
            "synthetic_capture": options.synthetic_capture,
            "frames": len(window.frames),
            "errors": window.errors,
            "phases": [self.host.phase, self.viewer.phase],
            "host": window.host.performance_report(),
            "viewer": window.viewer.performance_report(),
            "cursor": window.cursors[-1] if window.cursors else None,
            "last_frame_pts": window.frames[-1][1] if window.frames else None,
            "updates": changes,
            "bitrate_mbps": options.bitrate,
            "requested_display": options.display,
            "measurement": measurement,
        }
        if (
            "delivered_fps" in measurement
            and "drawn_fps" in measurement
            and "display_mode" in measurement
        ):
            report["delivered_fps"] = measurement["delivered_fps"]
            report["meets_target"] = measurement["drawn_fps"] >= 0.95 * options.fps and (
                options.display == "auto" or measurement["display_mode"] == options.display
            )
        if self.trace is not None:
            report["quality"] = self.trace.report()
        return report

    def shutdown(self) -> tuple[bool, bool]:
        self.viewer.disconnect_session()
        deadline = time.monotonic() + 15
        while (self.host.busy or self.viewer.busy) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.005)
        self.host.close()
        self.viewer.close()
        closed_cleanly = not self.host.busy and not self.viewer.busy
        workers_stopped = not self.window.host.running and not self.window.viewer.running
        self.host.deleteLater()
        self.viewer.deleteLater()
        self.preview.close()
        self.preview.deleteLater()
        QApplication.processEvents()
        return closed_cleanly, workers_stopped


@_benchmark(_SessionOptions)
def run(options: _SessionOptions) -> BenchmarkResult:
    """Measure a local WebRTC session, including live updates and shutdown.

    Returns:
        Session measurements, live change outcomes and shutdown status.

    Raises:
        RuntimeError: The requested desktop display or session is unavailable.

    """
    app = _application()
    if options.display == "gpu" and app.platformName() in {"offscreen", "minimal"}:
        message = "GPU benchmark requires an interactive desktop"
        raise RuntimeError(message)
    session = _LocalSession(options)
    # Keep the synthetic capture and encoder hooks installed through worker shutdown.
    with ExitStack() as patches:
        try:
            session.prepare(patches)
            report = session.measure()
        finally:
            closed_cleanly, workers_stopped = session.shutdown()
    return {**report, "closed_cleanly": closed_cleanly, "workers_stopped": workers_stopped}


def desktop_pattern(width: int, height: int, phase: int) -> bytes:
    """Render a desktop-like pattern for the requested motion phase.

    Returns:
        Packed RGB32 pixels, independent of the temporary Qt image.

    """
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#e8edf2"))
    painter = QPainter(image)
    painter.setFont(QFont("Segoe UI", 9))
    for y in range(12, height, 22):
        for x in range(12, width, 250):
            painter.setPen(QColor("#22374b" if y % 4 else "#354961"))
            painter.drawText(x, y, f"Desktop settings   {x:04d} / {y:04d}")
            painter.fillRect(x, y + 3, 205, 1, QColor("#8593a0"))
    x = min(300 + phase * 32, width - 300)
    painter.fillRect(x, height // 5, width // 3, height // 2, QColor("#44718a"))
    for y in range(height // 5 + 14, height * 7 // 10, 20):
        painter.setPen(QColor("#f4f7fa"))
        painter.drawText(x + 8, y, "Remote desktop window  /  Connection")
    painter.end()
    return bytes(image.constBits())


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--paired",
        choices=("host", "viewer"),
        help="Paired 1080p120, 10 Mbps via loopback signalling",
    )
    parser.add_argument(
        "--capture-backend",
        choices=("auto", "wgc", "dxgi", "d3d11", "dxcam", "gdi"),
        default="auto",
    )
    parser.add_argument(
        "--frame-marker",
        action="store_true",
        help="Show/count distinct 1080p desktop markers on paired endpoints",
    )
    parser.add_argument(
        "--frame-route",
        choices=("auto", "readback", "texture"),
        default="auto",
        help="Disable texture input or require verified GPU delivery on the paired host",
    )
    parser.add_argument("--port", type=int, default=24465)
    parser.add_argument(
        "--scenario",
        action="append",
        choices=("motion", "border", "pause", "combined"),
    )
    parser.add_argument("--pressure", action="store_true", help="Bounded Windows host memory load")
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--fps", type=int, default=120)
    parser.add_argument("--codec", choices=("h264", "hevc", "av1"), default="h264")
    parser.add_argument("--encoder", default="auto")
    parser.add_argument("--decoder", default="auto")
    parser.add_argument("--bitrate", type=int, choices=range(1, 51), metavar="Mbps", default=12)
    parser.add_argument("--warmup", type=float, default=3)
    parser.add_argument("--display", choices=("gpu", "cpu", "auto"), default="gpu")
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--quality", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--direct", action="store_true", help="Measure quality without WebRTC")
    parser.add_argument(
        "--update",
        dest="updates",
        nargs=3,
        type=int,
        action="append",
        metavar=("WIDTH", "HEIGHT", "FPS"),
        default=[],
    )
    parser.add_argument("--output", type=Path, default=Path("out/remote-benchmark.json"))
    return parser


class _Options(argparse.Namespace):
    paired: str | None
    port: int
    scenario: Sequence[str] | None
    seconds: float
    pressure: bool
    synthetic: bool
    output: Path
    display: str
    capture_backend: str
    frame_marker: bool
    frame_route: str
    width: int
    height: int
    fps: int
    encoder: str
    decoder: str
    updates: Sequence[Sequence[int]]
    bitrate: int
    warmup: float
    codec: str
    quality: bool
    direct: bool
    matrix: bool
    repeat: int


_MARKER_LIMIT = 300
_MIN_PORT = 1024
_MAX_PORT = 65535
_PAIRED_LIMIT = 600
_MIN_PRESSURE_SECONDS = 90
_MIN_DIRECT_SECONDS = 5
_MIN_QUALITY_WIDTH = 640
_MIN_QUALITY_HEIGHT = 480


def _validate_pair_mode(parser: argparse.ArgumentParser, args: _Options) -> None:
    role = args.paired
    if args.frame_marker and (not role or args.synthetic or args.seconds > _MARKER_LIMIT):
        parser.error("--frame-marker requires a real paired desktop and at most 300 seconds")
    if (args.capture_backend != "auto" or args.frame_route != "auto") and (
        role != "host" or args.synthetic or sys.platform != "win32"
    ):
        parser.error("capture and encoding overrides require a real Windows paired host")


def _validate_pair_limits(parser: argparse.ArgumentParser, args: _Options) -> None:
    if not _MIN_PORT <= args.port <= _MAX_PORT or not 0 < args.seconds <= _PAIRED_LIMIT:
        parser.error("invalid benchmark port or duration")
    if args.pressure and (
        args.paired != "host"
        or args.seconds < _MIN_PRESSURE_SECONDS
        or not hasattr(ctypes, "windll")
    ):
        parser.error("pressure requires a Windows host and at least 90 seconds")


def _paired_cli(parser: argparse.ArgumentParser, args: _Options) -> int | None:
    _validate_pair_mode(parser, args)
    role = args.paired
    if not role:
        if args.pressure or args.scenario:
            parser.error("use --paired for pressure or input scenarios")
        return None
    _validate_pair_limits(parser, args)
    success = paired(
        role,
        args.port,
        args.scenario or ["combined"],
        args.seconds,
        args.pressure,
        args.synthetic,
        args.output,
        args.display,
        args.capture_backend,
        args.frame_marker,
        args.frame_route,
    )
    return int(not success)


def _fixed_quality_size(args: _Options) -> bool:
    return (
        args.width >= _MIN_QUALITY_WIDTH and args.height >= _MIN_QUALITY_HEIGHT and not args.updates
    )


def _direct_cli(parser: argparse.ArgumentParser, args: _Options) -> int:
    output, repeat, matrix = args.output, args.repeat, args.matrix
    if (
        args.seconds < _MIN_DIRECT_SECONDS
        or not _fixed_quality_size(args)
        or args.fps < 1
        or repeat < 1
        or matrix
    ):
        parser.error(
            "direct benchmark requires at least 5 seconds and fixed dimensions of at least 640x480",
        )
    results = [
        direct_quality(
            args.seconds,
            args.width,
            args.height,
            args.fps,
            args.bitrate,
            args.codec,
            args.encoder,
        )
        for _ in range(repeat)
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(results, indent=2), encoding="utf-8")
    return int(any(not result["verified"] for result in results))


def _run_case(args: _Options, width: int, height: int, fps: int) -> BenchmarkResult:
    return run(
        seconds=args.seconds,
        width=width,
        height=height,
        fps=fps,
        encoder=args.encoder,
        decoder=args.decoder,
        synthetic=args.synthetic,
        updates=args.updates,
        bitrate=args.bitrate,
        warmup=args.warmup,
        display=args.display,
        codec=args.codec,
        quality=args.quality,
    )


def _quality_failed(quality: _Quality) -> bool:
    return quality["recovery_keyframe_ms"] is None or any(
        event["keyframe"] and not event["requested_keyframe"] for event in quality["encoder_events"]
    )


def _validate_session(parser: argparse.ArgumentParser, args: _Options) -> None:
    if args.seconds <= 0 or args.warmup < 0 or (args.matrix and args.updates):
        parser.error("invalid measurement window or matrix combined with live updates")
    if (
        args.repeat < 1
        or (args.matrix and args.repeat > 1)
        or (args.quality and not _fixed_quality_size(args))
    ):
        parser.error("quality benchmark requires stable dimensions of at least 640x480")


def _session_results(args: _Options) -> list[BenchmarkResult]:
    if args.matrix:
        return [
            _run_case(args, w, h, fps)
            for w, h in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160))
            for fps in (30, 60, 90, 120)
        ]
    return [_run_case(args, args.width, args.height, args.fps) for _ in range(args.repeat)]


def _write_results(args: _Options, results: list[BenchmarkResult]) -> None:
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            results if args.matrix or args.repeat > 1 else results[0],
            ensure_ascii=False,
            indent=2,
            default=list,
        ),
        encoding="utf-8",
    )
    for result in results:
        summary = {k: v for k, v in result.items() if k not in {"host", "viewer", "quality"}}
        sys.stdout.write(json.dumps(summary, ensure_ascii=False) + "\n")


def _session_cli(parser: argparse.ArgumentParser, args: _Options) -> int:
    _validate_session(parser, args)
    results = _session_results(args)
    _write_results(args, results)
    return int(
        any(
            not passed(result, args.updates)
            or (args.quality and _quality_failed(_required(result.get("quality"))))
            for result in results
        ),
    )


def main() -> int:
    """Run the selected benchmark.

    Returns:
        Zero on success, one on measurement failure.

    """
    parser = _parser()
    args = parser.parse_args(namespace=_Options())
    status = _paired_cli(parser, args)
    if status is not None:
        return status
    if args.direct:
        return _direct_cli(parser, args)
    return _session_cli(parser, args)


def _change_applied(change: PictureChange, expected: Sequence[int]) -> bool:
    applied = change["applied"]
    target = change["requested"]
    return (
        applied is not None
        and len(expected) == len(target)
        and all(a == b for a, b in zip(target, expected, strict=True))
        and [applied[k] for k in ("width", "height", "fps")] == target
        and change["last_frame_size"] == target[:2]
        and change["frames"] >= _MIN_UPDATE_FRAMES
        and change["phases"] == ["active", "active"]
    )


def _session_preserved(change: PictureChange) -> bool:
    return (
        change["transport_preserved"]
        and change["control_preserved"]
        and change["audio_preserved"]
        and change["pts_monotonic"]
    )


def passed(result: BenchmarkResult, updates: Sequence[Sequence[int]]) -> bool:
    """Check target delivery, shutdown and every requested live change.

    Returns:
        True only when all checks passed.

    """
    changes = result["updates"]
    return (
        not result["errors"]
        and result.get("meets_target", False)
        and result["closed_cleanly"]
        and result["workers_stopped"]
        and len(changes) == len(updates)
        and all(
            _change_applied(change, expected) and _session_preserved(change)
            for change, expected in zip(changes, updates, strict=True)
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
