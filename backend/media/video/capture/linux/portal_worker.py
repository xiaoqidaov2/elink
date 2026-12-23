# Copyright (c) 2026 Elink contributors
"""System Python helper: keep desktop GI bindings outside the frozen Qt process."""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
from contextlib import ExitStack, suppress
from functools import cache
from importlib import import_module
from typing import TYPE_CHECKING, Literal, cast

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from typing import Protocol, TypedDict, overload

    class _LinuxOS(Protocol):
        def pwrite(self, fd: int, data: memoryview, offset: int, /) -> int: ...

    class _Loop(Protocol):
        def run(self) -> None: ...
        def quit(self) -> None: ...

    class _Cancellable(Protocol):
        def cancel(self) -> None: ...

    class _StreamProperties(TypedDict, total=False):
        size: tuple[int, int]

    class _Streams(Protocol):
        def unpack(self) -> Sequence[tuple[int, _StreamProperties]]: ...

    class _MapInfo(Protocol):
        data: bytes | memoryview

    class _Layout(Protocol):
        stride: Sequence[int]
        offset: Sequence[int]

    class _Buffer(Protocol):
        def map(self, flags: int, /) -> tuple[bool, _MapInfo]: ...
        def unmap(self, mapping: _MapInfo, /) -> None: ...

    class _VideoInfo(_Layout, Protocol):
        width: int
        height: int

    class _Sample(Protocol):
        def get_caps(self) -> object: ...
        def get_buffer(self) -> _Buffer: ...

    class _Source(Protocol):
        def set_property(self, name: str, value: int | str, /) -> None: ...

    class _Sink(Protocol):
        def try_pull_sample(self, timeout: int, /) -> _Sample | None: ...

    class _Bus(Protocol):
        def add_signal_watch(self) -> None: ...
        def remove_signal_watch(self) -> None: ...
        def connect(self, signal: str, callback: Callable[..., None], /) -> int: ...

    class _Pipeline(Protocol):
        @overload
        def get_by_name(self, name: Literal["source"], /) -> _Source: ...
        @overload
        def get_by_name(self, name: Literal["sink"], /) -> _Sink: ...
        def get_bus(self) -> _Bus: ...
        def set_state(self, state: int, /) -> int: ...

    class _Session(Protocol):
        def connect(self, signal: str, callback: Callable[..., None], /) -> int: ...
        def start(
            self,
            parent: None,
            cancel: _Cancellable,
            callback: Callable[[_Session, object], None],
            /,
        ) -> None: ...
        def start_finish(self, result: object, /) -> bool: ...
        def get_streams(self) -> _Streams: ...
        def get_devices(self) -> int: ...
        def open_pipewire_remote(self) -> int: ...
        def pointer_position(self, node: int, x: float, y: float, /) -> None: ...
        def pointer_motion(self, x: float, y: float, /) -> None: ...
        def pointer_button(self, code: int, state: int, /) -> None: ...
        def pointer_axis_discrete(self, axis: int, steps: int, /) -> None: ...
        def keyboard_key(self, keysym: bool, code: int, state: int, /) -> None: ...
        def close(self) -> None: ...

    class _Portal(Protocol):
        def create_remote_desktop_session(
            self,
            devices: int,
            output: int,
            flags: int,
            cursor: int,
            cancel: _Cancellable,
            callback: Callable[[_Portal, object], None],
            /,
        ) -> None: ...
        def create_screencast_session(
            self,
            output: int,
            flags: int,
            cursor: int,
            persist: int,
            token: None,
            cancel: _Cancellable,
            callback: Callable[[_Portal, object], None],
            /,
        ) -> None: ...
        def create_remote_desktop_session_finish(self, result: object, /) -> _Session: ...
        def create_screencast_session_finish(self, result: object, /) -> _Session: ...


logger = logging.getLogger(__name__)
_MIN_EDGE = 2
_AXES = 2
_MAX_EDGE = 16384
_WORKER_ARGC = 4
_MAX_PIXELS = 33554432


