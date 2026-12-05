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
KEYS_FILE="$ROOT_DIR/scriptrunners/teams_16_harti.json"
mkdir -p "$LOG_DIR" "$MAP_DIR"

# Defaults: 10s auction, 500ms rate limit, 500 ticks, harti/generare.py (mod=noi)
AUCTION_SEC=10
BID_COOLDOWN_MS=500
TICKS=500
TICK_MS=500
MAP_MOD="noi"       # noi | mix | colegi | dragon
MARFA="aleator"     # aleator | natural | <float>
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
      echo "Usage: bash scriptrunners/run_full_16v_harti.sh [options]"
      echo "  --mod <noi|mix|colegi|dragon>   Generator in harti/generare.py (default: noi)"
      echo "  --marfa <aleator|natural|float> Supply/demand ratio mode (default: aleator)"
      echo "  --seed <int>                    Tournament seed (default: random)"
      echo "  --match-nr <int>                Match number (default: 1)"
      echo "  --ticks <int>                   Playing ticks (default: 500)"
      echo "  --tick-ms <int>                 Tick interval ms (default: 500)"
      echo "  --auction-sec <int>             Auction round seconds (default: 10)"
      echo "  --bid-cooldown-ms <int>         Bid rate limit ms (default: 500)"
      echo "  --server <url>                  Server URL (default: http://localhost:8080)"
      echo "  --admin-secret <secret>         Admin secret (default: changeme-local)"
      echo "  --no-auto-exit                  Keep script attached until Ctrl+C"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

TS="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/full_16v_harti_${TS}.log"
ln -sfn "$LOG_FILE" "$LOG_DIR/latest_16v_harti.log"
exec > >(tee -a "$LOG_FILE") 2>&1

PIDS=()
cleanup() {
  echo ""
  echo "Stopping all 16 bots..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  for pid in "${PIDS[@]:-}"; do
    wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

# 16 relevant variants: 5 Benjamin (v4-v8), 6 Cockson (OG, v3-v7), 5 Dragon (v4-v8)
TEAM_LIST=(
  "benjamin-v8"
  "benjamin-v7"
  "benjamin-v6"
  "benjamin-v5"
  "benjamin-v4"
  "cockson-v7"
  "cockson-v6"
  "cockson-v5"
  "cockson-v4"
  "cockson-v3"
  "cockson-OG"
  "dragon-v8"
  "dragon-v7"
  "dragon-v6"
  "dragon-v5"
  "dragon-v4"
)
TEAM_NAMES_CSV="$(IFS=,; echo "${TEAM_LIST[*]}")"
NUM_PLAYERS="${#TEAM_LIST[@]}"

echo "================================================================"
echo " Full 16-Variant Run (Benjamin v4-v8 | Cockson OG,v3-v7 | Dragon v4-v8)"
echo " Config: AUCTION=${AUCTION_SEC}s | COOLDOWN=${BID_COOLDOWN_MS}ms | TICKS=${TICKS} | TICK_MS=${TICK_MS}ms"
echo " Map:    harti/generare.py mod=${MAP_MOD} | marfa=${MARFA} | seed=${SEED} | players=${NUM_PLAYERS}"
echo " Log:    ${LOG_FILE}"
echo "================================================================"

if [[ -n "${CUSTOM_MAP_ZIP:-}" && -f "${CUSTOM_MAP_ZIP}" ]]; then
  MAP_ZIP="$CUSTOM_MAP_ZIP"
  echo "1/4 Using custom map -> $MAP_ZIP..."
else
  MAP_ZIP="$MAP_DIR/harti_${MAP_MOD}_seed${SEED}_m${MATCH_NR}.zip"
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
  local code
  code="$(curl -s -o /dev/null -w "%{http_code}" -X PUT "$SERVER/teams/me" \
    -H "X-Api-Key: $1" \
    -H "Content-Type: application/json" \
    -d "{\"displayName\":\"$2\"}")"
  if [[ "$code" != "200" ]]; then
    echo "WARN: set_display_name '$2' returned HTTP $code" >&2
  fi
}

echo "3/4 Setting display names & launching all 16 bots..."
for i in $(seq 0 $((NUM_PLAYERS - 1))); do
  set_display_name "${KEYS[$i]}" "${TEAM_LIST[$i]}"
done

launch_bot() {
  local tag="$1"
  shift
  "$@" 2>&1 | sed -u "s/^/[${tag}] /" &
  PIDS+=($!)
}

# Benjamin (v8-v4)
launch_bot "benjamin-v8" python3 -u "$ROOT_DIR/benjamin/version8/main.py" --server "$SERVER" --api-key "${KEYS[0]}" --name "${TEAM_LIST[0]}" --playing-ticks "$TICKS"
launch_bot "benjamin-v7" "$PYTHON" -u "$ROOT_DIR/benjamin/version7/main.py" --server "$SERVER" --api-key "${KEYS[1]}" --name "${TEAM_LIST[1]}"
launch_bot "benjamin-v6" "$PYTHON" -u "$ROOT_DIR/benjamin/version6/main.py" --server "$SERVER" --api-key "${KEYS[2]}" --name "${TEAM_LIST[2]}"
launch_bot "benjamin-v5" "$PYTHON" -u "$ROOT_DIR/benjamin/version5/main.py" --server "$SERVER" --api-key "${KEYS[3]}" --name "${TEAM_LIST[3]}"
launch_bot "benjamin-v4" "$PYTHON" -u "$ROOT_DIR/benjamin/version4/main.py" --server "$SERVER" --api-key "${KEYS[4]}" --name "${TEAM_LIST[4]}"

# Cockson (v7 NEW!, v6, v5, v4, v3, OG)
launch_bot "cockson-v7" "$PYTHON" -u "$ROOT_DIR/Cockson/v7/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[5]}"
launch_bot "cockson-v6" "$PYTHON" -u "$ROOT_DIR/Cockson/v6/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[6]}"
launch_bot "cockson-v5" "$PYTHON" -u "$ROOT_DIR/Cockson/v5/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[7]}"
launch_bot "cockson-v4" "$PYTHON" -u "$ROOT_DIR/Cockson/v4/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[8]}"
launch_bot "cockson-v3" "$PYTHON" -u "$ROOT_DIR/Cockson/v3/cockson_v1/bot.py" --server "$SERVER" --api-key="${KEYS[9]}"
launch_bot "cockson-OG" "$PYTHON" -u "$ROOT_DIR/Cockson/OG/cockson_v1/bot.py" --server "$SERVER" --api-key="${KEYS[10]}"

# Dragon (v8-v4)
launch_bot "dragon-v8" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v8/bot.py" --server "$SERVER" --api-key="${KEYS[11]}"
launch_bot "dragon-v7" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v7/bot.py" --server "$SERVER" --api-key="${KEYS[12]}"
launch_bot "dragon-v6" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v6/bot.py" --server "$SERVER" --api-key="${KEYS[13]}"
launch_bot "dragon-v5" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v5/bot.py" --server "$SERVER" --api-key="${KEYS[14]}"
launch_bot "dragon-v4" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v4/bot.py" --server "$SERVER" --api-key="${KEYS[15]}"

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
