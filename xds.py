"""Virtual DualSense (with USB audio) - client side.

The virtual pad itself is created by VIIPERHost (viiper_host/, GPL-3.0), a separate process that
owns libVIIPER + usbip-win2. This module never loads libVIIPER: it starts VIIPERHost and talks to
it over a local TCP socket (see viiper_host.py for the protocol), so PS5声音触感 stays an
independent program under its own license.

Feedback frames forwarded by the host: [type u8][len u16][payload]
  type 1 HID output (30 B): enable1, enable2, rumbleRight, rumbleLeft, enable3,
         rightTrigger[11], leftTrigger[11], lightbar r g b
  type 2 audio energy (16 B)   type 3 haptic waveform (64 B): seq u32, 8x(L i16, R i16) at 1 kHz
"""
import collections
import os
import pathlib
import socket
import struct
import subprocess
import sys
import threading
import time
import numpy as np

from usbip_vhci import VHCI_DESCRIPTION, VHCI_ERROR, Vhci
from ww_bike import BikeInput
from input_trace import InputTrace

EXPECTED_ASB_VERSION = 13

ROOT = pathlib.Path(sys.executable).resolve().parent if getattr(sys, 'frozen', False) else pathlib.Path(__file__).resolve().parent


HAT_TO_DPAD = {0: 1, 1: 1 | 8, 2: 8, 3: 2 | 8, 4: 2, 5: 2 | 4, 6: 4, 7: 1 | 4}


def asb_input(r, waveform=True):
    """Real DualSense USB input report (64 B, id first) -> ApexSenseBridge 33-byte state."""
    b = bytearray(33)
    b[0:6] = bytes(r[1:7])                       # LX LY RX RY (raw, 128 = centre), L2, R2
    b[6] = HAT_TO_DPAD.get(r[8] & 0x0F, 0)
    legacy = (r[8] & 0xF0) | (r[9] << 8)
    legacy |= (0x0001 if r[10] & 0x01 else 0) | (0x0002 if r[10] & 0x02 else 0) | (0x0004 if r[10] & 0x04 else 0)
    struct.pack_into('<H', b, 7, legacy)
    for k, (xo, ao) in enumerate(((9, 13), (14, 18))):
        p = r[33 + 4 * k: 37 + 4 * k]
        x = p[1] | ((p[2] & 0x0F) << 8); y = (p[2] >> 4) | (p[3] << 4)
        struct.pack_into('<HH', b, xo, x, y); b[ao] = 0 if p[0] & 0x80 else 1
    b[19:31] = bytes(r[16:28])                   # gyro xyz, accel xyz (int16 LE)
    b[32] = 0x80 if waveform else 0
    return bytes(b)


class WaveBuffer:
    """1 kHz haptic waveform frames -> 48 kHz blocks with a small jitter buffer."""

    def __init__(self, target=24, maxlen=200):
        self.q = collections.deque(maxlen=maxlen); self.lock = threading.Lock()
        self.target = target; self.primed = False; self.last = (0.0, 0.0); self.frac = 0.0

    def push(self, left, right):
        with self.lock:
            for l, r in zip(left, right):
                self.q.append((l / 32768.0, r / 32768.0))

    def pull(self, n48):
        """Return (left, right) float32 arrays of n48 samples."""
        need = n48 / 48.0
        with self.lock:
            if not self.primed:
                if len(self.q) < self.target // 2:
                    return np.zeros(n48, np.float32), np.zeros(n48, np.float32)
                self.primed = True
            if len(self.q) > self.target * 3:               # drift / burst: drop to target latency
                for _ in range(len(self.q) - self.target):
                    self.q.popleft()
            k = int(self.frac + need)
            pts = [self.last]
            for _ in range(k):
                if self.q:
                    pts.append(self.q.popleft())
                else:                                       # underrun: decay to zero
                    pts.append((pts[-1][0] * 0.5, pts[-1][1] * 0.5)); self.primed = len(self.q) > 0
            self.frac = self.frac + need - k
        self.last = pts[-1]
        arr = np.array(pts, np.float32)
        if len(arr) < 2:
            return np.full(n48, arr[0, 0], np.float32), np.full(n48, arr[0, 1], np.float32)
        xs = np.linspace(0, len(arr) - 1, n48)
        return (np.interp(xs, np.arange(len(arr)), arr[:, 0]).astype(np.float32),
                np.interp(xs, np.arange(len(arr)), arr[:, 1]).astype(np.float32))


