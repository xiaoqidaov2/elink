# Copyright (c) 2026 Elink contributors
"""重连策略.

指数退避 + 抖动（jitter）是必须的：客户端同时掉线时，没有抖动会导致
「一起重连、一起再被打回」，形成同步冲击（thundering herd）。

另外两个细节：

- **上限有界**：退避上限不能太长，否则一次短暂网络抖动会让用户等几分钟；
- **成功即重置**：连接稳定一段时间后才清零重试计数，避免「连上就掉」的
  情况被误判为已恢复。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from secrets import SystemRandom

from backend.logging.logger import get_logger

logger = get_logger(__name__)
_JITTER = SystemRandom()


@dataclass
class BackoffPolicy:
    """指数退避及稳定连接后的重置条件."""

    initial_s: float = 1.0
    max_s: float = 30.0
    multiplier: float = 2.0
    jitter: float = 0.3
    #: 连接稳定这么久之后才认为「真的恢复了」
    stable_reset_s: float = 30.0
    #: 0 表示无限重试
    max_attempts: int = 0

    def delay_for(self, attempt: int) -> float:
        """计算从第 1 次开始的退避时间，不消耗重试机会.

        Returns:
            先限制基础退避时间，再叠加随机抖动后的秒数。

        """
        try:
            base = min(self.max_s, self.initial_s * math.pow(self.multiplier, max(0, attempt - 1)))
        except OverflowError:
            # 无限重试时，指数可能超过浮点数范围，但等待时间仍有上限。
            base = self.max_s if self.initial_s else 0.0
        if self.jitter <= 0:
            return base
        spread = base * self.jitter
        return max(0.0, base + _JITTER.uniform(-spread, spread))


@dataclass
class ReconnectManager:
    """记录重试次数并给出下一次等待时间."""

    policy: BackoffPolicy = field(default_factory=BackoffPolicy)
    attempts: int = 0
    last_connected_at: float | None = None
    _next_at: float = 0.0

    def reset(self) -> None:
        """清除已消耗的重试次数和等待期限."""
        self.attempts = 0
        self._next_at = 0.0

    def on_connected(self) -> None:
        """记录稳定期起点，暂时保留之前的重试计数."""
        self.last_connected_at = time.monotonic()
        logger.debug("重连计数保持 %d，等待稳定期后再清零", self.attempts)

    def on_disconnected(self) -> None:
        """断线时仅在上次连接达到稳定期后重置计数."""
        if (
            self.last_connected_at is not None
            and time.monotonic() - self.last_connected_at >= self.policy.stable_reset_s
        ):
            logger.debug("连接曾稳定 %.0fs，重置重连计数", self.policy.stable_reset_s)
            self.reset()
        self.last_connected_at = None

    def should_retry(self) -> bool:
        """判断是否仍可重试，次数上限为零表示不限次数.

        Returns:
            尚未达到重试次数上限时为 True。

        """
        limit = self.policy.max_attempts
        return not limit or self.attempts < limit

    def next_delay(self) -> float:
        """消耗一次重试机会并设置等待期限.

        Returns:
            等待秒数；重试机会已耗尽时返回 -1。

        """
        if not self.should_retry():
            logger.warning("重连次数已达上限 %d", self.policy.max_attempts)
            return -1.0
        self.attempts += 1
        delay = self.policy.delay_for(self.attempts)
        self._next_at = time.monotonic() + delay
        logger.info("第 %d 次重连将在 %.1fs 后开始", self.attempts, delay)
        return delay

    def sleep(self) -> bool:
        """等待下一次重连，分片休眠以响应重置.

        Returns:
            等待结束时返回 True，重试机会已耗尽时返回 False。

        """
        if self.next_delay() < 0:
            return False
        while remaining := self.remaining_s():
            time.sleep(min(0.2, remaining))
        return True

    def remaining_s(self) -> float:
        """返回距最近一次重试期限的秒数，期限已到则为零.

        Returns:
            非负的剩余等待秒数。

        """
        return max(0.0, self._next_at - time.monotonic())
