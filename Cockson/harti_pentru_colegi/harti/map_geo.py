"""Geografia hărților generate (pentru consola jocului): relief, bazin, zone și magazine pe hartă.

Serverul acceptă în arhiva hărții trei fișiere opționale — outline.json, zones-geo.json, stores-geo.json —
pe care consola (map-renderer) le desenează. Fără ele, consola afișează geografia hărții implicite
(alte zone, alte magazine), iar magazinele hărților noastre nu apar corect. Modulul ăsta le generează,
determinist după seed, în stilul hărții lor („desert-planet”): munți desenați cu curbe de nivel,
un bazin central în care stau zonele, pete de nisip, cratere.

Garanții: fiecare magazin e desenat în interiorul TUTUROR zonelor lui; zonele care au magazine comune
se suprapun, celelalte nu se ating. Doar Python standard (fără numpy), ca să meargă oriunde.

    py -3 -m sim.map_geo --map spice --seed 1 --preview     # în browser, cu renderer-ul jocului (ca în consolă)
    py -3 -m sim.map_geo --map contest --seed 1 --png harta.png     # imagine (dacă există matplotlib)
"""
from __future__ import annotations

import argparse
import colorsys
import math
import random

KM_PER_DEG = 111.32
LNG0, LAT0 = 0.30, 0.15                  # centrul hărții (aproape de ecuator, ca harta lor)

# stilurile curbelor de nivel din harta implicită (tema „imperial-atlas” le recolorează după aceste chei)
CONTOUR_STYLES = [("#ab824d", 0.55, 0.30), ("#bf975c", 0.8, 0.38), ("#d1a364", 0.9, 0.53)]
THEME_OVERRIDES = {"imperial-atlas": {c: {"stroke": "#74522b", "strokeWidthMultiplier": 1.35, "opacityMultiplier": 1.2}
                                      for c in ("#d1a364", "#ab824d", "#d9af73", "#bf975c", "#d3a354")}}
RANGE_NAMES = ["Shield Wall", "Ochre Spine", "Dune Sea", "Ash Mesas", "Glass Flats", "Saltpan Rim",
               "Red Teeth", "Windbreak Ridge", "Old Caldera", "Sunken Steps", "Copper Bluffs", "Mirage Fold"]


def _deg(x_km: float, y_km: float) -> list[float]:
    return [round(LNG0 + x_km / KM_PER_DEG, 6), round(LAT0 + y_km / KM_PER_DEG, 6)]


