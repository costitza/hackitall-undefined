#!/usr/bin/env python3
"""Unbiased multi-archetype SpiceRush map generator built from scratch (stdlib only)."""

from __future__ import annotations

import argparse
import json
import math
import random
import zipfile
from dataclasses import dataclass
from pathlib import Path

ARCHETYPES = (
    "monocentric_hub",
    "pareto_unequal",
    "scarcity_bottleneck",
    "abundance_price_war",
    "isolated_archipelago",
    "twin_metro_corridor",
    "chaotic_random",
)

ADJ = [
    "Crimson", "Obsidian", "Velvet", "Copper", "Gilded", "Ashen", "Cobalt", "Ivory",
    "Sable", "Rust", "Verdant", "Opal", "Granite", "Bronze", "Silver", "Scarlet",
    "Amber", "Quartz", "Onyx", "Terracotta", "Indigo", "Coral", "Slate", "Topaz",
]
NOUN_STORE = [
    "Bazaar", "Depot", "Exchange", "Kiosk", "Emporium", "Vault", "Stall", "Warehouse",
    "Market", "Post", "Pavilion", "Arcade", "Counter", "Outpost", "Hall", "Storehouse",
]
NOUN_ZONE = [
    "Ward", "Quarter", "District", "Sector", "Basin", "Mesa", "Canyon", "Terrace",
    "Spire", "Crossing", "Enclave", "Oasis", "Reach", "Dunes", "Valley", "Plaza",
]
NOUN_SUPPLIER = [
    "Logistics", "Guild", "Carriers", "Syndicate", "Cartel", "Freight", "Co-op",
    "Imports", "Wholesale", "Convoys", "Traders", "Supply",
]

PALETTE = [
    "#617dd1", "#99d161", "#61d1d1", "#d161b5", "#61d17d", "#d16161",
    "#d1b561", "#9961d1", "#61a8d1", "#d18861", "#7dd161", "#d1618f",
    "#61d1a8", "#b561d1",
]


@dataclass
class ArchetypeProfile:
    name: str
    zone_count: int
    supplier_count: int
    pop_gini_alpha: float       # >1 = uniform-ish, <1 = heavy-tailed Pareto
    pop_per_player: int
    demand_per_customer: float
    supplier_mult: float        # <0.8 scarcity, >=1.2 abundance
    price_min: int
    price_max: int
    sup_skew: float             # 0 = equal caps, >1 = oligopoly mega-suppliers
    hub2_frac: float
    hub3_frac: float
    shelf_min: int
    shelf_max: int
    shelf_trap_frac: float      # fraction of stores with tiny shelfCapacity (80-140)
    layout: str                 # "core_ring" | "archipelago" | "twin" | "dense_cluster" | "scatter"


def _sample_names(rng: random.Random, first: list[str], second: list[str], n: int) -> list[str]:
    combos = [f"{a} {b}" for a in first for b in second]
    rng.shuffle(combos)
    if n <= len(combos):
        return combos[:n]
    out = list(combos)
    suffix = 2
    while len(out) < n:
        for c in combos:
            out.append(f"{c} {suffix}")
            if len(out) >= n:
                break
        suffix += 1
    return out


