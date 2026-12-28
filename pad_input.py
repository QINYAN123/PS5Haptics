"""Cleans up what the game sees from the real controller: stick deadzones, gyro drift, and free remapping.

Supports:
  - 18 standard DualSense controls + 4 DualSense Edge controls (Fn L/R, Back L/R) + dual-button chord triggers ("A+B")
  - Target outputs: virtual gamepad button, keyboard/mouse key, simultaneous combo ("combo:..."),
    sequential turbo/combo macro dict, or disabled ("none")
  - Asynchronous Win32 SendInput key/mouse synthesis and non-blocking MacroRunner

Only the report handed to a virtual pad (or synthesized keyboard/mouse events) is changed;
our own haptics read the raw report.
Offsets (USB report 0x01, id first): 1 LX 2 LY 3 RX 4 RY, 16..21 gyro xyz (int16 LE).
"""
import ctypes as C
from ctypes import wintypes as W
import math
import queue
import struct
import threading
import time

from button_haptics import BUTTONS

CAL_MAX_RANGE = 300      # counts (1024 per deg/s) a resting pad may wobble during calibration
CAL_MIN_SAMPLES = 100

NONE_TARGET = 'none'

# Physical DualSense + DualSense Edge controls available in the remapper (PS stays reserved for OS/screenshot).
BUTTON_LABELS = {
    'square': '□', 'cross': '×', 'circle': '○', 'triangle': '△',
    'L1': 'L1', 'R1': 'R1', 'L2': 'L2', 'R2': 'R2', 'L3': 'L3', 'R3': 'R3',
    'up': '↑', 'right': '→', 'down': '↓', 'left': '←',
    'create': 'Create', 'options': 'Options', 'touchpad': '触摸板', 'mute': '静音键',
    'fn_l': '左Fn', 'fn_r': '右Fn', 'back_l': '左背键', 'back_r': '右背键',
}
EDGE_BUTTONS = ('fn_l', 'fn_r', 'back_l', 'back_r')
STANDARD_BUTTONS = tuple(k for k in BUTTON_LABELS if k not in EDGE_BUTTONS)
TARGET_BUTTONS = tuple(k for k in STANDARD_BUTTONS if k != 'mute')
_DPAD = {'up': 1, 'right': 2, 'down': 4, 'left': 8}
_HATS = (1, 3, 2, 6, 4, 12, 8, 9, 0)
_TRIGGERS = {'L2': (5, 4), 'R2': (6, 8)}

# Standard Win32 virtual keys for keyboard remapping.
KEY_VKS = {
    **{chr(c): c for c in range(ord('A'), ord('Z') + 1)},
    **{str(n): ord('0') + n for n in range(10)},
    **{f'F{n}': 0x6F + n for n in range(1, 13)},
    'SPACE': 0x20, 'ENTER': 0x0D, 'ESC': 0x1B, 'TAB': 0x09, 'BACKSPACE': 0x08,
    'SHIFT': 0x10, 'CTRL': 0x11, 'ALT': 0x12, 'CAPS': 0x14,
    'UP': 0x26, 'DOWN': 0x28, 'LEFT': 0x25, 'RIGHT': 0x27,
    'INS': 0x2D, 'DEL': 0x2E, 'HOME': 0x24, 'END': 0x23, 'PGUP': 0x21, 'PGDN': 0x22,
    '-': 0xBD, '=': 0xBB, '[': 0xDB, ']': 0xDD, '`': 0xC0, ',': 0xBC, '.': 0xBE, '/': 0xBF,
    ';': 0xBA, "'": 0xDE, '\\': 0xDC,
}
KEY_LABELS = {
    'SPACE': '空格', 'ENTER': '回车', 'ESC': 'Esc', 'TAB': 'Tab', 'BACKSPACE': '退格',
    'SHIFT': 'Shift', 'CTRL': 'Ctrl', 'ALT': 'Alt', 'CAPS': '大写锁',
    'UP': '方向↑', 'DOWN': '方向↓', 'LEFT': '方向←', 'RIGHT': '方向→',
    'INS': 'Insert', 'DEL': 'Delete', 'HOME': 'Home', 'END': 'End', 'PGUP': 'PgUp', 'PGDN': 'PgDn',
}
MOUSE_TARGETS = {
    'mouse:left': ('鼠标左键', 0x0002, 0x0004, 0),
    'mouse:right': ('鼠标右键', 0x0008, 0x0010, 0),
    'mouse:middle': ('鼠标中键', 0x0020, 0x0040, 0),
    'mouse:x1': ('鼠标侧键4', 0x0080, 0x0100, 1),
    'mouse:x2': ('鼠标侧键5', 0x0080, 0x0100, 2),
}
_EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}

