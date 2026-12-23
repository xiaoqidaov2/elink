"""Device navigation and connection modes without opening network sessions."""

from __future__ import annotations

import os
import sys
import time
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, Qt, QTimer
from PySide6.QtGui import QMouseEvent, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QStyle,
    QStyleOptionSlider,
)

from backend.platform import Platform, PlatformInfo
from frontend.desktop import icons
from frontend.desktop.connection import DesktopConnection
from frontend.desktop.discovery import DiscoveryService
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings
from frontend.desktop.settings import UiSettings
from frontend.desktop.theme import apply_theme
from frontend.desktop.ui.devices_page import ComputerName, DevicesPage
from frontend.desktop.ui.stream_window import PictureDialog
from frontend.desktop.ui.widgets import ClickableCard
from frontend.desktop.ui.window import PAGE_INDEX, MainWindow
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, PropertyMock, patch
import numpy as np
from PySide6.QtGui import QMouseEvent, QPainter, QPixmap, QStandardItemModel
from PySide6.QtNetwork import QTcpSocket
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel, QLineEdit, QMessageBox, QPushButton, QStyle, QStyleOptionSlider
from backend.media.audio.playback.windows.wasapi_playback import WasapiPlayback
from backend.media.frame import Frame
from frontend.desktop import diagnostics, icons
from frontend.desktop.service import HostSettings, SessionService, SessionStats, ViewerSettings
from frontend.desktop.ui.preview import PreviewWidget
from frontend.desktop.ui.stream_window import PictureDialog, StreamWindow

APP = QApplication.instance() or QApplication([])
apply_theme(APP)


def hover_action(menu, action):
    point = menu.actionGeometry(action).center()
    APP.sendEvent(
        menu,
        QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(point),
            QPointF(menu.mapToGlobal(point)),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        ),
    )
    QTest.qWait(350)


def save_menu_view(stream, name):
    widgets = [stream] + [
        menu
        for menu in (
            stream.panel,
            stream.picture_menu,
            stream.resolution_menu,
            stream.bitrate_menu,
            stream.mouse_menu,
        )
        if menu.isVisible()
    ]
    bounds = stream.frameGeometry()
    for widget in widgets[1:]:
        bounds = bounds.united(widget.frameGeometry())
    pixmap = QPixmap(bounds.size())
    pixmap.fill(Qt.GlobalColor.white)
    painter = QPainter(pixmap)
    for widget in widgets:
        painter.drawPixmap(widget.frameGeometry().topLeft() - bounds.topLeft(), widget.grab())
    painter.end()
    output = Path(__file__).resolve().parents[1] / "out" / f"20261118-menu-{name}.png"
    output.parent.mkdir(exist_ok=True)
    pixmap.save(str(output))


PEER = {
    "id": "a" * 16,
    "name": "Study computer",
    "ip": "192.168.1.108",
    "platform": "Windows 11",
    "version": "0.6.0",
    "hosting": True,
    "srt_port": 9000,
    "control_port": 7000,
    "session_port": 49321,
    "busy": False,
}


class DisplayModeTests(unittest.TestCase):
    def test_cpu_draw_counts_new_frames_only_and_gpu_fallback_keeps_frame(self):
        from backend.media.frame import Frame
        from frontend.desktop.ui.preview import PreviewWidget

        preview = PreviewWidget()
        self.addCleanup(preview.close)
        preview.resize(320, 180)
        preview.show()
        drawn = []
        preview.presented.connect(lambda: drawn.append(preview.actual_display_mode))
        preview.set_display_mode("cpu")
        frame = Frame(bytes((32, 64, 192, 255)) * 64, width=8, height=8)
        preview.set_frame(frame)
        APP.processEvents()
        self.assertEqual(drawn, ["cpu"])
        preview.set_display_mode("gpu")
        preview._gpu_fallback("test")
        preview.repaint()
        self.assertEqual(drawn, ["cpu"])
        self.assertEqual((preview.display_mode, preview.actual_display_mode), ("gpu", "cpu"))
        self.assertTrue(preview.has_frame)
        preview.set_frame(frame.with_data(frame.data, pts=1))
        APP.processEvents()
        self.assertEqual(drawn, ["cpu", "cpu"])


class DevicePageTests(unittest.TestCase):
    def test_legacy_extension_does_not_add_a_pairing_menu(self):
        self.page.open_peer(PEER["id"])
        self.page.set_peers([dict(PEER, pair_tls=True)])
        self.assertEqual([action.text() for action in self.page.menu.actions()], ["设备信息"])
        self.assertFalse(self.requests)

    def setUp(self):
        if sys.platform != "win32":
            self.enterContext(
                patch(
                    "frontend.desktop.ui.devices_page.detect",
                    return_value=PlatformInfo(Platform.WINDOWS, "x86_64"),
                )
            )
        self.page = DevicesPage(local_name="Local computer")
        self.page.set_peers([PEER])
        self.requests = []
        self.page.connect_peer.connect(lambda peer, control: self.requests.append((peer, control)))

    def tearDown(self):
        self.page.close()
        self.page.deleteLater()
        APP.processEvents()

    def test_row_opens_detail_without_connecting_and_back_returns_to_list(self):
        self.page.rows[1].open_button.click()
        self.assertEqual(self.page.stack.currentIndex(), 1)
        self.assertFalse(self.requests)
        self.page.back_button.click()
        self.assertEqual(self.page.stack.currentIndex(), 0)

    def test_control_and_watch_are_distinct_connection_requests(self):
        self.page.open_peer(PEER["id"])
        self.page.enter_button.click()
        self.page.watch_button.click()
        self.assertEqual([control for _, control in self.requests], [True, False])

    def test_confirming_device_cannot_be_watched_until_ready(self):
        self.page.open_peer(PEER["id"])
        for state, hint in (
            ({"confirmation": "pending"}, "确认"),
            ({"confirmation": "timeout"}, "刷新"),
            ({"busy": True}, "使用中"),
        ):
            self.page.set_peers([{**PEER, **state}])
            self.assertIn(hint, self.page.connection_hint.text())
            self.assertFalse(self.page.watch_button.isEnabled())
            self.page.watch_button.click()
            self.page._request_connection(False)
        self.assertFalse(self.requests)
        self.page.set_peers([PEER])
        self.page.watch_button.click()
        self.assertEqual(len(self.requests), 1)

    def test_linux_can_control_supported_remote_host_but_not_viewer_only_peer(self):
        self.enterContext(patch.dict(os.environ, WAYLAND_DISPLAY="wayland-0"))
        with patch(
            "frontend.desktop.ui.devices_page.detect",
            return_value=PlatformInfo(Platform.LINUX, "x86_64"),
        ):
            self.page.open_peer(PEER["id"])
            self.assertTrue(self.page.enter_button.isEnabled())
            self.page._request_connection(True)
            self.page.watch_button.click()
            self.assertEqual([mode for _, mode in self.requests], [True, False])
            viewer_only = {**PEER, "roles": ["viewer"]}
            self.page.set_peers([viewer_only])
            self.assertFalse(self.page.enter_button.isEnabled())
            self.assertFalse(self.page.watch_button.isEnabled())

    def test_detail_toolbar_keeps_only_file_and_watch_actions(self):
        buttons = self.page.findChildren(QPushButton, "deviceTool")
        self.assertEqual([button.text().strip() for button in buttons], ["文件传输", "观看模式"])

    def test_keyboard_focus_highlights_entire_row(self):
        self.page.show()
        row = self.page.rows[1]
        for button in (row.open_button, row.info_button, row.arrow_button):
            button.setFocus()
            APP.processEvents()
            self.assertTrue(row.property("focused"))
            self.assertEqual(button.palette().button().color().alpha(), 0)
        self.page.group_button.setFocus()
        APP.processEvents()
        self.assertFalse(row.property("focused"))

    def test_offline_device_cannot_connect_and_reappearance_recovers(self):
        self.page.open_peer(PEER["id"])
        self.page.set_peers([])
        self.assertFalse(self.page.enter_button.isEnabled())
        self.page._request_connection(True)
        self.assertFalse(self.requests)
        self.assertEqual(self.page.stack.currentIndex(), 1)
        self.page.set_peers([PEER])
        self.assertTrue(self.page.enter_button.isEnabled())

    def test_idle_peer_connects_without_preexisting_stream(self):
        self.page.set_peers([{**PEER, "hosting": False, "srt_port": 0}])
        self.page.rows[1].arrow_button.click()
        self.assertEqual(self.page.stack.currentIndex(), 1)
        self.assertTrue(self.page.enter_button.isEnabled())
        self.assertTrue(self.page.watch_button.isEnabled())

    def test_busy_or_unready_peer_has_no_connection_action(self):
        self.page.open_peer(PEER["id"])
        for update in ({"busy": True}, {"session_port": 0}):
            self.page.set_peers([{**PEER, **update}])
            self.assertFalse(self.page.enter_button.isEnabled())

    def test_connection_uses_latest_discovered_address_and_port(self):
        self.page.open_peer(PEER["id"])
        updated = {**PEER, "ip": "192.168.1.110", "srt_port": 9100}
        self.page.set_peers([updated])
        self.page.enter_button.click()
        self.assertEqual(self.requests[0][0], updated)

    def test_disabled_discovery_prevents_connections(self):
        self.page.open_peer(PEER["id"])
        self.page.set_discovery_state(False)
        self.assertFalse(self.page.enter_button.isEnabled())
        self.page._request_connection(True)
        self.assertFalse(self.requests)

    def test_remote_device_info_shows_secondary_network_address(self):
        self.page.set_peers(
            [
                {
                    **PEER,
                    "addresses": [
                        {"ip": PEER["ip"], "interface": "Ethernet"},
                        {"ip": "100.64.0.3", "interface": "Virtual adapter"},
                    ],
                }
            ]
        )
        self.page.open_peer(PEER["id"])
        with (
            patch("frontend.desktop.ui.devices_page.QMessageBox.exec", return_value=0),
            patch(
                "frontend.desktop.ui.devices_page.QMessageBox.setInformativeText"
            ) as informative_text,
        ):
            self.page.show_selected_info()
        self.assertIn("Virtual adapter：100.64.0.3", informative_text.call_args.args[0])

    def test_list_has_no_search_or_discovery_message_and_still_updates(self):
        self.assertIsNone(self.page.findChild(QLineEdit))
        self.assertFalse(hasattr(self.page, "discovery_hint"))
        self.assertFalse(self.page.rows[0].findChildren(QPushButton))
        self.assertEqual(len(self.page.rows), 2)
        self.page.group_button.click()
        self.assertTrue(self.page.scroll.isHidden())
        self.page.set_peers([])
        self.assertEqual(len(self.page.rows), 1)
        self.assertTrue(self.page.scroll.isHidden())
        self.assertFalse(self.requests)

    def test_detail_layout_and_resources_at_supported_window_sizes(self):
        self.page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.page.open_peer(PEER["id"])
        self.page.show()
        for width in (810, 860, 1260):
            self.page.resize(width, 610)
            APP.processEvents()
            back = self.page.back_button.mapTo(self.page, self.page.back_button.rect().center())
            name = self.page.detail_name.mapTo(self.page, self.page.detail_name.rect().center())
            menu = self.page.menu_button.mapTo(self.page, self.page.menu_button.rect().center())
            self.assertLess(back.x(), name.x())
            self.assertLess(name.x(), menu.x())
            self.assertLessEqual(menu.x(), width)
            self.assertGreater(self.page.enter_button.width(), 700)
            self.assertEqual(self.page.detail_name.text(), PEER["name"])
        self.assertFalse(self.page.enter_button._wallpaper.isNull())
        for name in (
            "log-out",
            "ellipsis-vertical",
            "info",
            "search",
            "arrow-right",
            "layout-grid",
        ):
            self.assertFalse(icons.icon(name).isNull(), name)

    def test_local_computer_name_has_visible_space(self):
        self.page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.page.resize(810, 610)
        self.page.show()
        APP.processEvents()
        name = self.page.rows[0].findChild(ComputerName)
        self.assertGreater(name.width(), 50)
        self.assertEqual(name.text(), name._full_text)

    def test_long_name_does_not_overlap_header_actions(self):
        self.page.set_peers([{**PEER, "name": "Long computer name " * 4}])
        self.page.open_peer(PEER["id"])
        self.page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.page.resize(810, 610)
        self.page.show()
        APP.processEvents()
        header = self.page.detail_name.parentWidget()
        name_right = self.page.detail_name.mapTo(header, self.page.detail_name.rect().topRight())
        menu_left = self.page.menu_button.mapTo(header, self.page.menu_button.rect().topLeft())
        self.assertLess(name_right.x(), menu_left.x())

    def test_offline_device_information_does_not_claim_connection_is_open(self):
        self.page.open_peer(PEER["id"])
        self.page.set_peers([])
        with (
            patch("frontend.desktop.ui.devices_page.QMessageBox.exec", return_value=0),
            patch(
                "frontend.desktop.ui.devices_page.QMessageBox.setInformativeText"
            ) as informative_text,
        ):
            self.page.show_selected_info()
        self.assertIn("设备状态：离线", informative_text.call_args.args[0])
        self.assertIn("桌面连接：设备离线", informative_text.call_args.args[0])

    def _record_request(self, peer: dict[str, object], control: bool) -> None:
        self.requests.append((peer, control))

    def _selected_info(self) -> str:
        with (
            patch.object(QMessageBox, "exec", return_value=0),
            patch.object(QMessageBox, "setInformativeText") as informative_text,
        ):
            self.page.show_selected_info()
        info: str = informative_text.call_args.args[0]
        return info


