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
import logging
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
    def __init__(self, client: Client, params: Params, gp: M.GameParams):
        self.c = client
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
        self.decided_tick = -1
        self.map_loaded = False
        self.shelves_loaded = False
        self.parked: set[int] = set()
        self.played = False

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
        try:
            s.suppliers = self.c.suppliers() or s.suppliers
        except ApiError as e:
            log.debug("GET /suppliers: %s", e)
        if not self.supply.probed:
            self.supply.probe_max_duration(stores[0])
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
        cash = s.balance
        spent = 0
        for sid in stores:
            spent += self.supply.plan_store(sid, decisions.get(sid), cash - spent)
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
                    if s.phase == "AUCTION":
                        self.sniper.log_values()
                        self.sniper.step()

                if s.my_store_ids():
                    self.park_new_stores()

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
    ap.add_argument("--playing-ticks", type=int, default=0, help="durata jocului (de la organizatori). IMPORTANT")
    ap.add_argument("--params", default=None, help="JSON cu parametri (ex. de la trainer)")
    ap.add_argument("--loop", action="store_true", help="după FINISHED așteaptă următorul joc (cele 3 runde)")
    ap.add_argument("--no-mpc", action="store_true")
    ap.add_argument("--log-level", default="INFO")
    ap.add_argument("--log-file", default=None)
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
        bot = DragonBot(Client(args.server, args.api_key), params, gp)
        finished = bot.run()
        if not (args.loop and finished):
            break
        log.info("Aștept următorul joc...")
        time.sleep(3)


if __name__ == "__main__":
    main()
