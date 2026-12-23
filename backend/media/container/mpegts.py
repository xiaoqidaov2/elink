# Copyright (c) 2026 Elink contributors
"""MPEG-TS 封装与解封装.

支持单节目、单路视频、可选 AAC 音频及视频流描述符。
- 封装：``Packet`` -> PES -> 188 字节 TS 包（含 PAT/PMT/PCR）
- 解封装：TS 包 -> PES 重组 -> ``Packet``

TS 层的时间语义固定为 90kHz（``Timebase.mpegts()``），因此 packet 若来自别的
时间基，会在这里显式 rescale，而不是隐式假设。
"""

from __future__ import annotations

import struct
import threading
from collections import deque
from typing import TYPE_CHECKING, Final, NamedTuple

from backend.config.schema import MuxConfig
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.container.demuxer import Demuxer
from backend.media.container.muxer import Muxer
from backend.media.packet import Packet
from backend.media.stream import CodecId, MediaType, StreamInfo
from backend.media.timebase import TIMEBASE_90K
from backend.media.video.codec.framing import MAX_UNIT

if TYPE_CHECKING:
    from collections.abc import Sequence
    from typing import BinaryIO

logger = get_logger(__name__)

TS_PACKET_SIZE = 188
SYNC_BYTE = 0x47
NULL_PID = 0x1FFF

PAT_PID = 0x0000
VIDEO_STREAM_ID = 0xE0

STREAM_TYPE_H264 = 0x1B
STREAM_TYPE_HEVC = 0x24
STREAM_TYPE_AV1 = 0x06

_STREAM_TYPE_OF = {
    CodecId.H264: STREAM_TYPE_H264,
    CodecId.H265: STREAM_TYPE_HEVC,
    CodecId.AV1: STREAM_TYPE_AV1,
    CodecId.AAC: 0x0F,
}
_CODEC_OF_STREAM_TYPE = {value: codec for codec, value in _STREAM_TYPE_OF.items()}

TS_TIMEBASE = TIMEBASE_90K
_PSI_INTERVAL = TS_TIMEBASE.ticks(0.5)
_TS_HEADER_SIZE = 4
_TS_PAYLOAD_SIZE = TS_PACKET_SIZE - _TS_HEADER_SIZE
_ADAPTATION_FLAGS_OFFSET = _TS_HEADER_SIZE + 1
_PES_PREFIX = memoryview(b"\x00\x00\x01")
_PTS_DTS_FLAGS = 0b11
_PES_HEADER_SIZE = 9
_TIMESTAMP_SIZE = 5
_MAX_PES_LENGTH = 0xFFFF
_PAT_HEADER_SIZE = 8
_PMT_HEADER_SIZE = 12
_PROGRAM_ENTRY = struct.Struct(">HH")
_STREAM_ENTRY = struct.Struct(">BHH")
_ENTRY_WITHOUT_INFO: Final = 2
_REGISTRATION_TAG = 0x05
_VIDEO_FORMAT_TAG = 0x80
_VIDEO_FORMAT = struct.Struct(">4sHHf")
_AV1_REGISTRATION = memoryview(b"AV01")
_FORMAT_PREFIX = b"ELNK"


class MpegTsError(ElinkError):
    """Report unsupported streams, invalid tables and failed packet writes."""

    code = ErrorCode.INVALID_STATE


def _build_crc_table() -> list[int]:
    table: list[int] = []
    for index in range(256):
        crc = index << 24
        for _ in range(8):
            polynomial = 0x04C11DB7 if crc & 0x80000000 else 0
            crc = ((crc << 1) ^ polynomial) & 0xFFFFFFFF
        table.append(crc)
    return table


_CRC_TABLE = _build_crc_table()


def crc32_mpeg(data: bytes) -> int:
    """计算 MPEG-2 系统层 CRC32（多项式 0x04C11DB7，初值全 1，不取反）.

    Returns:
        32 位校验值。

    """
    crc = 0xFFFFFFFF
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFFFF) ^ _CRC_TABLE[((crc >> 24) ^ byte) & 0xFF]
    return crc


def _build_section(table_id: int, body: bytes) -> bytes:
    section_length = len(body) + 4
    head = bytes([table_id, 0xB0 | ((section_length >> 8) & 0x0F), section_length & 0xFF])
    data = head + body
    return data + struct.pack(">I", crc32_mpeg(data))


