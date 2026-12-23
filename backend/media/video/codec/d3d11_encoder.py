# Copyright (c) 2026 Elink contributors
"""Optional same-device NVENC bridge. No driver loading on other platforms."""

from __future__ import annotations

import ctypes as ct
import sys
from pathlib import Path
from typing import TYPE_CHECKING, TypeGuard

from backend.media.lifecycle import media_resources
from backend.media.packet import Packet
from backend.media.timebase import Timebase

if TYPE_CHECKING:
    from backend.config.schema import VideoEncodeConfig
    from backend.media.frame import Frame, TextureOwner
    from backend.media.stream import StreamInfo


def library_path() -> Path:
    """Locate the optional bridge without loading it.

    Returns:
        The frozen package path or the local build output path.

    """
    if getattr(sys, "frozen", False):
        return Path(__file__).with_name("elink_d3d11.dll")
    return Path(__file__).resolve().parents[4] / "out" / "elink_d3d11.dll"


def available(config: VideoEncodeConfig) -> bool:
    """Check the configured route without loading the driver.

    Returns:
        Whether Windows H.264 NVENC was selected and the bridge file exists.

    """
    return (
        sys.platform == "win32"
        and config.encoder == "h264_nvenc"
        and config.codec == "h264"
        # The native bridge always produces High profile.
        and not config.h264_baseline_31
        and library_path().is_file()
    )


def load_bridge() -> ct.CDLL:
    """Bind the four cdecl exports without opening an encoder session.

    Returns:
        The DLL with the bridge argument and result types configured.

    """
    lib = ct.CDLL(str(library_path()))
    ptr, uint = ct.c_void_p, ct.c_uint
    lib.elink_open_ex.argtypes = [ptr, uint, uint, uint, uint, uint, ct.c_int, ct.POINTER(ptr)]
    lib.elink_open_ex.restype = ct.c_int
    lib.elink_encode.argtypes = [
        ptr,
        ptr,
        ct.c_uint64,
        ct.c_int,
        ptr,
        uint,
        ct.POINTER(uint),
        ct.POINTER(ct.c_int),
    ]
    lib.elink_encode.restype = ct.c_int
    lib.elink_nv12.argtypes = [ptr]
    lib.elink_nv12.restype = ct.c_int
    lib.elink_close.argtypes = [ptr]
    lib.elink_close.restype = None
    return lib


def _is_texture_owner(owner: object) -> TypeGuard[TextureOwner]:
    # Only the D3D11 lease among Frame's owners carries a native texture.
    return isinstance(getattr(owner, "texture", None), ct.c_void_p)


def _texture_owner(frame: Frame) -> TextureOwner:
    owner = frame.owner
    if not _is_texture_owner(owner) or not owner.texture or owner.retired:
        message = "NVENC requires a D3D11 texture"
        raise OSError(message)
    return owner


class TextureEncoder:
    """Own an NVENC session while the caller holds each frame's texture lease."""

    def __init__(
        self,
        frame: Frame,
        stream: StreamInfo,
        bitrate: int,
        gop: int,
        *,
        force_nv12: bool = False,
    ) -> None:
        """Open NVENC on the device that owns the first frame.

        Raises:
            OSError: The bridge could not open a session.

        """
        owner = _texture_owner(frame)
        self.lib = load_bridge()
        self.stream, self.bitrate = stream, bitrate
        self.generation = owner.failed
        self.buffer = ct.create_string_buffer(max(1024 * 1024, stream.width * stream.height * 2))
        handle = ct.c_void_p()
        result: int = self.lib.elink_open_ex(
            owner.texture,
            stream.width,
            stream.height,
            max(1, round(stream.framerate or 30)),
            bitrate,
            gop,
            force_nv12,
            ct.byref(handle),
        )
        if result or not handle:
            message = f"NVENC open: {result}"
            raise OSError(message)
        self.handle: ct.c_void_p | None = handle
        with media_resources() as resources:
            resources.callback(self.close)
            self.converted = bool(self.lib.elink_nv12(handle))
            resources.pop_all()
        self.first = True

    def encode(self, frame: Frame, force: int) -> list[Packet]:
        """Encode synchronously with the bridge's integer IDR flag.

        The first frame always requires an IDR; subsequent frames use ``force``.

        Returns:
            One packet owning its encoded bytes.

        Raises:
            OSError: The encoder is closed or submission failed.

        """
        if self.handle is None:
            message = "NVENC encoder is closed"
            raise OSError(message)
        size, key = ct.c_uint(), ct.c_int()
        require_idr = force or self.first
        result: int = self.lib.elink_encode(
            self.handle,
            _texture_owner(frame).texture,
            frame.pts,
            require_idr,
            self.buffer,
            len(self.buffer),
            ct.byref(size),
            ct.byref(key),
        )
        if result or (require_idr and not key.value):
            message = f"NVENC texture encode: {result}, IDR={key.value}"
            raise OSError(message)
        self.first = False
        return [
            Packet(
                data=ct.string_at(self.buffer, size.value),
                pts=frame.pts,
                dts=frame.pts,
                codec=self.stream.codec,
                timebase=Timebase.mpegts(),
                keyframe=bool(key.value),
            ),
        ]

    def close(self) -> None:
        """Relinquish the session once, without releasing any borrowed texture."""
        handle, self.handle = self.handle, None
        if handle is not None:
            self.lib.elink_close(handle)
