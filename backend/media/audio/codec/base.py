# Copyright (c) 2026 Elink contributors
"""音频编解码接口与通用后端基类.

数据契约与视频一致：

- 编码器：``Frame``（PCM）-> ``Packet``（AAC/Opus/FLAC 基本流）
- 解码器：``Packet`` -> ``Frame``（PCM）

与视频不同的是，音频包的边界由码流自己决定（AAC 的 ADTS 帧、Ogg 页、
FLAC 帧），所以时间戳按「累计采样数 / 采样率」推算，而不是复述输入帧的 pts ——
这样即使编码器内部有延迟，输出也能完全对齐。

所有后端同样借 ffmpeg 子进程做算法，Python 只负责搬运与切包。
"""

from __future__ import annotations

import queue
from abc import ABC, abstractmethod
from collections import deque
from typing import TYPE_CHECKING

from backend.errors.codec import CodecOpenError, DecodeError, EncodeError
from backend.logging.logger import get_logger
from backend.media.frame import Frame
from backend.media.lifecycle import media_resources
from backend.media.packet import Packet
from backend.media.pipes import (
    READ_CHUNK,
    check_codec_readers,
    close_device_process,
    close_input,
    codec_readers,
    open_media_process,
    write_all,
)
from backend.media.stream import CodecId, MediaType
from backend.media.timebase import Timebase

if TYPE_CHECKING:
    import threading
    from typing import IO

    from backend.media.pipes import MediaProcess
    from backend.media.stream import StreamInfo

logger = get_logger(__name__)


class _AudioCodec(ABC):
    name: str = ""
    codec: str = ""

    def __init__(self, stream: StreamInfo) -> None:
        self.stream = stream
        self._opened = False

    @abstractmethod
    def open(self) -> None:
        """为当前流分配编解码资源."""

    def close(self) -> None:
        """释放资源并标记为未打开."""
        self._opened = False


class AudioEncoder(_AudioCodec):
    """将 PCM 帧编码为带时间戳的音频包."""

    hardware: bool = False

    @abstractmethod
    def encode(self, frame: Frame) -> list[Packet]:
        """提交一帧 PCM 并取出当前可用的音频包."""

    @abstractmethod
    def flush(self) -> list[Packet]:
        """结束输入并取出编码器的延迟输出."""


class AudioDecoder(_AudioCodec):
    """将音频包解码为 PCM 帧."""

    @abstractmethod
    def decode(self, packet: Packet) -> list[Frame]:
        """提交一个音频包并取出当前可用的 PCM 帧."""

    @abstractmethod
    def flush(self) -> list[Frame]:
        """结束输入并取出解码器的延迟输出."""


class _FfmpegAudioCodec(_AudioCodec):
    """管理单个 ffmpeg 进程、两条输出管道和按采样数推进的时钟."""

    output_format: str
    _operation: str
    _thread_prefix: str

    def __init__(
        self,
        stream: StreamInfo,
        bitrate_kbps: int = 128,
        ffmpeg_path: str = "ffmpeg",
    ) -> None:
        super().__init__(stream)
        self.bitrate_kbps = bitrate_kbps
        self.ffmpeg_path = ffmpeg_path
        self._proc: MediaProcess | None = None
        self._reader: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_tail: deque[str] = deque(maxlen=30)
        self._reader_error: str | None = None
        self._timebase = Timebase.microseconds()
        self._samples_out = 0
        self._buffer = bytearray()

    @abstractmethod
    def _consume(self, buffer: bytearray) -> None:
        """从缓冲区移除完整的音频包或 PCM 帧，保留不完整的尾部."""

    def _start(self, args: list[str]) -> None:
        if self.stream.sample_rate <= 0 or self.stream.channels <= 0:
            message = f"音频{self._operation}器缺少采样率/声道数"
            raise CodecOpenError(message)
        cmd = [
            self.ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-probesize",
            "32",
            "-analyzeduration",
            "0",
            "-f",
            *args,
            "-flush_packets",
            "1",
            "-f",
            self.output_format,
            "pipe:1",
        ]
        logger.debug("启动音频%s后端(%s): %s", self._operation, self.name, " ".join(cmd))
        try:
            proc = open_media_process(cmd, mode="codec")
        except (OSError, ValueError) as exc:
            message = f"无法启动 ffmpeg 音频{self._operation}"
            raise CodecOpenError(message, detail=str(exc)) from exc

        self._proc = proc
        with media_resources() as resources:
            resources.callback(self.close)
            self._buffer.clear()
            self._stderr_tail.clear()
            self._reader_error = None
            self._samples_out = 0
            self._reader, self._stderr_thread = codec_readers(
                proc,
                f"{self.name}-{self._thread_prefix}",
                self._read_loop,
                self._stderr_tail,
            )
            self._stderr_thread.start()
            self._reader.start()
            self._opened = True
            resources.pop_all()

    def _read_loop(self, stdout: IO[bytes]) -> None:
        try:
            while chunk := stdout.read(READ_CHUNK):
                self._buffer.extend(chunk)
                self._consume(self._buffer)
        except Exception as exc:
            self._reader_error = f"读取音频{self._operation}输出失败: {exc}"
            logger.exception("%s 输出读取失败", self.name)

    def _advance_clock(self, samples: int) -> tuple[int, int]:
        rate = self.stream.sample_rate
        pts = self._timebase.ticks(self._samples_out / rate)
        self._samples_out += samples
        return pts, self._timebase.ticks(self._samples_out / rate) - pts

    def _stderr_text(self) -> str:
        return " | ".join(self._stderr_tail.copy()) or "无 stderr 输出"

    def _finish_input(self) -> None:
        if self._proc is not None:
            close_input(self._proc)
        if self._reader is not None:
            self._reader.join(timeout=10)
            if self._reader.is_alive():
                self._reader_error = f"等待音频{self._operation}输出结束超时"

    def close(self) -> None:
        """关闭输入，让进程排空输出后再释放管道，超时则终止进程."""
        proc, self._proc = self._proc, None
        super().close()
        if proc is None:
            return
        readers = self._stderr_thread, self._reader
        close_device_process(proc, capture=False, timeout=5, readers=readers)


