#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="${PYTHON:-$ROOT_DIR/benjamin/.venv/bin/python}"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="python3"
fi

# ================================================================
# Server & API Keys (fill in your keys below or pass --key-* args)
# Leave a key empty ("") to skip launching that bot.
# ================================================================
SERVER="${SERVER:-http://192.168.1.149:8081}"
TICKS="${TICKS:-500}"
ROUNDS="${ROUNDS:-0}"          # 0 = autonomous continuous tournament across matches
ROUND_PAUSE_S="${ROUND_PAUSE_S:-3}"
NAME_FLAG=""                   # Empty keeps server-assigned team display name (--name "")
WIPE_MEMORY=1

# Cockson bots (5..10)
KEY_CCK_V15="${KEY_CCK_V15:-M8x-oP4p6a_IuaJdnwW8lhEM4iLPQ073aiuJohHoWyQ}"
KEY_CCK_V14="${KEY_CCK_V14:-p6bmxcCi6GiQTwE8tnJMIx4X773qpMNGLPo8wIm0qlQ}"
KEY_CCK_V13="${KEY_CCK_V13:-pAMnTTNl1vVyDeMYN9vmArc4WZw4n8QVVatSaDj-qys}"
KEY_CCK_V12="${KEY_CCK_V12:-fiLf2O9DRuQX1-fWKxtZBkbp678FC5Ug0XCtYdxXIb0}"
KEY_CCK_V9="${KEY_CCK_V9:-hfZyjkQRGzMJVYnkkj5lC9XHAKEMgoY8TeNKOBm8gCE}"
KEY_CCK_V8="${KEY_CCK_V8:-3PtnCqmv8kUmuzD_3hf7vFLU_eAuEMt7wRO_imavPno}"

# Benjamin bots (11..14)
KEY_V11="${KEY_V11:-RhCbd_CD1LZ1zxW4B77SDnSSmGsHTDiyMvnPJhQeGwc}"
KEY_V10="${KEY_V10:-dBjVqb2U7mS8MEZ5wD1182aqK_ABwaHyVQCUgwX6i1w}"
KEY_V9="${KEY_V9:-KizMkahQd9gDaT6JXYyTS28ec4E4acqJIPWLTonTXTU}"
KEY_V8="${KEY_V8:-WI5aDbOvaBEhF7_EgsaH4omq4Zzolil1ljACb4dGJbc}"

# Dragon bots (15..20)
KEY_ANDREI_C1="${KEY_ANDREI_C1:-KoLQCJqekWvlwWJKdHzz9_crJXRA6OUDljzmfLIOPq8}"
KEY_STEFAN_C="${KEY_STEFAN_C:-wo_k9L_KX38-ivcfYLtcnyFckRW_VbJlUvcq5b4gJUE}"
KEY_DIANA_1="${KEY_DIANA_1:-CuGkb0Nw5PL7f3CPHVEJBkY8KC3ZcGIiG-ViyKroq60}"
KEY_DIANA_2="${KEY_DIANA_2:-zy5vgz5EuMKHlnzpHFlFIbA9UmDuPWs9pa4lA-63XlY}"
KEY_DRAGON_ALLIN="${KEY_DRAGON_ALLIN:-jxDJjlU6lKNUPv6Pywo3XfgZL01v5ZQmLyRfaW3gtT0}"
KEY_DRAGON_EARLY="${KEY_DRAGON_EARLY:-7KlmzhWL_2XfvuW_I4UI1g0v176CaBtINcDl8YJf3Fo}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --ticks|--playing-ticks) TICKS="$2"; shift 2 ;;
    --rounds) ROUNDS="$2"; shift 2 ;;
    --round-pause) ROUND_PAUSE_S="$2"; shift 2 ;;
    --key-cck-v15) KEY_CCK_V15="$2"; shift 2 ;;
    --key-cck-v14) KEY_CCK_V14="$2"; shift 2 ;;
    --key-cck-v13) KEY_CCK_V13="$2"; shift 2 ;;
    --key-cck-v12) KEY_CCK_V12="$2"; shift 2 ;;
    --key-cck-v9) KEY_CCK_V9="$2"; shift 2 ;;
    --key-cck-v8) KEY_CCK_V8="$2"; shift 2 ;;
    --key-v11) KEY_V11="$2"; shift 2 ;;
    --key-v10) KEY_V10="$2"; shift 2 ;;
    --key-v9) KEY_V9="$2"; shift 2 ;;
    --key-v8) KEY_V8="$2"; shift 2 ;;
    --key-andrei-c1) KEY_ANDREI_C1="$2"; shift 2 ;;
    --key-stefan) KEY_STEFAN_C="$2"; shift 2 ;;
    --key-diana-1) KEY_DIANA_1="$2"; shift 2 ;;
    --key-diana-2) KEY_DIANA_2="$2"; shift 2 ;;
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
      echo "  --key-cck-v15..v8 <key> API keys for Cockson v15, v14, v13, v12, v9, v8"
      echo "  --key-v11..v8 <key>     API keys for Benjamin v11, v10, v9, v8"
      echo "  --key-andrei-c1 <key>   API key for Andrei copie 1 (--stil 1)"
      echo "  --key-stefan <key>      API key for Stefan copie (--stil 4)"
      echo "  --key-diana-1/2 <key>   API keys for Diana 1/2 (--varianta 1/2)"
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
TS="$(date +%Y%m%d_%H%M%S)"
RUN_LOG_DIR="$LOG_DIR/live_tournament_${TS}"
mkdir -p "$LOG_DIR" "$MEMORY_DIR" "$RUN_LOG_DIR"

