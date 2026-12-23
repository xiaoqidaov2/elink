# Copyright (c) 2026 Elink contributors
"""D3D12 纹理封装.

与 D3D11 版本同为**描述符**而非真实资源：D3D12 的资源还必须带「状态」
（``D3D12_RESOURCE_STATE_*``），状态错了会触发 GPU 校验错误，所以这里把
state 一并记在描述符里，供 zerocopy 通路检查。
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.errors.base import ElinkError, ErrorCode
from backend.media.frame import Frame, FrameDomain, PixelFormat

if TYPE_CHECKING:
    from backend.media.timebase import Timebase

DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_FORMAT_NV12 = 103

_HEADER = struct.Struct("<QIII")

#: 常用资源状态
RESOURCE_STATE_COMMON = 0x00000000
RESOURCE_STATE_COPY_DEST = 0x00000400
RESOURCE_STATE_COPY_SOURCE = 0x00000800
RESOURCE_STATE_RENDER_TARGET = 0x00000004
RESOURCE_STATE_PIXEL_SHADER_RESOURCE = 0x00000080


class TextureError(ElinkError):
    """不支持的 D3D12 纹理或帧内存域."""

    code = ErrorCode.NOT_SUPPORTED


@dataclass(frozen=True)
class TextureDesc:
    """记录 D3D12 纹理的尺寸、格式和共享信息."""

    width: int
    height: int
    format: int = DXGI_FORMAT_B8G8R8A8_UNORM
    shared_handle: int = 0
    state: int = RESOURCE_STATE_COMMON

    def validate(self) -> None:
        """检查纹理尺寸.

        Raises:
            TextureError: 宽度或高度不是正数。

        """
        if self.width <= 0 or self.height <= 0:
            message = f"非法纹理尺寸: {self.width}x{self.height}"
            raise TextureError(message)


class D3D12Texture:
    """在 D3D12 描述符与 GPU 帧之间传递共享句柄、尺寸和资源状态."""

    domain = FrameDomain.D3D12

    def __init__(self, desc: TextureDesc) -> None:
        """验证并保留纹理描述符，不创建 GPU 资源."""
        desc.validate()
        self.desc = desc

    def to_frame(self, pts: int, timebase: Timebase) -> Frame:
        """把纹理标记为指定显示时间的 GPU 帧.

        Returns:
            只记录句柄、尺寸和资源状态的帧；调用方负责保持纹理有效。

        Raises:
            TextureError: 描述符字段超出帧头可表示的范围。

        """
        desc = self.desc
        try:
            data = _HEADER.pack(desc.shared_handle, desc.width, desc.height, desc.state)
        except struct.error as exc:
            message = "D3D12 纹理描述超出帧头范围"
            raise TextureError(message, detail=str(exc)) from exc
        return Frame(
            data=data,
            timebase=timebase,
            pts=pts,
            width=desc.width,
            height=desc.height,
            pixel_format=PixelFormat.BGRA,
            domain=self.domain,
        )

    @classmethod
    def from_frame(cls, frame: Frame) -> D3D12Texture:
        """从 GPU 帧中还原纹理描述符.

        Returns:
            借用共享句柄的描述符，不取得原帧的资源所有权。

        Raises:
            TextureError: 内存域不符、帧头不可读或纹理尺寸无效。

        """
        if frame.domain is not FrameDomain.D3D12:
            message = "帧不在 D3D12 域，不能当成纹理使用"
            raise TextureError(message, detail=f"domain={frame.domain.value}")
        data = frame.data
        try:
            if isinstance(data, memoryview) and not data.c_contiguous:
                data = data[: _HEADER.size].tobytes()
            handle, width, height, state = _HEADER.unpack_from(data)
        except (struct.error, ValueError) as exc:
            message = "无法读取 D3D12 纹理帧头"
            raise TextureError(message, detail=str(exc)) from exc
        return cls(TextureDesc(width=width, height=height, shared_handle=handle, state=state))

    def describe(self) -> str:
        """生成 D3D12 纹理摘要.

        Returns:
            纹理尺寸、格式和资源状态的文本表示。

        """
        return (
            f"D3D12Texture {self.desc.width}x{self.desc.height} "
            f"fmt={self.desc.format} state=0x{self.desc.state:X}"
        )
