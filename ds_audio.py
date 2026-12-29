"""DualSense voice-coil haptics over its USB audio endpoint + game-audio loopback capture.

DualSense (USB) exposes a 4-channel 48 kHz render endpoint: ch1/ch2 = speaker/headset,
ch3/ch4 = left/right grip voice-coil actuators. Writing waveforms to ch3/ch4 plays them
on the actuators (wired only).
"""
import ctypes
import threading
import time
import numpy as np
import pyaudiowpatch as pa
from speaker_safety import SpeakerSafety

RATE = 48000

# PortAudio's global init / terminate (and opening streams around them) is not thread-safe: the
# haptics engine and helper threads (default-device watcher, pad-speaker tap) share one process -> one lock for all.
PA_LOCK = threading.RLock()


# PortAudio scans the audio devices only when the FIRST instance initialises. While any instance is
# alive (any long-lived holder) new ones reuse that old list - a pad plugged in
# later is never found. rescan() asks long-lived holders to let go (they watch GEN) so the next
# instance re-enumerates.
_STATE = {'live': 0, 'gen': 0}


def pa_new():
    with PA_LOCK:
        p = pa.PyAudio(); _STATE['live'] += 1
        return p


def pa_end(p):
    with PA_LOCK:
        p.terminate(); _STATE['live'] = max(0, _STATE['live'] - 1)


def pa_gen():
    return _STATE['gen']


def rescan(timeout=2.0):
    """Make the next pa_new() see the current devices (waits until every instance is released)."""
    import time
    _STATE['gen'] += 1
    t = time.monotonic() + timeout
    while _STATE['live'] and time.monotonic() < t:
        time.sleep(0.02)
    return _STATE['live'] == 0


def pa_open(p, **kw):
    with PA_LOCK:
        return p.open(**kw)


def close_stream(stream):
    """An unplugged WASAPI stream may already refuse stop_stream()."""
    if stream is None:
        return
    try:
        stream.stop_stream()
    except Exception:
        pass
    try:
        stream.close()
    except Exception:
        pass


def _wasapi(p):
    return p.get_host_api_info_by_type(pa.paWASAPI)


def _classify_audio_parent(chain):
    """Return True for USBIP, False for hardware and None while PnP is incomplete."""
    for node in chain:
        node = node.upper()
        if node.startswith(('PCI\\', 'ACPI\\')):
            return False
        if node.startswith('ROOT\\') or 'USBIP' in node or 'VHCI' in node:
            return True
    return None


def _dualsense_endpoint_flags():
    """Return {endpoint_name: (is_virtual_usbip, is_edge)} via Windows PnP parent device chain."""
    initialized = False
    try:
        import comtypes
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            initialized = True
        except OSError:  # An existing STA is already usable.
            pass
        return _enumerate_pad_outputs()
    except Exception:
        return {}
    finally:
        if initialized:
            comtypes.CoUninitialize()


def _audio_parent_chain(dev):
    """读取该音频端点的 PnP 上级设备链；未完成枚举时不猜测设备身份。"""
    from ctypes import byref, create_unicode_buffer, c_uint32, c_wchar_p
    from pad_speaker import device_id
    cfg = ctypes.windll.cfgmgr32
    try:
        dev_id = device_id(dev)
    except Exception:
        return ()
    if not dev_id:
        return ()
    inst_id = f'SWD\\MMDEVAPI\\{dev_id}'
    chain = [inst_id]
    dn = c_uint32()
    if cfg.CM_Locate_DevNodeW(byref(dn), c_wchar_p(inst_id), 0) == 0:
        for _ in range(12):
            par = c_uint32()
            if cfg.CM_Get_Parent(byref(par), dn, 0) != 0:
                break
            buf = create_unicode_buffer(512)
            if cfg.CM_Get_Device_IDW(par, buf, 512, 0) != 0:
                break
            chain.append(buf.value)
            dn = par
    return tuple(s.upper() for s in chain)


def _endpoint_flags(dev, ep_name):
    """按设备链识别虚拟手柄及 Edge；未确定的物理身份返回 None。"""
    is_edge = 'edge' in ep_name.lower()
    up = _audio_parent_chain(dev)
    is_virtual = _classify_audio_parent(up)
    is_edge = is_edge or any('PID_0DF2' in s for s in up)
    return (is_virtual, is_edge)


def _enumerate_pad_outputs():
    from pad_speaker import render_endpoints
    flags = {}
    for ep_name, dev in render_endpoints():
        if 'DualSense' not in ep_name:
            continue
        if ep_name in flags:
            flags[ep_name] = (None, False)  # 同名端点无法安全区分
            continue
        flags[ep_name] = _endpoint_flags(dev, ep_name)
    return flags


