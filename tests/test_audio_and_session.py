"""音频链路、控制通道、会话协商的回归测试。

不依赖 pytest，可直接运行：

    python tests/test_audio_and_session.py
"""

from __future__ import annotations

import array
import math
import shutil
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests._raises import raises

from backend.control_channel import protocol  # noqa: E402
from backend.control_channel.tcp import TcpControlChannel  # noqa: E402
from backend.media.audio.codec.decoding.aac import AacDecoder  # noqa: E402
from backend.media.audio.codec.encoding.aac import AacEncoder  # noqa: E402
from backend.media.audio.filter.gain import GainFilter  # noqa: E402
from backend.media.audio.filter.resampler import Resampler  # noqa: E402
from backend.media.audio.filter.volume import VolumeFilter  # noqa: E402
from backend.media.audio.processing.agc import AutomaticGainControl  # noqa: E402
from backend.media.audio.processing.noise_suppression import NoiseSuppressor  # noqa: E402
from backend.media.device.display import list_displays  # noqa: E402
from backend.media.device.enumerate import DeviceKind, enumerate_devices  # noqa: E402
from backend.media.frame import Frame  # noqa: E402
from backend.media.stream import CodecId, MediaType, StreamInfo  # noqa: E402
from backend.media.timebase import Timebase  # noqa: E402
from backend.pipeline.audio_pipeline import AudioPipeline  # noqa: E402
from backend.registry.codec_registry import build_default_registry  # noqa: E402
from backend.session.manager import Capabilities, SessionManager  # noqa: E402
from backend.session.state import SessionState, SessionStateMachine  # noqa: E402
import asyncio
import io
import queue
import socket
import struct
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import AsyncMock, Mock, patch
import numpy as np
from aiortc.mediastreams import MediaStreamError
from backend.control_channel.base import ChannelState, ControlEvent
from backend.control_channel.datachannel import DataChannelControlChannel, RtcControlChannel
from backend.control_channel.websocket import WebSocketControlChannel, WebSocketServerChannel
from backend.errors.codec import DecodeError, EncodeError
from backend.errors.network import NetworkError, TransportClosedError
from backend.event.bus import EventBus
from backend.event.events import Event, PipelineStarted
from backend.media.audio.capture.windows.wasapi_capture import WasapiCapture
from backend.media.audio.codec.encoding.flac import FlacEncoder
from backend.media.audio.codec.encoding.libopus import LibOpusEncoder
from backend.media.audio.filter.channel_layout import ChannelLayout, ChannelLayoutConverter
from backend.media.audio.filter.mixer import AudioMixer
from backend.media.audio.filter.sample_format import SampleFormatConverter
from backend.media.audio.playback.windows.wasapi_playback import WasapiPlayback
from backend.media.audio.processing.aec import EchoCanceller
from backend.media.container.mpegts import MpegTsDemuxer, MpegTsMuxer
from backend.media.device.display import DisplayInfo, list_displays, list_x11_displays
from backend.media.device.enumerate import DeviceInfo, DeviceKind, default_device, enumerate_devices
from backend.media.device.hotplug import DeviceAdded, DeviceRemoved, DeviceWatcher
from backend.media.packet import Packet
from backend.pipeline.audio_pipeline import AudioPipeline, AudioPipelineStats, SessionAudio
from backend.session.state import InvalidTransitionError, SessionState, SessionStateMachine
from backend.transport.webrtc.data_channel import DataChannel
from backend.transport.webrtc.media_track import LoopbackTrack

SAMPLE_RATE = 48_000
CHANNELS = 1
FRAME_SAMPLES = 960  # 20ms


def _tone_frame(index: int) -> Frame:
    samples = array.array("h")
    for n in range(FRAME_SAMPLES):
        value = int(4000 * math.sin(2 * math.pi * 440 * (index * FRAME_SAMPLES + n) / SAMPLE_RATE))
        samples.append(value)
    return Frame(
        data=samples.tobytes(),
        timebase=Timebase.microseconds(),
        pts=Timebase.microseconds().ticks(index * FRAME_SAMPLES / SAMPLE_RATE),
        media_type=MediaType.AUDIO,
        sample_rate=SAMPLE_RATE,
        channels=CHANNELS,
        sample_format="s16",
        samples=FRAME_SAMPLES,
    )


def _audio_stream(codec: CodecId) -> StreamInfo:
    return StreamInfo(
        media_type=MediaType.AUDIO,
        codec=codec,
        timebase=Timebase.microseconds(),
        sample_rate=SAMPLE_RATE,
        channels=CHANNELS,
    )


def test_audio_filters() -> None:
    frame = _tone_frame(0)

    half = VolumeFilter(volume=0.5).process(frame)
    original_peak = max(abs(value) for value in array.array("h", frame.data))
    half_peak = max(abs(value) for value in array.array("h", half.data))
    assert half_peak < original_peak, "音量 0.5 应降低峰值"

    quieter = GainFilter(gain_db=-6.0).process(frame)
    quieter_peak = max(abs(value) for value in array.array("h", quieter.data))
    assert quieter_peak < original_peak, "-6dB 应降低电平"

    resampled = Resampler(target_rate=16_000).process(frame)
    assert resampled.sample_rate == 16_000
    assert resampled.samples == int(FRAME_SAMPLES * 16_000 / SAMPLE_RATE)

    suppressed = NoiseSuppressor().process(frame)
    assert len(suppressed.data) == len(frame.data)

    amplified = AutomaticGainControl().process(frame)
    assert len(amplified.data) == len(frame.data)


