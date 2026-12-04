"""Simulator de licitație secvențială (exact regulile serverului), cu ceas simulat.

Formatul implicit = cel anunțat pentru concurs: 40 de magazine, 20 de echipe, maxim 2 magazine pe echipă,
runde de 10 s, cooldown 500 ms per echipă, starea publicată la 250 ms, oferta trebuie să ajungă înainte
de termen. Botul nostru (AuctionSniper, codul real) licitează contra unor stiluri de rivali:
  cockson  — licitează în ultimele 2.5 s, +5% peste oferta curentă, până la 50% din valoare
  jumper   — o singură ofertă mare în ultimele ~400 ms
  early    — o ofertă la începutul rundei, apoi nimic
  naive    — 30% din cash pe prima rundă (ca botul de referință), un singur magazin
  dragon   — alte copii ale botului nostru (parametri impliciți)

Rezultatul pe echipă = Σ (valoarea reală a magazinelor câștigate − prețul plătit). Fără magazine = DNQ.

    python -m sim.auction_sim --seeds 20
    python -m sim.auction_sim --seeds 20 --params best_params.json
"""
from __future__ import annotations

import argparse
import logging
import random
import statistics

import model as M
from client import ApiError, LatencyTracker
from config import Params
from sim.maps import default_map, generate_map
from state import GameState
from strategies.auction import AuctionSniper
from strategies.common import Ctx

ROUND_MS = 10_000
STEP_MS = 20
POLL_MS = 250
COOLDOWN_MS = 500
LATENCY_MS = 40
DEFAULT_MIX = {"dragon": 3, "cockson": 5, "jumper": 4, "early": 4, "naive": 3}


class Clock:
    def __init__(self):
        self.ms = 1_000_000.0

    def mono(self):
        return self.ms / 1000.0

    def wall(self):
        return self.ms / 1000.0


class Auction:
    """Starea licitației, cu regulile din AuctionService.java."""

    def __init__(self, n_teams_balance: dict[str, int], max_stores: int, clock: Clock):
        self.balance = dict(n_teams_balance)
        self.owned: dict[str, list[int]] = {t: [] for t in n_teams_balance}
        self.max_stores = max_stores
        self.clock = clock
        self.last_bid: dict[str, float] = {}
        self.round_id = 0
        self.store = None
        self.ends = 0.0
        self.bids: list[tuple[str, int, float]] = []

    def high(self) -> tuple[int, str | None]:
        if not self.bids:
            return 0, None
        b = max(self.bids, key=lambda x: (x[1], -x[2]))
        return b[1], b[0]

    def bid(self, team: str, amount: int, arrive_ms: float) -> str | None:
        """None = acceptat; altfel codul erorii."""
        if arrive_ms - self.last_bid.get(team, -1e9) < COOLDOWN_MS:
            return "BID_RATE_LIMITED"
        self.last_bid[team] = arrive_ms
        if arrive_ms >= self.ends:
            return "ROUND_EXPIRED"
        if len(self.owned[team]) >= self.max_stores:
            return "STORE_LIMIT_REACHED"
        high, leader = self.high()
        if amount <= high:
            return "BID_TOO_LOW"
        if leader == team:
            return "ALREADY_LEADING"
        if self.balance[team] < amount:
            return "INSUFFICIENT_FUNDS"
        self.bids.append((team, amount, arrive_ms))
        return None

    def close(self) -> tuple[str | None, int, str]:
        for team, amount, _ in sorted(self.bids, key=lambda x: (-x[1], x[2])):
            if len(self.owned[team]) < self.max_stores and self.balance[team] >= amount:
                self.balance[team] -= amount
                self.owned[team].append(self.store)
                return team, amount, "HIGH_BIDDER" if amount == self.high()[0] else "FALLBACK"
        return None, 0, ("NO_BIDS" if not self.bids else "NO_WINNER")


