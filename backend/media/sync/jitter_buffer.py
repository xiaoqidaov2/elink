# Copyright (c) 2026 Elink contributors
"""Buffer out-of-order packets on the 16-bit RTP sequence ring.

原则：

- **有序**：按序号排序后再交给解码器，解码器最怕乱序（丢帧/花屏）；
- **有界**：容量固定，满了就丢最旧的（视频）——内存不能随网络乱序无限增长；
- **自适应**：延迟按「观测到的最大乱序跨度」增长，稳定后再慢慢收回，
  否则固定大延迟会白白增加端到端时延。
"""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass

_MASK = 0xFFFF
_HALF_RANGE = 0x8000


def _valid_delay(value: float) -> bool:
    return type(value) in {int, float} and math.isfinite(value) and value >= 0


@dataclass(slots=True)
class BufferedItem:
    """One received packet and its monotonic arrival time."""

    sequence: int
    timestamp: int
    payload: bytes
    arrived_at: float


class JitterBuffer:
    """Deliver packets in sequence order after an adaptive delay."""

    def __init__(
        self,
        capacity: int = 128,
        min_delay_ms: float = 20.0,
        max_delay_ms: float = 400.0,
    ) -> None:
        """Use a window smaller than half the sequence space.

        Raises:
            ValueError: Capacity or the delay range is invalid.

        """
        if (
            type(capacity) is not int
            or not 0 < capacity < _HALF_RANGE
            or not _valid_delay(min_delay_ms)
            or not _valid_delay(max_delay_ms)
            or min_delay_ms > max_delay_ms
        ):
            reason = "抖动缓冲容量或延迟范围无效"
            raise ValueError(reason)
        self.capacity = capacity
        self.min_delay_ms = min_delay_ms
        self.max_delay_ms = max_delay_ms
        self._buffer: OrderedDict[int, BufferedItem] = OrderedDict()
        self._lock = threading.Lock()
        self._next_sequence: int | None = None
        self._delay_ms = min_delay_ms
        self._max_span = 0
        self.dropped_late = 0
        self.dropped_full = 0

    @property
    def delay_ms(self) -> float:
        """Current delay target in milliseconds."""
        return self._delay_ms

    def push(self, sequence: int, timestamp: int, payload: bytes) -> None:
        """Ignore late packets and never restart a duplicate's delay clock.

        Raises:
            ValueError: The sequence or timestamp is not an integer, or payload is not bytes.

        """
        if type(sequence) is not int or type(timestamp) is not int or type(payload) is not bytes:
            reason = "抖动缓冲 RTP 序号、时间戳或载荷无效"
            raise ValueError(reason)
        sequence &= _MASK
        with self._lock:
            if sequence in self._buffer:
                return
            if self._next_sequence is not None:
                span = (sequence - self._next_sequence) & _MASK
                if span >= _HALF_RANGE:
                    # 迟到包：已经放出去了，直接丢
                    self.dropped_late += 1
                    return
                self._max_span = max(self._max_span, span)
                self._adapt()

            self._buffer[sequence] = BufferedItem(
                sequence=sequence,
                timestamp=timestamp,
                payload=payload,
                arrived_at=time.monotonic(),
            )
            if len(self._buffer) > self.capacity:
                # A late arrival must not displace a newer frame, even at rollover.
                del self._buffer[min(self._buffer, key=self._distance)]
                self.dropped_full += 1

    def _adapt(self) -> None:
        """Bound the delay and decay past reordering by one packet per arrival."""
        estimated = self.min_delay_ms + self._max_span
        self._delay_ms = min(self.max_delay_ms, max(self.min_delay_ms, estimated))
        # 慢速衰减，避免一次乱序后永久高延迟
        self._max_span = max(0, self._max_span - 1)

    def _distance(self, sequence: int) -> int:
        if self._next_sequence is not None:
            return (sequence - self._next_sequence) & _MASK
        # Before the first release, arrivals can precede the first packet on either side of 0.
        anchor = next(iter(self._buffer))
        return (sequence - anchor + _HALF_RANGE) & _MASK

    def pop_ready(self) -> BufferedItem | None:
        """Wait one delay window for missing data without committing a premature start.

        Returns:
            The next mature packet, or None while the buffer is empty or waiting.

        """
        with self._lock:
            if not self._buffer:
                return None
            cutoff = time.monotonic() - self._delay_ms / 1000
            sequence = self._next_sequence
            if sequence is None or sequence not in self._buffer:
                if next(iter(self._buffer.values())).arrived_at > cutoff:
                    return None
                sequence = min(self._buffer, key=self._distance)
            item = self._buffer[sequence]
            if item.arrived_at > cutoff:
                return None
            del self._buffer[sequence]
            self._next_sequence = (sequence + 1) & _MASK
            return item

    def flush(self) -> list[BufferedItem]:
        """Drain packets in playout order, preserving the next expected sequence.

        Returns:
            Buffered packets without waiting for the delay window.

        """
        with self._lock:
            items = [self._buffer[seq] for seq in sorted(self._buffer, key=self._distance)]
            if items:
                self._next_sequence = (items[-1].sequence + 1) & _MASK
            self._buffer.clear()
            return items

    def stats(self) -> dict[str, float]:
        """Sample the buffer and its counters under one lock.

        Returns:
            Queue depth, delay in milliseconds and late and capacity drop counts.

        """
        with self._lock:
            return {
                "buffered": float(len(self._buffer)),
                "delay_ms": self._delay_ms,
                "dropped_late": float(self.dropped_late),
                "dropped_full": float(self.dropped_full),
            }

    def reset(self) -> None:
        """Clear pending packets and restart sequence tracking without losing counters."""
        with self._lock:
            self._buffer.clear()
            self._next_sequence = None
            self._max_span = 0
            self._delay_ms = self.min_delay_ms
