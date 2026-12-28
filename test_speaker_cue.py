"""speaker_cue.py 全面单元测试（提示音合成、施法台词窗口、ducking 与 ch3/ch4 通道绝对隔离）。"""
import math
import threading
import unittest
import numpy as np

from haptic_dsp import RATE, HOP
from speaker_safety import SpeakerSafety
from ds_audio import HapticOut
from speaker_cue import (
    CUE_PRESETS,
    SpeakerCueSynthesizer,
    SkillVoiceWindow,
    TargetedSpeakerMixer,
)


def _sine(freq_hz, n_samples, amp=0.35, rate=RATE, phase=0.0):
    t = np.arange(n_samples, dtype=np.float64) / rate
    return (amp * np.sin(2.0 * math.pi * freq_hz * t + phase)).astype(np.float32)


class _FakeDetector:
    """可控概率的假 VAD 检测器，用于验证零推理与门控状态机。"""

    def __init__(self, prob=0.0):
        self.prob = float(prob)
        self.calls = 0
        self.resets = 0

    def feed(self, mono):
        self.calls += 1
        return self.prob

    def reset(self):
        self.resets += 1


class _SeqDetector:
    """按 hop 序列返回概率的假 VAD 检测器。"""

    def __init__(self, probs):
        self._probs = list(probs)
        self._idx = 0
        self.calls = 0

    def feed(self, mono):
        self.calls += 1
        if self._idx < len(self._probs):
            val = float(self._probs[self._idx])
            self._idx += 1
            return val
        return float(self._probs[-1]) if self._probs else 0.0

    def reset(self):
        self._idx = 0


def _make_mock_haptic_out():
    """构造绕过真实 PortAudio/WASAPI 硬件的 HapticOut 实例，复用真实 SpeakerSafety 与混流代码。"""
    out = object.__new__(HapticOut)
    out.lock = threading.Lock()
    out.xruns = 0
    out.overruns = 0
    out.failure = None
    out.edge = False
    out.speaker_safety = SpeakerSafety(edge=False)
    out._use_ring = True
    out._buf = np.zeros((HapticOut.RING_CAPACITY, 4), np.float32)
    out._rpos = 0
    out._wpos = 0
    out._count = 0
    out._primed = False
    out._last_spk = 0.0
    out._last_grip = (0.0, 0.0)
    out._started_at = 0.0
    out._last_cb = 1e18
    out.stream = None
    return out


