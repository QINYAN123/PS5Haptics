"""离线验证端点归属、COM 配平、音量修复与线程切换；不操作真实音频设备。"""
import os
import threading
import time
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, patch

import ds_audio
import ds_endpoint_guard as g

PAD = '扬声器 (DualSense Wireless Controller)'
VIRTUAL = '扬声器 (2- DualSense Wireless Controller)'
REAL_ID = r'USB\VID_054C&PID_0CE6&MI_00\123'
EDGE_ID = r'USB\VID_054C&PID_0DF2&MI_00\123'


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        def mock(owner, key, **kwargs):
            return self.stack.enter_context(patch.object(owner, key, **kwargs))
        self.init = mock(g.comtypes, 'CoInitializeEx')
        self.uninit = mock(g.comtypes, 'CoUninitialize')
        self.en = mock(g.comtypes, 'CoCreateInstance')
        self.pdev, self.vdev, self.sdev = Mock(), Mock(), Mock()
        self.enum = mock(g, 'render_endpoints', return_value=[
            (PAD, self.pdev), (VIRTUAL, self.vdev), ('主音箱', self.sdev)])
        self.flags = mock(ds_audio, '_endpoint_flags', side_effect=lambda d, n: (d is self.vdev, False))
        self.chain = mock(ds_audio, '_audio_parent_chain',
                          side_effect=lambda d: [REAL_ID] if d is self.pdev else [EDGE_ID])
        self.mix = mock(g, '_mix_format', return_value=(4, 48000))
        self.pvol, self.vvol = Mock(), Mock()
        for vol in (self.pvol, self.vvol):
            vol.GetMute.return_value = 0
            vol.GetMasterVolumeLevelScalar.return_value = 1.0
            vol.GetChannelCount.return_value = 4
        self.sessions = Mock()
        self.sessions.GetCount.return_value = 0
        self.mgr = Mock()
        self.mgr.GetSessionEnumerator.return_value = self.sessions
        self.pdev.Activate.return_value.QueryInterface.side_effect = {
            g.IAudioEndpointVolume: self.pvol, g.IAudioSessionManager2: self.mgr}.__getitem__
        self.vdev.Activate.return_value.QueryInterface.return_value = self.vvol

    def test_master_and_idempotence(self):
        self.pvol.GetMute.side_effect = [1, 0]
        self.pvol.GetMasterVolumeLevelScalar.side_effect = [0.35, 1.0]
        r = g.ensure_dualsense_ready(PAD)
        self.assertTrue(r.was_muted and r.checked and r.fixed)
        self.assertEqual(r.old_volume, .35)
        self.assertFalse(r.error)
        self.assertIn('35%', r.summary_zh())
        self.assertFalse(g.ensure_dualsense_ready(PAD).fixed)
        self.pvol.SetMute.assert_called_once_with(False, None)
        self.pvol.SetMasterVolumeLevelScalar.assert_called_once_with(1.0, None)
        self.assertEqual(self.init.call_count, self.uninit.call_count)
        self.sdev.Activate.assert_not_called()

    def test_session_only_own_pid(self):
        sessions = []
        for pid in (os.getpid(), os.getpid() + 1, 0):
            session, ctl, simple = Mock(), Mock(), Mock()
            ctl.GetProcessId.return_value = pid
            simple.GetMute.return_value = 1
            simple.GetMasterVolume.return_value = .2
            session.QueryInterface.side_effect = {
                g.IAudioSessionControl2: ctl, g.ISimpleAudioVolume: simple}.__getitem__
            sessions.append((session, simple))
        self.sessions.GetCount.return_value = len(sessions)
        self.sessions.GetSession.side_effect = [item[0] for item in sessions]
        r = g.ensure_dualsense_ready(PAD)
        self.assertTrue(r.fixed and r.session_fixed)
        self.assertFalse(r.error)
        sessions[0][1].SetMute.assert_called_once_with(False, None)
        sessions[0][1].SetMasterVolume.assert_called_once_with(1.0, None)
        for _, simple in sessions[1:]:
            simple.SetMute.assert_not_called()
            simple.SetMasterVolume.assert_not_called()

    def test_virtual_role_requires_confirmation(self):
        self.vvol.GetMute.return_value = 1
        self.vvol.GetMasterVolumeLevelScalar.return_value = .35
        r = g.ensure_dualsense_ready(PAD, VIRTUAL)
        self.assertTrue(r.virtual_fixed and not r.was_muted)
        self.vvol.SetMute.assert_called_once_with(False, None)
        self.vvol.SetMasterVolumeLevelScalar.assert_called_once_with(1.0, None)
        self.flags.side_effect = lambda d, n: (False, False)
        r = g.ensure_dualsense_ready(PAD, VIRTUAL)
        self.assertTrue(r.error)
        self.assertFalse(r.virtual_fixed)
        self.assertEqual(self.vvol.SetMute.call_count, 1)

    def test_refuses_main_unknown_ambiguous_and_renamed_speaker(self):
        self.assertTrue(g.ensure_dualsense_ready('主音箱').error)
        self.en.assert_not_called()
        self.assertTrue(g.ensure_dualsense_ready(VIRTUAL).error)
        self.flags.side_effect = None
        self.flags.return_value = (None, False)
        self.assertTrue(g.ensure_dualsense_ready(PAD).error)
        self.flags.return_value = (False, False)
        self.chain.side_effect = None
        self.chain.return_value = [r'USB\VID_1234&PID_ABCD\456']
        self.assertTrue(g.ensure_dualsense_ready(PAD).error)
        self.enum.return_value = [(PAD, self.pdev), (PAD, self.sdev)]
        self.assertTrue(g.ensure_dualsense_ready(PAD).error)
        self.pdev.Activate.assert_not_called()
        self.sdev.Activate.assert_not_called()
        self.vdev.Activate.assert_not_called()

    def test_com_failure_or_existing_sta(self):
        self.init.side_effect = OSError('初始化失败')
        self.assertIn('初始化失败', g.ensure_dualsense_ready(PAD).error)
        self.uninit.assert_not_called()
        err = OSError('现有 STA')
        err.winerror = -2147417850
        self.init.side_effect = err
        self.assertTrue(g.ensure_dualsense_ready(PAD).checked)
        self.uninit.assert_not_called()
        self.init.side_effect = None
        self.enum.side_effect = OSError('设备移除')
        self.assertIn('设备移除', g.ensure_dualsense_ready(PAD).error)
        self.uninit.assert_called_once()

    def test_channel_diagnostic_partial_success(self):
        self.mix.return_value = (2, 44100)
        self.pvol.GetMute.return_value = 1
        self.mgr.GetSessionEnumerator.side_effect = OSError('会话不可用')
        r = g.ensure_dualsense_ready(PAD)
        self.assertTrue(r.checked and r.fixed)
        self.assertIn('2 声道', r.channel_warning)
        self.assertIn('会话不可用', r.error)

    def test_async_switch_close_and_throttle(self):
        guard = g.DualSenseEndpointGuard()
        entered, release = threading.Event(), threading.Event()
        calls, active_after_switch = [], []
        def slow(name, virtual, pid, limit, active):
            calls.append(name)
            if len(calls) == 1:
                entered.set()
                release.wait(2)
                active_after_switch.append(active())
            return g.EndpointFixResult(name, checked=True, fixed=True)
        with patch.object(g, '_ensure', side_effect=slow):
            started = time.monotonic()
            self.assertIsNone(guard.poll(0, PAD))
            self.assertTrue(entered.wait(1))
            self.assertIsNone(guard.poll(.01, VIRTUAL))
            self.assertLess(time.monotonic() - started, 1)
            release.set()
            deadline = time.monotonic() + 2
            found = None
            while found is None and time.monotonic() < deadline:
                found = guard.poll(.02, VIRTUAL)
                time.sleep(.001)
            self.assertIsNotNone(found)
            self.assertEqual(found.endpoint, VIRTUAL)
            self.assertEqual(active_after_switch, [False])
            self.assertIsNone(guard.poll(2.99, VIRTUAL))
            guard.close()
            self.assertIsNone(guard.poll(100, PAD))
            self.assertEqual(calls, [PAD, VIRTUAL])

    def test_same_name_reconnect_invalidates_worker(self):
        guard = g.DualSenseEndpointGuard()
        with patch.object(g.threading, 'Thread') as thread:
            guard.poll(1., PAD)
            old = thread.call_args.kwargs['args']
            guard.invalidate()
            self.assertIsNone(guard._key)
            self.assertEqual(guard._due, 0.)
            with patch.object(g, '_ensure') as ensure:
                guard._work(*old)
                self.assertFalse(ensure.call_args.args[-1]())
            self.assertIsNone(guard.poll(1.01, PAD))
            self.assertEqual(thread.call_count, 2)
            self.assertNotEqual(old, thread.call_args.kwargs['args'])

    def test_burst_forwards_opt_out(self):
        with patch.object(ds_audio, 'HapticOut') as output:
            ds_audio.test_burst(auto_unmute=False)
            output.assert_called_once_with(auto_unmute=False)
            output.return_value.close.assert_called_once()

    def test_haptic_opt_out_and_external_guard(self):
        with patch.object(ds_audio, 'find_dualsense_output', return_value={'index': 7, 'name': PAD}), \
                patch.object(ds_audio, 'pa_open'), patch.object(g, 'DualSenseEndpointGuard') as guard, \
                patch.object(g, 'ensure_dualsense_ready') as fix:
            for enabled, start in ((False, True), (False, False), (True, False)):
                output = ds_audio.HapticOut(Mock(), auto_unmute=enabled, start_guard=start)
                self.assertIsNone(output.endpoint_guard)
                self.assertEqual(output.endpoint_fix is not None, enabled)
                output.failure = OSError()
                output.close()
            guard.assert_not_called()
            fix.assert_called_once_with(PAD)

    def test_haptic_out_after_open_callback_untouched(self):
        sequence = []
        def opened(*a, **kw):
            sequence.append('open')
            return Mock()
        def checked(*a):
            sequence.append('guard')
            return g.EndpointFixResult(PAD, checked=True, fixed=True)
        with patch.object(ds_audio, 'find_dualsense_output', return_value={'index': 7, 'name': PAD}), \
                patch.object(ds_audio, 'pa_open', side_effect=opened), \
                patch.object(g, 'ensure_dualsense_ready', side_effect=checked) as fix:
            output = ds_audio.HapticOut(Mock())
            self.assertTrue(output.endpoint_fix.checked)
            self.assertEqual(sequence, ['open','guard'])
            fix.assert_called_once_with(PAD)
            with patch.object(output.endpoint_guard, 'poll') as poll:
                output._callback(None, 480, {}, 0)
                poll.assert_not_called()
                output._guard_poll_at = 0
                output.check_callback()
                poll.assert_called_once()
            output.failure = OSError('测试结束')
            output.close()

    def test_error_in_optional_guard_does_not_block_stream(self):
        with patch.object(ds_audio, 'find_dualsense_output', return_value={'index': 7, 'name': PAD}), \
                patch.object(ds_audio, 'pa_open'), \
                patch.object(g, 'ensure_dualsense_ready', side_effect=RuntimeError('模拟异常')):
            output = ds_audio.HapticOut(Mock())
            self.assertIn('模拟异常', output.endpoint_guard_error)
            output.failure = OSError('测试结束')
            output.close()


if __name__ == '__main__':
    unittest.main()
