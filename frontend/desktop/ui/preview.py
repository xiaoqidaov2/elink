"""画面预览控件：把后端 ``Frame``（BGRA）画成等比缩放的视频区。

输入坐标与绘制共用画面矩形，会话收发通过回调交给服务层。
"""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QFont,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication, QFrame, QSizePolicy, QVBoxLayout, QWidget

from backend.control_channel.protocol import EventType, InputEvent
from backend.input_capture.mouse import MouseSensitivity, mouse_mode, relative_mouse
from backend.logging.logger import get_logger
from backend.media.frame import Frame
from backend.platform import detect

logger = get_logger(__name__)

PLACEHOLDER_TITLE = "等待画面"
PLACEHOLDER_HINT = "正在等待远端画面"
HUD_MARGIN = 14


class PreviewWidget(QWidget):
    """等比缩放显示帧，并叠加状态与 HUD。"""

    capture_changed = Signal(bool)
    local_shortcut = Signal(str)
    input_error = Signal(object)
    presented = Signal()
    frame_presented = Signal(object)

    def __init__(self, parent: QWidget | None = None, *, show_frame_info: bool = True) -> None:
        super().__init__(parent)
        self.setMinimumSize(QSize(320, 180))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.captured = False
        self.control_enabled = False
        self.mouse_mode = "smart"
        self._cursor_visible = None
        self._relative = False
        self._mouse_confirmed = True
        self._sensitivity = MouseSensitivity()
        self._absolute_last = self._absolute_position = None
        self._software_position = None
        self._warp_position = None
        self._pixels = None
        self._paint_pending = False
        self._frame_pts = 0
        self._cursor_boundary = None
        self._send_input = None
        self._set_input_focus = None
        self._keyboard_hook = None
        self._qt_keys_down: set[int] = set()
        self._raw_mouse = self._confinement = None
        if detect().is_windows:
            from backend.input_capture.windows.raw_mouse import CursorConfinement, RawMouseInput

            self._raw_mouse = RawMouseInput()
            self._confinement = CursorConfinement()
        self._input_timer = QTimer(self)
        self._input_timer.setInterval(8)
        self._input_timer.timeout.connect(self._poll_keyboard)

        self._image: QImage | None = None
        self._info = ""
        self._show_frame_info = show_frame_info
        self._badge = ""
        self._stats_lines: list[str] = []
        self._stats_visible = False
        self._edge_padding = 12
        self._frames = 0
        self._source_size = QSize(0, 0)
        self._scaled = None
        self._scaled_key = None
        self._hover_resume = False
        self._native_frame = None
        self._surface = self._overlay = None
        self._gpu_failed = False
        self.display_mode = "auto" if detect().is_windows else "cpu"
        self.actual_display_mode = None
        self._drawn_frame = None
        self.last_paint = None
        self._submitted_at = 0.0

    # ---- 数据 ----
    def set_display_mode(self, mode):
        if mode == self.display_mode:
            return
        self.display_mode = mode
        if self._native_frame is not None:
            self.set_frame(self._native_frame)

    def frame_drawn(self, mode, started):
        self.actual_display_mode = mode
        if self._native_frame is not None and self._native_frame is not self._drawn_frame:
            self._drawn_frame = self._native_frame
            now = time.perf_counter()
            self.last_paint = (
                self._drawn_frame.pts,
                (now - started) * 1000,
                (now - self._submitted_at) * 1000,
            )
            self.presented.emit()
            self.frame_presented.emit(self._drawn_frame)

    def set_frame(self, frame: Frame) -> None:
        if frame.width <= 0 or frame.height <= 0:
            return
        if frame is not self._native_frame:
            self._submitted_at = time.perf_counter()
        self._native_frame = frame
        if (
            frame.owner is not None
            and frame.pixel_format.value in {"nv12", "yuv420p"}
            and self.display_mode != "cpu"
            and QApplication.platformName() not in {"offscreen", "minimal"}
            and not self._gpu_failed
        ):
            try:
                if self._surface is None:
                    from .video_surface import VideoOverlay, YuvSurface

                    self._surface, self._overlay = YuvSurface(self), VideoOverlay(self)
                    self._surface.failed.connect(self._gpu_fallback)
                    QTimer.singleShot(1000, self._check_gpu_context)
                    self._surface.setGeometry(self.rect())
                    self._overlay.setGeometry(self.rect())
                size = QSize(frame.width, frame.height)
                refresh_overlay = size != self._source_size
                self._source_size = size
                self._frame_pts = frame.pts
                if self._cursor_boundary is not None and frame.pts >= self._cursor_boundary:
                    self._cursor_boundary = None
                    refresh_overlay = True
                self._frames += 1
                if self._show_frame_info:
                    info = f"{frame.width}×{frame.height}"
                    if info != self._info:
                        self._info = info
                        refresh_overlay = True
                self._image = self._pixels = None
                self._scaled = self._scaled_key = None
                self._paint_pending = False
                if self._surface.isHidden():
                    self._surface.show()
                    if self._gpu_failed:
                        return
                    self._overlay.show()
                    self._overlay.raise_()
                if refresh_overlay:
                    self._overlay.update()
                self._surface.set_frame(frame.owner)
                return
            except Exception as exc:
                self._gpu_fallback(str(exc))
                return
        if self._surface is not None:
            self._surface.hide()
            self._overlay.hide()
        frame = frame.bgra()
        payload = (
            frame.data
            if isinstance(frame.data, (bytes, bytearray, memoryview))
            else bytes(frame.data)
        )
        image = QImage(
            payload,
            frame.width,
            frame.height,
            frame.linesize or frame.width * 4,
            QImage.Format.Format_ARGB32,
        )
        self._image = image
        self._pixels = payload
        self._scaled = self._scaled_key = None
        self._frame_pts = frame.pts
        if self._cursor_boundary is not None and frame.pts >= self._cursor_boundary:
            self._cursor_boundary = None
        self._paint_pending = True
        self._source_size = QSize(frame.width, frame.height)
        self._frames += 1
        if self._show_frame_info:
            self._info = f"{frame.width}×{frame.height} · 第 {self._frames} 帧"
        self.update()

    def clear(self) -> None:
        self.release_input()
        self._image = None
        self._native_frame = None
        self._drawn_frame = self.actual_display_mode = None
        self.last_paint = None
        if self._surface:
            self._surface.frame = None
            self._surface.hide()
            self._overlay.hide()
        self._pixels = None
        self._paint_pending = False
        self._cursor_boundary = None
        self._info = ""
        self._frames = 0
        self._source_size = QSize(0, 0)
        self.update()

    def set_info(self, text: str) -> None:
        self._info = text
        self.update()

    def set_badge(self, text: str) -> None:
        self._badge = text
        self.update()

    def set_stats_lines(self, lines: list[str]) -> None:
        self._stats_lines = [str(line) for line in lines if line]
        if self._overlay:
            self._overlay.update()
        self.update()

    def set_stats_visible(self, visible: bool) -> None:
        self._stats_visible = bool(visible)
        if self._overlay:
            self._overlay.update()
        self.update()

    def set_edge_padding(self, padding: int) -> None:
        self._edge_padding = max(0, int(padding))
        self.update()

    @property
    def stats_visible(self) -> bool:
        return self._stats_visible

    @property
    def has_frame(self) -> bool:
        return self._image is not None or self._native_frame is not None

    def _gpu_fallback(self, reason):
        self._gpu_failed = True
        if self._surface:
            self._surface.hide()
            self._overlay.hide()
        if self._native_frame is not None:
            self.set_frame(self._native_frame)

    def _check_gpu_context(self):
        if self._surface is not None and self._surface.isVisible() and not self._surface.isValid():
            self._gpu_fallback("OpenGL context creation failed")

    @property
    def source_size(self) -> QSize:
        return self._source_size

    def save_snapshot(self, path: str) -> bool:
        """保存当前画面（截图按钮用）。"""
        if self._image is None:
            return False
        return bool(self._image.save(path, "PNG"))

    def bind_input(self, send, focus) -> None:
        self._send_input, self._set_input_focus = send, focus

    def set_control_enabled(self, enabled: bool) -> None:
        enabled = enabled and "controller" in detect().desktop_roles
        self.control_enabled = enabled
        if not enabled:
            self.release_input()

    def set_mouse_mode(self, mode: str) -> None:
        mode = mouse_mode(mode)
        if mode == self.mouse_mode:
            return
        self.release_input()
        self.mouse_mode = mode
        self._relative = self._raw_mouse is not None and relative_mouse(mode, self._cursor_visible)

    def set_sensitivity(self, value) -> None:
        self._sensitivity = MouseSensitivity(value)
        self._absolute_last = self._absolute_position = None
        if self.captured:
            self._sync_pointer()

    def _native_pointer(self):
        return (
            self.mouse_mode == "local"
            and self._mouse_confirmed
            and not self._relative
            and self._cursor_boundary is None
            and self._sensitivity.factor == 1
        )

    def _sync_pointer(self):
        self.setCursor(
            Qt.CursorShape.ArrowCursor if self._native_pointer() else Qt.CursorShape.BlankCursor
        )
        self._refresh_pointer()

    def request_mouse_mode(self) -> None:
        self.release_input()
        self._mouse_confirmed = False
        self._cursor_boundary = None

    def set_cursor_state(self, state: dict) -> None:
        if state.get("mode") != self.mouse_mode:
            return
        visible = state.get("visible")
        if isinstance(visible, bool):
            self._cursor_visible = visible
        if not self._mouse_confirmed:
            boundary = state.get("pts")
            if isinstance(boundary, int) and boundary > self._frame_pts:
                self._cursor_boundary = boundary
        self._mouse_confirmed = True
        relative = self._raw_mouse is not None and relative_mouse(
            self.mouse_mode, self._cursor_visible
        )
        if relative == self._relative:
            return
        self._relative = relative
        if self.captured:
            # 显隐只切换鼠标资源，不重建输入代次，也不短暂恢复系统箭头。
            self._absolute_last = self._absolute_position = self._warp_position = None
            self._sensitivity.remainder = [0.0, 0.0]
            self._software_position = self.mapFromGlobal(QCursor.pos())
            self._sync_pointer()
            try:
                if relative:
                    self._start_relative_mouse()
                else:
                    self._stop_relative_mouse()
            except Exception as exc:
                self.release_input(reason="切换鼠标模式失败")
                self.input_error.emit(exc)

    def _start_relative_mouse(self) -> None:
        if self._raw_mouse is not None and QApplication.platformName() == "windows":
            self.grabMouse(QCursor(Qt.CursorShape.BlankCursor))
            self._raw_mouse.start(int(self.winId()))
            self._confine_cursor()

    def _stop_relative_mouse(self) -> None:
        if self._raw_mouse is not None:
            self._raw_mouse.stop()
            self._confinement.release()
        if QWidget.mouseGrabber() is self:
            self.releaseMouse()

    def _refresh_pointer(self) -> None:
        if self._overlay is not None and self._overlay.isVisible():
            self._overlay.update()
        else:
            self.update()

    def video_contains(self, position) -> bool:
        rect = self._target_rect()
        return (
            not rect.isEmpty()
            and rect.x() <= position.x() < rect.x() + rect.width()
            and rect.y() <= position.y() < rect.y() + rect.height()
        )

    def normalized_position(self, position) -> tuple[int, int] | None:
        rect = self._target_rect()
        if rect.isEmpty():
            return None
        x = max(0.0, min(rect.width() - 1, position.x() - rect.x()))
        y = max(0.0, min(rect.height() - 1, position.y() - rect.y()))
        return round(x * 65535 / max(1, rect.width() - 1)), round(
            y * 65535 / max(1, rect.height() - 1)
        )

    def capture_input(self) -> bool:
        if self.captured:
            return True
        if (
            self._cursor_boundary is not None
            or not self._mouse_confirmed
            or not self.control_enabled
            or not self.has_frame
            or not self.window().isActiveWindow()
            or QApplication.activeModalWidget()
            or QApplication.activePopupWidget()
            or self._set_input_focus is None
        ):
            return False
        self.setFocus()
        if not self._set_input_focus(True):
            return False
        self.captured = True
        self._hover_resume = False
        self._absolute_last = self._absolute_position = None
        self._software_position = self.mapFromGlobal(QCursor.pos())
        self._sync_pointer()
        try:
            if self._raw_mouse is not None and QApplication.platformName() == "windows":
                from backend.input_capture.windows.send_input_hook import SendInputHookCapture

                hook = SendInputHookCapture(
                    keyboard_only=True,
                    active=lambda: self.captured
                    and self.control_enabled
                    and self._keyboard_hook is hook,
                    foreground_window=int(self.window().winId()),
                )
                try:
                    hook.open()
                    self._keyboard_hook = hook
                    self._input_timer.start()
                except Exception as exc:
                    # Qt continues to supply ordinary keys if the shell hook is unavailable.
                    self.input_error.emit(exc)
            if self._relative:
                self._start_relative_mouse()
        except Exception as exc:
            self.release_input()
            self.input_error.emit(exc)
            return False
        self.capture_changed.emit(True)
        return True

    def release_input(self, *, reason="主动释放", resume=False) -> None:
        was_captured = self.captured
        self._hover_resume = resume and (was_captured or self._hover_resume)
        self.captured = False
        self._input_timer.stop()
        self._qt_keys_down.clear()
        hook, self._keyboard_hook = self._keyboard_hook, None
        if hook is not None:
            hook.close()
        self._stop_relative_mouse()
        self.unsetCursor()
        self._sensitivity.remainder = [0.0, 0.0]
        self._absolute_last = self._absolute_position = None
        self._software_position = self._warp_position = None
        self._refresh_pointer()
        if was_captured:
            logger.info("预览释放输入: %s", reason)
            if self._set_input_focus is not None:
                self._set_input_focus(False)
            self.capture_changed.emit(False)

    def _poll_keyboard(self) -> None:
        hook = self._keyboard_hook
        if hook is None:
            return
        if (
            not self.window().isActiveWindow()
            or not self.hasFocus()
            or QApplication.activeModalWidget()
            or QApplication.activePopupWidget()
        ):
            self.release_input(reason="失焦")
            return
        # 分辨率或窗口尺寸变化可能让静止的指针落入黑边，不一定再收到 MouseMove。
        if (
            not self._relative
            and QApplication.platformName() == "windows"
            and not self.video_contains(self.mapFromGlobal(QCursor.pos()))
        ):
            self.release_input(reason="离开画面", resume=True)
            return
        for event in hook.read_all():
            if hook is not self._keyboard_hook or not self.captured:
                break
            action = event.extra.get("local_shortcut")
            if action:
                self.local_shortcut.emit(action)
                break
            self._send(event)

    def _send(self, event: InputEvent) -> None:
        if self.captured and self._send_input is not None:
            if not self._send_input(event):
                self.release_input()

    def _absolute_motion(self, position) -> None:
        position = QPointF(position)
        if (
            self._warp_position is not None
            and (position - self._warp_position).manhattanLength() < 1.5
        ):
            self._warp_position = None
            return
        if self._absolute_last is not None:
            position = (
                self._absolute_position
                + (position - self._absolute_last) * self._sensitivity.factor
            )
        rect = self._target_rect()
        position = QPointF(
            max(rect.left(), min(rect.right(), position.x())),
            max(rect.top(), min(rect.bottom(), position.y())),
        )
        self._absolute_position = position
        self._absolute_last = (
            QPointF(position.toPoint()) if self._sensitivity.factor != 1 else position
        )
        self._software_position = position
        if self._sensitivity.factor != 1 and QApplication.platformName() == "windows":
            self._warp_position = QPointF(position.toPoint())
            QCursor.setPos(self.mapToGlobal(position.toPoint()))
        point = self.normalized_position(position)
        if point is not None:
            self._send(
                InputEvent(
                    EventType.MOUSE_MOVE,
                    x=point[0],
                    y=point[1],
                    extra={"coordinates": "normalized"},
                )
            )
        if self.mouse_mode == "local" and not self._native_pointer():
            self._refresh_pointer()

    def mouseMoveEvent(self, event) -> None:
        self.resume_hover_input(event.position())
        if self.captured and not self._relative:
            self._absolute_motion(event.position())
            if not self.video_contains(event.position()):
                self.release_input(reason="进入黑边", resume=True)
        event.accept()

    def mousePressEvent(self, event) -> None:
        if self.video_contains(event.position()) and self.capture_input():
            self._mouse_button(event, True)
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if self.captured:
            self._mouse_button(event, False)
        event.accept()

    def _mouse_button(self, event, pressed: bool) -> None:
        button = {
            Qt.MouseButton.LeftButton: 1,
            Qt.MouseButton.RightButton: 2,
            Qt.MouseButton.MiddleButton: 3,
        }.get(event.button())
        if button is not None:
            if not self._relative:
                self._absolute_motion(event.position())
            self._send(
                InputEvent(
                    EventType.MOUSE_BUTTON,
                    button=button,
                    pressed=pressed,
                    extra={"positioned": True},
                )
            )

    def wheelEvent(self, event) -> None:
        if self.captured and self.video_contains(event.position()):
            if not self._relative:
                self._absolute_motion(event.position())
            self._send(InputEvent(EventType.MOUSE_WHEEL, delta=event.angleDelta().y()))
        event.accept()

    def _key(self, event, pressed: bool) -> None:
        if self.captured and self._keyboard_hook is not None:
            # 先处理已经入队的组合键，避免随后到达的普通 Qt 按键抢在修饰键释放之前。
            self._poll_keyboard()
        if self.captured and not event.isAutoRepeat():
            windows = detect().is_windows
            vk = int(event.nativeVirtualKey() or 0) if windows else 0
            # The wire input contract carries Windows-compatible virtual keys.
            # X11 keysyms returned by Qt exceed one byte for navigation/function keys.
            if not 0 < vk <= 255:
                vk = {
                    Qt.Key.Key_Tab: 0x09,
                    Qt.Key.Key_Backtab: 0x09,
                    Qt.Key.Key_Return: 0x0D,
                    Qt.Key.Key_Enter: 0x0D,
                    Qt.Key.Key_Escape: 0x1B,
                    Qt.Key.Key_Backspace: 0x08,
                    Qt.Key.Key_Shift: 0x10,
                    Qt.Key.Key_Control: 0x11,
                    Qt.Key.Key_Alt: 0x12,
                    Qt.Key.Key_Meta: 0x5B,
                    Qt.Key.Key_Left: 0x25,
                    Qt.Key.Key_Up: 0x26,
                    Qt.Key.Key_Right: 0x27,
                    Qt.Key.Key_Down: 0x28,
                    Qt.Key.Key_Home: 0x24,
                    Qt.Key.Key_End: 0x23,
                    Qt.Key.Key_PageUp: 0x21,
                    Qt.Key.Key_PageDown: 0x22,
                    Qt.Key.Key_Insert: 0x2D,
                    Qt.Key.Key_Delete: 0x2E,
                    **{getattr(Qt.Key, f"Key_F{i}"): 0x6F + i for i in range(1, 13)},
                }.get(event.key(), int(event.key()) if 0 <= int(event.key()) <= 255 else 0)
            # Navigation VKs can equal ASCII punctuation, e.g. VK_DELETE and '.'.
            if not windows and 0 < event.key() < 128:
                symbols = (";:", "=+", ",<", "-_", ".>", "/?", "`~", "[{", "\\|", "]}", "'\"")
                for code, pair in zip(
                    (186, 187, 188, 189, 190, 191, 192, 219, 220, 221, 222), symbols
                ):
                    if event.key() in map(ord, pair):
                        vk = code
                        break
                if chr(event.key()) in ")!@#$%^&*(":
                    vk = 0x30 + ")!@#$%^&*(".index(chr(event.key()))
            scan = int(event.nativeScanCode() or 0) if windows else 0
            if 0 < vk <= 255 and vk not in (0x77, 0x79, 0x7A):
                if self._keyboard_hook is not None:
                    # 离开再返回后，旧按键的抬起不属于新会话。
                    if pressed:
                        self._qt_keys_down.add(vk)
                    elif vk in self._qt_keys_down:
                        self._qt_keys_down.remove(vk)
                    else:
                        event.accept()
                        return
                self._send(
                    InputEvent(
                        EventType.KEY,
                        key_code=vk,
                        scan_code=scan & 255,
                        pressed=pressed,
                        extra={"extended": bool(scan & 0x100)},
                    )
                )
        event.accept()

    def keyPressEvent(self, event) -> None:
        self._key(event, True)

    def keyReleaseEvent(self, event) -> None:
        self._key(event, False)

    def event(self, event) -> bool:
        if getattr(self, "captured", False):
            if event.type() in (QEvent.Type.FocusOut, QEvent.Type.WindowDeactivate):
                self.release_input(reason="失焦", resume=True)
            elif (
                event.type() in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and event.key() == Qt.Key.Key_Tab
            ):
                self._key(event, event.type() == QEvent.Type.KeyPress)
                return True
        return super().event(event)

    def leaveEvent(self, event) -> None:
        if not self._relative:
            self.release_input(reason="离开预览", resume=True)
        super().leaveEvent(event)

    def enterEvent(self, event):
        if self.resume_hover_input(event.position()) and not self._relative:
            self._absolute_motion(event.position())
        super().enterEvent(event)

    def resume_hover_input(self, position):
        if (
            not self._hover_resume
            or self.captured
            or not self.control_enabled
            or not self.window().isActiveWindow()
            or QApplication.activeModalWidget() is not None
            or QApplication.activePopupWidget() is not None
            or not self.video_contains(position)
        ):
            return
        hit = QApplication.widgetAt(self.mapToGlobal(position.toPoint()))
        if hit in (self._surface, self._overlay):
            hit = self
        if hit is not self:
            return
        return self.capture_input()

    def _confine_cursor(self) -> None:
        if self._confinement is None:
            return
        self._confinement.confine(
            int(self.winId()), self._target_rect().getRect(), (self.width(), self.height())
        )

    def resizeEvent(self, event) -> None:
        if self._surface:
            self._surface.setGeometry(self.rect())
            self._overlay.setGeometry(self.rect())
        if self.captured and self._relative:
            try:
                self._confine_cursor()
            except Exception as exc:
                self.release_input()
                self.input_error.emit(exc)
        super().resizeEvent(event)

    def nativeEvent(self, event_type, message):
        if self._raw_mouse is not None and self.captured and self._relative:
            delta = self._raw_mouse.delta(message)
            if delta:
                delta = self._sensitivity.relative(*delta)
                self._send(
                    InputEvent(
                        EventType.MOUSE_MOVE,
                        x=delta[0],
                        y=delta[1],
                        extra={"coordinates": "relative"},
                    )
                )
        return super().nativeEvent(event_type, message)

    # ---- 绘制 ----
    def _target_rect(self) -> QRect:
        if not self.has_frame:
            return QRect()
        pad = self._edge_padding
        area = self.rect().adjusted(pad, pad, -pad, -pad)
        image_ratio = self._source_size.width() / max(1, self._source_size.height())
        area_ratio = area.width() / max(1, area.height())
        if image_ratio > area_ratio:
            width = area.width()
            height = int(width / image_ratio)
        else:
            height = area.height()
            width = int(height * image_ratio)
        left = area.left() + (area.width() - width) // 2
        top = area.top() + (area.height() - height) // 2
        return QRect(left, top, width, height)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        started = time.perf_counter()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#0B1220"))

        if self._image is None:
            self._paint_placeholder(painter)
            self._paint_badges(painter, self.rect().adjusted(6, 6, -6, -6), with_info=False)
            return

        target = self._target_rect()
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        path = QPainterPath()
        path.addRoundedRect(QRectF(target), 8, 8)
        painter.save()
        painter.setClipPath(path)
        key = (self._frames, target.size().width(), target.size().height())
        if key != self._scaled_key:
            self._scaled = self._image.scaled(
                target.size(),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._scaled_key = key
        painter.drawImage(target.topLeft(), self._scaled)
        painter.restore()
        if self._paint_pending:
            self._paint_pending = False
            self.frame_drawn("cpu", started)
        self._paint_overlays(painter, target)

    def _paint_overlays(self, painter, target):
        if (
            self.captured
            and self.mouse_mode == "local"
            and not self._native_pointer()
            and not self._relative
            and self._software_position is not None
        ):
            pointer = QPainterPath()
            point = self._software_position
            pointer.moveTo(point)
            pointer.lineTo(point + QPointF(0, 18))
            pointer.lineTo(point + QPointF(5, 13))
            pointer.lineTo(point + QPointF(10, 21))
            pointer.lineTo(point + QPointF(13, 19))
            pointer.lineTo(point + QPointF(8, 11))
            pointer.lineTo(point + QPointF(15, 11))
            pointer.closeSubpath()
            painter.setPen(QPen(QColor("black"), 1))
            painter.fillPath(pointer, QColor("white"))
            painter.drawPath(pointer)

        self._paint_badges(painter, target, with_info=True)
        if self._stats_visible:
            self._paint_stats(painter, target)

    def _stats_parts(self) -> list[str]:
        height = self._source_size.height()
        return (
            [f"{height}p", *self._stats_lines]
            if not self._show_frame_info and height > 0
            else self._stats_lines
        )

    def _paint_stats(self, painter: QPainter, target: QRect) -> None:
        target = target.adjusted(
            0,
            max(0, getattr(self, "stats_top", 0) - target.top()),
            -getattr(self, "stats_right", 0),
            0,
        )
        font = QFont("Cascadia Mono")
        font.setPointSizeF(9)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        available = max(0, target.width() - 24)
        parts = []
        for part in self._stats_parts():
            if len(part) > 28:
                part = metrics.elidedText(part, Qt.TextElideMode.ElideRight, 180)
            text = " | ".join([*parts, part])
            if metrics.horizontalAdvance(text) + 16 > available:
                break
            parts.append(part)
        if not parts:
            return
        text = " | ".join(parts)
        box = QRect(
            target.left() + 4,
            target.top() + 4,
            metrics.horizontalAdvance(text) + 16,
            metrics.height() + 12,
        )
        painter.fillRect(box, QColor(0, 0, 0, 105))
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(
            box.adjusted(8, 0, -8, 0),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            text,
        )

    def _paint_placeholder(self, painter: QPainter) -> None:
        rect = QRectF(self.rect())
        base = QLinearGradient(rect.topLeft(), rect.bottomRight())
        base.setColorAt(0.0, QColor("#0B1220"))
        base.setColorAt(1.0, QColor("#101B31"))
        painter.fillRect(rect, base)

        glow = QRadialGradient(
            QPointF(rect.width() * 0.28, rect.height() * 0.18), max(160.0, rect.width() * 0.42)
        )
        glow.setColorAt(0.0, QColor(34, 195, 232, 26))
        glow.setColorAt(1.0, QColor(34, 195, 232, 0))
        painter.fillRect(rect, glow)

        painter.setPen(QPen(QColor(255, 255, 255, 10), 1))
        step = 32
        for x in range(0, int(rect.width()), step):
            painter.drawLine(x, 0, x, int(rect.height()))
        for y in range(0, int(rect.height()), step):
            painter.drawLine(0, y, int(rect.width()), y)

        # 中心显示器轮廓
        center = rect.center()
        width = 88
        height = 58
        box = QRectF(center.x() - width / 2, center.y() - height / 2 - 20, width, height)
        painter.setPen(QPen(QColor("#3A4C69"), 1.4))
        painter.setBrush(QColor(255, 255, 255, 8))
        painter.drawRoundedRect(box, 8, 8)
        painter.drawLine(
            QPointF(box.center().x(), box.bottom()), QPointF(box.center().x(), box.bottom() + 12)
        )
        painter.drawLine(
            QPointF(box.center().x() - 20, box.bottom() + 12),
            QPointF(box.center().x() + 20, box.bottom() + 12),
        )

        font = QFont("Microsoft YaHei UI")
        font.setPointSizeF(11)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QPen(QColor("#D6E1F0")))
        title_rect = QRectF(rect.left(), box.bottom() + 30, rect.width(), 26)
        painter.drawText(
            title_rect,
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            PLACEHOLDER_TITLE,
        )

        font.setPointSizeF(9)
        font.setBold(False)
        painter.setFont(font)
        painter.setPen(QPen(QColor("#7387A3")))
        hint_rect = QRectF(rect.left(), box.bottom() + 56, rect.width(), 22)
        painter.drawText(
            hint_rect,
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            PLACEHOLDER_HINT,
        )

    def _paint_badges(self, painter: QPainter, target: QRect, *, with_info: bool = True) -> None:
        font = QFont("Microsoft YaHei UI")
        font.setPointSizeF(8.5)
        painter.setFont(font)
        metrics = painter.fontMetrics()

        if self._badge and not self._stats_visible:
            text_width = metrics.horizontalAdvance(self._badge)
            box = QRect(
                target.left() + HUD_MARGIN,
                target.top() + HUD_MARGIN,
                text_width + 26,
                24,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(11, 18, 32, 190))
            painter.drawRoundedRect(box, 6, 6)
            painter.setPen(QPen(QColor("#5EE0B0")))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, "● " + self._badge)

        if with_info and self._info:
            text_width = metrics.horizontalAdvance(self._info)
            box = QRect(
                target.left() + HUD_MARGIN,
                target.bottom() - HUD_MARGIN - 24,
                text_width + 22,
                24,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(11, 18, 32, 190))
            painter.drawRoundedRect(box, 6, 6)
            painter.setPen(QPen(QColor("#C7D5E8")))
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, self._info)


class PreviewFrame(QFrame):
    """带圆角黑底的预览容器（把 PreviewWidget 塞进去）。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("previewFrame")
        self.setMinimumHeight(240)
        self.preview = PreviewWidget(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.addWidget(self.preview)


def hud_point(widget: QWidget) -> QPoint:
    """HUD 定位辅助（保留给外部叠加控件用）。"""
    return QPoint(widget.width() // 2, widget.height() // 2)
