# Copyright (c) 2026 Elink contributors
"""编解码能力探测.

运行时探测而不是硬编码：同一份代码在不同机器上可用后端不同。
这里只回答「本机 ffmpeg 提供了哪些编解码器」，选型逻辑在
``registry/codec_registry.py``，pipeline 不感知。
"""

from __future__ import annotations

import base64
import functools
import shutil
import sys
import threading
import time
from contextlib import suppress
from dataclasses import dataclass, field
from importlib import import_module
from itertools import islice
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Literal,
    NotRequired,
    Protocol,
    TypedDict,
    TypeGuard,
    runtime_checkable,
)

from backend.config.schema import VideoEncodeConfig
from backend.logging.logger import get_logger
from backend.media.frame import Frame
from backend.media.lifecycle import media_resources
from backend.media.packet import Packet
from backend.media.pipes import run_media_query
from backend.media.stream import CodecId, StreamInfo

from .base import BaseEncoder
from .decoding.h264.h264 import parse_sps_dimensions as h264_dimensions
from .decoding.h265.hevc import parse_sps_dimensions as hevc_dimensions
from .framing import MAX_UNIT, VideoFramer, sized_av1_obus
from .recovery import RecoveryPoint

if sys.platform == "win32":
    import ctypes
    import winreg
    from ctypes import wintypes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence

    from backend.registry.codec_registry import CodecRegistry

    from .base import BaseDecoder
    from .inprocess import InprocessDecoder


logger = get_logger(__name__)


def resolve_ffmpeg_path(ffmpeg_path: str = "ffmpeg") -> str:
    """Resolve packaged Windows and unactivated Linux virtual environment installs.

    Returns:
        The bundled or virtual environment executable, otherwise the configured path.

    """
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        return str(Path(sys.executable).parent / "ffmpeg" / "ffmpeg.exe")
    if (
        sys.platform == "linux"
        and ffmpeg_path == "ffmpeg"
        and not getattr(sys, "frozen", False)
        and sys.prefix != sys.base_prefix
        and not shutil.which(ffmpeg_path)
    ):
        # Launching .venv/bin/python directly does not put sibling tools on PATH.
        return shutil.which(ffmpeg_path, path=str(Path(sys.prefix) / "bin")) or ffmpeg_path
    return ffmpeg_path


@dataclass
class ProbeResult:
    """Snapshot of the interfaces reported by one FFmpeg executable."""

    ffmpeg_path: str = "ffmpeg"
    version: str = ""
    encoders: set[str] = field(default_factory=set[str])
    decoders: set[str] = field(default_factory=set[str])
    error: str | None = None
    hwaccels: set[str] = field(default_factory=set[str])

    @property
    def available(self) -> bool:
        """Whether FFmpeg responded to the probe."""
        return self.error is None

    def has_encoder(self, name: str) -> bool:
        """Look up an encoder by its FFmpeg name.

        Returns:
            Whether FFmpeg lists this encoder, before runtime validation.

        """
        return name in self.encoders

    def has_decoder(self, name: str) -> bool:
        """Look up a decoder by its FFmpeg name.

        Returns:
            Whether FFmpeg lists this decoder, before runtime validation.

        """
        return name in self.decoders

    def describe(self) -> str:
        """Summarize the probe for diagnostics.

        Returns:
            The failure reason or the FFmpeg version and known video encoders.

        """
        if not self.available:
            return f"ffmpeg 不可用: {self.error}"
        video = sorted(VIDEO_ENCODERS.keys() & self.encoders)
        return f"ffmpeg {self.version}; 视频编码接口: {', '.join(video) or '无'}"


def _query_ffmpeg(ffmpeg: str, flag: str) -> str:
    proc = run_media_query([ffmpeg, "-hide_banner", flag], timeout=15)
    if proc.returncode and flag in {"-encoders", "-decoders"}:
        message = proc.stderr.strip() or f"{flag} 返回 {proc.returncode}"
        raise RuntimeError(message)
    return proc.stdout


def _list_codecs(ffmpeg: str, flag: str) -> set[str]:
    names: set[str] = set()
    for line in _query_ffmpeg(ffmpeg, flag).splitlines():
        match line.split(maxsplit=2):
            case [flags, name, *_] if len(flags) == len("V.....") and not flags.startswith("-"):
                names.add(name)
            case _:
                continue
    return names