def test_aac_roundtrip() -> None:
    if not shutil.which("ffmpeg"):
        print("跳过：未安装 ffmpeg")
        return

    stream = _audio_stream(CodecId.AAC)
    encoder = AacEncoder(stream, bitrate_kbps=64)
    encoder.open()
    packets = []
    for index in range(20):
        packets.extend(encoder.encode(_tone_frame(index)))
    packets.extend(encoder.flush())
    encoder.close()

    assert packets, "AAC 编码没有产出任何包"
    assert all(packet.pts is not None for packet in packets)
    pts_values = [packet.pts for packet in packets]
    assert pts_values == sorted(pts_values), "音频 PTS 必须单调递增"

    decoder = AacDecoder(stream)
    decoder.open()
    frames = []
    for packet in packets:
        frames.extend(decoder.decode(packet))
    assert frames, "AAC must start decoding before the input closes"
    frames.extend(decoder.flush())
    decoder.close()

    assert len(frames) >= len(packets) - 2, f"解码帧数异常: {len(frames)} vs {len(packets)}"
    assert frames[0].sample_rate == SAMPLE_RATE
    assert frames[0].sample_format == "s16"


def test_audio_pipeline_with_fake_capture() -> None:
    if not shutil.which("ffmpeg"):
        print("跳过：未安装 ffmpeg")
        return

    class FakeCapture:
        def __init__(self) -> None:
            self.index = 0
            self.closed = False

        def open(self) -> None:
            pass

        def read(self) -> Frame | None:
            if self.index >= 15:
                return None  # 结束信号
            frame = _tone_frame(self.index)
            self.index += 1
            time.sleep(0.002)
            return frame

        def close(self) -> None:
            self.closed = True

    capture = FakeCapture()
    encoder = AacEncoder(_audio_stream(CodecId.AAC), bitrate_kbps=64)
    outputs: list = []

    pipeline = AudioPipeline(
        capture, encoder, sink=lambda packet: outputs.append(packet) or len(packet.data)
    )
    stats = pipeline.run()

    assert stats.frames_captured == 15, f"采集帧数 {stats.frames_captured}"
    assert outputs, "管线没有输出任何音频包"
    assert capture.closed, "管线结束后应关闭采集"


def test_session_negotiation() -> None:
    registry = build_default_registry()
    manager = SessionManager(registry=registry, session_id="test-session")

    remote = Capabilities(codecs=("h264", "hevc"), max_width=1280, max_height=720, max_fps=30)
    negotiated = manager.negotiate(remote, preferred_size=(1920, 1080), preferred_fps=60)

    assert negotiated.width <= 1280 and negotiated.height <= 720
    assert negotiated.fps <= 30
    assert negotiated.encoder in registry.encoder_names(negotiated.codec.value)

    manager.open()
    manager.streaming()
    assert manager.state.state is SessionState.STREAMING
    manager.on_disconnected("网络抖动")
    assert manager.state.state is SessionState.RECONNECTING
    manager.close()
    assert manager.state.state is SessionState.CLOSED


def test_state_machine_rejects_invalid_transition() -> None:
    machine = SessionStateMachine()
    machine.transition(SessionState.CONNECTING)
    try:
        machine.transition(SessionState.STREAMING)  # 必须先 negotiating
    except Exception as exc:
        assert "非法会话状态迁移" in str(exc)
    else:
        raise AssertionError("非法迁移没有被拒绝")


def test_control_channel_over_tcp() -> None:
    port = 17823
    received: list = []
    server = TcpControlChannel("127.0.0.1", port, server_side=True, timeout_s=5)
    accept_thread = threading.Thread(target=server.open, daemon=True)
    accept_thread.start()
    time.sleep(0.3)

    client = TcpControlChannel("127.0.0.1", port, timeout_s=5)
    client.open()
    accept_thread.join(timeout=5)

    server.on_message(lambda message: received.append(message))
    client.send_event(protocol.build_mouse_move(320, 240))
    client.send_command(protocol.ControlCommand(name="clipboard_sync", args={"size": 12}))

    deadline = time.monotonic() + 3
    while len(received) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)

    client.close()
    server.close()

    assert len(received) == 2, f"控制通道收到 {len(received)} 条消息"
    assert isinstance(received[0], protocol.InputEvent)
    assert received[0].x == 320 and received[0].y == 240
    assert isinstance(received[1], protocol.ControlCommand)
    assert received[1].name == "clipboard_sync"


def test_device_enumeration() -> None:
    displays = list_displays()
    assert displays, "至少应枚举出一台显示器"
    assert displays[0].width > 0 and displays[0].height > 0

    devices = enumerate_devices(DeviceKind.DISPLAY)
    assert devices, "设备枚举应包含显示器"
    assert devices[0].kind is DeviceKind.DISPLAY


