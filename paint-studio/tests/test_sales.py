import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.accounts import (
    AccountingLedger,
    BillNotFoundError,
    OperationConflictError,
    OverReturnError,
    SaleNotFoundError,
    aggregate_parties,
    scale_split,
    split_cents,
)
from paintlab.backend import PaintBackend
from paintlab.prints import Print, PrintLayer
from paintlab.geometry import Rect
from paintlab.station import BurnStation, SimulatedBurnDevice

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class SplitCentsTests(unittest.TestCase):
    """分账舍入规则的纯函数测试。"""

    def test_proportional_split_and_integer_remainder(self):
        # 贡献 1/3、1/3、1/3，每份 100 分 → 34/33/33，余量同为 1/3，按编号序补
        parties = {"a": Fraction(1, 3), "b": Fraction(1, 3), "c": Fraction(1, 3)}
        out = split_cents(100, parties)
        self.assertEqual([(e["supplier"], e["cents"]) for e in out],
                         [("a", 34), ("b", 33), ("c", 33)])
        self.assertEqual(sum(e["cents"] for e in out), 100)

    def test_remainder_tie_uses_supplier_lexicographic_then_studio_last(self):
        # 三个参与方余量全等：zoe / bob / 画室 → 字典序 bob < zoe，画室殿后
        parties = {"zoe": Fraction(1, 4), "bob": Fraction(1, 4), None: Fraction(1, 4),
                   "amy": Fraction(1, 4)}
        out = split_cents(101, parties)
        cents = {e["supplier"]: e["cents"] for e in out}
        # 101 = 25×4 + 1：四分之一人民币各 25，剩 1 分给余量最大者 → 全等余量
        #   → 字典序最靠前的供稿方 "amy" 得 26
        self.assertEqual(cents, {"amy": 26, "bob": 25, "zoe": 25, None: 25})
        self.assertEqual(sum(cents.values()), 101)

    def test_studio_tie_loses_to_supplier(self):
        # 两个参与方各 1/2，金额 3 分 → 1/1 取整后剩 1 分，余量全等 → 供稿方先得
        out = split_cents(3, {"alice": Fraction(1, 2), None: Fraction(1, 2)})
        cents = {e["supplier"]: e["cents"] for e in out}
        self.assertEqual(cents, {"alice": 2, None: 1})

    def test_transparent_print_all_to_studio(self):
        out = split_cents(199, {})
        self.assertEqual(out, [{
            "supplier": None, "studio": True,
            "contribution": [0, 1], "contribution_text": "0/1", "cents": 199,
        }])
        out = split_cents(88, {None: Fraction(0)})
        self.assertEqual(out[0]["cents"], 88)

    def test_zero_contribution_parties_excluded(self):
        # 贡献为 0 的方不参与分成（未获许可 / 完全遮住 / 未落墨）
        out = split_cents(50, {"alice": Fraction(0), "bob": Fraction(2), None: Fraction(3)})
        self.assertEqual([(e["supplier"], e["cents"]) for e in out],
                         [("bob", 20), (None, 30)])

    def test_split_always_exact_and_stable(self):
        rng = [(f"s{i}", Fraction(i + 1, 7)) for i in range(9)]
        for price in range(1, 101):
            out = split_cents(price, dict(rng))
            self.assertEqual(sum(e["cents"] for e in out), price)
            self.assertEqual([e["supplier"] for e in out], [f"s{i}" for i in range(9)])

    def test_scale_split(self):
        base = split_cents(10, {"a": Fraction(1), None: Fraction(2)})
        tripled = scale_split(base, 3)
        self.assertEqual([e["cents"] for e in tripled],
                         [e["cents"] * 3 for e in base])
        negative = scale_split(base, -2)
        self.assertEqual([e["cents"] for e in negative],
                         [-2 * e["cents"] for e in base])

    def test_aggregate_parties_signed(self):
        txns = [
            {"split": [{"supplier": "a", "cents": 5}, {"supplier": None, "cents": 2}]},
            {"split": [{"supplier": "a", "cents": -7}, {"supplier": "b", "cents": 3}]},
        ]
        self.assertEqual(aggregate_parties(txns), [
            {"supplier": "a", "studio": False, "cents": -2},
            {"supplier": "b", "studio": False, "cents": 3},
            {"supplier": None, "studio": True, "cents": 2},
        ])


