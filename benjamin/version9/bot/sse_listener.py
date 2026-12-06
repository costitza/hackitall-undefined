import json
import logging
import math
import random
import threading
import time
import traceback

from bot.api_client import GameAPI
from bot.supply_manager import SupplyManager
from bot.world_state import WorldState, core_backend, extract_inventory_qty

log = logging.getLogger("SSEListener")


def iter_sse_events(resp):
    """Pure-stdlib SSE line parser yielding (event_type, data_str) tuples."""
    event_type = "message"
    data_lines: list[str] = []

    while True:
        raw_line = resp.readline()
        if not raw_line:
            if data_lines:
                yield event_type, "\n".join(data_lines)
            break
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if data_lines:
                yield event_type, "\n".join(data_lines)
            event_type = "message"
            data_lines = []
            continue
        if line.startswith(":"):
            continue
        if ":" in line:
            field, val = line.split(":", 1)
            if val.startswith(" "):
                val = val[1:]
        else:
            field, val = line, ""

        if field == "event":
            event_type = val
        elif field == "data":
            data_lines.append(val)


def measure_rtt_p90_ms(api: GameAPI, samples_count: int = 3) -> float:
    samples = []
    for _ in range(samples_count):
        t0 = time.perf_counter()
        try:
            api.get_game_state()
            samples.append((time.perf_counter() - t0) * 1000.0)
        except Exception:
            pass
    if not samples:
        return 25.0
    samples.sort()
    idx = min(len(samples) - 1, max(0, int(0.9 * len(samples)) - 1))
    return samples[idx]


