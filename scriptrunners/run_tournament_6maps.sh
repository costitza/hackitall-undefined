#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$ROOT_DIR/scriptrunners/logs"
mkdir -p "$LOG_DIR"

TICKS=500
TICK_MS=500
AUCTION_SEC=10
BID_COOLDOWN_MS=500
BASE_SEED="$(( (RANDOM % 9000) + 1000 ))"
SERVER="${SERVER:-http://localhost:8080}"
ADMIN_SECRET="${ADMIN_SECRET:-changeme-local}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ticks) TICKS="$2"; shift 2 ;;
    --tick-ms) TICK_MS="$2"; shift 2 ;;
    --auction-sec) AUCTION_SEC="$2"; shift 2 ;;
    --bid-cooldown-ms) BID_COOLDOWN_MS="$2"; shift 2 ;;
    --seed) BASE_SEED="$2"; shift 2 ;;
    --server) SERVER="$2"; shift 2 ;;
    --admin-secret) ADMIN_SECRET="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_tournament_6maps.sh [--seed N] [--ticks 500] [--tick-ms 500] [--auction-sec 10] [--bid-cooldown-ms 500]"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

TS="$(date +%Y%m%d_%H%M%S)"
SUMMARY_FILE="$LOG_DIR/tournament_6maps_${TS}_summary.txt"
ln -sfn "$SUMMARY_FILE" "$LOG_DIR/tournament_6maps_latest_summary.txt"

# 6 diverse maps across all 3 generators (Benjamin unbiased, Cockson harti/noi, Dragon harti/dragon)
MAP_SPECS=(
  "unbiased:pareto_unequal"
  "harti:noi"
  "harti:dragon"
  "unbiased:scarcity_bottleneck"
  "harti:colegi"
  "unbiased:isolated_archipelago"
)

RUN_LOGS=()
RUN_LABELS=()

echo "================================================================"
echo " 6-Map Multi-Generator Tournament (16 Bots | 10s Auction | 500ms Cooldown | 500 Ticks)"
echo " Base Seed: $BASE_SEED | Server: $SERVER"
echo "================================================================"

for idx in "${!MAP_SPECS[@]}"; do
  run_num=$((idx + 1))
  spec="${MAP_SPECS[$idx]}"
  kind="${spec%%:*}"
  param="${spec#*:}"
  seed=$((BASE_SEED + idx * 101))
  label="${kind}:${param}"
  RUN_LABELS+=("$label")

  echo ""
  echo ">>> [Map $run_num/6] $label (seed=$seed) <<<"

  if [[ "$kind" == "unbiased" ]]; then
    # Run 16-bot match with unbiased_map_gen.py by passing a generated map or using run_full_16v_harti?
    # Generate unbiased map and launch via run_full_16v_harti-compatible flow using a temp script/env,
    # or invoke unbiased_map_gen + spice_map_tool + bots cleanly.
    MAP_ZIP="$ROOT_DIR/scriptrunners/generated_maps/t6_m${run_num}_${param}_s${seed}.zip"
    python3 "$ROOT_DIR/scriptrunners/unbiased_map_gen.py" \
      --archetype "$param" --seed "$seed" --players 16 --stores-per-player 2 --out "$MAP_ZIP"
    # Reuse run_full_16v_harti.sh? Let's pass CUSTOM_MAP_ZIP if supported, or run inline:
    CUSTOM_MAP_ZIP="$MAP_ZIP" bash "$ROOT_DIR/scriptrunners/run_full_16v_harti.sh" \
      --server "$SERVER" --admin-secret "$ADMIN_SECRET" \
      --seed "$seed" --ticks "$TICKS" --tick-ms "$TICK_MS" \
      --auction-sec "$AUCTION_SEC" --bid-cooldown-ms "$BID_COOLDOWN_MS"
  else
    bash "$ROOT_DIR/scriptrunners/run_full_16v_harti.sh" \
      --server "$SERVER" --admin-secret "$ADMIN_SECRET" \
      --mod "$param" --marfa aleator --seed "$seed" --match-nr "$run_num" \
      --ticks "$TICKS" --tick-ms "$TICK_MS" \
      --auction-sec "$AUCTION_SEC" --bid-cooldown-ms "$BID_COOLDOWN_MS"
  fi

  run_log="$LOG_DIR/tournament_6maps_${TS}_m${run_num}_${param}.log"
  cp -f "$LOG_DIR/latest_16v_harti.log" "$run_log"
  RUN_LOGS+=("$run_log")
  echo ">>> [Map $run_num/6] Saved log -> $run_log"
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
                if len(board) == 16:
                    break
    runs.append(board)

all_bots = sorted(
    {b for r in runs for b in r},
    key=lambda b: sum(r[b][1] for r in runs if b in r),
    reverse=True,
)

hdr_maps = " ".join(f"M{i+1}".rjust(9) for i in range(len(runs)))
width = 15 + 10 * len(runs) + 55
out = []
out.append("=" * width)
out.append(" 6-MAP MULTI-GENERATOR TOURNAMENT SUMMARY (sorted by TotalNW)")
out.append(" Maps: " + ", ".join(f"M{i+1}={lbl}" for i, lbl in enumerate(labels)))
out.append("=" * width)
out.append(f"{'Bot':<14} {hdr_maps} {'TotalNW':>12} {'MeanScore':>11} {'Median':>11} {'AvgRank':>8} {'Top3':>5} {'DNQ':>4}")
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
    out.append(f"{bot:<14} {' '.join(cols)} {total_s:>12} {mean_s:>11.0f} {med_s:>11.0f} {avg_r:>8.2f} {top3:>5} {dnq:>4}")

out.append("=" * width)
text = "\n".join(out)
print("\n" + text)
with open(summary_path, "w", encoding="utf-8") as f:
    f.write(text + "\n")
print(f"\nSummary saved to {summary_path}")
PY
