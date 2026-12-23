# Copyright (c) 2026 Elink contributors
"""Translate validated InputSession events for an authorized desktop portal."""

from __future__ import annotations

from typing import TYPE_CHECKING

from backend.control_channel.protocol import EventType

from .xtest_inject import InjectionError, key_sym

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Protocol

    from backend.control_channel.protocol import InputEvent
    from backend.media.video.capture.linux.portal import InputKind

    class _Grant(Protocol):
        control: bool
        size: tuple[int, int] | None

        def send_input(self, kind: InputKind, a: int, b: int | bool, /) -> None: ...


_WHEEL_STEP = 120
_MAX_DELTA = 32767
_MAX_COORDINATE = 65535

_BUTTONS = {1: 0x110, 2: 0x111, 3: 0x112}  # Linux BTN_LEFT, BTN_RIGHT, BTN_MIDDLE


class PortalInjector:
    """Forward events only for the lifetime of an authorized desktop stream."""

    def __init__(self, session: _Grant) -> None:
        """Bind to the authorized stream.

        Raises:
            InjectionError: No active control grant is available.

        """
        if not session.control or not session.size:
            reason = "系统未授权键鼠控制"
            raise InjectionError(reason)
        self.session: _Grant | None = session
        self._wheel = 0

    def inject(self, event: InputEvent) -> bool:
        """Translate one validated event.

        Returns:
            Whether the stream accepts the event.

        Raises:
            InjectionError: Control was revoked or the stream was closed.

        """
        session = self.session
        if session is None or not session.control or not session.size:
            reason = "系统控制权限已结束"
            raise InjectionError(reason)
        send = session.send_input
        kind = event.event_type
        if kind == EventType.MOUSE_MOVE:
            return _move(session, session.size, event)
        if kind == EventType.MOUSE_BUTTON:
            button = _BUTTONS.get(event.button)
            if button is None:
                return False
            if not event.extra.get("positioned") and not _move(session, session.size, event):
                return False
            send("button", button, event.pressed)
            return True
        return self._inject_wheel_or_key(kind, event, send)

    def _inject_wheel_or_key(
        self,
        kind: EventType,
        event: InputEvent,
        send: Callable[[InputKind, int, int | bool], None],
    ) -> bool:
        if kind == EventType.MOUSE_WHEEL:
            self._wheel += event.delta
            steps = int(self._wheel / _WHEEL_STEP)
            if steps:
                self._wheel -= steps * _WHEEL_STEP
                send("wheel", steps, 0)
        elif kind == EventType.KEY:
            symbol = key_sym(event.key_code)
            if not symbol:
                return False
            send("key", symbol, event.pressed)
        else:
            return False
        return True

    def close(self) -> None:
        """Detach after InputSession releases held events; the connection owns the grant."""
        self.session = None
        self._wheel = 0


def _move(session: _Grant, size: tuple[int, int], event: InputEvent) -> bool:
    mode = event.extra.get("coordinates", "pixels")
    x, y = event.x, event.y
    if type(x) is not int or type(y) is not int:
        return False
    if mode == "relative":
        if max(abs(x), abs(y)) > _MAX_DELTA:
            return False
        session.send_input("motion", x, y)
        return True
    if mode == "pixels":
        width, height = size
        x = round(max(0, min(width - 1, x)) * _MAX_COORDINATE / (width - 1))
        y = round(max(0, min(height - 1, y)) * _MAX_COORDINATE / (height - 1))
    elif mode != "normalized" or not (0 <= x <= _MAX_COORDINATE and 0 <= y <= _MAX_COORDINATE):
        return False
    session.send_input("position", x, y)
    return True
