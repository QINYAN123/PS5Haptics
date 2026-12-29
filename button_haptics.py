"""Control haptics: a short tap on the grip coil when a button, trigger, stick or the touchpad is used.

ControlTracker turns DualSense USB input reports into events (it runs on whichever thread reads the
pad). ButtonClicks mixes short decaying sine bursts into the 48 kHz coil output.
Triggers use the analog value with hysteresis: their digital bit fires at the slightest pressure and chatters.
"""
from collections import deque
import time

import numpy as np

from haptic_dsp import RATE

# name: (report byte, bit mask, side, click kind). L/R = that grip, both = both grips.
BUTTONS = {
    'square': (8, 0x10, 'R', 'face'), 'cross': (8, 0x20, 'R', 'face'), 'circle': (8, 0x40, 'R', 'face'), 'triangle': (8, 0x80, 'R', 'face'),
    'L1': (9, 0x01, 'L', 'shoulder'), 'R1': (9, 0x02, 'R', 'shoulder'), 'create': (9, 0x10, 'L', 'small'), 'options': (9, 0x20, 'R', 'small'),
    'L3': (9, 0x40, 'L', 'shoulder'), 'R3': (9, 0x80, 'R', 'shoulder'),
    'PS': (10, 0x01, 'both', 'small'), 'touchpad': (10, 0x02, 'both', 'face'), 'mute': (10, 0x04, 'both', 'small'),
    'fn_l': (10, 0x10, 'L', 'small'), 'fn_r': (10, 0x20, 'R', 'small'),
    'back_l': (10, 0x40, 'L', 'shoulder'), 'back_r': (10, 0x80, 'R', 'shoulder'),
}
KINDS = {'face': (150.0, 0.012, 0.75), 'shoulder': (115.0, 0.018, 0.85), 'dpad': (185.0, 0.009, 0.65), 'small': (185.0, 0.007, 0.5),
         'trigger': (130.0, 0.014, 0.6), 'stick': (205.0, 0.006, 0.4)}   # Hz, decay s, level
RELEASE = 0.4          # releases are lighter than presses
OTHER_GRIP = 0.18      # a little of the click reaches the other hand through the shell
MAX_VOICES = 8         # mashing buttons must not build up into a buzz
TRIGGER_ON, TRIGGER_OFF = 150, 100     # of 255
STICK_ON, STICK_OFF = 0.85, 0.6        # radius
STICK_ON_SQ, STICK_OFF_SQ = (127 * STICK_ON)**2, (127 * STICK_OFF)**2


def _click(kind):
    hz, decay, level = KINDS[kind]
    n = int(RATE * decay * 5)
    t = np.arange(n) / RATE
    return (np.sin(2 * np.pi * hz * t) * np.exp(-t / decay) * level * np.minimum(1.0, t / 0.001)).astype(np.float32)


WAVES = {k: _click(k) for k in KINDS}


class ControlTracker:
    """update(report) on the reader thread, drain() on the audio thread; a bounded deque is safe for that.
    Events: (group, side, kind, pressed), group = button / trigger / stick / touch."""

    def __init__(self):
        self.last_action = -float("inf")
        self.prev = None; self.events = deque(maxlen=64)
        self.named_events = deque(maxlen=64)
        self.trig = {'L': False, 'R': False}; self.stick = {'L': False, 'R': False}
        self.combat_held = False
        self._buttons = self._axes = self._triggers = None

    def update(self, r):
        if len(r) < 11:
            return
        inactive1, inactive2 = (r[33] & 0x80, r[37] & 0x80) if len(r) >= 38 else (0x80, 0x80)
        buttons = (r[8], r[9], r[10], inactive1, inactive2)
        axes = (r[1], r[2], r[3], r[4])
        triggers = (r[5], r[6])
        if buttons == self._buttons and triggers == self._triggers and axes == self._axes:
            return
        prev = self.prev
        if buttons != self._buttons:
            self._buttons = buttons
            state = {name: bool(r[b] & mask) for name, (b, mask, _s, _k) in BUTTONS.items()}
            hat = r[8] & 0x0F
            state['dpad'] = hat if hat < 8 else None
            state['fingers'] = (not inactive1, not inactive2)
            self.prev = state
            if prev is not None:
                for name, (_b, _m, side, kind) in BUTTONS.items():
                    if state[name] != prev[name]:
                        if name in ('square', 'cross', 'circle', 'triangle', 'L1', 'R1'):
                            stamp = time.monotonic()
                            self.named_events.append((name, state[name], stamp))
                            self.last_action = stamp
                        self.events.append(('button', side, kind, state[name]))
                if state['dpad'] != prev['dpad']:
                    self.events.append(('button', 'L', 'dpad', state['dpad'] is not None))
                for now, before in zip(state['fingers'], prev['fingers']):
                    if now and not before:
                        self.events.append(('touch', 'both', 'small', True))
        # 首包只记状态，不补发已经按住的按键；数字扳机位不参与战斗保持。
        if triggers != self._triggers:
            self._triggers = triggers
            for side, v in zip(('L', 'R'), triggers):
                on = v >= TRIGGER_ON if not self.trig[side] else v > TRIGGER_OFF
                if on != self.trig[side]:
                    self.trig[side] = on
                    if prev is not None:
                        stamp = time.monotonic()
                        self.named_events.append((side + '2', on, stamp))
                        self.last_action = stamp
                        self.events.append(('trigger', side, 'trigger', on))
        self.combat_held = bool(r[8] & 0xF0 or r[9] & 3 or self.trig['L'] or self.trig['R'])
        if axes != self._axes:
            self._axes = axes
            for side, x, y in (('L', axes[0], axes[1]), ('R', axes[2], axes[3])):
                x -= 128; y -= 128
                radius2 = x*x + y*y
                on = radius2 >= STICK_ON_SQ if not self.stick[side] else radius2 > STICK_OFF_SQ
                if on != self.stick[side]:
                    self.stick[side] = on
                    if prev is not None and on:
                        self.events.append(('stick', side, 'stick', True))

    def drain(self):
        return self._drain(self.events)

    def drain_named(self):
        return self._drain(self.named_events)

    @staticmethod
    def _drain(events):
        out = []
        while True:
            try:
                out.append(events.popleft())
            except IndexError:
                return out


class ButtonClicks:
    def __init__(self):
        self.voices = []                 # [wave, position, left gain, right gain]

    def add(self, side, kind, pressed):
        g = 1.0 if pressed else RELEASE
        left = g if side in ('L', 'both') else g * OTHER_GRIP
        right = g if side in ('R', 'both') else g * OTHER_GRIP
        self.voices.append([WAVES[kind], 0, left, right])
        del self.voices[:-MAX_VOICES]

    def render(self, n, gain=1.0):
        left = np.zeros(n, np.float32); right = np.zeros(n, np.float32)
        alive = []
        for v in self.voices:
            wave, pos, gl, gr = v
            part = wave[pos:pos + n]
            left[:len(part)] += part * gl * gain; right[:len(part)] += part * gr * gain
            v[1] = pos + len(part)
            if v[1] < len(wave):
                alive.append(v)
        self.voices = alive
        return left, right
