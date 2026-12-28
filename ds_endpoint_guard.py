"""只修复选中手柄的端点音量与本进程会话，不接触默认设备或其他进程。"""
import ctypes
import os
import queue
import re
import threading
from ctypes import POINTER, byref, c_float, c_void_p, wintypes
from dataclasses import dataclass, field

import comtypes
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

from audio_sessions import IAudioSessionControl2, IAudioSessionManager2
from audio_volume import IAudioEndpointVolume
from proc_loopback import IAudioClient, WAVEFORMATEX
from pad_speaker import CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, render_endpoints


class ISimpleAudioVolume(IUnknown):
    _iid_ = GUID('{87CE5498-68D6-44E5-9215-6DA47EF883D8}')
    _methods_ = [
        COMMETHOD([], HRESULT, 'SetMasterVolume', (['in'], c_float), (['in'], c_void_p)),
        COMMETHOD([], HRESULT, 'GetMasterVolume', (['out'], POINTER(c_float))),
        COMMETHOD([], HRESULT, 'SetMute', (['in'], wintypes.BOOL), (['in'], c_void_p)),
        COMMETHOD([], HRESULT, 'GetMute', (['out'], POINTER(wintypes.BOOL))),
    ]


@dataclass
class EndpointFixResult:
    endpoint: str
    checked: bool = False
    was_muted: bool = False
    old_volume: float | None = None
    session_fixed: bool = False
    virtual_fixed: bool = False
    fixed: bool = False
    actions: list = field(default_factory=list)
    channel_warning: str = ''
    error: str = ''

    def summary_zh(self):
        info = self.actions + [s for s in (self.channel_warning, self.error) if s]
        return f'{self.endpoint}：' + ('；'.join(info) if info else '无需调整')

    def note_error(self, error):
        self.error = '；'.join(filter(None, (self.error, str(error))))


_SONY_PAD = re.compile(r'^USB\\VID_054C&PID_(?:0CE6|0DF2)(?:&|\\|$)', re.I)


def _verified(endpoints, name, virtual):
    from ds_audio import _audio_parent_chain, _endpoint_flags
    if not isinstance(name, str) or 'dualsense' not in name.casefold():
        raise ValueError('拒绝非 DualSense 端点')
    matches = [dev for label, dev in endpoints if label == name]
    if len(matches) != 1:
        raise ValueError('端点不存在或同名，拒绝调整')
    dev = matches[0]
    if _endpoint_flags(dev, name)[0] is not virtual:
        raise ValueError('端点物理/虚拟身份不符或未知')
    # 友好名称可被任意重命名；再认 USB 硬件标识，绝不凭显示名称改音箱。
    if not any(_SONY_PAD.match(node) for node in _audio_parent_chain(dev)):
        raise ValueError('未确认 Sony DualSense USB 硬件标识')
    return dev


def _activate(dev, interface):
    return dev.Activate(byref(interface._iid_), comtypes.CLSCTX_ALL, None).QueryInterface(interface)


def _mix_format(dev):
    # 音量控制常只有一个声道；只有共享混音格式能反映实际的四路输出。
    client = _activate(dev, IAudioClient)
    ptr = client.GetMixFormat()
    if not ptr:
        raise ValueError('WASAPI 混音格式为空')
    try:
        fmt = WAVEFORMATEX.from_address(ptr)
        return int(fmt.nChannels), int(fmt.nSamplesPerSec)
    finally:
        ctypes.windll.ole32.CoTaskMemFree(c_void_p(ptr))


def _levels(volume, kind, limit, result, active):
    session = kind == '本进程会话'
    muted = bool(volume.GetMute())
    old = float(volume.GetMasterVolume() if session else volume.GetMasterVolumeLevelScalar())
    if kind == '物理手柄':
        result.was_muted, result.old_volume = muted, old

    def mark(action):
        result.actions.append(kind + action)
        result.fixed = True
        if session:
            result.session_fixed = True
        elif kind == '虚拟手柄':
            result.virtual_fixed = True

    if muted and active():
        volume.SetMute(False, None)
        mark('已取消静音')
    if old < limit and active():
        setter = volume.SetMasterVolume if session else volume.SetMasterVolumeLevelScalar
        setter(1.0, None)
        mark(f'音量 {old:.0%} → 100%')


