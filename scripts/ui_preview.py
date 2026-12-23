# Copyright (c) 2026 Elink contributors
"""离屏渲染桌面端页面截图（设计走查用）.

用法::

    python -m scripts.ui_preview --out out/ui-preview

默认使用 Qt 的 ``offscreen`` 平台插件，不需要显示器。Windows 离屏模式会尝试
从本机字体目录加载中文字体，也可用 ``--platform windows`` 验证原生渲染。
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from frontend.desktop import __version__

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

    from frontend.desktop.ui.window import MainWindow

PAGES = ("devices", "device-detail", "host", "viewer", "settings")
SIZE = (1120, 740)


class _Options(argparse.Namespace):
    out: Path
    platform: str
    width: int
    height: int
    pages: str
    demo_peers: bool


def main(argv: list[str] | None = None) -> int:
    """Render the requested pages with an isolated, temporary desktop profile.

    Returns:
        Zero if at least one screenshot was saved, otherwise one.

    """
    parser = argparse.ArgumentParser(description="elink 桌面端页面截图")
    parser.add_argument("--out", type=Path, default=Path("out/ui-preview"), help="输出目录")
    parser.add_argument("--platform", default="offscreen", help="Qt 平台插件（offscreen/windows）")
    parser.add_argument("--width", type=int, default=SIZE[0])
    parser.add_argument("--height", type=int, default=SIZE[1])
    parser.add_argument("--pages", default=",".join(PAGES), help="逗号分隔的页面 key")
    parser.add_argument("--demo-peers", action="store_true", help="设备页填入示例同网设备")
    args = parser.parse_args(argv, namespace=_Options())
    with tempfile.TemporaryDirectory(prefix="elink-ui-preview-") as data:
        overrides = {"QT_QPA_PLATFORM": args.platform, "ELINK_DATA_DIR": data}
        previous = {key: os.getenv(key) for key in overrides}
        os.environ.update(overrides)
        try:
            return _render(args, Path(data))
        finally:
            for key, value in previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _render(args: _Options, data_dir: Path) -> int:
    # Qt reads the platform setting during startup; import it after setting the environment.
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from frontend.desktop.theme import apply_theme
    from frontend.desktop.ui.window import MainWindow

    app = QApplication.instance() or QApplication(["elink-ui-preview"])
    if not isinstance(app, QApplication):
        message = "桌面预览需要 QApplication 实例"
        raise TypeError(message)
    apply_theme(app)

    window = MainWindow(data_dir, auto_refresh=False)
    try:
        window.resize(args.width, args.height)
        window.service.refresh_devices()
        if args.demo_peers:
            _show_demo_peers(window)
        app.processEvents()
        window.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        window.show()
        app.processEvents()
        return _save_pages(window, app, args)
    finally:
        window.request_exit()
        app.processEvents()


def _show_demo_peers(window: MainWindow) -> None:
    window.discovery.stop()
    window.devices_page.set_discovery_state(enabled=True)
    window.devices_page.set_local_state(hosting=True)
    window.devices_page.set_peers([
        {
            "id": "a" * 16,
            "name": "STUDIO-PC",
            "ip": "192.168.1.23",
            "platform": "Windows 11",
            "version": __version__,
            "hosting": True,
        },
        {
            "id": "b" * 16,
            "name": "LIVINGROOM",
            "ip": "192.168.1.41",
            "platform": "Windows 10",
            "version": __version__,
            "hosting": False,
        },
    ])


def _save_pages(window: MainWindow, app: QApplication, args: _Options) -> int:
    args.out.mkdir(parents=True, exist_ok=True)
    saved = False
    for item in args.pages.split(","):
        key = item.strip()
        if not key:
            continue
        if key == "device-detail":
            # The first row is the local computer; the next opens the first peer.
            if len(window.devices_page.rows) <= 1:
                continue
            window.overview_page.navigate.emit("devices")
            window.devices_page.rows[1].open_button.click()
        else:
            window.overview_page.navigate.emit(key)
            if key == "devices":
                window.devices_page.show_list()
        app.processEvents()
        target = args.out / f"{key}.png"
        if window.grab().save(str(target), "PNG"):
            saved = True
            sys.stdout.write(f"{target}\n")
    return 0 if saved else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
