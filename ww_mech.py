"""《鸣潮》4.0 新载具「隧铠（先锋者）」HUD 识别与自适应扳机效果。"""
from functools import lru_cache
from pathlib import Path
import sys
import threading

import numpy as np
from PIL import Image

from ds_hid import effect_zones
from ww_bike import hud_feature

MECH_HUD_TTL = 1.8
WEAK_CONTINUE_MAX_S = 3.0
MECH_LOSS_CONFIRM_TTL = 3.2

# 3840x2160 基准下的 HUD 检测框，全部位于 WWVision.region (2221, 1220, 3722, 2050) 内。
MECH_BOXES = {
    'top': (3050, 1450, 3136, 1540),
    'l2': (3470, 1450, 3620, 1600),
    'r2': (3470, 1665, 3620, 1815),
    'r1': (3470, 1875, 3620, 2025),
}

TEMPLATE_KEYS = (
    'top_mech',
    'top_norm',
    'l2_ground',
    'l2_flight',
    'r1_ground',
    'r1_flight',
)

# 基于 2026-12-27 真实 4.0 WGC 帧（319 帧）的极坐标扇区校准结果：
# 空环 0.000，2/8 扇区 ~0.035，6/8 扇区 0.0816–0.0827，7/8 扇区 0.0839–0.0929，
# 8/8 满环紫色爆发光环 0.0993–0.1097；取 0.095 精准切开未满环与满环超频就绪态。
R2_BURST_THRESHOLD = 0.095

# 隧铠专属非阻塞扳机力曲线（10 段行程，0..8 整数力值）。
GROUND_L2_ZONES = (0, 0, 1, 1, 1, 1, 2, 2, 2, 2)       # 地面起飞待机轻段落
OVERCLOCK_R2_ZONES = (0, 0, 0, 0, 0, 1, 2, 3, 4, 4)    # 前 5 段归零不拦短按切模式，深拉渐进蓄力
FLIGHT_L2_IDLE_ZONES = (0, 0, 0, 0, 1, 1, 1, 2, 2, 2)  # 飞行未按 L2 的轻待机阻尼
FLIGHT_L2_ZONES = (0, 0, 0, 1, 1, 2, 2, 3, 3, 3)       # 飞行悬停/空气制动渐进阻力
FLIGHT_R2_ZONES = (0, 0, 0, 0, 1, 1, 1, 2, 2, 2)       # 飞行火力微阻尼


def _model_path():
    """定位 ww-mech-hud.npz，兼容 PyInstaller _MEIPASS 与源码运行目录。"""
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
    return base / 'models' / 'ww-mech-hud.npz'


def _validate_templates(templates):
    """校验模板字典结构、维度、浮点有限性与非零性。"""
    if not isinstance(templates, dict):
        raise ValueError('模板对象必须是字典')
    for key in TEMPLATE_KEYS:
        if key not in templates:
            raise ValueError(f'缺少模板键 {key}')
        arr = np.asarray(templates[key])
        if (arr.ndim != 2 or not len(arr) or arr.shape[1] != 1386
                or arr.dtype.kind != 'f' or not np.isfinite(arr).all() or not np.any(arr)):
            raise ValueError(f'无效模板 {key}')
    return {key: np.asarray(templates[key], dtype=np.float32) for key in TEMPLATE_KEYS}


@lru_cache(maxsize=1)
def mech_templates():
    """加载并缓存隧铠 HUD 边缘向量模板。"""
    with np.load(_model_path()) as data:
        return _validate_templates({key: data[key] for key in data.files})


def r2_burst_ratio(bgr_crop):
    """计算 R2 槽位 BGR 切片中高饱和紫/品红/绯红爆发光环像素占比。"""
    crop = np.asarray(bgr_crop)
    if crop.ndim != 3 or crop.shape[0] == 0 or crop.shape[1] == 0 or crop.shape[2] < 3:
        return 0.0
    mask = _r2_burst_mask(crop)
    return float(np.count_nonzero(mask) / mask.size)


def _r2_burst_mask(crop):
    # 以 BGR 读入独立连续平面。字节提升为 int16，通道差和最大 5 倍的乘积不会溢出。
    dtype = np.int16 if crop.dtype == np.uint8 else np.float32
    b, g, r = np.ascontiguousarray(crop[..., :3].transpose(2, 0, 1), dtype=dtype)
    # 绿色最大时在目标色相区间外；下方色相不等式也自然排除该情况。
    mx = np.maximum(r, b)
    diff = mx - np.minimum(np.minimum(r, b), g)
    mask = ((mx >= 128) & (5 * diff >= 2 * mx) &
            (((r == mx) & (4 * (g - b) <= diff)) | ((b == mx) & (3 * (r - g) >= diff))))
    return mask


