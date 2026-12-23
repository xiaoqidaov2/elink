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
from tests._raises import raises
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
from backend.media.video.codec.probe import sample_packets
from backend.pipeline.receive_pipeline import ReceivePipeline
from backend.pipeline.video_pipeline import VideoPipeline
from frontend.desktop.service import SessionService, _QtRenderer
import ctypes as ct
import struct
import weakref
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from functools import partial
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from aiortc import RTCPeerConnection
from aiortc.mediastreams import MediaStreamError
from aiortc.rtp import RtpPacket
from backend.bootstrap import build_send_resources
from backend.config.schema import AppConfig, CaptureConfig, VideoEncodeConfig
from backend.control_channel.protocol import ControlCommand, EventType, FrameDecoder, InputEvent, decode_json, encode_json
from backend.control_channel.tcp import TcpControlChannel
from backend.errors.codec import CodecOpenError, DecodeError
from backend.event.bus import EventBus
from backend.event.events import FrameDropped
from backend.media.container.demuxer import Demuxer
from backend.media.container.muxer import Muxer
from backend.media.device.display import DisplayInfo
from backend.media.frame import Frame, PixelFormat
from backend.media.packet import Packet, split_annexb
from backend.media.timebase import Timebase
from backend.media.video.capture.windows.errors import CaptureDeniedError, CaptureError
from backend.media.video.codec.base import BaseDecoder, FfmpegDecoderBase, SwitchableDecoder
from backend.media.video.codec.inprocess import InprocessDecoder, InprocessEncoder
from backend.media.video.codec.probe import sample_packets
from backend.media.video.filter.framerate import FrameRateAdapter
from backend.pipeline.receive_pipeline import ReceivePipeline, ReceivePipelineStats
from backend.pipeline.video_pipeline import VideoPipeline, VideoPipelineStats
from backend.qos.pacing import RtpPacer, install_rtp_pacer
from backend.qos.stats import VideoMetrics
from backend.transport.webrtc.media_track import DecodeQueue, DesktopTrack, EncodeAhead, SelectedEncoder, VideoJitterBuffer, tune_receiver
from frontend.desktop.service import QtRenderer, SessionService
from scripts.benchmark_remote import border_times, frame_sequence, p95, pressure_events, pressure_ok, worst_gap

APP = QCoreApplication.instance() or QCoreApplication([])