LOG_FILE="$LOG_DIR/live_5benjamins_${TS}.log"
ln -sfn "$LOG_FILE" "$LOG_DIR/latest_live_5benjamins.log"
ln -sfn "$RUN_LOG_DIR" "$LOG_DIR/latest_live_tournament_dir"
exec > >(tee -a "$LOG_FILE") 2>&1

if [[ "$WIPE_MEMORY" -eq 1 ]]; then
  rm -f \
    "$MEMORY_DIR"/benjamin_v11_live.json \
    "$MEMORY_DIR"/benjamin_v10_live.json \
    "$MEMORY_DIR"/benjamin_v9_live.json \
    "$MEMORY_DIR"/benjamin_v8_live.json \
    "$MEMORY_DIR"/cockson_v15_live.json \
    "$MEMORY_DIR"/cockson_v14_live.json \
    "$MEMORY_DIR"/cockson_v13_live.json \
    "$MEMORY_DIR"/cockson_v12_live.json \
    "$MEMORY_DIR"/cockson_v9_live.json \
    "$MEMORY_DIR"/dragon_andrei_c1_live.json \
    "$MEMORY_DIR"/dragon_stefan_live.json \
    "$MEMORY_DIR"/dragon_diana_1_live.json \
    "$MEMORY_DIR"/dragon_diana_2_live.json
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
      pkill -P "$pid" 2>/dev/null || true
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
  local round_idx="$1"
  local tag="$2"
  local workdir="$3"
  shift 3
  local bot_log="$RUN_LOG_DIR/r${round_idx}_${tag}.log"
  (
    cd "$workdir"
    exec "$@"
  ) > >(tee -a "$bot_log" | sed -u "s/^/[${tag}] /") 2>&1 &
  PIDS+=($!)
}

rounds_label="$ROUNDS"
if [[ "$ROUNDS" -eq 0 ]]; then
  rounds_label="continuous"
fi

