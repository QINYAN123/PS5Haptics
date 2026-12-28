"""鸣潮游戏事件与音频瞬态合成的双握把增量；不访问设备、不生成按键或扳机指令。"""
from collections import deque
import math
import threading

import numpy as np

from haptic_dsp import RATE, HOP, FastSOS, butter


_MODES = ('ground', 'flight', 'overclock')
_BUTTONS = {'square', 'triangle', 'circle', 'cross', 'r1', 'l2', 'r2'}
_ZERO = np.zeros(HOP, np.float32)
_ZERO.setflags(write=False)
_RAMP = np.arange(1, HOP + 1, dtype=np.float32) / HOP
_ANGLE = np.arange(HOP, dtype=np.float64) * (2 * np.pi * 44 / RATE)


def _burst(ms, f0, f1, amp, decay):
    """预合成载波；两端余弦收边，扫频按瞬时频率积分。"""
    t = np.arange(round(RATE * ms / 1000), dtype=np.float64) / RATE
    d = ms / 1000
    phase = 2 * np.pi * t * (f0 + (f1 - f0) * t / (2 * d))
    end = (len(t) - 1) / RATE
    env = np.sin(0.5 * np.pi * np.minimum(t / .004, 1)) ** 2
    env *= np.sin(0.5 * np.pi * np.minimum((end - t) / .009, 1)) ** 2
    return (amp * env * np.exp(-t / decay) * np.sin(phase)).astype(np.float32)


def _pair(first, second, delay=0):
    n = round(RATE * delay / 1000)
    mix = np.zeros(max(len(first), n + len(second)), np.float32)
    mix[:len(first)] = first
    mix[n:n + len(second)] += second
    return mix


_WAVES = {
    'square': _pair(_burst(80, 85, 63, .56, .055), _burst(65, 155, 155, .20, .025)),
    'triangle': _pair(_burst(120, 88, 59, .66, .073), _burst(70, 155, 155, .24, .032)),
    'r2': _pair(_burst(140, 90, 58, .66, .081), _burst(75, 155, 155, .21, .033)),
    'jet': _burst(130, 52, 118, .64, .16),
    'overload': _pair(_burst(280, 50, 50, .73, .16), _burst(110, 190, 190, .23, .062)),
    'armor': _burst(100, 56, 56, .49, .062),
    'hit': _pair(_burst(46, 105, 105, .56, .037), _burst(34, 170, 170, .20, .022)),
    'parry': _pair(_burst(32, 215, 215, .50, .025), _burst(36, 140, 140, .48, .029), 43),
}


# 预混左右手；实时渲染时动态增益在声部求和后只计算一次。
_STEREO = {(name, side): np.stack((wave * (.82 if side else 1.),
                                   wave * (1. if side else .82)))
           for name, wave in _WAVES.items() for side in (False, True)}


def _strength(x):
    try:
        v = float(x)
    except (TypeError, ValueError, OverflowError):
        return 0.
    return max(0., min(1., v)) if math.isfinite(v) else 0.


def _block(x):
    if x is None:
        return _ZERO
    v = np.asarray(x)
    if v.shape != (HOP,) or v.dtype.kind not in 'fiu':
        return _ZERO
    # 非法音频不可污染滤波器的跨块状态；不改动调用方缓冲。
    if not np.isfinite(v).all():
        v = np.nan_to_num(v, nan=0., posinf=0., neginf=0.)
    return np.clip(v, -1., 1.)