@unittest.skipUnless(sys.platform == "win32", "Windows desktop capture")
class WindowsCaptureFallbackTests(unittest.TestCase):
    def test_display_config_retries_topology_change_and_matches_gdi_source(self):
        import ctypes as ct

        from backend.media.video.capture.windows import dxgi_capture as dx

        user32 = Mock()

        def sizes(flags, count, modes):
            self.assertEqual(flags, 2)
            count._obj.value, modes._obj.value = 2, 4
            return 0

        def query(flags, count, paths, modes, buffer, topology):
            self.assertEqual((ct.sizeof(paths), ct.sizeof(buffer)), (144, 256))
            if user32.QueryDisplayConfig.call_count == 1:
                return 122
            for i, path in enumerate(paths):
                path.adapter, path.source_id = dx._Luid(41 + i, -1), i
            return 0

        def device(pointer):
            source = pointer._obj
            self.assertEqual((source.kind, source.size), (1, 84))
            source.name = ("other", "screen")[source.source_id]
            return 0

        user32.GetDisplayConfigBufferSizes.side_effect = sizes
        user32.QueryDisplayConfig.side_effect = query
        user32.DisplayConfigGetDeviceInfo.side_effect = device
        with patch.object(dx.ct, "WinDLL", return_value=user32):
            self.assertEqual(dx._active_luid("screen"), (-1, 42))
            self.assertEqual(user32.QueryDisplayConfig.call_count, 2)
            user32.QueryDisplayConfig.side_effect = [5]
            self.assertIsNone(dx._active_luid("screen"))

    def test_hybrid_display_prefers_owner_but_validates_remapped_outputs(self):
        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import dxgi_capture as dx

        display = DisplayInfo(0, r"\\.\DISPLAY1", 0, 0, 320, 240, True)
        desc = dx._OutputDesc(display.name, dx.wt.RECT(0, 0, 320, 240), True)
        candidates = [(1, 11, desc, 0, 0, 0)]

        def outputs(region, name):
            self.assertEqual((region, name), (display.region, display.name))
            yield from candidates

        def adapter(index):
            return SimpleNamespace(
                luid_high=0, luid_low=index, name=f"GPU{index}", flags=2 if index == 4 else 0
            )

        source = dx.DxgiCapture(display.region)
        with (
            patch.object(dx, "target_display", return_value=display),
            patch.object(dx, "_active_luid", return_value=(0, 2)) as owner,
            patch.object(dx, "_outputs", side_effect=outputs),
            patch.object(dx, "_adapter_desc", side_effect=adapter),
            patch.object(source, "_open_output") as opened,
            patch.object(source, "_read", return_value=b"frame"),
        ):
            # NVIDIA 报告同屏输出而活动源为 AMD，不能直接裁剪能力或改抓其他屏。
            routes = dx.copy_outputs(display)
            self.assertEqual([o.luid for o in routes], [(0, 1)])
            source.open(display, route=routes[0])
            opened.assert_called_once_with(1, 11, desc, 0, 0)
            source.close()
            opened.reset_mock()
            candidates.extend(
                [
                    (2, 22, desc, 1, 3, 2),
                    (2, 23, desc, 1, 3, 2),
                    (3, 31, dx._OutputDesc("other", desc.bounds, True), 2, 0, 3),
                    (
                        3,
                        32,
                        dx._OutputDesc(display.name, dx.wt.RECT(1, 0, 321, 240), True),
                        2,
                        1,
                        3,
                    ),
                    (4, 41, desc, 3, 0, 4),
                ]
            )
            routes = dx.copy_outputs(display)
            self.assertEqual([o.luid for o in routes], [(0, 2), (0, 1)])
            self.assertEqual(
                (routes[0].adapter_index, routes[0].device_index, routes[0].output_index), (2, 1, 3)
            )
            source.open(display, route=routes[0])
            opened.assert_called_once_with(2, 22, desc, 1, 3)
            self.assertEqual(source.adapter_luid, (0, 2))
            owner.return_value = None
            self.assertEqual([o.luid for o in dx.copy_outputs(display)], [(0, 1), (0, 2)])

    def test_hybrid_worker_stays_on_same_screen_and_keeps_manual_backend(self):
        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import dxgi_capture as dx
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.capture.windows.wgc_capture import CaptureDenied

        display = DisplayInfo(0, "screen", 0, 0, 4, 2, True)
        direct = dx.CopyOutput(0, 0, 0, "discrete", (0, 1))
        power = dx.CopyOutput(0, 0, 2, "integrated", (0, 2), "power")
        with (
            patch.object(dx, "target_display", return_value=display),
            patch.object(dx, "_active_luid", return_value=power.luid),
            patch.object(dx, "default_device_luid", return_value=direct.luid),
            patch.object(dx, "copy_outputs", return_value=[direct]),
            patch("backend.media.video.capture.windows.gpu_worker.WorkerSource") as factory,
            patch.object(DesktopCapture, "_open_local") as local,
        ):
            for backend in ("dxgi", "dxcam", "d3d11"):
                factory.reset_mock()
                source = factory.return_value = Mock(spec=["read", "route", "close"])
                source.route = power
                source.read.return_value = Frame(b"x" * 32, width=4, height=2)
                cap = DesktopCapture(CaptureConfig(backend=backend, region=display.region))
                cap.open()
                self.assertEqual(cap.backend, backend)
                self.assertEqual(
                    factory.call_args.args[1:5], (display, power.luid, power.luid, "power")
                )
                self.assertEqual(cap.route, power)
                self.assertEqual(cap._read_native(backend).size, 32)
                cap.close()
                source.close.assert_called_once()
            local.assert_not_called()
            factory.reset_mock()
            source.read.side_effect = CaptureDenied("screen closed")
            with self.assertRaises(CaptureDenied):
                cap.open()
            factory.assert_called_once()
            local.assert_not_called()
            source.close.assert_called_once()
            self.assertFalse(cap.backend)

    def test_route_cache_only_reorders_and_invalidates_on_topology_change(self):
        import json
        from tempfile import TemporaryDirectory

        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import dxgi_capture as dx
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        display = DisplayInfo(0, "screen", 0, 0, 4, 2, True)
        gpu1 = dx.CopyOutput(1, 0, 2, "a", (0, 1))
        gpu2 = dx.CopyOutput(2, 1, 1, "b", (0, 2))
        with (
            TemporaryDirectory() as root,
            patch("backend.media.device.display.list_displays", return_value=[display]) as screens,
            patch("backend.media.video.codec.probe._device_signature", return_value=()),
            patch.object(dx, "target_display", return_value=display),
            patch.object(dx, "_active_luid", return_value=gpu1.luid),
            patch.object(dx, "copy_outputs", return_value=[gpu1, gpu2]),
        ):
            path = Path(root) / "capture.json"
            config = CaptureConfig(preference_file=str(path))
            first = DesktopCapture(config)
            first._target, first._target_luid = display, gpu1.luid
            first._candidates()
            first._save_preference("wgc")
            original = json.loads(path.read_text())
            config.backend = first.backend = "dxcam"
            first.route = gpu2
            first._remember()
            self.assertEqual(json.loads(path.read_text()), original)
            first._remember()
            cached = json.loads(path.read_text())
            self.assertEqual(cached.pop("routes"), {"dxcam": gpu2.cache_key()})
            original.pop("routes")
            self.assertEqual(cached, original)
            second = DesktopCapture(config)
            with patch.object(
                second, "_open_local", side_effect=[dx.CaptureError("0x887A0004"), Mock()]
            ) as check:
                second.open()
                self.assertEqual([call.args[1] for call in check.call_args_list], [gpu2, gpu1])
                self.assertIn("0x887A0004", second.failures[0])
                self.assertEqual(second.route, gpu1)
                # 旧路由失败便淘汰，候选未稳定前不写新路由，也不改自动模式偏好。
                self.assertEqual(json.loads(path.read_text()), dict(original, routes={}))
                second._remember()
                second._remember()
                self.assertEqual(
                    json.loads(path.read_text())["routes"], {"dxcam": gpu1.cache_key()}
                )
            second.close()
            screens.return_value = [display, DisplayInfo(1, "extra", 4, 0, 4, 2)]
            second._candidates()
            self.assertEqual(second._routes, {})
            self.assertEqual(second._routes_for("dxcam")[0][2], gpu1)

    def test_worker_failure_releases_every_candidate_and_restores_previous_backend(self):
        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import dxgi_capture as dx
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        display = DisplayInfo(0, "screen", 0, 0, 4, 2, True)
        direct = dx.CopyOutput(0, 0, 0, "GPU1", (0, 1))
        desktop = DesktopCapture(CaptureConfig(backend="wgc", fps=30))
        desktop._target, desktop._target_luid = display, (0, 2)
        desktop._routes["dxgi"] = ["performance", 0, 2, 3]
        desktop.backend = "wgc"
        workers = [Mock(spec=["close", "read"]) for _ in range(2)]
        for worker in workers:
            worker.read.side_effect = dx.CaptureError("child timeout")
        frame = Frame(b"x" * 32, width=4, height=2)
        with (
            patch.object(dx, "target_display", return_value=display),
            patch.object(dx, "_active_luid", return_value=(0, 2)),
            patch.object(dx, "copy_outputs", return_value=[direct]),
            patch(
                "backend.media.video.capture.windows.gpu_worker.WorkerSource", side_effect=workers
            ) as factory,
            patch.object(
                desktop, "_open_local", side_effect=[dx.CaptureError("0x887A0004"), frame]
            ) as local,
        ):
            with self.assertRaisesRegex(dx.CaptureError, "child timeout.*0x887A0004"):
                desktop.reconfigure(4, 2, 60, backend="dxgi")
            self.assertEqual([c.args[4] for c in factory.call_args_list], ["performance", "power"])
            self.assertEqual(
                [c.kwargs["preferred_output"] for c in factory.call_args_list], [3, None]
            )
            for worker in workers:
                worker.close.assert_called_once()
            self.assertNotIn("dxgi", desktop._routes)
            self.assertEqual([c.args[0] for c in local.call_args_list], ["dxgi", "wgc"])
            self.assertIs(desktop._pending_frame, frame)
            self.assertEqual(
                (desktop.backend, desktop.config.backend, desktop.config.fps), ("wgc", "wgc", 30)
            )
            desktop.close()

    def test_dxcam_checks_desktop_coordinates_before_starting_capture(self):
        from backend.media.device.display import DisplayInfo
        from backend.media.video.capture.windows import dxgi_capture as dx
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.capture.windows.wgc_capture import CaptureDenied

        display = DisplayInfo(1, "screen", -4, 0, 4, 2)
        route = dx.CopyOutput(2, 1, 0, "GPU", (0, 2))
        desktop = DesktopCapture(CaptureConfig(backend="dxcam", region=display.region))
        camera = Mock()
        camera._output.devicename = display.name
        camera._output.resolution = display.region[2:]
        camera._output.desc.DesktopCoordinates = dx.wt.RECT(0, 0, 4, 2)
        factory = Mock(return_value=camera)
        with (
            patch.object(dx, "target_display", return_value=display),
            patch.object(dx, "_active_luid", return_value=route.luid),
            patch.object(dx, "copy_outputs", return_value=[route]),
            patch.dict(sys.modules, dxcam=SimpleNamespace(create=factory)),
        ):
            with self.assertRaises(CaptureDenied):
                desktop.open()
            self.assertEqual(factory.call_args.kwargs["device_idx"], 1)
            camera.start.assert_not_called()
            camera.release.assert_called_once()

    def test_nondefault_d3d11_uses_an_isolated_device_not_another_cards_output(self):
        from backend.media.video.capture.windows import dxgi_capture as dx
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        target = dx.CopyOutput(2, 1, 0, "GPU2", (0, 2))
        cap = DesktopCapture(CaptureConfig(backend="d3d11"))
        cap._target_luid = target.luid
        with (
            patch.object(dx, "copy_outputs", return_value=[target]),
            patch.object(dx, "default_device_luid", return_value=(0, 1)),
        ):
            self.assertEqual(
                cap._routes_for("d3d11"),
                [("power", target.luid, None), ("performance", target.luid, None)],
            )
            self.assertEqual(cap._routes_for("dxcam"), [("default", target.luid, target)])
            cap._routes["d3d11"] = ["performance", 0, 2, 0]
            self.assertEqual(cap._routes_for("d3d11")[0][0], "performance")

    def test_worker_readback_is_not_overwritten_or_reported_as_a_texture(self):
        from backend.media.frame import FrameDomain
        from backend.media.video.capture.windows import gpu_worker as gpu

        for nv12 in (False, True):
            source = gpu.WorkerSource.__new__(gpu.WorkerSource)
            source.nv12, source.width, source.height = nv12, 4, 2
            source.route = None
            source.storage = bytearray([7] * (12 if nv12 else 32))
            source.pipe = Mock()
            source.pipe.recv.side_effect = [
                (Mock(), False, 1, 1, 0, 0),
                (None, False, 1, 1, 0, 0),
                (True, "denied"),
            ]
            first = source.read()
            source.storage[0] = 9
            second = source.read()
            self.assertEqual((first.domain, second.domain), (FrameDomain.CPU, FrameDomain.CPU))
            self.assertEqual((bytes(first.data)[0], bytes(second.data)[0]), (7, 9))
            self.assertEqual(first.to_av().format.name, "nv12" if nv12 else "bgra")
            self.assertEqual((first.width, first.height), (4, 2))
            if nv12:
                copy = bytearray(12)
                gpu._copy_nv12(first.owner, copy, write=True)
                self.assertEqual(copy, bytes([7]) * 12)
            with self.assertRaises(gpu.CaptureDenied):
                source.read()
            source.pipe.poll.return_value = False
            with self.assertRaisesRegex(gpu.CaptureError, "超时"):
                source.read()

    def test_single_unsupported_output_is_not_reopened_and_access_denial_stops(self):
        from backend.media.video.capture.windows import dxgi_capture as dx
        from backend.media.video.capture.windows.wgc_capture import CaptureDenied

        source = dx.DxgiCapture(None)

        def only(region, use, *, target):
            use(1, 1, SimpleNamespace(name="target"), 0, 0)
            raise dx.CaptureError("end")

        with (
            patch.object(dx, "target_display", return_value=None),
            patch.object(dx, "_with_output", side_effect=only),
            patch.object(dx, "_adapter_desc", return_value=dx._AdapterDesc()),
            patch.object(source, "_open_output") as opened,
        ):
            opened.side_effect = dx.CaptureError("DuplicateOutput 0x887A0004")
            with self.assertRaisesRegex(dx.CaptureError, "0x887A0004"):
                source.open()
            opened.assert_called_once()
            opened.side_effect = lambda *_: dx._check(-2147024891, "DuplicateOutput")
            with self.assertRaisesRegex(CaptureDenied, "0x80070005"):
                source.open()
            self.assertEqual(opened.call_count, 2)

    def test_d3d11_output_and_stage_errors_keep_original_diagnostics(self):
        import av

        from backend.media.video.capture.windows.dxgi_capture import CopyOutput
        from backend.media.video.capture.windows.dxgi_desktop_duplication import (
            CaptureError,
            _D3D11Source,
        )

        output = CopyOutput(0, 0, 2, "GPU", (0, 17))
        level = av.logging.get_level()
        for stage in ("ddagrab", "scale_d3d11", "滤镜图配置", "首帧"):
            with self.subTest(stage=stage), patch.object(av.filter, "Graph") as factory:
                graph = factory.return_value
                error = OSError(542398533, "external library")

                def add(name, *args):
                    if name == stage:
                        raise error
                    return Mock()

                graph.add.side_effect = add
                if stage == "滤镜图配置":
                    graph.configure.side_effect = error
                with self.assertRaisesRegex(CaptureError, f"{stage}.*542398533"):
                    source = _D3D11Source(320, 240, True, (3, 7, 640, 480), "screen", output)
                    source.sink.pull.side_effect = error
                    source.read()
                args = graph.add.call_args_list[0].args[1]
                self.assertIn("output_idx=2:", args)
                self.assertIn("offset_x=3:offset_y=7", args)
                self.assertEqual(av.logging.get_level(), level)

    def test_failed_switch_read_does_not_retry_or_reopen_more_than_once(self):
        from backend.media.video.capture.windows import dxgi_capture as dx
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.capture.windows.wgc_capture import CaptureDenied

        desktop = DesktopCapture(CaptureConfig(backend="auto", fps=30))
        desktop._target, desktop.backend = SimpleNamespace(name="screen"), "wgc"
        desktop._target_luid = (0, 1)
        failed = Mock(spec=["read", "close"])
        failed.read.side_effect = TimeoutError("first frame")

        def start(backend):
            desktop.backend = backend
            desktop._source = failed if backend == "dxgi" else Mock(spec=["close"])

        with (
            patch.object(dx, "target_display", return_value=desktop._target),
            patch.object(dx, "_active_luid", return_value=(0, 1)) as owner,
            patch.object(desktop, "_open_backend", side_effect=start) as opened,
        ):
            with self.assertRaisesRegex(TimeoutError, "first frame"):
                desktop.reconfigure(640, 480, 60, backend="dxgi")
            self.assertEqual([c.args[0] for c in opened.call_args_list], ["dxgi", "wgc"])
            self.assertEqual(
                (desktop.config.backend, desktop.backend, desktop.config.fps), ("auto", "wgc", 30)
            )
            failed.close.assert_called_once()
            owner.return_value = (0, 2)
            with self.assertRaises(CaptureDenied):
                desktop.reconfigure(640, 480, 60, backend="dxgi")
            self.assertEqual(desktop.backend, "")
            self.assertEqual(opened.call_count, 2)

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

    def test_native_pointer_visibility_refreshes_on_d3d11_switch_without_redrawing(self):
        from backend.media.frame import PixelFormat
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.cursor import capture
        from backend.media.video.cursor.overlay import CursorOverlay

        desktop = DesktopCapture(CaptureConfig(backend="d3d11"))
        desktop._source = Mock(timings={})
        desktop._draw_mouse = True
        states = iter([0, 1, 0, None, 1])

        def query(ptr):
            flags = next(states)
            if flags is None:
                return False
            ptr._obj.flags = flags
            return True

        with (
            patch.object(capture.user32, "GetCursorInfo", side_effect=query),
            patch.object(capture.user32, "GetIconInfo") as bitmap,
            patch.object(CursorOverlay, "composite") as draw,
        ):
            for backend, visible in (
                ("wgc", False),
                ("d3d11", True),
                ("d3d11", False),
                ("d3d11", None),
                ("d3d11", True),
            ):
                desktop.backend = backend
                frame = Frame(bytes(6), width=2, height=2, pixel_format=PixelFormat.NV12)
                desktop._pending_frame = frame
                self.assertIs(desktop.read(), frame)
                self.assertIs(desktop.cursor_visible, visible)
            bitmap.assert_not_called()
            draw.assert_not_called()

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

    def test_cursor_misses_reuse_only_recent_shape_and_never_override_hidden(self):
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
        from backend.media.video.cursor.capture import CursorError, CursorState

        desktop = DesktopCapture(CaptureConfig(backend="dxgi"))
        desktop.backend = "dxgi"
        desktop.cursor_mode = "remote"
        desktop._source = Mock(reused=True, wait_ms=0.1, copy_ms=0)
        desktop._source.read.side_effect = lambda: Frame(bytes(16), width=2, height=2)
        desktop.cursor = Mock()
        pointer = CursorState(0, 0, 1, 1, image=b"\xff" * 4)
        missing = CursorState(1, 0)
        desktop.cursor.read.side_effect = [
            pointer,
            missing,
            CursorError("temporary"),
            missing,
            pointer,
            CursorState(0, 0, visible=False),
            missing,
            pointer,
            missing,
            missing,
            pointer,
        ]
        original = desktop.read()
        moved = desktop.read()
        self.assertTrue(any(moved.data))
        self.assertNotEqual(original.data, moved.data)
        self.assertEqual(desktop.read().data, moved.data)
        self.assertIsNone(desktop.cursor_visible)
        self.assertFalse(any(desktop.read().data))
        self.assertEqual(desktop.read().data, original.data)
        self.assertFalse(any(desktop.read().data))
        self.assertIs(desktop.cursor_visible, False)
        self.assertFalse(any(desktop.read().data))
        self.assertTrue(any(desktop.read().data))
        desktop.cursor_mode = "local"
        self.assertFalse(any(desktop.read().data))
        desktop.cursor_mode = "remote"
        self.assertFalse(any(desktop.read().data))
        self.assertTrue(any(desktop.read().data))
        desktop.close()
        self.assertIsNone(desktop._last_cursor)
        self.assertIsNone(desktop.cursor_visible)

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

    async def test_worker_failure_resolves_pending_update_and_waiting_receiver(self) -> None:

        release = threading.Event()
        failure = OSError("capture failed")
        errors: list[Exception] = []
        capture = Mock(config=CaptureConfig(), _source=None)

        def open_device() -> None:
            if not release.wait(3):
                raise TimeoutError
            raise failure

        capture.open.side_effect = open_device
        track = DesktopTrack(capture, errors.append)
        picture: CaptureUpdate = {"width": 320, "height": 240, "fps": 30}
        try:
            pending = track.request_update(picture)
            receive = asyncio.create_task(track.recv())
            await asyncio.sleep(0)
            release.set()
            with raises(MediaStreamError):
                await asyncio.wait_for(asyncio.wrap_future(pending), 2)
            with raises(MediaStreamError):
                await asyncio.wait_for(receive, 2)
            late = track.request_update(picture)
            self.assertTrue(late.done())
            self.assertIsInstance(late.exception(), MediaStreamError)
        finally:
            release.set()
            await track.close()
        self.assertEqual(errors, [failure])
        capture.reconfigure.assert_not_called()
        capture.close.assert_called_once_with()

    async def test_stop_does_not_resurrect_a_cancelled_capture_update(self) -> None:

        release = threading.Event()
        capture = Mock(config=CaptureConfig(), _source=None)
        capture.open.side_effect = lambda: release.wait(3)
        failures: list[Exception] = []
        track = DesktopTrack(capture, failures.append)
        try:
            pending = track.request_update({"width": 320, "height": 240, "fps": 30})
            self.assertTrue(pending.cancel())
            track.stop()
            self.assertTrue(pending.cancelled())
        finally:
            release.set()
            await track.close()
        capture.reconfigure.assert_not_called()
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], RuntimeError)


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

    def test_pressure_requires_first_ordered_transitions_and_full_recovery(self) -> None:
        load: PressureEvent = {"kind": "loaded", "at": 14}
        unload: PressureEvent = {"kind": "unloaded", "at": 54, "mb": 64}
        guard: PressureEvent = {"kind": "guard"}
        self.assertTrue(pressure_ok([load, unload], 89))
        self.assertFalse(pressure_ok([load, unload], 88.999))
        self.assertFalse(pressure_ok([unload, load, unload], 89))
        self.assertFalse(pressure_ok([guard, load, unload], 89))
        self.assertFalse(pressure_ok([load, guard, unload], 89))
        self.assertFalse(pressure_ok([{"kind": "loaded"}, load, unload], 89))
        self.assertFalse(pressure_ok([load, {"kind": "unloaded", "mb": 64}, unload], 89))
        self.assertFalse(pressure_ok([load, {**unload, "at": 14}], 89))
        self.assertFalse(pressure_ok([load, {**unload, "mb": 0}, unload], 89))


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
        self.packets = sample_packets("h264")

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

    def _dequeue(self) -> _EncodedFrame:
        item = self.q.get_nowait()
        if item is None:
            self.fail("expected a frame, received end of stream")
        _, encoded = item
        if not isinstance(encoded, _EncodedFrame):
            self.fail("unexpected frame type in decode queue")
        return encoded


