# Copyright (c) 2026 Elink contributors
"""发送管线：采集 -> 编码 -> 封装 -> 字节 sink.

只负责连接与驱动，不实现任何算法：
- 采集线程以固定帧率取 ``Frame``，写入有界队列；
- 队列满时默认丢最旧的 ``Frame``，也可配置为保留队列、丢弃新帧；
- 编码线程取帧编码成 ``Packet``，交给封装器写成字节流。

退出顺序固定：停止采集 -> 冲刷队列 -> 冲刷编码 -> 关闭封装。
"""

from __future__ import annotations

import math
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypedDict

from backend.config.schema import VideoEncodeConfig
from backend.event.events import FrameDropped
from backend.logging.logger import get_logger
from backend.media.frame import Frame, PixelFormat
from backend.media.lifecycle import MediaPipeline, PendingUpdate, codec_diagnostics, media_resources
from backend.media.stream import CodecId, MediaType, StreamInfo
from backend.media.timebase import Timebase
from backend.media.video.codec.base import BaseEncoder
from backend.media.video.filter.framerate import FrameRateAdapter
from backend.media.video.filter.scaler import Scaler

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from concurrent.futures import Future
    from typing import Protocol, Unpack

    from backend.config.schema import CaptureConfig
    from backend.media.container.muxer import Muxer
    from backend.media.lifecycle import PipelineOptions
    from backend.media.packet import Packet
    from backend.media.video.filter.pixel_format import BaseVideoFilter

    class _VideoOptions(PipelineOptions, total=False):
        drop_oldest: bool

    class _Capture(Protocol):
        config: CaptureConfig
        cursor_state: dict[str, object]
        cursor_applied_mode: str

        @property
        def cursor_visible(self) -> bool | None: ...

        def open(self) -> None: ...
        def close(self) -> None: ...
        def read(self) -> Frame: ...
        def reconfigure(self, width: int, height: int, fps: float) -> Frame | None: ...


class _Picture(TypedDict):
    width: int
    height: int
    fps: float


logger = get_logger(__name__)
EncoderFactory = Callable[[StreamInfo, VideoEncodeConfig], BaseEncoder]
_QueuedFrame = tuple[Frame, float]
_SAMPLE_LIMIT = 4096


@dataclass
class VideoPipelineStats:
    """Accumulate capture, encoding and muxing statistics."""

    frames_captured: int = 0
    frames_dropped: int = 0
    frames_encoded: int = 0
    packets_written: int = 0
    keyframes: int = 0
    bytes_written: int = 0
    encode_seconds: float = 0.0
    wall_seconds: float = 0.0
    extra: dict[str, object] = field(default_factory=dict[str, object])

    def summary(self) -> str:
        """Format the counters and effective rates for the log.

        Returns:
            A single line of capture and encoding statistics for this run.

        """
        fps = self.frames_encoded / self.wall_seconds if self.wall_seconds else 0.0
        kbps = (self.bytes_written * 8 / 1000) / self.wall_seconds if self.wall_seconds else 0.0
        return (
            f"采集={self.frames_captured} 丢帧={self.frames_dropped} "
            f"编码={self.frames_encoded} 写出包={self.packets_written} "
            f"字节={self.bytes_written} 帧率={fps:.2f}fps 码率={kbps:.0f}kbps"
        )