def build_pat(
    transport_stream_id: int = 1,
    program_number: int = 1,
    pmt_pid: int = 0x1000,
) -> bytes:
    """生成单节目的节目关联表.

    Returns:
        包含 CRC 的 PAT 节。

    """
    body = (
        struct.pack(">H", transport_stream_id)
        + b"\xc1\x00\x00"
        + _PROGRAM_ENTRY.pack(program_number, 0xE000 | pmt_pid)
    )
    return _build_section(0x00, body)


def build_pmt(
    program_number: int,
    pcr_pid: int,
    elementary: Sequence[tuple[int, int] | tuple[int, int, bytes]],
    descriptors: bytes = b"",
) -> bytes:
    """生成节目映射表，流自带的描述符优先于默认描述符.

    Returns:
        包含 CRC 的 PMT 节。

    """
    body = bytearray(
        struct.pack(">H3sHH", program_number, b"\xc1\x00\x00", 0xE000 | pcr_pid, 0xF000),
    )
    for entry in elementary:
        if len(entry) == _ENTRY_WITHOUT_INFO:
            stream_type, pid = entry
            info = descriptors
        else:
            stream_type, pid, info = entry
        body.extend(_STREAM_ENTRY.pack(stream_type, 0xE000 | pid, 0xF000 | len(info)))
        body.extend(info)
    return _build_section(0x02, bytes(body))


def _encode_timestamp(value: int, prefix: int) -> bytes:
    ticks = value & 0x1FFFFFFFF
    return bytes([
        (prefix << 4) | (((ticks >> 30) & 0x07) << 1) | 0x01,
        (ticks >> 22) & 0xFF,
        (((ticks >> 15) & 0x7F) << 1) | 0x01,
        (ticks >> 7) & 0xFF,
        ((ticks & 0x7F) << 1) | 0x01,
    ])


def _decode_timestamp(buf: memoryview) -> int:
    return (
        (((buf[0] >> 1) & 0x07) << 30)
        | (buf[1] << 22)
        | (((buf[2] >> 1) & 0x7F) << 15)
        | (buf[3] << 7)
        | ((buf[4] >> 1) & 0x7F)
    )


def _encode_pcr(base: int) -> bytes:
    value = ((base & 0x1FFFFFFFF) << 15) | (0x3F << 9)
    return value.to_bytes(6, "big")


def _adaptation(remaining: int, pcr: int | None, *, random_access: bool) -> bytes:
    flags = (0x10 if pcr is not None else 0) | (0x40 if random_access else 0)
    if not flags and remaining >= _TS_PAYLOAD_SIZE:
        return b""
    options = _encode_pcr(pcr) if pcr is not None else b""
    minimum = 1 + len(options)
    size = max(minimum, _TS_PAYLOAD_SIZE - 1 - remaining)
    return bytes((size, flags)) + options + b"\xff" * (size - minimum)