echo "================================================================"
echo " Live Multi-Bot Tournament Launcher (16 bots: Cockson + Benjamin + Dragon)"
echo " Server:  $SERVER | Ticks: $TICKS | Rounds: $rounds_label | Pause: ${ROUND_PAUSE_S}s"
echo " Python:  $PYTHON"
echo " Log:     $LOG_FILE"
echo " Per-bot: $RUN_LOG_DIR"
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

  # --- Cockson (5..10) ---
  if [[ -n "$KEY_CCK_V15" ]]; then
    echo "[LAUNCH] cockson-v15"
    launch_bot "$round_idx" "cockson-v15" "$ROOT_DIR/Cockson/v15/pybot" \
      "$PYTHON" -u bot.py --server "$SERVER" --api-key="$KEY_CCK_V15" \
      --playing-ticks "$TICKS" --memory "$MEMORY_DIR/cockson_v15_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_CCK_V14" ]]; then
    echo "[LAUNCH] cockson-v14"
    launch_bot "$round_idx" "cockson-v14" "$ROOT_DIR/Cockson/v14/pybot" \
      "$PYTHON" -u bot.py --server "$SERVER" --api-key="$KEY_CCK_V14" \
      --playing-ticks "$TICKS" --memory "$MEMORY_DIR/cockson_v14_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_CCK_V13" ]]; then
    echo "[LAUNCH] cockson-v13"
    launch_bot "$round_idx" "cockson-v13" "$ROOT_DIR/Cockson/v13/pybot" \
      "$PYTHON" -u bot.py --server "$SERVER" --api-key="$KEY_CCK_V13" \
      --playing-ticks "$TICKS" --memory "$MEMORY_DIR/cockson_v13_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_CCK_V12" ]]; then
    echo "[LAUNCH] cockson-v12"
    launch_bot "$round_idx" "cockson-v12" "$ROOT_DIR/Cockson/v12/pybot" \
      "$PYTHON" -u bot.py --server "$SERVER" --api-key="$KEY_CCK_V12" \
      --playing-ticks "$TICKS" --memory "$MEMORY_DIR/cockson_v12_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_CCK_V9" ]]; then
    echo "[LAUNCH] cockson-v9"
    launch_bot "$round_idx" "cockson-v9" "$ROOT_DIR/Cockson/v9/pybot" \
      "$PYTHON" -u bot.py --server "$SERVER" --api-key="$KEY_CCK_V9" \
      --playing-ticks "$TICKS" --memory "$MEMORY_DIR/cockson_v9_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_CCK_V8" ]]; then
    echo "[LAUNCH] cockson-v8"
    launch_bot "$round_idx" "cockson-v8" "$ROOT_DIR/Cockson/v8/pybot" \
      "$PYTHON" -u bot.py --server "$SERVER" --api-key="$KEY_CCK_V8" \
      --playing-ticks "$TICKS"
    launched=$((launched + 1))
  fi

  # --- Benjamin (11..14) ---
  if [[ -n "$KEY_V11" ]]; then
    n_val=""
    [[ "$NAME_FLAG" == "AUTO" ]] && n_val="bj-v11"
    echo "[LAUNCH] bj-v11"
    launch_bot "$round_idx" "bj-v11" "$ROOT_DIR/benjamin/version11" \
      "$PYTHON" -u main.py --name "$n_val" --server "$SERVER" \
      --api-key="$KEY_V11" --playing-ticks "$TICKS" \
      --state-file "$MEMORY_DIR/benjamin_v11_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_V10" ]]; then
    n_val=""
    [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v10"
    echo "[LAUNCH] benjamin-v10"
    launch_bot "$round_idx" "benjamin-v10" "$ROOT_DIR/benjamin/version10" \
      "$PYTHON" -u main.py --name "$n_val" --server "$SERVER" \
      --api-key="$KEY_V10" --playing-ticks "$TICKS" \
      --state-file "$MEMORY_DIR/benjamin_v10_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_V9" ]]; then
    n_val=""
    [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v9"
    echo "[LAUNCH] benjamin-v9"
    launch_bot "$round_idx" "benjamin-v9" "$ROOT_DIR/benjamin/version9" \
      "$PYTHON" -u -m bot.main --name "$n_val" --server "$SERVER" \
      --api-key="$KEY_V9" --playing-ticks "$TICKS" \
      --state-file "$MEMORY_DIR/benjamin_v9_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_V8" ]]; then
    n_val=""
    [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v8"
    echo "[LAUNCH] benjamin-v8"
    launch_bot "$round_idx" "benjamin-v8" "$ROOT_DIR/benjamin/version8" \
      "$PYTHON" -u main.py --name "$n_val" --server "$SERVER" \
      --api-key="$KEY_V8" --playing-ticks "$TICKS" \
      --state-file "$MEMORY_DIR/benjamin_v8_live.json"
    launched=$((launched + 1))
  fi

  # --- Dragon (15..20) ---
  if [[ -n "$KEY_ANDREI_C1" ]]; then
    echo "[LAUNCH] andrei-copie-1"
    launch_bot "$round_idx" "andrei-copie-1" "$ROOT_DIR/dragon" \
      "$PYTHON" -u versiuni/andrei_copii/bot.py --stil 1 \
      --server "$SERVER" --api-key="$KEY_ANDREI_C1" --playing-ticks "$TICKS" \
      --memory "$MEMORY_DIR/dragon_andrei_c1_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_STEFAN_C" ]]; then
    echo "[LAUNCH] stefan-copie"
    launch_bot "$round_idx" "stefan-copie" "$ROOT_DIR/dragon" \
      "$PYTHON" -u versiuni/andrei_copii/bot.py --stil 4 \
      --server "$SERVER" --api-key="$KEY_STEFAN_C" --playing-ticks "$TICKS" \
      --memory "$MEMORY_DIR/dragon_stefan_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_DIANA_1" ]]; then
    echo "[LAUNCH] diana-1"
    launch_bot "$round_idx" "diana-1" "$ROOT_DIR/dragon" \
      "$PYTHON" -u versiuni/diana/bot.py --varianta 1 \
      --server "$SERVER" --api-key="$KEY_DIANA_1" --playing-ticks "$TICKS" \
      --memory "$MEMORY_DIR/dragon_diana_1_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_DIANA_2" ]]; then
    echo "[LAUNCH] diana-2"
    launch_bot "$round_idx" "diana-2" "$ROOT_DIR/dragon" \
      "$PYTHON" -u versiuni/diana/bot.py --varianta 2 \
      --server "$SERVER" --api-key="$KEY_DIANA_2" --playing-ticks "$TICKS" \
      --memory "$MEMORY_DIR/dragon_diana_2_live.json"
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_DRAGON_ALLIN" ]]; then
    echo "[LAUNCH] dragon-allin-top"
    launch_bot "$round_idx" "dragon-allin-top" "$ROOT_DIR/dragon" \
      "$PYTHON" -u versiuni/v8/bot.py --params trainer/personas/allin-top.json \
      --server "$SERVER" --api-key="$KEY_DRAGON_ALLIN" --playing-ticks "$TICKS" \
      --memory ""
    launched=$((launched + 1))
  fi

  if [[ -n "$KEY_DRAGON_EARLY" ]]; then
    echo "[LAUNCH] dragon-early-grabber"
    launch_bot "$round_idx" "dragon-early-grabber" "$ROOT_DIR/dragon" \
      "$PYTHON" -u versiuni/v8/bot.py --params trainer/personas/early-grabber.json \
      --server "$SERVER" --api-key="$KEY_DRAGON_EARLY" --playing-ticks "$TICKS" \
      --memory ""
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
