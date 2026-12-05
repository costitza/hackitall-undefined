"""Bot 5 — „Spionul”: deduce ce fac rivalii din schimbările publice de rating (zone-stats).

Ce se poate deduce EXACT (formulele serverului):
- Δrating = −0.04 (target × penalty) -> magazinul n-a vândut nimic deși avea cerere: raft gol.
  ATENȚIE: clienții lui NU vin la noi (împărțirea se face după rating, nu după stoc). Câștigul real:
  rivalul nu mai intră în media de preț a zonei; dacă nimeni altcineva nu vinde, ratingul nostru nu mai
  depinde de preț -> putem cere prețul optim pur, fără penalizare de rating.
- Δrating = 0 exact -> nicio cerere dorită (preț „parcat” >= R) sau magazin nedeținut: nu vinde.
- La magazinul NOSTRU știm exact vânzările și cererea dorită -> știm componenta de fulfillment ->
  restul Δ e componenta de preț -> media de preț a zonei: avg = p / (1 − Δpreț / scale).
- Pentru un rival care vinde (presupunând că onorează tot, +0.004): preț ≈ avg × (1 − (Δ − 0.004)/scale).
"""
from __future__ import annotations

import logging

import model as M

log = logging.getLogger("spy")

EPS = 1e-9


class Spy:
    def __init__(self, ctx):
        self.ctx = ctx
        self.status: dict[int, str] = {}        # storeId -> selling / empty / idle
        self.rival_price: dict[int, float] = {}  # storeId -> preț estimat
        self.zone_avg: dict[str, float] = {}     # zonă -> media de preț estimată (EMA)
        self.solo_streak: dict[str, int] = {}    # zonă -> câte tick-uri la rând fără alt vânzător
        self.sold_last: dict[int, int] = {}      # magazinele noastre: vândut în ultimul tick
        self.demanded_last: dict[int, int] = {}
        self.last_tick = -1
        self._updated: set[str] = set()
        self.revenue = 0
        self.units_sold = 0
        self.discarded = 0

    # -------------------------------------------------------------- interogări
    def rival_view(self, sid: int, zname: str, default_price: float) -> tuple[bool, float]:
        st = self.status.get(sid)
        if st in ("empty", "idle"):
            return False, default_price
        price = self.rival_price.get(sid) or self.zone_avg.get(zname) or default_price
        return True, price

    def is_solo(self, zname: str) -> bool:
        return self.solo_streak.get(zname, 0) >= self.ctx.p.solo_zone_ticks

    # -------------------------------------------------------------- actualizare
    def update(self):
        """Apelat o dată pe tick, după ce au sosit tick + zone-stats + market + contracts."""
        ctx, s, gp = self.ctx, self.ctx.s, self.ctx.gp
        t = s.tick
        if t == self.last_tick or not s.rating_prev:
            return
        self.last_tick = t
        res = ctx.R
        # 1) clasificare rivali din Δrating
        for sid, r1 in s.rating_now.items():
            r0 = s.rating_prev.get(sid)
            st = s.stores.get(sid) or {}
            if r0 is None or not st.get("owner"):
                self.status[sid] = "idle"
                continue
            if r1 <= gp.min_rating + EPS or r1 >= gp.max_rating - EPS:
                continue  # plafonat: Δ nu mai e informativ
            d = r1 - r0
            if abs(d - gp.stockout_delta) < 1e-7:
                self.status[sid] = "empty"
            elif abs(d) < EPS:
                self.status[sid] = "idle"
            else:
                self.status[sid] = "selling"

        # 2) media de preț din magazinele noastre (calcul exact al fulfillment-ului)
        self._updated: set[str] = set()
        for sid in s.my_store_ids():
            self._own_store(sid, t, res)
        # v4: o estimare pe care n-o mai putem verifica revine treptat la valoarea implicită.
        # (În v1–v3 o estimare greșită rămânea înghețată: magazinul nu mai vindea, deci nu se mai corecta.)
        lo, hi = self.bounds()
        default = min(hi, max(lo, ctx.p.default_rival_price_frac * res))
        for z in list(self.zone_avg):
            if z not in self._updated:
                self.zone_avg[z] += ctx.p.spy_decay * (default - self.zone_avg[z])

        # 3) prețurile rivalilor care vând
        for sid, stt in self.status.items():
            st = s.stores.get(sid) or {}
            if stt != "selling" or st.get("owner") == s.team_name:
                continue
            zs = st.get("zones") or []
            avgs = [self.zone_avg[z] for z in zs if z in self.zone_avg]
            if not avgs:
                continue
            avg = sum(avgs) / len(avgs)
            d = s.rating_now[sid] - s.rating_prev[sid]
            ratio = (d - gp.full_fill_delta) / gp.rating_delta_scale
            p = avg * (1.0 - ratio)
            lo, hi = self.bounds()
            if 0 < p < res * 1.2:
                p = min(hi, max(lo, p))
                old = self.rival_price.get(sid)
                self.rival_price[sid] = p if old is None else 0.5 * old + 0.5 * p

    def _own_store(self, sid: int, t: int, res: float):
        ctx, s, gp = self.ctx, self.ctx.s, self.ctx.gp
        prev, cur = s.prev_market.get(sid), s.market.get(sid)
        price = (s.price_at.get(t) or {}).get(sid)
        if not prev or not cur or price is None:
            return
        inv0, inv1, shelf = int(prev["usedShelfSpace"]), int(cur["usedShelfSpace"]), int(cur["shelfCapacity"])
        delivered = 0
        for c in s.prev_contracts.values():
            if int(c["storeId"]) == sid and c["status"] == "ACTIVE" and int(c["endTick"]) >= t:
                delivered += int(c["quantityPerTick"])
        raw = delivered
        delivered = min(delivered, max(0, shelf - inv0))
        sold = max(0, inv0 + delivered - inv1)
        self.sold_last[sid] = sold
        # v6: contabilitate (vânzări, unități vândute, marfă aruncată pentru că nu încăpea pe raft)
        self.revenue += price * sold
        self.units_sold += sold
        self.discarded += max(0, raw - delivered)
        r0, r1 = s.rating_prev.get(sid), s.rating_now.get(sid)
        if r0 is None or r1 is None:
            return
        # cererea dorită exactă la cumpărăturile trecute (ratingurile de dinainte de tick)
        demanded = 0
        frac = ctx.fraction(price)
        st = s.stores.get(sid) or {}
        for zname in st.get("zones") or []:
            z = s.zones.get(zname) or {}
            members = [m for m in s.zone_members(zname) if s.stores[m].get("owner")]
            if sid not in members:
                members.append(sid)
            tot = sum(s.rating_prev.get(m, s.stores[m].get("rating") or 3.0) for m in members)
            pl = M.pool(M.customers(int(z.get("pop") or 0), r0, tot, len(members)), gp.demand_per_customer)
            demanded += min(M.willing(pl, frac), pl)
        self.demanded_last[sid] = demanded
        if r1 <= gp.min_rating + EPS or r1 >= gp.max_rating - EPS or sold <= 0:
            return
        pd = (r1 - r0) - M.fulfillment_delta(demanded, sold, gp)
        zones = st.get("zones") or []
        if abs(pd) < 1e-7:
            for z in zones:
                self.solo_streak[z] = self.solo_streak.get(z, 0) + 1
            return
        for z in zones:
            self.solo_streak[z] = 0
        ratio = pd / gp.rating_delta_scale       # = (A − p) / A, A = media ponderată a zonei (CU noi)
        if ratio >= 0.95:
            return
        zavg = price / (1.0 - ratio)
        if not (0 < zavg < res * 1.5):
            return
        # v4: media zonei A include și vânzările NOASTRE. Prețul rivalilor se obține scoțându-ne din medie:
        # A·(q_noi + q_rivali) = p·q_noi + P_rivali·q_rivali. Dacă rivalii vând prea puțin față de noi,
        # media spune aproape doar ce am făcut noi -> nu învățăm nimic despre ei.
        q_r = sum(v.rival_units for v in ctx.zone_views(sid))
        if q_r < ctx.p.spy_min_rival_share * max(1, sold):
            return
        avg = (zavg * (sold + q_r) - price * sold) / q_r
        lo, hi = self.bounds()
        avg = min(hi, max(lo, avg))
        a = ctx.p.rival_avg_ema
        for z in zones:
            old = self.zone_avg.get(z)
            self.zone_avg[z] = avg if old is None else (1 - a) * old + a * avg
            self._updated.add(z)

    def bounds(self) -> tuple[float, float]:
        """Interval plauzibil pentru prețul unui rival: nimeni nu vinde mult timp sub costul mărfii
        și nimeni nu vinde peste prețul de rezervare R."""
        ctx = self.ctx
        return float(ctx.s.min_listed()), max(float(ctx.s.min_listed()) + 1.0, ctx.R)

    def reset_zones(self, zones: list[str]):
        """Uită estimările pentru aceste zone (folosit când un magazin s-a blocat)."""
        s = self.ctx.s
        for z in zones:
            self.zone_avg.pop(z, None)
            for m in s.zone_members(z):
                self.rival_price.pop(m, None)

    def summary(self) -> str:
        n_empty = sum(1 for v in self.status.values() if v == "empty")
        n_sell = sum(1 for v in self.status.values() if v == "selling")
        avgs = ", ".join(f"{z}:{v:.1f}" for z, v in sorted(self.zone_avg.items()))
        return f"rivali vând {n_sell}, goi {n_empty}; medii zone [{avgs}]"
