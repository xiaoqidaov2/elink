# Copyright (c) 2026 Elink contributors
"""Validate captured input and release held buttons when a session loses focus."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, NotRequired, TypedDict, TypeGuard

from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

_NOTICE_INTERVAL_S = 0.5
_MOTION_AXES = 2
logger = get_logger(__name__)
_MOTION_BOUNDS = {
    "normalized": (0, 65535),
    "relative": (-32767, 32767),
    "pixels": (-100000, 100000),
}
_HeldKey = tuple[EventType, int] | tuple[EventType, int, int, bool]


def _integer(value: object, low: int, high: int) -> TypeGuard[int]:
    return type(value) is int and low <= value <= high


def _is_record(value: object) -> bool:
    return isinstance(value, dict)


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _motion_totals(value: object) -> tuple[int, int] | None:
    if not _is_list(value) or len(value) != _MOTION_AXES:
        return None
    x, y = value
    if not _integer(x, -(2**53), 2**53) or not _integer(y, -(2**53), 2**53):
        return None
    return x, y


class _InputProgress(TypedDict):
    epoch: int
    active: bool
    beats: int
    received: int
    applied: int
    seq: int
    rejected: int
    heartbeat_age: float | None
    move_age: float | None
    recovery: NotRequired[dict[str, int | float]]


@dataclass(slots=True)
class _Recovery:
    epoch: int
    resumed_at: float
    resume_ms: float
    first_move_ms: float | None = None

    def progress(self) -> dict[str, int | float]:
        result: dict[str, int | float] = {"epoch": self.epoch, "resume_ms": self.resume_ms}
        if self.first_move_ms is not None:
            result["first_move_ms"] = self.first_move_ms
        return result


class InputSession:
    """Accept input only for the active epoch and track keys that need release."""

    def __init__(
        self,
        inject: Callable[[InputEvent], bool | None],
        *,
        timeout_s: float = 2.0,
        notify: Callable[[ControlCommand], object] | None = None,
        allow_text: bool = False,
        allow_touch: bool = False,
    ) -> None:
        """Start inactive; only a valid focus message can authorize input."""
        self._allow_text = allow_text
        self._allow_touch = allow_touch
        self._touch_seq = 0
        self._touch_contacts: dict[int, dict[str, object]] = {}
        self._inject = inject
        self._notify = notify
        self._expired = False
        self._expired_at: float | None = None
        self._recovery: _Recovery | None = None
        self._last_notice = 0.0
        self._received = self._applied = self._stale = self._reordered = 0
        self._lock = threading.RLock()
        self._held: dict[_HeldKey, InputEvent] = {}
        self.timeout_s = timeout_s
        self.epoch = -1
        self.active = False
        self.heartbeat = 0.0
        self._beats = self._applied_seq = 0
        self._applied_at: float | None = None
        self._motion_seq = 0
        self._motion_total = (0, 0)

    def _receive_focus(self, message: ControlCommand) -> bool:
        if message.name != "input_focus" or not _is_record(message.args):
            return False
        epoch, active = message.args.get("epoch"), message.args.get("active")
        if not _integer(epoch, 0, 2**53) or type(active) is not bool or epoch < self.epoch:
            return False
        # A released/timed-out epoch can never be reactivated by a late heartbeat.
        if epoch == self.epoch and active and not self.active:
            if self._expired:
                self._notify_timeout()
            return False
        return self._apply_focus(message, epoch, active=active)

    def _apply_focus(self, message: ControlCommand, epoch: int, *, active: bool) -> bool:
        recover = active and message.args.get("recover") is True
        if epoch != self.epoch or not active:
            expired_at = self._expired_at
            self.release()
            if active and self._held:
                # Do not acknowledge a new focus epoch with a key still held by the old one.
                return False
            self._touch_seq = 0
            self._motion_seq = 0
            self._motion_total = (0, 0)
            if recover and expired_at is not None:
                resumed_at = time.monotonic()
                self._recovery = _Recovery(
                    epoch=epoch,
                    resumed_at=resumed_at,
                    resume_ms=round((resumed_at - expired_at) * 1000, 2),
                )
        self.epoch, self.active = epoch, active
        self.heartbeat = time.monotonic()
        self._beats += 1
        if recover and self._notify:
            logger.info("输入恢复确认 epoch=%d", epoch)
            self._notify(ControlCommand("input_ready", {"epoch": epoch}))
        return True

    def _prepare_motion(self, message: InputEvent) -> InputEvent | None:
        mode = message.extra.get("coordinates", "pixels")
        if not isinstance(mode, str) or (bounds := _MOTION_BOUNDS.get(mode)) is None:
            return None
        raw_sequence = message.extra.get("motion_seq")
        sequence = None
        totals = None
        if raw_sequence is not None:
            if not _integer(raw_sequence, 1, 2**53) or raw_sequence <= self._motion_seq:
                self._reordered += 1
                return None
            sequence = raw_sequence
            if mode == "relative":
                totals = _motion_totals(message.extra.get("motion_total"))
                if totals is None:
                    return None
                message = replace(
                    message,
                    x=totals[0] - self._motion_total[0],
                    y=totals[1] - self._motion_total[1],
                )
        return self._commit_motion(message, bounds, sequence, totals)

    def _commit_motion(
        self,
        message: InputEvent,
        bounds: tuple[int, int],
        sequence: int | None,
        totals: tuple[int, int] | None,
    ) -> InputEvent | None:
        if not (_integer(message.x, *bounds) and _integer(message.y, *bounds)):
            return None
        if sequence is not None:
            self._motion_seq = sequence
            if totals is not None:
                self._motion_total = totals
        return message

    @staticmethod
    def _valid_button(event: InputEvent) -> bool:
        if not _integer(event.button, 1, 3) or type(event.pressed) is not bool:
            return False
        positioned = event.extra.get("positioned", False)
        if type(positioned) is not bool or positioned:
            return positioned is True
        # An unpositioned click also moves the pointer. It does not carry a motion sequence.
        mode = event.extra.get("coordinates", "pixels")
        bounds = _MOTION_BOUNDS.get(mode) if isinstance(mode, str) else None
        return bounds is not None and _integer(event.x, *bounds) and _integer(event.y, *bounds)

    def receive(self, message: object) -> bool:
        """Validate and apply a control command or input event under the session lock.

        Returns:
            Whether the command was accepted or the injector reported successful delivery.

        """
        with self._lock:
            if isinstance(message, ControlCommand):
                return self._receive_focus(message)
            if not isinstance(message, InputEvent) or not _is_record(message.extra):
                return False
            kind = message.event_type
            if kind == EventType.MOUSE_MOVE:
                self._received += 1
            epoch = message.extra.get("epoch")
            if not self.active or type(epoch) is not int or epoch != self.epoch:
                self._stale += kind == EventType.MOUSE_MOVE
                return False
            return self._apply(message)

    def _apply(self, message: InputEvent) -> bool:
        kind = message.event_type
        if kind == EventType.MOUSE_MOVE:
            motion = self._prepare_motion(message)
            if motion is None or not self._inject(motion):
                return False
            self._record_motion()
            return True
        if kind == EventType.MOUSE_WHEEL:
            return _integer(message.delta, -12000, 12000) and bool(self._inject(message))
        if kind == EventType.TEXT:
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
            return bool(self._inject(message))
        if kind == EventType.TOUCH:
            return self._apply_touch(message)
        key = self._held_key(message)
        if key is None:
            return False
        # Record downs before injection: partial OS failures must also be released.
        if message.pressed:
            self._held[key] = replace(
                message,
                pressed=False,
                extra={**message.extra, "positioned": True},
            )
        result = self._inject(message)
        if not message.pressed and result is not False:
            self._held.pop(key, None)
        return bool(result)

    def _apply_touch(self, message: InputEvent) -> bool:
        seq = message.extra.get("touch_seq")
        if not self._allow_touch or not _integer(seq, self._touch_seq + 1, 2**53):
            return False
        contacts = message.extra.get("contacts")
        if not _is_list(contacts) or not 1 <= len(contacts) <= 10:
            return False
        ids: set[int] = set()
        for contact in contacts:
            if not _is_record(contact):
                return False
            identifier = contact.get("id")
            x, y = contact.get("x"), contact.get("y")
            phase = contact.get("phase")
            if (
                not _integer(identifier, 0, 31)
                or identifier in ids
                or not _integer(x, 0, 65535)
                or not _integer(y, 0, 65535)
                or not isinstance(phase, str)
                or phase not in {"down", "move", "up", "cancel"}
                or (phase == "down") == (identifier in self._touch_contacts)
            ):
                return False
            ids.add(identifier)
        if self._touch_contacts.keys() - ids:
            return False
        self._touch_seq = seq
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
            identifier = int(contact["id"])
            if contact["phase"] in {"up", "cancel"}:
                self._touch_contacts.pop(identifier, None)
            else:
                self._touch_contacts[identifier] = dict(contact)
        return True

    @classmethod
    def _held_key(cls, event: InputEvent) -> _HeldKey | None:
        if event.event_type == EventType.MOUSE_BUTTON and cls._valid_button(event):
            return event.event_type, event.button
        if event.event_type != EventType.KEY:
            return None
        extended = event.extra.get("extended", False)
        if not (
            _integer(event.key_code, 1, 255)
            and _integer(event.scan_code, 0, 255)
            and type(event.pressed) is bool
            and type(extended) is bool
        ):
            return None
        return event.event_type, event.key_code, event.scan_code, extended

    def _record_motion(self) -> None:
        self._applied += 1
        self._applied_seq = self._motion_seq
        self._applied_at = time.monotonic()
        recovery = self._recovery
        if recovery is not None and recovery.first_move_ms is None:
            recovery.first_move_ms = round((self._applied_at - recovery.resumed_at) * 1000, 2)

    def progress(self) -> _InputProgress:
        """Return a snapshot of the applied inputs and session recovery.

        Returns:
            Epoch, accepted motion sequence, heartbeat age and any recovery timing.

        """
        with self._lock:
            now = time.monotonic()
            result: _InputProgress = {
                "epoch": self.epoch,
                "active": self.active,
                "beats": self._beats,
                "received": self._received,
                "applied": self._applied,
                "seq": self._applied_seq,
                "rejected": self._received - self._applied,
                "heartbeat_age": now - self.heartbeat if self.heartbeat else None,
                "move_age": now - self._applied_at if self._applied_at is not None else None,
            }
            if self._recovery is not None:
                result["recovery"] = self._recovery.progress()
            return result

    def release(self) -> None:
        """Release every held input, retaining failed releases for the next attempt."""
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
            self._expired_at = self._recovery = None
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
                    if self._inject(event) is not False:
                        self._held.pop(key, None)
                except Exception as exc:
                    first_error = first_error or exc
            if first_error is not None:
                raise first_error

    def _notify_timeout(self) -> None:
        now = time.monotonic()
        if self._notify and now - self._last_notice >= _NOTICE_INTERVAL_S:
            self._last_notice = now
            self._notify(ControlCommand("input_expired", {"epoch": self.epoch}))

    def watchdog(self) -> None:
        """Retire an expired epoch before asking the remote sender to recover."""
        with self._lock:
            gap = time.monotonic() - self.heartbeat
            if self.active and gap > self.timeout_s:
                logger.warning("输入心跳超时 epoch=%d 间隔=%.3fs", self.epoch, gap)
                self.release()
                self._expired = True
                self._expired_at = time.monotonic()
                self._last_notice = float("-inf")
                self._notify_timeout()