class H264Decoder(FfmpegDecoderBase):
    """Exercise the shared subprocess path still used by hardware adapters."""

    name = codec = input_format = "h264"
    ffmpeg_decoder = None
    hardware = False

    @property
    def output_frames(self) -> queue.Queue[Frame]:
        return self._frames

    @property
    def inflight(self) -> int:
        with self._pts_lock:
            return len(self._pending_pts)

    def open_pipe(self, stdin: io.BytesIO) -> None:
        proc = Mock(stdin=stdin)
        proc.poll.return_value = None
        self._proc = proc

    def output_pixel(self) -> Frame:
        return self._build_frame(b"\0\0\0\xff")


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
        first, delta, _ = sample_packets("h264")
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
        packet = sample_packets("h264")[0]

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

    def test_stop_cancels_queued_and_late_changes_and_drains_last_frame(self) -> None:
        reading, release = threading.Event(), threading.Event()
        capture = Mock(config=CaptureConfig(fps=1))
        encoder = Mock()
        encoder.encode.return_value = []
        encoder.flush.return_value = [Packet(data=b"last", pts=0)]
        muxer = Mock(spec=Muxer)
        muxer.write.return_value = 4
        pipeline = VideoPipeline(
            capture,
            Mock(return_value=encoder),
            muxer,
            VideoEncodeConfig(realtime=True),
        )

        def read() -> Frame:
            reading.set()
            if not release.wait(2):
                raise TimeoutError
            return frame()

        capture.read.side_effect = read
        with ThreadPoolExecutor(max_workers=1) as worker:
            finished = worker.submit(pipeline.run, None, 1)
            try:
                self.assertTrue(reading.wait(1))
                with raises(RuntimeError, match="管线正在运行"):
                    pipeline.run(max_frames=1)
                queued = pipeline.request_update({"width": 320, "height": 240, "fps": 30})
                pipeline.stop()
                self.assertTrue(queued.cancelled())
                late = pipeline.request_update({"width": 640, "height": 480, "fps": 60})
                self.assertTrue(late.cancelled())
            finally:
                release.set()
            stats = finished.result(timeout=2)
        self.assertEqual((stats.frames_encoded, stats.frames_dropped), (1, 0))
        self.assertEqual((stats.packets_written, stats.bytes_written), (1, 4))
        capture.reconfigure.assert_not_called()
        capture.close.assert_called_once_with()
        encoder.close.assert_called_once_with()

    def test_capture_eof_cancels_change_requested_inside_the_last_read(self) -> None:
        capture = Mock(config=CaptureConfig(fps=120))
        encoder = Mock()
        encoder.encode.return_value = encoder.flush.return_value = []
        pipeline = VideoPipeline(capture, Mock(return_value=encoder), Mock(spec=Muxer))
        cancelled = threading.Event()

        def read() -> Frame:
            change = pipeline.request_update({"width": 320, "height": 240, "fps": 60})
            change.add_done_callback(lambda done: cancelled.set() if done.cancelled() else None)
            return frame()

        capture.read.side_effect = read
        result = pipeline.run(max_frames=1)
        self.assertTrue(cancelled.is_set())
        self.assertEqual(result.frames_encoded, 1)
        capture.reconfigure.assert_not_called()

    def test_cancelled_update_frees_slot_and_switch_frame_is_delivered_once(self) -> None:
        capture = Mock(config=CaptureConfig(fps=120))
        capture.reconfigure.return_value = frame(7)
        encoder = Mock()
        encoder.encode.return_value = encoder.flush.return_value = []
        pipeline = VideoPipeline(capture, Mock(return_value=encoder), Mock(spec=Muxer))
        skipped = pipeline.request_update({"width": 640, "height": 480, "fps": 60})
        self.assertTrue(skipped.cancel())
        accepted = pipeline.request_update({"width": 64, "height": 48, "fps": 120})
        with raises(queue.Full):
            pipeline.request_update({"width": 640, "height": 480, "fps": 60})
        pipeline.run(max_frames=1)
        self.assertIsNone(accepted.result(timeout=0))
        capture.reconfigure.assert_called_once_with(64, 48, 120)
        capture.read.assert_not_called()
        encoder.encode.assert_called_once()
        self.assertEqual(encoder.encode.call_args.args[0].data, frame(7).data)

    def test_worker_setup_failure_reaches_consumer_and_cancels_change(self) -> None:
        capture = Mock(config=CaptureConfig(fps=float("nan")))
        pipeline = VideoPipeline(capture, Mock(), Mock(spec=Muxer))
        pending = pipeline.request_update({"width": 640, "height": 480, "fps": 30})
        with raises(ValueError, match="采集帧率"):
            pipeline.run(max_frames=1)
        self.assertTrue(pending.cancelled())
        capture.read.assert_not_called()
        capture.close.assert_called_once_with()

    def test_abort_rejects_packets_even_before_the_queue_fills(self) -> None:
        decoder = H264Decoder(StreamInfo(width=1, height=1), VideoEncodeConfig(realtime=True))
        pipe = self.enterContext(io.BytesIO())
        decoder.open_pipe(pipe)
        decoder.abort()
        with raises(DecodeError):
            decoder.decode(Packet(data=b"late", pts=123))
        self.assertEqual(pipe.getvalue(), b"")
        self.assertEqual(decoder.inflight, 0)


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
        packets = sample_packets("h264")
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

    def test_shutdown_resolves_running_decoder_and_queued_changes_even_if_close_fails(self) -> None:
        current, candidate = Mock(), Mock()
        candidate.decode.return_value = []
        current.decode.return_value = [frame()]
        current.close.side_effect = OSError("original close")
        decoder = SwitchableDecoder(current)
        running = decoder.request_switch(lambda: candidate)
        self.assertEqual(len(decoder.decode(sample_packets("h264")[0])), 1)
        self.assertTrue(running.running())
        pending = decoder.request_switch(Mock())
        with raises(OSError, match="original close"):
            decoder.close()
        with raises(DecodeError, match="切换已停止"):
            running.result(timeout=0)
        self.assertTrue(pending.cancelled())
        self.assertTrue(decoder.request_switch(Mock()).cancelled())
        candidate.close.assert_called_once_with()

    def test_failed_candidate_cleanup_keeps_primary_decoder_and_error(self) -> None:
        current, candidate = Mock(), Mock()
        current.decode.return_value = [frame()]
        original = OSError("bad replacement")
        candidate.open.side_effect = original
        candidate.close.side_effect = OSError("bad cleanup")
        decoder = SwitchableDecoder(current)
        self.addCleanup(decoder.close)
        change = decoder.request_switch(lambda: candidate)
        self.assertEqual(len(decoder.decode(sample_packets("h264")[0])), 1)
        self.assertIs(change.exception(timeout=0), original)
        self.assertIs(decoder.current, current)
        self.assertFalse(decoder.switching)

    def test_encoder_shutdown_rejects_late_updates_even_after_a_route_error(self) -> None:
        stream = StreamInfo(width=64, height=48, framerate=30)
        config = VideoEncodeConfig()
        delegate = Mock()
        delegate.close.side_effect = OSError("route cleanup")
        encoder = InprocessEncoder(stream, config, delegate=delegate)
        encoder.open()
        pending = encoder.request_update(stream, config)
        with raises(OSError, match="route cleanup"):
            encoder.close()
        self.assertTrue(pending.cancelled())
        self.assertTrue(encoder.request_update(stream, config).cancelled())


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

    async def test_settings_change_after_sender_exit_fails_without_waiting(self) -> None:

        pipeline = _EncodeAhead(_Sender(_next_encoded_frame=AsyncMock(), _run_rtp=AsyncMock()))
        await pipeline.close()
        with raises(MediaStreamError):
            async with asyncio.timeout(1), pipeline.ordered_update():
                self.fail("closed sender allowed reconfiguration")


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


