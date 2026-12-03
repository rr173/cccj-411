import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class ProofDemoSubprocessTests(unittest.TestCase):
    def test_proof_demo_runs_all_checks_over_real_http(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "demo_proofs_run"
            proc = subprocess.run(
                [sys.executable, "-m", "paintlab.proof_demo", "run", "--root", str(root)],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=300,
            )
            if proc.returncode != 0:
                self.fail(f"proof_demo 退出码 {proc.returncode}\nSTDOUT:\n{proc.stdout[-4000:]}\n"
                          f"STDERR:\n{proc.stderr[-4000:]}")

            report = root / "PROOF_DEMO_REPORT.md"
            self.assertTrue(report.is_file(), "缺少 PROOF_DEMO_REPORT.md")
            text = report.read_text(encoding="utf-8")
            self.assertIn("一笔在两个块上的效果可以分开调整", text)
            self.assertIn("有冲突时整份校样都没有写入", text)
            self.assertIn("/api/proofs", text)

            result = json.loads((root / "proof_demo_result.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(result["checks"]), 30)
            failed = [name for name, ok in result["checks"].items() if not ok]
            self.assertEqual(failed, [], f"演示断言失败: {failed}")

            # 两类关键证据的图像产物都存在且非空
            sep = root / "separate" / "artifacts"
            conf = root / "conflict" / "artifacts"
            for name in ("01_pr1_left_preview.png", "02_pr1_right_preview.png",
                         "03_merged_left_live.png", "04_merged_right_live.png",
                         "05_merged_canvas.png", "07_separate_final_left_white.png"):
                p = sep / name
                self.assertTrue(p.is_file() and p.stat().st_size > 0, f"缺少产物 {name}")
            for name in ("10_conflict_left_before_merge.png",
                         "12_conflict_resolved_left_white.png"):
                p = conf / name
                self.assertTrue(p.is_file() and p.stat().st_size > 0, f"缺少产物 {name}")

            # 两个真实服务的状态目录都留下了可重启的 state.json
            self.assertTrue((root / "separate" / "backend" / "state.json").is_file())
            self.assertTrue((root / "conflict" / "backend" / "state.json").is_file())


if __name__ == "__main__":
    unittest.main()
