"""DualSense (USB) HID: read L2/R2, write adaptive-trigger effects only.

Output report 0x02 (48 bytes): byte1 valid_flag0 -> bit2 right trigger, bit3 left trigger.
Right trigger effect at bytes 11..21, left at 22..32 (11-byte effect blocks).
Only trigger flags are set, so game/Steam rumble and our audio haptics are untouched.
Effect 0x26 = vibration: zone mask, 3-bit amplitude per zone, frequency byte 9.
Effect 0x21 = feedback (resistance): zone mask, 3-bit strength per zone.
Effect 0x05 = off.
"""
import ctypes
import threading
import time
import hid

from button_haptics import ControlTracker

VID = 0x054C
PID_DUALSENSE = 0x0CE6
PID_EDGE = 0x0DF2
PIDS = (PID_DUALSENSE, PID_EDGE)   # DualSense, DualSense Edge
NEUTRAL_INPUT = bytes([1, 128, 128, 128, 128, 0, 0, 0, 8] + [0] * 24 + [0x80, 0, 0, 0, 0x80] + [0] * 26)


def speaker_hw_defaults(pid):
    """Hardware (speaker_volume, preamp_gain) per controller PID.

    DualSense firmware speaker_volume maps ~0x3D (mute)..0x64 (full), with preamp default 4 on
    standard DualSense. DualSense Edge (0x0DF2) has a hotter internal speaker amp, so keeping
    full DAC volume (0x64) with 1-step lower preamp (3) retains full audibility without amp clipping.
    """
    if pid == PID_EDGE:
        return 0x64, 3
    return 0x64, 4


def battery_status(r):
    """USB input report 0x01, byte 53 (with report id): low nibble level 0..10, high nibble 0 discharging,
    1 charging, 2 full, anything else = error. Returns (percent, state) or None."""
    if len(r) < 54:
        return None
    level, state = r[53] & 0x0F, r[53] >> 4
    if state == 2:
        return 100, 'full'
    if state in (0, 1):
        return min(level * 10 + 5, 100), 'charging' if state else 'discharging'
    return None


def parse_firmware_info(b):
    if len(b) < 46 or b[0] != 0x20:
        return None
    text = lambda x: x.split(b'\0')[0].decode('ascii', 'replace').strip()
    return {'date': text(b[1:12]), 'time': text(b[12:20]), 'hw': int.from_bytes(b[24:28], 'little'),
            'fw': int.from_bytes(b[28:32], 'little'), 'update': int.from_bytes(b[44:46], 'little')}


def is_bluetooth(path):
    path = path if isinstance(path, bytes) else str(path or '').encode()
    return b'00001124' in path.lower()                   # the Bluetooth HID service id


def is_virtual_hid(path):
    """Return True when `path` belongs to a virtual USBIP/VHCI controller rather than physical hardware."""
    try:
        from takeover import instance_path
        inst = instance_path(path)
        if not inst:
            return False
        cfg = ctypes.windll.cfgmgr32
        dn = ctypes.c_uint32()
        if cfg.CM_Locate_DevNodeW(ctypes.byref(dn), ctypes.c_wchar_p(inst), 0) != 0:
            return False
        for _ in range(6):
            par = ctypes.c_uint32()
            if cfg.CM_Get_Parent(ctypes.byref(par), dn, 0) != 0:
                break
            buf = ctypes.create_unicode_buffer(512)
            if cfg.CM_Get_Device_IDW(par, buf, 512, 0) != 0:
                break
            up = buf.value.upper()
            if up.startswith('ROOT\\') or 'USBIP' in up or 'VHCI' in up:
                return True
            dn = par
    except Exception:
        return False
    return False


def _rank(d):
    '''Which HID entry is the pad: lower is better, None = not the pad. Receivers can split the interface into
    several collections (a vendor channel next to the gamepad) or use another interface number.'''
    if d['product_id'] not in PIDS:
        return None
    if is_virtual_hid(d.get('path')):
        return None
    if is_bluetooth(d.get('path')):
        return 9                                         # only if nothing else is connected
    page, usage = d.get('usage_page'), d.get('usage')
    gamepad = page == 1 and usage in (4, 5)
    if d.get('interface_number', 3) in (3, -1):
        return 0 if gamepad else 1 if not page else 2
    return 3 if gamepad else None


