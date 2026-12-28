"""四项加固的离线回归：不操作手柄、系统窗口或图形设备。"""
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from ww_capture import Capture, DXGI
from ww_detectors import Concerto
from ww_geometry import Rect
from ww_hdr import HDRMonitor, HDRSettings
from ww_scene import FrameContext, Scene
from ww_vision import WWVision
from ww_window import WindowInfo, WindowSnapshot, WindowTracker, is_wuthering_waves_path

SCREEN = Rect(0, 0, 1920, 1080)
EXE = 'Client-Win64-Shipping.exe'
WINDOW = WindowSnapshot(1, 2, SCREEN, SCREEN, 96, True, True, 3, '')
BOX = {'hud': Rect(40, 100, 50, 110)}


class WindowHardening(unittest.TestCase):
    def test_standard_paths_and_false_positives(self):
        for folder in (r'C:\Games\鸣潮', r'D:\Wuthering Waves Game', r'D:\Kuro\mingchao'):
            self.assertTrue(is_wuthering_waves_path(folder + '\\Client\\Binaries\\Win64\\' + EXE))
        for folder in (r'C:\OtherGame', r'D:\Steam\steamapps\common\OtherUE',
                       r'D:\OtherUE\Client\Binaries\Win64', r'C:\鸣潮\..\OtherGame'):
            self.assertFalse(is_wuthering_waves_path(folder + '\\' + EXE))
        self.assertFalse(is_wuthering_waves_path(r'D:\鸣潮\other.exe'))

    def test_strict_poll_and_component_root(self):
        info = WindowInfo(1, 2, r'C:\OtherGame' + '\\' + EXE, 'UnrealWindow',
                          SCREEN, SCREEN, foreground=True)
        rows = [info]
        tracker = WindowTracker(lambda: rows, strict_identity=True, extra_roots=(r'D:\Portable',))
        self.assertTrue(WindowTracker(lambda: rows).poll().valid)
        self.assertFalse(tracker.poll().valid)
        for root, good in [(r'D:\PortableX', False), (r'D:\Portable\Game', True), (r'E:\鸣潮', True)]:
            rows[:] = [replace(info, exe_path=root + '\\' + EXE)]
            self.assertEqual(tracker.poll().valid, good)
        rows[:] = [replace(rows[0], class_name='#32770')]
        self.assertFalse(tracker.poll().valid)


class HdrHardening(unittest.TestCase):
    def test_pq_resize_sdr(self):
        m = HDRMonitor(Path('.'))
        with patch.object(m, '_read_config'), patch.object(m, '_read_log'):
            m.settings = HDRSettings(320, 'srgb', True)
            m._feed(b'SetColorSpace1(ColorSpace = 12)\nResizeBuffers()\n', 1)
            self.assertEqual(m.poll(3).ui_nits, 98)
            m._feed(b'SetColorSpace1(ColorSpace = ', 4)
            m._feed(b'0)\nResizeBuffers()\n', 4)
            self.assertEqual((m.color_space, m.hdr_seen, m.resize_at, m.in_recovery),
                             ('sdr', False, None, False))
            self.assertEqual(m.poll(20).ui_nits, 320)

    def test_requested_colour_10_and_unknown(self):
        m = HDRMonitor(Path('.'))
        # 10 是 DXGI YCbCr 而非线性 scRGB，不能误判为 HDR。
        m._feed(b'SetColorSpace1(ColorSpace=10)\n', 1)
        self.assertEqual((m.color_space, m.hdr_seen, m.resize_at), ('unknown', False, None))
        m._feed(b'SetColorSpace1(ColorSpace=99)\n', 2)
        self.assertEqual((m.color_space, m.hdr_seen), ('unknown', False))

    def test_native_linear_colour_space(self):
        m = HDRMonitor(Path('.'))
        with patch.object(m, '_read_config'), patch.object(m, '_read_log'):
            m.settings = HDRSettings(320, 'srgb', True)
            m._feed(b'SetColorSpace1(ColorSpace=1)\nResizeBuffers()\n', 1)
            self.assertEqual((m.color_space, m.hdr_seen, m.poll(4).ui_nits), ('scrgb', True, 320))

    def test_reread_removed_key_and_deleted_ini(self):
        m = HDRMonitor(Path('.'))
        infos = [SimpleNamespace(st_ino=1, st_mtime_ns=i, st_size=10) for i in (1, 2, 3)]
        with patch.object(Path, 'stat', side_effect=[*infos, FileNotFoundError()]), \
                patch('ww_hdr._read_text', side_effect=['ToneMapUINits=400', 'SwapChainGammaCorrection=2',
                                                       'ToneMapUINits=300']):
            m._read_config()
            self.assertTrue(m.settings.renodx)
            m._read_config()
            self.assertEqual(m.settings, HDRSettings(gamma_mode='2.2'))
            m._read_config()
            self.assertTrue(m.settings.renodx)
            m._read_config()
            self.assertEqual(m.settings, HDRSettings())
            self.assertIsNone(m._ini_key)


