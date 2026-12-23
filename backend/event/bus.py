# Copyright (c) 2026 Elink contributors
"""事件总线.

订阅方按事件类型注册，派发前在锁内取回调快照，然后在当前线程同步调用。
因此订阅方回调内不应再长时间阻塞，也不应在回调内再次 publish（避免长链）。
"""

from __future__ import annotations

import threading
from collections import defaultdict
from collections.abc import Callable

from backend.event.events import Event
from backend.logging.logger import get_logger

Handler = Callable[[Event], None]

logger = get_logger(__name__)


class EventBus:
    """在发布方线程同步投递事件."""

    def __init__(self) -> None:
        """初始化订阅表及其互斥锁."""
        self._handlers: dict[type[Event], dict[object, Handler]] = defaultdict(dict)
        self._lock = threading.RLock()

    def subscribe(self, event_type: type[Event], handler: Handler) -> Callable[[], None]:
        """按事件类型订阅.

        Returns:
            可重复调用的取消订阅函数。

        """
        key = object()
        with self._lock:
            self._handlers[event_type][key] = handler

        def unsubscribe() -> None:
            with self._lock:
                handlers = self._handlers.get(event_type)
                if handlers is not None:
                    handlers.pop(key, None)
                    if not handlers:
                        del self._handlers[event_type]

        return unsubscribe

    def publish(self, event: Event) -> None:
        """派发给具体事件及基类的订阅者，每个订阅只投递一次."""
        with self._lock:
            direct = self._handlers.get(type(event))
            general = self._handlers.get(Event) if type(event) is not Event else None
            if not direct and not general:
                return
            handlers = list(direct.values()) if direct else []
            if general:
                handlers.extend(general.values())
        for handler in handlers:
            try:
                handler(event)
            except Exception:  # 单个订阅方异常不能中断管线
                logger.exception("事件处理失败: %s", event.name)

    def clear(self) -> None:
        """解除所有订阅，已在派发的快照不受影响."""
        with self._lock:
            self._handlers.clear()
