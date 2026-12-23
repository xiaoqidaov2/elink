# Copyright (c) 2026 Elink contributors
"""接收管线：字节流 -> 解封装 -> 解码 -> 渲染.

同样只做连接与驱动：字节源（文件 or SRT）由上层注入，解封装负责
``bytes -> Packet``，解码负责 ``Packet -> Frame``，渲染端负责把 ``Frame``
写图或上屏。

分辨率问题：TS 的 PMT 只给 stream_type，不给宽高；宽高在 SPS 里，因此要先
缓存若干个 ``Packet``，等拿到 SPS 再确定解码器输出尺寸，然后按顺序回灌。
"""

from __future__ import annotations

import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from backend.config.schema import VideoEncodeConfig
from backend.errors.codec import DecodeError
from backend.logging.logger import get_logger
from backend.media.lifecycle import MediaPipeline, codec_diagnostics, media_resources
from backend.media.stream import MediaType, StreamInfo
from backend.media.video.codec.base import BaseDecoder, SwitchableDecoder
from backend.media.video.codec.probe import detect_video_dimensions
from backend.media.video.codec.recovery import RecoveryPoint

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from typing import Protocol

    from backend.event.bus import EventBus
    from backend.media.container.demuxer import Demuxer
    from backend.media.frame import Frame
    from backend.media.packet import Packet

    class _Renderer(Protocol):
        def open(self) -> None: ...
        def render(self, frame: Frame, /) -> object: ...
        def close(self) -> None: ...


logger = get_logger(__name__)
DecoderFactory = Callable[[StreamInfo, VideoEncodeConfig], BaseDecoder]
_Decoder = BaseDecoder | SwitchableDecoder
_SAMPLE_LIMIT = 4096
_MAX_START_PACKETS = 240
_MAX_START_BYTES = 32 * 1024 * 1024
_START_TIMEOUT = 10
_MAX_WIDTH = 7680
_MAX_HEIGHT = 4320


@dataclass
class ReceivePipelineStats:
    """Accumulate video transport, decode and presentation statistics."""

    packets_read: int = 0
    bytes_read: int = 0
    frames_decoded: int = 0
    frames_rendered: int = 0
    keyframes: int = 0
    first_pts: int | None = None
    last_pts: int | None = None
    wall_seconds: float = 0.0
    extra: dict[str, object] = field(default_factory=dict[str, object])

    @property
    def media_seconds(self) -> float:
        """Duration between the first and last media timestamps in seconds."""
        if self.first_pts is None or self.last_pts is None:
            return 0.0
        return (self.last_pts - self.first_pts) / 90_000

    def summary(self) -> str:
        """Format media duration, throughput and totals for the log.

        Returns:
            A single line of receiver statistics for this run.

        """
        fps = self.frames_decoded / self.wall_seconds if self.wall_seconds else 0.0
        return (
            f"读包={self.packets_read} 解码帧={self.frames_decoded} "
            f"渲染帧={self.frames_rendered} 关键帧={self.keyframes} "
            f"媒体时长={self.media_seconds:.2f}s 解码帧率={fps:.2f}fps"
        )


