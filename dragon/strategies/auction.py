"""Bot 3 — „Sniper-ul de Licitații”: evaluarea magazinelor + licitare în ultimele milisecunde.

Corecturi și optimizări față de ideea inițială:
- Valoarea unui magazin = profitul estimat pe tot jocul (nu un scor abstract):
  clienți așteptați = Σ_zone populație / (nr. estimat de magazine deținute în zonă), × cerere/client,
  × profitul pe unitate de cerere la prețul optim (R + c)/2, × tick-urile de vânzare. Raftul contează
  doar dacă e mai mic decât vânzările (rar).
- Bugetul: plafon = min(valoare × încredere, buget magazine, cash − rezervă pentru marfă). Rezerva e
  calculată din cât costă un ciclu de contracte, nu un 60/40 fix.
- DNQ (niciun magazin) te pune sub TOATE echipele în clasamentul general, deci dacă nu avem încă un
  magazin și se termină rundele, încrederea crește peste 1 (modul disperat).
- Sniping: cooldown-ul de 500 ms e PER ECHIPĂ, deci rivalii pot răspunde oricând; serverul publică
  starea doar la ~250 ms. De aceea: o ofertă „devreme” (~1.8 s) și una finală calculată din latența
  măsurată (RTT p90 + marjă), cu sumă = max(high + pas, fracție × plafon) — nu +1, care pierde
  la orice alt sniper.
- Funcționează și în ZONE_PARALLEL: rundele deschise simultan sunt ordonate după surplus și împart
  fereastra finală în funcție de cooldown.
"""
from __future__ import annotations

import logging
import re
import time

import model as M
from client import ApiError

log = logging.getLogger("auction")


