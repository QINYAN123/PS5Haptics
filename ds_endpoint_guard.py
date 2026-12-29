"""只修复选中手柄的端点音量与本进程会话，不接触默认设备或其他进程。"""
import ctypes
import math
import numbers
import os
import queue
import re
import threading
import winreg
from collections import Counter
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


class IChannelAudioVolume(IUnknown):
    _iid_ = GUID('{1C158861-B533-4B30-B1CF-E853E51C59B8}')
    _methods_ = [
        COMMETHOD([], HRESULT, 'GetChannelCount', (['out'], POINTER(wintypes.UINT))),
        COMMETHOD([], HRESULT, 'SetChannelVolume', (['in'], wintypes.UINT), (['in'], c_float), (['in'], c_void_p)),
        COMMETHOD([], HRESULT, 'GetChannelVolume', (['in'], wintypes.UINT), (['out'], POINTER(c_float))),
        COMMETHOD([], HRESULT, 'SetAllVolumes', (['in'], wintypes.UINT), (['in'], POINTER(c_float)), (['in'], c_void_p)),
        # 调用方必须传入足够长的输出数组，不让 comtypes 自动分配单个 float。
        COMMETHOD([], HRESULT, 'GetAllVolumes', (['in'], wintypes.UINT), (['in'], POINTER(c_float))),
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


def _identity(dev, name):
    from ds_audio import _audio_parent_chain, _classify_audio_parent
    chain = _audio_parent_chain(dev)
    return (_classify_audio_parent(chain), 'edge' in name.casefold() or any('PID_0DF2' in x.upper() for x in chain),
            any(_SONY_PAD.match(x) for x in chain))


def _pad_name(name):
    return isinstance(name, str) and 'dualsense' in name.casefold()


_USBIP_BUSES = frozenset(('USBIP', 'USBIP2', 'USBIP_WIN2', 'USBIP_VHCI', 'USBIP_VHCI_UDE'))
_USBIP_SERVICES = frozenset(('usbip2_ude', 'usbip_vhci', 'usbip_vhci_ude', 'usbip_win2', 'usbip_ude'))


def _is_usbip_virtual_chain(chain):
    """仅接受已核实的 Sony 手柄及明确白名单 USBIP 总线，缺失或无法核实时一律拒绝。"""
    from ds_audio import _classify_audio_parent
    if _classify_audio_parent(chain) is not True or not any(_SONY_PAD.match(node) for node in chain):
        return False
    nodes = [node.upper() for node in chain]
    denied = ('ORAY', 'VIGEM', 'VDVGE', 'ROOT\\SYSTEM\\')
    if any(tag in node for node in nodes for tag in denied):
        return False
    owned = False
    for node in nodes:
        # 仅匹配明确已知的 USBIP 总线/设备标识，避免子串碰撞放行伪造节点。
        bus, _, device = node.partition('\\')
        dev_part = device.split('\\', 1)[0]
        if bus in _USBIP_BUSES or (bus == 'ROOT' and dev_part in _USBIP_BUSES):
            owned = True
        if node.startswith('ROOT\\USB\\'):
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, 'SYSTEM\\CurrentControlSet\\Enum\\' + node) as key:
                    service, _ = winreg.QueryValueEx(key, 'Service')
            except OSError:
                return False
            if not isinstance(service, str) or service.strip().casefold() not in _USBIP_SERVICES:
                return False
            owned = True
    return owned


def _verified(endpoints, name, virtual):
    if not _pad_name(name):
        raise ValueError('拒绝非 DualSense 端点')
    matches = []
    for label, dev in endpoints:
        if not isinstance(label, str) or not label.strip():
            try:
                role, _, sony = _identity(dev, '')
            except Exception:
                role, sony = None, False
            if role is None or sony:
                raise ValueError('音频端点枚举不完整，拒绝调整')
        elif label.casefold() == name.casefold():
            matches.append((label, dev))
    if len(matches) != 1 or matches[0][0] != name:
        raise ValueError('端点不存在或同名，拒绝调整')
    dev = matches[0][1]
    if virtual:
        from ds_audio import _audio_parent_chain
        verified = _is_usbip_virtual_chain(_audio_parent_chain(dev))
    else:
        role, _, sony = _identity(dev, name)
        verified = role is False and sony
    if not verified:
        raise ValueError('未确认对应的 Sony DualSense USB 设备链，拒绝调整')
    return dev


