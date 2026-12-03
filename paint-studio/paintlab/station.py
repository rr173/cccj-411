"""无真实设备的烧录台（Burn Station）。

职责与不变量（对应需求）：

* 烧录台有**自己的磁盘目录**，与后端状态目录完全分开：
  ``<station_dir>/ledger.jsonl``（只追加台账）+ ``records/<burn_id>.json``
  （每次烧录的真实记录，含烧进去的有理数图像载荷与摘要）+ ``attempts.log``
  （失败尝试的诊断日志，**不是**烧录记录）。
* 对同一个 ``burn_id`` **只能写一条真实记录**：提交时先查内存/磁盘记录，
  已存在则原样重放回执（幂等），绝不二次落盘；记录文件用
  ``O_CREAT|O_EXCL`` 语义独占创建，台账追加后 fsync。
* 模拟设备可以在写记录之前故障（“未执行”），此时磁盘上没有该 burn 的记录。
* :class:`LossyStationLink` 模拟不可靠回包：丢包发生在站端处理之后，
  所以“已烧完却丢回包”时记录已经 durable；失败回包同样可能被丢。

重启后 :meth:`BurnStation.load` 从自己的磁盘重建台账，后端据此对账。
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from .image import RationalImage


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class StationError(RuntimeError):
    """烧录台相关错误基类。"""


class BurnDeviceError(StationError):
    """模拟烧录设备在写真实记录之前失败（本次烧录未执行）。"""


class BurnIdConflict(StationError):
    """同一 burn_id 提交了不同图像，违反幂等约定。"""


class PacketLost(StationError):
    """回包丢失（请求可能已在烧录台生效，状态处于歧义，必须靠对账收敛）。"""

    def __init__(self, message: str, *, committed: bool = False):
        super().__init__(message)
        self.committed = committed


@dataclass
class BurnRequest:
    burn_id: str
    block_key: str
    bx: int
    by: int
    image: RationalImage
    included: list[str]
    requested_at: str = field(default_factory=_now_iso)

    def to_wire(self) -> dict[str, Any]:
        return {
            "burn_id": self.burn_id,
            "block_key": self.block_key,
            "bx": self.bx,
            "by": self.by,
            "image": self.image.to_payload(),
            "included": list(self.included),
            "requested_at": self.requested_at,
        }

    @classmethod
    def from_wire(cls, data: dict[str, Any]) -> "BurnRequest":
        return cls(
            burn_id=str(data["burn_id"]),
            block_key=str(data["block_key"]),
            bx=int(data["bx"]),
            by=int(data["by"]),
            image=RationalImage.from_payload(data["image"]),
            included=[str(x) for x in data.get("included", [])],
            requested_at=str(data.get("requested_at", _now_iso())),
        )


@dataclass(frozen=True)
class Receipt:
    """不可撤销的烧录回执（后端保存的精简视图）。"""

    burn_id: str
    record_id: str
    block_key: str
    station_seq: int
    committed_at: str
    image_digest: str
    included: tuple[str, ...]
    device: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "burn_id": self.burn_id,
            "record_id": self.record_id,
            "block_key": self.block_key,
            "station_seq": self.station_seq,
            "committed_at": self.committed_at,
            "image_digest": self.image_digest,
            "included": list(self.included),
            "device": self.device,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Receipt":
        return cls(
            burn_id=str(data["burn_id"]),
            record_id=str(data["record_id"]),
            block_key=str(data["block_key"]),
            station_seq=int(data["station_seq"]),
            committed_at=str(data["committed_at"]),
            image_digest=str(data["image_digest"]),
            included=tuple(data.get("included", [])),
            device=str(data.get("device", "simulated-no-hardware")),
        )


@dataclass
class StationRecord:
    """烧录台磁盘上的一条真实记录（也是可重放的回执载体）。"""

    record_id: str
    burn_id: str
    block_key: str
    bx: int
    by: int
    station_seq: int
    committed_at: str
    image: RationalImage
    image_digest: str
    included: list[str]
    device: str = "simulated-no-hardware"

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_id": self.record_id,
            "burn_id": self.burn_id,
            "block_key": self.block_key,
            "bx": self.bx,
            "by": self.by,
            "station_seq": self.station_seq,
            "committed_at": self.committed_at,
            "image_digest": self.image_digest,
            "included": list(self.included),
            "device": self.device,
            "image": self.image.to_payload(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "StationRecord":
        return cls(
            record_id=str(data["record_id"]),
            burn_id=str(data["burn_id"]),
            block_key=str(data["block_key"]),
            bx=int(data["bx"]),
            by=int(data["by"]),
            station_seq=int(data["station_seq"]),
            committed_at=str(data["committed_at"]),
            image=RationalImage.from_payload(data["image"]),
            image_digest=str(data["image_digest"]),
            included=[str(x) for x in data.get("included", [])],
            device=str(data.get("device", "simulated-no-hardware")),
        )

    def receipt(self) -> Receipt:
        return Receipt(
            burn_id=self.burn_id,
            record_id=self.record_id,
            block_key=self.block_key,
            station_seq=self.station_seq,
            committed_at=self.committed_at,
            image_digest=self.image_digest,
            included=tuple(self.included),
            device=self.device,
        )


class BurnDevice(Protocol):
    """无真实设备时的烧录动作模拟协议。"""

    def burn(self, request: BurnRequest) -> dict[str, Any]: ...


class SimulatedBurnDevice:
    """脚本化的无硬件烧录设备。

    ``fail_burns`` 中的 burn_id 会在写记录之前故障（模拟烧录失败 / 设备掉线）；
    其余烧录成功。脚本随演示目录持久化，使“重启后”的重试呈现同样的故障。
    """

    def __init__(self, fail_burns: set[str] | list[str] | None = None, *, label: str = "simulated-no-hardware"):
        self.fail_burns = set(fail_burns or ())
        self.label = label

    def burn(self, request: BurnRequest) -> dict[str, Any]:
        if request.burn_id in self.fail_burns:
            raise BurnDeviceError(
                f"模拟烧录设备故障：burn_id={request.burn_id} 未执行物理烧录，"
                "烧录台未写任何真实记录"
            )
        return {"device": self.label, "executed_at": _now_iso()}


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class BurnStation:
    """带独立磁盘台账的烧录台。"""

    def __init__(self, station_dir: str | Path, device: BurnDevice | None = None):
        self.dir = Path(station_dir)
        self.records_dir = self.dir / "records"
        self.ledger_path = self.dir / "ledger.jsonl"
        self.attempts_path = self.dir / "attempts.log"
        self.device: BurnDevice = device or SimulatedBurnDevice()
        self.records_dir.mkdir(parents=True, exist_ok=True)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._records: dict[str, StationRecord] = {}
        self._seq = 0
        self._write_lock = threading.RLock()
        self._load_from_disk()

    # ------------------------------------------------------------------ #
    # 磁盘恢复
    # ------------------------------------------------------------------ #

    def _append_attempt(self, event: dict[str, Any]) -> None:
        event = {"at": _now_iso(), **event}
        with open(self.attempts_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _load_from_disk(self) -> None:
        # 1) 以 records/<burn_id>.json 真实记录文件为准（每个 burn 一个文件）。
        if self.records_dir.exists():
            for path in sorted(self.records_dir.glob("*.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    continue
                record = StationRecord.from_dict(data)
                self._records[record.burn_id] = record
                self._seq = max(self._seq, record.station_seq)
        # 2) 回放只追加台账，补齐可能只在台账里的记录并校验。
        if self.ledger_path.exists():
            for line in self.ledger_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                record = StationRecord.from_dict(data)
                old = self._records.get(record.burn_id)
                if old is not None and old.image_digest != record.image_digest:
                    raise BurnIdConflict(
                        f"台账与记录文件对 {record.burn_id} 的图像摘要不一致，拒绝恢复"
                    )
                self._records[record.burn_id] = record
                self._seq = max(self._seq, record.station_seq)

    @classmethod
    def load(cls, station_dir: str | Path, device: BurnDevice | None = None) -> "BurnStation":
        """从已有磁盘目录重启烧录台。"""
        return cls(station_dir, device=device)

    # ------------------------------------------------------------------ #
    # 对外查询
    # ------------------------------------------------------------------ #

    def read_record(self, burn_id: str) -> StationRecord | None:
        """只读查询某个 burn 的真实记录（重启对账用）。"""
        return self._records.get(burn_id)

    def list_records(self) -> list[StationRecord]:
        return sorted(self._records.values(), key=lambda r: r.station_seq)

    def has_record(self, burn_id: str) -> bool:
        return burn_id in self._records

    def attempts_tail(self, limit: int = 20) -> list[dict[str, Any]]:
        if not self.attempts_path.exists():
            return []
        lines = self.attempts_path.read_text(encoding="utf-8").splitlines()
        out = []
        for line in lines[-limit:]:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    # ------------------------------------------------------------------ #
    # 烧录提交（恰好一条真实记录）
    # ------------------------------------------------------------------ #

    def submit(self, request: BurnRequest) -> StationRecord:
        """线程安全的提交入口（同一 burn_id 的并发提交被串行化）。"""
        with self._write_lock:
            return self._submit_locked(request)

    def _submit_locked(self, request: BurnRequest) -> StationRecord:
        """提交一次烧录。

        同一 ``burn_id`` 已存在真实记录时直接重放（幂等），不再写盘；
        设备故障时不产生记录并抛出 :class:`BurnDeviceError`。
        """
        existing = self._records.get(request.burn_id)
        if existing is not None:
            if existing.image_digest != request.image.digest():
                raise BurnIdConflict(
                    f"burn_id={request.burn_id} 已有记录且图像不同；"
                    "烧录台禁止对同一烧录写第二条真实记录"
                )
            self._append_attempt(
                {
                    "event": "idempotent_replay",
                    "burn_id": request.burn_id,
                    "record_id": existing.record_id,
                }
            )
            return existing

        # 先驱动模拟设备；失败则在写任何真实记录之前抛出。
        try:
            device_info = self.device.burn(request)
        except BurnDeviceError as exc:
            self._append_attempt({"event": "device_failed", "burn_id": request.burn_id, "error": str(exc)})
            raise

        self._seq += 1
        record_id = f"REC-{self._seq:06d}-{uuid.uuid4().hex[:8]}"
        digest = request.image.digest()
        record = StationRecord(
            record_id=record_id,
            burn_id=request.burn_id,
            block_key=request.block_key,
            bx=request.bx,
            by=request.by,
            station_seq=self._seq,
            committed_at=_now_iso(),
            image=request.image,
            image_digest=digest,
            included=list(request.included),
            device=device_info.get("device", "simulated-no-hardware"),
        )

        # 真实记录文件：独占创建，保证同一 burn 不会有第二条记录文件。
        record_path = self.records_dir / f"{request.burn_id}.json"
        payload = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True)
        try:
            fd = os.open(str(record_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        except FileExistsError:
            # 并发 / 重入：磁盘上已有记录，直接以它为准。
            disk = StationRecord.from_dict(json.loads(record_path.read_text(encoding="utf-8")))
            self._records[disk.burn_id] = disk
            self._seq = max(self._seq, disk.station_seq)
            self._append_attempt({"event": "record_already_exists", "burn_id": request.burn_id})
            return disk
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
        except Exception:
            try:
                record_path.unlink()
            except OSError:
                pass
            raise

        # 追加台账并 fsync，随后 fsync 目录，保证重启可见。
        with open(self.ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
        _fsync_dir(self.records_dir)
        _fsync_dir(self.dir)

        self._records[record.burn_id] = record
        self._append_attempt(
            {
                "event": "burn_committed",
                "burn_id": request.burn_id,
                "record_id": record.record_id,
                "station_seq": record.station_seq,
                "included": record.included,
                "image_digest": digest,
            }
        )
        return record


class LossyStationLink:
    """带脚本丢包的烧录台链路（演示 / 故障注入用）。

    ``drop_first_submit`` 中的 burn_id，其**第一次** submit 回包会被丢弃
    （站端动作照常发生）；``drop_first_query`` 同理作用于第一次只读查询。
    """

    def __init__(
        self,
        station: BurnStation,
        *,
        drop_first_submit: set[str] | list[str] | None = None,
        drop_first_query: set[str] | list[str] | None = None,
    ):
        self.station = station
        self._drop_submit = set(drop_first_submit or ())
        self._drop_query = set(drop_first_query or ())
        self._submit_dropped: set[str] = set()
        self._query_dropped: set[str] = set()

    def submit(self, request: BurnRequest) -> StationRecord:
        try:
            record = self.station.submit(request)
        except BurnDeviceError as exc:
            if request.burn_id in self._drop_submit and request.burn_id not in self._submit_dropped:
                self._submit_dropped.add(request.burn_id)
                raise PacketLost(f"设备失败回包在传输中丢失（{request.burn_id}）: {exc}", committed=False) from exc
            raise
        if request.burn_id in self._drop_submit and request.burn_id not in self._submit_dropped:
            self._submit_dropped.add(request.burn_id)
            raise PacketLost(
                f"烧录台已完成 {request.burn_id} 并写入真实记录，但回执回包丢失",
                committed=True,
            )
        return record

    def read_record(self, burn_id: str) -> StationRecord | None:
        if burn_id in self._drop_query and burn_id not in self._query_dropped:
            self._query_dropped.add(burn_id)
            raise PacketLost(f"查询 {burn_id} 的回包丢失")
        return self.station.read_record(burn_id)
