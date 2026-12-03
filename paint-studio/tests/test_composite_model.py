import unittest
from fractions import Fraction
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.geometry import Rect
from paintlab.model import CanvasDocument
from paintlab.composite import render_block, capture_burn_candidate
from paintlab.rational import PremulColor


def red_cross_doc() -> CanvasDocument:
    doc = CanvasDocument(16, 8, 8)
    doc.add_stroke([Rect(2, 2, 14, 6)], (214, 39, 40), 128, stroke_id="red")
    return doc


class TestCompositeAndModel(unittest.TestCase):
    def test_cross_block_stroke_rasterizes_each_block(self):
        doc = red_cross_doc()
        left = render_block(doc.grid, 0, 0, doc.strokes_for_block(0, 0))
        right = render_block(doc.grid, 1, 0, doc.strokes_for_block(1, 0))
        # 左块局部 (3,3) = 全局 (3,3)，红笔覆盖，直出整数为 (214,39,40,128)
        self.assertEqual(left.export_rgba8()[3][3], (214, 39, 40, 128))
        # 右块局部 (2,3) = 全局 (10,3)，同样被红笔覆盖
        self.assertEqual(right.export_rgba8()[3][2], (214, 39, 40, 128))
        # 块外 / 笔外像素保持透明
        self.assertEqual(left.export_rgba8()[0][0], (0, 0, 0, 0))
        self.assertEqual(right.export_rgba8()[0][0], (0, 0, 0, 0))

    def test_z_order_and_reorder_change_composite(self):
        doc = CanvasDocument(4, 4, 4)
        doc.add_stroke([Rect(0, 0, 4, 4)], (255, 0, 0), 255, stroke_id="red")
        doc.add_stroke([Rect(0, 0, 4, 4)], (0, 0, 255), 255, stroke_id="blue")
        img = render_block(doc.grid, 0, 0, doc.strokes)
        self.assertEqual(img.export_rgba8()[0][0], (0, 0, 255, 255))  # 蓝在顶
        doc.move_stroke("blue", 0)  # 蓝移到底，红到顶
        img2 = render_block(doc.grid, 0, 0, doc.strokes)
        self.assertEqual(img2.export_rgba8()[0][0], (255, 0, 0, 255))

    def test_hide_removes_stroke(self):
        doc = CanvasDocument(4, 4, 4)
        doc.add_stroke([Rect(0, 0, 4, 4)], (255, 0, 0), 255, stroke_id="red")
        doc.add_stroke([Rect(0, 0, 4, 4)], (0, 0, 255), 255, stroke_id="blue")
        doc.hide_stroke("blue")
        img = render_block(doc.grid, 0, 0, doc.strokes_for_block(0, 0))
        self.assertEqual(img.export_rgba8()[0][0], (255, 0, 0, 255))
        doc.show_stroke("blue")
        img2 = render_block(doc.grid, 0, 0, doc.strokes_for_block(0, 0))
        self.assertEqual(img2.export_rgba8()[0][0], (0, 0, 255, 255))

    def test_consumption_is_per_block(self):
        doc = red_cross_doc()
        doc.mark_consumed_in_block("red", "0,0", "burn-left")
        self.assertEqual([s.id for s in doc.strokes_for_block(0, 0)], [])
        self.assertEqual([s.id for s in doc.strokes_for_block(1, 0)], ["red"])
        # include_consumed 时仍可取回（底图重建等用途）
        self.assertEqual([s.id for s in doc.strokes_for_block(0, 0, include_consumed=True)], ["red"])

    def test_overlapping_ordered_rects_within_stroke_stack_exactly(self):
        """同一条笔迹内两个半透明矩形重叠：重叠像素被精确叠加两次。"""
        doc = CanvasDocument(4, 4, 4)
        doc.add_stroke(
            [Rect(0, 0, 3, 3), Rect(1, 1, 4, 4)],
            (255, 255, 255),
            128,
            stroke_id="white-stamp",
        )
        img = render_block(doc.grid, 0, 0, doc.strokes)
        overlap = img.get(1, 1)  # 两个矩形都覆盖
        single = img.get(0, 0)   # 仅第一个矩形覆盖
        src_a = Fraction(128, 255)
        self.assertEqual(single.a, src_a)
        expected_overlap_a = src_a + src_a * (1 - src_a)
        self.assertEqual(overlap.a, expected_overlap_a)
        self.assertGreater(overlap.a, single.a)

    def test_capture_candidate_lists_only_visible_participating(self):
        doc = red_cross_doc()
        doc.add_stroke([Rect(0, 0, 2, 2)], (0, 255, 0), 255, stroke_id="hidden-green", visible=False)
        doc.add_stroke([Rect(0, 0, 1, 1)], (0, 0, 0), 255, stroke_id="corner-black")
        image, included = capture_burn_candidate(doc, 0, 0, None)
        self.assertIn("red", included)
        self.assertIn("corner-black", included)
        self.assertNotIn("hidden-green", included)
        # 候选图里 (0,0) 是不透明黑（最后录入的角块在最顶）
        self.assertEqual(image.export_rgba8()[0][0], (0, 0, 0, 255))

    def test_rect_out_of_canvas_rejected(self):
        doc = CanvasDocument(8, 8, 8)
        with self.assertRaises(ValueError):
            doc.add_stroke([Rect(0, 0, 9, 1)], (1, 1, 1), 255)


if __name__ == "__main__":
    unittest.main()
