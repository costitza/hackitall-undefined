"""Replica Python a motorului serverului (SimulationEngine + ContractService + ScoringService).

Folosită pentru: teste fără server, meciuri offline rapide (sim/offline.py) și antrenorul offline.
Ordinea pașilor dintr-un tick e identică cu serverul:
  1 tick++  2 livrări (contracte ACTIVE)  3 expiră QUEUED scadente, activează coada (ofertă desc.)
  4 expiră ACTIVE la endTick  5 cumpărături  6 rating  7 scor
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

import model as M


class SimError(Exception):
    def __init__(self, status: int, message: str, code: str | None = None):
        super().__init__(message)
        self.status, self.message, self.code = status, message, code


@dataclass
class Contract:
    id: int
    team: str
    supplier: int
    store: int
    qty: int
    offered: int
    duration: int
    submitted: int
    end: int
    status: str = "QUEUED"
    start: int | None = None


@dataclass
class World:
    gp: M.GameParams
    zones: list[dict]                       # {id, name, pop, stores:[storeId]}
    stores: dict[int, dict]                 # id -> {name, shelf, rating, owner, price, inv}
    suppliers: dict[int, dict]              # id -> {name, price, cap, used}
    teams: dict[str, dict] = field(default_factory=dict)   # name -> {balance, revenue}
    contracts: dict[int, Contract] = field(default_factory=dict)
    tick: int = 0
    phase: str = "PLAYING"
    next_cid: int = 1
    last_sales: dict[int, int] = field(default_factory=dict)

    # ------------------------------------------------------------ construcție
    @classmethod
    def from_yaml_like(cls, gp: M.GameParams, stores: list[dict], zones: list[dict], suppliers: list[dict],
                       initial_rating: float = 3.0) -> "World":
        st = {}
        name_id = {}
        for i, s in enumerate(stores, 1):
            st[i] = {"name": s["name"], "shelf": int(s["shelfCapacity"]), "rating": initial_rating,
                     "owner": None, "price": 0, "inv": 0}
            name_id[s["name"]] = i
        zs = [{"id": i, "name": z["name"], "pop": int(z["population"]),
               "stores": [name_id[n] for n in z["stores"]]} for i, z in enumerate(zones, 1)]
        sups = {i: {"name": s["name"], "price": int(s["pricePerUnit"]), "cap": int(s["capacityPerTick"]), "used": 0}
                for i, s in enumerate(suppliers, 1)}
        return cls(gp=gp, zones=zs, stores=st, suppliers=sups)

    @property
    def avg_cost(self) -> float:
        return sum(s["price"] for s in self.suppliers.values()) / len(self.suppliers)

    @property
    def min_cost(self) -> int:
        return min(s["price"] for s in self.suppliers.values())

    # ------------------------------------------------------------ acțiuni
    def set_price(self, team: str, sid: int, price: int):
        st = self.stores[sid]
        if st["owner"] != team:
            raise SimError(400, "Team does not own store")
        if not (1 <= price <= 1_000_000):
            raise SimError(400, "invalid price")
        st["price"] = int(price)

    def submit_contract(self, team: str, sup_id: int, sid: int, qty: int, offered: int, duration: int) -> int:
        if self.phase != "PLAYING":
            raise SimError(409, "wrong phase", "WRONG_PHASE")
        sup = self.suppliers[sup_id]
        if self.stores[sid]["owner"] != team:
            raise SimError(400, f"Team does not own store {sid}")
        if offered < sup["price"]:
            raise SimError(400, f"offeredPrice must be at least the supplier's listed price of {sup['price']}")
        if qty > sup["cap"] or qty <= 0:
            raise SimError(400, f"Quantity per tick must not exceed supplier capacity of {sup['cap']}")
        cap = M.max_contract_duration(self.gp.playing_ticks, self.gp.max_contract_fraction)
        if duration > cap:
            raise SimError(400, f"Contract duration must not exceed the limit of {cap} ticks")
        cost = offered * qty * duration
        if self.teams[team]["balance"] < cost:
            raise SimError(400, f"Insufficient balance: need {cost}")
        self.teams[team]["balance"] -= cost
        c = Contract(self.next_cid, team, sup_id, sid, qty, offered, duration, self.tick, self.tick + duration)
        self.contracts[c.id] = c
        self.next_cid += 1
        return c.id

    def cancel_contract(self, team: str, cid: int):
        c = self.contracts.get(cid)
        if c is None or c.team != team or c.status not in ("QUEUED", "ACTIVE"):
            raise SimError(400, "not cancellable")
        refund = M.contract_refund(c.offered, c.qty, c.duration, c.status, c.start, c.end, self.tick,
                                   self.gp.cancel_penalty_pct)
        if c.status == "ACTIVE":
            self.suppliers[c.supplier]["used"] -= c.qty
        c.status = "CANCELLED"
        self.teams[team]["balance"] += refund

    # ------------------------------------------------------------ tick
    def step(self):
        if self.phase != "PLAYING":
            return
        self.tick += 1
        t = self.tick
        active = [c for c in self.contracts.values() if c.status == "ACTIVE"]
        # 2 livrări
        for c in active:
            st = self.stores[c.store]
            give = min(c.qty, st["shelf"] - st["inv"])
            if give > 0:
                st["inv"] += give
        # 3 coada
        queued = [c for c in self.contracts.values() if c.status == "QUEUED"]
        for c in queued:
            if t >= c.end:
                c.status = "EXPIRED"
        by_sup: dict[int, list[Contract]] = {}
        for c in queued:
            if t < c.end:
                by_sup.setdefault(c.supplier, []).append(c)
        for sup_id, lst in by_sup.items():
            sup = self.suppliers[sup_id]
            for c in sorted(lst, key=lambda x: -x.offered):      # sortare stabilă, ca în Java
                if sup["cap"] - sup["used"] >= c.qty:
                    c.status, c.start = "ACTIVE", t
                    sup["used"] += c.qty
        # 4 expiră ACTIVE
        for c in active:
            if c.status == "ACTIVE" and t >= c.end:
                c.status = "EXPIRED"
                self.suppliers[c.supplier]["used"] -= c.qty
        # 5 + 6
        self._shop_and_rate()
        if t >= self.gp.playing_ticks:
            self.phase = "FINISHED"

    def _shop_and_rate(self):
        gp = self.gp
        k, avg = gp.elasticity_k, self.avg_cost
        tx: dict[int, list[list]] = {}     # store -> [[zoneId, pool, sold, willing]]
        for z in sorted(self.zones, key=lambda z: z["id"]):
            owned = [s for s in z["stores"] if self.stores[s]["owner"] is not None]
            if not owned:
                continue
            tot = sum(self.stores[s]["rating"] for s in owned)
            for s in owned:
                cust = M.customers(z["pop"], self.stores[s]["rating"], tot, len(owned))
                tx.setdefault(s, []).append([z["id"], M.pool(cust, gp.demand_per_customer), 0, 0])
        sales: list[tuple[int, int, int, int]] = []    # (zoneId, storeId, qty, price)
        book = {}
        for sid, rows in tx.items():
            rows.sort(key=lambda r: r[0])
            st = self.stores[sid]
            frac = M.demand_fraction(st["price"], avg, k)
            pools = [r[1] for r in rows]
            demand = []
            for r in rows:
                w = M.willing(r[1], frac)
                r[3] = w
                demand.append(min(w, r[1]))
            alloc = M.allocate_stock(st["inv"], demand)
            sold = 0
            for r, a in zip(rows, alloc):
                if a:
                    r[2] = a
                    sales.append((r[0], sid, a, st["price"]))
                    sold += a
            st["inv"] -= sold
            rev = st["price"] * sold
            if rev > 0:
                self.teams[st["owner"]]["revenue"] += rev
                self.teams[st["owner"]]["balance"] += rev
            demanded = sum(min(r[3], r[1]) for r in rows)
            book[sid] = (demanded, sold)
            self.last_sales[sid] = sold
        # rating
        deltas: dict[int, float] = {}
        by_zone: dict[int, list] = {}
        for zs in sales:
            by_zone.setdefault(zs[0], []).append(zs)
        for lst in by_zone.values():
            if len({x[1] for x in lst}) < 2:
                continue
            units = sum(x[2] for x in lst)
            zavg = sum(x[2] * x[3] for x in lst) / units
            if zavg == 0:
                continue
            for _, sid, q, p in lst:
                tot = book[sid][1]
                deltas[sid] = deltas.get(sid, 0.0) + (q / tot) * ((zavg - p) / zavg) * gp.rating_delta_scale
        for sid, (dem, sold) in book.items():
            st = self.stores[sid]
            st["rating"] = M.clamp_rating(st["rating"] + M.fulfillment_delta(dem, sold, gp) + deltas.get(sid, 0.0), gp)

    # ------------------------------------------------------------ scor + evenimente
    def score(self, team: str) -> int:
        inv = sum(s["inv"] for s in self.stores.values() if s["owner"] == team) * self.min_cost
        ref = sum(M.contract_refund(c.offered, c.qty, c.duration, c.status, c.start, c.end, self.tick,
                                    self.gp.cancel_penalty_pct)
                  for c in self.contracts.values() if c.team == team and c.status in ("QUEUED", "ACTIVE"))
        return self.teams[team]["balance"] + inv + ref

    def ev_tick(self) -> dict:
        lb = [{"teamName": n, "score": self.score(n), "balance": t["balance"], "totalRevenue": t["revenue"]}
              for n, t in self.teams.items()]
        lb.sort(key=lambda e: -e["score"])
        return {"tick": self.tick, "phase": self.phase, "leaderboard": lb}

    def ev_zone_stats(self) -> dict:
        return {"zones": [{"zoneId": z["id"], "zoneName": z["name"], "population": z["pop"],
                           "stores": [{"storeId": s, "storeName": self.stores[s]["name"],
                                       "rating": self.stores[s]["rating"], "ownerTeam": self.stores[s]["owner"]}
                                      for s in z["stores"]]} for z in self.zones]}

    def ev_market(self, team: str) -> dict:
        return {"stores": [{"storeId": sid, "storeName": s["name"], "rating": s["rating"],
                            "shelfCapacity": s["shelf"], "usedShelfSpace": s["inv"]}
                           for sid, s in self.stores.items() if s["owner"] == team]}

    def ev_contracts(self, team: str) -> dict:
        live = [c for c in self.contracts.values() if c.team == team and c.status in ("QUEUED", "ACTIVE")]
        return {"contracts": [{"contractId": c.id, "supplierId": c.supplier,
                               "supplierName": self.suppliers[c.supplier]["name"], "storeId": c.store,
                               "quantityPerTick": c.qty, "offeredPrice": c.offered, "durationTicks": c.duration,
                               "startTick": c.start, "endTick": c.end, "status": c.status} for c in live]}

    def suppliers_json(self) -> list[dict]:
        return [{"id": i, "name": s["name"], "productCategory": "PRODUCE", "qualityTier": "STANDARD",
                 "pricePerUnit": s["price"], "capacityPerTick": s["cap"], "usedCapacity": s["used"]}
                for i, s in self.suppliers.items()]

    def game_state_json(self) -> dict:
        return {"phase": self.phase, "tick": self.tick,
                "auctionSettings": {"maxStoresPerTeam": 2, "startingBalance": 100000},
                "teamDisplayNames": {n: None for n in self.teams},
                "stores": [{"id": sid, "name": s["name"], "rating": s["rating"], "owner": s["owner"], "pricing": None}
                           for sid, s in self.stores.items()],
                "zones": [{"id": z["id"], "name": z["name"], "population": z["pop"]} for z in self.zones]}

    def map_json(self) -> dict:
        zones_of: dict[int, list[str]] = {}
        for z in self.zones:
            for s in z["stores"]:
                zones_of.setdefault(s, []).append(z["name"])
        return {"mapId": 1, "data": {"stores": [{"name": s["name"], "shelfCapacity": s["shelf"],
                                                  "zones": zones_of.get(sid, [])} for sid, s in self.stores.items()]}}
