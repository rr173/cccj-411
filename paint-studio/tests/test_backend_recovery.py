import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.backend import PaintBackend, BurnInProgressError
from paintlab.station import BurnStation, LossyStationLink, SimulatedBurnDevice

RED_RECT = [[2, 2, 14, 6]]
BLUE_RECT = [[1, 3, 7, 5]]


class BackendRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backend_dir = self.root / "backend"
        self.station_dir = self.root / "station"

    def tearDown(self):
        self.tmp.cleanup()

    def _new_backend(self):
        return PaintBackend.create(self.backend_dir, 16, 8, 8)

    def _restart(self, *, fail_burns=()):
        """模拟全新进程：从后端状态目录与烧录台独立磁盘分别加载。"""
        backend = PaintBackend.load(self.backend_dir)
        station = BurnStation.load(self.station_dir, device=SimulatedBurnDevice(fail_burns=set(fail_burns)))
        backend.attach_station(station)
        return backend, station

    def _seed_red_blue(self, backend):
        backend.add_stroke(RED_RECT, [214, 39, 40], 128, stroke_id="red")
        backend.add_stroke(BLUE_RECT, [37, 99, 235], 160, stroke_id="blue")

    # ------------------------------------------------------------------ #
    # 情形一：成功已落盘 + 回执丢包 + 重启对账
    # ------------------------------------------------------------------ #
    def test_success_lost_receipt_recovered_after_restart(self):
        backend = self._new_backend()
        station = BurnStation(self.station_dir)
        backend.attach_station(station)
        link = LossyStationLink(station, drop_first_submit={"burn-success"})
        backend.add_stroke(RED_RECT, [214, 39, 40], 128, stroke_id="red")

        attempt = backend.request_burn(0, 0, burn_id="burn-success", link=link)
        self.assertEqual(attempt.outcome, "response_lost")
        self.assertEqual(backend.burns["burn-success"].status, "pending")

        # 待定期间追加蓝
        backend.add_stroke(BLUE_RECT, [37, 99, 235], 160, stroke_id="blue")

        view = backend.block_view(0, 0)
        self.assertTrue(view["burn_pending"])
        tags = {l["stroke_id"]: l["pending_relation"] for l in view["layers"] if l["kind"] == "stroke"}
        self.assertEqual(tags["red"], "captured_in_pending")
        self.assertEqual(tags["blue"], "appended_after_pending")
        self.assertIsNone(view["confirmed_base"]["burn_id"])  # 上次已确认图像仍是空底

        # —— 重启 ——
        backend2, station2 = self._restart()
        self.assertEqual([b.burn_id for b in backend2.list_burns() if b.status == "pending"], ["burn-success"])
        items = backend2.recover_pending(link=station2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].outcome, "confirmed_from_station")
        self.assertEqual(items[0].receipt["record_id"], station2.read_record("burn-success").record_id)

        left = backend2.block_view(0, 0)
        self.assertFalse(left["burn_pending"])
        self.assertEqual(left["confirmed_base"]["burn_id"], "burn-success")
        frozen = {f["stroke_id"]: f["burn_id"] for f in left["frozen_strokes"]}
        self.assertEqual(frozen, {"red": "burn-success"})
        live_ids = [l["stroke_id"] for l in left["layers"] if l["kind"] == "stroke"]
        self.assertEqual(live_ids, ["blue"])

        # 左块像素：烧录红底 + 蓝；白哑光下重叠区为蓝紫调
        rows = backend2.block_image(0, 0).export_rgba8(matte=(255, 255, 255))
        overlap = rows[3][3]  # 全局 (3,3)：红底 + 蓝
        self.assertNotEqual(overlap, (255, 255, 255, 255))
        self.assertGreater(overlap[2], overlap[0])  # 蓝主导分量

        # 右块红仍是活笔迹，可隐藏
        right = backend2.block_view(1, 0)
        self.assertIn("red", [l["stroke_id"] for l in right["layers"] if l["kind"] == "stroke"])
        backend2.hide_stroke("red")
        hidden = backend2.block_image(1, 0).export_rgba8(matte=(255, 255, 255))[3][2]
        self.assertEqual(hidden, (255, 255, 255, 255))
        # 左块蓝不受全局隐藏红影响（红已在底图）
        left_after = backend2.block_view(0, 0)
        self.assertTrue(next(l for l in left_after["layers"]
                            if l["kind"] == "stroke" and l["stroke_id"] == "blue")["visible"])

        # 再次重启：确认状态与 consumed 标记已持久化，且台里仍只有一条记录
        backend3, station3 = self._restart()
        self.assertEqual(backend3.burns["burn-success"].status, "confirmed")
        self.assertEqual(backend3.doc.get("red").consumed["0,0"], "burn-success")
        self.assertEqual(len(station3.list_records()), 1)
        ledger = (self.station_dir / "ledger.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(ledger), 1)

    # ------------------------------------------------------------------ #
    # 情形二：设备未执行 + 失败回包丢包 + 重启重试仍失败
    # ------------------------------------------------------------------ #
    def test_failure_lost_response_recovered_as_terminal_failure(self):
        backend = self._new_backend()
        station = BurnStation(self.station_dir, device=SimulatedBurnDevice(fail_burns={"burn-failure"}))
        backend.attach_station(station)
        link = LossyStationLink(station, drop_first_submit={"burn-failure"})
        backend.add_stroke(RED_RECT, [214, 39, 40], 128, stroke_id="red")
        attempt = backend.request_burn(0, 0, burn_id="burn-failure", link=link)
        self.assertEqual(attempt.outcome, "response_lost")
        backend.add_stroke(BLUE_RECT, [37, 99, 235], 160, stroke_id="blue")

        # —— 重启，设备脚本相同（仍然故障）——
        backend2, station2 = self._restart(fail_burns={"burn-failure"})
        items = backend2.recover_pending(link=station2)
        self.assertEqual(items[0].outcome, "failed_terminal")
        self.assertIn("故障", items[0].error)

        burn = backend2.burns["burn-failure"]
        self.assertEqual(burn.status, "failed")
        self.assertIsNone(burn.receipt)
        view = backend2.block_view(0, 0)
        self.assertFalse(view["burn_pending"])
        self.assertIsNone(view["confirmed_base"]["burn_id"])
        self.assertEqual(view["frozen_strokes"], [])
        self.assertEqual(backend2.doc.z_order_ids(), ["red", "blue"])  # 原顺序 + 后来接上

        # 原笔迹仍可隐藏 / 重排
        backend2.hide_stroke("red")
        px = backend2.block_image(0, 0).export_rgba8(matte=(255, 255, 255))[3][3]
        self.assertGreater(px[2], px[0] + 40)  # 只剩蓝
        backend2.show_stroke("red")
        backend2.move_stroke("red", 1)
        self.assertEqual(backend2.doc.z_order_ids(), ["blue", "red"])

        # 烧录台自始至终没有真实记录
        self.assertEqual(station2.list_records(), [])
        self.assertFalse((self.station_dir / "records" / "burn-failure.json").exists())

        # 再重启一次，失败状态持久化，不会自动复活成 pending
        backend3, _ = self._restart(fail_burns={"burn-failure"})
        self.assertEqual(backend3.burns["burn-failure"].status, "failed")

    # ------------------------------------------------------------------ #
    # 直达成功 / 块间并发互不阻塞 / 同块待定冲突
    # ------------------------------------------------------------------ #
    def test_direct_success_confirms_immediately(self):
        backend = self._new_backend()
        station = BurnStation(self.station_dir)
        backend.attach_station(station)
        backend.add_stroke(RED_RECT, [214, 39, 40], 128, stroke_id="red")
        result = backend.request_burn(0, 0, burn_id="direct-ok")
        self.assertEqual(result.outcome, "confirmed_delivered")
        self.assertEqual(backend.burns["direct-ok"].status, "confirmed")
        self.assertIsNotNone(backend.burns["direct-ok"].receipt)
        self.assertEqual(backend.doc.get("red").consumed["0,0"], "direct-ok")

    def test_other_blocks_continue_while_one_pending(self):
        backend = self._new_backend()
        station = BurnStation(self.station_dir)
        backend.attach_station(station)
        link = LossyStationLink(station, drop_first_submit={"left-pending"})
        backend.add_stroke(RED_RECT, [214, 39, 40], 128, stroke_id="red")

        # 左块烧录丢包 → pending
        r1 = backend.request_burn(0, 0, burn_id="left-pending", link=link)
        self.assertEqual(r1.status, "pending")

        # 同块再烧被拒绝
        with self.assertRaises(BurnInProgressError):
            backend.request_burn(0, 0, burn_id="left-again")

        # 右块照常发起并直达成功（右块也有红的贡献）
        r2 = backend.request_burn(1, 0, burn_id="right-ok")
        self.assertEqual(r2.outcome, "confirmed_delivered")
        self.assertEqual(backend.doc.get("red").consumed["1,0"], "right-ok")
        self.assertNotIn("0,0", backend.doc.get("red").consumed)

        # 不同块的查询互不影响
        self.assertTrue(backend.block_view(0, 0)["burn_pending"])
        self.assertFalse(backend.block_view(1, 0)["burn_pending"])

        # 恢复左块
        items = backend.recover_pending()
        self.assertEqual({i.burn_id: i.outcome for i in items},
                         {"left-pending": "confirmed_from_station"})
        self.assertEqual(backend.doc.get("red").consumed["0,0"], "left-pending")

    def test_hidden_preexisting_stroke_not_captured_and_not_frozen(self):
        backend = self._new_backend()
        station = BurnStation(self.station_dir)
        backend.attach_station(station)
        link = LossyStationLink(station, drop_first_submit={"b"})
        backend.add_stroke(RED_RECT, [214, 39, 40], 128, stroke_id="red")
        backend.add_stroke([[0, 0, 3, 3]], [0, 200, 0], 255, stroke_id="green", visible=False)
        backend.request_burn(0, 0, burn_id="b", link=link)
        backend.add_stroke(BLUE_RECT, [37, 99, 235], 160, stroke_id="blue")
        view = backend.block_view(0, 0)
        tags = {l["stroke_id"]: l["pending_relation"] for l in view["layers"] if l["kind"] == "stroke"}
        self.assertEqual(tags["red"], "captured_in_pending")
        self.assertEqual(tags["green"], "existing_not_captured")
        self.assertEqual(tags["blue"], "appended_after_pending")

        backend2, station2 = self._restart()
        backend2.recover_pending(link=station2)
        left = backend2.block_view(0, 0)
        frozen_ids = {f["stroke_id"] for f in left["frozen_strokes"]}
        self.assertEqual(frozen_ids, {"red"})
        live = {l["stroke_id"]: l["visible"] for l in left["layers"] if l["kind"] == "stroke"}
        self.assertEqual(set(live), {"green", "blue"})
        self.assertFalse(live["green"])  # 隐藏状态在重启后保留


if __name__ == "__main__":
    unittest.main()
