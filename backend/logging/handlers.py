# Copyright (c) 2026 Elink contributors
"""创建采用统一时间和消息格式的日志输出端."""

from __future__ import annotations

import logging
import re
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import TextIO

DEFAULT_FORMAT = "%(asctime)s.%(msecs)03d %(levelname)-5s [%(name)s] %(message)s"
DEFAULT_DATEFMT = "%H:%M:%S"

_SECRET = re.compile(
    r"""(?ix)(\b(?:session_token|access_token|token|password|passwd|api_key|private_key|authorization)\b["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|(?:bearer\s+)?[^\s,;&}]+)"""
)
_USER_PATH = re.compile(r"(?i)([\\/](?:users|home)[\\/])[^\\/\s]+")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")


def redact_text(text: str) -> str:
    text = _SECRET.sub(r"\1[redacted]", text)
    text = _USER_PATH.sub(r"\1[redacted]", text)
    return _IPV4.sub("[ip]", text)


class RedactingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record))


def build_console_handler(
    level: int = logging.INFO,
    stream: TextIO | None = None,
) -> logging.Handler:
    """创建控制台或管道日志输出端.

    Returns:
        写入指定文本流的处理器，默认使用标准错误流。

    """
    return _configure(logging.StreamHandler(stream or sys.stderr), level)


def build_file_handler(path: str, level: int = logging.DEBUG) -> logging.Handler:
    """以追加模式打开日志文件.

    Returns:
        使用 UTF-8 写入文件的处理器。

    """
    return _configure(logging.FileHandler(path, encoding="utf-8"), level)


def _configure(handler: logging.Handler, level: int) -> logging.Handler:
    handler.setLevel(level)
    handler.setFormatter(RedactingFormatter(DEFAULT_FORMAT, DEFAULT_DATEFMT))
    return handler
