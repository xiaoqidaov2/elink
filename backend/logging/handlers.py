"""日志输出端构造。"""

from __future__ import annotations

import logging
import re
import sys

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
    stream=None,
) -> logging.Handler:
    """控制台输出端；stdout 为管道时同样可用。"""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setLevel(level)
    handler.setFormatter(RedactingFormatter(DEFAULT_FORMAT, DEFAULT_DATEFMT))
    return handler


def build_file_handler(path: str, level: int = logging.DEBUG) -> logging.Handler:
    """文件输出端。"""
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setLevel(level)
    handler.setFormatter(RedactingFormatter(DEFAULT_FORMAT, DEFAULT_DATEFMT))
    return handler
