#!/usr/bin/env bash
# 运行区域校样 HTTP 演示：真实服务子进程 + 重启 + 逐像素 / 冲突原子性断言。
set -euo pipefail
cd "$(dirname "$0")"
ROOT="${1:-demo_proofs_run}"
python3 -m paintlab.proof_demo run --root "$ROOT"
if [[ "$ROOT" = /* ]]; then
  REPORT="$ROOT/PROOF_DEMO_REPORT.md"
else
  REPORT="$(pwd)/$ROOT/PROOF_DEMO_REPORT.md"
fi
echo
echo "报告: $REPORT"
