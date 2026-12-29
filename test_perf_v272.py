"""视觉热路径、二进制帧流与独立微基准回归；不需要真机或游戏。"""
import ctypes
import socket
import struct
import timeit
import unittest
from collections import deque
from statistics import median
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

import ww_mech as mech
from viiper_host import viiper_host as vh
from ww_ocr import CDReader
from xds import EXPECTED_ASB_VERSION, VirtualDualSense


def _old_mask(crop):
    b, g, r = (crop[..., i].astype(np.float32) for i in range(3))
    mx = np.maximum(np.maximum(r, g), b)
    mn = np.minimum(np.minimum(r, g), b)
    diff = mx - mn
    sat = np.where(mx > 0.0, diff / np.maximum(mx, 1e-6), 0.0)
    hue = np.zeros_like(mx)
    nz = diff > 0.0
    mr, mg, mb = nz & (mx == r), nz & (mx == g), nz & (mx == b)
    hue[mr] = (60.0 * ((g[mr] - b[mr]) / diff[mr]) + 360.0) % 360.0
    hue[mg] = (60.0 * ((b[mg] - r[mg]) / diff[mg]) + 120.0) % 360.0
    hue[mb] = (60.0 * ((r[mb] - g[mb]) / diff[mb]) + 240.0) % 360.0
    return (mx >= 128.0) & (sat >= 0.40) & ((hue >= 260.0) | (hue <= 15.0))


def _old_white(bgra, floor=200):
    mn = np.minimum(np.minimum(bgra[..., 0], bgra[..., 1]), bgra[..., 2])
    top = np.percentile(mn, 99.7)
    if 120 <= top < floor and top - float(mn.mean()) >= 45:
        return mn >= top - 8
    return mn >= max(floor, min(244, top - 10))


def _old_score(hud, crop, key):
    if crop.ndim != 3 or not crop.size or crop.shape[2] < 3:
        return 0.
    image = Image.fromarray(crop[..., :3][..., ::-1]).convert('L')
    lo, hi = image.getextrema()
    return 0. if hi - lo < 24 else float(np.max(hud.templates[key] @ mech.hud_feature(image)))


def _bench(name, old, new, number):
    old(); new()
    before = median(timeit.repeat(old, number=number, repeat=5)) * 1e6 / number
    after = median(timeit.repeat(new, number=number, repeat=5)) * 1e6 / number
    print(f'{name}: {before:.2f} -> {after:.2f} us, {before / after:.2f}x')


