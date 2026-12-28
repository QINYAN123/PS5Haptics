"""Window-bound capture. Only the vision worker owns backend resources."""
from contextlib import suppress
from pathlib import Path
import time

from ww_geometry import clamp_rect
from ww_hdr import HDRMonitor, HDRSettings
from ww_scene import FrameContext

_WGC_BACKOFF = (2.0, 5.0, 15.0)
_WGC_MAX_FAILS = 5
_WGC_SLOW_RETRY = 30.0
_PERMANENT_WGC_HRESULTS = ('0x80040154', '0x80004001', '0x80004002')


def _is_permanent_wgc_error(exc):
    """区分永久不支持（缺 WinRT/接口）与瞬时错误（超时/resize/掉设备）。"""
    if isinstance(exc, (NotImplementedError, ImportError, ModuleNotFoundError)):
        return True
    msg = str(exc).lower()
    return any(code in msg for code in _PERMANENT_WGC_HRESULTS)


def _open_wgc(window, fp16):
    from ww_wgc import WGC
    # Sample the enemy search grid before the FP16 LUT, matching health_bar().
    steps = {'enemy': 2} if window.client_rect.height >= 1944 else {}
    return WGC(window, fp16, steps=steps)


def _camera(monitor):
    import dxcam
    # dxcam 0.3 lists outputs by adapter. Never substitute another monitor.
    for device, outputs in enumerate(getattr(dxcam, '__factory').outputs):
        for index, output in enumerate(outputs):
            output.update_desc()
            r = output.desc.DesktopCoordinates
            if (r.left, r.top, r.right, r.bottom) == monitor:
                return dxcam.create(device_idx=device, output_idx=index, output_color='BGRA')
    raise OSError('DXGI monitor unavailable')


class DXGI:
    def __init__(self, window, camera=None):
        self.cam = camera if camera is not None else _camera(window.monitor_rect)
        self.mon_w, self.mon_h = window.monitor_rect.width, window.monitor_rect.height
        self.dx = window.client_rect.left - window.monitor_rect.left
        self.dy = window.client_rect.top - window.monitor_rect.top
        self.last = None

    def _fresh(self):
        dup = getattr(self.cam, '_duplicator', None)
        stamp = getattr(self.cam, 'frame_id', None)
        if stamp is None:
            stamp = getattr(dup, 'latest_frame_ticks', None)
            if getattr(dup, 'accumulated_frames', 1) == 0:
                return False  # Pointer-only desktop update.
        if stamp is not None and stamp == self.last:
            return False
        self.last = stamp
        return True

    def grab(self, boxes, nits, gamma):
        cam = self.cam
        regions = {k: b.offset(self.dx, self.dy) for k, b in boxes.items() if b.width > 0 and b.height > 0}
        regions = {k: r for k, r in regions.items() if 0 <= r.left < r.right <= self.mon_w
                   and 0 <= r.top < r.bottom <= self.mon_h}
        if not regions:
            return None
        if len(regions) == 1:
            key, rect = next(iter(regions.items()))
            image = cam.grab(region=rect, new_frame_only=True)
            if image is None or not self._fresh():
                return None
            return {key: image}

        # dxcam 0.3 single-shot grab releases the frame after its first copy.
        # Defer release for this acquisition only so every tile has the same timestamp.
        for rect in regions.values():
            cam._validate_region(rect)
        if not cam._acquire_new_frame(wait_for_frame=True):
            return None
        dup = cam._duplicator
        early = dup.early_release_frame
        try:
            if not self._fresh():
                return None
            dup.early_release_frame = False
            result = {}
            with cam._multithread_guard():
                for key, rect in regions.items():
                    w, h = cam._copy_region_to_stage(rect)
                    image = cam._allocate_output_frame(w, h)
                    cam._process_staging_frame_into(w, h, image)
                    result[key] = image
            return result
        finally:
            dup.early_release_frame = early
            dup.release_frame()

    def close(self):
        self.cam.release()


