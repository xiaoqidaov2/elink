# Copyright (c) 2026 Elink contributors
"""管线与控制事件定义.

事件只承载「发生了什么」，不承载回调逻辑；消费方在自己的线程内处理。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from backend.control_channel.protocol import Message


@dataclass(frozen=True)
class Event:
    """事件基类，保留消息的原始类型以供订阅方分派."""

    timestamp: float = field(default_factory=time.monotonic)
    payload: Message = field(default_factory=dict[str, object])

    @property
    def name(self) -> str:
        """返回事件类名，供日志使用."""
        return type(self).__name__


@dataclass(frozen=True)
class PipelineStarted(Event):
    """指定管线开始处理媒体."""

    stage: str = ""


@dataclass(frozen=True)
class PipelineStopped(Event):
    """指定管线停止及停止原因."""

    stage: str = ""
    reason: str = ""


@dataclass(frozen=True)
class PipelineError(Event):
    """标记异常发生的管线阶段."""

    stage: str = ""
    message: str = ""


@dataclass(frozen=True)
class FrameDropped(Event):
    """视频帧因队列满或帧率限制被跳过，音频不走此路径."""

    reason: str = "queue_full"


@dataclass(frozen=True)
class StatsReport(Event):
    """周期性统计快照."""

    stats: dict[str, object] = field(default_factory=dict[str, object])
