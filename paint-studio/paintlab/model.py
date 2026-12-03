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

from .geometry import Rect, BlockGrid, block_key, parse_block_key


@dataclass
class ResolvedLayer:
    """某一块在某一时刻实际参与合成的笔迹层。

    ``stroke`` 是全局笔迹（几何 / 颜色不可变）；``visible`` / ``opacity``
    是**该块实际生效**的值——可能来自块级覆盖（区域校样合入），缺省回退到
    笔迹自身的全局 ``visible`` / ``opacity``。
    """

    stroke: "Stroke"
    visible: bool
    opacity: int


@dataclass
class BlockLayerState:
    """一个块的“实际笔迹状态”：块内从底到顶的顺序与块级属性覆盖。

    * ``order`` 为块内活笔迹 id 的底→顶序列。为空（或缺省）时，块顺序
      派生自文档全局 z 序按块过滤——这是所有旧存档 / 未做过校样合入的块
      的默认形态；区域校样合入后这里会写入该块独立的合并顺序，于是同一条
      跨块笔迹可以在不同块拥有不同的前后关系。
    * ``visible`` / ``opacity`` 是 ``stroke_id -> 块内生效值`` 的覆盖表；
      表中没有的笔迹回退到 :attr:`Stroke.visible` / :attr:`Stroke.opacity`。
    """

    key: str
    order: list[str] = field(default_factory=list)
    visible: dict[str, bool] = field(default_factory=dict)
    opacity: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "order": list(self.order),
            "visible": {k: bool(v) for k, v in self.visible.items()},
            "opacity": {k: int(v) for k, v in self.opacity.items()},
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BlockLayerState":
        return cls(
            key=str(data["key"]),
            order=[str(x) for x in data.get("order", [])],
            visible={str(k): bool(v) for k, v in data.get("visible", {}).items()},
            opacity={str(k): int(v) for k, v in data.get("opacity", {}).items()},
        )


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
        #: block_key -> 块实际笔迹状态（校样合入后可能与全局 z 序不同）。
        #: 未出现的块一律按全局 z 序过滤、回退笔迹全局属性渲染。
        self.block_states: dict[str, BlockLayerState] = {}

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
            "block_states": [
                self.block_states[k].to_dict() for k in sorted(self.block_states)
            ],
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
        for bs_data in data.get("block_states", []):
            bs = BlockLayerState.from_dict(bs_data)
            doc.block_states[bs.key] = bs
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
    # 块实际状态（区域校样合入后的块级顺序 / 属性）
    # ------------------------------------------------------------------ #

    def block_state(self, key: str, *, create: bool = False) -> BlockLayerState | None:
        bs = self.block_states.get(key)
        if bs is None and create:
            bs = BlockLayerState(key=key)
            self.block_states[key] = bs
        return bs

    def effective_visible(self, stroke: Stroke, key: str) -> bool:
        bs = self.block_states.get(key)
        if bs is not None and stroke.id in bs.visible:
            return bool(bs.visible[stroke.id])
        return bool(stroke.visible)

    def effective_opacity(self, stroke: Stroke, key: str) -> int:
        bs = self.block_states.get(key)
        if bs is not None and stroke.id in bs.opacity:
            return int(bs.opacity[stroke.id])
        return int(stroke.opacity)

    def resolved_layers(self, bx: int, by: int) -> list[ResolvedLayer]:
        """返回某块**实际**的合成层栈（底→顶），含块级可见性 / 不透明度。

        顺序优先取该块自己的 ``BlockLayerState.order``（校样合入后可能与
        全局 z 序不同）；缺失 / 陈旧的 id 会被过滤或补到末尾，保证返回的
        笔迹集合与 :meth:`strokes_for_block` 完全一致。没有块级顺序时直接
        按全局 z 序过滤——这是旧行为，已有测试与烧录语义保持不变。
        """
        key = block_key(bx, by)
        candidates = self.strokes_for_block(bx, by)  # 全局 z 序、排除该块冻结
        bs = self.block_states.get(key)
        if bs is None or not bs.order:
            ordered = candidates
        else:
            by_id = {s.id: s for s in candidates}
            ordered_ids: list[str] = []
            seen: set[str] = set()
            for sid in bs.order:
                if sid in by_id and sid not in seen:
                    ordered_ids.append(sid)
                    seen.add(sid)
            # 防御性补齐：任何与块相交且未冻结、但块顺序里漏掉的笔迹
            # （例如旧存档 / 直接改模型）按全局顺序接到末尾。
            for s in candidates:
                if s.id not in seen:
                    ordered_ids.append(s.id)
                    seen.add(s.id)
            ordered = [by_id[sid] for sid in ordered_ids]
        return [
            ResolvedLayer(
                stroke=s,
                visible=self.effective_visible(s, key),
                opacity=self.effective_opacity(s, key),
            )
            for s in ordered
        ]

    def resolved_order_ids(self, bx: int, by: int) -> list[str]:
        return [layer.stroke.id for layer in self.resolved_layers(bx, by)]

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
        # 新笔迹追加在它经过的**每一个块**的最上方：已有独立块顺序的块
        # 显式追加；没有块顺序的块派生自全局 z 序，而新笔迹已在全局末尾。
        for key in stroke.block_keys(self.grid):
            bs = self.block_states.get(key)
            if bs is not None and stroke.id not in bs.order:
                bs.order.append(stroke.id)
        return stroke

    def move_stroke(self, stroke_id: str, target_index: int) -> Stroke:
        """把笔迹移动到 z 序的目标下标（0 = 最底，len-1 = 最顶）。

        已在某块冻结只影响该块合成时是否跳过；全局重排始终允许，
        因为同一条笔迹可能仍在其它未烧块上作为活层。全局移动还会按
        :meth:`_propagate_global_move` 的规则传播到每个仍可编辑的块。
        """
        i = self.index_of(stroke_id)
        if not (0 <= target_index < len(self.strokes)):
            raise IndexError(f"目标顺序下标越界: {target_index}")
        old_global = self.z_order_ids()
        stroke = self.strokes.pop(i)
        self.strokes.insert(target_index, stroke)
        self._propagate_global_move(stroke, old_global)
        return stroke

    def move_stroke_after(self, stroke_id: str, after_id: str | None) -> Stroke:
        """把笔迹移动到 ``after_id`` 之后；``after_id=None`` 表示移到最底。"""
        stroke = self.get(stroke_id)
        old_global = self.z_order_ids()
        self.strokes.remove(stroke)
        if after_id is None:
            self.strokes.insert(0, stroke)
        else:
            self.strokes.index(self.get(after_id))
            self.strokes.insert(self.strokes.index(self.get(after_id)) + 1, stroke)
        self._propagate_global_move(stroke, old_global)
        return stroke

    def _propagate_global_move(self, stroke: Stroke, old_global_ids: list[str]) -> None:
        """全局移动一笔后，把移动按题目规则落实到它仍可编辑的每个块。

        对每个块：在**全局新顺序**里找位于该笔之前、离它最近且在该块
        仍可编辑的前一笔 ``anchor``；把该笔放到块内 ``anchor`` 之后；
        没有这样的前一笔就放到块最底层。块内其它笔迹保持彼此原有顺序。

        没有独立块顺序（``BlockLayerState.order`` 为空）的块，其顺序本来
        就派生自全局 z 序过滤，全局移动后的过滤结果与本规则等价，无需物化。
        """
        new_global = self.z_order_ids()
        try:
            new_pos = new_global.index(stroke.id)
        except ValueError:
            return
        # 全局新顺序中 S 之前的笔迹，按“离 S 最近 → 最远”排列。
        preceding_nearest_first = list(reversed(new_global[:new_pos]))
        for key in stroke.block_keys(self.grid):
            if stroke.is_frozen_in(key):
                continue  # 该块已把此笔烤入底图，不再有块内活层
            bs = self.block_states.get(key)
            if bs is None or not bs.order:
                # 派生块顺序：过滤新全局序即满足“最近前一笔”规则。
                continue
            bx, by = parse_block_key(key)
            editable = {s.id for s in self.strokes_for_block(bx, by)}
            anchor: str | None = None
            for pid in preceding_nearest_first:
                if pid in editable:
                    anchor = pid
                    break
            if stroke.id in bs.order:
                bs.order.remove(stroke.id)
            if anchor is None:
                bs.order.insert(0, stroke.id)  # 块最底层
            elif anchor in bs.order:
                bs.order.insert(bs.order.index(anchor) + 1, stroke.id)
            else:
                # 防御：anchor 是该块可编辑笔迹却不在显式顺序里（异常存档），
                # 先按解析顺序补齐 anchor，再把 S 放在它之后。
                bs.order.append(anchor)
                bs.order.insert(bs.order.index(anchor) + 1, stroke.id)

    def set_visible(self, stroke_id: str, visible: bool) -> Stroke:
        """全局隐藏 / 显示一笔，并对它**仍可编辑的各块**生效。"""
        stroke = self.get(stroke_id)
        stroke.visible = bool(visible)
        for key in stroke.block_keys(self.grid):
            if stroke.is_frozen_in(key):
                continue  # 已在该块烧入底图，全局显隐不影响底图
            bs = self.block_state(key, create=True)
            bs.visible[stroke.id] = stroke.visible
        return stroke

    def set_opacity(self, stroke_id: str, opacity: int) -> Stroke:
        """全局修改一笔的整数不透明度（0–255），并传播到仍可编辑的各块。"""
        if isinstance(opacity, bool) or not isinstance(opacity, int):
            raise TypeError(f"不透明度必须是整数，得到 {type(opacity)!r}")
        if not (0 <= opacity <= 255):
            raise ValueError(f"不透明度整数必须在 0..255，得到 {opacity}")
        stroke = self.get(stroke_id)
        stroke.opacity = opacity
        for key in stroke.block_keys(self.grid):
            if stroke.is_frozen_in(key):
                continue
            bs = self.block_state(key, create=True)
            bs.opacity[stroke.id] = opacity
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
