#!/usr/bin/env bash
# 运行混放纸隔离与召回的不起端口端到端演示。
set -euo pipefail
cd "$(dirname "$0")/.."
python3 -m screenprint.mix_demo
