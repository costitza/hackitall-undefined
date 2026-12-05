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
import queue
import re
import statistics
import threading
import time

import model as M
from client import ApiError
from strategies.plan import Planner, PriceModel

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
        # v11: prețuri învățate după rangul magazinului (0 = cel mai bun de pe hartă, 1 = cel mai slab)
        self.rank_of: dict[int, float] = {}
        self.price_obs: list[tuple[float, int]] = []     # (rang, preț) în meciul ăsta
        self.mem_price_obs: list[tuple[float, int]] = [] # ... din runda trecută
        self.seen_price_rounds: set[int] = set()
        self.my_final: dict[int, int] = {}              # ultima noastră ofertă finală pe rundă
        self.lost_after: list[int] = []                 # cu cât ne-au depășit rivalii DUPĂ oferta noastră
        self.snipe_margin = 0.0                         # marja anti-„ultimul cuvânt” (învățată)
        self.mem_snipe_margin = 0.0
        self.late_extra_ms = 0.0                        # crește dacă vreo ofertă finală ajunge prea târziu
        self.auction_summary_logged = False
        self.expensive_target_losses = 0                # v12: ținte pierdute la preț foarte mare
        self.mid_announced = False
        self.pm: PriceModel | None = None              # v17: modelul pieței pe rang
        self.planner: Planner | None = None
        self.allin_sid: int | None = None               # v17: magazinul pe care dăm all-in (None = strategia de bază)
        self.plan_logged: set = set()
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
        self.learn_closed()                               # v11: și ultimele runde închise
        self.log_auction_summary()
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
                "rival_target_bids": dict(self.rival_target_bids),   # v6: pentru rundele următoare
                "price_obs": [[round(r, 3), int(pr)] for r, pr in self.price_obs],   # v11
                "snipe_margin": self.current_snipe_margin(100_000),
                "snipe_late_extra": self.late_extra_ms}          # v14: dacă am ajuns vreodată prea târziu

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
        # v11 (bug): o ofertă mică văzută în meciul ăsta nu mai „ascunde” maximul din runda trecută
        seen = max(self.target_bid_max, int(p.price_mem_weight * self.mem_target_max))
        pred = self.price_pred(self.rank_of[sid], p.target_price_q) if sid in self.rank_of else None
        if pred:                                          # v11: cât se plătește de obicei pe rangul ăsta
            seen = max(seen, pred)
        if seen > 0:                                      # peste cât au oferit rivalii pe ținte
            cap = max(cap, min(seen * (1.0 + p.learn_over) + self.current_snipe_margin(start_cash),
                               start_cash * p.target_cash_hard, value * p.target_conf))
        cap *= 1.0 - p.cap_jitter * self.game_rand        # (v9: cap_jitter = 0 implicit)
        return int(min(cap, s.balance - leading_total - reserve, max_bid))

    # -------------------------------------------------------------- v11: prețuri după rang
    def ensure_ranks(self, values: dict):
        """Rangul fiecărui magazin pe hartă (după valoare), fixat o dată ce știm zonele tuturor."""
        s = self.ctx.s
        known = sum(1 for x in s.stores.values() if x.get("zones"))
        if self.rank_of or not values or (not getattr(s, "zone_ids_known", False) and known < 0.9 * len(s.stores)):
            return
        order = sorted(values, key=lambda k: -values[k][0])
        n = max(1, len(order) - 1)
        self.rank_of = {sid: i / n for i, sid in enumerate(order)}

    def price_pred(self, rank: float, q: float = 0.8, width: float = 0.12) -> float | None:
        """Cuantila q a prețurilor plătite pe magazine de rang apropiat (meciul ăsta + runda trecută).
        None dacă nu avem destule observații."""
        pts = [(pr, 1.0) for r, pr in self.price_obs if abs(r - rank) <= width]
        pts += [(pr, self.ctx.p.price_mem_weight) for r, pr in self.mem_price_obs if abs(r - rank) <= width]
        tot = sum(w for _, w in pts)
        if tot < self.ctx.p.price_min_obs:
            return None
        pts.sort()
        acc = 0.0
        for pr, w in pts:
            acc += w
            if acc >= q * tot:
                return float(pr)
        return float(pts[-1][0])

    def current_snipe_margin(self, start_cash: int) -> float:
        """Cu cât ne depășesc de obicei cei care licitează după noi (doar depășirile mici: acolo contează
        cine are ultimul cuvânt). Implicit snipe_margin_frac × cash-ul de start."""
        p = self.ctx.p
        small = sorted(d for d in self.lost_after if d <= p.snipe_small_frac * start_cash)
        if small:
            m = small[min(len(small) - 1, int(0.75 * len(small)))]
        elif self.mem_snipe_margin > 0:
            m = self.mem_snipe_margin
        else:
            m = p.snipe_margin_frac * start_cash
        return float(min(p.snipe_margin_max_frac * start_cash, max(p.bid_step_min, m)))

    def learn_closed(self):
        """După fiecare rundă închisă: prețul pe rangul magazinului + dacă ne-a depășit cineva după noi."""
        s = self.ctx.s
        for r in s.rounds.values():
            rid = int(r["roundId"])
            if r.get("status") != "CLOSED" or rid in self.seen_price_rounds:
                continue
            self.seen_price_rounds.add(rid)
            sid = s.name_to_id.get(r.get("storeName"))
            price = 0 if r.get("winOutcome") == "NO_BIDS" else int(r.get("currentHighBid") or 0)
            if sid in self.rank_of:
                self.price_obs.append((self.rank_of[sid], price))
                if self.pm is not None:                   # v17: modelul pieței învață din fiecare rundă închisă
                    self.pm.add(self.rank_of[sid], price / self.start_cash())
            winner = r.get("winner") or r.get("currentLeader")
            mine = self.my_final.get(rid)
            if mine and winner and winner != s.team_name and price > mine:
                self.lost_after.append(price - mine)
                log.info("DEPĂȘIȚI DUPĂ NOI: %s — noi %d, s-a vândut la %d (+%d)", r.get("storeName"), mine,
                         price, price - mine)

    def log_auction_summary(self):
        if self.auction_summary_logged or not self.seen_price_rounds:
            return
        self.auction_summary_logged = True
        la = sorted(self.lost_after)
        small = [d for d in la if d <= self.ctx.p.snipe_small_frac * 100_000]
        log.info("LICITAȚIE: %d oferte finale; depășiți după noi în %d runde (%d la mai puțin de %.0f%% din "
                 "cash = „ultimul cuvânt”, mediana +%s); marja anti-snipe acum %.0f",
                 len(self.my_final), len(la), len(small), 100 * self.ctx.p.snipe_small_frac,
                 la[len(la) // 2] if la else 0, self.current_snipe_margin(100_000))

    # -------------------------------------------------------------- v17: planul și decizia all-in
    def start_cash(self) -> float:
        s = self.ctx.s
        return float(int((s.auction_settings or {}).get("startingBalance") or 100_000))

    def ensure_plan(self, values: dict):
        """Modelul pieței + planificatorul, o dată ce știm rangurile tuturor magazinelor; apoi decizia."""
        p = self.ctx.p
        if self.planner is not None or not p.plan_enabled or not self.rank_of:
            return
        start = self.start_cash()
        self.pm = PriceModel()
        for r, pr in self.mem_price_obs:                  # runda trecută (aceeași hartă sau nu: contează rangul)
            self.pm.add(r, pr / start, p.price_mem_weight)
        for r, pr in self.price_obs:                      # rundele deja închise în meciul ăsta
            self.pm.add(r, pr / start)
        self.planner = Planner(self.pm, start, cash_cost=p.plan_cash_cost, options=p.plan_options)
        self.decide(values)

    def plan_cands(self, values: dict, sids) -> list[tuple[float, float]]:
        conf = self.ctx.p.plan_value_conf
        return [(self.rank_of[k], conf * values[k][0]) for k in sids if k in self.rank_of and k in values]

    def decide(self, values: dict):
        """DECIZIA (o singură dată, din primul moment): all-in pe magazinul nr. 1 sau strategia de bază."""
        p, s, P = self.ctx.p, self.ctx.s, self.planner
        start = self.start_cash()
        order = sorted((k for k in values if k in self.rank_of), key=lambda k: -values[k][0])
        if len(order) < 3:
            return
        top = order[0]
        conf = p.plan_value_conf
        v1 = conf * values[top][0]
        others = self.plan_cands(values, order[1:])
        budget = start - p.allin_reserve
        cap1, lose = P.cap(v1, 2, budget, others, None)
        bid1, f1 = P.best_bid(self.rank_of[top], v1, 0, p.bid_step_min, cap1, 2, budget, others, None, lose)
        with_it = v1 - P.cash_cost * max(bid1, 0) + P.p1(max(0.0, budget - max(bid1, 0)), others)[0]
        adv = (with_it / lose - 1.0) if lose > 0 else 0.0
        name = s.stores[top]["name"]
        v2 = values[order[1]][0]
        big = bid1 >= p.allin_min_frac * budget
        sure = f1 >= p.allin_min_p
        better = adv >= p.allin_margin
        dominant = values[top][0] >= p.allin_ratio * v2
        if big and sure and better and dominant:
            self.allin_sid = top
            log.info("DECIZIE: ALL-IN pe %s — valoare %s (nr. 2: %s), oferta optimă %d cu șansa %.0f%%; "
                     "planul cu el %s vs fără el %s (+%.0f%%)", name, f"{values[top][0]:,.0f}", f"{v2:,.0f}",
                     bid1, 100 * f1, f"{with_it:,.0f}", f"{lose:,.0f}", 100 * adv)
        else:
            why = []
            if not big:
                why.append(f"oferta optimă pe nr. 1 doar {bid1} (< {100 * p.allin_min_frac:.0f}% din bani)")
            if not sure:
                why.append(f"șansa doar {100 * f1:.0f}% (< {100 * p.allin_min_p:.0f}%)")
            if not better:
                why.append(f"planul cu el doar +{100 * adv:.0f}% (< {100 * p.allin_margin:.0f}%)")
            if not dominant:
                why.append(f"doar {values[top][0] / max(1.0, v2):.2f} × nr. 2 (< {p.allin_ratio:.2f})")
            log.info("DECIZIE: strategia de bază — %s nu e destul de dominant: %s [valoare %s, nr. 2 %s]",
                     name, "; ".join(why), f"{values[top][0]:,.0f}", f"{v2:,.0f}")
        # cât am plăti pe primele 5 magazine la începutul licitației (pentru prezentare / verificare)
        parts = []
        for k in order[:5]:
            oth = self.plan_cands(values, [x for x in order if x != k])
            vk = conf * values[k][0]
            ck, lk = P.cap(vk, 2, start - p.plan_reserve, oth, None)
            bk, fk = P.best_bid(self.rank_of[k], vk, 0, p.bid_step_min, ck, 2, start - p.plan_reserve, oth, None, lk)
            parts.append(f"{s.stores[k]['name']} plafon {max(0, int(ck))} ofertă {max(0, bk)} ({100 * fk:.0f}%)")
        log.info("PLAN la start: %s", " | ".join(parts))

    def plan_bid(self, sid: int, values: dict, future: list[int], slots: int, high: int, leading_total: int,
                 ceiling) -> tuple[int, int, float]:
        """(plafon, ofertă, câștig) din plan pentru magazinul `sid`; plafon < 0 = nu merită."""
        p, s, P = self.ctx.p, self.ctx.s, self.planner
        allin = self.allin_sid is not None and sid == self.allin_sid
        reserve = p.allin_reserve if allin else p.plan_reserve
        owned_n = sum(1 for st in s.stores.values() if st.get("owner") == s.team_name)
        if owned_n >= 1:                                  # al doilea magazin: și cu puțini bani rămași merită
            reserve = min(reserve, int(0.3 * max(0, s.balance - leading_total)))
        budget = float(s.balance - leading_total - reserve)
        if budget <= 0:
            return -1, -1, 0.0
        v = p.plan_value_conf * values[sid][0]
        cands = self.plan_cands(values, future)
        ceil = float(ceiling) if ceiling is not None else None
        k = min(slots, 2)
        cap, lose = P.cap(v, k, budget, cands, ceil)
        step = max(p.bid_step_min, int(high * p.bid_step_frac))
        if allin:
            cap = budget                                  # all-in: tot ce avem, minus prima marfă
            bid = int(min(budget, ceil + 1)) if ceil is not None and ceil + 1 > high else int(budget)
            gain = 1e9
        else:
            bid, f = P.best_bid(self.rank_of[sid], v, high, step, cap, k, budget, cands, ceil, lose)
            gain = f * P.gain(v, bid, k, budget, cands, ceil, lose) if bid > 0 else 0.0
        tag = (sid, k, int(cap) // 2000)
        if tag not in self.plan_logged and cap > 0:
            self.plan_logged.add(tag)
            log.info("PLAN %s: plafon %d, ofertă %d (rang %.2f, valoare %s, %d locuri, fără el planul valorează %s)%s",
                     s.stores[sid]["name"], cap, bid, self.rank_of[sid], f"{values[sid][0]:,.0f}", k,
                     f"{lose:,.0f}", " ALL-IN" if allin else "")
        return int(cap), int(bid), gain

    # -------------------------------------------------------------- pas de licitație
    def step(self):
        ctx, s, p = self.ctx, self.ctx.s, self.ctx.p
        values_now = self.cached_values() if s.stores else {}
        targets = (self.fix_targets(values_now) or set()) if values_now else set()
        self.observe_rivals(targets)
        self.ensure_ranks(values_now)
        self.learn_closed()
        if values_now:
            self.ensure_plan(values_now)                  # v17: decizia, din primul moment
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
            if tsid in targets and winner and winner != s.team_name and price >= p.mid_switch_price_frac * start_cash:
                self.expensive_target_losses += 1         # v12: topul s-a scumpit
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
        # v12: cu un magazin deja luat nu mai păstrăm locul pentru o țintă (n-am mai avea bani de ea):
        # al doilea magazin se ia pe primul magazin decent care vine
        target_pending = bool(targets_left) and not have_target and committed == 0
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
        # v11: oferta finală cât mai aproape de închidere (ultimul cuvânt), dar după latența măsurată:
        # local ~110 ms, pe un server lent singură mai devreme; crește dacă vreo ofertă a ajuns prea târziu
        rtt99 = self.c.latency.pct(0.99, 150.0)
        final_window = self.precise_lead()               # v14: cu câte ms înainte de închidere PLEACĂ oferta finală
        early_window = min(p.snipe_early_ms, max(final_window + 600, dur_ms * 0.6))
        # v11: magazin fără ofertă -> puțin peste prețul obișnuit al chilipirurilor (nu 3k ca toată lumea)
        cheap = sorted(pr for _, pr in self.price_obs + self.mem_price_obs
                       if 0 < pr <= p.grab_frac * start_cash)
        cheap_p90 = cheap[int(0.9 * (len(cheap) - 1))] if cheap else 0
        grab_amount = int(max(p.grab_base_frac * start_cash, cheap_p90 * 1.25 + p.bid_step_min))
        snipe_m = self.current_snipe_margin(start_cash)
        total_stores = len(s.stores) or 40
        # v11: fără panică la final — după atâta din licitație fără niciun magazin, luăm unul bun la preț normal
        secure = committed == 0 and not desperate and n_rounds_left <= p.secure_frac * total_stores
        med_rem = sorted(values[k][0] for k in remaining if k in values)
        med_rem = med_rem[len(med_rem) // 2] if med_rem else 0.0
        # v12: topul s-a scumpit (≥ 2 ținte pierdute la ≥ 85% din cash) -> „două magazine bune de mijloc”
        mid_mode = p.mid_enabled and committed == 0 and not desperate and len(targets_left) <= p.mid_targets_left_max \
            and self.expensive_target_losses >= p.mid_switch_losses
        if mid_mode and not self.mid_announced:
            self.mid_announced = True
            log.info("STRATEGIE: topul se vinde la peste %.0f%% din cash -> trecem pe „două magazine bune de mijloc”",
                     100 * p.mid_switch_price_frac)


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
            # v17: planul decide tot (și al doilea magazin); doar fără niciun magazin la final (desperate) sau la
            # umplerea de la final rămâne logica veche — dar nu cât timp magazinul de all-in n-a fost licitat încă
            allin_pending = self.allin_sid is not None and self.allin_sid in remaining
            if self.planner is not None and not desperate and (not fill or allin_pending):
                # v17: plafonul „îl iau sau îl las” + oferta șansă × câștig (strategia de bază și all-in)
                pcap, pbid, pgain = self.plan_bid(sid, values, future, slots, high, leading_total, ceiling)
                if pcap <= high or pbid <= high:
                    continue
                left = int(r["endsAtEpochMs"]) - server_now
                cands.append((pgain + 1e12, r, min(pcap, max_bid), high, left, sid, pbid, "plan"))
                continue
            if mid_mode and value >= med_rem:
                # v12: un magazin bun de mijloc la prețul obișnuit al rangului lui, cel mult mid_cap_frac × cash
                pred = self.price_pred(self.rank_of.get(sid, 0.5), 0.75)
                cap = int(min(value * p.target_conf, p.mid_cap_frac * start_cash,
                              s.balance - leading_total - p.reserve_cash))
                expected = (pred * 1.05 + snipe_m) if pred else cap
                mode = "mid"
            elif p.zone_lord and committed >= 1 and not (my_z & zones) \
                    and n_rounds_left > p.second_picky_frac * total_stores:
                continue                                  # v15 „stăpânul zonei”: al doilea magazin doar în zona primului
            elif committed >= 1 and value * (1.0 + (p.zone_lord_bonus if (p.zone_lord and (my_z & zones)) else 0.0)) >= \
                    (p.second_value_frac if n_rounds_left <= p.second_picky_frac * total_stores
                     else p.second_value_frac_early) * med_rem:
                # v12: AL DOILEA MAGAZIN GARANTAT — primul magazin decent care vine, cu tot cash-ul minus puțin;
                # zone comune acceptate (un magazin cu zone comune e mult mai bun decât niciunul)
                pred = self.price_pred(self.rank_of.get(sid, 0.5), 0.75)
                cap = int(min(value * p.target_conf, max_bid, s.balance - leading_total - p.second_min_cash))
                urgent = n_rounds_left <= p.second_urgent_rounds
                # v13: după oferta văzută (suntem ultimii), nu după prețul tipic al rangului (umflat de alții)
                seen_based = max(1.5 * high + snipe_m, 2 * p.grab_base_frac * start_cash)
                if urgent:
                    expected = cap
                elif pred:
                    expected = min(seen_based, pred * 1.05 + snipe_m)
                else:
                    expected = seen_based
                mode = "second"
            elif is_target and not have_target:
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
                if secure and value >= med_rem:
                    # v11: încă niciun magazin la jumătatea licitației -> plătim prețul obișnuit pe rangul lui
                    pred = self.price_pred(self.rank_of.get(sid, 0.5), 0.75)
                    want = (pred * 1.05 + snipe_m) if pred else p.secure_frac_cash * start_cash
                    cap = max(cap, int(min(want, value * p.target_conf, s.balance - leading_total - reserve_cash)))
                    mode = "secure"
                if high == 0:
                    med = sorted(values[k][0] for k in remaining)[len(remaining) // 2] if remaining else 0.0
                    if value >= p.grab_value_frac * med or fill or desperate:
                        cap = max(cap, int(min(p.grab_frac * start_cash, s.balance - leading_total - 5000)))
                        mode = mode or "grab"
            if cap < max(min_bid, high + 1):
                continue
            left = int(r["endsAtEpochMs"]) - server_now
            prio = value - max(high, expected) + (1e12 if mode in ("target", "secure", "mid", "second") else 0.0)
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
            fw = final_window + stagger                     # v14: momentul exact, fără variație aleatoare
            target = expected * (1.0 + p.overbid)           # prețul de piață + o marjă
            if desperate:
                target = max(target, p.desperate_target_frac * cap)
            elif fill:
                target = max(target, p.fill_target_frac * cap)
            if mode == "plan":
                # v17: o singură ofertă, la final, suma din plan (trăgătorul o urcă dacă oferta curentă a crescut)
                if left <= fw + p.arm_ms and not sh.get("armed") and sh["final"] < 3:
                    amount = min(cap, max(int(expected), high + step, min_bid))
                    kind = "țintă"
                else:
                    continue
            elif mode in ("mid", "second"):
                # v12: o singură ofertă la final: peste ce se vede + marja, sau prețul obișnuit al rangului
                if left <= fw + p.arm_ms and not sh.get("armed") and sh["final"] < 3:
                    amount = min(cap, max(high + int(snipe_m), int(expected), min_bid))
                    if ceiling is not None:
                        amount = min(amount, max(ceiling, high) + 1)
                    kind = "final"
                else:
                    continue
            elif mode in ("target", "secure"):
                # o singură ofertă, la final (rivalii nu mai pot răspunde din cauza cooldown-ului)
                if left <= fw + p.arm_ms and not sh.get("armed") and sh["final"] < 3:
                    amount = min(cap, max(high + step, int(p.target_bid_frac * cap)))
                    if p.last_pay_enabled and len(self.lost_after) <= p.last_lost_max:
                        # v13: suntem ultimii care licitează -> plătim oferta văzută + o marjă, nu tot plafonul;
                        # podeaua = prețul median plătit pe rangul ăsta (sau 85% din plafon fără date)
                        pred50 = self.price_pred(self.rank_of.get(sid, 0.0), 0.5)
                        floor = pred50 if pred50 else p.last_floor_frac * cap
                        amount = min(cap, max(int(high * (1.0 + p.last_overbid) + snipe_m), int(floor), high + step))
                    if ceiling is not None:
                        amount = min(amount, max(ceiling, high) + 1)
                    kind = "țintă"
                else:
                    continue
            elif high == 0:
                # v6 (bug): rundă fără nicio ofertă -> oferim puțin, la final, oricare ar fi modul
                if left <= fw + p.arm_ms and not sh.get("armed") and sh["final"] < 3:
                    amount = min(cap, max(min_bid, grab_amount))
                    kind = "final"
                else:
                    continue
            elif left <= fw + p.arm_ms and not sh.get("armed") and sh["final"] < 3:
                # v11: + marja anti-snipe (cei care licitează după noi pun de obicei puțin peste)
                amount = min(cap, max(high + step, int(target)) + int(snipe_m))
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
            if mode not in ("target", "secure", "mid", "second", "plan"):
                # v9: pe ținte oferim plafonul întreg (am pierdut o țintă la 200 de bani din cauza variației)
                amount = int(amount * (1.0 - p.bid_jitter * self.jitter()))
            amount = max(amount, high + 1, min_bid)
            if amount > cap:
                continue
            if kind in ("final", "țintă") and p.precise_shot:
                # v14: oferta finală o trimite trăgătorul de precizie (fir separat, conexiune încălzită),
                # exact cu `fw` ms înainte de închidere, recalculată cu oferta cea mai nouă la momentul trimiterii
                sh["armed"] = True
                self.last_attempt = self.mono()
                deadline = time.perf_counter() + left / 1000.0
                self.shooter().arm(dict(r=r, rid=rid, amount=amount, cap=cap, kind=kind, step=step, r_hat=r_hat,
                                        deadline=deadline, send_at=deadline - fw / 1000.0, sh=sh))
                return
            if self._bid(r, amount, cap, kind, left, r_hat):
                if kind in ("final", "țintă"):              # (precise_shot = False: simulatoare)
                    sh["final"] += 1
                    self.my_final[rid] = amount
                else:
                    sh["early"] = True
            return                                          # o singură încercare per cooldown

    # -------------------------------------------------------------- v14: oferta târzie de precizie
    def precise_lead(self) -> float:
        """Cu câte ms înainte de închidere trimitem oferta finală, ca să ajungă SIGUR la timp.

        = max(podea, latența dus-întors p99 + eroarea ceasului + procesare + siguranță) + corecții.
        - latența dus-întors (nu doar dus) = marjă dublă: oferta are nevoie doar de drumul dus;
        - eroarea ceasului = cât variază estimarea orei serverului (din momentele de deschidere a rundelor);
        - podeaua acoperă pauzele serverului (GC Java) chiar când rețeaua e perfectă;
        - dacă vreo ofertă finală ajunge totuși prea târziu, toate următoarele pleacă cu 40 ms mai devreme."""
        p, s = self.ctx.p, self.ctx.s
        rtt99 = self.c.latency.pct(0.99, 150.0)
        samples = list(getattr(s, "_offset_samples", [])[-12:])
        if len(samples) >= 3:
            clock_err = max(samples) - statistics.median(samples)
        else:
            clock_err = p.snipe_clock_err_default
        clock_err = min(p.snipe_clock_err_max, max(p.snipe_clock_err_min, clock_err))
        lead = max(p.snipe_floor_ms, rtt99 + clock_err + p.snipe_proc_ms + p.snipe_safety_ms)
        self.last_lead = (lead + self.late_extra_ms, rtt99, clock_err)
        return lead + self.late_extra_ms

    def shooter(self) -> "Shooter":
        if getattr(self, "_shooter", None) is None:
            self._shooter = Shooter(self)
        return self._shooter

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
                if kind in ("final", "țintă"):           # v11: am ajuns prea târziu -> mai devreme de acum
                    self.late_extra_ms = min(self.ctx.p.late_max_ms, self.late_extra_ms + self.ctx.p.late_step_ms)
                    log.warning("ofertă finală prea târzie -> o trimitem cu %.0f ms mai devreme", self.late_extra_ms)
            log.info("bid %s respins pe %s (%d): %s", kind, r.get("storeName"), amount, e.code or e.message)
            return kind == "early"


class Shooter:
    """v14 — trăgătorul de precizie pentru oferta finală.

    Un fir separat, cu conexiunea lui HTTP (keep-alive), care:
    1. la armare (~350 ms înainte) face o cerere mică, ca să „încălzească” conexiunea (fără handshake la tragere);
    2. doarme până cu ~4 ms înainte de momentul calculat, apoi așteaptă activ până la milisecundă;
    3. recitește oferta cea mai mare (dacă a urcat între timp, urcă și oferta noastră, în limita plafonului);
    4. trimite oferta. Firul principal (cereri de stare, clasament) nu-l mai poate întârzia."""

    def __init__(self, sniper):
        self.sniper = sniper
        self.jobs: queue.Queue = queue.Queue()
        self.t = threading.Thread(target=self._run, name="shooter", daemon=True)
        self.t.start()

    def arm(self, job: dict):
        self.jobs.put(job)

    def _run(self):
        sn = self.sniper
        while True:
            job = self.jobs.get()
            try:
                if job["send_at"] - time.perf_counter() > 0.08:
                    try:
                        sn.c.me()                     # încălzește conexiunea acestui fir
                    except Exception:
                        pass
                while True:
                    rem = job["send_at"] - time.perf_counter()
                    if rem <= 0:
                        break
                    time.sleep(rem - 0.004 if rem > 0.006 else 0)
                self._fire(job)
            except Exception:
                log.exception("trăgătorul de precizie")

    def _fire(self, job: dict):
        sn = self.sniper
        s = sn.ctx.s
        r = job["r"]
        if r.get("currentLeader") == s.team_name or r.get("status") not in ("OPEN", None):
            return
        amount, cap = job["amount"], job["cap"]
        high = int(r.get("currentHighBid") or 0)
        if amount <= high:                            # cineva a urcat între timp
            amount = high + job["step"]
            if amount > cap:
                log.info("PRECIZIE: %s — oferta a urcat la %d, peste plafonul nostru %d", r.get("storeName"), high, cap)
                return
        left = (job["deadline"] - time.perf_counter()) * 1000.0
        if sn._bid(r, amount, cap, job["kind"], left, job["r_hat"]):
            job["sh"]["final"] += 1
            sn.my_final[job["rid"]] = amount
            lead, rtt99, clk = getattr(sn, "last_lead", (0, 0, 0))
            log.info("PRECIZIE: trimisă cu %.0f ms înainte de închidere (țintă %.0f ms = latență p99 %.0f + ceas ±%.0f "
                     "+ siguranță)", left, lead, rtt99, clk)
