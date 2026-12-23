"""Small ``raises`` context manager so regression suites run without pytest."""

from __future__ import annotations

import re
from contextlib import contextmanager


class _ExceptionInfo:
    def __init__(self) -> None:
        self.value: BaseException | None = None


@contextmanager
def raises(expected, match: str | None = None):
    """Assert that the block raises ``expected`` and optionally matches ``match``."""
    info = _ExceptionInfo()
    try:
        yield info
    except expected as exc:
        info.value = exc
        if match is not None and not re.search(match, str(exc)):
            raise AssertionError(f"pattern {match!r} not found in {str(exc)!r}") from exc
    else:
        raise AssertionError(f"did not raise {expected}")
