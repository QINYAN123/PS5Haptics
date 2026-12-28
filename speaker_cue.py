"""DualSense 手柄精准定向扬声器引擎（纯提示音合成 + 施法窗口门控台词提取）。

设计目标：
- 平时 100% 彻底静音，绝不把日常探索 BGM、脚步或环境混音放进手柄小喇叭；
- 所有输出均为 48 kHz 单声道 float32，供上层送入 HapticOut.feed 的 ch1/ch2（绝不触碰 ch3/ch4 握把通道）；
- 零依赖破坏：内置 250 Hz 高通 / 300–3800 Hz 人声带通 / 180 Hz 低频爆炸否决分支，复用 haptic_dsp.FastSOS。
"""
import collections
import math
import time
import numpy as np
from scipy.signal import butter, sosfilt

from haptic_dsp import RATE, HOP, FastSOS

# ---------------------------------------------------------------------------
# 提示音预设参数表（专为 DualSense 迷你扬声器频响调音）
# ---------------------------------------------------------------------------

CUE_PRESETS = {
    'liberation_ready': {
        'label': '大招就绪',
        'target_peak': 0.52,
        'notes': [
            {
                'kind': 'harmonics',
                'freqs': ((1200.0, 1.0), (2400.0, 0.18), (3600.0, 0.05)),
                'duration_ms': 135.0,
                'attack_ms': 3.0,
                'decay_ms': 38.0,
                'delay_ms': 0.0,
                'gain': 1.0,
            },
        ],
    },
    'echo_ready': {
        'label': '声骸就绪',
        'target_peak': 0.48,
        'notes': [
            {
                'kind': 'harmonics',
                'freqs': ((840.0, 1.0), (1680.0, 0.12)),
                'duration_ms': 78.0,
                'attack_ms': 2.5,
                'decay_ms': 24.0,
                'delay_ms': 0.0,
                'gain': 1.0,
            },
        ],
    },
    'concerto_ready': {
        'label': '协奏满环',
        'target_peak': 0.54,
        'notes': [
            {
                'kind': 'harmonics',
                'freqs': ((960.0, 1.0), (1920.0, 0.10)),
                'duration_ms': 65.0,
                'attack_ms': 2.5,
                'decay_ms': 22.0,
                'delay_ms': 0.0,
                'gain': 0.85,
            },
            {
                'kind': 'harmonics',
                'freqs': ((1440.0, 1.0), (2880.0, 0.12)),
                'duration_ms': 95.0,
                'attack_ms': 2.5,
                'decay_ms': 32.0,
                'delay_ms': 22.0,
                'gain': 1.0,
            },
        ],
    },
    'mech_enter': {
        'label': '隧铠着装',
        'target_peak': 0.54,
        'notes': [
            {
                'kind': 'sweep',
                'f_start': 660.0,
                'f_end': 990.0,
                'overtone_ratio': 0.10,
                'duration_ms': 70.0,
                'attack_ms': 3.0,
                'decay_ms': 36.0,
                'delay_ms': 0.0,
                'gain': 0.92,
            },
            {
                'kind': 'harmonics',
                'freqs': ((1100.0, 1.0), (2200.0, 0.10)),
                'duration_ms': 55.0,
                'attack_ms': 2.0,
                'decay_ms': 20.0,
                'delay_ms': 55.0,
                'gain': 1.0,
            },
        ],
    },
    'mech_flight': {
        'label': '隧铠升空',
        'target_peak': 0.52,
        'notes': [
            {
                'kind': 'sweep',
                'f_start': 780.0,
                'f_end': 1240.0,
                'overtone_ratio': 0.08,
                'duration_ms': 90.0,
                'attack_ms': 3.5,
                'decay_ms': 42.0,
                'delay_ms': 0.0,
                'gain': 1.0,
            },
        ],
    },
    'mech_overclock': {
        'label': '隧铠超频',
        'target_peak': 0.54,
        'notes': [
            {
                'kind': 'harmonics',
                'freqs': ((1040.0, 1.0), (2080.0, 0.12)),
                'duration_ms': 55.0,
                'attack_ms': 2.5,
                'decay_ms': 22.0,
                'delay_ms': 0.0,
                'gain': 0.88,
            },
            {
                'kind': 'harmonics',
                'freqs': ((1380.0, 1.0), (2760.0, 0.14)),
                'duration_ms': 110.0,
                'attack_ms': 2.5,
                'decay_ms': 36.0,
                'delay_ms': 35.0,
                'gain': 1.0,
            },
        ],
    },
}

