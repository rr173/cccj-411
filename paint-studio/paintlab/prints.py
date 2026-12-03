"""印样库（Print Library）：登记印样、拼版、按展览名单过滤供稿并渲染。

与画布 / 烧录的关系：

* **登记印样**：策展人凭当前画布上一张**已确认**的烧录回执登记印样，取得
  固定编号（``P-0001``、``P-0002`` …）。印样内容 = 那次回执的完整画面，
  包括之前已烧在底下的颜料——实现上把该烧录的**底图链**逐层展开成
  “笔迹图层快照”（全局坐标矩形 + 整数色/不透明度 + 供稿编号），
  登记之后与画布完全脱钩：后来加笔、移动或隐藏笔迹、再次烧录、
  甚至重置画布，都不改变已登记的印样。
* **拼版印样**：艺术家给出画幅尺寸与从下到上的摆放顺序，每项引用一个
  已登记印样并指定整点偏移（可为负、可重复引用同一编号）；画幅外裁掉、
  空白透明。拼版可以再被拼版引用（引用关系在登记时确定，天然是无环 DAG）。
* **出图权过滤**：每条笔迹图层可带供稿编号；未注明的视为画室自有，
  任何展览可用。每个展览有一份“当前获准供稿编号名单”（未设置为空）。
  下载时按该展览**这一刻**的名单，把未获准供稿者的图层从图层栈中抽掉，
  其余图层按原有次序用精确的预乘有理数 source-over 重新合成——
  因此被抽掉的遮盖层下方的获准颜料会自然显露；过滤发生在**渲染时刻**，
  所以撤回期间新建的拼版在恢复许可后同样重新显色。整数舍入只发生在
  导出 PNG / rgba8 预览时。

持久化：印样库有自己独立的文件 ``<state_dir>/prints.json``（原子落盘），
与后端 ``state.json``、烧录台磁盘互不影响；重启后原编号与展览名单照常可用。
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable

from .geometry import Rect
from .image import RationalImage
from .rational import PremulColor
from .station import _now_iso


class PrintLibraryError(RuntimeError):
    """印样库相关错误基类。"""


class PrintNotFoundError(PrintLibraryError):
    """引用了不存在的印样编号。"""


class BurnNotConfirmedError(PrintLibraryError):
    """烧录尚未确认（没有不可撤销回执），不能登记印样。"""


def _require_int(name: str, value: Any, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数，得到 {value!r}")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} 必须 >= {minimum}，得到 {value}")
    return value


def _require_supplier_list(suppliers: Any) -> list[str]:
    if not isinstance(suppliers, (list, tuple)):
        raise ValueError("suppliers 必须是字符串数组")
    out: list[str] = []
    for s in suppliers:
        if not isinstance(s, str) or not s.strip():
            raise ValueError(f"供稿编号必须是非空字符串: {s!r}")
        s = s.strip()
        if s not in out:
            out.append(s)
    return out


@dataclass
class PrintLayer:
    """烧录印样里的一条笔迹图层（登记时刻的不可变快照，全局画布坐标）。"""

    rects: list[Rect]
    r: int
    g: int
    b: int
    opacity: int
    supplier: str | None = None  # None = 画室自有

    def to_dict(self) -> dict[str, Any]:
        return {
            "rects": [r.to_json() for r in self.rects],
            "color": [self.r, self.g, self.b],
            "opacity": self.opacity,
            "supplier": self.supplier,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PrintLayer":
        color = data["color"]
        supplier = data.get("supplier")
        return cls(
            rects=[Rect.from_json(r) for r in data["rects"]],
            r=int(color[0]),
            g=int(color[1]),
            b=int(color[2]),
            opacity=int(data["opacity"]),
            supplier=str(supplier) if supplier is not None else None,
        )


@dataclass
class CompositeItem:
    """拼版的一项：引用一个已登记印样并给出整点偏移（画幅外裁掉）。"""

    print_id: str
    dx: int
    dy: int

    def to_dict(self) -> dict[str, Any]:
        return {"print": self.print_id, "dx": self.dx, "dy": self.dy}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CompositeItem":
        pid = data.get("print", data.get("print_id"))
        return cls(
            print_id=str(pid),
            dx=_require_int("dx", data.get("dx", 0)),
            dy=_require_int("dy", data.get("dy", 0)),
        )


@dataclass
class Print:
    """一份已登记印样。``kind`` 为 ``burn``（烧录印样）或 ``composite``（拼版）。"""

    print_id: str
    kind: str
    created_at: str
    width: int
    height: int
    # —— burn 印样 ——
    burn_id: str | None = None
    block_key: str | None = None
    origin_x: int = 0  # 块在全局画布中的原点（图层矩形是全局坐标）
    origin_y: int = 0
    layers: list[PrintLayer] = field(default_factory=list)
    receipt: dict[str, Any] | None = None
    # —— 拼版 ——
    items: list[CompositeItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "print_id": self.print_id,
            "kind": self.kind,
            "created_at": self.created_at,
            "width": self.width,
            "height": self.height,
        }
        if self.kind == "burn":
            data.update(
                {
                    "burn_id": self.burn_id,
                    "block_key": self.block_key,
                    "origin": [self.origin_x, self.origin_y],
                    "layers": [l.to_dict() for l in self.layers],
                    "receipt": self.receipt,
                }
            )
        else:
            data["items"] = [it.to_dict() for it in self.items]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Print":
        origin = data.get("origin", [0, 0])
        return cls(
            print_id=str(data["print_id"]),
            kind=str(data["kind"]),
            created_at=str(data.get("created_at", "")),
            width=int(data["width"]),
            height=int(data["height"]),
            burn_id=data.get("burn_id"),
            block_key=data.get("block_key"),
            origin_x=int(origin[0]),
            origin_y=int(origin[1]),
            layers=[PrintLayer.from_dict(l) for l in data.get("layers", [])],
            receipt=data.get("receipt"),
            items=[CompositeItem.from_dict(it) for it in data.get("items", [])],
        )


class PrintLibrary:
    """印样库：印样登记 / 拼版 / 展览名单 / 过滤渲染，独立文件持久化。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._prints: dict[str, Print] = {}
        self._order: list[str] = []  # 登记顺序
        self._next_number = 1
        self._exhibitions: dict[str, list[str]] = {}
        if self.path.exists():
            self._load()

    # ------------------------------------------------------------------ #
    # 持久化（原子落盘，与后端 state.json 同款模式）
    # ------------------------------------------------------------------ #

    def _load(self) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self._next_number = int(data.get("next_number", 1))
        self._exhibitions = {
            str(k): _require_supplier_list(v) for k, v in data.get("exhibitions", {}).items()
        }
        for pdata in data.get("prints", []):
            p = Print.from_dict(pdata)
            self._prints[p.print_id] = p
            self._order.append(p.print_id)

    def save(self) -> None:
        with self._lock:
            payload = {
                "version": 1,
                "next_number": self._next_number,
                "prints": [self._prints[pid].to_dict() for pid in self._order],
                "exhibitions": {k: list(v) for k, v in self._exhibitions.items()},
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / f".{self.path.name}.{os.getpid()}.tmp"
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            try:
                fd = os.open(str(self.path.parent), os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # 登记
    # ------------------------------------------------------------------ #

    def _allocate_id(self) -> str:
        pid = f"P-{self._next_number:04d}"
        self._next_number += 1
        return pid

    def register_burn_print(
        self,
        *,
        burn_id: str,
        block_key: str,
        origin_x: int,
        origin_y: int,
        width: int,
        height: int,
        layers: Iterable[PrintLayer],
        receipt: dict[str, Any],
    ) -> Print:
        """把一次已确认烧录的完整图层栈登记为印样（调用方负责展开底图链）。"""
        with self._lock:
            p = Print(
                print_id=self._allocate_id(),
                kind="burn",
                created_at=_now_iso(),
                width=_require_int("width", width, minimum=1),
                height=_require_int("height", height, minimum=1),
                burn_id=str(burn_id),
                block_key=str(block_key),
                origin_x=int(origin_x),
                origin_y=int(origin_y),
                layers=list(layers),
                receipt=dict(receipt),
            )
            self._prints[p.print_id] = p
            self._order.append(p.print_id)
            self.save()
            return p

    def create_composite(self, width: int, height: int, items: list[dict[str, Any]]) -> Print:
        """创建拼版印样：``items`` 从下到上，每项 ``{"print": id, "dx":.., "dy":..}``。

        引用的印样必须已登记（因此拼版可以引用拼版，但永远不会成环）；
        同一编号可重复引用；偏移可为负，画幅外部分在渲染时裁掉。
        """
        with self._lock:
            width = _require_int("width", width, minimum=1)
            height = _require_int("height", height, minimum=1)
            if not isinstance(items, (list, tuple)):
                raise ValueError("items 必须是从下到上的数组")
            parsed: list[CompositeItem] = []
            for i, raw in enumerate(items):
                if not isinstance(raw, dict):
                    raise ValueError(f"items[{i}] 必须是对象 {{print, dx, dy}}")
                pid = raw.get("print", raw.get("print_id"))
                if pid is None:
                    raise ValueError(f"items[{i}] 缺少 print（引用的印样编号）")
                pid = str(pid)
                if pid not in self._prints:
                    raise PrintNotFoundError(f"未知印样编号: {pid}（items[{i}]）")
                parsed.append(
                    CompositeItem(
                        print_id=pid,
                        dx=_require_int(f"items[{i}].dx", raw.get("dx", 0)),
                        dy=_require_int(f"items[{i}].dy", raw.get("dy", 0)),
                    )
                )
            p = Print(
                print_id=self._allocate_id(),
                kind="composite",
                created_at=_now_iso(),
                width=width,
                height=height,
                items=parsed,
            )
            self._prints[p.print_id] = p
            self._order.append(p.print_id)
            self.save()
            return p

    # ------------------------------------------------------------------ #
    # 展览名单
    # ------------------------------------------------------------------ #

    @staticmethod
    def check_exhibition_id(exhibition: str) -> str:
        if not isinstance(exhibition, str) or not exhibition.strip():
            raise ValueError("展览编号必须是非空字符串")
        exhibition = exhibition.strip()
        if "/" in exhibition:
            raise ValueError("展览编号不能包含 '/'")
        return exhibition

    def set_suppliers(self, exhibition: str, suppliers: Any) -> list[str]:
        """管理员设定某展览当前获准的供稿编号名单（整体替换）。"""
        with self._lock:
            exhibition = self.check_exhibition_id(exhibition)
            allowed = _require_supplier_list(suppliers)
            self._exhibitions[exhibition] = allowed
            self.save()
            return list(allowed)

    def suppliers_for(self, exhibition: str) -> frozenset[str]:
        """该展览这一刻的获准名单快照；未设置的展览为空名单。"""
        with self._lock:
            return frozenset(self._exhibitions.get(exhibition, ()))

    def exhibitions_view(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"exhibition": ex, "suppliers": list(sups)}
                for ex, sups in self._exhibitions.items()
            ]

    # ------------------------------------------------------------------ #
    # 查询
    # ------------------------------------------------------------------ #

    def get(self, print_id: str) -> Print:
        with self._lock:
            p = self._prints.get(print_id)
            if p is None:
                raise PrintNotFoundError(f"未知印样编号: {print_id}")
            return p

    def list_prints(self) -> list[Print]:
        with self._lock:
            return [self._prints[pid] for pid in self._order]

    def suppliers_involved(self, print_id: str) -> list[str]:
        """该印样（含任意层引用）涉及的全部供稿编号，排序去重。"""
        with self._lock:
            seen: set[str] = set()
            visited: set[str] = set()

            def walk(pid: str) -> None:
                if pid in visited:
                    return
                visited.add(pid)
                p = self._prints.get(pid)
                if p is None:
                    return
                if p.kind == "burn":
                    for layer in p.layers:
                        if layer.supplier is not None:
                            seen.add(layer.supplier)
                else:
                    for item in p.items:
                        walk(item.print_id)

            self.get(print_id)
            walk(print_id)
            return sorted(seen)

    # ------------------------------------------------------------------ #
    # 渲染与分账贡献（过滤发生在渲染时刻；调用方传入一致的名单快照）
    #
    # 一颗“落墨”：矩形 + 归属方 + 不透明度 + 预乘颜色。拼版把子印样的落墨
    # 整体平移后接在自己的落墨之后——这正是 source-over 的可结合性：整栈叠
    # 到画幅上，等价于把各颗落墨按次序逐颗盖上去。
    # ------------------------------------------------------------------ #

    def _burn_stamps(
        self, p: Print, allowed: frozenset[str]
    ) -> list[tuple[Rect, str | None, Fraction, PremulColor]]:
        """烧录印样按原有叠放次序的全部落墨（已裁到印样画幅，坐标为画幅局部）。"""
        clip = Rect(p.origin_x, p.origin_y, p.origin_x + p.width, p.origin_y + p.height)
        stamps: list[tuple[Rect, str | None, Fraction, PremulColor]] = []
        for layer in p.layers:
            if layer.supplier is not None and layer.supplier not in allowed:
                continue  # 未获许可：抽掉图层，下方颜料自然显露，也不参与贡献
            supplier = None if layer.supplier is None else str(layer.supplier)
            src = PremulColor.from_integer_rgba(layer.r, layer.g, layer.b, layer.opacity)
            alpha = Fraction(layer.opacity, 255)
            for rect in layer.rects:
                inter = rect.intersection(clip)
                if inter is not None:
                    local = Rect(
                        inter.x0 - p.origin_x,
                        inter.y0 - p.origin_y,
                        inter.x1 - p.origin_x,
                        inter.y1 - p.origin_y,
                    )
                    stamps.append((local, supplier, alpha, src))
        return stamps

    def _composite_stamps(
        self,
        p: Print,
        allowed: frozenset[str],
        memo: dict[str, list[tuple[Rect, str | None, Fraction, PremulColor]]],
    ) -> list[tuple[Rect, str | None, Fraction, PremulColor]]:
        """拼版在自身画幅局部坐标里的全部落墨：引用按从下到上逐项平移拼接。

        子印样的落墨在子画幅内已裁过一次；这里再裁到本拼版画幅——超出画幅
        的摆放不会带进上层拼版（与逐层出图的语义一致）。
        """
        frame = Rect(0, 0, p.width, p.height)
        stamps: list[tuple[Rect, str | None, Fraction, PremulColor]] = []
        for item in p.items:
            for rect, supplier, alpha, src in self._stamps(item.print_id, allowed, memo):
                translated = Rect(
                    rect.x0 + item.dx, rect.y0 + item.dy, rect.x1 + item.dx, rect.y1 + item.dy
                )
                inter = translated.intersection(frame)
                if inter is not None:
                    stamps.append((inter, supplier, alpha, src))
        return stamps

    def _stamps(
        self,
        print_id: str,
        allowed: frozenset[str],
        memo: dict[str, list[tuple[Rect, str | None, Fraction, PremulColor]]],
    ) -> list[tuple[Rect, str | None, Fraction, PremulColor]]:
        """展开印样的全部落墨（画幅局部坐标）；同一编号展开一次，多次摆放各自平移。"""
        if print_id in memo:
            return memo[print_id]
        p = self._prints.get(print_id)
        if p is None:
            raise PrintNotFoundError(f"未知印样编号: {print_id}")
        if p.kind == "burn":
            stamps = self._burn_stamps(p, allowed)
        else:
            stamps = self._composite_stamps(p, allowed, memo)
        memo[print_id] = stamps
        return stamps

    @staticmethod
    def _flatten_stamps(
        width: int,
        height: int,
        stamps: list[tuple[Rect, str | None, Fraction, PremulColor]],
    ) -> tuple[RationalImage, dict[str | None, Fraction]]:
        """把一组落墨压平成 ``width×height`` 成品，并统计各方贡献。

        落墨按给定次序 source-over；超出画幅的部分裁掉，不参与像素也不参与
        贡献。对每个成品像素，各方贡献 = 该像素上全部落墨
        ``a × (上方保留落墨的 (1-a) 之积)``，从顶到底回扫即可。
        """
        img = RationalImage.transparent(width, height)
        contributions: dict[str | None, Fraction] = {}
        clip = Rect(0, 0, width, height)
        stacks: list[list[tuple[str | None, Fraction]] | None] = [None] * (width * height)
        for rect, supplier, alpha, src in stamps:
            inter = rect.intersection(clip)
            if inter is None:
                continue
            for y in range(inter.y0, inter.y1):
                base = y * width
                for x in range(inter.x0, inter.x1):
                    i = base + x
                    stack = stacks[i]
                    if stack is None:
                        stack = stacks[i] = []
                    stack.append((supplier, alpha))
                    img.pixels[i] = src.over(img.pixels[i])
        for i, stack in enumerate(stacks):
            if not stack:
                continue
            transmission = Fraction(1)
            for supplier, alpha in reversed(stack):
                if alpha and transmission:
                    contributions[supplier] = (
                        contributions.get(supplier, Fraction(0)) + alpha * transmission
                    )
                transmission *= 1 - alpha
        return img, contributions

    def render(self, print_id: str, allowed: Iterable[str]) -> RationalImage:
        """按获准名单渲染印样为有理数图像（不做整数舍入）。

        未获准供稿者的图层被抽掉，其余图层按原有次序精确 source-over；
        画室自有图层（supplier=None）任何名单下都保留。
        """
        allowed_set = frozenset(allowed)
        with self._lock:
            return self._render_contrib(print_id, allowed_set, {})[0]

    def contributions(self, print_id: str, allowed: Iterable[str]) -> dict[str | None, Fraction]:
        """按获准名单计算印样成品上各方颜料的精确不透明度贡献。

        定义（沿用经典 source-over）：一次落墨的贡献 = 该次落墨的不透明度
        × 其上方**保留**颜料的透过率（各层 ``(1-a)`` 之积）。贡献按印样成品
        的每个像素求和；被画幅裁掉、被上方不透明颜料完全遮住、或未获许可
        的落墨贡献为 0。同一印样的多次摆放（拼版）分别参与，贡献相加。
        画室自有颜料（``supplier=None``）作为单独一方。
        """
        allowed_set = frozenset(allowed)
        with self._lock:
            return dict(self._render_contrib(print_id, allowed_set, {})[1])

    def _render_contrib(
        self,
        print_id: str,
        allowed: frozenset[str],
        memo: dict[str, list[tuple[Rect, str | None, Fraction, PremulColor]]],
    ) -> tuple[RationalImage, dict[str | None, Fraction]]:
        p = self._prints.get(print_id)
        if p is None:
            raise PrintNotFoundError(f"未知印样编号: {print_id}")
        stamps = self._stamps(print_id, allowed, memo)
        return self._flatten_stamps(p.width, p.height, stamps)

