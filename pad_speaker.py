"""The game's OWN controller-speaker sound (原生手柄扬声器).

Games with native DualSense support (影之刃零, Sony ports...) send authored sounds - parry clangs,
bow strings, radio voices - to the pad's speaker channels (ch1/ch2 of its 4-channel USB audio
endpoint), exactly like on PS5. In 原生透传 the game talks to our VIRTUAL DualSense, so that sound
lands on the virtual pad's audio endpoint and would be lost. We loopback-capture that endpoint
(plain WASAPI shared loopback; read-only, nothing touches the game) and hand ch1/ch2 to the
runner, which plays them on the real pad's speaker.

Pure COM (comtypes) so it sees endpoints that appear after the app started - PortAudio only
enumerates devices once.
"""
import collections
import ctypes
import itertools
import pathlib
import threading
import time
import wave
from ctypes import POINTER, Structure, byref, c_ushort, c_void_p, c_uint32
from ctypes import wintypes as W

import numpy as np
import comtypes
from comtypes import GUID, IUnknown, COMMETHOD, HRESULT

from proc_loopback import (IAudioClient, IAudioCaptureClient, WAVEFORMATEX,
                           AUDCLNT_STREAMFLAGS_LOOPBACK, AUDCLNT_BUFFERFLAGS_SILENT)

CLSID_MMDeviceEnumerator = GUID('{BCDE0395-E52F-467C-8E3D-C4579291692E}')
PKEY_FRIENDLY = (GUID('{a45c254e-df1c-4efd-8020-67d146a850e0}'), 14)
WAVE_FORMAT_EXTENSIBLE = 0xFFFE
KSDATAFORMAT_SUBTYPE_IEEE_FLOAT = GUID('{00000003-0000-0010-8000-00aa00389b71}')


class PROPERTYKEY(Structure):
    _fields_ = [('fmtid', GUID), ('pid', W.DWORD)]


class PROPVARIANT(Structure):
    _fields_ = [('vt', c_ushort), ('r1', c_ushort), ('r2', c_ushort), ('r3', c_ushort), ('val', c_void_p), ('pad', c_void_p)]


class IPropertyStore(IUnknown):
    _iid_ = GUID('{886d8eeb-8cf2-4446-8d02-cdba1dbdcf99}')
    _methods_ = [
        COMMETHOD([], HRESULT, 'GetCount', (['out'], POINTER(W.DWORD))),
        COMMETHOD([], HRESULT, 'GetAt', (['in'], W.DWORD), (['out'], POINTER(PROPERTYKEY))),
        COMMETHOD([], HRESULT, 'GetValue', (['in'], POINTER(PROPERTYKEY)), (['out'], POINTER(PROPVARIANT))),
    ]


class IMMDevice(IUnknown):
    _iid_ = GUID('{D666063F-1587-4E43-81F1-B948E807363F}')
    _methods_ = [
        COMMETHOD([], HRESULT, 'Activate', (['in'], POINTER(GUID)), (['in'], W.DWORD), (['in'], c_void_p),
                  (['out'], POINTER(POINTER(IUnknown)))),
        COMMETHOD([], HRESULT, 'OpenPropertyStore', (['in'], W.DWORD), (['out'], POINTER(POINTER(IPropertyStore)))),
        COMMETHOD([], HRESULT, 'GetId', (['out'], POINTER(c_void_p))),
        COMMETHOD([], HRESULT, 'GetState', (['out'], POINTER(W.DWORD))),
    ]


class IMMDeviceCollection(IUnknown):
    _iid_ = GUID('{0BD7A1BE-7A1A-44DB-8397-CC5392387B5E}')
    _methods_ = [
        COMMETHOD([], HRESULT, 'GetCount', (['out'], POINTER(c_uint32))),
        COMMETHOD([], HRESULT, 'Item', (['in'], c_uint32), (['out'], POINTER(POINTER(IMMDevice)))),
    ]