def test_websocket_channel_roundtrip() -> None:
    """WS 通道必须正确拆出协议帧。

    回归点：早期实现把 WebSocket message 直接当成 JSON 负载，实际内容是
    「8 字节协议帧头 + JSON」，结果一收到消息就解析失败并把连接打死。
    """
    import socket
    import threading

    from backend.control_channel.websocket import (
        WebSocketControlChannel,
        WebSocketServerChannel,
    )

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    received: list = []
    holder: dict = {}

    def serve() -> None:
        conn, _address = listener.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk:
                return
            data += chunk

        key = ""
        for line in data.decode("latin-1").split("\r\n"):
            if line.lower().startswith("sec-websocket-key:"):
                key = line.split(":", 1)[1].strip()

        channel = WebSocketServerChannel()
        channel.on_message(lambda message: received.append(message))
        channel.accept(conn, key, peer="test")
        holder["channel"] = channel

    threading.Thread(target=serve, daemon=True).start()

    client = WebSocketControlChannel("127.0.0.1", port, timeout_s=5)
    client.open()
    client.send_command(protocol.ControlCommand(name="hello", args={"n": 1}))

    deadline = time.monotonic() + 3
    while not received and time.monotonic() < deadline:
        time.sleep(0.02)

    client.close()
    if holder.get("channel") is not None:
        holder["channel"].close()
    listener.close()

    assert received, "服务端没有收到任何控制消息"
    assert isinstance(received[0], protocol.ControlCommand)
    assert received[0].name == "hello"
    assert received[0].args.get("n") == 1


def test_srt_mux_demux_keeps_audio_and_video_streams_separate():
    import io

    from backend.media.container.mpegts import MpegTsDemuxer, MpegTsMuxer
    from backend.media.packet import Packet

    output = io.BytesIO()
    muxer = MpegTsMuxer(output)
    video = StreamInfo(codec=CodecId.H264, width=320, height=240)
    audio = StreamInfo(
        stream_id=1, media_type=MediaType.AUDIO, codec=CodecId.AAC, sample_rate=48000, channels=2
    )
    muxer.open([video, audio])
    for index in range(3):
        muxer.write(Packet(data=b"\0\0\0\1\x65video", pts=index * 3000))
        muxer.write(Packet(data=b"\xff\xf1audio", codec=CodecId.AAC, pts=index * 1800, stream_id=1))
    demuxer = MpegTsDemuxer(io.BytesIO(output.getvalue()))
    demuxer.open()
    packets = []
    while (packet := demuxer.read()) is not None:
        packets.append(packet)
    assert len(packets) == 6
    assert {s.codec for s in demuxer.streams} == {CodecId.H264, CodecId.AAC}
    assert [p.pts for p in packets if p.codec == CodecId.AAC] == [0, 1800, 3600]
    assert all(
        p.stream_id == 1 and p.data == b"\xff\xf1audio" for p in packets if p.codec == CodecId.AAC
    )


def test_playback_volume_scales_samples_and_zero_is_silent():
    import numpy as np

    from backend.media.audio.playback.windows.wasapi_playback import WasapiPlayback

    playback = WasapiPlayback()
    samples = np.ones((4, 2), dtype=np.float32)
    output = np.empty_like(samples)
    for volume in (0.5, 0.0, 1.0):
        playback.volume = volume
        playback.write_samples(samples)
        playback._callback(output, len(output), None, None)
        assert np.all(output == volume)
        assert np.all(samples == 1)


