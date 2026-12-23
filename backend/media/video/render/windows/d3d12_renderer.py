# Copyright (c) 2026 Elink contributors
"""D3D12 渲染端.

D3D12 的交换链（``IDXGISwapChain3`` + 命令队列 + 围栏）比 D3D11 更啰嗦，
Python 侧接入成本高；当前复用 D3D11 渲染端的窗口上屏实现，接口保持一致，
等交换链接入时只替换 ``render`` 内部，不影响管线。

``available()`` 会探测 ``d3d12.dll``，用于能力协商阶段的选型。
"""

from __future__ import annotations

from backend.media.video.render.windows.d3d11_renderer import WindowPresenter, runtime_available


def gpu_available() -> bool:
    """探测 D3D12 运行时.

    Returns:
        能加载系统 DLL 时返回真，不代表已接入交换链。

    """
    return runtime_available("d3d12")


class D3D12Renderer(WindowPresenter):
    """使用窗口上屏契约的 D3D12 渲染端."""

    name = "d3d12"

    @staticmethod
    def available() -> bool:
        """检查系统是否具备 D3D12 运行时.

        Returns:
            系统支持加载 D3D12 时返回真。

        """
        return gpu_available()
