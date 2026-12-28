"""《鸣潮》4.0 隧铠 HUD 状态机、模板校验、扳机曲线与可选实机回归测试。"""
import datetime
import os
from pathlib import Path
import unittest
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import numpy as np
from PIL import Image

from ww_bike import BikeHud, hud_feature
from ww_mech import (
    GROUND_L2_ZONES,
    MECH_BOXES,
    MECH_HUD_TTL,
    MECH_LOSS_CONFIRM_TTL,
    WEAK_CONTINUE_MAX_S,
    OVERCLOCK_R2_ZONES,
    R2_BURST_THRESHOLD,
    TEMPLATE_KEYS,
    MechHud,
    mech_templates,
    mech_trigger_effects,
    r2_burst_ratio,
)


def _unpack_zone_strengths(effect_bytes):
    """将 0x21 / 0x05 扳机效果包解码为 10 段 0..8 整数力值列表。"""
    assert isinstance(effect_bytes, (bytes, bytearray)) and len(effect_bytes) == 11
    if effect_bytes[0] == 0x05:
        return [0] * 10
    assert effect_bytes[0] == 0x21
    mask = int.from_bytes(effect_bytes[1:3], 'little')
    packed = int.from_bytes(effect_bytes[3:7], 'little')
    return [((packed >> (3 * z)) & 0x7) + 1 if (mask & (1 << z)) else 0 for z in range(10)]


def _make_patch(seed):
    """生成高对比度合成图块并返回 BGR ndarray 与对应边缘特征向量。"""
    rng = np.random.default_rng(seed)
    grid = rng.integers(0, 2, size=(6, 6), dtype=np.uint8) * 255
    gray = np.repeat(np.repeat(grid, 8, axis=0), 8, axis=1)
    bgr = np.repeat(gray[..., None], 3, axis=2)
    vec = hud_feature(Image.fromarray(gray, mode='L'))
    return bgr, vec


def _make_burst_patch(active=False):
    """生成 48x48 R2 槽位合成图：active=True 时铺满高饱和紫色（BGR）。"""
    crop = np.zeros((48, 48, 3), dtype=np.uint8)
    if active:
        # 对应实测 Dec 27 满能紫光环 meanRGB=(157, 91, 229) -> BGR=(229, 91, 157)。
        crop[:16, :] = (229, 91, 157)
    return crop


def _build_synthetic_env():
    """构造 6 个互不相同的合成模板与 4K 区域坐标映射函数。"""
    patches = {}
    templates = {}
    for idx, key in enumerate(TEMPLATE_KEYS):
        bgr, vec = _make_patch(100 + idx * 17)
        patches[key] = bgr
        templates[key] = vec[None]

    def pixel(x, y):
        return x - 2221, y - 1220

    def compose(top=None, l2=None, r1=None, r2=None):
        frame = np.zeros((830, 1501, 3), dtype=np.uint8)
        for name, src in (('top', top), ('l2', l2), ('r1', r1), ('r2', r2)):
            if src is None:
                continue
            bx0, by0, bx1, by1 = MECH_BOXES[name]
            x0, y0 = pixel(bx0, by0)
            x1, y1 = pixel(bx1, by1)
            resized = np.asarray(Image.fromarray(src).resize((x1 - x0, y1 - y0), Image.Resampling.NEAREST))
            frame[y0:y1, x0:x1] = resized
        return frame

    return patches, templates, pixel, compose


class MechTemplateTests(unittest.TestCase):
    def test_real_templates_load_and_valid(self):
        tpl = mech_templates()
        self.assertEqual(set(tpl.keys()), set(TEMPLATE_KEYS))
        for key in TEMPLATE_KEYS:
            arr = tpl[key]
            self.assertEqual(arr.ndim, 2)
            self.assertGreater(len(arr), 0)
            self.assertEqual(arr.shape[1], 1386)
            self.assertEqual(arr.dtype.kind, 'f')
            self.assertTrue(np.isfinite(arr).all())
            self.assertTrue(np.any(arr))

    def test_corrupted_templates_degrade_gracefully(self):
        for err in (FileNotFoundError(), ValueError('bad'), OSError('io')):
            with patch('ww_mech.mech_templates', side_effect=err):
                hud = MechHud()
                self.assertTrue(hud.error)
                hud.update(np.zeros((10, 10, 3), np.uint8), lambda x, y: (x, y), 1.0, 1)
                self.assertEqual(hud.current(1.0), ('other', 0.0))
                self.assertEqual(hud.poll_events(), [])

        bad_tpl = {k: np.zeros((1, 1386), np.float32) for k in TEMPLATE_KEYS}
        hud = MechHud(templates=bad_tpl)
        self.assertTrue(hud.error)
        self.assertEqual(hud.current(2.0), ('other', 0.0))

        nan_tpl = {k: np.full((1, 1386), np.nan, np.float32) for k in TEMPLATE_KEYS}
        self.assertTrue(MechHud(templates=nan_tpl).error)


