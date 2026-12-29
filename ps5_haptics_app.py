"""PS5 手柄 · 声音触感 1.7

Game audio (WASAPI loopback of the output device) -> impact DSP -> DualSense
voice-coil grips (USB audio ch3/ch4) + trigger vibration (HID 0x26). Wired USB only.
"""
from __future__ import annotations
import os
# numpy's OpenBLAS reserved ~1.7 GB (a buffer per CPU thread) that slowly became resident;
# our maths is tiny, one thread is plenty. Must be set before numpy is imported.
for _v in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS', 'NUMEXPR_NUM_THREADS'):
    os.environ.setdefault(_v, '1')
import collections, ctypes as C, json, math, pathlib, queue, shutil, sys, threading, time, traceback
from ctypes import wintypes as W
import tkinter as tk
import numpy as np
import pyaudiowpatch as pa
from scipy.signal import butter
from ds_audio import HapticOut, RATE, pa_new, pa_end, pa_open, rescan, close_stream
from ds_hid import DualSenseHID, PID_EDGE, RECONNECT_SECONDS, find_path, effect_vibration, effect_off, effect_zones
import trigger_presets
from selfcheck import TL_KEYS
from haptic_dsp import FastSOS, HapticEngine, HOP, GRIP_PROFILES, TRIGGER_PROFILES, RawSpeaker, SPEAKER_MODES, SPEAKER_MODE_ALIAS, HAPTIC_STYLES
from button_haptics import ButtonClicks
from ds_endpoint_guard import DualSenseEndpointGuard
from ww_combat_haptics import WWCombatHaptics
from game_caps import GameCaps, NOT_GAMES
from pad_input import InputFilter, ButtonMap, KeyOutput, MacroRunner
from ps_screenshot import PSScreenshot, mask_ps_button, DEFAULT_MODE as SHOT_DEFAULT_MODE
from voice_gate import suppression_enabled
from takeover import VirtualDS4, VirtualX360, Isolation, IsolationUnavailable, RumbleCoil, fuse, FUSION_ALIAS
from xds import HostStartupCancelled, VirtualDualSense
from event_fx import EventFX, LightHint, load_config as load_event_fx
from ww_vision import WWVision
from ww_window import is_wuthering_waves_path
from ww_scene import Scene
from ww_bike import BoostResistance, DIVE_EFFECT
from ww_mech import mech_trigger_effects
from ww_rules import STATE_TRIGGERS, HINT_RULES, MECH_RULE_NAMES, hint_enabled
from speaker_cue import CustomWavSpeaker

ROOT = pathlib.Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else pathlib.Path(__file__).resolve().parent
CONFIG = ROOT / 'config.json'
NATIVE_SPK_BASE = 1.0
DEFAULTS = {'grip_profile': '均衡', 'trigger_profile': '均衡冲击', 'grip_gain': 1.0, 'trigger_gain': 1.0,
            'skip_center': True, 'foreground_exe': '', 'source_hint': '',
            'mode': '原生透传', 'fusion': '叠加', 'trigger_mode': '自动', 'rumble_gain': 1.0, 'speaker_mode': '特殊事件', 'speaker_eq': '原味', 'speaker_volume': 0.8, 'speaker_gain': 1.5, 'haptic_style': '游戏', 'ww_defaults_ver': 5, 'ww_fx': True, 'ww_enabled': True,
            'cinema_rumble': 1.0, 'cinema_kick': 1.0, 'cinema_trigger': 1.0, 'music_kick': 1.0, 'music_tick': 1.0, 'music_trigger': 1.0, 'record_native': False, 'event_fx': True,
            'trigger_press_gate': True, 'ps_screenshot': False, 'ps_screenshot_mode': SHOT_DEFAULT_MODE, 'pad_layout': '自动识别',
            **trigger_presets.scene_defaults(), 'user_games': [],
            'speaker_suppress_music': False, 'input_edge_trace': False, 'ww_window_guard': True,
            'ww_menu_guard': True, 'ww_renodx_auto': True, 'ww_hdr_drop_recovery': True,
            'ww_capture_backend': 'auto', 'ww_hdr_mode': 'auto', 'ww_hdr_ui_nits': 0,
            'ww_concerto_fx': True, 'ww_combat_detection': True, 'ww_boss_fx': True,
            'ww_freeze_compensation': True, 'ww_lightbar_hint': True,
            'ww_combat_fx': True, 'ww_resonance_fx': True, 'auto_unmute_pad': True,
            'ww_mech_fx': True, 'ww_speaker_chime': False, 'ww_speaker_voice': False,
            'ww_vision': True, 'ww_skill_icons': True, 'ww_skill_shadow': False, 'ww_click_gate': True, 'ww_bike_swap': True, 'ww_bike_audio': True, 'game_profiles': True, 'capture': '自动', 'speaker_scene': True}


WW_EXE = 'client-win64-shipping.exe'
WW_ENHANCEMENTS = ('ww_skill_icons', 'ww_freeze_compensation', 'ww_concerto_fx',
                   'ww_combat_detection', 'ww_boss_fx', 'ww_lightbar_hint')
WW_V250_ENHANCEMENTS = ('ww_mech_fx', 'ww_speaker_chime', 'ww_speaker_voice')

WW_V270_ENHANCEMENTS = ('ww_combat_fx', 'ww_resonance_fx', 'auto_unmute_pad')

_VALID_MODES = ('原生透传', '接管', 'Xbox', '普通')
_VALID_FUSIONS = ('叠加', '替换', '纯用游戏', '关闭', '融合', '仅声音触感', '仅游戏震动')
_VALID_TRIGGER_MODES = ('自动', '叠加', '替换', '纯用游戏', '关闭')
_VALID_CAPTURES = ('自动', '仅游戏进程', '锁定进程', '系统混音')
_VALID_PAD_LAYOUTS = ('自动识别', 'PS5 标准', 'PS5 精英')
_VALID_SHOT_MODES = ('系统截图', 'Game Bar', 'Steam (F12)', '直接保存')
_VALID_SPEAKER_OUTPUTS = ('扬声器', '耳机孔')
_VALID_WW_BACKENDS = ('auto', 'dxgi', 'wgc')
_VALID_WW_HDR_MODES = ('auto', 'off', 'fp16')

_ENUM_KEYS = {
    'mode': _VALID_MODES,
    'fusion': _VALID_FUSIONS,
    'custom_fusion': _VALID_FUSIONS,
    'trigger_mode': _VALID_TRIGGER_MODES,
    'custom_trigger_mode': _VALID_TRIGGER_MODES,
    'grip_profile': tuple(GRIP_PROFILES),
    'trigger_profile': tuple(TRIGGER_PROFILES),
    'haptic_style': tuple(HAPTIC_STYLES),
    'speaker_output': _VALID_SPEAKER_OUTPUTS,
    'capture': _VALID_CAPTURES,
    'pad_layout': _VALID_PAD_LAYOUTS,
    'ps_screenshot_mode': _VALID_SHOT_MODES,
    'ww_capture_backend': _VALID_WW_BACKENDS,
    'ww_hdr_mode': _VALID_WW_HDR_MODES,
    'trig_preset_L': trigger_presets.NAMES,
    'trig_preset_R': trigger_presets.NAMES,
}

_NONNEG_GAINS = {
    'grip_gain', 'trigger_gain', 'rumble_gain',
    'cinema_rumble', 'cinema_kick', 'cinema_trigger',
    'music_kick', 'music_tick', 'music_trigger',
    'button_gain', 'grip_left_gain', 'grip_right_gain',
    'trigger_left_gain', 'trigger_right_gain',
}

_BOOL_KEYS = {
    k for k, v in DEFAULTS.items() if isinstance(v, bool)
} | {
    'button_haptics', 'trigger_haptics', 'stick_haptics', 'touch_haptics',
    'suppress_background', 'volume_comp', 'swap_grips',
}


def _is_finite_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(float(value))


def _sanitize_key_value(key, value):
    """校验单个配置键值；返回 (是否有效, 规范化后的值)。"""
    if key in _BOOL_KEYS:
        return (isinstance(value, bool), value)
    if key in ('speaker_mode', 'custom_speaker_mode'):
        if not isinstance(value, str):
            return False, None
        norm = SPEAKER_MODE_ALIAS.get(value, value)
        return (norm in SPEAKER_MODES, norm)
    if key in _ENUM_KEYS:
        if not isinstance(value, str):
            return False, None
        return (value in _ENUM_KEYS[key], value)
    if key == 'ww_hdr_ui_nits':
        if not _is_finite_number(value):
            return False, None
        num = float(value)
        if num == 0.0 or 40.0 <= num <= 1000.0:
            return True, int(num) if num == 0.0 else num
        return False, None
    if key == 'speaker_volume':
        if not _is_finite_number(value):
            return False, None
        return True, max(0.0, min(1.0, float(value)))
    if key == 'speaker_gain':
        if not _is_finite_number(value):
            return False, None
        return True, max(0.1, min(8.0, float(value)))
    if key == 'ww_defaults_ver':
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return False, None
        return True, value
    if key in _NONNEG_GAINS:
        if not _is_finite_number(value):
            return False, None
        num = float(value)
        return (num >= 0.0, num)
    for param, (lo, hi) in trigger_presets.RANGES.items():
        if key in (trigger_presets.key(param, 'L'), trigger_presets.key(param, 'R')):
            if not _is_finite_number(value):
                return False, None
            return True, max(lo, min(hi, int(round(float(value)))))
    if key == 'user_games':
        if not isinstance(value, list):
            return False, None
        cards = []
        for item in value:
            if not isinstance(item, dict) or not isinstance(item.get('exe'), str) or not item['exe'].strip():
                continue
            card = dict(item, exe=item['exe'].strip())
            if 'settings' in card and not isinstance(card['settings'], dict):
                card['settings'] = {}
            cards.append(card)
        return True, cards
    if key in DEFAULTS and isinstance(DEFAULTS[key], str):
        return (isinstance(value, str), value)
    return True, value


def sanitize_config(raw):
    """逐键类型与范围容错校验：保留未知键，仅将坏键回退默认，绝不连坐好键。"""
    if not isinstance(raw, dict):
        return dict(DEFAULTS)
    cleaned = {}
    for k, v in raw.items():
        if k == 'scenes':
            if isinstance(v, dict):
                scenes_clean = {}
                for sc_name, sc_val in v.items():
                    if not isinstance(sc_val, dict):
                        continue
                    sub = {}
                    for sk, sv in sc_val.items():
                        ok, norm = _sanitize_key_value(sk, sv)
                        if ok:
                            sub[sk] = norm
                    scenes_clean[sc_name] = sub
                cleaned['scenes'] = scenes_clean
            continue
        if k in DEFAULTS:
            ok, norm = _sanitize_key_value(k, v)
            cleaned[k] = norm if ok else DEFAULTS[k]
        else:
            ok, norm = _sanitize_key_value(k, v)
            if ok:
                cleaned[k] = norm
    return {**DEFAULTS, **cleaned}


def _atomic_replace(src, dst):
    """Windows 下原子替换偶发杀软/索引器瞬态占用（WinError 5/32），短退避重试。"""
    for attempt in range(6):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.02 * (attempt + 1))


