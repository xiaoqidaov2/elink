"""Runtime codec validation and format-independent media contracts."""

import io
import struct
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises

from backend.config.schema import VideoEncodeConfig
from backend.errors.codec import CodecNotFoundError
from backend.media.container.mpegts import MpegTsDemuxer, MpegTsMuxer
from backend.media.frame import Frame
from backend.media.packet import Packet
from backend.media.stream import CodecId, StreamInfo
from backend.media.video.codec.framing import VideoFramer
from backend.media.video.codec.probe import (
    PROBE_SAMPLES,
    RecoveryPoint,
    sample_packets,
    available_implementations,
    checked_capabilities,
    codec_options,
    compatible_choices,
    probe_video_codecs,
    public_capabilities,
    verify_backend,
)
from backend.pipeline.receive_pipeline import ReceivePipeline
from backend.registry.codec_registry import CodecRegistry, build_default_registry
import shutil
from ctypes import c_void_p
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, ClassVar, Literal
from unittest.mock import Mock, patch
import av
from backend.bootstrap import build_receive_resources
from backend.config.schema import AppConfig, VideoEncodeConfig
from backend.media.frame import Frame, FrameDomain
from backend.media.packet import Packet, split_annexb
from backend.media.video.codec import d3d11_encoder as bridge
from backend.media.video.codec import probe
from backend.media.video.codec.base import BaseDecoder, FfmpegAmfEncoder, FfmpegEncoderBase, SwitchableDecoder
from backend.media.video.codec.decoding.av1.av1 import Av1Decoder
from backend.media.video.codec.decoding.h265.hevc import HevcDecoder
from backend.media.video.codec.encoding.h264.libx264 import Libx264Encoder
from backend.media.video.codec.framing import VideoFramer, sized_av1_obus
from backend.media.video.codec.inprocess import InprocessDecoder, InprocessEncoder
from backend.media.video.codec.probe import PROBE_SAMPLES, CodecCapabilities, CodecCapability, EncoderProbe, ProbeResult, amf_encoder_route, available_implementations, checked_capabilities, codec_label, codec_options, compatible_choices, probe_video_codecs, public_capabilities, sample_packets, verify_backend
from backend.media.video.codec.recovery import RecoveryPoint


class TextureEncoderTests(unittest.TestCase):
    def test_bridge_requires_matching_codec_and_library(self):
        from backend.media.video.codec import d3d11_encoder as bridge

        with (
            patch.object(bridge.sys, "platform", "win32"),
            patch.object(bridge, "library_path") as library,
        ):
            library.return_value.is_file.return_value = False
            config = VideoEncodeConfig(encoder="h264_nvenc")
            self.assertFalse(bridge.available(config))
            library.return_value.is_file.return_value = True
            self.assertTrue(bridge.available(config))
            config.h264_baseline_31 = True
            self.assertFalse(bridge.available(config))
            config.h264_baseline_31 = False
            for encoder in ("h264_qsv", "h264_amf", "libx264"):
                config.encoder = encoder
                self.assertFalse(bridge.available(config))

    def test_failed_import_requests_readback_once_and_forces_refresh(self):
        from backend.media.frame import FrameDomain
        from backend.media.video.codec.inprocess import InprocessEncoder

        owner = SimpleNamespace(lock=threading.Lock(), failed=threading.Event(), retired=False)
        frame = Frame(b"", width=16, height=16, domain=FrameDomain.D3D11, owner=owner)
        with self.assertRaises(ValueError):
            frame.to_av()
        encoder = InprocessEncoder(
            StreamInfo(width=16, height=16), VideoEncodeConfig(encoder="h264_nvenc")
        )
        with patch(
            "backend.media.video.codec.d3d11_encoder.TextureEncoder",
            side_effect=OSError("device lost"),
        ) as create:
            self.assertFalse(encoder.encode(frame))
            self.assertTrue(owner.failed.is_set())
            self.assertTrue(encoder.force_keyframe)
            self.assertFalse(encoder.encode(frame))
            create.assert_called_once()
            owner.retired = True
            owner.failed.clear()
            self.assertFalse(encoder.encode(frame))
            create.assert_called_once()


def caps(kind, names):
    return {
        "encoders": names if kind == "encoders" else {},
        "decoders": names if kind == "decoders" else {},
    }


def available(codec):
    return {"codec": codec, "state": "available"}