def _extract_feature(crop):
    if crop.ndim != 3 or not crop.size or crop.shape[2] < 3:
        return None
    if crop.dtype == np.uint8 and crop.shape[2] in (3, 4):
        # 让 Pillow 直接解码 BGR/BGRX，保持与旧版相同的灰度系数和舍入。
        image = Image.frombytes('RGB', (crop.shape[1], crop.shape[0]), np.ascontiguousarray(crop),
                                'raw', 'BGRX' if crop.shape[2] == 4 else 'BGR').convert('L')
    else:
        image = Image.fromarray(crop[..., :3][..., ::-1]).convert('L')
    lo, hi = image.getextrema()
    return hud_feature(image) if hi - lo >= 24 else None


class MechHud:
    """《鸣潮》4.0 隧铠 HUD 状态机，支持首帧保护、双帧确认与快速退出。"""

    def __init__(self, templates=None):
        self._lock = threading.RLock()
        self.error = None
        try:
            raw = mech_templates() if templates is None else templates
            self.templates = _validate_templates(raw)
        except Exception as exc:
            # 模板缺失、损坏或格式不兼容时降级为不识别，绝不拖垮主循环。
            self.templates = None
            self.error = f'ww-mech-hud.npz 加载失败 ({type(exc).__name__})'
        self.reset()

    def reset(self):
        """清零全部内部状态与去重缓存。"""
        with self._lock:
            self._finish_locked()
            self._events = []
            self._frame = None
            self._frame_id = None
            self._pending_frame = None

    def _finish_locked(self):
        self.state = ('other', 0.0)
        self.confirmed = False
        self._enter_streak = self._overclock_streak = 0
        self._last_mode = 'other'
        self._last_seen = None
        self._last_strong_at = -float("inf")

    def _exit_locked(self):
        if self.confirmed:
            self._events.append(('ww', 'mech_exit', 'off'))
        self._finish_locked()

    def _score_crop(self, crop, key, feature=...):
        if feature is ...:
            feature = _extract_feature(crop)
        return float(np.max(self.templates[key] @ feature)) if feature is not None else 0.0

    def _score_pair(self, crop, key1, key2):
        feature = _extract_feature(crop)
        return self._score_crop(crop, key1, feature), self._score_crop(crop, key2, feature)

    def update(self, frame, pixel, now, frame_id=None):
        """喂入一帧 BGR/BGRA 截图与坐标映射函数 `pixel(x, y)`，更新隧铠模态。"""
        with self._lock:
            self.expire_if_lost(now)
            if self.templates is None or frame is None:
                return
            # 与 BikeHud 一致：持有上一帧引用防止对象地址复用，有 frame_id 时优先按 id 去重。
            if frame_id is None:
                if frame is self._frame:
                    return
                self._frame = frame
            elif frame_id == self._frame_id:
                return
            self._frame_id = frame_id
            token = self._pending_frame = object()

        # 特征提取不占用状态锁，音频线程读快照无需等待图像处理。
        def crop_box(name):
            bx0, by0, bx1, by1 = MECH_BOXES[name]
            x0, y0 = pixel(bx0, by0)
            x1, y1 = pixel(bx1, by1)
            return frame[max(0, y0):y1, max(0, x0):x1]

        top_crop = crop_box('top')
        l2_crop = crop_box('l2')
        r1_crop = crop_box('r1')
        r2_crop = crop_box('r2')

        top_mech, top_norm = self._score_pair(top_crop, 'top_mech', 'top_norm')
        l2_ground, l2_flight = self._score_pair(l2_crop, 'l2_ground', 'l2_flight')
        r1_ground, r1_flight = self._score_pair(r1_crop, 'r1_ground', 'r1_flight')

        # 战斗特效会改变顶部图标；普通角色特征低时，独立的侧槽可作正证据。
        not_norm = top_norm < 0.40
        top_ok = top_mech >= 0.55 and top_mech > top_norm + 0.15
        strong_flight = not_norm and (l2_flight >= 0.72 or r1_flight >= 0.72 or
                                       (l2_flight >= 0.55 and r1_flight >= 0.55))
        strong_ground = not_norm and not strong_flight and (l2_ground >= 0.75 or r1_ground >= 0.75)
        flight_hit = (top_ok and (l2_flight >= 0.55 or r1_flight >= 0.55)) or strong_flight
        ground_hit = not flight_hit and ((top_ok and (l2_ground >= 0.55 or r1_ground >= 0.55)) or strong_ground)
        top_only = top_mech >= 0.72 and top_mech > top_norm + 0.30 and not flight_hit and not ground_hit
        clear_normal = top_norm >= 0.65 and top_mech < 0.35 and max(l2_ground, l2_flight, r1_flight) < 0.45
        # 紫环仅能延续已确认的模态，不能凭一片紫光从普通角色进入机甲。
        ratio = r2_burst_ratio(r2_crop) if not_norm or ground_hit else 0.0
        continued = not_norm and (ratio >= 0.055 or max(l2_ground, l2_flight, r1_flight) >= 0.55)
        burst = ground_hit and ratio >= R2_BURST_THRESHOLD
        with self._lock:
            if token is not self._pending_frame:
                return
            if top_ok or strong_flight or strong_ground:
                self._last_strong_at = now
            if ground_hit:
                if burst:
                    self._overclock_streak += 1
                else:
                    self._overclock_streak = 0
            elif flight_hit:
                self._overclock_streak = 0

            if flight_hit:
                raw_mode = 'flight'
            elif ground_hit:
                raw_mode = 'overclock' if self._overclock_streak >= 2 else 'ground'
            elif top_only or (self.confirmed and continued and now - self._last_strong_at <= WEAK_CONTINUE_MAX_S):
                raw_mode = self._last_mode if self._last_mode in ('ground', 'overclock', 'flight') else 'ground'
            else:
                raw_mode = 'other'

            if raw_mode != 'other':
                self._last_seen = now
                was_confirmed = self.confirmed
                last_mode = self._last_mode
                self.state = (raw_mode, now + MECH_HUD_TTL)
                self._enter_streak += 1
                self._last_mode = raw_mode
                if not was_confirmed and self._enter_streak >= 2:
                    self.confirmed = True
                    self._events.append(('ww', 'mech_enter', raw_mode))
                    if raw_mode == 'flight':
                        self._events.append(('ww', 'mech_flight', 'on'))
                    elif raw_mode == 'overclock':
                        self._events.append(('ww', 'mech_overclock', 'ready'))
                elif was_confirmed:
                    if raw_mode == 'flight' and last_mode != 'flight':
                        self._events.append(('ww', 'mech_flight', 'on'))
                    elif raw_mode == 'overclock' and last_mode != 'overclock':
                        self._events.append(('ww', 'mech_overclock', 'ready'))
            else:
                self._enter_streak = 0
                if clear_normal:
                    self._exit_locked()

    def snapshot(self, now):
        """只读短租约；扳机释放不等同于确认退出。"""
        with self._lock:
            return self.state if self.confirmed and now < self.state[1] else ('other', 0.0)

    def expire_if_lost(self, now):
        """确认长时间失联时，仅发一次退出事件。"""
        with self._lock:
            if self._last_seen is not None and now >= self._last_seen + MECH_LOSS_CONFIRM_TTL:
                self._pending_frame = None
                self._exit_locked()

    def current(self, now):
        """兼容原调用方，在查询前推进长时失联。"""
        with self._lock:
            self.expire_if_lost(now)
            return self.snapshot(now)

    def poll_events(self):
        """取出并清空待消费的隧铠事件列表。"""
        with self._lock:
            events, self._events = self._events, []
            return events