class VideoPipeline(MediaPipeline[VideoPipelineStats]):
    """Drive capture and encoding on separate threads with bounded buffering."""

    def __init__(
        self,
        capture: _Capture,
        encoder_factory: EncoderFactory,
        muxer: Muxer,
        encode_config: VideoEncodeConfig | None = None,
        *,
        filters: list[BaseVideoFilter] | None = None,
        **options: Unpack[_VideoOptions],
    ) -> None:
        """Bind unopened capture, codec and output resources."""
        super().__init__("video", options.get("bus"))
        self.capture = capture
        self.encoder_factory = encoder_factory
        self.muxer = muxer
        self.encode_config = encode_config or VideoEncodeConfig()
        self.codec = options.get("codec", CodecId.H264)
        self.queue_size = 1 if self.encode_config.realtime else max(1, options.get("queue_size", 4))
        self._drop_oldest = options.get("drop_oldest", True)
        self.filters = filters or []
        self._drop_lock = threading.Lock()
        self._capture_thread: threading.Thread | None = None
        self._timebase = Timebase.mpegts()
        self._updates = PendingUpdate[_Picture]()
        self.encoder: BaseEncoder | None = None
        self._reset_run()

    def _reset_run(self) -> None:
        self._check_workers(self._capture_thread)
        self._capture_thread = None
        self._queue: queue.Queue[_QueuedFrame | None] = queue.Queue(maxsize=self.queue_size)
        self._stop_event = threading.Event()
        self._consumer_done = threading.Event()
        self._capture_error: Exception | None = None
        self._updates.reopen()
        self.process_diagnostics: Mapping[str, object] = {}
        self.stats = VideoPipelineStats()
        self._capture_ms: deque[float] = deque(maxlen=_SAMPLE_LIMIT)
        self._queue_ms: deque[float] = deque(maxlen=_SAMPLE_LIMIT)
        self._encode_ms: list[float] = []
        self.stats.extra.update(
            capture_ms=self._capture_ms,
            queue_ms=self._queue_ms,
            encode_ms=self._encode_ms,
        )

    def request_update(self, picture: _Picture) -> Future[None]:
        """Queue a picture change for the capture thread.

        Returns:
            A future cancelled when the worker can no longer apply the change.

        """
        return self._updates.submit(picture.copy())

    def run(self, duration_s: float | None = None, max_frames: int = 0) -> VideoPipelineStats:
        """Capture and drain frames, preserving the first failure through cleanup.

        Returns:
            The completed run's statistics.

        """
        with self._run(), media_resources() as resources:
            for video_filter in reversed(self.filters):
                resources.callback(video_filter.close)
            resources.callback(self.muxer.close)
            resources.callback(self.capture.close)
            resources.callback(self._close_encoder)
            resources.callback(self._finish_capture)
            if self._stop_event.is_set():
                return self.stats
            self.capture.open()
            worker = threading.Thread(
                target=self._capture_loop,
                args=(duration_s, max_frames),
                name="video-capture",
                daemon=True,
            )
            worker.start()
            self._capture_thread = worker
            try:
                self._consume()
            except Exception as exc:
                self.process_diagnostics = codec_diagnostics(self.encoder, exc)
                raise
            self.process_diagnostics = codec_diagnostics(self.encoder)
            return self.stats

    def _consume(self) -> None:
        frame = self._next_frame()
        if frame is None:
            self._check_capture()
            logger.warning("采集未产生任何帧")
            return
        self.stream = self._build_stream_info(frame)
        encoder = self.encoder = self.encoder_factory(self.stream, self.encode_config)
        encoder.open()
        self.stats.extra["encoder"] = encoder.name
        self.muxer.open([self.stream])
        self._encode(encoder, frame)
        while (frame := self._next_frame()) is not None:
            self._encode(encoder, frame)
        self._check_capture()
        self._write(encoder.flush())

    def _check_capture(self) -> None:
        if self._capture_error is not None:
            raise self._capture_error

    def _close_encoder(self) -> None:
        encoder, self.encoder = self.encoder, None
        if encoder is not None:
            encoder.close()

    def _finish_capture(self) -> None:
        self._consumer_done.set()
        self.stop()
        worker = self._capture_thread
        if worker is not None:
            worker.join(timeout=5)
            if worker.is_alive():
                logger.warning("视频采集线程未按时停止")
                return
        while not self._queue.empty():
            self._queue.get_nowait()

    def stop(self) -> None:
        """Stop taking new work while allowing the encoder to drain queued frames."""
        self._stop_event.set()
        self._updates.close()

    def _take_update(self, interval: float) -> tuple[float, Frame | None]:
        update = self._updates.take()
        if update is None:
            return interval, None
        picture, future = update
        try:
            new_interval = _frame_interval(picture["fps"])
            width, height = picture["width"], picture["height"]
            first = self.capture.reconfigure(width, height, picture["fps"])
            for video_filter in self.filters:
                if isinstance(video_filter, Scaler):
                    video_filter.width, video_filter.height = width, height
        except Exception as exc:
            future.set_exception(exc)
            logger.debug("采集参数更新失败，保留原帧间隔", exc_info=True)
            return interval, None
        future.set_result(None)
        return new_interval, first

    def _capture_loop(self, duration_s: float | None, max_frames: int) -> None:
        try:
            self._capture_frames(duration_s, max_frames)
        except Exception as exc:
            self._capture_error = exc
            logger.exception("采集失败，停止采集线程")
        finally:
            self._updates.close()
            # Never evict the last frame just to send EOF. An encoder failure
            # releases a producer blocked on an abandoned, full queue.
            while not self._consumer_done.is_set():
                try:
                    self._queue.put(None, timeout=0.05)
                    break
                except queue.Full:
                    continue

    def _capture_frames(self, duration_s: float | None, max_frames: int) -> None:
        interval = _frame_interval(self.capture.config.fps)
        next_deadline = time.perf_counter()
        deadline = next_deadline + duration_s if duration_s else None
        elapsed = 0.0
        while not self._stop_event.is_set() and (
            not max_frames or self.stats.frames_captured < max_frames
        ):
            if deadline is not None and time.perf_counter() >= deadline:
                break
            interval, first = self._take_update(interval)
            if self._stop_event.is_set():
                break
            frame = self._capture_frame(first, elapsed)
            if self._consumer_done.is_set():
                break
            elapsed += interval
            self.stats.frames_captured += 1
            self._offer((frame, time.perf_counter()))
            if self.stats.frames_captured == max_frames:
                break
            next_deadline = self._pace(next_deadline + interval)

    def _pace(self, deadline: float) -> float:
        now = time.perf_counter()
        if now >= deadline:
            return now
        self._stop_event.wait(deadline - now)
        return deadline

    def _capture_frame(self, first: Frame | None, elapsed: float) -> Frame:
        capture_begin = time.perf_counter()
        frame = first if first is not None else self.capture.read()
        self._capture_ms.append((time.perf_counter() - capture_begin) * 1000)
        # Keep timestamps on the frame grid, independent of scheduler jitter.
        grid_pts = self._timebase.ticks(elapsed)
        duration = frame.duration
        if duration is not None:
            duration = frame.timebase.rescale(duration, self._timebase)
        frame = frame.with_data(
            frame.data,
            timebase=self._timebase,
            pts=grid_pts,
            duration=duration,
        )
        if hasattr(self.capture, "cursor_applied_mode"):
            self.capture.cursor_state = {
                "mode": self.capture.cursor_applied_mode,
                "visible": self.capture.cursor_visible,
                "pts": grid_pts,
            }
        return frame

    def _offer(self, item: _QueuedFrame) -> None:
        while True:
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                if not self._drop_oldest:
                    self._record_drop("queue_full")
                    return
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    continue
                self._record_drop("queue_full")
            else:
                return

    def _record_drop(self, reason: str) -> None:
        # Capture evictions and filter drops happen on different threads.
        with self._drop_lock:
            self.stats.frames_dropped += 1
        if self.bus is not None:
            self.bus.publish(FrameDropped(reason=reason))

    def _encode(self, encoder: BaseEncoder, frame: Frame) -> None:
        begin = time.perf_counter()
        packets = encoder.encode(frame)
        elapsed = time.perf_counter() - begin
        self.stats.encode_seconds += elapsed
        if len(self._encode_ms) < _SAMPLE_LIMIT:
            self._encode_ms.append(round(elapsed * 1000, 3))
        self.stats.frames_encoded += 1
        self._write(packets)

    def _write(self, packets: Iterable[Packet]) -> None:
        for packet in packets:
            self.stats.bytes_written += self.muxer.write(packet)
            self.stats.packets_written += 1
            self.stats.keyframes += int(packet.keyframe)

    def _next_frame(self) -> Frame | None:
        while (item := self._queue.get()) is not None:
            frame, entered = item
            self._queue_ms.append((time.perf_counter() - entered) * 1000)
            for video_filter in self.filters:
                selected = (
                    video_filter.select(frame)
                    if isinstance(video_filter, FrameRateAdapter)
                    else video_filter.process(frame)
                )
                if selected is None:
                    self._record_drop("framerate")
                    break
                frame = selected
            else:
                return frame
        return None

    def _build_stream_info(self, frame: Frame) -> StreamInfo:
        fps = self.capture.config.fps
        for video_filter in self.filters:
            if isinstance(video_filter, FrameRateAdapter):
                fps = min(fps, video_filter.target_fps)
        return StreamInfo(
            stream_id=0,
            media_type=MediaType.VIDEO,
            codec=self.codec,
            timebase=self._timebase,
            width=frame.width,
            height=frame.height,
            framerate=fps,
            metadata={
                "pixel_format": (frame.pixel_format or PixelFormat.BGRA).value,
                "capture_backend": getattr(self.capture, "backend", "unknown"),
            },
        )


def _frame_interval(fps: float) -> float:
    if not math.isfinite(fps) or fps <= 0:
        message = "采集帧率必须是有限正数"
        raise ValueError(message)
    return 1 / fps
