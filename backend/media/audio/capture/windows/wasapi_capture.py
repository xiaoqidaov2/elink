# Copyright (c) 2026 Elink contributors
"""WASAPI system sound loopback, owned by the audio worker thread."""

from __future__ import annotations

import ctypes
import os
from contextlib import ExitStack
from importlib import import_module
from typing import TYPE_CHECKING

import numpy as np

from backend.media.frame import Frame
from backend.media.lifecycle import media_resources
from backend.media.stream import MediaType
from backend.media.timebase import Timebase

_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106: this thread already owns another apartment.

if TYPE_CHECKING:
    from contextlib import AbstractContextManager
    from typing import Protocol

    from numpy.typing import NDArray

    class _Recorder(Protocol):
        def record(self, *, numframes: int) -> NDArray[np.float32]: ...

    class _Microphone(Protocol):
        def recorder(
            self,
            *,
            samplerate: int,
            channels: int,
            blocksize: int,
        ) -> AbstractContextManager[_Recorder]: ...

    class _Speaker(Protocol):
        @property
        def id(self) -> str: ...


class WasapiCapture:
    """Capture system audio from the current speaker's loopback device."""

    backend = "wasapi-loopback"

    def __init__(
        self,
        sample_rate: int = 48000,
        channels: int = 2,
        frame_ms: float = 20,
        timebase: Timebase | None = None,
    ) -> None:
        """Initialize the sample clock without acquiring a device."""
        self.sample_rate, self.channels = sample_rate, channels
        self.samples = round(sample_rate * frame_ms / 1000)
        self._sample_clock = Timebase(1, sample_rate)
        self.timebase = timebase or self._sample_clock
        self._recorder: _Recorder | None = None
        self._samples = 0
        self._resources = ExitStack()

    def open(self) -> None:
        """Acquire COM and loopback resources on the capture thread.

        Raises:
            RuntimeError: COM could not start or no default playback device is available.

        """
        if self._recorder is not None:
            return
        # SoundCard initializes COM on first import and rejects S_FALSE. Acquire our
        # own balanced reference afterwards, including on workers reusing the module.
        sc = import_module("soundcard")
        with media_resources() as resources:
            if os.name == "nt":
                ole32 = ctypes.windll.ole32
                status = ole32.CoInitializeEx(None, 0)
                if status in {0, 1}:
                    resources.callback(ole32.CoUninitialize)
                elif status != _RPC_E_CHANGED_MODE:
                    message = f"无法初始化系统音频 COM: {status:#x}"
                    raise RuntimeError(message)
            speaker: _Speaker | None = sc.default_speaker()
            if speaker is None:
                message = "没有可用的系统播放设备"
                raise RuntimeError(message)
            microphone: _Microphone = sc.get_microphone(speaker.id, include_loopback=True)
            recorder = microphone.recorder(
                samplerate=self.sample_rate,
                channels=self.channels,
                blocksize=self.samples,
            )
            self._recorder = resources.enter_context(recorder)
            self._resources = resources.pop_all()
            self._samples = 0

    def read(self) -> Frame:
        """Read one block from the loopback device.

        Returns:
            A signed 16-bit PCM frame with a sample-based timestamp.

        Raises:
            RuntimeError: The device has not been opened.

        """
        if self._recorder is None:
            message = "系统音频采集未启动"
            raise RuntimeError(message)
        samples = self._recorder.record(numframes=self.samples)
        clipped = np.clip(samples, -1, 1)
        clipped *= 32767
        pixels = clipped.astype("<i2", order="C")
        frame = Frame(
            data=pixels.data.cast("B"),
            media_type=MediaType.AUDIO,
            sample_rate=self.sample_rate,
            channels=self.channels,
            samples=len(pixels),
            sample_format="s16",
            pts=self._sample_clock.rescale(self._samples, self.timebase),
            timebase=self.timebase,
        )
        self._samples += len(pixels)
        return frame

    def close(self) -> None:
        """Exit the recorder before releasing the thread's COM reference."""
        self._recorder = None
        self._resources.close()
