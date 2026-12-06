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
MEMORY_DIR="$ROOT_DIR/scriptrunners/memory"
KEYS_FILE="$ROOT_DIR/scriptrunners/teams_20_v9.json"
mkdir -p "$LOG_DIR" "$MAP_DIR" "$MEMORY_DIR"

# Requested defaults: 10s auction, 500ms cooldown, 500 ticks, 1000ms (1s) per tick
AUCTION_SEC=10
BID_COOLDOWN_MS=500
TICKS=500
TICK_MS=1000

MAP_SOURCE="unbiased"        # unbiased | harti
ARCHETYPE="random"           # unbiased_map_gen.py archetype
MAP_MOD="noi"                # harti/generare.py mod: noi | colegi | dragon | mix
MARFA="aleator"              # harti/generare.py marfa: aleator | natural | <float>
SEED="$(( (RANDOM % 9000) + 1000 ))"
MATCH_NR=1
AUTO_EXIT=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --admin-secret) ADMIN_SECRET="$2"; shift 2 ;;
    --source) MAP_SOURCE="$2"; shift 2 ;;
    --archetype) ARCHETYPE="$2"; shift 2 ;;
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
      echo "Usage: bash scriptrunners/run_20p_v9.sh [options]"
      echo "  --source <unbiased|harti>       Map generator source (default: unbiased)"
      echo "  --archetype <name|random>       Archetype for unbiased_map_gen.py (default: random)"
      echo "  --mod <noi|colegi|dragon|mix>   Mode for harti/generare.py (default: noi)"
      echo "  --marfa <aleator|natural|float> Supply ratio mode for harti/generare.py (default: aleator)"
      echo "  --seed <int>                    Map RNG seed"
      echo "  --ticks <int>                   Playing ticks (default: 500)"
      echo "  --tick-ms <int>                 Tick interval ms (default: 1000)"
      echo "  --auction-sec <int>             Auction round seconds (default: 10)"
      echo "  --bid-cooldown-ms <int>         Auction bid cooldown ms (default: 500)"
      echo "  --server <url>                  Server URL (default: http://localhost:8080)"
      echo "  --admin-secret <secret>         Admin secret (default: changeme-local)"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

TS="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/v9_20p_${TS}.log"
ln -sfn "$LOG_FILE" "$LOG_DIR/latest_20p_v9.log"
exec > >(tee -a "$LOG_FILE") 2>&1

