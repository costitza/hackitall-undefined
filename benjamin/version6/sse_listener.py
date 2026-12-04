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

    def _run_pending_trading_locked(self):
        if self._pending_tick is None or self.world.phase != "PLAYING":
            return
        self._pending_tick = None
        self.trading_strat.decide_and_act()

    def _auction_timer_loop(self):
        while not self._stop_event.is_set():
            time.sleep(0.05)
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

    def run(self):
        timer_thread = threading.Thread(target=self._auction_timer_loop, daemon=True)
        timer_thread.start()

        backoff = 1.0
        try:
            while not self._stop_event.is_set():
                try:
                    with self.lock:
                        self.world.load_initial(self.api)
                        log.info(
                            f"Connected as '{self.world.team_name}' | Phase={self.world.phase} | "
                            f"Balance={self.world.balance} | ResPrice={self.world.reservation_price:.1f}"
                        )
                        if self.world.phase == "FINISHED":
                            return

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
        with self.lock:
            if event_type == "tick":
                self.world.tick = int(data.get("tick") or self.world.tick)
                self.world.phase = data.get("phase", self.world.phase)
                for row in data.get("leaderboard", []):
                    if row.get("teamName") == self.world.team_name:
                        self.world.balance = int(row.get("balance", self.world.balance))
                        self.world.net_worth = int(row.get("score", self.world.net_worth))

                if self.world.phase == "PLAYING":
                    if self.world.tick == 0:
                        self._acted_tick0 = True
                        self.trading_strat.decide_and_act()
                    else:
                        # Server broadcasts tick -> zone-stats -> market -> contracts.
                        # Wait up to 150ms for market & contracts so we never act on stale data.
                        self._pending_tick = self.world.tick
                        self._pending_since = time.monotonic()
                        self._got_market = False
                        self._got_contracts = False
                elif self.world.phase == "FINISHED":
                    try:
                        self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    except Exception:
                        pass
                    log.info(
                        f"Game finished! NetWorth={self.world.net_worth} | Cash={self.world.balance}"
                    )
                    for idx, row in enumerate(data.get("leaderboard", []), start=1):
                        tname = row.get("teamName", "")
                        dname = self.world.team_display_names.get(tname) or tname
                        marker = " <== us" if tname == self.world.team_name else ""
                        log.info(f"   {idx}. {dname:<16} score {row.get('score', 0)}{marker}")
                    return True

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
                for z in zones_list:
                    z_id = z.get("id") or z.get("zoneId")
                    z_name = z.get("name") or z.get("zoneName")
                    if z_id is not None:
                        self.world.zone_stats[z_id] = z
                    if z_name is not None:
                        self.world.zone_stats[z_name] = z
                    # Populate storeIds in world.zones since GET /game/state omits them.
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
                    self.world.phase = "AUCTION"
                    me = self.api.get_me()
                    self.world.balance = int(me.get("balance", self.world.balance))
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    self.world.compute_store_potentials()
                    log.info(f"Auction started! Balance={self.world.balance}")

                rid = data["roundId"]
                if data.get("status") == "CLOSED":
                    self.world.open_auctions.pop(rid, None)
                    try:
                        me = self.api.get_me()
                        self.world.balance = int(me.get("balance", self.world.balance))
                    except Exception:
                        pass
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    for st in self.world.my_stores():
                        if st["price"] <= 0:
                            # Park at ceil(reservation_price) until deliveries arrive to prevent stockout penalty.
                            init_p = max(1, int(-(-self.world.reservation_price // 1)))
                            if self.api.set_price(st["id"], init_p):
                                st["price"] = init_p
                else:
                    # Link storeId to zone storeIds from AuctionEvent.zoneNames if missing.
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
