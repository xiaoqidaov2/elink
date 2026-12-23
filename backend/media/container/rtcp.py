# Copyright (c) 2026 Elink contributors
"""RTCP 反馈（RFC 3550 的 SR / RR / SDES / BYE 最小子集）.

用到的是「接收侧汇报」：接收端周期性发 RR，把丢包率与累计丢包数告诉发送端，
``qos/congestion_control.py`` 据此降码率。当前不实现 XR / NACK / PLI——
它们属于重传与关键帧请求，等 QoS 层需要时再加。

报文格式提醒：RTCP 包必须按复合包（compound）发送，长度字段是「以 32 位字
为单位减一」，写错的表现是对端直接丢弃整个复合包。
"""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field

from backend.errors.codec import BitstreamError

RTCP_SR = 200
RTCP_RR = 201
RTCP_SDES = 202
RTCP_BYE = 203
RTCP_APP = 204

_REPORT_FIELDS = struct.Struct("!IIIIII")
_RTCP_HEADER = struct.Struct("!BBH")

#: 建议的发送间隔下限（RFC 3550 的 5 秒 / 带宽 5% 的折中）
MIN_INTERVAL_S = 0.5


@dataclass
class ReportBlock:
    """RR 里的一个接收报告块."""

    ssrc: int
    fraction_lost: int = 0  # 0~255，即 0~100% 的定点表示
    cumulative_lost: int = 0  # 24 位有符号
    highest_sequence: int = 0
    jitter: int = 0
    last_sr: int = 0
    delay_since_sr: int = 0

    def pack(self) -> bytes:
        """按网络字节序打包接收报告.

        Returns:
            六个报告字及现有格式末尾的两个零字。

        """
        return struct.pack(
            "!IIIIIIII",
            self.ssrc & 0xFFFFFFFF,
            ((self.fraction_lost & 0xFF) << 24) | (self.cumulative_lost & 0xFFFFFF),
            self.highest_sequence & 0xFFFFFFFF,
            self.jitter & 0xFFFFFFFF,
            self.last_sr & 0xFFFFFFFF,
            self.delay_since_sr & 0xFFFFFFFF,
            # 后两个字段是 RFC 的「扩展最高序号/扩展丢包」，这里填 0
            0,
            0,
        )

    @classmethod
    def unpack(cls, data: bytes) -> ReportBlock:
        """读取接收报告的前六个字.

        Returns:
            拆分了丢包率和累计丢包数的接收报告块。

        Raises:
            BitstreamError: 缺少完整的报告字段。

        """
        if len(data) < _REPORT_FIELDS.size:
            message = "ReportBlock 长度不足"
            raise BitstreamError(message)
        ssrc, loss, highest, jitter, last_sr, delay = _REPORT_FIELDS.unpack_from(data)
        return cls(
            ssrc=ssrc,
            fraction_lost=(loss >> 24) & 0xFF,
            cumulative_lost=loss & 0xFFFFFF,
            highest_sequence=highest,
            jitter=jitter,
            last_sr=last_sr,
            delay_since_sr=delay,
        )