class WindowConnectionTests(unittest.TestCase):
    def test_no_access_prompts_or_codes_while_sharing(self):
        window = self.window
        conn = window.connection
        self.assertFalse(hasattr(conn, "approval_requested"))
        self.assertFalse(hasattr(window, "_share_request"))
        self.assertFalse(hasattr(window.settings_page, "clear_access"))
        self.assertFalse(hasattr(window.settings_page, "free_control_row"))
        self.assertNotIn("免确认", window.windowTitle())
        footer = window.control_label.parentWidget()
        self.assertFalse(hasattr(window, "stop_sharing"))
        self.assertFalse(footer.findChildren(QPushButton))
        with patch("frontend.desktop.ui.window.QMessageBox.question") as prompt:
            conn.role, conn._mobile = "host", True
            for phase in ("connecting", "negotiating", "preparing", "active"):
                conn.phase = phase
                conn.changed.emit()
                self.assertNotIn("核对码", window.notice_bar._message)
            for conn._control, label in ((True, "允许控制"), (False, "仅观看")):
                conn.changed.emit()
                self.assertIn("正在共享桌面", window.notice_bar._message)
                self.assertIn(label, window.notice_bar._message)
                self.assertFalse(footer.findChildren(QPushButton))
            with patch.object(window.service, "stop", wraps=window.service.stop) as stop:
                window.request_exit()
                stop.assert_called_once()
            self.assertEqual(conn.phase, "idle")
            prompt.assert_not_called()

    def test_settings_omit_discovery_and_trust_but_device_status_still_updates(self):
        page = self.window.settings_page
        labels = [label.text() for label in page.findChildren(QLabel)]
        self.assertIn("常规", labels)
        self.assertIn("数据与诊断", labels)
        self.assertIn("版本", labels)
        self.assertTrue(page.version_value.text())
        self.assertFalse({"运行环境", "构建方式", "打包版", "源码运行"} & set(labels))
        self.assertFalse(any(text.startswith("Python ") for text in labels))
        self.assertNotIn("桌面访问", labels)
        self.assertFalse(any("Tailscale" in text or "并记住" in text for text in labels))
        self.assertFalse({"可信设备", "设备发现"} & set(labels))
        self.assertNotIn("管理可信设备", [b.text() for b in page.findChildren(QPushButton)])
        with patch.object(self.window.devices_page, "set_discovery_state") as update:
            self.window._on_discovery_status("发现服务已开启。")
            update.assert_called_once_with(self.window.discovery.running)

    def test_disable_host_input_releases_and_cannot_auto_upgrade(self):
        window = self.window
        conn = window.connection
        conn.phase, conn.role = "active", "host"
        conn._control = conn._control_granted = True
        with (
            patch.object(window.service, "set_host_control") as release,
            patch.object(conn, "_send") as send,
        ):
            window.host_page.allow_inject.setChecked(False)
            self.assertFalse(conn._control or conn._control_granted or conn.host.allow_inject)
            release.assert_called_once_with(False)
            send.assert_called_once_with("mode", control=False)
            window.host_page.allow_inject.setChecked(True)
            self.assertFalse(conn._control)
        conn.phase, conn.role = "idle", ""

    def test_capture_menu_uses_host_choices_and_confirms_only_after_frame(self):
        self.assertFalse(hasattr(self.window.settings_page, "capture_backend"))
        self.window._session_connected(ViewerSettings())
        stream, connection = self.window._stream_window, self.window.connection
        connection.role, connection.phase = "viewer", "active"
        self.window._connection_changed()
        self.window._edit_stream_picture()
        self.assertFalse(stream.capture_menu.menuAction().isEnabled())
        self.assertEqual(
            [a.text() for a in stream.picture_menu.actions()][-3:],
            ["视频编解码", "桌面采集方式", "显示方式"],
        )
        connection.capture_choices = ("auto", "wgc", "dxgi")
        connection.capture_actual = "gdi"
        connection.capture_changed.emit()
        actions = {a.data(): a for a in stream.capture_choices.actions()}
        self.assertEqual(set(actions), {"auto", "d3d11", "dxcam", "dxgi", "wgc"})
        self.assertEqual(actions["wgc"].text(), "WGC")
        self.assertFalse(actions["dxcam"].isEnabled())
        self.assertEqual(stream.capture_status.text(), "当前使用：GDI")
        with patch.object(connection, "configure") as submit:
            actions["auto"].trigger()
            actions["wgc"].trigger()
            self.assertTrue(actions["auto"].isChecked())
            connection._desired_capture = "wgc"
            connection.capture_changed.emit()
            self.assertIn("切换中", stream.capture_status.text())
            actions["wgc"].trigger()
            connection._desired_capture = "auto"
            connection.changed.emit()
            self.assertNotIn("切换中", stream.capture_status.text())
            submit.assert_called_once_with({"capture_backend": "wgc"})

    def setUp(self):
        self.mocks = ExitStack()
        self.addCleanup(self.mocks.close)
        if sys.platform != "win32":
            for module in ("window", "devices_page", "stream_window"):
                self.enterContext(
                    patch(
                        f"frontend.desktop.ui.{module}.detect",
                        return_value=PlatformInfo(Platform.WINDOWS, "x86_64"),
                    )
                )
        self.mocks.enter_context(
            patch(
                "frontend.desktop.ui.window.user_settings.load",
                return_value=(HostSettings(), ViewerSettings()),
            )
        )
        self.mocks.enter_context(
            patch("frontend.desktop.ui.window.user_settings.load_ui", return_value=UiSettings())
        )
        self.save_settings = self.mocks.enter_context(
            patch("frontend.desktop.ui.window.user_settings.save", return_value=True)
        )
        self.mocks.enter_context(patch.object(MainWindow, "_apply_ui_settings"))
        self.mocks.enter_context(patch.object(SessionService, "displays", return_value=[]))
        self.peers = self.mocks.enter_context(
            patch.object(DiscoveryService, "peers", return_value=[PEER])
        )
        self.start_viewer = self.mocks.enter_context(patch.object(SessionService, "start_viewer"))
        self.request = self.mocks.enter_context(patch.object(DesktopConnection, "connect_peer"))
        self.window = MainWindow(auto_refresh=False)
        self.window.devices_page.set_peers([PEER])
        self.window.devices_page.open_peer(PEER["id"])

    def tearDown(self):
        self.window._exit_requested = True
        self.window.close()
        self.window.deleteLater()
        APP.processEvents()

    def test_sidebar_opens_local_info_and_persists_rename(self):
        local = self.window.findChild(ClickableCard, "deviceCard")
        initial_name = self.window.discovery.name
        initial_id = self.window.discovery.identity
        observed = []

        def edit_dialog():
            dialog = APP.activeModalWidget()
            edit = dialog.findChild(QLineEdit)
            save = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save)
            observed.extend((dialog.windowTitle(), edit.text()))
            edit.setText("   ")
            observed.append(save.isEnabled())
            edit.setText("x" * 81)
            observed.append(save.isEnabled())
            edit.setText("  工作电脑  ")
            save.click()

        QTimer.singleShot(0, edit_dialog)
        QTest.mouseClick(local, Qt.MouseButton.LeftButton)
        self.assertEqual(observed, ["设备信息", initial_name, False, False])
        self.assertEqual(self.window.discovery.identity, initial_id)
        self.assertEqual(self.window.discovery.name, "工作电脑")
        self.assertEqual(self.window.devices_page.rows[0].peer["name"], "工作电脑")
        self.assertEqual(self.save_settings.call_args.args[2].device_name, "工作电脑")
        self.assertEqual(self.window.devices_page.stack.currentIndex(), 1)

    def test_device_is_home_and_both_connection_modes_reach_service(self):
        self.assertEqual(self.window.stack.currentIndex(), PAGE_INDEX["devices"])
        self.assertEqual(set(self.window._nav_buttons), {"devices", "settings"})
        self.window.devices_page.enter_button.click()
        self.assertTrue(self.request.call_args.args[2])
        self.start_viewer.assert_not_called()
        self.window.devices_page.watch_button.click()
        self.assertFalse(self.request.call_args.args[2])
        self.window._session_connected(ViewerSettings(control_enabled=False))
        self.assertEqual(self.window.stack.currentIndex(), PAGE_INDEX["devices"])
        self.assertFalse(hasattr(self.window._stream_window, "watch_button"))
        self.assertFalse(self.window._stream_window._control_enabled)
        self.assertTrue(self.window._stream_window.isWindow())
        self.assertFalse(self.window._stream_window.isFullScreen())
        self.assertFalse(hasattr(self.window, "viewer_page"))
        self.window._show_device_list()
        self.assertEqual(self.window.devices_page.stack.currentIndex(), 0)

    def test_control_connection_preserves_disabled_optional_input_preferences(self):
        self.window._viewer_settings.clipboard_enabled = False
        self.window._viewer_settings.gamepad_enabled = False
        self.window.devices_page.watch_button.click()
        self.window.devices_page.enter_button.click()
        settings = self.request.call_args.args[1]
        self.assertFalse(settings.clipboard_enabled)
        self.assertFalse(settings.gamepad_enabled)

    def test_connect_opens_one_window_before_media_is_ready_and_close_disconnects(self):
        def connect(*_):
            self.window.connection.role = "viewer"
            self.window.connection.phase = "connecting"

        self.request.side_effect = connect
        self.window.devices_page.enter_button.click()
        stream = self.window._stream_window
        self.assertIsNotNone(stream)
        self.assertTrue(stream.isVisible())
        self.assertEqual(self.window.stack.currentIndex(), PAGE_INDEX["devices"])
        self.window._open_stream_window()
        self.assertIs(stream, self.window._stream_window)
        with patch.object(self.window.connection, "disconnect") as disconnect:
            stream.close()
            disconnect.assert_called_once()
        self.assertIsNone(self.window._stream_window)

    def test_picture_restart_preserves_window_and_last_frame(self):
        from frontend.desktop.diagnostics import _synthetic_frame

        self.window._session_connected(ViewerSettings(control_enabled=True))
        stream = self.window._stream_window
        stream.set_frame(_synthetic_frame(0))
        self.window.connection.phase = "updating"
        self.window._connection_changed()
        self.assertTrue(stream.preview.has_frame)
        self.window._on_state("idle", "")
        self.assertIs(stream, self.window._stream_window)
        self.window._session_connected(ViewerSettings(control_enabled=True))
        self.assertIs(stream, self.window._stream_window)
        self.window.connection.phase = "active"
        self.window._connection_changed()
        self.assertTrue(stream.picture_button.isEnabled())

    def test_watch_ack_and_preferences_update_window_service_and_saved_settings(self):
        self.window._session_connected(ViewerSettings(control_enabled=True))
        stream = self.window._stream_window
        with (
            patch.object(self.window.service, "set_control_enabled") as control,
            patch.object(self.window.service, "set_clipboard_enabled"),
            patch.object(self.window.service, "set_gamepad_enabled"),
        ):
            self.window._mode_applied(False)
            control.assert_called_once()
        self.assertFalse(hasattr(stream, "watch_toggled"))
        self.assertFalse(stream._control_enabled)
        self.assertFalse(stream.preview.control_enabled)
        stream.mouse_mode.setCurrentIndex(1)
        self.assertEqual(self.window._viewer_settings.mouse_mode, "remote")
        self.assertEqual(self.window.connection._viewer.mouse_mode, "remote")
        self.assertEqual(stream.preview.mouse_mode, "remote")

    def test_busy_session_is_not_replaced(self):
        with patch.object(SessionService, "running", new_callable=lambda: property(lambda _: True)):
            self.window.devices_page.enter_button.click()
        self.start_viewer.assert_not_called()
        self.request.assert_not_called()

    def test_connection_rereads_current_address(self):
        self.peers.return_value = [{**PEER, "ip": "100.100.100.100", "srt_port": 9100}]
        self.window.devices_page.enter_button.click()
        peer = self.request.call_args.args[0]
        self.assertEqual(peer["ip"], "100.100.100.100")

    def test_expired_peer_is_not_connected(self):
        self.peers.return_value = []
        self.window.devices_page.enter_button.click()
        self.start_viewer.assert_not_called()
        self.request.assert_not_called()

    def test_session_state_preserves_offline_and_busy_device_buttons(self):
        self.peers.return_value = []
        self.window._connection_changed()
        self.assertFalse(self.window.devices_page.enter_button.isEnabled())
        self.assertFalse(self.window.devices_page.watch_button.isEnabled())
        self.window.connection.phase = "connecting"
        self.window._on_peers([PEER])
        self.assertFalse(self.window.devices_page.enter_button.isEnabled())
        self.window.connection.phase = "idle"
        self.peers.return_value = [PEER]
        self.window._connection_changed()
        self.assertTrue(self.window.devices_page.enter_button.isEnabled())

    def test_device_session_cannot_replace_global_picture_or_other_peer(self):
        from frontend.desktop import settings

        window = self.window
        defaults = window._viewer_settings
        original = settings.saved_picture(defaults)
        defaults.picture_preferences["b"] = {**original, "fps": 60}
        live = settings.for_device(defaults, "a")
        live.stream_fps, live.session_token, live.decoder = 90, "transient", "hevc"
        live.control_enabled = False
        window.connection._peer = {"id": "a"}
        window.connection._viewer = live
        window._session_connected(live)
        window._picture_applied(settings.saved_picture(live))
        saved = self.save_settings.call_args.args[1]
        self.assertEqual(settings.saved_picture(saved), original)
        self.assertEqual(saved.session_token, "")
        self.assertEqual(saved.decoder, defaults.decoder)
        self.assertFalse(window._stream_window._control_enabled)
        self.assertEqual(settings.for_device(saved, "a").stream_fps, 90)
        self.assertEqual(settings.for_device(saved, "b").stream_fps, 60)
        self.assertEqual(settings.saved_picture(settings.for_device(saved, "c")), original)
        live.stream_fps = 30
        window._picture_applied(settings.saved_picture(live))
        self.assertEqual(settings.for_device(window._viewer_settings, "a").stream_fps, 90)
        window.connection._peer = {}
        self.assertFalse(window.connection.remember_initial_picture(saved))
        self.assertIs(window.connection.merge_device_preferences(saved), saved)

    def test_picture_is_saved_after_applied_signal(self):
        self.window._picture_applied(
            {
                "width": 1280,
                "height": 720,
                "fps": 60,
                "bitrate_kbps": 6500,
            }
        )
        from frontend.desktop import settings

        saved = settings.save.call_args.args[1]
        self.assertEqual(saved.stream_width, 1280)
        self.assertEqual(saved.stream_bitrate_kbps, 6500)

    def test_picture_controls_stage_values_until_apply(self):
        dialog = PictureDialog({"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 4000})
        self.assertEqual(
            [dialog.fps.itemData(i) for i in range(dialog.fps.count())], [30, 60, 90, 120]
        )
        self.assertEqual(dialog.fps.currentData(), 30)
        self.assertEqual(
            (dialog.bitrate.minimum(), dialog.bitrate.maximum(), dialog.bitrate.singleStep()),
            (1, 50, 1),
        )
        dialog.fps.setCurrentIndex(dialog.fps.findData(120))
        dialog.bitrate.setValue(50)
        self.assertEqual(dialog.picture()["fps"], 120)
        self.assertEqual(dialog.picture()["bitrate_kbps"], 50000)
        self.assertEqual(dialog.bitrate_value.text(), "50")
        self.assertEqual(self.window._viewer_settings.stream_fps, 30)
        self.assertEqual(self.window._viewer_settings.stream_bitrate_kbps, 4000)
        self.assertEqual(dialog.result(), 0)
        dialog.apply_button.click()
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
        dialog.close()

    def test_picture_dialog_is_async_unique_and_closes_before_remote_window(self):
        self.window._session_connected(ViewerSettings())
        self.window.connection.role, self.window.connection.phase = "viewer", "selection"
        with patch.object(PictureDialog, "exec", side_effect=AssertionError("nested event loop")):
            self.window._edit_picture()
            dialog = self.window._picture_dialog
            self.assertTrue(dialog.isVisible())
            self.assertTrue(dialog.isWindow())
            self.window._edit_picture()
            self.assertIs(self.window._picture_dialog, dialog)
            with patch.object(self.window.connection, "disconnect") as disconnect:
                self.window._stream_window.close()
                disconnect.assert_called_once()
        self.assertIsNone(self.window._picture_dialog)
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_stream_controls_release_before_popup_and_ignore_stale_shortcuts(self):
        from frontend.desktop.diagnostics import _synthetic_frame

        # The offscreen runner may have no display server. Exercise Qt's normal controller path.
        self.enterContext(patch.dict(os.environ, {"DISPLAY": ":0"}))
        self.window._session_connected(ViewerSettings(control_enabled=True))
        stream = self.window._stream_window
        self.assertTrue(all(not shortcut.autoRepeat() for shortcut in stream._shortcuts))
        stream.set_session_active(True)
        stream.set_input_available(True)
        stream.set_frame(_synthetic_frame(0))
        stream.preview.set_cursor_state({"mode": stream.preview.mouse_mode, "visible": True})
        stream.preview.bind_input(lambda event: True, lambda enabled: True)
        stream.activateWindow()
        APP.processEvents()
        self.assertTrue(stream.preview.capture_input())
        QTest.keyClick(stream.preview, Qt.Key.Key_F8)
        self.assertTrue(stream.panel.isVisible())
        self.assertFalse(stream.preview.captured)
        self.assertFalse(stream.preview._hover_resume)
        with patch.object(stream, "close") as close:
            stream.preview.local_shortcut.emit("disconnect")
            close.assert_not_called()
        stream.panel.close()

    def test_hover_submenus_switch_keep_slider_input_local_and_fit_screen(self):
        self.window._session_connected(ViewerSettings())
        stream = self.window._stream_window
        stream.set_session_active(True)
        stream.resize(640, 400)
        stream.toggle_controls()
        hover_action(stream.panel, stream.mouse_menu.menuAction())
        self.assertTrue(stream.mouse_menu.isVisible())
        QTest.mouseMove(stream.sensitivity, stream.sensitivity.rect().center())
        QTest.qWait(50)
        self.assertTrue(stream.mouse_menu.isVisible())
        self.assertFalse(stream.preview.captured)
        available = stream.screen().availableGeometry()
        for menu in (stream.panel, stream.mouse_menu):
            self.assertTrue(available.contains(menu.frameGeometry()), menu.frameGeometry())
        save_menu_view(stream, "mouse")
        QTest.keyClick(stream.sensitivity, Qt.Key.Key_Escape)
        APP.processEvents()
        self.assertFalse(stream.panel.isVisible())
        self.assertFalse(stream.mouse_menu.isVisible())

    def test_cascading_picture_applies_on_click_and_slider_release(self):
        self.window._session_connected(ViewerSettings())
        self.window.connection.role, self.window.connection.phase = "viewer", "active"
        stream = self.window._stream_window
        stream.set_session_active(True)
        stream.resize(640, 400)
        available = stream.screen().availableGeometry()
        stream.move(available.right() - stream.width(), available.top() + 30)
        with patch.object(self.window.connection, "configure") as configure:
            stream.toggle_controls()
            hover_action(stream.panel, stream.picture_button)
            self.assertIsNone(self.window._picture_dialog)
            self.assertTrue(stream.picture_menu.isVisible())
            self.assertNotIn("应用", [action.text() for action in stream.picture_menu.actions()])
            self.assertNotIn("取消", [action.text() for action in stream.picture_menu.actions()])
            hover_action(stream.picture_menu, stream.resolution_menu.menuAction())
            self.assertTrue(stream.resolution_menu.isVisible())
            for menu in (stream.panel, stream.picture_menu, stream.resolution_menu):
                self.assertTrue(available.contains(menu.frameGeometry()), menu.frameGeometry())
            self.assertFalse(
                stream.panel.frameGeometry().intersects(stream.resolution_menu.frameGeometry())
            )
            choice = next(
                action
                for action in stream.resolution_choices.actions()
                if action.data() == (2560, 1440)
            )
            save_menu_view(stream, "picture")
            QTest.mouseClick(
                stream.resolution_menu,
                Qt.MouseButton.LeftButton,
                pos=stream.resolution_menu.actionGeometry(choice).center(),
            )
            configure.assert_called_once_with(
                {"width": 2560, "height": 1440, "fps": 30, "bitrate_kbps": 4000}
            )
            self.assertTrue(stream.panel.isVisible())
            self.assertTrue(stream.resolution_menu.isVisible())
            configure.reset_mock()
            hover_action(stream.picture_menu, stream.bitrate_menu.menuAction())
            self.assertTrue(stream.bitrate_menu.isVisible())
            self.assertEqual(stream.bitrate.value(), 4)
            option = QStyleOptionSlider()
            stream.bitrate.initStyleOption(option)
            handle = (
                stream.bitrate.style()
                .subControlRect(
                    QStyle.ComplexControl.CC_Slider,
                    option,
                    QStyle.SubControl.SC_SliderHandle,
                    stream.bitrate,
                )
                .center()
            )
            end = stream.bitrate.rect().center()
            QTest.mousePress(stream.bitrate, Qt.MouseButton.LeftButton, pos=handle)
            QTest.mouseMove(stream.bitrate, end)
            configure.assert_not_called()
            QTest.mouseRelease(stream.bitrate, Qt.MouseButton.LeftButton, pos=end)
            self.assertGreater(stream.bitrate.value(), 4)
            configure.assert_called_once()
            self.assertEqual(
                configure.call_args.args[0]["bitrate_kbps"], stream.bitrate.value() * 1000
            )
            self.assertTrue(stream.bitrate_menu.isVisible())
            outside = stream.bitrate_menu.mapFromGlobal(
                stream.mapToGlobal(QPoint(5, stream.height() - 5))
            )
            QTest.mouseClick(stream.bitrate_menu, Qt.MouseButton.LeftButton, pos=outside)
            self.assertFalse(stream.panel.isVisible())

    def test_volume_submenu_and_resolution_status(self):
        import numpy as np

        from backend.media.audio.playback.windows.wasapi_playback import WasapiPlayback
        from backend.media.frame import Frame

        self.window._session_connected(ViewerSettings())
        self.window.connection.role, self.window.connection.phase = "viewer", "active"
        stream = self.window._stream_window
        stream.set_session_active(True)
        stream.toggle_controls()
        hover_action(stream.panel, stream.volume_menu.menuAction())
        self.assertTrue(stream.volume_menu.isVisible())
        slider = stream.volume
        self.assertEqual(slider.layoutDirection(), Qt.LayoutDirection.LeftToRight)
        self.assertTrue(
            stream.volume_menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        )
        option = QStyleOptionSlider()
        slider.initStyleOption(option)
        handle = (
            slider.style()
            .subControlRect(
                QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle, slider
            )
            .center()
        )
        self.assertGreater(handle.x(), slider.width() // 2)
        playback = WasapiPlayback()
        with patch.object(self.window.service, "_audio_output", playback):
            QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=handle)
            target = handle
            target.setX(0)
            QTest.mouseMove(slider, target)
            QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, pos=target)
            self.assertEqual(slider.value(), 0)
            self.assertEqual(stream.volume_value.text(), "0%")
            self.assertEqual(self.window._viewer_settings.volume, 0)
            output = np.empty((4, 2), dtype=np.float32)
            playback.write_samples(np.ones_like(output))
            playback._callback(output, len(output), None, None)
            self.assertTrue(np.all(output == 0))
            QTest.keyClick(slider, Qt.Key.Key_End)
            self.assertEqual(playback.volume, 1)
        stream.set_frame(Frame(data=bytes(1280 * 720 * 4), width=1280, height=720))
        stream.set_stats_lines(["60 FPS"])
        self.assertEqual(stream.preview._stats_parts(), ["720p", "60 FPS"])
        self.assertEqual(stream.preview._info, "")

    def test_picture_accept_clears_owner_before_reentrant_disconnect(self):
        self.window._session_connected(ViewerSettings())
        self.window.connection.role, self.window.connection.phase = "viewer", "selection"
        self.window._edit_picture()
        dialog = self.window._picture_dialog
        with patch.object(
            self.window.connection,
            "configure",
            side_effect=lambda _: self.window._close_stream_window(),
        ) as configure:
            dialog.accept()
            configure.assert_called_once()
        self.assertIsNone(self.window._picture_dialog)
        self.assertIsNone(self.window._stream_window)
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_connection_loss_with_picture_dialog_never_applies_settings(self):
        self.window._session_connected(ViewerSettings())
        self.window.connection.role, self.window.connection.phase = "viewer", "selection"
        self.window._edit_picture()
        with patch.object(self.window.connection, "configure") as configure:
            self.window.connection.phase = "stopping"
            self.window._connection_changed()
            self.assertIsNone(self.window._picture_dialog)
            self.assertIsNone(self.window._stream_window)
            configure.assert_not_called()
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_picture_controls_map_legacy_values(self):
        for fps, bitrate, expected_fps, expected_bitrate in (
            (5, 300, 30, 1000),
            (45, 6500, 30, 6000),
            (80, 20000, 90, 20000),
            (120, 51000, 120, 50000),
        ):
            with self.subTest(fps=fps, bitrate=bitrate):
                dialog = PictureDialog(
                    {"width": 1920, "height": 1080, "fps": fps, "bitrate_kbps": bitrate}
                )
                self.assertEqual(dialog.picture()["fps"], expected_fps)
                self.assertEqual(dialog.picture()["bitrate_kbps"], expected_bitrate)
                dialog.close()

    def test_codec_choices_follow_format_and_apply_state(self):
        connection = self.window.connection
        connection._codec_enabled = True
        connection.phase = "active"
        connection._peer_caps = {
            "encoders": {
                "h264_nvenc": {"codec": "h264", "state": "available"},
                "libx265": {"codec": "hevc", "state": "available"},
            },
            "decoders": {},
        }
        self.window.service.codec_capabilities = {
            "encoders": {},
            "decoders": {
                "h264": {"codec": "h264", "state": "available"},
                "hevc": {"codec": "hevc", "state": "available"},
                "hevc_pyav": {"codec": "hevc", "state": "available"},
            },
        }
        dialog = PictureDialog(
            {"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 4000}, connection=connection
        )
        dialog.codec.setCurrentIndex(dialog.codec.findData("hevc"))
        self.assertEqual(dialog.picture()["codec"], "hevc")
        decoder = dialog.codec_implementations["decoder"]
        self.assertEqual(
            [decoder.itemText(i) for i in range(decoder.count())], ["自动", "软件 · hevc"]
        )
        encoder = dialog.codec_implementations["encoder"]
        self.assertEqual([encoder.itemData(i) for i in range(encoder.count())], ["auto", "libx265"])
        self.assertEqual(dialog.picture()["encoder"], "auto")
        self.assertNotIn("transport", dialog.picture())
        self.assertEqual(
            [dialog.codec.itemData(i) for i in range(dialog.codec.count())], ["av1", "h264", "hevc"]
        )
        self.assertFalse(dialog.codec.model().item(0).isEnabled())
        self.assertTrue(dialog.codec.model().item(2).isEnabled())
        self.assertFalse(hasattr(dialog, "refresh_button"))
        connection.phase = "validating"
        connection.changed.emit()
        self.assertFalse(dialog.apply_button.isEnabled())
        dialog.close()
        dialog.deleteLater()

    def test_cascading_codec_implementations_filter_by_format_and_endpoint(self):
        self.window._session_connected(ViewerSettings())
        connection = self.window.connection
        connection.role, connection.phase, connection._codec_enabled = "viewer", "active", True
        connection._applied_options = {"codec": "h264", "decoder": "h264"}
        connection._peer_caps = {
            "encoders": {
                "h264_nvenc": {"codec": "h264", "state": "available"},
                "libx265": {"codec": "hevc", "state": "available"},
                "libsvtav1": {"codec": "av1", "state": "available"},
            },
            "decoders": {"h264_cuvid": {"codec": "h264", "state": "available"}},
        }
        self.window.service.codec_capabilities = {
            "encoders": {"libx264": {"codec": "h264", "state": "available"}},
            "decoders": {
                codec: {"codec": codec, "state": "available"} for codec in ("h264", "hevc", "av1")
            },
        }
        picture = {"width": 1920, "height": 1080, "fps": 60, "bitrate_kbps": 4000}
        stream = self.window._stream_window
        stream.set_session_active(True)
        self.window.service.codec_capabilities["decoders"]["hevc_pyav"] = {
            "codec": "hevc",
            "state": "available",
        }
        stream.load_picture(picture, connection)
        self.assertEqual(
            [action.text() for action in stream.codec_impl_menu.actions()], ["编码器", "解码器"]
        )
        for codec, encoder in (("h264", "h264_nvenc"), ("hevc", "libx265"), ("av1", "libsvtav1")):
            connection._applied_options = {"codec": codec}
            stream.load_picture(picture, connection)
            actions = {
                role: {action.data(): action for action in group.actions()}
                for role, group in stream.codec_impl_groups.items()
            }
            self.assertEqual(set(actions["encoder"]), {"auto", encoder})
            self.assertEqual(set(actions["decoder"]), {"auto", codec})
            with patch.object(connection, "configure") as configure:
                actions["encoder"][encoder].trigger()
                configure.assert_called_once_with(
                    {
                        **picture,
                        "codec": codec,
                        "encoder": encoder,
                        "decoder": "auto",
                    }
                )
        self.window._refresh_host_encoders()
        local = self.window.host_page.encoder
        self.assertEqual([local.itemData(i) for i in range(local.count())], ["auto", "libx264"])

    def test_connecting_picture_menu_applies_and_waits_for_codec_capabilities(self):
        self.window._session_connected(ViewerSettings())
        connection = self.window.connection
        connection.role, connection.phase = "viewer", "connecting"
        connection._peer = PEER
        connection._picture = connection._desired_picture = {
            "width": 1920,
            "height": 1080,
            "fps": 60,
            "bitrate_kbps": 4000,
        }
        self.window._connection_changed()
        self.window._edit_stream_picture()
        stream = self.window._stream_window
        self.assertTrue(stream.picture_button.isEnabled())
        self.assertIn("正在检测", stream.codec_status.text())
        self.assertFalse(stream.codec_impl_menus["encoder"].menuAction().isEnabled())
        next(action for action in stream.fps_choices.actions() if action.data() == 120).trigger()
        self.assertEqual(connection._picture["fps"], 120)
        self.assertEqual(self.window._viewer_settings.picture_preferences[PEER["id"]]["fps"], 120)
        next(
            action for action in stream.codec_choices.actions() if action.data() == "hevc"
        ).trigger()
        self.assertEqual(
            self.window._viewer_settings.codec_preferences[PEER["id"]]["codec"], "hevc"
        )

    def test_overlay_uses_measured_units_expiry_and_shared_persisted_toggle(self):
        from frontend.desktop.service import SessionStats

        self.window._session_connected(ViewerSettings(control_enabled=True))
        stream = self.window._stream_window
        stream.stats_button.setChecked(True)
        self.assertTrue(stream.preview.stats_visible)
        self.assertTrue(self.window._viewer_settings.stats_visible)
        stats = SessionStats(
            fps=119.5,
            bitrate_kbps=8000,
            extra={
                "sampled_at": time.monotonic(),
                "rtt_sampled_at": time.monotonic(),
                "host_sampled_at": time.monotonic(),
                "rtt_ms": 12,
                "decode_ms": 3,
                "encoder": "libx264",
                "decoder": "h264",
            },
        )
        text = "\n".join(self.window._stats_lines(stats))
        for value in ("119.5", "8.00 Mbps", "12.0 ms", "3.0 ms", "libx264"):
            self.assertIn(value, text)
        self.assertNotIn("丢包", text)
        stats.extra["packet_loss_percent"] = 1.25
        self.assertIn("丢包 1.25%", "\n".join(self.window._stats_lines(stats)))
        stats.extra["decode_label"] = "输出等待"
        self.assertIn("输出等待 3.0 ms", "\n".join(self.window._stats_lines(stats)))
        stats.extra = {}
        self.assertNotIn("119.5", "\n".join(self.window._stats_lines(stats)))
        self.window._toggle_stats_overlay(False)
        self.assertFalse(stream.stats_button.isChecked())
        self.assertFalse(stream.preview.stats_visible)

    def test_disconnect_replaces_connected_notice(self):
        self.window.notice_bar.show_message("桌面已连接", "info")
        self.window.connection.phase = "stopping"
        self.window._connection_changed()
        self.assertEqual(self.window.notice_bar._message, "正在断开连接…")
        self.window.connection.phase = "idle"
        self.window._connection_changed()
        self.assertEqual(self.window.notice_bar._message, "桌面已断开")

    def test_live_update_serializes_settings_without_disabling_session(self):
        self.window._session_connected(ViewerSettings())
        stream = self.window._stream_window
        stream.set_session_active(True, settings_ready=False)
        self.assertTrue(stream._active)
        self.assertFalse(stream.picture_button.isEnabled())
        stream.set_session_active(True)
        self.assertTrue(stream.picture_button.isEnabled())

    def test_removed_switches_and_manual_host_entry_are_absent(self):
        self.assertFalse(hasattr(self.window.settings_page, "discovery_row"))
        self.assertFalse(hasattr(self.window.settings_page, "auto_host_row"))
        self.assertNotIn("allow_discovery", UiSettings.__dataclass_fields__)
        self.assertNotIn("auto_host", UiSettings.__dataclass_fields__)
        self.window._session_connected(ViewerSettings())
        stream = self.window._stream_window
        menu_items = [action.text() for action in stream.panel.actions()]
        for text in ("同步剪贴板", "转发手柄", "超分", "静音"):
            self.assertNotIn(text, menu_items)
        from PySide6.QtWidgets import QPushButton

        texts = [button.text() for button in stream.findChildren(QPushButton)]
        for text in ("截图", "导出性能报告", "释放键鼠输入"):
            self.assertNotIn(text, texts)

    def test_remember_is_explicit_and_not_available_in_plain_sessions(self) -> None:
        conn = self.window.connection
        with (
            patch.object(conn, "socket", MagicMock(spec=QTcpSocket)),
            patch.object(conn, "answer_share") as answer,
        ):
            prompt = self.window.request_share("single", control=False)
            self.assertIsNone(prompt.checkBox())
            prompt.reject()
            answer.assert_called_once_with("single", "deny")
            with patch.object(conn, "_tls", MagicMock(spec_set=["code"], code="1234 ABCD")):
                prompt = self.window.request_share("next", control=True)
                self.assertIn("1234 ABCD", prompt.informativeText())
                remember = prompt.checkBox()
                assert remember is not None
                self.assertFalse(remember.isChecked())
                remember.setChecked(True)
                next(b for b in prompt.buttons() if b.text() == "仅观看").click()
                answer.assert_called_with("next", "view", remember=True)

    def test_clear_access_requires_confirmation(self) -> None:
        with (
            patch.object(self.window.connection, "forget_access") as clear,
            patch.object(
                QMessageBox,
                "question",
                side_effect=[QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes],
            ),
        ):
            self.window.settings_page.clear_access.click()
            clear.assert_not_called()
            self.window.settings_page.clear_access.click()
            clear.assert_called_once_with()

    def test_queued_connection_rechecks_latest_peer_before_changing_mode(self) -> None:
        self.window.viewer.control_enabled = True
        for port in (True, 0, 2.5, 65536, "invalid"):
            with self.subTest(port=port):
                self.peers.return_value = [{**PEER, "session_port": port}]
                self.window.devices_page.watch_button.click()
                self.request.assert_not_called()
                self.assertTrue(self.window.viewer.control_enabled)


class DiscoveryUpdateTests(unittest.TestCase):
    def test_metadata_and_port_changes_are_published_without_manual_refresh(self):
        service = DiscoveryService(instance_id="b" * 16)
        events = []
        service.peers_changed.connect(events.append)
        service._remember(PEER, PEER["ip"])
        service._publish()
        service._publish()
        self.assertEqual(len(events), 1)
        service._remember({**PEER, "srt_port": 9100, "name": "Renamed computer"}, PEER["ip"])
        service._publish()
        self.assertEqual(len(events), 2)
        self.assertNotIn("srt_port", events[-1][0])
        self.assertEqual(events[-1][0]["name"], "Renamed computer")
        service.deleteLater()


def _slider_handle(slider: QSlider) -> QPoint:
    option = QStyleOptionSlider()
    slider.initStyleOption(option)
    handle = slider.style().subControlRect(
        QStyle.ComplexControl.CC_Slider,
        option,
        QStyle.SubControl.SC_SliderHandle,
        slider,
    )
    return handle.center()

def _available(codec: str) -> CodecCapability:
    return {"codec": codec, "state": "available"}

def _mock_windows(test: unittest.TestCase, *modules: str) -> None:
    if sys.platform != "win32":
        for module in modules:
            test.enterContext(
                patch(
                    f"frontend.desktop.ui.{module}.detect",
                    return_value=PlatformInfo(Platform.WINDOWS, "x86_64"),
                ),
            )

class _Preview(PreviewWidget):
    def simulate_gpu_failure(self) -> None:
        self.set_display_mode("gpu")
        self._gpu_fallback("test")
        self.repaint()

    @property
    def overlay(self) -> tuple[list[str], str]:
        return self._stats_parts(), self._info

class _Playback(WasapiPlayback):
    def render_samples(self, samples: NDArray[np.float32]) -> NDArray[np.float32]:
        self.write_samples(samples)
        output = np.empty_like(samples)
        self._callback(output, len(output), None, None)
        return output

class _Connection(DesktopConnection):
    """Drive negotiation state without opening a socket or starting a codec probe."""

    def grant_control(self) -> None:
        self.phase, self.role = "active", "host"
        self._control = self._control_granted = True

    @property
    def control_granted(self) -> bool:
        return self._control_granted

    def update_capture(self, backend: str) -> None:
        self._desired_capture = backend
        if self.capture_pending:
            self.capture_changed.emit()
        else:
            self.changed.emit()

    def offer_codecs(self, capabilities: CodecCapabilities) -> None:
        self.phase = "active"
        self._codec_enabled = True
        self._peer_caps = capabilities

    def apply_codec(self, codec: str, **options: str) -> None:
        self._applied_options = {"codec": codec, **options}

    def begin_viewing(self, peer: dict[str, object], picture: dict[str, int | float]) -> None:
        self.role, self.phase = "viewer", "connecting"
        self._peer = peer
        self._picture = self._desired_picture = picture
        self.changed.emit()

    @property
    def requested_fps(self) -> int | float:
        return self._picture["fps"]

class _Stream(StreamWindow):
    @property
    def control_enabled(self) -> bool:
        return self._control_enabled

    @property
    def active(self) -> bool:
        return self._active

class _Window(MainWindow):
    @property
    def viewer(self) -> ViewerSettings:
        return self._viewer_settings

    @property
    def stream(self) -> StreamWindow | None:
        return self._stream_window

    @property
    def picture_dialog(self) -> PictureDialog | None:
        return self._picture_dialog

    @property
    def navigation(self) -> set[str]:
        return set(self._nav_buttons)

    def request_share(self, token: str, *, control: bool) -> QMessageBox:
        self.connection.approval_requested.emit(token, control)
        prompt = self._share_prompt
        assert prompt is not None
        return prompt

    def stats_text(self, stats: SessionStats) -> str:
        return "\n".join(self._stats_lines(stats))

class _WindowCase(unittest.TestCase):
    def _stream(self) -> _Stream:
        stream = self.window.stream
        assert isinstance(stream, _Stream)
        return stream

    def _start_viewer(self, settings: ViewerSettings | None = None) -> _Stream:
        self.window.connection.connected.emit(
            settings if settings is not None else ViewerSettings(),
        )
        return self._stream()

    def _open_picture(self) -> PictureDialog:
        self._start_viewer()
        self.window.connection.role, self.window.connection.phase = "viewer", "selection"
        self.window.connection.codec_selection_required.emit()
        dialog = self.window.picture_dialog
        assert dialog is not None
        return dialog

    def setUp(self) -> None:
        _mock_windows(self, "window", "devices_page", "stream_window")
        self.enterContext(
            patch(
                "frontend.desktop.ui.window.user_settings.load",
                return_value=(HostSettings(), ViewerSettings()),
            ),
        )
        self.enterContext(
            patch("frontend.desktop.ui.window.user_settings.load_ui", return_value=UiSettings()),
        )
        self.save_settings: MagicMock = self.enterContext(
            patch("frontend.desktop.ui.window.user_settings.save", return_value=True),
        )
        self.enterContext(patch.object(MainWindow, "_apply_ui_settings"))
        self.enterContext(patch.object(SessionService, "displays", return_value=[]))
        self.peers: MagicMock = self.enterContext(
            patch.object(DiscoveryService, "peers", return_value=[PEER]),
        )
        self.start_viewer: MagicMock = self.enterContext(
            patch.object(SessionService, "start_viewer"),
        )
        self.request: MagicMock = self.enterContext(patch.object(DesktopConnection, "connect_peer"))
        self.enterContext(patch("frontend.desktop.ui.window.DesktopConnection", _Connection))
        self.enterContext(patch("frontend.desktop.ui.window.StreamWindow", _Stream))
        self.enterContext(patch("frontend.desktop.ui.stream_window.PreviewWidget", _Preview))
        self.window = _Window(auto_refresh=False)
        assert isinstance(self.window.connection, _Connection)
        self.connection = self.window.connection
        self.window.devices_page.set_peers([PEER])
        self.window.devices_page.open_peer(_PEER_ID)

    def tearDown(self) -> None:
        self.window.request_exit()
        self.window.deleteLater()
        APP.processEvents()

class WindowPictureTests(_WindowCase):
    def test_picture_is_saved_after_applied_signal(self) -> None:
        self.window.connection.picture_applied.emit({
            "width": 1280,
            "height": 720,
            "fps": 60,
            "bitrate_kbps": 6500,
        })
        saved: ViewerSettings = self.save_settings.call_args.args[1]
        self.assertEqual(saved.stream_width, 1280)
        self.assertEqual(saved.stream_bitrate_kbps, 6500)

    def test_picture_controls_stage_values_until_apply(self) -> None:
        dialog = PictureDialog({"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 4000})
        self.assertEqual(
            [dialog.fps.itemData(i) for i in range(dialog.fps.count())],
            [30, 60, 90, 120],
        )
        self.assertEqual(dialog.fps.currentData(), 30)
        self.assertEqual(
            (dialog.bitrate.minimum(), dialog.bitrate.maximum(), dialog.bitrate.singleStep()),
            (1, 50, 1),
        )
        dialog.fps.setCurrentIndex(dialog.fps.findData(120))
        dialog.bitrate.setValue(50)
        self.assertEqual(dialog.picture()["fps"], 120)
        self.assertEqual(dialog.picture()["bitrate_kbps"], 50000)
        self.assertEqual(dialog.bitrate_value.text(), "50")
        self.assertEqual(self.window.viewer.stream_fps, 30)
        self.assertEqual(self.window.viewer.stream_bitrate_kbps, 4000)
        self.assertEqual(dialog.result(), 0)
        dialog.apply_button.click()
        self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
        dialog.close()

    def test_picture_dialog_is_async_unique_and_closes_before_remote_window(self) -> None:
        with patch.object(PictureDialog, "exec", side_effect=AssertionError("nested event loop")):
            dialog = self._open_picture()
            self.assertTrue(dialog.isVisible())
            self.assertTrue(dialog.isWindow())
            self.window.connection.codec_selection_required.emit()
            self.assertIs(self.window.picture_dialog, dialog)
            with patch.object(self.window.connection, "disconnect_session") as disconnect:
                self._stream().close()
                disconnect.assert_called_once()
        self.assertIsNone(self.window.picture_dialog)
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_hover_submenus_switch_keep_slider_input_local_and_fit_screen(self) -> None:
        stream = self._start_viewer()
        stream.set_session_active(active=True)
        stream.resize(640, 400)
        stream.toggle_controls()
        hover_action(stream.panel, stream.mouse_menu.menuAction())
        self.assertTrue(stream.mouse_menu.isVisible())
        QTest.mouseMove(stream.sensitivity, stream.sensitivity.rect().center())
        QTest.qWait(50)
        self.assertTrue(stream.mouse_menu.isVisible())
        self.assertFalse(stream.preview.captured)
        available = stream.screen().availableGeometry()
        for menu in (stream.panel, stream.mouse_menu):
            self.assertTrue(available.contains(menu.frameGeometry()), menu.frameGeometry())
        save_menu_view(stream, "mouse")
        QTest.keyClick(stream.sensitivity, Qt.Key.Key_Escape)
        APP.processEvents()
        self.assertFalse(stream.panel.isVisible())
        self.assertFalse(stream.mouse_menu.isVisible())

    def test_cascading_picture_applies_on_click_and_slider_release(self) -> None:
        stream = self._start_viewer()
        self.window.connection.role, self.window.connection.phase = "viewer", "active"
        stream.set_session_active(active=True)
        stream.resize(640, 400)
        available = stream.screen().availableGeometry()
        stream.move(available.right() - stream.width(), available.top() + 30)
        with patch.object(self.window.connection, "configure") as configure:
            stream.toggle_controls()
            hover_action(stream.panel, stream.picture_button)
            self.assertIsNone(self.window.picture_dialog)
            self.assertTrue(stream.picture_menu.isVisible())
            self.assertNotIn("应用", [action.text() for action in stream.picture_menu.actions()])
            self.assertNotIn("取消", [action.text() for action in stream.picture_menu.actions()])
            hover_action(stream.picture_menu, stream.resolution_menu.menuAction())
            self.assertTrue(stream.resolution_menu.isVisible())
            for menu in (stream.panel, stream.picture_menu, stream.resolution_menu):
                self.assertTrue(available.contains(menu.frameGeometry()), menu.frameGeometry())
            self.assertFalse(
                stream.panel.frameGeometry().intersects(stream.resolution_menu.frameGeometry()),
            )
            choice = next(
                action
                for action in stream.resolution_choices.actions()
                if action.data() == (2560, 1440)
            )
            save_menu_view(stream, "picture")
            QTest.mouseClick(
                stream.resolution_menu,
                Qt.MouseButton.LeftButton,
                pos=stream.resolution_menu.actionGeometry(choice).center(),
            )
            configure.assert_called_once_with({
                "width": 2560,
                "height": 1440,
                "fps": 30,
                "bitrate_kbps": 4000,
            })
            self.assertTrue(stream.panel.isVisible())
            self.assertTrue(stream.resolution_menu.isVisible())
            configure.reset_mock()
            hover_action(stream.picture_menu, stream.bitrate_menu.menuAction())
            self.assertTrue(stream.bitrate_menu.isVisible())
            self.assertEqual(stream.bitrate.value(), 4)
            handle = _slider_handle(stream.bitrate)
            end = stream.bitrate.rect().center()
            QTest.mousePress(stream.bitrate, Qt.MouseButton.LeftButton, pos=handle)
            QTest.mouseMove(stream.bitrate, end)
            configure.assert_not_called()
            QTest.mouseRelease(stream.bitrate, Qt.MouseButton.LeftButton, pos=end)
            self.assertGreater(stream.bitrate.value(), 4)
            configure.assert_called_once()
            self.assertEqual(
                configure.call_args.args[0]["bitrate_kbps"],
                stream.bitrate.value() * 1000,
            )
            self.assertTrue(stream.bitrate_menu.isVisible())
            outside = stream.bitrate_menu.mapFromGlobal(
                stream.mapToGlobal(QPoint(5, stream.height() - 5)),
            )
            QTest.mouseClick(stream.bitrate_menu, Qt.MouseButton.LeftButton, pos=outside)
            self.assertFalse(stream.panel.isVisible())

    def test_volume_submenu_and_resolution_status(self) -> None:
        stream = self._start_viewer()
        self.window.connection.role, self.window.connection.phase = "viewer", "active"
        stream.set_session_active(active=True)
        stream.toggle_controls()
        hover_action(stream.panel, stream.volume_menu.menuAction())
        self.assertTrue(stream.volume_menu.isVisible())
        slider = stream.volume
        self.assertEqual(slider.layoutDirection(), Qt.LayoutDirection.LeftToRight)
        self.assertTrue(
            stream.volume_menu.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground),
        )
        handle = _slider_handle(slider)
        self.assertGreater(handle.x(), slider.width() // 2)
        playback = _Playback()
        self.addCleanup(playback.close)
        with patch.object(self.window.service, "_audio_output", playback):
            QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=handle)
            target = handle
            target.setX(0)
            QTest.mouseMove(slider, target)
            QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, pos=target)
            self.assertEqual(slider.value(), 0)
            self.assertEqual(stream.volume_value.text(), "0%")
            self.assertEqual(self.window.viewer.volume, 0)
            output = playback.render_samples(np.ones((4, 2), dtype=np.float32))
            self.assertTrue(np.all(output == 0))
            QTest.keyClick(slider, Qt.Key.Key_End)
            self.assertEqual(playback.volume, 1)
        stream.set_frame(Frame(data=bytes(1280 * 720 * 4), width=1280, height=720))
        stream.set_stats_lines(["60 FPS"])
        assert isinstance(stream.preview, _Preview)
        parts, info = stream.preview.overlay
        self.assertEqual(parts, ["720p", "60 FPS"])
        self.assertEqual(info, "")

    def test_picture_accept_clears_owner_before_reentrant_disconnect(self) -> None:
        dialog = self._open_picture()

        def disconnect(_picture: Mapping[str, object]) -> None:
            self.window.connection.finished.emit()

        with patch.object(self.window.connection, "configure", side_effect=disconnect) as configure:
            dialog.accept()
            configure.assert_called_once()
        self.assertIsNone(self.window.picture_dialog)
        self.assertIsNone(self.window.stream)
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_connection_loss_with_picture_dialog_never_applies_settings(self) -> None:
        self._open_picture()
        with patch.object(self.window.connection, "configure") as configure:
            self.window.connection.phase = "stopping"
            self.window.connection.changed.emit()
            self.assertIsNone(self.window.picture_dialog)
            self.assertIsNone(self.window.stream)
            configure.assert_not_called()
        APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_picture_controls_map_legacy_values(self) -> None:
        for fps, bitrate, expected_fps, expected_bitrate in (
            (5, 300, 30, 1000),
            (45, 6500, 30, 6000),
            (80, 20000, 90, 20000),
            (120, 51000, 120, 50000),
        ):
            with self.subTest(fps=fps, bitrate=bitrate):
                dialog = PictureDialog({
                    "width": 1920,
                    "height": 1080,
                    "fps": fps,
                    "bitrate_kbps": bitrate,
                })
                self.assertEqual(dialog.picture()["fps"], expected_fps)
                self.assertEqual(dialog.picture()["bitrate_kbps"], expected_bitrate)
                dialog.close()

    def test_codec_choices_follow_format_and_apply_state(self) -> None:
        connection = self.connection
        connection.offer_codecs({
            "encoders": {
                "h264_nvenc": _available("h264"),
                "libx265": _available("hevc"),
            },
            "decoders": {},
        })
        local_caps: CodecCapabilities = {
            "encoders": {},
            "decoders": {
                "h264": _available("h264"),
                "hevc": _available("hevc"),
                "hevc_pyav": _available("hevc"),
            },
        }
        self.window.service.codec_capabilities = local_caps
        dialog = PictureDialog(
            {"width": 1920, "height": 1080, "fps": 30, "bitrate_kbps": 4000},
            connection=connection,
        )
        dialog.codec.setCurrentIndex(dialog.codec.findData("hevc"))
        self.assertEqual(dialog.picture()["codec"], "hevc")
        decoder = dialog.codec_implementations["decoder"]
        self.assertEqual(
            [decoder.itemText(i) for i in range(decoder.count())],
            ["自动", "软件 · hevc"],
        )
        encoder = dialog.codec_implementations["encoder"]
        self.assertEqual([encoder.itemData(i) for i in range(encoder.count())], ["auto", "libx265"])
        self.assertEqual(dialog.picture()["encoder"], "auto")
        self.assertNotIn("transport", dialog.picture())
        self.assertEqual(
            [dialog.codec.itemData(i) for i in range(dialog.codec.count())],
            ["av1", "h264", "hevc"],
        )
        model = dialog.codec.model()
        assert isinstance(model, QStandardItemModel)
        av1, hevc = model.item(0), model.item(2)
        assert av1 is not None
        assert hevc is not None
        self.assertFalse(av1.isEnabled())
        self.assertTrue(hevc.isEnabled())
        self.assertFalse(hasattr(dialog, "refresh_button"))
        connection.phase = "validating"
        connection.changed.emit()
        self.assertFalse(dialog.apply_button.isEnabled())
        dialog.close()
        dialog.deleteLater()

    def test_cascading_codec_implementations_filter_by_format_and_endpoint(self) -> None:
        stream = self._start_viewer()
        connection = self.connection
        connection.role = "viewer"
        connection.apply_codec("h264", decoder="h264")
        connection.offer_codecs({
            "encoders": {
                "h264_nvenc": _available("h264"),
                "libx265": _available("hevc"),
                "libsvtav1": _available("av1"),
            },
            "decoders": {"h264_cuvid": _available("h264")},
        })
        local_caps: CodecCapabilities = {
            "encoders": {"libx264": _available("h264")},
            "decoders": {codec: _available(codec) for codec in ("h264", "hevc", "av1")},
        }
        self.window.service.codec_capabilities = local_caps
        picture: dict[str, int] = {"width": 1920, "height": 1080, "fps": 60, "bitrate_kbps": 4000}
        stream.set_session_active(active=True)
        local_caps["decoders"]["hevc_pyav"] = _available("hevc")
        stream.load_picture(picture, connection)
        self.assertEqual(
            [action.text() for action in stream.codec_impl_menu.actions()],
            ["编码器", "解码器"],
        )
        for codec, encoder in (("h264", "h264_nvenc"), ("hevc", "libx265"), ("av1", "libsvtav1")):
            connection.apply_codec(codec)
            stream.load_picture(picture, connection)
            actions = {
                role: {action.data(): action for action in group.actions()}
                for role, group in stream.codec_impl_groups.items()
            }
            self.assertEqual(set(actions["encoder"]), {"auto", encoder})
            self.assertEqual(set(actions["decoder"]), {"auto", codec})
            with patch.object(connection, "configure") as configure:
                actions["encoder"][encoder].trigger()
                configure.assert_called_once_with({
                    **picture,
                    "codec": codec,
                    "encoder": encoder,
                    "decoder": "auto",
                })
        self.window.service.capabilities_changed.emit()
        local = self.window.host_page.encoder
        self.assertEqual([local.itemData(i) for i in range(local.count())], ["auto", "libx264"])

    def test_connecting_picture_menu_applies_and_waits_for_codec_capabilities(self) -> None:
        stream = self._start_viewer()
        connection = self.connection
        connection.begin_viewing(
            PEER,
            {"width": 1920, "height": 1080, "fps": 60, "bitrate_kbps": 4000},
        )
        stream.picture_requested.emit()
        self.assertTrue(stream.picture_button.isEnabled())
        self.assertIn("正在检测", stream.codec_status.text())
        self.assertFalse(stream.codec_impl_menus["encoder"].menuAction().isEnabled())
        next(action for action in stream.fps_choices.actions() if action.data() == 120).trigger()
        self.assertEqual(connection.requested_fps, 120)
        self.assertEqual(self.window.viewer.picture_preferences[_PEER_ID]["fps"], 120)
        next(
            action for action in stream.codec_choices.actions() if action.data() == "hevc"
        ).trigger()
        self.assertEqual(
            self.window.viewer.codec_preferences[_PEER_ID]["codec"],
            "hevc",
        )

    def test_overlay_uses_measured_units_expiry_and_shared_persisted_toggle(self) -> None:
        stream = self._start_viewer(ViewerSettings(control_enabled=True))
        stream.stats_button.setChecked(True)
        self.assertTrue(stream.preview.stats_visible)
        self.assertTrue(self.window.viewer.stats_visible)
        stats = SessionStats(
            fps=119.5,
            bitrate_kbps=8000,
            extra={
                "sampled_at": time.monotonic(),
                "rtt_sampled_at": time.monotonic(),
                "host_sampled_at": time.monotonic(),
                "rtt_ms": 12,
                "decode_ms": 3,
                "encoder": "libx264",
                "decoder": "h264",
            },
        )
        text = self.window.stats_text(stats)
        for value in ("119.5", "8.00 Mbps", "12.0 ms", "3.0 ms", "libx264"):
            self.assertIn(value, text)
        self.assertNotIn("丢包", text)
        stats.extra["packet_loss_percent"] = 1.25
        self.assertIn("丢包 1.25%", self.window.stats_text(stats))
        stats.extra["decode_label"] = "输出等待"
        self.assertIn("输出等待 3.0 ms", self.window.stats_text(stats))
        stats.extra = {}
        self.assertNotIn("119.5", self.window.stats_text(stats))
        stream.stats_button.trigger()
        self.assertFalse(stream.stats_button.isChecked())
        self.assertFalse(stream.preview.stats_visible)

    def test_disconnect_replaces_connected_notice(self) -> None:
        self.window.notice_bar.show_message("桌面已连接", "info")
        self.window.connection.phase = "stopping"
        self.window.connection.changed.emit()
        self.assertEqual(self.window.notice_bar.text.text(), "正在断开连接…")
        self.window.connection.phase = "idle"
        self.window.connection.changed.emit()
        self.assertEqual(self.window.notice_bar.text.text(), "桌面已断开")

    def test_live_update_serializes_settings_without_disabling_session(self) -> None:
        stream = self._start_viewer()
        stream.set_session_active(active=True, settings_ready=False)
        self.assertTrue(stream.active)
        self.assertFalse(stream.picture_button.isEnabled())
        stream.set_session_active(active=True)
        self.assertTrue(stream.picture_button.isEnabled())

    def test_removed_switches_and_manual_host_entry_are_absent(self) -> None:
        self.assertFalse(hasattr(self.window.settings_page, "discovery_row"))
        self.assertFalse(hasattr(self.window.settings_page, "auto_host_row"))
        self.assertNotIn("allow_discovery", UiSettings.__dataclass_fields__)
        self.assertNotIn("auto_host", UiSettings.__dataclass_fields__)
        stream = self._start_viewer()
        menu_items = [action.text() for action in stream.panel.actions()]
        for text in ("同步剪贴板", "转发手柄", "超分", "静音"):
            self.assertNotIn(text, menu_items)
        texts = [button.text() for button in stream.findChildren(QPushButton)]
        for text in ("截图", "导出性能报告", "释放键鼠输入"):
            self.assertNotIn(text, texts)

class _Discovery(DiscoveryService):
    def announce(self, peer: Mapping[str, object], *, repeat: bool = False) -> None:
        self._remember(peer, _PEER_IP)
        self._publish()
        if repeat:
            self._publish()

if __name__ == "__main__":
    unittest.main()
