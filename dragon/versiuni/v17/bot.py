"""Botul „Dragon” pentru Spice Rush — combină toate strategiile:

  Bot 1 Dinamicul  -> strategies/pricing.py   (prețuri dinamice, scut, market-clearing, lichidare)
  Bot 2 Rechinul   -> strategies/supply.py    (contracte înlănțuite, supralicitare, orizont)
  Bot 3 Sniper     -> strategies/auction.py   (evaluare magazine, buget, sniping)
  Bot 5 Spionul    -> strategies/spy.py       (deducții din ratingurile publice)
  Bot 6 Strategul  -> strategies/mpc.py       (simulare 5 pași înainte)
  Bot 4 Antrenorul -> trainer/                (offline, optimizează parametrii din config.py)

Rulare:
    python bot.py --api-key alpha-key-0000000100000000000000 --playing-ticks 50
    python bot.py --server https://SERVER --api-key CHEIA --playing-ticks N --params best_params.json --loop
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
import threading
import time
from queue import Empty, Queue

import model as M
from client import ApiError, Client
from config import Params
from state import GameState
from strategies.auction import AuctionSniper
from strategies.common import Ctx
from strategies.mpc import MPC
from strategies.pricing import Pricer
from strategies.spy import Spy
from strategies.supply import SupplyManager

log = logging.getLogger("bot")

DECISION_TIMEOUT = 0.20   # după un tick așteptăm market + contracts cel mult atât


class DragonBot:
    def __init__(self, client: Client, params: Params, gp: M.GameParams, memory_path: str | None = None,
                 csv_path: str | None = None):
        self.c = client
        self.memory_path = memory_path
        self.memory_saved = False
        self.adapted_keys: set[str] = set()              # v16: parametri corectați de memorie (au prioritate)
        self.strategy: str | None = None                 # v16: strategia aleasă după hartă în runda asta
        self.csv_path = csv_path
        self.csv_file = None
        self.p = params
        self.s = GameState()
        self.ctx = Ctx(self.s, params, gp)
        self.spy = Spy(self.ctx) if params.spy_enabled else None
        self.ctx.spy = self.spy
        self.pricer = Pricer(self.ctx)
        self.mpc = MPC(self.ctx, self.pricer)
        self.pricer.mpc = self.mpc
        self.supply = SupplyManager(self.ctx, client)
        self.sniper = AuctionSniper(self.ctx, client)
        self.ctx.supply = self.supply              # v6: costul marginal real al mărfii
        self.cash_after_auction = None
        self.stockout_ticks = 0                    # v8: tick-uri × magazine cu raftul gol (pentru adaptare)
        self.store_ticks = 0
        self.decided_tick = -1
        self.map_loaded = False
        self.shelves_loaded = False
        self.parked: set[int] = set()
        self.played = False
        self.last_lb = 0.0
        self.load_memory()

    # -------------------------------------------------------------- memorie între runde
    def load_memory(self):
        """Prețul pieței văzut la licitația din runda trecută (aceiași rivali) -> estimarea a priori."""
        if not self.memory_path or not os.path.exists(self.memory_path):
            return
        try:
            with open(self.memory_path, encoding="utf-8") as f:
                mem = json.load(f)
            ratio = mem.get("price_ratio")
            same_server = mem.get("server") == self.c.server     # testele de acasă nu influențează concursul
            if ratio is not None and same_server and time.time() - float(mem.get("time", 0)) < 12 * 3600:
                w = self.p.memory_weight
                old = self.p.price_ratio_prior
                # v9: nu coborâm sub jumătate din estimarea implicită — o rundă cu rivali pasivi (care n-au
                # licitat) nu trebuie să ne învețe să fim zgârciți cu rivali reali
                self.p.price_ratio_prior = max(0.5 * old, (1 - w) * old + w * float(ratio))
                log.info("Memorie din runda trecută: piața a plătit ~%.0f%% din valoare -> estimare %.2f (era %.2f)",
                         100 * float(ratio), self.p.price_ratio_prior, old)
            if same_server and time.time() - float(mem.get("time", 0)) < 12 * 3600:
                self.adapt_from_memory(mem)
            rb = mem.get("rival_target_bids") or {}
            if rb and same_server and time.time() - float(mem.get("time", 0)) < 12 * 3600:
                # v6: cât au oferit rivalii pe ținte în runda trecută -> pornim de la asta
                # v9: memoria rămâne separată de ce vedem în meciul curent (contează mai puțin)
                self.sniper.mem_target_max = max(int(v) for v in rb.values())
                log.info("Memorie: în runda trecută rivalii au oferit pe ținte până la %d", self.sniper.mem_target_max)
            po = mem.get("price_obs") or []
            if po and same_server:
                # v11: prețurile pe rang din runda trecută + marja cu care ne-au depășit cei de după noi
                self.sniper.mem_price_obs = [(float(a), int(b)) for a, b in po]
                self.sniper.mem_snipe_margin = float(mem.get("snipe_margin") or 0.0)
                # v17: întârzierea ofertei finale NU se mai moștenește din runda trecută (pornim mereu de la 90 ms)
                log.info("Memorie: %d prețuri pe rang, marja anti-snipe %.0f", len(po), self.sniper.mem_snipe_margin)
        except Exception as e:
            log.debug("memorie ilizibilă: %s", e)

    def save_memory(self):
        if self.memory_saved or not self.memory_path:
            return
        self.memory_saved = True
        try:
            summary = self.sniper.market_summary()
            if summary.get("price_ratio") is None:
                return
            summary["time"] = time.time()
            summary["server"] = self.c.server
            old_mem = self._read_memory()
            if old_mem.get("server") == self.c.server:      # v8: păstrăm reglajele și istoricul rundelor
                for k in ("tuned", "history", "accounting"):
                    if k in old_mem:
                        summary.setdefault(k, old_mem[k])
            with open(self.memory_path, "w", encoding="utf-8") as f:
                json.dump(summary, f, indent=2)
            log.info("Memorie salvată: piața a plătit ~%.0f%% din valoare (%d runde)",
                     100 * summary["price_ratio"], summary["rounds"])
        except Exception as e:
            log.debug("nu am putut salva memoria: %s", e)

    # -------------------------------------------------------------- v8: adaptare între cele 3 runde
    TUNABLE = ("supply_buffer", "ladder_base_frac", "expensive_margin_min", "poor_wait", "cancel_patience", "grab_frac")

    def _read_memory(self) -> dict:
        try:
            if self.memory_path and os.path.exists(self.memory_path):
                with open(self.memory_path, encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return {}

    # ------------------------------------------------------------------ v16: strategia după hartă
    STRATEGII = ("standard", "top-urias", "furnizori")

    def map_features(self) -> dict | None:
        """Măsurătorile hărții, din ce vede botul în lobby (zonele cu storeIds, populații, furnizori)."""
        s = self.s
        if not s.stores or not s.zones or not s.suppliers or not getattr(s, "zone_ids_known", False):
            return None
        pop = {z: float(v.get("pop") or 0) for z, v in s.zones.items()}
        members: dict[str, int] = {}
        for st in s.stores.values():
            for z in st.get("zones") or []:
                members[z] = members.get(z, 0) + 1
        demand = sorted((sum(pop.get(z, 0) / max(1, members.get(z, 1)) for z in st.get("zones") or [])
                         for st in s.stores.values()), reverse=True)
        if not demand or sum(pop.values()) <= 0:
            return None
        d5 = demand[min(4, len(demand) - 1)]
        cap = sum(float(x.get("capacityPerTick") or 0) for x in s.suppliers)
        return {"top_ratio": demand[0] / d5 if d5 > 0 else 0.0,
                "supply_ratio": cap / (self.ctx.gp.demand_per_customer * sum(pop.values()))}

    def leading_overall(self) -> bool | None:
        """Conducem în suma rundelor de până acum? (din clasamentele salvate în memorie)."""
        try:
            rounds = [r["lb"] for r in ((self._read_memory() or {}).get("rounds_lb") or [])
                      if time.time() - float(r.get("time", 0)) < 6 * 3600][-2:]
        except Exception:
            return None
        if not rounds:
            return None
        tot: dict[str, int] = {}
        for lb in rounds:
            for team, sc in lb.items():
                tot[team] = tot.get(team, 0) + int(sc)
        me = tot.get(self.s.team_name)
        if me is None:
            return None
        return me >= max(v for t, v in tot.items() if t != self.s.team_name) if len(tot) > 1 else True

    def _preset_params(self, name: str) -> dict:
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.path.dirname(os.path.dirname(here))
        for path in (os.path.join(root, "trainer", "presets", "optimizat", f"{name}.json"),   # antrenate
                     os.path.join(here, "presets", f"{name}.json")):                           # incluse
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    return (json.load(f).get("params") or {}), path
        return {}, "-"

    def select_strategy(self):
        if getattr(self, "strategy", None) is not None or not self.p.sel_enabled:
            return
        f = self.map_features()
        if f is None:
            return
        p = self.p
        if f["supply_ratio"] < p.sel_supply_max:
            name, why = "furnizori", f"marfă puțină: marfă/cerere {f['supply_ratio']:.2f} < {p.sel_supply_max}"
        elif f["top_ratio"] >= p.sel_top_min:
            name, why = "top-urias", f"magazin dominant: cel mai bun / al 5-lea = {f['top_ratio']:.2f} >= {p.sel_top_min}"
        else:
            name, why = "standard", (f"hartă obișnuită (marfă/cerere {f['supply_ratio']:.2f}, "
                                     f"top {f['top_ratio']:.2f})")
        lead = self.leading_overall()
        n_prev = len([r for r in ((self._read_memory() or {}).get("rounds_lb") or [])
                      if time.time() - float(r.get("time", 0)) < 6 * 3600])
        if name != "standard" and lead and n_prev >= 2 and p.sel_safe_when_leading:
            why += " — dar conducem după 2 runde -> jucăm sigur (standard)"
            name = "standard"
        params, path = self._preset_params(name)
        skipped = []
        for k, v in params.items():
            if not hasattr(p, k):
                continue
            if self.adapted_keys and k in self.adapted_keys:
                skipped.append(k)                         # ce a corectat memoria rundei trecute rămâne
                continue
            cur = getattr(p, k)
            setattr(p, k, type(cur)(v) if not isinstance(cur, bool) else bool(v))
        self.strategy = name
        self.sniper._vkey = None                          # valorile magazinelor se recalculează
        log.info("STRATEGIE: %s — %s [%d parametri din %s%s]", name, why, len(params), os.path.relpath(path)
                 if path != "-" else "-", f"; păstrate din memorie: {', '.join(skipped)}" if skipped else "")

    def adapt_from_memory(self, mem: dict):
        """Clasamentul final adună averea netă din toate cele 3 runde: o rundă proastă nu se mai recuperează.
        După fiecare rundă botul se uită la propria contabilitate și își corectează ce a mers prost:
        marfă aruncată -> stoc mai mic; rafturi goale -> stoc mai mare; marfă scumpă -> marjă cerută mai mare;
        anulări multe -> așteaptă mai mult; un singur magazin -> ia mai hotărât magazinele fără ofertă."""
        p = self.p
        for k, v in (mem.get("tuned") or {}).items():
            if k in self.TUNABLE:
                setattr(p, k, type(getattr(p, k))(v))
                self.adapted_keys.add(k)
        a = mem.get("accounting")
        if not a or a.get("applied"):
            return
        units = max(1, int(a.get("units") or 0))
        changes = []
        disc = float(a.get("discarded") or 0) / units
        so = float(a.get("stockout_ticks") or 0) / max(1, int(a.get("store_ticks") or 0))
        if disc > p.adapt_discard_max:
            p.supply_buffer = max(0.05, p.supply_buffer * 0.7)
            p.ladder_base_frac = max(0.5, p.ladder_base_frac - 0.1)
            changes.append(f"marfă aruncată {100 * disc:.1f}% -> buffer {p.supply_buffer:.2f}, bază {p.ladder_base_frac:.2f}")
        elif so > p.adapt_stockout_max:
            p.supply_buffer = min(0.35, p.supply_buffer + 0.07)
            changes.append(f"raft gol {100 * so:.0f}% din tick-uri -> buffer {p.supply_buffer:.2f}")
        ml = float(a.get("min_listed") or 0)
        cost_unit = float(a.get("goods_spent") or 0) / units
        if ml > 0 and cost_unit > p.adapt_cost_ratio * ml:
            p.expensive_margin_min = min(1.6, p.expensive_margin_min + 0.1)
            changes.append(f"cost {cost_unit:.1f}/unitate -> marjă cerută la furnizori scumpi {p.expensive_margin_min:.2f}")
        rev = max(1.0, float(a.get("revenue") or 0))
        if float(a.get("cancel_loss") or 0) / rev > p.adapt_cancel_max:
            p.poor_wait = min(6, p.poor_wait + 1)
            p.cancel_patience = min(2.0, p.cancel_patience + 0.25)
            changes.append(f"pierderi din anulări -> așteptăm mai mult (poor_wait {p.poor_wait}, "
                           f"cancel_patience {p.cancel_patience:.2f})")
        if int(a.get("stores") or 2) < 2:
            p.grab_frac = min(0.12, p.grab_frac * 1.5)
            changes.append(f"un singur magazin -> grab_frac {p.grab_frac:.2f}")
        for c in changes:
            log.info("Adaptare după runda trecută: %s", c)
        if not changes:
            log.info("Adaptare după runda trecută: nimic de corectat")

    def save_round_result(self):
        """v8: contabilitatea rundei + reglajele curente, pentru runda următoare (același server)."""
        if not self.memory_path:
            return
        try:
            mem = self._read_memory()
            if mem.get("server") != self.c.server:
                mem = {"server": self.c.server}
            sp, su = self.spy, self.supply
            acc = {"units": sp.units_sold if sp else 0, "revenue": sp.revenue if sp else 0,
                   "discarded": sp.discarded if sp else 0, "goods_spent": su.goods_spent,
                   "cancel_loss": su.cancel_loss, "stockout_ticks": self.stockout_ticks,
                   "store_ticks": self.store_ticks, "min_listed": self.s.min_listed(),
                   "stores": len(self.s.my_store_ids()), "score": self.s.score}
            mem["accounting"] = acc
            mem["tuned"] = {k: getattr(self.p, k) for k in self.TUNABLE}
            mem.setdefault("history", []).append({"time": time.time(), "score": self.s.score})
            lb = {e.get("teamName"): int(e.get("score") or 0) for e in (self.s.leaderboard or []) if e.get("teamName")}
            if lb:
                mem.setdefault("rounds_lb", []).append({"time": time.time(), "lb": lb})   # v16: „conducem?”
            mem["time"] = time.time()
            with open(self.memory_path, "w", encoding="utf-8") as f:
                json.dump(mem, f, indent=2)
            log.info("Rezultatul rundei salvat pentru runda următoare (scor %d)", self.s.score)
        except Exception as e:
            log.debug("nu am putut salva rezultatul rundei: %s", e)

    def log_accounting(self):
        """v6: unde s-au dus banii — ca să vedem după fiecare meci ce trebuie îmbunătățit."""
        try:
            start = int((self.s.auction_settings or {}).get("startingBalance") or 100_000)
            auction = start - (self.cash_after_auction if self.cash_after_auction is not None else start)
            sp, su = self.spy, self.supply
            rev = sp.revenue if sp else 0
            units = sp.units_sold if sp else 0
            log.info("CONTABILITATE | licitație %d | vânzări %d (%d unități, preț mediu %.1f) | marfă cumpărată %d "
                     "(%.2f / unitate vândută) | anulări %d (pierdere ~%d) | marfă aruncată %d unități | "
                     "marjă brută %.0f%%",
                     auction, rev, units, rev / max(1, units), su.goods_spent, su.goods_spent / max(1, units),
                     su.n_cancel, su.cancel_loss, sp.discarded if sp else 0,
                     100 * (rev - su.goods_spent) / max(1, rev))
        except Exception as e:
            log.debug("contabilitate: %s", e)

    def refresh_leaderboard(self):
        """Soldurile tuturor echipelor: în licitație nu vin evenimente tick, deci le citim noi."""
        try:
            self.s.apply_leaderboard(self.c.leaderboard())
        except ApiError as e:
            log.debug("GET /leaderboard: %s", e)

    def write_csv(self, decisions: dict):
        if not self.csv_path:
            return
        try:
            new = self.csv_file is None
            if new:
                self.csv_file = open(self.csv_path, "a", newline="", encoding="utf-8")
                self.csv_writer = csv.writer(self.csv_file)
                if self.csv_file.tell() == 0:
                    self.csv_writer.writerow(["tick", "store", "price", "stock_now", "stock_next", "exp_sold",
                                              "q_target", "rating", "zone_avg_est", "cash", "score", "reason"])
            s = self.s
            for sid, d in decisions.items():
                m = s.market.get(sid) or {}
                zones = s.stores.get(sid, {}).get("zones") or []
                avgs = [self.spy.zone_avg[z] for z in zones if self.spy and z in self.spy.zone_avg]
                self.csv_writer.writerow([s.tick, s.stores[sid]["name"], d.price, m.get("usedShelfSpace"), d.stock,
                                          d.exp_sold, d.q_ss, round(float(m.get("rating") or 0), 4),
                                          round(sum(avgs) / len(avgs), 2) if avgs else "", s.balance, s.score, d.reason])
            self.csv_file.flush()
        except Exception as e:
            log.debug("csv: %s", e)

    # -------------------------------------------------------------- citiri
    def refresh_world(self, full: bool = False):
        s = self.s
        try:
            s.apply_game_state(self.c.game_state())
            me = self.c.me()
            s.team_name = me["teamName"]
            s.balance = int(me["balance"])
        except ApiError as e:
            log.warning("citire stare eșuată: %s", e)
            return
        if full or not s.suppliers:
            try:
                s.suppliers = self.c.suppliers() or s.suppliers
            except ApiError as e:
                log.warning("GET /suppliers: %s", e)
        if not self.map_loaded:
            try:
                s.apply_map(self.c.game_map())
                self.map_loaded = True
            except ApiError as e:
                log.info("fără date de hartă: %s", e)
        if not self.shelves_loaded and s.stores:
            for sid, st in list(s.stores.items()):
                if not st.get("shelf"):
                    try:
                        s.apply_store_detail(self.c.store(sid))
                    except ApiError:
                        pass
            self.shelves_loaded = True

    def set_price(self, sid: int, price: int, why: str = ""):
        price = max(1, int(price))
        if self.s.current_price.get(sid) == price:
            return
        try:
            self.c.set_price(sid, price)
            self.s.current_price[sid] = price
            log.debug("preț mag.%d -> %d (%s)", sid, price, why)
        except ApiError as e:
            log.warning("setare preț %d eșuată: %s", sid, e.message)

    def park_new_stores(self):
        """Magazin nou câștigat: scutul imediat (fără preț marfa s-ar da gratis; stocul e 0 oricum)."""
        if self.ctx.R <= 0:
            return
        for sid in self.s.my_store_ids():
            if sid not in self.parked:
                self.parked.add(sid)
                log.info("Am câștigat magazinul %s (id %d) -> preț scut %d",
                         self.s.stores.get(sid, {}).get("name"), sid, self.ctx.shield)
                self.set_price(sid, self.ctx.shield, "scut")

    def ensure_market(self):
        """La tick 0 nu există încă evenimentul market: îl construim (raft gol)."""
        for sid in self.s.my_store_ids():
            if sid not in self.s.market:
                st = self.s.stores[sid]
                self.s.market[sid] = {"storeId": sid, "storeName": st["name"], "rating": st.get("rating", 3.0),
                                      "shelfCapacity": int(st.get("shelf") or 0), "usedShelfSpace": 0}

    # -------------------------------------------------------------- PLAYING
    def playing_step(self):
        s, ctx = self.s, self.ctx
        t0 = time.perf_counter()
        stores = s.my_store_ids()
        if not stores:
            return
        self.ensure_market()
        self.save_memory()                      # licitația s-a terminat: păstrăm ce am învățat
        try:
            s.suppliers = self.c.suppliers() or s.suppliers
        except ApiError as e:
            log.debug("GET /suppliers: %s", e)
        if not self.supply.probed:
            self.supply.probe_max_duration(stores[0])
        if self.cash_after_auction is None:
            self.cash_after_auction = s.balance
        # v6: zonele țintelor luate de rivali (pentru opțiunea de război de rating)
        tz: set[str] = set()
        for x in (self.sniper.targets or ()):
            ow = (s.stores.get(x) or {}).get("owner")
            if ow and ow != s.team_name:
                tz |= set(s.stores[x].get("zones") or [])
        ctx.rival_target_zones = tz
        if self.spy:
            self.spy.update()
        self.supply.cancel_stuck()
        decisions = {}
        for sid in stores:
            dec = self.pricer.decide(sid)
            if dec is None:
                continue
            decisions[sid] = dec
            self.set_price(sid, dec.price, dec.reason)
        # v4: cash-ul se împarte între magazine după profitul lor pe tick (nu primul ia tot):
        # magazinul mare nu mai rămâne fără marfă cât timp cel mic își umple raftul cu contracte lungi
        remaining = s.balance
        c_unit = ctx.replacement_cost()
        w = {sid: max(1.0, d.q_ss * max(0.5, max(d.p_ss, d.p_sale or 0) - c_unit)) for sid, d in decisions.items()}
        left_w = sum(w.values())
        for sid in sorted(w, key=lambda x: -w[x]):
            share = int(remaining * w[sid] / max(1e-9, left_w))
            left_w -= w[sid]
            remaining -= self.supply.plan_store(sid, decisions[sid], max(0, share))
        for d in decisions.values():
            self.store_ticks += 1
            if d.stock <= 0 and d.q_ss > 0:
                self.stockout_ticks += 1
        self.write_csv(decisions)
        ms = (time.perf_counter() - t0) * 1000
        parts = []
        for sid in stores:
            m, d = s.market.get(sid) or {}, decisions.get(sid)
            parts.append(f"{s.stores[sid]['name'][:18]}: p={s.current_price.get(sid)} stoc={m.get('usedShelfSpace')}"
                         f"->{d.stock if d else '-'} vând~{d.exp_sold if d else '-'} q*={d.q_ss if d else '-'}"
                         f" r={float(m.get('rating') or 0):.3f} [{d.reason if d else ''}]")
        log.info("t=%d/%d cash=%d scor=%d | %s | %.0f ms", s.tick, ctx.T, s.balance, s.score, " | ".join(parts), ms)
        if self.spy and s.tick % 10 == 0:
            log.info("spion: %s", self.spy.summary())

    # -------------------------------------------------------------- bucla
    def run(self) -> bool:
        """Joacă un joc complet. Întoarce True dacă jocul s-a terminat normal."""
        s = self.s
        self.refresh_world(full=True)
        log.info("Echipa %s | faza %s | cash %d | %d magazine, %d zone, %d furnizori | R=%.2f scut=%d | T=%d",
                 s.team_name, s.phase, s.balance, len(s.stores), len(s.zones), len(s.suppliers),
                 self.ctx.R, self.ctx.shield, self.ctx.T)
        if not self.ctx.gp.playing_ticks:
            log.warning("--playing-ticks nu e dat: durata jocului se deduce din limita contractelor (aproximativ)")
        events: Queue = Queue()
        stop = threading.Event()
        self.c.start_stream(events, stop)
        last_refresh = 0.0
        fast_poll_until = 0.0
        try:
            while True:
                try:
                    name, data, recv = events.get(timeout=0.01)
                    while True:
                        if name == "connected":
                            self.refresh_world(full=True)
                        else:
                            s.on_event(name, data, recv)
                            if name == "auction" and data.get("status") == "CLOSED":
                                last_refresh = 0.0
                                self.last_lb = 0.0          # soldurile s-au schimbat (câștigătorul a plătit)
                                n_rounds = len(s.stores)
                                if n_rounds and len(s.closed_rounds) >= n_rounds:
                                    fast_poll_until = time.monotonic() + 5.0   # PLAYING începe acum
                        name, data, recv = events.get_nowait()
                except Empty:
                    pass

                now = time.monotonic()
                if s.phase in ("LOBBY", "AUCTION", "PLAYING"):
                    self.played = True
                if s.phase == "FINISHED":
                    if not self.played:
                        if now - last_refresh > 2.0:
                            last_refresh = now
                            self.refresh_world()
                        continue
                    log.info("JOC TERMINAT. Scor final %d, cash %d", s.score, s.balance)
                    self.log_accounting()
                    self.save_round_result()
                    for i, e in enumerate(s.leaderboard[:25], 1):
                        mark = " <== noi" if e.get("teamName") == s.team_name else ""
                        log.info("  %2d. %-24s scor %d%s", i, e.get("teamName"), int(e.get("score") or 0), mark)
                    return True

                if s.phase in ("LOBBY", "AUCTION"):
                    period = 0.1 if now < fast_poll_until else (0.7 if s.phase == "AUCTION" else 2.0)
                    if now - last_refresh > period:
                        last_refresh = now
                        prev = s.phase
                        self.refresh_world()
                        if s.phase == "PLAYING" and prev != "PLAYING":
                            log.info("PLAYING a început (tick %d) — contracte imediat", s.tick)
                            s.tick_wall = 0.0
                            self.decided_tick = s.tick - 1
                    self.select_strategy()               # v16: strategia după hartă (o dată pe rundă)
                    if s.phase == "AUCTION":
                        if now - self.last_lb > 1.0:
                            self.last_lb = now
                            self.refresh_leaderboard()
                        self.sniper.log_values()
                        self.sniper.step()

                if s.my_store_ids() and (s.phase == "AUCTION" or s.tick == 0):
                    self.park_new_stores()          # în joc, prețul îl pune direct modulul de prețuri

                if s.phase == "PLAYING" and self.decided_tick != s.tick:
                    fresh = s.market_tick == s.tick and s.contracts_tick == s.tick
                    if fresh or s.tick == 0 or now - s.tick_wall >= DECISION_TIMEOUT:
                        self.decided_tick = s.tick
                        try:
                            self.playing_step()
                        except Exception:
                            log.exception("eroare în playing_step")
        except KeyboardInterrupt:
            log.info("Oprit de utilizator")
            return False
        finally:
            stop.set()


def main():
    ap = argparse.ArgumentParser(description="Botul Dragon pentru Spice Rush")
    ap.add_argument("--server", default="http://localhost:8080")
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--playing-ticks", type=int, default=500,
                    help="durata jocului în tick-uri (de la organizatori; concurs ~500). IMPORTANT")
    ap.add_argument("--params", default=None, help="JSON cu parametri (ex. de la trainer)")
    ap.add_argument("--loop", action="store_true", help="după FINISHED așteaptă următorul joc (cele 3 runde)")
    ap.add_argument("--no-mpc", action="store_true")
    ap.add_argument("--log-level", default="INFO")
    ap.add_argument("--log-file", default=None)
    ap.add_argument("--memory", default="dragon_memory.json",
                    help="fișier cu ce am învățat la licitația din runda trecută ('' = dezactivat)")
    ap.add_argument("--csv", default=None, help="scrie un rând pe tick și magazin (analiză după meci)")
    # setări de joc (doar dacă organizatorii le schimbă față de default)
    ap.add_argument("--demand-per-customer", type=float, default=1.5)
    ap.add_argument("--elasticity-k", type=float, default=3.0)
    ap.add_argument("--fulfillment-target", type=float, default=0.8)
    ap.add_argument("--fulfillment-reward", type=float, default=0.02)
    ap.add_argument("--stockout-penalty", type=float, default=0.05)
    ap.add_argument("--rating-delta-scale", type=float, default=0.05)
    ap.add_argument("--cancel-penalty-pct", type=int, default=20)
    ap.add_argument("--max-contract-fraction", type=float, default=0.1)
    args = ap.parse_args()

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    handlers = [logging.StreamHandler()]
    if args.log_file:
        handlers.append(logging.FileHandler(args.log_file, encoding="utf-8"))
    logging.basicConfig(level=args.log_level.upper(), handlers=handlers,
                        format="%(asctime)s.%(msecs)03d %(levelname)-5s %(name)s: %(message)s", datefmt="%H:%M:%S")

    params = Params.load(args.params)
    if args.no_mpc:
        params.mpc_enabled = False
    gp = M.GameParams(playing_ticks=args.playing_ticks, demand_per_customer=args.demand_per_customer,
                      elasticity_k=args.elasticity_k, fulfillment_target=args.fulfillment_target,
                      fulfillment_reward=args.fulfillment_reward, stockout_penalty=args.stockout_penalty,
                      rating_delta_scale=args.rating_delta_scale, cancel_penalty_pct=args.cancel_penalty_pct,
                      max_contract_fraction=args.max_contract_fraction)
    while True:
        bot = DragonBot(Client(args.server, args.api_key), Params(**dict(params.__dict__)), gp,
                        memory_path=args.memory or None, csv_path=args.csv)
        finished = bot.run()
        if not (args.loop and finished):
            break
        log.info("Aștept următorul joc...")
        time.sleep(3)


if __name__ == "__main__":
    main()