def _tone(freqs, duration, decay, delay=0., gain=1., attack=3.):
    return dict(kind='harmonics', freqs=freqs, duration_ms=duration, decay_ms=decay,
                delay_ms=delay, gain=gain, attack_ms=attack)


def _sweep(start, end, duration, decay, gain=1., overtone=.08):
    return dict(kind='sweep', f_start=start, f_end=end, duration_ms=duration,
                decay_ms=decay, delay_ms=0., gain=gain, attack_ms=4., overtone_ratio=overtone)


# 每个预设的起音、衰减和尾部独立，技能快速连发时仍能分辨。
CUE_PRESETS.update({
    'liberation_cast': dict(label='共鸣解放释放', target_peak=.58, cooldown_s=.60, notes=[
        _sweep(480, 960, 126, 108, .86),
        _tone(((880, 1.), (1320, .56), (1760, .30)), 218, 78, 92)]),
    'resonance_enhanced_ready': dict(label='强化共鸣技能就绪', target_peak=.56, notes=[
        _tone(((1180, 1.), (2360, .19)), 100, 49, gain=.85),
        _tone(((1760, 1.), (3520, .14)), 146, 55, 84)]),
    'resonance_enhanced_cast': dict(label='强化共鸣技能释放', target_peak=.58, cooldown_s=.60, notes=[
        _sweep(920, 1880, 92, 65, overtone=.04),
        _tone(((740, .92), (1480, .55)), 192, 61, 68)]),
    'resonance_cast': dict(label='共鸣技能释放', target_peak=.48, cooldown_s=.45, notes=[
        _tone(((1040, 1.), (1560, .47)), 115, 33, attack=2.5)]),
    'special_skill_ready': dict(label='特殊技能就绪', target_peak=.56, notes=[
        _tone(((980, 1.), (1960, .12)), 73, 37, gain=.75),
        _tone(((1310, 1.), (2620, .10)), 85, 42, 54, .89),
        _tone(((1960, 1.),), 122, 52, 108)]),
    'special_skill_cast': dict(label='特殊技能释放', target_peak=.58, cooldown_s=.60, notes=[
        _sweep(720, 1440, 118, 82),
        _tone(((1080, 1.), (2160, .15)), 158, 58, 92)]),
    'echo_cast': dict(label='声骸释放', target_peak=.50, cooldown_s=.60, notes=[
        _sweep(680, 1020, 165, 67, overtone=.16)]),
    'forte_release': dict(label='共鸣回路释放', target_peak=.54, cooldown_s=.60, notes=[
        _tone(((880, 1.), (1320, .58)), 86, 37),
        _tone(((880, .64), (1320, 1.)), 130, 50, 80, .89)]),
})

CAST_WINDOW_SECONDS = {'liberation': 2.2, 'echo': 1.5, 'forte': 1.8,
                       'resonance_enhanced': 1.8, 'special_skill': 1.8}
VALID_CAST_KINDS = tuple(CAST_WINDOW_SECONDS)