def _unique_virtual(endpoints, physical):
    from ds_audio import _audio_parent_chain
    if any(not isinstance(name, str) or not name.strip() for name, _ in endpoints):
        return None
    names = Counter(name.casefold() for name, _ in endpoints)
    found = []
    for name, dev in endpoints:
        if not _pad_name(name) or dev is physical:
            continue
        if _is_usbip_virtual_chain(_audio_parent_chain(dev)):
            found.append((name, dev))
    if len(found) == 1 and names[found[0][0].casefold()] == 1:
        return found[0][1]
    return None


def _mono_audio():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Multimedia\Audio') as key:
            value, kind = winreg.QueryValueEx(key, 'AccessibilityMonoMixState')
        return kind == winreg.REG_DWORD and value == 1
    except FileNotFoundError:
        return False


def _is_real_number(value):
    return isinstance(value, numbers.Real) and not isinstance(value, bool) and math.isfinite(value)


def _scalar(value):
    if not _is_real_number(value) or not 0 <= value <= 1:
        raise ValueError('音量标量无效')
    return float(value)


def _attempt(label, fn, note):
    try:
        return fn()
    except Exception as exc:
        note(f'{label}：{exc}')
        return None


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


def _mark(result, kind, action):
    result.actions.append(kind + action)
    result.fixed = True
    if kind == '本进程会话':
        result.session_fixed = True
    elif kind == '虚拟手柄':
        result.virtual_fixed = True


def _levels(volume, kind, note, adjust=None):
    """只读查询；只有修复路径提供写入回调，单项失败不影响其余通道。"""
    session = kind == '本进程会话'
    muted = _attempt(kind + '静音', lambda: bool(volume.GetMute()), note)
    old = _attempt(kind + '主音量', lambda: _scalar(volume.GetMasterVolume() if session
                                                   else volume.GetMasterVolumeLevelScalar()), note)
    if muted and adjust:
        adjust(kind, '已取消静音', lambda: volume.SetMute(False, None))
    if old is not None and adjust:
        def write():
            setter = volume.SetMasterVolume if session else volume.SetMasterVolumeLevelScalar
            setter(1.0, None)
        adjust(kind, f'音量 {old:.0%} → 100%', write, old)
    return muted, old


def _channel_levels(volume, kind, note, adjust=None):
    session = kind == '本进程会话'
    count = _attempt(kind + '声道数', volume.GetChannelCount, note)
    if count is None:
        return []
    if type(count) is not int or not 0 <= count <= 256:
        note(kind + '声道数无效')
        return []
    levels = []
    for i in range(count):
        label = f'{kind}声道 {i + 1}'
        def read():
            getter = volume.GetChannelVolume if session else volume.GetChannelVolumeLevelScalar
            return _scalar(getter(i))
        old = _attempt(label, read, note)
        levels.append(old)
        if old is not None and adjust:
            def write():
                setter = volume.SetChannelVolume if session else volume.SetChannelVolumeLevelScalar
                setter(i, 1.0, None)
            adjust(kind, f'声道 {i + 1} 音量 {old:.0%} → 100%', write, old)
    return levels


def _fix_endpoint_channels(volume, kind, result, adjust):
    return _channel_levels(volume, kind, result.note_error, adjust)


def _sessions(dev, pid, note, visit):
    def scan():
        sessions = _activate(dev, IAudioSessionManager2).GetSessionEnumerator()
        for i in range(sessions.GetCount()):
            def one():
                session = sessions.GetSession(i)
                control = session.QueryInterface(IAudioSessionControl2)
                owner = wintypes.DWORD()
                # 普通 GetProcessId 只返回 PID，跨进程会话也可能给出本进程的 PID。
                # 保留 HRESULT，只接受 S_OK，避免顺便调整其他进程的会话。
                hr = control._IAudioSessionControl2__com_GetProcessId(byref(owner))
                if hr == 0 and owner.value == pid:
                    visit(session)
            _attempt(f'会话 {i}', one, note)
    _attempt('会话枚举', scan, note)


