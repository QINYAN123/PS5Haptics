"""Machine-specific helpers for the release build.

* Intel USB audio offload ("适用于 USB 音频的英特尔® 智音技术"): on some laptops it takes over the
  DualSense USB audio and drops the voice-coil channels 3/4. The guard disables it while the app
  runs and enables it again when the app exits (one UAC prompt, one elevated helper process).
"""
import pathlib
import re
import subprocess
import sys
import time
import winreg

NOWIN = 0x08000000


def steam_libraries():
    roots = []
    for hive, key, val in ((winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam', 'SteamPath'),
                           (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath')):
        try:
            roots.append(pathlib.Path(winreg.QueryValueEx(winreg.OpenKey(hive, key), val)[0]))
        except OSError:
            pass
    libs = []
    for r in roots:
        libs.append(r)
        vdf = r / 'steamapps' / 'libraryfolders.vdf'
        if vdf.exists():
            for m in re.finditer(r'"path"\s+"([^"]+)"', vdf.read_text('utf8', 'replace')):
                libs.append(pathlib.Path(m.group(1).replace('\\\\', '\\')))
    for d in 'CDEFGHIJ':                                   # common manual library locations
        for sub in ('SteamLibrary', 'Steam', 'Program Files (x86)/Steam', 'Games/Steam'):
            libs.append(pathlib.Path(f'{d}:/') / sub)
    seen, out = set(), []
    for l in libs:
        k = str(l).lower()
        if k not in seen:
            seen.add(k); out.append(l)
    return out


# ---------------------------------------------------------------- Intel USB audio offload
def _ps(cmd):
    # Windows PowerShell normally writes the OEM code page even in Python UTF-8 mode.
    script = '[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); ' + cmd
    r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
                       capture_output=True, creationflags=NOWIN, timeout=30)
    if r.returncode:
        raise RuntimeError(r.stderr.decode('utf-8', errors='replace').strip() or f'PowerShell exit {r.returncode}')
    return r.stdout.decode('utf-8-sig').strip()


def intel_offload_devices():
    """[(instance_id, name, status)] of Intel 'Smart Sound Technology for USB Audio' devices."""
    out = _ps("Get-PnpDevice -PresentOnly | Where-Object { ($_.FriendlyName -match 'USB') -and "
              "($_.FriendlyName -match '音频|Audio') -and ($_.FriendlyName -match '英特尔|Intel') -and "
              "($_.FriendlyName -match '智音|Smart Sound') } | ForEach-Object { $_.InstanceId + '|' + $_.FriendlyName + '|' + $_.Status }")
    res = []
    for line in out.splitlines():
        parts = line.split('|')
        if len(parts) == 3:
            res.append(tuple(parts))
    return res


def _wait_process(app_pid):
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x00100000, False, int(app_pid))           # SYNCHRONIZE
    if h:
        k.WaitForSingleObject(h, 0xFFFFFFFF); k.CloseHandle(h)
    else:
        time.sleep(1)


def guard_offload_devices(app_pid, *, get_devices=None, run_cmd=None, wait_fn=None):
    """禁用英特尔 USB 音频卸载设备，等待目标进程退出后仅恢复实际禁用成功的设备。"""
    get_devices = get_devices or intel_offload_devices
    run_cmd = run_cmd or (lambda cmd: subprocess.run(cmd, creationflags=NOWIN, capture_output=True))
    wait_fn = wait_fn or _wait_process
    devs = [d for d in get_devices() if d[2].upper() == 'OK']
    disabled = []
    disable_failed = []
    enable_failed = []
    for iid, _n, _s in devs:
        try:
            r = run_cmd(['pnputil', '/disable-device', iid])
            rc = getattr(r, 'returncode', 1)
        except OSError:
            rc = -1
        if rc == 0:
            disabled.append(iid)
        else:
            disable_failed.append((iid, rc))
    wait_fn(app_pid)
    for iid in disabled:
        try:
            r = run_cmd(['pnputil', '/enable-device', iid])
            rc = getattr(r, 'returncode', 1)
        except OSError:
            rc = -1
        if rc != 0:
            enable_failed.append((iid, rc))
    return {'disabled': disabled, 'disable_failed': disable_failed, 'enable_failed': enable_failed}


def guard_offload(app_pid):
    """Run elevated: disable the offload devices, wait until the app exits, enable them again."""
    return guard_offload_devices(app_pid)


def start_guard(app_pid):
    """Start the elevated guard (UAC prompt). Returns True if launched."""
    import ctypes
    if getattr(sys, 'frozen', False):
        exe, args = sys.executable, f'--offload-guard {app_pid}'
    else:
        exe, args = sys.executable, f'"{pathlib.Path(__file__).with_name("ps5_haptics_app.py")}" --offload-guard {app_pid}'
    return ctypes.windll.shell32.ShellExecuteW(None, 'runas', exe, args, None, 0) > 32
