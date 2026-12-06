#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-$ROOT_DIR/benjamin/.venv/bin/python}"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="python3"
fi

# ================================================================
# Server & API Keys (fill in your keys below or pass --key-v* args)
# Leave a key empty ("") to skip launching that version.
# ================================================================
SERVER="${SERVER:-http://10.200.23.115:8081}"
TICKS="${TICKS:-500}"
ROUNDS="${ROUNDS:-2}"
ROUND_PAUSE_S="${ROUND_PAUSE_S:-3}"
NAME_FLAG=""   # Empty keeps server-assigned team display name (same as --name "")
WIPE_MEMORY=1

KEY_V11="${KEY_V11:-N8wiPvF3AwctQFrN_Y92TSYzFVOkV_-kHUrf5vj9mq4}"
KEY_V10="${KEY_V10:-VYsUwaavmD9a5_sla15j9EWpIirI2tZjidT_-pIE1v0}"
KEY_V9="${KEY_V9:-_jdnjU-YRKbQcTC1PoAMNsgnGIjRK6lNDcC-Eqv69ws}"
KEY_V8="${KEY_V8:-KHsECCPon98YSMDOr1er2iIUor0XYSxfQJNuKP1s_KM}"
KEY_V7="${KEY_V7:-oQZY24cwLeBkJUt7DIOonDicvEY8ZiYnQEDdF3dZr48}"

KEY_CCK_V12="${KEY_CCK_V12:-IKGSwl_XvH1ka3Vl9oAcdM6BTNS9zm_mQDia-cwtuHg}"
KEY_CCK_V14="${KEY_CCK_V14:-WEG3CLIGsaAcGWhlcDNWMTBuTbc86dUMfxUu0hXF3oQ}"
KEY_CCK_V9="${KEY_CCK_V9:-EDabvQZPl5WcnK18fL9l6EYec-mdpAj5NpoKc_72jEI}"
KEY_CCK_V8="${KEY_CCK_V8:-sqVc_J2zPhw9yk8i_I1MwPl5fQoUSfYK8mlqNI4U8JY}"
KEY_CCK_V7="${KEY_CCK_V7:-vv6a6PDnG7kRp2OYEDTLN0GQrRQ40MR_5kO_aOTYYsg}"

KEY_ANDREI="${KEY_ANDREI:-SVzgJZBz68MJ_sXmL3aqJAd9MxqAHNMnPJOecqZYLiE}"
KEY_ANDREI_C1="${KEY_ANDREI_C1:-L7jVhJti47LVZTI5kf76zI4MPOnki8NyjuO8RaHq918}"
KEY_ANDREI_C2="${KEY_ANDREI_C2:-JIf-yCl6KS1lg_Sj6IiDSuA9kcMs8PkOTIaXwVF2EKk}"
KEY_ANDREI_C3="${KEY_ANDREI_C3:-C19gqMVbOASBJktVXaO7MhYX0EM_6MhBR1QOmZngJfI}"
KEY_DRAGON_ALLIN="${KEY_DRAGON_ALLIN:-zxZQh8ekSMr7otcmppBb4T44MVPT8SgXzXSI47b4hHY}"
KEY_DRAGON_EARLY="${KEY_DRAGON_EARLY:-GoI6OEowTE8PGhG91jaM1VKGNIa7EbHCqUaedsSbVGQ}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --ticks|--playing-ticks) TICKS="$2"; shift 2 ;;
    --rounds) ROUNDS="$2"; shift 2 ;;
    --round-pause) ROUND_PAUSE_S="$2"; shift 2 ;;
    --key-v11) KEY_V11="$2"; shift 2 ;;
    --key-v10) KEY_V10="$2"; shift 2 ;;
    --key-v9) KEY_V9="$2"; shift 2 ;;
    --key-v8) KEY_V8="$2"; shift 2 ;;
    --key-v7) KEY_V7="$2"; shift 2 ;;
    --key-cck-v12) KEY_CCK_V12="$2"; shift 2 ;;
    --key-cck-v14) KEY_CCK_V14="$2"; shift 2 ;;
    --key-cck-v9) KEY_CCK_V9="$2"; shift 2 ;;
    --key-cck-v8) KEY_CCK_V8="$2"; shift 2 ;;
    --key-cck-v7) KEY_CCK_V7="$2"; shift 2 ;;
    --key-andrei) KEY_ANDREI="$2"; shift 2 ;;
    --key-andrei-c1) KEY_ANDREI_C1="$2"; shift 2 ;;
    --key-andrei-c2) KEY_ANDREI_C2="$2"; shift 2 ;;
    --key-andrei-c3) KEY_ANDREI_C3="$2"; shift 2 ;;
    --key-dragon-allin) KEY_DRAGON_ALLIN="$2"; shift 2 ;;
    --key-dragon-early) KEY_DRAGON_EARLY="$2"; shift 2 ;;
    --keep-memory) WIPE_MEMORY=0; shift ;;
    --set-names) NAME_FLAG="AUTO"; shift ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_live_5benjamins.sh [options]"
      echo "  --server <url>          Server URL (default: $SERVER)"
      echo "  --ticks <int>           Playing ticks (default: $TICKS)"
      echo "  --rounds <int>          Number of tournament matches to run (default: $ROUNDS; 0 = continuous)"
      echo "  --round-pause <sec>     Pause in seconds between matches (default: $ROUND_PAUSE_S)"
      echo "  --key-v11..v7 <key>     API keys for benjamin v11..v7"
      echo "  --key-cck-v12 <key>     API key for cockson v12 (cockson v11 team)"
      echo "  --key-cck-v14 <key>     API key for cockson v14 (Cockson OG team)"
      echo "  --key-cck-v9..v7 <key>  API keys for cockson v9..v7"
      echo "  --key-andrei <key>      API key for Andrei (dragon/versiuni/andrei)"
      echo "  --key-andrei-c1..c3     API keys for Andrei copie 1..3"
      echo "  --key-dragon-allin      API key for Dragon allin-top"
      echo "  --key-dragon-early      API key for Dragon early-grabber"
      echo "  --set-names             Set display names for benjamins instead of --name \"\""
      echo "  --keep-memory           Keep previous live state files instead of wiping"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

