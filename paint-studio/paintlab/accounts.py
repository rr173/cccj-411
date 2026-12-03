"""展览销售账：销售 / 退印 / 分期结账，独立文件持久化。

与印样库的关系：

* 登记销售时记录**该展览这一刻**的获准供稿名单（快照），并在该名单下
  计算印样成品上每位供稿者的**精确不透明度贡献**；之后许可再变，已登记
  销售的分账不变。
* 贡献定义沿用经典 source-over：某次落墨的贡献 = 该次落墨不透明度 ×
  其**上方保留颜料**的透过率（保留下来的各层 ``(1-a)`` 之积）。画室自有
  颜料（``supplier=None``）是单独一方。未获许可、被画幅裁掉、被上方不
  透明颜料完全遮住的落墨贡献为 0。
* 每份实收金额按精确贡献比例分账：先给整数分，剩余分按小数余量从大到小
  逐方补一分；余量相同按供稿编号字典序，画室排在全部供稿方之后。
  贡献总和为 0（全透明印样）时整份归画室。多份销售 = 单份分账 × 份数。
* 退印按原销售的单份分账 × 退回份数冲销，累计不得超过原销售份数；退回
  计入**登记退印时**当前这一期（即使原销售已在更早的已封存账单里），
  因此某方本期净额可以为负，原账单金额保持不变。
* 每期结账封存本期全部销售 / 退印交易与各方净额，生成不可变账单，然后
  开启下一期。交易只会归入一期。
* 每个展览有独立的操作号命名空间：销售、退印、结账共用一个
  ``operation_id`` 集合。同号同请求重送返回**原操作结果**（原样 JSON，
  即使已结账或许可已变化）；同号不同请求直接拒绝。

持久化：``<state_dir>/accounts.json`` 原子落盘，与 ``state.json`` /
``prints.json`` 分离；重置画布不触碰账目，重启后照常查询与继续记账。
"""

from __future__ import annotations

import json
import os
import threading
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable

from .station import _now_iso

STUDIO: None = None


class AccountingError(RuntimeError):
    """账务错误基类。"""


class SaleNotFoundError(AccountingError):
    """展览内不存在该销售编号。"""


class ReturnNotFoundError(AccountingError):
    """展览内不存在该退印编号。"""


class BillNotFoundError(AccountingError):
    """展览内不存在该账单编号。"""


class OperationConflictError(AccountingError):
    """同一展览内操作号已用于另一个不同请求。"""


class OverReturnError(AccountingError):
    """累计退回份数超过原销售份数。"""


# --------------------------------------------------------------------------- #
# 校验 / 分数工具
# --------------------------------------------------------------------------- #

def require_positive_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是正整数，得到 {value!r}")
    if value <= 0:
        raise ValueError(f"{name} 必须 >= 1，得到 {value}")
    return value


def require_operation_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("operation_id 必须是非空字符串")
    return value.strip()


def require_print_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("print_id 必须是非空字符串")
    return value.strip()


def fraction_to_json(value: Fraction) -> list[int]:
    return [value.numerator, value.denominator]


def fraction_from_json(data: Iterable[int]) -> Fraction:
    data = list(data)
    return Fraction(int(data[0]), int(data[1]))


def fraction_text(value: Fraction) -> str:
    """精确分数字符串（``"n/d"``），供对账阅读与再计算。"""
    return f"{value.numerator}/{value.denominator}"


def _party_key(supplier: str | None) -> tuple[int, str]:
    """规范排序：供稿编号字典序，画室（None）排在全部供稿方之后。"""
    return (1 if supplier is None else 0, "" if supplier is None else supplier)


def _party_entry(supplier: str | None) -> dict[str, Any]:
    return {"supplier": supplier, "studio": supplier is None}


# --------------------------------------------------------------------------- #
# 分账（纯函数，便于独立核对）
# --------------------------------------------------------------------------- #

