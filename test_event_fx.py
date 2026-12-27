"""通用事件规则、日志回放与鸣潮触感测试。"""
import collections
import pathlib
import sys
import tempfile
import time
import numpy as np
from event_fx import EventFX, DEFAULT_CONFIG, EventTail, load_config
from haptic_dsp import HOP, RATE


def fx_with(tmp):
    cfg = dict(DEFAULT_CONFIG); cfg['log_dir'] = str(tmp)
    return EventFX(cfg)


def run(fx, ms):
    out_l, out_r, gains, trig = [], [], [], []
    for _ in range(int(ms * RATE / 1000 / HOP)):
        g = fx.native_gain(HOP); l, r = fx.render(HOP)
        out_l.append(l); out_r.append(r); gains.append(g[-1]); trig.append(fx.triggers())
    return np.concatenate(out_l), np.concatenate(out_r), gains, trig


def test_custom_config():
    import json
    with tempfile.TemporaryDirectory() as d:
        root = pathlib.Path(d)
        assert load_config(root)['rules'] == []
        rule = dict(kind='hit', name='命中', cooldown=500, native_gain=0.4,
                    trigger=dict(side='L'), grip=[dict(freq=75, amp=.8, dur=80)])
        (root / 'event_fx.json').write_text(json.dumps(dict(log_dir=d, rules=[rule])), 'utf8')
        fx = EventFX(load_config(root))
        assert fx.tail.dir == root
        assert fx.feed('hit', '', '') == '命中'
        assert not fx.feed('hit', '', '')
        left, right, gain, trig = run(fx, 600)
        assert np.max(np.abs(left)) > .1 and np.max(np.abs(right)) > .1
        assert min(gain) < .5 and gain[-1] == 1.
        assert trig[0][0] and not trig[0][1] and trig[-1] == (None, None)
        assert fx.feed('ww', 'liberation', 'cast')



def test_tail_skips_history_and_follows():
    with tempfile.TemporaryDirectory() as d:
        p = pathlib.Path(d) / 'events-20260101-000000.tsv'
        p.write_text('1\taction\tx\tperfect\n', 'utf8')
        tail = EventTail(d)
        assert tail.poll() == []                                  # started mid-session: old lines skipped
        with open(p, 'a', encoding='utf8') as f:
            f.write('2\tshake\timpact\tlight\n'); f.flush()
        got = tail.poll()
        assert got == [('shake', 'impact', 'light')], got
        time.sleep(1.1)
        p2 = pathlib.Path(d) / 'events-20260101-000100.tsv'      # a new game session starts a new file
        p2.write_text('3\taction\tx\tnormal\n', 'utf8')
        got = tail.poll()
        tail.close()
        assert got == [('action', 'x', 'normal')], got


def test_render_cost():
    with tempfile.TemporaryDirectory() as d:
        fx = fx_with(d)
        for _ in range(6):
            fx.fire(fx.rules[1])
        t0 = time.perf_counter()
        for _ in range(200):
            fx.native_gain(HOP); fx.render(HOP)
        assert (time.perf_counter() - t0) / 200 < 0.0008


def test_priority_and_masking():
    weak = dict(kind='weak', name='轻', group='a', priority=1,
                grip=[dict(freq=65, amp=.3, dur=60)])
    strong = dict(kind='strong', name='重', group='a', priority=2, masks=['b'])
    fx = EventFX(dict(rules=[weak, strong, dict(weak, kind='other', group='b')]))
    assert fx.feed('weak', '', '') and fx.voices
    assert fx.feed('strong', '', '') and not fx.voices
    assert not fx.feed('weak', '', '')
    assert not fx.feed('other', '', '')
    run(fx, 300)
    assert fx.feed('other', '', '')



