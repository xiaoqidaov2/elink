"""System Python helper: keep desktop GI bindings outside the frozen Qt process."""

import json
import os
import socket
import sys

import gi

gi.require_version("Xdp", "1.0")
gi.require_version("Gst", "1.0")
gi.require_version("GstApp", "1.0")
gi.require_version("GstVideo", "1.0")
# GI must select the typelib versions before importing the repository.
from gi.repository import Gio, GLib, Gst, GstApp, GstVideo, Xdp  # noqa: E402

DEVICES = Xdp.DeviceType.KEYBOARD | Xdp.DeviceType.POINTER


def capabilities():
    if not all(
        Gst.ElementFactory.find(name) for name in ("pipewiresrc", "videoconvert", "appsink")
    ):
        return "none"
    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)

    def properties(interface):
        try:
            reply = bus.call_sync(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
                "org.freedesktop.DBus.Properties",
                "GetAll",
                GLib.Variant("(s)", ("org.freedesktop.portal." + interface,)),
                None,
                Gio.DBusCallFlags.NONE,
                1200,
                None,
            )
            return reply.unpack()[0]
        except GLib.Error:
            return {}

    cast = properties("ScreenCast")
    if not cast.get("AvailableSourceTypes", 0) & int(Xdp.OutputType.MONITOR) or not cast.get(
        "AvailableCursorModes", 0
    ) & int(Xdp.CursorMode.EMBEDDED):
        return "none"
    devices = properties("RemoteDesktop").get("AvailableDeviceTypes", 0)
    return "control" if devices & int(DEVICES) == int(DEVICES) else "view"


