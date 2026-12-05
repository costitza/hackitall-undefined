#!/usr/bin/env python3
"""SpiceRush map generator & 20-player game setup helper (stdlib only)."""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

PREFIXES = [
    "Ember", "Saffron", "Ochre", "Sunwake", "Saltglass", "Dustveil", "Redstone",
    "Nightwell", "Goldsand", "Sandfire", "Mirage", "Cinder", "Basalt", "Duneshade",
    "Ashfall", "Mesquite", "Creosote", "Badlands", "Malachite", "Frankincense",
    "Flint", "Hoopoe", "Aloe", "Drywell", "Suncrest", "Sunflare", "Amber", "Dawnfire",
]
STORE_TYPES = [
    "Trading Post", "Trade Depot", "Dry Goods", "Caravan Market", "Water Market",
    "Night Market", "Salt Shop", "Outfitter", "Waystation", "Supply Counter",
    "Provision House", "Market Hall", "Exchange", "Spice Vault",
]
ZONE_TYPES = ["Basin", "Ridge", "Hollow", "Cistern", "Plateau", "Reach", "Pass", "Refuge"]
SUPPLIER_SUFFIXES = ["Cooperative", "Spice Company", "Carriers", "Caravan", "Combine", "Syndicate"]


def _unique_names(rng: random.Random, first: list[str], second: list[str], count: int) -> list[str]:
    pool = [f"{a} {b}" for a in first for b in second]
    rng.shuffle(pool)
    if count <= len(pool):
        return pool[:count]
    out = list(pool)
    idx = 2
    while len(out) < count:
        for base in pool:
            out.append(f"{base} {idx}")
            if len(out) >= count:
                break
        idx += 1
    return out


