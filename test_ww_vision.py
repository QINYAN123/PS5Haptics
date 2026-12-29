"""Wuthering Waves skill-state reader tests with synthetic skill-bar frames (SDR and HDR-like)."""
import unittest
from unittest.mock import Mock, patch

import numpy as np
from ww_vision import WWVision, ROIS, REF_W, REF_H
from event_fx import EventFX, DEFAULT_CONFIG
from ww_rules import STATE_TRIGGERS


class FakeCam:
    width, height = REF_W, REF_H


def make_frame(v, bright, scale=1.0, gamma=1.0):
    """v: WWVision (for boxes); bright: {skill: True(ready) | False(cooldown) | None(HUD hidden)}."""
    x0, y0, x1, y1 = v.region
    f = np.full((y1 - y0, x1 - x0, 4), 20, np.uint8)
    rng = np.random.default_rng(len(str(bright)))
    for k, (x, y, w, h) in v.boxes.items():
        st = bright[k]
        if st is None:
            base = 25
        else:
            base = 170 if st else 60
        icon = np.clip(base + rng.normal(0, 12, (h, w, 3)), 0, 255)
        if st is False:                                   # white countdown digits on a dim icon
            icon[h // 3: h // 3 + 12, w // 3: w // 3 + 30] = 255
        icon = np.clip(255 * (icon / 255) ** gamma * scale, 0, 255)
        f[y:y + h, x:x + w, :3] = icon.astype(np.uint8)
    return f


def run_case(scale=1.0, gamma=1.0):
    press = {'l2': 0.0, 'r2': 0.0}
    v = WWVision(lambda: (press['l2'], press['r2']), camera=FakeCam(), ocr=False); v._setup()
    t = [0.0]

    def feed(state, n=10):
        for _ in range(n):
            t[0] += 0.05; v.step(make_frame(v, state, scale, gamma), t[0])

    ready = {'resonance': True, 'echo': True, 'liberation': True}
    feed(ready)
    feed({'resonance': True, 'echo': True, 'liberation': False})      # learn the dim level (no press: no cue)
    feed(ready)
    ev = v.poll()
    assert ('ww', 'liberation', 'ready') in ev, ev                       # cooldown over: ready cue
    press['r2'] = 1.0; feed(ready, 2); press['r2'] = 0.0
    feed({'resonance': True, 'echo': True, 'liberation': False})
    ev = v.poll()
    assert ('ww', 'liberation', 'cast') in ev, ev                        # pressed R2, icon dimmed: cast
    feed({'resonance': None, 'echo': None, 'liberation': None})           # HUD hidden (menu/cutscene)
    feed({'resonance': True, 'echo': True, 'liberation': True})          # HUD back
    ev = v.poll()
    assert not any(e[2] == 'cast' for e in ev), ev
    assert not any(e[2] == 'ready' and e[1] != 'liberation' for e in ev), ev   # no burst of ready cues
    press['l2'] = 1.0; feed(ready, 2); press['l2'] = 0.0
    feed({'resonance': True, 'echo': False, 'liberation': True})
    feed({'resonance': True, 'echo': True, 'liberation': True})
    press['l2'] = 1.0; feed(ready, 2); press['l2'] = 0.0
    feed({'resonance': True, 'echo': False, 'liberation': True})
    ev = v.poll()
    assert ('ww', 'echo', 'cast') in ev, ev
    return v


def test_sdr():
    run_case()


def test_hdr_like():
    # HDR / RenoDX tone mapping: brighter overall, different curve - relative judgement still works
    run_case(scale=1.5, gamma=0.7)
    run_case(scale=0.8, gamma=1.4)


def test_rules_and_state_triggers():
    from ds_hid import effect_weapon
    assert STATE_TRIGGERS['L'] == ('echo', effect_weapon(2, 5, 5), 145)
    assert STATE_TRIGGERS['R'] == ('liberation', effect_weapon(3, 6, 7), 170)
    cfg = dict(DEFAULT_CONFIG); cfg['log_dir'] = '.'
    fx = EventFX(cfg)
    assert fx.feed('ww', 'liberation', 'cast') == '大招释放'
    l, r = fx.triggers()
    assert r is not None and r[0] == 0x26                                # cast kick on R2
    skill, eff, gate = STATE_TRIGGERS['R']
    fx.set_state_trigger('R', eff)
    for _ in range(100):
        fx.render(240)                                                   # let the kick expire
    assert fx.triggers()[1][0] == 0x25                                   # back to the loaded 'gun' R2
    assert fx.feed('ww', 'echo', 'cast') == '声骸释放'
    assert fx.triggers()[0][0] == 0x26


def test_forte_release_and_speaker():
    from ww_vision import ForteState
    fs = ForteState(); t = 0.0; ev = []
    for frac in [0.0] * 5 + [0.1] * 10 + [0.0] * 3:
        t += 0.05; e = fs.update(frac, t)
        if e: ev.append(e)
    assert ev == ['release'], ev
    fs = ForteState(); ev = []
    for frac in [0.0, 0.1, 0.0, 0.1, 0.0]:                     # flicker: not a release
        t += 0.05; e = fs.update(frac, t)
        if e: ev.append(e)
    assert ev == [], ev
    cfg = dict(DEFAULT_CONFIG); cfg['log_dir'] = '.'
    fx = EventFX(cfg)
    assert fx.feed('ww', 'forte', 'release') == '共鸣回路释放'
    assert not fx.speaker_on()               # 鸣潮: grips only, the speaker is not event-driven any more


def test_click_gate():
    from xds import VirtualDualSense
    v = VirtualDualSense()
    v.gate['R'] = 170
    rep = bytearray(64); rep[0] = 1; rep[9] = 0x08
    seen = []
    for raw in (40, 120, 165, 175, 200, 150, 120, 60):
        rep[6] = raw; rep[9] = 0x08 if raw > 20 else 0
        out = v._apply_gate(bytes(rep))
        seen.append((out[6], bool(out[9] & 0x08)))
    assert seen[:3] == [(0, False)] * 3, seen                  # below the click: game sees nothing
    assert seen[3] == (255, True) and seen[5] == (255, True), seen   # past the click, held with hysteresis
    assert seen[-1] == (0, False), seen
    v.gate['R'] = None
    rep[6], rep[9] = 135, 0x08
    assert v._apply_gate(bytes(rep))[6] == 0                     # icon changed mid-pull
    rep[6], rep[9] = 0, 0
    v._apply_gate(bytes(rep))
    rep[6] = 90; rep[9] = 0x08
    assert v._apply_gate(bytes(rep))[6] == 90                  # on cooldown: untouched
    v.gate['R'] = 170
    assert v._apply_gate(bytes(rep))[6] == 90                  # newly ready: don't interrupt an analog pull
    rep[6], rep[9] = 0, 0
    v._apply_gate(bytes(rep))
    rep[6], rep[9] = 140, 0x08
    assert v._apply_gate(bytes(rep))[6] == 0                  # fresh pull uses the new click point


def test_unforwarded_trigger_does_not_count_as_a_skill_press():
    from types import SimpleNamespace
    from xds import VirtualDualSense

    pad = VirtualDualSense()
    pad.sock = SimpleNamespace(sendall=lambda _: None)
    pad.gate['R'] = 170
    vision = WWVision(lambda: pad.trigger_input, camera=FakeCam(), ocr=False)
    vision._setup()
    frame = make_frame(vision, {'resonance': False, 'echo': False, 'liberation': False})
    report = bytearray(64)
    report[0], report[6], report[8], report[9] = 1, 140, 8, 0x08
    pad.forward(bytes(report))
    vision.step(frame, 20.0)
    assert vision.last_press['R'] < 0
    report[6] = 175
    pad.forward(bytes(report))
    vision.step(frame, 20.1)
    assert vision.last_press['R'] == 20.1


def test_ocr_states():
    """Character-independent: a countdown on the icon = cooldown, no countdown = ready (echo),
    liberation also needs to be lit (charged). Rendered digits, SDR white and dimmer HDR white."""
    from PIL import Image, ImageDraw, ImageFont
    font = ImageFont.truetype('C:/Windows/Fonts/arialbd.ttf', 44)
    press = {'l2': 0.0, 'r2': 0.0}
    v = WWVision(lambda: (press['l2'], press['r2']), camera=FakeCam()); v._setup()
    assert v.ocr, v.error

    def frame(states, white=(255, 255, 255)):
        x0, y0, x1, y1 = v.region
        f = np.full((y1 - y0, x1 - x0, 4), 20, np.uint8)
        for k, (x, y, w, h) in v.boxes.items():
            st = states[k]
            col = (70, 160, 220) if st != 'grey' else (90, 90, 90)
            im = Image.new('RGB', (w, h), (40, 50, 70) if st == 'cd' else col)
            d = ImageDraw.Draw(im)
            if st == 'cd':
                d.text((w // 2, h // 2), '7.4', fill=white, font=font, anchor='mm')
            f[y:y + h, x:x + w, :3] = np.asarray(im)[..., ::-1]
        return f
    t = 0.0
    def feed(states, n=12, white=(255, 255, 255)):
        nonlocal t
        for _ in range(n):
            t += 0.05; v.step(frame(states, white), t)
    feed({'resonance': 'ready', 'echo': 'cd', 'liberation': 'ready'})
    assert v.states()['resonance'] is None, 'no countdown ever seen -> unknown, not ready'
    feed({'resonance': 'cd', 'echo': 'cd', 'liberation': 'cd'})
    feed({'resonance': 'ready', 'echo': 'cd', 'liberation': 'grey'})
    feed({'resonance': 'ready', 'echo': 'cd', 'liberation': 'ready'})
    feed({'resonance': 'ready', 'echo': 'cd', 'liberation': 'grey'})
    feed({'resonance': 'ready', 'echo': 'cd', 'liberation': 'ready'})
    st = v.states()
    assert st['echo'] is False and st['resonance'] is True and st['liberation'] is True, (st, v.cd)
    feed({'resonance': 'ready', 'echo': 'ready', 'liberation': 'ready'}, white=(232, 232, 232))
    assert v.states()['echo'] is True
    v.poll()
    press['r2'] = 1.0; feed({'resonance': 'ready', 'echo': 'ready', 'liberation': 'ready'}, 2); press['r2'] = 0.0
    feed({'resonance': 'ready', 'echo': 'ready', 'liberation': 'cd'}, white=(232, 232, 232))
    assert v.states()['liberation'] is False and ('ww', 'liberation', 'cast') in v.poll(), v.cd


def test_lit_icon():
    """An ultimate unlocked by a move (no full energy ring) still counts as ready once its icon is drawn lit."""
    import ww_vision as W
    disc = np.full((160, 160, 4), 30, np.uint8)                           # dark icon disc
    lit = disc.copy(); lit[40:120, 60:100, :3] = 238                     # a white glyph (HDR-dimmed white)
    grey = disc.copy(); grey[40:120, 60:100, :3] = 140                   # unusable: grey glyph
    flash = np.full((160, 160, 4), 250, np.uint8)
    w, d = W.disc_stats(lit, 80, 80, 66); assert W.icon_lit(w, d, 0.3)    # partial ring (move-unlocked): ready
    w, d = W.disc_stats(grey, 80, 80, 66); assert not W.icon_lit(w, d, 1.0)   # full ring, grey glyph: not ready
    w, d = W.disc_stats(flash, 80, 80, 66); assert not W.icon_lit(w, d, 1.0)  # white flash
    w, d = W.disc_stats(lit, 80, 80, 66)
    assert not W.icon_lit(w, d, 0.05)
    assert W.icon_lit(w, d, 0.05, confirmed_badges=True)
    w, d = W.disc_stats(flash, 80, 80, 66)
    assert not W.icon_lit(w, d, 0.05, confirmed_badges=True)
    keep_ring, keep_lit = W.ring_fill, W.disc_stats
    try:
        v = WWVision(lambda: (0.0, 0.0), camera=FakeCam()); v._setup()
        class OCR:
            def cooldown(self, crop): return None
            def read_gray(self, crop): return ''
        v.ocr = OCR(); v._pad_update = lambda f, n: None; v.pad = {'echo': 1740, 'liberation': 1950}
        fr = np.full((v.region[3] - v.region[1], v.region[2] - v.region[0], 4), 20, np.uint8)
        W.ring_fill = lambda *a: 0.3                                       # energy ring never full
        level = {'v': 0.0}; W.disc_stats = lambda *a: (level['v'], 0.4)
        t = 0.0
        for _ in range(12):
            t += 0.1; v.pad_time = t; v.step(fr, t)
        assert v.states()['liberation'] is False                          # grey, no countdown: not ready
        level['v'] = 0.3
        for _ in range(12):
            t += 0.1; v.pad_time = t; v.step(fr, t)
        assert v.states()['liberation'] is True                           # lit: ready without the ring
    finally:
        W.ring_fill, W.disc_stats = keep_ring, keep_lit


def test_short_conditional_liberation():
    from unittest.mock import patch
    import ww_vision as W

    class OCR:
        cd = 8.0

        def cooldown(self, crop):
            return self.cd

        def read_gray(self, crop):
            return ''

    ocr = OCR()
    v = WWVision(lambda: (0.0, 0.0), camera=FakeCam(), ocr=ocr)
    v._setup()
    v.pad = {'echo': 1740, 'liberation': 1950}
    v.lib_badges_until = 2.0
    v._pad_update = lambda *_: None
    fr = np.full((v.region[3] - v.region[1], v.region[2] - v.region[0], 4), 20, np.uint8)
    with patch.object(W, 'ring_fill', return_value=0.04), patch.object(W, 'disc_stats', return_value=(0.31, 0.42)):
        for t in (1.0, 1.1):
            v.pad_time = t
            v.step(fr, t)
        assert v.states()['liberation'] is False
        ocr.cd = None
        for t in (1.2, 1.3, 1.4):
            v.pad_time = t
            v.step(fr, t)
        assert v.states()['liberation'] is True
        assert ('ww', 'liberation', 'ready') in v.poll()
        ocr.cd = 12.0
        for t in (1.5, 1.6):
            v.pad_time = t
            v.step(fr, t)
        assert v.states()['liberation'] is False


def test_switch_burst():
    """Character switch on the D-pad: the new character's ready skills are seen within ~0.3 s instead of ~1.3 s."""
    import ww_vision as W
    hat = {'v': None}
    keep_ring, keep_disc = W.ring_fill, W.disc_stats

    class OCR:
        cds = {}
        def cooldown(self, crop):
            return OCR.cds.get(crop.shape[0] * 0 + OCR.current, None)
        def read_gray(self, crop):
            return ''

    def run(use_dpad):
        v = WWVision(lambda: (0.0, 0.0), camera=FakeCam(), dpad=(lambda: hat['v']) if use_dpad else None); v._setup()
        v.ocr = OCR(); v._pad_update = lambda f, n: None
        v.pad = {'echo': 1740, 'liberation': 1950}
        fr = np.full((v.region[3] - v.region[1], v.region[2] - v.region[0], 4), 20, np.uint8)
        state = {'cd': {'echo': 6.0, 'liberation': 9.0}, 'ring': 0.2}
        W.ring_fill = lambda *a: state['ring']
        W.disc_stats = lambda *a: ((0.3 if state['ring'] > 0.9 else 0.0), 0.4)   # charged icon drawn lit

        def cooldown(crop, _o=v.ocr):                      # which icon is being read: echo first, then liberation
            k = order.pop(0); order.append(k); return state['cd'][k]
        order = ['echo', 'liberation']; v.ocr.cooldown = cooldown
        t = 0.0
        for _ in range(30):                                # old character: both on cooldown
            t += 0.1; v.pad_time = t; v.step(fr, t)
        assert v.states()['echo'] is False and v.states()['liberation'] is False
        hat['v'] = 0; state['cd'] = {'echo': None, 'liberation': None}; state['ring'] = 1.0   # switch: new one is ready
        t_switch = t; got = {}
        for _ in range(80):
            dt = 1 / W.BURST_FPS if (use_dpad and t < v.burst_until) else 0.1
            t += dt; v.pad_time = t; v.step(fr, t)
            if t - t_switch > 0.05:
                hat['v'] = None
            for k in ('echo', 'liberation'):
                if v.states()[k] and k not in got:
                    got[k] = round(t - t_switch, 2)
            if len(got) == 2:
                break
        return got
    def back_and_forth():
        """Slot up: echo on cooldown 3 s, ultimate full. Switch right, then back after 4 s: both ready at once."""
        v = WWVision(lambda: (0.0, 0.0), camera=FakeCam(), dpad=lambda: hat['v']); v._setup()
        v.ocr = OCR(); v._pad_update = lambda f, n: None; v.pad = {'echo': 1740, 'liberation': 1950}
        fr = np.full((v.region[3] - v.region[1], v.region[2] - v.region[0], 4), 20, np.uint8)
        screen = {'echo': 3.0, 'liberation': None}; ring = {'v': 1.0}
        W.ring_fill = lambda *a: ring['v']
        W.disc_stats = lambda *a: ((0.3 if ring['v'] > 0.9 else 0.0), 0.4)
        order = ['echo', 'liberation']
        def cooldown(crop):
            k = order.pop(0); order.append(k); return screen[k]
        v.ocr.cooldown = cooldown
        t = 0.0
        def go(h, n, dt=1 / 30):
            nonlocal t
            hat['v'] = h
            for i in range(n):
                t += dt; v.pad_time = t; v.step(fr, t)
                if i == 1: hat['v'] = None
        go(0, 60)                                          # on slot up: echo cooling down, ultimate full
        st = v.states(); assert st['echo'] is False and st['liberation'] is True, st
        screen.update(echo=8.0, liberation=12.0); ring['v'] = 0.1
        go(2, 1); screen.update(echo=8.0, liberation=12.0)
        go(None, 40)                                       # slot right: both cooling down
        assert v.states()['echo'] is False and v.states()['liberation'] is False
        t += 4.0                                           # echo of slot up has run out meanwhile
        screen.update(echo=None, liberation=None); ring['v'] = 1.0
        go(0, 1)
        return v.states()

    try:
        slow = run(False); fast = run(True); back = back_and_forth()
    finally:
        W.ring_fill, W.disc_stats = keep_ring, keep_disc
    assert max(fast.values()) <= 0.35 and max(slow.values()) >= 0.9, (slow, fast)
    assert back['echo'] is None and back['liberation'] is None, back     # both skills need a fresh read
    held = {'m': 0}
    v = WWVision(lambda: (0.0, 0.0), camera=FakeCam(), buttons=lambda: held['m']); v._setup()
    v._holds(0.0); held['m'] = 0x01; v._holds(0.1); v._holds(0.3)
    assert v.burst_until < 0 and v.holds == 0                           # a tap is not a long press
    v._holds(0.5); assert v.holds == 1 and v.burst_until > 1.5        # held 0.4 s: fast scanning
    v._holds(1.0); assert v.holds == 1                                  # once per hold
    held['m'] = 0; v._holds(2.5); assert v.burst_until > 3.5          # let go: again, the move just landed
    print('   ready after switch: before', slow, 'first visit now', fast, 'returning: same frame', back)


def test_short_switch_tap_wakes_capture():
    v = WWVision(lambda: (0.0, 0.0), camera=FakeCam(), ocr=False, dpad=lambda: None)
    v._setup()
    v.notify_hat(2)
    v.notify_hat(8)
    assert v.scan_wake.is_set()
    assert v._switch_pending()
    fr = np.full((v.region[3] - v.region[1], v.region[2] - v.region[0], 4), 20, np.uint8)
    v.step(fr, 1.0)
    assert v.slot == 2 and v.switches == 1
    assert not v._switch_pending()
    assert v.settle_until > 1.0


def test_switch_arms_both_until_new_icons_confirm():
    from unittest.mock import patch

    with patch('ww_vision.time.monotonic', return_value=10.0):
        v = WWVision(lambda: (0.0, 0.0), camera=FakeCam(), ocr=False)
        v._setup()
        v.final['echo'].state = v.final['liberation'].state = False
        v.notify_hat(0)
        v.notify_hat(8)
    assert v.states(10.0) == {'resonance': None, 'echo': True, 'liberation': True}
    assert v.poll() == []

    fr = make_frame(v, {'resonance': None, 'echo': False, 'liberation': True})
    with patch.object(v, '_read_skills', wraps=v._read_skills) as read:
        v.step(fr, 10.0)
        v.step(fr, 10.1)
        read.assert_not_called()
    assert v.states(10.1)['echo'] and v.states(10.1)['liberation']

    v.icons['echo'].ready = False
    v.icons['liberation'].ready = None
    v.step(fr, 10.2)
    v.step(fr, 10.24)
    assert v.states(10.24) == {'resonance': None, 'echo': False, 'liberation': True}
    assert v.states(11.5)['liberation'] is None

    v.icons['liberation'].ready = True
    v.step(fr, 10.28)
    v.step(fr, 10.32)
    assert v.states(10.32) == {'resonance': None, 'echo': False, 'liberation': True}
    assert v.states(11.5)['liberation'] is True
    assert v.poll() == []

    with patch('ww_vision.time.monotonic', side_effect=[10.4, 10.41]):
        v.notify_hat(2)
        v.notify_hat(0)
    assert v.states(10.41)['echo'] is True
    v.step(fr, 10.42)
    assert v.slot == 0 and v.switches == 2
    assert v.states(10.42)['echo'] is True


def test_hold_arms_only_liberation_and_rescans_on_release_or_attack():
    from unittest.mock import patch

    for end_buttons, l2, r2, confirmed in ((0, 0, 0, False), (0x09, 0, 0, True),
                                           (0x01, 200, 0, False), (0x01, 0, 200, False)):
        v = WWVision(lambda: (0.0, 0.0), camera=FakeCam(), ocr=False)
        v._setup()
        v.final['echo'].state = v.final['liberation'].state = False
        v.icons['echo'].ready = False

        def send(now, buttons, l2=0, r2=0):
            report = bytearray(64)
            report[0], report[5], report[6], report[8] = 1, l2, r2, buttons << 4 | 8
            with patch('ww_vision.time.monotonic', return_value=now):
                v.notify_input(report)

        send(10.0, 0x01)
        assert v.states(10.1)['liberation'] is False
        assert v.states(10.4) == {'resonance': None, 'echo': False, 'liberation': True}
        send(10.5, end_buttons, l2, r2)
        assert v.scan_wake.is_set()
        assert v.states(10.5)['liberation'] is True

        frame = make_frame(v, {'resonance': None, 'echo': False, 'liberation': confirmed})
        v.step(frame, 10.5)
        assert v.final['liberation'].state is None
        v.icons['liberation'].ready = confirmed
        v.step(frame, 10.65)
        v.step(frame, 10.69)
        assert v.states(10.69)['liberation'] is confirmed
        send(10.7, end_buttons & 0x01)
        assert v.states(11.2)['liberation'] is confirmed
        assert v.states(11.2)['echo'] is False
        assert v.poll() == []


def test_visual_forte_ignores_idle_and_hidden_hud():
    from unittest.mock import patch

    v = WWVision(lambda: (0, 0), camera=FakeCam(), ocr=False, buttons=lambda: 0)
    v._setup()
    shown = make_frame(v, {'resonance': True, 'echo': False, 'liberation': False})
    hidden = np.full_like(shown, 6)  # dim menu with no skill bar
    with patch.object(v.forte, 'update', return_value='release'):
        v.step(shown, 20.0)
        assert v.poll() == []
        report = bytearray(64)
        report[8] = 0x18
        with patch('ww_vision.time.monotonic', return_value=20.1):
            v.notify_input(report)
        v.step(hidden, 20.2)
        assert v.poll() == []
        v.step(shown, 20.3)
        assert v.poll() == [('ww', 'forte', 'release')]
        v.step(shown, 21.0)
        assert v.poll() == []


def test_gamepad_echo_reads_centered_countdown_at_two_resolutions():
    from PIL import Image, ImageDraw, ImageFont
    from ww_ocr import CDReader
    import ww_vision as W

    reader = CDReader()
    tile = Image.new('RGB', (160, 160), (82, 85, 91))
    brush = ImageDraw.Draw(tile)
    brush.rectangle((0, 0, 159, 46), fill='white')
    brush.rectangle((0, 111, 159, 159), fill='white')
    brush.text((80, 80), '19.6', anchor='mm', fill='white',
               font=ImageFont.truetype('C:/Windows/Fonts/arialbd.ttf', 44))
    for width, height in ((3840, 2160), (1920, 1080)):
        class Camera:
            pass
        cam = Camera()
        cam.width, cam.height = width, height
        vision = WWVision(lambda: (0., 0.), camera=cam, ocr=reader)
        vision._setup()
        vision.pad = {'echo': W.PAD_SLOTS[1], 'liberation': W.PAD_SLOTS[2]}
        frame = make_frame(vision, dict.fromkeys(ROIS, False))
        x, y = vision._pad_xy(W.PAD_X, vision.pad['echo'])
        r = round(80 * vision.sx)
        frame[y-r:y+r, x-r:x+r, :3] = np.asarray(tile.resize((2*r, 2*r)))[..., ::-1]
        assert vision._pad_wants(frame, 4.)['echo'] is False
        assert vision.cd['echo'] == 19.6


def test_diagnostic_snapshots_own_pixels_and_bound_pending_writes():
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from threading import Event
    from unittest.mock import patch
    from PIL import Image

    with TemporaryDirectory() as directory:
        v = WWVision(lambda: (0., 0.), shots_dir=directory, ocr=False)
        frame = np.zeros((12, 12, 4), np.uint8)
        frame[..., 2] = 210
        save, release = v._save_snapshot, Event()
        def slow_save(path, rgb):
            assert release.wait(5)
            save(path, rgb)

        try:
            with patch.object(v, '_save_snapshot', side_effect=slow_save):
                v._snapshot(frame, 'first')
                frame[..., 2] = 93
                v._snapshot(frame, 'second')
                frame[..., 2] = 0
                v._snapshot(frame, 'busy')
                assert v.shots == 2
        finally:
            release.set()
            v.stop()
        images = sorted(Path(directory).glob('*.png'))
        assert len(images) == 2 and not v.pending_shots and v.shot_error is None
        for path, expected in zip(images, (210, 93)):
            with Image.open(path) as image:
                assert image.getpixel((0, 0)) == (expected, 0, 0)


def test_ocr_cache_requires_identical_network_input():
    from collections import OrderedDict
    from unittest.mock import Mock
    from ww_ocr import CDReader

    reader = CDReader.__new__(CDReader)
    reader.cache = OrderedDict()
    reader.sess = Mock()
    reader.inp = 'input'
    reader.chars = ['<blank>', '2']
    reader.sess.run.return_value = [np.array([[[0., 1.]]])]
    img = np.zeros((48, 64), np.uint8)
    for _ in range(2):
        assert reader.read_gray(img) == '2'
    assert reader.sess.run.call_count == 1
    for i in range(1, 51):
        img[22, 30] = i
        reader.read_gray(img)
    assert reader.sess.run.call_count == 51 and len(reader.cache) == 48
    img[22, 30] = 0
    reader.read_gray(img)
    assert reader.sess.run.call_count == 52


def test_gamepad_model_respects_cooldown_badges_and_model_fallback():
    from unittest.mock import Mock, patch
    import ww_vision as W
    from ww_skill_visual import gamepad_models
    assert set(gamepad_models()) == {'echo', 'liberation'}
    ocr = Mock()
    v = WWVision(lambda: (0., 0.), camera=FakeCam(), ocr=ocr)
    v._setup()
    frame = make_frame(v, dict.fromkeys(ROIS, False))
    ocr.read_gray.side_effect = ['R1', 'L2', 'R2', '', 'L2', 'R2', 'R1', 'L2', '', 'R2']
    v._pad_update(frame, 1.)
    v._pad_update(frame, 1.1)
    assert ocr.read_gray.call_count == 6
    v._pad_update(frame, 1.2)
    assert v.pad == {'echo': W.PAD_SLOTS[2], 'liberation': W.PAD_SLOTS[3]}
    v.ready_since['echo'] = 0.5
    scores = {'echo': 0.1, 'liberation': 0.95}
    with patch.object(W, 'disc_stats', return_value=(0., 0.6)), patch.object(W, 'ring_fill', return_value=0.1), \
            patch.object(W, 'gamepad_score', side_effect=lambda *args: scores[args[-1]]) as model:
        ocr.cooldown.return_value = None
        wants = v._pad_wants(frame, 1.3)
        assert not wants['echo'] and wants['liberation']
        model.reset_mock()
        ocr.cooldown.return_value = 3.
        wants = v._pad_wants(frame, 1.4)
        assert not wants['echo'] and not wants['liberation']
        model.assert_not_called()
        v.cd_last.clear()
        ocr.cooldown.return_value = None
        v.ready_since['echo'] = 0.5
        wants = v._pad_wants(frame, 2.5)
        model.assert_not_called()
        assert wants['echo'] and not wants['liberation']
        v.lib_badges_until = 4.
        scores.update(echo=None, liberation=None)
        wants = v._pad_wants(frame, 2.6)
        assert wants['echo'] and not wants['liberation']


def test_black_capture_releases_cached_gamepad_state():
    from unittest.mock import Mock
    v = WWVision(lambda: (0., 1.), camera=FakeCam(), ocr=Mock())
    v._setup()
    v.final['echo'].state = v.final['liberation'].state = True
    v.pad = {'echo': 1740, 'liberation': 1950}
    v.pad_time = 10.
    v.provisional_until = 12.
    v.events.append(('ww', 'echo', 'ready'))
    frame = make_frame(v, dict.fromkeys(ROIS, True))
    hidden = np.zeros_like(frame)
    hidden[..., 3] = 255
    v.step(hidden, 10.1)
    assert set(v.states(10.1).values()) == {None}
    assert not v.poll()
    assert v.icons['echo'].n == 0 and v.pad is None
    v.ocr.read_gray.side_effect = ['R1', 'L2', 'R2', '']
    v.ocr.cooldown.return_value = None
    v.step(frame, 10.2)
    assert v.pad == {'echo': 1530, 'liberation': 1740}
    assert not v.poll()


def test_capture_stop_during_grab():
    import threading
    import time
    from unittest.mock import Mock

    entered, resume = threading.Event(), threading.Event()
    class SlowCam(FakeCam):
        def grab(self, **kwargs):
            entered.set()
            resume.wait(4)
            return object()

    v = WWVision(lambda: (0., 0.), camera=SlowCam(), ocr=False)
    log = v.trace = Mock()
    v.step = Mock()
    v.start()
    try:
        assert entered.wait(2)
        v.final['echo'].state = True
        v.last_frame = time.monotonic() - 1.
        assert v.states()['echo'] is None
        v.stop()
        assert v.thread.is_alive() and not log.close.called
        assert v.states()['echo'] is None
    finally:
        resume.set()
        v.thread.join(2)
    log.close.assert_called_once()
    v.step.assert_not_called()


def test_native_short_tap_between_frames():
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from xds import VirtualDualSense

    pad = VirtualDualSense()
    send = Mock()
    pad.sock = SimpleNamespace(sendall=send)
    pad.gate['R'] = 170
    v = WWVision(lambda: pad.trigger_input, camera=FakeCam(), ocr=False,
                 trigger_presses=lambda: pad.trigger_press_times)
    v._setup()
    shown = make_frame(v, dict.fromkeys(ROIS, True))
    dim = make_frame(v, {'resonance': True, 'echo': True, 'liberation': False})
    for i in range(40):
        v.step(dim if i < 20 else shown, 10 + i * 0.05)
    v.poll()
    report = bytearray(64)
    report[0], report[8] = 1, 8
    with patch('xds.time.monotonic', return_value=12.02), patch('xds.time.perf_counter', return_value=12.02):
        report[6] = 150
        pad.forward(report)
        assert pad.trigger_press_times == (None, None)
        report[6] = 200
        send.side_effect = OSError('断链')
        try:
            pad.forward(report)
            raise AssertionError('发送失败必须通知上层')
        except RuntimeError as exc:
            assert 'VIIPERHost' in str(exc)
        assert pad.trigger_press_times == (None, None)
        assert pad.error and not pad.ready.is_set()
        # 失败连接已经终止，后续短按使用新连接。
        send.side_effect = None
        pad = VirtualDualSense()
        pad.sock = SimpleNamespace(sendall=send)
        pad.gate['R'] = 170
        pad.forward(report)
        report[6] = 0
        pad.forward(report)
    assert pad.trigger_input == (0., 0.)
    v.step(shown, 12.01)  # a grab already in flight precedes the press
    assert v.last_press['R'] < 0
    for t in (12.1, 12.2, 12.3, 12.4):
        v.step(dim, t)
    assert v.last_press['R'] == 12.02
    assert v.poll().count(('ww', 'liberation', 'cast')) == 1
    # Opening a new vision session must not replay the previous session's tap.
    fresh = WWVision(lambda: pad.trigger_input, camera=FakeCam(), ocr=False,
                     trigger_presses=lambda: pad.trigger_press_times)
    fresh._setup()
    fresh.step(shown, 12.5)
    assert fresh.last_press['R'] < 0


def test_hiding_hud_during_press_cannot_cast():
    press = [0., 0.]
    v = WWVision(lambda: press, camera=FakeCam(), ocr=False)
    v._setup()
    shown = make_frame(v, dict.fromkeys(ROIS, True))
    dim = make_frame(v, dict.fromkeys(ROIS, False))
    for i in range(40):
        v.step(dim if i < 20 else shown, 10 + i * 0.05)
    v.poll()
    press[:] = [1., 1.]
    v.step(shown, 12.)
    v.step(np.zeros_like(shown), 12.05)
    assert not v.poll()
    # Returning to a visible cooldown must not consume the pre-menu press either.
    for i in range(4):
        v.step(dim, 12.1 + 0.05 * i)
    assert not any(event[2] == 'cast' for event in v.poll())


def test_dismount_recovers_without_ocr():
    from unittest.mock import patch
    v = WWVision(lambda: (0., 0.), camera=FakeCam(), ocr=False, bike=True)
    v._setup()
    shown = make_frame(v, dict.fromkeys(ROIS, True))
    with patch.object(v.bike, 'update'):
        v.bike.state = ('bike', 10.3)
        v.step(shown, 10.)
        assert v.after_bike
        v.bike.state = ('other', 10.4)
        v.step(shown, 10.1)
        assert not v.after_bike
        assert v.icons['echo'].n == 1


def test_control_hud_and_fast_inputs():
    import io
    from unittest.mock import Mock, patch
    from ww_vision import PAD_BADGE_X, PAD_SLOTS
    reader = Mock()
    v = WWVision(lambda: (0, 0), camera=FakeCam(), ocr=reader, skill_icons=False)
    v._setup()
    v.trace = io.StringIO()
    fr = make_frame(v, dict.fromkeys(ROIS, False))
    # Encode badge labels at the OCR crop centres; cooldowns stay grey.
    for i, top in enumerate(PAD_SLOTS):
        x, y = v._pad_xy(PAD_BADGE_X, top)
        fr[y, x, :3] = i + 1
    reader.read_gray.side_effect = lambda crop: {2: 'L2', 3: 'R2'}.get(int(crop[crop.shape[0]//2, crop.shape[1]//2]), '')
    v.step(fr, 1.0)
    assert all(v.states(1.0)[s] for s in ('liberation', 'echo'))
    v.notify_trigger('R', 1.01)
    v.notify_trigger('L', 1.03)
    with patch('ww_vision.time.monotonic', return_value=1.05):
        v.notify_hat(2)
    v.notify_trigger('R', 1.07)
    v.step(fr, 1.10)
    assert [line.split('\t')[2] for line in v.trace.getvalue().splitlines()] == ['R','L','hat=2','R']
    assert v.poll() == [] and all(v.states(1.10)[s] for s in ('liberation', 'echo'))
    reader.cooldown.assert_not_called()
    menu = np.full_like(fr, 45)
    v.step(menu, 1.20)
    v.step(menu, 1.50)
    assert not any(v.states(1.50).values())
    v.step(fr, 1.71)
    assert v.states(1.71)['echo']
    v.step(np.zeros_like(fr), 1.72)
    assert not any(v.states(1.72).values())


def test_rapid_casts_and_switch_settle():
    taps = [None, None]
    v = WWVision(lambda: (0, 0), camera=FakeCam(), ocr=False, trigger_presses=lambda: taps)
    v._setup()
    frame = make_frame(v, dict.fromkeys(ROIS, True))
    v.last_press.update(R=1.0, L=1.02)
    v._cast('liberation', 1.01)
    v._cast('echo', 1.03)
    v._cast('echo', 1.04)
    v.switch_request = (2, 1.05)
    taps[:] = [1.02, 1.06]
    v.step(frame, 1.07)
    v.step(frame, 1.21)
    assert v.last_press == {'L': -9., 'R': 1.06}
    v._cast('liberation', 1.22)
    v._cast('liberation', 1.23)
    fx = EventFX(dict(DEFAULT_CONFIG))
    assert [fx.feed(*ev) for ev in v.poll()] == ['大招释放', '声骸释放', '大招释放']
    assert all(fx.triggers())


def test_phase_one_capture_and_stop():
    import threading
    import time
    from unittest.mock import Mock
    from ps5_haptics_app import Runner, DEFAULTS
    from ww_bike import MENU_SUPPRESSED
    from ww_vision import BURST_S
    from xds import VirtualDualSense

    class Camera(FakeCam):
        def __init__(self):
            self.times = []
            self.ready = threading.Event()
            self.release = threading.Event()

        def grab(self, **kwargs):
            self.times.append(time.monotonic())
            if len(self.times) == 3:
                self.ready.set()
                self.release.wait(2)
            return np.zeros((8, 8, 4), np.uint8)

    cam = Camera()
    vision = WWVision(lambda: (0, 0), camera=cam, skills=False, bike=True, dpad=lambda: 6)
    runner = Runner(dict(DEFAULTS), Mock())
    runner.stats['ww'] = ('old', 11, '')
    pad = VirtualDualSense()
    pad.gate['R'] = 170
    vision.start()
    try:
        assert cam.ready.wait(2)
        assert vision.prev_hat == 6 and not vision._switch_pending()
        assert min(np.diff(cam.times)) >= 0.032
        start = time.monotonic()
        thread = runner._retire_vision(vision, pad, None)
        assert time.monotonic() - start < 0.05 and thread.is_alive()
        assert 'ww' not in runner.stats and pad.gate['R'] is None
    finally:
        cam.release.set()
        vision.stop()
    assert not vision.thread.is_alive()

    v = WWVision(lambda: (0, 0), camera=FakeCam(), bike=True, ocr=False)
    v.notify_hat(6, 1)
    assert v.switch_request is None
    v.notify_hat(8, 1.1)
    assert v._switch_pending(1.11) and not v._switch_pending(1.2 + BURST_S)
    v.scanned_switch = v.switch_request
    v.notify_hat(6, 2)
    v.step(None, 2.5)
    assert v.bike.state[0] != 'boost' and v.after_bike
    assert v.bike_state()[0] == MENU_SUPPRESSED
    v.notify_hat(8, 2.6)
    assert not v._switch_pending(2.6)


def test_short_left_keeps_bike_and_disconnect_resets():
    import threading
    import time
    from ww_bike import MENU_SUPPRESSED

    # 短按 hat==6 不误清已确认摩托态，也不递增 _menu_epoch。
    v = WWVision(lambda: (0, 0), camera=FakeCam(), bike=True, ocr=False)
    v._setup()
    base = time.monotonic()
    v.bike.state = ('boost', base + 10.0)
    epoch0 = v._menu_epoch
    v.notify_hat(6, base)
    assert v._menu_epoch == epoch0
    v.step(np.zeros((v.region.height, v.region.width, 4), np.uint8) + 20, base + 0.05)
    assert v.bike.state[0] == 'boost'
    assert v.bike_state()[0] == 'boost'
    # 松开完成短按。
    v.notify_hat(8, base + 0.1)
    assert v._switch_pending(base + 0.11)
    # 持续按住超过 HOLD_S 后进入轮盘静音、递增 _menu_epoch 并复位摩托。
    v.notify_hat(6, base - 0.5)
    v.step(None, base - 0.05)
    assert v._menu_epoch > epoch0
    assert v.bike.state[0] == 'other'
    assert v.bike_state()[0] == MENU_SUPPRESSED
    # 按住 hat==6 时断连复位，立刻解除静音。
    v.reset_input_state()
    assert v.input_hat == 8
    assert v.left_since is None
    assert not v._menu_open(base + 0.2)
    assert v.bike_state()[0] != MENU_SUPPRESSED

    # 卡住的旧视觉线程不会导致新线程永久阻塞。
    stuck = threading.Event()

    def hang():
        stuck.wait(10.0)

    old = threading.Thread(target=hang, daemon=True)
    old.start()
    v2 = WWVision(lambda: (0, 0), camera=FakeCam(), ocr=False)
    t0 = time.monotonic()
    v2.start(previous=old)
    v2.thread.join(4.0)
    elapsed = time.monotonic() - t0
    stuck.set()
    old.join(1.0)
    assert not v2.thread.is_alive()
    assert isinstance(v2.error, TimeoutError)
    assert elapsed < 3.5


class TestVisualPrep(unittest.TestCase):
    @staticmethod
    def vision(ocr=False, bike=False):
        cam = FakeCam()
        cam.width, cam.height = 960, 540
        v = WWVision(lambda: (0., 0.), camera=cam, ocr=ocr, bike=bike)
        v._setup()
        v.mech = None
        return v

    @staticmethod
    def send(v, now, buttons, l2=0, r2=0):
        report = bytearray(64)
        report[5], report[6], report[8] = l2, r2, 8 | buttons << 4
        with patch('ww_vision.time.monotonic', return_value=now):
            v.notify_input(report)

    def test_short_hold_and_vision_handoff(self):
        for ready in (True, False):
            with self.subTest(ready=ready):
                v = self.vision()
                v.final['liberation'].state = False
                v.final['echo'].state = False
                self.send(v, 9.95, 8)
                self.send(v, 10., 9)  # 三角已按住，随后按方块。
                self.assertFalse(v.states(10.17)['liberation'])
                self.assertTrue(v.states(10.20)['liberation'])
                self.assertFalse(v.states(10.20)['echo'])
                self.send(v, 10.21, 8)
                self.assertTrue(v.scan_wake.is_set())
                frame = make_frame(v, dict.fromkeys(ROIS, ready))
                for t in (10.21, 10.29):
                    self.assertTrue(v.states(t)['liberation'])
                    v.step(frame, t)
                    self.assertTrue(v.states(t)['liberation'])
                v.icons['liberation'].ready = ready
                v.step(frame, 10.34)
                self.assertTrue(v.states(10.34)['liberation'])
                v.step(frame, 10.38)
                self.assertIs(v.states(10.38)['liberation'], ready)
                self.assertNotIn(('ww', 'liberation', 'cast'), v.poll())

    def test_numeric_cooldown_survives_release_but_not_switch(self):
        v = self.vision()
        v.final['liberation'].state = False
        v.cd['liberation'] = 6.
        v.cd_last['liberation'] = (10., 6.)
        self.send(v, 10., 1)
        self.assertFalse(v.states(10.20)['liberation'])
        self.send(v, 10.21, 0)
        self.assertFalse(v.states(10.21)['liberation'])
        v.step(make_frame(v, dict.fromkeys(ROIS, False)), 10.22)
        self.assertFalse(v.states(10.23)['liberation'])
        v.notify_hat(2, 10.24)
        v._on_switch(2, 10.24, 10.24)
        self.assertNotIn('liberation', v.cd_last)
        self.assertIsNone(v.cd['liberation'])
        self.assertTrue(v.states(10.25)['liberation'])

    def test_cd_single_frame_miss_disconnect_and_wheel_never_false_arm(self):
        ocr = Mock()
        ocr.read_gray.return_value = ''
        ocr.cooldown.return_value = None
        v = self.vision(ocr)
        v.final['liberation'].state = False
        v.cd['liberation'] = 12.0
        v.cd_last['liberation'] = (10.0, 12.0)
        # 1) 超过 0.5s 且单帧 OCR 偶发漏读（cd=None）时，12s 冷却中松开方块不得翻成 True。
        v.cd['liberation'] = None
        self.send(v, 10.60, 1)
        self.assertFalse(v.states(10.80)['liberation'])
        self.send(v, 10.82, 0)
        self.assertFalse(v.states(10.83)['liberation'])
        v.step(make_frame(v, dict.fromkeys(ROIS, False)), 10.85)
        self.assertFalse(v.states(10.86)['liberation'])

        # 2) 按住左键/轮盘期间按住并松开方块，绝不写入 liberation_rescan。
        v.cd_last.clear()
        v.liberation_rescan = None
        v.notify_hat(6, 12.0)
        self.send(v, 12.05, 1)
        self.send(v, 12.30, 0)
        self.assertIsNone(v.liberation_rescan)
        v.notify_hat(8, 12.50)

        # 3) 按住方块时手柄断连调用 reset_input_state + NEUTRAL_INPUT，绝不触发虚假 rescan。
        v.liberation_rescan = None
        self.send(v, 13.0, 1)
        v.reset_input_state()
        self.assertIsNone(v.basic_hold_started)
        self.send(v, 13.25, 0)
        self.assertIsNone(v.liberation_rescan)

        # 4) 视觉已确认大招就绪（final.state == True）时，长按攻击绝不被陈旧 cd_last 反向压回 False。
        v.final['liberation'].state = True
        v.cd['liberation'] = None
        v.cd_last['liberation'] = (14.0, 12.0)
        self.send(v, 14.40, 1)
        self.assertTrue(v.states(14.65)['liberation'])
        self.send(v, 14.70, 0)
        self.assertTrue(v.states(14.71)['liberation'])

    def test_missing_first_badges_retry_on_second_new_frame(self):
        for ready in (False, True):
            with self.subTest(ready=ready):
                ocr = Mock()
                ocr.cooldown.return_value = None
                v = self.vision(ocr)
                v.pad = {'echo': 1740, 'liberation': 1950}
                v._seen_pad = True
                v.context_seen = v.pad_time = 10.
                v._on_switch(0, 10., 10.)
                labels = ['', '', '', '']
                v._read_badge = lambda frame, i: labels[i]
                v._read_extra_skills = Mock()
                frame = make_frame(v, dict.fromkeys(ROIS, ready))
                with (
                    patch('ww_vision.gamepad_score', return_value=None),
                    patch('ww_vision.icon_lit', return_value=ready),
                    patch.object(v, '_pad_update', wraps=v._pad_update) as scan,
                ):
                    v.step(frame, 10.13, 1)
                    v.step(frame, 10.16, 2)
                    self.assertEqual(scan.call_count, 1)
                    self.assertIsNone(v.final['liberation'].state)
                    self.assertTrue(v.states(10.16)['liberation'])
                    labels[:] = ['', '', 'L2', 'R2']
                    v.step(frame, 10.20, 3)
                    self.assertEqual(scan.call_count, 2)
                    self.assertGreater(v.lib_badges_until, 10.20)
                    v.step(frame, 10.24, 4)
                    self.assertIs(v.states(10.24)['liberation'], ready)
                    self.assertNotIn(('ww', 'liberation', 'cast'), v.poll())

    def test_left_hat_and_vetoes(self):
        from ww_scene import Scene
        from ww_vision import HOLD_S
        v = self.vision()
        v.final['echo'].state = False
        v.final['liberation'].state = False
        v.context_seen = 10.
        v.notify_hat(6, 10.)
        self.assertFalse(v.states(10.05)['echo'])
        self.assertFalse(v.states(10.05)['liberation'])
        v._seen_pad = True
        self.assertTrue(v.states(10.05)['echo'])
        self.assertTrue(v.states(10.05)['liberation'])
        self.assertFalse(any(v.states(10. + HOLD_S + .001).values()))
        v.notify_hat(8, 10.5)
        self.assertIsNone(v.switch_request)
        for attr, value in (('blank_frame', True), ('after_bike', True), ('_last_bike_mode', 'boost'),
                            ('_last_mech_mode', 'ground'), ('visual_menu', True),
                            ('_menu_badge_suppressed', True), ('scene', Scene.ULT_FREEZE)):
            with self.subTest(attr=attr):
                old = getattr(v, attr)
                v.basic_hold_started = 10.
                v.notify_hat(6, 10.2)
                setattr(v, attr, value)
                self.assertFalse(any(v.states(10.23).values()))
                setattr(v, attr, old)
                v.notify_hat(8, 10.6)
        v.basic_hold_started = None
        v.context_seen = 11.
        v.notify_hat(6, 11.)
        self.assertTrue(v.states(11.05)['echo'])
        self.assertTrue(v.states(11.05)['liberation'])
        v.notify_hat(8, 11.1)
        self.assertTrue(v._switch_pending(11.11))

    def test_switch_provisional_arms_both_echo_and_liberation_until_confirmed(self):
        # 1) 切人后角标遮挡与 200ms 淡入过渡期间，声骸与大招都维持暂态就绪且不产假事件；
        #    淡入结束后若确认未就绪则立刻落地 False，若角标一直缺失则超时自动回落 None。
        ocr = Mock()
        ocr.cooldown.return_value = None
        v = self.vision(ocr)
        v.pad = {'echo': 1740, 'liberation': 1950}
        v._seen_pad = True
        v.context_seen = v.pad_time = 10.0
        v.final['echo'].state = False
        v.final['liberation'].state = False
        labels = ['', '', '', '']
        v._read_badge = lambda frame, i: labels[i]
        v._read_extra_skills = Mock()
        frame = make_frame(v, dict.fromkeys(ROIS, False))
        v.notify_hat(2, 10.0)
        self.assertTrue(v.states(10.0)['echo'] and v.states(10.0)['liberation'])
        with (
            patch('ww_vision.gamepad_score', return_value=0.1),
            patch('ww_vision.icon_lit', return_value=False),
            patch('ww_vision.disc_stats', return_value=(0.0, 0.5)),
        ):
            v.step(frame, 10.0, 1)    # _on_switch: settle_until = 10.12
            v.step(frame, 10.10, 2)   # settle 暂停期内不读技能，双侧保持就绪
            self.assertTrue(v.states(10.10)['echo'] and v.states(10.10)['liberation'])
            # 角标仍被特效遮挡时，echo 与 liberation 均保持 None（绝不发假 ready 或误关）
            v.step(frame, 10.13, 3)
            v.step(frame, 10.16, 4)
            v.step(frame, 10.19, 5)
            self.assertIsNone(v.final['echo'].state)
            self.assertIsNone(v.final['liberation'].state)
            self.assertTrue(v.states(10.19)['echo'] and v.states(10.19)['liberation'])
            # 角标出现，但仍在 200ms 淡入期且无数字冷却：不提前判灭
            labels[:] = ['', '', 'L2', 'R2']
            v.step(frame, 10.195, 6)
            self.assertIsNone(v.final['echo'].state)
            self.assertIsNone(v.final['liberation'].state)
            self.assertTrue(v.states(10.195)['echo'] and v.states(10.195)['liberation'])
            # 超过 200ms 淡入期且连续 2 帧确认灰暗：双侧干脆释放为 False
            v.step(frame, 10.21, 7)
            v.step(frame, 10.24, 8)
            self.assertIs(v.states(10.24)['echo'], False)
            self.assertIs(v.states(10.24)['liberation'], False)
        self.assertEqual(v.poll(), [])

        # 2) 切人刚过 120ms settle，一旦 OCR 读出真实冷却数字，即使在 200ms 淡入窗内也立刻确认 False。
        ocr2 = Mock()
        ocr2.cooldown.return_value = 9.5
        v2 = self.vision(ocr2)
        v2.pad = {'echo': 1740, 'liberation': 1950}
        v2._seen_pad = True
        v2.context_seen = v2.pad_time = 20.0
        v2._read_badge = lambda frame, i: ['', '', 'L2', 'R2'][i]
        v2._read_extra_skills = Mock()
        v2.notify_hat(0, 20.0)
        with patch('ww_vision.icon_lit', return_value=False):
            v2.step(frame, 20.0, 1)
            v2.step(frame, 20.13, 2)
            v2.step(frame, 20.16, 3)
        self.assertIs(v2.states(20.16)['echo'], False)
        self.assertIs(v2.states(20.16)['liberation'], False)
        self.assertEqual(v2.poll(), [])

        # 3) 断连 reset_input_state 清空挂起的切人暂态与 settle 窗。
        v2.notify_hat(2, 25.0)
        v2.step(frame, 25.0, 4)
        self.assertTrue(v2.states(25.05)['echo'] and v2.states(25.05)['liberation'])
        v2.reset_input_state()
        self.assertIsNone(v2.states(25.06)['echo'])
        self.assertIsNone(v2.states(25.06)['liberation'])

        # 4) 角标持续缺失时，暂态窗口到期（>1.5s）后自动回落为 None，不会永久卡在 True。
        v3 = self.vision(ocr)
        v3.pad = {'echo': 1740, 'liberation': 1950}
        v3._seen_pad = True
        v3.context_seen = v3.pad_time = 30.0
        v3._read_badge = lambda frame, i: ''
        v3._read_extra_skills = Mock()
        v3.notify_hat(2, 30.0)
        v3.step(frame, 30.0, 1)
        self.assertTrue(v3.states(30.20)['echo'] and v3.states(30.20)['liberation'])
        self.assertIsNone(v3.states(31.60)['echo'])
        self.assertIsNone(v3.states(31.60)['liberation'])

    def test_vehicle_probe_cadence_and_full_speed_recovery(self):
        v = self.vision(Mock(), bike=True)
        v.mech = Mock()
        v.mech.state = ('other', 0.)
        v.mech.current.return_value = ('other', 0.)
        v.mech.poll_events.return_value = []
        v.bike = Mock()
        v.bike.state = ('other', 0.)
        v._read_skills = Mock()
        v.pad = {'echo': 1740, 'liberation': 1950}
        v._seen_pad = True
        v.context_seen = v.pad_time = 10.
        v.lib_badges_until = 11.25
        frame = make_frame(v, dict.fromkeys(ROIS, True))
        for i, t in enumerate((10., 10.05, 10.10, 10.15, 10.201)):
            v.step(frame, t, i)
        for detector in (v.mech, v.bike):
            self.assertEqual(detector.update.call_count, 2)
        v._badge_misses = 1
        v.step(frame, 10.24, 5)
        v.step(frame, 10.28, 6)
        v._badge_misses = 0
        v.burst_until = 11.
        v.step(frame, 10.32, 7)
        v.step(frame, 10.36, 8)
        v.burst_until = -9.
        v.mech.state = ('ground', 12.)  # 首帧命中，第二帧不能等下一轮低频探测。
        v.step(frame, 10.40, 9)
        for detector in (v.mech, v.bike):
            self.assertEqual(detector.update.call_count, 7)

    def test_split_hud_buffer_and_burst_capture(self):
        from ww_scene import FrameContext, Scene
        from ww_geometry import Rect
        from ww_window import WindowSnapshot
        r = Rect(0, 0, 960, 540)
        w = WindowSnapshot(2, 3, r, r, 96, True, True, 5)
        tracker, capture = Mock(), Mock()
        tracker.poll.return_value = w
        v = WWVision(lambda: (0., 0.), tracker=tracker, capture=capture, ocr=False,
                     cfg=dict(ww_concerto_fx=True, ww_combat_detection=True))
        v._setup(w)
        v.window, v.blank_frame, v.scene = w, False, Scene.EXPLORE
        seen, images = [], []
        def grab(_w, boxes, t, wgc_hud):
            fid = len(seen) + 1
            seen.append(set(boxes))
            tiles = {k: np.full((box.height, box.width, 3 if fid < 4 else 4), fid * 10, np.uint8)
                     for k, box in wgc_hud.items() if k != 'forte' or fid != 3}
            return FrameContext(fid, t, w.generation, w, False, 'wgc', tiles)
        capture.grab.side_effect = grab
        v.step = lambda image, t, fid: images.append((id(image), image.copy()))
        v._detect = Mock()
        v.burst_until = 2.
        for t in (1., 1.1, 1.2, 2.1):
            v._tick(t)
        self.assertEqual(seen[:3], [{'hud'}] * 3)
        self.assertTrue({'boss', 'enemy', 'concerto'} <= seen[3])
        self.assertEqual([x[0] for x in images[:3]], [images[0][0]] * 3)
        self.assertNotEqual(images[2][0], images[3][0])
        x, y, fw, fh = v.forte_box
        self.assertTrue(np.all(images[1][1][y:y+fh, x:x+fw] == 20))
        self.assertFalse(np.any(images[2][1][y:y+fh, x:x+fw]))
        self.assertEqual(images[3][1].shape[-1], 4)


if __name__ == '__main__':
    test_phase_one_capture_and_stop()
    print('ok test_phase_one_capture_and_stop')
    test_short_left_keeps_bike_and_disconnect_resets()
    print('ok test_short_left_keeps_bike_and_disconnect_resets')
    for f in (test_control_hud_and_fast_inputs, test_rapid_casts_and_switch_settle, test_gamepad_echo_reads_centered_countdown_at_two_resolutions, test_diagnostic_snapshots_own_pixels_and_bound_pending_writes, test_ocr_cache_requires_identical_network_input, test_gamepad_model_respects_cooldown_badges_and_model_fallback, test_black_capture_releases_cached_gamepad_state, test_capture_stop_during_grab, test_native_short_tap_between_frames, test_hiding_hud_during_press_cannot_cast, test_dismount_recovers_without_ocr, test_sdr, test_hdr_like, test_rules_and_state_triggers, test_forte_release_and_speaker, test_click_gate, test_ocr_states, test_lit_icon, test_short_conditional_liberation, test_switch_burst, test_short_switch_tap_wakes_capture, test_switch_arms_both_until_new_icons_confirm):
        f(); print('ok', f.__name__)
    test_hold_arms_only_liberation_and_rescans_on_release_or_attack()
    print('ok test_hold_arms_only_liberation_and_rescans_on_release_or_attack')
    test_visual_forte_ignores_idle_and_hidden_hud()
    print('ok test_visual_forte_ignores_idle_and_hidden_hud')
    test_unforwarded_trigger_does_not_count_as_a_skill_press()
    print('ok test_unforwarded_trigger_does_not_count_as_a_skill_press')
    unittest.main(argv=['test_ww_vision.py', 'TestVisualPrep'], verbosity=2)
