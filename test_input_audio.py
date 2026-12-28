import queue
import socket
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import ds_audio
import xds
import ds_hid
import proc_loopback as plb
import ps5_haptics_app as app
from pad_input import ButtonMap, KeyOutput


class SystemCheck(unittest.TestCase):
    def test_powershell_unicode(self):
        from sysfix import _ps
        self.assertEqual(_ps("Write-Output 'USB 音频设备'"), 'USB 音频设备')


class NativeReports(unittest.TestCase):
    @staticmethod
    def capture(rows):
        sent = []
        pad = xds.VirtualDualSense()
        pad.sock = SimpleNamespace(sendall=sent.append)
        # Backlogged USB reports can be delivered together by the HID reader.
        with patch('xds.time.perf_counter', return_value=1.0):
            for seq, buttons, misc, finger in rows:
                r = bytearray(64)
                r[0], r[7], r[8], r[9], r[10], r[33], r[37] = 1, seq, 8, buttons, misc, finger, 128
                pad.forward(ButtonMap({'square': 'circle'}).apply(bytes(r)))
        return [frame[3:] for frame in sent]

    def test_counter_does_not_bypass_throttling(self):
        sent = self.capture([(seq, 0, 0, 128) for seq in (254, 255, 0, 1)])
        self.assertEqual(len(sent), 1)

    def test_touch_edges_even_without_a_click(self):
        sent = self.capture([(0, 0, 0, finger) for finger in (128, 1, 129, 2, 130)])
        self.assertEqual([state[13] for state in sent], [0, 1, 0, 1, 0])

    def test_touch_click_and_held_shoulders(self):
        buttons = [(0, 0), (0, 2), (0, 0), (1, 0), (3, 0), (1, 0), (0, 0)]
        sent = self.capture([(i, b, m, 128) for i, (b, m) in enumerate(buttons)])
        self.assertEqual([(s[8], s[7] & 2) for s in sent], buttons)


    def test_edge_bits_motion_and_both_contacts(self):
        pad = xds.VirtualDualSense()
        sent = []
        pad.sock = SimpleNamespace(sendall=sent.append)
        r = bytearray(ds_hid.NEUTRAL_INPUT)
        with patch('xds.time.perf_counter', return_value=1):
            pad.forward(r)
            for bit in (8, 16, 32, 64, 128):
                r[10] = bit
                pad.forward(r)
            self.assertEqual(len(sent), 1)
            for offset in (33, 37, 33, 37):
                r[offset] ^= 128
                pad.forward(r)
            self.assertEqual([(p[16], p[21]) for p in sent], [(0,0), (1,0), (1,1), (0,1), (0,0)])
            for value in (10, 11, 10, 128, 127, 0):
                r[5] = value
                pad.forward(r)
            self.assertEqual([p[7] for p in sent[5:]], [10, 128, 127, 0])

    def test_consumed_chord_waits_for_neutral(self):
        mapping = ButtonMap({'L1+R1': 'cross', 'L1': 'combo:L1+key:A'})
        r = bytearray(ds_hid.NEUTRAL_INPUT)
        for bits in (3, 1, 3, 2, 0):
            r[9] = bits
            out = mapping.apply(r)
            self.assertEqual(out[8] & 32, 32 if bits == 3 else 0)
            self.assertEqual(out[9] & 3, 0)
            self.assertFalse(mapping.active_key_targets(r))
        r[9] = 1
        self.assertEqual(mapping.apply(r)[9], 1)
        self.assertEqual(mapping.active_key_targets(r), {'key:A'})

    def test_concurrent_press_release_is_ordered(self):
        sent = []
        keys = KeyOutput(lambda *args: sent.append(args))
        entered, resume = threading.Event(), threading.Event()
        put = keys._q.put
        def gate(item):
            if item and item[0][1]:
                entered.set()
                resume.wait(2)
            put(item)
        with patch.object(keys._q, 'put', side_effect=gate):
            macro = threading.Thread(target=keys.sync, args=({'key:A'},))
            macro.start()
            self.assertTrue(entered.wait(1))
            locked = keys._lock.locked()
            reader = threading.Thread(target=keys.release_all)
            reader.start()
            resume.set()
            macro.join(2)
            reader.join(2)
            keys.close()
        self.assertTrue(locked)
        self.assertEqual(sent, [('key:A', True), ('key:A', False)])


