# Copyright (c) 2026 Elink contributors
"""程序入口.

两套前端共用这一个入口：

    main.py                      命令行（采集/编码/解码的验证链路）
    main.py --ui                 桌面端图形界面（PySide6）
    main.py --self-test <json>   打包自检（界面 + 媒体链路）
    main.py --version            版本号

打包后的 ``Elink.exe`` 双击（无参数）默认打开图形界面；源码运行时无参数仍是
命令行链路。图形界面相关依赖（PySide6）只在 ``--ui`` / ``--self-test`` /
冻结包无参数时导入，所以没装 Qt 的机器依然可以用命令行跑通整条链路。
"""

from __future__ import annotations

import sys

from frontend.desktop import __version__


def main() -> int:
    """按启动参数选择命令行、桌面或本地自检入口.

    Returns:
        当前入口的进程退出码。

    """
    argv = sys.argv[1:]
    if argv and argv[0] in {"--version", "-V"}:
        sys.stdout.write(__version__ + "\n")
        return 0

    launch_ui = not argv and getattr(sys, "frozen", False)
    if launch_ui or (argv and argv[0] in {"--ui", "--gui", "--self-test"}):
        from frontend.desktop.app import main as ui_main

        if launch_ui:
            return ui_main([sys.argv[0], "--ui"])
        if argv[0] == "--self-test":
            return ui_main(sys.argv)
        return ui_main([sys.argv[0], *argv[1:]])

    from backend.app import run

    return run()


if __name__ == "__main__":
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        # PyInstaller 的 spawn 子进程必须在加载 Qt 和创建 DXGI 设备前分流。
        from multiprocessing import freeze_support

        freeze_support()
    sys.exit(main())
