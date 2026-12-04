"""Serie automată de 3 runde (ca la concurs) pe serverul Java local: Dragon contra ultimelor modele ale colegilor.

Clasamentul concursului adună averea netă din toate cele 3 runde, deci seria raportează TOTALUL pe 3 runde,
pe fiecare bot și pe fiecare echipă de boți (Dragon / Cockson / Benjamin).

Setup-uri (--mod):
  impreuna  Dragon <versiune> + Dragon <comparatie> + Benjamin × N + Cockson × M, 3 runde (seed-urile date)
  separat   o serie de 3 runde cu <versiune>, apoi o serie de 3 runde cu <comparatie>, fiecare singur contra colegilor
  toate     impreuna, apoi separat (9 meciuri)

Înainte de fiecare serie se șterge dragon_memory.json, ca botul principal să pornească „de la zero” și să învețe
de la o rundă la alta exact ca la concurs. Copiile de comparație joacă fără memorie.
Log-urile fiecărei runde se păstrează în trainer/logs/serie_<data>/<setup>/runda<N>/ (altfel s-ar suprascrie).

    py -3 -m trainer.serie                                     # v8 + v6 împreună, seed 1,2,3
    py -3 -m trainer.serie --mod toate
    py -3 -m trainer.serie --versiune v8 --comparatie v6 --seeds 4,5,6 --benjamini 9 --cocksoni 9
"""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import sys
import time

from config import Params
from trainer.arena import HERE, ROOT, Admin, run_arena

TEAMS = 20


def lineup(main: str, extra: list[str], benjamini: int, cocksoni: int, bver: str, cver: str) -> tuple[list[str], int]:
    cmds = []
    for v in extra:
        cmds.append(f"Dragon-{v}::python versiuni/{v}/bot.py --api-key {{key}} --playing-ticks {{ticks}} --memory ''")
    for i in range(1, benjamini + 1):
        cmds.append(f"Benjamin-{bver}-{i:02d}::python ../benjamin/{bver}/main.py --api-key {{key}} "
                    f"--playing-ticks {{ticks}} --name ''")
    for i in range(1, cocksoni + 1):
        cmds.append(f"Cockson-{cver}-{i:02d}::python ../Cockson/{cver}/pybot/bot.py --api-key {{key}} "
                    f"--playing-ticks {{ticks}}")
    rest = TEAMS - 1 - len(cmds)
    if rest < 0:
        raise SystemExit(f"Prea mulți boți ({len(cmds) + 1}): maxim {TEAMS} echipe.")
    return cmds, rest


def group(label: str) -> str:
    if label.startswith("DRAGON") or label.startswith("Dragon"):
        return label.split(" (")[0].replace("DRAGON ", "Dragon-")
    if label.startswith("Benjamin"):
        return "Benjamin (cel mai bun)"
    if label.startswith("Cockson"):
        return "Cockson (cel mai bun)"
    return "alții"