_TK_KEYSYM_ALIASES = {
    'space': 'SPACE', 'return': 'ENTER', 'kp_enter': 'ENTER', 'escape': 'ESC', 'tab': 'TAB',
    'iso_left_tab': 'TAB', 'backspace': 'BACKSPACE', 'caps_lock': 'CAPS',
    'shift_l': 'SHIFT', 'shift_r': 'SHIFT', 'control_l': 'CTRL', 'control_r': 'CTRL',
    'alt_l': 'ALT', 'alt_r': 'ALT', 'up': 'UP', 'down': 'DOWN', 'left': 'LEFT', 'right': 'RIGHT',
    'insert': 'INS', 'delete': 'DEL', 'home': 'HOME', 'end': 'END', 'prior': 'PGUP', 'next': 'PGDN',
    'minus': '-', 'equal': '=', 'bracketleft': '[', 'bracketright': ']', 'grave': '`',
    'comma': ',', 'period': '.', 'slash': '/', 'semicolon': ';', 'apostrophe': "'", 'backslash': '\\',
}


def is_key_target(target):
    if not isinstance(target, str):
        return False
    if target in MOUSE_TARGETS:
        return True
    return target.startswith('key:') and target[4:] in KEY_VKS


def is_single_output(target):
    return isinstance(target, str) and (target in TARGET_BUTTONS or is_key_target(target))


def parse_combo_target(target):
    if not isinstance(target, str) or not target.startswith('combo:'):
        return []
    raw = target[6:].split('+')
    out = []
    for p in raw:
        if not is_single_output(p):
            return []
        if p not in out:
            out.append(p)
    return out if 2 <= len(out) <= 6 else []


def make_combo_target(parts):
    out = []
    for p in parts or ():
        if is_single_output(p) and p not in out:
            out.append(p)
    return 'combo:' + '+'.join(out[:6]) if len(out) >= 2 else None


def is_combo_target(target):
    return bool(parse_combo_target(target))


def normalize_macro(spec):
    if not isinstance(spec, dict) or spec.get('type') != 'macro':
        return None
    raw_steps = spec.get('steps')
    if not isinstance(raw_steps, list) or not raw_steps:
        return None
    steps = []
    for st in raw_steps[:16]:
        if not isinstance(st, dict):
            continue
        raw_keys = st.get('keys', ())
        if isinstance(raw_keys, str):
            raw_keys = raw_keys.split('+')
        keys = []
        for k in raw_keys:
            if is_single_output(k) and k not in keys:
                keys.append(k)
        if not keys:
            continue
        try:
            hold_ms = max(15, min(3000, int(st.get('hold_ms', 50))))
        except (TypeError, ValueError):
            hold_ms = 50
        try:
            wait_ms = max(0, min(5000, int(st.get('wait_ms', 50))))
        except (TypeError, ValueError):
            wait_ms = 50
        steps.append({'keys': keys[:6], 'hold_ms': hold_ms, 'wait_ms': wait_ms})
    if not steps:
        return None
    name = str(spec.get('name') or '')[:24]
    return {'type': 'macro', 'name': name, 'repeat': bool(spec.get('repeat', False)), 'steps': steps}


def is_macro_target(target):
    return normalize_macro(target) is not None


def parse_source(source):
    if not isinstance(source, str):
        return ()
    if source in BUTTON_LABELS:
        return (source,)
    if '+' in source:
        parts = source.split('+')
        if len(parts) == 2 and parts[0] != parts[1] and parts[0] in BUTTON_LABELS and parts[1] in BUTTON_LABELS:
            return (parts[0], parts[1])
    return ()


def is_valid_source(source):
    return bool(parse_source(source))