def save_config(cfg, path=CONFIG):
    """原子保存配置文件：写前验证并备份有效旧文件为 .bak，写入 tmp 并 fsync 后原子替换。"""
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        try:
            old = json.loads(path.read_text('utf-8-sig'))
            if isinstance(old, dict):
                bak = path.with_name(path.name + '.bak')
                bak_tmp = path.with_name(path.name + '.bak.tmp')
                shutil.copy2(path, bak_tmp)
                _atomic_replace(bak_tmp, bak)
        except (OSError, ValueError):
            pass
    payload = json.dumps(cfg, ensure_ascii=False, indent=2)
    tmp = path.with_suffix('.json.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    _atomic_replace(tmp, path)


def migrate_config(cfg):
    """在合并默认值前升级旧配置，保留后续手动调整。"""
    version = cfg.get('ww_defaults_ver')
    if not isinstance(version, int) or isinstance(version, bool) or version < 2:
        cfg.update(dict.fromkeys(WW_ENHANCEMENTS, True), ww_defaults_ver=2)
        version = 2
    if version < 3:
        cfg.update(dict.fromkeys(WW_V250_ENHANCEMENTS, True), ww_defaults_ver=3)
    if version < 4:
        cfg.update(dict.fromkeys(WW_V270_ENHANCEMENTS, True), ww_defaults_ver=4)
    if version < 5:
        cfg.update(ww_defaults_ver=5, ww_speaker_chime=False, ww_speaker_voice=False)
        scenes = cfg.get('scenes')
        for section in [cfg, *(scenes.values() if isinstance(scenes, dict) else ())]:
            if isinstance(section, dict):
                for key in ('speaker_mode', 'custom_speaker_mode'):
                    if section.get(key) in ('仅技能提示音', '技能提示音'):
                        section[key] = '特殊事件'
    cfg.pop('pbz_fx', None)
    cfg.pop('pbz_log_dir', None)
    return cfg


def load_config(path=CONFIG):
    path = pathlib.Path(path)
    raw = None
    for candidate in (path, path.with_name(path.name + '.bak')):
        try:
            parsed = json.loads(candidate.read_text('utf-8-sig'))
            if isinstance(parsed, dict):
                raw = parsed
                break
        except (OSError, ValueError):
            continue
    if raw is None:
        return dict(DEFAULTS)
    cfg = migrate_config(raw.copy())
    if cfg != raw:
        try:
            save_config(cfg, path)
        except OSError:
            pass
    return sanitize_config(cfg)


# 持续不变的原生震动可能来自游戏漏发的停止指令。
STUCK_TRIGGER_S, STUCK_MOTOR_S, STUCK_WAVE_S, QUIET_EVENTS_S = 3.0, 5.0, 6.0, 4.0
WAVE_WINDOW_SAMPLES = RATE // 10


class StuckGuard:
    def __init__(self, log):
        self.log = log; self.seen = {}; self.said = set(); self.stamps = {}
        self.reset_wave()

    def reset_wave(self):
        self.wave_since = None
        self.wave_reference = None
        self.wave_blocks = []
        self.wave_samples = 0
        self.wave_muted = False

    def reset(self):
        self.seen.clear()
        self.said.clear()
        self.stamps.clear()
        self.reset_wave()

    def _say(self, what):
        if what not in self.said:
            self.said.add(what); self.log(f'检测到游戏的{what}疑似卡住，已自动松开；游戏换成新的效果时恢复。')

    def _refreshed(self, key, stamp):
        """若传入的到达序号持续递增，说明游戏正在主动刷新同一效果，重置停滞计时。"""
        if stamp is None:
            return False
        seq = stamp[0]
        if seq > 0 and self.stamps.get(key) != seq:
            self.stamps[key] = seq
            return True
        return False

    def held(self, key, value, now):
        last = self.seen.get(key)
        if last is None or last[0] != value:
            self.seen[key] = (value, now); return 0.0
        return now - last[1]

    def trigger(self, side, eff, now, *, stamp=None):
        key = 'trig' + side
        if self._refreshed(key, stamp):
            self.seen[key] = (eff, now)
            return eff
        t = self.held(key, eff, now)
        if eff is not None and eff[0] == 0x26 and t > STUCK_TRIGGER_S:
            self._say('扳机震动'); return None
        return eff

    def motors(self, l, r, now, timeout=STUCK_MOTOR_S, *, stamp=None):
        if self._refreshed('motor', stamp):
            self.seen['motor'] = ((l, r), now)
            return l, r
        t = self.held('motor', (l, r), now)
        if (l or r) and t >= timeout:
            self._say('马达震动'); return 0, 0
        return l, r

    def wave(self, left, right, last_event, now):
        """Watch the raw native coil signal, before it is mixed with other vibration."""
        if last_event and now - last_event <= QUIET_EVENTS_S:
            self.reset_wave()
            return False
        self.wave_blocks.append((left.copy(), right.copy()))
        self.wave_samples += len(left)
        if self.wave_samples < WAVE_WINDOW_SAMPLES:
            return self.wave_muted
        signature = []
        for blocks in zip(*self.wave_blocks):
            signal = np.concatenate(blocks)
            magnitude = np.abs(signal)
            peak = float(magnitude.max())
            level = float(magnitude.mean())
            # For a sine, total travel per second is 4 * amplitude * frequency.
            # Also track mean magnitude to distinguish pulses with different duty cycles.
            rate = (float(np.abs(np.diff(signal)).sum()) * RATE / (4 * peak * len(signal))
                    if peak >= 0.05 else 0.0)
            signature.append((peak, level, rate))
        self.wave_blocks.clear()
        self.wave_samples = 0
        if max(channel[0] for channel in signature) < 0.15:
            self.reset_wave()
            return False
        # Compare with the first window so a slow sweep can rearm the guard.
        if self.wave_reference is None or any(
            abs(current - original) > max(floor, relative * original)
            for channel, reference in zip(signature, self.wave_reference)
            for current, original, floor, relative in zip(channel, reference,
                                                          (0.025, 0.025, 12.0), (0.08, 0.12, 0.15))
        ):
            self.wave_reference = signature
            self.wave_since = now
            self.wave_muted = False
        elif now - self.wave_since >= STUCK_WAVE_S:
            self.wave_muted = True
            self._say('原生握把震动')
        return self.wave_muted


# per-game tuning applied while that game is in the foreground
GAME_PROFILES = {
    WW_EXE: {'name': '鸣潮', 'rumble_scale': 1.0, 'duck': 0.25, 'grip_profile': '细节丰富', 'vision': True},
}


def foreground_window():
    get_window = C.windll.user32.GetForegroundWindow
    get_window.restype = W.HWND
    return get_window()


def foreground_process(hwnd=None):
    u = C.windll.user32; k = C.windll.kernel32
    hwnd = hwnd or foreground_window()
    pid = W.DWORD(); u.GetWindowThreadProcessId(W.HWND(hwnd), C.byref(pid))
    k.OpenProcess.restype = W.HANDLE
    h = k.OpenProcess(0x1000, False, pid.value)
    if not h:
        # protected processes (anti-cheat) may refuse even limited queries: fall back to the title
        title = C.create_unicode_buffer(256); u.GetWindowTextW(W.HWND(hwnd), title, 256)
        return pid.value, WW_EXE if ('鸣潮' in title.value or 'Wuthering' in title.value) else ''
    try:
        buf = C.create_unicode_buffer(1024); n = W.DWORD(1024)
        name = pathlib.Path(buf.value).name.lower() if k.QueryFullProcessImageNameW(W.HANDLE(h), 0, buf, C.byref(n)) else ''
        return pid.value, name
    finally:
        k.CloseHandle(W.HANDLE(h))


def foreground_full_path(hwnd=None):
    """查询指定窗口进程的完整可执行路径；失败或受限时返回空字符串。"""
    u = C.windll.user32; k = C.windll.kernel32
    hwnd = hwnd or foreground_window()
    if not hwnd:
        return ''
    pid = W.DWORD(); u.GetWindowThreadProcessId(W.HWND(hwnd), C.byref(pid))
    k.OpenProcess.restype = W.HANDLE
    h = k.OpenProcess(0x1000, False, pid.value)
    if not h:
        return ''
    try:
        buf = C.create_unicode_buffer(1024); n = W.DWORD(1024)
        if k.QueryFullProcessImageNameW(W.HANDLE(h), 0, buf, C.byref(n)):
            return buf.value
        return ''
    finally:
        k.CloseHandle(W.HANDLE(h))


def is_ww_foreground(exe, full_path=''):
    """结合进程名与完整路径核验前台是否为《鸣潮》，避免其他 UE 游戏误触发增强。"""
    if exe != WW_EXE:
        return False
    if full_path:
        return is_wuthering_waves_path(full_path)
    return True


def make_fg_session(exe, pid, full_path=''):
    path = os.path.normcase(os.path.normpath(full_path)) if exe == WW_EXE and full_path else ''
    verified = bool(path) and is_ww_foreground(exe, path) if exe == WW_EXE else True
    return exe, int(pid or 0), verified, path


def _reset_changed_session(previous, current, vpad, hid, mixer, stuck, feedback=None, now=None):
    if previous == current:
        return False
    if feedback is not None:
        feedback.reset(time.monotonic() if now is None else now)
    if vpad is not None:
        vpad.invalidate_feedback('foreground_change')
    try:
        hid.set_triggers(effect_off(), effect_off(), force=True)
    except OSError:
        pass
    mixer.reset()
    stuck.reset()
    return True


def is_verified_ww_audio_source(from_endpoint, audio_exe, fg_exe, ww_identity_ok, audio_pid=0, fg_pid=0):
    return bool(not from_endpoint and ww_identity_ok and audio_exe == fg_exe == WW_EXE
                and audio_pid and audio_pid == fg_pid)


def _step_targeted_speaker(mixer, volume):
    pcm = mixer.render(HOP)
    return None if pcm is None else pcm * np.float32(np.clip(volume, 0., 1.))


def trigger_refresh_interval(native_ww, direct, virtual_active, foreground_age, effects):
    """仅给直连或持续无虚拟回执的非空效果保活，不循环发送 OFF。"""
    if native_ww and not virtual_active and (direct or foreground_age > 5.) and not all(map(off, effects)):
        return .25
    return None


def foreground_exe(hwnd=None):
    return foreground_process(hwnd)[1]


class _PMC(C.Structure):
    _fields_ = [('cb', W.DWORD), ('PageFaultCount', W.DWORD), ('PeakWorkingSetSize', C.c_size_t),
                ('WorkingSetSize', C.c_size_t), ('QuotaPeakPagedPoolUsage', C.c_size_t),
                ('QuotaPagedPoolUsage', C.c_size_t), ('QuotaPeakNonPagedPoolUsage', C.c_size_t),
                ('QuotaNonPagedPoolUsage', C.c_size_t), ('PagefileUsage', C.c_size_t), ('PeakPagefileUsage', C.c_size_t)]


def proc_mem_mb():
    """Private bytes of this process in MB (diagnostics for the memory growth seen on 2026-11-07)."""
    k = C.windll.kernel32
    k.GetCurrentProcess.restype = W.HANDLE
    k.K32GetProcessMemoryInfo.argtypes = [W.HANDLE, C.POINTER(_PMC), W.DWORD]
    c = _PMC(); c.cb = C.sizeof(c)
    k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), C.byref(c), c.cb)
    return f'ws={c.WorkingSetSize >> 20}MB private={c.PagefileUsage >> 20}MB'


class Resampler:
    """Stream resampler with 4-point Catmull-Rom cubic interpolation and phase carried across blocks.

    Keeps a 3-sample history and exact continuity across unity (1.0) and fractional drift ratios.
    ratio = input samples consumed per output sample.
    """

    def __init__(self):
        self.pos = 1.0
        self.hist_l = None
        self.hist_r = None

    def process(self, l, r, ratio):
        m = len(l)
        if m == 0:
            return l, r
        if self.hist_l is None:
            self.hist_l = np.full(3, l[0], np.float32)
            self.hist_r = np.full(3, r[0], np.float32)
            self.pos = 1.0
        xl = np.concatenate((self.hist_l, l))
        xr = np.concatenate((self.hist_r, r))
        self.hist_l = xl[-3:].copy()
        self.hist_r = xr[-3:].copy()
        if abs(ratio - 1.0) < 1e-9 and abs(self.pos - 1.0) < 1e-9:
            self.pos = 1.0
            return xl[1:1 + m].astype(np.float32), xr[1:1 + m].astype(np.float32)
        limit = len(xl) - 2.0
        if self.pos >= limit - 1e-9:
            self.pos = max(1.0, self.pos - m)
            return np.zeros(0, np.float32), np.zeros(0, np.float32)
        n = int((limit - 1e-9 - self.pos) / ratio) + 1
        p = self.pos + np.arange(n, dtype=np.float64) * ratio
        p = p[p < limit - 1e-9]
        if not len(p):
            self.pos = max(1.0, self.pos - m)
            return np.zeros(0, np.float32), np.zeros(0, np.float32)
        self.pos = max(1.0, (self.pos + len(p) * ratio) - m)
        idx = np.clip(np.floor(p).astype(np.intp), 1, len(xl) - 3)
        t = p - idx

        def interp(x):
            y0 = x[idx - 1].astype(np.float64)
            y1 = x[idx].astype(np.float64)
            y2 = x[idx + 1].astype(np.float64)
            y3 = x[idx + 2].astype(np.float64)
            c0 = y1
            c1 = 0.5 * (y2 - y0)
            c2 = y0 - 2.5 * y1 + 2.0 * y2 - 0.5 * y3
            c3 = 0.5 * (y3 - y0) + 1.5 * (y1 - y2)
            return (((c3 * t + c2) * t + c1) * t + c0).astype(np.float32)

        return interp(xl), interp(xr)


def drift_speed(total_buf, prev_speed=1.0, has_ring=True):
    """Smooth bidirectional clock-drift compensation targeting ~25 ms total buffering."""
    if total_buf > 0.035:
        target = 1.0 + min(0.025, (total_buf - 0.035) * 0.5)
    elif has_ring and total_buf < 0.015:
        target = 1.0 - min(0.015, (0.015 - total_buf) * 0.8)
    else:
        target = 1.0
    speed = prev_speed + (target - prev_speed) * 0.05
    if target == 1.0 and abs(speed - 1.0) < 0.0005:
        return 1.0
    return speed


def downmix(frames, ch, skip_center):
    """Interleaved float32 -> (L, R). 5.1/7.1: centre (dialogue) optionally excluded."""
    x = frames.reshape(-1, ch)
    if ch == 1:
        return x[:, 0], x[:, 0]
    l, r = x[:, 0].copy(), x[:, 1].copy()
    if ch >= 6:
        if not skip_center:
            l += 0.5 * x[:, 2]; r += 0.5 * x[:, 2]
        l += 0.7 * x[:, 4]; r += 0.7 * x[:, 5]
    if ch >= 8:
        l += 0.7 * x[:, 6]; r += 0.7 * x[:, 7]
    return l, r


def groove_gains(cfg):
    """User gains for the 影院 / 律动 layer (mode cards' settings)."""
    st = cfg.get('haptic_style', '游戏')
    if st in ('影院', '电影'):
        return dict(kick=cfg.get('cinema_kick', 1.0), rumble=cfg.get('cinema_rumble', 1.0), trigger=cfg.get('cinema_trigger', 1.0))
    if st in ('律动', '音乐'):
        return dict(kick=cfg.get('music_kick', 1.0), tick=cfg.get('music_tick', 1.0), trigger=cfg.get('music_trigger', 1.0))
    return None


GSP_LOWCUT = butter(2, 150, 'highpass', fs=RATE, output='sos')
CONTROL_HAPTICS = {'button': 'button_haptics', 'trigger': 'trigger_haptics', 'stick': 'stick_haptics', 'touch': 'touch_haptics'}


def smooth_trigger_amp(raw_amp, prev_active, hold_until, now, hold_s=0.15, pressed=(True, True)):
    """Hysteresis + release hold for audio-driven triggers to stop rapid gear-clutch clicking."""
    out = [0, 0]
    active = list(prev_active)
    holds = list(hold_until)
    for i in (0, 1):
        if not pressed[i]:
            active[i] = False; holds[i] = 0.0; out[i] = 0
            continue
        a = raw_amp[i]
        if active[i]:
            if a >= 1:
                out[i] = a; holds[i] = now + hold_s
            elif now < holds[i]:
                out[i] = 1
            else:
                active[i] = False; out[i] = 0
        elif a >= 2:
            active[i] = True; out[i] = a; holds[i] = now + hold_s
    return (out[0], out[1]), active, holds


def stabilize_native_trigger(eff, last_phys, pressed, press_gate=True):
    """Stop idle/combat native trigger gear chatter (e.g. 0x22 <-> 0x05 pulses while triggers are unpressed)."""
    is_off = eff is None or eff[0] in (0x00, 0x05)
    eff = effect_off() if is_off else eff
    if not press_gate:
        return eff
    if eff[0] == 0x26 and not pressed:
        return last_phys if (last_phys is not None and last_phys[0] in (0x21, 0x22, 0x25)) else effect_off()
    if is_off and not pressed and last_phys is not None and last_phys[0] in (0x21, 0x22, 0x25):
        return last_phys
    return eff


def off(effect):
    return effect is None or effect[0] in (0, 5)


def resolve_native_triggers(mode, game, stable, mapping, side_off, ours,
                            control=None, ov=(None, None), ready_gates=None,
                            game_trig=False, caps_has_trigger=False, bike_mode='other',
                            bike_right=None, dive=None, ww=True,
                            mech_mode='other', mech_effects=(None, None)):
    """game、stable、ov 已按实体侧排列。control 和限位使用游戏逻辑侧。"""
    gates = dict.fromkeys('LR')
    logical = mapping.trigger_effects('L', 'R')
    controls = mapping.trigger_effects(*control) if control else (None, None)
    bike = bike_mode in ('air', 'boost')
    game_trig = game_trig or not (off(game[0]) and off(game[1]))
    fallback = mode == '叠加' or (mode == '自动' and not (game_trig or caps_has_trigger))
    effects, sources = [], []
    for i, side in enumerate(logical):
        effect, source = None, 'off'
        if mode == '纯用游戏':
            # 纯原生模式直接尊重游戏显式下发的 OFF（0x05），不再被稳定器粘住旧阻力。
            effect, source = game[i], 'native'
        elif mode != '关闭' and not side_off[i]:
            if bike and i == 1:
                effect, source = bike_right, 'bike'
            elif not off(game[i]) and (ww or mode != '替换'):
                effect, source = stable[i], 'native'
            elif bike:
                if bike_mode == 'air' and 'L2' not in mapping.bindings:
                    effect, source = dive, 'bike'
            elif mech_mode != 'other' and not off(mech_effects[i]):
                # 隧铠三态扳机：绝不写入 click_gate，避免吞掉短按切模式/长按解放/飞行。
                effect, source = mech_effects[i], 'mech'
            else:
                enhance = controls[i] if not off(controls[i]) else ov[i]
                if not off(enhance):
                    effect, source = enhance, 'enhance'
                    if (off(game[i]) and side and ready_gates
                            and effect == STATE_TRIGGERS[side][1]):
                        gates[side] = ready_gates.get(side)
                elif fallback or (mode == '替换' and not ww):
                    effect, source = ours(i), 'audio'
                elif not ww and mode == '自动' and (game_trig or caps_has_trigger) and not off(stable[i]):
                    effect, source = stable[i], 'native'
        effects.append(effect if effect is not None else effect_off())
        sources.append('off' if off(effect) else source)
    return tuple(effects), gates, tuple(sources)


def resolve_overlay_triggers(control_triggers, mapping, side_off):
    """非原生模式下按实体侧掩码下发控制侧扳机阻力。"""
    effects = mapping.trigger_effects(*control_triggers, off=effect_off())
    return tuple(effect_off() if side_off[i] else eff for i, eff in enumerate(effects))


def stuck_guard_target(native, fg, bike_mode):
    """StuckGuard 仅保护鸣潮非摩托状态，避免误伤其他原生游戏的持续震动。"""
    return WW_EXE if (native and fg == WW_EXE and bike_mode == 'other') else None


def transition_gate_state(vpad, gates, current_bypass, new_bypass, set_bypass):
    """按 收紧 bypass -> 替换 gate -> 扩大 bypass 顺序更新，避免漏拦新按压。"""
    tightened = tuple(s for s in current_bypass if s in new_bypass)
    set_bypass(tightened)
    vpad.gate = dict(gates)
    set_bypass(new_bypass)


def release_native_gates(vpad, bypass):
    """在输入线程撤销本次按压锁存的阈值，原生接管时立即恢复模拟行程。"""
    for side in bypass:
        vpad._gate_pull[side] = None