class MechStateMachineTests(unittest.TestCase):
    def setUp(self):
        self.patches, self.templates, self.pixel, self.compose = _build_synthetic_env()
        self.hud = MechHud(templates=self.templates)

    def test_normal_state_stays_other(self):
        f = self.compose(top=self.patches['top_norm'])
        self.hud.update(f, self.pixel, 1.0, 1)
        self.hud.update(f, self.pixel, 1.1, 2)
        self.assertEqual(self.hud.current(1.1)[0], 'other')
        self.assertEqual(self.hud.poll_events(), [])

    def test_ground_enter_flight_overclock_and_fast_exit(self):
        ground_f = self.compose(
            top=self.patches['top_mech'],
            l2=self.patches['l2_ground'],
            r1=self.patches['r1_ground'],
            r2=_make_burst_patch(False),
        )
        # 首帧只保留内部候选，不向扳机或视觉线程发布。
        self.hud.update(ground_f, self.pixel, 10.0, 1)
        self.assertEqual(self.hud.current(10.0), ('other', 0.0))
        self.assertEqual(self.hud.snapshot(10.0), ('other', 0.0))
        self.assertFalse(self.hud.confirmed)
        self.assertEqual(self.hud.poll_events(), [])

        # 相同 frame_id 去重不推进确认计数。
        self.hud.update(ground_f, self.pixel, 10.05, 1)
        self.assertFalse(self.hud.confirmed)
        self.assertEqual(self.hud.poll_events(), [])

        # 第 2 帧确认并触发 mech_enter。
        self.hud.update(ground_f, self.pixel, 10.1, 2)
        self.assertTrue(self.hud.confirmed)
        self.assertEqual(self.hud.current(10.1)[0], 'ground')
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_enter', 'ground')])

        # 切飞行态触发 mech_flight。
        flight_f = self.compose(
            top=self.patches['top_mech'],
            l2=self.patches['l2_flight'],
            r1=self.patches['r1_flight'],
        )
        self.hud.update(flight_f, self.pixel, 10.2, 3)
        self.assertEqual(self.hud.current(10.2)[0], 'flight')
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_flight', 'on')])

        # 地面超频紫环连续 2 帧才升格 overclock 并触发 mech_overclock。
        burst_f = self.compose(
            top=self.patches['top_mech'],
            l2=self.patches['l2_ground'],
            r1=self.patches['r1_ground'],
            r2=_make_burst_patch(True),
        )
        self.hud.update(burst_f, self.pixel, 10.3, 4)
        self.assertEqual(self.hud.current(10.3)[0], 'ground')
        self.assertEqual(self.hud.poll_events(), [])

        self.hud.update(burst_f, self.pixel, 10.4, 5)
        self.assertEqual(self.hud.current(10.4)[0], 'overclock')
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_overclock', 'ready')])

        # 普通共鸣者 top_norm 强特征触发快速退出并发出 mech_exit。
        norm_f = self.compose(top=self.patches['top_norm'])
        self.hud.update(norm_f, self.pixel, 10.5, 6)
        self.assertEqual(self.hud.current(10.5), ('other', 0.0))
        self.assertFalse(self.hud.confirmed)
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_exit', 'off')])

    def test_ttl_expiry_emits_exit(self):
        ground_f = self.compose(
            top=self.patches['top_mech'],
            l2=self.patches['l2_ground'],
            r1=self.patches['r1_ground'],
        )
        self.hud.update(ground_f, self.pixel, 5.0, 1)
        self.hud.update(ground_f, self.pixel, 5.1, 2)
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_enter', 'ground')])
        self.assertEqual(self.hud.current(5.1 + MECH_HUD_TTL - 0.01)[0], 'ground')
        self.assertEqual(self.hud.current(5.1 + MECH_HUD_TTL + 0.01), ('other', 0.0))
        self.assertEqual(self.hud.poll_events(), [])
        self.assertTrue(self.hud.confirmed)
        self.assertEqual(self.hud.current(5.1 + MECH_LOSS_CONFIRM_TTL), ('other', 0.0))
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_exit', 'off')])

    def test_short_loss_recovers_overclock_and_only_long_loss_emits_exit(self):
        burst = self.compose(top=self.patches['top_mech'], l2=self.patches['l2_ground'],
                             r2=_make_burst_patch(True))
        self.hud.update(burst, self.pixel, 1.0, 1)
        self.hud.update(burst, self.pixel, 1.10, 2)
        self.assertEqual(self.hud.current(1.10)[0], 'overclock')
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_enter', 'overclock'),
                                                  ('ww', 'mech_overclock', 'ready')])
        before = (self.hud.confirmed, self.hud._last_mode, self.hud._overclock_streak)
        gap = 1.10 + MECH_HUD_TTL + .01
        recovered = gap + .04
        for now in (gap, recovered + MECH_LOSS_CONFIRM_TTL):
            self.assertEqual(self.hud.snapshot(now), ('other', 0.0))
        self.assertEqual(self.hud.current(gap), ('other', 0.0))
        self.hud.update(self.compose(), self.pixel, gap + .01, 3)
        self.assertEqual((self.hud.confirmed, self.hud._last_mode, self.hud._overclock_streak), before)
        self.assertEqual(self.hud.poll_events(), [])
        self.hud.update(burst, self.pixel, recovered, 4)
        self.assertEqual(self.hud.current(recovered)[0], 'overclock')
        self.assertEqual(self.hud.poll_events(), [])
        self.hud.expire_if_lost(recovered + MECH_LOSS_CONFIRM_TTL - 0.001)
        self.assertEqual(self.hud.poll_events(), [])
        self.hud.expire_if_lost(recovered + MECH_LOSS_CONFIRM_TTL + 0.001)
        self.hud.current(5.0)
        self.assertEqual(self.hud.poll_events(), [('ww', 'mech_exit', 'off')])

    def test_weak_top_right_slots_and_blocked_frame_leases(self):
        def feed(n, scores, burst=0.):
            with patch.object(self.hud, '_score_crop', side_effect=scores), patch('ww_mech.r2_burst_ratio', return_value=burst):
                self.hud.update(self.compose(), self.pixel, n, int(n * 100))
            return self.hud.current(n)[0]

        self.assertEqual(feed(0., [.05, .04, .98, .02, .08, .05]), 'other')
        self.assertEqual(feed(.1, [.05, .04, .98, .02, .08, .05]), 'ground')
        self.assertTrue(self.hud.confirmed)
        self.assertEqual(feed(1.0, [.05, .04, .10, .63, .08, .62]), 'flight')
        self.assertEqual(feed(2.6, [.05, .04, .10, .10, .08, .10], .06), 'flight')
        self.assertEqual(self.hud.current(4.1)[0], 'flight')
        self.assertEqual(feed(4.12, [.03, .91, .48, .10, .04, .02]), 'flight')
        self.assertEqual(feed(4.15, [.03, .91, .08, .10, .04, .02]), 'other')
        self.assertEqual(feed(4.2, [.05, .04, .10, .10, .08, .10], .10), 'other')

    def test_normal_hud_veto_weak_top_and_blue_ring_cases(self):
        cases = [
            ((.05, .95, .98, .98, .99, .99), 'other'),
            ((.05, .39, .75, .54, .20, .54), 'ground'),
            ((.05, .39, .75, .55, .20, .55), 'flight'),
            ((.05, .39, .10, .72, .20, .10), 'flight'),
            ((.05, .39, .10, .10, .20, .72), 'flight'),
            ((.05, .40, .98, .98, .99, .99), 'other'),
            ((.05, .39, .74, .54, .74, .54), 'other'),
        ]
        for scores, expected in cases:
            with self.subTest(scores=scores), patch.object(self.hud, '_score_crop', side_effect=scores * 2):
                self.hud.reset()
                self.hud.update(self.compose(), self.pixel, 1., 1)
                self.assertEqual(self.hud.current(1.)[0], 'other')
                self.hud.update(self.compose(), self.pixel, 1.1, 2)
                self.assertEqual(self.hud.current(1.1)[0], expected)

    def test_weak_ring_and_side_slot_cannot_renew_forever(self):
        for side, ring in ((.1, .1), (.61, 0.)):
            with self.subTest(side=side):
                self.hud.reset()
                def feed(t, slot):
                    scores = [.05, .04, slot, .10, .08, .10]
                    with patch.object(self.hud, '_score_crop', side_effect=scores), \
                            patch('ww_mech.r2_burst_ratio', return_value=ring if slot == side else 0.):
                        self.hud.update(self.compose(), self.pixel, t, t)
                    return self.hud.snapshot(t)[0]

                self.assertEqual(feed(.9, .9), 'other')
                self.assertEqual(feed(1., .9), 'ground')
                limit = 1. + WEAK_CONTINUE_MAX_S
                for t in np.arange(1.25, limit + .01, .25):
                    self.assertEqual(feed(t, side), 'ground')
                for t in np.arange(limit + .25, limit + MECH_LOSS_CONFIRM_TTL + .5, .25):
                    mode = feed(t, side)
                    if t >= limit + MECH_HUD_TTL:
                        self.assertEqual(mode, 'other')
                self.assertFalse(self.hud.confirmed)
                self.assertEqual(self.hud.poll_events().count(('ww', 'mech_exit', 'off')), 1)

    def test_concurrent_update_snapshot_and_events(self):
        burst = self.compose(top=self.patches['top_mech'], l2=self.patches['l2_ground'],
                             r2=_make_burst_patch(True))
        normal = self.compose(top=self.patches['top_norm'])
        start = threading.Barrier(3)
        done = threading.Event()

        def producer():
            start.wait(5)
            try:
                for i in range(90):
                    self.hud.update(normal if i % 3 == 2 else burst, self.pixel, i / 100, i)
            finally:
                done.set()

        def reader():
            start.wait(5)
            while not done.wait(0.0001):
                mode, deadline = self.hud.snapshot(0)
                if mode == 'other':
                    self.assertEqual(deadline, 0.0)
                else:
                    self.assertIn(mode, ('ground', 'overclock'))
                    self.assertGreaterEqual(deadline, MECH_HUD_TTL)

        def drain():
            start.wait(5)
            result = []
            while not done.wait(0.0001):
                result.extend(self.hud.poll_events())
            return result + self.hud.poll_events()

        with ThreadPoolExecutor(max_workers=3) as pool:
            writer, observer, events = [pool.submit(fn) for fn in (producer, reader, drain)]
            writer.result(15)
            observer.result(15)
            self.assertEqual(events.result(15), [('ww', 'mech_enter', 'overclock'),
                             ('ww', 'mech_overclock', 'ready'), ('ww', 'mech_exit', 'off')] * 30)

    def test_r2_burst_ratio_bgr_sensitivity(self):
        self.assertEqual(r2_burst_ratio(np.zeros((0, 0, 3), np.uint8)), 0.0)
        # 紫光环（高 R/B，低 G，BGR 顺序）应大幅过阈。
        purple = _make_burst_patch(True)
        self.assertGreater(r2_burst_ratio(purple), R2_BURST_THRESHOLD)
        # 纯青/绿色高亮不应误判为紫红爆发环。
        cyan = np.full((48, 48, 3), (230, 220, 40), dtype=np.uint8)
        self.assertEqual(r2_burst_ratio(cyan), 0.0)


