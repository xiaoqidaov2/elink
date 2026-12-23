# Copyright (c) 2026 Elink contributors
"""音频管线：采集 -> 滤镜/增强 -> 编码 -> 输出.

与视频管线的关键差异：

- **不丢帧**：队列满时阻塞（背压），因为音频丢一帧就是可听见的爆音；
  带宽不足应该由 ``qos/bitrate.py`` 降码率，而不是在管线里丢样本；
- **更短的链路延迟**：默认 20ms 一帧，处理链路（NS/AGC）都是逐帧无缓冲的；
- **时钟即音频时钟**：音频帧的时间戳最稳定，通常反过来被用作 A/V 同步的主时钟。

输出侧交给 ``sink``（可以是封装器、SRT 通道或播放器），本类不关心具体承载。
"""

from __future__ import annotations

import queue
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from backend.event.events import PipelineError
from backend.logging.logger import get_logger
from backend.media.audio.capture.windows import wasapi_capture
from backend.media.audio.codec.decoding.aac import AacDecoder
from backend.media.audio.codec.encoding.aac import AacEncoder
from backend.media.audio.playback.windows import wasapi_playback
from backend.media.lifecycle import MediaPipeline, media_resources
from backend.media.stream import CodecId, MediaType, StreamInfo
from backend.media.timebase import Timebase

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from typing import Unpack

    from backend.media.audio.codec.base import AudioEncoder
    from backend.media.container.mpegts import MpegTsMuxer
    from backend.media.frame import Frame
    from backend.media.lifecycle import PipelineOptions
    from backend.media.packet import Packet

    class _Capture(Protocol):
        def open(self) -> None: ...
        def read(self) -> Frame | None: ...
        def close(self) -> None: ...

    class _Filter(Protocol):
        def process(self, frame: Frame, /) -> Frame: ...


logger = get_logger(__name__)


@runtime_checkable
class _Closable(Protocol):
    def close(self) -> None: ...


@dataclass
class AudioPipelineStats:
    """音频采集、编码及复用的累计结果."""

    frames_captured: int = 0
    frames_encoded: int = 0
    packets_out: int = 0
    bytes_out: int = 0
    queue_waits: int = 0
    wall_seconds: float = 0.0
    extra: dict[str, float] = field(default_factory=dict[str, float])

    @property
    def media_seconds(self) -> float:
        """返回已输出的媒体时长，单位秒."""
        return self.extra.get("media_seconds", 0.0)

    def summary(self) -> str:
        """格式化运行统计以写入日志.

        Returns:
            本次统计中的帧数、输出量、媒体时长与背压次数。

        """
        return (
            f"采集={self.frames_captured} 编码={self.frames_encoded} "
            f"输出包={self.packets_out} 字节={self.bytes_out} "
            f"媒体时长={self.media_seconds:.2f}s 背压等待={self.queue_waits}"
        )


