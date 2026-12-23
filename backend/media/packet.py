# Copyright (c) 2026 Elink contributors
"""包抽象：已编码的数据单元.

编码器输出、封装输入、解封装输出、解码输入都是 :class:`Packet`。
H.264/H.265 的 ``data`` 为 Annex-B 字节流（含起始码），一个 ``Packet``
对应一个访问单元（Access Unit），即一帧。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from operator import is_

from backend.media.stream import CodecId, MediaType
from backend.media.timebase import Timebase
from backend.media.video.codec.framing import av1_keyframe

_START_CODE = b"\x00\x00\x01"
_H264_IDR = 5
_HEVC_BLA_W_LP = 16
_HEVC_CRA_NUT = 21


def split_annexb(data: bytes) -> list[bytes]:
    """按起始码切分 Annex-B 数据.

    Returns:
        去掉起始码与尾随零的非空 NAL 列表。

    """
    nals: list[bytes] = []
    positions: list[int] = []
    cursor = 0
    while True:
        idx = data.find(_START_CODE, cursor)
        if idx < 0:
            break
        positions.append(idx)
        cursor = idx + 3
    for i, start in enumerate(positions):
        begin = start + 3
        end = positions[i + 1] if i + 1 < len(positions) else len(data)
        while end > begin and data[end - 1] == 0:
            end -= 1
        if end > begin:
            nals.append(data[begin:end])
    return nals


def is_keyframe(data: bytes, *, codec: CodecId = CodecId.H264) -> bool:
    """按编码格式检查访问单元的关键帧标记.

    Returns:
        是否含 H.264 IDR、HEVC BLA/IDR/CRA 或 AV1 关键帧。

    """
    if codec is CodecId.H265:
        return any(
            _HEVC_BLA_W_LP <= ((nal[0] >> 1) & 63) <= _HEVC_CRA_NUT for nal in split_annexb(data)
        )
    if codec is CodecId.AV1:
        return av1_keyframe(data)
    if codec is not CodecId.H264:
        return False
    return any((nal[0] & 0x1F) == _H264_IDR for nal in split_annexb(data))


@dataclass
class Packet:
    """一个已编码的访问单元."""

    data: bytes
    codec: CodecId = CodecId.H264
    timebase: Timebase = field(default_factory=Timebase.mpegts)
    pts: int | None = None
    dts: int | None = None
    duration: int | None = None
    stream_id: int = 0
    keyframe: bool = False
    eos: bool = False

    def __post_init__(self) -> None:
        """补全缺失的解码时间戳和关键帧标记.

        Raises:
            ValueError: 调用方传入 None 而非字节数据。

        """
        if is_(self.data, None):
            message = "Packet.data 不能为空"
            raise ValueError(message)
        if self.dts is None:
            self.dts = self.pts
        if not self.keyframe:
            self.keyframe = is_keyframe(self.data, codec=self.codec)

    @property
    def size(self) -> int:
        """编码数据的字节数."""
        return len(self.data)

    @property
    def media_type(self) -> MediaType:
        """编码格式所属的媒体类型."""
        return self.codec.media_type

    @property
    def seconds(self) -> float:
        """以秒表示的显示时间，缺少 PTS 时为零."""
        return self.timebase.seconds(self.pts or 0)

    def rescaled_pts(self, target: Timebase) -> int | None:
        """换算显示时间戳.

        Returns:
            目标时间基下的 PTS，未设置时为 None。

        """
        return None if self.pts is None else self.timebase.rescale(self.pts, target)

    def rescaled_dts(self, target: Timebase) -> int | None:
        """换算解码时间戳.

        Returns:
            目标时间基下的 DTS，未设置时为 None。

        """
        return None if self.dts is None else self.timebase.rescale(self.dts, target)
