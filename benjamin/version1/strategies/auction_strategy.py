import logging
import time
from api_client import GameAPI
from world_state import WorldState

log = logging.getLogger("AuctionStrategy")


class AuctionStrategy:
    def __init__(self, api: GameAPI, world: WorldState):
        self.api = api
        self.world = world
        self.last_bid_ts = 0.0

    def _find_store_score(self, auc: dict) -> float:
        # 1. Căutăm după storeId dacă există
        sid = auc.get("storeId")
        if sid and sid in self.world.store_value_score:
            return self.world.store_value_score[sid]

        # 2. Căutăm după storeName (câmpul trimis de evenimentul SSE auction)
        sname = auc.get("storeName")
        if sname:
            for st_id, st in self.world.stores.items():
                if st.get("name") == sname:
                    return self.world.store_value_score.get(st_id, 100.0)

        # 3. Fallback bazat pe shelfCapacity din eveniment
        return float(auc.get("shelfCapacity", 200)) * 0.5

    def decide_and_act(self):
        owned = self.world.my_stores()
        max_stores = self.world.auction_settings.get("maxStoresPerTeam", 2)
        if len(owned) >= max_stores:
            return

        cooldown = self.world.auction_settings.get("bidCooldownMs", 500) / 1000.0
        if time.time() - self.last_bid_ts < cooldown + 0.05:
            return

        reserve_cash = min(25000, int(self.world.balance * 0.35))
        bid_budget = self.world.balance - reserve_cash
        if bid_budget <= 0:
            return

        candidates = sorted(
            self.world.open_auctions.values(),
            key=lambda a: self._find_store_score(a),
            reverse=True,
        )

        for auc in candidates:
            if auc.get("currentLeader") == self.world.team_name:
                continue

            score = self._find_store_score(auc)
            slots_left = max(1, max_stores - len(owned))
            fair_cap = int(score * self.world.wholesale_avg * 1.4) + 3000
            max_bid = min(bid_budget // slots_left, fair_cap)

            high = auc.get("currentHighBid", 0)
            step = max(1, int(max_bid * 0.05))
            offer = min(max_bid, high + step)

            if offer > high and offer <= bid_budget:
                log.info(
                    f"[AUCTION] Licitez {offer} pe '{auc.get('storeName')}' "
                    f"(high={high}, plafon={max_bid}, scor={score:.0f})"
                )
                self.last_bid_ts = time.time()
                self.api.bid(auc["roundId"], offer)
                break