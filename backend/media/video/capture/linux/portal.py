# Copyright (c) 2026 Elink contributors
"""One desktop permission grant per connection, independent of media restarts."""

from __future__ import annotations

import functools
import json
import os
import select
import socket
import subprocess
import threading
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal, cast

from backend.media.frame import Frame

from .pipewire import CaptureError

if TYPE_CHECKING:
    from collections.abc import Callable
    from typing import Protocol

    from backend.config.schema import CaptureConfig

    class _LinuxOS(Protocol):
        def memfd_create(self, name: str, /) -> int: ...
        def pread(self, fd: int, length: int, offset: int, /) -> bytes: ...

    class _LinuxSocket(Protocol):
        AF_UNIX: int
        MSG_DONTWAIT: int

    class _FrameSource(Protocol):
        size: tuple[int, int] | None

        def poll(self) -> bool: ...
        def frame(self) -> bytes: ...


__all__ = ["WORKER", "CaptureError", "InputKind", "PortalCapture", "PortalSession", "probe"]

InputKind = Literal["position", "motion", "button", "wheel", "key"]
_MIN_EDGE = 2
_MAX_EDGE = 16384
_MAX_PIXELS = 33554432
_INVALID_GRANT = "系统共享返回的画面或权限无效"
WORKER = ["/usr/bin/python3", "-I", str(Path(__file__).with_name("portal_worker.py"))]


def _system_env() -> dict[str, str]:
    env = os.environ.copy()
    for name in (
        "LD_LIBRARY_PATH",
        "PYTHONHOME",
        "PYTHONPATH",
        "GI_TYPELIB_PATH",
        "GST_PLUGIN_PATH",
        "GST_PLUGIN_SYSTEM_PATH",
    ):
        env.pop(name, None)
    if env.get("LD_LIBRARY_PATH_ORIG"):
        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    return env