class VisionPerfTests(unittest.TestCase):
    def test_r2_reference_per_pixel_and_thresholds(self):
        rng = np.random.default_rng(272)
        random_image = rng.integers(0, 256, (1000, 1000, 4), dtype=np.uint8)
        palette = np.array([[(190, 20, 150), (255, 0, 255), (16, 36, 224),
                             (140, 140, 140), (0, 255, 0), (255, 0, 0),
                             (0, 0, 127), (0, 0, 128), (150, 150, 250),
                             (0, 50, 200), (0, 51, 200), (210, 0, 70), (210, 0, 69)]], np.uint8)
        np.testing.assert_array_equal(mech._r2_burst_mask(palette)[0],
                                      [1, 1, 1, 0, 0, 0, 0, 1, 1, 1, 0, 1, 0])
        max_error = 0.
        for image in (random_image, random_image[::3, ::2, :3], palette):
            expected = _old_mask(image)
            np.testing.assert_array_equal(expected, mech._r2_burst_mask(image))
            max_error = max(max_error, abs(float(expected.mean()) - mech.r2_burst_ratio(image)))
        self.assertLess(max_error, 1e-4)
        self.assertEqual(mech.r2_burst_ratio(random_image[:0]), 0.)
        print(f'R2 1,000,000 随机像素逐个一致；最大比例差 {max_error:.8f}')
        crop = random_image[:150, :150]
        _bench('R2 150x150', lambda: float(np.mean(_old_mask(crop))),
               lambda: mech.r2_burst_ratio(crop), 25)

    def test_six_scores_reuse_three_features(self):
        hud = mech.MechHud()
        self.assertIsNone(hud.error)
        frame = np.random.default_rng(27).integers(0, 256, (720, 800, 4), dtype=np.uint8)
        pixel = lambda x, y: (x - 2950, y - 1390)
        crops = []
        for k in ('top', 'l2', 'r1'):
            x0, y0, x1, y1 = mech.MECH_BOXES[k]
            x0, y0 = pixel(x0, y0)
            x1, y1 = pixel(x1, y1)
            crops.append(frame[y0:y1, x0:x1])
        pairs = list(zip(crops, mech.TEMPLATE_KEYS[::2], mech.TEMPLATE_KEYS[1::2]))
        def reference():
            return [_old_score(hud, crop, key) for crop, k1, k2 in pairs for key in (k1, k2)]
        def optimized():
            return [score for crop, k1, k2 in pairs for score in hud._score_pair(crop, k1, k2)]
        err = float(np.max(np.abs(np.subtract(reference(), optimized()))))
        self.assertLess(err, 1e-4)
        for crop in (frame[:0], frame[::3, ::4, :3], np.full((40, 35, 4), 140, np.uint8)):
            ref = [_old_score(hud, crop, key) for key in mech.TEMPLATE_KEYS[:2]]
            np.testing.assert_allclose(hud._score_pair(crop, *mech.TEMPLATE_KEYS[:2]), ref, rtol=0, atol=1e-4)
        with patch.object(mech, '_extract_feature', wraps=mech._extract_feature) as extract:
            hud.update(frame, pixel, 1., frame_id=1)
        self.assertEqual(extract.call_count, 3)
        print(f'真实模板六项打分最大绝对差 {err:.8f}；每帧只提取 3 次特征')
        _bench('三块 HUD / 六项打分', reference, optimized, 15)

    def test_histogram_matches_percentile(self):
        rng = np.random.default_rng(272)
        images = [rng.integers(0, 256, (h, w, 4), dtype=np.uint8)
                  for h, w in ((1, 1), (1, 2), (7, 11), (32, 63), (150, 150))]
        for n in (334, 335, 999, 1000, 1001, 1002, 1667, 2001):
            for hi in (119, 120, 178, 199, 200, 201, 244, 255):
                mono = np.zeros((1, n), np.uint8)
                mono[0, -8:] = [hi - 10, hi - 9, hi - 8, hi - 7, hi - 1, hi, hi, hi]
                images.append(np.repeat(mono[..., None], 4, axis=-1))
        for floor in (125, 200, 244):
            for a in images:
                np.testing.assert_array_equal(CDReader.white_mask(a, floor), _old_white(a, floor))
            a = images[4][::2, ::3]
            np.testing.assert_array_equal(CDReader.white_mask(a, floor), _old_white(a, floor))
        _bench('OCR white_mask 32x63', lambda: _old_white(images[3]),
               lambda: CDReader.white_mask(images[3]), 150)


def _frame(kind, payload):
    return struct.pack('<cH', kind, len(payload)) + payload


class Wire:
    """按真实 recv 的上限返回；连续字节、网络分片、超时均可组合。"""
    def __init__(self, *parts):
        self.parts = deque(parts)
        self.calls = 0
        self.pos = 0

    def recv(self, n):
        self.calls += 1
        if not self.parts:
            return b''
        head = self.parts[0]
        if isinstance(head, BaseException):
            self.parts.popleft()
            raise head
        chunk = head[self.pos:self.pos + n]
        self.pos += len(chunk)
        if self.pos == len(head):
            self.parts.popleft()
            self.pos = 0
        return chunk


