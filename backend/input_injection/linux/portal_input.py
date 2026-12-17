"""Translate validated InputSession events for an authorized desktop portal."""

from backend.control_channel.protocol import EventType

from .xtest_inject import InjectionError, _key_sym

_BUTTONS = {1: 0x110, 2: 0x111, 3: 0x112}  # Linux BTN_LEFT, BTN_RIGHT, BTN_MIDDLE


class PortalInjector:
    def __init__(self, session):
        if not session.control or not session.size:
            raise InjectionError("系统未授权键鼠控制")
        self.session = session
        self._wheel = 0

    def inject(self, event):
        if not self.session or not self.session.control:
            raise InjectionError("系统控制权限已结束")
        send = self.session.send_input
        kind = event.event_type
        extra = event.extra or {}
        if kind == EventType.MOUSE_MOVE or (
            kind == EventType.MOUSE_BUTTON and not extra.get("positioned")
        ):
            mode = extra.get("coordinates", "pixels")
            x, y = event.x, event.y
            if type(x) is not int or type(y) is not int:
                return False
            if mode == "relative":
                if max(abs(x), abs(y)) > 32767:
                    return False
                send("motion", x, y)
            elif mode in ("pixels", "normalized"):
                if mode == "pixels":
                    w, h = self.session.size
                    x = round(max(0, min(w - 1, x)) * 65535 / (w - 1))
                    y = round(max(0, min(h - 1, y)) * 65535 / (h - 1))
                if not (0 <= x <= 65535 and 0 <= y <= 65535):
                    return False
                send("position", x, y)
            else:
                return False
        if kind == EventType.MOUSE_BUTTON:
            if event.button not in _BUTTONS:
                return False
            send("button", _BUTTONS[event.button], event.pressed)
        elif kind == EventType.MOUSE_WHEEL:
            self._wheel += event.delta
            steps = int(self._wheel / 120)
            if steps:
                self._wheel -= steps * 120
                send("wheel", steps, 0)
        elif kind == EventType.KEY:
            symbol = _key_sym(event.key_code)
            if not symbol:
                return False
            send("key", symbol, event.pressed)
        elif kind != EventType.MOUSE_MOVE:
            return False
        return True

    def close(self):
        # Held events are released by InputSession before the injector is closed.
        self.session = None
