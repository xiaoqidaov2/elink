"""Exercise an actual local remote session and record stage timings in out/."""

import argparse
import ctypes
import json
import math
import multiprocessing as mp
import socket
import sys
import tempfile
import threading
import time
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from PySide6.QtGui import QColor, QFont, QImage, QPainter, QSurfaceFormat
from PySide6.QtNetwork import QHostAddress
from PySide6.QtWidgets import QApplication

from frontend.desktop.access import DesktopIdentity
from frontend.desktop.connection import DesktopConnection
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings
from frontend.desktop.ui.preview import PreviewWidget
from frontend.desktop.ui.video_surface import video_surface_format


def isolated_identities(
    root: Path, host_id: str, mode: str = "view"
) -> tuple[DesktopIdentity, DesktopIdentity]:
    """Ephemeral issuer for a single isolated benchmark. No pairing files or global trust."""
    from datetime import datetime, timedelta, timezone

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    now = datetime.now(timezone.utc)
    issuer = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Elink loopback test CA")])
    template = (
        x509.CertificateBuilder()
        .issuer_name(name)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
    )
    ca = (
        template.subject_name(name)
        .public_key(issuer.public_key())
        .serial_number(x509.random_serial_number())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(issuer, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM

    def issue(role, scope):
        store = DesktopIdentity(root / role)
        directory = store.managed = root / "issuer" / role
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        key = ec.generate_private_key(ec.SECP256R1())
        certificate = (
            template.subject_name(x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, role)]))
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .add_extension(
                x509.SubjectAlternativeName([x509.UniformResourceIdentifier("urn:elink:" + scope)]),
                critical=False,
            )
            .sign(issuer, hashes.SHA256())
        )
        (directory / "ca.pem").write_bytes(ca.public_bytes(pem))
        (directory / "cert.pem").write_bytes(certificate.public_bytes(pem))
        (directory / "key.pem").write_bytes(
            key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        )
        (directory / "key.pem").chmod(0o600)
        return store

    return issue("host", "host:" + host_id), issue("viewer", mode)