class MpegTsMuxer(Muxer):
    """MPEG-TS 封装器."""

    format = "mpegts"

    def __init__(self, sink: BinaryIO, config: MuxConfig | None = None) -> None:
        """初始化节目、连续计数器和音视频共用的写锁."""
        super().__init__(sink)
        self.config = config or MuxConfig()
        self._pmt_pid = self.config.pmt_pid
        self._es_pid = 0x0100
        self._stream_type = STREAM_TYPE_H264
        self._continuity: dict[int, int] = {}
        self._bytes_written = 0
        self._last_psi_pts: int | None = None
        self._last_pcr: int | None = None
        self._pcr_interval = TS_TIMEBASE.ticks(self.config.pcr_interval_ms / 1000.0)
        self.audio_stream: StreamInfo | None = None
        self.ready = threading.Event()
        self._write_lock = threading.RLock()

    @property
    def bytes_written(self) -> int:
        """累计成功写出的完整 TS 包的字节数."""
        return self._bytes_written

    def open(self, streams: list[StreamInfo]) -> None:
        """写入节目表，成功后再通知音频侧开始写包.

        Raises:
            MpegTsError: 缺少视频流或编码格式不支持。

        """
        video = next((stream for stream in streams if stream.is_video), None)
        if video is None:
            message = "MPEG-TS 封装需要至少一路视频流"
            raise MpegTsError(message)
        stream_type = _STREAM_TYPE_OF.get(video.codec)
        if stream_type is None:
            message = f"MPEG-TS 暂不支持该编码: {video.codec.value}"
            raise MpegTsError(message, detail=video.codec.value)

        with self._write_lock:
            audio = self.audio_stream or next((s for s in streams if s.codec == CodecId.AAC), None)
            self.streams = [video, audio] if audio else [video]
            self._stream_type = stream_type
            self._last_psi_pts = self._last_pcr = None
            self._write_psi()
            self._opened = True
            self.ready.set()

    def close(self) -> None:
        """等待当前写包结束，撤销就绪信号并刷新输出."""
        with self._write_lock:
            self.ready.clear()
            super().close()

    def write(self, packet: Packet) -> int:
        """串行写入一个音频或视频包.

        Returns:
            该 PES 占用的 TS 字节数，不含周期性节目表。

        """
        with self._write_lock:
            return self._write_packet(packet)

    def _write_packet(self, packet: Packet) -> int:
        if not self._opened:
            message = "封装器尚未打开"
            raise MpegTsError(message)
        audio = packet.codec == CodecId.AAC
        if audio and self.audio_stream is None and len(self.streams) == 1:
            message = "没有协商音频流"
            raise MpegTsError(message)

        pts = packet.rescaled_pts(TS_TIMEBASE) or 0
        dts = packet.rescaled_dts(TS_TIMEBASE)
        if dts is None or dts > pts:
            dts = pts

        pcr = self._schedule_psi_and_pcr(pts, dts, audio=audio)
        pes = self._build_pes(packet.data, pts, dts, 0xC0 if audio else VIDEO_STREAM_ID)
        before = self._bytes_written
        self._packetize(
            self._es_pid + 1 if audio else self._es_pid,
            pes,
            pcr=pcr,
            random_access=packet.keyframe,
        )
        return self._bytes_written - before

    def _schedule_psi_and_pcr(self, pts: int, dts: int, *, audio: bool) -> int | None:
        if self._last_psi_pts is None or pts - self._last_psi_pts >= _PSI_INTERVAL:
            self._write_psi()
            self._last_psi_pts = pts

        if not audio and (self._last_pcr is None or dts - self._last_pcr >= self._pcr_interval):
            self._last_pcr = dts
            return dts
        return None

    def _write_psi(self) -> None:
        pat = build_pat(
            self.config.transport_stream_id,
            self.config.program_number,
            self._pmt_pid,
        )
        elementary = [(self._stream_type, self._es_pid, self._descriptors())]
        if len(self.streams) > 1:
            elementary.append((0x0F, self._es_pid + 1, b""))
        pmt = build_pmt(self.config.program_number, self._es_pid, elementary)
        self._packetize(PAT_PID, b"\x00" + pat)
        self._packetize(self._pmt_pid, b"\x00" + pmt)

    def _descriptors(self) -> bytes:
        stream = self.streams[0]
        payload = _VIDEO_FORMAT.pack(_FORMAT_PREFIX, stream.width, stream.height, stream.framerate)
        return (
            (b"\x05\x04AV01" if stream.codec is CodecId.AV1 else b"")
            + bytes([_VIDEO_FORMAT_TAG, len(payload)])
            + payload
        )

    @staticmethod
    def _build_pes(
        payload: bytes,
        pts: int,
        dts: int,
        stream_id: int = VIDEO_STREAM_ID,
    ) -> bytes:
        if dts != pts:
            flags = 0xC0
            header = _encode_timestamp(pts, 0b0011) + _encode_timestamp(dts, 0b0001)
        else:
            flags = 0x80
            header = _encode_timestamp(pts, 0b0010)

        header_len = len(header)
        payload_len = 3 + header_len + len(payload)
        length_field = 0 if payload_len > _MAX_PES_LENGTH else payload_len
        return (
            b"\x00\x00\x01"
            + bytes([stream_id])
            + struct.pack(">H", length_field)
            + bytes([0x80, flags, header_len])
            + header
            + payload
        )

    def _packetize(
        self,
        pid: int,
        payload: bytes,
        *,
        pcr: int | None = None,
        random_access: bool = False,
    ) -> None:
        offset = 0
        view = memoryview(payload)
        while offset < len(payload):
            first = not offset
            adaptation = _adaptation(
                len(payload) - offset,
                pcr if first else None,
                random_access=first and random_access,
            )
            counter = self._continuity.get(pid, 0)
            header = bytes((
                SYNC_BYTE,
                (0x40 if first else 0x00) | ((pid >> 8) & 0x1F),
                pid & 0xFF,
                (0x30 if adaptation else 0x10) | counter,
            ))
            end = offset + _TS_PAYLOAD_SIZE - len(adaptation)
            self._emit(header + adaptation + view[offset:end])
            self._continuity[pid] = (counter + 1) & 0x0F
            offset = end

    def _emit(self, packet: bytes) -> None:
        # 管道可能短写，每次只重试尚未写出的后缀。
        view = memoryview(packet)
        while True:
            written = self.sink.write(view)
            if written == len(view):
                break
            if not written:
                message = "写入字节流失败（sink 返回 0）"
                raise MpegTsError(message)
            if written < 0 or written > len(view):
                message = "写入字节流失败（sink 返回的字节数无效）"
                raise MpegTsError(message, detail=written)
            view = view[written:]
        self._bytes_written += len(packet)


