# Copyright (c) 2026 Elink contributors
r"""解析源码运行与 PyInstaller 冻结后的桌面端路径.

冻结后资源在 ``sys._MEIPASS`` 下，数据目录必须在用户可写位置——
把可执行文件所在目录当数据目录会在 ``C:\Program Files`` 下直接失败。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_NAME = "Elink"
#: 数据目录名。刻意与 E:\elink 桌面端（``%LOCALAPPDATA%\Elink``）区分开：
#: 两个应用的设置/日志/身份文件不能混在一个目录里，否则会互相覆盖。
APP_ID = "elink-remote"


def bundle_dir() -> Path:
    """定位程序根目录.

    Returns:
        源码运行时的项目根目录，或冻结后的可执行文件所在目录。

    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def resource_dir() -> Path:
    """定位图标等只读资源.

    Returns:
        PyInstaller 解包目录或源码树中的桌面资源目录。

    """
    if getattr(sys, "frozen", False):
        bundle_root: str | None = getattr(sys, "_MEIPASS", None)
        if bundle_root is not None:
            return Path(bundle_root) / "frontend" / "desktop" / "resources"
    return Path(__file__).resolve().parent / "resources"


def data_dir() -> Path:
    """定位日志、设置和截图的存放目录.

    Returns:
        ELINK_DATA_DIR 指定的路径，未指定时使用平台的用户数据目录。

    """
    override = os.environ.get("ELINK_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if sys.platform.startswith("linux"):
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        return base / APP_ID
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / APP_NAME


def ensure_dirs(root: Path) -> None:
    """在指定的用户数据目录下创建桌面端所需的各个子目录."""
    for name in ("logs", "captures", "config", "error"):
        (root / name).mkdir(parents=True, exist_ok=True)


def settings_file() -> Path:
    """定位桌面设置文件.

    Returns:
        当前用户的桌面配置文件路径。

    """
    return data_dir() / "config" / "desktop.json"


def log_file() -> Path:
    """定位桌面日志.

    Returns:
        当前用户的桌面日志文件路径。

    """
    return data_dir() / "logs" / "desktop.log"


def error_dir() -> Path:
    """定位错误报告.

    Returns:
        当前用户的错误报告目录。

    """
    return data_dir() / "error"