def build_profile(
    archetype: str,
    rng: random.Random,
    players: int,
    stores_per_player: int,
    zone_count_override: int | None = None,
    supplier_count_override: int | None = None,
) -> ArchetypeProfile:
    if archetype == "random":
        archetype = rng.choice(ARCHETYPES)

    base_zones = max(6, int(round(players * 0.65)))
    base_sups = max(4, int(round(players * 0.30)))

    if archetype == "monocentric_hub":
        prof = ArchetypeProfile(
            name=archetype,
            zone_count=max(7, int(round(players * 0.60))),
            supplier_count=max(4, base_sups),
            pop_gini_alpha=0.55,
            pop_per_player=420,
            demand_per_customer=1.5,
            supplier_mult=rng.uniform(0.95, 1.25),
            price_min=16,
            price_max=28,
            sup_skew=0.6,
            hub2_frac=0.25,
            hub3_frac=0.12,
            shelf_min=240,
            shelf_max=720,
            shelf_trap_frac=0.08,
            layout="core_ring",
        )
    elif archetype == "pareto_unequal":
        prof = ArchetypeProfile(
            name=archetype,
            zone_count=max(8, int(round(players * 0.75))),
            supplier_count=max(4, base_sups),
            pop_gini_alpha=0.35,
            pop_per_player=460,
            demand_per_customer=rng.choice([1.2, 1.5, 1.8]),
            supplier_mult=rng.uniform(0.85, 1.30),
            price_min=14,
            price_max=30,
            sup_skew=0.9,
            hub2_frac=0.18,
            hub3_frac=0.06,
            shelf_min=160,
            shelf_max=800,
            shelf_trap_frac=0.18,
            layout="scatter",
        )
    elif archetype == "scarcity_bottleneck":
        prof = ArchetypeProfile(
            name=archetype,
            zone_count=max(6, int(round(players * 0.65))),
            supplier_count=max(4, int(round(players * 0.25))),
            pop_gini_alpha=1.2,
            pop_per_player=450,
            demand_per_customer=1.5,
            supplier_mult=rng.uniform(0.38, 0.68),
            price_min=15,
            price_max=34,
            sup_skew=1.6,
            hub2_frac=0.16,
            hub3_frac=0.05,
            shelf_min=200,
            shelf_max=550,
            shelf_trap_frac=0.05,
            layout="scatter",
        )
    elif archetype == "abundance_price_war":
        prof = ArchetypeProfile(
            name=archetype,
            zone_count=max(5, int(round(players * 0.45))),
            supplier_count=max(5, int(round(players * 0.40))),
            pop_gini_alpha=1.8,
            pop_per_player=380,
            demand_per_customer=1.5,
            supplier_mult=rng.uniform(1.45, 2.20),
            price_min=15,
            price_max=22,
            sup_skew=0.25,
            hub2_frac=0.30,
            hub3_frac=0.12,
            shelf_min=250,
            shelf_max=650,
            shelf_trap_frac=0.0,
            layout="dense_cluster",
        )
    elif archetype == "isolated_archipelago":
        prof = ArchetypeProfile(
            name=archetype,
            zone_count=max(10, int(round(players * 0.90))),
            supplier_count=max(4, base_sups),
            pop_gini_alpha=1.1,
            pop_per_player=400,
            demand_per_customer=1.5,
            supplier_mult=rng.uniform(0.85, 1.35),
            price_min=16,
            price_max=26,
            sup_skew=0.5,
            hub2_frac=0.03,
            hub3_frac=0.0,
            shelf_min=180,
            shelf_max=520,
            shelf_trap_frac=0.10,
            layout="archipelago",
        )
    elif archetype == "twin_metro_corridor":
        prof = ArchetypeProfile(
            name=archetype,
            zone_count=max(8, int(round(players * 0.70))),
            supplier_count=max(4, base_sups),
            pop_gini_alpha=0.85,
            pop_per_player=430,
            demand_per_customer=1.5,
            supplier_mult=rng.uniform(0.75, 1.25),
            price_min=12,
            price_max=35,
            sup_skew=1.1,
            hub2_frac=0.22,
            hub3_frac=0.06,
            shelf_min=200,
            shelf_max=680,
            shelf_trap_frac=0.10,
            layout="twin",
        )
    else:  # chaotic_random
        prof = ArchetypeProfile(
            name="chaotic_random",
            zone_count=rng.randint(max(5, players // 2), max(8, int(players * 1.1))),
            supplier_count=rng.randint(3, max(5, players // 2)),
            pop_gini_alpha=rng.uniform(0.35, 2.5),
            pop_per_player=rng.randint(300, 580),
            demand_per_customer=round(rng.uniform(1.1, 2.0), 2),
            supplier_mult=rng.uniform(0.38, 2.10),
            price_min=rng.randint(12, 18),
            price_max=rng.randint(22, 38),
            sup_skew=rng.uniform(0.1, 1.8),
            hub2_frac=rng.uniform(0.0, 0.35),
            hub3_frac=rng.uniform(0.0, 0.14),
            shelf_min=rng.randint(140, 260),
            shelf_max=rng.randint(450, 900),
            shelf_trap_frac=rng.uniform(0.0, 0.22),
            layout=rng.choice(["core_ring", "archipelago", "twin", "dense_cluster", "scatter"]),
        )

    if zone_count_override is not None and zone_count_override > 0:
        prof.zone_count = zone_count_override
    if supplier_count_override is not None and supplier_count_override > 0:
        prof.supplier_count = supplier_count_override
    # Ensure at least 1 store per zone is possible
    prof.zone_count = min(prof.zone_count, players * stores_per_player)
    return prof


def _place_zones(
    rng: random.Random,
    layout: str,
    populations: list[int],
) -> tuple[list[tuple[float, float]], list[int], list[float]]:
    n = len(populations)
    max_pop = max(1, max(populations))
    radii_m = [int(round(5200 + 1600 * (p / max_pop))) for p in populations]
    radii_deg = [r / 111000.0 for r in radii_m]
    centers: list[tuple[float, float]] = [(0.5, 0.5)] * n

    # Sort indices by population descending so mega-zones sit at cores
    order = sorted(range(n), key=lambda i: populations[i], reverse=True)

    if layout == "core_ring":
        core_idx = order[0]
        centers[core_idx] = (0.5, 0.5)
        ring = order[1:]
        for k, zi in enumerate(ring):
            ang = (2.0 * math.pi * k / max(1, len(ring))) + rng.uniform(-0.15, 0.15)
            dist = 0.085 + (0.045 if k % 2 == 1 else 0.0) + rng.uniform(-0.01, 0.01)
            centers[zi] = (round(0.5 + dist * math.cos(ang), 5), round(0.5 + dist * math.sin(ang), 5))
    elif layout == "twin":
        c_left = (0.35, 0.5)
        c_right = (0.65, 0.5)
        for k, zi in enumerate(order):
            anchor = c_left if k % 2 == 0 else c_right
            if k < 2:
                centers[zi] = anchor
            else:
                ang = rng.uniform(0, 2.0 * math.pi)
                dist = rng.uniform(0.055, 0.115)
                centers[zi] = (
                    round(anchor[0] + dist * math.cos(ang), 5),
                    round(anchor[1] + dist * math.sin(ang), 5),
                )
    elif layout == "archipelago":
        cols = max(1, math.ceil(math.sqrt(n)))
        step = 0.145
        for idx, zi in enumerate(order):
            r, c = divmod(idx, cols)
            cx = round(0.2 + c * step + rng.uniform(-0.015, 0.015), 5)
            cy = round(0.2 + r * step + rng.uniform(-0.015, 0.015), 5)
            centers[zi] = (cx, cy)
    elif layout == "dense_cluster":
        for k, zi in enumerate(order):
            if k == 0:
                centers[zi] = (0.5, 0.5)
            else:
                ang = (2.0 * math.pi * k / max(1, n - 1)) + rng.uniform(-0.2, 0.2)
                dist = rng.uniform(0.045, 0.095)
                centers[zi] = (round(0.5 + dist * math.cos(ang), 5), round(0.5 + dist * math.sin(ang), 5))
    else:  # scatter
        placed: list[tuple[float, float]] = []
        span = 0.18 + 0.025 * math.sqrt(n)
        for zi in order:
            best = (round(0.5 + rng.uniform(-span, span), 5), round(0.5 + rng.uniform(-span, span), 5))
            for _ in range(25):
                cand = (round(0.5 + rng.uniform(-span, span), 5), round(0.5 + rng.uniform(-span, span), 5))
                if all(math.hypot(cand[0] - px, cand[1] - py) >= 0.072 for px, py in placed):
                    best = cand
                    break
            centers[zi] = best
            placed.append(best)

    return centers, radii_m, radii_deg


def generate_unbiased_map(
    *,
    seed: int,
    archetype: str = "random",
    name: str | None = None,
    description: str | None = None,
    players: int = 20,
    stores_per_player: int = 2,
    zone_count: int | None = None,
    supplier_count: int | None = None,
) -> tuple[dict[str, str], dict]:
    """Generate a SpiceRush map zip payload from scratch with zero bias toward any bot."""
    rng = random.Random(seed)
    prof = build_profile(archetype, rng, players, stores_per_player, zone_count, supplier_count)
    store_count = players * stores_per_player

    map_title = name or f"{prof.name}-{seed}"
    map_desc = description or f"Unbiased {prof.name} map (seed={seed}, scarcity={prof.supplier_mult:.2f})"

    store_names = _sample_names(rng, ADJ, NOUN_STORE, store_count)
    zone_names = _sample_names(rng, ADJ, NOUN_ZONE, prof.zone_count)
    supplier_names = _sample_names(rng, ADJ, NOUN_SUPPLIER, prof.supplier_count)

    # 1. Store shelf capacities (including deliberate trap stores with small shelves)
    stores = []
    for sname in store_names:
        if rng.random() < prof.shelf_trap_frac:
            cap = rng.randrange(80, 145, 10)
        else:
            cap = rng.randrange(prof.shelf_min, prof.shelf_max + 1, 20)
        stores.append({"name": sname, "shelfCapacity": cap})

    # 2. Zone populations (power-law / Pareto via gamma/pareto weights)
    total_pop = players * prof.pop_per_player
    raw_weights = [rng.gammavariate(prof.pop_gini_alpha, 1.0) + 0.05 for _ in range(prof.zone_count)]
    w_sum = sum(raw_weights)
    populations = [max(60, int(round((total_pop * w / w_sum) / 10.0) * 10)) for w in raw_weights]

    # 3. Geometry & overlaps
    centers, radii_m, radii_deg = _place_zones(rng, prof.layout, populations)

    def zones_overlap(a: int, b: int) -> bool:
        d = math.hypot(centers[a][0] - centers[b][0], centers[a][1] - centers[b][1])
        return d < 0.85 * (radii_deg[a] + radii_deg[b])

    def neighbors(zi: int) -> list[int]:
        return [o for o in range(prof.zone_count) if o != zi and zones_overlap(zi, o)]

    # 4. Primary zone assignment (every zone gets >= 1 store)
    zone_stores: list[list[str]] = [[] for _ in range(prof.zone_count)]
    store_primary: dict[str, int] = {}
    shuffled = list(store_names)
    rng.shuffle(shuffled)

    for idx, sname in enumerate(shuffled):
        if idx < prof.zone_count:
            zi = idx
        else:
            # Weight by zone population so bigger zones naturally attract more stores, with noise
            weights = [populations[z] / (1.0 + len(zone_stores[z]) * 0.7) for z in range(prof.zone_count)]
            zi = rng.choices(range(prof.zone_count), weights=weights, k=1)[0]
        zone_stores[zi].append(sname)
        store_primary[sname] = zi

    # 5. Multi-zone hub assignment (respecting geometric overlap)
    n_hub2 = round(store_count * prof.hub2_frac)
    n_hub3 = round(store_count * prof.hub3_frac)
    multi_cands = rng.sample(store_names, min(store_count, n_hub2 + n_hub3))
    for idx, sname in enumerate(multi_cands):
        z0 = store_primary[sname]
        adj0 = [z for z in neighbors(z0) if sname not in zone_stores[z]]
        if idx < n_hub3 and len(adj0) >= 2:
            tris = []
            for i in range(len(adj0)):
                for j in range(i + 1, len(adj0)):
                    if zones_overlap(adj0[i], adj0[j]):
                        tris.append((adj0[i], adj0[j]))
            if tris:
                z1, z2 = rng.choice(tris)
                zone_stores[z1].append(sname)
                zone_stores[z2].append(sname)
                continue
        if adj0:
            z1 = rng.choice(adj0)
            zone_stores[z1].append(sname)

    zones = [
        {"name": zone_names[i], "population": populations[i], "stores": zone_stores[i]}
        for i in range(prof.zone_count)
    ]

    # 6. Suppliers (skewed capacities & wide price ranges)
    total_demand = sum(populations) * prof.demand_per_customer
    target_cap = max(prof.supplier_count * 60, total_demand * prof.supplier_mult)
    sup_weights = [(rng.random() + 0.15) ** (1.0 + prof.sup_skew) for _ in range(prof.supplier_count)]
    sw_sum = sum(sup_weights)

    suppliers = []
    for i, sup_name in enumerate(supplier_names):
        price = rng.randint(prof.price_min, prof.price_max)
        cap = max(50, int(round(target_cap * sup_weights[i] / sw_sum)))
        suppliers.append(
            {
                "name": sup_name,
                "productCategory": "PRODUCE",
                "qualityTier": "STANDARD",
                "pricePerUnit": price,
                "capacityPerTick": cap,
            }
        )

    # 7. Store coordinates inside their assigned zone(s)
    store_to_zidxs: dict[str, list[int]] = {s["name"]: [] for s in stores}
    for zi, z in enumerate(zones):
        for sname in z["stores"]:
            store_to_zidxs[sname].append(zi)

    placed_coords: list[tuple[float, float]] = []
    stores_geo = []
    for s in stores:
        zidxs = store_to_zidxs[s["name"]]
        cx = sum(centers[zi][0] for zi in zidxs) / len(zidxs)
        cy = sum(centers[zi][1] for zi in zidxs) / len(zidxs)
        lng, lat = round(cx, 5), round(cy, 5)
        for attempt in range(20):
            r_scale = radii_deg[zidxs[0]] * (0.45 if len(zidxs) == 1 else 0.20)
            ang = rng.uniform(0, 2.0 * math.pi)
            dist = r_scale * rng.uniform(0.15, 0.85)
            cand_lng = round(cx + dist * math.cos(ang), 5)
            cand_lat = round(cy + dist * math.sin(ang), 5)
            inside = all(
                math.hypot(cand_lng - centers[zi][0], cand_lat - centers[zi][1]) <= radii_deg[zi] * 0.90
                for zi in zidxs
            )
            spaced = all((cand_lng - px) ** 2 + (cand_lat - py) ** 2 >= 0.010 ** 2 for px, py in placed_coords)
            if inside and (spaced or attempt >= 12):
                lng, lat = cand_lng, cand_lat
                break
        placed_coords.append((lng, lat))
        stores_geo.append(
            {
                "name": s["name"],
                "shelfCapacity": s["shelfCapacity"],
                "lng": lng,
                "lat": lat,
                "zones": [zones[zi]["name"] for zi in zidxs],
            }
        )

    # 8. Serialize YAML & GeoJSON files
    map_yaml = f"name: {map_title}\ndescription: {map_desc}\n"
    stores_yaml = "stores:\n" + "".join(
        f"  - name: {s['name']}\n    shelfCapacity: {s['shelfCapacity']}\n" for s in stores
    )
    zones_yaml = "zones:\n" + "".join(
        f"  - name: {z['name']}\n    population: {z['population']}\n    stores:\n"
        + "".join(f"      - {st}\n" for st in z["stores"])
        for z in zones
    )
    suppliers_yaml = "suppliers:\n" + "".join(
        f"  - name: {sp['name']}\n"
        f"    productCategory: {sp['productCategory']}\n"
        f"    qualityTier: {sp['qualityTier']}\n"
        f"    pricePerUnit: {sp['pricePerUnit']}\n"
        f"    capacityPerTick: {sp['capacityPerTick']}\n"
        for sp in suppliers
    )

    zones_geo = [
        {
            "name": z["name"],
            "population": z["population"],
            "c": PALETTE[i % len(PALETTE)],
            "center": [centers[i][0], centers[i][1]],
            "radiusMeters": radii_m[i],
        }
        for i, z in enumerate(zones)
    ]

    min_lng = min(centers[i][0] - radii_deg[i] for i in range(prof.zone_count)) - 0.04
    max_lng = max(centers[i][0] + radii_deg[i] for i in range(prof.zone_count)) + 0.04
    min_lat = min(centers[i][1] - radii_deg[i] for i in range(prof.zone_count)) - 0.04
    max_lat = max(centers[i][1] + radii_deg[i] for i in range(prof.zone_count)) + 0.04
    mid_lng = 0.5 * (min_lng + max_lng)
    mid_lat = 0.5 * (min_lat + max_lat)
    rx = max(0.10, 0.5 * (max_lng - min_lng))
    ry = max(0.10, 0.5 * (max_lat - min_lat))
    silhouette = [
        [round(mid_lng + rx * math.cos(2 * math.pi * k / 24), 5),
         round(mid_lat + ry * math.sin(2 * math.pi * k / 24), 5)]
        for k in range(24)
    ]
    outline_geo = {
        "name": f"unbiased — {map_title}",
        "description": map_desc,
        "bbox": {
            "minLng": round(min_lng, 5),
            "minLat": round(min_lat, 5),
            "maxLng": round(max_lng, 5),
            "maxLat": round(max_lat, 5),
        },
        "boundary": [],
        "silhouette": silhouette,
        "region": {"type": "Polygon", "coordinates": [silhouette + [silhouette[0]]]},
        "scenery": [],
        "sceneryThemeOverrides": {},
    }

    files = {
        "map.yaml": map_yaml,
        "stores.yaml": stores_yaml,
        "zones.yaml": zones_yaml,
        "suppliers.yaml": suppliers_yaml,
        "outline.json": json.dumps(outline_geo, indent=2),
        "zones-geo.json": json.dumps(zones_geo, indent=2),
        "stores-geo.json": json.dumps(stores_geo, indent=2),
    }
    meta = {
        "archetype": prof.name,
        "seed": seed,
        "stores": len(stores),
        "zones": len(zones),
        "suppliers": len(suppliers),
        "total_population": sum(populations),
        "total_supplier_capacity": sum(sp["capacityPerTick"] for sp in suppliers),
        "supply_demand_ratio": round(sum(sp["capacityPerTick"] for sp in suppliers) / max(1.0, total_demand), 3),
        "multi_zone_stores": sum(1 for v in store_to_zidxs.values() if len(v) > 1),
    }
    return files, meta


def write_map_zip(out_path: Path, files: dict[str, str]) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname, content in files.items():
            zf.writestr(fname, content.encode("utf-8"))
    return out_path


def main():
    parser = argparse.ArgumentParser(description="Unbiased multi-archetype SpiceRush map generator")
    parser.add_argument("--archetype", default="random", choices=(*ARCHETYPES, "random", "suite"))
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--players", type=int, default=20)
    parser.add_argument("--stores-per-player", type=int, default=2)
    parser.add_argument("--zone-count", type=int, default=0)
    parser.add_argument("--supplier-count", type=int, default=0)
    parser.add_argument("--out", default="", help="Output .zip path (for single map)")
    parser.add_argument("--out-dir", default="scriptrunners/generated_maps", help="Output directory (for suite)")
    args = parser.parse_args()

    zc = args.zone_count if args.zone_count > 0 else None
    sc = args.supplier_count if args.supplier_count > 0 else None

    if args.archetype == "suite":
        out_dir = Path(args.out_dir)
        for idx, arch in enumerate(ARCHETYPES):
            files, meta = generate_unbiased_map(
                seed=args.seed + idx * 101,
                archetype=arch,
                players=args.players,
                stores_per_player=args.stores_per_player,
                zone_count=zc,
                supplier_count=sc,
            )
            zip_path = write_map_zip(out_dir / f"{arch}_seed{args.seed + idx * 101}.zip", files)
            print(f"[{arch}] -> {zip_path} | {meta}")
    else:
        files, meta = generate_unbiased_map(
            seed=args.seed,
            archetype=args.archetype,
            players=args.players,
            stores_per_player=args.stores_per_player,
            zone_count=zc,
            supplier_count=sc,
        )
        out_path = Path(args.out) if args.out else Path(args.out_dir) / f"{meta['archetype']}_seed{args.seed}.zip"
        write_map_zip(out_path, files)
        print(f"Generated -> {out_path} | {meta}")


if __name__ == "__main__":
    main()
