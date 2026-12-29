"""Wuthering Waves (鸣潮) skill-state reader from the screen - read-only, no injection, no input.

Skill-bar icon positions come from ok-ww's annotations (3840x2160 reference, scaled to the real
screen). Instead of ok-ww's fixed "white pixel" RGB threshold (which HDR / RenoDX tone mapping
breaks), every icon is judged RELATIVE to its own recent history: a ready icon is a fully lit
picture, an icon on cooldown is dimmed with a white countdown number.

v2 (after the first in-game session): ready-glow flashes pushed a min/max range far up and made
ready icons read as "cooldown". The split is now an Otsu threshold over the last ~30 s of values
(robust to short flashes), with hysteresis. A cast is also accepted when the icon simply drops
hard right after the matching trigger press, even if "ready" was missed.

Events (kind 'ww'):
  liberation|echo  ready / cast   (cast needs R2 / L2 pressed within 0.6 s)
  forte            release        (resonance circuit bar full -> empty quickly: special attack,
                                   e.g. Jinhsi; ok-ww's forte_full box, white fraction)
"""
import collections
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from functools import lru_cache
import threading
import time
import numpy as np

from ww_capture import Capture
from ww_detectors import ENEMY, Concerto, Freeze, Presence, detector_boxes, health_bar, ring_score
from ww_geometry import Rect, clamp_rect, map_box
from ww_scene import Scene, classify, interval
from ww_window import WindowTracker
from ww_skill_visual import gamepad_score
from ww_bike import BikeHud, HUD_BOXES, HUD_TTL, MENU_SUPPRESSED
from ww_mech import MechHud, MECH_HUD_TTL

REF_W, REF_H = 3840, 2160
ROIS = {                     # x, y, w, h at 3840x2160 (ok-ww box_resonance / box_echo / box_liberation)
    'resonance': (3185, 1877, 135, 113),
    'echo': (3371, 1877, 135, 117),
    'liberation': (3572, 1877, 126, 113),
}
FORTE_ROI = (2221, 1993, 120, 23)   # ok-ww forte_full box (2251..2311 x 1993..2016), a little wider
# Gamepad HUD (in combat with a controller): skill buttons are a column of round icons at the right,
# each with a button badge ("L2" echo, "R2" liberation, "R1" ...). The column shifts by one slot with
# the character; scan by elapsed time as well as frame count to follow L2 / R2 at variable FPS.
PAD_X = 3550                           # icon centre x
PAD_SLOTS = (1320, 1530, 1740, 1950)   # possible icon centre y
PAD_BADGE_X = 3672                     # badge centre x
PAD_HALF = 80                          # icon box half size
PAD_RING = (74, 96)                    # liberation energy ring radius range
PAD_REGION = (PAD_X - 100, PAD_SLOTS[0] - 100, PAD_BADGE_X + 50, PAD_SLOTS[-1] + 100)
PAD_RES_X, PAD_RES_Y = 3091, 1681
PAD_RES_DISC, PAD_RES_RING = 68, (68, 100)
PAD_CAST_WINDOW = .75
LIBERATION_CINEMATIC_S = 2.2
CONTROL_HUD_GRACE = 0.45       # input-only mode samples every 0.18 s
_L2_STRONG = frozenset(('L2', '12', 'I2', '|2', '22'))
_L2_BADGES = _L2_STRONG | frozenset(('2',))
BADGE_SCAN_INTERVAL = 0.35
BADGE_MISS_MIN_INTERVAL = 0.25
WEAK_BADGE_RENEW_S = 1.2
MENU_HUD_GRACE = 1.10
MENU_BADGE_MISSES = 2
SKILL_HUD_TTL = 1.0           # skills only; bike remapping keeps its independent 0.30 s lease
CAST_WINDOW = 0.6
# character switch (D-pad up / right / left on the gamepad HUD): the other character's skills show up at once,
# so scan fast for a moment and forget the previous character's countdowns instead of waiting them out
SWITCH_HATS = (0, 2, 6)        # DualSense hat values: up, right, left
BURST_S = 1.5                  # fast scanning after a switch
BURST_FPS = 30
SETTLE_S = 0.12                # the skill icons swap with a short animation: read after it
SWITCH_HOLD_MIN_S = 0.20       # 切人后短时淡入过渡内，无冷却数字时先维持待裁决，避免误关扳机
# long presses (charged basic / heavy attack): some characters' ultimate is unlocked by such a move, not by
# the energy ring, so the skill bar can change right then -> scan fast while held and right after release
HOLD_S = 0.35
BASIC_HOLD_S = 0.18
VEHICLE_PROBE_S = 0.20
TRIGGER_ATTACK_LEVEL = 128
NORMAL_ATTACK = 0x01          # Square on the default DualSense layout
RESONANCE_ATTACK = 0x08      # Triangle
ECHO_ATTACK = 0x10           # L2, represented as a digital edge here
LIBERATION_ATTACK = 0x20     # R2
OTHER_ATTACKS = RESONANCE_ATTACK | ECHO_ATTACK | LIBERATION_ATTACK
SIDE_OF = {'liberation': 'R', 'echo': 'L'}
SWITCH_SKILLS = ('echo', 'liberation')


def badge_layout(labels):
    """labels: OCR text per slot (top -> bottom). Returns {'echo': slot, 'liberation': slot} or None.
    OCR often drops the 'L' of L2, so R2 is the anchor: L2 is the slot right above it."""
    norm = [t.upper().replace(' ', '') for t in labels]
    r2 = next((i for i, t in enumerate(norm) if 'R' in t and t.endswith('2')), None)
    if r2 is None:
        r1 = next((i for i, t in enumerate(norm) if t in ('R1', 'R') or ('R' in t and t.endswith('1'))), None)
        if r1 is not None and r1 >= 1 and norm[r1 - 1].endswith('2'):
            r2 = r1 - 1
    if r2 is None or r2 == 0:
        return None
    if not norm[r2 - 1].endswith('2'):          # the slot above must be the L2 badge
        return None
    return {'echo': r2 - 1, 'liberation': r2}


def ring_fill(bgra, cx, cy, r0, r1, white_scale=1.0):
    """Fraction of the circle around (cx, cy) covered by a bright / coloured ring (liberation energy)."""
    h, w = bgra.shape[:2]
    a = np.linspace(0, 2 * np.pi, 72, endpoint=False)[:, None]; rad = np.arange(r0, r1, 3)[None, :]
    xs = np.clip((cx + rad * np.cos(a)).astype(int), 0, w - 1); ys = np.clip((cy + rad * np.sin(a)).astype(int), 0, h - 1)
    q = bgra[ys, xs, :3].astype(np.int32)                       # 72 angles x radii x 3, one numpy gather
    score = q.max(-1) - q.min(-1) + q.max(-1) // 3
    return float((score.max(1) > 150 * white_scale).mean())


def lit_fraction(bgra, lo=225, spread=25):
    """Share of near-white pixels in an icon: a usable skill icon is drawn lit (white glyph), an unusable one greyed.
    Same idea ok-ww uses to tell an available skill; the level is a little lower for HDR-dimmed white."""
    q = bgra[..., :3].astype(np.int16)
    if not q.size:
        return 0.0
    mn, mx = q.min(-1), q.max(-1)
    return float(((mn >= lo) & (mx - mn <= spread)).mean())


LIT_ON, LIT_OFF = 0.12, 0.08       # share of near-white pixels in the icon disc: lit / still lit (hysteresis)
PAD_DISC = 66                      # icon disc radius at 3840x2160 (inside the energy ring)


@lru_cache(maxsize=16)
def _disc_mask(r):
    ys, xs = np.ogrid[-r:r, -r:r]
    return xs * xs + ys * ys < r * r


def disc_stats(bgra, cx, cy, r, white_scale=1.0):
    """(white, dark) shares inside the icon disc. Measured on 600 skill-bar snapshots (RenoDX HDR10, UI 203 nits):
    a usable ultimate is a white glyph on a dark disc (white 0.19-0.43); an unusable one is grey (white 0);
    countdown digits are white too (0.05-0.08); screen flashes are white without the dark disc."""
    h, w = bgra.shape[:2]
    if r <= 0 or cx - r < 0 or cy - r < 0 or cx + r > w or cy + r > h:
        return 0.0, 0.0
    q = bgra[cy-r:cy+r, cx-r:cx+r]
    mask = _disc_mask(r)
    mn = np.minimum(np.minimum(q[..., 0], q[..., 1]), q[..., 2])
    mx = np.maximum(np.maximum(q[..., 0], q[..., 1]), q[..., 2])
    count = np.count_nonzero(mask)
    return (np.count_nonzero(mask & (mn >= round(225 * white_scale)) & (mx - mn <= round(25 * white_scale))) / count,
            np.count_nonzero(mask & (mx < round(100 * white_scale))) / count)


@lru_cache(maxsize=32)
def _annulus(r0, r1):
    y, x = np.ogrid[-r1:r1, -r1:r1]
    rr = x*x + y*y
    return (rr >= r0*r0) & (rr < r1*r1)


def resonance_ring_stats(bgra, cx, cy, r0, r1, white_scale=1.0):
    """统计实取样环带中的彩色与高亮像素；越界不能用边缘像素补齐。"""
    h, w = bgra.shape[:2]
    if not 0 <= r0 < r1 or not (0 <= cx < w and 0 <= cy < h):
        return 0., 0.
    x, y = max(0, cx-r1), max(0, cy-r1)
    right, bottom = min(w, cx+r1), min(h, cy+r1)
    mask = _annulus(r0, r1)[y-cy+r1:bottom-cy+r1, x-cx+r1:right-cx+r1]
    if not np.any(mask):
        return 0., 0.
    patch = bgra[y:bottom, x:right, :3]
    hi = np.maximum(np.maximum(patch[..., 0], patch[..., 1]), patch[..., 2])
    lo = np.minimum(np.minimum(patch[..., 0], patch[..., 1]), patch[..., 2])
    n = np.count_nonzero(mask)
    return (np.count_nonzero(mask & (hi-lo > 55*white_scale) & (hi > 145*white_scale)) / n,
            np.count_nonzero(mask & (hi > 220*white_scale)) / n)


def icon_signature(bgra, cx, cy, r):
    """圆盘内缩成 16×16 灰度指纹，去均值并归一化，不采外环与背景。"""
    h, w = bgra.shape[:2]
    if r < 2 or cx-r < 0 or cy-r < 0 or cx+r > w or cy+r > h:
        return None
    from PIL import Image
    crop = bgra[cy-r:cy+r, cx-r:cx+r, :3]
    # 各通道取均值，避免同一白色图标因场景色调而改变结构。
    small = Image.fromarray(crop.mean(-1).astype(np.uint8)).resize((16, 16), Image.Resampling.BOX)
    sig = np.array(small, np.float32)
    mask = _disc_mask(8)
    sig -= sig[mask].mean()
    sig[~mask] = 0
    sig = sig.ravel()
    norm = float(np.linalg.norm(sig))
    return sig / norm if norm > 1. else None


