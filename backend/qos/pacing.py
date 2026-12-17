"""Bounded RTP pacing; feedback and audio bypass video debt."""

import asyncio
import socket
import struct
import threading
import time


def wait_until(deadline):
    while (remaining := deadline - time.perf_counter()) > 0:
        time.sleep(remaining)


class FrameClock:
    def __init__(self, fps):
        self.period = 1 / fps
        self.deadline = None

    def wait(self):
        now = time.perf_counter()
        if self.deadline is None:
            self.deadline = now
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

    def __init__(self):
        self.event = threading.Event()
        self.last_input = self.last_change = time.perf_counter()
        self.fps = None
        self._readback_rate = 30
        self._readback_start = None
        self._readback_samples = []

    def _readback_budget(self, now, source):
        if not hasattr(source, "arrived") or (source.gpu and not source.failed.is_set()):
            self._readback_start = None
            self._readback_rate = 30
            self._readback_samples.clear()
            return None
        if self._readback_start is None:
            self._readback_start = now
        cost = source.timings.get("wgc_readback_ms")
        if cost is not None:
            self._readback_samples.append(cost)
        if now - self._readback_start >= 3:
            samples, self._readback_samples = self._readback_samples, []
            self._readback_start = now
            if len(samples) >= 30:
                p95 = sorted(samples)[int(0.95 * (len(samples) - 1))]
                # Keep readback below one fifth of the period, leaving room for
                # color conversion, encoding, and control messages on slow hosts.
                target = max(15, int(200 / max(1, p95)))
                self._readback_rate = min(self._readback_rate + 5, target)
        return self._readback_rate

    def wake(self):
        self.last_input = time.perf_counter()
        self.event.set()

    def demand(self, budget, now, *, changes, notified):
        if changes is not False:
            self.last_change = now
        if now - self.last_change < 0.35:
            rate = budget
        elif now - self.last_input < 0.5:
            rate = 60
        elif now - self.last_change < 2 or not notified:
            rate = 24
        else:
            rate = 4
        self.fps = min(budget, rate)
        return self.fps

    def wait(self, clock, source):
        notify = getattr(source, "arrived", None)
        changes = not getattr(source, "reused", False)
        budget = 1 / clock.period
        limit = self._readback_budget(time.perf_counter(), source)
        if limit is not None:
            budget = min(budget, limit)
        rate = self.demand(
            budget, time.perf_counter(), changes=changes, notified=notify is not None
        )
        if rate < budget:
            event = notify if notify is not None else self.event
            if not self.event.is_set():
                event.wait(1 / rate)
            clock.deadline = None
        if not changes and time.perf_counter() - self.last_input > 0.5 and notify is not None:
            self.fps = min(rate, 5)
        self.event.clear()
        period = clock.period
        try:
            clock.period = 1 / budget
            return clock.wait()
        finally:
            clock.period = period


class RtpPacer:
    def __init__(self, bitrate, fps, metrics=None):
        self.update(bitrate, fps)
        self.metrics = metrics
        self._origin = None
        self._packets = self._bytes = self._sleeps = 0
        self._budget = self._late = 0.0
        self.due = self.peak_due = 0.0
        self.lock = asyncio.Lock()
        self.retransmit_lock = asyncio.Lock()
        self._frame_wait = self._peak_wait = 0.0

    def take_wait_ms(self):
        peak, self._peak_wait = self._peak_wait, 0.0
        return peak * 1000

    def update(self, bitrate, fps):
        self.rate = max(1, bitrate) * 1.08
        self.credit = max(0.008, min(2 / fps, 0.032))
        # Group sub-millisecond deadlines inside the existing peak credit.
        self.quantum = min(0.0008, 3 * 1200 * 8 / self.rate) if bitrate >= 10000000 else 0

    async def send(self, data, send, retransmit=False):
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
            else:
                self._packets += 1
                self._bytes += len(data)
                self._frame_wait += time.perf_counter() - now
                # Budgeted pacing isn't transport congestion. Keep scheduler delay separate.
                blocked = max(0.0, self._frame_wait - self._budget - self._late)
                self._peak_wait = max(self._peak_wait, blocked)
                if marker:
                    if self.metrics:
                        stamp = struct.unpack_from("!I", data, 4)[0]
                        if self._origin is None:
                            self._origin = stamp
                        self.metrics.record(
                            "sent",
                            (stamp - self._origin) & 0xFFFFFFFF,
                            counts={
                                "rtp_packets": self._packets,
                                "rtp_bytes": self._bytes,
                                "pacer_sleeps": self._sleeps,
                            },
                            packets_per_frame=self._packets,
                            pace_budget_ms=self._budget * 1000,
                            pace_late_ms=self._late * 1000,
                            send_blocked_ms=blocked * 1000,
                            send_ms=self._frame_wait * 1000,
                        )
                    self._packets = self._bytes = self._sleeps = 0
                    self._budget = self._late = 0.0
                    self._frame_wait = 0.0


def mark_rtc_sockets(pc):
    updated = 0
    try:
        protocols = tuple(pc.sctp.transport.transport._connection._protocols)
    except AttributeError:
        return updated
    for protocol in protocols:
        try:
            sock = protocol.transport.get_extra_info("socket")
            if sock.family == socket.AF_INET:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 34 << 2)
            elif sock.family == socket.AF_INET6:
                sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_TCLASS, 34 << 2)
            else:
                continue
            updated += 1
        except (OSError, AttributeError, ValueError):
            pass
    return updated


def install_rtp_pacer(pc, bitrate, fps, metrics=None):
    from aiortc.rtp import is_rtcp

    audio = {t.sender._ssrc for t in pc.getTransceivers() if t.kind == "audio"}
    retransmit = {
        t.sender._rtx_ssrc
        for t in pc.getTransceivers()
        if t.kind == "video" and hasattr(t.sender, "_rtx_ssrc")
    }
    for transport in {t.sender.transport for t in pc.getTransceivers()}:
        existing = getattr(transport, "_elink_pacer", None)
        if existing is not None:
            existing.update(bitrate, fps)
            continue
        original = transport._send_rtp
        state = RtpPacer(bitrate, fps, metrics)

        async def paced(data, send=original, budget=state):
            ssrc = struct.unpack_from("!I", data, 8)[0] if len(data) >= 12 else None
            if not is_rtcp(data) and ssrc not in audio:
                return await budget.send(data, send, ssrc in retransmit)
            return await send(data)

        transport._send_rtp = paced
        transport._elink_pacer = state
