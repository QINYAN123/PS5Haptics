"""离线回放 HID 与宿主消息，不连接设备。"""
import struct
from time import perf_counter_ns
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from ds_hid import NEUTRAL_INPUT
from input_trace import InputTrace, LAYERS
from viiper_host.viiper_host import Host
import xds


def report(bits=0, seq=0, hat=8, r2=0):
    r = bytearray(NEUTRAL_INPUT)
    r[6:10] = bytes((r2, seq, hat, bits))
    return bytes(r)


def pad_with_wire(enabled=False):
    sent = []
    pad = xds.VirtualDualSense(input_edge_trace=enabled)
    pad.sock = SimpleNamespace(sendall=sent.append)
    return pad, sent


class InputEdges(unittest.TestCase):
    def test_fast_clicks_held_hat_and_trace_parity(self):
        outputs = []
        for enabled in (False, True):
            pad, sent = pad_with_wire(enabled)
            with patch('xds.time.perf_counter', return_value=1):
                for i, b in enumerate((0, 2, 2, 0, 2, 0)):
                    pad.forward(report(b, (254 + i) & 255, 6 if b else 8))
            outputs.append(sent)
            self.assertEqual([p[11] for p in sent], [0, 2, 0, 2, 0])
            self.assertTrue(all(len(p) == 36 and p[:3] == b'I\x21\x00' for p in sent))
            if not enabled:
                self.assertIsNone(pad.trace)
                continue
            rows = pad.trace.snapshot()
            self.assertEqual([r.layer for r in rows[:4]], list(LAYERS))
            self.assertEqual([r.asb_packet for r in rows if r.layer == 'asb_sent'], [p[3:] for p in sent])
            self.assertEqual([r.hid_seq for r in rows if r.layer == 'raw_hid'], [254, 255, 0, 1, 2, 3])
            for layer in LAYERS:
                group = [r for r in rows if r.layer == layer]
                self.assertEqual([r.rising for r in group if r.rising], [('Hat6', 'R1')] * 2)
                self.assertEqual([r.falling for r in group if r.falling], [('Hat6', 'R1')] * 2)
                self.assertFalse(any(r.repeated for r in group))
        self.assertEqual(*outputs)

    def test_raw_mapping_and_repeated_alarm(self):
        pad, _ = pad_with_wire(True)
        pad.forward(report(2), raw_report=report(1))
        rows = pad.trace.snapshot()
        self.assertEqual((rows[0].rising, rows[1].rising), (('L1',), ('R1',)))
        trace = InputTrace(8)
        for b in (8, 0, 8):
            trace.record('mapped', report(8, r2=100))
            trace.record('gated', report(b))
        self.assertEqual(trace.snapshot()[-1].repeated, ('R2',))
        self.assertIn('重复 1', trace.format_summary())
        trace.disconnect()
        for layer in LAYERS[:3]:
            trace.record(layer, report(15))
        self.assertEqual(len(trace.snapshot()), 8)
        self.assertFalse(trace.snapshot()[-1].repeated)
        self.assertEqual(len(trace.snapshot()[-1].rising), 4)

    def test_failed_send_and_swapped_retrigger(self):
        pad, _ = pad_with_wire(True)
        pad.bike_context = lambda: 'boost'
        for level in (0, 50, 20, 50):
            pad.forward(report(8 if level else 0, r2=level))
        self.assertEqual(pad.trace.snapshot()[-1].repeated, ('R1',))
        pad.sock.sendall = Mock(side_effect=OSError('断连'))
        with self.assertRaises(RuntimeError):
            pad.forward(report())
        self.assertEqual(pad.trace.snapshot()[-1].layer, 'gated')

    def test_host_and_client_strict_packet_size(self):
        host = Host.__new__(Host)
        host.dll, host.dev = Mock(), 1
        pad, sent = pad_with_wire()
        for n in (0, 32, 34):
            with patch.object(xds, 'asb_input', return_value=bytes(n)), self.assertRaises(ValueError):
                pad.forward(report())
            with self.assertRaises(ValueError):
                host.set_input(bytes(n))
        self.assertFalse(sent)
        host.dll.SetDualSenseASBInputState.assert_not_called()
        host.dll.SetDualSenseASBInputState.return_value = False
        with self.assertRaises(RuntimeError):
            host.set_input(bytes(33))

    def test_version_and_disconnect(self):
        for payload, valid in [(b'', False), (bytes(4), False), (struct.pack('<I', 13), True)]:
            pad, _ = pad_with_wire(True)
            parts = [struct.pack('<cH', b'O', len(payload)), payload, ConnectionError('断连')]
            with patch.object(pad, '_recv_exact', side_effect=parts):
                pad._read_loop()
            self.assertFalse(pad.ready.is_set())
            self.assertIn('断连' if valid else 'ASB', pad.error)
            if valid:
                self.assertEqual(pad.asb_version, 13)
            with self.assertRaises(RuntimeError):
                pad.forward(report())

    def test_disabled_hot_path(self):
        pad, _ = pad_with_wire()
        frames = [report(i % 2 * 2) for i in range(4000)]
        durations = []
        for frame in frames:
            start = perf_counter_ns()
            pad.forward(frame)
            durations.append(perf_counter_ns() - start)
        p99 = np.percentile(durations, 99) / 1e6
        print(f'PERF disabled forward P99 {p99:.4f} ms')
        self.assertLess(p99, 0.1)


if __name__ == '__main__':
    unittest.main()
