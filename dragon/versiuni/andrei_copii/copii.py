"""Copii ale celor trei boți „Andrei” văzuți pe serverul de test (Game 5 - Standard 26, export game15).

Comun tuturor (identic la Andrei 1, 2 și 3 în export):
  - preț de bază = 1,7 × cel mai ieftin furnizor (34 la furnizorul de 20), +1 la fiecare ~90 de tick-uri
    (34 -> 39 la final); pe raft gol / stoc sub cererea estimată prețul urcă temporar (raționalizare);
  - marfă: contracte de 50 de tick-uri la prețul de listă (fără primă), doar la furnizorul cel mai ieftin,
    în tranșe mici (~15/tick) semnate tick de tick -> o scară de contracte; completări scurte (5 tick-uri)
    doar când raftul e pe cale să se golească; stoc ținut la ~1 tick de vânzări.

Licitația diferă (--stil):
  1 „treptat”:   licitează pe aproape toate rundele, pornește de la 50 și urcă în pași la ~1 s, plafon după
                 rangul magazinului (top ~52%, mijloc ~28%, coadă ~9–17% din cash); a terminat cu două
                 magazine ieftine (9k + 17k);
  2 „lunetist”:  o singură ofertă pe rundă, la ~860 ms înainte de final: 78% din cash pe primul magazin bun
                 din top 30%, apoi 12% fix pe magazinele din top 50% până ia al doilea;
  3 „escaladare”: doar pe primele 2 magazine: oferte care se dublează la ~0,6 s, oferta finală la ~750 ms
                 înainte de final, plafon 83%; apoi al doilea magazin din coadă, în pași mici (<= 5%).
  4 „Stefan” (provizoriu, din ce am văzut în logul nostru): un magazin din top 4 cu o singură ofertă de 90%
                 în ultima secundă (Stefan 1 a plătit 90,2k pe #3, Stefan 2 79,2k pe #4), apoi al doilea
                 magazin ieftin (<= 8%) din primele 60%; preț ca la Andrei (rating 5 la final la amândoi).
"""
from __future__ import annotations

import dataclasses
import logging
import math

from client import ApiError
from strategies.auction import AuctionSniper
from strategies.pricing import Pricer
from strategies.supply import SupplyManager

log = logging.getLogger("andrei")


def pools(s) -> dict[int, float]:
    out = {}
    for sid, st in s.stores.items():
        p = 0.0
        for z in st.get("zones") or []:
            n = len(s.zone_members(z)) or 1
            p += float((s.zones.get(z) or {}).get("pop") or 0) / n
        out[sid] = p
    return out


# ------------------------------------------------------------------ preț
class CopyPricer(Pricer):
    markup = 1.7          # 34 / 20
    step_ticks = 90       # +1 la atâtea tick-uri

    def decide(self, sid: int):
        dec = super().decide(sid)
        if dec is None:
            return None
        s, ctx = self.ctx.s, self.ctx
        if not s.suppliers:
            return dec
        cheap = min(int(x["pricePerUnit"]) for x in s.suppliers)
        rating = float((s.stores.get(sid) or {}).get("rating") or 3.0)
        # întâi ratingul, apoi prețul: urcăm cu +1 doar când au trecut ~90 de tick-uri ȘI ratingul a urcat
        # (3,4 -> +1, 3,8 -> +2, 4,2 -> +3, 4,6 -> +4, 5,0 -> +5; la Andrei: 34 la rating 3 ... 39 la rating ~5)
        steps_time = max(0, s.tick - 2) // self.step_ticks
        steps_rating = max(0, int(round(2.5 * (rating - 3.0))))
        base = int(round(self.markup * cheap)) + min(steps_time, steps_rating)
        # cât ratingul n-a ajuns sus, nu vindem peste media zonei (sub 3: chiar sub ea), ca să urce
        zs = (s.stores.get(sid) or {}).get("zones") or []
        avgs = [ctx.spy.zone_avg[z] for z in zs if ctx.spy is not None and z in ctx.spy.zone_avg]
        if avgs and rating < 4.5:
            zavg = sum(avgs) / len(avgs)
            base = min(base, int(zavg) - (1 if rating < 3.0 else 0))
        base = max(base, int(math.ceil(1.12 * cheap)))
        if ctx.R > 0:
            base = min(base, int(ctx.R) - 1)
        demand = max(1, dec.q_ss)
        p, why = base, "andrei-bază"
        if dec.stock <= 0:
            p, why = dec.price, "andrei-raft gol"
        elif dec.stock < demand:                       # raționalizare: urcăm prețul cât lipsește marfă
            top = max(base, int(0.85 * ctx.R)) if ctx.R > 0 else base + 20
            p = int(round(base + (top - base) * (1 - dec.stock / demand)))
            why = "andrei-stoc mic"
        return dataclasses.replace(dec, price=p, reason=why)


