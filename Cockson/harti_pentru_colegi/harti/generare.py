"""Tot ce decide harta unui meci din turneul local, într-un singur fișier.

Turneul (turneu.py, funcția un_meci) apelează doar `harta_pentru_meci`, de la finalul fișierului. Ea primește doar
seed-ul turneului, numărul meciului și câte echipe sunt; numele boților nu ajung aici, deci harta nu poate depinde de
cine joacă.
  1. generatorul: rotație noi -> colegi -> dragon, deci fiecare bot joacă la fel de des pe harta fiecărui autor;
  2. seed-ul hărții: seed_turneu × 1000 + nr_meci (același --seed = aceleași hărți, orice turneu se poate verifica);
  3. marfa (seteaza_marfa): capacitate ÷ (populație × 1,5) trasă din seed în 0,4–1,5, la fel pentru toate generatoarele.
     Înainte raportul venea la pachet cu generatorul (al nostru și al lui Benjamin mereu 1,25, al lui Dragon mereu
     0,16–0,72) și nu se putea spune dacă un bot câștigă din structura hărții sau din lipsa de marfă.

genereaza_harta = generatorul nostru (proporțiile hărții Default a serverului). harta_scriptrunners.py (Benjamin) și
harta_dragon.py și map_geo.py (Dragon) sunt copiate neschimbate; harta_colegi / harta_dragon de aici doar le apelează și adaugă
geometria pentru interfață. Dovada: verifica_harti.py (regulile serverului + comparația tipurilor), rezultatul pe 300 de
hărți în raport_verificare.txt.
"""
from __future__ import annotations

import json
import math
import os
import random
import time

AICI = os.path.dirname(os.path.abspath(__file__))
# fundalul hărții Default (player-console/assets/outline.json din repo); în folderul pentru colegi e copiat aici
FISIER_CONTUR = os.path.join(os.path.dirname(os.path.dirname(AICI)), "player-console", "assets", "outline.json")
if not os.path.exists(FISIER_CONTUR):
    FISIER_CONTUR = os.path.join(AICI, "outline.json")


DEFAULT_FURNIZORI = [  # ca în suppliers.yaml de pe server (preț, capacitate pentru 24 de magazine)
    ("Amber Supply Cooperative", 23, 746), ("Sandfire Spice Company", 18, 593), ("Lantern Carriers", 22, 724),
    ("Mirage Caravan", 19, 621), ("Saltglass Supply Cooperative", 23, 757), ("Dawnfire Caravan", 24, 793),
    ("Frankincense Trade Combine", 24, 793),
]


