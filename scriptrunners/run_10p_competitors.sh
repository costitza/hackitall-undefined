#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-$ROOT_DIR/benjamin/.venv/bin/python}"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="python3"
fi

SERVER="${SERVER:-http://localhost:8080}"
ADMIN_SECRET="${ADMIN_SECRET:-changeme-local}"
LOG_DIR="$ROOT_DIR/scriptrunners/logs"
MAP_DIR="$ROOT_DIR/scriptrunners/generated_maps"
KEYS_FILE="$ROOT_DIR/scriptrunners/teams_10_competitors.json"
mkdir -p "$LOG_DIR" "$MAP_DIR"

AUCTION_SEC=10
BID_COOLDOWN_MS=500
TICKS=500
TICK_MS=500
MAP_MOD="noi"
MARFA="aleator"
SEED="$(( (RANDOM % 9000) + 1000 ))"
MATCH_NR=1
AUTO_EXIT=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --admin-secret) ADMIN_SECRET="$2"; shift 2 ;;
    --mod) MAP_MOD="$2"; shift 2 ;;
    --marfa) MARFA="$2"; shift 2 ;;
    --seed) SEED="$2"; shift 2 ;;
    --match-nr) MATCH_NR="$2"; shift 2 ;;
    --ticks) TICKS="$2"; shift 2 ;;
    --tick-ms) TICK_MS="$2"; shift 2 ;;
    --auction-sec) AUCTION_SEC="$2"; shift 2 ;;
    --bid-cooldown-ms) BID_COOLDOWN_MS="$2"; shift 2 ;;
    --no-auto-exit) AUTO_EXIT=0; shift ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_10p_competitors.sh [options]"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

TS="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/comp_10p_${TS}.log"
ln -sfn "$LOG_FILE" "$LOG_DIR/latest_10p_comp.log"
exec > >(tee -a "$LOG_FILE") 2>&1

PIDS=()
cleanup() {
  echo ""
  echo "Stopping all 10 bots..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  for pid in "${PIDS[@]:-}"; do
    wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

# 13 strong distinct variants + 7 distinct new competitors = 20 unique bots (40 stores)
TEAM_LIST=(
  "benjamin-v8"
  "benjamin-v7"
  "benjamin-v6"
  "benjamin-v5"
  "cockson-v7"
  "cockson-v6"
  "cockson-v5"
  "cockson-v4"
  "cockson-OG"
  "dragon-v8"
  "dragon-v7"
  "dragon-v6"
  "dragon-v4"
  "warren"
  "blitz"
  "cartel"
  "shark"
  "subsidizer"
  "surfer"
  "vulture"
)
TEAM_NAMES_CSV="$(IFS=,; echo "${TEAM_LIST[*]}")"
NUM_PLAYERS="${#TEAM_LIST[@]}"

echo "================================================================"
echo " 10-Bot Diverse Match (benjamin-v8, cockson-v7, dragon-v8 + 7 Competitors)"
echo " Config: AUCTION=${AUCTION_SEC}s | COOLDOWN=${BID_COOLDOWN_MS}ms | TICKS=${TICKS} | TICK_MS=${TICK_MS}ms"
echo " Log:    ${LOG_FILE}"
echo "================================================================"

if [[ -n "${CUSTOM_MAP_ZIP:-}" && -f "${CUSTOM_MAP_ZIP}" ]]; then
  MAP_ZIP="$CUSTOM_MAP_ZIP"
  echo "1/4 Using custom map -> $MAP_ZIP..."
else
  MAP_ZIP="$MAP_DIR/comp10_${MAP_MOD}_seed${SEED}_m${MATCH_NR}.zip"
  echo "1/4 Generating map via harti/generare.py -> $MAP_ZIP..."
  python3 - "$ROOT_DIR" "$SEED" "$MATCH_NR" "$NUM_PLAYERS" "$MAP_MOD" "$MARFA" "$MAP_ZIP" <<'PY'
import sys
from pathlib import Path

root_dir, seed, nr, n_echipe, mod, marfa, out_zip = (
    sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), sys.argv[5], sys.argv[6], sys.argv[7]
)
sys.path.insert(0, root_dir)
from harti.generare import harta_pentru_meci, harta_zip

tip, harta = harta_pentru_meci(seed, nr, n_echipe, mod=mod, marfa=marfa)
Path(out_zip).write_bytes(harta_zip(harta))
print(f"Generated harti map: tip={tip} | stores={len(harta['stores'])} | zones={len(harta['zones'])} | suppliers={len(harta['suppliers'])} | marfa={harta['marfa']:.3f}")
PY
fi

