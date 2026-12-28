"""PS5Haptics v2.6.0 核心仲裁、原子配置与退出释放确认破坏性单测。"""
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import Mock, patch

import ps5_haptics_app as app
from ds_hid import effect_off
from pad_input import ButtonMap
from ww_vision import WWVision
from xds import VirtualDualSense


def _raw_hid_frame(e1=0, e2=0, rumble_r=0, rumble_l=0, e3=0, rt=None, lt=None, rgb=(0, 0, 0)):
    """构造 VIIPERHost 转发的 type 1 HID 输出反馈帧（30 字节载荷）。"""
    rt = rt or bytes(11)
    lt = lt or bytes(11)
    payload = bytes([e1, e2, rumble_r, rumble_l, e3]) + bytes(rt) + bytes(lt) + bytes(rgb)
    assert len(payload) == 30
    return bytes([1]) + struct.pack('<H', len(payload)) + payload


def _usb_input_report(l2=0, r2=0, buttons9=0):
    """构造最小 64 字节 DualSense USB 输入报告。"""
    r = bytearray(64)
    r[0] = 0x01
    r[1:5] = b'\x80\x80\x80\x80'
    r[5] = l2
    r[6] = r2
    r[9] = buttons9
    return bytes(r)


class TestPureNativeAndFeedbackGen(unittest.TestCase):
    def test_pure_native_respects_explicit_off(self):
        weapon = bytes([0x25, 2, 6, 6] + [0] * 7)
        off_eff = effect_off()
        mapping = ButtonMap()
        # 模拟稳定器仍粘住旧 0x25 的情况
        stale_stable = (weapon, weapon)
        effects, gates, sources = app.resolve_native_triggers(
            '纯用游戏', (off_eff, weapon), stale_stable, mapping, (False, False), lambda _: off_eff
        )
        # 左侧显式 0x05 OFF 必须立即释放，绝不能被 stale_stable 粘住
        self.assertEqual(effects[0], off_eff)
        self.assertEqual(sources[0], 'off')
        # 右侧仍为 0x25，原样保留
        self.assertEqual(effects[1], weapon)
        self.assertEqual(sources[1], 'native')
        self.assertEqual(gates, {'L': None, 'R': None})

    def test_vpad_stamps_and_invalidate_feedback(self):
        vpad = VirtualDualSense(log=lambda _: None)
        weapon = bytes([0x25, 2, 6, 6] + [0] * 7)
        # 连续发送完全相同效果字节，独立序号仍应递增
        vpad._on_raw(_raw_hid_frame(e1=0x04 | 0x08 | 0x01, rumble_r=80, rumble_l=120, rt=weapon, lt=weapon))
        s1 = vpad.trigger_stamps()
        m1 = vpad.motor_stamp()
        self.assertEqual(s1['L'][0], 1)
        self.assertEqual(s1['R'][0], 1)
        self.assertEqual(m1[0], 1)

        vpad._on_raw(_raw_hid_frame(e1=0x04 | 0x08 | 0x01, rumble_r=80, rumble_l=120, rt=weapon, lt=weapon))
        s2 = vpad.trigger_stamps()
        m2 = vpad.motor_stamp()
        self.assertEqual(s2['L'][0], 2)
        self.assertEqual(s2['R'][0], 2)
        self.assertEqual(m2[0], 2)

        # 原有 triggers() / feedback() 3 元组签名必须 100% 保持不变
        t3 = vpad.triggers()
        f3 = vpad.feedback()
        self.assertEqual(len(t3), 3)
        self.assertEqual(len(f3), 3)
        self.assertEqual(t3[:2], (weapon, weapon))
        self.assertEqual(f3[:2], ((120, 80), True))

        # 失效后代次推进、旧快照清空、时间戳归零
        gen0 = vpad.feedback_gen
        vpad.invalidate_feedback('foreground_change')
        self.assertEqual(vpad.feedback_gen, gen0 + 1)
        l, r, _ = vpad.triggers()
        self.assertIsNone(l)
        self.assertIsNone(r)
        self.assertEqual(vpad.feedback(), ((0, 0), False, None))
        self.assertEqual(vpad.trigger_stamps(), {'L': (0, 0.0), 'R': (0, 0.0)})
        self.assertEqual(vpad.motor_stamp(), (0, 0.0))


