# Copyright (c) 2026 Elink contributors
"""Raw video and audio frames.

采集与滤镜的输出、解码与渲染的输入都是 :class:`Frame`；它只描述「一块原始
数据 + 时间戳 + 内存域」，不携带任何编解码逻辑。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field, replace
from fractions import Fraction
from typing import TYPE_CHECKING, Protocol, TypedDict, Unpack, cast

from backend.media.stream import MediaType
from backend.media.timebase import TIMEBASE_90K, Timebase

if TYPE_CHECKING:
    from ctypes import c_void_p
    from threading import Event, Lock

    from av import VideoFrame
    from numpy import uint8
    from numpy.typing import NDArray

_FrameData = bytes | bytearray | memoryview
_AV_TIME_BASE = Fraction(TIMEBASE_90K.num, TIMEBASE_90K.den)


def contiguous(data: _FrameData) -> _FrameData:
    """Expose raw samples or pixels as a flat byte buffer.

    Returns:
        The original storage, copying only when a view is not C-contiguous.

    """
    if isinstance(data, memoryview):
        if not data.c_contiguous:
            return data.tobytes()
        if data.format != "B" or data.ndim != 1:
            return data.cast("B")
    return data


class PixelFormat(enum.StrEnum):
    """Pixel layouts supported by the capture and filter pipelines."""

    BGRA = "bgra"
    RGBA = "rgba"
    BGR = "bgr"
    RGB = "rgb"
    YUV420P = "yuv420p"
    NV12 = "nv12"

    @property
    def bytes_per_pixel(self) -> float:
        """Average bytes per pixel, including chroma for planar 4:2:0."""
        return _BYTES_PER_PIXEL[self]

    @property
    def av_name(self) -> str:
        """FFmpeg's raw pixel format name, also used by PyAV."""
        if self is PixelFormat.RGB:
            return "rgb24"
        if self is PixelFormat.BGR:
            return "bgr24"
        return self.value


_BYTES_PER_PIXEL = {
    PixelFormat.BGRA: 4.0,
    PixelFormat.RGBA: 4.0,
    PixelFormat.BGR: 3.0,
    PixelFormat.RGB: 3.0,
    PixelFormat.YUV420P: 1.5,
    PixelFormat.NV12: 1.5,
}


_PLANAR = frozenset({PixelFormat.YUV420P, PixelFormat.NV12})

_NATIVE_FORMATS = {
    "nv12": PixelFormat.NV12,
    "yuv420p": PixelFormat.YUV420P,
    "yuvj420p": PixelFormat.YUV420P,
    "bgra": PixelFormat.BGRA,
}


class FrameDomain(enum.StrEnum):
    """Memory domain of the pixels, requiring explicit upload or readback."""

    CPU = "cpu"
    D3D11 = "d3d11"
    D3D12 = "d3d12"


class TextureOwner(Protocol):
    """Shared lifetime and readback signal of a captured D3D11 texture."""

    texture: c_void_p
    lock: Lock
    failed: Event
    retired: bool


if TYPE_CHECKING:
    _FrameOwner = VideoFrame | NDArray[uint8] | TextureOwner


class _FrameChanges(TypedDict, total=False):
    timebase: Timebase
    pts: int
    media_type: MediaType
    duration: int | None
    width: int
    height: int
    pixel_format: PixelFormat | None
    linesize: int
    sample_rate: int
    channels: int
    sample_format: str
    samples: int
    domain: FrameDomain
    stream_id: int
    owner: _FrameOwner | None
    colorspace: int
    color_range: int


