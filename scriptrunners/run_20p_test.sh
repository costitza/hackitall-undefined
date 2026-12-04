#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$ROOT_DIR/benjamin/.venv/bin/python"
SERVER="${SERVER:-http://localhost:8080}"
ADMIN_SECRET="${ADMIN_SECRET:-changeme-local}"
KEYS_FILE="$ROOT_DIR/scriptrunners/teams_20.json"
LOG_DIR="$ROOT_DIR/scriptrunners/logs"
mkdir -p "$LOG_DIR"
LOG_FILE="$LOG_DIR/run_$(date +%Y%m%d_%H%M%S).log"
ln -sfn "$LOG_FILE" "$LOG_DIR/latest.log"

# Mirror all script + bot output to both terminal and log file
exec > >(tee -a "$LOG_FILE") 2>&1
echo "Logging to: $LOG_FILE (symlink: $LOG_DIR/latest.log)"

SEED=""
TICKS=50
FILL_20=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --seed) SEED="$2"; shift 2 ;;
    --ticks) TICKS="$2"; shift 2 ;;
    --no-fill) FILL_20=0; shift ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_20p_test.sh [--seed N] [--ticks 50] [--no-fill]"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

PIDS=()
cleanup() {
  echo ""
  echo "Stopping all bots..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  for pid in "${PIDS[@]:-}"; do
    wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

SETUP_ARGS=(setup-game --server "$SERVER" --admin-secret "$ADMIN_SECRET" --keys-out "$KEYS_FILE" --ticks "$TICKS")
if [[ -n "$SEED" ]]; then
  SETUP_ARGS+=(--seed "$SEED")
fi

echo "1/3 Setting up 40-store map & 20 teams on $SERVER..."
SETUP_OUT="$(python3 "$ROOT_DIR/scriptrunners/spice_map_tool.py" "${SETUP_ARGS[@]}")"
echo "$SETUP_OUT"
GAME_ID="$(echo "$SETUP_OUT" | sed -n 's/.*gameId=\([0-9][0-9]*\).*/\1/p' | tail -n1)"
if [[ -z "$GAME_ID" ]]; then
  echo "Failed to parse gameId from setup output" >&2
  exit 1
fi

mapfile -t KEYS < <(python3 -c "import json; d=json.load(open('$KEYS_FILE')); print('\n'.join(t['apiKey'] for t in d))")

set_display_name() {
  local code
  code="$(curl -s -o /dev/null -w "%{http_code}" -X PUT "$SERVER/teams/me" \
    -H "X-Api-Key: $1" \
    -H "Content-Type: application/json" \
    -d "{\"displayName\":\"$2\"}")"
  if [[ "$code" != "200" ]]; then
    echo "WARN: set_display_name '$2' returned HTTP $code" >&2
  fi
}

echo "2/3 Assigning exact bot names & connecting bots..."
# Pass 1: free any previously claimed names
for i in $(seq 0 19); do
  set_display_name "${KEYS[$i]}" "tmp-$$-$i"
done

# Pass 2: assign exact display names for main 4 bots
set_display_name "${KEYS[0]}" "v4"
set_display_name "${KEYS[1]}" "v3"
set_display_name "${KEYS[2]}" "dragon"
set_display_name "${KEYS[3]}" "cockson"

# Use --api-key=... so keys starting with '-' are never parsed as flags by argparse
"$PYTHON" -u "$ROOT_DIR/benjamin/version4/main.py" --server "$SERVER" --api-key="${KEYS[0]}" --name "v4" \
  2>&1 | sed -u 's/^/[v4]      /' &
PIDS+=($!)

"$PYTHON" -u "$ROOT_DIR/benjamin/version3/main.py" --server "$SERVER" --api-key="${KEYS[1]}" \
  2>&1 | sed -u 's/^/[v3]      /' &
PIDS+=($!)

"$PYTHON" -u "$ROOT_DIR/dragon/bot.py" --server "$SERVER" --api-key="${KEYS[2]}" \
  2>&1 | sed -u 's/^/[dragon]  /' &
PIDS+=($!)

"$PYTHON" -u "$ROOT_DIR/Cockson/v2/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[3]}" \
  2>&1 | sed -u 's/^/[cockson] /' &
PIDS+=($!)

if [[ "$FILL_20" -eq 1 ]]; then
  # 6x v4 clones (keys 4..9), 4x v3 clones (keys 10..13), 3x dragon clones (keys 14..16), 3x cockson clones (keys 17..19)
  for i in $(seq 4 9); do
    bname=$(printf "v4-c%02d" "$((i - 3))")
    set_display_name "${KEYS[$i]}" "$bname"
    "$PYTHON" -u "$ROOT_DIR/benjamin/version4/main.py" --server "$SERVER" --api-key="${KEYS[$i]}" --name "$bname" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  for i in $(seq 10 13); do
    bname=$(printf "v3-c%02d" "$((i - 9))")
    set_display_name "${KEYS[$i]}" "$bname"
    "$PYTHON" -u "$ROOT_DIR/benjamin/version3/main.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  for i in $(seq 14 16); do
    bname=$(printf "drg-c%02d" "$((i - 13))")
    set_display_name "${KEYS[$i]}" "$bname"
    "$PYTHON" -u "$ROOT_DIR/dragon/bot.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  for i in $(seq 17 19); do
    bname=$(printf "cck-c%02d" "$((i - 16))")
    set_display_name "${KEYS[$i]}" "$bname"
    "$PYTHON" -u "$ROOT_DIR/Cockson/v2/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  echo "    Connected 4 main bots + 16 named clones (7x v4, 5x v3, 4x dragon, 4x cockson)."
else
  echo "    Connected 4 main bots (--no-fill)."
fi

sleep 4
echo "3/3 Starting auction for gameId=$GAME_ID..."
curl -sf -X POST "$SERVER/admin/game/$GAME_ID/start-auction" \
  -H "X-Admin-Secret: $ADMIN_SECRET" >/dev/null

echo "Game running! Log: $LOG_FILE | Press Ctrl+C to stop all bots."
wait