class TestSinglePullGate(unittest.TestCase):
    def test_r2_single_pull_no_double_fire_and_untouched_l2_r1(self):
        vpad = VirtualDualSense(log=lambda _: None)
        vpad.gate = {'L': None, 'R': 150}
        # R1 位为 report[9] & 0x02；L2 设为 90 应原样保留
        seq = [
            (90, 0, 0x02),
            (90, 170, 0x02),
            (90, 120, 0x02),   # 低于滞回阈值 150-40=110 吗？120 仍保持按下！
            (90, 100, 0x02),   # 低于 110 释放，但未完全回中（>8）
            (90, 170, 0x02),   # 抖指二次上压：同一行程严禁二次触发！
            (90, 0, 0x02),     # 完全回中
            (90, 170, 0x02),   # 新行程：允许再次触发！
        ]
        r2_out = []
        r2_bits = []
        for l2, r2, btn9 in seq:
            out = vpad._apply_gate(_usb_input_report(l2=l2, r2=r2, buttons9=btn9), enabled=True)
            # L2 未接管、R1 未触碰
            self.assertEqual(out[5], l2)
            self.assertTrue(out[9] & 0x02)
            r2_out.append(out[6])
            r2_bits.append(bool(out[9] & 0x08))
        self.assertEqual(r2_out, [0, 255, 255, 0, 0, 0, 255])
        self.assertEqual(r2_bits, [False, True, True, False, False, False, True])

    def test_exact_sequence_0_170_120_170_0_single_rising_edge(self):
        vpad = VirtualDualSense(log=lambda _: None)
        # 阈值 170 时滞回释放线为 130；行程 0 -> 170 -> 120 -> 170 -> 0 严格输出 0 -> 255 -> 0 -> 0 -> 0
        vpad.gate = {'L': None, 'R': 170}
        out_vals = [vpad._apply_gate(_usb_input_report(r2=v), enabled=True)[6] for v in (0, 170, 120, 170, 0)]
        self.assertEqual(out_vals, [0, 255, 0, 0, 0])
        rising_edges = sum(1 for a, b in zip(out_vals, out_vals[1:]) if a == 0 and b == 255)
        self.assertEqual(rising_edges, 1)


class TestStuckGuardActiveStamp(unittest.TestCase):
    def test_active_stamp_prevents_false_cutoff_and_stops_after_stale(self):
        logs = []
        g = app.StuckGuard(logs.append)
        vib = bytes([0x26, 0xFF, 4] + [0] * 8)

        # 持续 10 秒每 0.5 秒以递增 stamp 刷新同一震动效果 -> 绝不断开
        seq = 0
        for i in range(21):
            seq += 1
            now = i * 0.5
            self.assertEqual(g.trigger('R', vib, now, stamp=(seq, now)), vib)
            self.assertEqual(g.motors(120, 80, now, stamp=(seq, now)), (120, 80))
        self.assertEqual(logs, [])

        # 停止刷新（seq 不再增长）后按原超时安全释放
        self.assertEqual(g.trigger('R', vib, 12.0, stamp=(seq, 10.0)), vib)
        self.assertIsNone(g.trigger('R', vib, 13.5, stamp=(seq, 10.0)))
        self.assertEqual(g.motors(120, 80, 14.0, stamp=(seq, 10.0)), (120, 80))
        self.assertEqual(g.motors(120, 80, 15.5, stamp=(seq, 10.0)), (0, 0))
        self.assertTrue(len(logs) >= 2)


