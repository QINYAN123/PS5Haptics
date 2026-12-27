"""模拟桌面窗口变化，不依赖正在运行的游戏。"""
from dataclasses import FrozenInstanceError, replace
import unittest

from ww_geometry import Rect
from ww_window import WindowInfo, WindowTracker, logical_to_physical


GAME = WindowInfo(12, 34, 'Win64/Client-Win64-Shipping.exe', 'UnrealWindow',
                  Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1080), foreground=True)


class WindowBinding(unittest.TestCase):
    def test_dialogs_and_unusable_windows(self):
        rows = [replace(GAME, class_name=n) for n in
                ('CAgreementDlg', 'CLoginDlg_P_11', 'CNativeLoginDlg', 'CefBrowserWindow',
                 'Chrome_RenderWidgetHostHWND', '#32770')]
        rows += [replace(GAME, **params) for params in
                 [dict(child=True), dict(valid=False), dict(visible=False), dict(minimized=True),
                  dict(hwnd=0), dict(exe_path='other.exe'), dict(client_rect=Rect(0, 0, 0, 720))]]
        self.assertFalse(WindowTracker(lambda: rows).poll().valid)

    def test_focus_generation_and_identity(self):
        rows = [replace(GAME, foreground=False), replace(GAME, pid=99, hwnd=101, foreground=False)]
        tracker = WindowTracker(lambda: rows)
        self.assertFalse(tracker.poll().valid)
        rows[0] = GAME
        first = tracker.poll()
        self.assertTrue(first.valid)
        self.assertIs(first, tracker.poll())
        with self.assertRaises(FrozenInstanceError):
            first.pid = 999
        rows[0] = replace(GAME, foreground=False)
        self.assertEqual(tracker.poll().generation, first.generation + 1)
        rows[1] = replace(rows[1], foreground=True)
        other = tracker.poll()
        self.assertEqual((other.pid, other.generation), (99, first.generation + 2))
        self.assertEqual(WindowTracker(lambda: rows, pid=34).poll().hwnd, 12)
        rows[1] = replace(rows[1], client_rect=Rect(1, 2, 1281, 722))
        self.assertEqual(tracker.poll().generation, other.generation + 1)
        rows[:] = [replace(rows[1], valid=False)]
        lost = tracker.poll()
        self.assertEqual((lost.valid, lost.hwnd, lost.generation), (False, 0, other.generation + 2))

    def test_negative_monitor_origin(self):
        monitor = Rect(-2560, -120, 0, 1320)
        box = logical_to_physical(Rect(20, 40, 1220, 760), monitor, 144)
        self.assertEqual(box, (-2530, -60, -730, 1020))


if __name__ == '__main__':
    unittest.main()