class _ManualTrack(DesktopTrack):
    def publish(self, item: Frame, *, age: float = 0) -> None:
        with self._lock:
            self._latest = item
            self._captured_at = time.perf_counter() - age
        self.ready.set()

class _Encoder(InprocessEncoder):
    @property
    def active_context(self) -> VideoCodecContext:
        if self._context is None:
            message = "encoder has no active context"
            raise AssertionError(message)
        return self._context

class _VideoPacket(RtpPacket):
    _data: bytes = b"x"

@dataclass
class _EncodedFrame:
    data: bytes
    timestamp: int | None
    _elink_reset: bool = field(default=False, init=False)

    @property
    def reset(self) -> bool:
        return self._elink_reset

@dataclass
class _Receiver:
    _RTCRtpReceiver__active_ssrc: dict[int, None]
    _send_rtcp_pli: AsyncMock
    _RTCRtpReceiver__decoder_queue: DecodeQueue = field(init=False, repr=False)

    @property
    def queue(self) -> DecodeQueue:
        return self._RTCRtpReceiver__decoder_queue

    @property
    def pli(self) -> AsyncMock:
        return self._send_rtcp_pli

def _without_parameter_sets(packet: Packet) -> bytes:
    return b"".join(
        b"\0\0\0\1" + nal for nal in split_annexb(packet.data) if nal[0] & 31 not in {7, 8}
    )