class _StreamDescriptor(NamedTuple):
    width: int
    height: int
    fps: float
    av1: bool


def _parse_descriptors(info: memoryview) -> _StreamDescriptor:
    width = height = 0
    fps = 0.0
    av1 = False
    at = 0
    while at < len(info):
        if at + 2 > len(info):
            message = "无效流描述头"
            raise MpegTsError(message)
        tag, size = info[at], info[at + 1]
        at += 2
        end = at + size
        if end > len(info):
            message = "无效流描述长度"
            raise MpegTsError(message)
        if tag == _REGISTRATION_TAG and info[at:end] == _AV1_REGISTRATION:
            av1 = True
        elif tag == _VIDEO_FORMAT_TAG and size == _VIDEO_FORMAT.size:
            prefix, w, h, rate = _VIDEO_FORMAT.unpack_from(info, at)
            if prefix == _FORMAT_PREFIX:
                width, height, fps = w, h, rate
        at = end
    return _StreamDescriptor(width, height, fps, av1)


def _psi_section(payload: memoryview, table_id: int, header_size: int) -> memoryview | None:
    if len(payload) <= header_size or payload[0] or payload[1] != table_id:
        return None
    length = ((payload[2] & 0x0F) << 8) | payload[3]
    # The pointer and three-byte section header cancel the four trailing CRC bytes.
    return payload[1:length] if length > header_size else None


class _PendingPes(NamedTuple):
    body: bytearray
    pts: int | None
    dts: int | None
    random_access: bool


def _start_pes(payload: memoryview, *, random_access: bool) -> _PendingPes:
    if len(payload) < _PES_HEADER_SIZE or payload[:3] != _PES_PREFIX:
        return _PendingPes(bytearray(payload), None, None, random_access)
    flags = payload[7] >> 6
    body_start = _PES_HEADER_SIZE + payload[8]
    header = payload[_PES_HEADER_SIZE:body_start]
    pts = _decode_timestamp(header) if flags & 0b10 and len(header) >= _TIMESTAMP_SIZE else None
    dts = (
        _decode_timestamp(header[_TIMESTAMP_SIZE:])
        if flags == _PTS_DTS_FLAGS and len(header) >= 2 * _TIMESTAMP_SIZE
        else None
    )
    return _PendingPes(bytearray(payload[body_start:]), pts, dts, random_access)