@dataclass
class Frame:
    """Raw payload with timing, format and optional backing storage."""

    data: _FrameData
    timebase: Timebase = field(default_factory=Timebase.mpegts)
    pts: int = 0
    media_type: MediaType = MediaType.VIDEO
    duration: int | None = None

    # 视频字段
    width: int = 0
    height: int = 0
    pixel_format: PixelFormat | None = PixelFormat.BGRA
    linesize: int = 0

    # 音频字段
    sample_rate: int = 0
    channels: int = 0
    sample_format: str = ""
    samples: int = 0

    domain: FrameDomain = FrameDomain.CPU
    stream_id: int = 0
    owner: _FrameOwner | None = None
    colorspace: int = 0
    color_range: int = 0

    def __post_init__(self) -> None:
        """Derive a missing video stride without changing audio or padded rows.

        Raises:
            ValueError: A video dimension is missing or nonpositive.

        """
        if self.media_type is MediaType.VIDEO:
            if self.width <= 0 or self.height <= 0:
                message = f"视频帧缺少有效尺寸: {self.width}x{self.height}"
                raise ValueError(message)
            if not self.linesize:
                layout = self.pixel_format or PixelFormat.BGRA
                channels = 1 if layout in _PLANAR else int(layout.bytes_per_pixel)
                self.linesize = self.width * channels

    @property
    def is_video(self) -> bool:
        """Whether video dimensions and pixel layout apply."""
        return self.media_type is MediaType.VIDEO

    @property
    def size(self) -> int:
        """Length of the exposed buffer, which may cover only the first plane."""
        return self.data.nbytes if isinstance(self.data, memoryview) else len(self.data)

    @property
    def seconds(self) -> float:
        """Presentation time in seconds."""
        return self.timebase.seconds(self.pts)

    @property
    def expected_size(self) -> int:
        """Size of packed rows with padding or tightly packed 4:2:0 planes."""
        if not self.is_video or self.pixel_format is None:
            return 0
        if self.pixel_format in _PLANAR:
            chroma = ((self.width + 1) // 2) * ((self.height + 1) // 2)
            return self.width * self.height + 2 * chroma
        return self.linesize * self.height

    def cpu_buffer(self) -> _FrameData:
        """Expose a flat buffer without an implicit GPU transfer.

        Returns:
            CPU storage, copied only for a non-contiguous view.

        Raises:
            ValueError: The frame requires explicit readback.

        """
        if self.domain is not FrameDomain.CPU:
            message = "GPU frames require explicit readback"
            raise ValueError(message)
        return contiguous(self.data)

    def packed_pixels(self) -> NDArray[uint8]:
        """View interleaved CPU pixels without consuming trailing row padding.

        Returns:
            A height-by-width-by-channel view with the actual row stride.

        Raises:
            ValueError: The layout is planar or the visible pixels do not fit.

        """
        import numpy as np

        layout = self.pixel_format or PixelFormat.BGRA
        if layout in _PLANAR:
            message = f"非交错像素格式需要原生帧: {layout}"
            raise ValueError(message)
        channels = int(layout.bytes_per_pixel)
        if self.linesize < self.width * channels:
            message = "原始视频帧像素不完整"
            raise ValueError(message)
        return np.ndarray(
            (self.height, self.width, channels),
            dtype=np.uint8,
            buffer=self.cpu_buffer(),
            strides=(self.linesize, channels, 1),
        )

    def rescaled_pts(self, target: Timebase) -> int:
        """Convert the presentation timestamp.

        Returns:
            The nearest tick in the target timebase.

        """
        return self.timebase.rescale(self.pts, target)

    def with_data(self, data: _FrameData, **changes: Unpack[_FrameChanges]) -> Frame:
        """Replace data and selected metadata without copying the buffer.

        Returns:
            A new frame retaining the owner for identical data unless explicitly overridden.

        """
        if data is not self.data:
            changes.setdefault("owner", None)
        return replace(self, data=data, **changes)

    @classmethod
    def from_av(cls, image: VideoFrame, *, native: bool = False, pts: int | None = None) -> Frame:
        """Wrap a decoded frame, interpreting an explicit PTS as 90 kHz ticks.

        Returns:
            A view of the native first plane or packed BGRA, with its backing owner.

        """
        if pts is None:
            pts = round((image.pts or 0) * (image.time_base or _AV_TIME_BASE) * TIMEBASE_90K.den)
        if native and (pixel_format := _NATIVE_FORMATS.get(image.format.name)) is not None:
            plane = image.planes[0]
            return cls(
                data=memoryview(plane),
                width=image.width,
                height=image.height,
                pixel_format=pixel_format,
                linesize=plane.line_size,
                pts=pts,
                owner=image,
                colorspace=int(image.colorspace),
                color_range=int(image.color_range),
            )
        # PyAV's return union covers all formats. Packed BGRA is always uint8.
        pixels = cast("NDArray[uint8]", image.to_ndarray(format="bgra"))
        return cls(
            data=pixels.data.cast("B"),
            width=image.width,
            height=image.height,
            pts=pts,
            owner=pixels,
        )

    def video_image(self) -> VideoFrame:
        """Access CPU pixels without changing the native owner's timestamps.

        Returns:
            The native image or a PyAV view over the interleaved pixels.

        Raises:
            ValueError: GPU readback or native planes are required for this layout.

        """
        if self.domain != FrameDomain.CPU:
            message = "GPU frames require explicit readback"
            raise ValueError(message)

        import av

        if isinstance(self.owner, av.VideoFrame):
            return self.owner
        pixels = self.packed_pixels()
        if self.size < self.linesize * self.height:
            # A PyAV plane exposes the full final stride, even if only part is visible.
            pixels = pixels.copy()
        name = (self.pixel_format or PixelFormat.BGRA).av_name
        return av.VideoFrame.from_numpy_buffer(pixels, format=name)

    def to_av(self) -> VideoFrame:
        """Export CPU pixels on the stream clock.

        Returns:
            A native frame or shared pixel view timestamped at 90 kHz.

        """
        image = self.video_image()
        image.pts = self.rescaled_pts(TIMEBASE_90K)
        image.time_base = _AV_TIME_BASE
        return image

    def bgra(self) -> Frame:
        """Provide packed pixels for CPU consumers.

        Returns:
            This frame if already BGRA, otherwise a converted frame with the same PTS.

        """
        if self.pixel_format == PixelFormat.BGRA:
            return self
        pixels = cast("NDArray[uint8]", self.video_image().to_ndarray(format="bgra"))
        return self.with_data(
            pixels.data.cast("B"),
            pixel_format=PixelFormat.BGRA,
            linesize=self.width * 4,
            owner=pixels,
        )
