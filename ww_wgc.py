"""Single-HWND WGC. The owner thread opens, polls and closes the session."""
import ctypes as C
from contextlib import ExitStack, contextmanager
import time
import uuid

import numpy as np

from ww_geometry import clamp_rect
from ww_hdr import rgba_to_bgr

FP16, BGRA8 = 10, 87
DEVICE_REMOVED, DEVICE_RESET = 0x887A0005, 0x887A0007
P, U = C.c_void_p, C.c_uint32
Size = C.c_int32 * 2
Box = U * 6
TextureDesc = U * 11


class Mapped(C.Structure):
    _fields_ = [('data', P), ('pitch', U), ('depth', U)]


class DeviceLost(OSError):
    pass


def check(hr):
    code = hr & 0xffffffff
    if code & 0x80000000:
        error = DeviceLost if code in (DEVICE_REMOVED, DEVICE_RESET) else OSError
        raise error(f'HRESULT 0x{code:08X}')


def _guid(s):
    return (C.c_byte * 16).from_buffer_copy(uuid.UUID(s).bytes_le)


def _call(obj, slot, types=(), *args, result=C.c_int32):
    if not obj:
        raise OSError('null COM interface')
    address = C.cast(obj, C.POINTER(C.POINTER(P)))[0][slot]
    hr = C.WINFUNCTYPE(result, P, *types)(address)(obj, *args)
    if result is C.c_int32:
        check(hr)


def _release(obj):
    if obj:
        _call(obj, 2, result=U)
        obj.value = None


def _query(obj, iid):
    out = P()
    _call(obj, 0, (P, P), _guid(iid), C.byref(out))
    return out


def _close(obj):
    if not obj:
        return
    try:
        closable = _query(obj, '30d5a829-7fa4-4026-83bb-d75bae4ea99e')
        try:
            _call(closable, 6)
        finally:
            _release(closable)
    finally:
        _release(obj)


def pixels(data, pitch, w, h, fp16, nits, gamma, step=1):
    """Copy out of mapped memory before Unmap. RowPitch is in bytes."""
    size = 2 if fp16 else 1
    if w <= 0 or h <= 0 or pitch < w * 4 * size:
        raise ValueError('invalid mapped texture')
    view = np.ndarray((h, w, 4), np.uint16 if fp16 else np.uint8, buffer=data,
                      strides=(pitch, 4 * size, size))
    view = view[::step, ::step]
    return rgba_to_bgr(view, nits, gamma) if fp16 else view.copy()


class WGC:
    def __init__(self, window, fp16=False, source=None, steps=None):
        self.steps = steps or {}
        self.source = source if source is not None else _Native(window, fp16)
        self.fp16 = fp16
        self.last = None

    def grab(self, boxes, nits=203, gamma='srgb', timeout=.016):
        try:
            with self.source.frame(timeout) as stamp:
                if stamp is None or (self.last is not None and stamp <= self.last):
                    return None
                regions = {}
                for key, box in boxes.items():
                    if box.width <= 0 or box.height <= 0:
                        continue
                    with self.source.map_region(box) as (data, pitch):
                        if data is None:
                            continue
                        regions[key] = pixels(data, pitch, box.width, box.height,
                                              self.fp16, nits, gamma, self.steps.get(key, 1))
                if not regions:
                    return None
                self.last = stamp
                return regions
        except Exception:
            self.close()
            raise

    def close(self):
        source, self.source = self.source, None
        if source is not None:
            source.close()