class AuctionSniper:
    def __init__(self, ctx, client):
        self.ctx = ctx
        self.c = client
        self.last_attempt = 0.0
        self.blocked_until = 0.0
        self.shots: dict[int, dict] = {}       # roundId -> {"early": bool, "final": int}
        self.values: dict[int, float] = {}
        self.logged_values = False

    # -------------------------------------------------------------- evaluare
    def store_value(self, sid: int) -> tuple[float, float]:
        """(valoarea pe tot jocul, capitalul de lucru pe un ciclu de contracte)."""
        ctx, s, gp, p = self.ctx, self.ctx.s, self.ctx.gp, self.ctx.p
        st = s.stores.get(sid) or {}
        res = ctx.R
        if res <= 0:
            return 0.0, 0.0
        n_stores = max(1, len(s.stores))
        settings = s.auction_settings or {}
        max_stores = int(settings.get("maxStoresPerTeam") or 2)
        teams = max(1, len(s.roster) or 20)
        own_prob = min(1.0, teams * max_stores * p.own_fill / n_stores)
        known = sum(1 for x in s.stores.values() if x.get("zones"))
        n_zones = max(1, len(s.zones))
        zones_per_store = (sum(len(x.get("zones") or []) for x in s.stores.values()) / known) if known else 1.2
        members_avg = max(1.0, zones_per_store * n_stores / n_zones)
        zones = st.get("zones") or []
        pool = 0.0
        if zones:
            for z in zones:
                pop = (s.zones.get(z) or {}).get("pop", 0)
                members = len(s.zone_members(z)) if known >= n_stores * 0.9 else members_avg
                expected_owned = 1.0 + max(0.0, members - 1) * own_prob
                pool += pop * gp.demand_per_customer / expected_owned
        else:
            avg_pop = sum(z.get("pop", 0) for z in s.zones.values()) / n_zones
            pool = avg_pop * gp.demand_per_customer / (1.0 + (members_avg - 1) * own_prob)
        cap = ctx.cap_duration()
        offer = s.min_listed() + p.base_premium
        cost = offer * cap / max(1, cap - 1)
        p_opt, mpp = M.margin_per_pool(res, cost)
        sales = pool * (1.0 - p_opt / res)
        shelf = int(st.get("shelf") or 0)
        profit_tick = mpp * pool
        if shelf and sales > shelf:                 # raftul limitează vânzările
            profit_tick *= shelf / sales
            sales = shelf
        ticks = max(0, ctx.T - 2)
        value = profit_tick * ticks * p.value_efficiency
        working = sales * offer * cap
        return value, working

    def log_values(self):
        if self.logged_values or not self.ctx.s.stores or self.ctx.R <= 0:
            return
        self.logged_values = True
        vals = sorted(((self.store_value(sid)[0], s["name"]) for sid, s in self.ctx.s.stores.items()), reverse=True)
        log.info("Valoare estimată magazine (T=%d): %s", self.ctx.T,
                 ", ".join(f"{n} {v:,.0f}" for v, n in vals[:8]))

    def scarcity(self, max_stores: int, my_slots: int, rounds_left: int) -> float:
        """0 = magazine din belșug (licităm puțin), 1 = mai multă cerere decât magazine (licităm agresiv)."""
        s, p = self.ctx.s, self.ctx.p
        teams = [n for n in s.roster if n != s.team_name]
        if s.lobby_connected:
            active = [n for n in teams if n in s.lobby_connected]
            teams = active or teams
        owned: dict[str, int] = {}
        for st in s.stores.values():
            if st.get("owner"):
                owned[st["owner"]] = owned.get(st["owner"], 0) + 1
        rival_slots = sum(max(0, max_stores - owned.get(n, 0)) for n in teams) if teams else 40
        rho = (rival_slots + my_slots) / max(1, rounds_left)
        lo, hi = p.scarcity_lo, max(p.scarcity_lo + 1e-6, p.scarcity_hi)
        return min(1.0, max(0.0, (rho - lo) / (hi - lo)))

    # -------------------------------------------------------------- pas de licitație
    def step(self):
        ctx, s, p = self.ctx, self.ctx.s, self.ctx.p
        now = time.monotonic()
        settings = s.auction_settings or {}
        cooldown = (int(settings.get("bidCooldownMs") or 500) + 15) / 1000.0
        if now < self.blocked_until or now - self.last_attempt < cooldown:
            return
        max_stores = int(settings.get("maxStoresPerTeam") or 2)
        min_bid = int(settings.get("minBid") or 1)
        max_bid = int(settings.get("maxBid") or 1_000_000)
        start_cash = int(settings.get("startingBalance") or s.balance or 100_000)
        dur_ms = 1000 * int(settings.get("roundDurationSeconds") or 10)

        owned = [sid for sid, st in s.stores.items() if st.get("owner") == s.team_name]
        open_rounds = [r for r in s.rounds.values() if r.get("status") == "OPEN"]
        leading = [r for r in open_rounds if r.get("currentLeader") == s.team_name]
        committed = len(owned) + len(leading)
        slots = max_stores - committed
        if slots <= 0 or not open_rounds:
            return
        leading_total = sum(int(r.get("currentHighBid") or 0) for r in leading)
        spent = max(0, start_cash - s.balance)
        store_budget = p.max_store_spend_frac * start_cash - spent - leading_total

        # rezerva pentru marfă: un ciclu de contracte × reserve_ticks pentru fiecare magazin pe care îl vom avea
        values = {}
        for sid in s.stores:
            values[sid] = self.store_value(sid)
        works = sorted((w for _, w in values.values()), reverse=True)
        typical_work = works[len(works) // 3] if works else 10_000
        reserve = p.reserve_ticks * typical_work * max_stores
        cash_avail = s.balance - leading_total - reserve

        closed_names = {r.get("storeName") for r in s.rounds.values() if r.get("status") == "CLOSED"}
        remaining = [sid for sid, st in s.stores.items() if st["name"] not in closed_names and not st.get("owner")]
        remaining_vals = sorted((values[sid][0] for sid in remaining), reverse=True)
        n_rounds_left = len(remaining)
        desperate = (len(owned) + len(leading)) == 0 and n_rounds_left <= max(p.desperate_rounds, slots)

        # cât de disputate sunt magazinele: sloturi libere ale rivalilor activi vs. runde rămase.
        # Puține echipe / multe magazine => ultima ofertă mică (oricum vor rămâne magazine ieftine).
        scarcity = self.scarcity(max_stores, slots, n_rounds_left)
        final_frac = p.cheap_final_frac + (p.snipe_final_frac - p.cheap_final_frac) * scarcity
        if desperate:
            final_frac = max(final_frac, p.snipe_final_frac)

        rtt90 = self.c.latency.pct(0.9, 120.0)
        rtt50 = self.c.latency.pct(0.5, 80.0)
        server_now = s.server_now_ms(rtt50 / 2.0)
        final_window = p.snipe_final_ms + rtt90 + p.snipe_safety_ms
        early_window = min(p.snipe_early_ms, max(final_window + 600, dur_ms * 0.6))

        cands = []
        for r in open_rounds:
            if r.get("currentLeader") == s.team_name:
                continue
            sid = s.name_to_id.get(r.get("storeName"))
            if sid is None:
                continue
            value = values[sid][0]
            # belșug de magazine: fii selectiv, ia doar dintre cele mai bune rămase (vin și altele ieftine)
            if not desperate and scarcity < 0.5 and remaining_vals:
                k = max(slots, int(len(remaining_vals) * p.cheap_selectivity)) - 1
                if value < remaining_vals[min(k, len(remaining_vals) - 1)] - 1e-6:
                    continue
            top_cut =remaining_vals[max(0, int(len(remaining_vals) * p.top_quantile) - 1)] if remaining_vals else 0
            conf = p.bid_conf_top if value >= top_cut else p.bid_conf
            budget = store_budget if slots == 1 else store_budget * 0.6
            avail = cash_avail
            if desperate:
                conf = max(conf, p.desperate_conf)
                budget = max(budget, 0.85 * s.balance - leading_total)
                avail = max(avail, 0.85 * s.balance - leading_total)
            cap = int(min(value * conf, budget, avail, max_bid, s.balance - leading_total))
            high = int(r.get("currentHighBid") or 0)
            if cap < max(min_bid, high + 1):
                continue
            left = int(r["endsAtEpochMs"]) - server_now
            cands.append((value - high, r, cap, high, left, sid))
        if not cands:
            return
        cands.sort(key=lambda x: -x[0])
        for idx, (_, r, cap, high, left, sid) in enumerate(cands[:slots]):
            rid = int(r["roundId"])
            sh = self.shots.setdefault(rid, {"early": False, "final": 0})
            if left < rtt90 / 2.0 + 25:
                continue                                    # nu mai ajunge la timp
            step = max(p.bid_step_min, int(high * p.bid_step_frac))
            stagger = idx * cooldown * 1000.0               # ZONE_PARALLEL: o ofertă la 500 ms
            if left <= final_window + stagger and sh["final"] < 3:
                amount = min(cap, max(high + step, int(final_frac * cap)))
                kind = "final"
            elif p.early_shot and not sh["early"] and left <= early_window + stagger:
                amount = min(cap, max(min_bid, int(p.open_frac * cap)) if high == 0 else high + step)
                kind = "early"
            else:
                continue
            amount = max(amount, high + 1, min_bid)
            if amount > cap:
                continue
            if self._bid(r, amount, cap, kind, left):
                if kind == "final":
                    sh["final"] += 1
                else:
                    sh["early"] = True
            return                                          # o singură încercare per cooldown

    def _bid(self, r: dict, amount: int, cap: int, kind: str, left: float) -> bool:
        self.last_attempt = time.monotonic()
        try:
            self.c.bid(r["roundId"], amount)
            log.info("BID %-6s %s: %d (plafon %d, high %s, mai erau ~%.0f ms)", kind, r.get("storeName"),
                     amount, cap, r.get("currentHighBid"), left)
            r["currentLeader"] = self.ctx.s.team_name
            r["currentHighBid"] = amount
            return True
        except ApiError as e:
            if e.status == 429:
                self.blocked_until = time.monotonic() + (e.retry_after_ms or 500) / 1000.0
            m = re.search(r"current high bid of (\d+)", e.message)
            if m:
                r["currentHighBid"] = max(int(r.get("currentHighBid") or 0), int(m.group(1)))
                if r.get("currentLeader") in (None, self.ctx.s.team_name):
                    r["currentLeader"] = "?"
            if e.code in ("ROUND_EXPIRED", "ROUND_CLOSED", "NO_OPEN_ROUND"):
                r["status"] = "CLOSED_LOCAL"
            log.info("bid %s respins pe %s (%d): %s", kind, r.get("storeName"), amount, e.code or e.message)
            return kind == "early"