class MechTriggerEffectTests(unittest.TestCase):
    def test_all_modes_and_boundaries(self):
        self.assertEqual(mech_trigger_effects('other'), (None, None))
        self.assertEqual(mech_trigger_effects('ground', gain=0.0), (None, None))
        self.assertEqual(mech_trigger_effects('overclock', gain=-1.0), (None, None))

        # 地面态：R2 必须为 None，绝不阻拦短按切模式。
        gl, gr = mech_trigger_effects('ground')
        self.assertEqual(_unpack_zone_strengths(gl), list(GROUND_L2_ZONES))
        self.assertIsNone(gr)

        # 超频态：R2 前 5 段必为 0，后段渐进蓄力。
        ol, or_ = mech_trigger_effects('overclock')
        self.assertEqual(_unpack_zone_strengths(ol), list(GROUND_L2_ZONES))
        or_zones = _unpack_zone_strengths(or_)
        self.assertEqual(or_zones[:5], [0, 0, 0, 0, 0])
        self.assertEqual(or_zones, list(OVERCLOCK_R2_ZONES))

        # 飞行态：按 L2 与未按 L2 区别阻力。
        fl_idle, fr_idle = mech_trigger_effects('flight', pressed=(False, False))
        fl_hold, fr_hold = mech_trigger_effects('flight', pressed=(True, False))
        self.assertLess(max(_unpack_zone_strengths(fl_idle)), max(_unpack_zone_strengths(fl_hold)))
        self.assertEqual(len(fr_idle), 11)
        self.assertEqual(len(fr_hold), 11)

        # side_off 必须屏蔽对应侧并返回 None。
        self.assertEqual(mech_trigger_effects('overclock', side_off=(True, False))[0], None)
        self.assertEqual(mech_trigger_effects('overclock', side_off=(False, True))[1], None)

        # 极端放大增益仍严格裁剪在 0..8 合法范围内，且 overclock 前 5 段仍为 0。
        cl, cr = mech_trigger_effects('overclock', gain=10.0)
        self.assertTrue(all(0 <= v <= 8 for v in _unpack_zone_strengths(cl)))
        cr_zones = _unpack_zone_strengths(cr)
        self.assertEqual(cr_zones[:5], [0, 0, 0, 0, 0])
        self.assertTrue(all(0 <= v <= 8 for v in cr_zones))