def genereaza_harta(n_magazine: int, seed: int) -> dict:
    """Hartă cu n_magazine, cu aceleași proporții ca harta Default a serverului:
    ~112 locuitori per magazin, ~3,7 magazine per zonă, 21% din magazine în 2 zone, minim 2 magazine
    în fiecare zonă (fără monopol), capacitatea furnizorilor scalată cu numărul de magazine."""
    rnd = random.Random(seed)
    n_zone = max(2, round(n_magazine * 1.21 / 3.7))
    pop_total = 2680 * n_magazine / 24
    greutati = [rnd.uniform(0.63, 1.37) for _ in range(n_zone)]
    zone = [{"name": f"Zona {seed}-{i + 1}", "population": int(pop_total * g / sum(greutati)), "stores": []}
            for i, g in enumerate(greutati)]
    # Zonele sunt împrăștiate aleator în bazinul jucabil al hărții Default (nu pe grilă), cu raze diferite;
    # cercurile vecine se suprapun, iar un magazin din 2 zone stă în suprapunerea a două zone vecine.
    X0, X1, Y0, Y1 = 0.21, 0.60, 0.10, 0.29
    r_baza = 0.66 * math.sqrt((X1 - X0) * (Y1 - Y0) / n_zone)
    raze = [r_baza * rnd.uniform(0.8, 1.25) for _ in range(n_zone)]
    centre: list[tuple[float, float]] = []
    dist_min = 1.25 * r_baza
    while len(centre) < n_zone:
        for _ in range(4000):
            c = (rnd.uniform(X0, X1), rnd.uniform(Y0, Y1))
            if all(math.dist(c, o) >= dist_min for o in centre):
                centre.append(c)
                break
        else:                                           # nu mai încape: relaxăm distanța minimă
            dist_min *= 0.93
    vecini = {i: [j for j in range(n_zone) if j != i and
                  math.dist(centre[i], centre[j]) < 0.88 * (raze[i] + raze[j])] for i in range(n_zone)}
    magazine = [{"name": f"Outpost {seed}-{i + 1}", "shelfCapacity": rnd.choice([220, 310, 310, 350, 390, 400, 440])}
                for i in range(n_magazine)]
    ordine = list(range(n_magazine))
    rnd.shuffle(ordine)
    zona_mag: dict[str, list[int]] = {}
    for k, i in enumerate(ordine):                      # câte 2 în fiecare zonă, restul după populație
        zi = k % n_zone if k < 2 * n_zone else rnd.choices(range(n_zone), weights=greutati)[0]
        zone[zi]["stores"].append(magazine[i]["name"])
        zona_mag[magazine[i]["name"]] = [zi]
    for m in magazine:                                  # 21% servesc și o zonă vecină
        prima = zona_mag[m["name"]][0]
        if rnd.random() < 0.21 and vecini[prima]:
            a_doua = rnd.choice(vecini[prima])
            zone[a_doua]["stores"].append(m["name"])
            zona_mag[m["name"]].append(a_doua)
    culori = ["#617dd1", "#99d161", "#61d1d1", "#d161b5", "#61d17d", "#d16161", "#d1b561", "#9961d1"]
    zone_geo = [{"name": z["name"], "population": z["population"], "c": culori[i % len(culori)],
                 "center": [round(centre[i][0], 5), round(centre[i][1], 5)],
                 "radiusMeters": int(raze[i] * 111_320)} for i, z in enumerate(zone)]
    magazine_geo = []
    pozitii: list[tuple[float, float]] = []
    dist_mag = 0.33 * r_baza                            # markerele nu se suprapun pe hartă
    for m in magazine:
        zs = zona_mag[m["name"]]
        incercari = []
        for _ in range(60):
            x, y = _pozitie_magazin(rnd, zs, centre, raze)
            d = min((math.dist((x, y), q) for q in pozitii), default=9.0)
            incercari.append((d, x, y))
            if d >= dist_mag:
                break
        _, x, y = max(incercari)
        pozitii.append((x, y))
        magazine_geo.append({"name": m["name"], "shelfCapacity": m["shelfCapacity"], "lng": round(x, 5),
                             "lat": round(y, 5), "zones": [zone[j]["name"] for j in zs]})
    scala = n_magazine / 24
    furnizori = [{"name": f"{n} {seed}", "productCategory": "PRODUCE", "qualityTier": "STANDARD",
                  "pricePerUnit": p, "capacityPerTick": int(c * scala)} for n, p, c in DEFAULT_FURNIZORI]
    return {"name": f"turneu-{n_magazine}-{seed}-{int(time.time())}", "stores": magazine, "zones": zone,
            "suppliers": furnizori, "stores_geo": magazine_geo, "zones_geo": zone_geo}


def _pozitie_magazin(rnd: random.Random, zs: list[int], centre, raze) -> tuple[float, float]:
    """Un punct în zona magazinului; pentru 2 zone, în suprapunerea lor (pe axa radicală)."""
    if len(zs) == 2:
        (x1, y1), (x2, y2) = centre[zs[0]], centre[zs[1]]
        r1, r2 = raze[zs[0]], raze[zs[1]]
        # pe coarda comună a celor două cercuri (axa radicală), cât timp rămâne în ambele
        dx, dy = x2 - x1, y2 - y1
        L = math.hypot(dx, dy) or 1e-9
        a_ = min(r1 * 0.95, max(L - r2 * 0.95, (L * L + r1 * r1 - r2 * r2) / (2 * L)))
        jum = math.sqrt(max(0.0, min(r1 * r1 - a_ * a_, r2 * r2 - (L - a_) ** 2))) * 0.75
        t = rnd.uniform(-jum, jum)
        x, y = x1 + dx / L * a_ - dy / L * t, y1 + dy / L * a_ + dx / L * t
    else:
        ung, d = rnd.uniform(0, 2 * math.pi), raze[zs[0]] * math.sqrt(rnd.uniform(0.05, 0.6))
        x, y = centre[zs[0]][0] + d * math.cos(ung), centre[zs[0]][1] + d * math.sin(ung)
    return x, y


