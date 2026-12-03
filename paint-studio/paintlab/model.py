"""笔迹（Stroke）与画布文档（CanvasDocument）。

一条笔迹 = 一次画笔提交：携带整数 RGB 颜色、整数不透明度，以及**有序**的
整点像素矩形序列（一次运笔的若干印章矩形，顺序即绘制顺序；矩形之间允许重叠，
重叠处按顺序继续 source-over）。

画布文档维护全局的笔迹 z 序（``strokes`` 列表，索引 0 在最底）。作者可以：

* 追加新笔迹（新笔迹天然排在末尾）；
* 把某个**未冻结**笔迹重排到任意位置（:meth:`CanvasDocument.move_stroke`）；
* 隐藏 / 显示某个笔迹（:meth:`CanvasDocument.set_visible`）。

“冻结”是**按块**生效的：一条横跨多块的笔迹可能只在某一块被烧录冻结，
``Stroke.consumed[block_key] = burn_id`` 记录它在哪个块被哪次烧录烤进底图；
在其它块它仍是可重排 / 可隐藏的活笔迹。
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field
from typing import Any

from .geometry import Rect, BlockGrid, block_key


@dataclass
class Stroke:
    id: str
    rects: list[Rect]
    r: int
    g: int
    b: int
    opacity: int
    seq: int
    visible: bool = True
    #: block_key -> 已把该笔迹在该块的贡献烤入底图的 burn_id
    consumed: dict[str, str] = field(default_factory=dict)
    #: 供稿编号；``None`` 表示画室自有（任何展览均可使用）。
    #: 旧存档里没有该字段的笔迹反序列化后同样是 ``None``。
    supplier: str | None = None

    def color_tuple(self) -> tuple[int, int, int]:
        return (self.r, self.g, self.b)

    def intersects_block(self, grid: BlockGrid, bx: int, by: int) -> bool:
        brect = grid.block_rect(bx, by)
        return any(rect.intersects(brect) for rect in self.rects)

    def block_keys(self, grid: BlockGrid) -> list[str]:
        keys: list[str] = []
        seen: set[str] = set()
        for rect in self.rects:
            for bx, by in grid.blocks_intersected_by(rect):
                k = block_key(bx, by)
                if k not in seen:
                    seen.add(k)
                    keys.append(k)
        return keys

    def is_frozen_in(self, key: str) -> bool:
        return key in self.consumed

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rects": [r.to_json() for r in self.rects],
            "color": [self.r, self.g, self.b],
            "opacity": self.opacity,
            "seq": self.seq,
            "visible": self.visible,
            "consumed": dict(self.consumed),
            "supplier": self.supplier,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Stroke":
        color = data["color"]
        supplier = data.get("supplier")  # 旧存档无此字段 → 画室自有
        return cls(
            id=str(data["id"]),
            rects=[Rect.from_json(r) for r in data["rects"]],
            r=int(color[0]),
            g=int(color[1]),
            b=int(color[2]),
            opacity=int(data["opacity"]),
            seq=int(data["seq"]),
            visible=bool(data.get("visible", True)),
            consumed={str(k): str(v) for k, v in data.get("consumed", {}).items()},
            supplier=str(supplier) if supplier is not None else None,
        )


class CanvasDocument:
    """画布文档：网格配置 + 全局有序笔迹列表 + 单调序列号。"""

    def __init__(self, width: int, height: int, block_size: int = 8):
        self.grid = BlockGrid(width, height, block_size)
        self.strokes: list[Stroke] = []
        self._seq_counter = itertools.count(0)
        self._stroke_number = 0

    # ------------------------------------------------------------------ #
    # 构造 / 持久化
    # ------------------------------------------------------------------ #

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "grid": self.grid.to_json(),
            "seq_counter": self._next_seq_value(),
            "stroke_number": self._stroke_number,
            "strokes": [s.to_dict() for s in self.strokes],
        }

    def _next_seq_value(self) -> int:
        # itertools.count 没有直接取值接口；seq 已显式保存在每条笔迹上，
        # 持久化时用 max(seq)+1 恢复单调时钟即可。
        return max((s.seq for s in self.strokes), default=-1) + 1

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CanvasDocument":
        grid_data = data["grid"]
        doc = cls(int(grid_data["width"]), int(grid_data["height"]), int(grid_data["block_size"]))
        doc.strokes = [Stroke.from_dict(s) for s in data.get("strokes", [])]
        doc._stroke_number = int(data.get("stroke_number", len(doc.strokes)))
        max_seq = max((s.seq for s in doc.strokes), default=-1)
        doc._seq_counter = itertools.count(max_seq + 1)
        return doc

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #

    def get(self, stroke_id: str) -> Stroke:
        for s in self.strokes:
            if s.id == stroke_id:
                return s
        raise KeyError(f"未知笔迹: {stroke_id}")

    def find(self, stroke_id: str) -> Stroke | None:
        return next((s for s in self.strokes if s.id == stroke_id), None)

    def index_of(self, stroke_id: str) -> int:
        for i, s in enumerate(self.strokes):
            if s.id == stroke_id:
                return i
        raise KeyError(f"未知笔迹: {stroke_id}")

    def current_seq(self) -> int:
        """最近一次分配的笔迹序列号；尚无笔迹时为 -1。

        烧录发起时刻记录该值作为屏障时钟：之后新笔迹拿到的 seq 严格更大，
        因而可被查询层判定为“追加在待定烧录之后”。
        """
        return max((s.seq for s in self.strokes), default=-1)

    def strokes_for_block(self, bx: int, by: int, *, include_consumed: bool = False) -> list[Stroke]:
        """按当前 z 序返回与块相交的笔迹。

        默认排除已在该块被确认烧录冻结的笔迹——它们已经在底图里，
        不再作为活层作用于该块。
        """
        key = block_key(bx, by)
        result: list[Stroke] = []
        for s in self.strokes:
            if not include_consumed and s.is_frozen_in(key):
                continue
            if s.intersects_block(self.grid, bx, by):
                result.append(s)
        return result

    # ------------------------------------------------------------------ #
    # 变更
    # ------------------------------------------------------------------ #

    def add_stroke(
        self,
        rects: list[Rect | list[int]],
        color: tuple[int, int, int] | list[int],
        opacity: int,
        stroke_id: str | None = None,
        visible: bool = True,
        supplier: str | None = None,
    ) -> Stroke:
        """追加一条新笔迹（排在 z 序末尾，seq 单调递增）。

        ``supplier`` 是可选的供稿编号；缺省 / ``None`` 表示画室自有，
        任何展览的印样下载都可使用。
        """
        parsed_rects = [r if isinstance(r, Rect) else Rect.from_json(r) for r in rects]
        if not parsed_rects:
            raise ValueError("笔迹至少包含一个矩形")
        r, g, b = int(color[0]), int(color[1]), int(color[2])
        if not (0 <= opacity <= 255):
            raise ValueError("不透明度整数必须在 0..255")
        if supplier is not None:
            if not isinstance(supplier, str) or not supplier.strip():
                raise ValueError("供稿编号必须是非空字符串")
            supplier = supplier.strip()
        # 矩形必须完全落在画布内（整点像素矩形提交边界）。
        for rect in parsed_rects:
            if rect.x0 < 0 or rect.y0 < 0 or rect.x1 > self.grid.width or rect.y1 > self.grid.height:
                raise ValueError(f"矩形 {rect.to_json()} 超出画布 {self.grid.width}x{self.grid.height}")
        self._stroke_number += 1
        if stroke_id is None:
            stroke_id = f"stroke-{self._stroke_number}"
        elif self.find(stroke_id) is not None:
            raise ValueError(f"笔迹 id 已存在: {stroke_id}")
        seq = next(self._seq_counter)
        stroke = Stroke(
            id=stroke_id,
            rects=parsed_rects,
            r=r, g=g, b=b,
            opacity=opacity,
            seq=seq,
            visible=visible,
            supplier=supplier,
        )
        self.strokes.append(stroke)
        return stroke

    def move_stroke(self, stroke_id: str, target_index: int) -> Stroke:
        """把笔迹移动到 z 序的目标下标（0 = 最底，len-1 = 最顶）。

        已在某块冻结只影响该块合成时是否跳过；全局重排始终允许，
        因为同一条笔迹可能仍在其它未烧块上作为活层。
        """
        i = self.index_of(stroke_id)
        if not (0 <= target_index < len(self.strokes)):
            raise IndexError(f"目标顺序下标越界: {target_index}")
        stroke = self.strokes.pop(i)
        self.strokes.insert(target_index, stroke)
        return stroke

    def move_stroke_after(self, stroke_id: str, after_id: str | None) -> Stroke:
        """把笔迹移动到 ``after_id`` 之后；``after_id=None`` 表示移到最底。"""
        stroke = self.get(stroke_id)
        self.strokes.remove(stroke)
        if after_id is None:
            self.strokes.insert(0, stroke)
        else:
            self.strokes.index(self.get(after_id))
            self.strokes.insert(self.strokes.index(self.get(after_id)) + 1, stroke)
        return stroke

    def set_visible(self, stroke_id: str, visible: bool) -> Stroke:
        stroke = self.get(stroke_id)
        stroke.visible = bool(visible)
        return stroke

    def hide_stroke(self, stroke_id: str) -> Stroke:
        return self.set_visible(stroke_id, False)

    def show_stroke(self, stroke_id: str) -> Stroke:
        return self.set_visible(stroke_id, True)

    def mark_consumed_in_block(self, stroke_id: str, key: str, burn_id: str) -> None:
        """烧录确认后调用：把该笔迹在指定块的贡献标记为已冻结。"""
        self.get(stroke_id).consumed[key] = burn_id

    def z_order_ids(self) -> list[str]:
        return [s.id for s in self.strokes]