def main() -> int:
    failures = 0
    for name, func in sorted(globals().items()):
        if not name.startswith("test_") or not callable(func):
            continue
        try:
            func()
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {name}: {exc}")
        except Exception as exc:  # 未预期异常也算失败，但要打出来
            failures += 1
            print(f"[ERR ] {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"[ OK ] {name}")
    print(f"\n{failures} failure(s)")
    return 1 if failures else 0


def test_pcm_views_preserve_interleaving_and_source_samples() -> None:
    pcm = struct.pack("<4h", 20_000, -20_000, -1, 0)
    storage = bytearray(2 * len(pcm))
    storage[::2] = pcm
    stereo = Frame(
        data=memoryview(storage)[::2],
        media_type=MediaType.AUDIO,
        sample_rate=SAMPLE_RATE,
        channels=2,
        samples=2,
        sample_format="s16",
    )
    mono = ChannelLayoutConverter(ChannelLayout.MONO).process(stereo)
    assert mono.data == struct.pack("<2h", 0, -1)
    assert (mono.channels, mono.samples) == (1, 2)
    restored = ChannelLayoutConverter(ChannelLayout.STEREO).process(mono)
    assert restored.data == struct.pack("<4h", 0, 0, -1, -1)
    wide = SampleFormatConverter("s32").process(stereo)
    assert SampleFormatConverter("s16").process(wide).data == pcm
    assert VolumeFilter(0.5).process(stereo).data == struct.pack("<4h", 10_000, -10_000, 0, 0)
    assert EchoCanceller(channels=1).process(stereo, stereo.with_data(bytes(8))).data == pcm
    other = stereo.with_data(memoryview(pcm).cast("h"))
    mixed = AudioMixer().mix([stereo, other])
    assert mixed.data == struct.pack("<4h", 32767, -32768, -2, 0)
    assert storage[::2] == pcm

def _assert_aac_timestamps(packets: list[Packet]) -> None:
    previous = None
    for packet in packets:
        pts = packet.pts
        assert pts is not None
        if previous is not None:
            assert previous <= pts, "音频 PTS 必须单调递增"
        previous = pts

def test_reopened_audio_decoder_restarts_sample_clock() -> None:
    decoder = AacDecoder(_audio_stream(CodecId.AAC))
    frame_size = 2 * decoder.samples_per_frame
    for value in (b"a", b"b"):
        data = value * frame_size
        stdout = io.BytesIO(data * 2 + value * 2)
        child = Mock(stdin=io.BytesIO(), stdout=stdout, stderr=io.BytesIO())
        with patch("subprocess.Popen", return_value=child):
            decoder.open()
            try:
                frames = decoder.flush()
                assert decoder.flush() == []
            finally:
                decoder.close()
                decoder.close()
        assert [item.pts for item in frames] == [0, 21333, 42667]
        assert [item.duration for item in frames] == [21333, 21334, 21]
        assert [item.data for item in frames] == [data, data, value * 2]
        child.wait.assert_called_once()
        assert child.stdin.closed
        assert child.stdout.closed
        assert child.stderr.closed

def test_audio_decoder_rejects_incomplete_stereo_sample() -> None:
    stream = _audio_stream(CodecId.AAC)
    stream.channels = 2
    decoder = AacDecoder(stream)
    child = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(b"ab"), stderr=io.BytesIO())
    with patch("subprocess.Popen", return_value=child), closing(decoder):
        decoder.open()
        with raises(DecodeError, match="PCM 采样不完整: 2 字节"):
            decoder.flush()

def test_audio_encoder_rejects_partial_length_delimited_packets_at_eof() -> None:
    aac = AacEncoder(_audio_stream(CodecId.AAC))
    opus = LibOpusEncoder(_audio_stream(CodecId.OPUS))
    adts = b"\xff\xf1\x4c\x80\x01\x3f\xfc"  # Declares nine bytes, only eight arrive.
    ogg = b"OggS" + bytes(22) + b"\x01\x04abc"
    for encoder, tail in ((aac, adts + b"a"), (opus, ogg)):
        child = Mock(stdin=io.BytesIO(), stdout=io.BytesIO(tail), stderr=io.BytesIO())
        with patch("subprocess.Popen", return_value=child), closing(encoder):
            encoder.open()
            with raises(EncodeError, match=rf"编码输出不完整: {len(tail)} 字节"):
                encoder.flush()

@unittest.skipUnless(shutil.which("ffmpeg"), "未安装 ffmpeg")
def test_flac_final_block_preserves_the_actual_sample_clock() -> None:
    encoder = FlacEncoder(_audio_stream(CodecId.FLAC))
    with closing(encoder):
        encoder.open()
        packets = [packet for index in range(5) for packet in encoder.encode(_tone_frame(index))]
        packets.extend(encoder.flush())
        assert encoder.flush() == []
    assert packets[0].pts == 0
    assert all(packet.data.startswith(b"\xff\xf8") for packet in packets)
    assert sum(packet.duration or 0 for packet in packets) == 100_000

def test_capture_owns_device_on_one_thread_and_reopens_after_stop() -> None:
    capture, encoder = Mock(), Mock()
    encoder.encode.return_value = []
    encoder.flush.return_value = []
    bus = EventBus()
    pipeline = AudioPipeline(capture, encoder, bus=bus)
    unsubscribe = bus.subscribe(PipelineStarted, lambda _event: pipeline.stop())
    pipeline.run(max_frames=1)
    unsubscribe()
    capture.open.assert_not_called()
    encoder.open.assert_not_called()
    owners: list[threading.Thread] = []

    def record_owner() -> None:
        owners.append(threading.current_thread())

    def read() -> Frame:
        record_owner()
        return _tone_frame(0)

    capture.open.side_effect = capture.close.side_effect = record_owner
    capture.read.side_effect = read
    results: list[AudioPipelineStats] = []
    for count in (1, 2):
        owners.clear()
        results.append(pipeline.run(max_frames=count))
        opened, *readers, closed = owners
        assert readers == [opened] * count
        assert opened is closed
        assert not opened.is_alive()
    assert [(run.frames_captured, run.frames_encoded) for run in results] == [(1, 1), (2, 2)]
    assert encoder.encode.call_count == 3

def test_audio_capture_open_failure_aborts_before_encoder_start() -> None:
    capture, encoder = Mock(), Mock()
    failure = OSError("capture open")
    capture.open.side_effect = failure
    capture.close.side_effect = RuntimeError("capture cleanup")
    with raises(OSError, match="capture open") as caught:
        AudioPipeline(capture, encoder).run()
    assert caught.value is failure
    assert "capture cleanup" in " ".join(failure.__notes__)
    capture.close.assert_called_once_with()
    encoder.open.assert_not_called()

