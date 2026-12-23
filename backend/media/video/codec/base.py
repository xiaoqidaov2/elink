# Copyright (c) 2026 Elink contributors
"""Video codec interfaces and shared FFmpeg backends.

codec 层不感知平台框架，只依赖本文件的抽象：

- 编码器：``Frame`` -> ``Packet``
- 解码器：``Packet`` -> ``Frame``

具体后端（``libx264`` / ``h264_nvenc`` / ``h264_qsv`` ...）由
``registry/codec_registry.py`` 结合 ``codec/probe.py`` 的探测结果选型。

本文件同时提供 ``FfmpegEncoderBase`` / ``FfmpegDecoderBase``：它们把「用 ffmpeg
子进程做算法、用 Python 做搬运」的通用逻辑收在一处，各后端文件只声明自己
对应哪个 ffmpeg 编码器名，从而保证所有后端的行为（切包、时间戳、错误处理）一致。
"""

from __future__ import annotations

import queue
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from contextlib import suppress
from importlib import import_module
from io import BufferedReader
from typing import TYPE_CHECKING, Self, cast

from typing_extensions import override

from backend.config.schema import VideoEncodeConfig
from backend.errors.codec import CodecOpenError, DecodeError, EncodeError
from backend.logging.logger import get_logger
from backend.media.frame import Frame, FrameDomain, PixelFormat
from backend.media.lifecycle import PendingUpdate, media_resources
from backend.media.packet import Packet
from backend.media.pipes import (
    READ_CHUNK,
    check_codec_readers,
    close_device_process,
    close_input,
    codec_readers,
    open_media_process,
    write_all,
    write_video_frame,
)
from backend.media.stream import CodecId, StreamInfo
from backend.media.timebase import Timebase

from .framing import VideoFramer
from .recovery import RecoveryPoint

if TYPE_CHECKING:
    from collections.abc import Callable
    from concurrent.futures import Future
    from io import FileIO
    from typing import IO

    from av.container.input import InputContainer

    from backend.media.pipes import MediaProcess

    from .probe import ProbeResult

    _Candidate = tuple["BaseDecoder", Future[None], float]

_Diagnostics = dict[str, list[str] | int | None]

logger = get_logger(__name__)
DEFAULT_DRAIN_TIMEOUT = 0.05


def _resolve_ffmpeg_path(path: str) -> str:
    from .probe import resolve_ffmpeg_path

    return resolve_ffmpeg_path(path)


