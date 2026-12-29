"""Cooldown-number reader for Wuthering Waves skill icons - character independent.

Same idea as ok-ww (refresh_cd): keep only near-white pixels (the countdown text), turn them into
black-on-white, and run PP-OCRv5's recognition model (onnxocr's rec.onnx, Apache-2.0) on the
fixed icon crop - no text detection needed because the icon positions are known. A cooldown shows
'12.3'-style text (ok-ww's cd_regex \\d{1,2}\\.\\d). Only onnxruntime + numpy + Pillow are needed.

HDR: the white level of the captured UI may sit below SDR's 244; the threshold adapts to the
brightest pixels of a sufficiently contrasted crop, and the regex rejects anything that is not a
countdown, so bright icon art cannot be read as a cooldown.
"""
from collections import OrderedDict
from functools import lru_cache
import unicodedata
import pathlib
import re
import sys
import numpy as np
from PIL import Image

CD_RE = re.compile(r'(?<!\d)(\d{1,2})\.(\d)(?!\d)')


def _number(text):
    match = CD_RE.search(unicodedata.normalize('NFKC', text))
    return float(match[0]) if match else None


@lru_cache(maxsize=8)
def _ellipse(radius):
    y, x = np.ogrid[-radius:radius + 1, -radius:radius + 1]
    return (x * x + y * y) <= radius * radius


def highlight_mask(minimum):
    from scipy.ndimage import white_tophat
    radius = max(1, min(8, round(minimum.shape[1] / 40)))
    return white_tophat(minimum, footprint=_ellipse(radius)) >= 7


def _digits(mask):
    from scipy.ndimage import label, find_objects
    if not 12 <= np.count_nonzero(mask) <= mask.size * .55:
        return False
    components, count = label(mask)
    if not 2 <= count <= 120:
        return False
    height, width = mask.shape
    candidates = 0
    for y, x in find_objects(components):
        h, w = y.stop - y.start, x.stop - x.start
        if max(4, height // 8) <= h < height and 1 <= w <= min(width * .45, 1.2 * h):
            candidates += 1
            if candidates >= 2:
                return True
    return False


def model_dir():
    base = pathlib.Path(getattr(sys, '_MEIPASS', '')) / 'onnxocr' / 'models' / 'ppocrv5'
    if base.exists():
        return base
    import onnxocr
    return pathlib.Path(onnxocr.__file__).parent / 'models' / 'ppocrv5'


class CDReader:
    def __init__(self):
        import onnxruntime as ort
        d = model_dir()
        so = ort.SessionOptions(); so.intra_op_num_threads = 1; so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(str(d / 'rec' / 'rec.onnx'), so, providers=['CPUExecutionProvider'])
        chars = (d / 'ppocrv5_dict.txt').read_text('utf8').splitlines()
        self.cache = OrderedDict()
        self.chars = ['<blank>'] + chars + [' ']
        self.inp = self.sess.get_inputs()[0].name

    @staticmethod
    def white_mask(bgra, floor=200):
        mn = np.minimum(np.minimum(bgra[..., 0], bgra[..., 1]), bgra[..., 2])
        return CDReader._white_mask_from_min(mn, floor)

    @staticmethod
    def _white_mask_from_min(mn, floor=200):
        if mn.dtype == np.uint8 and mn.size:
            # 直方图还原 NumPy 默认线性分位数的两个秩，不舍弃小数边界。
            cumulative = np.bincount(mn.ravel(), minlength=256).cumsum()
            pos = (mn.size - 1) * (99.7 / 100)
            rank = int(pos)
            lo = int(cumulative.searchsorted(rank, side='right'))
            top = float(lo)
            if pos > rank and cumulative[lo] == rank + 1:
                hi = int(cumulative.searchsorted(rank + 1, side='right'))
                frac = pos - rank
                top = lo + (hi - lo) * frac if frac < .5 else hi - (hi - lo) * (1 - frac)
        else:
            top = np.percentile(mn, 99.7)
        if 120 <= top < floor and top - float(mn.mean()) >= 45:
            # A dim HUD can put the entire countdown below the SDR white floor.
            return mn >= top - 8
        thr = max(floor, min(244, top - 10))
        return mn >= thr

    def recognize(self, mask):
        """mask: bool HxW (True = text pixel) -> recognized string."""
        ys, xs = np.nonzero(mask)
        if len(ys) < 12:
            return ''
        y0, y1 = max(0, ys.min() - 4), min(mask.shape[0], ys.max() + 5)
        x0, x1 = max(0, xs.min() - 6), min(mask.shape[1], xs.max() + 7)
        img = np.where(mask[y0:y1, x0:x1], 0, 255).astype(np.uint8)        # black text on white
        return self.read_gray(img)

    def read_gray(self, img):
        """img: uint8 HxW grayscale, dark text on a light background -> recognized string."""
        h, w = img.shape
        nw = max(16, min(320, int(round(48 * w / max(1, h)))))
        im = Image.fromarray(img).resize((nw, 48), Image.BILINEAR)
        # Cache the exact grayscale network input, including empty recognitions.
        # A single changed digit must go through OCR again.
        key = im.tobytes()
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        im = im.convert('RGB')
        x = (np.asarray(im, np.float32) / 255.0 - 0.5) / 0.5
        x = x.transpose(2, 0, 1)[None]
        out = self.sess.run(None, {self.inp: x})[0][0]                     # T x classes
        idx = out.argmax(axis=1)
        text, prev = [], -1
        for i in idx:
            if i != prev and i != 0:
                text.append(self.chars[i] if i < len(self.chars) else '')
            prev = i
        result = unicodedata.normalize('NFKC', ''.join(text))
        self.cache[key] = result
        if len(self.cache) > 48:
            self.cache.popitem(last=False)
        return result

    def cooldown(self, bgra):
        """Seconds of cooldown shown on the icon, or None if there is no countdown."""
        minimum = np.minimum(np.minimum(bgra[..., 0], bgra[..., 1]), bgra[..., 2])
        white = self._white_mask_from_min(minimum)
        number = _number(self.recognize(white))
        if number is not None:
            return number
        lo, hi = int(minimum.min()), int(minimum.max())
        if hi - lo < 7:
            return None
        level = (lo + hi) // 2
        dark = bgra[..., :3].max(-1) <= level
        if _digits(dark):
            number = _number(self.recognize(dark))
            if number is not None:
                return number
        elif not (_digits(white) or _digits(minimum > level)):
            return None
        strokes = highlight_mask(minimum)
        if _digits(strokes) and not np.array_equal(strokes, white):
            return _number(self.recognize(strokes))
        return None