def find_dualsense_output(p, name=None, prefer_edge=None):
    """Prefer the previous physical output. Windows may renumber it on reconnect.
    Only rebind a changed name to a single confirmed physical pad of the same model."""
    w = _wasapi(p)['index']
    candidates = []
    for i in range(p.get_device_count()):
        d = p.get_device_info_by_index(i)
        if d['hostApi'] == w and not d.get('isLoopbackDevice') and d['maxOutputChannels'] >= 4 and 'DualSense' in d['name']:
            candidates.append((i, d))
    if not candidates:
        return None
    flags = _dualsense_endpoint_flags()
    # WASAPI can list a virtual endpoint seconds before its PnP path is available.
    candidates = [(i, d) for i, d in candidates if flags.get(d['name'], (None,))[0] is False]
    if not candidates:
        return None
    if prefer_edge is not None:
        candidates = [(i, d) for i, d in candidates if flags[d['name']][1] == bool(prefer_edge)]
        if not candidates:
            return None
    if name is not None:
        for _, d in candidates:
            if d['name'] == name:
                return d
        edge = bool(prefer_edge) if prefer_edge is not None else 'edge' in name.lower()
        matches = [d for _, d in candidates if flags.get(d['name']) == (False, edge)]
        return matches[0] if len(matches) == 1 else None
    return candidates[0][1]


def find_loopback(p, name_hint=None):
    """Loopback of the default output (or of a device whose name contains name_hint)."""
    w = _wasapi(p)
    target = p.get_device_info_by_index(w['defaultOutputDevice'])['name'] if not name_hint else name_hint
    for d in p.get_loopback_device_info_generator():
        if target in d['name']:
            return d
    return None


