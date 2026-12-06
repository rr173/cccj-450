#!/usr/bin/env bash
# 运行合印结算端到端演示（临时库，不起网络端口）
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m screenprint.billing_demo
