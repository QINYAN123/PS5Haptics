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

from ww_skill_visual import gamepad_score
from ww_bike import BikeHud, HUD_BOXES, HUD_TTL

REF_W, REF_H = 3840, 2160
ROIS = {                     # x, y, w, h at 3840x2160 (ok-ww box_resonance / box_echo / box_liberation)
    'resonance': (3185, 1877, 135, 113),
    'echo': (3371, 1877, 135, 117),
    'liberation': (3572, 1877, 126, 113),
}
FORTE_ROI = (2221, 1993, 120, 23)   # ok-ww forte_full box (2251..2311 x 1993..2016), a little wider
# Gamepad HUD (in combat with a controller): skill buttons are a column of round icons at the right,
# each with a button badge ("L2" echo, "R2" liberation, "R1" ...). The column shifts by one slot with
# the character, so the badges are read with OCR every 0.5 s to find where L2 / R2 currently are.
PAD_X = 3550                           # icon centre x
PAD_SLOTS = (1320, 1530, 1740, 1950)   # possible icon centre y
PAD_BADGE_X = 3672                     # badge centre x
PAD_HALF = 80                          # icon box half size
PAD_RING = (74, 96)                    # liberation energy ring radius range
PAD_REGION = (PAD_X - 100, PAD_SLOTS[0] - 100, PAD_BADGE_X + 50, PAD_SLOTS[-1] + 100)
CONTROL_HUD_GRACE = 0.45       # tolerate two missed badge scans during a character swap
CAST_WINDOW = 0.6
# character switch (D-pad up / right / left on the gamepad HUD): the other character's skills show up at once,
# so scan fast for a moment and forget the previous character's countdowns instead of waiting them out
SWITCH_HATS = (0, 2, 6)        # DualSense hat values: up, right, left
BURST_S = 1.5                  # fast scanning after a switch
BURST_FPS = 30
SETTLE_S = 0.12                # the skill icons swap with a short animation: read after it
# long presses (charged basic / heavy attack): some characters' ultimate is unlocked by such a move, not by
# the energy ring, so the skill bar can change right then -> scan fast while held and right after release
HOLD_S = 0.35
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
        r1 = next((i for i, t in enumerate(norm) if 'R' in t and t.endswith('1')), None)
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
    def __init__(self, inputs, fps=20, camera=None, trace_path=None, mem=None, crops_dir=None, shots_dir=None, ocr=None, dpad=None, buttons=None, bike=False, skills=True, skill_shadow=False, trigger_presses=None, skill_icons=True):
        """inputs(): returns the L2/R2 values seen by the game (0..1). mem(): MB, for diagnostics."""
        self.inputs = inputs; self.period = 1.0 / fps; self.mem = mem
        self.bike = BikeHud() if bike else None
        self.skill_icons = skill_icons
        self.context_seen = -9.0
        self.context_scan = -9.0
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

    def _setup(self):
        if self.ocr is None and self.skills:
            try:
                from ww_ocr import CDReader
                self.ocr = CDReader()
            except Exception as exc:                      # no model: fall back to brightness only
                self.ocr = False; self.error = exc
        if self.cam is None:
            import dxcam
            self.cam = dxcam.create(output_color='BGRA')
        h, w = self.cam.height, self.cam.width
        sx, sy = w / REF_W, h / REF_H
        sc = lambda b: (int(b[0] * sx), int(b[1] * sy), max(4, int(b[2] * sx)), max(4, int(b[3] * sy)))
        boxes = {k: sc(b) for k, b in ROIS.items()}
        fb = sc(FORTE_ROI)
        pr = PAD_REGION; padb = (int(pr[0] * sx), int(pr[1] * sy), int((pr[2] - pr[0]) * sx), int((pr[3] - pr[1]) * sy))
        allb = list(boxes.values()) + [fb, padb]
        if self.bike is not None and abs(w / h - REF_W / REF_H) < 0.02:
            allb += [sc((x, y, x1 - x, y1 - y)) for x, y, x1, y1 in HUD_BOXES.values()]
        else:
            self.bike = None
        x0 = min(b[0] for b in allb); y0 = min(b[1] for b in allb)
        x1 = max(b[0] + b[2] for b in allb); y1 = max(b[1] + b[3] for b in allb)
        self.region = (x0, y0, x1, y1)
        self.boxes = {k: (b[0] - x0, b[1] - y0, b[2], b[3]) for k, b in boxes.items()}
        self.forte_box = (fb[0] - x0, fb[1] - y0, fb[2], fb[3])
        self.sx, self.sy, self.ox, self.oy = sx, sy, x0, y0

    def _pad_xy(self, x, y):
        return int(x * self.sx) - self.ox, int(y * self.sy) - self.oy

    def _pad_update(self, frame, now):
        """Read the button badges; remember where the L2 / R2 icons are."""
        hb, wb = int(30 * self.sy), int(42 * self.sx)
        labels = [''] * len(PAD_SLOTS)

        def read(slot):
            bx, by = self._pad_xy(PAD_BADGE_X, PAD_SLOTS[slot])
            crop = frame[max(0, by - hb):by + hb, max(0, bx - wb):bx + wb, :3]
            return self.ocr.read_gray(crop.mean(-1).astype(np.uint8)) if crop.size else ''

        checked = set()
        if self.pad is not None:
            for skill in ('echo', 'liberation'):
                slot = PAD_SLOTS.index(self.pad[skill])
                labels[slot] = read(slot)
                checked.add(slot)
        # If the previous pair is still explicitly L2/R2, its position is confirmed.
        # Otherwise read the remaining slots in this same frame (e.g. after a switch).
        if self.pad is None or any(labels[PAD_SLOTS.index(self.pad[skill])].upper().replace(' ', '') != badge
                                   for skill, badge in (('echo', 'L2'), ('liberation', 'R2'))):
            for slot in range(len(labels)):
                if slot not in checked:
                    labels[slot] = read(slot)
        lay = badge_layout(labels)
        if lay:
            self.pad = {k: PAD_SLOTS[i] for k, i in lay.items()}; self.pad_time = now
        self.layout = '|'.join(labels)
        normalized = [value.upper().replace(' ', '') for value in labels]
        confirmed = lay is not None and normalized[lay['echo']] == 'L2' and normalized[lay['liberation']] == 'R2'
        self.lib_badges_until = now + 0.65 if confirmed else 0.0
        # A clipped L on the Echo badge is common. Require an explicit R2 anchor.
        if lay and normalized[lay['liberation']] == 'R2' and normalized[lay['echo']] in ('L2', '2'):
            self.context_seen = now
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
            self.cd[k] = self.ocr.cooldown(frame[max(0, cy - text_y):cy + text_y,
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
            if k == 'liberation':
                raw = raw and icon_lit(*self.lib_disc, self.ring_val[k], self.lit_on.get(k, False),
                                       confirmed_badges=confirmed)
                white, dark = self.lib_disc
                if not raw and not in_cd and confirmed and dark >= 0.15 and white <= 0.55:
                    score = gamepad_score(frame, cx, cy, round(96 * self.sx), k)
                    raw = score is not None and score >= (0.65 if self.ring_val[k] >= 0.93 else 0.80)
                self.lit_on[k] = raw
                # Debounced already requires two frames. Keep one readiness debounce
                # for R2 instead of stacking it after another 0.4 s hold.
                wants[k] = raw
                continue
            if raw and confirmed:
                white, dark = disc_stats(frame, cx, cy, int(PAD_DISC * self.sx), white_scale)
                if white < 0.02 and dark >= 0.23:
                    score = gamepad_score(frame, cx, cy, round(96 * self.sx), k)
                    if score is not None and score < 0.50:
                        raw = False
            if raw:
                self.ready_since[k] = self.ready_since.get(k) or now
                held = now - self.ready_since[k] >= (0.05 if burst else 0.4)
                wants[k] = True if held else (self.final[k].state if burst else False)
            else:
                self.ready_since[k] = None; wants[k] = False
        return wants

    def _cast(self, k, now):
        press = self.last_press[SIDE_OF[k]]
        if press > self.last_cast[k] and 0 <= now - press <= CAST_WINDOW:
            self.last_cast[k] = press
            self.events.append(('ww', k, 'cast'))

    def step(self, frame, now):
        """Process one captured region (BGRA). Public for tests."""
        l2, r2 = self.inputs()
        presses = {}
        if self.trigger_presses is not None or any(self.physical_presses):
            stamps = self.trigger_presses() if self.trigger_presses is not None else self.physical_presses
            for i, side in enumerate(('L', 'R')):
                stamp = stamps[i]
                if stamp is None or stamp == self.seen_presses[i] or stamp > now:
                    continue
                self.seen_presses[i] = stamp
                if now - stamp <= CAST_WINDOW:
                    presses[side] = stamp
        self.last_frame = now
        if self.bike is not None:
            previous_mode, _ = self.bike.state
            self.bike.update(frame, self._pad_xy, now)
            mode, _ = self.bike.state
            if mode != previous_mode and self.trace is not None:
                self.trace.write(f'{int(time.time() * 1000)}\tbike\t{mode}\n')
                self.trace.flush()
            if mode != 'other':
                self.context_seen = self.context_scan = -9.0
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
                self.frames += 1
                return
        if not self.skills:
            self.frames += 1
            return
        # A fully black capture also erases the gamepad badges. Treat it as
        # unavailable before consulting a cached layout or updating icon history.
        if not frame[::8, ::8, :3].any():
            self.context_seen = self.context_scan = -9.0
            self.settle_presses.clear()
            self.input_log.clear()
            if not self.blank_frame:
                self.events.clear()
                for skill in ROIS:
                    self._reset_skill(skill)
                self.forte = ForteState()
                self.pre_press.clear()
                self.last_press.update(L=-9.0, R=-9.0)
                self.pad = None
                self.lib_badges_until = 0.0
                self.provisional_until = self.liberation_provisional_until = -9.0
            self.blank_frame = True
            self.prev_in.update(L=l2, R=r2)
            self.scanned_switch = self.switch_request
            self.scanned_liberation = self.liberation_rescan
            self.frames += 1
            return
        if self.blank_frame:
            self.refresh_badges_after = now
            self.blank_frame = False
        if self.after_bike:
            if not self.ocr:
                # With no badge reader, resume the usual brightness-only path.
                self.after_bike = False
            elif self.frames % 3 == 0:
                self._pad_update(frame, now)
                self.after_bike = self.pad is None
            if self.after_bike:
                self.scanned_switch = self.switch_request
                self.scanned_liberation = self.liberation_rescan
                self.prev_in.update(L=l2, R=r2)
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
            self.frames += 1
            return
        hat = self.dpad() if self.dpad is not None else None
        request = self.switch_request
        if request is not None and request is not self.scanned_switch:
            switch_hat, pressed_at = request
            self._on_switch(switch_hat, now, pressed_at)
            self.scanned_switch = request
        elif self.dpad is not None and self.switch_request is None and hat in SWITCH_HATS and hat != self.prev_hat:
            self._on_switch(hat, now, now)
        self.prev_hat = hat
        rescan = self.liberation_rescan
        if rescan is not None and rescan is not self.scanned_liberation:
            self._reset_skill('liberation')
            self.pre_press.pop('liberation', None)
            self.liberation_settle_until = rescan + SETTLE_S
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
            self.frames += 1
            return
        if self.settle_presses:
            presses = {**{s: t for s, t in self.settle_presses.items() if now - t <= CAST_WINDOW}, **presses}
            self.settle_presses.clear()
        self._read_skills(frame, now, l2, r2, presses)

    def _on_switch(self, hat, now, pressed_at):
        self.switch_time = pressed_at
        self.settle_presses.clear()
        self.switches += 1
        self.burst_until = now + BURST_S; self.settle_until = now + SETTLE_S
        self.refresh_badges_after = self.settle_until
        self.slot = hat
        self.forte = ForteState()
        for skill in SWITCH_SKILLS:
            self._reset_skill(skill)
        self.lib_badges_until = 0.0
        self.last_press.update(L=-9.0, R=-9.0)
        self.pre_press.clear()
        self.pad_time = max(self.pad_time, now - 1.0)                # keep the known HUD layout during the burst
        self.provisional_until = pressed_at + BURST_S
        if self.trace is not None:
            self.trace.write(f'{int(time.time() * 1000)}\tswitch\that={hat}\n')

    def _reset_skill(self, skill):
        self.final[skill] = Debounced(2)
        self.icons[skill].ready = None
        self.icons[skill].pending = 0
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
        if self.recorder is not None:
            self.recorder.add(frame, self.boxes, self.forte_box, l2, r2)
        refresh = self.refresh_badges_after is not None and now >= self.refresh_badges_after
        if self.ocr and self.skill_icons and (refresh or self.frames % 5 == 0):
            self._pad_update(frame, now)
            if refresh:
                self.refresh_badges_after = None
        pad_on = bool(self.ocr) and self.pad is not None and now - self.pad_time < 2.0
        pad_wants = self._pad_wants(frame, now) if pad_on else None
        settling_liberation = now < self.liberation_settle_until
        bright = {}
        for k, (x, y, w, h) in self.boxes.items():
            crop = frame[y:y + h, x:x + w]
            bright[k] = body_brightness(crop)
            if k == 'liberation' and settling_liberation:
                continue
            self.icons[k].update(bright[k])
            if self.ocr and self.frames % 1 == 0 and not pad_on:   # keyboard HUD: OCR at 10 Hz
                self.cd[k] = self.ocr.cooldown(crop)
                if self.cd[k] is not None: self.cd_seen[k] = True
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

        x, y, w, h = self.forte_box
        fy = luminance(frame[y:y + h, x:x + w])
        forte_ev = self.forte.update(float((fy > 225).mean()), now)
        # several icons flipping the same way in one frame = HUD shown / hidden, not a skill
        if not (len(flips) >= 2 and len(set(flips.values())) == 1):
            for k, ready in flips.items():
                if ready:
                    self.events.append(('ww', k, 'ready'))
                elif SIDE_OF.get(k) and now - self.last_press[SIDE_OF[k]] <= CAST_WINDOW:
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

    def _loop(self):
        try:
            self._setup()
            while not self.stop_ev.is_set():
                self.scan_wake.clear()
                t0 = time.monotonic()
                fr = self.cam.grab(region=self.region, new_frame_only=self.bike is not None)
                if self.stop_ev.is_set():
                    break
                if fr is not None:
                    self.step(fr, t0)
                pending = self._switch_pending() or self.liberation_rescan is not self.scanned_liberation
                period = 1.0 / BURST_FPS if t0 < self.burst_until or pending else self.period
                if not pending or fr is None:
                    self.scan_wake.wait(max(0.0, period - (time.monotonic() - t0)))
        except Exception as exc:
            self.error = exc
        finally:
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

    def notify_hat(self, hat):
        """Receive a D-pad report on the input-reader thread, without capturing here."""
        if self.skills and hat in SWITCH_HATS and self.input_hat != hat:
            stamp = time.monotonic()
            self.switch_request = (hat, stamp)
            if self.skills and self.trace is not None and not self.skill_icons:
                self.input_log.append((stamp, f'hat={hat}'))
            self.scan_wake.set()
        self.input_hat = hat

    def notify_trigger(self, side, stamp):
        if self.skills and self.trace is not None and not self.skill_icons:
            self.input_log.append((stamp, side))

    def notify_input(self, report):
        """Observe physical input before any report filtering or gamepad remapping."""
        if not self.skills:
            return
        previous_switch = self.switch_request
        self.notify_hat(report[8] & 0x0F)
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
        if self.after_bike or self.switch_request is not previous_switch:
            self.basic_hold_started = None
            self.last_attack_input = -9.0
            return
        if pressed or normal_released:
            self.last_attack_input = time.monotonic()
        if self.basic_hold_started is not None and (
                not buttons & NORMAL_ATTACK or pressed & OTHER_ATTACKS):
            now = self.last_attack_input
            if now - self.basic_hold_started >= HOLD_S:
                self.liberation_rescan = now
                self.scan_wake.set()
            self.basic_hold_started = None
        elif pressed & NORMAL_ATTACK and not buttons & OTHER_ATTACKS:
            self.basic_hold_started = self.last_attack_input

    def _switch_pending(self):
        """A switch press since the last frame: grab the next frame right away."""
        if self.switch_request is not self.scanned_switch:
            return True
        if self.dpad is None or self.switch_request is not None:
            return False
        try:
            hat = self.dpad()
        except Exception:
            return False
        return hat in SWITCH_HATS and hat != self.prev_hat

    def start(self):
        if self.thread is None or not self.thread.is_alive():
            self.stop_ev.clear()
            self.thread = threading.Thread(target=self._loop, daemon=True); self.thread.start()

    def stop(self):
        self.stop_ev.set()
        self.scan_wake.set()
        if self.thread:
            self.thread.join(1.0)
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
        while True:
            try:
                out.append(self.events.popleft())
            except IndexError:
                return out

    def bike_state(self):
        if self.bike is None:
            return 'other', 0.0
        return self.bike.current(time.monotonic())

    def states(self, now=None):
        """Trigger output. A provisional switch never changes the vision events."""
        now = time.monotonic() if now is None else now
        if (self.blank_frame or self.after_bike or self.stop_ev.is_set()
                or (self.thread is not None and not self.thread.is_alive())
                or ((self.thread is not None or self.bike is not None)
                    and (self.last_frame is None or now - self.last_frame >= HUD_TTL))):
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
        pending = request is not None and request is not scanned
        deadline = request[1] + BURST_S if pending else self.provisional_until
        if now < deadline:
            for skill in SWITCH_SKILLS:
                if pending or states[skill] is None:
                    states[skill] = True
        start = self.basic_hold_started
        rescan = self.liberation_rescan
        pending = rescan is not None and rescan is not scanned_liberation
        deadline = rescan + BURST_S if pending else self.liberation_provisional_until
        if ((start is not None and now - start >= HOLD_S)
                or (now < deadline and (pending or states['liberation'] is None))):
            states['liberation'] = True
        return states