class LiveInput(unittest.TestCase):
    def test_remove_mapping_during_hid_read(self):
        from concurrent.futures import ThreadPoolExecutor
        for pad_filter in (None, app.InputFilter()):
            with self.subTest(takeover=pad_filter is not None):
                mapped = app._MappedInput({'mute': 'key:A'})
                mapped.output = Mock()
                report = bytearray(ds_hid.NEUTRAL_INPUT)
                report[10] = 4
                entered, resume, replacing = threading.Event(), threading.Event(), threading.Event()
                old_targets = mapped.mapping.active_key_targets
                def targets(data):
                    entered.set()
                    resume.wait(2)
                    return old_targets(data)
                def remove():
                    replacing.set()
                    mapped.replace({})
                with patch.object(mapped.mapping, 'active_key_targets', targets), ThreadPoolExecutor(2) as pool:
                    read = pool.submit(mapped.process, report, pad_filter)
                    self.assertTrue(entered.wait(1))
                    swap = pool.submit(remove)
                    self.assertTrue(replacing.wait(1))
                    try:
                        self.assertFalse(swap.done())
                    finally:
                        resume.set()
                    read.result(1)
                    swap.result(1)
                mapped.process(report, pad_filter)
                mapped._sync()  # even a delayed macro callback must see the cleared direct keys
                self.assertEqual([c[0] for c in mapped.output.method_calls], ['sync', 'release_all', 'sync'])
                self.assertEqual(mapped.output.sync.call_args_list[0].args, ({'key:A'},))
                mapped.output.sync.assert_called_with(set())


class UITransitions(unittest.TestCase):
    def test_wait_for_runner_and_exclude_competing_actions(self):
        from ui_scifi import _RunnerTransitions
        for operation in ('language', 'restart', 'repair', 'close'):
            with self.subTest(operation=operation):
                root, stop, action, competing = Mock(), Mock(), Mock(), Mock()
                running = Mock(return_value=True)
                ui = _RunnerTransitions(root, running, stop)
                if operation == 'close':
                    ui.close()
                elif operation == 'repair':
                    ui.request(lambda: ui.start_repair(action))
                else:
                    ui.request(action)
                stop.assert_called_once()
                for _ in range(120):  # longer than the former 8/10 s deadlines
                    root.after.call_args.args[1]()
                self.assertTrue(ui.busy())
                ui.request(competing)
                competing.assert_not_called()
                action.assert_not_called()
                root.destroy.assert_not_called()
                running.return_value = False
                root.after.call_args.args[1]()
                if ui.repair is not None:
                    ui.repair.join(1)
                    root.after.call_args.args[1]()
                if operation == 'close':
                    root.destroy.assert_called_once()
                else:
                    action.assert_called_once()
                    self.assertFalse(ui.busy())

    def test_close_waits_for_repair_and_supersedes_restart(self):
        from ui_scifi import _RunnerTransitions
        root, running, start = Mock(), Mock(return_value=False), Mock()
        ui = _RunnerTransitions(root, running, Mock())
        release = threading.Event()
        ui.request(lambda: ui.start_repair(lambda: release.wait(2)))
        worker = ui.repair
        try:
            ui.request(start)
            ui.close()
            root.after.call_args.args[1]()
            start.assert_not_called()
            root.destroy.assert_not_called()
        finally:
            release.set()
            worker.join(1)
        root.after.call_args.args[1]()
        root.destroy.assert_called_once()


