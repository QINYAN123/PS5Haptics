"""HidHide output damage, hidapi path mapping, DualSense -> XInput mapping. Run: python test_compat.py [--live]
--live also creates a real virtual Xbox pad for a moment and checks it through XInput (needs ViGEmBus)."""
import pathlib
import ctypes as C
import json
import sys
import time

import struct
import threading

import numpy as np

from audio_volume import MAX_GAIN, gain_for
from button_haptics import ButtonClicks, ControlTracker, WAVES
from ds_hid import DualSenseHID, battery_status, parse_firmware_info
from pad_input import InputFilter, deadzone
from takeover import gaming_pad_paths, instance_path, x360_report, VirtualX360

PAD = r'HID\VID_054C&PID_0CE6&MI_03\7&3a227958&0&0000'


def destroy_test_root(root):
    # Multiple independent Tk roots share the event queue in this test process.
    for job in root.tk.splitlist(root.tk.call('after', 'info')):
        root.after_cancel(job)
    root.destroy()


def device(path, desc='HID-compliant game controller', present=True):
    d = {'present': present, 'gamingDevice': True, 'symbolicLink': 'x', 'vendor': 'v', 'product': 'p', 'serialNumber': '',
         'usage': 'Gamepad', 'description': desc, 'deviceInstancePath': path, 'baseContainerDeviceInstancePath': 'y',
         'baseContainerClassGuid': 'z', 'baseContainerDeviceCount': 2}
    return '{ ' + ' ,\n'.join(f'"{k}" : {json.dumps(v)}' for k, v in d.items()) + ' }'


def listing(groups):
    return '[ ' + ' ,\n'.join('{ "friendlyName" : "x" , "devices" : [\n' + ' ,\n'.join(g) + ' ] }' for g in groups) + ' ]'


def test_hidhide_output():
    other = r'HID\VID_046D&PID_C52B\1&2&3'
    whole = listing([[device(other)], [device(PAD), device(other)]])
    assert gaming_pad_paths(whole) == [PAD]
    assert gaming_pad_paths('') == []
    assert gaming_pad_paths(listing([[device(PAD, present=False)]])) == []
    # the reported failure: output stops inside a description on line 34
    cut_at = [i for i in range(len(whole)) if whole.startswith('"description" : "', i)][2] + len('"description" : "') + 3
    damaged = whole[:cut_at]
    try:
        json.loads(damaged); raise AssertionError('expected a JSON error')
    except ValueError as exc:
        assert 'Unterminated string' in str(exc), exc
    assert gaming_pad_paths(damaged) == [PAD]                  # pad before the cut survives
    early = whole[:whole.index(json.dumps(PAD))]               # pad after the cut: empty, hidapi path fills in
    assert gaming_pad_paths(early) == []


def test_instance_path():
    want = PAD
    for raw in (r'\\?\hid#vid_054c&pid_0ce6&mi_03#7&3a227958&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}',
                r'\\?\HID#VID_054C&PID_0CE6&MI_03#7&3A227958&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}'):
        assert instance_path(raw) == want, instance_path(raw)
        assert instance_path(raw.encode()) == want
    assert instance_path(None) is None
    assert instance_path(r'\\?\hid#{00001124-0000-1000-8000-00805f9b34fb}_vid&0002054c_pid&0ce6#8&1&0&0000#{x}') is None


def report(lx=128, ly=128, rx=128, ry=128, l2=0, r2=0, face=8, shoulder=0, misc=0):
    r = bytearray(64); r[0] = 1; r[33] = r[37] = 0x80                      # 0x80: no finger on the touchpad
    r[1:7] = bytes([lx, ly, rx, ry, l2, r2]); r[8], r[9], r[10] = face, shoulder, misc
    return bytes(r)


def test_mapping():
    x = x360_report(report())
    assert (x.wButtons, x.sThumbLX, x.sThumbLY, x.bLeftTrigger) == (0, 0, 0, 0)
    x = x360_report(report(lx=0, ly=0, rx=255, ry=255, l2=10, r2=200))
    assert (x.sThumbLX, x.sThumbLY, x.sThumbRX, x.sThumbRY) == (-32768, 32767, 32767, -32767)
    assert (x.bLeftTrigger, x.bRightTrigger) == (10, 200)
    for face, want in ((0x28, 0x1000), (0x48, 0x2000), (0x18, 0x4000), (0x88, 0x8000), (0, 0x1), (1, 0x9), (2, 0x8), (3, 0xA), (4, 0x2), (5, 0x6), (6, 0x4), (7, 0x5)):
        assert x360_report(report(face=face)).wButtons == want, hex(face)
    for sh, want in ((1, 0x100), (2, 0x200), (0x10, 0x20), (0x20, 0x10), (0x40, 0x40), (0x80, 0x80)):
        assert x360_report(report(shoulder=sh)).wButtons == want, hex(sh)
    assert x360_report(report(misc=1)).wButtons == 0x400
    assert x360_report(report(misc=2)).wButtons == 0x20


def test_battery():
    r = bytearray(64); r[0] = 1
    for status, want in ((0x00, (5, 'discharging')), (0x07, (75, 'discharging')), (0x0A, (100, 'discharging')),
                         (0x14, (45, 'charging')), (0x20, (100, 'full')), (0x2A, (100, 'full')), (0xA0, None), (0xF0, None)):
        r[53] = status
        assert battery_status(r) == want, hex(status)
    assert battery_status(r[:41]) is None


def test_controls():
    t = ControlTracker()
    t.update(report(face=0x28, l2=255)); assert t.drain() == []          # held at start: no press
    t.update(report(face=0x08, l2=255)); assert t.drain() == [('button', 'R', 'face', False)]
    t.update(report(shoulder=0x01, l2=255)); assert t.drain() == [('button', 'L', 'shoulder', True)]
    t.update(report(shoulder=0x01, l2=255)); assert t.drain() == []      # still held: nothing new
    t.update(report(shoulder=0x04, l2=255)); assert t.drain() == [('button', 'L', 'shoulder', False)]   # L2 digital bit alone: no click
    t.update(report(face=0)); assert t.drain() == [('trigger', 'L', 'trigger', False), ('button', 'L', 'dpad', True)][::-1]
    t.update(report(face=2)); assert t.drain() == [('button', 'L', 'dpad', True)]    # up -> right is a new press
    t.update(report(face=8)); assert t.drain() == [('button', 'L', 'dpad', False)]
    t.update(report(misc=0x02)); assert t.drain() == [('button', 'both', 'face', True)]
    t.update(report()); t.drain()
    for v, want in ((120, []), (149, []), (150, [('trigger', 'R', 'trigger', True)]), (120, []), (101, []), (100, [('trigger', 'R', 'trigger', False)]), (149, [])):
        t.update(report(r2=v)); assert t.drain() == want, v              # hysteresis: no chatter around one value
    t.update(report()); t.drain()
    t.update(report(rx=255)); assert t.drain() == [('stick', 'R', 'stick', True)]
    t.update(report(rx=230)); assert t.drain() == []                     # still near the edge
    t.update(report()); assert t.drain() == []                           # return to centre is silent
    r = bytearray(report()); r[33] = 0x05
    t.update(r); assert t.drain() == [('touch', 'both', 'small', True)]
    t.update(r); assert t.drain() == []
    t.update(report()); assert t.drain() == []                           # lifting the finger is silent
    for _ in range(100):
        t.update(report(face=0x28)); t.update(report())
    assert len(t.drain()) == 64                                          # bounded

    c = ButtonClicks(); c.add('R', 'face', True)
    l, r = c.render(480)
    assert np.max(np.abs(r)) > 0.4 and np.max(np.abs(l)) < np.max(np.abs(r)) * 0.2 + 1e-6
    press_peak = np.max(np.abs(r))
    n = 0
    while c.voices:
        n += 1; l, r = c.render(480)
        assert n < 20, 'click never ends'
    assert np.max(np.abs(r)) < 0.02                                      # decays to nothing, no end click
    assert not np.any(c.render(480)[1])                                  # silent once finished
    c = ButtonClicks(); c.add('R', 'face', False)
    assert np.max(np.abs(c.render(480)[1])) < press_peak * 0.5           # release lighter
    c = ButtonClicks(); c.add('L', 'dpad', True)
    a = c.render(240, 2.0)[0]; c = ButtonClicks(); c.add('L', 'dpad', True)
    assert np.allclose(a, c.render(240, 1.0)[0] * 2, atol=1e-5)          # gain
    c = ButtonClicks()
    for _ in range(50):
        c.add('both', 'shoulder', True)
    assert len(c.voices) == 8
    for kind in WAVES:
        assert 0 < np.max(np.abs(WAVES[kind])) <= 1


def with_gyro(r, x, y, z):
    b = bytearray(r); struct.pack_into('<3h', b, 16, x, y, z); return bytes(b)


def test_input_filter():
    raw = report(lx=140, ly=128, rx=255, ry=128)
    assert InputFilter().apply(raw) is raw                               # nothing set: untouched
    f = InputFilter(0.2, 0.2)
    out = f.apply(raw)
    assert out[1] == 128 and out[2] == 128                               # inside the deadzone
    assert out[3] == 255 and out[4] == 128                               # edge still reaches full range
    just = f.apply(report(rx=128 + 40))
    assert 128 < just[3] < 128 + 40                                      # rescaled, starts from zero
    assert deadzone(128, 128, 0.3) == (128, 128) and deadzone(0, 128, 0.3)[0] == 1 or deadzone(0, 128, 0.3)[0] == 0
    f = InputFilter(gyro_bias=(10, -20, 30))
    assert struct.unpack_from('<3h', f.apply(with_gyro(raw, 15, -20, 0)), 16) == (5, 0, -30)
    assert struct.unpack_from('<3h', f.apply(with_gyro(raw, -32768, 32767, 0)), 16)[0] == -32768     # clamped
    assert f.apply(raw)[1:5] == raw[1:5]                                 # sticks untouched
    f = InputFilter(); f.calibrate(0.05)
    while f.cal_until:
        f.apply(with_gyro(raw, 12, -7, 3))
        time.sleep(0.0001)
    assert f.cal_result == ('ok', (12, -7, 3)) or f.cal_result == ('no_data', None), f.cal_result
    f = InputFilter(); f.cal_until = time.monotonic() + 3600
    for i in range(300):
        f.apply(with_gyro(raw, 12 + i % 3, -7, 3))
    f.cal_until = time.monotonic() - 1; f.apply(raw)
    assert f.cal_result == ('ok', (13, -7, 3)), f.cal_result
    f = InputFilter(); f.cal_until = time.monotonic() + 3600
    for i in range(300):
        f.apply(with_gyro(raw, i * 10, -7, 3))
    f.cal_until = time.monotonic() - 1; f.apply(raw)
    assert f.cal_result == ('moved', None)
    f = InputFilter(); f.cal_until = time.monotonic() - 1; f.apply(raw)
    assert f.cal_result == ('no_data', None)


class FakeDev:
    def __init__(self): self.sent = []
    def write(self, b): self.sent.append(bytes(b)); return len(b)
    def get_feature_report(self, rid, n):
        b = bytearray(64); b[0] = rid; b[1:12] = b'Jun  5 2023'; b[12:20] = b'12:34:56'
        b[24:28] = (0x01020304).to_bytes(4, 'little'); b[28:32] = (0x0A0B0C0D).to_bytes(4, 'little'); b[44:46] = (0x0123).to_bytes(2, 'little')
        return list(b)


def test_pad_commands():
    h = DualSenseHID.__new__(DualSenseHID); h.dev = FakeDev(); h.lock = threading.Lock()
    h.enable_speaker(); s = h.dev.sent[-1]
    assert s[0] == 2 and s[8] == 0x30 and s[1] & 0x20 and s[1] & 0x80 and len(s) == 48
    h.enable_speaker(headset=True); s = h.dev.sent[-1]
    assert s[8] == 0 and s[5] == 0x7C and s[1] & 0x10
    assert h.firmware_info() == {'date': 'Jun  5 2023', 'time': '12:34:56', 'hw': 0x01020304, 'fw': 0x0A0B0C0D, 'update': 0x0123}
    assert parse_firmware_info(b'') is None and parse_firmware_info(bytes(64)) is None
    h.dev.get_feature_report = lambda *a: (_ for _ in ()).throw(OSError('receiver said no'))
    assert h.firmware_info() is None


def test_game_caps():
    import os, tempfile
    from game_caps import GameCaps
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, 'caps.json')
        c = GameCaps(path)
        assert not c.has('game.exe', 'speaker')
        assert c.note('game.exe', 'speaker') is True and c.note('game.exe', 'speaker') is False
        assert c.note('', 'speaker') is False and c.note('explorer.exe', 'trigger') is False and c.note('ps5haptics.exe', 'trigger') is False
        c.note('game.exe', 'trigger')
        again = GameCaps(path)                                           # survives a restart
        assert again.has('game.exe', 'speaker') and again.has('game.exe', 'trigger') and not again.has('other.exe', 'trigger')
        again.reset()
        assert not again.has('game.exe', 'speaker') and not os.path.exists(path)
        with open(path, 'w') as f:
            f.write('{broken')
        assert GameCaps(path).data == {}                                 # damaged file: learn again


def test_edge_is_found(monkey=None):
    import ds_hid
    keep = ds_hid.hid.enumerate
    try:
        ds_hid.hid.enumerate = lambda v, p: [{'product_id': 0x0DF2, 'interface_number': 0, 'path': b'audio'}, {'product_id': 0x0DF2, 'interface_number': 3, 'path': b'edge'}]
        assert ds_hid.find_path() == (b'edge', 0x0DF2)
        ds_hid.hid.enumerate = lambda v, p: [{'product_id': 0x09CC, 'interface_number': 3, 'path': b'ds4'}]
        assert ds_hid.find_path() == (None, None)                        # PS4 controllers are not driven by this path
    finally:
        ds_hid.hid.enumerate = keep
    assert gaming_pad_paths(listing([[device(r'HID\VID_054C&PID_0DF2&MI_03\7&1&0&0000')]])) == [r'HID\VID_054C&PID_0DF2&MI_03\7&1&0&0000']
    assert instance_path(r'\\?\hid#vid_054c&pid_0df2&mi_03#7&1&0&0000#{g}') == r'HID\VID_054C&PID_0DF2&MI_03\7&1&0&0000'


def test_tap_buffer():
    from pad_speaker import PadSpeakerTap
    t = PadSpeakerTap('x', print, threading.Event())
    tone = np.full(480, 0.5, np.float32)
    def push():
        with t.lock:
            t.buf.append(tone.copy()); t.n += 480
    push(); assert not np.any(t.pull(480))                               # below the cushion: wait
    push(); push(); out = t.pull(480)
    assert out[0] == 0.0 and out[-1] == 0.5 and 0 < out[48] < 0.5        # starts with a short fade, no click
    assert np.all(t.pull(480) == 0.5) and np.all(t.pull(480) == 0.5)
    fade = t.pull(480)
    assert fade[0] == 0.5 and not np.any(fade[t.FADE - 1:])  # 首次欠载平滑淡出
    assert not np.any(t.pull(480)) and t.underruns == 1 and not t.primed
    for _ in range(300):
        push()
    assert t.n >= 480 * 300; t.primed = True; t.pull(480)
    assert t.n <= 48000 * 0.04                                           # backlog trimmed, latency stays low


def test_fuse_modes():
    from takeover import fuse
    a = np.full(8, 0.2, np.float32); g = np.full(8, 0.4, np.float32)
    assert np.allclose(fuse(a, a, g, g, 0.0, '纯用游戏')[0], np.tanh(0.4))
    assert np.allclose(fuse(a, a, g, g, 0.0, '替换')[0], np.tanh(0.2))
    assert np.allclose(fuse(a, a, g, g, 0.0, '叠加')[0], np.tanh(0.6))
    for old, new in (('仅游戏震动', '纯用游戏'), ('仅声音触感', '替换'), ('融合', '叠加')):         # saved settings keep working
        assert np.allclose(fuse(a, a, g, g, 0.0, old)[0], fuse(a, a, g, g, 0.0, new)[0])


