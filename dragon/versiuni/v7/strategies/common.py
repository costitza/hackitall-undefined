"""Mărimi derivate din stare, folosite de toate strategiile (o singură sursă de adevăr)."""
from __future__ import annotations

import logging
from dataclasses import dataclass

import model as M
from config import Params
from state import GameState

log = logging.getLogger("ctx")


@dataclass
class ZoneView:
    """Ce vede magazinul nostru într-o zonă la următoarele cumpărături."""
    name: str
    pop: int
    pool: int                 # cererea maximă a magazinului nostru (clienți × cerere/client)
    sum_rating: float         # suma ratingurilor magazinelor deținute din zonă (cu noi)
    my_rating: float
    rival_units: float        # unități vândute estimat de rivali
    rival_value: float        # Σ preț × unități ale rivalilor (pentru media zonei)


class Ctx:
    def __init__(self, state: GameState, params: Params, gp: M.GameParams):
        self.s = state
        self.p = params
        self.gp = gp
        self.max_dur: int | None = None        # limita reală de durată (aflată de la server)
        self.spy = None                        # setat de bot (strategies.spy.Spy)
        self.supply = None                     # v6: setat de bot (costul marginal real al mărfii)
        self.rival_target_zones: set[str] = set()   # v6: zonele țintelor luate de rivali (război de rating)

    # ------------------------------------------------------------ economie
    @property
    def T(self) -> int:
        if self.gp.playing_ticks > 0:
            return self.gp.playing_ticks
        if self.max_dur:
            return int(round(self.max_dur / max(1e-9, self.gp.max_contract_fraction)))
        return 50

    def cap_duration(self) -> int:
        """Limita serverului pentru durata unui contract."""
        if self.max_dur:
            return self.max_dur
        return M.max_contract_duration(self.T, self.gp.max_contract_fraction)

    def contract_duration(self) -> int:
        """Durata pe care o folosim: limita serverului, dar nu peste durata preferată (flexibilitate, cash)."""
        return max(2, min(self.cap_duration(), self.p.contract_ticks_pref))

    @property
    def avg_cost(self) -> float:
        return self.s.avg_listed()

    @property
    def R(self) -> float:
        return M.reservation(self.avg_cost, self.gp.elasticity_k)

    def fraction(self, price: float) -> float:
        return M.demand_fraction(price, self.avg_cost, self.gp.elasticity_k)

    @property
    def shield(self) -> int:
        return M.shield_price(self.R)

    def replacement_cost(self, tick: int | None = None) -> float:
        """Cost efectiv pe unitate livrată de la cel mai ieftin furnizor (+ supralicitare)."""
        tick = self.s.tick if tick is None else tick
        offer = self.s.min_listed() + self.p.base_premium
        cap = self.contract_duration()
        d = M.best_duration(tick, self.T, cap) or cap
        c = M.unit_cost(offer, tick, d, self.T, self.gp.cancel_penalty_pct)
        if c == float("inf"):
            c = offer * cap / max(1, cap - 1)
        return c

    def marginal_cost(self) -> float:
        """v6: cât ne costă de fapt ultima marfă cumpărată (nu doar cel mai ieftin furnizor).
        Când marfa ieftină se termină și cumpărăm mai scump, prețul optim urcă și el."""
        base = self.replacement_cost()
        mc = self.supply.marginal_cost() if self.supply is not None else None
        if mc is None:
            return base
        w = self.p.marginal_weight
        return max(base, min(self.R - 1.0, w * mc + (1 - w) * base))

    def money_per_pool_unit(self, cost: float | None = None) -> float:
        cost = self.replacement_cost() if cost is None else cost
        return M.margin_per_pool(self.R, cost)[1]

    # ------------------------------------------------------------ cerere
    def zone_views(self, sid: int, my_rating: float | None = None) -> list[ZoneView]:
        """Pool-urile magazinului nostru la următoarele cumpărături, zonă cu zonă (ordinea serverului:
        după id-ul zonei). Ratingurile din ultimul zone-stats sunt exact cele folosite de server."""
        s = self.s
        st = s.stores.get(sid) or {}
        r_me = float(st.get("rating") or 3.0) if my_rating is None else my_rating
        res = self.R
        out = []
        for zname in st.get("zones") or []:
            z = s.zones.get(zname) or {}
            pop = int(z.get("pop") or 0)
            members = [m for m in s.zone_members(zname) if s.stores[m].get("owner")]
            if sid not in members:
                members.append(sid)
            ratings = {m: (r_me if m == sid else float(s.stores[m].get("rating") or 3.0)) for m in members}
            tot = sum(ratings.values())
            pool = M.pool(M.customers(pop, r_me, tot, len(members)), self.gp.demand_per_customer)
            ru, rv = 0.0, 0.0
            spy = self.spy
            avg_guess = self.p.default_rival_price_frac * res
            solo = spy is not None and spy.is_solo(zname)
            for m in members:
                if solo or m == sid or s.stores[m].get("owner") == s.team_name:
                    continue  # magazinele noastre nu sunt „rivali” în media zonei (le tratăm separat)
                selling = True
                price = avg_guess
                if spy is not None:
                    selling, price = spy.rival_view(m, zname, avg_guess)
                if not selling:
                    continue
                rp = M.pool(M.customers(pop, ratings[m], tot, len(members)), self.gp.demand_per_customer)
                u = M.willing(rp, self.fraction(price))
                ru += u
                rv += u * price
            # magazinul nostru frate din aceeași zonă vinde și el, la prețul nostru curent
            for m in members:
                if m != sid and s.stores[m].get("owner") == s.team_name:
                    price = s.current_price.get(m, int(avg_guess))
                    rp = M.pool(M.customers(pop, ratings[m], tot, len(members)), self.gp.demand_per_customer)
                    u = M.willing(rp, self.fraction(price))
                    ru += u
                    rv += u * price
            out.append(ZoneView(zname, pop, pool, tot, r_me, ru, rv))
        return out

    def rating_value(self, views: list[ZoneView], ticks_after: int, cost: float | None = None) -> float:
        """Câți bani valorează +1 punct de rating pentru tot restul jocului.

        d(share)/d(rating) = (Σr − r)/Σr²  ->  clienți în plus pe tick  ×  profit pe unitate de pool
        × tick-uri rămase. Singur în zonă => ratingul nu schimbă nimic => 0.
        """
        if ticks_after <= 0:
            return 0.0
        # v7: orizont proporțional cu jocul rămas: la început ratingul valorează mult (~200 de tick-uri la
        # 500), spre final tot mai puțin -> botul urcă repede ratingul la început, apoi vinde la prețul optim
        horizon = max(self.p.rating_horizon_min, self.p.rating_horizon_frac * ticks_after)
        ticks_after = min(ticks_after, horizon)
        mpp = self.money_per_pool_unit(cost)
        extra = 0.0
        for v in views:
            if v.sum_rating <= 0:
                continue
            r, tot = v.my_rating, v.sum_rating
            if r >= self.gp.max_rating - 1e-6:
                if not self.p.hold_max_rating:
                    continue
                # v7: la ratingul maxim nu mai putem câștiga, dar putem pierde: evaluăm la un pas sub plafon,
                # ca botul să apere ratingul 5. Prețul poate urca până unde bonusul din cererea servită
                # (+0,004) acoperă penalizarea de preț (~8% peste media zonei), fără să scadă ratingul.
                r_eff = self.gp.max_rating - 0.05
                tot, r = tot - (r - r_eff), r_eff
            mult = self.p.rating_war_mult if (self.p.rating_war_enabled and v.name in self.rival_target_zones) else 1.0
            extra += mult * v.pop * self.gp.demand_per_customer * (tot - r) / (tot ** 2)
        return extra * mpp * ticks_after * self.p.rating_weight

    # ------------------------------------------------------------ stoc
    def deliveries_at(self, sid: int, t: int, include_queued: bool = False) -> int:
        """Câte unități livrează contractele noastre la tick-ul t (înainte de plafonul de raft)."""
        tot = 0
        for c in self.s.contracts.values():
            if int(c["storeId"]) != sid or int(c["endTick"]) < t:
                continue
            if c["status"] == "ACTIVE":
                tot += int(c["quantityPerTick"])
            elif include_queued and c["status"] == "QUEUED" and t >= self.s.tick + 2:
                # v5: un contract care a ratat deja o activare contează doar pe jumătate (poate să nu intre)
                submitted = int(c["endTick"]) - int(c["durationTicks"])
                stuck = self.s.contracts_tick >= submitted + 1
                tot += int(c["quantityPerTick"]) * (self.p.stuck_cover if stuck else 1.0)
        return int(tot)

    def stock_next(self, sid: int) -> int:
        """Stocul la cumpărăturile tick-ului următor: raft + livrările de la începutul lui."""
        m = self.s.market.get(sid)
        if not m:
            return 0
        inv, shelf = int(m["usedShelfSpace"]), int(m["shelfCapacity"])
        return inv + min(max(0, shelf - inv), self.deliveries_at(sid, self.s.tick + 1))