def make_chord_source(a, b):
    if a in BUTTON_LABELS and b in BUTTON_LABELS and a != b:
        return f'{a}+{b}'
    return None


def is_valid_target(target):
    return (
        (isinstance(target, str) and (target in BUTTON_LABELS or target == NONE_TARGET or is_key_target(target) or is_combo_target(target)))
        or is_macro_target(target)
    )


def target_label(target, tr_fn=lambda s: s):
    if target == NONE_TARGET:
        return tr_fn('禁用')
    if isinstance(target, str) and target in BUTTON_LABELS:
        return tr_fn(BUTTON_LABELS[target])
    if isinstance(target, str) and target in MOUSE_TARGETS:
        return tr_fn(MOUSE_TARGETS[target][0])
    if isinstance(target, str) and target.startswith('key:'):
        code = target[4:]
        return tr_fn(KEY_LABELS[code]) if code in KEY_LABELS else code
    if is_combo_target(target):
        return '+'.join(target_label(p, tr_fn) for p in parse_combo_target(target))
    m = normalize_macro(target)
    if m is not None:
        if m['name']:
            return f"{tr_fn('宏')}:{m['name']}"
        if m['repeat'] and len(m['steps']) == 1:
            return f"{tr_fn('连发')}:{'+'.join(target_label(k, tr_fn) for k in m['steps'][0]['keys'])}"
        seq = '→'.join('+'.join(target_label(k, tr_fn) for k in s['keys']) for s in m['steps'][:3])
        if len(m['steps']) > 3:
            seq += f'…({len(m["steps"])})'
        return f"{tr_fn('宏')}:{seq}"
    return str(target or '')


def source_label(source, tr_fn=lambda s: s):
    parts = parse_source(source)
    return '+'.join(tr_fn(BUTTON_LABELS[p]) for p in parts) if parts else str(source or '')


def keysym_to_target(keysym):
    """Convert a Tkinter KeyPress event.keysym into a canonical `'key:...'` mapping target, or None."""
    if not keysym:
        return None
    low = str(keysym).lower()
    if low in _TK_KEYSYM_ALIASES:
        return 'key:' + _TK_KEYSYM_ALIASES[low]
    up = str(keysym).upper()
    if up in KEY_VKS:
        return 'key:' + up
    if len(up) == 1 and ('A' <= up <= 'Z' or '0' <= up <= '9'):
        return 'key:' + up
    return None


def deadzone(x, y, dz):
    """Radial deadzone with rescaling, so the stick still reaches full range and starts from zero."""
    fx, fy = (x - 128) / 127, (y - 128) / 127
    m = math.hypot(fx, fy)
    if m <= dz:
        return 128, 128
    k = (min(m, 1.0) - dz) / (1 - dz) / m
    return (max(0, min(255, round(128 + fx * k * 127))), max(0, min(255, round(128 + fy * k * 127))))


def _target_has_key(target):
    if is_key_target(target):
        return True
    if is_combo_target(target):
        return any(is_key_target(p) for p in parse_combo_target(target))
    m = normalize_macro(target)
    if m is not None:
        return any(is_key_target(k) for s in m['steps'] for k in s['keys'])
    return False


def _target_pad_parts(target):
    if isinstance(target, str) and target in TARGET_BUTTONS:
        return (target,)
    if is_combo_target(target):
        return tuple(p for p in parse_combo_target(target) if p in TARGET_BUTTONS)
    return ()


