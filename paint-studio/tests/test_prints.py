import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.backend import PaintBackend
from paintlab.image import decode_png, encode_png
from paintlab.model import CanvasDocument, Stroke
from paintlab.prints import (
    BurnNotConfirmedError,
    PrintLibrary,
    PrintNotFoundError,
)
from paintlab.rational import PremulColor
from paintlab.station import BurnStation, LossyStationLink, SimulatedBurnDevice

PROJECT_ROOT = Path(__file__).resolve().parents[1]

BASE = PremulColor.from_integer_rgba(200, 200, 200, 255)
ALICE = PremulColor.from_integer_rgba(40, 160, 60, 128)
BOB = PremulColor.from_integer_rgba(220, 40, 160, 255)


class PrintLibraryUnitTests(unittest.TestCase):
    """印样库单元测试（不走 HTTP）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.backend = PaintBackend.create(self.root / "backend", 16, 8, 8)
        self.station = BurnStation(self.root / "station", device=SimulatedBurnDevice())
        self.backend.attach_station(self.station)

    def tearDown(self):
        self.tmp.cleanup()

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def _seed_three_layers(self):
        """画室灰底 + alice 半透明绿 + bob 不透明洋红（中心完全遮盖）。"""
        self.backend.add_stroke([[0, 0, 8, 8]], [200, 200, 200], 255, stroke_id="base")
        self.backend.add_stroke([[1, 1, 7, 7]], [40, 160, 60], 128, stroke_id="alice", supplier="alice")
        self.backend.add_stroke([[2, 2, 6, 6]], [220, 40, 160], 255, stroke_id="bob", supplier="bob")

    def _burn_left(self, burn_id):
        attempt = self.backend.request_burn(0, 0, burn_id=burn_id)
        assert attempt.status == "confirmed", attempt
        return attempt

    def _register_three_layer_print(self):
        self._seed_three_layers()
        self._burn_left("burn-1")
        return self.backend.register_print_from_burn("burn-1")

    def _rgba8(self, image, x, y):
        return image.export_rgba8()[y][x]

    # ------------------------------------------------------------------ #
    # 供稿编号字段
    # ------------------------------------------------------------------ #
    def test_supplier_field_defaults_and_legacy_archive(self):
        doc = CanvasDocument(16, 8, 8)
        own = doc.add_stroke([[0, 0, 1, 1]], [1, 2, 3], 255)
        self.assertIsNone(own.supplier)  # 未注明 → 画室自有
        ext = doc.add_stroke([[0, 0, 1, 1]], [1, 2, 3], 255, supplier=" alice ")
        self.assertEqual(ext.supplier, "alice")  # 去空白
        with self.assertRaises(ValueError):
            doc.add_stroke([[0, 0, 1, 1]], [1, 2, 3], 255, supplier="  ")
        # 旧存档：字典里没有 supplier 字段 → 画室自有
        legacy = Stroke.from_dict({
            "id": "old", "rects": [[0, 0, 1, 1]], "color": [1, 2, 3],
            "opacity": 255, "seq": 0, "visible": True, "consumed": {},
        })
        self.assertIsNone(legacy.supplier)
        # 往返序列化
        self.assertEqual(Stroke.from_dict(ext.to_dict()).supplier, "alice")
        self.assertIsNone(Stroke.from_dict(own.to_dict()).supplier)

    # ------------------------------------------------------------------ #
    # 登记
    # ------------------------------------------------------------------ #
    def test_register_requires_confirmed_receipt(self):
        self._seed_three_layers()
        # 待定烧录（丢回执）→ 不可登记
        link = LossyStationLink(self.station, drop_first_submit={"burn-pending"})
        attempt = self.backend.request_burn(0, 0, burn_id="burn-pending", link=link)
        self.assertEqual(attempt.status, "pending")
        with self.assertRaises(BurnNotConfirmedError):
            self.backend.register_print_from_burn("burn-pending")
        # 设备失败 → 不可登记
        self.backend.recover_pending()
        self.station.device.fail_burns.add("burn-fail")
        attempt = self.backend.request_burn(0, 0, burn_id="burn-fail")
        self.assertEqual(attempt.status, "failed")
        with self.assertRaises(BurnNotConfirmedError):
            self.backend.register_print_from_burn("burn-fail")
        # 未知 burn
        with self.assertRaises(KeyError):
            self.backend.register_print_from_burn("nope")

    def test_burn_print_captures_full_stack_including_base(self):
        # 第一次烧录只有 s1；第二次烧录的候选图 = s1 底 + s2
        self.backend.add_stroke([[0, 0, 8, 8]], [255, 0, 0], 255, stroke_id="s1", supplier="s1")
        self._burn_left("burn-1")
        self.backend.add_stroke([[2, 2, 6, 6]], [0, 0, 255], 255, stroke_id="s2", supplier="s2")
        self._burn_left("burn-2")

        p = self.backend.register_print_from_burn("burn-2")
        self.assertEqual([l.supplier for l in p.layers], ["s1", "s2"])
        # 全获准：与 burn-2 的确认底图完全一致（含之前烧在底下的 s1）
        full = self.backend.prints.render(p.print_id, {"s1", "s2"})
        self.assertEqual(full.export_flat_rgba8(), self.backend.burns["burn-2"].candidate.export_flat_rgba8())
        # 只准 s2：s1 区域透明，s2 区域保留
        only_s2 = self.backend.prints.render(p.print_id, {"s2"})
        self.assertEqual(self._rgba8(only_s2, 0, 0), (0, 0, 0, 0))
        self.assertEqual(self._rgba8(only_s2, 3, 3), (0, 0, 255, 255))
        # 只准 s1：s2 被抽掉后露出 s1
        only_s1 = self.backend.prints.render(p.print_id, {"s1"})
        self.assertEqual(self._rgba8(only_s1, 3, 3), (255, 0, 0, 255))

    def test_print_immutable_after_canvas_changes(self):
        p = self._register_three_layer_print()
        before = self.backend.prints.render(p.print_id, {"alice", "bob"}).export_flat_rgba8()
        # 加笔 / 隐藏 / 重排 / 再次烧录
        self.backend.add_stroke([[0, 0, 4, 4]], [1, 2, 3], 200, stroke_id="late", supplier="carol")
        self.backend.hide_stroke("alice")
        self.backend.move_stroke("bob", 0)
        self._burn_left("burn-2")
        self.assertEqual(
            self.backend.prints.render(p.print_id, {"alice", "bob"}).export_flat_rgba8(), before
        )
        # 重置画布也不影响
        self.backend.init_canvas(16, 8, 8)
        self.assertEqual(
            self.backend.prints.render(p.print_id, {"alice", "bob"}).export_flat_rgba8(), before
        )

    # ------------------------------------------------------------------ #
    # 过滤渲染
    # ------------------------------------------------------------------ #
    def test_filtering_reveals_covered_paint_exactly(self):
        p = self._register_three_layer_print()
        # bob 不透明、完全遮住中心；抽掉 bob 后 alice-over-base 精确显露
        img = self.backend.prints.render(p.print_id, {"alice"})
        self.assertEqual(self._rgba8(img, 3, 3), ALICE.over(BASE).to_straight_rgba8())
        full = self.backend.prints.render(p.print_id, {"alice", "bob"})
        self.assertEqual(self._rgba8(full, 3, 3), (220, 40, 160, 255))

    def test_studio_owned_always_allowed(self):
        p = self._register_three_layer_print()
        img = self.backend.prints.render(p.print_id, set())  # 空名单
        self.assertEqual(self._rgba8(img, 0, 0), (200, 200, 200, 255))  # 画室底仍在
        self.assertEqual(self._rgba8(img, 3, 3), (200, 200, 200, 255))  # alice/bob 都被抽掉

    def test_composite_offsets_clipping_repeat_nested(self):
        p1 = self._register_three_layer_print()
        # 负偏移裁剪 + 重复引用
        p2 = self.backend.create_composite_print(8, 8, [
            {"print": p1.print_id, "dx": -4, "dy": -4},
            {"print": p1.print_id, "dx": 4, "dy": 4},
        ])
        img = self.backend.prints.render(p2.print_id, {"alice", "bob"})
        # (0,0)：第一份裁到原图 (4,4) → bob 区
        self.assertEqual(self._rgba8(img, 0, 0), (220, 40, 160, 255))
        # (7,7)：第二份裁到原图 (3,3) → bob 叠在第一份 (7,7)=透明 上
        self.assertEqual(self._rgba8(img, 7, 7), (220, 40, 160, 255))
        # 嵌套：拼版再作素材
        p3 = self.backend.create_composite_print(16, 16, [
            {"print": p2.print_id, "dx": 8, "dy": 8},
        ])
        nested = self.backend.prints.render(p3.print_id, {"alice", "bob"})
        self.assertEqual(self._rgba8(nested, 0, 0), (0, 0, 0, 0))  # 空白透明
        self.assertEqual(self._rgba8(nested, 8, 8), (220, 40, 160, 255))
        # 空白区域确实透明
        self.assertEqual(self._rgba8(nested, 4, 4), (0, 0, 0, 0))

    def test_filter_applies_at_render_time_for_new_composites(self):
        p1 = self._register_three_layer_print()
        lib = self.backend.prints
        lib.set_suppliers("hall", ["alice"])  # 撤回 bob
        p2 = self.backend.create_composite_print(8, 8, [{"print": p1.print_id, "dx": 0, "dy": 0}])
        revoked = lib.render(p2.print_id, lib.suppliers_for("hall"))
        self.assertEqual(self._rgba8(revoked, 3, 3), ALICE.over(BASE).to_straight_rgba8())
        lib.set_suppliers("hall", ["alice", "bob"])  # 恢复
        restored = lib.render(p2.print_id, lib.suppliers_for("hall"))
        self.assertEqual(self._rgba8(restored, 3, 3), (220, 40, 160, 255))

    def test_render_uses_single_exhibition_list_snapshot(self):
        p = self._register_three_layer_print()
        calls = []

        def spy(exhibition):
            calls.append(exhibition)
            # 若被调用第二次就返回空名单 —— 用来证明一次出图只取一次名单
            return frozenset({"alice", "bob"}) if len(calls) == 1 else frozenset()

        original = self.backend.prints.suppliers_for
        self.backend.prints.suppliers_for = spy
        try:
            img = self.backend.print_image_for_exhibition("hall", p.print_id)
        finally:
            self.backend.prints.suppliers_for = original
        self.assertEqual(len(calls), 1, "一次下载必须只取一份名单快照")
        self.assertEqual(self._rgba8(img, 3, 3), (220, 40, 160, 255))

    def test_concurrent_downloads_and_list_updates_are_consistent(self):
        """并发下载与名单更新：每张图都必须完整对应某一份名单，绝不混杂。"""
        p = self._register_three_layer_print()
        # 先落定初始名单，之后更新线程只在两份名单间切换
        self.backend.set_exhibition_suppliers("hall", ["alice", "bob"])
        expected = {
            self.backend.prints.render(p.print_id, {"alice", "bob"}).export_flat_rgba8(),
            self.backend.prints.render(p.print_id, {"alice"}).export_flat_rgba8(),
        }
        errors: list[Exception] = []
        stop = threading.Event()

        def downloader():
            try:
                while not stop.is_set():
                    img = self.backend.print_image_for_exhibition("hall", p.print_id)
                    if img.export_flat_rgba8() not in expected:
                        errors.append(AssertionError("下载到混杂名单的图像"))
                        return
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def updater():
            try:
                for _ in range(200):
                    self.backend.set_exhibition_suppliers("hall", ["alice", "bob"])
                    self.backend.set_exhibition_suppliers("hall", ["alice"])
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=downloader) for _ in range(4)]
        threads.append(threading.Thread(target=updater))
        for t in threads:
            t.start()
        threads[-1].join(timeout=30)
        stop.set()
        for t in threads[:-1]:
            t.join(timeout=30)
        self.assertFalse(errors, f"并发出现错误: {errors[:3]}")

    # ------------------------------------------------------------------ #
    # 持久化 / 隔离
    # ------------------------------------------------------------------ #
    def test_persistence_across_reload(self):
        p1 = self._register_three_layer_print()
        self.backend.create_composite_print(12, 12, [
            {"print": p1.print_id, "dx": 0, "dy": 0},
            {"print": p1.print_id, "dx": 6, "dy": 6},
        ])
        self.backend.set_exhibition_suppliers("hall-a", ["alice"])
        before = self.backend.print_image_for_exhibition("hall-a", p1.print_id).export_flat_rgba8()

        reloaded = PaintBackend.load(self.root / "backend")
        self.assertEqual([p.print_id for p in reloaded.list_prints()], ["P-0001", "P-0002"])
        self.assertEqual(reloaded.exhibition_suppliers("hall-a"), ["alice"])
        self.assertEqual(
            reloaded.print_image_for_exhibition("hall-a", p1.print_id).export_flat_rgba8(), before
        )

    def test_print_ops_do_not_touch_canvas_or_station(self):
        self._seed_three_layers()
        self._burn_left("burn-1")
        state_before = (self.root / "backend" / "state.json").read_bytes()
        ledger_before = (self.root / "station" / "ledger.jsonl").read_bytes()

        p = self.backend.register_print_from_burn("burn-1")
        self.backend.create_composite_print(8, 8, [{"print": p.print_id, "dx": 0, "dy": 0}])
        self.backend.set_exhibition_suppliers("hall", ["alice"])
        self.backend.print_png_bytes("hall", p.print_id)

        self.assertEqual((self.root / "backend" / "state.json").read_bytes(), state_before)
        self.assertEqual((self.root / "station" / "ledger.jsonl").read_bytes(), ledger_before)

    # ------------------------------------------------------------------ #
    # 校验
    # ------------------------------------------------------------------ #
    def test_composite_validation(self):
        p = self._register_three_layer_print()
        for bad_w in (0, -1, 1.5, True, "8"):
            with self.assertRaises(ValueError, msg=f"width={bad_w!r}"):
                self.backend.create_composite_print(bad_w, 8, [])
        with self.assertRaises(PrintNotFoundError):
            self.backend.create_composite_print(8, 8, [{"print": "P-9999"}])
        with self.assertRaises(ValueError):
            self.backend.create_composite_print(8, 8, [{"print": p.print_id, "dx": 1.5}])
        with self.assertRaises(ValueError):
            self.backend.create_composite_print(8, 8, [{"dx": 0, "dy": 0}])
        # 空 items 合法（全透明画幅）
        blank = self.backend.create_composite_print(4, 4, [])
        img = self.backend.prints.render(blank.print_id, set())
        self.assertEqual(self._rgba8(img, 0, 0), (0, 0, 0, 0))

    def test_exhibition_validation(self):
        with self.assertRaises(ValueError):
            self.backend.set_exhibition_suppliers("bad/id", ["a"])
        with self.assertRaises(ValueError):
            self.backend.set_exhibition_suppliers("hall", ["a", 1])
        with self.assertRaises(ValueError):
            self.backend.set_exhibition_suppliers("hall", "alice")
        # 去重保序
        self.assertEqual(
            self.backend.set_exhibition_suppliers("hall", ["a", "a", "b"]), ["a", "b"]
        )
        self.assertEqual(self.backend.exhibition_suppliers("hall"), ["a", "b"])
        self.assertEqual(self.backend.exhibition_suppliers("never-set"), [])

    def test_decode_png_roundtrip_and_reject(self):
        rgba = bytes(range(256))  # 8x8x4 = 256 字节
        png = encode_png(8, 8, rgba)
        w, h, raw = decode_png(png)
        self.assertEqual((w, h), (8, 8))
        self.assertEqual(raw, rgba)
        with self.assertRaises(ValueError):
            decode_png(b"not a png")


class PrintApiTests(unittest.TestCase):
    """印样库 HTTP 全链路测试。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.backend = PaintBackend.create(root / "backend", 16, 8, 8)
        cls.station = BurnStation(root / "station", device=SimulatedBurnDevice())
        cls.backend.attach_station(cls.station)
        from paintlab.api import build_server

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
                return resp.status, resp.headers.get("Content-Type"), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type"), exc.read()

    def _px(self, png, x, y):
        w, h, raw = decode_png(png)
        i = (y * w + x) * 4
        return tuple(raw[i : i + 4])

    def test_full_print_flow_over_http(self):
        status, _, _ = self._call("PUT", "/api/canvas", {"width": 16, "height": 8, "block_size": 8})
        self.assertEqual(status, 201)
        self._call("POST", "/api/strokes",
                   {"id": "base", "rects": [[0, 0, 8, 8]], "color": [200, 200, 200], "opacity": 255})
        status, _, body = self._call("POST", "/api/strokes",
                                     {"id": "alice", "rects": [[1, 1, 7, 7]], "color": [40, 160, 60],
                                      "opacity": 128, "supplier": "alice"})
        self.assertEqual(json.loads(body)["supplier"], "alice")
        self._call("POST", "/api/strokes",
                   {"id": "bob", "rects": [[2, 2, 6, 6]], "color": [220, 40, 160],
                    "opacity": 255, "supplier": "bob"})
        status, _, body = self._call("POST", "/api/blocks/0/0/burn", {"burn_id": "burn-1"})
        self.assertEqual(json.loads(body)["attempt"]["status"], "confirmed")

        # 登记印样
        status, _, body = self._call("POST", "/api/prints", {"burn_id": "burn-1"})
        self.assertEqual(status, 201, body)
        view = json.loads(body)
        self.assertEqual(view["print_id"], "P-0001")
        self.assertEqual([l["supplier"] for l in view["layers"]], [None, "alice", "bob"])
        self.assertEqual(view["suppliers_involved"], ["alice", "bob"])

        # 拼版（重复引用 + 嵌套）
        status, _, body = self._call("POST", "/api/prints/composite", {
            "width": 12, "height": 12,
            "items": [{"print": "P-0001", "dx": 0, "dy": 0}, {"print": "P-0001", "dx": 6, "dy": 6}]})
        self.assertEqual(status, 201, body)
        self.assertEqual(json.loads(body)["print_id"], "P-0002")

        # 展览名单
        self._call("PUT", "/api/exhibitions/hall-a/suppliers", {"suppliers": ["alice"]})
        self._call("PUT", "/api/exhibitions/hall-b/suppliers", {"suppliers": ["alice", "bob"]})
        status, _, body = self._call("GET", "/api/exhibitions/hall-c/suppliers")
        self.assertEqual(json.loads(body)["suppliers"], [])

        # 同一编号在两个展览得到不同的图
        _, _, img_a = self._call("GET", "/api/exhibitions/hall-a/prints/P-0001.png")
        _, _, img_b = self._call("GET", "/api/exhibitions/hall-b/prints/P-0001.png")
        self.assertNotEqual(img_a, img_b)
        self.assertEqual(self._px(img_a, 3, 3), ALICE.over(BASE).to_straight_rgba8())
        self.assertEqual(self._px(img_b, 3, 3), (220, 40, 160, 255))

        # 撤回 → 重新露出下方颜料；恢复 → 重新显色
        self._call("PUT", "/api/exhibitions/hall-b/suppliers", {"suppliers": ["alice"]})
        _, _, revoked = self._call("GET", "/api/exhibitions/hall-b/prints/P-0002.png")
        self.assertEqual(self._px(revoked, 3, 3), ALICE.over(BASE).to_straight_rgba8())
        self._call("PUT", "/api/exhibitions/hall-b/suppliers", {"suppliers": ["alice", "bob"]})
        _, _, restored = self._call("GET", "/api/exhibitions/hall-b/prints/P-0002.png")
        self.assertEqual(self._px(restored, 3, 3), (220, 40, 160, 255))

        # JSON 预览端点
        status, _, body = self._call("GET", "/api/exhibitions/hall-b/prints/P-0001")
        preview = json.loads(body)
        self.assertEqual(preview["width"], 8)
        self.assertEqual(tuple(preview["rgba8"][3][3]), (220, 40, 160, 255))

        # 印样列表 / 详情
        status, _, body = self._call("GET", "/api/prints")
        self.assertEqual([p["print_id"] for p in json.loads(body)["prints"]], ["P-0001", "P-0002"])

    def test_print_api_errors(self):
        status, _, _ = self._call("GET", "/api/exhibitions/hall-a/prints/P-9999.png")
        self.assertEqual(status, 404)
        status, _, _ = self._call("GET", "/api/prints/P-9999")
        self.assertEqual(status, 404)
        status, _, _ = self._call("POST", "/api/prints", {"burn_id": "nope"})
        self.assertEqual(status, 404)
        status, _, _ = self._call("POST", "/api/prints", {})
        self.assertEqual(status, 400)
        status, _, _ = self._call("POST", "/api/prints/composite",
                                  {"width": 0, "height": 8, "items": []})
        self.assertEqual(status, 400)
        status, _, _ = self._call("POST", "/api/prints/composite",
                                  {"width": 8, "height": 8, "items": [{"print": "P-9999"}]})
        self.assertEqual(status, 404)
        status, _, _ = self._call("PUT", "/api/exhibitions/h/suppliers", {"suppliers": [1]})
        self.assertEqual(status, 400)
        # 未确认烧录 → 409
        self._call("POST", "/api/blocks/1/0/burn", {"burn_id": "burn-pending", "fault": "drop_success"})
        status, _, _ = self._call("POST", "/api/prints", {"burn_id": "burn-pending"})
        self.assertEqual(status, 409)


if __name__ == "__main__":
    unittest.main()
