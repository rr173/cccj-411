#!/usr/bin/env bash
# 运行烧录台丢包 + 重启双情形演示。
set -euo pipefail
cd "$(dirname "$0")"
python3 -m paintlab.demo run --root "${1:-demo_run}"
echo
echo "报告: $(pwd)/${1:-demo_run}/DEMO_REPORT.md"