def _smooth(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def _zone_color(i: int) -> str:
    h = (0.62 + i * 0.381966) % 1.0                    # unghiul de aur: culori bine separate
    r, g, b = colorsys.hls_to_rgb(h, 0.60, 0.55)
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


# ---------------------------------------------------------------- zone și magazine
def layout_zones(zones: list[dict], rnd: random.Random) -> tuple[list[list[float]], list[float]]:
    """Cercuri pentru zone (km). Zonele cu magazine comune se suprapun (ca magazinul să stea în ambele),
    celelalte nu se ating. Așezare cu forțe (arcuri + respingere), mai multe încercări, păstrăm cea mai bună."""
    n = len(zones)
    radii = [(4200 + 5.0 * z["population"]) / 1000.0 for z in zones]
    names = [set(z["stores"]) for z in zones]
    linked = [[bool(names[i] & names[j]) and i != j for j in range(n)] for i in range(n)]

    def violation(pos):
        bad = 0.0
        for i in range(n):
            for j in range(i + 1, n):
                d = math.hypot(pos[j][0] - pos[i][0], pos[j][1] - pos[i][1])
                rr = radii[i] + radii[j]
                bad += max(0.0, d - 0.80 * rr) * 3 if linked[i][j] else max(0.0, 1.0 * rr - d)
        return bad

    best, best_bad = None, float("inf")
    for attempt in range(6):
        spread = math.sqrt(n) * 9.0
        pos = [[rnd.uniform(-spread, spread), rnd.uniform(-spread, spread)] for _ in range(n)]
        iters = 1600
        for it in range(iters):
            step = 0.22 * (1.0 - it / iters) + 0.02
            force = [[0.0, 0.0] for _ in range(n)]
            for i in range(n):
                for j in range(i + 1, n):
                    dx, dy = pos[j][0] - pos[i][0], pos[j][1] - pos[i][1]
                    d = math.hypot(dx, dy) or 1e-6
                    ux, uy = dx / d, dy / d
                    rr = radii[i] + radii[j]
                    if linked[i][j]:
                        f = 1.0 * (d - 0.72 * rr)              # arc: suprapunere ~28%
                    else:
                        gap = 1.12 * rr
                        f = -1.6 * (gap - d) if d < gap else 0.0
                    force[i][0] += f * ux; force[i][1] += f * uy
                    force[j][0] -= f * ux; force[j][1] -= f * uy
            for i in range(n):
                force[i][0] -= 0.006 * pos[i][0]               # ușor strânse spre centru (un singur bazin)
                force[i][1] -= 0.006 * pos[i][1]
                pos[i][0] += step * force[i][0]
                pos[i][1] += step * force[i][1]
        bad = violation(pos)
        if bad < best_bad:
            best, best_bad = [p[:] for p in pos], bad
        if bad < 0.5:
            break
    cx = sum(p[0] for p in best) / n
    cy = sum(p[1] for p in best) / n
    return [[p[0] - cx, p[1] - cy] for p in best], radii


def place_stores(stores: list[dict], zones: list[dict], centers, radii, rnd: random.Random) -> dict:
    """Poziția fiecărui magazin: în toate zonele lui, în afara celorlalte, nu peste alt magazin."""
    zi = {z["name"]: i for i, z in enumerate(zones)}
    member = {s["name"]: [zi[z["name"]] for z in zones if s["name"] in z["stores"]] for s in stores}
    placed: dict[str, list[float]] = {}

    def score(p, mine):
        inside = max((math.hypot(p[0] - centers[k][0], p[1] - centers[k][1]) - 0.88 * radii[k]) for k in mine)
        outside = max((0.0,) + tuple(radii[k] * 1.0 - math.hypot(p[0] - centers[k][0], p[1] - centers[k][1])
                                     for k in range(len(zones)) if k not in mine))
        near = min((math.hypot(p[0] - q[0], p[1] - q[1]) for q in placed.values()), default=99.0)
        return max(0.0, inside) * 10 + outside * 10 + max(0.0, 1.1 - near) * 3

    order = sorted(stores, key=lambda s: -len(member[s["name"]]))      # întâi cele din mai multe zone
    for s in order:
        mine = member[s["name"]] or [0]
        cx = sum(centers[k][0] for k in mine) / len(mine)
        cy = sum(centers[k][1] for k in mine) / len(mine)
        spread = min(radii[k] for k in mine) * (0.75 if len(mine) == 1 else 0.35)
        best, best_sc = [cx, cy], score([cx, cy], mine)
        for _ in range(400):
            a, r = rnd.uniform(0, 2 * math.pi), spread * math.sqrt(rnd.random())
            p = [cx + r * math.cos(a), cy + r * math.sin(a)]
            sc = score(p, mine)
            if sc < best_sc:
                best, best_sc = p, sc
                if sc == 0:
                    break
        placed[s["name"]] = best
    return placed


# ---------------------------------------------------------------- relief (curbe de nivel)
def _contours(field, xs, ys, level):
    """Marching squares: curbele închise ale nivelului `level` (câmpul e 0 pe margini -> toate închise)."""
    ny, nx = len(field), len(field[0])
    segs = []

    def interp(p1, p2, v1, v2):
        t = (level - v1) / (v2 - v1) if v2 != v1 else 0.5
        return (p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1]))

    for j in range(ny - 1):
        for i in range(nx - 1):
            v = (field[j][i], field[j][i + 1], field[j + 1][i + 1], field[j + 1][i])
            idx = sum(1 << k for k in range(4) if v[k] > level)
            if idx in (0, 15):
                continue
            c = ((xs[i], ys[j]), (xs[i + 1], ys[j]), (xs[i + 1], ys[j + 1]), (xs[i], ys[j + 1]))
            e = {0: lambda: interp(c[0], c[1], v[0], v[1]), 1: lambda: interp(c[1], c[2], v[1], v[2]),
                 2: lambda: interp(c[2], c[3], v[2], v[3]), 3: lambda: interp(c[3], c[0], v[3], v[0])}
            table = {1: [(3, 0)], 2: [(0, 1)], 3: [(3, 1)], 4: [(1, 2)], 6: [(0, 2)], 7: [(3, 2)], 8: [(2, 3)],
                     9: [(0, 2)], 11: [(1, 2)], 12: [(1, 3)], 13: [(0, 1)], 14: [(3, 0)]}
            if idx in (5, 10):
                center = sum(v) / 4
                if idx == 5:
                    pairs = [(3, 2), (0, 1)] if center > level else [(3, 0), (1, 2)]
                else:
                    pairs = [(0, 3), (2, 1)] if center > level else [(0, 1), (2, 3)]
            else:
                pairs = table[idx]
            for a, b in pairs:
                segs.append((e[a](), e[b]()))
    # unim segmentele în bucle
    key = lambda p: (round(p[0], 4), round(p[1], 4))
    adj: dict = {}
    for k, (a, b) in enumerate(segs):
        adj.setdefault(key(a), []).append((k, b))
        adj.setdefault(key(b), []).append((k, a))
    used = [False] * len(segs)
    loops = []
    for k, (a, b) in enumerate(segs):
        if used[k]:
            continue
        used[k] = True
        loop, cur = [a, b], b
        while True:
            nxt = None
            for kk, other in adj.get(key(cur), []):
                if not used[kk]:
                    used[kk] = True
                    nxt = other
                    break
            if nxt is None or key(nxt) == key(loop[0]):
                break
            loop.append(nxt)
            cur = nxt
        if len(loop) >= 6:
            loops.append(loop)
    return loops


