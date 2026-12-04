"""Meci offline complet (fără server): botul Dragon (unul sau mai mulți) contra adversari scriptați,
pe replica Python a motorului. Rapid -> folosit de teste și de antrenorul offline.

    python -m sim.offline --ticks 50 --dragons 1 --naive 6 --aggressive 6 --map default --seed 1
"""
from __future__ import annotations

import argparse
import logging
import random
import time

import model as M
from client import ApiError, LatencyTracker
from config import Params
from sim.engine import SimError, World
from sim.maps import default_map, generate_map

log = logging.getLogger("offline")


class FakeClient:
    """Aceleași metode ca client.Client, dar pe lumea simulată."""

    def __init__(self, world: World, team: str):
        self.w, self.team = world, team
        self.latency = LatencyTracker()

    def _wrap(self, fn, *a):
        try:
            return fn(*a)
        except SimError as e:
            raise ApiError(e.status, {"error": e.message, "code": e.code}) from None

    def me(self):
        return {"teamName": self.team, "balance": self.w.teams[self.team]["balance"]}

    def game_state(self):
        return self.w.game_state_json()

    def game_map(self):
        return self.w.map_json()

    def suppliers(self):
        return self.w.suppliers_json()

    def store(self, sid):
        s = self.w.stores[sid]
        return {"id": sid, "name": s["name"], "shelfCapacity": s["shelf"], "rating": s["rating"], "owner": s["owner"]}

    def set_price(self, sid, price):
        return self._wrap(self.w.set_price, self.team, int(sid), int(price))

    def submit_contract(self, sup, sid, qty, offered, dur):
        return self._wrap(self.w.submit_contract, self.team, int(sup), int(sid), int(qty), int(offered), int(dur))

    def cancel_contract(self, cid):
        return self._wrap(self.w.cancel_contract, self.team, int(cid))

    def bid(self, *a):
        raise ApiError(409, {"error": "no auction offline", "code": "WRONG_PHASE"})


# ------------------------------------------------------------------ adversari scriptați
class NaivePolicy:
    """Ca botul de referință: preț fix 1.2 × costul mediu, 10 bucăți/tick de la 3 furnizori, prima ofertă = listat."""

    def __init__(self, world: World, team: str, rnd: random.Random):
        self.w, self.team = world, team
        self.margin = rnd.uniform(1.1, 1.6)

    def act(self):
        w = self.w
        mine = [sid for sid, s in w.stores.items() if s["owner"] == self.team]
        if not mine:
            return
        for sid in mine:
            w.stores[sid]["price"] = int(w.avg_cost * self.margin)
        live = [c for c in w.contracts.values() if c.team == self.team and c.status in ("QUEUED", "ACTIVE")]
        cap = M.max_contract_duration(w.gp.playing_ticks, w.gp.max_contract_fraction)
        for sup_id in list(w.suppliers)[: max(0, 3 - len(live))]:
            try:
                w.submit_contract(self.team, sup_id, mine[0], 10, w.suppliers[sup_id]["price"], cap)
            except SimError:
                pass


class AggressivePolicy:
    """Rival mai bun: preț ≈ R/2 ± zgomot, comandă după cerere la cel mai ieftin furnizor cu +2."""

    def __init__(self, world: World, team: str, rnd: random.Random):
        self.w, self.team, self.rnd = world, team, rnd
        self.frac = rnd.uniform(0.45, 0.65)
        self.qty = rnd.randint(60, 140)

    def act(self):
        w = self.w
        res = w.gp.elasticity_k * w.avg_cost
        cap = M.max_contract_duration(w.gp.playing_ticks, w.gp.max_contract_fraction)
        for sid, s in w.stores.items():
            if s["owner"] != self.team:
                continue
            s["price"] = max(1, int(res * self.frac + self.rnd.randint(-2, 2)))
            cover = sum(c.qty for c in w.contracts.values()
                        if c.store == sid and c.status in ("QUEUED", "ACTIVE") and c.end >= w.tick + 2)
            if w.tick > w.gp.playing_ticks - 2 or cover >= self.qty:
                continue
            for sup_id in sorted(w.suppliers, key=lambda i: w.suppliers[i]["price"]):
                sup = w.suppliers[sup_id]
                if sup["cap"] - sup["used"] >= self.qty - cover:
                    try:
                        w.submit_contract(self.team, sup_id, sid, self.qty - cover, sup["price"] + 2, cap)
                    except SimError:
                        pass
                    break