class SwitchableDecoder:
    """Keep the current decoder until a replacement produces a keyframe."""

    def __init__(self, decoder: BaseDecoder) -> None:
        """Wrap an already opened decoder on its worker thread."""
        self.current = decoder
        self._pending: PendingUpdate[Callable[[], BaseDecoder]] = PendingUpdate()
        self._recovery = RecoveryPoint()
        self._candidate: _Candidate | None = None

    def __getattr__(self, name: str) -> object:
        """Delegate backend-specific attributes to the active decoder.

        Returns:
            The requested attribute of the currently active decoder.

        """
        return getattr(self.current, name)

    def request_switch(self, factory: Callable[[], BaseDecoder]) -> Future[None]:
        """Queue a factory for the next independently decodable packet.

        Returns:
            A future completed after the replacement produces its first frame.

        """
        return self._pending.submit(factory)

    @property
    def switching(self) -> bool:
        """Indicate a queued or running replacement."""
        return self._candidate is not None or self._pending.waiting

    @property
    def stream(self) -> StreamInfo:
        """Describe the active decoder, even while a candidate is starting."""
        return self.current.stream

    def flush(self) -> list[Frame]:
        """Drain the active decoder.

        Returns:
            Buffered frames from the decoder that owns the output.

        """
        return self.current.flush()

    def decode(self, packet: Packet) -> list[Frame]:
        """Feed the current decoder until a candidate can take over.

        Returns:
            Decoded frames, excluding frames sent directly to the output callback.

        """
        self._recovery.observe(packet)
        candidate_packet = packet
        if self._candidate is None and self._pending.waiting:
            recovery = self._recovery.recover(packet)
            if recovery is not None:
                self._start_candidate()
                candidate_packet = recovery
        if self._candidate is not None:
            frames = self._try_candidate(self._candidate, candidate_packet)
            # An empty list means the callback already received the new frames.
            if frames is not None:
                return frames
        return self.current.decode(packet)

    def _start_candidate(self) -> None:
        update = self._pending.take()
        if update is None:
            return
        factory, future = update
        try:
            replacement = self._open_candidate(factory)
        except Exception as exc:
            logger.debug("候选解码器打开失败", exc_info=True)
            future.set_exception(exc)
        else:
            self._candidate = replacement, future, time.monotonic() + 3

    def _open_candidate(self, factory: Callable[[], BaseDecoder]) -> BaseDecoder:
        with media_resources() as resources:
            replacement = factory()
            resources.callback(replacement.close)
            replacement.native_output = getattr(self.current, "native_output", False)
            replacement.open()
            resources.pop_all()
        return replacement

    def _try_candidate(self, candidate: _Candidate, packet: Packet) -> list[Frame] | None:
        replacement, future, deadline = candidate
        try:
            self._check_deadline(deadline)
            frames = replacement.decode(packet)
        except Exception as exc:
            logger.debug("候选解码器首帧失败", exc_info=True)
            self._candidate = None
            _discard_candidate(replacement, exc)
            future.set_exception(exc)
            return None
        if not frames:
            return None
        self._candidate = None
        callback: Callable[[Frame], None] | None = getattr(self.current, "output_callback", None)
        try:
            self._commit_candidate(replacement, callback)
        except Exception as exc:
            future.set_exception(exc)
            raise
        future.set_result(None)
        if callback is None:
            return frames
        for frame in frames:
            callback(frame)
        return []

    def _commit_candidate(
        self,
        replacement: BaseDecoder,
        callback: Callable[[Frame], None] | None,
    ) -> None:
        with media_resources() as resources:
            resources.callback(replacement.close)
            if hasattr(replacement, "output_callback"):
                replacement.output_callback = callback
            self.current.close()
            resources.pop_all()
        self.current = replacement

    @staticmethod
    def _check_deadline(deadline: float) -> None:
        if time.monotonic() >= deadline:
            message = "等待新解码器首帧超时"
            raise DecodeError(message)

    def close(self) -> None:
        """Close both decoders and cancel requests that have not started."""
        self._pending.close()
        with media_resources() as resources:
            if self._candidate is not None:
                replacement, future, _deadline = self._candidate
                self._candidate = None
                resources.callback(replacement.close)
                future.set_exception(DecodeError("解码器切换已停止"))
            self.current.close()


def _discard_candidate(decoder: BaseDecoder, failure: Exception) -> None:
    try:
        decoder.close()
    except Exception as cleanup:
        logger.debug("候选解码器释放失败", exc_info=True)
        failure.add_note(f"释放候选解码器失败: {cleanup!r}")


# ---------------------------------------------------------------- 接口
class _Codec(ABC):
    """A backend owned by a single media worker."""

    name: str = ""
    codec: str = ""
    hardware: bool = False

    def __init__(self, stream: StreamInfo) -> None:
        """Bind the stream without allocating backend resources."""
        self.stream = stream
        self._opened = False

    @abstractmethod
    def open(self) -> None:
        """Allocate backend resources or raise ``CodecOpenError`` on failure."""

    def close(self) -> None:
        """Mark the backend closed after releasing its resources."""
        self._opened = False

    def __enter__(self) -> Self:
        """Open this backend for the duration of the worker's context.

        Returns:
            The opened backend.

        """
        self.open()
        return self

    def __exit__(self, *_exc_info: object) -> None:
        """Close the backend without suppressing worker errors."""
        self.close()


class BaseEncoder(_Codec):
    """Encode frames on a single worker without sharing state across threads."""

    @abstractmethod
    def encode(self, frame: Frame) -> list[Packet]:
        """Submit one frame and return any packets currently available."""

    @abstractmethod
    def flush(self) -> list[Packet]:
        """Drain remaining packets once at the end of the stream."""