@functools.lru_cache(maxsize=4)
def probe_ffmpeg(ffmpeg_path: str = "ffmpeg") -> ProbeResult:
    """Cache FFmpeg interface listings by executable path.

    Returns:
        A snapshot of the reported interfaces or the probe failure.

    """
    ffmpeg_path = resolve_ffmpeg_path(ffmpeg_path)
    try:
        first = _query_ffmpeg(ffmpeg_path, "-version").partition("\n")[0]
        version = first.replace("ffmpeg version ", "").partition(" Copyright")[0].strip()
        encoders = _list_codecs(ffmpeg_path, "-encoders")
        decoders = _list_codecs(ffmpeg_path, "-decoders")
        accelerators = _query_ffmpeg(ffmpeg_path, "-hwaccels").split()
    except (OSError, RuntimeError) as exc:
        logger.exception("ffmpeg 探测失败")
        return ProbeResult(ffmpeg_path=ffmpeg_path, error=str(exc))

    result = ProbeResult(
        ffmpeg_path=ffmpeg_path,
        version=version,
        encoders=encoders,
        decoders=decoders,
        hwaccels=set(accelerators),
    )
    logger.info("%s", result.describe())
    return result


#: 全部视频编码后端（含硬件），用于能力上报与前端下拉框
VIDEO_ENCODERS: dict[str, str] = {
    "libx264": "h264",
    "h264_nvenc": "h264",
    "h264_amf": "h264",
    "h264_qsv": "h264",
    "h264_vaapi": "h264",
    "h264_mediacodec": "h264",
    "libx265": "hevc",
    "hevc_nvenc": "hevc",
    "hevc_amf": "hevc",
    "hevc_qsv": "hevc",
    "hevc_vaapi": "hevc",
    "hevc_mediacodec": "hevc",
    "libsvtav1": "av1",
    "av1_nvenc": "av1",
    "av1_amf": "av1",
    "av1_qsv": "av1",
    "av1_vaapi": "av1",
    "av1_mediacodec": "av1",
}

VIDEO_DECODERS: dict[str, str] = {
    "av1_pyav": "av1",
    "h264": "h264",
    "h264_cuvid": "h264",
    "h264_amf": "h264",
    "h264_qsv": "h264",
    "h264_vaapi": "h264",
    "h264_mediacodec": "h264",
    "hevc": "hevc",
    "hevc_cuvid": "hevc",
    "hevc_amf": "hevc",
    "hevc_qsv": "hevc",
    "hevc_vaapi": "hevc",
    "hevc_mediacodec": "hevc",
    "av1": "av1",
    "av1_cuvid": "av1",
    "av1_amf": "av1",
    "av1_qsv": "av1",
    "av1_vaapi": "av1",
    "av1_mediacodec": "av1",
}


class CodecCapability(TypedDict):
    """Local probe details are omitted from capabilities sent to peers."""

    codec: str
    state: Literal["pending", "available", "unavailable"]
    reason: NotRequired[str]
    latency_ms: NotRequired[float]


CodecCapabilities = dict[str, dict[str, CodecCapability]]
if TYPE_CHECKING:
    _CapabilityView = Mapping[str, Mapping[str, CodecCapability]]


def available_encoders(codec: str | None = None, ffmpeg_path: str = "ffmpeg") -> list[str]:
    """Filter locally verified encoders by codec.

    Returns:
        Matching encoder names, or all usable encoders if no codec is specified.

    """
    snapshot = probe_video_codecs(ffmpeg_path)
    return [
        name
        for name, item in snapshot["encoders"].items()
        if (codec is None or item["codec"] == codec) and item["state"] == "available"
    ]


def available_decoders(codec: str | None = None, ffmpeg_path: str = "ffmpeg") -> list[str]:
    """Filter locally verified decoders by codec.

    Returns:
        Matching decoder names in measured preference order.

    """
    snapshot = probe_video_codecs(ffmpeg_path)
    return [
        name
        for name, item in snapshot["decoders"].items()
        if (codec is None or item["codec"] == codec) and item["state"] == "available"
    ]


def detect_video_dimensions(annexb: bytes, codec: CodecId) -> tuple[int, int] | None:
    """Read dimensions missing from the MPEG-TS program map.

    Returns:
        The size in the H.264 or HEVC parameter set, or None if unknown.
        AV1 uses the dimensions negotiated with the peer instead.

    """
    if codec is CodecId.H264:
        return h264_dimensions(annexb)
    if codec is CodecId.H265:
        return hevc_dimensions(annexb)
    return None


