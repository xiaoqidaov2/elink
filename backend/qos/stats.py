"""质量统计与质量分级。

把「丢包 / 抖动 / 时延 / 码率」合成一个可读的质量等级，供 UI 显示与
告警阈值判断。分级阈值参考 ITU-T G.114 与常见实时通信经验值：

- 良好：丢包 <1%、RTT <150ms、抖动 <30ms；
- 一般：丢包 <3%、RTT <300ms、抖动 <60ms；
- 较差：其余（应触发降码率或降分辨率）。
"""

from __future__ import annotations

import ctypes
import enum
import sys
import threading
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field

from backend.metrics.stats import LatencyTracker, LossTracker, SlidingWindow


class VideoMetrics:
    """One local clock and sampling boundary for all threads of a video session."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = {}
        self._counts = Counter()
        self._samples = defaultdict(lambda: deque(maxlen=512))

    def record(self, stage=None, pts=None, *, counts=None, **timings):
        with self._lock:
            if stage:
                now = time.perf_counter()
                if stage in self._last:
                    self._samples[stage + '_gap_ms'].append((now - self._last[stage][0]) * 1000)
                self._last[stage] = now, pts
                self._counts[stage] += 1
            if counts:
                self._counts.update(counts)
            for name, value in timings.items():
                self._samples[name].append(value)

    def snapshot(self, seconds):
        with self._lock:
            counts, self._counts = self._counts, Counter()
            samples, self._samples = self._samples, defaultdict(lambda: deque(maxlen=512))
            pts = {stage: stamp for stage, (_, stamp) in self._last.items() if counts[stage]}
        result = {'seconds': round(seconds, 4), 'counts': dict(counts), 'last_pts': pts,
                  'fps': {stage: round(counts[stage] / seconds, 2) for stage in pts},
                  'timings': {}}
        for name, values in samples.items():
            ordered = sorted(values)
            result['timings'][name] = {'p95': round(ordered[int(.95 * (len(ordered) - 1))], 3),
                                       'max': round(ordered[-1], 3)}
        return result


class QualityLevel(str, enum.Enum):
    GOOD = "good"
    FAIR = "fair"
    POOR = "poor"
    UNKNOWN = "unknown"


@dataclass
class QualitySample:
    """一次采样（来自 RTCP 或本地统计）。"""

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


class _MemoryStatus(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                ("unused", ctypes.c_uint64 * 5)]


class HostResources:
    """Per-session CPU deltas. Unsupported or unavailable metrics stay unknown."""

    def __init__(self):
        self._previous = None

    def sample(self):
        if sys.platform != "win32":
            return {}
        result = {}
        kernel = ctypes.windll.kernel32
        memory = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
        try:
            if kernel.GlobalMemoryStatusEx(ctypes.byref(memory)):
                result.update(available_mb=memory.available >> 20, memory_load=memory.load)
        except (OSError, AttributeError):
            pass
        idle, system, user = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
        try:
            if kernel.GetSystemTimes(ctypes.byref(idle), ctypes.byref(system), ctypes.byref(user)):
                total = system.value + user.value  # Kernel time includes idle time.
                previous, self._previous = self._previous, (total, idle.value)
                if previous and total > previous[0]:
                    busy = 1 - (idle.value - previous[1]) / (total - previous[0])
                    result["cpu_busy"] = round(max(0, min(1, busy)) * 100, 1)
        except (OSError, AttributeError):
            pass
        return result


class QualityStats:
    """滑动窗口统计 + 质量分级。"""

    def __init__(self, window_s: float = 5.0) -> None:
        self.loss = LossTracker()
        self.latency = LatencyTracker(window_s)
        self.jitter = SlidingWindow(window_s)
        self.bitrate = SlidingWindow(window_s)
        self._lock = threading.Lock()

    # ---- 输入 ----
    def observe_packet(self, sequence: int, rtt_ms: float = 0.0) -> None:
        self.loss.observe(sequence)
        if rtt_ms:
            self.latency.observe(rtt_ms)

    def observe_jitter(self, jitter_ms: float) -> None:
        self.jitter.add(jitter_ms)

    def observe_bitrate(self, kbps: float) -> None:
        self.bitrate.add(kbps)

    # ---- 输出 ----
    def sample(self, *, audio_enabled: bool = True) -> QualitySample:
        return QualitySample(
            loss_rate=self.loss.loss_rate,
            rtt_ms=self.latency.mean_ms,
            jitter_ms=self.jitter.mean(),
            bitrate_kbps=self.bitrate.mean(),
            audio_enabled=audio_enabled,
        )

    def level(self) -> QualityLevel:
        sample = self.sample()
        if sample.loss_rate > 0.03 or sample.rtt_ms > 300 or sample.jitter_ms > 60:
            return QualityLevel.POOR
        if sample.loss_rate > 0.01 or sample.rtt_ms > 150 or sample.jitter_ms > 30:
            return QualityLevel.FAIR
        return QualityLevel.GOOD

    def snapshot(self) -> dict[str, float]:
        sample = self.sample()
        return {
            "loss_rate": round(sample.loss_rate, 4),
            "rtt_ms": round(sample.rtt_ms, 1),
            "jitter_ms": round(sample.jitter_ms, 1),
            "bitrate_kbps": round(sample.bitrate_kbps, 1),
            "quality": self.level().value,
        }

    def describe(self) -> str:
        data = self.snapshot()
        return (
            f"{data['quality']} loss={data['loss_rate'] * 100:.2f}% "
            f"rtt={data['rtt_ms']}ms jitter={data['jitter_ms']}ms "
            f"{data['bitrate_kbps']}kbps"
        )