def _session_levels(session, note, adjust=None):
    kind = '本进程会话'
    simple = _attempt('会话主音量接口', lambda: session.QueryInterface(ISimpleAudioVolume), note)
    muted, old = _levels(simple, kind, note, adjust) if simple is not None else (None, None)
    channel = _attempt('会话声道接口', lambda: session.QueryInterface(IChannelAudioVolume), note)
    levels = _channel_levels(channel, kind, note, adjust) if channel is not None else []
    return muted, old, levels


def _scan(result, virtual_name, pid, limit, active, auto_virtual):
    en = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_ALL)
    endpoints = render_endpoints(en)
    dev = _verified(endpoints, result.endpoint, False)
    result.checked = True
    note = result.note_error

    def adjust(kind, action, write, old=None):
        if (old is None or old < limit) and active():
            try:
                write()
                _mark(result, kind, action)
            except Exception as exc:
                note(f'{kind}{action} 失败：{exc}')

    def fix_endpoint(dev, kind):
        before = len(result.actions)
        volume = _attempt(kind + '音量接口', lambda: _activate(dev, IAudioEndpointVolume), note)
        if volume is not None:
            muted, old = _levels(volume, kind, note, adjust)
            if kind == '物理手柄':
                result.was_muted, result.old_volume = bool(muted), old
            _fix_endpoint_channels(volume, kind, result, adjust)
        _sessions(dev, pid, note, lambda session: _session_levels(session, note, adjust))
        if kind == '虚拟手柄' and len(result.actions) > before:
            result.virtual_fixed = True

    fix_endpoint(dev, '物理手柄')
    warnings = []
    if _attempt('读取 Windows 单声道设置', _mono_audio, note):
        warnings.append('请关闭 Windows 单声道音频：四声道混音可能使握把无震动')
    try:
        channels, rate = _mix_format(dev)
        if (channels, rate) != (4, 48000):
            warnings.append(f'共享混音格式是 {channels} 声道/{rate} Hz，预期 4 声道/48000 Hz')
    except Exception as exc:
        warnings.append(f'未能读取混音格式：{exc}')
    result.channel_warning = '；'.join(warnings)
    if active() and (virtual_name or auto_virtual):
        vdev = _verified(endpoints, virtual_name, True) if virtual_name else _unique_virtual(endpoints, dev)
        if vdev is not None:
            fix_endpoint(vdev, '虚拟手柄')


def _with_com(fn, note):
    initialized = False
    try:
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            initialized = True
        except OSError as exc:
            if (getattr(exc, 'winerror', 0) or getattr(exc, 'hresult', 0) or 0) & 0xffffffff != 0x80010106:
                raise
        fn()
    except Exception as exc:
        note(str(exc))
    finally:
        if initialized:
            _attempt('释放 COM', comtypes.CoUninitialize, note)


def _inspect(endpoints, pid, note_error):
    en = comtypes.CoCreateInstance(CLSID_MMDeviceEnumerator, IMMDeviceEnumerator, comtypes.CLSCTX_ALL)
    for name, dev in render_endpoints(en):
        identity = _attempt(name + '设备链', lambda: _identity(dev, name), note_error)
        role, edge, sony = identity if identity else (None, False, False)
        if not sony and not _pad_name(name):
            continue
        ep = dict(name=name, is_virtual=role, is_edge=edge, sony_usb=sony, muted=None, master_volume=None,
                  channel_volumes=[], mix_channels=None, mix_rate=None, session_muted=None,
                  session_volume=None, session_channels=[], error='')
        endpoints.append(ep)
        errors = []
        volume = _attempt('端点音量接口', lambda: _activate(dev, IAudioEndpointVolume), errors.append)
        if volume is not None:
            ep['muted'], ep['master_volume'] = _levels(volume, '端点', errors.append)
            ep['channel_volumes'] = _channel_levels(volume, '端点', errors.append)
        fmt = _attempt('共享混音格式', lambda: _mix_format(dev), errors.append)
        if fmt:
            ep['mix_channels'], ep['mix_rate'] = fmt

        def record(session):
            # 同一 PID 可能有多个会话；保留任何静音及各通道的最低音量以免漏报。
            muted, old, levels = _session_levels(session, errors.append)
            if muted is not None:
                ep['session_muted'] = bool(ep['session_muted'] or muted)
            if old is not None:
                ep['session_volume'] = old if ep['session_volume'] is None else min(old, ep['session_volume'])
            dst = ep['session_channels']
            dst.extend([None] * (len(levels) - len(dst)))
            for i, level in enumerate(levels):
                if level is not None and (dst[i] is None or level < dst[i]):
                    dst[i] = level

        _sessions(dev, pid, errors.append, record)
        ep['error'] = '；'.join(errors)


