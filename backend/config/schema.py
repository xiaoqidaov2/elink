# Copyright (c) 2026 Elink contributors
"""配置结构与校验.

配置是纯数据，不做任何 I/O；校验集中在 :meth:`AppConfig.validate`，
避免各模块各自校验导致规则分散。
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from typing import TYPE_CHECKING, TypedDict, TypeGuard

if TYPE_CHECKING:
    from collections.abc import Mapping

from backend.errors.base import ElinkError, ErrorCode


class ConfigError(ElinkError):
    """A configuration key or value cannot be applied."""

    code = ErrorCode.INVALID_ARGUMENT


WINDOWS_CAPTURE_BACKENDS = ("d3d11", "dxcam", "dxgi", "wgc")


class CaptureOptions(TypedDict, total=False):
    """Optional changes to the capture path, including a backend to restore on rollback."""

    backend: str | None
    gpu_enabled: bool | None
    restore_backend: str | None


@dataclass
class CaptureConfig:
    """屏幕采集。``region`` 为 (x, y, width, height)，None 表示主显示器全屏."""

    backend: str = "auto"
    region: tuple[int, int, int, int] | None = None
    fps: float = 30.0
    width: int = 0
    height: int = 0
    preference_file: str = ""

    def validate(self) -> None:
        """Validate the capture mode and its frame clock.

        Raises:
            ConfigError: The backend or frame rate is invalid.

        """
        if self.backend != "auto" and self.backend not in WINDOWS_CAPTURE_BACKENDS:
            message = f"未知采集方式: {self.backend}"
            raise ConfigError(message)
        if not math.isfinite(self.fps) or self.fps <= 0:
            message = "capture.fps 必须是大于 0 的有限数"
            raise ConfigError(message)

    def clamped_region(self) -> tuple[int, int, int, int] | None:
        """H.264 要求偶数分辨率，这里统一向下取偶.

        Returns:
            保留原点、宽高至少为 2 的偶数区域；全屏时为 None。

        """
        if self.region is None:
            return None
        x, y, w, h = self.region
        return (x, y, max(2, w - w % 2), max(2, h - h % 2))


@dataclass
class VideoEncodeConfig:
    """Encoder, decoder and realtime video settings."""

    codec: str = "h264"
    encoder: str = "libx264"
    preset: str = "veryfast"
    bitrate_kbps: int = 4000
    gop: int = 60
    pix_fmt: str = "yuv420p"
    max_b_frames: int = 0
    ffmpeg_path: str = "ffmpeg"
    realtime: bool = False
    decoder: str = "auto"
    width: int = 0
    height: int = 0
    framerate: float = 0.0  # 文件发送限帧，0 表示跟随采集；接收时为已协商帧率。
    on_demand_keyframes: bool = False
    h264_baseline_31: bool = False


@dataclass
class MuxConfig:
    """封装参数（MPEG-TS）."""

    format: str = "mpegts"
    program_number: int = 1
    transport_stream_id: int = 1
    pmt_pid: int = 0x1000
    pcr_interval_ms: int = 40


@dataclass
class TransportConfig:
    """运输层。``kind`` 为 ``file`` 时退回本地闭环，验证抽象而不引入网络."""

    kind: str = "file"
    path: str = "out/demo.ts"


@dataclass
class PipelineConfig:
    """Bound the capture queue and select its overflow policy."""

    queue_size: int = 4
    drop_oldest: bool = True  # 视频队列满时，False 保留已入队帧并跳过新帧。


@dataclass
class AudioConfig:
    """Audio capture and playback preferences."""

    enabled: bool = False
    muted: bool = False


@dataclass
class AppConfig:
    """Validated settings shared by file and desktop sessions."""

    mode: str = "loopback"
    duration_s: float = 3.0
    max_frames: int = 0
    capture: CaptureConfig = field(default_factory=CaptureConfig)
    encode: VideoEncodeConfig = field(default_factory=VideoEncodeConfig)
    mux: MuxConfig = field(default_factory=MuxConfig)
    transport: TransportConfig = field(default_factory=TransportConfig)
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    frames_dir: str = "out/frames"
    log_level: str = "INFO"

    def validate(self) -> None:
        """Validate related settings before allocating media resources.

        Raises:
            ConfigError: The mode, format or a numeric limit is invalid.

        """
        self.capture.validate()
        if self.encode.codec not in {"h264", "hevc", "av1"}:
            message = "不支持的视频格式"
            raise ConfigError(message)
        if self.mode not in {"loopback", "send", "receive"}:
            message = f"未知运行模式: {self.mode}"
            raise ConfigError(message, detail=self.mode)
        for name, value in (
            ("encode.bitrate_kbps", self.encode.bitrate_kbps),
            ("encode.gop", self.encode.gop),
            ("pipeline.queue_size", self.pipeline.queue_size),
        ):
            if value <= 0:
                message = f"{name} 必须大于 0"
                raise ConfigError(message)
        if not math.isfinite(self.encode.framerate) or self.encode.framerate < 0:
            message = "encode.framerate 必须是非负有限数"
            raise ConfigError(message)
        if not math.isfinite(self.duration_s) or self.duration_s < 0:
            message = "duration_s 必须是非负有限数"
            raise ConfigError(message)
        if self.max_frames < 0:
            message = "max_frames 不能为负"
            raise ConfigError(message)

    def to_dict(self) -> dict[str, object]:
        """Return a detached tree suitable for JSON output.

        Returns:
            A copy of the nested settings, independent of later changes.

        """
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> AppConfig:
        """Load only declared fields without mutating the caller's nested records.

        Returns:
            Validated settings with defaults for omitted fields.

        """
        config = cls()
        for key, value in data.items():
            _assign(config, key, value)
        config.validate()
        return config

    def override(self, path: str, value: object) -> None:
        """Apply one dotted CLI option to a declared configuration field.

        Raises:
            ConfigError: The path or a supplied field value is invalid.

        """
        section, dot, key = path.partition(".")
        if not dot:
            _assign(self, section, value)
            return
        target: object = getattr(self, section, None)
        if not is_dataclass(target) or isinstance(target, type):
            reason = f"未知配置路径: {path}"
            raise ConfigError(reason)
        _assign(target, key, value)


def _is_object(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict)


_REGION_FIELDS = 4


def _is_sequence(value: object) -> TypeGuard[list[object] | tuple[object, ...]]:
    return isinstance(value, (list, tuple))


def _is_region(value: object) -> TypeGuard[list[int] | tuple[int, ...]]:
    return (
        _is_sequence(value)
        and len(value) == _REGION_FIELDS
        and all(type(component) is int for component in value)
    )


def _finite_number(value: object, reason: str) -> float:
    if type(value) is not int and type(value) is not float:
        raise ConfigError(reason)
    try:
        number = float(value)
    except OverflowError as exc:
        raise ConfigError(reason) from exc
    if not math.isfinite(number):
        raise ConfigError(reason)
    return number


def _region(value: object, reason: str) -> tuple[int, int, int, int] | None:
    if value is None:
        return None
    if not _is_region(value):
        raise ConfigError(reason)
    x, y, width, height = value
    return x, y, width, height


def _require_declared_field(target: object, name: str) -> None:
    if not is_dataclass(target) or not any(item.name == name for item in fields(target)):
        reason = f"{type(target).__name__} 存在未知字段: {name}"
        raise ConfigError(reason)


def _scalar_value(current: object, value: object, reason: str) -> object:
    if isinstance(current, float):
        return _finite_number(value, reason)
    if type(value) is not type(current):
        raise ConfigError(reason)
    return value


def _assign(target: object, name: str, value: object) -> None:
    _require_declared_field(target, name)
    current: object = getattr(target, name)
    reason = f"{type(target).__name__}.{name} 配置值无效"
    if is_dataclass(current) and not isinstance(current, type):
        if not _is_object(value):
            raise ConfigError(reason)
        pending = replace(current)
        for key, item in value.items():
            _assign(pending, key, item)
        setattr(target, name, pending)
        return
    if isinstance(target, CaptureConfig) and name == "region":
        target.region = _region(value, reason)
        return
    setattr(target, name, _scalar_value(current, value, reason))
