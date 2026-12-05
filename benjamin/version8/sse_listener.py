import json
import logging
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

    def _run_pending_trading_locked(self):
        if self._pending_tick is None or self.world.phase != "PLAYING":
            return
        self._pending_tick = None
        self.trading_strat.decide_and_act()

    def _auction_timer_loop(self):
        while not self._stop_event.is_set():
            sleep_s = 0.02 if self.world.phase == "AUCTION" else 0.05
            time.sleep(sleep_s)
            with self.lock:
                if self.world.phase == "AUCTION" and self.world.open_auctions:
                    try:
                        self.auction_strat.decide_and_act()
                    except Exception as e:
                        log.debug(f"Auction timer error: {e}")
                elif (
                    self.world.phase == "PLAYING"
                    and self._pending_tick is not None
                    and (time.monotonic() - self._pending_since) >= 0.15
                ):
                    try:
                        self._run_pending_trading_locked()
                    except Exception as e:
                        log.error(f"Trading timer error: {e}")

    def _set_initial_auction_prices_locked(self):
        """Immediately price newly won stores at ~0.6 * R so tick 1-2 never sells at 0."""
        init_p = max(1, int(round(self.world.reservation_price * 0.6)))
        for st in self.world.my_stores():
            if st.get("price", 0) <= 0:
                if self.api.set_price(st["id"], init_p):
                    st["price"] = init_p
                    log.info(f"[AUCTION] Pre-priced newly won store '{st['name']}' at {init_p} (0.6*R)")

    def run(self):
        timer_thread = threading.Thread(target=self._auction_timer_loop, daemon=True)
        timer_thread.start()

        backoff = 1.0
        try:
            while not self._stop_event.is_set():
                conn = None
                try:
                    with self.lock:
                        self.world.load_initial(self.api)
                        log.info(
                            f"Connected as '{self.world.team_name}' | Phase={self.world.phase} | "
                            f"Balance={self.world.balance} | ResPrice={self.world.reservation_price:.1f} | "
                            f"SupplyRatio={self.world.supply_demand_ratio():.2f}"
                        )
                        if self.world.phase == "FINISHED":
                            return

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
        with self.lock:
            if event_type == "tick":
                self.world.tick = int(data.get("tick") or self.world.tick)
                self.world.phase = data.get("phase", self.world.phase)
                leaderboard = data.get("leaderboard", [])
                if leaderboard:
                    self.world.update_leaderboard(leaderboard)

                if self.world.phase == "PLAYING":
                    if self.world.tick == 0:
                        self._acted_tick0 = True
                        self.trading_strat.decide_and_act()
                    else:
                        self._pending_tick = self.world.tick
                        self._pending_since = time.monotonic()
                        self._got_market = False
                        self._got_contracts = False
                elif self.world.phase == "FINISHED":
                    try:
                        self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    except Exception:
                        pass
                    self.world.save_inter_round_memory()
                    log.info(
                        f"Game finished! NetWorth={self.world.net_worth} | Cash={self.world.balance}"
                    )
                    for idx, row in enumerate(leaderboard, start=1):
                        tname = row.get("teamName", "")
                        dname = self.world.team_display_names.get(tname) or tname
                        marker = " <== us" if tname == self.world.team_name else ""
                        log.info(f"   {idx}. {dname:<16} score {row.get('score', 0)}{marker}")
                    return True

            elif event_type == "market":
                for st in data.get("stores", []):
                    sid = st.get("storeId") or st.get("id")
                    if sid in self.world.stores:
                        inv_qty = extract_inventory_qty(st.get("inventory", 0))
                        self.world.stores[sid]["inventory"] = inv_qty
                        self.world.stores[sid]["rating"] = float(
                            st.get("rating", self.world.stores[sid]["rating"])
                        )
                        if sid == self.world.stores[sid]["id"] and self.world.stores[sid].get("owner") == self.world.team_name:
                            self.world.record_shelf_observation(sid, inv_qty, self.world.stores[sid]["shelfCapacity"])

                if self.world.phase == "PLAYING" and self.world.tick == 0 and not self._acted_tick0:
                    self._acted_tick0 = True
                    self.trading_strat.decide_and_act()
                elif self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_market = True
                    if self._got_contracts:
                        self._run_pending_trading_locked()

            elif event_type == "contracts":
                for c in data.get("contracts", []):
                    cid = c.get("id") or c.get("contractId")
                    if cid is not None:
                        self.world.contracts[cid] = c
                for cid in data.get("expired", []) + data.get("cancelled", []):
                    self.world.contracts.pop(cid, None)
                if self.world.phase == "PLAYING" and self._pending_tick is not None:
                    self._got_contracts = True
                    if self._got_market:
                        self._run_pending_trading_locked()

            elif event_type == "zone-stats":
                zones_list = data if isinstance(data, list) else data.get("zones", [])
                self.world.update_zone_stats(zones_list)

            elif event_type == "auction":
                if self.world.phase != "AUCTION":
                    self.world.phase = "AUCTION"
                    me = self.api.get_me()
                    self.world.balance = int(me.get("balance", self.world.balance))
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    self.world.compute_store_potentials()
                    log.info(f"Auction started! Balance={self.world.balance}")

                rid = data["roundId"]
                if data.get("status") == "CLOSED":
                    prev_auc = self.world.open_auctions.pop(rid, None)
                    try:
                        me = self.api.get_me()
                        self.world.balance = int(me.get("balance", self.world.balance))
                    except Exception:
                        pass
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    self.world.record_auction_round_result(prev_auc or data)
                    self._set_initial_auction_prices_locked()
                else:
                    # Estimate clock skew on freshly opened rounds where endsAtEpochMs == server_now + roundDuration
                    ends_ms = int(data.get("endsAtEpochMs") or 0)
                    round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)
                    if (
                        ends_ms > 0
                        and rid not in self._seen_auction_rounds
                        and int(data.get("currentHighBid", 0)) == 0
                    ):
                        self._seen_auction_rounds.add(rid)
                        local_now_ms = time.time() * 1000.0
                        est_server_now = ends_ms - round_dur_s * 1000.0
                        sample_offset = est_server_now - local_now_ms
                        # Only apply clock skew if it's genuine cross-machine drift (>1.5s);
                        # ignore small negative offsets caused by SSE delivery latency.
                        if abs(sample_offset) > 1500.0:
                            if self.world.clock_offset_ms == 0.0:
                                self.world.clock_offset_ms = sample_offset
                            else:
                                self.world.clock_offset_ms = 0.7 * self.world.clock_offset_ms + 0.3 * sample_offset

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
                    self.auction_strat.decide_and_act()

        return False
