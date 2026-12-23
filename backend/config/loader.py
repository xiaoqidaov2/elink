# Copyright (c) 2026 Elink contributors
"""配置加载.

支持 JSON 配置文件；未提供的字段走 ``schema.py`` 中的默认值。
加载后统一走 :meth:`AppConfig.validate`。
"""

from __future__ import annotations

import json
from dataclasses import is_dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

if TYPE_CHECKING:
    import os
    from collections.abc import Mapping

from backend.config.schema import AppConfig, ConfigError
from backend.logging.logger import get_logger

logger = get_logger(__name__)

DEFAULT_CONFIG_FILES = ("config.json", "elink.json")


def _is_config(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


def _read_json(path: Path) -> dict[str, object]:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        reason = f"配置文件不存在: {path}"
        raise ConfigError(reason) from exc
    except OSError as exc:
        reason = f"无法读取配置文件: {path}"
        raise ConfigError(reason, detail=str(exc)) from exc
    except (ValueError, RecursionError) as exc:
        reason = f"配置文件不是合法 JSON: {path}"
        raise ConfigError(reason, detail=str(exc)) from exc
    if not _is_config(data):
        reason = f"配置文件顶层必须是对象: {path}"
        raise ConfigError(reason)
    return data


def load_config(path: str | os.PathLike[str] | None = None) -> AppConfig:
    """加载配置；``path`` 为空时尝试默认文件名，都没有则返回默认配置.

    Returns:
        校验后的配置；未指定路径且没有默认文件时使用内置值。

    """
    if path is not None:
        return AppConfig.from_dict(_read_json(Path(path)))

    for name in DEFAULT_CONFIG_FILES:
        candidate = Path(name)
        if candidate.is_file():
            logger.info("加载配置文件: %s", candidate.resolve())
            return AppConfig.from_dict(_read_json(candidate))

    logger.debug("未找到配置文件，使用默认配置")
    return AppConfig()


def merge_cli_overrides(config: AppConfig, overrides: Mapping[str, object]) -> AppConfig:
    """Apply supplied options using the same field checks as the JSON loader.

    Returns:
        The original configuration, updated only after every override has passed validation.

    """
    pending = replace(config)
    changed: set[str] = set()
    for key, value in overrides.items():
        if value is None:
            continue
        section, dot, _field = key.partition(".")
        if dot and section not in changed:
            original: object = getattr(config, section, None)
            if is_dataclass(original) and not isinstance(original, type):
                setattr(pending, section, replace(original))
        pending.override(key, value)
        changed.add(section)
    pending.validate()
    for section in changed:
        setattr(config, section, getattr(pending, section))
    return config