class SimBidClient:
    def __init__(self, auction: Auction, team: str):
        self.a, self.team = auction, team
        self.latency = LatencyTracker()
        for _ in range(10):
            self.latency.add(2 * LATENCY_MS)

    def bid(self, rid, amount):
        if int(rid) != self.a.round_id:
            raise ApiError(409, {"error": "closed", "code": "ROUND_CLOSED"})
        err = self.a.bid(self.team, int(amount), self.a.clock.ms + LATENCY_MS)
        if err:
            high = self.a.high()[0]
            raise ApiError(400 if err in ("BID_TOO_LOW", "INSUFFICIENT_FUNDS") else 409,
                           {"error": f"Bid must exceed current high bid of {high}", "code": err})


# ------------------------------------------------------------------ rivali scriptați
class Rival:
    def __init__(self, team: str, kind: str, rnd: random.Random, true_vals: dict[int, float]):
        self.team, self.kind, self.rnd = team, kind, rnd
        self.noise = {sid: rnd.uniform(0.8, 1.2) for sid in true_vals}
        self.tv = true_vals
        self.done_round = -1
        self.next_ms = 0.0

    def value(self, sid):
        return self.tv[sid] * self.noise[sid]

    def act(self, a: Auction, t_left: float, rounds_left: int):
        if len(a.owned[self.team]) >= a.max_stores:
            return
        v = self.value(a.store)
        high, leader = a.high()
        if leader == self.team:
            return
        now = a.clock.ms
        if self.kind == "cockson":
            if t_left > 2500 or now < self.next_ms:
                return
            desperate = not a.owned[self.team] and rounds_left <= 3
            reserve = 15_000 * a.max_stores
            budget = (a.balance[self.team] - reserve) * (0.6 if not a.owned[self.team] else 1.0)
            cap = min(v * (1.0 if desperate else 0.5), budget if not desperate else a.balance[self.team])
            amt = int(cap * 0.1) if high == 0 else high + max(100, int(high * 0.05))
            if amt <= cap:
                a.bid(self.team, amt, now + LATENCY_MS)
                self.next_ms = now + COOLDOWN_MS + 10
        elif self.kind == "jumper":
            if self.done_round == a.round_id or t_left > 420:
                return
            self.done_round = a.round_id
            cap = min(v * 0.7, a.balance[self.team] * 0.6)
            amt = int(max(high + 1, v * self.rnd.uniform(0.3, 0.6)))
            if amt <= cap:
                a.bid(self.team, amt, now + LATENCY_MS)
        elif self.kind == "early":
            if self.done_round == a.round_id or t_left > ROUND_MS * self.rnd.uniform(0.5, 1.0):
                return
            self.done_round = a.round_id
            amt = int(v * self.rnd.uniform(0.15, 0.45))
            if amt > high and amt <= a.balance[self.team] * 0.6:
                a.bid(self.team, amt, now + LATENCY_MS)
        elif self.kind == "naive":
            if a.owned[self.team] or self.done_round >= 0:
                return
            self.done_round = a.round_id
            amt = max(high + 1, int(a.balance[self.team] * 0.3))
            a.bid(self.team, amt, now + LATENCY_MS)


# ------------------------------------------------------------------ simularea
def true_values(m: dict, gp: M.GameParams, n_teams: int) -> dict[int, float]:
    """Valoarea „reală” a fiecărui magazin, cu harta completă (cine e în ce zonă)."""
    s = GameState()
    s.team_name = "_"
    zone_id = {z["name"]: i for i, z in enumerate(m["zones"], 1)}
    for z in m["zones"]:
        s.zones[z["name"]] = {"id": zone_id[z["name"]], "pop": int(z["population"])}
    zones_of: dict[str, list[str]] = {}
    for z in m["zones"]:
        for n in z["stores"]:
            zones_of.setdefault(n, []).append(z["name"])
    for i, st in enumerate(m["stores"], 1):
        x = s._store(i, st["name"])
        x["shelf"] = int(st["shelfCapacity"])
        x["zones"] = s.sort_zone_names(zones_of.get(st["name"], []))
    s.suppliers = [{"id": i, "pricePerUnit": sp["pricePerUnit"], "capacityPerTick": sp["capacityPerTick"]}
                   for i, sp in enumerate(m["suppliers"], 1)]
    s.roster = [f"t{i}" for i in range(n_teams)]
    s.auction_settings = {"maxStoresPerTeam": 2}
    p = Params()
    p.value_efficiency = 0.8
    a = AuctionSniper(Ctx(s, p, gp), None)
    return {sid: a.store_value(sid)[0] for sid in s.stores}