if ! [[ "$ROUNDS" =~ ^[0-9]+$ ]]; then
  echo "Invalid --rounds value: $ROUNDS (must be a non-negative integer)" >&2
  exit 1
fi
if ! [[ "$ROUND_PAUSE_S" =~ ^[0-9]+$ ]]; then
  echo "Invalid --round-pause value: $ROUND_PAUSE_S (must be a non-negative integer)" >&2
  exit 1
fi

LOG_DIR="$ROOT_DIR/scriptrunners/logs"
MEMORY_DIR="$ROOT_DIR/scriptrunners/memory"
mkdir -p "$LOG_DIR" "$MEMORY_DIR"

TS="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/live_5benjamins_${TS}.log"
ln -sfn "$LOG_FILE" "$LOG_DIR/latest_live_5benjamins.log"
exec > >(tee -a "$LOG_FILE") 2>&1

if [[ "$WIPE_MEMORY" -eq 1 ]]; then
  rm -f \
    "$MEMORY_DIR"/benjamin_v11_live.json \
    "$MEMORY_DIR"/benjamin_v10_live.json \
    "$MEMORY_DIR"/benjamin_v9_live.json \
    "$MEMORY_DIR"/benjamin_v8_live.json \
    "$MEMORY_DIR"/cockson_v12_live.json \
    "$MEMORY_DIR"/cockson_v13_live.json \
    "$MEMORY_DIR"/cockson_v14_live.json \
    "$MEMORY_DIR"/cockson_v9_live.json \
    "$MEMORY_DIR"/dragon_andrei_live.json \
    "$MEMORY_DIR"/dragon_andrei_c1_live.json \
    "$MEMORY_DIR"/dragon_andrei_c2_live.json \
    "$MEMORY_DIR"/dragon_andrei_c3_live.json
  echo "Wiped live state files in $MEMORY_DIR"
fi

PIDS=()
STOP_REQUESTED=0
CLEANED_UP=0
cleanup() {
  if [[ "$CLEANED_UP" -eq 1 ]]; then
    return
  fi
  CLEANED_UP=1
  if [[ "${#PIDS[@]}" -gt 0 ]]; then
    echo ""
    echo "Stopping live bots..."
    for pid in "${PIDS[@]}"; do
      kill "$pid" 2>/dev/null || true
    done
    for pid in "${PIDS[@]}"; do
      wait "$pid" 2>/dev/null || true
    done
    PIDS=()
  fi
}
on_signal() {
  STOP_REQUESTED=1
  cleanup
  exit 130
}
trap cleanup EXIT
trap on_signal INT TERM

