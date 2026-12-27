"""检查物理扳机整次行程内的门控策略。"""
import unittest
from unittest.mock import Mock, patch

from ps5_haptics_app import Runner, DEFAULTS
from test_input_edges import pad_with_wire, report


class TriggerGate(unittest.TestCase):
    def test_half_press_both_initial_policies(self):
        for first, expected in [('other', 0), ('unknown', 100)]:
            pad, sent = pad_with_wire(True)
            pad.gate['R'] = 170
            pad.bike_context = lambda: mode
            with patch('xds.time.perf_counter', side_effect=range(1, 30)):
                for mode in (first, 'unknown', 'other', 'unknown', 'boost', 'other'):
                    pad.forward(report(8, r2=100))
                self.assertEqual([p[8] for p in sent], [expected] * 6)
                self.assertFalse(any(row.repeated for row in pad.trace.snapshot()))
                pad.forward(report(8, r2=0))
                self.assertIn('R', pad._gate_pull)
                pad.forward(report())
                self.assertNotIn('R', pad._gate_pull)
                pad.forward(report(8, r2=100))
                self.assertEqual(sent[-1][8], 0)
                pad.forward(report(8, r2=170))
                self.assertEqual(sent[-1][8], 255)

    def test_disable_clears_new_gate_without_mid_pull_edge(self):
        pad, sent = pad_with_wire()
        pad.gate['R'] = 170
        pad.forward(report(8, r2=100))
        runner = Runner(dict(DEFAULTS), Mock())
        runner._retire_vision(None, pad, None)
        self.assertEqual(pad.gate, {'L': None, 'R': None})
        pad.forward(report(8, r2=100))
        self.assertEqual(sent[-1][8], 0)
        pad.forward(report())
        pad.forward(report(8, r2=100))
        self.assertEqual(sent[-1][8], 100)


if __name__ == '__main__':
    unittest.main()
