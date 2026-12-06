#!/usr/bin/env bash
# Start the two rack-turnover cabinet services side by side.
#
#   ./scripts/start_rack_cabinets.sh
#
# 甲柜 A: http://127.0.0.1:8101  data: $RACK_DATA_DIR/jia.sqlite3
# 乙柜 B: http://127.0.0.1:8102  data: $RACK_DATA_DIR/yi.sqlite3
#
# Override ports/secret/data dir with RACK_PORT_A / RACK_PORT_B /
# RACK_SECRET / RACK_DATA_DIR.  Press Ctrl-C to stop both.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DATA="${RACK_DATA_DIR:-$ROOT/.rack-data}"
SECRET="${RACK_SECRET:-shop-floor-rack-secret}"
PORT_A="${RACK_PORT_A:-8101}"
PORT_B="${RACK_PORT_B:-8102}"
mkdir -p "$DATA"

cat > "$DATA/rack_roster.json" <<'JSON'
{
  "racks": [
    {"code": "R-01", "home_cabinet": "A"},
    {"code": "R-02", "home_cabinet": "A"},
    {"code": "R-03", "home_cabinet": "A"},
    {"code": "R-04", "home_cabinet": "B"},
    {"code": "R-05", "home_cabinet": "B"}
  ]
}
JSON

cd "$ROOT"
echo "starting 甲柜 A on :$PORT_A (db $DATA/jia.sqlite3)"
python3 -m rackflow.server \
  --cabinet A --db "$DATA/jia.sqlite3" --host 127.0.0.1 --port "$PORT_A" \
  --secret "$SECRET" --peer "B=http://127.0.0.1:$PORT_B" \
  --seed "$DATA/rack_roster.json" --verbose &
A_PID=$!

echo "starting 乙柜 B on :$PORT_B (db $DATA/yi.sqlite3)"
python3 -m rackflow.server \
  --cabinet B --db "$DATA/yi.sqlite3" --host 127.0.0.1 --port "$PORT_B" \
  --secret "$SECRET" --peer "A=http://127.0.0.1:$PORT_A" \
  --seed "$DATA/rack_roster.json" --verbose &
B_PID=$!

cleanup() {
  echo "stopping cabinets..."
  kill "$A_PID" "$B_PID" 2>/dev/null || true
  wait "$A_PID" "$B_PID" 2>/dev/null || true
}
trap cleanup INT TERM EXIT

echo "both cabinets up; API docs: docs/RACK_API.md (Ctrl-C to stop)"
wait -n "$A_PID" "$B_PID"