def test_audio_start_failure_releases_both_resources() -> None:
    capture, encoder = Mock(), Mock()
    encoder.open.side_effect = OSError("encoder start")
    with raises(OSError, match="encoder start"):
        AudioPipeline(capture, encoder).run()
    capture.close.assert_called_once_with()
    encoder.close.assert_called_once_with()
    capture.read.assert_not_called()

def test_audio_open_error_survives_a_failed_cleanup() -> None:
    capture, encoder = Mock(), Mock()
    original = OSError("audio open")
    encoder.open.side_effect = original
    encoder.close.side_effect = RuntimeError("audio cleanup")
    with raises(OSError, match="audio open") as caught:
        AudioPipeline(capture, encoder).run()
    assert caught.value is original
    assert "audio cleanup" in " ".join(original.__notes__)
    capture.close.assert_called_once_with()
    encoder.close.assert_called_once_with()

def test_audio_encode_failure_releases_a_backpressured_producer() -> None:
    capture, encoder = Mock(), Mock()
    third_read = threading.Event()
    workers: set[threading.Thread] = set()
    frame = _tone_frame(0)
    reads = 0

    def read() -> Frame:
        nonlocal reads
        workers.add(threading.current_thread())
        reads += 1
        if reads == 3:
            third_read.set()
        return frame

    def fail(_frame: Frame) -> None:
        assert third_read.wait(2), "第二帧未填满队列"
        message = "encode stopped"
        raise OSError(message)

    capture.read.side_effect = read
    encoder.encode.side_effect = fail
    pipeline = AudioPipeline(capture, encoder, queue_size=1)
    with raises(OSError, match="encode stopped"):
        pipeline.run()
    assert len(workers) == 1
    assert not any(worker.is_alive() for worker in workers)
    capture.close.assert_called_once_with()
    encoder.close.assert_called_once_with()
    encoder.flush.assert_not_called()

def test_audio_capture_error_preserves_the_original_failure() -> None:
    capture, encoder = Mock(), Mock()
    failure = OSError("input disconnected")
    capture.read.side_effect = [_tone_frame(0), failure]
    encoder.encode.return_value = []
    with raises(OSError, match="input disconnected") as caught:
        AudioPipeline(capture, encoder).run()
    assert caught.value is failure
    encoder.encode.assert_called_once()
    capture.close.assert_called_once_with()
    encoder.close.assert_called_once_with()

def test_loopback_com_references_are_balanced_even_when_open_fails() -> None:
    module = "backend.media.audio.capture.windows.wasapi_capture"
    with (
        patch(f"{module}.os") as platform,
        patch(f"{module}.ctypes") as api,
        patch(f"{module}.import_module") as load,
    ):
        platform.name = "nt"
        ole = api.windll.ole32
        ole.CoInitializeEx.side_effect = [0, 1, -2147417850, -2147467259]
        load.return_value.default_speaker.return_value = None
        capture = WasapiCapture()
        for expected in (1, 2, 2):
            with closing(capture), raises(RuntimeError, match="没有可用的系统播放设备"):
                capture.open()
            assert ole.CoUninitialize.call_count == expected
        with closing(capture), raises(RuntimeError, match="无法初始化系统音频 COM"):
            capture.open()
        assert ole.CoUninitialize.call_count == 2
        assert load.return_value.default_speaker.call_count == 3

def test_loopback_capture_reopens_with_fresh_pcm_and_rescaled_timestamps() -> None:
    capture = WasapiCapture(sample_rate=1000, frame_ms=2, timebase=Timebase.microseconds())
    stereo = np.array([[1.5, -1.5], [0.5, -0.5]], dtype=np.float32, order="F")
    with patch("backend.media.audio.capture.windows.wasapi_capture.import_module") as load:
        speaker = Mock(id="test-output")
        load.return_value.default_speaker.side_effect = [None, speaker, speaker]
        recorder = load.return_value.get_microphone.return_value.recorder.return_value
        recorder.__enter__.return_value.record.return_value = stereo
        with raises(RuntimeError, match="没有可用的系统播放设备"):
            capture.open()
        for _ in range(2):
            with closing(capture):
                capture.open()
                first, second = capture.read(), capture.read()
                assert (first.pts, second.pts) == (0, 2000)
                assert first.data == struct.pack("<4h", 32767, -32767, 16383, -16383)
                assert (first.channels, first.samples) == (2, 2)
        assert recorder.__exit__.call_count == 2
    np.testing.assert_array_equal(stereo, [[1.5, -1.5], [0.5, -0.5]])

def test_playback_failed_start_can_be_retried_without_a_device_leak() -> None:
    first, second = Mock(), Mock()
    first.start.side_effect = OSError("device busy")
    playback = WasapiPlayback()
    with patch("backend.media.audio.playback.windows.wasapi_playback.import_module") as load:
        load.return_value.OutputStream.side_effect = [first, second]
        with raises(OSError, match="device busy"):
            playback.open()
        first.close.assert_called_once_with()
        playback.open()
        playback.close()
        playback.close()
    second.stop.assert_called_once_with()
    second.close.assert_called_once_with()

