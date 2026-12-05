"""Hărți pentru simulatorul offline și antrenor: harta Default (copiată din config-ul serverului) +
generator de hărți variate (criză de marfă, concurență mare, puține magazine, populații mari)."""
from __future__ import annotations

import io
import json
import math
import random
import zipfile

DEFAULT_STORES = [
    ("Goldsand Trading Post", 310), ("Dustveil Trade Depot", 350), ("Addax Dry Goods", 310),
    ("Sandgrouse Caravan Market", 310), ("Aloe Water Market", 310), ("Sunstone Trading Post", 400),
    ("Juniper Water Market", 310), ("Cinder Night Market", 350), ("White Cliff Caravan Market", 400),
    ("Ginger Salt Shop", 440), ("Basalt Outfitter", 390), ("Duneshade Trade Depot", 220),
    ("Ashfall Waystation", 310), ("Gazelle Water Market", 310), ("Gazelle Supply Counter", 440),
    ("Heat Haze Provision House", 350), ("Mesquite Market Hall", 390), ("Sandfire Exchange", 440),
    ("Creosote Dry Goods", 310), ("Badlands Spice Vault", 400), ("Mirage Trading Post", 400),
    ("Mesa Salt Shop", 390), ("Gazelle Trading Post", 310), ("Malachite Salt Shop", 440),
]
DEFAULT_SUPPLIERS = [
    ("Amber Supply Cooperative", 23, 746), ("Sandfire Spice Company", 18, 593), ("Lantern Carriers", 22, 724),
    ("Mirage Caravan", 19, 621), ("Saltglass Supply Cooperative", 23, 757), ("Dawnfire Caravan", 24, 793),
    ("Frankincense Trade Combine", 24, 793),
]
DEFAULT_ZONES = [
    ("Sandsong Ridge", 450, ["Gazelle Supply Counter", "Sandfire Exchange", "Malachite Salt Shop", "Ginger Salt Shop"]),
    ("Flint Ridge", 350, ["Dustveil Trade Depot", "Cinder Night Market", "Heat Haze Provision House", "Malachite Salt Shop"]),
    ("Sandgrouse Basin", 400, ["Sunstone Trading Post", "White Cliff Caravan Market", "Badlands Spice Vault", "Mirage Trading Post"]),
    ("Sunflare Refuge", 390, ["Basalt Outfitter", "Mesquite Market Hall", "Badlands Spice Vault", "Mesa Salt Shop"]),
    ("Hoopoe Ridge", 290, ["Addax Dry Goods", "Juniper Water Market", "Gazelle Water Market"]),
    ("Aloe Refuge", 220, ["Addax Dry Goods", "Aloe Water Market", "Duneshade Trade Depot", "Creosote Dry Goods"]),
    ("Drywell Refuge", 290, ["Aloe Water Market", "Sandgrouse Caravan Market", "Goldsand Trading Post"]),
    ("Suncrest Reach", 290, ["Ashfall Waystation", "Creosote Dry Goods", "Gazelle Trading Post"]),
]


def default_map() -> dict:
    return {
        "name": "Default",
        "stores": [{"name": n, "shelfCapacity": c} for n, c in DEFAULT_STORES],
        "zones": [{"name": n, "population": p, "stores": list(s)} for n, p, s in DEFAULT_ZONES],
        "suppliers": [{"name": n, "productCategory": "PRODUCE", "qualityTier": "STANDARD",
                       "pricePerUnit": p, "capacityPerTick": c} for n, p, c in DEFAULT_SUPPLIERS],
    }


SCENARIOS = ("default", "contest", "spice", "scarcity", "crowded", "sparse", "rich", "random")

# „spice”: hartă realistă, după generatorul colegilor (scriptrunners/spice_map_tool.py): nume ca pe harta lor,
# 20 de jucători × 2 magazine = 40, 13 zone pe o grilă hexagonală (zonele vecine se suprapun), ~22% din
# magazine în 2 zone și ~8% în 3 zone (noduri), populații foarte diferite (centre bogate vs. margini),
# 12 furnizori cu capacitatea totală ≈ 1,13 × cererea totală, rafturi între 180 și 560.
SPICE_PREFIXES = ["Ember", "Saffron", "Ochre", "Sunwake", "Saltglass", "Dustveil", "Redstone", "Nightwell",
                  "Goldsand", "Sandfire", "Mirage", "Cinder", "Basalt", "Duneshade", "Ashfall", "Mesquite",
                  "Creosote", "Badlands", "Malachite", "Frankincense", "Flint", "Hoopoe", "Aloe", "Drywell",
                  "Suncrest", "Sunflare", "Amber", "Dawnfire"]
