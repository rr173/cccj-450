#!/usr/bin/env bash
# Run the end-to-end rack turnover demonstration (two real subprocess
# cabinets + deterministic race act).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
exec python3 -m rackflow.demo "$@"
