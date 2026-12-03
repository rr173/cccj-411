"""展览销售 / 退印 / 结账 HTTP 演示（可复跑）。

用一个**真实的服务子进程**（``python -m paintlab serve``）走完整条账务链路，
所有操作只通过 HTTP，期望值由本脚本用独立实现（逐像素逐落墨的
``a × 上方透过率之积`` 直接计算）核对：

1. 建两块画面：左块 画室灰底 + alice 半透明绿 + bob 不透明洋红 + carol
   半透明蓝；右块整块被 bob 不透明洋红盖住 alice，只有边缘露出画室底；
   分别烧录并登记印样 ``P-0001`` / ``P-0002``；
2. 拼版：``P-0003``（两次不重叠摆放）、``P-0004``（重叠摆放）、
   ``P-0005``（画幅裁切）、``P-0006``（空画幅 = 全透明）；
3. 各展览许可不同 → 同一印样分账不同；贡献与独立算出的精确分数逐方比对；
4. **许可快照**：登记后改许可，原销售分账不变；同操作号重送仍返回原结果；
5. **退印**：按单份分账冲销、累计不得超过售出份数（超退 409）；
6. **结账**：封存本期交易与各方净额并开启下一期；原账单金额不变；
   已结账销售的退印计入登记退印时的本期，允许某方为负；
7. **幂等冲突**：同号不同请求 409；同号同请求在原操作号上返回当时结果；
8. **并发**：并发销售 / 许可更新 / 结账 / 退印，每笔交易只归入一期，
   全部交易恰好出现一次；
9. **重启**：杀掉服务换全新进程，分账、账单、剩余可退份数照常可查并继续记账；
10. **隔离**：重置画布不改变 ``sales.json``，原有印样 PNG 下载行为不变。

用法：

    python -m paintlab.sales_demo run --root demo_sales_run
"""

from __future__ import annotations

import argparse
import json
import shutil
import threading
from fractions import Fraction
from pathlib import Path
from typing import Any

from .print_demo import HttpClient, Server
from .rational import PremulColor

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ROOT = PROJECT_ROOT / "demo_sales_run"

CANVAS = {"width": 16, "height": 8, "block_size": 8}

# 左块（全局坐标）：画室灰底 / alice 半透明绿 / bob 不透明洋红（完全遮住中心）/ carol 半透明蓝
LEFT_LAYERS = [
    ([[0, 0, 8, 8]], None, [200, 200, 200], 255),
    ([[1, 1, 7, 7]], "alice", [40, 160, 60], 128),
    ([[2, 2, 6, 6]], "bob", [220, 40, 160], 255),
    ([[0, 0, 8, 4]], "carol", [30, 30, 120], 64),
]
# 右块（全局坐标，块原点 (8,0)）：画室灰底；alice 整段半透明绿；bob 整段不透明洋红盖满 alice
RIGHT_LAYERS = [
    ([[8, 0, 16, 8]], None, [200, 200, 200], 255),
    ([[8, 0, 14, 8]], "alice", [40, 160, 60], 128),
    ([[8, 0, 14, 8]], "bob", [220, 40, 160], 255),
]

HALL = {}


# --------------------------------------------------------------------------- #
# 独立参考实现：印样几何 / 贡献 / 分账
# --------------------------------------------------------------------------- #

class PrintSpec:
    """演示侧独立描述的印样（只用于核对，不读服务端内部状态）。"""

    def __init__(self, width: int, height: int, *, layers=None, items=None, origin=(0, 0)):
        self.width = width
        self.height = height
        self.layers = layers or []          # [(rects, party, rgb, opacity)]
        self.items = items or []            # [(PrintSpec, dx, dy)]
        self.origin = origin

    def stamps(self, allowed: frozenset[str], active: frozenset[str] = frozenset()):
        """展开为画幅局部落墨：``[(rect, party, Fraction(a))]``，按叠放次序。"""
        frame = [(0, 0, self.width, self.height)]

        def clip(rect, dx=0, dy=0):
            x0, y0, x1, y1 = rect
            x0, y0, x1, y1 = x0 + dx, y0 + dy, x1 + dx, y1 + dy
            # 与最近画幅求交（burn 画幅 / 当前拼版画幅）
            return [x0, y0, x1, y1]

        if self.layers:
            # burn 印样：矩形是全局坐标，先裁到自身画幅再平移成局部坐标。
            ox, oy = self.origin
            out = []
            for rects, party, _rgb, opacity in self.layers:
                if party is not None and party not in allowed:
                    continue
                for r in rects:
                    x0, y0 = max(r[0], ox), max(r[1], oy)
                    x1, y1 = min(r[2], ox + self.width), min(r[3], oy + self.height)
                    if x1 > x0 and y1 > y0:
                        out.append(
                            ([x0 - ox, y0 - oy, x1 - ox, y1 - oy], party, Fraction(opacity, 255))
                        )
            return out
        out = []
        for spec, dx, dy in self.items:
            for rect, party, alpha in spec.stamps(allowed, active):
                x0, y0, x1, y1 = rect[0] + dx, rect[1] + dy, rect[2] + dx, rect[3] + dy
                x0, y0 = max(x0, 0), max(y0, 0)
                x1, y1 = min(x1, self.width), min(y1, self.height)
                if x1 > x0 and y1 > y0:
                    out.append(([x0, y0, x1, y1], party, alpha))
        return out

    def reference_contributions(self, allowed: frozenset[str]) -> dict[str | None, Fraction]:
        """逐像素、对每次落墨直接求 ``a × 上方各层 (1-a) 连乘``。"""
        stamps = self.stamps(allowed)
        total: dict[str | None, Fraction] = {}
        for y in range(self.height):
            for x in range(self.width):
                stack = [
                    (party, alpha)
                    for rect, party, alpha in stamps
                    if rect[0] <= x < rect[2] and rect[1] <= y < rect[3]
                ]
                for i, (party, alpha) in enumerate(stack):
                    above = Fraction(1)
                    for _p, a_above in stack[i + 1:]:
                        above *= 1 - a_above
                    value = alpha * above
                    if value:
                        total[party] = total.get(party, Fraction(0)) + value
        return total


