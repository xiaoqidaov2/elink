"""Validate captured input and release held buttons when a session loses focus."""

from __future__ import annotations

import threading
import time
from dataclasses import replace

from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
from backend.logging.logger import get_logger

logger = get_logger(__name__)


def _integer(value, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


class InputSession:
    def __init__(
        self,
        inject,
        *,
        timeout_s: float = 2.0,
        notify=None,
        allow_text: bool = False,
        allow_touch: bool = False,
    ) -> None:
        self._allow_text = allow_text
        self._allow_touch = allow_touch
        self._touch_seq = 0
        self._inject = inject
        self._notify = notify
        self._expired = False
        self._expired_at = self._recovered_at = None
        self._recovery = None
        self._last_notice = 0.0
        self._received = self._applied = self._stale = self._reordered = 0
        self._lock = threading.RLock()
        self._held: dict[tuple, InputEvent] = {}
        self._touch_contacts: dict[int, dict] = {}
        self.timeout_s = timeout_s
        self.epoch = -1
        self.active = False
        self.heartbeat = 0.0
        self._beats = self._applied_seq = 0
        self._applied_at = None
        self._motion_seq = 0
        self._motion_total = [0, 0]

    def receive(self, message) -> bool:
        with self._lock:
            if isinstance(message, ControlCommand):
                if message.name != "input_focus" or not isinstance(message.args, dict):
                    return False
                epoch, active = message.args.get("epoch"), message.args.get("active")
                if not _integer(epoch, 0, 2**53) or type(active) is not bool or epoch < self.epoch:
                    return False
                # A released/timed-out epoch can never be reactivated by a late heartbeat.
                if epoch == self.epoch and active and not self.active:
                    if self._expired:
                        self._notify_timeout()
                    return False
                if epoch != self.epoch or not active:
                    expired_at = self._expired_at
                    self.release()
                    self._touch_seq = 0
                    self._motion_seq = 0
                    self._motion_total = [0, 0]
                    if active and message.args.get("recover") is True and expired_at is not None:
                        self._recovered_at = time.monotonic()
                        self._recovery = dict(
                            epoch=epoch,
                            resume_ms=round((self._recovered_at - expired_at) * 1000, 2),
                        )
                self.epoch, self.active = epoch, active
                self.heartbeat = time.monotonic()
                self._beats += 1
                if active and message.args.get("recover") is True and self._notify:
                    logger.info("输入恢复确认 epoch=%d", epoch)
                    self._notify(ControlCommand("input_ready", {"epoch": epoch}))
                return True
            if not isinstance(message, InputEvent) or not isinstance(message.extra, dict):
                return False
            kind = message.event_type
            if kind == EventType.MOUSE_MOVE:
                self._received += 1
            if (
                not self.active
                or type(message.extra.get("epoch")) is not int
                or message.extra.get("epoch") != self.epoch
            ):
                self._stale += kind == EventType.MOUSE_MOVE
                return False
            key = None
            if kind == EventType.KEY:
                if not (
                    _integer(message.key_code, 1, 255)
                    and _integer(message.scan_code, 0, 255)
                    and type(message.pressed) is bool
                    and type(message.extra.get("extended", False)) is bool
                ):
                    return False
                key = (
                    kind,
                    message.key_code,
                    message.scan_code,
                    message.extra.get("extended", False),
                )
            elif kind == EventType.TEXT:
                text = message.text
                if not (
                    self._allow_text
                    and isinstance(text, str)
                    and 1 <= len(text) <= 256
                    and all(
                        not (ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF)
                        for c in text
                    )
                ):
                    return False
            elif kind == EventType.MOUSE_BUTTON:
                if not _integer(message.button, 1, 3) or type(message.pressed) is not bool:
                    return False
                key = (kind, message.button)
            elif kind == EventType.MOUSE_MOVE:
                sequence = message.extra.get("motion_seq")
                if sequence is not None:
                    if not _integer(sequence, 1, 2**53) or sequence <= self._motion_seq:
                        self._reordered += 1
                        return False
                    totals = message.extra.get("motion_total")
                    if message.extra.get("coordinates") == "relative":
                        if (
                            not isinstance(totals, list)
                            or len(totals) != 2
                            or not all(_integer(v, -(2**53), 2**53) for v in totals)
                        ):
                            return False
                        message = replace(
                            message,
                            x=totals[0] - self._motion_total[0],
                            y=totals[1] - self._motion_total[1],
                        )
                    else:
                        totals = self._motion_total
                else:
                    totals = None
                mode = message.extra.get("coordinates", "pixels")
                bounds = {
                    "normalized": (0, 65535),
                    "relative": (-32767, 32767),
                    "pixels": (-100000, 100000),
                }.get(mode)
                if bounds is None or not all(_integer(v, *bounds) for v in (message.x, message.y)):
                    return False
                if sequence is not None:
                    self._motion_seq = sequence
                    self._motion_total = list(totals)
            elif kind == EventType.MOUSE_WHEEL:
                if not _integer(message.delta, -12000, 12000):
                    return False
            elif kind == EventType.TOUCH:
                seq = message.extra.get("touch_seq")
                if not self._allow_touch or not _integer(seq, self._touch_seq + 1, 2**53):
                    return False
                contacts = message.extra.get("contacts")
                if not isinstance(contacts, list) or not 1 <= len(contacts) <= 10:
                    return False
                ids = set()
                for contact in contacts:
                    if not isinstance(contact, dict):
                        return False
                    identifier, x, y, phase = (
                        contact.get("id"),
                        contact.get("x"),
                        contact.get("y"),
                        contact.get("phase"),
                    )
                    if (
                        not _integer(identifier, 0, 31)
                        or identifier in ids
                        or not _integer(x, 0, 65535)
                        or not _integer(y, 0, 65535)
                        or not isinstance(phase, str)
                        or (phase == "down") == (identifier in self._touch_contacts)
                        or phase not in {"down", "move", "up", "cancel"}
                    ):
                        return False
                    ids.add(identifier)
                if self._touch_contacts.keys() - ids:
                    return False
                self._touch_seq = seq
            else:
                return False
            # Record downs before injection: partial OS failures must also be released.
            if key is not None and message.pressed:
                self._held[key] = replace(
                    message, pressed=False, extra={**message.extra, "positioned": True}
                )
            if kind == EventType.TOUCH:
                try:
                    result = self._inject(message)
                except Exception:
                    logger.warning("原生触控不可用", exc_info=True)
                    result = False
                if not result:
                    self._allow_touch = False
                    if self._notify:
                        self._notify(ControlCommand("touch_failed", {"epoch": self.epoch}))
                    return False
                for contact in contacts:
                    identifier = contact["id"]
                    if contact["phase"] in {"up", "cancel"}:
                        self._touch_contacts.pop(identifier, None)
                    else:
                        self._touch_contacts[identifier] = dict(contact)
            else:
                result = self._inject(message)
            if kind == EventType.MOUSE_MOVE and result:
                self._applied += 1
                self._applied_seq = self._motion_seq
                self._applied_at = time.monotonic()
                if self._recovered_at is not None:
                    self._recovery["first_move_ms"] = round(
                        (self._applied_at - self._recovered_at) * 1000, 2
                    )
                    self._recovered_at = None
            if key is not None and not message.pressed:
                self._held.pop(key, None)
            return bool(result)

    def progress(self):
        with self._lock:
            now = time.monotonic()
            return dict(
                epoch=self.epoch,
                active=self.active,
                beats=self._beats,
                received=self._received,
                applied=self._applied,
                seq=self._applied_seq,
                rejected=self._received - self._applied,
                heartbeat_age=now - self.heartbeat if self.heartbeat else None,
                move_age=now - self._applied_at if self._applied_at is not None else None,
                **({"recovery": self._recovery.copy()} if self._recovery else {}),
            )

    def release(self) -> None:
        with self._lock:
            if self.active or self._received:
                logger.info(
                    "输入释放 epoch=%d 到达=%d 执行=%d 拒收或失败=%d 失效=%d 乱序或重复=%d",
                    self.epoch,
                    self._received,
                    self._applied,
                    self._received - self._applied,
                    self._stale,
                    self._reordered,
                )
            self._received = self._applied = self._stale = self._reordered = 0
            self._beats = self._applied_seq = 0
            self._applied_at = None
            self._expired = False
            self._expired_at = self._recovered_at = self._recovery = None
            self.active = False
            first_error = None
            if self._touch_contacts:
                try:
                    self._inject(
                        InputEvent(
                            event_type=EventType.TOUCH,
                            extra={
                                "contacts": [
                                    {**contact, "phase": "cancel"}
                                    for contact in self._touch_contacts.values()
                                ]
                            },
                        )
                    )
                except Exception as exc:
                    first_error = exc
                finally:
                    self._touch_contacts.clear()
            for key, event in list(self._held.items()):
                try:
                    self._inject(event)
                    self._held.pop(key, None)
                except Exception as exc:
                    first_error = first_error or exc
            if first_error is not None:
                raise first_error

    def _notify_timeout(self) -> None:
        now = time.monotonic()
        if self._notify and now - self._last_notice >= 0.5:
            self._last_notice = now
            self._notify(ControlCommand("input_expired", {"epoch": self.epoch}))

    def watchdog(self) -> None:
        with self._lock:
            gap = time.monotonic() - self.heartbeat
            if self.active and gap > self.timeout_s:
                logger.warning("输入心跳超时 epoch=%d 间隔=%.3fs", self.epoch, gap)
                self.release()
                self._expired = True
                self._expired_at = time.monotonic()
                self._last_notice = float("-inf")
                self._notify_timeout()