def _yaml(cheie: str, elemente: list[dict]) -> str:
    linii = [f"{cheie}:"]
    for el in elemente:
        for j, (k, v) in enumerate(el.items()):
            pre = "  - " if j == 0 else "    "
            if isinstance(v, list):
                linii.append(f"{pre}{k}:")
                linii += [f"      - \"{x}\"" for x in v]
            elif isinstance(v, str):
                linii.append(f"{pre}{k}: \"{v}\"")
            else:
                linii.append(f"{pre}{k}: {v}")
    return "\n".join(linii) + "\n"


TIPURI_HARTA = ("noi", "colegi", "dragon", "unbiased")   # --harta mix le alternează de la un meci la altul
MARFA_MIN, MARFA_MAX = 0.4, 1.5              # --marfa aleator: capacitate ÷ (populație × 1,5) în intervalul ăsta


def seteaza_marfa(harta: dict, raport: float) -> None:
    """Scalează capacitatea furnizorilor ca Σ capacitate = raport × populație × 1,5 (cererea la preț 0).

    Fără asta raportul vine la pachet cu generatorul: al nostru și al lui Benjamin dau mereu 1,25 (ca serverul de
    test), al lui Dragon mereu 0,16–0,72. Atunci un bot care câștigă pe harta lui Dragon poate câștiga din structura
    hărții sau din lipsa de marfă, și nu se mai poate spune care. Organizatorii: raportul diferă de la hartă la hartă.
    Prețurile și împărțirea capacității între furnizori rămân cele ale generatorului."""
    pop = sum(z["population"] for z in harta["zones"])
    cap = sum(f["capacityPerTick"] for f in harta["suppliers"])
    k = raport * pop * 1.5 / cap
    for f in harta["suppliers"]:
        f["capacityPerTick"] = max(1, int(f["capacityPerTick"] * k))


def harta_colegi(n_echipe: int, seed: int) -> dict:
    """Harta generatorului din scriptrunners (Benjamin), cu parametrii lui impliciți: 13 zone, hub-uri pe 2-3 zone,
    furnizori = 1,13 × cererea. Copiat în harti/ (repo-ul de pe GitHub doar se citește)."""
    from . import harta_scriptrunners as hs
    nume = f"colegi-{seed}-{int(time.time())}"
    f = hs.generate_map_data(seed=seed, name=nume, description="turneu", players=n_echipe, stores_per_player=2,
                             zone_count=13, supplier_count=12, pop_per_player=335, demand_per_customer=1.66,
                             supplier_mult=1.13)
    zones_geo, stores_geo = json.loads(f["zones-geo.json"]), json.loads(f["stores-geo.json"])
    furnizori, cur = [], None
    for linie in f["suppliers.yaml"].splitlines()[1:]:
        k, _, v = linie.strip().lstrip("- ").partition(": ")
        if linie.strip().startswith("- "):
            cur = {}
            furnizori.append(cur)
        cur[k] = int(v) if v.isdigit() else v
    return {"name": nume, "stores": [{"name": s["name"], "shelfCapacity": s["shelfCapacity"]} for s in stores_geo],
            "zones": [{"name": z["name"], "population": z["population"],
                       "stores": [s["name"] for s in stores_geo if z["name"] in s["zones"]]} for z in zones_geo],
            "suppliers": furnizori, "stores_geo": stores_geo, "zones_geo": zones_geo}


