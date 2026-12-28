"""离线校验《鸣潮》技能视觉模型，既可单独运行，也可由 unittest 发现。"""
import unittest
import numpy as np

from ww_skill_visual import crop_icon, gamepad_models, gamepad_score, observe


class TestSkillVisual(unittest.TestCase):
    def setUp(self):
        self.image = np.zeros((96, 96, 4), np.uint8)
        self.image[32:56, 40:53, :3] = 245

    def test_bundled_gamepad_models(self):
        self.assertEqual(set(gamepad_models()), {'echo', 'liberation'})
        for skill in ('echo', 'liberation'):
            score = gamepad_score(self.image, 48, 48, 32, skill)
            self.assertIsNotNone(score)
            self.assertTrue(np.isfinite(score) and 0 <= score <= 1)

    def test_cooldown_and_missing_context_veto_visual_evidence(self):
        crop = crop_icon(self.image, 48, 48, 32)
        model = gamepad_models()['liberation']
        self.assertEqual(observe(crop, context=False, cooldown=False, model=model).status, 'unknown')
        self.assertEqual(observe(crop, context=True, cooldown=True, model=model).status, 'cooldown')
        result = observe(crop, context=True, cooldown=False, model=model)
        self.assertEqual(result.status, 'visual_only')
        self.assertAlmostEqual(result.score, gamepad_score(self.image, 48, 48, 32, 'liberation'))

    def test_partial_icon_and_unknown_skill_do_not_arm(self):
        self.assertIsNone(gamepad_score(self.image, 3, 48, 32, 'echo'))
        self.assertIsNone(gamepad_score(self.image, 48, 48, 32, 'unknown'))


if __name__ == '__main__':
    unittest.main()
