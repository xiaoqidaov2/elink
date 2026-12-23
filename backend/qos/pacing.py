# Copyright (c) 2026 Elink contributors
"""Bounded RTP pacing; feedback and audio bypass video debt."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
from contextlib import suppress
from importlib import import_module
from operator import attrgetter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from asyncio.trsock import TransportSocket
    from collections.abc import Awaitable, Callable, Mapping
    from typing import Literal, Protocol, TypeGuard

    from aioice.ice import StunProtocol
    from aiortc import RTCIceTransport, RTCPeerConnection, RTCRtpSender

    _SendRtp = Callable[[bytes], Awaitable[None]]
    # RtpPacer.send accepts the flag both positionally and by name.
    _Retransmit = bool

    class _VideoMetrics(Protocol):
        def record(
            self,
            stage: str | None = None,
            pts: int | None = None,
            *,
            counts: dict[str, int] | None = None,
            **timings: float,
        ) -> None: ...

    class _ReadbackSource(Protocol):
        arrived: threading.Event
        gpu: bool
        failed: threading.Event

        @property
        def timings(self) -> Mapping[str, float]: ...

    # Only WGC supplies an arrival event. Specialize the existing capability
    # check for type checkers without wrapping it on the capture thread.
    def _has_arrival_event(
        source: object,
        name: Literal["arrived"],
        /,
    ) -> TypeGuard[_ReadbackSource]:
        return hasattr(source, name)

else:
    _has_arrival_event = hasattr


_READBACK_WINDOW_S = 3
_READBACK_MIN_SAMPLES = 30
_ACTIVE_WINDOW_S = 0.35
_INPUT_WINDOW_S = 0.5
_IDLE_WINDOW_S = 2
_BATCH_THRESHOLD_BPS = 10_000_000
_RTP_HEADER_BYTES = 12
_PRIMARY_PACKET = False

# aiortc exposes SSRCs and the ICE socket list only through these private fields.
_ice_protocols: Callable[[RTCIceTransport], list[StunProtocol]] = attrgetter(
    "_connection._protocols",
)
_audio_ssrc: Callable[[RTCRtpSender], int] = attrgetter("_ssrc")
_RTX_SSRC = "_rtx_ssrc"
_rtx_ssrc: Callable[[RTCRtpSender], int] = attrgetter(_RTX_SSRC)
_SEND_RTP = "_send_rtp"
_PACER = "_elink_pacer"


def wait_until(deadline: float) -> None:
    """Sleep until the performance counter reaches the deadline in seconds."""
    while (remaining := deadline - time.perf_counter()) > 0:
        time.sleep(remaining)


class FrameClock:
    """Schedule capture on a fixed phase even when a frame overruns."""

    def __init__(self, fps: float) -> None:
        """Start the clock on the first wait at the requested frame rate."""
        self.period = 1 / fps
        self.deadline: float | None = None

    def wait(self) -> tuple[int, float]:
        """Wait for the next slot without shifting the clock's phase.

        Returns:
            The number of skipped slots and lateness in milliseconds.

        """
        if self.deadline is None:
            self.deadline = time.perf_counter()
        wait_until(self.deadline)
        now = time.perf_counter()
        late = max(0, now - self.deadline)
        missed = int(late / self.period)
        self.deadline += (missed + 1) * self.period
        if self.deadline <= now:
            self.deadline += self.period
            missed += 1
        return missed, late * 1000


class CaptureActivity:
    """Only slow a source which can distinguish new desktop frames from repeats."""

    def __init__(self) -> None:
        """Start with active input and an empty readback sample window."""
        self.event = threading.Event()
        self.last_input = self.last_change = time.perf_counter()
        self.fps: float | None = None
        self._readback_rate = 30
        self._readback_start: float | None = None
        self._readback_samples: list[float] = []

    def _readback_budget(self, now: float, source: object) -> int | None:
        if not _has_arrival_event(source, "arrived") or (source.gpu and not source.failed.is_set()):
            self._readback_start = None
            self._readback_rate = 30
            self._readback_samples.clear()
            return None
        if self._readback_start is None:
            self._readback_start = now
        cost = source.timings.get("wgc_readback_ms")
        if cost is not None:
            self._readback_samples.append(cost)
        if now - self._readback_start >= _READBACK_WINDOW_S:
            samples = self._readback_samples
            self._readback_start = now
            if len(samples) >= _READBACK_MIN_SAMPLES:
                samples.sort()
                p95 = samples[int(0.95 * (len(samples) - 1))]
                # Keep readback below one fifth of the period, leaving room for
                # color conversion, encoding, and control messages on slow hosts.
                target = max(15, int(200 / max(1, p95)))
                self._readback_rate = min(self._readback_rate + 5, target)
            samples.clear()
        return self._readback_rate

    def wake(self) -> None:
        """Record input and wake an idle capture loop."""
        self.last_input = time.perf_counter()
        self.event.set()

    def demand(self, budget: float, now: float, *, changes: bool | None, notified: bool) -> float:
        """Limit capture FPS according to recent input and desktop changes.

        Returns:
            The requested frame rate, capped by the capture budget.

        """
        if changes is not False:
            self.last_change = now
        if now - self.last_change < _ACTIVE_WINDOW_S:
            rate = budget
        elif now - self.last_input < _INPUT_WINDOW_S:
            rate = 60
        elif now - self.last_change < _IDLE_WINDOW_S or not notified:
            rate = 24
        else:
            rate = 4
        self.fps = min(budget, rate)
        return self.fps

    def wait(self, clock: FrameClock, source: object) -> tuple[int, float]:
        """Apply the source budget for one clock tick.

        Returns:
            The number of skipped slots and lateness in milliseconds.

        """
        notify: threading.Event | None = getattr(source, "arrived", None)
        changes = not getattr(source, "reused", False)
        budget = 1 / clock.period
        now = time.perf_counter()
        limit = self._readback_budget(now, source)
        if limit is not None:
            budget = min(budget, limit)
        rate = self.demand(budget, now, changes=changes, notified=notify is not None)
        if rate < budget:
            event = notify if notify is not None else self.event
            if not self.event.is_set():
                event.wait(1 / rate)
            clock.deadline = None
        if (
            not changes
            and time.perf_counter() - self.last_input > _INPUT_WINDOW_S
            and notify is not None
        ):
            self.fps = min(rate, 5)
        self.event.clear()
        period = clock.period
        try:
            clock.period = 1 / budget
            return clock.wait()
        finally:
            clock.period = period


class RtpPacer:
    """Pace video packets against a shared average and peak bitrate budget."""

    def __init__(self, bitrate: int, fps: float, metrics: _VideoMetrics | None = None) -> None:
        """Set the initial budget with no outstanding packet debt."""
        self.update(bitrate, fps)
        self.metrics = metrics
        self._origin: int | None = None
        self._packets = self._bytes = self._sleeps = 0
        self._budget = self._late = 0.0
        self.due = self.peak_due = 0.0
        self.lock = asyncio.Lock()
        self.retransmit_lock = asyncio.Lock()
        self._frame_wait = self._peak_wait = 0.0

    def take_wait_ms(self) -> float:
        """Read and reset the peak transport wait.

        Returns:
            Milliseconds blocked on transport, excluding pacing and scheduler delay.

        """
        peak, self._peak_wait = self._peak_wait, 0.0
        return peak * 1000

    def update(self, bitrate: int, fps: float) -> None:
        """Adjust the rate in bits per second without discarding outstanding debt."""
        self.rate = max(1, bitrate) * 1.08
        self.credit = max(0.008, min(2 / fps, 0.032))
        # Group sub-millisecond deadlines inside the existing peak credit.
        self.quantum = (
            min(0.0008, 3 * 1200 * 8 / self.rate) if bitrate >= _BATCH_THRESHOLD_BPS else 0
        )

    async def send(
        self,
        data: bytes,
        send: _SendRtp,
        retransmit: _Retransmit = _PRIMARY_PACKET,
    ) -> None:
        """Send a paced RTP packet and account for retransmissions separately."""
        async with self.retransmit_lock if retransmit else self.lock:
            now = time.perf_counter()
            marker = bool(data[1] & 0x80)
            self.due = max(self.due, now - self.credit) + len(data) * 8 / self.rate
            self.peak_due = max(self.peak_due, now - 0.004 + self.quantum) + len(data) * 8 / (
                self.rate * 1.25
            )
            due = max(self.due, self.peak_due)
            # Always settle the whole frame's debt. Never shift subsequent deadlines
            # by the scheduler's overshoot or batch across a retransmission.
            if due > now + (0 if marker or retransmit else self.quantum):
                await asyncio.to_thread(wait_until, due)
                if not retransmit:
                    self._sleeps += 1
                    self._budget += due - now
                    self._late += max(0, time.perf_counter() - due)
            await send(data)
            if retransmit:
                if self.metrics:
                    self.metrics.record(counts={"rtx_packets": 1, "rtx_bytes": len(data)})
                return

            self._packets += 1
            self._bytes += len(data)
            self._frame_wait += time.perf_counter() - now
            # Budgeted pacing isn't transport congestion. Keep scheduler delay separate.
            blocked = max(0.0, self._frame_wait - self._budget - self._late)
            self._peak_wait = max(self._peak_wait, blocked)
            if marker:
                self._finish_frame(data, blocked)

    def _finish_frame(self, data: bytes, blocked: float) -> None:
        packets, size, sleeps = self._packets, self._bytes, self._sleeps
        budget, late, elapsed = self._budget, self._late, self._frame_wait
        self._packets = self._bytes = self._sleeps = 0
        self._budget = self._late = self._frame_wait = 0.0
        if not self.metrics:
            return
        stamp: int = struct.unpack_from("!I", data, 4)[0]
        if self._origin is None:
            self._origin = stamp
        self.metrics.record(
            "sent",
            (stamp - self._origin) & 0xFFFFFFFF,
            counts={"rtp_packets": packets, "rtp_bytes": size, "pacer_sleeps": sleeps},
            packets_per_frame=packets,
            pace_budget_ms=budget * 1000,
            pace_late_ms=late * 1000,
            send_blocked_ms=blocked * 1000,
            send_ms=elapsed * 1000,
        )


def _mark_socket(sock: TransportSocket) -> bool:
    if sock.family == socket.AF_INET:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 34 << 2)
    elif sock.family == socket.AF_INET6:
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_TCLASS, 34 << 2)
    else:
        return False
    return True


def mark_rtc_sockets(pc: RTCPeerConnection) -> int:
    """Mark available ICE sockets with AF41.

    Returns:
        The number of sockets successfully marked.

    """
    updated = 0
    try:
        sctp = pc.sctp
        if sctp is None:
            return updated
        protocols = tuple(_ice_protocols(sctp.transport.transport))
    except AttributeError:
        return updated
    for protocol in protocols:
        with suppress(OSError, AttributeError, ValueError):
            updated += _mark_socket(protocol.transport.get_extra_info("socket"))
    return updated


def install_rtp_pacer(
    pc: RTCPeerConnection,
    bitrate: int,
    fps: float,
    metrics: _VideoMetrics | None = None,
) -> None:
    """Install or update one pacer per transport, bypassing audio and RTCP."""
    # Capture clocks can be used without loading the WebRTC stack.
    is_rtcp: Callable[[bytes], bool] = import_module("aiortc.rtp").is_rtcp
    transceivers = pc.getTransceivers()
    audio = {_audio_ssrc(t.sender) for t in transceivers if t.kind == "audio"}
    retransmit = {
        _rtx_ssrc(t.sender)
        for t in transceivers
        if t.kind == "video" and hasattr(t.sender, _RTX_SSRC)
    }
    for transport in {t.sender.transport for t in transceivers}:
        existing: RtpPacer | None = getattr(transport, _PACER, None)
        if existing is not None:
            existing.update(bitrate, fps)
            continue
        original: _SendRtp = getattr(transport, _SEND_RTP)
        state = RtpPacer(bitrate, fps, metrics)

        async def paced(data: bytes, send: _SendRtp = original, budget: RtpPacer = state) -> None:
            ssrc: int | None = (
                struct.unpack_from("!I", data, 8)[0] if len(data) >= _RTP_HEADER_BYTES else None
            )
            if not is_rtcp(data) and ssrc not in audio:
                return await budget.send(data, send, ssrc in retransmit)
            return await send(data)

        setattr(transport, _SEND_RTP, paced)
        setattr(transport, _PACER, state)