def duck_ww_audio(left, right, gain, direct, fusion):
    """每个音频块平滑调节声音触感，原生波形与事件在此后混入。"""
    target = 0.85 if direct and FUSION_ALIAS.get(fusion, fusion) != '纯用游戏' else 1.0
    gain += (target - gain) * 0.06
    if abs(gain - target) < 0.0001:
        gain = target
    if gain == 1.0:
        return left, right, gain
    return left * gain, right * gain, gain


def _normal_mode_haptics(wl, wr, fusion):
    if fusion == '关闭':
        return np.zeros_like(wl, dtype=np.float32), np.zeros_like(wr, dtype=np.float32)
    return wl, wr


def mix_event(left, right, rendered, fusion):
    """在声音层避让和原生波形融合之后，以原始振幅叠加事件。"""
    if FUSION_ALIAS.get(fusion, fusion) == '纯用游戏':
        return left, right
    return (np.clip(left + rendered[0], -1, 1).astype(np.float32),
            np.clip(right + rendered[1], -1, 1).astype(np.float32))


class RealPadProbe:
    """仅由音频线程更新状态。切换前台或端点后丢弃旧探测结果。"""
    def __init__(self):
        self.endpoint = None
        self.next_check = 0.0
        self.busy = self.direct = False
        self.results = queue.SimpleQueue()
        self.generation = 0

    def _work(self, generation, name):
        result = False
        try:
            from pad_speaker import game_on_real_pad
            result = game_on_real_pad(WW_EXE, name)
        except Exception:
            pass
        finally:
            self.results.put((generation, result))

    def update(self, now, name):
        if name != self.endpoint:
            self.endpoint = name
            self.generation += 1
            self.direct = False
            self.next_check = now
        if self.busy and not self.results.empty():
            generation, result = self.results.get_nowait()
            self.busy = False
            if generation == self.generation:
                self.direct = result
        if name and not self.busy and now >= self.next_check:
            self.next_check = now + 1.5
            self.busy = True
            try:
                threading.Thread(target=self._work, args=(self.generation, name), daemon=True).start()
            except RuntimeError:
                self.busy = self.direct = False
        return self.direct


class WWFeedback:
    """每个前台会话独立跟踪真实收包时间与告警，避免锁存的效果延长活跃期。"""
    def __init__(self, now):
        self.reset(now)

    def reset(self, now):
        self.probe = RealPadProbe()
        self.direct_logged = self.no_virtual_logged = False
        self.clear_activity(now)

    def clear_activity(self, now):
        self.fg_since = now
        self.last_virtual_at = self.virtual_until = 0.

    def update(self, now, vpad, tap, direct, log):
        wave_at = getattr(vpad, 'last_wave_at', 0.)
        if wave_at and wave_at >= self.fg_since:
            self.virtual_until = wave_at + 1.5
        latest = max(wave_at, getattr(vpad, 'last_virtual_at', 0.), getattr(tap, 'last_sound', 0.))
        if latest >= self.fg_since:
            self.last_virtual_at = max(self.last_virtual_at, latest)
        recent = self.last_virtual_at > 0 and now - self.last_virtual_at < 15.
        if now < self.virtual_until or (recent and not direct):
            return 'virtual'
        if direct:
            if not self.direct_logged:
                log('警告：鸣潮正直连真手柄，游戏清零包可能冲掉自适应扳机，防误触门控无效。已启用非空扳机保活补发；请保持本软件运行并重启一次《鸣潮》，恢复完整原生透传。')
                self.direct_logged = True
            return 'direct'
        if now - self.fg_since > 5.:
            if not self.no_virtual_logged:
                log('鸣潮已超过 5 秒未收到虚拟手柄回执，已启用非空扳机保活补发。若游戏未使用虚拟手柄，建议保持本软件运行并重启游戏。')
                self.no_virtual_logged = True
            return 'no_virtual'
        return ''


def speaker_route(mode, pure, native_speaking, direct_speaking):
    if mode == '关闭':
        return '关闭'
    if mode == '全部游戏声':
        return '全部游戏声'
    mode = SPEAKER_MODE_ALIAS.get(mode, mode)
    if mode == '特殊事件':
        if native_speaking:
            return '游戏原生'
        if direct_speaking:
            return '游戏接管'
        return '静默' if pure else '特殊事件'
    return mode


_SKILL_CUES = {
    ('liberation', 'ready'): 'liberation_ready', ('liberation', 'cast'): 'liberation_cast',
    ('echo', 'ready'): 'echo_ready', ('echo', 'cast'): 'echo_cast',
    ('forte', 'release'): 'forte_release', ('concerto_ready', 'ready'): 'concerto_ready',
    ('resonance', 'enhanced_ready'): 'resonance_enhanced_ready',
    ('resonance', 'enhanced_cast'): 'resonance_enhanced_cast', ('resonance', 'cast'): 'resonance_cast',
    ('special_skill', 'ready'): 'special_skill_ready', ('special_skill', 'cast'): 'special_skill_cast',
}
def _guard_text(obj, key):
    value = getattr(obj, key, '')
    return value if isinstance(value, str) else ''


def _poll_endpoint(guard, now, real_out, tap, enabled, stats, log, log_at, native=False):
    name = real_out if enabled and isinstance(real_out, str) and 'dualsense' in real_out.casefold() else None
    virtual = getattr(tap, 'source', None) if name and native else None
    previous = getattr(guard, 'last_result', None)
    result = guard.poll(now, name, virtual_name=virtual or None, interval=3.0,
                        auto_virtual=bool(name and native and tap is None))
    if not name:
        stats['pad_audio_warning'] = stats['pad_audio_error'] = ''
        return log_at
    if result is None:
        # 未到期/检查在途不是“恢复正常”；只有本轮确有新回执才能清掉旧告警。
        result = getattr(guard, 'last_result', None)
        if result is None or result is previous:
            return log_at
    old = stats.get('pad_audio_warning', ''), stats.get('pad_audio_error', '')
    warn, err = _guard_text(result, 'channel_warning'), _guard_text(result, 'error')
    stats['pad_audio_warning'], stats['pad_audio_error'] = warn, err
    fixed = result.fixed is True
    if fixed:
        stats['pad_audio_fixed'] = stats.get('pad_audio_fixed', 0) + 1
    if (warn, err) != old or (fixed and now - log_at >= 10.0):
        log(('手柄音频端点：' if warn or err else '已恢复手柄音频：') + result.summary_zh())
        return now
    return log_at


def _skill_speaker(mixer, key, now, mode, cfg, verified):
    if not verified or SPEAKER_MODE_ALIAS.get(mode, mode) != '特殊事件':
        return
    if key[0] in ('resonance', 'special_skill') and not cfg.get('ww_resonance_fx', True):
        return
    if key in _SKILL_CUES:
        mixer.trigger_cue(_SKILL_CUES[key], now)


def _effective_speaker(mode, pure, tap, verified_ww, takeover, fg, game_speaker_active):
    dedicated = SPEAKER_MODE_ALIAS.get(mode, mode) == '特殊事件'
    native_sound = dedicated and tap is not None and tap.sounding(0.7)
    other_direct = not verified_ww and not takeover and fg not in NOT_GAMES and game_speaker_active
    return speaker_route(mode, pure, native_sound, other_direct)


def _event_playback_allowed(vision, now, verified_ww, riding_bike):
    # 视觉线程统一管理播片截止时间，失焦和真实轮盘可立即撤销。
    if (not verified_ww or riding_bike or vision is None or vision.scene == Scene.MENU_SUPPRESSED
            or vision._menu_open(now)):
        return False
    return vision.cinematic_active(now) or (not vision.blank_frame and vision.scene != Scene.INACTIVE)


def _combat_allowed(vision, active, verified_ww, bike_mode, fusion, mech_mode, cfg):
    return bool(active and verified_ww and cfg.get('ww_enabled', True) and vision is not None
                and bike_mode == 'other' and not vision.after_bike and not vision.blank_frame
                and vision.scene in (Scene.EXPLORE, Scene.COMBAT)
                and FUSION_ALIAS.get(fusion, fusion) != '纯用游戏'
                and cfg.get('ww_mech_fx' if mech_mode != 'other' else 'ww_combat_fx', True))


def _mix_combat(engine, wl, wr, bl, br, mode, now, cfg, press, buttons=None):
    # 积压包可能早于刚收到的按键，保留边沿直到对应的音频块开始。
    while buttons and buttons[0][2] <= now:
        name, pressed, stamp = buttons.popleft()
        engine.on_button(name, pressed, mode, stamp)
    delta = engine.step(bl, br, mode, now, enabled_mech=bool(cfg.get('ww_mech_fx', True)),
                        enabled_combat=bool(cfg.get('ww_combat_fx', True)), l2=press[0], r2=press[1])
    if delta is None:
        return wl, wr
    return np.clip(wl + delta[0], -1, 1), np.clip(wr + delta[1], -1, 1)


def capture_request(cfg, game_exes=()):
    setting = cfg.get('capture', '自动')
    if setting == '锁定进程':
        return 'pinned', pathlib.PureWindowsPath(cfg.get('capture_exe', '').strip().strip('"')).name.casefold()
    if setting == '仅游戏进程' or (setting == '自动' and cfg.get('scene', '游戏') == '游戏'):
        return 'game', tuple(game_exes)
    return ('auto' if setting == '自动' else 'mix'), None


class _VisionTrace:
    def __init__(self, file, failed):
        self.file, self.failed = file, failed

    def write(self, line):
        self._io('write', line)

    def flush(self):
        self._io('flush')

    def close(self):
        self._io('close')
        self.file = None

    def _io(self, op, *args):
        if self.file is None:
            return
        try:
            getattr(self.file, op)(*args)
        except OSError as exc:
            file, self.file = self.file, None
            try: file.close()
            except OSError: pass
            self.failed(exc)


class _MappedInput:
    def __init__(self, bindings):
        self.mapping = ButtonMap(bindings)
        self.output = KeyOutput()
        self.direct = set()
        # stop_all may synchronously notify us while replacing a mapping.
        self.lock = threading.RLock()
        self.macros = MacroRunner(on_key_change=self._sync)

    def _sync(self):
        with self.lock:
            self.output.sync(self.direct | self.macros.active_key_targets())

    def process(self, report, pad_filter=None):
        with self.lock:
            bm = self.mapping
            if bm.has_macros:
                self.macros.update(bm.active_macro_triggers(report))
            if bm.has_key_targets or bm.has_macros:
                self.direct = bm.active_key_targets(report)
                self._sync()
            if pad_filter is not None:
                return bm.apply(pad_filter.apply(report), extra_pad=self.macros.active_pad_buttons())

    def replace(self, bindings):
        new = ButtonMap(bindings)
        with self.lock:
            if new.bindings != self.mapping.bindings:
                self.direct = set()
                self.macros.stop_all()
                self.output.release_all()
                self.mapping = new


class _AudioQueue(queue.Queue):
    """两路采集共用的单消费者队列，在入队时标记包尾时刻。"""
    arrival = None

    def _put(self, item):
        super()._put((time.monotonic(), item))

    def _get(self):
        self.arrival, item = super()._get()
        return item


