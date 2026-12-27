"""以 3840×2160 为标定画布的 HUD 几何工具。矩形右边和下边均不包含。"""
from collections.abc import Iterable
from typing import Literal, NamedTuple

import numpy as np

Anchor = Literal["bottom_right", "hcenter", "vcenter", "top_left", "stretch"]


class Rect(NamedTuple):
    """物理像素边界，可直接用于 DXGI 区域或数组切片。"""
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        """矩形宽度。"""
        return self.right - self.left

    @property
    def height(self) -> int:
        """矩形高度。"""
        return self.bottom - self.top

    def offset(self, dx: int, dy: int) -> "Rect":
        """平移到客户区、桌面或合并区域坐标系。"""
        return Rect(self.left + dx, self.top + dy, self.right + dx, self.bottom + dy)


def map_box(box: Rect, width: int, height: int, anchor: Anchor = "bottom_right") -> Rect:
    """映射基准框。水平居中按画布中心偏移，垂直居中保留左边距，默认贴右。

    高度始终按客户区高度等比换算，因此垂直居中与顶部锚定的纵坐标相同。
    只有显式 stretch 才分别缩放横纵轴。允许框越界，由调用方按需裁剪。
    """
    if width <= 0 or height <= 0:
        raise ValueError("客户区尺寸必须为正数")
    sy = height / 2160
    sx = width / 3840 if anchor == "stretch" else sy
    if anchor == "bottom_right":
        dx = width - 3840 * sx
    elif anchor == "hcenter":
        dx = (width - 3840 * sx) / 2
    elif anchor in ("top_left", "vcenter", "stretch"):
        dx = 0.0
    else:
        raise ValueError(f"未知锚点 {anchor}")
    l, t, r, b = box
    return Rect(round(l * sx + dx), round(t * sy), round(r * sx + dx), round(b * sy))


def clamp_rect(box: Rect, width: int, height: int) -> Rect:
    """裁剪至本地画布，完全在外的区域返回零面积框，禁止负索引回绕。"""
    if width < 0 or height < 0:
        raise ValueError("画布尺寸不能为负数")
    l, t, r, b = box
    x = min(width, max(0, l))
    y = min(height, max(0, t))
    return Rect(x, y, max(x, min(width, r)), max(y, min(height, b)))


def merge_rois(boxes: Iterable[Rect]) -> Rect:
    """返回全部有效区域的最小外接框，空集合返回原点空框。"""
    valid = [b for b in boxes if b.width > 0 and b.height > 0]
    if not valid:
        return Rect(0, 0, 0, 0)
    return Rect(min(b.left for b in valid), min(b.top for b in valid),
                max(b.right for b in valid), max(b.bottom for b in valid))


def split_rois(frame: np.ndarray, boxes: Iterable[Rect],
               origin: tuple[int, int] = (0, 0)) -> list[np.ndarray]:
    """按传入顺序切分视图。整帧原点为零，合并抓取时传入外接框左上角。"""
    h, w = frame.shape[:2]
    ox, oy = origin
    local = (clamp_rect(b.offset(-ox, -oy), w, h) for b in boxes)
    return [frame[t:b, l:r] for l, t, r, b in local]
