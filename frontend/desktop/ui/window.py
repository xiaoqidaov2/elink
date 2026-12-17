"""主窗口：自绘标题栏 + 分组侧栏 + 页面栈 + 状态页脚。

窗口只负责「把页面和服务连起来」：

- 页面发出信号 → 窗口构造设置 → 调 ``SessionService``；
- 服务发出 ``frame_ready`` → 窗口转发给对应页面的预览控件；
- 关闭窗口时先停会话再保存设置，避免 ffmpeg 子进程残留。

视觉上参考网易 UU 远程 4.x：无系统标题栏、冷白底、窄侧栏、
白色圆角卡片与亮蓝主色；功能上仍是 elink 自己的主机 / 观看 / 设备。
"""

from __future__ import annotations

import os
import sys
import threading
import time
from collections import deque
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizeGrip,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from backend.platform import detect

from .. import __version__, icons, startup
from .. import settings as user_settings
from ..connection import DesktopConnection, saved_picture
from ..discovery import DiscoveryService
from ..error_report import remember, save_error
from ..service import HostSettings, SessionService, SessionStats, ViewerSettings
from ..theme import ACCENT, MUTED
from .devices_page import DevicesPage
from .pages import PRESETS, RESOLUTIONS, HostPage, OverviewPage
from .preview import PreviewFrame
from .settings_page import SettingsPage
from .stream_window import PictureDialog, StreamWindow
from .widgets import ClickableCard, IconTile, NoticeBar, StatusDot, TitleBar, divider, hint, label

NAV_ITEMS = [
    ("overview", "总览", "activity"),
    ("host", "主机模式", "monitor"),
    ("devices", "我的设备", "monitor"),
]
NAV_INDEX = {key: index for index, (key, _caption, _icon) in enumerate(NAV_ITEMS)}
SETTINGS_INDEX = len(NAV_ITEMS)
PAGE_INDEX = {**NAV_INDEX, "settings": SETTINGS_INDEX}