class _Bindings:
    """Load distribution-provided introspection modules only in the system helper."""

    def __init__(self) -> None:
        gi = import_module("gi")
        for name in ("Xdp", "Gst", "GstApp", "GstVideo"):
            gi.require_version(name, "1.0")
        self.gio = import_module("gi.repository.Gio")
        self.glib = import_module("gi.repository.GLib")
        self.gst = import_module("gi.repository.Gst")
        # Register the AppSink subclass so try_pull_sample is available on get_by_name.
        import_module("gi.repository.GstApp")
        self.video = import_module("gi.repository.GstVideo")
        self.xdp = import_module("gi.repository.Xdp")
        self.devices: int = self.xdp.DeviceType.KEYBOARD | self.xdp.DeviceType.POINTER


@cache
def _bindings() -> _Bindings:
    return _Bindings()


def capabilities() -> Literal["none", "view", "control"]:
    """Check plugins and portal properties without opening a session.

    Returns:
        The highest supported screen sharing mode.

    """
    api = _bindings()
    if not all(
        api.gst.ElementFactory.find(name) for name in ("pipewiresrc", "videoconvert", "appsink")
    ):
        return "none"
    bus = api.gio.bus_get_sync(api.gio.BusType.SESSION, None)

    def properties(interface: str) -> Mapping[str, int]:
        try:
            reply = bus.call_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.DBus.Properties",
                "GetAll",
                api.glib.Variant("(s)", ("org.freedesktop.portal." + interface,)),
                None,
                api.gio.DBusCallFlags.NONE,
                1200,
                None,
            )
            values: Mapping[str, int] = reply.unpack()[0]
        except api.glib.Error:
            return {}
        return values

    screencast = properties("ScreenCast")
    if not screencast.get("AvailableSourceTypes", 0) & int(api.xdp.OutputType.MONITOR):
        return "none"
    if not screencast.get("AvailableCursorModes", 0) & int(api.xdp.CursorMode.EMBEDDED):
        return "none"
    devices = properties("RemoteDesktop").get("AvailableDeviceTypes", 0)
    return "control" if devices & int(api.devices) == int(api.devices) else "view"


