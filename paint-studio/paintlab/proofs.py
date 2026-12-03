"""区域校样（Regional Proof）：多块试调、独立预览、三方合并与冲突判定。

业务流程（对应题目语义）：

1. **创建校样**时指定一个或多个图块；对每块记录当时的
   * 已确认底图（``ProofBlock.base_image``，块内有理图像的不可变快照，
     即该块最近一次已确认烧录的候选图；没有则透明底）；
   * 当时全部**可编辑笔迹**（与块相交、未在该块被烧录冻结；
     全局隐藏的笔迹也照样记录，因为“隐藏着的可编辑笔迹也能参与校对”），
     以及每笔当时在该块的可见性 / 不透明度 / 底→顶顺序（基准）。
2. 校样内可以**按块**调整这些笔迹的可见性、不透明度（0–255 整数）与
   从底到顶的顺序；预览始终把校样状态叠在**创建时的底图快照**上，
   与后来的原画编辑完全脱钩，合入前不触碰原画。
   同一条横跨多块的笔迹在校样里按块各自保存状态，调一块不影响另一块。
3. **合入**以创建时状态为基准做三方合并：
   * 每个 ``(块, 笔迹)`` 的可见性 / 不透明度分别比较：只有单边改 → 采纳
     该边；两边改成相同值 → 采纳一次；两边改成不同值 → 该块冲突；
   * 创建时已有的每对笔迹，按相对前后做同样的三方关系合并；
   * 原画后来新增的笔迹，保持合入时原画中的相对前后，并以原画中的
     跨层关系参与整体顺序；
   * 所有顺序关系构成有向约束图，必须能同时成立（无环），否则该块冲突；
   * 任一选中块冲突（含待定烧录 / 创建后新确认烧录的守门失败），
     整份校样不写入原画，错误体逐块给出块键与原因。

持久化：:class:`Proof` 随后端 ``state.json`` 一起原子落盘（见
``backend.PaintBackend``），重启后未合入校样可继续编辑 / 合入，
已合入的块级状态保存在 ``CanvasDocument.block_states`` 中。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .image import RationalImage
from .geometry import Rect
from .model import CanvasDocument, ResolvedLayer, Stroke
from .station import _now_iso


class ProofError(RuntimeError):
    """区域校样相关错误基类。"""


class ProofNotFoundError(ProofError):
    """引用了不存在的校样编号。"""


class ProofStateError(ProofError):
    """校样状态不允许该操作（已合入 / 已失效 / 已丢弃）。"""


class ProofConflictError(ProofError):
    """合入存在一个或多个块冲突；此时整份校样未写入原画。"""

    def __init__(self, conflicts: list[dict[str, Any]]):
        self.conflicts = conflicts
        summary = "；".join(
            f"块 {c.get('block_key')}: " + " / ".join(c.get("reasons", []))
            for c in conflicts
        )
        super().__init__(f"校样合入冲突（整份校样未写入）：{summary}")


def require_opacity(value: Any) -> int:
    """校验不透明度为 0..255 的整数（拒绝布尔与浮点）。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"不透明度必须是 0..255 的整数，得到 {value!r}")
    if not (0 <= value <= 255):
        raise ValueError(f"不透明度整数必须在 0..255，得到 {value}")
    return value


