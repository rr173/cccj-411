#!/usr/bin/env bash
# 运行印样库 HTTP 演示（真实服务子进程 + 重启，逐像素断言）。
set -euo pipefail
cd "$(dirname "$0")"
python3 -m paintlab.print_demo run --root "${1:-demo_prints_run}"
echo
echo "报告: $(pwd)/${1:-demo_prints_run}/PRINT_DEMO_REPORT.md"
