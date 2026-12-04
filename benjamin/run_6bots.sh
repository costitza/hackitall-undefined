#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python"
SERVER="${SERVER:-http://localhost:8080}"

V2_KEY1="${1:-${V2_KEY1:-}}"
V2_KEY2="${2:-${V2_KEY2:-}}"
V2_KEY3="${3:-${V2_KEY3:-}}"
V2_KEY4="${4:-${V2_KEY4:-}}"
V2_KEY5="${5:-${V2_KEY5:-}}"
V2_KEY6="${6:-${V2_KEY6:-}}"

if [[ -z "$V2_KEY1" ]]; then
  read -rp "Enter API key for v2-1 (version2): " V2_KEY1
fi
if [[ -z "$V2_KEY2" ]]; then
  read -rp "Enter API key for v2-2 (version2): " V2_KEY2
fi
if [[ -z "$V2_KEY3" ]]; then
  read -rp "Enter API key for v2-3 (version2): " V2_KEY3
fi
if [[ -z "$V2_KEY4" ]]; then
  read -rp "Enter API key for v2-4 (version2): " V2_KEY4
fi
if [[ -z "$V2_KEY5" ]]; then
  read -rp "Enter API key for v2-5 (version2): " V2_KEY5
fi
if [[ -z "$V2_KEY6" ]]; then
  read -rp "Enter API key for v2-6 (version2): " V2_KEY6
fi

cleanup() {
  echo ""
  echo "Stopping bots..."
  kill "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" "${PID5:-}" "${PID6:-}" 2>/dev/null || true
  wait "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" "${PID5:-}" "${PID6:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting 6x version2 against $SERVER..."

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY1" \
  2>&1 | sed -u 's/^/[v2-1] /' &
PID1=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY2" \
  2>&1 | sed -u 's/^/[v2-2] /' &
PID2=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY3" \
  2>&1 | sed -u 's/^/[v2-3] /' &
PID3=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY4" \
  2>&1 | sed -u 's/^/[v2-4] /' &
PID4=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY5" \
  2>&1 | sed -u 's/^/[v2-5] /' &
PID5=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY6" \
  2>&1 | sed -u 's/^/[v2-6] /' &
PID6=$!

wait "$PID1" "$PID2" "$PID3" "$PID4" "$PID5" "$PID6"
