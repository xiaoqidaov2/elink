# Copyright (c) 2026 Elink contributors
"""配置和获取 Elink 日志器.

约定：模块内一律通过 ``get_logger(__name__)`` 取日志器，名字统一挂在 ``elink``
根日志器下，便于单点配置级别与输出端。
"""

from __future__ import annotations

import logging
import sys
from contextlib import suppress
from pathlib import Path
from threading import RLock

from backend.logging.handlers import build_console_handler, build_file_handler

ROOT_NAME = "elink"
_setup_lock = RLock()


def _prefer_utf8(stream: object) -> None:
    """在支持重新配置的控制台上优先使用 UTF-8 输出中文日志."""
    reconfigure = getattr(stream, "reconfigure", None)
    if not callable(reconfigure):
        return
    with suppress(ValueError, OSError):
        reconfigure(encoding="utf-8", errors="replace")


def setup_logging(level: int | str = logging.INFO, *, log_file: str | None = None) -> None:
    """更新根日志器及所有输出端的级别，同一路径只添加一次文件输出端."""
    if isinstance(level, str):
        level = logging.getLevelNamesMapping().get(level.upper(), logging.INFO)
    with _setup_lock:
        _prefer_utf8(sys.stderr)
        _prefer_utf8(sys.stdout)
        root = logging.getLogger(ROOT_NAME)
        root.setLevel(level)
        root.propagate = False
        for handler in root.handlers:
            handler.setLevel(level)
        if not any(type(handler) is logging.StreamHandler for handler in root.handlers):
            root.addHandler(build_console_handler(level))
        if log_file:
            path = Path(log_file).resolve()
            if not any(
                isinstance(handler, logging.FileHandler) and Path(handler.baseFilename) == path
                for handler in root.handlers
            ):
                root.addHandler(build_file_handler(str(path), level))


def get_logger(name: str) -> logging.Logger:
    """将模块名置于 Elink 日志层级下.

    Returns:
        带有单个 ``elink.`` 前缀的模块日志器。

    """
    if not name.startswith(f"{ROOT_NAME}."):
        name = f"{ROOT_NAME}.{name}"
    return logging.getLogger(name)