USBIP_HELP = ('usbip-win2 驱动没就绪：刚装完驱动请先重启电脑；缺少驱动时可到「系统」页点「一键安装依赖」。'
              '急着玩可以先把连接方式换成「接管」或「虚拟 Xbox」')
VHCI_HELP = VHCI_DESCRIPTION + '，虚拟 PS5 手柄无法启动。请点「修复 VHCI」，完成后重新启动原生透传。'


def startup_error(err, logs=()):
    details = '\n'.join((err, *logs))
    if any(marker.casefold() in details.casefold() for marker in VHCI_ERROR):
        return VHCI_HELP
    if 'usbip' in err.lower():
        return USBIP_HELP + '（详细：' + err[:240] + '）'
    return err


def host_command():
    """VIIPERHost.exe next to the app (bin/), or the script when running from source."""
    for d in (ROOT / 'bin', ROOT):
        if (d / 'VIIPERHost.exe').exists():
            return [str(d / 'VIIPERHost.exe')]
    return [sys.executable, str(pathlib.Path(__file__).resolve().parent / 'viiper_host' / 'viiper_host.py')]


def _kill_process_tree(pid):
    try:
        subprocess.run(['taskkill', '/F', '/T', '/PID', str(int(pid))],
                       capture_output=True, creationflags=0x08000000, timeout=5)
    except Exception:
        pass


def _cleanup_orphan_hosts(log):
    # 只认本目录启动、且命令行记录的父进程确已不存在的宿主。
    try:
        import psutil
    except ImportError:
        return False
    exe = pathlib.Path(host_command()[0])
    if exe.name.lower() != 'viiperhost.exe':
        return False
    cleaned = False
    failed = False
    try:
        for proc in psutil.process_iter(['name']):
            try:
                if (proc.info['name'] or '').lower() != 'viiperhost.exe' or pathlib.Path(proc.exe()) != exe:
                    continue
                args = proc.cmdline()
                parent = proc.ppid()
                if parent > 0 and len(args) == 2 and args[1] == str(parent) and not psutil.pid_exists(parent):
                    # PyInstaller onefile leaves a bootloader and its worker.
                    # Never extend orphan cleanup to unrelated descendants.
                    children = []
                    for child in proc.children():
                        try:
                            if pathlib.Path(child.exe()) == exe:
                                children.append(child)
                        except psutil.NoSuchProcess:
                            pass
                    for target in [*children, proc]:
                        try:
                            target.kill()
                            target.wait(timeout=2)
                        except psutil.NoSuchProcess:
                            pass
                        except (psutil.Error, OSError):
                            failed = True
                    cleaned = True
            except (psutil.Error, OSError):
                continue
    except (psutil.Error, OSError):
        pass
    if failed:
        log('未能确认残留的虚拟手柄宿主程序已全部退出。')
        return False
    if cleaned:
        log('已清理失去父进程的虚拟手柄宿主程序。')
        time.sleep(0.35)
    return cleaned


class HostStartupCancelled(RuntimeError):
    pass