class IMMDeviceEnumerator(IUnknown):
    _iid_ = GUID('{A95664D2-9614-4F35-A746-DE8DB63617E6}')
    _methods_ = [
        COMMETHOD([], HRESULT, 'EnumAudioEndpoints', (['in'], ctypes.c_int), (['in'], W.DWORD),
                  (['out'], POINTER(POINTER(IMMDeviceCollection)))),
        COMMETHOD([], HRESULT, 'GetDefaultAudioEndpoint', (['in'], ctypes.c_int), (['in'], ctypes.c_int),
                  (['out'], POINTER(POINTER(IMMDevice)))),
    ]


def device_id(dev):
    """取出端点标识并归还 GetId 分配的 COM 内存。"""
    raw = dev.GetId()
    if isinstance(raw, str):
        return raw
    if not raw:
        return ''
    ptr = raw if isinstance(raw, c_void_p) else c_void_p(raw)
    try:
        return ctypes.wstring_at(ptr)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(ptr)


def _friendly(dev):
    ps = dev.OpenPropertyStore(0)
    key = PROPERTYKEY(*PKEY_FRIENDLY)
    pv = ps.GetValue(byref(key))
    try:
        return ctypes.wstring_at(pv.val) if pv.vt == 31 and pv.val else ''     # VT_LPWSTR
    finally:
        ctypes.windll.ole32.PropVariantClear(byref(pv))


def render_endpoints(enumerator=None):
    """[(friendly name, IMMDevice)] of active render endpoints (call with COM initialised)."""
    en = enumerator or comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_ALL)
    col = en.EnumAudioEndpoints(0, 1)                 # eRender, DEVICE_STATE_ACTIVE
    out = []
    for i in range(col.GetCount()):
        d = col.Item(i)
        try:
            name = _friendly(d)
        except Exception:
            name = ''  # 保留设备占位，不能让缺失名称制造虚假的唯一匹配。
        out.append((name, d))
    return out


class EndpointLoopback:
    """Shared-mode loopback of one render endpoint, in its own mix format (float32)."""

    def __init__(self, dev):
        unk = dev.Activate(byref(IAudioClient._iid_), comtypes.CLSCTX_ALL, None)
        self.client = unk.QueryInterface(IAudioClient); del unk
        pfmt = self.client.GetMixFormat()                          # address of a CoTaskMem WAVEFORMAT(EXTENSIBLE)
        try:
            wf = WAVEFORMATEX.from_address(pfmt)
            self.ch, self.rate, self.bits = wf.nChannels, wf.nSamplesPerSec, wf.wBitsPerSample
            if wf.wFormatTag == WAVE_FORMAT_EXTENSIBLE:
                # packed layout: 18-byte WAVEFORMATEX, 2 + 4 bytes, then SubFormat at offset 24
                self.float = GUID.from_address(pfmt + 24) == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT
            else:
                self.float = wf.wFormatTag == 3
            self.client.Initialize(0, AUDCLNT_STREAMFLAGS_LOOPBACK, 400000, 0, ctypes.cast(pfmt, POINTER(WAVEFORMATEX)), None)
        finally:
            ctypes.windll.ole32.CoTaskMemFree(c_void_p(pfmt))
        self.capture = self.client.GetService(byref(IAudioCaptureClient._iid_)).QueryInterface(IAudioCaptureClient)
        self.client.Start()

    def read(self):
        """All frames available now -> float32 array (n, ch)."""
        out = []
        while self.capture.GetNextPacketSize():
            data, n, flags, _, _ = self.capture.GetBuffer()
            if n:
                if flags & AUDCLNT_BUFFERFLAGS_SILENT:
                    out.append(np.zeros((n, self.ch), np.float32))
                elif self.float and self.bits == 32:
                    out.append(np.ctypeslib.as_array(ctypes.cast(data, POINTER(ctypes.c_float)), shape=(n * self.ch,)).reshape(n, self.ch).copy())
                elif self.bits == 16:
                    a = np.ctypeslib.as_array(ctypes.cast(data, POINTER(ctypes.c_int16)), shape=(n * self.ch,))
                    out.append((a.astype(np.float32) / 32768.0).reshape(n, self.ch))
                else:
                    out.append(np.zeros((n, self.ch), np.float32))
            self.capture.ReleaseBuffer(n)
        return np.concatenate(out) if out else np.zeros((0, self.ch), np.float32)

    def close(self):
        try: self.client.Stop()
        except Exception: pass
        self.capture = None; self.client = None