def generate_map_data(
    *,
    seed: int,
    name: str,
    description: str,
    players: int,
    stores_per_player: int,
    zone_count: int,
    supplier_count: int,
    pop_per_player: int,
    demand_per_customer: float,
    supplier_mult: float,
) -> dict[str, str]:
    rng = random.Random(seed)
    store_count = players * stores_per_player

    store_names = _unique_names(rng, PREFIXES, STORE_TYPES, store_count)
    zone_names = _unique_names(rng, PREFIXES, ZONE_TYPES, zone_count)
    supplier_names = _unique_names(rng, PREFIXES, SUPPLIER_SUFFIXES, supplier_count)

    shelf_choices = [180, 220, 260, 310, 350, 400, 440, 500, 560]
    stores = [
        {"name": sname, "shelfCapacity": rng.choice(shelf_choices)}
        for sname in store_names
    ]

    # Distribute every store to 1 zone (varying 2-5 stores/zone), then assign ~20% to a 2nd
    # adjacent zone and ~8% to a 3rd adjacent zone (hubs).
    cols = max(1, math.ceil(math.sqrt(zone_count)))
    zone_stores: list[list[str]] = [[] for _ in range(zone_count)]
    store_primary_zone: dict[str, int] = {}
    shuffled_stores = list(store_names)
    rng.shuffle(shuffled_stores)
    for i, sname in enumerate(shuffled_stores):
        if i < zone_count * 2:
            zi = i % zone_count
        else:
            # Prefer zones with fewer than 5 stores, with randomness for varied zone density
            open_z = [z for z in range(zone_count) if len(zone_stores[z]) < 5] or list(range(zone_count))
            zi = rng.choice(open_z)
        zone_stores[zi].append(sname)
        store_primary_zone[sname] = zi

    # Distribute total population (~players * pop_per_player) with wide variation (rich hubs vs outskirts)
    total_pop = players * pop_per_player
    raw_weights = [rng.uniform(0.40, 1.65) for _ in range(zone_count)]
    weight_sum = sum(raw_weights)
    populations = [max(80, int(round(total_pop * w / weight_sum / 10.0) * 10)) for w in raw_weights]

    # Place zone centers on a staggered hex-grid so adjacent zones overlap cleanly (~2-3km lens)
    # while non-adjacent zones stay separated.
    step = 0.088
    row_step = step * 0.866
    zone_centers: list[tuple[float, float]] = []
    zone_radii_m: list[int] = []
    zone_radii_deg: list[float] = []
    max_pop = max(1, max(populations))
    for i in range(zone_count):
        row, col = divmod(i, cols)
        x_off = (step * 0.5) if (row % 2 == 1) else 0.0
        cx = round(0.18 + col * step + x_off + rng.uniform(-0.008, 0.008), 5)
        cy = round(0.14 + row * row_step + rng.uniform(-0.008, 0.008), 5)
        zone_centers.append((cx, cy))
        radius = int(round(5800 + 1000 * (populations[i] / max_pop)))
        zone_radii_m.append(radius)
        zone_radii_deg.append(radius / 111000.0)

    def _zones_overlap(a: int, b: int) -> bool:
        dx = zone_centers[a][0] - zone_centers[b][0]
        dy = zone_centers[a][1] - zone_centers[b][1]
        return math.hypot(dx, dy) < 0.78 * (zone_radii_deg[a] + zone_radii_deg[b])

    def _neighbors(zi: int) -> list[int]:
        return [ozi for ozi in range(zone_count) if ozi != zi and _zones_overlap(zi, ozi)]

    extra_2_count = max(0, round(store_count * 0.22))
    hub_3_count = max(0, round(store_count * 0.08))
    multi_stores = rng.sample(store_names, min(extra_2_count + hub_3_count, store_count))
    for idx, sname in enumerate(multi_stores):
        zi0 = store_primary_zone[sname]
        if idx < hub_3_count:
            # Find a mutually-overlapping triangle (zi0, z1, z2) so all 3 circles share a real intersection.
            adj0 = [zi for zi in _neighbors(zi0) if sname not in zone_stores[zi]]
            tri_cands = []
            for a_idx in range(len(adj0)):
                for b_idx in range(a_idx + 1, len(adj0)):
                    z1, z2 = adj0[a_idx], adj0[b_idx]
                    if _zones_overlap(z1, z2):
                        tri_cands.append((len(zone_stores[z1]) + len(zone_stores[z2]), z1, z2))
            if tri_cands:
                tri_cands.sort(key=lambda t: t[0])
                _, z1, z2 = rng.choice(tri_cands[: min(3, len(tri_cands))])
                zone_stores[z1].append(sname)
                zone_stores[z2].append(sname)
                continue
        # 2-zone hub: pick an overlapping neighbor
        candidates = [zi for zi in _neighbors(zi0) if sname not in zone_stores[zi]]
        if candidates:
            min_len = min(len(zone_stores[zi]) for zi in candidates)
            smallest = [zi for zi in candidates if len(zone_stores[zi]) == min_len]
            zone_stores[rng.choice(smallest)].append(sname)

    zones = [
        {"name": zname, "population": populations[i], "stores": zone_stores[i]}
        for i, zname in enumerate(zone_names)
    ]

    # Size total supplier capacity to total_population * demand_per_customer * supplier_mult
    total_demand = sum(populations) * demand_per_customer
    target_cap = total_demand * supplier_mult
    sup_weights = [rng.uniform(0.55, 1.55) for _ in range(supplier_count)]
    sup_w_sum = sum(sup_weights)

    suppliers = []
    for i, sup_name in enumerate(supplier_names):
        price = rng.randint(16, 26)
        cap = max(100, int(round(target_cap * sup_weights[i] / sup_w_sum)))
        suppliers.append(
            {
                "name": sup_name,
                "productCategory": "PRODUCE",
                "qualityTier": "STANDARD",
                "pricePerUnit": price,
                "capacityPerTick": cap,
            }
        )

    map_yaml = f"name: {name}\ndescription: {description}\n"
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

    # Geometry for map-renderer / Player Console UI
    palette = [
        "#617dd1", "#99d161", "#61d1d1", "#d161b5", "#61d17d", "#d16161",
        "#d1b561", "#9961d1", "#61a8d1", "#d18861", "#7dd161", "#d1618f",
        "#61d1a8", "#b561d1",
    ]
    zones_geo = [
        {
            "name": z["name"],
            "population": z["population"],
            "c": palette[i % len(palette)],
            "center": [zone_centers[i][0], zone_centers[i][1]],
            "radiusMeters": zone_radii_m[i],
        }
        for i, z in enumerate(zones)
    ]

    store_to_zidx: dict[str, list[int]] = {s["name"]: [] for s in stores}
    for zi, z in enumerate(zones):
        for sname in z["stores"]:
            store_to_zidx[sname].append(zi)

    # Evenly distribute single-zone stores around each zone center and avoid overlaps
    single_zone_slot: dict[str, tuple[int, int]] = {}
    for zi in range(zone_count):
        singles = [s["name"] for s in stores if store_to_zidx[s["name"]] == [zi]]
        for idx, sname in enumerate(singles):
            single_zone_slot[sname] = (idx, max(1, len(singles)))

    placed_coords: list[tuple[float, float]] = []
    stores_geo = []
    for s in stores:
        zidxs = store_to_zidx[s["name"]]
        if len(zidxs) == 1:
            zi = zidxs[0]
            cx, cy = zone_centers[zi]
            r_deg = zone_radii_deg[zi]
            slot_idx, slot_total = single_zone_slot[s["name"]]
            base_ang = (2 * math.pi * slot_idx / slot_total) + (zi * 0.7)
            lng, lat = cx, cy
            for attempt in range(20):
                ang = base_ang + rng.uniform(-0.28, 0.28) + attempt * 0.35
                dist = r_deg * rng.uniform(0.28, 0.68)
                cand_lng = round(cx + dist * math.cos(ang), 5)
                cand_lat = round(cy + dist * math.sin(ang), 5)
                outside_others = all(
                    math.hypot(cand_lng - zone_centers[ozi][0], cand_lat - zone_centers[ozi][1]) >= zone_radii_deg[ozi] * 1.03
                    for ozi in range(zone_count)
                    if ozi != zi
                )
                far_from_stores = all((cand_lng - px) ** 2 + (cand_lat - py) ** 2 >= 0.014 ** 2 for px, py in placed_coords)
                if outside_others and far_from_stores:
                    lng, lat = cand_lng, cand_lat
                    break
                if outside_others or far_from_stores:
                    lng, lat = cand_lng, cand_lat
        else:
            cx = sum(zone_centers[zi][0] for zi in zidxs) / len(zidxs)
            cy = sum(zone_centers[zi][1] for zi in zidxs) / len(zidxs)
            lng, lat = round(cx, 5), round(cy, 5)
            for attempt in range(24):
                jitter = 0.008 if attempt < 12 else 0.015
                cand_lng = round(cx + rng.uniform(-jitter, jitter), 5)
                cand_lat = round(cy + rng.uniform(-jitter, jitter), 5)
                inside_all = all(
                    math.hypot(cand_lng - zone_centers[zi][0], cand_lat - zone_centers[zi][1]) <= zone_radii_deg[zi] * 0.88
                    for zi in zidxs
                )
                far_from_stores = all((cand_lng - px) ** 2 + (cand_lat - py) ** 2 >= 0.012 ** 2 for px, py in placed_coords)
                if inside_all and far_from_stores:
                    lng, lat = cand_lng, cand_lat
                    break
                if inside_all:
                    lng, lat = cand_lng, cand_lat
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

    # Build organic city silhouette + road network polylines so map-renderer draws terrain & roads cleanly.
    z_min_lng = min(c[0] for c in zone_centers)
    z_max_lng = max(c[0] for c in zone_centers)
    z_min_lat = min(c[1] for c in zone_centers)
    z_max_lat = max(c[1] for c in zone_centers)
    mid_lng = (z_min_lng + z_max_lng) * 0.5
    mid_lat = (z_min_lat + z_max_lat) * 0.5
    rx = max(0.12, (z_max_lng - z_min_lng) * 0.5 + 0.095)
    ry = max(0.12, (z_max_lat - z_min_lat) * 0.5 + 0.095)
    silhouette = []
    for k in range(28):
        ang = 2 * math.pi * k / 28
        wobble = 1.0 + 0.055 * math.sin(3 * ang + 0.4) + 0.035 * math.cos(5 * ang - 0.7)
        px = round(mid_lng + rx * wobble * math.cos(ang), 5)
        py = round(mid_lat + ry * wobble * math.sin(ang), 5)
        silhouette.append([px, py])

    boundary_roads = []
    for i in range(zone_count):
        r1, c1 = divmod(i, cols)
        if c1 + 1 < cols and i + 1 < zone_count:
            boundary_roads.append([list(zone_centers[i]), list(zone_centers[i + 1])])
        if i + cols < zone_count:
            boundary_roads.append([list(zone_centers[i]), list(zone_centers[i + cols])])

    # Add decorative orbital basin scenery + imperial-atlas overrides matching map-renderer/scenery.mjs
    outer_ring = [
        [round(mid_lng + (rx + 0.032) * math.cos(2 * math.pi * k / 28), 5),
         round(mid_lat + (ry + 0.032) * math.sin(2 * math.pi * k / 28), 5)]
        for k in range(28)
    ]
    scenery = [
        {"kind": "polygon", "points": outer_ring, "stroke": "#d1a364", "strokeWidth": 1.4, "opacity": 0.45},
    ]
    scenery_overrides = {
        "imperial-atlas": {
            "#d1a364": {"stroke": "#74522b", "strokeWidthMultiplier": 1.35, "opacityMultiplier": 1.2}
        }
    }
    region_ring = silhouette + [silhouette[0]]

    min_lng = min(p[0] for p in outer_ring) - 0.025
    max_lng = max(p[0] for p in outer_ring) + 0.025
    min_lat = min(p[1] for p in outer_ring) - 0.025
    max_lat = max(p[1] for p in outer_ring) + 0.025
    outline_geo = {
        "name": f"desert-planet — {name}",
        "description": f"Spice Basin orbital survey: {description}",
        "bbox": {
            "minLng": round(min_lng, 5),
            "minLat": round(min_lat, 5),
            "maxLng": round(max_lng, 5),
            "maxLat": round(max_lat, 5),
        },
        "boundary": boundary_roads,
        "silhouette": silhouette,
        "region": {"type": "Polygon", "coordinates": [region_ring]},
        "scenery": scenery,
        "sceneryThemeOverrides": scenery_overrides,
    }

    return {
        "map.yaml": map_yaml,
        "stores.yaml": stores_yaml,
        "zones.yaml": zones_yaml,
        "suppliers.yaml": suppliers_yaml,
        "outline.json": json.dumps(outline_geo, indent=2),
        "zones-geo.json": json.dumps(zones_geo, indent=2),
        "stores-geo.json": json.dumps(stores_geo, indent=2),
    }