# ------------------------------------------------------------------ meciul
def run_match(map_def: dict | None = None, ticks: int = 50, dragons: int = 1, naive: int = 6,
              aggressive: int = 6, seed: int = 1, params: Params | list[Params] | None = None,
              gp: M.GameParams | None = None, stores_per_team: int = 2, quiet: bool = True) -> dict:
    from bot import DragonBot   # import târziu (evită ciclul)

    rnd = random.Random(seed)
    gp = gp or M.GameParams()
    gp = M.GameParams(**{**gp.__dict__, "playing_ticks": ticks})
    m = map_def or default_map()
    w = World.from_yaml_like(gp, m["stores"], m["zones"], m["suppliers"])
    names = [f"dragon{i}" for i in range(dragons)] + [f"naive{i}" for i in range(naive)] + \
            [f"aggr{i}" for i in range(aggressive)]
    for n in names:
        w.teams[n] = {"balance": 100_000, "revenue": 0}
    # „licitația” offline: fiecare echipă primește magazine aleator; plătește un preț tipic
    sids = list(w.stores)
    rnd.shuffle(sids)
    order = names[:]
    rnd.shuffle(order)
    i = 0
    for _ in range(stores_per_team):
        for n in order:
            if i < len(sids):
                w.stores[sids[i]]["owner"] = n
                w.teams[n]["balance"] -= 8_000
                i += 1
    plist = params if isinstance(params, list) else [params or Params()] * dragons
    bots = []
    for k in range(dragons):
        b = DragonBot(FakeClient(w, names[k]), plist[k], gp)
        b.refresh_world(full=True)
        b.s.phase = "PLAYING"
        b.park_new_stores()
        bots.append(b)
    pols = [NaivePolicy(w, n, rnd) for n in names if n.startswith("naive")] + \
           [AggressivePolicy(w, n, rnd) for n in names if n.startswith("aggr")]
    t_bot = 0.0
    level = logging.getLogger().level
    if quiet:
        logging.getLogger().setLevel(logging.WARNING)
    try:
        # tick 0: decizii înainte de primul tick
        for b in bots:
            t0 = time.perf_counter()
            b.playing_step()
            t_bot += time.perf_counter() - t0
        for p in pols:
            p.act()
        while w.phase == "PLAYING":
            w.step()
            now = time.time() * 1000
            for b in bots:
                s = b.s
                s.on_event("tick", w.ev_tick(), now)
                s.on_event("zone-stats", w.ev_zone_stats(), now)
                s.on_event("market", w.ev_market(s.team_name), now)
                s.on_event("contracts", w.ev_contracts(s.team_name), now)
                if w.phase == "PLAYING":
                    t0 = time.perf_counter()
                    b.playing_step()
                    t_bot += time.perf_counter() - t0
            if w.phase == "PLAYING":
                for p in pols:
                    p.act()
    finally:
        logging.getLogger().setLevel(level)
    scores = {n: w.score(n) for n in names}
    ranking = sorted(scores, key=lambda n: -scores[n])
    return {"scores": scores, "ranking": ranking, "bot_ms_per_tick": 1000 * t_bot / max(1, ticks * max(1, dragons)),
            "world": w}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ticks", type=int, default=50)
    ap.add_argument("--dragons", type=int, default=1)
    ap.add_argument("--naive", type=int, default=6)
    ap.add_argument("--aggressive", type=int, default=5)
    ap.add_argument("--map", default="default", choices=["default", "scarcity", "crowded", "sparse", "rich", "random"])
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--params", default=None)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING,
                        format="%(levelname)-5s %(name)s: %(message)s")
    m = default_map() if a.map == "default" else generate_map(a.map, a.seed)
    r = run_match(m, a.ticks, a.dragons, a.naive, a.aggressive, a.seed, Params.load(a.params), quiet=not a.verbose)
    for i, n in enumerate(r["ranking"], 1):
        print(f"{i:2d}. {n:10s} {r['scores'][n]:>10,}")
    print(f"timp decizie bot: {r['bot_ms_per_tick']:.1f} ms/tick")


if __name__ == "__main__":
    main()