def split_cents(
    unit_price_cents: int,
    contributions: dict[str | None, Fraction],
) -> list[dict[str, Any]]:
    """把一份实收金额按精确贡献比例分给各方。

    ``contributions`` 是 ``{supplier_or_None: 精确贡献}``；贡献非正的参与方
    不参与分成。若贡献总和为 0（全透明印样），整份归画室。

    舍入：整数分先向下取整，剩余分按小数余量从大到小逐方补一分；余量
    相同按供稿编号字典序，画室排在供稿方之后。返回各分之和恰为
    ``unit_price_cents``。
    """
    if isinstance(unit_price_cents, bool) or not isinstance(unit_price_cents, int):
        raise ValueError("unit_price_cents 必须是正整数")
    if unit_price_cents <= 0:
        raise ValueError("unit_price_cents 必须 >= 1")

    positive = {k: Fraction(v) for k, v in contributions.items() if v > 0}
    if not positive:
        return [
            {
                **_party_entry(STUDIO),
                "contribution": [0, 1],
                "contribution_text": "0/1",
                "cents": unit_price_cents,
            }
        ]

    total = sum(positive.values(), Fraction(0))
    exact = {k: Fraction(unit_price_cents) * v / total for k, v in positive.items()}
    floors = {k: v.numerator // v.denominator for k, v in exact.items()}
    remainders = {k: exact[k] - floors[k] for k in exact}
    remaining = unit_price_cents - sum(floors.values())
    allocation_order = sorted(
        positive,
        key=lambda k: (-remainders[k], *_party_key(k)),
    )
    cents = dict(floors)
    for party in allocation_order[:remaining]:
        cents[party] += 1

    if sum(cents.values()) != unit_price_cents:  # 防御性自检
        raise AssertionError("分账金额未对齐")

    out: list[dict[str, Any]] = []
    for party in sorted(positive, key=_party_key):
        out.append(
            {
                **_party_entry(party),
                "contribution": fraction_to_json(positive[party]),
                "contribution_text": fraction_text(positive[party]),
                "cents": cents[party],
            }
        )
    return out


def scale_split(split: list[dict[str, Any]], multiplier: int) -> list[dict[str, Any]]:
    """把单份分账按份数放大（或退印时取负），保留贡献与参与方结构。"""
    out: list[dict[str, Any]] = []
    for entry in split:
        out.append(
            {
                "supplier": entry["supplier"],
                "studio": entry.get("studio", entry["supplier"] is None),
                "contribution": list(entry["contribution"]),
                "contribution_text": entry.get(
                    "contribution_text",
                    fraction_text(fraction_from_json(entry["contribution"])),
                ),
                "cents": int(entry["cents"]) * multiplier,
            }
        )
    return out


def aggregate_parties(transactions: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """汇总一组交易 ``split`` 的各方金额（可有负数），按规范顺序输出。"""
    totals: dict[str | None, int] = {}
    for txn in transactions:
        for entry in txn.get("split", []):
            supplier = entry.get("supplier")
            totals[supplier] = totals.get(supplier, 0) + int(entry["cents"])
    return [
        {
            "supplier": supplier,
            "studio": supplier is None,
            "cents": totals[supplier],
        }
        for supplier in sorted(totals, key=_party_key)
    ]


def _transaction_totals(transactions: Iterable[dict[str, Any]]) -> tuple[int, int, int]:
    sale_cents = sum(int(t["amount_cents"]) for t in transactions if t["type"] == "sale")
    return_cents = sum(int(t["amount_cents"]) for t in transactions if t["type"] == "return")
    return sale_cents, return_cents, sale_cents + return_cents


# --------------------------------------------------------------------------- #
# 账本
# --------------------------------------------------------------------------- #

class AccountingLedger:
    """按展览隔离的销售 / 退印 / 分期账单，独立文件原子持久化。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._state: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            self._load()

    # ------------------------------------------------------------------ #
    # 持久化
    # ------------------------------------------------------------------ #

    def _load(self) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        for ex, state in data.get("exhibitions", {}).items():
            state.setdefault("period", 1)
            state.setdefault("opened_at", None)
            state.setdefault("transactions", [])
            state.setdefault("sales", {})
            state.setdefault("returns", {})
            state.setdefault("operations", {})
            state.setdefault("bills", [])
            state.setdefault("next_bill_number", 1)
            self._state[str(ex)] = state

    def save(self) -> None:
        with self._lock:
            payload = {
                "version": 1,
                "exhibitions": self._state,
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.parent / f".{self.path.name}.{os.getpid()}.tmp"
            text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
            try:
                fd = os.open(str(self.path.parent), os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass

    # ------------------------------------------------------------------ #
    # 展览状态 / 操作号
    # ------------------------------------------------------------------ #

    @staticmethod
    def check_exhibition(exhibition: str) -> str:
        if not isinstance(exhibition, str) or not exhibition.strip():
            raise ValueError("展览编号必须是非空字符串")
        exhibition = exhibition.strip()
        if "/" in exhibition:
            raise ValueError("展览编号不能包含 '/'")
        return exhibition

    def _state_for(self, exhibition: str) -> dict[str, Any]:
        ex = self.check_exhibition(exhibition)
        state = self._state.get(ex)
        if state is None:
            state = {
                "period": 1,
                "opened_at": None,
                "transactions": [],
                "sales": {},
                "returns": {},
                "operations": {},
                "bills": [],
                "next_bill_number": 1,
            }
            self._state[ex] = state
        return state

    def _now_for_period(self, state: dict[str, Any], now: str) -> None:
        if state["opened_at"] is None:
            state["opened_at"] = now

    def check_operation(
        self,
        exhibition: str,
        operation_id: str,
        kind: str,
        fingerprint: str,
    ) -> dict[str, Any] | None:
        """幂等前置检查。

        返回已有操作的原始结果（同号同请求）；不同请求抛
        :class:`OperationConflictError`；全新操作返回 ``None``。
        """
        with self._lock:
            state = self._state_for(exhibition)
            existing = state["operations"].get(operation_id)
            if existing is None:
                return None
            if existing.get("kind") != kind or existing.get("fingerprint") != fingerprint:
                raise OperationConflictError(
                    f"展览 {exhibition} 内操作号 {operation_id} 已用于另一个请求"
                    f"（kind={existing.get('kind')}）"
                )
            return dict(existing["result"])

    @staticmethod
    def fingerprint(kind: str, payload: dict[str, Any]) -> str:
        return json.dumps(
            {"kind": kind, "payload": payload},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def _store_operation(
        self,
        state: dict[str, Any],
        operation_id: str,
        kind: str,
        fingerprint: str,
        result: dict[str, Any],
        now: str,
    ) -> None:
        state["operations"][operation_id] = {
            "kind": kind,
            "fingerprint": fingerprint,
            "result": result,
            "at": now,
        }

    # ------------------------------------------------------------------ #
    # 销售
    # ------------------------------------------------------------------ #

    def record_sale(
        self,
        exhibition: str,
        operation_id: str,
        fingerprint: str,
        *,
        print_id: str,
        quantity: int,
        unit_price_cents: int,
        license_suppliers: list[str],
        contributions: dict[str | None, Fraction],
    ) -> dict[str, Any]:
        """登记一笔销售并返回操作结果（调用方已完成幂等前置检查）。"""
        ex = self.check_exhibition(exhibition)
        with self._lock:
            state = self._state_for(ex)
            now = _now_iso()
            self._now_for_period(state, now)
            split = split_cents(unit_price_cents, contributions)
            contribution_view = [
                {
                    "supplier": e["supplier"],
                    "studio": e["studio"],
                    "contribution": list(e["contribution"]),
                    "contribution_text": e["contribution_text"],
                }
                for e in split
            ]
            per_copy = [
                {
                    "supplier": e["supplier"],
                    "studio": e["studio"],
                    "contribution": list(e["contribution"]),
                    "contribution_text": e["contribution_text"],
                    "cents": e["cents"],
                }
                for e in split
            ]
            total_split = scale_split(per_copy, quantity)
            total_cents = unit_price_cents * quantity
            sale = {
                "sale_id": operation_id,
                "exhibition": ex,
                "print_id": print_id,
                "quantity": quantity,
                "unit_price_cents": unit_price_cents,
                "total_cents": total_cents,
                "license_suppliers": list(license_suppliers),
                "contributions": contribution_view,
                "per_copy_split": per_copy,
                "total_split": total_split,
                "period": state["period"],
                "created_at": now,
                "returned_quantity": 0,
            }
            state["sales"][operation_id] = sale

            txn = {
                "type": "sale",
                "operation_id": operation_id,
                "sale_id": operation_id,
                "print_id": print_id,
                "quantity": quantity,
                "unit_price_cents": unit_price_cents,
                "amount_cents": total_cents,
                "split": total_split,
                "at": now,
            }
            state["transactions"].append(txn)

            result = self._sale_view(sale)
            self._store_operation(state, operation_id, "sale", fingerprint, result, now)
            self.save()
            return result

    def sale(self, exhibition: str, sale_id: str) -> dict[str, Any]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            sale = self._state_for(ex)["sales"].get(sale_id)
            if sale is None:
                raise SaleNotFoundError(f"展览 {ex} 中不存在销售编号: {sale_id}")
            return self._sale_view(sale)

    def list_sales(self, exhibition: str) -> list[dict[str, Any]]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            return [self._sale_view(s) for s in self._state_for(ex)["sales"].values()]

    @staticmethod
    def _sale_view(sale: dict[str, Any]) -> dict[str, Any]:
        view = json.loads(json.dumps(sale, ensure_ascii=False))
        view["remaining_returnable"] = int(sale["quantity"]) - int(sale["returned_quantity"])
        return view

    # ------------------------------------------------------------------ #
    # 退印
    # ------------------------------------------------------------------ #

    def record_return(
        self,
        exhibition: str,
        operation_id: str,
        fingerprint: str,
        *,
        sale_id: str,
        quantity: int,
    ) -> dict[str, Any]:
        """按原销售单份分账冲销退回份数，计入当前这一期。"""
        ex = self.check_exhibition(exhibition)
        with self._lock:
            state = self._state_for(ex)
            sale = state["sales"].get(sale_id)
            if sale is None:
                raise SaleNotFoundError(f"展览 {ex} 中不存在销售编号: {sale_id}")
            returned = int(sale["returned_quantity"])
            remaining = int(sale["quantity"]) - returned
            if quantity > remaining:
                raise OverReturnError(
                    f"退印份数 {quantity} 超过可退份数 {remaining}"
                    f"（销售 {sale_id} 共 {sale['quantity']} 份，已退 {returned}）"
                )
            now = _now_iso()
            self._now_for_period(state, now)
            reversed_split = scale_split(sale["per_copy_split"], -quantity)
            amount = -int(sale["unit_price_cents"]) * quantity
            sale["returned_quantity"] = returned + quantity
            ret = {
                "return_id": operation_id,
                "exhibition": ex,
                "sale_id": sale_id,
                "quantity": quantity,
                "unit_price_cents": int(sale["unit_price_cents"]),
                "amount_cents": amount,
                "reversed_split": reversed_split,
                "period": state["period"],
                "created_at": now,
            }
            state["returns"][operation_id] = ret
            txn = {
                "type": "return",
                "operation_id": operation_id,
                "return_id": operation_id,
                "sale_id": sale_id,
                "quantity": quantity,
                "unit_price_cents": int(sale["unit_price_cents"]),
                "amount_cents": amount,
                "split": reversed_split,
                "at": now,
            }
            state["transactions"].append(txn)

            result = json.loads(json.dumps(ret, ensure_ascii=False))
            result["remaining_returnable"] = int(sale["quantity"]) - int(sale["returned_quantity"])
            self._store_operation(state, operation_id, "return", fingerprint, result, now)
            self.save()
            return result

    def return_(self, exhibition: str, return_id: str) -> dict[str, Any]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            ret = self._state_for(ex)["returns"].get(return_id)
            if ret is None:
                raise ReturnNotFoundError(f"展览 {ex} 中不存在退印编号: {return_id}")
            return json.loads(json.dumps(ret, ensure_ascii=False))

    def list_returns(self, exhibition: str) -> list[dict[str, Any]]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            return [
                json.loads(json.dumps(r, ensure_ascii=False))
                for r in self._state_for(ex)["returns"].values()
            ]

    # ------------------------------------------------------------------ #
    # 结账
    # ------------------------------------------------------------------ #

    def record_settlement(
        self,
        exhibition: str,
        operation_id: str,
        fingerprint: str,
    ) -> dict[str, Any]:
        """封存本期全部交易与各方净额，开启下一期。"""
        ex = self.check_exhibition(exhibition)
        with self._lock:
            state = self._state_for(ex)
            now = _now_iso()
            period = int(state["period"])
            opened_at = state["opened_at"]
            transactions = json.loads(json.dumps(state["transactions"], ensure_ascii=False))
            parties = aggregate_parties(transactions)
            sale_cents, return_cents, net_cents = _transaction_totals(transactions)
            bill_number = int(state["next_bill_number"])
            bill = {
                "bill_id": f"B-{bill_number:04d}",
                "operation_id": operation_id,
                "exhibition": ex,
                "period": period,
                "opened_at": opened_at,
                "sealed_at": now,
                "transactions": transactions,
                "parties": parties,
                "sale_cents": sale_cents,
                "return_cents": return_cents,
                "net_cents": net_cents,
            }
            state["bills"].append(bill)
            state["next_bill_number"] = bill_number + 1
            state["period"] = period + 1
            state["opened_at"] = now
            state["transactions"] = []

            result = self._bill_view(bill)
            self._store_operation(state, operation_id, "settlement", fingerprint, result, now)
            self.save()
            return result

    @staticmethod
    def _bill_view(bill: dict[str, Any]) -> dict[str, Any]:
        return json.loads(json.dumps(bill, ensure_ascii=False))

    def bill(self, exhibition: str, bill_id: str) -> dict[str, Any]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            for bill in self._state_for(ex)["bills"]:
                if bill["bill_id"] == bill_id:
                    return self._bill_view(bill)
            raise BillNotFoundError(f"展览 {ex} 中不存在账单编号: {bill_id}")

    def list_bills(self, exhibition: str) -> list[dict[str, Any]]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            return [self._bill_view(b) for b in self._state_for(ex)["bills"]]

    # ------------------------------------------------------------------ #
    # 本期 / 总账视图
    # ------------------------------------------------------------------ #

    def current_period(self, exhibition: str) -> dict[str, Any]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            state = self._state_for(ex)
            transactions = json.loads(json.dumps(state["transactions"], ensure_ascii=False))
            sale_cents, return_cents, net_cents = _transaction_totals(transactions)
            return {
                "exhibition": ex,
                "period": int(state["period"]),
                "opened_at": state["opened_at"],
                "transactions": transactions,
                "parties": aggregate_parties(transactions),
                "sale_cents": sale_cents,
                "return_cents": return_cents,
                "net_cents": net_cents,
            }

    def account_view(self, exhibition: str) -> dict[str, Any]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            state = self._state_for(ex)
            return {
                "exhibition": ex,
                "current_period": self.current_period(ex),
                "sealed_bills": [
                    self._bill_view(b) for b in state["bills"]
                ],
            }

    def operation(self, exhibition: str, operation_id: str) -> dict[str, Any]:
        ex = self.check_exhibition(exhibition)
        with self._lock:
            op = self._state_for(ex)["operations"].get(operation_id)
            if op is None:
                raise AccountingError(f"展览 {ex} 中不存在操作号: {operation_id}")
            return {
                "operation_id": operation_id,
                "kind": op["kind"],
                "at": op["at"],
                "result": json.loads(json.dumps(op["result"], ensure_ascii=False)),
            }


__all__ = [
    "AccountingError",
    "AccountingLedger",
    "BillNotFoundError",
    "OperationConflictError",
    "OverReturnError",
    "ReturnNotFoundError",
    "SaleNotFoundError",
    "aggregate_parties",
    "scale_split",
    "split_cents",
]