def make_dragon(team: str, m: dict, gp: M.GameParams, params: Params, auction: Auction, clock: Clock,
                roster: list[str], know_zones: bool) -> AuctionSniper:
    s = GameState()
    s.team_name = team
    s.wall = clock.wall
    zone_id = {z["name"]: i for i, z in enumerate(m["zones"], 1)}
    for z in m["zones"]:
        s.zones[z["name"]] = {"id": zone_id[z["name"]], "pop": int(z["population"])}
    zones_of: dict[str, list[str]] = {}
    for z in m["zones"]:
        for n in z["stores"]:
            zones_of.setdefault(n, []).append(z["name"])
    for i, st in enumerate(m["stores"], 1):
        x = s._store(i, st["name"])
        x["shelf"] = int(st["shelfCapacity"])
        if know_zones:
            x["zones"] = s.sort_zone_names(zones_of.get(st["name"], []))
    s.suppliers = [{"id": i, "name": sp["name"], "pricePerUnit": sp["pricePerUnit"],
                    "capacityPerTick": sp["capacityPerTick"], "usedCapacity": 0}
                   for i, sp in enumerate(m["suppliers"], 1)]
    s.roster = list(roster)
    s.lobby_connected = set(roster)
    s.balance = auction.balance[team]
    s.auction_settings = {"startingBalance": auction.balance[team], "roundDurationSeconds": ROUND_MS // 1000,
                          "bidCooldownMs": COOLDOWN_MS, "maxStoresPerTeam": auction.max_stores,
                          "minBid": 1, "maxBid": 1_000_000}
    s.phase = "AUCTION"
    sn = AuctionSniper(Ctx(s, params, gp), SimBidClient(auction, team))
    sn.mono = clock.mono
    sn.zones_of = zones_of
    return sn


def run_auction(seed: int = 1, params: Params | None = None, mix: dict | None = None, ticks: int = 50,
                kind: str = "contest", know_zones: bool = False, max_stores: int = 2) -> dict:
    rnd = random.Random(seed)
    m = generate_map(kind, seed) if kind != "default" else default_map()
    gp = M.GameParams(playing_ticks=ticks)
    mix = mix or DEFAULT_MIX
    teams = ["me"] + [f"{k}{i}" for k, n in mix.items() for i in range(n)]
    tv = true_values(m, gp, len(teams))
    clock = Clock()
    a = Auction({t: 100_000 for t in teams}, max_stores, clock)
    me = make_dragon("me", m, gp, params or Params(), a, clock, teams, know_zones)
    dragons = {"me": me}
    rivals = []
    for t in teams[1:]:
        k = t.rstrip("0123456789")
        if k == "dragon":
            dragons[t] = make_dragon(t, m, gp, Params(), a, clock, teams, know_zones)
        else:
            rivals.append(Rival(t, k, random.Random(rnd.random()), tv))
    order = list(tv)
    rnd.shuffle(order)
    log = logging.getLogger("auction")
    old = log.level
    log.setLevel(logging.WARNING)
    paid: dict[str, list[tuple[int, int]]] = {t: [] for t in teams}
    try:
        for idx, sid in enumerate(order, 1):
            a.round_id, a.store, a.bids = idx, sid, []
            start = clock.ms
            a.ends = start + ROUND_MS
            name = me.ctx.s.stores[sid]["name"]
            rounds_left = len(order) - idx + 1
            last_poll = -1e9
            for d in dragons.values():                     # evenimentul OPEN (cu zonele magazinului)
                st = d.ctx.s.stores[sid]
                if not st.get("zones"):
                    st["zones"] = d.ctx.s.sort_zone_names(d.zones_of.get(name, []))
            while clock.ms < a.ends:
                if clock.ms - last_poll >= POLL_MS:
                    last_poll = clock.ms
                    high, leader = a.high()
                    ev = {"roundId": idx, "storeName": name, "status": "OPEN", "currentHighBid": high,
                          "currentLeader": leader, "endsAtEpochMs": a.ends}
                    for d in dragons.values():
                        d.ctx.s.rounds[idx] = dict(ev)
                        if clock.ms - getattr(d, "_lb_ms", -1e9) >= 1000:   # clasamentul, citit la ~1 s
                            d._lb_ms = clock.ms
                            d.ctx.s.rival_cash = dict(a.balance)
                        if leader:
                            d.ctx.s.bidders_seen.add(leader)
                t_left = a.ends - clock.ms
                actors = list(rivals) + list(dragons.values())
                rnd.shuffle(actors)
                for x in actors:
                    if isinstance(x, Rival):
                        x.act(a, t_left, rounds_left)
                    else:
                        x.ctx.s.balance = a.balance[x.ctx.s.team_name]
                        x.step()
                clock.ms += STEP_MS
            winner, price, outcome = a.close()
            high, leader = a.high()
            for d in dragons.values():
                ds = d.ctx.s
                ds.rounds[idx] = {"roundId": idx, "storeName": name, "status": "CLOSED", "currentHighBid": high,
                                  "currentLeader": leader, "endsAtEpochMs": a.ends, "winOutcome": outcome}
                ds.stores[sid]["owner"] = winner
                ds.balance = a.balance[ds.team_name]
            if winner:
                paid[winner].append((sid, price))
            clock.ms += 300
    finally:
        log.setLevel(old)
    res = {}
    for t in teams:
        surplus = sum(tv[sid] - pr for sid, pr in paid[t])
        res[t] = {"stores": len(paid[t]), "paid": sum(pr for _, pr in paid[t]),
                  "value": sum(tv[sid] for sid, _ in paid[t]), "surplus": surplus}
    ranking = sorted(teams, key=lambda t: -res[t]["surplus"])
    return {"teams": res, "ranking": ranking, "me": res["me"], "rank": ranking.index("me") + 1}