# Three red 320x240 frames, above hardware minimum dimensions.
PROBE_SAMPLES = {
    "h264": (
        "AAAAAQkQAAAAAWdCwA3aBQfsBEAAAAMAQAAADyPFCqgAAAABaM4PyAAAAAFliIQ6EYoAAhjxwABA9jgACHlJ"
        "ycnJycnJycnJycnJycnJycnJ111111111111111111111111111111111111111111111111111111111111"
        "111111111111111111114AAAAAFlAyiIQ6EYoAAhjxwABA9jgACHlJycnJycnJycnJycnJycnJycnJ111111"
        "111111111111111111111111111111111111111111111111111111111111111111111111114AAAABZQGS"
        "IhDoRigACGPHAAED2OAAIeUnJycnJycnJycnJycnJycnJycnJycnXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
        "XXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXgAAAAAEJMAAAAAFBmiAmgMsAAAABQQMpogJo"
        "DLAAAAABQQGSaICaAywAAAABCTAAAAABQZpAKoDLAAAAAUEDKaQCqAywAAAAAUEBkmkAqgMs"
    ),
    "hevc": (
        "AAAAAUYBEAAAAAFAAQwB//8BYAAAAwCQAAADAAADADy6AkAAAAABQgEBAWAAAAMAkAAAAwAAAwA8oAoIDxZb"
        "pKTC8BaAgAAAAwCAAAAPBAAAAAFEAcBxgxIAAAEoAa3EFic5ilLAx6f/hqv/uuKXdbI+8PI+uEjdEsRuvXCO"
        "3IYHJ1wjtqCigAlj9tQAN+ANTjAABqwO4AAASMAAAAMAA36HAAADAAADAAM+AAAAAUYBMAAAAQIB0Al4g+Ib"
        "SSRgmACwgAATsAAhoABMQACLgADagAGTASkAAAABRgEwAAABAgHQEf4g8IbSSRiYALCAABOwACGgAExAAIuA"
        "ANqAAZMBKQ=="
    ),
    "av1": (
        "EgAKCwAAAAQ8/7za+QBAMh0QAIQAAACAAAAA68huiBEmxWU3r6NFI8iQcQ0laBIAMhUwA8CAAAAGkAAAAKAA"
        "CACZI6obLxgSADITMAQBBAAABpAAAACgAAgAubMcwA=="
    ),
}
_DeviceSignature = tuple[tuple[str, int], ...] | tuple[tuple[str, int, str], ...]
_AmdAdapters = tuple[tuple[int, str, int, int], ...]
_ExecutableSignature = tuple[str, int, int]
_CacheKey = tuple[_ExecutableSignature, _DeviceSignature, _AmdAdapters]
AmfRoute = tuple[int, str]
_video_cache: dict[bool, tuple[_CacheKey, CodecCapabilities]] = {}
_probe_lock = threading.Lock()
_amf_routes: dict[tuple[str, bool], dict[str, AmfRoute]] = {}


def amf_encoder_route(
    ffmpeg_path: str,
    name: str,
    *,
    on_demand_keyframes: bool,
) -> AmfRoute | None:
    """Look up an AMF route for the requested keyframe mode.

    Returns:
        The verified adapter index and implementation, or None without a verified route.

    """
    return _amf_routes.get((ffmpeg_path, on_demand_keyframes), {}).get(name)


def device_signature() -> _DeviceSignature:
    """Identify the displays and driver versions used to invalidate cached probes.

    Returns:
        Windows display identities, flags and versions, or DRM nodes and change times.

    """
    if sys.platform != "win32":
        return tuple(
            (str(p), p.stat().st_mtime_ns) for p in sorted(Path("/sys/class/drm").glob("card*"))
        )

    class DisplayDevice(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("name", wintypes.WCHAR * 32),
            ("description", wintypes.WCHAR * 128),
            ("flags", wintypes.DWORD),
            ("identity", wintypes.WCHAR * 128),
            ("key", wintypes.WCHAR * 128),
        ]

    result: list[tuple[str, int, str]] = []
    for index in range(32):
        device = DisplayDevice()
        device.cb = ctypes.sizeof(device)
        if not ctypes.windll.user32.EnumDisplayDevicesW(None, index, ctypes.byref(device), 0):
            break
        version = ""
        with suppress(OSError):
            path = device.key.removeprefix("\\Registry\\Machine\\")
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
                version = str(winreg.QueryValueEx(key, "DriverVersion")[0])
        result.append((device.identity, device.flags, version))
    return tuple(result)


def codec_label(name: str) -> str:
    """Describe a codec backend for display.

    Returns:
        The vendor or software label followed by the backend name.

    """
    vendor = next(
        (
            label
            for suffix, label in (
                ("nvenc", "NVIDIA"),
                ("cuvid", "NVIDIA"),
                ("amf", "AMD"),
                ("qsv", "Intel"),
                ("vaapi", "VAAPI"),
                ("mediacodec", "MediaCodec"),
                ("pyav", "PyAV 软件"),
            )
            if name.endswith("_" + suffix)
        ),
        "软件",
    )
    return f"{vendor} · {name}"


CODEC_DEVICE_KEYS = ("encoder_device", "decoder_device")


def decoder_name(name: str) -> str:
    """Normalize legacy software decoder names.

    Returns:
        The canonical name, leaving AV1 variants distinct.

    """
    return name.removesuffix("_pyav") if name in {"h264_pyav", "hevc_pyav"} else name


