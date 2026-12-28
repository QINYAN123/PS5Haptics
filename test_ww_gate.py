"""检查物理扳机整次行程内的门控策略。"""
import unittest
from unittest.mock import Mock, patch

from ps5_haptics_app import Runner, DEFAULTS
from test_input_edges import pad_with_wire, report


class TriggerGate(unittest.TestCase):
    def test_half_press_both_initial_policies(self):
        # P1-1: 'unknown' 不再截断 click_gate，仅在明确骑乘 ('bike'/'boost'/'air') 时禁用。
        for first, expected in [('other', 0), ('unknown', 0), ('bike', 100)]:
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

    def test_mech_disables_bike_swap_and_gate(self):
        pad, sent = pad_with_wire()
        pad.gate['R'] = 170
        pad.bike_context = lambda: 'boost'
        pad.mech_context = lambda: 'ground'
        with patch('xds.time.perf_counter', side_effect=range(1, 30)):
            # R2 既不被摩托互换给 R1，也不被普通技能门控拦截。
            pad.forward(report(8, r2=100))
            self.assertEqual(sent[-1][8], 100)
            self.assertFalse(pad.bike_input.swapped)
            # 切回普通探索态，门控恢复。
            pad.forward(report())
            pad.mech_context = lambda: 'other'
            pad.bike_context = lambda: 'unknown'
            pad.forward(report(8, r2=100))
            self.assertEqual(sent[-1][8], 0)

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
