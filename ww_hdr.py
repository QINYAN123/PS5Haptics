"""只读解析 RenoDX 配置及色域事件，将线性 scRGB 半精度区域转为 BGR。"""
from dataclasses import dataclass, replace
from functools import lru_cache
import math
import os
from pathlib import Path
import re
import time
from typing import Literal

import numpy as np

from ww_geometry import Rect, clamp_rect

GammaMode = Literal["srgb", "2.2"]
_SETTING = re.compile(r"^\s*(ToneMapUINits|SwapChainGammaCorrection)\s*=\s*([^;#\s]+)\s*(?:[;#].*)?$", re.I)
_COLOR = re.compile(rb"SetColorSpace1\s*\(\s*ColorSpace\s*=\s*(\d{1,10})\b", re.I)
_RESIZE = re.compile(rb"\bResizeBuffers(?:1)?\b", re.I)


@dataclass(frozen=True, slots=True)
class HDRSettings:
    """有效界面亮度、编码曲线和配置来源。默认亮度不作为 RenoDX 证据。"""
    ui_nits: float = 203.0
    gamma_mode: GammaMode = "srgb"
    renodx: bool = False


def parse_ini(text: str, previous: HDRSettings = HDRSettings()) -> HDRSettings:
    """逐行读取已知键，跳过无键名行、非有限数和越界值，保留上次有效配置。"""
    settings = previous
    for line in text.lstrip("\ufeff").splitlines():
        match = _SETTING.match(line)
        if not match:
            continue
        key, raw = match.groups()
        try:
            value = float(raw)
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        if key.lower() == "tonemapuinits":
            if 40 <= value <= 1000:
                settings = replace(settings, ui_nits=value, renodx=True)
        else:
            settings = replace(settings, gamma_mode="2.2" if value == 2 else "srgb")
    return settings


def _read_text(path: Path) -> str:
    """按 utf-8-sig → mbcs → gbk → utf-8(ignore) 顺序解码配置文件。"""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "mbcs", "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="ignore")


class HDRMonitor:
    """只跟踪调用方已确认的 Win64 目录。每次轮询从上次偏移增量读取日志。"""

    def __init__(self, win64: Path, recovery: bool = True) -> None:
        self.directory = Path(win64)
        self.recovery = recovery
        self.settings = HDRSettings()
        self.in_recovery = False
        self._ini_key: tuple[int, int, int] | None = None
        self._identity: tuple[int, int] | None = None
        self._reset_log()

    def _reset_log(self) -> None:
        """新文件或截断表示新会话，不沿用旧色域或未完成行。"""
        self._offset = 0
        self._pending = b""
        self._tail = b""
        self.color_space = "unknown"
        self.hdr_seen = False
        self.resize_at: float | None = None
        self.in_recovery = False

    def _read_config(self) -> None:
        path = self.directory / "ReShade.ini"
        try:
            info = path.stat()
            key = info.st_ino, info.st_mtime_ns, info.st_size
            if key != self._ini_key:
                self.settings = parse_ini(_read_text(path))
                self._ini_key = key
        except FileNotFoundError:
            self.settings = HDRSettings()
            self._ini_key = None
            self.in_recovery = False
        except OSError:
            pass

    def _feed(self, data: bytes, now: float) -> None:
        """仅消费完整行。多次连续调整尺寸不会延后第一次掉色域的超时。"""
        lines = (self._pending + data).split(b"\n")
        self._pending = lines.pop()[-65536:]
        for line in lines:
            match = _COLOR.search(line)
            if match:
                # 仅认 DXGI 标准枚举：0=SDR、1=线性 scRGB、12=PQ；10 为 YCbCr，避免误判为 HDR。
                value = int(match[1])
                self.color_space = {0: 'sdr', 1: 'scrgb', 12: 'pq'}.get(value, 'unknown')
                self.hdr_seen = value in (1, 12)
                self.resize_at = None
                self.in_recovery = False
            elif self.hdr_seen and self.resize_at is None and _RESIZE.search(line):
                self.resize_at = now

    def _read_log(self, now: float) -> None:
        with (self.directory / "ReShade.log").open("rb") as log:
            stat = os.fstat(log.fileno())
            identity = stat.st_dev, stat.st_ino
            # 额外核对末尾少量字节，识别两次轮询之间截断又写回原长度的情况。
            log.seek(self._offset - len(self._tail))
            if (identity != self._identity or stat.st_size < self._offset
                    or log.read(len(self._tail)) != self._tail):
                self._reset_log()
                self._identity = identity
            log.seek(self._offset)
            while self._offset < stat.st_size:
                data = log.read(min(65536, stat.st_size - self._offset))
                if not data:
                    break
                self._feed(data, now)
                self._offset += len(data)
                self._tail = (self._tail + data)[-64:]

    def poll(self, now: float | None = None) -> HDRSettings:
        """返回本次有效值。仅有 RenoDX 亮度配置且本会话确认过 HDR 才临时降级。"""
        now = time.monotonic() if now is None else now
        self._read_config()
        try:
            self._read_log(now)
        except FileNotFoundError:
            self._reset_log()
        except OSError:
            return self.settings
        self.in_recovery = bool(
            self.recovery and self.settings.renodx and self.color_space == "pq"
            and self.resize_at is not None and now - self.resize_at >= 2.0
        )
        if self.in_recovery:
            return replace(self.settings, ui_nits=98.0)
        return self.settings


@lru_cache(maxsize=8)
def build_lut(ui_nits: float, gamma_mode: GammaMode) -> np.ndarray:
    """按半精度原始位模式索引只读 64 KiB 表。量化后非负区间单调不减。"""
    if not 40 <= ui_nits <= 1000 or gamma_mode not in ("srgb", "2.2"):
        raise ValueError("无效亮度或编码曲线")
    values = np.arange(65536, dtype=np.uint16).view(np.float16).astype(np.float64)
    values = np.nan_to_num(values, nan=0.0, neginf=0.0, posinf=65504.0)
    linear = np.clip(values * (80.0 / ui_nits), 0.0, 1.0)
    if gamma_mode == "2.2":
        encoded = linear ** (1 / 2.2)
    else:
        encoded = np.where(linear <= 0.0031308, linear * 12.92, 1.055 * linear ** (1 / 2.4) - 0.055)
    result = np.rint(encoded * 255).astype(np.uint8)
    result.setflags(write=False)
    return result


def rgba_to_bgr(frame: np.ndarray, ui_nits: float, gamma_mode: GammaMode = "srgb",
                roi: Rect | None = None) -> np.ndarray:
    """先裁剪再查表，忽略透明度，兼容带行间距的 FP16 或等价原始 uint16 视图。"""
    if frame.ndim != 3 or frame.shape[2] != 4 or frame.dtype not in (np.float16, np.uint16):
        raise ValueError("输入须为四通道半精度或 uint16 数组")
    if roi is not None:
        l, t, r, b = clamp_rect(roi, frame.shape[1], frame.shape[0])
        frame = frame[t:b, l:r]
    return build_lut(ui_nits, gamma_mode)[frame[..., 2::-1].view(np.uint16)]
