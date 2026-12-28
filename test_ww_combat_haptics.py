"""实时握把战斗层的隔离、包络和事件回归，不访问音频设备。"""
import math
import unittest

import numpy as np

from event_fx import EventFX, rule_matches
from ww_combat_haptics import WWCombatHaptics, HOP, RATE
from ww_rules import HINT_RULES, hint_enabled


class CombatTests(unittest.TestCase):
    def setUp(self):
        self.engine = WWCombatHaptics()
        self.z = np.zeros(HOP, np.float32)
        self.t = np.arange(HOP) / RATE

    def tone(self, hz, amp=.5):
        return (amp * np.sin(2 * np.pi * hz * self.t)).astype(np.float32)

    def block(self, mode, t, x=None, **kw):
        x = self.z if x is None else x
        l, r = self.engine.step(x, -x, mode, t, **kw)
        for v in (l, r):
            self.assertEqual(v.dtype, np.float32)
            self.assertEqual(v.shape, (HOP,))
            self.assertTrue(np.isfinite(v).all())
            self.assertLessEqual(float(np.max(np.abs(v))), .920001)
        return l, r

    def test_idle_button_hold_and_no_cross_mode_replay(self):
        for mode in ('ground', 'other'):
            self.assertFalse(np.any(self.block(mode, 0.)[0]))
        e = self.engine
        e.on_button('square', True, 'ground', .1)
        self.assertFalse(np.any(self.block('other', .11)[0]))
        e.on_button('square', True, 'ground', .12)
        self.assertFalse(np.any(self.block('ground', .13)[0]))
        e.on_button('square', False, 'ground', .14)
        e.on_button('square', True, 'ground', .15)
        self.assertTrue(np.any(self.block('ground', .15)[0]))

    def test_mech_attacks_jet_overload_and_audio_weight(self):
        for key, mode, duration in [('square', 'ground', 80), ('triangle', 'ground', 120),
                                    ('R2', 'ground', 140), ('R1', 'ground', 130),
                                    ('circle', 'ground', 130), ('R2', 'overclock', 280)]:
            with self.subTest(key=key, mode=mode):
                peaks = []
                for x in (self.z, self.tone(4500)):
                    self.engine.reset()
                    self.engine.on_button(key, True, mode, 0.)
                    wave = np.concatenate([self.block(mode, i / 100, x)[0] for i in range(duration // 10 + 1)])
                    self.assertGreater(np.max(np.abs(wave[-2 * HOP:-HOP])), 1e-4)
                    self.assertFalse(np.any(wave[-HOP:]))
                    peaks.append(float(np.max(np.abs(wave))))
                self.assertGreater(peaks[1], 1.4 * peaks[0])

    def test_flight_smooth_thrust_and_exit(self):
        parts = [self.block('flight', i / 100, l2=0.)[0] for i in range(25)]
        a = np.max(np.abs(np.concatenate(parts[15:])))
        self.assertTrue(.055 < a < .063)
        parts += [self.block('flight', i / 100, l2=1.)[0] for i in range(25, 51)]
        b = np.max(np.abs(np.concatenate(parts[-10:])))
        self.assertTrue(.15 < b < .17)
        parts += [self.block('other', i / 100)[0] for i in range(51, 91)]
        self.assertFalse(np.any(parts[-1]))
        # 检查块边界及退出瞬间不存在载波相位跳变。
        self.assertLess(np.abs(np.diff(np.concatenate(parts))).max(), .002)

    def test_low_transient_armor_cooldown_and_background(self):
        bass = self.tone(80, .8)
        for i in range(30):
            self.block('ground', i / 100, bass)
        self.assertEqual(self.engine._last[0], 0.)
        for i in range(30, 50):
            self.block('ground', i / 100)
        self.assertTrue(np.any(self.block('ground', .50, bass)[0]))
        self.assertEqual(self.engine._last[0], .50)
        for i in range(51, 60):
            self.block('ground', i / 100, bass if i % 2 else self.z)
        self.assertEqual(self.engine._last[0], .50)

    def test_human_attacks_require_window_and_transient(self):
        for key, hz, window, index in [('square', 1500, .26, 1), ('triangle', 1700, .26, 1),
                                       ('circle', 6800, .24, 2), ('R1', 6800, .24, 2)]:
            with self.subTest(key=key):
                x = self.tone(hz)
                self.engine.reset()
                self.assertFalse(np.any(self.block('other', 0., x)[0]))
                self.engine.reset()
                self.engine.on_button(key, True, 'other', 0.)
                self.assertFalse(np.any(self.block('other', 0.)[0]))
                self.assertFalse(np.any(self.block('other', window + .01, x)[0]))
                self.engine.reset()
                self.engine.on_button(key, True, 'other', 0.)
                self.block('other', 0.)
                l, r = self.block('other', .10, x)
                self.assertTrue(np.any(l))
                self.assertFalse(np.array_equal(l, r))
                self.assertEqual(self.engine._last[index], .10)

    def test_gates_bad_input_and_bounded_polyphony(self):
        x = self.z.copy()
        x[:4] = (np.nan, np.inf, -np.inf, 1e30)
        self.engine.on_button('square', True, 'ground', 0.)
        self.assertFalse(np.any(self.block('ground', 0., x, enabled_mech=False)[0]))
        self.engine.reset()
        self.engine.on_button('square', True, 'other', 0.)
        self.assertFalse(np.any(self.block('other', 0., x, enabled_combat=False)[0]))
        for i in range(40):
            for key in ('square', 'circle', 'R2'):
                self.engine.on_button(key, False, 'overclock', i / 100)
                self.engine.on_button(key, True, 'overclock', i / 100)
            self.block('overclock', i / 100, x)
            self.assertLessEqual(len(self.engine._voices), 12)
        self.engine.reset()
        self.assertFalse(np.any(self.block('other', 2.)[0]))

    def test_new_rules_routing_and_disabled_config(self):
        items = [('resonance', 'enhanced_ready'), ('resonance', 'enhanced_cast'),
                 ('resonance', 'cast'), ('special_skill', 'ready'), ('special_skill', 'cast')]
        for fn, detail in items:
            name = fn + '_' + detail
            self.assertTrue(hint_enabled({}, name))
            self.assertFalse(hint_enabled({'ww_resonance_fx': False}, name))
            fx = EventFX({})
            valid = [r['name'] for r in fx.rules if rule_matches(r, 'ww', fn, detail)]
            self.assertEqual(valid, [name])
            self.assertEqual(fx.feed('ww', fn, detail), name)
            self.assertIsNone(fx.feed('ww', fn, detail))
            self.assertTrue(fx.voices)
            self.assertIsNone(EventFX({'ww_resonance_fx': False}).feed('ww', fn, detail))
            for voice in HINT_RULES[name]['grip']:
                self.assertTrue(0. < voice['amp'] <= 1.)


if __name__ == '__main__':
    unittest.main()