class Runner:
    def __init__(self, cfg, log):
        migrate_config(cfg)
        self.base = cfg; self.profile = None   # base: the UI's settings; cfg: base + the foreground game's own settings
        self.timeline = collections.deque(maxlen=600)   # haptic sources, 10 per second, for the self-check report
        self.cfg = self.effective(''); self.log = log; self.stop_ev = threading.Event(); self.q = _AudioQueue(maxsize=400)   # ~2 s of blocks: the lag control drains it, nothing is dropped
        self.start_cfg = dict(self.cfg)
        self.profile_key = None
        self._prepared = False
        self.pad_tap = self.recording = self.host = None
        self._tap_pending = False
        self.caps = GameCaps()              # which games drive the pad speaker / triggers themselves
        self.pad_filter = None              # stick deadzones / gyro bias for the virtual pad
        self.live_ver = 0                   # bumped by the UI when settings change: applied within 0.5 s
        self.proc = None
        self.capture = capture_request(self.cfg)
        self.stats = {'level': 0.0, 'trigger': (0.0, 0.0), 'active': False, 'source': '', 'late': 0, 'rumble': (0.0, 0.0), 'vpad': None, 'takeover': False, 'native_trig': (False, False)}
        self.stats.update(ww_trig_source=('off', 'off'), ww_native_haptics='')

    def profile_for(self, exe):
        """The person's own game card with its own settings for this exe (游戏 scene only)."""
        if not exe or self.base.get('scene', '游戏') != '游戏':
            return None
        for g in self.base.get('user_games') or []:
            if (isinstance(g, dict) and g.get('own') and isinstance(g.get('exe'), str)
                    and pathlib.Path(g['exe'].strip()).name.lower() == exe):
                return g
        return None

    def effective(self, exe):
        g = self.profile_for(exe)
        eff = dict(self.base)
        scene = eff.get('scene', '游戏')
        eff.update((eff.get('scenes') or {}).get(scene, {}))
        if self.base.get('voice_gate') is False:
            eff['voice_gate'] = False
        if g:
            eff.update(g.get('settings') or {})
        return eff

    def _select_profile(self, exe):
        game = self.profile_for(exe)
        self.profile_key = exe if game else None
        self.profile = game.get('name') if game else None
        self.cfg = self.effective(exe)
        self.stats['user_profile'] = self.profile

    def _sync_native(self, real_out, spk_mode, native):
        record = native and self.cfg.get('record_native', False)
        if record and self.recording is None:
            from pad_speaker import NativeRecording
            self.recording = NativeRecording(ROOT / 'traces', self.log)
        elif not record and self.recording is not None:
            self.recording.close()
            self.recording = None
        if self.recording is not None and self.recording.failed:
            self.recording.close()
        recording = bool(self.recording and not self.recording.failed)
        self.stats['record_native'] = recording
        need_tap = native and (recording or spk_mode not in ('关闭', '全部游戏声'))
        if need_tap and self.pad_tap is None:
            from pad_speaker import start_tap
            self.pad_tap = start_tap(real_out, self.log)
        elif not need_tap and self.pad_tap is not None:
            self.pad_tap.close(wait=False)
            self.pad_tap = None
        self._tap_pending = need_tap and self.pad_tap is None
        return self.recording if recording else None

    def _vision_outputs(self, native, trace):
        recording = trace is not None if native else self.cfg.get('record_native', False)
        shadow = self.cfg.get('ww_skill_icons', True) and self.cfg.get('ww_skill_shadow', False)
        shots = self.cfg.get('ww_shots', recording)
        return recording or shadow, (ROOT / 'traces' / 'ww-shots' if shots else None)

    def _retire_vision(self, vision, vpad, fx):
        """立即撤销视觉输出，已按下扳机的策略由输入线程保持至中立。"""
        self.stats.pop('ww', None)
        self.stats.pop('ww_bike_error', None)
        self.stats.pop('ww_mech_error', None)
        self.stats['ww_bike'] = 'other'
        self.stats['ww_mech'] = 'other'
        if vpad is not None:
            vpad.gate = {'L': None, 'R': None}
            vpad.bike_context = None
            vpad.mech_context = None
        if fx is not None:
            fx.set_state_trigger('L', None)
            fx.set_state_trigger('R', None)
        if vision is not None:
            vision.reset_input_state()
            return vision.request_stop()
        return None

    def _open_vision(self, path, recording, **kwargs):
        if path is not None:
            def failed(exc):
                if recording is not None:
                    recording.fail(exc)
                else:
                    self.log(f'鸣潮识别记录已停止：{exc}')
            try:
                path.parent.mkdir(exist_ok=True)
                vision = WWVision(trace_path=path, **kwargs)
            except OSError as exc:
                failed(exc)
            else:
                vision.trace = _VisionTrace(vision.trace, failed)
                if vision.shadow is not None:
                    vision.shadow.trace = vision.trace
                return vision
        return WWVision(trace_path=None, **kwargs)

    def user_exes(self):
        return [pathlib.Path(g['exe'].strip()).name.lower() for g in self.base.get('user_games') or []
                if isinstance(g, dict) and isinstance(g.get('exe'), str) and g['exe'].strip()]

    @property
    def capture_locked(self):
        return self.capture[0] in ('game', 'pinned')

    def _capture_request(self):
        games = (*GAME_PROFILES, self.cfg.get('foreground_exe', '').strip().lower(), *self.user_exes())
        return capture_request(self.cfg, games)

    def _foreground_game(self, known):
        hwnd = foreground_window()
        if not hwnd:
            return None
        pid, exe = foreground_process(hwnd)
        exe = (exe or '').lower()
        if pid and exe not in NOT_GAMES and pid != os.getpid():
            from ui_scifi import other_fullscreen
            if exe in known or other_fullscreen(hwnd=hwnd):
                return pid, exe
        return None

    def _allow_system_mix(self):
        return not self.capture_locked and not (self.capture[0] == 'auto' and self.proc and self.proc.sounding())

    def _audio_cb(self, data, frames, info, status):
        if not self._allow_system_mix():
            return (None, pa.paContinue)
        try:
            self.q.put_nowait(np.frombuffer(data, np.float32).copy())
        except queue.Full:
            self.stats['late'] += 1
        return (None, pa.paContinue)

    def _open_stream(self, p, src):
        rate = int(src['defaultSampleRate'])
        return pa_open(p, format=pa.paFloat32, channels=src['maxInputChannels'], rate=rate, input=True,
                      input_device_index=src['index'], frames_per_buffer=int(rate * 0.005), stream_callback=self._audio_cb)

    def _refresh_stream(self, stream, p, src):
        if stream is not None:
            try:
                if stream.is_active():
                    return stream
            except OSError:
                pass
            close_stream(stream)
        try:
            stream = self._open_stream(p, src)
        except OSError:
            return None
        self.log('声音设备刚才重置过，已重新连接。')
        return stream

    def _open_loopback(self, hint_override=None):
        p = pa_new()
        try:
            hint = hint_override or self.cfg.get('source_hint')
            use_default = not hint
            if use_default:
                wasapi = p.get_host_api_info_by_type(pa.paWASAPI)
                def_idx = wasapi.get('defaultOutputDevice', -1)
                if def_idx is None or def_idx < 0:
                    raise LookupError('当前没有可用的默认声音输出设备，请在 Windows 声音设置里选择音箱或耳机')
                hint = p.get_device_info_by_index(def_idx)['name']
                if 'dualsense' in hint.lower():
                    raise PermissionError('默认声音输出设备是 PS5 手柄本身。请在 Windows 声音设置里把默认输出改回音箱/电视，再点开始。')
            candidates = [d for d in p.get_loopback_device_info_generator()
                          if 'dualsense' not in d['name'].lower() and d.get('maxInputChannels', 0) > 0]
            src = next((d for d in candidates
                        if d['name'].removesuffix(' [Loopback]').casefold() == hint.casefold()), None)
            if src is None and not use_default:
                matches = [d for d in candidates if hint.casefold() in d['name'].casefold()]
                if len(matches) == 1:
                    src = matches[0]
            if src is None:
                raise LookupError('找不到唯一的声音输出设备环回（loopback）：' + hint)
            try:
                stream = self._open_stream(p, src)
            except OSError as exc:
                if getattr(exc, 'errno', None) == -9996 or 'Invalid device' in str(exc):
                    raise OSError(f"无法打开音频环回设备「{src['name']}」（请检查 Windows 默认输出或切换「声音来源」）：{exc}") from exc
                raise
            return p, src, stream
        except Exception:
            pa_end(p)
            raise

    def _open_audio(self, hint_override=None, output_name=None, prefer_edge=None):
        self.stats['pad_audio_warning'] = self.stats['pad_audio_error'] = ''
        retries = int(RECONNECT_SECONDS / 0.75)
        deadline = time.monotonic() + RECONNECT_SECONDS
        for attempt in range(retries + 1):
            if self.stop_ev.is_set():
                raise RuntimeError('已取消')
            if self.host is not None:
                self.host.check_health()
            p = stream = out = None
            handed_off = False
            stage = '系统音频环回'
            try:
                rescan()
                if self.capture_locked:
                    p = pa_new()
                    src = {'name': '按进程截音', 'maxInputChannels': 2, 'defaultSampleRate': RATE}
                else:
                    p, src, stream = self._open_loopback(hint_override)
                stage = '手柄音频输出'
                out = HapticOut(p, output_name, edge=bool(prefer_edge), prefer_edge=prefer_edge,
                                auto_unmute=bool(self.cfg.get('auto_unmute_pad', True)), start_guard=False)
                fix = getattr(out, 'endpoint_fix', None)
                warn, fix_err = _guard_text(fix, 'channel_warning'), _guard_text(fix, 'error')
                guard_err = _guard_text(out, 'endpoint_guard_error')
                err = '；'.join(dict.fromkeys(x for x in (fix_err, guard_err) if x))
                self.stats['pad_audio_warning'], self.stats['pad_audio_error'] = warn, err
                fixed = getattr(fix, 'fixed', False) is True
                if fixed or warn or err:
                    detail = fix.summary_zh() if fix is not None else ''
                    if guard_err and guard_err != fix_err:
                        detail = '；'.join(filter(None, (detail, guard_err)))
                    self.log('手柄音频端点：' + detail)
                    if fixed:
                        self.stats['pad_audio_fixed'] = self.stats.get('pad_audio_fixed', 0) + 1
                handed_off = True
                return p, src, stream, out
            except PermissionError:
                raise
            except (LookupError, OSError) as exc:
                if attempt == retries or time.monotonic() >= deadline:
                    raise RuntimeError(f'打开{stage}失败：{exc}') from exc
                self.log(f'{stage}暂不可用，正在重新枚举设备（{attempt + 1}/{retries}）：{exc}')
            finally:
                if not handed_off and p is not None:
                    try:
                        if out is not None:
                            out.close()
                    finally:
                        close_stream(stream)
                        pa_end(p)
            self.stop_ev.wait(0.75)

    def prepare(self):
        if self._prepared:
            return
        try:                                         # a game with its own settings already running: start with them (routing is fixed per run)
            import proc_loopback as plb
            here = foreground_exe()
            start_g = self.profile_for(here) or next((g for g in (self.profile_for(e) for e in self.user_exes()) if g and plb.find_pid(pathlib.Path(g['exe']).name)), None)
            if start_g is not None:
                self._select_profile(pathlib.Path(start_g['exe']).name.lower())
                self.log(f'使用「{self.profile}」的专属设置')
        except Exception:
            pass
        self.start_cfg = dict(self.cfg)
        self.capture = self._capture_request()
        self._prepared = True

    def run(self):
        p = None; out = hid = stream = vpad = iso = None; error = None; vision = None; watcher = None; trace = None; volume = None
        music_gate = voice_gate = fx = retiring = None
        light = LightHint()
        endpoint_guard = DualSenseEndpointGuard()
        combat_fx = None
        combat_live = False
        fix_log_at = -float('inf')
        from pad_speaker import SpeakerMusicGain
        speaker_music = SpeakerMusicGain()
        self.prepare()
        self.stats.pop('input_trace', None)
        self.stats.pop('asb_version', None)
        mode = self.cfg.get('mode')
        native = mode == '原生透传'                 # virtual DualSense: game's own triggers + haptics
        xbox = mode == 'Xbox'                       # virtual Xbox pad: games that only accept Xbox controllers
        takeover = mode == '接管' or native or xbox  # any mode that hides the real pad
        mapped = _MappedInput(self.cfg.get('button_map'))
        logical_report = bytes([1, 128, 128, 128, 128, 0, 0, 0, 8, 0])
        last_phys_report = logical_report
        fg = ''
        shot_click = threading.Event()
        ps_shot = PSScreenshot(self.log, on_trigger=shot_click.set)
        try:
            try:
                _pad_pid = find_path()[1]
            except Exception:
                _pad_pid = None
            prefer_edge = (_pad_pid == PID_EDGE) if _pad_pid is not None else None
            p, src, stream, out = self._open_audio(prefer_edge=prefer_edge)
            ch = src['maxInputChannels']; rate = int(src['defaultSampleRate'])
            self.stats['source'] = f"{src['name']}  {ch}声道 {rate}Hz"
            hid = DualSenseHID()                        # open the REAL pad before any virtual one exists
            self.stats['pad_pid'] = getattr(hid, 'pid', None)
            if getattr(hid, 'pid', None) == PID_EDGE and hasattr(out, 'edge'):
                out.edge = True
                if hasattr(out, 'speaker_safety') and not getattr(out.speaker_safety, 'edge', False):
                    from speaker_safety import SpeakerSafety
                    out.speaker_safety = SpeakerSafety(headset=out.speaker_safety.headset, edge=True)
            real_out = out.dev['name']
            fw = hid.firmware_info()
            if fw:
                self.log(f"手柄固件：fw {fw['fw']:08x} / hw {fw['hw']:08x} / update {fw['update']:04x} / {fw['date']} {fw['time']}")

            def observe_input(report):
                nonlocal last_phys_report
                last_phys_report = report
                current = vision
                if current is not None:
                    current.notify_input(report)
                if self.cfg.get('ps_screenshot'):
                    ps_shot.observe(report, mode=self.cfg.get('ps_screenshot_mode', SHOT_DEFAULT_MODE), game=fg)
                else:
                    ps_shot.reset()
                mapped.process(report)

            default_id = None; saved_default_id = None; saved_default_name = ''
            if native or not self.cfg.get('source_hint'):
                try:
                    from audio_default import DefaultOutputWatcher
                    watcher = DefaultOutputWatcher()
                    default_id, default_name = watcher.current_info()
                    if default_id and 'dualsense' not in default_name.lower():
                        saved_default_id, saved_default_name = default_id, default_name
                    elif default_name and 'dualsense' in default_name.lower() and self.capture_locked:
                        self.log('提示：当前 Windows 默认声音输出设备是 PS5 手柄，游戏主声音会只从手柄发声、电脑音箱无声；请在 Windows 声音设置里改回音箱/耳机。')
                except Exception as exc:
                    self.log('无法监视默认声音输出（不影响使用）：' + str(exc))

            if takeover:
                iso = Isolation(self.log)
                try:
                    iso.open(hid.path)
                except IsolationUnavailable as exc:
                    if not native:
                        raise
                    iso.close()  # 超时也可能已隐藏，确认撤销成功后才能继续
                    iso = None
                    self.log(str(exc) + ' 已切到普通模式，声音震动可用，游戏直接连接真手柄。')
                    native = takeover = False
                    mode = '普通'
                    self.cfg['mode'] = mode
            self.start_cfg = dict(self.cfg, mode=mode, voice_gate=suppression_enabled(self.cfg),
                                  record_native=native and self.cfg.get('record_native', False))
            self.stats['mode'] = mode
            if takeover:
                trace_inputs = native and self.cfg.get('input_edge_trace', False)
                if native:
                    vpad = VirtualDualSense(self.log, input_edge_trace=trace_inputs)
                    vpad.open(cancel=self.stop_ev)
                    self.host = vpad
                    self.stats['asb_version'] = vpad.asb_version
                    if trace_inputs:
                        self.stats['input_trace'] = vpad.trace
                else:
                    vpad = VirtualX360() if xbox else VirtualDS4()
                    vpad.open()
                hid.on_path_change = iso.rebind
                self.pad_filter = InputFilter(self.cfg.get('stick_dz_l', 0.0), self.cfg.get('stick_dz_r', 0.0), self.cfg.get('gyro_bias') or (0, 0, 0))
                gate_bypass = ()

                def set_gate_bypass(val):
                    nonlocal gate_bypass
                    gate_bypass = val

                def forward_input(report):
                    nonlocal logical_report, last_phys_report
                    last_phys_report = report
                    if self.cfg.get('ps_screenshot'):
                        ps_shot.observe(report, mode=self.cfg.get('ps_screenshot_mode', SHOT_DEFAULT_MODE), game=fg)
                        report = mask_ps_button(report)
                    else:
                        ps_shot.reset()
                    logical_report = mapped.process(report, self.pad_filter)
                    current = vision
                    if current is not None:
                        current.notify_input(logical_report)
                    before = vpad.trigger_press_times if native and current is not None else None
                    if native and gate_bypass:
                        release_native_gates(vpad, gate_bypass)
                    if trace_inputs:
                        vpad.forward(logical_report, raw_report=last_phys_report)
                    else:
                        vpad.forward(logical_report)
                    if before is not None and before is not vpad.trigger_press_times:
                        for side, old, stamp in zip(('L', 'R'), before, vpad.trigger_press_times):
                            if stamp != old:
                                current.notify_trigger(side, stamp)

                hid.start_reader(forward_input, self.log)
                self.stats['takeover'] = True
            if self.cfg.get('speaker_mode', DEFAULTS['speaker_mode']) != '关闭':
                try: hid.enable_speaker(headset=self.cfg.get('speaker_output') == '耳机孔')          # undo a mute / headset routing left by a game
                except Exception: pass
            try: hid.set_lightbar(0, 80, 255)
            except Exception: pass
            eng = HapticEngine(self.cfg['grip_profile'], self.cfg['trigger_profile'], self.cfg['grip_gain'], self.cfg['trigger_gain'],
                               self.cfg.get('haptic_style', '游戏'), groove_gains(self.cfg))
            ep_gain = 1.0; source_endpoint = False; pad_session_check = 0.0; game_speaker_active = False; pad_probe_busy = False; last_game_trig = (None, None); trig_released = False
            feedback = WWFeedback(time.monotonic())
            pad_gain = 1.0
            def _probe_pad_speaker(exe_name):
                nonlocal game_speaker_active, pad_probe_busy
                try:
                    from pad_speaker import game_on_pad
                    res = game_on_pad(exe_name)
                    if fg == exe_name:
                        game_speaker_active = res
                except Exception:
                    pass
                finally:
                    pad_probe_busy = False
            rum = RumbleCoil(); clicks = ButtonClicks(); vol = self.cfg.get('speaker_volume', 0.6)
            spk_gain = max(0.1, min(8.0, float(self.cfg.get('speaker_gain', 1.5))))
            spk_mode = SPEAKER_MODE_ALIAS.get(self.cfg.get('speaker_mode', DEFAULTS['speaker_mode']), self.cfg.get('speaker_mode', DEFAULTS['speaker_mode']))
            spk_eq = self.cfg.get('speaker_eq', '原味')
            spk = RawSpeaker() if spk_mode != '关闭' else None
            speaker_mixer = CustomWavSpeaker(ROOT)
            combat_fx = WWCombatHaptics()
            combat_buttons = collections.deque(maxlen=64)

            def reset_combat():
                combat_buttons.clear()
                combat_fx.reset()

            spk_mix = 0.0; spk_peak = 0.0; spk_assert = time.monotonic()
            fusion = self.cfg.get('fusion', '叠加'); rgain = self.cfg.get('rumble_gain', 1.0)
            fxcfg = None
            hints = any(hint_enabled(self.cfg, k) for k in HINT_RULES)
            if hints or self.cfg.get('ww_fx', True) or self.cfg.get('ww_vision', True):
                fxcfg = load_event_fx(ROOT)
                for key in ('ww_concerto_fx', 'ww_combat_detection', 'ww_boss_fx', 'ww_mech_fx', 'ww_resonance_fx'):
                    fxcfg[key] = self.cfg.get(key, DEFAULTS[key])
                if not self.cfg.get('ww_fx', True):
                    fxcfg['ww_rules'] = []  # 停用技能事件，保留画面识别扳机。
                if not fxcfg.get('enabled', True):
                    fxcfg = None
            base_rgain = rgain; duck = 0.5; prof = None; fg = ''; ww_identity_ok = True
            boost = BoostResistance() if native else None
            bike_mode = 'other'
            mech_mode = 'other'
            vision_key = None
            bike_window = None

            def bike_context():
                current = vision
                if self.stop_ev.is_set():
                    return 'unknown'
                if current is None:
                    return 'other'
                if bike_window != foreground_window():
                    return 'unknown'
                context, _ = current.bike_state()
                if context in ('boost', 'air') and (not self.cfg.get('ww_bike_swap', True) or mapped.mapping.uses_right_shoulder):
                    return 'bike'
                return context

            def mech_context():
                current = vision
                if self.stop_ev.is_set() or current is None:
                    return 'other'
                if bike_window != foreground_window():
                    return 'other'
                return current.mech_state()

            trace_trig = trace_color = None
            trace = self._sync_native(real_out, spk_mode, native)
            msg = f'已启动：{self.stats["source"]} → {out.dev["name"]}'
            if native:
                msg += '\n原生透传中：游戏看到的是虚拟 PS5 手柄，原生扳机和音圈触感由本程序转到真手柄。游戏如果已经开着，请重启游戏。'
            elif xbox:
                msg += '\n虚拟 Xbox 手柄中：游戏看到的是 Xbox 手柄，游戏震动由本程序转到真手柄。游戏如果已经开着，请重启游戏。'
            elif takeover:
                msg += '\n接管中：游戏看到的是虚拟 PS4 手柄，真手柄只由本程序控制。游戏如果已经开着，请重启游戏。'
            self.log(msg); self.stats["late"] = 0          # drops during pad isolation / virtual pad setup are expected
            pend_l = np.zeros(0, np.float32); pend_r = np.zeros(0, np.float32)
            last_trig = (-1, -1); want_exe = self.cfg.get('foreground_exe', '').strip().lower()
            fg_check = 0.0; active = True; last_color = None
            clock0 = time.monotonic(); produced = 0       # haptic samples emitted vs wall clock
            alive_check = time.monotonic(); heard = time.monotonic(); last_blk = 0.0; rs = Resampler()
            diag_t = diag_prev = time.monotonic(); diag_loop = 0.0; live_seen = 0; spk_eff = spk_mode
            late_mark = 0                         # drops counted up to the last normal loop pass
            trig = (0.0, 0.0)                     # a block shorter than one hop (resampled) must not leave it unset
            tl_acc = dict.fromkeys(TL_KEYS, 0.0); tl_t = 0.0; static = (None, None); last_static = static
            mode_warned = set(); stuck = StuckGuard(self.log); guard_game = None
            speed_smooth = 1.0; last_spk_eff = spk_eff; spk_fade_in = False
            hid_reopens = getattr(hid, 'reopen_count', 0)
            last_spk_cfg = (spk_mode != '关闭', self.cfg.get('speaker_output') == '耳机孔')

            suppress_background = self.start_cfg['voice_gate']
            self.stats['voice_gate'] = suppress_background
            release_retry = 0.0
            fx_game = None

            def ours(i):                          # this side's own effect: a trigger-feel preset, else follow the sound
                if static[i] is not None:
                    return static[i]
                return effect_vibration(amp[i], 27 + 3 * amp[i]) if amp[i] else effect_off()
            try:
                from proc_loopback import ProcSource
                self.proc = ProcSource(self.q, self.log, self.stop_ev, self._foreground_game)
                self.proc.request = self.capture
                self.proc.start()
            except Exception as exc:
                self.proc = None
                self.log('按进程截音不可用：' + str(exc))
            ep_source = self.stats['source']
            was_locked = self.capture_locked
            input_route = source_key = None
            audio_pid = fg_pid = 0
            audio_exe = ''
            fg_session = make_fg_session('', 0)
            rum_tail = 0
            trig_active = [False, False]; trig_hold_until = [0.0, 0.0]
            trig_pressed = [False, False]; native_phys = [effect_off(), effect_off()]
            _z_hop32 = np.zeros(HOP, dtype=np.float32); _z_hop32.setflags(write=False)
            while not self.stop_ev.is_set():
                if native:
                    vpad.check_health()
                if hid.read_error is not None:
                    raise RuntimeError('PS5 手柄输入中断：' + str(hid.read_error))
                if trace is not None and trace.failed:
                    trace = self._sync_native(real_out, spk_mode, native)
                if hasattr(out, 'check_callback'):
                    out.check_callback()
                capture_changed = was_locked != self.capture_locked
                default_changed = False
                if time.monotonic() - alive_check > 1.0:
                    self.stats['proc_dropped'] = self.proc.dropped if self.proc else 0
                    alive_check = time.monotonic()
                    now_id, now_name = watcher.current_info() if watcher else (None, '')
                    if now_id and 'dualsense' in now_name.lower() and saved_default_id and now_id != saved_default_id:
                        if watcher.set_default(saved_default_id):
                            self.log(f'检测到虚拟 PS5 手柄接管了系统默认音频，已自动恢复到「{saved_default_name}」。')
                            now_id, now_name = saved_default_id, saved_default_name
                    if now_id and now_id != default_id:
                        default_id = now_id
                        if 'dualsense' not in now_name.lower():
                            saved_default_id, saved_default_name = now_id, now_name
                        default_changed = not self.capture_locked and not self.cfg.get('source_hint')
                    elif not self.capture_locked and not capture_changed:
                        old_stream = stream
                        stream = self._refresh_stream(stream, p, src)
                        if stream is not old_stream:
                            input_route = None  # 下一包前统一清空重采样、战斗状态和余量
                if capture_changed or default_changed or (not self.capture_locked and stream is None) or out.failure is not None:
                    was_locked = self.capture_locked
                    previous = src['name'].removesuffix(' [Loopback]')
                    endpoint_guard.invalidate()
                    reset_combat()
                    close_stream(stream); stream = None
                    out.close(); out = None
                    pa_end(p); p = None
                    try:
                        p, src, stream, out = self._open_audio(output_name=real_out, prefer_edge=getattr(hid, 'is_edge', False))
                    except (RuntimeError, PermissionError) as exc:
                        if not default_changed or capture_changed or self.capture_locked or self.stop_ev.is_set():
                            raise
                        self.log(str(exc) + ' 尝试恢复原来的声音设备。')
                        p, src, stream, out = self._open_audio(previous, real_out, prefer_edge=getattr(hid, 'is_edge', False))
                    real_out = out.dev['name']
                    if self.pad_tap is not None:
                        self.pad_tap.real_name = real_out
                    ch = src['maxInputChannels']; rate = int(src['defaultSampleRate'])
                    self.stats['source'] = ep_source = f"{src['name']}  {ch}声道 {rate}Hz"
                    while not self.q.empty():
                        try: self.q.get_nowait()
                        except queue.Empty: break
                    pend_l = np.zeros(0, np.float32); pend_r = np.zeros(0, np.float32)
                    clock0 = time.monotonic(); produced = 0; rs = Resampler()
                    speed_smooth = 1.0; spk_fade_in = True
                    spk_assert = 0.0
                    self.log('音频设备已重新连接：' + self.stats['source'])
                    continue
                # WASAPI loopback may stop delivering packets altogether during silence.
                # Keep processing until the last audio-driven trigger has actually been released.
                release_pending = (not trig_released and
                                   (self.cfg.get('trigger_mode') == '关闭' or
                                    (not native and self.cfg.get('trigger_mode') == '纯用游戏')))
                if release_pending and time.monotonic() >= release_retry:
                    trig_released = hid.set_triggers(effect_off(), effect_off(), force=True)
                    release_retry = time.monotonic() + 0.1
                    last_trig = (-1, -1); last_static = (None, None)
                    native_phys = [effect_off(), effect_off()]
                needs_idle_audio = (release_pending or getattr(hid, 'reopen_count', 0) != hid_reopens
                                    or self.capture_locked or takeover or spk is not None or vision is not None or max(last_trig) > 0
                                    or any(self.cfg.get(k) for k in CONTROL_HAPTICS.values())
                                    or (fx is not None and (fx.voices or any(fx.triggers()))))
                use_ring = isinstance(getattr(out, '_use_ring', False), bool) and out._use_ring
                gap = time.monotonic() - diag_prev  # 排除等包时间，空队列也推进基准
                diag_loop = max(diag_loop, gap)
                if gap > 1.0:
                    lost = self.stats['late'] - late_mark
                    self.stats['late'] = late_mark
                    self.stats['stall_drops'] = self.stats.get('stall_drops', 0) + max(0, lost)
                    self.log(f'处理暂停了 {gap:.1f} 秒（游戏启动 / 加载或音频设备切换时常见），这段积压的声音已跳过')
                late_mark = self.stats['late']
                try:
                    blk = self.q.get(timeout=0.01 if needs_idle_audio else 0.2)
                    # 清理积压也会出队，先保存当前包的原始时间。
                    arrival = self.q.arrival
                except queue.Empty:
                    blk = None
                diag_prev = time.monotonic()
                if diag_prev - diag_t > 30:
                    pr = self.proc
                    pad_tap = self.pad_tap
                    safety = getattr(out, 'speaker_safety', None)
                    safety_summary = safety.stats_summary() if (safety is not None and hasattr(safety, 'stats_summary')) else ''
                    if safety is not None and hasattr(safety, 'reset_period_stats'):
                        safety.reset_period_stats()
                    if callable(getattr(type(out), 'take_output_peaks', None)):
                        spk_pk, grip_pk = out.take_output_peaks()
                    else:  # 兼容只上报扬声器峰值的旧输出后端。
                        spk_pk, grip_pk = out.output_peak, 0.0
                        out.output_peak = 0.0
                    self.log(f'音频诊断：主循环最长处理时间 {diag_loop * 1000:.0f} ms，游戏声音包最长到达间隔 '
                             f'{(pr.max_gap * 1000 if pr else 0):.0f} ms，重连 {pr.reattach if pr else 0} 次，'
                             f'积压清空 {self.stats.get("resync", 0)} 次，系统丢块 {self.stats["late"]}，进程丢块 {pr.dropped if pr else 0}'
                             + (f'，游戏原生扬声器峰值 {self.stats.get("game_spk", 0)}（断续 {pad_tap.underruns if pad_tap else 0} 次，丢块 {getattr(pad_tap, "dropped_blocks", 0) if pad_tap else 0}）（{vpad.spk_frames} 帧有声）' if native else '')
                             + f'，转到真手柄峰值 {spk_pk:.2f}（手动增益 {spk_gain:.1f}x），握把输出峰值 {grip_pk:.2f}'
                             + f'，握把异常采样 {getattr(out, "grip_invalid_samples", 0)}'
                             + (f'，缓冲 {out.buffered_s() * 1000:.0f} ms，输出溢出 {out.overruns} 次' if use_ring else '')
                             + f'，输出欠载 {out.xruns} 次（PA欠载 {getattr(out, "pa_underflows", 0)}，PA溢出 {getattr(out, "pa_overflows", 0)}），'
                             + f'扬声器限幅衰减采样 {safety.limited_samples if safety else 0}，异常采样 {safety.invalid_samples if safety else 0}'
                             + (f'，分路统计[{safety_summary}]' if safety_summary else ''))
                    self.stats['game_spk'] = 0
                    diag_t = diag_prev; diag_loop = 0.0
                    if pr: pr.max_gap = 0.0
                proc_key = self.proc.key if self.proc else None
                route = self.capture, None if self._allow_system_mix() else proc_key
                if route != input_route:
                    reset_combat()
                    input_route = route
                    source_key = None
                    audio_pid, audio_exe = 0, ''
                    pend_l = np.zeros(0, np.float32); pend_r = np.zeros(0, np.float32)
                    rs = Resampler()
                    speed_smooth = 1.0; spk_fade_in = True
                if blk is not None:
                    from_endpoint = not isinstance(blk, tuple)
                    if isinstance(blk, tuple):                      # per-process capture: stereo 48 kHz
                        tag, block_exe, blk = blk; bch, brate = 2, RATE
                        if not (tag and tag == proc_key and tag[0] == self.capture):
                            blk = None
                    else:
                        bch, brate = ch, rate
                        if not self._allow_system_mix():
                            blk = None
                if blk is not None:
                    new_source = (True, 0, '') if from_endpoint else (False, tag[1], block_exe)
                    if source_key is not None and new_source != source_key:
                        reset_combat()
                        # 拼帧余量和重采样历史都不能跨音源继承。
                        pend_l = np.zeros(0, np.float32); pend_r = np.zeros(0, np.float32)
                        rs = Resampler(); speed_smooth = 1.0; spk_fade_in = True
                    source_key = new_source
                    source_endpoint, audio_pid, audio_exe = new_source
                    if np.any(blk):
                        heard = time.monotonic()
                    l, r = downmix(blk, bch, self.cfg['skip_center'])
                    in_lag = self.q.qsize() * len(l) / brate + len(pend_l) / RATE      # seconds waiting
                    out_buf = out.buffered_s() if use_ring else 0.0
                    total_buf = in_lag + out_buf
                    self.stats['lag_ms'] = int(total_buf * 1000)
                    if in_lag > 0.3:                                   # far behind: drop the backlog once
                        while not self.q.empty():
                            try: self.q.get_nowait()
                            except queue.Empty: break
                        reset_combat()
                        pend_l = pend_l[-HOP:]; pend_r = pend_r[-HOP:]
                        speed_smooth = 1.0; rs = Resampler(); spk_fade_in = True
                        self.stats['resync'] = self.stats.get('resync', 0) + 1
                    speed_smooth = drift_speed(total_buf, speed_smooth, has_ring=use_ring)
                    l, r = rs.process(l, r, brate / RATE * speed_smooth)
                    if last_blk and time.monotonic() - last_blk > 0.12:
                        spk_fade_in = True
                    last_blk = time.monotonic()
                    audio_end = arrival if arrival is not None else last_blk
                    if not len(pend_l):
                        audio_start = audio_end - len(l) / RATE
                    pend_l = np.concatenate([pend_l, l]); pend_r = np.concatenate([pend_r, r])
                elif (needs_idle_audio and len(pend_l) < HOP
                      and time.monotonic() - last_blk > 0.12
                      and (time.monotonic() - clock0) * RATE - produced > 4 * HOP):
                    # only when the source has really stopped (0.12 s): padding inside a stream of 10-80 ms
                    # packets inserted gaps = the speaker crackled and stuttered
                    # game is silent (loopback delivers nothing): pad with real-time silence so the game's
                    # own haptics keep flowing; only when genuinely behind the clock, never ahead of it
                    if len(pend_l) > 0:
                        k_end = min(len(pend_l), 48)
                        ramp = np.linspace(1.0, 0.0, k_end, dtype=np.float32)
                        pend_l[-k_end:] *= ramp; pend_r[-k_end:] *= ramp
                    need_prime = use_ring and out.buffered_frames() < getattr(out, 'PRIME_FRAMES', 2 * HOP)
                    pad_hops = 3 if need_prime else 2
                    audio_end = time.monotonic()
                    z = np.zeros(pad_hops * HOP, np.float32)
                    if not len(pend_l):
                        audio_start = audio_end - len(z) / RATE
                    pend_l = np.concatenate([pend_l, z]); pend_r = np.concatenate([pend_r, z])
                elif time.monotonic() - fg_check <= 0.5:
                    continue
                now = time.monotonic()
                if (now - clock0) * RATE - produced > RATE:    # >1 s behind (stall): resync the clock
                    clock0 = now; produced = 0
                if now - fg_check > 0.5:
                    fg_check = now; hwnd = foreground_window()
                    new_fg = foreground_exe(hwnd) if hwnd else ''
                    fg_pid, proc_exe = foreground_process(hwnd) if hwnd else (0, '')
                    if proc_exe != new_fg:
                        fg_pid = 0
                    new_session = make_fg_session(new_fg, fg_pid, foreground_full_path(hwnd) if new_fg == WW_EXE else '')
                    ww_identity_ok = new_session[2]
                    if _reset_changed_session(fg_session, new_session, vpad if native else None, hid,
                                              speaker_mixer, stuck, feedback, now):
                        reset_combat()
                        combat_live = False
                        spk_mix = 0.0
                        game_speaker_active = False
                        pad_session_check = 0.0
                        native_phys = [effect_off(), effect_off()]
                        last_game_trig = (None, None)
                        last_static = (None, None)
                        last_trig = (-1, -1)
                    fg_session = new_session
                    fg = new_fg
                    is_ww = (fg == WW_EXE and ww_identity_ok)
                    # A change during application belongs to the next poll.
                    live_version = self.live_ver
                    g_now = self.profile_for(fg) if (fg != WW_EXE or ww_identity_ok) else None
                    g_name = g_now.get('name') if g_now else None
                    profile_changed = (fg if g_now else None) != self.profile_key
                    apply_settings = profile_changed or live_version != live_seen
                    if apply_settings:
                        self._select_profile(fg if (fg != WW_EXE or ww_identity_ok) else '')
                    if profile_changed:
                        self.log(f'使用「{g_name}」的专属设置' if g_name else '前台不是有专属设置的游戏，使用通用设置')
                        if g_now and self.cfg.get('mode') != mode and fg not in mode_warned:
                            mode_warned.add(fg)
                            self.log(f'「{g_name}」的连接方式和当前不同：先打开游戏，再停止并重新启动本软件后生效。')
                    self.cfg['mode'] = mode
                    if fxcfg is not None:
                        resonance_on = bool(self.cfg.get('ww_resonance_fx', True))
                        if fxcfg['ww_resonance_fx'] != resonance_on:
                            fxcfg['ww_resonance_fx'] = resonance_on
                            if fx is not None:
                                fx.tail.close()
                                fx = None
                            speaker_mixer.reset()
                        ww_active = (is_ww and self.cfg.get('ww_enabled', True)
                                     and (hints or self.cfg.get('ww_fx', True) or self.cfg.get('ww_vision', True)))
                        if fx is not None and (fg != fx_game or not ww_active):
                            fx.tail.close()
                            fx = None
                        if fx is None and ww_active:
                            fx = EventFX(fxcfg)
                        fx_game = fg
                    if self.cfg.get('volume_comp'):             # lowering the system volume should not weaken the haptics
                        if volume is None:
                            try:
                                from audio_volume import VolumeMonitor
                                volume = VolumeMonitor()
                            except Exception as exc:
                                self.cfg['volume_comp'] = False; self.log('无法读取系统音量（不影响使用）：' + str(exc))
                        ep_gain = volume.gain() if volume is not None else 1.0
                    else:
                        ep_gain = 1.0
                    if apply_settings:
                        suppress_background = suppression_enabled(self.cfg)
                        self.stats['voice_gate'] = suppress_background
                        if not suppress_background:
                            self.stats['voice_closed'] = False
                        vol = self.cfg.get('speaker_volume', 0.6)
                        spk_gain = max(0.1, min(8.0, float(self.cfg.get('speaker_gain', 1.5))))
                        spk_mode = SPEAKER_MODE_ALIAS.get(self.cfg.get('speaker_mode', DEFAULTS['speaker_mode']), self.cfg.get('speaker_mode', DEFAULTS['speaker_mode']))
                        trace = self._sync_native(real_out, spk_mode, native)
                        spk_eq = self.cfg.get('speaker_eq', '原味'); spk_assert = 0.0   # output path applies at once
                        if self.pad_filter is not None:
                            self.pad_filter.configure(self.cfg.get('stick_dz_l', 0.0), self.cfg.get('stick_dz_r', 0.0), self.cfg.get('gyro_bias') or (0, 0, 0))
                        mapped.replace(self.cfg.get('button_map'))
                        if spk is None and spk_mode != '关闭':
                            spk = RawSpeaker()
                        elif spk_mode == '关闭':
                            spk = None
                        if fusion != self.cfg.get('fusion', '叠加'):
                            reset_combat()
                        fusion = self.cfg.get('fusion', '叠加'); base_rgain = self.cfg.get('rumble_gain', 1.0)
                        tune = prof is not None and self.cfg.get('game_profiles', True)
                        rgain = base_rgain * (prof['rumble_scale'] if tune else 1.0)
                        eng = HapticEngine(prof['grip_profile'] if tune and self.cfg['grip_profile'] != '细腻' else self.cfg['grip_profile'], self.cfg['trigger_profile'],
                                           self.cfg['grip_gain'], self.cfg['trigger_gain'], self.cfg.get('haptic_style', '游戏'), groove_gains(self.cfg))
                        request = self._capture_request()
                        changed_request = request != self.capture
                        if changed_request:
                            reset_combat()
                            self.capture = request
                            if self.proc is not None:
                                self.proc.request = request
                            pend_l = np.zeros(0, np.float32); pend_r = np.zeros(0, np.float32)
                            rs = Resampler()
                        live_seen = live_version
                        if changed_request:
                            continue
                    elif self._tap_pending:
                        trace = self._sync_native(real_out, spk_mode, native)
                    # 全部游戏声: the whole mix, even over a game's own pad-speaker sound.
                    # 特殊事件优先播放游戏原生扬声器声音。
                    # grips on 纯用游戏 + 特殊事件 = nothing of ours at all: no event tuning, no whole mix as a fallback
                    if (spk_mode == '特殊事件' and not is_ww and not takeover and fg not in NOT_GAMES
                            and now - pad_session_check >= 1.0 and not pad_probe_busy):
                        pad_probe_busy = True
                        pad_session_check = now
                        threading.Thread(target=_probe_pad_speaker, args=(fg,), daemon=True).start()
                    if spk_mode != '特殊事件':
                        game_speaker_active = False
                    if self.proc is not None and self.proc.key and self.proc.key[0] == self.capture:
                        self.stats['source'] = f'{self.proc.name}（按进程截音）  2声道 48000Hz'
                    elif self.capture_locked:
                        self.stats['source'] = '等待锁定进程' if self.capture[0] == 'pinned' else '等待游戏进程'
                    else:
                        self.stats['source'] = ep_source
                    # a game in front but pure digital silence on the loopback for 15 s: its audio bypasses
                    # the shared mix (Windows spatial sound / Dolby Atmos, or exclusive mode)
                    silent = not self.capture_locked and fg in GAME_PROFILES and now - heard > 15
                    if silent and not self.stats.get('silent'):
                        self.log('截不到游戏声音：' + src['name'].replace(' [Loopback]', '') + ' 上 15 秒全是静音数据。'
                                 '请在 Windows 声音设置里关闭这个输出设备的「空间音效」(Dolby Atmos / Windows Sonic)，'
                                 '并在设备属性→高级里取消「允许应用程序独占控制此设备」，然后重启游戏。')
                    self.stats['silent'] = silent
                    if want_exe:
                        active = fg == want_exe
                    newprof = (GAME_PROFILES.get(fg) if (fg != WW_EXE or ww_identity_ok) else None) if self.cfg.get('ww_enabled', True) else None   # 鸣潮 card on/off
                    if newprof is not prof:                    # entering / leaving a tuned game
                        prof = newprof
                        tune = prof is not None and self.cfg.get('game_profiles', True)              # 专属调校
                        rgain = base_rgain * (prof['rumble_scale'] if tune else 1.0)
                        duck = prof['duck'] if tune else 0.5
                        gprof = prof['grip_profile'] if tune and self.cfg['grip_profile'] != '细腻' else self.cfg['grip_profile']   # a game's tuning doesn't override an explicit 细腻
                        eng = HapticEngine(gprof, self.cfg['trigger_profile'], self.cfg['grip_gain'], self.cfg['trigger_gain'],
                                           self.cfg.get('haptic_style', '游戏'), groove_gains(self.cfg))
                        self.stats['profile'] = prof['name'] if prof else ''
                    targeted = spk_mode == '特殊事件'
                    skills = bool(self.cfg.get('ww_vision', True) and (fx is not None or targeted))
                    observe_ww = skills or hints or self.cfg.get('ww_combat_detection') or (native and self.cfg.get('scene', '游戏') == '游戏')
                    skill_icons = self.cfg.get('ww_skill_icons', True)
                    record_vision, sd = self._vision_outputs(native, trace)
                    menu_guard = self.cfg.get('ww_menu_guard', True)
                    new_vision_key = (hwnd, skills, skill_icons, record_vision, sd, menu_guard) if prof and prof.get('vision') and observe_ww else None
                    if new_vision_key != vision_key:
                        vision_key = new_vision_key
                        previous, vision = vision, None
                        retiring = self._retire_vision(previous, vpad if native else None, fx) or retiring
                        if new_vision_key is not None:
                            tp = None
                            shadow = skill_icons and self.cfg.get('ww_skill_shadow', False)
                            if record_vision:
                                tp = ROOT / 'traces' / time.strftime('ww-%Y%m%d-%H%M%S.tsv')
                            cd = (ROOT / 'traces' / 'ww-crops') if self.cfg.get('ww_collect', False) else None
                            trigger_input = (lambda: vpad.trigger_input) if native else (lambda: (hid.l2 / 255, hid.r2 / 255))
                            hat_input = lambda: hid.dpad
                            held_input = lambda: hid.held
                            if takeover:
                                hat_input = lambda: (logical_report[8] & 15) if mapped.mapping.bindings else hid.dpad
                                held_input = lambda: ((logical_report[8] >> 4) | ((logical_report[9] & 3) << 4)) if mapped.mapping.bindings else hid.held
                                if not native:
                                    trigger_input = lambda: (logical_report[5] / 255, logical_report[6] / 255) if mapped.mapping.bindings else (hid.l2 / 255, hid.r2 / 255)
                            try:
                                vision = self._open_vision(tp, trace, inputs=trigger_input, dpad=hat_input,
                                                  cfg=self.cfg, hwnd=hwnd,
                                                  buttons=held_input, mem=proc_mem_mb,
                                                  crops_dir=cd, shots_dir=sd, fps=10, bike=True, skills=skills,
                                                  skill_shadow=shadow, skill_icons=skill_icons, menu_guard=menu_guard,
                                                  trigger_presses=(lambda: vpad.trigger_press_times) if native else None)
                                bike_window = hwnd
                                if native:
                                    vpad.bike_context = bike_context
                                    vpad.mech_context = mech_context
                                if vision.bike is not None and vision.bike.error:
                                    self.stats['ww_bike_error'] = vision.bike.error
                                    self.log(vision.bike.error)
                                if vision.mech is not None and vision.mech.error:
                                    self.stats['ww_mech_error'] = vision.mech.error
                                    self.log(vision.mech.error)
                                vision.start(previous=retiring)
                                retiring = None
                            except Exception as exc:
                                if vision is not None:
                                    vision.request_stop()
                                    if vision.thread is None or not vision.thread.is_alive():
                                        vision._close_outputs()
                                vision = None
                                if native:
                                    vpad.bike_context = None
                                    vpad.mech_context = None
                                reason = type(exc).__name__
                                self.stats['ww'] = ({}, 0, reason, dict(bound=False, degraded_reason=reason))
                                self.log('画面识别不可用：' + reason)
                press = hid.poll_input(observe_input if not takeover else None)
                ww_direct_pad_audio = feedback.probe.update(now, real_out if native and fg == WW_EXE and ww_identity_ok else None)
                self.stats['battery'] = hid.battery
                new_mech_mode = mech_context() if vision is not None else 'other'
                if new_mech_mode != mech_mode:
                    reset_combat()
                    if new_mech_mode != 'other':
                        if boost is not None:
                            boost.reset()
                        if fx is not None:
                            fx.set_state_trigger('L', None)
                            fx.set_state_trigger('R', None)
                    if new_mech_mode != 'other' and mech_mode == 'other':
                        self.log('隧铠模式已激活：停用摩托换键与普通技能门控')
                    elif new_mech_mode == 'other' and mech_mode != 'other':
                        self.log('已退出隧铠模式')
                    elif new_mech_mode == 'flight':
                        self.log('隧铠：切换为飞行模态')
                    elif new_mech_mode == 'overclock':
                        self.log('隧铠：超频满能就绪')
                    mech_mode = new_mech_mode
                self.stats['ww_mech'] = mech_mode
                raw_bike_mode = bike_context() if vision is not None else 'other'
                new_bike_mode = 'other' if mech_mode != 'other' else raw_bike_mode
                riding_bike = new_bike_mode in ('bike', 'boost', 'air')
                if new_bike_mode != bike_mode:
                    if boost is not None:
                        boost.reset()
                    if new_bike_mode in ('bike', 'boost', 'air') and fx is not None:
                        fx.trig.update(L=(None, 0), R=(None, 0))
                    if new_bike_mode in ('air', 'boost') and bike_mode not in ('air', 'boost'):
                        speaker_mixer.reset()
                        self.log('科考摩托：R2 氮气加速，R1 对应原 R2')
                    elif bike_mode in ('air', 'boost') and new_bike_mode not in ('air', 'boost'):
                        self.log('科考摩托 R1/R2 已恢复')
                    bike_mode = new_bike_mode
                self.stats['ww_bike'] = bike_mode
                guard_mode = 'mech' if mech_mode != 'other' else ('other' if bike_mode in ('other', 'unknown') else bike_mode)
                new_guard_game = stuck_guard_target(native, fg if (fg != WW_EXE or ww_identity_ok) else '', guard_mode)
                if new_guard_game != guard_game:
                    stuck.reset()
                    guard_game = new_guard_game

                if native and bike_mode in ('boost', 'air'):
                    if not self.cfg.get('ww_bike_audio', True):
                        boost.reset()
                    elif blk is not None:
                        if is_verified_ww_audio_source(source_endpoint, audio_exe, fg, ww_identity_ok, audio_pid, fg_pid) and in_lag <= 0.3:
                            boost.feed(l, r, now)
                        else:
                            boost.reset()

                ready_gates = {}
                control_triggers = None
                if vision is not None and vision.thread is not None and not vision.thread.is_alive():
                    if vision.error:
                        self.log('画面识别停止：' + str(vision.error))
                    retiring = self._retire_vision(vision, vpad if native else None, fx)
                    vision = None
                allow_hints = (vision is not None and not riding_bike and mech_mode == 'other' and not vision.after_bike
                               and vision.scene in (Scene.EXPLORE, Scene.COMBAT)
                               and not vision.blank_frame and FUSION_ALIAS.get(fusion, fusion) != '纯用游戏')
                allow_mech_hints = (vision is not None and not riding_bike and self.cfg.get('ww_mech_fx', True)
                                    and vision.scene in (Scene.EXPLORE, Scene.COMBAT)
                                    and not vision.blank_frame and FUSION_ALIAS.get(fusion, fusion) != '纯用游戏')
                verified_ww = active and fg == WW_EXE and ww_identity_ok
                combat_on = _combat_allowed(vision, active, verified_ww, bike_mode, fusion, mech_mode, self.cfg)
                named = hid.buttons.drain_named()
                if combat_on:
                    combat_buttons.extend(named)
                elif combat_live:
                    reset_combat()
                combat_live = combat_on
                if vision is not None:
                    st = vision.states() if (not riding_bike and mech_mode == 'other') else dict.fromkeys(vision.final)
                    self.stats['ww'] = (st, vision.frames, str(vision.error) if vision.error else '', vision.status)
                if vision is not None:
                    if vision.blank_frame or vision.scene in (Scene.INACTIVE, Scene.MENU_SUPPRESSED):
                        if fx is not None:
                            fx.clear_vision()
                    elif fx is not None and not allow_hints and not (mech_mode != 'other' and allow_mech_hints):
                        fx.cancel_hints()
                    for ev in vision.poll():
                        if not verified_ww:
                            continue
                        if ev[1] in ('resonance', 'special_skill') and not self.cfg.get('ww_resonance_fx', True):
                            continue
                        cinematic = ev == ('ww', 'liberation', 'cast') and vision.cinematic_active(now)
                        if ev[1] in MECH_RULE_NAMES:
                            if (not self.cfg.get('ww_mech_fx', True) or riding_bike
                                    or vision.blank_frame or vision.scene in (Scene.MENU_SUPPRESSED, Scene.INACTIVE)):
                                continue
                            name = fx.feed(*ev) if fx is not None else None
                            if name:
                                self.stats['fx_last'] = name
                                if name in LightHint.COLORS and self.cfg.get('ww_lightbar_hint'):
                                    light.begin(name, now, last_color, light.game_until(vpad))
                            if (spk_mode == '特殊事件'
                                    and ev[1] in ('mech_enter', 'mech_flight', 'mech_overclock')):
                                speaker_mixer.trigger_cue(ev[1], now)
                            continue
                        if riding_bike or mech_mode != 'other' or vision.after_bike or (
                                not cinematic and (vision.blank_frame or vision.scene in (Scene.INACTIVE, Scene.MENU_SUPPRESSED))):
                            continue
                        if ev[1] in HINT_RULES and not allow_hints:
                            continue
                        name = fx.feed(*ev) if fx is not None else None
                        if name:
                            self.stats['fx_last'] = name
                            if name in HINT_RULES and self.cfg.get('ww_lightbar_hint'):
                                light.begin(name, now, last_color, light.game_until(vpad))
                        _skill_speaker(speaker_mixer, ev[1:], now, spk_mode, self.cfg, verified_ww)
                if light.restore is not None:
                    hint_on = bool((allow_hints or (mech_mode != 'other' and allow_mech_hints))
                                   and self.cfg.get('ww_lightbar_hint'))
                    native_until = light.game_until(vpad)
                    hint = light.resolve(now, hint_on, native_until, getattr(vpad, 'color', None), commit=False)
                    restoring = not (hint_on and now < light.until and now >= native_until)
                    if hint is not None:
                        if hint != last_color:
                            try:
                                hid.set_lightbar(*hint)
                                last_color = hint
                                if restoring:
                                    light.clear_restore()
                            except Exception:
                                pass
                        elif restoring:
                            light.clear_restore()
                if vision is not None and vision.skills and fx is not None:
                    if mech_mode == 'other' and not riding_bike:
                        for side, (skill, eff, gate) in STATE_TRIGGERS.items():
                            on = bool(st.get(skill))
                            fx.set_state_trigger(side, eff if on else None)
                            if on and self.cfg.get('ww_click_gate', True):
                                ready_gates[side] = self.cfg.get('ww_gate_' + side, gate)
                        if not vision.skill_icons:
                            control_triggers = tuple(fx.state_trig[side] or effect_off() for side in 'LR')
                    else:
                        fx.set_state_trigger('L', None)
                        fx.set_state_trigger('R', None)
                pure = FUSION_ALIAS.get(fusion, fusion) == '纯用游戏' and spk_mode == '特殊事件'
                pad_tap = self.pad_tap
                fix_log_at = _poll_endpoint(endpoint_guard, now, real_out, pad_tap,
                                            self.cfg.get('auto_unmute_pad', True), self.stats, self.log, fix_log_at,
                                            native=native)
                spk_eff = _effective_speaker(spk_mode, pure, pad_tap, verified_ww, takeover, fg, game_speaker_active)
                if spk_eff != last_spk_eff:
                    last_spk_eff = spk_eff
                    spk_fade_in = True
                    if spk_eff != '特殊事件':
                        speaker_mixer.reset()
                allow_event_playback = _event_playback_allowed(vision, now, verified_ww, riding_bike)
                if not allow_event_playback or spk_eff != '特殊事件':
                    speaker_mixer.reset()
                self.stats['spk_eff'] = spk_eff
                if spk is None or spk_eff == '游戏原生':
                    speaker_music.gain = 1.0
                large = small = 0.0; gpk_l = gpk_r = 0.0; spk_peak = 0.0
                spk_cfg_now = (spk is not None, self.cfg.get('speaker_output') == '耳机孔')
                cur_hid_reopens = getattr(hid, 'reopen_count', 0)
                need_spk_assert = False
                if spk is not None:
                    if spk_cfg_now != last_spk_cfg or spk_assert == 0.0 or cur_hid_reopens != hid_reopens:
                        need_spk_assert = True
                    elif not takeover and time.monotonic() - spk_assert > 30.0:
                        need_spk_assert = True
                last_spk_cfg = spk_cfg_now
                if cur_hid_reopens != hid_reopens:
                    feedback.clear_activity(now)
                    # 重连后手柄没有已确认的扳机状态：清空旧原生反馈并下发中性 OFF。
                    last_trig = (-1, -1)
                    last_static = (None, None)
                    last_game_trig = (None, None)
                    trig_released = False
                    release_retry = 0.0
                    native_phys = [effect_off(), effect_off()]
                    if native and vpad is not None and hasattr(vpad, 'invalidate_feedback'):
                        vpad.invalidate_feedback('hid_reopen')
                    try:
                        hid.set_triggers(effect_off(), effect_off(), force=True)
                    except Exception:
                        pass
                    if vision is not None:
                        vision.reset_input_state()
                hid_reopens = cur_hid_reopens
                if need_spk_assert:   # route on change, HID reconnect, or periodically in 普通 mode only
                    spk_assert = time.monotonic()
                    try: hid.enable_speaker(headset=spk_cfg_now[1])
                    except Exception: pass
                voice_source_ok = is_verified_ww_audio_source(source_endpoint, audio_exe, fg, ww_identity_ok, audio_pid, fg_pid)
                while len(pend_l) >= HOP and out.failure is None:
                    bl, br = pend_l[:HOP], pend_r[:HOP]; pend_l, pend_r = pend_l[HOP:], pend_r[HOP:]
                    # 第一块可含上一包的尾部，不能把它挪到新包（或补静音）的时间。
                    block_time = audio_start
                    audio_start = audio_end - len(pend_l) / RATE
                    produced += HOP
                    if not active:
                        bl = _z_hop32; br = _z_hop32
                    spk_l, spk_r = bl, br
                    if ep_gain != 1.0 and source_endpoint:           # haptics only: the speaker keeps following the system volume
                        bl = np.clip(bl * ep_gain, -1, 1); br = np.clip(br * ep_gain, -1, 1)
                    wl, wr, trig = eng.process(bl, br, press)
                    vg = 1.0
                    if suppress_background:
                        if voice_gate is None:
                            try:
                                from voice_gate import VoiceGate
                                voice_gate = VoiceGate()
                            except Exception as exc:
                                voice_gate = False
                                self.log('人声识别不可用：' + str(exc))
                        if voice_gate:
                            vg = voice_gate.gain(bl, br)
                    else:
                        voice_gate = None
                    suppress_speaker = bool(spk is not None and spk_eff != '游戏原生'
                                            and self.cfg.get('speaker_suppress_music', False))
                    music_level = 1.0
                    if suppress_background or suppress_speaker:
                        if music_gate is None:
                            from voice_gate import GameSoundGate
                            music_gate = GameSoundGate()
                        recent_action = getattr(hid.buttons, 'combat_held', False) is True or (0 <= now - hid.buttons.last_action < 1.0)
                        music_level = music_gate.gain(bl, br, recent_action)
                        if suppress_background:
                            vg = min(vg, music_level)
                    else:
                        music_gate = None
                    self.stats['voice_closed'] = vg < 0.15
                    if vg < 0.999:
                        wl = wl * vg; wr = wr * vg; trig = (trig[0] * vg, trig[1] * vg)
                    wl, wr, pad_gain = duck_ww_audio(wl, wr, pad_gain, ww_direct_pad_audio, fusion)
                    tl_snd_l, tl_snd_r = wl, wr
                    if native:
                        (rleft, rright), _, color = vpad.feedback()
                        if guard_game is not None:
                            mstamp = vpad.motor_stamp() if hasattr(vpad, 'motor_stamp') else None
                            rleft, rright = stuck.motors(rleft, rright, now, stamp=mstamp)
                        large, small = rleft / 255, rright / 255
                        nl, nr = vpad.wave.pull(HOP)                  # game's own voice-coil waveform
                        if guard_game is not None and stuck.wave(
                                nl, nr, fx.last_event if fx is not None else 0.0, time.monotonic()):
                            nl = _z_hop32; nr = _z_hop32
                        if large or small or rum_tail > 0:
                            rum_tail = 12 if (large or small) else rum_tail - 1
                            rl, rr = rum.step(large, small, rgain)         # legacy rumble, if the game uses it
                        else:
                            rl = rr = _z_hop32
                        nl = nl * rgain + rl; nr = nr * rgain + rr
                        if fx is not None and fx.has_native_gain() and FUSION_ALIAS.get(fusion, fusion) != '纯用游戏':   # event tuning: grade / duck the native layer
                            g = fx.native_gain(HOP); nl = nl * g; nr = nr * g
                        nlevel = float(max(np.max(np.abs(nl)), np.max(np.abs(nr))))
                        tl_acc['nat'] = max(tl_acc['nat'], nlevel); tl_acc['mot'] = max(tl_acc['mot'], large, small)
                        gpk = vpad.spk_peak; vpad.spk_peak = 0              # game's own pad-speaker channels
                        if gpk:
                            self.stats['game_spk'] = max(self.stats.get('game_spk', 0), gpk)
                            if trace is not None:
                                trace.write(f'{int(time.time() * 1000)}\tpadspk\t{gpk}\t{self.stats.get("fx_last", "")}\n')
                            if gpk > 300 and not self.stats.get('game_spk_seen'):
                                self.stats['game_spk_seen'] = True
                                self.log(f'检测到游戏在往手柄扬声器发声音（游戏原生的扬声器音效，峰值 {gpk}）')
                        if trace is not None:
                            ms = int(time.time() * 1000)
                            if nlevel > 0.005 or large > 0 or small > 0:
                                trace.write(f'{ms}\thaptic\t{float(np.max(np.abs(nl))):.3f}\t{float(np.max(np.abs(nr))):.3f}\t{large:.2f}\t{small:.2f}\n')
                            if color != trace_color:
                                trace_color = color; trace.write(f'{ms}\tlight\t{color}\n')
                        wl, wr = fuse(wl, wr, nl, nr, nlevel, fusion, duck)
                        large = max(large, nlevel)
                        if color and color != last_color and any(color) and light.restore is None:
                            try: hid.set_lightbar(*color); last_color = color
                            except Exception: pass
                    elif takeover:
                        large, small, color = vpad.rumble()
                        tl_acc['mot'] = max(tl_acc['mot'], large, small)
                        if large or small or rum_tail > 0:
                            rum_tail = 12 if (large or small) else rum_tail - 1
                            rl, rr = rum.step(large, small, rgain)
                        else:
                            rl = rr = _z_hop32
                        wl, wr = fuse(wl, wr, rl, rr, max(large, small), fusion, duck)
                        if color and color != last_color and any(color) and light.restore is None:
                            try: hid.set_lightbar(*color); last_color = color
                            except Exception: pass
                    rendered = fx.render_active(HOP) if fx is not None else None
                    if rendered is not None:
                        fl, fr = rendered
                        tl_acc['fx'] = max(tl_acc['fx'], float(np.max(np.abs(fl))), float(np.max(np.abs(fr))))
                        wl, wr = mix_event(wl, wr, rendered, fusion)
                    if combat_on:
                        wl, wr = _mix_combat(combat_fx, wl, wr, bl, br, mech_mode,
                                             block_time, self.cfg, press, combat_buttons)
                    for group, side, kind, pressed in hid.buttons.drain():    # always drained: enabling never replays old presses
                        if active and self.cfg.get(CONTROL_HAPTICS[group]):
                            clicks.add(side, kind, pressed)
                    if shot_click.is_set():
                        shot_click.clear()
                        clicks.add('both', 'small', True)
                    if clicks.voices:
                        fl, fr = clicks.render(HOP, self.cfg.get('button_gain', 1.0))
                        wl = np.clip(wl + fl, -1, 1).astype(np.float32); wr = np.clip(wr + fr, -1, 1).astype(np.float32)
                    sp = se = None
                    spk_source = None
                    gsp = pad_tap.pull(HOP) if pad_tap is not None else None     # game's own pad-speaker sound
                    if gsp is not None and trace is not None:
                        trace.feed(gsp)                             # raw, before volume/safety scaling
                    if spk is not None:
                        if spk_eff == '全部游戏声':
                            spk.analyse(spk_l, spk_r)
                            sp = spk.render(None, vol, spk_gain)
                            spk_source = 'all'
                        elif spk_eff == '游戏原生':
                            sp = (gsp * vol * spk_gain * NATIVE_SPK_BASE).astype(np.float32) if gsp is not None else None
                            if sp is not None:
                                spk_source = 'native'
                        elif spk_eff == '特殊事件':
                            sp = _step_targeted_speaker(speaker_mixer, vol)
                            if sp is not None:
                                spk_source = 'cue'
                        if not voice_source_ok or spk_eff != '特殊事件':
                            spk_mix = 0.0
                        ev_on = voice_source_ok and fx is not None and fx.speaker_on() and spk_eff == '特殊事件'
                        if ev_on or spk_mix:                       # 特殊事件: 自定义事件显式开启时淡入淡出叠加
                            spk.analyse(spk_l, spk_r)
                            se = spk.render(None, vol, spk_gain)
                    if se is not None:                             # key event (parry, perfect dodge, ultimate...):
                        spk_want = 1.0 if ev_on else 0.0           # crossfade in / out
                        if spk_want or spk_mix:
                            old = spk_mix                          # ~3 hops fade: no clicks at the edges
                            spk_mix = min(spk_want, old + 0.34) if spk_want > old else max(spk_want, old - 0.34)
                            ramp = np.linspace(old, spk_mix, HOP, dtype=np.float32)
                            base = sp if sp is not None else np.zeros(HOP, np.float32)
                            sp = (base * (1 - ramp) + se * ramp).astype(np.float32)
                            spk_source = 'event'
                    if spk is None or spk_eff == '游戏原生':
                        speaker_music.gain = 1.0
                    if sp is not None:
                        if spk_source != 'cue' and spk_eff != '游戏原生' and (suppress_speaker or speaker_music.gain != 1.0):
                            sp = speaker_music.apply(sp, music_level if suppress_speaker else 1.0)
                        if spk_fade_in:
                            k_fade = min(144, len(sp))
                            if k_fade:
                                sp = sp.copy()
                                sp[:k_fade] *= np.linspace(0.0, 1.0, k_fade, dtype=np.float32)
                            spk_fade_in = False
                        spk_peak = max(spk_peak, float(np.max(np.abs(sp))))
                    # 最终握把总开关位于全部事件/点击混入后，不影响扬声器与扳机。
                    wl, wr = _normal_mode_haptics(wl, wr, fusion)
                    if self.cfg.get('swap_grips'):
                        wl, wr = wr, wl
                    gl_gain, gr_gain = self.cfg.get('grip_left_gain', 1.0), self.cfg.get('grip_right_gain', 1.0)
                    if gl_gain != 1.0 or gr_gain != 1.0:              # per-hand strength: everything that reaches that grip
                        wl = np.clip(wl * gl_gain, -1, 1).astype(np.float32); wr = np.clip(wr * gr_gain, -1, 1).astype(np.float32)
                    out.feed(wl, wr, sp, headset=self.cfg.get('speaker_output') == '耳机孔', source=spk_source)
                    try:
                        tl_acc['snd'] = max(tl_acc['snd'], float(np.max(np.abs(tl_snd_l))), float(np.max(np.abs(tl_snd_r))))
                    except NameError:
                        pass
                    tl_acc['out_l'] = max(tl_acc['out_l'], float(np.max(np.abs(wl)))); tl_acc['out_r'] = max(tl_acc['out_r'], float(np.max(np.abs(wr))))
                    gpk_l = max(gpk_l, float(np.max(np.abs(wl)))); gpk_r = max(gpk_r, float(np.max(np.abs(wr))))
                if len(pend_l) > 4 * HOP:          # never build up latency
                    pend_l, pend_r = pend_l[-HOP:], pend_r[-HOP:]
                for i in (0, 1):
                    trig_pressed[i] = press[i] >= (0.02 if trig_pressed[i] else 0.05)
                press_gate = bool(self.cfg.get('trigger_press_gate', True))
                static = trigger_presets.effects(self.cfg)
                side_off = (self.cfg.get(trigger_presets.preset_key('L')) == trigger_presets.OFF,
                            self.cfg.get(trigger_presets.preset_key('R')) == trigger_presets.OFF)
                raw_amp = (0 if static[0] is not None else int(round(min(1.0, trig[0] * self.cfg.get('trigger_left_gain', 1.0)) * 8)),
                           0 if static[1] is not None else int(round(min(1.0, trig[1] * self.cfg.get('trigger_right_gain', 1.0)) * 8)))
                gate_open = ((trig_pressed[0] if press_gate else True) and static[0] is None,
                             (trig_pressed[1] if press_gate else True) and static[1] is None)
                amp, trig_active, trig_hold_until = smooth_trigger_amp(raw_amp, trig_active, trig_hold_until, now, pressed=gate_open)

                def filter_ov(ov_l, ov_r):
                    out_ov = [ov_l, ov_r]
                    tg = self.cfg.get('trigger_gain', 1.0)
                    for idx, gk in ((0, 'trigger_left_gain'), (1, 'trigger_right_gain')):
                        e = out_ov[idx]
                        if e is None:
                            continue
                        if side_off[idx]:
                            out_ov[idx] = None
                        elif e[0] == 0x26 and (tg <= 0 or self.cfg.get(gk, 1.0) <= 0 or (press_gate and not trig_pressed[idx])):
                            out_ov[idx] = None
                    return out_ov[0], out_ov[1]

                trig_mode = self.cfg.get('trigger_mode', '自动')
                game_l = game_r = None
                native_ww = native and fg == WW_EXE and ww_identity_ok
                route = feedback.update(now, vpad, pad_tap, ww_direct_pad_audio, self.log) if native_ww else ''
                self.stats['ww_native_haptics'] = route
                if native:
                    game_l, game_r, _ = vpad.triggers()
                    if guard_game is not None:
                        tnow = time.monotonic()
                        tst = vpad.trigger_stamps() if hasattr(vpad, 'trigger_stamps') else None
                        game_l = stuck.trigger('L', game_l, tnow, stamp=(tst.get('L') if tst else None))
                        game_r = stuck.trigger('R', game_r, tnow, stamp=(tst.get('R') if tst else None))
                    if trace is not None and (game_l, game_r) != trace_trig:
                        trace_trig = (game_l, game_r)
                        trace.write(f"{int(time.time() * 1000)}\ttrigger\t{game_l.hex() if game_l else '-'}\t{game_r.hex() if game_r else '-'}\n")
                    game_trig = not (off(game_l) and off(game_r))
                    # a fresh command while this program has been in front for a while: a background game's
                    # latched effect must not be blamed on the browser in front
                    same_proc = not (self.proc and self.proc.name and self.proc.name.casefold() != fg.casefold())
                    if (game_trig and (game_l, game_r) != last_game_trig and time.monotonic() - feedback.fg_since > 3.0
                            and same_proc and self.caps.note(fg, 'trigger') and trig_mode == '自动'):
                        self.log(f'检测到 {fg} 自己在用自适应扳机，自动模式下暂停声音随动扳机')
                    last_game_trig = (game_l, game_r)
                    mapping = mapped.mapping
                    game_l, game_r = mapping.trigger_effects(game_l, game_r)
                sources = ('off', 'off')
                if trig_mode == '关闭':
                    if native and vpad is not None:
                        transition_gate_state(vpad, dict.fromkeys('LR'), gate_bypass, ('L', 'R'), set_gate_bypass)
                    trig_active = [False, False]; trig_hold_until = [0.0, 0.0]; amp = None
                elif native:
                    trig_released = False
                    stab_l = effect_off() if (side_off[0] and trig_mode != '纯用游戏') else stabilize_native_trigger(game_l, native_phys[0], trig_pressed[0], press_gate)
                    stab_r = effect_off() if (side_off[1] and trig_mode != '纯用游戏') else stabilize_native_trigger(game_r, native_phys[1], trig_pressed[1], press_gate)
                    native_phys = [stab_l, stab_r]
                    bike_right = dive = None
                    if bike_mode in ('air', 'boost') and trig_mode != '纯用游戏':
                        gain = self.cfg.get('trigger_gain', 1.0)
                        if not side_off[1]:
                            bike_right = boost.effect(vpad.bike_input.boost_pressed, now,
                                                      gain * self.cfg.get('trigger_right_gain', 1.0))
                        if bike_mode == 'air' and 'L2' not in mapping.bindings and hid.l2 > 8:
                            scale = min(1.0, max(0.0, gain * self.cfg.get('trigger_left_gain', 1.0)))
                            dive = effect_zones(round(force * scale) for force in DIVE_EFFECT)
                    mech_effects = (None, None)
                    if mech_mode != 'other' and self.cfg.get('ww_mech_fx', True) and trig_mode != '纯用游戏':
                        gain = self.cfg.get('trigger_gain', 1.0)
                        mech_effects = mech_trigger_effects(
                            mech_mode, tuple(trig_pressed), gain,
                            self.cfg.get('trigger_left_gain', 1.0),
                            self.cfg.get('trigger_right_gain', 1.0),
                            side_off,
                        )
                    ov = filter_ov(*mapping.trigger_effects(*fx.triggers())) if fx else (None, None)
                    effects, gates, sources = resolve_native_triggers(
                        trig_mode, (game_l, game_r), native_phys, mapping, side_off, ours,
                        control_triggers, ov, ready_gates, game_trig, self.caps.has(fg, 'trigger'),
                        bike_mode, bike_right, dive, fg == WW_EXE and ww_identity_ok,
                        mech_mode=mech_mode, mech_effects=mech_effects)
                    native_phys = [native_phys[i] if sources[i] == 'native' else effect_off() for i in (0, 1)]
                    if trig_mode == '纯用游戏' or not self.cfg.get('ww_click_gate', True):
                        new_bypass = ('L', 'R')
                    else:
                        new_bypass = tuple(side for side, eff in zip('LR', last_game_trig)
                                           if not off(eff) and gates[side] is None)
                        if any(side_off):
                            new_bypass += tuple(side for side, disabled in zip(mapping.trigger_effects('L', 'R'), side_off)
                                                if side and disabled and gates[side] is None and side not in new_bypass)
                    transition_gate_state(vpad, gates, gate_bypass, new_bypass, set_gate_bypass)
                    refresh = trigger_refresh_interval(native_ww, route == 'direct', route == 'virtual',
                                                       now - feedback.fg_since, effects)
                    if refresh is None:
                        hid.set_triggers(*effects)
                    else:
                        hid.set_triggers(*effects, refresh_interval=refresh)
                    last_trig = (-1, -1); amp = None
                elif trig_mode == '纯用游戏':
                    # no game commands reach us here; in overlay mode the game writes to the pad itself, so stay off it
                    amp = None
                elif control_triggers is not None:
                    hid.set_triggers(*resolve_overlay_triggers(control_triggers, mapped.mapping, side_off))
                    trig_released = False
                    last_trig = (-1, -1); amp = None
                else:
                    trig_released = False
                if amp is not None and fx is not None:
                    ov_l, ov_r = filter_ov(*mapped.mapping.trigger_effects(*fx.triggers()))
                    if ov_l or ov_r:                                 # event trigger effect wins for its duration
                        lf = ov_l or ours(0)
                        rf = ov_r or ours(1)
                        hid.set_triggers(lf, rf); last_trig = (-1, -1); amp = None
                if amp is not None and (amp != last_trig or static != last_static):
                    if hid.set_triggers(ours(0), ours(1), min_interval=0.05):
                        last_trig = amp; last_static = static
                now_tl = time.monotonic()
                if now_tl - tl_t >= 0.1:                          # self-check timeline: where the vibration came from
                    tl_t = now_tl; le, re_ = getattr(hid, 'last', (None, None))
                    self.timeline.append((round(time.time(), 1), *(round(tl_acc[k], 2) for k in TL_KEYS), self.stats.get('fx_last', ''),
                                          trigger_presets.effect_name(le), trigger_presets.effect_name(re_)))
                    tl_acc = dict.fromkeys(TL_KEYS, 0.0)
                self.stats.update(ww_trig_source=sources if (fg == WW_EXE and ww_identity_ok) else ('off', 'off'),
                                  level=eng.level, trigger=trig, grip=(gpk_l, gpk_r), speaker=spk_peak, xruns=out.xruns, press=(hid.l2 / 255, hid.r2 / 255), active=active, rumble=(large, small),
                                  vpad=((vpad.frames['in'], vpad.frames[1] + vpad.frames[3]) if native else
                                        (vpad.updates, vpad.feedbacks)) if vpad else None,
                                  native_trig=(game_l is not None and game_l[0] not in (0, 5), game_r is not None and game_r[0] not in (0, 5)),
                                  pressed_buttons=tuple(sorted(mapped.mapping.pressed_sources(last_phys_report))))
        except HostStartupCancelled as exc:
            self.log(str(exc))
        except Exception as exc:
            error = str(exc)
            self.log('出错：' + error)
            try:
                (ROOT / 'last-error.txt').write_text(traceback.format_exc(), 'utf8')
            except OSError:
                pass
        finally:
            endpoint_guard.close()
            if combat_fx is not None:
                combat_fx.reset()
            self.stop_ev.set()  # the capture helpers also need to stop when a device fails
            if light.restore is not None:
                try:
                    restore_color = light.resolve(time.monotonic(), False,
                                                  light.game_until(vpad), getattr(vpad, 'color', None),
                                                  commit=False)
                    if restore_color is not None:
                        hid.set_lightbar(*restore_color)
                    light.clear_restore()
                except Exception:
                    pass
            close_stream(stream)
            self.stats.update(ww_trig_source=('off', 'off'), ww_native_haptics='')
            self.stats.update(active=False, takeover=False, vpad=None, record_native=False, voice_gate=False, voice_closed=False)
            try:
                worker = self._retire_vision(vision, vpad if native else None, fx) or retiring
                if worker is not None:
                    worker.join(1.0)
            except Exception as exc:
                self.log('停止画面识别失败：' + str(exc))
            hid_released = False
            try:
                if hid is not None:
                    hid_released = bool(hid.close())
            except Exception:
                hid_released = False
            for o in (mapped.macros, mapped.output, vpad, self.recording, watcher, volume, fx.tail if fx else None):
                try:
                    if o: o.close()
                except Exception: pass
            try:
                if self.pad_tap is not None:
                    self.pad_tap.close(wait=False)
            except Exception: pass
            if iso:
                try: iso.close()
                except Exception as exc: self.log('恢复手柄可见性失败，请运行「一键恢复手柄可见性」：' + str(exc))
            try:
                if out: out.close()
            except Exception: pass
            if p: pa_end(p)
            if hid is not None and hid.read_error is None:
                tail = '已确认释放扳机并关闭手柄。' if hid_released else '未能确认释放扳机（写回失败），已关闭手柄连接。'
            else:
                tail = '已停止触感输出。'
            self.log(('已停止。原因：' + error + '\n' + tail) if error else ('已停止，' + tail))


