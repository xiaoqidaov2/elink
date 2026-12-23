# Copyright (c) 2026 Elink contributors
"""Unbuffered media pipes, reader ownership and bounded process shutdown."""

from __future__ import annotations

import shutil
import subprocess
import threading
from contextlib import suppress
from typing import TYPE_CHECKING, Literal, Protocol, TypeAlias

from backend.errors.codec import CodecOpenError
from backend.logging.logger import get_logger
from backend.media.frame import PixelFormat, contiguous
from backend.media.lifecycle import media_resources

if TYPE_CHECKING:
    from collections import deque
    from collections.abc import Callable
    from typing import IO

    from backend.media.frame import Frame

logger = get_logger(__name__)
READ_CHUNK = 64 * 1024
MediaProcess: TypeAlias = subprocess.Popen[bytes]


class _ByteSink(Protocol):
    def write(self, chunk: memoryview, /) -> int | None: ...


def write_all(sink: _ByteSink, data: bytes | bytearray | memoryview) -> None:
    """Write the entire buffer, retrying partial writes.

    无缓冲管道（``Popen(bufsize=0)`` 的 stdin）上的 ``write`` 可能只写一部分，
    忽略返回值会静默丢字节，表现为「码流损坏 / TS 被截断」。

    Raises:
        OSError: 管道未能继续写入。

    """
    data = contiguous(data)
    view = data if isinstance(data, memoryview) else memoryview(data)
    while view:
        written = sink.write(view)
        if written is None or not 0 < written <= len(view):
            message = "管道返回的写入长度无效"
            raise OSError(message)
        if written == len(view):
            return
        view = view[written:]


def _write_rows(sink: _ByteSink, data: memoryview, stride: int, width: int, height: int) -> None:
    if stride < width or len(data) < (height - 1) * stride + width:
        message = "原始视频帧像素不完整"
        raise ValueError(message)
    if stride == width:
        size = width * height
        write_all(sink, data if len(data) == size else data[:size])
        return
    for start in range(0, height * stride, stride):
        write_all(sink, data[start : start + width])


def write_video_frame(sink: _ByteSink, frame: Frame) -> None:
    """Write visible CPU pixels from each plane, rejecting incomplete rows."""
    layout = frame.pixel_format or PixelFormat.BGRA
    if layout is not PixelFormat.YUV420P and layout is not PixelFormat.NV12:
        visible = frame.width * int(layout.bytes_per_pixel)
        raw = frame.cpu_buffer()
        view = raw if isinstance(raw, memoryview) else memoryview(raw)
        _write_rows(sink, view, frame.linesize, visible, frame.height)
    else:
        _write_yuv420(sink, frame, layout)


def _write_yuv420(sink: _ByteSink, frame: Frame, layout: PixelFormat) -> None:
    if frame.owner is not None:
        for index, plane in enumerate(frame.video_image().planes):
            # NV12's chroma plane stores one interleaved U,V pair per sample.
            width = plane.width * (2 if index and layout is PixelFormat.NV12 else 1)
            _write_rows(sink, memoryview(plane), plane.line_size, width, plane.height)
    else:
        data = frame.cpu_buffer()
        if frame.linesize != frame.width or len(data) != frame.expected_size:
            message = "原始视频帧像素不完整"
            raise ValueError(message)
        write_all(sink, data)


def run_media_query(command: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    """Collect command output including stderr from tools that list devices there.

    Returns:
        Both decoded streams and the status code, including probe-specific nonzero exits.

    Raises:
        OSError: The process failed to start or finish in time.

    """
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.SubprocessError as exc:
        raise OSError(str(exc)) from exc


def query_device(command: str, *args: str, timeout: float, stderr: bool = False) -> str:
    """Run a local device listing with a resolved executable and a bounded wait.

    Returns:
        The requested stream, or empty text when the utility is unavailable.

    """
    executable = shutil.which(command)
    if not executable:
        return ""
    try:
        result = run_media_query([executable, *args], timeout=timeout)
    except OSError:
        logger.debug("%s 设备枚举失败", command, exc_info=True)
        return ""
    return result.stderr if stderr else result.stdout


def open_media_process(
    command: list[str],
    *,
    mode: Literal["capture", "playback", "codec"],
) -> MediaProcess:
    """Open only the pipes consumed by this device or codec.

    Returns:
        An unbuffered child; the caller owns its lifetime and all open pipes.

    """
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL if mode == "capture" else subprocess.PIPE,
        stdout=subprocess.DEVNULL if mode == "playback" else subprocess.PIPE,
        stderr=subprocess.PIPE if mode == "codec" else subprocess.DEVNULL,
        bufsize=0,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def check_codec_readers(*readers: threading.Thread | None) -> None:
    """Prevent old workers from writing into a reopened codec's queues.

    Raises:
        CodecOpenError: A reader is still processing output after bounded shutdown.

    """
    if any(reader is not None and reader.is_alive() for reader in readers):
        message = "上一轮编解码读取线程尚未退出"
        raise CodecOpenError(message)


def codec_readers(
    proc: MediaProcess,
    name: str,
    read: Callable[[IO[bytes]], None],
    tail: deque[str],
) -> tuple[threading.Thread, threading.Thread]:
    """Prepare both readers before starting either, so startup failure can reap both.

    Returns:
        Unstarted stdout and stderr readers bound to this child's own handles.

    """

    def read_errors(stderr: IO[bytes]) -> None:
        for raw in iter(stderr.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                tail.append(line)

    return (
        threading.Thread(target=read, args=(proc.stdout,), name=f"{name}out", daemon=True),
        threading.Thread(target=read_errors, args=(proc.stderr,), name=f"{name}err", daemon=True),
    )


def close_input(proc: MediaProcess | subprocess.Popen[str]) -> None:
    """Deliver EOF once, including after an early child exit."""
    if proc.stdin is not None and not proc.stdin.closed:
        with suppress(OSError):
            proc.stdin.close()


def close_device_process(
    proc: MediaProcess | subprocess.Popen[str],
    *,
    capture: bool,
    timeout: float = 3,
    readers: tuple[threading.Thread | None, ...] = (),
    join_timeout: float = 1,
) -> None:
    """Send EOF or terminate capture, reap the child, then join readers before closing pipes."""
    with media_resources() as resources:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                resources.callback(stream.close)
        for worker in readers:
            if (
                worker is not None
                and worker.ident is not None
                and worker is not threading.current_thread()
            ):
                resources.callback(worker.join, timeout=join_timeout)
        close_input(proc)
        try:
            if capture:
                proc.terminate()
            proc.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, OSError):
            with suppress(ProcessLookupError):
                proc.kill()
            proc.wait(timeout=timeout)
