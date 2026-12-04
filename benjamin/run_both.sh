#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$SCRIPT_DIR/.venv/bin/python"
SERVER="${SERVER:-http://localhost:8080}"

ALPHA_KEY="${1:-${ALPHA_KEY:-}}"
BETA_KEY="${2:-${BETA_KEY:-}}"

if [[ -z "$ALPHA_KEY" ]]; then
  read -rp "Enter Team Alpha API key (version1): " ALPHA_KEY
fi
if [[ -z "$BETA_KEY" ]]; then
  read -rp "Enter Team Beta API key (version2): " BETA_KEY
fi

cleanup() {
  echo ""
  echo "Stopping bots..."
  kill "${PID1:-}" "${PID2:-}" 2>/dev/null || true
  wait "${PID1:-}" "${PID2:-}" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

echo "Starting version1 (Team Alpha) and version2 (Team Beta) against $SERVER..."

"$PYTHON" "$SCRIPT_DIR/version1/main.py" --server "$SERVER" --api-key "$ALPHA_KEY" \
  2>&1 | sed -u 's/^/[v1-alpha] /' &
PID1=$!

"$PYTHON" "$SCRIPT_DIR/version2/main.py" --server "$SERVER" --api-key "$BETA_KEY" \
  2>&1 | sed -u 's/^/[v2-beta]  /' &
PID2=$!

wait "$PID1" "$PID2"
