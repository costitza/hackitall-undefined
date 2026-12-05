#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG_DIR="$ROOT_DIR/scriptrunners/logs"
mkdir -p "$LOG_DIR"

TICKS=500
TICK_MS=1000
AUCTION_SEC=10
BID_COOLDOWN_MS=500
UNBIASED_ARCHETYPE="random"
HARTI_MOD="mix"
COCKSON_MOD="noi"
MARFA="aleator"
BASE_SEED="$(( (RANDOM % 9000) + 1000 ))"
SERVER="${SERVER:-http://localhost:8080}"
ADMIN_SECRET="${ADMIN_SECRET:-changeme-local}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --ticks) TICKS="$2"; shift 2 ;;
    --tick-ms) TICK_MS="$2"; shift 2 ;;
    --auction-sec) AUCTION_SEC="$2"; shift 2 ;;
    --bid-cooldown-ms) BID_COOLDOWN_MS="$2"; shift 2 ;;
    --archetype) UNBIASED_ARCHETYPE="$2"; shift 2 ;;
    --harti-mod) HARTI_MOD="$2"; shift 2 ;;
    --cockson-mod) COCKSON_MOD="$2"; shift 2 ;;
    --marfa) MARFA="$2"; shift 2 ;;
    --seed) BASE_SEED="$2"; shift 2 ;;
    --server) SERVER="$2"; shift 2 ;;
    --admin-secret) ADMIN_SECRET="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: bash scriptrunners/run_tournament_3maps.sh [options]"
      echo "  Runs 3 maps across all 3 generators:"
      echo "    M1: scriptrunners/unbiased_map_gen.py (--archetype, default: random)"
      echo "    M2: harti/generare.py (--harti-mod, default: mix)"
      echo "    M3: Cockson/harti_pentru_colegi/harti/generare.py (--cockson-mod, default: noi)"
      echo ""
      echo "  --seed <int>              Base RNG seed (default: random)"
      echo "  --marfa <mode>            Supply ratio for harti & cockson (default: aleator)"
      echo "  --ticks <int>             Playing ticks per map (default: 500)"
      echo "  --tick-ms <int>           Tick interval ms (default: 1000)"
      echo "  --auction-sec <int>       Auction round seconds (default: 10)"
      echo "  --bid-cooldown-ms <int>   Auction bid cooldown ms (default: 500)"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 1 ;;
  esac
done

TS="$(date +%Y%m%d_%H%M%S)"
SUMMARY_FILE="$LOG_DIR/tournament_3maps_${TS}_summary.txt"
ln -sfn "$SUMMARY_FILE" "$LOG_DIR/tournament_3maps_latest_summary.txt"

RUN_LOGS=()
RUN_LABELS=(
  "unbiased:${UNBIASED_ARCHETYPE}"
  "harti:${HARTI_MOD}"
  "cockson:${COCKSON_MOD}"
)

echo "================================================================"
echo " 3-Map Cross-Generator Tournament (20 Bots / 40 Stores)"
echo " M1: unbiased (${UNBIASED_ARCHETYPE}) | M2: harti/ (${HARTI_MOD}) | M3: Cockson (${COCKSON_MOD})"
echo " Config: TICKS=${TICKS} @ ${TICK_MS}ms | AUCTION=${AUCTION_SEC}s | COOLDOWN=${BID_COOLDOWN_MS}ms"
echo " Base Seed: $BASE_SEED | Server: $SERVER"
echo "================================================================"

# Map 1: User's unbiased_map_gen.py
seed1="$BASE_SEED"
echo ""
echo ">>> [Map 1/3] ${RUN_LABELS[0]} (seed=$seed1) <<<"
bash "$ROOT_DIR/scriptrunners/run_20p_v9.sh" \
  --server "$SERVER" --admin-secret "$ADMIN_SECRET" \
  --source unbiased --archetype "$UNBIASED_ARCHETYPE" --seed "$seed1" \
  --ticks "$TICKS" --tick-ms "$TICK_MS" \
  --auction-sec "$AUCTION_SEC" --bid-cooldown-ms "$BID_COOLDOWN_MS"
log1="$LOG_DIR/tournament_3maps_${TS}_m1_unbiased.log"
cp -f "$LOG_DIR/latest_20p_v9.log" "$log1"
RUN_LOGS+=("$log1")
echo ">>> [Map 1/3] Saved log -> $log1"
sleep 3

# Map 2: harti/generare.py
seed2=$((BASE_SEED + 101))
echo ""
echo ">>> [Map 2/3] ${RUN_LABELS[1]} (seed=$seed2) <<<"
bash "$ROOT_DIR/scriptrunners/run_20p_v9.sh" \
  --server "$SERVER" --admin-secret "$ADMIN_SECRET" \
  --source harti --mod "$HARTI_MOD" --marfa "$MARFA" --seed "$seed2" --match-nr 2 \
  --ticks "$TICKS" --tick-ms "$TICK_MS" \
  --auction-sec "$AUCTION_SEC" --bid-cooldown-ms "$BID_COOLDOWN_MS"
log2="$LOG_DIR/tournament_3maps_${TS}_m2_harti.log"
cp -f "$LOG_DIR/latest_20p_v9.log" "$log2"
RUN_LOGS+=("$log2")
echo ">>> [Map 2/3] Saved log -> $log2"
sleep 3

# Map 3: Cockson/harti_pentru_colegi/harti/generare.py
seed3=$((BASE_SEED + 202))
echo ""
echo ">>> [Map 3/3] ${RUN_LABELS[2]} (seed=$seed3) <<<"
bash "$ROOT_DIR/scriptrunners/run_20p_cockson_maps.sh" \
  --server "$SERVER" --admin-secret "$ADMIN_SECRET" \
  --mod "$COCKSON_MOD" --marfa "$MARFA" --seed "$seed3" --match-nr 3 \
  --ticks "$TICKS" --tick-ms "$TICK_MS" \
  --auction-sec "$AUCTION_SEC" --bid-cooldown-ms "$BID_COOLDOWN_MS"
log3="$LOG_DIR/tournament_3maps_${TS}_m3_cockson.log"
cp -f "$LOG_DIR/latest_20p_cockson_maps.log" "$log3"
RUN_LOGS+=("$log3")
echo ">>> [Map 3/3] Saved log -> $log3"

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
out.append(" 3-MAP CROSS-GENERATOR 20-BOT TOURNAMENT (sorted by TotalNW)")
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
