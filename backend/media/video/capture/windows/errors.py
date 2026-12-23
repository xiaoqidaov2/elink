# Copyright (c) 2026 Elink contributors
"""Shared errors for Windows desktop capture backends."""

from backend.errors.base import ElinkError, ErrorCode


class CaptureError(ElinkError):
    """A desktop capture backend could not acquire or read a frame."""

    code = ErrorCode.IO


class CaptureDeniedError(CaptureError):
    """The desktop is inaccessible and another capture API must not be tried."""
