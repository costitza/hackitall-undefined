"""Copia botului „Diana” (locurile 1 și 3 în export game20, 20261206-030035-game20-practice-base).

Ce am văzut în export:
  licitație: O SINGURĂ ofertă pe rundă, la ~400–1300 ms înainte de final. Oferte mici (~450–3.600, <= 4% din
             cash) pe magazine ieftine până ia unul; o singură ofertă mare de 70–85k (0,70–0,85 × cash) pe un
             magazin din top (Diana 3 a luat mag. 307 cu 70.598 la 366 ms). Rezultat: unul ieftin + unul de top.
  preț:      t < 50 sus, limitat de stoc (40–56; ratingul cade la ~2,5–2,8);
             t 50–200: podea 26 = 1,44 × cel mai ieftin furnizor (18);
             t >= 200: rampă liniară, +1 la ~23 tick-uri, până la 39 (≈ 2,17 × cel mai ieftin) la final.
  marfă:     contracte de 50 de tick-uri la prețul de listă al celui mai ieftin furnizor, cantitate mediană
             ~14 pe contract, plus completări scurte de 3–5 tick-uri. (Diana anula foarte mult — 492 din 575 —
             cu penalizare 20%; noi NU copiem anulările.) Rata de umplere 1,00.
"""
from __future__ import annotations

import dataclasses
import logging

from client import ApiError
from copii import CopySupply, pools
from strategies.auction import AuctionSniper
from strategies.pricing import Pricer

log = logging.getLogger("diana")


# ------------------------------------------------------------------ preț
class DianaPricer(Pricer):
    early_ticks = 50      # până aici: prețul de bază (sus, limitat de stoc)
    flat_until = 200      # 50..200: podeaua
    floor_mult = 1.44     # 26 / 18
    end_mult = 2.17       # 39 / 18

    def target(self, tick: int, T: int, cheap: int) -> int:
        if tick < self.flat_until or not T or T <= self.flat_until:
            return int(round(self.floor_mult * cheap))
        f = min(1.0, (tick - self.flat_until) / max(1, T - self.flat_until))
        return int(round(cheap * (self.floor_mult + (self.end_mult - self.floor_mult) * f)))

    def decide(self, sid: int):
        dec = super().decide(sid)
        if dec is None:
            return None
        s, ctx = self.ctx.s, self.ctx
        if not s.suppliers:
            return dec
        cheap = min(int(x["pricePerUnit"]) for x in s.suppliers)
        if s.tick < self.early_ticks:                  # începutul: prețul de bază (sus, stoc limitat)
            return dataclasses.replace(dec, reason="diana-început " + dec.reason)
        base = self.target(s.tick, ctx.T, cheap)
        base = max(base, cheap + 2)
        if ctx.R > 0:
            base = min(base, int(ctx.R) - 1)
        demand = max(1, dec.q_ss)
        p, why = base, "diana-rampă"
        if dec.stock <= 0:
            p, why = dec.price, "diana-raft gol"
        elif dec.stock < demand:                       # raționalizare cât lipsește marfă
            top = max(base, int(0.85 * ctx.R)) if ctx.R > 0 else base + 20
            p = int(round(base + (top - base) * (1 - dec.stock / demand)))
            why = "diana-stoc mic"
        return dataclasses.replace(dec, price=p, reason=why)


# ------------------------------------------------------------------ marfă
class DianaSupply(CopySupply):
    chunk = 14
    max_chunk = 30
    short_ticks = 3       # completări scurte de 3 tick-uri (la Diana 3–5)
    stock_cover = 1.10


# ------------------------------------------------------------------ licitație
class DianaSniper(AuctionSniper):
    win_hi_ms = 1100      # fereastra ofertei unice: [win_lo, win_hi + rtt] ms înainte de final
    win_lo_ms = 380
    big_lo, big_hi = 0.76, 0.85   # oferta mare pe magazinul de top (× cash de start)
    small_cap = 0.04              # plafonul ofertelor mici
    top_pct = 0.15                # „top” = primele 15% după populația zonelor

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
            self._done = set()
        rtt = self.c.latency.pct(0.9, 120.0)
        now = s.server_now_ms(self.c.latency.pct(0.5, 60.0) / 2)
        spendable = s.balance - sum(int(r.get("currentHighBid") or 0) for r in leading) - 3000
        mine = owned + [s.name_to_id.get(r.get("storeName")) for r in leading]
        have_top = any(self._pct.get(x, 1.0) < self.top_pct for x in mine if x is not None)
        have_cheap = any(self._pct.get(x, 1.0) >= self.top_pct for x in mine if x is not None)
        left_rounds = sum(1 for st in s.stores.values() if not st.get("owner"))
        need = max_st - len(owned) - len(leading)
        top_left = sum(1 for x, st in s.stores.items() if not st.get("owner") and self._pct.get(x, 1.0) < self.top_pct)
        for r in opens:
            if r in leading:
                continue
            rid = int(r["roundId"])
            if rid in self._done:
                continue
            sid = s.name_to_id.get(r.get("storeName"))
            if sid is None:
                continue
            left = float(r.get("endsAtEpochMs") or 0) - now
            if not (self.win_lo_ms <= left <= self.win_hi_ms + rtt):
                continue
            high = int(r.get("currentHighBid") or 0)
            amt = self.decide(self._pct.get(sid, 1.0), high, start, have_top, have_cheap,
                              left_rounds, need, top_left)
            self._done.add(rid)                        # o singură ofertă pe rundă
            if amt is None or amt <= high:
                continue
            amt = min(amt, spendable)
            if amt <= high:
                continue
            try:
                self.c.bid(rid, int(amt))
                r["currentHighBid"], r["currentLeader"] = int(amt), s.team_name
                log.info("BID diana %s: %d (high %d, mai erau %d ms)", r.get("storeName"), amt, high, left)
            except ApiError as e:
                log.info("bid respins pe %s (%d): %s", r.get("storeName"), amt, e.code or e.message)
            return

    def decide(self, pct, high, start, have_top, have_cheap, left_rounds, need, top_left):
        must = left_rounds <= need + 1                 # nu mai sunt runde: luăm ce prindem
        if pct < self.top_pct:
            if have_top:
                return None
            # oferta mare: între 0,76 și 0,85 × cash, peste oferta curentă
            amt = max(int(self.big_lo * start), high + int(0.01 * start))
            return amt if amt <= int(self.big_hi * start) else None
        if not have_top and top_left == 0 and pct < 0.45:
            # topurile s-au dus fără noi: un magazin bun din primele ~45%
            amt = max(int(0.45 * start), high + int(0.01 * start))
            return amt if amt <= int(0.6 * start) else None
        if have_cheap and not must:
            return None
        cap = self.small_cap * start * (2.5 if must else 1.0)
        amt = max(450, int(high * 1.3) + 50)
        return amt if amt <= cap else None
