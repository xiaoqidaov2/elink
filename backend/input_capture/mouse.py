# Copyright (c) 2026 Elink contributors
"""Mouse presentation and sensitivity shared by settings and the viewer."""

from __future__ import annotations

import math
from typing import SupportsFloat, SupportsIndex, TypeGuard

from typing_extensions import Buffer

MOUSE_MODES = (
    ("智能鼠标", "smart"),
    ("使用被控端鼠标", "remote"),
    ("使用主控端鼠标", "local"),
)


_LEGACY_MODES = {"absolute": "smart", "relative": "remote"}
_MODE_NAMES = frozenset(key for _, key in MOUSE_MODES)
_MAX_DELTA = 32767


def mouse_mode(value: object) -> str:
    """Normalize stored pointer settings, including names from older releases.

    Returns:
        A supported mode, defaulting to smart for unknown values.

    """
    if not isinstance(value, str):
        return "smart"
    return value if value in _MODE_NAMES else _LEGACY_MODES.get(value, "smart")


def relative_mouse(mode: str, *, visible: bool | None) -> bool:
    """Select relative movement for a hidden pointer.

    Returns:
        Whether to use deltas; only remote mode assumes a missing cursor is hidden.

    """
    return visible is False or (mode == "remote" and visible is None)


def _slider_input(value: object) -> TypeGuard[str | Buffer | SupportsFloat | SupportsIndex]:
    return not isinstance(value, bool) and isinstance(
        value,
        (int, float, str, bytes, bytearray, memoryview, SupportsFloat, SupportsIndex),
    )


def sensitivity_value(value: object) -> float:
    """Normalize a numeric slider setting to one decimal place.

    Returns:
        A value between -5 and 5, or zero for invalid or nonfinite input.

    """
    if not _slider_input(value):
        return 0.0
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return round(max(-5.0, min(5.0, number)), 1) if math.isfinite(number) else 0.0


class MouseSensitivity:
    """Retain fractional relative motion across discrete pointer events."""

    def __init__(self, value: object = 0) -> None:
        """Start with no accumulated motion on either axis."""
        self.value = sensitivity_value(value)
        self.factor = 2.0 ** (self.value / 5)
        self.remainder = [0.0, 0.0]

    def _scale(self, axis: int, delta: int) -> int:
        scaled = delta * self.factor + self.remainder[axis]
        whole = math.trunc(scaled)
        self.remainder[axis] = scaled - whole
        return max(-_MAX_DELTA, min(_MAX_DELTA, whole))

    def relative(self, x: int, y: int) -> tuple[int, int]:
        """Scale both axes with independent fractional carry.

        Returns:
            The two integral deltas clamped to the control protocol's range.

        """
        return self._scale(0, x), self._scale(1, y)