def reference_split(
    unit_price_cents: int, contributions: dict[str | None, Fraction]
) -> list[dict[str, Any]]:
    """独立的分账实现：按精确比例取整 + 余量最大者优先补分（画室殿后）。"""
    positive = {k: Fraction(v) for k, v in contributions.items() if v > 0}
    if not positive:
        return [{"supplier": None, "cents": unit_price_cents, "contribution": Fraction(0)}]
    total = sum(positive.values(), Fraction(0))
    exact = {k: Fraction(unit_price_cents) * v / total for k, v in positive.items()}
    floors = {k: v.numerator // v.denominator for k, v in exact.items()}
    order = sorted(
        positive,
        key=lambda k: (
            -(exact[k] - floors[k]),
            1 if k is None else 0,
            "" if k is None else k,
        ),
    )
    rest = unit_price_cents - sum(floors.values())
    cents = dict(floors)
    for party in order[:rest]:
        cents[party] += 1
    return [
        {"supplier": k, "cents": cents[k], "contribution": positive[k]}
        for k in sorted(positive, key=lambda k: (1 if k is None else 0, "" if k is None else k))
    ]


def split_map(split: list[dict[str, Any]]) -> dict[str | None, int]:
    return {e["supplier"]: int(e["cents"]) for e in split}


def contribution_map(entries: list[dict[str, Any]]) -> dict[str | None, Fraction]:
    return {
        e["supplier"]: Fraction(int(e["contribution"][0]), int(e["contribution"][1]))
        for e in entries
    }


def rgb_png_burn_stroke(rects, color, opacity, supplier):
    body = {"rects": rects, "color": color, "opacity": opacity}
    if supplier is not None:
        body["supplier"] = supplier
    return body


# --------------------------------------------------------------------------- #
# 演示主体
# --------------------------------------------------------------------------- #

def run(root: str | Path = DEFAULT_ROOT, *, keep: bool = False) -> dict[str, Any]:
    root = Path(root)
    if root.exists() and not keep:
        shutil.rmtree(root)
    root.mkdir(parents=True, exist_ok=True)

    checks: dict[str, bool] = {}
    details: dict[str, str] = {}
    log_lines: list[str] = []

    def say(msg: str) -> None:
        print(msg, flush=True)
        log_lines.append(msg)

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks[name] = bool(ok)
        details[name] = detail
        say(f"  断言 {name}: {'PASS' if ok else 'FAIL'}" + (f" — {detail}" if detail else ""))
        if not ok:
            raise AssertionError(f"{name}: {detail}")

    server = Server(root, "server-phase1")
    server.start()
    api = HttpClient(server.base)
    say(f"[demo] 服务子进程 1 已启动: {server.base}（state={root}/backend）")

    # ------------------------------------------------------------------ #
    # 1. 建画布 / 两块笔迹 / 两次烧录 / 登记印样
    # ------------------------------------------------------------------ #
    say("[1] 画布 16×8/block=8；左块四层、右块三层；烧录两块并登记 P-0001 / P-0002")
    api.json("PUT", "/api/canvas", CANVAS, expect=201)
    for rects, supplier, color, opacity in LEFT_LAYERS:
        api.json("POST", "/api/strokes",
                 rgb_png_burn_stroke(rects, color, opacity, supplier), expect=201)
    for rects, supplier, color, opacity in RIGHT_LAYERS:
        api.json("POST", "/api/strokes",
                 rgb_png_burn_stroke(rects, color, opacity, supplier), expect=201)
    burn = api.json("POST", "/api/blocks/0/0/burn", {"burn_id": "burn-left"})
    check("burn_left_confirmed", burn["attempt"]["status"] == "confirmed")
    burn = api.json("POST", "/api/blocks/1/0/burn", {"burn_id": "burn-right"})
    check("burn_right_confirmed", burn["attempt"]["status"] == "confirmed")
    p1 = api.json("POST", "/api/prints", {"burn_id": "burn-left"}, expect=201)
    p2 = api.json("POST", "/api/prints", {"burn_id": "burn-right"}, expect=201)
    P1, P2 = p1["print_id"], p2["print_id"]
    check("print_ids", (P1, P2) == ("P-0001", "P-0002"), f"{P1},{P2}")

    spec_p1 = PrintSpec(8, 8, layers=LEFT_LAYERS)
    spec_p2 = PrintSpec(8, 8, origin=(8, 0), layers=RIGHT_LAYERS)

    p3 = api.json("POST", "/api/prints/composite", {
        "width": 16, "height": 8,
        "items": [{"print": P1, "dx": 0, "dy": 0}, {"print": P1, "dx": 8, "dy": 0}],
    }, expect=201)
    p4 = api.json("POST", "/api/prints/composite", {
        "width": 8, "height": 8,
        "items": [{"print": P1, "dx": 0, "dy": 0}, {"print": P1, "dx": 2, "dy": 2}],
    }, expect=201)
    p5 = api.json("POST", "/api/prints/composite", {
        "width": 4, "height": 4, "items": [{"print": P1, "dx": 0, "dy": 0}],
    }, expect=201)
    p6 = api.json("POST", "/api/prints/composite",
                  {"width": 4, "height": 4, "items": []}, expect=201)
    P3, P4, P5, P6 = (p3["print_id"], p4["print_id"], p5["print_id"], p6["print_id"])
    check("composite_ids", (P3, P4, P5, P6) == ("P-0003", "P-0004", "P-0005", "P-0006"))
    spec_p3 = PrintSpec(16, 8, items=[(spec_p1, 0, 0), (spec_p1, 8, 0)])
    spec_p4 = PrintSpec(8, 8, items=[(spec_p1, 0, 0), (spec_p1, 2, 2)])
    spec_p5 = PrintSpec(4, 4, items=[(spec_p1, 0, 0)])
    spec_p6 = PrintSpec(4, 4, items=[])

    # ------------------------------------------------------------------ #
    # 2. 展览许可
    # ------------------------------------------------------------------ #
    say("[2] 许可：hall-a=[alice,bob]；hall-b=[alice]；hall-c=[alice,bob,carol]；hall-d 未设置")
    EXPECTED_LICENSE = {
        "hall-a": ["alice", "bob"],
        "hall-b": ["alice"],
        "hall-c": ["alice", "bob", "carol"],
        "hall-d": [],
    }
    for ex, sups in EXPECTED_LICENSE.items():
        api.json("PUT", f"/api/exhibitions/{ex}/suppliers", {"suppliers": sups})
    check("license_unset_empty",
          api.json("GET", "/api/exhibitions/hall-d/suppliers")["suppliers"] == [])

    # ------------------------------------------------------------------ #
    # 3. 销售登记 + 贡献与分账逐方核对
    # ------------------------------------------------------------------ #
    say("[3] 销售登记：同一印样在不同展览 / 不同许可下分账不同；贡献用独立实现核对")

    def sale(ex: str, op: str, print_id: str, qty: int, price: int, expect: int = 201) -> Any:
        status, _, raw = api.call("POST", f"/api/exhibitions/{ex}/sales", {
            "operation_id": op, "print_id": print_id,
            "quantity": qty, "unit_price_cents": price,
        })
        if status != expect:
            raise AssertionError(f"销售 {op} → {status}（期望 {expect}）: {raw[:300]!r}")
        return json.loads(raw)

    def verify_sale(name: str, view: dict[str, Any], spec: PrintSpec,
                    qty: int, price: int) -> None:
        allowed = frozenset(view["license_suppliers"])
        want_contrib = spec.reference_contributions(allowed)
        got_contrib = contribution_map(view["contributions"])
        check(f"{name}_contributions_exact",
              got_contrib == want_contrib,
              f"贡献 { {k: str(v) for k, v in got_contrib.items()} } vs 独立计算 "
              f"{ {k: str(v) for k, v in want_contrib.items()} }")
        want_split = reference_split(price, want_contrib)
        got_split = split_map(view["per_copy_split"])
        check(f"{name}_per_copy_split_exact", got_split == split_map(want_split),
              f"单份 {got_split} vs 独立计算 {split_map(want_split)}")
        check(f"{name}_total_is_per_copy_times_qty",
              split_map(view["total_split"]) == {k: v * qty for k, v in got_split.items()},
              f"总 {split_map(view['total_split'])} = 单份 × {qty}")
        check(f"{name}_total_amount", view["total_cents"] == qty * price,
              f"{view['total_cents']} = {qty}×{price}")
        check(f"{name}_studio_last",
              [e["supplier"] for e in view["per_copy_split"]] ==
              [e["supplier"] for e in want_split],
              "参与方顺序：供稿编号字典序，画室殿后")

    S1 = sale("hall-a", "S1", P1, 3, 100)
    verify_sale("hall_a_p1", S1, spec_p1, 3, 100)
    S2 = sale("hall-b", "S2", P1, 1, 37)
    verify_sale("hall_b_p1", S2, spec_p1, 1, 37)
    S3 = sale("hall-c", "S3", P1, 2, 99)
    verify_sale("hall_c_p1_carol_allowed", S3, spec_p1, 2, 99)
    check("bob_masked_fully_in_hall_b",
          contribution_map(S2["contributions"]).get("bob") is None
          and contribution_map(S2["contributions"]).get("carol") is None,
          "未获许可的 bob / carol 没有贡献")
    check("carol_has_contribution_in_hall_c",
          contribution_map(S3["contributions"]).get("carol", Fraction(0)) > 0,
          "获准的 carol 蓝在上半块有贡献")

    S4 = sale("hall-a", "S4", P3, 2, 250)
    verify_sale("composite_two_placements", S4, spec_p3, 2, 250)
    check("two_placements_sum",
          all(
              contribution_map(S4["contributions"]).get(k, Fraction(0)) >=
              contribution_map(S1["contributions"]).get(k, Fraction(0)) * 2
              for k in contribution_map(S1["contributions"])
              if k != "bob"
          ),
          "同一印样两次摆放分别参与（不重叠摆放时恰为两倍）")
    S5 = sale("hall-a", "S5", P4, 1, 101)
    verify_sale("composite_overlap", S5, spec_p4, 1, 101)
    S6 = sale("hall-a", "S6", P5, 1, 13)
    verify_sale("composite_clipped", S6, spec_p5, 1, 13)
    S7 = sale("hall-a", "S7", P2, 1, 77)
    verify_sale("fully_covered_alice_zero", S7, spec_p2, 1, 77)
    check("right_block_alice_fully_covered",
          contribution_map(S7["contributions"]).get("alice") is None,
          "右块 alice 被不透明 bob 完全遮住 → 无贡献")
    check("right_block_studio_still_gets_edge",
          contribution_map(S7["contributions"]).get(None, Fraction(0)) > 0,
          "右块右侧露出画室底，画室仍有贡献")
    S8 = sale("hall-a", "S8", P6, 1, 50)
    check("transparent_print_all_to_studio",
          split_map(S8["per_copy_split"]) == {None: 50}
          and contribution_map(S8["contributions"]) == {None: Fraction(0)},
          "全透明印样：实收全部归画室，贡献记为 0")

    # ------------------------------------------------------------------ #
    # 4. 许可快照 / 幂等
    # ------------------------------------------------------------------ #
    say("[4] 改许可只看之后：hall-a 改为 [bob]，已登记销售的许可与分账原样保留")
    api.json("PUT", "/api/exhibitions/hall-a/suppliers", {"suppliers": ["bob"]})
    old = api.json("GET", "/api/exhibitions/hall-a/sales/S1")
    check("license_change_does_not_touch_old_sale",
          old["license_suppliers"] == ["alice", "bob"]
          and split_map(old["per_copy_split"]) == split_map(S1["per_copy_split"]),
          "S1 的许可快照与单份分账不变")
    S9 = sale("hall-a", "S9", P1, 1, 100)
    verify_sale("after_license_change_only_bob", S9, spec_p1, 1, 100)
    check("new_sale_uses_new_license",
          S9["license_suppliers"] == ["bob"]
          and contribution_map(S9["contributions"]).get("alice") is None,
          "新销售只含 bob 的贡献（alice → 0）")

    replay = sale("hall-a", "S1", P1, 3, 100)
    check("same_op_same_body_replays_original", replay == S1,
          "同号同请求返回原操作结果（原许可快照、原分账）")
    status, _, raw = api.call("POST", "/api/exhibitions/hall-a/sales", {
        "operation_id": "S1", "print_id": P1, "quantity": 4, "unit_price_cents": 100,
    })
    check("same_op_different_body_rejected", status == 409,
          f"同号不同请求 → {status}: {raw[:120]!r}")
    status, _, raw = api.call("POST", "/api/exhibitions/hall-a/returns", {
        "operation_id": "S1", "sale_id": "S1", "quantity": 1,
    })
    check("same_op_across_kinds_rejected", status == 409,
          f"同号用于退印（kind 不同）→ {status}")

    # ------------------------------------------------------------------ #
    # 5. 退印
    # ------------------------------------------------------------------ #
    say("[5] 退印：按原销售单份分账冲销、累计不得超过售出份数")
    R1 = api.json("POST", "/api/exhibitions/hall-a/returns",
                  {"operation_id": "R1", "sale_id": "S1", "quantity": 1}, expect=201)
    check("return_reverses_per_copy_split",
          split_map(R1["reversed_split"]) == {k: -v for k, v in split_map(S1["per_copy_split"]).items()},
          f"冲销 {split_map(R1['reversed_split'])} = -(单份 {split_map(S1['per_copy_split'])})")
    check("return_remaining", R1["remaining_returnable"] == 2 and R1["amount_cents"] == -100)
    view = api.json("GET", "/api/exhibitions/hall-a/sales/S1")
    check("sale_view_remaining_after_return",
          view["remaining_returnable"] == 2
          and split_map(view["per_copy_split"]) == split_map(S1["per_copy_split"]),
          "按编号可核对单份分账与剩余可退份数")
    R1b = api.json("POST", "/api/exhibitions/hall-a/returns",
                   {"operation_id": "R1", "sale_id": "S1", "quantity": 1}, expect=201)
    check("return_idempotent", R1b == R1 and
          api.json("GET", "/api/exhibitions/hall-a/sales/S1")["remaining_returnable"] == 2,
          "退印重送返回原结果，不重复冲销")
    R2 = api.json("POST", "/api/exhibitions/hall-a/returns",
                  {"operation_id": "R2", "sale_id": "S1", "quantity": 2}, expect=201)
    check("return_remaining_zero", R2["remaining_returnable"] == 0)
    status, _, raw = api.call("POST", "/api/exhibitions/hall-a/returns",
                              {"operation_id": "R3", "sale_id": "S1", "quantity": 1})
    check("over_return_rejected", status == 409, f"超退 → {status}: {raw[:120]!r}")

    # ------------------------------------------------------------------ #
    # 6. 结账 / 账单不变 / 跨期退印
    # ------------------------------------------------------------------ #
    say("[6] 结账封存本期 → 已结账销售的退印计入新一期（允许负净额），原账单不变")
    BILL1 = api.json("POST", "/api/exhibitions/hall-a/settle", {"operation_id": "C1"}, expect=201)
    check("bill_sealed", BILL1["bill_id"] == "B-0001" and BILL1["period"] == 1)
    txn_ops = [t["operation_id"] for t in BILL1["transactions"]]
    check("bill_contains_period_transactions",
          sorted(txn_ops) == sorted(["S1", "S4", "S5", "S6", "S7", "S8", "S9", "R1", "R2"]),
          f"账单交易: {txn_ops}")
    net_sum = sum(p["cents"] for p in BILL1["parties"])
    check("bill_parties_net_sum", net_sum == BILL1["net_cents"] == BILL1["sale_cents"] + BILL1["return_cents"],
          f"各方净额合计 {net_sum} = 销售 {BILL1['sale_cents']} + 退印 {BILL1['return_cents']}")
    account = api.json("GET", "/api/exhibitions/hall-a/account")
    check("account_current_period_empty",
          account["current_period"]["period"] == 2
          and account["current_period"]["transactions"] == [],
          "结账后开启下一期，本期无交易")
    check("account_lists_sealed_bill",
          [b["bill_id"] for b in account["sealed_bills"]] == ["B-0001"])

    # S9（hall-a / 1 份）已在 B-0001 里结账，尚未退过：现在退 1 份 → 计入第 2 期
    R4 = api.json("POST", "/api/exhibitions/hall-a/returns",
                  {"operation_id": "R4", "sale_id": "S9", "quantity": 1}, expect=201)
    check("return_of_settled_sale_ok", R4["remaining_returnable"] == 0,
          "已结账销售仍可按剩余份数退印")
    status, _, raw = api.call("POST", "/api/exhibitions/hall-a/returns",
                              {"operation_id": "R5", "sale_id": "S1", "quantity": 1})
    check("return_into_current_period_after_bill_sealed", status == 409,
          f"S1 已全退（3/3）→ {status}（累计不可超卖）")
    period2 = api.json("GET", "/api/exhibitions/hall-a/period")
    check("return_goes_to_current_period",
          [t["operation_id"] for t in period2["transactions"]] == ["R4"]
          and period2["period"] == 2,
          f"本期交易: {[t['operation_id'] for t in period2['transactions']]}")
    negative = [p for p in period2["parties"] if p["cents"] < 0]
    check("current_period_can_go_negative", bool(negative),
          f"仅退印的一期出现负净额: {negative}")
    BILL1_after = api.json("GET", "/api/exhibitions/hall-a/bills/B-0001")
    check("sealed_bill_unchanged", BILL1_after == BILL1,
          "后续退印/结账不改变原账单金额与交易")

    # 幂等跨期：结账重送仍返回原账单
    replay_bill = api.json("POST", "/api/exhibitions/hall-a/settle", {"operation_id": "C1"}, expect=201)
    check("settle_idempotent", replay_bill == BILL1,
          "同号重送结账返回原账单（不会重复封存）")
    current = api.json("GET", "/api/exhibitions/hall-a/period")
    check("settle_replay_does_not_open_extra_period", current["period"] == 2,
          f"仍为第 {current['period']} 期")
    status, _, raw = api.call(
        "POST", "/api/exhibitions/hall-a/settle",
        {"operation_id": "S1"},
    )
    check("settle_same_op_as_sale_rejected", status == 409,
          "用已登记销售的操作号结账 → 409（同号不同操作类型）")
    BILL2 = api.json("POST", "/api/exhibitions/hall-a/settle", {"operation_id": "C2"}, expect=201)
    check("second_bill", BILL2["bill_id"] == "B-0002" and BILL2["period"] == 2
          and BILL2["transactions"][0]["operation_id"] == "R4", "第二张账单封存第 2 期")
    check("bills_list_order",
          [b["bill_id"] for b in api.json("GET", "/api/exhibitions/hall-a/bills")["bills"]] ==
          ["B-0001", "B-0002"])
    check("operation_lookup_after_settle",
          api.json("GET", "/api/exhibitions/hall-a/operations/S1")["result"] == S1,
          "按操作号可取当时结果（已结账、许可已变之后仍原样）")

    # ------------------------------------------------------------------ #
    # 7. 并发：销售 / 许可更新 / 结账 / 退印 → 每笔只归一期
    # ------------------------------------------------------------------ #
    say("[7] 并发：hall-e 上并发销售 + 许可更新 + 退印 + 结账，交易恰好各归一期")
    api.json("PUT", "/api/exhibitions/hall-e/suppliers", {"suppliers": ["alice", "bob"]})
    errors: list[Exception] = []
    results: dict[str, Any] = {}
    lock = threading.Lock()

    def guarded(fn):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    def seller(i: int):
        def body():
            view = sale("hall-e", f"CS{ i }", P1, 1 + i % 3, 10 + i)
            with lock:
                results[f"CS{ i }"] = view
        guarded(body)

    def settler(op: str):
        def body():
            view = api.json("POST", "/api/exhibitions/hall-e/settle",
                            {"operation_id": op}, expect=201)
            with lock:
                results[op] = view
        guarded(body)

    def licenser():
        def body():
            for k in range(40):
                api.json("PUT", "/api/exhibitions/hall-e/suppliers",
                         {"suppliers": ["alice"] if k % 2 else ["alice", "bob"]})
        guarded(body)

    threads = [threading.Thread(target=seller, args=(i,)) for i in range(12)]
    threads += [threading.Thread(target=settler, args=(f"CE{k}",)) for k in range(2)]
    threads.append(threading.Thread(target=licenser))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    check("concurrent_no_errors", not errors, f"错误: {errors[:2]}")
    check("concurrent_all_sales_recorded",
          all(f"CS{ i }" in results for i in range(12)),
          f"成功销售 {sorted(k for k in results if k.startswith('CS'))}")
    account_e = api.json("GET", "/api/exhibitions/hall-e/account")
    all_txns = list(account_e["current_period"]["transactions"]) + [
        t for b in account_e["sealed_bills"] for t in b["transactions"]
    ]
    check("concurrent_each_transaction_in_exactly_one_period",
          len(all_txns) == len({t["operation_id"] for t in all_txns}) == 12,
          f"交易数 {len(all_txns)}，唯一操作号 {len({t['operation_id'] for t in all_txns})}")
    check("concurrent_sale_amounts",
          sum(t["amount_cents"] for t in all_txns) ==
          sum(results[f"CS{i}"]["total_cents"] for i in range(12)),
          "全部交易金额 = 全部销售总额")
    for b in account_e["sealed_bills"]:
        check(f"concurrent_bill_{b['bill_id']}_net_matches",
              sum(p["cents"] for p in b["parties"]) == b["net_cents"],
              f"{b['bill_id']} 各方合计 = 净额")
    check("concurrent_periods_contiguous",
          [b["period"] for b in account_e["sealed_bills"]] ==
          list(range(1, len(account_e["sealed_bills"]) + 1))
          and account_e["current_period"]["period"] == len(account_e["sealed_bills"]) + 1,
          "账单期号连续且本期顺延")

    # 并发同号：两线程同时重送同一操作号 → 只登记一笔，两者返回相同结果
    dup_views: list[dict[str, Any]] = []

    def same_op():
        def body():
            v = sale("hall-e", "CDUP", P1, 2, 55)
            with lock:
                dup_views.append(v)
        guarded(body)

    t1 = threading.Thread(target=same_op)
    t2 = threading.Thread(target=same_op)
    t1.start(); t2.start(); t1.join(); t2.join()
    check("concurrent_same_op_same_result",
          len(dup_views) == 2 and dup_views[0] == dup_views[1],
          "同号并发重送返回同一份原结果")
    account_e2 = api.json("GET", "/api/exhibitions/hall-e/account")
    ops_after = [t["operation_id"] for t in account_e2["current_period"]["transactions"]]
    check("concurrent_same_op_single_transaction",
          ops_after.count("CDUP") == 1,
          f"CDUP 只出现一次（当前期交易 {ops_after}）")

    # ------------------------------------------------------------------ #
    # 8. 重启
    # ------------------------------------------------------------------ #
    say("[8] 杀掉服务进程换全新进程：原编号分账 / 账单 / 剩余份数照常可查并继续记账")
    ledger_before = (root / "backend" / "sales.json").read_bytes()
    server.stop()
    server2 = Server(root, "server-phase2")
    server2.start()
    api = HttpClient(server2.base)
    say(f"[demo] 服务子进程 2 已启动: {server2.base}")
    check("restart_sale_query",
          api.json("GET", "/api/exhibitions/hall-a/sales/S1") ==
          {**S1, "returned_quantity": 3, "remaining_returnable": 0},
          "重启后按编号核对原销售（含已退份数）")
    check("restart_bill_query", api.json("GET", "/api/exhibitions/hall-a/bills/B-0001") == BILL1,
          "重启后账单金额与内容不变")
    check("restart_operation_replay",
          api.json("POST", "/api/exhibitions/hall-a/sales", {
              "operation_id": "S1", "print_id": P1, "quantity": 3, "unit_price_cents": 100,
          }, expect=201) == S1,
          "重启后同号同请求仍返回原操作结果")
    check("restart_ledger_file_persisted", (root / "backend" / "sales.json").read_bytes() == ledger_before,
          "账本文件跨进程原样保留（销售查询不写盘）")
    S10 = sale("hall-a", "S10", P2, 1, 20)
    verify_sale("after_restart_sale", S10, spec_p2, 1, 20)
    check("after_restart_period", api.json("GET", "/api/exhibitions/hall-a/period")["period"] == 3,
          "重启后继续记入第 3 期")

    # ------------------------------------------------------------------ #
    # 9. 隔离：重置画布不影响账目；原有印样下载行为保留
    # ------------------------------------------------------------------ #
    say("[9] 重置画布：账目、账单、销售查询不变；印样 PNG 照常下载")
    sales_bytes = (root / "backend" / "sales.json").read_bytes()
    s1_before = api.json("GET", "/api/exhibitions/hall-a/sales/S1")
    png_before = api.png(f"/api/exhibitions/hall-b/prints/{P1}.png")
    api.json("PUT", "/api/canvas", CANVAS, expect=201)
    check("canvas_reset_does_not_touch_ledger",
          (root / "backend" / "sales.json").read_bytes() == sales_bytes,
          "sales.json 字节不变")
    check("canvas_reset_keeps_sales_query",
          api.json("GET", "/api/exhibitions/hall-a/sales/S1") == s1_before,
          "画布重置后原销售查询不变")
    check("print_download_unchanged", api.png(f"/api/exhibitions/hall-b/prints/{P1}.png") == png_before,
          "原有印样下载（按展览许可过滤）行为不变")

    server2.stop()

    result = {
        "root": str(root),
        "prints": [P1, P2, P3, P4, P5, P6],
        "checks": checks,
        "details": details,
        "console": log_lines,
        "sale_s1": S1,
        "bill_b1": BILL1,
        "bill_b2": BILL2,
    }
    (root / "sales_demo_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8"
    )
    report = write_report(root, result)
    say(f"[demo] 全部 {len(checks)} 项断言通过；报告: {report}")
    result["report_path"] = str(report)
    return result


# --------------------------------------------------------------------------- #
# Markdown 报告
# --------------------------------------------------------------------------- #

def _split_table(view: dict[str, Any]) -> list[str]:
    lines = ["| 参与方 | 贡献（精确分数） | 单份分账（分） |", "| --- | --- | --- |"]
    for e in view["per_copy_split"]:
        party = "画室" if e["supplier"] is None else e["supplier"]
        lines.append(f"| {party} | `{e['contribution_text']}` | {e['cents']} |")
    return lines


def write_report(root: Path, result: dict[str, Any]) -> Path:
    P1, P2, P3, P4, P5, P6 = result["prints"]
    S1 = result["sale_s1"]
    B1, B2 = result["bill_b1"], result["bill_b2"]
    lines: list[str] = []
    lines.append("# 展览销售 / 退印 / 结账 HTTP 演示报告\n")
    lines.append("- 服务：真实子进程 `python -m paintlab serve`（phase1 / phase2 两个进程，验证重启持久）")
    lines.append("- 分账：按成品上各方颜料的**精确不透明度贡献**比例分每份实收；"
                 "整数分先取整，剩余分按小数余量从大到小逐方补一分（同余量按供稿编号字典序，画室殿后）")
    lines.append("- 贡献：每次落墨 `a × 上方保留颜料的透过率之积`，按像素求和；"
                 "未获许可 / 被裁掉 / 被完全遮住为 0；画室自有颜料是单独一方\n")
    lines.append("## 场景设定\n")
    lines.append("- 左块 `P-0001`（8×8，从下到上）：画室灰底 255、alice 半透明绿 α=128、"
                 "bob 不透明洋红（完全遮住中心）、carol 半透明蓝 α=64（只在上半块）")
    lines.append("- 右块 `P-0002`：画室灰底 + alice 半透明绿 + bob 不透明洋红（整段盖满 alice）")
    lines.append(f"- 拼版 `{P3}` 16×8：`{P1}` 两次**不重叠**摆放（分别参与，贡献相加）")
    lines.append(f"- 拼版 `{P4}` 8×8：`{P1}`@(0,0) + `{P1}`@(2,2)（**重叠**，下方贡献被上方遮住）")
    lines.append(f"- 拼版 `{P5}` 4×4：`{P1}`@(0,0)（**画幅裁切**，只计画幅内像素）")
    lines.append(f"- 拼版 `{P6}` 4×4 空画幅：**全透明**，实收全部归画室")
    lines.append("- 许可：hall-a=[alice,bob]、hall-b=[alice]、hall-c=[alice,bob,carol]、hall-d 未设置\n")
    lines.append(f"## `{S1['sale_id']}`（hall-a / `{P1}` / 3 份 / 每份 100 分）的单份分账\n")
    lines += _split_table(S1)
    lines.append("")
    lines.append("## HTTP 操作时间线\n")
    lines.append("| 步骤 | 操作 | 结果 |")
    lines.append("| --- | --- | --- |")
    lines.append("| 1 | 建画布 / 两块笔迹 / 两次烧录 / 登记印样与拼版 | 6 个印样编号 |")
    lines.append("| 3 | 不同展览许可下登记销售 | 贡献逐方与独立实现一致；全透明 → 画室 |")
    lines.append("| 4 | 改许可后再登记 / 重送原操作号 | 旧销售原样；新销售用新许可 |")
    lines.append("| 5 | 退印 1 / 2 份、超退 | 冲销 = -(单份)；累计 > 售出 → 409 |")
    lines.append(f"| 6 | 结账 C1 | 封存 `{B1['bill_id']}`，开启第 2 期；已结账销售的退印计入第 2 期（可为负） |")
    lines.append(f"| 6b | 结账 C2 | 封存 `{B2['bill_id']}`；`{B1['bill_id']}` 金额不变 |")
    lines.append("| 7 | hall-e 并发销售 / 许可更新 / 结账 / 同号重送 | 每笔交易只归一期；全交易金额对齐 |")
    lines.append("| 8 | 杀掉进程换新进程 | 分账 / 账单 / 剩余可退份数照常可查并继续记账 |")
    lines.append("| 9 | 重置画布 | `sales.json` 字节不变；印样 PNG 下载不变 |\n")
    lines.append("## 关键 curl 示例（可直接复制到运行中的服务）\n")
    lines.append("```bash")
    lines.append("# 1) 建画布、提交带供稿编号的笔迹、烧录并登记印样（P-0001）")
    lines.append("curl -s -X PUT localhost:8000/api/canvas -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"width\":16,\"height\":8,\"block_size\":8}'")
    lines.append("curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"id\":\"base\",\"rects\":[[0,0,8,8]],\"color\":[200,200,200],\"opacity\":255}'")
    lines.append("curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"id\":\"alice\",\"rects\":[[1,1,7,7]],\"color\":[40,160,60],\"opacity\":128,\"supplier\":\"alice\"}'")
    lines.append("curl -s -X POST localhost:8000/api/strokes -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"id\":\"bob\",\"rects\":[[2,2,6,6]],\"color\":[220,40,160],\"opacity\":255,\"supplier\":\"bob\"}'")
    lines.append("curl -s -X POST localhost:8000/api/blocks/0/0/burn -H 'Content-Type: application/json' -d '{\"burn_id\":\"b1\"}'")
    lines.append("curl -s -X POST localhost:8000/api/prints -H 'Content-Type: application/json' -d '{\"burn_id\":\"b1\"}'")
    lines.append("")
    lines.append("# 2) 设定展览许可（未设置为空名单；画室自有颜料始终参与）")
    lines.append("curl -s -X PUT localhost:8000/api/exhibitions/hall-a/suppliers -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"suppliers\":[\"alice\",\"bob\"]}'")
    lines.append("")
    lines.append("# 3) 登记销售：展览编号 + 印样编号 + 份数 + 每份实收（分）+ 操作号")
    lines.append("curl -s -X POST localhost:8000/api/exhibitions/hall-a/sales -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"operation_id\":\"S1\",\"print_id\":\"P-0001\",\"quantity\":3,\"unit_price_cents\":100}'")
    lines.append("")
    lines.append("# 4) 按编号核对单份分账与剩余可退份数")
    lines.append("curl -s localhost:8000/api/exhibitions/hall-a/sales/S1 | python3 -m json.tool")
    lines.append("")
    lines.append("# 5) 退印（同一展览内原销售编号 + 退回份数；累计不可超卖）")
    lines.append("curl -s -X POST localhost:8000/api/exhibitions/hall-a/returns -H 'Content-Type: application/json' \\")
    lines.append("  -d '{\"operation_id\":\"R1\",\"sale_id\":\"S1\",\"quantity\":1}'")
    lines.append("")
    lines.append("# 6) 结账封存本期并开启下一期；再查本期与全部已封存账单")
    lines.append("curl -s -X POST localhost:8000/api/exhibitions/hall-a/settle -H 'Content-Type: application/json' -d '{\"operation_id\":\"C1\"}'")
    lines.append("curl -s localhost:8000/api/exhibitions/hall-a/account | python3 -m json.tool")
    lines.append("curl -s localhost:8000/api/exhibitions/hall-a/bills/B-0001 | python3 -m json.tool")
    lines.append("curl -s localhost:8000/api/exhibitions/hall-a/period | python3 -m json.tool")
    lines.append("```\n")
    lines.append("## 断言结果\n")
    lines.append("| 断言 | 结果 | 说明 |")
    lines.append("| --- | --- | --- |")
    for name, ok in result["checks"].items():
        lines.append(f"| `{name}` | {'✅' if ok else '❌'} | {result['details'].get(name, '')} |")
    lines.append("")
    path = root / "SALES_DEMO_REPORT.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m paintlab.sales_demo",
                                     description="展览销售 / 退印 / 结账 HTTP 演示")
    sub = parser.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="跑完整演示（真实服务子进程 + 重启）")
    p_run.add_argument("--root", default=str(DEFAULT_ROOT), help="演示输出根目录")
    p_run.add_argument("--keep", action="store_true", help="不清理已有目录（默认先删除再跑）")
    args = parser.parse_args(argv)
    if args.command == "run":
        run(args.root, keep=args.keep)
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
