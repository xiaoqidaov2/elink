"""Window input tests use recording sinks; no desktop input is injected."""

from __future__ import annotations

import asyncio
import ctypes
import os
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests._raises import raises
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from backend.control_channel.base import ChannelState
from backend.control_channel.datachannel import RtcControlChannel
from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
from backend.input_capture.mouse import (
    MouseSensitivity,
    mouse_mode,
    relative_mouse,
    sensitivity_value,
)
from backend.input_capture.windows.raw_mouse import RawMouseInput, _RawInput
from backend.input_injection.session import InputSession
from backend.media.frame import Frame
from backend.media.video.cursor.capture import CursorState
from backend.media.video.cursor.overlay import CursorOverlay
from frontend.desktop.diagnostics import _synthetic_frame
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings
from frontend.desktop.theme import apply_theme
from frontend.desktop.ui.stream_window import TITLE_HEIGHT, PictureDialog, StreamWindow
import struct
import threading
from typing import TYPE_CHECKING, TypeVar
from aiortc import RTCConfiguration, RTCDataChannel, RTCDataChannelParameters, RTCPeerConnection
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtWidgets import QApplication, QFormLayout, QLabel
from backend.config.schema import CaptureConfig
from backend.control_channel.base import ChannelState, ControlChannel
from backend.control_channel.protocol import ControlCommand, EventType, FrameDecoder, InputEvent, decode_json, encode_json
from backend.control_channel.tcp import TcpControlChannel
from backend.control_channel.udp_motion import GamepadOrder, MotionSender, UdpMotionChannel
from frontend.desktop.paths import error_dir
from frontend.desktop.ui.preview import PreviewWidget

APP = QApplication.instance() or QApplication([])
apply_theme(APP)


def focus(epoch=1, active=True):
    return ControlCommand("input_focus", {"epoch": epoch, "active": active})


def key(epoch=1, pressed=True):
    return InputEvent(
        EventType.KEY, key_code=65, scan_code=30, pressed=pressed, extra={"epoch": epoch}
    )


