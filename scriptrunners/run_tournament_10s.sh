#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$ROOT_DIR/scriptrunners/logs"
mkdir -p "$LOG_DIR"

TICKS=500
TICK_MS=500
AUCTION_SEC=10
BID_COOLDOWN_MS=500
RUNS=3
SEEDS_CSV=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ticks) TICKS="$2"; shift 2 ;;
    --tick-ms) TICK_MS="$2"; shift 2 ;;
    --auction-sec) AUCTION_SEC="$2"; shift 2 ;;
    --bid-cooldown-ms) BID_COOLDOWN_MS="$2"; shift 2 ;;
    --runs) RUNS="$2"; shift 2 ;;
    --seeds) SEEDS_CSV="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_tournament_10s.sh [--runs 3] [--ticks 500] [--tick-ms 500] [--auction-sec 10] [--bid-cooldown-ms 500] [--seeds s1,s2,s3]"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

if [[ -n "$SEEDS_CSV" ]]; then
  IFS=',' read -r -a SEEDS <<< "$SEEDS_CSV"
else
  BASE_SEED=$(( (RANDOM % 90000) + 10000 ))
  SEEDS=()
  for ((k=0; k<RUNS; k++)); do
    SEEDS+=("$((BASE_SEED + k * 101))")
  done
fi

if [[ "${#SEEDS[@]}" -ne "$RUNS" ]]; then
  echo "Expected $RUNS seeds, got ${#SEEDS[@]}" >&2
  exit 1
fi

TS="$(date +%Y%m%d_%H%M%S)"
SUMMARY_FILE="$LOG_DIR/tournament_10s_${TS}_summary.txt"
RUN_LOGS=()

echo "================================================================"
echo " Starting ${RUNS}-Run Contest Tournament (10s Auctions + 500ms Cooldown)"
echo " Config: TICKS=$TICKS | TICK_MS=$TICK_MS | AUCTION_SEC=$AUCTION_SEC | BID_COOLDOWN_MS=$BID_COOLDOWN_MS"
echo " Seeds:  ${SEEDS[*]}"
echo "================================================================"

for idx in "${!SEEDS[@]}"; do
  run_num=$((idx + 1))
  seed="${SEEDS[$idx]}"
  echo ""
  echo ">>> [Run $run_num/$RUNS] Map seed=$seed | ${TICKS} ticks | ${AUCTION_SEC}s auctions | ${BID_COOLDOWN_MS}ms bid cooldown <<<"
  bash "$ROOT_DIR/scriptrunners/run_20p_test.sh" \
    --seed "$seed" \
    --ticks "$TICKS" \
    --tick-ms "$TICK_MS" \
    --auction-sec "$AUCTION_SEC" \
    --bid-cooldown-ms "$BID_COOLDOWN_MS" \
    --auto-exit

  run_log="$LOG_DIR/tournament_10s_${TS}_run${run_num}.log"
  cp -f "$LOG_DIR/latest.log" "$run_log"
  RUN_LOGS+=("$run_log")
  echo ">>> [Run $run_num/$RUNS] Saved log -> $run_log"
  sleep 3
done

python3 - "$SUMMARY_FILE" "$RUNS" "${RUN_LOGS[@]}" <<'PY'
import re
import sys
from collections import defaultdict

summary_path = sys.argv[1]
num_runs = int(sys.argv[2])
log_paths = sys.argv[3:]

pattern = re.compile(r"^(\[[^\]]+\]).*?\b(\d+)\.\s+(\S+)\s+score\s+(-?\d+)")

runs = []
for path in log_paths:
    with open(path, errors="replace") as f:
        lines = f.readlines()
    board = {}
    chosen_tag = None
    for line in lines:
        if "Game finished!" in line and chosen_tag is None:
            m_tag = re.match(r"^(\[[^\]]+\])", line)
            if m_tag:
                chosen_tag = m_tag.group(1)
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
    key=lambda b: sum(r[b][1] for r in runs if b in r) / max(1, sum(1 for r in runs if b in r)),
    reverse=True,
)

