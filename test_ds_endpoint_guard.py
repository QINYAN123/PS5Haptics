"""离线验证端点归属、COM 配平、音量修复与线程切换；不操作真实音频设备。"""
import ctypes
import os
import threading
import time
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, call, patch

import ds_audio
import ds_endpoint_guard as g

PAD = '扬声器 (DualSense Wireless Controller)'
VIRTUAL = '扬声器 (2- DualSense Wireless Controller)'
REAL_ID = r'USB\VID_054C&PID_0CE6&MI_00\123'
EDGE_ID = r'USB\VID_054C&PID_0DF2&MI_00\123'


def _owner_control(pid, hr=0):
    control = Mock()
    def get_pid(ptr):
        ctypes.cast(ptr, ctypes.POINTER(g.wintypes.DWORD))[0] = pid
        return hr
    control._IAudioSessionControl2__com_GetProcessId.side_effect = get_pid
    return control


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
        self.chains = {self.pdev: [REAL_ID, r'PCI\REAL'], self.vdev: [EDGE_ID, r'ROOT\USBIP'],
                       self.sdev: [r'PCI\SPEAKERS']}
        self.chain = mock(ds_audio, '_audio_parent_chain', side_effect=lambda dev: self.chains.get(dev, ()))
        self.mono = mock(g, '_mono_audio', return_value=False)
        self.mix = mock(g, '_mix_format', return_value=(4, 48000))
        self.pvol, self.vvol = Mock(), Mock()
        for vol in (self.pvol, self.vvol):
            vol.GetMute.return_value = 0
            vol.GetMasterVolumeLevelScalar.return_value = 1.0
            vol.GetChannelCount.return_value = 4
            vol.GetChannelVolumeLevelScalar.return_value = 1.0
        self.sessions = Mock()
        self.sessions.GetCount.return_value = 0
        self.mgr = Mock()
        self.mgr.GetSessionEnumerator.return_value = self.sessions
        self.pdev.Activate.return_value.QueryInterface.side_effect = {
            g.IAudioEndpointVolume: self.pvol, g.IAudioSessionManager2: self.mgr}.__getitem__
        self.vmgr = Mock()
        self.vmgr.GetSessionEnumerator.return_value.GetCount.return_value = 0
        self.vdev.Activate.return_value.QueryInterface.side_effect = {
            g.IAudioEndpointVolume: self.vvol, g.IAudioSessionManager2: self.vmgr}.__getitem__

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
            session, ctl, simple = Mock(), _owner_control(pid), Mock()
            simple.GetMute.return_value = 1
            simple.GetMasterVolume.return_value = .2
            channel = Mock()
            channel.GetChannelCount.return_value = 2
            channel.GetChannelVolume.return_value = 1.0
            session.QueryInterface.side_effect = {
                g.IAudioSessionControl2: ctl, g.ISimpleAudioVolume: simple, g.IChannelAudioVolume: channel}.__getitem__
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
        self.chains[self.vdev] = [EDGE_ID, r'PCI\PHYSICAL']
        r = g.ensure_dualsense_ready(PAD, VIRTUAL)
        self.assertTrue(r.error)
        self.assertFalse(r.virtual_fixed)
        self.assertEqual(self.vvol.SetMute.call_count, 1)

    def test_refuses_main_unknown_ambiguous_and_renamed_speaker(self):
        self.assertTrue(g.ensure_dualsense_ready('主音箱').error)
        self.en.assert_not_called()
        self.assertTrue(g.ensure_dualsense_ready(VIRTUAL).error)
        self.chains[self.pdev] = [REAL_ID]
        self.assertTrue(g.ensure_dualsense_ready(PAD).error)
        self.chains[self.pdev] = [r'USB\VID_1234&PID_ABCD\456', r'PCI\REAL']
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

    def attach_session(self, pid=None, hr=0):
        session, simple, channel = Mock(), Mock(), Mock()
        ctl = _owner_control(os.getpid() if pid is None else pid, hr)
        simple.GetMute.return_value = 0
        simple.GetMasterVolume.return_value = 1.0
        channel.GetChannelCount.return_value = 4
        channel.GetChannelVolume.return_value = 1.0
        session.QueryInterface.side_effect = {
            g.IAudioSessionControl2: ctl, g.ISimpleAudioVolume: simple, g.IChannelAudioVolume: channel}.__getitem__
        self.sessions.GetCount.return_value = 1
        self.sessions.GetSession.return_value = session
        return session, simple, channel

    def test_endpoint_channel_guard_both_roles_skips_invalid_and_continues(self):
        self.pvol.GetChannelCount.return_value = 8
        self.pvol.GetChannelVolumeLevelScalar.side_effect = [.3, 0., OSError('读失败'), False, float('nan'),
                                                             float('inf'), float('-inf'), .77]
        self.pvol.SetChannelVolumeLevelScalar.side_effect = [None, OSError('写失败'), None]
        self.vvol.GetChannelVolumeLevelScalar.side_effect = [.99, 1., .12, 0.]
        result = g.ensure_dualsense_ready(PAD, VIRTUAL)
        self.assertTrue(result.fixed and result.virtual_fixed)
        self.assertEqual(self.pvol.SetChannelVolumeLevelScalar.call_args_list,
                         [call(0, 1., None), call(1, 1., None), call(7, 1., None)])
        self.assertEqual(self.vvol.SetChannelVolumeLevelScalar.call_args_list, [call(2, 1., None), call(3, 1., None)])
        for x in ('读失败', '写失败', '声道 4', '声道 7'):
            self.assertIn(x, result.error)
        self.pvol.SetMasterVolumeLevelScalar.assert_not_called()

    def test_own_session_channels_and_independent_interfaces(self):
        session, simple, channel = self.attach_session()
        channel.GetChannelVolume.side_effect = [0., .5, 1., .8]
        simple.GetMasterVolume.side_effect = OSError('主音量不可用')
        channel.SetChannelVolume.side_effect = [None, OSError('单声道失败'), None]
        r = g.ensure_dualsense_ready(PAD)
        self.assertTrue(r.fixed and r.session_fixed)
        self.assertIn('主音量不可用', r.error)
        self.assertIn('单声道失败', r.error)
        self.assertEqual(channel.SetChannelVolume.call_args_list, [call(0, 1., None), call(1, 1., None), call(3, 1., None)])
        channel.reset_mock()
        r = g.ensure_dualsense_ready(PAD, pid=os.getpid() + 1)
        self.assertFalse(r.fixed)
        self.assertEqual(r.error, '仅允许调整当前进程音频会话')
        channel.GetChannelVolume.assert_not_called()
        channel.SetChannelVolume.assert_not_called()

    def test_multi_process_session_matching_first_pid_is_never_changed(self):
        session, simple, channel = self.attach_session(hr=0x0889000D)
        simple.GetMute.return_value = 1
        channel.GetChannelVolume.return_value = 0.
        r = g.ensure_dualsense_ready(PAD)
        self.assertFalse(r.session_fixed or r.error)
        simple.GetMute.assert_not_called()
        channel.GetChannelCount.assert_not_called()
        self.assertEqual(session.QueryInterface.call_args_list, [call(g.IAudioSessionControl2)])

    def test_virtual_endpoint_repairs_only_its_own_session(self):
        session, simple, channel = self.attach_session()
        self.sessions.GetCount.return_value = 0
        channel.GetChannelVolume.side_effect = [1., 1., .25, 1.]
        vs = self.vmgr.GetSessionEnumerator.return_value
        vs.GetCount.return_value = 1
        vs.GetSession.return_value = session
        r = g.ensure_dualsense_ready(PAD, auto_virtual=True)
        self.assertTrue(r.fixed and r.session_fixed and r.virtual_fixed)
        channel.SetChannelVolume.assert_called_once_with(2, 1., None)
        self.assertFalse(r.error)

    def test_sdk_method_order_and_channel_iid(self):
        self.assertEqual(str(g.IChannelAudioVolume._iid_).upper(), '{1C158861-B533-4B30-B1CF-E853E51C59B8}')
        self.assertEqual([m.name for m in g.IChannelAudioVolume._methods_],
                         ['GetChannelCount', 'SetChannelVolume', 'GetChannelVolume', 'SetAllVolumes', 'GetAllVolumes'])
        self.assertEqual([m.name for m in g.IAudioEndpointVolume._methods_], [
            'RegisterControlChangeNotify', 'UnregisterControlChangeNotify', 'GetChannelCount',
            'SetMasterVolumeLevel', 'SetMasterVolumeLevelScalar', 'GetMasterVolumeLevel', 'GetMasterVolumeLevelScalar',
            'SetChannelVolumeLevel', 'SetChannelVolumeLevelScalar', 'GetChannelVolumeLevel',
            'GetChannelVolumeLevelScalar', 'SetMute', 'GetMute', 'GetVolumeStepInfo', 'VolumeStepUp',
            'VolumeStepDown', 'QueryHardwareSupport', 'GetVolumeRange'])
        self.assertEqual(tuple(g.IAudioEndpointVolume._methods_[-1].argtypes), (ctypes.POINTER(ctypes.c_float),) * 3)

    def test_auto_virtual_single_snapshot_only_unambiguous_sony(self):
        self.vvol.GetMute.return_value = 1
        self.assertFalse(g.ensure_dualsense_ready(PAD).virtual_fixed)
        self.chain.reset_mock()
        self.assertTrue(g.ensure_dualsense_ready(PAD, auto_virtual=True).virtual_fixed)
        self.assertEqual(self.chain.call_args_list, [call(self.pdev), call(self.vdev)])
        other = Mock()
        for name, chain in ((VIRTUAL.upper(), [r'PCI\SPEAKER']), ('又一台 DualSense', [REAL_ID, r'ROOT\USBIP'])):
            self.chains[other] = chain
            self.enum.return_value = [(PAD, self.pdev), (VIRTUAL, self.vdev), (name, other)]
            self.assertFalse(g.ensure_dualsense_ready(PAD, auto_virtual=True).virtual_fixed)
            other.Activate.assert_not_called()
        self.enum.return_value = [(PAD, self.pdev), (VIRTUAL, self.vdev)]
        self.chains[self.vdev] = [r'ROOT\USBIP']
        self.assertFalse(g.ensure_dualsense_ready(PAD, auto_virtual=True).virtual_fixed)
        self.assertEqual(self.vvol.SetMute.call_count, 1)

    def test_inspection_read_only_and_complete_even_on_partial_failure(self):
        _, simple, channel = self.attach_session()
        self.mono.return_value = True
        self.pvol.GetMute.return_value = 1
        self.pvol.GetMasterVolumeLevelScalar.return_value = .25
        self.pvol.GetChannelVolumeLevelScalar.side_effect = [1., .5, 0., OSError('只读失败')]
        simple.GetMute.return_value = 1
        simple.GetMasterVolume.return_value = .3
        channel.GetChannelVolume.side_effect = [1., 0., .2, .4]
        data = g.inspect_dualsense_audio()
        self.assertTrue(data['mono_audio'])
        self.assertFalse(data['error'])
        self.assertEqual([ep['name'] for ep in data['endpoints']], [PAD, VIRTUAL])
        ep, virtual = data['endpoints']
        self.assertEqual((ep['sony_usb'], ep['is_edge'], ep['is_virtual'], virtual['is_edge'], virtual['is_virtual']),
                         (True, False, False, True, True))
        self.assertEqual((ep['muted'], ep['master_volume'], ep['channel_volumes']), (True, .25, [1., .5, 0., None]))
        self.assertEqual((ep['mix_channels'], ep['mix_rate']), (4, 48000))
        self.assertEqual((ep['session_muted'], ep['session_volume'], ep['session_channels']), (True, .3, [1., 0., .2, .4]))
        self.assertIn('只读失败', ep['error'])
        self.assertTrue(all(not str(c[0]).startswith('Set') for obj in (self.pvol, self.vvol, simple, channel)
                            for c in obj.mock_calls))
        self.sdev.Activate.assert_not_called()
        self.assertEqual(self.init.call_count, self.uninit.call_count)

    def test_cross_process_pid_is_read_only(self):
        other = os.getpid() + 1
        _, simple, channel = self.attach_session(pid=other)
        simple.GetMute.return_value = 1
        channel.GetChannelVolume.return_value = .25
        self.pvol.GetMute.return_value = self.vvol.GetMute.return_value = 1
        denied = g.ensure_dualsense_ready(PAD, VIRTUAL, pid=other)
        self.assertEqual(denied.error, '仅允许调整当前进程音频会话')
        self.assertFalse(denied.fixed or denied.checked)
        self.init.assert_not_called()
        self.enum.assert_not_called()
        report = g.inspect_dualsense_audio(pid=other)
        self.assertFalse(report['error'])
        ep = report['endpoints'][0]
        self.assertTrue(ep['session_muted'])
        self.assertEqual(ep['session_channels'], [.25] * 4)
        for obj in (self.pvol, self.vvol, simple, channel):
            self.assertFalse(any(c[0].startswith('Set') for c in obj.mock_calls))

    def test_third_party_or_unverified_bus_cannot_be_written(self):
        from unittest.mock import MagicMock
        self.vvol.GetMute.return_value = 1
        positives = (([EDGE_ID, r'ROOT\USB\0000'], 'uSbIp2_UDE'),
                     ([EDGE_ID, r'USBIP\VirtualBus'], None),
                     ([REAL_ID, r'ROOT\USBIP_WIN2\0000'], None))
        negatives = (([REAL_ID, r'ROOT\USB\0000'], None),
                     ([REAL_ID, r'ROOT\USB\0000'], ''),
                     ([REAL_ID, r'ROOT\USB\0000'], 'MISSING_VAL'),
                     ([REAL_ID, r'NOTUSBIP\Bus\0000'], None),
                     ([REAL_ID, r'ROOT\FAKEUSBIPBUS\0000'], None),
                     ([EDGE_ID, r'ROOT\ORAYUSBVHCI\0000'], None),
                     ([REAL_ID, r'ROOT\SYSTEM\0000', r'USBIP\VirtualBus'], None),
                     ([REAL_ID, r'ROOT\VIGEMBUS\0000', r'ROOT\USB\0000'], 'usbip2_ude'),
                     ([REAL_ID, r'ROOT\USB\0000', r'ROOT\VDVGE\0000'], 'usbip2_ude'),
                     ([REAL_ID, r'ROOT\USB\0000'], 'OtherUsbBus'),
                     ([REAL_ID, r'ROOT\OTHER\0000'], None),
                     ([r'USB\VID_1234&PID_9876\123', r'ROOT\USB\0000'], 'usbip2_ude'))
        for entries, expected in ((positives, True), (negatives, False)):
            for chain, service in entries:
                with self.subTest(chain=chain, service=service):
                    self.chains[self.vdev] = chain
                    open_err = FileNotFoundError() if service is None else None
                    query_err = FileNotFoundError() if service == 'MISSING_VAL' else None
                    with patch.object(g.winreg, 'OpenKey', return_value=MagicMock(),
                                      side_effect=open_err) as opened, \
                            patch.object(g.winreg, 'QueryValueEx',
                                         return_value=(service, g.winreg.REG_SZ),
                                         side_effect=query_err) as query:
                        for target in (None, VIRTUAL):
                            self.vvol.reset_mock()
                            r = g.ensure_dualsense_ready(PAD, target, auto_virtual=not target)
                            self.assertIs(r.virtual_fixed, expected)
                            self.assertEqual(self.vvol.SetMute.call_count, int(expected))
                        if chain == [EDGE_ID, r'ROOT\USB\0000'] and service:
                            opened.assert_called_with(g.winreg.HKEY_LOCAL_MACHINE,
                                                      r'SYSTEM\CurrentControlSet\Enum\ROOT\USB\0000')
                            self.assertEqual(query.call_args.args[1], 'Service')

    def test_incomplete_enumeration_fails_closed_only_where_needed(self):
        self.pvol.GetMute.return_value = self.vvol.GetMute.return_value = 1
        for label in ('', None, 0):
            for chain, reject in (([], True), ([EDGE_ID, r'ROOT\USBIP'], True), ([r'PCI\SPEAKER'], False)):
                with self.subTest(label=label, chain=chain):
                    self.enum.return_value = [(PAD, self.pdev), (VIRTUAL, self.vdev), (label, self.sdev)]
                    self.chains[self.sdev] = chain
                    self.pvol.reset_mock(); self.vvol.reset_mock()
                    r = g.ensure_dualsense_ready(PAD, auto_virtual=True)
                    self.assertIs(r.fixed, not reject)
                    self.assertEqual(r.error, '音频端点枚举不完整，拒绝调整' if reject else '')
                    self.assertEqual(self.pvol.SetMute.call_count, int(not reject))
                    self.vvol.SetMute.assert_not_called()
                    self.assertIsNone(g._unique_virtual(self.enum.return_value, self.pdev))
        with patch.object(g, '_identity', side_effect=OSError('设备移除')):
            with self.assertRaisesRegex(ValueError, '音频端点枚举不完整，拒绝调整'):
                g._verified(self.enum.return_value, PAD, False)

    def test_standalone_guard_replaces_stale_result_only_after_completion(self):
        out = ds_audio.HapticOut.__new__(ds_audio.HapticOut)
        out.stream, out.dev = None, {'name': PAD}
        out._guard_poll_at = 0
        guard = out.endpoint_guard = g.DualSenseEndpointGuard()
        old = out.endpoint_fix = g.EndpointFixResult(PAD, error='旧错误', channel_warning='旧告警')
        clean = g.EndpointFixResult(PAD, checked=True)
        warn = g.EndpointFixResult(PAD, channel_warning='新告警')
        with patch.object(g.threading, 'Thread'), patch.object(ds_audio.time, 'monotonic', side_effect=[1., 1.3, 4.2, 4.5]):
            out.check_callback()
            self.assertIs(out.endpoint_fix, old)
            guard._results.put((guard._generation, clean))
            out.check_callback()
            self.assertIs(out.endpoint_fix, clean)
            out.check_callback()
            self.assertIs(out.endpoint_fix, clean)
            guard._results.put((guard._generation, warn))
            out.check_callback()
            self.assertIs(out.endpoint_fix, warn)

    def test_mono_and_mix_warnings_coexist(self):
        self.mono.return_value = True
        self.mix.return_value = (2, 44100)
        r = g.ensure_dualsense_ready(PAD)
        self.assertFalse(r.fixed)
        self.assertIn('关闭 Windows 单声道', r.channel_warning)
        self.assertIn('2 声道/44100', r.channel_warning)

    def test_poll_delivers_warning_and_error_but_clean_completion_only_as_status(self):
        guard = g.DualSenseEndpointGuard()
        with patch.object(g.threading, 'Thread'):
            for n, result in enumerate((g.EndpointFixResult(PAD, channel_warning='单声道'),
                                        g.EndpointFixResult(PAD, error='设备失联'), g.EndpointFixResult(PAD, checked=True))):
                self.assertIsNone(guard.poll(n * 4., PAD, auto_virtual=True))
                guard._results.put((guard._generation, result))
                out = guard.poll(n * 4. + .1, PAD, auto_virtual=True)
                self.assertIs(out, result if n < 2 else None)
                self.assertIs(guard.last_result, result)

    def test_async_switch_close_and_throttle(self):
        guard = g.DualSenseEndpointGuard()
        entered, release = threading.Event(), threading.Event()
        calls, active_after_switch = [], []
        def slow(name, virtual, pid, limit, active, auto_virtual=False):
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