def inspect_dualsense_audio(pid=None):
    """只取数：不创建音频流、切换设备、改音量或写入注册表。"""
    errors = []
    report = {'mono_audio': bool(_attempt('读取 Windows 单声道设置', _mono_audio, errors.append)),
              'endpoints': [], 'error': ''}
    def scan():
        owner = os.getpid() if pid is None else int(pid)
        if owner <= 0:
            raise ValueError('无效进程标识')
        _inspect(report['endpoints'], owner, errors.append)
    _with_com(scan, errors.append)
    report['error'] = '；'.join(errors)
    return report


def _ensure(endpoint_name, virtual_name, pid, min_volume, active, auto_virtual=False):
    result = EndpointFixResult(endpoint_name)
    try:
        if not _pad_name(endpoint_name):
            raise ValueError('拒绝非 DualSense 端点')
        if not _is_real_number(min_volume) or not 0 <= min_volume <= 1:
            raise ValueError('音量阈值必须在 0 到 1 之间')
        owner = os.getpid()
        if pid is not None and int(pid) != owner:
            raise ValueError('仅允许调整当前进程音频会话')
        pid = owner
        if active():
            _with_com(lambda: _scan(result, virtual_name, pid, min_volume, active, auto_virtual), result.note_error)
    except Exception as exc:
        result.note_error(exc)
    return result


def ensure_dualsense_ready(endpoint_name, virtual_name=None, pid=None, min_volume=0.99, auto_virtual=False):
    return _ensure(endpoint_name, virtual_name, pid, min_volume, lambda: True, auto_virtual)


class DualSenseEndpointGuard:
    """poll 由同一个生产线程调用；工作线程独占 COM，队列中只传普通数据。"""
    def __init__(self):
        self._key = None
        self._generation = 0
        self._due = 0.0
        self._busy = False
        self._results = queue.SimpleQueue()
        self.last_result = None
        self._closed = False

    def check_now(self, endpoint_name, virtual_name=None):
        return ensure_dualsense_ready(endpoint_name, virtual_name)

    def invalidate(self):
        """撤销旧设备上的在途检查，同名重连也必须重新枚举。"""
        self._generation += 1
        self._key = None
        self.last_result = None
        self._due = 0.0

    def close(self):
        self._closed = True
        self.invalidate()

    def _work(self, generation, key):
        def active():
            return not self._closed and self._generation == generation
        try:
            name, virtual, auto = key
            result = _ensure(name, virtual, None, 0.99, active, auto_virtual=auto)
        except Exception as exc:
            result = EndpointFixResult(key[0], error=str(exc))
        self._results.put((generation, result))

    def poll(self, now, endpoint_name, virtual_name=None, interval=3.0, auto_virtual=False):
        if self._closed:
            return None
        key = (endpoint_name, virtual_name, bool(auto_virtual and not virtual_name))
        if key != self._key:
            self._key = key
            self.last_result = None
            self._generation += 1
            self._due = now
        ready = None
        if self._busy:
            try:
                generation, result = self._results.get_nowait()
            except queue.Empty:
                return None
            self._busy = False
            if generation == self._generation:
                self.last_result = result
                if result.fixed or result.channel_warning or result.error:
                    ready = result
        if endpoint_name and now >= self._due:
            self._due = now + max(0.01, interval)
            self._busy = True
            try:
                threading.Thread(target=self._work, args=(self._generation, key), daemon=True).start()
            except RuntimeError as exc:
                self._busy = False
                ready = self.last_result = EndpointFixResult(endpoint_name, error=str(exc))
        return ready
