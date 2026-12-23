# Copyright (c) 2026 Elink contributors
"""Vectorized video-filter regressions for color conversion and scaling."""

import sys
import unittest
import zlib
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from av import VideoFrame

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests._raises import raises

from backend.control_channel.protocol import ControlCommand
from backend.media.frame import Frame, PixelFormat
from backend.media.pipes import write_all, write_video_frame
from backend.media.timebase import Timebase
from backend.media.video.codec.framing import first_mb_in_slice
from backend.media.video.cursor.capture import CursorState
from backend.media.video.cursor.overlay import CursorOverlay
from backend.media.video.filter.colorspace import ColorSpaceConverter
from backend.media.video.filter.crop import Crop
from backend.media.video.filter.framerate import FrameRateAdapter
from backend.media.video.filter.pixel_format import PixelFormatConverter
from backend.media.video.filter.rotate import Rotate
from backend.media.video.filter.scaler import Scaler
from backend.media.video.render.image_sink import ImageSinkRenderer, encode_png
from frontend.dev_server import DevServer


class _PreviewServer(DevServer):
    def _broadcast(self, command: ControlCommand) -> None:
        self.reply = command

    def configure(self, **values: object) -> ControlCommand:
        self._on_message(ControlCommand(name="set_preview", args=values))
        return self.reply


class PreviewSettingsTests(unittest.TestCase):
    def test_invalid_updates_leave_the_last_accepted_preview_intact(self) -> None:
        server = _PreviewServer()
        accepted = server.configure(fps="2.5", width="320")
        self.assertEqual(accepted.args, {"preview_fps": 2.5, "preview_width": 320})
        for invalid in (0, -1, True, None, "inf", "nan", 10**400):
            with self.subTest(fps=invalid):
                self.assertEqual(server.configure(fps=invalid, width=640).name, "error")
                self.assertEqual((server.preview_fps, server.preview_width), (2.5, 320))
        for width in (1, False, 4.5, None, "bad"):
            with self.subTest(width=width):
                self.assertEqual(server.configure(fps=3, width=width).name, "error")
                self.assertEqual((server.preview_fps, server.preview_width), (2.5, 320))
        self.assertEqual(server.configure(width=2).args, {"preview_fps": 2.5, "preview_width": 2})

    def test_invalid_preview_settings_fail_before_listening(self) -> None:
        with raises(ValueError, match="预览宽度"):
            DevServer(preview_width=1)
        for fps in (float("nan"), float("inf"), -1, 0, True, 10**400):
            with self.subTest(fps=fps), raises(ValueError, match="预览帧率"):
                DevServer(preview_fps=fps)


