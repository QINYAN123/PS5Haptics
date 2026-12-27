from unittest import TestCase, main

import numpy as np

from ww_detectors import Presence, detector_boxes, health_bar
from ww_scene import FrameContext, Scene
from ww_vision import WWVision


class TestCombat(TestCase):
    def test_bar_size_colour_and_fill(self):
        image = np.zeros((120, 650, 3), np.uint8)
        image[5:22, 10:22] = (60, 80, 220)
        image[5:22, 25:40] = (60, 80, 220)
        for boss in (True, False):
            self.assertFalse(health_bar(image, boss))
        image[30:60, 30:110] = (60, 80, 220)
        self.assertFalse(health_bar(image))
        image.fill(0)
        image[30:40, 100:300] = (48, 88, 239)
        self.assertTrue(health_bar(image, True))
        image[30:33, 101:299] = 0
        self.assertFalse(health_bar(image, True))
        self.assertTrue(health_bar(image, scale=.5))
        image[30:35, 101:299] = 0
        self.assertFalse(health_bar(image, scale=.5))

    def test_grace(self):
        p = Presence()
        self.assertFalse(p.update(1, 1, True))
        self.assertFalse(p.update(1, 1.1, True))
        self.assertTrue(p.update(2, 1.2, True))
        p.update(3, 1.6, False)
        self.assertTrue(p.active)
        self.assertFalse(p.update(4, 1.7, True))
        p.update(5, 2.6, False)
        self.assertFalse(p.active)

    def test_top_center_event(self):
        boxes = detector_boxes(5120, 2160, False, True, False)
        self.assertEqual(boxes, {'boss': (1909, 58, 3173, 200)})
        image = np.zeros((142, 1264, 3), np.uint8)
        image[18:28, 30:480] = (20, 140, 242)
        v = WWVision(lambda: (0, 0), cfg=dict(ww_combat_detection=True, ww_boss_fx=True))
        v.sy = 1
        for i in range(3):
            v.scene = Scene.EXPLORE
            v._detect(FrameContext(i, i / 10, 1, None, True, 'wgc', {'boss': image}))
        self.assertEqual(v.scene, Scene.COMBAT)
        self.assertEqual(v.poll(), [('ww', 'boss_enter', 'enter')])


if __name__ == '__main__':
    main()
