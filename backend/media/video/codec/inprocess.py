# Copyright (c) 2026 Elink contributors
"""In-process video codecs through PyAV."""

from __future__ import annotations

import time
from collections import deque
from fractions import Fraction
from importlib import import_module
from typing import TYPE_CHECKING, Protocol, TypeGuard

import av
from av.codec.context import Flags, ThreadType
from av.codec.hwaccel import HWAccel
from av.error import FFmpegError
from av.video.frame import PictureType
from av.video.reformatter import VideoReformatter

from backend.config.schema import VideoEncodeConfig
from backend.errors.codec import CodecOpenError, DecodeError, EncodeError
from backend.media.frame import Frame, FrameDomain
from backend.media.lifecycle import PendingUpdate, media_resources
from backend.media.packet import Packet
from backend.media.timebase import TIMEBASE_90K

from .base import BaseDecoder, BaseEncoder
from .probe import detect_video_dimensions

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from concurrent.futures import Future
    from subprocess import Popen
    from threading import Event

    from backend.media.frame import TextureOwner
    from backend.media.stream import StreamInfo

    from .d3d11_encoder import TextureEncoder


_DiagnosticValue = str | int | list[str] | None

_HARDWARE_SUFFIXES = ("_nvenc", "_qsv", "_amf")
_UNSPECIFIED_COLORSPACE = 2
_REFRESH_INTERVAL = 3
_RATE_DELTA = 0.2
_LOAD_WINDOWS = 2


class _AmfDelegate(Protocol):
    """FFmpeg AMF fallback, including the process hooks used by the probe."""

    @property
    def process(self) -> Popen[bytes] | None: ...

    force_keyframe: bool
    target_bitrate: int

    def open(self) -> None: ...
    def close(self) -> None: ...
    def encode(self, frame: Frame) -> list[Packet]: ...
    def flush(self) -> list[Packet]: ...
    def diagnostics(self) -> Mapping[str, _DiagnosticValue]: ...
    def stderr_text(self) -> str: ...


def _is_texture_owner(owner: object) -> TypeGuard[TextureOwner]:
    # Only a D3D11 texture lease among Frame owners has the shared readback event.
    return hasattr(owner, "failed") and hasattr(owner, "lock")


def _video_context(context: av.CodecContext) -> av.VideoCodecContext:
    # Names from the registry are dynamic, so PyAV only promises CodecContext.
    if not isinstance(context, av.VideoCodecContext):
        message = f"{context.name} is not a video codec"
        raise TypeError(message)
    return context


def _restore_colors(image: av.VideoFrame, context: av.VideoCodecContext) -> None:
    if (
        image.colorspace == _UNSPECIFIED_COLORSPACE
        and context.colorspace != _UNSPECIFIED_COLORSPACE
    ):
        image.colorspace = context.colorspace
    if image.color_range == 0 and context.color_range in {1, 2}:
        image.color_range = context.color_range