class VideoFilterTests(unittest.TestCase):
    def test_colorspace_round_trip_preserves_dimensions_and_alpha(self) -> None:
        width, height = 4, 2
        pixels = bytes(
            channel
            for y in range(height)
            for x in range(width)
            for channel in (x * 31 + y * 47,) * 3 + (255,)
        )
        source = Frame(data=pixels, width=width, height=height)

        encoded = ColorSpaceConverter(PixelFormat.YUV420P).process(source)
        decoded = ColorSpaceConverter(PixelFormat.BGRA).process(encoded)

        self.assertEqual((encoded.width, encoded.height), (width, height))
        self.assertEqual(encoded.pixel_format, PixelFormat.YUV420P)
        self.assertEqual((decoded.width, decoded.height), (width, height))
        self.assertEqual(decoded.pixel_format, PixelFormat.BGRA)
        self.assertEqual(decoded.data[3::4], bytes([255]) * (width * height))
        self.assertLessEqual(max(abs(a - b) for a, b in zip(pixels, decoded.data, strict=True)), 1)

    def test_odd_yuv_edges_repeat_the_last_pixel(self) -> None:
        red = bytes((0, 0, 255, 255))
        black = bytes((0, 0, 0, 255))
        frame = Frame(data=black * 8 + red, width=3, height=3)
        padded = Frame(data=black * 8 + (black * 2 + red * 2) * 2, width=4, height=4)
        encoder = ColorSpaceConverter(PixelFormat.YUV420P, matrix="bt601")

        converted = encoder.process(frame)
        decoded = ColorSpaceConverter(PixelFormat.BGRA, matrix="bt601").process(converted)

        self.assertEqual(converted.data[:9], bytes(8) + b"\x4c")
        self.assertEqual(converted.data[9:], encoder.process(padded).data[16:])
        self.assertEqual(decoded.data[:8], black * 2)
        self.assertGreaterEqual(decoded.data[-2], 253)

    def test_colorspace_reads_padded_bgra_rows(self) -> None:
        width, height, stride = 2, 2, 12
        rows = (
            bytes((0, 0, 255, 255, 0, 0, 255, 255)) + b"pad!",
            bytes((255, 0, 0, 255, 255, 0, 0, 255)) + b"pad!",
        )
        frame = Frame(data=b"".join(rows), width=width, height=height, linesize=stride)

        converted = ColorSpaceConverter(PixelFormat.YUV420P, matrix="bt601").process(frame)

        self.assertEqual(len(converted.data), width * height * 3 // 2)
        self.assertEqual(converted.data[:4], bytes((76, 76, 29, 29)))

    def test_bilinear_scaling_matches_pixel_center_interpolation(self) -> None:
        pixels = bytes(
            channel
            for y in range(2)
            for x in range(2)
            for channel in (x * 100, y * 100, (x + y) * 50, 255)
        )
        frame = Frame(data=pixels, width=2, height=2)

        scaled = Scaler(3, 3, bilinear=True).process(frame)

        self.assertEqual((scaled.width, scaled.height), (3, 3))
        center = 4 * (scaled.width + 1)
        self.assertEqual(scaled.data[center : center + 4], bytes((50, 50, 50, 255)))
        self.assertEqual(scaled.data[:4], pixels[:4])
        self.assertEqual(scaled.data[-4:], pixels[-4:])


class MediaBufferTests(unittest.TestCase):
    def test_h264_slice_header_with_emulation_prevention_and_large_payload(self) -> None:
        # ue(v) contains 31 leading zeroes, the stop bit and 31 suffix bits.
        nal = b"\x41\0\0\x03\0\x01\0\0\x03\0\x02" + b"\xff" * 8192
        self.assertEqual(first_mb_in_slice(nal), 2**31)
        self.assertEqual(first_mb_in_slice(b"\x41\0\0\x03\0"), -1)

    def test_writer_rejects_no_progress_and_invalid_byte_counts(self) -> None:
        class BrokenSink:
            def __init__(self, count: int | None) -> None:
                self.count = count

            def write(self, _chunk: memoryview) -> int | None:
                return self.count

        for count in (None, 0, -1, 4):
            with self.subTest(count=count), raises(OSError, match="写入长度无效"):
                write_all(BrokenSink(count), b"abc")

    def test_writer_checks_the_remaining_buffer_after_a_short_write(self) -> None:
        class OverreportingSink:
            def __init__(self) -> None:
                self.chunks: list[bytes] = []

            def write(self, chunk: memoryview) -> int:
                self.chunks.append(bytes(chunk))
                return 2

        sink = OverreportingSink()
        with raises(OSError, match="写入长度无效"):
            write_all(sink, b"abc")
        self.assertEqual(sink.chunks, [b"abc", b"c"])

    def test_memoryview_writer_handles_partial_and_noncontiguous_writes(self) -> None:
        class PartialSink:
            def __init__(self) -> None:
                self.data = bytearray()

            def write(self, chunk: memoryview) -> int:
                length = min(3, len(chunk))
                self.data.extend(chunk[:length])
                return length

        sink = PartialSink()
        write_all(sink, memoryview(b"abcdefghij")[::2])

        self.assertEqual(sink.data, b"acegi")

    def test_strided_pixels_and_typed_views_use_byte_lengths(self) -> None:
        pixels = bytes((1, 2, 3, 4, 5, 6, 7, 8))
        interleaved = bytearray(2 * len(pixels))
        interleaved[::2] = pixels
        frame = Frame(memoryview(interleaved)[::2], width=2, height=1)
        self.assertEqual(frame.to_av().to_ndarray().tobytes(), pixels)
        typed = frame.with_data(memoryview(pixels).cast("H", shape=(2, 2)))
        self.assertEqual(typed.size, len(pixels))
        self.assertEqual(typed.to_av().to_ndarray().tobytes(), pixels)


class FrameTimingTests(unittest.TestCase):
    def test_rate_grid_drops_early_frames_without_drifting(self) -> None:
        source = Frame(bytes(4), width=1, height=1, pts=500)
        adapter = FrameRateAdapter(24)
        self.assertIs(adapter.process(source), source)
        early = source.with_data(source.data, pts=2000)
        self.assertIs(adapter.process(early), source)
        ticks = (3500, 5000, 6500, 8000, 9500, 11000, 12500)
        output = [adapter.process(source.with_data(source.data, pts=pts)).pts for pts in ticks]
        self.assertEqual(output, [500, 5000, 5000, 8000, 8000, 8000, 12500])
        self.assertEqual(adapter.stats["dropped"], 5)

    def test_rate_grid_survives_rounding_and_resets_on_discontinuity(self) -> None:
        adapter = FrameRateAdapter(30, allow_duplicate=True)
        source = Frame(bytes(4), width=1, height=1, timebase=Timebase.milliseconds())
        for pts in (0, 33, 67, 100, 133, 167, 200):
            current = source.with_data(source.data, pts=pts)
            self.assertIs(adapter.process(current), current)
        self.assertEqual(adapter.process(source.with_data(source.data, pts=221)).pts, 200)
        # A backward jump can still be later than the last emitted image.
        self.assertEqual(adapter.process(source.with_data(source.data, pts=215)).pts, 215)
        resized = source.with_data(bytes(8), pts=216, width=2, linesize=8)
        self.assertIs(adapter.process(resized), resized)
        changed = resized.with_data(resized.data, pts=9000, timebase=Timebase.mpegts())
        self.assertEqual(adapter.duplicate_if_needed(changed), [changed])
        self.assertIs(adapter.process(changed), changed)
        adapter.close()
        self.assertIs(adapter.process(source), source)

    def test_rate_grid_rejects_invalid_targets(self) -> None:
        for rate in (float("nan"), float("inf"), 0, -1):
            with self.subTest(rate=rate), raises(ValueError, match="目标帧率"):
                FrameRateAdapter(rate)

    def test_red_blue_swap_keeps_transparency_and_ignores_row_padding(self) -> None:
        pixels = bytes((10, 20, 30, 0, 40, 50, 60, 123))
        padded = pixels[:4] + b"pad!" + pixels[4:] + b"pad!"
        source = Frame(padded, width=1, height=2, linesize=8, pts=111)
        rgba = PixelFormatConverter(PixelFormat.RGBA).process(source)
        self.assertEqual(rgba.data, bytes((30, 20, 10, 0, 60, 50, 40, 123)))
        self.assertEqual((rgba.linesize, rgba.pts, rgba.pixel_format), (4, 111, PixelFormat.RGBA))
        restored = PixelFormatConverter(PixelFormat.BGRA).process(rgba)
        self.assertEqual(restored.data, pixels)
        self.assertEqual(encode_png(rgba), encode_png(source))
        self.assertEqual(rgba.to_av().format.name, "rgba")
        self.assertEqual(rgba.bgra().data, pixels)
        self.assertEqual(Scaler(1, 1).process(rgba).data, pixels[:4])

    def test_duplicate_grid_uses_rounded_ticks_and_never_crosses_streams(self) -> None:
        clock = Timebase.milliseconds()
        source = Frame(bytes(4), width=1, height=1, timebase=clock, pts=10)
        adapter = FrameRateAdapter(30, allow_duplicate=True)
        adapter.process(source)
        changed = source.with_data(b"next", pts=210, stream_id=1)
        self.assertEqual(adapter.duplicate_if_needed(changed), [changed])
        later = source.with_data(b"next", pts=210)
        emitted = adapter.duplicate_if_needed(later)
        self.assertEqual([item.pts for item in emitted], [43, 77, 110, 143, 210])
        self.assertEqual([item.data for item in emitted[:-1]], [source.data] * 4)
        self.assertIs(emitted[-1], later)


class PixelLayoutTests(unittest.TestCase):
    def test_padded_final_row_can_omit_unused_tail_bytes(self) -> None:
        frame = Frame(b"bluepad!red!", width=1, height=2, linesize=8)
        self.assertEqual(frame.to_av().to_ndarray().tobytes(), b"bluered!")
        self.assertEqual(Rotate(180).process(frame).data, b"red!blue")
        with raises(ValueError, match="像素不完整"):
            frame.with_data(frame.data, linesize=3).packed_pixels()

    def test_native_and_flat_yuv_write_only_visible_bytes_without_retiming(self) -> None:
        for layout in (PixelFormat.YUV420P, PixelFormat.NV12):
            image = VideoFrame(3, 3, layout.value)
            image.pts = 47
            expected = bytearray()
            for index, plane in enumerate(image.planes):
                width = 3 if index == 0 else (4 if layout is PixelFormat.NV12 else 2)
                row = bytes(range(10 * index, 10 * index + width))
                plane.update(row.ljust(plane.line_size, b"!") * plane.height)
                expected.extend(row * plane.height)
            native = Frame.from_av(image, native=True, pts=100)
            flat = Frame(expected, width=3, height=3, pixel_format=layout)
            with self.subTest(layout=layout), BytesIO() as sink:
                write_video_frame(sink, native)
                write_video_frame(sink, flat)
                with raises(ValueError, match="像素不完整"):
                    write_video_frame(sink, flat.with_data(expected[:-1]))
                self.assertEqual(sink.getvalue(), expected * 2)
                self.assertEqual(image.pts, 47)

    def test_native_yuv_duplicates_retain_all_planes_and_skip_padding(self) -> None:
        image = VideoFrame(3, 3, "yuv420p")
        for plane, value in zip(image.planes, (80, 128, 128), strict=True):
            row = bytes([value]) * plane.width + bytes(plane.line_size - plane.width)
            plane.update(row * plane.height)
        source = Frame.from_av(image, native=True, pts=0)
        adapter = FrameRateAdapter(30, allow_duplicate=True)
        adapter.process(source)
        duplicate, current = adapter.duplicate_if_needed(source.with_data(source.data, pts=6000))
        self.assertEqual((duplicate.pts, current.pts), (3000, 6000))
        decoded = ColorSpaceConverter(PixelFormat.BGRA).process(duplicate)
        expected = bytes((80, 80, 80, 255)) * 9
        self.assertLessEqual(
            max(abs(a - b) for a, b in zip(expected, decoded.data, strict=True)),
            1,
        )
        self.assertIsNone(decoded.owner)

    def test_padded_rows_survive_rotation_crop_and_rgb_conversion(self) -> None:
        a, b, c, d = (bytes((level, 5, 6, 255)) for level in range(4))
        data = memoryview(a + b + b"pad!" + c + d + b"pad!")
        frame = Frame(data, width=2, height=2, linesize=12, pts=42)
        self.assertEqual(Crop(0, 0, 2, 2).process(frame).data, a + b + c + d)
        self.assertEqual(Rotate(90).process(frame).data, c + a + d + b)
        self.assertEqual(Rotate(180).process(frame).data, d + c + b + a)
        self.assertEqual(Rotate(270).process(frame).data, b + d + a + c)
        rgb = PixelFormatConverter(PixelFormat.RGB).process(frame)
        self.assertEqual(rgb.data, bytes((6, 5, 0, 6, 5, 1, 6, 5, 2, 6, 5, 3)))
        self.assertEqual((rgb.pts, rgb.linesize), (42, 6))

    def test_image_sink_serializes_visible_rgb_only(self) -> None:
        frame = Frame(b"\x01\x02\x03\xffpad!" * 2, width=1, height=2, linesize=8)
        with TemporaryDirectory() as folder, ImageSinkRenderer(folder) as sink:
            path = sink.render(frame)
            if path is None:
                self.fail("image sink did not write the frame")
            png = path.read_bytes()
        self.assertEqual(encode_png(frame), png)
        start = png.index(b"IDAT") + 4
        self.assertEqual(zlib.decompress(png[start:]), b"\x00\x03\x02\x01" * 2)

    def test_missing_cursor_bitmap_preserves_input(self) -> None:
        frame = Frame(bytes(4), width=1, height=1)
        pointer = CursorState(0, 0, width=1, height=1)
        self.assertIs(CursorOverlay().composite(frame, pointer), frame)

    def test_nearest_scaling_ignores_row_padding(self) -> None:
        frame = Frame(
            data=bytes((1, 2, 3, 4, 5, 6, 7, 8, 90, 91, 92, 93))
            + bytes((11, 12, 13, 14, 15, 16, 17, 18, 94, 95, 96, 97)),
            width=2,
            height=2,
            linesize=12,
        )

        scaled = Scaler(1, 1).process(frame)

        self.assertEqual(scaled.data, bytes((1, 2, 3, 4)))


if __name__ == "__main__":
    unittest.main()
