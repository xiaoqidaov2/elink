# Copyright (c) 2026 Elink contributors
"""原样传递 D3D11 帧，跨域时需由调用方显式上传或下载.

采集帧可以只在 Frame.owner 中持有纹理租约，不一定有序列化的共享句柄。
因此这里检查内存域，不尝试解析帧头或访问原生纹理。
"""

from __future__ import annotations

from backend.errors.base import ElinkError, ErrorCode
from backend.logging.logger import get_logger
from backend.media.frame import Frame, FrameDomain

logger = get_logger(__name__)


class ZeroCopyError(ElinkError):
    """下游无法直接使用该帧所在内存域的纹理."""

    code = ErrorCode.NOT_SUPPORTED


class D3D11ZeroCopyPath:
    """把 D3D11 帧连同原有纹理租约传给渲染器或编码器."""

    name = "d3d11_zerocopy"

    def __init__(self, require_domain: FrameDomain = FrameDomain.D3D11) -> None:
        """绑定下游所需的内存域，默认接受 D3D11 帧."""
        self.require_domain = require_domain
        self._passed = 0

    @property
    def passed_frames(self) -> int:
        """本通路成功转发的帧数，不含域检查失败的帧."""
        return self._passed

    def route(self, frame: Frame) -> Frame:
        """检查内存域后转发，不复制或接管纹理.

        Returns:
            持有原始资源引用的同一个帧对象。

        Raises:
            ZeroCopyError: 输入帧需要显式跨域传输。

        """
        if not self.can_route(frame):
            message = f"帧不在 {self.require_domain.value} 域，无法走零拷贝"
            raise ZeroCopyError(
                message,
                detail=f"实际 domain={frame.domain.value}；请显式插入 hwupload/hwdownload",
            )
        self._passed += 1
        return frame

    def can_route(self, frame: Frame) -> bool:
        """判断下游能否直接接收帧所在的内存域.

        Returns:
            内存域匹配时为 True，不改变转发计数。

        """
        return frame.domain is self.require_domain

    def stats(self) -> dict[str, int]:
        """获取 D3D11 直通统计快照.

        Returns:
            自创建以来成功转发的帧数，键为 passed。

        """
        return {"passed": self._passed}