def _simplify(loop, min_km=0.45):
    out = [loop[0]]
    for p in loop[1:]:
        if math.hypot(p[0] - out[-1][0], p[1] - out[-1][1]) >= min_km:
            out.append(p)
    return out if len(out) >= 4 else loop


def build_terrain(basin_r, rnd: random.Random, extent: float):
    """Câmp de relief: un zid de munți, câteva lanțuri și mese izolate în jurul bazinului (bazinul rămâne plat)."""
    feats = []                                            # (cx, cy, unghi, lungime, lățime, amplitudine)
    a0 = rnd.uniform(0, 2 * math.pi)
    big = 3
    for k in range(big):                                  # lanțuri mari, lipite de bazin
        a = a0 + k * 2 * math.pi / big + rnd.uniform(-0.4, 0.4)
        dist = basin_r(a) + rnd.uniform(9, 13)
        cx, cy = dist * math.cos(a), dist * math.sin(a)
        ang = a + math.pi / 2 + rnd.uniform(-0.35, 0.35)  # de-a lungul marginii bazinului
        length, width = rnd.uniform(24, 38), rnd.uniform(6, 9)
        for _ in range(9):                                # neregulat: mai mulți „umeri”
            t = rnd.uniform(-0.8, 0.8)
            feats.append((cx + t * length * math.cos(ang) + rnd.uniform(-3, 3),
                          cy + t * length * math.sin(ang) + rnd.uniform(-3, 3),
                          ang + rnd.uniform(-0.3, 0.3), length * rnd.uniform(0.35, 0.6),
                          width * rnd.uniform(0.6, 1.1), rnd.uniform(0.6, 1.0)))
    for _ in range(rnd.randint(4, 6)):                    # mese și dune izolate, mai departe
        a = rnd.uniform(0, 2 * math.pi)
        dist = basin_r(a) + rnd.uniform(18, max(19.0, extent - basin_r(a) - 6))
        cx, cy = dist * math.cos(a), dist * math.sin(a)
        ang = rnd.uniform(0, math.pi)
        for _ in range(rnd.randint(1, 3)):
            feats.append((cx + rnd.uniform(-4, 4), cy + rnd.uniform(-4, 4), ang + rnd.uniform(-0.5, 0.5),
                          rnd.uniform(4, 8), rnd.uniform(2.5, 4.5), rnd.uniform(0.35, 0.7)))
    return feats