class ReceivePipeline(MediaPipeline[ReceivePipelineStats]):
    """Demultiplex, decode and present video on the owning workers."""

    def __init__(
        self,
        demuxer: Demuxer,
        decoder_factory: DecoderFactory,
        renderer: _Renderer,
        encode_config: VideoEncodeConfig | None = None,
        bus: EventBus | None = None,
    ) -> None:
        """Bind the stream source, decoder factory and renderer."""
        super().__init__("receive", bus)
        self.demuxer = demuxer
        self.decoder_factory = decoder_factory
        self.renderer = renderer
        self.encode_config = encode_config or VideoEncodeConfig()
        self.abort_source: Callable[[], None] | None = None
        self.audio_sink: Callable[[Packet], None] | None = None
        self._decoder: _Decoder | None = None
        self._stop_lock = threading.Lock()
        self._abort_thread: threading.Thread | None = None
        self._receiver: threading.Thread | None = None
        self._reset_run()

    def _reset_run(self) -> None:
        with self._stop_lock:
            self._check_workers(self._receiver, self._abort_thread)
            self._receiver = self._abort_thread = None
            self._stop = threading.Event()
        self._received = threading.Event()
        self._packets: queue.Queue[tuple[Packet, float, bool]] = queue.Queue(maxsize=4)
        self._receive_error: Exception | None = None
        self.process_diagnostics: Mapping[str, object] = {}
        self.stats = ReceivePipelineStats()
        self._dropped = 0
        self._resets = 0
        self._decode_ms: list[float] = []
        self._render_ms: list[float] = []
        self.stats.extra.update(decode_feed_ms=self._decode_ms, render_ms=self._render_ms)

    @property
    def decoder(self) -> _Decoder | None:
        """Current decoder, available only while a stream is being received."""
        return self._decoder

    def stop(self) -> None:
        """Wake the receive and decoder workers without blocking the UI on the source."""
        with self._stop_lock:
            self._stop.set()
            if self.abort_source is not None and self._abort_thread is None:
                worker = threading.Thread(
                    target=self.abort_source,
                    name="receive-stop",
                    daemon=True,
                )
                worker.start()
                self._abort_thread = worker
        abort: Callable[[], None] | None = getattr(self._decoder, "abort", None)
        if abort is not None:
            abort()

    def _video_packets(self) -> Iterator[Packet]:
        while not self._stop.is_set():
            packet = self.demuxer.read()
            if packet is None or self._stop.is_set():
                return
            if packet.media_type == MediaType.AUDIO:
                if self.audio_sink is not None:
                    self.audio_sink(packet)
                continue
            if self.encode_config.realtime and packet.codec.value != self.encode_config.codec:
                message = "视频格式与协商结果不一致"
                raise DecodeError(message)
            self.stats.packets_read += 1
            self.stats.bytes_read += len(packet.data)
            self.stats.keyframes += int(packet.keyframe)
            if self.stats.first_pts is None:
                self.stats.first_pts = packet.pts
            if packet.pts is not None:
                self.stats.last_pts = packet.pts
            yield packet

    def _discard_backlog(self) -> None:
        while True:
            try:
                self._packets.get_nowait()
            except queue.Empty:
                break
            self._dropped += 1
        self.stats.extra["packets_dropped"] = self._dropped

    def _receive(self) -> None:
        try:
            self._buffer_packets()
        except Exception as exc:
            if not self._stop.is_set():
                self._receive_error = exc
                logger.debug("视频接收线程异常退出", exc_info=True)
        finally:
            self._received.set()

    def _buffer_packets(self) -> None:
        recovery = RecoveryPoint()
        recovering = False
        for packet in self._video_packets():
            recovery.observe(packet)
            if self._packets.full():
                self._discard_backlog()
                recovering = True
            if recovering:
                restored = recovery.recover(packet)
                if restored is None:
                    self._dropped += 1
                    self.stats.extra["packets_dropped"] = self._dropped
                    continue
                self._packets.put_nowait((restored, time.perf_counter(), True))
                recovering = False
            else:
                self._packets.put_nowait((packet, time.perf_counter(), False))

    def _packet_stream(self) -> Iterator[tuple[Packet, bool]]:
        if not self.encode_config.realtime:
            for packet in self._video_packets():
                yield packet, False
            return
        worker = threading.Thread(target=self._receive, name="video-receive", daemon=True)
        worker.start()
        self._receiver = worker
        samples: deque[float] = deque(maxlen=_SAMPLE_LIMIT)
        self.stats.extra["decode_queue_ms"] = samples
        while not self._stop.is_set():
            if self._receive_error is not None:
                raise self._receive_error
            try:
                packet, entered, reset = self._packets.get(timeout=0.05)
            except queue.Empty:
                if self._received.is_set() and self._packets.empty():
                    break
                continue
            samples.append((time.perf_counter() - entered) * 1000)
            yield packet, reset
        if self._receive_error is not None:
            raise self._receive_error

    def run(self) -> ReceivePipelineStats:
        """Decode the stream and release all resources after failure or EOF.

        Returns:
            Statistics for the decoded stream.

        """
        with self._run() as started_at, media_resources() as resources:
            resources.callback(self.demuxer.close)
            resources.callback(self.renderer.close)
            resources.callback(self._close_decoder)
            resources.callback(self._join_workers)
            resources.callback(self.stop)
            if self._stop.is_set():
                return self.stats
            self.demuxer.open()
            self.renderer.open()
            preparation: object = getattr(self.renderer, "prepare_ms", None)
            if preparation is not None:
                self.stats.extra["display_prepare_ms"] = preparation
            try:
                self._consume(started_at)
            except Exception as exc:
                if self._decoder is not None:
                    self.process_diagnostics = codec_diagnostics(self._decoder, exc)
                raise
            self.process_diagnostics = codec_diagnostics(self._decoder)
            return self.stats

    def _join_workers(self) -> None:
        if self._abort_thread is not None:
            self._abort_thread.join(timeout=6)
        if self._receiver is not None:
            self._receiver.join(timeout=5)

    def _close_decoder(self) -> None:
        decoder, self._decoder = self._decoder, None
        if decoder is not None:
            decoder.close()

    def _reset(self, packet: Packet) -> None:
        reset: Callable[[Packet], None] | None = getattr(self._decoder, "reset", None)
        if reset is None:
            self._close_decoder()
        else:
            reset(packet)
        self._resets += 1
        self.stats.extra["decoder_resets"] = self._resets

    def _consume(self, started_at: float) -> None:
        pending: list[Packet] = []
        buffered_bytes = 0
        for packet, reset in self._packet_stream():
            if reset:
                pending.clear()
                buffered_bytes = 0
                self._reset(packet)
            if self._decoder is not None:
                self._decode(self._decoder, packet)
                continue
            pending.append(packet)
            buffered_bytes += len(packet.data)
            if (
                len(pending) > _MAX_START_PACKETS
                or buffered_bytes > _MAX_START_BYTES
                or time.perf_counter() - started_at > _START_TIMEOUT
            ):
                message = "等待视频初始化参数超时"
                raise DecodeError(message)
            self._decoder = self._open_decoder(pending)
            if self._decoder is not None:
                for buffered in pending:
                    self._decode(self._decoder, buffered)
                pending.clear()
                buffered_bytes = 0
        self._drain(pending)

    def _drain(self, pending: list[Packet]) -> None:
        if self._stop.is_set():
            return
        if self._decoder is not None:
            for frame in self._decoder.flush():
                self._render(frame)
        elif pending:
            streams = self.demuxer.streams
            codec = streams[0].codec.value if streams else "?"
            message = f"未能从 {codec} 码流中解析出参数集（SPS），无法确定解码输出尺寸"
            raise DecodeError(message)
        else:
            logger.warning("流中没有任何可解码的包")

    def _decoder_dimensions(
        self,
        base: StreamInfo,
        pending: list[Packet],
    ) -> tuple[int, int] | None:
        for packet in pending:
            parsed = detect_video_dimensions(packet.data, base.codec)
            if parsed:
                return parsed
        if base.width and base.height:
            return base.width, base.height
        if self.encode_config.width and self.encode_config.height:
            return self.encode_config.width, self.encode_config.height
        return None

    def _decoder_stream(self, pending: list[Packet]) -> StreamInfo | None:
        streams = self.demuxer.streams
        if not streams:
            return None
        base = streams[0]
        dimensions = self._decoder_dimensions(base, pending)
        if dimensions is None:
            return None

        width, height = dimensions
        if not (0 < width <= _MAX_WIDTH and 0 < height <= _MAX_HEIGHT):
            message = "无效视频尺寸"
            raise DecodeError(message)
        if self.encode_config.realtime and base.codec.value != self.encode_config.codec:
            message = "视频格式与协商结果不一致"
            raise DecodeError(message)
        return base.copy_with(width=width, height=height)

    def _open_decoder(self, pending: list[Packet]) -> _Decoder | None:
        stream = self._decoder_stream(pending)
        if stream is None:
            return None
        self.stream = stream
        logger.info(
            "解码参数就绪: codec=%s 分辨率=%dx%d",
            stream.codec.value,
            stream.width,
            stream.height,
        )

        decoder = self.decoder_factory(stream, self.encode_config)
        with media_resources() as resources:
            resources.callback(decoder.close)
            try:
                self._configure_decoder(decoder)
                decoder.open()
                if self.encode_config.realtime:
                    self._bind_timings(decoder)
            except Exception as exc:
                self.process_diagnostics = codec_diagnostics(decoder, exc)
                raise
            active = SwitchableDecoder(decoder) if self.encode_config.realtime else decoder
            resources.pop_all()
        return active

    def _configure_decoder(self, decoder: BaseDecoder) -> None:
        self.stats.extra["decoder"] = decoder.name
        if not self.encode_config.realtime:
            return
        if hasattr(decoder, "native_output"):
            decoder.native_output = getattr(self.renderer, "native_frames", False)
        if hasattr(decoder, "output_callback"):
            # An asynchronous reader can finish after close. Bind its original stop signal.
            stopped = self._stop

            def render(frame: Frame) -> None:
                if not stopped.is_set():
                    self._render(frame)

            decoder.output_callback = render

    def _bind_timings(self, decoder: BaseDecoder) -> None:
        # Reused decoders allocate their new timing windows during open().
        for source, field_name in (
            ("output_wait_ms", "decode_output_ms"),
            ("decode_ms", "decode_call_ms"),
            ("convert_ms", "pixel_convert_ms"),
        ):
            samples: object = getattr(decoder, source, None)
            if samples is not None:
                self.stats.extra[field_name] = samples

    def _decode(self, decoder: _Decoder, packet: Packet) -> None:
        if isinstance(decoder, SwitchableDecoder) and not decoder.switching:
            dimensions = detect_video_dimensions(packet.data, packet.codec)
            if dimensions and dimensions != (decoder.stream.width, decoder.stream.height):
                stream = decoder.stream.copy_with(width=dimensions[0], height=dimensions[1])
                config = replace(self.encode_config, width=dimensions[0], height=dimensions[1])
                decoder.request_switch(lambda: self.decoder_factory(stream, config))
        begin = time.perf_counter()
        frames = decoder.decode(packet)
        if isinstance(decoder, SwitchableDecoder):
            self.stream = decoder.stream
        elapsed_ms = (time.perf_counter() - begin) * 1000.0
        if len(self._decode_ms) < _SAMPLE_LIMIT:
            self._decode_ms.append(round(elapsed_ms, 3))
        for frame in frames:
            self._render(frame)

    def _render(self, frame: Frame) -> None:
        begin = time.perf_counter()
        self.stats.frames_decoded += 1
        if self.renderer.render(frame) is not None:
            self.stats.frames_rendered += 1
        elapsed_ms = (time.perf_counter() - begin) * 1000.0
        if len(self._render_ms) < _SAMPLE_LIMIT:
            self._render_ms.append(round(elapsed_ms, 3))