def write_map_zip(out_path: Path, files: dict[str, str]) -> Path:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname, content in files.items():
            zf.writestr(fname, content.encode("utf-8"))
    return out_path


def _api_request(
    url: str,
    *,
    method: str = "GET",
    admin_secret: str,
    json_body: object | None = None,
    multipart_file: tuple[str, bytes] | None = None,
) -> object:
    headers = {"X-Admin-Secret": admin_secret}
    data = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif multipart_file is not None:
        filename, file_bytes = multipart_file
        boundary = uuid.uuid4().hex
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        data = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: application/zip\r\n\r\n"
        ).encode("utf-8") + file_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} {method} {url}: {body}") from e


def ensure_teams(server: str, admin_secret: str, count: int, team_names: list[str] | None = None) -> list[dict]:
    existing = _api_request(f"{server}/admin/teams", admin_secret=admin_secret)
    if team_names:
        wanted = team_names[:count]
        by_name = {t["name"]: t for t in existing}
        missing = [n for n in wanted if n not in by_name]
        created: dict[str, dict] = {}
        for i in range(0, len(missing), 30):
            batch = _api_request(
                f"{server}/admin/teams/named-bulk",
                method="POST",
                admin_secret=admin_secret,
                json_body={"names": missing[i : i + 30]},
            )
            for t in batch:
                created[t["name"]] = t
        creds: list[dict] = []
        for n in wanted:
            if n in created:
                creds.append(created[n])
            else:
                t = by_name[n]
                reset = _api_request(
                    f"{server}/admin/teams/{t['id']}/reset-key",
                    method="POST",
                    admin_secret=admin_secret,
                )
                creds.append(reset)
        return creds

    playable = [t for t in existing if t.get("name") != "Spectator"]

    creds: list[dict] = []
    if len(playable) < count:
        needed = count - len(playable)
        existing_names = {t["name"] for t in existing}
        new_names = []
        idx = 1
        while len(new_names) < needed:
            cand = f"Player-{idx:02d}"
            if cand not in existing_names:
                new_names.append(cand)
                existing_names.add(cand)
            idx += 1
        # Endpoint accepts max 30 names per call
        for i in range(0, len(new_names), 30):
            batch = _api_request(
                f"{server}/admin/teams/named-bulk",
                method="POST",
                admin_secret=admin_secret,
                json_body={"names": new_names[i : i + 30]},
            )
            creds.extend(batch)

    # Reset keys for existing playable teams up to `count` so all returned credentials have live API keys
    need_from_existing = max(0, count - len(creds))
    for t in playable[:need_from_existing]:
        reset = _api_request(
            f"{server}/admin/teams/{t['id']}/reset-key",
            method="POST",
            admin_secret=admin_secret,
        )
        creds.append(reset)

    return creds[:count]


