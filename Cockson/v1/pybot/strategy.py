"""Strategia botului: licitație, prețuri, aprovizionare, final de joc."""
from __future__ import annotations

import logging
import math
import re
import time
from dataclasses import dataclass

from client import ApiError, Client
from model import (best_price, effective_unit_cost, jround, reservation_price,
                   willing)
from state import GameState

log = logging.getLogger("strategy")


@dataclass
class Config:
    playing_ticks: int | None = None   # durata jocului (de la organizatori); None = ghicim
    k: float = 3.0                     # demandElasticityK (default server)
    dpc: float = 1.5                   # cerere per client (default server)
    fulfillment_target: float = 0.8
    fulfillment_reward: float = 0.02
    rating_delta_scale: float = 0.05
    bid_confidence: float = 0.5        # ce fracție din profitul estimat acceptăm să plătim pe un magazin
    snipe_ms: int = 2500               # cu cât timp înainte de final licităm
    reserve_ticks: int = 6             # câte ticks de marfă păstrăm în cash după licitație
    max_contract_ticks: int = 20       # nu blocăm bani în contracte mai lungi de atât
    supply_buffer: float = 0.15        # comandăm cu 15% peste cererea estimată
    undercut: float = 0.03             # cât de mult sub media zonei încercăm să fim (pentru rating)
    stuck_ticks: int = 1               # anulăm un contract care a ratat activarea atâtea ticks