def _is_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _codec_names(values: Mapping[object, object]) -> dict[str, str]:
    result: dict[str, str] = {}
    for key, allowed in (
        ("codec", ("h264", "hevc", "av1")),
        ("encoder", VIDEO_ENCODERS),
        ("decoder", VIDEO_DECODERS),
    ):
        value = values.get(key, "auto")
        if key == "decoder" and isinstance(value, str):
            value = decoder_name(value)
        if not isinstance(value, str) or (value != "auto" and value not in allowed):
            message = f"无效编解码选项：{key}"
            raise ValueError(message)
        result[key] = value
    return result


def _validate_pair(result: Mapping[str, str]) -> None:
    for key, mapping in (("encoder", VIDEO_ENCODERS), ("decoder", VIDEO_DECODERS)):
        if (
            result["codec"] != "auto"
            and result[key] != "auto"
            and mapping[result[key]] != result["codec"]
        ):
            message = "编解码器与视频格式不匹配"
            raise ValueError(message)


def codec_options(values: object) -> dict[str, str]:
    """Validate the public identifiers without accepting command-line fragments.

    Returns:
        Normalized codec preferences with automatic device choices omitted.

    Raises:
        ValueError: The input is malformed or an option is unknown or incompatible.

    """
    if not _is_dict(values):
        message = "编解码设置格式无效"
        raise ValueError(message)
    result = _codec_names(values)
    _validate_pair(result)
    for key in CODEC_DEVICE_KEYS:
        device = values.get(key, "auto")
        if not isinstance(device, str) or device not in {"auto", "gpu", "cpu"}:
            message = f"无效编解码设备：{key}"
            raise ValueError(message)
        if device != "auto":
            result[key] = device
    return result


def _backend_name(raw_name: object, *, decoders: bool) -> str | None:
    if isinstance(raw_name, str):
        if not decoders:
            return raw_name
        if raw_name in {"h264_pyav_d3d11va", "hevc_pyav_d3d11va", "av1_pyav_d3d11va"}:
            return None
        return decoder_name(raw_name)
    message = "能力后端无效"
    raise ValueError(message)


def _checked_backends(
    items: object,
    mapping: Mapping[str, str],
    *,
    decoders: bool,
) -> dict[str, CodecCapability]:
    if not _is_dict(items) or len(items) > len(mapping) + (5 if decoders else 0):
        message = "能力信息过长"
        raise ValueError(message)
    result: dict[str, CodecCapability] = {}
    for raw_name, item in items.items():
        name = _backend_name(raw_name, decoders=decoders)
        if name is None:
            continue
        if name not in mapping or not _is_dict(item) or item.get("codec") != mapping[name]:
            message = "能力后端无效"
            raise ValueError(message)
        if item.get("state") == "available":
            result[name] = {"codec": mapping[name], "state": "available"}
    return result


def checked_capabilities(value: object) -> CodecCapabilities:
    """Validate untrusted peer data.

    Returns:
        Only known, available backends with public fields.

    Raises:
        ValueError: The capability structure or a backend identifier is invalid.

    """
    if not _is_dict(value) or not value.keys() <= {"encoders", "decoders"}:
        message = "能力信息无效"
        raise ValueError(message)
    return {
        "encoders": _checked_backends(value.get("encoders", {}), VIDEO_ENCODERS, decoders=False),
        "decoders": _checked_backends(value.get("decoders", {}), VIDEO_DECODERS, decoders=True),
    }


def public_capabilities(snapshot: _CapabilityView) -> CodecCapabilities:
    """Strip diagnostics and unverified entries before advertising capabilities.

    Returns:
        A snapshot containing only the public capabilities sent to peers.

    """
    return checked_capabilities({
        kind: {
            name: item
            for name, item in snapshot.get(kind, {}).items()
            if item["state"] == "available"
        }
        for kind in ("encoders", "decoders")
    })


def available_implementations(
    capabilities: _CapabilityView | None,
    kind: str,
    codec: str,
) -> list[str]:
    """Filter a capability snapshot by direction and codec.

    Returns:
        Available implementation names in alphabetical order.

    """
    if capabilities is None:
        return []
    return sorted(
        name
        for name, item in capabilities.get(kind, {}).items()
        if item["codec"] == codec and item.get("state") == "available"
    )


def _decoder_uses_gpu(name: str) -> bool:
    return name.endswith(("_cuvid", "_amf", "_qsv", "_vaapi", "_mediacodec"))


def _matching_encoders(
    entries: Mapping[str, CodecCapability],
    codec: str,
    options: Mapping[str, str],
) -> Iterator[str]:
    device = options.get("encoder_device", "auto")
    encoder = options["encoder"]
    automatic = encoder == "auto"
    for name in sorted(entries, key=lambda n: n.startswith("lib")):
        if name.endswith(("_vaapi", "_mediacodec")):
            continue
        if entries[name]["codec"] != codec or (not automatic and encoder != name):
            continue
        if device == "auto" or device == ("cpu" if name.startswith("lib") else "gpu"):
            yield name