class _PacketSource(Demuxer):
    def __init__(self) -> None:
        super().__init__(io.BytesIO())
        self.index = 0

    def open(self) -> None:
        self._streams = [StreamInfo(width=320, height=240)]
        self._opened = True

class _ReceivePipeline(ReceivePipeline):
    def join_abort(self) -> None:
        worker = self._abort_thread
        if worker is None:
            message = "source termination worker did not start"
            raise AssertionError(message)
        worker.join(2)
        if worker.is_alive():
            message = "source termination worker did not stop"
            raise AssertionError(message)

    @property
    def receiving(self) -> bool:
        worker = self._receiver
        if worker is None:
            message = "receiver worker did not start"
            raise AssertionError(message)
        return worker.is_alive()

    @property
    def packet_capacity(self) -> int:
        return self._packets.maxsize

class _Service(SessionService):
    @property
    def media_stopped(self) -> bool:
        return self.stop_event.is_set()

    def begin_viewer(self) -> None:
        self._begin("viewer")

    def observe_frames(
        self,
        received: list[Frame],
        notifications: list[int],
    ) -> Callable[[Frame], None]:
        self.frame_ready.connect(received.append)
        self._frame_pending.connect(notifications.append)
        return self._frame_sink()

    def replace_sink(self) -> Callable[[Frame], None]:
        self._clear_frames()
        return self._frame_sink()

