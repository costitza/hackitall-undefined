"""Bot 3 — „Sniper-ul de Licitații”: evaluarea magazinelor + regula de oprire optimă + sniping.

1. Valoarea unui magazin = profitul estimat pe tot jocul:
   Σ_zone populație / (nr. estimat de magazine deținute în zonă) × cerere/client × profit pe unitate de
   cerere la prețul optim (R + c)/2 × tick-urile de vânzare × eficiență. Zonele unui magazin le aflăm din
   evenimentul rundei lui; pentru magazinele încă nelicitate presupunem că se împart egal între zone.
2. Prețul pieței se învață din rundele închise (la cât s-a vândut fiecare magazin, raportat la valoarea
   lui; rundele recente contează mai mult). Înainte de prima rundă: o estimare a priori.
3. Oprire optimă: plătim pe magazinul curent cel mult  valoare − profitul pe care l-am obține așteptând
   (al ceil(locuri / p_win)-lea cel mai bun profit dintre magazinele rămase). Pe măsură ce rundele se
   termină, opțiunea de a aștepta valorează tot mai puțin, deci botul devine singur mai agresiv.
4. Oferta = prețul de piață estimat × (1 + overbid), plafonată ca mai sus și de buget / rezerva de cash
   pentru marfă. O ofertă „devreme” și una finală trimisă în ultimele ~160 ms + latența măsurată.
5. Anti-DNQ: fără niciun magazin în ultimele runde licităm cât e nevoie (DNQ = sub toate echipele).

Parametrii impliciți (config.py) sunt găsiți pe simulatorul de licitație (sim/auction_sim.py) în formatul
de concurs — 40 de magazine, 20 de echipe, maxim 2 pe echipă — și verificați pe simulări nevăzute.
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
        self.mono = time.monotonic          # ceasul (înlocuit în simulatorul de licitație)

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
        zones_per_store = (sum(len(x.get("zones") or []) for x in s.stores.values()) / known) if known else 1.25
        unknown = n_stores - known
        # magazinele cu zone încă necunoscute (rundele lor n-au venit) se împart în medie egal între zone
        extra_per_zone = unknown * zones_per_store / n_zones
        members_avg = max(1.0, zones_per_store * n_stores / n_zones)
        zones = st.get("zones") or []
        pool = 0.0
        if zones:
            for z in zones:
                pop = (s.zones.get(z) or {}).get("pop", 0)
                members = max(1.0, len(s.zone_members(z)) + extra_per_zone)
                expected_owned = 1.0 + max(0.0, members - 1) * own_prob
                pool += pop * gp.demand_per_customer / expected_owned
        else:
            avg_pop = sum(z.get("pop", 0) for z in s.zones.values()) / n_zones
            pool = zones_per_store * avg_pop * gp.demand_per_customer / (1.0 + (members_avg - 1) * own_prob)
        cap = ctx.contract_duration()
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
        working = sales * offer * min(cap, p.reserve_contract_ticks)
        return value, working

    def log_values(self):
        if self.logged_values or not self.ctx.s.stores or self.ctx.R <= 0:
            return
        self.logged_values = True
        vals = sorted(((self.store_value(sid)[0], s["name"]) for sid, s in self.ctx.s.stores.items()), reverse=True)
        log.info("Valoare estimată magazine (T=%d): %s", self.ctx.T,
                 ", ".join(f"{n} {v:,.0f}" for v, n in vals[:8]))

    def market_summary(self) -> dict:
        """Ce am învățat despre piață în licitația asta (salvat pentru runda următoare)."""
        s, p = self.ctx.s, self.ctx.p
        values = self.cached_values()
        ratios = []
        for r in s.rounds.values():
            if r.get("status") != "CLOSED":
                continue
            sid = s.name_to_id.get(r.get("storeName"))
            v = self.effective(values.get(sid, (0, 0))[0]) if sid is not None else 0
            if v > 0:
                ratios.append(0.0 if r.get("winOutcome") == "NO_BIDS" else min(2.0, int(r.get("currentHighBid") or 0) / v))
        ratios.sort()
        return {"price_ratio": ratios[len(ratios) // 2] if ratios else None, "rounds": len(ratios)}

    def cached_values(self) -> dict:
        """Valorile se schimbă doar când aflăm zone noi sau se închide o rundă: le calculăm o dată atunci."""
        s = self.ctx.s
        key = (sum(1 for x in s.stores.values() if x.get("zones")),
               sum(1 for x in s.stores.values() if x.get("owner")), len(s.rounds), self.ctx.T,
               getattr(s, "zone_ids_known", False))
        if getattr(self, "_vkey", None) != key:
            self._vkey = key
            self._vals = {sid: self.store_value(sid) for sid in s.stores}
        return self._vals

    def rival_ceiling(self, max_stores: int) -> int | None:
        """Cel mai mare cash dintre rivalii care mai pot cumpăra un magazin (au loc liber).

        Serverul refuză o ofertă peste soldul echipei, deci nimeni nu poate trece de acest prag:
        o ofertă de (prag + 1) câștigă sigur. Soldurile vin din clasamentul public (GET /leaderboard).
        None = nu știm (încă n-am citit clasamentul).
        """
        s = self.ctx.s
        if not s.rival_cash:
            return None
        owned: dict[str, int] = {}
        for st in s.stores.values():
            if st.get("owner"):
                owned[st["owner"]] = owned.get(st["owner"], 0) + 1
        roster = set(s.roster) if s.roster else set(s.rival_cash)
        best = 0
        for team, cash in s.rival_cash.items():
            if team == s.team_name or team not in roster:
                continue
            if s.lobby_connected and team not in s.lobby_connected and team not in s.bidders_seen:
                continue                                  # absent din lobby și nevăzut licitând
            if owned.get(team, 0) >= max_stores:
                continue
            best = max(best, int(cash))
        return best

    def effective(self, v: float) -> float:
        """Valoarea plafonată la cât poate plăti realist o echipă pentru un magazin.

        Într-un joc lung (ex. 500 de tick-uri) un magazin poate valora de câteva ori cash-ul de start;
        prețurile se decid atunci după bani, nu după valoare. Raportăm prețul pieței la această valoare.
        """
        s, p = self.ctx.s, self.ctx.p
        start = int((s.auction_settings or {}).get("startingBalance") or 100_000)
        return min(v, start * p.max_store_spend_frac)

    # -------------------------------------------------------------- piața: cât se plătește de fapt
    def price_ratio(self, values: dict) -> float:
        """Raportul preț/valoare din licitația CURENTĂ, învățat din rundele închise.

        Fiecare rundă închisă spune la cât s-a vândut un magazin (sau că n-a licitat nimeni = gratis).
        Rundele recente cântăresc mai mult: spre final echipele se umplu și prețurile scad.
        Pornește de la o estimare a priori (price_ratio_prior) cu greutatea a 2 observații.
        """
        s, p = self.ctx.s, self.ctx.p
        closed = sorted((r for r in s.rounds.values() if r.get("status") == "CLOSED"),
                        key=lambda r: int(r["roundId"]))[-p.ratio_memory:]
        num, den = 2.0 * p.price_ratio_prior, 2.0
        w = 1.0
        for r in reversed(closed):
            sid = s.name_to_id.get(r.get("storeName"))
            v = self.effective(values.get(sid, (0, 0))[0]) if sid is not None else 0
            if v <= 0:
                continue
            outcome = r.get("winOutcome")
            if outcome == "NO_BIDS":
                ratio = 0.0
            elif outcome in ("HIGH_BIDDER", "FALLBACK") or int(r.get("currentHighBid") or 0) > 0:
                ratio = min(2.0, int(r.get("currentHighBid") or 0) / v)
            else:
                continue
            num += w * ratio
            den += w
            w *= p.ratio_decay
        return num / den

    def round_cap(self, sid: int, values: dict, future: list[int], slots: int, r_hat: float) -> tuple[float, float]:
        """(plafon, prețul de piață estimat) pentru magazinul curent — regula de oprire optimă.

        Profitul net al unui magazin = valoare − preț de piață. Dacă sărim runda, vom mai avea `slots`
        locuri de umplut din magazinele rămase, câștigând doar o parte din rundele încercate (p_win).
        Ne așteptăm deci să ajungem cam la al ceil(slots / p_win)-lea cel mai bun profit rămas.
        Merită să plătim pentru magazinul curent cel mult: valoare − acel profit „de rezervă”.
        """
        p = self.ctx.p
        v_true = values[sid][0]
        v = self.effective(v_true)
        expected_price = r_hat * v
        # profitul net al unui magazin = valoarea lui reală − prețul plătit (prețul ~ valoarea efectivă)
        surpluses = sorted((values[k][0] - r_hat * self.effective(values[k][0]) for k in future), reverse=True)
        need = max(1, int(-(-slots // max(0.05, p.p_win))))       # ceil(slots / p_win)
        reserve_surplus = surpluses[need - 1] if len(surpluses) >= need else 0.0
        cap = min(v * p.max_value_frac, v_true - reserve_surplus)
        return cap, expected_price

    # -------------------------------------------------------------- pas de licitație
    def step(self):
        ctx, s, p = self.ctx, self.ctx.s, self.ctx.p
        now = self.mono()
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

        values = self.cached_values()
        works = sorted((w for _, w in values.values()), reverse=True)
        typical_work = works[len(works) // 3] if works else 10_000
        reserve = p.reserve_ticks * typical_work * max_stores
        cash_avail = s.balance - leading_total - reserve

        closed_names = {r.get("storeName") for r in s.rounds.values() if r.get("status") in ("CLOSED", "CLOSED_LOCAL")}
        open_names = {r.get("storeName") for r in open_rounds}
        remaining = [sid for sid, st in s.stores.items() if st["name"] not in closed_names and not st.get("owner")]
        n_rounds_left = len(remaining)
        desperate = committed == 0 and n_rounds_left <= max(p.desperate_rounds, slots)
        # mod „umplere”: mai avem locuri libere și puține runde -> nu mai așteptăm magazine mai bune
        fill = not desperate and n_rounds_left <= slots + p.fill_rounds
        r_hat = self.price_ratio(values)
        ceiling = self.rival_ceiling(max_stores)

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
            future = [k for k in remaining if s.stores[k]["name"] not in open_names]
            cap_stop, expected = self.round_cap(sid, values, future, slots, r_hat)
            budget = store_budget if slots == 1 else store_budget * 0.6
            avail = cash_avail
            if fill:
                cap_stop = max(cap_stop, self.effective(value) * p.max_value_frac)
            if desperate:
                cap_stop = max(cap_stop, self.effective(value) * p.desperate_conf)
                budget = max(budget, 0.85 * s.balance - leading_total)
                avail = max(avail, 0.85 * s.balance - leading_total)
            cap = int(min(cap_stop, budget, avail, max_bid, s.balance - leading_total))
            high = int(r.get("currentHighBid") or 0)
            if cap < max(min_bid, high + 1):
                continue
            left = int(r["endsAtEpochMs"]) - server_now
            cands.append((value - max(high, expected), r, cap, high, left, sid, expected))
        if not cands:
            return
        cands.sort(key=lambda x: -x[0])
        for idx, (_, r, cap, high, left, sid, expected) in enumerate(cands[:slots]):
            rid = int(r["roundId"])
            sh = self.shots.setdefault(rid, {"early": False, "final": 0})
            if left < rtt90 / 2.0 + 25:
                continue                                    # nu mai ajunge la timp
            step = max(p.bid_step_min, int(high * p.bid_step_frac))
            stagger = idx * cooldown * 1000.0               # ZONE_PARALLEL: o ofertă la 500 ms
            target = expected * (1.0 + p.overbid)           # prețul de piață + o marjă
            if desperate:
                target = max(target, p.desperate_target_frac * cap)
            elif fill:
                target = max(target, p.fill_target_frac * cap)
            if left <= final_window + stagger and sh["final"] < 3:
                amount = min(cap, max(high + step, int(target)))
                if ceiling is not None:
                    # nu plătim mai mult decât e nevoie ca să-l depășim pe cel mai bogat rival care mai poate cumpăra
                    amount = min(amount, ceiling + 1)
                    if (desperate or fill) and ceiling + 1 <= cap:
                        amount = max(amount, ceiling + 1)    # câștig garantat
                kind = "final"
            elif p.early_shot and not sh["early"] and left <= early_window + stagger:
                amount = min(cap, max(min_bid, high + step, int(p.open_frac * target)))
                if ceiling is not None:
                    amount = min(amount, ceiling + 1)
                kind = "early"
            else:
                continue
            amount = max(amount, high + 1, min_bid)
            if amount > cap:
                continue
            if self._bid(r, amount, cap, kind, left, r_hat):
                if kind == "final":
                    sh["final"] += 1
                else:
                    sh["early"] = True
            return                                          # o singură încercare per cooldown

    def _bid(self, r: dict, amount: int, cap: int, kind: str, left: float, r_hat: float = 0.0) -> bool:
        self.last_attempt = self.mono()
        try:
            self.c.bid(r["roundId"], amount)
            log.info("BID %-6s %s: %d (plafon %d, high %s, piața ~%.0f%% din valoare, mai erau ~%.0f ms)",
                     kind, r.get("storeName"), amount, cap, r.get("currentHighBid"), 100 * r_hat, left)
            r["currentLeader"] = self.ctx.s.team_name
            r["currentHighBid"] = amount
            return True
        except ApiError as e:
            if e.status == 429:
                self.blocked_until = self.mono() + (e.retry_after_ms or 500) / 1000.0
            m = re.search(r"current high bid of (\d+)", e.message)
            if m:
                r["currentHighBid"] = max(int(r.get("currentHighBid") or 0), int(m.group(1)))
                if r.get("currentLeader") in (None, self.ctx.s.team_name):
                    r["currentLeader"] = "?"
            if e.code in ("ROUND_EXPIRED", "ROUND_CLOSED", "NO_OPEN_ROUND"):
                r["status"] = "CLOSED_LOCAL"
            log.info("bid %s respins pe %s (%d): %s", kind, r.get("storeName"), amount, e.code or e.message)
            return kind == "early"
