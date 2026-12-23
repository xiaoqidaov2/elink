# Copyright (c) 2026 Elink contributors
"""D3D12 零拷贝通路.

与 D3D11 版本规则一致，但多一条约束：D3D12 资源有「状态」，直通前必须
确认纹理处于可被下游读取的状态（例如 ``PIXEL_SHADER_RESOURCE``）；
状态不匹配时同样报错，由调用方插入一次显式的状态转换屏障。
"""

from __future__ import annotations

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import Frame, FrameDomain
from backend.media.video.hwaccel.d3d12.texture import (
    RESOURCE_STATE_COMMON,
    RESOURCE_STATE_PIXEL_SHADER_RESOURCE,
    D3D12Texture,
    TextureError,
)

logger = get_logger(__name__)


class ZeroCopyError(ElinkError):
    """帧内存域、纹理描述或资源状态不满足 D3D12 直通条件."""

    code = ErrorCode.NOT_SUPPORTED


class D3D12ZeroCopyPath:
    """转发处于可读状态的 D3D12 帧，不执行资源转换屏障."""

    name = "d3d12_zerocopy"

    def __init__(
        self,
        require_domain: FrameDomain = FrameDomain.D3D12,
        readable_states: tuple[int, ...] = (
            RESOURCE_STATE_COMMON,
            RESOURCE_STATE_PIXEL_SHADER_RESOURCE,
        ),
    ) -> None:
        """指定下游接受的内存域和可直接读取的资源状态."""
        self.require_domain = require_domain
        self.readable_states = readable_states
        self._passed = 0

    def route(self, frame: Frame) -> Frame:
        """检查内存域、纹理帧头和当前状态后转发.

        Returns:
            原帧，资源状态和所有权不变。

        Raises:
            ZeroCopyError: 内存域不符、纹理描述无效或需要状态转换屏障。

        """
        if not self.can_route(frame):
            message = f"帧不在 {self.require_domain.value} 域，无法走零拷贝"
            raise ZeroCopyError(
                message,
                detail=f"实际 domain={frame.domain.value}",
            )
        try:
            texture = D3D12Texture.from_frame(frame)
        except TextureError as exc:
            message = "帧不是合法的 D3D12 纹理描述"
            raise ZeroCopyError(message, detail=str(exc)) from exc

        state = texture.desc.state
        if state not in self.readable_states:
            message = "纹理状态不可读，需先做状态转换屏障"
            raise ZeroCopyError(message, detail=f"state=0x{state:X}")
        self._passed += 1
        return frame

    def can_route(self, frame: Frame) -> bool:
        """仅预检内存域，不解析帧头或检查资源状态.

        Returns:
            内存域匹配时为 True；最终可读性由 route 检查。

        """
        return frame.domain is self.require_domain

    def stats(self) -> dict[str, int]:
        """获取 D3D12 直通统计快照.

        Returns:
            通过内存域、帧头和状态检查的累计帧数，键为 passed。

        """
        return {"passed": self._passed}