launch_bot() {
  local tag="$1"
  shift
  "$@" > >(sed -u "s/^/[${tag}] /") 2>&1 &
  PIDS+=($!)
}

rounds_label="$ROUNDS"
if [[ "$ROUNDS" -eq 0 ]]; then
  rounds_label="continuous"
fi

echo "================================================================"
echo " Live Multi-Bot Tournament Launcher (Benjamin v11..v7 + Cockson + Dragon)"
echo " Server: $SERVER | Ticks: $TICKS | Rounds: $rounds_label | Pause: ${ROUND_PAUSE_S}s | Python: $PYTHON"
echo " Log:    $LOG_FILE"
echo "================================================================"

run_round() {
  local round_idx="$1"
  local launched=0
  local failed=0
  PIDS=()

  echo ""
  echo "----------------------------------------------------------------"
  echo " [TOURNAMENT] Starting Round ${round_idx} ($(date +%H:%M:%S))"
  echo "----------------------------------------------------------------"

if [[ -n "$KEY_V11" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v11"
  echo "[LAUNCH] benjamin-v11"
  launch_bot "benjamin-v11" "$PYTHON" -u "$ROOT_DIR/benjamin/version11/main.py" \
    --server "$SERVER" --api-key "$KEY_V11" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v11_live.json" --name "$n_val"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_V10" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v10"
  echo "[LAUNCH] benjamin-v10"
  launch_bot "benjamin-v10" "$PYTHON" -u "$ROOT_DIR/benjamin/version10/main.py" \
    --server "$SERVER" --api-key "$KEY_V10" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v10_live.json" --name "$n_val"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_V9" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v9"
  echo "[LAUNCH] benjamin-v9"
  launch_bot "benjamin-v9" "$PYTHON" -u "$ROOT_DIR/benjamin/version9/bot/main.py" \
    --server "$SERVER" --api-key "$KEY_V9" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v9_live.json" --name "$n_val"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_V8" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v8"
  echo "[LAUNCH] benjamin-v8"
  launch_bot "benjamin-v8" "$PYTHON" -u "$ROOT_DIR/benjamin/version8/main.py" \
    --server "$SERVER" --api-key "$KEY_V8" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v8_live.json" --name "$n_val"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_V7" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v7"
  echo "[LAUNCH] benjamin-v7"
  launch_bot "benjamin-v7" "$PYTHON" -u "$ROOT_DIR/benjamin/version7/main.py" \
    --server "$SERVER" --api-key "$KEY_V7" --playing-ticks "$TICKS" \
    --name "$n_val"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_CCK_V12" ]]; then
  echo "[LAUNCH] cockson-v12"
  launch_bot "cockson-v12" "$PYTHON" -u "$ROOT_DIR/Cockson/v12/pybot/bot.py" \
    --server "$SERVER" --api-key="$KEY_CCK_V12" --playing-ticks "$TICKS" \
    --memory "$MEMORY_DIR/cockson_v12_live.json"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_CCK_V14" ]]; then
  echo "[LAUNCH] cockson-v14"
  launch_bot "cockson-v14" "$PYTHON" -u "$ROOT_DIR/Cockson/v14/pybot/bot.py" \
    --server "$SERVER" --api-key="$KEY_CCK_V14" --playing-ticks "$TICKS" \
    --memory "$MEMORY_DIR/cockson_v14_live.json"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_CCK_V9" ]]; then
  echo "[LAUNCH] cockson-v9"
  launch_bot "cockson-v9" "$PYTHON" -u "$ROOT_DIR/Cockson/v9/pybot/bot.py" \
    --server "$SERVER" --api-key="$KEY_CCK_V9" --playing-ticks "$TICKS" \
    --memory "$MEMORY_DIR/cockson_v9_live.json"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_CCK_V8" ]]; then
  echo "[LAUNCH] cockson-v8"
  launch_bot "cockson-v8" "$PYTHON" -u "$ROOT_DIR/Cockson/v8/pybot/bot.py" \
    --server "$SERVER" --api-key="$KEY_CCK_V8" --playing-ticks "$TICKS"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_CCK_V7" ]]; then
  echo "[LAUNCH] cockson-v7"
  launch_bot "cockson-v7" "$PYTHON" -u "$ROOT_DIR/Cockson/v7/pybot/bot.py" \
    --server "$SERVER" --api-key="$KEY_CCK_V7" --playing-ticks "$TICKS"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_ANDREI" ]]; then
  echo "[LAUNCH] andrei"
  launch_bot "andrei" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/andrei/bot.py" \
    --server "$SERVER" --api-key="$KEY_ANDREI" --playing-ticks "$TICKS" \
    --memory "$MEMORY_DIR/dragon_andrei_live.json"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_ANDREI_C1" ]]; then
  echo "[LAUNCH] andrei-copie-1"
  launch_bot "andrei-copie-1" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/andrei_copii/bot.py" \
    --server "$SERVER" --api-key="$KEY_ANDREI_C1" --playing-ticks "$TICKS" \
    --stil 1 --memory "$MEMORY_DIR/dragon_andrei_c1_live.json"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_ANDREI_C2" ]]; then
  echo "[LAUNCH] andrei-copie-2"
  launch_bot "andrei-copie-2" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/andrei_copii/bot.py" \
    --server "$SERVER" --api-key="$KEY_ANDREI_C2" --playing-ticks "$TICKS" \
    --stil 2 --memory "$MEMORY_DIR/dragon_andrei_c2_live.json"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_ANDREI_C3" ]]; then
  echo "[LAUNCH] andrei-copie-3"
  launch_bot "andrei-copie-3" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/andrei_copii/bot.py" \
    --server "$SERVER" --api-key="$KEY_ANDREI_C3" --playing-ticks "$TICKS" \
    --stil 3 --memory "$MEMORY_DIR/dragon_andrei_c3_live.json"
  launched=$((launched + 1))