class InprocessDecoder(BaseDecoder):
    """Decode to owned BGRA buffers or borrowed PyAV planes."""

    def __init__(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig | None = None,
        *,
        implementation: str | None = None,
    ) -> None:
        """Select software decoding unless a hardware implementation is specified."""
        super().__init__(stream)
        self.config = config or VideoEncodeConfig()
        self.codec = stream.codec.value
        self.name = implementation or (
            self.codec if self.codec in {"h264", "hevc"} else f"{self.codec}_pyav"
        )
        self.hardware = implementation is not None
        self.implementation = implementation
        self._dimensions: tuple[int, int] | None = None
        self._context: av.VideoCodecContext | None = None
        self.output_callback: Callable[[Frame], None] | None = None
        self.native_output = False
        self._reset_timings()

    def _reset_timings(self) -> None:
        self.decode_ms: deque[float] = deque(maxlen=4096)
        self.convert_ms: deque[float] = deque(maxlen=4096)

    def _create_context(self) -> av.VideoCodecContext:
        implementation = self.implementation or self.codec
        if self.codec == "av1" and not self.hardware:
            implementation = "libdav1d" if "libdav1d" in av.codecs_available else "libaom-av1"
        context = _video_context(av.CodecContext.create(implementation, "r"))
        if not self.hardware:
            context.thread_count = 4
            context.thread_type = ThreadType.SLICE
        elif self.name.endswith("_cuvid"):
            context.options = {"surfaces": "8", "delay": "0", "deint": "weave"}
        context.flags |= Flags.low_delay
        context.open()
        return context

    def open(self) -> None:
        """Open the selected decoder with low-delay settings.

        Raises:
            CodecOpenError: PyAV could not create or open the decoder.

        """
        try:
            self._context = self._create_context()
        except Exception as exc:
            message = f"无法打开 {self.name}"
            raise CodecOpenError(message, detail=str(exc)) from exc
        if not self._opened:
            # A resolution switch reopens the context within the same run.
            if self._dimensions is not None:
                self._reset_timings()
            self._dimensions = (self.stream.width, self.stream.height)
            self._opened = True

    def decode(self, packet: Packet) -> list[Frame]:
        """Decode one packet, reopening hardware when a keyframe changes size.

        Returns:
            Available frames, or an empty list when delivered by callback.

        Raises:
            DecodeError: The decoder is closed or FFmpeg rejected the packet.

        """
        if self._context is None:
            message = "解码器尚未打开"
            raise DecodeError(message)
        if self.hardware and packet.keyframe:
            self._check_dimensions(packet)
        encoded = av.Packet(packet.data)
        encoded.pts, encoded.dts = packet.pts, packet.dts
        encoded.time_base = Fraction(packet.timebase.num, packet.timebase.den)
        return self._decode(self._context, encoded)

    def _check_dimensions(self, packet: Packet) -> None:
        dimensions = detect_video_dimensions(packet.data, packet.codec)
        if dimensions and dimensions != self._dimensions:
            self._context = None
            self.open()
            self._dimensions = dimensions

    def _decode(self, context: av.VideoCodecContext, packet: av.Packet | None) -> list[Frame]:
        started = time.perf_counter()
        try:
            decoded = context.decode(packet)
        except FFmpegError as exc:
            message = f"{self.name} 解码失败"
            raise DecodeError(message, detail=str(exc)) from exc
        self.decode_ms.append((time.perf_counter() - started) * 1000)
        result: list[Frame] = []
        for image in decoded:
            started = time.perf_counter()
            if self.hardware:
                _restore_colors(image, context)
            frame = Frame.from_av(image, native=self.native_output)
            frame.stream_id = self.stream.stream_id
            self.convert_ms.append((time.perf_counter() - started) * 1000)
            if self.output_callback is not None:
                self.output_callback(frame)
            else:
                result.append(frame)
        return result

    def flush(self) -> list[Frame]:
        """Drain the decoder.

        Returns:
            Remaining frames that were not delivered by callback.

        """
        if self._context is None:
            return []
        return self._decode(self._context, None)

    def reset(self, _packet: Packet, /) -> None:
        """Discard buffered pictures before the caller submits the recovery packet."""
        if self._context is not None:
            self._context.flush_buffers()

    def close(self) -> None:
        """Release the decoder without invalidating outstanding frames."""
        self._context = None
        super().close()

    def diagnostics(self) -> dict[str, str | int | bool | None]:
        """Describe the selected decoder.

        Returns:
            Backend, hardware flag and active thread count, if open.

        """
        return {
            "backend": self.name,
            "hardware": self.hardware,
            "threads": self._context.thread_count if self._context is not None else None,
        }


