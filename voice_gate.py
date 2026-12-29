"""Stops pure dialogue from shaking the grips. Uses the Silero voice detector (models/silero_vad.onnx, MIT).

Only a clean voice closes the gate: the detector's confidence collapses as soon as other sounds cover the
voice, and any big sudden sound reopens it at once, so fights with talking in them stay as they are.
"""
import math
import pathlib
import sys

import numpy as np
from scipy.signal import butter
from haptic_dsp import FastSOS, HOP

ROOT = pathlib.Path(getattr(sys, '_MEIPASS', pathlib.Path(__file__).resolve().parent))   # the packaged app carries the model inside
RATE = 48000
WINDOW = 512              # 32 ms at 16 kHz, what the model takes
CONTEXT = 64


def suppression_enabled(config, scene=None):
    """Use the scene's saved choice, including preferences from older versions."""
    scene = scene or config.get('scene', '游戏')
    scenes = config.get('scenes') or {}
    settings = scenes.get(scene, {})
    if settings.get('voice_gate') is False or (scene == '游戏' and config.get('voice_gate') is False):
        return False
    if 'suppress_background' in settings:
        return bool(settings['suppress_background'])
    if 'voice_gate' in settings:
        return bool(settings['voice_gate'])
    # Before scene settings existed, the saved voice gate applied to games.
    if not scenes and scene == '游戏':
        return bool(config.get('voice_gate', True))
    return scene == '游戏'


class VoiceDetector:
    """48 kHz mono blocks in, speech probability out."""

    def __init__(self, model=None):
        import onnxruntime as ort
        so = ort.SessionOptions(); so.intra_op_num_threads = 1; so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(str(model or ROOT / 'models' / 'silero_vad.onnx'), so, providers=['CPUExecutionProvider'])
        self.flt = FastSOS(butter(6, 7000, 'lowpass', fs=RATE, output='sos'))
        self.phase = 0; self.buf = np.zeros(0, np.float32); self.ctx = np.zeros(CONTEXT, np.float32)
        self.state = np.zeros((2, 1, 128), np.float32); self.sr = np.array(16000, np.int64)
        self.prob = 0.0
        self._silent_hops = 0

    def feed(self, mono, block_peak=None):
        n = len(mono)
        if block_peak is None:
            block_peak = float(np.max(np.abs(mono))) if n else 0.0
        if block_peak < 1e-8 and not self.flt.active:
            self._silent_hops += 1
            if self._silent_hops >= 6:
                # Sustained digital silence: drain complete, keep phase aligned and reset VAD once cleanly.
                if self._silent_hops == 6:
                    self.ctx.fill(0.0); self.buf = np.zeros(0, np.float32)
                    self.state.fill(0.0); self.prob = 0.0
                self.phase = (self.phase - n) % 3
                return self.prob
        else:
            self._silent_hops = 0
        y = self.flt.step(mono, block_peak)
        y = y[self.phase::3].astype(np.float32)             # 48 -> 16 kHz
        self.phase = (self.phase - n) % 3
        self.buf = np.concatenate([self.buf, y])
        while len(self.buf) >= WINDOW:
            w = self.buf[:WINDOW]; self.buf = self.buf[WINDOW:]
            x = np.concatenate([self.ctx, w])[None]
            out, self.state = self.sess.run(None, {'input': x, 'state': self.state, 'sr': self.sr})
            self.ctx = w[-CONTEXT:]; self.prob = float(out[0][0])
        return self.prob