def build_geo(m: dict, seed: int = 0) -> tuple[dict, list[dict], list[dict]]:
    """(outline, zones-geo, stores-geo) pentru harta `m` (formatul din sim/maps.py)."""
    rnd = random.Random(seed * 7919 + len(m["stores"]) * 31 + 17)
    zones, stores = m["zones"], m["stores"]
    centers, radii = layout_zones(zones, rnd)
    pos = place_stores(stores, zones, centers, radii, rnd)

    # marginea bazinului: cât de departe ajung zonele pe fiecare direcție (+ margine neregulată)
    phases = [rnd.uniform(0, 2 * math.pi) for _ in range(3)]

    def basin_r(a):
        sup = max(c[0] * math.cos(a) + c[1] * math.sin(a) + r for c, r in zip(centers, radii))
        wobble = 1.0 + 0.10 * math.sin(3 * a + phases[0]) + 0.06 * math.sin(5 * a + phases[1])
        return max(8.0, sup) + 4.0 * wobble + 2.0

    extent = max(basin_r(a / 8 * math.pi) for a in range(16)) + 30.0
    feats = build_terrain(basin_r, rnd, extent)

    step = extent * 2 / 120.0
    xs = [-extent + i * step for i in range(121)]
    ys = [-extent + j * step for j in range(121)]
    # rugozitate: valuri mici suprapuse, ca curbele de nivel să nu fie perfect netede
    ph = [rnd.uniform(0, 2 * math.pi) for _ in range(6)]

    def rough(x, y):
        return (0.55 * math.sin(x / 4.1 + ph[0]) * math.sin(y / 5.3 + ph[1])
                + 0.30 * math.sin((x + 0.6 * y) / 2.2 + ph[2]) + 0.22 * math.sin((y - 0.4 * x) / 1.7 + ph[3])
                + 0.15 * math.sin(x / 1.1 + ph[4]) * math.cos(y / 1.3 + ph[5]))

    field = []
    for y in ys:
        row = []
        for x in xs:
            v = 0.0
            for cx, cy, ang, ln, wd, amp in feats:
                dx, dy = x - cx, y - cy
                u = dx * math.cos(ang) + dy * math.sin(ang)
                w = -dx * math.sin(ang) + dy * math.cos(ang)
                q = (u / ln) ** 2 + (w / wd) ** 2
                if q < 9:
                    v += amp * math.exp(-q)
            if v > 0:
                v *= 1.0 + 0.22 * rough(x, y)
            d, a = math.hypot(x, y), math.atan2(y, x)
            v *= _smooth((d - basin_r(a) - 3.0) / 9.0)        # bazinul rămâne plat
            edge = min(x + extent, extent - x, y + extent, extent - y)
            v *= _smooth(edge / 8.0)                           # 0 pe margini -> curbe închise
            row.append(v)
        field.append(row)
    vmax = max(max(r) for r in field) or 1.0
    scenery = []
    n_levels = 24
    for k in range(n_levels):
        level = vmax * (0.05 + 0.9 * k / n_levels)
        stroke, width, op = CONTOUR_STYLES[2] if k % 5 == 0 else CONTOUR_STYLES[k % 2]
        for loop in _contours(field, xs, ys, level):
            pts = _simplify(loop)
            if len(pts) >= 4:
                scenery.append({"kind": "polygon", "points": [_deg(*p) for p in pts],
                                "stroke": stroke, "strokeWidth": width, "opacity": op})
    # pete de nisip și cratere (sub tot restul), doar în afara bazinului
    for _ in range(90):
        a = rnd.uniform(0, 2 * math.pi)
        d = basin_r(a) + rnd.uniform(4, extent * 0.9)
        x, y = d * math.cos(a), d * math.sin(a)
        if abs(x) > extent - 6 or abs(y) > extent - 6:
            continue
        scenery.insert(0, {"kind": "circle", "center": _deg(x, y), "radiusMeters": rnd.randint(300, 1300),
                           "fill": "#cbb58b", "opacity": 0.24})
    for _ in range(6):
        a = rnd.uniform(0, 2 * math.pi)
        d = basin_r(a) + rnd.uniform(10, extent * 0.7)
        x, y = d * math.cos(a), d * math.sin(a)
        for k, rr in enumerate((2600, 1800, 1100)):
            scenery.insert(0, {"kind": "circle", "center": _deg(x, y), "radiusMeters": rr,
                               "fill": "#b9b29f", "opacity": round(0.12 + 0.03 * k, 3)})
    # nume de munți, discret
    names = rnd.sample(RANGE_NAMES, min(3, len(RANGE_NAMES)))
    chosen = []
    for f in sorted(feats, key=lambda f: -f[5] * f[3]):
        if all(math.hypot(f[0] - g[0], f[1] - g[1]) > 25 for g in chosen):
            chosen.append(f)
    for nm, f in zip(names, chosen):
        scenery.append({"kind": "text", "position": _deg(f[0], f[1] - f[4] - 4), "text": nm,
                        "fill": "#8a6b3d", "fontSize": 13, "opacity": 0.55})

    ring = [_deg((basin_r(a) - 1.0) * math.cos(a), (basin_r(a) - 1.0) * math.sin(a))
            for a in [i * 2 * math.pi / 96 for i in range(96)]]
    silhouette = ring[:]                                   # bazinul, desenat ca „oraș” (stratul City)
    ring.append(ring[0])
    # drumuri (stratul Roads): între zonele care au magazine comune + fiecare zonă legată de cea mai apropiată,
    # ca rețeaua să fie conexă — ca pe hărțile colegilor
    roads, seen = [], set()
    n = len(zones)
    names = [set(z["stores"]) for z in zones]
    for i in range(n):
        near = sorted(range(n), key=lambda j: math.dist(centers[i], centers[j]))[1:2]
        for j in range(n):
            if j != i and (names[i] & names[j] or j in near):
                key = (min(i, j), max(i, j))
                if key not in seen:
                    seen.add(key)
                    roads.append([_deg(*centers[i]), _deg(*centers[j])])
    lo, hi = _deg(-extent, -extent), _deg(extent, extent)
    outline = {
        # „desert-planet” / „Spice Basin” în nume și descriere: consola jocului alege după asta tema
        # deșertului (aceeași ca hărțile colegilor), nu tema implicită „city”
        "name": f"desert-planet — {m.get('name', 'generated')}",
        "description": "Spice Basin orbital survey: one central basin ringed by contour-drawn ranges; every store "
                       "lies inside all of its zones.",
        "bbox": {"minLng": lo[0], "minLat": lo[1], "maxLng": hi[0], "maxLat": hi[1]},
        "boundary": roads, "silhouette": silhouette,
        "region": {"type": "Polygon", "coordinates": [ring]},
        "scenery": scenery,
        "sceneryThemeOverrides": THEME_OVERRIDES,
    }
    zones_geo = [{"name": z["name"], "population": z["population"], "c": _zone_color(i),
                  "center": _deg(*centers[i]), "radiusMeters": int(radii[i] * 1000)} for i, z in enumerate(zones)]
    zone_of = {s["name"]: [z["name"] for z in zones if s["name"] in z["stores"]] for s in stores}
    stores_geo = [{"name": s["name"], "shelfCapacity": s["shelfCapacity"],
                   "lng": _deg(*pos[s["name"]])[0], "lat": _deg(*pos[s["name"]])[1],
                   "zones": zone_of[s["name"]]} for s in stores]
    return outline, zones_geo, stores_geo


