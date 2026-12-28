"""鸣潮 4.0 原生协同、配置迁移与更新界面回归。"""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

import about
import i18n
import pad_speaker
import ps5_haptics_app as app
import ui_scifi as ui
import updater
from ds_hid import effect_feedback, effect_off, effect_vibration, effect_zones
from event_fx import EventFX
from pad_input import ButtonMap
from ww_bike import BoostResistance, DIVE_EFFECT
from ww_rules import STATE_TRIGGERS
from xds import VirtualDualSense


OFF = effect_off()
GAME = effect_feedback(5)
SOUND = effect_vibration(3, 40)
READY = tuple(STATE_TRIGGERS[s][1] for s in 'LR')
GATES = {s: STATE_TRIGGERS[s][2] for s in 'LR'}
CLEAR = dict.fromkeys('LR')


class Triggers(unittest.TestCase):
    def resolve(self, game=(OFF, OFF), mode='自动', bindings=None, **changes):
        mapping = ButtonMap(bindings or {})
        physical = mapping.trigger_effects(*game)
        kw = dict(control=READY, ov=mapping.trigger_effects(*READY), ready_gates=GATES,
                  side_off=(False, False), ours=lambda i: SOUND, caps_has_trigger=True)
        kw.update(changes)
        return app.resolve_native_triggers(mode, physical, physical, mapping, **kw)

    def test_independent_sides(self):
        for side in (0, 1):
            game = [OFF, OFF]
            game[side] = GAME
            effects, gates, sources = self.resolve(game)
            self.assertEqual(effects[side], GAME)
            self.assertIsNone(gates['LR'[side]])
            self.assertEqual(sources[side], 'native')
            other = 1 - side
            self.assertEqual(effects[other], READY[other])
            self.assertEqual(gates['LR'[other]], GATES['LR'[other]])

    def test_native_and_idle(self):
        for mode in ('自动', '叠加'):
            self.assertEqual(self.resolve((GAME, GAME), mode), ((GAME, GAME), CLEAR, ('native', 'native')))
            self.assertEqual(self.resolve(mode=mode), (READY, GATES, ('enhance', 'enhance')))
        self.assertEqual(self.resolve(control=(OFF, READY[1]))[0], READY)
        self.assertEqual(self.resolve(control=None, ov=(SOUND, READY[1]))[1], dict(L=None, R=170))

    def test_disabled_and_pure(self):
        disabled = (True, False)
        self.assertEqual(self.resolve((GAME, GAME), '关闭')[:2], ((OFF, OFF), CLEAR))
        self.assertEqual(self.resolve((GAME, OFF), '纯用游戏', side_off=disabled)[:2], ((GAME, OFF), CLEAR))
        self.assertEqual(self.resolve((GAME, OFF), side_off=disabled)[:2], ((OFF, READY[1]), dict(L=None, R=170)))

    def test_audio_fallback(self):
        kw = dict(control=None, ov=(None, None))
        self.assertEqual(self.resolve(**kw)[2], ('off', 'off'))
        self.assertEqual(self.resolve(caps_has_trigger=False, **kw)[2], ('audio', 'audio'))
        self.assertEqual(self.resolve((GAME, OFF), caps_has_trigger=False, **kw)[2], ('native', 'off'))
        self.assertEqual(self.resolve((GAME, OFF), '叠加', **kw)[2], ('native', 'audio'))

    def test_swap_preserves_logical_gate(self):
        swap = {'L2': 'R2', 'R2': 'L2'}
        self.assertEqual(self.resolve((GAME, OFF), bindings=swap)[:2], ((READY[1], GAME), dict(L=None, R=170)))
        self.assertEqual(self.resolve(bindings=swap, side_off=(True, False))[:2],
                         ((OFF, READY[0]), dict(L=145, R=None)))
        self.assertEqual(self.resolve(bindings={'L2': 'L1'})[1], dict(L=None, R=170))

    def test_mid_pull_native_takeover(self):
        pad = VirtualDualSense()
        pad.gate = dict(GATES)
        report = bytearray(64)
        report[5:7] = bytes((90, 120))
        self.assertEqual(pad._apply_gate(report)[5:7], bytes(2))
        pad.gate = self.resolve((GAME, OFF))[1]
        app.release_native_gates(pad, ('L',))
        self.assertEqual(pad._apply_gate(report)[5:7], bytes((90, 0)))

    def test_bike(self):
        boost = BoostResistance()
        base = boost.effect(True, 1, 1)
        boost.energy, boost.last_audio = .1, 1.
        strong = boost.effect(True, 1, 1)
        self.assertNotEqual(base, strong)
        dive = effect_zones(DIVE_EFFECT)
        for mode in ('air', 'boost'):
            kw = dict(bike_mode=mode, bike_right=strong, dive=dive)
            self.assertEqual(self.resolve((GAME, GAME), **kw)[:2], ((GAME, strong), CLEAR))
            self.assertEqual(self.resolve(**kw)[0], (dive if mode == 'air' else OFF, strong))
            self.assertEqual(self.resolve(bindings={'L2': 'L1'}, **kw)[0], (OFF, strong))

    def test_ghost_resistance_cleared_and_non_ww_debounce(self):
        mapping = ButtonMap({})
        # 鸣潮：原生 L2 从 0x22 回到空闲，stabilize 仍返回旧效果，但 resolve 切到 enhance 后 native_phys 应复位
        native_phys = [GAME, OFF]
        stab_l = app.stabilize_native_trigger(OFF, native_phys[0], pressed=False, press_gate=True)
        stab_r = app.stabilize_native_trigger(OFF, native_phys[1], pressed=False, press_gate=True)
        self.assertEqual(stab_l, GAME)
        native_phys = [stab_l, stab_r]
        effects, _, sources = app.resolve_native_triggers(
            '自动', (OFF, OFF), native_phys, mapping, (False, False), lambda i: SOUND,
            control=(OFF, OFF), ov=(None, None), ready_gates=GATES,
            game_trig=False, caps_has_trigger=True, ww=True)
        self.assertEqual(effects, (OFF, OFF))
        self.assertEqual(sources, ('off', 'off'))
        native_phys = [native_phys[i] if sources[i] == 'native' else OFF for i in (0, 1)]
        self.assertEqual(native_phys, [OFF, OFF])
        # 随后游戏发 0x26 且未按压，不得复活旧的 GAME 阻力
        after = app.stabilize_native_trigger(effect_vibration(4, 50), native_phys[0], pressed=False, press_gate=True)
        self.assertEqual(after, OFF)

        # 非鸣潮原生游戏：自动模式且无覆盖时，0x22 <-> 0x05 抖动继续保持 native_phys 防抖
        effects, gates, sources = app.resolve_native_triggers(
            '自动', (OFF, OFF), (GAME, OFF), mapping, (False, False), lambda i: SOUND,
            control=None, ov=(None, None), ready_gates={},
            game_trig=False, caps_has_trigger=True, ww=False)
        self.assertEqual((effects, gates, sources), ((GAME, OFF), CLEAR, ('native', 'off')))
        # 另一侧仍在发原生扳机时，即使 caps_has_trigger 为 False 也保持防抖
        effects, _, sources = app.resolve_native_triggers(
            '自动', (OFF, GAME), (GAME, GAME), mapping, (False, False), lambda i: SOUND,
            control=None, ov=(None, None), ready_gates={},
            game_trig=True, caps_has_trigger=False, ww=False)
        self.assertEqual((effects, sources), ((GAME, GAME), ('native', 'native')))
        # 非鸣潮有事件覆盖 ov 时，增强优先而不是继续保持旧防抖
        effects, _, sources = app.resolve_native_triggers(
            '自动', (OFF, OFF), (GAME, OFF), mapping, (False, False), lambda i: SOUND,
            control=None, ov=(SOUND, None), ready_gates={},
            game_trig=False, caps_has_trigger=True, ww=False)
        self.assertEqual((effects, sources), ((SOUND, OFF), ('enhance', 'off')))

    def test_stuck_guard_scope(self):
        self.assertEqual(app.stuck_guard_target(True, app.WW_EXE, 'other'), app.WW_EXE)
        self.assertIsNone(app.stuck_guard_target(True, app.WW_EXE, 'boost'))
        self.assertIsNone(app.stuck_guard_target(True, 'spider-man.exe', 'other'))
        self.assertIsNone(app.stuck_guard_target(False, app.WW_EXE, 'other'))

    def test_overlay_control_triggers(self):
        mapping = ButtonMap({})
        self.assertEqual(app.resolve_overlay_triggers((READY[0], OFF), mapping, (False, False)),
                         (READY[0], OFF))
        self.assertEqual(app.resolve_overlay_triggers((READY[0], READY[1]), mapping, (True, False)),
                         (OFF, READY[1]))
        swap = ButtonMap({'L2': 'R2', 'R2': 'L2'})
        self.assertEqual(app.resolve_overlay_triggers((READY[0], OFF), swap, (False, False)),
                         (OFF, READY[0]))
        src = Path(app.__file__).read_text('utf-8')
        self.assertIn('elif control_triggers is not None:', src)

    def test_gate_transition_order(self):
        pad = VirtualDualSense()
        pad.gate = {'L': None, 'R': 170}
        events = []
        current_bypass = ('L',)

        def set_bypass(val):
            nonlocal current_bypass
            current_bypass = val
            events.append(('bypass', val))

        class TrackingPad:
            def __init__(self, inner):
                self._inner = inner

            @property
            def gate(self):
                return self._inner.gate

            @gate.setter
            def gate(self, val):
                self._inner.gate = val
                events.append(('gate', dict(val)))

        # L 从原生放行切回 gate，R 从 gate 切到原生放行
        app.transition_gate_state(TrackingPad(pad), {'L': 145, 'R': None}, current_bypass, ('R',), set_bypass)
        self.assertEqual(events, [
            ('bypass', ()),
            ('gate', {'L': 145, 'R': None}),
            ('bypass', ('R',)),
        ])
        self.assertEqual(pad.gate, {'L': 145, 'R': None})
        self.assertEqual(current_bypass, ('R',))


