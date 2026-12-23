# Copyright (c) 2026 Elink contributors
"""会话状态机.

迁移表定义合法的状态变化。重复进入当前状态不写历史，也不重复通知监听者。
"""

from __future__ import annotations

import enum
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

logger = get_logger(__name__)


class SessionState(enum.StrEnum):
    """会话生命周期阶段，只有 CLOSED 是终态."""

    IDLE = "idle"
    CONNECTING = "connecting"
    NEGOTIATING = "negotiating"
    STREAMING = "streaming"
    RECONNECTING = "reconnecting"
    CLOSED = "closed"
    FAILED = "failed"


_INACTIVE = frozenset({SessionState.IDLE, SessionState.CLOSED, SessionState.FAILED})


_TRANSITIONS: dict[SessionState, frozenset[SessionState]] = {
    SessionState.IDLE: frozenset({SessionState.CONNECTING, SessionState.CLOSED}),
    SessionState.CONNECTING: frozenset({
        SessionState.NEGOTIATING,
        SessionState.RECONNECTING,
        SessionState.FAILED,
        SessionState.CLOSED,
    }),
    SessionState.NEGOTIATING: frozenset({
        SessionState.STREAMING,
        SessionState.FAILED,
        SessionState.CLOSED,
    }),
    SessionState.STREAMING: frozenset({
        SessionState.RECONNECTING,
        SessionState.CLOSED,
        SessionState.FAILED,
    }),
    SessionState.RECONNECTING: frozenset({
        SessionState.CONNECTING,
        SessionState.FAILED,
        SessionState.CLOSED,
    }),
    SessionState.FAILED: frozenset({SessionState.CLOSED, SessionState.CONNECTING}),
    SessionState.CLOSED: frozenset(),
}


class InvalidTransitionError(ElinkError):
    """当前状态不能直接进入指定阶段."""

    code = ErrorCode.INVALID_STATE


@dataclass
class StateChange:
    """一次状态变化及其单调时钟时间戳."""

    from_state: SessionState
    to_state: SessionState
    reason: str = ""
    timestamp: float = field(default_factory=time.monotonic)


class SessionStateMachine:
    """在锁内记录迁移，并在释放锁后同步通知监听者."""

    def __init__(self, initial: SessionState = SessionState.IDLE) -> None:
        """从指定状态开始，不为初始状态生成历史记录."""
        self._state = initial
        self._lock = threading.RLock()
        self._listeners: dict[object, Callable[[StateChange], None]] = {}
        self.history: list[StateChange] = []

    @property
    def state(self) -> SessionState:
        """返回当前会话阶段的快照."""
        with self._lock:
            return self._state

    @property
    def is_active(self) -> bool:
        """连接、协商、传输和重连期间均视为活跃."""
        return self.state not in _INACTIVE

    def on_change(self, listener: Callable[[StateChange], None]) -> Callable[[], None]:
        """按注册顺序接收后续迁移.

        Returns:
            只撤销本次注册、可重复调用的取消函数。

        """
        key = object()
        with self._lock:
            self._listeners[key] = listener

        def unsubscribe() -> None:
            with self._lock:
                self._listeners.pop(key, None)

        return unsubscribe

    def can_transition(self, target: SessionState) -> bool:
        """判断是否存在到目标状态的直接迁移，不含原地重复请求.

        Returns:
            允许直接迁移时为 True。

        """
        with self._lock:
            return target in _TRANSITIONS[self._state]

    def transition(self, target: SessionState, reason: str = "") -> StateChange:
        """提交一次状态变化，通知时允许监听者自行退订.

        Returns:
            迁移记录；相同状态只返回记录，不提交变化。

        Raises:
            InvalidTransitionError: 迁移表不允许该变化。

        """
        with self._lock:
            current = self._state
            if target == current:
                return StateChange(current, target, reason or "noop")
            if target not in _TRANSITIONS[current]:
                message = f"非法会话状态迁移: {current.value} -> {target.value}"
                raise InvalidTransitionError(message, detail=reason)
            self._state = target
            change = StateChange(current, target, reason)
            self.history.append(change)
            listeners = tuple(self._listeners.values())

        logger.info(
            "会话状态: %s -> %s%s",
            current.value,
            target.value,
            f" ({reason})" if reason else "",
        )
        for listener in listeners:
            try:
                listener(change)
            except Exception:
                logger.exception("状态监听回调异常")
        return change

    def describe(self) -> str:
        """在同一快照中读取当前状态和历史迁移次数.

        Returns:
            当前状态值和历史迁移总数的单行摘要。

        """
        with self._lock:
            return f"{self._state.value} (历史 {len(self.history)} 次迁移)"
