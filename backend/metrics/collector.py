# Copyright (c) 2026 Elink contributors
"""指标采集器.

只做「记数」，不做「换算」：计数器、瞬时值、时间区间都在这里登记，
聚合（帧率/码率/丢包率）由 ``metrics/stats.py`` 负责。
线程安全：采集发生在采集/编码/网络各线程，读发生在主循环。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Self


@dataclass
class MetricValue:
    """一条指标的当前值."""

    name: str
    value: float = 0.0
    updated_at: float = field(default_factory=time.monotonic)


class MetricsCollector:
    """线程安全的计数器 / 瞬时值容器."""

    def __init__(self) -> None:
        """分别保存整数计数器和浮点瞬时值."""
        self._counters: dict[str, int] = {}
        self._gauges: dict[str, float] = {}
        self._lock = threading.Lock()

    # ---- 写入 ----
    def increment(self, name: str, amount: int = 1) -> int:
        """增加指定计数器.

        Returns:
            包含本次增量的计数。

        """
        with self._lock:
            value = self._counters.get(name, 0) + amount
            self._counters[name] = value
            return value

    def add(self, name: str, amount: float) -> float:
        """给瞬时值累加（例如累计字节数）.

        Returns:
            本次累加后的数值。

        """
        with self._lock:
            value = self._gauges.get(name, 0.0) + amount
            self._gauges[name] = value
            return value

    def set(self, name: str, value: float) -> None:
        """覆盖瞬时值."""
        with self._lock:
            self._gauges[name] = float(value)

    def reset(self, name: str) -> None:
        """移除同名的两类指标."""
        with self._lock:
            self._counters.pop(name, None)
            self._gauges.pop(name, None)

    def clear(self) -> None:
        """移除所有指标."""
        with self._lock:
            self._counters.clear()
            self._gauges.clear()

    # ---- 读取 ----
    def counter(self, name: str) -> int:
        """读取计数器.

        Returns:
            当前计数，未登记时为零。

        """
        with self._lock:
            return self._counters.get(name, 0)

    def gauge(self, name: str) -> float:
        """读取瞬时值.

        Returns:
            当前读数，未登记时为零。

        """
        with self._lock:
            return self._gauges.get(name, 0.0)

    def snapshot(self) -> dict[str, float]:
        """合并两类指标，同名时保留瞬时值.

        Returns:
            独立的浮点指标字典，不受后续写入影响。

        """
        with self._lock:
            merged = {key: float(value) for key, value in self._counters.items()}
            merged.update(self._gauges)
            return merged

    def values(self) -> list[MetricValue]:
        """为本次快照添加读取时间.

        Returns:
            共享同一单调时间戳的独立指标值。

        """
        snapshot = self.snapshot()
        now = time.monotonic()
        return [MetricValue(name, value, now) for name, value in snapshot.items()]


class ScopedTimer:
    """``with ScopedTimer(collector, "encode_ms"):`` 记录耗时（毫秒）."""

    def __init__(self, collector: MetricsCollector, name: str) -> None:
        """绑定采集器和累计耗时指标."""
        self.collector = collector
        self.name = name
        self._start = 0.0

    def __enter__(self) -> Self:
        """在进入作用域时开始计时.

        Returns:
            当前计时器。

        """
        self._start = time.perf_counter()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """无论作用域是否抛出异常都累计实际耗时."""
        elapsed_ms = (time.perf_counter() - self._start) * 1000.0
        self.collector.add(self.name, elapsed_ms)
