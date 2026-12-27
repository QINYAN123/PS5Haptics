"""分辨率、锚点与区域视图回归。"""
import unittest

import numpy as np

from ww_geometry import Rect, clamp_rect, map_box, merge_rois, split_rois


class Geometry(unittest.TestCase):
    def test_aspect_and_anchors(self):
        for w, h in [(1280, 720), (1920, 1080), (2560, 1080), (3440, 1440),
                     (3840, 2160), (3840, 1080), (5120, 1440)]:
            s = h / 2160
            box = map_box(Rect(3480, 1800, 3720, 2040), w, h)
            self.assertEqual(box.width, box.height)
            self.assertEqual((w - box.right, h - box.bottom), (120 * s, 120 * s))
            center = map_box(Rect(1800, 90, 2040, 210), w, h, 'hcenter')
            self.assertEqual(center.left + center.right, w)
            self.assertEqual(center.width, 2 * center.height)
            for anchor in ('top_left', 'vcenter'):
                self.assertEqual(map_box(Rect(0, 0, 60, 60), w, h, anchor).width, round(60 * s))
            self.assertEqual(map_box(Rect(0, 0, 3840, 2160), w, h, 'stretch'), (0, 0, w, h))

    def test_clip_and_split(self):
        self.assertEqual(clamp_rect(Rect(-3, 2, 20, 33), 12, 8), (0, 2, 12, 8))
        self.assertEqual(clamp_rect(Rect(-8, 1, -2, 3), 9, 9).width, 0)
        a, b = Rect(2, 3, 6, 8), Rect(7, 5, 9, 10)
        merged = merge_rois([a, b])
        self.assertEqual(merged, (2, 3, 9, 10))
        src = np.arange(120).reshape(12, 10)
        roi = split_rois(src, [merged])[0]
        for x, y in zip(split_rois(src, [a, b]), split_rois(roi, [a, b], merged[:2])):
            self.assertTrue(np.shares_memory(src, y))
            np.testing.assert_array_equal(x, y)

    def test_narrow_portrait_window_clamped(self):
        from ww_detectors import detector_boxes
        from ww_vision import WWVision
        from ww_window import WindowSnapshot

        for w, h in [(800, 1440), (600, 1200), (400, 2160)]:
            boxes = detector_boxes(w, h, True, True, True)
            for rect in boxes.values():
                self.assertGreaterEqual(rect.left, 0)
                self.assertGreaterEqual(rect.top, 0)
                self.assertLessEqual(rect.right, w)
                self.assertLessEqual(rect.bottom, h)
                self.assertGreater(rect.width, 0)
                self.assertGreater(rect.height, 0)
            v = WWVision(lambda: (0.0, 0.0), bike=True, ocr=False)
            snap = WindowSnapshot(1, 2, Rect(0, 0, w, h), Rect(0, 0, w, h), 96, True, True, 1, 'game.exe')
            v._setup(snap)
            self.assertGreaterEqual(v.region.left, 0)
            self.assertGreaterEqual(v.region.top, 0)
            self.assertLessEqual(v.region.right, w)
            self.assertLessEqual(v.region.bottom, h)
            for rect in v.wgc_hud.values():
                self.assertGreaterEqual(rect.left, 0)
                self.assertGreaterEqual(rect.top, 0)
                self.assertLessEqual(rect.right, w)
                self.assertLessEqual(rect.bottom, h)
                self.assertGreater(rect.width, 0)
                self.assertGreater(rect.height, 0)
            for bx, by, bw, bh in v.boxes.values():
                self.assertGreater(bw, 0)
                self.assertGreater(bh, 0)
                self.assertGreaterEqual(v.region.left + bx, 0)
                self.assertGreaterEqual(v.region.top + by, 0)
                self.assertLessEqual(v.region.left + bx + bw, w)
                self.assertLessEqual(v.region.top + by + bh, h)


if __name__ == '__main__':
    unittest.main()
