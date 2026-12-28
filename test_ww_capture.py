from contextlib import contextmanager
from dataclasses import replace
from unittest import TestCase, main
from unittest.mock import Mock

import numpy as np

from ww_capture import Capture, DXGI
from ww_geometry import Rect
from ww_hdr import HDRSettings, rgba_to_bgr
from ww_wgc import WGC, DeviceLost, check, DEVICE_REMOVED, DEVICE_RESET
from ww_window import WindowSnapshot

SCREEN = Rect(0, 0, 3840, 2160)
WINDOW = WindowSnapshot(1, 22, SCREEN, SCREEN, 96, True, True, 3, 'game.exe')
BOXES = {'hud': Rect(3400, 1760, 3411, 1765), 'boss': Rect(1350, 60, 1370, 64)}


class Source:
    def __init__(self, stamps, fp=False, fail=0):
        self.stamps = iter(stamps)
        self.fp, self.fail = fp, fail
        self.boxes = []
        self.closed = self.frames = self.unmapped = 0

    @contextmanager
    def frame(self, timeout):
        try:
            yield next(self.stamps)
        finally:
            self.frames += 1

    @contextmanager
    def map_region(self, box):
        self.boxes.append(box)
        check(self.fail)
        array = np.ones((box.height, box.width + 7, 4), np.float16 if self.fp else np.uint8)
        array[1, 0] = [2, 1, 0, 1]
        try:
            yield array, array.strides[0]
        finally:
            self.unmapped += 1
            array.fill(0)

    def close(self):
        self.closed += 1


