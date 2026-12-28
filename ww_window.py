"""只读绑定鸣潮顶层游戏窗口。所有矩形统一使用虚拟桌面物理像素。"""
from collections.abc import Callable, Iterable
import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath

from ww_geometry import Rect

GAME_EXE = "client-win64-shipping.exe"
_EMPTY = Rect(0, 0, 0, 0)


@dataclass(frozen=True, slots=True)
class WindowSnapshot:
    """一次绑定的不可变结果。采集前后代数不同时应丢弃该帧。"""
    hwnd: int = 0
    pid: int = 0
    client_rect: Rect = _EMPTY
    monitor_rect: Rect = _EMPTY
    dpi: int = 96
    foreground: bool = False
    valid: bool = False
    generation: int = 0
    exe_path: str = ""


@dataclass(frozen=True, slots=True)
class WindowInfo:
    """枚举层数据，便于脱离真实桌面测试绑定策略。"""
    hwnd: int
    pid: int
    exe_path: str
    class_name: str
    client_rect: Rect
    monitor_rect: Rect
    dpi: int = 96
    foreground: bool = False
    valid: bool = True
    visible: bool = True
    minimized: bool = False
    child: bool = False


def logical_to_physical(rect: Rect, monitor: Rect, dpi: int) -> Rect:
    """将显示器内的 96 DPI 逻辑坐标转为物理桌面坐标，保留负屏幕原点。"""
    if dpi <= 0:
        raise ValueError("DPI 必须为正数")
    return Rect(*(round(v * dpi / 96) for v in rect)).offset(monitor.left, monitor.top)


def is_game_window(w: WindowInfo) -> bool:
    """仅允许 UnrealWindow，排除协议、登录、CEF、系统对话框和子窗口。"""
    if w.class_name in {"CAgreementDlg", "CNativeLoginDlg", "CefBrowserWindow",
                        "Chrome_RenderWidgetHostHWND", "#32770"} or w.class_name.startswith("CLoginDlg_P_"):
        return False
    return (w.hwnd > 0 and w.pid > 0 and w.valid and w.visible and not w.minimized and not w.child
            and w.class_name == "UnrealWindow" and PureWindowsPath(w.exe_path).name.lower() == GAME_EXE
            and w.client_rect.width > 0 and w.client_rect.height > 0 and w.dpi > 0
            and w.monitor_rect.width > 0 and w.monitor_rect.height > 0)


def _absolute_exe(path):
    exe = PureWindowsPath(path)
    if not exe.is_absolute() or '..' in exe.parts or exe.name.casefold() != GAME_EXE:
        return None
    return exe


def is_wuthering_waves_path(exe_path: str) -> bool:
    """核验完整安装路径，不以通用 UE 文件名或共享的 Paks 目录单独判定。"""
    exe = _absolute_exe(exe_path)
    if exe is None:
        return False
    parts = tuple(p.casefold() for p in exe.parts[:-1])
    if any(p in {'wuthering waves', 'wuthering waves game', 'wutheringwaves',
                 '鸣潮', '鸣潮游戏', 'mingchao', 'krgame'} for p in parts):
        return True
    if parts[-3:] != ('client', 'binaries', 'win64'):
        return False
    root = Path(exe.parents[3])
    return (any(p in {'kuro', 'kuro games', 'kurogame'} for p in parts)
            or (root / 'krsdk').is_dir() or (root / 'Wuthering Waves').is_dir())


def is_confirmed_ww_window(w: WindowInfo, extra_roots=()) -> bool:
    if not is_game_window(w):
        return False
    exe = _absolute_exe(w.exe_path)
    if exe is None:
        return False
    return (any(PureWindowsPath(root) in exe.parents for root in extra_roots)
            or is_wuthering_waves_path(w.exe_path))


class _MonitorInfo(C.Structure):
    _fields_ = [("size", W.DWORD), ("monitor", W.RECT), ("work", W.RECT), ("flags", W.DWORD)]