# ------------------------------------------------------------------ marfă
class CopySupply(SupplyManager):
    chunk = 16            # cantitate tipică pe contract (mediana la Andrei 2/3: 14–16)
    max_chunk = 30
    short_ticks = 5
    stock_cover = 1.15    # intrări pe tick ≈ vânzări × atât (v2: era 1.05 -> des „stoc mic” la magazinele bune)

    def plan_store(self, sid: int, dec, budget: int) -> int:
        ctx, s = self.ctx, self.ctx.s
        N, T = s.tick, ctx.T
        if T and N > T - 3 or not s.suppliers:
            return 0
        D = min(50, ctx.cap_duration())
        if T:
            D = max(2, min(D, T + 1 - N))
        demand = max(dec.q_ss, dec.exp_sold, 1)
        incoming = 0
        for c in s.contracts.values():
            if c.get("storeId") is not None and int(c["storeId"]) == sid and c.get("status") in ("ACTIVE", "QUEUED") \
                    and int(c.get("endTick") or 0) > N + 1:
                incoming += int(c.get("quantityPerTick") or 0)
        cash = min(budget, s.balance - ctx.p.cash_buffer)
        spent = 0
        sups = sorted(s.suppliers, key=lambda x: int(x["pricePerUnit"]))
        cheapest = int(sups[0]["pricePerUnit"])
        pending: dict[int, int] = {}

        def sign(qty: int, d: int, only_cheapest: bool) -> int:
            nonlocal spent
            got = 0
            for sup in sups:
                price = int(sup["pricePerUnit"])
                if only_cheapest and price > cheapest + 3:      # Andrei: cel mai ieftin + următorul (20 și 23)
                    break
                while qty - got > 0:
                    free = self._free_capacity(sup, pending)
                    q = min(qty - got, self.max_chunk, free)
                    if q <= 0:
                        break
                    if price * q * d > cash - spent:
                        q = (cash - spent) // max(1, price * d)
                        if q <= 0:
                            return got
                    try:
                        self.c.submit_contract(sup["id"], sid, q, price, d)
                    except ApiError as e:
                        log.warning("contract respins la %s: %s", sup.get("name"), e.message)
                        if "Insufficient balance" in e.message or e.status == 429:
                            return got
                        break
                    spent += price * q * d
                    pending[int(sup["id"])] = pending.get(int(sup["id"]), 0) + q
                    got += q
                    log.info("CONTRACT mag.%d <- %s: %d/tick × %d ticks la %d", sid, sup.get("name"), q, d, price)
            return got

        need = int(math.ceil(demand * self.stock_cover)) - incoming
        # v2: fără plafonul 3 × chunk (48/tick): la un magazin cu cerere 190/tick raftul rămânea gol zeci de tick-uri
        got = sign(need, D, only_cheapest=N > 10) if need > 0 else 0
        # completare scurtă: doar golul pe tick rămas descoperit, când raftul se golește, cu cel mult jumătate din cash
        gap = demand - incoming - got
        if dec.stock < demand and gap > 0 and D > self.short_ticks:
            cash_all, cash = cash, spent + (cash - spent) // 2
            sign(gap, self.short_ticks, only_cheapest=False)
            cash = cash_all
        return spent


