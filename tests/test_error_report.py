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
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from backend.errors.codec import DecodeError, EncodeError
from backend.logging.logger import get_logger
from backend.media.video.codec.base import FfmpegDecoderBase, FfmpegEncoderBase
from backend.pipeline.receive_pipeline import ReceivePipeline
from backend.pipeline.video_pipeline import VideoPipeline
from frontend.desktop import error_report
from frontend.desktop.paths import error_dir
from frontend.desktop.service import SessionService, ViewerSettings, _viewer_config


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


if __name__ == "__main__":
    unittest.main()
