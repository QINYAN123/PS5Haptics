"""v2.7 输入、握把与扬声器总装回归；不访问真实端点或启动游戏。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import ds_audio
import selfcheck
import takeover
import ps5_haptics_app as app
from button_haptics import ControlTracker
from ds_endpoint_guard import EndpointFixResult
from event_fx import EventFX, LightHint
from speaker_cue import EVENTS


class Integration(unittest.TestCase):
    def test_migration_preserves_existing_settings_and_respects_opt_out(self):
        keys = app.WW_V270_ENHANCEMENTS
        cfg = dict.fromkeys(keys, False)
        cfg.update(ww_defaults_ver=3, ww_mech_fx=False)
        app.migrate_config(cfg)
        self.assertEqual(cfg['ww_defaults_ver'], 5)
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

    def test_open_audio_clears_stale_state_and_reports_all_errors(self):
        runner = app.Runner(dict(app.DEFAULTS), Mock())
        runner.capture = ('system', '')
        runner.stats.update(pad_audio_warning='旧告警', pad_audio_error='旧错误')
        stream, out = Mock(), SimpleNamespace(endpoint_fix=EndpointFixResult('DualSense', channel_warning='单声道', error='通道 3'),
                                              endpoint_guard_error='复查未启动')
        with patch.object(app, 'rescan'), patch.object(runner, '_open_loopback', return_value=(Mock(), {}, stream)), \
                patch.object(app, 'HapticOut', return_value=out):
            self.assertIs(runner._open_audio()[-1], out)
            self.assertEqual(runner.stats['pad_audio_warning'], '单声道')
            self.assertEqual(runner.stats['pad_audio_error'], '通道 3；复查未启动')
            for x in ('单声道', '通道 3', '复查未启动'):
                self.assertIn(x, runner.log.call_args.args[0])
            out.endpoint_fix = out.endpoint_guard_error = None
            runner._open_audio()
            self.assertEqual((runner.stats['pad_audio_warning'], runner.stats['pad_audio_error']), ('', ''))

    def test_changed_warning_bypasses_throttle_and_quiet_scan_clears(self):
        guard, log, stats = Mock(), Mock(), {}
        guard.last_result = None
        def poll(at, name, *, auto_virtual, **kwargs):
            self.assertTrue(auto_virtual)
            if at == 53:  # 等待线程返回，不能提前清除错误。
                return None
            if at == 54:
                guard.last_result = EndpointFixResult(name, checked=True)
                return None
            return EndpointFixResult(name, fixed=True, channel_warning='单声道', error='驱动错误' if at > 50 else '')
        guard.poll.side_effect = poll
        stamp = 49.
        for t in (50, 51, 52, 53, 54):
            stamp = app._poll_endpoint(guard, t, 'DualSense', None, True, stats, log, stamp, native=True)
            if t < 54:
                self.assertEqual(stats['pad_audio_warning'], '单声道')
            if 51 <= t < 54:
                self.assertEqual(stats['pad_audio_error'], '驱动错误')
        self.assertEqual(stats['pad_audio_fixed'], 3)
        self.assertEqual(log.call_count, 3)
        self.assertEqual(stamp, 54)
        self.assertEqual((stats['pad_audio_warning'], stats['pad_audio_error']), ('', ''))

    def test_grip_sanitization_and_atomic_output_peaks(self):
        with patch.object(ds_audio, 'find_dualsense_output', return_value={'index': 7, 'name': 'DualSense'}), \
                patch.object(ds_audio, 'pa_open'):
            out = ds_audio.HapticOut(Mock(), auto_unmute=False)
        l = np.full(960, .80, np.float32)
        r = np.full(960, -.65, np.float32)
        l[200:203] = np.nan, np.inf, -np.inf
        r[300] = np.nan
        out.feed(l, r)
        self.assertFalse(np.isfinite(l[200:203]).any())  # 不修改输入缓冲区。
        self.assertEqual(out.take_output_peaks(), (0., 0.))  # 写入环形队列还不算送出。
        data, _ = out._callback(None, 480, None, 0)
        decoded = np.frombuffer(data, np.float32).reshape(-1, 4)
        self.assertTrue(np.isfinite(decoded).all())
        np.testing.assert_array_equal(decoded[200:203, 2], 0.)
        self.assertEqual(decoded[300, 3], 0)
        self.assertFalse(decoded[:, :2].any())
        self.assertEqual(out.grip_invalid_samples, 4)
        self.assertAlmostEqual(out.last_grip_peak, .8)
        self.assertAlmostEqual(out.take_output_peaks()[1], .8)
        self.assertEqual(out.take_output_peaks(), (0., 0.))
        self.assertAlmostEqual(out.last_grip_peak, .8)
        self.assertEqual(out.grip_invalid_samples, 4)
        blocks = iter([(.93, .2), (.1, .74), (0., 0.)])
        def fake_pull(n):
            a, b = next(blocks)
            return np.tile(np.array([a, 0., 0., -b], np.float32), (n, 1))
        out._pull_frames = fake_pull
        for i in range(3):
            out._callback(None, 480, None, 0)
        spk, grip = out.take_output_peaks()
        self.assertAlmostEqual(spk, .93)
        self.assertAlmostEqual(grip, .74)
        self.assertEqual(out.last_grip_peak, 0.)
        out.failure = OSError()
        out.close()

    def test_speaker_info_translations_and_warning_priority(self):
        import i18n
        import ui_scifi as ui
        key = '手柄音频异常'
        self.assertIn(key, {row[0] for row in i18n.T})
        lang = i18n.LANG
        self.addCleanup(i18n.set_lang, lang)
        for target in ('zh', 'zh-TW', 'en', 'ja', 'ko'):
            i18n.set_lang(target)
            label = i18n.tr(key)
            for status in ('pad_audio_warning', 'pad_audio_error'):
                self.assertEqual(ui._speaker_info('USB', .9, {status: '故障'}), ('USB  ·  ' + label, ui.AMBER))
            self.assertEqual(ui._speaker_info('USB', .9, {}), ('USB', ui.CYAN))
            self.assertEqual(ui._speaker_info('USB', 0., {}), ('USB', ui.DIM))
        self.assertEqual(len({row[0] for row in i18n.T if row[0] == key}), 1)

    def test_grip_output_disabled_in_all_modes(self):
        a = np.array([.2, -.8], float)
        b = a * 2
        for pair in (takeover.fuse(a, b, b, a, 1., '关闭'), app._normal_mode_haptics(a, b, '关闭')):
            for side in pair:
                self.assertEqual(side.dtype, np.float32)
                self.assertFalse(side.any())
                self.assertEqual(side.shape, a.shape)
        np.testing.assert_array_equal(a, [.2, -.8])
        for mode in ('纯用游戏', '叠加', '替换'):
            self.assertIs(app._normal_mode_haptics(a, b, mode)[0], a)

    def test_health_report_filters_non_sony_and_bluetooth(self):
        ep = dict(name='DualSense', is_virtual=False, is_edge=False, muted=True, master_volume=.4,
                  channel_volumes=[1., 1., 0., 0.], mix_channels=2, mix_rate=44100, session_muted=False,
                  session_volume=1., session_channels=[1.], error='', sony_usb=False)
        with patch('ds_endpoint_guard.inspect_dualsense_audio') as inspect_audio, \
                patch('ds_endpoint_guard.ensure_dualsense_ready') as forbid:
            for hid, sony, virtual in ((False, False, False), (False, True, True), (False, True, False),
                                      (True, False, False), (True, True, True), (True, True, None),
                                      (True, True, False)):
                out, problems = [], []
                inspect_audio.return_value = dict(endpoints=[dict(ep, sony_usb=sony, is_virtual=virtual)],
                                                 mono_audio=True, error='')
                selfcheck._pad_audio_health(out, problems, hid)
                self.assertTrue(any('44100' in x and '100%/100%/0%/0%' in x for x in out))
                self.assertEqual(any('被静音' in x for x in problems), hid and sony)
                self.assertEqual(any('单声道' in x for x in problems), bool(hid and sony and virtual is False))
            # 空名物理 Sony 端点应显示可读兜底名称与角色，避免出现裸冒号前缀。
            out, problems = [], []
            inspect_audio.return_value = dict(endpoints=[dict(ep, name='', sony_usb=True, is_virtual=False)],
                                             mono_audio=False, error='')
            selfcheck._pad_audio_health(out, problems, True)
            self.assertTrue(any('未命名手柄音频端点（物理）：' in x for x in out))
            self.assertTrue(any(x.startswith('未命名手柄音频端点（物理）：') for x in problems))
            forbid.assert_not_called()
        self.assertTrue({'auto_unmute_pad', 'ww_combat_fx', 'ww_resonance_fx', 'ww_mech_fx'} <= set(selfcheck.CFG_KEYS))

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

    def test_virtual_guard_requires_native_mode_and_missing_tap_for_discovery(self):
        guard, log = Mock(last_result=None), Mock()
        guard.poll.return_value = None
        tap = SimpleNamespace(source='虚拟 DualSense')
        for native, obj, expected_name, auto in (
                (False, None, None, False), (False, tap, None, False), (True, None, None, True),
                (True, tap, tap.source, False), (True, SimpleNamespace(source=''), None, False)):
            with self.subTest(native=native, tap=obj):
                app._poll_endpoint(guard, 1., 'DualSense', obj, True, {}, log, 0., native=native)
                guard.poll.assert_called_with(1., 'DualSense', virtual_name=expected_name, interval=3., auto_virtual=auto)
        app._poll_endpoint(guard, 2., 'DualSense', None, True, {}, log, 0.)
        guard.poll.assert_called_with(2., 'DualSense', virtual_name=None, interval=3., auto_virtual=False)
        app._poll_endpoint(guard, 3., 'DualSense', None, False, {}, log, 0., native=True)
        guard.poll.assert_called_with(3., None, virtual_name=None, interval=3., auto_virtual=False)

    def test_periodic_fix_is_reported_and_disabled_work_is_invalidated(self):
        log = Mock()
        guard = Mock()
        fix = EndpointFixResult('DualSense', checked=True, fixed=True, actions=['已取消静音'])
        guard.poll.side_effect = [fix, fix, None, None]
        stats = {}
        tap = SimpleNamespace(source='虚拟 DualSense')
        stamp = app._poll_endpoint(guard, 50., 'DualSense', tap, True, stats, log, 0., native=True)
        guard.poll.assert_called_with(50., 'DualSense', virtual_name=tap.source, interval=3., auto_virtual=False)
        self.assertEqual(stamp, 50.)
        app._poll_endpoint(guard, 53., 'DualSense', tap, True, stats, log, stamp, native=True)
        self.assertEqual(stats['pad_audio_fixed'], 2)
        log.assert_called_once()
        for name, enabled in [('DualSense', False), ('主音箱', True)]:
            app._poll_endpoint(guard, 56., name, tap, enabled, stats, log, stamp)
            guard.poll.assert_called_with(56., None, virtual_name=None, interval=3., auto_virtual=False)

    def test_verified_game_direct_session_is_not_proof_of_native_sound(self):
        tap = Mock()
        for mode, quiet in [('特殊事件', '特殊事件'), ('仅技能提示音', '特殊事件')]:
            tap.sounding.return_value = False
            self.assertEqual(app._effective_speaker(mode, False, tap, True, False, app.WW_EXE, True), quiet)
            self.assertEqual(app._effective_speaker(mode, False, tap, False, False, 'other.exe', True), '游戏接管')
            tap.sounding.return_value = True
            self.assertEqual(app._effective_speaker(mode, False, tap, True, False, app.WW_EXE, True), '游戏原生')
            tap.sounding.assert_called_with(.7)
        self.assertEqual(app.GAME_PROFILES[app.WW_EXE]['rumble_scale'], 1.)

    def test_custom_wav_event_mapping_no_voice_window(self):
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
                self.assertIn(cue, EVENTS)
                m = Mock()
                app._skill_speaker(m, key, 20., '特殊事件', {}, True)
                m.trigger_cue.assert_called_once_with(cue, 20.)
                m.trigger_cast.assert_not_called()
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


class CombatGateAndControls(unittest.TestCase):
    def setUp(self):
        from voice_gate import GameSoundGate
        self.gate = GameSoundGate()
        self.t = np.arange(480) / 48000
        rng = np.random.default_rng(403)
        self.drum = rng.normal(0, .045, 480) * np.exp(-np.arange(480) / 120)
        self.slash = rng.normal(0, .15, 480)

    def music(self, hop):
        t = self.t + hop * .01
        return sum(.06 * np.sin(2 * np.pi * f * t) for f in (110, 330, 550)) + (self.drum if hop % 40 == 0 else 0.)

    def prime(self):
        for hop in range(240):
            b = self.music(hop)
            self.gate.gain(b, b)

    def test_sustained_combo_and_one_sided_heavy_do_not_train_background(self):
        self.prime()
        background = self.gate.background.copy()
        for hop in range(240, 410):
            b = self.music(hop)
            hit = self.slash if hop < 315 else .36 * np.sin(2 * np.pi * 90 * (self.t + hop * .01))
            self.assertEqual(self.gate.gain(b + hit, b - hit, attack=True), 1., hop)
            self.assertTrue(np.all(self.gate.background <= background + 1e-12), hop)
            background = self.gate.background.copy()
        tail = [self.gate.gain(self.music(h), self.music(h)) for h in range(410, 465)]
        self.assertTrue(all(x == 0. for x in tail[25:]))

    def test_held_button_over_music_never_opens_even_after_long_decay(self):
        self.prime()
        for hop in range(240, 1100):
            b = self.music(hop)
            self.assertEqual(self.gate.gain(b, b, attack=True), 0., hop)
        # 松手后也不能把同一段鼓点当成新音效。
        for hop in range(1100, 1185):
            b = self.music(hop)
            self.assertEqual(self.gate.gain(b, b), 0., hop)

    def test_attack_at_start_does_not_train_or_restore_combat_as_background(self):
        for _ in range(25):
            self.gate.gain(self.slash, -self.slash, attack=True)
        self.assertFalse(self.gate.background.any())
        z = self.slash * 0.
        self.gate.gain(z, z)
        self.assertFalse(self.gate.background.any())

    def test_unpressed_broadband_and_isolated_heavy_hit_still_pass(self):
        self.prime()
        for hop in range(240, 335):
            b = self.music(hop)
            hit = self.slash if hop == 251 else (.45 * np.sin(2 * np.pi * 150 * self.t) if hop == 300 else 0.)
            g = self.gate.gain(b + hit, b - hit)
            if hop in (251, 300):
                self.assertEqual(g, 1., hop)
            if 278 <= hop < 300 or hop >= 327:
                self.assertEqual(g, 0., hop)

    def test_nan_inf_silence_decay_and_mild_music_swell_hardening(self):
        self.prime()
        # 1) NaN / Inf 异常采样绝不毒化背景模型，随后真实战斗音效仍可开门。
        bad = self.music(240).copy()
        bad[10] = np.nan
        bad[20] = np.inf
        self.assertTrue(np.isfinite(self.gate.gain(bad, bad, attack=True)))
        self.assertTrue(np.isfinite(self.gate.background).all())
        b = self.music(241)
        self.assertEqual(self.gate.gain(b + self.slash, b - self.slash, attack=True), 1.)

        # 2) 长按跨越 5 秒静音后松手，不会把 5 秒前的旧高包络写回 background。
        from voice_gate import GameSoundGate
        g2 = GameSoundGate()
        for hop in range(240):
            m = self.music(hop) * 2.0
            g2.gain(m, m)
        peak_before = float(g2.background.max())
        z = np.zeros(480, np.float32)
        for _ in range(500):
            g2.gain(z, z, attack=True)
        g2.gain(z, z, attack=False)
        self.assertLess(float(g2.background.max()), peak_before * 0.25)

        # 3) 低音量非静音场景（如 -46 dBFS 环境底噪）长按 5 秒后松手，同样不会跳回旧高峰值。
        g_low = GameSoundGate()
        for hop in range(240):
            m = self.music(hop) * 2.0
            g_low.gain(m, m)
        peak_low_before = float(g_low.background.max())
        breeze = np.full(480, 0.005, np.float32) * np.sin(2 * np.pi * 220 * self.t)
        for _ in range(500):
            g_low.gain(breeze, breeze, attack=True)
        g_low.gain(breeze, breeze, attack=False)
        self.assertLess(float(g_low.background.max()), peak_low_before * 0.25)

        # 4) 纯稳态音乐轻度渐强 (+1.1 dB) 在按住键时不误开闸。
        g3 = GameSoundGate()
        for hop in range(240):
            m = self.music(hop)
            g3.gain(m, m)
        swell = [g3.gain(self.music(h) * 1.13, self.music(h) * 1.13, attack=True) for h in range(240, 320)]
        self.assertEqual(max(swell), 0.)

    def test_held_and_release_edges_include_analog_hysteresis(self):
        c = ControlTracker()
        self.assertIs(c.combat_held, False)
        r = bytearray(64)
        r[1:5] = bytes([128]) * 4
        r[8], r[33], r[37] = 8, 128, 128
        with patch('button_haptics.time.monotonic') as clock:
            for name, byte, down, up in (('square', 8, 24, 8), ('cross', 8, 40, 8),
                                         ('circle', 8, 72, 8), ('triangle', 8, 136, 8),
                                         ('L1', 9, 1, 0), ('R1', 9, 2, 0),
                                         ('L2', 5, 150, 100), ('R2', 6, 150, 100)):
                with self.subTest(name=name):
                    c.update(r)
                    clock.return_value = 1.
                    r[byte] = down
                    c.update(r)
                    self.assertTrue(c.combat_held)
                    self.assertEqual(c.last_action, 1.)
                    for _ in range(8):
                        if byte in (5, 6):
                            r[byte] = 101
                        c.update(r)
                    clock.return_value = 2.
                    r[byte] = up
                    c.update(r)
                    self.assertIs(c.combat_held, False)
                    self.assertEqual(c.last_action, 2.)
                    self.assertEqual(c.drain_named(), [(name, True, 1.), (name, False, 2.)])
                    self.assertEqual([x[-1] for x in c.drain()], [True, False])

    def test_fast_path_keeps_stick_finger_dpad_and_overlapping_buttons(self):
        c = ControlTracker()
        r = bytearray(64)
        r[1:5] = bytes([128]) * 4
        r[8], r[6], r[33], r[37] = 24, 180, 128, 128
        c.update(r)
        self.assertTrue(c.combat_held)
        self.assertEqual((c.drain(), c.drain_named()), ([], []))
        initial = c.prev
        for _ in range(5):
            c.update(r)
            self.assertIs(c.prev, initial)
        r[8], r[3], r[33] = 2, 255, 0
        c.update(r)
        self.assertTrue(c.combat_held)
        self.assertEqual(c.drain(), [('button', 'R', 'face', False), ('button', 'L', 'dpad', True),
                                     ('touch', 'both', 'small', True), ('stick', 'R', 'stick', True)])
        r[3], r[33], r[37] = 128, 1, 3
        c.update(r)
        self.assertEqual(c.drain(), [('touch', 'both', 'small', True)])
        self.assertFalse(c.stick['R'])
        r[6], r[8], r[37] = 100, 8, 128
        c.update(r)
        self.assertFalse(c.combat_held)
        self.assertEqual(c.drain(), [('button', 'L', 'dpad', False), ('trigger', 'R', 'trigger', False)])
        self.assertEqual(c.prev['fingers'], (True, False))
        self.assertEqual([v[:2] for v in c.drain_named()], [('square', False), ('R2', False)])


if __name__ == '__main__':
    unittest.main()