class HostRecovery(unittest.TestCase):
    def test_port_timeout_or_cancel_terminates_only_spawned_host(self):
        import subprocess
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                stop, exited = threading.Event(), threading.Event()
                proc = Mock(pid=4242)
                proc.wait.side_effect = [subprocess.TimeoutExpired('host', 0), 0]
                proc.kill.side_effect = exited.set
                def blocked(size):
                    if cancel:
                        stop.set()
                    exited.wait(2)
                    return b''
                proc.stdout.readline.side_effect = blocked
                host = xds.VirtualDualSense()
                with patch.object(xds, 'Vhci') as vhci, patch.object(xds, 'host_command', return_value=['host']), \
                        patch.object(xds.subprocess, 'Popen', return_value=proc), patch.object(xds, '_kill_process_tree') as kill:
                    vhci.return_value.interfaces.return_value = []
                    with self.assertRaisesRegex(RuntimeError, '取消' if cancel else '超时'):
                        host.open(cancel=stop, port_timeout=1 if cancel else 0.05)
                    kill.assert_called_once_with(proc.pid)
                    self.assertTrue(exited.is_set())
                    self.assertIsNone(host.proc)
                    self.assertIsNone(host.sock)

    def test_runner_cancels_startup_before_restoring_hidhide(self):
        with TemporaryDirectory() as tmp:
            runner = app.Runner(dict(app.DEFAULTS, mode='原生透传'), Mock())
            host, iso, hid, out = Mock(), Mock(), Mock(), Mock()
            out.dev = {'name': 'DualSense'}
            hid.firmware_info.return_value = None
            hid.read_error = None
            src = dict(maxInputChannels=2, defaultSampleRate=48000, name='test')
            def cancel_start(cancel):
                cancel.set()
                raise xds.HostStartupCancelled('VIIPERHost 启动已取消')
            host.open.side_effect = cancel_start
            with patch.object(app, 'ROOT', Path(tmp)), patch.object(app, 'find_path', return_value=(b'p', 0x0ce6)), \
                    patch.object(app, 'DualSenseHID', return_value=hid), patch.object(app, 'Isolation', return_value=iso), \
                    patch.object(app, 'VirtualDualSense', return_value=host), patch('audio_default.DefaultOutputWatcher', side_effect=OSError()), \
                    patch.object(runner, '_open_audio', return_value=(None, src, None, out)):
                runner.run()
            host.open.assert_called_once_with(cancel=runner.stop_ev)
            self.assertFalse((Path(tmp) / 'last-error.txt').exists())
            iso.close.assert_called_once()
            hid.start_reader.assert_not_called()

    def test_hidhide_verifies_receipt_before_unlink(self):
        from takeover import Isolation
        with TemporaryDirectory() as tmp:
            iso = Isolation(Mock())
            iso.path = Path(tmp) / 'isolation-restore.json'
            iso.path.write_text('{}')
            iso.receipt = dict(devices=['HID-PAD'], apps=['app.exe'], restore_cloak_off=True, restore_inv_on=True)
            restored = '--inv-on --cloak-off'
            for state in ('', '--inv-on --cloak-on', '--inv-off --cloak-off',
                          restored + ' --dev-hide "hid-pad"', restored + ' --dev-hide HID-PAD',
                          restored + ' --app-reg "APP.EXE"'):
                iso.hh = Mock(side_effect=['', state])
                with self.assertRaisesRegex(RuntimeError, '保留恢复回执'):
                    iso.close()
                self.assertTrue(iso.path.exists())
                self.assertIsNotNone(iso.receipt)
                self.assertEqual(iso.hh.call_count, 2)
            iso.hh = Mock(side_effect=['', restored + ' --dev-hide "HID-PAD-OTHER"'])
            iso.close()
            self.assertFalse(iso.path.exists())
            self.assertIsNone(iso.receipt)

    def test_partial_read_timeout_then_eof(self):
        pad = xds.VirtualDualSense()
        pad.sock = Mock()
        pad.sock.recv.side_effect = [b'O', socket.timeout(), b'\x04\0', b'\x0d\0\0\0', b'L\x03\0', b'\1ok', b'']
        pad._read_loop()
        self.assertEqual(pad.sock.recv.call_args_list[0].args, (3,))
        self.assertEqual(list(pad.logs), [(1, 'ok')])
        self.assertFalse(pad.ready.is_set())
        with self.assertRaisesRegex(RuntimeError, 'VIIPERHost'):
            pad.check_health()

    def test_intentional_close_is_quiet(self):
        pad = xds.VirtualDualSense()
        pad.ready.set()
        pad.sock = Mock()
        pad.close()
        pad._read_loop()
        self.assertIsNone(pad.error)
        self.assertFalse(pad.ready.is_set())

    def test_runner_releases_isolation_on_host_failure(self):
        for failure in ('eof', 'timeout', 'broken'):
            with self.subTest(failure=failure), TemporaryDirectory() as tmp:
                logs = []
                runner = app.Runner(dict(app.DEFAULTS, speaker_mode='关闭', ww_fx=False,
                                         ww_vision=False, voice_gate=False), logs.append)
                host = xds.VirtualDualSense()
                host.sock = Mock()
                host.ready.set()
                hid, iso, out = Mock(), Mock(), Mock()
                out.dev = {'name': 'DualSense'}
                out.failure = hid.read_error = None
                hid.firmware_info.return_value = None
                def disconnect(*_):
                    if failure == 'eof':
                        host.sock.recv.return_value = b''
                        host._read_loop()
                    else:
                        host.sock.sendall.side_effect = socket.timeout() if failure == 'timeout' else BrokenPipeError()
                        with self.assertRaises(RuntimeError):
                            host.forward(ds_hid.NEUTRAL_INPUT)
                hid.start_reader.side_effect = disconnect
                src = dict(maxInputChannels=2, defaultSampleRate=48000, name='test')
                with patch.object(app, 'ROOT', Path(tmp)), patch.object(app, 'find_path', return_value=(b'p', 0x0ce6)), \
                        patch.object(app, 'DualSenseHID', return_value=hid), patch.object(app, 'Isolation', return_value=iso), \
                        patch.object(app, 'VirtualDualSense', return_value=host), patch.object(host, 'open'), \
                        patch.object(runner, '_open_audio', return_value=(None, src, None, out)), \
                        patch('audio_default.DefaultOutputWatcher', side_effect=OSError()), patch.object(plb.ProcSource, 'start'), \
                        patch.object(runner.q, 'get', side_effect=AssertionError('未检查断链')) as get:
                    runner.run()
                get.assert_not_called()
                iso.close.assert_called_once()
                hid.close.assert_called_once()
                self.assertFalse(runner.stats['takeover'])
                self.assertTrue(any('VIIPERHost' in msg for msg in logs), logs)
                self.assertEqual(host.frames['in'], 0)