def cmd_generate(args: argparse.Namespace) -> None:
    seed = args.seed if args.seed is not None else random.randint(100000, 99999999)
    name = args.name or f"map-{args.players}p-{args.players * args.stores_per_player}s-{seed}"
    out = Path(args.out) if args.out else Path("scriptrunners/maps") / f"{name}.zip"
    files = generate_map_data(
        seed=seed,
        name=name,
        description=f"Generated map ({args.players} players, {args.players * args.stores_per_player} stores, seed {seed})",
        players=args.players,
        stores_per_player=args.stores_per_player,
        zone_count=args.zones,
        supplier_count=args.suppliers,
        pop_per_player=args.pop_per_player,
        demand_per_customer=args.demand_per_customer,
        supplier_mult=args.supplier_mult,
    )
    write_map_zip(out, files)
    print(f"Generated map '{name}' -> {out} (seed={seed}, stores={args.players * args.stores_per_player}, zones={args.zones}, suppliers={args.suppliers})")


def cmd_setup_game(args: argparse.Namespace) -> None:
    server = args.server.rstrip("/")
    if args.map_zip:
        zip_path = Path(args.map_zip)
        cleanup_tmp = False
    else:
        seed = args.seed if args.seed is not None else random.randint(100000, 99999999)
        name = args.name or f"map-{args.players}p-{args.players * args.stores_per_player}s-{seed}"
        files = generate_map_data(
            seed=seed,
            name=name,
            description=f"Generated map ({args.players} players, {args.players * args.stores_per_player} stores, seed {seed})",
            players=args.players,
            stores_per_player=args.stores_per_player,
            zone_count=args.zones,
            supplier_count=args.suppliers,
            pop_per_player=args.pop_per_player,
            demand_per_customer=args.demand_per_customer,
            supplier_mult=args.supplier_mult,
        )
        tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tmp.close()
        zip_path = write_map_zip(Path(tmp.name), files)
        cleanup_tmp = True

    try:
        upload_res = _api_request(
            f"{server}/admin/map/upload",
            method="POST",
            admin_secret=args.admin_secret,
            multipart_file=(zip_path.name, zip_path.read_bytes()),
        )
    finally:
        if cleanup_tmp and zip_path.exists():
            zip_path.unlink()

    map_id = upload_res["mapId"]
    map_name = upload_res["name"]
    print(f"Uploaded map '{map_name}' (mapId={map_id})")

    team_names = [n.strip() for n in args.team_names.split(",") if n.strip()] if args.team_names else None
    teams = ensure_teams(server, args.admin_secret, args.players, team_names=team_names)
    keys_path = Path(args.keys_out)
    keys_path.parent.mkdir(parents=True, exist_ok=True)
    keys_path.write_text(json.dumps(teams, indent=2) + "\n", encoding="utf-8")
    print(f"Prepared {len(teams)} teams -> saved API keys to {keys_path}")

    init_res = _api_request(
        f"{server}/admin/game/init",
        method="POST",
        admin_secret=args.admin_secret,
        json_body={
            "name": f"Test {map_name}",
            "tickIntervalMs": args.tick_ms,
            "playingTicks": args.ticks,
            "auctionRoundDurationSeconds": args.auction_sec,
            "auctionBidCooldownMs": args.bid_cooldown_ms,
            "startingBalance": args.starting_balance,
            "participatingTeamIds": [t["id"] for t in teams],
            "mapId": map_id,
        },
    )
    game_id = init_res["gameId"]
    _api_request(
        f"{server}/admin/game/{game_id}/publish",
        method="POST",
        admin_secret=args.admin_secret,
    )
    print(f"Initialized and published gameId={game_id} (LOBBY open)")

    if args.start_auction:
        _api_request(
            f"{server}/admin/game/{game_id}/start-auction",
            method="POST",
            admin_secret=args.admin_secret,
        )
        print(f"Auction started for gameId={game_id}")