class FfmpegAudioEncoderBase(_FfmpegAudioCodec, AudioEncoder):
    """将 PCM 交给 ffmpeg 编码，按具体码流规则切包."""

    _operation = "编码"
    _thread_prefix = "a"

    #: ffmpeg 编码器名
    ffmpeg_encoder: str = ""
    #: 输出容器（决定包边界规则）
    output_format: str = "adts"
    #: 输入 PCM 采样格式
    sample_format: str = "s16le"

    def __init__(
        self,
        stream: StreamInfo,
        bitrate_kbps: int = 128,
        ffmpeg_path: str = "ffmpeg",
    ) -> None:
        """配置编码码率和队列，延迟到 open 时启动进程."""
        super().__init__(stream, bitrate_kbps, ffmpeg_path)
        self._out: queue.Queue[Packet] = queue.Queue()

    @staticmethod
    def split_packets(buffer: bytearray) -> list[tuple[bytes, int]]:
        """按编码格式从缓冲区切出完整的音频包.

        Raises:
            NotImplementedError: 具体编码器未提供切包规则。

        """
        raise NotImplementedError

    def open(self) -> None:
        """按流的采样率和声道数启动 PCM 编码."""
        if self._proc is not None:
            return
        check_codec_readers(self._reader, self._stderr_thread)
        if not self._out.empty():
            self._out = queue.Queue()
        stream = self.stream
        args = [
            self.sample_format,
            "-ar",
            str(stream.sample_rate),
            "-ac",
            str(stream.channels),
            "-i",
            "pipe:0",
            "-c:a",
            self.ffmpeg_encoder,
            "-b:a",
            f"{self.bitrate_kbps}k",
        ]
        self._start(args)

    def encode(self, frame: Frame) -> list[Packet]:
        """向编码进程提交 PCM 数据.

        Returns:
            当前已切出的音频包。

        Raises:
            EncodeError: 编码器未打开或进程写入失败。

        """
        if self._proc is None or self._proc.stdin is None:
            message = "音频编码器尚未打开"
            raise EncodeError(message)
        try:
            write_all(self._proc.stdin, frame.data)
        except (OSError, ValueError) as exc:
            message = "音频编码进程异常退出"
            raise EncodeError(message, detail=f"{exc}; stderr: {self._stderr_text()}") from exc
        return self._drain()

    def flush(self) -> list[Packet]:
        """结束输入并等待后台读取完成.

        Returns:
            尚未交付的完整包，包括由流结束标识边界的尾帧。

        Raises:
            EncodeError: 后台读取失败或长度已知的包在末尾被截断。

        """
        if self._proc is None:
            return []
        self._finish_input()
        if self._reader_error:
            raise EncodeError(self._reader_error, detail=self._stderr_text())

        if self._buffer:
            self._flush_tail(self._buffer)
            self._buffer.clear()
        return self._drain()

    def _flush_tail(self, buffer: bytearray) -> None:
        # ADTS and Ogg include their lengths: complete packets have already been emitted.
        message = f"{self.output_format} 编码输出不完整: {len(buffer)} 字节"
        raise EncodeError(message, detail=self._stderr_text())

    # ---- 内部 ----
    def _drain(self) -> list[Packet]:
        output: list[Packet] = []
        while True:
            try:
                output.append(self._out.get_nowait())
            except queue.Empty:
                break
        return output

    def _consume(self, buffer: bytearray) -> None:
        for data, samples in self.split_packets(buffer):
            self._queue_packet(data, samples)

    def _queue_packet(self, data: bytes, samples: int) -> None:
        pts, duration = self._advance_clock(samples)
        packet = Packet(
            data=data,
            codec=CodecId(self.codec),
            timebase=self._timebase,
            pts=pts,
            dts=pts,
            duration=duration,
            stream_id=self.stream.stream_id,
        )
        self._out.put(packet)


