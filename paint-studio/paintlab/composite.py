"""把笔迹有序合成到某个块的有理数像素图像上。

合成顺序严格遵循 :class:`CanvasDocument` 的全局 z 序；每条笔迹内部的矩形
按提交顺序盖印。块外像素不进入块图像，跨块笔迹由同一套矩形求交自然切分——
因此同一条笔迹在不同块上得到各自独立、可分别冻结的贡献。
"""

from __future__ import annotations

from .geometry import BlockGrid, Rect
from .image import RationalImage
from .model import CanvasDocument, ResolvedLayer, Stroke
from .rational import PremulColor


def render_block(
    grid: BlockGrid,
    bx: int,
    by: int,
    strokes: list[Stroke],
    base: RationalImage | None = None,
) -> RationalImage:
    """渲染一个块。

    :param base: 已确认烧录底图（块内局部坐标）；``None`` 表示透明初始底。
    :param strokes: 要叠在底图之上的活笔迹（调用方负责过滤冻结 / 可见性），
        列表顺序即 source-over 顺序（底→顶）。笔迹自身的 ``visible`` /
        ``opacity`` 生效；需要块级覆盖时用 :func:`render_resolved_block`。
    """
    brect = grid.block_rect(bx, by)
    image = base.clone() if base is not None else RationalImage.transparent(brect.width, brect.height)
    for stroke in strokes:
        if not stroke.visible:
            continue
        source = PremulColor.from_integer_rgba(stroke.r, stroke.g, stroke.b, stroke.opacity)
        for rect in stroke.rects:
            # stamp_global_rect 内部会与 clip_global=brect 求交并平移到块内坐标。
            image.stamp_global_rect(
                rect,
                source,
                origin_x=brect.x0,
                origin_y=brect.y0,
                clip_global=brect,
            )
    return image


def render_resolved_block(
    grid: BlockGrid,
    bx: int,
    by: int,
    layers: list[ResolvedLayer],
    base: RationalImage | None = None,
) -> RationalImage:
    """按块的**实际**层栈渲染（每层携带该块生效的可见性 / 不透明度与顺序）。

    区域校样预览与合入后的块查询 / 导出 / 烧录都走这里，因此同一条跨块
    笔迹在不同块可以有不同的可见性、不透明度与前后顺序。
    """
    brect = grid.block_rect(bx, by)
    image = base.clone() if base is not None else RationalImage.transparent(brect.width, brect.height)
    for layer in layers:
        if not layer.visible:
            continue
        stroke = layer.stroke
        source = PremulColor.from_integer_rgba(stroke.r, stroke.g, stroke.b, layer.opacity)
        for rect in stroke.rects:
            image.stamp_global_rect(
                rect,
                source,
                origin_x=brect.x0,
                origin_y=brect.y0,
                clip_global=brect,
            )
    return image


def render_block_for_document(
    doc: CanvasDocument,
    bx: int,
    by: int,
    base: RationalImage | None = None,
    *,
    exclude_consumed: bool = True,
) -> RationalImage:
    """便捷封装：按文档当前状态取该块的活笔迹并渲染（全局属性 / 全局顺序）。"""
    strokes = doc.strokes_for_block(bx, by, include_consumed=not exclude_consumed)
    return render_block(doc.grid, bx, by, strokes, base=base)


def capture_burn_candidate(
    doc: CanvasDocument,
    bx: int,
    by: int,
    base: RationalImage | None,
) -> tuple[RationalImage, list[str]]:
    """烧录发起时刻的“当前图像”快照（旧全局语义）。

    返回候选有理数图像与**实际参与本次烧录**的笔迹 id 列表
    （当前可见、与块相交、且未在该块被旧烧录冻结）。
    """
    live = doc.strokes_for_block(bx, by)  # 已排除该块已冻结笔迹
    participating = [s.id for s in live if s.visible and s.intersects_block(doc.grid, bx, by)]
    # strokes_for_block 已按 z 序返回；隐藏笔迹不参与图像，但也不应列入参与集合。
    visible_strokes = [s for s in live if s.visible]
    image = render_block(doc.grid, bx, by, visible_strokes, base=base)
    return image, participating


def capture_block_candidate(
    doc: CanvasDocument,
    bx: int,
    by: int,
    base: RationalImage | None,
) -> tuple[RationalImage, list[str], list[dict]]:
    """按块的实际笔迹状态抓取烧录候选。

    与 :func:`capture_burn_candidate` 的区别：顺序、可见性、不透明度都取
    该块的实际解析状态（可能含区域校样合入的块级覆盖）。除候选图与参与
    笔迹 id（底→顶）外，还返回每层烧录时刻的快照
    ``{stroke_id, opacity, supplier}``，供后续凭回执登记印样时保留当时的
    叠放顺序、不透明度与供稿归属（之后原画再改不影响已登记印样）。
    """
    layers = doc.resolved_layers(bx, by)  # 已排除该块冻结笔迹，按块实际顺序
    participating: list[str] = []
    snapshots: list[dict] = []
    visible_layers: list[ResolvedLayer] = []
    for layer in layers:
        if not layer.visible:
            continue
        participating.append(layer.stroke.id)
        snapshots.append(
            {
                "stroke_id": layer.stroke.id,
                "opacity": int(layer.opacity),
                "supplier": layer.stroke.supplier,
            }
        )
        visible_layers.append(layer)
    image = render_resolved_block(doc.grid, bx, by, visible_layers, base=base)
    return image, participating, snapshots
