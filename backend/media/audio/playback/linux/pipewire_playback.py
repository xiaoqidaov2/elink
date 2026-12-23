# Copyright (c) 2026 Elink contributors
"""Linux 音频播放（PipeWire）.

``pw-cat --playback`` 收 PCM 流；写入时靠管道背压自然限速：管道满时
``write`` 会阻塞，播放线程因此不会把队列撑爆（音频不丢帧的落点）。
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Self

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.pipes import close_device_process, open_media_process, write_all

if TYPE_CHECKING:
    from backend.media.frame import Frame
    from backend.media.pipes import MediaProcess

logger = get_logger(__name__)


class AudioPlaybackError(ElinkError):
    """The playback process or input format is unusable."""

    code = ErrorCode.IO


class PipeWirePlayback:
    """Stream interleaved signed 16-bit PCM to a Linux output device."""

    backend = "pipewire"

    def __init__(
        self,
        sample_rate: int = 48_000,
        channels: int = 2,
        target: str = "",
    ) -> None:
        """Set the output sample format and device."""
        self.sample_rate = sample_rate
        self.channels = channels
        self.target = target
        self._proc: MediaProcess | None = None

    def _build_command(self) -> list[str]:
        if binary := shutil.which("pw-cat"):
            self.backend = "pw-cat"
            command = [
                binary,
                "--playback",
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
            message = "既没有 pw-cat 也没有 ffmpeg，无法播放音频"
            raise AudioPlaybackError(message)
        self.backend = "ffmpeg-pulse"
        return [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-f",
            "s16le",
            "-ar",
            str(self.sample_rate),
            "-ac",
            str(self.channels),
            "-i",
            "pipe:0",
            "-f",
            "pulse",
            self.target or "default",
        ]

    def open(self) -> None:
        """Start the playback process once.

        Raises:
            AudioPlaybackError: The playback program could not start.

        """
        if self._proc is not None:
            return
        command = self._build_command()
        try:
            self._proc = open_media_process(command, mode="playback")
        except (OSError, ValueError) as exc:
            message = "启动音频播放失败"
            raise AudioPlaybackError(message, detail=str(exc)) from exc
        logger.info("音频播放就绪(%s): %dHz/%dch", self.backend, self.sample_rate, self.channels)

    def close(self) -> None:
        """Send EOF and wait for queued samples to drain before forcing shutdown."""
        proc, self._proc = self._proc, None
        if proc is not None:
            close_device_process(proc, capture=False)

    def write(self, frame: Frame) -> None:
        """Send every byte of one PCM frame.

        Raises:
            AudioPlaybackError: The format or output pipe is unusable.

        """
        proc = self._proc
        if proc is None or proc.stdin is None:
            message = "播放器未打开"
            raise AudioPlaybackError(message)
        if (frame.sample_format or "s16") != "s16":
            message = "播放器只接受 s16 PCM"
            raise AudioPlaybackError(message)
        try:
            write_all(proc.stdin, frame.data)
        except (OSError, ValueError) as exc:
            message = "写入播放进程失败"
            raise AudioPlaybackError(message, detail=str(exc)) from exc

    def __enter__(self) -> Self:
        """Start playback for the duration of this context.

        Returns:
            This device ready to accept PCM frames.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Drain the output on context exit."""
        self.close()
