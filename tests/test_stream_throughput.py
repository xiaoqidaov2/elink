"""Deterministic frame pacing and end-to-end video counter checks."""

import os
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from backend.media.frame import Frame
from backend.qos.pacing import FrameClock, RtpPacer
from backend.qos.stats import VideoMetrics
from backend.transport.webrtc.media_track import LatestQueue
from frontend.desktop.service import SessionService
from frontend.desktop.ui.preview import PreviewWidget

APP = QApplication.instance() or QApplication([])


class Clock:
    now = 100.0

    def wait(self, deadline):
        self.now = max(self.now, deadline)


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


if __name__ == "__main__":
    unittest.main()
