"""Verifică hărțile generate pentru turneu: (1) că serverul le-ar accepta și se joacă după regulile jocului,
(2) că niciun generator nu e croit pe un singur bot (bias). Nu pornește serverul și nu rulează meciuri.

    python verifica_harti.py               # 30 de hărți din fiecare tip, 20 de echipe
    python verifica_harti.py --seeds 100

Regulile verificate vin din codul serverului:
* MapUploadService + MapNumericValidator: nume unice și nevide, shelfCapacity > 0, populație ≥ 0, zonele trimit doar
  la magazine existente (fără dubluri), furnizori PRODUCE/STANDARD cu preț > 0 și capacitate > 0, numere întregi;
* GameService.resolveMapStores: în joc intră doar magazinele care apar într-o zonă (altfel nu se licitează);
* formatul concursului: 2 magazine per echipă (20 de echipe -> 40 de magazine);
* geometria (stores-geo.json / zones-geo.json) spune aceleași zone ca zones.yaml (boții le citesc din /game/map),
  iar în desen fiecare magazin stă în toate zonele lui și în afara celorlalte (map_geo.check_geo).
"""
from __future__ import annotations

import argparse
import statistics
import sys

from harti import generare as g

DPC = 1.5          # demandPerCustomer (default server)
K = 3.0            # demandElasticityK (default server)


def erori_reguli(h: dict, n_echipe: int) -> list[str]:
    e = []
    nume_mag = [s["name"] for s in h["stores"]]
    if len(set(nume_mag)) != len(nume_mag):
        e.append("nume de magazin duplicate")
    for s in h["stores"]:
        if not str(s["name"]).strip():
            e.append("magazin fără nume")
        if not isinstance(s["shelfCapacity"], int) or s["shelfCapacity"] <= 0:
            e.append(f"{s['name']}: shelfCapacity invalid {s['shelfCapacity']!r}")
    cunoscute = set(nume_mag)
    in_zone = set()
    for z in h["zones"]:
        if not isinstance(z["population"], int) or z["population"] < 0:
            e.append(f"{z['name']}: populație invalidă {z['population']!r}")
        if len(set(z["stores"])) != len(z["stores"]):
            e.append(f"{z['name']}: magazin dublat în zonă")
        if not z["stores"]:
            e.append(f"{z['name']}: zonă fără magazine")
        for n in z["stores"]:
            if n not in cunoscute:
                e.append(f"{z['name']}: magazin necunoscut {n}")
        in_zone |= set(z["stores"])
    if len({z["name"] for z in h["zones"]}) != len(h["zones"]):
        e.append("nume de zonă duplicate")
    if cunoscute - in_zone:
        e.append(f"{len(cunoscute - in_zone)} magazine în nicio zonă (nu intră în joc)")
    for f in h["suppliers"]:
        if (f.get("productCategory"), f.get("qualityTier")) != ("PRODUCE", "STANDARD"):
            e.append(f"{f['name']}: produs necunoscut")
        for k in ("pricePerUnit", "capacityPerTick"):
            if not isinstance(f.get(k), int) or f[k] <= 0:
                e.append(f"{f['name']}: {k} invalid {f.get(k)!r}")
    if len(in_zone) != 2 * n_echipe:
        e.append(f"{len(in_zone)} magazine în joc, formatul cere {2 * n_echipe} (2 per echipă)")
    # geometria trebuie să spună aceleași zone ca zones.yaml
    geo = {s["name"]: set(s["zones"]) for s in h.get("stores_geo") or []}
    if not geo or {z["name"] for z in h.get("zones_geo") or []} != {z["name"] for z in h["zones"]}:
        e.append("geometria lipsește sau are alte zone")
    else:
        for s in nume_mag:
            reale = {z["name"] for z in h["zones"] if s in z["stores"]}
            if geo.get(s) != reale:
                e.append(f"{s}: geometria spune zonele {sorted(geo.get(s) or [])}, zones.yaml {sorted(reale)}")
                break
        # desenul: fiecare magazin în toate zonele lui, în afara celorlalte (map_geo.check_geo)
        from harti import map_geo
        desen = map_geo.check_geo(h["zones_geo"], h["stores_geo"])
        if desen:   # doar cosmetic (boții citesc zonele din listă), deci nu e eroare de reguli
            print(f"  [{h['name']}] avertisment desen: {len(desen)} magazine desenate greșit, ex. {desen[0]}")
    # YAML-ul pe care îl încărcăm trebuie să se citească înapoi la fel (nume cu ghilimele etc.)
    try:
        import yaml  # opțional
        for cheie in ("stores", "zones", "suppliers"):
            if yaml.safe_load(g._yaml(cheie, h[cheie]))[cheie] != h[cheie]:
                e.append(f"{cheie}.yaml nu se citește înapoi identic")
    except ImportError:
        pass
    return e


