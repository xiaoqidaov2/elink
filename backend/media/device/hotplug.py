# Copyright (c) 2026 Elink contributors
"""设备热插拔监听.

轮询而不是订阅：Windows 有 ``WM_DEVICECHANGE``、Linux 有 udev，但两者都要求
消息循环/事件源线程，而本项目的设备枚举本身就足够便宜（毫秒级），轮询周期
放在 2 秒对「插上摄像头」这类场景完全够用，且不需要任何平台特权。

变更以事件形式投递到 ``event/bus.py``，消费方在自己的线程里重建采集管线。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from backend.event.events import Event
from backend.logging.logger import get_logger
from backend.media.device.enumerate import DeviceInfo, DeviceKind, enumerate_devices

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from backend.event.bus import EventBus

logger = get_logger(__name__)
_DEFAULT_KINDS = [DeviceKind.DISPLAY, DeviceKind.CAMERA, DeviceKind.MICROPHONE]


@dataclass(frozen=True)
class DeviceAdded(Event):
    """携带新设备的标识和类别."""

    device: str = ""
    kind: str = ""


@dataclass(frozen=True)
class DeviceRemoved(Event):
    """携带已移除设备的标识和类别."""

    device: str = ""
    kind: str = ""


def _snapshot(kinds: list[DeviceKind]) -> dict[str, DeviceInfo]:
    queries: Sequence[DeviceKind | None] = (None,) if kinds == _DEFAULT_KINDS else kinds
    return {
        f"{device.kind.value}:{device.identifier}": device
        for kind in queries
        for device in enumerate_devices(kind)
    }


class DeviceWatcher:
    """周期性比对设备列表并投递事件."""

    def __init__(
        self,
        kinds: list[DeviceKind] | None = None,
        interval_s: float = 2.0,
        bus: EventBus | None = None,
        on_changed: Callable[[list[DeviceInfo], list[DeviceInfo]], None] | None = None,
    ) -> None:
        """以当前设备列表为基准，仅报告后续变化."""
        self.kinds = kinds or _DEFAULT_KINDS.copy()
        self.interval_s = interval_s
        self.bus = bus
        self.on_changed = on_changed
        self._stop = threading.Event()
        self._lifecycle = threading.Lock()
        self._thread: threading.Thread | None = None
        self._known = _snapshot(self.kinds)

    def start(self) -> None:
        """启动监听，已运行的监听线程不会重复启动."""
        with self._lifecycle:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            worker = threading.Thread(target=self._loop, name="device-hotplug", daemon=True)
            worker.start()
            self._thread = worker
        logger.info("设备热插拔监听已启动（间隔 %.1fs）", self.interval_s)

    def stop(self) -> None:
        """请求退出，允许订阅者在监听线程中停止监听."""
        with self._lifecycle:
            self._stop.set()
            worker = self._thread
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=self.interval_s + 1)

    def poll_once(self) -> tuple[list[DeviceInfo], list[DeviceInfo]]:
        """比较本次枚举与上次快照.

        Returns:
            新增和移除的设备列表。

        """
        current = _snapshot(self.kinds)
        added = [device for key, device in current.items() if key not in self._known]
        removed = [device for key, device in self._known.items() if key not in current]
        self._known = current
        return added, removed

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            try:
                added, removed = self.poll_once()
            except Exception:
                logger.exception("设备轮询失败")
                continue
            if self._stop.is_set():
                return
            self._notify(added, removed)

    def _notify(self, added: list[DeviceInfo], removed: list[DeviceInfo]) -> None:
        for changes, event in ((added, DeviceAdded), (removed, DeviceRemoved)):
            for device in changes:
                if self._stop.is_set():
                    return
                if self.bus is not None:
                    self.bus.publish(event(device=device.identifier, kind=device.kind.value))
        if (added or removed) and self.on_changed is not None and not self._stop.is_set():
            self.on_changed(added, removed)
