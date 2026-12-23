# Copyright (c) 2026 Elink contributors
"""时间基与时间戳换算.

``Timebase(num, den)`` 表示「1 个 tick = num/den 秒」，例如 MPEG-TS 的
``Timebase(1, 90000)``。所有跨模块传递的时间戳都必须带上它的时间基，
禁止裸数字跨层流动。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Timebase:
    """以正整数之比表示每个 tick 的秒数."""

    num: int = 1
    den: int = 90_000

    def __post_init__(self) -> None:
        """检查时间基能否表示正的时间间隔.

        Raises:
            ValueError: 分子或分母不是正数。

        """
        if self.num <= 0 or self.den <= 0:
            message = f"非法时间基: {self.num}/{self.den}"
            raise ValueError(message)

    # ---- 工厂 ----
    @classmethod
    def mpegts(cls) -> Timebase:
        """构造 MPEG-TS / PES 时间基.

        Returns:
            每秒 90,000 个 tick 的时间基。

        """
        return cls(1, 90_000)

    @classmethod
    def microseconds(cls) -> Timebase:
        """构造微秒时间基.

        Returns:
            每秒 1,000,000 个 tick 的时间基。

        """
        return cls(1, 1_000_000)

    @classmethod
    def milliseconds(cls) -> Timebase:
        """构造毫秒时间基.

        Returns:
            每秒 1,000 个 tick 的时间基。

        """
        return cls(1, 1_000)

    # ---- 换算 ----
    def seconds(self, ticks: int) -> float:
        """将 tick 数换算成秒.

        Returns:
            在本时间基下经过的秒数。

        """
        return ticks * self.num / self.den

    def ticks(self, seconds: float) -> int:
        """将秒数换算成 tick 数.

        Returns:
            最接近给定时长的整数 tick 数，正好居中时取偶数。

        """
        return round(seconds * self.den / self.num)

    def rescale(self, ticks: int, target: Timebase) -> int:
        """把本时间基下的 ticks 换算到目标时间基.

        Returns:
            目标时间基下最接近的整数 tick 数，正好居中时取偶数。

        """
        if target == self:
            return ticks
        return round(ticks * self.num * target.den / (self.den * target.num))

    def duration_ticks(self, other: Timebase) -> int:
        """按本时间基取一秒内完整的 tick 再换算.

        Returns:
            这段时长在另一时间基下的 tick 数。

        """
        return self.rescale(self.den // self.num, other)

    def __str__(self) -> str:
        """显示时间基.

        Returns:
            未约分的分子/分母字符串。

        """
        return f"{self.num}/{self.den}"


TIMEBASE_90K = Timebase.mpegts()