def _build_envelope(n_samples, rate, attack_ms, decay_ms, tail_fade_ms=3.0):
    """构造平滑起音、自然指数衰减并带尾端归零淡出的包络，避免点击杂音。"""
    if n_samples <= 0:
        return np.zeros(0, dtype=np.float64)
    t = np.arange(n_samples, dtype=np.float64) / rate
    env = np.exp(-t / max(decay_ms * 1e-3, 1e-4))
    attack_n = min(n_samples, max(1, int(round(rate * attack_ms * 1e-3))))
    if attack_n > 1:
        # 半余弦平滑起音，避免一阶斜率突变产生高频毛刺
        env[:attack_n] *= 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, attack_n)))
    else:
        env[0] = 0.0
    tail_n = min(n_samples // 2, max(2, int(round(rate * tail_fade_ms * 1e-3))))
    if tail_n > 1:
        env[-tail_n:] *= 0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, tail_n)))
    env[-1] = 0.0
    return env


def _synth_note(spec, rate):
    """根据单音符配置合成 float64 波形（连续相位扫频防失真）。"""
    n_samples = max(1, int(round(rate * spec['duration_ms'] * 1e-3)))
    t = np.arange(n_samples, dtype=np.float64) / rate
    if spec['kind'] == 'sweep':
        freqs = np.linspace(spec['f_start'], spec['f_end'], n_samples, dtype=np.float64)
        phase = 2.0 * math.pi * np.cumsum(freqs) / rate
        sig = np.sin(phase)
        ot = float(spec.get('overtone_ratio', 0.0))
        if ot > 0.0:
            sig = sig + ot * np.sin(2.0 * phase)
    else:
        sig = np.zeros(n_samples, dtype=np.float64)
        for freq, amp in spec['freqs']:
            sig += float(amp) * np.sin(2.0 * math.pi * float(freq) * t)
    env = _build_envelope(n_samples, rate, spec['attack_ms'], spec['decay_ms'])
    return sig * env * float(spec.get('gain', 1.0))


def _render_preset_wave(preset, rate):
    """将预设中的所有音符按各自延迟叠加并归一化到舒适峰值区（<= 0.60）。"""
    parts = []
    total_len = 0
    for spec in preset['notes']:
        offset = max(0, int(round(rate * float(spec.get('delay_ms', 0.0)) * 1e-3)))
        wave = _synth_note(spec, rate)
        parts.append((offset, wave))
        total_len = max(total_len, offset + len(wave))
    mix = np.zeros(total_len, dtype=np.float64)
    for offset, wave in parts:
        mix[offset:offset + len(wave)] += wave
    peak = float(np.max(np.abs(mix))) if total_len else 0.0
    target_peak = min(0.60, float(preset.get('target_peak', 0.45)))
    if peak > 1e-9:
        mix *= target_peak / peak
    # 留出 2 ms 绝对零尾便于高通滤波器干净收尾
    pad = max(1, int(round(rate * 0.002)))
    return np.concatenate((mix, np.zeros(pad, dtype=np.float64)))


