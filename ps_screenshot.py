"""Optional PS-button screenshot capture for DualSense / DualSense Edge controllers.

Supports four modes:
  - 系统截图: sends Win+PrintScreen (Windows DWM HDR-aware capture to Pictures\\Screenshots)
  - Game Bar: sends Win+Alt+PrintScreen (Xbox Game Bar capture to Videos\\Captures)
  - Steam (F12): sends F12 (Steam overlay screenshot)
  - 直接保存: grabs the foreground monitor via PIL.ImageGrab to Pictures\\Screenshots

In takeover / native passthrough / virtual Xbox modes, enabling this option strips the PS bit
(report byte 10, mask 0x01) from virtual pad input so pressing PS never opens Game Bar or Steam.
"""
import ctypes as C
from ctypes import wintypes as W
import os
import pathlib
import re
import threading
import time
import uuid

MODES = ('系统截图', 'Game Bar', 'Steam (F12)', '直接保存')
DEFAULT_MODE = '系统截图'
COOLDOWN_S = 0.6
PS_BYTE = 10
PS_BIT = 0x01

VK_LWIN = 0x5B
VK_LMENU = 0xA4
VK_SNAPSHOT = 0x2C
VK_F12 = 0x7B
INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
EXTENDED_VKS = {VK_LWIN, VK_SNAPSHOT}

FOLDERID_SCREENSHOTS = '{B7BEDE81-DF94-4682-A7D8-57A52620B86F}'
FOLDERID_PICTURES = '{33E28130-4E1E-4676-835A-98395C3BC3BB}'
FOLDERID_VIDEOS = '{18989B1D-99B5-455B-841C-AB7C74E4DDFC}'


class _GUID(C.Structure):
    _fields_ = [('Data1', W.DWORD), ('Data2', W.WORD), ('Data3', W.WORD), ('Data4', C.c_ubyte * 8)]


class _MOUSEINPUT(C.Structure):
    _fields_ = [('dx', W.LONG), ('dy', W.LONG), ('mouseData', W.DWORD),
                ('dwFlags', W.DWORD), ('time', W.DWORD), ('dwExtraInfo', C.c_size_t)]


class _KEYBDINPUT(C.Structure):
    _fields_ = [('wVk', W.WORD), ('wScan', W.WORD), ('dwFlags', W.DWORD),
                ('time', W.DWORD), ('dwExtraInfo', C.c_size_t)]


class _INPUT_U(C.Union):
    _fields_ = [('mi', _MOUSEINPUT), ('ki', _KEYBDINPUT)]


class _INPUT(C.Structure):
    _fields_ = [('type', W.DWORD), ('u', _INPUT_U)]


class _MONITORINFO(C.Structure):
    _fields_ = [('cbSize', W.DWORD), ('rcMonitor', W.RECT), ('rcWork', W.RECT), ('dwFlags', W.DWORD)]


def mask_ps_button(report):
    """Clear the PS guide bit (byte 10 bit 0) while leaving touchpad/mute and all other controls intact."""
    if len(report) > PS_BYTE and (report[PS_BYTE] & PS_BIT):
        out = bytearray(report)
        out[PS_BYTE] &= ~PS_BIT & 0xFF
        return bytes(out)
    return report


def _known_folder(guid_str):
    try:
        u = uuid.UUID(guid_str)
        g = _GUID(u.time_low, u.time_mid, u.time_hi_version, (C.c_ubyte * 8)(*u.bytes[8:]))
        ptr = C.c_wchar_p()
        hr = C.windll.shell32.SHGetKnownFolderPath(C.byref(g), 0, None, C.byref(ptr))
        if hr == 0 and ptr.value:
            val = ptr.value
            C.windll.ole32.CoTaskMemFree(ptr)
            return pathlib.Path(val)
    except Exception:
        pass
    return None


def screenshots_dir(mode=DEFAULT_MODE):
    """Resolve the Windows screenshot folder for the selected capture mode."""
    if mode == 'Game Bar':
        videos = _known_folder(FOLDERID_VIDEOS) or (pathlib.Path.home() / 'Videos')
        return videos / 'Captures'
    shots = _known_folder(FOLDERID_SCREENSHOTS)
    if shots is not None:
        return shots
    pics = _known_folder(FOLDERID_PICTURES) or (pathlib.Path.home() / 'Pictures')
    return pics / 'Screenshots'


def open_screenshots_dir(mode=DEFAULT_MODE):
    """Open the screenshot directory in Explorer (creating it if its parent exists)."""
    path = screenshots_dir(mode)
    if not path.exists() and path.parent.exists():
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    target = path if path.exists() else path.parent
    try:
        os.startfile(str(target))
    except OSError:
        pass
    return path