class VoiceGate:
    """gain(block_l, block_r, impact) -> what to multiply this block's sound haptics by.

    A sentence keeps a steady loudness, and a voice has next to nothing below 120 Hz and little sustained
    energy above 5 kHz. So once the gate has learned the voice, a block well above its recent peak, or a jump
    in the low or the high end, means something else joined in: open at once and stay open for a moment."""
    ON = 0.85              # a clean voice sits close to 1
    OFF = 0.5
    CONFIRM = 3            # hops above ON before closing (30 ms: a single stray window is not speech)
    HOLD = 12              # hops the gate stays closed across a gap between syllables
    LEARN = 15             # hops spent learning the voice's level after closing
    OVER = 1.5             # block loudness over the voice's recent peak that counts as another sound
    LOW_OVER = 2.5         # the same for the part below 120 Hz
    HIGH_OVER = 2.0        # and for the part above 5 kHz (metal on metal)
    REOPEN = 40            # hops the gate may not close again after that
    FLOOR = 0.1            # what remains while closed
    CLOSE, OPEN = 0.25, 0.8   # smoothing per hop

    def __init__(self, detector=None):
        self.det = detector or VoiceDetector()
        self.count = 0; self.hold = 0; self.closed = False; self.g = 1.0; self.block = 0
        self.age = 0; self.peak = 0.0; self.low_peak = 0.0; self.high_peak = 0.0
        self.flt_low = FastSOS(butter(2, 120, 'lowpass', fs=RATE, output='sos'))
        self.flt_high = FastSOS(butter(2, 5000, 'highpass', fs=RATE, output='sos'))
        self._zero_mono = np.zeros(HOP, dtype=np.float64)
        self._zero_mono.setflags(write=False)
        self._has_peak_det = hasattr(self.det, '_silent_hops')

    def gain(self, left, right, impact=0.0):
        n = len(left)
        pk = max(float(np.max(np.abs(left))), float(np.max(np.abs(right)))) if n else 0.0
        if pk < 1e-8 and not self.flt_low.active and not self.flt_high.active:
            mono = self._zero_mono if n == HOP else np.zeros(n, dtype=np.float64)
            p = self.det.feed(mono, pk) if self._has_peak_det else self.det.feed(mono)
            level = low = high = 0.0
        else:
            mono = (np.asarray(left, np.float64) + np.asarray(right, np.float64)) * 0.5
            p = self.det.feed(mono, pk) if self._has_peak_det else self.det.feed(mono)
            lo = self.flt_low.step(mono, pk)
            hi = self.flt_high.step(mono, pk)
            level = math.sqrt(float(np.dot(mono, mono)) / n) if n else 0.0
            low = math.sqrt(float(np.dot(lo, lo)) / n) if n else 0.0
            high = math.sqrt(float(np.dot(hi, hi)) / n) if n else 0.0
        if self.closed and self.age >= self.LEARN and (level > self.peak * self.OVER or low > max(self.low_peak, 0.003) * self.LOW_OVER
                                                       or high > max(self.high_peak, 0.003) * self.HIGH_OVER):
            self.closed = False; self.hold = 0; self.count = 0; self.block = self.REOPEN
        if self.block:
            self.block -= 1
        else:
            self.count = self.count + 1 if p >= self.ON else 0
            if self.count >= self.CONFIRM:
                if not self.closed:
                    self.age = 0; self.peak = level; self.low_peak = low; self.high_peak = high
                self.closed = True; self.hold = self.HOLD
            elif p < self.OFF:
                self.hold = max(0, self.hold - 1)
                if not self.hold:
                    self.closed = False
        if self.closed:
            self.age += 1
            self.peak = max(level, self.peak * 0.998); self.low_peak = max(low, self.low_peak * 0.998); self.high_peak = max(high, self.high_peak * 0.998)
        want = self.FLOOR if self.closed else 1.0
        self.g += (self.OPEN if want > self.g else self.CLOSE) * (want - self.g)
        return self.g