def _matching_decoders(
    entries: Mapping[str, CodecCapability],
    codec: str,
    options: Mapping[str, str],
) -> Iterator[str]:
    device = options.get("decoder_device", "auto")
    decoder = options["decoder"]
    automatic = decoder == "auto"
    for name in sorted(entries, key=lambda n: (not _decoder_uses_gpu(n), n in {"hevc", "av1"})):
        if device != "auto" and device != ("gpu" if _decoder_uses_gpu(name) else "cpu"):
            continue
        if entries[name]["codec"] == codec and (automatic or decoder == name):
            yield name


def compatible_choices(
    remote: _CapabilityView,
    local: _CapabilityView,
    preference: Mapping[str, object],
) -> list[dict[str, str]]:
    """Pair remote encoders with local decoders, retaining probe order within ties.

    Returns:
        Compatible selections in negotiation order.

    Raises:
        ValueError: The preferences are invalid or there is no matching pair.

    """
    options = codec_options(preference)
    encoders = remote.get("encoders", {})
    decoders = local.get("decoders", {})
    if "hevc_pyav" in decoders:
        decoders = checked_capabilities({"decoders": decoders})["decoders"]
    result: list[dict[str, str]] = []
    for codec in ("h264", "hevc", "av1"):
        if options["codec"] != "auto" and options["codec"] != codec:
            continue
        matches: list[str] | None = None
        for encoder in _matching_encoders(encoders, codec, options):
            if matches is None:
                matches = list(_matching_decoders(decoders, codec, options))
            result.extend(
                {"codec": codec, "encoder": encoder, "decoder": decoder} for decoder in matches
            )
    if not result:
        message = "所选编解码器不可用或双方没有共同视频格式，请重新选择"
        raise ValueError(message)
    return result


_AV1_TEMPORAL_DELIMITER = 2


def sample_packets(codec: str) -> list[Packet]:
    """Split the built-in three-frame sample for decoder validation.

    Returns:
        A fresh sequence of packets in the 90 kHz timestamp domain.

    """
    data = base64.b64decode(PROBE_SAMPLES[codec])
    units: list[bytes] = []
    if codec == "av1":
        current = bytearray()
        for kind, _, raw in sized_av1_obus(data):
            if kind == _AV1_TEMPORAL_DELIMITER and current:
                units.append(bytes(current))
                current.clear()
            current += raw
        if current:
            units.append(bytes(current))
    else:
        framer = VideoFramer(codec)
        units = framer.push(data)
        units.extend(framer.flush())
    codec_id = CodecId(codec)
    return [Packet(data=unit, codec=codec_id, pts=index * 3000) for index, unit in enumerate(units)]


_SAMPLE_WIDTH = 320
_SAMPLE_HEIGHT = 240
_SAMPLE_COUNT = 3
_MIN_RED = 200
_MAX_OTHER = 40


class _Process(Protocol):
    def wait(self, timeout: float) -> int: ...
    def kill(self) -> None: ...


@runtime_checkable
class _ProcessBackend(Protocol):
    @property
    def process(self) -> _Process | None: ...
    def stderr_text(self) -> str: ...


@runtime_checkable
class _KeyframeEncoder(Protocol):
    force_keyframe: bool


@dataclass(frozen=True, slots=True, kw_only=True)
class EncoderProbe:
    """Frame size and requested recovery-point schedule for one encoder check."""

    width: int = _SAMPLE_WIDTH
    height: int = _SAMPLE_HEIGHT
    keyframes: Literal["normal", "immediate", "cross_period"] = "normal"

    def frame_schedule(self, stream: StreamInfo) -> tuple[int, int]:
        """Choose the sampling cadence.

        Returns:
            Frame duration in 90 kHz ticks and the requested keyframe index.

        """
        if self.keyframes == "normal":
            return 3000, 8
        step = round(90000 / (stream.framerate or 30))
        # Request two frames past the normal two-second keyframe interval.
        request = round(180000 / step) + 2 if self.keyframes == "cross_period" else 8
        return step, request


_DEFAULT_PROBE = EncoderProbe()
_PERIOD_PROBE = EncoderProbe(keyframes="cross_period")


def _check_immediate(output: list[Packet], pts: int) -> None:
    if len(output) != 1 or output[0].pts != pts:
        message = "编码器未立即输出当前帧"
        raise RuntimeError(message)


def _keyframe_requester(adapter: BaseEncoder) -> _KeyframeEncoder:
    if not isinstance(adapter, _KeyframeEncoder) or (
        isinstance(adapter, _ProcessBackend)
        and adapter.process is not None
        and not getattr(adapter, "supports_on_demand_keyframes", False)
    ):
        message = "该编码后端不支持会话内请求关键帧"
        raise RuntimeError(message)
    return adapter


def _collect_packets(packets: list[Packet], output: list[Packet], size: int) -> int:
    size += sum(packet.size for packet in output)
    if size > MAX_UNIT:
        message = "编码输出过大"
        raise RuntimeError(message)
    packets.extend(output)
    return size


