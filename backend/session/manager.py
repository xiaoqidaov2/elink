# Copyright (c) 2026 Elink contributors
"""会话生命周期与能力协商.

协商结果保存在 ``SessionManager.negotiated``，供管线创建对应的编解码器。

回退规则（老设备很常见的情况）：

1. 选定的硬件编码器打开失败 → 退回同编码的软件编码器**重试一次**；
2. 双方编码格式无交集 → 抛 ``CapabilityMismatchError``，由上层提示用户；
3. 重连复用已协商结果，不重新协商（避免对端负载突增导致选型漂移）。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from backend.config.schema import VideoEncodeConfig
from backend.errors.codec import CodecError
from backend.errors.network import CapabilityMismatchError
from backend.logging.logger import get_logger
from backend.media.stream import CodecId, StreamInfo
from backend.session.reconnect import BackoffPolicy, ReconnectManager
from backend.session.state import SessionState, SessionStateMachine

if TYPE_CHECKING:
    from backend.media.video.codec.base import BaseDecoder, BaseEncoder
    from backend.registry.codec_registry import CodecRegistry

logger = get_logger(__name__)


@dataclass
class Capabilities:
    """一端的能力集合，帧率单位为帧每秒，尺寸单位为像素."""

    codecs: tuple[str, ...] = ("h264",)
    encoders: tuple[str, ...] = ()
    max_width: int = 1920
    max_height: int = 1080
    max_fps: int = 60
    audio_codecs: tuple[str, ...] = ("aac",)
    hardware: bool = False

    def to_dict(self) -> dict[str, object]:
        """Serialize the public capability fields for negotiation.

        Returns:
            A detached mapping of codecs, size limits and acceleration support.

        """
        return {
            "codecs": list(self.codecs),
            "encoders": list(self.encoders),
            "max_width": self.max_width,
            "max_height": self.max_height,
            "max_fps": self.max_fps,
            "audio_codecs": list(self.audio_codecs),
            "hardware": self.hardware,
        }


@dataclass
class Negotiated:
    """双方协商出的编码格式、实现和媒体参数."""

    codec: CodecId
    encoder: str
    decoder: str
    width: int
    height: int
    fps: int
    audio_codec: str = ""
    session_id: str = ""

    def describe(self) -> str:
        """返回用于日志的媒体参数和编解码器摘要.

        Returns:
            包含分辨率、帧率和已选音视频编解码器的单行摘要。

        """
        return (
            f"{self.codec.value} {self.width}x{self.height}@{self.fps} "
            f"enc={self.encoder} dec={self.decoder}"
            + (f" audio={self.audio_codec}" if self.audio_codec else "")
        )


_SOFTWARE_ENCODERS = {
    CodecId.H264: "libx264",
    CodecId.H265: "libx265",
    CodecId.AV1: "libsvtav1",
}
_CODEC_PREFERENCE = (CodecId.AV1, CodecId.H265, CodecId.H264)
_CODEC_MAP = {codec.value: codec for codec in _CODEC_PREFERENCE}
_CODEC_MAP.update(avc=CodecId.H264, h265=CodecId.H265)


def _video_codecs(names: tuple[str, ...]) -> set[CodecId]:
    return {codec for name in names if (codec := _CODEC_MAP.get(name.lower())) is not None}


def _open_codec(backend: BaseEncoder | BaseDecoder) -> None:
    try:
        backend.open()
    except (CodecError, OSError, RuntimeError, ValueError) as exc:
        try:
            backend.close()
        except (CodecError, OSError, RuntimeError, ValueError) as cleanup:
            exc.add_note(f"释放编解码器失败: {cleanup!r}")
        raise


@dataclass
class SessionManager:
    """管理单个会话的协商结果和传输生命周期."""

    registry: CodecRegistry
    session_id: str = ""
    role: str = "publisher"
    encode_config: VideoEncodeConfig = field(default_factory=VideoEncodeConfig)
    reconnect: ReconnectManager = field(default_factory=ReconnectManager)
    state: SessionStateMachine = field(default_factory=SessionStateMachine)
    negotiated: Negotiated | None = None
    created_at: float = field(default_factory=time.time)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    # ---- 能力 ----
    def local_capabilities(self, max_width: int = 1920, max_height: int = 1080) -> Capabilities:
        """汇总本端可用的编码格式与后端.

        Returns:
            按注册表可用性和本地尺寸限制构造的能力快照。

        """
        codecs: list[str] = []
        encoders: list[str] = []
        for codec in _SOFTWARE_ENCODERS:
            names = self.registry.encoder_names(codec.value)
            if names:
                codecs.append(codec.value)
                encoders.extend(names)
        return Capabilities(
            codecs=tuple(codecs) or ("h264",),
            encoders=tuple(encoders),
            max_width=max_width,
            max_height=max_height,
            hardware=self.encode_config.encoder not in _SOFTWARE_ENCODERS.values(),
        )

    # ---- 协商 ----
    def negotiate(
        self,
        remote: Capabilities,
        *,
        preferred_size: tuple[int, int] = (1920, 1080),
        preferred_fps: int = 60,
    ) -> Negotiated:
        """按 AV1、HEVC、H.264 的优先级选择共同视频格式.

        Returns:
            保存在本次会话中的协商结果，宽高向下对齐为偶数。

        Raises:
            CapabilityMismatchError: 无共同视频格式或本机没有可用的编码器。

        """
        local = self.local_capabilities()
        common = _video_codecs(remote.codecs) & _video_codecs(local.codecs)
        codec = next((candidate for candidate in _CODEC_PREFERENCE if candidate in common), None)
        if codec is None:
            reason = "双方没有共同支持的视频编码"
            detail = f"local={local.codecs} remote={remote.codecs}"
            raise CapabilityMismatchError(reason, detail=detail)

        encoders = self.registry.encoder_names(codec.value)
        if not encoders:
            reason = f"本端没有可用的 {codec.value} 编码器"
            raise CapabilityMismatchError(reason, detail=str(local.codecs))
        decoders = self.registry.decoder_names(codec.value)

        width = min(local.max_width, remote.max_width, preferred_size[0]) & ~1
        height = min(local.max_height, remote.max_height, preferred_size[1]) & ~1
        fps = min(local.max_fps, remote.max_fps, preferred_fps)

        negotiated = Negotiated(
            codec=codec,
            encoder=encoders[0],
            decoder=decoders[0] if decoders else codec.value,
            width=max(2, width),
            height=max(2, height),
            fps=max(1, fps),
            audio_codec=min(set(local.audio_codecs).intersection(remote.audio_codecs), default=""),
            session_id=self.session_id,
        )
        with self._lock:
            self.negotiated = negotiated
        logger.info("协商完成: %s", negotiated.describe())
        return negotiated

    def _require_negotiated(self, kind: str) -> Negotiated:
        with self._lock:
            if self.negotiated is None:
                reason = f"尚未协商，不能创建{kind}"
                raise CapabilityMismatchError(reason)
            return self.negotiated

    def create_encoder(self, stream: StreamInfo) -> BaseEncoder:
        """按协商结果创建编码器，打开失败时仅尝试一次同格式软件回退.

        Returns:
            已打开的编码器，成功回退后更新本会话的编码器名称。

        Raises:
            CodecError: 编码器不可用或所有候选都打开失败。

        """
        negotiated = self._require_negotiated("编码器")
        primary = negotiated.encoder
        software = _SOFTWARE_ENCODERS.get(negotiated.codec, "libx264")
        candidates = (primary,) if primary == software else (primary, software)
        last_error: CodecError | None = None
        for name in candidates:
            encoder = self.registry.create_encoder(
                negotiated.codec.value,
                name,
                stream,
                self.encode_config,
            )
            try:
                _open_codec(encoder)
            except CodecError as exc:
                last_error = exc
                logger.warning("编码器 %s 打开失败: %s", name, exc)
                continue
            if name != primary:
                logger.info("已回退到软件编码器: %s", name)
                with self._lock:
                    negotiated.encoder = name
            return encoder

        reason = "所有编码器都打开失败"
        raise CodecError(reason, detail=str(last_error)) from last_error

    def create_decoder(self, stream: StreamInfo) -> BaseDecoder:
        """创建并打开协商选定的解码器，打开失败时释放已分配的资源.

        Returns:
            已打开、由调用方负责关闭的解码器。

        """
        negotiated = self._require_negotiated("解码器")
        decoder = self.registry.create_decoder(
            negotiated.codec.value,
            negotiated.decoder,
            stream,
            self.encode_config,
        )
        _open_codec(decoder)
        return decoder

    # ---- 生命周期 ----
    def open(self) -> None:
        """进入连接和能力交换阶段，不改变已保存的协商结果."""
        self.state.transition(SessionState.CONNECTING, "建立连接")
        self.state.transition(SessionState.NEGOTIATING, "交换能力")

    def streaming(self) -> None:
        """媒体首次就绪时开始计算连接稳定期."""
        change = self.state.transition(SessionState.STREAMING, "媒体已就绪")
        if (
            change.from_state is not SessionState.STREAMING
            and self.state.state is SessionState.STREAMING
        ):
            self.reconnect.on_connected()

    def on_disconnected(self, reason: str = "") -> None:
        """根据当前阶段和重试预算处理掉线，不重新打开已关闭的会话."""
        self.reconnect.on_disconnected()
        if self.state.can_transition(SessionState.RECONNECTING):
            self.state.transition(SessionState.RECONNECTING, reason or "断线")
        if not self.reconnect.should_retry() and self.state.can_transition(SessionState.FAILED):
            self.state.transition(SessionState.FAILED, "重连次数耗尽")

    def close(self, reason: str = "正常结束") -> None:
        """结束会话，重复关闭不产生新的迁移记录."""
        if self.state.state is not SessionState.CLOSED:
            self.state.transition(SessionState.CLOSED, reason)
        logger.info(
            "会话 %s 已关闭（存活 %.0fs）",
            self.session_id or "-",
            self.uptime_s,
        )

    @property
    def uptime_s(self) -> float:
        """返回自创建会话以来经过的秒数."""
        return time.time() - self.created_at


def default_reconnect_policy() -> ReconnectManager:
    """构造使用半秒初始退避、十五秒基础上限的重连管理器.

    Returns:
        按 1.8 倍递增等待间隔的重连管理器。

    """
    return ReconnectManager(policy=BackoffPolicy(initial_s=0.5, max_s=15.0, multiplier=1.8))