class _PadExtraSkills:
    """只从新鲜的手柄 HUD 帧产生事件，不写 L2/R2 的门控状态。"""
    def __init__(self):
        self.base = self.seed = self.previous = None
        self.samples = self.hot_frames = self.r1_frames = 0
        self.ready = self.hot = self.announced = self.r1 = self.r1_was_dark = False
        self.hot_seen = self.hot_announced = self.e_cast = self.e_press = -99.
        self.r1_press = self.r1_since = self.e_since = -99.
        self.last_frame = None

    def resonance(self, now, switch, obs, press, events):
        white, dark, col, hi, sig, cd = obs
        ready = not cd and .12 <= white <= .60 and dark >= .25
        glow = not cd and .10 <= white <= .60 and dark >= .18 and (col >= .22 or hi >= .22)
        stable = now-switch >= 1.2
        changed = (stable and ready and white >= .14 and sig is not None
                   and self.base is not None and float(self.base @ sig) < .55)
        candidate = glow or changed
        self.hot_frames = min(2, self.hot_frames + 1) if candidate else 0
        hot = self.hot_frames >= 2
        if not hot:
            self.announced = False
        if hot and not self.announced and stable and now-self.hot_announced >= 2.5:
            self.announced = True
            events.append(('ww', 'resonance', 'enhanced_ready'))
            self.hot_announced = now
        # 只在切人后常态稳定时建基线，成型后不让后续强化图标污染它。
        if self.base is None:
            if stable and ready and not candidate and sig is not None:
                if self.samples and float((self.seed @ sig) / np.linalg.norm(self.seed)) < .85:
                    self.samples = 0
                self.seed = self.seed + sig if self.samples else sig.copy()
                self.samples += 1
                if self.samples == 3:
                    self.base = self.seed / np.linalg.norm(self.seed)
            else:
                self.samples = 0
        recent_hot = self.hot or now-self.hot_seen <= .35
        shape_drop = (self.previous is not None and sig is not None and float(self.previous @ sig) < .70)
        if (press >= self.e_since and press > max(switch, self.e_press) and 0 <= now-press <= PAD_CAST_WINDOW
                and now-self.e_cast >= .45 and ((self.ready and not ready)
                or (recent_hot and (not candidate or shape_drop)))):
            events.append(('ww', 'resonance', 'enhanced_cast' if recent_hot else 'cast'))
            self.e_cast, self.e_press = now, press
        if hot:
            self.hot_seen = now
        if (ready or hot) and not (self.ready or self.hot):
            self.e_since = now
        self.ready, self.hot, self.previous = ready, hot, sig

    def special(self, now, switch, lit, press, events):
        if lit:
            self.r1_frames = min(2, self.r1_frames + 1)
            if self.r1_frames == 2:
                if not self.r1 and self.r1_was_dark:
                    events.append(('ww', 'special_skill', 'ready'))
                if not self.r1:
                    self.r1_since = now
                self.r1 = True
        else:
            if (self.r1 and press >= self.r1_since and press > max(switch, self.r1_press)
                    and 0 < now-press <= PAD_CAST_WINDOW):
                events.append(('ww', 'special_skill', 'cast'))
                self.r1_press = press
            self.r1 = False
            self.r1_frames = 0
            self.r1_was_dark = True


def icon_lit(white, dark, ring, was_on=False, confirmed_badges=False):
    """The ultimate icon drawn usable. Works for characters whose ultimate is unlocked by a move rather than the
    energy ring (the ring is then partial but the glyph turns white). The ring alone is not enough: an almost
    full ring with a grey glyph is still not ready."""
    if ring < 0.15:
        # A conditional liberation can show a bright glyph without an energy ring.
        # Require explicit L2/R2 labels and a dark disc to reject scenery and flashes.
        return confirmed_badges and (0.12 if was_on else 0.16) <= white <= 0.55 and dark >= 0.23
    lo = LIT_OFF if was_on else LIT_ON
    if white < lo or white > 0.6:                      # > 0.6: a white flash over the whole icon
        return False
    return dark >= 0.15 or ring >= 0.93                # dark disc behind the glyph; a full ring on a bright scene


def otsu(values):
    """Best two-class split of a 1-D sample (maximises between-class variance)."""
    v = np.sort(np.asarray(values, np.float32))
    n = len(v)
    if n < 20:
        return None
    c = np.cumsum(v); total = c[-1]
    k = np.arange(1, n)
    w0 = k / n; w1 = 1 - w0
    m0 = c[:-1] / k; m1 = (total - c[:-1]) / (n - k)
    i = int(np.argmax(w0 * w1 * (m0 - m1) ** 2))
    return float((v[i] + v[i + 1]) / 2), float(m0[i]), float(m1[i])


class IconState:
    def __init__(self):
        self.hist = collections.deque(maxlen=600)       # ~30 s at 20 fps
        self.ready = None; self.value = 0.0; self.thr = None; self.lo = None; self.hi = None
        self.n = 0; self.pending = 0; self.pending_state = None

    def update(self, v):
        self.value = v; self.hist.append(v); self.n += 1
        if self.n % 10 == 0 or self.thr is None:
            r = otsu(self.hist)
            if r is not None and r[2] - r[1] >= 25:      # both states seen and clearly apart
                self.thr, self.lo, self.hi = r
        if self.thr is None:
            return None
        band = 0.12 * (self.hi - self.lo)
        want = True if v >= self.thr + band else (False if v <= self.thr - band else self.ready)
        # debounce: a new state must hold for 3 frames (150 ms) - the first live session flipped
        # 1309 times in 18 min as values hovered around the split
        if want != self.ready:
            self.pending = self.pending + 1 if getattr(self, 'pending_state', None) == want else 1
            self.pending_state = want
            if self.pending >= 3 or self.ready is None:
                prev = self.ready
                self.ready = want; self.pending = 0
                if prev is not None:
                    return want
        else:
            self.pending = 0
        return None

    def span(self):
        return (self.hi - self.lo) if self.thr is not None else None


class ForteState:
    """Resonance-circuit bar: fraction of near-white pixels; full >= 6 %."""

    def __init__(self):
        self.full = False; self.value = 0.0; self.full_since = None; self.last_full = -9.0

    def update(self, frac, now):
        self.value = frac
        if frac >= 0.06:
            if not self.full:
                self.full_since = now
            self.full = True; self.last_full = now
            return None
        was = self.full
        self.full = False
        # released: was full (for a moment, not a flicker) and emptied within 0.5 s
        if (was and frac <= 0.02 and now - self.last_full <= 0.5
                and self.full_since is not None and self.last_full - self.full_since >= 0.15):
            return 'release'
        return None


