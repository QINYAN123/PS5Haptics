"""v2.7 输入、握把与扬声器总装回归；不访问真实端点或启动游戏。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import ps5_haptics_app as app
from button_haptics import ControlTracker
from ds_endpoint_guard import EndpointFixResult
from event_fx import EventFX, LightHint
from speaker_cue import CUE_PRESETS, TargetedSpeakerMixer


class Integration(unittest.TestCase):
    def test_migration_preserves_existing_settings_and_respects_opt_out(self):
        keys = app.WW_V270_ENHANCEMENTS
        cfg = dict.fromkeys(keys, False)
        cfg.update(ww_defaults_ver=3, ww_mech_fx=False)
        app.migrate_config(cfg)
        self.assertEqual(cfg['ww_defaults_ver'], 4)
        self.assertTrue(all(cfg[k] is True for k in keys))
        self.assertIs(cfg['ww_mech_fx'], False)
        cfg.update(dict.fromkeys(keys, False))
        self.assertTrue(all(app.migrate_config(cfg)[k] is False for k in keys))

    def test_named_edges_do_not_consume_clicks_or_replay_holds(self):
        track = ControlTracker()
        r = bytearray([1, 128, 128, 128, 128, 0, 0, 0, 8, 0, 0])
        track.update(r)
        for pressed in (True, True, False):
            r[8], r[9] = (248, 3) if pressed else (8, 0)
            r[5] = r[6] = 155 if pressed else 0
            track.update(r)
        names = track.drain_named()
        self.assertEqual(len(names), 16)
        for key in ('square', 'triangle', 'circle', 'cross', 'R1', 'L1', 'L2', 'R2'):
            self.assertEqual([edge for name, edge, stamp in names if name == key], [True, False])
        self.assertEqual(sorted(e[2] for e in names), [e[2] for e in names])
        legacy = track.drain()
        self.assertEqual(len(legacy), 16)
        self.assertTrue(all(len(event) == 4 for event in legacy))
        self.assertFalse(track.drain_named())

    def test_open_audio_single_guard_and_failure_before_handoff(self):
        runner = app.Runner(dict(app.DEFAULTS, auto_unmute_pad=False), Mock())
        runner.capture = ('system', '')
        backend, stream, out = Mock(), Mock(), Mock()
        out.endpoint_fix = None
        with patch.object(app, 'rescan'), patch.object(runner, '_open_loopback', return_value=(backend, {}, stream)), \
                patch.object(app, 'HapticOut', return_value=out) as factory, \
                patch.object(app, 'pa_end') as end, patch.object(app, 'close_stream') as close:
            self.assertIs(runner._open_audio()[-1], out)
            self.assertFalse(factory.call_args.kwargs['auto_unmute'])
            self.assertFalse(factory.call_args.kwargs['start_guard'])
            out.close.assert_not_called()
            end.assert_not_called()
            runner.cfg['auto_unmute_pad'] = True
            out.endpoint_fix = EndpointFixResult('DualSense', fixed=True)
            runner.log.side_effect = RuntimeError('log failed')
            with self.assertRaisesRegex(RuntimeError, 'log failed'):
                runner._open_audio(prefer_edge=True)
            self.assertTrue(factory.call_args.kwargs['auto_unmute'])
            self.assertFalse(factory.call_args.kwargs['start_guard'])
            out.close.assert_called_once()
            close.assert_called_once_with(stream)
            end.assert_called_once_with(backend)

    def test_arrival_time_and_deferred_combat_edges(self):
        from collections import deque
        q = app._AudioQueue()
        with patch.object(app.time, 'monotonic', side_effect=[1., 1.1]):
            q.put_nowait('endpoint')
            q.put_nowait(('tag', 'game', 'samples'))
        self.assertEqual(q.get_nowait(), 'endpoint')
        self.assertEqual(q.arrival, 1.)
        engine = app.WWCombatHaptics()
        edges = deque([('square', True, 1.05)])
        z = np.zeros(app.HOP, np.float32)
        sound = np.sin(np.arange(app.HOP) * 2 * np.pi * 3000 / app.RATE).astype(np.float32)
        def mix(t, x):
            return app._mix_combat(engine, z, z, x, x, 'other', t, {}, (0., 0.), edges)[0]
        self.assertFalse(mix(q.arrival - .01, sound).any())
        self.assertEqual(len(edges), 1)
        q.get_nowait()
        self.assertEqual(q.arrival, 1.1)
        for t in np.arange(1., 1.085, .01):
            mix(t, z)
        self.assertFalse(edges)
        self.assertTrue(mix(q.arrival - .01, sound).any())

    def test_periodic_fix_is_reported_and_disabled_work_is_invalidated(self):
        log = Mock()
        guard = Mock()
        fix = EndpointFixResult('DualSense', checked=True, fixed=True, actions=['已取消静音'])
        guard.poll.side_effect = [fix, fix, None, None]
        stats = {}
        tap = SimpleNamespace(source='虚拟 DualSense')
        stamp = app._poll_endpoint(guard, 50., 'DualSense', tap, True, stats, log, 0.)
        guard.poll.assert_called_with(50., 'DualSense', virtual_name=tap.source, interval=3.)
        self.assertEqual(stamp, 50.)
        app._poll_endpoint(guard, 53., 'DualSense', tap, True, stats, log, stamp)
        self.assertEqual(stats['pad_audio_fixed'], 2)
        log.assert_called_once()
        for name, enabled in [('DualSense', False), ('主音箱', True)]:
            app._poll_endpoint(guard, 56., name, tap, enabled, stats, log, stamp)
            guard.poll.assert_called_with(56., None, virtual_name=None, interval=3.)

    def test_verified_game_direct_session_is_not_proof_of_native_sound(self):
        tap = Mock()
        for mode, quiet in [('特殊事件', '特殊事件'), ('仅技能提示音', '技能提示音')]:
            tap.sounding.return_value = False
            self.assertEqual(app._effective_speaker(mode, False, tap, True, False, app.WW_EXE, True), quiet)
            self.assertEqual(app._effective_speaker(mode, False, tap, False, False, 'other.exe', True), '游戏接管')
            tap.sounding.return_value = True
            self.assertEqual(app._effective_speaker(mode, False, tap, True, False, app.WW_EXE, True), '游戏原生')
            tap.sounding.assert_called_with(.7)
        self.assertEqual(app.GAME_PROFILES[app.WW_EXE]['rumble_scale'], 1.)

    def test_audible_cues_and_verified_voice_window_mapping(self):
        expected = {
            ('liberation', 'cast'): ('liberation_cast', 'liberation'),
            ('liberation', 'ready'): ('liberation_ready', None),
            ('echo', 'cast'): ('echo_cast', 'echo'), ('echo', 'ready'): ('echo_ready', None),
            ('forte', 'release'): ('forte_release', 'forte'),
            ('concerto_ready', 'ready'): ('concerto_ready', None),
            ('resonance', 'enhanced_ready'): ('resonance_enhanced_ready', None),
            ('resonance', 'enhanced_cast'): ('resonance_enhanced_cast', 'resonance_enhanced'),
            ('resonance', 'cast'): ('resonance_cast', None),
            ('special_skill', 'ready'): ('special_skill_ready', None),
            ('special_skill', 'cast'): ('special_skill_cast', 'special_skill'),
        }
        for key, (cue, voice) in expected.items():
            with self.subTest(event=key):
                self.assertIn(cue, CUE_PRESETS)
                m = Mock()
                app._skill_speaker(m, key, 20., '特殊事件', {}, True)
                m.trigger_cue.assert_called_once_with(cue, 20.)
                if voice:
                    m.trigger_cast.assert_called_once_with(voice, 20.)
                else:
                    m.trigger_cast.assert_not_called()
                real = TargetedSpeakerMixer()
                app._skill_speaker(real, key, 20., '仅技能提示音', {}, True)
                self.assertFalse(real.voice.window_open)
                wave = real.cue.render(app.HOP * 10)
                self.assertGreater(np.max(np.abs(wave)), .05)
                muted = Mock()
                app._skill_speaker(muted, key, 20., '特殊事件', {}, False)
                self.assertEqual(muted.mock_calls, [])
                if key[0] in ('resonance', 'special_skill'):
                    app._skill_speaker(muted, key, 20., '特殊事件', {'ww_resonance_fx': False}, True)
                    self.assertEqual(muted.mock_calls, [])

    def test_resonance_light_does_not_cut_native_led(self):
        for key, color in [('special_skill_ready', (42, 212, 240)), ('resonance_enhanced_ready', (242, 188, 46))]:
            h = LightHint()
            h.begin(key, 2., (1, 2, 3), 3.)
            self.assertIsNone(h.restore)
            h.begin(key, 3., (1, 2, 3))
            self.assertEqual(h.color, color)
            fx = EventFX(app.DEFAULTS)
            fn, detail = ('special_skill', 'ready') if key[0] == 's' else ('resonance', 'enhanced_ready')
            self.assertEqual(fx.feed('ww', fn, detail), key)

    def test_combat_gate_never_feeds_bike_blank_menu_or_native_only(self):
        v = SimpleNamespace(after_bike=False, blank_frame=False, scene=app.Scene.COMBAT)
        def allowed(mode='other', bike='other', fusion='叠加', cfg=None):
            return app._combat_allowed(v, True, True, bike, fusion, mode, cfg or {})
        self.assertTrue(allowed())
        self.assertTrue(allowed('flight'))
        self.assertFalse(allowed('flight', cfg={'ww_mech_fx': False}))
        self.assertFalse(allowed(cfg={'ww_combat_fx': False}))
        for x in ('bike', 'boost', 'air', 'unknown'):
            self.assertFalse(allowed(bike=x))
        self.assertFalse(allowed(fusion='纯用游戏'))
        v.blank_frame = True
        self.assertFalse(allowed())
        v.blank_frame = False
        v.scene = app.Scene.MENU_SUPPRESSED
        self.assertFalse(allowed())
        v.scene = app.Scene.COMBAT
        self.assertFalse(app._combat_allowed(v, True, False, 'other', '叠加', 'other', {}))

    def test_mech_and_human_blocks_reach_grips_with_safe_peaks(self):
        z = np.zeros(app.HOP, np.float32)
        for mode in ('ground', 'flight', 'overclock', 'other'):
            with self.subTest(mode=mode):
                eng = app.WWCombatHaptics()
                eng.on_button('square', True, mode, 10.)
                sound = (np.sin(np.arange(app.HOP) * .8) * .8).astype(np.float32)
                l, r = app._mix_combat(eng, z, z, sound, sound, mode, 10., {}, (0., 0.))
                self.assertGreater(max(abs(l).max(), abs(r).max()), 0.)
                self.assertTrue(np.isfinite(l).all() and np.isfinite(r).all())
                base = np.ones(app.HOP, np.float32)
                l, r = app._mix_combat(eng, base, base, sound, sound, mode, 10.01, {}, (1., 0.))
                self.assertLessEqual(max(abs(l).max(), abs(r).max()), 1.)
                eng.reset()
                l, r = app._mix_combat(eng, z, z, z, z, 'other', 11., {}, (0., 0.))
                self.assertFalse(np.any(l) or np.any(r))


if __name__ == '__main__':
    unittest.main()
