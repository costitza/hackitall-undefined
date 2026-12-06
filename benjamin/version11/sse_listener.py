import json
import logging
import math
import threading
import time
import traceback

from api_client import GameAPI
from world_state import WorldState, extract_inventory_qty
from strategies.auction_strategy import AuctionStrategy
from strategies.beam_trading_strategy import BeamTradingStrategy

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


class SSEListener:
    def __init__(
        self,
        api: GameAPI,
        world: WorldState,
        auction_strat: AuctionStrategy,
        trading_strat: BeamTradingStrategy,
    ):
        self.api = api
        self.world = world
        self.auction_strat = auction_strat
        self.trading_strat = trading_strat
        self.lock = threading.Lock()
        self._stop_event = threading.Event()
        self._acted_tick0 = False
        self._pending_tick: int | None = None
        self._pending_since: float = 0.0
        self._got_market = False
        self._got_contracts = False
        self._seen_auction_rounds: set[int] = set()
        self._trade_wakeup = threading.Event()
        self._pending_auction_sync = False
        self._last_tick_mono: float | None = None
        if getattr(self.auction_strat, "world_lock", None) is None:
            self.auction_strat.world_lock = self.lock
        if getattr(self.trading_strat, "world_lock", None) is None:
            self.trading_strat.world_lock = self.lock
        if hasattr(self.api, "robust_clock_sync"):
            self.api.robust_clock_sync = bool(self.world.flags.clock_robust_sync)

    def _reset_for_new_game_locked(self):
        self.world.stores.clear()
        self.world.contracts.clear()
        self.world.open_auctions.clear()
        self.world.tick = 0
        self.world.last_spend_tick = -1
        self.world.clock_offset_ms = 0.0
        self.world._clock_samples_ms.clear()
        self.world._clock_close_errors_ms.clear()
        self.world.store_value_ranks.clear()
        self.world._round_rank_prices.clear()
        self.world._bid_losses = 0
        self.world._close_losses = 0
        self.world.store_fulfillment_ema.clear()
        self.world.store_last_units_sold.clear()
        if hasattr(self.api, "_date_offset_samples"):
            self.api._date_offset_samples.clear()
        self._acted_tick0 = False
        self._pending_tick = None
        self.auction_strat._seen_round_ids.clear()
        self.auction_strat._total_auction_rounds_est = 0
        self.auction_strat._probed_rounds.clear()

    def _run_pending_trading(self):
        with self.lock:
            if self._pending_tick is None or self.world.phase != "PLAYING":
                return
            self._pending_tick = None
        self.trading_strat.decide_and_act()

    def _sync_after_auction(self):
        try:
            me = self.api.get_me()
            gs = self.api.get_game_state()
        except Exception:
            me, gs = None, None
        with self.lock:
            if isinstance(me, dict) and "balance" in me:
                self.world.balance = int(me["balance"])
            if isinstance(gs, dict):
                self.world.update_from_game_state(gs, self.api)
                self.world.compute_store_potentials()
        self._set_initial_auction_prices()

    def _auction_timer_loop(self):
        while not self._stop_event.is_set():
            with self.lock:
                phase = self.world.phase
                tick_int_ms = self.world.tick_interval_ms
            if phase == "PLAYING":
                self._trade_wakeup.wait(timeout=0.04 if tick_int_ms < 750.0 else 0.05)
                self._trade_wakeup.clear()
            else:
                sleep_s = 0.02 if phase == "AUCTION" else 0.05
                time.sleep(sleep_s)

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
                    wait_ready_s = 0.075 if self.world.tick_interval_ms < 750.0 else 0.12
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
                    self.auction_strat.decide_and_act()
                except Exception as e:
                    log.debug(f"Auction timer error: {e}")
            if do_trade:
                try:
                    self._run_pending_trading()
                except Exception as e:
                    log.error(f"Trading timer error: {e}")

    def _set_initial_auction_prices(self):
        """Pre-price newly won empty stores at ceil(R) so tick 0/1 avoids stockout rating loss."""
        to_price: list[tuple[int, str, int]] = []
        with self.lock:
            init_p = max(1, int(math.floor(self.world.reservation_price)) + 1)
            for st in self.world.my_stores():
                if st.get("price", 0) <= 0:
                    to_price.append((st["id"], st.get("name", str(st["id"])), init_p))
        for sid, sname, init_p in to_price:
            if self.world.phase not in ("AUCTION", "PLAYING"):
                return
            if self.api.set_price(sid, init_p):
                with self.lock:
                    if sid in self.world.stores:
                        self.world.stores[sid]["price"] = init_p
                log.info(f"[AUCTION] Pre-priced newly won empty store '{sname}' at {init_p} (>R)")

    def run(self):
        timer_thread = threading.Thread(target=self._auction_timer_loop, daemon=True)
        timer_thread.start()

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
                                    f"Connected as '{self.world.team_name}' | Phase=FINISHED; keeping SSE stream open for next round..."
                                )
                                waited_finished = True
                        else:
                            waited_finished = False
                            log.info(
                                f"Connected as '{self.world.team_name}' | Phase={self.world.phase} | "
                                f"Balance={self.world.balance} | ResPrice={self.world.reservation_price:.1f} | "
                                f"SupplyRatio={self.world.supply_demand_ratio():.2f}"
                            )

                    conn, resp = self.api.open_sse_stream(timeout=60.0)
                    backoff = 1.0

                    for ev_type, ev_data in iter_sse_events(resp):
                        if not ev_data or ev_type == "heartbeat":
                            continue
                        data = json.loads(ev_data)
                        try:
                            if self._dispatch_event(ev_type, data):
                                return
                        except Exception as logic_err:
                            log.error(f"Error handling event '{ev_type}': {logic_err}")
                            traceback.print_exc()

                except KeyboardInterrupt:
                    log.info("Stopped by user.")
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
        finished_leaderboard = None
        entered_auction = False
        closed_sync_needed = False
        run_auction_now = False
        reset_from_finished = False

        with self.lock:
            if event_type == "tick":
                now_m = time.monotonic()
                if self._last_tick_mono is not None and self.world.phase == "PLAYING":
                    dt_ms = (now_m - self._last_tick_mono) * 1000.0
                    if 150.0 <= dt_ms <= 5000.0:
                        self.world.tick_interval_ms = 0.7 * self.world.tick_interval_ms + 0.3 * dt_ms
                self._last_tick_mono = now_m

                prev_phase = self.world.phase
                raw_tick = data.get("tick")
                if raw_tick is not None:
                    self.world.tick = int(raw_tick)
                self.world.phase = data.get("phase", self.world.phase)
                if prev_phase == "FINISHED" and self.world.phase in ("LOBBY", "AUCTION", "PLAYING"):
                    self._reset_for_new_game_locked()
                    reset_from_finished = True
                leaderboard = data.get("leaderboard", [])
                if leaderboard:
                    self.world.update_leaderboard(leaderboard)

                if self.world.phase == "PLAYING":
                    if self.world.tick == 0:
                        self._acted_tick0 = True
                    self._pending_tick = self.world.tick
                    self._pending_since = now_m
                    self._got_market = False
                    self._got_contracts = False
                    if self.world.tick == 0:
                        self._got_market = True
                        self._got_contracts = True
                        self._trade_wakeup.set()
                elif self.world.phase == "FINISHED" and prev_phase != "FINISHED":
                    self._pending_tick = None
                    self._trade_wakeup.set()
                    finished_leaderboard = leaderboard

            elif event_type == "market":
                for st in data.get("stores", []):
                    sid = st.get("storeId") or st.get("id")
                    if sid in self.world.stores:
                        inv_qty = extract_inventory_qty(st.get("inventory", 0))
                        self.world.stores[sid]["inventory"] = inv_qty
                        self.world.stores[sid]["rating"] = float(
                            st.get("rating", self.world.stores[sid]["rating"])
                        )
                        if "unitsSold" in st or "sold" in st:
                            sold_val = st.get("unitsSold") if "unitsSold" in st else st.get("sold")
                            if isinstance(sold_val, (int, float)):
                                self.world.store_last_units_sold[sid] = int(sold_val)
                        if sid == self.world.stores[sid]["id"] and self.world.stores[sid].get("owner") == self.world.team_name:
                            self.world.record_shelf_observation(sid, inv_qty, self.world.stores[sid]["shelfCapacity"])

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

                rid = data["roundId"]
                if data.get("status") == "CLOSED":
                    prev_auc = self.world.open_auctions.pop(rid, None)
                    merged_auc = dict(prev_auc or {})
                    merged_auc.update(data)
                    ends_ms_c = int(merged_auc.get("endsAtEpochMs") or 0)
                    if ends_ms_c > 0:
                        self.world.record_auction_close_error(
                            ends_ms_c,
                            time.time() * 1000.0,
                            bid_ms_rem=merged_auc.get("_bid_ms_rem"),
                        )
                    self.world.record_auction_round_result(merged_auc)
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
                        local_now_ms = time.time() * 1000.0
                        # Compensate for estimated one-way SSE delivery latency (~0.5*RTT, clamped 15..150ms)
                        rtt_est = getattr(self.api, "last_rtt_ms", None)
                        sse_lat_ms = (
                            min(150.0, max(15.0, 0.5 * float(rtt_est)))
                            if isinstance(rtt_est, (int, float)) and rtt_est > 0
                            else 40.0
                        )
                        est_server_now = ends_ms - round_dur_s * 1000.0
                        sample_offset = est_server_now - (local_now_ms - sse_lat_ms) if self.world.flags.clock_robust_sync else (est_server_now - local_now_ms)
                        if self.world.flags.clock_robust_sync:
                            # Accept sample if within reasonable range (or agrees with Date within 3.5s)
                            if (
                                not isinstance(date_off, (int, float))
                                or abs(sample_offset - float(date_off)) < 3500.0
                                or abs(sample_offset) < 1500.0
                            ):
                                self.world.add_clock_offset_sample(sample_offset)
                            elif isinstance(date_off, (int, float)):
                                self.world.add_clock_offset_sample(float(date_off))
                        else:
                            agrees_with_date = (
                                isinstance(date_off, (int, float))
                                and abs(sample_offset - float(date_off)) < 3500.0
                            )
                            subsecond_sample = 100.0 < abs(sample_offset) < 3_600_000.0 and (
                                not isinstance(date_off, (int, float)) or abs(sample_offset) < 1200.0
                            )
                            if agrees_with_date or subsecond_sample:
                                if self.world.clock_offset_ms == 0.0:
                                    self.world.clock_offset_ms = sample_offset
                                else:
                                    self.world.clock_offset_ms = 0.7 * self.world.clock_offset_ms + 0.3 * sample_offset
                            elif isinstance(date_off, (int, float)):
                                self.world.clock_offset_ms = float(date_off)
                    elif self.world.clock_offset_ms == 0.0 and isinstance(date_off, (int, float)):
                        if self.world.flags.clock_robust_sync:
                            self.world.add_clock_offset_sample(float(date_off))
                        else:
                            self.world.clock_offset_ms = float(date_off)

                    # Preserve local tracking fields (_our_cap, _our_last_bid, _bid_ms_rem, _last_rival_bid)
                    prev_open = self.world.open_auctions.get(rid)
                    if prev_open:
                        for priv_k in ("_our_cap", "_our_last_bid", "_bid_ms_rem", "_last_rival_bid"):
                            if priv_k in prev_open and priv_k not in data:
                                data[priv_k] = prev_open[priv_k]

                    sname = data.get("storeName")
                    sid = data.get("storeId")
                    if not sid and sname:
                        for st_id, st in self.world.stores.items():
                            if st.get("name") == sname:
                                sid = st_id
                                break
                    if sid and data.get("zoneNames"):
                        for zn in data["zoneNames"]:
                            for wz in self.world.zones.values():
                                if wz.get("name") == zn and sid not in wz["storeIds"]:
                                    wz["storeIds"].append(sid)
                    self.world.open_auctions[rid] = data
                    run_auction_now = True

        if reset_from_finished:
            try:
                self.world.load_initial(self.api)
            except Exception:
                pass

        # Perform blocking HTTP calls outside self.lock so SSE reader never stalls
        if finished_leaderboard is not None:
            try:
                gs = self.api.get_game_state()
                with self.lock:
                    self.world.update_from_game_state(gs, self.api)
            except Exception:
                pass
            with self.lock:
                self.world.save_inter_round_memory()
                log.info(
                    f"Game finished! NetWorth={self.world.net_worth} | Cash={self.world.balance}"
                )
                for idx, row in enumerate(finished_leaderboard, start=1):
                    tname = row.get("teamName", "")
                    dname = self.world.team_display_names.get(tname) or tname
                    marker = " <== us" if tname == self.world.team_name else ""
                    log.info(f"   {idx}. {dname:<16} score {row.get('score', 0)}{marker}")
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
                        prices = [s["pricePerUnit"] for s in sups]
                        self.world.wholesale_avg = sum(prices) / len(prices)
                        self.world.lowest_supplier_price = min(prices)
                    self.world.update_from_game_state(gs, self.api)
                    self.world.compute_store_potentials()
                    self.auction_strat._total_auction_rounds_est = 0
                    log.info(
                        f"Auction started! Balance={self.world.balance} | "
                        f"Stores={len(self.world.stores)} | Zones={len(self.world.zones)} | "
                        f"ResPrice={self.world.reservation_price:.1f}"
                    )
            except Exception:
                pass

        if closed_sync_needed:
            self._sync_after_auction()

        if run_auction_now:
            self.auction_strat.decide_and_act()

        return False
