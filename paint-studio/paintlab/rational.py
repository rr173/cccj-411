"""预乘有理数颜色与经典 source-over 合成。

本模块是整个颜料模拟的数学核心：

* 画笔提交的颜色通道与不透明度都是整数（RGBA8，不透明度即 alpha 整数 0..255）；
* 进入合成后一律转成 ``fractions.Fraction`` 表示的**预乘**颜色
  ``(pr, pg, pb, a)``，其中 ``pr = r * a``；
* source-over 公式在有理数域上精确计算，不做任何中途舍入；
* 只有导出（PNG / 整数预览 / 导出 JSON）时才用“四舍五入”落到整数。

这样多次半透明叠色、跨块拆分、烧录底图再叠加等场景都不会累积舍入误差。
"""

from __future__ import annotations

from fractions import Fraction
from dataclasses import dataclass
from typing import Iterable, Sequence

ALPHA_DENOMINATOR = 255


def frac(value: int | Fraction | str) -> Fraction:
    """把整数 / 分数 / ``"n/d"`` 字符串统一成 :class:`Fraction`。"""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value, 1)
    if isinstance(value, str):
        if "/" in value:
            n, d = value.split("/", 1)
            return Fraction(int(n), int(d))
        return Fraction(int(value), 1)
    return Fraction(value)  # type: ignore[arg-type]


def round_half_up(value: Fraction) -> int:
    """经典“四舍五入”（正数上即 floor(x + 1/2)）。

    有理数精确判断 .5 边界，例如 ``Fraction(1, 2)`` 会进位到 1。
    """
    if value < 0:
        # 本系统颜色均非负，保留一个正确的通用实现。
        return -round_half_up(-value)
    return (value.numerator * 2 + value.denominator) // (2 * value.denominator)


def clamp_u8(value: int) -> int:
    return 0 if value < 0 else 255 if value > 255 else value


def fraction_to_json(value: Fraction) -> list[int]:
    """序列化为 ``[分子, 分母]``，供烧录台磁盘记录与状态持久化使用。"""
    return [value.numerator, value.denominator]


def fraction_from_json(data: Sequence[int] | Fraction) -> Fraction:
    if isinstance(data, Fraction):
        return data
    return Fraction(int(data[0]), int(data[1]))


@dataclass(frozen=True)
class PremulColor:
    """预乘有理数颜色。

    ``pr/pg/pb`` 是已经乘过 alpha 的通道值（取值范围约 ``0..255`` 量纲），
    ``a`` 是不透明度（``0..1`` 的有理数）。
    """

    pr: Fraction
    pg: Fraction
    pb: Fraction
    a: Fraction

    @classmethod
    def transparent(cls) -> "PremulColor":
        return cls(Fraction(0), Fraction(0), Fraction(0), Fraction(0))

    @classmethod
    def from_integer_rgba(
        cls,
        r: int,
        g: int,
        b: int,
        opacity: int,
        alpha_den: int = ALPHA_DENOMINATOR,
    ) -> "PremulColor":
        """由整数 RGB 与整数不透明度构造预乘颜色。

        ``opacity`` 为 0..``alpha_den`` 的整数（默认 255，即常见 RGBA8）。
        """
        if not (0 <= r <= 255 and 0 <= g <= 255 and 0 <= b <= 255):
            raise ValueError(f"颜色通道必须在 0..255: {(r, g, b)}")
        if not (0 <= opacity <= alpha_den):
            raise ValueError(f"不透明度整数必须在 0..{alpha_den}: {opacity}")
        alpha = Fraction(opacity, alpha_den)
        return cls(
            Fraction(r * opacity, alpha_den),
            Fraction(g * opacity, alpha_den),
            Fraction(b * opacity, alpha_den),
            alpha,
        )

    def over(self, backdrop: "PremulColor") -> "PremulColor":
        """经典 source-over：把 ``self``（源）叠在 ``backdrop``（底）之上。

        预乘形式::

            a_out  = a_s + a_d * (1 - a_s)
            c_out  = c_s + c_d * (1 - a_s)   （c 为任一预乘通道）
        """
        k = 1 - self.a
        return PremulColor(
            self.pr + backdrop.pr * k,
            self.pg + backdrop.pg * k,
            self.pb + backdrop.pb * k,
            self.a + backdrop.a * k,
        )

    def to_straight_rgba8(self) -> tuple[int, int, int, int]:
        """导出为普通（非预乘）RGBA8 整数，统一在此四舍五入。"""
        if self.a == 0:
            return (0, 0, 0, 0)
        r = clamp_u8(round_half_up(self.pr / self.a))
        g = clamp_u8(round_half_up(self.pg / self.a))
        b = clamp_u8(round_half_up(self.pb / self.a))
        a = clamp_u8(round_half_up(self.a * ALPHA_DENOMINATOR))
        return (r, g, b, a)

    def to_premul_rgba8(self) -> tuple[int, int, int, int]:
        """导出为预乘 RGBA8 整数（同样只在导出时舍入）。"""
        return (
            clamp_u8(round_half_up(self.pr)),
            clamp_u8(round_half_up(self.pg)),
            clamp_u8(round_half_up(self.pb)),
            clamp_u8(round_half_up(self.a * ALPHA_DENOMINATOR)),
        )

    def to_json(self) -> dict[str, list[int]]:
        return {
            "pr": fraction_to_json(self.pr),
            "pg": fraction_to_json(self.pg),
            "pb": fraction_to_json(self.pb),
            "a": fraction_to_json(self.a),
        }

    @classmethod
    def from_json(cls, data: dict[str, Sequence[int]]) -> "PremulColor":
        return cls(
            fraction_from_json(data["pr"]),
            fraction_from_json(data["pg"]),
            fraction_from_json(data["pb"]),
            fraction_from_json(data["a"]),
        )


def composite_order(sources: Iterable[PremulColor], backdrop: PremulColor | None = None) -> PremulColor:
    """按给定顺序把多个源颜色依次 source-over 到底色上。"""
    acc = backdrop or PremulColor.transparent()
    for src in sources:
        acc = src.over(acc)
    return acc
