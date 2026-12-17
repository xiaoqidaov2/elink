"""依赖装配。

把「配置 -> 注册表 -> 能力探测 -> 具体实现 -> 管线」串起来。这里是唯一
知道具体后端名字（``libx264`` / ``mpegts`` / ``gdi``）的装配处，管线本身
只看接口。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import BinaryIO

from backend.config.schema import WINDOWS_CAPTURE_BACKENDS, AppConfig
from backend.errors.base import ElinkError, ErrorCode
from backend.event.bus import EventBus
from backend.logging.logger import get_logger
from backend.media.container.demuxer import Demuxer
from backend.media.container.mpegts import MpegTsDemuxer, MpegTsMuxer
from backend.media.stream import CodecId
from backend.media.video.codec.probe import (
    ProbeResult,
    probe_ffmpeg,
    probe_video_codecs,
    resolve_ffmpeg_path,
)
from backend.media.video.render.image_sink import ImageSinkRenderer
from backend.pipeline.receive_pipeline import ReceivePipeline
from backend.pipeline.video_pipeline import VideoPipeline
from backend.registry.codec_registry import CodecRegistry, build_default_registry

logger = get_logger(__name__)


class BootstrapError(ElinkError):
    code = ErrorCode.INVALID_STATE


class FFmpegUnavailableError(BootstrapError):
    """The executable itself failed, independently of the selected codec."""


class Runtime:
    """一次运行持有的资源，按构建顺序反向释放。"""

    def __init__(self, **resources: object) -> None:
        self._resources = resources
        self._closed = False

    def get(self, name: str):
        return self._resources.get(name)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for name in reversed(list(self._resources)):
            resource = self._resources[name]
            closer = getattr(resource, "close", None)
            if closer is None:
                continue
            try:
                closer()
            except Exception:  # 释放阶段的异常不应掩盖主流程结果
                logger.exception("释放资源失败: %s", name)


# ---- 环境探测 ----
def prepare_environment(config: AppConfig) -> tuple[ProbeResult, CodecRegistry]:
    """探测 ffmpeg 能力并构建注册表；两者缺一不可。"""
    config.encode.ffmpeg_path = resolve_ffmpeg_path(config.encode.ffmpeg_path)
    probe = probe_ffmpeg(config.encode.ffmpeg_path)
    if not probe.available:
        raise FFmpegUnavailableError(
            "未找到可用的 ffmpeg，请在 PATH 中提供或设置 encode.ffmpeg_path",
            detail=probe.error,
        )

    encoder_name = config.encode.encoder
    registry = build_default_registry(config.encode.ffmpeg_path)
    if (
        config.mode != "receive"
        and encoder_name != "auto"
        and encoder_name not in registry.encoder_names(config.encode.codec)
    ):
        raise BootstrapError(f"ffmpeg 缺少编码器 {encoder_name}", detail=probe.describe())
    config.encode.encoder = encoder_name
    field = "decoder" if config.mode == "receive" else "encoder"
    if getattr(config.encode, field) == "auto" and not (
        config.mode == "receive" and config.transport.kind == "file"
    ):
        kind = "decoders" if field == "decoder" else "encoders"
        snapshot = probe_video_codecs(
            config.encode.ffmpeg_path, on_demand_keyframes=config.encode.on_demand_keyframes
        )
        names = [
            name
            for name, item in snapshot[kind].items()
            if item["codec"] == config.encode.codec and item["state"] == "available"
        ]
        if not names:
            raise BootstrapError(f"{config.encode.codec} 没有实际可用的{field}")
        setattr(config.encode, field, names[0])

    return probe, registry


# ---- 采集 ----
def build_capture(config: AppConfig):
    """按平台构建屏幕采集实现。"""
    backend = config.capture.backend
    if backend in ("auto", *WINDOWS_CAPTURE_BACKENDS):
        if os.name == "nt":
            from backend.media.video.capture.windows.dxgi_desktop_duplication import (
                DesktopCapture,
            )

            return DesktopCapture(config.capture)
        if sys.platform.startswith("linux") and backend == "auto":
            from backend.media.video.capture.linux.pipewire import create_capture

            return create_capture(config.capture, ffmpeg_path=config.encode.ffmpeg_path)
        raise BootstrapError(f"当前平台不支持屏幕采集方式: {backend}", detail=os.name)

    raise BootstrapError(f"未知采集后端: {backend}", detail=backend)


# ---- 发送侧 ----
def build_send_resources(
    config: AppConfig,
    registry: CodecRegistry,
    bus: EventBus | None = None,
) -> Runtime:
    """组装本地文件链路：采集 -> 编码 -> MPEG-TS。"""
    transport = config.transport
    sink: BinaryIO
    resources: dict[str, object] = {}

    if transport.kind == "file":
        path = Path(transport.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        sink = path.open("wb")
        resources["sink"] = sink
        logger.info("发送目标: 文件 %s", path.resolve())
    else:
        raise BootstrapError(f"未知传输类型: {transport.kind}", detail=transport.kind)

    muxer = MpegTsMuxer(sink, config.mux)
    capture = build_capture(config)

    pipeline = VideoPipeline(
        capture=capture,
        encoder_factory=lambda stream, encode_config: registry.create_encoder(
            stream.codec.value, config.encode.encoder, stream, encode_config
        ),
        muxer=muxer,
        encode_config=config.encode,
        codec=CodecId(config.encode.codec),
        queue_size=config.pipeline.queue_size,
        bus=bus,
    )

    resources.update({"pipeline": pipeline, "muxer": muxer, "capture": capture})
    if config.audio.enabled:
        from backend.pipeline.audio_pipeline import SessionAudio

        resources["audio"] = SessionAudio(muxer=muxer, ffmpeg_path=config.encode.ffmpeg_path)
    return Runtime(**resources)


# ---- 接收侧 ----
def build_receive_resources(
    config: AppConfig,
    registry: CodecRegistry,
    bus: EventBus | None = None,
    *,
    source_path: str | Path | None = None,
) -> Runtime:
    """组装接收链路：字节源 -> MPEG-TS 解封装 -> 解码 -> 渲染（写图）。"""
    resources: dict[str, object] = {}

    if source_path is not None:
        path = Path(source_path)
        if not path.is_file():
            raise BootstrapError(f"输入文件不存在: {path}", detail=str(path))
        source: BinaryIO = path.open("rb")
        resources["source"] = source
        logger.info("接收来源: 文件 %s", path.resolve())
    elif config.transport.kind == "file":
        path = Path(config.transport.path)
        if not path.is_file():
            raise BootstrapError(f"输入文件不存在: {path}", detail=str(path))
        source = path.open("rb")
        resources["source"] = source
    else:
        raise BootstrapError(f"未知传输类型: {config.transport.kind}", detail=config.transport.kind)

    demuxer: Demuxer = MpegTsDemuxer(source)
    renderer = ImageSinkRenderer(config.frames_dir)

    def decoder_factory(stream, encode_config):
        name = config.encode.decoder
        if name == "auto":
            snapshot = probe_video_codecs(config.encode.ffmpeg_path)
            names = [
                name
                for name, item in snapshot["decoders"].items()
                if item["codec"] == stream.codec.value and item["state"] == "available"
            ]
            if not names:
                raise BootstrapError(f"{stream.codec.value} 没有实际可用的解码器")
            name = names[0]
        return registry.create_decoder(stream.codec.value, name, stream, encode_config)

    pipeline = ReceivePipeline(
        demuxer=demuxer,
        decoder_factory=decoder_factory,
        renderer=renderer,
        encode_config=config.encode,
        bus=bus,
    )

    resources.update({"pipeline": pipeline, "demuxer": demuxer, "renderer": renderer})
    if config.audio.enabled:
        from backend.pipeline.audio_pipeline import SessionAudio

        audio = SessionAudio(ffmpeg_path=config.encode.ffmpeg_path, muted=config.audio.muted)
        pipeline.audio_sink = audio.submit
        resources["audio"] = audio
    return Runtime(**resources)