class _TimedCapture(VideoPipeline):
    def __init__(self, fps: int) -> None:
        capture = Mock(config=CaptureConfig(fps=fps))
        capture.read.side_effect = frame
        super().__init__(capture, Mock(), Mock(spec=Muxer), VideoEncodeConfig(realtime=True))
        self.elapsed = 0.0
        self.captured: list[tuple[Frame, float]] = []

    def _offer(self, item: tuple[Frame, float]) -> None:
        assert isinstance(item[0], Frame)
        assert isinstance(item[1], float)
        self.captured.append(item)

    def advance(self, delay: float) -> bool:
        self.elapsed += delay
        return False

    def collect(self, count: int) -> None:
        with (
            patch("backend.pipeline.video_pipeline.time", wraps=time) as clock,
            patch.object(self._stop_event, "wait", side_effect=self.advance),
        ):
            clock.perf_counter.side_effect = lambda: self.elapsed
            self._capture_loop(None, count)

class _ControlChannel(TcpControlChannel):
    @property
    def messages(self) -> queue.Queue[InputEvent | bytes | None]:
        return self._outbox

class FileQueueTests(unittest.TestCase):
    def test_full_queue_keeps_the_configured_frame_and_drains_before_eof(self) -> None:
        for drop_oldest, expected in ((True, [0, 2]), (False, [0, 1])):
            with self.subTest(drop_oldest=drop_oldest):
                self.assertEqual(self._encode_while_full(drop_oldest=drop_oldest), expected)

    def _encode_while_full(self, *, drop_oldest: bool) -> list[int]:
        started, dropped = threading.Event(), threading.Event()
        bus = EventBus()
        bus.subscribe(FrameDropped, lambda _event: dropped.set())
        indices = iter(range(3))
        encoded: list[int] = []

        def read() -> Frame:
            index = next(indices)
            if index == 1:
                self.assertTrue(started.wait(timeout=2))
            return frame(index)

        def encode(image: Frame) -> list[Packet]:
            encoded.append(image.data[0])
            started.set()
            self.assertTrue(dropped.wait(timeout=2))
            return []

        config = AppConfig.from_dict({
            "capture": {"fps": 120},
            "pipeline": {"queue_size": 1, "drop_oldest": drop_oldest},
        })
        folder = self.enterContext(TemporaryDirectory())
        config.transport.path = str(Path(folder) / "queue.ts")
        capture = Mock(config=config.capture)
        capture.read.side_effect = read
        registry = Mock()
        encoder = registry.create_encoder.return_value
        encoder.encode.side_effect = encode
        encoder.flush.return_value = []
        with patch("backend.bootstrap.build_capture", return_value=capture):
            runtime = build_send_resources(config, registry, bus)
        self.addCleanup(runtime.close)
        stats = runtime.pipeline.run(max_frames=3)
        counts = stats.frames_captured, stats.frames_dropped, stats.frames_encoded
        self.assertEqual(counts, (3, 1, 2))
        return encoded

