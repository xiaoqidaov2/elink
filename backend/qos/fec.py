# Copyright (c) 2026 Elink contributors
"""Recover one lost data packet per XOR parity group.

策略来源：实时链路里「重传」代价是至少一个 RTT，而音频/视频对延迟敏感，
所以轻微丢包用 FEC（多发冗余包）比等重传更划算。

实现是经典的 **分组 XOR**：

- 每 ``block_size`` 个数据包算一个校验包（按字节异或，长度不同时补零）；
- 组内丢任意 1 个包都能恢复；丢 2 个就整组失效（这是 XOR 的固有限制，
  要更强就上 Reed-Solomon）。

冗余率 = 1/block_size，按可用带宽调整（见 ``qos/bitrate.py``）。
"""

from __future__ import annotations

import math
import struct
from collections import OrderedDict
from dataclasses import dataclass
from typing import Self

from backend.logging.logger import get_logger

logger = get_logger(__name__)


_HEADER = struct.Struct("!IHH")
_LENGTH = struct.Struct("!I")
_SEQUENCE_MASK = 0xFFFFFFFF
_MIN_BLOCK = 2
_MAX_BLOCK = 64
_MAX_PENDING_BLOCKS = 64
_MAX_DATAGRAM = 0xFFFF


def _block_size(count: int) -> int:
    if type(count) is not int or not _MIN_BLOCK <= count <= _MAX_BLOCK:
        reason = "FEC 组大小必须为 2 至 64 的整数"
        raise ValueError(reason)
    return count


def _validate_data(sequence: int, payload: bytes) -> None:
    if (
        type(sequence) is not int
        or not 0 <= sequence <= _SEQUENCE_MASK
        or type(payload) is not bytes
        or len(payload) > _MAX_DATAGRAM
    ):
        reason = "FEC 序号或数据长度超出范围"
        raise ValueError(reason)


@dataclass(frozen=True, slots=True)
class FecPacket:
    """Parity bytes and optional original lengths in wire sequence order."""

    sequence: int  # 校验包自己的序号
    block_start: int  # 组内第一个数据包的序号
    count: int  # 组内数据包数
    payload: bytes
    lengths: tuple[int, ...] = ()  # 各数据包原始长度，用于恢复时裁剪

    def __post_init__(self) -> None:
        """Reject inconsistent metadata before it can affect the receive window.

        Raises:
            ValueError: The lengths cannot describe this parity payload.

        """
        _block_size(self.count)
        _validate_data(self.block_start, self.payload)
        if type(self.sequence) is not int or not 0 <= self.sequence <= _SEQUENCE_MASK:
            reason = "FEC 校验包序号超出范围"
            raise ValueError(reason)
        if self.lengths and (
            len(self.lengths) != self.count
            or any(type(length) is not int or length < 0 for length in self.lengths)
            or max(self.lengths) != len(self.payload)
        ):
            reason = "FEC 长度表与校验数据不匹配"
            raise ValueError(reason)

    def pack(self) -> bytes:
        """Serialize the group metadata and parity without the transport sequence.

        Returns:
            Header, optional original lengths and parity bytes in wire order.

        """
        header = _HEADER.pack(self.block_start, self.count, len(self.lengths))
        if not self.lengths:
            return header + self.payload
        return header + struct.pack(f"!{self.count}I", *self.lengths) + self.payload

    @classmethod
    def unpack(cls, sequence: int, data: bytes) -> Self:
        """Parse a group without trusting its length table size.

        Returns:
            The validated parity packet.

        Raises:
            ValueError: The header, length table or parity is malformed.

        """
        if len(data) < _HEADER.size:
            reason = "FEC 包长度不足"
            raise ValueError(reason)
        start, count, entries = _HEADER.unpack_from(data)
        _block_size(count)
        offset = _HEADER.size + entries * _LENGTH.size
        if entries not in {0, count} or not 0 <= len(data) - offset <= _MAX_DATAGRAM:
            reason = "FEC 长度表或数据长度无效"
            raise ValueError(reason)
        lengths = struct.unpack_from(f"!{entries}I", data, _HEADER.size) if entries else ()
        return cls(sequence, start, count, data[offset:], lengths)