class VirtualDualSense:
    def __init__(self, log=print, input_edge_trace=False):
        self.trace = InputTrace() if input_edge_trace else None
        self.asb_version = None
        self.log = log
        self.proc = None; self.sock = None; self.send_lock = threading.Lock(); self.reader = None
        self.lock = threading.Lock()
        self.right_effect = None; self.left_effect = None; self.trigger_seq = 0
        self.feedback_gen = 0
        self._trig_stamp = {'L': (0, 0.0), 'R': (0, 0.0)}
        self._motor_stamp = (0, 0.0)
        self.rumble = (0, 0); self.compat_rumble = False; self.color = None
        self.native_light_until = 0.
        self.last_virtual_at = self.last_wave_at = 0.
        self.wave = WaveBuffer(); self.frames = collections.Counter(); self.logs = collections.deque(maxlen=50)
        # the game's OWN controller-speaker channels (front L/R of the pad's audio): VIIPER measures their
        # peak before decimating the haptic channels. Games with native pad-speaker support (e.g. 影之刃零)
        # send their authored speaker sounds there.
        self.spk_peak = 0; self.spk_frames = 0
        self.gate = {'L': None, 'R': None}; self._gate_down = {'L': False, 'R': False}
        self._gate_fired = {'L': False, 'R': False}
        self._gate_pull = {}
        self.trigger_input = (0.0, 0.0)
        self.trigger_press_times = (None, None)
        self.bike_input = BikeInput()
        self.bike_context = None
        self.mech_context = None
        self.ready = threading.Event(); self.error = None
        self._startup = threading.Event()
        self._closing = threading.Event()
        self._recv_buf = bytearray()
        self._recv_pos = 0
        self._recv_first = True

    def _fail(self, message):
        with self.lock:
            if not self._closing.is_set() and self.error is None:
                self.error = message
                self.ready.clear()
                self._startup.set()

    def check_health(self):
        if self.error:
            raise RuntimeError('虚拟 PS5 手柄宿主程序（VIIPERHost）连接中断：' + self.error)

    def _on_raw(self, data):
        try:
            t = data[0]; n = data[1] | (data[2] << 8); p = data[3:3 + n]
            self.frames[t] += 1
            if t == 1 and len(p) >= 30:
                e1, e2 = p[0], p[1]
                now_ts = time.monotonic()
                with self.lock:
                    if e1 & 0x0f or p[4] & 0x04 or e2 & 0x04:
                        self.last_virtual_at = now_ts
                    if e1 & 0x04:
                        self.right_effect = bytes(p[5:16]); self.trigger_seq += 1
                        self._trig_stamp['R'] = (self._trig_stamp['R'][0] + 1, now_ts)
                    if e1 & 0x08:
                        self.left_effect = bytes(p[16:27]); self.trigger_seq += 1
                        self._trig_stamp['L'] = (self._trig_stamp['L'][0] + 1, now_ts)
                    compatible = bool(e1 & 0x01 or p[4] & 0x04)
                    if compatible or e1 & 0x02:
                        self.compat_rumble = compatible
                        self.rumble = (p[3], p[2]) if compatible else (0, 0)
                        self._motor_stamp = (self._motor_stamp[0] + 1, now_ts)
                    if e2 & 0x04:
                        self.color = (p[27], p[28], p[29])
                        self.native_light_until = now_ts + 1.
            elif t == 3 and len(p) >= 36:
                vals = struct.unpack_from('<16h', p, 4)
                # 以非静音包的收包时间为准，避免切窗后缓冲区残留被当作新反馈。
                if any(vals):
                    self.last_wave_at = time.monotonic()
                self.wave.push(vals[0::2], vals[1::2])
                if len(p) >= 40:
                    pk = max(struct.unpack_from('<2H', p, 36))
                    if pk:
                        self.last_virtual_at = time.monotonic()
                    if pk > self.spk_peak: self.spk_peak = pk
                    if pk > 300: self.spk_frames += 1          # ~-40 dBFS: the game is really using the pad speaker
        except Exception:
            pass

    def _recv_exact(self, n):
        if self._closing.is_set():
            raise ConnectionError('连接已关闭')
        buf, pos = self._recv_buf, self._recv_pos
        if len(buf) - pos < n:
            # 仅在需要读套接字时压实，粘包直接走游标，不逐帧搬移尾部。
            if pos:
                del buf[:pos]
                self._recv_pos = pos = 0
            while len(buf) < n:
                if self._closing.is_set():
                    raise ConnectionError('连接已关闭')
                sock = self.sock
                if sock is None:
                    raise ConnectionError('连接已关闭')
                try:
                    # 保持握手首包只取三字节；运行期一次取走已到达的数据，不等凑满。
                    chunk = sock.recv(3 if self._recv_first else 8192)
                except socket.timeout:
                    continue
                if not chunk:
                    raise ConnectionError('VIIPERHost 已退出')
                self._recv_first = False
                buf.extend(chunk)
        end = self._recv_pos = pos + n
        return bytes(memoryview(buf)[pos:end])

    def _read_loop(self):
        try:
            while True:
                kind, n = struct.unpack('<cH', self._recv_exact(3))
                payload = self._recv_exact(n) if n else b''
                if kind == b'R':
                    self._on_raw(payload)
                elif kind == b'L':
                    self.logs.append((payload[0] if payload else 0, payload[1:].decode('utf8', 'replace')))
                elif kind == b'O':
                    if len(payload) != 4:
                        raise ValueError('ASB 握手版本长度无效')
                    self.asb_version, = struct.unpack('<I', payload)
                    if not self.asb_version:
                        raise ValueError('ASB 版本无效')
                    if self.asb_version != EXPECTED_ASB_VERSION:
                        self.log(f'ASB 版本 {self.asb_version} 未验证，已测试版本 {EXPECTED_ASB_VERSION}')
                    with self.lock:
                        if self._closing.is_set() or self.error:
                            return
                        self.ready.set()
                        self._startup.set()
                elif kind == b'E':
                    self._fail(payload.decode('utf8', 'replace') or '宿主程序返回错误')
                    return
        except Exception as exc:
            self._fail(str(exc) or '接收失败')

    def _check_cancel(self, cancel):
        if self._closing.is_set() or (cancel is not None and cancel.is_set()):
            raise HostStartupCancelled('VIIPERHost 启动已取消')

    def _wait_startup(self, event, cancel, timeout):
        deadline = time.monotonic() + timeout
        while True:
            self._check_cancel(cancel)
            if event.is_set():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            event.wait(min(0.05, remaining))

    def open(self, cancel=None, port_timeout=15):
        self._check_cancel(cancel)
        try:
            interfaces = Vhci().interfaces()
        except (OSError, RuntimeError) as exc:
            self.log(f'无法预检 VHCI 接口，将由虚拟手柄宿主程序检查：{exc}')
        else:
            if len(interfaces) > 1:
                self.log(f'usbip-win2 VHCI 接口数量：{len(interfaces)}')
                raise RuntimeError(VHCI_HELP)

        env = dict(os.environ)
        try:                                       # usbip-win2 installed somewhere else: let VIIPER's fallback find usbip.exe
            import deps
            exe = deps.usbip_exe()
            if exe is not None:
                env['PATH'] = str(exe.parent) + os.pathsep + env.get('PATH', '')
        except Exception:
            pass
        cmd = host_command()
        if pathlib.Path(cmd[0]).name.lower() == 'viiperhost.exe':
            _cleanup_orphan_hosts(self.log)
        self._check_cancel(cancel)
        self.proc = subprocess.Popen(cmd + [str(os.getpid())], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     stdin=subprocess.DEVNULL, creationflags=0x08000000, cwd=str(ROOT), env=env)
        try:
            self._connect(self.proc.stdout, cancel, port_timeout)
        except Exception:
            self.close(abort=True)
            raise

    def _connect(self, stdout, cancel, port_timeout):
        received = threading.Event()
        line = []

        def read_port():
            try:
                line.extend(stdout.readline(128).decode('ascii', 'replace').split())
            except (OSError, ValueError):
                pass
            finally:
                received.set()

        # Killing this host closes the pipe even if it never wrote a newline.
        threading.Thread(target=read_port, name='VIIPERHost-port', daemon=True).start()
        if not self._wait_startup(received, cancel, port_timeout):
            raise RuntimeError('VIIPERHost 启动超时，未收到 PORT')
        if len(line) != 2 or line[0] != 'PORT' or not line[1].isdigit() or not 0 < int(line[1]) <= 65535:
            raise RuntimeError('虚拟 PS5 手柄宿主程序（VIIPERHost）没有启动')
        self.sock = socket.create_connection(('127.0.0.1', int(line[1])), timeout=1)
        self.sock.settimeout(0.25); self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.reader = threading.Thread(target=self._read_loop, daemon=True); self.reader.start()
        if not self._wait_startup(self._startup, cancel, 15) or not self.ready.is_set() or self.error:
            err = self.error or '虚拟 PS5 手柄创建超时'
            logs = [line for _, line in self.logs]
            message = startup_error(err, logs)
            if message == VHCI_HELP:
                self.log(f'虚拟 PS5 手柄启动失败（VIIPERHost）：{err}')
                for line in logs:
                    self.log(line)
            raise RuntimeError(message)

    # gate[side] = raw threshold (0..255) or None. While set, the game sees that trigger as fully
    # released until the physical trigger passes the threshold (the adaptive "click" point), then
    # fully pressed - so a ready skill fires exactly at the click, not at the game's own early point.
    def clear_gate_latches(self):
        """显式清空扳机门控单行程锁存（切模式/切游戏/进隧铠时调用）。"""
        self._gate_pull.clear()
        self._gate_down['L'] = self._gate_down['R'] = False
        self._gate_fired['L'] = self._gate_fired['R'] = False

    def _apply_gate(self, report, enabled=True, force_release=False):
        r = None
        for side, idx, bit in (('L', 5, 0x04), ('R', 6, 0x08)):
            if force_release:
                self._gate_pull.pop(side, None)
                self._gate_down[side] = self._gate_fired[side] = False
                continue
            raw = report[idx]
            threshold = self.gate.get(side) if enabled else None
            if raw <= 8 and not report[9] & bit:
                self._gate_pull.pop(side, None)
                self._gate_down[side] = False
                self._gate_fired[side] = False
                thr = threshold
            else:
                # 整段物理行程内保持同一映射，防止视觉状态抖动造成二次按下。
                thr = self._gate_pull.setdefault(side, threshold)
            if thr is None:
                self._gate_down[side] = False
                continue
            down = self._gate_down[side]
            if down:
                # 已触发状态走滞回释放区间
                down = raw > 8 and raw >= (thr - 40)
            else:
                # 单行程内仅允许首次越过阈值时触发一次，杜绝抖指双发
                if not self._gate_fired[side] and raw > 8 and raw >= thr:
                    down = True
                    self._gate_fired[side] = True
                else:
                    down = False
            self._gate_down[side] = down
            if r is None:
                r = bytearray(report)
            r[idx] = 255 if down else 0
            r[9] = (r[9] | bit) if down else (r[9] & ~bit & 0xFF)
        return bytes(r) if r is not None else report

    def forward(self, report, raw_report=None):
        # Flush button, trigger and touch-contact edges immediately. Byte 7 is a
        # rolling packet counter, so including it would defeat motion throttling.
        if self._closing.is_set():
            return
        self.check_health()
        now = time.perf_counter()
        trace = self.trace
        if trace is not None:
            trace.record('raw_hid', report if raw_report is None else raw_report)
        mech = self.mech_context() if self.mech_context is not None else 'other'
        context = self.bike_context
        bike = context() if context is not None else 'other'
        mapped = report
        report = self.bike_input.apply(mapped, mech == 'other' and bike in ('boost', 'air'))
        if trace is not None:
            trace.record('mapped', mapped, swapped=self.bike_input.swapped)
        report = self._apply_gate(report, mech == 'other' and bike in ('other', 'unknown')
                                  and not self.bike_input.swapped
                                  and not self.bike_input.wait_release,
                                  force_release=(mech != 'other'))
        if trace is not None:
            trace.record('gated', report)
        stick_key = bytes(report[1:7])
        # 数字位和扳机起止、门控及半程边沿立即发送。其余模拟变化按摇杆节奏合并。
        ctrl_key = (report[8] & 0xF0, HAT_TO_DPAD.get(report[8] & 15, 0), report[9], report[10] & 7,
                    report[33] & 0x80, report[37] & 0x80,
                    report[5] > 0, report[5] > 8, report[5] >= 128,
                    report[6] > 0, report[6] > 8, report[6] >= 128)
        dt = now - getattr(self, '_last_fw', 0.0)
        if ctrl_key == getattr(self, '_last_ctrl', None):
            if stick_key == getattr(self, '_last_stick', None) and dt < 0.004:
                return
            if dt < 0.002:
                return
        state = asb_input(report)
        if len(state) != 33:
            raise ValueError('ASB 输入必须为 33 字节')
        try:
            with self.send_lock:
                sock = self.sock
                if sock is None:
                    raise ConnectionError('宿主程序未连接')
                sock.sendall(b'I' + struct.pack('<H', len(state)) + state)
        except OSError as exc:
            if self._closing.is_set():
                return
            self._fail('发送输入超时' if isinstance(exc, socket.timeout) else f'发送输入失败：{exc}')
            self.check_health()
            return
        if trace is not None:
            trace.record('asb_sent', state)
        self._last_stick = stick_key; self._last_ctrl = ctrl_key; self._last_fw = now
        levels = (report[5] / 255, report[6] / 255)
        left = self.trigger_input[0] <= 0.5 < levels[0]
        right = self.trigger_input[1] <= 0.5 < levels[1]
        if left or right:
            stamp = time.monotonic()
            prev_l, prev_r = self.trigger_press_times
            self.trigger_press_times = (stamp if left else prev_l, stamp if right else prev_r)
        self.trigger_input = levels
        self.frames['in'] += 1

    def invalidate_feedback(self, reason=''):
        """切窗、失焦/锁屏或手柄重连后清空旧原生反馈并推进代次，防止旧阻力复生。"""
        with self.lock:
            self.feedback_gen += 1
            self.last_virtual_at = self.last_wave_at = 0.
            self.left_effect = None
            self.right_effect = None
            self.rumble = (0, 0)
            self.compat_rumble = False
            self._trig_stamp = {'L': (0, 0.0), 'R': (0, 0.0)}
            self._motor_stamp = (0, 0.0)
        self.clear_gate_latches()

    def triggers(self):
        with self.lock:
            return self.left_effect, self.right_effect, self.trigger_seq

    def trigger_stamps(self):
        """返回左右扳机各自独立的到达序号与单调时间戳拷贝。"""
        with self.lock:
            return dict(self._trig_stamp)

    def triggers_snapshot(self):
        """原子读取扳机效果、序号、代次与两侧独立时间戳。"""
        with self.lock:
            return self.left_effect, self.right_effect, self.trigger_seq, self.feedback_gen, dict(self._trig_stamp)

    def motor_stamp(self):
        """返回马达反馈独立的到达序号与单调时间戳。"""
        with self.lock:
            return self._motor_stamp

    def feedback(self):
        with self.lock:
            return self.rumble, self.compat_rumble, self.color

    def close(self, abort=False):
        with self.lock:
            self._closing.set()
            self.ready.clear()
        try:
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                self.sock.close()                  # the host removes the device and exits
        except Exception:
            pass
        self.sock = None
        if self.trace is not None:
            self.trace.disconnect()
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.wait(0 if abort else 5)
            except (subprocess.TimeoutExpired, TimeoutError, OSError):
                _kill_process_tree(proc.pid)
                try:
                    proc.kill()
                    proc.wait(1)
                except (subprocess.TimeoutExpired, TimeoutError, OSError):
                    self.log('无法确认 VIIPERHost 已退出。')