def harta_dragon(seed: int) -> dict:
    """Harta „contest” din simulatorul lui Dragon (40 de magazine, 13 zone, 4-8 furnizori cu capacitate aleatoare,
    de obicei mult sub cerere). Fără geometrie: zonele pe un cerc, magazinele între centrele zonelor lor."""
    from . import harta_dragon as hd
    h = hd.generate_map("contest", seed)
    h["name"] = f"dragon-{seed}-{int(time.time())}"
    n = len(h["zones"])
    cx, cy, R = 0.405, 0.195, 0.08
    centre = [(cx + R * math.cos(2 * math.pi * i / n), cy + 0.6 * R * math.sin(2 * math.pi * i / n))
              for i in range(n)]
    h["zones_geo"] = [{"name": z["name"], "population": z["population"], "c": "#617dd1",
                       "center": [round(centre[i][0], 5), round(centre[i][1], 5)], "radiusMeters": 2600}
                      for i, z in enumerate(h["zones"])]
    rnd = random.Random(seed)
    h["stores_geo"] = []
    for s in h["stores"]:
        zs = [i for i, z in enumerate(h["zones"]) if s["name"] in z["stores"]]
        x = sum(centre[i][0] for i in zs) / len(zs) + rnd.uniform(-0.012, 0.012)
        y = sum(centre[i][1] for i in zs) / len(zs) + rnd.uniform(-0.012, 0.012)
        h["stores_geo"].append({"name": s["name"], "shelfCapacity": s["shelfCapacity"], "lng": round(x, 5),
                                "lat": round(y, 5), "zones": [h["zones"][i]["name"] for i in zs]})
    return h


def harta_unbiased(n_echipe: int, seed: int) -> dict:
    """Generatorul „unbiased” al colegului (scriptrunners/unbiased_map_gen.py, copiat neschimbat în harta_unbiased.py):
    7 arhetipuri (hub central, populație Pareto, penurie, abundență, arhipelag, două metropole, haotic), ~2× mai
    mulți locuitori pe magazin decât Default și zone foarte inegale. Arhetipul se alege din seed."""
    from . import harta_unbiased as hu
    files, meta = hu.generate_unbiased_map(seed=seed, archetype="random", players=n_echipe, stores_per_player=2)
    zones_geo, stores_geo = json.loads(files["zones-geo.json"]), json.loads(files["stores-geo.json"])
    furnizori, cur = [], None
    for linie in files["suppliers.yaml"].splitlines()[1:]:
        k, _, v = linie.strip().lstrip("- ").partition(": ")
        if not k:
            continue
        if linie.strip().startswith("- "):
            cur = {}
            furnizori.append(cur)
        v = v.strip().strip('"')
        cur[k] = int(v) if v.isdigit() else v
    return {"name": f"unbiased-{meta['archetype']}-{seed}-{int(time.time())}", "arhetip": meta["archetype"],
            "stores": [{"name": s["name"], "shelfCapacity": s["shelfCapacity"]} for s in stores_geo],
            "zones": [{"name": z["name"], "population": z["population"],
                       "stores": [s["name"] for s in stores_geo if z["name"] in s["zones"]]} for z in zones_geo],
            "suppliers": furnizori, "stores_geo": stores_geo, "zones_geo": zones_geo}


def harta_zip(harta: dict) -> bytes:
    """Arhiva .zip pe care o acceptă POST /admin/map/upload (și Map Management din interfața de admin)."""
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("map.yaml", f"name: \"{harta['name']}\"\ndescription: \"harta de turneu\"\n")
        z.writestr("stores.yaml", _yaml("stores", harta["stores"]))
        z.writestr("zones.yaml", _yaml("zones", harta["zones"]))
        z.writestr("suppliers.yaml", _yaml("suppliers", harta["suppliers"]))
        # geometria: fără ea interfața nu poate desena harta, iar /game/map nu spune boților zonele
        if harta.get("outline"):
            # relief + bazin desenate de map_geo.py (Dragon); „desert-planet” în nume alege tema deșertului
            contur = dict(harta["outline"])
            contur["name"] = f"desert-planet — {harta['name']}"
        else:
            contur = _contur_default(harta)
        z.writestr("outline.json", json.dumps(contur))
        z.writestr("stores-geo.json", json.dumps(harta["stores_geo"]))
        z.writestr("zones-geo.json", json.dumps(harta["zones_geo"]))
    return buf.getvalue()