SPICE_STORE_TYPES = ["Trading Post", "Trade Depot", "Dry Goods", "Caravan Market", "Water Market", "Night Market",
                     "Salt Shop", "Outfitter", "Waystation", "Supply Counter", "Provision House", "Market Hall",
                     "Exchange", "Spice Vault"]
SPICE_ZONE_TYPES = ["Basin", "Ridge", "Hollow", "Cistern", "Plateau", "Reach", "Pass", "Refuge"]
SPICE_SUPPLIER_TYPES = ["Cooperative", "Spice Company", "Carriers", "Caravan", "Combine", "Syndicate"]


def _spice_names(rnd: random.Random, first: list[str], second: list[str], n: int) -> list[str]:
    pool = [f"{a} {b}" for a in first for b in second]
    rnd.shuffle(pool)
    return pool[:n] if n <= len(pool) else pool + [f"{x} {i}" for i in range(2, 9) for x in pool][:n - len(pool)]


def spice_map(seed: int, players: int = 20, per_player: int = 2, n_zones: int = 13, n_sup: int = 12,
              pop_per_player: int = 335, demand_per_customer: float = 1.66, supplier_mult: float = 1.13) -> dict:
    rnd = random.Random(seed * 1009 + 7)
    n_stores = players * per_player
    snames = _spice_names(rnd, SPICE_PREFIXES, SPICE_STORE_TYPES, n_stores)
    znames = _spice_names(rnd, SPICE_PREFIXES, SPICE_ZONE_TYPES, n_zones)
    dnames = _spice_names(rnd, SPICE_PREFIXES, SPICE_SUPPLIER_TYPES, n_sup)
    stores = [{"name": n, "shelfCapacity": rnd.choice([180, 220, 260, 310, 350, 400, 440, 500, 560])} for n in snames]
    # vecinii pe o grilă hexagonală (doar ca să alegem zone vecine pentru magazinele din 2–3 zone)
    cols = max(1, math.ceil(math.sqrt(n_zones)))
    cell = [((i % cols) + (0.5 if (i // cols) % 2 else 0.0), (i // cols) * 0.866) for i in range(n_zones)]
    near = [[j for j in range(n_zones) if j != i and math.dist(cell[i], cell[j]) < 1.05] for i in range(n_zones)]
    members: list[list[str]] = [[] for _ in range(n_zones)]
    primary = {}
    order = snames[:]
    rnd.shuffle(order)
    for k, nm in enumerate(order):                     # fiecare magazin într-o zonă (2–5 pe zonă)
        z = k % n_zones if k < 2 * n_zones else rnd.choice([i for i in range(n_zones) if len(members[i]) < 5]
                                                           or list(range(n_zones)))
        members[z].append(nm)
        primary[nm] = z
    hubs3, hubs2 = round(n_stores * 0.08), round(n_stores * 0.22)
    for k, nm in enumerate(rnd.sample(snames, hubs3 + hubs2)):
        z0 = primary[nm]
        if k < hubs3:                                  # nod în 3 zone: un triunghi de zone vecine între ele
            tri = [(a, b) for a in near[z0] for b in near[z0] if a < b and b in near[a]]
            if tri:
                a, b = rnd.choice(tri)
                members[a].append(nm)
                members[b].append(nm)
                continue
        cands = [z for z in near[z0] if nm not in members[z]]
        if cands:
            members[min(cands, key=lambda z: (len(members[z]), rnd.random()))].append(nm)
    total = players * pop_per_player
    w = [rnd.uniform(0.40, 1.65) for _ in range(n_zones)]
    pops = [max(80, int(round(total * x / sum(w) / 10.0) * 10)) for x in w]
    zones = [{"name": znames[i], "population": pops[i], "stores": members[i]} for i in range(n_zones)]
    cap_total = sum(pops) * demand_per_customer * supplier_mult
    sw = [rnd.uniform(0.55, 1.55) for _ in range(n_sup)]
    sups = [{"name": dnames[i], "productCategory": "PRODUCE", "qualityTier": "STANDARD",
             "pricePerUnit": rnd.randint(16, 26), "capacityPerTick": max(100, int(round(cap_total * sw[i] / sum(sw))))}
            for i in range(n_sup)]
    return {"name": f"spice-{seed}", "stores": stores, "zones": zones, "suppliers": sups, "seed": seed}


def generate_map(kind: str = "random", seed: int = 0) -> dict:
    """Hărți variate pentru antrenament (nume unice cu sufix ca serverul să nu le confunde)."""
    rnd = random.Random(seed)
    if kind == "default":
        return default_map()
    if kind == "spice":
        return spice_map(seed)
    # „contest” = formatul anunțat pentru concurs: 40 de magazine (2 / echipă la ~20 de echipe)
    n_zones = {"scarcity": 8, "crowded": 6, "sparse": 10, "rich": 8, "contest": 13}.get(kind, rnd.randint(5, 10))
    n_stores = {"scarcity": 24, "crowded": 14, "sparse": 30, "rich": 24, "contest": 40}.get(kind, rnd.randint(14, 32))
    pop_lo, pop_hi = {"rich": (450, 900), "sparse": (150, 350)}.get(kind, (200, 480))
    zones = [{"name": f"Z{seed}-{i}", "population": rnd.randint(pop_lo, pop_hi), "stores": []} for i in range(n_zones)]
    stores = []
    for i in range(n_stores):
        name = f"S{seed}-{i}"
        stores.append({"name": name, "shelfCapacity": rnd.choice([220, 310, 350, 390, 400, 440])})
        k = 1 if rnd.random() < 0.75 else 2
        for z in rnd.sample(zones, k):
            z["stores"].append(name)
    for z in zones:                                   # nicio zonă fără magazine
        if not z["stores"]:
            z["stores"].append(rnd.choice(stores)["name"])
    n_sup = rnd.randint(4, 8)
    cap_mult = {"scarcity": 0.12, "crowded": 0.5}.get(kind, rnd.uniform(0.4, 1.2))
    sups = []
    for i in range(n_sup):
        sups.append({"name": f"D{seed}-{i}", "productCategory": "PRODUCE", "qualityTier": "STANDARD",
                     "pricePerUnit": rnd.randint(16, 26), "capacityPerTick": max(60, int(rnd.randint(500, 800) * cap_mult))})
    return {"name": f"train-{kind}-{seed}", "stores": stores, "zones": zones, "suppliers": sups, "seed": seed}


def _yaml_list(key: str, items: list[dict]) -> str:
    out = [f"{key}:"]
    for it in items:
        first = True
        for k, v in it.items():
            prefix = "  - " if first else "    "
            first = False
            if isinstance(v, list):
                out.append(f"{prefix}{k}:")
                out.extend(f"      - \"{x}\"" for x in v)
            elif isinstance(v, str):
                out.append(f"{prefix}{k}: \"{v}\"")
            else:
                out.append(f"{prefix}{k}: {v}")
    return "\n".join(out) + "\n"


def map_zip(m: dict, geo: bool = True) -> bytes:
    """Arhiva .zip acceptată de POST /admin/map/upload.

    Cu geo=True include și geografia pentru consola jocului (outline.json, zones-geo.json, stores-geo.json,
    generate de sim/map_geo.py): relief, bazin, zone și magazine la locul lor. Fără ele consola ar desena
    geografia hărții implicite, cu alte zone și fără magazinele noastre."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("map.yaml", f"name: \"{m['name']}\"\ndescription: \"generated for training\"\n")
        z.writestr("stores.yaml", _yaml_list("stores", m["stores"]))
        z.writestr("zones.yaml", _yaml_list("zones", m["zones"]))
        z.writestr("suppliers.yaml", _yaml_list("suppliers", m["suppliers"]))
        if geo:
            try:
                from sim.map_geo import build_geo
                outline, zones_geo, stores_geo = build_geo(m, int(m.get("seed", 0)))
                z.writestr("outline.json", json.dumps(outline, separators=(",", ":")))
                z.writestr("zones-geo.json", json.dumps(zones_geo, separators=(",", ":")))
                z.writestr("stores-geo.json", json.dumps(stores_geo, separators=(",", ":")))
            except Exception as e:                    # harta merge și fără geografie (doar arată mai urât)
                print(f"[maps] geografia hărții n-a putut fi generată: {e}")
    return buf.getvalue()