class ButtonMap:
    """Free control mapping from physical PS5 buttons / chords to buttons, keys, combos, macros, or disabled."""

    def __init__(self, saved=None):
        self.bindings = {}
        self.single_bindings = {}
        self.chord_bindings = {}
        self._consumed = set()
        if isinstance(saved, dict):
            for source, target in saved.items():
                parts = parse_source(source)
                if not parts:
                    continue
                macro = normalize_macro(target)
                clean_target = macro if macro is not None else target
                if not is_valid_target(clean_target):
                    continue
                if len(parts) == 1 and clean_target == source:
                    continue
                self.bindings[source] = clean_target
                if len(parts) == 1:
                    self.single_bindings[source] = clean_target
                else:
                    self.chord_bindings[source] = clean_target
        self.trigger_down = dict.fromkeys(_TRIGGERS, False)
        src_touches = any(p in ('R1', 'R2') for s in self.bindings for p in parse_source(s))
        dst_touches = any(p in ('R1', 'R2') for v in self.bindings.values() for p in _target_pad_parts(v))
        self.uses_right_shoulder = src_touches or dst_touches
        self.has_key_targets = any(_target_has_key(v) for v in self.bindings.values())
        self.has_macros = any(is_macro_target(v) for v in self.bindings.values())

    def set(self, source, target):
        parts = parse_source(source)
        if not parts:
            return dict(self.bindings)
        out = dict(self.bindings)
        if len(parts) == 2:
            out.pop(f'{parts[1]}+{parts[0]}', None)
        if target is None or (len(parts) == 1 and target == source):
            out.pop(source, None)
        else:
            macro = normalize_macro(target)
            clean_target = macro if macro is not None else target
            if not is_valid_target(clean_target):
                return dict(self.bindings)
            out[source] = clean_target
        return ButtonMap(out).bindings

    def remove(self, source):
        out = dict(self.bindings)
        out.pop(source, None)
        return ButtonMap(out).bindings

    def swap(self, a, b):
        if a not in BUTTON_LABELS or b not in BUTTON_LABELS:
            return dict(self.bindings)
        out = dict(self.bindings)
        ta = out.get(a, a)
        tb = out.get(b, b)
        if tb == a:
            out.pop(a, None)
        else:
            out[a] = tb
        if ta == b:
            out.pop(b, None)
        else:
            out[b] = ta
        return ButtonMap(out).bindings

    def trigger_effects(self, left, right, off=None):
        if 'L2' not in self.single_bindings and 'R2' not in self.single_bindings:
            return left, right
        effects = {'L2': left, 'R2': right}
        out = []
        for key in _TRIGGERS:
            t = self.single_bindings.get(key, key)
            if not isinstance(t, str):
                eff = off
            elif is_combo_target(t):
                parts = _target_pad_parts(t)
                eff = next((effects[p] for p in parts if p in effects), off)
            else:
                eff = effects.get(t, off)
            out.append(eff)
        return tuple(out)

    def pressed_sources(self, report):
        """Physical source button names currently pressed in USB input report 0x01."""
        pressed = set()
        if not report or len(report) < 11:
            return pressed
        hat = report[8] & 15
        dirs = _HATS[hat] if hat < 8 else 0
        for source in BUTTON_LABELS:
            if source in _TRIGGERS:
                axis, bit = _TRIGGERS[source]
                if bool(report[9] & bit) or report[axis] >= 64:
                    pressed.add(source)
            elif source in _DPAD:
                if dirs & _DPAD[source]:
                    pressed.add(source)
            else:
                byte, bit = BUTTONS[source][:2]
                if report[byte] & bit:
                    pressed.add(source)
        return pressed

    def _source_state(self, source, report, original_dirs, force_digital=False):
        if source in _TRIGGERS:
            axis, bit = _TRIGGERS[source]
            level = report[axis]
            target = self.single_bindings.get(source, source)
            if force_digital or not (isinstance(target, str) and target in _TRIGGERS):
                pressed = level >= (96 if self.trigger_down[source] else 128)
                self.trigger_down[source] = pressed
            else:
                pressed = bool(report[9] & bit)
            return pressed, level
        if source in _DPAD:
            pressed = bool(original_dirs & _DPAD[source])
        else:
            byte, bit = BUTTONS[source][:2]
            pressed = bool(report[byte] & bit)
        return pressed, (255 if pressed else 0)

    def _eval_chords(self, report, original_dirs):
        if not self.chord_bindings:
            return [], set()
        down = {}
        active = []
        suppressed = set()
        for src, target in self.chord_bindings.items():
            a, b = parse_source(src)
            for k in (a, b):
                if k not in down:
                    down[k] = self._source_state(k, report, original_dirs, force_digital=k in _TRIGGERS)[0]
            if down[a] and down[b]:
                active.append((src, target))
                self._consumed.add(src)
            elif not down[a] and not down[b]:
                self._consumed.discard(src)
            if src in self._consumed:
                suppressed.update((a, b))
        return active, suppressed

    def active_key_targets(self, report):
        """Set of non-macro `'key:...'` / `'mouse:...'` targets currently held according to `report`."""
        active = set()
        if not self.has_key_targets or not report or len(report) < 11:
            return active
        hat = report[8] & 15
        original_dirs = _HATS[hat] if hat < 8 else 0
        chords, suppressed = self._eval_chords(report, original_dirs)
        for source, target in self.single_bindings.items():
            if source in suppressed or is_macro_target(target):
                continue
            if not self._source_state(source, report, original_dirs)[0]:
                continue
            if is_key_target(target):
                active.add(target)
            elif is_combo_target(target):
                for p in parse_combo_target(target):
                    if is_key_target(p):
                        active.add(p)
        for _src, target in chords:
            if is_macro_target(target):
                continue
            if is_key_target(target):
                active.add(target)
            elif is_combo_target(target):
                for p in parse_combo_target(target):
                    if is_key_target(p):
                        active.add(p)
        return active

    def active_macro_triggers(self, report):
        """Map of `{trigger_source: macro_dict}` currently held in `report`."""
        if not self.has_macros or not report or len(report) < 11:
            return {}
        hat = report[8] & 15
        original_dirs = _HATS[hat] if hat < 8 else 0
        chords, suppressed = self._eval_chords(report, original_dirs)
        found = {}
        for source, target in self.single_bindings.items():
            if source in suppressed or not is_macro_target(target):
                continue
            if self._source_state(source, report, original_dirs)[0]:
                found[source] = target
        for src, target in chords:
            if is_macro_target(target):
                found[src] = target
        return found

    def _emit_pad_target(self, out, dirs, target, pressed, level):
        if not isinstance(target, str):
            return dirs
        if target in _TRIGGERS:
            axis, bit = _TRIGGERS[target]
            if level > out[axis]:
                out[axis] = level
            if pressed:
                out[9] |= bit
        elif target in _DPAD:
            if pressed:
                dirs |= _DPAD[target]
        elif target in BUTTONS:
            byte, bit = BUTTONS[target][:2]
            if pressed:
                out[byte] |= bit
        return dirs

    def apply(self, report, extra_pad=()):
        if not self.bindings and not extra_pad:
            return report
        out = bytearray(report)
        hat = report[8] & 15
        original_dirs = _HATS[hat] if hat < 8 else 0
        out[5] = 0
        out[6] = 0
        out[8] = 8
        out[9] = 0
        out[10] &= ~(0x02 | 0x04 | 0x10 | 0x20 | 0x40 | 0x80) & 0xFF        # keep PS guide bit (0x01) untouched
        chords, suppressed = self._eval_chords(report, original_dirs)
        dirs = 0
        for source in BUTTON_LABELS:
            if source in suppressed:
                continue
            target = self.single_bindings.get(source, source)
            if target == NONE_TARGET or is_key_target(target) or is_macro_target(target):
                continue
            pressed, level = self._source_state(source, report, original_dirs)
            if not pressed and isinstance(target, str) and target in BUTTONS and target not in _TRIGGERS and target not in _DPAD:
                continue
            if is_combo_target(target):
                if pressed:
                    for p in _target_pad_parts(target):
                        dirs = self._emit_pad_target(out, dirs, p, True, 255)
            else:
                dirs = self._emit_pad_target(out, dirs, target, pressed, level)
        for _src, target in chords:
            if target == NONE_TARGET or is_key_target(target) or is_macro_target(target):
                continue
            for p in _target_pad_parts(target):
                dirs = self._emit_pad_target(out, dirs, p, True, 255)
        for p in extra_pad:
            if p in TARGET_BUTTONS:
                dirs = self._emit_pad_target(out, dirs, p, True, 255)
        if dirs & 5 == 5:                        # opposite directions cancel on each axis
            dirs &= ~5
        if dirs & 10 == 10:
            dirs &= ~10
        out[8] = (out[8] & 0xF0) | _HATS.index(dirs)
        return bytes(out)