class InputSessionTests(unittest.TestCase):
    def test_mobile_text_requires_negotiation_active_epoch_and_valid_unicode(self):
        def text(value, epoch=1):
            return InputEvent(EventType.TEXT, text=value, extra={"epoch": epoch})

        inject = Mock(return_value=True)
        legacy = InputSession(inject)
        legacy.receive(focus())
        self.assertFalse(legacy.receive(text("测试")))
        host = InputSession(inject, allow_text=True)
        self.assertFalse(host.receive(text("x")))
        host.receive(focus())
        for value in ("", None, 1, "x" * 257, "\ud800", "\n", "\x7f", "a\x00b"):
            self.assertFalse(host.receive(text(value)))
        for epoch in (True, 1.0, 0, 2):
            self.assertFalse(host.receive(text("x", epoch)))
        inject.assert_not_called()
        self.assertTrue(host.receive(text("测😀" * 128)))
        host.receive(focus(active=False))
        self.assertFalse(host.receive(text("x")))
        inject.assert_called_once()

    def test_mobile_video_fits_monitor_without_audio(self):
        from frontend.desktop.service import _host_config

        settings = HostSettings(mobile_session=True, width=1280, height=720, transport="webrtc")
        for size, expected in (
            ((1920, 1080), (1280, 720)),
            ((1280, 1024), (900, 720)),
            ((1080, 1920), (404, 720)),
        ):
            config, _ = _host_config(settings, size)
            self.assertEqual((config.encode.width, config.encode.height), expected)
            self.assertFalse(config.audio.enabled)
        self.assertEqual((settings.width, settings.height), (1280, 720))

    def test_mobile_permission_gate_and_release(self):
        service = SessionService()
        settings = HostSettings(
            mobile_session=True, allow_inject=False, clipboard_enabled=False, gamepad_enabled=False
        )
        service._host_live = settings
        inject = Mock(return_value=True)
        service._input_session = InputSession(inject, allow_text=True)
        service._on_remote_input(focus(), settings)
        self.assertFalse(service._input_session.active)
        service.set_host_control(True)
        self.assertFalse(settings.clipboard_enabled or settings.gamepad_enabled)
        service._on_remote_input(focus(), settings)
        service._on_remote_input(key(), settings)
        service.set_host_control(False)
        self.assertEqual([c.args[0].pressed for c in inject.call_args_list], [True, False])
        service._on_remote_input(focus(2), settings)
        self.assertFalse(service._input_session.active)

    @unittest.skipUnless(sys.platform == "win32", "Windows SendInput structure")
    def test_mobile_utf16_and_extended_keys_use_recording_sink(self):
        from backend.input_injection.windows import send_input as win

        injector = win.SendInputInjector()
        with patch.object(injector, "_send", return_value=True) as sink:
            injector.inject(InputEvent(EventType.TEXT, text="中😀"))
            items = [call.args[0].union.ki for call in sink.call_args_list]
            self.assertEqual([k.wScan for k in items], [0x4E2D] * 2 + [0xD83D] * 2 + [0xDE00] * 2)
            self.assertEqual(
                [bool(k.dwFlags & win.KEYEVENTF_KEYUP) for k in items], [False, True] * 3
            )
            injector.inject(
                InputEvent(EventType.KEY, key_code=37, pressed=True, extra={"extended": True})
            )
            self.assertTrue(sink.call_args.args[0].union.ki.dwFlags & win.KEYEVENTF_EXTENDEDKEY)

    def test_timeout_recovery_measures_first_success_once(self):
        host = InputSession(lambda e: e.x > 0)
        with patch("backend.input_injection.session.time.monotonic", return_value=10) as clock:
            host.receive(focus())
            clock.return_value = 13
            host.watchdog()
            clock.return_value = 13.125
            request = ControlCommand("input_focus", dict(active=True, epoch=2, recover=True))
            host.receive(request)
            clock.return_value = 13.15
            host.receive(request)
            for i in range(3):
                clock.return_value = 13.15 + i * 0.025
                host.receive(InputEvent(EventType.MOUSE_MOVE, x=i, extra=dict(epoch=2)))
            self.assertEqual(
                host.progress()["recovery"], dict(epoch=2, resume_ms=125, first_move_ms=50)
            )
            host.receive(focus(3, False))
            self.assertNotIn("recovery", host.progress())

    def test_progress_tracks_success_age_and_repeated_recovery(self):
        notices = []
        session = InputSession(lambda e: e.x != 2, notify=notices.append)
        command = ControlCommand("input_focus", dict(active=True, recover=True, epoch=3))
        with patch("backend.input_injection.session.time.monotonic", return_value=10) as clock:
            session.receive(command)
            for i in (1, 2):
                session.receive(
                    InputEvent(EventType.MOUSE_MOVE, x=i, extra=dict(epoch=3, motion_seq=i))
                )
            clock.return_value = 11
            session.receive(command)
            self.assertEqual(
                session.progress(),
                dict(
                    epoch=3,
                    active=True,
                    beats=2,
                    received=2,
                    applied=1,
                    rejected=1,
                    seq=1,
                    heartbeat_age=0,
                    move_age=1,
                ),
            )
            self.assertEqual([m.name for m in notices], ["input_ready", "input_ready"])
            session.release()
            self.assertFalse(session.receive(command))
            self.assertEqual(len(notices), 2)

    def test_unordered_recovery_copy_does_not_restore_released_epoch(self):
        from backend.control_channel.protocol import FrameDecoder, decode_json

        loop = Mock()
        loop.call_soon_threadsafe.side_effect = lambda callback: callback()
        channel = RtcControlChannel(loop, self.fail)
        channel.state = ChannelState.OPEN
        for name in ("control", "motion"):
            channel.channels[name] = Mock(readyState="open", bufferedAmount=0)
        channel.send_command(focus(1))
        channel.send_command(
            ControlCommand("input_focus", dict(active=True, recover=True, epoch=2))
        )
        channel.send_command(
            ControlCommand("input_focus", dict(active=True, recover=True, retry=True, epoch=2))
        )
        channel.send_command(ControlCommand("input_ready", dict(epoch=2)))
        channel.send_command(ControlCommand("input_focus", dict(active=False, epoch=3)))
        self.assertEqual(channel.snapshot()["tx"], {"control": 5, "motion": 1})
        copies = [
            decode_json(FrameDecoder().push(c.args[0])[0][1])
            for c in channel.channels["motion"].send.call_args_list
        ]
        self.assertEqual([c.name for c in copies], ["input_focus"])
        session = InputSession(lambda _: True)
        self.assertTrue(session.receive(copies[0]))
        session.receive(ControlCommand("input_focus", dict(active=False, epoch=3)))
        self.assertFalse(session.receive(copies[0]))
        self.assertFalse(session.active)

    def test_pending_moves_keep_newest_without_crossing_control(self):
        from backend.control_channel.protocol import FrameDecoder, decode_json

        callbacks, sent = [], []
        loop = Mock()
        loop.call_soon_threadsafe.side_effect = callbacks.append
        channel = RtcControlChannel(loop, self.fail)
        channel.state = ChannelState.OPEN
        for name in ("control", "motion"):
            channel.channels[name] = Mock(readyState="open", bufferedAmount=0, send=sent.append)
        for i in range(1000):
            if i == 500:
                channel.send_command(focus(1))
            channel.send_event(
                InputEvent(EventType.MOUSE_MOVE, x=i, extra=dict(epoch=1, coordinates="normalized"))
            )
        self.assertEqual(len(callbacks), 3)
        for callback in callbacks:
            callback()
        decoded = [decode_json(FrameDecoder().push(data)[0][1]) for data in sent]
        self.assertEqual([decoded[0].x, decoded[1].name, decoded[2].x], [499, "input_focus", 999])
        self.assertEqual(channel.snapshot()["merged"], 998)
        self.assertEqual(channel.snapshot()["submitted"], 2)
        self.assertEqual(channel.snapshot()["tx"], {"control": 1, "motion": 2})
        channel.channels["motion"].bufferedAmount = 300000
        channel.send_event(InputEvent(EventType.MOUSE_MOVE, extra=dict(epoch=1)))
        callbacks[-1]()
        self.assertEqual(channel.snapshot()["dropped"], 1)

    def test_timeout_notification_is_throttled_and_release_is_final(self):
        notices = []
        session = InputSession(lambda _: True, notify=notices.append)
        with patch("backend.input_injection.session.time.monotonic") as clock:
            clock.return_value = 10
            session.receive(focus())
            clock.return_value = 11.9
            session.watchdog()
            self.assertTrue(session.active)
            clock.return_value = 12.15
            with self.assertLogs("elink", level="INFO") as logs:
                session.watchdog()
            self.assertIn("epoch=1", str(logs.output))
            self.assertFalse(session.receive(focus()))
            self.assertEqual(len(notices), 1)
            clock.return_value = 13
            self.assertFalse(session.receive(focus()))
            self.assertEqual([n.name for n in notices], ["input_expired"] * 2)
            session.release()
            clock.return_value = 14
            self.assertFalse(session.receive(focus()))
            self.assertEqual(len(notices), 2)

    def test_gamepad_state_rejects_duplicates_and_reordered_packets_per_device(self):
        from backend.control_channel.udp_motion import GamepadOrder

        sender, receiver = GamepadOrder(), GamepadOrder()
        first, last = [
            sender.prepare(InputEvent(EventType.GAMEPAD, extra={"index": 0, "values": [n]}))
            for n in (1, 2)
        ]
        self.assertTrue(receiver.accept(last))
        self.assertFalse(receiver.accept(first))
        self.assertFalse(receiver.accept(last))
        other = sender.prepare(InputEvent(EventType.GAMEPAD, extra={"index": 1, "values": [3]}))
        self.assertTrue(receiver.accept(other))

    def test_unreliable_motion_recovers_relative_loss_and_ignores_reordering(self):
        from backend.control_channel.udp_motion import MotionSender

        sender = MotionSender()
        events = []
        session = InputSession(lambda event: events.append(event) or True)
        session.receive(focus())
        moves = [
            sender.prepare(
                InputEvent(
                    EventType.MOUSE_MOVE, x=5, y=2, extra={"epoch": 1, "coordinates": "relative"}
                )
            )
            for _ in range(3)
        ]
        self.assertTrue(session.receive(moves[1]))
        self.assertEqual((events[-1].x, events[-1].y), (10, 4))
        self.assertFalse(session.receive(moves[0]))
        self.assertFalse(session.receive(moves[1]))
        self.assertTrue(session.receive(moves[2]))
        self.assertEqual((events[-1].x, events[-1].y), (5, 2))
        session.receive(focus(2, False))
        self.assertFalse(session.receive(moves[2]))

    def test_udp_motion_requires_the_negotiated_token(self):
        from backend.control_channel.udp_motion import UdpMotionChannel

        events = []
        server = UdpMotionChannel(
            "127.0.0.1", 0, "session-token", events.append, server=True, peer="127.0.0.1"
        )
        server.open()
        port = server.socket.getsockname()[1]
        client = UdpMotionChannel("127.0.0.1", port, "session-token", lambda _: None)
        impostor = UdpMotionChannel("127.0.0.1", port, "other-token", lambda _: None)
        client.open()
        impostor.open()
        try:
            event = InputEvent(EventType.MOUSE_MOVE, x=5, y=9)
            impostor.send_event(event)
            time.sleep(0.03)
            self.assertFalse(events)
            client.send_event(event)
            deadline = time.monotonic() + 1
            while not events and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual((events[0].x, events[0].y), (5, 9))
        finally:
            client.close()
            impostor.close()
            server.close()

    def setUp(self):
        self.events = []
        self.session = InputSession(lambda event: self.events.append(event) or True)

    def test_capture_required_and_old_epochs_cannot_reactivate(self):
        self.assertFalse(self.session.receive(key()))
        self.assertTrue(self.session.receive(focus()))
        self.assertTrue(self.session.receive(key()))
        self.session.receive(focus(2, False))
        self.assertFalse(self.session.receive(key()))
        self.assertFalse(self.session.receive(focus(1)))
        self.assertFalse(self.session.receive(focus(2)))
        self.assertTrue(self.session.receive(focus(3)))
        self.assertTrue(self.session.receive(key(3)))

    def test_release_synthesizes_all_key_and_mouse_ups_once(self):
        self.session.receive(focus())
        self.session.receive(key())
        for button in (1, 2, 3):
            self.session.receive(
                InputEvent(
                    EventType.MOUSE_BUTTON,
                    button=button,
                    pressed=True,
                    extra={"epoch": 1, "positioned": True},
                )
            )
        self.session.release()
        ups = self.events[4:]
        self.assertEqual(len(ups), 4)
        self.assertTrue(all(not event.pressed for event in ups))
        self.session.release()
        self.assertEqual(len(self.events), 8)

    def test_heartbeat_timeout_releases_and_requires_new_epoch(self):
        self.session.receive(focus())
        self.session.receive(key())
        self.session.heartbeat = time.monotonic() - 3
        self.session.watchdog()
        self.assertFalse(self.session.active)
        self.assertFalse(self.events[-1].pressed)
        self.assertFalse(self.session.receive(focus()))
        self.assertTrue(self.session.receive(focus(2)))

    def test_invalid_events_are_rejected_before_injection(self):
        self.session.receive(focus())
        for event in (
            InputEvent(
                EventType.MOUSE_MOVE, x=65536, extra={"epoch": 1, "coordinates": "normalized"}
            ),
            InputEvent(EventType.MOUSE_MOVE, x=True, extra={"epoch": 1}),
            InputEvent(EventType.MOUSE_BUTTON, button=4, pressed=True, extra={"epoch": 1}),
            InputEvent(EventType.MOUSE_WHEEL, delta=12001, extra={"epoch": 1}),
            InputEvent(EventType.KEY, key_code=256, extra={"epoch": 1}),
        ):
            self.assertFalse(self.session.receive(event))
        self.assertFalse(self.events)

    def test_native_touch_injector_emits_complete_frames_and_requires_last_up_position(self):
        from backend.input_injection.windows.touch_inject import (
            POINTER_FLAG_DOWN,
            POINTER_FLAG_UP,
            POINTER_FLAG_UPDATE,
            NativeTouchInjector,
        )

        class Api:
            def __init__(self):
                self.frames = []

            def InitializeTouchInjection(self, maximum, feedback):
                return maximum == 10 and feedback == 1

            def InjectTouchInput(self, count, items):
                # Reject nonzero raw output fields just like the Windows API.
                for item in items:
                    raw_point = item.pointerInfo.ptPixelLocationRaw
                    if any(bytes(raw_point)) or any(bytes(item.rcContactRaw)):
                        return False
                self.frames.append(
                    [items[index].pointerInfo.pointerFlags for index in range(count)]
                )
                return True

        api = Api()
        injector = NativeTouchInjector(region=(0, 0, 100, 100), api=api)

        def frame(contacts):
            return InputEvent(EventType.TOUCH, extra={"contacts": contacts})

        first = {"id": 0, "x": 1000, "y": 2000, "phase": "down"}
        self.assertTrue(injector.inject(frame([first])))
        self.assertEqual(api.frames[-1], [0x6 | POINTER_FLAG_DOWN])
        # Existing contacts cannot be silently omitted from a multitouch frame.
        self.assertFalse(injector.inject(frame([{"id": 1, "x": 3000, "y": 4000, "phase": "down"}])))
        moved = {"id": 0, "x": 5000, "y": 6000, "phase": "move"}
        self.assertTrue(injector.inject(frame([moved])))
        self.assertEqual(api.frames[-1], [0x6 | POINTER_FLAG_UPDATE])
        # InjectTouchInput requires the UP point to match the preceding frame.
        self.assertFalse(injector.inject(frame([{"id": 0, "x": 1, "y": 2, "phase": "up"}])))
        self.assertTrue(injector.inject(frame([{**moved, "phase": "up"}])))
        self.assertEqual(api.frames[-1], [POINTER_FLAG_UP])

    def test_touch_contacts_are_validated_and_cancelled_on_release(self):
        self.session = InputSession(lambda e: self.events.append(e) or True, allow_touch=True)
        self.session.receive(focus())
        down = InputEvent(
            EventType.TOUCH,
            extra={
                "epoch": 1,
                "touch_seq": 1,
                "contacts": [{"id": 7, "x": 12000, "y": 24000, "phase": "down"}],
            },
        )
        self.assertTrue(self.session.receive(down))
        self.assertFalse(
            self.session.receive(
                InputEvent(
                    EventType.TOUCH,
                    extra={
                        "epoch": 1,
                        "touch_seq": 2,
                        "contacts": [
                            {"id": 7, "x": 1, "y": 2, "phase": "move"},
                            {"id": 7, "x": 3, "y": 4, "phase": "move"},
                        ],
                    },
                )
            )
        )
        self.session.release()
        cancelled = self.events[-1]
        self.assertEqual(cancelled.event_type, EventType.TOUCH)
        self.assertEqual(cancelled.extra["contacts"][0]["id"], 7)
        self.assertEqual(cancelled.extra["contacts"][0]["phase"], "cancel")

    def test_failed_release_is_retried_without_losing_other_held_keys(self):
        self.session.receive(focus())
        self.session.receive(key())
        self.session.receive(
            InputEvent(EventType.MOUSE_BUTTON, button=1, pressed=True, extra={"epoch": 1})
        )
        original = self.session._inject

        def inject(event):
            if event.event_type == EventType.KEY:
                raise OSError("denied")
            return original(event)

        self.session._inject = inject
        with self.assertRaises(OSError):
            self.session.release()
        self.assertFalse(self.events[-1].pressed)
        self.assertEqual(len(self.session._held), 1)
        self.session._inject = original
        self.session.release()
        self.assertFalse(self.session._held)

    def test_wire_event_keeps_nested_values_and_excludes_local_attributes(self) -> None:
        event = InputEvent(
            EventType.GAMEPAD,
            timestamp_ms=700,
            text="手柄",
            extra={"index": 2, "values": [10, -20]},
        )
        vars(event)["local_handle"] = object()
        saved = event.to_dict()
        encoded = encode_json(event)
        event.extra["values"][0] = 99
        self.assertEqual(saved["extra"]["values"], [10, -20])
        self.assertEqual(_decode(encoded), InputEvent.from_dict(saved))

    def test_invalid_coordinate_mode_does_not_consume_motion_sequence(self) -> None:
        applied: list[InputEvent] = []
        session = InputSession(_record_into(applied))
        session.receive(focus())
        packet = InputEvent(
            EventType.MOUSE_MOVE,
            x=100,
            extra={"coordinates": [], "epoch": 1, "motion_seq": 1},
        )
        self.assertFalse(session.receive(packet))
        packet.extra["coordinates"] = "pixels"
        self.assertTrue(session.receive(packet))
        self.assertEqual(applied, [packet])

    def test_invalid_relative_totals_leave_sequence_and_baseline_unchanged(self) -> None:
        self.assertTrue(self.session.receive(focus()))
        details: dict[str, object] = {
            "coordinates": "relative",
            "epoch": 1,
            "motion_seq": 1,
            "motion_total": [9, 4],
        }
        self.assertTrue(self.session.receive(InputEvent(EventType.MOUSE_MOVE, extra=details)))
        for totals in (None, [1], [True, 0], [1, 1, 1], [40000, 0], [1 << 54, 0]):
            invalid = {**details, "motion_seq": 2, "motion_total": totals}
            self.assertFalse(self.session.receive(InputEvent(EventType.MOUSE_MOVE, extra=invalid)))
        valid = {**details, "motion_seq": 2, "motion_total": [11, -2]}
        self.assertTrue(self.session.receive(InputEvent(EventType.MOUSE_MOVE, extra=valid)))
        self.assertEqual([(e.x, e.y) for e in self.events], [(9, 4), (2, -6)])
        self.assertEqual(self.session.progress()["seq"], 2)

    def test_refused_key_up_is_retried_until_accepted(self) -> None:
        outcomes = iter((True, False, False, True))
        delivered: list[bool] = []

        def inject(event: InputEvent) -> bool:
            delivered.append(event.pressed)
            return next(outcomes)

        session = InputSession(inject)
        self.assertTrue(session.receive(focus()))
        self.assertTrue(session.receive(key()))
        self.assertFalse(session.receive(key(pressed=False)))
        session.release()
        session.release()
        session.release()
        self.assertEqual(delivered, [True, False, False, False])
        self.assertFalse(session.active)

    def test_new_focus_waits_for_pending_releases(self) -> None:
        outcomes = iter((True, False, True))
        delivered: list[bool] = []

        def inject(event: InputEvent) -> bool:
            delivered.append(event.pressed)
            return next(outcomes)

        session = InputSession(inject)
        self.assertTrue(session.receive(focus()))
        self.assertTrue(session.receive(key()))
        self.assertFalse(session.receive(focus(2)))
        self.assertFalse(session.active)
        self.assertFalse(session.receive(key(2)))
        self.assertTrue(session.receive(focus(2)))
        self.assertEqual(delivered, [True, False, False])


