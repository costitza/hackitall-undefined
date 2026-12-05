"""Bot 1 — „Dinamicul”: prețul fiecărui magazin, recalculat la fiecare tick.

Corecturi față de ideea inițială:
- Scut 0 stoc: prețul trebuie să fie >= R (cel mai mic întreg peste R), nu R − 1; altfel 1–3 clienți
  tot „vor” și primim −0.04 la rating.
- Licitație: prețul inițial e tot scutul (stocul e 0 la primul tick, cererea se calculează oricum).
- Obiectivul e PROFITUL, nu venitul: o unitate nevândută rămâne pe raft și valorează costul de
  înlocuire (în timpul jocului) sau prețul minim al furnizorilor (la final). De aici rezultă natural:
  market-clearing când stocul e mic, prețul optim (R + c)/2 când stocul e suficient,
  lichidare corectă la final (nu minCost + 1 orbește).
- Ratingul: valoarea lui în bani = clienți în plus × profit pe client × tick-uri rămase. Nu există o
  „fază de rating” fixă: când mai e mult joc, ratingul valorează mult și botul vinde puțin sub medie;
  spre final valoarea lui scade la 0 automat.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import model as M
from strategies.common import Ctx, ZoneView

log = logging.getLogger("pricing")

BIG_STOCK = 10 ** 7


@dataclass
class PriceDecision:
    price: int
    stock: int
    exp_sold: int
    leftover: int
    p_ss: int        # prețul de echilibru cu stoc suficient
    q_ss: int        # vânzări estimate pe tick la p_ss (ținta aprovizionării)
    reason: str
    p_sale: int = 0  # prețul care maximizează doar profitul (fără rating) — pentru decizia de a comanda


class Pricer:
    def __init__(self, ctx: Ctx, mpc=None):
        self.ctx = ctx
        self.mpc = mpc
        self.idle_streak: dict[int, int] = {}   # magazin -> tick-uri la rând cu marfă dar fără vânzări

    # -------------------------------------------------------------- evaluare
    def evaluate(self, p: int, stock: int, views: list[ZoneView], v_unit: float, lam: float,
                 my_rating: float) -> tuple[float, int, float]:
        """(valoare, unități vândute, Δrating) pentru prețul p la următoarele cumpărături."""
        ctx = self.ctx
        gp = ctx.gp
        frac = ctx.fraction(p)
        shop = M.shop_store(p, stock, [v.pool for v in views], frac)
        sold = shop.total_sold
        fd = M.fulfillment_delta(shop.demanded, sold, gp)
        pd = M.price_delta(p, shop.sold, [v.rival_units for v in views], [v.rival_value for v in views], gp)
        d = M.clamp_rating(my_rating + fd + pd, gp) - my_rating
        value = p * sold + v_unit * (stock - sold) + lam * d
        return value, sold, d

    def grid(self, stock: int, views: list[ZoneView], v_unit: float, lam: float, my_rating: float,
             lo: int = 1) -> tuple[int, int]:
        """Cel mai bun preț întreg din [lo, scut]. La egalitate alegem prețul mai mare."""
        hi = self.ctx.shield
        best_p, best_v, best_sold = hi, float("-inf"), 0
        for p in range(max(1, lo), hi + 1):
            v, sold, _ = self.evaluate(p, stock, views, v_unit, lam, my_rating)
            if v >= best_v - 1e-9:
                best_p, best_v, best_sold = p, v, sold
        return best_p, best_sold

    def clearing_prices(self, stock: int, views: list[ZoneView]) -> list[int]:
        """Prețul cel mai mare la care cererea dorită încă absoarbe tot stocul (și vecinul lui)."""
        if stock <= 0:
            return []
        pools = [v.pool for v in views]
        best = None
        for p in range(1, self.ctx.shield + 1):
            frac = self.ctx.fraction(p)
            if sum(M.willing(x, frac) for x in pools) >= stock:
                best = p
        return [best, best + 1] if best else []

    # -------------------------------------------------------------- decizie
    def unit_value(self, ticks_after: int) -> float:
        """Cât valorează o unitate rămasă pe raft după cumpărăturile următoare."""
        ctx = self.ctx
        floor = float(ctx.s.min_listed())
        if ticks_after <= 0:
            return floor                                   # la final: evaluată la cel mai mic preț listat
        if ctx.s.tick + 1 <= ctx.T - 2:
            return max(floor, ctx.marginal_cost())          # încă putem comanda: valorează cât înlocuirea (reală)
        # nu mai putem comanda, dar o mai putem vinde în tick-urile rămase
        return floor + 0.5 * (max(floor, ctx.replacement_cost(ctx.T - 3)) - floor)

    def decide(self, sid: int) -> PriceDecision | None:
        ctx, s = self.ctx, self.ctx.s
        if ctx.R <= 0 or sid not in s.market:
            return None
        st = s.stores.get(sid) or {}
        my_rating = float(st.get("rating") or 3.0)
        views = ctx.zone_views(sid)
        stock = ctx.stock_next(sid)
        N, T = s.tick, ctx.T
        ticks_after = T - (N + 1)
        lam = ctx.rating_value(views, ticks_after)
        v_unit = self.unit_value(ticks_after)
        liq = ctx.p.liq_ticks
        if liq > 0 and 0 < ticks_after <= liq:
            # v15 — lichidare la final: o unitate rămasă la final se socotește doar la cel mai mic preț listat,
            # deci în ultimele tick-uri valoarea ei coboară treptat spre el (vindem stocul în loc să-l păstrăm)
            floor = float(s.min_listed())
            v_unit = floor + (v_unit - floor) * (ticks_after / liq)
            lam = 0.0

        # preț de echilibru (stoc suficient) — folosit de aprovizionare
        c_repl = ctx.marginal_cost()              # v6: costul real al ultimei mărfi, nu doar al celei mai ieftine
        lo_ss = max(1, int(-(-c_repl // 1))) if ctx.p.price_floor_cost else 1
        p_ss, q_ss = self.grid(BIG_STOCK, views, c_repl, lam, my_rating, lo=lo_ss)
        p_sale, _ = self.grid(BIG_STOCK, views, c_repl, 0.0, my_rating, lo=lo_ss)

        if not views:
            return PriceDecision(ctx.shield, stock, 0, stock, p_ss, 0, "fără zone cunoscute", p_sale)
        if stock <= 0:
            return PriceDecision(ctx.shield, 0, 0, 0, p_ss, q_ss, "scut: raft gol", p_sale)

        # v4 — siguranță: magazin cu marfă care nu vinde nimic mai multe tick-uri la rând = estimările de
        # preț ale rivalilor sunt greșite (așa a stat un magazin închis 480 de tick-uri în v1). Le uităm.
        sold_last = ctx.spy.sold_last.get(sid, 1) if ctx.spy is not None else 1
        if stock > 0 and sold_last == 0 and s.current_price.get(sid, 0) >= ctx.R:
            self.idle_streak[sid] = self.idle_streak.get(sid, 0) + 1
        else:
            self.idle_streak[sid] = 0
        if self.idle_streak[sid] >= ctx.p.idle_reset_ticks and ctx.spy is not None:
            ctx.spy.reset_zones(st.get("zones") or [])
            self.idle_streak[sid] = 0
            views = ctx.zone_views(sid)
            lam = ctx.rating_value(views, ticks_after)
            log.warning("mag.%d: marfă nevândută %d tick-uri -> reset estimări preț rivali", sid,
                        ctx.p.idle_reset_ticks)

        # v4: nu vindem sub cât valorează unitatea (costul de înlocuire), oricât ar valora ratingul:
        # marfa dată aproape gratis strică și media zonei (și estimarea noastră despre rivali).
        lo = max(1, int(-(-v_unit // 1))) if ctx.p.price_floor_cost else 1
        p, sold = self.grid(stock, views, v_unit, lam, my_rating, lo=lo)
        reason = "grid"
        if self.mpc is not None and ctx.p.mpc_enabled:
            cand = [p + o for o in ctx.p.mpc_offsets] + [p] + self.clearing_prices(stock, views)
            cand = [c for c in cand if c >= lo]
            p_mpc = self.mpc.best_first_price(sid, views, stock, my_rating, cand, q_ss)
            if p_mpc is not None and p_mpc != p:
                p = p_mpc
                _, sold, _ = self.evaluate(p, stock, views, v_unit, lam, my_rating)
                reason = "mpc"
        if ticks_after <= 0:
            reason += "+final"
        return PriceDecision(p, stock, sold, stock - sold, p_ss, q_ss, reason, p_sale)