class CaptureHealth(unittest.TestCase):
    def test_effective_mode_recovery_profiles_and_silent_diagnostics(self):
        games = [dict(own=True, name='同名', exe=exe, settings=dict(voice_gate=False, grip_gain=gain))
                 for exe, gain in [('a.exe', 0.5), ('b.exe', 0.8)]]
        scene = dict(suppress_background=True, mode='原生透传', speaker_mode='关闭')
        cfg = dict(app.DEFAULTS, mode='普通', user_games=games, scenes={'游戏': scene}, capture='系统', source_hint='test')
        logs = []
        runner = app.Runner(cfg, logs.append)
        iso, hid, out, stale = Mock(), Mock(), Mock(), Mock()
        iso.open.side_effect = app.IsolationUnavailable('隐藏超时')
        hid.read_error = hid.firmware_info.return_value = out.failure = None
        hid.last = (None, None)
        hid.l2 = hid.r2 = hid.reopen_count = 0
        hid.poll_input.return_value = (0, 0)
        hid.buttons.drain.return_value = ()
        stale.dev = out.dev = {'name': 'pad'}
        stale.failure = None
        stale.check_callback.side_effect = lambda: setattr(stale, 'failure', OSError('回调超时'))
        out.output_peak = 0.42
        src = dict(maxInputChannels=2, defaultSampleRate=48000, name='test')
        now = [100.]
        def get(timeout):
            now[0] += timeout
            if now[0] > 131:
                runner.stop_ev.set()
            raise queue.Empty
        def foreground(*args):
            return 'a.exe' if now[0] < 101 else 'b.exe'
        order = []
        stale.close.side_effect = lambda: order.append('close')
        guard, combat = Mock(), Mock()
        guard.poll.return_value = None
        guard.invalidate.side_effect = lambda: order.append('invalidate')
        combat.reset.side_effect = lambda: order.append('reset')
        with TemporaryDirectory() as tmp, patch.object(app, 'ROOT', Path(tmp)), \
                patch.object(app, 'DualSenseEndpointGuard', return_value=guard), \
                patch.object(app, 'WWCombatHaptics', return_value=combat), \
                patch.object(app, 'find_path', return_value=(b'p', 0x0ce6)), patch.object(app, 'DualSenseHID', return_value=hid), \
                patch.object(app, 'Isolation', return_value=iso), patch.object(app, 'VirtualDualSense') as host, \
                patch.object(runner, '_open_audio', side_effect=[(None, src, Mock(), stale), (None, src, Mock(), out)]) as opened, \
                patch.object(app, 'pa_end'), patch.object(app, 'foreground_exe', side_effect=foreground), \
                patch.object(app, 'foreground_window', return_value=1), patch.object(app, 'EventFX') as fx, \
                patch.object(app, 'load_event_fx', return_value={'rules': [{}], 'log_dir': tmp}), \
                patch('audio_default.DefaultOutputWatcher', side_effect=OSError()), patch.object(plb.ProcSource, 'start'), \
                patch.object(app.time, 'monotonic', side_effect=lambda: now[0]), patch.object(runner.q, 'get', side_effect=get):
            runner.run()
        self.assertFalse(any('出错' in msg or '处理暂停了' in msg for msg in logs), logs)
        self.assertTrue(any('最长处理时间 0 ms' in msg and '峰值 0.42' in msg and '限幅衰减采样' in msg for msg in logs))
        self.assertEqual(opened.call_count, 2)
        self.assertLess(order.index('invalidate'), order.index('close'))
        self.assertLess(order.index('reset'), order.index('close'))
        iso.open.assert_called_once()
        self.assertTrue(iso.close.called)
        host.assert_not_called()
        fx.assert_not_called()
        self.assertEqual(runner.start_cfg['mode'], '普通')
        self.assertEqual(runner.stats['mode'], '普通')
        self.assertFalse(runner.start_cfg['voice_gate'])
        self.assertEqual(runner.start_cfg['grip_gain'], 0.5)
        self.assertEqual(runner.cfg['grip_gain'], 0.8)

    def test_idle_event_output_advances_without_allocating(self):
        from event_fx import EventFX
        fx = EventFX({'rules': [], 'ww_rules': []})
        with patch.object(fx, 'render') as render:
            self.assertIsNone(fx.render_active(480))
            render.assert_not_called()
        self.assertEqual(fx.clock, 480)
        self.assertFalse(fx.has_native_gain())

    def test_six_seconds_silent_probe_budget_and_queue_drops(self):
        stop = threading.Event()
        q = queue.Queue(maxsize=1)
        q.put(None)
        src = plb.ProcSource(q, lambda _: None, stop, lambda _: (123, 'game.exe'))
        src.request = ('game', ())
        tick = [0]
        def read(ms):
            tick[0] += ms
            if tick[0] > 6000:
                stop.set()
                return np.ones(8)
            return np.empty(0)
        with patch.object(plb.time, 'monotonic', side_effect=lambda: tick[0]/1000), \
                patch.object(plb, 'ProcessLoopback') as capture, patch.object(plb, '_pid_has_audio', return_value=False) as probe, \
                patch.object(plb.comtypes, 'CoInitializeEx') as init, patch.object(plb.comtypes, 'CoUninitialize') as done:
            capture.return_value.read.side_effect = read
            src.run()
        self.assertTrue(1 <= probe.call_count <= 20, probe.call_count)
        self.assertEqual(src.dropped, 1)
        self.assertEqual(init.call_count, done.call_count)

    def test_com_pairs_on_reopen_and_failed_activation(self):
        with patch.object(plb.comtypes, 'CoInitializeEx') as init, patch.object(plb.comtypes, 'CoUninitialize') as done, \
                patch.object(plb.ProcessLoopback, '_open', side_effect=[None, None, OSError('failed')]):
            for _ in range(2):
                stream = plb.ProcessLoopback(1)
                stream.close()
                stream.close()
            with self.assertRaises(OSError):
                plb.ProcessLoopback(1)
            self.assertEqual((init.call_count, done.call_count), (3, 3))

    def test_activation_timeout_releases_op_and_ignores_late_callback(self):
        handler = plb._Handler()
        def activate(*args):
            args[-1]._obj.value = 123
        with patch.object(plb, '_Handler', return_value=handler), patch.object(handler.done, 'wait', return_value=False), \
                patch.object(plb.ctypes.windll.Mmdevapi, 'ActivateAudioInterfaceAsync', side_effect=activate), \
                patch.object(plb, '_release_raw') as release:
            with self.assertRaises(TimeoutError):
                plb._activate(42)
            self.assertIsNotNone(handler.params)
            self.assertEqual(handler.ActivateCompleted(Mock()), 0)
            self.assertIsNone(handler.op)
            self.assertIsNone(handler.params)
            release.assert_called_once_with(123)

    def test_speaker_tap_waits_for_stalled_capture(self):
        import pad_speaker
        runner = app.Runner(dict(app.DEFAULTS), Mock())
        entered, release = threading.Event(), threading.Event()
        def capture(_tap):
            entered.set()
            release.wait(3)
        with patch.object(pad_speaker, '_last_tap', None), patch.object(pad_speaker.PadSpeakerTap, 'run', capture):
            runner._sync_native('pad', '特殊事件', True)
            old = runner.pad_tap
            try:
                self.assertTrue(entered.wait(1))
                runner._sync_native('pad', '关闭', True)
                self.assertTrue(old.is_alive())
                runner._sync_native('pad', '特殊事件', True)
                self.assertIsNone(runner.pad_tap)
                self.assertTrue(runner._tap_pending)
                self.assertIs(pad_speaker._last_tap, old)
            finally:
                release.set()
                old.join(1)
            runner._sync_native('pad', '特殊事件', True)
            self.assertIsNotNone(runner.pad_tap)
            self.assertIsNot(runner.pad_tap, old)
            runner.pad_tap.join(1)
            self.assertFalse(runner._tap_pending)

    def test_record_twice_same_second_keeps_both_traces_and_wavs(self):
        from pad_speaker import NativeRecording
        import wave
        with TemporaryDirectory() as tmp, patch('pad_speaker.time.strftime', return_value='20260101-000000'):
            for count in (200, 300):
                rec = NativeRecording(Path(tmp), Mock())
                rec.feed(np.ones(count))
                rec.close()
                self.assertFalse(rec.failed)
            self.assertEqual(len(list(Path(tmp).glob('native-*.tsv'))), 2)
            sizes = []
            for wav in Path(tmp).glob('padspk-*.wav'):
                with wave.open(str(wav), 'rb') as clip:
                    sizes.append(clip.getnframes())
            self.assertEqual(sorted(sizes), [200, 300])

    def test_vision_shots_require_recording_or_explicit_opt_in(self):
        runner = app.Runner(dict(app.DEFAULTS, ww_skill_icons=True, ww_skill_shadow=True), Mock())
        for native in (True, False):
            self.assertEqual(runner._vision_outputs(native, None), (True, None))
        vision = app.WWVision(lambda: (0., 0.), shots_dir=None, ocr=False)
        vision._snapshot(np.zeros((3, 3, 3), np.uint8), 'off')
        self.assertIsNone(vision.shot_writer)
        runner.cfg['ww_shots'] = True
        self.assertIsNotNone(runner._vision_outputs(True, None)[1])
        runner.cfg['ww_shots'] = False
        self.assertIsNone(runner._vision_outputs(True, Mock())[1])

    def test_speaker_tap_hot_switch(self):
        self.assertIs(app.DEFAULTS['record_native'], False)
        r = app.Runner(dict(app.DEFAULTS), lambda _: None)
        with patch('pad_speaker._last_tap', None), patch('pad_speaker.PadSpeakerTap') as tap, \
                patch('pad_speaker.NativeRecording') as record:
            tap.return_value.is_alive.return_value = False
            record.return_value.failed = False
            for mode in ('关闭', '全部游戏声'):
                r._sync_native('pad', mode, True)
            tap.assert_not_called()
            r._sync_native('pad', '特殊事件', True)
            r._sync_native('pad', '游戏原生', True)
            tap.return_value.start.assert_called_once()
            r._sync_native('pad', '关闭', True)
            tap.return_value.close.assert_called_once()
            self.assertFalse(r.stop_ev.is_set())
            r.cfg['record_native'] = True
            r._sync_native('pad', '关闭', True)
            self.assertTrue(r.stats['record_native'])
            self.assertEqual(tap.call_count, 2)
            r.cfg['record_native'] = False
            r._sync_native('pad', '全部游戏声', True)
            self.assertIsNone(r.pad_tap)
            record.return_value.close.assert_called_once()

    def test_vision_write_error_stops_recording_on_runner(self):
        from pad_speaker import NativeRecording
        logs = []
        runner = app.Runner(dict(app.DEFAULTS, record_native=True), logs.append)
        with TemporaryDirectory() as tmp, patch('pad_speaker.open') as op, patch.object(app, 'WWVision') as factory:
            runner.recording = NativeRecording(Path(tmp), logs.append)
            factory.return_value.trace.flush.side_effect = OSError('磁盘已满')
            vision = runner._open_vision(Path(tmp) / 'test.tsv', runner.recording)
            vision.trace.flush()
            op.return_value.close.assert_not_called()
            self.assertIsNone(runner._sync_native('pad', '关闭', True))
            op.return_value.close.assert_called_once()
            self.assertFalse(runner.stats['record_native'])
            self.assertFalse(runner.stop_ev.is_set())

    def test_recording_io_errors_are_local(self):
        from pad_speaker import NativeRecording
        for error in ('open', 'write', 'wav', 'close'):
            with self.subTest(error=error), TemporaryDirectory() as tmp, patch('pad_speaker.open') as op, \
                    patch('pad_speaker.wave.open') as wav:
                logs = []
                if error == 'open':
                    op.side_effect = PermissionError()
                if error == 'write':
                    op.return_value.write.side_effect = [None, OSError('disk full')]
                if error == 'wav':
                    wav.return_value.writeframes.side_effect = OSError('disk full')
                op.return_value.close.side_effect = OSError('flush failed')
                rec = NativeRecording(Path(tmp), logs.append)
                rec.write('event')
                rec.feed(np.ones(480))
                rec.close()
                self.assertTrue(rec.failed)
                self.assertEqual(sum('录制失败' in m for m in logs), 1)