class WirePerfTests(unittest.TestCase):
    def test_client_fragments_timeout_coalescing_and_eof(self):
        hello = _frame(b'O', struct.pack('<I', EXPECTED_ASB_VERSION))
        packet = hello + _frame(b'L', b'\x02hello') + _frame(b'R', b'ab') + _frame(b'R', b'xyz')
        for parts in ([packet], [packet[i:i + 1] for i in range(len(packet))],
                      [packet[:1], socket.timeout(), packet[1:5], socket.timeout(), packet[5:]]):
            pad = VirtualDualSense()
            pad.sock = Wire(*parts)
            with patch.object(pad, '_on_raw') as raw:
                pad._read_loop()
            self.assertEqual([call.args[0] for call in raw.call_args_list], [b'ab', b'xyz'])
            self.assertEqual(list(pad.logs), [(2, 'hello')])
            self.assertEqual(pad.asb_version, EXPECTED_ASB_VERSION)
            self.assertEqual(pad.error, 'VIIPERHost 已退出')
            self.assertFalse(pad.ready.is_set())
        for partial in (b'O', b'O\x04', b'O\x04\0\x0d', b'L\x07\0\x02abc'):
            pad = VirtualDualSense()
            pad.sock = Wire(partial)
            pad._read_loop()
            self.assertEqual(pad.error, 'VIIPERHost 已退出')
            self.assertIsNone(pad.asb_version)
            self.assertFalse(pad.logs)

    def test_client_close_and_empty_frame(self):
        pad = VirtualDualSense()
        pad.sock = Wire(_frame(b'R', b'') + _frame(b'R', b'next'))
        def close_on_first(payload):
            self.assertEqual(payload, b'')
            pad._closing.set()
        with patch.object(pad, '_on_raw', side_effect=close_on_first) as raw:
            pad._read_loop()
        raw.assert_called_once()
        self.assertIsNone(pad.error)
        pad = VirtualDualSense()
        pad.sock = Wire(_frame(b'E', '测试错误'.encode('utf8')))
        pad._read_loop()
        self.assertEqual(pad.error, '测试错误')

    def test_host_fragments_timeout_empty_and_large(self):
        pairs = [(b'I', bytes(range(33))), (b'?', b''), (b'X', bytes(range(255)) * 257)]
        stream = b''.join(_frame(*i) for i in pairs)
        for chunks in ([stream], [stream[:1], socket.timeout(), stream[1:4], socket.timeout(), stream[4:]],
                       [stream[i:i + 1] for i in range(37)] + [stream[37:]]):
            frames = vh._recv_frames(Wire(*chunks))
            self.assertEqual([next(frames) for _ in pairs], pairs)
            with self.assertRaises(ConnectionError):
                next(frames)
        for partial in [b'I\x21', b'I\x21\0abc']:
            with self.assertRaises(ConnectionError):
                next(vh._recv_frames(Wire(partial)))

    def test_host_reuses_input_and_sends_raw_immediately(self):
        with patch.object(vh, 'find_dll', return_value='unused'), patch.object(vh.C, 'CDLL', return_value=Mock()):
            conn = Mock()
            host = vh.Host(conn)
        calls = []
        def record(dev, buffer, n):
            calls.append((ctypes.addressof(buffer), bytes(buffer[:n])))
            return True
        host.dll.SetDualSenseASBInputState.side_effect = record
        states = [bytes(range(33)), bytes(reversed(range(33)))]
        for state in states:
            host.set_input(state)
        self.assertEqual([data for _, data in calls], states)
        self.assertEqual(calls[0][0], calls[1][0])
        state = states[0]
        def copy_view():
            host._in_view[:] = state
        _bench('33B 输入复制', lambda: (ctypes.c_uint8 * 33).from_buffer_copy(state), copy_view, 10000)
        with self.assertRaises(ValueError):
            host.set_input(bytes(32))
        raw = (ctypes.c_uint8 * 3)(1, 2, 3)
        host._on_raw(0, raw, 3)
        conn.sendall.assert_called_once_with(_frame(b'R', b'\1\2\3'))

    def test_coalesced_recv_call_budget(self):
        count = 1000
        packet = _frame(b'R', bytes(33)) * count
        pad = VirtualDualSense()
        pad.sock = Wire(packet)
        with patch.object(pad, '_on_raw') as raw:
            pad._read_loop()
        self.assertEqual(raw.call_count, count)
        client_calls = pad.sock.calls
        wire = Wire(packet)
        frames = vh._recv_frames(wire)
        for _ in range(count):
            self.assertEqual(next(frames)[0], b'R')
        with self.assertRaises(ConnectionError):
            next(frames)
        self.assertLessEqual(client_calls, 8)
        self.assertLessEqual(wire.calls, 11)
        # 用相同的模拟套接字实际跑旧版按定长读取的策略，包括最终的 EOF。
        def old_calls(header_lengths):
            wire = Wire(packet)
            for _ in range(count):
                for n in (*header_lengths, 33):
                    self.assertEqual(len(wire.recv(n)), n)
            self.assertEqual(wire.recv(1), b'')
            return wire.calls
        print(f'1000 个粘包（含 EOF）recv 调用：客户端 {old_calls((3,))} -> {client_calls}，'
              f'宿主 {old_calls((1, 2))} -> {wire.calls}')


if __name__ == '__main__':
    unittest.main()
