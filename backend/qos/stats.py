# Copyright (c) 2026 Elink contributors
"""质量统计与质量分级.

把「丢包 / 抖动 / 时延 / 码率」合成一个可读的质量等级，供 UI 显示与
告警阈值判断。分级阈值参考 ITU-T G.114 与常见实时通信经验值：

- 良好：丢包 <1%、RTT <150ms、抖动 <30ms；
- 一般：丢包 <3%、RTT <300ms、抖动 <60ms；
- 较差：其余（应触发降码率或降分辨率）。
"""

from __future__ import annotations

import ctypes
import enum
import math
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from typing import NotRequired, TypedDict

from backend.metrics.stats import LatencyTracker, LossTracker, SlidingWindow

_VIDEO_STAGES = (
    "rtp",
    "assembled",
    "received",
    "decoding",
    "decoded",
    "delivered",
    "submitted",
    "drawn",
)
_STALL_MS = 1000


class TimingSummary(TypedDict):
    """Percentile and worst sample in one local measurement window."""

    p95: float
    max: float


class VideoWindow(TypedDict):
    """A detached sample of the local stages, before transport annotations."""

    seconds: float
    counts: dict[str, int]
    last_pts: dict[str, int | None]
    fps: dict[str, float]
    timings: dict[str, TimingSummary]
    age_ms: dict[str, float]
    stalled_stage: NotRequired[str | None]


def _new_samples() -> deque[float]:
    return deque(maxlen=512)


class VideoMetrics:
    """Measure local stage gaps separately from monotonic progress and recovery age."""

    def __init__(self) -> None:
        """Keep progress and recovery markers across sample boundaries."""
        self._lock = threading.Lock()
        # Performance counter for gaps, monotonic seconds for age, media ticks for PTS.
        self._last: dict[str, tuple[float, float, int | None]] = {}
        self._started = time.monotonic()
        self._await_draw: tuple[float, int] | None = None
        self._counts: Counter[str] = Counter()
        self._samples: defaultdict[str, deque[float]] = defaultdict(_new_samples)

    def record(
        self,
        stage: str | None = None,
        pts: int | None = None,
        *,
        counts: dict[str, int] | None = None,
        **timings: float,
    ) -> None:
        """Add a stage observation, its counters and timing samples atomically."""
        with self._lock:
            if stage:
                now = time.perf_counter()
                previous = self._last.get(stage)
                if previous is not None:
                    self._samples[stage + "_gap_ms"].append((now - previous[0]) * 1000)
                self._counts[stage] += 1
                stamp = time.monotonic()
                self._last[stage] = now, stamp, pts
                if stage == "drawn" and self._await_draw:
                    since, first_pts = self._await_draw
                    if pts is not None and pts >= first_pts:
                        self._samples["recovery_draw_ms"].append((stamp - since) * 1000)
                        self._counts["recovery_drawn"] += 1
                        self._await_draw = None
            if counts:
                self._counts.update(counts)
            for name, value in timings.items():
                self._samples[name].append(value)

    def recovered(self, since: float, pts: int) -> None:
        """Track the first decoded recovery frame until its presentation."""
        with self._lock:
            self._counts["recovery_decoded"] += 1
            self._samples["recovery_decode_ms"].append((time.monotonic() - since) * 1000)
            self._await_draw = since, pts

    def snapshot(self, seconds: float) -> VideoWindow:
        """Rotate a completed window and sort its samples outside the lock.

        Returns:
            Statistics owned exclusively by the caller.

        Raises:
            ValueError: The interval must be finite and positive.

        """
        if not math.isfinite(seconds) or seconds <= 0:
            message = "视频统计间隔必须为有限正数"
            raise ValueError(message)
        with self._lock:
            counts, self._counts = self._counts, Counter()
            samples, self._samples = self._samples, defaultdict(_new_samples)
            now = time.monotonic()
            elapsed = (now - self._started) * 1000
            ages: dict[str, float] = {}
            pts: dict[str, int | None] = {}
            for stage, (_, progress, last_pts) in self._last.items():
                ages[stage] = round((now - progress) * 1000, 2)
                if counts[stage]:
                    pts[stage] = last_pts
        result: VideoWindow = {
            "seconds": round(seconds, 4),
            "counts": dict(counts),
            "last_pts": pts,
            "fps": {stage: round(counts[stage] / seconds, 2) for stage in pts},
            "timings": {},
            "age_ms": ages,
        }
        # A silent source is distinguishable from a blocked downstream stage.
        if "rtp" in ages:
            result["stalled_stage"] = next(
                (k for k in _VIDEO_STAGES if ages.get(k, elapsed) >= _STALL_MS),
                None,
            )
        for name, values in samples.items():
            ordered = sorted(values)
            result["timings"][name] = {
                "p95": round(ordered[int(0.95 * (len(ordered) - 1))], 3),
                "max": round(ordered[-1], 3),
            }
        return result


class QualityLevel(enum.StrEnum):
    """Quality bands consumed by monitoring and adaptation."""

    GOOD = "good"
    FAIR = "fair"
    POOR = "poor"
    UNKNOWN = "unknown"


