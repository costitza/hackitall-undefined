"""Hărți pentru simulatorul offline și antrenor: harta Default (copiată din config-ul serverului) +
generator de hărți variate (criză de marfă, concurență mare, puține magazine, populații mari)."""
from __future__ import annotations

import io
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


SCENARIOS = ("default", "contest", "scarcity", "crowded", "sparse", "rich", "random")


def generate_map(kind: str = "random", seed: int = 0) -> dict:
    """Hărți variate pentru antrenament (nume unice cu sufix ca serverul să nu le confunde)."""
    rnd = random.Random(seed)
    if kind == "default":
        return default_map()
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
    return {"name": f"train-{kind}-{seed}", "stores": stores, "zones": zones, "suppliers": sups}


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


def map_zip(m: dict) -> bytes:
    """Arhiva .zip acceptată de POST /admin/map/upload."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("map.yaml", f"name: \"{m['name']}\"\ndescription: \"generated for training\"\n")
        z.writestr("stores.yaml", _yaml_list("stores", m["stores"]))
        z.writestr("zones.yaml", _yaml_list("zones", m["zones"]))
        z.writestr("suppliers.yaml", _yaml_list("suppliers", m["suppliers"]))
    return buf.getvalue()
