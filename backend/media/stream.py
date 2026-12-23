# Copyright (c) 2026 Elink contributors
"""描述一路媒体的编码格式与时间基."""

from __future__ import annotations

import enum
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from backend.media.timebase import Timebase

if TYPE_CHECKING:
    from typing import TypedDict, Unpack


class MediaType(enum.StrEnum):
    """标识音频或视频流."""

    VIDEO = "video"
    AUDIO = "audio"


class CodecId(enum.StrEnum):
    """协议约定的编解码标识."""

    H264 = "h264"
    H265 = "hevc"
    AV1 = "av1"
    AAC = "aac"
    OPUS = "opus"
    FLAC = "flac"

    @property
    def media_type(self) -> MediaType:
        """返回编解码格式所属的媒体类别."""
        return MediaType.AUDIO if self in _AUDIO_CODECS else MediaType.VIDEO


_AUDIO_CODECS = frozenset({CodecId.AAC, CodecId.OPUS, CodecId.FLAC})

if TYPE_CHECKING:

    class _StreamChanges(TypedDict, total=False):
        stream_id: int
        media_type: MediaType
        codec: CodecId
        timebase: Timebase
        width: int
        height: int
        framerate: float
        sample_rate: int
        channels: int
        extra_data: bytes | None
        metadata: dict[str, object]


@dataclass
class StreamInfo:
    """一路流的描述信息.

    ``stream_id`` 在本端内唯一；``extra_data`` 存放解码所需参数集
    （H.264/HEVC 的 Annex-B 参数集、AV1 的 sequence header OBU 等）。
    """

    stream_id: int = 0
    media_type: MediaType = MediaType.VIDEO
    codec: CodecId = CodecId.H264
    timebase: Timebase = field(default_factory=Timebase.mpegts)
    width: int = 0
    height: int = 0
    framerate: float = 0.0
    sample_rate: int = 0
    channels: int = 0
    extra_data: bytes | None = None
    metadata: dict[str, object] = field(default_factory=dict[str, object])

    @property
    def is_video(self) -> bool:
        """判断是否为视频流."""
        return self.media_type is MediaType.VIDEO

    @property
    def frame_duration(self) -> int:
        """返回一帧在本地时间基下的 tick 数，仅视频且已知帧率时有效."""
        if not self.is_video or self.framerate <= 0:
            return 0
        return self.timebase.ticks(1.0 / self.framerate)

    def copy_with(self, **changes: Unpack[_StreamChanges]) -> StreamInfo:
        """保留未指定的字段，默认复制元数据以隔离两路流的写入.

        Returns:
            使用新参数的流描述。

        """
        if "metadata" not in changes:
            changes["metadata"] = self.metadata.copy()
        return replace(self, **changes)