class Worker:
    def __init__(self, channel, fd, control):
        self.channel, self.fd, self.control = channel, fd, control
        self.loop = GLib.MainLoop()
        self.cancel = Gio.Cancellable()
        self.portal = Xdp.Portal.new()
        self.session = self.pipeline = self.dimensions = None
        self.logical = None
        self.remote = -1
        self.error = "denied"

    def run(self):
        GLib.io_add_watch(
            self.channel.fileno(),
            GLib.PRIORITY_DEFAULT,
            GLib.IO_IN | GLib.IO_HUP | GLib.IO_ERR,
            self.command,
        )
        try:
            if self.control:
                self.portal.create_remote_desktop_session(
                    DEVICES,
                    Xdp.OutputType.MONITOR,
                    Xdp.RemoteDesktopFlags.NONE,
                    Xdp.CursorMode.EMBEDDED,
                    self.cancel,
                    self.created,
                )
            else:
                self.portal.create_screencast_session(
                    Xdp.OutputType.MONITOR,
                    Xdp.ScreencastFlags.NONE,
                    Xdp.CursorMode.EMBEDDED,
                    Xdp.PersistMode.NONE,
                    None,
                    self.cancel,
                    self.created,
                )
            self.loop.run()
        finally:
            if not self.dimensions:
                try:
                    self.channel.send(self.error.encode())
                except OSError:
                    pass
            self.cancel.cancel()
            if self.session:
                self.session.close()
            if self.pipeline:
                self.pipeline.set_state(Gst.State.NULL)
            if self.remote >= 0:
                os.close(self.remote)

    def created(self, portal, result, *_):
        try:
            finish = (
                portal.create_remote_desktop_session_finish
                if self.control
                else portal.create_screencast_session_finish
            )
            self.session = finish(result)
            self.session.connect("closed", lambda *_: self.loop.quit())
            self.session.start(None, self.cancel, self.started)
        except Exception:
            self.loop.quit()

    def started(self, session, result, *_):
        try:
            if not session.start_finish(result):
                raise RuntimeError("Portal declined")
            self.error = "media"
            ((self.node, props),) = session.get_streams().unpack()
            self.logical = props.get("size")
            self.control = bool(
                self.control
                and session.get_devices() & DEVICES == DEVICES
                and self.logical
                and len(self.logical) == 2
                and min(self.logical) > 0
            )
            self.remote = session.open_pipewire_remote()
            if self.remote < 0 or not self.node:
                raise RuntimeError("Missing authorized stream")
            self.pipeline = Gst.parse_launch(
                "pipewiresrc name=source ! videoconvert ! video/x-raw,format=BGRA ! "
                "appsink name=sink sync=false drop=true max-buffers=1 enable-last-sample=false"
            )
            source = self.pipeline.get_by_name("source")
            source.set_property("fd", self.remote)
            source.set_property("path", str(self.node))
            self.sink: GstApp.AppSink = self.pipeline.get_by_name("sink")
            bus = self.pipeline.get_bus()
            bus.add_signal_watch()
            for event in ("error", "eos"):
                bus.connect("message::" + event, lambda *_: self.loop.quit())
            if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("PipeWire failed")
            GLib.timeout_add(15, self.first_frame)
        except Exception:
            self.loop.quit()

    def first_frame(self):
        try:
            if not self.update_frame():
                return True
            self.channel.send(json.dumps([*self.dimensions, self.control]).encode())
        except Exception:
            self.loop.quit()
        return False

    def update_frame(self):
        sample = self.sink.try_pull_sample(0)
        if sample is None:
            return False  # Static desktops may stop delivering frames.
        info = GstVideo.VideoInfo.new_from_caps(sample.get_caps())
        size = info.width, info.height
        if (
            min(size) < 2
            or max(size) > 16384
            or info.width * info.height > 33554432
            or self.dimensions
            and self.dimensions != size
        ):
            raise ValueError("Invalid or changed monitor size")
        buffer = sample.get_buffer()
        meta = GstVideo.buffer_get_video_meta(buffer)
        layout = meta or info
        stride, offset = layout.stride[0], layout.offset[0]
        row = info.width * 4
        ok, mapping = buffer.map(Gst.MapFlags.READ)
        if not ok:
            raise RuntimeError("Unreadable frame")
        try:
            data = memoryview(mapping.data)
            if stride < row or offset + (info.height - 1) * stride + row > len(data):
                raise ValueError("Invalid frame stride")
            if stride == row:
                if (
                    os.pwrite(self.fd, data[offset : offset + row * info.height], 0)
                    != row * info.height
                ):
                    raise OSError("Short frame")
            else:
                for y in range(info.height):
                    start = offset + y * stride
                    if os.pwrite(self.fd, data[start : start + row], y * row) != row:
                        raise OSError("Short row")
            self.dimensions = size
        finally:
            buffer.unmap(mapping)
        return True

    def command(self, _, condition):
        try:
            if condition & (GLib.IO_HUP | GLib.IO_ERR):
                raise EOFError
            packet = self.channel.recv(256)
            if not packet:
                raise EOFError
            if self.dimensions and packet == b"frame":
                self.channel.send(b"ok" if self.update_frame() else b"same")
            elif self.dimensions and self.control:
                self.input(*json.loads(packet))
            else:
                raise ValueError("Not authorized")
            return True
        except Exception:
            self.loop.quit()
            return False

    def input(self, kind, a, b):
        if kind == "position":
            w, h = self.logical
            self.session.pointer_position(self.node, a * (w - 1) / 65535, b * (h - 1) / 65535)
        elif kind == "motion":
            self.session.pointer_motion(a, b)
        elif kind == "button":
            self.session.pointer_button(
                a, Xdp.ButtonState.PRESSED if b else Xdp.ButtonState.RELEASED
            )
        elif kind == "wheel":
            self.session.pointer_axis_discrete(Xdp.DiscreteAxis.VERTICAL_SCROLL, -a)
        elif kind == "key":
            self.session.keyboard_key(True, a, Xdp.KeyState.PRESSED if b else Xdp.KeyState.RELEASED)
        else:
            raise ValueError("Unknown input")


if __name__ == "__main__":
    Gst.init(None)
    if sys.argv[1:] == ["probe"]:
        print(capabilities())
    elif len(sys.argv) == 4 and sys.argv[1] in ("view", "control"):
        with socket.socket(fileno=int(sys.argv[2])) as channel:
            Worker(channel, int(sys.argv[3]), sys.argv[1] == "control").run()
