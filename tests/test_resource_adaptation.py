"""Deterministic host load, feedback and recovery windows."""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.qos.congestion_control import VideoAdaptation
from backend.qos.stats import HostResources, QualitySample
import ctypes
from threading import Event
from typing import TypedDict, Unpack
from backend.qos.pacing import CaptureActivity, FrameClock


class ResourceTests(unittest.TestCase):
    def test_readback_ramps_slowly_and_does_not_limit_texture_input(self):
        from threading import Event

        from backend.qos.pacing import CaptureActivity

        activity = CaptureActivity()
        source = SimpleNamespace(
            arrived=Event(), gpu=False, failed=Event(), timings={"wgc_readback_ms": 10}
        )
        self.assertEqual(activity._readback_budget(0, source), 30)
        for n in range(1, 91):
            rate = activity._readback_budget(n / 30, source)
        self.assertEqual(rate, 20)
        source.timings["wgc_readback_ms"] = 1
        for n in range(1, 61):
            rate = activity._readback_budget(3 + n / 20, source)
        self.assertEqual(rate, 25)
        source.gpu = True
        self.assertIsNone(activity._readback_budget(7, source))
        source.failed.set()
        self.assertEqual(activity._readback_budget(8, source), 30)
        self.assertIsNone(activity._readback_budget(9, None))

    def test_static_rate_requires_notifications_and_input_wakes_capture(self):
        from backend.qos.pacing import CaptureActivity

        activity = CaptureActivity()
        now = activity.last_change + 3
        self.assertEqual(activity.demand(120, now, changes=False, notified=True), 4)
        self.assertEqual(activity.demand(120, now, changes=False, notified=False), 24)
        activity.wake()
        self.assertTrue(activity.event.is_set())
        self.assertEqual(activity.demand(30, activity.last_input, changes=True, notified=True), 30)

    def test_windows_cpu_delta_and_missing_memory(self):
        times = iter([(100, 200, 100), (110, 230, 120)])

        def read_times(*args):
            for field, value in zip(args, next(times)):
                field._obj.value = value
            return True

        kernel = SimpleNamespace(GetSystemTimes=read_times, GlobalMemoryStatusEx=lambda _: False)
        with (
            patch("backend.qos.stats.sys.platform", "win32"),
            patch("backend.qos.stats.ctypes.windll", SimpleNamespace(kernel32=kernel), create=True),
        ):
            monitor = HostResources()
            self.assertEqual(monitor.sample(), {})
            self.assertEqual(monitor.sample(), {"cpu_busy": 80.0})

    def test_unsupported_system_keeps_media_samples_available(self):
        with patch("backend.qos.stats.sys.platform", "linux"):
            self.assertEqual(HostResources().sample(), {})