def shrink(bgra, f=5):
    """Block-average downscale (BGRA -> RGB uint8), e.g. 135x113 -> 27x22: small training crops."""
    h, w = (bgra.shape[0] // f) * f, (bgra.shape[1] // f) * f
    x = bgra[:h, :w, 2::-1].astype(np.float32).reshape(h // f, f, w // f, f, 3).mean(axis=(1, 3))
    return x.astype(np.uint8)


class CropRecorder:
    """Saves shrunken skill-icon crops + inputs at ~10 Hz into npz parts, to train a classifier on
    the player's own HDR screen (labels come later from press -> icon-drop events)."""

    def __init__(self, directory, every=2, part=1200):
        import pathlib
        self.dir = pathlib.Path(directory); self.dir.mkdir(parents=True, exist_ok=True)
        self.every = every; self.part = part; self.n = 0; self.parts = 0
        self.stamp = time.strftime('%Y%m%d-%H%M%S'); self.buf = collections.defaultdict(list)

    def add(self, frame, boxes, forte_box, l2, r2):
        self.n += 1
        if self.n % self.every:
            return
        self.buf['t'].append(time.time()); self.buf['l2'].append(l2); self.buf['r2'].append(r2)
        for k, (x, y, w, h) in boxes.items():
            self.buf[k].append(shrink(frame[y:y + h, x:x + w]))
        x, y, w, h = forte_box
        self.buf['forte'].append(shrink(frame[y:y + h, x:x + w], 3))
        if len(self.buf['t']) >= self.part:
            self.flush()

    def flush(self):
        if not self.buf['t']:
            return
        self.parts += 1
        np.savez_compressed(self.dir / f'ww-crops-{self.stamp}-{self.parts:03d}.npz',
                            **{k: np.asarray(v) for k, v in self.buf.items()})
        self.buf = collections.defaultdict(list)


class Debounced:
    """A boolean/None state that must hold for n frames before it is accepted."""

    def __init__(self, n=2):
        self.n = n; self.state = None; self.cand = None; self.count = 0

    def update(self, want):
        if want == self.state:
            self.count = 0
            return None
        if want == self.cand:
            self.count += 1
        else:
            self.cand = want; self.count = 1
        if self.count >= self.n:
            prev = self.state; self.state = want; self.count = 0
            if prev is not None and want is not None:
                return want
        return None


def luminance(bgra):
    rgb = bgra[..., :3].astype(np.float32)
    return 0.0722 * rgb[..., 0] + 0.7152 * rgb[..., 1] + 0.2126 * rgb[..., 2]


def body_brightness(bgra):
    """Mean luminance without the brightest 10 % (countdown digits / glints)."""
    flat = luminance(bgra).ravel()
    keep = int(len(flat) * 0.9)
    flat.partition(keep)
    return float(flat[:keep].mean())


class WWVision:
    def __init__(self, inputs, fps=10, camera=None, trace_path=None, mem=None, crops_dir=None, shots_dir=None, ocr=None, dpad=None, buttons=None, bike=False, skills=True, skill_shadow=False, trigger_presses=None, skill_icons=True, menu_guard=True, cfg=None, hwnd=None, tracker=None, capture=None):
        """inputs(): returns the L2/R2 values seen by the game (0..1). mem(): MB, for diagnostics."""
        self.inputs = inputs; self.period = 1.0 / fps; self.mem = mem
        self.bike = BikeHud() if bike else None
        self.mech = MechHud()
        self._last_mech_mode = 'other'
        self._mech_events = collections.deque(maxlen=32)
        self.cfg = dict(cfg or {})
        self.hwnd = hwnd
        self.tracker = tracker or (WindowTracker(strict_identity=True) if camera is None else None)
        self.capture = capture or Capture(self.cfg)
        self.window = None
        self.scene = Scene.INACTIVE
        self._ult_frozen = False
        self.frame = None
        self._frame_id = -1
        self._hud_buf = None
        self._next_vehicle_probe = -9.0
        self._retry_badge_frame = None
        self._skill_frame_key = None
        self.menu_guard = menu_guard and self.cfg.get('ww_menu_guard', True)
        self.visual_menu = False
        self.concerto = Concerto()
        self.boss, self.enemy = Presence(), Presence()
        self.freeze = Freeze()
        self.next_enemy = 0.
        self.degraded = ''
        self.status = {}
        self._badge_frame = None
        self._r1_badge = None
        self._liberation_cinematic_until = -9.0
        self._seen_pad = False
        self._input_lock = threading.Lock()
        self.left_since = None
        self._menu_epoch = self._seen_menu = 0
        self._last_bike_mode = 'other'
        self.skill_icons = skill_icons
        self.context_seen = -9.0
        self.context_scan = -9.0
        self._badge_misses = 0
        self._last_badge_miss_at = -9.0
        self._menu_badge_suppressed = False
        self.input_log = collections.deque(maxlen=64)
        self.physical_presses = [None, None]
        self.switch_time = -9.0
        self.settle_presses = {}
        self.skills = skills
        self.after_bike = False
        self.last_frame = None
        self.blank_frame = False
        self.cam = camera; self.icons = {k: IconState() for k in ROIS}; self.forte = ForteState()
        self.events = collections.deque(maxlen=64)
        self.last_press = {'L': -9.0, 'R': -9.0}; self.prev_in = {'L': 0.0, 'R': 0.0}
        self.extra_skills = _PadExtraSkills()
        self.physical_skill_presses = {}
        self._extra_buttons = 0
        self._armed_lib_press = -99.
        self.trigger_presses = trigger_presses
        self.seen_presses = list(trigger_presses()) if trigger_presses else [None, None]
        self.pre_press = {}; self.last_cast = {k: -9.0 for k in ROIS}
        self.stop_ev = threading.Event(); self.thread = None; self.frames = 0; self.error = None
        self.scan_wake = threading.Event()
        self.switch_request = None
        self.scanned_switch = None
        self.input_hat = None
        self.attack_buttons = 0
        self.last_attack_input = -9.0
        self.basic_hold_started = None
        self.liberation_rescan = None
        self.scanned_liberation = None
        self.liberation_settle_until = -9.0
        self.liberation_provisional_until = -9.0
        self.region = None; self.boxes = {}; self.forte_box = None
        self.trace = open(trace_path, 'a', encoding='utf8') if trace_path else None
        self.recorder = CropRecorder(crops_dir) if crops_dir else None
        # cooldown digits via OCR decide readiness (character independent); brightness only tells a
        # charged liberation from a grey, uncharged one. ocr=False disables (tests / no model).
        self.ocr = ocr; self.cd = {k: None for k in ROIS}; self.cd_seen = {k: False for k in ROIS}; self.final = {k: Debounced(2) for k in ROIS}
        self.shots_dir = shots_dir; self.shot_due = []; self.shots = 0
        self.shot_writer = None
        self.pending_shots = collections.deque()
        self.shadow = None
        if skill_shadow and skills and skill_icons and self.trace is not None:
            try:
                from ww_skill_visual import SkillShadow
                self.shadow = SkillShadow(
                    Path(__file__).resolve().parent / 'models' / 'ww-skill-visual.json',
                    self.trace,
                    Path(trace_path).with_suffix('') if shots_dir else None,
                )
            except (OSError, ValueError, KeyError) as exc:
                self.trace.write(f'{int(time.time() * 1000)}\tshadow_error\t{exc!r}\n')
        self.pad = None; self.pad_time = -9.0; self.layout = '-'
        self.cd_last = {}; self.ready_since = {}; self.ring_val = {}; self.shot_error = None
        self.lib_badges_until = 0.0
        self.refresh_badges_after = None
        self.dpad = dpad; self.prev_hat = None; self.burst_until = -9.0; self.settle_until = -9.0; self.switches = 0
        self.provisional_until = -9.0
        self.slot = None
        self.buttons = buttons; self.hold_since = {}; self.hold_fired = set(); self.holds = 0; self.lib_color = -1.0
        self.lit_on = {}; self.lib_lit = -1.0; self.lib_disc = (0.0, 0.0)

    def _setup(self, window=None):
        if self.ocr is None and self.skills:
            try:
                from ww_ocr import CDReader
                self.ocr = CDReader()
            except Exception as exc:                      # no model: fall back to brightness only
                self.ocr = False; self.error = exc
        if window is None:
            w, h = self.cam.width, self.cam.height
        else:
            w, h = window.client_rect.width, window.client_rect.height
        self.width, self.height = w, h
        sx = sy = h / REF_H

        def sc(box, anchor='bottom_right'):
            x, y, bw, bh = box
            if w * REF_H == h * REF_W:
                # Preserve the original SDR crop rounding at 16:9.
                return int(x * sx), int(y * sy), max(4, int(bw * sx)), max(4, int(bh * sy))
            b = map_box(Rect(x, y, x + bw, y + bh), w, h, anchor)
            return b.left, b.top, max(4, b.width), max(4, b.height)

        raw_boxes = {k: sc(b) for k, b in ROIS.items()}
        raw_fb = sc(FORTE_ROI, 'hcenter')
        l, t, r, b = PAD_REGION
        raw_padb = sc((l, t, r - l, b - t))

        def to_rect(xywh):
            bx, by, bw, bh = xywh
            return clamp_rect(Rect(bx, by, bx + bw, by + bh), w, h)

        rects = {k: to_rect(v) for k, v in raw_boxes.items()}
        fb_rect = to_rect(raw_fb)
        pad_rect = to_rect(raw_padb)
        hud_rects = [rect for rect in list(rects.values()) + [pad_rect]
                     if rect.width > 0 and rect.height > 0]
        if self.bike is not None:
            for x, y, x1, y1 in HUD_BOXES.values():
                br = to_rect(sc((x, y, x1 - x, y1 - y)))
                if br.width > 0 and br.height > 0:
                    hud_rects.append(br)
        if self.skills and self.skill_icons:
            radius = PAD_RES_RING[1] + 4
            hud_rects.append(to_rect(sc((PAD_RES_X - radius, PAD_RES_Y - radius, 2 * radius, 2 * radius))))
        all_rects = list(hud_rects)
        if fb_rect.width > 0 and fb_rect.height > 0:
            all_rects.append(fb_rect)
        if all_rects:
            x0 = min(rect.left for rect in all_rects)
            y0 = min(rect.top for rect in all_rects)
            x1 = max(rect.right for rect in all_rects)
            y1 = max(rect.bottom for rect in all_rects)
            self.region = clamp_rect(Rect(x0, y0, x1, y1), w, h)
        else:
            x0 = y0 = x1 = y1 = 0
            self.region = Rect(0, 0, 0, 0)
        wgc_hud = {}
        if hud_rects:
            hud_left = min(rect.left for rect in hud_rects)
            hud_right = max(rect.right for rect in hud_rects)
            hr = clamp_rect(Rect(hud_left, y0, hud_right, y1), w, h)
            if hr.width > 0 and hr.height > 0:
                wgc_hud['hud'] = hr
        if fb_rect.width > 0 and fb_rect.height > 0:
            wgc_hud['forte'] = fb_rect
        if self._hud_buf is not None and wgc_hud != self.wgc_hud:
            # 同尺寸重排也要清掉原拼接位置，但不重新分配缓冲。
            self._hud_buf.fill(0)
        self.wgc_hud = wgc_hud
        self.boxes = {k: (rect.left - x0, rect.top - y0, rect.width, rect.height)
                      for k, rect in rects.items() if rect.width > 0 and rect.height > 0}
        self.forte_box = ((fb_rect.left - x0, fb_rect.top - y0, fb_rect.width, fb_rect.height)
                          if fb_rect.width > 0 and fb_rect.height > 0 else None)
        self.sx, self.sy, self.ox, self.oy = sx, sy, x0 - round(w - REF_W * sx), y0

    def _pad_xy(self, x, y):
        return int(x * self.sx) - self.ox, int(y * self.sy) - self.oy

    def _read_badge(self, frame, slot):
        hb, wb = int(30 * self.sy), int(42 * self.sx)
        bx, by = self._pad_xy(PAD_BADGE_X, PAD_SLOTS[slot])
        crop = frame[max(0, by - hb):by + hb, max(0, bx - wb):bx + wb, :3]
        if not self.ocr or not crop.size:
            return ''
        try:
            return self.ocr.read_gray(crop.mean(-1).astype(np.uint8))
        except Exception as exc:
            self.degraded = 'badge ' + type(exc).__name__
            self.ocr = False
            return ''

    def _pad_update(self, frame, now):
        """Read the button badges; remember where the L2 / R2 icons are."""
        if self.frame is not None:
            if self._badge_frame == self.frame.frame_id:
                return
            self._badge_frame = self.frame.frame_id
        labels = [''] * len(PAD_SLOTS)
        checked = set()
        if self.pad is not None:
            for skill in ('echo', 'liberation'):
                slot = PAD_SLOTS.index(self.pad[skill])
                labels[slot] = self._read_badge(frame, slot)
                checked.add(slot)
        # Strong L2 lookalikes with an explicit R2 fix the pair without two extra OCR calls.
        # A lone '2' needs a wider scan to check its neighbouring R1 in this frame.
        def norm(value):
            return value.upper().replace(' ', '')

        if (self.pad is None or norm(labels[PAD_SLOTS.index(self.pad['echo'])]) not in _L2_STRONG
                or norm(labels[PAD_SLOTS.index(self.pad['liberation'])]) != 'R2'):
            for slot in range(len(labels)):
                if slot not in checked:
                    labels[slot] = self._read_badge(frame, slot)
            checked.add(3)
        # 快速扫描只读 L2/R2，第四槽若亮起再补读角标。
        self._r1_badge = norm(labels[3]) if 3 in checked else None
        lay = badge_layout(labels)
        normalized = [norm(value) for value in labels]
        self.layout = '|'.join(labels)
        confirmed = context_ok = False
        if lay is not None:
            echo_lbl, lib_lbl = normalized[lay['echo']], normalized[lay['liberation']]
            next_slot = lay['liberation'] + 1
            r1_anchor = next_slot < len(normalized) and normalized[next_slot] in ('R1', 'R')
            r2_ok = lib_lbl == 'R2' or (r1_anchor and lib_lbl == '2')
            l2_ok = echo_lbl in _L2_BADGES
            l2_strong = echo_lbl in _L2_STRONG
            confirmed = r2_ok and (l2_strong or (r1_anchor and l2_ok))
            context_ok = r2_ok and l2_ok
        # 仅在校验通过后才提交新布局，防止 XX2|R2 等噪声污染 self.pad / self.pad_time 或误清 after_bike。
        if context_ok:
            self.pad = {k: PAD_SLOTS[i] for k, i in lay.items()}
            self.pad_time = now
        elif self.pad is not None and 0 <= now - self.context_seen <= WEAK_BADGE_RENEW_S:
            # 2-slot 弱角标（如 ''|''|'2'|'R2' 与 ''|''|'L2'|'2'）仅对刚确认的同槽布局短时续期，不刷新 context_seen。
            echo_idx = PAD_SLOTS.index(self.pad['echo'])
            lib_idx = PAD_SLOTS.index(self.pad['liberation'])
            e_lbl, l_lbl = normalized[echo_idx], normalized[lib_idx]
            other_conflict = any(normalized[i] in ('L2', 'R2', '12', 'I2', '|2', '22')
                                 for i in range(len(normalized)) if i not in (echo_idx, lib_idx))
            if (not other_conflict
                    and ((e_lbl in _L2_BADGES and l_lbl == 'R2')
                         or (e_lbl in _L2_STRONG and l_lbl == '2'))):
                self.pad_time = now
        self.lib_badges_until = now + 1.25 if confirmed else 0.0
        if context_ok:
            self.context_seen = now
            self._seen_pad = True
            self._badge_misses = 0
            self._last_badge_miss_at = -9.0
        elif self._badge_misses == 0 or now - self._last_badge_miss_at >= BADGE_MISS_MIN_INTERVAL:
            self._badge_misses += 1
            self._last_badge_miss_at = now
        self.context_scan = now

    def _badge_white_scale(self, frame):
        # The two confirmed button labels provide a white reference independent
        # of character art. Ignore missing, clipped, or disagreeing references.
        levels = []
        dx, dy = max(1, round(32 * self.sx)), max(1, round(20 * self.sy))
        for slot_y in self.pad.values():
            x, y = self._pad_xy(PAD_BADGE_X, slot_y)
            patch = frame[max(0, y-dy):y+dy:2, max(0, x-dx):x+dx:2, :3]
            if not patch.size:
                return 1.0
            neutral = patch.min(axis=-1)
            levels.append(float(np.percentile(neutral, 98)))
        if min(levels) < 128 or max(levels) > 240 or max(levels) - min(levels) > 12:
            return 1.0
        return sum(levels) / (len(levels) * 255)

    def _pad_wants(self, frame, now):
        """A visible countdown blocks readiness. For R2, confirm the current glyph
        promptly so short conditional liberation windows can still arm the trigger."""
        wants = {'resonance': None}
        hx, hy = int(PAD_HALF * self.sx), int(PAD_HALF * self.sy)
        confirmed = 0.0 < now < self.lib_badges_until
        white_scale = self._badge_white_scale(frame) if confirmed else 1.0
        for k, y in self.pad.items():
            if k == 'liberation' and now < self.liberation_settle_until:
                continue
            cx, cy = self._pad_xy(PAD_X, y)
            # Echo countdowns sit on a single centered row. Crop away the outer glyph
            # and highlights that can become white blobs in the OCR mask.
            text_x, text_y = hx, hy
            if k == 'echo':
                text_x, text_y = max(1, round(hx * 66 / 80)), max(1, round(hy * 22 / 80))
            self.cd[k] = self._cooldown(k, frame[max(0, cy - text_y):cy + text_y,
                                                 max(0, cx - text_x):cx + text_x])
            if self.cd[k] is not None:
                self.cd_last[k] = (now, self.cd[k])
            t_cd, v_cd = self.cd_last.get(k, (-9.0, 0.0))
            burst = now < self.burst_until
            keep = 0.25 if burst else 0.8
            if k == 'liberation':
                # Let consistent fresh glyph evidence override an old countdown.
                keep = 0.12
                ic = frame[max(0, cy - hy // 2):cy + hy // 2, max(0, cx - hx // 2):cx + hx // 2, :3]
                if ic.size:
                    b, g, r = ic.transpose(2, 0, 1)
                    self.lib_color = float((np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)).mean())
                else:
                    self.lib_color = -1.0
                self.lib_disc = disc_stats(frame, cx, cy, int(PAD_DISC * self.sx), white_scale)
                self.lib_lit = self.lib_disc[0]
                self.ring_val[k] = ring_fill(frame, cx, cy, int(PAD_RING[0] * self.sx), int(PAD_RING[1] * self.sx), white_scale)
            in_cd = self.cd[k] is not None or (now - t_cd < keep and v_cd > 0.8)
            raw = not in_cd
            switch_hold = (self._seen_pad and not in_cd and self.final[k].state is None
                           and now < self.provisional_until)
            if k == 'liberation':
                # A single missed badge scan must not drop a lit conditional R2 during
                # the next two capture ticks. Recheck the actual glyph and cooldown:
                # this carries an already-ready trigger, never arms a new one.
                if (self._seen_pad and not confirmed and not in_cd and self.final[k].state is None
                        and now < max(self.provisional_until, self.liberation_provisional_until)):
                    # 切人遮住角标不能当成“未就绪”，待新角色的可见证据裁决。
                    wants[k] = None
                    continue
                keep_lit = (self._badge_misses == 1 and self.final[k].state
                            and self.lit_on.get(k, False) and not self._menu_badge_suppressed
                            and 0 <= now - self.context_seen <= MENU_HUD_GRACE)
                raw = raw and icon_lit(*self.lib_disc, self.ring_val[k], self.lit_on.get(k, False),
                                       confirmed_badges=confirmed or keep_lit)
                white, dark = self.lib_disc
                if not raw and not in_cd and confirmed and dark >= 0.15 and white <= 0.55:
                    score = gamepad_score(frame, cx, cy, round(96 * self.sx), k)
                    raw = score is not None and score >= (0.65 if self.ring_val[k] >= 0.93 else 0.80)
                raw = bool(raw)  # NumPy glyph statistics may produce np.bool_ instead of bool.
                if not raw and switch_hold and now < self.switch_time + SWITCH_HOLD_MIN_S:
                    # 切人图标淡入短窗内无明确数字冷却时不提前判灭，等过渡帧走完再确认。
                    wants[k] = None
                    continue
                self.lit_on[k] = raw
                # Debounced already requires two frames. Keep one readiness debounce
                # for R2 instead of stacking it after another 0.4 s hold.
                wants[k] = raw
                continue
            if switch_hold and not confirmed:
                # 切人遮住角标时声骸同样待裁决，不发假就绪也不误关扳机。
                self.ready_since[k] = None
                wants[k] = None
                continue
            if raw and confirmed:
                white, dark = disc_stats(frame, cx, cy, int(PAD_DISC * self.sx), white_scale)
                if white < 0.02 and dark >= 0.23:
                    score = gamepad_score(frame, cx, cy, round(96 * self.sx), k)
                    if score is not None and score < 0.50:
                        raw = False
            if not raw and switch_hold and now < self.switch_time + SWITCH_HOLD_MIN_S:
                self.ready_since[k] = None
                wants[k] = None
                continue
            if raw:
                self.ready_since[k] = self.ready_since.get(k) or now
                held = now - self.ready_since[k] >= (0.05 if burst else 0.4)
                wants[k] = True if held else (self.final[k].state if burst else False)
            else:
                self.ready_since[k] = None; wants[k] = False
        return wants

    def _extra_obs(self, frame, now, key, x, y, disc, ring, scale):
        cx, cy = self._pad_xy(x, y)
        r = max(1, round(disc*self.sy))
        white, dark = disc_stats(frame, cx, cy, r, scale)
        if white < .10 or white > .60 or dark < .18:
            return white, dark, 0., 0., None, False
        col, hi = resonance_ring_stats(frame, cx, cy, max(1, round(ring[0]*self.sy)),
                                       max(2, round(ring[1]*self.sy)), scale)
        hy = max(1, round(22*self.sy))
        cd = self._cooldown(key, frame[cy-hy:cy+hy, cx-r:cx+r]) is not None
        sig = icon_signature(frame, cx, cy, r) if key == 'pad_resonance' and not cd else None
        return white, dark, col, hi, sig, cd

    def _read_extra_skills(self, frame, now, frame_key):
        track = self.extra_skills
        if track.last_frame == frame_key:
            return
        track.last_frame = frame_key
        scale = self._badge_white_scale(frame) if now < self.lib_badges_until else 1.
        obs = self._extra_obs(frame, now, 'pad_resonance', PAD_RES_X, PAD_RES_Y,
                              PAD_RES_DISC, PAD_RES_RING, scale)
        track.resonance(now, self.switch_time, obs, self.last_press.get('E', -99.), self.events)
        lit = False
        if self.pad.get('liberation') == PAD_SLOTS[2]:
            white, dark, col, hi, _, cd = self._extra_obs(frame, now, 'pad_special', PAD_X,
                                                          PAD_SLOTS[3], PAD_DISC, PAD_RING, scale)
            lit = not cd and .12 <= white <= .60 and dark >= .20 and (col >= .28 or hi >= .12)
            if lit and self._r1_badge is None:
                self._r1_badge = self._read_badge(frame, 3).upper().replace(' ', '')
            lit = lit and self._r1_badge in ('R1', 'R')
        track.special(now, self.switch_time, lit, self.last_press.get('R1', -99.), self.events)

    def cinematic_active(self, now):
        return now < self._liberation_cinematic_until and not self._menu_open(now)

    def _cinematic_press(self, now):
        stamp = self._armed_lib_press
        return (stamp > max(self.switch_time, self.last_cast['liberation'])
                and 0 <= now-stamp <= PAD_CAST_WINDOW and self._seen_pad
                and not self._switch_pending(now) and self.left_since is None
                and not self._menu_badge_suppressed and self._last_mech_mode == 'other'
                and not self.after_bike)

    def _cast(self, k, now):
        press = self.last_press[SIDE_OF[k]]
        window = PAD_CAST_WINDOW if k == 'liberation' and press == self._armed_lib_press else CAST_WINDOW
        if press > self.last_cast[k] and 0 <= now - press <= window:
            self.last_cast[k] = press
            if k == 'liberation':
                self._liberation_cinematic_until = now + LIBERATION_CINEMATIC_S
                if self.skill_icons and self.cfg.get('ww_freeze_compensation'):
                    self.freeze.cast(now)
            self.events.append(('ww', k, 'cast'))

    def step(self, frame, now, frame_id=None):
        """Process one captured region (BGRA). Public for tests."""
        self._skill_frame_key = frame_id if frame_id is not None else now
        l2, r2 = self.inputs()
        presses = {}
        if self.trigger_presses is not None or any(self.physical_presses):
            stamps = self.trigger_presses() if self.trigger_presses is not None else self.physical_presses
            for i, side in enumerate(('L', 'R')):
                stamp = stamps[i]
                if stamp is None or stamp == self.seen_presses[i] or stamp > now:
                    continue
                self.seen_presses[i] = stamp
                if now - stamp <= (PAD_CAST_WINDOW if side == 'R' else CAST_WINDOW):
                    presses[side] = stamp
        self.last_frame = now
        with self._input_lock:
            cur_input_hat = self.input_hat
        hat = self.dpad() if self.dpad is not None else cur_input_hat
        previous_hat, self.prev_hat = self.prev_hat, hat
        if self.dpad is not None and hat != cur_input_hat and (hat == 6 or cur_input_hat == 6):
            self.notify_hat(hat, now)
        self.visual_menu = False
        if self._menu_open(now) or self._switch_pending(now):
            self._liberation_cinematic_until = -9.0
        rstamp = presses.get('R')
        if rstamp is None and self.trigger_presses is None and self.prev_in['R'] <= .5 < r2:
            rstamp = now
        if (rstamp is not None and self._seen_pad and self.pad and self.skill_icons
                and self.final['liberation'].state and self.left_since is None
                and not self._menu_badge_suppressed and not self.after_bike
                and self._last_mech_mode == 'other' and self.context_seen - .35 <= rstamp <= self.context_seen + MENU_HUD_GRACE):
            self._armed_lib_press = rstamp
        if frame is not None and not frame[::8, ::8, :3].any():
            cast = self._cinematic_press(now)
            stamp = self._armed_lib_press
            self._expire_mech(now)
            self._inactive(preserve_mech=True, now=now)
            if cast:
                self._armed_lib_press = self.last_press['R'] = stamp
                self._cast('liberation', now)
            self.prev_in.update(L=l2, R=r2)
            self.frames += 1
            return
        if self.blank_frame:
            self.refresh_badges_after = now
            self.blank_frame = False
        hidden = False
        if frame is not None and (self.menu_guard or (self.skill_icons and self.cfg.get('ww_freeze_compensation'))):
            hidden = self._hidden(frame)
            if hidden and self._cinematic_press(now) and self.final['liberation'].state:
                self.last_press['R'] = self._armed_lib_press
                self._cast('liberation', now)
                # 播片首帧不是菜单；实际轮盘仍由物理按键单独处理。
                self.visual_menu = False
            if self.menu_guard and self.freeze.start is None and now > self.freeze.candidate:
                self.visual_menu = hidden and self.frame is not None and not self.cinematic_active(now)
        menu = self._menu_open(now)
        if self.menu_guard and self.cinematic_active(now):
            self._menu_badge_suppressed = False
        menu_suppressed = getattr(self, '_menu_badge_suppressed', False)
        next_scene = Scene.MENU_SUPPRESSED if (self.menu_guard and (menu or menu_suppressed)) else Scene.EXPLORE
        mech = getattr(self, 'mech', None)
        mech_mode = 'other'
        raw_mech = getattr(mech, 'state', None)
        candidate = isinstance(raw_mech, tuple) and raw_mech[0] != 'other' and now < raw_mech[1]
        pad = getattr(self, 'pad', None)
        stable_pad = (pad is not None and getattr(self, 'ocr', False) and getattr(self, '_seen_pad', False)
                      and 0 <= now - getattr(self, 'pad_time', -9.0) < 2.0
                      and 0 <= now - getattr(self, 'context_seen', -9.0) <= .5
                      and not getattr(self, '_badge_misses', 0) and now < getattr(self, 'lib_badges_until', 0.0)
                      and getattr(self, '_last_mech_mode', 'other') == getattr(self, '_last_bike_mode', 'other') == 'other'
                      and not candidate and not self.after_bike and not hidden and not menu
                      and not menu_suppressed and not self._burst_scan(now))
        probe = not stable_pad or now >= getattr(self, '_next_vehicle_probe', 0.0)
        if probe:
            self._next_vehicle_probe = now + VEHICLE_PROBE_S
        if mech is not None and not (menu or menu_suppressed):
            try:
                if probe:
                    mech.update(frame, self._pad_xy, now, frame_id)
                mech_mode, _ = mech.current(now)
                for ev in mech.poll_events():
                    self._mech_events.append(ev)
            except Exception as exc:
                self.degraded = 'mech ' + type(exc).__name__
                mech.reset()
                mech_mode = 'other'
        elif mech is not None:
            mech.reset()
            self._mech_events.clear()
        if mech is not None and mech_mode != self._last_mech_mode:
            self._last_mech_mode = mech_mode
            if self.trace is not None:
                self.trace.write(f'{int(time.time() * 1000)}\tmech\t{mech_mode}\n')
                self.trace.flush()
        if mech_mode != 'other':
            # 隧铠激活时抑制普通角色技能状态与普通施法事件，防止 L2/R2/R1 误识别。
            if self.bike is not None:
                self.bike.reset()
            self._reset_detectors()
            self.context_seen = self.context_scan = -9.0
            self._badge_misses = 0
            self._last_badge_miss_at = -9.0
            self._menu_badge_suppressed = False
            self.pad = None
            self.pad_time = -9.0
            self.cd_last.clear()
            self.cd = dict.fromkeys(ROIS)
            self.cd_seen = dict.fromkeys(ROIS, False)
            self.ready_since.clear()
            self.lib_badges_until = 0.0
            self.lit_on.clear()
            self.pre_press.clear()
            self.forte = ForteState()
            self.icons = {k: IconState() for k in ROIS}
            self.final = {k: Debounced(2) for k in ROIS}
            self.events.clear()
            self.settle_presses.clear()
            self.after_bike = False
            self.basic_hold_started = None
            self.scanned_liberation = self.liberation_rescan
            self.liberation_provisional_until = self.provisional_until = -9.
            self._ult_frozen = False
            self.scene = Scene.EXPLORE
            self.prev_in.update(L=l2, R=r2)
            self.last_press.update(L=-9.0, R=-9.0)
            self.frames += 1
            return
        if menu_suppressed and self.bike is not None:
            self.bike.reset()
        if (self.bike is not None and not menu_suppressed) or menu:
            with self._input_lock:
                left_since = self.left_since
                menu_epoch = self._menu_epoch
            if self.bike is not None and self._seen_menu != menu_epoch:
                self.bike.reset()
                self._seen_menu = menu_epoch
            if menu:
                if left_since is not None and now - left_since >= HOLD_S:
                    with self._input_lock:
                        if self._seen_menu == self._menu_epoch:
                            self._menu_epoch += 1
                        menu_epoch = self._menu_epoch
                if self.bike is not None:
                    self.bike.reset()
                    self._seen_menu = menu_epoch
                mode = MENU_SUPPRESSED
            elif left_since is not None:
                # 短按 hat==6 未达长按阈值：阻止新摩托切换进入，但不打断已在摩托态的短按切人。
                cur_mode = self.bike.state[0] if self.bike is not None else 'other'
                mode = cur_mode if cur_mode not in ('other', 'unknown', MENU_SUPPRESSED) else 'other'
            else:
                try:
                    if probe:
                        self.bike.update(frame, self._pad_xy, now, frame_id)
                    mode, _ = self.bike.state
                except Exception as exc:
                    self.degraded = 'bike ' + type(exc).__name__
                    self.bike.reset()
                    mode = 'other'
            previous_mode, self._last_bike_mode = self._last_bike_mode, mode
            if mode != previous_mode and self.trace is not None:
                self.trace.write(f'{int(time.time() * 1000)}\tbike\t{mode}\n')
                self.trace.flush()
            if mode != 'other':
                next_scene = classify(menu=menu, bike=True)
                self._reset_detectors()
                self.context_seen = self.context_scan = -9.0
                self._badge_misses = 0
                self._last_badge_miss_at = -9.0
                self._menu_badge_suppressed = False
                self.settle_presses.clear()
                self.input_log.clear()
                self.scanned_switch = self.switch_request
                self.scanned_liberation = self.liberation_rescan
                self.liberation_provisional_until = -9.0
                self.basic_hold_started = None
                self.provisional_until = -9.0
                if not self.after_bike:
                    self.pad = None
                    self.pad_time = -9.0
                    self.cd_last.clear()
                    self.cd = dict.fromkeys(ROIS)
                    self.cd_seen = dict.fromkeys(ROIS, False)
                    self.shot_due.clear()
                    self.ready_since.clear()
                    self.lib_badges_until = 0.0
                    self.lit_on.clear()
                    self.pre_press.clear()
                    self.forte = ForteState()
                    self.icons = {k: IconState() for k in ROIS}
                    self.final = {k: Debounced(2) for k in ROIS}
                    self.events.clear()
                self.after_bike = True
                self.prev_in.update(L=l2, R=r2)
                self.last_press.update(L=-9.0, R=-9.0)
                self._ult_frozen = False
                self.scene = next_scene
                self.frames += 1
                return
        if self.skill_icons and self.cfg.get('ww_freeze_compensation') and self._frozen(frame, now, hidden):
            if not self.freeze.expired:
                self._ult_frozen = True
                self.scene = Scene.ULT_FREEZE
            self.prev_in.update(L=l2, R=r2)
            self.frames += 1
            return
        if not self.skills:
            self.after_bike = False
            self._ult_frozen = False
            self.scene = next_scene
            self.frames += 1
            return
        if self.after_bike:
            if not self.ocr:
                # With no badge reader, resume the usual brightness-only path.
                self.after_bike = False
            elif self._seen_pad or self.frames % 3 == 0:
                self._pad_update(frame, now)
                self.after_bike = self.pad is None
            if self.after_bike:
                self.scanned_switch = self.switch_request
                self.scanned_liberation = self.liberation_rescan
                self.prev_in.update(L=l2, R=r2)
                self._ult_frozen = False
                self.scene = next_scene
                self.frames += 1
                return
        if not self.skill_icons:
            if self.ocr and now - self.context_scan >= 0.18:
                self._pad_update(frame, now)
            # Input arrives at HID rate. Keep each edge in order, even when
            # two R2 presses straddle a switch between captured frames.
            if self.trace is not None:
                wrote = False
                while self.input_log and self.input_log[0][0] <= now:
                    stamp, control = self.input_log.popleft()
                    if now - self.context_seen <= CONTROL_HUD_GRACE and now - stamp <= CAST_WINDOW:
                        self.trace.write(f'{int((time.time() - (now - stamp)) * 1000)}\tinput\t{control}\t{stamp:.6f}\n')
                        wrote = True
                if wrote:
                    self.trace.flush()
            self.scanned_switch = self.switch_request
            self.scanned_liberation = self.liberation_rescan
            self._ult_frozen = False
            self.scene = (Scene.MENU_SUPPRESSED if (self.menu_guard and self._menu_badge_suppressed and self.context_seen != now)
                          else Scene.EXPLORE)
            self.frames += 1
            return
        request = self.switch_request
        if request is not None and request is not self.scanned_switch:
            switch_hat, pressed_at = request
            if now - pressed_at <= BURST_S:
                self._on_switch(switch_hat, now, pressed_at)
            self.scanned_switch = request
        elif self.dpad is not None and hat in (0, 2) and hat != previous_hat:
            self._on_switch(hat, now, now)
        rescan = self.liberation_rescan
        if rescan is not None and rescan is not self.scanned_liberation:
            if not self._known_liberation_cd(now):
                self._reset_skill('liberation', keep_cd=True)
                self.pre_press.pop('liberation', None)
                self.liberation_settle_until = rescan + SETTLE_S
                self.refresh_badges_after = max(self.settle_until, self.liberation_settle_until)
                self.liberation_provisional_until = rescan + BURST_S
                self.burst_until = max(self.burst_until, now + BURST_S)
            self.scanned_liberation = rescan
        if self.trigger_presses is None:
            for side, value in (('L', l2), ('R', r2)):
                if side not in presses and self.prev_in[side] <= 0.5 < value:
                    presses[side] = now
        presses = {side: stamp for side, stamp in presses.items() if stamp >= self.switch_time}
        if now < self.settle_until:
            self.settle_presses.update(presses)
            # Never cache cooldowns from the outgoing character during the animation.
            self.prev_in.update(L=l2, R=r2)
            self._ult_frozen = False
            self.scene = next_scene
            self.frames += 1
            return
        if self.settle_presses:
            presses = {**{s: t for s, t in self.settle_presses.items() if now - t <= CAST_WINDOW}, **presses}
            self.settle_presses.clear()
        self._read_skills(frame, now, l2, r2, presses)
        self._ult_frozen = False
        self.scene = (Scene.MENU_SUPPRESSED if (self.menu_guard and self._menu_badge_suppressed and self.context_seen != now)
                      else Scene.EXPLORE)

    def _on_switch(self, hat, now, pressed_at):
        self.concerto = Concerto()
        self.extra_skills = _PadExtraSkills()
        self._armed_lib_press = -99.
        self.freeze.reset()
        self._liberation_cinematic_until = -9.0
        self.switch_time = pressed_at
        self.settle_presses.clear()
        self.switches += 1
        self.burst_until = pressed_at + BURST_S; self.settle_until = now + SETTLE_S
        self.provisional_until = pressed_at + BURST_S
        self.refresh_badges_after = self.settle_until
        self.slot = hat
        self.forte = ForteState()
        for skill in SWITCH_SKILLS:
            self._reset_skill(skill)
        self.lib_badges_until = 0.0
        self.last_press.update(L=-9.0, R=-9.0)
        self.pre_press.clear()
        self.pad_time = max(self.pad_time, now - 1.0)                # keep the known HUD layout during the burst
        if self.trace is not None:
            self.trace.write(f'{int(time.time() * 1000)}\tswitch\that={hat}\n')

    def _reset_skill(self, skill, *, keep_cd=False):
        self.final[skill] = Debounced(2)
        self.icons[skill].ready = None
        self.icons[skill].pending = 0
        if not keep_cd:
            self.cd[skill] = None
            self.cd_last.pop(skill, None)
        self.ready_since.pop(skill, None)
        self.lit_on.pop(skill, None)

    def _read_skills(self, frame, now, l2, r2, presses):
        self._holds(now)
        for side, val in (('L', l2), ('R', r2)):
            if side in presses:
                self.last_press[side] = presses[side]
                k = 'liberation' if side == 'R' else 'echo'
                self.pre_press[k] = self.icons[k].value
            self.prev_in[side] = val
        if self.recorder is not None and self.forte_box is not None:
            self.recorder.add(frame, self.boxes, self.forte_box, l2, r2)
        refresh = self.refresh_badges_after is not None and now >= self.refresh_badges_after
        # 物理 E 按下后，不能用菜单切入前的角标确认图标消失。
        e_press = self.last_press.get('E', -99.)
        verify_e = self.extra_skills.ready and self.context_scan < e_press <= now
        if now >= self.burst_until:
            self._retry_badge_frame = None
        retry = self._retry_badge_frame
        cadence = (self.frames >= retry if retry is not None else
                   (now - self.context_scan >= BADGE_SCAN_INTERVAL or self.frames % 5 == 0))
        badge_due = refresh or verify_e or self._menu_badge_suppressed or cadence
        if self.ocr and self.skill_icons and badge_due:
            self._pad_update(frame, now)
            if refresh or retry is not None:
                self._retry_badge_frame = (self.frames + 2 if now >= self.lib_badges_until
                                           and now < self.burst_until else None)
                self.refresh_badges_after = None
        pad_on = bool(self.ocr) and self.pad is not None and now - self.pad_time < 2.0
        pad_wants = self._pad_wants(frame, now) if pad_on else None
        if (pad_on and not self._badge_misses and now < self.lib_badges_until
                and not self._menu_badge_suppressed and not self.visual_menu
                and self.left_since is None and 0 <= now-self.context_seen <= MENU_HUD_GRACE):
            self._read_extra_skills(frame, now, self.frame.frame_id if self.frame is not None else (
                self._skill_frame_key if self._skill_frame_key is not None else now))
        else:
            self.extra_skills = _PadExtraSkills()
        if (pad_on and self.final['liberation'].state and self._cinematic_press(now)
                and (0 <= self.lib_lit < .06 or (self.context_scan == now
                and self.context_seen != now and not any(ch.isalnum() for ch in self.layout)))):
            self.last_press['R'] = self._armed_lib_press
            self._cast('liberation', now)
        settling_liberation = now < self.liberation_settle_until
        bright = {}
        for k, (x, y, w, h) in self.boxes.items():
            crop = frame[y:y + h, x:x + w]
            bright[k] = body_brightness(crop)
            if k == 'liberation' and settling_liberation:
                continue
            self.icons[k].update(bright[k])
            if self.ocr and self.frames % 1 == 0 and not pad_on:   # keyboard HUD: OCR at 10 Hz
                self.cd[k] = self._cooldown(k, crop)
                if self.cd[k] is not None:
                    self.cd_seen[k] = True
                    self.cd_last[k] = (now, self.cd[k])
        hud_hidden = max(bright.values()) < 15                 # menus / cutscenes: skill bar not drawn
        if hud_hidden and not pad_on:
            # A disappearing skill bar darkens every icon, even during a real press.
            self.pre_press.clear()
            self.last_press.update(L=-9.0, R=-9.0)
        flips = {}
        for k in ROIS:
            if k == 'liberation' and settling_liberation:
                continue
            if pad_on:
                want = pad_wants.get(k)
            elif hud_hidden:
                want = None
            elif self.ocr:
                # 'no countdown' only means ready once a countdown was actually read in this box: proves
                # the box sits on the skill icon (wrong HUD layout -> never ready instead of always)
                want = (self.cd[k] is None) if self.cd_seen[k] else None
                if want and k == 'liberation' and self.icons[k].ready is False:
                    want = False                               # no countdown but grey: energy not full
            else:
                want = self.icons[k].ready
            f = self.final[k].update(want)
            if f is not None:
                flips[k] = f
        if self.shadow is not None and pad_on and now >= self.settle_until and now < self.lib_badges_until:
            for skill, slot_y in self.pad.items():
                if skill == 'liberation' and settling_liberation:
                    continue
                cx, cy = self._pad_xy(PAD_X, slot_y)
                self.shadow.sample(frame, cx, cy, int(round(96 * self.sx)), skill,
                                   self.final[skill].state, self.cd[skill] is not None, layout='gamepad')

        # 缺失的分块表示“未知”，不能把拼接缓冲的零值当作能量释放。
        missing_forte = (self.frame is not None and self.frame.backend == 'wgc'
                         and 'forte' not in self.frame.regions and 'hud' in self.frame.regions
                         and self.frame.regions['hud'].shape[:2] != (self.region.height, self.region.width))
        if self.forte_box is not None and not missing_forte:
            x, y, w, h = self.forte_box
            fy = luminance(frame[y:y + h, x:x + w])
            forte_ev = self.forte.update(float((fy > 225).mean()), now)
        else:
            forte_ev = False
        # several icons flipping the same way in one frame = HUD shown / hidden, not a skill
        if not (len(flips) >= 2 and len(set(flips.values())) == 1):
            for k, ready in flips.items():
                if ready:
                    self.events.append(('ww', k, 'ready'))
                elif SIDE_OF.get(k) and now - self.last_press[SIDE_OF[k]] <= CAST_WINDOW:
                    # 严禁仅因角标 TTL 过期导致 R2 消失就伪造 liberation cast 并进入 ULT_FREEZE。
                    if k == 'liberation' and pad_on and now >= self.lib_badges_until and self.cd.get('liberation') is None:
                        continue
                    self._cast(k, now)
            # A HUD transition can empty the highlighted pixels without an attack.
            if forte_ev and not flips and (self.buttons is None or (
                    0.0 <= now - self.last_attack_input <= CAST_WINDOW
                    and (now < self.lib_badges_until if pad_on else not hud_hidden))):
                self.events.append(('ww', 'forte', forte_ev))
        # Two distinct fast presses can land in one capture. Require both
        # forwarded edges and a confirmed gamepad HUD before accepting both falls.
        if (all(flips.get(k) is False for k in SWITCH_SKILLS) and now < self.lib_badges_until
                and all(0 <= now - self.last_press[SIDE_OF[k]] <= CAST_WINDOW for k in SWITCH_SKILLS)):
            for skill in SWITCH_SKILLS:
                self._cast(skill, now)
        # validation snapshots: the full-resolution skill row at a press and 0.5 s later
        if self.shots_dir and self.shots < 300:
            for side in presses:
                if self.last_press[side] == presses[side]:
                    self.shot_due += [(now, side, 'press'), (now + 0.5, side, 'after')]
            for k, ready in flips.items():                     # also each ready / not-ready change: the HUD at that moment
                if k in ('liberation', 'echo') and len(self.shot_due) < 6:
                    self.shot_due.append((now, k[:3], 'on' if ready else 'off'))
            due = [d for d in self.shot_due if d[0] <= now]
            self.shot_due = [d for d in self.shot_due if d[0] > now]
            for _t, side, tag in due[:2]:
                self._snapshot(frame, f'{side}-{tag}')
        # safety net: a hard drop right after the press is a cast even if 'ready' was missed
        for k, side in SIDE_OF.items():
            st = self.icons[k]; sp = st.span()
            if sp and not pad_on and k in self.pre_press and now - self.last_press[side] <= CAST_WINDOW:
                if self.pre_press[k] - st.value > 0.45 * sp:
                    self._cast(k, now); del self.pre_press[k]
        self.frames += 1
        if self.trace is not None and self.frames % 4 == 0:     # 5 lines/s: values, threshold, state
            ms = int(time.time() * 1000)
            self.trace.write(f'{ms}\tstate\t' + '\t'.join(
                f'{k}={s.value:.1f}/{(s.lo or 0):.1f}-{(s.hi or 0):.1f}/{s.ready}/cd={self.cd[k]}/final={self.final[k].state}'
                for k, s in self.icons.items())
                + f'\tforte={self.forte.value:.3f}\tL2={l2:.2f}\tR2={r2:.2f}\tpad={self.pad if pad_on else None}\tbadges={self.layout}'
                + f'\tring={self.ring_val.get("liberation", -1):.2f}\tpadcd={self.cd.get("echo")}/{self.cd.get("liberation")}'
                + f'\tlibcol={self.lib_color:.1f}\tliblit={self.lib_lit:.4f}\tburst={int(now < self.burst_until)}\n')
            if self.mem is not None and self.frames % 200 == 0:
                self.trace.write(f'{ms}\tmem\t{self.mem()}\n')
        if self.trace is not None and (flips or forte_ev):
            self.trace.write(f'{int(time.time() * 1000)}\tflip\t{flips} forte={forte_ev}\n')
            self.trace.flush()

    @staticmethod
    def _save_snapshot(path, rgb):
        from PIL import Image
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.fromarray(rgb).save(path)

    def _collect_shots(self):
        while self.pending_shots and self.pending_shots[0].done():
            error = self.pending_shots.popleft().exception()
            if error is not None and self.shot_error is None:
                self.shot_error = repr(error)
                if self.trace is not None:
                    self.trace.write(f'{int(time.time() * 1000)}\tshot_error\t{self.shot_error}\n')

    def _snapshot(self, frame, tag):
        if not self.shots_dir or self.stop_ev.is_set():
            return
        self._collect_shots()
        if len(self.pending_shots) >= 2 or self.shots >= 300:
            return
        if self.shot_writer is None:
            self.shot_writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix='WW-snapshot')
        cds = '_'.join(f'{k[:3]}{self.cd[k] if self.cd[k] is not None else "-"}' for k in ROIS)
        name = f'{time.strftime("%H%M%S")}-{self.shots:03d}-{tag}-{cds}.png'
        # DXcam can reuse its capture buffer before PNG encoding finishes.
        rgb = frame[..., 2::-1].copy()
        self.pending_shots.append(self.shot_writer.submit(self._save_snapshot, Path(self.shots_dir) / name, rgb))
        self.shots += 1

    def _reset_detectors(self):
        self.extra_skills = _PadExtraSkills()
        self._armed_lib_press = -99.
        self.concerto = Concerto()
        self.boss, self.enemy = Presence(), Presence()
        self.freeze.reset()

    def _expire_mech(self, now):
        if self.mech is not None:
            self.mech.expire_if_lost(now)
            self._mech_events.extend(self.mech.poll_events())

    def _inactive(self, *, preserve_mech=False, now=None):
        keep_cast = preserve_mech and now is not None and self.cinematic_active(now)
        if not keep_cast:
            self._liberation_cinematic_until = -9.0
            self.events.clear()
        self._ult_frozen = False
        self.scene = Scene.INACTIVE
        self.visual_menu = self.after_bike = False
        self.blank_frame = True
        self._next_vehicle_probe = -9.
        self._retry_badge_frame = None
        self._seen_pad = False
        self.context_seen = self.context_scan = self.pad_time = -9.
        self._badge_misses = 0
        self._last_badge_miss_at = -9.0
        self._menu_badge_suppressed = False
        self._last_mech_mode = 'other'
        if not preserve_mech:
            self._mech_events.clear()
            if self.mech is not None:
                self.mech.reset()
        self.provisional_until = self.liberation_provisional_until = self.burst_until = -9.
        self.settle_until = self.liberation_settle_until = -9.
        self.scanned_switch = self.switch_request
        self.scanned_liberation = self.liberation_rescan
        self.settle_presses.clear()
        self.input_log.clear()
        self.pre_press.clear()
        self.last_press.update(L=-9., R=-9.)
        self.pad = None
        self.lib_badges_until = 0.
        self.basic_hold_started = None
        self.forte = ForteState()
        for skill in ROIS:
            self._reset_skill(skill)
            self.icons[skill] = IconState()
            self.cd_seen[skill] = False
        if self.bike is not None:
            self.bike.reset()
        self._reset_detectors()

    def _hidden(self, frame):
        # Sample both the skill row and gamepad column. Flat panels and
        # fades alone cannot confirm a cast.
        def compute():
            x, y = self._pad_xy(*PAD_REGION[:2])
            pad = frame[max(0, y)::4, max(0, x)::4, :3]
            if pad.size and np.ptp(pad.max(-1)) >= 32:
                return False
            return bool(self.boxes) and all(np.ptp(frame[t:t+h:4, l:l+w:4, :3].max(-1)) < 32
                       for l, t, w, h in self.boxes.values())
        return self.frame.feature('hidden', compute) if self.frame else compute()

    def _frozen(self, frame, now, hidden):
        freeze = self.freeze
        if freeze.start is None and now > freeze.candidate:
            return False
        elapsed = freeze.elapsed(now)
        countdown = None
        if self.ocr and self.skill_icons:
            if self.pad and self._seen_pad and self.frame is not None:
                self._pad_update(frame, now)
                hidden |= self.context_seen != now
            if self.pad:
                cx, cy = self._pad_xy(PAD_X, self.pad['liberation'])
                r = int(PAD_HALF * self.sy)
                crop = frame[cy-r:cy+r, cx-r:cx+r]
            elif 'liberation' in self.boxes:
                x, y, w, h = self.boxes['liberation']
                crop = frame[y:y+h, x:x+w]
            else:
                crop = None
            countdown = self._cooldown('liberation', crop) if crop is not None and crop.size else None
        if freeze.update(now, hidden, countdown):
            return True
        if freeze.expired:
            self._inactive()
            return True
        if elapsed:
            for k, (stamp, value) in self.cd_last.items():
                self.cd_last[k] = stamp + elapsed, value
            self.refresh_badges_after = now
        if countdown is not None:
            self.cd_last['liberation'] = now, countdown
            self.final['liberation'].state = False
        return False

    def _cooldown(self, key, crop):
        if not self.ocr:
            return None
        try:
            if self.frame is None:
                return self.ocr.cooldown(crop)
            return self.frame.feature(('cd', key), lambda: self.ocr.cooldown(crop))
        except Exception as exc:
            self.ocr = False
            self.degraded = 'OCR ' + type(exc).__name__
            raise

    def _detect(self, ctx):
        if (self.scene != Scene.EXPLORE or self.left_since is not None or self.after_bike
                or ctx.timestamp < self.settle_until):
            if self.cfg.get('ww_concerto_fx'):
                self.concerto.update(ctx.frame_id, 0, visible=False)
            return
        tiles, now, fid = ctx.regions, ctx.timestamp, ctx.frame_id
        if 'boss' in tiles and self.cfg.get('ww_combat_detection'):
            try:
                boss = ctx.feature('boss', lambda: health_bar(tiles['boss'], True, self.sy))
                entered = self.boss.update(fid, now, boss)
                if entered and self.cfg.get('ww_boss_fx'):
                    self.events.append(('ww', 'boss_enter', 'enter'))
                enemy = None
                if 'enemy' in tiles:
                    scale = tiles['enemy'].shape[0] / ENEMY.height
                    enemy = ctx.feature('enemy', lambda: health_bar(tiles['enemy'], False, scale))
                    self.next_enemy = now + .24
                self.enemy.update(fid, now, enemy)
                self.scene = classify(combat=self.boss.active or self.enemy.active)
            except Exception as exc:
                self.degraded = 'combat ' + type(exc).__name__
                self.boss, self.enemy = Presence(), Presence()
        if self.cfg.get('ww_concerto_fx'):
            try:
                tile = tiles.get('concerto')
                visible = tile is not None and tile.size > 0 and tile[..., :3].max() >= 24
                score = ctx.feature('ring', lambda: ring_score(tile)) if visible else 0
                if self.concerto.update(fid, score, visible=visible):
                    self.events.append(('ww', 'concerto_ready', 'ready'))
            except Exception as exc:
                self.degraded = 'concerto ' + type(exc).__name__
                self.concerto = Concerto()

    def _bound(self, w):
        return (w.valid and w.foreground and w.hwnd
                and (not self.cfg.get('ww_window_guard', True) or self.hwnd in (None, w.hwnd)))

    def _tick(self, now):
        w = self.tracker.poll()
        if not self._bound(w):
            self._inactive()
            self.capture.close()
            self.window = None
            return
        if self.window != w:
            self._inactive()
            self.capture.close()
            loading_ocr = self.ocr is None and self.skills
            self._setup(w)
            if loading_ocr and (self.stop_ev.is_set() or self.tracker.poll() != w):
                self.window = None
                return
            self.window = w
        if self.region.width <= 0 or self.region.height <= 0:
            self._inactive()
            return
        boxes = {'hud': self.region}
        burst = self._burst_scan(now)
        if self._menu_open(now):
            self._liberation_cinematic_until = -9.0
        elif not burst:
            boxes.update(detector_boxes(self.width, self.height, self.cfg.get('ww_concerto_fx'),
                                        self.cfg.get('ww_combat_detection'), now >= self.next_enemy))
        ctx = self.capture.grab(w, boxes, now, wgc_hud=self.wgc_hud)
        if self.stop_ev.is_set():
            return
        self._expire_mech(now)
        if ctx is None:
            if self.last_frame is None or now - self.last_frame >= SKILL_HUD_TTL:
                self._inactive(preserve_mech=True, now=now)
            return
        if ctx.generation != w.generation or self.tracker.poll() != w:
            self._inactive()
            self.capture.close()
            self.window = None
            return
        if ctx.frame_id <= self._frame_id:
            return
        if 'hud' not in ctx.regions:
            return
        self._frame_id = ctx.frame_id
        self.frame = ctx
        try:
            hud = ctx.regions['hud']
            shape = (self.region.height, self.region.width, hud.shape[2])
            if self.forte_box is not None and ('forte' in ctx.regions
                    or (ctx.backend == 'wgc' and hud.shape[:2] != shape[:2])):
                # 拼接缓冲只供当前视觉线程使用；快照和采样记录各自持有副本。
                if self._hud_buf is None or self._hud_buf.shape != shape:
                    self._hud_buf = np.zeros(shape, np.uint8)
                image = self._hud_buf
                x, y, fw, fh = self.forte_box
                if 'forte' not in ctx.regions:
                    image[y:y+fh, x:x+fw] = 0
                hud_rect = self.wgc_hud.get('hud', self.region)
                hx = max(0, hud_rect.left - self.region.left)
                hy = max(0, hud_rect.top - self.region.top)
                image[hy:hy+hud.shape[0], hx:hx+hud.shape[1]] = hud
                if 'forte' in ctx.regions:
                    image[y:y+fh, x:x+fw] = ctx.regions['forte']
                hud = image
            self.step(hud, now, ctx.frame_id)
            grace = MENU_HUD_GRACE if self.skill_icons else CONTROL_HUD_GRACE
            need_misses = MENU_BADGE_MISSES if self.skill_icons else 1
            if self.cinematic_active(now):
                self._menu_badge_suppressed = False
            elif self.menu_guard and self._menu_badge_suppressed:
                if self.context_seen == now:
                    self._menu_badge_suppressed = False
                    self.visual_menu = False
                    self.scene = Scene.EXPLORE
                else:
                    self.scene = Scene.MENU_SUPPRESSED
                    self.visual_menu = True
                    self.events.clear()
            elif (self.menu_guard and self.scene == Scene.EXPLORE and self._seen_pad and self.ocr
                    and self._badge_misses >= need_misses and now - self.context_seen > grace
                    and now >= self.settle_until):
                # A textured menu can hide all previously confirmed controller badges.
                self._menu_badge_suppressed = True
                self.visual_menu = True
                self.scene = Scene.MENU_SUPPRESSED
                self.events.clear()
                self._reset_detectors()
                if self.bike is not None:
                    self.bike.reset()
                if self.mech is not None:
                    self.mech.reset()
            if not burst or self.scene != Scene.EXPLORE:
                self._detect(ctx)
            elif self.cfg.get('ww_combat_detection') and (self.boss.active or self.enemy.active):
                self.scene = Scene.COMBAT
        finally:
            self.frame = None

    def _publish(self):
        c = self.capture
        self.status = dict(backend=c.backend, hdr=c.is_hdr, nits=c.nits, renodx=c.renodx,
                           recovery98=c.recovery, degraded_reason=c.degraded_reason or self.degraded,
                           scene=self.scene.value, bound=self.window is not None,
                           generation=self.window.generation if self.window else 0,
                           frame_id=self._frame_id, bike=self.bike.state[0] if self.bike else 'other',
                           mech=self._last_mech_mode,
                           concerto=self.concerto.full, boss=self.boss.active)

    def _loop(self, previous=None):
        try:
            # 旧实例自行关闭输出，复用采集设备前在新视觉线程限时等待，防止挂死。
            if previous is not None:
                previous.join(timeout=2.0)
                if previous.is_alive():
                    self.degraded = 'previous vision thread timeout'
                    self.error = TimeoutError(self.degraded)
                    return
            if self.stop_ev.is_set():
                return
            if self.tracker is None:
                self._setup()
            while not self.stop_ev.is_set():
                self.scan_wake.clear()
                t0 = time.monotonic()
                try:
                    if self.tracker is not None:
                        self._tick(t0)
                    else:
                        fr = self.cam.grab(region=self.region, new_frame_only=True)
                        if self.stop_ev.is_set():
                            break
                        if fr is not None:
                            self.step(fr, t0, getattr(self.cam, 'frame_id', None))
                        else:
                            self._expire_mech(t0)
                except Exception as exc:
                    self.degraded = type(exc).__name__
                    self.error = exc.with_traceback(None)
                    self._inactive()
                self._publish()
                pending = self._switch_pending(t0)
                rescan = self.liberation_rescan
                if rescan is not None and rescan is not self.scanned_liberation:
                    pending |= t0 - rescan < BURST_S
                period = interval(self.scene, t0 < self.burst_until or pending, self.period)
                wake = self.stop_ev if self.scene in (Scene.INACTIVE, Scene.MENU_SUPPRESSED) else self.scan_wake
                wake.wait(max(0.0, period - (time.monotonic() - t0)))
                # 即便输入连续唤醒，也不超过每秒 30 帧。
                remaining = t0 + 1.0 / BURST_FPS - time.monotonic()
                if remaining > 0:
                    self.stop_ev.wait(remaining)
        except Exception as exc:
            self.error = exc
        finally:
            self.capture.close()
            self._close_outputs()

    def _holds(self, now):
        """Any face button or R1 / L1 held past HOLD_S: scan fast now and again right after it is let go."""
        if self.buttons is None:
            return
        try:
            mask = int(self.buttons() or 0)
        except Exception:
            return
        for bit in range(8):
            on = bool(mask & (1 << bit))
            if on:
                start = self.hold_since.setdefault(bit, now)
                if now - start >= HOLD_S and bit not in self.hold_fired:
                    self.hold_fired.add(bit); self.holds += 1
                    self.burst_until = max(self.burst_until, now + BURST_S)
                    if self.shots_dir and len(self.shot_due) < 6:
                        self.shot_due.append((now + 0.3, 'H', f'hold{bit}'))
                    if self.trace is not None:
                        self.trace.write(f'{int(time.time() * 1000)}\thold\tbit={bit}\n')
            elif bit in self.hold_since:
                if bit in self.hold_fired:                   # released after a long press: the move just landed
                    self.burst_until = max(self.burst_until, now + BURST_S)
                    if self.shots_dir and len(self.shot_due) < 6:
                        self.shot_due.append((now + 0.3, 'H', f'release{bit}'))
                self.hold_since.pop(bit, None); self.hold_fired.discard(bit)

    def _menu_open(self, now):
        with self._input_lock:
            since = self.left_since
        return self.menu_guard and (self.visual_menu or (since is not None and now - since >= HOLD_S))

    def reset_input_state(self):
        """手柄断连/重连/重置时清空挂起的十字键、长按预备与隧铠状态，避免误触发或锁死。"""
        with self._input_lock:
            self._liberation_cinematic_until = -9.0
            self._armed_lib_press = -99.
            self._extra_buttons = 0
            self.physical_skill_presses.clear()
            for key in ('E', 'R1'):
                self.last_press.pop(key, None)
            self.input_hat = 8
            self.left_since = None
        self.attack_buttons = 0
        self.basic_hold_started = None
        self.liberation_rescan = None
        self.scanned_liberation = None
        self.liberation_settle_until = -9.0
        self.liberation_provisional_until = -9.0
        self.settle_until = -9.0
        self.provisional_until = -9.0
        self.scanned_switch = self.switch_request
        self.last_attack_input = -9.0
        self._last_mech_mode = 'other'
        self._mech_events.clear()
        if self.mech is not None:
            self.mech.reset()

    def notify_hat(self, hat, stamp=None):
        """左键在松开时确认短按，长按才进入轮盘保护。其余方向仍按下即响应。"""
        with self._input_lock:
            if hat == self.input_hat:
                return
            stamp = time.monotonic() if stamp is None else stamp
            self.input_hat = hat
            if hat == 6 and self.menu_guard:
                self.left_since = stamp
                return
            since = self.left_since
            if since is not None:
                short = stamp - since < HOLD_S
                self.left_since = None
                if short and hat not in SWITCH_HATS:
                    hat = 6
        if self.skills and hat in SWITCH_HATS:
            self._liberation_cinematic_until = -9.0
            self.switch_request = (hat, stamp)
            if self.skills and self.trace is not None and not self.skill_icons:
                self.input_log.append((stamp, f'hat={hat}'))
            self.scan_wake.set()

    def notify_trigger(self, side, stamp):
        if self.skills and self.trace is not None and not self.skill_icons:
            self.input_log.append((stamp, side))

    def notify_input(self, report):
        """Observe physical input before any report filtering or gamepad remapping."""
        previous_switch = self.switch_request
        self.notify_hat(report[8] & 0x0F)
        if not self.skills:
            return
        extra = int(bool(report[8] & 0x80)) | (2 if len(report) > 9 and report[9] & 2 else 0)
        with self._input_lock:
            edges, self._extra_buttons = extra & ~self._extra_buttons, extra
            if edges:
                stamp = time.monotonic()
                for bit, key in ((1, 'E'), (2, 'R1')):
                    if edges & bit:
                        self.physical_skill_presses[key] = self.last_press[key] = stamp
                self.scan_wake.set()
        buttons = (report[8] >> 4) & (NORMAL_ATTACK | RESONANCE_ATTACK)
        if report[5] >= TRIGGER_ATTACK_LEVEL:
            buttons |= ECHO_ATTACK
        if report[6] >= TRIGGER_ATTACK_LEVEL:
            buttons |= LIBERATION_ATTACK
        pressed = buttons & ~self.attack_buttons
        if self.trigger_presses is None and pressed & (ECHO_ATTACK | LIBERATION_ATTACK):
            stamp = time.monotonic()
            for index, (bit, side) in enumerate(((ECHO_ATTACK, 'L'), (LIBERATION_ATTACK, 'R'))):
                if pressed & bit:
                    self.physical_presses[index] = stamp
                    self.notify_trigger(side, stamp)
        normal_released = self.attack_buttons & NORMAL_ATTACK and not buttons & NORMAL_ATTACK
        self.attack_buttons = buttons
        now_in = time.monotonic()
        if (self.after_bike or self._last_bike_mode in ('bike', 'air', 'boost')
                or self._last_mech_mode != 'other' or self._menu_badge_suppressed
                or self.visual_menu or self.blank_frame or self._ult_frozen
                or self.left_since is not None or self._menu_open(now_in)
                or self.switch_request is not previous_switch):
            self.basic_hold_started = None
            self.last_attack_input = -9.0
            return
        if pressed or normal_released:
            self.last_attack_input = now_in
        hold_started = self.basic_hold_started
        if hold_started is not None and (
                not buttons & NORMAL_ATTACK or pressed & OTHER_ATTACKS):
            now = self.last_attack_input
            if now - hold_started >= BASIC_HOLD_S:
                self.liberation_rescan = now
                self.scan_wake.set()
            self.basic_hold_started = None
        elif pressed & NORMAL_ATTACK and not buttons & (ECHO_ATTACK | LIBERATION_ATTACK):
            self.basic_hold_started = self.last_attack_input

    def _burst_scan(self, now):
        rescan = self.liberation_rescan
        return (now < self.burst_until or self._switch_pending(now)
                or (rescan is not None and rescan is not self.scanned_liberation
                    and 0 <= now - rescan < BURST_S))

    def _switch_pending(self, now=None):
        if not self.skills:
            return False
        now = time.monotonic() if now is None else now
        request = self.switch_request
        return (request is not None and request is not self.scanned_switch
                and now - request[1] < BURST_S)

    def start(self, previous=None):
        if self.thread is None or not self.thread.is_alive():
            self.stop_ev.clear()
            self.thread = threading.Thread(target=self._loop, args=(previous,), daemon=True)
            self.thread.start()

    def request_stop(self):
        """音频线程仅发出停止信号，输出资源由视觉线程的 finally 回收。"""
        self.stop_ev.set()
        self.scan_wake.set()
        return self.thread

    def stop(self):
        thread = self.request_stop()
        if thread:
            thread.join(1.0)
        else:
            self._close_outputs()

    def _close_outputs(self):
        if self.shot_writer is not None:
            self.shot_writer.shutdown(wait=True)
            self._collect_shots()
            self.shot_writer = None
        if self.recorder is not None:
            try: self.recorder.flush()
            except Exception: pass
        if self.trace is not None:
            try: self.trace.close()
            except Exception: pass
            self.trace = None

    def poll(self):
        out = []
        for queue in (self._mech_events, self.events):
            while True:
                try:
                    out.append(queue.popleft())
                except IndexError:
                    break
        return out

    def mech_state(self, now=None):
        """返回当前隧铠模态：'other' | 'ground' | 'overclock' | 'flight'。"""
        now = time.monotonic() if now is None else now
        if self.stop_ev.is_set() or self._menu_open(now) or self._menu_badge_suppressed or self.blank_frame or self.mech is None:
            return 'other'
        mode, _ = self.mech.snapshot(now)
        return mode

    def bike_state(self):
        now = time.monotonic()
        if self.stop_ev.is_set():
            return 'other', 0.0
        if self._menu_open(now):
            return MENU_SUPPRESSED, now + HUD_TTL
        with self._input_lock:
            seen_mismatch = self._seen_menu != self._menu_epoch
            left_since = self.left_since
        if self.bike is None or seen_mismatch:
            return 'other', 0.0
        cur = self.bike.current(now)
        if left_since is not None and cur[0] in ('other', 'unknown', MENU_SUPPRESSED):
            return 'other', 0.0
        return cur

    def _known_liberation_cd(self, now):
        """已知大招处于数字冷却期内（切人会清空 cd / cd_last，不沿用旧角色 CD）。"""
        stamp, val = self.cd_last.get('liberation', (-9.0, 0.0))
        cur = self.cd.get('liberation')
        if cur is not None:
            return 0.0 <= now - stamp <= max(0.5, min(float(cur), 2.5))
        if val is None or val <= 0.35:
            return False
        return 0.0 <= now - stamp < min(float(val) - 0.35, 2.5)

    def states(self, now=None):
        """Trigger output. A provisional switch never changes the vision events."""
        now = time.monotonic() if now is None else now
        if (self.scene in (Scene.ULT_FREEZE, Scene.BIKE, Scene.MENU_SUPPRESSED)
                or self._ult_frozen or self.blank_frame or self.after_bike
                or self._last_bike_mode in ('bike', 'air', 'boost')
                or self.stop_ev.is_set() or self._menu_open(now) or self._menu_badge_suppressed
                or self._last_mech_mode != 'other'
                or (self.thread is not None and not self.thread.is_alive())
                or ((self.thread is not None or self.bike is not None)
                    and (self.last_frame is None or now - self.last_frame >= SKILL_HUD_TTL))):
            return dict.fromkeys(self.final)
        if not self.skill_icons:
            states = dict.fromkeys(self.final)
            if self.skills and 0 <= now - self.context_seen <= CONTROL_HUD_GRACE:
                states.update(echo=True, liberation=True)
            return states
        # Read the acknowledgement first so a press arriving during this read is
        # still treated as pending, even while the capture thread resets its debouncers.
        scanned = self.scanned_switch
        scanned_liberation = self.scanned_liberation
        states = {k: d.state for k, d in self.final.items()}
        request = self.switch_request
        switch_pending = request is not None and request is not scanned and now < request[1] + BURST_S
        deadline = request[1] + BURST_S if switch_pending else self.provisional_until
        if now < deadline:
            settling = now < self.settle_until
            for skill in SWITCH_SKILLS:
                if switch_pending or settling or states[skill] is None:
                    states[skill] = True
        start = self.basic_hold_started
        rescan = self.liberation_rescan
        pending = rescan is not None and rescan is not scanned_liberation
        deadline = rescan + BURST_S if pending else self.liberation_provisional_until
        left = self.left_since
        short_left = (left is not None and 0 <= now - left < HOLD_S and self._seen_pad
                      and 0 <= now - self.context_seen <= MENU_HUD_GRACE)
        hold_arm = ((start is not None and now - start >= BASIC_HOLD_S)
                    or (now < deadline and (pending or states['liberation'] is None
                                            or now < self.liberation_settle_until)))
        if short_left:
            # 短按左键即将切入新角色，不沿用旧角色冷却，声骸与大招双侧预挂；超时进轮盘会在顶部早退清零。
            for skill in SWITCH_SKILLS:
                states[skill] = True
        elif hold_arm and (switch_pending or (states['liberation'] is not True
                                              and not self._known_liberation_cd(now))):
            # 仅做预备抬起，绝不用陈旧 cd_last 把已视觉确认的 True 反向压成 False。
            states['liberation'] = True
        return states