class HapticOut:
    """Push-model writer: feed(left, right) float32 arrays (-1..1) at 48 kHz.

    Feeds a lock-protected ring buffer drained by a WASAPI callback so scheduler jitter
    and 48 kHz clock drift never stall on the portaudio write boundary or clip without fades.
    """
    RING_CAPACITY = 9600
    PRIME_FRAMES = 960
    TARGET_FRAMES = 960
    MAX_FRAMES = 6720
    FADE_FRAMES = 144
    # 兼容旧式输出适配器；正常打开的流在初始化时使用各自的锁及计数器。
    lock = threading.Lock()
    grip_output_peak = last_grip_peak = 0.0
    grip_invalid_samples = 0

    def __init__(self, p=None, name=None, edge=False, prefer_edge=None, auto_unmute=True, start_guard=True):
        # Own the PortAudio instance when none is passed, and always terminate it in close():
        # a leaked instance initialised on a finished thread breaks every later WASAPI open.
        self.own = p is None
        self.p = pa_new() if self.own else p
        try:
            self.dev = find_dualsense_output(self.p, name, prefer_edge=(True if edge else prefer_edge))
            if self.dev is None:
                raise LookupError('没有找到 DualSense 音频设备（需要 USB 线或 DS5Dongle 接收器，普通蓝牙不行）')
            self.lock = threading.Lock(); self.xruns = 0; self.overruns = 0; self.failure = None
            self.pa_underflows = 0; self.pa_overflows = 0
            self.edge = bool(edge or ('edge' in str(self.dev.get('name', '')).lower()))
            self.speaker_safety = SpeakerSafety(edge=self.edge)
            self._use_ring = True
            self._buf = np.zeros((self.RING_CAPACITY, 4), np.float32)
            self._rpos = 0
            self._wpos = 0
            self._count = 0
            self._primed = False
            self._last_spk = 0.0
            self._last_grip = (0.0, 0.0)
            self._started_at = time.monotonic()
            self._last_cb = self._started_at
            self.output_peak = self.grip_output_peak = self.last_grip_peak = 0.0
            self.grip_invalid_samples = 0
            self.stream = pa_open(self.p, format=pa.paFloat32, channels=4, rate=RATE, output=True,
                                  output_device_index=self.dev['index'], frames_per_buffer=480,
                                  stream_callback=self._callback)
            # 流打开后本进程会话才存在；守卫故障不能使打开成功的流失效。
            self.endpoint_fix = None
            self.endpoint_guard = None
            if auto_unmute:
                try:
                    from ds_endpoint_guard import DualSenseEndpointGuard, ensure_dualsense_ready
                    self.endpoint_fix = ensure_dualsense_ready(self.dev['name'])
                    if start_guard:
                        self.endpoint_guard = DualSenseEndpointGuard()
                        self._guard_poll_at = time.monotonic() + 3.0
                except Exception as exc:
                    self.endpoint_guard_error = str(exc)
        except Exception:
            if self.own:
                pa_end(self.p)
            raise

    def buffered_frames(self):
        if not getattr(self, '_use_ring', False):
            return 0
        with self.lock:
            return self._count

    def buffered_s(self):
        return self.buffered_frames() / RATE

    def _pull_frames(self, frame_count):
        out = np.zeros((frame_count, 4), np.float32)
        now = time.monotonic()
        with self.lock:
            self._last_cb = now
            fade_in = False
            if not self._primed:
                if self._count < max(frame_count, self.PRIME_FRAMES):
                    return out
                self._primed = True
                fade_in = True
            if self._count >= frame_count:
                first = min(frame_count, self.RING_CAPACITY - self._rpos)
                out[:first] = self._buf[self._rpos:self._rpos + first]
                if first < frame_count:
                    rem = frame_count - first
                    out[first:] = self._buf[:rem]
                    self._rpos = rem
                else:
                    self._rpos = (self._rpos + first) % self.RING_CAPACITY
                self._count -= frame_count
                if fade_in:
                    k = min(self.FADE_FRAMES, frame_count)
                    ramp = np.linspace(0.0, 1.0, k, dtype=np.float32)[:, None]
                    out[:k, :2] *= ramp
                    kg = min(32, frame_count)
                    out[:kg, 2:4] *= np.linspace(0.0, 1.0, kg, dtype=np.float32)[:, None]
                self._last_spk = float(out[-1, 0])
                self._last_grip = (float(out[-1, 2]), float(out[-1, 3]))
                return out
            # True underrun: drain remaining samples with a smooth fade-out and require re-priming.
            self.xruns += 1
            self._primed = False
            avail = self._count
            if avail > 0:
                first = min(avail, self.RING_CAPACITY - self._rpos)
                out[:first] = self._buf[self._rpos:self._rpos + first]
                if first < avail:
                    out[first:avail] = self._buf[:avail - first]
                self._rpos = (self._rpos + avail) % self.RING_CAPACITY
                self._count = 0
                k = min(avail, self.FADE_FRAMES)
                ramp = np.linspace(1.0, 0.0, k, dtype=np.float32)[:, None]
                out[avail - k:avail, :2] *= ramp
                kg = min(avail, 32)
                out[avail - kg:avail, 2:4] *= np.linspace(1.0, 0.0, kg, dtype=np.float32)[:, None]
            elif abs(self._last_spk) > 1e-5:
                k = min(64, frame_count)
                ramp = np.linspace(self._last_spk, 0.0, k, dtype=np.float32)
                out[:k, 0] = ramp
                out[:k, 1] = ramp
            if not avail:
                # An exactly empty callback has no tail in the ring to fade out.
                kg = min(32, frame_count)
                out[:kg, 2:4] = np.linspace(1.0, 0.0, kg, dtype=np.float32)[:, None] * self._last_grip
            self._last_grip = (0.0, 0.0)
            self._last_spk = 0.0
            return out

    def take_output_peaks(self):
        """取走回调实际送出的本周期扬声器/握把峰值，不清零历史异常计数。"""
        with self.lock:
            peaks = self.output_peak, self.grip_output_peak
            self.output_peak = self.grip_output_peak = 0.0
            return peaks

    def _callback(self, in_data, frame_count, time_info, status):
        try:
            if status:
                # 独立记录 PortAudio 驱动层欠载/溢出，与软件环形缓冲 xruns/overruns 区分
                if status & getattr(pa, 'paOutputUnderflow', 0x04):
                    self.pa_underflows = getattr(self, 'pa_underflows', 0) + 1
                if status & getattr(pa, 'paOutputOverflow', 0x08):
                    self.pa_overflows = getattr(self, 'pa_overflows', 0) + 1
            out = self._pull_frames(frame_count)
            spk = float(np.max(np.abs(out[:, 0]), initial=0))
            grip = float(np.max(np.abs(out[:, 2:4]), initial=0))
            with self.lock:
                self.output_peak = max(self.output_peak, spk)
                self.grip_output_peak = max(self.grip_output_peak, grip)
                self.last_grip_peak = grip
            return (out.tobytes(), pa.paContinue)
        except Exception as exc:
            self.failure = exc
            return (np.zeros((frame_count, 4), np.float32).tobytes(), pa.paContinue)

    def _push_frames(self, buf):
        n = len(buf)
        if not n:
            return
        with self.lock:
            if self._count + n > self.MAX_FRAMES:
                self.overruns += 1
                keep = max(0, 2400 - n)
                drop = max(0, self._count - keep)
                if drop:
                    self._rpos = (self._rpos + drop) % self.RING_CAPACITY
                    self._count -= drop
                    if self._count > 0:
                        k = min(self.FADE_FRAMES, self._count)
                        ramp = np.linspace(0.0, 1.0, k, dtype=np.float32)
                        idx = (self._rpos + np.arange(k)) % self.RING_CAPACITY
                        self._buf[idx, 0] *= ramp
                        self._buf[idx, 1] *= ramp
            if n >= self.MAX_FRAMES:
                buf = buf[-2400:]
                n = len(buf)
            first = min(n, self.RING_CAPACITY - self._wpos)
            self._buf[self._wpos:self._wpos + first] = buf[:first]
            if first < n:
                rem = n - first
                self._buf[:rem] = buf[first:]
                self._wpos = rem
            else:
                self._wpos = (self._wpos + first) % self.RING_CAPACITY
            self._count += n

    def drain(self, timeout=1.0):
        if not getattr(self, '_use_ring', False):
            return
        deadline = time.monotonic() + timeout
        while self.buffered_frames() > 0 and time.monotonic() < deadline and self.failure is None:
            time.sleep(0.005)

    def check_callback(self):
        # 调用者是音频生产线程，不是 PortAudio 回调；COM 枚举只在守卫线程做。
        guard = getattr(self, 'endpoint_guard', None)
        if guard is not None:
            now = time.monotonic()
            if now >= self._guard_poll_at:
                self._guard_poll_at = now + 0.2
                previous = getattr(guard, 'last_result', None)
                fix = guard.poll(now, self.dev['name'])
                if fix is not None:
                    self.endpoint_fix = fix
                else:
                    latest = getattr(guard, 'last_result', None)
                    if latest is not None and latest is not previous:
                        self.endpoint_fix = latest
        # PortAudio 仍可报告活动，但正常静音时回调也应持续推进。
        if self.stream is not None and self.failure is None and time.monotonic() - self._last_cb > 1.5:
            self.failure = OSError('手柄音频输出回调超时')

    def feed(self, left, right, speaker=None, headset=False, block=False, source=None):
        n = len(left)
        buf = np.zeros((n, 4), np.float32)
        want_edge = bool(getattr(self, 'edge', False))
        if headset != self.speaker_safety.headset or want_edge != getattr(self.speaker_safety, 'edge', False):
            self.speaker_safety = SpeakerSafety(headset=headset, edge=want_edge)
        # Feed zeros too, so filter/limiter tails drain when an event ends.
        clean = self.speaker_safety.process(np.zeros(n) if speaker is None else speaker, source=source)
        buf[:, 0] = clean; buf[:, 1] = clean
        invalid = 0
        for col, samples in ((2, left), (3, right)):
            x = np.asarray(samples)
            finite = np.isfinite(x)
            if not finite.all():
                invalid += finite.size - np.count_nonzero(finite)
                x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)
            np.clip(x, -1, 1, out=buf[:, col])
        if invalid:
            with self.lock:
                self.grip_invalid_samples += invalid
        if not getattr(self, '_use_ring', False):
            try:
                self.stream.write(buf.tobytes(), exception_on_underflow=True)
            except OSError as exc:
                if exc.errno == pa.paOutputUnderflowed:
                    self.xruns += 1
                else:
                    self.failure = exc
            return
        self.check_callback()
        if block:
            deadline = time.monotonic() + 1.0
            while self.buffered_frames() > self.TARGET_FRAMES and time.monotonic() < deadline and self.failure is None:
                time.sleep(0.005)
        self._push_frames(buf)

    def close(self):
        guard = getattr(self, 'endpoint_guard', None)
        if guard is not None:
            guard.close()
            self.endpoint_guard = None
        if self.stream is not None:
            try:
                if self.failure is None:
                    self.feed(np.zeros(1440, np.float32), np.zeros(1440, np.float32))
                    if getattr(self, '_use_ring', False):
                        self.drain(0.06)
            except Exception:
                pass
            close_stream(self.stream)
            self.stream = None
        if self.own:
            try: pa_end(self.p)
            except Exception: pass
            self.own = False


def test_burst(auto_unmute=True):
    """Left low thump, right high tick, then a 'perfect parry' double click on both."""
    out = HapticOut(auto_unmute=auto_unmute)
    t = np.arange(RATE) / RATE
    def tone(hz, dur, decay):
        n = int(dur * RATE); x = np.sin(2 * np.pi * hz * t[:n]) * np.exp(-t[:n] / decay)
        return x.astype(np.float32)
    z = lambda s: np.zeros(int(s * RATE), np.float32)
    seq = [
        (tone(60, .35, .12) * .9, z(.35)),
        (z(.4), z(.4)),
        (z(.35), tone(170, .35, .06) * .9),
        (z(.4), z(.4)),
    ]
    click = np.concatenate([tone(150, .03, .008), z(.06), tone(150, .03, .008)]) * 1.0
    seq.append((click, click))
    seq.append((z(.3), z(.3)))
    for l, r in seq:
        for i in range(0, len(l), 2400):
            out.feed(l[i:i + 2400], r[i:i + 2400], block=True)
    out.drain(1.5)
    out.close()
    return out.dev['name']


if __name__ == '__main__':
    print('played on', test_burst())