class MainWindow(QMainWindow):
    """应用主窗口。"""

    shutdown_complete = Signal()
    update_result = Signal(object, str)
    update_progress = Signal(int, int)

    def __init__(self, root: Path | None = None, *, auto_refresh: bool = True) -> None:
        super().__init__()
        self.root = root or user_settings.data_dir()
        self.service = SessionService(self)
        self._auto_refresh = auto_refresh
        self._native_frame_patched = False
        self._active_mode = ""  # 最近一次启动的模式：帧/统计可能晚于 mode 清零到达
        self._viewer_from_devices = False
        self._exit_requested = False
        self._tray = None
        self._tray_notified = False
        self._stats_overlay_enabled = False
        self._last_stats = None
        self._loading_settings = False
        self._recent_logs: deque[tuple[str, str, str]] = deque(maxlen=20)
        self._stream_window: StreamWindow | None = None
        self._picture_dialog: PictureDialog | None = None
        self._update_worker = None
        self._update_cancel = threading.Event()
        self._update_stage = ""
        self._update_release = None
        self._update_workspace = None
        self.update_result.connect(self._update_finished)
        self.update_progress.connect(self._download_progress)
        self.ui_settings = user_settings.load_ui()
        self.discovery = DiscoveryService(self)
        self.discovery.set_name(self.ui_settings.device_name)
        self.discovery.peers_changed.connect(self._on_peers)
        self.discovery.status_changed.connect(self._on_discovery_status)
        app = QApplication.instance()
        if app is not None:
            app.setQuitOnLastWindowClosed(False)

        self.setWindowTitle("elink · 远程控制")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowSystemMenuHint
            | Qt.WindowType.WindowMinMaxButtonsHint
        )
        self.resize(1120, 740)
        self.setMinimumSize(QSize(1080, 700))

        host_settings, viewer_settings = user_settings.load()
        self._host_settings = host_settings
        self._viewer_settings = viewer_settings
        self._stats_overlay_enabled = viewer_settings.stats_visible
        self.connection = DesktopConnection(
            self.service, self.discovery.identity, host_settings, self
        )

        central = QFrame(self)
        central.setObjectName("windowRoot")
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.title_bar = TitleBar(self)
        self.title_bar.refresh_button.hide()
        outer.addWidget(self.title_bar)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_sidebar())
        body.addWidget(self._build_content(), 1)
        outer.addLayout(body, 1)

        outer.addWidget(self._build_footer())
        self.setCentralWidget(central)
        self._wire()
        self._apply_settings(host_settings, viewer_settings)
        self._apply_ui_settings()
        self._show_page("devices")

        self.log("界面已就绪", "info")
        failure_log = os.environ.pop("ELINK_UPDATE_FAILURE", "")
        if failure_log:
            self.notice_bar.show_message(f"更新未完成，请重试。日志：{failure_log}", "error")
        if auto_refresh:
            self._refresh_devices()

    # ---- 构建：侧栏 ----
    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(210)
        layout = QVBoxLayout(sidebar)
        layout.setContentsMargins(12, 14, 12, 12)
        layout.setSpacing(6)

        device = ClickableCard("deviceCard")
        device.setFixedHeight(64)
        device.setToolTip("查看本机设备信息")
        device.setAccessibleName("本机设备信息")
        device_row = QHBoxLayout(device)
        device_row.setContentsMargins(12, 10, 10, 10)
        device_row.setSpacing(10)
        device_row.addWidget(IconTile("monitor", "blue", 34))

        text_box = QVBoxLayout()
        text_box.setSpacing(2)
        text_box.addWidget(label("本机", "cardTitle"))
        host_text = hint(_platform_text())
        host_text.setMaximumWidth(126)
        text_box.addWidget(host_text)
        device_row.addLayout(text_box, 1)

        self.sidebar_dot = StatusDot("ok")
        device_row.addWidget(self.sidebar_dot, 0, Qt.AlignmentFlag.AlignVCenter)
        device_row.addWidget(icons.icon_label("chevron-right", 13, "#A9B4C4"))
        device.clicked.connect(lambda: self.devices_page.show_local_info())

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self._nav_buttons: dict[str, QPushButton] = {}
        self._nav_icons: dict[str, str] = {}

        layout.addWidget(label("工作空间", "navSection"))
        self._add_nav(sidebar, layout, "devices")

        layout.addStretch(1)
        layout.addWidget(device)
        layout.addWidget(divider())

        settings_button = QPushButton("设置")
        settings_button.setObjectName("navItem")
        settings_button.setCheckable(True)
        settings_button.setIcon(icons.icon("settings", MUTED))
        settings_button.setIconSize(QSize(17, 17))
        settings_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.nav_group.addButton(settings_button, SETTINGS_INDEX)
        self._nav_buttons["settings"] = settings_button
        self._nav_icons["settings"] = "settings"
        layout.addWidget(settings_button)
        return sidebar

    def _add_nav(self, sidebar: QWidget, layout: QVBoxLayout, key: str) -> None:
        _key, caption, icon_name = next(item for item in NAV_ITEMS if item[0] == key)
        button = QPushButton(caption)
        button.setObjectName("navItem")
        button.setCheckable(True)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setIcon(icons.icon(icon_name, ACCENT if key == "devices" else MUTED))
        button.setIconSize(QSize(17, 17))
        if key == "devices":
            button.setChecked(True)
        self.nav_group.addButton(button, NAV_INDEX[key])
        self._nav_buttons[key] = button
        self._nav_icons[key] = icon_name
        layout.addWidget(button)

    # ---- 构建：内容 ----
    def _build_content(self) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(24, 18, 24, 14)
        layout.setSpacing(0)

        displays = [display.describe() for display in self.service.displays()]
        self._display_count = len(displays)
        self.stack = QStackedWidget()

        self.overview_page = OverviewPage(
            display_count=len(displays), control_port=self._host_settings.control_port
        )
        self.host_page = HostPage(displays)
        if "host" not in detect().desktop_roles:
            self.host_page.setEnabled(False)
            self.overview_page.start_button.setEnabled(False)
            if detect().platform.value == "linux":
                reason = "共享桌面需要 X11 的 x11grab 和 XTest，或 Wayland 的系统屏幕共享服务、libportal 与 GStreamer PipeWire。"
                self.host_page.setToolTip(reason)
                self.overview_page.start_button.setToolTip(reason)
        if not detect().is_windows:
            self.host_page.clipboard_switch.setEnabled(False)
        self.devices_page = DevicesPage(local_name=self.discovery.name)
        self.settings_page = SettingsPage(self.root)

        self.notice_bar = NoticeBar()
        layout.addWidget(self.notice_bar)
        layout.addSpacing(4)

        for page in (
            self.overview_page,
            self.host_page,
            self.devices_page,
            self.settings_page,
        ):
            self.stack.addWidget(page)
        layout.addWidget(self.stack)
        return container

    # ---- 构建：页脚 ----
    def _build_footer(self) -> QWidget:
        footer = QFrame()
        footer.setObjectName("footer")
        footer.setFixedHeight(30)
        row = QHBoxLayout(footer)
        row.setContentsMargins(16, 0, 4, 0)
        row.setSpacing(8)

        self.status_dot = StatusDot("idle")
        row.addWidget(self.status_dot)
        self.status_label = label("空闲", "statusText")
        row.addWidget(self.status_label)
        row.addStretch(1)
        self.control_label = label("控制通道未连接", "caption")
        self.stop_sharing = QPushButton("结束共享")
        self.stop_sharing.hide()
        self.stop_sharing.clicked.connect(self._disconnect_session)
        row.addWidget(self.stop_sharing)
        self.control_label.setToolTip("控制通道未连接")
        row.addWidget(self.control_label)
        row.addWidget(divider(vertical=True, length=16))
        version = label(f"v{__version__} · PID {_pid()}", "caption")
        row.addWidget(version)
        grip = QSizeGrip(footer)
        grip.setFixedSize(16, 16)
        row.addWidget(grip, 0, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignBottom)
        return footer

    # ---- 连接 ----
    def _wire(self) -> None:
        self.nav_group.idClicked.connect(
            lambda index: self._show_device_list()
            if index == PAGE_INDEX["devices"]
            else self._on_nav(index)
        )
        self.title_bar.minimize_clicked.connect(self.showMinimized)
        self.title_bar.maximize_clicked.connect(self._toggle_maximize)
        self.title_bar.close_clicked.connect(self.close)
        self.title_bar.refresh_clicked.connect(self._refresh_devices)

        self.overview_page.navigate.connect(self._show_page)
        self.overview_page.start_requested.connect(
            lambda: self._start_host(self.host_page.settings(), navigate=True)
        )
        self.overview_page.snapshot_requested.connect(self._snapshot_current)
        self.overview_page.preset_selected.connect(self._apply_overview_preset)

        self.host_page.start_requested.connect(
            lambda settings: self._start_host(settings, navigate=True)
        )
        self.host_page.stop_requested.connect(self.service.stop)
        self.host_page.allow_inject.toggled.connect(self._host_input_changed)
        self.host_page.back_requested.connect(lambda: self._show_page("overview"))
        self.host_page.clipboard_toggled.connect(
            lambda enabled: self._toggle_clipboard("host", enabled)
        )
        self.host_page.report_requested.connect(lambda: self._export_report("host"))
        self.devices_page.connect_peer.connect(self._connect_peer)
        self.devices_page.peer_selected.connect(self.discovery.cancel_other_refresh)
        self.devices_page.device_name_changed.connect(self._rename_local_device)
        self.connection.error.connect(
            lambda message: self.log(
                message,
                "error",
                fault_id=self.connection.fault_id,
                source=self.connection._fault_source,
            )
        )
        self.connection.changed.connect(self._connection_changed)
        self._share_prompt = None
        self.connection.approval_requested.connect(self._approve_share)
        self.connection.capture_changed.connect(self._refresh_capture)
        self.connection.connected.connect(self._session_connected)
        self.connection.picture_applied.connect(self._picture_applied)
        self.connection.picture_preferred.connect(self._save_picture_preference)
        self.connection.codec_selection_required.connect(self._edit_picture)
        self.connection.capabilities_changed.connect(self._refresh_stream_picture_codecs)
        self.service.capabilities_changed.connect(self._refresh_host_encoders)
        self.connection.mode_applied.connect(self._mode_applied)
        self.connection.finished.connect(self._session_finished)

        settings = self.settings_page
        settings.clear_access.clicked.connect(self._forget_access)
        settings.startup_changed.connect(self._change_startup)
        settings.tray_changed.connect(self._change_tray)
        settings.admin_changed.connect(self._change_admin)
        settings.gamepad_changed.connect(self._change_gamepad_backend)
        settings.check_update_requested.connect(self._check_updates)
        settings.cancel_update_requested.connect(lambda: self._update_cancel.set())
        settings.previews_changed.connect(self._change_previews)
        settings.gamepad_backend.blockSignals(True)
        settings.gamepad_backend.setCurrentIndex(
            max(0, settings.gamepad_backend.findData(self._host_settings.gamepad_backend))
        )
        settings.gamepad_backend.blockSignals(False)
        settings.open_data_requested.connect(lambda: self._open_dir(self.root))
        settings.open_logs_requested.connect(lambda: self._open_dir(self.root / "logs"))
        settings.copy_diagnostics_requested.connect(self._copy_diagnostics)

        self.host_page.snapshot_button.clicked.connect(
            lambda: self._snapshot(self.host_page.preview_frame)
        )
        self.service.frame_ready.connect(self._on_frame)
        self.service.cursor_changed.connect(self._on_cursor)
        self.service.input_recovery.connect(self._on_input_recovery)
        self.service.state_changed.connect(self._on_state)
        self.service.log.connect(
            lambda message, level: self.log(message, level, fault_id=self.service.failure_id)
        )
        self.service.stats_changed.connect(self._on_stats)
        self.service.devices_changed.connect(self._on_devices)
        self.service.control_changed.connect(self._on_control)
        self.service.input_available.connect(self._on_input_available)

    # ---- 服务回调 ----
    def _show_device_list(self) -> None:
        self.devices_page.show_list()
        self._show_page("devices")

    def _start_host(self, settings: HostSettings, *, navigate: bool = False) -> None:
        if "host" not in detect().desktop_roles or self.connection.phase != "idle":
            return
        if self.service.running:
            self._show_page("host")
            return
        if detect().portal_mode != "none":
            self.notice_bar.show_message(
                "Wayland 桌面共享需由对端发起连接，再在本机选择屏幕。", "info"
            )
            return
        settings = replace(settings, capture_backend=self._host_settings.capture_backend)
        self._host_settings = settings
        self.connection.host = settings
        self._active_mode = "host"
        self.host_page.preview_frame.preview.clear()
        self.host_page.preview_frame.preview.set_badge("本机屏幕")
        if navigate:
            self._show_page("host")
        self.service.start_host(settings)

    def _export_report(self, mode: str) -> None:
        if not self.service.running:
            self.notice_bar.show_message("当前没有运行中的会话，无法导出性能报告。", "warn")
            return
        target, _filter = QFileDialog.getSaveFileName(
            self._stream_window or self,
            "导出性能报告",
            str(
                user_settings.captures_dir()
                / f"elink-{mode}-report-{time.strftime('%Y%m%d-%H%M%S')}.json"
            ),
            "JSON (*.json)",
        )
        if not target:
            return
        try:
            path = self.service.export_performance(Path(target))
        except OSError as exc:
            self.notice_bar.show_message(f"性能报告写入失败：{exc}", "error")
            return
        self.notice_bar.show_message(f"性能报告已保存：{path}", "info")

    def _toggle_clipboard(self, mode: str, enabled: bool) -> None:
        if mode == "host":
            self._host_settings.clipboard_enabled = enabled
        else:
            self._viewer_settings.clipboard_enabled = enabled
        if self.service.running and self.service.mode == mode:
            self.service.set_clipboard_enabled(enabled)
        if not self._loading_settings:
            self.log("剪贴板同步已" + ("开启" if enabled else "关闭"), "info")

    def _toggle_control(self, enabled: bool) -> None:
        if self._loading_settings or "controller" not in detect().desktop_roles:
            return
        if self.connection.role == "viewer" and self.connection.busy:
            if not enabled:
                self.service.set_control_enabled(False, self._viewer_settings)
            self.connection.set_control(enabled)
            return
        self._viewer_settings.control_enabled = enabled
        if self.service.running and self.service.mode == "viewer":
            self.service.set_control_enabled(enabled, self._viewer_settings)
        else:
            self.log("键鼠接管已" + ("开启" if enabled else "关闭") + "（连接后生效）", "info")

    def _on_frame(self, frame) -> None:
        # 用 _active_mode 而不是 service.mode：文件回放可能在 idle 之后才把排队帧送到界面
        if self._active_mode == "host":
            self.host_page.preview_frame.preview.set_frame(frame)
        elif self._active_mode == "viewer":
            if self._stream_window is not None:
                self._stream_window.set_frame(frame)

    def _on_state(self, state: str, detail: str) -> None:
        if state == "idle" and self.service.running:
            return
        running = state in {"running", "stopping"}
        self.host_page.set_running(running)
        if self.service.mode == "host":
            self.host_page.set_state(state, detail)
        else:
            self.host_page.set_state("idle", "")
        self.overview_page.set_state(state, detail)

        tone = {"running": "ok", "idle": "idle", "stopping": "busy", "error": "error"}.get(
            state, "idle"
        )
        text = {"running": "运行中", "idle": "空闲", "stopping": "停止中", "error": "出错"}.get(
            state, state
        )
        self.status_dot.set_tone(tone)
        self.status_label.setText(f"{text}{' · ' + detail if detail else ''}")
        self.title_bar.status_hint.setText(text)

        if self._stream_window is not None:
            stream_tone = {
                "running": "ok",
                "idle": "idle",
                "stopping": "busy",
                "error": "error",
            }.get(state, "idle")
            self._stream_window.set_status(text, stream_tone)
        if state == "idle" and self.connection.phase in {"idle", "stopping"}:
            if self.service.mode == "":
                self.host_page.preview_frame.preview.set_info("")
            self._on_control("控制通道未连接")
            self._close_stream_window()
        if state == "error":
            self.log(
                detail or "未知错误",
                "error",
                fault_id=self.service.failure_id or self.connection.fault_id,
            )
        self._sync_discovery_hosting(state)

    def _on_stats(self, stats: SessionStats) -> None:
        self._last_stats = stats
        self.overview_page.set_stats(stats)
        if self._active_mode == "host":
            self.host_page.show_stats(stats)
        elif self._active_mode == "viewer":
            if self._stream_window is not None:
                self._stream_window.set_stats_lines(self._stats_lines(stats))
            if self._stats_overlay_enabled:
                self._update_stats_overlay()

    def _stats_lines(self, stats: SessionStats | None = None) -> list[str]:
        stats = stats if stats is not None else self._last_stats
        if stats is None:
            return ["等待会话统计…"]
        now = time.monotonic()
        extra = stats.extra
        fresh = now - extra.get("sampled_at", 0) < 3
        fps = f"{stats.fps:.1f}" if fresh else "--"
        bitrate = f"{stats.bitrate_kbps / 1000:.2f}" if fresh else "--"
        rtt = f"{extra['rtt_ms']:.1f}" if now - extra.get("rtt_sampled_at", 0) < 3 else "--"
        decode = f"{extra['decode_ms']:.1f}" if fresh and "decode_ms" in extra else "--"
        encoder = extra.get("encoder", "--") if now - extra.get("host_sampled_at", 0) < 3 else "--"
        decoder = extra.get("decoder", "--") if fresh else "--"
        codec = {"h264": "H.264", "hevc": "H.265", "av1": "AV1"}.get(extra.get("codec"), "--")
        decode_label = extra.get("decode_label", "解码")
        loss = (
            [f"丢包 {extra['packet_loss_percent']:.2f}%"]
            if fresh and extra.get("packet_loss_percent") is not None
            else []
        )
        return [
            f"{fps} FPS",
            f"{bitrate} Mbps",
            f"RTT {rtt} ms",
            f"{decode_label} {decode} ms",
            *loss,
            codec,
            f"编码 {encoder}",
            f"解码 {decoder}",
        ]

    def _on_input_recovery(self, channel, message):
        preview = self._stream_window.preview if self._stream_window else None
        allowed = (
            preview is not None
            and preview.captured
            and preview.control_enabled
            and preview.isVisible()
            and preview.window().isActiveWindow()
            and not QApplication.activeModalWidget()
            and not QApplication.activePopupWidget()
        )
        self.service.recover_input(channel, message, allowed)
        if (
            channel is self.service._control
            and preview
            and preview.captured
            and not self.service._input_captured
        ):
            preview.release_input(reason="接管条件已失效")

    def _on_cursor(self, state) -> None:
        if self._stream_window is not None:
            self._stream_window.preview.set_cursor_state(state)

    def _update_stats_overlay(self) -> None:
        lines = self._stats_lines()
        if self._stream_window is not None:
            self._stream_window.set_stats_lines(lines)

    def _open_stream_window(self) -> None:
        if self._stream_window is not None:
            self._stream_window.show()
            self._stream_window.raise_()
            self._stream_window.activateWindow()
            return
        window = StreamWindow(self)
        window.set_stats_visible(self._stats_overlay_enabled)
        window.set_stats_lines(self._stats_lines())
        window.set_status(self.status_label.text(), self.status_dot.property("tone") or "ok")
        window.stats_toggled.connect(self._toggle_stats_overlay)
        window.picture_requested.connect(self._edit_stream_picture)
        window.picture_submitted.connect(self._submit_stream_picture)
        window.preference_changed.connect(self._viewer_preference)
        window.preview.bind_input(self.service.send_input, self.service.set_input_focus)
        window.preview.input_error.connect(self.service._input_failure)
        window.preview.presented.connect(self.service.frame_presented)
        if not detect().is_windows:
            window.preview.frame_presented.connect(self.connection.frame_presented)
        window.apply_settings(self._viewer_settings)
        window.closed.connect(self._on_stream_closed)
        self._stream_window = window
        window.show()
        window.activateWindow()

    def _on_stream_closed(self) -> None:
        self._close_picture_dialog()
        if self._stream_window is None:
            return
        self._stream_window = None
        self._disconnect_session()
        self._show_device_list()
        self.raise_()
        self.activateWindow()

    def _close_stream_window(self) -> None:
        self._close_picture_dialog()
        window, self._stream_window = self._stream_window, None
        if window is not None:
            window.close()

    def _toggle_stats_overlay(self, enabled: bool) -> None:
        self._stats_overlay_enabled = bool(enabled)
        self._viewer_settings.stats_visible = self._stats_overlay_enabled
        self._persist_ui()
        if self._stream_window is not None:
            self._stream_window.set_stats_visible(self._stats_overlay_enabled)
        if self._stats_overlay_enabled:
            self._update_stats_overlay()

    def _release_viewer_input(self) -> None:
        if self._active_mode != "viewer" or not self.service.running:
            self.notice_bar.show_message("释放输入仅在观看会话中可用。", "warn")
            return
        if self._stream_window is not None:
            self._stream_window.release_input()
        self.log("已释放键鼠输入（F8）", "info")

    def _on_control(self, text: str) -> None:
        self.control_label.setText(text or "控制通道未连接")
        self.control_label.setToolTip(text)
        self.overview_page.set_control(text)

    def _on_devices(self, items: list[dict]) -> None:
        self.devices_page.set_devices(items)
        displays = sum(1 for item in items if item.get("kind") == "display")
        self.overview_page.update_environment(
            platform_text=_platform_text(),
            display_count=displays,
            control_port=int(self.host_page.control_port.value()),
        )
        self._update_local_identity()

    # ---- 设备发现 ----
    def _rename_local_device(self, name: str) -> None:
        if not name or name == self.discovery.name:
            return
        updated = replace(self.ui_settings, device_name=name)
        if not user_settings.save(self._host_settings, self._viewer_settings, updated):
            self.notice_bar.show_message("设备名称保存失败", "error")
            return
        self.ui_settings = updated
        self.discovery.set_name(name)
        self.devices_page.set_local_name(name)
        self._update_local_identity()

    def _update_local_identity(self) -> None:
        self.overview_page.identity.setTextFormat(Qt.TextFormat.PlainText)
        self.overview_page.identity.setText(f"本机 · {self.discovery.name}")

    def _refresh_devices(self) -> None:
        self.discovery.refresh()
        self.service.refresh_devices_async()

    def _on_peers(self, peers: list[dict]) -> None:
        self.devices_page.set_peers(peers)
        if self.connection.busy:
            self.devices_page.enter_button.setEnabled(False)
            self.devices_page.watch_button.setEnabled(False)

    def _on_discovery_status(self, message: str) -> None:
        enabled = self.discovery.running
        self.devices_page.set_discovery_state(enabled)
        if "不可用" in message:
            self.notice_bar.show_message(message, "error")

    def _sync_discovery_hosting(self, state: str | None = None) -> None:
        if state is None:
            state = "running" if self.service.running else "idle"
        hosting = state in {"running", "stopping"} and self.service.mode == "host"
        self.discovery.set_hosting(hosting)
        self.devices_page.set_local_state(hosting, ready=self.connection.server.isListening())
        self.discovery.set_connection(
            self.connection.server.serverPort() if self.connection.server.isListening() else 0,
            self.connection.busy,
        )

    def _connect_peer(self, peer: dict, control_enabled: bool = True) -> None:
        if ("controller" if control_enabled else "viewer") not in detect().desktop_roles:
            return
        if self.connection.busy:
            self.notice_bar.show_message("已有一条会话在运行，请先停止后再连接。", "warn")
            return
        peer = next((item for item in self.discovery.peers() if item["id"] == peer.get("id")), None)
        if peer is None:
            self.notice_bar.show_message("设备已离线，请等待重新发现。", "warn")
            return
        if peer.get("confirmation"):
            self.notice_bar.show_message("尚未确认设备状态，请稍后刷新。", "warn")
            return
        if (
            not peer.get("session_port")
            or peer.get("busy")
            or "host" not in peer.get("roles", ["host"])
        ):
            self.notice_bar.show_message("对方连接监听未就绪或正在使用中。", "warn")
            return
        self._viewer_from_devices = True
        self._viewer_settings.control_enabled = control_enabled
        self._active_mode = "viewer"
        self.connection.connect_peer(peer, self._viewer_settings, control_enabled)
        if self.connection.phase != "idle":
            self._open_stream_window()
            self._edit_stream_picture()
            self._connection_changed()

    def _refresh_capture(self):
        if self._stream_window is not None:
            self._stream_window.refresh_capture(self.connection)

    def _host_input_changed(self, enabled):
        if self._loading_settings:
            return
        self._host_settings.allow_inject = enabled
        self.connection.host.allow_inject = enabled
        conn = self.connection
        if not enabled and conn.role == "host" and conn._control:
            if conn.phase == "active":
                conn._control = conn._control_granted = False
                self.service.set_host_control(False)
                conn._send("mode", control=False)
                conn.changed.emit()
            elif conn.phase not in ("idle", "connecting", "authorizing", "stopping"):
                conn.disconnect()
        self._persist_ui()

    def _forget_access(self):
        if (
            QMessageBox.question(
                self,
                "清除桌面授权",
                "清除本机保存的所有桌面授权和身份核对记录？\n"
                "当前自动共享将结束，下次来访需重新确认。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            self.connection.forget_access()
        except OSError:
            self.notice_bar.show_message("清除授权失败，请检查本机数据目录权限。", "error")
            return
        self.notice_bar.show_message("已清除本机保存的桌面授权。", "info")

    def _approve_share(self, token, control):
        peer = self.connection.socket.peerAddress().toString()
        control = control and self.host_page.allow_inject.isChecked()
        action = "观看并控制" if control else "观看"
        hint = "还需在系统窗口中选择屏幕。" if detect().portal_mode != "none" else ""
        code = self.connection.verification_code
        prompt = QMessageBox(
            QMessageBox.Icon.Question,
            "Elink · 桌面共享",
            f"{peer} 请求{action}本机桌面。\n{hint}请在 25 秒内完成授权。",
            parent=self,
        )
        remember = QCheckBox("记住这次授权，今后按所选权限自动允许") if code else None
        if remember is not None:
            prompt.setInformativeText(f"请与主控端核对：{code}。不一致时请拒绝。")
            prompt.setCheckBox(remember)
        else:
            prompt.setInformativeText("普通连接，仅本次有效。")
        self._share_prompt = prompt
        deny = prompt.addButton("拒绝", QMessageBox.ButtonRole.RejectRole)
        watch = prompt.addButton("仅观看", QMessageBox.ButtonRole.AcceptRole)
        allow = prompt.addButton("允许控制", QMessageBox.ButtonRole.AcceptRole) if control else None
        prompt.setDefaultButton(deny)
        prompt.setEscapeButton(deny)

        def answered(_):
            button = prompt.clickedButton()
            if self._share_prompt is prompt:
                self._share_prompt = None
                choice = (
                    "view"
                    if button is watch
                    else "control"
                    if allow and button is allow
                    else "deny"
                )
                if choice != "deny" and remember is not None and remember.isChecked():
                    self.connection.answer_share(token, choice, remember=True)
                else:
                    self.connection.answer_share(token, choice)
            prompt.deleteLater()

        prompt.finished.connect(answered)
        self.showNormal()
        prompt.open()

    def _connection_changed(self) -> None:
        self._refresh_capture()
        phase = self.connection.phase
        if self._share_prompt and phase != "authorizing":
            prompt, self._share_prompt = self._share_prompt, None
            prompt.reject()
        sharing = self.connection.role == "host" and phase not in (
            "idle",
            "connecting",
            "probing",
            "authorizing",
            "stopping",
        )
        self.stop_sharing.setVisible(sharing)
        self.stop_sharing.setText("取消共享" if phase == "portal" else "结束共享")
        if sharing and phase == "portal":
            self.notice_bar.show_message("等待系统授权和共享画面，请在系统窗口中选择屏幕。", "info")
        if sharing and phase == "active":
            self.host_page.allow_inject.setEnabled(True)
            peer = self.connection.socket.peerAddress().toString() if self.connection.socket else ""
            mode = "控制" if self.connection._control else "观看"
            self.stop_sharing.setText(f"{peer} · {mode} · 结束共享")
            self.notice_bar.show_message(
                f"正在共享桌面 · {peer} · "
                + ("允许控制" if self.connection._control else "仅观看"),
                "info",
            )
        self._on_peers(self.discovery.peers())
        if self._stream_window:
            self._stream_window.set_session_active(
                phase == "active"
                or self.connection._live is not None
                or self.connection._live_committing,
                settings_ready=phase not in {"idle", "stopping"},
            )
            status = "调整中" if phase in {"updating", "validating", "negotiating"} else "连接中"
            if phase == "connecting" and self.connection.verification_code:
                status = "核对码 " + self.connection.verification_code
            if phase == "active":
                status = "已连接" if self.connection._control or detect().is_windows else "观看中"
            self._stream_window.set_status(status, "ok" if phase == "active" else "busy")
            if phase in {"stopping", "idle"}:
                self._close_stream_window()
        if phase in {"connecting", "preparing", "receiving", "updating"}:
            self.notice_bar.show_message(
                "正在调整画面…" if phase == "updating" else "正在建立桌面连接…", "info"
            )
        elif (
            phase in {"stopping", "idle"}
            and not self.connection.fault_id
            and (phase == "stopping" or self.notice_bar._message in {"桌面已连接", "正在断开连接…"})
        ):
            self.notice_bar.show_message(
                "正在断开连接…" if phase == "stopping" else "桌面已断开", "info"
            )
        self._sync_discovery_hosting()

    def _session_connected(self, settings: ViewerSettings) -> None:
        self._viewer_settings.control_enabled = settings.control_enabled
        self._active_mode = "viewer"
        self._open_stream_window()
        self._stream_window.apply_settings(self._viewer_settings)
        self._stream_window.preview.request_mouse_mode()
        self._show_page("devices")

    def _session_finished(self) -> None:
        self._close_stream_window()
        if self._viewer_from_devices and not detect().is_windows and not self._exit_requested:
            self.discovery.confirm_after_close(self.connection._peer)
        self.devices_page.set_peers(self.discovery.peers())
        if self._viewer_from_devices:
            self._show_page("devices")

    def _disconnect_session(self) -> None:
        if self._stream_window is not None:
            self._stream_window.release_input()
        if self.connection.phase != "idle":
            self.connection.disconnect()
        else:
            self.service.stop()

    def _mode_applied(self, enabled: bool) -> None:
        self._viewer_settings.control_enabled = enabled
        if self._stream_window is not None:
            self._stream_window.apply_settings(self._viewer_settings)
        self.service.set_control_enabled(enabled, self._viewer_settings)
        self.service.set_clipboard_enabled(enabled and self._viewer_settings.clipboard_enabled)
        self.service.set_gamepad_enabled(
            enabled and self._viewer_settings.gamepad_enabled, self._viewer_settings
        )
        self._persist_ui()

    def _on_input_available(self, available: bool) -> None:
        if self._stream_window is not None:
            self._stream_window.set_input_available(available)

    def _viewer_preference(self, name: str, value) -> None:
        if self._stream_window is not None:
            self._stream_window.release_input()
        if name not in {
            "mouse_mode",
            "mouse_sensitivity",
            "clipboard_enabled",
            "gamepad_enabled",
            "volume",
        }:
            return
        setattr(self._viewer_settings, name, value)
        setattr(self.connection._viewer, name, value)
        if name == "volume":
            if self.connection._live is not None and "viewer" in self.connection._live:
                self.connection._live["viewer"].volume = value
            self.service.set_volume(value)
            self._persist_ui()
            return
        if name == "clipboard_enabled":
            self.service.set_clipboard_enabled(value and self._viewer_settings.control_enabled)
        elif name == "gamepad_enabled":
            self.service.set_gamepad_enabled(
                value and self._viewer_settings.control_enabled, self._viewer_settings
            )
        if self._stream_window is not None:
            self._stream_window.apply_settings(self._viewer_settings)
            self._stream_window.set_session_active(
                self.connection.phase == "active"
                or self.connection._live is not None
                or self.connection._live_committing,
                settings_ready=self.connection.phase not in {"idle", "stopping"},
            )
        if name == "mouse_mode":
            if self._stream_window is not None:
                self._stream_window.preview.request_mouse_mode()
            self.service.set_mouse_mode(value)
        self._persist_ui()

    def _save_picture_preference(self) -> None:
        self._viewer_settings = self.connection.merge_device_preferences(self._viewer_settings)
        if not user_settings.save(self._host_settings, self._viewer_settings, self.ui_settings):
            self.notice_bar.show_message("画面设置保存失败", "error")

    def _picture_applied(self, picture: dict) -> None:
        if self.connection._peer:
            if self.connection.remember_initial_picture(self._viewer_settings):
                self._persist_ui()
        else:
            self._viewer_settings = replace(
                self._viewer_settings, **user_settings.stream_fields(picture)
            )
            self._persist_ui()
        self.notice_bar.show_message("桌面已连接", "info")

    def _edit_stream_picture(self) -> None:
        if (
            self._stream_window is not None
            and self.connection.role == "viewer"
            and self.connection.phase not in {"idle", "stopping"}
        ):
            self._release_viewer_input()
            picture, options = self.connection.picture_preferences
            self._stream_window.load_picture(
                picture or saved_picture(self._viewer_settings), self.connection, options
            )

    def _refresh_stream_picture_codecs(self) -> None:
        if self._stream_window is not None:
            self._stream_window.refresh_picture_codecs(self.connection)

    def _submit_stream_picture(self, picture: dict) -> None:
        self.connection.configure(picture)

    def _edit_picture(self) -> None:
        if self.connection.role != "viewer" or self.connection.phase != "selection":
            return
        if self._picture_dialog is not None:
            return
        self._release_viewer_input()
        picture, _ = self.connection.picture_preferences
        dialog = PictureDialog(
            picture or saved_picture(self._viewer_settings), self, connection=self.connection
        )
        self._picture_dialog = dialog
        dialog.finished.connect(lambda result: self._picture_finished(dialog, result))
        dialog.open()

    def _picture_finished(self, dialog: PictureDialog, result: int) -> None:
        if self._picture_dialog is not dialog:
            return
        self._picture_dialog = None
        picture = dialog.picture() if result == PictureDialog.DialogCode.Accepted else None
        dialog.deleteLater()
        if self.connection.role != "viewer" or self.connection.phase not in {"active", "selection"}:
            return
        if picture is not None:
            self.connection.configure(picture)
        elif self.connection.phase == "selection":
            self.connection.disconnect()

    def _close_picture_dialog(self) -> None:
        dialog, self._picture_dialog = self._picture_dialog, None
        if dialog is not None:
            dialog.reject()
            dialog.deleteLater()

    # ---- 设置 / 托盘 / 发现开关 ----

    def _change_previews(self, enabled):
        self.ui_settings.update_previews = enabled
        self._persist_ui()

    def _change_admin(self, enabled):
        if not detect().is_windows:
            return
        from ..privileges import is_elevated, restart_elevated

        if enabled and not is_elevated():
            try:
                restart_elevated(self.root)
            except OSError as exc:
                self.settings_page.admin_row.toggle.blockSignals(True)
                self.settings_page.admin_row.toggle.setChecked(False)
                self.settings_page.admin_row.toggle.blockSignals(False)
                self.notice_bar.show_message(str(exc), "warn")
                return
            self.ui_settings.admin_startup = True
            self._persist_ui()
            self.request_exit()
            return
        self.ui_settings.admin_startup = enabled
        self._persist_ui()

    def _change_gamepad_backend(self, backend):
        if self.connection.busy:
            box = self.settings_page.gamepad_backend
            box.blockSignals(True)
            box.setCurrentIndex(box.findData(self._host_settings.gamepad_backend))
            box.blockSignals(False)
            self.notice_bar.show_message("请先结束当前会话再切换手柄后端。", "warn")
            return
        self._host_settings.gamepad_backend = backend
        self._persist_ui()

    def _run_update_task(self, stage, action):
        if self._update_worker is not None and self._update_worker.is_alive():
            return
        self._update_stage = stage

        def run():
            try:
                result, error = action(), ""
            except Exception as exc:
                result, error = None, str(exc)
            self.update_result.emit(result, error)

        self._update_worker = threading.Thread(target=run, name="application-update", daemon=True)
        self._update_worker.start()

    def _check_updates(self):
        if not detect().is_windows:
            return
        from .. import updates

        if self._update_worker is not None or self._exit_requested:
            return
        self.settings_page.set_update_busy("正在检测更新…", busy=True)
        previews = self.ui_settings.update_previews
        self._run_update_task("check", lambda: updates.check_release(previews))

    def _download_progress(self, received, total):
        if self._update_stage != "download" or self._exit_requested:
            return
        if not total:
            self.settings_page.set_update_busy("正在校验更新…", busy=True)
        else:
            self.settings_page.update_progress.setValue(round(received / total * 100))

    def _update_finished(self, result, error):
        from .. import updates

        self._update_worker = None
        if self._exit_requested:
            return
        if error:
            self.settings_page.set_update_busy(error)
            return
        if self._update_stage == "check":
            if result is None:
                self.settings_page.set_update_busy("当前已是最新版本。")
                return
            target = updates.installation_dir()
            if target is None:
                self.settings_page.set_update_busy(
                    f"发现 {result['version']}，源码或未识别的程序目录不支持自动更新。"
                )
                return
            self._update_release = result
            self._update_target = target
            self.settings_page.set_update_busy(f"发现新版本 {result['version']}", busy=True)
            prompt = QMessageBox(
                QMessageBox.Icon.Question,
                "Elink 更新",
                f"发现 {result['version']}，更新将结束当前会话并重启 Elink。",
                parent=self,
            )
            update = prompt.addButton("更新", QMessageBox.ButtonRole.AcceptRole)
            prompt.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            prompt.exec()
            if prompt.clickedButton() is not update or self._exit_requested:
                self.settings_page.set_update_busy("已取消更新。")
                return
            self._update_cancel.clear()
            self.settings_page.set_update_busy("正在下载更新…", downloading=True)
            self.settings_page.update_progress.setValue(0)
            self._run_update_task(
                "download",
                lambda: updates.prepare_update(
                    result, target, self._update_cancel, self.update_progress.emit
                ),
            )
        elif self._update_stage == "download":
            self._update_workspace = result
            self.settings_page.set_update_busy("正在准备安装，完成后将自动重启…", busy=True)
            self._run_update_task(
                "handoff",
                lambda: updates.launch_helper(
                    result, self._update_target, self.root, self._update_release
                ),
            )
        else:
            self._update_helper = result
            try:
                (self._update_workspace / "armed").write_text("ready", encoding="ascii")
            except OSError as exc:
                self.settings_page.set_update_busy(f"启动更新失败：{exc}")
                return
            self.request_exit()

    def _apply_ui_settings(self) -> None:
        tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        if not tray_available:
            self.ui_settings.close_to_tray = False
        self.settings_page.set_tray_available(tray_available)
        self.settings_page.set_startup_available(startup.supports_startup())
        actual_startup = startup.is_enabled()
        self.ui_settings.start_on_login = actual_startup
        self.settings_page.set_startup_state(actual_startup)
        self.settings_page.set_runtime(
            version=__version__,
            build="打包版" if getattr(sys, "frozen", False) else "源码运行",
        )
        self.settings_page.set_ui(self.ui_settings)
        self._setup_tray(self.ui_settings.close_to_tray)
        if "host" in detect().desktop_roles:
            self.connection.start()
        self.discovery.start()
        self.devices_page.set_discovery_state(self.discovery.running)
        self._on_peers(self.discovery.peers())
        self._sync_discovery_hosting("idle")
        self._persist_ui()

    def _persist_ui(self) -> None:
        user_settings.save(self._host_settings, self._viewer_settings, self.ui_settings)

    def _change_startup(self, enabled: bool) -> None:
        if not startup.supports_startup():
            self.settings_page.set_startup_state(False)
            self.notice_bar.show_message("当前平台不支持开机自启动。", "warn")
            return
        ok = startup.set_enabled(enabled)
        if not ok:
            self.settings_page.set_startup_state(not enabled)
            self.notice_bar.show_message("开机自启动设置失败：请检查当前用户权限。", "error")
            return
        self.ui_settings.start_on_login = enabled
        self._persist_ui()
        self.log("开机自启动已" + ("开启" if enabled else "关闭"), "info")

    def _change_tray(self, enabled: bool) -> None:
        if enabled and not QSystemTrayIcon.isSystemTrayAvailable():
            self.settings_page.set_tray_available(False)
            self.notice_bar.show_message("当前系统没有可用的系统托盘。", "warn")
            return
        self.ui_settings.close_to_tray = enabled
        self._setup_tray(enabled)
        self._persist_ui()
        self.log("关闭到托盘已" + ("开启" if enabled else "关闭"), "info")

    def _setup_tray(self, enabled: bool) -> None:
        if not enabled:
            self._destroy_tray()
            return
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        if self._tray is not None:
            self._tray.show()
            return
        app_icon = QApplication.windowIcon()
        tray = QSystemTrayIcon(
            app_icon if not app_icon.isNull() else icons.icon("monitor", ACCENT), self
        )
        tray.setToolTip("elink · 远程控制")
        menu = QMenu(self)
        show_action = menu.addAction("显示主窗口")
        show_action.triggered.connect(self._restore_window)
        quit_action = menu.addAction("退出 elink")
        quit_action.triggered.connect(self.request_exit)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        tray.show()
        self._tray = tray

    def _destroy_tray(self) -> None:
        tray = self._tray
        self._tray = None
        if tray is not None:
            tray.hide()
            tray.deleteLater()

    def _tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.DoubleClick,
            QSystemTrayIcon.ActivationReason.Trigger,
        ):
            self._restore_window()

    def _restore_window(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def _open_dir(self, path: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))
        except OSError as exc:
            opened = False
            self.notice_bar.show_message(f"无法打开目录：{exc}", "error")
        if not opened:
            self.notice_bar.show_message(f"无法打开目录：{path}", "warn")

    def _copy_diagnostics(self) -> None:
        app = QApplication.instance()
        if app is None:
            return
        lines = [
            f"elink {__version__}",
            f"python {sys.version.split()[0]}",
            f"platform {sys.platform}",
            f"frozen {bool(getattr(sys, 'frozen', False))}",
            f"data {self.root}",
            f"mode {self.service.mode or 'idle'}",
            f"status {self.status_label.text()}",
            f"control {self.control_label.text()}",
            f"discovery {'on' if self.discovery.running else 'off'}",
            "",
            "recent logs:",
        ]
        lines.extend(f"[{stamp}] {level} {message}" for stamp, level, message in self._recent_logs)
        app.clipboard().setText("\n".join(lines))
        self.log("诊断信息已复制到剪贴板", "info")

    # ---- 交互 ----
    def _on_nav(self, index: int) -> None:
        self.stack.setCurrentIndex(index)
        for key, button in self._nav_buttons.items():
            checked = PAGE_INDEX[key] == index or (key == "devices" and index != SETTINGS_INDEX)
            button.setIcon(icons.icon(self._nav_icons[key], ACCENT if checked else MUTED))

    def _show_page(self, key: str) -> None:
        index = PAGE_INDEX.get(key)
        if index is None:
            return
        self.stack.setCurrentIndex(index)
        nav_key = key if key in self._nav_buttons else "devices"
        self._nav_buttons[nav_key].setChecked(True)
        self._on_nav(index)
        if key == "host" and self.service.codec_capabilities is None:
            self.service.refresh_codecs(self._host_settings.ffmpeg_path)

    def _apply_overview_preset(self, key: str) -> None:
        if key == "file":
            self._show_device_list()
            return
        self.host_page.apply_profile(key)
        self._show_page("host")

    def _toggle_maximize(self) -> None:
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    # ---- 工具 ----
    def log(
        self, message: str, level: str = "info", *, fault_id: str = "", source: str = "local"
    ) -> None:
        self._recent_logs.append((time.strftime("%H:%M:%S"), level, message))
        remember(f"{level}: {message}")
        if level == "error":
            save_error(
                message, fault_id=fault_id, source=source, context=self.service.error_context
            )
        if level in {"warn", "error"}:
            self.notice_bar.show_message(message, level)
            if self._stream_window is not None:
                self._stream_window.notice.show_message(message, level)
                self._stream_window._layout()

    def _snapshot(self, frame: PreviewFrame) -> None:
        target = user_settings.captures_dir() / f"elink-{time.strftime('%Y%m%d-%H%M%S')}.png"
        if frame.preview.save_snapshot(str(target)):
            self.log(f"截图已保存: {target}", "info")
        else:
            self.log("当前没有画面可截图", "warn")

    def _snapshot_current(self) -> None:
        if self._active_mode == "host":
            self._snapshot(self.host_page.preview_frame)
            return
        if self.service.mode == "viewer":
            if self._stream_window is not None:
                self._snapshot(self._stream_window)
            return
        current = self.stack.currentWidget()
        if isinstance(current, HostPage):
            self._snapshot(self.host_page.preview_frame)
        else:
            self.log("当前没有画面可截图", "warn")

    def _apply_settings(self, host: HostSettings, viewer: ViewerSettings) -> None:
        """把持久化设置回填到控件（只回填存在的项）。"""
        self._loading_settings = True
        page = self.host_page
        if page.display.count() > 1:
            page.display.setCurrentIndex(max(0, min(host.display_index, page.display.count() - 1)))
        target = f"{host.width}×{host.height}"
        if target in RESOLUTIONS:
            page.resolution.setCurrentText(target)
        page.fps.setValue(round(host.fps))
        page.bitrate.setValue(host.bitrate_kbps / 1000)
        self._refresh_host_encoders()
        if host.preset in PRESETS:
            page.preset.setCurrentIndex(PRESETS.index(host.preset))
        page.file_path.setText(host.file_path)
        page.control_port.setValue(host.control_port)
        page.allow_inject.setChecked(host.allow_inject)
        page.clipboard_switch.setChecked(host.clipboard_enabled)

        self._loading_settings = False

        self.overview_page.update_environment(
            platform_text=_platform_text(),
            display_count=self._display_count,
            control_port=host.control_port,
        )

    def _refresh_host_encoders(self):
        host = self._host_settings
        self.host_page.set_encoder_options(
            self.service.codec_capabilities, host.encoder, host.codec
        )

    # ---- 窗口生命周期 ----
    def showEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().showEvent(event)
        if not self._native_frame_patched:
            self._native_frame_patched = True
            self._patch_native_frame()

    def _patch_native_frame(self) -> None:
        """Windows 上给无边框窗口补回 WS_THICKFRAME：保留系统缩放、阴影与贴边。"""
        if not sys.platform.startswith("win"):
            return
        from PySide6.QtGui import QGuiApplication

        if QGuiApplication.platformName() == "offscreen":
            return
        try:  # pragma: no cover - 只在真实 Windows 窗口上执行
            import ctypes

            hwnd = int(self.winId())
            user32 = ctypes.windll.user32
            gwl_style = -16
            ws_thickframe = 0x00040000
            style = user32.GetWindowLongW(hwnd, gwl_style)
            user32.SetWindowLongW(hwnd, gwl_style, style | ws_thickframe)
            flags = 0x0020 | 0x0002 | 0x0001 | 0x0004  # FRAMECHANGED|NOMOVE|NOSIZE|NOZORDER
            user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, flags)
        except Exception:  # pragma: no cover
            pass

    def changeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self.title_bar.set_maximized(self.isMaximized())

    def request_exit(self) -> None:
        self._exit_requested = True
        self._close_stream_window()
        if self._tray is not None:
            self._tray.hide()
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt 命名
        if (
            not self._exit_requested
            and self.ui_settings.close_to_tray
            and self._tray is not None
            and self._tray.isVisible()
        ):
            self._persist_ui()
            self.hide()
            event.ignore()
            if not self._tray_notified:
                self._tray_notified = True
                self._tray.showMessage(
                    "elink 仍在托盘运行",
                    "会话与控制通道保持连接；从托盘菜单可退出。",
                    QSystemTrayIcon.MessageIcon.Information,
                    2500,
                )
            return
        self._update_cancel.set()
        self.connection.close()
        deadline = time.monotonic() + 4.0
        while self.connection.busy and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.01)
        self._close_stream_window()
        self.discovery.stop()
        if self._tray is not None:
            self._tray.hide()
        user_settings.save(self._host_settings, self._viewer_settings, self.ui_settings)
        event.accept()
        self.shutdown_complete.emit()


def _pid() -> int:
    import os

    return os.getpid()


def _platform_text() -> str:
    import platform

    system = platform.system()
    release = platform.release()
    if system == "Windows":
        return f"Windows {release}".strip()
    return f"{system} {release}".strip()
