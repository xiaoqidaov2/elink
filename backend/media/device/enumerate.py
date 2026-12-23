# Copyright (c) 2026 Elink contributors
"""设备枚举（显示器 / 摄像头 / 麦克风 / 扬声器）.

统一成一个 ``DeviceInfo`` 列表，让上层（会话协商、前端设备下拉框）不需要
关心各平台怎么查设备：

- 显示器：走 ``device/display.py``；
- 摄像头/麦克风：Windows 上用 ``ffmpeg -list_devices``（dshow），
  Linux 上扫 ``/dev/video*`` 并用 ``arecord -l`` 兜底。
"""

from __future__ import annotations

import enum
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from backend.media.device.display import DisplayInfo, list_displays
from backend.media.pipes import query_device


class DeviceKind(enum.StrEnum):
    """可供查询的设备类别."""

    __str__ = enum.Enum.__str__

    DISPLAY = "display"
    CAMERA = "camera"
    MICROPHONE = "microphone"
    SPEAKER = "speaker"


@dataclass(frozen=True)
class DeviceInfo:
    """一个设备的标识、描述与可选平台信息."""

    kind: DeviceKind
    identifier: str
    name: str
    is_default: bool = False
    detail: dict[str, object] | None = None


def _list_dshow_devices() -> dict[str, list[str]]:
    """解析 ffmpeg 在 stderr 中列出的 DirectShow 设备.

    Returns:
        按音频和视频分组的设备名称；无法执行探测时返回空字典。

    """
    output = query_device(
        "ffmpeg",
        "-hide_banner",
        "-list_devices",
        "true",
        "-f",
        "dshow",
        "-i",
        "dummy",
        timeout=15,
        stderr=True,
    )

    if not output:
        return {}
    devices: dict[str, list[str]] = {"video": [], "audio": []}
    # Each primary entry is followed by a quoted alternative device path.
    for match in re.finditer(r'"([^"\r\n]+)"\s+\((video|audio)\)', output):
        name, kind = match.groups()
        if name not in devices[kind]:
            devices[kind].append(name)
    return devices


def _list_v4l2_devices() -> list[str]:
    return sorted(str(path) for path in Path("/dev").glob("video*"))


def _list_alsa_devices() -> list[str]:
    output = query_device("arecord", "-l", timeout=10)
    return [
        line.strip()
        for line in output.splitlines()
        if line.startswith("card ") and "device" in line
    ]


def _display_device(display: DisplayInfo) -> DeviceInfo:
    return DeviceInfo(
        kind=DeviceKind.DISPLAY,
        identifier=display.name,
        name=display.describe(),
        is_default=display.primary,
        detail={
            "x": display.x,
            "y": display.y,
            "width": display.width,
            "height": display.height,
        },
    )


def _capture_device_names(kind: DeviceKind | None) -> tuple[tuple[DeviceKind, list[str]], ...]:
    if sys.platform.startswith("win"):
        dshow = _list_dshow_devices()
        cameras = dshow.get("video", [])
        microphones = dshow.get("audio", [])
    elif sys.platform.startswith("linux"):
        cameras = _list_v4l2_devices() if kind in {None, DeviceKind.CAMERA} else []
        microphones = _list_alsa_devices() if kind in {None, DeviceKind.MICROPHONE} else []
    else:
        return ()
    return (DeviceKind.CAMERA, cameras), (DeviceKind.MICROPHONE, microphones)


def enumerate_devices(kind: DeviceKind | None = None) -> list[DeviceInfo]:
    """按类别枚举设备.

    Returns:
        指定类别的设备；未指定时返回全部可枚举设备。

    """
    devices: list[DeviceInfo] = []
    if kind in {None, DeviceKind.DISPLAY}:
        devices.extend(_display_device(display) for display in list_displays())
    if kind in {DeviceKind.DISPLAY, DeviceKind.SPEAKER}:
        return devices

    for category, names in _capture_device_names(kind):
        if kind is None or kind == category:
            devices.extend(
                DeviceInfo(category, name, name, index == 0) for index, name in enumerate(names)
            )
    return devices


def find_device(kind: DeviceKind, identifier: str) -> DeviceInfo | None:
    """在指定类别中按标识查找.

    Returns:
        匹配的设备，未找到时返回 None。

    """
    return next((item for item in enumerate_devices(kind) if item.identifier == identifier), None)


def default_device(kind: DeviceKind) -> DeviceInfo | None:
    """从同一次枚举中选择默认设备.

    Returns:
        标记为默认的设备、首台设备或 None。

    """
    devices = enumerate_devices(kind)
    return next((item for item in devices if item.is_default), devices[0] if devices else None)


__all__ = [
    "DeviceInfo",
    "DeviceKind",
    "DisplayInfo",
    "default_device",
    "enumerate_devices",
    "find_device",
]