class _Native:
    """Minimal Windows SDK ABI. WinRT slots start at 6, IUnknown slots at 3."""
    def __init__(self, window, fp16):
        self.stack = ExitStack()
        self.staging = {}
        self.texture = None
        self.fmt = FP16 if fp16 else BGRA8
        try:
            self._open(window)
        except BaseException:
            self.close()
            raise

    def _own(self, stack, closable=False):
        obj = P()
        stack.callback(_close if closable else _release, obj)
        return obj

    def _factory(self, name, iid):
        name = 'Windows.Graphics.Capture.' + name
        handle = P()
        check(self.rt.WindowsCreateString(C.c_wchar_p(name), len(name), C.byref(handle)))
        try:
            factory = self._own(self.stack)
            check(self.rt.RoGetActivationFactory(handle, _guid(iid), C.byref(factory)))
            return factory
        finally:
            self.rt.WindowsDeleteString(handle)

    def _open(self, window):
        self.rt = C.WinDLL('combase')
        self.rt.RoInitialize.argtypes = [U]
        self.rt.RoInitialize.restype = C.c_int32
        self.rt.RoUninitialize.argtypes = []
        self.rt.RoUninitialize.restype = None
        self.rt.WindowsCreateString.argtypes = [C.c_wchar_p, U, C.POINTER(P)]
        self.rt.WindowsCreateString.restype = C.c_int32
        self.rt.WindowsDeleteString.argtypes = [P]
        self.rt.WindowsDeleteString.restype = C.c_int32
        self.rt.RoGetActivationFactory.argtypes = [P, P, C.POINTER(P)]
        self.rt.RoGetActivationFactory.restype = C.c_int32
        hr = self.rt.RoInitialize(1)
        # A previous dxcam/comtypes import can have selected an STA.
        check(self.rt.RoInitialize(0) if (hr & 0xffffffff) == 0x80010106 else hr)
        self.stack.callback(self.rt.RoUninitialize)
        factory = self._factory('GraphicsCaptureItem', '3628e81b-3cac-4c60-b7f4-23ce0e0c3356')
        item = self._own(self.stack)
        _call(factory, 3, (P, P, P), window.hwnd,
              _guid('79c3f95b-31f7-4ec2-a464-632ef5d30760'), C.byref(item))
        self.size = Size()
        _call(item, 7, (P,), C.byref(self.size))
        rect = window.client_rect
        self.dx = self.dy = 0
        if tuple(self.size) != (rect.width, rect.height):
            bounds = (C.c_int32 * 4)()
            dwm = C.WinDLL('dwmapi')
            dwm.DwmGetWindowAttribute.argtypes = [P, U, P, U]
            dwm.DwmGetWindowAttribute.restype = C.c_int32
            check(dwm.DwmGetWindowAttribute(P(window.hwnd), 9, bounds, 16))
            self.dx, self.dy = rect.left - bounds[0], rect.top - bounds[1]
            if (bounds[2] - bounds[0], bounds[3] - bounds[1]) != tuple(self.size):
                raise OSError('WGC client bounds changed')

        d3d = C.WinDLL('d3d11')
        d3d.D3D11CreateDevice.argtypes = [P, U, P, U, P, U, U, C.POINTER(P), P, C.POINTER(P)]
        d3d.D3D11CreateDevice.restype = C.c_int32
        d3d.CreateDirect3D11DeviceFromDXGIDevice.argtypes = [P, C.POINTER(P)]
        d3d.CreateDirect3D11DeviceFromDXGIDevice.restype = C.c_int32
        self.device = self._own(self.stack)
        self.context = self._own(self.stack)
        check(d3d.D3D11CreateDevice(None, 1, None, 0x20, None, 0, 7,
                                    C.byref(self.device), None, C.byref(self.context)))
        dxgi = _query(self.device, '54ec77fa-1377-44e6-8c32-88fd5f44c84c')
        self.stack.callback(_release, dxgi)
        device = self._own(self.stack)
        check(d3d.CreateDirect3D11DeviceFromDXGIDevice(dxgi, C.byref(device)))
        factory = self._factory('Direct3D11CaptureFramePool', '589b103f-6bbc-5df5-a991-02e28b3b66d5')
        self.pool = self._own(self.stack, True)
        if self.size[0] <= 0 or self.size[1] <= 0:
            raise OSError('WGC invalid window size')
        # SizeInt32 is passed by value, packed into one 64-bit argument on x64.
        packed = self.size[0] | (self.size[1] << 32)
        _call(factory, 6, (P, U, U, C.c_uint64, P), device, self.fmt, 2, packed, C.byref(self.pool))
        session = self._own(self.stack, True)
        _call(self.pool, 10, (P, P), item, C.byref(session))
        _call(session, 6)

    @contextmanager
    def frame(self, timeout):
        deadline = time.monotonic() + timeout
        with ExitStack() as stack:
            for index in range(2):  # Drain at most the two buffers, even at very high FPS.
                current = self._own(stack, True)
                while True:
                    _call(self.pool, 7, (P,), C.byref(current))
                    if current or index or time.monotonic() >= deadline:
                        break
                    time.sleep(.001)
                if not current:
                    if index == 0:
                        _call(self.device, 39)  # GetDeviceRemovedReason
                        yield None
                        return
                    break
                frame = current
            stamp, size = C.c_int64(), Size()
            _call(frame, 7, (P,), C.byref(stamp))
            _call(frame, 8, (P,), C.byref(size))
            if tuple(size) != tuple(self.size):
                raise OSError('WGC resized')
            surface = self._own(stack)
            _call(frame, 6, (P,), C.byref(surface))
            access = _query(surface, 'a9b3d012-3df2-4ee3-b8d1-8695f457d3c1')
            stack.callback(_release, access)
            self.texture = self._own(stack)
            try:
                _call(access, 3, (P, P), _guid('6f15aaf2-d208-4e89-9ab4-489535d34f9c'),
                      C.byref(self.texture))
                yield stamp.value
            finally:
                self.texture = None

    @contextmanager
    def map_region(self, box):
        if self.texture is None or box.width <= 0 or box.height <= 0:
            yield None, 0
            return
        l, t, r, b = clamp_rect(box.offset(self.dx, self.dy), self.size[0], self.size[1])
        if r <= l or b <= t:
            yield None, 0
            return
        w, h = r - l, b - t
        key = w, h
        if key not in self.staging:
            desc = TextureDesc(*key, 1, 1, self.fmt, 1, 0, 3, 0, 0x20000, 0)
            stage = self._own(self.stack)
            _call(self.device, 5, (P, P, P), desc, None, C.byref(stage))
            self.staging[key] = stage
        stage = self.staging[key]
        # ID3D11DeviceContext::CopySubresourceRegion
        _call(self.context, 46, (P, U, U, U, U, P, U, P), stage, 0, 0, 0, 0,
              self.texture, 0, Box(l, t, 0, r, b, 1), result=None)
        mapped = Mapped()
        _call(self.context, 14, (P, U, U, U, P), stage, 0, 1, 0, C.byref(mapped))
        try:
            if not mapped.data or mapped.pitch < w * (8 if self.fmt == FP16 else 4):
                raise ValueError('invalid D3D map')
            yield (C.c_byte * (mapped.pitch * h)).from_address(mapped.data), mapped.pitch
        finally:
            _call(self.context, 15, (P, U), stage, 0, result=None)

    def close(self):
        self.stack.close()
        self.staging.clear()