def restore_leftover_hide():
    """A crash in 接管 / 原生透传 leaves the real pad hidden from every program (HidHide).
    Undo it as soon as the app opens - not only on the next passthrough start."""
    rp = ROOT / 'isolation-restore.json'
    if not rp.exists():
        return
    try:
        from takeover import Isolation
        Isolation(lambda m: None).restore_receipt(json.loads(rp.read_text('utf8')))
        (ROOT / 'traces').mkdir(exist_ok=True)
        with open(ROOT / 'traces' / 'app-log.txt', 'a', encoding='utf8') as f:
            f.write(time.strftime('%Y-%m-%d %H:%M:%S') + '  上次异常退出时手柄被隐藏，已自动恢复可见。\n')
    except Exception:
        pass


def main():
    try:                                    # native crashes (no Python traceback) leave their stack here
        import faulthandler
        (ROOT / 'traces').mkdir(exist_ok=True)
        faulthandler.enable(open(ROOT / 'traces' / 'crash.log', 'a', encoding='utf8'), all_threads=True)
    except Exception:
        pass
    # the audio loop must run every 5 ms; with the default 5 ms GIL switch interval the UI and the
    # screen reader could hold it for tens of ms -> speaker gaps / crackle
    sys.setswitchinterval(0.002)
    cfg = load_config()
    import i18n                            # interface language: saved choice, else the Windows display language
    i18n.set_lang(cfg.get('lang') or i18n.system_lang())
    import ui_scifi

    def save(c):
        save_config(c, CONFIG)

    def test():
        try:
            from ds_audio import test_burst
            test_burst(auto_unmute=bool(cfg.get('auto_unmute_pad', True)))
            return '测试完成：左握把低沉一下 → 右握把清脆一下 → 两边“哒哒”。'
        except Exception as exc:
            return '测试失败：' + str(exc)
    if '--demo' not in sys.argv:
        restore_leftover_hide()
    runner = ui_scifi.DemoRunner if '--demo' in sys.argv else Runner
    lp = None if '--demo' in sys.argv else ROOT / 'traces' / 'app-log.txt'
    if lp: lp.parent.mkdir(exist_ok=True)
    ui_scifi.run_ui(cfg, runner, (lambda c: None) if '--demo' in sys.argv else save, test, lp).mainloop()