def test_vision_hints():
    from ww_rules import HINT_RULES
    for cfg in ({}, {'ww_boss_fx': True}, {'ww_combat_detection': True}):
        off = EventFX(cfg)
        for name in HINT_RULES:
            assert off.feed('ww', name, '') is None
        assert off.render_active(HOP) is None and off.last_event == 0
    fx = EventFX(dict(ww_concerto_fx=True, ww_combat_detection=True, ww_boss_fx=True))
    assert fx.feed('ww', 'concerto_ready', 'ready') == 'concerto_ready'
    start, first, _ = fx.voices[0]
    second_start, second, _ = fx.voices[1]
    assert (first['freq'], first['dur'], second['freq'], second['dur']) == (185, 24, 235, 16)
    assert second_start - start == int(.074 * RATE)
    assert not fx.feed('ww', 'boss_enter', 'enter')
    l, r = fx.render_active(int(.1 * RATE))
    assert np.max(np.abs(l[:int(.024 * RATE)])) > .1
    assert not np.any(l[int(.024 * RATE):int(.074 * RATE)])
    assert np.max(np.abs(r[int(.074 * RATE):])) > .1
    assert not fx.feed('ww', 'concerto_ready', 'ready')
    fx.render_active(int(1.4 * RATE))
    assert fx.feed('ww', 'concerto_ready', 'ready')
    fx.cancel_hints()
    assert not fx.voices
    assert fx.feed('ww', 'boss_enter', 'enter') == 'boss_enter'
    assert fx.voices[0][1]['freq'] < 100
    fx.render_active(RATE)
    assert not fx.feed('ww', 'boss_enter', 'enter')
    assert not fx.has_native_gain() and fx.last_event == 0
    assert fx.triggers() == (None, None) and not fx.speaker_on()
    fx.feed('ww', 'liberation', 'cast')
    assert fx.has_native_gain() and fx.triggers()[1]
    fx.clear_vision()
    assert not fx.voices and fx.triggers() == (None, None) and not fx.has_native_gain()


def test_lightbar_restore_and_native_priority():
    from event_fx import LightHint
    from xds import VirtualDualSense
    pad = VirtualDualSense()
    hint = LightHint()
    assert hint.game_until(None) == 0.
    assert hint.game_until(type('Bridge', (), {'color': (5, 7, 8)})()) == float('inf')
    original = (1, 2, 3)
    assert hint.resolve(1., False) is None
    hint.begin('concerto_ready', 1., original)
    assert hint.resolve(1., True) == hint.COLORS['concerto_ready']
    assert hint.resolve(1.17, True) == original
    assert hint.resolve(1.2, True) is None
    hint.begin('boss_enter', 2., original)
    assert hint.resolve(2.05, False) == original
    now = time.monotonic()
    hint.begin('boss_enter', now, original)
    game = (32, 24, 255)
    report = bytearray(30)
    report[1] = 4
    report[27:] = bytes(game)
    pad._on_raw(bytes([1, 30, 0]) + report)
    assert pad.native_light_until > now
    assert hint.resolve(now, True, pad.native_light_until, pad.color) == game
    hint.begin('concerto_ready', now, original, pad.native_light_until)
    assert hint.resolve(now, True) is None
    # 未知原色不强刷硬编码蓝光 (0, 80, 255)
    unknown = LightHint()
    unknown.begin('concerto_ready', 1., None)
    assert unknown.restore is None
    assert unknown.resolve(1., True) is None
    # commit=False 在写入失败时保留恢复态，直到显式 clear_restore()
    retry = LightHint()
    retry.begin('boss_enter', 1., original)
    assert retry.resolve(1.2, True, commit=False) == original
    assert retry.restore == original
    assert retry.resolve(1.3, True, commit=False) == original
    retry.clear_restore()
    assert retry.restore is None


def replay(path):
    with tempfile.TemporaryDirectory() as d:
        fx = fx_with(d)
        hits = collections.Counter(); last_t = None
        for line in open(path, encoding='utf8'):
            p = line.rstrip('\n').split('\t')
            if len(p) < 3 or p[1] in ('info', 'hot'):
                continue
            t = int(p[0])
            if last_t is not None and t > last_t:                  # advance the clock in real time
                n = min(int((t - last_t) * RATE / 1000), RATE * 5)
                while n >= HOP:
                    fx.native_gain(HOP); fx.render(HOP); n -= HOP
            last_t = t
            k = fx.feed(p[1], p[2], p[3] if len(p) > 3 else '')
            if k: hits[k] += 1
        print('replay of', pathlib.Path(path).name)
        for k, v in hits.most_common():
            print(f'  {k:<8} {v}')


if __name__ == '__main__':
    for f in (test_vision_hints, test_lightbar_restore_and_native_priority, test_custom_config,
              test_tail_skips_history_and_follows, test_render_cost, test_priority_and_masking):
        f(); print('ok', f.__name__)
    if len(sys.argv) > 1:
        replay(sys.argv[1])
