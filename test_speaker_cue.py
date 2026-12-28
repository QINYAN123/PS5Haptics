"""自定义 WAV、旧配置和直连保活回归；不访问手柄或游戏。"""
import os
import struct
import time
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

import ds_hid
import speaker_cue
import ps5_haptics_app as app
from speaker_cue import CustomWavSpeaker, EVENTS


class WavTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.m = CustomWavSpeaker(self.root)
        self.m.sync()
        self.path = self.root / 'sounds' / 'liberation_cast.wav'

    def make(self, width=2, rate=24000, sec=.06, refresh=True):
        self.path.parent.mkdir(exist_ok=True)
        count = round(sec * rate)
        with wave.open(str(self.path), 'wb') as w:
            w.setparams((2, width, rate, count, 'NONE', ''))
            hi = (1 << (8 * width - 1)) - 1
            raw = b''.join((v + (128 if width == 1 else 0)).to_bytes(width, 'little', signed=width != 1)
                           for v in (hi, hi // 4))
            w.writeframes(raw * count)
        if refresh:
            self.m.sync(refresh=True)

    def test_absence_and_render_never_touches_disk(self):
        for event in EVENTS:
            self.assertFalse(self.m.trigger_cue(event))
        with patch.object(Path, 'stat', side_effect=AssertionError):
            self.assertTrue(all(self.m.step() is None for _ in range(200)))
        self.make()
        self.assertTrue(self.m.trigger_cue('liberation_cast'))
        with patch.object(Path, 'stat', side_effect=AssertionError):
            self.assertIsNotNone(self.m.render())
        self.m.reset()
        self.assertIsNone(self.m.render())

    def test_missing_and_corrupt_files_are_cached(self):
        self.path.parent.mkdir()
        self.assertFalse(self.m.trigger_cue('liberation_cast'))
        original = Path.stat
        def checked(path, *a, **kw):
            if path == self.path:
                raise AssertionError('缺失文件不应重复查询')
            return original(path, *a, **kw)
        with patch.object(Path, 'stat', checked):
            self.assertFalse(self.m.trigger_cue('liberation_cast'))
        self.path.write_bytes(b'not a WAV')
        with patch.object(speaker_cue, '_decode', wraps=speaker_cue._decode) as decoder:
            for _ in range(2):
                self.m.sync(refresh=True)
                self.assertFalse(self.m.trigger_cue('liberation_cast'))
            self.assertEqual(decoder.call_count, 1)
        self.make()
        self.assertTrue(self.m.trigger_cue('liberation_cast'))

    def test_all_pcm_widths_stereo_resample_normalize_and_tail(self):
        for width in (1, 2, 3, 4):
            with self.subTest(width=width):
                self.make(width)
                self.assertTrue(self.m.trigger_cue('liberation_cast'))
                self.assertTrue(self.m.trigger_cue('liberation_cast'))
                blocks = [self.m.render() for _ in range(6)]
                y = np.concatenate(blocks)
                self.assertEqual(y.dtype, np.float32)
                self.assertEqual(y.shape, (2880,))
                self.assertEqual(y[0], 0.)
                self.assertEqual(y[-1], 0.)
                self.assertLessEqual(abs(y).max(), np.float32(.70))
                self.assertGreater(y[500], .60)
                self.assertIsNone(self.m.render())
                self.assertTrue(self.m.trigger_cue('liberation_cast'))
                mono = self.m.render()
                self.assertAlmostEqual(float(mono[350]), .625, delta=.01)
                self.m.reset()

    def test_reject_traversal_malformed_and_oversize(self):
        self.make()
        for bad in ('../liberation_cast', 'liberation_cast.wav', 'L1', 'unknown_event', 'a/b', 'aaa\n'):
            self.assertFalse(self.m.trigger_cue(bad))
        self.path.write_bytes(b'RIFF' + struct.pack('<I', 40) + b'WAVEfmt ' + bytes(6))
        self.m.sync(refresh=True)
        self.assertFalse(self.m.trigger_cue('liberation_cast'))
        self.make(sec=4.01)
        self.assertFalse(self.m.trigger_cue('liberation_cast'))
        self.assertIsNone(self.m.render())

    def test_background_decode_never_blocks_trigger_or_render(self):
        self.make()
        self.make(rate=384000, sec=4, refresh=False)
        entered, release = threading.Event(), threading.Event()
        decode = speaker_cue._decode
        caller = threading.get_ident()
        violations = []

        def slow_decode(path):
            if threading.get_ident() == caller:
                violations.append('decode')
                return None
            entered.set()
            if not release.wait(5.):
                violations.append('audio thread waited for decode')
            return decode(path)

        def checked(fn):
            def call(*args, **kwargs):
                if threading.get_ident() == caller:
                    violations.append(fn.__name__)
                return fn(*args, **kwargs)
            return call

        with patch.object(speaker_cue, '_decode', slow_decode), \
                patch.object(os, 'stat', checked(os.stat)), patch.object(Path, 'resolve', checked(Path.resolve)), \
                patch.object(wave, 'open', checked(wave.open)), patch.object(np, 'interp', checked(np.interp)):
            now = time.monotonic() + 3.
            try:
                self.assertTrue(self.m.trigger_cue('liberation_cast', now))
                self.assertTrue(entered.wait(2.))
                for _ in range(100):
                    self.assertTrue(self.m.trigger_cue('liberation_cast', now))
                    self.assertFalse(self.m.trigger_cue('echo_ready', now))
                    self.assertIsNotNone(self.m.render())
            finally:
                release.set()
                self.m.sync()
        self.assertEqual(violations, [])
        self.m.reset()
        self.assertTrue(self.m.trigger_cue('liberation_cast'))
        self.assertIsNotNone(self.m.render(191520))
        self.assertGreater(float(self.m.render().max()), .5)
        self.assertIsNone(self.m.render())

    def test_permission_error_retries_same_stamp_and_hot_removal(self):
        self.make(refresh=False)
        with patch.object(wave, 'open', side_effect=PermissionError) as opening:
            self.m.sync(refresh=True)
            opening.assert_called_once()
            self.assertFalse(self.m.trigger_cue('liberation_cast'))
        self.assertFalse(self.m.trigger_cue('liberation_cast', time.monotonic() + 3.))
        self.m.sync()
        self.assertTrue(self.m.trigger_cue('liberation_cast'))
        self.path.unlink()
        self.m.sync(refresh=True)
        self.assertFalse(self.m.trigger_cue('liberation_cast'))

    @unittest.skipUnless(os.name == 'nt', 'Windows 文件名匹配')
    def test_windows_mixed_case_preload(self):
        self.path = self.root / 'Sounds' / 'LIBERATION_READY.WAV'
        self.make(refresh=False)
        mixer = CustomWavSpeaker(self.root)
        mixer.sync()
        self.assertTrue(mixer.trigger_cue('liberation_ready'))
        self.assertIsNotNone(mixer.render())

    def test_resolved_file_and_directory_cannot_escape(self):
        self.make(refresh=False)
        resolve = Path.resolve
        outside = self.root / self.path.name
        outside.write_bytes(self.path.read_bytes())
        for link, target in ((self.path, outside), (self.path.parent, self.root)):
            def redirect(path, *args, **kwargs):
                return target if os.path.normcase(path) == os.path.normcase(link) else resolve(path, *args, **kwargs)
            with patch.object(Path, 'resolve', redirect), patch.object(wave, 'open') as opening:
                self.m.sync(refresh=True)
                self.assertFalse(self.m.trigger_cue('liberation_cast'))
                opening.assert_not_called()

    def test_custom_wav_volume_only(self):
        self.make()
        self.m.trigger_cue('liberation_cast')
        ref = self.m.render()
        self.m.reset()
        for volume in (0., .25, 1., 3.):
            self.m.trigger_cue('liberation_cast')
            actual = app._step_targeted_speaker(self.m, volume)
            np.testing.assert_array_equal(actual, ref * min(volume, 1.))
            self.m.reset()


class HotfixTests(unittest.TestCase):
    def test_migrations_and_aliases(self):
        for ver in (1, 2, 3, 4):
            for old in ('仅技能提示音', '技能提示音'):
                cfg = dict(ww_defaults_ver=ver, ww_speaker_chime=True, ww_speaker_voice=True,
                           speaker_mode=old, custom_speaker_mode=old, scenes={'游戏':{'speaker_mode':old}, '影院':{'speaker_mode':'全部游戏声'}})
                app.migrate_config(cfg)
                self.assertEqual((cfg['ww_defaults_ver'], cfg['ww_speaker_chime'], cfg['ww_speaker_voice']), (5, False, False))
                self.assertEqual((cfg['speaker_mode'], cfg['custom_speaker_mode'], cfg['scenes']['游戏']['speaker_mode']), ('特殊事件',) * 3)
                self.assertEqual(cfg['scenes']['影院']['speaker_mode'], '全部游戏声')
                self.assertEqual(app.speaker_route(old, False, True, False), '游戏原生')

    def test_hid_refresh_boundary_and_changed_throttle(self):
        hid = ds_hid.DualSenseHID.__new__(ds_hid.DualSenseHID)
        hid.lock = threading.Lock(); hid.recovering = threading.Event(); hid._write = Mock()
        a, b = ds_hid.effect_off(), bytes([0x21]) + bytes(10)
        hid.last, hid.last_write = (a, b), 10.
        with patch.object(ds_hid.time, 'monotonic', return_value=10.249):
            self.assertFalse(hid.set_triggers(a, b, refresh_interval=.25))
        with patch.object(ds_hid.time, 'monotonic', return_value=10.25):
            self.assertFalse(hid.set_triggers(a, b))
            self.assertTrue(hid.set_triggers(a, b, refresh_interval=.25))
            self.assertFalse(hid.set_triggers(a, a, refresh_interval=.25))
        with patch.object(ds_hid.time, 'monotonic', return_value=10.28):
            self.assertTrue(hid.set_triggers(a, a))
        self.assertEqual(hid._write.call_count, 2)

    def test_no_refresh_off_virtual_or_outside_game(self):
        a, b = ds_hid.effect_off(), bytes([0x21]) + bytes(10)
        f = app.trigger_refresh_interval
        self.assertIsNone(f(True, True, False, 10., (a, a)))
        self.assertEqual(f(True, True, False, .1, (a, b)), .25)
        self.assertIsNone(f(True, False, False, 5., (b, a)))
        self.assertEqual(f(True, False, False, 5.001, (b, a)), .25)
        self.assertIsNone(f(True, True, True, 20., (a, b)))
        self.assertIsNone(f(False, True, False, 20., (b, a)))


if __name__ == '__main__':
    unittest.main()
