"""PaintLab 后端门面：把文档、合成器、烧录台与持久化编排成一致的业务状态。

关键语义在本模块集中保证：

1. **精确合成**：所有块图像都是预乘有理数 :class:`RationalImage`，舍入只发生在导出。
2. **烧录屏障与顺序**：每次烧录在发起时刻对块图像做不可变快照（候选图 +
   参与笔迹集合）。待定期间新录入的笔迹 ``seq`` 严格大于烧录请求时钟，
   查询层把它们标记为 ``appended_after_pending``，在任何未来结果的顺序中
   都位于待定烧录之后，绝不会被当成已烧入。
3. **回执收敛**：烧录调用结果有三种——回执直达（立即确认）、回包丢失
   （保持 ``pending``，等待重启 / 恢复时用 burn_id 向烧录台对账）、
   设备失败直达（``failed``，原笔迹全部保留可编辑）。
4. **成功后的块语义**：确认后以烧录台真实记录图像为该块新底图，参与笔迹
   对**该块**标记 consumed，不再作用于该块；同一笔迹横跨的其它块不受影响。
5. **失败语义**：``failed`` 不安装任何底图、不冻结任何笔迹，文档 z 序与
   后来追加的笔迹原样保留（红仍在蓝之下，仍可隐藏 / 重排）。
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .accounts import (
    AccountingLedger,
    BillNotFoundError,
    OperationConflictError,
    OverReturnError,
    ReturnNotFoundError,
    SaleNotFoundError,
    require_operation_id,
    require_positive_int,
    require_print_id,
)
from .composite import capture_block_candidate, render_resolved_block
from .geometry import block_key
from .image import RationalImage, encode_png
from .model import CanvasDocument
from .proofs import (
    Proof,
    ProofBlock,
    ProofConflictError,
    ProofLayer,
    ProofNotFoundError,
    ProofStateError,
    plan_proof_merge,
)
from .prints import (
    BurnNotConfirmedError,
    Print,
    PrintLayer,
    PrintLibrary,
)
from .station import (
    BurnDeviceError,
    BurnRequest,
    BurnStation,
    PacketLost,
    StationRecord,
    _now_iso,
)


class PaintBackendError(RuntimeError):
    pass


class BurnInProgressError(PaintBackendError):
    """同一块已有尚未收敛的待定烧录（不同块互不阻塞）。"""


class BurnReconcileError(PaintBackendError):
    """重启对账时后端快照与烧录台真实记录不一致。"""


@dataclass
class BurnState:
    burn_id: str
    bx: int
    by: int
    key: str
    requested_seq: int
    status: str  # pending | confirmed | failed
    candidate: RationalImage
    included: list[str]
    created_at: str
    updated_at: str
    receipt: dict[str, Any] | None = None
    error: str | None = None
    attempts: int = 0
    transport_note: str | None = None
    #: 烧录发起时刻每层的块内实际状态快照
    #: ``[{"stroke_id","opacity","supplier"}]``，顺序即烧录时底→顶叠放顺序。
    layer_snapshots: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "burn_id": self.burn_id,
            "bx": self.bx,
            "by": self.by,
            "key": self.key,
            "requested_seq": self.requested_seq,
            "status": self.status,
            "candidate": self.candidate.to_payload(),
            "included": list(self.included),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "receipt": self.receipt,
            "error": self.error,
            "attempts": self.attempts,
            "transport_note": self.transport_note,
            "layer_snapshots": [dict(s) for s in self.layer_snapshots],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BurnState":
        return cls(
            burn_id=str(data["burn_id"]),
            bx=int(data["bx"]),
            by=int(data["by"]),
            key=str(data["key"]),
            requested_seq=int(data.get("requested_seq", -1)),
            status=str(data["status"]),
            candidate=RationalImage.from_payload(data["candidate"]),
            included=[str(x) for x in data.get("included", [])],
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            receipt=data.get("receipt"),
            error=data.get("error"),
            attempts=int(data.get("attempts", 0)),
            transport_note=data.get("transport_note"),
            layer_snapshots=[dict(s) for s in data.get("layer_snapshots", [])],
        )

    def to_request(self) -> BurnRequest:
        return BurnRequest(
            burn_id=self.burn_id,
            block_key=self.key,
            bx=self.bx,
            by=self.by,
            image=self.candidate,
            included=list(self.included),
            requested_at=self.created_at,
        )


@dataclass
class BurnAttemptResult:
    burn_id: str
    outcome: str  # confirmed_delivered | response_lost | failed_delivered
    status: str
    note: str | None = None
    receipt: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "burn_id": self.burn_id,
            "outcome": self.outcome,
            "status": self.status,
            "note": self.note,
            "receipt": self.receipt,
        }


@dataclass
class RecoveryItem:
    burn_id: str
    key: str
    outcome: str = ""  # confirmed_from_station | confirmed_after_retry | failed_terminal | still_pending
    receipt: dict[str, Any] | None = None
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "burn_id": self.burn_id,
            "block_key": self.key,
            "outcome": self.outcome,
            "receipt": self.receipt,
            "error": self.error,
            "notes": self.notes,
        }


class PaintBackend:
    """线程安全的后端门面；状态目录保存文档与全部烧录状态。"""

    def __init__(self, state_dir: str | Path, doc: CanvasDocument | None = None):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / "state.json"
        self.doc = doc or CanvasDocument(16, 8, 8)
        self.burns: dict[str, BurnState] = {}
        #: 区域校样（proof_id -> Proof），随 state.json 原子持久化。
        self.proofs: dict[str, Proof] = {}
        self._proof_number = 0
        self.station: BurnStation | None = None
        self._lock = threading.RLock()
        # 印样库：独立文件持久化，与 state.json / 烧录台磁盘互不影响；
        # init_canvas 重置画布时也不会触碰它。
        self.prints = PrintLibrary(self.state_dir / "prints.json")
        # 展览销售账：再一个独立文件（sales.json），同样不随画布重置改变。
        self.accounts = AccountingLedger(self.state_dir / "sales.json")

    # ------------------------------------------------------------------ #
    # 生命周期 / 持久化
    # ------------------------------------------------------------------ #

    @classmethod
    def create(cls, state_dir: str | Path, width: int, height: int, block_size: int = 8) -> "PaintBackend":
        backend = cls(state_dir, CanvasDocument(width, height, block_size))
        backend.save()
        return backend

    @classmethod
    def load(cls, state_dir: str | Path) -> "PaintBackend":
        path = Path(state_dir) / "state.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        backend = cls(state_dir)
        backend.doc = CanvasDocument.from_dict(data["doc"])
        backend.burns = {b["burn_id"]: BurnState.from_dict(b) for b in data.get("burns", [])}
        backend.proofs = {p["proof_id"]: Proof.from_dict(p) for p in data.get("proofs", [])}
        backend._proof_number = max(
            (int(p.proof_id.split("-", 1)[1]) for p in backend.proofs.values()
             if p.proof_id.startswith("PR-") and p.proof_id.split("-", 1)[1].isdigit()),
            default=0,
        )
        return backend

    def attach_station(self, station: BurnStation) -> "PaintBackend":
        self.station = station
        return self

    def save(self) -> None:
        """原子快照落盘（tmp + fsync + replace），每次变更后调用。"""
        payload = {
            "version": 1,
            "doc": self.doc.to_dict(),
            "burns": [b.to_dict() for b in self.burns.values()],
            "proofs": [p.to_dict() for p in self.proofs.values()],
        }
        tmp = self.state_dir / f".{self.state_path.name}.{os.getpid()}.tmp"
        data = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)
        # 目录 fsync，保证 rename  durable。
        try:
            fd = os.open(str(self.state_dir), os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError:
            pass

    # ------------------------------------------------------------------ #
    # 画布 / 笔迹操作（均立即持久化）
    # ------------------------------------------------------------------ #

    def init_canvas(self, width: int, height: int, block_size: int = 8) -> CanvasDocument:
        with self._lock:
            self.doc = CanvasDocument(width, height, block_size)
            self.burns = {}
            # 画布重置使原画的全部旧校样失效（记录保留以便查询 / 审计，
            # 但不能再调整或合入）；印样库 prints.json 不受影响。
            now = _now_iso()
            for proof in self.proofs.values():
                if proof.status == "open":
                    proof.status = "invalidated"
                    proof.invalid_reason = "canvas_reset"
                    proof.updated_at = now
            self.save()
            return self.doc

    def add_stroke(
        self,
        rects,
        color,
        opacity: int,
        stroke_id: str | None = None,
        visible: bool = True,
        supplier: str | None = None,
    ):
        with self._lock:
            stroke = self.doc.add_stroke(
                rects, color, opacity, stroke_id=stroke_id, visible=visible, supplier=supplier
            )
            self.save()
            return stroke

    def move_stroke(self, stroke_id: str, target_index: int):
        with self._lock:
            stroke = self.doc.move_stroke(stroke_id, target_index)
            self.save()
            return stroke

    def move_stroke_after(self, stroke_id: str, after_id: str | None):
        with self._lock:
            stroke = self.doc.move_stroke_after(stroke_id, after_id)
            self.save()
            return stroke

    def set_visible(self, stroke_id: str, visible: bool):
        with self._lock:
            stroke = self.doc.set_visible(stroke_id, visible)
            self.save()
            return stroke

    def set_stroke_opacity(self, stroke_id: str, opacity: int):
        """全局修改笔迹不透明度（0–255），并按规则传播到仍可编辑的各块。"""
        with self._lock:
            stroke = self.doc.set_opacity(stroke_id, opacity)
            self.save()
            return stroke

    def hide_stroke(self, stroke_id: str):
        return self.set_visible(stroke_id, False)

    def show_stroke(self, stroke_id: str):
        return self.set_visible(stroke_id, True)

    # ------------------------------------------------------------------ #
    # 烧录状态查询
    # ------------------------------------------------------------------ #

    def pending_burn_for(self, key: str) -> BurnState | None:
        for burn in self.burns.values():
            if burn.key == key and burn.status == "pending":
                return burn
        return None

    def confirmed_base_for(self, key: str) -> BurnState | None:
        """该块最近一次确认的烧录（其候选图即当前物理底图）。"""
        latest: BurnState | None = None
        for burn in self.burns.values():
            if burn.key == key and burn.status == "confirmed":
                latest = burn  # dict 保持发起顺序，后确认的在后面
        return latest

    def list_burns(self) -> list[BurnState]:
        return list(self.burns.values())

    # ------------------------------------------------------------------ #
    # 发起烧录
    # ------------------------------------------------------------------ #

    def request_burn(
        self,
        bx: int,
        by: int,
        burn_id: str | None = None,
        link=None,
    ) -> BurnAttemptResult:
        """对指定块发起一次烧录。

        ``link`` 可以是 :class:`BurnStation` 或 :class:`LossyStationLink`；
        缺省使用 ``self.station``。丢包时烧录保持 ``pending``，由
        :meth:`recover_pending` 在重启 / 对账时收敛。
        """
        with self._lock:
            grid = self.doc.grid
            grid.block_rect(bx, by)  # 校验越界
            key = block_key(bx, by)
            if self.pending_burn_for(key) is not None:
                raise BurnInProgressError(f"块 {key} 已有待定烧录，同一块同时只允许一个")
            if burn_id is None:
                burn_id = f"burn-{len(self.burns) + 1}-{uuid.uuid4().hex[:8]}"
            if burn_id in self.burns:
                raise ValueError(f"burn_id 已存在: {burn_id}")

            base_burn = self.confirmed_base_for(key)
            base_image = base_burn.candidate if base_burn is not None else None
            # 按该块“实际笔迹状态”抓取候选（块级顺序 / 可见性 / 不透明度
            # 可能已被区域校样合入改写），同时保存烧录时刻的图层快照。
            candidate, included, layer_snapshots = capture_block_candidate(
                self.doc, bx, by, base_image
            )
            requested_seq = self.doc.current_seq()

            now = _now_iso()
            burn = BurnState(
                burn_id=burn_id,
                bx=bx,
                by=by,
                key=key,
                requested_seq=requested_seq,
                status="pending",
                candidate=candidate,
                included=included,
                created_at=now,
                updated_at=now,
                attempts=1,
                layer_snapshots=layer_snapshots,
            )
            self.burns[burn_id] = burn
            self.save()  # 先持久化“待定”，保证进程被杀死也能在重启后对账

            channel = link if link is not None else self.station
            if channel is None:
                raise PaintBackendError("未配置烧录台链路（backend.station 为空且未传入 link）")

            try:
                record = channel.submit(burn.to_request())
            except PacketLost as exc:
                # 回包丢失：站端可能已提交（exc.committed=True）也可能设备失败。
                # 无论如何，本地保持 pending，绝不猜测成功或失败。
                burn.transport_note = str(exc)
                burn.updated_at = _now_iso()
                self.save()
                return BurnAttemptResult(
                    burn_id=burn_id,
                    outcome="response_lost",
                    status="pending",
                    note=str(exc),
                )
            except BurnDeviceError as exc:
                burn.status = "failed"
                burn.error = str(exc)
                burn.transport_note = None
                burn.updated_at = _now_iso()
                self.save()
                return BurnAttemptResult(
                    burn_id=burn_id,
                    outcome="failed_delivered",
                    status="failed",
                    note=str(exc),
                )

            self._confirm_locked(burn, record)
            self.save()
            return BurnAttemptResult(
                burn_id=burn_id,
                outcome="confirmed_delivered",
                status="confirmed",
                receipt=burn.receipt,
            )

    def _confirm_locked(self, burn: BurnState, record: StationRecord) -> dict[str, Any]:
        """用烧录台真实记录完成本地确认（调用方持锁）。"""
        if record.burn_id != burn.burn_id:
            raise BurnReconcileError(f"记录 burn_id 不匹配: {record.burn_id} != {burn.burn_id}")
        if record.block_key != burn.key:
            raise BurnReconcileError(f"记录块不匹配: {record.block_key} != {burn.key}")
        if record.image_digest != burn.candidate.digest():
            raise BurnReconcileError(
                f"烧录 {burn.burn_id} 的图像摘要不一致："
                f"本地快照 {burn.candidate.digest()[:12]} vs 台记录 {record.image_digest[:12]}"
            )
        # 以台里的真实记录图像作为物理底图（重启恢复时与本地快照内容一致）。
        burn.candidate = record.image
        burn.status = "confirmed"
        burn.receipt = record.receipt().to_dict()
        burn.error = None
        burn.transport_note = None
        burn.updated_at = _now_iso()
        for sid in burn.included:
            if self.doc.find(sid) is not None:
                self.doc.mark_consumed_in_block(sid, burn.key, burn.burn_id)
        return burn.receipt

    # ------------------------------------------------------------------ #
    # 重启 / 丢包后的对账恢复
    # ------------------------------------------------------------------ #

    def recover_pending(self, link=None, *, query_retries: int = 3) -> list[RecoveryItem]:
        """对所有 ``pending`` 烧录与烧录台磁盘对账。

        * 台里有真实记录 → 上次是“已烧完丢回执”，补出回执并完成冻结；
        * 台里无记录 → 上次未提交成功；用同一 ``burn_id`` 幂等重试一次：
          成功则确认，设备终态失败则置 ``failed``（笔迹全部保留），
          再次丢包则继续保持 pending。
        """
        with self._lock:
            channel = link if link is not None else self.station
            if channel is None:
                raise PaintBackendError("未配置烧录台链路，无法恢复")
            items: list[RecoveryItem] = []
            pending = [b for b in self.burns.values() if b.status == "pending"]
            for burn in pending:
                item = RecoveryItem(burn_id=burn.burn_id, key=burn.key)

                record: StationRecord | None = None
                for _ in range(max(1, query_retries)):
                    try:
                        record = channel.read_record(burn.burn_id)
                        break
                    except PacketLost as exc:
                        item.notes.append(f"查询回包丢失后重试: {exc}")
                        continue
                else:
                    item.outcome = "still_pending"
                    item.error = "查询烧录台记录持续丢包"
                    items.append(item)
                    continue

                if record is not None:
                    receipt = self._confirm_locked(burn, record)
                    self.save()
                    item.outcome = "confirmed_from_station"
                    item.receipt = receipt
                    items.append(item)
                    continue

                # 台里没有记录：用同一 burn_id 重试（台端幂等，不会写第二条记录）。
                burn.attempts += 1
                try:
                    recovered = channel.submit(burn.to_request())
                except BurnDeviceError as exc:
                    burn.status = "failed"
                    burn.error = str(exc)
                    burn.updated_at = _now_iso()
                    self.save()
                    item.outcome = "failed_terminal"
                    item.error = str(exc)
                except PacketLost as exc:
                    burn.transport_note = str(exc)
                    burn.updated_at = _now_iso()
                    self.save()
                    item.outcome = "still_pending"
                    item.error = str(exc)
                else:
                    receipt = self._confirm_locked(burn, recovered)
                    self.save()
                    item.outcome = "confirmed_after_retry"
                    item.receipt = receipt
                items.append(item)
            return items

    # ------------------------------------------------------------------ #
    # 查询视图
    # ------------------------------------------------------------------ #

    def block_image(self, bx: int, by: int, which: str = "live") -> RationalImage:
        """渲染块图像。``which``: ``live`` 当前显示 / ``confirmed`` 上次确认底图 /
        ``pending_candidate`` 待定烧录快照。"""
        with self._lock:
            grid = self.doc.grid
            brect = grid.block_rect(bx, by)
            key = block_key(bx, by)
            if which == "confirmed":
                base = self.confirmed_base_for(key)
                return base.candidate.clone() if base is not None else RationalImage.transparent(brect.width, brect.height)
            if which == "pending_candidate":
                pending = self.pending_burn_for(key)
                if pending is None:
                    raise PaintBackendError(f"块 {key} 没有待定烧录")
                return pending.candidate.clone()
            base_burn = self.confirmed_base_for(key)
            base = base_burn.candidate if base_burn is not None else None
            # 按各块实际的笔迹状态（可能含校样合入的块级顺序 / 属性）渲染。
            layers = self.doc.resolved_layers(bx, by)
            return render_resolved_block(grid, bx, by, layers, base=base)

    def block_view(self, bx: int, by: int, *, rational: bool = False) -> dict[str, Any]:
        with self._lock:
            grid = self.doc.grid
            brect = grid.block_rect(bx, by)
            key = block_key(bx, by)
            pending = self.pending_burn_for(key)
            base_burn = self.confirmed_base_for(key)

            base_img = base_burn.candidate if base_burn is not None else RationalImage.transparent(
                brect.width, brect.height
            )
            # 块的实际层栈（块级顺序 + 块级可见性 / 不透明度覆盖）。
            live_layers = self.doc.resolved_layers(bx, by)
            live_img = render_resolved_block(grid, bx, by, live_layers, base=base_img)

            z_index = {sid: i for i, sid in enumerate(self.doc.z_order_ids())}
            block_order_ids = [layer.stroke.id for layer in live_layers]
            bs = self.doc.block_states.get(key)
            layers: list[dict[str, Any]] = [
                {
                    "kind": "base",
                    "burn_id": base_burn.burn_id if base_burn else None,
                    "receipt": base_burn.receipt if base_burn else None,
                    "order": -1,
                }
            ]
            for block_index, layer in enumerate(live_layers):
                stroke = layer.stroke
                tag = "live"
                if pending is not None:
                    if stroke.id in pending.included:
                        tag = "captured_in_pending"
                    elif stroke.seq > pending.requested_seq:
                        tag = "appended_after_pending"
                    else:
                        tag = "existing_not_captured"
                layers.append(
                    {
                        "kind": "stroke",
                        "stroke_id": stroke.id,
                        # order：该块实际底→顶下标；global_order：全局 z 序下标。
                        "order": block_index,
                        "global_order": z_index[stroke.id],
                        "seq": stroke.seq,
                        "color": [stroke.r, stroke.g, stroke.b],
                        # 以下两个值是该块实际生效值（可能来自校样合入的块级覆盖）。
                        "opacity": layer.opacity,
                        "visible": layer.visible,
                        "global_opacity": stroke.opacity,
                        "global_visible": stroke.visible,
                        "block_overridden": (
                            bs is not None
                            and (stroke.id in bs.opacity or stroke.id in bs.visible
                                 or (bool(bs.order) and stroke.id in bs.order))
                        ),
                        "pending_relation": tag,
                    }
                )

            frozen = [
                {"stroke_id": s.id, "burn_id": s.consumed[key]}
                for s in self.doc.strokes
                if s.is_frozen_in(key)
            ]

            view: dict[str, Any] = {
                "block": {
                    "bx": bx,
                    "by": by,
                    "key": key,
                    "x0": brect.x0,
                    "y0": brect.y0,
                    "x1": brect.x1,
                    "y1": brect.y1,
                    "width": brect.width,
                    "height": brect.height,
                },
                "burn_pending": pending is not None,
                "confirmed_base": {
                    "burn_id": base_burn.burn_id if base_burn else None,
                    "receipt": base_burn.receipt if base_burn else None,
                    "rgba8": base_img.export_rgba8(),
                },
                "pending": None
                if pending is None
                else {
                    "burn_id": pending.burn_id,
                    "status": pending.status,
                    "requested_seq": pending.requested_seq,
                    "included_stroke_ids": list(pending.included),
                    "candidate_digest": pending.candidate.digest(),
                    "candidate_rgba8": pending.candidate.export_rgba8(),
                    "created_at": pending.created_at,
                    "updated_at": pending.updated_at,
                    "attempts": pending.attempts,
                    "transport_note": pending.transport_note,
                    "error": pending.error,
                },
                "layers": layers,
                "block_order": block_order_ids,
                "block_state": bs.to_dict() if bs is not None else None,
                "frozen_strokes": frozen,
                "live_rgba8": live_img.export_rgba8(),
                "ordering_invariant": (
                    "待定烧录确认前，其候选中的笔迹标记 captured_in_pending；"
                    "等待期间新录入笔迹标记 appended_after_pending，"
                    "在任何未来查询的可见顺序中只位于待定烧录之后。"
                ),
            }
            if rational:
                view["confirmed_base"]["rational_payload"] = base_img.to_payload()
                view["live_rational_payload"] = live_img.to_payload()
                if pending is not None:
                    view["pending"]["rational_payload"] = pending.candidate.to_payload()
            return view

    def canvas_view(self) -> dict[str, Any]:
        with self._lock:
            grid = self.doc.grid
            blocks = []
            block_states: dict[str, dict[str, Any]] = {}
            for by in range(grid.rows):
                for bx in range(grid.cols):
                    key = block_key(bx, by)
                    pending = self.pending_burn_for(key)
                    base = self.confirmed_base_for(key)
                    layers = self.doc.resolved_layers(bx, by)
                    block_states[key] = {
                        "order": [layer.stroke.id for layer in layers],
                        "visibility": {layer.stroke.id: layer.visible for layer in layers},
                        "opacity": {layer.stroke.id: layer.opacity for layer in layers},
                        "independent_order": (
                            self.doc.block_states.get(key) is not None
                            and bool(self.doc.block_states[key].order)
                        ),
                    }
                    blocks.append(
                        {
                            "bx": bx,
                            "by": by,
                            "key": key,
                            "burn_pending": pending is not None,
                            "pending_burn_id": pending.burn_id if pending else None,
                            "confirmed_burn_id": base.burn_id if base else None,
                        }
                    )
            return {
                "canvas": grid.to_json(),
                "z_order": self.doc.z_order_ids(),
                "strokes": [s.to_dict() for s in self.doc.strokes],
                "block_states": block_states,
                "proofs": [p.summary() for p in self.proofs.values()],
                "burns": [
                    {
                        "burn_id": b.burn_id,
                        "block_key": b.key,
                        "status": b.status,
                        "included": list(b.included),
                        "receipt": b.receipt,
                        "error": b.error,
                        "transport_note": b.transport_note,
                    }
                    for b in self.burns.values()
                ],
                "blocks": blocks,
            }

    # ------------------------------------------------------------------ #
    # 印样库：登记 / 拼版 / 展览名单 / 过滤出图
    #
    # 这些方法只读写印样库自己的存储（prints.json），绝不改动文档、
    # 烧录状态或烧录台记录；渲染全程持锁，因此一次下载始终使用
    # 同一份展览名单快照。
    # ------------------------------------------------------------------ #

    def _layers_for_burn(self, burn: BurnState) -> list[PrintLayer]:
        """把一次已确认烧录展开成完整图层栈（含之前已烧在底下的颜料）。

        底图链重建：同一 key 上、按发起顺序在该 burn 之前最后一次确认的
        烧录就是它的底图（同块同时只允许一个待定烧录，确认按顺序发生，
        因此该重建是精确的）。其上是本次烧录 ``included`` 中的笔迹——
        该列表本身就是烧录发起时刻的 z 序快照；笔迹的矩形 / 颜色 /
        不透明度 / 供稿编号提交后不再变化，登记时取值即快照。
        """
        base: BurnState | None = None
        for other in self.burns.values():  # dict 保持发起顺序
            if other.burn_id == burn.burn_id:
                break
            if other.key == burn.key and other.status == "confirmed":
                base = other
        layers: list[PrintLayer] = self._layers_for_burn(base) if base is not None else []
        # 烧录时刻每层的不透明度 / 供稿归属快照（顺序与 burn.included 一致）。
        # 随后原画可能通过全局改不透明度 / 校样合入改变当前值，但登记印样
        # 必须保留“所烧块当时”的叠放顺序、不透明度与供稿归属。
        snap_by_id = {str(s.get("stroke_id")): s for s in burn.layer_snapshots}
        for sid in burn.included:
            stroke = self.doc.find(sid)
            if stroke is None:
                raise PaintBackendError(
                    f"烧录 {burn.burn_id} 的参与笔迹 {sid} 已不在文档中，无法登记印样"
                )
            snap = snap_by_id.get(sid)
            opacity = int(snap["opacity"]) if snap and snap.get("opacity") is not None else stroke.opacity
            supplier = snap.get("supplier") if snap is not None else stroke.supplier
            if supplier is not None:
                supplier = str(supplier)
            layers.append(
                PrintLayer(
                    rects=list(stroke.rects),
                    r=stroke.r,
                    g=stroke.g,
                    b=stroke.b,
                    opacity=opacity,
                    supplier=supplier,
                )
            )
        return layers

    def register_print_from_burn(self, burn_id: str) -> Print:
        """凭一张已确认烧录回执登记印样，取得固定编号。

        印样内容 = 该回执的完整画面（底图链 + 本次参与笔迹），登记后
        与画布脱钩：之后的加笔 / 重排 / 隐藏 / 再次烧录 / 重置画布都不影响它。
        """
        with self._lock:
            burn = self.burns.get(burn_id)
            if burn is None:
                raise KeyError(f"未知 burn: {burn_id}")
            if burn.status != "confirmed" or burn.receipt is None:
                raise BurnNotConfirmedError(
                    f"烧录 {burn_id} 尚未确认（status={burn.status}），没有可登记的回执"
                )
            layers = self._layers_for_burn(burn)
            brect = self.doc.grid.block_rect(burn.bx, burn.by)
            return self.prints.register_burn_print(
                burn_id=burn.burn_id,
                block_key=burn.key,
                origin_x=brect.x0,
                origin_y=brect.y0,
                width=brect.width,
                height=brect.height,
                layers=layers,
                receipt=burn.receipt,
            )

    def create_composite_print(self, width: int, height: int, items: list[dict[str, Any]]) -> Print:
        """创建拼版印样（从下到上的引用 + 整点偏移，可引用拼版）。"""
        with self._lock:
            return self.prints.create_composite(width, height, items)

    def list_prints(self) -> list[Print]:
        return self.prints.list_prints()

    def get_print(self, print_id: str) -> Print:
        return self.prints.get(print_id)

    def print_view(self, print_id: str) -> dict[str, Any]:
        with self._lock:
            p = self.prints.get(print_id)
            view = p.to_dict()
            view["suppliers_involved"] = self.prints.suppliers_involved(print_id)
            return view

    def set_exhibition_suppliers(self, exhibition: str, suppliers) -> list[str]:
        with self._lock:
            return self.prints.set_suppliers(exhibition, suppliers)

    def exhibition_suppliers(self, exhibition: str) -> list[str]:
        with self._lock:
            return sorted(self.prints.suppliers_for(exhibition))

    def list_exhibitions(self) -> list[dict[str, Any]]:
        return self.prints.exhibitions_view()

    def print_image_for_exhibition(self, exhibition: str, print_id: str) -> RationalImage:
        """按该展览这一刻的名单渲染印样（一次调用 = 一份名单快照）。"""
        with self._lock:
            allowed = self.prints.suppliers_for(exhibition)
            return self.prints.render(print_id, allowed)

    def print_png_bytes(self, exhibition: str, print_id: str) -> bytes:
        """下载透明 PNG（无哑光）；整数舍入只发生在这次导出。"""
        image = self.print_image_for_exhibition(exhibition, print_id)
        return encode_png(image.width, image.height, image.export_flat_rgba8(matte=None))

    # ------------------------------------------------------------------ #
    # 展览销售账：销售登记 / 退印 / 分期结账
    #
    # 与出图同款的一致性：把“取许可名单 + 算贡献 + 登记账目”放在同一把锁
    # 内，因此并发的销售 / 许可更新 / 退印 / 结账总能按某个完整顺序解释，
    # 每笔交易只归入一期。操作号幂等：同号同请求原样返回当时的结果，
    # 即使之后已结账或许可已变化。
    # ------------------------------------------------------------------ #

    def _sale_fingerprint(
        self, exhibition: str, print_id: str, quantity: int, unit_price_cents: int
    ) -> str:
        return AccountingLedger.fingerprint(
            "sale",
            {
                "exhibition": exhibition,
                "print_id": print_id,
                "quantity": quantity,
                "unit_price_cents": unit_price_cents,
            },
        )

    def record_sale(
        self,
        exhibition: str,
        operation_id: str,
        *,
        print_id: str,
        quantity: int,
        unit_price_cents: int,
    ) -> dict[str, Any]:
        """登记一笔销售：按登记成功时该展览的许可与实际画面分账。"""
        with self._lock:
            exhibition = self.accounts.check_exhibition(exhibition)
            operation_id = require_operation_id(operation_id)
            print_id = require_print_id(print_id)
            quantity = require_positive_int("quantity", quantity)
            unit_price_cents = require_positive_int("unit_price_cents", unit_price_cents)
            fingerprint = self._sale_fingerprint(exhibition, print_id, quantity, unit_price_cents)
            existing = self.accounts.check_operation(
                exhibition, operation_id, "sale", fingerprint
            )
            if existing is not None:
                return existing
            # 印样必须存在（未知编号 404），许可与贡献都取“这一刻”的快照。
            self.prints.get(print_id)
            allowed = self.prints.suppliers_for(exhibition)
            contributions = self.prints.contributions(print_id, allowed)
            return self.accounts.record_sale(
                exhibition,
                operation_id,
                fingerprint,
                print_id=print_id,
                quantity=quantity,
                unit_price_cents=unit_price_cents,
                license_suppliers=sorted(allowed),
                contributions=contributions,
            )

    def record_return(
        self,
        exhibition: str,
        operation_id: str,
        *,
        sale_id: str,
        quantity: int,
    ) -> dict[str, Any]:
        """按原销售单份分账冲销退印，计入登记退印时的本期。"""
        with self._lock:
            exhibition = self.accounts.check_exhibition(exhibition)
            operation_id = require_operation_id(operation_id)
            sale_id = require_operation_id(sale_id)
            quantity = require_positive_int("quantity", quantity)
            fingerprint = AccountingLedger.fingerprint(
                "return",
                {"exhibition": exhibition, "sale_id": sale_id, "quantity": quantity},
            )
            existing = self.accounts.check_operation(
                exhibition, operation_id, "return", fingerprint
            )
            if existing is not None:
                return existing
            return self.accounts.record_return(
                exhibition, operation_id, fingerprint, sale_id=sale_id, quantity=quantity
            )

    def settle_exhibition(self, exhibition: str, operation_id: str) -> dict[str, Any]:
        """封存本期账单并开启下一期。"""
        with self._lock:
            exhibition = self.accounts.check_exhibition(exhibition)
            operation_id = require_operation_id(operation_id)
            fingerprint = AccountingLedger.fingerprint(
                "settlement", {"exhibition": exhibition}
            )
            existing = self.accounts.check_operation(
                exhibition, operation_id, "settlement", fingerprint
            )
            if existing is not None:
                return existing
            return self.accounts.record_settlement(exhibition, operation_id, fingerprint)

    # —— 账务查询（全部只读，不加文档锁，账本自带锁） ——

    def sale_view(self, exhibition: str, sale_id: str) -> dict[str, Any]:
        return self.accounts.sale(exhibition, sale_id)

    def sales_view(self, exhibition: str) -> list[dict[str, Any]]:
        return self.accounts.list_sales(exhibition)

    def return_view(self, exhibition: str, return_id: str) -> dict[str, Any]:
        return self.accounts.return_(exhibition, return_id)

    def returns_view(self, exhibition: str) -> list[dict[str, Any]]:
        return self.accounts.list_returns(exhibition)

    def current_period_view(self, exhibition: str) -> dict[str, Any]:
        return self.accounts.current_period(exhibition)

    def bills_view(self, exhibition: str) -> list[dict[str, Any]]:
        return self.accounts.list_bills(exhibition)

    def bill_view(self, exhibition: str, bill_id: str) -> dict[str, Any]:
        return self.accounts.bill(exhibition, bill_id)

    def account_view(self, exhibition: str) -> dict[str, Any]:
        return self.accounts.account_view(exhibition)

    def operation_view(self, exhibition: str, operation_id: str) -> dict[str, Any]:
        return self.accounts.operation(exhibition, operation_id)

    # ------------------------------------------------------------------ #
    # 区域校样：创建 / 按块调整 / 预览 / 合入 / 丢弃
    # 所有方法都在 self._lock 内完成“计算 + 变更 + 原子落盘”，因此合入与
    # 原画编辑、烧录、查询 / 导出并发时，外部观察到的等价于某个完整顺序；
    # 冲突路径在任何文档 / 校样状态写入之前抛出，整份校样不会部分落盘。
    # ------------------------------------------------------------------ #

    def _allocate_proof_id(self) -> str:
        self._proof_number += 1
        return f"PR-{self._proof_number:04d}"

    @staticmethod
    def _parse_block_coords(blocks: Any) -> list[tuple[int, int]]:
        """把请求里的 blocks 规范成去重后的 ``[(bx, by), ...]``（保序）。"""
        if not isinstance(blocks, (list, tuple)) or not blocks:
            raise ValueError("创建校样必须指定至少一个图块：blocks=[[bx,by], ...]")
        coords: list[tuple[int, int]] = []
        seen: set[str] = set()
        for i, item in enumerate(blocks):
            if isinstance(item, str):
                if "," not in item:
                    raise ValueError(f"blocks[{i}] 字符串必须是 'bx,by' 形式")
                bx_s, by_s = item.split(",", 1)
                bx, by = int(bx_s.strip()), int(by_s.strip())
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                bx, by = int(item[0]), int(item[1])
            elif isinstance(item, dict) and "bx" in item and "by" in item:
                bx, by = int(item["bx"]), int(item["by"])
            else:
                raise ValueError(f"blocks[{i}] 必须是 [bx,by]、'bx,by' 或 {{bx,by}}")
            key = block_key(bx, by)
            if key not in seen:
                seen.add(key)
                coords.append((bx, by))
        return coords

    def _get_proof_locked(self, proof_id: str) -> Proof:
        proof = self.proofs.get(proof_id)
        if proof is None:
            raise ProofNotFoundError(f"未知校样: {proof_id}")
        return proof

    def create_proof(self, blocks: Any, proof_id: str | None = None) -> Proof:
        """创建区域校样：快照所选各块的已确认底图与全部可编辑笔迹状态。"""
        with self._lock:
            coords = self._parse_block_coords(blocks)
            # 守门 1：所选块有待定烧录时暂不能创建校样。
            busy = [
                block_key(bx, by)
                for bx, by in coords
                if self.pending_burn_for(block_key(bx, by)) is not None
            ]
            if busy:
                raise BurnInProgressError(
                    f"所选块 {', '.join(busy)} 存在待定烧录，暂不能创建校样"
                )
            pid = proof_id or self._allocate_proof_id()
            if pid in self.proofs:
                raise ValueError(f"proof_id 已存在: {pid}")

            now = _now_iso()
            proof = Proof(
                proof_id=pid,
                created_at=now,
                updated_at=now,
                base_seq=self.doc.current_seq(),
            )
            for bx, by in coords:
                key = block_key(bx, by)
                brect = self.doc.grid.block_rect(bx, by)  # 越界 → IndexError → 404
                base_burn = self.confirmed_base_for(key)
                base_image = (
                    base_burn.candidate.clone()
                    if base_burn is not None
                    else RationalImage.transparent(brect.width, brect.height)
                )
                # 记录当时该块的实际笔迹状态（含隐藏笔迹与块级覆盖）。
                layers = self.doc.resolved_layers(bx, by)
                order = [layer.stroke.id for layer in layers]
                proof_layers = {
                    layer.stroke.id: ProofLayer(
                        stroke_id=layer.stroke.id,
                        base_visible=bool(layer.visible),
                        base_opacity=int(layer.opacity),
                        visible=bool(layer.visible),
                        opacity=int(layer.opacity),
                        rects=list(layer.stroke.rects),
                        r=layer.stroke.r,
                        g=layer.stroke.g,
                        b=layer.stroke.b,
                        supplier=layer.stroke.supplier,
                    )
                    for layer in layers
                }
                proof.blocks[key] = ProofBlock(
                    key=key,
                    bx=bx,
                    by=by,
                    base_burn_id=base_burn.burn_id if base_burn is not None else None,
                    base_image=base_image,
                    base_order=list(order),
                    order=list(order),
                    layers=proof_layers,
                )
            self.proofs[pid] = proof
            self.save()
            return proof

    def list_proofs(self) -> list[Proof]:
        with self._lock:
            return list(self.proofs.values())

    def proof_list_view(self) -> dict[str, Any]:
        with self._lock:
            return {"proofs": [p.summary() for p in self.proofs.values()]}

    def proof_view(self, proof_id: str, *, with_preview: bool = False) -> dict[str, Any]:
        with self._lock:
            proof = self._get_proof_locked(proof_id)
            view = proof.to_dict()
            if with_preview:
                for block_data, pb in zip(view["blocks"], proof.blocks.values()):
                    image = self._proof_preview_image_locked(pb)
                    block_data["preview_rgba8"] = image.export_rgba8()
            return view

    def _proof_preview_image_locked(self, pb: ProofBlock) -> RationalImage:
        """校样预览：校样工作状态叠在创建时的底图快照上（与原画当前状态无关）。"""
        layers = pb.preview_layers(self.doc)
        return render_resolved_block(self.doc.grid, pb.bx, pb.by, layers, base=pb.base_image)

    def proof_preview_png_bytes(
        self,
        proof_id: str,
        bx: int,
        by: int,
        matte=(255, 255, 255),
    ) -> bytes:
        with self._lock:
            proof = self._get_proof_locked(proof_id)
            pb = proof.block(block_key(bx, by))
            image = self._proof_preview_image_locked(pb)
            return encode_png(image.width, image.height, image.export_flat_rgba8(matte=matte))

    def _mutate_proof_block(
        self,
        proof_id: str,
        bx: int,
        by: int,
        mutate,
    ) -> Proof:
        with self._lock:
            proof = self._get_proof_locked(proof_id)
            proof.require_open()
            pb = proof.block(block_key(bx, by))
            mutate(pb)
            proof.touch()
            self.save()
            return proof

    def update_proof_visibility(self, proof_id: str, bx: int, by: int, stroke_id: str, visible: bool) -> Proof:
        return self._mutate_proof_block(
            proof_id, bx, by, lambda pb: pb.set_visibility(stroke_id, visible)
        )

    def update_proof_opacity(self, proof_id: str, bx: int, by: int, stroke_id: str, opacity: int) -> Proof:
        return self._mutate_proof_block(
            proof_id, bx, by, lambda pb: pb.set_opacity(stroke_id, opacity)
        )

    def set_proof_order(self, proof_id: str, bx: int, by: int, order: list[str]) -> Proof:
        return self._mutate_proof_block(proof_id, bx, by, lambda pb: pb.set_order(order))

    def move_proof_layer(
        self,
        proof_id: str,
        bx: int,
        by: int,
        stroke_id: str,
        *,
        index: int | None = None,
        after_id: str | None = ...,
    ) -> Proof:
        return self._mutate_proof_block(
            proof_id,
            bx,
            by,
            lambda pb: pb.move_layer(stroke_id, index=index, after_id=after_id),
        )

    def discard_proof(self, proof_id: str) -> Proof:
        with self._lock:
            proof = self._get_proof_locked(proof_id)
            if proof.status == "open":
                proof.status = "discarded"
                proof.invalid_reason = "discarded_by_proofer"
                proof.touch()
                self.save()
            return proof

    def merge_proof(self, proof_id: str) -> tuple[Proof, dict[str, Any]]:
        """合入校样：计算三方合并计划；有任何块冲突则整体拒绝、不写原画。

        成功时把各块合并后的实际状态写入 ``doc.block_states``（同一次锁内
        完成全部块并只落盘一次），校样标记 ``merged`` 并保留合入摘要。
        """
        with self._lock:
            proof = self._get_proof_locked(proof_id)
            proof.require_open()

            pending_keys = {b.key for b in self.burns.values() if b.status == "pending"}
            base_burn_ids: dict[str, str | None] = {}
            for key in proof.blocks:
                base_burn = self.confirmed_base_for(key)
                base_burn_ids[key] = base_burn.burn_id if base_burn is not None else None

            plan = plan_proof_merge(
                self.doc,
                proof,
                pending_keys=pending_keys,
                base_burn_ids=base_burn_ids,
            )
            if not plan.ok:
                # 冲突路径：不修改文档 / 校样状态，不 save，整份校样保持 open。
                raise ProofConflictError(plan.conflicts)

            applied: dict[str, Any] = {}
            for mp in plan.blocks:
                bs = self.doc.block_state(mp.key, create=True)
                bs.order = list(mp.order)
                bs.visible.update(mp.visibility)
                bs.opacity.update(mp.opacity)
                applied[mp.key] = {
                    "bx": mp.bx,
                    "by": mp.by,
                    "order": list(mp.order),
                    "visibility": dict(mp.visibility),
                    "opacity": dict(mp.opacity),
                    "property_decisions": mp.property_decisions,
                }

            proof.status = "merged"
            proof.merged_at = _now_iso()
            proof.merge_summary = {"merged_at": proof.merged_at, "applied": applied}
            proof.touch()
            self.save()  # 文档块状态 + 校样状态一次性原子落盘
            return proof, applied

    # ------------------------------------------------------------------ #
    # 导出（唯一整数舍入发生处）
    # ------------------------------------------------------------------ #

    def block_png_bytes(self, bx: int, by: int, *, which: str = "live", matte=(255, 255, 255)) -> bytes:
        image = self.block_image(bx, by, which=which)
        return encode_png(image.width, image.height, image.export_flat_rgba8(matte=matte))

    def canvas_image(self) -> RationalImage:
        with self._lock:
            grid = self.doc.grid
            full = RationalImage.transparent(grid.width, grid.height)
            for by in range(grid.rows):
                for bx in range(grid.cols):
                    brect = grid.block_rect(bx, by)
                    key = block_key(bx, by)
                    base_burn = self.confirmed_base_for(key)
                    base = base_burn.candidate if base_burn is not None else None
                    block_img = render_resolved_block(
                        grid, bx, by, self.doc.resolved_layers(bx, by), base=base
                    )
                    for y in range(block_img.height):
                        for x in range(block_img.width):
                            full.set(brect.x0 + x, brect.y0 + y, block_img.get(x, y))
            return full

    def canvas_png_bytes(self, matte=(255, 255, 255)) -> bytes:
        image = self.canvas_image()
        return encode_png(image.width, image.height, image.export_flat_rgba8(matte=matte))

    def write_block_png(self, path: str | Path, bx: int, by: int, *, which: str = "live", matte=(255, 255, 255)) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.block_png_bytes(bx, by, which=which, matte=matte))
        return path

    def write_canvas_png(self, path: str | Path, matte=(255, 255, 255)) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.canvas_png_bytes(matte=matte))
        return path