class SelectionTests(unittest.TestCase):
    def test_legacy_and_current_hevc_are_one_software_decoder(self):
        for names in (["hevc_pyav"], ["hevc"], ["hevc_pyav", "hevc"]):
            local = caps("decoders", {name: available("hevc") for name in names})
            self.assertEqual(checked_capabilities(local)["decoders"], {"hevc": available("hevc")})
            choices = compatible_choices(
                caps("encoders", {"libx265": available("hevc")}), local, {"decoder": "hevc_pyav"}
            )
            self.assertEqual([c["decoder"] for c in choices], ["hevc"])
        registry = build_default_registry()
        names = [e.name for codec, e in registry.candidates("decoders") if codec == "hevc"]
        self.assertEqual(names.count("hevc"), 1)
        self.assertNotIn("hevc_pyav", names)
        stream = StreamInfo(codec=CodecId.H265, width=320, height=240)
        decoder = registry.create_decoder("hevc", "hevc_pyav", stream, VideoEncodeConfig())
        self.assertEqual(decoder.name, "hevc")
        self.assertIsNone(verify_backend(decoder))
        with patch("av.CodecContext") as context:
            context.create.side_effect = ValueError("hevc unavailable")
            fallback = build_default_registry()
        entries = [e for codec, e in fallback.candidates("decoders") if e.name == "hevc"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(
            type(entries[0].factory(stream, VideoEncodeConfig())).__name__, "HevcDecoder"
        )

    def test_amf_probe_publishes_only_the_route_that_encodes(self):
        from backend.media.video.codec.probe import EncoderProbe, ProbeResult, _VideoProbe

        config = VideoEncodeConfig(encoder="h264_amf", on_demand_keyframes=True)
        stream = StreamInfo(codec=CodecId.H264, width=320, height=240, framerate=30)
        entry = SimpleNamespace(name="h264_amf", factory=lambda _s, _c, *, route: route)
        adapters = ((1, "AMD A", 0, 10), (2, "AMD B", 0, 20))
        ffmpeg = ProbeResult(encoders={"h264_amf"})
        tested = []
        probe = _VideoProbe("ffmpeg", ffmpeg, adapters, "", None, EncoderProbe())

        def verify(adapter, **kwargs):
            tested.append(adapter)
            return None if adapter == (2, "ffmpeg") else "encoder initialization failed"

        with (
            patch("av.codecs_available", {"h264_amf"}),
            patch("backend.media.video.codec.probe.verify_backend", side_effect=verify),
        ):
            self.assertEqual(
                probe._probe_amf(entry, stream, config), ((2, "ffmpeg"), "")
            )
        self.assertEqual(tested, [(1, "pyav"), (1, "ffmpeg"), (2, "pyav"), (2, "ffmpeg")])
        with (
            patch("backend.media.video.codec.probe.probe_ffmpeg", return_value=ffmpeg),
            patch("backend.media.video.codec.probe.amf_encoder_route", return_value=(2, "ffmpeg")),
        ):
            registry = build_default_registry("ffmpeg")
            encoder = registry.create_encoder("h264", "h264_amf", stream, config)
            self.assertEqual(encoder.diagnostics()["adapter"], 2)
            self.assertEqual(encoder.diagnostics()["implementation"], "ffmpeg")
            self.assertIn("d3d11va=amf_gpu:2", encoder._delegate.device_args())

    def test_ffmpeg_framed_fallback_outputs_current_frame_and_recovers_on_request(self):
        import shutil

        from backend.media.video.codec.base import FfmpegAmfEncoder

        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            self.skipTest("ffmpeg unavailable")

        class TestEncoder(FfmpegAmfEncoder):
            name = ffmpeg_encoder = "libx264"
            codec = "h264"

            def device_args(self):
                return []

            def video_args(self):
                return [
                    "-c:v",
                    "libx264",
                    "-tune",
                    "zerolatency",
                    "-bf",
                    "0",
                    "-g",
                    str(2**31 - 1),
                    "-flush_packets",
                    "1",
                    "-write_index",
                    "0",
                ]

        stream = StreamInfo(codec=CodecId.H264, width=320, height=240, framerate=30)
        encoder = TestEncoder(
            stream, VideoEncodeConfig(ffmpeg_path=ffmpeg, on_demand_keyframes=True), 0
        )
        with patch.object(encoder, "supports_on_demand_keyframes", True, create=True):
            self.assertIsNone(verify_backend(encoder, on_demand_keyframes=True, cross_period=False))

    def test_runtime_implementations_filter_format_kind_and_probe_status(self):
        snapshot = {
            "encoders": {
                "libx264": available("h264"),
                "libx265": available("hevc"),
                "libsvtav1": available("av1"),
                "h264_nvenc": {"codec": "h264", "state": "unavailable"},
            },
            "decoders": {
                "h264": available("h264"),
                "hevc": available("hevc"),
                "av1": available("av1"),
                "av1_cuvid": {"codec": "av1", "state": "pending"},
            },
        }
        for codec, encoder in (("h264", "libx264"), ("hevc", "libx265"), ("av1", "libsvtav1")):
            with self.subTest(codec=codec):
                self.assertEqual(available_implementations(snapshot, "encoders", codec), [encoder])
                self.assertEqual(available_implementations(snapshot, "decoders", codec), [codec])

    def test_software_encoders_produce_only_requested_recovery_points(self):
        import av

        from backend.media.video.codec.inprocess import InprocessEncoder

        for codec, name in (("h264", "libx264"), ("hevc", "libx265"), ("av1", "libsvtav1")):
            with self.subTest(codec=codec):
                if name not in av.codecs_available:
                    self.skipTest(f"{name} unavailable")
                stream = StreamInfo(codec=CodecId(codec), width=320, height=240, framerate=30)
                config = VideoEncodeConfig(codec=codec, encoder=name, on_demand_keyframes=True)
                self.assertIsNone(
                    verify_backend(InprocessEncoder(stream, config), on_demand_keyframes=True)
                )

    def test_inprocess_names_are_valid_and_describe_actual_backend(self):
        from backend.media.video.codec.probe import codec_label

        for codec in PROBE_SAMPLES:
            name = codec + "_pyav"
            expected = codec if codec in ("h264", "hevc") else name
            self.assertEqual(codec_options({"codec": codec, "decoder": name})["decoder"], expected)
            self.assertNotIn("NVIDIA", codec_label(name))

    def test_inprocess_software_decodes_all_formats_with_separate_timing(self):
        from backend.media.video.codec.inprocess import InprocessDecoder

        for codec in PROBE_SAMPLES:
            stream = StreamInfo(codec=CodecId(codec), width=320, height=240)
            adapter = InprocessDecoder(stream, VideoEncodeConfig(realtime=True))
            self.assertIsNone(verify_backend(adapter), codec)
            self.assertEqual(len(adapter.convert_ms), 3)
            self.assertTrue(adapter.decode_ms)
            self.assertIsNone(adapter._context)

    def test_recovery_reuses_context_and_keeps_frame_buffers_alive(self):
        from backend.media.video.codec.inprocess import InprocessDecoder

        for codec in PROBE_SAMPLES:
            decoder = InprocessDecoder(
                StreamInfo(codec=CodecId(codec), width=320, height=240),
                VideoEncodeConfig(realtime=True),
            )
            decoder.open()
            try:
                context = decoder._context
                packet = sample_packets(codec)[0]
                (original,) = decoder.decode(packet)
                pixels = bytes(original.data)
                decoder.reset(packet)
                self.assertIs(decoder._context, context)
                (restored,) = decoder.decode(packet)
                self.assertEqual(bytes(restored.data), pixels)
            finally:
                decoder.close()
            self.assertEqual(bytes(original.data), pixels)

    def test_recovery_reuses_parameters_and_preserves_pts_for_all_formats(self):
        from backend.media.packet import split_annexb
        from backend.media.video.codec.framing import sized_av1_obus

        for codec in PROBE_SAMPLES:
            first, delta, _ = sample_packets(codec)
            recovery = RecoveryPoint()
            self.assertIsNone(self._recover_without_parameters(codec, first))
            recovery.observe(first)
            recovery.observe(delta)
            self.assertIsNone(recovery.recover(delta), codec)
            if codec == "av1":
                data = b"".join(raw for kind, _, raw in sized_av1_obus(first.data) if kind != 1)
            else:
                excluded = (32, 33, 34) if codec == "hevc" else (7, 8)
                data = b"".join(
                    b"\0\0\0\1" + nal
                    for nal in split_annexb(first.data)
                    if ((nal[0] >> 1) & 63 if codec == "hevc" else nal[0] & 31) not in excluded
                )
            key = Packet(data=data, codec=CodecId(codec), pts=9000)
            recovery.observe(key)
            restored = recovery.recover(key)
            self.assertIsNotNone(restored, codec)
            self.assertEqual(restored.pts, 9000)
            self.assertTrue(restored.keyframe)
            from backend.media.video.codec.inprocess import InprocessDecoder

            decoder = InprocessDecoder(
                StreamInfo(codec=CodecId(codec), width=320, height=240),
                VideoEncodeConfig(realtime=True),
            )
            decoder.open()
            try:
                self.assertEqual(len(decoder.decode(restored)), 1, codec)
            finally:
                decoder.close()

    @staticmethod
    def _recover_without_parameters(codec, packet):
        recovery = RecoveryPoint()
        recovery.codec = codec
        return recovery.recover(packet)

    def test_cross_vendor_negotiation_and_explicit_format(self):
        remote = caps(
            "encoders",
            {
                "h264_nvenc": available("h264"),
                "libx265": available("hevc"),
                "hevc_nvenc": {
                    "codec": "hevc",
                    "state": "unavailable",
                    "reason": "missing recovery point",
                },
            },
        )
        remote = public_capabilities(remote)
        local = caps("decoders", {"h264_qsv": available("h264"), "hevc": available("hevc")})
        self.assertEqual(
            compatible_choices(remote, local, {})[0],
            {"codec": "h264", "encoder": "h264_nvenc", "decoder": "h264_qsv"},
        )
        self.assertEqual(
            compatible_choices(remote, local, {"codec": "hevc"})[0]["encoder"], "libx265"
        )
        with self.assertRaises(ValueError):
            compatible_choices(remote, local, {"encoder": "h264_amf"})

    def test_device_modes_filter_each_side_for_every_format(self):
        for codec, software in (("h264", "libx264"), ("hevc", "libx265"), ("av1", "libsvtav1")):
            with self.subTest(codec=codec):
                gpu_encoder = f"{codec}_nvenc"
                gpu_decoder = f"{codec}_cuvid"
                remote = caps(
                    "encoders", {gpu_encoder: available(codec), software: available(codec)}
                )
                local = caps("decoders", {gpu_decoder: available(codec), codec: available(codec)})
                self.assertEqual(
                    compatible_choices(
                        remote,
                        local,
                        {
                            "codec": codec,
                            "encoder_device": "cpu",
                            "decoder_device": "gpu",
                        },
                    ),
                    [{"codec": codec, "encoder": software, "decoder": gpu_decoder}],
                )
                self.assertEqual(
                    compatible_choices(
                        remote,
                        local,
                        {
                            "codec": codec,
                            "encoder_device": "gpu",
                            "decoder_device": "cpu",
                        },
                    ),
                    [{"codec": codec, "encoder": gpu_encoder, "decoder": codec}],
                )
                with self.assertRaises(ValueError):
                    compatible_choices(
                        remote,
                        caps("decoders", {codec: available(codec)}),
                        {"codec": codec, "decoder_device": "gpu"},
                    )

    def test_invalid_options_and_untrusted_capabilities(self):
        for options in (
            {"codec": "vp9"},
            {"encoder": "-i evil"},
            {"decoder": []},
            {"codec": "hevc", "encoder": "libx264"},
            {"encoder_device": "other"},
        ):
            with self.assertRaises(ValueError):
                codec_options(options)
        with self.assertRaises(ValueError):
            checked_capabilities(caps("decoders", {"h264": available("av1")}))
        with self.assertRaises(ValueError):
            checked_capabilities(caps("encoders", {"arbitrary": available("h264")}))

    def test_unavailable_entries_are_not_advertised(self):
        snapshot = caps(
            "encoders",
            {
                "libx264": available("h264"),
                "h264_nvenc": {"codec": "h264", "state": "unavailable", "reason": "driver missing"},
            },
        )
        self.assertEqual(list(public_capabilities(snapshot)["encoders"]), ["libx264"])

    def test_registry_explicit_selection_never_silently_falls_back(self):
        registry = CodecRegistry()
        registry.register_encoder("h264", "libx264", lambda *_: object())
        with self.assertRaises(CodecNotFoundError):
            registry.create_encoder("h264", "h264_nvenc", StreamInfo(), VideoEncodeConfig())

    def test_watchdog_kills_cancelled_probe_and_closes_adapter(self):
        opened, killed = threading.Event(), threading.Event()

        class Process:
            def kill(self):
                killed.set()

        class Adapter:
            codec = "h264"
            _proc = Process()
            closed = False

            def open(self):
                opened.set()
                killed.wait(1)

            def _stderr_text(self):
                return ""

            def decode(self, _):
                return []

            def flush(self):
                return []

            def close(self):
                self.closed = True

        adapter = Adapter()
        self.assertIn("超时", verify_backend(adapter, timeout=0.05))
        self.assertTrue(killed.is_set())
        self.assertTrue(adapter.closed)

    def test_cache_invalidates_for_driver_change_and_manual_refresh(self):
        from backend.media.video.codec import probe

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "ffmpeg"
            path.touch()
            probe._video_cache.clear()
            with (
                patch(
                    "backend.registry.codec_registry.build_default_registry",
                    return_value=CodecRegistry(),
                ) as build,
                patch(
                    "backend.media.video.codec.probe._device_signature",
                    side_effect=[("a",), ("a",), ("b",), ("b",)],
                ),
            ):
                first = probe_video_codecs(str(path))
                self.assertIs(first, probe_video_codecs(str(path)))
                probe_video_codecs(str(path))
                probe_video_codecs(str(path), refresh=True)
                self.assertEqual(build.call_count, 3)
            probe._video_cache.clear()

    def _isolate_probe(
        self,
        ffmpeg: ProbeResult,
        *,
        adapters: tuple[tuple[int, str, int, int], ...] = (),
    ) -> Mock:
        self.enterContext(patch.dict("backend.media.video.codec.probe._video_cache", clear=True))
        self.enterContext(patch.dict("backend.media.video.codec.probe._amf_routes", clear=True))
        self.enterContext(patch.object(probe, "probe_ffmpeg", return_value=ffmpeg))
        self.enterContext(patch.object(probe, "_enumerate_amd", return_value=(adapters, "")))
        signature: Mock = self.enterContext(
            patch.object(probe, "device_signature", return_value=()),
        )
        return signature

    @staticmethod
    def _without_parameters(codec: str, data: bytes) -> bytes:
        if codec == "av1":
            return b"".join(raw for kind, _, raw in sized_av1_obus(data) if kind != 1)
        excluded = (32, 33, 34) if codec == "hevc" else (7, 8)
        return b"".join(
            b"\0\0\0\1" + nal
            for nal in split_annexb(data)
            if ((nal[0] >> 1) & 63 if codec == "hevc" else nal[0] & 31) not in excluded
        )

    def test_cancelled_refresh_preserves_last_complete_result(self) -> None:
        signature = self._isolate_probe(ProbeResult())
        cancel = threading.Event()
        registry = CodecRegistry()
        progress: list[CodecCapabilities] = []

        def available() -> bool:
            cancel.set()
            return True

        with patch("backend.registry.codec_registry.build_default_registry", return_value=registry):
            complete = probe_video_codecs()
            registry.register_encoder("h264", "libx264", Libx264Encoder, available=available)
            partial = probe_video_codecs(refresh=True, cancel=cancel, progress=progress.append)
            self.assertTrue(cancel.is_set())
            self.assertEqual(partial, {"encoders": {}, "decoders": {}})
            self.assertFalse(progress)
            self.assertIs(probe_video_codecs(), complete)
            signature.reset_mock()
            cancelled = probe_video_codecs(cancel=cancel)
            signature.assert_not_called()
            self.assertIsNot(cancelled, complete)
            self.assertEqual(cancelled, {"encoders": {}, "decoders": {}})

    def test_refresh_replaces_only_the_requested_keyframe_mode(self) -> None:
        self._isolate_probe(ProbeResult())
        with patch(
            "backend.registry.codec_registry.build_default_registry",
            return_value=CodecRegistry(),
        ):
            normal = probe_video_codecs()
            requested = probe_video_codecs(on_demand_keyframes=True)
            self.assertIsNot(requested, normal)
            self.assertIs(probe_video_codecs(), normal)
            refreshed = probe_video_codecs(refresh=True)
            self.assertIsNot(refreshed, normal)
            self.assertIs(probe_video_codecs(on_demand_keyframes=True), requested)
            self.assertIs(probe_video_codecs(), refreshed)


class FramingTests(unittest.TestCase):
    def test_all_samples_have_three_correct_keyframed_packets(self):
        for codec in PROBE_SAMPLES:
            packets = sample_packets(codec)
            self.assertEqual(len(packets), 3, codec)
            self.assertTrue(packets[0].keyframe, codec)
            self.assertFalse(packets[1].keyframe, codec)

    def test_every_byte_boundary_and_eof(self):
        for codec in PROBE_SAMPLES:
            packets = sample_packets(codec)
            if codec == "av1":
                data = struct.pack(
                    "<4sHH4sHHIIII", b"DKIF", 0, 32, b"AV01", 320, 240, 30, 1, 3, 0
                ) + b"".join(struct.pack("<IQ", p.size, i) + p.data for i, p in enumerate(packets))
            else:
                data = b"".join(p.data for p in packets)
            for step in (1, 3, 13, len(data)):
                framer = VideoFramer(codec)
                output = []
                for offset in range(0, len(data), step):
                    output.extend(framer.push(data[offset : offset + step]))
                output.extend(framer.flush())
                self.assertEqual(output, [p.data for p in packets], (codec, step))

    def test_ivf_rejects_invalid_or_truncated_frames(self):
        framer = VideoFramer("av1")
        with self.assertRaises(ValueError):
            framer.push(bytes(32))
        framer = VideoFramer("av1")
        data = struct.pack("<4sHH4sHHIIII", b"DKIF", 0, 32, b"AV01", 320, 240, 30, 1, 1, 0)
        framer.push(data + struct.pack("<IQ", 10, 0) + b"x")
        with self.assertRaises(ValueError):
            framer.flush()

    def test_ts_preserves_three_formats_metadata_payload_and_random_access(self):
        for codec in PROBE_SAMPLES:
            packets = sample_packets(codec)
            stream = StreamInfo(codec=CodecId(codec), width=320, height=240, framerate=120)
            sink = io.BytesIO()
            muxer = MpegTsMuxer(sink)
            muxer.open([stream])
            for packet in packets:
                muxer.write(packet)
            demuxer = MpegTsDemuxer(io.BytesIO(sink.getvalue()))
            demuxer.open()
            restored = []
            while (packet := demuxer.read()) is not None:
                restored.append(packet)
            self.assertEqual(
                [(p.data, p.pts, p.codec, p.keyframe) for p in restored],
                [(p.data, p.pts, p.codec, p.keyframe) for p in packets],
            )
            actual = demuxer.streams[0]
            self.assertEqual((actual.width, actual.height, actual.framerate), (320, 240, 120))

    def test_receive_pipeline_uses_av1_description_without_sps(self):
        stream = StreamInfo(codec=CodecId.AV1, width=320, height=240, framerate=120)

        class Demux:
            streams = [stream]

        class Decoder:
            name = "av1"

            def open(self):
                self.opened = True

        decoder = Decoder()
        pipeline = ReceivePipeline(
            Demux(), lambda *_: decoder, None, VideoEncodeConfig(codec="av1")
        )
        self.assertIs(pipeline._open_decoder(sample_packets("av1")), decoder)
        self.assertTrue(decoder.opened)

    def test_file_receive_selects_decoder_using_the_actual_stream_format(self):
        from backend.bootstrap import build_receive_resources
        from backend.config.schema import AppConfig

        snapshot = caps("decoders", {"av1": available("av1")})
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "sample.ts"
            path.touch()
            config = AppConfig(mode="receive")
            config.transport.path = str(path)
            registry = CodecRegistry()
            registry.register_decoder("av1", "av1", lambda stream, _: stream)
            with patch("backend.bootstrap.probe_video_codecs", return_value=snapshot):
                runtime = build_receive_resources(config, registry)
                try:
                    stream = StreamInfo(codec=CodecId.AV1, width=320, height=240)
                    self.assertIs(
                        runtime.get("pipeline").decoder_factory(stream, config.encode), stream
                    )
                finally:
                    runtime.close()


class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.capabilities = probe_video_codecs()
        cls.registry = build_default_registry()
        print(
            "Runtime verified:",
            {
                kind: [n for n, v in items.items() if v["state"] == "available"]
                for kind, items in cls.capabilities.items()
            },
            flush=True,
        )

    def test_real_decoder_samples_independent_of_local_encoders(self):
        for codec in PROBE_SAMPLES:
            name = codec
            item = self.capabilities["decoders"].get(name, {})
            self.assertEqual(item.get("state"), "available", item.get("reason"))

    def test_automatic_choices_prioritize_measured_inprocess_latency(self):
        for codec in PROBE_SAMPLES:
            measured = {
                name: item["latency_ms"]
                for name, item in self.capabilities["decoders"].items()
                if item["codec"] == codec and item["state"] == "available" and "latency_ms" in item
            }
            choices = [
                name
                for name, item in self.capabilities["decoders"].items()
                if item["codec"] == codec and item["state"] == "available"
            ]
            self.assertTrue(measured, codec)
            self.assertEqual(choices[0], min(measured, key=measured.get))

    def test_real_available_encoders_produce_decodable_ts(self):
        for name, item in self.capabilities["encoders"].items():
            if item["state"] != "available":
                continue
            codec = item["codec"]
            stream = StreamInfo(codec=CodecId(codec), width=320, height=240, framerate=120)
            config = VideoEncodeConfig(
                codec=codec, encoder=name, preset="ultrafast", realtime=False, gop=4
            )
            encoder = self.registry.create_encoder(codec, name, stream, config)
            packets = []
            encoder.open()
            try:
                for index in range(12):
                    packets.extend(
                        encoder.encode(
                            Frame(
                                data=bytes([index * 8, 32, 200, 255]) * (320 * 240),
                                width=320,
                                height=240,
                                pts=index * 750,
                            )
                        )
                    )
                packets.extend(encoder.flush())
            finally:
                encoder.close()
            self.assertEqual(len(packets), 12, name)
            self.assertEqual([p.pts for p in packets], [index * 750 for index in range(12)], name)
            sink = io.BytesIO()
            muxer = MpegTsMuxer(sink)
            muxer.open([stream])
            for packet in packets:
                muxer.write(packet)
            demuxer = MpegTsDemuxer(io.BytesIO(sink.getvalue()))
            decoder = self.registry.create_decoder(codec, codec, stream, config)
            frames = []
            decoder.open()
            try:
                demuxer.open()
                while (packet := demuxer.read()) is not None:
                    frames.extend(decoder.decode(packet))
                frames.extend(decoder.flush())
            finally:
                decoder.close()
            self.assertEqual(len(frames), 12, name)
            self.assertEqual([f.pts for f in frames], [index * 750 for index in range(12)], name)


class LiveSelectionTests(unittest.TestCase):
    def test_mobile_h264_bitstream_uses_constrained_baseline_level_31(self):
        from backend.media.video.codec.inprocess import InprocessEncoder

        stream = StreamInfo(width=1280, height=720, framerate=30)
        config = VideoEncodeConfig(
            encoder="libx264", realtime=True, on_demand_keyframes=True, h264_baseline_31=True
        )
        encoder = InprocessEncoder(stream, config)
        encoder.open()
        try:
            frame = Frame(data=bytes(1280 * 720 * 4), width=1280, height=720)
            data = encoder.encode(frame)[0].data
            index = data.index(b"\x00\x00\x01\x67") + 4
            profile, constraints, level = data[index : index + 3]
            self.assertEqual((profile, constraints & 0x40, level), (66, 0x40, 31))
        finally:
            encoder.close()

    def test_same_format_encoder_switch_keeps_monotonic_pts(self):
        from dataclasses import replace

        from backend.config.schema import VideoEncodeConfig
        from backend.media.video.codec.inprocess import InprocessEncoder

        stream = StreamInfo(width=320, height=240, framerate=30)
        config = VideoEncodeConfig(encoder="libx264", realtime=True)
        encoder = InprocessEncoder(stream, config)
        encoder.open()
        try:
            frame = Frame(data=bytes((0, 0, 255, 255)) * (320 * 240), width=320, height=240)
            before = encoder.encode(frame)[0]
            future = encoder.request_update(
                stream.copy_with(framerate=120), replace(config, bitrate_kbps=8000)
            )
            after = encoder.encode(frame.with_data(frame.data, pts=3000))[0]
            self.assertIsNone(future.result())
            self.assertTrue(after.keyframe)
            self.assertGreater(after.pts, before.pts)
        finally:
            encoder.close()


@dataclass
class _TextureOwner:
    texture: c_void_p = field(default_factory=c_void_p)
    lock: threading.Lock = field(default_factory=threading.Lock)
    failed: threading.Event = field(default_factory=threading.Event)
    retired: bool = False

class _ObservedDecoder(InprocessDecoder):
    @property
    def context(self) -> av.VideoCodecContext | None:
        return self._context

if __name__ == "__main__":
    unittest.main()