class WindowInputTests(unittest.TestCase):
    def setUp(self):
        self.window = StreamWindow()
        self.window.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.preview = self.window.preview
        self.events, self.focuses = [], []
        self.preview.bind_input(
            lambda event: self.events.append(event) or True,
            lambda active: self.focuses.append(active) or True,
        )
        self.window.apply_settings(ViewerSettings(control_enabled=True))
        self.window.set_session_active(True)
        self.window.set_input_available(True)
        self.window.resize(1000, 700)
        self.window.show()
        self.window.activateWindow()
        self.preview.set_frame(_synthetic_frame(0))
        APP.processEvents()

    def tearDown(self):
        self.window.close()
        self.window.deleteLater()
        APP.processEvents()

    def test_mapping_uses_actual_letterboxed_picture_at_multiple_sizes(self):
        for size in ((640, 400), (1280, 760), (1600, 900)):
            self.window.resize(*size)
            APP.processEvents()
            rect = self.preview._target_rect()
            self.assertEqual(self.preview.normalized_position(QPointF(rect.topLeft())), (0, 0))
            self.assertEqual(
                self.preview.normalized_position(QPointF(rect.bottomRight())), (65535, 65535)
            )
            center = self.preview.normalized_position(
                QPointF(rect.x() + (rect.width() - 1) / 2, rect.y() + (rect.height() - 1) / 2)
            )
            self.assertEqual(center, (32768, 32768))
            self.assertEqual(self.preview.y(), TITLE_HEIGHT)
            self.assertFalse(self.preview.video_contains(QPointF(-1, -1)))
            self.assertFalse(
                self.preview.video_contains(QPointF(rect.x() + rect.width(), rect.y()))
            )

    def test_first_click_moves_before_down_and_up_and_keyboard_is_single(self):
        point = self.preview._target_rect().center()
        QTest.mouseClick(self.preview, Qt.MouseButton.LeftButton, pos=point)
        self.assertEqual(
            [event.event_type for event in self.events],
            [
                EventType.MOUSE_MOVE,
                EventType.MOUSE_BUTTON,
                EventType.MOUSE_MOVE,
                EventType.MOUSE_BUTTON,
            ],
        )
        self.assertEqual(
            [event.pressed for event in self.events if event.event_type == EventType.MOUSE_BUTTON],
            [True, False],
        )
        self.assertTrue(self.events[1].extra["positioned"])
        self.events.clear()
        QTest.keyClick(self.preview, Qt.Key.Key_A)
        self.assertEqual(
            [(event.key_code, event.pressed) for event in self.events], [(65, True), (65, False)]
        )
        self.events.clear()
        QTest.keyClick(self.preview, Qt.Key.Key_Tab)
        self.assertEqual(
            [(event.key_code, event.pressed) for event in self.events], [(9, True), (9, False)]
        )

    def test_watch_and_empty_picture_do_not_capture(self):
        self.window.apply_settings(ViewerSettings(control_enabled=False))
        QTest.mouseClick(
            self.preview, Qt.MouseButton.LeftButton, pos=self.preview._target_rect().center()
        )
        self.assertFalse(self.preview.captured)
        self.assertFalse(self.events)
        self.window.apply_settings(ViewerSettings(control_enabled=True))
        self.preview.clear()
        self.assertFalse(self.preview.capture_input())

    def test_drag_sends_final_position_and_releases_outside_video(self):
        rect = self.preview._target_rect()
        QTest.mousePress(self.preview, Qt.MouseButton.LeftButton, pos=rect.center())
        point = QPointF(rect.x() - 2, rect.center().y())
        move = QMouseEvent(
            QEvent.Type.MouseMove,
            point,
            point,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        APP.sendEvent(self.preview, move)
        self.assertFalse(self.preview.captured)
        self.assertEqual(self.events[-1].event_type, EventType.MOUSE_MOVE)
        self.assertEqual(self.events[-1].x, 0)
        self.assertFalse(self.focuses[-1])

    def test_black_bar_and_toolbar_clicks_stay_local(self):
        QTest.mouseClick(self.preview, Qt.MouseButton.LeftButton, pos=QPoint(1, 1))
        QTest.mouseClick(self.window.toolbar, Qt.MouseButton.LeftButton, pos=QPoint(150, 20))
        self.assertFalse(self.events)
        self.assertFalse(self.focuses)

    def test_black_bar_reentry_resumes_once_but_manual_release_does_not(self):
        view = self.preview
        view.set_frame(Frame(data=bytes(1920 * 1080 * 4), width=1920, height=1080))

        def move(point):
            pos = QPointF(point)
            APP.sendEvent(
                view,
                QMouseEvent(
                    QEvent.Type.MouseMove,
                    pos,
                    pos,
                    Qt.MouseButton.NoButton,
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                ),
            )

        for height in (1040, 1080):
            self.window.resize(1920, height)
            APP.processEvents()
            rect = view._target_rect()
            bar = QPoint(rect.left() - 1, rect.center().y())
            self.assertTrue(view.rect().contains(bar))
            self.assertTrue(view.capture_input())
            move(bar)
            self.assertFalse(view.captured)
            self.assertEqual(self.events[-1].x, 0)
            self.events.clear()
            QTest.mouseClick(view, Qt.MouseButton.LeftButton, pos=bar)
            self.assertFalse(self.events)
            with patch.object(QApplication, "widgetAt", return_value=view):
                move(rect.center())
                self.assertTrue(view.captured)
                self.assertEqual(len(self.events), 1)
                self.assertEqual(self.events[0].x, view.normalized_position(rect.center())[0])
                move(bar)
                view.release_input()
                move(rect.center())
                self.assertFalse(view.captured)

    def test_focus_loss_panel_minimize_and_watch_each_release_capture(self):
        actions = [
            lambda: APP.sendEvent(self.preview, QEvent(QEvent.Type.FocusOut)),
            self.window.toggle_controls,
            self.window.minimize_window,
            lambda: self.window.apply_settings(ViewerSettings(control_enabled=False)),
        ]
        for action in actions:
            self.window.panel.hide()
            self.window.showNormal()
            self.window.activateWindow()
            self.window.apply_settings(ViewerSettings(control_enabled=True))
            APP.processEvents()
            self.assertTrue(self.preview.capture_input())
            action()
            self.assertFalse(self.preview.captured)
            self.assertFalse(self.focuses[-1])
        self.assertEqual(self.focuses.count(True), self.focuses.count(False))

    def test_wheel_targets_current_position_and_relative_button_does_not_warp(self):
        self.assertTrue(self.preview.capture_input())
        point = QPointF(self.preview._target_rect().center())
        wheel = QWheelEvent(
            point,
            point,
            QPoint(),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        APP.sendEvent(self.preview, wheel)
        self.assertEqual(
            [event.event_type for event in self.events],
            [EventType.MOUSE_MOVE, EventType.MOUSE_WHEEL],
        )
        self.preview.set_mouse_mode("relative")
        self.events.clear()
        QTest.mouseClick(self.preview, Qt.MouseButton.RightButton, pos=point.toPoint())
        self.assertEqual(
            [event.event_type for event in self.events],
            [EventType.MOUSE_BUTTON, EventType.MOUSE_BUTTON],
        )

    def test_fullscreen_reuses_window_and_preserves_picture_rectangle_when_captured(self):
        self.window.toggle_fullscreen()
        APP.processEvents()
        rect = self.preview.geometry()
        self.assertTrue(self.preview.capture_input())
        self.assertFalse(self.window.toolbar.isVisible())
        self.assertEqual(self.preview.geometry(), rect)
        self.window.release_input()
        self.assertTrue(self.window.toolbar.isVisible())
        self.assertEqual(self.preview.geometry(), rect)
        self.window.toggle_fullscreen()
        self.assertFalse(self.window.isFullScreen())

    def test_picture_label_uses_mbps_outside_input(self):
        dialog = PictureDialog({"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 4000})
        self.assertEqual(
            dialog.layout().labelForField(dialog.bitrate.parentWidget()).text(), "码率（Mbps）"
        )
        self.assertEqual(dialog.bitrate_value.text(), "4")
        self.assertEqual(dialog.picture()["bitrate_kbps"], 4000)
        dialog.close()

    def test_three_modes_and_cursor_updates_keep_last_known_visibility(self):
        self.assertEqual(
            [self.window.mouse_mode.itemData(i) for i in range(3)], ["smart", "remote", "local"]
        )
        self.preview.set_cursor_state({"mode": "smart", "visible": False})
        self.assertTrue(self.preview._relative)
        self.preview.set_cursor_state({"mode": "smart", "visible": None})
        self.assertTrue(self.preview._relative)
        self.preview.set_cursor_state({"mode": "remote", "visible": True})
        self.assertTrue(self.preview._relative)
        self.preview.set_cursor_state({"mode": "smart", "visible": True})
        self.assertFalse(self.preview._relative)
        self.preview.set_mouse_mode("local")
        self.preview.request_mouse_mode()
        self.assertFalse(self.preview.capture_input())
        self.preview.set_cursor_state({"mode": "local", "visible": True})
        self.assertTrue(self.preview.capture_input())
        self.assertFalse(self.preview._relative)

    def test_remote_visibility_switches_mouse_without_releasing_input(self):
        view = self.preview
        view.set_mouse_mode("remote")
        view.set_cursor_state({"mode": "remote", "visible": True})
        self.assertTrue(view.capture_input())
        changed = []
        view.capture_changed.connect(changed.append)
        with (
            patch.object(view, "_start_relative_mouse") as start,
            patch.object(view, "_stop_relative_mouse") as stop,
            patch.object(view, "unsetCursor") as restore,
        ):
            for visible in (False, None, False, True, True, False, True):
                view.set_cursor_state({"mode": "remote", "visible": visible})
                self.assertTrue(view.captured)
                self.assertEqual(view.cursor().shape(), Qt.CursorShape.BlankCursor)
            self.assertEqual((start.call_count, stop.call_count), (2, 2))
            restore.assert_not_called()
        self.assertEqual(changed, [])
        self.assertEqual(self.focuses, [True])

    def test_mouse_transition_failure_releases_once(self):
        view = self.preview
        self.assertTrue(view.capture_input())
        errors = []
        view.input_error.connect(errors.append)
        with patch.object(view, "_start_relative_mouse", side_effect=OSError("unavailable")):
            view.set_cursor_state({"mode": "smart", "visible": False})
        self.assertFalse(view.captured)
        self.assertEqual(self.focuses, [True, False])
        self.assertEqual(len(errors), 1)

    def test_release_shortcut_discards_queued_input_and_requires_new_click(self):
        view = self.preview
        self.assertTrue(view.capture_input())
        hook = view._keyboard_hook = Mock()
        hook.read_all.return_value = [
            InputEvent(EventType.KEY, key_code=18, pressed=True),
            InputEvent(
                EventType.KEY, key_code=90, pressed=True, extra={"local_shortcut": "release"}
            ),
            InputEvent(EventType.KEY, key_code=90, pressed=False),
        ]
        view._poll_keyboard()
        self.assertFalse(view.captured)
        self.assertFalse(view._hover_resume)
        hook.close.assert_called_once()
        self.assertEqual([e.key_code for e in self.events], [18])
        self.assertTrue(view.capture_input())
        view._poll_keyboard()
        self.assertEqual([e.key_code for e in self.events], [18])

    def test_windows_shortcuts_and_qt_keys_have_one_owner_across_leave_and_reentry(self):
        from backend.input_capture.windows import send_input_hook as impl

        view = self.preview
        self.assertTrue(view.capture_input())
        hook = view._keyboard_hook = impl.SendInputHookCapture(keyboard_only=True)
        with patch.object(impl.user32, "CallNextHookEx", return_value=0):
            for vk, down in ((0xA4, True), (90, True), (90, False), (0xA4, False)):
                data = impl._KBDLLHOOKSTRUCT(vkCode=vk)
                msg = impl.WM_SYSKEYDOWN if down else impl.WM_SYSKEYUP
                self.assertEqual(hook._keyboard_callback(0, msg, ctypes.addressof(data)), 1)
        QTest.keyClick(view, Qt.Key.Key_A)
        self.assertEqual([e.key_code for e in self.events], [0xA4, 90, 90, 0xA4, 65, 65])
        self.assertTrue(view.captured)
        QTest.keyPress(view, Qt.Key.Key_B)
        hook._enqueue(InputEvent(EventType.KEY, key_code=18, pressed=True))
        APP.sendEvent(view, QEvent(QEvent.Type.Leave))
        self.assertFalse(view.captured)
        self.assertEqual(hook.read_all(), [])
        with patch.object(QApplication, "widgetAt", return_value=view):
            self.assertTrue(view.resume_hover_input(QPointF(view._target_rect().center())))
        view._keyboard_hook = impl.SendInputHookCapture(keyboard_only=True)
        self.events.clear()
        QTest.keyRelease(view, Qt.Key.Key_B)
        self.assertEqual(self.events, [])
        self.window.set_input_available(False)
        self.assertFalse(view.captured)
        QTest.keyClick(view, Qt.Key.Key_R, Qt.KeyboardModifier.AltModifier)
        self.assertEqual(self.events, [])

    def test_stationary_pointer_outside_resized_video_loses_shortcuts(self):
        view = self.preview
        self.assertTrue(view.capture_input())
        hook = view._keyboard_hook = Mock()
        with (
            patch.object(QApplication, "platformName", return_value="windows"),
            patch(
                "frontend.desktop.ui.preview.QCursor.pos",
                return_value=view.mapToGlobal(QPoint(-1, 0)),
            ),
        ):
            view._poll_keyboard()
        hook.close.assert_called_once()
        hook.read_all.assert_not_called()
        self.assertFalse(view.captured)
        self.assertTrue(view._hover_resume)
        self.assertFalse(self.events)

    def test_local_mode_waits_for_cursor_free_video_before_capture(self):
        self.preview.set_mouse_mode("local")
        self.preview.request_mouse_mode()
        self.preview.set_cursor_state({"mode": "local", "visible": True, "pts": 90000})
        self.assertFalse(self.preview.capture_input())
        self.preview.set_frame(_synthetic_frame(0).with_data(_synthetic_frame(0).data, pts=90000))
        self.assertTrue(self.preview.capture_input())
        self.assertTrue(self.preview._native_pointer())
        self.preview.set_sensitivity(5)
        self.assertFalse(self.preview._native_pointer())

    def test_sensitivity_slider_reset_and_absolute_delta_scaling(self):
        self.window.sensitivity.setValue(50)
        self.assertEqual(self.window.sensitivity_value.text(), "5.0")
        self.preview.set_sensitivity(5)
        self.assertTrue(self.preview.capture_input())
        rect = self.preview._target_rect()
        start = QPointF(rect.center())
        self.preview._absolute_motion(start)
        self.preview._absolute_motion(start + QPointF(10, 0))
        self.assertEqual(
            self.events[-1].x, self.preview.normalized_position(start + QPointF(20, 0))[0]
        )
        self.preview.release_input()
        self.assertIsNone(self.preview._absolute_last)
        self.assertEqual(self.preview._sensitivity.remainder, [0, 0])

    def _picture(self) -> QRect:
        # video_viewport uses the bottom-left origin of OpenGL, Qt uses the top left.
        height = self.preview.height()
        x, y, width, video_height = self.preview.video_viewport(height, 1.0)
        return QRect(x, height - y - video_height, width, video_height)

    def _move(self, point: QPoint | QPointF) -> None:
        pos = QPointF(point)
        APP.sendEvent(
            self.preview,
            QMouseEvent(
                QEvent.Type.MouseMove,
                pos,
                pos,
                Qt.MouseButton.NoButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            ),
        )

    def _assert_pointer_mode(self, *, relative: bool) -> None:
        self.assertTrue(self.preview.capture_input())
        self.events.clear()
        self._move(self._picture().center())
        self.assertEqual(
            [event.event_type for event in self.events],
            [] if relative else [EventType.MOUSE_MOVE],
        )

    def _input_available(self, available: bool, /) -> None:
        self.window.set_input_available(available=available)

    def test_transient_send_failure_allows_new_capture_without_stale_keys(self) -> None:
        svc = _InputService(ViewerSettings(control_enabled=True))
        channel = _InputChannel()
        svc.bind_rtc(Mock(), channel)
        self.addCleanup(svc.stop)
        self.preview.bind_input(svc.send_input, svc.set_input_focus)
        svc.input_available.connect(self._input_available)
        self.assertTrue(self.preview.capture_input())
        with (
            patch.object(channel, "send_event", side_effect=OSError("transient")),
            patch.object(svc, "report_input_failure") as report,
        ):
            QTest.keyClick(self.preview, Qt.Key.Key_A)
        report.assert_called_once()
        self.assertFalse(self.preview.captured)
        self.assertTrue(svc.input_released(channel))
        self.assertTrue(self.preview.capture_input())
        QTest.keyClick(self.preview, Qt.Key.Key_B)
        self.assertEqual(
            [(e.key_code, e.pressed) for e in channel.events],
            [(66, True), (66, False)],
        )
        channel.close()
        QTest.keyClick(self.preview, Qt.Key.Key_C)
        self.assertEqual(len(channel.events), 2)
        self.assertFalse(self.preview.control_enabled)
        self.assertFalse(self.preview.capture_input())


class MouseMathTests(unittest.TestCase):
    def test_migration_bounds_and_fractional_relative_motion(self):
        self.assertEqual(mouse_mode("absolute"), "smart")
        self.assertEqual(mouse_mode("relative"), "remote")
        self.assertEqual(mouse_mode("broken"), "smart")
        self.assertEqual(mouse_mode([]), "smart")
        self.assertEqual(mouse_mode({}), "smart")
        for value, expected in ((None, 0), (float("nan"), 0), (100, 5), (-100, -5)):
            self.assertEqual(sensitivity_value(value), expected)
        sensitivity = MouseSensitivity(-5)
        self.assertEqual(sensitivity.relative(1, -1), (0, 0))
        self.assertEqual(sensitivity.relative(1, -1), (1, -1))
        for mode in ("smart", "remote", "local"):
            self.assertFalse(relative_mouse(mode, True))
            self.assertTrue(relative_mouse(mode, False))

    def test_cursor_negative_origin_hotspot_scaling_and_monochrome_inversion(self):
        frame = Frame(data=bytes([20, 40, 60, 255]) * 16, width=4, height=4)
        state = CursorState(-99, 1, 1, 1, 1, 1, True, bytes([200, 100, 50, 255]))
        result = CursorOverlay(origin=(-100, 0)).composite(frame, state)
        self.assertEqual(result.data[:4], state.image)
        self.assertEqual(frame.data[:4], bytes([20, 40, 60, 255]))
        inversion = CursorState(0, 0, 1, 1, image=bytes([255] * 4), background=bytes(4))
        result = CursorOverlay(scale_x=2, scale_y=2).composite(frame, inversion)
        self.assertEqual(result.data[:4], bytes([235, 215, 195, 255]))
        self.assertEqual(result.data[4:8], result.data[:4])


class ServiceInputTests(unittest.TestCase):
    def test_stalled_progress_retries_same_epoch_then_releases(self):
        svc = self.service
        channel = svc._control
        svc.input_recovery.connect(lambda ch, msg: svc.recover_input(ch, msg, True))
        warnings = []
        svc.log.connect(lambda msg, level: warnings.append(msg))
        with patch("frontend.desktop.service.time.monotonic", return_value=10) as clock:
            svc.set_input_focus(True)
            svc._input_progress(dict(epoch=1, seq=0, beats=1))
            for i in range(12):
                clock.return_value = 10 + i / 10
                svc.send_input(
                    InputEvent(EventType.MOUSE_MOVE, x=i, extra=dict(coordinates="normalized"))
                )
            svc._input_progress(dict(epoch=1, seq=0, beats=20))
            svc.input_heartbeat(channel)
            self.assertTrue(svc._recovering)
            self.assertEqual(svc._input_epoch, 2)
            for stamp in (11.2, 11.7, 11.8, 12.3):
                clock.return_value = stamp
                svc.input_heartbeat(channel)
            self.assertEqual(
                [c.args[0].args["epoch"] for c in channel.send_command.call_args_list], [1, 2, 2, 2]
            )
            clock.return_value = 13.2
            self.assertFalse(svc.input_heartbeat(channel))
            self.assertFalse(svc._input_captured)
            self.assertFalse(svc._recovering)
            self.assertIsNone(svc._pending_position)
            self.assertTrue(warnings)
            svc.recover_input(channel, ControlCommand("input_ready", dict(epoch=2)), True)
            self.assertFalse(svc._input_captured)
            self.assertTrue(svc.set_input_focus(True))

    def test_legacy_idle_and_stale_progress_are_distinct(self):
        svc = self.service
        svc.set_input_focus(True)
        now = time.monotonic()
        self.assertIsNone(svc._input_stall(now + 10))
        svc._input_progress(dict(epoch=1, beats=1, seq=0))
        self.assertIsNone(svc._input_stall(now + 1.5))
        self.assertEqual(svc._input_stall(now + 3), "进度回传中断")
        svc._beat_at = now - 3
        svc._input_progress(dict(epoch=0, beats=8, seq=0))
        self.assertEqual(svc._input_stall(now), "心跳无进展")

    def test_early_retry_and_current_active_progress_confirm_only_once(self):
        svc = self.service
        channel = svc._control
        pending = []
        svc.input_recovery.connect(lambda c, m: pending.append(m))
        with patch("frontend.desktop.service.time.monotonic", return_value=10) as clock:
            svc.set_input_focus(True)
            svc.recover_input(channel, ControlCommand("input_expired", dict(epoch=1)), True)
            svc.send_input(
                InputEvent(EventType.MOUSE_MOVE, x=20, extra=dict(coordinates="normalized"))
            )
            clock.return_value = 10.125
            svc.input_heartbeat(channel)
            svc.recover_input(channel, pending.pop(), True)
            self.assertEqual(channel.send_command.call_count, 3)
            for epoch, active, beats in [(1, True, 1), (2, False, 1), (2, True, 0)]:
                svc._input_progress(dict(epoch=epoch, active=active, beats=beats, seq=0))
            self.assertFalse(pending)
            clock.return_value = 10.2
            svc._input_progress(dict(epoch=2, active=True, beats=1, seq=0))
            self.assertTrue(svc._recovering)
            clock.return_value = 10.25
            svc.recover_input(channel, pending.pop(), True)
            svc.recover_input(channel, ControlCommand("input_ready", dict(epoch=2)), True)
            channel.send_reliable_event.assert_called_once()
            self.assertEqual(
                svc.stats.extra["input_recovery"],
                dict(epoch=2, attempts=2, source="progress", wait_ms=200, ui_ms=50),
            )

    def test_queued_progress_cannot_restore_focus(self):
        svc = self.service
        channel = svc._control
        pending = []
        svc.input_recovery.connect(lambda c, m: pending.append(m))
        svc.set_input_focus(True)
        svc.recover_input(channel, ControlCommand("input_expired", dict(epoch=1)), True)
        svc.send_input(InputEvent(EventType.MOUSE_MOVE, x=20, extra=dict(coordinates="normalized")))
        svc._input_progress(dict(epoch=2, active=True, beats=1, seq=0))
        svc.recover_input(channel, pending.pop(), False)
        self.assertFalse(svc._input_captured)
        channel.send_reliable_event.assert_not_called()

    def test_recovery_survives_lost_request_and_lost_ready(self):
        svc = self.service
        channel = svc._control
        svc.input_recovery.connect(lambda ch, msg: svc.recover_input(ch, msg, True))
        applied, notices = [], []
        host = InputSession(lambda e: applied.append(e.x) or True, notify=notices.append)
        with patch("frontend.desktop.service.time.monotonic", return_value=10) as clock:
            svc.set_input_focus(True)
            host.receive(focus(1))
            svc.recover_input(channel, ControlCommand("input_expired", dict(epoch=1)), True)
            for stamp in (10.6, 11.2):
                clock.return_value = stamp
                svc.input_heartbeat(channel)
                host.receive(channel.send_command.call_args.args[0])
            self.assertEqual(len(notices), 2)
            svc.recover_input(channel, notices[-1], True)
            channel.send_event.side_effect = channel.send_reliable_event.side_effect = host.receive
            for i in range(100):
                svc.send_input(
                    InputEvent(EventType.MOUSE_MOVE, x=i, extra=dict(coordinates="normalized"))
                )
            self.assertEqual(applied, list(range(100)))

    def test_recovery_only_keeps_last_position_for_current_capture(self):
        svc = self.service
        channel = svc._control
        self.assertTrue(svc.set_input_focus(True))
        expired = ControlCommand("input_expired", {"epoch": svc._input_epoch})
        svc.recover_input(channel, expired, True)
        svc.recover_input(channel, expired, True)
        self.assertEqual(channel.send_command.call_count, 2)
        self.assertTrue(channel.send_command.call_args.args[0].args["recover"])
        for x in (1, 2):
            svc.send_input(
                InputEvent(EventType.MOUSE_MOVE, x=x, y=2, extra={"coordinates": "normalized"})
            )
        svc.send_input(key())
        svc.send_input(
            InputEvent(EventType.MOUSE_MOVE, x=3, y=4, extra={"coordinates": "relative"})
        )
        svc.send_input(InputEvent(EventType.MOUSE_BUTTON, button=1, pressed=True))
        svc.send_input(InputEvent(EventType.MOUSE_WHEEL, delta=120))
        ready = ControlCommand("input_ready", {"epoch": svc._input_epoch})
        svc.recover_input(Mock(), ready, True)
        svc.recover_input(channel, ControlCommand("input_ready", {"epoch": 1}), True)
        channel.send_event.assert_not_called()
        svc.recover_input(channel, ready, True)
        svc.recover_input(channel, ready, True)
        channel.send_event.assert_not_called()
        channel.send_reliable_event.assert_called_once()
        self.assertEqual(channel.send_reliable_event.call_args.args[0].x, 2)
        svc.recover_input(
            channel, ControlCommand("input_expired", {"epoch": svc._input_epoch}), True
        )
        ready = ControlCommand("input_ready", {"epoch": svc._input_epoch})
        svc.set_control_enabled(False, svc._viewer_live)
        svc.recover_input(channel, ready, True)
        self.assertFalse(svc._input_captured)
        self.assertFalse(svc._recovering)

    def test_webrtc_heartbeat_recovery_without_video_reconnect(self):
        from aiortc import RTCConfiguration, RTCPeerConnection

        async def run():
            loop = asyncio.get_running_loop()
            errors, applied = [], []
            viewer, host = self.service, SessionService()
            tx, rx = [RtcControlChannel(loop, errors.append) for _ in range(2)]
            viewer._control, host._control = tx, rx
            session = host._input_session = InputSession(
                lambda e: applied.append(e.x) or True, notify=rx.send_command
            )
            settings = HostSettings(allow_inject=True)
            rx.on_message(lambda m: host._on_remote_input(m, settings))
            tx.on_message(lambda m: viewer._on_remote_event(m, viewer._viewer_live))
            viewer.input_recovery.connect(lambda c, m: viewer.recover_input(c, m, True))
            a, b = [RTCPeerConnection(RTCConfiguration(iceServers=[])) for _ in range(2)]
            b.on("datachannel", rx.attach)
            tx.attach(a.createDataChannel("control", ordered=True))
            tx.attach(a.createDataChannel("motion", ordered=False, maxRetransmits=0))

            async def until(condition):
                while not condition():
                    await asyncio.sleep(0.01)

            try:
                await a.setLocalDescription(await a.createOffer())
                await b.setRemoteDescription(a.localDescription)
                await b.setLocalDescription(await b.createAnswer())
                await a.setRemoteDescription(b.localDescription)
                await until(lambda: tx.state == rx.state == ChannelState.OPEN)
                self.assertTrue(viewer.set_input_focus(True))
                await until(lambda: session.active)
                old = session.epoch
                session.heartbeat = time.monotonic() - 2.15
                session.watchdog()
                await until(
                    lambda: session.epoch > old and session.active and not viewer._recovering
                )
                self.assertFalse(session.receive(focus(old)))
                for i in range(100):
                    if i % 10 == 0:
                        viewer.input_heartbeat(tx)
                    self.assertTrue(
                        viewer.send_input(
                            InputEvent(
                                EventType.MOUSE_MOVE, x=i, y=10, extra={"coordinates": "normalized"}
                            )
                        )
                    )
                    await asyncio.sleep(0.005)
                await until(lambda: len(applied) == 100)
                self.assertEqual(applied, list(range(100)))
                self.assertEqual(rx.snapshot()["rx"], tx.snapshot()["tx"])
                self.assertEqual(rx.snapshot()["rx"]["motion"], 99)
                self.assertEqual(a.connectionState, "connected")
                self.assertEqual(errors, [])
            finally:
                viewer.set_input_focus(False)
                await asyncio.gather(a.close(), b.close())
                viewer._control = None

        asyncio.run(asyncio.wait_for(run(), 20))

    def setUp(self):
        self.service = SessionService()
        self.service._mode = "viewer"
        self.service._viewer_live = ViewerSettings(control_enabled=True)
        self.service._control = Mock(state=ChannelState.OPEN)

    def tearDown(self):
        self.service._stop_control()

    def test_events_require_capture_and_keep_epoch_order(self):
        self.assertFalse(self.service.send_input(key()))
        self.assertTrue(self.service.set_input_focus(True))
        self.service.send_input(key())
        channel = self.service._control
        sent_epoch = channel.send_event.call_args.args[0].extra["epoch"]
        self.assertEqual(channel.send_command.call_args.args[0].args["epoch"], sent_epoch)
        self.service.set_input_focus(False)
        self.assertGreater(channel.send_command.call_args.args[0].args["epoch"], sent_epoch)
        self.assertFalse(self.service.send_input(key()))

    def test_control_disconnect_releases_remote_buttons(self):
        events = []
        self.service._input_session = InputSession(lambda event: events.append(event) or True)
        self.service._input_session.receive(focus())
        self.service._input_session.receive(key())
        self.service._stop_control()
        self.assertEqual([event.pressed for event in events], [True, False])

    def test_tcp_peer_close_releases_a_held_button_without_session_notification(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        host, viewer = SessionService(), SessionService()
        events = []
        host._mode = "host"
        host._injector = Mock()
        host._injector.inject.side_effect = lambda event: events.append(event) or True
        viewer._mode = "viewer"
        settings = ViewerSettings(control_host="127.0.0.1", control_port=port, control_enabled=True)
        viewer._viewer_live = settings

        def wait(predicate):
            deadline = time.monotonic() + 4
            while not predicate():
                if time.monotonic() > deadline:
                    self.fail("TCP control state did not settle")
                APP.processEvents()
                time.sleep(0.01)

        try:
            host._start_control_server(HostSettings(control_port=port))
            viewer._start_control_client(settings)
            wait(lambda: viewer._control is not None and viewer._control.state == ChannelState.OPEN)
            self.assertTrue(viewer.set_input_focus(True))
            self.assertTrue(
                viewer.send_input(
                    InputEvent(
                        EventType.MOUSE_BUTTON, button=1, pressed=True, extra={"positioned": True}
                    )
                )
            )
            wait(lambda: len(events) == 1)
            # Drop only the input socket; no release command or session "bye".
            viewer._control.close()
            wait(lambda: len(events) == 2)
            self.assertFalse(events[-1].pressed)
        finally:
            for service in (host, viewer):
                service._stop.set()
                service._stop_control()
                if service._control_worker is not None:
                    service._control_worker.join(timeout=3)

    def test_capture_and_injection_failures_use_existing_error_report(self):
        from frontend.desktop.paths import error_dir

        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(os.environ, {"ELINK_DATA_DIR": root}),
        ):
            self.service._mode = "host"
            self.service._input_session = InputSession(self.service._inject_remote_input)
            self.service._injector = Mock()
            self.service._injector.inject.side_effect = OSError("SendInput denied")
            self.service._on_remote_input(focus(), HostSettings())
            self.service._on_remote_input(key(), HostSettings())
            reports = list(error_dir().glob("*.txt"))
            self.assertEqual(len(reports), 1)
            text = reports[0].read_text(encoding="utf-8")
            self.assertIn("SendInput denied", text)
            self.assertIn("traceback", text)
            self.assertFalse(self.service._input_session.active)

    def _recover(self, channel: ControlChannel, message: ControlCommand) -> None:
        self.service.recover_input(channel, message, allowed=True)

    def _pending_recovery(self) -> list[ControlCommand]:
        pending: list[ControlCommand] = []

        def enqueue(_channel: ControlChannel, message: ControlCommand) -> None:
            pending.append(message)

        self.service.input_recovery.connect(enqueue)
        return pending

    def test_failed_recovery_releases_focus_and_discards_queued_motion(self) -> None:
        svc, channel = self.service, self.channel
        self.assertTrue(svc.set_input_focus(active=True))
        svc.recover_input(channel, ControlCommand("input_expired", {"epoch": 1}), allowed=True)
        svc.send_input(InputEvent(EventType.MOUSE_MOVE, x=30, extra={"coordinates": "normalized"}))
        state: list[bool] = []
        svc.input_available.connect(state.append)
        with (
            patch.object(channel, "send_command", side_effect=[OSError("transient"), None]),
            patch.object(svc, "report_input_failure") as report,
        ):
            svc.recover_input(channel, ControlCommand("input_retry", {"epoch": 2}), allowed=True)
        report.assert_called_once()
        self.assertEqual(state, [True])
        self.assertTrue(svc.input_released(channel))
        self.assertFalse(svc.has_pending_motion())
        self.assertFalse(svc.input_snapshot()["recovering"])
        self.assertTrue(svc.set_input_focus(active=True))
        svc.recover_input(channel, ControlCommand("input_ready", {"epoch": 2}), allowed=True)
        self.assertFalse(channel.reliable)
        self.assertTrue(svc.send_input(key()))
        self.assertGreater(channel.events[-1].extra["epoch"], 2)

    def test_disconnect_blocks_recapture_while_waiting_for_peer_ack(self) -> None:
        svc, channel = self.service, self.channel
        self.assertTrue(svc.set_input_focus(active=True))
        states: list[bool] = []
        svc.input_available.connect(states.append)
        svc.expect_stop(stop_media=False)
        self.assertEqual(states, [False])
        self.assertIs(channel.state, ChannelState.OPEN)
        self.assertFalse(svc.stop_event.is_set())
        self.assertFalse(channel.commands[-1].args["active"])
        self.assertFalse(svc.set_input_focus(active=True))
        self.assertFalse(svc.send_input(key()))
        self.assertFalse(channel.events)
        self.assertEqual([cmd.args["active"] for cmd in channel.commands], [True, False])


@unittest.skipUnless(sys.platform == "win32", "Windows API adapter")
class WindowsAdapterTests(unittest.TestCase):
    def test_selected_monitor_normalized_mapping_and_legacy_pixels(self):
        from backend.input_injection.windows.send_input import SendInputInjector

        injector = SendInputInjector(region=(-1920, -200, 1920, 1080))
        with patch.object(injector, "_absolute_move", return_value=True) as move:
            injector.inject(
                InputEvent(EventType.MOUSE_MOVE, x=0, y=0, extra={"coordinates": "normalized"})
            )
            move.assert_called_with(-1920, -200)
            injector.inject(
                InputEvent(
                    EventType.MOUSE_MOVE, x=65535, y=65535, extra={"coordinates": "normalized"}
                )
            )
            move.assert_called_with(-1, 879)
            injector.inject(InputEvent(EventType.MOUSE_MOVE, x=30, y=40))
            move.assert_called_with(30, 40)

    def test_absolute_motion_warns_only_on_sustained_stationary_system_pointer(self):
        from backend.input_injection.windows import send_input as impl

        injector = impl.SendInputInjector(region=(0, 0, 1920, 1080))
        with (
            patch.object(impl.time, "monotonic", return_value=0.0) as clock,
            patch.object(impl.user32, "GetPhysicalCursorPos", return_value=True) as position,
            patch.object(injector, "_send_mouse", return_value=True) as send,
            patch.object(impl.logger, "warning") as warning,
        ):

            def move(x, epoch=1):
                clock.return_value += 0.125
                event = InputEvent(
                    EventType.MOUSE_MOVE,
                    x=x,
                    y=5000,
                    extra={"coordinates": "normalized", "epoch": epoch},
                )
                self.assertTrue(injector.inject(event))

            for _ in range(8):
                move(1000)
            for i in range(4):
                move(2000 + i * 1000)
            for i in range(4):
                move(6000 + i * 1000, epoch=3)
            warning.assert_not_called()
            position.return_value = False
            move(10000, epoch=3)
            samples = position.call_count
            clock.return_value -= 0.1
            move(10500, epoch=3)
            self.assertEqual(position.call_count, samples)
            position.return_value = True
            for i in range(9):
                move(11000 + i * 1000, epoch=3)
            warning.assert_called_once()
            self.assertEqual(warning.call_args.args[1:], (3,))
            self.assertEqual(send.call_count, 27)
            warning.reset_mock()

            def moving(ptr):
                ptr._obj.x = position.call_count
                return True

            position.side_effect = moving
            for i in range(9):
                move(21000 + i * 1000, epoch=3)
            warning.assert_not_called()
            position.reset_mock()
            injector.inject(
                InputEvent(EventType.MOUSE_MOVE, x=8, extra={"coordinates": "relative"})
            )
            position.assert_not_called()

    def test_relative_move_buttons_and_sendinput_failure(self):
        from backend.input_injection.windows import send_input as impl

        injector = impl.SendInputInjector()
        items = []
        with patch.object(
            impl.user32,
            "SendInput",
            side_effect=lambda _, ptr, size: items.append(
                ctypes.cast(ptr, ctypes.POINTER(impl._INPUT)).contents.union.mi.dwFlags
            )
            or 1,
        ):
            injector.inject(
                InputEvent(EventType.MOUSE_MOVE, x=-7, y=9, extra={"coordinates": "relative"})
            )
            injector.inject(
                InputEvent(
                    EventType.MOUSE_BUTTON, button=1, pressed=True, extra={"positioned": True}
                )
            )
        self.assertEqual(items, [impl.MOUSEEVENTF_MOVE, impl.MOUSEEVENTF_LEFTDOWN])
        with patch.object(impl.user32, "SendInput", return_value=0):
            with self.assertRaises(impl.InjectionError) as caught:
                injector.inject(InputEvent(EventType.MOUSE_WHEEL, delta=120))
            self.assertEqual(caught.exception.detail["stage"], "SendInput")
        self.assertEqual(
            ctypes.sizeof(impl._INPUT), 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
        )

    def test_virtual_desktop_conversion_uses_negative_origin(self):
        from backend.input_injection.windows import send_input as impl

        injector = impl.SendInputInjector()
        metrics = {76: -1920, 77: -200, 78: 3840, 79: 1280}
        with (
            patch.object(impl.user32, "GetSystemMetrics", side_effect=metrics.__getitem__),
            patch.object(injector, "_send_mouse", return_value=True) as send,
        ):
            injector._absolute_move(-1920, -200)
            self.assertEqual((send.call_args.kwargs["dx"], send.call_args.kwargs["dy"]), (0, 0))
            injector._absolute_move(1919, 1079)
            self.assertEqual(
                (send.call_args.kwargs["dx"], send.call_args.kwargs["dy"]), (65535, 65535)
            )
            self.assertTrue(send.call_args.kwargs["flags"] & impl.MOUSEEVENTF_VIRTUALDESK)

    def test_partial_hook_install_failure_is_reported_and_unhooks_successful_handle(self):
        from backend.input_capture.windows import send_input_hook as impl

        with (
            patch.object(impl.user32, "SetWindowsHookExW", side_effect=[123, 0]),
            patch.object(impl.user32, "UnhookWindowsHookEx") as unhook,
            patch.object(impl.user32, "PostThreadMessageW"),
        ):
            hook = impl.SendInputHookCapture()
            with self.assertRaises(impl.HookError):
                hook.open()
            unhook.assert_called_once_with(123)
            self.assertIsNone(hook._thread)

    def test_keyboard_hook_only_intercepts_shell_keys_while_active(self):
        from backend.input_capture.windows import send_input_hook as impl

        hook = impl.SendInputHookCapture(keyboard_only=True)
        with patch.object(impl.user32, "CallNextHookEx", return_value=0):
            data = impl._KBDLLHOOKSTRUCT(vkCode=65, scanCode=30)
            self.assertEqual(hook._keyboard_callback(0, impl.WM_KEYDOWN, ctypes.addressof(data)), 0)
            self.assertEqual(hook.read_all(), [])
            data.vkCode = 0x5B
            self.assertEqual(hook._keyboard_callback(0, impl.WM_KEYDOWN, ctypes.addressof(data)), 1)
            self.assertEqual(len(hook.read_all()), 1)
            hook.active = lambda: False
            self.assertEqual(hook._keyboard_callback(0, impl.WM_KEYUP, ctypes.addressof(data)), 0)
            self.assertEqual(hook.read_all(), [])

    def test_shortcuts_own_both_edges_only_in_the_foreground_preview(self):
        from backend.input_capture.windows import send_input_hook as impl

        hook = impl.SendInputHookCapture(keyboard_only=True, foreground_window=123)

        def key(vk, down=True, flags=0):
            msg = impl.WM_SYSKEYDOWN if down else impl.WM_SYSKEYUP
            data = impl._KBDLLHOOKSTRUCT(vkCode=vk, flags=flags)
            return hook._keyboard_callback(0, msg, ctypes.addressof(data))

        with (
            patch.object(impl.user32, "CallNextHookEx", return_value=0),
            patch.object(impl.user32, "GetForegroundWindow", return_value=123) as foreground,
        ):
            for mod, vk in ((0xA4, 82), (0xA5, 90), (0x12, 9), (0x5B, 69), (0xA2, 67), (0xA1, 65)):
                self.assertEqual(
                    [key(mod), key(vk), key(vk), key(mod, False), key(vk, False)], [1] * 5
                )
                events = hook.read_all()
                self.assertEqual(
                    [(e.key_code, e.pressed) for e in events],
                    [(mod, True), (vk, True), (mod, False), (vk, False)],
                )
                self.assertFalse(any("local_shortcut" in e.extra for e in events))
            self.assertEqual([key(65), key(0xA4), key(65), key(65, False)], [0, 1, 0, 0])
            self.assertEqual(
                [key(82), key(82, False), key(90), key(90, False), key(0xA4, False)], [1] * 5
            )
            self.assertEqual([e.key_code for e in hook.read_all()], [0xA4, 82, 82, 90, 90, 0xA4])
            self.assertEqual(key(0xA4, flags=impl.LLKHF_INJECTED), 0)
            foreground.return_value = 456
            self.assertEqual([key(0xA4), key(90), key(0x5B)], [0, 0, 0])
            self.assertFalse(hook.read_all())

    def test_only_full_elink_chords_are_local_actions(self):
        from backend.input_capture.windows.send_input_hook import SendInputHookCapture

        for vk, action in ((90, "release"), (81, "disconnect")):
            hook = SendInputHookCapture(keyboard_only=True)
            for modifier in (0xA3, 0xA4, 0x10):
                self.assertEqual(hook._shortcut_route(modifier, True), "remote")
            self.assertEqual(hook._shortcut_route(vk, True), action)
            self.assertEqual(hook._shortcut_route(vk, True), "repeat")
        for vk in (0x77, 0x79, 0x7A):
            self.assertEqual(
                SendInputHookCapture(keyboard_only=True)._shortcut_route(vk, True), "qt"
            )

    def test_raw_input_uses_signed_hardware_deltas(self):
        raw = _RawInput()
        raw.header.kind = 0
        raw.mouse.x, raw.mouse.y = -8, 12
        self.assertEqual(RawMouseInput._relative_delta(raw), (-8, 12))
        raw.mouse.flags = 1
        self.assertIsNone(RawMouseInput._relative_delta(raw))

    def test_capture_preserves_negative_monitor_origin(self):
        from backend.config.schema import CaptureConfig

        self.assertEqual(
            CaptureConfig(region=(-1920, -200, 1919, 1079)).clamped_region(),
            (-1920, -200, 1918, 1078),
        )

    def test_cursor_confinement_converts_logical_to_native_client_pixels_and_releases(self):
        from ctypes import wintypes as w

        from backend.input_capture.windows.raw_mouse import CursorConfinement

        clip = CursorConfinement()
        api = Mock()

        def client(_, ptr):
            rect = ctypes.cast(ptr, ctypes.POINTER(w.RECT)).contents
            rect.right, rect.bottom = 1600, 900
            return True

        def origin(_, ptr):
            point = ctypes.cast(ptr, ctypes.POINTER(w.POINT)).contents
            point.x, point.y = -1600, 100
            return True

        def actual(ptr):
            rect = ctypes.cast(ptr, ctypes.POINTER(w.RECT)).contents
            rect.left, rect.top, rect.right, rect.bottom = -1400, 200, -200, 800
            return True

        clips = []

        def constrain(ptr):
            if ptr is None:
                clips.append(None)
            else:
                rect = ctypes.cast(ptr, ctypes.POINTER(w.RECT)).contents
                clips.append((rect.left, rect.top, rect.right, rect.bottom))
            return True

        api.GetClientRect.side_effect = client
        api.ClientToScreen.side_effect = origin
        api.GetClipCursor.side_effect = actual
        api.ClipCursor.side_effect = constrain
        clip._user = api
        clip.confine(123, (100, 50, 600, 300), (800, 450))
        clip.release()
        self.assertEqual(clips, [(-1400, 200, -200, 800), None])

    def test_raw_mouse_registers_target_and_unregisters_on_release(self):
        from backend.input_capture.windows import raw_mouse as impl

        api = Mock()
        devices = []

        def register(ptr, count, size):
            item = ctypes.cast(ptr, ctypes.POINTER(impl._RawInputDevice)).contents
            devices.append((item.flags, item.target))
            return True

        api.RegisterRawInputDevices.side_effect = register
        with patch.object(impl.c, "WinDLL", return_value=api):
            raw = impl.RawMouseInput()
            self.assertTrue(raw.start(123))
            raw.stop()
            self.assertFalse(raw.active)
        self.assertEqual(devices, [(0x100, 123), (1, None)])


def _record_into(values: list[_T]) -> Callable[[_T], bool]:
    def record(value: _T) -> bool:
        values.append(value)
        return True

    return record

def _record_x(values: list[int]) -> Callable[[InputEvent], bool]:
    def record(event: InputEvent) -> bool:
        values.append(event.x)
        return True

    return record

def _decode(data: bytes) -> InputEvent | ControlCommand:
    message = decode_json(FrameDecoder().push(data)[0][1])
    assert isinstance(message, (InputEvent, ControlCommand))
    return message

class _RecordingStream(RTCDataChannel):
    def __init__(self, label: str, sent: list[bytes]) -> None:
        super().__init__(Mock(), RTCDataChannelParameters(label=label), send_open=False)
        self.sent = sent
        self._setReadyState("open")

    def send(self, data: bytes | str) -> None:
        assert isinstance(data, bytes)
        self.sent.append(data)

    def queue_bytes(self, amount: int) -> None:
        self._addBufferedAmount(amount)

class _Clock:
    now = 10.0

    def monotonic(self) -> float:
        return self.now

class _InputPreview(PreviewWidget):
    def motion_reset(self) -> bool:
        return self._absolute_last is None and self._sensitivity.remainder == [0, 0]

class _InputService(SessionService):
    def __init__(
        self,
        settings: HostSettings | ViewerSettings,
        *,
        inject: Callable[[InputEvent], bool] | None = None,
    ) -> None:
        super().__init__()
        if isinstance(settings, HostSettings):
            assert inject is not None
            self._begin("host")
            self.live_host = settings
            self._injector = Mock(inject=inject)
        else:
            self._begin("viewer")
            self.live_viewer = settings

    def stall_reason(self, at: float) -> str | None:
        return self._input_stall(at)

    def has_pending_motion(self) -> bool:
        return self._pending_position is not None

    def start_tcp(self) -> TcpControlChannel:
        if self.live_host is not None:
            self._start_control_server(self.live_host)
        else:
            assert self.live_viewer is not None
            self._start_control_client(self.live_viewer)
        deadline = time.monotonic() + 4
        while self._control is None and time.monotonic() < deadline:
            APP.processEvents()
            time.sleep(0.01)
        channel = self._control
        assert isinstance(channel, TcpControlChannel)
        return channel

    def stop_tcp(self) -> None:
        self.stop_event.set()
        self.stop()
        if self._control_worker is not None:
            self._control_worker.join(timeout=3)

class _InputChannel(ControlChannel):
    def __init__(self) -> None:
        super().__init__()
        self.commands: list[ControlCommand] = []
        self.events: list[InputEvent] = []
        self.reliable: list[InputEvent] = []
        self.forward: Callable[[InputEvent], bool] | None = None
        self.open()

    def open(self) -> None:
        self.state = ChannelState.OPEN

    def close(self) -> None:
        self.state = ChannelState.CLOSED

    def _write(self, data: bytes) -> None:
        message = _decode(data)
        if isinstance(message, ControlCommand):
            self.commands.append(message)
        else:
            self.events.append(message)
            if self.forward is not None:
                self.forward(message)

    def send_reliable_event(self, event: InputEvent) -> None:
        self.reliable.append(event)
        if self.forward is not None:
            self.forward(event)

    def receive(self, message: Message) -> None:
        self._deliver(message, 0)

    def progress(self, epoch: int, beats: int, *, active: bool | None = None) -> None:
        report: dict[str, object] = {"epoch": epoch, "beats": beats, "seq": 0}
        if active is not None:
            report["active"] = active
        self.receive(ControlCommand("cursor", {"input_progress": report}))

class _WatchedRtcChannel(RtcControlChannel):
    def __init__(self, errors: list[Exception]) -> None:
        super().__init__(asyncio.get_running_loop(), errors.append)
        self.connected = asyncio.Event()

    def open(self) -> None:
        super().open()
        if self.state == ChannelState.OPEN:
            self.connected.set()

class WebRtcInputTests(unittest.IsolatedAsyncioTestCase):
    async def _connect(
        self,
        tx: _WatchedRtcChannel,
        rx: _WatchedRtcChannel,
    ) -> RTCPeerConnection:
        a, b = [RTCPeerConnection(RTCConfiguration(iceServers=[])) for _ in range(2)]
        self.addAsyncCleanup(a.close)
        self.addAsyncCleanup(b.close)
        b.on("datachannel", rx.attach)
        tx.attach(a.createDataChannel("control", ordered=True))
        tx.attach(a.createDataChannel("motion", ordered=False, maxRetransmits=0))
        await a.setLocalDescription(await a.createOffer())
        await b.setRemoteDescription(a.localDescription)
        await b.setLocalDescription(await b.createAnswer())
        await a.setRemoteDescription(b.localDescription)
        await asyncio.gather(tx.connected.wait(), rx.connected.wait())
        self.assertEqual(tx.state, ChannelState.OPEN)
        self.assertEqual(rx.state, ChannelState.OPEN)
        return a

    async def test_webrtc_heartbeat_recovery_without_video_reconnect(self) -> None:
        errors: list[Exception] = []
        applied: list[int] = []
        viewer = _InputService(ViewerSettings(control_enabled=True))
        host = _InputService(HostSettings(allow_inject=True), inject=_record_x(applied))
        tx, rx = _WatchedRtcChannel(errors), _WatchedRtcChannel(errors)
        self.addCleanup(viewer.stop)
        self.addCleanup(host.stop)
        session = host.bind_rtc(Mock(capture=None), rx)
        assert session is not None
        viewer.bind_rtc(Mock(capture=None), tx)
        changed = asyncio.Event()

        def receive(_message: Message) -> None:
            changed.set()

        def recover(channel: ControlChannel, message: ControlCommand) -> None:
            viewer.recover_input(channel, message, allowed=True)

        async def until(condition: Callable[[], bool]) -> None:
            while not condition():
                await changed.wait()
                changed.clear()

        rx.on_message(receive)
        tx.on_message(receive)
        viewer.input_recovery.connect(recover)
        async with asyncio.timeout(20):
            peer = await self._connect(tx, rx)
            self.assertTrue(viewer.set_input_focus(active=True))
            await until(lambda: session.active)
            old = session.epoch
            session.heartbeat = time.monotonic() - 2.15
            session.watchdog()

            def recovered() -> bool:
                return (
                    session.epoch > old
                    and session.active
                    and not viewer.input_snapshot()["recovering"]
                )

            await until(recovered)
            self.assertFalse(session.receive(focus(old)))
            for i in range(100):
                if i % 10 == 0:
                    viewer.input_heartbeat(tx)
                self.assertTrue(
                    viewer.send_input(
                        InputEvent(
                            EventType.MOUSE_MOVE,
                            x=i,
                            y=10,
                            extra={"coordinates": "normalized"},
                        ),
                    ),
                )
                await asyncio.sleep(0.005)
            await until(lambda: len(applied) == 100)
            self.assertEqual(applied, list(range(100)))
            self.assertEqual(rx.snapshot()["rx"], tx.snapshot()["tx"])
            received = rx.snapshot()["rx"]
            assert isinstance(received, dict)
            self.assertEqual(received["motion"], 99)
            self.assertEqual(peer.connectionState, "connected")
            self.assertEqual(errors, [])

if __name__ == "__main__":
    unittest.main()
