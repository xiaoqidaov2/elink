"""One desktop permission grant per connection, independent of media restarts."""

import functools
import json
import os
import select
import socket
import subprocess
import threading
from dataclasses import replace
from pathlib import Path

from backend.media.frame import Frame

from .pipewire import CaptureError

WORKER = ["/usr/bin/python3", "-I", str(Path(__file__).with_name("portal_worker.py"))]


def _system_env():
    env = os.environ.copy()
    for name in (
        "LD_LIBRARY_PATH",
        "PYTHONHOME",
        "PYTHONPATH",
        "GI_TYPELIB_PATH",
        "GST_PLUGIN_PATH",
        "GST_PLUGIN_SYSTEM_PATH",
    ):
        env.pop(name, None)
    if env.get("LD_LIBRARY_PATH_ORIG"):
        env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
    return env


@functools.lru_cache(maxsize=1)
def probe():
    if not hasattr(os, "memfd_create") or not hasattr(socket, "SOCK_SEQPACKET"):
        return "none"
    try:
        result = subprocess.run(
            [*WORKER, "probe"], capture_output=True, timeout=4, env=_system_env()
        )
        if not result.returncode and result.stdout.strip() in (b"control", b"view"):
            return result.stdout.strip().decode("ascii")
    except (OSError, subprocess.SubprocessError):
        pass
    return "none"


class PortalSession:
    def __init__(self, control):
        self.requested = control
        self.control = False
        self.size = self._pixels = None
        self._lock = threading.Lock()
        self._fd = None
        self._proc = None
        self._channel, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            with child:
                self._channel.settimeout(1)
                self._fd = os.memfd_create("elink-screen")
                self._proc = subprocess.Popen(
                    [*WORKER, "control" if control else "view", str(child.fileno()), str(self._fd)],
                    pass_fds=(child.fileno(), self._fd),
                    env=_system_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
        except Exception:
            self.close()
            raise

    def poll(self):
        if not self._proc:
            raise CaptureError("系统共享已关闭")
        if self.size:
            if self._proc.poll() is not None:
                raise CaptureError("系统已撤销共享或 PipeWire 流已结束")
            return True
        if not select.select([self._channel], [], [], 0)[0]:
            return False
        packet = self._channel.recv(256)
        if packet == b"media":
            raise CaptureError("系统已授权，但 PipeWire 未能取得画面")
        if packet == b"denied":
            raise CaptureError("系统未授予桌面共享权限")
        if not packet:
            raise CaptureError("系统共享已取消")
        width, height, control = json.loads(packet)
        if (
            type(width) is not int
            or type(height) is not int
            or type(control) is not bool
            or min(width, height) < 2
            or max(width, height) > 16384
            or width * height > 33554432
            or os.fstat(self._fd).st_size != width * height * 4
            or control
            and not self.requested
        ):
            raise CaptureError("系统共享返回的画面或权限无效")
        self.size, self.control = (width, height), control
        return True

    def send_input(self, kind, a, b):
        if not self.control:
            raise CaptureError("未获系统控制权限")
        # A sequenced packet cannot interleave with a frame request.
        self._channel.send(json.dumps([kind, a, b]).encode(), socket.MSG_DONTWAIT)

    def frame(self):
        with self._lock:
            if self._fd is None or not self.size:
                raise CaptureError("未获系统共享权限")
            try:
                self._channel.send(b"frame")
                reply = self._channel.recv(16)
                if reply not in (b"ok", b"same"):
                    raise CaptureError("系统共享已结束")
                if reply == b"ok" or self._pixels is None:
                    length = self.size[0] * self.size[1] * 4
                    self._pixels = os.pread(self._fd, length, 0)
                    if len(self._pixels) != length:
                        raise CaptureError("PipeWire 画面不完整")
                return self._pixels
            except OSError as exc:
                raise CaptureError("PipeWire 画面传输中断") from exc

    def close(self):
        self.control = False
        if self._channel.fileno() >= 0:
            try:
                self._channel.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            self._channel.close()
        with self._lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = self.size = self._pixels = None
        proc, self._proc = self._proc, None
        if proc is not None:
            threading.Thread(target=self._reap, args=(proc,), daemon=True).start()

    @staticmethod
    def _reap(proc):
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


class PortalCapture:
    backend = "pipewire"
    cursor_mode = cursor_applied_mode = "smart"
    cursor_visible = True  # The compositor embeds the cursor in the authorized stream.

    def __init__(self, session, config):
        self.session = session
        self.config = replace(config, backend=self.backend)
        self._open = False

    def open(self):
        if not self.session.size or not self.session.poll():
            raise CaptureError("等待系统共享授权")
        self._open = True

    def read(self):
        if not self._open or not self.session.size:
            raise CaptureError("系统共享未开启")
        width, height = self.session.size
        frame = Frame(self.session.frame(), width=width, height=height)
        target = self.config.width or width, self.config.height or height
        if target != (width, height):
            return Frame.from_av(frame.to_av().reformat(*target), native=True)
        return frame

    def reconfigure(self, width, height, fps, **options):
        if (
            options.get("backend", "auto") not in ("auto", self.backend)
            or not self.session.size
            or not 0 < width <= self.session.size[0]
            or not 0 < height <= self.session.size[1]
            or fps <= 0
        ):
            raise CaptureError("画面设置超出共享范围")
        previous = self.config
        self.config = replace(previous, width=width, height=height, fps=fps)
        try:
            return self.read()
        except Exception:
            self.config = previous
            raise

    def close(self):
        self._open = False  # The signaling connection owns the grant.
