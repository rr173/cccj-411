"""块级有理数像素图像：合成载体、精确序列化、摘要与整数导出。"""

from __future__ import annotations

import hashlib
import json
import struct
import zlib
from dataclasses import dataclass, field

from .rational import PremulColor, round_half_up, clamp_u8, Fraction


@dataclass
class RationalImage:
    """行优先的预乘有理数像素缓冲。

    坐标是**块内局部坐标** ``(0..width-1, 0..height-1)``；
    用 :meth:`stamp_global_rect` 时传入块在全局画布中的原点与裁剪矩形。
    """

    width: int
    height: int
    pixels: list[PremulColor] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError("图像宽高必须为正")
        if not self.pixels:
            self.pixels = [PremulColor.transparent() for _ in range(self.width * self.height)]
        elif len(self.pixels) != self.width * self.height:
            raise ValueError("像素数量与宽高不符")

    @classmethod
    def transparent(cls, width: int, height: int) -> "RationalImage":
        return cls(width, height)

    def clone(self) -> "RationalImage":
        return RationalImage(self.width, self.height, list(self.pixels))

    def index(self, x: int, y: int) -> int:
        return y * self.width + x

    def get(self, x: int, y: int) -> PremulColor:
        return self.pixels[self.index(x, y)]

    def set(self, x: int, y: int, color: PremulColor) -> None:
        self.pixels[self.index(x, y)] = color

    def stamp_local_rect(self, rect_local, color: PremulColor) -> None:
        """把一个**局部坐标**整数矩形以 source-over 盖到图像上。"""
        from .geometry import Rect

        if not isinstance(rect_local, Rect):
            rect_local = Rect.from_json(rect_local)
        clipped = rect_local.intersection(Rect(0, 0, self.width, self.height))
        if clipped is None:
            return
        for y in range(clipped.y0, clipped.y1):
            base = y * self.width
            for x in range(clipped.x0, clipped.x1):
                i = base + x
                self.pixels[i] = color.over(self.pixels[i])

    def stamp_global_rect(
        self,
        rect_global,
        color: PremulColor,
        origin_x: int,
        origin_y: int,
        clip_global=None,
    ) -> None:
        """把全局坐标矩形（可先与块矩形求交）平移成局部矩形后盖印。"""
        from .geometry import Rect

        if not isinstance(rect_global, Rect):
            rect_global = Rect.from_json(rect_global)
        target = rect_global
        if clip_global is not None:
            if not isinstance(clip_global, Rect):
                clip_global = Rect.from_json(clip_global)
            inter = target.intersection(clip_global)
            if inter is None:
                return
            target = inter
        local = Rect(target.x0 - origin_x, target.y0 - origin_y, target.x1 - origin_x, target.y1 - origin_y)
        self.stamp_local_rect(local, color)

    def export_rgba8(self, matte: tuple[int, int, int] | None = None) -> list[list[tuple[int, int, int, int]]]:
        """导出为整数 RGBA8 二维矩阵 —— 全系统唯一的舍入点之一。

        若提供 ``matte``（例如白色 ``(255,255,255)``），先把透明背景与底色
        做一次 source-over（matte 视为不透明），再四舍五入。
        """
        rows: list[list[tuple[int, int, int, int]]] = []
        matte_color = (
            PremulColor(Fraction(matte[0]), Fraction(matte[1]), Fraction(matte[2]), Fraction(1))
            if matte is not None
            else None
        )
        for y in range(self.height):
            row: list[tuple[int, int, int, int]] = []
            for x in range(self.width):
                c = self.pixels[self.index(x, y)]
                if matte_color is not None:
                    c = c.over(matte_color)  # 注意：c 是源，matte 是底
                row.append(c.to_straight_rgba8())
            rows.append(row)
        return rows

    def export_flat_rgba8(self, matte: tuple[int, int, int] | None = None) -> bytes:
        rows = self.export_rgba8(matte)
        return b"".join(bytes(px) for row in rows for px in row)

    def canonical_json(self) -> str:
        """规范化 JSON 文本：有理数序列化为 ``[n,d]``，键排序，用于摘要。"""
        payload = {
            "width": self.width,
            "height": self.height,
            "pixels": [c.to_json() for c in self.pixels],
        }
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)

    def digest(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def to_payload(self) -> dict:
        return {"width": self.width, "height": self.height, "pixels": [c.to_json() for c in self.pixels]}

    @classmethod
    def from_payload(cls, payload: dict) -> "RationalImage":
        img = cls(int(payload["width"]), int(payload["height"]))
        img.pixels = [PremulColor.from_json(p) for p in payload["pixels"]]
        return img


# --------------------------------------------------------------------------- #
# 最小 PNG 写入器（仅用标准库），让“导出时四舍五入到整数”的结果可直接查看。
# --------------------------------------------------------------------------- #

def _png_chunk(tag: bytes, data: bytes) -> bytes:
    chunk = tag + data
    return struct.pack(">I", len(data)) + chunk + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)


def encode_png(width: int, height: int, rgba: bytes) -> bytes:
    """把扁平 RGBA8 字节编码为 8-bit 真彩 + alpha 的 PNG 字节。"""
    if len(rgba) != width * height * 4:
        raise ValueError("RGBA 字节长度与宽高不符")
    raw = bytearray()
    stride = width * 4
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        raw.extend(rgba[y * stride : (y + 1) * stride])
    png = b"\x89PNG\r\n\x1a\n"
    png += _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
    png += _png_chunk(b"IDAT", zlib.compress(bytes(raw), level=9))
    png += _png_chunk(b"IEND", b"")
    return png


def write_png(path: str, width: int, height: int, rgba: bytes) -> str:
    """把扁平 RGBA8 字节写成 PNG 文件。"""
    with open(path, "wb") as f:
        f.write(encode_png(width, height, rgba))
    return path