class ContributionTests(unittest.TestCase):
    """贡献 = a × 上方保留层 (1-a) 之积；逐像素求和。"""

    def _lib_with(self, layers):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        backend = PaintBackend.create(Path(tmp.name) / "backend", 16, 8, 8)
        backend.attach_station(BurnStation(Path(tmp.name) / "station",
                                           device=SimulatedBurnDevice()))
        for i, (rects, r, g, b, opacity, supplier) in enumerate(layers):
            backend.add_stroke(rects, [r, g, b], opacity,
                               stroke_id=f"s{i}", supplier=supplier)
        attempt = backend.request_burn(0, 0, burn_id="burn-1")
        self.assertEqual(attempt.status, "confirmed")
        return backend, backend.register_print_from_burn("burn-1")

    def test_stacked_translucency_exact_fraction(self):
        backend, p = self._lib_with([
            ([[0, 0, 8, 8]], 10, 10, 10, 255, "under"),
            ([[0, 0, 8, 8]], 20, 20, 20, 128, "middle"),
            ([[0, 0, 8, 8]], 30, 30, 30, 64, "top"),
        ])
        c = backend.prints.contributions(p.print_id, {"under", "middle", "top"})
        self.assertEqual(c["top"], Fraction(64, 255) * 64)          # 最顶层：a × 1
        self.assertEqual(c["middle"], Fraction(128, 255) * 64 * (1 - Fraction(64, 255)))
        self.assertEqual(c["under"], Fraction(1) * 64 * (1 - Fraction(64, 255))
                         * (1 - Fraction(128, 255)))
        # 所有贡献之和 = 成品各像素不透明度之和
        img = backend.prints.render(p.print_id, {"under", "middle", "top"})
        self.assertEqual(sum(c.values()), sum(px.a for px in img.pixels))

    def test_unlicensed_and_fully_covered_have_no_contribution(self):
        backend, p = self._lib_with([
            ([[0, 0, 8, 8]], 200, 200, 200, 255, None),
            ([[1, 1, 7, 7]], 40, 160, 60, 128, "alice"),
            ([[2, 2, 6, 6]], 220, 40, 160, 255, "bob"),
        ])
        full = backend.prints.contributions(p.print_id, {"alice", "bob"})
        # bob 只盖住中心 4×4；alice 的外圈（36-16=20 像素）仍露出 → 有贡献
        self.assertEqual(
            full["alice"], Fraction(128, 255) * 20
        )
        self.assertEqual(full["bob"], Fraction(1) * 16)
        only_alice = backend.prints.contributions(p.print_id, {"alice"})
        self.assertNotIn("bob", only_alice)  # 未获许可
        self.assertEqual(only_alice["alice"], Fraction(128, 255) * 36)
        self.assertEqual(only_alice[None], Fraction(1) * 28 + Fraction(1) * 36 * (1 - Fraction(128, 255)))

    def test_clipping_removes_contribution(self):
        backend, p = self._lib_with([
            ([[0, 0, 8, 8]], 10, 10, 10, 255, "a"),
        ])
        p4 = backend.create_composite_print(4, 4, [{"print": p.print_id, "dx": 0, "dy": 0}])
        c = backend.prints.contributions(p4.print_id, {"a"})
        self.assertEqual(c["a"], 16)  # 只有画幅内 4×4 被计入
        pc = backend.create_composite_print(4, 4, [{"print": p.print_id, "dx": 100, "dy": 100}])
        self.assertEqual(backend.prints.contributions(pc.print_id, {"a"}), {})

    def test_repeated_placement_contributes_separately(self):
        backend, p = self._lib_with([
            ([[0, 0, 4, 4]], 10, 10, 10, 255, "a"),
        ])
        comp = backend.create_composite_print(8, 4, [
            {"print": p.print_id, "dx": 0, "dy": 0},
            {"print": p.print_id, "dx": 4, "dy": 0},
        ])
        c = backend.prints.contributions(comp.print_id, {"a"})
        self.assertEqual(c["a"], 32)

    def test_empty_composite_has_no_contribution(self):
        backend, p = self._lib_with([
            ([[0, 0, 8, 8]], 10, 10, 10, 255, "a"),
        ])
        blank = backend.create_composite_print(4, 4, [])
        self.assertEqual(backend.prints.contributions(blank.print_id, {"a"}), {})


class AccountingLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sales.json"
        self.ledger = AccountingLedger(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def _sale(self, op, split, qty=2, price=100):
        contributions = {
            e["supplier"]: Fraction(int(e["contribution"][0]), int(e["contribution"][1]))
            for e in split
        }
        return self.ledger.record_sale(
            "hall", op, self.ledger.fingerprint("sale", {"op": op}),
            print_id="P-0001", quantity=qty, unit_price_cents=price,
            license_suppliers=["a"], contributions=contributions,
        )

    def test_sale_view_and_remaining(self):
        view = self._sale("S1", split_cents(100, {"a": Fraction(1), None: Fraction(1)}))
        self.assertEqual(view["per_copy_split"][0]["cents"], 50)
        self.assertEqual(view["remaining_returnable"], 2)
        ret = self.ledger.record_return(
            "hall", "R1", self.ledger.fingerprint("return", {}), sale_id="S1", quantity=1)
        self.assertEqual(ret["remaining_returnable"], 1)
        self.assertEqual(ret["amount_cents"], -100)
        self.assertEqual(sum(e["cents"] for e in self.ledger.sale("hall", "S1")["per_copy_split"]), 100)

    def test_over_return_and_unknown_sale(self):
        self._sale("S1", split_cents(100, {"a": Fraction(1)}))
        with self.assertRaises(OverReturnError):
            self.ledger.record_return("hall", "R1", "fp", sale_id="S1", quantity=3)
        with self.assertRaises(SaleNotFoundError):
            self.ledger.record_return("hall", "R2", "fp", sale_id="S9", quantity=1)

    def test_settlement_seals_and_opens_next(self):
        self._sale("S1", split_cents(100, {"a": Fraction(1)}))
        bill = self.ledger.record_settlement("hall", "C1", "fp")
        self.assertEqual(bill["bill_id"], "B-0001")
        period = self.ledger.current_period("hall")
        self.assertEqual(period["period"], 2)
        self.assertEqual(period["transactions"], [])
        late = self.ledger.record_return(
            "hall", "R1", self.ledger.fingerprint("return", {}), sale_id="S1", quantity=1)
        self.assertEqual(late["period"], 2)
        self.assertEqual(self.ledger.bill("hall", "B-0001"), bill)
        period2 = self.ledger.current_period("hall")
        self.assertEqual(period2["parties"][0]["cents"], -100)

    def test_operation_conflict(self):
        fp = self.ledger.fingerprint("sale", {"op": "S1"})
        self._sale("S1", split_cents(100, {"a": Fraction(1)}))
        with self.assertRaises(OperationConflictError):
            self.ledger.check_operation("hall", "S1", "return", "fp2")
        self.assertEqual(self.ledger.check_operation("hall", "S1", "sale", fp)["sale_id"], "S1")

    def test_persistence(self):
        self._sale("S1", split_cents(100, {"a": Fraction(1)}))
        self.ledger.record_settlement("hall", "C1", "fp")
        self.ledger.record_sale(
            "hall2", "S2", "fp", print_id="P-0001", quantity=1, unit_price_cents=10,
            license_suppliers=[], contributions={})
        reloaded = AccountingLedger(self.path)
        self.assertEqual(reloaded.bill("hall", "B-0001")["net_cents"], 200)
        self.assertEqual(reloaded.current_period("hall")["period"], 2)
        self.assertEqual(reloaded.current_period("hall2")["period"], 1)


class SalesApiTests(unittest.TestCase):
    """HTTP 全链路（销售 / 退印 / 结账 / 幂等 / 重启）。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.root = root
        cls.backend = PaintBackend.create(root / "backend", 16, 8, 8)
        cls.backend.attach_station(BurnStation(root / "station", device=SimulatedBurnDevice()))
        from paintlab.api import build_server
        cls.server = build_server(cls.backend, host="127.0.0.1", port=0,
                                  web_dir=PROJECT_ROOT / "web")
        cls.port = cls.server.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        b = cls.backend
        b.add_stroke([[0, 0, 8, 8]], [200, 200, 200], 255, stroke_id="base")
        b.add_stroke([[1, 1, 7, 7]], [40, 160, 60], 128, stroke_id="alice", supplier="alice")
        b.add_stroke([[2, 2, 6, 6]], [220, 40, 160], 255, stroke_id="bob", supplier="bob")
        assert b.request_burn(0, 0, burn_id="burn-1").status == "confirmed"
        b.register_print_from_burn("burn-1")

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
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def _json(self, method, path, body=None, expect=200):
        status, raw = self._call(method, path, body)
        self.assertEqual(status, expect, raw[:400])
        return json.loads(raw)

    def test_full_accounting_flow(self):
        self._json("PUT", "/api/exhibitions/hall/suppliers", {"suppliers": ["alice", "bob"]})
        sale = self._json("POST", "/api/exhibitions/hall/sales",
                          {"operation_id": "S1", "print_id": "P-0001",
                           "quantity": 3, "unit_price_cents": 100}, expect=201)
        self.assertEqual(sum(e["cents"] for e in sale["per_copy_split"]), 100)
        self.assertEqual(sale["remaining_returnable"], 3)
        self.assertEqual(sale["total_cents"], 300)
        # 退印 / 超退 / 未知销售
        ret = self._json("POST", "/api/exhibitions/hall/returns",
                         {"operation_id": "R1", "sale_id": "S1", "quantity": 2}, expect=201)
        self.assertEqual(ret["remaining_returnable"], 1)
        status, _ = self._call("POST", "/api/exhibitions/hall/returns",
                               {"operation_id": "R2", "sale_id": "S1", "quantity": 2})
        self.assertEqual(status, 409)
        status, _ = self._call("POST", "/api/exhibitions/hall/returns",
                               {"operation_id": "R3", "sale_id": "S404", "quantity": 1})
        self.assertEqual(status, 404)
        # 结账 / 跨期退印
        bill = self._json("POST", "/api/exhibitions/hall/settle",
                          {"operation_id": "C1"}, expect=201)
        self.assertEqual(bill["net_cents"], 100)
        account = self._json("GET", "/api/exhibitions/hall/account")
        self.assertEqual(account["current_period"]["period"], 2)
        self.assertEqual(len(account["sealed_bills"]), 1)
        late = self._json("POST", "/api/exhibitions/hall/returns",
                          {"operation_id": "R4", "sale_id": "S1", "quantity": 1}, expect=201)
        period = self._json("GET", "/api/exhibitions/hall/period")
        self.assertEqual(period["transactions"][0]["operation_id"], "R4")
        self.assertLessEqual(period["net_cents"], 0)
        self.assertEqual(self._json("GET", "/api/exhibitions/hall/bills/B-0001"), bill)
        # 幂等 / 冲突
        replay = self._json("POST", "/api/exhibitions/hall/sales",
                            {"operation_id": "S1", "print_id": "P-0001",
                             "quantity": 3, "unit_price_cents": 100}, expect=201)
        self.assertEqual(replay, sale)
        status, _ = self._call("POST", "/api/exhibitions/hall/sales",
                               {"operation_id": "S1", "print_id": "P-0001",
                                "quantity": 4, "unit_price_cents": 100})
        self.assertEqual(status, 409)
        # 许可变化不影响原销售；之后的销售按新许可
        self._json("PUT", "/api/exhibitions/hall/suppliers", {"suppliers": ["alice"]})
        self.assertEqual(self._json("GET", "/api/exhibitions/hall/sales/S1")["license_suppliers"],
                         ["alice", "bob"])
        new_sale = self._json("POST", "/api/exhibitions/hall/sales",
                              {"operation_id": "S2", "print_id": "P-0001",
                               "quantity": 1, "unit_price_cents": 50}, expect=201)
        self.assertEqual(new_sale["license_suppliers"], ["alice"])
        self.assertNotIn("bob", [e["supplier"] for e in new_sale["contributions"]])
        # 未知印样 / 参数校验
        status, _ = self._call("POST", "/api/exhibitions/hall/sales",
                               {"operation_id": "S3", "print_id": "P-9999",
                                "quantity": 1, "unit_price_cents": 10})
        self.assertEqual(status, 404)
        for bad in ({"quantity": 0}, {"quantity": True}, {"quantity": -1},
                    {"unit_price_cents": 0}, {"print_id": None}):
            body = {"operation_id": "SX", "print_id": "P-0001",
                    "quantity": 1, "unit_price_cents": 10}
            body.update(bad)
            status, _ = self._call("POST", "/api/exhibitions/hall/sales", body)
            self.assertEqual(status, 400, bad)
        status, _ = self._call("POST", "/api/exhibitions/hall/sales", {})
        self.assertEqual(status, 400)
        status, _ = self._call("POST", "/api/exhibitions/hall/sales",
                               {"operation_id": "  ", "print_id": "P-0001",
                                "quantity": 1, "unit_price_cents": 10})
        self.assertEqual(status, 400)
        status, _ = self._call("GET", "/api/exhibitions/hall/bills/B-9999")
        self.assertEqual(status, 404)
        status, _ = self._call("GET", "/api/exhibitions/hall/operations/nope")
        self.assertEqual(status, 404)

    def test_restart_persistence(self):
        # 这里的后端对象本轮已在内存中：重新 load 一份，核对账目原样
        reloaded = PaintBackend.load(self.root / "backend")
        self.assertEqual(reloaded.sale_view("hall", "S1")["remaining_returnable"], 0)
        self.assertEqual(reloaded.bill_view("hall", "B-0001")["net_cents"], 100)
        self.assertEqual(reloaded.current_period_view("hall")["period"], 2)

    def test_canvas_reset_does_not_touch_accounts(self):
        # 确保账本落过盘（登记一笔销售），再验证重置画布不改动它
        self._json("POST", "/api/exhibitions/reset-hall/sales",
                   {"operation_id": "RESET-PROBE", "print_id": "P-0001",
                    "quantity": 1, "unit_price_cents": 3}, expect=201)
        ledger_path = self.root / "backend" / "sales.json"
        before = ledger_path.read_bytes()
        self._json("PUT", "/api/canvas", {"width": 16, "height": 8, "block_size": 8}, expect=201)
        self.assertEqual(ledger_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