class AdaptationTests(unittest.TestCase):
    def test_intentional_static_throttle_does_not_ratchet_down_budget(self):
        for _ in range(10):
            self.tick(actual_fps=4, activity_fps=4, available_mb=1400)
        self.assertEqual((self.fps, self.rate), (60, 10000))

    def setUp(self):
        self.control = VideoAdaptation(60, 10000)
        self.fps, self.rate, self.now = 60, 10000, 0

    def tick(self, **changes):
        self.now += 1
        values = dict(timestamp=self.now, actual_fps=self.fps, feedback_age=0, rtt_ms=20)
        values.update(changes)
        decision = self.control.decide(QualitySample(**values), self.fps, self.rate)
        if decision:
            self.fps, self.rate, reason = decision
            return reason

    def test_isolated_spikes_and_low_memory_alone_do_not_cut_quality(self):
        for _ in range(8):
            self.assertIsNone(self.tick(available_mb=450))
        self.assertIsNone(self.tick(loss_rate=0.2, cpu_busy=99, capture_ms=40))
        self.assertIsNone(self.tick())
        self.assertIsNone(self.tick(loss_rate=0.2, cpu_busy=99, capture_ms=40))

    def test_memory_and_slow_encode_then_staged_recovery(self):
        for _ in range(2):
            reason = self.tick(available_mb=900, encode_ms=24)
        self.assertEqual((reason, self.fps, self.rate), ("resource", 45, 8000))
        for _ in range(5):
            self.assertIsNone(self.tick())
        self.assertIsNone(self.tick(cpu_busy=97))
        for expected in [(60, 8000), (60, 10000)]:
            for _ in range(5):
                self.assertIsNone(self.tick())
            self.assertEqual(self.tick(), "recover")
            self.assertEqual((self.fps, self.rate), expected)
        for _ in range(8):
            self.assertIsNone(self.tick())

    def test_cpu_contention_and_missing_os_metrics(self):
        self.assertIsNone(self.tick(cpu_busy=95, capture_ms=35))
        self.assertEqual(self.tick(cpu_busy=96, capture_ms=32), "resource")
        for _ in range(2):
            self.assertIsNone(self.tick(actual_fps=15, encode_ms=45))
        self.assertEqual(self.tick(actual_fps=15, encode_ms=45), "resource")

    def test_zero_loss_backlog_reduces_rate_before_fps_and_respects_bounds(self):
        self.assertIsNone(self.tick(send_wait_ms=80))
        self.assertEqual(self.tick(send_wait_ms=120), "network")
        self.assertEqual((self.fps, self.rate), (60, 6500))
        for _ in range(70):
            self.tick(send_wait_ms=900)
        self.assertEqual((self.fps, self.rate), (5, 300))

    def test_rtt_growth_and_feedback_expiry(self):
        self.tick()
        self.assertIsNone(self.tick(rtt_ms=220))
        self.assertIsNone(self.tick(rtt_ms=220, feedback_age=1))
        self.assertEqual(self.tick(rtt_ms=310), "network")
        for age in (1, 2, 3, 4):
            self.assertIsNone(self.tick(feedback_age=age))
        self.assertEqual(self.tick(feedback_age=5), "network")
        for _ in range(10):
            self.assertIsNone(self.tick(feedback_age=None))

    def test_one_loss_report_is_not_reused(self):
        self.assertIsNone(self.tick(loss_rate=0.5))
        for age in (1, 2, 3):
            self.assertIsNone(self.tick(loss_rate=0.5, feedback_age=age))
        self.assertIsNone(self.tick())
        self.assertIsNone(self.tick(loss_rate=0.1))
        self.assertEqual(self.tick(loss_rate=0.05), "network")

    def test_floor_recovers_despite_sampling_boundaries_then_backs_off(self):
        self.fps, self.rate = 5, 300
        for _ in range(7):
            self.assertIsNone(self.tick(available_mb=1400, jitter_ms=180))
        self.assertEqual(self.control.hold_reason, "busy")
        for actual in (5, 4, 5, 4, 5, 4):
            result = self.tick(actual_fps=actual, available_mb=5800, jitter_ms=170)
        self.assertEqual((result, self.fps, self.rate), ("recover", 7, 300))
        for _ in range(3):
            result = self.tick(send_wait_ms=650)
        self.assertEqual((result, self.fps, self.rate), ("network", 5, 300))
        for _ in range(12):
            self.assertIsNone(self.tick(feedback_age=5))
        self.assertEqual(self.control.hold_reason, "feedback")

    def test_failed_fps_probe_does_not_erode_bitrate(self):
        self.control = VideoAdaptation(120, 10000)
        self.fps, self.rate = 68, 6400
        for _ in range(6):
            reason = self.tick()
        self.assertEqual((reason, self.fps, self.rate), ("recover", 91, 6400))
        for _ in range(3):
            reason = self.tick(actual_fps=58, encode_ms=13)
        self.assertEqual((reason, self.fps, self.rate), ("rollback", 68, 6400))
        for _ in range(6):
            reason = self.tick()
        self.assertEqual((reason, self.fps, self.rate), ("recover", 68, 8000))
        for _ in range(3):
            reason = self.tick(available_mb=1000, actual_fps=40)
        self.assertEqual((reason, self.fps, self.rate), ("resource", 51, 6400))

    def test_network_hold_precedes_load_and_missing_fps_blocks_recovery(self) -> None:
        self.assertIsNone(self.tick(loss_rate=0.1, cpu_busy=98, capture_ms=30))
        self.assertEqual(self.control.hold_reason, "network")
        self.assertEqual(self.tick(feedback_age=4, cpu_busy=98, capture_ms=30), "network")
        self.assertEqual(self.control.hold_reason, "feedback")
        for _ in range(8):
            self.assertIsNone(self.tick(actual_fps=None))
        self.assertEqual(self.control.hold_reason, "no-fps")
        for _ in range(5):
            self.assertIsNone(self.tick())
        self.assertEqual(self.tick(), "recover")


class _SampleChanges(TypedDict, total=False):
    actual_fps: float | None
    activity_fps: float
    cpu_busy: float
    available_mb: int
    capture_ms: float
    encode_ms: float
    feedback_age: float | None
    jitter_ms: float
    loss_rate: float
    rtt_ms: float
    send_wait_ms: float

if __name__ == "__main__":
    unittest.main()
