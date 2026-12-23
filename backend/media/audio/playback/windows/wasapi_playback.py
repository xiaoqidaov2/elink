# Copyright (c) 2026 Elink contributors
"""Persistent low latency output with a bounded callback buffer."""

from __future__ import annotations

import threading
from collections import deque
from importlib import import_module
from typing import TYPE_CHECKING

import numpy as np

from backend.media.frame import contiguous
from backend.media.lifecycle import media_resources

if TYPE_CHECKING:
    from typing import Protocol

    from numpy.typing import NDArray

    from backend.media.frame import Frame

    _Samples = NDArray[np.float32]

    class _OutputStream(Protocol):
        def start(self) -> object: ...
        def stop(self) -> object: ...
        def close(self) -> object: ...


class WasapiPlayback:
    """Play interleaved samples on a single persistent PortAudio stream."""

    backend = "portaudio"

    def __init__(self, sample_rate: int = 48000, channels: int = 2, **_: object) -> None:
        """Keep at most four complete buffers plus the current partial buffer."""
        self.sample_rate, self.channels = sample_rate, channels
        self.muted = False
        self.volume = 1.0
        self._stream: _OutputStream | None = None
        self._queue: deque[_Samples] = deque(maxlen=4)
        self._pending: _Samples | None = None
        self._lock = threading.Lock()

    def open(self) -> None:
        """Acquire the output device lazily and undo partial startup on failure."""
        if self._stream is not None:
            return
        stream: _OutputStream = import_module("sounddevice").OutputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="float32",
            latency="low",
            callback=self._callback,
        )
        with media_resources() as resources:
            resources.callback(stream.close)
            stream.start()
            resources.pop_all()
        self._stream = stream

    def write(self, frame: Frame) -> bool:
        """Convert signed 16-bit interleaved PCM to unit amplitude.

        Returns:
            True after queuing a frame.

        """
        pcm = np.frombuffer(contiguous(frame.data), dtype="<i2").reshape(-1, frame.channels)
        pixels = pcm.astype(np.float32)
        pixels *= 1 / 32768
        self.write_samples(pixels)
        return True

    def write_samples(self, pixels: _Samples) -> None:
        """Queue floating-point samples without modifying the caller's buffer."""
        if len(pixels):
            with self._lock:
                self._queue.append(pixels)

    def _callback(self, output: _Samples, frames: int, _time_info: object, _status: object) -> None:
        volume = 0 if self.muted else self.volume
        if not volume:
            output.fill(0)
        at = self._consume_samples(output, frames, volume)
        if volume and at < frames:
            output[at:].fill(0)

    def _consume_samples(self, output: _Samples, frames: int, volume: float) -> int:
        at = 0
        with self._lock:
            while at < frames:
                pending = self._pending
                if pending is None:
                    if not self._queue:
                        break
                    pending = self._queue.popleft()
                count = min(frames - at, len(pending))
                if volume == 1:
                    output[at : at + count] = pending[:count]
                elif volume:
                    np.multiply(pending[:count], volume, out=output[at : at + count])
                self._pending = pending[count:] if count < len(pending) else None
                at += count
        return at

    def close(self) -> None:
        """Release the device and discard queued audio even if stopping fails."""
        stream, self._stream = self._stream, None
        with media_resources() as resources:
            resources.callback(self._discard_samples)
            if stream is not None:
                resources.callback(stream.close)
                stream.stop()

    def _discard_samples(self) -> None:
        with self._lock:
            self._queue.clear()
            self._pending = None