def _contur_default(harta: dict) -> dict:
    """Fundalul hărții Default, cu bbox-ul strâns pe zone (folosit doar dacă harta n-are geometrie map_geo)."""
    with open(FISIER_CONTUR, encoding="utf-8") as f:
        contur = json.load(f)
    contur["name"] = harta["name"]
    # Interfața încadrează harta după bbox: cel al hărții Default e de ~3 ori mai mare decât zonele.
    xs = [(z["center"][0] - z["radiusMeters"] / 111_320, z["center"][0] + z["radiusMeters"] / 111_320)
          for z in harta["zones_geo"]]
    ys = [(z["center"][1] - z["radiusMeters"] / 111_320, z["center"][1] + z["radiusMeters"] / 111_320)
          for z in harta["zones_geo"]]
    x0, x1 = min(a for a, _ in xs), max(b for _, b in xs)
    y0, y1 = min(a for a, _ in ys), max(b for _, b in ys)
    mx, my = 0.12 * (x1 - x0), 0.12 * (y1 - y0)
    contur["bbox"] = {"minLng": x0 - mx, "minLat": y0 - my, "maxLng": x1 + mx, "maxLat": y1 + my}
    return contur


def adauga_geometria(harta: dict, seed: int) -> None:
    """Geometria pentru consolă cu renderer-ul lui Dragon (map_geo.py, copiat neschimbat din dragon/sim):
    relief cu curbe de nivel, bazin, zonele așezate cu forțe (zonele cu magazine comune se suprapun, restul nu se
    ating), fiecare magazin în toate zonele lui și în afara celorlalte. Înlocuiește geometria fiecărui generator,
    deci toate tipurile de hartă arată la fel în consolă. Nu schimbă magazinele, zonele sau furnizorii."""
    from . import map_geo
    # Așezarea cu forțe nu reușește mereu (~2% din hărți: un magazin iese puțin din cercul zonei; la ~1% din hărțile
    # „dragon” topologia nici nu se poate desena cu cercuri). Asta e doar desen — boții citesc zonele din listă — dar reîncercăm cu alt seed de desen și păstrăm varianta cea mai curată.
    best = None
    for k in range(8):
        geo = map_geo.build_geo(harta, seed + 100_003 * k)
        n = len(map_geo.check_geo(geo[1], geo[2]))
        if best is None or n < best[0]:
            best = (n, geo)
        if n == 0:
            break
    harta["outline"], harta["zones_geo"], harta["stores_geo"] = best[1]


def variaza_harta(harta: dict, seed: int) -> dict:
    """Variație mare peste orice generator (seed-uit, reproductibil), ca boții să nu se obișnuiască cu o singură
    structură: populații între zone foarte diferite și populație totală diferită, 3-12 furnizori cu prețuri 12-36,
    capacitate împărțită inegal, rafturi 150-600 și magazine mutate între zone (aglomerări, zone cu 1 magazin,
    0-45% magazine în 2 zone). Marfa totală (capacitate ÷ cerere) se setează după, prin seteaza_marfa."""
    rnd = random.Random(seed * 31337 + 7)
    zone, mag = harta["zones"], harta["stores"]
    # populații: total × 0,5-1,8, iar între zone lognormal (unele zone de 5-10 ori mai mari decât altele)
    total = sum(z["population"] for z in zone) * rnd.uniform(0.5, 1.8)
    sigma = rnd.uniform(0.2, 1.0)
    g = [math.exp(rnd.gauss(0, sigma)) for _ in zone]
    for z, w in zip(zone, g):
        z["population"] = max(20, int(total * w / sum(g)))
    # furnizori: număr, prețuri și cote de capacitate noi (marfa totală o fixează apoi seteaza_marfa)
    cap = sum(f["capacityPerTick"] for f in harta["suppliers"])
    n_f = rnd.randint(3, 12)
    lo = rnd.uniform(10, 22)
    preturi = [int(rnd.uniform(lo, lo + rnd.uniform(4, 16))) for _ in range(n_f)]
    cote = [rnd.expovariate(1.0) for _ in range(n_f)]
    baza = harta["suppliers"][0]
    harta["suppliers"] = [{"name": f"Furnizor {seed}-{i + 1}", "productCategory": baza.get("productCategory", "PRODUCE"),
                           "qualityTier": baza.get("qualityTier", "STANDARD"), "pricePerUnit": max(1, preturi[i]),
                           "capacityPerTick": max(1, int(cap * cote[i] / sum(cote)))} for i in range(n_f)]
    # rafturi
    for m in mag:
        m["shelfCapacity"] = int(rnd.choice([150, 200, 250, 300, 350, 400, 450, 500, 600]))
    # așezarea magazinelor: o parte se mută în zone alese după o „atracție” aleatoare (aglomerări),
    # fiecare zonă păstrează măcar un magazin
    p_muta, p_doua = rnd.uniform(0.0, 0.6), rnd.uniform(0.0, 0.45)
    atr = [math.exp(rnd.gauss(0, 0.8)) for _ in zone]
    membri = {m["name"]: [i for i, z in enumerate(zone) if m["name"] in z["stores"]] for m in mag}
    for m in mag:
        if rnd.random() >= p_muta:
            continue
        numar = {i: sum(i in v for v in membri.values()) for i in range(len(zone))}
        if any(numar[i] <= 1 for i in membri[m["name"]]):
            continue
        prima = rnd.choices(range(len(zone)), weights=atr)[0]
        membri[m["name"]] = [prima]
        if rnd.random() < p_doua and len(zone) > 1:
            membri[m["name"]].append(rnd.choice([i for i in range(len(zone)) if i != prima]))
    for i, z in enumerate(zone):
        z["stores"] = [m["name"] for m in mag if i in membri[m["name"]]]
    return harta


