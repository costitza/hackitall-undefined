import json
import logging
import threading
import time
import traceback
import sseclient

from api_client import GameAPI
from world_state import WorldState, extract_inventory_qty
from strategies.auction_strategy import AuctionStrategy
from strategies.beam_trading_strategy import BeamTradingStrategy

log = logging.getLogger("SSEListener")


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
        to_price: list[tuple[int, int]] = []
        with self.lock:
            if isinstance(me, dict) and "balance" in me:
                self.world.balance = int(me["balance"])
            if isinstance(gs, dict):
                self.world.update_from_game_state(gs, self.api)
                self.world.compute_store_potentials()
            init_p = max(1, int(-(-self.world.reservation_price // 1)))
            for st in self.world.my_stores():
                if st.get("price", 0) <= 0:
                    to_price.append((st["id"], init_p))
        for sid, init_p in to_price:
            if self.world.phase not in ("AUCTION", "PLAYING"):
                return
            if self.api.set_price(sid, init_p):
                with self.lock:
                    if sid in self.world.stores:
                        self.world.stores[sid]["price"] = init_p

    def _auction_timer_loop(self):
        while not self._stop_event.is_set():
            with self.lock:
                phase = self.world.phase
                tick_int_ms = self.world.tick_interval_ms
            if phase == "PLAYING":
                self._trade_wakeup.wait(timeout=0.04 if tick_int_ms < 750.0 else 0.05)
                self._trade_wakeup.clear()
            else:
                time.sleep(0.02 if phase == "AUCTION" else 0.05)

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
                    wait_ready_s = 0.075 if tick_int_ms < 750.0 else 0.15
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

    def _reset_for_new_game_locked(self):
        self.world.stores.clear()
        self.world.contracts.clear()
        self.world.open_auctions.clear()
        self.world.tick = 0
        self.world.last_spend_tick = -1
        self._acted_tick0 = False
        self._pending_tick = None
        self.auction_strat._seen_round_ids.clear()
        self.auction_strat._total_auction_rounds_est = 0
        self.auction_strat._probed_rounds.clear()

    def run(self):
        timer_thread = threading.Thread(target=self._auction_timer_loop, daemon=True)
        timer_thread.start()

        backoff = 1.0
        waited_finished = False
        try:
            while not self._stop_event.is_set():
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
                                f"Balance={self.world.balance} | ResPrice={self.world.reservation_price:.1f}"
                            )

                    resp = self.api.session.get(
                        f"{self.api.base_url}/stream",
                        stream=True,
                        headers={"Accept": "text/event-stream"},
                        timeout=(5, 60),
                    )
                    resp.raise_for_status()
                    client = sseclient.SSEClient(resp)
                    backoff = 1.0

                    for ev in client.events():
                        if not ev.data or ev.event == "heartbeat":
                            continue
                        data = json.loads(ev.data)
                        try:
                            if self._dispatch_event(ev.event, data):
                                return
                        except Exception as logic_err:
                            log.error(f"Error handling event '{ev.event}': {logic_err}")
                            traceback.print_exc()

                except KeyboardInterrupt:
                    log.info("Stopped by user.")
                    return
                except Exception as e:
                    log.error(f"SSE disconnected ({e}). Reconnecting in {backoff:.1f}s...")
                    time.sleep(backoff)
                    backoff = min(15.0, backoff * 1.5)
        finally:
            self._stop_event.set()

    def _dispatch_event(self, event_type: str, data: dict) -> bool:
        finished_lb = None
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
                for row in data.get("leaderboard", []):
                    self.world.update_leaderboard_row(row)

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
                    finished_lb = data.get("leaderboard", [])

            elif event_type == "market":
                for st in data.get("stores", []):
                    sid = st.get("storeId") or st.get("id")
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
                for z in zones_list:
                    z_id = z.get("id") or z.get("zoneId")
                    z_name = z.get("name") or z.get("zoneName")
                    if z_id is not None:
                        self.world.zone_stats[z_id] = z
                    if z_name is not None:
                        self.world.zone_stats[z_name] = z
                    store_ids = [
                        st.get("storeId") or st.get("id")
                        for st in z.get("stores", [])
                        if (st.get("storeId") or st.get("id")) is not None
                    ]
                    if z_id in self.world.zones and store_ids:
                        self.world.zones[z_id]["storeIds"] = store_ids
                    elif z_name:
                        for wz in self.world.zones.values():
                            if wz.get("name") == z_name and store_ids:
                                wz["storeIds"] = store_ids

            elif event_type == "auction":
                if self.world.phase != "AUCTION":
                    if self.world.phase == "FINISHED":
                        self._reset_for_new_game_locked()
                    self.world.phase = "AUCTION"
                    entered_auction = True

                rid = data["roundId"]
                if data.get("status") == "CLOSED":
                    self.world.open_auctions.pop(rid, None)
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
                        sample_offset = (ends_ms - round_dur_s * 1000.0) - (time.time() * 1000.0)
                        agrees_with_date = (
                            isinstance(date_off, (int, float))
                            and abs(sample_offset - float(date_off)) < 3500.0
                        )
                        subsecond_sample = 100.0 < abs(sample_offset) < 3_600_000.0 and (
                            not isinstance(date_off, (int, float)) or abs(sample_offset) < 1200.0
                        )
                        if agrees_with_date or subsecond_sample:
                            self.world.clock_offset_ms = (
                                sample_offset
                                if self.world.clock_offset_ms == 0.0
                                else 0.7 * self.world.clock_offset_ms + 0.3 * sample_offset
                            )
                        elif isinstance(date_off, (int, float)):
                            self.world.clock_offset_ms = float(date_off)
                    elif self.world.clock_offset_ms == 0.0 and isinstance(date_off, (int, float)):
                        self.world.clock_offset_ms = float(date_off)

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

        if finished_lb is not None:
            try:
                gs = self.api.get_game_state()
                with self.lock:
                    self.world.update_from_game_state(gs, self.api)
            except Exception:
                pass
            with self.lock:
                log.info(
                    f"Game finished! NetWorth={self.world.net_worth} | Cash={self.world.balance}"
                )
                for idx, row in enumerate(finished_lb, start=1):
                    tname = row.get("teamName", "")
                    dname = self.world.team_display_names.get(tname) or tname
                    marker = " <== us" if tname == self.world.team_name else ""
                    log.info(f"   {idx}. {dname:<16} score {row.get('score', 0)}{marker}")
            return True

        if entered_auction:
            try:
                me = self.api.get_me()
                gs = self.api.get_game_state()
                with self.lock:
                    self.world.balance = int(me.get("balance", self.world.balance))
                    self.world.update_from_game_state(gs, self.api)
                    self.world.compute_store_potentials()
                    log.info(f"Auction started! Balance={self.world.balance}")
            except Exception:
                pass

        if closed_sync_needed:
            self._sync_after_auction()

        if run_auction_now:
            self.auction_strat.decide_and_act()

        return False