class AudioPipeline(MediaPipeline[AudioPipelineStats]):
    """将采集和编码分离，在正常运行时保留每个音频帧."""

    def __init__(
        self,
        capture: _Capture,
        encoder: AudioEncoder,
        sink: Callable[[Packet], int] | None = None,
        *,
        filters: Sequence[_Filter] | None = None,
        **options: Unpack[PipelineOptions],
    ) -> None:
        """配置输入、处理链和有界队列，设备由 run 负责打开."""
        super().__init__("audio", options.get("bus"))
        self.capture = capture
        self.encoder = encoder
        self.sink = sink
        self.filters = filters or []
        self.queue_size = max(1, options.get("queue_size", 8))
        self.codec = options.get("codec", CodecId.AAC)
        self._worker: threading.Thread | None = None
        self._reset_run()

    def _reset_run(self) -> None:
        self._check_workers(self._worker)
        self._worker = None
        self.stats = AudioPipelineStats()
        self._queue: queue.Queue[Frame | None] = queue.Queue(maxsize=self.queue_size)
        self._stop = threading.Event()
        self._consumer_done = threading.Event()
        self._capture_ready = threading.Event()
        self._encoder_ready = threading.Event()
        self._capture_error: Exception | None = None

    # ---- 主入口 ----
    def run(self, duration_s: float | None = None, max_frames: int = 0) -> AudioPipelineStats:
        """在上一轮退出后运行采集及编码，结束时释放设备.

        Returns:
            本轮运行统计。

        """
        with self._run():
            if not self._stop.is_set():
                self._process(duration_s, max_frames)
            return self.stats

    def _process(self, duration_s: float | None, max_frames: int) -> None:
        worker = threading.Thread(
            target=self._capture_loop,
            args=(duration_s, max_frames),
            name="audio-capture",
            daemon=True,
        )
        with media_resources() as resources:
            worker.start()
            self._worker = worker
            try:
                self._capture_ready.wait()
                self._check_capture()
                if self._stop.is_set():
                    return
                resources.callback(self.encoder.close)
                self.encoder.open()
                self._encoder_ready.set()
                self._consume()
            finally:
                self._finish_capture(worker)

    def _consume(self) -> None:
        while True:
            frame = self._queue.get()
            try:
                if frame is None:
                    break
                self._encode(frame)
            finally:
                self._queue.task_done()
        self._check_capture()
        for packet in self.encoder.flush():
            self._emit(packet)

    def _check_capture(self) -> None:
        if self._capture_error is not None:
            raise self._capture_error

    def _finish_capture(self, worker: threading.Thread) -> None:
        # Release both an unopened producer and one blocked by backpressure.
        self._consumer_done.set()
        self.stop()
        self._encoder_ready.set()
        worker.join(timeout=3)
        if worker.is_alive():
            logger.warning("音频采集线程未按时停止")
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()

    def stop(self) -> None:
        """请求停止采集，让编码端排空已有帧."""
        self._stop.set()

    # ---- 内部 ----
    def _capture_loop(self, duration_s: float | None, max_frames: int) -> None:
        try:
            self._capture_frames(duration_s, max_frames)
        except Exception as exc:
            self._capture_error = exc
            logger.exception("音频采集失败")
            self._publish(PipelineError(stage="audio", message=str(exc)))
        finally:
            self._capture_ready.set()
            self._enqueue(None)

    def _capture_frames(self, duration_s: float | None, max_frames: int) -> None:
        # COM and loopback resources must be opened, used and closed on one thread.
        with media_resources() as resources:
            for audio_filter in reversed(self.filters):
                if isinstance(audio_filter, _Closable):
                    resources.callback(audio_filter.close)
            resources.callback(self.capture.close)
            self.capture.open()
            self._capture_ready.set()
            self._encoder_ready.wait()
            self._produce_frames(duration_s, max_frames)

    def _produce_frames(self, duration_s: float | None, max_frames: int) -> None:
        deadline = time.perf_counter() + duration_s if duration_s else None
        while not self._stop.is_set() and (
            not max_frames or self.stats.frames_captured < max_frames
        ):
            if deadline is not None and time.perf_counter() >= deadline:
                break
            try:
                frame = self.capture.read()
            except StopIteration:
                logger.info("音频采集到达流末尾")
                break
            if frame is None or self._consumer_done.is_set():
                break
            frame = self._apply_filters(frame)
            self.stats.frames_captured += 1
            self._enqueue(frame)

    def _enqueue(self, frame: Frame | None) -> None:
        while not self._consumer_done.is_set():
            try:
                self._queue.put(frame, timeout=0.1)
            except queue.Full:
                self.stats.queue_waits += 1
            else:
                return

    def _encode(self, frame: Frame) -> None:
        packets = self.encoder.encode(frame)
        self.stats.frames_encoded += 1
        for packet in packets:
            self._emit(packet)

    def _emit(self, packet: Packet) -> None:
        size = len(packet.data)
        if self.sink is not None:
            written = self.sink(packet)
            size = written or size
        self.stats.packets_out += 1
        self.stats.bytes_out += size
        samples = packet.duration or 0
        self.stats.extra["media_seconds"] = self.stats.extra.get("media_seconds", 0.0) + (
            samples / 1_000_000.0 if packet.timebase == Timebase.microseconds() else 0.0
        )

    def _apply_filters(self, frame: Frame) -> Frame:
        for audio_filter in self.filters:
            frame = audio_filter.process(frame)
        return frame

    def build_stream(self, frame: Frame) -> StreamInfo:
        """根据第一帧确定采样率和通道数，时间基为微秒.

        Returns:
            供编码与复用使用的音频流信息。

        """
        stream = StreamInfo(
            stream_id=0,
            media_type=MediaType.AUDIO,
            codec=self.codec,
            timebase=Timebase.microseconds(),
            sample_rate=frame.sample_rate,
            channels=frame.channels,
        )
        self.stream = stream
        return stream


