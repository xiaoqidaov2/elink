# Copyright (c) 2026 Elink contributors
"""统计聚合：帧率 / 码率 / 延迟 / 丢包.

速率与延迟按单调时间淘汰过期样本，避免累计平均掩盖突发抖动。
丢包率根据本次会话的累计收包数和序列号缺口计算。
"""

from __future__ import annotations

import collections
import threading
import time
from dataclasses import dataclass, field


class SlidingWindow:
    """按时间窗口保留样本."""

    def __init__(self, window_s: float = 2.0) -> None:
        """按单调时钟的秒数计算窗口长度."""
        self.window_s = window_s
        self._samples: collections.deque[tuple[float, float]] = collections.deque()
        self._lock = threading.Lock()

    def add(self, value: float, timestamp: float | None = None) -> None:
        """按记录顺序追加样本，显式时间戳应使用同一单调时钟."""
        with self._lock:
            now = time.monotonic() if timestamp is None else timestamp
            self._samples.append((now, value))
            self._evict(now)

    def _evict(self, now: float) -> None:
        edge = now - self.window_s
        while self._samples and self._samples[0][0] < edge:
            self._samples.popleft()

    def sum(self) -> float:
        """按当前时间淘汰过期样本并求和.

        Returns:
            有效样本之和，空窗口为零。

        """
        with self._lock:
            self._evict(time.monotonic())
            return sum(value for _, value in self._samples)

    def count(self) -> int:
        """按当前时间淘汰过期样本并计数.

        Returns:
            仍在窗口内的样本数量。

        """
        with self._lock:
            self._evict(time.monotonic())
            return len(self._samples)

    def summary(self) -> tuple[float, int, float | None]:
        """同时读取同一批样本的和、数量与最新值.

        Returns:
            窗口为空时最新值为 None。

        """
        with self._lock:
            self._evict(time.monotonic())
            samples = self._samples
            if not samples:
                return 0.0, 0, None
            return sum(value for _, value in samples), len(samples), samples[-1][1]

    def mean(self) -> float:
        """计算当前窗口的算术平均值.

        Returns:
            有效样本的平均值，空窗口为零。

        """
        total, count, _ = self.summary()
        return total / count if count else 0.0

    def latest(self) -> float | None:
        """读取最新的有效样本.

        Returns:
            最后一次记录的值，空窗口为 None。

        """
        with self._lock:
            self._evict(time.monotonic())
            return self._samples[-1][1] if self._samples else None


class RateMeter:
    """计数速率（帧率 / 包率）."""

    def __init__(self, window_s: float = 2.0) -> None:
        """按秒设置统计窗口."""
        self.window = SlidingWindow(window_s)

    def tick(self, count: int = 1) -> None:
        """把一批事件作为一个样本记录."""
        self.window.add(count)

    @property
    def rate(self) -> float:
        """返回窗口内每秒的平均事件数."""
        return self.window.sum() / self.window.window_s

    def snapshot(self) -> dict[str, float]:
        """在同一窗口边界计算速率和样本数.

        Returns:
            每秒事件数和样本数，批量计数只占一个样本。

        """
        total, count, _ = self.window.summary()
        return {"rate": round(total / self.window.window_s, 2), "samples": count}


class BitrateMeter:
    """根据字节数计算码率（kbps）."""

    def __init__(self, window_s: float = 2.0) -> None:
        """按秒设置统计窗口."""
        self.window = SlidingWindow(window_s)

    def add_bytes(self, size: int) -> None:
        """记录本次传输的字节数."""
        self.window.add(float(size))

    @property
    def kbps(self) -> float:
        """返回窗口内每秒传输的千比特数."""
        return self.bytes_total * 8 / 1000 / self.window.window_s

    @property
    def bytes_total(self) -> float:
        """返回窗口内尚未过期的字节总数."""
        return self.window.sum()

    def snapshot(self) -> dict[str, float]:
        """报告当前窗口的码率.

        Returns:
            保留一位小数的千比特每秒速率。

        """
        return {"kbps": round(self.kbps, 1)}