def direct_quality(seconds, width, height, fps, bitrate, codec, encoder):
    from statistics import mean

    import numpy as np

    from backend.config.schema import VideoEncodeConfig
    from backend.media.frame import Frame
    from backend.media.stream import CodecId, StreamInfo
    from backend.media.video.codec.inprocess import InprocessDecoder
    from backend.media.video.codec.probe import _verify_on_demand_frames, probe_video_codecs
    from backend.registry.codec_registry import build_default_registry

    _app = QApplication.instance() or QApplication([])  # Keep Qt alive during the benchmark.
    if encoder == "auto":
        backends = probe_video_codecs(on_demand_keyframes=True)["encoders"]
        encoder = next(
            n
            for n, item in backends.items()
            if item["codec"] == codec and item["state"] == "available"
        )
    stream = StreamInfo(codec=CodecId(codec), width=width, height=height, framerate=fps)
    source = build_default_registry().create_encoder(
        codec,
        encoder,
        stream,
        VideoEncodeConfig(
            codec=codec,
            encoder=encoder,
            bitrate_kbps=bitrate * 1000,
            realtime=True,
            on_demand_keyframes=True,
        ),
    )
    decoder = InprocessDecoder(stream)
    decoder.native_output = True
    patterns = [desktop_pattern(width, height, phase) for phase in range(24)]
    reference = np.frombuffer(patterns[0], dtype=np.uint8).reshape(height, width, 4)[
        16:160, 16:240, 1
    ]
    reference = reference.astype(np.int16)
    packets, samples = [], []

    def sample(image):
        plane = image.planes[0]
        roi = np.frombuffer(plane, dtype=np.uint8).reshape(-1, plane.line_size)[16:160, 16:240]
        roi = roi.astype(np.int16)
        samples.append(
            {
                "edge": round(float(np.abs(np.diff(roi, axis=1)).mean()), 4),
                "mae": round(float(np.abs(roi - reference).mean()), 4),
            }
        )

    def decode(encoded):
        for item in encoded:
            packets.append(item)
            for frame in decoder.decode(item):
                sample(frame.to_av())

    source.open()
    count = round(seconds * fps)
    recovery = round((seconds / 2 + 0.5) * fps) * 90000 // fps
    started = time.perf_counter()
    try:
        decoder.open()
        for i in range(count):
            pts = i * 90000 // fps
            phase = i // 4 % 24 if i >= count // 2 else 0
            source.force_keyframe = pts == recovery
            decode(source.encode(Frame(data=patterns[phase], width=width, height=height, pts=pts)))
        decode(source.flush())
        for frame in decoder.flush():
            sample(frame.to_av())
    finally:
        decoder.close()
        source.close()
    processing_fps = count / (time.perf_counter() - started)
    _verify_on_demand_frames(stream, packets, recovery)
    keyframes = [packet.pts for packet in packets if packet.keyframe]
    groups = {}
    for name, group in (("still", samples[: count // 2]), ("moving", samples[count // 2 :])):
        edges = [frame["edge"] for frame in group]
        groups[name] = {
            "mean_edge": mean(edges),
            "edge_range": [min(edges), max(edges)],
            "mean_mae": mean(frame["mae"] for frame in group),
            "edge_jumps_over_5pct": sum(
                abs(a - b) > mean(edges) * 0.05 for a, b in zip(edges, edges[1:])
            ),
        }
    return {
        "codec": codec,
        "encoder": encoder,
        "requested_fps": fps,
        "resolution": [width, height],
        "target_mbps": bitrate,
        "processing_fps": processing_fps,
        "encoded_mbps": sum(packet.size for packet in packets) * 8 / seconds / 1e6,
        "recovery_request_pts": recovery,
        "keyframe_pts": keyframes,
        "verified": len(samples) == count,
        "quality": groups,
    }


def frame_counts(host, viewer):
    source, sink = host._pipeline, viewer._pipeline
    sent, received = source.stats, sink.stats
    rtc = host._rtc_runtime
    track = next((track for track in rtc.tracks if track.kind == "video"), None) if rtc else None
    return {
        "captured": track.frames if track else sent.frames_captured,
        "encoded": sent.frames_encoded,
        "decoded": received.frames_decoded,
        "encoded_bytes": sent.bytes_written,
    }


def _pressure(stop, started, events):
    """Dedicated spawn worker. Only the media process writes the JSONL file."""
    from backend.qos.stats import _MemoryStatus

    def memory():
        m = _MemoryStatus(length=ctypes.sizeof(_MemoryStatus))
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return m.available >> 20, m.unused[1] >> 20
        return None, None

    def emit(kind, **values):
        free, commit = memory()
        events.send(
            dict(
                kind=kind,
                at=round(time.monotonic() - started, 3),
                free=free,
                commit=commit,
                **values,
            )
        )

    parent = mp.parent_process()
    blocks = []
    peak = 0
    try:
        while not stop.wait(0.15) and time.monotonic() - started < 54:
            if not parent.is_alive():
                return
            free, commit = memory()
            if free is None or free < 1230 or commit < 3072 or Path("out/stop-pressure").exists():
                emit("guard", mb=len(blocks) * 64)
                break
            if (
                time.monotonic() - started >= 14
                and free > 1470
                and commit > 3456
                and len(blocks) < 80
            ):
                block = bytearray(64 << 20)
                block[::4096] = bytes([1]) * 16384
                blocks.append(block)
                del block
                if not peak:
                    emit("loaded", mb=64)
                peak = max(peak, len(blocks) * 64)
            elif blocks and free < 1340:
                blocks.pop()
    finally:
        size = len(blocks) * 64
        blocks.clear()
        if parent.is_alive():
            emit("unloaded", mb=size, peak_mb=peak)
        events.close()


def _border_times(scenario, seconds):
    # Leave a full observation window for re-entry after each artificial exit.
    if scenario not in ("border", "combined"):
        return []
    return [t for t in (7, 31, 46, 69) if t + 1 <= seconds]


def _worst_gap(times, start, end):
    previous, worst = start, 0
    for stamp in times:
        if start <= stamp <= end:
            worst = max(worst, stamp - previous)
            previous = stamp
    return max(worst, end - previous) * 1000


def _p95(values):
    return sorted(values)[math.ceil(0.95 * len(values)) - 1] if values else None


def _pressure_events(channel):
    # Windows 3.11 can signal a closed writer from poll() as well as recv().
    try:
        while channel.poll():
            yield channel.recv()
    except (EOFError, BrokenPipeError):
        return


def _pressure_ok(events, duration):
    loaded = next((e for e in events if e["kind"] == "loaded"), None)
    unloaded = next((e for e in events if e["kind"] == "unloaded"), None)
    return bool(
        loaded
        and unloaded
        and not any(e["kind"] == "guard" for e in events)
        and unloaded["mb"] > 0
        and loaded["at"] < unloaded["at"] <= duration - 35
    )


def _show_frame_marker():
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtWidgets import QWidget

    class Marker(QWidget):
        sequence = 0

        def paintEvent(self, event):
            self.sequence = (self.sequence + 1) & 0xFFFF
            painter = QPainter(self)
            painter.scale(1 / self.devicePixelRatioF(), 1 / self.devicePixelRatioF())
            word = 0xA5 | (self.sequence << 8) | ((self.sequence ^ 0xFFFF) << 24)
            for i in range(40):
                painter.fillRect(i * 16, 0, 16, 32, QColor("white" if word & (1 << i) else "black"))
            painter.end()

    marker = Marker()
    marker.setWindowFlags(
        Qt.Tool
        | Qt.FramelessWindowHint
        | Qt.WindowStaysOnTopHint
        | Qt.WindowDoesNotAcceptFocus
        | Qt.WindowTransparentForInput
    )
    marker.setAttribute(Qt.WA_ShowWithoutActivating)
    screen = QApplication.primaryScreen()
    ratio = screen.devicePixelRatio()
    marker.setGeometry(
        screen.geometry().x(),
        screen.geometry().y() + round(400 / ratio),
        math.ceil(640 / ratio),
        math.ceil(32 / ratio),
    )
    marker.show()
    timer = QTimer(marker)
    timer.setTimerType(Qt.PreciseTimer)
    timer.timeout.connect(marker.update)
    timer.start(5)
    return marker


def _frame_sequence(frame):
    # Read only 40 luma samples from the presented frame. Reject obscured markers.
    if (
        frame.width != 1920
        or frame.height != 1080
        or frame.pixel_format.value not in ("bgra", "nv12", "yuv420p")
    ):
        return None
    step = 4 if frame.pixel_format.value == "bgra" else 1
    offset = 416 * frame.linesize + 8 * step
    word = 0
    for i in range(40):
        pixel = frame.data[offset + i * 16 * step]
        if 70 < pixel < 180:
            return None
        word |= (pixel >= 180) << i
    sequence = (word >> 8) & 0xFFFF
    if word & 255 == 0xA5 and sequence ^ (word >> 24) == 0xFFFF:
        return sequence


def paired(
    role,
    port,
    scenarios,
    seconds,
    pressure,
    synthetic,
    output,
    display,
    capture_backend="auto",
    frame_marker=False,
    frame_route="auto",
):
    """One loopback signalling endpoint per machine, joined by local port forwarding."""
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from backend.control_channel.protocol import ControlCommand, EventType, InputEvent
    from backend.media.frame import Frame
    from frontend.desktop.ui.window import MainWindow

    QSurfaceFormat.setDefaultFormat(video_surface_format())
    app = QApplication.instance() or QApplication([])
    host = role == "host"
    output.parent.mkdir(parents=True, exist_ok=True)
    clock = time.monotonic
    start = None
    errors, generated, received, applied, replies, frames = [], [], [], [], [], []
    current, paused = "", False
    ctx = mp.get_context("spawn")
    failed_cases, ack_times = [], []
    case_id = 0
    peer_done = threading.Event()
    worker = None
    distinct, numbers = [], set()

    def presented():
        frames.append(clock())
        if frame_marker:
            number = _frame_sequence(view._drawn_frame)
            if number is not None and number not in numbers:
                numbers.add(number)
                distinct.append(frames[-1])

    def finish_worker():
        nonlocal worker
        if worker is not None:
            stop.set()
            worker.join(2)
            if worker.is_alive():
                worker.terminate()
                worker.join(2)
            for event in _pressure_events(channel):
                events.append(event)
                log(**event)
            channel.close()
            if worker.exitcode != 0:
                events.append({"kind": "guard"})
                log("worker_error", code=worker.exitcode)
            worker.close()
            worker = None

    def sample_gap(times, offset, now):
        return _worst_gap(times[offset:], times[offset - 1] if offset else start, now)

    def log(kind, **data):
        stamp = round(clock() - start, 3) if start is not None else None
        report.write(
            json.dumps(dict(t=stamp, case=current, case_id=case_id, kind=kind, **data), default=str)
            + "\n"
        )

    def fail(message):
        errors.append(message)
        log("error", message=message)

    class Recorder(SessionService):
        def _start_clipboard(self):
            pass

        def _start_gamepad_host(self):
            pass

        def _start_gamepad_viewer(self):
            pass

        def _on_remote_input(self, event, settings):
            if isinstance(event, ControlCommand) and event.name == "bench_done":
                peer_done.set()
                return
            if isinstance(event, InputEvent) and "probe" in (event.extra or {}):
                if event.extra.get("case_id") != case_id:
                    return
                received.append(clock())
            super()._on_remote_input(event, settings)

        def _inject_remote_input(self, event):
            if (
                event.event_type != EventType.MOUSE_MOVE
                or not event.extra
                or event.extra.get("case_id") != case_id
                or "probe" not in event.extra
            ):
                return False
            applied.append(clock())
            index = event.extra["probe"]
            if index % 5 == 0:
                self._control.send_command(
                    ControlCommand("bench_ack", {"index": index, "case_id": case_id})
                )
            return True

        def _on_remote_event(self, event, settings):
            if isinstance(event, ControlCommand) and event.name == "bench_done":
                peer_done.set()
                return
            if isinstance(event, ControlCommand) and event.name == "bench_ack":
                index = event.args["index"]
                if (
                    event.args.get("case_id") == case_id
                    and type(index) is int
                    and 0 <= index < len(generated)
                ):
                    ack_times.append(clock())
                    replies.append((ack_times[-1] - generated[index]) * 1000)
                return
            super()._on_remote_event(event, settings)

        def input_heartbeat(self, channel):
            return True if paused else super().input_heartbeat(channel)

    def move(event):
        if event.event_type != EventType.MOUSE_MOVE:
            return True
        event.extra.update(probe=len(generated), case_id=case_id)
        generated.append(clock())
        return service.send_input(event)

    service = Recorder()
    settings = HostSettings(capture_backend="auto" if capture_backend == "gdi" else capture_backend)
    connection = DesktopConnection(service, "bbbbbbbb" if host else "aaaaaaaa", settings)
    if connection.credentials.managed is None:
        raise ValueError("回环转发双机基准需要独立的受管测试证书（ELINK_TLS_DIR）")
    connection.error.connect(fail)
    service.log.connect(lambda text, level: log("message", text=text, level=level))
    view = None
    with output.open("w", encoding="utf-8", buffering=1) as report, ExitStack() as stack:
        if host:
            if frame_route == "readback":
                stack.enter_context(
                    patch("backend.media.video.codec.d3d11_encoder.available", return_value=False)
                )
            if frame_marker:
                marker = _show_frame_marker()
                stack.callback(marker.close)
            if capture_backend == "gdi" and not synthetic:
                from backend.media.video.capture.windows.dxgi_desktop_duplication import (
                    DesktopCapture,
                )

                stack.enter_context(
                    patch.object(DesktopCapture, "_candidates", return_value=["gdi"])
                )
            if synthetic:
                patterns = [desktop_pattern(1920, 1080, i) for i in range(12)]

                class Pattern:
                    backend = "synthetic"
                    cursor_mode = cursor_applied_mode = "smart"
                    cursor_visible = True
                    index = 0

                    def __init__(self, config):
                        self.config = config.capture

                    def open(self):
                        pass

                    def close(self):
                        pass

                    def read(self):
                        self.index += 1
                        return Frame(
                            data=patterns[self.index % len(patterns)], width=1920, height=1080
                        )

                    def reconfigure(self, width, height, fps):
                        self.config = replace(self.config, width=width, height=height, fps=fps)

                stack.enter_context(patch("backend.bootstrap.build_capture", Pattern))
            if not connection.server.listen(QHostAddress.SpecialAddress.LocalHost, port):
                raise RuntimeError(connection.server.errorString())

            log(
                "listen",
                port=port,
                synthetic=synthetic,
                capture_backend=capture_backend,
                frame_route=frame_route,
            )
        else:
            if app.platformName() == "windows":
                from backend.input_capture.windows.send_input_hook import SendInputHookCapture

                stack.enter_context(patch.object(SendInputHookCapture, "open", return_value=None))
                stack.enter_context(patch.object(SendInputHookCapture, "read_all", return_value=[]))
            view = PreviewWidget()
            view.resize(960, 600)
            view.set_display_mode(display)
            view.set_control_enabled(True)
            view.bind_input(move, service.set_input_focus)
            service.frame_ready.connect(view.set_frame)
            view.presented.connect(service.frame_presented)
            view.presented.connect(presented)
            service.cursor_changed.connect(view.set_cursor_state)
            window = SimpleNamespace(service=service, _stream_window=SimpleNamespace(preview=view))
            service.input_recovery.connect(
                lambda c, m: MainWindow._on_input_recovery(window, c, m),
                Qt.ConnectionType.QueuedConnection,
            )
            view.show()
            view.activateWindow()
            connection.connect_peer(
                dict(id="bbbbbbbb", ip="127.0.0.1", session_port=port, desktop_tls=True),
                ViewerSettings(stream_fps=120, stream_bitrate_kbps=10000, volume=0),
                True,
            )
        try:
            deadline = clock() + 110
            while not errors and clock() < deadline:
                app.processEvents()
                if connection.phase == "active" and (host or view.capture_input()):
                    break
                time.sleep(0.005)
            else:
                if not errors:
                    fail("No active benchmark session or preview focus")
                return False
            connection.server.close()
            log(
                "active",
                picture=connection._picture,
                selection=connection._selection,
                sink="recorder",
            )
            for case_id, current in enumerate(scenarios, 1):
                for series in (
                    generated,
                    received,
                    applied,
                    replies,
                    ack_times,
                    frames,
                    distinct,
                    numbers,
                ):
                    series.clear()
                paused = False
                events = []
                routes = set()
                start = clock()
                offsets = [0, 0, 0]
                log("start", pressure=pressure, seconds=seconds)
                if host and pressure:
                    stop = ctx.Event()
                    channel, writer = ctx.Pipe(duplex=False)
                    worker = ctx.Process(target=_pressure, args=(stop, start, writer), daemon=True)
                    worker.start()
                    writer.close()
                bars = _border_times(current, seconds)
                last = tick = 0
                while clock() - start < seconds:
                    app.processEvents()
                    now = clock()
                    t = now - start
                    if errors or connection.phase != "active":
                        fail("Session ended during measurement")
                        return False
                    if worker and not worker.is_alive():
                        finish_worker()
                    if t >= seconds:
                        break
                    if view and now >= tick:
                        paused = current in ("pause", "combined") and 35 <= t < 37.16
                        pos = QPointF(480 + 300 * math.sin(4 * t), 300 + 175 * math.cos(3 * t))
                        if bars and t >= bars[0]:
                            pos = QPointF(480, 5)
                            log("border", at=bars.pop(0))
                        app.sendEvent(
                            view,
                            QMouseEvent(
                                QEvent.Type.MouseMove,
                                pos,
                                QPointF(view.mapToGlobal(pos.toPoint())),
                                Qt.MouseButton.NoButton,
                                Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier,
                            ),
                        )
                        tick = now + 0.008
                    if now - last >= 1:
                        last = now
                        stats = service.stats
                        extra = stats.extra
                        video = extra.get("video_window") or {}
                        if host and video.get("frame_route"):
                            routes.add(video["frame_route"])
                        acks = replies[offsets[2] :]
                        log(
                            "sample",
                            fps=stats.fps,
                            kbps=stats.bitrate_kbps,
                            video=extra.get("video_window"),
                            load=extra.get("video_load"),
                            hold=extra.get("adaptation_hold"),
                            local=extra.get("input_local"),
                            remote=extra.get("input_remote"),
                            input_recovery=(extra.get("input_local") or {}).get("recovery")
                            if host
                            else extra.get("input_recovery"),
                            channel=extra.get("input_channel"),
                            generated=len(generated),
                            received=len(received),
                            applied=len(applied),
                            replies=len(replies),
                            frames=len(frames),
                            distinct=len(distinct) if view and frame_marker else None,
                            move_gap_ms=sample_gap(applied, offsets[0], now) if host else None,
                            frame_gap_ms=sample_gap(frames, offsets[1], now) if view else None,
                            ack_p95_ms=_p95(acks),
                            state=service._rtc_runtime.pc.connectionState,
                        )
                        offsets = [len(applied), len(frames), len(replies)]
                    time.sleep(0.001)
                end = clock()
                finish_worker()
                issues = []
                if view and frame_marker:
                    gap = _worst_gap(distinct, start, end)
                    rate = len(distinct) / (end - start)
                    log("marker", distinct=len(distinct), fps=round(rate, 2), gap_ms=round(gap, 2))
                    if not distinct or gap >= 1000:
                        issues.append("marker_stalled")
                move_gap = _worst_gap(applied, start, end) if host else None
                frame_gap = _worst_gap(frames, start, end) if view else None
                ack_gap = _worst_gap(ack_times, start, end) if view else None
                if host:
                    texture_routes = {"d3d11-nvenc", "d3d11-nv12-nvenc"}
                    if frame_route == "texture" and (not routes or not routes <= texture_routes):
                        issues.append("texture_route_not_verified")
                    if frame_route == "readback" and (not routes or routes & texture_routes):
                        issues.append("readback_route_not_verified")
                    if not applied or move_gap >= 1000:
                        issues.append("input_stalled")
                    if pressure and not _pressure_ok(events, end - start):
                        issues.append("pressure_incomplete")
                else:
                    if not frames or frame_gap >= 1000:
                        issues.append("video_frozen")
                    if not view.captured or service._recovering or not replies or ack_gap >= 1000:
                        issues.append("input_stalled")
                    recovery = service._rtc_runtime._receiver_cleanup.status()
                    if recovery["recovery_ms"] is not None:
                        issues.append("video_not_recovered")
                if issues:
                    failed_cases.append(case_id)
                log(
                    "end",
                    generated=len(generated),
                    received=len(received),
                    applied=len(applied),
                    replies=len(replies),
                    frames=len(frames),
                    move_gap_ms=move_gap,
                    frame_gap_ms=frame_gap,
                    ack_gap_ms=ack_gap,
                    ack_p95_ms=_p95(replies),
                    passed=not issues,
                    issues=issues,
                )
            # The viewer closes first. Wait for the host to acknowledge its queued send.
            if not host:
                service._control.send_command(ControlCommand("bench_done"))
            deadline = clock() + 5
            while not peer_done.is_set() and connection.phase == "active" and clock() < deadline:
                app.processEvents()
                time.sleep(0.005)
            if not peer_done.is_set():
                fail("Peer did not confirm measurement completion")
            elif not errors:
                service.expect_stop(stop_media=False)
                if host:
                    service._control.send_command(ControlCommand("bench_done"))
            if host:
                deadline = clock() + 2
                while connection.phase == "active" and clock() < deadline:
                    app.processEvents()
                    time.sleep(0.005)
        finally:
            finish_worker()
            if view:
                view.release_input()
            connection.close()
            deadline = clock() + 7
            while connection.busy and clock() < deadline:
                app.processEvents()
                time.sleep(0.01)
            if view:
                view.close()
            log(
                "closed",
                busy=connection.busy,
                errors=errors,
                peer_done=peer_done.is_set(),
                failed_cases=failed_cases,
            )
    return not errors and not failed_cases and not connection.busy


def run(
    seconds=5,
    width=1920,
    height=1080,
    fps=120,
    encoder="auto",
    decoder="auto",
    synthetic=False,
    updates=(),
    bitrate=12,
    warmup=3,
    display="gpu",
    codec="h264",
    quality=False,
):
    if QApplication.instance() is None:
        QSurfaceFormat.setDefaultFormat(video_surface_format())
    app = QApplication.instance() or QApplication([])
    if not isinstance(app, QApplication):
        raise RuntimeError("The rendering benchmark requires QApplication")
    if display == "gpu" and app.platformName() in {"offscreen", "minimal"}:
        raise RuntimeError("GPU benchmark requires an interactive desktop")
    host_service, viewer_service = SessionService(), SessionService()
    host = DesktopConnection(host_service, "benchmark-host", HostSettings())
    viewer = DesktopConnection(viewer_service, "aaaaaaaa", HostSettings())
    frames, cursors, errors, applied = [], [], [], []
    quality_samples, encoder_events = [], []
    active = start = initial = None
    recovery_at = None
    drawn = []
    preview = PreviewWidget()
    preview.setWindowTitle("Elink benchmark")
    preview.resize(800, 490)
    preview.set_edge_padding(0)
    preview.set_display_mode(display)
    preview.show()
    viewer_service.frame_ready.connect(
        lambda frame: frames.append((time.perf_counter(), frame.pts, frame.width, frame.height))
    )
    viewer_service.frame_ready.connect(preview.set_frame)
    preview.presented.connect(lambda: drawn.append(time.perf_counter()))
    preview.presented.connect(viewer_service.frame_presented)
    viewer.picture_applied.connect(applied.append)
    viewer_service.cursor_changed.connect(cursors.append)
    host.error.connect(errors.append)
    viewer.error.connect(errors.append)
    capture_width = max([width] + [value[0] for value in updates])
    capture_height = max([height] + [value[1] for value in updates])
    region = patch(
        "frontend.desktop.service._display_region",
        return_value=(0, 0, capture_width, capture_height),
    )

    class Capture:
        def __init__(self, config):
            self.config = config
            self.cursor_mode = self.cursor_applied_mode = "smart"
            self.cursor_visible = True
            self.index = 0
            self.patterns = {}
            self.backend = "synthetic"

        def open(self):
            pass

        def read(self):
            from backend.media.frame import Frame

            self.cursor_applied_mode = self.cursor_mode
            w, h = self.config.width or width, self.config.height or height
            moving = start is not None and time.perf_counter() - start >= seconds / 2
            phase = (self.index // 4 % 24 if moving else 0) if quality else self.index % 4
            self.index += 1
            key = (w, h, phase)
            if key not in self.patterns:
                if quality:
                    self.patterns[key] = desktop_pattern(w, h, phase)
                else:
                    offset = (phase * w) // 4
                    row = bytes((32, 64, 192, 255)) * offset + bytes((160, 96, 32, 255)) * (
                        w - offset
                    )
                    self.patterns[key] = row * h
            return Frame(data=self.patterns[key], width=w, height=h)

        def reconfigure(self, width, height, fps):
            self.config = replace(self.config, width=width, height=height, fps=fps)
            self.patterns.clear()

        def close(self):
            pass

    from backend.media.video.codec.inprocess import InprocessEncoder

    encode = InprocessEncoder.encode
    last_rate = None

    def trace_encode(instance, frame):
        nonlocal last_rate
        requested = instance.force_keyframe
        stamp = time.perf_counter()
        rate = min(instance.target_bitrate, instance.config.bitrate_kbps * 1000)
        packets = encode(instance, frame)
        keyframe = any(packet.keyframe for packet in packets)
        if start is not None and (rate != last_rate or requested or keyframe):
            encoder_events.append(
                {
                    "time": stamp,
                    "pts": frame.pts,
                    "target_bps": rate,
                    "requested_keyframe": requested,
                    "keyframe": keyframe,
                    "bytes": sum(len(packet.data) for packet in packets),
                }
            )
        last_rate = rate
        return packets

    def sample_quality(frame):
        import numpy as np

        from backend.media.frame import PixelFormat

        if start is None:
            return
        rows = np.frombuffer(frame.data, dtype=np.uint8, count=frame.linesize * 160)
        rows = rows.reshape(160, frame.linesize)[16:, :]
        if frame.pixel_format in {PixelFormat.BGRA, PixelFormat.RGBA}:
            roi = rows[:, 64:960].reshape(144, -1, 4)[:, :, 1]
        elif frame.pixel_format in {PixelFormat.NV12, PixelFormat.YUV420P}:
            roi = rows[:, 16:240]
        else:
            return
        score = np.abs(np.diff(roi.astype(np.int16), axis=1)).mean()
        quality_samples.append((time.perf_counter(), frame.pts, round(float(score), 3)))

    patches = ExitStack()
    result = None
    try:
        if synthetic or quality:
            patches.enter_context(region)
            patches.enter_context(
                patch(
                    "backend.bootstrap.build_capture", side_effect=lambda cfg: Capture(cfg.capture)
                )
            )
        if quality:
            patches.enter_context(patch.object(InprocessEncoder, "encode", trace_encode))
            viewer_service.frame_ready.connect(sample_quality)
        # Reserve a session/control/media/motion group outside ephemeral ports.
        for port in range(24100, 24500, 4):
            try:
                probes = []
                for offset in range(4):
                    probe = socket.socket(
                        socket.AF_INET, socket.SOCK_STREAM if offset < 2 else socket.SOCK_DGRAM
                    )
                    probes.append(probe)
                    probe.bind(("127.0.0.1", port + offset))
            except OSError:
                continue
            finally:
                for probe in probes:
                    probe.close()
            if host.server.listen(QHostAddress.SpecialAddress.LocalHost, port):
                break
        else:
            raise RuntimeError("没有可用的测试端口")
        root = Path(patches.enter_context(tempfile.TemporaryDirectory()))
        host.credentials, viewer.credentials = isolated_identities(root, host.identity)
        settings = ViewerSettings(
            stream_width=width,
            stream_height=height,
            stream_fps=fps,
            stream_bitrate_kbps=bitrate * 1000,
            codec_preferences={
                "benchmark-host": {"codec": codec, "encoder": encoder, "decoder": decoder}
            },
        )
        viewer.connect_peer(
            {
                "id": "benchmark-host",
                "ip": "127.0.0.1",
                "session_port": host.server.serverPort(),
                "desktop_tls": True,
            },
            settings,
            False,
        )
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not errors:
            app.processEvents()
            now = time.perf_counter()
            if viewer.phase == host.phase == "active":
                if active is None:
                    active = now
                if start is None and now - active >= warmup:
                    start, initial = now, frame_counts(host_service, viewer_service)
                if (
                    quality
                    and start is not None
                    and recovery_at is None
                    and now - start >= seconds * 0.6
                ):
                    recovery_at = now
                    viewer_service._rtc_runtime._receiver_cleanup.request_keyframe()
                if start is not None and now - start >= seconds:
                    break
            time.sleep(0.001)
        measurement = {}
        if start is not None and now - start >= seconds and viewer.phase == host.phase == "active":
            counts = frame_counts(host_service, viewer_service)
            images = [stamp for stamp in drawn if start < stamp <= now]
            intervals = sorted((b - a) * 1000 for a, b in zip(images, images[1:]))
            duration = now - start
            measurement = {
                f"{key}_fps": round((counts[key] - initial[key]) / duration, 2)
                for key in ("captured", "encoded", "decoded")
            }
            measurement.update(
                encoded_mbps=round(
                    (counts["encoded_bytes"] - initial["encoded_bytes"]) * 8 / duration / 1e6, 2
                ),
                delivered_fps=round(sum(start < item[0] <= now for item in frames) / duration, 2),
                drawn_fps=round(len(images) / duration, 2),
                draw_interval_p95_ms=round(intervals[int(0.95 * (len(intervals) - 1))], 3)
                if intervals
                else None,
                capture_backend=getattr(host_service._pipeline.capture, "backend", None),
                encoder=host_service._host_live.encoder,
                decoder=viewer_service._viewer_live.decoder,
                display_mode=preview.actual_display_mode,
                display_refresh_hz=round(preview.screen().refreshRate(), 2),
            )
        changes = []
        for new_width, new_height, new_fps in updates:
            if host.phase != "active" or viewer.phase != "active":
                break
            before, count = len(frames), len(applied)
            error_count = len(errors)
            old_transport = host_service._rtc_runtime.pc
            old_control = host_service._control
            old_audio = (
                tuple(host_service._rtc_runtime.tracks)
                if host_service._rtc_runtime
                else host_service._session_audio
            )
            viewer.configure(
                {
                    "width": new_width,
                    "height": new_height,
                    "fps": new_fps,
                    "bitrate_kbps": bitrate * 1000,
                }
            )
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                app.processEvents()
                if (
                    (len(applied) > count or len(errors) > error_count)
                    and host.phase == viewer.phase == "active"
                    and len(frames) >= before + 10
                ):
                    break
                if viewer.phase in {"idle", "stopping", "selection"}:
                    break
                time.sleep(0.001)
            changes.append(
                {
                    "requested": [new_width, new_height, new_fps],
                    "applied": dict(applied[-1]) if len(applied) > count else None,
                    "last_frame_size": list(frames[-1][2:]) if frames else None,
                    "frames": len(frames) - before,
                    "phases": [host.phase, viewer.phase],
                    "transport_preserved": old_transport
                    is (host_service._rtc_runtime.pc if host_service._rtc_runtime else None),
                    "control_preserved": old_control is host_service._control,
                    "audio_preserved": (
                        old_audio == tuple(host_service._rtc_runtime.tracks)
                        if host_service._rtc_runtime
                        else old_audio is host_service._session_audio
                    ),
                    "pts_monotonic": all(
                        b[1] > a[1]
                        for a, b in zip(
                            frames[max(0, before - 1) :], frames[max(0, before - 1) + 1 :]
                        )
                    ),
                }
            )
        result = {
            "transport": "webrtc",
            "codec": codec,
            "resolution": [width, height],
            "requested_fps": fps,
            "synthetic_capture": synthetic or quality,
            "frames": len(frames),
            "errors": errors,
            "phases": [host.phase, viewer.phase],
            "host": host_service.performance_report(),
            "viewer": viewer_service.performance_report(),
            "cursor": cursors[-1] if cursors else None,
            "last_frame_pts": frames[-1][1] if frames else None,
            "updates": changes,
            "bitrate_mbps": bitrate,
            "requested_display": display,
            "measurement": measurement,
        }
        if measurement:
            result["delivered_fps"] = measurement["delivered_fps"]
            result["meets_target"] = measurement["drawn_fps"] >= 0.95 * fps and (
                display == "auto" or measurement["display_mode"] == display
            )
        if quality:
            recovery_delay = next(
                (
                    (event["time"] - recovery_at) * 1000
                    for event in encoder_events
                    if recovery_at is not None
                    and event["time"] >= recovery_at
                    and event["requested_keyframe"]
                    and event["keyframe"]
                ),
                None,
            )
            result["quality"] = {
                "recovery_request_at": recovery_at,
                "recovery_keyframe_ms": recovery_delay,
                "measurement_start": start,
                "encoder_events": encoder_events,
                "edge_samples": quality_samples,
            }
        return result
    finally:
        viewer.disconnect()
        deadline = time.monotonic() + 15
        while (host.busy or viewer.busy) and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        host.close()
        viewer.close()
        if result is not None:
            result["closed_cleanly"] = not host.busy and not viewer.busy
            result["workers_stopped"] = not host_service.running and not viewer_service.running
        host.deleteLater()
        viewer.deleteLater()
        preview.close()
        preview.deleteLater()
        app.processEvents()
        patches.close()


def desktop_pattern(width, height, phase):
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(QColor("#e8edf2"))
    painter = QPainter(image)
    painter.setFont(QFont("Segoe UI", 9))
    for y in range(12, height, 22):
        for x in range(12, width, 250):
            painter.setPen(QColor("#22374b" if y % 4 else "#354961"))
            painter.drawText(x, y, f"Desktop settings   {x:04d} / {y:04d}")
            painter.fillRect(x, y + 3, 205, 1, QColor("#8593a0"))
    x = min(300 + phase * 32, width - 300)
    painter.fillRect(x, height // 5, width // 3, height // 2, QColor("#44718a"))
    for y in range(height // 5 + 14, height * 7 // 10, 20):
        painter.setPen(QColor("#f4f7fa"))
        painter.drawText(x + 8, y, "Remote desktop window  /  Connection")
    painter.end()
    return bytes(image.constBits())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--paired",
        choices=("host", "viewer"),
        help="Paired 1080p120, 10 Mbps via loopback signalling",
    )
    parser.add_argument(
        "--capture-backend",
        choices=("auto", "wgc", "dxgi", "d3d11", "dxcam", "gdi"),
        default="auto",
    )
    parser.add_argument(
        "--frame-marker",
        action="store_true",
        help="Show/count distinct 1080p desktop markers on paired endpoints",
    )
    parser.add_argument(
        "--frame-route",
        choices=("auto", "readback", "texture"),
        default="auto",
        help="Disable texture input or require verified GPU delivery on the paired host",
    )
    parser.add_argument("--port", type=int, default=24465)
    parser.add_argument(
        "--scenario", action="append", choices=("motion", "border", "pause", "combined")
    )
    parser.add_argument("--pressure", action="store_true", help="Bounded Windows host memory load")
    parser.add_argument("--seconds", type=float, default=5)
    parser.add_argument("--width", type=int, default=1920)
    parser.add_argument("--height", type=int, default=1080)
    parser.add_argument("--fps", type=int, default=120)
    parser.add_argument("--codec", choices=("h264", "hevc", "av1"), default="h264")
    parser.add_argument("--encoder", default="auto")
    parser.add_argument("--decoder", default="auto")
    parser.add_argument("--bitrate", type=int, choices=range(1, 51), metavar="Mbps", default=12)
    parser.add_argument("--warmup", type=float, default=3)
    parser.add_argument("--display", choices=("gpu", "cpu", "auto"), default="gpu")
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--quality", action="store_true")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--direct", action="store_true", help="Measure quality without WebRTC")
    parser.add_argument(
        "--update",
        dest="updates",
        nargs=3,
        type=int,
        action="append",
        metavar=("WIDTH", "HEIGHT", "FPS"),
        default=[],
    )
    parser.add_argument("--output", type=Path, default=Path("out/remote-benchmark.json"))
    args = vars(parser.parse_args())
    role, port = args.pop("paired"), args.pop("port")
    scenarios, pressure = args.pop("scenario"), args.pop("pressure")
    capture_backend = args.pop("capture_backend")
    frame_marker = args.pop("frame_marker")
    frame_route = args.pop("frame_route")
    if frame_marker and (not role or args["synthetic"] or args["seconds"] > 300):
        parser.error("--frame-marker requires a real paired desktop and at most 300 seconds")
    if (capture_backend != "auto" or frame_route != "auto") and (
        role != "host" or args["synthetic"] or sys.platform != "win32"
    ):
        parser.error("capture and encoding overrides require a real Windows paired host")
    if role:
        if not 1024 <= port <= 65535 or not 0 < args["seconds"] <= 600:
            parser.error("invalid benchmark port or duration")
        if pressure and (role != "host" or args["seconds"] < 90 or not hasattr(ctypes, "windll")):
            parser.error("pressure requires a Windows host and at least 90 seconds")
        return int(
            not paired(
                role,
                port,
                scenarios or ["combined"],
                args["seconds"],
                pressure,
                args["synthetic"],
                args["output"],
                args["display"],
                capture_backend,
                frame_marker,
                frame_route,
            )
        )
    if pressure or scenarios:
        parser.error("use --paired for pressure or input scenarios")
    output = args.pop("output")
    matrix = args.pop("matrix")
    repeat = args.pop("repeat")
    if args.pop("direct"):
        if (
            args["seconds"] < 5
            or args["width"] < 640
            or args["height"] < 480
            or args["fps"] < 1
            or repeat < 1
            or matrix
            or args["updates"]
        ):
            parser.error(
                "direct benchmark requires at least 5 seconds and fixed dimensions of at least 640x480"
            )
        keys = ("seconds", "width", "height", "fps", "bitrate", "codec", "encoder")
        results = [direct_quality(**{key: args[key] for key in keys}) for _ in range(repeat)]
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(results, indent=2), encoding="utf-8")
        return int(any(not result["verified"] for result in results))
    if args["seconds"] <= 0 or args["warmup"] < 0 or (matrix and args["updates"]):
        parser.error("invalid measurement window or matrix combined with live updates")
    if (
        repeat < 1
        or (matrix and repeat > 1)
        or (args["quality"] and (args["width"] < 640 or args["height"] < 480 or args["updates"]))
    ):
        parser.error("quality benchmark requires stable dimensions of at least 640x480")
    if matrix:
        results = [
            run(**(args | dict(width=w, height=h, fps=fps)))
            for w, h in ((1280, 720), (1920, 1080), (2560, 1440), (3840, 2160))
            for fps in (30, 60, 90, 120)
        ]
    else:
        results = [run(**args) for _ in range(repeat)]
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(
            results if matrix or repeat > 1 else results[0],
            ensure_ascii=False,
            indent=2,
            default=list,
        ),
        encoding="utf-8",
    )
    for result in results:
        print(
            json.dumps(
                {k: v for k, v in result.items() if k not in {"host", "viewer", "quality"}},
                ensure_ascii=False,
            )
        )
    return int(
        any(
            not passed(result, args["updates"])
            or (
                args["quality"]
                and (
                    result["quality"]["recovery_keyframe_ms"] is None
                    or any(
                        event["keyframe"] and not event["requested_keyframe"]
                        for event in result["quality"]["encoder_events"]
                    )
                )
            )
            for result in results
        )
    )


def passed(result, updates):
    updates_ok = len(result["updates"]) == len(updates) and all(
        change["applied"] is not None
        and [change["applied"][k] for k in ("width", "height", "fps")] == change["requested"]
        and change["last_frame_size"] == change["requested"][:2]
        and change["frames"] >= 10
        and change["phases"] == ["active", "active"]
        and change["transport_preserved"]
        and change["control_preserved"]
        and change["audio_preserved"]
        and change["pts_monotonic"]
        for change in result["updates"]
    )
    return (
        not result["errors"]
        and result.get("meets_target", False)
        and result["closed_cleanly"]
        and result["workers_stopped"]
        and updates_ok
    )


if __name__ == "__main__":
    raise SystemExit(main())