class BaseDecoder(_Codec):
    """Decode packets on a single worker."""

    # Optional hooks: keep hasattr checks meaningful for decoders without them.
    native_output: bool
    output_callback: Callable[[Frame], None] | None

    @abstractmethod
    def decode(self, packet: Packet) -> list[Frame]:
        """Submit one packet and return any frames currently available."""

    @abstractmethod
    def flush(self) -> list[Frame]:
        """Drain remaining frames once at the end of the stream."""


# ---------------------------------------------------------------- 通用后端
class _FfmpegBackend(_Codec):
    """Own one process and its output readers for either video direction."""

    def __init__(self, stream: StreamInfo, config: VideoEncodeConfig | None = None) -> None:
        """Reserve no OS resources until the worker opens the codec."""
        super().__init__(stream)
        self.config = config or VideoEncodeConfig()
        self._proc: MediaProcess | None = None
        self._diagnostics: _Diagnostics = {}
        self._reader: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=40)
        self._reader_error: str | None = None

    @staticmethod
    def _probe(ffmpeg_path: str) -> ProbeResult:
        probe = import_module(".probe", __package__)
        result: ProbeResult = probe.probe_ffmpeg(ffmpeg_path)
        return result

    @property
    def process(self) -> MediaProcess | None:
        """The active child, available to the validation watchdog during startup."""
        return self._proc

    def _check_closed(self) -> None:
        if self._proc is not None:
            message = "FFmpeg 进程已启动"
            raise CodecOpenError(message)
        check_codec_readers(self._reader, self._stderr_thread)

    def _start_process(self, cmd: list[str]) -> None:
        logger.debug("启动 FFmpeg 后端(%s): %s", self.name, " ".join(cmd))
        self._diagnostics = {"command": cmd, "exit_code": None}
        self._stderr_tail.clear()
        self._reader_error = None
        try:
            proc = open_media_process(cmd, mode="codec")
        except (OSError, ValueError) as exc:
            message = "无法启动 ffmpeg，请检查 encode.ffmpeg_path"
            raise CodecOpenError(message, detail=str(exc)) from exc

        self._proc = proc
        with media_resources() as resources:
            resources.callback(self.close)
            self._reader, self._stderr_thread = codec_readers(
                proc,
                f"{self.name}-",
                self._read_loop,
                self._stderr_tail,
            )
            self._stderr_thread.start()
            self._reader.start()
            self._opened = True
            resources.pop_all()

    @abstractmethod
    def _read_loop(self, stdout: IO[bytes]) -> None:
        """Read the selected codec's output format until EOF."""

    def stderr_text(self) -> str:
        """Collect bounded error details for a codec failure.

        Returns:
            Recent diagnostic lines or an explicit indication of empty output.

        """
        return " | ".join(self._stderr_tail.copy()) or "无 stderr 输出"

    def diagnostics(self) -> _Diagnostics:
        """Inspect FFmpeg without consuming its output.

        Returns:
            The live command, exit code and stderr tail, or the saved shutdown snapshot.

        """
        snapshot = self._diagnostics.copy()
        if (proc := self._proc) is not None:
            code = proc.poll()
            reader = self._stderr_thread
            if code is not None and reader is not None and reader.ident is not None:
                reader.join(timeout=0.2)
            snapshot.update(exit_code=code, stderr=list(self._stderr_tail.copy()))
        return snapshot

    def _finish_output(self, proc: MediaProcess) -> None:
        close_input(proc)
        if self._reader is not None:
            self._reader.join(timeout=10)
            if self._reader.is_alive():
                self._reader_error = "等待 FFmpeg 输出结束超时"
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=2)

    def close(self) -> None:
        """Stop writers, let readers drain, then retain the final process diagnostics."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        self._opened = False
        readers = self._reader, self._stderr_thread
        try:
            close_device_process(proc, capture=False, timeout=5, readers=readers, join_timeout=2)
        finally:
            self._diagnostics.update(exit_code=proc.poll(), stderr=list(self._stderr_tail.copy()))


class FfmpegEncoderBase(_FfmpegBackend, BaseEncoder):
    """Encode video through an FFmpeg subprocess.

    ``Frame -> rawvideo -> ffmpeg -> Annex-B / IVF 分帧 -> Packet``

    子类只需声明：

    - ``ffmpeg_encoder``：ffmpeg 的 ``-c:v`` 名字
    - ``codec`` / ``hardware``
    - 需要时覆盖 :meth:`video_args` 补充后端专属参数
    """

    ffmpeg_encoder: str = ""
    #: 该后端是否支持 ``-preset``
    preset_supported: bool = True
    #: 该后端是否支持 ``-tune``（仅 x264/x265 有）
    tune: str | None = None
    #: 额外的固定参数，例如 ``(("-x264-params", "aud=1:repeat-headers=1"),)``
    private_params: tuple[tuple[str, str], ...] = ()

    @classmethod
    def available(cls, ffmpeg_path: str = "ffmpeg") -> bool:
        """Check hardware implementations against the selected FFmpeg build.

        Returns:
            True for software backends or an advertised hardware interface.

        """
        if not cls.hardware:
            return True
        return cls._probe(ffmpeg_path).has_encoder(cls.ffmpeg_encoder)

    def __init__(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig | None = None,
    ) -> None:
        """Prepare per-worker queues and timing state before starting FFmpeg."""
        super().__init__(stream, config)
        # The AMF reader wakes a blocked encoder with None on demux failure.
        self._out: queue.Queue[Packet | None] = queue.Queue()
        self._pts_lock = threading.Lock()
        self._pending_pts: deque[int] = deque()
        self._timestamp = Timebase.mpegts()
        self._input_format = PixelFormat.BGRA.av_name

    def _raw_format(self) -> str:
        layout = str(self.stream.metadata.get("pixel_format", "bgra"))
        return PixelFormat(layout).av_name if layout in {"rgb", "bgr"} else layout

    # ---- 参数 ----
    def video_args(self) -> list[str]:
        """Build the codec-specific part of the FFmpeg command.

        Returns:
            Arguments starting at ``-c:v``, including the output pixel format.

        """
        cfg = self.config
        args = [
            "-c:v",
            self.ffmpeg_encoder or cfg.encoder,
            "-b:v",
            f"{cfg.bitrate_kbps}k",
            "-g",
            str(cfg.gop),
            "-bf",
            str(cfg.max_b_frames),
        ]
        if self.codec == "h264" and cfg.h264_baseline_31:
            args += ["-profile:v", "baseline", "-level:v", "3.1"]
        if self.preset_supported:
            args += ["-preset", "veryfast" if "_qsv" in self.name else cfg.preset]
        if self.tune:
            args += ["-tune", self.tune]
        for key, value in self.private_params:
            args += [key, value]
        if self.codec == "av1" and self.name == "libsvtav1" and cfg.realtime:
            args += ["-svtav1-params", "tune=0:scd=0:pred-struct=1:lookahead=0", "-preset", "12"]
        args += ["-pix_fmt", "vaapi" if self.name.endswith("_vaapi") else cfg.pix_fmt]
        return args

    def stream_format(self) -> str:
        """Choose the elementary stream format consumed by the framer.

        Returns:
            The FFmpeg output format for ``-f``.

        """
        return {
            CodecId.H264.value: "h264",
            CodecId.H265.value: "hevc",
            CodecId.AV1.value: "ivf",
        }.get(self.codec, "h264")

    # ---- 生命周期 ----
    def open(self) -> None:
        """Start the encoder and its output readers.

        Raises:
            CodecOpenError: The input dimensions are invalid or FFmpeg cannot start.

        """
        self._check_closed()
        cfg = self.config
        width, height = self.stream.width, self.stream.height
        if width <= 0 or height <= 0:
            message = f"编码器缺少有效分辨率: {width}x{height}"
            raise CodecOpenError(message)

        fps = self.stream.framerate or 30.0
        self._input_format = self._raw_format()

        cmd = [
            _resolve_ffmpeg_path(cfg.ffmpeg_path),
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            *self.device_args(),
            "-f",
            "rawvideo",
            "-pix_fmt",
            self._input_format,
            "-video_size",
            f"{width}x{height}",
            "-framerate",
            f"{fps:g}",
            "-i",
            "pipe:0",
            "-an",
            *self.video_args(),
            "-f",
            self.stream_format(),
            "pipe:1",
        ]
        self._pending_pts.clear()
        if not self._out.empty():
            self._out = queue.Queue()
        self._start_process(cmd)

    def device_args(self) -> list[str]:
        """Select a device before the raw input is opened.

        Returns:
            The render node for VA-API, otherwise no device arguments.

        """
        if self.name.endswith("_vaapi"):
            return ["-vaapi_device", "/dev/dri/renderD128"]
        return []

    # ---- 主路径 ----
    def encode(self, frame: Frame) -> list[Packet]:
        """Write a raw frame and collect ready output without blocking on a packet.

        Returns:
            Packets already emitted by the reader.

        Raises:
            EncodeError: The encoder is closed, dimensions differ or the pipe failed.

        """
        proc = self._proc
        if proc is None or proc.stdin is None:
            message = "编码器尚未打开"
            raise EncodeError(message)

        if (
            not frame.is_video
            or frame.width != self.stream.width
            or frame.height != self.stream.height
        ):
            message = "帧尺寸与编码器配置不一致"
            raise EncodeError(
                message,
                detail=f"{frame.width}x{frame.height} != {self.stream.width}x{self.stream.height}",
            )

        if (frame.pixel_format or PixelFormat.BGRA).av_name != self._input_format:
            message = "帧像素格式与编码器配置不一致"
            raise EncodeError(message, detail=f"{frame.pixel_format} != {self._input_format}")

        with self._pts_lock:
            self._pending_pts.append(frame.rescaled_pts(self._timestamp))

        try:
            write_video_frame(proc.stdin, frame)
        except (OSError, ValueError) as exc:
            with self._pts_lock:
                self._pending_pts.pop()
            message = str(exc) if isinstance(exc, ValueError) else "编码进程异常退出"
            raise EncodeError(message, detail=f"{exc}; stderr: {self.stderr_text()}") from exc

        return self._drain()

    def flush(self) -> list[Packet]:
        """Signal EOF and wait for delayed encoder output.

        Returns:
            Remaining packets in output order.

        Raises:
            EncodeError: The output reader failed.

        """
        if self._proc is None:
            return []
        self._finish_output(self._proc)

        output = self._drain()
        if self._reader_error:
            raise EncodeError(self._reader_error, detail=self.stderr_text())
        return output

    # ---- 内部 ----
    def _drain(self) -> list[Packet]:
        output: list[Packet] = []
        failed = False
        while True:
            try:
                packet = self._out.get_nowait()
            except queue.Empty:
                break
            if packet is None:
                failed = True
            else:
                output.append(packet)
        if failed:
            message = "AMF 编码进程已退出"
            raise EncodeError(message, detail=self.stderr_text())
        return output

    def _read_loop(self, stdout: IO[bytes]) -> None:
        framer = VideoFramer(self.codec)
        frame_duration = self._timestamp.ticks(1.0 / (self.stream.framerate or 30.0))

        try:
            while chunk := stdout.read(READ_CHUNK):
                for access_unit in framer.push(chunk):
                    self._emit(access_unit, frame_duration)
            for access_unit in framer.flush():
                self._emit(access_unit, frame_duration)
        except Exception as exc:  # 读线程内异常留给 flush 抛出
            self._reader_error = f"读取编码输出失败: {exc}"
            logger.exception("%s 输出读取失败", self.name)

    def _emit(self, access_unit: bytes, duration: int) -> None:
        with self._pts_lock:
            pts = self._pending_pts.popleft() if self._pending_pts else 0
        self._out.put(
            Packet(
                data=access_unit,
                codec=CodecId(self.codec),
                timebase=self._timestamp,
                pts=pts,
                dts=pts,
                duration=duration,
                stream_id=self.stream.stream_id,
            ),
        )


class FfmpegAmfEncoder(FfmpegEncoderBase):
    """Device-bound AMF fallback with one framed output packet per input frame."""

    def __init__(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig,
        adapter_index: int,
    ) -> None:
        """Bind the adapter selected by the AMF route probe."""
        super().__init__(stream, config)
        self.adapter_index = adapter_index
        self.force_keyframe = False
        self.target_bitrate = config.bitrate_kbps * 1000
        self._sent_frame = False

    @override
    def _raw_format(self) -> str:
        return PixelFormat.BGRA.av_name

    @override
    def device_args(self) -> list[str]:
        """Bind uploads to the probed adapter.

        Returns:
            D3D11 initialization and filter device arguments.

        """
        return [
            "-init_hw_device",
            f"d3d11va=amf_gpu:{self.adapter_index}",
            "-filter_hw_device",
            "amf_gpu",
        ]

    def video_args(self) -> list[str]:
        """Adapt the encoder arguments for framed AMF output.

        Returns:
            Upload, rate control and per-packet flushing arguments.

        """
        args = super().video_args()
        args[args.index("-pix_fmt") + 1] = "d3d11"
        args[args.index("-b:v") + 1] = str(
            min(self.target_bitrate, self.config.bitrate_kbps * 1000),
        )
        if self.config.on_demand_keyframes:
            args[args.index("-g") + 1] = str(2**31 - 1)
        return ["-vf", "format=nv12,hwupload", *args, "-flush_packets", "1", "-write_index", "0"]

    @override
    def stream_format(self) -> str:
        """Preserve packet boundaries for immediate output.

        Returns:
            The NUT container name used by the reader.

        """
        return "nut"

    def encode(self, frame: Frame) -> list[Packet]:
        """Restart on a requested refresh and wait for the current frame.

        Returns:
            Output packets including the submitted frame.

        Raises:
            EncodeError: No packet arrived in time or the reader exited.

        """
        if self.force_keyframe and self._sent_frame:
            self.close()
            self.open()
        self.force_keyframe = False
        self._sent_frame = True
        output = super().encode(frame.bgra())
        if output:
            return output
        try:
            packet = self._out.get(timeout=2)
        except queue.Empty as exc:
            message = "AMF 编码未输出当前帧"
            raise EncodeError(message, detail=self.stderr_text()) from exc
        if packet is None:
            message = "AMF 编码进程已退出"
            raise EncodeError(message, detail=self.stderr_text())
        return [packet]

    def _read_loop(self, stdout: IO[bytes]) -> None:
        av = import_module("av")

        class Pipe:
            read = staticmethod(stdout.read)

        try:
            with av.open(
                Pipe(),
                mode="r",
                format="nut",
                buffer_size=4096,
                options={
                    "probesize": "32",
                    "analyzeduration": "1",
                    "fpsprobesize": "0",
                },
            ) as container:
                self._demux_packets(container)
        except Exception as exc:
            logger.debug("AMF 编码输出读取失败", exc_info=True)
            self._reader_error = str(exc)
            self._out.put(None)

    def _demux_packets(self, container: InputContainer) -> None:
        stream = container.streams.video[0]
        headers = stream.codec_context.extradata or b""
        for packet in container.demux(stream):
            if not packet.size:
                continue
            with self._pts_lock:
                pts = self._pending_pts.popleft()
            data = (headers if packet.is_keyframe else b"") + bytes(packet)
            self._out.put(
                Packet(
                    data=data,
                    codec=self.stream.codec,
                    pts=pts,
                    dts=pts,
                    timebase=self._timestamp,
                    keyframe=packet.is_keyframe,
                ),
            )


class FfmpegDecoderBase(_FfmpegBackend, BaseDecoder):
    """Decode video through an FFmpeg subprocess.

    ``Packet(Annex-B / OBU) -> ffmpeg -> rawvideo -> Frame``

    输出像素格式固定 BGRA。时间戳按「第 N 个输出帧对应第 N 个输入包」映射，
    因此要求码流没有 B 帧重排序。
    """

    #: ffmpeg 解码器名；None 表示让 ffmpeg 自动选择
    ffmpeg_decoder: str | None = None
    #: 输入基本流格式
    input_format: str = "h264"
    #: 额外输入参数（例如硬件解码需要的 ``-hwaccel``）
    input_args: tuple[str, ...] = ()

    @classmethod
    def available(cls, ffmpeg_path: str = "ffmpeg") -> bool:
        """Check hardware implementations against the selected FFmpeg build.

        Returns:
            True for software backends or an advertised hardware interface.

        """
        if not cls.hardware:
            return True
        # VA-API probes the hardware backend but invokes the generic decoder.
        return cls._probe(ffmpeg_path).has_decoder(cls.name)

    #: 输出侧滤镜链，例如 VA-API 的 ``("hwdownload", "format=bgra")``：
    #: 硬件解码出来的是显存帧，必须显式下载到 CPU 才能交给 ``Frame``
    video_filters: tuple[str, ...] = ()

    def __init__(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig | None = None,
    ) -> None:
        """Prepare per-worker queues and timing state before starting FFmpeg."""
        super().__init__(stream, config)
        self._frames: queue.Queue[Frame] = queue.Queue(maxsize=1 if self.config.realtime else 0)
        self._pts_lock = threading.Lock()
        self._pending_pts: deque[tuple[int, float]] = deque()
        self._output_ready = threading.Condition(self._pts_lock)
        self._aborted = False
        self._max_pending_frames = 4
        self._frame_size = 0
        self._timebase = Timebase.mpegts()
        self.output_callback: Callable[[Frame], None] | None = None
        self.output_wait_ms: deque[float] = deque(maxlen=4096)
        self._discard_before_pts: int | None = None

    def open(self) -> None:
        """Start the decoder and its fixed-size BGRA output reader.

        Raises:
            CodecOpenError: The output dimensions are invalid or FFmpeg cannot start.

        """
        self._check_closed()
        width, height = self.stream.width, self.stream.height
        if width <= 0 or height <= 0:
            message = f"解码器缺少有效分辨率: {width}x{height}"
            raise CodecOpenError(message)
        self._frame_size = width * height * 4
        self._timebase = Timebase.mpegts()

        decoder_name = self.codec if self.name.endswith("_vaapi") else self.ffmpeg_decoder
        decode_args = ["-c:v", decoder_name] if decoder_name else []
        filters = (
            ("hwdownload", "format=nv12", "format=bgra")
            if self.name.endswith("_vaapi")
            else self.video_filters
        )
        filter_args = ["-vf", ",".join(filters)] if filters else []
        realtime_args = (
            [
                "-probesize",
                "32",
                "-analyzeduration",
                "100000",
                "-fpsprobesize",
                "0",
                "-flags",
                "low_delay",
                *([] if self.hardware else ["-threads", "4", "-thread_type", "slice"]),
            ]
            if self.config.realtime
            else []
        )
        cmd = [
            _resolve_ffmpeg_path(self.config.ffmpeg_path),
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            *self.input_args,
            *realtime_args,
            *decode_args,
            "-f",
            self.input_format,
            "-i",
            "pipe:0",
            "-an",
            *filter_args,
            "-threads",
            "1",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "bgra",
            "pipe:1",
        ]
        self._reset_output()
        self._start_process(cmd)

    def _reset_output(self) -> None:
        self._pending_pts.clear()
        if self._reader is not None:
            self.output_wait_ms = deque(maxlen=self.output_wait_ms.maxlen)
        if not self._frames.empty():
            self._frames = queue.Queue(maxsize=self._frames.maxsize)
        self._aborted = False
        self._discard_before_pts = None

    def decode(self, packet: Packet) -> list[Frame]:
        """Submit one packet, limiting in-flight frames in realtime mode.

        Returns:
            Ready frames not delivered through the callback.

        Raises:
            DecodeError: The decoder is unavailable, stalled or stopped.

        """
        proc = self._proc
        if proc is None or proc.stdin is None:
            message = "解码器尚未打开"
            raise DecodeError(message)
        if self._reader_error:
            raise DecodeError(self._reader_error, detail=self.stderr_text())

        self._queue_pts(packet.pts)

        try:
            write_all(proc.stdin, packet.data)
        except (OSError, ValueError) as exc:
            message = "解码进程异常退出"
            raise DecodeError(message, detail=f"{exc}; stderr: {self.stderr_text()}") from exc

        return self._drain(wait=None if self.config.realtime else DEFAULT_DRAIN_TIMEOUT)

    def flush(self) -> list[Frame]:
        """Signal EOF and wait for delayed decoder output.

        Returns:
            Frames still in the output queue.

        Raises:
            DecodeError: The output reader failed.

        """
        if self._proc is None:
            return []
        self._finish_output(self._proc)

        frames = self._drain(wait=None)
        if self._reader_error:
            raise DecodeError(self._reader_error, detail=self.stderr_text())
        return frames

    def abort(self) -> None:
        """Wake blocked producers and request immediate process termination."""
        with self._output_ready:
            self._aborted = True
            self._output_ready.notify_all()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            with suppress(OSError):
                proc.terminate()

    def reset(self, packet: Packet) -> None:
        """Discard delayed output preceding the supplied recovery point."""
        # The supplied SPS/PPS + IDR (or sequence header + keyframe) resets the
        # codec's reference state in-band. Keep the process and its startup cost.
        self._discard_before_pts = packet.pts

    # ---- 内部 ----
    def _queue_pts(self, pts: int | None) -> None:
        with self._output_ready:
            if self._aborted:
                message = "解码已停止"
                raise DecodeError(message)
            if self.config.realtime and len(self._pending_pts) >= self._max_pending_frames:
                ready = self._output_ready.wait_for(self._can_submit_or_stopped, timeout=5)
                if not ready or self._aborted or self._reader_error:
                    message = "解码输出停滞或已停止"
                    raise DecodeError(message, detail=self.stderr_text())
            self._pending_pts.append((pts or 0, time.perf_counter()))

    def _can_submit_or_stopped(self) -> bool:
        return (
            len(self._pending_pts) < self._max_pending_frames
            or self._aborted
            or bool(self._reader_error)
        )

    def _drain(self, wait: float | None) -> list[Frame]:
        frames: list[Frame] = []
        while True:
            try:
                if wait is None or frames:
                    data = self._frames.get_nowait()
                else:
                    data = self._frames.get(timeout=wait)
            except queue.Empty:
                break
            frames.append(data)
        return frames

    def _build_frame(self, data: bytes) -> Frame:
        with self._output_ready:
            pts, entered = (
                self._pending_pts.popleft() if self._pending_pts else (0, time.perf_counter())
            )
            self._output_ready.notify_all()
        self.output_wait_ms.append((time.perf_counter() - entered) * 1000)
        return Frame(
            data=data,
            timebase=self._timebase,
            pts=pts,
            width=self.stream.width,
            height=self.stream.height,
            pixel_format=PixelFormat.BGRA,
            domain=FrameDomain.CPU,
            stream_id=self.stream.stream_id,
        )

    def _read_loop(self, stdout: IO[bytes]) -> None:
        try:
            self._read_frames(stdout)
        except Exception as exc:
            self._reader_error = f"读取解码输出失败: {exc}"
            logger.exception("%s 解码输出读取失败", self.name)
            with self._output_ready:
                self._output_ready.notify_all()

    def _read_frames(self, pipe: IO[bytes]) -> None:
        # Only the fixed-size rawvideo reader can wait for a full frame. Read directly
        # into the returned bytes instead of copying each frame out of a scratch buffer.
        with BufferedReader(cast("FileIO", pipe)) as stdout:
            while not pipe.closed and (data := stdout.read(self._frame_size)):
                if len(data) != self._frame_size:
                    if self._aborted:
                        return
                    message = f"解码输出帧不完整: {len(data)}/{self._frame_size} 字节"
                    raise EOFError(message)
                self._deliver_frame(self._build_frame(data))

    def _deliver_frame(self, frame: Frame) -> None:
        if self._discard_before_pts is not None and frame.pts < self._discard_before_pts:
            return
        if self.output_callback is not None:
            self.output_callback(frame)
            return
        while True:
            try:
                self._frames.put_nowait(frame)
            except queue.Full:
                with suppress(queue.Empty):
                    self._frames.get_nowait()
            else:
                return
