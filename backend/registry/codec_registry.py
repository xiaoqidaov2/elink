# Copyright (c) 2026 Elink contributors
"""编解码实现注册表.

选型的唯一入口：pipeline 只说「我要 h264 编码器」，由注册表决定具体后端
（``libx264`` / ``h264_nvenc`` / ``h264_qsv`` ...）。

三条规则：

1. **必须可探测**：每条登记带 ``available`` 回调，不可用的后端不参与选型；
2. **明确选择**：指定后端不可用时报告错误，自动选择由能力协商统一处理；
3. **只登记能导入的**：缺可选依赖的后端在构建注册表时跳过，而不是启动即崩。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from importlib import import_module
from typing import TYPE_CHECKING, Generic, TypeVar

from backend.config.schema import VideoEncodeConfig
from backend.errors.codec import CodecNotFoundError
from backend.logging.logger import get_logger
from backend.media.stream import StreamInfo
from backend.media.video.codec import probe
from backend.media.video.codec.base import (
    BaseDecoder,
    BaseEncoder,
    FfmpegAmfEncoder,
    FfmpegDecoderBase,
    FfmpegEncoderBase,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from backend.media.video.codec.inprocess import InprocessDecoder, InprocessEncoder
    from backend.media.video.codec.probe import AmfRoute, ProbeResult

logger = get_logger(__name__)

EncoderFactory = Callable[[StreamInfo, VideoEncodeConfig], BaseEncoder]
DecoderFactory = Callable[[StreamInfo, VideoEncodeConfig], BaseDecoder]
Availability = Callable[[], bool]

#: 后端的硬件优先级：数字越大越优先（``auto`` 时先挑硬件）
_PRIORITY_HARDWARE = 10
_PRIORITY_SOFTWARE = 0


_Adapter = TypeVar("_Adapter", BaseEncoder, BaseDecoder)


@dataclass(slots=True)
class _Entry(Generic[_Adapter]):
    name: str
    factory: Callable[[StreamInfo, VideoEncodeConfig], _Adapter]
    available: Availability | None = None
    priority: int = 0

    def is_available(self) -> bool:
        """Check the optional capability predicate.

        Returns:
            False on a failed query, True for an unconditional registration.

        """
        if self.available is None:
            return True
        try:
            return bool(self.available())
        except Exception:  # 探测失败视为不可用，交给回退逻辑
            logger.debug("后端可用性探测失败: %s", self.name, exc_info=True)
            return False


class CodecRegistry:
    """编码器 / 解码器工厂注册表."""

    def __init__(self) -> None:
        """Keep encoder and decoder factories in separate priority-ordered tables."""
        self._encoders: dict[str, list[_Entry[BaseEncoder]]] = {}
        self._decoders: dict[str, list[_Entry[BaseDecoder]]] = {}

    # ---- 注册 ----
    def register_encoder(
        self,
        codec: str,
        name: str,
        factory: EncoderFactory,
        *,
        available: Availability | None = None,
        priority: int = _PRIORITY_SOFTWARE,
    ) -> None:
        """Register an encoder, preserving insertion order for equal priorities."""
        entries = self._encoders.setdefault(codec, [])
        entries.append(_Entry(name, factory, available, priority))
        entries.sort(key=lambda item: -item.priority)

    def register_decoder(
        self,
        codec: str,
        name: str,
        factory: DecoderFactory,
        *,
        available: Availability | None = None,
        priority: int = _PRIORITY_SOFTWARE,
    ) -> None:
        """Register a decoder, preserving insertion order for equal priorities."""
        entries = self._decoders.setdefault(codec, [])
        entries.append(_Entry(name, factory, available, priority))
        entries.sort(key=lambda item: -item.priority)

    # ---- 查询 ----
    def encoder_names(self, codec: str) -> list[str]:
        """Query available encoders for this codec.

        Returns:
            Encoder names in selection order.

        """
        return [entry.name for entry in self._encoders.get(codec, ()) if entry.is_available()]

    def decoder_names(self, codec: str) -> list[str]:
        """Query available decoders for this codec.

        Returns:
            Decoder names in selection order.

        """
        return [entry.name for entry in self._decoders.get(codec, ()) if entry.is_available()]

    def candidates(
        self,
        kind: str,
    ) -> Iterator[tuple[str, _Entry[BaseEncoder] | _Entry[BaseDecoder]]]:
        """Yield all registered candidates before availability testing.

        Yields:
            The stream codec and a factory in priority order.

        """
        table = self._encoders if kind == "encoders" else self._decoders
        for codec, entries in table.items():
            for entry in entries:
                yield codec, entry

    # ---- 创建 ----
    def create_encoder(
        self,
        codec: str,
        name: str,
        stream: StreamInfo,
        config: VideoEncodeConfig,
    ) -> BaseEncoder:
        """Create an encoder without silently replacing an explicit selection.

        Returns:
            The requested encoder, or the first available one in automatic mode.

        """
        entry = self._pick(self._encoders, codec, name, kind="编码器")
        logger.debug("创建编码器: %s/%s", codec, entry.name)
        return entry.factory(stream, config)

    def create_decoder(
        self,
        codec: str,
        name: str,
        stream: StreamInfo,
        config: VideoEncodeConfig,
    ) -> BaseDecoder:
        """Resolve legacy names before selecting the decoder.

        Returns:
            The requested decoder, or the first available one in automatic mode.

        """
        entry = self._pick(self._decoders, codec, probe.decoder_name(name), kind="解码器")
        logger.debug("创建解码器: %s/%s", codec, entry.name)
        return entry.factory(stream, config)

    @staticmethod
    def _pick(
        table: dict[str, list[_Entry[_Adapter]]],
        codec: str,
        name: str,
        *,
        kind: str,
    ) -> _Entry[_Adapter]:
        entries = table.get(codec, [])
        automatic = not name or name == "auto"
        available = False
        for entry in entries:
            if entry.is_available():
                if automatic or name == entry.name:
                    return entry
                available = True
        if available:
            message = f"{codec} {kind}不可用: {name}"
            raise CodecNotFoundError(message)
        message = f"{codec} 没有可用的{kind}"
        registered = ", ".join(entry.name for entry in entries)
        raise CodecNotFoundError(message, detail=f"已登记: {registered or '<无>'}")


# The implementation classes own the codec, name and hardware flags. Only the import
# locations and order belong here; a missing optional adapter must not hide its peers.
_ENCODERS = (
    ("h264.libx264", "Libx264Encoder"),
    ("h264.h264_nvenc", "H264NvencEncoder"),
    ("h264.h264_amf", "H264AmfEncoder"),
    ("h264.h264_qsv", "H264QsvEncoder"),
    ("h264.h264_vaapi", "H264VaapiEncoder"),
    ("h264.h264_mediacodec", "H264MediaCodecEncoder"),
    ("h265.libx265", "Libx265Encoder"),
    ("h265.hevc_nvenc", "HevcNvencEncoder"),
    ("h265.hevc_amf", "HevcAmfEncoder"),
    ("h265.hevc_qsv", "HevcQsvEncoder"),
    ("h265.hevc_vaapi", "HevcVaapiEncoder"),
    ("h265.hevc_mediacodec", "HevcMediaCodecEncoder"),
    ("av1.libsvtav1", "LibSvtAv1Encoder"),
    ("av1.av1_nvenc", "Av1NvencEncoder"),
    ("av1.av1_amf", "Av1AmfEncoder"),
    ("av1.av1_qsv", "Av1QsvEncoder"),
    ("av1.av1_vaapi", "Av1VaapiEncoder"),
    ("av1.av1_mediacodec", "Av1MediaCodecEncoder"),
)
_DECODERS = (
    ("h264.h264_cuvid", "H264CuvidDecoder"),
    ("h264.h264_amf", "H264AmfDecoder"),
    ("h264.h264_qsv", "H264QsvDecoder"),
    ("h264.h264_vaapi", "H264VaapiDecoder"),
    ("h264.h264_mediacodec", "H264MediaCodecDecoder"),
    ("h265.hevc", "HevcDecoder"),
    ("h265.hevc_cuvid", "HevcCuvidDecoder"),
    ("h265.hevc_amf", "HevcAmfDecoder"),
    ("h265.hevc_qsv", "HevcQsvDecoder"),
    ("h265.hevc_vaapi", "HevcVaapiDecoder"),
    ("h265.hevc_mediacodec", "HevcMediaCodecDecoder"),
    ("av1.av1", "Av1Decoder"),
    ("av1.av1_cuvid", "Av1CuvidDecoder"),
    ("av1.av1_amf", "Av1AmfDecoder"),
    ("av1.av1_qsv", "Av1QsvDecoder"),
    ("av1.av1_vaapi", "Av1VaapiDecoder"),
    ("av1.av1_mediacodec", "Av1MediaCodecDecoder"),
)
_Backend = TypeVar("_Backend", FfmpegEncoderBase, FfmpegDecoderBase)


def _adapters(
    kind: str,
    specs: tuple[tuple[str, str], ...],
    base: type[_Backend],
) -> Iterator[type[_Backend]]:
    for module, attr in specs:
        try:
            implementation: object = getattr(
                import_module(f"backend.media.video.codec.{kind}.{module}"),
                attr,
            )
        except ImportError as exc:
            logger.debug("跳过编解码实现 %s: %s", module, exc)
            continue
        if not isinstance(implementation, type) or not issubclass(implementation, base):
            message = f"{module}.{attr} 不是有效的编解码实现"
            raise TypeError(message)
        yield implementation


@dataclass(frozen=True, slots=True)
class _NativeCodecs:
    encoder: type[InprocessEncoder]
    decoder: type[InprocessDecoder]
    supports: Callable[[str], bool]
    can_decode_hevc: Availability


def _load_native_codecs() -> _NativeCodecs | None:
    try:
        av = import_module("av")
        errors = import_module("av.error")
        ffmpeg_error: type[Exception] | None = getattr(errors, "FFmpegError", None)
        if ffmpeg_error is None:
            return None
        native = import_module("backend.media.video.codec.inprocess")
    except ImportError:
        return None
    decoder: type[InprocessDecoder] | None = getattr(native, "InprocessDecoder", None)
    encoder: type[InprocessEncoder] | None = getattr(native, "InprocessEncoder", None)
    if decoder is None or encoder is None:
        return None

    def can_decode_hevc() -> bool:
        try:
            av.CodecContext.create("hevc", "r").open()
        except (ValueError, ffmpeg_error):
            return False
        return True

    return _NativeCodecs(
        encoder,
        decoder,
        lambda name: name in av.codecs_available,
        can_decode_hevc,
    )


def _register_encoder(
    registry: CodecRegistry,
    cls: type[FfmpegEncoderBase],
    ffmpeg: ProbeResult,
    path: str,
    native: _NativeCodecs | None,
) -> None:
    name = cls.name
    priority = _PRIORITY_HARDWARE if cls.hardware else _PRIORITY_SOFTWARE

    if native is None or name.endswith(("_vaapi", "_mediacodec")):
        if issubclass(cls, FfmpegAmfEncoder):
            return  # Even the FFmpeg route needs the in-process AMF wrapper.
        registry.register_encoder(
            cls.codec,
            name,
            lambda stream, config: cls(stream, replace(config, ffmpeg_path=path)),
            priority=priority,
            available=lambda: ffmpeg.has_encoder(name),
        )
        return

    def replacement(stream: StreamInfo, config: VideoEncodeConfig) -> BaseEncoder:
        return registry.create_encoder(stream.codec.value, config.encoder, stream, config)

    if issubclass(cls, FfmpegAmfEncoder):
        amf = cls

        def routed(
            stream: StreamInfo,
            config: VideoEncodeConfig,
            *,
            route: AmfRoute | None = None,
        ) -> BaseEncoder:
            if route is None:
                route = probe.amf_encoder_route(
                    path,
                    name,
                    on_demand_keyframes=config.on_demand_keyframes,
                )
            if route is None:
                message = f"{name} 没有通过验证的 AMD 编码设备"
                raise CodecNotFoundError(message)
            index, implementation = route
            config = replace(config, encoder=name, ffmpeg_path=path)
            delegate = amf(stream, config, index) if implementation == "ffmpeg" else None
            return native.encoder(
                stream,
                config,
                amf_adapter=index,
                delegate=delegate,
                replacement=replacement,
            )

        registry.register_encoder(
            cls.codec,
            name,
            routed,
            priority=priority,
            available=lambda: native.supports(name) or ffmpeg.has_encoder(name),
        )
    else:
        registry.register_encoder(
            cls.codec,
            name,
            lambda stream, config: native.encoder(
                stream,
                replace(config, encoder=name),
                replacement=replacement,
            ),
            priority=priority,
            available=lambda: native.supports(name),
        )


def _register_decoder(
    registry: CodecRegistry,
    cls: type[FfmpegDecoderBase],
    ffmpeg: ProbeResult,
    path: str,
    native: _NativeCodecs | None,
) -> None:
    name = cls.name
    if native is not None:
        if name == "hevc" and native.can_decode_hevc():
            registry.register_decoder(cls.codec, name, native.decoder, priority=20)
            return
        if name.endswith(("_cuvid", "_amf", "_qsv")) and native.supports(name):
            registry.register_decoder(
                cls.codec,
                name,
                lambda stream, config: native.decoder(stream, config, implementation=name),
                priority=_PRIORITY_HARDWARE,
            )
            return

    def available() -> bool:
        if name.endswith("_vaapi"):
            return ffmpeg.has_decoder(cls.codec) and "vaapi" in ffmpeg.hwaccels
        if name == "av1":
            return any(ffmpeg.has_decoder(n) for n in ("libdav1d", "libaom-av1", "av1"))
        return ffmpeg.has_decoder(name)

    registry.register_decoder(
        cls.codec,
        name,
        lambda stream, config: cls(stream, replace(config, ffmpeg_path=path)),
        available=available,
        priority=_PRIORITY_HARDWARE if cls.hardware else _PRIORITY_SOFTWARE,
    )


def build_default_registry(ffmpeg_path: str = "ffmpeg") -> CodecRegistry:
    """Register importable codecs and bind each factory to its own adapter.

    Returns:
        A registry using the resolved FFmpeg executable for external codecs.

    """
    path = probe.resolve_ffmpeg_path(ffmpeg_path)
    ffmpeg = probe.probe_ffmpeg(path)
    registry = CodecRegistry()
    native = _load_native_codecs()
    if native is not None:
        registry.register_decoder("h264", "h264", native.decoder, priority=20)
        registry.register_decoder("av1", "av1_pyav", native.decoder, priority=20)
    for encoder in _adapters("encoding", _ENCODERS, FfmpegEncoderBase):
        _register_encoder(registry, encoder, ffmpeg, path, native)
    for decoder in _adapters("decoding", _DECODERS, FfmpegDecoderBase):
        _register_decoder(registry, decoder, ffmpeg, path, native)
    return registry
