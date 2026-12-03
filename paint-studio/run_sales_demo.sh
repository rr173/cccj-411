#!/usr/bin/env bash
# 运行展览销售 / 退印 / 结账 HTTP 演示（真实服务子进程 + 重启 + 独立算法核对）。
set -euo pipefail
cd "$(dirname "$0")"
python3 -m paintlab.sales_demo run --root "${1:-demo_sales_run}"
echo
echo "报告: $(pwd)/${1:-demo_sales_run}/SALES_DEMO_REPORT.md"
