"""Deterministic frame pacing and end-to-end video counter checks."""

import os
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from backend.media.frame import Frame
from backend.qos.pacing import FrameClock, RtpPacer
from backend.qos.stats import VideoMetrics
from backend.transport.webrtc.media_track import LatestQueue
from frontend.desktop.service import SessionService
from frontend.desktop.ui.preview import PreviewWidget
import asyncio
from typing import TYPE_CHECKING, TypeGuard
import av
from aiortc.mediastreams import MediaStreamError
from aiortc.rtcrtpreceiver import RemoteStreamTrack
from backend.config.schema import AppConfig, VideoEncodeConfig
from backend.control_channel.protocol import ControlCommand
from backend.errors.network import NetworkError
from backend.media.stream import StreamInfo
from backend.media.sync.av_sync import AVSynchronizer
from backend.media.sync.clock import ClockSynchronizer, StreamClock
from backend.media.timebase import Timebase
from backend.metrics.stats import LatencyTracker, RateMeter
from backend.pipeline.video_pipeline import VideoPipelineStats
from backend.transport.webrtc.media_track import LatestQueue, install_track_queue
from backend.transport.webrtc.peer_connection import RtcSession
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings

APP = QApplication.instance() or QApplication([])


class Clock:
    now = 100.0

    def wait(self, deadline):
        self.now = max(self.now, deadline)

    def perf_counter(self) -> float:
        return self.now


