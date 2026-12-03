import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from paintlab.image import RationalImage
from paintlab.station import (
    BurnDeviceError,
    BurnRequest,
    BurnStation,
    LossyStationLink,
    PacketLost,
    SimulatedBurnDevice,
)


def make_request(burn_id: str = "b1", block: str = "0,0", bx: int = 0, by: int = 0,
                 w: int = 8, h: int = 8) -> BurnRequest:
    return BurnRequest(
        burn_id=burn_id,
        block_key=block,
        bx=bx,
        by=by,
        image=RationalImage.transparent(w, h),
        included=["red"],
    )


class TestBurnStation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "station"

    def tearDown(self):
        self.tmp.cleanup()

    def test_commit_writes_exactly_one_record_and_ledger_line(self):
        station = BurnStation(self.dir)
        rec = station.submit(make_request())
        self.assertTrue((self.dir / "records" / "b1.json").is_file())
        ledger_lines = (self.dir / "ledger.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(ledger_lines), 1)
        data = json.loads(ledger_lines[0])
        self.assertEqual(data["burn_id"], "b1")
        self.assertEqual(data["record_id"], rec.record_id)
        self.assertEqual(station.read_record("b1").record_id, rec.record_id)

        # 同一 burn_id 再次提交：幂等重放，不写第二条记录 / 台账行
        rec2 = station.submit(make_request())
        self.assertEqual(rec2.record_id, rec.record_id)
        ledger_lines = (self.dir / "ledger.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(ledger_lines), 1)
        self.assertEqual(len(list((self.dir / "records").glob("*.json"))), 1)

    def test_same_burn_id_different_image_conflicts(self):
        station = BurnStation(self.dir)
        station.submit(make_request("b1"))
        other = make_request("b1")
        other.image = RationalImage(width=4, height=4)
        with self.assertRaises(Exception):
            station.submit(other)

    def test_device_failure_writes_no_record(self):
        station = BurnStation(self.dir, device=SimulatedBurnDevice(fail_burns={"bad"}))
        with self.assertRaises(BurnDeviceError):
            station.submit(make_request("bad"))
        self.assertFalse((self.dir / "records" / "bad.json").exists())
        self.assertFalse((self.dir / "ledger.jsonl").exists())
        attempts = station.attempts_tail()
        self.assertTrue(any(a["event"] == "device_failed" and a["burn_id"] == "bad" for a in attempts))
        self.assertIsNone(station.read_record("bad"))

    def test_restart_rebuilds_ledger_from_own_disk(self):
        station = BurnStation(self.dir)
        rec1 = station.submit(make_request("b1"))
        station.submit(make_request("b2"))
        # 模拟进程重启：全新对象从同一磁盘目录加载
        restarted = BurnStation.load(self.dir)
        self.assertEqual(len(restarted.list_records()), 2)
        self.assertEqual(restarted.read_record("b1").record_id, rec1.record_id)
        # 重启后重放 b1 仍幂等
        replay = restarted.submit(make_request("b1"))
        self.assertEqual(replay.record_id, rec1.record_id)
        ledger_lines = (self.dir / "ledger.jsonl").read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(ledger_lines), 2)

    def test_lossy_link_drops_success_response_after_commit(self):
        station = BurnStation(self.dir)
        link = LossyStationLink(station, drop_first_submit={"b1"})
        with self.assertRaises(PacketLost) as cm:
            link.submit(make_request("b1"))
        self.assertTrue(cm.exception.committed)
        # 站端记录确实已 durable
        self.assertIsNotNone(station.read_record("b1"))
        # 第二次调用（恢复/重试）不再丢包，且台端幂等返回同一记录
        rec = link.submit(make_request("b1"))
        self.assertEqual(rec.burn_id, "b1")

    def test_lossy_link_drops_failure_response_without_record(self):
        station = BurnStation(self.dir, device=SimulatedBurnDevice(fail_burns={"b1"}))
        link = LossyStationLink(station, drop_first_submit={"b1"})
        with self.assertRaises(PacketLost) as cm:
            link.submit(make_request("b1"))
        self.assertFalse(cm.exception.committed)
        self.assertIsNone(station.read_record("b1"))

    def test_lossy_query_drops_once_then_succeeds(self):
        station = BurnStation(self.dir)
        station.submit(make_request("b1"))
        link = LossyStationLink(station, drop_first_query={"b1"})
        with self.assertRaises(PacketLost):
            link.read_record("b1")
        self.assertIsNotNone(link.read_record("b1"))


if __name__ == "__main__":
    unittest.main()