class Worker:
    """Serve frame and input packets for a single portal session."""

    def __init__(self, channel: socket.socket, fd: int, *, control: bool) -> None:
        """Use the channel and frame descriptor inherited from the parent."""
        self.channel, self.fd, self.control = channel, fd, control
        self._api = _bindings()
        self.loop: _Loop = self._api.glib.MainLoop()
        self.cancel: _Cancellable = self._api.gio.Cancellable()
        self.portal: _Portal = self._api.xdp.Portal.new()
        self.session: _Session | None = None
        self._resources = ExitStack()
        self.sink: _Sink | None = None
        self.dimensions: tuple[int, int] | None = None
        self.logical: tuple[int, int] | None = None
        self.node: int
        self.error: Literal["denied", "media"] = "denied"

    def run(self) -> None:
        """Request the selected mode and dispatch GLib callbacks until disconnect."""
        glib = self._api.glib
        with self._resources:
            self._resources.callback(self.cancel.cancel)
            watch: int = glib.io_add_watch(
                self.channel.fileno(),
                glib.PRIORITY_DEFAULT,
                glib.IO_IN | glib.IO_HUP | glib.IO_ERR,
                self.command,
            )
            self._resources.callback(self._remove_source, watch)
            try:
                self._request_session()
                self.loop.run()
            finally:
                if not self.dimensions:
                    with suppress(OSError):
                        self.channel.send(self.error.encode())

    def _request_session(self) -> None:
        xdp = self._api.xdp
        if self.control:
            self.portal.create_remote_desktop_session(
                self._api.devices,
                xdp.OutputType.MONITOR,
                xdp.RemoteDesktopFlags.NONE,
                xdp.CursorMode.EMBEDDED,
                self.cancel,
                self.created,
            )
        else:
            self.portal.create_screencast_session(
                xdp.OutputType.MONITOR,
                xdp.ScreencastFlags.NONE,
                xdp.CursorMode.EMBEDDED,
                xdp.PersistMode.NONE,
                None,
                self.cancel,
                self.created,
            )

    def _remove_source(self, source_id: int) -> None:
        # Returning False from a callback has already removed its source.
        source = self._api.glib.MainContext.default().find_source_by_id(source_id)
        if source is not None:
            source.destroy()

    def _quit(self, *_: object) -> None:
        self.loop.quit()

    def created(self, portal: _Portal, result: object, *_: object) -> None:
        """Start the session returned by the portal's asynchronous create call."""
        try:
            finish = (
                portal.create_remote_desktop_session_finish
                if self.control
                else portal.create_screencast_session_finish
            )
            self.session = finish(result)
            self._resources.callback(self.session.close)
            self.session.connect("closed", self._quit)
            self.session.start(None, self.cancel, self.started)
        except Exception as exc:
            logger.debug("Portal start failed (%s)", type(exc).__name__)
            self.loop.quit()

    def started(self, session: _Session, result: object, *_: object) -> None:
        """Bind the authorized stream and check the actual device grant."""
        try:
            if not session.start_finish(result):
                self.loop.quit()
                return
            self.error = "media"
            self._open_stream(session)
        except Exception as exc:
            logger.debug("Portal open stream failed (%s)", type(exc).__name__)
            self.loop.quit()

    def _open_stream(self, session: _Session) -> None:
        ((self.node, props),) = session.get_streams().unpack()
        self.logical = props.get("size")
        self.control = bool(
            self.control
            and session.get_devices() & self._api.devices == self._api.devices
            and self.logical
            and len(self.logical) == _AXES
            and min(self.logical) > 0,
        )
        remote = session.open_pipewire_remote()
        if remote >= 0:
            self._resources.callback(os.close, remote)
        if remote < 0 or not self.node:
            message = "Missing authorized stream"
            raise RuntimeError(message)
        self._start_pipeline(remote)

    def _start_pipeline(self, remote: int) -> None:
        gst = self._api.gst
        pipeline: _Pipeline = gst.parse_launch(
            "pipewiresrc name=source ! videoconvert ! video/x-raw,format=BGRA ! "
            "appsink name=sink sync=false drop=true max-buffers=1 enable-last-sample=false",
        )
        self._resources.callback(pipeline.set_state, gst.State.NULL)
        source = pipeline.get_by_name("source")
        source.set_property("fd", remote)
        source.set_property("path", str(self.node))
        self.sink = pipeline.get_by_name("sink")
        bus = pipeline.get_bus()
        bus.add_signal_watch()
        self._resources.callback(bus.remove_signal_watch)
        for event in ("error", "eos"):
            bus.connect("message::" + event, self._quit)
        if pipeline.set_state(gst.State.PLAYING) == gst.StateChangeReturn.FAILURE:
            message = "PipeWire failed"
            raise RuntimeError(message)
        timer: int = self._api.glib.timeout_add(15, self.first_frame)
        self._resources.callback(self._remove_source, timer)

    def first_frame(self) -> bool:
        """Publish the grant only after a complete frame is available.

        Returns:
            Whether GLib should keep polling for the first frame.

        """
        try:
            if not self.update_frame() or self.dimensions is None:
                return True
            self.channel.send(json.dumps([*self.dimensions, self.control]).encode())
        except Exception as exc:
            logger.debug("Portal first frame failed (%s)", type(exc).__name__)
            self.loop.quit()
        return False

    def update_frame(self) -> bool:
        """Copy a new frame if present, preserving the previous static frame otherwise.

        Returns:
            Whether the shared buffer has been updated.

        Raises:
            RuntimeError: The sink or mapped pixels are unavailable.
            ValueError: The monitor size changed or the frame layout is invalid.

        """
        if self.sink is None:
            message = "Missing PipeWire sink"
            raise RuntimeError(message)
        sample = self.sink.try_pull_sample(0)
        if sample is None:
            return False  # Static desktops may stop delivering frames.
        video = self._api.video
        info: _VideoInfo = video.VideoInfo.new_from_caps(sample.get_caps())
        size = info.width, info.height
        if (
            min(size) < _MIN_EDGE
            or max(size) > _MAX_EDGE
            or info.width * info.height > _MAX_PIXELS
            or (self.dimensions and self.dimensions != size)
        ):
            message = "Invalid or changed monitor size"
            raise ValueError(message)
        buffer = sample.get_buffer()
        meta: _Layout | None = video.buffer_get_video_meta(buffer)
        layout = meta or info
        ok, mapping = buffer.map(self._api.gst.MapFlags.READ)
        if not ok:
            message = "Unreadable frame"
            raise RuntimeError(message)
        try:
            with memoryview(mapping.data) as data:
                self._write_frame(data, size, layout)
            self.dimensions = size
        finally:
            buffer.unmap(mapping)
        return True

    def _write_frame(self, data: memoryview, size: tuple[int, int], layout: _Layout) -> None:
        width, height = size
        stride, offset = layout.stride[0], layout.offset[0]
        row = width * 4
        if offset < 0 or stride < row or offset + (height - 1) * stride + row > len(data):
            message = "Invalid frame stride"
            raise ValueError(message)
        write = cast("_LinuxOS", os).pwrite
        if stride == row:
            length = row * height
            if write(self.fd, data[offset : offset + length], 0) != length:
                message = "Short frame"
                raise OSError(message)
            return
        for y in range(height):
            start = offset + y * stride
            if write(self.fd, data[start : start + row], y * row) != row:
                message = "Short row"
                raise OSError(message)

    def command(self, _: object, condition: int) -> bool:
        """Dispatch one sequenced packet, stopping the loop on disconnect or error.

        Returns:
            Whether GLib should continue watching the channel.

        """
        glib = self._api.glib
        if condition & (glib.IO_HUP | glib.IO_ERR):
            self.loop.quit()
            return False
        try:
            self._dispatch(self.channel.recv(256))
        except Exception as exc:
            logger.debug("Portal command failed (%s)", type(exc).__name__)
            self.loop.quit()
            return False
        return True

    def _dispatch(self, packet: bytes) -> None:
        if not packet:
            raise EOFError
        if self.dimensions and packet == b"frame":
            self.channel.send(b"ok" if self.update_frame() else b"same")
        elif self.dimensions and self.control:
            kind, a, b = json.loads(packet)
            if type(kind) is not str or type(a) is not int or not isinstance(b, int):
                message = "Invalid input packet"
                raise ValueError(message)
            self.input(kind, a, b)
        else:
            message = "Not authorized"
            raise ValueError(message)

    def input(self, kind: str, a: int, b: int | bool) -> None:
        """Translate an authorized event to the corresponding portal method.

        Raises:
            RuntimeError: The portal session is unavailable.
            ValueError: The event is unknown or lacks a coordinate space.

        """
        session, xdp = self.session, self._api.xdp
        if session is None:
            message = "Missing session"
            raise RuntimeError(message)
        if kind == "position":
            if self.logical is None:
                message = "Missing logical size"
                raise ValueError(message)
            w, h = self.logical
            session.pointer_position(self.node, a * (w - 1) / 65535, b * (h - 1) / 65535)
        elif kind == "motion":
            session.pointer_motion(a, b)
        elif kind == "button":
            session.pointer_button(a, xdp.ButtonState.PRESSED if b else xdp.ButtonState.RELEASED)
        elif kind == "wheel":
            session.pointer_axis_discrete(xdp.DiscreteAxis.VERTICAL_SCROLL, -a)
        elif kind == "key":
            session.keyboard_key(True, a, xdp.KeyState.PRESSED if b else xdp.KeyState.RELEASED)
        else:
            message = "Unknown input"
            raise ValueError(message)


if __name__ == "__main__":
    _bindings().gst.init(None)
    if sys.argv[1:] == ["probe"]:
        sys.stdout.write(f"{capabilities()}\n")
    elif len(sys.argv) == _WORKER_ARGC and sys.argv[1] in {"view", "control"}:
        with socket.socket(fileno=int(sys.argv[2])) as channel:
            fd = int(sys.argv[3])
            try:
                Worker(channel, fd, control=sys.argv[1] == "control").run()
            finally:
                os.close(fd)