def _verify_encoder(
    adapter: BaseEncoder,
    settings: EncoderProbe,
    check_cancel: Callable[[], None],
) -> None:
    on_demand = settings.keyframes != "normal"
    requester = _keyframe_requester(adapter) if on_demand else None
    step, request = settings.frame_schedule(adapter.stream)
    count = request + 4
    packets: list[Packet] = []
    size = 0
    pixels = tuple(
        bytes((blue, 32, 200, 255)) * (settings.width * settings.height) for blue in (0, 192)
    )
    for index in range(count):
        check_cancel()
        if requester is not None:
            requester.force_keyframe = index == request
        pts = index * step
        output = adapter.encode(
            Frame(data=pixels[index % 2], width=settings.width, height=settings.height, pts=pts),
        )
        if on_demand:
            _check_immediate(output, pts)
        size = _collect_packets(packets, output, size)
    _collect_packets(packets, adapter.flush(), size)
    if len(packets) != count or not packets[0].keyframe:
        message = "编码未输出完整有效帧"
        raise RuntimeError(message)
    if on_demand:
        _verify_on_demand_frames(adapter.stream, packets, request * step)


def _verify_decoder(adapter: BaseDecoder, check_cancel: Callable[[], None]) -> None:
    frames: list[Frame] = []
    adapter.output_callback = frames.append
    for packet in sample_packets(adapter.codec):
        check_cancel()
        frames.extend(adapter.decode(packet))
    frames.extend(adapter.flush())
    if len(frames) != _SAMPLE_COUNT or any(
        f.width != _SAMPLE_WIDTH
        or f.height != _SAMPLE_HEIGHT
        or len(f.data) != _SAMPLE_WIDTH * _SAMPLE_HEIGHT * 4
        or f.data[2] < _MIN_RED
        or f.data[0] > _MAX_OTHER
        or f.data[1] > _MAX_OTHER
        for f in frames
    ):
        message = "解码未输出正确画面"
        raise RuntimeError(message)


def _kill_process(adapter: BaseEncoder | BaseDecoder) -> None:
    if isinstance(adapter, _ProcessBackend) and (process := adapter.process) is not None:
        with suppress(OSError):
            process.kill()


def _exercise_backend(
    adapter: BaseEncoder | BaseDecoder,
    settings: EncoderProbe,
    check_cancel: Callable[[], None],
) -> None:
    check_cancel()
    adapter.open()
    check_cancel()
    if isinstance(adapter, BaseEncoder):
        _verify_encoder(adapter, settings, check_cancel)
    else:
        _verify_decoder(adapter, check_cancel)
    if (
        isinstance(adapter, _ProcessBackend)
        and (process := adapter.process) is not None
        and process.wait(timeout=1) != 0
    ):
        raise RuntimeError(adapter.stderr_text())


def _validation_failure(adapter: BaseEncoder | BaseDecoder, exc: Exception) -> str:
    failure = str(exc) or type(exc).__name__
    if isinstance(adapter, _ProcessBackend):
        stderr = adapter.stderr_text()
        if stderr and stderr != failure:
            return f"{failure}: {stderr}"
    return failure


def verify_backend(
    adapter: BaseEncoder | BaseDecoder,
    *,
    settings: EncoderProbe = _DEFAULT_PROBE,
    cancel: threading.Event | None = None,
    timeout: float = 8.0,
) -> str | None:
    """Exercise the actual adapter with a watchdog, including output validation.

    Returns:
        A bounded failure description, or None after successful validation and cleanup.

    """
    failure: str | None = None
    done, expired = threading.Event(), threading.Event()

    def check_cancel() -> None:
        if expired.is_set() or (cancel is not None and cancel.is_set()):
            message = "探测已取消"
            raise RuntimeError(message)

    def close() -> None:
        if expired.is_set():
            _kill_process(adapter)
        adapter.close()

    def run() -> None:
        nonlocal failure
        callback = getattr(adapter, "output_callback", None)
        try:
            with media_resources() as resources:
                resources.callback(close)
                _exercise_backend(adapter, settings, check_cancel)
        except Exception as exc:
            logger.debug("编解码验证失败: %s", adapter.name, exc_info=True)
            failure = _validation_failure(adapter, exc)
        finally:
            if not isinstance(adapter, BaseEncoder):
                adapter.output_callback = callback
            done.set()

    worker = threading.Thread(target=run, name="codec-validation", daemon=True)
    worker.start()
    deadline = time.monotonic() + timeout
    while not done.wait(0.05):
        if time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
            expired.set()
            _kill_process(adapter)
            worker.join(timeout=3)
            return "探测已取消" if cancel is not None and cancel.is_set() else "编解码探测超时"
    return failure[:1500] if failure else None