class SSEListener:
    def __init__(
        self,
        api: GameAPI,
        world: WorldState,
        time_budget_ratio: float = 0.35,
        horizon: int = 12,
        beam_width: int = 48,
    ):
        self.api = api
        self.world = world
        self.time_budget_ratio = time_budget_ratio
        self.horizon = horizon
        self.beam_width = beam_width
        self.lock = threading.Lock()
        self._rtt_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._acted_tick0 = False
        self._pending_tick: int | None = None
        self._pending_since: float = 0.0
        self._got_market = False
        self._got_contracts = False
        self._seen_auction_rounds: set[int] = set()
        self._rtt_p90_ms: float | None = None
        self._last_bid_ts = 0.0
        self._rng = random.Random()
        self._trade_wakeup = threading.Event()
        self._pending_auction_sync = False
        self.supply_manager = SupplyManager(api, world, world_lock=self.lock)

    def _reset_for_new_game_locked(self):
        self.world.stores.clear()
        self.world.contracts.clear()
        self.world.open_auctions.clear()
        self.world.tick = 0
        self.world.last_spend_tick = -1
        self.world.clock_offset_ms = 0.0
        self.world._clock_samples_ms.clear()
        if hasattr(self.api, "_date_offset_samples"):
            self.api._date_offset_samples.clear()
        self._acted_tick0 = False
        self._pending_tick = None
        self.world._seen_round_npvs.clear()

    def _ensure_rtt_measured(self):
        if self._rtt_p90_ms is not None:
            return
        with self._rtt_lock:
            if self._rtt_p90_ms is not None:
                return
            measured = min(1200.0, max(5.0, measure_rtt_p90_ms(self.api)))
            with self.lock:
                self._rtt_p90_ms = measured
                if self.world.clock_offset_ms == 0.0:
                    api_off = getattr(self.api, "last_server_offset_ms", None)
                    if isinstance(api_off, (int, float)):
                        self.world.add_clock_offset_sample(float(api_off))
                log.info(f"Measured RTT_p90={self._rtt_p90_ms:.1f} ms | clock_offset={self.world.clock_offset_ms:.1f} ms")

    def _run_auction_mc(self):
        with self.lock:
            if not self.world.open_auctions:
                return
        self._ensure_rtt_measured()

        bid_req: tuple[int, int] | None = None
        with self.lock:
            if not self.world.open_auctions:
                return
            live_rtt = getattr(self.api, "last_rtt_ms", None)
            if isinstance(live_rtt, (int, float)) and live_rtt > 0:
                clamped = min(1200.0, max(5.0, float(live_rtt)))
                alpha = 0.25 if clamped > self._rtt_p90_ms else 0.05
                self._rtt_p90_ms = (1.0 - alpha) * self._rtt_p90_ms + alpha * clamped
            if self.world.clock_offset_ms == 0.0:
                api_off = getattr(self.api, "last_server_offset_ms", None)
                if isinstance(api_off, (int, float)):
                    self.world.add_clock_offset_sample(float(api_off))

            cooldown = self.world.auction_settings.get("bidCooldownMs", 500) / 1000.0
            now_wall = time.time()
            rl_until = getattr(self.api, "bid_rate_limit_until", 0.0)
            if (isinstance(rl_until, (int, float)) and now_wall < rl_until) or (now_wall - self._last_bid_ts < cooldown + 0.03):
                return

            max_stores = int(self.world.auction_settings.get("maxStoresPerTeam", 2) or 2)
            rtt_pad = (self._rtt_p90_ms * 1.15 if self._rtt_p90_ms >= 120.0 else self._rtt_p90_ms) + self._rng.uniform(-15.0, 15.0)
            dec_raw = core_backend.solve_auction_mc_json(
                self.world.to_snapshot_json(),
                json.dumps(self.world.serialize_open_auctions()),
                self.world.observed_market_ratio,
                max_stores,
                max(5.0, rtt_pad),
                self.world.server_now_ms(),
                self.world.auction_cap_mult,
            )
            dec = json.loads(dec_raw)
            if not dec:
                return
            self.world._seen_round_npvs[dec["round_id"]] = (dec["max_bid"], dec["npv_estimate"])
            if dec.get("should_bid_now"):
                rid = dec["round_id"]
                offer = dec["offer_bid"]
                log.info(
                    f"[AUCTION-MC] Bid {offer} on round={rid} "
                    f"(cap={dec['max_bid']}, npv={dec['npv_estimate']:.0f}, ev_wait={dec['ev_wait']:.0f}, dnq={dec['anti_dnq']})"
                )
                self._last_bid_ts = time.time()
                bid_req = (rid, offer)
        if bid_req is not None:
            self.api.bid(bid_req[0], bid_req[1])

    def _run_joint_planner(self):
        with self.lock:
            if self.world.phase == "FINISHED" or not self.world.my_stores():
                return

        # Pass 1: Adaptive Supply Manager (unlocks world.lock around HTTP calls)
        self.supply_manager.step()

        price_updates: list[tuple[int, int, str, int, int, float, int, float]] = []
        with self.lock:
            if self.world.phase == "FINISHED" or not self.world.my_stores():
                return
            self.world.run_spy_fusion(force=False)
            budget_ms = max(25.0, self.time_budget_ratio * self.world.measured_tick_interval_ms)
            plan_raw = core_backend.solve_joint_plan_json(
                self.world.to_snapshot_json(),
                budget_ms,
                self.horizon,
                self.beam_width,
            )
            plan = json.loads(plan_raw)
            live_rtt_p = getattr(self.api, "last_rtt_ms", None)
            high_rtt_or_fast = (
                (isinstance(live_rtt_p, (int, float)) and live_rtt_p > 150.0)
                or self.world.measured_tick_interval_ms < 750.0
            )
            ceil_r_p = max(1, int(-(-self.world.reservation_price // 1)))
            ticks_left = max(0, self.world.playing_ticks - self.world.tick)
            cur_tick_snap = self.world.tick
            nodes_ev = plan.get("nodes_evaluated", 0)
            elapsed_ms = plan.get("elapsed_ms", 0.0)

            for pa in plan.get("prices", []):
                sid = pa["store_id"]
                new_p = int(pa["price"])
                st = self.world.stores.get(sid)
                if not st:
                    continue
                old_p = int(st.get("price") or 0)
                if new_p != old_p:
                    if (
                        high_rtt_or_fast
                        and ticks_left > 12
                        and 0 < old_p < ceil_r_p
                        and new_p < ceil_r_p
                        and abs(new_p - old_p) <= 1
                    ):
                        continue
                    price_updates.append(
                        (
                            sid,
                            new_p,
                            st["name"],
                            int(st.get("inventory", 0)),
                            int(st.get("shelfCapacity", 300)),
                            float(st.get("rating", 3.0)),
                            nodes_ev,
                            elapsed_ms,
                        )
                    )

        for sid, new_p, sname, inv, cap, rat, nodes_ev, elapsed_ms in price_updates:
            if self.world.phase == "FINISHED":
                return
            if self.api.set_price(sid, new_p):
                with self.lock:
                    if sid in self.world.stores:
                        self.world.stores[sid]["price"] = new_p
                log.info(
                    f"[TICK {cur_tick_snap}] Store '{sname}': price={new_p} | "
                    f"inv={inv}/{cap} | rating={rat:.3f} | "
                    f"nodes={nodes_ev} ({elapsed_ms:.1f}ms)"
                )
            elif getattr(self.api, "last_status", None) == 409:
                with self.lock:
                    self.world.phase = "FINISHED"
                return

    def _run_pending_trading(self):
        with self.lock:
            if self._pending_tick is None or self.world.phase != "PLAYING":
                return
            self._pending_tick = None
        self._run_joint_planner()

    def _sync_after_auction(self):
        try:
            bal = int(self.api.get_me().get("balance", self.world.balance))
            gs = self.api.get_game_state()
        except Exception:
            bal, gs = None, None
        with self.lock:
            if bal is not None:
                self.world.balance = bal
            if isinstance(gs, dict):
                self.world.update_from_game_state(gs, self.api)
        self._set_initial_auction_prices()

    def _timer_loop(self):
        while not self._stop_event.is_set():
            with self.lock:
                phase = self.world.phase
                tick_int_ms = self.world.measured_tick_interval_ms
            if phase == "PLAYING":
                self._trade_wakeup.wait(timeout=0.03)
                self._trade_wakeup.clear()
            else:
                time.sleep(0.02 if phase == "AUCTION" else 0.04)

            do_sync = False
            do_auction = False
            do_trade = False
            with self.lock:
                if self._pending_auction_sync:
                    self._pending_auction_sync = False
                    do_sync = True
                if self.world.phase == "AUCTION" and self.world.open_auctions:
                    do_auction = True
                elif self.world.phase == "PLAYING" and self._pending_tick is not None:
                    wait_ready_s = 0.065 if tick_int_ms < 750.0 else 0.08
                    ready = (self._got_market and self._got_contracts) or (
                        (time.monotonic() - self._pending_since) >= wait_ready_s
                    )
                    if ready:
                        do_trade = True

            if do_sync:
                try:
                    self._sync_after_auction()
                except Exception as e:
                    log.debug(f"Auction sync error: {e}")
            if do_auction:
                try:
                    self._run_auction_mc()
                except Exception as e:
                    log.debug(f"Auction timer error: {e}")
            if do_trade:
                try:
                    self._run_pending_trading()
                except Exception as e:
                    log.error(f"Trading timer error: {e}")

    def _set_initial_auction_prices(self):
        to_price: list[tuple[int, str, int]] = []
        with self.lock:
            # Park empty newly-won stores at ceil(R) shield so tick 1-2 before delivery takes zero stockout penalty
            init_p = max(1, int(math.ceil(self.world.reservation_price)))
            for st in self.world.my_stores():
                if st.get("price", 0) <= 0:
                    to_price.append((st["id"], st["name"], init_p))
        for sid, sname, init_p in to_price:
            if self.world.phase not in ("AUCTION", "PLAYING"):
                return
            if self.api.set_price(sid, init_p):
                with self.lock:
                    if sid in self.world.stores:
                        self.world.stores[sid]["price"] = init_p
                log.info(f"[AUCTION] Pre-priced newly won empty store '{sname}' at {init_p} (>R)")

    def run(self):
        threading.Thread(target=self._timer_loop, daemon=True).start()
        backoff = 1.0
        waited_finished = False
        try:
            while not self._stop_event.is_set():
                conn = None
                try:
                    with self.lock:
                        if waited_finished:
                            self._reset_for_new_game_locked()
                        self.world.load_initial(self.api)
                        if self.world.phase == "FINISHED":
                            if not waited_finished:
                                log.info(
                                    f"Connected '{self.world.team_name}' | Phase=FINISHED; keeping SSE stream open for next round..."
                                )
                                waited_finished = True
                        else:
                            waited_finished = False
                            log.info(
                                f"Connected '{self.world.team_name}' | Phase={self.world.phase} | "
                                f"Balance={self.world.balance} | R={self.world.reservation_price:.1f}"
                            )

                    self._ensure_rtt_measured()
                    conn, resp = self.api.open_sse_stream(timeout=60.0)
                    backoff = 1.0
                    for ev_type, ev_data in iter_sse_events(resp):
                        if not ev_data or ev_type == "heartbeat":
                            continue
                        data = json.loads(ev_data)
                        try:
                            if self._dispatch_event(ev_type, data):
                                return
                        except Exception as err:
                            log.error(f"Error handling '{ev_type}': {err}")
                            traceback.print_exc()
                except KeyboardInterrupt:
                    return
                except Exception as e:
                    log.error(f"SSE disconnected ({e}). Reconnecting in {backoff:.1f}s...")
                    time.sleep(backoff)
                    backoff = min(15.0, backoff * 1.5)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
        finally:
            self._stop_event.set()

    def _dispatch_event(self, event_type: str, data: dict) -> bool:
        finished = False
        entered_auction = False
        closed_sync_needed = False
        run_auction_now = False
        reset_from_finished = False

        with self.lock:
            if event_type == "tick":
                prev_phase = self.world.phase
                raw_tick = data.get("tick")
                if raw_tick is not None:
                    self.world.tick = int(raw_tick)
                self.world.phase = data.get("phase", self.world.phase)
                if prev_phase == "FINISHED" and self.world.phase in ("LOBBY", "AUCTION", "PLAYING"):
                    self._reset_for_new_game_locked()
                    reset_from_finished = True
                self.world.record_tick_arrival()
                leaderboard = data.get("leaderboard", [])
                if leaderboard:
                    self.world.update_leaderboard(leaderboard)

                if self.world.phase == "PLAYING":
                    if self.world.tick == 0:
                        self._acted_tick0 = True
                    self._pending_tick = self.world.tick
                    self._pending_since = time.monotonic()
                    self._got_market = False
                    self._got_contracts = False
                    if self.world.tick == 0:
                        self._got_market = True
                        self._got_contracts = True
                        self._trade_wakeup.set()
                elif self.world.phase == "FINISHED" and prev_phase != "FINISHED":
                    self._pending_tick = None
                    self._trade_wakeup.set()
                    finished = True

            elif event_type == "market":
                for st in data.get("stores", []):
                    sid = int(st.get("storeId") or st.get("id"))
                    if sid in self.world.stores:
                        self.world.stores[sid]["inventory"] = extract_inventory_qty(st.get("inventory", 0))
                        self.world.stores[sid]["rating"] = float(
                            st.get("rating", self.world.stores[sid]["rating"])
                        )
                if self.world.phase == "PLAYING" and self.world.tick == 0 and not self._acted_tick0:
                    self._acted_tick0 = True
                    self._pending_tick = 0
                    self._pending_since = time.monotonic()
                    self._got_market = True
                    self._got_contracts = True
                    self._trade_wakeup.set()
                elif self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_market = True
                    if self._got_contracts:
                        self._trade_wakeup.set()

            elif event_type == "contracts":
                self.world.reconcile_contracts_from_sse(
                    data.get("contracts", []),
                    data.get("expired", []),
                    data.get("cancelled", []),
                )
                if self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_contracts = True
                    if self._got_market:
                        self._trade_wakeup.set()

            elif event_type == "zone-stats":
                zones_list = data if isinstance(data, list) else data.get("zones", [])
                self.world.update_zone_stats(zones_list)

            elif event_type == "auction":
                if self.world.phase != "AUCTION":
                    if self.world.phase == "FINISHED":
                        self._reset_for_new_game_locked()
                    self.world.phase = "AUCTION"
                    entered_auction = True

                rid = int(data["roundId"])
                if data.get("status") == "CLOSED":
                    prev_auc = self.world.open_auctions.pop(rid, None)
                    ends_ms_c = int(data.get("endsAtEpochMs") or (prev_auc.get("endsAtEpochMs") if prev_auc else 0) or 0)
                    if ends_ms_c > 0:
                        self.world.record_auction_close_error(ends_ms_c, time.time() * 1000.0)
                    high = int(data.get("currentHighBid", 0) or 0)
                    if rid in self.world._seen_round_npvs and high > 0:
                        our_cap, npv_est = self.world._seen_round_npvs[rid]
                        if npv_est > 0:
                            ratio = max(0.20, min(1.15, high / npv_est))
                            self.world.observed_market_ratio = 0.7 * self.world.observed_market_ratio + 0.3 * ratio
                        if data.get("currentLeader") != self.world.team_name and high >= our_cap * 0.90:
                            self.world._auction_misses += 1
                    closed_sync_needed = True
                else:
                    ends_ms = int(data.get("endsAtEpochMs") or 0)
                    round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)
                    date_off = getattr(self.api, "last_server_offset_ms", None)
                    if (
                        ends_ms > 0
                        and rid not in self._seen_auction_rounds
                        and int(data.get("currentHighBid", 0)) <= 100
                    ):
                        self._seen_auction_rounds.add(rid)
                        rtt_est = getattr(self.api, "last_rtt_ms", None)
                        sse_lat_ms = (
                            min(150.0, max(15.0, 0.5 * float(rtt_est)))
                            if isinstance(rtt_est, (int, float)) and rtt_est > 0
                            else 40.0
                        )
                        sample_offset = (ends_ms - round_dur_s * 1000.0) - (time.time() * 1000.0 - sse_lat_ms)
                        if (
                            not isinstance(date_off, (int, float))
                            or abs(sample_offset - float(date_off)) < 3500.0
                            or abs(sample_offset) < 1500.0
                        ):
                            self.world.add_clock_offset_sample(sample_offset)
                        elif isinstance(date_off, (int, float)):
                            self.world.add_clock_offset_sample(float(date_off))
                    elif self.world.clock_offset_ms == 0.0 and isinstance(date_off, (int, float)):
                        self.world.add_clock_offset_sample(float(date_off))
                    self.world.open_auctions[rid] = data
                    run_auction_now = True

        if reset_from_finished:
            try:
                self.world.load_initial(self.api)
            except Exception:
                pass

        if finished:
            try:
                gs = self.api.get_game_state()
                with self.lock:
                    self.world.update_from_game_state(gs, self.api)
            except Exception:
                pass
            with self.lock:
                self.world.save_inter_round_memory()
                log.info(f"Game finished! NetWorth={self.world.net_worth} | Cash={self.world.balance}")
            return True

        if entered_auction:
            try:
                me = self.api.get_me()
                sups = self.api.get_suppliers()
                gs = self.api.get_game_state()
                with self.lock:
                    self.world.balance = int(me.get("balance", self.world.balance))
                    if sups:
                        self.world.suppliers = sups
                        prices = [int(s["pricePerUnit"]) for s in sups]
                        self.world.wholesale_avg = sum(prices) / len(prices)
                        self.world.lowest_supplier_price = min(prices)
                    self.world.update_from_game_state(gs, self.api)
                    log.info(
                        f"Auction started! Balance={self.world.balance} | "
                        f"Stores={len(self.world.stores)} | R={self.world.reservation_price:.1f}"
                    )
            except Exception:
                pass

        if closed_sync_needed:
            self._sync_after_auction()

        if run_auction_now:
            self._run_auction_mc()

        return False
