#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python"
SERVER="${SERVER:-http://localhost:8080}"

V1_KEY1="${1:-${V1_KEY1:-}}"
V1_KEY2="${2:-${V1_KEY2:-}}"
V2_KEY1="${3:-${V2_KEY1:-}}"
V2_KEY2="${4:-${V2_KEY2:-}}"

if [[ -z "$V1_KEY1" ]]; then
  read -rp "Enter API key for v1-1 (version1): " V1_KEY1
fi
if [[ -z "$V1_KEY2" ]]; then
  read -rp "Enter API key for v1-2 (version1): " V1_KEY2
fi
if [[ -z "$V2_KEY1" ]]; then
  read -rp "Enter API key for v2-1 (version2): " V2_KEY1
fi
if [[ -z "$V2_KEY2" ]]; then
  read -rp "Enter API key for v2-2 (version2): " V2_KEY2
fi

cleanup() {
  echo ""
  echo "Stopping bots..."
  kill "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" 2>/dev/null || true
  wait "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting 2x version1 and 2x version2 against $SERVER..."

"$PYTHON" "$SCRIPT_DIR/version1/main.py" --server "$SERVER" --api-key "$V1_KEY1" \
  2>&1 | sed -u 's/^/[v1-1] /' &
PID1=$!

"$PYTHON" "$SCRIPT_DIR/version1/main.py" --server "$SERVER" --api-key "$V1_KEY2" \
  2>&1 | sed -u 's/^/[v1-2] /' &
PID2=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY1" \
  2>&1 | sed -u 's/^/[v2-1] /' &
PID3=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$V2_KEY2" \
  2>&1 | sed -u 's/^/[v2-2] /' &
PID4=$!

wait "$PID1" "$PID2" "$PID3" "$PID4"