class TestSpeakerCueSynthesizer(unittest.TestCase):
    def test_all_presets_render_clean_finite_and_safe_peak(self):
        self.assertEqual(len(CUE_PRESETS), 14)
        synth = SpeakerCueSynthesizer()
        self.assertIsNone(synth.render(HOP))

        for name in CUE_PRESETS:
            synth.reset()
            self.assertTrue(synth.trigger(name, now=1.0), f'{name} 应成功触发')
            chunks = []
            for _ in range(120):  # 最长渲染 1.2 秒
                blk = synth.render(HOP)
                if blk is None:
                    break
                self.assertEqual(blk.dtype, np.float32)
                self.assertEqual(blk.shape, (HOP,))
                self.assertTrue(np.all(np.isfinite(blk)), f'{name} 包含非有限值')
                chunks.append(blk)
            self.assertGreater(len(chunks), 0, f'{name} 不应为空输出')
            self.assertFalse(synth.active, f'{name} 应在有限时间内收敛静音')
            self.assertIsNone(synth.render(HOP))

            full = np.concatenate(chunks)
            peak = float(np.max(np.abs(full)))
            self.assertGreater(peak, 0.10, f'{name} 音量过低')
            self.assertLessEqual(peak, 0.65, f'{name} 峰值超安全上限: {peak}')

            # 高通有效性验证：<150 Hz 能量占比应极低
            spec = np.abs(np.fft.rfft(full)) ** 2
            freqs = np.fft.rfftfreq(len(full), 1.0 / RATE)
            low_energy = float(np.sum(spec[freqs < 150.0]))
            total_energy = float(np.sum(spec)) + 1e-12
            self.assertLess(low_energy / total_energy, 0.01, f'{name} 低频泄漏过高')

    def test_new_presets_have_expected_envelopes_peaks_and_cooldowns(self):
        synth = SpeakerCueSynthesizer()
        expected = {'liberation_cast': (310, .58, .60),
                    'resonance_enhanced_ready': (230, .56, 1.2),
                    'resonance_enhanced_cast': (260, .58, .60),
                    'resonance_cast': (115, .48, .45),
                    'special_skill_ready': (230, .56, 1.2),
                    'special_skill_cast': (250, .58, .60),
                    'echo_cast': (165, .50, .60), 'forte_release': (210, .54, .60)}
        for name, (length_ms, peak, cooldown) in expected.items():
            with self.subTest(name=name):
                synth.reset()
                wave = synth._waveforms[name]
                self.assertEqual(len(wave), round(RATE * (length_ms + 2) / 1000))
                self.assertAlmostEqual(float(np.max(np.abs(wave))), peak, places=5)
                self.assertEqual(float(wave[0]), 0.)
                self.assertEqual(float(wave[-1]), 0.)
                self.assertTrue(synth.trigger(name, now=0.))
                self.assertFalse(synth.trigger(name, now=cooldown - .001))
                self.assertTrue(synth.trigger(name, now=cooldown))
        for name in CUE_PRESETS.keys() - expected.keys():
            self.assertTrue(.48 <= CUE_PRESETS[name]['target_peak'] <= .54)

    def test_unknown_cue_and_cooldown_dedup(self):
        synth = SpeakerCueSynthesizer(cooldown_s=1.2)
        self.assertFalse(synth.trigger('nonexistent_cue', now=0.0))

        results = [synth.trigger('liberation_ready', now=i * 0.05) for i in range(10)]
        self.assertEqual(results.count(True), 1, '冷却期内连续 10 次触发应只响 1 次')

        # 超过冷却时间后可再次触发
        self.assertTrue(synth.trigger('liberation_ready', now=1.25))

    def test_max_voices_cap_and_reset(self):
        synth = SpeakerCueSynthesizer(cooldown_s=0.0, max_voices=6)
        for i in range(6):
            self.assertTrue(synth.trigger('liberation_ready', now=i * 0.001))
        self.assertFalse(synth.trigger('liberation_ready', now=0.01), '超出并发上限应拒绝')
        self.assertTrue(synth.active)

        synth.reset()
        self.assertFalse(synth.active)
        self.assertIsNone(synth.render(HOP))

    def test_duck_parameter_halves_amplitude(self):
        s_full = SpeakerCueSynthesizer()
        s_duck = SpeakerCueSynthesizer()
        s_full.trigger('liberation_ready', now=0.0)
        s_duck.trigger('liberation_ready', now=0.0)
        b_full = s_full.render(HOP, duck=1.0)
        b_duck = s_duck.render(HOP, duck=0.5)
        self.assertIsNotNone(b_full)
        self.assertIsNotNone(b_duck)
        np.testing.assert_allclose(b_duck, b_full * 0.5, rtol=1e-5, atol=1e-6)