_recording_ids = itertools.count()


def _recording_path(folder, prefix, ext):
    stamp = time.strftime('%Y%m%d-%H%M%S')
    for index in _recording_ids:
        path = folder / f'{prefix}-{stamp}-{index:04d}.{ext}'
        if not path.exists():
            return path


class NativeRecording:
    # TSV 和 WAV 共用一次录制状态，磁盘故障只报一次，等待用户重新开启。
    def __init__(self, folder, log):
        self.log = log
        self.trace = self.clip = None
        self.failed = False
        self._error_lock = threading.Lock()
        try:
            folder.mkdir(exist_ok=True)
            path = _recording_path(folder, 'native', 'tsv')
            self.trace = open(path, 'x', encoding='utf8', buffering=1 << 16)
            self.clip = SpeakerClip(folder)
            self.trace.write(f'{int(time.time() * 1000)}\tinfo\tstart\tPS5Haptics native trace\n')
            log(f'正在录制原生触感：{path.name}')
        except OSError as exc:
            self.fail(exc)

    def fail(self, exc):
        # 识别线程也可能报告磁盘故障，文件只由 Runner 线程关闭。
        with self._error_lock:
            if self.failed:
                return
            self.failed = True
        self.log(f'调校数据录制失败，已停止本次录制：{exc}')

    def write(self, line):
        if not self.failed and self.trace is not None:
            try:
                self.trace.write(line)
            except OSError as exc:
                self.fail(exc)

    def feed(self, data):
        if not self.failed and self.clip is not None:
            try:
                self.clip.feed(data)
            except (OSError, wave.Error) as exc:
                self.fail(exc)

    def close(self):
        files = self.trace, self.clip
        self.trace = self.clip = None
        for f in files:
            if f is not None:
                try:
                    f.close()
                except (OSError, wave.Error) as exc:
                    self.fail(exc)


class SpeakerClip:
    """Keeps a short recording of what the game sends to the pad speaker (for judging sound problems)."""
    SECONDS = 60

    def __init__(self, folder):
        self.wav = None; self.left = self.SECONDS * 48000
        self.folder = pathlib.Path(folder)

    def feed(self, x):
        if self.left <= 0 or not np.any(x):
            return
        if self.wav is None:
            self.folder.mkdir(exist_ok=True)
            old = sorted(self.folder.glob('padspk-*.wav'))
            for f in old[:-2]:                               # keep the last three
                try: f.unlink()
                except OSError: pass
            self.wav = wave.open(str(_recording_path(self.folder, 'padspk', 'wav')), 'wb')
            self.wav.setnchannels(1); self.wav.setsampwidth(2); self.wav.setframerate(48000)
        part = x[:self.left]
        self.wav.writeframes((np.clip(part, -1, 1) * 32767).astype(np.int16).tobytes())
        self.left -= len(part)
        if self.left <= 0:
            self.close()

    def close(self):
        self.left = 0
        if self.wav is not None:
            wav, self.wav = self.wav, None
            wav.close()


def _default_render_info(enumerator):
    """返回系统默认输出设备（eConsole / eMultimedia）的 (ids, names) 集合。"""
    ids, names = set(), set()
    for role in (0, 1):  # eConsole, eMultimedia
        try:
            dev = enumerator.GetDefaultAudioEndpoint(0, role)
        except Exception:
            continue
        try:
            dev_id = device_id(dev)
            if dev_id:
                ids.add(dev_id)
        except Exception:
            pass
        try:
            name = _friendly(dev)
            if name:
                names.add(name)
        except Exception:
            pass
    return ids, names