class TestAtomicConfigAndSanitize(unittest.TestCase):
    def test_sanitize_bad_keys_preserve_good_and_unknown_keys(self):
        raw = {
            'mode': 'Xbox',
            'ww_hdr_mode': [],
            'ww_capture_backend': {},
            'grip_gain': float('nan'),
            'trigger_gain': True,
            'ww_hdr_ui_nits': 15,
            'speaker_volume': 2.5,
            'speaker_mode': '技能提示音',
            'ww_mech_fx': False,
            'ww_bike_swap': 'yes',
            'unknown_plugin_key': {'keep': 123},
            'scenes': {
                '游戏': {
                    'ww_hdr_mode': [],
                    'grip_gain': 1.8,
                    'trigger_gain': float('inf'),
                    'speaker_mode': {},
                    'custom_note': 'ok',
                },
                '损坏场景': 'not-a-dict',
            },
        }
        cleaned = app.sanitize_config(raw)
        # 坏键仅回退自身默认
        self.assertEqual(cleaned['ww_hdr_mode'], app.DEFAULTS['ww_hdr_mode'])
        self.assertEqual(cleaned['ww_capture_backend'], app.DEFAULTS['ww_capture_backend'])
        self.assertEqual(cleaned['grip_gain'], app.DEFAULTS['grip_gain'])
        self.assertEqual(cleaned['trigger_gain'], app.DEFAULTS['trigger_gain'])
        self.assertEqual(cleaned['ww_hdr_ui_nits'], app.DEFAULTS['ww_hdr_ui_nits'])
        self.assertEqual(cleaned['ww_bike_swap'], app.DEFAULTS['ww_bike_swap'])
        # 合法范围裁剪、mode='Xbox' 保留与别名归一化
        self.assertEqual(cleaned['mode'], 'Xbox')
        self.assertEqual(cleaned['speaker_volume'], 1.0)
        self.assertEqual(cleaned['speaker_mode'], '仅技能提示音')
        # 好键与未知键必须保留
        self.assertIs(cleaned['ww_mech_fx'], False)
        self.assertEqual(cleaned['unknown_plugin_key'], {'keep': 123})
        # 场景子字典递归清理
        self.assertEqual(cleaned['scenes'], {'游戏': {'grip_gain': 1.8, 'custom_note': 'ok'}})

        # 非 dict 的 scenes 直接移除
        cleaned2 = app.sanitize_config({'scenes': ['bad'], 'grip_gain': 1.4})
        self.assertNotIn('scenes', cleaned2)
        self.assertEqual(cleaned2['grip_gain'], 1.4)

    def test_save_config_creates_bak_and_load_recovers_truncated_main(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_path = Path(d) / 'config.json'
            bak_path = cfg_path.with_name('config.json.bak')
            app.save_config({'ww_defaults_ver': 3, 'grip_gain': 1.25, 'custom': 'v1'}, cfg_path)
            self.assertFalse(bak_path.exists())
            app.save_config({'ww_defaults_ver': 3, 'grip_gain': 1.75, 'custom': 'v2'}, cfg_path)
            self.assertTrue(bak_path.exists())
            bak_data = json.loads(bak_path.read_text('utf-8'))
            self.assertEqual(bak_data['custom'], 'v1')
            # 破坏主文件模拟掉电截断
            cfg_path.write_text('{"ww_defaults_ver": 3, "grip_ga', encoding='utf-8')
            recovered = app.load_config(cfg_path)
            self.assertEqual(recovered['custom'], 'v1')
            self.assertEqual(recovered['grip_gain'], 1.25)


class TestIdentityAndCloseReleaseLogging(unittest.TestCase):
    def test_ww_foreground_identity_and_vision_strict_default(self):
        self.assertFalse(app.is_ww_foreground(app.WW_EXE, r'C:\OtherGame\Client-Win64-Shipping.exe'))
        self.assertTrue(app.is_ww_foreground(app.WW_EXE, r'D:\Wuthering Waves Game\Client\Binaries\Win64\Client-Win64-Shipping.exe'))
        self.assertTrue(app.is_ww_foreground(app.WW_EXE, ''))
        self.assertFalse(app.is_ww_foreground('notepad.exe', r'D:\Wuthering Waves Game\Client\Binaries\Win64\Client-Win64-Shipping.exe'))

        with patch('ww_vision.WindowTracker') as mock_tracker:
            v = WWVision(lambda: (0.0, 0.0), cfg=app.DEFAULTS)
            try:
                mock_tracker.assert_called_once_with(strict_identity=True)
            finally:
                v.capture.close()

    def test_runner_exit_logs_distinguish_hid_close_release(self):
        for release_ok, expected in (
            (True, '已确认释放扳机并关闭手柄。'),
            (False, '未能确认释放扳机（写回失败），已关闭手柄连接。'),
        ):
            logs = []
            cfg = dict(app.DEFAULTS, mode='普通', foreground_exe='')
            runner = app.Runner(cfg, logs.append)
            runner.stop_ev.set()  # 直接进入退出清理，校验真实 finally 日志文案

            fake_hid = Mock(read_error=None, is_edge=False, path='fake', pid=0x0CE6)
            fake_hid.firmware_info.return_value = None
            fake_hid.close.return_value = release_ok
            fake_out = Mock(dev={'name': 'FakePad'}, failure=None)
            fake_src = {'name': 'FakeSrc', 'maxInputChannels': 2, 'defaultSampleRate': 48000}

            with patch.object(app, 'find_path', return_value=('fake', 0x0CE6)), \
                 patch.object(app, 'DualSenseHID', return_value=fake_hid), \
                 patch.object(runner, '_open_audio', return_value=(None, fake_src, None, fake_out)):
                runner.run()
            fake_hid.close.assert_called_once()
            self.assertTrue(any(expected in line for line in logs), f'logs={logs}')



class TestSessionIsolation(unittest.TestCase):
    def test_bad_game_cards_do_not_break_capture(self):
        raw = [None, 123, {'exe': ''}, {'exe': 'game.exe', 'name': 'G'}]
        cfg = app.sanitize_config({'user_games': raw})
        self.assertEqual(cfg['user_games'], [raw[-1]])
        runner = app.Runner(cfg, lambda _: None)
        self.assertIn('game.exe', runner.user_exes())
        self.assertIsNotNone(runner._capture_request())
        self.assertEqual(app.sanitize_config({'user_games': [{'exe': ' x.exe ', 'settings': 3}]})['user_games'],
                         [{'exe': 'x.exe', 'settings': {}}])
        runner.base['user_games'] = raw
        self.assertIsNone(runner.profile_for('unknown.exe'))
        self.assertIsNotNone(runner._capture_request())

    def test_foreground_change_releases_same_name_ue(self):
        ww = app.WW_EXE
        path = r'D:\Wuthering Waves Game\Client\Binaries\Win64\Client-Win64-Shipping.exe'
        other = r'C:\OtherGame\Client-Win64-Shipping.exe'
        before = app.make_fg_session(ww, 42, path)
        self.assertTrue(before[2])
        vpad, hid, mixer, stuck = Mock(), Mock(), Mock(), Mock()
        self.assertFalse(app._reset_changed_session(before, app.make_fg_session(ww, 42, path.upper()),
                                                    vpad, hid, mixer, stuck))
        self.assertFalse(hid.set_triggers.called)
        for pid, name in ((53, other), (42, other), (53, path), (42, '')):
            with self.subTest(pid=pid, path=name):
                target = app.make_fg_session(ww, pid, name)
                self.assertEqual(target[2], name == path)
                self.assertTrue(app._reset_changed_session(before, target, vpad, hid, mixer, stuck))
                vpad.invalidate_feedback.assert_called_once_with('foreground_change')
                hid.set_triggers.assert_called_once_with(effect_off(), effect_off(), force=True)
                mixer.reset.assert_called_once()
                stuck.reset.assert_called_once()
                for obj in (vpad, hid, mixer, stuck):
                    obj.reset_mock()

    def test_disable_gate_mid_stroke_releases_both_sides(self):
        vpad = VirtualDualSense(log=lambda _: None)
        vpad.gate = {'L': 120, 'R': 170}
        pressed = _usb_input_report(l2=175, r2=190, buttons9=0x0e)
        self.assertEqual(vpad._apply_gate(pressed)[5:7], bytes((255, 255)))
        self.assertEqual(vpad._apply_gate(pressed, enabled=False, force_release=True), pressed)
        self.assertFalse(vpad._gate_pull)
        self.assertFalse(any(vpad._gate_down.values()))
        self.assertFalse(any(vpad._gate_fired.values()))

    def test_cast_accepts_verified_process_only(self):
        import numpy as np
        ww = app.WW_EXE
        cases = ((True, ww, ww, True, 42, 42), (False, 'a.exe', ww, True, 42, 42),
                 (False, ww, 'a.exe', True, 42, 42), (False, ww, ww, False, 42, 42),
                 (False, ww, ww, True, 43, 42), (False, ww, ww, True, 0, 42),
                 (False, ww, ww, True, 42, 0))
        zero = np.zeros(app.HOP, dtype=np.float32)
        signal = (0.24 * np.sin(np.arange(app.HOP) * 2 * np.pi * 1000 / app.RATE)).astype(np.float32)
        def mixer():
            det = Mock(); det.feed.return_value = 0.95
            return app.TargetedSpeakerMixer(detector=det)
        for args in cases:
            with self.subTest(source=args):
                trusted = app.is_verified_ww_audio_source(*args)
                self.assertFalse(trusted)
                m = mixer()
                for i in range(12):
                    if i == 6:
                        m.trigger_cast('liberation', now=0.06)
                    pcm = app._step_targeted_speaker(m, signal, signal, zero, trusted, False, True, i * .01)
                    self.assertIsNone(pcm)
                self.assertFalse(np.any(m.voice._preroll))
                m.trigger_cue('liberation_ready', now=.13)
                self.assertTrue(np.any(app._step_targeted_speaker(m, signal, signal, zero, trusted, True, True, .13)))
        trusted = app.is_verified_ww_audio_source(False, ww, ww, True, 42, 42)
        self.assertTrue(trusted)
        m = mixer(); m.trigger_cast('liberation', now=0)
        samples = [app._step_targeted_speaker(m, signal, signal, zero, trusted, False, True, i * .01)
                   for i in range(8)]
        self.assertTrue(any(pcm is not None and np.any(pcm) for pcm in samples))


if __name__ == '__main__':
    unittest.main()