def test_presets():
    import tkinter as tk
    from ui_scifi import PRESETS, preset_of, bind_presets
    for name, vals in PRESETS.items():
        assert preset_of(**vals) == name
    assert preset_of('叠加', '替换', '特殊事件') == '自定义'
    root = tk.Tk(); root.withdraw()
    try:
        v = lambda x: tk.StringVar(root, x)
        sv = {'mode': v('普通'), 'fusion': v('叠加'), 'trigger_mode': v('自动'), 'speaker_mode': v('特殊事件'),
              'custom_fusion': v('叠加'), 'custom_trigger_mode': v('叠加'), 'custom_speaker_mode': v('全部游戏声')}
        p = tk.StringVar(root); bind_presets(p, sv)
        now = lambda: (sv['fusion'].get(), sv['trigger_mode'].get(), sv['speaker_mode'].get())
        assert p.get() == '全感'
        p.set('声感'); assert now() == ('替换', '替换', '全部游戏声') and sv['mode'].get() == '原生透传'     # 普通 can't drop game effects
        sv['trigger_mode'].set('纯用游戏'); assert p.get() == '自定义'                                       # changed by hand
        assert sv['custom_trigger_mode'].get() == '纯用游戏' and sv['custom_fusion'].get() == '替换'
        p.set('全感'); assert now() == ('叠加', '自动', '特殊事件')
        assert sv['custom_trigger_mode'].get() == '纯用游戏'                                                 # a preset doesn't overwrite it
        p.set('自定义'); assert now() == ('替换', '纯用游戏', '全部游戏声') and p.get() == '自定义'             # restored
        sv['trigger_mode'].set('替换'); assert p.get() == '声感'                                             # happens to match again
        sv2 = {k: v(x.get()) for k, x in sv.items()}; sv2.update(fusion=v('替换'), trigger_mode=v('叠加'), speaker_mode=v('特殊事件'))
        p2 = tk.StringVar(root); bind_presets(p2, sv2)                                                      # saved non-preset setup
        assert p2.get() == '自定义' and sv2['custom_trigger_mode'].get() == '叠加' and sv2['custom_fusion'].get() == '替换'
    finally:
        destroy_test_root(root)


def test_next_step():
    import hid
    from ui_scifi import next_step, pad_status
    assert next_step(True, None, ['x']) is None
    assert next_step(False, 'usb', ['HidHide'])[1] == 'deps' and 'HidHide' in next_step(False, None, ['HidHide'])[0]
    assert next_step(False, None, [])[1] == 'repair'
    assert next_step(False, 'bluetooth', [])[1] is None
    assert next_step(False, 'usb', [])[1] == 'start' and next_step(False, 'edge', [])[1] == 'start'
    keep = hid.enumerate
    try:
        usb = {'product_id': 0x0CE6, 'interface_number': 3, 'path': b'\\\\?\\hid#vid_054c&pid_0ce6&mi_03#7&1#{g}'}
        edge = dict(usb, product_id=0x0DF2)
        bt = {'product_id': 0x0CE6, 'interface_number': -1, 'path': b'\\\\?\\hid#{00001124-0000-1000-8000-00805f9b34fb}_vid&0002054c_pid&0ce6#8#{g}'}
        for rows, want in (([], None), ([usb], 'usb'), ([edge], 'edge'), ([bt], 'bluetooth'), ([bt, usb], 'usb'),
                           ([{'product_id': 0x09CC, 'interface_number': 3, 'path': b'ds4'}], None)):
            hid.enumerate = lambda v, p, r=rows: r
            assert pad_status() == want, (rows, want)
    finally:
        hid.enumerate = keep


class ScriptedDetector:
    def __init__(self): self.p = 0.0
    def feed(self, mono): return self.p