def fake_device():
    d = Mock(steps={})
    d.grab.side_effect = lambda req, *args: {
        k: np.zeros((r.height, r.width, 4), np.uint8) for k, r in req.items()}
    return d


class CaptureHardening(unittest.TestCase):
    def test_transient_recovers_after_six_failures(self):
        wg = Mock(side_effect=[*(TimeoutError() for _ in range(6)), fake_device()])
        c = Capture({'ww_capture_backend': 'wgc', 'ww_hdr_mode': 'off'}, wg, lambda w: fake_device())
        for t, count in ((0, 1), (2, 2), (7, 3), (22, 4), (37, 5), (66.99, 5),
                         (67, 6), (96.99, 6)):
            self.assertEqual(c.grab(WINDOW, BOX, t).backend, 'dxgi')
            self.assertEqual(wg.call_count, count)
            self.assertFalse(c.failed)
        self.assertEqual(c.grab(WINDOW, BOX, 97).backend, 'wgc')
        self.assertEqual(c._wgc_fails, 0)
        c.close()

    def test_permanent_hresult(self):
        wg = Mock(side_effect=OSError('HRESULT 0x80004002'))
        c = Capture({'ww_capture_backend': 'wgc', 'ww_hdr_mode': 'off'}, wg, lambda w: fake_device())
        for t in (0, 30, 300):
            self.assertEqual(c.grab(WINDOW, BOX, t).backend, 'dxgi')
        self.assertTrue(c._wgc_permanent and c.failed)
        self.assertEqual(wg.call_count, 1)
        c.close()

    def test_cross_monitor_partial_tiles_and_shapes(self):
        w = replace(WINDOW, client_rect=SCREEN.offset(-400, 0))
        ok, cut = Rect(410, 100, 420, 110), Rect(396, 100, 406, 110)
        cam = Mock(frame_id=1)
        cam.grab.return_value = np.zeros((10, 10, 4), np.uint8)
        dx = DXGI(w, cam)
        self.assertIsNone(dx.grab({'cut': cut}, 203, 'srgb'))
        cam.grab.assert_not_called()
        c = Capture({'ww_capture_backend': 'dxgi', 'ww_hdr_mode': 'off'}, dxgi_factory=lambda w: dx)
        ctx = c.grab(w, {'hud': ok, 'cut': cut}, 1)
        self.assertEqual(set(ctx.regions), {'hud'})
        cam.grab.assert_called_once_with(region=Rect(10, 100, 20, 110), new_frame_only=True)
        cam.frame_id = 2
        cam.grab.return_value = np.zeros((9, 10, 4), np.uint8)
        self.assertIsNone(c.grab(w, {'hud': ok, 'cut': cut}, 2))
        self.assertIn('ValueError', c.degraded_reason)


class ConcertoHardening(unittest.TestCase):
    def test_visibility_latch_and_real_consumption(self):
        c = Concerto()
        seq = [(72, True)] * 2 + [(0, False)] * 3 + [(72, True)] * 2
        seq += [(0, True)] * 2 + [(0, False)] + [(0, True)] * 3 + [(72, True)] * 2
        self.assertEqual([i for i, (s, v) in enumerate(seq) if c.update(i, s, visible=v)], [1, 14])

    def test_freshness_and_strict_lower_boundary(self):
        c = Concerto()
        for i, s in enumerate((72, 72, 57, 57, 58, 57, 57)):
            c.update(i, s)
        self.assertTrue(c.full)
        c.update(6, 0)
        self.assertTrue(c.full)
        c.update(7, 57)
        self.assertFalse(c.full)

    def test_detector_threads_visibility_to_latch(self):
        v = WWVision(lambda: (0, 0), cfg={'ww_concerto_fx': True})
        hit = np.full((32, 32, 4), 255, np.uint8)
        dark = np.full_like(hit, [3, 3, 3, 255])
        rows = [(Scene.EXPLORE, hit)] * 2 + [
            (Scene.EXPLORE, dark), (Scene.MENU_SUPPRESSED, hit), (Scene.EXPLORE, None)] + [
            (Scene.EXPLORE, hit)] * 2
        with patch('ww_vision.ring_score', return_value=72):
            events = []
            for i, (v.scene, tile) in enumerate(rows):
                tiles = {} if tile is None else {'concerto': tile}
                v._detect(FrameContext(i, i, 1, None, False, 'test', tiles))
                events.extend(v.poll())
                if i in (2, 3, 4):
                    self.assertEqual((v.concerto.last, v.concerto.down, v.concerto.up), (i, 0, 0))
            self.assertEqual(events, [('ww', 'concerto_ready', 'ready')])


if __name__ == '__main__':
    unittest.main()