class LatencyTracker:
    """按窗口跟踪已换算为毫秒的延迟."""

    def __init__(self, window_s: float = 5.0) -> None:
        """按秒设置统计窗口."""
        self.window = SlidingWindow(window_s)

    def observe(self, latency_ms: float) -> None:
        """记录一个延迟样本."""
        self.window.add(latency_ms)

    @property
    def mean_ms(self) -> float:
        """返回窗口内的平均延迟."""
        return self.window.mean()

    @property
    def last_ms(self) -> float:
        """返回最新的有效延迟，窗口为空时返回零."""
        latest = self.window.latest()
        return latest if latest is not None else 0.0

    def snapshot(self) -> dict[str, float]:
        """在同一窗口边界读取两项延迟.

        Returns:
            平均延迟和最后一个有效延迟（毫秒），空窗口均为零。

        """
        total, count, latest = self.window.summary()
        return {
            "latency_ms": round(total / count, 1) if count else 0.0,
            "last_ms": round(latest or 0.0, 1),
        }


class LossTracker:
    """根据递增序列号的缺口统计累计丢包率."""

    def __init__(self) -> None:
        """从首个到达的包确定序列号起点."""
        self._expected: int | None = None
        self._received = 0
        self._lost = 0
        self._lock = threading.Lock()

    def observe(self, sequence: int) -> None:
        """迟到包和重复包计入接收数，但不倒退期望序号."""
        with self._lock:
            expected = self._expected
            if expected is None or sequence >= expected:
                if expected is not None:
                    self._lost += sequence - expected
                self._expected = sequence + 1
            self._received += 1

    def _loss_rate(self) -> float:
        total = self._received + self._lost
        return self._lost / total if total else 0.0

    @property
    def loss_rate(self) -> float:
        """返回未舍入的累计丢包率."""
        with self._lock:
            return self._loss_rate()

    def snapshot(self) -> dict[str, float]:
        """从同一组累计计数计算丢包率.

        Returns:
            丢包率及用于计算的接收数和丢失数。

        """
        with self._lock:
            return {
                "loss_rate": round(self._loss_rate(), 4),
                "received": float(self._received),
                "lost": float(self._lost),
            }


@dataclass
class StreamStats:
    """一路流的统计集合."""

    fps: RateMeter = field(default_factory=RateMeter)
    packet_rate: RateMeter = field(default_factory=RateMeter)
    bitrate: BitrateMeter = field(default_factory=BitrateMeter)
    latency: LatencyTracker = field(default_factory=LatencyTracker)
    loss: LossTracker = field(default_factory=LossTracker)
    dropped_frames: int = 0

    def on_frame(self, *, dropped: bool = False) -> None:
        """分别统计丢帧数量和未丢弃的帧率."""
        if dropped:
            self.dropped_frames += 1
        else:
            self.fps.tick()

    def on_packet(self, size: int, sequence: int | None = None) -> None:
        """统计包率和码率，提供序列号时同时跟踪丢包."""
        self.packet_rate.tick()
        self.bitrate.add_bytes(size)
        if sequence is not None:
            self.loss.observe(sequence)

    def snapshot(self) -> dict[str, float]:
        """合并本路指标.

        Returns:
            帧率和包率分别带有 fps_ 和 pkt_ 前缀的指标字典。

        """
        snapshot = {f"fps_{k}": v for k, v in self.fps.snapshot().items()}
        snapshot.update((f"pkt_{k}", v) for k, v in self.packet_rate.snapshot().items())
        snapshot.update(self.bitrate.snapshot())
        snapshot.update(self.latency.snapshot())
        snapshot.update(self.loss.snapshot())
        snapshot["dropped_frames"] = float(self.dropped_frames)
        return snapshot


class StatsAggregator:
    """多路统计的汇总出口，供 metrics 上报或日志打印."""

    def __init__(self) -> None:
        """按流名称管理独立的统计集合."""
        self._streams: dict[str, StreamStats] = {}
        self._lock = threading.Lock()

    def stream(self, name: str = "video") -> StreamStats:
        """按需登记指定流.

        Returns:
            同名流共享的统计集合。

        """
        with self._lock:
            if name not in self._streams:
                self._streams[name] = StreamStats()
            return self._streams[name]

    def snapshot(self) -> dict[str, dict[str, float]]:
        """读取所有已登记流的统计快照.

        Returns:
            按流名称索引的指标字典。

        """
        with self._lock:
            return {name: stats.snapshot() for name, stats in self._streams.items()}

    def format(self) -> str:
        """逐路格式化帧率、码率与丢包率.

        Returns:
            按登记顺序排列的单行摘要。

        """
        parts: list[str] = []
        for name, values in self.snapshot().items():
            fps = values.get("fps_rate", 0.0)
            kbps = values.get("kbps", 0.0)
            loss = values.get("loss_rate", 0.0) * 100
            parts.append(f"{name}: {fps:.1f}fps {kbps:.0f}kbps loss={loss:.2f}%")
        return " | ".join(parts)
