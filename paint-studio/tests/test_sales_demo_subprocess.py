import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class SalesDemoSubprocessTests(unittest.TestCase):
    def test_sales_demo_runs_all_checks_over_real_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "demo_sales_run"
            proc = subprocess.run(
                [sys.executable, "-m", "paintlab.sales_demo", "run", "--root", str(root)],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode != 0:
                self.fail(f"sales_demo 退出码 {proc.returncode}\nSTDOUT:\n{proc.stdout[-4000:]}\n"
                          f"STDERR:\n{proc.stderr[-4000:]}")

            report = root / "SALES_DEMO_REPORT.md"
            self.assertTrue(report.is_file(), "缺少 SALES_DEMO_REPORT.md")
            text = report.read_text(encoding="utf-8")
            self.assertIn("精确不透明度贡献", text)
            self.assertIn("/api/exhibitions/hall-a/sales", text)
            self.assertIn("SALES", text.replace("sales", "SALES"))

            result = json.loads((root / "sales_demo_result.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(result["checks"]), 80)
            failed = [name for name, ok in result["checks"].items() if not ok]
            self.assertEqual(failed, [], f"演示断言失败: {failed}")

            self.assertTrue((root / "backend" / "sales.json").is_file())
            self.assertTrue((root / "backend" / "state.json").is_file())
            self.assertTrue((root / "backend" / "prints.json").is_file())


if __name__ == "__main__":
    unittest.main()