def _real_pad_playing(exe, real_name):
    # 在释放 COM 前离开此作用域，避免设备接口跨线程或跨初始化周期存活。
    from audio_sessions import playing
    from ds_audio import _endpoint_flags
    en = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_ALL)
    default_ids, default_names = _default_render_info(en)
    if real_name in default_names:
        return False
    matches = [dev for name, dev in render_endpoints(en) if name == real_name]
    if len(matches) != 1:
        return False
    dev = matches[0]
    if default_ids:
        try:
            if device_id(dev) in default_ids:
                return False
        except Exception:
            pass
    if _endpoint_flags(dev, real_name)[0] is not False:
        return False
    return any(
        peak > 0.01 and process.casefold() == exe.casefold()
        for peak, _, process in playing(dev))


def game_on_real_pad(exe, real_name):
    """在独立工作线程探测真手柄的活动音频会话，设备切换失败时按无声处理。"""
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        try:
            return _real_pad_playing(exe, real_name)
        except Exception:
            return False
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return False


def game_on_pad(exe):
    """Is this program itself playing sound on a DualSense endpoint (the virtual pad's or the real one)?"""
    from audio_sessions import playing
    for name, dev in render_endpoints():
        if 'DualSense' in name:
            if any(peak > 0.01 and e.lower() == exe for peak, _pid, e in playing(dev)):
                return True
    return False


_tap_lock = threading.Lock()
_last_tap = None


def start_tap(real_name, log):
    # Also covers a new Runner starting while the previous WASAPI call drains.
    global _last_tap
    with _tap_lock:
        if _last_tap is not None and _last_tap.is_alive():
            return None
        tap = PadSpeakerTap(real_name, log, threading.Event())
        tap.start()
        _last_tap = tap
        return tap


class SpeakerMusicGain:
    """复用游戏混音门控，按 10 毫秒音频块平滑压低背景，保留原生独立声道。"""

    def __init__(self):
        self.gain = 1.0

    def apply(self, samples, music_level):
        target = 0.12 + 0.88 * min(1.0, max(0.0, music_level))
        old = self.gain
        if old == target:
            return samples if old == 1.0 else samples * old
        self.gain += (target - old) * (0.85 if target > old else 0.25)
        if abs(target - self.gain) < 0.001:
            self.gain = target
        return samples * np.linspace(old, self.gain, len(samples), dtype=np.float32)


