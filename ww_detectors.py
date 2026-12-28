"""Template-free HUD evidence. No controller or output dependencies."""
from functools import lru_cache

import numpy as np

from ww_geometry import Rect, clamp_rect, map_box

CONCERTO = Rect(1431, 1942, 1557, 2068)
BOSS = Rect(1269, 58, 2533, 200)
ENEMY = Rect(1190, 440, 2650, 1160)


def detector_boxes(width, height, concerto, combat, enemies):
    out = {}
    for k, box, enabled in [('concerto', CONCERTO, concerto), ('boss', BOSS, combat),
                            ('enemy', ENEMY, combat and enemies)]:
        if enabled:
            clamped = clamp_rect(map_box(box, width, height, 'hcenter'), width, height)
            if clamped.width > 0 and clamped.height > 0:
                out[k] = clamped
    return out


@lru_cache(maxsize=8)
def _ring(h, w):
    y, x = np.ogrid[:h, :w]
    y, x = (y + .5) / h - .5, (x + .5) / w - .5
    d = np.hypot(y, x)
    ij = np.nonzero((d >= .35119) & (d <= .42261))
    sector = (np.arctan2(y, x)[ij] * (36 / np.pi) % 72).astype(np.intp) % 72
    return ij, sector, max(1, round(3 * h * w / (63 * 63)))


def bridge(sectors):
    """Fill bounded gaps of length one or two using only original neighbours."""
    left, right = np.roll(sectors, 1), np.roll(sectors, -1)
    return sectors | (left & right) | (left & np.roll(right, -1)) | (right & np.roll(left, 1))


def ring_score(image):
    h, w = image.shape[:2]
    ij, sector, minimum = _ring(h, w)
    b, g, r = image[ij][:, :3].astype(np.float32).T
    v = np.maximum(np.maximum(b, g), r)
    delta = v - np.minimum(np.minimum(b, g), r)
    strong = (v >= 170) & (delta * 255 >= v * 85)
    if strong.sum() < 69 * minimum:
        return 0
    # A full-screen colour flash also fills the corners outside the annulus.
    corners = image[::max(1, h - 1), ::max(1, w - 1), :3]
    if np.all(corners.max(-1) >= 170) and np.all(np.ptp(corners, axis=-1) >= 54):
        if np.max(np.abs(corners.astype(float) - image[ij][:, :3].mean(0))) < 18:
            return 0
    hue = np.where(v == r, g - b, np.where(v == g, b - r + 2 * delta, r - g + 4 * delta))
    hue = (np.rint(hue * 30 / np.maximum(delta, 1)).astype(np.int16) % 180)
    hist = np.bincount(hue[strong], minlength=180)
    peak = hist.argmax()
    distance = np.abs(hue - peak)
    valid = (v >= 170) & (delta * 255 >= v * 80) & ((distance <= 8) | (distance >= 172))
    hits = np.bincount(sector[valid], minlength=72) >= minimum
    count = int(hits.sum())
    # 69/72 alone would allow a contiguous three-sector hole.
    return count if count < 69 or bridge(hits).all() else 68


class Concerto:
    def __init__(self):
        self.full = False
        self.last = -1
        self.up = self.down = 0

    def update(self, frame_id, score, *, visible=True):
        if frame_id <= self.last:
            return False
        self.last = frame_id
        if not visible:
            self.up = self.down = 0
            return False
        self.up = self.up + 1 if score >= 69 else 0
        self.down = self.down + 1 if score < 58 else 0
        if self.down >= 3:
            self.full = False
        if not self.full and self.up >= 2:
            self.full = True
            return True
        return False


def health_bar(image, boss=False, scale=1.):
    from scipy import ndimage
    # Downsample the optional larger enemy search only.
    step = 2 if not boss and scale >= .9 else 1
    scale /= step
    b, g, r = image[::step, ::step, :3].transpose(2, 0, 1)
    if boss:
        mask = (r >= 210) & (g >= 20) & (g <= 195) & (b <= 90)
    else:
        mask = (r >= 165) & (g >= 38) & (g <= 105) & (b >= 38) & (b <= 95)
    labels, count = ndimage.label(mask)
    if not count:
        return False
    for i, (y, x) in enumerate(ndimage.find_objects(labels), 1):
        w, h = x.stop - x.start, y.stop - y.start
        if not max(2, round(4 * scale)) <= h <= max(4, round(32 * scale)):
            continue
        if w < max(3 * h, round((100 if boss else 42) * scale)):
            continue
        if np.count_nonzero(labels[y, x] == i) >= w * h * (.78 if boss else .68):
            return True
    return False


class Presence:
    def __init__(self, grace=.8):
        self.grace = grace
        self.last = -1
        self.seen = -10.
        self.active = False
        self.hits = 0

    def update(self, frame_id, now, hit):
        if frame_id <= self.last:
            return False
        self.last = frame_id
        if now - self.seen > self.grace:
            self.active = False
            self.hits = 0
        if hit is None:  # intentionally skipped on this frame
            return False
        self.hits = self.hits + 1 if hit else 0
        if hit:
            self.seen = now
        if self.hits >= 2 and not self.active:
            self.active = True
            return True
        return False


class Freeze:
    """One bounded interval per cast. Repeated observations cannot extend its cap."""
    def __init__(self, limit=6.):
        self.limit = limit
        self.reset()

    def reset(self):
        self.start = None
        self.until = self.candidate = -1.
        self.expired = False

    def cast(self, now):
        self.candidate = now + .6

    def extend(self, now, duration):
        if self.start is None or now > self.until:
            self.start = self.until = now
        self.until = min(self.start + self.limit, max(self.until, now + duration))

    def update(self, now, hidden, countdown=None, focused=True):
        self.expired = False
        if not focused or countdown is not None:
            self.reset()
            return False
        if self.start is not None and (now >= self.start + self.limit or now > self.until):
            self.reset()
            self.expired = True
            return False
        if not hidden:
            if self.start is not None:
                self.reset()
            return False
        if now <= self.candidate or self.start is not None:
            self.extend(now, .5)
            return True
        return False

    def elapsed(self, now):
        return 0. if self.start is None else max(0., min(now, self.until) - self.start)
