# Copyright (c) 2026 Elink contributors
"""开机自启动（Windows 当前用户 Run 键）.

只写当前用户、只写一条 ``Elink`` 值；不碰系统级服务、不安装计划任务。
关闭时删除该值。非 Windows 或权限不足时返回 False，由界面提示，不静默假装成功。
"""

from __future__ import annotations

import os
import sys
from contextlib import suppress
from pathlib import Path

from backend.logging.logger import get_logger

from .paths import bundle_dir

logger = get_logger(__name__)

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "Elink"

if sys.platform.startswith("win"):
    try:
        import winreg
    except ImportError:
        _registry = None
    else:
        _registry = winreg
else:
    _registry = None


def startup_command() -> str:
    """生成写入 Run 键的命令.

    Returns:
        带引号的启动命令，源码模式附带入口脚本路径。

    """
    executable = Path(sys.executable)
    if getattr(sys, "frozen", False):
        return f'"{executable}" --ui'
    main = bundle_dir() / "main.py"
    return f'"{executable}" "{main}" --ui'


def is_enabled() -> bool:
    """检查当前用户的启动项.

    Returns:
        启动命令匹配本实例时为真，读取失败时为假。

    """
    if _registry is None:
        return False
    try:
        with _registry.OpenKey(_registry.HKEY_CURRENT_USER, RUN_KEY) as key:
            value, _kind = _registry.QueryValueEx(key, VALUE_NAME)
        command = startup_command()
    except OSError:
        return False
    return str(value).strip().lower() == command.strip().lower()


def _update_key(*, enabled: bool) -> None:
    if _registry is None:
        logger.warning("当前平台不支持开机自启动")
        return
    with _registry.CreateKeyEx(
        _registry.HKEY_CURRENT_USER,
        RUN_KEY,
        0,
        _registry.KEY_SET_VALUE | _registry.KEY_QUERY_VALUE,
    ) as key:
        if enabled:
            _registry.SetValueEx(key, VALUE_NAME, 0, _registry.REG_SZ, startup_command())
        else:
            with suppress(FileNotFoundError):
                _registry.DeleteValue(key, VALUE_NAME)


def set_enabled(*, enabled: bool) -> bool:
    """写入或删除当前用户的启动项.

    Returns:
        操作后重新读取的实际启用状态。

    """
    try:
        _update_key(enabled=enabled)
    except OSError:
        logger.warning("开机自启动设置失败", exc_info=True)
    return is_enabled()


def supports_startup() -> bool:
    """判断是否应提供开机启动设置.

    Returns:
        仅 Windows 平台为真。

    """
    return os.name == "nt"