def _verify_on_demand_frames(
    stream: StreamInfo,
    packets: Iterable[Packet],
    requested_pts: int,
) -> None:
    native = import_module(".inprocess", __package__)
    decoder_type: type[InprocessDecoder] = native.InprocessDecoder
    recovered_pts: list[int | None] = []
    for packet, point in _recovery_points(RecoveryPoint(), packets):
        decoder = decoder_type(stream)
        decoder.native_output = True
        _verify_recovery_point(decoder, point, stream)
        recovered_pts.append(packet.pts)
    if recovered_pts != [0, requested_pts]:
        message = f"关键帧未按请求产生：{recovered_pts}"
        raise RuntimeError(message)


def _recovery_points(
    tracker: RecoveryPoint,
    packets: Iterable[Packet],
) -> Iterator[tuple[Packet, Packet]]:
    for packet in packets:
        tracker.observe(packet)
        point = tracker.recover(packet)
        if point is not None:
            yield packet, point
        elif packet.keyframe:
            message = "编码器输出了不可独立恢复的关键帧"
            raise RuntimeError(message)


def _verify_recovery_point(decoder: BaseDecoder, point: Packet, stream: StreamInfo) -> None:
    with media_resources() as resources:
        resources.callback(decoder.close)
        decoder.open()
        frames = decoder.decode(point)
        frames.extend(decoder.flush())
        if not any((f.width, f.height) == (stream.width, stream.height) for f in frames):
            message = "关键帧无法独立解码"
            raise RuntimeError(message)


class _AmfEntry(Protocol):
    name: str

    def factory(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig,
        /,
        *,
        route: AmfRoute,
    ) -> BaseEncoder: ...


def _is_amf_encoder(entry: _Candidate, kind: str) -> TypeGuard[_AmfEntry]:
    return kind == "encoders" and entry.name.endswith("_amf")


def _enumerate_amd() -> tuple[_AmdAdapters, str]:
    if sys.platform != "win32":
        return (), ""
    dxgi = import_module("backend.media.video.capture.windows.dxgi_capture")
    try:
        return dxgi.amd_adapters(), ""
    except OSError as exc:
        return (), str(exc)


def _platform_supported(name: str) -> bool:
    return not (
        (name.endswith("_vaapi") and not sys.platform.startswith("linux"))
        or (name.endswith("_mediacodec") and sys.platform != "android")
        or (name.endswith("_amf") and sys.platform != "win32")
    )


class _Candidate(Protocol):
    name: str

    def is_available(self) -> bool: ...
    def factory(
        self,
        stream: StreamInfo,
        config: VideoEncodeConfig,
        /,
    ) -> BaseEncoder | BaseDecoder: ...


class _TimedDecoder(Protocol):
    @property
    def decode_ms(self) -> Sequence[float]: ...
    @property
    def convert_ms(self) -> Sequence[float]: ...


def _has_timings(adapter: object) -> TypeGuard[_TimedDecoder]:
    return hasattr(adapter, "decode_ms") and hasattr(adapter, "convert_ms")


def _record_latency(item: CodecCapability, adapter: _TimedDecoder) -> None:
    # Exclude cold start and EOS flush from steady-state timings.
    decode, convert = adapter.decode_ms, adapter.convert_ms
    calls, frames = len(decode) - 2, len(convert) - 1
    if calls > 0 and frames > 0:
        item["latency_ms"] = (
            sum(islice(decode, 1, calls + 1)) / calls + sum(islice(convert, 1, None)) / frames
        )


