"""Meci complet pe serverul de arenă Python (sim/arena_server.py), fără Java.

Pornește serverul și câte un proces pentru fiecare bot din listă, așteaptă finalul și afișează clasamentul.
Comenzile boților folosesc {key}, {ticks} și {server}; „Nume::comandă” dă numele afișat.

    py -3 -m sim.arena_local --ticks 500 --tick-ms 300 --round-s 3 --seed 1 ^
        --bot "Dragon-v4::python versiuni/v4/bot.py --api-key {key} --playing-ticks {ticks}" ^
        --bot "Cockson-v4::python ../Cockson/v4/pybot/bot.py --api-key {key} --playing-ticks {ticks}" --copies 12

Echipele rămase până la --teams sunt boți simpli (trainer/naive_bot.py).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shlex
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run(bots: list[tuple[str, str]], teams: int, ticks: int, tick_ms: int, round_s: int, seed: int,
        kind: str = "contest", port: int = 8095, logdir: str | None = None, fill: str = "naive",
        quiet: bool = True) -> dict:
    py = sys.executable
    logdir = logdir or os.path.join(ROOT, "trainer", "logs_py")
    os.makedirs(logdir, exist_ok=True)
    out = os.path.join(tempfile.gettempdir(), f"arena_{port}_{seed}.json")
    if os.path.exists(out):
        os.remove(out)
    server = f"http://127.0.0.1:{port}"
    procs = []
    srv = subprocess.Popen([py, "-m", "sim.arena_server", "--port", str(port), "--teams", str(teams),
                            "--ticks", str(ticks), "--tick-ms", str(tick_ms), "--round-s", str(round_s),
                            "--seed", str(seed), "--map", kind, "--out", out, "--start-wait", "90"],
                           cwd=ROOT, stdout=open(os.path.join(logdir, "server.log"), "w"), stderr=subprocess.STDOUT)
    time.sleep(1.5)
    labels = {}
    rnd = random.Random(seed)
    for i in range(1, teams + 1):
        key, team = f"arena-key-{i:02d}", f"Arena {i:02d}"
        if i <= len(bots):
            label, cmd = bots[i - 1]
            cmd = cmd.format(key=key, ticks=ticks, server=server)
            parts = shlex.split(cmd.replace("\\", "/"))
            if parts and parts[0].lower() in ("python", "python3", "py"):
                parts[0] = py
            if "--server" not in parts:
                parts += ["--server", server]
        else:
            style = "greedy" if (fill == "mix" and i % 2) else "naive"
            label = f"{'Lacom' if style == 'greedy' else 'Naiv'}-{i:02d}"
            parts = [py, "-m", "trainer.naive_bot", "--server", server, "--api-key", key,
                     "--bid-frac", f"{rnd.uniform(0.1, 0.45):.2f}", "--margin", f"{rnd.uniform(1.1, 1.8):.2f}",
                     "--qty", str(rnd.randint(10, 80)), "--style", style]
        labels[team] = label
        fn = os.path.join(logdir, f"{i:02d}-{label.replace(' ', '_')}.log")
        procs.append(subprocess.Popen(parts, cwd=ROOT, stdout=open(fn, "w"), stderr=subprocess.STDOUT))
    try:
        srv.wait()
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
    if not os.path.exists(out):
        return {"error": "fără rezultat (vezi server.log)"}
    with open(out, encoding="utf-8") as f:
        res = json.load(f)
    rows = sorted(((sc, labels.get(t, t), t, res["stores"].get(t, [])) for t, sc in res["scores"].items()),
                  reverse=True)
    res["ranking"] = [{"rank": i + 1, "label": l, "team": t, "score": sc, "stores": st}
                      for i, (sc, l, t, st) in enumerate(rows)]
    res["labels"] = labels
    if not quiet:
        print(format_ranking(res))
    return res


def format_ranking(res: dict) -> str:
    lines = []
    for r in res.get("ranking", []):
        lines.append(f"{r['rank']:3d}. {r['label']:<22} {r['score']:>12,}  magazine: {', '.join(r['stores']) or '-'}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--teams", type=int, default=20)
    ap.add_argument("--ticks", type=int, default=500)
    ap.add_argument("--tick-ms", type=int, default=300)
    ap.add_argument("--round-s", type=int, default=3)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--map", default="contest")
    ap.add_argument("--port", type=int, default=8095)
    ap.add_argument("--bot", action="append", default=[], help="Nume::comandă (se poate repeta)")
    ap.add_argument("--copies", type=int, default=1, help="câte copii din ULTIMUL --bot")
    ap.add_argument("--fill", default="naive", choices=["naive", "mix"])
    ap.add_argument("--logdir", default=None, help="unde se scriu log-urile boților (implicit trainer/logs_py)")
    ap.add_argument("--json", default=None, help="salvează rezultatul complet aici")
    a = ap.parse_args()
    bots = []
    for b in a.bot:
        name, cmd = b.split("::", 1) if "::" in b else (b.split()[1], b)
        bots.append((name, cmd))
    if bots and a.copies > 1:
        name, cmd = bots[-1]
        bots[-1] = (f"{name}-01", cmd)
        bots += [(f"{name}-{i:02d}", cmd) for i in range(2, a.copies + 1)]
    res = run(bots, a.teams, a.ticks, a.tick_ms, a.round_s, a.seed, a.map, a.port, logdir=a.logdir,
              fill=a.fill, quiet=False)
    if "error" in res:
        print(res["error"])
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump(res, f, indent=2)


if __name__ == "__main__":
    main()
