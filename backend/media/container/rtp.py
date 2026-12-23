# Copyright (c) 2026 Elink contributors
"""RTP 打包 / 解包（RFC 3550 + RFC 6184 的 H.264 载荷）.

为什么自己实现：WebRTC 的媒体轨道要按 RTP 语义送包（时间戳 = 90kHz 采样时钟、
序号连续、marker 标记 AU 结尾），这些语义正是丢包统计与音视频同步的依据。
用现成库会把这些「契约」藏起来，出问题时无法定位。

分段策略（RFC 6184）：

- 小 NAL：单 NAL 包（类型即原始 NAL 类型）；
- 大 NAL：FU-A 分片，首片带 S 位、末片带 E 位，原始类型放在 FU header 里。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from backend.errors.codec import BitstreamError
from backend.media.packet import Packet, split_annexb
from backend.media.stream import CodecId
from backend.media.timebase import TIMEBASE_90K
from backend.media.video.codec.framing import MAX_UNIT, sized_av1_obus

if TYPE_CHECKING:
    from collections.abc import Iterator

RTP_VERSION = 2
#: 单包载荷上限：1500 MTU - 20 IP - 8 UDP - 12 RTP
MAX_PAYLOAD = 1200

_RTP_HEADER = struct.Struct("!BBHII")
_RTP_EXTENSION = struct.Struct("!HH")
_CSRC = struct.Struct("!I")
_LENGTH = struct.Struct("!H")
_H264_FU_HEADER_SIZE = 2
_HEVC_AGGREGATION = 48
_AV1_LEB_CONTINUE = 0x80
_AV1_SINGLE_ELEMENT = 0x10
_SEQUENCE_HALF_RANGE = 0x8000
NAL_FU_A = 28
NAL_STAP_A = 24
_HEVC_FU = 49
_HEVC_HEADER_SIZE = 2
_HEVC_FU_HEADER_SIZE = 3
START_CODE4 = b"\x00\x00\x00\x01"


def _payload_bounds(data: bytes, offset: int, flags: int) -> tuple[int, int]:
    if flags & 0x10:
        if offset + _RTP_EXTENSION.size > len(data):
            message = "RTP 扩展头长度不足"
            raise BitstreamError(message)
        _, words = _RTP_EXTENSION.unpack_from(data, offset)
        offset += _RTP_EXTENSION.size + words * 4
        if offset > len(data):
            message = "RTP 扩展头越界"
            raise BitstreamError(message)
    end = len(data)
    if flags & 0x20:
        if not 0 < data[-1] <= end - offset:
            message = "RTP 填充长度无效"
            raise BitstreamError(message)
        end -= data[-1]
    return offset, end


@dataclass
class RtpPacket:
    """RTP 固定头、可选 CSRC 与媒体载荷."""

    payload_type: int
    sequence: int
    timestamp: int
    ssrc: int
    payload: bytes
    marker: bool = False
    version: int = RTP_VERSION
    padding: bool = False
    extension: bool = False
    csrc: tuple[int, ...] = ()

    def pack(self) -> bytes:
        """按网络字节序编码报文.

        Returns:
            RTP 头、来源列表和载荷组成的字节串。

        """
        first = (
            (self.version << 6)
            | ((1 if self.padding else 0) << 5)
            | ((1 if self.extension else 0) << 4)
            | (len(self.csrc) & 0x0F)
        )
        second = ((1 if self.marker else 0) << 7) | (self.payload_type & 0x7F)
        header = _RTP_HEADER.pack(
            first,
            second,
            self.sequence & 0xFFFF,
            self.timestamp & 0xFFFFFFFF,
            self.ssrc & 0xFFFFFFFF,
        )
        if self.csrc:
            header += b"".join(_CSRC.pack(identifier & 0xFFFFFFFF) for identifier in self.csrc)
        return header + self.payload

    @classmethod
    def unpack(cls, data: bytes) -> RtpPacket:
        """拆分 RTP 头并跳过可选的扩展及填充.

        Returns:
            含原始媒体载荷的报文。

        Raises:
            BitstreamError: 版本不支持或报文字段长度无效。

        """
        if len(data) < _RTP_HEADER.size:
            message = "RTP 包长度不足"
            raise BitstreamError(message, detail=str(len(data)))
        first, second, sequence, timestamp, ssrc = _RTP_HEADER.unpack_from(data)
        version = first >> 6
        if version != RTP_VERSION:
            message = f"不支持的 RTP 版本: {version}"
            raise BitstreamError(message)

        offset = _RTP_HEADER.size + (first & 0x0F) * _CSRC.size
        if offset > len(data):
            message = "RTP CSRC 越界"
            raise BitstreamError(message)
        csrc = tuple(
            _CSRC.unpack_from(data, pos)[0] for pos in range(_RTP_HEADER.size, offset, _CSRC.size)
        )
        start, end = _payload_bounds(data, offset, first)

        return cls(
            payload_type=second & 0x7F,
            sequence=sequence,
            timestamp=timestamp,
            ssrc=ssrc,
            payload=data[start:end],
            marker=bool(second & 0x80),
            version=version,
            padding=bool(first & 0x20),
            extension=bool(first & 0x10),
            csrc=csrc,
        )

    @property
    def size(self) -> int:
        """报文序列化后的字节数."""
        return _RTP_HEADER.size + len(self.csrc) * _CSRC.size + len(self.payload)


class H264RtpPacketizer:
    """把一个 ``Packet``（一个 AU）切成若干 RTP 包."""

    def __init__(
        self,
        payload_type: int = 96,
        ssrc: int = 0,
        max_payload: int = MAX_PAYLOAD,
    ) -> None:
        """按协商的载荷类型、来源和单包限制初始化序号."""
        self.payload_type = payload_type
        self.ssrc = ssrc
        self.max_payload = max(_H264_FU_HEADER_SIZE, max_payload)
        self._sequence = 0

    @property
    def next_sequence(self) -> int:
        """下一个 RTP 包的 16 位序号."""
        return self._sequence

    def packetize(self, packet: Packet) -> list[RtpPacket]:
        """对一个访问单元进行单 NAL 或 FU-A 打包.

        Returns:
            按序号排列、仅末包带 marker 的 RTP 包。

        Raises:
            BitstreamError: 输入中没有 NAL。

        """
        timestamp = packet.rescaled_pts(TIMEBASE_90K) or 0
        nals = split_annexb(packet.data)
        if not nals:
            message = "Packet 中没有可打包的 NAL"
            raise BitstreamError(message)

        output: list[RtpPacket] = []
        for nal_index, nal in enumerate(nals):
            is_last_nal = nal_index == len(nals) - 1
            if len(nal) <= self.max_payload:
                output.append(self._build(nal, timestamp, marker=is_last_nal))
                continue
            output.extend(self._fragment(nal, timestamp, marker=is_last_nal))
        return output

    def _build(self, payload: bytes, timestamp: int, *, marker: bool) -> RtpPacket:
        packet = RtpPacket(
            payload_type=self.payload_type,
            sequence=self._sequence & 0xFFFF,
            timestamp=timestamp,
            ssrc=self.ssrc,
            payload=payload,
            marker=marker,
        )
        self._sequence = (self._sequence + 1) & 0xFFFF
        return packet

    def _fragment(self, nal: bytes, timestamp: int, *, marker: bool) -> Iterator[RtpPacket]:
        chunk_size = self.max_payload - _H264_FU_HEADER_SIZE
        if not chunk_size:
            message = "FU-A 载荷上限不足"
            raise ValueError(message)
        indicator = (nal[0] & 0x60) | NAL_FU_A
        nal_type = nal[0] & 0x1F
        body = memoryview(nal)[1:]
        for offset in range(0, len(body), chunk_size):
            last = offset + chunk_size >= len(body)
            flags = (0x80 if not offset else 0) | (0x40 if last else 0)
            payload = bytes((indicator, flags | nal_type)) + body[offset : offset + chunk_size]
            yield self._build(payload, timestamp, marker=marker and last)


class H264RtpDepacketizer:
    """把 RTP 包还原成 ``Packet``（以 marker 为 AU 边界）."""

    def __init__(self, payload_type: int = 96) -> None:
        """为协商的载荷类型建立访问单元和分片缓冲区."""
        self.payload_type = payload_type
        self._buffer = bytearray()
        self._fragment: bytearray | None = None

    def push(self, rtp: RtpPacket) -> Packet | None:
        """按传输顺序追加一个 RTP 载荷.

        Returns:
            收到末包时返回完整的访问单元，否则返回 None。

        Raises:
            BitstreamError: 载荷类型不匹配，或聚合包、分片不完整。

        """
        if rtp.payload_type != self.payload_type:
            message = "载荷类型不匹配"
            raise BitstreamError(message, detail=f"{rtp.payload_type} != {self.payload_type}")
        if not rtp.payload:
            return None

        try:
            self._append_payload(rtp)
        except BitstreamError:
            self.reset()
            raise

        if not rtp.marker or not self._buffer:
            return None

        data = bytes(self._buffer)
        self._buffer.clear()
        return Packet(
            data=data,
            codec=CodecId.H264,
            timebase=TIMEBASE_90K,
            pts=rtp.timestamp,
            dts=rtp.timestamp,
        )

    def _append_payload(self, rtp: RtpPacket) -> None:
        payload = rtp.payload
        nal_type = payload[0] & 0x1F
        if nal_type == NAL_FU_A:
            self._push_fu_a(payload)
        elif nal_type == NAL_STAP_A:
            self._push_stap_a(payload)
        else:
            self._buffer.extend(START_CODE4)
            self._buffer.extend(payload)
        if rtp.marker and self._fragment is not None:
            message = "FU-A 分片未结束"
            raise BitstreamError(message)

    def _push_stap_a(self, payload: bytes) -> None:
        view = memoryview(payload)
        offset = 1
        while offset < len(payload):
            if offset + _LENGTH.size > len(payload):
                message = "STAP-A 长度字段不完整"
                raise BitstreamError(message)
            (size,) = _LENGTH.unpack_from(payload, offset)
            offset += _LENGTH.size
            if not size or offset + size > len(payload):
                message = "STAP-A NAL 长度无效"
                raise BitstreamError(message)
            self._buffer.extend(START_CODE4)
            self._buffer.extend(view[offset : offset + size])
            offset += size

    def _push_fu_a(self, payload: bytes) -> None:
        if len(payload) < _H264_FU_HEADER_SIZE:
            message = "FU-A 载荷过短"
            raise BitstreamError(message)
        fu_header = payload[1]
        if fu_header & 0x80:
            self._fragment = bytearray([(payload[0] & 0xE0) | (fu_header & 0x1F)])
        elif self._fragment is None:
            message = "FU-A 分片乱序：收到续片但没有首片"
            raise BitstreamError(message)
        self._fragment.extend(memoryview(payload)[_H264_FU_HEADER_SIZE:])
        if fu_header & 0x40:
            self._buffer.extend(START_CODE4)
            self._buffer.extend(self._fragment)
            self._fragment = None

    def reset(self) -> None:
        """丢弃未交付的访问单元和分片."""
        self._buffer.clear()
        self._fragment = None


def packetize_video(codec: str, data: bytes, limit: int = MAX_PAYLOAD) -> Iterator[bytes]:
    """Packetize HEVC without DONL, or AV1 with one OBU element per packet.

    Yields:
        The RTP payloads for one access unit in transmission order.

    """
    if codec == "hevc":
        yield from _packetize_hevc(data, limit)
    else:
        yield from _packetize_av1(data, limit)


def _packetize_hevc(data: bytes, limit: int) -> Iterator[bytes]:
    step = limit - _HEVC_FU_HEADER_SIZE
    for nal in split_annexb(data):
        if len(nal) < _HEVC_HEADER_SIZE:
            message = "Invalid HEVC NAL"
            raise ValueError(message)
        if len(nal) <= limit:
            yield nal
            continue
        if step <= 0:
            message = "HEVC payload limit too small for fragmentation"
            raise ValueError(message)
        header = bytes(((nal[0] & 0x81) | (_HEVC_FU << 1), nal[1]))
        kind = (nal[0] >> 1) & 63
        body = memoryview(nal)[_HEVC_HEADER_SIZE:]
        for offset in range(0, len(body), step):
            flags = (0x80 if offset == 0 else 0) | (0x40 if offset + step >= len(body) else 0)
            yield header + bytes((flags | kind,)) + body[offset : offset + step]


def _packetize_av1(data: bytes, limit: int) -> Iterator[bytes]:
    step = limit - 1
    if step <= 0:
        message = "AV1 payload limit too small for fragmentation"
        raise ValueError(message)
    for kind, body, raw in sized_av1_obus(data):
        if kind in {2, 8, 15}:
            continue
        header_size = 2 if raw[0] & 4 else 1
        obu = bytes((raw[0] & ~2,)) + raw[1:header_size] + body
        for offset in range(0, len(obu), step):
            flags = (
                (0x80 if offset else 0)
                | (0x40 if offset + step < len(obu) else 0)
                | (8 if kind == 1 and not offset else 0)
            )
            yield bytes((_AV1_SINGLE_ELEMENT | flags,)) + obu[offset : offset + step]


def _rtp_payloads(data: bytes) -> Iterator[memoryview]:
    if len(data) > MAX_UNIT:
        message = "RTP access unit too large"
        raise ValueError(message)
    view = memoryview(data)
    offset = 0
    while offset < len(data):
        if len(data) - offset < _LENGTH.size:
            message = "Missing RTP payload length"
            raise ValueError(message)
        (size,) = _LENGTH.unpack_from(data, offset)
        offset += _LENGTH.size
        if not size or offset + size > len(data):
            message = "Invalid RTP payload length"
            raise ValueError(message)
        yield view[offset : offset + size]
        offset += size


def _depacketize_hevc(data: bytes, out: bytearray) -> None:
    # The output is private to this access unit; incomplete fragments are never returned.
    pending = False
    for payload in _rtp_payloads(data):
        if len(payload) < _HEVC_HEADER_SIZE:
            message = "Truncated HEVC payload"
            raise ValueError(message)
        kind = (payload[0] >> 1) & 63
        if kind < _HEVC_AGGREGATION and not pending:
            out.extend(START_CODE4)
            out.extend(payload)
            continue
        if kind != _HEVC_FU or len(payload) <= _HEVC_FU_HEADER_SIZE:
            message = "Unsupported HEVC RTP payload"
            raise ValueError(message)
        pending = _append_hevc_fragment(out, payload, pending=pending)
    if pending:
        message = "Incomplete RTP access unit"
        raise ValueError(message)


def _append_hevc_fragment(out: bytearray, payload: memoryview, *, pending: bool) -> bool:
    flags = payload[2]
    start, end = bool(flags & 0x80), bool(flags & 0x40)
    if start == pending or (start and end):
        message = "Invalid HEVC fragment"
        raise ValueError(message)
    if start:
        out.extend(START_CODE4)
        out.append((payload[0] & 0x81) | ((flags & 63) << 1))
        out.append(payload[1])
    out.extend(payload[_HEVC_FU_HEADER_SIZE:])
    return not end


def _read_av1_length(data: memoryview, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 56, 7):
        if offset >= len(data):
            break
        byte = data[offset]
        offset += 1
        value |= (byte & 127) << shift
        if not byte & 128:
            return value, offset
    message = "Invalid AV1 OBU length"
    raise ValueError(message)


def _av1_elements(payload: memoryview) -> Iterator[tuple[memoryview, bool, bool]]:
    """Split an AV1 aggregation payload.

    Yields:
        Elements and their continuation-from-previous and continues-next bits.

    Raises:
        ValueError: An element length or the element count is invalid.

    """
    flags = payload[0]
    count = (flags >> 4) & 3
    pos = 1
    index = 0
    while pos < len(payload):
        index += 1
        if index == count:
            end = len(payload)
        else:
            size, pos = _read_av1_length(payload, pos)
            end = pos + size
        if not pos < end <= len(payload):
            message = "Invalid AV1 RTP element"
            raise ValueError(message)
        continuation = index == 1 and bool(flags & 0x80)
        more = end == len(payload) and bool(flags & 0x40)
        yield payload[pos:end], continuation, more
        pos = end
    if not index or (count and index != count):
        message = "Invalid AV1 RTP element count"
        raise ValueError(message)


def _append_av1_obu(out: bytearray, obu: memoryview) -> None:
    header_size = 2 if obu[0] & 4 else 1
    if len(obu) < header_size or obu[0] & 0x83:
        message = "Invalid AV1 OBU header"
        raise ValueError(message)
    out.append(obu[0] | 2)
    out.extend(obu[1:header_size])
    size = len(obu) - header_size
    while size >= _AV1_LEB_CONTINUE:
        out.append(size & 127 | _AV1_LEB_CONTINUE)
        size >>= 7
    out.append(size)
    out.extend(obu[header_size:])


def _av1_fragments(data: bytes) -> Iterator[tuple[memoryview, bool, bool]]:
    for payload in _rtp_payloads(data):
        flags = payload[0]
        # W=1 is the sender's normal case: one element with no length prefix.
        if flags & 0x30 == _AV1_SINGLE_ELEMENT and len(payload) > 1:
            yield payload[1:], bool(flags & 0x80), bool(flags & 0x40)
        else:
            yield from _av1_elements(payload)


def _depacketize_av1(data: bytes, out: bytearray) -> None:
    fragment: bytearray | None = None
    for element, continuation, more in _av1_fragments(data):
        if continuation != (fragment is not None):
            message = "Invalid AV1 RTP fragment"
            raise ValueError(message)
        if fragment is not None:
            fragment.extend(element)
            if not more:
                _append_av1_obu(out, memoryview(fragment))
                fragment = None
        elif more:
            fragment = bytearray(element)
        else:
            _append_av1_obu(out, element)
    if fragment is not None:
        message = "Incomplete RTP access unit"
        raise ValueError(message)


def depacketize_video(codec: str, data: bytes) -> bytes:
    """Convert complete jitter-buffer access units with length-prefixed RTP payloads.

    Returns:
        HEVC Annex-B or size-delimited AV1 data for the decoder.

    Raises:
        ValueError: The payloads do not form a complete access unit.

    """
    out = bytearray()
    if codec == "hevc":
        _depacketize_hevc(data, out)
    else:
        _depacketize_av1(data, out)
    if not out:
        message = "Incomplete RTP access unit"
        raise ValueError(message)
    return bytes(out)


@dataclass
class RtpSessionState:
    """对端 RTP 会话的轻量状态（序号/时间戳连续性统计）."""

    received: int = 0
    expected_sequence: int | None = None
    lost: int = 0
    jitter: float = 0.0
    last_transit: float = 0.0
    clock_rate: int = 90_000
    _lock: object = field(default=None, repr=False)

    def observe(self, sequence: int, timestamp: int) -> None:
        """按 16 位序号统计丢包和迟到包，并更新时间戳抖动."""
        if self.expected_sequence is None:
            self.received += 1
            self.expected_sequence = (sequence + 1) & 0xFFFF
            return

        gap = (sequence - self.expected_sequence) & 0xFFFF
        if gap < _SEQUENCE_HALF_RANGE:
            self.received += 1
            self.lost += gap
            self.expected_sequence = (sequence + 1) & 0xFFFF

        transit = float(timestamp)
        if self.last_transit:
            delta = abs(transit - self.last_transit)
            self.jitter += (delta - self.jitter) / 16.0
        self.last_transit = transit

    @property
    def loss_rate(self) -> float:
        """累计丢包比例，不计迟到包."""
        total = self.received + self.lost
        return self.lost / total if total else 0.0