def find_path():
    rows = [(r, i, d) for i, d in enumerate(hid.enumerate(VID, 0)) for r in [_rank(d)] if r is not None]
    if not rows:
        return None, None
    d = min(rows, key=lambda x: x[:2])[2]
    return d['path'], d['product_id']


def effect_off():
    return bytes([0x05] + [0] * 10)


def effect_vibration(amplitude, frequency, start_zone=0):
    """amplitude 0..8 (0 = off), frequency 1..255, zones start_zone..9 vibrate."""
    if amplitude <= 0:
        return effect_off()
    amplitude = max(1, min(8, int(amplitude)))
    zones = list(range(max(0, min(9, start_zone)), 10))
    mask = 0; packed = 0
    for z in zones:
        mask |= 1 << z
        packed |= (amplitude - 1) << (3 * z)
    e = bytearray(11)
    e[0] = 0x26
    e[1:3] = mask.to_bytes(2, 'little')
    e[3:7] = (packed & 0xFFFFFFFF).to_bytes(4, 'little')
    e[9] = max(1, min(255, int(frequency)))
    return bytes(e)


def effect_feedback(strength, start_zone=0):
    """Continuous resistance from start_zone to the end; strength 0..8."""
    if strength <= 0:
        return effect_off()
    strength = max(1, min(8, int(strength)))
    mask = 0; packed = 0
    for z in range(max(0, min(9, start_zone)), 10):
        mask |= 1 << z; packed |= (strength - 1) << (3 * z)
    e = bytearray(11)
    e[0] = 0x21
    e[1:3] = mask.to_bytes(2, 'little')
    e[3:7] = (packed & 0xFFFFFFFF).to_bytes(4, 'little')
    return bytes(e)


def effect_zones(strengths):
    """0x21 feedback with its own strength per zone (10 zones, 0 = free): ramps such as a bow string."""
    mask = 0; packed = 0
    for z, s in enumerate(list(strengths)[:10]):
        s = max(0, min(8, int(s)))
        if s:
            mask |= 1 << z; packed |= (s - 1) << (3 * z)
    if not mask:
        return effect_off()
    e = bytearray(11)
    e[0] = 0x21
    e[1:3] = mask.to_bytes(2, 'little')
    e[3:7] = (packed & 0xFFFFFFFF).to_bytes(4, 'little')
    return bytes(e)


def effect_weapon(start_zone=3, end_zone=6, strength=6):
    """0x25 'weapon': resistance from start_zone that snaps (gives way) at end_zone - a gun trigger
    feel. Zones 2..8 apart; strength 1..8."""
    start = max(2, min(7, int(start_zone))); end = max(start + 1, min(8, int(end_zone)))
    mask = (1 << start) | (1 << end)
    e = bytearray(11)
    e[0] = 0x25
    e[1:3] = mask.to_bytes(2, 'little')
    e[3] = max(0, min(7, int(strength) - 1))
    return bytes(e)


def output_report(right=None, left=None):
    b = bytearray(48)
    b[0] = 0x02
    flag = 0
    if right is not None:
        flag |= 0x04; b[11:22] = right
    if left is not None:
        flag |= 0x08; b[22:33] = left
    b[1] = flag
    return bytes(b)


RECONNECT_SECONDS = 12


def _pad_identity(dev):
    try:
        serial = dev.get_serial_number_string()
        if isinstance(serial, str) and serial.strip():
            return serial.strip().casefold()
    except (AttributeError, OSError, ValueError):
        pass
    try:
        info = bytes(dev.get_feature_report(0x09, 20))
        if len(info) >= 7 and info[0] == 9 and any(info[1:7]):
            return info[1:7]
    except (AttributeError, OSError, TypeError, ValueError):
        pass
    return None


