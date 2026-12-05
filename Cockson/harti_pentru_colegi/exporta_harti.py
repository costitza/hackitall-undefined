"""Scrie hărțile de turneu ca arhive .zip, gata de încărcat pe orice server Spice Rush (Map Management din
interfața de admin sau POST /admin/map/upload). Sunt exact hărțile pe care le folosește turneu.py (aceeași funcție, harti/generare.py).

    python exporta_harti.py                          # 3 hărți (noi, colegi, dragon), seed 1, 20 de echipe
    python exporta_harti.py --tip dragon --seed 1 2 3
    python exporta_harti.py --marfa natural          # raportul de marfă dat de fiecare generator
    python exporta_harti.py --marfa 0.5              # marfă fixă: capacitate = 0,5 × populație × 1,5

Fiecare .zip are alături un .json cu harta în clar (magazine, zone, furnizori) și raportul de marfă.
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from harti import generare as g


def genereaza(tip: str, seed: int, n_echipe: int, marfa: str) -> dict:
    h = g.harta_pentru_meci(0, seed, n_echipe, tip, marfa)[1]     # exact funcția apelată de turneu.py
    h["name"] = f"{tip}-{seed}"
    return h


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tip", nargs="+", default=list(g.TIPURI_HARTA), choices=g.TIPURI_HARTA)
    ap.add_argument("--seed", nargs="+", type=int, default=[1])
    ap.add_argument("--echipe", type=int, default=20)
    ap.add_argument("--marfa", default="aleator", help="aleator (ca turneul) / natural / un număr, ex. 0.5")
    ap.add_argument("--iesire", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "harti_exportate"))
    a = ap.parse_args()
    os.makedirs(a.iesire, exist_ok=True)
    if not os.path.exists(g.FISIER_CONTUR):
        sys.exit(f"Lipsește conturul hărții ({g.FISIER_CONTUR}); e player-console/assets/outline.json din repo.")
    for tip in a.tip:
        for seed in a.seed:
            h = genereaza(tip, seed, a.echipe, a.marfa)
            baza = os.path.join(a.iesire, h["name"])
            with open(baza + ".zip", "wb") as f:
                f.write(g.harta_zip(h))
            pop = sum(z["population"] for z in h["zones"])
            cap = sum(s["capacityPerTick"] for s in h["suppliers"])
            with open(baza + ".json", "w", encoding="utf-8") as f:
                json.dump({"nume": h["name"], "tip": tip, "seed": seed, "marfa": round(cap / (1.5 * pop), 3),
                           "magazine": h["stores"], "zone": h["zones"], "furnizori": h["suppliers"]},
                          f, indent=1, ensure_ascii=False)
            print(f"{baza}.zip: {len(h['stores'])} magazine, {len(h['zones'])} zone, {len(h['suppliers'])} furnizori, "
                  f"marfă {cap / (1.5 * pop):.2f} × cererea")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    main()
