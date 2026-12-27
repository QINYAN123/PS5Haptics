from unittest import TestCase, main

import numpy as np

from ww_detectors import Concerto, bridge, detector_boxes, ring_score
from ww_scene import FrameContext, Scene
from ww_vision import WWVision


def ring(missing=(), size=126):
    h, w = size if isinstance(size, tuple) else (size, size)
    y, x = np.indices((h, w))
    y, x = (y + .5) / h - .5, (x + .5) / w - .5
    d = np.hypot(y, x)
    sector = (np.degrees(np.arctan2(y, x)) % 360 // 5).astype(int)
    mask = (d >= .35119) & (d <= .42261) & ~np.isin(sector, missing)
    image = np.zeros((h, w, 3), np.uint8)
    image[mask & (x < 0)] = [8, 0, 240]
    image[mask & (x >= 0)] = [0, 8, 240]
    return image


class TestConcerto(TestCase):
    def test_colour_anchor_and_gaps(self):
        self.assertEqual(detector_boxes(5120, 2160, True, False, False)['concerto'],
                         (2071, 1942, 2197, 2068))
        for size in (63, 126):
            for gaps in ([], [0], [71, 0], [7, 12, 13]):
                self.assertGreaterEqual(ring_score(ring(gaps, size)), 69)
                self.assertTrue(bridge(~np.isin(np.arange(72), gaps)).all())
            self.assertLess(ring_score(ring([71, 0, 1], size)), 69)
        mixed = ring()
        mixed[:63] = mixed[:63, :, ::-1]
        self.assertLess(ring_score(mixed), 69)
        self.assertLess(ring_score(np.full_like(mixed, [0, 0, 240])), 69)

    def test_fresh_frames_hysteresis(self):
        c = Concerto()
        sequence = [(1, 72), (1, 72), (2, 71), (3, 0), (4, 72), (5, 72),
                    (6, 0), (7, 0), (8, 0), (9, 72), (10, 72)]
        self.assertEqual([i for i, s in sequence if c.update(i, s)], [2, 10])

    def test_menu_and_switch(self):
        vision = WWVision(lambda: (0, 0), cfg={'ww_concerto_fx': True})
        image = ring()
        for i, scene in enumerate([Scene.MENU_SUPPRESSED] * 2 + [Scene.EXPLORE] * 4):
            vision.scene = scene
            vision._detect(FrameContext(i, i, 1, None, False, 'test', {'concerto': image}))
            self.assertEqual(bool(vision.poll()), i == 3)


if __name__ == '__main__':
    main()