def selftest():
    """PS5Haptics.exe --selftest : no GUI, run 3 s in '普通' mode, write selftest.log next to the exe."""
    lines = []
    log = lambda m: lines.append(m)
    try:
        import platform
        p = pa_new()
        lines.append(f'python {platform.python_version()} frozen={getattr(sys, "frozen", False)} portaudio={pa.get_portaudio_version_text()}')
        w = p.get_host_api_info_by_type(pa.paWASAPI)
        d = p.get_device_info_by_index(w['defaultOutputDevice'])
        lines.append(f"default {d['name']} ch={d['maxOutputChannels']} rate={d['defaultSampleRate']}")
        for lb in p.get_loopback_device_info_generator():
            lines.append(f"loopback {lb['index']} {lb['name']} ch={lb['maxInputChannels']} rate={lb['defaultSampleRate']}")
        pa_end(p)
        try:
            v = WWVision(lambda: (0.0, 0.0), cfg=DEFAULTS)
            try:
                v._tick(time.monotonic())
                v._publish()
                lines.append(f'ww_vision {v.status}')
            finally:
                v.capture.close()
            if v.ocr:
                import numpy as _np
                from PIL import Image, ImageDraw, ImageFont
                im = Image.new('RGB', (135, 113), (40, 50, 70))
                ImageDraw.Draw(im).text((67, 56), '7.4', fill=(255, 255, 255), font=ImageFont.truetype('C:/Windows/Fonts/arialbd.ttf', 44), anchor='mm')
                a = _np.asarray(im)[..., ::-1]
                lines.append('ocr reads 7.4 as ' + str(v.ocr.cooldown(_np.concatenate([a, _np.full(a.shape[:2] + (1,), 255, _np.uint8)], -1))))
        except Exception as exc:
            lines.append('ww_vision error: ' + repr(exc))
        cfg = dict(DEFAULTS); cfg.update(mode='普通', foreground_exe='')
        r = Runner(cfg, log); t = threading.Thread(target=r.run); t.start(); time.sleep(3); r.stop_ev.set(); t.join(15)
    except Exception:
        lines.append(traceback.format_exc())
    err = ROOT / 'last-error.txt'
    if err.exists():
        lines.append('last-error:\n' + err.read_text('utf8'))
    (ROOT / 'selftest.log').write_text('\n'.join(lines), 'utf8')


if __name__ == '__main__':
    if '--offload-guard' in sys.argv:          # elevated helper: Intel USB audio off while the app runs
        from sysfix import guard_offload
        guard_offload(sys.argv[sys.argv.index('--offload-guard') + 1])
    elif '--selftest' in sys.argv:
        selftest()
    else:
        main()

