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

from .composite import capture_burn_candidate, render_block
from .geometry import block_key
from .image import RationalImage, encode_png
from .model import CanvasDocument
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
        self.station: BurnStation | None = None
        self._lock = threading.RLock()
        # 印样库：独立文件持久化，与 state.json / 烧录台磁盘互不影响；
        # init_canvas 重置画布时也不会触碰它。
        self.prints = PrintLibrary(self.state_dir / "prints.json")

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
            candidate, included = capture_burn_candidate(self.doc, bx, by, base_image)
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
            strokes = self.doc.strokes_for_block(bx, by)
            return render_block(grid, bx, by, strokes, base=base)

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
            live_strokes = self.doc.strokes_for_block(bx, by)
            live_img = render_block(grid, bx, by, live_strokes, base=base_img)

            z_index = {sid: i for i, sid in enumerate(self.doc.z_order_ids())}
            layers: list[dict[str, Any]] = [
                {
                    "kind": "base",
                    "burn_id": base_burn.burn_id if base_burn else None,
                    "receipt": base_burn.receipt if base_burn else None,
                    "order": -1,
                }
            ]
            for stroke in self.doc.strokes:
                if stroke.is_frozen_in(key):
                    continue
                if not stroke.intersects_block(grid, bx, by):
                    continue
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
                        "order": z_index[stroke.id],
                        "seq": stroke.seq,
                        "color": [stroke.r, stroke.g, stroke.b],
                        "opacity": stroke.opacity,
                        "visible": stroke.visible,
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
            for by in range(grid.rows):
                for bx in range(grid.cols):
                    key = block_key(bx, by)
                    pending = self.pending_burn_for(key)
                    base = self.confirmed_base_for(key)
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
        for sid in burn.included:
            stroke = self.doc.find(sid)
            if stroke is None:
                raise PaintBackendError(
                    f"烧录 {burn.burn_id} 的参与笔迹 {sid} 已不在文档中，无法登记印样"
                )
            layers.append(
                PrintLayer(
                    rects=list(stroke.rects),
                    r=stroke.r,
                    g=stroke.g,
                    b=stroke.b,
                    opacity=stroke.opacity,
                    supplier=stroke.supplier,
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
                    block_img = render_block(grid, bx, by, self.doc.strokes_for_block(bx, by), base=base)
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
