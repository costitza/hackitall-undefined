#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT_DIR/benjamin/.venv/bin/python"
SERVER="${SERVER:-http://localhost:8080}"

if [[ "${1:-}" == "--local" ]]; then
  V4_KEY="alpha-key-0000000100000000000000"
  V3_KEY="beta-key-00000000200000000000000"
  DRAGON_KEY="gamma-key-0000000300000000000000"
  COCKSON_KEY="delta-key-0000000400000000000000"
else
  V4_KEY="${1:-${V4_KEY:-}}"
  V3_KEY="${2:-${V3_KEY:-}}"
  DRAGON_KEY="${3:-${DRAGON_KEY:-}}"
  COCKSON_KEY="${4:-${COCKSON_KEY:-}}"
fi

if [[ -z "$V4_KEY" ]]; then
  read -rp "Enter API key for [v4] (benjamin/version4): " V4_KEY
fi
if [[ -z "$V3_KEY" ]]; then
  read -rp "Enter API key for [v3] (benjamin/version3): " V3_KEY
fi
if [[ -z "$DRAGON_KEY" ]]; then
  read -rp "Enter API key for [dragon] (dragon/bot.py): " DRAGON_KEY
fi
if [[ -z "$COCKSON_KEY" ]]; then
  read -rp "Enter API key for [cockson] (Cockson/pybot): " COCKSON_KEY
fi

cleanup() {
  echo ""
  echo "Stopping all 4 bots..."
  kill "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" 2>/dev/null || true
  wait "${PID1:-}" "${PID2:-}" "${PID3:-}" "${PID4:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting comparison: [v4], [v3], [dragon], [cockson] against $SERVER..."

set_display_name() {
  local key="$1"
  local name="$2"
  curl -sf -X PUT "$SERVER/teams/me" \
    -H "X-Api-Key: $key" \
    -H "Content-Type: application/json" \
    -d "{\"displayName\":\"$name\"}" >/dev/null 2>&1 || true
}

set_display_name "$V4_KEY" "v4"
set_display_name "$V3_KEY" "v3"
set_display_name "$DRAGON_KEY" "dragon"
set_display_name "$COCKSON_KEY" "cockson"

"$PYTHON" -u "$ROOT_DIR/benjamin/version4/main.py" --server "$SERVER" --api-key "$V4_KEY" \
  2>&1 | sed -u 's/^/[v4]      /' &
PID1=$!

"$PYTHON" -u "$ROOT_DIR/benjamin/version3/main.py" --server "$SERVER" --api-key "$V3_KEY" \
  2>&1 | sed -u 's/^/[v3]      /' &
PID2=$!

"$PYTHON" -u "$ROOT_DIR/dragon/bot.py" --server "$SERVER" --api-key "$DRAGON_KEY" \
  2>&1 | sed -u 's/^/[dragon]  /' &
PID3=$!

"$PYTHON" -u "$ROOT_DIR/Cockson/v3/cockson_v1/bot.py" --server "$SERVER" --api-key="$COCKSON_KEY" \
  2>&1 | sed -u 's/^/[cockson] /' &
PID4=$!

wait "$PID1" "$PID2" "$PID3" "$PID4"
