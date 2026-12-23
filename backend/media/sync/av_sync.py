# Copyright (c) 2026 Elink contributors
"""音视频同步.

以主时钟为基准（默认音频，因为人耳对音频抖动更敏感）：

- 帧的媒体时间早于主时钟超过 ``drop_threshold`` → 直接丢（追不上就不追了）；
- 早但没超过阈值 → 不等，立刻送（轻微提前人眼察觉不到）；
- 晚于主时钟 → 等到该显示的时刻，最多等 ``max_wait``，超时也送。

视频丢帧策略独立于 QoS：这里只处理「时间上来不及」的帧，
网络丢包导致的数据缺失由 ``qos`` 负责。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.logging.logger import get_logger
from backend.media.sync.clock import SystemClock

if TYPE_CHECKING:
    from backend.media.frame import Frame
    from backend.media.sync.clock import Clock

logger = get_logger(__name__)


@dataclass
class SyncStats:
    """送显、丢帧和实际等待时长的累计值."""

    presented: int = 0
    dropped_late: int = 0
    waited_ms_total: float = 0.0

    def summary(self) -> str:
        """按全部送显帧计算平均等待时间.

        Returns:
            送显数、迟到丢帧数与平均等待毫秒数的摘要。

        """
        average_wait = self.waited_ms_total / self.presented if self.presented else 0.0
        return f"送显={self.presented} 迟到丢弃={self.dropped_late} 平均等待={average_wait:.1f}ms"


class AVSynchronizer:
    """按主时钟决定「立刻送 / 等一会 / 丢弃」."""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        drop_threshold_ms: float = 200.0,
        max_wait_ms: float = 100.0,
    ) -> None:
        """使用与帧时间戳同一时间轴的时钟，阈值和等待上限均为毫秒."""
        self.clock = SystemClock() if clock is None else clock
        self.drop_threshold_ms = drop_threshold_ms
        self.max_wait_ms = max_wait_ms
        self.stats = SyncStats()

    def wait_until(self, frame: Frame) -> bool:
        """检查帧时间，必要时等待到显示时刻或等待上限.

        Returns:
            True 表示这一帧应该送显，False 表示已丢弃。

        """
        diff_ms = (frame.seconds - self.clock.now()) * 1000.0

        if diff_ms < -self.drop_threshold_ms:
            self.stats.dropped_late += 1
            logger.debug("丢帧: 迟到 %.1fms", -diff_ms)
            return False

        wait_s = min(diff_ms, self.max_wait_ms) / 1000.0
        if wait_s > 0:
            # 媒体时钟可能正在校准，实际等待时长只用本机性能计数器测量。
            begin = time.perf_counter()
            while (elapsed := time.perf_counter() - begin) < wait_s:
                time.sleep(min(wait_s - elapsed, 0.01))
            self.stats.waited_ms_total += elapsed * 1000

        self.stats.presented += 1
        return True
