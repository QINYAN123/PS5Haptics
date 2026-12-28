"""手柄扬声器仅播放用户放入 sounds 目录的 PCM WAV。"""
from collections import deque
from pathlib import Path
import os
import queue
import stat
import struct
import threading
import time
import wave
import weakref

import numpy as np


EVENTS = frozenset("""
liberation_ready liberation_cast echo_ready echo_cast forte_release concerto_ready
resonance_enhanced_ready resonance_enhanced_cast resonance_cast special_skill_ready
special_skill_cast mech_enter mech_flight mech_overclock
""".split())
RATE = 48000
PEAK = np.float32(0.70)


def _decode(path):
    with wave.open(str(path), 'rb') as stream:
        channels, width, rate, frames, codec, _ = stream.getparams()
        if (codec != 'NONE' or channels not in (1, 2) or width not in (1, 2, 3, 4)
                or not 1 <= rate <= 384000 or not 0 < frames <= 4 * rate):
            return None
        raw = stream.readframes(frames)
    if len(raw) != channels * width * frames:
        return None
    if width == 3:
        u = np.frombuffer(raw, np.uint8).reshape(-1, 3).astype(np.int32)
        data = ((u[:, 0] | (u[:, 1] << 8) | (u[:, 2] << 16)) ^ 0x800000) - 0x800000
    else:
        data = np.frombuffer(raw, {1: 'u1', 2: '<i2', 4: '<i4'}[width])
    samples = data.astype(np.float32)
    if width == 1:
        samples -= 128
    samples *= 1.0 / (1 << (8 * width - 1))
    samples = samples.reshape(frames, channels).mean(axis=1)
    if rate != RATE:
        count = max(1, round(frames * RATE / rate))
        samples = np.interp(np.arange(count) * (rate / RATE), np.arange(frames), samples).astype(np.float32)
    gain = min(1., float(PEAK) / max(1e-9, float(np.max(np.abs(samples)))))
    samples *= gain
    fade = min(144, len(samples) // 2)
    if fade:
        ramp = np.linspace(0., 1., fade, dtype=np.float32)
        samples[:fade] *= ramp
        samples[-fade:] *= ramp[::-1]
    return samples


class _WavCache:
    """后台独占文件访问，整批替换快照。音频线程只读已发布的数组。"""
    def __init__(self, directory):
        self.directory = directory
        self.entries = {}
        self.requests = queue.SimpleQueue()
        self.next_scan = float('inf')

    def scan(self):
        entries = {}
        try:
            directory = self.directory.resolve(strict=True)
            expected = self.directory.parent.resolve(strict=True) / 'sounds'
            if os.path.normcase(directory) != os.path.normcase(expected) or not directory.is_dir():
                return entries
        except (OSError, RuntimeError):
            return entries
        # 只查询白名单路径，Windows 按文件系统规则匹配目录名和扩展名大小写。
        for name in EVENTS:
            path = directory / (name + '.wav')
            try:
                resolved = path.resolve(strict=True)
                if (os.path.normcase(resolved.parent) != os.path.normcase(directory)
                        or os.path.normcase(resolved.name) != os.path.normcase(path.name)):
                    continue
                info = resolved.stat()
                if not stat.S_ISREG(info.st_mode):
                    continue
                stamp = info.st_mtime_ns, info.st_size
                old = self.entries.get(name)
                if old is not None and old[0] == stamp:
                    entries[name] = old
                else:
                    try:
                        data = _decode(resolved)
                    except (EOFError, ValueError, OverflowError, RuntimeError, struct.error, wave.Error):
                        data = None
                    entries[name] = stamp, data
            except (OSError, RuntimeError):
                # 包括正在写入或临时占用的文件，下轮即使时间戳相同也重新读取。
                continue
        return entries

    def run(self):
        request = True
        while request is not None:
            if request is True:
                self.entries = self.scan()
                self.next_scan = time.monotonic() + 2.
            else:
                request.set()
            request = self.requests.get()

    def request_scan(self):
        self.next_scan = float('inf')
        self.requests.put(True)


class CustomWavSpeaker:
    """预加载自定义 WAV。触发与混音均不等待后台扫描。"""
    def __init__(self, root):
        self.root = Path(root)
        self.directory = self.root / 'sounds'
        self.voices = deque(maxlen=4)
        self._cache = _WavCache(self.directory)
        weakref.finalize(self, self._cache.requests.put, None)
        threading.Thread(target=self._cache.run, name='WAV preload', daemon=True).start()

    def sync(self, refresh=False):
        """仅供非实时调用方等待预加载或强制刷新完成。"""
        if refresh:
            self._cache.request_scan()
        done = threading.Event()
        self._cache.requests.put(done)
        if not done.wait(10.):
            raise TimeoutError('等待 WAV 缓存刷新超时')

    def reset(self):
        self.voices.clear()

    def trigger_cue(self, name, now=None):
        if not isinstance(name, str) or name not in EVENTS:
            return False
        cache = self._cache
        entry = cache.entries.get(name)
        if (time.monotonic() if now is None else now) >= cache.next_scan:
            cache.request_scan()
        data = entry[1] if entry is not None else None
        if data is None:
            return False
        self.voices.append((data, 0))
        return True

    def render(self, frames=480):
        if not self.voices or frames <= 0:
            return None
        out = np.zeros(frames, np.float32)
        for _ in range(len(self.voices)):
            data, idx = self.voices.popleft()
            n = min(frames, len(data) - idx)
            out[:n] += data[idx:idx + n]
            if idx + n < len(data):
                self.voices.append((data, idx + n))
        return np.clip(out, -PEAK, PEAK, out=out)

    step = render
