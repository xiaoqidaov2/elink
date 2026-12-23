# Copyright (c) 2026 Elink contributors
"""依赖装配.

把「配置 -> 注册表 -> 能力探测 -> 具体实现 -> 管线」串起来。这里是唯一
知道具体后端名字（``libx264`` / ``mpegts`` / ``gdi``）的装配处，管线本身
只看接口。
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Generic, TypeVar

from backend.config.schema import WINDOWS_CAPTURE_BACKENDS, AppConfig
from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.container.mpegts import MpegTsDemuxer, MpegTsMuxer
from backend.media.lifecycle import media_resources
from backend.media.stream import CodecId
from backend.media.video.codec.probe import (
    ProbeResult,
    probe_ffmpeg,
    probe_video_codecs,
    resolve_ffmpeg_path,
)
from backend.media.video.filter.framerate import FrameRateAdapter
from backend.media.video.render.image_sink import ImageSinkRenderer
from backend.pipeline.audio_pipeline import SessionAudio
from backend.pipeline.receive_pipeline import ReceivePipeline
from backend.pipeline.video_pipeline import VideoPipeline
from backend.registry.codec_registry import CodecRegistry, build_default_registry

if TYPE_CHECKING:
    from contextlib import ExitStack

    from backend.config.schema import VideoEncodeConfig
    from backend.event.bus import EventBus
    from backend.media.stream import StreamInfo
    from backend.media.video.capture.linux.pipewire import X11GrabCapture
    from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture
    from backend.media.video.codec.base import BaseDecoder

_Pipeline = TypeVar("_Pipeline", VideoPipeline, ReceivePipeline)

logger = get_logger(__name__)


class BootstrapError(ElinkError):
    """The requested media setup cannot be assembled."""

    code = ErrorCode.INVALID_STATE


class FFmpegUnavailableError(BootstrapError):
    """The executable itself failed, independently of the selected codec."""


@dataclass(slots=True)
class Runtime(Generic[_Pipeline]):
    """Own the file and optional audio worker; the pipeline owns the devices it opens."""

    pipeline: _Pipeline
    audio: SessionAudio | None
    _resources: ExitStack

    def close(self) -> None:
        """Stop audio before closing the file, once even on repeated shutdown."""
        self._resources.close()


# ---- 环境探测 ----
def prepare_environment(config: AppConfig) -> tuple[ProbeResult, CodecRegistry]:
    """探测 ffmpeg 能力并构建注册表；两者缺一不可.

    Returns:
        探测结果和使用同一可执行文件构建的编解码器注册表。

    Raises:
        FFmpegUnavailableError: 指定的 ffmpeg 不可用。
        BootstrapError: 所选编解码器未注册或不可用。

    """
    config.encode.ffmpeg_path = resolve_ffmpeg_path(config.encode.ffmpeg_path)
    probe = probe_ffmpeg(config.encode.ffmpeg_path)
    if not probe.available:
        message = "未找到可用的 ffmpeg，请在 PATH 中提供或设置 encode.ffmpeg_path"
        raise FFmpegUnavailableError(message, detail=probe.error)

    encoder_name = config.encode.encoder
    registry = build_default_registry(config.encode.ffmpeg_path)
    receiving = config.mode == "receive"
    if not receiving and encoder_name != "auto":
        if encoder_name not in registry.encoder_names(config.encode.codec):
            message = f"ffmpeg 缺少编码器 {encoder_name}"
            raise BootstrapError(message, detail=probe.describe())
    elif receiving and config.encode.decoder == "auto" and config.transport.kind != "file":
        config.encode.decoder = _select(config.encode, "decoder", config.encode.codec)
    elif not receiving:
        config.encode.encoder = _select(config.encode, "encoder", config.encode.codec)
    return probe, registry


def _select(config: VideoEncodeConfig, kind: str, codec: str) -> str:
    snapshot = probe_video_codecs(
        config.ffmpeg_path,
        on_demand_keyframes=config.on_demand_keyframes,
    )
    for name, item in snapshot[kind + "s"].items():
        if item["codec"] == codec and item["state"] == "available":
            return name
    message = f"{codec} 没有实际可用的{kind}"
    raise BootstrapError(message)


# ---- 采集 ----
def build_capture(config: AppConfig) -> DesktopCapture | X11GrabCapture:
    """按平台构建屏幕采集实现.

    Returns:
        适用于本机和指定后端、尚未启动的采集对象。

    Raises:
        BootstrapError: 后端未知或当前平台不支持该后端。

    """
    backend = config.capture.backend
    if backend != "auto" and backend not in WINDOWS_CAPTURE_BACKENDS:
        message = f"未知采集后端: {backend}"
        raise BootstrapError(message, detail=backend)
    if os.name == "nt":
        from backend.media.video.capture.windows.dxgi_desktop_duplication import DesktopCapture

        return DesktopCapture(config.capture)
    if sys.platform.startswith("linux") and backend == "auto":
        from backend.media.video.capture.linux.pipewire import create_capture

        return create_capture(config.capture, ffmpeg_path=config.encode.ffmpeg_path)
    message = f"当前平台不支持屏幕采集方式: {backend}"
    raise BootstrapError(message, detail=os.name)


# ---- 发送侧 ----
def build_send_resources(
    config: AppConfig,
    registry: CodecRegistry,
    bus: EventBus | None = None,
) -> Runtime[VideoPipeline]:
    """Assemble a file sender without opening the capture device.

    Returns:
        The pipeline and its file-level resources.

    Raises:
        BootstrapError: The transport is not a file.

    """
    transport = config.transport
    if transport.kind != "file":
        message = f"未知传输类型: {transport.kind}"
        raise BootstrapError(message, detail=transport.kind)
    capture = build_capture(config)
    codec = CodecId(config.encode.codec)
    path = Path(transport.path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with media_resources() as resources:
        sink = resources.enter_context(path.open("wb"))
        logger.info("发送目标: 文件 %s", path.resolve())
        muxer = MpegTsMuxer(sink, config.mux)
        pipeline = VideoPipeline(
            capture=capture,
            encoder_factory=lambda stream, settings: registry.create_encoder(
                stream.codec.value,
                settings.encoder,
                stream,
                settings,
            ),
            muxer=muxer,
            encode_config=config.encode,
            codec=codec,
            queue_size=config.pipeline.queue_size,
            drop_oldest=config.pipeline.drop_oldest,
            bus=bus,
        )
        if 0 < config.encode.framerate < config.capture.fps:
            pipeline.filters.append(FrameRateAdapter(config.encode.framerate))
        audio = None
        if config.audio.enabled:
            audio = SessionAudio(muxer=muxer, ffmpeg_path=config.encode.ffmpeg_path)
            resources.callback(audio.close)
        return Runtime(pipeline, audio, resources.pop_all())


# ---- 接收侧 ----
def build_receive_resources(
    config: AppConfig,
    registry: CodecRegistry,
    bus: EventBus | None = None,
    *,
    source_path: str | Path | None = None,
) -> Runtime[ReceivePipeline]:
    """Assemble a receiver, deferring automatic selection until the stream is known.

    Returns:
        The pipeline and its file-level resources.

    Raises:
        BootstrapError: The selected transport or file is unavailable.

    """
    if source_path is None and config.transport.kind != "file":
        message = f"未知传输类型: {config.transport.kind}"
        raise BootstrapError(message, detail=config.transport.kind)
    path = Path(config.transport.path if source_path is None else source_path)
    if not path.is_file():
        message = f"输入文件不存在: {path}"
        raise BootstrapError(message, detail=str(path))

    def decoder_factory(stream: StreamInfo, settings: VideoEncodeConfig) -> BaseDecoder:
        name = settings.decoder
        if name == "auto":
            name = _select(settings, "decoder", stream.codec.value)
        return registry.create_decoder(stream.codec.value, name, stream, settings)

    with media_resources() as resources:
        source = resources.enter_context(path.open("rb"))
        logger.info("接收来源: 文件 %s", path.resolve())
        pipeline = ReceivePipeline(
            demuxer=MpegTsDemuxer(source),
            decoder_factory=decoder_factory,
            renderer=ImageSinkRenderer(config.frames_dir),
            encode_config=config.encode,
            bus=bus,
        )
        audio = None
        if config.audio.enabled:
            audio = SessionAudio(ffmpeg_path=config.encode.ffmpeg_path, muted=config.audio.muted)
            resources.callback(audio.close)
            pipeline.audio_sink = audio.submit
        return Runtime(pipeline, audio, resources.pop_all())
