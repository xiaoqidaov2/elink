# Copyright (c) 2026 Elink contributors
"""Linux 音频采集（PipeWire）.

优先用 ``pw-cat``（PipeWire 官方命令行，延迟低、无需绑定库），没有时回退到
ffmpeg 的 ``pulse`` 输入设备。两条路径都输出 16bit 小端 PCM，所以上层拿到的
是同样的 ``Frame``。

选 ``pw-cat`` 而不是 ctypes 绑 libpipewire：PipeWire 的接口是面向回调的
异步 C API，用子进程拿 PCM 流反而更稳、更容易排障。
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Self

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import Frame
from backend.media.pipes import close_device_process, open_media_process
from backend.media.stream import MediaType
from backend.media.timebase import Timebase

if TYPE_CHECKING:
    from typing import IO

    from backend.media.pipes import MediaProcess

logger = get_logger(__name__)


class AudioCaptureError(ElinkError):
    """The PCM source could not be opened or stopped producing data."""

    code = ErrorCode.IO


def _read_pcm(stream: IO[bytes], size: int) -> bytes:
    data = stream.read(size)
    if len(data) == size:
        return data
    partial = bytearray(data)
    while data and len(partial) < size:
        data = stream.read(size - len(partial))
        partial.extend(data)
    if not data:
        message = "音频采集进程已退出"
        raise AudioCaptureError(message)
    return bytes(partial)


class PipeWireCapture:
    """按指定帧长采集交错的有符号 16 位 PCM."""

    backend = "pipewire"

    def __init__(
        self,
        sample_rate: int = 48_000,
        channels: int = 2,
        frame_ms: int = 20,
        target: str = "",
        timebase: Timebase | None = None,
    ) -> None:
        """Set the PCM frame size before starting the device.

        Raises:
            ValueError: One frame would not contain any complete samples.

        """
        if min(sample_rate, channels, frame_ms) < 1 or sample_rate * frame_ms // 1000 < 1:
            reason = "音频采集帧大小无效"
            raise ValueError(reason)
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_ms = frame_ms
        self.target = target
        self.timebase = timebase or Timebase.microseconds()
        self._proc: MediaProcess | None = None
        self._samples_read = 0

    @property
    def frame_bytes(self) -> int:
        """Number of interleaved PCM bytes in a complete capture frame."""
        return self.sample_rate * self.frame_ms // 1000 * self.channels * 2

    def _build_command(self) -> list[str]:
        if binary := shutil.which("pw-cat"):
            self.backend = "pw-cat"
            command = [
                binary,
                "--record",
                "--format",
                "s16",
                "--rate",
                str(self.sample_rate),
                "--channels",
                str(self.channels),
                "--raw",
            ]
            if self.target:
                command.extend(("--target", self.target))
            command.append("-")
            return command

        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            message = "既没有 pw-cat 也没有 ffmpeg，无法采集音频"
            raise AudioCaptureError(message)
        self.backend = "ffmpeg-pulse"
        return [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "pulse",
            "-i",
            self.target or "default",
            "-f",
            "s16le",
            "-ar",
            str(self.sample_rate),
            "-ac",
            str(self.channels),
            "pipe:1",
        ]

    def open(self) -> None:
        """Start a single capture process and reset its sample clock.

        Raises:
            AudioCaptureError: The selected device program could not start.

        """
        if self._proc is not None:
            return
        command = self._build_command()
        try:
            self._proc = open_media_process(command, mode="capture")
        except (OSError, ValueError) as exc:
            message = "启动音频采集失败"
            raise AudioCaptureError(message, detail=str(exc)) from exc
        self._samples_read = 0
        logger.info("音频采集就绪(%s): %dHz/%dch", self.backend, self.sample_rate, self.channels)

    def close(self) -> None:
        """Detach and reap the source exactly once."""
        proc, self._proc = self._proc, None
        if proc is not None:
            close_device_process(proc, capture=True)

    def read(self) -> Frame:
        """Read one complete PCM frame, including across short pipe reads.

        Returns:
            A frame timestamped at its first sample.

        Raises:
            AudioCaptureError: The device is not open or did not supply a full frame.

        """
        proc = self._proc
        if proc is None or proc.stdout is None:
            message = "采集器未打开"
            raise AudioCaptureError(message)
        size = self.frame_bytes
        try:
            data = _read_pcm(proc.stdout, size)
        except (OSError, ValueError) as exc:
            message = "读取音频采集进程失败"
            raise AudioCaptureError(message, detail=str(exc)) from exc
        samples = size // (self.channels * 2)
        pts = self.timebase.ticks(self._samples_read / self.sample_rate)
        self._samples_read += samples
        return Frame(
            data=data,
            timebase=self.timebase,
            pts=pts,
            media_type=MediaType.AUDIO,
            sample_rate=self.sample_rate,
            channels=self.channels,
            sample_format="s16",
            samples=samples,
        )

    def __enter__(self) -> Self:
        """Start recording for the duration of this context.

        Returns:
            This source ready to read PCM frames.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Stop recording on context exit."""
        self.close()


def create_capture(config: object = None) -> PipeWireCapture:
    """Build a source with the platform registry's optional PCM settings.

    Returns:
        The unopened source.

    Raises:
        ValueError: The rate or channel count is not an integer.

    """
    sample_rate: object = getattr(config, "sample_rate", 48_000)
    channels: object = getattr(config, "channels", 2)
    if type(sample_rate) is not int or type(channels) is not int:
        reason = "采样率和声道数必须是整数"
        raise ValueError(reason)
    return PipeWireCapture(sample_rate=sample_rate, channels=channels)