class SpeakerCueSynthesizer:
    """48 kHz 纯 NumPy 程序合成清脆提示音引擎。

    内置 250 Hz 二阶巴特沃斯高通滤波器（去除小喇叭易破音的低频），
    支持按事件冷却去重、并发音符上限保护与台词期间动态 ducking 压低。
    """

    def __init__(self, rate=RATE, cooldown_s=1.2, max_voices=6):
        self.rate = int(rate)
        self.cooldown_s = float(cooldown_s)
        self.max_voices = max(1, int(max_voices))
        self._hp_sos = butter(2, 250.0, 'highpass', fs=self.rate, output='sos')
        self._hp = FastSOS(self._hp_sos, block_len=HOP)
        self._waveforms = {
            name: _render_preset_wave(spec, self.rate)
            for name, spec in CUE_PRESETS.items()
        }
        self._voices = []          # 元素为 [wave, cursor]
        self._last_trigger = {}    # 事件名 -> 上次触发时间戳

    @property
    def active(self):
        """当前是否有待渲染、正在渲染或高通尾音未归零的提示音。"""
        return bool(self._voices) or self._hp.active

    def trigger(self, name, now=None):
        """排入指定预设提示音；受冷却时间与并发上限约束，返回是否成功入队。"""
        wave = self._waveforms.get(name)
        if wave is None:
            return False
        ts = time.monotonic() if now is None else float(now)
        last = self._last_trigger.get(name)
        cooldown = min(self.cooldown_s, CUE_PRESETS[name].get('cooldown_s', self.cooldown_s))
        if last is not None and ts < last + cooldown:
            return False
        if len(self._voices) >= self.max_voices:
            return False
        self._last_trigger[name] = ts
        self._voices.append([wave, 0])
        return True

    def render(self, n=HOP, duck=1.0):
        """渲染长度为 n 的 float32 单声道块；完全静音时返回 None（零输出）。"""
        n = int(n)
        if n <= 0:
            return None
        if not self._voices and not self._hp.active:
            return None

        had_voices = bool(self._voices)
        mix = np.zeros(n, dtype=np.float64)
        if had_voices:
            alive = []
            for item in self._voices:
                wave, pos = item
                rem = len(wave) - pos
                if rem <= 0:
                    continue
                take = n if rem >= n else rem
                mix[:take] += wave[pos:pos + take]
                new_pos = pos + take
                if new_pos < len(wave):
                    item[1] = new_pos
                    alive.append(item)
            self._voices = alive

        peak = float(np.max(np.abs(mix)))
        y = self._hp.step(mix, peak)
        if not had_voices and not self._hp.active and float(np.max(np.abs(y))) < 1e-7:
            return None

        gain = max(0.0, float(duck))
        out = np.clip(y * gain, -0.85, 0.85).astype(np.float32)
        if not had_voices and float(np.max(np.abs(out))) < 1e-6 and not self._hp.active:
            return None
        return out

    def reset(self):
        """立即清空提示音队列、冷却记录并复位高通状态（菜单/失焦/停止时瞬时静音）。"""
        self._voices.clear()
        self._last_trigger.clear()
        self._hp.reset()


def _sanitize_mono(left, right):
    """将双声道输入安全转为有限值 float64 单声道，返回 (mono, peak)。"""
    l = np.asarray(left, dtype=np.float64)
    r = np.asarray(right, dtype=np.float64)
    n = min(len(l), len(r))
    if n <= 0:
        return np.zeros(0, dtype=np.float64), 0.0
    if len(l) != n:
        l = l[:n]
    if len(r) != n:
        r = r[:n]
    mono = (l + r) * 0.5
    hi = float(mono.max())
    lo = float(mono.min())
    if not (math.isfinite(hi) and math.isfinite(lo)):
        mono = np.nan_to_num(mono, nan=0.0, posinf=0.0, neginf=0.0)
        hi = float(mono.max())
        lo = float(mono.min())
    peak = hi if hi >= -lo else -lo
    return mono, peak