class WWCombatHaptics:
    """step/reset 由音频消费者使用；on_button 可由独立输入线程调用。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = deque(maxlen=32)
        self._held = set()
        self._low = [FastSOS(butter(2, 210, 'lowpass', fs=RATE, output='sos')) for _ in range(2)]
        self._hi = [FastSOS(butter(2, (800, 10000), 'bandpass', fs=RATE, output='sos')) for _ in range(2)]
        self._edge = [FastSOS(butter(2, (2800, 11000), 'bandpass', fs=RATE, output='sos')) for _ in range(2)]
        self.reset()

    def reset(self):
        with self._lock:
            self._pending.clear()
            self._held.clear()
        for flt in self._low + self._hi + self._edge:
            flt.reset()
        self._voices = []
        self._fast = [0.] * 3
        self._slow = [0.] * 3
        self._last = [-math.inf] * 3
        self._hit_until = self._parry_until = -math.inf
        self._phase = self._engine = 0.
        self._weight = .45
        self._side = False
        self._l2 = False
        self._category = None

    def on_button(self, name, pressed, mech_mode, now):
        k = str(name).lower()
        if k not in _BUTTONS:
            return
        with self._lock:
            if pressed:
                if k in self._held:
                    return
                self._held.add(k)
                self._pending.append((k, mech_mode, float(now)))
            else:
                self._held.discard(k)

    def _voice(self, name, dynamic=False):
        # 同一个块内极端连点也不堆积延迟、不中途截断正在播放的脉冲。
        if len(self._voices) >= 12:
            return
        self._side = not self._side
        self._voices.append((_STEREO[name, self._side], 0, dynamic))

    def _onset(self, i, pair, l, r, peaks, now):
        a = pair[0].step(l, peaks[0])
        b = pair[1].step(r, peaks[1])
        # 左右声道分别取能量，避免反相信号求和后误判静音。
        e = math.sqrt((float(np.dot(a, a)) + float(np.dot(b, b))) / (2 * HOP))
        prev = self._fast[i]
        self._fast[i] = .66 * e + .34 * prev
        slow = self._slow[i]
        self._slow[i] = slow + .09 * (e - slow)
        return (e > (.045 if i == 0 else .025) and e > slow * 1.85
                and e > prev * 1.42 + .008 and now - self._last[i] >= (.12 if i == 0 else .09))

    def step(self, bl, br, mech_mode, now, enabled_mech=True, enabled_combat=True, l2=0.0, r2=0.0):
        mech = mech_mode in _MODES
        category = 'mech' if mech and enabled_mech else 'human' if mech_mode == 'other' and enabled_combat else None
        old = self._category
        self._category = category
        if category != old:
            self._hit_until = self._parry_until = -math.inf
            self._fast[:] = [0.] * 3
            self._slow[:] = [0.] * 3
            for flt in self._low + self._hi + self._edge:
                if flt.active:
                    flt.reset()
        presses = ()
        if self._lock.acquire(False):
            try:
                self._l2 = 'l2' in self._held
                if self._pending:
                    presses = tuple(self._pending)
                    self._pending.clear()
            finally:
                self._lock.release()
        # 场景切换时在一个音频块内淡出旧声部，禁用时不再响应该类事件。
        fading = self._voices if old != category else ()
        if old != category:
            self._voices = []
        for k, event_mode, ts in presses:
            if category is None or not 0 <= now - ts <= .26 or event_mode != mech_mode:
                continue
            if mech:
                if k in ('square', 'triangle', 'r2'):
                    self._voice('overload' if k == 'r2' and mech_mode == 'overclock' else k, True)
                elif k in ('circle', 'r1'):
                    self._voice('jet', True)
            elif k in ('square', 'triangle'):
                self._hit_until = ts + .26
            elif k in ('r1', 'circle'):
                self._parry_until = ts + .24
        if category is None and not fading and self._engine == 0.:
            return _ZERO, _ZERO
        left, right = _block(bl), _block(br)
        peaks = (float(np.abs(left).max()), float(np.abs(right).max()))
        # 始终跟踪本模态的底噪，避免“按键时才启滤波”把持续背景音乐误作打击。
        if category == 'mech' and self._onset(0, self._low, left, right, peaks, now):
            self._voice('armor')
            self._last[0] = now
        if category == 'human':
            hit = self._onset(1, self._hi, left, right, peaks, now)
            edge = self._onset(2, self._edge, left, right, peaks, now)
            if edge and now <= self._parry_until:
                self._voice('parry')
                self._last[2] = now
                self._parry_until = -math.inf
            elif hit and now <= self._hit_until:
                self._voice('hit')
                self._last[1] = now
        target_weight = .45 + min(.90, max(peaks) * 2.2)
        gain = self._weight
        self._weight += (.90 if target_weight > gain else .45) * (target_weight - gain)
        target = 0.
        if category == 'mech' and mech_mode == 'flight':
            target = .06 + .10 * max(float(self._l2), _strength(l2)) + min(.06, max(peaks) * .10)
        prev = self._engine
        self._engine += (.44 if target > prev else .34) * (target - prev)
        if not target and self._engine < .00005:
            self._engine = 0.
        if not (self._voices or fading or prev or self._engine):
            return _ZERO, _ZERO
        out = np.zeros((2, HOP), np.float32)
        if prev or self._engine:
            wave = np.sin(_ANGLE + self._phase) * (prev + (self._engine - prev) * _RAMP)
            self._phase = (self._phase + HOP * 2 * np.pi * 44 / RATE) % (2 * np.pi)
            out[0] = wave
            out[1] = -wave
        keep = []
        weighted = None
        for bank, fade in ((fading, True), (self._voices, False)):
            for wave, pos, dynamic in bank:
                part = wave[:, pos:pos + HOP]
                n = part.shape[1]
                if fade:
                    part = part * (1 - _RAMP[:n])
                if dynamic:
                    if weighted is None:
                        weighted = np.zeros_like(out)
                    weighted[:, :n] += part
                else:
                    out[:, :n] += part
                if not fade and pos + n < wave.shape[1]:
                    keep.append((wave, pos + n, dynamic))
        if weighted is not None:
            out += weighted * (gain + _RAMP * (self._weight - gain))
        self._voices = keep
        out /= .92
        np.tanh(out, out=out)
        out *= .92
        return out[0], out[1]
