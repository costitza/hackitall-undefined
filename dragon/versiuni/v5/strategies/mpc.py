"""Bot 6 — „Strategul pe 5 pași” (Model Predictive Control).

Pentru fiecare preț candidat de acum, simulează următoarele H tick-uri cu formulele exacte ale
serverului (model.py): livrările programate ale contractelor noastre, stocul, împărțirea clienților
după rating, cererea elastică, ratingul nou după fiecare tick. După primul pas, prețurile viitoare
sunt alese greedy (cel mai bun preț pe un pas). Se execută doar primul preț din scenariul cu cea mai
mare valoare finală: bani încasați + stoc rămas × valoarea unei unități + valoarea ratingului câștigat.

Unde ajută față de un singur pas: stoc limitat cu o pauză de livrare în față (vinde mai scump acum,
ca să nu rămână gol mâine), finalul jocului (împarte stocul rămas optim pe ultimele tick-uri) și
compromisul rating-acum vs. bani-acum.
"""
from __future__ import annotations

import logging
from dataclasses import replace

import model as M
from strategies.common import ZoneView

log = logging.getLogger("mpc")


class MPC:
    def __init__(self, ctx, pricer):
        self.ctx = ctx
        self.pricer = pricer

    def _views_for_rating(self, views: list[ZoneView], r: float) -> list[ZoneView]:
        out = []
        dpc = self.ctx.gp.demand_per_customer
        for v in views:
            others = v.sum_rating - v.my_rating
            tot = others + r
            n = 1 if others <= 0 else 2
            pl = M.pool(M.customers(v.pop, r, tot, n), dpc)
            out.append(replace(v, pool=pl, sum_rating=tot, my_rating=r))
        return out

    def rollout(self, sid: int, views0: list[ZoneView], stock0: int, r0: float, p0: int,
                q_target: int, horizon: int) -> float:
        ctx, s, gp = self.ctx, self.ctx.s, self.ctx.gp
        N, T = s.tick, ctx.T
        shelf = int((s.market.get(sid) or {}).get("shelfCapacity") or 10 ** 6)
        floor = float(s.min_listed())
        c_repl = max(floor, ctx.replacement_cost())
        r, stock, cash = r0, stock0, 0.0
        views = views0
        for k in range(horizon):
            t = N + 1 + k
            if k > 0:
                existing = ctx.deliveries_at(sid, t, include_queued=True)
                planned = 0
                # aprovizionarea va completa până la țintă comenzile care încă pot livra la t
                if t >= N + 2 and t - 2 <= T - 2:
                    planned = max(0, q_target - existing)
                stock = min(shelf, stock + existing + planned)
                views = self._views_for_rating(views0, r)
            ticks_after = T - t
            v_unit = floor if ticks_after <= 0 else c_repl
            lam = ctx.rating_value(views, ticks_after)
            if k == 0:
                p = p0
            else:
                lo = max(1, int(-(-v_unit // 1))) if ctx.p.price_floor_cost else 1
                p, _ = self.pricer.grid(stock, views, v_unit, lam, r, lo=lo)
            frac = ctx.fraction(p)
            shop = M.shop_store(p, stock, [v.pool for v in views], frac)
            sold = shop.total_sold
            fd = M.fulfillment_delta(shop.demanded, sold, gp)
            pd = M.price_delta(p, shop.sold, [v.rival_units for v in views], [v.rival_value for v in views], gp)
            r = M.clamp_rating(r + fd + pd, gp)
            cash += p * sold
            stock -= sold
        t_end = N + horizon
        v_term = floor if t_end >= T else c_repl
        lam_end = ctx.rating_value(self._views_for_rating(views0, r), T - t_end)
        return cash + stock * v_term + lam_end * (r - r0)

    def best_first_price(self, sid: int, views: list[ZoneView], stock: int, r0: float,
                         candidates: list[int], q_target: int) -> int | None:
        ctx = self.ctx
        horizon = min(ctx.p.mpc_horizon, max(1, ctx.T - ctx.s.tick))
        hi = ctx.shield
        best_p, best_v = None, float("-inf")
        for p in sorted({min(hi, max(1, int(c))) for c in candidates}):
            v = self.rollout(sid, views, stock, r0, p, q_target, horizon)
            if v > best_v + 1e-9:
                best_p, best_v = p, v
        return best_p