@dataclass
class _VideoProbe:
    path: str
    ffmpeg: ProbeResult
    adapters: _AmdAdapters
    adapter_error: str
    cancel: threading.Event | None
    settings: EncoderProbe
    routes: dict[str, AmfRoute] = field(default_factory=dict[str, AmfRoute])

    def check(self, kind: str, entry: _Candidate, item: CodecCapability) -> str:
        if not _platform_supported(entry.name):
            return "当前平台或 FFmpeg 不提供此后端"
        codec = item["codec"]
        cfg = VideoEncodeConfig(
            codec=codec,
            encoder=entry.name,
            decoder=entry.name,
            ffmpeg_path=self.path,
            preset="ultrafast",
            realtime=True,
            on_demand_keyframes=self.settings.keyframes != "normal",
        )
        stream = StreamInfo(
            codec=CodecId(codec),
            width=_SAMPLE_WIDTH,
            height=_SAMPLE_HEIGHT,
            framerate=30,
        )
        if _is_amf_encoder(entry, kind):
            route, reason = self._probe_amf(entry, stream, cfg)
            if route is not None:
                self.routes[entry.name] = route
            if self.adapter_error:
                return f"DXGI 适配器枚举失败：{self.adapter_error}"
            return reason
        if not entry.is_available():
            return "当前平台或 FFmpeg 不提供此后端"
        if self.cancelled():
            return "探测已取消"
        adapter: BaseEncoder | BaseDecoder = entry.factory(stream, cfg)
        failure = verify_backend(adapter, cancel=self.cancel, settings=self.settings)
        if not failure and _has_timings(adapter):
            _record_latency(item, adapter)
        return failure or ""

    def _try_amf(
        self,
        entry: _AmfEntry,
        stream: StreamInfo,
        config: VideoEncodeConfig,
        route: AmfRoute,
    ) -> str | None:
        try:
            encoder = entry.factory(stream, config, route=route)
            return verify_backend(encoder, cancel=self.cancel, settings=self.settings)
        except Exception as exc:
            logger.debug("AMF 编码验证失败: %s / %s", entry.name, route[1], exc_info=True)
            return str(exc) or type(exc).__name__

    def _probe_amf(
        self,
        entry: _AmfEntry,
        stream: StreamInfo,
        config: VideoEncodeConfig,
    ) -> tuple[AmfRoute | None, str]:
        av = import_module("av")
        reasons: list[str] = []
        for index, name, *_ in self.adapters:
            for implementation, exposed in (
                ("pyav", entry.name in av.codecs_available),
                ("ffmpeg", self.ffmpeg.has_encoder(entry.name)),
            ):
                if self.cancelled():
                    return None, "探测已取消"
                if not exposed:
                    reasons.append(f"{name} ({implementation}): 无编码接口")
                    continue
                route = index, implementation
                reason = self._try_amf(entry, stream, config, route)
                if not reason:
                    logger.info(
                        "AMF 编码验证通过: %s / %s / DXGI %d %s; 先前尝试: %s",
                        entry.name,
                        implementation,
                        index,
                        name,
                        " | ".join(reasons) or "无",
                    )
                    return route, ""
                reasons.append(f"DXGI {index} {name} ({implementation}): {reason}")
        reason = " | ".join(reasons) or "未发现 AMD 硬件适配器"
        logger.info("AMF 编码不可用: %s: %s", entry.name, reason)
        return None, reason

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def collect(
        self,
        snapshot: CodecCapabilities,
        progress: Callable[[CodecCapabilities], None] | None,
    ) -> bool:
        codecs = import_module("backend.registry.codec_registry")
        if self.cancelled():
            return False
        registry: CodecRegistry = codecs.build_default_registry(self.path)
        for kind, entries in snapshot.items():
            for codec, entry in registry.candidates(kind):
                if self.cancelled():
                    return False
                item: CodecCapability = {"codec": codec, "state": "pending", "reason": ""}
                reason = self.check(kind, entry, item)
                if self.cancelled():
                    return False
                item["state"] = "unavailable" if reason else "available"
                item["reason"] = reason
                entries[entry.name] = item
                if progress:
                    progress(snapshot)
        if self.cancelled():
            return False
        snapshot["decoders"] = dict(
            sorted(
                snapshot["decoders"].items(),
                key=lambda pair: (pair[1]["codec"], pair[1].get("latency_ms", float("inf"))),
            ),
        )
        return not self.cancelled()


def _executable_signature(path: str) -> _ExecutableSignature:
    resolved = Path(shutil.which(path) or path)
    stat = resolved.stat() if resolved.is_file() else None
    return str(resolved.resolve()), stat.st_size if stat else 0, stat.st_mtime_ns if stat else 0


def probe_video_codecs(
    ffmpeg_path: str = "ffmpeg",
    *,
    refresh: bool = False,
    cancel: threading.Event | None = None,
    progress: Callable[[CodecCapabilities], None] | None = None,
    on_demand_keyframes: bool = False,
) -> CodecCapabilities:
    """Probe registered implementations and cache only completed snapshots.

    Returns:
        The verified capabilities, or an uncached partial snapshot on cancellation.

    """
    if cancel is not None and cancel.is_set():
        return {"encoders": {}, "decoders": {}}
    path = resolve_ffmpeg_path(ffmpeg_path)
    executable = _executable_signature(path)
    adapters, adapter_error = _enumerate_amd()
    key: _CacheKey = executable, device_signature(), adapters
    with _probe_lock:
        if cancel is not None and cancel.is_set():
            return {"encoders": {}, "decoders": {}}
        cached = _video_cache.get(on_demand_keyframes)
        if not refresh and cached is not None and cached[0] == key:
            return cached[1]
        probe_ffmpeg.cache_clear()
        probe = _VideoProbe(
            path=path,
            ffmpeg=probe_ffmpeg(path),
            adapters=adapters,
            adapter_error=adapter_error,
            cancel=cancel,
            settings=_PERIOD_PROBE if on_demand_keyframes else _DEFAULT_PROBE,
        )
        snapshot: CodecCapabilities = {"encoders": {}, "decoders": {}}
        if not probe.collect(snapshot, progress):
            return snapshot
        _amf_routes[path, on_demand_keyframes] = probe.routes
        _video_cache[on_demand_keyframes] = key, snapshot
        return snapshot