class XorFecEncoder:
    """Accumulate consecutive data packets in a 32-bit sequence space."""

    def __init__(self, block_size: int = 8) -> None:
        """Start with an empty group, retaining no data payloads."""
        self.block_size = _block_size(block_size)
        self._start = 0
        self._lengths: list[int] = []
        self._parity = b""
        self._sequence = 0

    @property
    def redundancy(self) -> float:
        """Parity packets per data packet."""
        return 1.0 / self.block_size

    def push(self, sequence: int, payload: bytes) -> FecPacket | None:
        """Start a fresh block after a discontinuity; never encode a fictitious range.

        Returns:
            One parity packet when the group is full, otherwise None.

        """
        _validate_data(sequence, payload)
        if not self._lengths or sequence != (self._start + len(self._lengths)) & _SEQUENCE_MASK:
            self._start = sequence
            self._lengths.clear()
            self._parity = payload
        else:
            self._parity = _xor_bytes(self._parity, payload)
        self._lengths.append(len(payload))
        if len(self._lengths) < self.block_size:
            return None
        packet = FecPacket(
            self._sequence,
            self._start,
            self.block_size,
            self._parity,
            tuple(self._lengths),
        )
        self._sequence = (self._sequence + 1) & _SEQUENCE_MASK
        self._lengths.clear()
        self._parity = b""
        return packet


class XorFecDecoder:
    """Retain a bounded window until parity identifies the actual block boundaries."""

    def __init__(self, block_size: int = 8) -> None:
        """Reserve up to 64 nominal groups, including out-of-order packets."""
        self.block_size = _block_size(block_size)
        self._packets: OrderedDict[int, bytes] = OrderedDict()
        self.recovered = 0

    def push_data(self, sequence: int, payload: bytes) -> None:
        """Keep a single copy of each sequence, evicting oldest arrivals first."""
        _validate_data(sequence, payload)
        self._packets[sequence] = payload
        if len(self._packets) > _MAX_PENDING_BLOCKS * self.block_size:
            self._packets.popitem(last=False)

    def push_parity(self, packet: FecPacket) -> tuple[int, bytes] | None:
        """Consume only the range declared by the parity packet, including across wrap.

        Returns:
            The missing sequence and its exact bytes for a single loss, otherwise None.

        Raises:
            ValueError: A received payload conflicts with the declared lengths.

        """
        missing: int | None = None
        for index in range(packet.count):
            sequence = (packet.block_start + index) & _SEQUENCE_MASK
            payload = self._packets.get(sequence)
            if payload is None:
                if missing is not None:
                    # A reordered data packet and repeated parity can still complete this group.
                    return None
                missing = index
            elif len(payload) > len(packet.payload) or (
                packet.lengths and len(payload) != packet.lengths[index]
            ):
                reason = "FEC 数据包长度与校验包不匹配"
                raise ValueError(reason)
        return self._consume_block(packet, missing)

    def _consume_block(self, packet: FecPacket, missing: int | None) -> tuple[int, bytes] | None:
        """Remove a validated group, computing XOR only when one packet is missing.

        Returns:
            The recovered sequence and payload, or None for a complete group.

        """
        recovered = packet.payload
        for index in range(packet.count):
            if index != missing:
                payload = self._packets.pop((packet.block_start + index) & _SEQUENCE_MASK)
                if missing is not None:
                    recovered = _xor_bytes(recovered, payload)
        if missing is None:
            return None
        if packet.lengths:
            recovered = recovered[: packet.lengths[missing]]
        sequence = (packet.block_start + missing) & _SEQUENCE_MASK
        self.recovered += 1
        logger.debug("FEC 恢复丢包: seq=%d (%d 字节)", sequence, len(recovered))
        return sequence, recovered

    def stats(self) -> dict[str, float]:
        """Report completed repairs and nominal groups occupied by pending packets.

        Returns:
            Counts of repaired packets and groups still waiting for data.

        """
        return {
            "recovered": float(self.recovered),
            "pending_blocks": float(math.ceil(len(self._packets) / self.block_size)),
        }


def _xor_bytes(left: bytes, right: bytes) -> bytes:
    """XOR with trailing zero extension, without allocating padded operands.

    Returns:
        A byte string as long as the larger operand.

    """
    size = max(len(left), len(right))
    return (int.from_bytes(left, "little") ^ int.from_bytes(right, "little")).to_bytes(
        size,
        "little",
    )


def suggest_block_size(loss_rate: float, max_redundancy: float = 0.25) -> int:
    """Choose the shortest useful group that respects the redundancy cap.

    Returns:
        Zero when protection is unnecessary or exceeds the available budget.

    Raises:
        ValueError: A rate is non-finite or outside the unit interval.

    """
    if (
        type(loss_rate) not in {int, float}
        or type(max_redundancy) not in {int, float}
        or not 0 <= loss_rate <= 1
        or not 0 <= max_redundancy <= 1
    ):
        reason = "FEC 丢包率和冗余率必须在 0 至 1 之间"
        raise ValueError(reason)
    if loss_rate == 0 or max_redundancy < 1 / _MAX_BLOCK:
        return 0
    ideal = round(1 / max(loss_rate, 1 / _MAX_BLOCK))
    return max(_MIN_BLOCK, ideal, math.ceil(1 / max_redundancy))
