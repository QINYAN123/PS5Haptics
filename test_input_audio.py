import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

import ds_audio
import xds
from pad_input import ButtonMap


class SystemCheck(unittest.TestCase):
    def test_powershell_unicode(self):
        from sysfix import _ps
        self.assertEqual(_ps("Write-Output 'USB 音频设备'"), 'USB 音频设备')


class NativeReports(unittest.TestCase):
    @staticmethod
    def capture(rows):
        sent = []
        pad = xds.VirtualDualSense()
        pad.sock = SimpleNamespace(sendall=sent.append)
        # Backlogged USB reports can be delivered together by the HID reader.
        with patch('xds.time.perf_counter', return_value=1.0):
            for seq, buttons, misc, finger in rows:
                r = bytearray(64)
                r[0], r[7], r[8], r[9], r[10], r[33], r[37] = 1, seq, 8, buttons, misc, finger, 128
                pad.forward(ButtonMap({'square': 'circle'}).apply(bytes(r)))
        return [frame[3:] for frame in sent]

    def test_counter_does_not_bypass_throttling(self):
        sent = self.capture([(seq, 0, 0, 128) for seq in (254, 255, 0, 1)])
        self.assertEqual(len(sent), 1)

    def test_touch_edges_even_without_a_click(self):
        sent = self.capture([(0, 0, 0, finger) for finger in (128, 1, 129, 2, 130)])
        self.assertEqual([state[13] for state in sent], [0, 1, 0, 1, 0])

    def test_touch_click_and_held_shoulders(self):
        buttons = [(0, 0), (0, 2), (0, 0), (1, 0), (3, 0), (1, 0), (0, 0)]
        sent = self.capture([(i, b, m, 128) for i, (b, m) in enumerate(buttons)])
        self.assertEqual([(s[8], s[7] & 2) for s in sent], buttons)


class OutputRebind(unittest.TestCase):
    def pick(self, flags, previous):
        devs = [dict(hostApi=1, name=name, maxOutputChannels=4) for name in flags]
        p = SimpleNamespace(get_host_api_info_by_type=lambda _: {'index': 1},
                            get_device_count=lambda: len(devs), get_device_info_by_index=devs.__getitem__)
        with patch.object(ds_audio, '_dualsense_endpoint_flags', return_value=flags):
            dev = ds_audio.find_dualsense_output(p, previous)
            return dev and dev['name']

    def test_windows_renumbered_pad(self):
        self.assertEqual(self.pick({'15- DualSense': (False, False), '9- DualSense': (True, False)},
                                   '8- DualSense'), '15- DualSense')

    def test_previous_name_reused_by_virtual_pad(self):
        self.assertEqual(self.pick({'8- DualSense': (True, False), '15- DualSense': (False, False)},
                                   '8- DualSense'), '15- DualSense')
        self.assertIsNone(self.pick({'8- DualSense': (True, False)}, '8- DualSense'))

    def test_ambiguous_devices_or_wrong_model(self):
        self.assertIsNone(self.pick({'15- DualSense': (False, False), '16- DualSense': (False, False)},
                                    '8- DualSense'))
        self.assertIsNone(self.pick({'15- DualSense Edge': (False, True)}, '8- DualSense'))

    def test_wait_for_pnp_instead_of_treating_unknown_as_physical(self):
        unknown = {'9- DualSense': (None, False)}
        self.assertIsNone(self.pick(unknown, None))
        self.assertIsNone(self.pick(unknown, '9- DualSense'))
        unknown['15- DualSense'] = (False, False)
        self.assertEqual(self.pick(unknown, '9- DualSense'), '15- DualSense')

    def test_audio_poll_releases_com_reference(self):
        with patch('pad_speaker.render_endpoints', return_value=[]), \
                patch('comtypes.CoInitializeEx') as init, patch('comtypes.CoUninitialize') as done:
            ds_audio._dualsense_endpoint_flags()
            init.assert_called_once()
            done.assert_called_once()

    def test_controller_ancestry(self):
        classify = ds_audio._classify_audio_parent
        self.assertIsNone(classify([]))
        self.assertIsNone(classify(['USB\\VID_054C', 'USB\\ROOT_HUB30']))
        self.assertTrue(classify(['USB\\ROOT_HUB30', 'ROOT\\USB\\0000']))
        self.assertFalse(classify(['USB\\ROOT_HUB30', 'PCI\\VEN_8086', 'ROOT\\ACPI_HAL']))


class OutputContinuity(unittest.TestCase):
    def test_empty_buffer_fades_last_grip_sample(self):
        out = ds_audio.HapticOut.__new__(ds_audio.HapticOut)
        out.lock = threading.Lock()
        out._primed = True
        out.xruns = 0
        out._count = out._rpos = out._wpos = 0
        out._buf = np.zeros((out.RING_CAPACITY, 4), np.float32)
        out._last_spk = 0.0
        out._push_frames(np.tile(np.array([0., 0., .6, -.3], np.float32), (480, 1)))
        prev = out._pull_frames(480)
        gap = out._pull_frames(480)
        np.testing.assert_allclose(gap[0], prev[-1])
        self.assertFalse(gap[64:].any())
        self.assertFalse(out._pull_frames(480).any())


if __name__ == '__main__':
    unittest.main(verbosity=2)
