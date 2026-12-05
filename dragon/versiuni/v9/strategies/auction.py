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
        self.targets: set[int] | None = None  # v4: cele mai bune magazine din toată harta (fixate o dată)
        self.target_cash_eff: float | None = None  # v5: plafonul pe ținte, ridicat dacă pierdem ținte la preț mare
        self.seen_target_rounds: set[int] = set()
        self.rival_target_bids: dict[str, int] = {}  # v6: echipă -> cea mai mare ofertă văzută pe o țintă
        self.target_bid_max = 0                      # v6: maximul lor în meciul curent
        self.mem_target_max = 0                      # v9: maximul din runda trecută (memorie, contează mai puțin)
        import random as _r
        self.rand = _r.Random()
        self.game_rand = self.rand.random()          # v6: variație per joc a plafonului (greu de „citit”)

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
        return {"price_ratio": ratios[len(ratios) // 2] if ratios else None, "rounds": len(ratios),
                "rival_target_bids": dict(self.rival_target_bids)}   # v6: pentru rundele următoare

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

    # -------------------------------------------------------------- v4: ținte
    def fix_targets(self, values: dict) -> set[int] | None:
        """Ținta = topul magazinelor din TOATĂ harta, după valoare. Se fixează o singură dată, când știm
        zonele (aproape) tuturor magazinelor — din lobby, cu storeIds. Altfel, spre final, „topul celor
        rămase” ar ajunge să conțină magazine mediocre."""
        s, p = self.ctx.s, self.ctx.p
        if self.targets is not None:
            return self.targets
        known = sum(1 for x in s.stores.values() if x.get("zones"))
        if not s.stores or (known < 0.9 * len(s.stores) and not getattr(s, "zone_ids_known", False)):
            return None
        k = max(p.target_min, int(-(-p.target_frac * len(s.stores) // 1)))
        ranked = sorted(values, key=lambda sid: -values[sid][0])
        self.targets = set(ranked[:k])
        log.info("Ținte (%d): %s", k, ", ".join(f"{s.stores[x]['name']} {values[x][0]:,.0f}" for x in ranked[:k]))
        return self.targets

    def jitter(self) -> float:
        """Factor mic, fix per echipă (0..1): boții identici nu mai oferă exact aceleași sume."""
        import zlib
        return (zlib.crc32((self.ctx.s.team_name or "").encode()) % 1000) / 1000.0

    def my_zones(self, sids: list[int]) -> set[str]:
        out: set[str] = set()
        for sid in sids:
            out |= set((self.ctx.s.stores.get(sid) or {}).get("zones") or [])
        return out

    # -------------------------------------------------------------- v6: ce fac rivalii pe ținte
    def observe_rivals(self, targets: set[int]):
        """Ține minte, pentru fiecare echipă, cea mai mare ofertă văzută pe o țintă (runde deschise și închise).
        Așa știm cât sunt dispuși rivalii să plătească pe un magazin de top, nu doar ghicim."""
        s = self.ctx.s
        for r in s.rounds.values():
            sid = s.name_to_id.get(r.get("storeName"))
            if sid not in targets:
                continue
            leader, high = r.get("winner") or r.get("currentLeader"), int(r.get("currentHighBid") or 0)
            if not leader or leader in ("?", s.team_name) or high <= 0:
                continue
            if high > self.rival_target_bids.get(leader, 0):
                self.rival_target_bids[leader] = high
        if self.rival_target_bids:
            self.target_bid_max = max(self.target_bid_max, max(self.rival_target_bids.values()))

    def strong_rivals(self, cap: float, max_stores: int) -> int:
        """v9: câte echipe chiar ne pot depăși: au loc liber și cash peste oferta noastră."""
        s = self.ctx.s
        rc = getattr(s, "rival_cash", None) or {}
        owned: dict[str, int] = {}
        for st in s.stores.values():
            if st.get("owner"):
                owned[st["owner"]] = owned.get(st["owner"], 0) + 1
        roster = set(s.roster) if s.roster else set(rc)
        n = 0
        for team, cash in rc.items():
            if team == s.team_name or team not in roster or owned.get(team, 0) >= max_stores or cash <= cap:
                continue
            if s.lobby_connected and team not in s.lobby_connected and team not in s.bidders_seen:
                continue                                  # absent din lobby și nevăzut licitând
            n += 1
        return n

    def p_win(self, cap: float, start_cash: int, max_stores: int) -> float:
        """Șansa estimată să câștigăm o țintă oferind `cap` la final.
        v9: contează în primul rând câți rivali își permit să ne depășească și ce au oferit pe ținte
        în meciul ACESTA; memoria din runda trecută doar nuanțează."""
        p = self.ctx.p
        strong = self.strong_rivals(cap, max_stores)
        if getattr(self.ctx.s, "rival_cash", None) and strong == 0:
            return 0.97                                   # nimeni cu loc liber nu are atâția bani
        if self.target_bid_max > 0:
            base = p.p_win_above if cap > self.target_bid_max * (1.0 + p.learn_over) else p.p_win_below
        elif self.mem_target_max > 0:
            seen = p.p_win_above if cap > self.mem_target_max * (1.0 + p.learn_over) else p.p_win_below
            base = 0.5 * (p.p_win_prior + seen)
        else:
            base = p.p_win_prior
        if 0 < strong <= p.few_strong:
            base = max(base, p.p_win_few)                 # doar 1–2 echipe ne pot depăși
        return base

    def target_cap(self, sid: int, values: dict, pool: list[int], start_cash: int, leading_total: int,
                   max_bid: int) -> int:
        """Plafonul pe o țintă: crește cu valoarea (ținta nr. 1, mult peste următoarea, primește mai mult)
        și cu ce au arătat rivalii că plătesc; păstrează mereu o rezervă minimă pentru marfă."""
        p, s = self.ctx.p, self.ctx.s
        value = values[sid][0]
        others = sorted((values[x][0] for x in pool if x != sid), reverse=True)
        # v9: „țintă de top” și după valoarea absolută: un magazin care aduce de >= top_value_mult ori
        # cash-ul de start merită plafonul mare chiar dacă următorul e aproape la fel de bun
        top = not others or value >= p.top_premium_ratio * others[0] or value >= p.top_value_mult * start_cash
        frac = max(self.target_cash_eff, p.target_cash_top if top else self.target_cash_eff)
        reserve = p.reserve_cash_min if top else p.reserve_cash
        cap = min(value * p.target_conf, start_cash * frac)
        seen = self.target_bid_max or self.mem_target_max
        if seen > 0:                                      # peste cât au oferit rivalii pe ținte
            cap = max(cap, min(seen * (1.0 + p.learn_over), start_cash * p.target_cash_hard,
                               value * p.target_conf))
        cap *= 1.0 - p.cap_jitter * self.game_rand        # (v9: cap_jitter = 0 implicit)
        return int(min(cap, s.balance - leading_total - reserve, max_bid))

    # -------------------------------------------------------------- pas de licitație
    def step(self):
        ctx, s, p = self.ctx, self.ctx.s, self.ctx.p
        values_now = self.cached_values() if s.stores else {}
        targets = (self.fix_targets(values_now) or set()) if values_now else set()
        self.observe_rivals(targets)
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

        values = values_now
        works = sorted((w for _, w in values.values()), reverse=True)
        typical_work = works[len(works) // 3] if works else 10_000
        reserve = p.reserve_ticks * typical_work * max_stores
        cash_avail = s.balance - leading_total - reserve

        closed_names = {r.get("storeName") for r in s.rounds.values() if r.get("status") in ("CLOSED", "CLOSED_LOCAL")}
        open_names = {r.get("storeName") for r in open_rounds}
        remaining = [sid for sid, st in s.stores.items() if st["name"] not in closed_names and not st.get("owner")]
        n_rounds_left = len(remaining)
        r_hat = self.price_ratio(values)
        ceiling = self.rival_ceiling(max_stores)
        if self.target_cash_eff is None:
            self.target_cash_eff = p.target_cash_frac
        for r in s.rounds.values():                       # v5: ținte pierdute scump -> plafon mai mare
            rid = int(r["roundId"])
            if r.get("status") != "CLOSED" or rid in self.seen_target_rounds:
                continue
            self.seen_target_rounds.add(rid)
            tsid = s.name_to_id.get(r.get("storeName"))
            winner = r.get("winner") or r.get("currentLeader")
            price = int(r.get("currentHighBid") or 0)
            if tsid in targets and winner and winner != s.team_name \
                    and price >= 0.9 * self.target_cash_eff * start_cash:
                self.target_cash_eff = min(p.target_cash_max, self.target_cash_eff + p.target_cash_step)
                log.info("Țintă %s pierdută la %d -> plafon ținte %.0f%% din cash", r.get("storeName"), price,
                         100 * self.target_cash_eff)
        mine = owned + [s.name_to_id[r["storeName"]] for r in leading if r.get("storeName") in s.name_to_id]
        have_target = any(x in targets for x in mine)
        targets_left = [x for x in remaining if x in targets]
        future_targets = [x for x in targets_left if s.stores[x]["name"] not in open_names]
        # v6 (bug): cât timp mai urmează o țintă și n-avem încă una, ultimul loc liber rămâne păstrat —
        # nici modul „umplere”, nici cel disperat nu-l mai dau pe un magazin oarecare
        target_pending = bool(targets_left) and not have_target
        desperate = committed == 0 and n_rounds_left <= max(p.desperate_rounds, slots)
        fill = not desperate and n_rounds_left <= slots + p.fill_rounds and not (target_pending and slots <= 1)
        my_z = self.my_zones(mine)
        reserve_cash = p.reserve_cash * (p.fill_reserve_frac if (fill or desperate) else 1.0)
        rival_target_zones: set[str] = set()                # zonele țintelor deja luate de rivali (parazit)
        for x in targets:
            ow = s.stores[x].get("owner")
            if ow and ow != s.team_name:
                rival_target_zones |= set(s.stores[x].get("zones") or [])

        rtt90 = self.c.latency.pct(0.9, 120.0)
        rtt50 = self.c.latency.pct(0.5, 80.0)
        server_now = s.server_now_ms(rtt50 / 2.0)
        final_window = p.snipe_final_ms + rtt90 + p.snipe_safety_ms
        early_window = min(p.snipe_early_ms, max(final_window + 600, dur_ms * 0.6))
        grab_amount = int(0.5 * p.grab_frac * start_cash)

        cands = []
        for r in open_rounds:
            if r.get("currentLeader") == s.team_name:
                continue
            sid = s.name_to_id.get(r.get("storeName"))
            if sid is None or sid not in values:
                continue
            value = values[sid][0]
            high = int(r.get("currentHighBid") or 0)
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
            is_target = sid in targets
            zones = set(s.stores[sid].get("zones") or [])
            shared = p.avoid_shared_zone and bool(my_z & zones)
            mode = ""
            if is_target and not have_target:
                # v6: așteptăm o țintă mai bună doar dacă șansa × valoarea ei bate ținta de acum
                ev_wait = 0.0
                for b in future_targets:
                    if b == sid or values[b][0] <= value:
                        continue
                    b_cap = self.target_cap(b, values, targets_left, start_cash, leading_total, max_bid)
                    ev_wait = max(ev_wait, self.p_win(b_cap, start_cash, max_stores) * values[b][0])
                if ev_wait > p.wait_margin * value:
                    continue
                cap = self.target_cap(sid, values, targets_left, start_cash, leading_total, max_bid)
                if shared:
                    cap = int(cap * p.shared_target_frac)
                mode = "target"
            elif is_target and have_target:
                # a doua țintă (rar: bani puțini) — tot ce permite rezerva redusă
                cap = int(min(value * p.target_conf, max_bid,
                              s.balance - leading_total - reserve_cash * p.second_reserve_frac))
                mode = "target"
            elif target_pending and slots <= 1:
                continue                                     # locul e păstrat pentru o țintă care urmează
            else:
                parasite = p.parasite_enabled and bool(zones & rival_target_zones) and not (my_z & zones)
                if shared and not (fill or desperate):
                    continue                                 # ne-am fura singuri clienții
                if fill or desperate:
                    cap = int(min(cap, s.balance - leading_total - reserve_cash))
                elif target_pending:
                    cap = min(cap, int(p.bargain_frac * start_cash))   # doar chilipiruri până prindem o țintă
                    cap = int(min(cap, s.balance - leading_total - reserve_cash))
                elif have_target:
                    cap = int(min(max(cap, cap_stop), max_bid,
                                  s.balance - leading_total - reserve_cash * p.second_reserve_frac))
                else:
                    cap = int(min(cap, s.balance - leading_total - reserve_cash))
                if parasite:
                    # v6 (opțional): magazin în zona țintei unui rival -> îi luăm clienți; plătim ceva mai mult
                    cap = int(max(cap, min(p.parasite_frac * start_cash,
                                           s.balance - leading_total - reserve_cash * p.second_reserve_frac)))
                if high == 0:
                    med = sorted(values[k][0] for k in remaining)[len(remaining) // 2] if remaining else 0.0
                    if value >= p.grab_value_frac * med or fill or desperate:
                        cap = max(cap, int(min(p.grab_frac * start_cash, s.balance - leading_total - 5000)))
                        mode = "grab"
            if cap < max(min_bid, high + 1):
                continue
            left = int(r["endsAtEpochMs"]) - server_now
            prio = value - max(high, expected) + (1e12 if mode == "target" else 0.0)
            cands.append((prio, r, cap, high, left, sid, expected, mode))
        if not cands:
            return
        cands.sort(key=lambda x: -x[0])
        for idx, (_, r, cap, high, left, sid, expected, mode) in enumerate(cands[:slots]):
            rid = int(r["roundId"])
            sh = self.shots.setdefault(rid, {"early": False, "final": 0,
                                             "jit": self.rand.uniform(0, p.snipe_jitter_ms)})
            if left < rtt90 / 2.0 + 25:
                continue                                    # nu mai ajunge la timp
            step = max(p.bid_step_min, int(high * p.bid_step_frac))
            stagger = idx * cooldown * 1000.0               # ZONE_PARALLEL: o ofertă la 500 ms
            fw = final_window + stagger + sh["jit"]         # v6: momentul exact variază (greu de „citit”)
            target = expected * (1.0 + p.overbid)           # prețul de piață + o marjă
            if desperate:
                target = max(target, p.desperate_target_frac * cap)
            elif fill:
                target = max(target, p.fill_target_frac * cap)
            if mode == "target":
                # o singură ofertă, la final (rivalii nu mai pot răspunde din cauza cooldown-ului)
                if left <= fw and sh["final"] < 3:
                    amount = min(cap, max(high + step, int(p.target_bid_frac * cap)))
                    if ceiling is not None:
                        amount = min(amount, max(ceiling, high) + 1)
                    kind = "țintă"
                else:
                    continue
            elif high == 0:
                # v6 (bug): rundă fără nicio ofertă -> oferim puțin, la final, oricare ar fi modul
                if left <= fw and sh["final"] < 3:
                    amount = min(cap, max(min_bid, grab_amount))
                    kind = "final"
                else:
                    continue
            elif left <= fw and sh["final"] < 3:
                amount = min(cap, max(high + step, int(target)))
                if ceiling is not None:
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
            if mode != "target":
                # v9: pe ținte oferim plafonul întreg (am pierdut o țintă la 200 de bani din cauza variației)
                amount = int(amount * (1.0 - p.bid_jitter * self.jitter()))
            amount = max(amount, high + 1, min_bid)
            if amount > cap:
                continue
            if self._bid(r, amount, cap, kind, left, r_hat):
                if kind in ("final", "țintă"):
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
