"""WebRTC 媒体轨道。

一条轨道 = 「一个 SSRC + 一种编码 + 一组 RTP 序号」，负责：

- 发送：``Packet`` -> RTP 包（分片、marker、时间戳）；
- 接收：RTP 包 -> ``Packet``（重组 FU-A、按 marker 切 AU）；
- 统计：序号连续性、抖动（喂给 QoS 与 RTCP）。

传输细节（SRTP 加密、DTLS 握手）由底层栈负责，本层不感知。
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from fractions import Fraction

import av
from aiortc import MediaStreamTrack
from aiortc.codecs.h264 import H264Encoder
from aiortc.jitterbuffer import JitterBuffer
from aiortc.mediastreams import MediaStreamError

from backend.logging.logger import get_logger
from backend.media.container.rtp import (
    H264RtpDepacketizer,
    H264RtpPacketizer,
    RtpPacket,
    RtpSessionState,
    depacketize_video,
    packetize_video,
)
from backend.media.frame import Frame, FrameDomain
from backend.media.packet import Packet
from backend.media.stream import CodecId

logger = get_logger(__name__)


@dataclass
class TrackStats:
    packets_sent: int = 0
    bytes_sent: int = 0
    packets_received: int = 0
    packets_lost: int = 0
    frames_sent: int = 0
    frames_received: int = 0
    last_activity: float = field(default_factory=time.monotonic)

    def summary(self) -> str:
        return (
            f"发送 {self.frames_sent} 帧/{self.packets_sent} 包 "
            f"接收 {self.frames_received} 帧/{self.packets_received} 包 "
            f"丢 {self.packets_lost}"
        )


class MediaTrack:
    """一路媒体轨道（当前支持 H.264）。"""

    def __init__(
        self,
        *,
        payload_type: int = 96,
        ssrc: int = 0,
        codec: CodecId = CodecId.H264,
        mid: str = "0",
        max_payload: int = 1200,
    ) -> None:
        if codec is not CodecId.H264:
            logger.warning("轨道 %s 只实现了 H.264 的 RTP 打包，当前按 H.264 处理", codec.value)
        self.payload_type = payload_type
        self.ssrc = ssrc
        self.codec = codec
        self.mid = mid

        self.packetizer = H264RtpPacketizer(
            payload_type=payload_type, ssrc=ssrc, max_payload=max_payload
        )
        self.depacketizer = H264RtpDepacketizer(payload_type=payload_type)
        self.session = RtpSessionState()
        self.stats = TrackStats()

    # ---- 发送 ----
    def send_packet(self, packet: Packet) -> list[RtpPacket]:
        rtp_packets = self.packetizer.packetize(packet)
        self.stats.frames_sent += 1
        self.stats.packets_sent += len(rtp_packets)
        self.stats.bytes_sent += sum(item.size for item in rtp_packets)
        self.stats.last_activity = time.monotonic()
        return rtp_packets

    # ---- 接收 ----
    def receive_rtp(self, data: bytes) -> Packet | None:
        rtp = RtpPacket.unpack(data)
        self.session.observe(rtp.sequence, rtp.timestamp)
        self.stats.packets_received += 1
        self.stats.packets_lost = self.session.lost
        self.stats.last_activity = time.monotonic()

        packet = self.depacketizer.push(rtp)
        if packet is not None:
            self.stats.frames_received += 1
        return packet

    # ---- 统计 ----
    @property
    def loss_rate(self) -> float:
        return self.session.loss_rate

    @property
    def jitter_ms(self) -> float:
        """RTP 抖动的毫秒表示（时钟 90kHz）。"""
        return self.session.jitter / 90.0

    def describe(self) -> str:
        return f"track[{self.mid}] ssrc=0x{self.ssrc:08X} pt={self.payload_type} {self.stats.summary()}"

    def close(self) -> None:
        self.depacketizer.reset()


# Native tracks are separate from the packetizer above: aiortc owns RTP/RTCP.
class DesktopTrack(MediaStreamTrack):
    kind = "video"
    metrics = None

    def __init__(self, capture, failure, metrics=None):
        super().__init__()
        self.metrics = metrics
        self.capture, self.failure = capture, failure
        self.loop = asyncio.get_running_loop()
        self.ready = asyncio.Event()
        self._closed = threading.Event()
        self._latest = None
        self._captured_at = 0.0
        self._max_age = 2 / capture.config.fps
        self.stale_frames = 0
        self._lock = threading.Lock()
        self.capture_ms = deque(maxlen=4096)
        self.frames = 0
        self.origin_pts = None
        self._updates = queue.Queue(maxsize=1)
        from backend.qos.pacing import CaptureActivity

        self.activity = CaptureActivity()
        self.capture.wake = self.wake
        self._worker = threading.Thread(target=self._capture, name="rtc-capture", daemon=True)
        self._worker.start()

    def wake(self):
        self.activity.wake()
        arrived = getattr(getattr(self.capture, "_source", None), "arrived", None)
        if arrived is not None:
            arrived.set()

    def _capture(self):
        try:
            self.capture.open()
            from backend.qos.pacing import FrameClock

            clock = FrameClock(self.capture.config.fps)
            started = time.perf_counter()
            last_delivery = None
            while not self._closed.is_set():
                first = None
                try:
                    picture, future = self._updates.get_nowait()
                except queue.Empty:
                    pass
                else:
                    if future.set_running_or_notify_cancel():
                        try:
                            with self._lock:
                                self._latest = None
                            options = {
                                key: picture[key]
                                for key in ("gpu_enabled", "restore_backend")
                                if key in picture
                            }
                            if "capture_backend" in picture:
                                options["backend"] = picture["capture_backend"]
                            first = self.capture.reconfigure(
                                picture["width"], picture["height"], picture["fps"], **options
                            )
                            last_delivery = None
                            clock = FrameClock(picture["fps"])
                            with self._lock:
                                self._max_age = 2 / picture["fps"]
                        except Exception as exc:
                            future.set_exception(exc)
                            if (
                                getattr(self.capture, "backend", None) == ""
                                or "restore_backend" in picture
                            ):
                                raise
                        else:
                            future.set_result(None)
                skipped, late_ms = (
                    (0, 0.0)
                    if first is not None
                    else self.activity.wait(clock, getattr(self.capture, "_source", None))
                )
                if self._closed.is_set():
                    break
                begin = time.perf_counter()
                frame = first if first is not None else self.capture.read()
                captured = time.perf_counter()
                self.capture_ms.append((captured - begin) * 1000)
                if (
                    getattr(self.capture, "wgc_sample", None) is not None
                    and self.capture._source.reused
                    and last_delivery is not None
                    and captured - last_delivery < 0.2
                    and captured - self.activity.last_input > 0.5
                ):
                    if self.metrics:
                        self.metrics.record(counts={"wgc_idle_skipped": 1})
                    continue
                last_delivery = captured
                frame.pts = round((captured - started) * 90000)
                self.capture.cursor_state = {
                    "mode": self.capture.cursor_applied_mode,
                    "visible": self.capture.cursor_visible,
                    "pts": frame.pts - (self.origin_pts or 0),
                }
                with self._lock:
                    replaced = self._latest is not None
                    self._latest = frame
                    self._captured_at = captured
                if self.metrics:
                    counts = {"clock_skips": skipped, "capture_replaced": int(replaced)}
                    timings = getattr(self.capture, "gdi_sample", None) or {}
                    wgc = getattr(self.capture, "wgc_sample", None)
                    if wgc is not None:
                        timings = wgc
                        counts["wgc_reused" if self.capture._source.reused else "wgc_new"] = 1
                        if "wgc_readback_ms" in timings:
                            counts.update(raw_readbacks=1, readback_bytes=frame.size)
                    dxgi = getattr(self.capture, "dxgi_sample", None)
                    if dxgi:
                        reused, wait, copy = dxgi
                        counts["dxgi_reused" if reused else "dxgi_new"] = 1
                        timings["dxgi_wait_ms"] = wait
                        if not reused:
                            timings["dxgi_copy_ms"] = copy
                    pts = frame.pts - self.origin_pts if self.origin_pts is not None else 0
                    self.metrics.record(
                        "captured",
                        pts,
                        counts=counts,
                        capture_ms=self.capture_ms[-1],
                        clock_late_ms=late_ms,
                        **timings,
                    )
                self.frames += 1
                if not replaced:
                    self.loop.call_soon_threadsafe(self.ready.set)
        except Exception as exc:
            if not self._closed.is_set():
                self.failure(exc)
        finally:
            with self._lock:
                self._latest = None
            self.capture.wake = None
            self.capture.close()
            self.loop.call_soon_threadsafe(self.ready.set)

    async def recv(self):
        while not self._closed.is_set():
            await self.ready.wait()
            self.ready.clear()
            with self._lock:
                frame, self._latest = self._latest, None
                age = time.perf_counter() - self._captured_at
                if frame is not None and age > self._max_age:
                    self.stale_frames += 1
                    if self.metrics:
                        self.metrics.record(counts={"stale": 1})
                    continue
            if frame is not None:
                if self.origin_pts is None:
                    self.origin_pts = frame.pts
                frame = frame.with_data(frame.data, pts=frame.pts - self.origin_pts)
                if frame.domain == FrameDomain.D3D11:
                    # aiortc dispatches av.Frame to encode(), all other objects to pack().
                    image = av.VideoFrame()
                    image.pts, image.time_base = frame.pts, Fraction(1, 90000)
                    image.opaque = frame
                else:
                    image = frame.to_av()
                if self.metrics:
                    self.metrics.record("dequeued", frame.pts, capture_queue_ms=age * 1000)
                    self.dispatched_at = time.perf_counter()
                return image
        raise MediaStreamError

    def request_update(self, picture):
        from concurrent.futures import Future

        future = Future()
        self._updates.put_nowait((picture, future))
        self.wake()
        return future

    def stop(self):
        if not self._closed.is_set():
            self.failure(RuntimeError("WebRTC 视频发送已停止"))
        self._closed.set()
        self.wake()
        self.ready.set()
        super().stop()

    async def close(self):
        self.stop()
        await asyncio.to_thread(self._worker.join, 5)


class EncodeAhead:
    """Keep one encoded frame in flight while aiortc sends the previous one."""

    def __init__(self, sender):
        self._encode = sender._next_encoded_frame
        self._task = None
        self._paused = False
        self._closed = False
        self._drained = asyncio.Event()
        run = sender._run_rtp

        async def run_rtp(codec):
            try:
                await run(codec)
            finally:
                await self.close()

        sender._next_encoded_frame = self.next_frame
        sender._run_rtp = run_rtp

    async def next_frame(self, codec):
        if self._closed:
            raise MediaStreamError
        if self._task is None:
            self._drained.set()
            self._task = asyncio.create_task(self._encode(codec))
        frame = await asyncio.shield(self._task)
        self._task = None if self._paused else asyncio.create_task(self._encode(codec))
        return frame

    @asynccontextmanager
    async def ordered_update(self):
        self._paused = True
        self._drained.clear()
        try:
            await self._drained.wait()
            if self._closed:
                raise MediaStreamError
            yield
        finally:
            self._paused = False

    async def close(self):
        self._closed = True
        self._drained.set()
        # aiortc has stopped the track; let an encoder executor call finish
        # before the session releases the codec context.
        task = self._task
        if task is not None:
            await asyncio.gather(asyncio.shield(task), return_exceptions=True)
            self._task = None


class SelectedEncoder(H264Encoder):
    def __init__(self, adapter, stats, failure, track=None):
        super().__init__()
        self.adapter = adapter
        self.stats = stats
        self._opened = False
        self.failure = failure
        self._parameter_sets = {}
        self.track = track

    @property
    def target_bitrate(self):
        return self.adapter.target_bitrate

    @target_bitrate.setter
    def target_bitrate(self, value):
        if hasattr(self, "adapter"):
            self.adapter.target_bitrate = max(
                300000, min(value, self.adapter.config.bitrate_kbps * 1000)
            )

    def encode(self, image, force_keyframe=False):
        try:
            return self._encode(image, force_keyframe)
        except Exception as exc:
            self.failure(exc)
            raise

    def _encode(self, image, force_keyframe):
        started = time.perf_counter()
        if not self._opened:
            self.adapter.open()
            self._opened = True
        self.adapter.force_keyframe = force_keyframe or getattr(
            self.adapter, "force_keyframe", False
        )
        if force_keyframe and self.track:
            self.track.wake()
        begin = time.perf_counter()
        if isinstance(image.opaque, Frame):
            frame, image.opaque = image.opaque, None
        else:
            frame = Frame.from_av(image, native=True)
        packets = self.adapter.encode(frame)
        self.stats.extra.setdefault("encode_ms", deque(maxlen=4096)).append(
            (time.perf_counter() - begin) * 1000
        )
        self.stats.frames_encoded += int(bool(packets))
        encoded_bytes = sum(p.size for p in packets)
        keyframes = sum(p.keyframe for p in packets)
        self.stats.bytes_written += encoded_bytes
        self.stats.keyframes += keyframes
        payloads = []
        for packet in packets:
            if packet.codec is not CodecId.H264:
                payloads.extend(packetize_video(packet.codec.value, packet.data))
                continue
            nals = list(self._split_bitstream(packet.data))
            types = {nal[0] & 31 for nal in nals if nal}
            for nal in nals:
                if nal and nal[0] & 31 in (7, 8):
                    self._parameter_sets[nal[0] & 31] = nal
            if 5 in types:
                nals = [
                    self._parameter_sets[k]
                    for k in (7, 8)
                    if k not in types and k in self._parameter_sets
                ] + nals
            payloads.extend(self._packetize(iter(nals)))
        if self.track and self.track.metrics and payloads:
            timings = {
                "executor_ms": (started - self.track.dispatched_at) * 1000,
                "encode_ms": self.stats.extra["encode_ms"][-1],
            }
            if self.adapter.convert_ms is not None:
                timings.update(convert_ms=self.adapter.convert_ms, codec_ms=self.adapter.codec_ms)
            counts = {
                "encoded_bytes": encoded_bytes,
                "keyframes": keyframes,
                "keyframe_bytes": sum(p.size for p in packets if p.keyframe),
            }
            if frame.domain == FrameDomain.D3D11:
                counts["bitstream_copy_bytes"] = encoded_bytes
                if self.adapter.frame_route == "d3d11-nv12-nvenc":
                    counts.update(
                        gpu_copies=1,
                        gpu_copy_bytes=frame.width * frame.height * 4,
                        gpu_conversions=1,
                    )
            self.track.metrics.record("encoded", frame.pts, counts=counts, **timings)
        return payloads, frame.pts


class LatestQueue(asyncio.Queue):
    async def put(self, item):
        self.put_latest(item)

    def put_latest(self, item):
        if self.full():
            self.get_nowait()
            if getattr(self, "metrics", None):
                self.metrics.record(counts={"decoded_replaced": 1})
        self.put_nowait(item)


class VideoJitterBuffer(JitterBuffer):
    """Keep aiortc NACK/reordering; expire a proven hole, not a slow frame."""

    def __init__(self, queue, metrics, fps):
        super().__init__(capacity=2048, is_video=True)
        self.queue, self.metrics = queue, metrics
        self.grace = max(0.25, 3 / max(1, fps))
        self.latest = self.last_packet = self.last_frame = self.gap_since = None
        self.ssrc = None
        self.skip_timestamp = None

    def add(self, packet):
        seq, now = packet.sequence_number, time.monotonic()
        self.last_packet, self.ssrc = now, packet.ssrc
        if self.metrics:
            self.metrics.record("rtp", seq)
        if self._origin is not None and (seq - self._origin) % 65536 >= 32768:
            # Late RTX must not reset aiortc back to a discarded generation.
            if self.metrics:
                self.metrics.record(counts={"rtp_late": 1})
            return False, None
        delta = (seq - self.latest) % 65536 if self.latest is not None else 1
        if 0 < delta < 32768:
            self.latest = seq
            if delta > 1:
                if self.gap_since is None:
                    self.gap_since = now
                if self.metrics:
                    self.metrics.record(counts={"rtp_missing": delta - 1})
        elif self.metrics:
            self.metrics.record(counts={"rtp_reordered": 1})
        if self.skip_timestamp is not None:
            if packet.timestamp == self.skip_timestamp:
                self._origin = (seq + 1) & 0xFFFF
                if self.metrics:
                    self.metrics.record(counts={"rtp_discarded": 1})
                return False, None
            self.skip_timestamp = None
        overflow, frame = super().add(packet)
        if overflow:
            self._expire("jitter_overflow")
            return False, None
        if frame is not None:
            self.last_frame = now
            if self.metrics:
                self.metrics.record("assembled", frame.timestamp)
        # All outstanding holes have been passed, including delayed repairs.
        if self._origin == self.latest:
            self.gap_since = None
        return False, frame

    def _expire(self, reason):
        tail = self._packets[self.latest % self.capacity]
        if tail is not None and not tail.marker:
            self.skip_timestamp = tail.timestamp
        if self.metrics:
            self.metrics.record(
                counts={"rtp_discarded": sum(p is not None for p in self._packets), reason: 1}
            )
        self.remove(self.capacity)
        self._origin = (self.latest + 1) & 0xFFFF
        self.gap_since = None
        self.queue.recover(stage="assembled")

    def check_progress(self, now):
        if (
            self.gap_since is None
            or self.last_frame is None
            or now - self.last_packet > self.grace
            or now - max(self.gap_since, self.last_frame) < self.grace
        ):
            return
        span = (self.latest - self._origin) % 65536 + 1
        packets = [self._packets[(self._origin + i) % self.capacity] for i in range(span)]
        if None not in packets:
            self.gap_since = None
        elif len({p.timestamp for p in packets if p is not None}) >= 2:
            self._expire("jitter_stalled")


class DecodeQueue(queue.Queue):
    """Only restart at an independent point and keep its contiguous suffix."""

    def __init__(self, decode, request_keyframe, codec=CodecId.H264, metrics=None, fps=30):
        # At 120 fps, a 50 ms receive burst already spans six dependent frames.
        super().__init__(maxsize=max(4, min(8, round(fps / 15))))
        self.metrics = metrics
        self.decode = decode
        self.request_keyframe = request_keyframe
        self.waiting_keyframe = self.stopped = False
        self.generation = 0
        self.recovering_since = self.last_error = self.stage = None
        self.last_output = self.last_input = self.pending_since = None
        from backend.media.video.codec.probe import RecoveryPoint

        self.codec = codec
        self._recovery = RecoveryPoint()

    def recover(self, error=None, *, stage="decoded", generation=None):
        with self.mutex:
            if self.stopped or (generation is not None and generation != self.generation):
                return
            self._recover(error, stage)
        self.request_keyframe()

    def _recover(self, error=None, stage="decoded", keep=()):
        if self.metrics:
            self.metrics.record(
                counts={"decode_discarded": len(self.queue) - len(keep), "recoveries": 1}
            )
        self.queue.clear()
        self.generation += 1
        self.waiting_keyframe = not keep
        for item in keep:
            item[1]._elink_generation = self.generation
            self.queue.append(item)
        if self.recovering_since is None:
            self.recovering_since = time.monotonic()
            self.stage = stage
        if error is not None:
            self.last_error = error

    def status(self):
        with self.mutex:
            now = time.monotonic()
            head = self.queue[0] if self.queue else None
            return dict(
                depth=len(self.queue),
                generation=self.generation,
                waiting=self.waiting_keyframe,
                oldest_ms=round((now - head[1]._elink_received) * 1000, 2) if head else 0,
                stage=self.stage,
                recovery_ms=round((now - self.recovering_since) * 1000, 2)
                if self.recovering_since is not None
                else None,
            )

    def _overflow(self):
        # Each candidate carries the parameter set from its own arrival, not a
        # later SPS/PPS. The oldest entry cannot fit with the incoming frame.
        candidates = list(self.queue)[1:]
        for index in range(len(candidates) - 1, -1, -1):
            first = candidates[index][1]
            if first._elink_key is not None:
                first.data, first._elink_reset = first._elink_key, True
                self._recover(keep=candidates[index:])
                return
        self._recover()

    def put(self, item, block=True, timeout=None):
        with self.mutex:
            if self.stopped:
                return
            if item is None:
                self.stopped = True
                self.generation += 1
                self.queue.clear()
            else:
                encoded = item[1]
                encoded._elink_received = self.last_input = time.monotonic()
                if self.pending_since is None:
                    self.pending_since = self.last_input
                if self.metrics:
                    self.metrics.record(
                        "received", encoded.timestamp, counts={"received_bytes": len(encoded.data)}
                    )
                try:
                    if self.codec is not CodecId.H264:
                        encoded.data = depacketize_video(self.codec.value, encoded.data)
                    packet = Packet(encoded.data, codec=self.codec)
                    self._recovery.observe(packet)
                    key = self._recovery.recover(packet)
                    encoded._elink_key = key.data if key else None
                except ValueError as exc:
                    self._recover(exc)
                    item = None
                if item is not None and self._qsize() >= self.maxsize:
                    if self.metrics:
                        self.metrics.record(counts={"decode_overflow": 1})
                    if key:
                        self._recover()
                    else:
                        self._overflow()
                if item is not None and self.waiting_keyframe:
                    if key is None:
                        item = None
                    else:
                        encoded.data = key.data
                        self.waiting_keyframe = False
                        encoded._elink_reset = True
                encoded._elink_generation = self.generation
                if item is None and self.metrics:
                    self.metrics.record(counts={"decode_discarded": 1})
            if item is not None or self.stopped:
                self._put(item)
                self.not_empty.notify()
                return
        self.request_keyframe()


def tune_receiver(receiver, adapter, failure, stats, metrics=None, fps=30):
    """Pinned aiortc 1.14 decoder worker hook, with per-receiver state."""
    from aiortc import rtcrtpreceiver

    from backend.media.packet import Packet
    from backend.media.video.codec.base import SwitchableDecoder

    adapter.native_output = True
    adapter = SwitchableDecoder(adapter)
    loop = asyncio.get_running_loop()
    if not getattr(rtcrtpreceiver.decoder_worker, "_elink", False):
        original = rtcrtpreceiver.decoder_worker

        def worker(loop, input_q, output_q):
            if not isinstance(input_q, DecodeQueue):
                return original(loop, input_q, output_q)

            def publish(frame):
                if isinstance(output_q, LatestQueue):

                    def deliver():
                        if frame is None or (
                            not input_q.stopped and generation == input_q.generation
                        ):
                            output_q.put_latest(frame)

                    generation = task[1]._elink_generation if frame is not None else None
                    loop.call_soon_threadsafe(deliver)
                else:
                    asyncio.run_coroutine_threadsafe(output_q.put(frame), loop)

            while True:
                task = input_q.get()
                if task is None:
                    publish(None)
                    return
                for frame in input_q.decode(task[1]):
                    publish(frame)

        worker._elink = True
        rtcrtpreceiver.decoder_worker = worker

    opened = False
    closed = False
    last_request = float("-inf")

    def decode(encoded):
        nonlocal opened
        try:
            with input_q.mutex:
                if closed or encoded._elink_generation != input_q.generation:
                    return []
            if not opened:
                adapter.open()
                opened = True
            packet = Packet(data=encoded.data, pts=encoded.timestamp, codec=adapter.stream.codec)
            if getattr(encoded, "_elink_reset", False):
                adapter.reset(packet)
            started = time.monotonic()
            if metrics:
                metrics.record("decoding", encoded.timestamp)
            frames = adapter.decode(packet)
            if metrics:
                metrics.record(
                    decode_queue_ms=(started - encoded._elink_received) * 1000,
                    decode_ms=(time.monotonic() - started) * 1000,
                )
            output = [f.to_av() for f in frames]
            stats.packets_read += 1
            stats.bytes_read += len(encoded.data)
            with input_q.mutex:
                if closed or encoded._elink_generation != input_q.generation:
                    if metrics:
                        metrics.record(counts={"decoded_stale": len(frames)})
                    return []
                stats.frames_decoded += len(frames)
                if metrics:
                    for frame in frames:
                        metrics.record("decoded", frame.pts)
                if frames:
                    input_q.last_output = time.monotonic()
                    input_q.pending_since = None
                    if input_q.recovering_since is not None:
                        if metrics:
                            metrics.recovered(input_q.recovering_since, frames[0].pts)
                        input_q.recovering_since = input_q.last_error = input_q.stage = None
                        logger.info("WebRTC 视频已在关键帧后恢复解码")
            return output
        except Exception as exc:
            from backend.errors.codec import DecodeError

            if (
                isinstance(exc, av.error.InvalidDataError)
                or isinstance(exc, DecodeError)
                and isinstance(exc.__cause__, av.error.InvalidDataError)
            ):
                logger.warning("WebRTC 视频码流无效，等待关键帧恢复: %s", exc)
                input_q.recover(exc, generation=encoded._elink_generation)
                return []
            if not closed and encoded._elink_generation == input_q.generation:
                failure(exc)
            return []

    pending = None

    def pli_interval():
        since = input_q.recovering_since
        return 0.125 if fps >= 60 and since is not None and time.monotonic() - since < 1 else 0.5

    def request():
        async def pli():
            nonlocal last_request
            if closed or input_q.stopped or time.monotonic() - last_request < pli_interval():
                return
            last_request = time.monotonic()
            try:
                sources = (
                    [jitter.ssrc]
                    if jitter.ssrc is not None
                    else list(receiver._RTCRtpReceiver__active_ssrc)
                )
                for ssrc in sources:
                    await receiver._send_rtcp_pli(ssrc)
                    if metrics:
                        metrics.record(counts={"pli": 1})
            except Exception as exc:
                if not closed:
                    failure(exc)

        def schedule():
            nonlocal pending
            if (
                not closed
                and (pending is None or pending.done())
                and time.monotonic() - last_request >= pli_interval()
            ):
                pending = loop.create_task(pli())

        if not closed:
            loop.call_soon_threadsafe(schedule)

    input_q = DecodeQueue(decode, request, adapter.stream.codec, metrics, fps)
    receiver._RTCRtpReceiver__decoder_queue = input_q
    jitter = receiver._RTCRtpReceiver__jitter_buffer = VideoJitterBuffer(input_q, metrics, fps)
    original_handler = getattr(receiver, "_handle_rtp_packet", None)
    if original_handler and metrics:

        async def handle(packet, arrival_time_ms):
            if closed:
                return
            if packet.ssrc in receiver._RTCRtpReceiver__rtx_ssrc:
                metrics.record(counts={"rtx": 1})
            await original_handler(packet, arrival_time_ms)

        receiver._handle_rtp_packet = handle

    def poll():
        nonlocal timer
        if closed or input_q.stopped:
            return
        now = time.monotonic()
        jitter.check_progress(now)
        with input_q.mutex:
            if (
                input_q.recovering_since is None
                and input_q.last_output is not None
                and input_q.pending_since is not None
                and now - input_q.pending_since >= max(0.5, jitter.grace)
                and now - input_q.last_input < jitter.grace
                and input_q.last_input - input_q.pending_since >= jitter.grace
            ):
                input_q._recover(stage="decoded")
            since, cause, stage = input_q.recovering_since, input_q.last_error, input_q.stage
        if since is not None:
            if now - since >= 5:
                from backend.errors.codec import DecodeError

                error = DecodeError(f"WebRTC 视频关键帧恢复超时 (阶段={stage})")
                error.__cause__ = cause
                if metrics:
                    metrics.record(counts={"recovery_timeout": 1})
                failure(error)
                return
            request()
        timer = loop.call_later(0.1, poll)

    timer = loop.call_later(0.1, poll)

    def cleanup():
        nonlocal closed
        closed = True
        timer.cancel()
        if pending:
            pending.cancel()
        if original_handler and metrics:
            receiver._handle_rtp_packet = original_handler

    cleanup.status = input_q.status
    cleanup.decoder = adapter
    cleanup.request_keyframe = request
    return cleanup


class LoopbackTrack(MediaStreamTrack):
    kind = "audio"

    def __init__(self, notify):
        super().__init__()
        self.loop = asyncio.get_running_loop()
        self.queue = LatestQueue(maxsize=3)
        self.closed = threading.Event()
        self._worker = threading.Thread(
            target=self._read, args=(notify,), name="rtc-loopback", daemon=True
        )
        self._worker.start()

    def _read(self, notify):
        from fractions import Fraction

        from backend.media.audio.capture.windows.wasapi_capture import WasapiCapture

        capture = WasapiCapture()
        try:
            capture.open()
            while not self.closed.is_set():
                frame = capture.read()
                image = av.AudioFrame(format="s16", layout="stereo", samples=frame.samples)
                image.planes[0].update(frame.data)
                image.sample_rate = frame.sample_rate
                image.pts, image.time_base = frame.pts, Fraction(1, frame.sample_rate)
                asyncio.run_coroutine_threadsafe(self.queue.put(image), self.loop).result(timeout=2)
        except Exception as exc:
            if not self.closed.is_set():
                notify(exc)
        finally:
            capture.close()

    async def recv(self):
        frame = await self.queue.get()
        if frame is None:
            raise MediaStreamError
        return frame

    async def close(self):
        self.closed.set()
        await self.queue.put(None)
        self.stop()
        await asyncio.to_thread(self._worker.join, 3)