class MacroRunner:
    """Executes sequential / repeat button & key macros in non-blocking daemon threads."""

    def __init__(self, on_key_change=None):
        self._on_key_change = on_key_change
        self._lock = threading.Lock()
        self._jobs = {}          # source -> {'stop': Event, 'hold': bool, 'pad': set, 'key': set}
        self._prev_down = set()

    def active_pad_buttons(self):
        with self._lock:
            out = set()
            for j in self._jobs.values():
                out |= j['pad']
            return out

    def active_key_targets(self):
        with self._lock:
            out = set()
            for j in self._jobs.values():
                out |= j['key']
            return out

    def _notify_keys(self):
        if self._on_key_change is not None:
            try:
                self._on_key_change()
            except Exception:
                pass

    def _run_job(self, source, macro, job):
        stop_ev = job['stop']
        repeat = macro['repeat']
        steps = macro['steps']
        try:
            while not stop_ev.is_set():
                for st in steps:
                    if stop_ev.is_set():
                        break
                    pad_k = {k for k in st['keys'] if k in TARGET_BUTTONS}
                    key_k = {k for k in st['keys'] if is_key_target(k)}
                    with self._lock:
                        job['pad'] = pad_k
                        key_changed = job['key'] != key_k
                        job['key'] = key_k
                    if key_changed:
                        self._notify_keys()
                    if stop_ev.wait(st['hold_ms'] / 1000.0):
                        break
                    with self._lock:
                        job['pad'] = set()
                        key_changed = bool(job['key'])
                        job['key'] = set()
                    if key_changed:
                        self._notify_keys()
                    if repeat and not job['hold']:
                        break
                    if st['wait_ms'] > 0 and stop_ev.wait(st['wait_ms'] / 1000.0):
                        break
                    if repeat and not job['hold']:
                        break
                if not repeat or not job['hold']:
                    break
        finally:
            with self._lock:
                had_keys = bool(job['key'])
                job['pad'] = set()
                job['key'] = set()
                if self._jobs.get(source) is job:
                    self._jobs.pop(source, None)
            if had_keys:
                self._notify_keys()

    def update(self, active_macros):
        now_down = set(active_macros)
        to_start = []
        with self._lock:
            for src, j in list(self._jobs.items()):
                held = src in now_down
                j['hold'] = held
                if not held and j.get('repeat'):
                    j['stop'].set()
            rising = now_down - self._prev_down
            self._prev_down = now_down
            for src in rising:
                macro = active_macros[src]
                old = self._jobs.get(src)
                if old is not None:
                    old['stop'].set()
                job = {'stop': threading.Event(), 'hold': True, 'repeat': macro['repeat'], 'pad': set(), 'key': set()}
                self._jobs[src] = job
                to_start.append((src, macro, job))
        for src, macro, job in to_start:
            threading.Thread(target=self._run_job, args=(src, macro, job), daemon=True).start()

    def stop_all(self):
        with self._lock:
            jobs = list(self._jobs.values())
            had_keys = any(j['key'] for j in jobs)
            for j in jobs:
                j['hold'] = False
                j['stop'].set()
                j['pad'] = set()
                j['key'] = set()
            self._jobs.clear()
            self._prev_down.clear()
        if had_keys:
            self._notify_keys()

    def close(self):
        self.stop_all()


