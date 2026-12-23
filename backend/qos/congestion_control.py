# Copyright (c) 2026 Elink contributors
"""拥塞控制（类 GCC 的 AIMD + 延迟梯度判据）.

判据用两条，缺一不可：

1. **丢包**：>10% 强烈拥塞（大幅降），3%~10% 轻度拥塞（小幅降）；
2. **延迟梯度**：排队时延持续上升，即使没丢包也要降——这是链路开始堆积的
   最早信号，等丢包就晚了。

升码率只在「低丢包 + 延迟平稳」时做，而且逐步上升：
乘性下降 / 加性上升，是实时媒体里最稳的组合。
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import InitVar, dataclass, field
from typing import TYPE_CHECKING, Literal

from backend.logging.logger import get_logger
from backend.qos.bitrate import BitrateAllocator

if TYPE_CHECKING:
    from backend.qos.bitrate import Allocation
    from backend.qos.stats import QualitySample

logger = get_logger(__name__)
_MIN_TREND_SAMPLES = 3
_MILD_LOSS = 0.03


@dataclass
class CongestionState:
    """控制器当前状态（便于日志与调试）."""

    target_kbps: float = 1000.0
    loss_rate: float = 0.0
    rtt_ms: float = 0.0
    delay_trend: float = 0.0
    last_action: str = "init"
    history: list[str] = field(default_factory=list[str])

    def describe(self) -> str:
        """格式化控制器状态.

        Returns:
            当前码率、丢包率、时延与调节动作摘要。

        """
        return (
            f"target={self.target_kbps:.0f}k loss={self.loss_rate * 100:.1f}% "
            f"rtt={self.rtt_ms:.0f}ms trend={self.delay_trend:+.2f} action={self.last_action}"
        )


@dataclass(eq=False, repr=False)
class CongestionController:
    """根据 RTCP/质量样本调整目标码率."""

    initial_kbps: InitVar[float] = 1500.0
    min_kbps: float = 200.0
    max_kbps: float = 8000.0
    increase_step_kbps: float = 40.0
    high_loss: float = 0.10
    mild_loss: float = _MILD_LOSS
    delay_threshold_ms: float = 30.0

    def __post_init__(self, initial_kbps: float) -> None:
        """Seed the controller and bitrate history for the first report."""
        self.state = CongestionState(target_kbps=initial_kbps)
        self.allocator = BitrateAllocator()
        self._trend_history: deque[float] = deque(maxlen=8)

    def on_sample(self, sample: QualitySample) -> Allocation:
        """根据丢包和抖动趋势调节目标码率.

        Returns:
            受音频预算和视频步进限制的实际分配结果。

        """
        state = self.state
        state.loss_rate = sample.loss_rate
        state.rtt_ms = sample.rtt_ms
        state.delay_trend = self._update_trend(sample.jitter_ms)

        if sample.loss_rate > self.high_loss:
            state.target_kbps *= 0.7
            state.last_action = "decrease-high-loss"
        elif sample.loss_rate > self.mild_loss:
            state.target_kbps *= 0.9
            state.last_action = "decrease-mild-loss"
        elif state.delay_trend > self.delay_threshold_ms:
            state.target_kbps *= 0.85
            state.last_action = "decrease-delay"
        else:
            state.target_kbps += self.increase_step_kbps
            state.last_action = "increase"

        state.target_kbps = max(self.min_kbps, min(self.max_kbps, state.target_kbps))
        state.history.append(state.last_action)
        del state.history[:-32]

        allocation = self.allocator.allocate(state.target_kbps, audio_enabled=sample.audio_enabled)
        if logger.isEnabledFor(logging.DEBUG):
            logger.debug("拥塞控制: %s -> %s", state.describe(), allocation.describe())
        return allocation

    def _update_trend(self, jitter_ms: float) -> float:
        """以最近一组抖动样本的首尾差近似排队延迟梯度.

        Returns:
            窗口内的抖动增量（毫秒），样本不足时为零。

        """
        self._trend_history.append(jitter_ms)
        if len(self._trend_history) < _MIN_TREND_SAMPLES:
            return 0.0
        return self._trend_history[-1] - self._trend_history[0]

    def reset(self) -> None:
        """清空趋势记录，从码率上下限的中点重新采样."""
        self.state = CongestionState(target_kbps=(self.min_kbps + self.max_kbps) / 2)
        self._trend_history.clear()
        self.allocator.reset()


_AdaptationReason = Literal["network", "resource", "rollback", "recover"]
_Adaptation = tuple[float, int, _AdaptationReason]
_MIN_AVAILABLE_MB = 1536
_MAX_MEMORY_LOAD = 92
_MAX_CPU_BUSY = 90
_FEEDBACK_EXPIRY_S = 4
_PRESSURE_SAMPLES = 2
_RECOVERY_SAMPLES = 6
_LOW_FPS = 12
_MIN_FPS = 5
_MIN_KBPS = 300


def _host_busy(sample: QualitySample) -> bool:
    return (
        (sample.available_mb is not None and sample.available_mb < _MIN_AVAILABLE_MB)
        or (sample.memory_load or 0) >= _MAX_MEMORY_LOAD
        or (sample.cpu_busy or 0) >= _MAX_CPU_BUSY
    )


class VideoAdaptation:
    """Host-only decisions at one-second intervals. The caller owns applied values."""

    def __init__(self, fps: float, kbps: int) -> None:
        """Keep user targets separate from the currently applied limits."""
        self.target_fps, self.target_kbps = fps, kbps
        self._network = self._resource = self._stable = 0
        self._cooldown_until = 0.0
        self._base_rtt: float | None = None
        self._base_jitter: float | None = None
        self._recent_fps: deque[float] = deque(maxlen=4)
        self._last_rate: tuple[float, int, float] | None = None
        self._fps_probe: tuple[float, float, float] | None = None
        self._fps_retry_at = 0.0
        self.hold_reason: str | None = None

    def decide(self, sample: QualitySample, fps: float, kbps: int) -> _Adaptation | None:
        """Select the next rate after observing one sample at the applied rate.

        Returns:
            The new FPS, bitrate and reason, or None to retain the applied rate.

        """
        self._observe(sample, fps, kbps)
        if sample.timestamp < self._cooldown_until:
            self.hold_reason = self.hold_reason or "cooldown"
            return None
        if self._network >= _PRESSURE_SAMPLES or self._resource >= _PRESSURE_SAMPLES:
            decision = self._decrease(fps, kbps, sample.timestamp)
        elif self._stable >= _RECOVERY_SAMPLES:
            decision = self._recover(fps, kbps, sample.timestamp)
        else:
            return None
        if decision[0] == fps and decision[1] == kbps:
            return None
        self._network = self._resource = self._stable = 0
        self._cooldown_until = sample.timestamp + 3
        return decision

    def _observe(self, sample: QualitySample, fps: float, kbps: int) -> None:
        local_hold = self._observe_host(sample, fps, kbps)
        network_hold = self._observe_network(sample, fps)
        self.hold_reason = network_hold or local_hold
        if self.hold_reason is not None:
            self._stable = 0
        elif sample.feedback_age == 0:
            self._stable += 1

    def _observe_host(self, sample: QualitySample, fps: float, kbps: int) -> str | None:
        demand = min(fps, sample.activity_fps or fps)
        busy = _host_busy(sample)
        slow = max(sample.capture_ms or 0, sample.encode_ms or 0) > 1000 / demand
        behind = self._behind((fps, kbps, demand), sample.actual_fps)
        # One symptom blocks recovery. Two are required to cut the budget.
        self._resource = self._resource + 1 if busy + slow + behind >= _PRESSURE_SAMPLES else 0
        if busy:
            return "busy"
        if slow:
            return "slow"
        if behind:
            return "behind"
        return "no-fps" if sample.actual_fps is None else None

    def _observe_network(self, sample: QualitySample, fps: float) -> str | None:
        age = sample.feedback_age
        fresh = age == 0
        stale = age is not None and age >= _FEEDBACK_EXPIRY_S
        congested = self._congested(sample, 1000 / fps, fresh=fresh, stale=stale)
        if congested:
            self._network += 1
        elif fresh:
            self._network = 0
        if age is None or stale:
            return "feedback"
        return "network" if congested else None

    def _behind(self, rate: tuple[float, int, float], actual_fps: float | None) -> bool:
        if self._last_rate != rate:
            self._recent_fps.clear()
            self._last_rate = rate
        if actual_fps is None:
            return False
        self._recent_fps.append(actual_fps)
        # One frame straddling the sampling boundary costs 20% at 5 fps.
        demand = rate[2]
        measured = (
            sum(self._recent_fps) / len(self._recent_fps) if demand <= _LOW_FPS else actual_fps
        )
        return measured < demand * 0.85

    def _congested(self, sample: QualitySample, period: float, *, fresh: bool, stale: bool) -> bool:
        congested = stale or sample.send_wait_ms > max(50, 2 * period)
        if not fresh:
            return congested
        if sample.rtt_ms > 0:
            self._base_rtt = min(self._base_rtt or sample.rtt_ms, sample.rtt_ms)
            congested |= sample.rtt_ms > max(150, self._base_rtt + 80)
        jitter = sample.jitter_ms if self._base_jitter is None else self._base_jitter
        congested |= sample.loss_rate > _MILD_LOSS or sample.jitter_ms > jitter + max(30, period)
        self._base_jitter = jitter + 0.1 * (sample.jitter_ms - jitter)
        return congested

    def _decrease(self, fps: float, kbps: int, now: float) -> _Adaptation:
        network = self._network >= _PRESSURE_SAMPLES
        probe, self._fps_probe = self._fps_probe, None
        # A failed FPS probe should not ratchet down bitrate on every retry.
        if not network and probe and fps == probe[1] and now <= probe[2]:
            self._fps_retry_at = now + 30
            return probe[0], kbps, "rollback"
        reduce_fps = not network or kbps < self.target_kbps or kbps <= _MIN_KBPS
        new_fps = max(_MIN_FPS, round(fps * 0.75)) if reduce_fps else fps
        new_kbps = max(_MIN_KBPS, round(kbps * (0.65 if network else 0.8)))
        return new_fps, new_kbps, "network" if network else "resource"

    def _recover(self, fps: float, kbps: int, now: float) -> _Adaptation:
        if fps < self.target_fps and now >= self._fps_retry_at:
            new_fps = min(self.target_fps, round(fps / 0.75))
            self._fps_probe = (fps, new_fps, now + 6)
            return new_fps, kbps, "recover"
        new_kbps = min(self.target_kbps, round(kbps * 1.25))
        if fps < self.target_fps and new_kbps == kbps:
            self.hold_reason = "fps-cooldown"
        return fps, new_kbps, "recover"