class MechRealCorpusRegressionTests(unittest.TestCase):
    def test_dec28_combat_corpus(self):
        root = Path(__file__).resolve().parent.parent / 'PS5声音触感' / 'traces' / 'ww-shots'
        paths = sorted(root.glob('195*.png'))
        if not paths:
            self.skipTest('无本机指定实战截图')
        self.assertEqual(len(paths), 85)
        mech = MechHud()
        modes = []
        for i, p in enumerate(paths):
            with Image.open(p) as im:
                self.assertEqual(im.size, (1501, 830))
                arr = np.asarray(im.convert('RGB'))[..., ::-1]
            # 实机事件截图并非连续视频，按 10 FPS 逐帧回放，不重复首帧。
            now = 1. + i / 10
            mech.update(arr, lambda x, y: (x - 2221, y - 1220), now, i)
            modes.append(mech.current(now)[0])
            if i == 67:
                self.assertEqual(mech.state[0], 'ground')
                self.assertFalse(mech.confirmed)
        self.assertEqual(modes[:64], ['other'] * 64)
        self.assertEqual(modes[64:67], ['other'] * 3)
        self.assertEqual(modes[67:], ['other'] + ['ground'] * 10 + ['flight'] * 5 + ['ground'] * 2)
        self.assertEqual(mech.poll_events(), [('ww', 'mech_enter', 'ground'), ('ww', 'mech_flight', 'on')])

    @unittest.skipIf(os.environ.get('WW_MECH_CORPUS_195_ONLY') == '1', '本轮授权仅限 195*.png，不读取其他月份的旧截图')
    def test_optional_real_wgc_corpus(self):
        shots_dir = Path(__file__).resolve().parent.parent / 'PS5声音触感' / 'traces' / 'ww-shots'
        if not shots_dir.is_dir():
            self.skipTest('未找到本机实机 WGC 语料目录 ww-shots')

        nov_files = []
        dec_files = []
        for entry in sorted(os.scandir(shots_dir), key=lambda e: e.name):
            if not entry.name.endswith('.png'):
                continue
            date_str = datetime.date.fromtimestamp(entry.stat().st_mtime).isoformat()
            if date_str.startswith('2026-11'):
                nov_files.append(entry.path)
            elif date_str == '2026-12-27':
                dec_files.append(entry.path)

        if not nov_files or not dec_files:
            self.skipTest('实机语料缺少 2026-11 或 2026-12-27 分组')

        def pixel(x, y):
            return x - 2221, y - 1220

        mech = MechHud()
        bike = BikeHud()

        # Nov 2026 抽样 200 帧误报率为 0。
        step = max(1, len(nov_files) // 200)
        nov_fp = 0
        nov_checked = 0
        for idx, path in enumerate(nov_files[::step][:200]):
            arr = np.asarray(Image.open(path).convert('RGB'))
            if arr.shape[:2] != (830, 1501):
                continue
            bgr = np.ascontiguousarray(arr[..., ::-1])
            nov_checked += 1
            mech.update(bgr, pixel, 1.0 + idx, idx)
            if mech.current(1.0 + idx)[0] != 'other':
                nov_fp += 1
        self.assertGreater(nov_checked, 100)
        self.assertEqual(nov_fp, 0)

        # Dec 27 抽样检出地面态、飞行态与与 BikeHud 零冲突。
        mech.reset()
        modes_seen = set()
        bike_conflicts = 0
        for idx, path in enumerate(dec_files):
            arr = np.asarray(Image.open(path).convert('RGB'))
            if arr.shape[:2] != (830, 1501):
                continue
            bgr = np.ascontiguousarray(arr[..., ::-1])
            bike.reset()
            mech.update(bgr, pixel, 100.0 + idx, idx)
            bike.update(bgr, pixel, 100.0 + idx, idx)
            m_mode = mech.current(100.0 + idx)[0]
            b_mode = bike.current(100.0 + idx)[0]
            modes_seen.add(m_mode)
            if m_mode != 'other' and b_mode != 'other':
                bike_conflicts += 1
        self.assertIn('ground', modes_seen)
        self.assertIn('flight', modes_seen)
        self.assertEqual(bike_conflicts, 0)


if __name__ == '__main__':
    unittest.main()