class _MOUSEINPUT(C.Structure):
    _fields_ = [('dx', W.LONG), ('dy', W.LONG), ('mouseData', W.DWORD),
                ('dwFlags', W.DWORD), ('time', W.DWORD), ('dwExtraInfo', C.c_size_t)]


class _KEYBDINPUT(C.Structure):
    _fields_ = [('wVk', W.WORD), ('wScan', W.WORD), ('dwFlags', W.DWORD),
                ('time', W.DWORD), ('dwExtraInfo', C.c_size_t)]


class _INPUT_U(C.Union):
    _fields_ = [('mi', _MOUSEINPUT), ('ki', _KEYBDINPUT)]


class _INPUT(C.Structure):
    _fields_ = [('type', W.DWORD), ('u', _INPUT_U)]


def _send_target_event(target, pressed):
    u32 = C.windll.user32
    if target in MOUSE_TARGETS:
        _lbl, down_f, up_f, mdata = MOUSE_TARGETS[target]
        flags = down_f if pressed else up_f
        inp = _INPUT(0, _INPUT_U(mi=_MOUSEINPUT(0, 0, mdata, flags, 0, 0)))
        sent = int(u32.SendInput(1, C.byref(inp), C.sizeof(_INPUT)))
        return sent == 1
    if isinstance(target, str) and target.startswith('key:'):
        vk = KEY_VKS.get(target[4:])
        if not vk:
            return False
        flags = (0x0001 if vk in _EXTENDED_VKS else 0) | (0x0000 if pressed else 0x0002)
        scan = int(u32.MapVirtualKeyW(vk, 0))
        inp = _INPUT(1, _INPUT_U(ki=_KEYBDINPUT(vk, scan, flags, 0, 0)))
        sent = int(u32.SendInput(1, C.byref(inp), C.sizeof(_INPUT)))
        return sent == 1
    return False


