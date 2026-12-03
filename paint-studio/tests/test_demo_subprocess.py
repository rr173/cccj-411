import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class DemoSubprocessTests(unittest.TestCase):
    def test_full_demo_runs_two_restart_scenarios(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "demo_run"
            proc = subprocess.run(
                [sys.executable, "-m", "paintlab.demo", "run", "--root", str(root)],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode != 0:
                self.fail(f"demo 退出码 {proc.returncode}\nSTDOUT:\n{proc.stdout[-4000:]}\nSTDERR:\n{proc.stderr[-4000:]}")

            report = root / "DEMO_REPORT.md"
            self.assertTrue(report.is_file(), "缺少 DEMO_REPORT.md")
            self.assertIn("情形一", report.read_text(encoding="utf-8"))
            self.assertIn("情形二", report.read_text(encoding="utf-8"))

            for scenario, expected_outcome, record_exists in (
                ("success", "confirmed_from_station", True),
                ("failure", "failed_terminal", False),
            ):
                sd = root / f"scenario-{scenario}"
                p1 = json.loads((sd / "phase1_result.json").read_text(encoding="utf-8"))
                rc = json.loads((sd / "recover_result.json").read_text(encoding="utf-8"))
                self.assertEqual(p1["attempt_outcome"], "response_lost")
                self.assertEqual(rc["recovery_outcome"], expected_outcome)
                self.assertTrue(all(rc["checks"].values()), f"{scenario} 有断言失败: {rc['checks']}")
                record = sd / "station" / "records" / f"burn-{scenario}.json"
                self.assertEqual(record.is_file(), record_exists, scenario)
                pngs = list((sd / "artifacts").glob("*.png"))
                self.assertGreaterEqual(len(pngs), 6)
                self.assertTrue(all(p.stat().st_size > 0 for p in pngs))


if __name__ == "__main__":
    unittest.main()
