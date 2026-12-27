from dataclasses import FrozenInstanceError, replace
from unittest import TestCase, main
from unittest.mock import Mock

import numpy as np

from ww_geometry import Rect
from ww_scene import FrameContext, Scene, classify, interval
from ww_vision import WWVision
from ww_window import WindowSnapshot


class TestScene(TestCase):
    def test_priority_and_cache(self):
        self.assertEqual(classify(active=False, menu=True), Scene.INACTIVE)
        self.assertEqual(classify(black=True, menu=True), Scene.INACTIVE)
        self.assertEqual(classify(menu=True, bike=True), Scene.MENU_SUPPRESSED)
        self.assertEqual(classify(bike=True, frozen=True), Scene.BIKE)
        self.assertEqual(classify(frozen=True, combat=True), Scene.ULT_FREEZE)
        self.assertEqual(classify(combat=True), Scene.COMBAT)
        self.assertEqual(interval(Scene.MENU_SUPPRESSED, True), .25)
        self.assertEqual(interval(Scene.EXPLORE, True), 1 / 30)
        ctx = FrameContext(7, 10, 2, None, False, 'test')
        compute = Mock(return_value=None)
        for _ in range(2):
            self.assertIsNone(ctx.feature('ocr', compute))
        compute.assert_called_once()
        with self.assertRaises(FrozenInstanceError):
            ctx.frame_id = 8

    def setUp(self):
        r = Rect(0, 0, 1920, 1080)
        self.window = WindowSnapshot(2, 3, r, r, 96, True, True, 5)
        self.tracker, self.capture = Mock(), Mock()
        self.tracker.poll.return_value = self.window
        self.v = WWVision(lambda: (0, 0), tracker=self.tracker, capture=self.capture,
                          hwnd=2, ocr=False, bike=True, cfg=dict(ww_concerto_fx=True))
        self.v._setup(self.window)
        self.image = np.full((self.v.region.height, self.v.region.width, 3), 26, np.uint8)

    def tick(self, fid, t):
        self.capture.grab.return_value = FrameContext(fid, t, 5, self.window, False,
                                                      'dxgi', {'hud': self.image})
        self.v._tick(t)

    def test_end_to_end_split_hdr_and_wheel(self):
        from test_ww_concerto import ring
        from ww_capture import Capture
        calls = []

        def grab(boxes, nits, gamma):
            calls.append(boxes)
            result = {name: np.full((b.height, b.width, 3), 28, np.uint8) for name, b in boxes.items()}
            result['hud'][::8, ::8] = 248
            if 'concerto' in result:
                result['concerto'] = ring(size=result['concerto'].shape[:2])
                result['boss'][9:14, 19:430] = (30, 112, 240)
            return result

        cfg = dict(ww_hdr_mode='fp16', ww_combat_detection=True, ww_boss_fx=True, ww_concerto_fx=True)
        device = Mock(steps={}, grab=grab)
        c = Capture(cfg, wgc_factory=lambda *a: device, dxgi_factory=Mock(side_effect=AssertionError))
        v = WWVision(lambda: (0, 0), cfg=cfg, tracker=self.tracker, capture=c, ocr=False, skills=False)
        v._tick(1.)
        self.assertFalse(v.poll())
        v._tick(1.1)
        v._publish()
        self.assertEqual(v.status['backend'], 'wgc')
        self.assertTrue(v.status['hdr'] and v.status['boss'] and v.status['concerto'])
        self.assertEqual(v.scene, Scene.COMBAT)
        self.assertEqual({ev[1] for ev in v.poll()}, {'boss_enter', 'concerto_ready'})
        self.assertIn('enemy', calls[0])
        self.assertNotIn('enemy', calls[1])
        self.assertLess(calls[0]['forte'].right, calls[0]['hud'].left)
        v.notify_hat(6, 1.2)
        v._tick(1.6)
        self.assertEqual(set(calls[-1]), {'hud', 'forte'})
        self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.assertFalse(v.concerto.full or v.boss.active or v.poll())
        c.close()
        device.close.assert_called_once()

    def test_focus_loss_and_stale_generation(self):
        v = self.v
        self.tick(1, 1.)
        v.events.append(('ww', 'boss_enter', 'enter'))
        v.freeze.extend(1, 2)
        v.final['echo'].state = True
        self.tracker.poll.return_value = replace(self.window, foreground=False)
        self.tick(2, 1.1)
        self.assertIsNone(v.freeze.start)
        self.assertFalse(v.poll())
        self.assertIsNone(v.states(1.1)['echo'])
        self.capture.grab.assert_called_once()
        self.assertEqual(v.scene, Scene.INACTIVE)
        self.tracker.poll.side_effect = [self.window, replace(self.window, generation=6)]
        self.tick(3, 1.2)
        self.assertEqual(v.scene, Scene.INACTIVE)
        self.assertEqual(v.frames, 1)

    def test_menu_wheel_black(self):
        v = self.v
        self.tick(1, 1.)
        self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.image[::8, ::8] = 226
        v.notify_hat(6, 1.1)
        self.tick(2, 1.6)
        self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.assertFalse(v.poll())
        self.assertEqual(v.bike.state[0], 'other')
        v.notify_hat(8, 2)
        self.tick(3, 2.1)
        self.assertEqual(v.scene, Scene.EXPLORE)
        v.events.append(('ww', 'concerto_ready', 'ready'))
        v.freeze.extend(2, 1)
        self.image.fill(0)
        self.tick(4, 2.2)
        self.assertFalse(v.poll())
        self.assertIsNone(v.freeze.start)
        self.assertEqual(v.scene, Scene.INACTIVE)


if __name__ == '__main__':
    main()