class MpegTsDemuxer(Demuxer):
    """MPEG-TS 解封装器（单节目，按 PMT 取第一条可识别视频流）."""

    format = "mpegts"

    #: 一次从 source 读取的字节数
    READ_SIZE = TS_PACKET_SIZE * 256

    def __init__(self, source: BinaryIO) -> None:
        """按 PID 维护已发现的流和正在拼接的 PES."""
        super().__init__(source)
        self._buffer = b""
        self._pmt_pid: int | None = None
        self._elementary: dict[int, StreamInfo] = {}
        self._pending: dict[int, _PendingPes] = {}
        self._queue: deque[Packet] = deque()
        self._eof = False
        self._video_pid: int | None = None

    def open(self) -> None:
        """开始解封装；随流读取 PAT/PMT，不预读源数据."""
        if not self._opened:
            self._streams.clear()
            self._elementary.clear()
            self._video_pid = self._pmt_pid = None
            self._eof = False
            self._opened = True

    def close(self) -> None:
        """释放预读包和未完成的 PES，保留已发现的流信息."""
        self._buffer = b""
        self._queue.clear()
        self._pending.clear()
        self._eof = True
        super().close()

    @property
    def video_pid(self) -> int | None:
        """首条可识别视频流的 PID，尚未发现时为 None."""
        return self._video_pid

    def read(self) -> Packet | None:
        """逐包读取，在输入结束时交付各路最后一个 PES.

        Returns:
            下一个媒体包，全部交付完毕后返回 None。

        """
        while not self._queue and not self._eof:
            chunk = self.source.read(self.READ_SIZE)
            if not chunk:
                self._eof = True
                self._buffer = b""
                for pid, pes in self._pending.items():
                    self._enqueue(pid, pes)
                self._pending.clear()
                break
            self._parse_buffer(self._buffer + chunk)
        return self._queue.popleft() if self._queue else None

    def _parse_buffer(self, data: bytes) -> None:
        view = memoryview(data)
        offset = 0
        while len(data) - offset >= TS_PACKET_SIZE:
            if data[offset] != SYNC_BYTE:
                offset = data.find(SYNC_BYTE, offset + 1)
                if offset < 0:
                    self._buffer = b""
                    return
                continue
            self._parse_packet(view[offset : offset + TS_PACKET_SIZE])
            offset += TS_PACKET_SIZE
        self._buffer = data[offset:]

    def _parse_packet(self, packet: memoryview) -> None:
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        if pid == NULL_PID or not packet[3] & 0x10:
            return
        offset = _TS_HEADER_SIZE
        if packet[3] & 0x20:
            offset = _ADAPTATION_FLAGS_OFFSET + packet[_TS_HEADER_SIZE]
        if offset >= TS_PACKET_SIZE:
            return
        payload = packet[offset:]
        if pid == PAT_PID:
            self._parse_pat(payload)
        elif pid == self._pmt_pid:
            self._parse_pmt(payload)
        elif pid in self._elementary:
            if packet[1] & 0x40:
                has_flags = offset > _ADAPTATION_FLAGS_OFFSET
                random_access = has_flags and bool(packet[_ADAPTATION_FLAGS_OFFSET] & 0x40)
                self._handle_pes(pid, payload, random_access=random_access)
            else:
                self._handle_pes(pid, payload)

    def _parse_pat(self, payload: memoryview) -> None:
        section = _psi_section(payload, 0x00, _PAT_HEADER_SIZE)
        if section is None:
            return
        end = len(section) - _PROGRAM_ENTRY.size + 1
        for pos in range(_PAT_HEADER_SIZE, end, _PROGRAM_ENTRY.size):
            program, pid = _PROGRAM_ENTRY.unpack_from(section, pos)
            if program:
                self._pmt_pid = pid & 0x1FFF
                return

    def _parse_pmt(self, payload: memoryview) -> None:
        section = _psi_section(payload, 0x02, _PMT_HEADER_SIZE)
        if section is None:
            return
        pos = _PMT_HEADER_SIZE + (((section[10] & 0x0F) << 8) | section[11])
        while pos + _STREAM_ENTRY.size <= len(section):
            stream_type, pid_field, info_field = _STREAM_ENTRY.unpack_from(section, pos)
            pid = pid_field & 0x1FFF
            pos += _STREAM_ENTRY.size
            end = pos + (info_field & 0x0FFF)
            if end > len(section):
                return
            if pid not in self._elementary:
                self._register_stream(pid, stream_type, section[pos:end])
            pos = end

    def _register_stream(self, pid: int, stream_type: int, info: memoryview) -> None:
        codec = _CODEC_OF_STREAM_TYPE.get(stream_type)
        if codec is None:
            return
        if codec == CodecId.AAC:
            stream = StreamInfo(
                stream_id=len(self._streams),
                media_type=MediaType.AUDIO,
                codec=codec,
                sample_rate=48000,
                channels=2,
                timebase=TS_TIMEBASE,
            )
        else:
            if self._video_pid is not None:
                return
            descriptor = _parse_descriptors(info)
            if stream_type == STREAM_TYPE_AV1 and not descriptor.av1:
                return
            stream = StreamInfo(
                stream_id=len(self._streams),
                media_type=MediaType.VIDEO,
                codec=codec,
                timebase=TS_TIMEBASE,
                width=descriptor.width,
                height=descriptor.height,
                framerate=descriptor.fps,
            )
            self._video_pid = pid
            logger.debug("解封装发现视频流: pid=0x%04X codec=%s", pid, codec.value)
        self._streams.append(stream)
        self._elementary[pid] = stream

    def _handle_pes(
        self,
        pid: int,
        payload: memoryview,
        *,
        random_access: bool | None = None,
    ) -> None:
        # Only the start packet carries the random access indication (including False).
        if random_access is not None:
            previous = self._pending.pop(pid, None)
            if previous is not None:
                self._enqueue(pid, previous)
            self._pending[pid] = _start_pes(payload, random_access=random_access)
            return
        current = self._pending.get(pid)
        if current is None:
            return
        if len(current.body) + len(payload) > MAX_UNIT:
            message = "视频包过大"
            raise MpegTsError(message)
        current.body.extend(payload)

    def _enqueue(self, pid: int, pes: _PendingPes) -> None:
        if not pes.body:
            return
        stream = self._elementary[pid]
        self._queue.append(
            Packet(
                data=bytes(pes.body),
                codec=stream.codec,
                timebase=TS_TIMEBASE,
                pts=pes.pts,
                dts=pes.dts,
                stream_id=stream.stream_id,
                keyframe=pes.random_access,
            ),
        )