def test_playback_cleanup_errors_do_not_hide_device_failure_or_replay_stale_audio() -> None:
    first, second = Mock(), Mock()
    failure = OSError("failed to stop")
    first.stop.side_effect = failure
    first.close.side_effect = RuntimeError("failed to close")
    playback = WasapiPlayback()
    samples = np.ones((4, 2), dtype=np.float32)
    output = np.empty((2, 2), dtype=np.float32)
    with (
        patch("backend.media.audio.playback.windows.wasapi_playback.import_module") as load,
        closing(playback),
    ):
        load.return_value.OutputStream.side_effect = [first, second]
        playback.open()
        callback = load.return_value.OutputStream.call_args.kwargs["callback"]
        playback.write_samples(samples)
        callback(output, len(output), None, None)
        assert np.all(output == 1)
        with raises(OSError, match="failed to stop") as caught:
            playback.close()
        assert caught.value is failure
        assert "failed to close" in " ".join(failure.__notes__)
        playback.open()
        callback = load.return_value.OutputStream.call_args.kwargs["callback"]
        pcm = struct.pack("<2h", 16384, -16384)
        storage = bytearray(2 * len(pcm))
        storage[::2] = pcm
        frame = Frame(data=memoryview(storage)[::2], media_type=MediaType.AUDIO, channels=2)
        assert playback.write(frame)
        callback(output, len(output), None, None)
        np.testing.assert_array_equal(output, [[0.5, -0.5], [0.0, 0.0]])
    first.close.assert_called_once_with()
    second.close.assert_called_once_with()

def test_session_audio_worker_failure_discards_pending_and_late_audio() -> None:
    playback = Mock()
    started, release = threading.Event(), threading.Event()

    def fail_open() -> None:
        started.set()
        if not release.wait(3):
            raise TimeoutError
        message = "device unavailable"
        raise OSError(message)

    playback.open.side_effect = fail_open
    with patch(
        "backend.media.audio.playback.windows.wasapi_playback.WasapiPlayback",
        return_value=playback,
    ):
        session = SessionAudio()
        try:
            assert started.wait(2)
            packet = Packet(data=b"audio", codec=CodecId.AAC)
            session.submit(packet)
            release.set()
            session.worker.join(timeout=2)
            assert not session.worker.is_alive()
            assert session.closed.is_set()
            assert session.failure == "device unavailable"
            session.submit(packet)
            assert session.queue.empty()
        finally:
            release.set()
            session.close()
    playback.close.assert_called_once_with()

def _assert_tcp_messages(received: list[protocol.Message]) -> None:
    assert len(received) == 2, f"控制通道收到 {len(received)} 条消息"
    event, command = received
    assert isinstance(event, protocol.InputEvent)
    assert event.x == 320
    assert event.y == 240
    assert isinstance(command, protocol.ControlCommand)
    assert command.name == "clipboard_sync"

def test_tcp_silent_peer_releases_connection() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(3)
        port = listener.getsockname()[1]
        with TcpControlChannel("127.0.0.1", port, heartbeat_s=0.1) as channel:
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(3)
                assert peer.recv(1) == b"", "无心跳时未关闭连接"
            assert channel.state == ChannelState.FAILED
            assert not channel.wait_connected(0)

def test_async_send_on_own_loop_and_recovery_after_invalid_message() -> None:
    async def exercise() -> None:
        sent: asyncio.Queue[bytes] = asyncio.Queue()
        backend = Mock()
        backend.send = sent.put
        received: list[protocol.Message] = []
        with DataChannelControlChannel(backend) as channel:
            channel.on_message(received.append)
            command = protocol.ControlCommand("sample")
            channel.send_command(command)
            frame = await asyncio.wait_for(sent.get(), timeout=2)
            notify = backend.on.call_args.args[1]
            notify(protocol.encode_frame(protocol.FrameType.JSON, b'{"kind":"input"}'))
            notify(frame[: protocol.HEADER.size])
            notify(frame[protocol.HEADER.size :])
            notify('{"kind":"command","name":"legacy"}')
            assert received == [command, protocol.ControlCommand("legacy")]
            assert channel.stats()["sent_bytes"] == len(frame)

    asyncio.run(exercise())

def test_async_close_cancels_unsent_work_and_rejects_late_messages() -> None:
    async def exercise() -> None:
        backend = Mock(send=AsyncMock())
        channel = DataChannelControlChannel(backend)
        received: list[protocol.Message] = []
        channel.on_message(received.append)
        channel.open()
        receive = backend.on.call_args.args[1]
        command = protocol.ControlCommand("scheduled")
        channel.send_command(command)
        channel.close()
        channel.close()
        receive(protocol.encode_json(command))
        await asyncio.sleep(0)
        backend.send.assert_not_awaited()
        backend.close.assert_called_once_with()
        assert not received
        assert channel.stats()["received_bytes"] == 0

    asyncio.run(exercise())

def test_close_during_a_batch_stops_delivery_and_reopening() -> None:
    backend = DataChannel()
    received: list[protocol.Message] = []
    command = protocol.ControlCommand("end")
    frame = protocol.encode_json(command)
    with DataChannelControlChannel(backend) as channel:

        def receive(message: protocol.Message) -> None:
            received.append(message)
            channel.close()

        channel.on_message(receive)
        backend.notify_open()
        backend.notify_message(frame + frame)
        backend.notify_open()
        backend.notify_message(frame)
        assert backend.ready_state == "closed"
    assert received == [command]