class SkillVoiceWindow:
    """施法窗口门控台词提取器。

    平时（未收到可信施法事件）100% 返回 None，且完全不调用 Silero VAD ONNX 推理；
    仅在施法候选窗内启用 80 ms 预卷释放、300–3800 Hz 人声带通与 180 Hz 低频爆炸否决。
    """

    PRE_ROLL_MS = 80
    WINDOW_MIN_S = 0.06
    WINDOW_MAX_EXTEND_S = 3.60

    SPEECH_ON = 0.34
    SPEECH_OFF = 0.16
    CONFIRM_HOPS = 2
    HOLD_HOPS = 14
    EARLY_CLOSE_HOPS = 35       # 350 ms 稳定静音后提前收窗

    LOW_VETO_RATIO = 2.4
    LOW_VETO_MIN_RMS = 0.04
    FADE_MS = 4.0
    TARGET_PEAK = 0.55
    SOFT_LIMIT = 0.62

    def __init__(self, detector=None, rate=RATE):
        self.rate = int(rate)
        self._det = detector
        self._det_external = detector is not None
        self._det_failed = False
        self.vad_error = None

        self._preroll_len = max(1, int(round(self.rate * self.PRE_ROLL_MS * 1e-3)))
        self._preroll = np.zeros(self._preroll_len, dtype=np.float64)
        self._preroll_pos = 0
        self._preroll_filled = 0

        self._fade_len = max(2, int(round(self.rate * self.FADE_MS * 1e-3)))
        self._fade_in_curve = 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, self._fade_len)))
        self._fade_out_curve = 0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, self._fade_len)))

        self._bp_sos = butter(2, [300.0, 3800.0], 'bandpass', fs=self.rate, output='sos')
        self._low_sos = butter(2, 180.0, 'lowpass', fs=self.rate, output='sos')
        self._bp_meter = FastSOS(self._bp_sos, block_len=HOP)
        self._bp_out = FastSOS(self._bp_sos, block_len=HOP)
        self._low_flt = FastSOS(self._low_sos, block_len=HOP)

        # 窗口与门控状态
        self._window_open = False
        self._window_start_ts = 0.0
        self._window_deadline_ts = 0.0
        self._window_hard_cap_ts = 0.0
        self._elapsed_samples = 0
        self._deadline_samples = 0
        self._hard_cap_samples = 0
        self._last_kind = None

        self._gate_open = False
        self._speech_count = 0
        self._hold_hops = 0
        self._has_spoken = False
        self._silence_after_speech = 0

        # 输出 FIFO（保留完整 80 ms 预卷并确保无缝衔接实时块）
        self._out_queue = collections.deque()
        self._out_queued = 0
        self._pending_fade_out = False
        self._dyn_gain = 1.0
        self._zero_mono = np.zeros(HOP, dtype=np.float64)
        self._zero_mono.setflags(write=False)

    @property
    def window_open(self):
        """当前是否处于施法候选窗口内。"""
        return self._window_open

    @property
    def speaking(self):
        """当前是否正在向扬声器输出台词。"""
        return self._gate_open or self._out_queued > 0 or self._pending_fade_out

    def _ensure_detector(self):
        """延迟实例化 Silero VAD，失败时记录错误并优雅退化为安全静音。"""
        if self._det is not None:
            return self._det
        if self._det_failed:
            return None
        try:
            from voice_gate import VoiceDetector
            self._det = VoiceDetector()
            return self._det
        except Exception as exc:
            self.vad_error = str(exc)
            self._det_failed = True
            return None

    def _reset_detector_state(self):
        """安全复位检测器内部缓存，防止跨窗口残留高概率。"""
        det = self._det
        if det is None:
            return
        if hasattr(det, 'reset') and callable(det.reset):
            try:
                det.reset()
            except Exception:
                pass
            return
        # 兼容项目内 VoiceDetector 内部状态字段
        try:
            if hasattr(det, 'ctx'):
                det.ctx.fill(0.0)
            if hasattr(det, 'buf'):
                det.buf = np.zeros(0, np.float32)
            if hasattr(det, 'state'):
                det.state.fill(0.0)
            if hasattr(det, 'prob'):
                det.prob = 0.0
            if hasattr(det, '_silent_hops'):
                det._silent_hops = 0
            if hasattr(det, 'flt') and hasattr(det.flt, 'reset'):
                det.flt.reset()
        except Exception:
            pass

    def _write_preroll(self, mono):
        """将当前块写入 80 ms 单声道环形预卷缓冲。"""
        n = len(mono)
        if n <= 0:
            return
        cap = self._preroll_len
        if n >= cap:
            self._preroll[:] = mono[-cap:]
            self._preroll_pos = 0
            self._preroll_filled = cap
            return
        first = min(n, cap - self._preroll_pos)
        self._preroll[self._preroll_pos:self._preroll_pos + first] = mono[:first]
        if first < n:
            rem = n - first
            self._preroll[:rem] = mono[first:]
            self._preroll_pos = rem
        else:
            self._preroll_pos = (self._preroll_pos + first) % cap
        self._preroll_filled = min(cap, self._preroll_filled + n)

    def _snapshot_preroll(self):
        """按时间顺序提取当前预卷缓冲内容（不改变写入指针）。"""
        filled = self._preroll_filled
        if filled <= 0:
            return np.zeros(0, dtype=np.float64)
        cap = self._preroll_len
        if filled < cap:
            return self._preroll[:filled].copy()
        pos = self._preroll_pos
        if pos == 0:
            return self._preroll.copy()
        return np.concatenate((self._preroll[pos:], self._preroll[:pos]))

    def _enqueue(self, chunk):
        if len(chunk) > 0:
            self._out_queue.append(chunk)
            self._out_queued += len(chunk)

    def _clear_queue(self):
        self._out_queue.clear()
        self._out_queued = 0

    def _dequeue(self, n):
        if self._out_queued <= 0 or n <= 0:
            return None
        take = min(n, self._out_queued)
        out = np.zeros(n, dtype=np.float64)
        written = 0
        while written < take and self._out_queue:
            head = self._out_queue[0]
            need = take - written
            if len(head) <= need:
                out[written:written + len(head)] = head
                written += len(head)
                self._out_queue.popleft()
                self._out_queued -= len(head)
            else:
                out[written:written + need] = head[:need]
                self._out_queue[0] = head[need:]
                written += need
                self._out_queued -= need
        return out

    def _apply_soft_dynamics(self, block):
        """温和动态增益（目标峰值 ~0.55）与 tanh 软限幅，避免触发重度削波。"""
        peak = float(np.max(np.abs(block)))
        if peak < 1e-7:
            return np.zeros(len(block), dtype=np.float32)
        rms = math.sqrt(float(np.dot(block, block)) / len(block))
        if rms > 0.01:
            target_g = min(2.0, max(0.55, self.TARGET_PEAK / max(peak, 1e-6)))
        else:
            target_g = min(1.0, self.TARGET_PEAK / max(peak, 1e-6))
        # 压低快、拉升慢，避免字间呼吸噪声
        alpha = 0.35 if target_g < self._dyn_gain else 0.08
        self._dyn_gain += alpha * (target_g - self._dyn_gain)
        scaled = block * self._dyn_gain
        lim = self.SOFT_LIMIT
        soft = lim * np.tanh(scaled / lim)
        return np.clip(soft, -0.85, 0.85).astype(np.float32)

    def _flush_with_fadeout(self, n):
        """立即对队列中现有音频做 4 ms 平滑淡出并清空剩余缓冲。"""
        self._pending_fade_out = False
        if self._out_queued <= 0:
            return None
        chunk = self._dequeue(n)
        self._clear_queue()
        if chunk is None or float(np.max(np.abs(chunk))) < 1e-7:
            return None
        k = min(len(chunk), self._fade_len)
        curve = self._fade_out_curve if k == self._fade_len else 0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, k)))
        chunk[:k] *= curve
        if k < len(chunk):
            chunk[k:] = 0.0
        return self._apply_soft_dynamics(chunk)

    def _close_window(self):
        self._window_open = False
        self._gate_open = False
        self._speech_count = 0
        self._hold_hops = 0
        self._silence_after_speech = 0
        self._has_spoken = False
        self._last_kind = None
        self._bp_meter.reset()
        self._bp_out.reset()
        self._low_flt.reset()

    def feed_preroll(self, left, right):
        """低开销写入 80 ms 预卷缓冲（绝对不触发 VAD 推理）。"""
        mono, _ = _sanitize_mono(left, right)
        if len(mono):
            self._write_preroll(mono)

    def trigger_cast(self, kind='liberation', now=None):
        """仅接受可信施法事件打开候选窗；已打开时温和续期但硬顶不超过 3.6 秒。"""
        if kind not in VALID_CAST_KINDS:
            return False
        ts = time.monotonic() if now is None else float(now)
        window_s = CAST_WINDOW_SECONDS[kind]
        max_samples = int(round(window_s * self.rate))
        hard_samples = int(round(self.WINDOW_MAX_EXTEND_S * self.rate))

        if not self._window_open:
            self._window_open = True
            self._last_kind = kind
            self._window_start_ts = ts
            self._window_deadline_ts = ts + window_s
            self._window_hard_cap_ts = ts + self.WINDOW_MAX_EXTEND_S
            self._elapsed_samples = 0
            self._deadline_samples = max_samples
            self._hard_cap_samples = hard_samples
            self._gate_open = False
            self._speech_count = 0
            self._hold_hops = 0
            self._has_spoken = False
            self._silence_after_speech = 0
            self._pending_fade_out = False
            self._dyn_gain = 1.0
            self._clear_queue()
            self._bp_meter.reset()
            self._bp_out.reset()
            self._low_flt.reset()
            self._reset_detector_state()
            return True

        # 已开启：温和续期，绝不超过总连续 3.6 秒硬顶
        self._last_kind = kind
        new_deadline = min(self._window_hard_cap_ts, ts + window_s)
        self._window_deadline_ts = max(self._window_deadline_ts, min(new_deadline, self._window_hard_cap_ts))
        new_samples = min(self._hard_cap_samples, self._elapsed_samples + max_samples)
        self._deadline_samples = max(self._deadline_samples, new_samples)
        return True

    def _run_detector(self, mono, peak):
        det = self._ensure_detector()
        if det is None:
            return 0.0
        try:
            if hasattr(det, '_silent_hops'):
                return float(det.feed(mono, peak))
            return float(det.feed(mono))
        except Exception as exc:
            self.vad_error = str(exc)
            if not self._det_external:
                self._det_failed = True
            return 0.0

    def process(self, left, right, now=None):
        """流式处理一帧双声道输入。窗口关闭时 100% 返回 None 且零 VAD 推理。"""
        mono, peak = _sanitize_mono(left, right)
        n = len(mono)
        if n == 0:
            return None

        # 先更新 80 ms 环形预卷
        self._write_preroll(mono)

        if not self._window_open:
            return None

        # 检查窗口硬顶（同时兼容显式 now 时间戳与纯采样计数单测）
        self._elapsed_samples += n
        expired_by_samples = self._elapsed_samples >= self._deadline_samples or self._elapsed_samples >= self._hard_cap_samples
        expired_by_time = (now is not None) and (float(now) >= self._window_deadline_ts or float(now) >= self._window_hard_cap_ts)
        if expired_by_samples or expired_by_time:
            out = self._flush_with_fadeout(n)
            self._close_window()
            return out

        # 计算人声带通能量与 180 Hz 低频能量，识别纯爆炸/巨响否决分支
        if peak < 1e-8 and not self._bp_meter.active and not self._low_flt.active:
            vocal_rms = 0.0
            low_rms = 0.0
            det_input = self._zero_mono if n == HOP else np.zeros(n, dtype=np.float64)
            prob = self._run_detector(det_input, 0.0)
        else:
            bp_sig = self._bp_meter.step(mono, peak)
            low_sig = self._low_flt.step(mono, peak)
            vocal_rms = math.sqrt(float(np.dot(bp_sig, bp_sig)) / n)
            low_rms = math.sqrt(float(np.dot(low_sig, low_sig)) / n)
            prob = self._run_detector(mono, peak)

        low_veto = (low_rms > vocal_rms * self.LOW_VETO_RATIO) and (low_rms > self.LOW_VETO_MIN_RMS)

        if low_veto:
            self._speech_count = 0
            if self._gate_open:
                self._gate_open = False
                self._hold_hops = 0
                return self._flush_with_fadeout(n)
            if self._out_queued > 0:
                return self._flush_with_fadeout(n)
            return None

        if not self._gate_open:
            if prob >= self.SPEECH_ON:
                self._speech_count += 1
                self._silence_after_speech = 0
                if self._speech_count >= self.CONFIRM_HOPS:
                    # 开门：将完整 80 ms 预卷经人声带通后平滑淡入推入队列，并把滤波器末状态交给实时分支无缝续接
                    pre = self._snapshot_preroll()
                    if len(pre) > 0:
                        zi0 = np.zeros((self._bp_sos.shape[0], 2), dtype=np.float64)
                        pre_bp, zf = sosfilt(self._bp_sos, pre, zi=zi0)
                        self._bp_out.z3[0] = zf
                        self._bp_out.active = True
                        k = min(len(pre_bp), self._fade_len)
                        curve = self._fade_in_curve if k == self._fade_len else 0.5 * (1.0 - np.cos(np.linspace(0.0, math.pi, k)))
                        pre_bp[:k] *= curve
                        self._enqueue(pre_bp)
                    else:
                        self._bp_out.reset()
                    self._gate_open = True
                    self._has_spoken = True
                    self._hold_hops = self.HOLD_HOPS
                    self._silence_after_speech = 0
                    self._pending_fade_out = False
            else:
                self._speech_count = 0
                if self._has_spoken and prob < self.SPEECH_OFF:
                    self._silence_after_speech += 1
                    elapsed_s = self._elapsed_samples / self.rate
                    if elapsed_s >= self.WINDOW_MIN_S and self._silence_after_speech >= self.EARLY_CLOSE_HOPS:
                        out = self._flush_with_fadeout(n)
                        self._close_window()
                        return out
        else:
            # 门已打开：实时推送经带通滤波的当前块（与预卷相位连续无缝）
            live_bp = self._bp_out.step(mono, peak)
            if prob >= self.SPEECH_ON:
                self._hold_hops = self.HOLD_HOPS
                self._silence_after_speech = 0
            elif prob < self.SPEECH_OFF:
                self._hold_hops = max(0, self._hold_hops - 1)
                self._silence_after_speech += 1
            else:
                self._silence_after_speech = 0

            if self._hold_hops <= 0:
                self._gate_open = False
                self._speech_count = 0
                self._enqueue(live_bp)
                return self._flush_with_fadeout(n)
            self._enqueue(live_bp)

        if self._out_queued > 0:
            chunk = self._dequeue(n)
            if chunk is not None:
                return self._apply_soft_dynamics(chunk)
        return None

    def reset(self):
        """毫秒级清空窗口、预卷缓冲、队列与滤波器状态（菜单/失焦/载具/停止时调用）。"""
        self._close_window()
        self._clear_queue()
        self._pending_fade_out = False
        self._preroll.fill(0.0)
        self._preroll_pos = 0
        self._preroll_filled = 0
        self._dyn_gain = 1.0
        self._reset_detector_state()