class PipelineTimingTests(unittest.TestCase):
    def test_pipeline_skips_held_images_and_labels_the_encoded_grid(self) -> None:
        capture = Mock(config=CaptureConfig(fps=60))
        bus = Mock()
        source = Frame(bytes(4), width=1, height=1, timebase=Timebase.milliseconds(), duration=17)
        capture.read.side_effect = [source.with_data(bytes([i]) * 4) for i in range(6)]
        encoder = Mock()
        encoder.encode.return_value = encoder.flush.return_value = []
        muxer = Mock(spec=Muxer)
        pipeline = VideoPipeline(
            capture,
            Mock(return_value=encoder),
            muxer,
            filters=[FrameRateAdapter(24)],
            queue_size=6,
            bus=bus,
        )
        stats = pipeline.run(max_frames=6)
        frames = [call.args[0] for call in encoder.encode.call_args_list]
        self.assertEqual([item.pts for item in frames], [0, 4500, 7500])
        self.assertEqual([item.duration for item in frames], [1530] * 3)
        self.assertEqual([item.timebase for item in frames], [Timebase.mpegts()] * 3)
        self.assertEqual([item.data[0] for item in frames], [0, 3, 5])
        counts = stats.frames_captured, stats.frames_dropped, stats.frames_encoded
        self.assertEqual(counts, (6, 3, 3))
        events = [call.args[0] for call in bus.publish.call_args_list]
        reasons = [event.reason for event in events if isinstance(event, FrameDropped)]
        self.assertEqual(reasons, ["framerate"] * 3)
        self.assertEqual(muxer.open.call_args.args[0][0].framerate, 24)
        encoder.flush.assert_called_once_with()

    def test_reopened_sender_starts_a_new_grid_and_preserves_previous_totals(self) -> None:
        capture = Mock(config=CaptureConfig(fps=120))
        capture.read.side_effect = [frame(i) for i in (1, 2, 3, 9)]
        encoder = Mock()
        encoder.encode.return_value = encoder.flush.return_value = []
        pipeline = VideoPipeline(
            capture,
            Mock(return_value=encoder),
            Mock(spec=Muxer),
            filters=[FrameRateAdapter(60)],
        )
        first = pipeline.run(max_frames=3)
        second = pipeline.run(max_frames=1)
        self.assertEqual(
            (first.frames_captured, first.frames_encoded, first.frames_dropped),
            (3, 2, 1),
        )
        self.assertEqual(
            (second.frames_captured, second.frames_encoded, second.frames_dropped),
            (1, 1, 0),
        )
        encoded = [call.args[0] for call in encoder.encode.call_args_list]
        self.assertEqual(
            [(item.data[0], item.pts) for item in encoded],
            [(1, 0), (3, 1500), (9, 0)],
        )

    def test_reused_decoder_keeps_empty_and_completed_timing_windows_independent(self) -> None:
        stream = StreamInfo(width=320, height=240)
        decoder = InprocessDecoder(stream)
        with decoder:
            empty_decode, empty_convert = decoder.decode_ms, decoder.convert_ms
        source = Mock(streams=[stream])
        renderer = Mock(spec=["open", "render", "close"])
        pipeline = ReceivePipeline(
            source,
            Mock(return_value=decoder),
            renderer,
            VideoEncodeConfig(realtime=True),
        )
        packets = sample_packets("h264")
        source.read.side_effect = [packets[0], None]
        first = pipeline.run()
        calls, conversions = decoder.decode_ms, decoder.convert_ms
        self.assertIs(first.extra["decode_call_ms"], calls)
        self.assertIs(first.extra["pixel_convert_ms"], conversions)
        source.read.side_effect = [*packets, None]
        second = pipeline.run()
        self.assertFalse(empty_decode or empty_convert)
        self.assertEqual((len(calls), len(conversions)), (2, 1))
        self.assertIs(second.extra["decode_call_ms"], decoder.decode_ms)
        self.assertEqual(len(decoder.convert_ms), len(packets))
        self.assertEqual((first.frames_rendered, second.frames_rendered), (1, len(packets)))

    def test_reopened_receiver_discards_old_backlog_and_late_output(self) -> None:
        source = Mock(streams=[StreamInfo(width=64, height=48)])
        old, new = Mock(), Mock()
        old.decode.side_effect = DecodeError("first stream failed")
        new.flush.return_value = []
        renderer = Mock(spec=["open", "render", "close"])
        pipeline = ReceivePipeline(
            source,
            Mock(side_effect=[old, new]),
            renderer,
            VideoEncodeConfig(realtime=True),
        )
        pipeline.abort_source = Mock()
        source.read.side_effect = [
            Packet(data=b"old", pts=900),
            Packet(data=b"stale", pts=1800),
            None,
        ]
        with raises(DecodeError, match="first stream failed"):
            pipeline.run()
        failed = pipeline.stats

        def decode(packet: Packet) -> list[Frame]:
            old.output_callback(frame(7))
            new.output_callback(frame(2))
            self.assertEqual(packet.data, b"new")
            return []

        source.read.side_effect = [Packet(data=b"new", pts=1500), None]
        new.decode.side_effect = decode
        stats = pipeline.run()
        self.assertEqual(failed.first_pts, 900)
        self.assertEqual((stats.first_pts, stats.last_pts), (1500, 1500))
        self.assertEqual((stats.packets_read, stats.frames_rendered), (1, 1))
        renderer.render.assert_called_once_with(frame(2))
        self.assertEqual(pipeline.abort_source.call_count, 2)

    def test_capture_pacing_and_pts_support_30_60_120_fps(self) -> None:
        for fps in (30, 60, 120):
            pipeline = _TimedCapture(fps)
            pipeline.collect(10)
            frames = [item[0] for item in pipeline.captured]
            self.assertEqual(len(frames), 10)
            self.assertEqual(
                [item.pts for item in frames],
                [round(index * 90000 / fps) for index in range(10)],
            )
            self.assertAlmostEqual(pipeline.elapsed, 9 / fps)
            self.assertEqual(pipeline.queue_size, 1)

    def test_adjacent_motion_coalesces_without_crossing_buttons_or_epochs(self) -> None:
        messages = _ControlChannel().messages

        def move(x: int, mode: str = "normalized", epoch: int = 1) -> InputEvent:
            return InputEvent(
                EventType.MOUSE_MOVE,
                x=x,
                y=x,
                extra={"coordinates": mode, "epoch": epoch},
            )

        messages.put(move(10))
        messages.put(move(20))
        button = InputEvent(EventType.MOUSE_BUTTON, button=1, pressed=True)
        messages.put(button)
        messages.put(move(2, "relative"))
        messages.put(move(3, "relative"))
        command = ControlCommand("input_focus", {"active": False, "epoch": 2})
        release = encode_json(command)
        messages.put(release)
        messages.put(move(30, epoch=2))
        messages.put(move(40, epoch=3))
        result: list[InputEvent | bytes] = []
        for _ in range(messages.qsize()):
            item = messages.get_nowait()
            if not isinstance(item, (InputEvent, bytes)):
                self.fail("unexpected control message in outbox")
            result.append(item)
            messages.task_done()
        self.assertEqual(messages.unfinished_tasks, 0)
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
        ((_, payload),) = FrameDecoder().push(release)
        self.assertEqual(decode_json(payload), command)
        messages.put(move(30000, "relative"))
        messages.put(move(30000, "relative"))
        self.assertEqual(messages.qsize(), 2)

    def test_realtime_decode_feeds_without_waiting_and_assigns_pts_at_output(self) -> None:
        decoder = H264Decoder(StreamInfo(width=1, height=1), VideoEncodeConfig(realtime=True))
        decoder.open_pipe(self.enterContext(io.BytesIO()))
        packet = Packet(data=b"test", pts=900)

        def get(*, block: bool = True, timeout: float | None = None) -> Never:
            self.assertFalse(block, "real-time decode must not wait for output")
            self.assertIsNone(timeout)
            raise queue.Empty

        with patch.object(decoder.output_frames, "get", side_effect=get):
            self.assertEqual(decoder.decode(packet), [])
        output = decoder.output_pixel()
        self.assertEqual(output.pts, 900)
        self.assertGreaterEqual(decoder.output_wait_ms[-1], 0)

    def test_real_decoder_outputs_during_feed_and_file_decode_keeps_every_frame(self) -> None:
        stream = StreamInfo(width=64, height=48, framerate=120, metadata={"pixel_format": "bgra"})
        config = VideoEncodeConfig(preset="ultrafast", gop=30, max_b_frames=0)
        encoder = Libx264Encoder(stream, config)
        packets: list[Packet] = []
        with encoder:
            for index in range(60):
                packets.extend(encoder.encode(frame(index)))
            packets.extend(encoder.flush())
        self.assertEqual(len(packets), 60)

        def output(frames: list[Frame], available: threading.Event, item: Frame) -> None:
            frames.append(item)
            available.set()

        for realtime in (True, False):
            config.realtime = realtime
            decoder = H264Decoder(stream, config)
            frames: list[Frame] = []
            available = threading.Event()
            if realtime:
                callback = partial(output, frames, available)
                decoder.output_callback = callback
            with self.subTest(realtime=realtime), decoder:
                for packet in packets:
                    frames.extend(decoder.decode(packet))
                if realtime:
                    self.assertTrue(available.wait(3), "output must precede stdin EOF")
                    command = decoder.diagnostics()["command"]
                    if not isinstance(command, list):
                        self.fail("decoder did not retain its FFmpeg command")
                    self.assertLess(command.index("-threads"), command.index("-i"))
                    self.assertIn("-probesize", command)
                frames.extend(decoder.flush())
                self.assertEqual([item.pts for item in frames], [item.pts for item in packets])
                self.assertLessEqual(decoder.output_frames.qsize(), 1)

@dataclass
class _Sender:
    _next_encoded_frame: Callable[[None], Coroutine[None, None, int]]
    _run_rtp: Callable[[None], Coroutine[None, None, None]]

    async def next_frame(self) -> int:
        return await self._next_encoded_frame(None)

    async def send(self) -> None:
        await self._run_rtp(None)

class _EncodeAhead(EncodeAhead[None, int]):
    @property
    def pending(self) -> asyncio.Task[int] | None:
        return self._task

@dataclass(eq=False)
class _Transport:
    _send_rtp: Callable[[bytes], Awaitable[None]]
    _elink_pacer: RtpPacer | None = None

    @property
    def send(self) -> Callable[[bytes], Awaitable[None]]:
        return self._send_rtp

    @property
    def pacer(self) -> RtpPacer:
        if self._elink_pacer is None:
            message = "RTP pacer was not installed"
            raise AssertionError(message)
        return self._elink_pacer

if __name__ == "__main__":
    unittest.main()