class OutputRebind(unittest.TestCase):
    def pick(self, flags, previous, prefer_edge=None):
        devs = [dict(hostApi=1, name=name, maxOutputChannels=4) for name in flags]
        p = SimpleNamespace(get_host_api_info_by_type=lambda _: {'index': 1},
                            get_device_count=lambda: len(devs), get_device_info_by_index=devs.__getitem__)
        with patch.object(ds_audio, '_dualsense_endpoint_flags', return_value=flags):
            dev = ds_audio.find_dualsense_output(p, previous, prefer_edge)
            return dev and dev['name']

    def test_known_model_excludes_wrong_endpoint_even_with_matching_name(self):
        for edge in (True, False):
            name = 'DualSense Edge' if edge else 'DualSense'
            flags = {name: (False, edge)}
            self.assertIsNone(self.pick(flags, None, not edge))
            self.assertIsNone(self.pick(flags, name, not edge))
            self.assertEqual(self.pick(flags, None), name)

    def test_windows_renumbered_pad(self):
        self.assertEqual(self.pick({'15- DualSense': (False, False), '9- DualSense': (True, False)},
                                   '8- DualSense'), '15- DualSense')

    def test_previous_name_reused_by_virtual_pad(self):
        self.assertEqual(self.pick({'8- DualSense': (True, False), '15- DualSense': (False, False)},
                                   '8- DualSense'), '15- DualSense')
        self.assertIsNone(self.pick({'8- DualSense': (True, False)}, '8- DualSense'))

    def test_ambiguous_devices_or_wrong_model(self):
        self.assertIsNone(self.pick({'15- DualSense': (False, False), '16- DualSense': (False, False)},
                                    '8- DualSense'))
        self.assertIsNone(self.pick({'15- DualSense Edge': (False, True)}, '8- DualSense'))

    def test_wait_for_pnp_instead_of_treating_unknown_as_physical(self):
        unknown = {'9- DualSense': (None, False)}
        self.assertIsNone(self.pick(unknown, None))
        self.assertIsNone(self.pick(unknown, '9- DualSense'))
        unknown['15- DualSense'] = (False, False)
        self.assertEqual(self.pick(unknown, '9- DualSense'), '15- DualSense')

    def test_audio_poll_releases_com_reference(self):
        with patch('pad_speaker.render_endpoints', return_value=[]), \
                patch('comtypes.CoInitializeEx') as init, patch('comtypes.CoUninitialize') as done:
            ds_audio._dualsense_endpoint_flags()
            init.assert_called_once()
            done.assert_called_once()

    def test_pnp_failure_cannot_select_virtual(self):
        p = Mock()
        p.get_host_api_info_by_type.return_value = {'index': 1}
        p.get_device_count.return_value = 1
        p.get_device_info_by_index.return_value = dict(hostApi=1, name='DualSense', maxOutputChannels=4)
        with patch.object(ds_audio, '_enumerate_pad_outputs', side_effect=OSError()):
            self.assertIsNone(ds_audio.find_dualsense_output(p, 'DualSense'))

    def test_normal_pad_preference_survives_audio_open(self):
        r = app.Runner(dict(app.DEFAULTS), lambda _: None)
        with patch.object(app, 'rescan'), patch.object(app, 'pa_new'), patch.object(app, 'HapticOut') as out:
            r._open_audio(prefer_edge=False)
            self.assertIs(out.call_args.kwargs['prefer_edge'], False)

    def test_stale_callback_overrides_active_flag(self):
        out = ds_audio.HapticOut.__new__(ds_audio.HapticOut)
        out.stream, out.failure, out._last_cb = Mock(), None, 20
        out.stream.is_active.return_value = True
        with patch.object(ds_audio.time, 'monotonic', return_value=22):
            out.check_callback()
        self.assertIsInstance(out.failure, OSError)

    def test_empty_or_wrong_controller_does_not_reconnect(self):
        h = ds_hid.DualSenseHID.__new__(ds_hid.DualSenseHID)
        h.dev, h.lock, h.reader_stop = Mock(), threading.Lock(), Mock()
        h.reader_stop.wait.return_value = False
        h.path, h.pid, h.identity, h.reopen_count = b'old', 0x0CE6, 'mine', 0
        old, other = Mock(), Mock()
        old.get_serial_number_string.return_value = 'mine'
        old.read.return_value = []
        other.get_serial_number_string.return_value = 'other'
        other.read.return_value = ds_hid.NEUTRAL_INPUT
        devices = iter([old]*8 + [old, other]*52)
        with patch.object(ds_hid.hid, 'device', side_effect=devices), \
                patch.object(ds_hid.hid, 'enumerate', return_value=[dict(path=b'other', product_id=h.pid)]):
            self.assertFalse(h._reopen_reader())
        self.assertEqual(h.reopen_count, 0)
        other.read.assert_not_called()

    def test_controller_ancestry(self):
        classify = ds_audio._classify_audio_parent
        self.assertIsNone(classify([]))
        self.assertIsNone(classify(['USB\\VID_054C', 'USB\\ROOT_HUB30']))
        self.assertTrue(classify(['USB\\ROOT_HUB30', 'ROOT\\USB\\0000']))
        self.assertFalse(classify(['USB\\ROOT_HUB30', 'PCI\\VEN_8086', 'ROOT\\ACPI_HAL']))


