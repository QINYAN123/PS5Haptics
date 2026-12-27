from unittest import TestCase, main
from unittest.mock import Mock

import numpy as np

from ww_detectors import Freeze
from ww_scene import Scene
from ww_vision import WWVision


class TestFreeze(TestCase):
    def test_overlap_cap(self):
        f = Freeze(3)
        f.extend(1, 2)
        f.extend(2, 2)
        f.extend(3, 5)
        self.assertEqual(f.elapsed(3.5), 2.5)
        self.assertEqual(f.until, 4)
        self.assertFalse(f.update(4, True))
        self.assertTrue(f.expired)
        self.assertFalse(f.update(4.1, True))

    def test_cast_focus_and_ocr(self):
        f = Freeze()
        self.assertFalse(f.update(1, True))
        f.cast(2)
        self.assertFalse(f.update(2.7, True))
        for i in (4, 6):
            f.cast(i)
            self.assertTrue(f.update(i + .2, True))
            self.assertFalse(f.update(i + .4, True, countdown=3.1 if i == 4 else None,
                                      focused=i == 4))
            self.assertIsNone(f.start)

    def test_no_ready_during_animation(self):
        reader = Mock()
        reader.cooldown.return_value = None
        v = WWVision(lambda: (0, 0), camera=Mock(width=1920, height=1080), ocr=reader,
                     cfg=dict(ww_freeze_compensation=True))
        v._setup()
        v.last_press['R'] = 10
        v._cast('liberation', 10.1)
        v.final['echo'].state = True
        frame = np.full((v.region.height, v.region.width, 3), 22, np.uint8)
        v.step(frame, 10.2)
        self.assertEqual(v.scene, Scene.ULT_FREEZE)
        self.assertIsNone(v.states(10.2)['echo'])
        self.assertEqual(v.poll(), [('ww', 'liberation', 'cast')])
        reader.cooldown.return_value = 8.5
        reader.read_gray.return_value = ''
        v.step(frame, 10.3)
        self.assertIsNone(v.freeze.start)
        self.assertEqual(v.cd_last['liberation'], (10.3, 8.5))


if __name__ == '__main__':
    main()
