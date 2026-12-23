"""Error persistence, original diagnostics, and cleanup ordering."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests._raises import raises
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from backend.errors.codec import DecodeError, EncodeError
from backend.logging.logger import get_logger
from backend.media.video.codec.base import FfmpegDecoderBase, FfmpegEncoderBase
from backend.pipeline.receive_pipeline import ReceivePipeline
from backend.pipeline.video_pipeline import VideoPipeline
from frontend.desktop import error_report
from frontend.desktop.paths import error_dir
from frontend.desktop.service import SessionService, ViewerSettings, _viewer_config
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import TYPE_CHECKING, NotRequired, TypedDict
from backend.errors.codec import CodecOpenError, DecodeError, EncodeError
from backend.media.frame import Frame, PixelFormat
from backend.media.packet import Packet
from backend.media.stream import StreamInfo
from frontend.desktop.app import configure_logging
from frontend.desktop.service import HostSettings, SessionService, ViewerSettings


class ErrorReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.environment = patch.dict(os.environ, ELINK_DATA_DIR=self.temp.name)
        self.environment.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.environment.stop)
        error_report._recent.clear()
        error_report._reports.clear()

    def entries(self):
        decoder = json.JSONDecoder()
        result = []
        for path in sorted(error_dir().glob("*.txt")):
            text = path.read_text(encoding="utf-8").strip()
            while text:
                entry, end = decoder.raw_decode(text)
                result.append(entry)
                text = text[end:].strip()
        return result

    def test_structured_project_error_and_original_exception_chain(self):
        try:
            try:
                raise OSError("original pipe failure")
            except OSError as cause:
                raise EncodeError("编码失败", detail={"stderr": "原始错误"}) from cause
        except EncodeError as exc:
            fault = error_report.save_error(exc, context={"role": "host"})
        (entry,) = self.entries()
        self.assertEqual(error_dir(), Path(self.temp.name).resolve() / "error")
        self.assertEqual(entry["fault_id"], fault)
        self.assertEqual(entry["code"], "codec")
        self.assertEqual(entry["message"], "编码失败")
        self.assertEqual(entry["detail"]["stderr"], "原始错误")
        self.assertIn("OSError: original pipe failure", entry["traceback"])
        self.assertIn("raise EncodeError", entry["traceback"])
        self.assertEqual(entry["context"]["role"], "host")
        self.assertTrue(entry["version"])

    def test_same_second_unique_files_and_same_fault_append(self):
        with patch.object(error_report, "datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 12, 14, 30, 25)
            first = error_report.save_error("first")
            second = error_report.save_error(ValueError("second"))
            error_report.save_error("remote detail", fault_id=first, source="remote:host")
        self.assertNotEqual(first, second)
        self.assertEqual(
            sorted(path.name for path in error_dir().iterdir()),
            ["20261112_143025.txt", "20261112_143025_01.txt"],
        )
        entries = self.entries()
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[1]["fault_id"], first)
        self.assertEqual(entries[1]["source"], "remote:host")
        self.assertEqual(entries[1]["traceback"], "No local traceback available")
        self.assertEqual(entries[2]["type"], "ValueError")
        self.assertEqual(entries[2]["code"], "unknown")

    def test_remote_diagnostics_keep_details_only_in_local_report(self):
        try:
            raise OSError(22, "source failure")
        except OSError as exc:
            exc.process_diagnostics = {"exit_code": 22, "stderr": "original stderr"}
            details = error_report.error_details(exc)
            payload = error_report.remote_details(details)
            fault = error_report.save_error(exc)
        self.assertEqual(payload, {"type": "OSError", "code": "unknown"})
        error_report.save_error(
            "remote failure", source="remote:host", fault_id=fault, remote=details
        )
        local, received = self.entries()
        self.assertEqual(received["fault_id"], fault)
        self.assertEqual(received["remote"], payload)
        self.assertIn("OSError", local["traceback"])
        self.assertEqual(local["process"], {"exit_code": 22, "stderr": "original stderr"})
        self.assertLessEqual(len(json.dumps(payload)), 9000)

    def test_diagnostic_message_budget_handles_large_unicode_errors(self):
        payload = error_report.remote_details(
            {
                "message": "错误" * 10000,
                "traceback": "堆栈" * 20000,
                "process": {"exit_code": 22, "stderr": "输出" * 10000},
            }
        )
        self.assertLessEqual(len(json.dumps(payload)), 9000)
        self.assertEqual(payload, {})

    def test_private_fields_are_not_in_logs_or_wire_messages(self):
        from io import StringIO

        from backend.logging.handlers import build_console_handler

        text = "password=example-value 192.0.2.1 /home/example-user/bin traceback"
        output = StringIO()
        handler = build_console_handler(stream=output)
        handler.handle(logging.makeLogRecord({"msg": text, "levelno": logging.ERROR}))
        error_report.remember(text)
        error_report.save_error(text, context={"nested": [{"session_token": "example-value"}]})
        for data in (
            output.getvalue(),
            json.dumps(self.entries()),
            error_report.remote_message(text),
        ):
            for private in ("example-value", "192.0.2.1", "example-user"):
                self.assertNotIn(private, data)
        self.assertNotIn(
            "line 9", error_report.remote_message("Traceback (most recent call last):\nline 9")
        )

    def test_performance_settings_do_not_copy_identity_or_credentials(self):
        from frontend.desktop.service import HostSettings, _diagnostic_settings

        for settings in (
            HostSettings(session_token="sample"),
            ViewerSettings(
                session_token="sample",
                picture_preferences={"sample-peer": {}},
                control_host="sample",
            ),
        ):
            snapshot = _diagnostic_settings(settings)
            self.assertEqual(snapshot["transport"], settings.transport)
            self.assertNotIn("sample", json.dumps(snapshot))

    def test_performance_export_preserves_samples_and_redacts_nested_fields(self):
        service = SessionService()
        self.assertEqual(service.performance_report()["stages"], {})
        extra = {
            "capture_ms": [9, 1, 3, 2, -1, float("inf"), float("nan")],
            "render_ms": [1.12345],
            "queue_ms": [-1],
        }
        service._pipeline = SimpleNamespace(stats=SimpleNamespace(extra=extra))
        service._session_audio = SimpleNamespace(packets=3, frames=2, failure="token=private-audio")
        service._stats.extra["host_video"] = {"session_token": "private-session"}
        service._control = Mock()
        service._control.stats.return_value = {"peer_id": "private-peer", "sent_bytes": 4}
        path = service.export_performance(Path(self.temp.name) / "performance.json")
        text = path.read_text(encoding="utf-8")
        self.assertNotIn("private-", text)
        report = json.loads(text)
        self.assertEqual(report["control_channel"]["sent_bytes"], 4)
        self.assertEqual(
            report["stages"]["capture"],
            {"samples": 4, "min_ms": 1, "p50_ms": 3, "p95_ms": 9, "p99_ms": 9, "max_ms": 9},
        )
        self.assertEqual(report["stages"]["render"]["p99_ms"], 1.123)
        self.assertNotIn("queue", report["stages"])
        self.assertEqual(service._stats.extra["host_video"]["session_token"], "private-session")
        self.assertEqual(extra["capture_ms"][0], 9)

    def test_codec_pipe_short_write_and_ordered_drain(self):
        from queue import Queue

        from backend.media.codec_io import drain_packets, finish_input, write_all
        from backend.media.video.codec.base import write_all as legacy_write

        self.assertIs(write_all, legacy_write)
        sink = Mock(closed=False)
        sink.write.side_effect = [2, 1, 0]
        write_all(sink, b"abc")
        self.assertEqual(bytes(sink.write.call_args.args[0]), b"c")
        with self.assertRaises(OSError):
            write_all(sink, b"x")
        sink.close.side_effect = BrokenPipeError()
        reader = Mock()
        finish_input(sink, reader)
        reader.join.assert_called_once_with(timeout=10)
        packets = Queue()
        for item in (b"a", b"b", None):
            packets.put(item)
        self.assertEqual(drain_packets(packets), [b"a", b"b", None])
        self.assertEqual(drain_packets(packets), [])

    def test_concurrent_writes_and_bounded_caches(self):
        for index in range(120):
            error_report.remember(f"{index}:" + "x" * 5000)
        with ThreadPoolExecutor(max_workers=8) as workers:
            list(
                workers.map(
                    lambda index: error_report.save_error(str(index), fault_id="shared"), range(32)
                )
            )
        entries = self.entries()
        self.assertEqual(len(list(error_dir().glob("*.txt"))), 1)
        self.assertEqual(len(entries), 32)
        self.assertEqual(len(entries[0]["recent_logs"]), 100)
        self.assertTrue(all(len(line) <= 4000 for line in entries[0]["recent_logs"]))
        self.assertTrue(all(not entry["recent_logs"] for entry in entries[1:]))
        for index in range(260):
            error_report.save_error("bounded", fault_id=f"unique-{index}")
        self.assertEqual(len(error_report._reports), 256)

    def test_write_failure_logs_once_without_raising(self):
        with (
            patch.object(Path, "open", side_effect=OSError("read only")),
            patch.object(error_report.logger, "warning") as warning,
        ):
            self.assertTrue(error_report.save_error("failure"))
            warning.assert_called_once()
        self.assertFalse(error_report._writing.active)

    def test_backend_file_logging_and_uncaught_thread_traceback(self):
        from frontend.desktop.app import _configure_logging

        root = logging.getLogger("elink")
        handlers, old_level = list(root.handlers), root.level
        sys_hook, thread_hook = sys.excepthook, threading.excepthook
        try:
            _configure_logging()
            _configure_logging()
            files = [
                handler
                for handler in root.handlers
                if isinstance(handler, logging.FileHandler)
                and Path(handler.baseFilename).parent.parent == Path(self.temp.name).resolve()
            ]
            self.assertEqual(len(files), 1)
            get_logger("backend-test").error("backend file marker")
            files[0].flush()
            self.assertIn(
                "backend file marker",
                (Path(self.temp.name) / "logs" / "desktop.log").read_text(encoding="utf-8"),
            )
            try:
                raise RuntimeError("thread original")
            except RuntimeError as exc:
                threading.excepthook(
                    SimpleNamespace(
                        exc_type=type(exc),
                        exc_value=exc,
                        exc_traceback=exc.__traceback__,
                        thread=threading.current_thread(),
                    )
                )
            (entry,) = self.entries()
            self.assertIn("raise RuntimeError", entry["traceback"])
            self.assertIn("backend file marker", "\n".join(entry["recent_logs"]))
        finally:
            sys.excepthook, threading.excepthook = sys_hook, thread_hook
            for handler in list(root.handlers):
                if handler not in handlers:
                    root.removeHandler(handler)
                    handler.close()
            root.handlers[:] = handlers
            root.setLevel(old_level)

    def test_capture_thread_preserves_original_exception(self):
        original = OSError("capture original")
        capture = Mock(config=SimpleNamespace(fps=30))
        capture.read.side_effect = original
        factory, muxer = Mock(), Mock()
        pipeline = VideoPipeline(capture, factory, muxer)
        with self.assertRaises(OSError) as caught:
            pipeline.run()
        self.assertIs(caught.exception, original)
        factory.assert_not_called()
        capture.close.assert_called_once()
        muxer.close.assert_called_once()

    def test_codec_diagnostics_survive_cleanup(self):
        for codec_type in (FfmpegEncoderBase, FfmpegDecoderBase):
            codec = codec_type(Mock())
            proc = Mock(args=["ffmpeg.exe", "-codec", "test"])
            proc.poll.return_value = 7
            codec._proc = proc
            codec._stderr_tail.append("codec original")
            codec.close()
            self.assertIsNone(codec._proc)
            self.assertEqual(codec.diagnostics()["exit_code"], 7)
            self.assertIn("codec original", codec.diagnostics()["stderr"])

    def test_decoder_open_error_keeps_diagnostics(self):
        original = DecodeError("decoder original")
        decoder = Mock()
        decoder.open.side_effect = original
        decoder.diagnostics.return_value = {"command": ["ffmpeg.exe"], "exit_code": 8}
        stream = Mock()
        demuxer = Mock(streams=[stream])
        pipeline = ReceivePipeline(demuxer, Mock(return_value=decoder), Mock())
        with (
            patch(
                "backend.pipeline.receive_pipeline.detect_video_dimensions", return_value=(320, 240)
            ),
            self.assertRaises(DecodeError),
        ):
            pipeline._open_decoder([Mock(data=b"frame")])
        self.assertEqual(original.process_diagnostics["exit_code"], 8)
        decoder.close.assert_called_once()

    def test_media_failure_is_saved_before_runtime_cleanup(self):
        service = SessionService()
        original = DecodeError("decoder original", detail={"reason": "bad input"})
        original.process_diagnostics = {
            "command": ["ffmpeg.exe"],
            "exit_code": 9,
            "stderr": ["decoder stderr"],
        }
        pipeline = Mock()
        pipeline.run.side_effect = original
        pipeline.process_diagnostics = original.process_diagnostics
        runtime = Mock()
        runtime.get.side_effect = {"pipeline": pipeline}.get
        runtime.close.side_effect = lambda: self.assertEqual(len(self.entries()), 1)
        service._mode = "viewer"
        service.error_context = {"phase": "receiving", "peer": "100.1.2.3"}
        service._settings_snapshot = {"fps": 30}
        with (
            patch("frontend.desktop.service.prepare_environment", return_value=(None, None)),
            patch("frontend.desktop.service.build_receive_resources", return_value=runtime),
            patch.object(service, "_start_control_client"),
        ):
            service._run_viewer(_viewer_config(ViewerSettings()), ViewerSettings())
        (entry,) = self.entries()
        self.assertEqual(entry["process"]["exit_code"], 9)
        self.assertEqual(entry["context"]["codec"]["stderr"], ["decoder stderr"])
        self.assertIn("decoder original", entry["traceback"])
        self.assertEqual(entry["context"]["peer"], "[redacted]")
        self.assertEqual(service.error_context["peer"], "100.1.2.3")
        self.assertEqual(entry["context"]["role"], "viewer")
        self.assertTrue(service.failure_id)
        runtime.close.assert_called_once()

    def test_remote_diagnostics_keep_original_traceback_and_process(self) -> None:
        def source_failure() -> None:
            raise OSError(22, "source failure")

        try:
            source_failure()
        except OSError as exc:
            vars(exc)["process_diagnostics"] = {"exit_code": 22, "stderr": "original stderr"}
            details = error_report.error_details(exc)
            payload = error_report.remote_details(details)
        else:
            self.fail("Missing source failure")
        fault = error_report.save_error("remote failure", source="remote:host", remote=payload)
        (entry,) = self.entries()
        self.assertEqual(entry["fault_id"], fault)
        assert "remote" in entry
        self.assertIn("OSError", entry["remote"]["traceback"])
        self.assertIn("22", entry["remote"]["process"])
        self.assertIn("original stderr", entry["remote"]["process"])
        self.assertLessEqual(len(json.dumps(payload)), 9000)

    def test_circular_context_does_not_erase_original_failure(self) -> None:
        context: dict[str, object] = {}
        context["loop"] = context
        try:
            _pipe_failure()
        except OSError as exc:
            error_report.save_error(exc, context=context)
        (entry,) = self.entries()
        self.assertEqual(entry["message"], "original pipe failure")
        self.assertIn("OSError: original pipe failure", entry["traceback"])

    def test_remote_budget_keeps_an_exact_fit_and_omits_local_fields(self) -> None:
        available = 9000 - len(json.dumps({"message": ""}))
        message = "x" * available
        details = {"message": message, "context": "local"}
        self.assertEqual(error_report.remote_details(details), {"message": message})
        details["message"] += "中"
        payload = error_report.remote_details(details)
        self.assertLessEqual(len(json.dumps(payload)), 9000)
        self.assertTrue(payload["message"])
        self.assertNotIn("context", payload)

    def test_cancel_during_probe_preserves_existing_recording(self) -> None:
        service = SessionService()
        destination = self.root / "host.ts"
        destination.write_bytes(b"existing recording")
        worker: Future[threading.Thread] = Future()

        def cancel_probe(_config: AppConfig) -> tuple[None, None]:
            service.stop()
            worker.set_result(threading.current_thread())
            return None, None

        platform = SimpleNamespace(desktop_roles=("host",), is_windows=True, portal_mode="none")
        with (
            patch("frontend.desktop.service.detect", return_value=platform),
            patch("frontend.desktop.service._display_region", return_value=(0, 0, 1920, 1080)),
            patch("frontend.desktop.service.prepare_environment", side_effect=cancel_probe),
            patch("backend.bootstrap.build_capture"),
        ):
            service.start_host(HostSettings(transport="file", file_path=str(destination)))
            worker.result(timeout=3).join(timeout=3)
        self.assertFalse(service.running)
        self.assertEqual(service.mode, "")
        self.assertEqual(destination.read_bytes(), b"existing recording")
        self.assertEqual(self.entries(), [])


class _Entry(TypedDict):
    fault_id: str
    source: str
    version: str
    type: str
    code: str
    message: str
    traceback: str
    context: dict[str, object] | str
    detail: object
    remote: NotRequired[dict[str, str]]
    process: object
    recent_logs: list[str]

def _pipe_failure() -> None:
    message = "original pipe failure"
    raise OSError(message)

def _thread_failure() -> None:
    message = "thread original"
    raise RuntimeError(message)

class MediaFailureTests(unittest.TestCase):
    def test_capture_open_failure_cancels_changes_and_releases_all_resources(self) -> None:
        capture, muxer, video_filter, bus = Mock(), Mock(), Mock(), Mock()
        original = OSError("capture startup")
        capture.open.side_effect = original
        capture.close.side_effect = OSError("secondary close")
        pipeline = VideoPipeline(capture, Mock(), muxer, filters=[video_filter], bus=bus)
        pending = pipeline.request_update({"width": 640, "height": 480, "fps": 60})
        with raises(OSError, match="capture startup") as failure:
            pipeline.run()
        self.assertIs(failure.value, original)
        self.assertTrue(pending.cancelled())
        self.assertIn("secondary close", " ".join(original.__notes__))
        capture.close.assert_called_once_with()
        muxer.close.assert_called_once_with()
        video_filter.close.assert_called_once_with()
        self.assertEqual(bus.publish.call_args.args[0].reason, "failed")

    def test_encoder_failure_survives_diagnostics_and_cleanup_errors(self) -> None:
        capture = Mock(config=SimpleNamespace(fps=120))
        capture.read.return_value = Frame(data=bytes(16), width=2, height=2)
        encoder, muxer, video_filter = Mock(), Mock(), Mock()
        video_filter.process.return_value = capture.read.return_value
        original = EncodeError("original encode")
        encoder.encode.side_effect = original
        encoder.diagnostics.side_effect = OSError("diagnostics failed")
        encoder.close.side_effect = OSError("close failed")
        pipeline = VideoPipeline(
            capture,
            Mock(return_value=encoder),
            muxer,
            filters=[video_filter],
            queue_size=1,
        )
        with raises(EncodeError) as caught:
            pipeline.run(max_frames=3)
        self.assertIs(caught.value, original)
        self.assertIn("diagnostics failed", " ".join(original.__notes__))
        self.assertIn("close failed", " ".join(original.__notes__))
        self.assertIsNone(pipeline.encoder)
        encoder.flush.assert_not_called()
        encoder.close.assert_called_once_with()
        capture.close.assert_called_once_with()
        muxer.close.assert_called_once_with()
        video_filter.close.assert_called_once_with()

    def test_renderer_open_failure_preserves_cause_and_closes_source(self) -> None:
        renderer, demuxer = Mock(), Mock()
        original = ValueError("open renderer")
        renderer.open.side_effect = original
        renderer.close.side_effect = OSError("renderer cleanup")
        pipeline = ReceivePipeline(demuxer, Mock(), renderer)
        with raises(ValueError, match="open renderer") as caught:
            pipeline.run()
        self.assertIs(caught.value, original)
        renderer.close.assert_called_once_with()
        demuxer.close.assert_called_once_with()

    def test_capture_thread_preserves_original_exception(self) -> None:
        original = OSError("capture original")
        capture = Mock(config=SimpleNamespace(fps=30))
        capture.read.side_effect = original
        factory, muxer = Mock(), Mock()
        pipeline = VideoPipeline(capture, factory, muxer)
        with raises(OSError, match="capture original") as caught:
            pipeline.run()
        self.assertIs(caught.value, original)
        factory.assert_not_called()
        capture.close.assert_called_once()
        muxer.close.assert_called_once()

    def test_raw_video_rejects_incomplete_rows_without_writing_padding(self) -> None:
        encoder = FfmpegEncoderBase(StreamInfo(width=1, height=2))
        child = Mock(stdin=BytesIO(), stdout=BytesIO(), stderr=BytesIO())
        padded = b"blue" + b"pad!" + b"red!"
        frame = Frame(data=padded, width=1, height=2, linesize=8)
        with patch("subprocess.Popen", return_value=child), encoder:
            with raises(EncodeError, match="像素不完整"):
                encoder.encode(frame.with_data(padded[:-1]))
            self.assertEqual(child.stdin.getvalue(), b"")
            encoder.encode(frame)
            encoder.encode(frame.with_data(padded + b"pad!"))
            self.assertEqual(child.stdin.getvalue(), b"bluered!" * 2)

    def test_raw_rgb_rejects_mismatched_bytes_before_writing_the_next_frame(self) -> None:
        stream = StreamInfo(width=1, height=1, metadata={"pixel_format": "rgb"})
        child = Mock(stdin=BytesIO(), stdout=BytesIO(), stderr=BytesIO())
        with patch("subprocess.Popen", return_value=child), FfmpegEncoderBase(stream) as encoder:
            with raises(EncodeError, match="像素格式"):
                encoder.encode(Frame(b"bgra", width=1, height=1))
            encoder.encode(Frame(b"rgb", width=1, height=1, pixel_format=PixelFormat.RGB))
            self.assertEqual(child.stdin.getvalue(), b"rgb")
            command = encoder.diagnostics()["command"]
            if not isinstance(command, list):
                self.fail("encoder did not retain its FFmpeg command")
            self.assertEqual(command[command.index("-pix_fmt") + 1], "rgb24")

    def test_decoder_combines_short_reads_and_retains_separate_frames(self) -> None:
        class ShortReads(BytesIO):
            def readinto(self, buffer: Buffer, /) -> int:
                return super().readinto(memoryview(buffer)[:3])

        child = Mock(stdin=BytesIO(), stdout=ShortReads(b"abcdwxyz"), stderr=BytesIO())
        decoder = FfmpegDecoderBase(StreamInfo(width=1, height=1))
        with patch("subprocess.Popen", return_value=child), decoder:
            frames = decoder.flush()
        self.assertEqual([frame.data for frame in frames], [b"abcd", b"wxyz"])

    def test_reopen_rejects_a_reader_still_in_the_last_callback(self) -> None:
        decoder = FfmpegDecoderBase(StreamInfo(width=1, height=1))
        first = Mock(stdin=BytesIO(), stdout=BytesIO(b"old!late"), stderr=BytesIO())
        second = Mock(stdin=BytesIO(), stdout=BytesIO(b"new!"), stderr=BytesIO())
        entered: Future[threading.Thread] = Future()
        release = threading.Event()
        seen: list[bytes] = []

        def render(frame: Frame) -> None:
            seen.append(bytes(frame.data))
            entered.set_result(threading.current_thread())
            release.wait(5)

        decoder.output_callback = render
        with patch("subprocess.Popen", side_effect=[first, second]):
            decoder.open()
            reader = entered.result(timeout=2)
            previous = decoder.output_wait_ms
            try:
                # Simulate a bounded join expiring while the real callback is blocked.
                with patch.object(reader, "join", return_value=None):
                    decoder.close()
                with raises(CodecOpenError, match="读取线程尚未退出"):
                    decoder.open()
            finally:
                release.set()
                reader.join(timeout=2)
                decoder.close()
            self.assertFalse(reader.is_alive())
            decoder.output_callback = None
            with decoder:
                self.assertEqual([item.data for item in decoder.flush()], [b"new!"])
        self.assertEqual(seen, [b"old!"])
        self.assertEqual(len(previous), 1)
        self.assertIsNot(decoder.output_wait_ms, previous)

    def test_decoder_reopen_never_delivers_an_earlier_streams_output(self) -> None:
        decoder = FfmpegDecoderBase(StreamInfo(width=1, height=1))
        first = Mock(stdin=BytesIO(), stdout=BytesIO(b"old!"), stderr=BytesIO())
        second = Mock(stdin=BytesIO(), stdout=BytesIO(b"new!"), stderr=BytesIO())
        with patch("subprocess.Popen", side_effect=[first, second]):
            decoder.open()
            decoder.close()
            with decoder:
                self.assertEqual([image.data for image in decoder.flush()], [b"new!"])
        self.assertTrue(first.stdout.closed and second.stdout.closed)

    def test_decoder_reports_partial_final_frame_and_keeps_diagnostics(self) -> None:
        decoder = FfmpegDecoderBase(StreamInfo(width=1, height=1))
        child = Mock(stdin=BytesIO(), stdout=BytesIO(b"abc"), stderr=BytesIO(b"truncated"))
        child.poll.return_value = 1
        with (
            patch("subprocess.Popen", return_value=child),
            decoder,
            raises(DecodeError, match="解码输出帧不完整: 3/4"),
        ):
            decoder.flush()
        self.assertEqual(decoder.diagnostics()["stderr"], ["truncated"])
        self.assertTrue(child.stdout.closed and child.stderr.closed and child.stdin.closed)

    def test_codec_diagnostics_survive_cleanup(self) -> None:
        for codec_type in (FfmpegEncoderBase, FfmpegDecoderBase):
            codec = codec_type(StreamInfo(width=2, height=2))
            codec.codec = "h264"
            stdin, stdout, stderr = BytesIO(), BytesIO(), BytesIO(b"codec original\n")
            proc = Mock(
                args=["ffmpeg.exe", "-codec", "test"],
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
            )
            proc.poll.return_value = 7
            with (
                self.subTest(codec=codec_type),
                patch("subprocess.Popen", return_value=proc),
                codec,
            ):
                self.assertEqual(codec.diagnostics()["exit_code"], 7)
            self.assertTrue(stdin.closed and stdout.closed and stderr.closed)
            codec.close()
            proc.wait.assert_called_once()
            proc.poll.side_effect = AssertionError("closed codec retained the process")
            diagnostics = codec.diagnostics()
            self.assertEqual(diagnostics["exit_code"], 7)
            self.assertEqual(diagnostics["stderr"], ["codec original"])

    def test_reader_start_failure_closes_process_and_preserves_error(self) -> None:
        threading_start = threading.Thread.start
        for codec_type in (FfmpegEncoderBase, FfmpegDecoderBase):
            codec = codec_type(StreamInfo(width=2, height=2))
            codec.codec = "h264"
            failure = RuntimeError("reader startup failed")
            stdin, stdout, stderr = BytesIO(), BytesIO(), BytesIO(b"startup error\n")
            process = Mock(stdin=stdin, stdout=stdout, stderr=stderr)
            process.poll.return_value = 9

            def start(
                worker: threading.Thread,
                error: RuntimeError = failure,
            ) -> None:
                if worker.name.endswith("-out"):
                    raise error
                threading_start(worker)

            with (
                self.subTest(codec=codec_type),
                patch("subprocess.Popen", return_value=process),
                patch.object(threading.Thread, "start", start),
                raises(RuntimeError, match="reader startup failed") as caught,
            ):
                codec.open()
            self.assertIs(caught.value, failure)
            self.assertTrue(stdin.closed and stdout.closed and stderr.closed)
            self.assertEqual(codec.diagnostics()["stderr"], ["startup error"])
            codec.close()
            process.wait.assert_called_once()

    def test_decoder_open_error_keeps_diagnostics(self) -> None:
        original = DecodeError("decoder original")
        decoder = Mock()
        decoder.open.side_effect = original
        decoder.diagnostics.return_value = {"command": ["ffmpeg.exe"], "exit_code": 8}
        demuxer = Mock(streams=[StreamInfo(width=320, height=240)])
        demuxer.read.side_effect = [Packet(data=b"frame"), None]
        pipeline = ReceivePipeline(demuxer, Mock(return_value=decoder), Mock())
        with raises(DecodeError) as caught:
            pipeline.run()
        self.assertIs(caught.value, original)
        self.assertEqual(original.process_diagnostics["exit_code"], 8)
        decoder.close.assert_called_once()

if __name__ == "__main__":
    unittest.main()
