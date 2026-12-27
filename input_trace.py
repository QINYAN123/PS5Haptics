"""只在内存中保留最近的输入层变化。只读诊断，不干预映射或发包。"""
from collections import Counter, deque
from dataclasses import dataclass
from threading import Lock
from time import perf_counter_ns

# ASB 将十字键编码成四个方向位，诊断时统一还原为 HID 的 0..8。
_HAT = {mask: hat for hat, mask in enumerate((1, 9, 8, 10, 2, 6, 4, 5, 0))}
LAYERS = ("raw_hid", "mapped", "gated", "asb_sent")


@dataclass(frozen=True, slots=True)
class EdgeRecord:
    """同一输入序号对应多层，hid_seq 是可回绕的原始八位计数器。"""
    sequence: int
    hid_seq: int
    timestamp_ns: int
    layer: str
    buttons: int
    hat: int
    l2: int
    r2: int
    rising: tuple[str, ...]
    falling: tuple[str, ...]
    repeated: tuple[str, ...]
    asb_packet: bytes | None


class InputTrace:
    """记录按键电平及边沿。持续按住不报警，物理释放或断连结束本轮。"""

    def __init__(self, capacity: int = 4096) -> None:
        """容量按层记录计，环满时只丢弃最旧记录。关闭时调用方不创建实例。"""
        if capacity < 1:
            raise ValueError("记录容量必须为正数")
        self._rows: deque[EdgeRecord] = deque(maxlen=capacity)
        self._lock = Lock()
        self._sequence = 0
        self._hid_seq = 0
        self._held: dict[str, set[str]] = {}
        self._seen: dict[str, set[str]] = {}

    def record(self, layer: str, data: bytes, *, swapped: bool = False) -> None:
        """由 HID 线程按顺序调用。仅在发送成功后记录 ASB 层。"""
        if layer == "asb_sent":
            if len(data) != 33:
                raise ValueError("ASB 输入必须为 33 字节")
            l2, r2, hat, buttons = data[4], data[5], _HAT.get(data[6], 8), data[8]
        elif layer in LAYERS:
            l2, r2, hat, buttons = data[5], data[6], data[8] & 15, data[9]
        else:
            raise ValueError(layer)
        held = {key for key, mask in (("L1", 1), ("R1", 2), ("L2", 4), ("R2", 8)) if buttons & mask}
        if hat < 8:
            held.add(f"Hat{hat}")
        with self._lock:
            if layer == "raw_hid":
                self._sequence += 1
                self._hid_seq = data[7]
            old = self._held.get(layer, set())
            self._held[layer] = held
            rising = held - old
            # 数字位早于模拟值释放时仍算同一行程。摩托模式下按交换后的目标键计数。
            if layer in ("raw_hid", "mapped"):
                active = held.copy()
                if r2 > 8:
                    active.add("R2")
                if l2 > 8:
                    active.add("L2")
                if layer == "raw_hid":
                    for name in ("raw_hid", "mapped"):
                        self._seen.setdefault(name, set()).intersection_update(active)
                else:
                    if swapped:
                        swap = {"R1": "R2", "R2": "R1"}
                        active = {swap.get(key, key) for key in active}
                    for name in ("gated", "asb_sent"):
                        self._seen.setdefault(name, set()).intersection_update(active)
            seen = self._seen.setdefault(layer, set())
            repeated = rising & seen
            seen.update(rising)
            self._rows.append(EdgeRecord(self._sequence, self._hid_seq, perf_counter_ns(), layer,
                                         buttons, hat, l2, r2, tuple(sorted(rising)),
                                         tuple(sorted(old - held)), tuple(sorted(repeated)),
                                         bytes(data) if layer == 'asb_sent' else None))

    def disconnect(self) -> None:
        """保留已有证据，清除跨设备边沿基线。"""
        with self._lock:
            self._held.clear()
            self._seen.clear()

    def snapshot(self) -> tuple[EdgeRecord, ...]:
        """返回不可变副本，格式化期间不占用写锁。"""
        with self._lock:
            return tuple(self._rows)

    def format_summary(self) -> str:
        """按层汇总升降沿及异常序号，不含路径或设备标识。"""
        rows = self.snapshot()
        lines = [f"输入边沿记录 {len(rows)} 条"]
        for layer in LAYERS:
            group = [r for r in rows if r.layer == layer]
            up = Counter(k for r in group for k in r.rising)
            down = Counter(k for r in group for k in r.falling)
            alarms = [(r.sequence, r.hid_seq, r.timestamp_ns, r.repeated) for r in group if r.repeated]
            lines.append(f"{layer} {len(group)} 包，上升 {dict(up)}，下降 {dict(down)}，重复 {len(alarms)} {alarms[-5:]}")
        return "\n".join(lines)
