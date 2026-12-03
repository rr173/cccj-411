"""整点像素矩形与画布分块（block / tile）几何。

所有坐标都是整数像素坐标。矩形采用半开区间 ``[x0, x1) × [y0, y1)``，
即 ``Rect(2, 2, 14, 6)`` 覆盖像素列 2..13、行 2..5，共 12×4 个像素。
半开区间让“跨块切割”和像素计数都没有歧义。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator


@dataclass(frozen=True, order=True)
class Rect:
    """一个有序的整点像素矩形（不可变）。"""

    x0: int
    y0: int
    x1: int
    y1: int

    def __post_init__(self) -> None:
        for name, value in (("x0", self.x0), ("y0", self.y0), ("x1", self.x1), ("y1", self.y1)):
            if not isinstance(value, int):
                raise TypeError(f"矩形坐标 {name} 必须是整数，得到 {type(value)!r}")
        if self.x1 <= self.x0 or self.y1 <= self.y0:
            raise ValueError(f"矩形必须非空且坐标有序: {self!r}")

    @property
    def width(self) -> int:
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        return self.y1 - self.y0

    @property
    def area(self) -> int:
        return self.width * self.height

    def intersects(self, other: "Rect") -> bool:
        return self.x0 < other.x1 and other.x0 < self.x1 and self.y0 < other.y1 and other.y0 < self.y1

    def intersection(self, other: "Rect") -> "Rect | None":
        """返回交集矩形；不相交时返回 ``None``。"""
        x0, y0 = max(self.x0, other.x0), max(self.y0, other.y0)
        x1, y1 = min(self.x1, other.x1), min(self.y1, other.y1)
        if x0 >= x1 or y0 >= y1:
            return None
        return Rect(x0, y0, x1, y1)

    def contains_point(self, x: int, y: int) -> bool:
        return self.x0 <= x < self.x1 and self.y0 <= y < self.y1

    def cells(self) -> Iterator[tuple[int, int]]:
        """枚举覆盖的全部像素（全局坐标）。"""
        for y in range(self.y0, self.y1):
            for x in range(self.x0, self.x1):
                yield x, y

    def to_json(self) -> list[int]:
        return [self.x0, self.y0, self.x1, self.y1]

    @classmethod
    def from_json(cls, data: list[int] | tuple[int, int, int, int]) -> "Rect":
        return cls(int(data[0]), int(data[1]), int(data[2]), int(data[3]))


def block_key(bx: int, by: int) -> str:
    """块的稳定字符串键，同时作为磁盘 / API 中的块标识。"""
    return f"{bx},{by}"


def parse_block_key(key: str) -> tuple[int, int]:
    bx_s, by_s = key.split(",", 1)
    return int(bx_s), int(by_s)


@dataclass(frozen=True)
class BlockGrid:
    """固定边长的整数像素分块网格。

    画布边缘的块可能小于 ``block_size``，但仍是合法的整点矩形。
    """

    width: int
    height: int
    block_size: int

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("画布宽高必须为正整数")
        if self.block_size <= 0:
            raise ValueError("block_size 必须为正整数")

    @property
    def cols(self) -> int:
        return (self.width + self.block_size - 1) // self.block_size

    @property
    def rows(self) -> int:
        return (self.height + self.block_size - 1) // self.block_size

    def block_rect(self, bx: int, by: int) -> Rect:
        """第 ``(bx, by)`` 块在全局像素坐标系中的矩形（已裁剪到画布）。"""
        if not (0 <= bx < self.cols and 0 <= by < self.rows):
            raise IndexError(f"块坐标越界: ({bx}, {by})，网格 {self.cols}x{self.rows}")
        return Rect(
            bx * self.block_size,
            by * self.block_size,
            min((bx + 1) * self.block_size, self.width),
            min((by + 1) * self.block_size, self.height),
        )

    def keys(self) -> list[str]:
        return [block_key(bx, by) for by in range(self.rows) for bx in range(self.cols)]

    def block_of_point(self, x: int, y: int) -> tuple[int, int]:
        return min(x // self.block_size, self.cols - 1), min(y // self.block_size, self.rows - 1)

    def blocks_intersected_by(self, rect: Rect) -> list[tuple[int, int]]:
        """一个矩形横跨到的全部块（保持行优先顺序）。"""
        first = self.block_of_point(rect.x0, rect.y0)
        last = self.block_of_point(max(rect.x0, rect.x1 - 1), max(rect.y0, rect.y1 - 1))
        result: list[tuple[int, int]] = []
        for by in range(first[1], last[1] + 1):
            for bx in range(first[0], last[0] + 1):
                result.append((bx, by))
        return result

    def to_json(self) -> dict[str, int]:
        return {"width": self.width, "height": self.height, "block_size": self.block_size}

    @classmethod
    def from_json(cls, data: dict[str, int]) -> "BlockGrid":
        return cls(int(data["width"]), int(data["height"]), int(data["block_size"]))