@dataclass
class RtcpPacket:
    """一条 RTCP 报文（复合包中的一段）."""

    packet_type: int
    payload: bytes
    report_count: int = 0
    version: int = 2

    def pack(self) -> bytes:
        """编码报文头和负载.

        Returns:
            可拼入复合包的一条完整报文。

        """
        header = _RTCP_HEADER.pack(
            (self.version << 6) | (self.report_count & 0x1F),
            self.packet_type & 0xFF,
            (len(self.payload) // 4) & 0xFFFF,
        )
        return header + self.payload

    @classmethod
    def unpack(cls, data: bytes) -> tuple[RtcpPacket, int]:
        """从复合包的开头读取一条报文.

        报文头或负载被截断时抛出 BitstreamError。

        Returns:
            报文及其占用的字节数。

        """
        return _unpack_at(cls, data, 0)


def _unpack_at(packet_class: type[RtcpPacket], data: bytes, offset: int) -> tuple[RtcpPacket, int]:
    remaining = len(data) - offset
    if remaining < _RTCP_HEADER.size:
        message = "RTCP 报文长度不足"
        raise BitstreamError(message)
    first, packet_type, length = _RTCP_HEADER.unpack_from(data, offset)
    total = (length + 1) * 4
    if total > remaining:
        message = "RTCP 报文被截断"
        raise BitstreamError(message, detail=f"{total} > {remaining}")
    end = offset + total
    packet = packet_class(
        packet_type=packet_type,
        payload=data[offset + _RTCP_HEADER.size : end],
        report_count=first & 0x1F,
        version=first >> 6,
    )
    return packet, end


def build_receiver_report(reporter_ssrc: int, blocks: list[ReportBlock]) -> list[RtcpPacket]:
    """为接收端构造复合报告.

    Returns:
        可直接拼接发送的 RR 和 SDES 报文。

    """
    reporter = struct.pack("!I", reporter_ssrc & 0xFFFFFFFF)
    body = b"".join([reporter, *(block.pack() for block in blocks)])

    rr = RtcpPacket(packet_type=RTCP_RR, payload=body, report_count=len(blocks))
    sdes = _build_sdes(reporter_ssrc, "elink")
    return [rr, sdes]


def _build_sdes(ssrc: int, cname: str) -> RtcpPacket:
    encoded = cname.encode("utf-8")[:255]
    chunk = struct.pack("!I", ssrc & 0xFFFFFFFF)
    chunk += bytes([1, len(encoded)]) + encoded + b"\x00"  # CNAME 项
    # 补齐到 32 位字边界
    if len(chunk) % 4:
        chunk += b"\x00" * (4 - len(chunk) % 4)
    return RtcpPacket(packet_type=RTCP_SDES, payload=chunk, report_count=1)


def build_bye(ssrc: int, reason: str = "") -> RtcpPacket:
    """构造单个来源的退出通知.

    Returns:
        附带可选原因并按字边界补齐的 BYE 报文。

    """
    encoded = reason.encode("utf-8")[:255]
    payload = struct.pack("!I", ssrc & 0xFFFFFFFF)
    if encoded:
        payload += bytes([len(encoded)]) + encoded
        if len(payload) % 4:
            payload += b"\x00" * (4 - len(payload) % 4)
    return RtcpPacket(packet_type=RTCP_BYE, payload=payload, report_count=1)


def parse_compound(data: bytes) -> list[RtcpPacket]:
    """拆分一条 UDP 报文中的 RTCP 复合包.

    Returns:
        按传输顺序排列的 RTCP 报文。

    """
    packets: list[RtcpPacket] = []
    offset = 0
    while offset < len(data):
        packet, offset = _unpack_at(RtcpPacket, data, offset)
        packets.append(packet)
    return packets


@dataclass
class RtcpReporter:
    """按固定间隔生成接收报告（含丢包率）."""

    local_ssrc: int
    interval_s: float = MIN_INTERVAL_S
    blocks: list[ReportBlock] = field(default_factory=list[ReportBlock])
    _last_sent: float = field(default=0.0, repr=False)

    def update(self, block: ReportBlock) -> None:
        """更新同一 SSRC 的报告块，首次见到时追加."""
        for index, existing in enumerate(self.blocks):
            if existing.ssrc == block.ssrc:
                self.blocks[index] = block
                return
        self.blocks.append(block)

    def due(self, now: float | None = None) -> bool:
        """按单调时钟检查报告周期.

        Returns:
            距上次生成报告是否已达到发送间隔。

        """
        current = time.monotonic() if now is None else now
        return current - self._last_sent >= self.interval_s

    def build(self, now: float | None = None) -> bytes:
        """生成接收报告并重置发送计时.

        Returns:
            可直接发送的 RR 和 SDES 复合包。

        """
        current = time.monotonic() if now is None else now
        data = b"".join(
            packet.pack() for packet in build_receiver_report(self.local_ssrc, self.blocks)
        )
        self._last_sent = current
        return data
