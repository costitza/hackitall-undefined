import json
import logging
import threading
import time
import traceback
import sseclient

from api_client import GameAPI
from world_state import WorldState, extract_inventory_qty
from strategies.auction_strategy import AuctionStrategy
from strategies.trading_strategy import TradingStrategy

log = logging.getLogger("SSEListener")


class SSEListener:
    def __init__(self, api: GameAPI, world: WorldState, auction_strat: AuctionStrategy, trading_strat: TradingStrategy):
        self.api = api
        self.world = world
        self.auction_strat = auction_strat
        self.trading_strat = trading_strat
        self.lock = threading.Lock()

    def run(self):
        backoff = 1.0
        while True:
            try:
                with self.lock:
                    self.world.load_initial(self.api)
                    log.info(
                        f"Conectat ca '{self.world.team_name}' | Faza={self.world.phase} | "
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
                        log.error(f"Eroare în procesarea evenimentului '{ev.event}': {logic_err}")
                        traceback.print_exc()

            except KeyboardInterrupt:
                log.info("Oprit de utilizator.")
                return
            except Exception as e:
                log.error(f"Conexiune SSE întreruptă ({e}). Reconectare în {backoff:.1f}s...")
                time.sleep(backoff)
                backoff = min(15.0, backoff * 1.5)

    def _dispatch_event(self, event_type: str, data: dict) -> bool:
        with self.lock:
            if event_type == "tick":
                self.world.tick = int(data.get("tick") or self.world.tick)
                self.world.phase = data.get("phase", self.world.phase)
                for row in data.get("leaderboard", []):
                    if row.get("teamName") == self.world.team_name:
                        self.world.balance = int(row.get("balance", self.world.balance))

                if self.world.phase == "PLAYING":
                    self.trading_strat.decide_and_act()
                elif self.world.phase == "FINISHED":
                    log.info(f"Joc încheiat! Cash final: {self.world.balance}")
                    return True

            elif event_type == "market":
                for st in data.get("stores", []):
                    sid = st.get("storeId") or st.get("id")
                    if sid in self.world.stores:
                        self.world.stores[sid]["inventory"] = extract_inventory_qty(st.get("inventory", 0))
                        self.world.stores[sid]["rating"] = float(st.get("rating", self.world.stores[sid]["rating"]))

            elif event_type == "contracts":
                for c in data.get("contracts", []):
                    cid = c.get("id") or c.get("contractId")
                    if cid is not None:
                        self.world.contracts[cid] = c
                for cid in data.get("expired", []) + data.get("cancelled", []):
                    self.world.contracts.pop(cid, None)

            elif event_type == "zone-stats":
                zones_list = data if isinstance(data, list) else data.get("zones", [])
                for z in zones_list:
                    z_key = z.get("id") or z.get("zoneId") or z.get("name")
                    if z_key is not None:
                        self.world.zone_stats[z_key] = z

            elif event_type == "auction":
                if self.world.phase != "AUCTION":
                    self.world.phase = "AUCTION"
                    me = self.api.get_me()
                    self.world.balance = int(me.get("balance", self.world.balance))
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    self.world.compute_store_potentials()
                    log.info(f"Licitația a început! Balance actualizat: {self.world.balance}")

                rid = data["roundId"]
                if data.get("status") == "CLOSED":
                    self.world.open_auctions.pop(rid, None)
                    self.world.update_from_game_state(self.api.get_game_state(), self.api)
                    for st in self.world.my_stores():
                        if st["price"] <= 0:
                            init_p = max(1, int(self.world.reservation_price * 0.5))
                            if self.api.set_price(st["id"], init_p):
                                st["price"] = init_p
                else:
                    self.world.open_auctions[rid] = data
                    self.auction_strat.decide_and_act()

        return False