def check_geo(zones_geo: list[dict], stores_geo: list[dict]) -> list[str]:
    """Probleme de geometrie: magazin în afara unei zone a lui sau în interiorul unei zone străine."""
    probs = []
    zc = {z["name"]: z for z in zones_geo}
    for s in stores_geo:
        for zn, z in zc.items():
            d = math.hypot(s["lng"] - z["center"][0], s["lat"] - z["center"][1]) * KM_PER_DEG * 1000
            if zn in s["zones"] and d > z["radiusMeters"]:
                probs.append(f"{s['name']} e în afara zonei lui {zn} ({d:.0f} m > {z['radiusMeters']} m)")
            if zn not in s["zones"] and d < z["radiusMeters"]:
                probs.append(f"{s['name']} e desenat în zona străină {zn}")
    return probs


def render_png(outline, zones_geo, stores_geo, path: str):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Circle, Polygon
    fig, ax = plt.subplots(figsize=(10, 10))
    ax.set_facecolor("#efe2c4")
    m = KM_PER_DEG * 1000
    for it in outline["scenery"]:
        if it["kind"] == "circle":
            ax.add_patch(Circle(it["center"], it["radiusMeters"] / m, color=it["fill"], alpha=it["opacity"], lw=0))
        elif it["kind"] == "polygon":
            ax.add_patch(Polygon(it["points"], closed=True, fill=False, edgecolor=it["stroke"],
                                 lw=it["strokeWidth"], alpha=it["opacity"]))
        else:
            ax.text(*it["position"], it["text"], color=it["fill"], fontsize=9, alpha=it["opacity"], ha="center")
    if outline.get("silhouette"):
        ax.add_patch(Polygon(outline["silhouette"], closed=True, facecolor="#e6d3a8", edgecolor="#8a6b3d", lw=1, alpha=0.7))
    for road in outline.get("boundary") or []:
        ax.plot([p[0] for p in road], [p[1] for p in road], color="#9c7b4b", lw=0.8, alpha=0.6)
    for z in zones_geo:
        ax.add_patch(Circle(z["center"], z["radiusMeters"] / m, color=z["c"], alpha=0.18))
        ax.add_patch(Circle(z["center"], z["radiusMeters"] / m, fill=False, ec=z["c"], lw=1.2))
        ax.text(z["center"][0], z["center"][1] + z["radiusMeters"] / m * 0.55, f"{z['name']}\npop {z['population']}",
                ha="center", fontsize=7, color="#3d2f1c")
    ax.scatter([s["lng"] for s in stores_geo], [s["lat"] for s in stores_geo], s=14, c="#2b2118", zorder=5)
    b = outline["bbox"]
    ax.set_xlim(b["minLng"], b["maxLng"]); ax.set_ylim(b["minLat"], b["maxLat"]); ax.set_aspect("equal")
    ax.set_xticks([]); ax.set_yticks([])
    plt.savefig(path, dpi=90, bbox_inches="tight")
    plt.close(fig)


