"""Free-threaded Windows Graphics Capture, independent of DuplicateOutput."""

import ctypes as ct
import threading
import time
import weakref
from ctypes import wintypes as wt

from backend.media.frame import Frame, FrameDomain

from .dxgi_capture import (
    _HR,
    _OUT,
    _PTR,
    TextureReadback,
    _AdapterDesc,
    _call,
    _check,
    _guid,
    _query,
    _release,
    _TextureDesc,
    _with_output,
)
from .dxgi_desktop_duplication import CaptureError
from .gdi_capture import _Monitor, user32


class CaptureDenied(CaptureError):
    """A closed or inaccessible desktop must never trigger another capture API."""


def _ok(hr, name):
    if hr & 0xFFFFFFFF == 0x80070005:
        raise CaptureDenied(f"{name}: E_ACCESSDENIED")
    _check(hr, name)


def _factory(name, iid):
    runtime = ct.WinDLL("combase")
    text = "Windows.Graphics.Capture." + name
    string, result = _PTR(), _PTR()
    _ok(runtime.WindowsCreateString(ct.c_wchar_p(text), len(text), ct.byref(string)), name)
    try:
        _ok(runtime.RoGetActivationFactory(string, ct.byref(_guid(iid)), ct.byref(result)), name)
        return result
    finally:
        runtime.WindowsDeleteString(string)


def _dispose(ptr):
    if ptr:
        try:
            closable = _query(ptr, "30d5a829-7fa4-4026-83bb-d75bae4ea99e")
            _call(closable, 6, _HR)
            _release(closable)
        finally:
            _release(ptr)
            ptr.value = None


# WinRT owns a reference until the last callback returns. Keep the four-slot
# IUnknown delegate alive independently of the Python capture object's lifetime.
_handlers = {}


@ct.WINFUNCTYPE(wt.ULONG, _PTR)
def _add_ref(this):
    handler = _handlers[this]
    handler.refs += 1
    return handler.refs


@ct.WINFUNCTYPE(wt.ULONG, _PTR)
def _drop_ref(this):
    handler = _handlers[this]
    handler.refs -= 1
    if not handler.refs:
        del _handlers[this]
    return handler.refs


@ct.WINFUNCTYPE(_HR, _PTR, _PTR, _OUT)
def _interface(this, iid, out):
    if ct.string_at(iid, 16) not in (
        bytes(_guid("00000000-0000-0000-c000-000000000046")),
        bytes(_guid("94ea2b94-e9cc-49e0-c0ff-ee64ca8f5b90")),
    ):
        out[0] = None
        return -2147467262
    out[0] = this
    _add_ref(this)
    return 0


@ct.WINFUNCTYPE(_HR, _PTR, _PTR, _PTR)
def _notify(this, sender, args):
    _handlers[this].event.set()
    return 0


class _Handler:
    table = (_PTR * 4)(*(ct.cast(fn, _PTR) for fn in (_interface, _add_ref, _drop_ref, _notify)))

    def __init__(self, source, slot, event):
        self.source, self.slot, self.event = source, slot, event
        self.refs, self.token = 1, ct.c_int64()
        self.table_ptr = ct.cast(self.table, _PTR)
        self.address = ct.addressof(self.table_ptr)
        _handlers[self.address] = self
        try:
            _ok(
                _call(
                    source,
                    slot,
                    _HR,
                    (_PTR, ct.POINTER(ct.c_int64)),
                    self.address,
                    ct.byref(self.token),
                ),
                "WGC event subscription",
            )
        except Exception:
            _drop_ref(self.address)
            raise

    def close(self):
        _call(self.source, self.slot + 1, _HR, (ct.c_int64,), self.token)
        _drop_ref(self.address)


class TextureLease:
    def __init__(self, source, texture):
        self.texture = texture
        self.adapter_luid, self.failed = source.adapter_luid, source.failed
        self.lock = source.lock
        self.retired = False