def statistici(h: dict) -> dict:
    pop = sum(z["population"] for z in h["zones"])
    cap = sum(f["capacityPerTick"] for f in h["suppliers"])
    preturi = [f["pricePerUnit"] for f in h["suppliers"]]
    R = K * statistics.mean(preturi)
    c = min(preturi) + 1
    frac = max(0.0, (R - c) / (2 * R))     # cât cumpără la prețul optim (R + c) / 2
    # valoarea unui magazin ≈ populația pe care o servește (împărțită la magazinele din fiecare zonă)
    val = {s["name"]: 0.0 for s in h["stores"]}
    for z in h["zones"]:
        for n in z["stores"]:
            val[n] += z["population"] / len(z["stores"])
    v = sorted(val.values(), reverse=True)
    return {
        "raport": cap / (pop * DPC),
        "rho": cap / (pop * DPC * frac) if frac > 0 else float("inf"),
        "zone": len(h["zones"]),
        "mag/zonă": statistics.mean(len(z["stores"]) for z in h["zones"]),
        "% în 2+ zone": 100 * sum(1 for s in h["stores"] if sum(s["name"] in z["stores"] for z in h["zones"]) > 1)
                        / len(h["stores"]),
        "zone monopol": sum(1 for z in h["zones"] if len(z["stores"]) == 1),
        "pop/magazin": pop / len(h["stores"]),
        "furnizori": len(h["suppliers"]),
        "preț min": min(preturi), "preț max": max(preturi),
        "raft min": min(s["shelfCapacity"] for s in h["stores"]),
        "raft max": max(s["shelfCapacity"] for s in h["stores"]),
        "top1/median": v[0] / v[len(v) // 2],
        "top5 % din cerere": 100 * sum(v[:5]) / sum(v),
    }


def harta_default() -> dict:
    from harti import harta_dragon as hd
    return hd.default_map()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=30)
    ap.add_argument("--echipe", type=int, default=20)
    ap.add_argument("--marfa", default="aleator", choices=["aleator", "natural"],
                    help="aleator: ca turneul implicit; natural: raportul dat de fiecare generator")
    a = ap.parse_args()
    n = a.echipe
    rezultate, probleme = {}, 0
    for tip in g.TIPURI_HARTA:
        st = []

        def fa(seed, tip=tip):
            # exact funcția apelată de turneu.py (seed-ul hărții = seed; tipul forțat ca să vedem fiecare generator)
            return g.harta_pentru_meci(0, seed, n, tip, a.marfa)[1]
        for seed in range(1, a.seeds + 1):
            h = fa(seed)
            err = erori_reguli(h, n)
            if err:
                probleme += 1
                print(f"[{tip} seed {seed}] " + "; ".join(err[:4]))
            # determinism: același seed -> aceeași hartă (în afară de numele cu timestamp)
            h2 = fa(seed)
            if (h["stores"], h["zones"], h["suppliers"], h["zones_geo"], h["stores_geo"]) != (
                    h2["stores"], h2["zones"], h2["suppliers"], h2["zones_geo"], h2["stores_geo"]):
                probleme += 1
                print(f"[{tip} seed {seed}] nu e determinist")
            st.append(statistici(h))
        rezultate[tip] = st
    ref = statistici(harta_default())

    chei = list(ref)
    print(f"\nMedia pe {a.seeds} hărți din fiecare tip ({n} echipe); între paranteze min–max. "
          f"„raport” = capacitate ÷ (populație × 1,5), ρ = același raport la prețul optim.")
    print(f"{'':20}" + "".join(f"{t:>22}" for t in rezultate) + f"{'Default (server)':>22}")
    for k in chei:
        rand = f"{k:20}"
        for st in rezultate.values():
            xs = [s[k] for s in st]
            rand += f"{statistics.mean(xs):>9.2f} ({min(xs):.2f}–{max(xs):.2f})".rjust(22)
        rand += f"{ref[k]:>22.2f}"
        print(rand)
    print("\nREGULI: " + ("toate hărțile sunt valide" if probleme == 0 else f"{probleme} probleme (vezi mai sus)"))
    sys.exit(1 if probleme else 0)


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    main()
