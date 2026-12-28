"""共鸣、右列 R1 与大招播片：经真实输入入口及 HUD 识别链做无设备回归。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from ww_vision import WWVision, PAD_RES_X, PAD_RES_Y, PAD_X, icon_signature


class ResonanceR1Tests(unittest.TestCase):
    def setUp(self):
        self.labels = ['', 'L2', 'R2', 'R1']
        ocr = Mock()
        def badge(crop):
            v = int(crop[crop.shape[0]//2, crop.shape[1]//2])
            return self.labels[v-1] if 1 <= v <= 4 else ''
        ocr.read_gray.side_effect = badge
        ocr.cooldown.return_value = None
        self.v = v = WWVision(lambda: (0., 0.), ocr=ocr,
                              camera=SimpleNamespace(width=1920, height=1080))
        v._setup()
        v.mech = None
        self.pic = np.full((v.region.height, v.region.width, 4), 32, dtype=np.uint8)
        for i, y in enumerate((1320, 1530, 1740, 1950)):
            x0, y0 = v._pad_xy(3672, y)
            self.pic[y0, x0, :3] = i+1
        self.tick(8.)
        self.assertEqual(v.pad['liberation'], 1740)

    def draw(self, x, y, shape='normal', lit=False):
        cx, cy = self.v._pad_xy(x, y)
        patch = self.pic[cy-50:cy+50, cx-50:cx+50, :3]
        yy, xx = np.ogrid[-50:50,-50:50]
        rr = yy*yy + xx*xx
        patch[:] = 32
        if shape != 'dark':
            select = (np.abs(xx) < 6) if shape == 'normal' else (np.abs(yy) < 6)
            patch[(rr < 33**2) & select] = 250
        if lit:
            patch[(rr >= 37**2) & (rr < 48**2)] = (245, 55, 20)

    def tick(self, now):
        self.v.step(self.pic, now, round(now*100))
        return self.v.poll()

    def press(self, now, key):
        r = bytearray(64)
        r[8] = 8 | (0x80 if key == 'E' else 0)
        r[9] = 2 if key == 'R1' else 0
        r[6] = 240 if key == 'R' else 0
        with patch('ww_vision.time.monotonic', return_value=now):
            self.v.notify_input(r)

    def test_normal_and_digit_cooldown(self):
        self.draw(PAD_RES_X, PAD_RES_Y)
        self.tick(8.1)
        self.press(8.15, 'E')
        self.press(8.16, 'E')
        self.assertEqual(self.v.physical_skill_presses['E'], 8.15)
        self.assertEqual(self.v.last_press['E'], 8.15)
        normal = self.v._cooldown
        self.v._cooldown = lambda key, crop: 16.3 if key=='pad_resonance' else normal(key,crop)
        self.assertIn(('ww','resonance','cast'), self.tick(8.2))
        self.assertNotIn(('ww','resonance','cast'), self.tick(8.3))

    def test_glowing_ring_ready_cast(self):
        self.draw(PAD_RES_X, PAD_RES_Y, lit=True)
        self.assertNotIn(('ww','resonance','enhanced_ready'), self.tick(8.1))
        self.assertIn(('ww','resonance','enhanced_ready'), self.tick(8.2))
        self.press(8.22, 'E')
        self.draw(PAD_RES_X, PAD_RES_Y)
        self.assertIn(('ww','resonance','enhanced_cast'), self.tick(8.3))

    def test_icon_change_without_ring_and_switch(self):
        self.draw(PAD_RES_X, PAD_RES_Y)
        for t in (8.1,8.2,8.3):
            self.tick(t)
        self.assertIsNotNone(self.v.extra_skills.base)
        self.draw(PAD_RES_X, PAD_RES_Y,'alternate')
        self.tick(8.4)
        self.assertIn(('ww','resonance','enhanced_ready'), self.tick(8.5))
        self.press(8.52, 'E')
        self.draw(PAD_RES_X, PAD_RES_Y)
        self.assertIn(('ww','resonance','enhanced_cast'), self.tick(8.6))
        self.v.notify_hat(2, 8.65)
        self.tick(8.7)
        self.draw(PAD_RES_X, PAD_RES_Y,'alternate')
        seen = self.tick(8.9)+self.tick(9.)+self.tick(9.1)
        self.assertIsNone(self.v.extra_skills.base)
        self.assertFalse(any(e[2]=='enhanced_ready' for e in seen))

    def test_enhanced_ready_after_switch_when_already_glowing(self):
        self.v.notify_hat(2, 8.05)
        self.draw(PAD_RES_X, PAD_RES_Y, lit=True)
        for t in (8.1, 8.3, 8.4, 8.7, 9., 9.2):
            self.assertNotIn(('ww', 'resonance', 'enhanced_ready'), self.tick(t))
        self.assertTrue(self.v.extra_skills.hot)
        self.assertIn(('ww', 'resonance', 'enhanced_ready'), self.tick(9.3))
        self.assertNotIn(('ww', 'resonance', 'enhanced_ready'), self.tick(12.))

    def test_badge_loss_does_not_commit_e_drop(self):
        self.draw(PAD_RES_X, PAD_RES_Y)
        self.tick(8.1)
        self.press(8.15, 'E')
        self.draw(PAD_RES_X, PAD_RES_Y, 'dark')
        self.labels[:] = [''] * 4
        self.assertNotIn(('ww', 'resonance', 'cast'), self.tick(8.2))
        self.labels[:] = ['', 'L2', 'R2', 'R1']
        self.v.refresh_badges_after = 8.3
        self.assertNotIn(('ww', 'resonance', 'cast'), self.tick(8.3))

    def test_no_fourth_badge_no_special_even_with_lit_disc(self):
        self.labels[3] = ''
        self.v.refresh_badges_after = 8.1
        self.draw(PAD_X, 1950, lit=True)
        events = self.tick(8.1) + self.tick(8.2)
        self.assertNotIn(('ww', 'special_skill', 'ready'), events)
        self.assertFalse(self.v.extra_skills.r1)

    def test_late_r1_after_dark_does_not_cast(self):
        self.draw(PAD_X, 1950, lit=True)
        self.tick(8.1)
        self.tick(8.2)
        self.draw(PAD_X, 1950, 'dark')
        self.tick(8.3)
        self.press(8.31, 'R1')
        self.assertNotIn(('ww', 'special_skill', 'cast'), self.tick(8.4))

    def test_special_dark_or_collapse(self):
        for collapse in (False,True):
            with self.subTest(collapse=collapse):
                self.setUp()
                self.draw(PAD_X,1950,lit=True)
                # 绘制物体不含右侧角标。
                self.tick(8.1)
                self.assertIn(('ww','special_skill','ready'), self.tick(8.2))
                self.press(8.25,'R1')
                if collapse:
                    self.labels[:] = ['', '', 'L2', 'R2']
                    self.v.refresh_badges_after = 8.3
                else:
                    self.draw(PAD_X,1950,'dark')
                self.assertIn(('ww','special_skill','cast'), self.tick(8.3))
                self.assertNotIn(('ww','special_skill','cast'), self.tick(8.4))

    def test_special_already_lit_after_switch_is_silent(self):
        self.v.notify_hat(2,8.05)
        self.draw(PAD_X,1950,lit=True)
        seen = []
        for t in (8.1,8.3,8.4,8.5):
            seen.extend(self.tick(t))
        self.assertTrue(self.v.extra_skills.r1)
        self.assertNotIn(('ww','special_skill','ready'),seen)

    def test_liberation_cinematic(self):
        self.draw(PAD_X,1740,lit=True)
        self.tick(8.1)
        self.tick(8.2)
        self.assertTrue(self.v.final['liberation'].state)
        self.press(8.25,'R')
        self.tick(8.3)
        self.labels[:] = ['']*4
        self.draw(PAD_X,1740,'dark')
        seen = self.tick(8.85)+self.tick(8.95)
        self.assertEqual(seen.count(('ww','liberation','cast')),1)

    def test_physical_r2_and_black_cutscene(self):
        self.draw(PAD_X,1740,lit=True)
        self.tick(8.1)
        self.tick(8.2)
        self.press(8.25,'R')
        self.pic[...] = 0
        self.assertEqual(self.tick(8.35).count(('ww','liberation','cast')),1)
        self.assertNotIn(('ww','liberation','cast'), self.tick(8.45))
        self.assertTrue(self.v.blank_frame)

    def test_non_gamepad_modes_drop_baseline(self):
        self.draw(PAD_RES_X, PAD_RES_Y)
        for t in (8.1, 8.2, 8.3):
            self.tick(t)
        self.assertIsNotNone(self.v.extra_skills.base)
        self.v.mech = Mock()
        self.v.mech.current.return_value = ('ground', 12.)
        self.v.mech.poll_events.return_value = []
        self.draw(PAD_RES_X, PAD_RES_Y, lit=True)
        self.assertFalse(self.tick(8.4))
        self.assertIsNone(self.v.extra_skills.base)
        self.v.mech = None
        self.v.notify_hat(6, 8.45)
        self.assertFalse(self.tick(8.85))
        self.assertIsNone(self.v.extra_skills.base)

    def test_delayed_first_frame_uses_750ms_window(self):
        self.draw(PAD_X, 1740, lit=True)
        self.tick(8.1)
        self.tick(8.2)
        self.press(8.22,'R')
        self.labels[:] = ['']*4
        self.draw(PAD_X, 1740,'dark')
        self.assertIn(('ww','liberation','cast'), self.tick(8.92))

    def test_duplicate_frame_and_keyboard(self):
        self.draw(PAD_RES_X,PAD_RES_Y,lit=True)
        self.v._read_extra_skills(self.pic,8.1,1001)
        self.v._read_extra_skills(self.pic,8.2,1001)
        self.assertEqual(self.v.extra_skills.hot_frames,1)
        self.assertEqual(self.v.poll(),[])
        self.v.step(self.pic,8.3,2001)
        self.v.step(self.pic,8.4,2001)
        self.assertEqual(self.v.extra_skills.last_frame,2001)
        self.v.pad=None
        self.v.ocr=False
        self.tick(8.3)
        self.assertEqual(self.v.poll(),[])
        self.assertIsNone(icon_signature(self.pic,0,0,60))

if __name__ == '__main__':
    unittest.main()