class TestSkillVoiceWindow(unittest.TestCase):
    def test_silent_and_zero_inference_when_window_closed(self):
        det = _FakeDetector(prob=0.95)
        win = SkillVoiceWindow(detector=det)
        vocal = _sine(1000.0, HOP, amp=0.5)
        noise = np.random.default_rng(7).normal(0.0, 0.2, HOP).astype(np.float32)

        for i in range(100):
            sig = vocal if i % 2 == 0 else noise
            self.assertIsNone(win.process(sig, sig, now=i * 0.01))
        self.assertEqual(det.calls, 0, '窗口关闭时绝对不能调用 VAD 推理')
        self.assertFalse(win.speaking)
        self.assertFalse(win.window_open)

    def test_invalid_cast_kind_rejected(self):
        det = _FakeDetector(prob=0.9)
        win = SkillVoiceWindow(detector=det)
        self.assertFalse(win.trigger_cast('walk', now=0.0))
        self.assertFalse(win.window_open)
        self.assertIsNone(win.process(_sine(1000.0, HOP), _sine(1000.0, HOP), now=0.01))
        self.assertEqual(det.calls, 0)

    def test_cast_opens_with_preroll_and_no_click_spike(self):
        det = _FakeDetector(prob=0.9)
        win = SkillVoiceWindow(detector=det)

        # 施法前 80 ms 先喂入一段 1.2 kHz 预卷台词开头
        for _ in range(8):
            pre = _sine(1200.0, HOP, amp=0.30)
            self.assertIsNone(win.process(pre, pre))

        self.assertTrue(win.trigger_cast('liberation'))
        outputs = []
        phase = 0.0
        for i in range(20):
            blk = _sine(1000.0, HOP, amp=0.30, phase=phase)
            phase += 2.0 * math.pi * 1000.0 * HOP / RATE
            out = win.process(blk, blk)
            if out is not None:
                outputs.append(out)
                self.assertEqual(out.dtype, np.float32)
                self.assertEqual(out.shape, (HOP,))
                self.assertTrue(np.all(np.isfinite(out)))

        self.assertGreater(len(outputs), 10, '施法后高置信人声应成功开门输出')
        self.assertTrue(win.speaking)
        first = outputs[0]
        # 4 ms 淡入确保首个采样接近 0，无开门爆音
        self.assertLess(abs(float(first[0])), 0.02, '开门首样本应经过淡入避免点击')
        # 预卷段内应已包含明显的 1.2 kHz 能量
        spec = np.abs(np.fft.rfft(np.concatenate(outputs[:6])))
        freqs = np.fft.rfftfreq(6 * HOP, 1.0 / RATE)
        e_1200 = float(np.sum(spec[(freqs >= 1100) & (freqs <= 1300)]))
        e_1000 = float(np.sum(spec[(freqs >= 900) & (freqs <= 1100)]))
        self.assertGreater(e_1200, e_1000 * 0.2, '输出应带回施法前的 80 ms 预卷音频')

    def test_window_deadlines_by_kind_and_no_inference_after_close(self):
        for name, duration in [('liberation', 2.2), ('echo', 1.5), ('forte', 1.8),
                               ('resonance_enhanced', 1.8), ('special_skill', 1.8)]:
            with self.subTest(kind=name):
                det = _FakeDetector(prob=0.)
                win = SkillVoiceWindow(detector=det)
                self.assertTrue(win.trigger_cast(name, now=1.))
                z = np.zeros(HOP)
                self.assertIsNone(win.process(z, z, now=1. + duration - .001))
                self.assertTrue(win.window_open)
                self.assertIsNone(win.process(z, z, now=1. + duration))
                self.assertFalse(win.window_open)
                self.assertEqual(det.calls, 1)
                win.process(z, z, now=2. + duration)
                self.assertEqual(det.calls, 1)

    def test_echo_sample_clock_and_combined_window_hard_cap(self):
        win = SkillVoiceWindow(detector=_FakeDetector())
        win.trigger_cast('echo', now=0.)
        z = np.zeros(HOP)
        for _ in range(149):
            win.process(z, z)
        self.assertTrue(win.window_open)
        win.process(z, z)
        self.assertFalse(win.window_open)
        win.trigger_cast('liberation', now=0.)
        win.trigger_cast('liberation', now=2.)
        win.process(z, z, now=3.599)
        self.assertTrue(win.window_open)
        win.process(z, z, now=3.6)
        self.assertFalse(win.window_open)

    def test_battle_voice_reaches_gate_after_two_hops(self):
        det = _FakeDetector(prob=.35)
        win = SkillVoiceWindow(detector=det)
        win.trigger_cast('resonance_enhanced', now=0.)
        sig = _sine(1100, HOP, amp=.20) + _sine(100, HOP, amp=.36)
        self.assertIsNone(win.process(sig, sig, now=.01))
        self.assertIsNotNone(win.process(sig, sig, now=.02))
        self.assertTrue(win.speaking)

    def test_low_frequency_explosion_veto(self):
        det = _FakeDetector(prob=0.75)  # 模拟误报高置信
        win = SkillVoiceWindow(detector=det)
        self.assertTrue(win.trigger_cast('forte'))

        outputs = []
        for _ in range(40):
            boom = _sine(80.0, HOP, amp=0.80)
            out = win.process(boom, boom)
            if out is not None:
                outputs.append(out)
        self.assertEqual(len(outputs), 0, '纯低频爆炸必须被低频否决拦截')
        self.assertFalse(win.speaking)

    def test_early_close_after_silence_and_reset(self):
        probs = [0.9] * 6 + [0.1] * 60
        det = _SeqDetector(probs)
        win = SkillVoiceWindow(detector=det)
        win.trigger_cast('liberation')

        # 前 6 hop 人声开门
        for _ in range(6):
            blk = _sine(1000.0, HOP, amp=0.3)
            win.process(blk, blk)
        self.assertTrue(win.window_open)

        # 后续持续静音（远低于 2.6 s），应在 hold + 350 ms 后提前收窗
        zeros = np.zeros(HOP, dtype=np.float32)
        for _ in range(55):
            win.process(zeros, zeros)
        self.assertFalse(win.window_open, '稳定静音 350 ms 后应提前收窗')
        self.assertIsNone(win.process(zeros, zeros))

        # reset() 立即清空
        win.trigger_cast('liberation')
        det2 = _FakeDetector(prob=0.95)
        win2 = SkillVoiceWindow(detector=det2)
        win2.trigger_cast('liberation')
        for _ in range(5):
            win2.process(_sine(1000.0, HOP, amp=0.3), _sine(1000.0, HOP, amp=0.3))
        self.assertTrue(win2.speaking)
        win2.reset()
        self.assertFalse(win2.window_open)
        self.assertFalse(win2.speaking)
        self.assertIsNone(win2.process(zeros, zeros))

    def test_real_silero_vad_smoke_rejects_tones_and_noise(self):
        win = SkillVoiceWindow()
        win.trigger_cast('liberation')
        rng = np.random.default_rng(42)
        signals = [
            _sine(100.0, HOP, amp=0.30),
            _sine(440.0, HOP, amp=0.30),
            rng.normal(0.0, 0.15, HOP).astype(np.float32),
        ]
        opened_count = 0
        for sig in signals:
            win.reset()
            win.trigger_cast('liberation')
            for _ in range(80):  # 0.8 s
                out = win.process(sig, sig)
                if out is not None:
                    opened_count += 1
        self.assertIsNone(win.vad_error, f'加载真实 Silero VAD 失败: {win.vad_error}')
        self.assertEqual(opened_count, 0, '纯音调 100 Hz / 440 Hz 与白噪声不应误开人声门')