class ThroughputTests(unittest.IsolatedAsyncioTestCase):
    def test_frame_clock_keeps_phase_and_skips_overdue_slots(self):
        for rate in (30, 60, 90, 120):
            clock = Clock()
            timer = FrameClock(rate)
            with (
                self.subTest(rate=rate),
                patch("backend.qos.pacing.wait_until", clock.wait),
                patch("backend.qos.pacing.time.perf_counter", lambda: clock.now),
            ):
                for _ in range(rate):
                    self.assertEqual(timer.wait()[0], 0)
                self.assertAlmostEqual(timer.deadline, 101)
                clock.now = 101 + 3.5 / rate
                skipped, late = timer.wait()
                self.assertEqual(skipped, 3)
                self.assertAlmostEqual(late, 3500 / rate)
                self.assertAlmostEqual(timer.deadline, 101 + 4 / rate)

    async def test_order_budget_marker_and_rtx_across_rate_changes(self):
        metrics, clock = VideoMetrics(), Clock()
        pacer = RtpPacer(10000000, 60, metrics)
        sent = []

        async def send(data):
            sent.append(struct.unpack_from("!H", data, 2)[0])

        with (
            patch("backend.qos.pacing.time.perf_counter", lambda: clock.now),
            patch("backend.qos.pacing.asyncio.to_thread", side_effect=lambda fn, due: fn(due)),
            patch("backend.qos.pacing.wait_until", clock.wait),
        ):
            for index, rate in enumerate((10, 15, 20, 25, 30, 35, 40, 50)):
                pacer.update(rate * 1000000, 60)
                clock.now += 0.1
                start = clock.now
                for sequence in range(100):
                    packet = struct.pack(
                        "!BBHII",
                        128,
                        224 if sequence == 99 else 96,
                        sequence,
                        (0xFFFFFFF0 + index * 1500) & 0xFFFFFFFF,
                        1,
                    ) + bytes(1188)
                    await pacer.send(packet, send)
                    self.assertLessEqual(
                        max(pacer.due, pacer.peak_due) - clock.now, pacer.quantum + 1e-8
                    )
                self.assertEqual(sent[-100:], list(range(100)))
                self.assertAlmostEqual(clock.now, max(pacer.due, pacer.peak_due))
                self.assertGreaterEqual(
                    clock.now - start + pacer.credit + 1e-8, 960000 / pacer.rate
                )
                await pacer.send(packet, send, retransmit=True)
                window = metrics.snapshot(1)
                self.assertEqual(window["last_pts"]["sent"], index * 1500)
                self.assertEqual(window["counts"]["sent"], 1)
                self.assertEqual(window["counts"]["rtp_packets"], 100)
                self.assertEqual(window["counts"]["rtx_bytes"], 1200)
                self.assertLess(window["counts"]["pacer_sleeps"], 80)
                self.assertEqual(window["timings"]["packets_per_frame"]["max"], 100)

    async def test_latest_queue_records_replacement_and_keeps_shutdown(self):
        queue = LatestQueue(maxsize=1)
        queue.metrics = VideoMetrics()
        queue.put_latest(1)
        await queue.put(2)
        self.assertEqual(await queue.get(), 2)
        queue.put_latest(None)
        self.assertIsNone(await queue.get())
        self.assertEqual(queue.metrics.snapshot(1)["counts"]["decoded_replaced"], 1)

    async def test_video_payload_excludes_audio_and_transport_overhead(self):
        from backend.transport.webrtc.peer_connection import RtcSession

        rtc = RtcSession.__new__(RtcSession)
        rtc.service = SessionService()
        rtc.service._mode = "host"
        rtc.service._pipeline = SimpleNamespace(
            stats=SimpleNamespace(frames_encoded=45, extra={}),
            capture=SimpleNamespace(backend="synthetic"),
        )
        rtc.metrics = rtc.service._video_metrics
        rtc.metrics.record("encoded", 1800, counts={"encoded_bytes": 1200000})
        rtc.settings = SimpleNamespace(encoder="libx264")
        rtc.adapter = None
        rtc.encoder = SimpleNamespace(name="libx264", target_bitrate=8000000, applied_bps=8000000)
        rtc.config = SimpleNamespace(encode=SimpleNamespace(codec="h264"))
        rtc._last_stats, rtc._last_frames, rtc._last_bytes, rtc._last_payload = 1, 0, 100, 50
        rtc._effective_fps = 45
        rtc._sample_video = Mock()
        rtc.service.stats.extra.update(
            requested_fps=60,
            requested_kbps=10000,
            effective_kbps=8000,
            adaptation_reason="resource",
        )
        rtc.control = Mock(state="open")
        rtc.pc = SimpleNamespace(
            getStats=AsyncMock(
                return_value={
                    "transport": SimpleNamespace(type="transport", bytesSent=1100100),
                    "video": SimpleNamespace(type="outbound-rtp", kind="video", bytesSent=1000050),
                    "audio": SimpleNamespace(type="outbound-rtp", kind="audio", bytesSent=50000),
                }
            )
        )
        with patch("backend.transport.webrtc.peer_connection.time.monotonic", return_value=2):
            await rtc.sample_stats()
        window = rtc.service.stats.extra["video_window"]
        self.assertEqual((window["payload_kbps"], window["transport_kbps"]), (8000, 8800))
        self.assertTrue(window["adapted"])
        self.assertEqual(window["last_action"], "resource")
        self.assertEqual(
            rtc.control.send_command.call_args.args[0].args["video"]["effective_fps"], 45
        )

    def test_window_resets_counts_but_keeps_interval_across_boundary(self):
        metrics = VideoMetrics()
        with patch("backend.qos.stats.time.perf_counter", side_effect=[0, 0.01, 0.09]):
            metrics.record("decoded", 0)
            metrics.record("decoded", 900)
            self.assertEqual(metrics.snapshot(0.02)["fps"]["decoded"], 100)
            metrics.record("decoded", 8100)
        result = metrics.snapshot(0.1)
        self.assertEqual(result["last_pts"], {"decoded": 8100})
        self.assertEqual(result["counts"]["decoded"], 1)
        self.assertEqual(result["timings"]["decoded_gap_ms"]["max"], 80)
        self.assertFalse(metrics.snapshot(1)["counts"])

    def test_ui_coalesces_pending_frames_and_repaint_is_not_delivery(self):
        service = SessionService()
        preview = PreviewWidget()
        self.addCleanup(preview.close)
        preview.set_display_mode("cpu")
        preview.show()
        preview.presented.connect(service.frame_presented)
        service.frame_ready.connect(preview.set_frame)
        submit = service._frame_sink()
        for pts in (10, 20):
            submit(Frame(bytes(64), width=4, height=4, pts=pts))
        APP.processEvents()
        preview.repaint()
        preview.repaint()
        window = service._video_metrics.snapshot(1)
        self.assertEqual(window["counts"], {"ui_replaced": 1, "submitted": 1, "drawn": 1})
        self.assertEqual(window["last_pts"], {"submitted": 20, "drawn": 20})
        self.assertIn("paint_ms", window["timings"])

    async def test_failed_report_does_not_carry_sent_packets_into_next_frame(self) -> None:
        metrics = VideoMetrics()
        pacer = RtpPacer(10_000_000, 60, metrics)
        send = AsyncMock()
        with (
            patch.object(metrics, "record", side_effect=RuntimeError("report failed")),
            raises(RuntimeError, match="report failed"),
        ):
            await pacer.send(struct.pack("!BBHII", 128, 224, 1, 90_000, 1), send)
        await pacer.send(struct.pack("!BBHII", 128, 224, 2, 91_500, 1), send)
        window = metrics.snapshot(1)
        self.assertEqual(window["counts"]["rtp_packets"], 1)
        self.assertEqual(window["counts"]["rtp_bytes"], 12)
        self.assertEqual(window["last_pts"]["sent"], 1500)

    async def test_bounded_remote_queues_keep_latest_video_and_audio_order(self) -> None:
        metrics = VideoMetrics()
        video = RemoteStreamTrack("video")
        audio = RemoteStreamTrack("audio")
        self.addCleanup(video.stop)
        self.addCleanup(audio.stop)
        pictures = install_track_queue(video, metrics)
        sound = install_track_queue(audio, metrics)
        newest = av.VideoFrame(16, 16, "yuv420p")
        pictures.put_latest(av.VideoFrame(16, 16, "yuv420p"))
        pictures.put_latest(newest)
        with raises(RuntimeError, match="已开始接收"):
            install_track_queue(video, metrics)
        self.assertIs(await asyncio.wait_for(video.recv(), 1), newest)
        with raises(RuntimeError, match="已开始接收"):
            install_track_queue(video, metrics)
        samples = [av.AudioFrame(format="fltp", layout="stereo", samples=16) for _ in range(4)]
        for sample in samples:
            sound.put_latest(sample)
        for sample in samples[1:]:
            self.assertIs(await asyncio.wait_for(audio.recv(), 1), sample)
        self.assertEqual(metrics.snapshot(1)["counts"]["decoded_replaced"], 1)
        pictures.put_latest(None)
        with raises(MediaStreamError):
            await asyncio.wait_for(video.recv(), 1)
        self.assertEqual(video.readyState, "ended")

    async def test_optional_audio_end_keeps_video_alive_and_video_end_is_reported(self) -> None:
        service = _Service()
        rtc = _Session(service)
        self.addAsyncCleanup(rtc.close)
        with patch("backend.platform.detect", return_value=SimpleNamespace(is_windows=False)):
            await rtc.receive(
                Mock(
                    _queue=asyncio.Queue(),
                    kind="audio",
                    recv=AsyncMock(side_effect=MediaStreamError),
                ),
            )
        self.assertIsNone(rtc.failure)
        self.assertFalse(service.stop_event.is_set())
        await rtc.receive(
            Mock(
                _queue=asyncio.Queue(),
                kind="video",
                recv=AsyncMock(side_effect=MediaStreamError),
            ),
        )
        self.assertIsInstance(rtc.failure, NetworkError)
        self.assertTrue(service.stop_event.is_set())

    async def test_audio_device_loss_releases_output_and_video_still_renders(self) -> None:
        service = _Service()
        renderer = Mock()
        rtc = _Session(service, renderer)
        self.addAsyncCleanup(rtc.close)
        audio = av.AudioFrame(format="fltp", layout="stereo", samples=960)
        audio.sample_rate = 48000
        output = Mock()
        output.write_samples.side_effect = OSError("device lost")
        track = Mock(
            _queue=asyncio.Queue(),
            kind="audio",
            recv=AsyncMock(side_effect=[audio, MediaStreamError]),
        )
        with (
            patch("backend.platform.detect", return_value=SimpleNamespace(is_windows=True)),
            patch(
                "backend.media.audio.playback.windows.wasapi_playback.WasapiPlayback",
                return_value=output,
            ),
        ):
            await rtc.receive(track)
        output.write_samples.assert_called_once()
        output.close.assert_called_once_with()
        track.stop.assert_called_once_with()
        self.assertIsNone(service.audio_output)
        self.assertFalse(service.stop_event.is_set())
        self.assertIsNone(rtc.failure)
        video = av.VideoFrame(16, 16, "yuv420p")
        video.pts = 0

        def render(_frame: Frame) -> None:
            service.stop_event.set()

        renderer.render.side_effect = render
        await rtc.receive(
            Mock(_queue=asyncio.Queue(), kind="video", recv=AsyncMock(return_value=video)),
        )
        renderer.render.assert_called_once()
        self.assertIsNone(rtc.failure)

    async def test_cancelled_audio_releases_device_without_reporting_a_failure(self) -> None:
        service = _Service()
        rtc = _Session(service)
        self.addAsyncCleanup(rtc.close)
        output = Mock()
        track = Mock(
            _queue=asyncio.Queue(),
            kind="audio",
            recv=AsyncMock(side_effect=asyncio.CancelledError),
        )
        with (
            patch("backend.platform.detect", return_value=SimpleNamespace(is_windows=True)),
            patch(
                "backend.media.audio.playback.windows.wasapi_playback.WasapiPlayback",
                return_value=output,
            ),
            raises(asyncio.CancelledError),
        ):
            await rtc.receive(track)
        output.close.assert_called_once_with()
        self.assertIsNone(service.audio_output)
        self.assertFalse(service.stop_event.is_set())
        self.assertIsNone(rtc.failure)

    async def test_partial_startup_releases_acquired_tracks_and_does_not_report_ready(self) -> None:
        service = _Service()
        rtc = _Session(service)
        rtc.peer.close.side_effect = OSError("peer close")
        control = Mock()
        rtc.control = control
        track = Mock(close=AsyncMock())
        rtc.tracks = [track]
        failure = OSError("media start")
        with (
            patch.object(rtc, "prepare", side_effect=failure),
            raises(OSError, match="media start") as caught,
        ):
            await asyncio.wait_for(rtc.run(), timeout=2)
        self.assertIs(caught.value, failure)
        self.assertFalse(service.rtc_ready.is_set())
        await rtc.close()
        track.stop.assert_called_once_with()
        track.close.assert_awaited_once_with()
        rtc.peer.close.assert_awaited_once_with()
        control.close.assert_called_once_with()

    def test_window_expiry_uses_one_clock_read_for_each_snapshot(self) -> None:
        latency = LatencyTracker(1)
        rate = RateMeter(1)
        with patch("backend.metrics.stats.time") as timer:
            timer.monotonic.return_value = 10.0
            latency.observe(18)
            rate.tick(2)
            timer.monotonic.side_effect = [11.0, 11.001]
            self.assertEqual(latency.snapshot(), {"latency_ms": 18.0, "last_ms": 18.0})
            self.assertEqual(latency.snapshot(), {"latency_ms": 0.0, "last_ms": 0.0})
            timer.monotonic.side_effect = [11.0, 11.001]
            self.assertEqual(rate.snapshot(), {"rate": 2.0, "samples": 1})
            self.assertEqual(rate.snapshot(), {"rate": 0.0, "samples": 0})
            latency.window.add(25, timestamp=10)
            timer.monotonic.side_effect = [12.0]
            self.assertIsNone(latency.window.latest())

    def test_media_clock_and_wait_duration_have_independent_origins(self) -> None:
        clock = StreamClock(rate=0.5, smoothing=0.25)
        clock.update(1, local_time=100)
        clock.update(3, local_time=102)
        sync = AVSynchronizer(clock, max_wait_ms=10)
        pixels = bytes(4)
        late = Frame(pixels, width=1, height=1, pts=270_000)
        due = late.with_data(pixels, pts=3250, timebase=Timebase.milliseconds())
        early = late.with_data(pixels, pts=360_000)
        with (
            patch("backend.media.sync.clock.time") as local,
            patch("backend.media.sync.av_sync.time") as timer,
        ):
            local.monotonic.return_value = 104
            timer.perf_counter.side_effect = [8, 8, 8.012]
            self.assertEqual(clock.now(), 3.25)
            self.assertFalse(sync.wait_until(late))
            self.assertTrue(sync.wait_until(due))
            self.assertTrue(sync.wait_until(early))
        timer.sleep.assert_called_once_with(0.01)
        self.assertEqual((sync.stats.presented, sync.stats.dropped_late), (2, 1))
        self.assertAlmostEqual(sync.stats.waited_ms_total, 12)
        clock.reset()
        self.assertFalse(clock.started)
        self.assertEqual(clock.now(), 0)

    def test_equal_rtt_keeps_earliest_offset_until_eviction(self) -> None:
        sync = ClockSynchronizer(max_samples=2)
        sync.observe(110, 100, 0.02)
        sync.observe(108, 101, 0.02)
        self.assertAlmostEqual(sync.to_local(120), 109.99)
        sync.observe(130, 102, 0.03)
        self.assertAlmostEqual(sync.to_local(120), 112.99)

    def test_invalid_intervals_do_not_consume_the_pending_sample(self) -> None:
        metrics = VideoMetrics()
        metrics.record("decoded", 720)
        for interval in (0.0, -1.0, float("inf"), float("nan")):
            with (
                self.subTest(interval=interval),
                raises(ValueError, match="统计间隔必须为有限正数"),
            ):
                metrics.snapshot(interval)
        self.assertEqual(metrics.snapshot(1)["last_pts"], {"decoded": 720})