def _scan(result, virtual_name, pid, limit, active):
    en = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_ALL)
    endpoints = render_endpoints(en)
    dev = _verified(endpoints, result.endpoint, False)
    volume = _activate(dev, IAudioEndpointVolume)
    _levels(volume, '物理手柄', limit, result, active)
    result.checked = True
    try:
        channels, rate = _mix_format(dev)
        if (channels, rate) != (4, 48000):
            result.channel_warning = f'共享混音格式是 {channels} 声道/{rate} Hz，预期 4 声道/48000 Hz'
    except Exception as exc:
        result.channel_warning = f'未能读取混音格式：{exc}'
    try:
        sessions = _activate(dev, IAudioSessionManager2).GetSessionEnumerator()
        for index in range(sessions.GetCount()):
            try:
                session = sessions.GetSession(index)
                if session.QueryInterface(IAudioSessionControl2).GetProcessId() == pid:
                    _levels(session.QueryInterface(ISimpleAudioVolume), '本进程会话', limit, result, active)
            except Exception as exc:
                result.note_error(f'会话 {index}：{exc}')
    except Exception as exc:
        result.note_error(f'会话枚举：{exc}')
    if virtual_name and active():
        vdev = _verified(endpoints, virtual_name, True)
        _levels(_activate(vdev, IAudioEndpointVolume), '虚拟手柄', limit, result, active)


def _ensure(endpoint_name, virtual_name, pid, min_volume, active):
    result = EndpointFixResult(endpoint_name)
    initialized = False
    try:
        if not isinstance(endpoint_name, str) or 'dualsense' not in endpoint_name.casefold():
            raise ValueError('拒绝非 DualSense 端点')
        if not 0 <= min_volume <= 1:
            raise ValueError('音量阈值必须在 0 到 1 之间')
        pid = os.getpid() if pid is None else int(pid)
        if pid <= 0:
            raise ValueError('无效进程标识')
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            initialized = True
        except OSError as exc:
            if (getattr(exc, 'winerror', 0) or getattr(exc, 'hresult', 0) or 0) & 0xffffffff != 0x80010106:
                raise
        # COM 指针仅留在子函数栈帧；异常也在反初始化前退出 except 子句。
        if active():
            _scan(result, virtual_name, pid, min_volume, active)
    except Exception as exc:
        result.note_error(exc)
    finally:
        if initialized:
            try:
                comtypes.CoUninitialize()
            except Exception as exc:
                result.note_error(exc)
    return result


def ensure_dualsense_ready(endpoint_name, virtual_name=None, pid=None, min_volume=0.99):
    return _ensure(endpoint_name, virtual_name, pid, min_volume, lambda: True)


class DualSenseEndpointGuard:
    """poll 由同一个生产线程调用；工作线程独占 COM，队列中只传普通数据。"""
    def __init__(self):
        self._key = None
        self._generation = 0
        self._due = 0.0
        self._busy = False
        self._results = queue.SimpleQueue()
        self._closed = False

    def check_now(self, endpoint_name, virtual_name=None):
        return ensure_dualsense_ready(endpoint_name, virtual_name)

    def invalidate(self):
        """撤销旧设备上的在途检查，同名重连也必须重新枚举。"""
        self._generation += 1
        self._key = None
        self._due = 0.0

    def close(self):
        self._closed = True
        self.invalidate()

    def _work(self, generation, key):
        def active():
            return not self._closed and self._generation == generation
        try:
            result = _ensure(*key, None, 0.99, active)
        except Exception as exc:
            result = EndpointFixResult(key[0], error=str(exc))
        self._results.put((generation, result))

    def poll(self, now, endpoint_name, virtual_name=None, interval=3.0):
        if self._closed:
            return None
        key = (endpoint_name, virtual_name)
        if key != self._key:
            self._key = key
            self._generation += 1
            self._due = now
        ready = None
        if self._busy:
            try:
                generation, result = self._results.get_nowait()
            except queue.Empty:
                return None
            self._busy = False
            if generation == self._generation and result.fixed:
                ready = result
        if endpoint_name and now >= self._due:
            self._due = now + max(0.01, interval)
            self._busy = True
            try:
                threading.Thread(target=self._work, args=(self._generation, key), daemon=True).start()
            except RuntimeError:
                self._busy = False
        return ready