# ------------------------------------------------------------------ licitație
class CopySniper(AuctionSniper):
    stil = 1

    def step(self):
        s = self.ctx.s
        settings = s.auction_settings or {}
        start = int(settings.get("startingBalance") or 100_000)
        max_st = int(settings.get("maxStoresPerTeam") or 2)
        owned = [x for x, st in s.stores.items() if st.get("owner") == s.team_name]
        opens = [r for r in s.rounds.values() if r.get("status") == "OPEN"]
        leading = [r for r in opens if r.get("currentLeader") == s.team_name]
        if len(owned) + len(leading) >= max_st or not opens:
            return
        if not hasattr(self, "_pool"):
            self._pool = pools(s)
            order = sorted(self._pool, key=lambda x: -self._pool[x])
            self._pct = {x: i / max(1, len(order)) for i, x in enumerate(order)}
            self._next = {}
        now = s.server_now_ms(self.c.latency.pct(0.5, 60.0) / 2)
        spendable = s.balance - sum(int(r.get("currentHighBid") or 0) for r in leading) - 3000
        for r in opens:
            if r in leading:
                continue
            sid = s.name_to_id.get(r.get("storeName"))
            if sid is None:
                continue
            left = float(r.get("endsAtEpochMs") or 0) - now
            high = int(r.get("currentHighBid") or 0)
            rid = int(r["roundId"])
            self._left_rounds = sum(1 for st in s.stores.values() if not st.get("owner"))
            self._need = max_st - len(owned) - len(leading)
            self._rtt = self.c.latency.pct(0.9, 120.0)
            amt = self.decide(rid, self._pct.get(sid, 1.0), high, left, start, len(owned) + len(leading))
            if amt is None or amt <= high:
                continue
            amt = min(amt, spendable)
            if amt <= high:
                continue
            try:
                self.c.bid(rid, int(amt))
                r["currentHighBid"], r["currentLeader"] = int(amt), s.team_name
                log.info("BID stil %d %s: %d (high %d, mai erau %d ms)", self.stil, r.get("storeName"), amt, high, left)
            except ApiError as e:
                log.info("bid respins pe %s (%d): %s", r.get("storeName"), amt, e.code or e.message)
            return                                     # cooldown între oferte

    def decide(self, rid, pct, high, left, start, have):
        stil = self.stil
        if stil == 1:                                   # treptat, pas la ~1 s
            cap = start * (0.52 if pct < 0.1 else 0.28 if pct < 0.35 else 0.18 if pct < 0.6 else 0.09)
            # v2: nu mai luăm primele magazine slabe la 50 (turneu 6529: rating 1,5 și ~25 buc/tick). Sub median
            # licităm doar când nu mai sunt destule runde ca să ne umplem locurile.
            must = getattr(self, "_left_rounds", 99) <= getattr(self, "_need", 1) + 2
            if pct >= 0.5 and not must:
                return None
            # (fără snipe în ultima clipă: Andrei urcă treptat, pas la ~1 s, până la plafon)
            if self._next.get(rid, 1e18) < left:        # încă nu e timpul pentru pasul următor
                return None
            self._next[rid] = left - 1000
            if high == 0:
                return 50
            return int(min(cap, max(high * 1.35, high + 0.02 * start)))
        if stil == 2:                                   # o ofertă fixă, la ~860 ms înainte de final
            if not (600 <= left <= 950) or rid in self._next:
                return None
            self._next[rid] = 0
            if have == 0 and pct < 0.3:
                return int(0.78 * start)
            if pct < 0.5:
                return int(0.122 * start)
            return None
        if stil == 4:                                   # Stefan: un top 4 la 79–90k, oferta în ultima secundă
            s = self.ctx.s
            n = max(1, len(self._pool))
            top4 = sorted(self._pool, key=lambda x: -self._pool[x])[:4]
            top_gone = all((s.stores.get(x) or {}).get("owner") not in (None, s.team_name) for x in top4)
            if not (550 <= left <= 900) or rid in self._next:
                return None
            if have == 0 and not top_gone:
                if pct >= 4.5 / n:
                    return None
                self._next[rid] = 0
                return int(0.90 * start)
            self._next[rid] = 0
            if have == 0:                                # topurile s-au dus: un magazin bun din primele 40%
                return int(0.5 * start) if pct < 0.4 else None
            return int(min(0.08 * start, s.balance - 6000)) if pct < 0.6 else None
        # stil 3
        s = self.ctx.s
        top2 = sorted(self._pool, key=lambda x: -self._pool[x])[:2]
        top_gone = all((s.stores.get(x) or {}).get("owner") not in (None, s.team_name) for x in top2)
        if have == 0 and not top_gone:
            if pct >= 2.5 / max(1, len(self._pool)):     # doar primele 2 magazine
                return None
            cap = 0.83 * start
            if left <= 800:
                return int(cap)
            if self._next.get(rid, 1e18) < left:
                return None
            self._next[rid] = left - 600
            return int(min(0.66 * start, max(0.04 * start, high * 2)))
        if pct < 0.7 and not (have == 0 and top_gone):  # al doilea: din coadă, pași mici
            return None
        if self._next.get(rid, 1e18) < left:
            return None
        self._next[rid] = left - 550
        return int(min(0.05 * start, max(400, high * 1.45)))
