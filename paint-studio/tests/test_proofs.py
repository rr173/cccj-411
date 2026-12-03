"""区域校样（Regional Proof）测试。

覆盖题目全部语义：

* 创建校样快照各块已确认底图与全部可编辑笔迹（含隐藏笔迹）；
* 按块调整可见性 / 不透明度（0–255）/ 底→顶顺序，预览叠创建时底图；
* 校样预览与原画后续编辑独立，合入前不影响原画；跨块一笔各块分开；
* 三方属性合并（单边采纳 / 两边相同采纳一次 / 两边不同冲突）；
* 成对顺序关系三方合并 + 循环可满足性检查，冲突指出块与原因且整份不写入；
* 原画新增笔迹保持原相对前后；全局显隐 / 改不透明度 / 全局移动的块传播规则；
* 烧录守门（待定拒绝创建 / 合入；创建后新确认烧录失效；失败可合入；
  未选择块的烧录不阻塞）；
* 烧录回执登记印样保留当时顺序 / 不透明度 / 供稿归属；
* 重启持久化（未合入校样可继续，已合入块状态保留）；重置使旧校样失效；
* 并发编辑 / 合入 / 导出不产生部分状态；HTTP 全链路与错误映射。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.api import build_server
from paintlab.backend import PaintBackend, BurnInProgressError
from paintlab.geometry import Rect
from paintlab.image import RationalImage, decode_png
from paintlab.model import BlockLayerState, CanvasDocument
from paintlab.proofs import (
    Proof,
    ProofBlock,
    ProofConflictError,
    ProofLayer,
    ProofNotFoundError,
    ProofStateError,
    plan_proof_merge,
)
from paintlab.rational import PremulColor
from paintlab.station import BurnStation, LossyStationLink, SimulatedBurnDevice

PROJECT_ROOT = Path(__file__).resolve().parents[1]

RED = (214, 39, 40)
BLUE = (37, 99, 235)
GREEN = (40, 160, 60)
YELLOW = (245, 180, 20)

RED_RECT = [[2, 2, 14, 6]]      # 横跨左右两块
BLUE_RECT = [[1, 3, 7, 5]]      # 仅左块
GREEN_RECT = [[9, 2, 15, 6]]    # 仅右块
YELLOW_RECT = [[1, 1, 7, 7]]    # 仅左块


def rgba(color, opacity):
    return PremulColor.from_integer_rgba(*color, opacity).to_straight_rgba8()


def png_pixel(png: bytes, x: int, y: int) -> tuple[int, int, int, int]:
    w, h, raw = decode_png(png)
    i = (y * w + x) * 4
    return tuple(raw[i : i + 4])  # type: ignore[return-value]


class ProofBackendTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backend_dir = self.root / "backend"
        self.station_dir = self.root / "station"
        self.backend = PaintBackend.create(self.backend_dir, 16, 8, 8)
        self.station = BurnStation(self.station_dir, device=SimulatedBurnDevice())
        self.backend.attach_station(self.station)

    def tearDown(self):
        self.tmp.cleanup()

    def seed_standard_scene(self, *, hidden=False):
        self.backend.add_stroke(RED_RECT, RED, 128, stroke_id="red")
        self.backend.add_stroke(BLUE_RECT, BLUE, 160, stroke_id="blue")
        self.backend.add_stroke(GREEN_RECT, GREEN, 200, stroke_id="green")
        if hidden:
            self.backend.add_stroke([[0, 0, 2, 2]], (0, 0, 0), 255,
                                    stroke_id="ghost", visible=False)

    def restart_backend(self, *, fail_burns=()):
        backend = PaintBackend.load(self.backend_dir)
        station = BurnStation.load(self.station_dir, device=SimulatedBurnDevice(fail_burns=set(fail_burns)))
        backend.attach_station(station)
        return backend, station


# --------------------------------------------------------------------------- #
# 模型层：块实际状态与全局操作传播
# --------------------------------------------------------------------------- #


class BlockStateModelTests(unittest.TestCase):
    def test_resolver_defaults_to_global_order_and_stroke_attrs(self):
        doc = CanvasDocument(16, 8, 8)
        doc.add_stroke(RED_RECT, RED, 128, stroke_id="red")
        doc.add_stroke(BLUE_RECT, BLUE, 160, stroke_id="blue")
        left = doc.resolved_layers(0, 0)
        self.assertEqual([l.stroke.id for l in left], ["red", "blue"])
        self.assertEqual([(l.visible, l.opacity) for l in left], [(True, 128), (True, 160)])
        right = doc.resolved_layers(1, 0)
        self.assertEqual([l.stroke.id for l in right], ["red"])

    def test_global_visibility_propagates_to_all_editable_blocks_skips_frozen(self):
        doc = CanvasDocument(16, 8, 8)
        doc.add_stroke(RED_RECT, RED, 128, stroke_id="red")
        doc.mark_consumed_in_block("red", "0,0", "burn-left")  # 左块已烧入底图
        doc.set_visible("red", False)
        # 全局字段改变；右块仍可编辑 → 块级覆盖为 False；左块冻结不建活层状态
        self.assertFalse(doc.get("red").visible)
        right = doc.resolved_layers(1, 0)
        self.assertEqual(len(right), 1)
        self.assertFalse(right[0].visible)
        self.assertNotIn("0,0", doc.block_states)  # 冻结块没有被传播写入

    def test_global_opacity_propagates(self):
        doc = CanvasDocument(16, 8, 8)
        doc.add_stroke(RED_RECT, RED, 128, stroke_id="red")
        doc.set_opacity("red", 77)
        self.assertEqual(doc.get("red").opacity, 77)
        self.assertEqual(doc.effective_opacity(doc.get("red"), "0,0"), 77)
        self.assertEqual(doc.effective_opacity(doc.get("red"), "1,0"), 77)
        with self.assertRaises(ValueError):
            doc.set_opacity("red", 256)
        with self.assertRaises(TypeError):
            doc.set_opacity("red", True)  # 布尔不是合法整数不透明度

    def test_new_stroke_appends_to_top_of_every_block_it_crosses(self):
        doc = CanvasDocument(16, 8, 8)
        doc.add_stroke(RED_RECT, RED, 128, stroke_id="red")
        # 先制造一个独立块顺序（模拟已合入校样）
        doc.block_states["0,0"] = BlockLayerState(key="0,0", order=["red"])
        doc.add_stroke([[0, 0, 16, 8]], (1, 1, 1), 255, stroke_id="wide")
        self.assertEqual(doc.block_states["0,0"].order, ["red", "wide"])
        self.assertEqual(doc.block_states["1,0"].order if "1,0" in doc.block_states else None, None)
        # 没有独立顺序的块派生自全局序，新笔在全局末尾 → 块顶
        self.assertEqual(doc.resolved_order_ids(1, 0), ["red", "wide"])

    def test_global_move_nearest_preceding_rule_in_independent_block_order(self):
        doc = CanvasDocument(8, 8, 8)
        for sid, color in (("a", (255, 0, 0)), ("b", (0, 255, 0)),
                           ("c", (0, 0, 255)), ("d", (255, 255, 0))):
            doc.add_stroke([[0, 0, 8, 8]], color, 255, stroke_id=sid)
        # 模拟校样合入得到与全局 [a,b,c,d] 不同的块内顺序 [d,a,c,b]
        doc.block_states["0,0"] = BlockLayerState(key="0,0", order=["d", "a", "c", "b"])
        # 全局把 b 移到最顶 → 全局新序 [a,c,d,b]；b 前面最近且块内可编辑的是 d
        doc.move_stroke("b", 3)
        self.assertEqual(doc.z_order_ids(), ["a", "c", "d", "b"])
        self.assertEqual(doc.block_states["0,0"].order, ["d", "b", "a", "c"])

    def test_global_move_no_preceding_editable_puts_block_bottom(self):
        doc = CanvasDocument(8, 8, 8)
        doc.add_stroke([[0, 0, 8, 8]], (255, 0, 0), 255, stroke_id="a")
        doc.add_stroke([[0, 0, 8, 8]], (0, 0, 255), 255, stroke_id="b")
        doc.block_states["0,0"] = BlockLayerState(key="0,0", order=["a", "b"])
        doc.move_stroke_after("b", None)  # 全局最底 → [b,a]，b 前无笔
        self.assertEqual(doc.block_states["0,0"].order, ["b", "a"])

    def test_block_state_roundtrip_persistence(self):
        doc = CanvasDocument(16, 8, 8)
        doc.add_stroke(RED_RECT, RED, 128, stroke_id="red")
        doc.set_opacity("red", 64)
        doc.block_states["0,0"].order = ["red"]
        data = doc.to_dict()
        restored = CanvasDocument.from_dict(data)
        self.assertEqual(restored.block_states["0,0"].opacity["red"], 64)
        self.assertEqual(restored.resolved_order_ids(0, 0), ["red"])
        # 旧存档（无 block_states）照常工作
        legacy = CanvasDocument.from_dict({"grid": {"width": 16, "height": 8, "block_size": 8},
                                           "strokes": [doc.strokes[0].to_dict()]})
        self.assertEqual(legacy.resolved_order_ids(0, 0), ["red"])


# --------------------------------------------------------------------------- #
# 后端：创建快照 / 按块调整 / 预览独立性
# --------------------------------------------------------------------------- #


class ProofCaptureAndPreviewTests(ProofBackendTestBase):
    def test_create_records_base_and_all_editable_including_hidden(self):
        self.seed_standard_scene(hidden=True)
        proof = self.backend.create_proof([[0, 0], [1, 0]])
        self.assertEqual(proof.proof_id, "PR-0001")
        self.assertEqual(list(proof.blocks.keys()), ["0,0", "1,0"])
        left = proof.blocks["0,0"]
        self.assertEqual(left.base_order, ["red", "blue", "ghost"])  # 隐藏笔也在
        self.assertFalse(left.layers["ghost"].base_visible)
        self.assertTrue(left.layers["red"].base_visible)
        self.assertEqual(left.layers["red"].base_opacity, 128)
        self.assertIsNone(left.base_burn_id)
        self.assertEqual((left.base_image.width, left.base_image.height), (8, 8))
        right = proof.blocks["1,0"]
        self.assertEqual(right.base_order, ["red", "green"])
        # 列表视图是摘要
        view = self.backend.proof_list_view()
        self.assertEqual([p["proof_id"] for p in view["proofs"]], ["PR-0001"])
        self.assertEqual(view["proofs"][0]["blocks"][0]["layer_count"], 3)

    def test_create_requires_blocks_and_valid_coords(self):
        self.seed_standard_scene()
        with self.assertRaises(ValueError):
            self.backend.create_proof([])
        with self.assertRaises(IndexError):
            self.backend.create_proof([[9, 9]])

    def test_per_block_adjustments_and_preview_match_independent_math(self):
        self.seed_standard_scene()
        proof = self.backend.create_proof([[0, 0], [1, 0]])
        pid = proof.proof_id
        # 左块：红不透明度 64 + 红移到蓝之上
        self.backend.update_proof_opacity(pid, 0, 0, "red", 64)
        self.backend.set_proof_order(pid, 0, 0, ["blue", "red"])
        # 右块：隐藏红
        self.backend.update_proof_visibility(pid, 1, 0, "red", False)

        # --- 校样预览像素（独立有理数期望） ---
        left_png = self.backend.proof_preview_png_bytes(pid, 0, 0, matte=None)
        # 左块局部 (2,2)=全局(2,2)：只有红（op64），蓝矩形 y∈[3,5)
        self.assertEqual(png_pixel(left_png, 2, 2), rgba(RED, 64))
        # (3,3)：校样顺序 [blue 底, red(op64) 顶]
        want_left_overlap = PremulColor.from_integer_rgba(*RED, 64).over(
            PremulColor.from_integer_rgba(*BLUE, 160)
        ).to_straight_rgba8()
        self.assertEqual(png_pixel(left_png, 3, 3), want_left_overlap)

        right_png = self.backend.proof_preview_png_bytes(pid, 1, 0, matte=None)
        # 右块局部 (0,3)=全局(8,3)：红被校样隐藏，绿从局部 x=1 开始 → 透明
        self.assertEqual(png_pixel(right_png, 0, 3), (0, 0, 0, 0))
        # (2,3)=全局(10,3)：只剩绿 op200
        self.assertEqual(png_pixel(right_png, 2, 3), rgba(GREEN, 200))

        # --- 合入前原画完全不变 ---
        lv = self.backend.block_view(0, 0)
        stroke_layers = [l for l in lv["layers"] if l["kind"] == "stroke"]
        self.assertEqual(lv["block_order"], ["red", "blue"])
        red_layer = next(l for l in stroke_layers if l["stroke_id"] == "red")
        self.assertEqual((red_layer["visible"], red_layer["opacity"], red_layer["order"]),
                         (True, 128, 0))
        rv = self.backend.block_view(1, 0)
        red_r = next(l for l in rv["layers"] if l["kind"] == "stroke" and l["stroke_id"] == "red")
        self.assertEqual((red_r["visible"], red_r["opacity"]), (True, 128))
        # 原画实时像素仍是旧顺序 / 旧不透明度：(3,3) = blue(op160) over red(op128)
        live_left = self.backend.block_png_bytes(0, 0, matte=None)
        want_live = PremulColor.from_integer_rgba(*BLUE, 160).over(
            PremulColor.from_integer_rgba(*RED, 128)
        ).to_straight_rgba8()
        self.assertEqual(png_pixel(live_left, 3, 3), want_live)
        # 校样预览字节与原画导出不同
        self.assertNotEqual(left_png, live_left)

    def test_proof_edits_validate_values_and_permutation(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        with self.assertRaises(ValueError):
            self.backend.update_proof_opacity(pid, 0, 0, "red", 256)
        with self.assertRaises(ValueError):
            self.backend.update_proof_opacity(pid, 0, 0, "red", -1)
        with self.assertRaises(ValueError):
            self.backend.set_proof_order(pid, 0, 0, ["red"])  # 缺 blue
        with self.assertRaises(ValueError):
            self.backend.set_proof_order(pid, 0, 0, ["red", "blue", "ghost"])  # 多笔
        with self.assertRaises(KeyError):
            self.backend.update_proof_visibility(pid, 0, 0, "green", True)  # green 不在左块校样
        with self.assertRaises(ProofNotFoundError):
            self.backend.proof_view("PR-9999")

    def test_proof_preview_uses_captured_base_not_later_burn(self):
        # 创建校样时左块无底；创建后对左块烧录确认（红被烤入底图），
        # 校样预览仍叠在创建时的透明底快照上，且此后合入被烧录守门拒绝。
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        burn = self.backend.request_burn(0, 0, burn_id="later-burn")
        self.assertEqual(burn.status, "confirmed")
        preview = self.backend.proof_preview_png_bytes(pid, 0, 0, matte=None)
        # 预览中红仍是独立半透明层（op128），局部 (3,3) 为红叠蓝的旧合成
        self.assertEqual(
            png_pixel(preview, 3, 3),
            PremulColor.from_integer_rgba(*BLUE, 160).over(
                PremulColor.from_integer_rgba(*RED, 128)
            ).to_straight_rgba8(),
        )
        with self.assertRaises(ProofConflictError) as cm:
            self.backend.merge_proof(pid)
        codes_reasons = json.dumps(cm.exception.conflicts, ensure_ascii=False)
        self.assertIn("later-burn", codes_reasons)
        self.assertIn("新的烧录", codes_reasons)


# --------------------------------------------------------------------------- #
# 合入：属性三方合并
# --------------------------------------------------------------------------- #


class PropertyMergeTests(ProofBackendTestBase):
    def test_proof_only_opacity_change_adopted(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.update_proof_opacity(pid, 0, 0, "red", 90)
        proof, applied = self.backend.merge_proof(pid)
        self.assertEqual(proof.status, "merged")
        self.assertEqual(applied["0,0"]["opacity"]["red"], 90)
        self.assertEqual(self.backend.doc.resolved_layers(0, 0)[0].opacity, 90)
        # 全局笔迹属性保持原值（块级覆盖）
        self.assertEqual(self.backend.doc.get("red").opacity, 128)

    def test_original_only_opacity_change_adopted(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.set_stroke_opacity("red", 200)  # 原画侧改动（传播到块）
        _, applied = self.backend.merge_proof(pid)
        self.assertEqual(applied["0,0"]["opacity"]["red"], 200)
        decision = next(d for d in applied["0,0"]["property_decisions"]
                       if d["stroke_id"] == "red")
        self.assertEqual(decision["opacity"]["source"], "original")

    def test_both_sides_same_new_value_adopted_once(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.update_proof_opacity(pid, 0, 0, "red", 200)
        self.backend.set_stroke_opacity("red", 200)
        _, applied = self.backend.merge_proof(pid)
        self.assertEqual(applied["0,0"]["opacity"]["red"], 200)
        decision = next(d for d in applied["0,0"]["property_decisions"]
                       if d["stroke_id"] == "red")
        self.assertEqual(decision["opacity"]["source"], "both_same")

    def test_both_sides_different_opacity_conflicts_and_nothing_written(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0], [1, 0]]).proof_id
        self.backend.update_proof_opacity(pid, 0, 0, "red", 90)   # 校样侧
        self.backend.set_stroke_opacity("red", 200)               # 原画侧（两块传播）
        before = json.dumps(self.backend.canvas_view(), sort_keys=True, default=str)
        with self.assertRaises(ProofConflictError) as cm:
            self.backend.merge_proof(pid)
        conflicts = cm.exception.conflicts
        self.assertEqual([c["block_key"] for c in conflicts], ["0,0"])
        self.assertTrue(any("不透明度冲突" in r and "90" in r and "200" in r
                           for c in conflicts for r in c["reasons"]))
        after = json.dumps(self.backend.canvas_view(), sort_keys=True, default=str)
        self.assertEqual(before, after, "冲突后整份校样不得写入原画")
        self.assertEqual(self.backend.proofs[pid].status, "open")
        # 右块是干净的，但整份拒绝 → 也没有写入合入顺序
        self.assertEqual(self.backend.doc.block_states.get("1,0") is not None
                         and self.backend.doc.block_states["1,0"].order, [])

    def test_visibility_three_way_with_hidden_baseline(self):
        # 基准为隐藏笔迹：校样显示（单边）→ 采纳；原画全局隐藏（未改校样）→ 采纳 False
        self.backend.add_stroke([[0, 0, 8, 8]], (10, 20, 30), 255,
                                stroke_id="ghost", visible=False)
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.update_proof_visibility(pid, 0, 0, "ghost", True)
        _, applied = self.backend.merge_proof(pid)
        self.assertTrue(applied["0,0"]["visibility"]["ghost"])
        self.assertTrue(self.backend.block_view(0, 0)["layers"][1]["visible"])

        # 第二份校样：基准已显示；校样不改，原画全局隐藏 → 合入采纳 False
        pid2 = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.hide_stroke("ghost")
        _, applied2 = self.backend.merge_proof(pid2)
        self.assertFalse(applied2["0,0"]["visibility"]["ghost"])


# --------------------------------------------------------------------------- #
# 合入：顺序三方合并与循环冲突
# --------------------------------------------------------------------------- #


class OrderingMergeTests(ProofBackendTestBase):
    def test_proof_reorder_adopted_while_global_order_untouched(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.set_proof_order(pid, 0, 0, ["blue", "red"])
        _, applied = self.backend.merge_proof(pid)
        self.assertEqual(applied["0,0"]["order"], ["blue", "red"])
        self.assertEqual(self.backend.doc.z_order_ids(), ["red", "blue", "green"])  # 全局不变
        self.assertEqual(self.backend.doc.resolved_order_ids(0, 0), ["blue", "red"])

    def test_original_global_move_adopted_when_proof_unchanged(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.move_stroke_after("red", "blue")  # 全局 [blue,red,green]
        _, applied = self.backend.merge_proof(pid)
        self.assertEqual(applied["0,0"]["order"], ["blue", "red"])

    def test_cycle_conflict_reports_block_and_reason_and_rolls_back_all_blocks(self):
        # 左块三笔 r,b,y；右块 r,g。构造跨分支不可同时成立的关系环。
        self.backend.add_stroke(RED_RECT, RED, 128, stroke_id="r")
        self.backend.add_stroke(BLUE_RECT, BLUE, 160, stroke_id="b")
        self.backend.add_stroke(GREEN_RECT, GREEN, 200, stroke_id="g")
        self.backend.add_stroke(YELLOW_RECT, YELLOW, 255, stroke_id="y")
        pid = self.backend.create_proof([[0, 0], [1, 0]]).proof_id
        # 校样左序 [b,r,y]：翻转 (r,b)
        self.backend.set_proof_order(pid, 0, 0, ["b", "r", "y"])
        # 原画：全局把 b 移到 y 之后 → 全局 [r,g,y,b]，左块过滤 [r,y,b]：翻转 (b,y)
        self.backend.move_stroke_after("b", "y")
        before = json.dumps(self.backend.canvas_view(), sort_keys=True, default=str)
        with self.assertRaises(ProofConflictError) as cm:
            self.backend.merge_proof(pid)
        conflicts = cm.exception.conflicts
        self.assertEqual(len(conflicts), 1)
        c = conflicts[0]
        self.assertEqual(c["block_key"], "0,0")
        self.assertTrue(any("循环" in reason for reason in c["reasons"]), c["reasons"])
        cycle_reason = next(r for r in c["reasons"] if "循环" in r)
        for sid in ("r", "y", "b"):
            self.assertIn(sid, cycle_reason)
        # 整份不写入：画布视图与合并前完全一致；校样仍 open
        self.assertEqual(json.dumps(self.backend.canvas_view(), sort_keys=True, default=str), before)
        self.assertEqual(self.backend.proofs[pid].status, "open")
        # 整份拒绝：合入没有在任何块写入块状态（此前全局移动只改全局 z 序）
        self.assertEqual(self.backend.doc.block_states, {})

    def test_conflict_can_be_resolved_by_aligning_proof_with_original(self):
        self.backend.add_stroke(RED_RECT, RED, 128, stroke_id="r")
        self.backend.add_stroke(BLUE_RECT, BLUE, 160, stroke_id="b")
        self.backend.add_stroke(YELLOW_RECT, YELLOW, 255, stroke_id="y")
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.set_proof_order(pid, 0, 0, ["b", "r", "y"])
        self.backend.move_stroke_after("b", "y")  # 原画左序 [r,y,b]
        with self.assertRaises(ProofConflictError):
            self.backend.merge_proof(pid)
        # 校对员把校样顺序改成与原画一致（采纳原画分支）→ 合入成功
        self.backend.set_proof_order(pid, 0, 0, ["r", "y", "b"])
        proof, applied = self.backend.merge_proof(pid)
        self.assertEqual(proof.status, "merged")
        self.assertEqual(applied["0,0"]["order"], ["r", "y", "b"])

    def test_new_original_stroke_keeps_its_relative_position(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.set_proof_order(pid, 0, 0, ["blue", "red"])  # 校样翻转旧两笔
        # 合入前原画新增一笔，铺左块底部条带（录入即在块最上方）
        self.backend.add_stroke([[0, 6, 8, 8]], (5, 5, 5), 255, stroke_id="late")
        _, applied = self.backend.merge_proof(pid)
        # 旧笔按校样合并为 [blue,red]；新笔保持原画相对位置（最顶）
        self.assertEqual(applied["0,0"]["order"], ["blue", "red", "late"])
        self.assertEqual(self.backend.doc.resolved_order_ids(0, 0), ["blue", "red", "late"])

    def test_engine_direct_cycle_detection(self):
        doc = CanvasDocument(4, 4, 4)
        for sid in ("a", "b", "c"):
            doc.add_stroke([[0, 0, 4, 4]], (1, 2, 3), 255, stroke_id=sid)
        base_order = ["a", "b", "c"]
        proof_order = ["b", "a", "c"]  # 校样翻转 (a,b)
        proof = Proof(proof_id="PR-T", created_at="t", updated_at="t")
        base_img = RationalImage.transparent(4, 4)
        layers = {
            sid: ProofLayer(stroke_id=sid, base_visible=True, base_opacity=255,
                            visible=True, opacity=255)
            for sid in base_order
        }
        proof.blocks["0,0"] = ProofBlock(
            key="0,0", bx=0, by=0, base_burn_id=None, base_image=base_img,
            base_order=list(base_order), order=list(proof_order), layers=layers,
        )
        # 原画当前序 [a,c,b]（全局把 b 移到 c 之后）：翻转 (b,c)
        doc.block_states["0,0"] = BlockLayerState(key="0,0", order=["a", "c", "b"])
        plan = plan_proof_merge(doc, proof, pending_keys=set(),
                                base_burn_ids={"0,0": None})
        self.assertFalse(plan.ok)
        self.assertIn("循环", plan.conflicts[0]["reasons"][0])
        # 环为 b → a → c → b（按合并关系）
        cycle_reason = plan.conflicts[0]["reasons"][0]
        for sid in ("a", "b", "c"):
            self.assertIn(sid, cycle_reason)


# --------------------------------------------------------------------------- #
# 烧录守门与印样回执保真
# --------------------------------------------------------------------------- #


class BurnGateAndPrintTests(ProofBackendTestBase):
    def test_create_blocked_by_pending_burn_on_selected_block(self):
        self.seed_standard_scene()
        link = LossyStationLink(self.station, drop_first_submit={"pend-left"})
        attempt = self.backend.request_burn(0, 0, burn_id="pend-left", link=link)
        self.assertEqual(attempt.status, "pending")
        with self.assertRaises(BurnInProgressError):
            self.backend.create_proof([[0, 0]])
        # 未选择的右块没有待定烧录 → 可创建（红虽横跨，但守门按块）
        proof = self.backend.create_proof([[1, 0]])
        self.assertEqual(list(proof.blocks.keys()), ["1,0"])

    def test_merge_blocked_by_pending_burn_appearing_after_creation(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        link = LossyStationLink(self.station, drop_first_submit={"pend-after"})
        self.backend.request_burn(0, 0, burn_id="pend-after", link=link)
        with self.assertRaises(ProofConflictError) as cm:
            self.backend.merge_proof(pid)
        self.assertTrue(any("待定烧录" in r for c in cm.exception.conflicts for r in c["reasons"]))
        self.assertEqual(self.backend.proofs[pid].status, "open")

    def test_merge_blocked_after_new_confirmed_burn_even_same_look(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        burn = self.backend.request_burn(0, 0, burn_id="new-confirmed")
        self.assertEqual(burn.status, "confirmed")
        with self.assertRaises(ProofConflictError) as cm:
            self.backend.merge_proof(pid)
        reason = cm.exception.conflicts[0]["reasons"][0]
        self.assertIn("new-confirmed", reason)
        self.assertIn("不能再合入", reason)

    def test_merge_allowed_after_failed_burn(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.station.device.fail_burns.add("fail-burn")
        attempt = self.backend.request_burn(0, 0, burn_id="fail-burn")
        self.assertEqual(attempt.status, "failed")
        proof, applied = self.backend.merge_proof(pid)  # 校样无改动 → 干净合入
        self.assertEqual(proof.status, "merged")
        self.assertEqual(applied["0,0"]["order"], ["red", "blue"])

    def test_unselected_block_burn_does_not_block_merge(self):
        # 只选左块；右块烧录确认不影响左块校样合入
        self.backend.add_stroke(BLUE_RECT, BLUE, 160, stroke_id="blue")
        pid = self.backend.create_proof([[0, 0]]).proof_id
        burn = self.backend.request_burn(1, 0, burn_id="right-burn")  # 右块无笔迹也可烧
        self.assertEqual(burn.status, "confirmed")
        proof, _ = self.backend.merge_proof(pid)
        self.assertEqual(proof.status, "merged")

    def test_print_from_receipt_keeps_burn_time_order_opacity_supplier(self):
        self.backend.add_stroke([[0, 0, 8, 8]], (40, 160, 60), 128,
                                stroke_id="s1", supplier="alice")
        self.backend.add_stroke([[2, 2, 6, 6]], (220, 40, 160), 255,
                                stroke_id="s2", supplier="bob")
        self.backend.request_burn(0, 0, burn_id="burn-keep")
        # 烧录后改变全局不透明度（s1 已在该块冻结，传播跳过该块，但全局值已变）
        self.backend.set_stroke_opacity("s1", 10)
        self.backend.set_stroke_opacity("s2", 5)
        p = self.backend.register_print_from_burn("burn-keep")
        self.assertEqual([(l.opacity, l.supplier) for l in p.layers],
                         [(128, "alice"), (255, "bob")])
        self.assertEqual([l.rects[0].to_json() for l in p.layers],
                         [[0, 0, 8, 8], [2, 2, 6, 6]])
        # 印样渲染与烧录确认候选逐像素一致
        rendered = self.backend.prints.render(p.print_id, {"alice", "bob"})
        self.assertEqual(rendered.export_flat_rgba8(),
                         self.backend.burns["burn-keep"].candidate.export_flat_rgba8())

    def test_print_after_lost_receipt_recovery_keeps_snapshot(self):
        self.backend.add_stroke([[0, 0, 8, 8]], (40, 160, 60), 128,
                                stroke_id="s1", supplier="alice")
        link = LossyStationLink(self.station, drop_first_submit={"lost-keep"})
        attempt = self.backend.request_burn(0, 0, burn_id="lost-keep", link=link)
        self.assertEqual(attempt.status, "pending")
        # 全新进程加载 state.json + station 磁盘并对账
        backend2, station2 = self.restart_backend()
        items = backend2.recover_pending(link=station2)
        self.assertEqual(items[0].outcome, "confirmed_from_station")
        p = backend2.register_print_from_burn("lost-keep")
        self.assertEqual(p.layers[0].opacity, 128)
        self.assertEqual(p.layers[0].supplier, "alice")


# --------------------------------------------------------------------------- #
# 重启持久化 / 重置失效 / 并发
# --------------------------------------------------------------------------- #


class PersistenceAndConcurrencyTests(ProofBackendTestBase):
    def test_open_proof_edits_and_merged_state_survive_restart(self):
        self.seed_standard_scene()
        pid1 = self.backend.create_proof([[0, 0], [1, 0]]).proof_id
        self.backend.update_proof_opacity(pid1, 0, 0, "red", 64)
        self.backend.set_proof_order(pid1, 0, 0, ["blue", "red"])
        self.backend.update_proof_visibility(pid1, 1, 0, "red", False)
        self.backend.merge_proof(pid1)

        # 第二份未合入校样，留调整后重启
        pid2 = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.update_proof_visibility(pid2, 0, 0, "blue", False)

        backend2, _ = self.restart_backend()
        self.assertEqual(set(backend2.proofs), {pid1, pid2})
        self.assertEqual(backend2.proofs[pid1].status, "merged")
        self.assertEqual(backend2.proofs[pid2].status, "open")
        pb2 = backend2.proofs[pid2].blocks["0,0"]
        self.assertFalse(pb2.layers["blue"].visible)  # 校样调整持久化
        # 已合入的块实际状态保留
        self.assertEqual(backend2.doc.resolved_order_ids(0, 0), ["blue", "red"])
        self.assertEqual(backend2.doc.effective_opacity(backend2.doc.get("red"), "0,0"), 64)
        self.assertFalse(backend2.doc.effective_visible(backend2.doc.get("red"), "1,0"))
        # 重启后继续处理未合入校样并合入
        _, applied = backend2.merge_proof(pid2)
        self.assertEqual(backend2.proofs[pid2].status, "merged")
        self.assertFalse(applied["0,0"]["visibility"]["blue"])
        # 再重启一次，全部保留
        backend3, _ = self.restart_backend()
        self.assertEqual(backend3.proofs[pid2].status, "merged")
        self.assertFalse(backend3.doc.resolved_layers(0, 0)[0].visible)  # blue 在块底

    def test_canvas_reset_invalidates_open_proofs_but_keeps_records(self):
        self.seed_standard_scene()
        pid = self.backend.create_proof([[0, 0]]).proof_id
        self.backend.update_proof_opacity(pid, 0, 0, "red", 90)
        self.backend.init_canvas(16, 8, 8)
        proof = self.backend.proofs[pid]
        self.assertEqual(proof.status, "invalidated")
        self.assertEqual(proof.invalid_reason, "canvas_reset")
        with self.assertRaises(ProofStateError):
            self.backend.update_proof_opacity(pid, 0, 0, "red", 10)
        with self.assertRaises(ProofStateError):
            self.backend.merge_proof(pid)
        # 记录仍可查询（重启后也在）
        self.assertTrue(self.backend.proof_view(pid)["proof_id"] == pid)
        # 校样预览凭创建时几何 / 颜色快照仍可渲染（与重置后的空原画脱钩）
        png = self.backend.proof_preview_png_bytes(pid, 0, 0, matte=None)
        self.assertTrue(png.startswith(b"\x89PNG"))
        self.assertEqual(png_pixel(png, 2, 2), rgba(RED, 90))
        backend2, _ = self.restart_backend()
        self.assertEqual(backend2.proofs[pid].status, "invalidated")
        # 重启后快照仍在，预览照样可渲染
        png2 = backend2.proof_preview_png_bytes(pid, 0, 0, matte=None)
        self.assertEqual(png_pixel(png2, 2, 2), rgba(RED, 90))

    def test_concurrent_edits_proof_merges_and_exports_never_corrupt(self):
        self.seed_standard_scene()
        errors: list[Exception] = []
        stop = threading.Event()

        def stroke_adder():
            try:
                n = 0
                while not stop.is_set() and n < 25:
                    self.backend.add_stroke([[0, n % 7, 8, min(8, n % 7 + 1)]],
                                            (n * 7 % 256, n * 13 % 256, n * 29 % 256),
                                            200, stroke_id=f"conc-{threading.get_ident()}-{n}")
                    n += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def visibility_toggler():
            try:
                for i in range(30):
                    self.backend.set_visible("red", bool(i % 2))
                    self.backend.set_visible("blue", bool(i % 3))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def mover():
            try:
                for i in range(30):
                    self.backend.move_stroke("red", i % 3)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def proofer():
            try:
                for _ in range(15):
                    p = self.backend.create_proof([[0, 0]])
                    try:
                        self.backend.merge_proof(p.proof_id)
                    except ProofConflictError:
                        pass  # 与并发移动/加笔产生循环时允许冲突，且必须原子
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def exporter():
            try:
                for _ in range(40):
                    png = self.backend.canvas_png_bytes(matte=(255, 255, 255))
                    self.assertTrue(png.startswith(b"\x89PNG"))
                    for bx, by in ((0, 0), (1, 0)):
                        bp = self.backend.block_png_bytes(bx, by)
                        self.assertTrue(bp.startswith(b"\x89PNG"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=fn) for fn in
                   (stroke_adder, visibility_toggler, mover, proofer, exporter, exporter)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        stop.set()
        self.assertEqual(errors, [], f"并发过程出现异常: {errors[:3]}")
        # 最终整画导出仍然完整可读
        w, h, raw = decode_png(self.backend.canvas_png_bytes(matte=None))
        self.assertEqual((w, h), (16, 8))
        self.assertEqual(len(raw), 16 * 8 * 4)


# --------------------------------------------------------------------------- #
# HTTP 全链路
# --------------------------------------------------------------------------- #


class ProofApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.backend = PaintBackend.create(root / "backend", 16, 8, 8)
        cls.station = BurnStation(root / "station", device=SimulatedBurnDevice())
        cls.backend.attach_station(cls.station)
        cls.server = build_server(cls.backend, host="127.0.0.1", port=0, web_dir=PROJECT_ROOT / "web")
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls.tmp.cleanup()

    def _call(self, method, path, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    def _json(self, method, path, body=None, expect=200):
        status, _, raw = self._call(method, path, body)
        self.assertEqual(status, expect, f"{method} {path} -> {status}: {raw[:400]!r}")
        return json.loads(raw)

    def test_http_full_proof_flow_two_blocks_separated_then_conflict_atomic(self):
        self._json("PUT", "/api/canvas", {"width": 16, "height": 8, "block_size": 8}, expect=201)
        self._json("POST", "/api/strokes", {"id": "red", "rects": RED_RECT, "color": RED, "opacity": 128}, expect=201)
        self._json("POST", "/api/strokes", {"id": "blue", "rects": BLUE_RECT, "color": BLUE, "opacity": 160}, expect=201)
        self._json("POST", "/api/strokes", {"id": "green", "rects": GREEN_RECT, "color": GREEN, "opacity": 200}, expect=201)

        # 创建校样（两种 blocks 写法都接受）
        created = self._json("POST", "/api/proofs", {"blocks": [[0, 0], "1,0"]}, expect=201)
        pid = created["proof_id"]
        self.assertEqual(pid, "PR-0001")
        self.assertEqual([b["key"] for b in created["blocks"]], ["0,0", "1,0"])

        # 左块分开调：红 opacity 64 + 顺序 [blue,red]
        self._json("POST", f"/api/proofs/{pid}/blocks/0/0/strokes/red/opacity", {"opacity": 64})
        self._json("POST", f"/api/proofs/{pid}/blocks/0/0/order", {"order": ["blue", "red"]})
        # 右块分开调：隐藏红
        self._json("POST", f"/api/proofs/{pid}/blocks/1/0/strokes/red/visibility", {"visible": False})

        # 校样预览 PNG：两块效果确实分开
        _, ctype, left_png = self._call("GET", f"/api/proofs/{pid}/blocks/0/0.png?matte=none")
        self.assertEqual(ctype, "image/png")
        self.assertEqual(png_pixel(left_png, 3, 3),
                         PremulColor.from_integer_rgba(*RED, 64).over(
                             PremulColor.from_integer_rgba(*BLUE, 160)
                         ).to_straight_rgba8())
        _, _, right_png = self._call("GET", f"/api/proofs/{pid}/blocks/1/0.png?matte=none")
        self.assertEqual(png_pixel(right_png, 0, 3), (0, 0, 0, 0))
        self.assertEqual(png_pixel(right_png, 2, 3), rgba(GREEN, 200))

        # 详情带 preview_rgba8
        detail = self._json("GET", f"/api/proofs/{pid}?preview=1")
        self.assertIn("preview_rgba8", detail["blocks"][0])

        # 合入成功
        merged = self._json("POST", f"/api/proofs/{pid}/merge", {})
        self.assertTrue(merged["ok"])
        self.assertEqual(merged["proof"]["status"], "merged")
        bv_left = self._json("GET", "/api/blocks/0/0")
        self.assertEqual(bv_left["block_order"], ["blue", "red"])
        red_left = next(l for l in bv_left["layers"] if l["kind"] == "stroke" and l["stroke_id"] == "red")
        self.assertEqual((red_left["opacity"], red_left["visible"]), (64, True))
        bv_right = self._json("GET", "/api/blocks/1/0")
        red_right = next(l for l in bv_right["layers"] if l["kind"] == "stroke" and l["stroke_id"] == "red")
        self.assertEqual(red_right["visible"], False)
        # 导出按合入后的块实际状态
        _, _, live_left = self._call("GET", "/api/export/blocks/0/0.png?matte=none")
        self.assertEqual(live_left, left_png)
        _, _, live_right = self._call("GET", "/api/export/blocks/1/0.png?matte=none")
        self.assertEqual(live_right, right_png)

        # ---- 冲突场景：新校样，制造不透明度双边冲突（顺序循环由后端测试覆盖） ----
        p2 = self._json("POST", "/api/proofs", {"blocks": [[0, 0], [1, 0]]}, expect=201)
        pid2 = p2["proof_id"]
        self._json("POST", f"/api/proofs/{pid2}/blocks/0/0/strokes/red/opacity", {"opacity": 33})
        # 原画侧在校样创建之后改成 200（基准是 PR-0001 合入后的块值 64）
        self._json("POST", "/api/strokes/red/opacity", {"opacity": 200})
        status, _, raw = self._call("POST", f"/api/proofs/{pid2}/merge", {})
        self.assertEqual(status, 409)
        conflict_body = json.loads(raw)
        self.assertIn("conflicts", conflict_body)
        c0 = conflict_body["conflicts"][0]
        self.assertEqual(c0["block_key"], "0,0")
        self.assertTrue(any("不透明度冲突" in r and "33" in r and "200" in r
                           for r in c0["reasons"]))
        # 整份未写入：原画红不透明度仍是原画侧传播的 200（校样 33 未生效）
        canvas = self._json("GET", "/api/canvas")
        self.assertEqual(canvas["block_states"]["0,0"]["opacity"]["red"], 200)
        p2_view = self._json("GET", f"/api/proofs/{pid2}")
        self.assertEqual(p2_view["status"], "open")
        # 冲突响应带顶层错误信息与状态码
        self.assertEqual(conflict_body["status"], 409)

    def test_http_proof_error_mapping(self):
        self._json("PUT", "/api/canvas", {"width": 8, "height": 8, "block_size": 8}, expect=201)
        self._json("POST", "/api/strokes", {"id": "a", "rects": [[0, 0, 8, 8]], "color": [1, 2, 3], "opacity": 10}, expect=201)
        # 未知校样
        status, _, _ = self._call("GET", "/api/proofs/PR-9999")
        self.assertEqual(status, 404)
        # 缺 blocks
        status, _, raw = self._call("POST", "/api/proofs", {})
        self.assertEqual(status, 400)
        self.assertIn("blocks", json.loads(raw)["error"])
        # 合法创建
        p = self._json("POST", "/api/proofs", {"blocks": [[0, 0]]}, expect=201)
        pid = p["proof_id"]
        # 不透明度越界 → 400
        status, _, _ = self._call("POST", f"/api/proofs/{pid}/blocks/0/0/strokes/a/opacity", {"opacity": 256})
        self.assertEqual(status, 400)
        # 顺序排列不匹配 → 400
        status, _, _ = self._call("POST", f"/api/proofs/{pid}/blocks/0/0/order", {"order": []})
        self.assertEqual(status, 400)
        # 未知笔迹 → 400（KeyError 映射）
        status, _, _ = self._call("POST", f"/api/proofs/{pid}/blocks/0/0/strokes/nope/visibility", {"visible": True})
        self.assertIn(status, (400, 404))
        # 合入成功后再调整 → 409
        self._json("POST", f"/api/proofs/{pid}/merge", {})
        status, _, _ = self._call("POST", f"/api/proofs/{pid}/blocks/0/0/strokes/a/opacity", {"opacity": 11})
        self.assertEqual(status, 409)
        # 全局不透明度端点校验
        status, _, _ = self._call("POST", "/api/strokes/a/opacity", {"opacity": 999})
        self.assertEqual(status, 400)
        # 校样预览 PNG 路由
        status, ctype, png = self._call("GET", f"/api/proofs/{pid}/blocks/0/0.png")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, "image/png")
        self.assertTrue(png.startswith(b"\x89PNG"))


if __name__ == "__main__":
    unittest.main()