class FfmpegAudioDecoderBase(_FfmpegAudioCodec, AudioDecoder):
    """将 ffmpeg 输出的 s16le PCM 切成等长播放帧."""

    _operation = "解码"
    _thread_prefix = "ad"
    #: ffmpeg 解码器名；None 表示自动
    ffmpeg_decoder: str | None = None
    #: 输入容器
    input_format: str = "adts"
    #: 每帧采样数（AAC 1024 / Opus 960 / FLAC 4096）
    samples_per_frame: int = 1024
    #: 输出 PCM 采样格式
    output_format: str = "s16le"

    def __init__(
        self,
        stream: StreamInfo,
        bitrate_kbps: int = 128,
        ffmpeg_path: str = "ffmpeg",
    ) -> None:
        """配置 PCM 输出队列，延迟到 open 时启动进程."""
        super().__init__(stream, bitrate_kbps, ffmpeg_path)
        self._frames: queue.Queue[bytes] = queue.Queue()
        self._frame_size = 0

    def open(self) -> None:
        """根据每声道采样数计算帧长并启动解码."""
        if self._proc is not None:
            return
        check_codec_readers(self._reader, self._stderr_thread)
        if not self._frames.empty():
            self._frames = queue.Queue()
        self._frame_size = self.samples_per_frame * self.stream.channels * 2
        args = [self.input_format, "-i", "pipe:0"]
        if self.ffmpeg_decoder:
            args.extend(("-c:a", self.ffmpeg_decoder))
        self._start(args)

    def decode(self, packet: Packet) -> list[Frame]:
        """向解码进程提交一个音频包.

        Returns:
            当前可用的完整 PCM 帧。

        Raises:
            DecodeError: 解码器未打开或进程写入失败。

        """
        if self._proc is None or self._proc.stdin is None:
            message = "音频解码器尚未打开"
            raise DecodeError(message)
        try:
            write_all(self._proc.stdin, packet.data)
        except (OSError, ValueError) as exc:
            message = "音频解码进程异常退出"
            raise DecodeError(message, detail=f"{exc}; {self._stderr_text()}") from exc
        return self._drain(wait=0.02)

    def flush(self) -> list[Frame]:
        """结束输入并等待后台读取完成.

        Returns:
            尚未交付的 PCM 帧，包括按声道对齐的最后一段采样。

        Raises:
            DecodeError: 后台读取失败或末尾有不完整的采样。

        """
        if self._proc is None:
            return []
        self._finish_input()
        if self._reader_error:
            raise DecodeError(self._reader_error, detail=self._stderr_text())
        if self._buffer:
            sample_size = self.stream.channels * 2
            if len(self._buffer) % sample_size:
                message = f"解码输出 PCM 采样不完整: {len(self._buffer)} 字节"
                raise DecodeError(message, detail=self._stderr_text())
            self._frames.put(bytes(self._buffer))
            self._buffer.clear()
        return self._drain(wait=None)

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
            frames.append(self._build_frame(data))
        return frames

    def _build_frame(self, data: bytes) -> Frame:
        stream = self.stream
        samples = len(data) // (stream.channels * 2)
        pts, duration = self._advance_clock(samples)
        return Frame(
            data=data,
            timebase=self._timebase,
            pts=pts,
            media_type=MediaType.AUDIO,
            duration=duration,
            sample_rate=stream.sample_rate,
            channels=stream.channels,
            sample_format="s16",
            samples=samples,
            stream_id=stream.stream_id,
        )

    def _consume(self, buffer: bytearray) -> None:
        size = self._frame_size
        complete = len(buffer) // size * size
        if not complete:
            return
        with memoryview(buffer) as view:
            for start in range(0, complete, size):
                self._frames.put(bytes(view[start : start + size]))
        del buffer[:complete]