@functools.lru_cache(maxsize=1)
def probe() -> Literal["none", "view", "control"]:
    """Check system capabilities without requesting a desktop session.

    Returns:
        The supported sharing mode, or ``none`` if the helper is unavailable.

    """
    if not hasattr(os, "memfd_create") or not hasattr(socket, "SOCK_SEQPACKET"):
        return "none"
    try:
        result = subprocess.run(
            [*WORKER, "probe"],
            capture_output=True,
            check=False,
            timeout=4,
            env=_system_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return "none"
    if result.returncode:
        return "none"
    mode = result.stdout.strip()
    if mode == b"control":
        return "control"
    return "view" if mode == b"view" else "none"


def _check_size(width: int, height: int) -> None:
    if (
        min(width, height) < _MIN_EDGE
        or max(width, height) > _MAX_EDGE
        or width * height > _MAX_PIXELS
    ):
        raise CaptureError(_INVALID_GRANT)


def _decode_grant(packet: bytes) -> tuple[int, int, bool]:
    if packet == b"media":
        message = "系统已授权，但 PipeWire 未能取得画面"
        raise CaptureError(message)
    if packet == b"denied":
        message = "系统未授予桌面共享权限"
        raise CaptureError(message)
    if not packet:
        message = "系统共享已取消"
        raise CaptureError(message)
    try:
        width, height, control = json.loads(packet)
    except (ValueError, TypeError) as exc:
        raise CaptureError(_INVALID_GRANT) from exc
    if type(width) is not int or type(height) is not int or type(control) is not bool:
        raise CaptureError(_INVALID_GRANT)
    _check_size(width, height)
    return width, height, control


class PortalSession:
    """Own a single grant, its worker and the shared BGRA frame buffer."""

    def __init__(self, *, control: bool) -> None:
        """Launch the isolated worker for the requested sharing mode."""
        self.requested = control
        self.control = False
        self.size: tuple[int, int] | None = None
        self._pixels: bytes | None = None
        self._lock = threading.Lock()
        self._fd: int | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        family = cast("_LinuxSocket", socket).AF_UNIX
        self._channel, child = socket.socketpair(family, socket.SOCK_SEQPACKET)
        try:
            with child:
                self._channel.settimeout(1)
                self._fd = cast("_LinuxOS", os).memfd_create("elink-screen")
                self._proc = subprocess.Popen(
                    [*WORKER, "control" if control else "view", str(child.fileno()), str(self._fd)],
                    pass_fds=(child.fileno(), self._fd),
                    env=_system_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except Exception:
            self.close()
            raise

    def poll(self) -> bool:
        """Check for the first frame or for revocation of an existing grant.

        Returns:
            Whether a complete frame is available.

        Raises:
            CaptureError: The grant was denied, invalid or revoked, or the worker stopped.

        """
        proc = self._proc
        if proc is None:
            message = "系统共享已关闭"
            raise CaptureError(message)
        if self.size:
            if proc.poll() is not None:
                message = "系统已撤销共享或 PipeWire 流已结束"
                raise CaptureError(message)
            return True
        if not select.select([self._channel], [], [], 0)[0]:
            return False
        width, height, control = _decode_grant(self._channel.recv(256))
        with self._lock:
            fd = self._fd
            if (
                fd is None
                or os.fstat(fd).st_size != width * height * 4
                or (control and not self.requested)
            ):
                raise CaptureError(_INVALID_GRANT)
            self.size, self.control = (width, height), control
            return True

    def send_input(self, kind: InputKind, a: int, b: int | bool) -> None:
        """Forward one input event only while control is granted.

        Raises:
            CaptureError: The session does not have control permission.

        """
        if not self.control:
            message = "未获系统控制权限"
            raise CaptureError(message)
        # A sequenced packet cannot interleave with a frame request.
        flags = cast("_LinuxSocket", socket).MSG_DONTWAIT
        self._channel.send(json.dumps([kind, a, b]).encode(), flags)

    def frame(self) -> bytes:
        """Fetch one complete frame.

        Returns:
            Packed BGRA pixels, reused on a static desktop.

        Raises:
            CaptureError: The stream is unavailable or an incomplete frame was received.

        """
        with self._lock:
            if self._fd is None or not self.size:
                message = "未获系统共享权限"
                raise CaptureError(message)
            try:
                pixels = self._read_frame(self._fd, self.size)
            except OSError as exc:
                message = "PipeWire 画面传输中断"
                raise CaptureError(message) from exc
            self._pixels = pixels
            return pixels

    def _read_frame(self, fd: int, size: tuple[int, int]) -> bytes:
        self._channel.send(b"frame")
        reply = self._channel.recv(16)
        if reply not in {b"ok", b"same"}:
            message = "系统共享已结束"
            raise CaptureError(message)
        if reply == b"same" and self._pixels is not None:
            return self._pixels
        length = size[0] * size[1] * 4
        pixels = cast("_LinuxOS", os).pread(fd, length, 0)
        if len(pixels) != length:
            message = "PipeWire 画面不完整"
            raise CaptureError(message)
        return pixels

    def close(self) -> None:
        """Interrupt pending reads before releasing the buffer and reaping the worker."""
        if self._channel.fileno() >= 0:
            with suppress(OSError):
                self._channel.shutdown(socket.SHUT_RDWR)
        with self._lock:
            with suppress(OSError):
                self._channel.close()
            fd, self._fd = self._fd, None
            proc, self._proc = self._proc, None
            self.control = False
            self.size = None
            self._pixels = None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        if proc is not None:
            reaper = threading.Thread(target=self._reap, args=(proc,), daemon=True)
            try:
                reaper.start()
            except RuntimeError:
                proc.kill()
                proc.wait()

    @staticmethod
    def _reap(proc: subprocess.Popen[bytes]) -> None:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class PortalCapture:
    """Read a connection-owned stream across media restarts."""

    backend = "pipewire"
    _accepted_backends = ("auto", backend)
    cursor_mode = cursor_applied_mode = "smart"
    cursor_visible = True  # The compositor embeds the cursor in the authorized stream.

    def __init__(self, session: _FrameSource, config: CaptureConfig) -> None:
        """Keep the requested output settings separate from the granted size."""
        self.session = session
        self.config = replace(config, backend=self.backend)
        self.cursor_state: dict[str, object]
        self.wake: Callable[[], None] | None = None
        self._open = False

    def open(self) -> None:
        """Require a ready stream before starting capture.

        Raises:
            CaptureError: The session has not delivered its first frame.

        """
        if not self.session.size or not self.session.poll():
            message = "等待系统共享授权"
            raise CaptureError(message)
        self._open = True

    def read(self) -> Frame:
        """Read BGRA pixels and scale only if the output size differs.

        Returns:
            A frame at the configured output size.

        Raises:
            CaptureError: Capture is closed or the stream has ended.

        """
        size = self.session.size
        if not self._open or not size:
            message = "系统共享未开启"
            raise CaptureError(message)
        width, height = size
        frame = Frame(self.session.frame(), width=width, height=height)
        target = self.config.width or width, self.config.height or height
        if target != (width, height):
            return Frame.from_av(frame.to_av().reformat(*target), native=True)
        return frame

    def reconfigure(self, width: int, height: int, fps: float, **options: object) -> Frame:
        """Apply new settings only if the first read succeeds.

        Returns:
            The first frame with the new settings.

        Raises:
            CaptureError: Settings exceed the shared area or the read failed.

        """
        size = self.session.size
        if (
            options.get("backend", "auto") not in self._accepted_backends
            or not size
            or not 0 < width <= size[0]
            or not 0 < height <= size[1]
            or fps <= 0
        ):
            message = "画面设置超出共享范围"
            raise CaptureError(message)
        previous = self.config
        self.config = replace(previous, width=width, height=height, fps=fps)
        try:
            return self.read()
        except Exception:
            self.config = previous
            raise

    def close(self) -> None:
        """Stop reading without releasing the signaling connection's grant."""
        self._open = False