class Audio(unittest.TestCase):
    def test_sessions_and_com(self):
        class FakeDev:
            def __init__(self, dev_id):
                self._id = dev_id

            def GetId(self):
                return self._id

        pad_dev = FakeDev('{pad-1}')
        other_dev = FakeDev('{spk-1}')
        with (patch.object(pad_speaker.comtypes, 'CoInitializeEx') as init,
              patch.object(pad_speaker.comtypes, 'CoUninitialize') as close,
              patch.object(pad_speaker.comtypes, 'CoCreateInstance', return_value=object()),
              patch.object(pad_speaker, '_default_render_info', return_value=('{spk-1}', 'Speakers')) as default_ep,
              patch('ds_audio._endpoint_flags', return_value=(False, False)) as flags,
              patch.object(pad_speaker, 'render_endpoints', return_value=[('pad', pad_dev), ('other', other_dev)]) as devices,
              patch('audio_sessions.playing') as sessions):
            probe = lambda: pad_speaker.game_on_real_pad(app.WW_EXE, 'pad')
            # 默认输出为普通音箱且游戏直写物理真手柄 -> True，且仅单次枚举
            sessions.return_value = [(.011, 3, app.WW_EXE.upper())]
            self.assertTrue(probe())
            init.assert_called_once_with(pad_speaker.comtypes.COINIT_MULTITHREADED)
            self.assertEqual(devices.call_count, 1)
            flags.assert_called_once_with(pad_dev, 'pad')
            sessions.assert_called_once_with(pad_dev)
            # 静音阈值以下 -> False
            sessions.return_value = [(.01, 1, app.WW_EXE), (1., 2, 'other.exe')]
            self.assertFalse(probe())
            # 枚举会话异常 -> False 且释放 COM
            sessions.side_effect = OSError()
            self.assertFalse(probe())
            # 虚拟手柄端点 -> False
            flags.return_value = (True, False)
            self.assertFalse(probe())
            # 系统默认输出本身就是真手柄（按名称） -> False，且不触发 render_endpoints
            before_calls = devices.call_count
            default_ep.return_value = ('{pad-1}', 'pad')
            flags.return_value = (False, False)
            self.assertFalse(probe())
            self.assertEqual(devices.call_count, before_calls)
            # 系统默认输出与目标真手柄同 ID（名称不同） -> False
            default_ep.return_value = ('{pad-1}', 'Renamed Speakers')
            self.assertFalse(probe())
            # 枚举端点异常 -> False
            default_ep.return_value = ('{spk-1}', 'Speakers')
            devices.side_effect = OSError()
            self.assertFalse(probe())
            self.assertEqual(close.call_count, 7)
            # CoInitializeEx 失败 -> 不调用 CoUninitialize
            init.side_effect = OSError()
            self.assertFalse(probe())
            self.assertEqual(close.call_count, 7)

    def test_probe_stale_and_rate_limit(self):
        probe = app.RealPadProbe()
        with patch.object(app.threading, 'Thread') as thread:
            self.assertFalse(probe.update(0, 'pad'))
            self.assertFalse(probe.update(2, 'pad'))
            thread.assert_called_once()
            old = probe.generation
            probe.update(3, None)
            probe.results.put((old, True))
            self.assertFalse(probe.update(4, 'pad'))
            probe.results.put((probe.generation, True))
            self.assertTrue(probe.update(5, 'pad'))
            self.assertEqual(thread.call_count, 2)
            probe.update(5.5, 'pad')
            self.assertEqual(thread.call_count, 3)
            self.assertFalse(probe.update(6, None))

    def test_duck_only_audio(self):
        raw = np.full(app.HOP, .08, np.float32)
        gain = 1.
        for _ in range(200):
            left, right, new = app.duck_ww_audio(raw, raw, gain, True, '叠加')
            self.assertLessEqual(new, gain)
            gain = new
        self.assertEqual(gain, .45)
        for name in ('concerto_ready', 'boss_enter', 'liberation', 'echo', 'forte'):
            fx = EventFX(app.DEFAULTS)
            self.assertTrue(fx.feed('ww', name, 'release' if name == 'forte' else 'cast'))
            event = fx.render_active(app.HOP)
            mixed = app.mix_event(left, right, event, '叠加')
            for i in (0, 1):
                np.testing.assert_allclose(mixed[i], np.clip(raw * .45 + event[i], -1, 1))
        for direct, mode in ((False, '自动'), (True, '纯用游戏')):
            gain = .45
            for _ in range(200):
                _, _, gain = app.duck_ww_audio(raw, raw, gain, direct, mode)
            self.assertEqual(gain, 1.)