class PhaseOneAudio(unittest.TestCase):
    def test_exact_underrun_and_reset(self):
        from pad_speaker import PadSpeakerTap
        tap = PadSpeakerTap('real', Mock(), threading.Event())
        for reset in (False, True):
            tap.buf.append(np.full(1440, -0.4, np.float32))
            tap.n = 1440
            tap.pull(1440)
            if reset:
                tap.reset()
            tail = tap.pull(480)
            if not reset:
                self.assertAlmostEqual(tail[0], -0.4)
                self.assertTrue(np.all(np.diff(tail[:96]) > 0))
            self.assertFalse(tail[0 if reset else 95:].any())
            self.assertFalse(tap.pull(480).any())
        self.assertEqual(tap.underruns, 1)

    def test_speaker_suppression_reuses_level_and_smooths(self):
        from pad_speaker import SpeakerMusicGain
        from voice_gate import GameSoundGate
        gain = SpeakerMusicGain()
        x = np.ones(480, np.float32)
        self.assertIs(gain.apply(x, 1), x)
        gate = GameSoundGate()
        level = gate.gain(x * 0, x * 0)
        with patch.object(GameSoundGate, 'gain', side_effect=AssertionError):
            start = gain.apply(x, level)
            for _ in range(25):
                tail = gain.apply(x, level)
            attack = gain.apply(x, 1)
        self.assertEqual(start[0], 1)
        self.assertTrue(np.all(np.diff(start) < 0))
        self.assertAlmostEqual(tail[-1], 0.12)
        self.assertEqual(tail[-1], attack[0])
        self.assertGreater(attack[-1], 0.8)
        self.assertFalse(app.DEFAULTS['speaker_suppress_music'])

    def test_communication_exclusions_and_pinned_priority(self):
        runner = app.Runner(dict(app.DEFAULTS), Mock())
        with (patch.object(app, 'foreground_window', return_value=1),
              patch.object(app, 'foreground_process') as fg,
              patch('ui_scifi.other_fullscreen', return_value=True) as fullscreen):
            for name in 'Weixin WeChat WeChatAppEx QQ TIM DingTalk Feishu Lark Telegram Discord'.split():
                fg.return_value = (9, name + '.exe')
                self.assertIsNone(runner._foreground_game(()))
            fullscreen.assert_not_called()
        proc = plb.ProcSource(queue.Queue(), Mock(), threading.Event(), lambda _: (8, 'unknown.exe'))
        request = ('game', ('game.exe',))
        with patch.object(plb, '_pid_alive', return_value=True), patch.object(plb, 'find_pid', return_value=(5, 'game.exe')):
            self.assertEqual(proc.select(request, (7, 'game.exe'), True)[0], 7)
            self.assertEqual(proc.select(request, None, False)[0], 5)
        with patch.object(plb, 'find_pid', return_value=(9, 'weixin.exe')):
            self.assertEqual(proc.select(('pinned', 'weixin.exe'), None, False)[0], 9)


class OutputContinuity(unittest.TestCase):
    def test_peak_uses_samples_pulled_by_output(self):
        out = ds_audio.HapticOut.__new__(ds_audio.HapticOut)
        out.output_peak = 0.
        out._pull_frames = Mock(return_value=np.tile(np.array([-.32, -.32, .9, .5], np.float32), (480, 1)))
        out._callback(None, 480, None, 0)
        self.assertAlmostEqual(out.output_peak, .32)

    def test_empty_buffer_fades_last_grip_sample(self):
        out = ds_audio.HapticOut.__new__(ds_audio.HapticOut)
        out.lock = threading.Lock()
        out._primed = True
        out.xruns = 0
        out._count = out._rpos = out._wpos = 0
        out._buf = np.zeros((out.RING_CAPACITY, 4), np.float32)
        out._last_spk = 0.0
        out._push_frames(np.tile(np.array([0., 0., .6, -.3], np.float32), (480, 1)))
        prev = out._pull_frames(480)
        gap = out._pull_frames(480)
        np.testing.assert_allclose(gap[0], prev[-1])
        self.assertFalse(gap[64:].any())
        self.assertFalse(out._pull_frames(480).any())


if __name__ == '__main__':
    unittest.main(verbosity=2)