# amestecuri diferite de rivali (antrenorul le alternează, ca să nu se potrivească pe un singur stil)
MIXES = [
    DEFAULT_MIX,
    {"dragon": 6, "cockson": 6, "jumper": 3, "early": 2, "naive": 2},     # rivali mai deștepți
    {"dragon": 1, "cockson": 3, "jumper": 7, "early": 5, "naive": 3},     # mulți sniperi la final
    {"dragon": 2, "cockson": 10, "jumper": 2, "early": 2, "naive": 3},    # mulți „Cockson”
]


def evaluate(params: Params, seeds: list[int], ticks: int = 50, mix: dict | None = None,
             vary_mix: bool = False) -> dict:
    out = [run_auction(sd, params, MIXES[sd % len(MIXES)] if vary_mix else mix, ticks) for sd in seeds]
    me = [o["me"] for o in out]
    dnq = sum(1 for x in me if x["stores"] == 0)
    return {"surplus": statistics.mean(x["surplus"] for x in me), "paid": statistics.mean(x["paid"] for x in me),
            "stores": statistics.mean(x["stores"] for x in me), "rank": statistics.mean(o["rank"] for o in out),
            "dnq": dnq, "runs": out}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--ticks", type=int, default=50)
    ap.add_argument("--params", default=None)
    ap.add_argument("--vary-mix", action="store_true", help="alternează amestecuri diferite de rivali")
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    r = evaluate(Params.load(a.params), list(range(1, a.seeds + 1)), a.ticks, vary_mix=a.vary_mix)
    print(f"Dragon: profit net din licitație {r['surplus']:,.0f} | plătit {r['paid']:,.0f} | "
          f"magazine {r['stores']:.2f} | loc mediu {r['rank']:.1f}/20 | DNQ {r['dnq']}")
    kinds: dict[str, list[float]] = {}
    for o in r["runs"]:
        for t, v in o["teams"].items():
            kinds.setdefault(t.rstrip("0123456789"), []).append(v["surplus"])
    for k, v in sorted(kinds.items(), key=lambda kv: -statistics.mean(kv[1])):
        print(f"  {k:8s} profit net mediu {statistics.mean(v):>10,.0f}")


if __name__ == "__main__":
    main()
