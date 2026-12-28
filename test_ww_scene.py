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

    def badge_fixture(self):
        # 真正经过 _tick / OCR 裁片 / 菜单门控 / 状态去抖，不运行游戏或写手柄。
        from ww_vision import PAD_X, PAD_BADGE_X, PAD_SLOTS
        v = self.v
        v.bike.update = Mock()  # 测技能状态的 1s TTL，不让合成图案被当作摩托 HUD。
        v.ocr = Mock()
        v.ocr.cooldown.return_value = None
        self.labels = ['', '12', 'R2', 'R1']
        def read(gray):
            idx = int(gray[gray.shape[0] // 2, gray.shape[1] // 2]) - 1
            return self.labels[idx] if 0 <= idx < len(self.labels) else ''
        v.ocr.read_gray.side_effect = read
        for i, slot in enumerate(PAD_SLOTS):
            x, y = v._pad_xy(PAD_BADGE_X, slot)
            self.image[y, x] = i + 1
        # 无能量环的就绪大招：亮字形 + 暗底，必须有角标确认，不能靠亮背景过关。
        for slot in PAD_SLOTS[1:3]:
            x, y = v._pad_xy(PAD_X, slot)
            self.image[y-12:y+12, x-12:x+12] = 245
        for i in range(12):
            self.tick(i + 1, 1. + i / 10)
        return v

    def test_v241_badge_aliases_stay_ready_for_32_combat_ticks(self):
        v = self.badge_fixture()
        scans = []
        for i in range(32):
            now = round(2.2 + i / 10, 4)
            # 偶发 R2 丢 R，只有在右边仍有 R1 锚点时才能接受。
            self.labels[:] = ['', 'L2', '2', 'R1'] if i % 10 in (3, 4, 5) else ['', '12', 'R2', 'R1']
            before = v.ocr.read_gray.call_count
            self.tick(13 + i, now)
            self.assertEqual(v.scene, Scene.EXPLORE)
            self.assertTrue(v.states(now)['echo'] and v.states(now)['liberation'])
            self.assertLessEqual(now - v.context_seen, .35 + 1e-8)
            self.assertGreater(v.lib_badges_until, now)
            if v.ocr.read_gray.call_count != before:
                scans.append((self.labels[2], v.ocr.read_gray.call_count - before))
                self.assertAlmostEqual(v.lib_badges_until, now + 1.25)
        self.assertIn(('R2', 2), scans)  # 上次布局未变，只读两个槽。
        self.assertIn(('2', 4), scans)   # 弱 R2 必须真的补读 R1。
        self.labels[:] = ['', 'L2', '2', '']
        previous = v.context_seen
        self.tick(50, 6.)
        self.assertEqual(v.context_seen, previous)
        self.assertEqual(v.lib_badges_until, 0.)

    def test_v241_one_missed_scan_and_350ms_capture_stall(self):
        v = self.badge_fixture()
        self.assertTrue(v.states(2.1)['liberation'])
        self.capture.grab.return_value = None
        v._tick(2.45)
        self.assertEqual(v.scene, Scene.EXPLORE)
        self.assertTrue(v.states(2.45)['echo'] and v.states(2.45)['liberation'])
        last_seen = v.context_seen
        self.labels[:] = [''] * 4
        for i in range(2):
            now = 2.5 + i / 10
            self.tick(21 + i, now)
            self.assertEqual(v.scene, Scene.EXPLORE)
            self.assertTrue(v.states(now)['echo'] and v.states(now)['liberation'])
        self.assertEqual(v.context_seen, last_seen)
        self.assertEqual(v._badge_misses, 1)
        self.labels[:] = ['', 'L2', 'R2', 'R1']
        self.tick(23, 2.91)
        self.assertEqual(v._badge_misses, 0)
        self.capture.grab.return_value = None
        self.assertFalse(any(v.states(3.92).values()))
        v._tick(3.92)
        self.assertEqual(v.scene, Scene.INACTIVE)

    def test_v241_textured_menu_two_misses_and_first_frame_recovery(self):
        v = self.badge_fixture()
        self.labels[:] = [''] * 4
        last = v.context_seen
        for i in range(1, 19):
            now = 2.1 + i / 10
            self.tick(12 + i, now)
            if v.scene == Scene.MENU_SUPPRESSED:
                self.assertGreaterEqual(v._badge_misses, 2)
                self.assertGreater(now - last, 1.10)
                break
            self.assertFalse(v._badge_misses >= 2 and now - last > 1.10)
        else:
            self.fail('有纹理的菜单未触发静音')
        self.assertFalse(any(v.states(now).values()))
        # 选择既不到常规扫描时间、也不是第 5 帧的下一帧。
        for _ in range(5):
            if v.frames % 5 != 0 and now - v.context_scan < .10:
                break
            now += .25
            self.tick(v._frame_id + 1, now)
            self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.assertNotEqual(v.frames % 5, 0)
        self.assertLess(now - v.context_scan, .10)
        self.labels[:] = ['', 'I2', 'R2', 'R1']
        now += .25
        # 模拟输出线程在 OCR 处理途中读取：本帧没判完，不能提前放开菜单保护。
        read = v.ocr.read_gray.side_effect
        mid_scan = []
        def during_scan(gray):
            mid_scan.append(any(v.states(now).values()))
            return read(gray)
        v.ocr.read_gray.side_effect = during_scan
        self.tick(v._frame_id + 1, now)
        self.assertTrue(mid_scan)
        self.assertFalse(any(mid_scan))
        self.assertEqual(v.scene, Scene.EXPLORE)
        self.assertFalse(v._menu_badge_suppressed)
        self.assertEqual(v.context_seen, now)
        self.assertTrue(v.lib_badges_until > now)

    def test_v241_weak_badges_need_neighbour_support(self):
        v = self.badge_fixture()
        for i, (echo, lib, r1, context, confirmed) in enumerate((
            ('I2', 'R2', '', True, True), ('|2', 'R2', '', True, True),
            ('2', 'R2', '', True, False), ('2', 'R2', 'R1', True, True),
            ('2', '2', 'R1', True, True), ('L2', '2', '', False, False),
            ('XX2', 'R2', 'R1', False, False),
        )):
            with self.subTest(echo=echo, lib=lib, r1=r1):
                now = 3.0 + i
                self.labels[:] = ['', echo, lib, r1]
                v._pad_update(self.image, now)
                self.assertEqual(v.context_seen == now, context)
                self.assertEqual(v.lib_badges_until, now + 1.25 if confirmed else 0.)

    def test_v241_single_miss_cannot_arm_an_unready_conditional_or_hide_cooldown(self):
        v = self.badge_fixture()
        self.labels[:] = [''] * 4
        self.tick(30, 2.5)
        self.assertEqual(v._badge_misses, 1)
        self.assertEqual(v.lib_badges_until, 0.)
        v.ocr.cooldown.return_value = 3.0
        self.assertFalse(v._pad_wants(self.image, 2.51)['liberation'])
        v.ocr.cooldown.return_value = None
        v.cd_last.clear()
        v.final['liberation'].state = False
        self.assertFalse(v._pad_wants(self.image, 2.55)['liberation'])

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

    def test_v250_menu_dpad_switch_keeps_suppressed(self):
        v = self.badge_fixture()
        self.labels[:] = [''] * 4
        for i in range(1, 20):
            now = 2.1 + i / 10
            self.tick(12 + i, now)
            if v.scene == Scene.MENU_SUPPRESSED:
                break
        self.assertTrue(v._menu_badge_suppressed)
        # 菜单内按十字键切人进入 settle_until 期间，绝不提前解除菜单抑制。
        v.notify_hat(2, now + 0.05)
        self.tick(v._frame_id + 1, now + 0.06)
        self.assertTrue(v._menu_badge_suppressed)
        self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.assertFalse(any(v.states(now + 0.06).values()))
        # settle 结束但仍未确认角标时继续抑制。
        self.tick(v._frame_id + 1, now + 0.30)
        self.assertTrue(v._menu_badge_suppressed)
        self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        # 重新观测到合法确认角标后才解除抑制。
        self.labels[:] = ['', '22', 'R2', 'R']
        t_rec = now + 0.40
        self.tick(v._frame_id + 1, t_rec)
        self.assertFalse(v._menu_badge_suppressed)
        self.assertEqual(v.scene, Scene.EXPLORE)
        self.assertEqual(v.context_seen, t_rec)

    def test_v250_badge_miss_debounce_and_no_fake_lib_cast(self):
        v = self.badge_fixture()
        self.labels[:] = [''] * 4
        # 10 FPS 下 0.1s 内连续两次扫描只能扣 1 次 miss。
        v._pad_update(self.image, 2.50)
        v._pad_update(self.image, 2.60)
        self.assertEqual(v._badge_misses, 1)
        v._pad_update(self.image, 2.76)
        self.assertEqual(v._badge_misses, 2)
        # 仅因 lib_badges_until 过期导致 R2 消失且无 CD，绝不伪造 liberation cast。
        v.lib_badges_until = 0.0
        v.cd['liberation'] = None
        v.final['liberation'].state = True
        v.final['liberation'].pending = False
        v.final['liberation'].count = 0
        v.last_press['R'] = 2.70
        v.last_cast['R'] = -9.0
        v.events.clear()
        v._pad_wants = lambda _f, _n: {'resonance': None, 'echo': True, 'liberation': False}
        v._read_skills(self.image, 2.80, 0.0, 1.0, {})
        v._read_skills(self.image, 2.85, 0.0, 1.0, {})
        self.assertNotIn(('ww', 'liberation', 'cast'), list(v.events))
        self.assertIsNone(v.freeze.start)

    def test_v250_ult_freeze_no_cross_thread_tear(self):
        v = self.badge_fixture()
        v.cfg['ww_freeze_compensation'] = True
        v.scene = Scene.ULT_FREEZE
        v._ult_frozen = True
        seen_scenes = []
        seen_states = []
        orig_frozen = v._frozen
        def spy_frozen(frame, now, hidden):
            seen_scenes.append(v.scene)
            seen_states.append(any(v.states(now).values()))
            return orig_frozen(frame, now, hidden)
        v._frozen = spy_frozen
        v.freeze.cast(2.2)
        v.freeze.update(2.3, True)
        v.step(self.image, 2.35, 99)
        self.assertTrue(seen_scenes)
        self.assertEqual(seen_scenes[0], Scene.ULT_FREEZE)
        self.assertFalse(any(seen_states))

    def test_v250_ocr_variants_and_unverified_layout_guard(self):
        v = self.badge_fixture()
        # 实机 '22' 强 L2 与 'R' 弱 R1 锚点直接确认。
        self.labels[:] = ['', '22', '2', 'R']
        v._pad_update(self.image, 3.0)
        self.assertEqual(v.context_seen, 3.0)
        self.assertGreater(v.lib_badges_until, 3.0)
        # 同槽 2-slot 变体：''|''|'2'|'R2' 满足 context_ok，''|''|'L2'|'2' 在 <=1.2s 内仅续期 pad_time。
        self.labels[:] = ['', '', 'L2', 'R2']
        v._pad_update(self.image, 3.5)
        self.assertEqual(v.pad, {'echo': 1740, 'liberation': 1950})
        self.labels[:] = ['', '', '2', 'R2']
        v._pad_update(self.image, 4.0)
        self.assertEqual(v.pad_time, 4.0)
        self.assertEqual(v.context_seen, 4.0)
        self.assertEqual(v.lib_badges_until, 0.0)
        prev_ctx = v.context_seen
        self.labels[:] = ['', '', 'L2', '2']
        v._pad_update(self.image, 4.5)
        self.assertEqual(v.pad_time, 4.5)
        self.assertEqual(v.context_seen, prev_ctx)
        self.assertEqual(v.lib_badges_until, 0.0)
        # 未校验通过的噪声布局（如 XX2|R2|R1）绝不改写 self.pad / self.pad_time 或清空 after_bike。
        saved_pad, saved_time = dict(v.pad), v.pad_time
        v.after_bike = True
        self.labels[:] = ['XX2', 'R2', 'R1', '']
        v._pad_update(self.image, 5.0)
        self.assertEqual(v.pad, saved_pad)
        self.assertEqual(v.pad_time, saved_time)
        self.assertTrue(v.after_bike)
        # 确认恢复后 states() 正常输出。
        self.labels[:] = ['', 'L2', 'R2', 'R1']
        v.after_bike = False
        self.tick(100, 5.4)
        self.tick(101, 5.5)
        self.assertFalse(v._menu_badge_suppressed)
        self.assertTrue(v.states(5.5)['liberation'])

    def test_liberation_survives_badge_arbitration_then_black_and_flat(self):
        from ps5_haptics_app import _event_playback_allowed
        v = self.badge_fixture()
        v.poll()
        v.physical_presses[1] = 2.18
        self.labels[:] = [''] * 4
        v.refresh_badges_after = 2.2
        self.tick(13, 2.2)
        self.assertAlmostEqual(v._liberation_cinematic_until, 4.4)
        for fid, t in enumerate((2.6, 3., 3.3), 14):
            self.tick(fid, t)
            self.assertFalse(v._menu_badge_suppressed)
            self.assertNotEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.image.fill(0)
        self.tick(17, 3.4)
        self.tick(18, 3.5)
        self.assertTrue(_event_playback_allowed(v, 3.5, True, False))
        self.assertFalse(_event_playback_allowed(v, 3.5, False, False))
        self.assertFalse(_event_playback_allowed(v, 3.5, True, True))
        self.image.fill(38)
        self.tick(19, 4.39)
        self.assertTrue(_event_playback_allowed(v, 4.39, True, False))
        self.assertEqual(v.poll().count(('ww', 'liberation', 'cast')), 1)
        self.tick(20, 4.41)
        self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.assertFalse(_event_playback_allowed(v, 4.41, True, False))

    def test_black_cast_cancelled_by_wheel_switch_reset_or_focus_loss(self):
        from ps5_haptics_app import _event_playback_allowed
        for stop in ('wheel', 'switch', 'reset', 'focus'):
            with self.subTest(stop=stop):
                self.setUp()
                v = self.badge_fixture()
                v.poll()
                v.physical_presses[1] = 2.15
                self.image.fill(0)
                self.tick(13, 2.2)
                self.image.fill(35)
                self.tick(14, 2.4)
                self.assertTrue(v.cinematic_active(2.4))
                if stop == 'wheel':
                    v.notify_hat(6, 2.41)
                    self.assertFalse(_event_playback_allowed(v, 2.8, True, False))
                elif stop == 'switch':
                    v.notify_hat(2, 2.5)
                elif stop == 'reset':
                    v.reset_input_state()
                else:
                    self.tracker.poll.return_value = replace(self.window, foreground=False)
                self.tick(15, 2.8)
                self.assertFalse(v.cinematic_active(2.8))
                self.assertFalse(_event_playback_allowed(v, 2.8, True, False))

    def test_badge_menu_blocks_mech_update_until_recovery(self):
        v = self.badge_fixture()
        v._menu_badge_suppressed = True
        self.labels[:] = [''] * 4
        v.mech = Mock()
        v.mech.poll_events.return_value = []
        v.mech.current.return_value = ('flight', 10.)
        self.tick(40, 3.)
        v.mech.update.assert_not_called()
        self.assertEqual(v.scene, Scene.MENU_SUPPRESSED)
        self.assertEqual(v.mech_state(3.), 'other')

    def test_wgc_split_preserves_full_resonance_ring(self):
        from ww_vision import PAD_RES_X, PAD_RES_Y, PAD_RES_RING
        for bike in (False, True):
            r = Rect(0, 0, 3840, 2160)
            w = replace(self.window, client_rect=r)
            v = WWVision(lambda: (0, 0), tracker=self.tracker, capture=self.capture, ocr=False, bike=bike)
            self.tracker.poll.return_value = w
            v._setup(w)
            hud, forte = v.wgc_hud['hud'], v.wgc_hud['forte']
            left = PAD_RES_X - PAD_RES_RING[1] - 4
            self.assertLessEqual(hud.left, left)
            pixels = np.zeros((hud.height, hud.width, 3), np.uint8)
            pixels[PAD_RES_Y - hud.top, left - hud.left] = 213
            tiles = dict(hud=pixels, forte=np.full((forte.height, forte.width, 3), 117, np.uint8))
            self.capture.grab.return_value = FrameContext(1, 1., 5, w, False, 'wgc', tiles)
            v.step = Mock()
            v._tick(1.)
            image = v.step.call_args.args[0]
            x, y = v._pad_xy(left, PAD_RES_Y)
            self.assertEqual(image[y, x, 0], 213)
            self.assertEqual(image[y, x - 1, 0], 0)
            fx, fy = v.forte_box[:2]
            self.assertEqual(image[fy, fx, 0], 117)

    def test_v250_mech_suppresses_normal_skills_and_emits_events(self):
        v = self.badge_fixture()
        v.mech = Mock()
        v.mech.current.return_value = ('ground', 10.0)
        v.mech.poll_events.return_value = [('ww', 'mech_enter', 'ground')]
        v.final['echo'].state = True
        v.final['liberation'].state = True
        self.tick(200, 3.0)
        v._publish()
        self.assertEqual(v.status['mech'], 'ground')
        self.assertFalse(any(v.states(3.0).values()))
        self.assertIn(('ww', 'mech_enter', 'ground'), v.poll())


if __name__ == '__main__':
    main()