class TestTargetedSpeakerMixerAndIsolation(unittest.TestCase):
    def test_cue_ducked_only_when_voice_active(self):
        # 对照组：仅播放提示音
        mix_solo = TargetedSpeakerMixer(detector=_FakeDetector(prob=0.0))
        mix_solo.trigger_cue('liberation_ready', now=0.0)
        zeros = np.zeros(HOP, dtype=np.float32)

        # 实验组：先触发施法并让台词门开启，再触发提示音
        mix_duck = TargetedSpeakerMixer(detector=_FakeDetector(prob=0.9))
        mix_duck.trigger_cast('liberation', now=0.0)
        vocal = _sine(1000.0, HOP, amp=0.25)
        for i in range(4):
            mix_duck.step(vocal, vocal, enable_chime=False, enable_voice=True, now=i * 0.01)
        self.assertTrue(mix_duck.voice.speaking)

        mix_duck.trigger_cue('liberation_ready', now=0.04)
        solo_cue = mix_solo.step(zeros, zeros, enable_chime=True, enable_voice=False, now=0.04)
        self.assertIsNotNone(solo_cue)

        # 独立对比仅开 enable_chime 时的提示音电平（此时 voice.speaking 仍为 True -> 应精确压低 0.72x）
        mix_cue_only = TargetedSpeakerMixer(detector=_FakeDetector(prob=0.9))
        mix_cue_only.voice._gate_open = True
        mix_cue_only.trigger_cue('liberation_ready', now=0.0)
        ducked_cue = mix_cue_only.cue.render(HOP, duck=mix_cue_only.DUCK_FACTOR)
        self.assertIsNotNone(ducked_cue)
        ratio = float(np.sqrt(np.mean(ducked_cue ** 2))) / float(np.sqrt(np.mean(solo_cue ** 2)))
        self.assertAlmostEqual(ratio, 0.72, places=3, msg='台词开启时提示音应压低约 2.85 dB (0.72x)')

        # 验证 TargetedSpeakerMixer.step 同步叠加台词 + 0.72x 提示音
        mix_both = TargetedSpeakerMixer(detector=_FakeDetector(prob=0.9))
        mix_both.trigger_cast('liberation', now=0.0)
        for i in range(4):
            mix_both.step(vocal, vocal, enable_chime=False, enable_voice=True, now=i * 0.01)
        mix_ref_voice = TargetedSpeakerMixer(detector=_FakeDetector(prob=0.9))
        mix_ref_voice.trigger_cast('liberation', now=0.0)
        for i in range(4):
            mix_ref_voice.step(vocal, vocal, enable_chime=False, enable_voice=True, now=i * 0.01)

        mix_both.trigger_cue('liberation_ready', now=0.04)
        combined = mix_both.step(vocal, vocal, enable_chime=True, enable_voice=True, now=0.04)
        voice_only = mix_ref_voice.step(vocal, vocal, enable_chime=False, enable_voice=True, now=0.04)
        diff = combined - voice_only
        np.testing.assert_allclose(diff, solo_cue * 0.72, rtol=1e-4, atol=1e-5)

    def test_liberation_cast_plays_at_full_level_before_speech(self):
        mix = TargetedSpeakerMixer(detector=_FakeDetector(prob=0.))
        solo = SpeakerCueSynthesizer()
        self.assertTrue(mix.trigger_cue('liberation_cast', now=0.))
        self.assertTrue(mix.trigger_cast('liberation', now=0.))
        solo.trigger('liberation_cast', now=0.)
        z = np.zeros(HOP)
        for i in range(20):
            y = mix.step(z, z, now=i * .01)
            np.testing.assert_array_equal(y, solo.render())
            self.assertFalse(mix.voice.speaking)
        mix = TargetedSpeakerMixer(detector=_FakeDetector(prob=.99))
        for name in ('liberation_cast', 'special_skill_ready', 'special_skill_cast', 'forte_release'):
            self.assertTrue(mix.trigger_cue(name, now=0.))
        self.assertTrue(mix.trigger_cast('liberation', now=0.))
        for i in range(16):
            v = _sine(1000, HOP, amp=.9)
            out = mix.step(v, v, now=i * .01)
            self.assertLessEqual(float(np.max(np.abs(out))), .850001)

    def test_ch3_ch4_grip_channels_bit_exact_isolation(self):
        mixer = TargetedSpeakerMixer(detector=_FakeDetector(prob=0.9))
        mixer.trigger_cast('liberation', now=0.0)
        mixer.trigger_cue('liberation_ready', now=0.0)

        out_active = _make_mock_haptic_out()
        out_silent = _make_mock_haptic_out()

        pulled_active = []
        pulled_silent = []
        rng = np.random.default_rng(123)
        saw_speaker_audio = False

        for i in range(16):
            grip_l = rng.uniform(-0.7, 0.7, HOP).astype(np.float32)
            grip_r = rng.uniform(-0.7, 0.7, HOP).astype(np.float32)
            vocal = _sine(1000.0, HOP, amp=0.35)
            spk = mixer.step(vocal, vocal, enable_chime=True, enable_voice=True, now=i * 0.01)
            if spk is not None and float(np.max(np.abs(spk))) > 0.05:
                saw_speaker_audio = True

            out_active.feed(grip_l, grip_r, speaker=spk)
            out_silent.feed(grip_l, grip_r, speaker=None)
            pulled_active.append(out_active._pull_frames(HOP))
            pulled_silent.append(out_silent._pull_frames(HOP))

        self.assertTrue(saw_speaker_audio, '测试输入应确实产生明显提示音+台词输出')
        frames_a = np.concatenate(pulled_active, axis=0)
        frames_b = np.concatenate(pulled_silent, axis=0)

        # ch1/ch2 必须有明显差异（实验组有声，对照组静音）
        self.assertGreater(float(np.max(np.abs(frames_a[:, :2]))), 0.1)
        self.assertEqual(float(np.max(np.abs(frames_b[:, :2]))), 0.0)
        # ch3/ch4 握把通道必须逐样本完全一致
        self.assertTrue(np.array_equal(frames_a[:, 2:4], frames_b[:, 2:4]),
                        '扬声器强输出绝不能污染 ch3/ch4 握把触感声道')


if __name__ == '__main__':
    unittest.main(verbosity=2)
