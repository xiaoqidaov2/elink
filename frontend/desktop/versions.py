# Copyright (c) 2026 Elink contributors
"""Shared desktop build metadata and self-test requirements."""

from __future__ import annotations

import importlib.metadata

MIN_UI_PAGES = 4
SELF_TEST_FRAMES = 12


def package_versions() -> dict[str, str]:
    """Report installed desktop dependencies without initializing any devices.

    Returns:
        Package versions and the OpenSSL version used by cryptography.

    """
    wanted = (
        "PySide6",
        "pyinstaller",
        "av",
        "aiortc",
        "aioice",
        "pylibsrtp",
        "pyOpenSSL",
        "cryptography",
        "dxcam",
        "soundcard",
        "sounddevice",
        "numpy",
    )
    versions: dict[str, str] = {}
    for name in wanted:
        try:
            versions[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            versions[name] = "未安装"

    try:
        from cryptography.hazmat.backends.openssl.backend import backend

        versions["cryptography_openssl"] = backend.openssl_version_text()
    except (ImportError, OSError, AttributeError, RuntimeError, ValueError) as exc:
        versions["cryptography_openssl"] = f"不可用: {type(exc).__name__}: {exc}"
    return versions
