# Copyright (c) 2026 Elink contributors
"""参考时钟.

同步的正确顺序是「先有一个主时钟，再让各流向它看齐」：

- :class:`SystemClock` —— 单调墙钟，永远可用，作为兜底；
- :class:`StreamClock` —— 由某一流的时间戳驱动（音频通常做主机），
  内部对媒体时间做平滑，避免抖动传导给视频；
- :class:`ClockSynchronizer` —— 用往返时延估计对端时钟偏移（SR/RR 里的
  NTP 时间戳就是干这个的），供远端时间戳换算到本地时间轴。

所有时间都以「秒（float）」对外，内部按 ``time.monotonic()`` 计算，避免
系统时间被 NTP 调整时时间轴跳变。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from operator import itemgetter


class Clock:
    """以秒为单位的参考时钟."""

    def now(self) -> float:
        """读取当前时间，具体时间轴由时钟实现决定."""
        raise NotImplementedError

    def reset(self) -> None:
        """清空时钟的采样状态，无状态的系统时钟无需重置."""


class SystemClock(Clock):
    """系统单调时钟，不随系统时间调整而跳变."""

    def __init__(self) -> None:
        """使用本机单调时钟作为时间源."""
        self._monotonic = time.monotonic

    def now(self) -> float:
        """读取本机单调时钟.

        Returns:
            从系统单调时钟原点起算的秒数。

        """
        return self._monotonic()


@dataclass
class ClockSample:
    """同一时刻的媒体时间与本机单调时间，单位均为秒."""

    media_time: float
    local_time: float


class StreamClock(Clock):
    """由媒体时间戳推导的时钟.

    做法：收到带时间戳的帧时记录 ``(media_time, local_time)``，之后用
    ``media_time + (local_now - local_time) * rate`` 推算当前媒体时间。``rate`` 允许
    微调（常见 1.0 ± 0.01）以慢慢吃掉累积漂移，而不是突变。
    """

    def __init__(self, rate: float = 1.0, smoothing: float = 0.1) -> None:
        """设置媒体时间的推进速率和每次吸收的误差比例."""
        self.rate = rate
        self.smoothing = smoothing
        self._sample: ClockSample | None = None
        self._lock = threading.Lock()

    def update(self, media_time: float, local_time: float | None = None) -> None:
        """将媒体时间锚定到本机单调时间，并平滑后续采样的偏差."""
        with self._lock:
            local = time.monotonic() if local_time is None else local_time
            sample = self._sample
            if sample is None:
                self._sample = ClockSample(media_time, local)
                return
            predicted = sample.media_time + (local - sample.local_time) * self.rate
            sample.media_time = predicted + (media_time - predicted) * self.smoothing
            sample.local_time = local

    def now(self) -> float:
        """以最后一个采样点和播放速率推算媒体时间.

        Returns:
            当前媒体时间（秒），首个样本到达前为零。

        """
        with self._lock:
            sample = self._sample
            if sample is None:
                return 0.0
            return sample.media_time + (time.monotonic() - sample.local_time) * self.rate

    @property
    def started(self) -> bool:
        """是否已收到起始时间戳."""
        with self._lock:
            return self._sample is not None

    def reset(self) -> None:
        """丢弃时间锚点，下一帧将建立新的媒体时间轴."""
        with self._lock:
            self._sample = None


class ClockSynchronizer:
    """估计「对端时钟 - 本地时钟」的偏移.

    输入是 RTCP SR 里的 (NTP 时间戳, RTP 时间戳) 与本地收到时刻，
    输出是偏移量；多次采样取最小 RTT 的那次（RTT 越小，偏移估计越准）。
    """

    def __init__(self, max_samples: int = 32) -> None:
        """限制参与偏移估计的最近样本数量."""
        self.max_samples = max_samples
        self._samples: deque[tuple[float, float]] = deque()  # (rtt, offset)
        self._lock = threading.Lock()

    def observe(
        self,
        remote_ntp: float,
        local_receive: float,
        round_trip: float = 0.0,
    ) -> float:
        """按半个往返时延补偿传播时间.

        Returns:
            此次估计的偏移秒数，正值表示对端时钟领先。

        """
        offset = remote_ntp - local_receive + round_trip / 2
        with self._lock:
            self._samples.append((round_trip, offset))
            if len(self._samples) > self.max_samples:
                self._samples.popleft()
        return offset

    @property
    def offset(self) -> float:
        """返回窗口内往返时延最小的首个样本的偏移."""
        with self._lock:
            if not self._samples:
                return 0.0
            return min(self._samples, key=itemgetter(0))[1]

    def to_local(self, remote_time: float) -> float:
        """把对端时间戳换算到本地时间轴.

        Returns:
            扣除估计偏移后的本地时间（秒）。

        """
        return remote_time - self.offset