class SessionAudio:
    """SRT audio stays on a separate worker; its queues cannot stall video."""

    def __init__(
        self,
        *,
        muxer: MpegTsMuxer | None = None,
        ffmpeg_path: str = "ffmpeg",
        muted: bool = False,
    ) -> None:
        """Start the session worker for either capture or playback."""
        self.muxer, self.ffmpeg_path = muxer, ffmpeg_path
        self.volume = 0.0 if muted else 1.0
        self.closed = threading.Event()
        self.queue: queue.Queue[Packet] = queue.Queue(maxsize=4)
        self._queue_lock = threading.Lock()
        self.playback: wasapi_playback.WasapiPlayback | None = None
        self.failure = ""
        self.packets = self.frames = 0
        self.stream = StreamInfo(
            stream_id=1,
            media_type=MediaType.AUDIO,
            codec=CodecId.AAC,
            sample_rate=48000,
            channels=2,
        )
        if muxer is not None:
            muxer.audio_stream = self.stream
        self.worker = threading.Thread(target=self._run, name="srt-audio", daemon=True)
        self.worker.start()

    def submit(self, packet: Packet) -> None:
        """Favor fresh playback data without blocking the video reader."""
        with self._queue_lock:
            if self.closed.is_set():
                return
            if self.queue.full():
                with suppress(queue.Empty):
                    self.queue.get_nowait()
                    self.queue.task_done()
            self.queue.put_nowait(packet)

    def _run(self) -> None:
        try:
            if self.muxer is None:
                self._play()
            else:
                self._capture(self.muxer)
        except Exception as exc:
            if not self.closed.is_set():
                self.failure = str(exc)
                logger.warning("系统声音不可用: %s", exc, exc_info=True)
        finally:
            self._stop()

    def _capture(self, muxer: MpegTsMuxer) -> None:
        while not self.closed.is_set() and not muxer.ready.wait(0.05):
            pass
        if self.closed.is_set():
            return
        with media_resources() as resources:
            capture = wasapi_capture.WasapiCapture()
            resources.callback(capture.close)
            capture.open()
            if self.closed.is_set():
                return
            encoder = AacEncoder(self.stream, bitrate_kbps=128, ffmpeg_path=self.ffmpeg_path)
            resources.callback(encoder.close)
            encoder.open()
            while not self.closed.is_set():
                frame = capture.read()
                if self.closed.is_set():
                    return
                for packet in encoder.encode(frame):
                    if self.closed.is_set():
                        return
                    muxer.write(packet)
                    self.packets += 1
                self.frames += 1

    def _play(self) -> None:
        with media_resources() as resources:
            if self.closed.is_set():
                return
            playback = self.playback = wasapi_playback.WasapiPlayback()
            resources.callback(playback.close)
            playback.volume = self.volume
            playback.open()
            if self.closed.is_set():
                return
            decoder = AacDecoder(self.stream, ffmpeg_path=self.ffmpeg_path)
            resources.callback(decoder.close)
            decoder.open()
            while not self.closed.is_set():
                try:
                    packet = self.queue.get(timeout=0.05)
                except queue.Empty:
                    continue
                try:
                    if self.closed.is_set():
                        return
                    self.packets += 1
                    for frame in decoder.decode(packet):
                        if self.closed.is_set():
                            return
                        playback.write(frame)
                        self.frames += 1
                finally:
                    self.queue.task_done()

    def _stop(self) -> None:
        with self._queue_lock:
            self.closed.set()
            with suppress(queue.Empty):
                while True:
                    self.queue.get_nowait()
                    self.queue.task_done()

    def close(self) -> None:
        """Signal shutdown and wait for device cleanup on the owning thread."""
        self._stop()
        if self.worker is not threading.current_thread():
            self.worker.join(timeout=5)
