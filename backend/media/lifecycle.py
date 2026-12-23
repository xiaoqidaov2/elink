# Copyright (c) 2026 Elink contributors
"""Resource ownership and worker handoff for media pipelines."""

from __future__ import annotations

import queue
import threading
import time
from abc import ABC, abstractmethod
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager
from typing import TYPE_CHECKING, Generic, TypedDict, TypeVar

from backend.event.events import PipelineStarted, PipelineStopped
from backend.logging.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping
    from typing import Protocol

    from backend.event.bus import EventBus
    from backend.event.events import Event
    from backend.media.stream import CodecId, StreamInfo

    class _RunStats(Protocol):
        wall_seconds: float

        def summary(self) -> str: ...


logger = get_logger(__name__)
_T = TypeVar("_T")
_Stats = TypeVar("_Stats", bound="_RunStats")


class PipelineOptions(TypedDict, total=False):
    """Optional output codec, queue capacity and event destination for a pipeline."""

    codec: CodecId
    queue_size: int
    bus: EventBus | None


class MediaPipeline(ABC, Generic[_Stats]):
    """Serialize runs and publish completion only after device cleanup."""

    stats: _Stats

    def __init__(self, stage: str, bus: EventBus | None) -> None:
        """Leave pre-start stop requests intact until the first run."""
        self.bus = bus
        self.stream: StreamInfo | None = None
        self._stage = stage
        self._label = {"audio": "音频", "video": "发送", "receive": "接收"}[stage]
        self._running = threading.Lock()
        self._started = False

    @abstractmethod
    def _reset_run(self) -> None:
        """Set up fresh queues, counters and worker signals for one run."""

    def _check_workers(self, *workers: threading.Thread | None) -> None:
        if any(worker is not None and worker.is_alive() for worker in workers):
            message = f"{self._label}管线的上一轮工作线程尚未退出"
            raise RuntimeError(message)

    @contextmanager
    def _run(self) -> Generator[float, None, None]:
        if not self._running.acquire(blocking=False):
            message = f"{self._label}管线正在运行"
            raise RuntimeError(message)
        try:
            if self._started:
                self._reset_run()
                self.stream = None
            self._started = True
            started_at = time.perf_counter()
            self._publish(PipelineStarted(stage=self._stage))
            reason = "failed"
            try:
                yield started_at
                reason = "completed"
            finally:
                self.stats.wall_seconds = time.perf_counter() - started_at
                logger.info("%s管线结束: %s", self._label, self.stats.summary())
                self._publish(PipelineStopped(stage=self._stage, reason=reason))
        finally:
            self._running.release()

    def _publish(self, event: Event) -> None:
        if self.bus is not None:
            self.bus.publish(event)


@contextmanager
def media_resources() -> Generator[ExitStack, None, None]:
    """Close all resources in reverse order without replacing a processing error.

    Yields:
        A stack of cleanup callbacks, registered before opening each device.

    """
    resources = ExitStack()
    try:
        yield resources
    except BaseException as failure:
        try:
            resources.close()
        except Exception as cleanup:
            failure.add_note(f"媒体清理失败: {cleanup!r}")
            logger.exception("媒体清理失败，保留原始异常")
        raise
    else:
        resources.close()


def codec_diagnostics(codec: object, error: BaseException | None = None) -> Mapping[str, object]:
    """Collect a codec snapshot before cleanup, also attaching it to a failure.

    Returns:
        Available details, or an empty mapping for codecs without diagnostics.

    """
    try:
        inspect_codec: Callable[[], Mapping[str, object]] | None = getattr(
            codec,
            "diagnostics",
            None,
        )
        if inspect_codec is None:
            return {}
        details = inspect_codec()
    except Exception as diagnostic_error:
        if error is None:
            raise
        error.add_note(f"采集编解码诊断失败: {diagnostic_error!r}")
        return {}
    if error is not None:
        vars(error)["process_diagnostics"] = details
    return details


class PendingUpdate(Generic[_T]):
    """Hand one change to an owning worker without racing its shutdown."""

    def __init__(self) -> None:
        """Accept requests until the worker closes the slot."""
        self._lock = threading.Lock()
        self._pending: tuple[_T, Future[None]] | None = None
        self._closed = False

    def submit(self, value: _T) -> Future[None]:
        """Queue a change for the next frame.

        Returns:
            The change's completion, already cancelled if the worker has stopped.

        Raises:
            queue.Full: An earlier change is still waiting.

        """
        future: Future[None] = Future()
        with self._lock:
            if not self._closed:
                if self._pending is not None and not self._pending[1].cancelled():
                    raise queue.Full
                self._pending = value, future
                return future
        future.cancel()
        return future

    def take(self) -> tuple[_T, Future[None]] | None:
        """Claim the waiting change unless its caller cancelled it.

        Returns:
            A value and running future, or None if there is no work.

        """
        with self._lock:
            pending, self._pending = self._pending, None
            if pending is not None and pending[1].set_running_or_notify_cancel():
                return pending
            return None

    @property
    def waiting(self) -> bool:
        """Indicate whether the worker needs to look for a recovery point."""
        with self._lock:
            return self._pending is not None and not self._pending[1].cancelled()

    def close(self) -> None:
        """Reject new work and cancel unclaimed work outside the lock."""
        with self._lock:
            self._closed = True
            pending, self._pending = self._pending, None
        if pending is not None:
            pending[1].cancel()

    def reopen(self) -> None:
        """Accept new work when the same device is opened again."""
        with self._lock:
            self._closed = False