class KeyOutput:
    """Asynchronous keyboard/mouse SendInput dispatcher so HID forwarding never stalls."""

    def __init__(self, sender=None):
        self._sender = sender or _send_target_event
        self._lock = threading.Lock()
        self._held = set()
        self.send_errors = 0
        self._q = queue.Queue()
        self._closed = False
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()

    def _run(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            for target, pressed in item:
                ok = False
                try:
                    res = self._sender(target, pressed)
                    ok = True if res is None else bool(res)
                except Exception:
                    ok = False
                if not ok:
                    with self._lock:
                        self.send_errors += 1
                        if pressed:
                            self._held.discard(target)
                        else:
                            # 释放失败时保留在 _held，避免误报按键已释放
                            self._held.add(target)

    def sync(self, active_targets):
        desired = set(active_targets)
        events = []
        with self._lock:
            if self._closed or desired == self._held:
                return
            for target in sorted(self._held - desired):
                events.append((target, False))
            for target in sorted(desired - self._held):
                events.append((target, True))
            self._held = desired
            self._q.put(events)

    def _release_locked(self):
        if self._held:
            self._q.put([(target, False) for target in sorted(self._held)])
            self._held.clear()

    def release_all(self):
        with self._lock:
            self._release_locked()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._release_locked()
            self._q.put(None)
        self._worker.join(1.0)


class InputFilter:
    def __init__(self, dz_left=0.0, dz_right=0.0, gyro_bias=(0, 0, 0)):
        self.configure(dz_left, dz_right, gyro_bias)
        self.cal_until = 0.0; self.cal_samples = []; self.cal_result = None

    def configure(self, dz_left, dz_right, gyro_bias):
        self.dz_left = float(dz_left); self.dz_right = float(dz_right)
        self.gyro_bias = tuple(int(v) for v in gyro_bias)

    def calibrate(self, seconds=2.0):
        """Start collecting; cal_result becomes ('ok', bias), ('moved', None) or ('no_data', None)."""
        self.cal_samples = []; self.cal_result = None; self.cal_until = time.monotonic() + seconds

    def _sample(self, r):
        if time.monotonic() < self.cal_until:
            self.cal_samples.append(struct.unpack_from('<3h', bytes(r), 16))
            return
        self.cal_until = 0.0
        s = self.cal_samples
        if len(s) < CAL_MIN_SAMPLES:
            self.cal_result = ('no_data', None)
        elif any(max(v[a] for v in s) - min(v[a] for v in s) > CAL_MAX_RANGE for a in range(3)):
            self.cal_result = ('moved', None)
        else:
            self.cal_result = ('ok', tuple(sorted(v[a] for v in s)[len(s) // 2] for a in range(3)))

    def apply(self, r):
        if self.cal_until:
            self._sample(r)
        if not (self.dz_left or self.dz_right or any(self.gyro_bias)):
            return r
        b = bytearray(r)
        if self.dz_left:
            b[1], b[2] = deadzone(b[1], b[2], self.dz_left)
        if self.dz_right:
            b[3], b[4] = deadzone(b[3], b[4], self.dz_right)
        if any(self.gyro_bias):
            g = struct.unpack_from('<3h', b, 16)
            struct.pack_into('<3h', b, 16, *(max(-32768, min(32767, v - o)) for v, o in zip(g, self.gyro_bias)))
        return bytes(b)
