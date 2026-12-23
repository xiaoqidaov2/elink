# Copyright (c) 2026 Elink contributors
"""``python -m frontend.desktop`` 入口."""

from __future__ import annotations

import sys

from .app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
