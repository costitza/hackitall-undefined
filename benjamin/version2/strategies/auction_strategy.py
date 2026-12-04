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
        sid = auc.get("storeId")
        if sid and self.world.store_value_score.get(sid, 0) > 0:
            return self.world.store_value_score[sid]

        sname = auc.get("storeName")
        if sname:
            for st_id, st in self.world.stores.items():
                if st.get("name") == sname:
                    val = self.world.store_value_score.get(st_id, 0)
                    if val > 0:
                        return val
                    return float(st.get("shelfCapacity", 200)) * 0.5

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

        unowned_scores = sorted(
            [
                (
                    self.world.store_value_score.get(sid, 0)
                    if self.world.store_value_score.get(sid, 0) > 0
                    else float(st.get("shelfCapacity", 200)) * 0.5
                )
                for sid, st in self.world.stores.items()
                if not st.get("owner")
            ]
        )
        slots_left = max(1, max_stores - len(owned))
        min_target_score = 0.0
        if len(unowned_scores) > slots_left * 3:
            min_target_score = unowned_scores[len(unowned_scores) // 2]

        for auc in candidates:
            if auc.get("currentLeader") == self.world.team_name:
                continue

            score = self._find_store_score(auc)
            if score < min_target_score:
                continue
            fair_cap = int(score * self.world.wholesale_avg * 0.8) + 1500
            max_bid = min(bid_budget // slots_left, fair_cap)

            high = auc.get("currentHighBid", 0)
            step = max(50, min(200, int(max_bid * 0.02)))
            offer = min(max_bid, high + step)

            if offer > high and offer <= bid_budget:
                log.info(
                    f"[AUCTION] Bidding {offer} on '{auc.get('storeName')}' "
                    f"(high={high}, cap={max_bid}, score={score:.0f})"
                )
                self.last_bid_ts = time.time()
                self.api.bid(auc["roundId"], offer)
                break