class DualSenseHID:
    def __init__(self):
        path, pid = find_path()
        if path is None:
            raise RuntimeError('没有找到 USB 线或 DS5Dongle 接收器连接的 DualSense')
        self.dev = hid.device()
        self.dev.open_path(path)
        self.dev.set_nonblocking(True)
        self.pid = pid; self.path = path
        self.identity = _pad_identity(self.dev)
        self.on_path_change = None
        self._first_report = None
        self.l2 = 0; self.r2 = 0
        self.last = (None, None); self.last_write = 0.0
        self.last_release_confirmed = None
        self.reopen_count = 0
        self.lock = threading.Lock()
        self.recovering = threading.Event()
        self.reader = None; self.reader_stop = threading.Event(); self.reports = 0; self.read_error = None
        self.light = None; self.battery = None; self.buttons = ControlTracker()
        self.dpad = None                                 # D-pad hat 0..7 (0 = up, clockwise), None = released
        self.held = 0                                    # bits 0..3 square / cross / circle / triangle, 4 L1, 5 R1

    def _write(self, report):
        written = self.dev.write(report)
        if written != len(report):
            raise OSError(f'手柄报告写入不完整：{written}/{len(report)} 字节')

    def set_lightbar(self, r=0, g=0, b=255, player=0x04):
        """Light bar + player LED (they stay dark on PC until a program sets them)."""
        rep = bytearray(48); rep[0] = 0x02
        rep[2] = 0x04 | 0x10; rep[39] = 0x02; rep[42] = 0x02; rep[44] = player
        rep[45], rep[46], rep[47] = r, g, b
        with self.lock:
            self._write(bytes(rep))
        self.light = (r, g, b)

    def firmware_info(self):
        """Feature report 0x20 (a receiver may not answer it): build date/time, hardware, firmware and update versions."""
        try:
            b = bytes(self.dev.get_feature_report(0x20, 64))
        except Exception:
            return None
        return parse_firmware_info(b)

    @property
    def is_edge(self):
        return getattr(self, 'pid', None) == PID_EDGE

    def enable_speaker(self, volume=None, preamp=None, headset=False):
        """Route ch1/ch2 to the built-in speaker (or the headset jack) at a set volume. A game that owned the pad before
        (e.g. via libScePad) may have left the speaker muted or routed to the headset.
        preamp: speaker pre-amplifier gain 0..7 (byte 38, valid flag1 bit 7 = audio control 2);
        defaults are tuned per controller PID (Edge vs standard DualSense) to prevent amp clipping."""
        def_vol, def_pre = speaker_hw_defaults(getattr(self, 'pid', PID_DUALSENSE))
        if volume is None:
            volume = def_vol
        if preamp is None:
            preamp = def_pre
        rep = bytearray(48); rep[0] = 0x02
        rep[1] = 0x10 | 0x20 | 0x80           # valid: headset volume + speaker volume + audio control
        rep[2] = 0x80                         # valid: audio control 2 (preamp gain)
        rep[6] = max(0, min(0x7F, int(volume)))
        rep[5] = 0x7C                         # headset volume; our volume slider scales the signal itself
        rep[8] = 0 if headset else 3 << 4     # output path: ch1/ch2 to the jack, or ch2 to the speaker
        rep[38] = max(0, min(7, int(preamp)))
        with self.lock:
            self._write(bytes(rep))

    def start_reader(self, on_report, log=lambda _: None):
        """Own all input reads in a thread; on_report(bytes) gets every 0x01 input report.
        poll_input() then just returns the cached trigger values."""
        self.dev.set_nonblocking(False)

        def loop():
            while not self.reader_stop.is_set():
                try:
                    if self._first_report is not None:
                        r, self._first_report = self._first_report, None
                    else:
                        r = self.dev.read(64, 20)
                except (OSError, ValueError) as exc:
                    if self.reader_stop.is_set():
                        return
                    self.recovering.set()
                    try:
                        self.l2 = self.r2 = self.held = 0
                        self.dpad = None
                        self.buttons.update(NEUTRAL_INPUT)
                        on_report(NEUTRAL_INPUT)
                        log('手柄读取中断，正在重新连接同一手柄…')
                        if self._reopen_reader():
                            log('手柄输入已重新连接。')
                            continue
                    except Exception as recovery_error:
                        self.read_error = recovery_error
                        return
                    finally:
                        self.recovering.clear()
                    if not self.reader_stop.is_set():
                        self.read_error = exc
                    return
                if r and r[0] == 0x01 and len(r) >= 41:
                    self.l2, self.r2 = r[5], r[6]; self.reports += 1; self.battery = battery_status(r); self.buttons.update(r)
                    hat = r[8] & 0x0F; self.dpad = hat if hat < 8 else None; self.held = (r[8] >> 4) | ((r[9] & 0x03) << 4)
                    try:
                        on_report(bytes(r))
                    except Exception as exc:
                        self.read_error = RuntimeError(f'转发手柄输入失败：{exc}'); break
        self.reader = threading.Thread(target=loop, daemon=True); self.reader.start()

    def _reopen_reader(self):
        with self.lock:
            self.dev.close()
        deadline = time.monotonic() + RECONNECT_SECONDS
        for attempt in range(RECONNECT_SECONDS * 5):
            if self.reader_stop.wait(0.2) or time.monotonic() > deadline:
                return False
            paths = [self.path]
            if attempt >= 8 and self.identity:
                try:
                    rows = hid.enumerate(VID, self.pid)
                    paths.extend(d['path'] for d in rows if d['path'] != self.path
                                 and d['product_id'] == self.pid and _rank(d) in (0, 1, 3))
                except (OSError, ValueError):
                    pass
            for cand_path in paths:
                candidate = hid.device()
                try:
                    candidate.open_path(cand_path)
                    candidate.set_nonblocking(False)
                    if self.identity and _pad_identity(candidate) != self.identity:
                        candidate.close()
                        continue
                    for _ in range(3):
                        first = candidate.read(64, 20)
                        if first and first[0] == 1 and len(first) >= 41:
                            break
                    else:
                        candidate.close()
                        continue
                except (OSError, ValueError):
                    candidate.close()
                    continue
                try:
                    if cand_path != self.path and self.on_path_change:
                        self.on_path_change(cand_path)
                except Exception:
                    candidate.close()
                    raise
                with self.lock:
                    if self.reader_stop.is_set():
                        candidate.close()
                        return False
                    self.dev = candidate
                    self.path = cand_path
                    self._first_report = bytes(first)
                    self.last = (None, None)
                    self.last_write = 0.0
                    self.reopen_count += 1
                return True
        return False

    def poll_input(self, on_report=None):
        """Drain reports, optionally forwarding each full input sample."""
        if self.reader is not None:
            return self.l2 / 255, self.r2 / 255
        for _ in range(16):
            r = self.dev.read(64)
            if not r:
                break
            if r[0] == 0x01 and len(r) >= 7:
                self.l2, self.r2 = r[5], r[6]; self.battery = battery_status(r); self.buttons.update(r)
                if len(r) > 9:
                    hat = r[8] & 0x0F; self.dpad = hat if hat < 8 else None; self.held = (r[8] >> 4) | ((r[9] & 0x03) << 4)
                    if on_report is not None:
                        on_report(r)
        return self.l2 / 255, self.r2 / 255

    def set_triggers(self, left_effect, right_effect, min_interval=0.016, force=False, refresh_interval=None):
        with self.lock:
            now = time.monotonic()
            if self.recovering.is_set():
                return False
            if not force:
                elapsed = now - self.last_write
                if (left_effect, right_effect) == self.last:
                    if not (refresh_interval and refresh_interval > 0 and elapsed >= refresh_interval):
                        return False
                elif elapsed < min_interval:
                    return False
            report = output_report(right=right_effect, left=left_effect)
            try:
                self._write(report)
            except (OSError, ValueError):
                if self.reader is None and not force:
                    raise
                return False
            # Keep the write and its cache update atomic with respect to reconnects.
            self.last = (left_effect, right_effect)
            self.last_write = now
            return True

    def release(self):
        for attempt in range(3):
            try:
                if self.set_triggers(effect_off(), effect_off(), force=True):
                    return True
            except (OSError, ValueError):
                pass
            if attempt < 2:
                time.sleep(0.05)
        return False

    def close(self):
        self.reader_stop.set()
        if self.reader is not None:
            self.reader.join(0.5)
        released = False
        try:
            released = bool(self.release())
        except Exception:
            released = False
        self.last_release_confirmed = released
        try:
            self.dev.close()
        except Exception:
            pass
        self.last = (None, None)
        return released

