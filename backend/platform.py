# Copyright (c) 2026 Elink contributors
"""平台探测与能力差异封装.

上层不允许直接 `os.name == "nt"` 判断平台，一律走这里：既能集中处理
「Android 也是 Linux」这类边界，也让能力探测（能否采集/注入/硬解）有唯一出口。
"""

from __future__ import annotations

import enum
import functools
import os
import platform as _platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from backend.errors.permission import CapabilityNotSupportedError


class Platform(enum.StrEnum):
    """区分桌面系统、Android 以及未识别的平台."""

    WINDOWS = "windows"
    LINUX = "linux"
    ANDROID = "android"
    MACOS = "macos"
    UNKNOWN = "unknown"


class Capability(enum.StrEnum):
    """平台理论上支持的能力，实际可用性取决于后端是否接入."""

    SCREEN_CAPTURE = "screen_capture"
    WINDOW_CAPTURE = "window_capture"
    AUDIO_CAPTURE = "audio_capture"
    AUDIO_PLAYBACK = "audio_playback"
    INPUT_CAPTURE = "input_capture"
    INPUT_INJECTION = "input_injection"
    GPU_D3D11 = "gpu_d3d11"
    GPU_D3D12 = "gpu_d3d12"
    GPU_OPENGL = "gpu_opengl"
    HW_VIDEO_ENCODE = "hw_video_encode"
    HW_VIDEO_DECODE = "hw_video_decode"


_CAPABILITY_MATRIX: dict[Platform, frozenset[Capability]] = {
    Platform.WINDOWS: frozenset({
        Capability.SCREEN_CAPTURE,
        Capability.WINDOW_CAPTURE,
        Capability.AUDIO_CAPTURE,
        Capability.AUDIO_PLAYBACK,
        Capability.INPUT_CAPTURE,
        Capability.INPUT_INJECTION,
        Capability.GPU_D3D11,
        Capability.GPU_D3D12,
        Capability.GPU_OPENGL,
        Capability.HW_VIDEO_ENCODE,
        Capability.HW_VIDEO_DECODE,
    }),
    Platform.LINUX: frozenset({
        Capability.SCREEN_CAPTURE,
        Capability.WINDOW_CAPTURE,
        Capability.AUDIO_CAPTURE,
        Capability.AUDIO_PLAYBACK,
        Capability.INPUT_CAPTURE,
        Capability.INPUT_INJECTION,
        Capability.GPU_OPENGL,
        Capability.HW_VIDEO_ENCODE,
        Capability.HW_VIDEO_DECODE,
    }),
    Platform.ANDROID: frozenset({
        Capability.SCREEN_CAPTURE,
        Capability.AUDIO_CAPTURE,
        Capability.AUDIO_PLAYBACK,
        Capability.INPUT_CAPTURE,
        Capability.INPUT_INJECTION,
        Capability.GPU_OPENGL,
        Capability.HW_VIDEO_ENCODE,
        Capability.HW_VIDEO_DECODE,
    }),
    Platform.MACOS: frozenset({
        Capability.SCREEN_CAPTURE,
        Capability.WINDOW_CAPTURE,
        Capability.AUDIO_CAPTURE,
        Capability.AUDIO_PLAYBACK,
        Capability.INPUT_CAPTURE,
        Capability.INPUT_INJECTION,
        Capability.GPU_OPENGL,
    }),
    Platform.UNKNOWN: frozenset(),
}


def _is_android() -> bool:
    if "ANDROID_ARGUMENT" in os.environ or "ANDROID_ROOT" in os.environ:
        return True
    return "android" in _platform.platform().lower()


def native_x11() -> bool:
    """识别本机原生 X11 会话，排除 XWayland 和离屏测试.

    Returns:
        当前显示地址是否指向本机的 X11 桌面。

    """
    display = os.environ.get("DISPLAY")
    if (
        not display
        or os.environ.get("WAYLAND_DISPLAY")
        or os.environ.get("XDG_SESSION_TYPE", "").lower() != "x11"
        or os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}
        or os.environ.get("ELINK_SELF_TEST") == "1"
    ):
        return False
    return display.startswith(":") and all(part.isdigit() for part in display[1:].split(".", 1))


@functools.lru_cache(maxsize=1)
def _linux_x11_host_session() -> bool:
    # Probe capabilities without capturing pixels or sending events.
    from backend.input_injection.linux.xtest_inject import InjectionError, XTestInjector
    from backend.media.video.codec.probe import resolve_ffmpeg_path

    ffmpeg = shutil.which(resolve_ffmpeg_path())
    if not ffmpeg:
        return False
    try:
        with XTestInjector():
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-devices"],
                capture_output=True,
                check=False,
                timeout=3,
            )
            return result.returncode == 0 and b"x11grab" in result.stdout
    except (OSError, AttributeError, InjectionError, subprocess.SubprocessError):
        return False