def _key_input(vk, key_up=False):
    u32 = C.windll.user32
    flags = (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0) | (KEYEVENTF_KEYUP if key_up else 0)
    scan = int(u32.MapVirtualKeyW(vk, 0))
    return _INPUT(INPUT_KEYBOARD, _INPUT_U(ki=_KEYBDINPUT(vk, scan, flags, 0, 0)))


def _send_inputs(items):
    if not items:
        return
    arr = (_INPUT * len(items))(*items)
    sent = C.windll.user32.SendInput(len(items), arr, C.sizeof(_INPUT))
    if sent == 0:
        raise OSError('SendInput blocked (foreground window may be elevated)')


def _send_combo(vks):
    if not vks:
        return
    mods, main = vks[:-1], vks[-1]
    if mods:
        _send_inputs([_key_input(vk, False) for vk in mods])
        time.sleep(0.025)
    _send_inputs([_key_input(main, False)])
    time.sleep(0.035)
    _send_inputs([_key_input(main, True)])
    if mods:
        time.sleep(0.02)
        _send_inputs([_key_input(vk, True) for vk in reversed(mods)])


def _foreground_monitor_bbox():
    try:
        u32 = C.windll.user32
        u32.GetForegroundWindow.restype = W.HWND
        u32.MonitorFromWindow.restype = W.HANDLE
        hwnd = u32.GetForegroundWindow()
        if not hwnd:
            return None
        mon = u32.MonitorFromWindow(W.HWND(hwnd), 2)   # MONITOR_DEFAULTTONEAREST
        if not mon:
            return None
        mi = _MONITORINFO()
        mi.cbSize = C.sizeof(mi)
        if not u32.GetMonitorInfoW(mon, C.byref(mi)):
            return None
        r = mi.rcMonitor
        if r.right > r.left and r.bottom > r.top:
            return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        pass
    return None


def _capture_direct(game=''):
    from PIL import ImageGrab
    bbox = _foreground_monitor_bbox()
    try:
        img = ImageGrab.grab(bbox=bbox, all_screens=True) if bbox else ImageGrab.grab()
    except Exception:
        img = ImageGrab.grab()
    out_dir = screenshots_dir('直接保存')
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = pathlib.PureWindowsPath(game).stem if game else 'PS5Haptics'
    stem = re.sub(r'[<>:"/\\|?*\s]+', '_', stem).strip('_') or 'PS5Haptics'
    stamp = time.strftime('%Y%m%d-%H%M%S')
    path = out_dir / f'{stem}-{stamp}.png'
    idx = 2
    while path.exists():
        path = out_dir / f'{stem}-{stamp}-{idx}.png'
        idx += 1
    img.save(str(path), 'PNG')
    return path


def take_screenshot(mode=DEFAULT_MODE, game=''):
    """Execute one screenshot according to `mode` and return a concise status message."""
    if mode == 'Game Bar':
        _send_combo((VK_LWIN, VK_LMENU, VK_SNAPSHOT))
        return '已触发 Game Bar 截图（Win+Alt+PrintScreen，保存至 视频\\捕获）'
    if mode == 'Steam (F12)':
        _send_combo((VK_F12,))
        return '已触发 Steam 截图（F12）'
    if mode == '直接保存':
        path = _capture_direct(game)
        return f'已保存截图：{path.name}（{path.parent}）'
    _send_combo((VK_LWIN, VK_SNAPSHOT))
    return '已触发系统截图（Win+PrintScreen，保存至 图片\\屏幕截图）'


class PSScreenshot:
    """Edge-triggered PS button detector with startup hold-suppression and debounce cooldown."""

    def __init__(self, log=lambda _m: None, on_trigger=None, cooldown=COOLDOWN_S, runner=None):
        self.log = log
        self.on_trigger = on_trigger
        self.cooldown = float(cooldown)
        self._runner = runner or take_screenshot
        self._prev = None
        self._last = 0.0
        self._busy = False
        self._lock = threading.Lock()

    def reset(self):
        with self._lock:
            self._prev = None

    def _run(self, mode, game):
        try:
            msg = self._runner(mode, game)
            if msg:
                self.log('PS 键截图：' + str(msg))
        except Exception as exc:
            self.log('PS 键截图失败：' + str(exc))
        finally:
            with self._lock:
                self._busy = False

    def observe(self, report, mode=DEFAULT_MODE, game=''):
        if len(report) <= PS_BYTE:
            return False
        pressed = bool(report[PS_BYTE] & PS_BIT)
        now = time.monotonic()
        with self._lock:
            prev = self._prev
            self._prev = pressed
            if prev is None or not pressed or prev:
                return False
            if self._busy or (self._last and now - self._last < self.cooldown):
                return False
            self._last = now
            self._busy = True
        if self.on_trigger is not None:
            try:
                self.on_trigger()
            except Exception:
                pass
        threading.Thread(target=self._run, args=(mode, game), daemon=True).start()
        return True