def test_rtc_disconnect_drops_queued_motion_and_blocks_late_open() -> None:
    async def exercise() -> None:
        errors: list[Exception] = []
        received: list[protocol.Message] = []
        channel = RtcControlChannel(asyncio.get_running_loop(), errors.append)
        channel.on_message(received.append)
        control = Mock(label="control", readyState="open", bufferedAmount=0)
        motion = Mock(label="motion", readyState="open", bufferedAmount=0)
        channel.attach(control)
        channel.attach(motion)
        callbacks = {call.args[0]: call.args[1] for call in control.on.call_args_list}
        command = protocol.ControlCommand("sample")
        callbacks["message"](protocol.encode_frame(protocol.FrameType.JSON, b"[]"))
        callbacks["message"](protocol.encode_json(command))
        channel.send_command(command)
        channel.send_event(protocol.build_mouse_move(1, 2))
        assert channel.snapshot()["pending"] == 2
        callbacks["close"]()
        callbacks["open"]()
        callbacks["message"](protocol.encode_json(command))
        await asyncio.sleep(0)
        assert channel.state == ChannelState.CLOSED
        assert received == [command]
        assert not errors
        control.send.assert_not_called()
        motion.send.assert_not_called()
        snapshot = channel.snapshot()
        assert snapshot["pending"] == 0
        assert snapshot["dropped"] == 1
        assert snapshot["tx"] == {"control": 0, "motion": 0}
        channel.close()
        motion.close.assert_called_once_with()

    asyncio.run(exercise())