class Capture:
    def __init__(self, cfg, wgc_factory=_open_wgc, dxgi_factory=DXGI, monitor_factory=HDRMonitor):
        self.cfg = cfg
        self.wgc_factory, self.dxgi_factory = wgc_factory, dxgi_factory
        self.monitor_factory = monitor_factory
        self.frame_id = 0
        self.binding = None
        self.device = self.monitor = None
        self.backend = 'idle'
        self.degraded_reason = ''
        self.settings = HDRSettings()
        self.next_poll = 0.
        self.last_good = 0.
        self.is_hdr = self.renodx = self.recovery = False
        self.nits = 0
        self.failed = False
        self._wgc_fails = 0
        self._wgc_retry_at = 0.
        self._wgc_permanent = False
        self.retry = 0.

    def close(self):
        device, self.device = self.device, None
        self.backend = 'idle'
        self.is_hdr = False
        if device is not None:
            with suppress(Exception):
                device.close()

    def _select(self, window, now):
        cfg = self.cfg
        mode = cfg.get('ww_hdr_mode', 'auto')
        if (self.monitor is None and window.exe_path and mode != 'off'
                and cfg.get('ww_renodx_auto', True) and now >= self.next_poll):
            try:
                self.monitor = self.monitor_factory(Path(window.exe_path).parent,
                                                    cfg.get('ww_hdr_drop_recovery', True))
            except Exception as exc:
                self.next_poll = now + 2.
                self.degraded_reason = 'HDR ' + type(exc).__name__
        if self.monitor and now >= self.next_poll:
            self.next_poll = now + .5
            try:
                self.settings = self.monitor.poll(now)
            except Exception as exc:
                self.degraded_reason = 'HDR ' + type(exc).__name__
        self.renodx = self.settings.renodx
        detected = bool(self.monitor and self.monitor.hdr_seen)
        hdr = mode == 'fp16' or (mode == 'auto' and detected)
        try:
            manual = float(cfg.get('ww_hdr_ui_nits', 0))
        except (TypeError, ValueError):
            manual = 0
        self.nits = manual if 40 <= manual <= 1000 else self.settings.ui_nits
        self.recovery = bool(hdr and self.monitor and self.monitor.in_recovery and self.nits == 98)
        requested = cfg.get('ww_capture_backend', 'auto')
        wgc = requested == 'wgc' or (requested != 'dxgi' and hdr)
        wgc_ready = wgc and not self._wgc_permanent and not self.failed and now >= self._wgc_retry_at
        return ('wgc' if wgc_ready else 'dxgi'), hdr

    def grab(self, window, boxes, now=None, *, wgc_hud=None):
        now = time.monotonic() if now is None else now
        key = window.generation, window.hwnd, window.pid, window.client_rect
        if key != self.binding:
            self.close()
            self.binding, self.monitor = key, None
            self.settings = HDRSettings()
            self.next_poll = self.retry = 0.
            self.failed, self.degraded_reason = False, ''
            self._wgc_fails = 0
            self._wgc_retry_at = 0.
            self._wgc_permanent = False
        if not window.valid or not window.foreground or not window.hwnd:
            self.close()
            return None
        if now < self.retry:
            return None
        cw, ch = window.client_rect.width, window.client_rect.height
        if cw <= 0 or ch <= 0:
            return None
        valid_boxes = {}
        for k, b in boxes.items():
            cb = clamp_rect(b, cw, ch)
            if cb.width > 0 and cb.height > 0:
                valid_boxes[k] = cb
        if not valid_boxes:
            return None
        valid_hud = None
        if wgc_hud:
            valid_hud = {}
            for k, b in wgc_hud.items():
                cb = clamp_rect(b, cw, ch)
                if cb.width > 0 and cb.height > 0:
                    valid_hud[k] = cb
        target, hdr = self._select(window, now)
        for name in (('wgc', 'dxgi') if target == 'wgc' else ('dxgi',)):
            fp16 = name == 'wgc' and hdr
            try:
                if self.backend != name or self.is_hdr != fp16:
                    self.close()
                    self.device = self.wgc_factory(window, fp16) if name == 'wgc' else self.dxgi_factory(window)
                    self.backend, self.is_hdr, self.last_good = name, fp16, now
                request = valid_boxes
                if name == 'wgc' and valid_hud:
                    request = {**valid_boxes, **valid_hud}
                tiles = self.device.grab(request, self.nits, self.settings.gamma_mode)
                if not tiles:
                    if now - self.last_good < 1.0:
                        return None
                    raise TimeoutError('no fresh frame')
                steps = getattr(self.device, 'steps', {}) if name == 'wgc' else {}
                for k, tile in tiles.items():
                    box = request[k]
                    step = steps.get(k, 1)
                    expected = ((box.height + step - 1) // step, (box.width + step - 1) // step)
                    if tile.shape[:2] != expected:
                        raise ValueError('invalid crop')
                self.last_good = now
                if name == 'wgc':
                    self._wgc_fails = 0
                    self._wgc_retry_at = 0.
                    self.failed = False
                    if self.degraded_reason.startswith('wgc '):
                        self.degraded_reason = ''
                elif self.degraded_reason.startswith('dxgi '):
                    self.degraded_reason = ''
                self.frame_id += 1
                return FrameContext(self.frame_id, now, window.generation, window, fp16, name, tiles)
            except Exception as exc:
                self.close()
                reason = name + ' ' + type(exc).__name__
                if str(exc).startswith(('HRESULT 0x', 'WGC ', 'DXGI ')):
                    reason += ' ' + str(exc)[:60]
                if name == 'wgc':
                    if _is_permanent_wgc_error(exc):
                        self._wgc_permanent = True
                        self.failed = True
                    else:
                        self._wgc_fails += 1
                        delay = (_WGC_SLOW_RETRY if self._wgc_fails >= _WGC_MAX_FAILS else
                                 _WGC_BACKOFF[min(self._wgc_fails - 1, len(_WGC_BACKOFF) - 1)])
                        self._wgc_retry_at = now + delay
                    self.degraded_reason = reason
                else:
                    self.retry = now + .5
                    if not self.failed and not self._wgc_retry_at:
                        self.degraded_reason = reason
                    return None
