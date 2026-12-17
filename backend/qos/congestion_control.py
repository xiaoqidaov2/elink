"""拥塞控制（类 GCC 的 AIMD + 延迟梯度判据）。

判据用两条，缺一不可：

1. **丢包**：>10% 强烈拥塞（大幅降），3%~10% 轻度拥塞（小幅降）；
2. **延迟梯度**：排队时延持续上升，即使没丢包也要降——这是链路开始堆积的
   最早信号，等丢包就晚了。

升码率只在「低丢包 + 延迟平稳」时做，而且逐步上升：
乘性下降 / 加性上升，是实时媒体里最稳的组合。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from backend.logging.logger import get_logger
from backend.qos.bitrate import Allocation, BitrateAllocator
from backend.qos.stats import QualitySample

logger = get_logger(__name__)


@dataclass
class CongestionState:
    """控制器当前状态（便于日志与调试）。"""

    target_kbps: float = 1000.0
    loss_rate: float = 0.0
    rtt_ms: float = 0.0
    delay_trend: float = 0.0
    last_action: str = "init"
    history: list[str] = field(default_factory=list)

    def describe(self) -> str:
        return (
            f"target={self.target_kbps:.0f}k loss={self.loss_rate * 100:.1f}% "
            f"rtt={self.rtt_ms:.0f}ms trend={self.delay_trend:+.2f} action={self.last_action}"
        )


class CongestionController:
    """根据 RTCP/质量样本调整目标码率。"""

    def __init__(
        self,
        initial_kbps: float = 1500.0,
        min_kbps: float = 200.0,
        max_kbps: float = 8000.0,
        increase_step_kbps: float = 40.0,
        high_loss: float = 0.10,
        mild_loss: float = 0.03,
        delay_threshold_ms: float = 30.0,
    ) -> None:
        self.min_kbps = min_kbps
        self.max_kbps = max_kbps
        self.increase_step_kbps = increase_step_kbps
        self.high_loss = high_loss
        self.mild_loss = mild_loss
        self.delay_threshold_ms = delay_threshold_ms
        self.state = CongestionState(target_kbps=initial_kbps)
        self.allocator = BitrateAllocator()
        self._trend_history: list[float] = []

    def on_sample(self, sample: QualitySample) -> Allocation:
        """喂入一次质量样本，返回本次的码率分配。"""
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
        logger.debug("拥塞控制: %s -> %s", state.describe(), allocation.describe())
        return allocation

    def _update_trend(self, jitter_ms: float) -> float:
        """用抖动的一阶差分近似排队延迟梯度。"""
        self._trend_history.append(jitter_ms)
        del self._trend_history[:-8]
        if len(self._trend_history) < 3:
            return 0.0
        return self._trend_history[-1] - self._trend_history[0]

    def reset(self) -> None:
        self.state = CongestionState(target_kbps=(self.min_kbps + self.max_kbps) / 2)
        self._trend_history.clear()
        self.allocator.reset()


class VideoAdaptation:
    """Host-only decisions at one-second intervals. The caller owns applied values."""

    def __init__(self, fps: float, kbps: int):
        self.target_fps, self.target_kbps = fps, kbps
        self._network = self._resource = self._stable = 0
        self._cooldown_until = 0.0
        self._base_rtt = self._base_jitter = None
        self._recent_fps = deque(maxlen=4)
        self._last_rate = None
        self._fps_probe = None
        self._fps_retry_at = 0.0
        self.hold_reason = None

    def decide(self, sample: QualitySample, fps: float, kbps: int):
        period = 1000 / fps
        low_memory = (sample.available_mb is not None and sample.available_mb < 1536) or (
            sample.memory_load or 0
        ) >= 92
        busy = low_memory or (sample.cpu_busy or 0) >= 90
        demand = min(fps, sample.activity_fps or fps)
        slow = max(sample.capture_ms or 0, sample.encode_ms or 0) > 1000 / demand
        if self._last_rate != (fps, kbps, demand):
            self._recent_fps.clear()
            self._last_rate = (fps, kbps, demand)
        if sample.actual_fps is not None:
            self._recent_fps.append(sample.actual_fps)
        # One frame straddling the sampling boundary costs 20% at 5 fps.
        behind = (
            sample.actual_fps is not None
            and (
                sum(self._recent_fps) / len(self._recent_fps) if demand <= 12 else sample.actual_fps
            )
            < demand * 0.85
        )
        resource = (busy and (slow or behind)) or (slow and behind)

        fresh = sample.feedback_age == 0
        stale = sample.feedback_age is not None and sample.feedback_age >= 4
        congested = stale or sample.send_wait_ms > max(50, 2 * period)
        if fresh:
            if sample.rtt_ms > 0:
                self._base_rtt = min(self._base_rtt or sample.rtt_ms, sample.rtt_ms)
                congested |= sample.rtt_ms > max(150, self._base_rtt + 80)
            if self._base_jitter is None:
                self._base_jitter = sample.jitter_ms
            congested |= sample.loss_rate > 0.03 or sample.jitter_ms > self._base_jitter + max(
                30, period
            )
            self._base_jitter += 0.1 * (sample.jitter_ms - self._base_jitter)

        self._resource = self._resource + 1 if resource else 0
        if congested or fresh or stale:
            self._network = self._network + 1 if congested else 0
        self.hold_reason = (
            "feedback"
            if stale or sample.feedback_age is None
            else "network"
            if congested
            else "busy"
            if busy
            else "slow"
            if slow
            else "behind"
            if behind
            else "no-fps"
            if sample.actual_fps is None
            else None
        )
        if self.hold_reason:
            self._stable = 0
        elif fresh and sample.actual_fps is not None:
            self._stable += 1

        if sample.timestamp < self._cooldown_until:
            self.hold_reason = self.hold_reason or "cooldown"
            return None
        new_fps, new_kbps = fps, kbps
        if self._network >= 2 or self._resource >= 2:
            reason = "network" if self._network >= 2 else "resource"
            # A failed FPS probe should not ratchet down bitrate on every retry.
            if (
                reason == "resource"
                and self._fps_probe
                and fps == self._fps_probe[1]
                and sample.timestamp <= self._fps_probe[2]
            ):
                new_fps = self._fps_probe[0]
                self._fps_retry_at = sample.timestamp + 30
                reason = "rollback"
            else:
                if reason == "resource" or kbps < self.target_kbps or kbps <= 300:
                    new_fps = max(5, round(fps * 0.75))
                new_kbps = max(300, round(kbps * (0.65 if reason == "network" else 0.8)))
            self._fps_probe = None
        elif self._stable >= 6:
            reason = "recover"
            if fps < self.target_fps and sample.timestamp >= self._fps_retry_at:
                new_fps = min(self.target_fps, round(fps / 0.75))
                self._fps_probe = (fps, new_fps, sample.timestamp + 6)
            else:
                new_kbps = min(self.target_kbps, round(kbps * 1.25))
                if fps < self.target_fps and new_kbps == kbps:
                    self.hold_reason = "fps-cooldown"
        else:
            return None
        if (new_fps, new_kbps) == (fps, kbps):
            return None
        self._network = self._resource = self._stable = 0
        self._cooldown_until = sample.timestamp + 3
        return new_fps, new_kbps, reason


class FixedRateController:
    """固定码率（调试/局域网用），保持与 ``CongestionController`` 相同的接口。"""

    def __init__(self, video_kbps: int = 4000, audio_kbps: int = 64) -> None:
        self.video_kbps = video_kbps
        self.audio_kbps = audio_kbps
        self.state = CongestionState(target_kbps=float(video_kbps + audio_kbps))

    def on_sample(self, sample: QualitySample) -> Allocation:
        self.state.loss_rate = sample.loss_rate
        self.state.last_action = "fixed"
        return Allocation(video_kbps=self.video_kbps, audio_kbps=self.audio_kbps, overhead_kbps=0)

    def reset(self) -> None:
        pass