def _scale_effect(zones, scale):
    scaled = [max(0, min(8, round(force * max(0.0, float(scale))))) for force in zones]
    return effect_zones(scaled)


def mech_trigger_effects(mode, pressed=(False, False), gain=1.0, left_gain=1.0, right_gain=1.0, side_off=(False, False)):
    """按隧铠模态生成 DualSense 左右扳机 11 字节效果（不接管侧返回 None）。"""
    if mode not in ('ground', 'overclock', 'flight') or gain <= 0:
        return (None, None)

    l_scale = max(0.0, float(gain)) * max(0.0, float(left_gain))
    r_scale = max(0.0, float(gain)) * max(0.0, float(right_gain))
    l_off, r_off = bool(side_off[0]), bool(side_off[1])

    if mode == 'ground':
        left_eff = None if l_off else _scale_effect(GROUND_L2_ZONES, l_scale)
        return (left_eff, None)
    if mode == 'overclock':
        left_eff = None if l_off else _scale_effect(GROUND_L2_ZONES, l_scale)
        right_eff = None if r_off else _scale_effect(OVERCLOCK_R2_ZONES, r_scale)
        return (left_eff, right_eff)

    # flight 模态：按下 L2 时使用渐进悬停/制动阻力，未按下保留轻待机段落。
    l_zones = FLIGHT_L2_ZONES if pressed[0] else FLIGHT_L2_IDLE_ZONES
    left_eff = None if l_off else _scale_effect(l_zones, l_scale)
    right_eff = None if r_off else _scale_effect(FLIGHT_R2_ZONES, r_scale)
    return (left_eff, right_eff)
