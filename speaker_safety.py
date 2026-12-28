"""Streaming speaker protection; tuning defaults, not a measured driver calibration.

Only speaker/headset PCM is processed. Grip channels must never pass through this.
5 ms lookahead catches transients before attenuation; no waveshaping or auto boost.
"""
from collections import deque
import math
import numpy as np
from scipy.signal import butter, lfilter, lfilter_zi
from scipy.ndimage import maximum_filter1d

from haptic_dsp import FastSOS


class SpeakerSafety:
    def __init__(self, rate=48000, headset=False, edge=False):
        self.rate = rate
        self.headset = headset
        self.edge = bool(edge)
        self.delay = round(rate * .005)
        # Even delay makes the forward maximum window unambiguous.
        self.delay += self.delay % 2
        self.pending = np.zeros(self.delay)
        self.sos = np.vstack((butter(2, 180, 'highpass', fs=rate, output='sos'),
                              butter(2, 6500, 'lowpass', fs=rate, output='sos')))
        self.flt = FastSOS(self.sos, block_len=round(rate * .01))
        self.gain = 1.0
        self.attack_kernel = np.ones(self.delay + 1) / (self.delay + 1)
        self.attack_zi = lfilter_zi(self.attack_kernel, [1.])
        self._attack_zi_one = self.attack_zi.copy()
        self.release = math.exp(-1 / (rate * .080))
        self._rel_pows = self.release ** np.arange(1, round(rate * .05) + 1)
        self.ceiling = .95 if headset else (.68 if self.edge else .76)
        self.limited_samples = 0
        self.invalid_samples = 0
        self.by_source = {}
        # 统计归属于延迟线中的原始输入，不把上一分路的尾音算到本块。
        self._stats_pending = deque([(None, None, self.delay)])
        self._pending_active = False

    def _source_entry(self, key):
        entry = self.by_source.get(key)
        if entry is None:
            entry = {'samples': 0, 'limited': 0, 'peak_in': 0.0, 'min_gain': 1.0}
            self.by_source[key] = entry
        return entry

    def _record_source(self, source, raw, peak, gains=None, audible=None):
        n = len(raw)
        if n <= 0:
            return
        key = str(source) if source else 'default'
        entry = self._source_entry(key)
        entry['samples'] += n
        if peak > entry['peak_in']:
            entry['peak_in'] = float(peak)
        # 只有真实输入超过静音阈值、延迟输出也有信号，才可能发生有效压低。
        mask = np.abs(raw) > 1e-4 if peak > 1e-4 else None
        self._stats_pending.append((key, mask, n))
        pos = 0
        while pos < n:
            route, active, count = self._stats_pending.popleft()
            take = min(n - pos, count)
            if gains is not None and route is not None and active is not None:
                g = gains[pos:pos + take]
                valid = active[:take] & (np.abs(audible[pos:pos + take]) > 1e-4) & (g < .999)
                limited = int(np.count_nonzero(valid))
                if limited:
                    self.limited_samples += limited
                    target = self._source_entry(route)
                    target['limited'] += limited
                    target['min_gain'] = min(target['min_gain'], float(np.min(g, where=valid, initial=1.0)))
            if take < count:
                rest = None if active is None else active[take:]
                self._stats_pending.appendleft((route, rest, count - take))
            pos += take

    def stats_summary(self):
        """返回分路限幅统计摘要（供周期性日志诊断）。"""
        parts = []
        for k, v in self.by_source.items():
            if v['samples'] <= 0 and not v['limited']:
                continue
            att_db = -20.0 * math.log10(max(v['min_gain'], 1e-6)) if v['min_gain'] < 0.9999 else 0.0
            parts.append(f"{k}:峰={v['peak_in']:.2f},限幅={v['limited']}/{v['samples']},衰减={att_db:.1f}dB")
        return ' | '.join(parts) if parts else '无'

    def reset_period_stats(self):
        """重置周期性分路统计，保留累计 limited_samples / invalid_samples。"""
        self.by_source.clear()

    def process(self, samples, source=None):
        x = np.asarray(samples, dtype=np.float64)
        if x.ndim != 1:
            raise ValueError('speaker PCM must be mono')
        n = len(x)
        if not n:
            return x.astype(np.float32)
        hi = float(x.max()); lo = float(x.min())
        if not (math.isfinite(hi) and math.isfinite(lo)):
            self.invalid_samples += int(np.count_nonzero(~np.isfinite(x)))
            x = np.nan_to_num(x, nan=0., posinf=0., neginf=0.)
            hi = float(x.max()); lo = float(x.min())
        peak = hi if hi >= -lo else -lo
        raw_input, raw_peak = x, peak
        attack_one = float(np.abs(self.attack_zi - self._attack_zi_one).max()) < 1e-9
        if peak < 1e-9 and (self.headset or not self.flt.active) and not self._pending_active and self.gain > 1.0 - 1e-9 and attack_one:
            self._record_source(source, raw_input, raw_peak)
            return np.zeros(n, dtype=np.float32)
        # Reject corrupt numeric values without poisoning persistent filter state.
        if peak > 16.0:
            x = np.clip(x, -16., 16.)
            peak = 16.0
        if not self.headset:
            x = self.flt.step(x, peak)
        joined = np.concatenate((self.pending, x))
        jhi = float(joined.max()); jlo = float(joined.min())
        jpeak = jhi if jhi >= -jlo else -jlo
        if jpeak <= self.ceiling and self.gain > 1.0 - 1e-9 and attack_one:
            self.gain = 1.0
            out = joined[:n]
            self.pending = joined[n:].copy()
            self._pending_active = jpeak >= 1e-9
            self._record_source(source, raw_input, raw_peak)
            return out.astype(np.float32)
        if jpeak <= self.ceiling:
            pows = self._rel_pows[:n] if n <= len(self._rel_pows) else (self.release ** np.arange(1, n + 1))
            gains = 1.0 - (1.0 - self.gain) * pows
            self.gain = float(gains[-1])
        else:
            peaks = maximum_filter1d(np.abs(joined), size=self.delay + 1,
                                     origin=-(self.delay // 2), mode='constant')[:n]
            if float(peaks.max()) <= self.ceiling:
                pows = self._rel_pows[:n] if n <= len(self._rel_pows) else (self.release ** np.arange(1, n + 1))
                gains = 1.0 - (1.0 - self.gain) * pows
                self.gain = float(gains[-1])
            else:
                targets = np.minimum(1., self.ceiling / np.maximum(peaks, 1e-12))
                gains = np.empty(n)
                g = self.gain
                rel = self.release
                for i, target in enumerate(targets):
                    g = min(float(target), 1. - (1. - g) * rel)
                    gains[i] = g
                self.gain = g
        # Spread attenuation over the lookahead, avoiding an audible gain step.
        gains, self.attack_zi = lfilter(self.attack_kernel, [1.], gains, zi=self.attack_zi)
        self._record_source(source, raw_input, raw_peak, gains, joined[:n])
        out = joined[:n] * gains
        self.pending = joined[n:].copy()
        self._pending_active = bool(float(np.abs(self.pending).max()) >= 1e-9) if len(self.pending) else False
        return out.astype(np.float32)