def detect_platform() -> Platform:
    """在判断 Linux 前识别同样使用 Linux 内核的 Android.

    Returns:
        当前运行平台，无法识别时为 Platform.UNKNOWN。

    """
    if sys.platform.startswith("win"):
        return Platform.WINDOWS
    if sys.platform.startswith("darwin"):
        return Platform.MACOS
    if _is_android():
        return Platform.ANDROID
    if sys.platform.startswith("linux"):
        return Platform.LINUX
    return Platform.UNKNOWN


def detect_arch() -> str:
    """统一常见 CPU 架构的别名.

    Returns:
        规范化的架构名，未识别时保留小写机器标识或返回 unknown。

    """
    machine = _platform.machine().lower()
    if machine in {"amd64", "x86_64"}:
        return "x86_64"
    if machine in {"arm64", "aarch64"}:
        return "arm64"
    if machine in {"i386", "i686", "x86"}:
        return "x86"
    return machine or "unknown"


@dataclass(frozen=True)
class PlatformInfo:
    """进程内缓存的平台探测结果."""

    platform: Platform
    arch: str
    release: str = ""
    interactive: bool = True
    capabilities: frozenset[Capability] = frozenset[Capability]()

    def supports(self, capability: Capability) -> bool:
        """查询快照中的平台能力.

        Returns:
            该平台的能力集合是否包含指定能力。

        """
        return capability in self.capabilities

    @property
    def is_windows(self) -> bool:
        """当前平台是否为 Windows."""
        return self.platform is Platform.WINDOWS

    @property
    def portal_mode(self) -> str:
        """当前 Wayland 会话支持的共享模式：none、view 或 control."""
        if (
            self.platform is not Platform.LINUX
            or native_x11()
            or os.environ.get("XDG_SESSION_TYPE", "").lower() != "wayland"
            or os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}
            or os.environ.get("ELINK_SELF_TEST") == "1"
        ):
            return "none"

        display = os.environ.get("WAYLAND_DISPLAY")
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not display or not runtime or not (Path(runtime) / display).is_socket():
            return "none"
        from backend.media.video.capture.linux.portal import probe

        return probe()

    @property
    def desktop_roles(self) -> tuple[str, ...]:
        """Only advertise roles wired into the desktop session, not theoretical OS support."""
        if self.is_windows:
            return ("host", "viewer", "controller")
        if self.platform is Platform.LINUX:
            if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
                return ()
            roles = ["viewer", "controller"]
            if (native_x11() and _linux_x11_host_session()) or self.portal_mode != "none":
                roles.insert(0, "host")
            return tuple(roles)
        return ()

    @property
    def is_android(self) -> bool:
        """当前平台是否为 Android."""
        return self.platform is Platform.ANDROID

    def describe(self) -> str:
        """生成诊断信息.

        Returns:
            包含平台、架构、系统版本和交互状态的单行摘要。

        """
        return (
            f"{self.platform.value}/{self.arch} release={self.release or '?'} "
            f"interactive={self.interactive}"
        )


@functools.lru_cache(maxsize=1)
def detect() -> PlatformInfo:
    """探测平台并缓存结果.

    Returns:
        当前进程的平台、架构、交互状态和平台能力快照。

    """
    target = detect_platform()
    interactive = True
    if target is Platform.WINDOWS:
        # 会话 0 隔离：服务里拿不到桌面，采集/注入都会失败
        interactive = bool(os.environ.get("SESSIONNAME")) or bool(os.environ.get("USERNAME"))
    return PlatformInfo(
        platform=target,
        arch=detect_arch(),
        release=_platform.release(),
        interactive=interactive,
        capabilities=_CAPABILITY_MATRIX[target],
    )


def supports(capability: Capability) -> bool:
    """查询本机的理论能力，不申请系统权限.

    Returns:
        当前平台是否支持指定能力。

    """
    return detect().supports(capability)


def require(capability: Capability) -> None:
    """要求本机具备指定平台能力.

    Raises:
        CapabilityNotSupportedError: 当前平台不支持该能力。

    """
    info = detect()
    if not info.supports(capability):
        message = f"当前平台不支持 {capability.value}"
        raise CapabilityNotSupportedError(message, detail=info.describe())