class PadSpeakerTap(threading.Thread):
    """Follows the VIRTUAL DualSense's audio endpoint (any 'DualSense' render endpoint except the
    real pad's) and keeps its speaker channels (ch1/ch2 -> mono) in a small jitter buffer."""
    PRIME = 1440           # 30 ms before playing: capture and the main loop run on separate clocks and stall by 20-30 ms
    FADE = 96              # 2 ms in after a gap, so restarting does not click

    def __init__(self, real_name, log, stop_ev):
        super().__init__(daemon=True)
        self.real_name = real_name; self.log = log; self.stop_ev = stop_ev
        self.buf = collections.deque(); self.lock = threading.Lock(); self.n = 0; self.primed = False; self.underruns = 0; self.dropped_blocks = 0; self._need_fade = False
        self._last_sample = 0.0
        self._lb = None; self._lb_lock = threading.Lock()
        self.source = ''; self.peak = 0.0; self.last_sound = 0.0; self.error = None

    def reset(self):
        with self.lock:
            self.buf.clear()
            self.n = 0
            self.primed = self._need_fade = False
            self._last_sample = 0.0

    def sounding(self, within=1.0):
        return time.monotonic() - self.last_sound < within

    def pull(self, n):
        """n samples at 48 kHz (zeros while nothing is queued)."""
        with self.lock:
            if self.n > 48000 * 0.12:                       # keep latency low: drop old audio
                while self.n > 48000 * 0.04 and self.buf:
                    self.n -= len(self.buf.popleft())
                    self.dropped_blocks += 1
                self._need_fade = True
            fade = False
            if not self.primed:
                if self.n < max(n, self.PRIME):
                    return np.zeros(n, np.float32)
                self.primed = True; fade = True
            if self.n < n:                                  # ran dry: wait for a full cushion instead of
                self.primed = False; self.underruns += 1     # chopping the sound into 10 ms pieces (it buzzes)
                out = np.zeros(n, np.float32)
                last, self._last_sample = self._last_sample, 0.0
                if self.n <= 0:
                    k = min(n, self.FADE)
                    if k > 1 and last:
                        out[:k] = np.linspace(last, 0.0, k, dtype=np.float32)
                    return out
                tail = np.concatenate(list(self.buf)) if self.buf else np.zeros(0, np.float32)
                self.buf.clear(); self.n = 0
                avail = min(n, len(tail))
                if avail > 0:
                    out[:avail] = tail[:avail]
                    k = min(avail, self.FADE)
                    out[avail - k:avail] *= np.linspace(1.0, 0.0, k, dtype=np.float32)
                return out
            parts = []; need = n
            while need:
                b = self.buf[0]
                if len(b) <= need:
                    parts.append(b); self.buf.popleft(); need -= len(b)
                else:
                    parts.append(b[:need]); self.buf[0] = b[need:]; need = 0
            self.n -= n
            do_fade = fade or self._need_fade
            self._need_fade = False
            self._last_sample = float(parts[-1][-1])
        out = np.concatenate(parts)
        if do_fade:
            k = min(self.FADE, len(out))
            out = out.copy(); out[:k] *= np.linspace(0.0, 1.0, k, dtype=np.float32)
        return out

    def close(self, wait=False):
        """请求非阻塞停止采集并关闭底层流；仅在 wait=True 时同步等待线程退出。"""
        self.stop_ev.set()
        with self._lb_lock:
            lb = self._lb
        if lb is not None:
            try:
                client = getattr(lb, 'client', None)
                if client is not None and hasattr(client, 'Stop'):
                    client.Stop()
                else:
                    lb.close()
            except Exception:
                pass
        if wait and self.is_alive():
            self.join(0.5)

    def run(self):
        initialized = False
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            initialized = True
        except OSError:
            pass
        try:
            self._capture()
        finally:
            if initialized:
                comtypes.CoUninitialize()

    def _set_lb(self, lb):
        with self._lb_lock:
            self._lb = lb

    def _capture(self):
        lb = None; check = 0.0; said = False; self._was_connected = False
        while not self.stop_ev.is_set():
            if lb is not None and self.source == self.real_name:
                # A device rename must never feed our own output back into the speaker.
                self._set_lb(None)
                lb.close()
                lb = None
                self.source = ''
                self.last_sound = 0.0
                check = 0.0
                self.reset()
            if lb is None:
                cooldown = 0.4 if self._was_connected else 2.0
                if time.monotonic() - check < cooldown:
                    self.stop_ev.wait(0.1); continue
                check = time.monotonic()
                try:
                    from ds_audio import _dualsense_endpoint_flags
                    flags = _dualsense_endpoint_flags()
                    for name, dev in render_endpoints():
                        if 'DualSense' in name and name != self.real_name and flags.get(name, (None,))[0] is True:
                            lb = EndpointLoopback(dev); self._set_lb(lb); self.source = name; self._was_connected = True
                            if lb.ch < 2 or lb.rate != 48000:
                                self._set_lb(None)
                                lb.close(); lb = None; continue
                            if not said:
                                said = True; self.log(f'已接上虚拟手柄的扬声器声道：游戏原生的手柄扬声器音效会转到真手柄（{name}）')
                            break
                except Exception as exc:
                    self.error = str(exc); self._set_lb(None); lb = None
                continue
            try:
                x = lb.read()
            except Exception:                              # virtual pad went away
                self._set_lb(None)
                lb.close(); lb = None; self.source = ''; self.last_sound = 0.0; check = 0.0
                self.reset()
                continue
            if len(x):
                mono = (x[:, 0] + x[:, 1]) * 0.5
                pk = float(np.max(np.abs(mono)))
                self.peak = max(self.peak * 0.9, pk)
                if pk > 0.003:
                    self.last_sound = time.monotonic()
                with self.lock:
                    self.buf.append(mono.astype(np.float32)); self.n += len(mono)
            else:
                # 10 ms aligns with WASAPI engine period while idle instead of waking 200x/s
                self.stop_ev.wait(0.005 if self.sounding(0.5) else 0.01)
        if lb is not None:
            self._set_lb(None)
            lb.close()

