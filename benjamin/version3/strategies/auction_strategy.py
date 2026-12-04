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

    def _resolve_store_id(self, auc: dict):
        sid = auc.get("storeId")
        if sid:
            return sid
        sname = auc.get("storeName")
        if sname:
            for st_id, st in self.world.stores.items():
                if st.get("name") == sname:
                    return st_id
        return None

    def _find_store_score(self, auc: dict) -> float:
        sid = self._resolve_store_id(auc)
        shelf_cap = float(auc.get("shelfCapacity", 200))
        if sid and sid in self.world.stores:
            shelf_cap = float(self.world.stores[sid].get("shelfCapacity", shelf_cap))

        if sid and self.world.zones:
            zone_score = 0.0
            for z in self.world.zones.values():
                store_ids = z.get("storeIds", [])
                if sid not in store_ids or not store_ids:
                    continue
                pop = float(z.get("population", 0))
                if pop <= 0:
                    continue
                base = pop / len(store_ids)
                my_in_zone = sum(
                    1 for s_id in store_ids
                    if self.world.stores.get(s_id, {}).get("owner") == self.world.team_name
                )
                comp_in_zone = sum(
                    1 for s_id in store_ids
                    if self.world.stores.get(s_id, {}).get("owner") not in (None, self.world.team_name)
                )
                penalty = (0.35 if my_in_zone > 0 else 1.0) * (0.75 ** comp_in_zone)
                zone_score += base * penalty

            if zone_score > 0:
                return min(shelf_cap, zone_score)

        if sid and self.world.store_value_score.get(sid, 0) > 0:
            return self.world.store_value_score[sid]

        return shelf_cap * 0.5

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
