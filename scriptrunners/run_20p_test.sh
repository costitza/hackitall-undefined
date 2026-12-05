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
TICKS=500
TICK_MS=500
AUCTION_SEC=5
BID_COOLDOWN_MS=500
FILL_20=1
AUTO_EXIT=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --seed) SEED="$2"; shift 2 ;;
    --ticks) TICKS="$2"; shift 2 ;;
    --tick-ms) TICK_MS="$2"; shift 2 ;;
    --auction-sec) AUCTION_SEC="$2"; shift 2 ;;
    --bid-cooldown-ms) BID_COOLDOWN_MS="$2"; shift 2 ;;
    --no-fill) FILL_20=0; shift ;;
    --auto-exit) AUTO_EXIT=1; shift ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_20p_test.sh [--seed N] [--ticks 500] [--tick-ms 500] [--auction-sec 5] [--bid-cooldown-ms 500] [--no-fill] [--auto-exit]"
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

TEAM_LIST=(
  "benjamin-v7" "benjamin-v7-2"
  "benjamin-v6" "benjamin-v6-2"
  "benjamin-v5" "benjamin-v5-2"
  "cockson-v6" "cockson-v6-2"
  "cockson-v5" "cockson-v5-2"
  "cockson-v3" "cockson-v3-2"
  "cockson-OG" "cockson-OG-2"
  "dragon-v8" "dragon-v8-2"
  "dragon-v7" "dragon-v7-2"
  "dragon-v6" "dragon-v6-2"
)
TEAM_NAMES_CSV="$(IFS=,; echo "${TEAM_LIST[*]}")"

SETUP_ARGS=(setup-game --server "$SERVER" --admin-secret "$ADMIN_SECRET" --keys-out "$KEYS_FILE" --ticks "$TICKS" --tick-ms "$TICK_MS" --auction-sec "$AUCTION_SEC" --bid-cooldown-ms "$BID_COOLDOWN_MS" --team-names "$TEAM_NAMES_CSV")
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

echo "2/3 Assigning explicit bot names & connecting bots..."
for i in $(seq 0 19); do
  set_display_name "${KEYS[$i]}" "${TEAM_LIST[$i]}"
done

# 4 main logged bots: benjamin-v7 (0), benjamin-v6 (2), cockson-v6 (6), dragon-v8 (14)
"$PYTHON" -u "$ROOT_DIR/benjamin/version7/main.py" --server "$SERVER" --api-key="${KEYS[0]}" --name "${TEAM_LIST[0]}" \
  2>&1 | sed -u 's/^/[benjamin-v7] /' &
PIDS+=($!)

"$PYTHON" -u "$ROOT_DIR/benjamin/version6/main.py" --server "$SERVER" --api-key="${KEYS[2]}" --name "${TEAM_LIST[2]}" \
  2>&1 | sed -u 's/^/[benjamin-v6] /' &
PIDS+=($!)

"$PYTHON" -u "$ROOT_DIR/Cockson/v6/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[6]}" \
  2>&1 | sed -u 's/^/[cockson-v6]  /' &
PIDS+=($!)

"$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v8/bot.py" --server "$SERVER" --api-key="${KEYS[14]}" \
  2>&1 | sed -u 's/^/[dragon-v8]   /' &
PIDS+=($!)

if [[ "$FILL_20" -eq 1 ]]; then
  "$PYTHON" -u "$ROOT_DIR/benjamin/version7/main.py" --server "$SERVER" --api-key="${KEYS[1]}" --name "${TEAM_LIST[1]}" \
    >/dev/null 2>&1 &
  PIDS+=($!)
  "$PYTHON" -u "$ROOT_DIR/benjamin/version6/main.py" --server "$SERVER" --api-key="${KEYS[3]}" --name "${TEAM_LIST[3]}" \
    >/dev/null 2>&1 &
  PIDS+=($!)
  for i in 4 5; do
    "$PYTHON" -u "$ROOT_DIR/benjamin/version5/main.py" --server "$SERVER" --api-key="${KEYS[$i]}" --name "${TEAM_LIST[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  "$PYTHON" -u "$ROOT_DIR/Cockson/v6/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[7]}" \
    >/dev/null 2>&1 &
  PIDS+=($!)
  for i in 8 9; do
    "$PYTHON" -u "$ROOT_DIR/Cockson/v5/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  for i in 10 11; do
    "$PYTHON" -u "$ROOT_DIR/Cockson/v3/cockson_v1/bot.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  for i in 12 13; do
    "$PYTHON" -u "$ROOT_DIR/Cockson/OG/cockson_v1/bot.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v8/bot.py" --server "$SERVER" --api-key="${KEYS[15]}" \
    >/dev/null 2>&1 &
  PIDS+=($!)
  for i in 16 17; do
    "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v7/bot.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  for i in 18 19; do
    "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v6/bot.py" --server "$SERVER" --api-key="${KEYS[$i]}" \
      >/dev/null 2>&1 &
    PIDS+=($!)
  done
  echo "    Connected 20 bots (2 each): benjamin v7/v6/v5, cockson v6/v5/v3/OG, dragon v8/v7/v6."
else
  echo "    Connected 4 main bots (--no-fill)."
fi

sleep 4
echo "3/3 Starting auction for gameId=$GAME_ID..."
curl -sf -X POST "$SERVER/admin/game/$GAME_ID/start-auction" \
  -H "X-Admin-Secret: $ADMIN_SECRET" >/dev/null

echo "Game running! Log: $LOG_FILE | Press Ctrl+C to stop all bots."
if [[ "$AUTO_EXIT" -eq 1 ]]; then
  while ! grep -q "Game finished!" "$LOG_FILE" 2>/dev/null; do
    sleep 2
  done
  sleep 2
  echo "Game finished detected in $LOG_FILE; exiting."
else
  wait
fi