def harta_pentru_meci(seed_turneu: int, nr: int, n_echipe: int, mod: str = "mix", marfa: str = "aleator",
                      geometrie: bool = True, variat: bool = False) -> tuple[str, dict]:
    """Harta meciului nr din turneu. Singurul loc din turneu.py care alege o hartă.

    Intrări: doar seed-ul turneului, numărul meciului și câte echipe sunt. Nu primește numele boților, deci nu
    poate alege o hartă după cine joacă.
    * generatorul: cu mod="mix" se rotește noi -> colegi -> dragon de la un meci la altul;
    * seed-ul hărții: seed_turneu × 1000 + nr (turneu reluat cu același --seed = aceleași hărți);
    * marfa: cu "aleator" raportul capacitate ÷ cerere se trage din seed, în MARFA_MIN–MARFA_MAX, independent de
      generator; "natural" = cum îl dă generatorul; un număr = fix; o listă „0.5,0.9,1.3” = câte o valoare pe meci;
    * geometria (doar pentru consolă): map_geo.py al lui Dragon, pentru toate tipurile.
    """
    seed = seed_turneu * 1000 + nr
    if mod == "mix":
        tip = TIPURI_HARTA[(nr - 1) % len(TIPURI_HARTA)]
    elif "," in mod:                        # rotație aleasă, ex. "noi,unbiased"
        lista = [x.strip() for x in mod.split(",") if x.strip()]
        tip = lista[(nr - 1) % len(lista)]
    else:
        tip = "noi" if mod == "auto" else mod
    harta = {"noi": lambda: genereaza_harta(2 * n_echipe, seed),       # 2 magazine per echipă, ca la concurs
             "colegi": lambda: harta_colegi(n_echipe, seed),
             "dragon": lambda: harta_dragon(seed),
             "unbiased": lambda: harta_unbiased(n_echipe, seed)}[tip]()
    if variat:
        variaza_harta(harta, seed)
    if geometrie:
        adauga_geometria(harta, seed)
    if "," in str(marfa):                   # listă: meciul nr ia valoarea nr (ciclic), ex. "0.5,0.9,1.3"
        lista = [x.strip() for x in str(marfa).split(",") if x.strip()]
        marfa = lista[(nr - 1) % len(lista)]
    if marfa == "aleator":
        seteaza_marfa(harta, random.Random(seed * 7919 + 1).uniform(MARFA_MIN, MARFA_MAX))
    elif marfa != "natural":
        seteaza_marfa(harta, float(marfa))
    harta["marfa"] = sum(f["capacityPerTick"] for f in harta["suppliers"]) / (
        1.5 * sum(z["population"] for z in harta["zones"]))
    return tip, harta