class WgcCapture(TextureReadback):
    def __init__(self, region, target, cursor, gpu=False):
        self.target, self.output_name = target, target.name
        x, y, self.width, self.height = region or target.region
        self.offset, self._rotation = (x - target.x, y - target.y), 0
        self.cursor = cursor
        self.full_screen = (region or target.region) == target.region
        self.gpu = gpu and self.full_screen
        self.failed = threading.Event()
        self.lock = threading.Lock()
        self._leases = []
        self.arrived, self.closed = threading.Event(), threading.Event()
        self._handlers = []
        self._initialized = self._first = False
        self._last = None
        self._device, self._context, self._staging, self._winrt = (_PTR() for _ in range(4))
        self._item, self._pool, self._session = (_PTR() for _ in range(3))
        self.reused = False
        self.timings = {}

    def _validate(self):
        info = _Monitor(size=ct.sizeof(_Monitor))
        if self.closed.is_set() or not user32.GetMonitorInfoW(self.monitor, ct.byref(info)):
            raise CaptureDenied("WGC 目标已关闭")
        r = info.bounds
        if (
            info.name != self.output_name
            or (r.left, r.top, r.right - r.left, r.bottom - r.top) != self.target.region
        ):
            raise CaptureDenied("WGC 目标显示器已改变")
        desktop = user32.OpenInputDesktop(0, False, 1)
        if not desktop:
            raise CaptureDenied("WGC 交互桌面不可访问")
        user32.CloseDesktop(desktop)

    def _create_device(self, adapter, output, desc, *_):
        if desc.monitor != self.monitor:
            return False
        details = _AdapterDesc()
        _check(_call(adapter, 10, _HR, (ct.POINTER(_AdapterDesc),), ct.byref(details)), "GetDesc1")
        self.adapter_name = details.name
        self.adapter_luid = (details.luid_high, details.luid_low)
        self.can_encode = self.full_screen and details.vendor == 0x10DE
        self.gpu = self.gpu and self.can_encode
        lib = ct.WinDLL("d3d11")
        create = lib.D3D11CreateDevice
        create.argtypes = (_PTR, wt.UINT, _PTR, wt.UINT, _PTR, wt.UINT, wt.UINT, _OUT, _PTR, _OUT)
        _ok(
            create(
                adapter,
                0,
                None,
                0x20,
                None,
                0,
                7,
                ct.byref(self._device),
                None,
                ct.byref(self._context),
            ),
            "D3D11CreateDevice",
        )
        dxgi = _query(self._device, "54ec77fa-1377-44e6-8c32-88fd5f44c84c")
        try:
            _ok(
                lib.CreateDirect3D11DeviceFromDXGIDevice(dxgi, ct.byref(self._winrt)), "WinRT D3D11"
            )
        finally:
            _release(dxgi)
        return True

    def open(self, timeout=1.0):
        self.monitor = user32.MonitorFromPoint(wt.POINT(self.target.x, self.target.y), 0)
        self._validate()
        hr = ct.WinDLL("combase").RoInitialize(1)
        if hr != -2147417850:  # Already in an STA on a UI thread.
            _ok(hr, "RoInitialize")
            self._initialized = True
        try:
            self._start()
            begin = time.perf_counter()
            if not self.arrived.wait(timeout):
                raise CaptureError("WGC 首帧超时")
            self._last = self.read()
            self._first = True
            self.timings["wgc_first_ms"] = (time.perf_counter() - begin) * 1000
            return self._last
        except Exception:
            self.close()
            raise

    def _start(self):
        factory = _factory("GraphicsCaptureSession", "2224a540-5974-49aa-b232-0882536f4cb5")
        try:
            supported = ct.c_ubyte()
            _ok(
                _call(factory, 6, _HR, (ct.POINTER(ct.c_ubyte),), ct.byref(supported)),
                "IsSupported",
            )
            if not supported.value:
                raise CaptureError("Windows Graphics Capture 不可用")
        finally:
            _release(factory)
        _with_output(self.target.region, self._create_device, target=self.output_name)
        factory = _factory("GraphicsCaptureItem", "3628e81b-3cac-4c60-b7f4-23ce0e0c3356")
        try:
            iid = _guid("79c3f95b-31f7-4ec2-a464-632ef5d30760")
            _ok(
                _call(
                    factory,
                    4,
                    _HR,
                    (_PTR, _PTR, _OUT),
                    self.monitor,
                    ct.byref(iid),
                    ct.byref(self._item),
                ),
                "CreateForMonitor",
            )
        finally:
            _release(factory)
        self._handlers.append(_Handler(self._item, 8, self.closed))
        factory = _factory("Direct3D11CaptureFramePool", "589b103f-6bbc-5df5-a991-02e28b3b66d5")
        try:
            size = self.target.width | (self.target.height << 32)
            _ok(
                _call(
                    factory,
                    6,
                    _HR,
                    (_PTR, ct.c_int, ct.c_int, ct.c_uint64, _OUT),
                    self._winrt,
                    87,
                    5 if self.can_encode else 2,
                    size,
                    ct.byref(self._pool),
                ),
                "CreateFreeThreaded",
            )
        finally:
            _release(factory)
        self._handlers.append(_Handler(self._pool, 8, self.arrived))
        _ok(
            _call(self._pool, 10, _HR, (_PTR, _OUT), self._item, ct.byref(self._session)),
            "CreateCaptureSession",
        )
        if not self.cursor:
            options = _query(self._session, "2c39ae40-7d2e-5044-804e-8b6799d4cf9e")
            try:
                _ok(_call(options, 7, _HR, (ct.c_ubyte,), 0), "IsCursorCaptureEnabled")
                enabled = ct.c_ubyte()
                _ok(
                    _call(options, 6, _HR, (ct.POINTER(ct.c_ubyte),), ct.byref(enabled)),
                    "GetCursorCapture",
                )
                if enabled.value:
                    raise CaptureError("WGC 无法关闭系统光标")
            finally:
                _release(options)
        _ok(_call(self._session, 6, _HR), "StartCapture")

    def set_gpu(self, enabled):
        self.gpu = enabled and self.can_encode and not self.failed.is_set()
        if not self.gpu and self._last is not None and self._last.domain == FrameDomain.D3D11:
            with self.lock:
                self._last = self._download(self._last.owner.texture)

    def read(self):
        self._validate()
        self._recycle()
        if self._first:
            self._first = False
            return self._last
        self.arrived.clear()
        current = _PTR()
        self.timings = {}
        try:
            for _ in range(5 if self.gpu else 2):
                frame = _PTR()
                _ok(_call(self._pool, 7, _HR, (_OUT,), ct.byref(frame)), "TryGetNextFrame")
                if not frame:
                    break
                _dispose(current)
                current = frame
            self.reused = not current
            if not current:
                if self._last is None:
                    raise CaptureError("WGC 首帧无效")
                if self.failed.is_set() and self._last.domain == FrameDomain.D3D11:
                    self._last = self._download(self._last.owner.texture)
                return self._last.with_data(self._last.data)
            size = wt.SIZE()
            _ok(_call(current, 8, _HR, (ct.POINTER(wt.SIZE),), ct.byref(size)), "ContentSize")
            if (size.cx, size.cy) != (self.target.width, self.target.height):
                raise CaptureError("WGC 帧尺寸已改变")
            surface, access, texture = _PTR(), _PTR(), _PTR()
            try:
                _ok(_call(current, 6, _HR, (_OUT,), ct.byref(surface)), "Surface")
                access = _query(surface, "a9b3d012-3df2-4ee3-b8d1-8695f457d3c1")
                iid = _guid("6f15aaf2-d208-4e89-9ab4-489535d34f9c")
                _ok(
                    _call(access, 3, _HR, (_PTR, _OUT), ct.byref(iid), ct.byref(texture)),
                    "GetInterface",
                )
                if self.gpu and not self.failed.is_set():
                    lease = TextureLease(self, texture)
                    self._leases.append((weakref.ref(lease), current, texture))
                    current, texture = _PTR(), _PTR()
                    self._last = Frame(
                        b"",
                        width=self.width,
                        height=self.height,
                        owner=lease,
                        domain=FrameDomain.D3D11,
                    )
                else:
                    self._last = self._download(texture)
                return self._last
            finally:
                for ptr in (texture, access, surface):
                    _release(ptr)
        finally:
            _dispose(current)

    def _download(self, texture):
        begin = time.perf_counter()
        if not self._staging:
            desc = _TextureDesc()
            _call(texture, 10, None, (ct.POINTER(_TextureDesc),), ct.byref(desc))
            if (desc.width, desc.height, desc.format) != (
                self.target.width,
                self.target.height,
                87,
            ):
                raise CaptureError("WGC 纹理格式或大小不匹配")
            self._surface_width, self._surface_height = desc.width, desc.height
            desc.usage, desc.bind_flags, desc.cpu_access_flags, desc.misc_flags = 3, 0, 0x20000, 0
            _check(
                _call(
                    self._device,
                    5,
                    _HR,
                    (ct.POINTER(_TextureDesc), _PTR, _OUT),
                    ct.byref(desc),
                    None,
                    ct.byref(self._staging),
                ),
                "CreateTexture2D",
            )
        _call(self._context, 47, None, (_PTR, _PTR), self._staging, texture)
        data = self._read_staging()
        self.timings["wgc_readback_ms"] = (time.perf_counter() - begin) * 1000
        return Frame(data, width=self.width, height=self.height)

    def _recycle(self, closing=False):
        # Only the owning WinRT thread may close a frame. A retained AVFrame
        # cannot keep a COM pointer alive past pool shutdown or interpreter exit.
        for entry in self._leases[:]:
            ref, frame, texture = entry
            lease = ref()
            if lease is not None:
                if not closing:
                    continue
                with self.lock:
                    lease.retired = True
            _release(texture)
            _dispose(frame)
            self._leases.remove(entry)

    def close(self):
        while self._handlers:
            self._handlers.pop().close()
        self._last = None
        self._recycle(closing=True)
        for ptr in (self._session, self._pool):
            _dispose(ptr)
        for ptr in (self._item, self._winrt, self._staging, self._context, self._device):
            _release(ptr)
            ptr.value = None
        if self._initialized:
            ct.WinDLL("combase").RoUninitialize()
            self._initialized = False