def _run_wait(wait: Callable[[float], None], deadline: float) -> None:
    wait(deadline)

def _is_record(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, dict)

class _Service(SessionService):
    def __init__(self, *, host: bool = False) -> None:
        super().__init__()
        if host:
            self._begin("host")

    def submit_pending(self, *frames: Frame) -> None:
        submit = self._frame_sink()
        for frame in frames:
            submit(frame)

    @property
    def audio_output(self) -> object | None:
        return self._audio_output

class _Session(RtcSession):
    def __init__(self, service: _Service, renderer: Mock | None = None) -> None:
        # Exercise the real session initialization without creating network transports.
        self.peer = Mock(sctp=None, close=AsyncMock())
        self.peer.getTransceivers.return_value = []
        settings = HostSettings() if service.mode == "host" else ViewerSettings(volume=80)
        with patch(
            "backend.transport.webrtc.peer_connection.RTCPeerConnection",
            return_value=self.peer,
        ):
            super().__init__(service, AppConfig(), settings, renderer)

    async def receive(self, track: RemoteStreamTrack) -> None:
        self._track(track)
        (consumer,) = self.tasks
        await asyncio.wait_for(consumer, timeout=2)

    def prepare_stats(self) -> None:
        self.config.encode = VideoEncodeConfig(codec="h264", bitrate_kbps=8_000)
        pipeline = self._bind_pipeline(VideoPipelineStats(frames_encoded=45), StreamInfo())
        pipeline.capture = SimpleNamespace(backend="synthetic")
        self.metrics.record("encoded", 1800, counts={"encoded_bytes": 1_200_000})
        self.encoder = Mock(target_bitrate=8_000_000, applied_bps=8_000_000)
        self.encoder.name = "libx264"
        self._last_stats, self._last_frames, self._last_bytes, self._last_payload = 1, 0, 100, 50
        self._effective_fps = 45
        self.service.stats.extra.update(
            requested_fps=60,
            requested_kbps=10_000,
            effective_kbps=8_000,
            adaptation_reason="resource",
        )

if __name__ == "__main__":
    unittest.main()