echo "2/4 Uploading map & initializing ${NUM_PLAYERS}-player game on $SERVER..."
SETUP_OUT="$(python3 "$ROOT_DIR/scriptrunners/spice_map_tool.py" setup-game \
  --server "$SERVER" \
  --admin-secret "$ADMIN_SECRET" \
  --map-zip "$MAP_ZIP" \
  --players "$NUM_PLAYERS" \
  --keys-out "$KEYS_FILE" \
  --ticks "$TICKS" \
  --tick-ms "$TICK_MS" \
  --auction-sec "$AUCTION_SEC" \
  --bid-cooldown-ms "$BID_COOLDOWN_MS" \
  --team-names "$TEAM_NAMES_CSV")"
echo "$SETUP_OUT"

GAME_ID="$(echo "$SETUP_OUT" | sed -n 's/.*gameId=\([0-9][0-9]*\).*/\1/p' | tail -n1)"
if [[ -z "$GAME_ID" ]]; then
  echo "Failed to parse gameId from setup output" >&2
  exit 1
fi

mapfile -t KEYS < <(python3 -c "import json; d=json.load(open('$KEYS_FILE')); print('\n'.join(t['apiKey'] for t in d))")

set_display_name() {
  curl -sf -X PUT "$SERVER/teams/me" \
    -H "X-Api-Key: $1" \
    -H "Content-Type: application/json" \
    -d "{\"displayName\":\"$2\"}" >/dev/null || true
}

echo "3/4 Setting display names & launching all ${NUM_PLAYERS} bots..."
for i in $(seq 0 $((NUM_PLAYERS - 1))); do
  set_display_name "${KEYS[$i]}" "${TEAM_LIST[$i]}"
done

launch_bot() {
  local tag="$1"
  shift
  "$@" 2>&1 | sed -u "s/^/[${tag}] /" &
  PIDS+=($!)
}

# Benjamin (v8, v7, v6, v5)
launch_bot "benjamin-v8" python3 -u "$ROOT_DIR/benjamin/version8/main.py" --server "$SERVER" --api-key="${KEYS[0]}" --name "${TEAM_LIST[0]}" --playing-ticks "$TICKS"
launch_bot "benjamin-v7" "$PYTHON" -u "$ROOT_DIR/benjamin/version7/main.py" --server "$SERVER" --api-key="${KEYS[1]}" --name "${TEAM_LIST[1]}"
launch_bot "benjamin-v6" "$PYTHON" -u "$ROOT_DIR/benjamin/version6/main.py" --server "$SERVER" --api-key="${KEYS[2]}" --name "${TEAM_LIST[2]}"
launch_bot "benjamin-v5" "$PYTHON" -u "$ROOT_DIR/benjamin/version5/main.py" --server "$SERVER" --api-key="${KEYS[3]}" --name "${TEAM_LIST[3]}"

# Cockson (v7, v6, v5, v4, OG)
launch_bot "cockson-v7" "$PYTHON" -u "$ROOT_DIR/Cockson/v7/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[4]}"
launch_bot "cockson-v6" "$PYTHON" -u "$ROOT_DIR/Cockson/v6/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[5]}"
launch_bot "cockson-v5" "$PYTHON" -u "$ROOT_DIR/Cockson/v5/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[6]}"
launch_bot "cockson-v4" "$PYTHON" -u "$ROOT_DIR/Cockson/v4/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[7]}"
launch_bot "cockson-OG" "$PYTHON" -u "$ROOT_DIR/Cockson/OG/cockson_v1/bot.py" --server "$SERVER" --api-key="${KEYS[8]}"

# Dragon (v8, v7, v6, v4)
launch_bot "dragon-v8" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v8/bot.py" --server "$SERVER" --api-key="${KEYS[9]}"
launch_bot "dragon-v7" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v7/bot.py" --server "$SERVER" --api-key="${KEYS[10]}"
launch_bot "dragon-v6" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v6/bot.py" --server "$SERVER" --api-key="${KEYS[11]}"
launch_bot "dragon-v4" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v4/bot.py" --server "$SERVER" --api-key="${KEYS[12]}"

# 7 diverse new competitors
for idx in $(seq 13 19); do
  bname="${TEAM_LIST[$idx]}"
  launch_bot "$bname" python3 -u "$ROOT_DIR/competitors/run_bot.py" --bot "$bname" --server "$SERVER" --api-key="${KEYS[$idx]}" --name "$bname"
done

sleep 4
echo "4/4 Starting auction for gameId=$GAME_ID..."
curl -sf -X POST "$SERVER/admin/game/$GAME_ID/start-auction" \
  -H "X-Admin-Secret: $ADMIN_SECRET" >/dev/null

echo "Game running! Waiting for completion..."
if [[ "$AUTO_EXIT" -eq 1 ]]; then
  while ! grep -q "Game finished!" "$LOG_FILE" 2>/dev/null; do
    sleep 2
  done
  sleep 2
  echo "Game finished! Full log saved to $LOG_FILE"
else
  wait
fi
