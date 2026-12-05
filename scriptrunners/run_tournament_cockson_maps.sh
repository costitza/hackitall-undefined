#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$ROOT_DIR/scriptrunners/logs"
mkdir -p "$LOG_DIR"

TICKS=500
TICK_MS=1000
AUCTION_SEC=10
BID_COOLDOWN_MS=500
MARFA="aleator"
VARIAT=0
BASE_SEED="$(( (RANDOM % 9000) + 1000 ))"
SERVER="${SERVER:-http://localhost:8080}"
ADMIN_SECRET="${ADMIN_SECRET:-changeme-local}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ticks) TICKS="$2"; shift 2 ;;
    --tick-ms) TICK_MS="$2"; shift 2 ;;
    --auction-sec) AUCTION_SEC="$2"; shift 2 ;;
    --bid-cooldown-ms) BID_COOLDOWN_MS="$2"; shift 2 ;;
    --marfa) MARFA="$2"; shift 2 ;;
    --variat) VARIAT=1; shift ;;
    --seed) BASE_SEED="$2"; shift 2 ;;
    --server) SERVER="$2"; shift 2 ;;
    --admin-secret) ADMIN_SECRET="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_tournament_cockson_maps.sh [options]"
      echo "  --seed <int>                    Tournament base seed (default: random)"
      echo "  --marfa <aleator|natural|float> Supply ratio mode (default: aleator)"
      echo "  --variat                        Apply variaza_harta()"
      echo "  --ticks <int>                   Playing ticks per match (default: 500)"
      echo "  --tick-ms <int>                 Tick interval ms (default: 1000)"
      echo "  --auction-sec <int>             Auction round seconds (default: 10)"
      echo "  --bid-cooldown-ms <int>         Auction bid cooldown ms (default: 500)"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

TS="$(date +%Y%m%d_%H%M%S)"
SUMMARY_FILE="$LOG_DIR/tournament_cockson_${TS}_summary.txt"
ln -sfn "$SUMMARY_FILE" "$LOG_DIR/tournament_cockson_latest_summary.txt"

MAP_MODS=("noi" "colegi" "dragon" "unbiased")
RUN_LOGS=()
RUN_LABELS=()

echo "================================================================"
echo " 4-Map Cockson-Generator Tournament (20 Bots / 40 Stores)"
echo " Maps: noi, colegi, dragon, unbiased | marfa=${MARFA} | variat=${VARIAT}"
echo " Config: TICKS=${TICKS} @ ${TICK_MS}ms | AUCTION=${AUCTION_SEC}s | COOLDOWN=${BID_COOLDOWN_MS}ms"
echo " Base Seed: $BASE_SEED | Server: $SERVER"
echo "================================================================"

for idx in "${!MAP_MODS[@]}"; do
  run_num=$((idx + 1))
  mod="${MAP_MODS[$idx]}"
  RUN_LABELS+=("$mod")

  echo ""
  echo ">>> [Map $run_num/${#MAP_MODS[@]}] mod=$mod (seed=$BASE_SEED, match=$run_num) <<<"

  extra_args=()
  if [[ "$VARIAT" -eq 1 ]]; then
    extra_args+=(--variat)
  fi

  bash "$ROOT_DIR/scriptrunners/run_20p_cockson_maps.sh" \
    --server "$SERVER" --admin-secret "$ADMIN_SECRET" \
    --mod "$mod" --marfa "$MARFA" "${extra_args[@]}" \
    --seed "$BASE_SEED" --match-nr "$run_num" \
    --ticks "$TICKS" --tick-ms "$TICK_MS" \
    --auction-sec "$AUCTION_SEC" --bid-cooldown-ms "$BID_COOLDOWN_MS"

  run_log="$LOG_DIR/tournament_cockson_${TS}_m${run_num}_${mod}.log"
  cp -f "$LOG_DIR/latest_20p_cockson_maps.log" "$run_log"
  RUN_LOGS+=("$run_log")
  echo ">>> [Map $run_num/${#MAP_MODS[@]}] Saved log -> $run_log"
  sleep 3
done

python3 - "$SUMMARY_FILE" "${RUN_LABELS[@]}" -- "${RUN_LOGS[@]}" <<'PY'
import re
import statistics
import sys

summary_path = sys.argv[1]
sep = sys.argv.index("--")
labels = sys.argv[2:sep]
log_paths = sys.argv[sep + 1:]

pattern = re.compile(r"^(\[[^\]]+\]).*?\b(\d+)\.\s+(\S+)\s+score\s+(-?\d+)")

runs = []
for path in log_paths:
    with open(path, errors="replace") as f:
        lines = f.readlines()
    board = {}
    chosen_tag = None
    for line in lines:
        if "Game finished!" in line and chosen_tag is None:
            m = re.match(r"^(\[[^\]]+\])", line)
            if m:
                chosen_tag = m.group(1)
            continue
        if chosen_tag and line.startswith(chosen_tag):
            m = pattern.match(line)
            if m:
                rank, name, score = int(m.group(2)), m.group(3), int(m.group(4))
                board[name] = (rank, score)
                if len(board) == 20:
                    break
    runs.append(board)

all_bots = sorted(
    {b for r in runs for b in r},
    key=lambda b: sum(r[b][1] for r in runs if b in r),
    reverse=True,
)

hdr_maps = " ".join(f"M{i+1}".rjust(9) for i in range(len(runs)))
width = 18 + 10 * len(runs) + 55
out = []
out.append("=" * width)
out.append(" COCKSON 4-MAP 20-BOT TOURNAMENT (sorted by TotalNW)")
out.append(" Maps: " + ", ".join(f"M{i+1}={lbl}" for i, lbl in enumerate(labels)))
out.append("=" * width)
out.append(f"{'Bot':<17} {hdr_maps} {'TotalNW':>12} {'MeanScore':>11} {'Median':>11} {'AvgRank':>8} {'Top3':>5} {'DNQ':>4}")
out.append("-" * width)

for bot in all_bots:
    cols = []
    scores = []
    ranks = []
    top3 = 0
    dnq = 0
    for r in runs:
        if bot in r:
            rk, sc = r[bot]
            scores.append(sc)
            ranks.append(rk)
            if rk <= 3:
                top3 += 1
            if sc <= 105_000:
                dnq += 1
            cols.append(f"{sc:>9}")
        else:
            cols.append(f"{'N/A':>9}")
    total_s = sum(scores)
    mean_s = statistics.mean(scores) if scores else 0.0
    med_s = statistics.median(scores) if scores else 0.0
    avg_r = statistics.mean(ranks) if ranks else 99.0
    out.append(f"{bot:<17} {' '.join(cols)} {total_s:>12} {mean_s:>11.0f} {med_s:>11.0f} {avg_r:>8.2f} {top3:>5} {dnq:>4}")

out.append("=" * width)
text = "\n".join(out)
print("\n" + text)
with open(summary_path, "w", encoding="utf-8") as f:
    f.write(text + "\n")
print(f"\nSummary saved to {summary_path}")
PY