@dataclass
class ProofLayer:
    """校样中某块内一条可编辑笔迹的基准值、校样工作值与不可变几何快照。

    ``rects`` / ``r,g,b`` 是创建校样时从笔迹拷贝的不可变部分——校样预览
    因此完全自包含：之后原画即便重置画布（笔迹从文档消失），已失效校样的
    预览仍可渲染（只是不能再调整 / 合入）。
    """

    stroke_id: str
    #: 创建校样时该块实际生效的值（三方合并的基准）。
    base_visible: bool
    base_opacity: int
    #: 校样内当前调整值。
    visible: bool
    opacity: int
    rects: list[Rect] = field(default_factory=list)
    r: int = 0
    g: int = 0
    b: int = 0
    supplier: str | None = None

    def snapshot_stroke(self) -> Stroke:
        """用快照几何 / 颜色构造一个仅用于预览合成的笔迹对象。"""
        return Stroke(
            id=self.stroke_id,
            rects=list(self.rects),
            r=int(self.r), g=int(self.g), b=int(self.b),
            opacity=int(self.opacity),
            seq=-1,
            visible=bool(self.visible),
            supplier=self.supplier,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "stroke_id": self.stroke_id,
            "base_visible": bool(self.base_visible),
            "base_opacity": int(self.base_opacity),
            "visible": bool(self.visible),
            "opacity": int(self.opacity),
            "rects": [r.to_json() for r in self.rects],
            "color": [int(self.r), int(self.g), int(self.b)],
            "supplier": self.supplier,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProofLayer":
        color = data.get("color", [0, 0, 0])
        rects = [Rect.from_json(r) for r in data.get("rects", [])]
        supplier = data.get("supplier")
        return cls(
            stroke_id=str(data["stroke_id"]),
            base_visible=bool(data["base_visible"]),
            base_opacity=int(data["base_opacity"]),
            visible=bool(data["visible"]),
            opacity=int(data["opacity"]),
            rects=rects,
            r=int(color[0]), g=int(color[1]), b=int(color[2]),
            supplier=str(supplier) if supplier is not None else None,
        )


@dataclass
class ProofBlock:
    """一份校样对一个图块的全部快照与调整状态。"""

    key: str
    bx: int
    by: int
    #: 创建时该块最近一次已确认烧录的 burn_id；无已确认底图为 None。
    base_burn_id: str | None
    #: 创建时的已确认底图快照（块内局部有理图像）。
    base_image: RationalImage
    #: 创建时该块可编辑笔迹的底→顶顺序（三方合并的顺序基准）。
    base_order: list[str]
    #: 校样内当前的底→顶顺序（始终是 base_order 同一集合的排列）。
    order: list[str]
    layers: dict[str, ProofLayer] = field(default_factory=dict)

    def layer_ids(self) -> list[str]:
        return list(self.order)

    def get_layer(self, stroke_id: str) -> ProofLayer:
        if stroke_id not in self.layers:
            raise KeyError(f"校样块 {self.key} 不含笔迹 {stroke_id}（它不是创建时该块的可编辑笔迹）")
        return self.layers[stroke_id]

    # -- 校样内调整（只改校样状态，不碰原画） --------------------------- #

    def set_visibility(self, stroke_id: str, visible: bool) -> ProofLayer:
        layer = self.get_layer(stroke_id)
        layer.visible = bool(visible)
        return layer

    def set_opacity(self, stroke_id: str, opacity: int) -> ProofLayer:
        layer = self.get_layer(stroke_id)
        layer.opacity = require_opacity(opacity)
        return layer

    def set_order(self, order: Any) -> list[str]:
        """整体设置底→顶顺序；必须是创建时全部笔迹 id 的精确排列。"""
        if not isinstance(order, (list, tuple)) or not all(isinstance(x, str) for x in order):
            raise ValueError("order 必须是笔迹 id 字符串数组（从底到顶）")
        new_order = [str(x) for x in order]
        expected = set(self.base_order)
        if len(new_order) != len(set(new_order)):
            raise ValueError("order 中存在重复笔迹 id")
        if set(new_order) != expected:
            missing = sorted(expected - set(new_order))
            extra = sorted(set(new_order) - expected)
            raise ValueError(
                f"order 必须恰好包含该块创建时的 {len(expected)} 条可编辑笔迹；"
                f"缺少 {missing}，多出 {extra}"
            )
        self.order = new_order
        return list(self.order)

    def move_layer(self, stroke_id: str, *, index: int | None = None, after_id: str | None = ...) -> list[str]:
        """在块内移动一条校样笔迹。

        两种定位：``index`` 为目标下标（0=最底）；或 ``after_id`` 为锚点
        （``None`` 表示移到最底）。返回新顺序。
        """
        if stroke_id not in self.order:
            raise KeyError(f"校样块 {self.key} 不含笔迹 {stroke_id}")
        self.order.remove(stroke_id)
        if index is not None:
            if isinstance(index, bool) or not isinstance(index, int):
                raise ValueError("index 必须是整数")
            if not (0 <= index <= len(self.order)):
                raise IndexError(f"目标顺序下标越界: {index}（当前 {len(self.order)} 层）")
            self.order.insert(index, stroke_id)
        elif after_id is not ...:
            if after_id is None:
                self.order.insert(0, stroke_id)
            else:
                after_id = str(after_id)
                if after_id not in self.order:
                    raise KeyError(f"锚点笔迹不在校样块 {self.key} 中: {after_id}")
                self.order.insert(self.order.index(after_id) + 1, stroke_id)
        else:
            # 未给定位参数：放到最顶（追加）。
            self.order.append(stroke_id)
        return list(self.order)

    def preview_layers(self, doc: CanvasDocument | None = None) -> list[ResolvedLayer]:
        """按校样当前状态构造预览层栈。

        几何 / 颜色优先用创建时拷贝的快照（校样预览与原画后续编辑 / 重置
        完全脱钩）；缺少快照的手工 / 旧数据回退到当前文档笔迹。
        """
        strokes = {s.id: s for s in doc.strokes} if doc is not None else {}
        layers: list[ResolvedLayer] = []
        for sid in self.order:
            pl = self.layers[sid]
            if pl.rects:
                stroke = pl.snapshot_stroke()
            else:
                stroke = strokes.get(sid)
                if stroke is None:
                    raise ProofError(f"校样块 {self.key} 的笔迹 {sid} 既无几何快照也不在文档中，无法预览")
            layers.append(ResolvedLayer(stroke=stroke, visible=pl.visible, opacity=pl.opacity))
        return layers

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "bx": self.bx,
            "by": self.by,
            "base_burn_id": self.base_burn_id,
            "base_image_digest": self.base_image.digest(),
            "base_order": list(self.base_order),
            "order": list(self.order),
            "layers": [self.layers[sid].to_dict() for sid in self.order],
            "base_image": self.base_image.to_payload(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProofBlock":
        base_image = RationalImage.from_payload(data["base_image"])
        base_order = [str(x) for x in data.get("base_order", data.get("order", []))]
        order = [str(x) for x in data.get("order", base_order)]
        layers = {
            str(ld["stroke_id"]): ProofLayer.from_dict(ld)
            for ld in data.get("layers", [])
        }
        # 兼容旧存档 / 手工数据：缺层时按顺序补齐基准值。
        for sid in order:
            if sid not in layers:
                layers[sid] = ProofLayer(
                    stroke_id=sid,
                    base_visible=True,
                    base_opacity=255,
                    visible=True,
                    opacity=255,
                )
        return cls(
            key=str(data["key"]),
            bx=int(data["bx"]),
            by=int(data["by"]),
            base_burn_id=data.get("base_burn_id"),
            base_image=base_image,
            base_order=base_order,
            order=order,
            layers=layers,
        )


@dataclass
class Proof:
    """一份区域校样（可含多个图块）。"""

    proof_id: str
    created_at: str
    updated_at: str
    blocks: dict[str, ProofBlock] = field(default_factory=dict)
    status: str = "open"  # open | merged | invalidated | discarded
    base_seq: int = -1
    merged_at: str | None = None
    invalid_reason: str | None = None
    merge_summary: dict[str, Any] | None = None

    def touch(self) -> None:
        self.updated_at = _now_iso()

    def require_open(self) -> None:
        if self.status != "open":
            raise ProofStateError(
                f"校样 {self.proof_id} 当前状态为 {self.status}，不能继续调整或合入"
                + (f"（{self.invalid_reason}）" if self.invalid_reason else "")
            )

    def block(self, key: str) -> ProofBlock:
        pb = self.blocks.get(key)
        if pb is None:
            raise KeyError(f"校样 {self.proof_id} 不包含块 {key}")
        return pb

    def summary(self) -> dict[str, Any]:
        return {
            "proof_id": self.proof_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "base_seq": self.base_seq,
            "merged_at": self.merged_at,
            "invalid_reason": self.invalid_reason,
            "blocks": [
                {
                    "key": pb.key,
                    "bx": pb.bx,
                    "by": pb.by,
                    "base_burn_id": pb.base_burn_id,
                    "layer_count": len(pb.base_order),
                    "order": list(pb.order),
                }
                for pb in self.blocks.values()
            ],
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "proof_id": self.proof_id,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "base_seq": self.base_seq,
            "merged_at": self.merged_at,
            "invalid_reason": self.invalid_reason,
            "merge_summary": self.merge_summary,
            "blocks": [pb.to_dict() for pb in self.blocks.values()],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Proof":
        blocks: dict[str, ProofBlock] = {}
        for bd in data.get("blocks", []):
            pb = ProofBlock.from_dict(bd)
            blocks[pb.key] = pb
        return cls(
            proof_id=str(data["proof_id"]),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            blocks=blocks,
            status=str(data.get("status", "open")),
            base_seq=int(data.get("base_seq", -1)),
            merged_at=data.get("merged_at"),
            invalid_reason=data.get("invalid_reason"),
            merge_summary=data.get("merge_summary"),
        )


# --------------------------------------------------------------------------- #
# 合入计划：三方属性合并 + 成对顺序关系合并 + 可满足性（无环）检查
# --------------------------------------------------------------------------- #


@dataclass
class BlockMergePlan:
    """单个块合并成功后的落盘内容。"""

    key: str
    bx: int
    by: int
    order: list[str]
    visibility: dict[str, bool]
    opacity: dict[str, int]
    property_decisions: list[dict[str, Any]]


@dataclass
class MergePlan:
    conflicts: list[dict[str, Any]]
    blocks: list[BlockMergePlan]

    @property
    def ok(self) -> bool:
        return not self.conflicts


def _cycle_in_graph(nodes: list[str], edges: list[tuple[str, str]]) -> list[str] | None:
    """在有向图中找一个环，返回环上节点（不含重复首尾）；无环返回 None。"""
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for a, b in edges:
        adj.setdefault(a, []).append(b)
    color: dict[str, int] = {n: 0 for n in nodes}  # 0 未访 1 在栈 2 完成
    stack: list[str] = []

    def dfs(u: str) -> list[str] | None:
        color[u] = 1
        stack.append(u)
        for v in adj.get(u, []):
            if color.get(v, 0) == 0:
                found = dfs(v)
                if found is not None:
                    return found
            elif color.get(v) == 1:
                # 找到环：从栈中 v 的位置截取。
                start = stack.index(v)
                return stack[start:]
        stack.pop()
        color[u] = 2
        return None

    for n in nodes:
        if color[n] == 0:
            found = dfs(n)
            if found is not None:
                return found
    return None


def _topological_order(
    nodes: list[str],
    edges: list[tuple[str, str]],
    tie_index: dict[str, int],
) -> tuple[list[str] | None, list[str] | None]:
    """返回 (拓扑序, 环)。图中每对节点恰有一条边时，无环拓扑序唯一。"""
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    indeg: dict[str, int] = {n: 0 for n in nodes}
    for a, b in edges:
        adj[a].append(b)
        indeg[b] = indeg.get(b, 0) + 1
    remaining = set(nodes)
    order: list[str] = []
    while remaining:
        ready = [n for n in remaining if indeg.get(n, 0) == 0]
        if not ready:
            cycle = _cycle_in_graph(nodes, edges)
            return None, cycle or list(remaining)
        # 确定性平局：按合入时原画块内顺序。
        n = min(ready, key=lambda x: tie_index.get(x, 1 << 30))
        order.append(n)
        remaining.remove(n)
        for m in adj[n]:
            indeg[m] = indeg.get(m, 1) - 1
    return order, None


def _merge_scalar(
    name: str,
    base: Any,
    proof_value: Any,
    original_value: Any,
    sid: str,
    reasons: list[str],
) -> tuple[Any, str] | None:
    """单个属性的三方合并；冲突时向 reasons 追加原因并返回 None。"""
    proof_changed = proof_value != base
    original_changed = original_value != base
    if proof_changed and original_changed:
        if proof_value == original_value:
            return proof_value, "both_same"  # 两边改成相同值，采纳一次
        reasons.append(
            f"笔迹 {sid} 的{name}冲突：创建校样时为 {base}；"
            f"校样改成 {proof_value}，原画改成 {original_value}，两边改成不同值"
        )
        return None
    if proof_changed:
        return proof_value, "proof"
    if original_changed:
        return original_value, "original"
    return base, "base"


def plan_proof_merge(
    doc: CanvasDocument,
    proof: Proof,
    *,
    pending_keys: set[str] | frozenset[str],
    base_burn_ids: dict[str, str | None],
) -> MergePlan:
    """在当前文档状态上计算校样合入计划（纯计算，不修改任何状态）。

    :param pending_keys: 当前存在待定烧录的块键集合。
    :param base_burn_ids: 每个块当前最近一次已确认烧录的 burn_id
        （与创建校样时记录的 ``ProofBlock.base_burn_id`` 比较）。
    """
    conflicts: list[dict[str, Any]] = []
    plans: list[BlockMergePlan] = []
    pending = frozenset(pending_keys)

    for pb in proof.blocks.values():
        reasons: list[str] = []
        key = pb.key

        # -- 烧录守门：所选块有待定烧录，或创建后确认过新烧录 → 整块冲突 -- #
        if key in pending:
            reasons.append(f"块 {key} 存在尚未收敛的待定烧录，按规则不能合入该校样")
        current_base_burn = base_burn_ids.get(key)
        if current_base_burn != pb.base_burn_id:
            old = pb.base_burn_id or "空（无已确认底图）"
            new = current_base_burn or "空（无已确认底图）"
            reasons.append(
                f"块 {key} 在校样创建之后确认了新的烧录（创建时底图回执 {old}，"
                f"当前底图回执 {new}）；即使底图像素看起来相同，该校样也不能再合入"
            )
        if reasons:
            conflicts.append(
                {"block_key": key, "bx": pb.bx, "by": pb.by, "reasons": reasons}
            )
            continue

        # -- 原画当前的块实际层栈（合入时刻） -- #
        current_layers = doc.resolved_layers(pb.bx, pb.by)
        cur_order = [layer.stroke.id for layer in current_layers]
        cur_effective: dict[str, tuple[bool, int]] = {
            layer.stroke.id: (layer.visible, layer.opacity) for layer in current_layers
        }

        captured = list(pb.base_order)
        missing = [sid for sid in captured if sid not in cur_effective]
        if missing:
            reasons.append(
                f"创建校样时块 {key} 的笔迹 {missing} 在当前原画块状态中缺失"
                "（可能已被重置或冻结状态异常），无法合入"
            )
            conflicts.append(
                {"block_key": key, "bx": pb.bx, "by": pb.by, "reasons": reasons}
            )
            continue

        # -- 可见性 / 不透明度逐笔三方合并 -- #
        final_visible: dict[str, bool] = {}
        final_opacity: dict[str, int] = {}
        decisions: list[dict[str, Any]] = []
        for sid in captured:
            pl = pb.layers[sid]
            orig_visible, orig_opacity = cur_effective[sid]

            vis_merge = _merge_scalar(
                "可见性", pl.base_visible, pl.visible, bool(orig_visible), sid, reasons
            )
            op_merge = _merge_scalar(
                "不透明度", pl.base_opacity, pl.opacity, int(orig_opacity), sid, reasons
            )
            if vis_merge is None or op_merge is None:
                continue  # 该属性冲突已记入 reasons；顺序分析仍继续以收集全部原因
            final_visible[sid] = bool(vis_merge[0])
            final_opacity[sid] = int(op_merge[0])
            decisions.append(
                {
                    "stroke_id": sid,
                    "visibility": {"base": pl.base_visible, "proof": pl.visible,
                                   "original": bool(orig_visible), "merged": final_visible[sid],
                                   "source": vis_merge[1]},
                    "opacity": {"base": pl.base_opacity, "proof": pl.opacity,
                                "original": int(orig_opacity), "merged": final_opacity[sid],
                                "source": op_merge[1]},
                }
            )

        # -- 顺序：创建时已有每对笔迹的相对前后三方合并 -- #
        base_idx = {sid: i for i, sid in enumerate(pb.base_order)}
        proof_idx = {sid: i for i, sid in enumerate(pb.order)}
        cur_idx = {sid: i for i, sid in enumerate(cur_order)}
        captured_set = set(captured)
        edges: list[tuple[str, str]] = []
        pair_conflict = False

        for i in range(len(captured)):
            for j in range(i + 1, len(captured)):
                a, b = captured[i], captured[j]
                base_ab = base_idx[a] < base_idx[b]   # True 表示 a 在 b 之下
                proof_ab = proof_idx[a] < proof_idx[b]
                original_ab = cur_idx[a] < cur_idx[b]

                proof_changed = proof_ab != base_ab
                original_changed = original_ab != base_ab
                if proof_changed and original_changed and proof_ab != original_ab:
                    # 理论上同一对的二元关系两边都翻转必同向；保留为防御性冲突。
                    pair_conflict = True
                    reasons.append(
                        f"笔迹 {a} 与 {b} 的相对顺序冲突：基准为"
                        f"{'%s 在 %s 之下' % (a, b) if base_ab else '%s 在 %s 之下' % (b, a)}；"
                        f"校样与原画把该关系改成了相反方向"
                    )
                    continue

                if proof_changed:
                    merged_ab = proof_ab
                elif original_changed:
                    merged_ab = original_ab
                else:
                    merged_ab = base_ab
                edges.append((a, b) if merged_ab else (b, a))

        # -- 后来在原画上新增的笔迹：保持原画中的相对前后与跨层关系 -- #
        nodes = list(cur_order)
        for i in range(len(nodes)):
            for j in range(i + 1, len(nodes)):
                a, b = nodes[i], nodes[j]
                if a in captured_set and b in captured_set:
                    continue  # 已由上面的三方关系覆盖
                original_ab = cur_idx[a] < cur_idx[b]
                edges.append((a, b) if original_ab else (b, a))

        # -- 所有顺序关系必须同时成立（无环） -- #
        if not pair_conflict:
            topo, cycle = _topological_order(nodes, edges, cur_idx)
            if topo is None:
                cycle_text = " → ".join(cycle or [])
                reasons.append(
                    "合并后的顺序关系无法同时成立（约束图存在循环）："
                    f"{cycle_text}；请调整校样顺序或原画顺序后再合入"
                )
        else:
            topo = None

        if reasons:
            conflicts.append(
                {"block_key": key, "bx": pb.bx, "by": pb.by, "reasons": reasons}
            )
            continue

        plans.append(
            BlockMergePlan(
                key=key,
                bx=pb.bx,
                by=pb.by,
                order=topo,
                visibility=final_visible,
                opacity=final_opacity,
                property_decisions=decisions,
            )
        )

    return MergePlan(conflicts=conflicts, blocks=plans)
