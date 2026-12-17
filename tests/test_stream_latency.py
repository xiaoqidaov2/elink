"""Bounded real-time delivery, frame timing and ordered input regressions."""

import asyncio
import io
import os
import queue
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication

from backend.config.schema import CaptureConfig, VideoEncodeConfig
from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
from backend.control_channel.tcp import _ControlQueue
from backend.media.frame import Frame
from backend.media.packet import Packet
from backend.media.stream import StreamInfo
from backend.media.video.codec.base import FfmpegDecoderBase
from backend.media.video.codec.encoding.h264.libx264 import Libx264Encoder
from backend.media.video.codec.probe import _sample_packets
from backend.pipeline.receive_pipeline import ReceivePipeline
from backend.pipeline.video_pipeline import VideoPipeline
from frontend.desktop.service import SessionService, _QtRenderer

APP = QCoreApplication.instance() or QCoreApplication([])


@unittest.skipUnless(sys.platform == "win32", "Windows desktop capture")
class WindowsCaptureFallbackTests(unittest.TestCase):
    def test_saved_capture_can_fall_back_only_at_start_on_same_screen(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        desktop = DesktopCapture(CaptureConfig(backend="wgc"))
        desktop.preferred_start = True

        def open_backend(name):
            if name == "wgc":
                raise OSError("not supported")
            desktop.backend = name

        with (
            patch(
                "backend.media.video.capture.windows.dxgi_capture.target_display",
                return_value=Mock(),
            ),
            patch.object(desktop, "_open_backend", side_effect=open_backend),
        ):
            desktop.open()
            self.assertFalse(desktop.preferred_start)
            self.assertEqual((desktop.config.backend, desktop.backend), ("auto", "d3d11"))

    def test_manual_first_frame_failure_restores_same_auto_source(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        desktop = DesktopCapture(CaptureConfig(fps=30, region=(0, 0, 320, 240)))
        target = desktop._target = SimpleNamespace(name="A", primary=True)
        desktop.backend = "dxgi"
        desktop._start = 123
        old = desktop._source = Mock(spec=["close"])
        sources = []

        def open_backend(name):
            desktop.backend = name
            desktop._source = Mock(spec=["close"])
            sources.append(desktop._source)

        with (
            patch(
                "backend.media.video.capture.windows.dxgi_capture.target_display",
                return_value=target,
            ),
            patch.object(desktop, "_open_backend", side_effect=open_backend) as opened,
            patch.object(desktop, "read", side_effect=TimeoutError("first frame")),
        ):
            with self.assertRaisesRegex(TimeoutError, "first frame"):
                desktop.reconfigure(640, 480, 60, backend="wgc", gpu_enabled=True)
            self.assertEqual([c.args[0] for c in opened.call_args_list], ["wgc", "dxgi"])
            old.close.assert_called_once()
            sources[0].close.assert_called_once()
            self.assertEqual(
                (desktop.config.backend, desktop.backend, desktop.config.fps), ("auto", "dxgi", 30)
            )
            self.assertEqual(desktop.config.region, (0, 0, 320, 240))
            self.assertFalse(desktop.gpu_enabled)
            self.assertEqual(desktop._start, 123)
            desktop.close()

    def test_capture_switch_rejects_changed_display_and_stops_old_source(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.capture.windows.wgc_capture import CaptureDenied

        desktop = DesktopCapture()
        desktop.backend, desktop._target = "dxgi", SimpleNamespace(name="A")
        old = desktop._source = Mock(spec=["close"])
        with (
            patch(
                "backend.media.video.capture.windows.dxgi_capture.target_display",
                return_value=SimpleNamespace(name="B"),
            ),
            patch.object(desktop, "_open_backend") as opened,
        ):
            with self.assertRaises(CaptureDenied):
                desktop.reconfigure(640, 480, 60, backend="wgc")
            old.close.assert_called_once()
            opened.assert_not_called()
            self.assertEqual(desktop.backend, "")

    def test_auto_switch_needs_three_slow_dynamic_windows_and_cools_down(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        desktop = DesktopCapture(CaptureConfig(fps=120))
        desktop.backend = "wgc"
        desktop._source = SimpleNamespace(reused=False)

        def window(second):
            for i in range(1, 40):
                self.assertFalse(desktop._over_budget(second - 1 + i / 40, 22))
            return desktop._over_budget(second, 22)

        self.assertFalse(window(1))
        desktop._source.reused = True
        self.assertFalse(window(2))
        desktop._source.reused = False
        self.assertEqual(
            [window(i) for i in range(3, 9)], [False, False, True, False, False, False]
        )
        self.assertIn("P95", desktop.switch_reason)
        desktop.config.backend = "wgc"
        self.assertFalse(any(window(i) for i in range(40, 45)))

    def test_cached_failure_expires_and_is_bound_to_display(self):
        from tempfile import TemporaryDirectory

        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        with (
            TemporaryDirectory() as root,
            patch("backend.media.video.codec.probe._device_signature", return_value=()),
        ):
            config = CaptureConfig(preference_file=str(Path(root) / "cache.json"))
            first, second = DesktopCapture(config), DesktopCapture(config)
            first._target = second._target = SimpleNamespace(name="screen", region=(0, 0, 100, 100))
            first._candidates()
            first._cooldown["dxgi"] = time.monotonic() + 20
            first._save_preference("wgc")
            self.assertNotIn("dxgi", second._candidates())
            second._target.name = "changed"
            self.assertIn("dxgi", second._candidates())
            second._target.name = "screen"
            with patch("time.time", return_value=time.time() + 35):
                self.assertIn("dxgi", second._candidates())

    def test_wgc_denial_never_falls_through_to_gdi(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.capture.windows.wgc_capture import CaptureDenied

        desktop = DesktopCapture()
        with (
            patch(
                "backend.media.video.capture.windows.dxgi_capture.target_display",
                return_value=Mock(),
            ),
            patch.object(desktop, "_candidates", return_value=["wgc", "gdi"]),
            patch.object(desktop, "_open_backend", side_effect=CaptureDenied("closed")) as start,
        ):
            with self.assertRaises(CaptureDenied):
                desktop.open()
            start.assert_called_once_with("wgc")

    def test_wgc_texture_retired_before_close_and_not_released_twice(self):
        import weakref

        from backend.media.video.capture.windows import wgc_capture as wgc

        target = SimpleNamespace(name="display", region=(-100, 0, 100, 60), x=-100, y=0)
        source = wgc.WgcCapture(None, target, False, True)
        source.adapter_luid = (0, 1)
        lease = wgc.TextureLease(source, 123)
        source._leases.append((weakref.ref(lease), 456, 123))
        with patch.object(wgc, "_dispose") as dispose, patch.object(wgc, "_release") as release:
            source._recycle()
            release.assert_not_called()
            source._recycle(closing=True)
            source._recycle(closing=True)
            self.assertTrue(lease.retired)
            release.assert_called_once_with(123)
            dispose.assert_called_once_with(456)

    def test_wgc_preference_depends_on_topology_and_never_overrides_manual(self):
        from tempfile import TemporaryDirectory

        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        with (
            TemporaryDirectory() as root,
            patch("backend.media.video.codec.probe._device_signature") as signature,
        ):
            signature.return_value = [
                ("PCI\\VEN_1002&DEV_1", 1, "1"),
                ("PCI\\VEN_10DE&DEV_2", 1, "1"),
            ]
            config = CaptureConfig(preference_file=str(Path(root) / "preference.json"))
            desktop = DesktopCapture(config)
            desktop._target = DisplayInfo(0, "screen", 0, 0, 1920, 1080, True)
            self.assertEqual(desktop._candidates()[0], "wgc")
            desktop.backend = "dxgi"
            for _ in range(90):
                desktop._remember()
            self.assertEqual(desktop._candidates()[0], "dxgi")
            signature.return_value[0] = ("PCI\\VEN_1002&DEV_1", 1, "2")
            self.assertEqual(desktop._candidates()[0], "wgc")
            config.backend = "dxcam"
            self.assertEqual(desktop._candidates(), ("dxcam",))

    def test_dxgi_reenumerates_same_display_and_releases_failed_device(self):
        from backend.media.video.capture.windows import dxgi_capture as dx

        source = dx.DxgiCapture(None)
        first, other = SimpleNamespace(name="screen1"), SimpleNamespace(name="screen2")

        def enumerate_outputs(region, use, *, target):
            if target is None:
                self.assertFalse(use(1, 1, first, 0, 0))
            else:
                self.assertEqual(target, first.name)
                self.assertFalse(use(2, 2, other, 1, 0))
                return use(2, 3, first, 1, 0)
            raise dx.CaptureError("no other output")

        def describe(adapter, *args):
            args[-1]._obj.luid_low = adapter
            return 0

        with (
            patch("backend.media.device.display.list_displays", return_value=[]),
            patch.object(dx, "_with_output", side_effect=enumerate_outputs),
            patch.object(dx, "_call", side_effect=describe),
            patch.object(
                source,
                "_open_output",
                side_effect=[dx.CaptureError("DuplicateOutput 0x887A0004"), None],
            ) as opened,
            patch.object(source, "_read", return_value=b"frame"),
            patch.object(source, "close") as close,
        ):
            source.open()
            self.assertEqual(opened.call_count, 2)
            self.assertEqual(source.adapter_luid, (0, 2))
            self.assertTrue(source._first_pending)
            close.assert_called_once()

    def test_dxgi_no_first_frame_releases_resources_and_reports_output(self):
        from backend.media.video.capture.windows import dxgi_capture as dx

        source = dx.DxgiCapture(None)

        def only(region, use, **kwargs):
            use(1, 1, SimpleNamespace(name="target"), 0, 0)
            raise dx.CaptureError("no other output")

        with (
            patch("backend.media.device.display.list_displays", return_value=[]),
            patch.object(dx, "_with_output", side_effect=only),
            patch.object(dx, "_call", return_value=0),
            patch.object(source, "_open_output"),
            patch.object(source, "_read", return_value=None),
            patch.object(source, "close") as close,
        ):
            with self.assertRaisesRegex(dx.CaptureError, "target.*首帧"):
                source.open()
            close.assert_called_once()

    def test_auto_tries_backends_in_order_until_first_success(self):
        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import dxgi_desktop_duplication as capture

        order = ["d3d11", "dxcam", "dxgi", "wgc"]
        display = DisplayInfo(0, r"\\.\DISPLAY1", 0, 0, 1920, 1080, True)
        for index, selected in enumerate(order):
            desktop = capture.DesktopCapture()

            def open_backend(name):
                if name != selected:
                    raise OSError("unsupported")
                desktop.backend = name

            with (
                self.subTest(selected=selected),
                patch("backend.media.device.display.list_displays", return_value=[display]),
                patch.object(desktop, "_open_backend", side_effect=open_backend) as start,
            ):
                desktop.open()
                self.assertEqual(desktop.backend, selected)
                self.assertEqual(
                    [call.args[0] for call in start.call_args_list], order[: index + 1]
                )

    def test_manual_selection_never_falls_back(self):
        from backend.media.video.capture.windows import dxgi_desktop_duplication as capture

        for backend in ("d3d11", "dxcam", "dxgi", "wgc"):
            desktop = capture.DesktopCapture(CaptureConfig(backend=backend))
            with (
                self.subTest(backend=backend),
                patch.object(desktop, "_open_backend", side_effect=OSError("unsupported")) as start,
            ):
                with self.assertRaises(capture.CaptureError) as result:
                    desktop.open()
                self.assertIn(f"{backend}: unsupported", result.exception.detail)
                start.assert_called_once_with(backend)
                self.assertEqual(desktop.backend, "")

    def test_auto_same_output_gdi_and_all_failed_diagnostics(self):
        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import dxgi_desktop_duplication as capture
        from backend.media.video.capture.windows import gdi_capture as gdi

        target = DisplayInfo(1, r"\\.\DISPLAY2", -1920, 0, 1920, 1080)
        region = (-1500, 10, 4, 2)
        desktop = capture.DesktopCapture(CaptureConfig(region=region))
        original = desktop._open_backend

        def attempt(name):
            if name == "gdi":
                return original(name)
            raise capture.CaptureError(
                name + (" DuplicateOutput 0x887A0004" if name == "dxgi" else " 首帧失败")
            )

        with (
            patch("backend.media.device.display.list_displays", return_value=[target]),
            patch.object(desktop, "_open_backend", side_effect=attempt),
            patch.object(gdi, "GdiCapture", autospec=True) as source,
        ):
            desktop.open()
            self.assertEqual(desktop.backend, "gdi")
            source.assert_called_once_with(region, target)
            self.assertEqual(len(desktop.failures), 4)
            desktop.close()
            source.return_value.close.assert_called_once()
            source.return_value.open.side_effect = capture.CaptureError("不可访问")
            with self.assertRaises(capture.CaptureError) as error:
                desktop.open()
            self.assertIn("0x887A0004", error.exception.detail)
            self.assertIn("不可访问", error.exception.detail)
            self.assertEqual(len(desktop.failures), 5)

    def test_gdi_requires_unambiguous_physical_display(self):
        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows.dxgi_capture import target_display

        display = DisplayInfo(0, r"\\.\DISPLAY1", 0, 0, 100, 100, True)
        with patch(
            "backend.media.device.display.list_displays", return_value=[display]
        ) as displays:
            self.assertEqual(target_display(None), display)
            self.assertIsNone(target_display((-1, 0, 100, 100)))
            self.assertIsNone(target_display((98, 0, 4, 4)))
            displays.return_value = [display, display]
            self.assertIsNone(target_display(None))
            displays.return_value = [DisplayInfo(0, "primary", 0, 0, 100, 100, True)]
            self.assertIsNone(target_display(None))

    def test_gdi_top_down_bgra_ownership_monitor_removal_and_cleanup(self):
        import ctypes as ct

        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import gdi_capture as gdi

        target = DisplayInfo(1, r"\\.\DISPLAY2", -4, 0, 4, 2)
        source = gdi.GdiCapture(target.region, target)
        pixels = ct.create_string_buffer(bytes(range(32)))

        def create(dc, info, mode, bits, *args):
            self.assertEqual(info._obj.bmiHeader.biHeight, -2)
            self.assertEqual(info._obj.bmiHeader.biBitCount, 32)
            bits._obj.value = ct.addressof(pixels)
            return 15

        def monitor(handle, info):
            info._obj.name = target.name
            info._obj.bounds = gdi.wt.RECT(-4, 0, 0, 2)
            return True

        with (
            patch.object(gdi, "target_display", return_value=target),
            patch.object(gdi, "user32") as u,
            patch.object(gdi, "gdi32") as g,
        ):
            u.GetMonitorInfoW.side_effect = monitor
            g.CreateDIBSection.side_effect = create
            g.SelectObject.return_value = 23
            first = source.open()
            self.assertEqual((first.width, first.height, first.linesize), (4, 2, 16))
            self.assertIsInstance(first.data, bytearray)
            self.assertEqual(set(source.timings), {"gdi_check_ms", "gdi_blit_ms", "gdi_copy_ms"})
            self.assertTrue(all(ms >= 0 for ms in source.timings.values()))
            self.assertEqual(g.BitBlt.call_args.args[6:8], (-4, 0))
            pixels[0] = 77
            self.assertEqual(first.data, bytes(range(32)))
            self.assertEqual(source.read().data[0], 77)
            u.GetMonitorInfoW.side_effect = None
            u.GetMonitorInfoW.return_value = False
            with self.assertRaisesRegex(gdi.CaptureError, "已移除"):
                source.read()
            source.close()
            source.close()
            g.SelectObject.assert_called_with(g.CreateCompatibleDC.return_value, 23)
            g.DeleteObject.assert_called_once_with(15)
            g.DeleteDC.assert_called_once()
            u.ReleaseDC.assert_called_once()
            with self.assertRaises(gdi.CaptureError):
                source.open()
            self.assertEqual(u.ReleaseDC.call_count, 2)

    def test_dxcam_unavailable_first_frame_does_not_block_or_publish_garbage(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import (
            CaptureError,
            DesktopCapture,
        )

        desktop = DesktopCapture()
        desktop._source = Mock()
        ready = desktop._source._DXCamera__frame_available
        ready.wait.return_value = False
        with self.assertRaises(CaptureError):
            desktop._read_dxcam(first=True)
        ready.wait.assert_called_once_with(1)
        desktop._source.get_latest_frame.assert_not_called()

    def test_native_dxgi_reuses_last_frame_on_timeout(self):
        from backend.media.video.capture.windows.dxgi_capture import DxgiCapture

        source = DxgiCapture(None)
        source.width, source.height = 2, 2
        frame = bytes(range(16))
        with patch.object(source, "_read", side_effect=[frame, None]):
            self.assertEqual(source.read().data, frame)
            self.assertFalse(source.reused)
            self.assertEqual(source.read().data, frame)
            self.assertTrue(source.reused)

    def test_gdi_composites_owned_pixels_without_changing_other_frames(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.cursor.capture import CursorState
        from backend.media.video.cursor.overlay import CursorOverlay

        desktop = DesktopCapture(CaptureConfig())
        desktop.backend = "gdi"
        desktop._source = Mock(timings={"gdi_blit_ms": 7})
        desktop.cursor = Mock()
        state = CursorState(-1, 0, 2, 2, image=bytes([255, 30, 0, 128]) * 4)
        desktop.cursor.read.return_value = state
        pixels = bytearray(range(24))
        frame = Frame(pixels, width=2, height=2, linesize=12)
        expected = CursorOverlay().composite(frame, state)
        self.assertEqual(pixels, bytes(range(24)))
        desktop._source.read.return_value = frame
        drawn = desktop.read()
        self.assertIs(drawn.data, pixels)
        self.assertEqual(drawn.data, expected.data)
        self.assertNotEqual(pixels, bytes(range(24)))
        self.assertEqual(desktop.gdi_sample["gdi_blit_ms"], 7)
        self.assertGreaterEqual(desktop.gdi_sample["gdi_cursor_ms"], 0)
        self.assertEqual(pixels[8:12], bytes(range(8, 12)))

    def test_dxgi_reuses_composite_only_until_cursor_changes(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.cursor.capture import CursorState
        from backend.media.video.cursor.overlay import CursorOverlay

        desktop = DesktopCapture(CaptureConfig(backend="dxgi"))
        desktop.backend = "dxgi"
        desktop._source = Mock(reused=True, wait_ms=0.1, copy_ms=0)
        desktop._source.read.side_effect = lambda: Frame(bytes(16), width=2, height=2)
        desktop.cursor = Mock()
        pointer = CursorState(0, 0, 1, 1, image=b"\xff" * 4)
        desktop.cursor.read.side_effect = [
            pointer,
            pointer,
            CursorState(1, 0, 1, 1, image=pointer.image),
        ]
        with patch.object(
            CursorOverlay, "composite", autospec=True, side_effect=CursorOverlay.composite
        ) as draw:
            first = desktop.read()
            again = desktop.read()
            moved = desktop.read()
        self.assertIsNot(first, again)
        self.assertIs(first.data, again.data)
        self.assertNotEqual(first.data, moved.data)
        self.assertEqual(draw.call_count, 2)
        desktop.reconfigure(1920, 1080, 120)
        desktop._source.close.assert_not_called()
        self.assertEqual(desktop.config.fps, 120)

    def test_pointer_only_notification_releases_dxgi_frame_without_copy(self):
        from backend.media.video.capture.windows import dxgi_capture as dxgi

        source = dxgi.DxgiCapture(None)
        source._last = bytes(16)
        with (
            patch.object(dxgi, "_call", return_value=0) as call,
            patch.object(dxgi, "_query") as query,
        ):
            self.assertIsNone(source._read(0))
        query.assert_not_called()
        self.assertEqual([entry.args[1] for entry in call.call_args_list], [8, 14])
        self.assertEqual(source.copy_ms, 0)


class VideoBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_pacer_excludes_budget_and_scheduler_overshoot(self):
        from backend.qos.pacing import RtpPacer

        pacer = RtpPacer(300000, 5)
        pacer.due = 10.2
        with (
            patch("backend.qos.pacing.time.perf_counter", side_effect=[10, 10.23, 10.234]),
            patch("backend.qos.pacing.asyncio.to_thread", new=AsyncMock()),
        ):
            await pacer.send(bytes([128, 224]) + bytes(10), AsyncMock())
        self.assertAlmostEqual(pacer.take_wait_ms(), 4)

    async def test_stale_frame_skipped_before_conversion_and_pts_preserved(self):
        from backend.transport.webrtc.media_track import DesktopTrack

        track = DesktopTrack.__new__(DesktopTrack)
        track._closed, track._lock = threading.Event(), threading.Lock()
        track.ready = asyncio.Event()
        track._latest = old = Mock()
        track._captured_at, track._max_age = time.perf_counter() - 1, 0.1
        track.stale_frames, track.origin_pts = 0, 9000
        track.ready.set()
        receive = asyncio.create_task(track.recv())
        await asyncio.sleep(0)
        old.with_data.assert_not_called()
        self.assertEqual(track.stale_frames, 1)
        track._latest = Frame(data=bytes(16), width=2, height=2, pts=13500)
        track._captured_at = time.perf_counter()
        track.ready.set()
        self.assertEqual((await asyncio.wait_for(receive, 1)).pts, 4500)

    async def test_pacer_measures_video_only_and_resets_window(self):
        from backend.qos.pacing import RtpPacer

        pacer = RtpPacer(10000000, 60)
        packet = bytes([128, 224]) + bytes(10)
        await pacer.send(packet, AsyncMock(), retransmit=True)
        self.assertEqual(pacer.take_wait_ms(), 0)
        start = time.perf_counter() + 1
        with patch("backend.qos.pacing.time.perf_counter", side_effect=[start, start + 0.080]):
            await pacer.send(packet, AsyncMock())
        self.assertAlmostEqual(pacer.take_wait_ms(), 80)
        self.assertEqual(pacer.take_wait_ms(), 0)

    def test_nvenc_rate_changes_coalesce_but_explicit_refresh_is_immediate(self):
        from backend.media.video.codec.inprocess import InprocessEncoder

        cfg = VideoEncodeConfig(encoder="h264_nvenc", bitrate_kbps=10000, on_demand_keyframes=True)
        encoder = InprocessEncoder(StreamInfo(width=16, height=16), cfg)
        context = Mock(is_open=True, pix_fmt="yuv420p", bit_rate=10000000)
        context.encode.return_value = []
        encoder._context = context
        frame = Frame(data=bytes(1024), width=16, height=16)
        with patch(
            "backend.media.video.codec.inprocess.time.monotonic", side_effect=[1, 2, 4, 5, 6]
        ):
            for target, expected in [(10000, 10000), (6000, 10000), (5000, 5000), (3000, 5000)]:
                encoder.target_bitrate = target * 1000
                encoder.encode(frame)
                self.assertEqual(context.bit_rate, expected * 1000)
            encoder.force_keyframe = True
            encoder.encode(frame)
            self.assertEqual(context.bit_rate, 3000000)


class VideoProgressTests(unittest.TestCase):
    def test_frame_marker_checks_signature_and_inverse_with_row_padding(self):
        from backend.media.frame import PixelFormat
        from scripts.benchmark_remote import _frame_sequence

        pixels = bytearray(2048 * 1080)
        frame = Frame(pixels, width=1920, height=1080, linesize=2048, pixel_format=PixelFormat.NV12)
        self.assertIsNone(_frame_sequence(frame))
        word = 0x1234EDCBA5
        for i in range(40):
            pixels[416 * 2048 + 8 + i * 16] = 235 if word & (1 << i) else 16
        self.assertEqual(_frame_sequence(frame), 0xEDCB)
        pixels[416 * 2048 + 8 + 8 * 16] = 16
        self.assertIsNone(_frame_sequence(frame))

    def test_cross_window_first_stopped_stage_and_recovery_paint(self):
        from backend.qos.stats import VideoMetrics

        stages = [
            "rtp",
            "assembled",
            "received",
            "decoding",
            "decoded",
            "delivered",
            "submitted",
            "drawn",
        ]
        for stopped in ("rtp", "assembled", "decoded", "drawn"):
            with (
                self.subTest(stopped=stopped),
                patch("backend.qos.stats.time.monotonic", return_value=0) as clock,
            ):
                metrics = VideoMetrics()
                for name in stages:
                    metrics.record(name, 0)
                metrics.snapshot(1)
                for now in (1.7, 2.7, 7.7, 8.406):
                    clock.return_value = now
                    for name in stages[: stages.index(stopped)]:
                        metrics.record(name, 123)
                    window = metrics.snapshot(1)
                    self.assertEqual(window["stalled_stage"], stopped)
                    self.assertEqual(window["age_ms"]["drawn"], round(now * 1000, 2))
                    self.assertNotIn("drawn", window["counts"])
                metrics.recovered(8, 456)
                metrics.record("drawn", 123)
                self.assertNotIn("recovery_drawn", metrics.snapshot(1)["counts"])
                clock.return_value = 8.5
                metrics.record("drawn", 457)
                self.assertEqual(metrics.snapshot(1)["timings"]["recovery_draw_ms"]["max"], 500)

    def test_gap_requires_ongoing_packets_and_multiple_frame_timestamps(self):
        from backend.qos.stats import VideoMetrics
        from backend.transport.webrtc.media_track import VideoJitterBuffer

        q, metrics = Mock(), VideoMetrics()
        jitter = VideoJitterBuffer(q, metrics, 60)

        def add(seq, pts):
            return jitter.add(
                SimpleNamespace(sequence_number=seq, timestamp=pts, marker=True, ssrc=1, _data=b"x")
            )[1]

        with patch("backend.transport.webrtc.media_track.time.monotonic", return_value=0) as clock:
            add(65534, 0)
            self.assertEqual(add(65535, 1).timestamp, 0)
            add(1, 3)
            clock.return_value = 0.1
            self.assertEqual(add(0, 2).timestamp, 1)
            add(2, 4)
            jitter.check_progress(0.4)
            q.recover.assert_not_called()
            add(4, 6)
            jitter.check_progress(1)
            q.recover.assert_not_called()
            clock.return_value = 1.01
            add(5, 7)
            jitter.check_progress(1.02)
            q.recover.assert_called_once_with(stage="assembled")
            self.assertIsNone(add(3, 5))
            self.assertIsNone(add(6, 8))
            self.assertEqual(add(7, 9).timestamp, 8)
            counts = metrics.snapshot(1)["counts"]
            self.assertEqual(counts["rtp_missing"], 2)
            self.assertEqual(counts["rtp_late"], 1)
            self.assertEqual(counts["jitter_stalled"], 1)

    def test_low_fps_static_no_false_reset(self):
        from backend.transport.webrtc.media_track import VideoJitterBuffer

        q = Mock()
        jitter = VideoJitterBuffer(q, None, 1)
        with patch("backend.transport.webrtc.media_track.time.monotonic", return_value=0) as clock:
            for i in range(10):
                clock.return_value = i
                jitter.add(
                    SimpleNamespace(
                        sequence_number=i, timestamp=i * 90000, marker=True, ssrc=5, _data=b"x"
                    )
                )
                jitter.check_progress(i + 0.9)
            jitter.check_progress(200)
        q.recover.assert_not_called()

    def test_pressure_worker_windows_pipe_eof_keeps_last_events(self):
        from scripts.benchmark_remote import _pressure_events

        pipe = Mock()
        messages = [{"kind": "loaded"}, {"kind": "unloaded"}]
        pipe.poll.side_effect = [True, True, BrokenPipeError(109, "closed")]
        pipe.recv.side_effect = messages
        self.assertEqual(list(_pressure_events(pipe)), messages)
        pipe.poll.side_effect = [True]
        pipe.recv.side_effect = EOFError()
        self.assertEqual(list(_pressure_events(pipe)), [])

    def test_benchmark_gaps_include_edges_and_missing_load_is_not_success(self):
        from scripts.benchmark_remote import _border_times, _p95, _pressure_ok, _worst_gap

        self.assertEqual(_border_times("combined", 46), [7, 31])
        self.assertEqual(_border_times("border", 91), [7, 31, 46, 69])
        self.assertEqual(_border_times("pause", 91), [])
        self.assertEqual(_worst_gap([], 0, 2), 2000)
        self.assertEqual(_worst_gap([1, 1.5], 0, 2), 1000)
        self.assertEqual(_worst_gap([0.1, 0.5], 0, 2), 1500)
        self.assertEqual(_p95(range(1, 101)), 95)
        events = [dict(kind="unloaded", at=54, mb=0)]
        self.assertFalse(_pressure_ok(events, 91))
        events.insert(0, dict(kind="loaded", at=14))
        events[1]["mb"] = 256
        self.assertTrue(_pressure_ok(events, 91))
        self.assertFalse(_pressure_ok(events, 88))
        self.assertFalse(_pressure_ok(events + [dict(kind="guard")], 91))


class RtcRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from backend.media.video.codec.inprocess import InprocessDecoder
        from backend.pipeline.receive_pipeline import ReceivePipelineStats
        from backend.transport.webrtc.media_track import tune_receiver

        self.adapter = InprocessDecoder(StreamInfo(width=320, height=240))
        self.failures = []
        self.receiver = SimpleNamespace(
            _RTCRtpReceiver__active_ssrc={123: None}, _send_rtcp_pli=AsyncMock()
        )
        self.cleanup = tune_receiver(
            self.receiver, self.adapter, self.failures.append, ReceivePipelineStats()
        )
        self.q = self.receiver._RTCRtpReceiver__decoder_queue
        self.packets = _sample_packets("h264")

    async def asyncTearDown(self):
        self.cleanup()
        self.adapter.close()
        await asyncio.sleep(0)

    def feed(self, packet):
        encoded = SimpleNamespace(data=packet.data, timestamp=packet.pts)
        self.q.put((None, encoded))
        return self.q.decode(self.q.get_nowait()[1]) if not self.q.empty() else []

    async def test_real_invalid_frame_recovers_only_after_complete_idr(self):
        self.assertFalse(self.feed(self.packets[1]))
        self.assertTrue(self.q.waiting_keyframe)
        self.assertIsNotNone(self.q.last_error)
        self.assertFalse(self.failures)
        self.assertFalse(self.feed(self.packets[1]))
        await asyncio.sleep(0.01)
        self.receiver._send_rtcp_pli.assert_awaited_once_with(123)
        self.assertTrue(self.feed(self.packets[0]))
        self.assertIsNone(self.q.recovering_since)
        self.assertTrue(self.feed(self.packets[1]))
        self.assertFalse(self.failures)

    async def test_overflow_discards_stale_generation_and_stops_while_waiting(self):
        self.assertTrue(self.feed(self.packets[0]))
        for index in range(5):
            self.q.put((None, SimpleNamespace(data=self.packets[1].data, timestamp=index)))
        self.assertTrue(self.q.waiting_keyframe)
        self.assertTrue(self.q.empty())
        self.assertTrue(self.feed(self.packets[0]))
        self.assertIsNone(self.q.recovering_since)
        self.q.recover()
        self.q.put(None)
        self.assertIsNone(self.q.get_nowait())

    async def test_high_rate_burst_has_a_bounded_decode_window(self):
        from backend.transport.webrtc.media_track import DecodeQueue

        request = Mock()
        burst = DecodeQueue(Mock(), request, fps=120)
        for i in range(8):
            burst.put((None, SimpleNamespace(data=self.packets[1].data, timestamp=i * 750)))
        self.assertEqual(burst.qsize(), 8)
        request.assert_not_called()
        burst.put((None, SimpleNamespace(data=self.packets[1].data, timestamp=6000)))
        self.assertTrue(burst.waiting_keyframe)
        request.assert_called_once()

    async def test_burst_retains_latest_complete_idr_and_contiguous_suffix(self):
        self.assertTrue(self.feed(self.packets[0]))
        for index, kind in enumerate([1, 0, 1, 0, 1]):
            self.q.put(
                (None, SimpleNamespace(data=self.packets[kind].data, timestamp=index * 3000))
            )
        self.assertEqual(self.q.status()["depth"], 2)
        self.assertFalse(self.q.waiting_keyframe)
        first = self.q.get_nowait()[1]
        self.assertEqual(first.timestamp, 9000)
        self.assertTrue(first._elink_reset)
        self.assertTrue(self.q.decode(first))
        self.assertTrue(self.q.decode(self.q.get_nowait()[1]))
        self.assertIsNone(self.q.recovering_since)
        self.assertFalse(self.failures)

    async def test_repeated_overflow_does_not_extend_deadline_or_publish_after_close(self):
        self.q.recover(stage="assembled")
        since = self.q.recovering_since
        for _ in range(3):
            for packet in [self.packets[0]] + [self.packets[1]] * 4:
                self.q.put((None, SimpleNamespace(data=packet.data, timestamp=packet.pts)))
            self.assertEqual(self.q.recovering_since, since)
            self.assertEqual(self.q.status()["stage"], "assembled")
        self.cleanup()
        await asyncio.sleep(0.15)
        self.receiver._send_rtcp_pli.assert_not_awaited()
        self.assertFalse(self.failures)

    async def test_old_queued_frame_is_ignored_and_cached_parameters_restore_idr(self):
        from aiortc.codecs.h264 import H264Encoder

        self.assertTrue(self.feed(self.packets[0]))
        old = SimpleNamespace(data=self.packets[1].data, timestamp=1)
        self.q.put((None, old))
        self.q.get_nowait()
        self.q.recover()
        self.assertFalse(self.q.decode(old))
        stripped = b"".join(
            b"\0\0\0\1" + nal
            for nal in H264Encoder._split_bitstream(self.packets[0].data)
            if nal[0] & 31 not in (7, 8)
        )
        self.assertTrue(self.feed(Packet(data=stripped, pts=3000)))
        self.assertIsNone(self.q.recovering_since)
        self.assertFalse(self.failures)

    async def test_recovery_timeout_preserves_cause_and_request_is_rate_limited(self):
        self.feed(self.packets[1])
        cause = self.q.last_error
        for _ in range(10):
            self.q.request_keyframe()
        await asyncio.sleep(0.01)
        self.receiver._send_rtcp_pli.assert_awaited_once()
        self.q.recovering_since = time.monotonic() - 6
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.failures), 1)
        self.assertIn("恢复超时", str(self.failures[0]))
        self.assertIs(self.failures[0].__cause__, cause)

    async def test_open_and_hardware_errors_remain_fatal(self):
        from backend.errors.codec import CodecOpenError

        original = CodecOpenError("hardware unavailable")
        with patch.object(self.adapter, "open", side_effect=original):
            self.feed(self.packets[0])
        self.assertEqual(self.failures, [original])
        self.assertFalse(self.q.waiting_keyframe)

    async def test_sender_supplies_cached_parameters_and_preserves_encode_failure(self):
        from aiortc.codecs.h264 import H264Encoder

        from backend.pipeline.video_pipeline import VideoPipelineStats
        from backend.transport.webrtc.media_track import SelectedEncoder

        nals = list(H264Encoder._split_bitstream(self.packets[0].data))
        stripped = b"".join(b"\0\0\0\1" + n for n in nals if n[0] & 31 not in (7, 8))
        adapter = Mock()
        adapter.encode.side_effect = [[self.packets[0]], [Packet(data=stripped)]]
        encoder = SelectedEncoder(adapter, VideoPipelineStats(), self.failures.append)
        with patch.object(encoder, "_packetize", side_effect=lambda items: list(items)):
            encoder.encode(frame().to_av())
            payloads, _ = encoder.encode(frame().to_av(), True)
        self.assertTrue({5, 7, 8}.issubset({n[0] & 31 for n in payloads}))
        original = RuntimeError("original encoder failure")
        adapter.encode.side_effect = original
        with self.assertRaises(RuntimeError) as caught:
            encoder.encode(frame().to_av())
        self.assertIs(caught.exception, original)
        self.assertEqual(self.failures, [original])


class H264Decoder(FfmpegDecoderBase):
    """Exercise the shared subprocess path still used by hardware adapters."""

    name = codec = input_format = "h264"
    ffmpeg_decoder = None
    hardware = False


def frame(index=0):
    return Frame(
        data=bytes([index % 256, 0, 0, 255]) * (64 * 48), width=64, height=48, pts=index * 750
    )


class StreamLatencyTests(unittest.TestCase):
    def test_stop_never_blocks_gui_on_source_termination_and_runs_once(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        pipeline = ReceivePipeline(None, None, None, VideoEncodeConfig(realtime=True))

        def abort():
            calls.append(True)
            entered.set()
            release.wait(2)

        pipeline.abort_source = abort
        try:
            start = time.perf_counter()
            pipeline.stop()
            pipeline.stop()
            self.assertLess(time.perf_counter() - start, 0.5)
            self.assertTrue(entered.wait(1))
            self.assertEqual(len(calls), 1)
        finally:
            release.set()
            pipeline._abort_thread.join(2)

    def test_pipe_decoder_bounds_inflight_frames_and_abort_releases_feeder(self):
        from unittest.mock import Mock

        decoder = H264Decoder(StreamInfo(width=1, height=1), VideoEncodeConfig(realtime=True))
        decoder._proc = Mock(stdin=io.BytesIO())
        decoder._proc.poll.return_value = None
        for index in range(4):
            decoder._pending_pts.append((index, time.perf_counter()))
        errors, done = [], threading.Event()

        def feed():
            try:
                decoder.decode(Packet(data=b"extra", pts=4))
            except Exception as exc:
                errors.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=feed)
        thread.start()
        try:
            self.assertFalse(done.wait(0.05))
            self.assertEqual(len(decoder._pending_pts), 4)
            decoder.abort()
            self.assertTrue(done.wait(1))
            self.assertEqual(len(errors), 1)
        finally:
            decoder.abort()
            thread.join(2)

    def test_receiving_continues_while_decoder_blocks_and_recovers_at_keyframe(self):
        from dataclasses import replace

        entered, received = threading.Event(), threading.Event()
        first, delta, _ = _sample_packets("h264")
        packets = [replace(first, pts=0)]
        packets += [replace(delta, pts=index * 3000) for index in range(1, 9)]
        packets += [replace(first, pts=27000), replace(delta, pts=30000)]
        decoded, decoders = [], []

        class Demux:
            streams = [StreamInfo(width=320, height=240)]
            index = 0

            def open(self):
                pass

            def read(self):
                if self.index == 1:
                    if not entered.wait(2):
                        raise RuntimeError("decoder did not start")
                if self.index == len(packets):
                    received.set()
                    return None
                packet = packets[self.index]
                self.index += 1
                return packet

            def close(self):
                pass

        class Decoder:
            name = "test"

            def open(self):
                pass

            def decode(self, packet):
                if packet.pts == 0:
                    entered.set()
                    if not received.wait(2):
                        raise RuntimeError("receiving blocked on decoding")
                decoded.append(packet.pts)
                return []

            def flush(self):
                return []

            def close(self):
                pass

        def factory(*_):
            decoder = Decoder()
            decoders.append(decoder)
            return decoder

        renderer = SimpleNamespace(open=lambda: None, close=lambda: None)
        pipeline = ReceivePipeline(Demux(), factory, renderer, VideoEncodeConfig(realtime=True))
        pipeline.run()
        self.assertEqual(decoded, [0, 27000, 30000])
        self.assertEqual(len(decoders), 2)
        self.assertEqual(pipeline._packets.maxsize, 4)
        self.assertEqual(pipeline.stats.extra["packets_dropped"], 8)
        self.assertEqual(pipeline.stats.extra["decoder_resets"], 1)
        self.assertFalse(pipeline._receiver.is_alive())
        self.assertTrue(pipeline.stats.extra["decode_queue_ms"])

    def test_decoder_failure_unblocks_receiver_and_keeps_original_exception(self):
        from unittest.mock import Mock

        original = OSError(22, "original decoding failure")
        release = threading.Event()
        packet = _sample_packets("h264")[0]

        class Demux:
            streams = [StreamInfo(width=320, height=240)]
            index = 0

            def open(self):
                pass

            def read(self):
                self.index += 1
                if self.index == 1:
                    return packet
                release.wait(2)
                return None

            def close(self):
                pass

        decoder = Mock(name="decoder")
        decoder.decode.side_effect = original
        decoder.diagnostics.return_value = {"exit_code": 22}
        pipeline = ReceivePipeline(
            Demux(), lambda *_: decoder, Mock(), VideoEncodeConfig(realtime=True)
        )
        pipeline.abort_source = release.set
        with self.assertRaises(OSError) as caught:
            pipeline.run()
        self.assertIs(caught.exception, original)
        self.assertEqual(original.process_diagnostics["exit_code"], 22)
        self.assertFalse(pipeline._receiver.is_alive())

    def test_expected_shutdown_marks_media_stop(self):
        service = SessionService()
        service.expect_stop()
        self.assertTrue(service._stop.is_set())

    def test_prepare_stop_marks_expectation_without_closing_media_and_new_session_clears_it(self):
        service = SessionService()
        service.expect_stop(stop_media=False)
        self.assertTrue(service._expected_stop.is_set())
        self.assertFalse(service._stop.is_set())
        service._begin("viewer")
        self.assertFalse(service._expected_stop.is_set())
        service.expect_stop()
        self.assertTrue(service._stop.is_set())

    def test_slow_gui_receives_one_newest_frame_and_rejects_old_generation(self):
        service = SessionService()
        received, notifications = [], []
        service.frame_ready.connect(received.append)
        service._frame_pending.connect(notifications.append)
        sink = service._frame_sink()
        thread = threading.Thread(target=lambda: [sink(frame(index)) for index in range(120)])
        thread.start()
        thread.join()
        self.assertEqual(len(notifications), 0)
        APP.processEvents()
        self.assertEqual([item.pts for item in received], [119 * 750])
        self.assertEqual(len(notifications), 1)
        sink(frame(120))
        service._clear_frames()
        new_sink = service._frame_sink()
        sink(frame(121))
        new_sink(frame(122))
        APP.processEvents()
        self.assertEqual([item.pts for item in received], [119 * 750, 122 * 750])

    def test_slow_preview_processes_latest_pending_frame_only(self):
        entered, resume, done = threading.Event(), threading.Event(), threading.Event()
        received = []

        def deliver(item):
            received.append(item.pts)
            if len(received) == 1:
                entered.set()
                resume.wait(2)
            if item.pts == 120 * 750:
                done.set()

        renderer = _QtRenderer(deliver)
        renderer.open()
        try:
            renderer.render(frame())
            self.assertTrue(entered.wait(2))
            for index in range(1, 121):
                renderer.render(frame(index))
            resume.set()
            self.assertTrue(done.wait(2))
            self.assertEqual(received, [0, 120 * 750])
        finally:
            resume.set()
            renderer.close()

    def test_capture_pacing_and_pts_support_30_60_120_fps(self):
        for fps in (30, 60, 120):
            capture = SimpleNamespace(config=SimpleNamespace(fps=fps), read=lambda: frame())
            pipeline = VideoPipeline(capture, None, None, VideoEncodeConfig(realtime=True))
            clock = [0.0]
            captured = []
            pipeline._offer = captured.append
            with (
                patch(
                    "backend.pipeline.video_pipeline.time.perf_counter",
                    side_effect=lambda: clock[0],
                ),
                patch(
                    "backend.qos.pacing.wait_until",
                    side_effect=lambda deadline: clock.__setitem__(0, deadline),
                ),
            ):
                pipeline._capture_loop(None, 10)
            frames = [item[0] for item in captured if isinstance(item, tuple)]
            self.assertEqual(len(frames), 10)
            self.assertEqual(
                [item.pts for item in frames], [round(index * 90000 / fps) for index in range(10)]
            )
            self.assertAlmostEqual(clock[0], 10 / fps)
            self.assertEqual(pipeline.queue_size, 1)

    def test_adjacent_motion_coalesces_without_crossing_buttons_or_epochs(self):
        messages = _ControlQueue()

        def move(x, mode="normalized", epoch=1):
            return InputEvent(
                EventType.MOUSE_MOVE, x=x, y=x, extra={"coordinates": mode, "epoch": epoch}
            )

        messages.put(move(10))
        messages.put(move(20))
        button = InputEvent(EventType.MOUSE_BUTTON, button=1, pressed=True)
        messages.put(button)
        messages.put(move(2, "relative"))
        messages.put(move(3, "relative"))
        release = ControlCommand("input_focus", {"active": False, "epoch": 2})
        messages.put(release)
        messages.put(move(30, epoch=2))
        messages.put(move(40, epoch=3))
        result = [messages.get_nowait() for _ in range(messages.qsize())]
        self.assertEqual(
            [
                item.x
                for item in result
                if isinstance(item, InputEvent) and item.event_type is EventType.MOUSE_MOVE
            ],
            [20, 5, 30, 40],
        )
        self.assertIs(result[1], button)
        self.assertIs(result[3], release)
        messages.put(move(30000, "relative"))
        messages.put(move(30000, "relative"))
        self.assertEqual(messages.qsize(), 2)

    def test_realtime_decode_feeds_without_waiting_and_assigns_pts_at_output(self):
        decoder = H264Decoder(StreamInfo(width=1, height=1), VideoEncodeConfig(realtime=True))
        decoder._proc = SimpleNamespace(stdin=io.BytesIO())
        packet = Packet(data=b"test", pts=900)

        def get(*, block=True, timeout=None):
            self.assertFalse(block, "real-time decode must not wait for output")
            raise queue.Empty

        with patch.object(decoder._frames, "get", side_effect=get):
            self.assertEqual(decoder.decode(packet), [])
        output = decoder._build_frame(b"\0\0\0\xff")
        self.assertEqual(output.pts, 900)
        self.assertGreaterEqual(decoder.output_wait_ms[-1], 0)

    def test_real_decoder_outputs_during_feed_and_file_decode_keeps_every_frame(self):
        stream = StreamInfo(width=64, height=48, framerate=120, metadata={"pixel_format": "bgra"})
        config = VideoEncodeConfig(preset="ultrafast", gop=30, max_b_frames=0)
        encoder = Libx264Encoder(stream, config)
        packets = []
        encoder.open()
        try:
            for index in range(60):
                packets.extend(encoder.encode(frame(index)))
            packets.extend(encoder.flush())
        finally:
            encoder.close()
        self.assertEqual(len(packets), 60)
        for realtime in (True, False):
            config.realtime = realtime
            decoder = H264Decoder(stream, config)
            frames, available = [], threading.Event()
            if realtime:

                def output(item):
                    frames.append(item)
                    available.set()

                decoder.output_callback = output
            decoder.open()
            try:
                for packet in packets:
                    frames.extend(decoder.decode(packet))
                if realtime:
                    self.assertTrue(available.wait(3), "output must precede stdin EOF")
                    command = decoder.diagnostics()["command"]
                    self.assertLess(command.index("-threads"), command.index("-i"))
                    self.assertIn("-probesize", command)
                frames.extend(decoder.flush())
                self.assertEqual([item.pts for item in frames], [item.pts for item in packets])
                self.assertLessEqual(decoder._frames.qsize(), 1)
            finally:
                decoder.close()


class LiveCodecTests(unittest.TestCase):
    def test_encoder_replaces_on_keyframe_and_failed_switch_keeps_previous(self):
        from dataclasses import replace

        from backend.config.schema import VideoEncodeConfig
        from backend.media.video.codec.inprocess import InprocessDecoder, InprocessEncoder

        stream = StreamInfo(width=320, height=240, framerate=30)
        config = VideoEncodeConfig(encoder="libx264", realtime=True, on_demand_keyframes=True)
        encoder = InprocessEncoder(stream, config)
        decoder = InprocessDecoder(stream)
        encoder.open()
        decoder.open()
        try:
            first = Frame(data=bytes((0, 0, 255, 255)) * (320 * 240), width=320, height=240)
            self.assertTrue(decoder.decode(encoder.encode(first)[0]))
            changed = stream.copy_with(width=640, height=360, framerate=120)
            future = encoder.request_update(changed, replace(config, bitrate_kbps=6000))
            frame = Frame(
                data=bytes((0, 255, 0, 255)) * (640 * 360), width=640, height=360, pts=3000
            )
            encoder.force_keyframe = True
            packets = encoder.encode(frame)
            self.assertIsNone(future.result())
            self.assertTrue(packets[0].keyframe)
            decoded = decoder.decode(packets[0])
            self.assertEqual((decoded[0].width, decoded[0].height), (640, 360))
            previous = encoder._context
            future = encoder.request_update(stream, replace(config, encoder="does_not_exist"))
            (delta,) = encoder.encode(frame.with_data(frame.data, pts=6000))
            self.assertFalse(delta.keyframe)
            self.assertIs(encoder._context, previous)
            with self.assertRaises(Exception):
                future.result()
        finally:
            encoder.close()
            decoder.close()

    def test_decoder_failure_preserves_original_and_success_waits_for_idr(self):
        from backend.media.video.codec.base import SwitchableDecoder
        from backend.media.video.codec.inprocess import InprocessDecoder

        stream = StreamInfo(width=320, height=240)
        original = InprocessDecoder(stream)
        original.open()
        decoder = SwitchableDecoder(original)
        packets = _sample_packets("h264")
        try:
            self.assertTrue(decoder.decode(packets[0]))
            future = decoder.request_switch(
                lambda: (_ for _ in ()).throw(RuntimeError("unavailable"))
            )
            self.assertTrue(decoder.decode(packets[0]))
            self.assertIs(decoder.current, original)
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                future.result()

            class DelayedDecoder(InprocessDecoder):
                def decode(self, packet):
                    frames = super().decode(packet)
                    if packet.keyframe:
                        return []
                    return frames

            future = decoder.request_switch(lambda: DelayedDecoder(stream))
            self.assertTrue(decoder.decode(packets[1]))
            self.assertFalse(future.done())
            self.assertTrue(decoder.decode(packets[0]))
            self.assertFalse(future.done())
            self.assertIs(decoder.current, original)
            self.assertTrue(decoder.decode(packets[1]))
            self.assertTrue(future.done())
            self.assertIsNot(decoder.current, original)
        finally:
            decoder.close()


class EncodeAheadTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefetch_is_bounded_and_update_drains_in_order(self):
        from backend.transport.webrtc.media_track import EncodeAhead

        encode = AsyncMock(side_effect=iter((1, 2, 3, 4)))
        sender = SimpleNamespace(_next_encoded_frame=encode, _run_rtp=AsyncMock())
        pipeline = EncodeAhead(sender)
        self.addAsyncCleanup(pipeline.close)
        self.assertEqual(await sender._next_encoded_frame(None), 1)
        await asyncio.sleep(0)
        self.assertEqual(encode.await_count, 2)
        entered = asyncio.Event()

        async def update():
            async with pipeline.ordered_update():
                entered.set()

        update_task = asyncio.create_task(update())
        await asyncio.sleep(0)
        self.assertEqual(await sender._next_encoded_frame(None), 2)
        self.assertFalse(entered.is_set())
        self.assertEqual(encode.await_count, 2)
        self.assertEqual(await sender._next_encoded_frame(None), 3)
        await update_task
        self.assertTrue(entered.is_set())

    async def test_rtp_exit_waits_for_encoder_before_cleanup(self):
        from backend.transport.webrtc.media_track import EncodeAhead

        release = asyncio.Event()
        encoding = asyncio.Event()
        exiting = asyncio.Event()

        async def encode(_):
            if encoding.is_set():
                await release.wait()
            encoding.set()
            return 1

        async def send(codec):
            await sender._next_encoded_frame(codec)
            exiting.set()

        sender = SimpleNamespace(_next_encoded_frame=encode, _run_rtp=send)
        pipeline = EncodeAhead(sender)
        running = asyncio.create_task(sender._run_rtp(None))
        try:
            await asyncio.wait_for(exiting.wait(), 1)
            self.assertFalse(running.done())
        finally:
            release.set()
            await asyncio.wait_for(running, 1)
        self.assertIsNone(pipeline._task)


class PacingTests(unittest.IsolatedAsyncioTestCase):
    async def test_repeated_install_updates_budget_and_priority_bypasses_debt(self):
        import struct
        from unittest.mock import Mock

        from backend.qos.pacing import install_rtp_pacer

        transport = Mock()
        transport._send_rtp = AsyncMock()
        transport._elink_pacer = None
        original = transport._send_rtp
        senders = [
            SimpleNamespace(kind="video", _ssrc=1, _rtx_ssrc=3, transport=transport),
            SimpleNamespace(kind="audio", _ssrc=2, transport=transport),
        ]
        pc = SimpleNamespace(
            getTransceivers=lambda: [SimpleNamespace(kind=s.kind, sender=s) for s in senders]
        )
        install_rtp_pacer(pc, 4_000_000, 60)
        wrapper = transport._send_rtp
        install_rtp_pacer(pc, 8_000_000, 120)
        self.assertIs(transport._send_rtp, wrapper)
        self.assertEqual(transport._elink_pacer.rate, 8_000_000 * 1.08)
        packet = b"\x80\x60\0\1" + struct.pack("!II", 0, 2)
        with patch("backend.qos.pacing.wait_until") as wait:
            transport._elink_pacer.due = time.perf_counter() + 100
            await wrapper(packet)
            wait.assert_not_called()
        original.assert_awaited_once_with(packet)


if __name__ == "__main__":
    unittest.main()