class TargetedSpeakerMixer:
    """便捷组合器：将纯提示音合成器与施法台词窗口统一混流。

    台词播放期间自动将提示音压低 约 2.85 dB（0.72×）；无任何有效内容时严格返回 None。
    """

    DUCK_FACTOR = 0.72

    def __init__(self, detector=None, rate=RATE):
        self.rate = int(rate)
        self.cue = SpeakerCueSynthesizer(rate=self.rate)
        self.voice = SkillVoiceWindow(detector=detector, rate=self.rate)

    def trigger_cue(self, name, now=None):
        return self.cue.trigger(name, now=now)

    def trigger_cast(self, kind='liberation', now=None):
        return self.voice.trigger_cast(kind, now=now)

    def step(self, left, right, enable_chime=True, enable_voice=True, now=None):
        n = min(len(left), len(right))
        if n <= 0:
            return None

        if enable_voice:
            voice_pcm = self.voice.process(left, right, now=now)
        else:
            if self.voice.window_open or self.voice.speaking:
                self.voice.reset()
            self.voice.feed_preroll(left, right)
            voice_pcm = None

        duck = self.DUCK_FACTOR if self.voice.speaking else 1.0
        if enable_chime:
            cue_pcm = self.cue.render(n=n, duck=duck)
        else:
            if self.cue.active:
                self.cue.reset()
            cue_pcm = None

        if voice_pcm is None and cue_pcm is None:
            return None
        if voice_pcm is None:
            return cue_pcm
        if cue_pcm is None:
            return voice_pcm
        return np.clip(voice_pcm + cue_pcm, -0.85, 0.85).astype(np.float32)

    def reset(self):
        self.cue.reset()
        self.voice.reset()