@dataclass
class QualitySample:
    """一次来自 RTCP 或本地统计的采样."""

    loss_rate: float = 0.0
    rtt_ms: float = 0.0
    jitter_ms: float = 0.0
    bitrate_kbps: float = 0.0
    audio_enabled: bool = True
    timestamp: float = field(default_factory=time.monotonic)
    available_mb: int | None = None
    memory_load: int | None = None
    cpu_busy: float | None = None
    capture_ms: float | None = None
    encode_ms: float | None = None
    actual_fps: float | None = None
    send_wait_ms: float = 0.0
    feedback_age: float | None = None
    activity_fps: float | None = None


class _MemoryStatus(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint32),
        ("load", ctypes.c_uint32),
        ("total", ctypes.c_uint64),
        ("available", ctypes.c_uint64),
        ("unused", ctypes.c_uint64 * 5),
    ]


class ResourceSample(TypedDict, total=False):
    """Only measurements available on this host and in this interval."""

    available_mb: int
    memory_load: int
    cpu_busy: float


class HostResources:
    """Per-session CPU deltas. Unsupported or unavailable metrics stay unknown."""

    def __init__(self) -> None:
        """Start without a CPU baseline."""
        self._previous: tuple[int, int] | None = None

    def sample(self) -> ResourceSample:
        """Collect memory independently of the CPU delta.

        Returns:
            The measurements the platform could provide.

        """
        if sys.platform != "win32":
            return {}
        result: ResourceSample = {}
        kernel = ctypes.windll.kernel32
        memory = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
        with suppress(OSError, AttributeError):
            if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
                result["available_mb"] = int(memory.available) >> 20
                result["memory_load"] = int(memory.load)
        idle, system, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        with suppress(OSError, AttributeError):
            if kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
                total = system.value + user.value  # Kernel time includes idle time.
                previous, self._previous = self._previous, (total, idle.value)
                if previous and total > previous[0]:
                    busy = 1 - (idle.value - previous[1]) / (total - previous[0])
                    result["cpu_busy"] = round(max(0, min(1, busy)) * 100, 1)
        return result


class QualitySnapshot(TypedDict):
    """同一采样的数值和对应的质量等级."""

    loss_rate: float
    rtt_ms: float
    jitter_ms: float
    bitrate_kbps: float
    quality: str


_FAIR_LIMITS = (0.01, 150, 30)
_POOR_LIMITS = (0.03, 300, 60)


def _level(sample: QualitySample) -> QualityLevel:
    for (loss, rtt, jitter), level in (
        (_POOR_LIMITS, QualityLevel.POOR),
        (_FAIR_LIMITS, QualityLevel.FAIR),
    ):
        if sample.loss_rate > loss or sample.rtt_ms > rtt or sample.jitter_ms > jitter:
            return level
    return QualityLevel.GOOD


class QualityStats:
    """滑动窗口统计及质量分级."""

    def __init__(self, window_s: float = 5.0) -> None:
        """以相同的窗口长度跟踪延迟、抖动和码率."""
        self.loss = LossTracker()
        self.latency = LatencyTracker(window_s)
        self.jitter = SlidingWindow(window_s)
        self.bitrate = SlidingWindow(window_s)
        self._lock = threading.Lock()

    # ---- 输入 ----
    def observe_packet(self, sequence: int, rtt_ms: float = 0.0) -> None:
        """同时记录包序号及可用的往返时延."""
        with self._lock:
            self.loss.observe(sequence)
            if rtt_ms:
                self.latency.observe(rtt_ms)

    def observe_jitter(self, jitter_ms: float) -> None:
        """记录抖动，单位毫秒."""
        with self._lock:
            self.jitter.add(jitter_ms)

    def observe_bitrate(self, kbps: float) -> None:
        """记录码率，单位千比特每秒."""
        with self._lock:
            self.bitrate.add(kbps)

    # ---- 输出 ----
    def sample(self, *, audio_enabled: bool = True) -> QualitySample:
        """读取当前指标，不清空计数.

        Returns:
            累计丢包率、窗口平均时延、抖动和码率组成的质量样本。

        """
        with self._lock:
            return QualitySample(
                loss_rate=self.loss.loss_rate,
                rtt_ms=self.latency.mean_ms,
                jitter_ms=self.jitter.mean(),
                bitrate_kbps=self.bitrate.mean(),
                audio_enabled=audio_enabled,
            )

    def level(self) -> QualityLevel:
        """按最差的一项指标判定质量.

        Returns:
            当前未舍入样本对应的质量等级。

        """
        return _level(self.sample())

    def snapshot(self) -> QualitySnapshot:
        """用同一个未舍入样本计算指标和等级.

        Returns:
            供显示使用的舍入数值和等级标识。

        """
        sample = self.sample()
        return {
            "loss_rate": round(sample.loss_rate, 4),
            "rtt_ms": round(sample.rtt_ms, 1),
            "jitter_ms": round(sample.jitter_ms, 1),
            "bitrate_kbps": round(sample.bitrate_kbps, 1),
            "quality": _level(sample).value,
        }

    def describe(self) -> str:
        """格式化当前质量快照.

        Returns:
            质量等级、丢包率、时延、抖动和码率的单行摘要。

        """
        data = self.snapshot()
        return (
            f"{data['quality']} loss={data['loss_rate'] * 100:.2f}% "
            f"rtt={data['rtt_ms']}ms jitter={data['jitter_ms']}ms "
            f"{data['bitrate_kbps']}kbps"
        )
