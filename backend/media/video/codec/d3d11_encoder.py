"""Optional same-device NVENC bridge. No driver loading on other platforms."""

import ctypes as ct
import sys
from pathlib import Path

from backend.media.packet import Packet
from backend.media.timebase import Timebase


def library_path():
    if getattr(sys, "frozen", False):
        return Path(__file__).with_name("elink_d3d11.dll")
    return Path(__file__).resolve().parents[4] / "out" / "elink_d3d11.dll"


def available(config):
    return (
        sys.platform == "win32"
        and config.encoder == "h264_nvenc"
        and config.codec == "h264"
        # The native bridge always produces High profile.
        and not config.h264_baseline_31
        and library_path().is_file()
    )


def load_bridge():
    lib = ct.CDLL(str(library_path()))
    ptr, uint = ct.c_void_p, ct.c_uint
    lib.elink_open_ex.argtypes = [ptr, uint, uint, uint, uint, uint, ct.c_int, ct.POINTER(ptr)]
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
    lib.elink_nv12.argtypes = [ptr]
    lib.elink_close.argtypes = [ptr]
    lib.elink_close.restype = None
    return lib


class TextureEncoder:
    def __init__(self, frame, stream, bitrate, gop, *, force_nv12=False):
        self.lib = load_bridge()
        self.handle = ct.c_void_p()
        self.stream, self.bitrate = stream, bitrate
        self.generation = frame.owner.failed
        self.buffer = ct.create_string_buffer(max(1024 * 1024, stream.width * stream.height * 2))
        result = self.lib.elink_open_ex(
            frame.owner.texture,
            stream.width,
            stream.height,
            max(1, round(stream.framerate or 30)),
            bitrate,
            gop,
            force_nv12,
            ct.byref(self.handle),
        )
        if result:
            raise OSError(f"NVENC open: {result}")
        self.converted = bool(self.lib.elink_nv12(self.handle))
        self.first = True

    def encode(self, frame, force):
        size, key = ct.c_uint(), ct.c_int()
        result = self.lib.elink_encode(
            self.handle,
            frame.owner.texture,
            frame.pts,
            force or self.first,
            self.buffer,
            len(self.buffer),
            ct.byref(size),
            ct.byref(key),
        )
        if result or ((self.first or force) and not key.value):
            raise OSError(f"NVENC texture encode: {result}, IDR={key.value}")
        self.first = False
        return [
            Packet(
                data=self.buffer[: size.value],
                pts=frame.pts,
                dts=frame.pts,
                codec=self.stream.codec,
                timebase=Timebase.mpegts(),
                keyframe=bool(key.value),
            )
        ]

    def close(self):
        if self.handle:
            self.lib.elink_close(self.handle)
            self.handle = None