def enumerate_windows() -> list[WindowInfo]:
    """枚举可见顶层窗口。仅查询映像路径，线程 DPI 上下文退出时恢复。"""
    u, k = C.WinDLL("user32"), C.WinDLL("kernel32")
    enum_proc_t = C.WINFUNCTYPE(W.BOOL, W.HWND, W.LPARAM)
    u.SetThreadDpiAwarenessContext.argtypes = [W.HANDLE]
    u.SetThreadDpiAwarenessContext.restype = W.HANDLE
    u.IsWindow.argtypes = [W.HWND]
    u.IsWindow.restype = W.BOOL
    u.IsWindowVisible.argtypes = [W.HWND]
    u.IsWindowVisible.restype = W.BOOL
    u.IsIconic.argtypes = [W.HWND]
    u.IsIconic.restype = W.BOOL
    u.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, C.c_int]
    u.GetClassNameW.restype = C.c_int
    u.GetWindowLongW.argtypes = [W.HWND, C.c_int]
    u.GetWindowLongW.restype = W.LONG
    u.GetWindow.argtypes = [W.HWND, W.UINT]
    u.GetWindow.restype = W.HWND
    u.GetWindowThreadProcessId.argtypes = [W.HWND, C.POINTER(W.DWORD)]
    u.GetWindowThreadProcessId.restype = W.DWORD
    u.GetForegroundWindow.argtypes = []
    u.GetForegroundWindow.restype = W.HWND
    u.MonitorFromWindow.argtypes = [W.HWND, W.DWORD]
    u.MonitorFromWindow.restype = W.HANDLE
    u.GetMonitorInfoW.argtypes = [W.HANDLE, C.POINTER(_MonitorInfo)]
    u.GetMonitorInfoW.restype = W.BOOL
    u.GetClientRect.argtypes = [W.HWND, C.POINTER(W.RECT)]
    u.GetClientRect.restype = W.BOOL
    u.ClientToScreen.argtypes = [W.HWND, C.POINTER(W.POINT)]
    u.ClientToScreen.restype = W.BOOL
    u.GetDpiForWindow.argtypes = [W.HWND]
    u.GetDpiForWindow.restype = W.UINT
    u.EnumWindows.argtypes = [enum_proc_t, W.LPARAM]
    u.EnumWindows.restype = W.BOOL
    k.OpenProcess.argtypes = [W.DWORD, W.BOOL, W.DWORD]
    k.OpenProcess.restype = W.HANDLE
    k.QueryFullProcessImageNameW.argtypes = [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]
    k.QueryFullProcessImageNameW.restype = W.BOOL
    k.CloseHandle.argtypes = [W.HANDLE]
    k.CloseHandle.restype = W.BOOL
    rows: list[WindowInfo] = []
    previous = u.SetThreadDpiAwarenessContext(W.HANDLE(-4))
    if not previous:
        return rows

    @enum_proc_t
    def visit(handle: int, unused: int) -> bool:
        hwnd = W.HWND(handle)
        name = C.create_unicode_buffer(128)
        if (not u.IsWindow(hwnd) or not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd)
                or not u.GetClassNameW(hwnd, name, len(name)) or name.value != "UnrealWindow"
                or u.GetWindowLongW(hwnd, -16) & 0x40000000 or u.GetWindow(hwnd, 4)):
            return True
        pid = W.DWORD()
        u.GetWindowThreadProcessId(hwnd, C.byref(pid))
        proc = k.OpenProcess(0x1000, False, pid)
        if not proc:
            return True
        try:
            path = C.create_unicode_buffer(32768)
            length = W.DWORD(len(path))
            if not k.QueryFullProcessImageNameW(W.HANDLE(proc), 0, path, C.byref(length)):
                return True
        finally:
            k.CloseHandle(W.HANDLE(proc))
        rc, pt, mi = W.RECT(), W.POINT(), _MonitorInfo()
        mi.size = C.sizeof(mi)
        monitor = u.MonitorFromWindow(hwnd, 0)
        if (monitor and u.GetMonitorInfoW(W.HANDLE(monitor), C.byref(mi))
                and u.GetClientRect(hwnd, C.byref(rc)) and u.ClientToScreen(hwnd, C.byref(pt))):
            m = mi.monitor
            rows.append(WindowInfo(handle, pid.value, path.value, name.value,
                                   Rect(pt.x, pt.y, pt.x + rc.right, pt.y + rc.bottom),
                                   Rect(m.left, m.top, m.right, m.bottom), u.GetDpiForWindow(hwnd),
                                   u.GetForegroundWindow() == handle, bool(u.IsWindow(hwnd))))
        return True

    try:
        return rows if u.EnumWindows(visit, 0) else []
    finally:
        u.SetThreadDpiAwarenessContext(W.HANDLE(previous))


class WindowTracker:
    """优先绑定前台游戏，其次沿用有效绑定。多个后台实例没有依据时不猜测。"""

    def __init__(self, enumerate_fn: Callable[[], Iterable[WindowInfo]] = enumerate_windows,
                 pid: int | None = None, *, strict_identity: bool = False, extra_roots=()) -> None:
        self._strict_identity = strict_identity
        self._extra_roots = tuple(extra_roots)
        self._enumerate = enumerate_fn
        self._pid = pid
        self.snapshot = WindowSnapshot()

    def poll(self) -> WindowSnapshot:
        """每次可观察状态改变仅递增一次代数，失效时不携带旧 HWND。"""
        old = self.snapshot
        try:
            candidates = [w for w in self._enumerate() if (is_confirmed_ww_window(w, self._extra_roots)
                               if self._strict_identity else is_game_window(w))
                          and (self._pid is None or w.pid == self._pid)]
        except OSError:
            candidates = []
        chosen = next((w for w in candidates if w.foreground), None)
        if chosen is None:
            chosen = next((w for w in candidates if (w.hwnd, w.pid) == (old.hwnd, old.pid)), None)
        if chosen is None and len(candidates) == 1:
            chosen = candidates[0]
        current = WindowSnapshot(generation=old.generation)
        if chosen is not None:
            current = WindowSnapshot(chosen.hwnd, chosen.pid, chosen.client_rect, chosen.monitor_rect,
                                     chosen.dpi, chosen.foreground, True, old.generation, chosen.exe_path)
        if current != old:
            self.snapshot = replace(current, generation=old.generation + 1)
        return self.snapshot