fi

if [[ -n "$KEY_DRAGON_ALLIN" ]]; then
  echo "[LAUNCH] dragon-allin-top"
  launch_bot "dragon-allin-top" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v8/bot.py" \
    --server "$SERVER" --api-key="$KEY_DRAGON_ALLIN" --playing-ticks "$TICKS" \
    --params "$ROOT_DIR/dragon/trainer/personas/allin-top.json" --memory ""
  launched=$((launched + 1))
fi

if [[ -n "$KEY_DRAGON_EARLY" ]]; then
  echo "[LAUNCH] dragon-early-grabber"
  launch_bot "dragon-early-grabber" "$PYTHON" -u "$ROOT_DIR/dragon/versiuni/v8/bot.py" \
    --server "$SERVER" --api-key="$KEY_DRAGON_EARLY" --playing-ticks "$TICKS" \
    --params "$ROOT_DIR/dragon/trainer/personas/early-grabber.json" --memory ""
  launched=$((launched + 1))
fi

  if [[ "$launched" -eq 0 ]]; then
    echo "No API keys configured." >&2
    exit 1
  fi

  echo "[TOURNAMENT] Round ${round_idx}: running $launched bot(s). Press Ctrl+C to stop."
  for pid in "${PIDS[@]}"; do
    local rc=0
    wait "$pid" || rc=$?
    if [[ "$rc" -ne 0 ]]; then
      failed=$((failed + 1))
    fi
  done
  PIDS=()
  echo "[TOURNAMENT] Round ${round_idx} finished (launched=$launched, non_zero=$failed)."
}

round_idx=1
while [[ "$STOP_REQUESTED" -eq 0 && ( "$ROUNDS" -eq 0 || "$round_idx" -le "$ROUNDS" ) ]]; do
  run_round "$round_idx"
  if [[ "$ROUNDS" -ne 0 && "$round_idx" -ge "$ROUNDS" ]]; then
    break
  fi
  if [[ "$STOP_REQUESTED" -eq 0 && "$ROUND_PAUSE_S" -gt 0 ]]; then
    echo "[TOURNAMENT] Waiting ${ROUND_PAUSE_S}s before Round $((round_idx + 1)) (keeping inter-round memory)..."
    sleep "$ROUND_PAUSE_S"
  fi
  round_idx=$((round_idx + 1))
done

echo "[TOURNAMENT] Completed ${round_idx} round(s)."
