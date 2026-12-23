"""契约回归测试：编码器输出 -> MPEG-TS 封装 -> 解封装 -> 解码。

不依赖 pytest，可直接运行：

    python tests/test_mpegts_roundtrip.py

覆盖两个曾真实出现过的缺陷：
1. Annex-B 解析在 EOF 漏交付最后一个 NAL（末帧损坏）；
2. 封装写管道时的短写（TS 被截断）。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.config.schema import MuxConfig, VideoEncodeConfig  # noqa: E402
from backend.media.container.mpegts import MpegTsDemuxer, MpegTsMuxer  # noqa: E402
from backend.media.frame import Frame, PixelFormat  # noqa: E402
from backend.media.stream import CodecId, MediaType, StreamInfo  # noqa: E402
from backend.media.timebase import Timebase  # noqa: E402
from backend.media.video.codec.decoding.h264.h264 import H264Decoder  # noqa: E402
from backend.media.video.codec.encoding.h264.libx264 import Libx264Encoder  # noqa: E402
from backend.media.video.codec.probe import resolve_ffmpeg_path  # noqa: E402
import io
from contextlib import closing
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch
from backend.bootstrap import build_send_resources
from backend.config.schema import AppConfig, MuxConfig, VideoEncodeConfig
from backend.media.container.mpegts import STREAM_TYPE_H264, STREAM_TYPE_HEVC, MpegTsDemuxer, MpegTsMuxer, build_pat, build_pmt
from backend.media.packet import Packet
from backend.media.video.codec.inprocess import InprocessDecoder
from backend.registry.codec_registry import CodecRegistry

WIDTH, HEIGHT, FPS, FRAMES = 320, 240, 30, 30
TIMEBASE = Timebase.mpegts()


def _make_frame(index: int) -> Frame:
    row = bytearray(WIDTH * 4)
    for x in range(WIDTH):
        value = (x + index * 4) % 256
        row[x * 4 : x * 4 + 4] = bytes([value, (value * 2) % 256, (value * 3) % 256, 255])
    return Frame(
        data=bytes(row) * HEIGHT,
        timebase=TIMEBASE,
        pts=TIMEBASE.ticks(index / FPS),
        width=WIDTH,
        height=HEIGHT,
        pixel_format=PixelFormat.BGRA,
    )


def _stream() -> StreamInfo:
    return StreamInfo(
        media_type=MediaType.VIDEO,
        codec=CodecId.H264,
        timebase=TIMEBASE,
        width=WIDTH,
        height=HEIGHT,
        framerate=FPS,
        metadata={"pixel_format": "bgra"},
    )


def _encode() -> list:
    encoder = Libx264Encoder(_stream(), VideoEncodeConfig(bitrate_kbps=1000, gop=15))
    encoder.open()
    packets = []
    for index in range(FRAMES):
        packets.extend(encoder.encode(_make_frame(index)))
    packets.extend(encoder.flush())
    encoder.close()
    return packets


def test_encoder_emits_one_packet_per_frame() -> None:
    packets = _encode()
    assert len(packets) == FRAMES, f"包数 {len(packets)} != 帧数 {FRAMES}"
    assert packets[0].keyframe, "首包应为关键帧"
    assert all(packet.pts is not None for packet in packets)
    pts_values = [packet.pts for packet in packets]
    assert pts_values == sorted(pts_values), "PTS 必须单调递增"


def test_mpegts_roundtrip_is_lossless(tmp_path: Path | None = None) -> None:
    packets = _encode()
    out_dir = Path(tmp_path or Path("out/test"))
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_path = out_dir / "roundtrip.ts"

    with ts_path.open("wb") as sink:
        muxer = MpegTsMuxer(sink, MuxConfig())
        muxer.open([_stream()])
        for packet in packets:
            muxer.write(packet)
        muxer.close()

    with ts_path.open("rb") as source:
        demuxer = MpegTsDemuxer(source)
        demuxer.open()
        read_back = []
        while True:
            packet = demuxer.read()
            if packet is None:
                break
            read_back.append(packet)
        demuxer.close()

    assert len(read_back) == len(packets), f"回读 {len(read_back)} != 写出 {len(packets)}"
    for index, (original, restored) in enumerate(zip(packets, read_back)):
        assert original.data == restored.data, f"第 {index} 个包负载不一致"
        assert original.pts == restored.pts, f"第 {index} 个包 PTS 不一致"


def test_decode_yields_all_frames() -> None:
    packets = _encode()
    decoder = H264Decoder(_stream())
    decoder.open()
    frames = []
    for packet in packets:
        frames.extend(decoder.decode(packet))
    frames.extend(decoder.flush())
    decoder.close()
    assert len(frames) == FRAMES, f"解出 {len(frames)} 帧 != {FRAMES}"
    assert frames[0].width == WIDTH and frames[0].height == HEIGHT


def test_ffmpeg_accepts_our_ts() -> None:
    """让 ffmpeg 独立解码我们封装的 TS，确保没有损坏帧。"""
    ffmpeg = shutil.which(resolve_ffmpeg_path())
    if not ffmpeg:
        print("跳过：未安装 ffmpeg")
        return

    packets = _encode()
    out_dir = Path("out/test")
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_path = out_dir / "verify.ts"
    with ts_path.open("wb") as sink:
        muxer = MpegTsMuxer(sink, MuxConfig())
        muxer.open([_stream()])
        for packet in packets:
            muxer.write(packet)
        muxer.close()

    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "warning", "-i", str(ts_path), "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    assert "corrupt" not in proc.stderr.lower(), proc.stderr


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
        else:
            print(f"[ OK ] {name}")
    print(f"\n{failures} failure(s)")
    return 1 if failures else 0


def test_second_video_pid_is_never_reported_as_the_first_track() -> None:
    def ts_packet(pid: int, payload: bytes) -> bytes:
        padding = 183 - len(payload)
        header = bytes((0x47, 0x40 | (pid >> 8), pid & 255, 0x30, padding))
        return header + bytes(padding) + payload

    streams = [(STREAM_TYPE_H264, 256), (STREAM_TYPE_HEVC, 257)]
    pes = bytes.fromhex("000001e00000800000")
    source = io.BytesIO(
        b"".join((
            ts_packet(0, bytes(1) + build_pat()),
            ts_packet(4096, bytes(1) + build_pmt(1, 256, streams)),
            ts_packet(256, pes + b"first"),
            ts_packet(257, pes + b"second"),
        )),
    )
    with source, MpegTsDemuxer(source) as demuxer:
        first = demuxer.read()
        assert first is not None
        assert first.data == b"first"
        assert first.codec == CodecId.H264
        assert demuxer.read() is None
        assert [item.codec for item in demuxer.streams] == [CodecId.H264]

def test_short_writes_and_partial_reads_preserve_pes_on_reopen() -> None:
    class ShortWriter(io.BytesIO):
        def write(self, data: ReadableBuffer, /) -> int:
            return super().write(memoryview(data)[:31])

    class ShortReader(MpegTsDemuxer):
        READ_SIZE = 113

    payload = b"\x00\x00\x00\x01\x65" + bytes(range(256)) * 2
    with ShortWriter() as sink:
        with MpegTsMuxer(sink) as muxer:
            muxer.open([_stream()])
            muxer.write(Packet(data=payload, pts=4500, dts=3000))
        assert not muxer.ready.is_set()
        demuxer = ShortReader(sink)
        for _ in range(2):
            sink.seek(0)
            with demuxer:
                packet = demuxer.read()
                assert packet is not None
                assert (packet.data, packet.pts, packet.dts) == (payload, 4500, 3000)
                assert demuxer.read() is None

def _write_ts(sink: io.BytesIO | io.BufferedWriter, packets: list[Packet]) -> None:
    with MpegTsMuxer(sink, MuxConfig()) as muxer:
        muxer.open([_stream()])
        for packet in packets:
            muxer.write(packet)

def test_file_sender_honors_the_rate_limit_without_inventing_frames() -> None:
    registry = CodecRegistry()
    registry.register_encoder("h264", "libx264", Libx264Encoder)
    all_pts = [0, 1500, 3000, 4500, 6000, 7500]
    with TemporaryDirectory() as folder:
        path = Path(folder) / "limited.ts"
        for target, expected in ((0, all_pts), (24, [0, 4500, 7500]), (120, all_pts)):
            config = AppConfig.from_dict({
                "mode": "send",
                "capture": {"fps": 60},
                "encode": {"framerate": target},
                "pipeline": {"queue_size": 6},
                "transport": {"path": str(path)},
            })
            capture = Mock(config=config.capture)
            capture.read.side_effect = [_make_frame(i) for i in range(6)]
            with (
                patch("backend.bootstrap.build_capture", return_value=capture),
                closing(build_send_resources(config, registry)) as runtime,
            ):
                stats = runtime.pipeline.run(max_frames=6)
            with path.open("rb") as stream, MpegTsDemuxer(stream) as demuxer:
                actual: list[int | None] = []
                while (packet := demuxer.read()) is not None:
                    actual.append(packet.pts)
            assert actual == expected, (target, actual)
            assert stats.frames_encoded == len(expected)
            assert stats.frames_dropped == 6 - len(expected)

if __name__ == "__main__":
    sys.exit(main())
