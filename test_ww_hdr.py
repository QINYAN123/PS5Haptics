"""离线合成配置、日志及所有半精度码值，不接触游戏目录。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
import unittest

import numpy as np

from ww_geometry import Rect
from ww_hdr import HDRMonitor, build_lut, parse_ini, rgba_to_bgr


class HDR(unittest.TestCase):
    def test_lut_all_values(self):
        codes = np.arange(65536, dtype=np.uint16)
        values = codes.view(np.float16)
        for nits in [40., 98., 203., 280., 320., 1000.]:
            for gamma in ('srgb', '2.2'):
                table = build_lut(nits, gamma)
                self.assertIs(table, build_lut(nits, gamma))
                self.assertEqual((table.dtype, table.nbytes), (np.uint8, 65536))
                self.assertFalse(table[(values <= 0) | np.isnan(values)].any())
                self.assertEqual(table[0x7c00], 255)
                delta = np.diff(table[:0x7c01].astype(int))
                self.assertTrue(np.all((delta >= 0) & (delta <= 1)))
                self.assertEqual(np.count_nonzero(delta), 255)
            self.assertFalse(np.array_equal(build_lut(nits, '2.2'), build_lut(nits, 'srgb')))

    def test_bom_and_invalid_fields(self):
        settings = parse_ini('\ufeff ToneMapUINits = 280 ; UI\n=0\n SwapChainGammaCorrection = 2 ')
        self.assertEqual((settings.ui_nits, settings.gamma_mode), (280, '2.2'))
        for raw in ('nan', 'inf', '-1', '1000.01', '39.9', '', 'oops'):
            self.assertEqual(parse_ini('ToneMapUINits=' + raw, settings), settings)
        self.assertEqual(parse_ini('SwapChainGammaCorrection=0', settings).gamma_mode, 'srgb')

    def test_follow_split_recovery_truncation_and_rotation(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ini, log = root / 'ReShade.ini', root / 'ReShade.log'
            ini.write_text('ToneMapUINits = 320\n=0', encoding='utf-8-sig')
            monitor = HDRMonitor(root)
            color = b'SetColorSpace1(ColorSpace = 12)\r\n'
            resize = b'ResizeBuffers()\n'
            log.write_bytes(resize + color[:14])
            self.assertEqual(monitor.poll(1).ui_nits, 320)
            self.assertFalse(monitor.hdr_seen)
            with log.open('ab') as f:
                f.write(color[14:] + resize)
            monitor.poll(4)
            self.assertTrue(monitor.hdr_seen)
            self.assertEqual(monitor.poll(5.999).ui_nits, 320)
            self.assertEqual(monitor.poll(6).ui_nits, 98)
            with log.open('ab') as f:
                f.write(color)
            self.assertEqual(monitor.poll(7).ui_nits, 320)
            log.write_bytes(resize)
            monitor.poll(8)
            self.assertFalse(monitor.hdr_seen)
            self.assertEqual(monitor.poll(11).ui_nits, 320)
            log.write_bytes(color + resize)
            monitor.poll(12)
            self.assertEqual(monitor.poll(14).ui_nits, 98)
            log.rename(root / 'old.log')
            log.write_bytes(resize * 10)
            self.assertEqual(monitor.poll(15).ui_nits, 320)
            self.assertFalse(monitor.hdr_seen)

    def test_not_renodx_or_not_hdr(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / 'ReShade.log'
            log.write_bytes(b'SetColorSpace1(ColorSpace = 12)\nResizeBuffers\n')
            m = HDRMonitor(root)
            self.assertEqual(m.poll(0), m.poll(10))
            (root / 'ReShade.ini').write_text('ToneMapUINits=300')
            log.write_bytes(b'SetColorSpace1(ColorSpace = 1)\nResizeBuffers\n')
            m.poll(11)
            self.assertEqual(m.poll(14).ui_nits, 300)
            self.assertFalse(m.in_recovery)

    def test_gbk_reshade_ini_and_in_recovery_flag(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            ini, log = root / 'ReShade.ini', root / 'ReShade.log'
            ini.write_bytes('; 中文注释\n[RenoDX]\nToneMapUINits=300\nSwapChainGammaCorrection=2\n'.encode('gbk'))
            monitor = HDRMonitor(root)
            log.write_bytes(b'SetColorSpace1(ColorSpace = 12)\nResizeBuffers()\n')
            s = monitor.poll(1.0)
            self.assertEqual((s.ui_nits, s.gamma_mode, s.renodx), (300, '2.2', True))
            self.assertIsNotNone(monitor._ini_key)
            self.assertFalse(monitor.in_recovery)
            self.assertEqual(monitor.poll(3.0).ui_nits, 98)
            self.assertTrue(monitor.in_recovery)
            with log.open('ab') as f:
                f.write(b'SetColorSpace1(ColorSpace = 12)\n')
            self.assertEqual(monitor.poll(4.0).ui_nits, 300)
            self.assertFalse(monitor.in_recovery)

    def test_roi_conversion_cost(self):
        frame = np.zeros((2160, 3840, 4), np.float16)
        box = Rect(3300, 1700, 3700, 2000)
        frame[1700:2000, 3300:3700] = [0., 1., np.inf, np.nan]
        result = rgba_to_bgr(frame, 203, roi=box)
        self.assertEqual((result.shape, result.dtype), ((300, 400, 3), np.uint8))
        self.assertEqual(result[0, 0].tolist(), [255, 168, 0])
        times = []
        for _ in range(32):
            t = perf_counter_ns()
            rgba_to_bgr(frame.view(np.uint16), 203, roi=box)
            times.append((perf_counter_ns() - t) / 1e6)
        print(f'PERF 400x300 ROI median {np.median(times):.3f} ms')
        self.assertLess(np.median(times), 1000 / 30)


if __name__ == '__main__':
    unittest.main()