class WinApiContractTests(unittest.TestCase):
    def test_device_id_vtable_and_owned_string_lifetime(self):
        import pad_speaker as p
        get_id = next(m for m in p.IMMDevice._methods_ if m.name == 'GetId')
        self.assertEqual(tuple(get_id.argtypes), (ctypes.POINTER(ctypes.c_void_p),))
        d = Mock()
        buf = ctypes.create_unicode_buffer('扬声器-{测试}')
        address = ctypes.addressof(buf)
        with patch.object(ctypes.windll.ole32, 'CoTaskMemFree') as free:
            for raw in ('mock', None, 0):
                d.GetId.return_value = raw
                self.assertEqual(p.device_id(d), raw or '')
            free.assert_not_called()
            for raw in (address, ctypes.c_void_p(address)):
                d.GetId.return_value = raw
                self.assertEqual(p.device_id(d), buf.value)
            with patch.object(ctypes, 'wstring_at', side_effect=ValueError('读取失败')):
                with self.assertRaisesRegex(ValueError, '读取失败'):
                    p.device_id(d)
            self.assertEqual([c.args[0].value for c in free.call_args_list], [address] * 3)

    def test_property_failure_releases_variant_and_preserves_enumeration_slot(self):
        import pad_speaker as p
        d, other, en = Mock(), Mock(), Mock()
        value = p.PROPVARIANT(vt=31, val=1)
        d.OpenPropertyStore.return_value.GetValue.return_value = value
        with patch.object(ctypes, 'wstring_at', side_effect=ValueError('损坏名称')), \
                patch.object(ctypes.windll.ole32, 'PropVariantClear') as clear:
            with self.assertRaisesRegex(ValueError, '损坏名称'):
                p._friendly(d)
            self.assertIs(clear.call_args.args[0]._obj, value)
            clear.assert_called_once()
        col = en.EnumAudioEndpoints.return_value
        col.GetCount.return_value = 2
        col.Item.side_effect = [d, other]
        with patch.object(p, '_friendly', side_effect=[OSError('属性丢失'), PAD]):
            self.assertEqual(p.render_endpoints(en), [('', d), (PAD, other)])

    def test_read_mono_registry_uses_hkcu_dword_only(self):
        from unittest.mock import MagicMock
        reg = g.winreg
        with patch.object(reg, 'OpenKey', return_value=MagicMock()) as opened, patch.object(reg, 'QueryValueEx') as query, \
                patch.object(reg, 'SetValueEx') as forbid:
            for val, kind, expected in ((1, reg.REG_DWORD, True), (0, reg.REG_DWORD, False), ('1', reg.REG_SZ, False)):
                query.return_value = val, kind
                self.assertIs(g._mono_audio(), expected)
            opened.assert_called_with(reg.HKEY_CURRENT_USER, r'Software\Microsoft\Multimedia\Audio')
            self.assertEqual(query.call_args.args[1], 'AccessibilityMonoMixState')
            query.side_effect = FileNotFoundError()
            self.assertFalse(g._mono_audio())
            forbid.assert_not_called()

    def test_comtypes_real_channel_abi_with_in_memory_com_object(self):
        class Volume(g.comtypes.COMObject):
            _com_interfaces_ = [g.IChannelAudioVolume]

            def IChannelAudioVolume_GetChannelCount(self, this, count):
                count[0] = 4
                return 0

            def IChannelAudioVolume_GetChannelVolume(self, this, index, value):
                value[0] = self.levels[index]
                return 0

            def IChannelAudioVolume_SetChannelVolume(self, this, index, value, context):
                self.levels[index] = value
                return 0

            def IChannelAudioVolume_SetAllVolumes(self, this, count, source, context):
                self.levels = [source[i] for i in range(count)]
                return 0

            def IChannelAudioVolume_GetAllVolumes(self, this, count, dest):
                for i in range(count):
                    dest[i] = self.levels[i]
                return 0

        obj = Volume()
        obj.levels = [1., 1., 0., .25]
        volume = obj.QueryInterface(g.IChannelAudioVolume)
        self.assertEqual(volume.GetChannelCount(), 4)
        self.assertAlmostEqual(volume.GetChannelVolume(3), .25)
        volume.SetChannelVolume(2, 1., None)
        self.assertEqual(obj.levels, [1., 1., 1., .25])
        source = (ctypes.c_float * 4)(.5, 1., .25, .75)
        dest = (ctypes.c_float * 4)()
        volume.SetAllVolumes(4, source, None)
        volume.GetAllVolumes(4, dest)
        self.assertEqual(list(dest), list(source))


if __name__ == '__main__':
    unittest.main()
