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
NAME_FLAG=""   # Empty keeps server-assigned team display name (same as --name "")
WIPE_MEMORY=1

KEY_V11="${KEY_V11:-N8wiPvF3AwctQFrN_Y92TSYzFVOkV_-kHUrf5vj9mq4}"
KEY_V10="${KEY_V10:-VYsUwaavmD9a5_sla15j9EWpIirI2tZjidT_-pIE1v0}"
KEY_V9="${KEY_V9:-_jdnjU-YRKbQcTC1PoAMNsgnGIjRK6lNDcC-Eqv69ws}"
KEY_V8="${KEY_V8:-KHsECCPon98YSMDOr1er2iIUor0XYSxfQJNuKP1s_KM}"
KEY_V7="${KEY_V7:-oQZY24cwLeBkJUt7DIOonDicvEY8ZiYnQEDdF3dZr48}"
KEY_CCK_V12="${KEY_CCK_V12:-IKGSwl_XvH1ka3Vl9oAcdM6BTNS9zm_mQDia-cwtuHg}"
KEY_CCK_V13="${KEY_CCK_V13:-WEG3CLIGsaAcGWhlcDNWMTBuTbc86dUMfxUu0hXF3oQ}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --ticks|--playing-ticks) TICKS="$2"; shift 2 ;;
    --key-v11) KEY_V11="$2"; shift 2 ;;
    --key-v10) KEY_V10="$2"; shift 2 ;;
    --key-v9) KEY_V9="$2"; shift 2 ;;
    --key-v8) KEY_V8="$2"; shift 2 ;;
    --key-v7) KEY_V7="$2"; shift 2 ;;
    --key-cck-v12) KEY_CCK_V12="$2"; shift 2 ;;
    --key-cck-v13) KEY_CCK_V13="$2"; shift 2 ;;
    --keep-memory) WIPE_MEMORY=0; shift ;;
    --set-names) NAME_FLAG="AUTO"; shift ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_live_5benjamins.sh [options]"
      echo "  --server <url>        Server URL (default: $SERVER)"
      echo "  --ticks <int>         Playing ticks (default: $TICKS)"
      echo "  --key-v11 <key>       API key for benjamin v11"
      echo "  --key-v10 <key>       API key for benjamin v10"
      echo "  --key-v9 <key>        API key for benjamin v9"
      echo "  --key-v8 <key>        API key for benjamin v8"
      echo "  --key-v7 <key>        API key for benjamin v7"
      echo "  --key-cck-v12 <key>   API key for cockson v12"
      echo "  --key-cck-v13 <key>   API key for cockson v13"
      echo "  --set-names           Set display names (benjamin-v11 .. v7) instead of --name \"\""
      echo "  --keep-memory         Keep previous live state files instead of wiping"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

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
    "$MEMORY_DIR"/cockson_v13_live.json
  echo "Wiped live state files in $MEMORY_DIR"
fi

PIDS=()
cleanup() {
  echo ""
  echo "Stopping live Benjamin bots..."
  for pid in "${PIDS[@]:-}"; do
    kill "$pid" 2>/dev/null || true
  done
  for pid in "${PIDS[@]:-}"; do
    wait "$pid" 2>/dev/null || true
  done
}
trap cleanup EXIT INT TERM

launch_bot() {
  local tag="$1"
  shift
  "$@" > >(sed -u "s/^/[${tag}] /") 2>&1 &
  PIDS+=($!)
}

echo "================================================================"
echo " Live Multi-Bot Launcher (Benjamin v11..v7 + Cockson v12..v13)"
echo " Server: $SERVER | Ticks: $TICKS | Python: $PYTHON"
echo " Log:    $LOG_FILE"
echo "================================================================"

launched=0

if [[ -n "$KEY_V11" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v11"
  echo "[LAUNCH] benjamin-v11"
  launch_bot "benjamin-v11" "$PYTHON" -u "$ROOT_DIR/benjamin/version11/main.py" \
    --server "$SERVER" --api-key "$KEY_V11" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v11_live.json" --name "$n_val"
  launched=$((launched + 1))
else
  echo "[SKIP] benjamin-v11: KEY_V11 empty"
fi

if [[ -n "$KEY_V10" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v10"
  echo "[LAUNCH] benjamin-v10"
  launch_bot "benjamin-v10" "$PYTHON" -u "$ROOT_DIR/benjamin/version10/main.py" \
    --server "$SERVER" --api-key "$KEY_V10" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v10_live.json" --name "$n_val"
  launched=$((launched + 1))
else
  echo "[SKIP] benjamin-v10: KEY_V10 empty"
fi

if [[ -n "$KEY_V9" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v9"
  echo "[LAUNCH] benjamin-v9"
  launch_bot "benjamin-v9" "$PYTHON" -u "$ROOT_DIR/benjamin/version9/bot/main.py" \
    --server "$SERVER" --api-key "$KEY_V9" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v9_live.json" --name "$n_val"
  launched=$((launched + 1))
else
  echo "[SKIP] benjamin-v9: KEY_V9 empty"
fi

if [[ -n "$KEY_V8" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v8"
  echo "[LAUNCH] benjamin-v8"
  launch_bot "benjamin-v8" "$PYTHON" -u "$ROOT_DIR/benjamin/version8/main.py" \
    --server "$SERVER" --api-key "$KEY_V8" --playing-ticks "$TICKS" \
    --state-file "$MEMORY_DIR/benjamin_v8_live.json" --name "$n_val"
  launched=$((launched + 1))
else
  echo "[SKIP] benjamin-v8: KEY_V8 empty"
fi

if [[ -n "$KEY_V7" ]]; then
  n_val=""
  [[ "$NAME_FLAG" == "AUTO" ]] && n_val="benjamin-v7"
  echo "[LAUNCH] benjamin-v7"
  launch_bot "benjamin-v7" "$PYTHON" -u "$ROOT_DIR/benjamin/version7/main.py" \
    --server "$SERVER" --api-key "$KEY_V7" --playing-ticks "$TICKS" \
    --name "$n_val"
  launched=$((launched + 1))
else
  echo "[SKIP] benjamin-v7: KEY_V7 empty"
fi

if [[ -n "$KEY_CCK_V12" ]]; then
  echo "[LAUNCH] cockson-v12"
  launch_bot "cockson-v12" "$PYTHON" -u "$ROOT_DIR/Cockson/v12/pybot/bot.py" \
    --server "$SERVER" --api-key "$KEY_CCK_V12" --playing-ticks "$TICKS" \
    --memory "$MEMORY_DIR/cockson_v12_live.json"
  launched=$((launched + 1))
else
  echo "[SKIP] cockson-v12: KEY_CCK_V12 empty"
fi

if [[ -n "$KEY_CCK_V13" ]]; then
  echo "[LAUNCH] cockson-v13"
  launch_bot "cockson-v13" "$PYTHON" -u "$ROOT_DIR/Cockson/v13/pybot/bot.py" \
    --server "$SERVER" --api-key "$KEY_CCK_V13" --playing-ticks "$TICKS" \
    --memory "$MEMORY_DIR/cockson_v13_live.json"
  launched=$((launched + 1))
else
  echo "[SKIP] cockson-v13: KEY_CCK_V13 empty"
fi

if [[ "$launched" -eq 0 ]]; then
  echo "No API keys configured. Set KEY_V11..KEY_V7 in script or pass --key-v* flags." >&2
  exit 1
fi

echo "Running $launched bot(s). Press Ctrl+C to stop."
wait