def family_of(name: str) -> str:
    if name.startswith("benjamin-v7") or name.startswith("v7"):
        return "benjamin-v7"
    if name.startswith("benjamin-v6") or name.startswith("v6"):
        return "benjamin-v6"
    if name.startswith("benjamin-v5") or name.startswith("v5"):
        return "benjamin-v5"
    if name.startswith("benjamin-v4") or name.startswith("v4"):
        return "benjamin-v4"
    if name.startswith("v3"):
        return "benjamin-v3"
    if name.startswith("dragon-v8"):
        return "dragon-v8"
    if name.startswith("dragon-v7"):
        return "dragon-v7"
    if name.startswith("dragon-v6"):
        return "dragon-v6"
    if name.startswith("dragon") or name.startswith("drg-"):
        return "dragon"
    if name.startswith("cockson-OG"):
        return "cockson-OG"
    if name.startswith("cockson-v6"):
        return "cockson-v6"
    if name.startswith("cockson-v5"):
        return "cockson-v5"
    if name.startswith("cockson-v4") or name == "cockson" or name.startswith("cck-"):
        return "cockson-v4"
    if name.startswith("cockson-v3") or name.startswith("cck3-"):
        return "cockson-v3"
    if name.startswith("cockson-v2"):
        return "cockson-v2"
    return name

run_hdr = " ".join(f"{f'Run{i+1}':>10}" for i in range(num_runs))
width = 14 + 11 * num_runs + 28
out_lines = []
out_lines.append("=" * width)
out_lines.append(f" TOURNAMENT SUMMARY ({num_runs} RUNS | 10s AUCTIONS + 500ms RATE LIMIT)")
out_lines.append("=" * width)
out_lines.append(f"{'Bot':<14} {run_hdr} {'AvgScore':>11} {'AvgRank':>8} {'Top3':>6}")
out_lines.append("-" * width)

fam_scores = defaultdict(list)
fam_ranks = defaultdict(list)

for bot in all_bots:
    cols = []
    scores = []
    ranks = []
    top3 = 0
    for r in runs:
        if bot in r:
            rk, sc = r[bot]
            cols.append(f"{sc:>10}")
            scores.append(sc)
            ranks.append(rk)
            if rk <= 3:
                top3 += 1
            fam = family_of(bot)
            fam_scores[fam].append(sc)
            fam_ranks[fam].append(rk)
        else:
            cols.append(f"{'-':>10}")
    avg_sc = sum(scores) / len(scores) if scores else 0.0
    avg_rk = sum(ranks) / len(ranks) if ranks else 0.0
    out_lines.append(
        f"{bot:<14} {' '.join(cols)} {avg_sc:>11,.0f} {avg_rk:>8.2f} {top3:>4}/{num_runs}"
    )

out_lines.append("")
out_lines.append("-" * 64)
out_lines.append(f"{'Family':<14} {'Entries':>8} {'AvgScore':>14} {'AvgRank':>10} {'BestScore':>12}")
out_lines.append("-" * 64)
for fam in sorted(fam_scores, key=lambda k: sum(fam_scores[k]) / len(fam_scores[k]), reverse=True):
    sc = fam_scores[fam]
    rk = fam_ranks[fam]
    out_lines.append(
        f"{fam:<14} {len(sc):>8} {sum(sc)/len(sc):>14,.0f} {sum(rk)/len(rk):>10.2f} {max(sc):>12,}"
    )
out_lines.append("=" * width)

text = "\n".join(out_lines) + "\n"
print("\n" + text)
with open(summary_path, "w", encoding="utf-8") as f:
    f.write(text)
PY

ln -sfn "$SUMMARY_FILE" "$LOG_DIR/tournament_10s_latest_summary.txt"
echo "Summary saved to: $SUMMARY_FILE (symlink: $LOG_DIR/tournament_10s_latest_summary.txt)"