class TestCapture(TestCase):
    def test_pitch_copy_owner_duplicate_timeout(self):
        for fp in (False, True):
            source = Source([None, 5, 5, 4, 6], fp)
            c = WGC(WINDOW, fp, source)
            self.assertIsNone(c.grab(BOXES))
            tiles = c.grab(BOXES)
            self.assertEqual(source.boxes, list(BOXES.values()))
            self.assertEqual(source.unmapped, 2)
            for key, tile in tiles.items():
                self.assertEqual(tile.shape[:2], (BOXES[key].height, BOXES[key].width))
                row = np.array([[[2, 1, 0, 1]]], np.float16)
                expected = rgba_to_bgr(row, 203)[0, 0] if fp else row[0, 0]
                np.testing.assert_array_equal(tile[1, 0], expected)
            for _ in range(2):
                self.assertIsNone(c.grab(BOXES))
            self.assertEqual(len(source.boxes), 2)
            self.assertIsNotNone(c.grab(BOXES))
            self.assertEqual(source.frames, 5)
            c.close()
            c.close()
            self.assertEqual(source.closed, 1)

    def test_downsample_before_lut_preserves_grid(self):
        from ww_wgc import pixels
        raw = np.random.default_rng(2).uniform(0, 4, (23, 56, 4)).astype(np.float16)
        result = pixels(raw, raw.strides[0], 51, 23, True, 240, '2.2', step=2)
        expected = rgba_to_bgr(raw[:, :51], 240, '2.2')[::2, ::2]
        np.testing.assert_array_equal(result, expected)
        with self.assertRaises(ValueError):
            pixels(raw, 64, 51, 23, True, 240, 'srgb')

    def test_device_lost_and_init_fallback(self):
        for code in (DEVICE_REMOVED, DEVICE_RESET):
            source = Source([1], fail=code)
            with self.assertRaises(DeviceLost):
                WGC(WINDOW, source=source).grab(BOXES)
            self.assertEqual((source.closed, source.frames), (1, 1))
        for init in (False, True):
            source = Source([1], fail=DEVICE_REMOVED)
            wgc = Mock(side_effect=OSError if init else None, return_value=WGC(WINDOW, source=source))
            dx = Mock(return_value=WGC(WINDOW, source=Source([1, 1, 2])))
            c = Capture({'ww_hdr_mode': 'fp16'}, wgc, dx)
            a = c.grab(WINDOW, BOXES, 1)
            self.assertEqual((a.backend, a.frame_id, a.generation), ('dxgi', 1, 3))
            self.assertFalse(a.is_hdr)
            self.assertIn('wgc', c.degraded_reason)
            self.assertIsNone(c.grab(WINDOW, BOXES, 1.1))
            self.assertEqual(c.grab(WINDOW, BOXES, 1.2).frame_id, 2)
            wgc.assert_called_once_with(WINDOW, True)
            c.close()

    def test_hdr_auto_window_generation_and_manual_nits(self):
        monitor = Mock(hdr_seen=False, in_recovery=False, settings=HDRSettings(240, '2.2', True))
        monitor.poll.return_value = monitor.settings
        make = lambda w, fp=False: WGC(w, fp, Source([1, 2, 3], fp))
        dx, wg = Mock(side_effect=make), Mock(side_effect=make)
        c = Capture({}, wg, dx, lambda *a: monitor)
        self.assertEqual(c.settings, HDRSettings())
        self.assertIsNone(c.grab(replace(WINDOW, foreground=False), BOXES, 0))
        dx.assert_not_called()
        self.assertEqual(c.grab(WINDOW, BOXES, 1).backend, 'dxgi')
        monitor.hdr_seen = True
        monitor.in_recovery = True
        monitor.poll.return_value = replace(monitor.settings, ui_nits=98)
        self.assertTrue(c.grab(WINDOW, BOXES, 2).is_hdr)
        self.assertTrue(c.recovery)
        self.assertEqual(c.nits, 98)
        monitor.in_recovery = False
        c.cfg.update(ww_hdr_ui_nits=450)
        new = c.grab(replace(WINDOW, hwnd=3, generation=5), BOXES, 3)
        self.assertEqual((new.generation, new.frame_id, c.nits), (5, 3, 450))
        self.assertFalse(c.recovery)
        c.close()

    def test_wgc_backoff_recovery_and_permanent_error(self):
        wgc_calls = []

        def wgc_make(w, fp):
            wgc_calls.append(len(wgc_calls))
            if len(wgc_calls) == 1:
                raise TimeoutError('WGC resized')
            return WGC(w, fp, Source([1, 2, 3], fp))

        dx = Mock(return_value=WGC(WINDOW, source=Source([1, 2, 3, 4, 5])))
        c = Capture({'ww_capture_backend': 'wgc', 'ww_hdr_mode': 'off'}, wgc_make, dx)
        # 瞬时错误立即回退 DXGI，并进入 2.0s 退避窗口。
        self.assertEqual(c.grab(WINDOW, BOXES, 10.0).backend, 'dxgi')
        self.assertFalse(c.failed)
        self.assertIn('wgc TimeoutError', c.degraded_reason)
        # 退避窗口内不重复重建 WGC。
        self.assertEqual(c.grab(WINDOW, BOXES, 11.5).backend, 'dxgi')
        self.assertEqual(len(wgc_calls), 1)
        # 到达退避时间后自动恢复 WGC 并清零退避计数和降级原因。
        self.assertEqual(c.grab(WINDOW, BOXES, 12.1).backend, 'wgc')
        self.assertEqual(len(wgc_calls), 2)
        self.assertEqual(c.degraded_reason, '')
        self.assertEqual(c._wgc_fails, 0)
        c.close()

        # 连续瞬时失败达到上限（5 次）后进入 30 秒低频自愈：30 秒内不重试，满 30 秒后重新探测并恢复。
        wgc2_calls = []

        def wgc2_make(w, fp):
            wgc2_calls.append(len(wgc2_calls))
            if len(wgc2_calls) <= 5:
                raise OSError('WGC client bounds changed')
            return WGC(w, fp, Source([1, 2, 3, 4], fp))

        dx2 = Mock(side_effect=lambda w: WGC(w, source=Source([1, 2, 3, 4, 5, 6, 7, 8])))
        c2 = Capture({'ww_capture_backend': 'wgc', 'ww_hdr_mode': 'off'}, wgc2_make, dx2)
        for t in (0.0, 2.0, 7.0, 22.0, 37.0):
            self.assertEqual(c2.grab(WINDOW, BOXES, t).backend, 'dxgi')
        self.assertFalse(c2.failed)
        self.assertEqual(len(wgc2_calls), 5)
        self.assertEqual(c2.grab(WINDOW, BOXES, 66.5).backend, 'dxgi')
        self.assertEqual(len(wgc2_calls), 5)
        # 满 30 秒后重新探测 WGC 并自动恢复。
        self.assertEqual(c2.grab(WINDOW, BOXES, 67.1).backend, 'wgc')
        self.assertEqual(len(wgc2_calls), 6)
        self.assertEqual(c2._wgc_fails, 0)
        self.assertEqual(c2.degraded_reason, '')
        c2.close()

        # 永久不支持错误直接标记永久降级。
        perm_wgc = Mock(side_effect=NotImplementedError('no WinRT'))
        c3 = Capture({'ww_capture_backend': 'wgc', 'ww_hdr_mode': 'off'}, perm_wgc, dx2)
        self.assertEqual(c3.grab(WINDOW, BOXES, 0.0).backend, 'dxgi')
        self.assertTrue(c3.failed)
        self.assertTrue(c3._wgc_permanent)
        self.assertEqual(c3.grab(WINDOW, BOXES, 50.0).backend, 'dxgi')
        self.assertEqual(perm_wgc.call_count, 1)
        c3.close()

    def test_empty_and_out_of_bounds_roi_skipped(self):
        outside = {'hud': Rect(4000, 100, 4020, 120), 'zero': Rect(10, 10, 10, 20)}
        wg = Mock()
        dx = Mock()
        c = Capture({'ww_hdr_mode': 'off'}, wg, dx)
        self.assertIsNone(c.grab(WINDOW, outside, 1.0))
        wg.assert_not_called()
        dx.assert_not_called()
        d = DXGI(WINDOW, Mock())
        self.assertIsNone(d.grab({'zero': Rect(5, 5, 5, 10)}, 203, 'srgb'))
        w = WGC(WINDOW, source=Source([1]))
        self.assertIsNone(w.grab({'zero': Rect(5, 5, 5, 10)}))
        w.close()

    def test_timeout_bounded_fallback_and_bgrafmt(self):
        wg = Mock(return_value=WGC(WINDOW, source=Source([None, None])))
        dx = Mock(return_value=WGC(WINDOW, source=Source([1])))
        c = Capture({'ww_capture_backend': 'wgc', 'ww_hdr_mode': 'off'}, wg, dx)
        self.assertIsNone(c.grab(WINDOW, BOXES, 0))
        self.assertEqual(c.grab(WINDOW, BOXES, 1.1).backend, 'dxgi')
        wg.assert_called_once_with(WINDOW, False)
        self.assertIn('TimeoutError', c.degraded_reason)
        c.close()

    def test_dxgi_one_acquisition_for_all_boxes(self):
        from contextlib import nullcontext
        cam = Mock(frame_id=1)
        cam._duplicator.early_release_frame = True
        cam._multithread_guard.return_value = nullcontext()
        cam._copy_region_to_stage.side_effect = lambda b: (b.width, b.height)
        cam._allocate_output_frame.side_effect = lambda w, h: np.zeros((h, w, 4), np.uint8)
        c = DXGI(WINDOW, cam)
        self.assertEqual(set(c.grab(BOXES, 203, 'srgb')), set(BOXES))
        cam._acquire_new_frame.assert_called_once()
        self.assertEqual(cam._copy_region_to_stage.call_count, 2)
        cam._duplicator.release_frame.assert_called_once()
        self.assertTrue(cam._duplicator.early_release_frame)
        self.assertIsNone(c.grab(BOXES, 203, 'srgb'))
        cam.frame_id = 2
        cam._process_staging_frame_into.side_effect = OSError
        with self.assertRaises(OSError):
            c.grab(BOXES, 203, 'srgb')
        self.assertEqual(cam._duplicator.release_frame.call_count, 3)
        self.assertTrue(cam._duplicator.early_release_frame)

    def test_dxgi_offset_and_reuse(self):
        cam = Mock(frame_id=12)
        window = replace(WINDOW, client_rect=SCREEN.offset(10, 20))
        d = DXGI(window, cam)
        box = BOXES['hud']
        self.assertIsNotNone(d.grab({'hud': box}, 203, 'srgb'))
        cam.grab.assert_called_with(region=box.offset(10, 20), new_frame_only=True)
        self.assertIsNone(d.grab({'hud': box}, 203, 'srgb'))
        d.close()
        cam.release.assert_called_once()


if __name__ == '__main__':
    main()
