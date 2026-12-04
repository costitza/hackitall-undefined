#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python"
SERVER="${SERVER:-http://localhost:8080}"

V2_KEY1="${1:-${V2_KEY1:-}}"
V2_KEY2="${2:-${V2_KEY2:-}}"
V3_KEY1="${3:-${V3_KEY1:-}}"
V3_KEY2="${4:-${V3_KEY2:-}}"
V3_KEY3="${5:-${V3_KEY3:-}}"
V3_KEY4="${6:-${V3_KEY4:-}}"

if [[ -z "$V2_KEY1" ]]; then
  read -rp "Enter API key for v2-1 (version2): " V2_KEY1
fi
if [[ -z "$V2_KEY2" ]]; then
  read -rp "Enter API key for v2-2 (version2): " V2_KEY2
fi
if [[ -z "$V3_KEY1" ]]; then
  read -rp "Enter API key for v3-1 (version3): " V3_KEY1
fi
if [[ -z "$V3_KEY2" ]]; then
  read -rp "Enter API key for v3-2 (version3): " V3_KEY2
fi
if [[ -z "$V3_KEY3" ]]; then
  read -rp "Enter API key for v3-3 (version3): " V3_KEY3
fi
if [[ -z "$V3_KEY4" ]]; then
  read -rp "Enter API key for v3-4 (version3): " V3_KEY4
fi

cleanup() {
  echo ""
  echo "Stopping bots..."
  kill "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" "${PID5:-}" "${PID6:-}" 2>/dev/null || true
  wait "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" "${PID5:-}" "${PID6:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting 2x version2 and 4x version3 against $SERVER..."

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY1" \
  2>&1 | sed -u 's/^/[v2-1] /' &
PID1=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY2" \
  2>&1 | sed -u 's/^/[v2-2] /' &
PID2=$!

"$PYTHON" "$SCRIPT_DIR/version3/main.py" --server "$SERVER" --api-key "$V3_KEY1" \
  2>&1 | sed -u 's/^/[v3-1] /' &
PID3=$!

"$PYTHON" "$SCRIPT_DIR/version3/main.py" --server "$SERVER" --api-key "$V3_KEY2" \
  2>&1 | sed -u 's/^/[v3-2] /' &
PID4=$!

"$PYTHON" "$SCRIPT_DIR/version3/main.py" --server "$SERVER" --api-key "$V3_KEY3" \
  2>&1 | sed -u 's/^/[v3-3] /' &
PID5=$!

"$PYTHON" "$SCRIPT_DIR/version3/main.py" --server "$SERVER" --api-key "$V3_KEY4" \
  2>&1 | sed -u 's/^/[v3-4] /' &
PID6=$!

wait "$PID1" "$PID2" "$PID3" "$PID4" "$PID5" "$PID6"