class InprocessEncoder(BaseEncoder):
    """Encode video in-process without rawvideo pipes."""

    def __init__(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig,
        *,
        amf_adapter: int | None = None,
        delegate: _AmfDelegate | None = None,
        replacement: Callable[[StreamInfo, VideoEncodeConfig], BaseEncoder] | None = None,
    ) -> None:
        """Bind the verified adapter route and the factory for worker-side switches."""
        super().__init__(stream)
        self.config = config
        self.name = config.encoder
        self.codec = stream.codec.value
        self._context: av.VideoCodecContext | None = None
        self._amf_adapter = amf_adapter
        self._delegate = delegate
        self._replacement = replacement
        self.force_keyframe = False
        self.target_bitrate = config.bitrate_kbps * 1000
        self._last_refresh: float | None = None
        self._reformatter = VideoReformatter()
        self.convert_ms: float | None = None
        self.codec_ms: float | None = None
        self.applied_bps: int | None = None
        self._texture: TextureEncoder | None = None
        self.texture_error: str | None = None
        self.frame_route = "cpu"
        self._texture_window: float | None = None
        self._texture_bytes = 0
        self._texture_load: deque[float] = deque(maxlen=_LOAD_WINDOWS)
        self._updates: PendingUpdate[tuple[StreamInfo, VideoEncodeConfig]] = PendingUpdate()

    def request_update(self, stream: StreamInfo, config: VideoEncodeConfig) -> Future[None]:
        """Queue a switch to be committed by the worker on a keyframe.

        Returns:
            A future completed on adoption or failed with the candidate's error.

        """
        return self._updates.submit((stream, config))

    @property
    def process(self) -> Popen[bytes] | None:
        """Expose the active fallback process to the same watchdog as direct FFmpeg routes."""
        return self._delegate.process if self._delegate is not None else None

    @property
    def supports_on_demand_keyframes(self) -> bool:
        """Indicate support for explicit refresh requests on both routes."""
        return True

    def open(self) -> None:
        """Prepare the encoder, delaying PyAV open until the first frame supplies colors.

        Raises:
            CodecOpenError: Route setup failed.

        """
        try:
            if self._delegate is not None:
                self._delegate.open()
            else:
                self._context = self._create_context()
        except Exception as exc:
            message = f"无法打开 {self.name}"
            raise CodecOpenError(message, detail=str(exc)) from exc
        self._updates.reopen()
        self._opened = True

    def _create_context(self) -> av.VideoCodecContext:
        accel = None
        if self._amf_adapter is not None:
            accel = HWAccel(
                "d3d11va",
                device=str(self._amf_adapter),
                allow_software_fallback=False,
            )
        context = _video_context(av.CodecContext.create(self.name, "w", hwaccel=accel))
        context.width, context.height = self.stream.width, self.stream.height
        context.pix_fmt = "yuv420p"
        if self.name.endswith(_HARDWARE_SUFFIXES) and any(
            fmt.name == "nv12" for fmt in context.codec.video_formats or ()
        ):
            context.pix_fmt = "nv12"
        context.time_base = Fraction(TIMEBASE_90K.num, TIMEBASE_90K.den)
        context.framerate = Fraction(self.stream.framerate or 30).limit_denominator(1000)
        context.bit_rate = self.target_bitrate
        context.gop_size = self.config.gop
        if self.config.on_demand_keyframes:
            context.gop_size = -1 if self.name == "libsvtav1" else 2**31 - 1
        context.max_b_frames = 0
        if self.name in {"libx264", "libx265", "libsvtav1"}:
            context.thread_count = 4
        context.options = self._options(context.framerate)
        return context

    def _options(self, framerate: Fraction) -> dict[str, str]:
        rate = max(300000, round(2 * self.target_bitrate / float(framerate)))
        options = {"maxrate": str(self.target_bitrate), "bufsize": str(rate)}
        if self.codec == "h264":
            if self.config.h264_baseline_31:
                options.update(profile="baseline", level="3.1")
            else:
                options.update(profile="high", level="5.2")
        if self.name.endswith("_nvenc"):
            options.update(
                preset="p1",
                tune="ull",
                zerolatency="1",
                delay="0",
                rc="cbr",
                **{"rc-lookahead": "0", "forced-idr": "1"},
            )
        elif self.name.endswith("_amf"):
            options.update(usage="ultralowlatency", quality="speed", rc="cbr")
            if self.config.on_demand_keyframes:
                options["preanalysis"] = "0"
        elif self.name.endswith("_qsv"):
            options.update(preset="veryfast", async_depth="1", look_ahead="0")
            if self.config.on_demand_keyframes:
                options.update(adaptive_i="0", forced_idr="1")
        else:
            self._software_options(options)
        return options

    def _software_options(self, options: dict[str, str]) -> None:
        on_demand = self.config.on_demand_keyframes
        if self.name in {"libx264", "libx265"}:
            options.update(preset="ultrafast", tune="zerolatency")
            if on_demand:
                options["forced-idr"] = "1"
        if self.name == "libx264":
            options["x264-params"] = "scenecut=0:repeat-headers=1"
            if on_demand:
                options["x264-params"] += ":keyint=infinite"
        elif self.name == "libx265":
            options["x265-params"] = "bframes=0:rc-lookahead=0:repeat-headers=1:pools=4"
            if on_demand:
                options["x265-params"] += ":keyint=-1:scenecut=0:open-gop=0:frame-threads=1"
        elif self.name == "libsvtav1":
            options.update(preset="12", **{"svtav1-params": "lp=4:pred-struct=1"})
            if on_demand:
                options["svtav1-params"] += ":keyint=-1:scd=0:force-key-frames=1"

    def _close_texture(self) -> None:
        if self._texture is not None:
            self._texture.close()
            self._texture = None
            self.force_keyframe = True

    def _refresh_due(self, current: int, rate: int, now: float) -> bool:
        return (
            self._last_refresh is not None
            and abs(current - rate) >= current * _RATE_DELTA
            and now - self._last_refresh >= _REFRESH_INTERVAL
        )

    def _texture_rate(self, start: float) -> int:
        budget = self.config.bitrate_kbps * 1000
        rate = min(budget, self.target_bitrate)
        # Sparse desktop traffic is application-limited. Don't reset NVENC to
        # the REMB floor unless the source is actually producing that much data.
        if self._texture_window is None:
            self._texture_window = start
        elif start - self._texture_window >= 1:
            self._texture_load.append(self._texture_bytes * 8 / (start - self._texture_window))
            self._texture_window, self._texture_bytes = start, 0
        if len(self._texture_load) < _LOAD_WINDOWS or min(self._texture_load) < rate * 0.75:
            return min(budget, max(rate, self._texture.bitrate if self._texture else budget))
        return rate

    def _encode_texture(self, frame: Frame) -> list[Packet]:
        # WGC owns the lease; its lock prevents retirement during native submission.
        owner = frame.owner
        if not _is_texture_owner(owner):
            message = "NVENC requires a D3D11 texture"
            raise EncodeError(message)
        with owner.lock:
            if owner.retired:
                return []
            start = time.perf_counter()
            rate = self._texture_rate(start)
            if owner.failed.is_set():
                return []
            try:
                packets = self._submit_texture(frame, owner.failed, rate, start)
            except (OSError, AttributeError) as exc:
                self._close_texture()
                self.texture_error = str(exc)
                owner.failed.set()
                self.force_keyframe = True
                return []
            return packets

    def _create_texture(self, frame: Frame, rate: int) -> TextureEncoder:
        bridge = import_module(".d3d11_encoder", __package__)
        encoder: type[TextureEncoder] = bridge.TextureEncoder
        gop = 0 if self.config.on_demand_keyframes else self.config.gop
        return encoder(frame, self.stream, rate, gop)

    def _submit_texture(
        self,
        frame: Frame,
        generation: Event,
        rate: int,
        start: float,
    ) -> list[Packet]:
        if self.name != "h264_nvenc" or (frame.width, frame.height) != (
            self.stream.width,
            self.stream.height,
        ):
            message = "Texture requires same-size H.264 NVENC"
            raise OSError(message)
        if self._texture is not None and (
            self._texture.generation is not generation
            or self._refresh_due(self._texture.bitrate, rate, start)
        ):
            self._close_texture()
        if self._texture is None:
            self._texture = self._create_texture(frame, rate)
            self._last_refresh = start
        packets = self._texture.encode(frame, force=self.force_keyframe)
        self._texture_bytes += sum(p.size for p in packets)
        self.applied_bps = self._texture.bitrate
        self.frame_route = "d3d11-nv12-nvenc" if self._texture.converted else "d3d11-nvenc"
        self.force_keyframe = False
        self.convert_ms, self.codec_ms = 0.0, (time.perf_counter() - start) * 1000
        return packets

    def _try_update(self, frame: Frame) -> list[Packet] | None:
        pending = self._updates.take()
        if pending is None:
            return None
        (stream, config), future = pending
        try:
            packets = self._encode_replacement(stream, config, frame)
        except Exception as exc:
            future.set_exception(exc)
            if not self._opened:
                raise
            return None
        future.set_result(None)
        return packets

    def _encode_replacement(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig,
        frame: Frame,
    ) -> list[Packet]:
        factory = self._replacement if self._replacement is not None else InprocessEncoder
        with media_resources() as resources:
            candidate = factory(stream, config)
            resources.callback(candidate.close)
            replacement, packets = self._first_keyframe(candidate, frame)
            self._adopt(replacement, stream, config)
            resources.pop_all()
        return packets

    @staticmethod
    def _first_keyframe(
        candidate: BaseEncoder,
        frame: Frame,
    ) -> tuple[InprocessEncoder, list[Packet]]:
        if not isinstance(candidate, InprocessEncoder):
            message = "切换需要进程内编码器"
            raise TypeError(message)
        candidate.open()
        candidate.force_keyframe = True
        packets = candidate.encode(frame)
        if not any(p.keyframe for p in packets):
            message = "新编码器未生成关键帧"
            raise RuntimeError(message)
        return candidate, packets

    def _adopt(
        self,
        replacement: InprocessEncoder,
        stream: StreamInfo,
        config: VideoEncodeConfig,
    ) -> None:
        # Retire the old codec, not the worker's pending update slot.
        self._close_routes()
        self._context = replacement._context
        self._texture, replacement._texture = replacement._texture, None
        self._texture_window, self._texture_bytes = None, 0
        self._texture_load.clear()
        self.frame_route = replacement.frame_route
        self._amf_adapter, self._delegate = replacement._amf_adapter, replacement._delegate
        self.config, self.stream, self.name = config, stream, config.encoder
        self.target_bitrate = config.bitrate_kbps * 1000
        self.convert_ms, self.codec_ms = replacement.convert_ms, replacement.codec_ms
        self.applied_bps = replacement.applied_bps
        self._last_refresh = time.monotonic()
        self.force_keyframe = False
        self._opened = True

    def encode(self, frame: Frame) -> list[Packet]:
        """Apply pending changes and dispatch the frame to its active route.

        Returns:
            Available packets, possibly empty while capture switches to readback.

        Raises:
            EncodeError: No CPU encoder is open for the supplied CPU frame.

        """
        updated = self._try_update(frame)
        if updated is not None:
            return updated
        if frame.domain == FrameDomain.D3D11:
            return self._encode_texture(frame)
        self._close_texture()
        self.frame_route = "readback-hardware" if self.name.endswith(_HARDWARE_SUFFIXES) else "cpu"
        if self._delegate is not None:
            self._delegate.force_keyframe = self.force_keyframe
            self._delegate.target_bitrate = self.target_bitrate
            self.force_keyframe = False
            return self._delegate.encode(frame)
        context = self._context
        if context is None:
            message = "编码器尚未打开"
            raise EncodeError(message)
        image = self._prepare_image(context, frame)
        self._apply_rate(context, image)
        started = time.perf_counter()
        packets = context.encode(image)
        self.codec_ms = (time.perf_counter() - started) * 1000
        return self._packets(packets)

    def _prepare_image(self, context: av.VideoCodecContext, frame: Frame) -> av.VideoFrame:
        started = time.perf_counter()
        image = self._reformatter.reformat(
            frame.to_av(),
            width=self.stream.width,
            height=self.stream.height,
            format=context.pix_fmt,
        )
        self.convert_ms = (time.perf_counter() - started) * 1000
        if image.colorspace in {1, 5, 6}:
            context.colorspace = image.colorspace
        if image.color_range in {1, 2}:
            context.color_range = image.color_range
        if not context.is_open:
            context.open()
        return image

    def _apply_rate(self, context: av.VideoCodecContext, image: av.VideoFrame) -> None:
        requested = self.force_keyframe
        rate = min(self.config.bitrate_kbps * 1000, self.target_bitrate)
        on_demand_nvenc = self.config.on_demand_keyframes and self.name.endswith("_nvenc")
        if on_demand_nvenc:
            requested = self._nvenc_refresh(context.bit_rate, rate, requested=requested)
        image.pict_type = PictureType.I if requested else PictureType.NONE
        if requested:
            self.force_keyframe = False
        # NVENC reconfigures bitrate by forcing an IDR; combine it with a requested refresh.
        if requested or not on_demand_nvenc:
            context.bit_rate = rate
        self.applied_bps = context.bit_rate

    def _nvenc_refresh(self, current: int | None, rate: int, *, requested: bool) -> bool:
        # Coalesce estimates, but never delay an explicit PLI.
        now = time.monotonic()
        if current and self._refresh_due(current, rate, now):
            requested = True
        if self._last_refresh is None or requested:
            self._last_refresh = now
        return requested

    def _packets(self, packets: Iterable[av.Packet]) -> list[Packet]:
        return [
            Packet(
                data=bytes(p),
                pts=p.pts,
                dts=p.dts,
                codec=self.stream.codec,
                timebase=TIMEBASE_90K,
                keyframe=p.is_keyframe,
            )
            for p in packets
        ]

    def flush(self) -> list[Packet]:
        """Drain the active encoder without opening an unused context.

        Returns:
            Any delayed output packets.

        """
        if self._delegate is not None:
            return self._delegate.flush()
        return (
            self._packets(self._context.encode(None))
            if self._context is not None and self._context.is_open
            else []
        )

    def close(self) -> None:
        """Release both routes and cancel any pending update."""
        self._updates.close()
        self._close_routes()

    def _close_routes(self) -> None:
        self._context = None
        super().close()
        with media_resources() as resources:
            if self._delegate is not None:
                resources.callback(self._delegate.close)
            self._close_texture()

    def diagnostics(self) -> dict[str, _DiagnosticValue]:
        """Describe the current encoding route.

        Returns:
            Backend, bitrate, adapter and any delegate process details.

        """
        details: dict[str, _DiagnosticValue] = {}
        if self._delegate is not None:
            details.update(self._delegate.diagnostics())
        details.update(
            backend=self.name,
            bitrate=self.target_bitrate,
            implementation="ffmpeg" if self._delegate is not None else "pyav",
            adapter=self._amf_adapter,
        )
        return details

    def stderr_text(self) -> str:
        """Read fallback diagnostics for a failed probe.

        Returns:
            FFmpeg output, or an empty string for the in-process route.

        """
        return self._delegate.stderr_text() if self._delegate is not None else ""