def _add_map_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--seed", type=int, default=None, help="Random seed")
    p.add_argument("--name", default=None, help="Map name (must be unique on server)")
    p.add_argument("--players", type=int, default=20, help="Target player count (default: 20)")
    p.add_argument("--stores-per-player", type=int, default=2, help="Stores per player (default: 2 -> 40 stores)")
    p.add_argument("--zones", type=int, default=13, help="Number of zones (default: 13)")
    p.add_argument("--suppliers", type=int, default=12, help="Number of suppliers (default: 12)")
    p.add_argument("--pop-per-player", type=int, default=335, help="Average zone population per player (default: 335)")
    p.add_argument("--demand-per-customer", type=float, default=1.66, help="Server demandPerCustomer (default: 1.66)")
    p.add_argument("--supplier-mult", type=float, default=1.13, help="Total supplier capacity / total demand (default: 1.13)")


def cmd_preview(args: argparse.Namespace) -> None:
    import http.server
    import functools

    if args.map_zip:
        with zipfile.ZipFile(args.map_zip) as zf:
            outline = json.loads(zf.read("outline.json").decode("utf-8"))
            zones = json.loads(zf.read("zones-geo.json").decode("utf-8"))
            stores = json.loads(zf.read("stores-geo.json").decode("utf-8"))
    else:
        seed = args.seed if args.seed is not None else 42
        name = args.name or f"map-{args.players}p-{args.players * args.stores_per_player}s-{seed}"
        files = generate_map_data(
            seed=seed,
            name=name,
            description=f"Generated map ({args.players} players, {args.players * args.stores_per_player} stores, seed {seed})",
            players=args.players,
            stores_per_player=args.stores_per_player,
            zone_count=args.zones,
            supplier_count=args.suppliers,
            pop_per_player=args.pop_per_player,
            demand_per_customer=args.demand_per_customer,
            supplier_mult=args.supplier_mult,
        )
        outline = json.loads(files["outline.json"])
        zones = json.loads(files["zones-geo.json"])
        stores = json.loads(files["stores-geo.json"])

    payload = json.dumps({"outline": outline, "zones": zones, "stores": stores}).encode("utf-8")
    repo_root = str(Path(__file__).resolve().parent.parent)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            if self.path.split("?")[0] == "/preview-data.json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            super().do_GET()

    handler = functools.partial(Handler, directory=repo_root)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    print(f"Map preview running at: http://127.0.0.1:{args.port}/map-renderer/preview.html")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    parser = argparse.ArgumentParser(description="SpiceRush map generator and 20-player game setup tool")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gen = sub.add_parser("generate", help="Generate a map .zip archive")
    _add_map_args(p_gen)
    p_gen.add_argument("--out", default=None, help="Output .zip path")
    p_gen.set_defaults(func=cmd_generate)

    p_setup = sub.add_parser("setup-game", help="Upload map, ensure 20 teams, init & publish game")
    _add_map_args(p_setup)
    p_setup.add_argument("--map-zip", default=None, help="Existing map .zip to upload (otherwise generates a new one)")
    p_setup.add_argument("--server", default="http://localhost:8080", help="Server URL")
    p_setup.add_argument("--admin-secret", default=os.environ.get("ADMIN_SECRET", "changeme-local"), help="Admin secret")
    p_setup.add_argument("--keys-out", default="scriptrunners/teams_20.json", help="Where to save team API keys")
    p_setup.add_argument("--team-names", default=None, help="Comma-separated explicit team names (e.g. v6-main,v6-2,...)")
    p_setup.add_argument("--tick-ms", type=int, default=1000, help="Tick interval in ms (default: 1000)")
    p_setup.add_argument("--ticks", type=int, default=50, help="Playing ticks (default: 50)")
    p_setup.add_argument("--auction-sec", type=int, default=3, help="Auction round duration in seconds (default: 3)")
    p_setup.add_argument("--bid-cooldown-ms", type=int, default=500, help="Auction bid rate-limit cooldown in ms (default: 500)")
    p_setup.add_argument("--starting-balance", type=int, default=100000, help="Starting cash per team (default: 100000)")
    p_setup.add_argument("--start-auction", action="store_true", help="Immediately start auction after publishing")
    p_setup.set_defaults(func=cmd_setup_game)

    p_prev = sub.add_parser("preview", help="Preview a generated or zipped map in browser via map-renderer")
    _add_map_args(p_prev)
    p_prev.add_argument("--map-zip", default=None, help="Existing map .zip to preview")
    p_prev.add_argument("--port", type=int, default=8765, help="Local HTTP port (default: 8765)")
    p_prev.set_defaults(func=cmd_preview)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