def test_voice_gate():
    from voice_gate import VoiceGate, VoiceDetector
    hop = 480
    quiet = np.full(hop, 0.01, np.float32)
    t = np.arange(hop) / 48000
    voice = (0.05 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
    d = ScriptedDetector(); g = VoiceGate(d)
    assert all(g.gain(voice, voice) == 1.0 for _ in range(20))            # no voice: untouched
    d.p = 0.95
    for _ in range(40):
        v = g.gain(voice, voice)
    assert g.closed and v < 0.15                                          # pure voice: down
    loud = (0.2 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)        # a much louder sound joins in
    v = g.gain(loud, loud); assert not g.closed
    for _ in range(5):
        v = g.gain(voice, voice)
    assert v > 0.95 and not g.closed                                      # stays open for a moment
    for _ in range(80):
        v = g.gain(voice, voice)
    assert g.closed                                                       # voice alone again
    low = (0.05 * np.sin(2 * np.pi * 60 * t)).astype(np.float32)
    g.gain(voice + low, voice + low); assert not g.closed                 # a low thump the voice does not have
    d = ScriptedDetector(); g = VoiceGate(d); d.p = 0.95
    for _ in range(40):
        g.gain(voice, voice)
    hi = (0.04 * np.sin(2 * np.pi * 8000 * t)).astype(np.float32)
    g.gain(voice + hi, voice + hi); assert not g.closed                   # metal on metal
    d = ScriptedDetector(); g = VoiceGate(d); d.p = 0.95
    g.gain(voice, voice); assert not g.closed                             # one stray window is not speech
    d.p = 0.0; g.gain(voice, voice); d.p = 0.95; g.gain(voice, voice); assert not g.closed
    det = VoiceDetector()                                                 # the shipped model loads and runs in real time blocks
    probs = [det.feed(np.zeros(hop)) for _ in range(20)]
    assert all(0 <= x <= 1 for x in probs) and max(probs) < 0.5


def test_fine_profile():
    import haptic_dsp as D
    assert len(D.GRIP_PROFILES['细腻']['bands']) == 6 and max(b[5] for b in D.GRIP_PROFILES['细腻']['bands']) <= 200
    t = np.arange(48000 * 6) / 48000
    notes = (0.15 * (np.sin(2 * np.pi * 220 * t) + 0.7 * np.sin(2 * np.pi * 277 * t) + 0.7 * np.sin(2 * np.pi * 330 * t))).astype(np.float32)
    rng = np.random.default_rng(1)
    hit = notes.copy()
    burst = (0.8 * rng.standard_normal(4800) * np.exp(-np.arange(4800) / 480)).astype(np.float32)
    hit[48000 * 4:48000 * 4 + 4800] += burst

    def run(x, prof):
        e = D.HapticEngine(prof, '均衡冲击', style='标准'); out = []
        for i in range(0, len(x) - D.HOP, D.HOP):
            b = x[i:i + D.HOP]; out.append(e.process(b, b)[0])
        return np.concatenate(out)
    y = run(notes, '细腻'); assert np.sqrt(np.mean(y[48000 * 2:] ** 2)) < 0.01                  # steady music stays out
    y = run(hit, '细腻'); peak = np.max(np.abs(y[48000 * 4:48000 * 4 + 12000])); assert 0.2 < peak <= 1.0  # a hit comes through, within range
    assert np.max(np.abs(y)) <= 1.0
    S = np.abs(np.fft.rfft(y[48000 * 4:48000 * 4 + 12000])) ** 2; f = np.fft.rfftfreq(12000, 1 / 48000)
    fine = S[f >= 90].sum() / S.sum()
    y0 = run(hit, '均衡'); S0 = np.abs(np.fft.rfft(y0[48000 * 4:48000 * 4 + 12000])) ** 2
    assert fine > S0[f >= 90].sum() / S0.sum()                                                  # more of it above the body than 均衡


def test_hidhide_inverse():
    import json, tempfile, pathlib
    from takeover import Isolation
    pad = r'HID\VID_054C&PID_0CE6&MI_03\7&1&0&0000'
    for state, restored in (('--inv-on', True), ('--inv-off', False)):
        iso = Isolation(lambda _: None); logs = []; calls = []
        iso.log = logs.append; iso.receipt = None
        iso.path = pathlib.Path(tempfile.mkdtemp()) / 'r.json'
        iso.cli = pathlib.Path(__file__)                       # "installed"

        def hh(*args, st=state):
            calls.append(args)
            if '--inv-state' in args:
                return st + '\n--cloak-off\n'
            if '--dev-gaming' in args:
                return json.dumps([{'devices': [{'present': True, 'deviceInstancePath': pad}]}])
            return ''
        iso.hh = hh
        iso.open()
        change = calls[-1]
        assert ('--inv-off' in change) == restored and '--cloak-on' in change and '--dev-hide' in change
        assert json.loads(iso.path.read_text('utf8'))['restore_inv_on'] is restored      # survives a crash
        iso.close()
        assert ('--inv-on' in calls[-2]) == restored and '--dev-unhide' in calls[-2] and not iso.path.exists()
        assert '--dev-list' in calls[-1]
        assert any('反向' in m for m in logs) == restored


def test_receiver_paths():
    import ds_hid, re as _re
    from takeover import collection_paths, DEV_PATTERN
    guid = '{4d1e55b2-f16f-11cf-88cb-001111000030}'
    col1 = rf'\\?\hid#vid_054c&pid_0ce6&mi_03&col01#8&2f3a&0&0000#{guid}'
    col2 = rf'\\?\hid#vid_054c&pid_0ce6&mi_03&col02#8&2f3a&0&0001#{guid}'
    kbd = rf'\\?\hid#vid_054c&pid_0ce6&mi_05#8&aa&0&0000#{guid}'
    bt = rf'\\?\hid#{{00001124-0000-1000-8000-00805f9b34fb}}_vid&0002054c_pid&0ce6#8&1&0&0000#{guid}'
    plain = rf'\\?\hid#vid_054c&pid_0ce6#7&1&0&0000#{guid}'
    assert instance_path(col1) == r'HID\VID_054C&PID_0CE6&MI_03&COL01\8&2f3a&0&0000'
    assert instance_path(plain) == r'HID\VID_054C&PID_0CE6\7&1&0&0000' and instance_path(bt) is None
    rows = [dict(product_id=0x0CE6, interface_number=3, usage_page=0xFF00, usage=1, path=col2.encode()),
            dict(product_id=0x0CE6, interface_number=5, usage_page=1, usage=6, path=kbd.encode()),
            dict(product_id=0x0CE6, interface_number=-1, usage_page=1, usage=5, path=bt.encode()),
            dict(product_id=0x0CE6, interface_number=3, usage_page=1, usage=5, path=col1.encode())]
    keep = ds_hid.hid.enumerate
    try:
        ds_hid.hid.enumerate = lambda v, p: rows
        assert ds_hid.find_path() == (col1.encode(), 0x0CE6)                # gamepad, not the vendor channel, Bluetooth or keyboard
        ds_hid.hid.enumerate = lambda v, p: [rows[2], rows[0]]
        assert ds_hid.find_path()[0] == col2.encode()                       # a receiver beats Bluetooth
        ds_hid.hid.enumerate = lambda v, p: [rows[2]]
        assert ds_hid.is_bluetooth(ds_hid.find_path()[0])
        ds_hid.hid.enumerate = lambda v, p: [dict(product_id=0x0CE6, interface_number=2, usage_page=1, usage=5, path=b'other')]
        assert ds_hid.find_path()[0] == b'other'                            # another interface number, still a gamepad
        ds_hid.hid.enumerate = lambda v, p: [dict(product_id=0x0CE6, interface_number=0, path=b'audio')]
        assert ds_hid.find_path() == (None, None)
    finally:
        ds_hid.hid.enumerate = keep
    both = collection_paths(col1.encode(), rows)
    assert sorted(both) == sorted([instance_path(col1), instance_path(col2)])     # both collections, no keyboard
    assert collection_paths(bt.encode(), rows) == []
    for good in (instance_path(col1), instance_path(plain), PAD, r'USB\VID_054C&PID_0CE6&MI_03\7&1'):
        assert _re.match(DEV_PATTERN, good, _re.I), good
    for bad in (r'USB\VID_054C&PID_0CE6\7&1', r'HID\VID_054C&PID_09CC&MI_03\7&1', r'HID\VID_054C&PID_0CE6&MI_05\7&1'):
        assert not _re.match(DEV_PATTERN, bad, _re.I), bad


def test_trigger_presets():
    import trigger_presets as TP
    from ds_hid import effect_zones
    cfg = TP.scene_defaults()
    assert TP.effects(cfg) == (None, None)                                   # default: follow the sound
    for name in TP.NAMES[1:]:
        c = dict(cfg); c['trig_preset_L'] = name; c.update({TP.key(k, 'L'): v for k, v in TP.values_for(name).items()})
        e = TP.effect(c, 'L')
        assert e is not None and len(e) == 11 and e[0] in ((0x05,) if name == TP.OFF else (0x21, 0x25, 0x26)), name
        assert TP.effect(c, 'R') is None
        assert set(TP.uses(name)) <= set(TP.PARAMS)
    c = dict(cfg, trig_preset_R='重阻力', trig_start_R=50, trig_strength_R=7)
    e = TP.effect(c, 'R'); mask = int.from_bytes(e[1:3], 'little')
    assert e[0] == 0x21 and mask == sum(1 << z for z in range(5, 10))           # resistance from the middle on
    c = dict(cfg, trig_preset_L='枪械扳机', trig_start_L=30, trig_end_L=60, trig_strength_L=6)
    e = TP.effect(c, 'L'); assert e[0] == 0x25 and int.from_bytes(e[1:3], 'little') == (1 << 3) | (1 << 6) and e[3] == 5
    c = dict(cfg, trig_preset_L='枪械扳机', trig_start_L=80, trig_end_L=20)    # nonsense from sliders still valid
    e = TP.effect(c, 'L'); m = int.from_bytes(e[1:3], 'little'); assert bin(m).count('1') == 2
    c = dict(cfg, trig_preset_L='连发震动', trig_freq_L=999, trig_strength_L=0)
    e = TP.effect(c, 'L'); assert e[0] == 0x26 and e[9] == 60
    c = dict(cfg, trig_preset_L='渐重', trig_start_L=0, trig_strength_L=8)
    e = TP.effect(c, 'L'); packed = int.from_bytes(e[3:7], 'little')
    lv = [(packed >> (3 * z)) & 7 for z in range(10)]
    assert lv == sorted(lv) and lv[-1] == 7 and lv[0] == 0                    # light to heavy
    assert effect_zones([0] * 10) == bytes([5] + [0] * 10)
    assert TP.effect_name(None) == '-' and TP.effect_name(e) == '阻力'


def test_selfcheck_report():
    import selfcheck, getpass, os, urllib.parse
    from unittest.mock import patch
    home = os.path.expanduser('~'); user = getpass.getuser()
    text = selfcheck.sanitize(f'log at {home}\\traces and user {user} done')
    assert home not in text and (len(user) <= 2 or user not in text)
    t0 = 1000.0
    tl = [(t0 + i / 10, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, '', '-', '-') for i in range(50)]
    tl[20] = (t0 + 2.0, 0.1, 0.9, 1.0, 0.0, 0.9, 0.8, '破军·蓄力命中', '-', '震动')
    out = []; selfcheck._timeline(out, tl)
    rows = [r for r in out[2:]]
    assert len(rows) == 1 and '破军·蓄力命中' in rows[0] and '0.90' in rows[0]   # only rows with vibration
    url = selfcheck.issue_url(['缺少驱动：HidHide。到「系统」页点「一键安装依赖」。'])
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    assert url.startswith('https://github.com/QINYAN123/PS5Haptics/issues/new?') and '缺少驱动' in q['title'][0] and 'Ctrl+V' in q['body'][0]
    assert len(url) < 2000
    with patch.object(selfcheck, '_try', return_value=True):
        problems, _ = selfcheck.collect(stats={'xruns': 0, 'late': 1239})
        assert any('积压丢块' in p for p in problems)
        assert all('输出欠载' not in p for p in problems)


def test_game_profiles():
    import ps5_haptics_app as A
    cfg = dict(A.DEFAULTS); cfg['scene'] = '游戏'; cfg['grip_gain'] = 1.0
    cfg['user_games'] = [dict(id='a', name='某游戏', exe=r'D:\Games\Foo\Foo.exe', own=True, settings={'grip_gain': 0.4, 'trig_preset_R': '枪械扳机'}),
                         dict(id='b', name='另一个', exe=r'D:\Games\Bar\Bar.exe', own=False, settings={'grip_gain': 0.1})]
    r = A.Runner(cfg, lambda m: None)
    assert r.profile_for('foo.exe')['name'] == '某游戏' and r.profile_for('bar.exe') is None and r.profile_for('') is None
    eff = r.effective('foo.exe')
    assert eff['grip_gain'] == 0.4 and eff['trig_preset_R'] == '枪械扳机' and cfg['grip_gain'] == 1.0     # base untouched
    assert r.effective('bar.exe') == cfg and r.effective('other.exe') == cfg
    assert sorted(r.user_exes()) == ['bar.exe', 'foo.exe']
    cfg['scene'] = '影院'
    assert r.profile_for('foo.exe') is None                                   # films / music keep their own scene


def test_steam_app_for():
    import covers, tempfile
    d = pathlib.Path(tempfile.mkdtemp()) / 'steamapps'
    (d / 'common' / 'Some Game' / 'bin').mkdir(parents=True)
    (d / 'appmanifest_123.acf').write_text('"AppState"\n{\n\t"appid"\t\t"123"\n\t"name"\t\t"Some Game: Deluxe"\n\t"installdir"\t\t"Some Game"\n}\n', 'utf8')
    assert covers.steam_app_for(d / 'common' / 'Some Game' / 'bin' / 'game.exe') == (123, 'Some Game: Deluxe')
    assert covers.steam_app_for(r'D:\Games\Foo\Foo.exe') == (None, None)


def test_notes_url():
    import updater
    page = 'https://github.com/QINYAN123/PS5Haptics/releases/tag/v9.9.9'
    assert updater.notes_url(page, 'zh') == page
    u = updater.notes_url(page, 'ja')
    assert u.startswith('https://github-com.translate.goog/QINYAN123/PS5Haptics/releases/tag/v9.9.9?') and '_x_tr_tl=ja' in u
    assert updater.notes_url(None, 'zh').startswith('https://github.com/QINYAN123/PS5Haptics/releases')
    assert updater.notes_url('https://example.com/x', 'en') == 'https://example.com/x'


def test_deps_checks():
    import deps, tempfile
    real_svc, real_exe = deps.service_exists, deps.usbip_exe
    try:
        deps.service_exists = lambda name: True
        deps.usbip_exe = lambda: None
        assert deps.installed('usbip') is False and deps.installed('hidhide') is True   # driver left behind, no usbip.exe
        deps.usbip_exe = lambda: pathlib.Path(r'C:\Program Files\USBip\usbip.exe')
        assert deps.installed('usbip') is True
    finally:
        deps.service_exists, deps.usbip_exe = real_svc, real_exe
    assert set(deps.OFFICIAL) == {d[0] for d in deps.DEPS}
    for key, (url, sha) in deps.OFFICIAL.items():
        assert url.startswith('https://github.com/') and len(sha) == 64
        pat = next(d[3] for d in deps.DEPS if d[0] == key)
        assert pathlib.PurePath(url.rsplit('/', 1)[1]).match(pat), (url, pat)
    import xds
    assert 'usbip' in xds.USBIP_HELP and '重启' in xds.USBIP_HELP


def test_native_motor_mode_switch():
    from xds import VirtualDualSense

    pad = VirtualDualSense()

    def report(flags, flags2=0, left=80, right=40):
        payload = bytes([flags, 0, right, left, flags2]) + bytes(25)
        pad._on_raw(bytes([1, len(payload), 0]) + payload)
        return pad.feedback()[:2]

    assert report(0x03) == ((80, 40), True)
    assert report(0x04) == ((80, 40), True)  # Trigger-only report preserves motor state.
    assert report(0x02) == ((0, 0), False)   # Audio haptics ignore the motor bytes.
    assert report(0x02, 0x04) == ((80, 40), True)
    assert report(0x02, 0x04, 0, 0) == ((0, 0), True)


def test_stuck_guard():
    import ps5_haptics_app as A
    import numpy as np
    logs = []; g = A.StuckGuard(logs.append)
    vib = bytes([0x26, 0xFF, 3] + [0] * 8); bow = bytes([0x22, 2, 2, 0x3C] + [0] * 7)
    assert g.trigger('R', vib, 0.0) == vib and g.trigger('R', vib, 2.0) == vib
    assert g.trigger('R', vib, 3.5) is None and logs                  # trigger vibration left on: released
    assert g.trigger('R', bow, 3.6) == bow and g.trigger('R', bow, 60.0) == bow   # resistance may stay forever
    assert g.trigger('R', vib, 61.0) == vib                             # a new vibration works again
    assert g.motors(80, 40, 0.0) == (80, 40) and g.motors(80, 40, 6.0) == (0, 0)
    assert g.motors(90, 40, 6.1, 2.5) == (90, 40)
    assert g.motors(90, 40, 8.7, 2.5) == (0, 0)
    assert g.motors(0, 0, 9.0, 2.5) == (0, 0)
    assert g.motors(90, 40, 9.1, 2.5) == (90, 40)                            # values change: the game is driving it
    step = A.HOP / A.RATE
    t = 100.0
    phase = 2 * np.pi * 97 * np.arange(A.HOP) / A.RATE

    def render(seconds, amplitudes, events=False):
        nonlocal t
        states = []
        start = t
        for i in range(round(seconds / step)):
            t = start + i * step
            left, right = amplitudes(i * step)
            carrier = np.sin(phase + 2 * np.pi * 97 * i * step)
            event = start + int(i * step) if events else 0.0
            states.append(g.wave(left * carrier, right * carrier, event, t))
        t = start + seconds
        return states

    plateau = lambda s: (0.60 + 0.012 * np.sin(13 * s), 0.32)
    assert not any(render(12, plateau, events=True))   # recent events keep regular feedback
    g.reset_wave()
    assert not any(render(12, lambda s: (0.4 + 0.17 * np.sin(3 * s), 0.32)))
    g.reset_wave()
    assert not any(render(5.9, plateau))               # no event mod, issue #2 pattern
    assert render(1, plateau)[-1]
    assert all(render(1, plateau))
    assert not render(0.2, lambda s: (0.60, 0.48))[-1]  # new effect rearms, even if the strongest side stays the same
    assert render(6.5, plateau)[-1]
    assert not render(0.2, lambda s: (0.0, 0.0))[-1]    # silence rearms the guard
    assert not any(render(0.5, plateau))
    g.reset()
    assert not g.wave_muted and not g.seen
    assert g.trigger('R', vib, 62.0) == vib


def test_equal_peak_wave_changes():
    import numpy as np
    import ps5_haptics_app as app

    guard = app.StuckGuard(lambda _: None)
    samples = np.arange(app.HOP) / app.RATE
    block = 0

    def render(seconds, right_tone):
        nonlocal block
        states = []
        for _ in range(round(seconds * app.RATE / app.HOP)):
            now = block * app.HOP / app.RATE
            t = now + samples
            left = 0.6 * np.sin(2 * np.pi * 100 * t)
            right = 0.3 * right_tone(t)
            states.append(guard.wave(left, right, 0.0, now))
            block += 1
        return states

    # Equal peaks on both grips, only the quieter grip changes frequency.
    alternating = lambda t: np.sin(2 * np.pi * np.where(t.astype(int) % 2, 180, 80) * t)
    assert not any(render(10, alternating))
    steady = lambda t: np.sin(2 * np.pi * 100 * t)
    assert render(7, steady)[-1]
    assert not render(0.3, lambda t: np.sin(2 * np.pi * 180 * t))[-1]
    # Same frequency and peak, but changing pulse width.
    guard.reset()
    pulses = lambda t: ((t * 100) % 1 < np.where(t.astype(int) % 2, 0.2, 0.8)).astype(float)
    assert not any(render(10, pulses))


def test_silent_source_releases_audio_triggers(scene="游戏", suppress=False, retry_release=False, reconnect=False):
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import ps5_haptics_app as app

    logs = []
    cfg = dict(app.DEFAULTS, mode='普通', capture='系统', speaker_mode='关闭', source_hint='loop',
               ww_fx=False, ww_vision=False, scene=scene, scenes={scene: {"suppress_background": suppress}})
    if retry_release:
        cfg['trigger_mode'] = '关闭'
    runner = app.Runner(cfg, logs.append)
    clock = [100.]
    first = True
    def get(timeout):
        nonlocal first
        clock[0] += timeout
        if reconnect and clock[0] > 100.7:
            hid.reopen_count = 1
        if first:
            first = False
            return np.ones(2 * app.HOP, np.float32)
        if clock[0] >= 101.:
            runner.stop_ev.set()
        raise app.queue.Empty

    hid, engine, output = Mock(), Mock(), Mock()
    hid.firmware_info.return_value = None
    hid.read_error = None
    hid.l2 = hid.r2 = 128
    hid.last = (None, None)
    hid.reopen_count = 0
    if retry_release:
        attempts = []
        def retry(*args, **kwargs):
            attempts.append(clock[0])
            return len(attempts) > 1
        hid.set_triggers.side_effect = retry
    hid.poll_input.return_value = (0.5, 0.5)
    hid.buttons.last_action = -100.
    hid.buttons.drain.return_value = ()
    hid.buttons.drain_named.return_value = ()
    engine.process.side_effect = lambda l, r, _: (l, r, (float(l.max()), float(r.max())))
    output.dev = {'name': 'test pad'}
    output.failure = None
    src = {'name': 'loop', 'defaultSampleRate': app.RATE, 'maxInputChannels': 2}
    with TemporaryDirectory() as tmp, ExitStack() as ctx:
        for name, value in [('rescan', Mock()), ('foreground_window', lambda: 1), ('foreground_exe', lambda *_: ''),
                            ('HapticOut', Mock(return_value=output)), ('DualSenseHID', Mock(return_value=hid)),
                            ('pa_end', Mock()), ('HapticEngine', Mock(return_value=engine)), ('ROOT', pathlib.Path(tmp))]:
            ctx.enter_context(patch.object(app, name, value))
        ctx.enter_context(patch.object(runner, '_open_loopback', return_value=(Mock(), src, Mock())))
        ctx.enter_context(patch.object(runner.q, 'get', side_effect=get))
        ctx.enter_context(patch.object(app.time, 'monotonic', side_effect=lambda: clock[0]))
        runner.run()
        assert not (pathlib.Path(tmp) / 'last-error.txt').exists(), logs
    effects = [args[0][0][0] for args in hid.set_triggers.call_args_list]
    if retry_release:
        assert effects == [app.effect_off()[0]] * 2, effects
        assert 0.09 <= attempts[1] - attempts[0] <= 0.15
    elif reconnect:
        assert effects[-2:] == [app.effect_off()[0]] * 2, effects
    elif suppress:
        assert effects and all(e == app.effect_off()[0] for e in effects), (scene, effects)
    else:
        assert effects[0] == 0x26 and effects[-1] == app.effect_off()[0], effects


def test_audio_reset_and_failed_start_cleanup():
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import ds_audio
    import ps5_haptics_app as app

    backend = Mock()
    with patch.object(ds_audio, 'pa_new', return_value=backend), patch.object(ds_audio, 'pa_end') as end, \
            patch.object(ds_audio, 'find_dualsense_output', return_value={'index': 1}), \
            patch.object(ds_audio, 'pa_open', side_effect=OSError('endpoint reset')):
        for supplied in (None, backend):
            try:
                ds_audio.HapticOut(supplied)
            except OSError:
                pass
            else:
                raise AssertionError('simulated device loss must fail the open')
        end.assert_called_once_with(backend)

    runner = app.Runner(dict(app.DEFAULTS, capture='系统混音'), lambda _: None)
    stream, reopened, src = Mock(), Mock(), {'name': 'loop', 'defaultSampleRate': 48000, 'maxInputChannels': 2}
    stream.is_active.side_effect = stream.stop_stream.side_effect = OSError('disconnected')
    with patch.object(runner, '_open_stream', side_effect=[OSError('still unavailable'), reopened]):
        assert runner._refresh_stream(stream, backend, src) is None
        assert runner._refresh_stream(None, backend, src) is reopened
        assert runner._refresh_stream(reopened, backend, src) is reopened
    stream.close.assert_called_once()

    tracked = [Mock(), Mock()]
    recovered_out = Mock()
    with patch.object(runner, '_open_loopback', side_effect=[(backend, src, t) for t in tracked]), \
            patch.object(app, 'HapticOut', side_effect=[OSError(-9996, 'Invalid device'), recovered_out]), \
            patch.object(app, 'rescan') as rescan, patch.object(app, 'pa_end') as end, \
            patch.object(runner.stop_ev, 'wait'):
        assert runner._open_audio() == (backend, src, tracked[1], recovered_out)
        assert rescan.call_count == 2
        tracked[0].close.assert_called_once()
        tracked[1].close.assert_not_called()
        end.assert_called_once_with(backend)

    with TemporaryDirectory() as tmp, patch.object(app, 'ROOT', Path(tmp)), \
            patch.object(app, 'foreground_exe', return_value=''), patch.object(app, 'rescan'), \
            patch.object(runner, '_open_loopback', return_value=(backend, src, reopened)), \
            patch.object(app, 'HapticOut', side_effect=RuntimeError('output lost')), patch.object(app, 'pa_end') as end:
        runner.run()
        assert runner.stop_ev.is_set()
        reopened.close.assert_called_once()
        end.assert_called_once_with(backend)


def test_speaker_route_recovers_after_native_audio_goes_quiet():
    from haptic_dsp import SPEAKER_MODES
    from ps5_haptics_app import NATIVE_SPK_BASE, speaker_route

    assert SPEAKER_MODES == ('关闭', '仅技能提示音', '特殊事件', '全部游戏声')
    assert NATIVE_SPK_BASE == 1.0
    assert speaker_route('关闭', False, True, True) == '关闭'
    assert speaker_route('全部游戏声', True, True, True) == '全部游戏声'
    assert speaker_route('仅技能提示音', False, True, False) == '游戏原生'
    assert speaker_route('仅技能提示音', False, False, True) == '游戏接管'
    assert speaker_route('仅技能提示音', True, False, False) == '静默'
    assert speaker_route('仅技能提示音', False, False, False) == '技能提示音'
    assert speaker_route('特殊事件', False, True, False) == '游戏原生'
    assert speaker_route('特殊事件', False, False, False) == '特殊事件'
    assert speaker_route('特殊事件', False, False, True) == '游戏接管'
    assert speaker_route('特殊事件', True, False, False) == '静默'
    assert speaker_route('游戏原生', False, False, False) == '游戏原生'


def test_game_capture_never_falls_back_to_system_mix():
    from unittest.mock import Mock, patch
    import ps5_haptics_app as app

    runner = app.Runner({'scene': '游戏', 'capture': '自动'}, lambda _: None)
    assert runner.capture_locked and not runner._allow_system_mix()
    assert app.capture_request({'scene': '音乐', 'capture': '自动'}) == ('auto', None)
    assert app.capture_request(dict(capture='锁定进程', capture_exe='C:/Games/GAME.EXE')) == ('pinned', 'game.exe')
    with patch.object(app, 'rescan'), patch.object(app, 'pa_new', return_value='backend'), \
            patch.object(app, 'HapticOut', return_value='haptics'), patch.object(runner, '_open_loopback') as loopback:
        backend, source, stream, output = runner._open_audio()
        assert (backend, source['maxInputChannels'], stream, output) == ('backend', 2, None, 'haptics')
        loopback.assert_not_called()

    runner.capture = ('pinned', 'game.exe')
    runner.proc = Mock()
    runner.proc.sounding.return_value = False
    assert not runner._allow_system_mix()
    runner.capture = ('mix', None)
    assert runner._allow_system_mix()


def test_game_process_sticks_across_alt_tab_and_tracks_new_game():
    from unittest.mock import Mock, patch
    import queue, threading
    import proc_loopback as plb

    first = (100, 'game.exe')
    next_game = (200, 'next.exe')
    foreground = Mock(side_effect=[first, None, next_game, None])
    proc = plb.ProcSource(queue.Queue(), lambda _: None, threading.Event(), foreground)
    request = ('game', ('game.exe', 'next.exe'))
    with patch.object(plb, 'find_pid', side_effect=[first, None, next_game]) as find:
        assert proc.select(request, None, False) == first
        assert proc.select(request, first, True) == first
        assert proc.select(request, first, True) == next_game
        assert proc.select(request, next_game, True) is None
        assert proc.select(('pinned', 'next.exe'), None, False) == next_game
        assert proc.select(('pinned', ''), None, False) is None
        assert [args[0][0] for args in find.call_args_list] == ['game.exe', 'next.exe', 'next.exe']


def test_hid_reader_reconnects_same_path_and_releases_input():
    from unittest.mock import Mock, patch
    import ds_hid

    original = Mock()
    original.read.side_effect = OSError('read error')
    replacement = Mock()
    report = bytearray(ds_hid.NEUTRAL_INPUT)
    report[5] = 120
    replacement.read.side_effect = [[], report]
    received = []

    def forward(data):
        received.append(data)
        if data[5]:
            controller.reader_stop.set()

    with patch.object(ds_hid, 'find_path', return_value=(b'physical', 0x0DF2)), \
            patch.object(ds_hid.hid, 'device', side_effect=[original, replacement]):
        controller = ds_hid.DualSenseHID()
        controller.start_reader(forward)
        controller.reader.join(3)
        assert not controller.reader.is_alive()
        assert received == [ds_hid.NEUTRAL_INPUT, bytes(report)]
        assert controller.read_error is None and controller.l2 == 120
        replacement.open_path.assert_called_once_with(b'physical')
        original.close.assert_called_once()
        controller.close()


def test_hidhide_uses_opened_pad_before_broad_discovery():
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import ds_hid
    from takeover import Isolation, collection_paths

    prefix = r'\\?\hid#vid_054c&pid_0df2&mi_03&col'
    pad = prefix + r'01#8&aaaa&0&0000#{guid}'
    sibling = prefix + r'02#8&aaaa&0&0001#{guid}'
    other = prefix + r'01#8&bbbb&0&0000#{guid}'
    rows = [{'path': path.encode()} for path in (pad, sibling, other)]
    assert len(collection_paths(pad, rows)) == 2
    iso = Isolation(lambda _: None)
    iso.cli = Path(__file__)
    iso.log = Mock()
    iso.receipt = None
    iso.hh = Mock(side_effect=['--cloak-off', ''])
    with TemporaryDirectory() as tmp, patch.object(ds_hid.hid, 'enumerate', return_value=rows):
        iso.path = Path(tmp) / 'receipt.json'
        iso.open(pad)
        assert len(iso.receipt['devices']) == 2
        assert all('aaaa' in item for item in iso.receipt['devices'])
        assert all('--dev-gaming' not in call.args for call in iso.hh.call_args_list)
        iso.hh = Mock(return_value='')
        iso.rebind(other)
        assert len(iso.receipt['devices']) == 3
        assert 'bbbb' in iso.path.read_text('utf8')
        assert '--dev-hide' in iso.hh.call_args.args
        iso.hh.return_value = '--cloak-off --inv-off'
        iso.close()
        assert iso.hh.call_args_list[-2].args.count('--dev-unhide') == 3
        assert '--dev-list' in iso.hh.call_args.args


def test_volume():
    assert gain_for(0.0, 0) == 1.0
    assert abs(gain_for(-6.0206, 0) - 2.0) < 0.01
    assert gain_for(-60.0, 0) == MAX_GAIN
    assert gain_for(-20.0, 0x1) == 1.0                                   # hardware volume: capture is not attenuated
    assert abs(gain_for(-20.0, 0x2 | 0x4) - MAX_GAIN) < 1e-9
    assert gain_for(3.0, 0) == 1.0


class XGamepad(C.Structure):
    _fields_ = [('wButtons', C.c_ushort), ('bLeftTrigger', C.c_ubyte), ('bRightTrigger', C.c_ubyte),
                ('sThumbLX', C.c_short), ('sThumbLY', C.c_short), ('sThumbRX', C.c_short), ('sThumbRY', C.c_short)]


class XState(C.Structure):
    _fields_ = [('dwPacketNumber', C.c_uint), ('Gamepad', XGamepad)]


class XVibration(C.Structure):
    _fields_ = [('wLeft', C.c_ushort), ('wRight', C.c_ushort)]


def test_live():
    xi = C.WinDLL('xinput1_4')
    before = {i for i in range(4) if xi.XInputGetState(i, C.byref(XState())) == 0}
    v = VirtualX360(); v.open()
    try:
        slot = None; st = XState()
        for _ in range(40):
            time.sleep(0.1)
            v.forward(report(lx=255, l2=99, face=0x28))
            new = [i for i in range(4) if i not in before and xi.XInputGetState(i, C.byref(st)) == 0]
            if new:
                slot = new[0]
                if st.Gamepad.wButtons & 0x1000:
                    break
        assert slot is not None, 'virtual Xbox pad never appeared in XInput'
        xi.XInputGetState(slot, C.byref(st))
        assert st.Gamepad.wButtons & 0x1000 and st.Gamepad.bLeftTrigger == 99 and st.Gamepad.sThumbLX == 32767, (st.Gamepad.wButtons, st.Gamepad.bLeftTrigger, st.Gamepad.sThumbLX)
        assert xi.XInputSetState(slot, C.byref(XVibration(0xFFFF, 0x8000))) == 0
        for _ in range(20):
            time.sleep(0.05)
            if v.feedbacks:
                break
        large, small, color = v.rumble()
        assert large == 1.0 and 0.49 < small < 0.51 and color is None, (large, small, color)
        print('live: slot', slot, 'A/LT/LX ok, rumble', large, round(small, 3))
    finally:
        xi.XInputSetState(slot if slot is not None else 0, C.byref(XVibration(0, 0))) if slot is not None else None
        v.close()
    for i in range(100):
        if xi.XInputGetState(slot, C.byref(XState())) != 0:
            print(f'live: pad gone {i * 0.1:.1f} s after close')
            return
        time.sleep(0.1)
    raise AssertionError('virtual pad still there 10 s after close')


def test_game_music_gate():
    from voice_gate import GameSoundGate
    gate = GameSoundGate()
    rng = np.random.default_rng(403)
    drum = rng.normal(0, .045, 480) * np.exp(-np.arange(480) / 120)
    skill = rng.normal(0, .13, 480)
    outputs = []
    for hop in range(430):
        t = (np.arange(480) + hop * 480) / 48000
        chord = sum(.06 * np.sin(2*np.pi*f*t) for f in (110, 330, 550))
        music = chord + (drum if hop % 40 == 0 else 0)
        impact = skill if hop in (284, 309, 339) else 0.
        # The skill is panned out of phase; a mono detector would lose it.
        outputs.append(gate.gain(music + impact, music - impact, attack=280 <= hop < 350))
    assert max(outputs[80:280]) == 0, 'repeating music leaked'
    assert outputs[284] == outputs[309] == outputs[339] == 1., 'missed an impact over music'
    assert max(outputs[365:]) == 0, 'gate failed to close'


def test_scene_suppression():
    from voice_gate import suppression_enabled
    assert not suppression_enabled({'voice_gate': False})
    assert not suppression_enabled({'voice_gate': False, 'scenes': {'游戏': {'suppress_background': True}}})
    for scene in ('游戏', '影院', '音乐'):
        defaults = dict(scene=scene, suppress_background=True)
        assert suppression_enabled(defaults) == (scene == '游戏')
        legacy = dict(scene=scene, scenes={scene: {'voice_gate': False}}, suppress_background=True)
        assert not suppression_enabled(legacy)
        assert suppression_enabled(dict(legacy, scenes={scene: {'suppress_background': True}}))
        test_silent_source_releases_audio_triggers(scene, suppress=True)


def test_button_map():
    from itertools import combinations
    from button_haptics import BUTTONS
    from pad_input import ButtonMap, BUTTON_LABELS
    from takeover import ds4_report, x360_report
    from xds import asb_input
    from ww_bike import BikeInput

    neutral = bytearray(64)
    neutral[0], neutral[8], neutral[10] = 1, 8, 0
    neutral[1:5] = bytes([128]*4)
    neutral[12:] = bytes(range(52))
    def held(key):
        data = bytearray(neutral)
        if key in ('up', 'right', 'down', 'left'):
            data[8] = ('up', 'right', 'down', 'left').index(key)*2
        elif key in ('L2', 'R2'):
            data[5 if key == 'L2' else 6] = 255
            data[9] |= 4 if key == 'L2' else 8
        else:
            byte, bit = BUTTONS[key][:2]
            data[byte] |= bit
        return data
    assert ButtonMap({'R1': 'R1'}).apply(neutral) is neutral
    for a, b in combinations(BUTTON_LABELS, 2):
        mapper = ButtonMap(ButtonMap().swap(a, b))
        for physical, target in ((a,b),(b,a)):
            mapped = mapper.apply(held(physical))
            expect = held(target)
            assert mapped == expect, (physical,target)
            assert asb_input(mapped) == asb_input(expect)
            assert bytes(ds4_report(mapped, 0)) == bytes(ds4_report(expect, 0))
            assert bytes(x360_report(mapped)) == bytes(x360_report(expect))
            assert mapper.apply(neutral) == neutral
    triggers = ButtonMap({'L2':'R2','R2':'L2'})
    press = held('L2'); press[5] = 73
    assert triggers.apply(press)[5:7] == bytes([0,73])
    assert triggers.trigger_effects('left','right') == ('right','left')
    shoulder = ButtonMap({'R1':'R2','R2':'R1'})
    press = held('R2')
    for val, down in ((80,False),(128,True),(105,True),(95,False)):
        press[6] = val
        assert bool(shoulder.apply(press)[9] & 2) == down
    swap = BikeInput()
    assert shoulder.uses_right_shoulder and not ButtonMap().uses_right_shoulder
    assert swap.apply(shoulder.apply(held('R2')), not shoulder.uses_right_shoulder) == held('R1')
    assert shoulder.trigger_effects('left','right') == ('left',None)
    direction = ButtonMap({'cross':'up','up':'cross'})
    diagonal = held('right'); diagonal[8] |= 0x20
    assert direction.apply(diagonal)[8] == 1
    opposed = held('down'); opposed[8] |= 0x20
    assert direction.apply(opposed)[8] == 8


def test_proc_loopback_multi_pid_and_stickiness():
    import queue
    import threading
    from unittest.mock import patch
    import proc_loopback as plb
    import ps5_haptics_app as app

    # Launcher stub (29 MB parent) vs real UE5 game (13 GB child): must pick real game even if stub was prefer_pid.
    matches = [(21892, 'Sample.exe', 100), (17036, 'Sample.exe', 21892)]
    ws = {21892: 29 << 20, 17036: 13000 << 20}
    assert plb._select_best_pid(matches, mem_fn=ws.get) == (17036, 'Sample.exe')
    assert plb._select_best_pid(matches, mem_fn=ws.get, prefer_pid=21892) == (17036, 'Sample.exe')
    # Anti-cheat child where memory query is denied (None): still prefer child over unprotected stub.
    assert plb._select_best_pid(matches, mem_fn={21892: 29 << 20, 17036: None}.get) == (17036, 'Sample.exe')
    # Equal-sized workers keep prefer_pid stable.
    workers = [(10, 'w.exe', 1), (20, 'w.exe', 1)]
    assert plb._select_best_pid(workers, mem_fn={10: 50 << 20, 20: 50 << 20}.get, prefer_pid=10) == (10, 'w.exe')

    # ProcSource.select must not ping-pong between 'sample.exe' (foreground) and 'Sample.exe' (stub) on focus loss.
    fg_seq = iter([(17036, 'sample.exe'), None, (21892, 'Sample.exe'), (17036, 'sample.exe')])
    src = plb.ProcSource(queue.Queue(), lambda _m: None, threading.Event(), lambda _t: next(fg_seq))
    with patch.object(plb, '_pid_alive', side_effect=lambda p: p == 17036), \
         patch.object(plb, '_process_ws_bytes', side_effect=lambda p: ws.get(p, 0)), \
         patch.object(plb, 'find_pid', side_effect=AssertionError('must not rescan snapshot while current pid is alive')):
        cur = src.select(('game', ('sample.exe',)), None, False)
        assert cur == (17036, 'sample.exe')
        assert src.select(('game', ('sample.exe',)), cur, True) == (17036, 'sample.exe')  # transient None
        assert src.select(('game', ('sample.exe',)), cur, True) == (17036, 'sample.exe')  # small stub dialog focus
        assert src.select(('game', ('sample.exe',)), cur, True) == (17036, 'sample.exe')


def test_proc_hot_reattach_and_stick_coalescing():
    import numpy as np
    import queue
    import threading
    from types import SimpleNamespace
    from unittest.mock import patch
    import proc_loopback as plb
    from xds import VirtualDualSense

    # 1) Silent menu must not thrash ProcessLoopback or drop key; stalled audible stream must hot-reattach while keeping key.
    q = queue.Queue()
    stop = threading.Event()
    created = []
    closed = []
    keys_seen = []
    has_audio_flag = [False]
    now_t = [100.0]

    class FakePL:
        def __init__(self, pid):
            self.pid = pid
            created.append(pid)
            self.calls = 0

        def read(self, _ms=20):
            self.calls += 1
            keys_seen.append(src.key)
            if len(created) == 1:
                if self.calls == 1:
                    now_t[0] += 1.0  # > 0.8s while silent menu (has_audio=False): must NOT reattach or drop key
                    return np.zeros(0, np.float32)
                if self.calls == 2:
                    has_audio_flag[0] = True
                    now_t[0] += 1.0  # > 0.8s while game HAS audio: must hot-reattach keeping key
                    return np.zeros(0, np.float32)
            stop.set()
            return np.full(10, 0.1, np.float32)

        def close(self):
            closed.append(self.pid)

    src = plb.ProcSource(q, lambda _m: None, stop, lambda _t: (777, 'sample.exe'))
    src.request = ('game', ('sample.exe',))
    with patch.object(plb, 'ProcessLoopback', FakePL), \
         patch.object(plb, '_pid_has_audio', side_effect=lambda _p: has_audio_flag[0]), \
         patch.object(plb, '_pid_alive', return_value=True), \
         patch.object(plb.time, 'monotonic', side_effect=lambda: now_t[0]), \
         patch.object(plb.comtypes, 'CoInitializeEx'), patch.object(plb.comtypes, 'CoUninitialize'):
        src.run()

    assert len(created) == 2 and len(closed) == 2
    assert src.reattach == 1
    assert all(k == (('game', ('sample.exe',)), 777) for k in keys_seen)
    assert not q.empty()

    # 2) VirtualDualSense: stick-only updates coalesce <2 ms, button/trigger changes flush at once.
    sent = []
    pad = VirtualDualSense()
    pad.sock = SimpleNamespace(sendall=lambda d: sent.append(d))
    rep = bytearray(64)
    rep[0], rep[8] = 1, 8
    rep[1] = 128
    with patch('xds.time.perf_counter', side_effect=[1.000, 1.0005, 1.0025, 1.0028]):
        pad.forward(bytes(rep))          # initial
        rep[1] = 140
        pad.forward(bytes(rep))          # stick delta at 0.5 ms -> coalesced
        rep[1] = 160
        pad.forward(bytes(rep))          # stick delta at 2.5 ms -> sent
        rep[8] |= 0x20                   # button press at +0.3 ms -> sent immediately
        pad.forward(bytes(rep))
    assert len(sent) == 3


def test_v2328_fixes():
    from types import SimpleNamespace
    from unittest.mock import patch
    import deps
    import ps5_haptics_app as app

    # 1) Trigger gear-chatter hysteresis: tiny amp=1 noise doesn't engage, amp>=2 engages and holds 150 ms.
    active, holds = [False, False], [0.0, 0.0]
    amp, active, holds = app.smooth_trigger_amp((1, 0), active, holds, 10.0)
    assert amp == (0, 0) and active == [False, False]
    amp, active, holds = app.smooth_trigger_amp((3, 0), active, holds, 10.05)
    assert amp == (3, 0) and active == [True, False]
    amp, active, holds = app.smooth_trigger_amp((0, 0), active, holds, 10.10)
    assert amp == (1, 0) and active == [True, False]
    amp, active, holds = app.smooth_trigger_amp((0, 0), active, holds, 10.25)
    assert amp == (0, 0) and active == [False, False]

    # 2) usbip OS build check rejects older Win10 (< 19041) cleanly without launching incompatible setup.
    with patch.object(deps.sys, 'getwindowsversion', return_value=SimpleNamespace(build=17763), create=True), \
         patch.object(deps.platform, 'machine', return_value='AMD64'), \
         patch.dict(deps.os.environ, {}, clear=False):
        ok, msg = deps.usbip_supported()
        assert not ok and '19041' in msg
    with patch.object(deps.sys, 'getwindowsversion', return_value=SimpleNamespace(build=26200), create=True), \
         patch.object(deps.platform, 'machine', return_value='AMD64'):
        ok, _ = deps.usbip_supported()
        assert ok


def test_v2329_trigger_fixes():
    import ps5_haptics_app as app
    from ds_hid import DualSenseHID, effect_off, effect_vibration
    import trigger_presets as TP

    # 1) Unpressed trigger with press gate enabled never engages audio vibration, and releasing trigger drops immediately.
    active, holds = [False, False], [0.0, 0.0]
    amp, active, holds = app.smooth_trigger_amp((6, 6), active, holds, 10.0, pressed=(False, False))
    assert amp == (0, 0) and active == [False, False]
    amp, active, holds = app.smooth_trigger_amp((6, 0), active, holds, 10.05, pressed=(True, False))
    assert amp == (6, 0) and active == [True, False]
    amp, active, holds = app.smooth_trigger_amp((6, 0), active, holds, 10.08, pressed=(False, False))
    assert amp == (0, 0) and active == [False, False]

    # 2) Native trigger stabilizer: stops 0x22 <-> 0x05 idle/combat gear thrashing while unpressed, releases at once when pressed.
    bow = bytes.fromhex('2205002400000000000000')
    vib = effect_vibration(6, 40)
    off = effect_off()
    phys = off
    phys = app.stabilize_native_trigger(bow, phys, pressed=False, press_gate=True)
    assert phys == bow
    # Game briefly sends 0x05 during sword swing / idle while finger is off trigger -> stays parked at bow (zero gear movement).
    phys = app.stabilize_native_trigger(off, phys, pressed=False, press_gate=True)
    assert phys == bow
    # Game sends 0x26 vibration while finger is off trigger -> ignored, stays parked at bow.
    phys = app.stabilize_native_trigger(vib, phys, pressed=False, press_gate=True)
    assert phys == bow
    # User presses trigger while game wants 0x05 -> releases immediately.
    phys = app.stabilize_native_trigger(off, phys, pressed=True, press_gate=True)
    assert phys == off
    # While at off, game sends 0x26 while unpressed -> stays off.
    assert app.stabilize_native_trigger(vib, phys, pressed=False, press_gate=True) == off
    assert app.stabilize_native_trigger(vib, phys, pressed=True, press_gate=True) == vib

    # 3) trigger_presets '关闭' preset outputs effect_off() with no sliders.
    assert TP.OFF == '关闭' and TP.uses(TP.OFF) == ()
    assert TP.effect({TP.preset_key('L'): TP.OFF}, 'L') == off

    # 4) DualSenseHID.set_triggers never re-sends identical trigger reports even after >1.0 s unless forced.
    h = DualSenseHID.__new__(DualSenseHID)
    h.dev = FakeDev(); h.lock = threading.Lock(); h.recovering = threading.Event()
    h.last = (None, None); h.last_write = 0.0; h.reader = None
    assert h.set_triggers(off, off) is True
    assert len(h.dev.sent) == 1
    h.last_write -= 5.0
    assert h.set_triggers(off, off) is False
    assert len(h.dev.sent) == 1
    assert h.set_triggers(off, off, force=True) is True
    assert len(h.dev.sent) == 2


def test_v2330_speaker_stability():
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import ps5_haptics_app as app
    from speaker_safety import SpeakerSafety

    # 1) Catmull-Rom Resampler keeps clean continuity across unity (1.0) and fractional drift ratios.
    rs = app.Resampler()
    t = np.arange(app.RATE * 2) / app.RATE
    sig = (0.4 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
    ratios = [1.0, 1.0, 0.992, 0.988, 1.0, 1.015, 1.02, 1.0]
    outs = []
    for k in range(80):
        blk = sig[k * app.HOP:(k + 1) * app.HOP]
        l, _ = rs.process(blk, blk, ratios[(k // 10) % len(ratios)])
        outs.append(l)
    joined = np.concatenate(outs)
    expected_step = 0.4 * 2 * np.pi * 1000 / app.RATE
    max_step = float(np.max(np.abs(np.diff(joined[10:]))))
    assert max_step < expected_step * 1.35, (max_step, expected_step)
    # Short single-sample block under 2x ratio must not raise or go out of bounds.
    rs_short = app.Resampler()
    s1, _ = rs_short.process(np.array([0.25], np.float32), np.array([0.25], np.float32), 2.0)
    assert len(s1) <= 1

    # 2) Bidirectional drift_speed controller pulls back < 15 ms, speeds up > 35 ms, and snaps cleanly in deadband.
    s = 1.0
    for _ in range(100):
        s = app.drift_speed(0.002, s, has_ring=True)
    assert 0.984 <= s <= 0.992, s
    assert app.drift_speed(0.002, 1.0, has_ring=False) == 1.0
    for _ in range(100):
        s = app.drift_speed(0.070, s, has_ring=True)
    assert 1.010 <= s <= 1.026, s
    s = 1.002
    for _ in range(60):
        s = app.drift_speed(0.025, s, has_ring=True)
    assert s == 1.0, s

    # 3) Runner in 原生透传 does NOT spam hid.enable_speaker every 5 s, but re-asserts on HID reopen.
    logs = []
    cfg = dict(app.DEFAULTS, mode='原生透传', capture='系统', speaker_mode='全部游戏声', source_hint='loop',
               ww_fx=False, ww_vision=False, record_native=False)
    runner = app.Runner(cfg, logs.append)
    clock = [100.0]

    hid, engine, vpad, iso = Mock(), Mock(), Mock(), Mock()
    hid.firmware_info.return_value = None
    hid.read_error = None
    hid.l2 = hid.r2 = 0
    hid.last = (None, None)
    hid.reopen_count = 0
    hid.poll_input.return_value = (0.0, 0.0)
    hid.buttons.last_action = -100.0
    hid.buttons.drain.return_value = ()
    hid.buttons.drain_named.return_value = ()
    engine.process.side_effect = lambda l, r, _: (l, r, (0.0, 0.0))
    vpad.feedback.return_value = ((0, 0), False, None)
    vpad.wave.pull.return_value = (np.zeros(app.HOP, np.float32), np.zeros(app.HOP, np.float32))
    vpad.triggers.return_value = (None, None, 0)
    vpad.spk_peak = 0
    vpad.frames = {'in': 0, 1: 0, 3: 0}
    vpad.trigger_press_times = (None, None)

    class FakeOut:
        dev = {'name': 'test pad'}
        failure = None
        xruns = 0
        overruns = 0
        _use_ring = True
        speaker_safety = SpeakerSafety()
        def buffered_s(self): return 0.030
        def feed(self, *a, **kw): pass
        def close(self): pass

    def get(timeout):
        clock[0] += 0.2
        if clock[0] >= 107.0 and hid.reopen_count == 0:
            hid.reopen_count = 1
        if clock[0] >= 112.0:
            runner.stop_ev.set()
        return np.zeros(2 * app.HOP, np.float32)

    src = {'name': 'loop', 'defaultSampleRate': app.RATE, 'maxInputChannels': 2}
    with TemporaryDirectory() as tmp, ExitStack() as ctx:
        for name, value in [('rescan', Mock()), ('foreground_window', lambda: 1), ('foreground_exe', lambda *_: ''),
                            ('HapticOut', Mock(return_value=FakeOut())), ('DualSenseHID', Mock(return_value=hid)),
                            ('VirtualDualSense', Mock(return_value=vpad)), ('Isolation', Mock(return_value=iso)),
                            ('pa_end', Mock()), ('HapticEngine', Mock(return_value=engine)), ('ROOT', pathlib.Path(tmp))]:
            ctx.enter_context(patch.object(app, name, value))
        ctx.enter_context(patch.object(runner, '_open_loopback', return_value=(Mock(), src, Mock())))
        ctx.enter_context(patch.object(runner.q, 'get', side_effect=get))
        ctx.enter_context(patch.object(app.time, 'monotonic', side_effect=lambda: clock[0]))
        runner.run()
        assert not (pathlib.Path(tmp) / 'last-error.txt').exists(), logs
    # Expect: 1 on startup + 1 when HID reopens at 7 s (112s-100s=12s would be 3-4 times under old 5s loop).
    assert hid.enable_speaker.call_count == 2, hid.enable_speaker.call_count


def test_v2331_ps_screenshot():
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import ps_screenshot as PS
    import ps5_haptics_app as app
    from speaker_safety import SpeakerSafety

    # 1) mask_ps_button clears only byte 10 bit 0 (0x01), preserving touchpad (0x02), mute (0x04) and neutral zero-copy.
    neutral = report()
    assert PS.mask_ps_button(neutral) is neutral
    ps_touch = bytearray(neutral)
    ps_touch[10] = 0x07
    masked = PS.mask_ps_button(bytes(ps_touch))
    assert masked[10] == 0x06 and masked[:10] == bytes(ps_touch[:10])

    # 2) Edge detection, startup-hold ignore, cooldown debounce, reset, and shutter callback.
    calls = []
    clicks = []
    done = threading.Event()
    def fake_runner(mode, game):
        calls.append((mode, game))
        done.set()
        return f'ok {mode}'

    clock = [100.0]
    with patch.object(PS.time, 'monotonic', side_effect=lambda: clock[0]):
        det = PS.PSScreenshot(log=lambda _m: None, on_trigger=lambda: clicks.append(1), cooldown=0.6, runner=fake_runner)
        # Startup with PS already held must not trigger.
        assert det.observe(bytes(ps_touch), '系统截图', 'game.exe') is False
        assert det.observe(neutral, '系统截图', 'game.exe') is False
        # Rising edge fires once.
        done.clear()
        assert det.observe(bytes(ps_touch), '系统截图', 'game.exe') is True
        assert done.wait(2.0) and len(calls) == 1 and len(clicks) == 1
        # Held continuously must not repeat.
        assert det.observe(bytes(ps_touch), '系统截图', 'game.exe') is False
        # Release and re-press within 0.6 s cooldown -> debounced.
        det.observe(neutral, '系统截图', 'game.exe')
        clock[0] = 100.3
        assert det.observe(bytes(ps_touch), '系统截图', 'game.exe') is False
        # Release and re-press after cooldown -> triggers again.
        det.observe(neutral, 'Game Bar', 'game.exe')
        clock[0] = 101.0
        done.clear()
        assert det.observe(bytes(ps_touch), 'Game Bar', 'game.exe') is True
        assert done.wait(2.0) and calls[-1] == ('Game Bar', 'game.exe') and len(clicks) == 2
        # After reset(), an already-held PS press is ignored until released and re-pressed.
        det.reset()
        clock[0] = 105.0
        assert det.observe(bytes(ps_touch), '直接保存', 'game.exe') is False

    # 3) screenshots_dir resolves valid Path objects for default and Game Bar modes.
    assert 'Captures' in str(PS.screenshots_dir('Game Bar'))
    assert str(PS.screenshots_dir('系统截图'))

    # 4) Runner in 原生透传 intercepts PS button and triggers screenshot only when ps_screenshot=True.
    for enabled in (True, False):
        cfg = dict(app.DEFAULTS, mode='原生透传', capture='系统', speaker_mode='关闭', source_hint='loop',
                   ww_fx=False, ww_vision=False, record_native=False,
                   ps_screenshot=enabled, ps_screenshot_mode='Steam (F12)')
        runner = app.Runner(cfg, lambda _m: None)
        clock_r = [100.0]
        hid, engine, vpad, iso = Mock(), Mock(), Mock(), Mock()
        hid.firmware_info.return_value = None
        hid.read_error = None
        hid.l2 = hid.r2 = 0
        hid.last = (None, None)
        hid.reopen_count = 0
        hid.poll_input.return_value = (0.0, 0.0)
        hid.buttons.last_action = -100.0
        hid.buttons.drain.return_value = ()
        hid.buttons.drain_named.return_value = ()
        engine.process.side_effect = lambda l, r, _: (l, r, (0.0, 0.0))
        vpad.feedback.return_value = ((0, 0), False, None)
        vpad.wave.pull.return_value = (np.zeros(app.HOP, np.float32), np.zeros(app.HOP, np.float32))
        vpad.triggers.return_value = (None, None, 0)
        vpad.spk_peak = 0
        vpad.frames = {'in': 0, 1: 0, 3: 0}
        vpad.trigger_press_times = (None, None)
        forwarded = []
        vpad.forward.side_effect = lambda r: forwarded.append(r)

        def start_reader(cb, _log=None):
            cb(report())
            cb(bytes(ps_touch))

        hid.start_reader.side_effect = start_reader

        class FakeOut:
            dev = {'name': 'test pad'}
            failure = None
            xruns = 0
            overruns = 0
            _use_ring = True
            speaker_safety = SpeakerSafety()
            def buffered_s(self): return 0.030
            def feed(self, *a, **kw): pass
            def close(self): pass

        def get(timeout):
            clock_r[0] += 0.02
            runner.stop_ev.set()
            return np.zeros(2 * app.HOP, np.float32)

        shot_mock = Mock(return_value='ok')
        shot_done = threading.Event()
        def wait_shot(*a):
            res = shot_mock(*a)
            shot_done.set()
            return res

        src = {'name': 'loop', 'defaultSampleRate': app.RATE, 'maxInputChannels': 2}
        with TemporaryDirectory() as tmp, ExitStack() as ctx:
            for name, value in [('rescan', Mock()), ('foreground_window', lambda: 1), ('foreground_exe', lambda *_: ''),
                                ('HapticOut', Mock(return_value=FakeOut())), ('DualSenseHID', Mock(return_value=hid)),
                                ('VirtualDualSense', Mock(return_value=vpad)), ('Isolation', Mock(return_value=iso)),
                                ('pa_end', Mock()), ('HapticEngine', Mock(return_value=engine)), ('ROOT', pathlib.Path(tmp))]:
                ctx.enter_context(patch.object(app, name, value))
            ctx.enter_context(patch.object(PS, 'take_screenshot', side_effect=wait_shot))
            ctx.enter_context(patch.object(runner, '_open_loopback', return_value=(Mock(), src, Mock())))
            ctx.enter_context(patch.object(runner.q, 'get', side_effect=get))
            ctx.enter_context(patch.object(app.time, 'monotonic', side_effect=lambda: clock_r[0]))
            runner.run()
            assert not (pathlib.Path(tmp) / 'last-error.txt').exists()
        assert len(forwarded) == 2
        if enabled:
            assert shot_done.wait(2.0) and shot_mock.call_count == 1
            assert forwarded[1][10] == 0x06, hex(forwarded[1][10])
        else:
            time.sleep(0.05)
            assert shot_mock.call_count == 0
            assert forwarded[1][10] == 0x07, hex(forwarded[1][10])

    # 5) UI builds cleanly across both ps_screenshot=False and ps_screenshot=True without Tcl errors.
    import ui_scifi
    for on in (False, True):
        root = ui_scifi.run_ui(dict(app.DEFAULTS, ps_screenshot=on), ui_scifi.DemoRunner, lambda _c: None, lambda: '', None)
        root.update_idletasks()
        destroy_test_root(root)


def test_v2332_free_button_mapping_and_key_output():
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import pad_input as PI
    import ps5_haptics_app as app
    from speaker_safety import SpeakerSafety
    import ui_scifi

    neutral = report()

    # 1) Free single-key and many-to-one mapping: mute -> circle (OR with physical circle), R1 -> R2 (MAX trigger).
    bm = PI.ButtonMap({'mute': 'circle', 'R1': 'R2', 'L3': PI.NONE_TARGET})
    assert bm.uses_right_shoulder and not bm.has_key_targets
    r_mute = bytearray(neutral); r_mute[10] = 0x05   # PS (0x01) + mute (0x04)
    out = bm.apply(bytes(r_mute))
    assert (out[8] & 0x40) and (out[10] & 0x04) == 0 and (out[10] & 0x01) == 0x01   # PS untouched, mute unlatched -> circle pressed
    r_r1 = bytearray(neutral); r_r1[9] = 0x02          # physical R1
    out_r1 = bm.apply(bytes(r_r1))
    assert out_r1[6] == 255 and (out_r1[9] & 0x08) and not (out_r1[9] & 0x02)
    # Disabled L3 emits nothing.
    r_l3 = bytearray(neutral); r_l3[9] = 0x40
    assert (bm.apply(bytes(r_l3))[9] & 0x40) == 0

    # 2) Arbitrary 3-cycle without swap.
    cyc = PI.ButtonMap({'square': 'cross', 'cross': 'circle', 'circle': 'square'})
    assert (cyc.apply(report(face=0x18))[8] & 0xF0) == 0x20    # square -> cross
    assert (cyc.apply(report(face=0x28))[8] & 0xF0) == 0x40    # cross -> circle
    assert (cyc.apply(report(face=0x48))[8] & 0xF0) == 0x10    # circle -> square

    # 3) Keyboard / mouse targets, keysym parsing, and KeyOutput sync/release_all.
    assert PI.keysym_to_target('space') == 'key:SPACE'
    assert PI.keysym_to_target('Escape') == 'key:ESC'
    assert PI.keysym_to_target('Shift_L') == 'key:SHIFT'
    assert PI.keysym_to_target('a') == 'key:A'
    kbm = PI.ButtonMap({'mute': 'key:SPACE', 'touchpad': 'mouse:left', 'cross': 'key:SPACE'})
    assert kbm.has_key_targets
    r_k = bytearray(neutral); r_k[10] = 0x06   # touchpad + mute
    assert kbm.active_key_targets(bytes(r_k)) == {'key:SPACE', 'mouse:left'}
    # Masked out from virtual gamepad channels while preserving PS bit.
    assert (kbm.apply(bytes(r_k))[10] & 0x06) == 0

    sent_events = []
    ko = PI.KeyOutput(sender=lambda t, p: sent_events.append((t, p)))
    ko.sync({'key:SPACE'})
    ko.sync({'key:SPACE', 'mouse:left'})
    ko.sync({'mouse:left'})
    ko.close()
    assert ('key:SPACE', True) in sent_events and ('key:SPACE', False) in sent_events
    assert ('mouse:left', True) in sent_events and ('mouse:left', False) in sent_events

    # 4) Live hot-reload of button_map in Runner without restart, plus auto-release on stop.
    cfg = dict(app.DEFAULTS, mode='原生透传', capture='系统', speaker_mode='关闭', source_hint='loop',
               ww_fx=False, ww_vision=False, record_native=False,
               button_map={'mute': 'cross'})
    runner = app.Runner(cfg, lambda _m: None)
    clock_r = [100.0]
    hid, engine, vpad, iso = Mock(), Mock(), Mock(), Mock()
    hid.firmware_info.return_value = None
    hid.read_error = None
    hid.l2 = hid.r2 = 0
    hid.last = (None, None)
    hid.reopen_count = 0
    hid.poll_input.return_value = (0.0, 0.0)
    hid.buttons.last_action = -100.0
    hid.buttons.drain.return_value = ()
    hid.buttons.drain_named.return_value = ()
    engine.process.side_effect = lambda l, r, _: (l, r, (0.0, 0.0))
    vpad.feedback.return_value = ((0, 0), False, None)
    vpad.wave.pull.return_value = (np.zeros(app.HOP, np.float32), np.zeros(app.HOP, np.float32))
    vpad.triggers.return_value = (None, None, 0)
    vpad.spk_peak = 0
    vpad.frames = {'in': 0, 1: 0, 3: 0}
    vpad.trigger_press_times = (None, None)
    forwarded = []
    vpad.forward.side_effect = lambda r: forwarded.append(r)
    reader_cb = [None]
    hid.start_reader.side_effect = lambda cb, _l=None: reader_cb.__setitem__(0, cb)

    class FakeOut:
        dev = {'name': 'test pad'}
        failure = None
        xruns = 0
        overruns = 0
        _use_ring = True
        speaker_safety = SpeakerSafety()
        def buffered_s(self): return 0.030
        def feed(self, *a, **kw): pass
        def close(self): pass

    r_mute_only = bytearray(neutral); r_mute_only[10] = 0x04
    step = [0]
    def get(timeout):
        step[0] += 1
        clock_r[0] += 0.6
        if step[0] == 1:
            reader_cb[0](bytes(r_mute_only))            # initial: mute -> cross
            cfg['button_map'] = {'mute': 'circle'}      # live-update without restart
            runner.live_ver += 1
        elif step[0] == 2:
            reader_cb[0](bytes(r_mute_only))            # now: mute -> circle
        else:
            runner.stop_ev.set()
        return np.zeros(2 * app.HOP, np.float32)

    src = {'name': 'loop', 'defaultSampleRate': app.RATE, 'maxInputChannels': 2}
    with TemporaryDirectory() as tmp, ExitStack() as ctx:
        for name, value in [('rescan', Mock()), ('foreground_window', lambda: 1), ('foreground_exe', lambda *_: ''),
                            ('HapticOut', Mock(return_value=FakeOut())), ('DualSenseHID', Mock(return_value=hid)),
                            ('VirtualDualSense', Mock(return_value=vpad)), ('Isolation', Mock(return_value=iso)),
                            ('pa_end', Mock()), ('HapticEngine', Mock(return_value=engine)), ('ROOT', pathlib.Path(tmp))]:
            ctx.enter_context(patch.object(app, name, value))
        ctx.enter_context(patch.object(runner, '_open_loopback', return_value=(Mock(), src, Mock())))
        ctx.enter_context(patch.object(runner.q, 'get', side_effect=get))
        ctx.enter_context(patch.object(app.time, 'monotonic', side_effect=lambda: clock_r[0]))
        runner.run()
        assert not (pathlib.Path(tmp) / 'last-error.txt').exists()
    assert len(forwarded) == 2
    assert (forwarded[0][8] & 0xF0) == 0x20             # cross
    assert (forwarded[1][8] & 0xF0) == 0x40             # circle after live update

    # 5) Simultaneous combo outputs: pad combo, key combo, and mixed pad+key combo.
    combo_bm = PI.ButtonMap({'mute': 'combo:R1+triangle', 'touchpad': 'combo:key:CTRL+key:C', 'create': 'combo:L1+key:SPACE'})
    assert combo_bm.uses_right_shoulder and combo_bm.has_key_targets
    r_m = bytearray(neutral); r_m[10] = 0x04
    out_m = combo_bm.apply(bytes(r_m))
    assert (out_m[9] & 0x02) and (out_m[8] & 0x80) and (out_m[10] & 0x04) == 0
    r_tc = bytearray(neutral); r_tc[10] = 0x02; r_tc[9] = 0x10   # touchpad + create
    assert combo_bm.active_key_targets(bytes(r_tc)) == {'key:CTRL', 'key:C', 'key:SPACE'}
    out_tc = combo_bm.apply(bytes(r_tc))
    assert (out_tc[9] & 0x01) and (out_tc[9] & 0x10) == 0 and (out_tc[10] & 0x02) == 0

    # 6) Dual-button chord triggers suppress their constituent physical keys when both are held.
    chord_bm = PI.ButtonMap({'L1+circle': 'key:F12', 'L1+triangle': 'combo:R1+triangle'})
    assert chord_bm.has_key_targets and chord_bm.uses_right_shoulder
    r_l1_only = bytearray(neutral); r_l1_only[9] = 0x01
    assert (chord_bm.apply(bytes(r_l1_only))[9] & 0x01) and chord_bm.active_key_targets(bytes(r_l1_only)) == set()
    r_l1_circ = bytearray(neutral); r_l1_circ[9] = 0x01; r_l1_circ[8] = 0x48
    out_ch = chord_bm.apply(bytes(r_l1_circ))
    assert (out_ch[9] & 0x01) == 0 and (out_ch[8] & 0x40) == 0   # L1 & circle suppressed while F12 fires
    assert chord_bm.active_key_targets(bytes(r_l1_circ)) == {'key:F12'}

    # 7) Sequential / repeat MacroRunner tests (both pad and keyboard/mouse steps).
    macro_spec = PI.normalize_macro({
        'type': 'macro', 'name': '二连', 'repeat': False,
        'steps': [
            {'keys': ['R1', 'key:SPACE'], 'hold_ms': 30, 'wait_ms': 25},
            {'keys': ['triangle'], 'hold_ms': 30, 'wait_ms': 0},
        ],
    })
    assert macro_spec is not None
    m_bm = PI.ButtonMap({'mute': macro_spec})
    assert m_bm.has_macros and m_bm.has_key_targets
    assert m_bm.active_macro_triggers(bytes(r_m)) == {'mute': macro_spec}
    assert m_bm.apply(bytes(r_m))[10] & 0x04 == 0

    m_events = []
    mr = PI.MacroRunner(on_key_change=lambda: m_events.append((sorted(mr.active_pad_buttons()), sorted(mr.active_key_targets()))))
    mr.update({'mute': macro_spec})
    seen_pad = set(); seen_key = set()
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and (not {'R1', 'triangle'} <= seen_pad or 'key:SPACE' not in seen_key):
        seen_pad |= mr.active_pad_buttons()
        seen_key |= mr.active_key_targets()
        time.sleep(0.005)
    assert {'R1', 'triangle'} <= seen_pad and 'key:SPACE' in seen_key, (seen_pad, seen_key)
    # Wait for one-shot completion -> all released.
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and (mr.active_pad_buttons() or mr.active_key_targets()):
        time.sleep(0.01)
    assert mr.active_pad_buttons() == set() and mr.active_key_targets() == set()
    mr.close()

    # Repeat (Turbo) macro stops immediately on trigger release.
    turbo = PI.normalize_macro({'type': 'macro', 'name': '', 'repeat': True,
                                'steps': [{'keys': ['cross'], 'hold_ms': 25, 'wait_ms': 25}]})
    mr2 = PI.MacroRunner()
    mr2.update({'mute': turbo})
    time.sleep(0.06)
    mr2.update({})
    time.sleep(0.05)
    assert mr2.active_pad_buttons() == set()
    mr2.close()

    # 8) UI builds cleanly with combos, macros and chords, and switches through workbench views without error.
    root = ui_scifi.run_ui(
        dict(app.DEFAULTS, button_map={'mute': 'combo:R1+triangle', 'L3': 'none', 'R3': macro_spec, 'L1+circle': 'key:F12'}),
        ui_scifi.DemoRunner, lambda _c: None, lambda: '', None,
    )
    assert '按键映射' in root._pages
    root._show('按键映射')
    root.update_idletasks()
    destroy_test_root(root)


def test_v2333_speaker_edge_and_manual_gain():
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import ps5_haptics_app as app
    from ds_hid import PID_EDGE
    from speaker_safety import SpeakerSafety
    import ui_scifi

    # 1) Runner passes Edge PID flag to output safety, leaves hid.enable_speaker() hardware headroom defaults,
    # scales both game mix and native pad speaker strictly by manual speaker_gain (hot-reloaded),
    # and isolates system volume_comp (ep_gain) away from the speaker feed.
    logs = []
    cfg = dict(app.DEFAULTS, mode='原生透传', capture='系统', speaker_mode='全部游戏声',
               speaker_volume=0.5, speaker_gain=2.0, volume_comp=True, voice_gate=False,
               source_hint='loop', ww_fx=False, ww_vision=False, record_native=False)
    runner = app.Runner(cfg, logs.append)
    clock = [100.0]

    hid, engine, vpad, iso = Mock(), Mock(), Mock(), Mock()
    hid.pid = PID_EDGE
    hid.firmware_info.return_value = None
    hid.read_error = None
    hid.l2 = hid.r2 = 0
    hid.last = (None, None)
    hid.reopen_count = 0
    hid.poll_input.return_value = (0.0, 0.0)
    hid.buttons.last_action = -100.0
    hid.buttons.drain.return_value = ()
    hid.buttons.drain_named.return_value = ()
    engine.process.side_effect = lambda l, r, _: (l, r, (0.0, 0.0))
    vpad.feedback.return_value = ((0, 0), False, None)
    vpad.wave.pull.return_value = (np.zeros(app.HOP, np.float32), np.zeros(app.HOP, np.float32))
    vpad.triggers.return_value = (None, None, 0)
    vpad.spk_peak = 0
    vpad.frames = {'in': 0, 1: 0, 3: 0}
    vpad.trigger_press_times = (None, None)

    fed_spk_peaks = []
    fed_grip_peaks = []

    class FakeOut:
        dev = {'name': 'DualSense Edge Wireless Controller'}
        failure = None
        xruns = 0
        overruns = 0
        _use_ring = True
        edge = False
        speaker_safety = SpeakerSafety()
        def buffered_s(self): return 0.030
        def feed(self, left, right, speaker=None, headset=False, block=False, source=None):
            fed_grip_peaks.append(float(np.max(np.abs(left))))
            fed_spk_peaks.append(float(np.max(np.abs(speaker))) if speaker is not None else 0.0)
        def close(self): pass

    out_inst = FakeOut()
    fake_vol = Mock()
    def gain():
        # A second UI change lands after the poll selected its config.
        if runner.live_ver == 1:
            runner.base['speaker_gain'] = 1.0
            runner.live_ver += 1
        return 3.5
    fake_vol.gain.side_effect = gain

    t = np.arange(2 * app.HOP) / app.RATE
    tone = (0.05 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)
    stereo_tone = np.column_stack([tone, tone]).astype(np.float32).reshape(-1)
    blk_idx = [0]

    def get(timeout):
        clock[0] += 0.25
        blk_idx[0] += 1
        if blk_idx[0] == 5:
            runner.base['speaker_gain'] = 1.5
            runner.live_ver += 1
        if blk_idx[0] >= 12:
            runner.stop_ev.set()
        return stereo_tone

    src = {'name': 'loop', 'defaultSampleRate': app.RATE, 'maxInputChannels': 2}
    with TemporaryDirectory() as tmp, ExitStack() as ctx:
        ctx.enter_context(patch.dict(app.__dict__, {}))
        for name, value in [('rescan', Mock()), ('foreground_window', lambda: 1), ('foreground_exe', lambda *_: ''),
                            ('HapticOut', Mock(return_value=out_inst)), ('DualSenseHID', Mock(return_value=hid)),
                            ('VirtualDualSense', Mock(return_value=vpad)), ('Isolation', Mock(return_value=iso)),
                            ('pa_end', Mock()), ('HapticEngine', Mock(return_value=engine)), ('ROOT', pathlib.Path(tmp))]:
            ctx.enter_context(patch.object(app, name, value))
        ctx.enter_context(patch('audio_volume.VolumeMonitor', return_value=fake_vol))
        ctx.enter_context(patch.object(runner, '_open_loopback', return_value=(Mock(), src, Mock())))
        ctx.enter_context(patch.object(runner.q, 'get', side_effect=get))
        ctx.enter_context(patch.object(app.time, 'monotonic', side_effect=lambda: clock[0]))
        runner.run()
        assert not (pathlib.Path(tmp) / 'last-error.txt').exists(), logs

    assert out_inst.edge is True and out_inst.speaker_safety.edge is True
    assert hid.enable_speaker.call_count >= 1
    assert 'volume' not in hid.enable_speaker.call_args.kwargs
    # At volume=0.5, gain=2.0 -> speaker peak = 0.05 * 0.5 * 2.0 = 0.05 (unaffected by ep_gain=3.5!),
    # while grip peak IS scaled by ep_gain=3.5 -> 0.05 * 3.5 = 0.175.
    assert abs(fed_spk_peaks[1] - 0.05) < 0.005, fed_spk_peaks
    assert abs(fed_grip_peaks[1] - 0.175) < 0.01, fed_grip_peaks
    # Both snapshots must be applied, including the one published mid-poll.
    assert any(abs(v - 0.0375) < 0.004 for v in fed_spk_peaks), fed_spk_peaks
    # After hot reload to gain=1.0 -> speaker peak drops to 0.025.
    assert abs(fed_spk_peaks[-1] - 0.025) < 0.005, fed_spk_peaks

    # 2) Legacy config with speaker_eq='低音饱满' loads safely and UI shows manual gain slider instead of EQ.
    root = ui_scifi.run_ui(
        dict(app.DEFAULTS, speaker_eq='低音饱满', speaker_gain=1.5),
        ui_scifi.DemoRunner, lambda _c: None, lambda: '', None,
    )
    assert root._hooks['frames']['游戏'] is not None
    root._show('设置')
    root.update_idletasks()
    destroy_test_root(root)


def test_v2334_dualsense_edge_buttons_and_layout():
    import pad_input as PI
    import ps5_haptics_app as app
    from ds_hid import PID_DUALSENSE, PID_EDGE
    import ui_scifi

    neutral = bytearray(64)
    neutral[0], neutral[8] = 1, 8
    neutral[1:5] = bytes([128] * 4)

    def edge_report(mask10, r8=8, r9=0):
        b = bytearray(neutral)
        b[8] = r8
        b[9] = r9
        b[10] = mask10
        return bytes(b)

    # 1) pressed_sources detects all 4 DualSense Edge controls (byte 10 bits 0x10/0x20/0x40/0x80).
    bm_empty = PI.ButtonMap()
    assert bm_empty.pressed_sources(edge_report(0x10)) == {'fn_l'}
    assert bm_empty.pressed_sources(edge_report(0x20)) == {'fn_r'}
    assert bm_empty.pressed_sources(edge_report(0x40)) == {'back_l'}
    assert bm_empty.pressed_sources(edge_report(0x80)) == {'back_r'}
    assert bm_empty.pressed_sources(edge_report(0xF0)) == {'fn_l', 'fn_r', 'back_l', 'back_r'}

    # 2) Edge controls remap to pad button, simultaneous combo, keyboard/mouse, disabled, and preserve PS guide bit (0x01).
    macro_spec = {'type': 'macro', 'name': 'Edge连招', 'repeat': False,
                  'steps': [{'keys': ['R1', 'triangle'], 'hold_ms': 30, 'wait_ms': 10}]}
    bm = PI.ButtonMap({
        'back_l': 'cross',
        'back_r': 'combo:L1+circle',
        'fn_l': 'key:F12',
        'fn_r': 'none',
        'back_l+R1': 'mouse:left',
    })
    out_bl = bm.apply(edge_report(0x40 | 0x01))     # back_l + PS held
    assert out_bl[8] & 0x20                          # cross bit set
    assert out_bl[10] & 0x01                         # PS guide bit preserved
    assert (out_bl[10] & 0x40) == 0                  # remapped source back_l cleared from byte 10

    out_br = bm.apply(edge_report(0x80))             # back_r -> L1 + circle
    assert (out_br[9] & 0x01) and (out_br[8] & 0x40)
    assert (out_br[10] & 0x80) == 0

    out_fnl = bm.apply(edge_report(0x10))            # fn_l -> key:F12
    assert (out_fnl[10] & 0x10) == 0
    assert bm.active_key_targets(edge_report(0x10)) == {'key:F12'}

    out_fnr = bm.apply(edge_report(0x20))            # fn_r -> disabled
    assert (out_fnr[10] & 0x20) == 0

    # Chord back_l+R1 consumes both physical inputs cleanly.
    out_ch = bm.apply(edge_report(0x40, r9=0x02))
    assert (out_ch[8] & 0x20) == 0 and (out_ch[9] & 0x02) == 0 and (out_ch[10] & 0x40) == 0
    assert bm.active_key_targets(edge_report(0x40, r9=0x02)) == {'mouse:left'}

    # Macro on Edge back_r activates cleanly.
    bm_m = PI.ButtonMap({'back_r': macro_spec})
    assert list(bm_m.active_macro_triggers(edge_report(0x80))) == ['back_r']

    # 3) Layout resolution: auto-detect follows running PID / idle pad_state, manual overrides cleanly.
    assert ui_scifi.resolve_pad_layout('自动识别', pad_state='usb', running_pid=None) == 'standard'
    assert ui_scifi.resolve_pad_layout('自动识别', pad_state='edge', running_pid=None) == 'edge'
    assert ui_scifi.resolve_pad_layout('自动识别', pad_state='usb', running_pid=PID_EDGE) == 'edge'
    assert ui_scifi.resolve_pad_layout('自动识别', pad_state='edge', running_pid=PID_DUALSENSE) == 'standard'
    assert ui_scifi.resolve_pad_layout('PS5 精英', pad_state='usb', running_pid=PID_DUALSENSE) == 'edge'
    assert ui_scifi.resolve_pad_layout('PS5 标准', pad_state='edge', running_pid=PID_EDGE) == 'standard'

    # 4) UI switches smoothly between 18-control PS5 and 22-control Edge layouts and persists manual selection.
    saved = []
    root = ui_scifi.run_ui(
        dict(app.DEFAULTS, pad_layout='自动识别', button_map={'back_l': 'cross'}),
        ui_scifi.DemoRunner, lambda c: saved.append(dict(c)), lambda: '', None,
    )
    ms = root._hooks['map_state']
    root._show('按键映射')
    root.update_idletasks()
    assert ms['layout'] == 'standard' and len(ms['node_items']) == 18

    root._hooks['pad']['state'] = 'edge'
    ms['sync_layout']()
    root.update_idletasks()
    assert ms['layout'] == 'edge' and len(ms['node_items']) == 22

    # Switch back to standard via manual override & verify persistence callback stores pad_layout.
    for v_name in ('PS5 标准', 'PS5 精英'):
        root.children[next(iter(root.children))]  # ensure tk still alive
    root._hooks['map_state']
    root._hooks['pad_layout'].set('PS5 标准')
    root.update()
    assert ms['layout'] == 'standard' and len(ms['node_items']) == 18
    root._hooks['pad_layout'].set('PS5 精英')
    root.update()
    assert ms['layout'] == 'edge' and len(ms['node_items']) == 22
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline and not any(s.get('pad_layout') == 'PS5 精英' for s in saved):
        root.update()
        time.sleep(0.02)
    assert any(s.get('pad_layout') == 'PS5 精英' for s in saved), saved
    destroy_test_root(root)


def test_v2335_regressions():
    import threading
    from unittest.mock import patch
    import numpy as np
    import ds_audio
    import pad_input as PI
    import ps5_haptics_app as app
    from ds_hid import PID_DUALSENSE, PID_EDGE, effect_feedback, speaker_hw_defaults
    from speaker_safety import SpeakerSafety
    import i18n
    import ui_scifi

    neutral = bytearray(64)
    neutral[0], neutral[8] = 1, 8
    neutral[1:5] = bytes([128] * 4)

    def make_report(r5=0, r6=0, r8=8, r9=0, r10=0):
        b = bytearray(neutral)
        b[5], b[6], b[8], b[9], b[10] = r5, r6, r8, r9, r10
        return bytes(b)

    # 1) Regression guard: binding a macro dict on ANY button/trigger/Edge key or chord must never raise
    # "unhashable type: 'dict'" in apply(), trigger_effects(), active_key_targets(), or UI sync.
    macro_save = {'type': 'macro', 'name': '快速保存', 'repeat': False,
                  'steps': [{'keys': ['key:F5'], 'hold_ms': 40, 'wait_ms': 10}]}
    macro_combo = {'type': 'macro', 'name': 'TurboX', 'repeat': True,
                   'steps': [{'keys': ['cross'], 'hold_ms': 25, 'wait_ms': 25}]}
    bm = PI.ButtonMap({
        'fn_l': macro_save,
        'back_r': macro_combo,
        'R1': macro_save,
        'L2': macro_save,
        'R2': macro_combo,
        'back_l+R1': macro_save,
    })
    rep_idle = make_report()
    assert bm.apply(rep_idle) == rep_idle[:10] + bm.apply(rep_idle)[10:]  # unpressed never crashes
    assert bm.trigger_effects(effect_feedback(5), effect_feedback(6), off=None) == (None, None)
    assert bm.active_key_targets(rep_idle) == set()
    assert bm.active_macro_triggers(rep_idle) == {}

    rep_fnl = make_report(r10=0x10)
    out_fnl = bm.apply(rep_fnl)
    assert (out_fnl[10] & 0x10) == 0
    assert bm.active_macro_triggers(rep_fnl) == {'fn_l': macro_save}

    rep_l2 = make_report(r5=255, r9=0x04)
    out_l2 = bm.apply(rep_l2)
    assert out_l2[5] == 0 and (out_l2[9] & 0x04) == 0
    assert bm.active_macro_triggers(rep_l2) == {'L2': macro_save}

    rep_chord = make_report(r9=0x02, r10=0x40)
    out_chord = bm.apply(rep_chord)
    assert (out_chord[9] & 0x02) == 0 and (out_chord[10] & 0x40) == 0
    assert bm.active_macro_triggers(rep_chord) == {'back_l+R1': macro_save}

    # 2) Regression guard: speaker hardware defaults & manual gain range/default (up to 8.0x).
    assert speaker_hw_defaults(PID_DUALSENSE) == (0x64, 4)
    assert speaker_hw_defaults(PID_EDGE) == (0x64, 3)
    assert SpeakerSafety(edge=False).ceiling == 0.76
    assert SpeakerSafety(edge=True).ceiling == 0.68
    assert SpeakerSafety(headset=True).ceiling == 0.95
    assert app.DEFAULTS['speaker_gain'] == 1.5

    # Check UI builds cleanly across all 4 languages with macro bound on fn_l and speaker_gain=8.0.
    orig_lang = i18n.LANG
    try:
        for lang in ('zh', 'en', 'ja', 'ko'):
            i18n.set_lang(lang)
            root = ui_scifi.run_ui(
                dict(app.DEFAULTS, pad_layout='PS5 精英', speaker_gain=8.0, button_map={'fn_l': macro_save}),
                ui_scifi.DemoRunner, lambda _c: None, lambda: '', None,
            )
            root._show('设置')
            root._show('按键映射')
            root._hooks['map_state']['sync_editor']('fn_l')
            root._hooks['map_state']['refresh_ui']()
            root.update_idletasks()
            destroy_test_root(root)
    finally:
        i18n.set_lang(orig_lang)

    # 3) Regression guard: find_dualsense_output excludes virtual USBIP endpoints and picks physical/Edge.
    class FakePA:
        def __init__(self, devs):
            self._devs = devs
        def get_host_api_info_by_type(self, _t):
            return {'index': 1}
        def get_device_count(self):
            return len(self._devs)
        def get_device_info_by_index(self, i):
            return self._devs[i]

    fake_devs = [
        {'index': 0, 'hostApi': 1, 'isLoopbackDevice': False, 'maxOutputChannels': 4, 'name': '扬声器 (9- DualSense Wireless Controller)'},
        {'index': 1, 'hostApi': 1, 'isLoopbackDevice': False, 'maxOutputChannels': 4, 'name': '扬声器 (15- DualSense Wireless Controller)'},
        {'index': 2, 'hostApi': 1, 'isLoopbackDevice': False, 'maxOutputChannels': 4, 'name': '扬声器 (16- DualSense Edge Wireless Controller)'},
    ]
    fake_flags = {
        '扬声器 (9- DualSense Wireless Controller)': (True, False),
        '扬声器 (15- DualSense Wireless Controller)': (False, False),
        '扬声器 (16- DualSense Edge Wireless Controller)': (False, True),
    }
    with patch.object(ds_audio, '_dualsense_endpoint_flags', return_value=fake_flags):
        picked_std = ds_audio.find_dualsense_output(FakePA(fake_devs), prefer_edge=False)
        assert picked_std['name'] == '扬声器 (15- DualSense Wireless Controller)', picked_std
        picked_edge = ds_audio.find_dualsense_output(FakePA(fake_devs), prefer_edge=True)
        assert picked_edge['name'] == '扬声器 (16- DualSense Edge Wireless Controller)', picked_edge
        # If ONLY virtual endpoints exist, find_dualsense_output returns None rather than binding virtual sink!
        assert ds_audio.find_dualsense_output(FakePA([fake_devs[0]])) is None

    # 4) Regression guard: HapticOut primes within 2 * HOP (960 frames) so short grip bursts are not dropped.
    out = ds_audio.HapticOut.__new__(ds_audio.HapticOut)
    out.lock = threading.Lock(); out.xruns = 0; out.overruns = 0; out.failure = None
    out.stream = None; out._use_ring = True; out.edge = False
    out.speaker_safety = SpeakerSafety()
    out._buf = np.zeros((ds_audio.HapticOut.RING_CAPACITY, 4), np.float32)
    out._rpos = out._wpos = out._count = 0; out._primed = False; out._last_spk = 0.0
    out._last_cb = time.monotonic()
    t = np.arange(480) / 48000.0
    wl = (0.8 * np.sin(2 * np.pi * 80 * t)).astype(np.float32)
    wr = (0.7 * np.sin(2 * np.pi * 100 * t)).astype(np.float32)
    out.feed(wl, wr)
    out.feed(wl, wr)
    pulled = out._pull_frames(480)
    assert out._primed is True
    assert float(np.max(np.abs(pulled[:, 2]))) > 0.7
    assert float(np.max(np.abs(pulled[:, 3]))) > 0.6


def test_v2336_github_issue_fixes():
    import pathlib
    from tempfile import TemporaryDirectory
    from unittest.mock import Mock, patch
    import numpy as np
    import ds_audio
    import ds_hid
    from pad_speaker import PadSpeakerTap
    import ps5_haptics_app as app
    from takeover import Isolation, IsolationUnavailable
    import xds

    # 1) Issue #12 & #1: exclude virtual HID paths and survive >2.4s USB re-enumeration on a new path.
    with patch.object(ds_hid, 'is_virtual_hid', side_effect=lambda p: p == b'virtual'):
        assert ds_hid._rank({'product_id': ds_hid.PID_DUALSENSE, 'path': b'virtual', 'usage_page': 1, 'usage': 5, 'interface_number': 3}) is None
        assert ds_hid._rank({'product_id': ds_hid.PID_DUALSENSE, 'path': b'physical', 'usage_page': 1, 'usage': 5, 'interface_number': 3}) == 0

    opened = []
    class _FakeHidDev:
        def __init__(self):
            self.p = None
            self.calls = 0
        def open_path(self, p):
            opened.append(p)
            # Fail until attempt 14, then only accept the newly re-enumerated path 'phys_new'.
            if len(opened) < 15 or p != b'phys_new':
                raise OSError('device re-enumerating')
            self.p = p
        def set_nonblocking(self, _): pass
        def get_serial_number_string(self): return 'pad-a'
        def read(self, *_a): return ds_hid.NEUTRAL_INPUT
        def close(self): pass

    h = ds_hid.DualSenseHID.__new__(ds_hid.DualSenseHID)
    h.identity = 'pad-a'; h.on_path_change = Mock()
    h.dev = _FakeHidDev(); h.path = b'phys_old'; h.pid = ds_hid.PID_DUALSENSE
    h.lock = threading.Lock(); h.reader_stop = threading.Event()
    h.last = ('x', 'y'); h.last_write = 1.0; h.reopen_count = 0
    with patch.object(h.reader_stop, 'wait', return_value=False), \
            patch.object(ds_hid.hid, 'enumerate', return_value=[dict(path=b'phys_new', product_id=h.pid)]), \
            patch.object(ds_hid.hid, 'device', side_effect=_FakeHidDev):
        assert h._reopen_reader() is True
    h.on_path_change.assert_called_once_with(b'phys_new')
    assert h.path == b'phys_new' and h.reopen_count == 1 and h.last == (None, None)

    # 2) Issue #9 & #7: clean up orphan VIIPERHost processes and kill process tree on slow shutdown.
    logs = []
    import psutil
    exe = str(pathlib.Path(__file__).parent / 'bin' / 'VIIPERHost.exe')
    orphan, active, unknown = Mock(), Mock(), Mock()
    for pid, proc in enumerate((orphan, active, unknown), 100):
        proc.info = {'name': 'VIIPERHost.exe'}
        proc.exe.return_value = exe
        proc.ppid.return_value = pid
        proc.cmdline.return_value = [exe, str(pid)]
    worker, unrelated = Mock(), Mock()
    worker.exe.return_value = exe
    unrelated.exe.return_value = str(pathlib.Path(exe).with_name('other.exe'))
    orphan.children.return_value = [worker, unrelated]
    unknown.exe.side_effect = psutil.AccessDenied()
    with patch('psutil.process_iter', return_value=[orphan, active, unknown]), \
            patch('psutil.pid_exists', side_effect=lambda pid: pid != 100), \
            patch.object(xds, 'host_command', return_value=[exe]), \
            patch.object(xds.subprocess, 'run') as mock_run, patch.object(xds.time, 'sleep'):
        assert xds._cleanup_orphan_hosts(logs.append)
        mock_run.assert_not_called()
        orphan.kill.assert_called_once()
        worker.kill.assert_called_once()
        orphan.wait.assert_called_once()
        worker.wait.assert_called_once()
        unrelated.kill.assert_not_called()
        active.kill.assert_not_called()
        unknown.kill.assert_not_called()

    vp = xds.VirtualDualSense(logs.append)
    fake_sock = Mock()
    fake_proc = Mock(); fake_proc.pid = 42424; fake_proc.wait.side_effect = [TimeoutError('hung'), 0]
    vp.sock = fake_sock; vp.proc = fake_proc
    with patch.object(xds, '_kill_process_tree') as mock_kill_tree:
        vp.close()
    fake_sock.shutdown.assert_called_once()
    fake_sock.close.assert_called_once()
    mock_kill_tree.assert_called_once_with(42424)
    fake_proc.kill.assert_called_once()
    assert fake_proc.wait.call_count == 2

    # 3) Issue #11: smooth fade-out on partial PadSpeakerTap underrun & fade-in after backlog trim; HapticOut MAX_FRAMES=6720.
    assert ds_audio.HapticOut.MAX_FRAMES == 6720
    tap = PadSpeakerTap('real', lambda _m: None, threading.Event())
    with tap.lock:
        for _ in range(4):
            tap.buf.append(np.full(480, 0.5, np.float32))
        tap.n = 1920
    _ = tap.pull(480); _ = tap.pull(480); _ = tap.pull(480)
    with tap.lock:
        tap.buf.clear()
        tap.buf.append(np.full(200, 0.5, np.float32))
        tap.n = 200
    tail = tap.pull(480)
    assert tap.underruns == 1 and not tap.primed
    assert abs(float(tail[0]) - 0.5) < 1e-6 and abs(float(tail[199])) < 0.02 and float(np.max(np.abs(tail[200:]))) == 0.0
    # Trim sets _need_fade so the resumed pull ramps cleanly from 0.
    with tap.lock:
        tap.buf.clear(); tap.n = 0
        for _ in range(15):
            tap.buf.append(np.full(480, 0.4, np.float32))
        tap.n = 15 * 480
        tap.primed = True
    trimmed_out = tap.pull(480)
    assert float(trimmed_out[0]) == 0.0 and float(trimmed_out[-1]) > 0.35

    # 4) Issue #5: invalid default audio device (-1) gives clear LookupError, 0-ch loopbacks skipped.
    fake_pa = Mock()
    fake_pa.get_host_api_info_by_type.return_value = {'defaultOutputDevice': -1}
    r_inv = app.Runner(dict(app.DEFAULTS), logs.append)
    with patch.object(app, 'pa_new', return_value=fake_pa), patch.object(app, 'pa_end') as mock_end:
        try:
            r_inv._open_loopback()
            raise AssertionError('expected LookupError')
        except LookupError:
            pass
    mock_end.assert_called_once_with(fake_pa)

    fake_pa2 = Mock()
    fake_pa2.get_host_api_info_by_type.return_value = {'defaultOutputDevice': 0}
    fake_pa2.get_device_info_by_index.return_value = {'name': 'Main'}
    fake_pa2.get_loopback_device_info_generator.return_value = [{'name': 'Main [Loopback]', 'maxInputChannels': 0}]
    with patch.object(app, 'pa_new', return_value=fake_pa2), patch.object(app, 'pa_end'):
        try:
            r_inv._open_loopback()
            raise AssertionError('expected LookupError for 0-ch loopback')
        except LookupError:
            pass

    # 超时可能发生在隐藏已经生效之后，恢复成功前保留回执。
    with TemporaryDirectory() as tmp:
        iso = Isolation(logs.append)
        iso.path = pathlib.Path(tmp) / 'isolation-restore.json'
        with patch.object(iso, 'cli', pathlib.Path(__file__)), \
                patch.object(iso, 'hh', side_effect=['--cloak-off', TimeoutError('HidHide timeout')]):
            try:
                iso.open(r'\\?\hid#vid_054c&pid_0ce6&mi_03#8&3af10df2&0&0000#{4d1e55b2-f16f-11cf-88cb-001111000030}')
                raise AssertionError('expected IsolationUnavailable')
            except IsolationUnavailable:
                pass
        assert iso.path.exists() and iso.receipt['devices']
        hidden = set(iso.receipt['devices'])
        def restore(*args):
            if '--dev-list' in args:
                return '--cloak-off --inv-off'
            assert '--cloak-off' in args
            for i, arg in enumerate(args):
                if arg == '--dev-unhide':
                    hidden.remove(args[i+1])
        with patch.object(iso, 'hh', side_effect=restore):
            iso.close()
        assert not hidden and not iso.path.exists() and iso.receipt is None


def test_trigger_short_write():
    from ds_hid import effect_off
    h = DualSenseHID.__new__(DualSenseHID)
    h.lock = threading.Lock()
    h.recovering = threading.Event()
    h.last = (None, None)
    h.last_write = 0.0
    h.reader = object()
    h.dev = FakeDev()
    off = effect_off()
    for count in (None, -1, 0, 12):
        h.dev.write = lambda report: count
        assert not h.set_triggers(off, off)
        assert h.last == (None, None) and h.last_write == 0
    h.dev.write = len
    assert h.set_triggers(off, off)
    assert not h.set_triggers(off, off)


def test_v240_vision_contract():
    import ast
    from unittest.mock import Mock, patch
    import about
    import i18n
    import ps5_haptics_app as app
    import selfcheck
    import ui_scifi as ui

    assert about.VERSION == '2.7.0'
    defaults = dict(ww_capture_backend='auto', ww_hdr_mode='auto', ww_hdr_ui_nits=0,
                    ww_window_guard=True, ww_menu_guard=True, ww_renodx_auto=True,
                    ww_hdr_drop_recovery=True, ww_concerto_fx=True, ww_boss_fx=True,
                    ww_combat_detection=True, ww_freeze_compensation=True, ww_lightbar_hint=True,
                    speaker_suppress_music=False, input_edge_trace=False)
    assert len(defaults) == 14
    for key, value in defaults.items():
        assert app.DEFAULTS[key] == value and type(app.DEFAULTS[key]) == type(value)
        assert key in selfcheck.CFG_KEYS
    assert set(defaults) == set(ui.VISION_SWITCHES) | set(ui.VISION_CHOICES) | {'ww_hdr_ui_nits'}
    status = dict(backend='wgc', bound=True, scene='COMBAT', hdr=True, nits=98,
                  recovery98=True, renodx=True, degraded_reason='test', boss=True)
    trace = Mock()
    trace.format_summary.return_value = 'edge-test'
    stats = dict(ww=({}, 3, '', status), input_trace=trace, asb_version=13)
    with patch.object(selfcheck, '_try', return_value=None):
        _, report = selfcheck.collect(defaults, stats)
    assert all(f'{k}={v}' in report for k, v in defaults.items())
    assert all(s in report for s in ['wgc', 'HDR=True', '98 nits', 'RenoDX=True', '窗口绑定=True',
                                     'ASB 版本=13', 'edge-test'])
    original = i18n.LANG
    try:
        for lang, col in (('zh', 0), ('zh-TW', 4), ('en', 1), ('ja', 2), ('ko', 3)):
            i18n.set_lang(lang)
            assert lang == i18n.LANG and lang in dict(i18n.LANGS)
            for row in i18n.VISION_TEXT:
                assert row[col].strip() and i18n.tr(row[0]) == row[col], (lang, row)
            assert '98 nits' in ui.vision_status(stats['ww'])
        i18n.set_lang('zh-TW')
        with patch.object(threading.Thread, 'start'):
            saved = []
            root = ui.run_ui(dict(app.DEFAULTS, ww_capture_backend='wgc', ww_hdr_ui_nits=203),
                             ui.DemoRunner, lambda cfg: saved.append(dict(cfg)), lambda: '')
            try:
                root._detail('鸣潮')
                root.update_idletasks()
                variables = ui.vision_vars(defaults)
                assert {k: v.get() for k, v in variables.items()} == defaults
                bad_vars = ui.vision_vars({'ww_window_guard': 'abc', 'ww_concerto_fx': 'bad'})
                assert bad_vars['ww_window_guard'].get() is True
                assert bad_vars['ww_concerto_fx'].get() is True
                assert ui.vision_status(({}, 0, '', {'bound': True}))

                def descendants(widget):
                    for child in widget.winfo_children():
                        yield child
                        yield from descendants(child)

                widgets = list(descendants(root))
                pending = []
                with patch.object(root, 'after', side_effect=lambda ms, fn: pending.append(fn)):
                    for key, label in ui.VISION_SWITCHES.items():
                        toggle = next(w for w in widgets if isinstance(w, ui.Toggle)
                                      and w.l1.cget('text') == i18n.tr(label))
                        toggle.var.set(not defaults[key])
                    for key, (_, choices) in ui.VISION_CHOICES.items():
                        seg = next(w for w in widgets if isinstance(w, ui.Segmented)
                                   and w.opts == list(choices.values()))
                        if key == 'ww_capture_backend':
                            assert seg.var.get() == 'WGC'
                        seg.var.set(choices['dxgi' if key == 'ww_capture_backend' else 'fp16'])
                    slider = next(w for w in widgets if isinstance(w, ui.Slider) and w.label == '界面亮度')
                    assert slider.var.get() == 203
                    slider.var.set(360)
                pending[-1]()
                assert saved[-1]['ww_capture_backend'] == 'dxgi' and saved[-1]['ww_hdr_mode'] == 'fp16'
                assert saved[-1]['ww_hdr_ui_nits'] == 360
                assert all(saved[-1][k] != defaults[k] for k in ui.VISION_SWITCHES)
            finally:
                destroy_test_root(root)
    finally:
        i18n.set_lang(original)
    # L2: 切回 zh / zh-TW 时必须清空 _exact/_templates/_gloss，无英文残留。
    i18n.set_lang('en')
    assert i18n._templates and i18n._gloss
    i18n.set_lang('zh-TW')
    assert not i18n._templates and not i18n._gloss
    i18n.set_lang('zh')
    assert not i18n._exact and not i18n._templates and not i18n._gloss
    i18n.set_lang(original)

    directory = pathlib.Path(__file__).parent
    # M4: _open_vision 调用处必须传入实时 self.cfg 而非静态 self.start_cfg。
    app_tree = ast.parse((directory / 'ps5_haptics_app.py').read_text('utf-8-sig'))
    vision_calls = [n for n in ast.walk(app_tree)
                    if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                    and n.func.attr == '_open_vision']
    assert len(vision_calls) == 1
    cfg_kw = next(kw for kw in vision_calls[0].keywords if kw.arg == 'cfg')
    assert isinstance(cfg_kw.value, ast.Attribute) and cfg_kw.value.attr == 'cfg'
    spec = ast.parse((directory / 'PS5Haptics.spec').read_text('utf8'))
    hidden = {n.value for n in ast.walk(spec) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
    assert {'input_trace', 'ww_geometry', 'ww_hdr', 'ww_scene', 'ww_capture', 'ww_detectors',
            'ww_window', 'ww_wgc', 'ww_ocr', 'ww_vision', 'ww_skill_visual'} <= hidden
    forbidden = {'SendInput', 'keybd_event', 'mouse_event', 'SendMessageW', 'PostMessageW',
                 'ReadProcessMemory', 'WriteProcessMemory', 'send_input', 'send_report',
                 'press_button', 'release_button', 'set_button', 'set_key', 'keyDown', 'keyUp'}
    for path in directory.glob('ww_*.py'):
        tree = ast.parse(path.read_text('utf-8-sig'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, 'attr', getattr(node.func, 'id', ''))
                assert name not in forbidden, (path.name, name)
            if isinstance(node, ast.Attribute):
                assert node.attr != 'gate', path.name


def test_v250_i18n_and_mech_contract():
    import ctypes
    import re
    from unittest.mock import patch
    import i18n
    from event_fx import EventFX, LightHint
    from ww_rules import MECH_RULE_NAMES, HINT_RULES, hint_enabled
    import ps5_haptics_app as app

    # 显式硬编码断言繁中正字修正，绝不用 _traditional() 自测。
    original = i18n.LANG
    try:
        assert i18n._traditional('战斗') == '戰鬥'
        assert i18n._traditional('游戏') == '遊戲'
        i18n.set_lang('zh-TW')
        assert i18n.tr('战斗') == '戰鬥'
        assert i18n.tr('进入 Boss 战') == '進入 Boss 戰'
        # 港台澳繁中与新加坡/大陆简中系统语言码识别。
        for lid, expected in ((0x0404, 'zh-TW'), (0x0C04, 'zh-TW'), (0x1404, 'zh-TW'),
                              (0x0804, 'zh'), (0x1004, 'zh'), (0x0411, 'ja'), (0x0412, 'ko'), (0x0409, 'en')):
            with patch.object(ctypes.windll.kernel32, 'GetUserDefaultUILanguage', return_value=lid):
                assert i18n.system_lang() == expected, (hex(lid), expected)
        # 5 国语言扬声器动态状态无中英混拼。
        cjk = re.compile(r'[\u4e00-\u9fff]')
        for lang in ('zh', 'zh-TW', 'en', 'ja', 'ko'):
            i18n.set_lang(lang)
            spk_label = i18n.tr('游戏未使用手柄扬声器，已切换全部游戏声')
            rendered = i18n.tr(f"{spk_label}  ·  电平 {'▮' * 4:<12} 0.35  ·  延迟 12 ms  ·  断流 0")
            assert 'Game没用' not in rendered
            if lang == 'en':
                assert not cjk.search(rendered), rendered
            elif lang == 'zh-TW':
                assert '戰鬥' == i18n.tr('战斗')
                assert '遊戲未使用控制器喇叭' in rendered
    finally:
        i18n.set_lang(original)
    # 隧铠事件规则与灯条色。
    assert set(MECH_RULE_NAMES) <= set(HINT_RULES)
    for k in ('mech_enter', 'mech_flight', 'mech_overclock'):
        assert k in LightHint.COLORS
    fx_on = EventFX(dict(app.DEFAULTS, ww_mech_fx=True))
    fx_off = EventFX(dict(app.DEFAULTS, ww_mech_fx=False))
    assert hint_enabled(dict(ww_mech_fx=True), 'mech_enter')
    assert not hint_enabled(dict(ww_mech_fx=False), 'mech_enter')
    assert fx_on.feed('ww', 'mech_enter', 'ground') == 'mech_enter'
    assert fx_off.feed('ww', 'mech_enter', 'ground') is None


if __name__ == '__main__':
    test_v250_i18n_and_mech_contract()
    test_v240_vision_contract()
    test_trigger_short_write()
    test_silent_source_releases_audio_triggers(retry_release=True)
    test_silent_source_releases_audio_triggers(reconnect=True)
    test_scene_suppression()
    test_proc_loopback_multi_pid_and_stickiness()
    test_proc_hot_reattach_and_stick_coalescing()
    test_v2328_fixes()
    test_v2329_trigger_fixes()
    test_v2330_speaker_stability()
    test_v2331_ps_screenshot()
    test_v2332_free_button_mapping_and_key_output()
    test_v2333_speaker_edge_and_manual_gain()
    test_v2334_dualsense_edge_buttons_and_layout()
    test_v2335_regressions()
    test_v2336_github_issue_fixes()
    test_button_map()
    test_game_music_gate()
    test_silent_source_releases_audio_triggers()
    test_audio_reset_and_failed_start_cleanup()
    test_speaker_route_recovers_after_native_audio_goes_quiet()
    test_game_capture_never_falls_back_to_system_mix()
    test_game_process_sticks_across_alt_tab_and_tracks_new_game()
    test_hid_reader_reconnects_same_path_and_releases_input()
    test_hidhide_uses_opened_pad_before_broad_discovery()
    test_equal_peak_wave_changes()
    test_native_motor_mode_switch()
    test_hidhide_output(); test_instance_path(); test_mapping(); test_battery(); test_controls(); test_input_filter(); test_pad_commands(); test_volume(); test_game_caps(); test_edge_is_found(); test_tap_buffer(); test_fuse_modes(); test_presets(); test_next_step(); test_voice_gate(); test_fine_profile(); test_hidhide_inverse(); test_receiver_paths(); test_trigger_presets(); test_selfcheck_report(); test_game_profiles(); test_steam_app_for(); test_notes_url(); test_deps_checks(); test_stuck_guard()
    print('offline tests ok')
    if '--live' in sys.argv:
        test_live()
        print('live test ok')