def accounting_line(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = [ln.strip() for ln in f if "CONTABILITATE" in ln]
        return lines[-1].split("CONTABILITATE", 1)[1].strip(" |") if lines else "-"
    except OSError:
        return "-"


def run_series(name: str, main: str, extra: list[str], seeds: list[int], a, outdir: str) -> dict:
    mem = os.path.join(ROOT, "dragon_memory.json")
    if os.path.exists(mem):
        os.remove(mem)                              # botul principal pornește fără memorie (ca la concurs)
    cmds, rest = lineup(main, extra, a.benjamini, a.cocksoni, a.benjamin_ver, a.cockson_ver)
    totals: dict[str, int] = {}
    per_round = []
    for k, seed in enumerate(seeds, 1):
        print(f"\n=== {name}: runda {k}/{len(seeds)} (seed {seed}) — Dragon {main}"
              + (f" + {', '.join(extra)}" if extra else "") + f", {a.benjamini} Benjamin, {a.cocksoni} Cockson ===",
              flush=True)
        t0 = time.time()
        r = run_arena(Params(), TEAMS, a.ticks, a.tick_ms, a.round_s, a.map, seed, f"naive:{rest}", cmds,
                      a.server, a.secret, None, me_script=f"versiuni/{main}/bot.py")
        rows = r["standings"]
        best: dict[str, int] = {}
        for e in rows:
            g = group(e["bot"])
            best[g] = max(best.get(g, 0), e["score"])
        for g, v in best.items():
            totals[g] = totals.get(g, 0) + v
        rd = os.path.join(outdir, name, f"runda{k}")
        os.makedirs(rd, exist_ok=True)
        for fn in glob.glob(os.path.join(HERE, "logs", "*.log")) + [os.path.join(HERE, "logs", "roster.txt")]:
            if os.path.exists(fn) and os.path.getmtime(fn) >= t0 - 5:
                shutil.copy2(fn, rd)
        acc = accounting_line(os.path.join(HERE, "logs", "me.log"))
        per_round.append((seed, best, acc))
        print(f"Runda {k}: " + ", ".join(f"{g} {v:,}" for g, v in sorted(best.items(), key=lambda x: -x[1])
                                          if g != "alții"))
        print(f"  Contabilitate Dragon {main}: {acc}")
    return {"name": name, "totals": totals, "rounds": per_round}


def report(results: list[dict]) -> str:
    out = []
    for res in results:
        out.append(f"\n##### {res['name']} — TOTAL pe {len(res['rounds'])} runde (avere netă adunată) #####")
        rows = sorted(((g, v) for g, v in res["totals"].items() if g != "alții"), key=lambda x: -x[1])
        for i, (g, v) in enumerate(rows, 1):
            out.append(f"  {i}. {g:<26} {v:>12,}")
        out.append("  Pe runde:")
        for seed, best, acc in res["rounds"]:
            out.append(f"    seed {seed}: " + ", ".join(f"{g} {v:,}" for g, v in sorted(best.items(), key=lambda x: -x[1])
                                                    if g != "alții"))
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--versiune", default="v8", help="botul principal (versiuni/<v>/bot.py)")
    ap.add_argument("--comparatie", default="v6", help="versiunea cu care comparăm (gol = fără)")
    ap.add_argument("--mod", default="impreuna", choices=["impreuna", "separat", "toate"])
    ap.add_argument("--seeds", default="1,2,3")
    ap.add_argument("--benjamini", type=int, default=9)
    ap.add_argument("--cocksoni", type=int, default=9)
    ap.add_argument("--benjamin-ver", default="version6")
    ap.add_argument("--cockson-ver", default="v4")
    ap.add_argument("--ticks", type=int, default=500)
    ap.add_argument("--tick-ms", type=int, default=500)
    ap.add_argument("--round-s", type=int, default=10)
    ap.add_argument("--map", default="contest")
    ap.add_argument("--server", default="http://127.0.0.1:8080")
    ap.add_argument("--secret", default="changeme-local")
    a = ap.parse_args()
    seeds = [int(x) for x in a.seeds.split(",") if x.strip()]
    comp = a.comparatie.strip()

    try:
        Admin(a.server, a.secret).get("/admin/status")
    except Exception as e:
        print(f"Serverul nu răspunde la {a.server} ({e}).\nPornește-l întâi:\n"
              "  cd C:\\Users\\Boy\\SpiceRush\\game-server\n"
              "  .\\apache-maven-3.9.9\\bin\\mvn.cmd spring-boot:run \"-Dspring-boot.run.profiles=local\"")
        sys.exit(1)

    stamp = time.strftime("%Y%m%d_%H%M%S")
    outdir = os.path.join(HERE, "logs", f"serie_{stamp}")
    os.makedirs(outdir, exist_ok=True)
    n_matches = len(seeds) * ({"impreuna": 1, "separat": 2 if comp else 1, "toate": 3 if comp else 2}[a.mod])
    est = n_matches * (40 * (a.round_s + 1) + a.ticks * a.tick_ms / 1000 + 60) / 60
    print(f"Serie: {n_matches} meciuri, ~{est:.0f} minute. Rezultatele: {outdir}", flush=True)

    results = []
    if a.mod in ("impreuna", "toate"):
        results.append(run_series(f"impreuna_{a.versiune}" + (f"_{comp}" if comp else ""), a.versiune,
                                  [comp] if comp else [], seeds, a, outdir))
    if a.mod in ("separat", "toate"):
        results.append(run_series(f"singur_{a.versiune}", a.versiune, [], seeds, a, outdir))
        if comp:
            results.append(run_series(f"singur_{comp}", comp, [], seeds, a, outdir))

    text = report(results)
    print(text)
    with open(os.path.join(outdir, "rezumat.txt"), "w", encoding="utf-8") as f:
        f.write(text)
    print(f"Rezumatul e salvat în {os.path.join(outdir, 'rezumat.txt')}")


if __name__ == "__main__":
    main()