class Strategy:
    def __init__(self, cfg: Config, client: Client, state: GameState):
        self.cfg = cfg
        self.c = client
        self.s = state
        self.max_dur: int | None = None          # limita reală de durată a contractelor (aflată în PLAYING)
        self.current_price: dict[int, int] = {}  # storeId -> prețul setat acum
        self.price_used: dict[int, int] = {}     # storeId -> prețul folosit în tick-ul abia simulat
        self.zone_avg: dict[int, float] = {}     # storeId -> media de preț estimată a concurenței
        self.sold: dict[int, int] = {}           # storeId -> vânzări în ultimul tick
        self.congested: dict[int, int] = {}      # supplierId -> până la ce tick îl evităm
        self.bid_blocked_until = 0.0
        self.last_bid_at = 0.0

    # =============================================================== utilitare
    @property
    def T(self) -> int:
        """Numărul total de ticks din PLAYING."""
        if self.cfg.playing_ticks:
            return self.cfg.playing_ticks
        if self.max_dur:
            return self.max_dur * 10  # limita e 10% din joc, implicit
        return 50

    def R(self) -> float:
        return reservation_price(self.s.suppliers, self.cfg.k) if self.s.suppliers else 0.0

    def min_listed(self) -> int:
        return min((sp["pricePerUnit"] for sp in self.s.suppliers), default=1)

    def planned_duration(self) -> int:
        cap = self.max_dur or max(2, int(self.T * 0.1))
        return max(2, min(cap, self.cfg.max_contract_ticks))

    def refresh_suppliers(self):
        try:
            self.s.suppliers = self.c.suppliers() or self.s.suppliers
        except ApiError as e:
            log.warning("GET /suppliers a eșuat: %s", e)

    # =============================================================== LICITAȚIE
    def store_value(self, store_name: str, zone_names: list[str]) -> tuple[float, float]:
        """(profit estimat pe tot jocul, cash necesar pentru marfă pe `reserve_ticks`)."""
        R = self.R()
        if R <= 0:
            return 0.0, 0.0
        d = self.planned_duration()
        cost = effective_unit_cost(self.min_listed() + 1, d)
        n_stores = max(1, len(self.s.store_info))
        max_stores = int(self.s.auction_settings.get("maxStoresPerTeam") or 2)
        teams = max(1, self.s.roster_size)
        own_frac = min(1.0, teams * max_stores * 0.85 / n_stores)
        # Câte magazine are fiecare zonă; dacă nu știm, folosim media (~1.2 zone per magazin).
        members_avg = max(1.0, 1.2 * n_stores / max(1, len(self.s.zone_pop)))
        pool = 0
        for z in zone_names:
            members = sum(1 for zs in self.s.store_zones.values() if z in zs)
            members = members if members >= 1 else members_avg
            sellers = 1 + (members - 1) * own_frac
            pool += jround(jround(self.s.zone_pop.get(z, 0) / sellers) * self.cfg.dpc)
        p = best_price(pool, R, cost)
        units = willing(pool, p, R)
        per_tick = (p - cost) * units
        ticks = max(1, self.T - 2)
        return per_tick * ticks, units * cost * self.cfg.reserve_ticks

    def max_bid(self, rnd: dict, committed: int, leading_total: int) -> int:
        s = self.s
        value, reserve_one = self.store_value(rnd["storeName"], rnd.get("zoneNames") or [])
        max_stores = int(s.auction_settings.get("maxStoresPerTeam") or 2)
        cash = s.balance - leading_total
        remaining_rounds = len(s.store_info) - sum(
            1 for r in s.rounds.values() if r.get("status") == "CLOSED")
        conf = self.cfg.bid_confidence
        desperate = committed == 0 and remaining_rounds <= 3
        if desperate:
            conf = 1.0  # fără niciun magazin = DNQ; mai bine plătim mult
        if committed == 0 and max_stores > 1 and not desperate:
            # Primul magazin: lăsăm bani și pentru al doilea.
            budget = (cash - reserve_one * max_stores) * 0.6
        else:
            budget = cash - reserve_one * (committed + 1)
        cap = int(min(value * conf, budget, s.auction_settings.get("maxBid") or 1_000_000))
        return max(0, cap)

    def next_bid_amount(self, rnd: dict, cap: int) -> int:
        min_bid = int(self.s.auction_settings.get("minBid") or 1)
        high = int(rnd.get("currentHighBid") or 0)
        if not rnd.get("currentLeader"):
            return max(min_bid, int(cap * 0.1))  # nimeni n-a licitat: deschidem modest
        step = max(1, int(high * 0.05), 100)
        return max(min_bid, high + step)

    def auction_step(self):
        s = self.s
        now = time.monotonic()
        if now < self.bid_blocked_until:
            return
        cooldown = (s.auction_settings.get("bidCooldownMs") or 500) / 1000.0
        if now - self.last_bid_at < cooldown:
            return
        max_stores = int(s.auction_settings.get("maxStoresPerTeam") or 2)
        owned = len(s.my_stores())
        open_rounds = [r for r in s.rounds.values() if r.get("status") == "OPEN"]
        leading = [r for r in open_rounds if r.get("currentLeader") == s.team_name]
        committed = owned + len(leading)
        if committed >= max_stores:
            return
        leading_total = sum(int(r.get("currentHighBid") or 0) for r in leading)

        dur_ms = 1000 * int(s.auction_settings.get("roundDurationSeconds") or 10)
        window = dur_ms if dur_ms <= 4000 else min(self.cfg.snipe_ms, dur_ms // 2)
        server_now = s.server_now_ms()

        candidates = []
        for r in open_rounds:
            if r.get("currentLeader") == s.team_name:
                continue
            left = r["endsAtEpochMs"] - server_now
            if left > window or left < 150:
                continue  # prea devreme (nu umflăm prețul) sau prea târziu (nu mai ajunge)
            cap = self.max_bid(r, committed, leading_total)
            amount = self.next_bid_amount(r, cap)
            if amount <= cap:
                candidates.append((cap - amount, r, amount, cap))
        candidates.sort(key=lambda x: -x[0])
        for _, r, amount, cap in candidates[: max_stores - committed]:
            log.debug("bid pe runda %s: mai sunt ~%d ms (offset ceas %d ms)",
                      r["roundId"], r["endsAtEpochMs"] - server_now, s.clock_offset_ms)
            self.place_bid(r, amount, cap)
            return  # un bid pe iterație (cooldown)

    def place_bid(self, r: dict, amount: int, cap: int):
        self.last_bid_at = time.monotonic()
        try:
            self.c.bid(r["roundId"], amount)
            log.info("BID %s: %d (max %d, zone %s)", r["storeName"], amount, cap, r.get("zoneNames"))
            r["currentLeader"] = self.s.team_name  # optimist, până confirmă SSE
            r["currentHighBid"] = amount
        except ApiError as e:
            if e.status == 429:
                self.bid_blocked_until = time.monotonic() + (e.retry_after_ms or 500) / 1000.0
            log.info("bid respins pe %s (%d): %s", r["storeName"], amount, e.message)

    def park_prices(self):
        """Pe magazinele noi setăm un preț la care nu cumpără nimeni, până vine marfa.

        Fără preț, marfa s-ar da gratis; cu preț >= prețul de rezervare, cererea e 0,
        deci nu primim nici penalizare de stockout în primele ticks.
        """
        R = self.R()
        if R <= 0:
            return
        park = math.ceil(R) + 1
        for sid, name in self.s.my_stores():
            if sid not in self.current_price:
                self.set_price(sid, park, f"{name} (parcat până vine marfa)")

    def set_price(self, store_id: int, price: int, label: str = ""):
        price = max(1, int(price))
        if self.current_price.get(store_id) == price:
            return
        try:
            self.c.set_price(store_id, price)
            self.current_price[store_id] = price
            log.debug("preț %s -> %d", label or store_id, price)
        except ApiError as e:
            log.warning("setare preț %s eșuată: %s", label or store_id, e.message)

    # ================================================================= PLAYING
    def on_new_tick(self):
        """Apelat la sosirea evenimentului tick: ce preț a fost folosit în tick-ul abia simulat."""
        self.price_used = dict(self.current_price)

    def playing_step(self):
        s = self.s
        stores = s.my_stores()
        if not stores:
            return
        self.refresh_suppliers()
        if not s.suppliers:
            return
        if self.max_dur is None:
            self.probe_max_duration(stores[0][0])
        self.cancel_stuck_contracts()
        spent = 0
        for sid, name in stores:
            self.observe(sid)
            self.price_store(sid, name)
            spent += self.supply_store(sid, name, s.balance - spent)
        self.log_status(stores)

    def probe_max_duration(self, store_id: int):
        """Aflăm limita de durată a contractelor cerând una imposibilă: serverul răspunde
        cu 400 și spune limita în mesaj, fără să ne coste nimic."""
        sup = min(self.s.suppliers, key=lambda x: x["pricePerUnit"])
        try:
            self.c.submit_contract(sup["id"], store_id, 1, sup["pricePerUnit"], 1_000_000_000)
            log.error("probe-ul de durată a fost acceptat?!")
        except ApiError as e:
            m = re.search(r"limit of (\d+) ticks", e.message)
            if m:
                self.max_dur = int(m.group(1))
                log.info("Durata maximă a contractelor: %d ticks (joc estimat: %d ticks)",
                         self.max_dur, self.T)
                if self.cfg.playing_ticks and self.max_dur != max(1, int(self.cfg.playing_ticks * 0.1)):
                    log.warning("--playing-ticks=%d nu se potrivește cu limita de %d; verifică setările",
                                self.cfg.playing_ticks, self.max_dur)
            else:
                log.warning("probe durată: răspuns neașteptat: %s", e.message)
                self.max_dur = max(2, int(self.T * 0.1))

    def cancel_stuck_contracts(self):
        N = self.s.tick
        for c in list(self.s.contracts.values()):
            if c["status"] != "QUEUED":
                continue
            submitted = c["endTick"] - c["durationTicks"]
            if N - submitted >= self.cfg.stuck_ticks:
                try:
                    self.c.cancel_contract(c["contractId"])
                    self.congested[c["supplierId"]] = N + 5
                    log.info("Anulat contractul blocat %d la %s (fără capacitate)",
                             c["contractId"], c["supplierName"])
                except ApiError as e:
                    log.debug("anulare eșuată: %s", e.message)

    def delivering_qty(self, contracts: dict, store_id: int, at_tick: int) -> int:
        """Cât livrează contractele ACTIVE la tick-ul `at_tick`."""
        return sum(c["quantityPerTick"] for c in contracts.values()
                   if c["storeId"] == store_id and c["status"] == "ACTIVE" and c["endTick"] >= at_tick)

    def observe(self, sid: int):
        """Calculăm cât am vândut în ultimul tick și estimăm prețul mediu al concurenței
        din schimbarea ratingului."""
        s, cfg = self.s, self.cfg
        prev, cur = s.prev_market.get(sid), s.market.get(sid)
        if not prev or not cur:
            return
        inv_prev, inv_now = prev["usedShelfSpace"], cur["usedShelfSpace"]
        delivered = min(cur["shelfCapacity"] - inv_prev, self.delivering_qty(s.prev_contracts, sid, s.tick))
        sold = max(0, inv_prev + delivered - inv_now)
        self.sold[sid] = sold
        p = self.price_used.get(sid)
        r0, r1 = prev["rating"], cur["rating"]
        # Dacă a rămas marfă, am servit toată cererea: bonusul de fulfillment e cunoscut exact.
        if p and sold > 0 and inv_now > 0 and 0.5 < r1 < 5.0:
            fulfil = (1.0 - cfg.fulfillment_target) * cfg.fulfillment_reward
            adj = (r1 - r0) - fulfil
            if abs(adj) > 1e-7:
                ratio = adj / cfg.rating_delta_scale     # = (media − p) / media
                if ratio < 0.9:
                    avg = p / (1.0 - ratio)
                    old = self.zone_avg.get(sid)
                    self.zone_avg[sid] = avg if old is None else 0.6 * old + 0.4 * avg

    def plan_unit_cost(self) -> float:
        d = max(2, min(self.planned_duration(), self.T - self.s.tick))
        return effective_unit_cost(self.min_listed() + 1, d)

    def price_store(self, sid: int, name: str):
        s, cfg = self.s, self.cfg
        R = self.R()
        cur = s.market.get(sid)
        if not cur or R <= 0:
            return
        N, T = s.tick, self.T
        inv = cur["usedShelfSpace"]
        delivery_next = min(cur["shelfCapacity"] - inv, self.delivering_qty(s.contracts, sid, N + 1))
        stock_next = inv + delivery_next
        if stock_next <= 0:
            self.set_price(sid, math.ceil(R) + 1, name)  # n-avem marfă: nimeni să nu vrea să cumpere
            return
        pool = s.pool(name, cfg.dpc)
        ticks_left = T - N
        # Ce valorează o unitate nevândută: costul de înlocuire, iar în ultimul tick doar
        # cât se numără la scor (cel mai mic preț de furnizor).
        unit_value = self.plan_unit_cost() if ticks_left > 1 else self.min_listed()
        unit_value = min(unit_value, R - 1)
        p = best_price(pool, R, unit_value, stock=stock_next)
        # Puțin sub media concurenței -> rating mai bun -> mai mulți clienți.
        avg = self.zone_avg.get(sid)
        if cfg.undercut > 0 and avg and ticks_left > max(5, T // 10):
            cand = math.floor(avg * (1 - cfg.undercut))
            if unit_value + 2 <= cand < p and willing(pool, cand, R) <= stock_next:
                p = cand
        self.set_price(sid, p, name)

    def supply_store(self, sid: int, name: str, cash: int) -> int:
        """Semnează contracte ca să acopere cererea estimată. Întoarce cât a cheltuit."""
        s, cfg = self.s, self.cfg
        cur = s.market.get(sid)
        if not cur:
            return 0
        N, T = s.tick, self.T
        duration = min(self.planned_duration(), T - N)  # se termină cel târziu la finalul jocului
        if duration < 2:
            return 0  # un contract nou n-ar mai apuca să livreze
        R = self.R()
        pool = s.pool(name, cfg.dpc)
        c_plan = self.plan_unit_cost()
        p_plan = best_price(pool, R, c_plan)
        base = willing(pool, p_plan, R)
        target = min(cur["shelfCapacity"], math.ceil(base * (1 + cfg.supply_buffer)))

        # Ce vom avea oricum la tick-ul N+2 (primul la care poate livra un contract nou)
        cover = sum(c["quantityPerTick"] for c in s.contracts.values()
                    if c["storeId"] == sid and c["endTick"] >= N + 2)
        inv = cur["usedShelfSpace"]
        stock_next = inv + min(cur["shelfCapacity"] - inv, self.delivering_qty(s.contracts, sid, N + 1))
        price_now = self.current_price.get(sid, p_plan)
        leftover = max(0, stock_next - willing(pool, price_now, R))
        need = target - cover - max(0, leftover - int(base * cfg.supply_buffer))
        min_qty = max(3, int(base * 0.1))
        if need < min_qty:
            return 0

        spent = 0
        queued_by_sup: dict[int, int] = {}
        for c in s.contracts.values():
            if c["status"] == "QUEUED":
                queued_by_sup[c["supplierId"]] = queued_by_sup.get(c["supplierId"], 0) + c["quantityPerTick"]
        cheapest = self.min_listed()
        for sup in sorted(s.suppliers, key=lambda x: x["pricePerUnit"]):
            if need < min_qty:
                break
            if self.congested.get(sup["id"], -1) > N:
                continue
            free = sup["capacityPerTick"] - sup["usedCapacity"] - queued_by_sup.get(sup["id"], 0)
            if free < min_qty:
                continue
            qty = min(need, free)
            # +1 la prețul listat ne pune înaintea celor care oferă exact prețul listat.
            premium = 1 if (sup["pricePerUnit"] == cheapest or free < sup["capacityPerTick"] // 2) else 0
            offered = sup["pricePerUnit"] + premium
            d = duration
            budget = cash - spent
            if offered * qty * d > budget:
                d = max(2, min(d, budget // max(1, offered * qty)))
                if offered * qty * d > budget:
                    qty = budget // (offered * d)
            if qty < min_qty:
                log.info("Nu mai avem cash pentru marfă la %s", name)
                break
            try:
                self.c.submit_contract(sup["id"], sid, qty, offered, d)
                cost = offered * qty * d
                spent += cost
                need -= qty
                queued_by_sup[sup["id"]] = queued_by_sup.get(sup["id"], 0) + qty
                log.info("CONTRACT %s <- %s: %d/tick × %d ticks la %d (cost %d)",
                         name, sup["name"], qty, d, offered, cost)
            except ApiError as e:
                log.warning("contract respins la %s: %s", sup["name"], e.message)
                if "Insufficient balance" in e.message:
                    break
        return spent

    def log_status(self, stores):
        s = self.s
        parts = []
        for sid, name in stores:
            m = s.market.get(sid) or {}
            avg = self.zone_avg.get(sid)
            parts.append(f"{name}: preț {self.current_price.get(sid)} stoc {m.get('usedShelfSpace')} "
                         f"vândut {self.sold.get(sid, '-')} rating {m.get('rating', 0):.3f}"
                         + (f" media~{avg:.1f}" if avg else ""))
        log.info("tick %d/%d | cash %d | scor %d | %s", s.tick, self.T, s.balance, s.score, " | ".join(parts))