PREVIEW_HTML = """<!DOCTYPE html>
<html lang="ro"><head><meta charset="utf-8"><title>Dragon — previzualizare hartă</title>
<link rel="stylesheet" href="/map-renderer/map.css"><link rel="stylesheet" href="/map-renderer/themes/desert-planet.css">
<style>
 body{margin:0;background:#1c1510;color:#ead7b0;font-family:Georgia,serif}
 header{padding:14px 22px;display:flex;justify-content:space-between;align-items:flex-end;gap:20px}
 h1{margin:0;font-size:22px} .sub{font-size:12px;color:#cbb583;margin-top:4px;max-width:900px}
 main{display:grid;grid-template-columns:1fr 330px;gap:14px;padding:0 22px 22px;box-sizing:border-box}
 #root{height:calc(100vh - 250px);min-height:420px;width:100%;position:relative;border:1px solid #6b5332;border-radius:8px;overflow:hidden}
 aside{max-height:calc(100vh - 110px)}
 #root canvas{width:100%;height:100%;display:block}
 aside{overflow:auto;background:#241b13;border:1px solid #6b5332;border-radius:8px;padding:12px 14px;font-size:13px}
 aside h2{font-size:14px;margin:6px 0 8px;color:#e8c886} table{width:100%;border-collapse:collapse}
 td{padding:3px 4px;border-bottom:1px solid #3a2c1d} td.n{text-align:right;color:#cbb583}
 .dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;vertical-align:middle}
 #status{font-size:12px;color:#e8c886;min-height:16px} #controls{margin-top:8px}
</style></head><body>
<header><div><h1 id="t">Hartă</h1><div class="sub" id="d"></div></div><div id="status"></div></header>
<main><div><div class="retail-map theme-desert-planet" id="root"><canvas id="c"></canvas></div><div id="controls"></div></div>
<aside><h2>Zone</h2><table id="zones"></table><h2>Furnizori</h2><table id="sups"></table></aside></main>
<script type="module">
import { createMapRenderer } from '/map-renderer/renderer.mjs';
import { attachMapInteractions } from '/map-renderer/interactions.mjs';
import { createMapControls } from '/map-renderer/controls.mjs';
const data = await (await fetch('/preview-data.json')).json();
document.getElementById('t').textContent = data.title;
document.getElementById('d').textContent = data.subtitle;
const zt = document.getElementById('zones');
for (const z of [...data.zones].sort((a,b)=>b.population-a.population)) {
  const n = data.stores.filter(s=>s.zones.includes(z.name)).length;
  zt.insertAdjacentHTML('beforeend', `<tr><td><span class="dot" style="background:${z.c}"></span>${z.name}</td><td class="n">pop ${z.population}</td><td class="n">${n} mag.</td></tr>`);
}
const st = document.getElementById('sups');
for (const s of data.suppliers) st.insertAdjacentHTML('beforeend', `<tr><td>${s.name}</td><td class="n">${s.pricePerUnit}/u</td><td class="n">${s.capacityPerTick}/tick</td></tr>`);
const canvas = document.getElementById('c');
const renderer = createMapRenderer(canvas, { data, mode: 'preview', theme: { id: 'imperial-atlas' } });
attachMapInteractions(canvas, renderer, { onStoreActivate(s) {
  document.getElementById('status').textContent = `${s.name} — raft ${s.shelfCapacity} — zone: ${s.zones.join(', ')}`; } });
const controls = createMapControls(document.getElementById('controls'), renderer, { mode: 'preview' });
controls.refresh(); renderer.render();
</script></body></html>"""