def test_tcp_close_while_listening_releases_port_and_late_motion() -> None:
    server = TcpControlChannel("127.0.0.1", 0, server_side=True, timeout_s=5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        accepted = pool.submit(server.open)
        try:
            assert server.wait_listening(2)
        finally:
            server.close()
        with raises(TransportClosedError):
            accepted.result(timeout=2)
    assert not server.wait_listening(0)
    assert server.state == ChannelState.CLOSED
    with socket.create_server(("127.0.0.1", server.port)) as listener:
        assert listener.getsockname()[1] == server.port
    motion = Mock()
    with raises(TransportClosedError):
        server.attach_motion(motion)
    motion.close.assert_called_once_with()

def test_loopback_device_failure_wakes_pending_audio_receiver() -> None:
    async def exercise() -> None:
        capture = Mock()
        failure = OSError("device lost")
        errors: list[Exception] = []
        capture.read.side_effect = failure
        with patch(
            "backend.media.audio.capture.windows.wasapi_capture.WasapiCapture",
            return_value=capture,
        ):
            track = LoopbackTrack(errors.append)
            try:
                with raises(MediaStreamError):
                    await asyncio.wait_for(track.recv(), timeout=2)
                assert errors == [failure]
            finally:
                await track.close()
        capture.close.assert_called_once_with()
        assert track.readyState == "ended"

    asyncio.run(exercise())

def test_loopback_delivery_owns_its_interleaved_stereo_samples() -> None:
    async def exercise() -> None:
        expected = struct.pack("<4h", 32767, -32767, 800, -800)
        pcm = bytearray(expected)
        captured = Frame(
            data=memoryview(pcm).cast("h"),
            media_type=MediaType.AUDIO,
            sample_rate=SAMPLE_RATE,
            samples=2,
            channels=2,
            pts=40,
        )
        errors: list[Exception] = []
        release = threading.Event()

        def read() -> Frame:
            if capture.read.call_count > 1 and not release.wait(2):
                raise TimeoutError
            return captured

        with patch("backend.media.audio.capture.windows.wasapi_capture.WasapiCapture") as device:
            capture = device.return_value
            capture.read.side_effect = read
            track = LoopbackTrack(errors.append)
            try:
                audio = await asyncio.wait_for(track.recv(), timeout=2)
                pcm[:] = bytes(len(pcm))
                assert bytes(audio.planes[0]) == expected
                assert (audio.pts, audio.samples, audio.sample_rate) == (40, 2, SAMPLE_RATE)
            finally:
                track.stop()
                release.set()
                await track.close()
            assert not errors

    asyncio.run(exercise())

def test_loopback_stop_discards_full_queue_and_inflight_audio() -> None:
    async def exercise() -> None:
        capture = Mock()
        errors: list[Exception] = []
        loop = asyncio.get_running_loop()
        full = asyncio.Event()
        release = threading.Event()
        readers: set[threading.Thread] = set()
        block = Frame(
            data=bytes(FRAME_SAMPLES * 4),
            media_type=MediaType.AUDIO,
            sample_rate=SAMPLE_RATE,
            channels=2,
            samples=FRAME_SAMPLES,
            sample_format="s16",
        )
        reads = 0

        def read() -> Frame:
            nonlocal reads
            readers.add(threading.current_thread())
            reads += 1
            if reads == 4:
                loop.call_soon_threadsafe(full.set)
                if not release.wait(3):
                    raise TimeoutError
            return block

        capture.read.side_effect = read
        with patch(
            "backend.media.audio.capture.windows.wasapi_capture.WasapiCapture",
            return_value=capture,
        ):
            track = LoopbackTrack(errors.append)
            try:
                await asyncio.wait_for(full.wait(), timeout=2)
                assert track.queue.full()
                track.stop()
            finally:
                release.set()
                await asyncio.wait_for(track.close(), timeout=2)
            with raises(MediaStreamError):
                await asyncio.wait_for(track.recv(), timeout=1)
        assert not errors
        assert not any(reader.is_alive() for reader in readers)
        capture.close.assert_called_once_with()

    asyncio.run(exercise())

def test_device_change_events_survive_a_subscriber_stopping_the_watcher() -> None:
    bus = EventBus()
    observed: list[Event] = []
    done = threading.Event()
    camera = DeviceInfo(DeviceKind.CAMERA, "test-id", "Test camera")
    bus.subscribe(Event, observed.append)

    def removed(_event: Event) -> None:
        watcher.stop()
        done.set()

    bus.subscribe(DeviceRemoved, removed)
    with patch("backend.media.device.hotplug.enumerate_devices", side_effect=[[], [camera], []]):
        watcher = DeviceWatcher([DeviceKind.CAMERA], interval_s=0.01, bus=bus)
        watcher.start()
        try:
            assert done.wait(2), "设备移除后监听线程没有正常退出"
        finally:
            watcher.stop()
    added, gone = observed
    assert isinstance(added, DeviceAdded)
    assert isinstance(gone, DeviceRemoved)
    assert (added.device, added.kind) == (camera.identifier, camera.kind.value)
    assert (gone.device, gone.kind) == (camera.identifier, camera.kind.value)

def test_stopping_watcher_suppresses_remaining_notifications() -> None:
    bus = EventBus()
    observed: list[Event] = []
    changed = Mock()
    done = threading.Event()
    cameras = [DeviceInfo(DeviceKind.CAMERA, name, name) for name in ("one", "two")]

    def stop(event: Event) -> None:
        observed.append(event)
        watcher.stop()
        done.set()

    bus.subscribe(DeviceAdded, stop)
    with patch("backend.media.device.hotplug.enumerate_devices", side_effect=[[], cameras]):
        watcher = DeviceWatcher([DeviceKind.CAMERA], interval_s=0.01, bus=bus, on_changed=changed)
        watcher.start()
        try:
            assert done.wait(2)
        finally:
            watcher.stop()
    assert len(observed) == 1
    changed.assert_not_called()

def test_device_default_uses_one_snapshot_and_display_does_not_probe_audio() -> None:
    camera = DeviceInfo(DeviceKind.CAMERA, "id", "name")
    with patch("backend.media.device.enumerate.enumerate_devices", side_effect=[[camera], []]):
        assert default_device(DeviceKind.CAMERA) is camera
    monitor = DisplayInfo(0, "main", 0, 0, 1920, 1080, primary=True)
    with (
        patch("backend.media.device.enumerate.sys.platform", "win32"),
        patch("backend.media.device.enumerate.list_displays", return_value=[monitor]),
        patch("shutil.which", return_value="ffmpeg"),
        patch("subprocess.run") as probe,
    ):
        assert [d.identifier for d in enumerate_devices(DeviceKind.DISPLAY)] == [monitor.name]
        probe.assert_not_called()
        probe.return_value.stderr = (
            '[dshow] "Camera" (video)\n[dshow] Alternative name "path"\n'
            '[dshow] "Microphone" (audio)\n[dshow] Alternative name "other"\n'
        )
        assert [d.name for d in enumerate_devices(DeviceKind.CAMERA)] == ["Camera"]
        assert [d.name for d in enumerate_devices(DeviceKind.MICROPHONE)] == ["Microphone"]
        assert not enumerate_devices(DeviceKind.SPEAKER)

def test_x11_fallback_closes_display_after_failed_size_query() -> None:
    x11 = Mock()
    x11.XOpenDisplay.return_value = 42
    x11.XDisplayWidth.side_effect = OSError("display lost")
    with (
        patch.dict("os.environ", {"DISPLAY": ":42", "WAYLAND_DISPLAY": ""}),
        patch("shutil.which", side_effect=[None, "xdpyinfo"]),
        patch("ctypes.util.find_library", return_value="X11"),
        patch("ctypes.CDLL", return_value=x11),
        patch("subprocess.run", return_value=Mock(stdout="dimensions: 1280x720 pixels")),
    ):
        displays = list_x11_displays()
    x11.XCloseDisplay.assert_called_once_with(42)
    assert [display.region for display in displays] == [(0, 0, 1280, 720)]

def _websocket_key(conn: socket.socket) -> str:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = conn.recv(4096)
        if not chunk:
            raise EOFError
        data.extend(chunk)
    for line in data.decode("latin-1").split("\r\n"):
        if line.lower().startswith("sec-websocket-key:"):
            return line.split(":", 1)[1].strip()
    key = "Sec-WebSocket-Key"
    raise KeyError(key)

def test_websocket_rejects_remote_plaintext() -> None:
    channel = WebSocketControlChannel("192.0.2.1", 8099)
    with raises(NetworkError, match="TLS"):
        channel.open()

if __name__ == "__main__":
    sys.exit(main())
