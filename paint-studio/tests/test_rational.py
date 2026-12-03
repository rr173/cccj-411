import unittest
from fractions import Fraction
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.rational import PremulColor, round_half_up


class TestRational(unittest.TestCase):
    def test_integer_rgba_to_premultiplied(self):
        c = PremulColor.from_integer_rgba(214, 39, 40, 128)
        self.assertEqual(c.a, Fraction(128, 255))
        self.assertEqual(c.pr, Fraction(214 * 128, 255))
        self.assertEqual(c.pg, Fraction(39 * 128, 255))
        self.assertEqual(c.pb, Fraction(40 * 128, 255))

    def test_opaque_over_transparent(self):
        red = PremulColor.from_integer_rgba(255, 0, 0, 255)
        out = red.over(PremulColor.transparent())
        self.assertEqual(out.to_straight_rgba8(), (255, 0, 0, 255))

    def test_half_up_rounding_exact_half(self):
        self.assertEqual(round_half_up(Fraction(127, 2)), 64)   # 63.5 -> 64
        self.assertEqual(round_half_up(Fraction(129, 2)), 65)   # 64.5 -> 65
        self.assertEqual(round_half_up(Fraction(1, 3)), 0)
        self.assertEqual(round_half_up(Fraction(2, 3)), 1)

    def test_two_same_translucent_layers_exact(self):
        """两层 alpha=128/255 的同色叠合，alpha 必须是精确有理数。"""
        src = PremulColor.from_integer_rgba(255, 0, 0, 128)
        once = src.over(PremulColor.transparent())
        twice = src.over(once)
        expected_a = Fraction(128, 255) + Fraction(128, 255) * Fraction(127, 255)
        self.assertEqual(twice.a, expected_a)
        # 导出时才舍入：a*255 ≈ 191.75 -> 192
        self.assertEqual(twice.to_straight_rgba8()[3], 192)
        # 单次 128 alpha 导出仍为 128（无误差）
        self.assertEqual(once.to_straight_rgba8()[3], 128)

    def test_red_half_over_white_export_values(self):
        red = PremulColor.from_integer_rgba(214, 39, 40, 128)
        white = PremulColor.from_integer_rgba(255, 255, 255, 255)
        out = red.over(white)
        self.assertEqual(out.to_straight_rgba8(), (234, 147, 147, 255))

    def test_source_over_order_matters_with_different_alphas(self):
        red = PremulColor.from_integer_rgba(214, 39, 40, 128)
        blue = PremulColor.from_integer_rgba(37, 99, 235, 160)
        red_over_blue = red.over(blue.over(PremulColor.transparent()))
        blue_over_red = blue.over(red.over(PremulColor.transparent()))
        self.assertNotEqual(red_over_blue.to_straight_rgba8(), blue_over_red.to_straight_rgba8())
        # 红在上时绿色通道被红（g=39）压得更低；蓝在上时绿（g=99）占主导
        g_red_top = red_over_blue.to_straight_rgba8()[1]
        g_blue_top = blue_over_red.to_straight_rgba8()[1]
        self.assertLess(g_red_top, g_blue_top)
        self.assertEqual((g_red_top, g_blue_top), (62, 85))

    def test_json_roundtrip_preserves_fractions(self):
        c = PremulColor.from_integer_rgba(1, 2, 3, 7)
        again = PremulColor.from_json(c.to_json())
        self.assertEqual(again, c)


if __name__ == "__main__":
    unittest.main()