def find_renderer() -> str | None:
    """Folderul map-renderer al jocului: în repo (lângă dragon) sau în proiectul serverului."""
    import os
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))          # .../dragon
    cands = [os.path.join(here, "..", "map-renderer"),
             os.path.join(os.path.expanduser("~"), "SpiceRush", "map-renderer"),
             os.path.join(here, "..", "..", "SpiceRush", "map-renderer")]
    for c in cands:
        if os.path.exists(os.path.join(c, "renderer.mjs")):
            return os.path.abspath(c)
    return None


def serve_preview(m: dict, outline, zones_geo, stores_geo, port: int = 8766, open_browser: bool = True):
    """Previzualizare în browser cu renderer-ul jocului (exact cum o desenează consola)."""
    import functools
    import http.server
    import json
    import os
    import webbrowser
    rdir = find_renderer()
    if rdir is None:
        raise SystemExit("Nu găsesc folderul map-renderer (nici lângă dragon, nici în ~/SpiceRush).")
    payload = json.dumps({"outline": outline, "zones": zones_geo, "stores": stores_geo,
                          "suppliers": m["suppliers"], "title": m["name"],
                          "subtitle": f"{len(m['stores'])} magazine · {len(m['zones'])} zone · "
                                      f"{len(m['suppliers'])} furnizori · populație "
                                      f"{sum(z['population'] for z in m['zones'])}"}).encode("utf-8")
    page = PREVIEW_HTML.encode("utf-8")
    root = os.path.dirname(rdir)

    class H(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = self.path.split("?")[0]
            if path in ("/", "/index.html"):
                body, ctype = page, "text/html; charset=utf-8"
            elif path == "/preview-data.json":
                body, ctype = payload, "application/json"
            elif path.startswith("/map-renderer/"):
                return super().do_GET()
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def guess_type(self, path):
            return "text/javascript" if str(path).endswith(".mjs") else super().guess_type(path)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", port), functools.partial(H, directory=root))
    url = f"http://127.0.0.1:{port}/"
    print(f"Previzualizare: {url}   (renderer: {rdir})   Ctrl+C ca să oprești.")
    if open_browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def main():
    try:
        from sim.maps import generate_map            # în repo-ul lui Dragon
    except ImportError:
        from .harta_dragon import generate_map       # copia din turneu/harti
    ap = argparse.ArgumentParser()
    ap.add_argument("--map", default="contest")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--png", default=None, help="salvează o previzualizare (necesită matplotlib)")
    ap.add_argument("--preview", action="store_true", help="deschide harta în browser cu renderer-ul jocului")
    ap.add_argument("--port", type=int, default=8766)
    a = ap.parse_args()
    m = generate_map(a.map, a.seed)
    outline, zg, sg = build_geo(m, a.seed)
    probs = check_geo(zg, sg)
    print(f"{len(zg)} zone, {len(sg)} magazine, {len(outline['scenery'])} elemente de relief; "
          f"{'fără probleme' if not probs else str(len(probs)) + ' probleme'}")
    for p in probs[:10]:
        print("  -", p)
    if a.png:
        render_png(outline, zg, sg, a.png)
        print("previzualizare:", a.png)
    if a.preview:
        serve_preview(m, outline, zg, sg, a.port)


if __name__ == "__main__":
    main()