class GameSoundGate:
    """按操作和已学到的游戏背景，放行瞬态与持续的战斗音效。"""

    def __init__(self):
        self.window = np.hanning(480) / 240
        self.background = np.zeros(120)
        self.previous = np.zeros(120)
        self._attack_floor = None
        self._cold_floor = False
        self.age = 0
        self.hold = 0
        self.level = 0.0

    def gain(self, left, right, attack=False):
        if attack:
            if self._attack_floor is None:
                # 长按前的音乐包络作为判定下限，避免自然衰减后反把同一首音乐放行。
                self._attack_floor = self.background.copy()
                self._cold_floor = self.age < 6
            base = self._attack_floor
        else:
            if self._attack_floor is not None:
                # 冷启动的临时参照可能含战斗声，不能把它带回背景模型。
                if not self._cold_floor:
                    self.background = self._attack_floor
                self._attack_floor = None
            base = self.background

        arr_l = np.asarray(left, np.float64)
        arr_r = np.asarray(right, np.float64)
        pk = max(float(np.max(np.abs(arr_l))), float(np.max(np.abs(arr_r)))) if len(arr_l) else 0.0
        if not math.isfinite(pk):
            arr_l = np.nan_to_num(arr_l, nan=0.0, posinf=0.0, neginf=0.0)
            arr_r = np.nan_to_num(arr_r, nan=0.0, posinf=0.0, neginf=0.0)
            pk = max(float(np.max(np.abs(arr_l))), float(np.max(np.abs(arr_r)))) if len(arr_l) else 0.0
        if pk < 1e-8:
            self.previous.fill(0.)
            self.background *= .996
            if self._attack_floor is not None:
                self._attack_floor *= .996
            if self.age % 64 == 0:
                if self.background.max() < 1e-7:
                    self.background.fill(0.)
                if self._attack_floor is not None and self._attack_floor.max() < 1e-7:
                    self._attack_floor.fill(0.)
        else:
            # 分别取左右声道，避免反相的技能音在混单声道时抵消。
            spectrum = np.abs(np.fft.rfft(np.asarray((arr_l, arr_r)) * self.window, axis=1))
            bins = spectrum[:, 1:121].max(axis=0)
            if not np.isfinite(bins).all():
                bins = np.nan_to_num(bins, nan=0.0, posinf=0.0, neginf=0.0)
            if self.age < 6:
                if attack:
                    # 冷启动无按键前样本，仅在最初的 60 ms 标定一次比较下限。
                    np.maximum(base, bins, out=base)
            else:
                onset = bins > np.maximum(np.maximum(base * (1.35 if attack else 1.9), self.previous * 1.35), .0008)
                opened = (np.count_nonzero(onset) >= (9 if attack else 14)
                        and np.count_nonzero(onset[:22]) >= 2 and np.count_nonzero(onset[22:]) >= 4)
                loud = (bins @ bins) > (base @ base) * (1.45 if attack else 1.65)
                if loud and not opened:
                    if attack:
                        # 持续连击不要求每帧都比上一帧再强 35%；但要求明显高于音乐包络，避免轻度副歌渐强漏振。
                        opened = np.count_nonzero(bins > np.maximum(base * 1.40, .0012)) >= 8
                        impact_ref = base
                    else:
                        # 非操作时必须既超过音乐包络，又是新起音，周期性鼓点不续门。
                        impact_ref = np.maximum(base, self.previous)
                    if not opened:
                        impact = bins > np.maximum(impact_ref * 2., .006)
                        opened = bool(impact[:8].any() or impact[22:].any())
                if opened:
                    self.hold = 14
            self.background *= .996
            if not attack:
                np.maximum(self.background, bins, out=self.background)
            elif self._attack_floor is not None and self.age >= 6:
                # 战斗帧绝不抬高参照下限；仅当切到明显更安静的环境/底噪场景时同步衰减，避免松手跳回旧高峰值。
                if (bins @ bins) < (self._attack_floor @ self._attack_floor) * .15:
                    np.maximum(self._attack_floor * .996, np.minimum(self._attack_floor, bins), out=self._attack_floor)
            self.previous = bins
        self.age += 1
        if self.hold:
            self.hold -= 1
            self.level = 1.0
        else:
            self.level *= .65
            if self.level < .01:
                self.level = 0.0
        return self.level