class ConfigAndUI(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(app.DEFAULTS['ww_defaults_ver'], 3)
        for key in (*app.WW_ENHANCEMENTS, *app.WW_V250_ENHANCEMENTS, 'ww_enabled', 'ww_vision', 'ww_fx', 'ww_click_gate',
                    'ww_bike_swap', 'ww_bike_audio', 'ww_window_guard', 'ww_menu_guard',
                    'ww_renodx_auto', 'ww_hdr_drop_recovery'):
            self.assertIs(app.DEFAULTS[key], True)
        for key in ('ww_skill_shadow', 'record_native', 'input_edge_trace', 'speaker_suppress_music'):
            self.assertIs(app.DEFAULTS[key], False)

    def test_migrate_once(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'config.json'
            old = dict.fromkeys(app.WW_ENHANCEMENTS, False)
            old.update(pbz_fx=True, pbz_log_dir='old', custom=42)
            path.write_text(json.dumps(old), 'utf-8')
            cfg = app.load_config(path)
            self.assertTrue(all(cfg[k] for k in app.WW_ENHANCEMENTS))
            self.assertTrue(all(cfg[k] for k in app.WW_V250_ENHANCEMENTS))
            saved = json.loads(path.read_text('utf-8'))
            self.assertEqual(saved['ww_defaults_ver'], 3)
            self.assertEqual(saved['custom'], 42)
            self.assertFalse(set(saved) & {'pbz_fx', 'pbz_log_dir'})
            saved['ww_lightbar_hint'] = False
            saved['ww_mech_fx'] = False
            path.write_text(json.dumps(saved), 'utf-8')
            reloaded = app.load_config(path)
            self.assertFalse(reloaded['ww_lightbar_hint'])
            self.assertFalse(reloaded['ww_mech_fx'])
            # 从 v2 升至 v3：保留用户对 v2 项的关闭，仅默认开启 v3 新增 3 项。
            v2_cfg = dict(saved, ww_defaults_ver=2, ww_lightbar_hint=False, ww_mech_fx=False)
            migrated_v2 = app.migrate_config(v2_cfg)
            self.assertEqual(migrated_v2['ww_defaults_ver'], 3)
            self.assertFalse(migrated_v2['ww_lightbar_hint'])
            self.assertTrue(all(migrated_v2[k] for k in app.WW_V250_ENHANCEMENTS))
            saved['ww_defaults_ver'] = 1
            self.assertTrue(app.migrate_config(saved)['ww_lightbar_hint'])
            # bool 是 int 子类，True/False 不能被误认为已迁移版本
            for bad_ver in (True, False):
                bool_cfg = dict.fromkeys(app.WW_ENHANCEMENTS, False)
                bool_cfg['ww_defaults_ver'] = bad_ver
                migrated = app.migrate_config(bool_cfg)
                self.assertEqual(migrated['ww_defaults_ver'], 3)
                self.assertTrue(all(migrated[k] for k in app.WW_ENHANCEMENTS))
                self.assertTrue(all(migrated[k] for k in app.WW_V250_ENHANCEMENTS))

    def test_notes(self):
        body = "\n## 更新亮点\n---\n### What's New\n\n- **原生扳机**协同\n1. 触感共存\n* 指南"
        self.assertEqual(updater.summarize_notes(body), '原生扳机协同')
        self.assertEqual(updater.summarize_notes(body, 4), '原生扳…')
        self.assertEqual(updater.preview_notes(body, 2), '原生扳机协同\n触感共存')
        self.assertEqual(updater.preview_notes(None), '')
        self.assertEqual(updater.summarize_notes('# 标题\n***'), '')

    def test_release_and_languages(self):
        self.assertEqual(about.VERSION, '2.6.0')
        self.assertTrue(about.RELEASE_HIGHLIGHTS)
        keys = {row[0] for row in i18n.V240_TEXT}
        self.assertTrue({about.RELEASE_TITLE, *about.RELEASE_HIGHLIGHTS} <= keys)
        self.addCleanup(i18n.set_lang, i18n.LANG)
        for table in (i18n.T, i18n.TEMPLATES, i18n.GLOSSARY, i18n.VISION_TEXT):
            for row in table:
                self.assertEqual(len(row), 5 if table is i18n.VISION_TEXT else 4)
                self.assertTrue(all(s.strip() for s in row))
        i18n.set_lang('zh-TW')
        self.assertEqual(i18n.tr(about.RELEASE_TITLE), i18n._traditional(about.RELEASE_TITLE))
        for line in about.RELEASE_HIGHLIGHTS:
            self.assertEqual(i18n.tr(line), i18n._traditional(line))
        for idx, lang in enumerate(('zh', 'en', 'ja', 'ko')):
            i18n.set_lang(lang)
            for row in i18n.V240_TEXT:
                self.assertEqual(i18n.tr(row[0]), row[idx])
            kept = i18n.tr('检查更新失败（保留上次发现的新版本 v9.9.9）')
            self.assertIn('9.9.9', kept)
            if lang == 'en':
                self.assertNotIn('检查更新', kept)
            message = ui.ww_status_text(dict(ww_trig_source=('native', 'off'), ww_native_haptics='direct'))
            self.assertIn(i18n.tr('4.0 原生触感共存'), message)
            self.assertIn(i18n.tr('4.0 原生扳机协同中'), message)

    def test_guide(self):
        source = Path(ui.__file__).read_text('utf-8')
        self.assertNotIn('pbz', source.lower())
        guide = source.split("guide = Panel(details['鸣潮']", 1)[1].split('SCENE_INFO', 1)[0]
        for key in ('ToneMapUINits', 'SwapChainGammaCorrection = 2', 'UIVisibility = 1',
                    'HUDOpacity / StatusTextOpacity / TextOpacity = 100',
                    'DirectNeuralRenderingBlockHudless = 0', 'DirectNeuralRenderingUiCorrectionMode = 0',
                    'DirectNeuralRenderingAutoMask = 1', 'HDRCompatibilityMode = 2'):
            self.assertIn(key, guide)

    def test_update_widgets(self):
        from test_compat import destroy_test_root
        self.addCleanup(i18n.set_lang, i18n.LANG)
        i18n.set_lang('zh')
        with patch.object(app.threading.Thread, 'start'):
            root = ui.run_ui(dict(app.DEFAULTS), ui.DemoRunner, lambda cfg: None, lambda: '')
            self.addCleanup(destroy_test_root, root)
            root.update()
            root._show('系统')
            self.assertNotIn('影之刃零', root._detail_keys)

            def labels(widget):
                for child in widget.winfo_children():
                    if isinstance(child, ui.tk.Label) and child.winfo_ismapped():
                        yield child.cget('text')
                    yield from labels(child)

            def visible():
                root.update()
                return set(labels(root))

            self.assertIn('未检查', visible())
            root._hooks['check_update'](manual=True)
            self.assertIn('检查中…', visible())
            show = root._hooks['show_update']
            show(dict(version='9.9.9', notes='## 更新亮点\n- **触感**\n- 扳机'))
            self.assertTrue({'发现新版本 v9.9.9', '发现新版本 v9.9.9  ·  触感', '触感\n扳机'} <= visible())
            # 检查失败时保留已发现的更新与顶部提示条
            show(None, failed=True)
            vis_after_fail = visible()
            self.assertIn('检查更新失败（保留上次发现的新版本 v9.9.9）', vis_after_fail)
            self.assertIn('检查更新失败（保留上次发现的新版本 v9.9.9）  ·  触感', vis_after_fail)
            self.assertIn('触感\n扳机', vis_after_fail)
            show(None)
            self.assertIn('已是最新版', visible())
            self.assertNotIn('触感\n扳机', visible())
            show(None, failed=True)
            self.assertIn('检查更新失败', visible())

    def test_freeze_hidden_requires_skill_icons(self):
        import ww_vision
        vis = object.__new__(ww_vision.WWVision)
        vis.inputs = lambda: (0, 0)
        vis.trigger_presses = None
        vis.physical_presses = (None, None)
        vis.seen_presses = [None, None]
        vis.dpad = None
        vis.input_hat = 0
        vis.prev_hat = 0
        vis._input_lock = app.threading.Lock()
        vis.blank_frame = False
        vis.menu_guard = False
        vis.skill_icons = False
        vis.cfg = {'ww_freeze_compensation': True}
        vis.bike = None
        vis.skills = False
        vis.after_bike = False
        vis.frames = 0
        vis.prev_in = {'L': 0, 'R': 0}
        vis._menu_open = lambda _now: False
        calls = []
        vis._hidden = lambda _f: calls.append(True) or False
        vis._frozen = lambda _f, _now, _hidden: False
        frame = np.ones((16, 16, 3), dtype=np.uint8)
        vis.step(frame, 1.0)
        self.assertEqual(calls, [])
        vis.skill_icons = True
        vis.step(frame, 2.0)
        self.assertEqual(calls, [True])

    def test_mech_trigger_arbitration_and_native_priority(self):
        from pad_input import ButtonMap
        from ww_mech import mech_trigger_effects
        mapping = ButtonMap()
        off_eff = app.effect_off()
        nat_l = app.effect_vibration(6, 40)
        mech_l, mech_r = mech_trigger_effects('overclock', (False, False), 1.0, 1.0, 1.0, (False, False))
        # 空闲侧用隧铠效果且不写 gate；原生效果始终优先。
        effs, gates, srcs = app.resolve_native_triggers(
            '自动', (nat_l, off_eff), (nat_l, off_eff), mapping, (False, False),
            lambda i: app.effect_vibration(4, 30), None, (None, None), {'L': 145, 'R': 170},
            True, True, 'other', None, None, True,
            mech_mode='overclock', mech_effects=(mech_l, mech_r),
        )
        self.assertEqual(srcs, ('native', 'mech'))
        self.assertEqual(effs[0], nat_l)
        self.assertEqual(effs[1], mech_r)
        self.assertEqual(gates, {'L': None, 'R': None})
        # 隧铠优先于普通增强与音频兜底，但低于摩托右侧氮气。
        bike_r = app.effect_vibration(7, 25)
        effs2, gates2, srcs2 = app.resolve_native_triggers(
            '叠加', (off_eff, off_eff), (off_eff, off_eff), mapping, (False, False),
            lambda i: app.effect_vibration(4, 30), None, (None, None), {'L': 145, 'R': 170},
            False, False, 'boost', bike_r, None, True,
            mech_mode='overclock', mech_effects=(mech_l, mech_r),
        )
        self.assertEqual(srcs2, ('off', 'bike'))
        self.assertEqual(effs2[1], bike_r)
        self.assertEqual(gates2, {'L': None, 'R': None})
        effs3, gates3, srcs3 = app.resolve_native_triggers(
            '叠加', (off_eff, off_eff), (off_eff, off_eff), mapping, (False, False),
            lambda i: app.effect_vibration(4, 30), None, (None, None), {'L': 145, 'R': 170},
            False, False, 'other', None, None, True,
            mech_mode='overclock', mech_effects=(mech_l, mech_r),
        )
        self.assertEqual(srcs3, ('mech', 'mech'))
        self.assertEqual(effs3, (mech_l, mech_r))
        self.assertEqual(gates3, {'L': None, 'R': None})

    def test_event_fx_clear_vision_clears_speaker_fields(self):
        from unittest.mock import Mock
        fx = EventFX(app.DEFAULTS)
        fx.speaker_until = 99999
        fx.follow = (1, 2, 3)
        fx.regrab = (4, 5, 6)
        fx.speaker_eq = 'test'
        tail = Mock()
        fx.sound_tail = tail
        fx.clear_vision()
        self.assertEqual(fx.speaker_until, 0)
        self.assertIsNone(fx.follow)
        self.assertIsNone(fx.regrab)
        self.assertIsNone(fx.speaker_eq)
        tail.disarm.assert_called_once()


if __name__ == '__main__':
    unittest.main()
