import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.geometry import Rect, BlockGrid, block_key, parse_block_key


class TestGeometry(unittest.TestCase):
    def test_rect_requires_ordered_integer_coords(self):
        with self.assertRaises(ValueError):
            Rect(2, 2, 2, 6)  # 空宽
        with self.assertRaises(ValueError):
            Rect(14, 2, 2, 6)  # x0 > x1
        with self.assertRaises(TypeError):
            Rect(0.5, 0, 2, 2)  # 非整数

    def test_rect_intersection(self):
        a = Rect(2, 2, 14, 6)
        b = Rect(1, 3, 7, 5)
        self.assertEqual(a.intersection(b), Rect(2, 3, 7, 5))
        self.assertIsNone(Rect(0, 0, 1, 1).intersection(Rect(1, 1, 2, 2)))  # 半开边界不相交

    def test_block_grid_split_crossing_stroke(self):
        grid = BlockGrid(16, 8, 8)
        self.assertEqual((grid.cols, grid.rows), (2, 1))
        self.assertEqual(grid.block_rect(0, 0), Rect(0, 0, 8, 8))
        self.assertEqual(grid.block_rect(1, 0), Rect(8, 0, 16, 8))
        crossed = grid.blocks_intersected_by(Rect(2, 2, 14, 6))
        self.assertEqual(crossed, [(0, 0), (1, 0)])

    def test_edge_partial_block(self):
        grid = BlockGrid(10, 10, 8)
        self.assertEqual(grid.cols, 2)
        self.assertEqual(grid.rows, 2)
        self.assertEqual(grid.block_rect(1, 0), Rect(8, 0, 10, 8))  # 右缘 x 残块
        self.assertEqual(grid.block_rect(0, 1), Rect(0, 8, 8, 10))  # 下缘 y 残块
        self.assertEqual(grid.block_rect(1, 1), Rect(8, 8, 10, 10))  # 右下角残块
        with self.assertRaises(IndexError):
            grid.block_rect(2, 0)

    def test_block_key_roundtrip(self):
        self.assertEqual(block_key(3, 7), "3,7")
        self.assertEqual(parse_block_key("3,7"), (3, 7))


if __name__ == "__main__":
    unittest.main()