# Wipe persistent bot memory on every run so each match starts completely fresh
rm -f \
  "$MEMORY_DIR"/cockson_*.json \
  "$MEMORY_DIR"/dragon_*.json \
  "$MEMORY_DIR"/benjamin_v*.json \
  "$ROOT_DIR"/benjamin/version*/benjamin_state.json \
  "$ROOT_DIR"/benjamin/version*/*/benjamin_state.json
echo "Wiped runner memory files in $MEMORY_DIR"

PIDS=()
cleanup() {
  echo ""
  echo "Stopping all 20 bots..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  for pid in "${PIDS[@]:-}"; do
    wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

# 20 bots (40 stores):
#   Dragon (4): v17, v9, v8, v7
#   Benjamin (5): v11, v10, v9, v8, v7
#   Cockson (4): v11, v10, v9, v8
#   Personas (7): dragon/trainer/personas
TEAM_LIST=(
  "benjamin-v9"
  "benjamin-v8"
  "benjamin-v7"
  "benjamin-v10"
  "cockson-v8"
  "cockson-v9"
  "cockson-v10"
  "dragon-v9"
  "dragon-v8"
  "dragon-v7"
  "p-allin-top"
  "p-ultra-sniper"
  "p-supply-hog"
  "p-patient-top"
  "p-overbidder"
  "p-early-grabber"
  "benjamin-v11"
  "p-two-mid"
  "cockson-v11"
  "dragon-v17"
)
TEAM_NAMES_CSV="$(IFS=,; echo "${TEAM_LIST[*]}")"
NUM_PLAYERS="${#TEAM_LIST[@]}"

echo "================================================================"
echo " 20-Bot v9 Match (40 Stores)"
echo " Roster: Benjamin(v11,v10,v9,v8,v7) | Cockson(v11,v10,v9,v8) | Dragon(v17,v9,v8,v7) | 7 Personas"
echo " Config: AUCTION=${AUCTION_SEC}s | COOLDOWN=${BID_COOLDOWN_MS}ms | TICKS=${TICKS} | TICK_MS=${TICK_MS}ms"
echo " Map:    source=${MAP_SOURCE} | seed=${SEED}"
echo " Log:    ${LOG_FILE}"
echo "================================================================"

if [[ -n "${CUSTOM_MAP_ZIP:-}" && -f "${CUSTOM_MAP_ZIP}" ]]; then
  MAP_ZIP="$CUSTOM_MAP_ZIP"
  echo "1/4 Using custom map -> $MAP_ZIP..."
elif [[ "$MAP_SOURCE" == "unbiased" ]]; then
  MAP_ZIP="$MAP_DIR/v9_unbiased_${ARCHETYPE}_seed${SEED}.zip"
  echo "1/4 Generating map via scriptrunners/unbiased_map_gen.py -> $MAP_ZIP..."
  python3 "$ROOT_DIR/scriptrunners/unbiased_map_gen.py" \
    --archetype "$ARCHETYPE" \
    --seed "$SEED" \
    --players "$NUM_PLAYERS" \
    --stores-per-player 2 \
    --out "$MAP_ZIP"
else
  MAP_ZIP="$MAP_DIR/v9_harti_${MAP_MOD}_seed${SEED}_m${MATCH_NR}.zip"
  echo "1/4 Generating map via harti/generare.py (mod=${MAP_MOD}, marfa=${MARFA}) -> $MAP_ZIP..."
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

# Benjamin (v11, v10, v9, v8, v7)
launch_bot "benjamin-v9" "$PYTHON" -u "$ROOT_DIR/benjamin/version9/bot/main.py" --server "$SERVER" --api-key="${KEYS[0]}" --name "${TEAM_LIST[0]}" --playing-ticks "$TICKS" --state-file "$MEMORY_DIR/benjamin_v9.json"
launch_bot "benjamin-v8" python3 -u "$ROOT_DIR/benjamin/version8/main.py" --server "$SERVER" --api-key="${KEYS[1]}" --name "${TEAM_LIST[1]}" --playing-ticks "$TICKS" --state-file "$MEMORY_DIR/benjamin_v8.json"
launch_bot "benjamin-v7" "$PYTHON" -u "$ROOT_DIR/benjamin/version7/main.py" --server "$SERVER" --api-key="${KEYS[2]}" --name "${TEAM_LIST[2]}"
launch_bot "benjamin-v10" "$PYTHON" -u "$ROOT_DIR/benjamin/version10/main.py" --server "$SERVER" --api-key="${KEYS[3]}" --name "${TEAM_LIST[3]}" --playing-ticks "$TICKS" --state-file "$MEMORY_DIR/benjamin_v10.json"
launch_bot "benjamin-v11" "$PYTHON" -u "$ROOT_DIR/benjamin/version11/main.py" --server "$SERVER" --api-key="${KEYS[16]}" --name "${TEAM_LIST[16]}" --playing-ticks "$TICKS" --state-file "$MEMORY_DIR/benjamin_v11.json"

# Cockson (v11, v10, v9, v8)
launch_bot "cockson-v8" "$PYTHON" -u "$ROOT_DIR/Cockson/v8/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[4]}" --playing-ticks "$TICKS"
launch_bot "cockson-v9" "$PYTHON" -u "$ROOT_DIR/Cockson/v9/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[5]}" --playing-ticks "$TICKS"
launch_bot "cockson-v10" "$PYTHON" -u "$ROOT_DIR/Cockson/v10/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[6]}" --playing-ticks "$TICKS" --memory "$MEMORY_DIR/cockson_v10.json"
launch_bot "cockson-v11" "$PYTHON" -u "$ROOT_DIR/Cockson/v11/pybot/bot.py" --server "$SERVER" --api-key="${KEYS[18]}" --playing-ticks "$TICKS" --memory "$MEMORY_DIR/cockson_v11.json"

# Dragon (v17, v9, v8, v7)
launch_bot "dragon-v9" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v9/bot.py" --server "$SERVER" --api-key="${KEYS[7]}" --playing-ticks "$TICKS" --memory "$MEMORY_DIR/dragon_v9.json"
launch_bot "dragon-v8" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v8/bot.py" --server "$SERVER" --api-key="${KEYS[8]}" --playing-ticks "$TICKS" --memory "$MEMORY_DIR/dragon_v8.json"
launch_bot "dragon-v7" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v7/bot.py" --server "$SERVER" --api-key="${KEYS[9]}" --playing-ticks "$TICKS" --memory "$MEMORY_DIR/dragon_v7.json"
launch_bot "dragon-v17" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v17/bot.py" --server "$SERVER" --api-key="${KEYS[19]}" --playing-ticks "$TICKS" --memory "$MEMORY_DIR/dragon_v17.json"

# 7 Dragon Trainer Personas (index 16 is benjamin-v11)
PERSONA_SPECS=(
  "10:allin-top"
  "11:ultra-sniper"
  "12:supply-hog"
  "13:patient-top"
  "14:overbidder"
  "15:early-grabber"
  "17:two-mid"
)
for spec in "${PERSONA_SPECS[@]}"; do
  kidx="${spec%%:*}"
  pname="${spec#*:}"
  launch_bot "p-${pname}" "$PYTHON" -u "$ROOT_DIR/dragon/bot.py" \
    --server "$SERVER" --api-key="${KEYS[$kidx]}" --playing-ticks "$TICKS" \
    --params "$ROOT_DIR/dragon/trainer/personas/${pname}.json" --memory=""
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
