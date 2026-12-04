import logging
import math
from api_client import GameAPI
from world_state import WorldState

log = logging.getLogger("TradingStrategy")


class TradingStrategy:
    def __init__(self, api: GameAPI, world: WorldState):
        self.api = api
        self.world = world
        self.stockout_boost = {}

    def decide_and_act(self):
        owned = self.world.my_stores()
        if not owned:
            return

        try:
            self.world.suppliers = self.api.get_suppliers()
        except Exception:
            pass

        ticks_left = max(0, self.world.playing_ticks - self.world.tick)
        max_dur = max(
            1,
            min(
                self.world.playing_ticks,
                math.floor(self.world.playing_ticks * self.world.max_contract_fraction),
            ),
        )

        for st in owned:
            sid = st["id"]
            max_demand_now = self._estimate_store_max_demand(sid, st["rating"])
            zone_avg_price, has_competitors = self._estimate_zone_avg_price(sid)

            best_price = self._compute_optimal_price(
                st, max_demand_now, ticks_left, zone_avg_price, has_competitors
            )
            if best_price != st.get("price"):
                if self.api.set_price(sid, best_price):
                    st["price"] = best_price
                    log.info(
                        f"[TICK {self.world.tick}] Store '{st['name']}': price={best_price} | "
                        f"inv={st['inventory']}/{st['shelfCapacity']} | rating={st['rating']:.3f}"
                    )

            res_price = max(1.0, self.world.reservation_price)
            expected_willing = round(max_demand_now * max(0.0, 1.0 - (best_price / res_price)))
            expected_willing = max(1.0, float(expected_willing))

            pipeline_per_tick = sum(
                c["quantityPerTick"]
                for c in self.world.contracts.values()
                if c.get("storeId") == sid and c.get("status") in ("ACTIVE", "QUEUED")
            )

            free_shelf = st["shelfCapacity"] - st["inventory"]
            # Avoid ordering in the final tick so we don't hold unsold inventory.
            target_total_needed = expected_willing * min(ticks_left, max_dur)
            remaining_needed = max(0.0, target_total_needed - st["inventory"] - pipeline_per_tick * min(ticks_left, max_dur))

            if st["inventory"] == 0 and self.world.tick > 1:
                self.stockout_boost[sid] = min(20.0, self.stockout_boost.get(sid, 0.0) + 10.0)
            elif st["inventory"] > 0 and sid in self.stockout_boost:
                self.stockout_boost[sid] = self.stockout_boost[sid] * 0.5

            boost = self.stockout_boost.get(sid, 0.0)
            if ticks_left >= 2 and st["inventory"] <= 30 and (st["inventory"] + pipeline_per_tick) < max(20.0, expected_willing) and free_shelf > 5:
                dur = min(max_dur, ticks_left)
                min_floor = (25.0 + boost) if ticks_left >= 5 else 15.0
                desired_per_tick = max(
                    min_floor,
                    min(
                        expected_willing - pipeline_per_tick,
                        remaining_needed / max(1, dur),
                    ),
                )
                desired_qty = int(min(free_shelf * 0.85, desired_per_tick))
                if desired_qty >= 1 and dur >= 2:
                    self._order_supply(sid, desired_qty, dur)

    def _estimate_store_max_demand(self, store_id: int, my_rating: float) -> float:
        total_max_demand = 0.0
        for z_id, z in self.world.zones.items():
            if store_id not in z["storeIds"]:
                continue

            z_stat = self.world.zone_stats.get(z_id) or self.world.zone_stats.get(z.get("name"))
            if z_stat and z_stat.get("stores"):
                sum_ratings = sum(float(s["rating"]) for s in z_stat["stores"] if s.get("owner"))
                if sum_ratings > 0:
                    customers = round(z["population"] * (my_rating / sum_ratings))
                    total_max_demand += round(customers * self.world.demand_per_customer)
                    continue

            total_max_demand += (z["population"] * self.world.demand_per_customer) / max(1, len(z["storeIds"]))

        return max(1.0, total_max_demand)

    def _estimate_zone_avg_price(self, store_id: int) -> tuple[float, bool]:
        prices = []
        weights = []
        has_competitors = False
        for z_id, z in self.world.zones.items():
            if store_id not in z["storeIds"]:
                continue
            z_stat = self.world.zone_stats.get(z_id) or self.world.zone_stats.get(z.get("name"))
            if z_stat and z_stat.get("stores"):
                owned_stores = [s for s in z_stat["stores"] if s.get("owner")]
                if len(owned_stores) >= 2:
                    has_competitors = True
                for s in owned_stores:
                    p = s.get("price") or 0
                    if p > 0:
                        w = max(0.5, float(s.get("rating", 3.0)))
                        prices.append(p * w)
                        weights.append(w)

        if weights:
            return sum(prices) / sum(weights), has_competitors
        return self.world.reservation_price * 0.5, has_competitors

    def _order_supply(self, store_id: int, qty: int, duration: int):
        remaining_qty = qty
        for sup in sorted(self.world.suppliers, key=lambda s: s["pricePerUnit"]):
            if remaining_qty <= 0:
                break
            free_cap = sup["capacityPerTick"] - sup.get("usedCapacity", 0)
            if free_cap <= 0:
                continue

            order_qty = min(remaining_qty, free_cap)
            cap_ratio = free_cap / max(1, sup["capacityPerTick"])
            offer_price = sup["pricePerUnit"] + (1 if cap_ratio < 0.25 else 0)
            contract_dur = min(duration, 2) if offer_price > self.world.lowest_supplier_price + 1 else duration
            cost = order_qty * offer_price * contract_dur

            if cost <= self.world.balance and order_qty >= 1:
                if self.api.create_contract(sup["id"], store_id, order_qty, offer_price, contract_dur):
                    self.world.balance -= cost
                    sup["usedCapacity"] = sup.get("usedCapacity", 0) + order_qty
                    remaining_qty -= order_qty
                    log.info(
                        f"[CONTRACT] Store {store_id} <- {order_qty} u/tick x {contract_dur} ticks "
                        f"@ {offer_price} (cost={cost}, cash={self.world.balance})"
                    )

    def _compute_optimal_price(
        self,
        st: dict,
        max_demand: float,
        ticks_left: int,
        zone_avg_price: float,
        has_competitors: bool,
    ) -> int:
        res_price = self.world.reservation_price
        inv = st["inventory"]
        min_price = max(1, int(math.ceil(self.world.lowest_supplier_price + 1)))
        max_price = max(min_price, int(res_price) - 1)
        endgame = ticks_left <= 3

        best_p = max_price
        best_utility = -1e18
        time_ratio = ticks_left / max(1, self.world.playing_ticks)

        for p in range(min_price, max_price + 1):
            willing = round(max_demand * max(0.0, 1.0 - (p / res_price)))
            sold = min(willing, inv)
            revenue = p * sold

            if willing > 0:
                fulfillment = sold / willing
                gap = fulfillment - 0.8
                fulfillment_delta = gap * (0.02 if gap >= 0 else 0.05)
            else:
                fulfillment_delta = 0.0

            price_delta = 0.0
            if has_competitors and sold > 0 and zone_avg_price > 0 and inv > willing * 1.5:
                price_delta = ((zone_avg_price - p) / zone_avg_price) * 0.02

            rating_delta = fulfillment_delta + price_delta
            rating_weight = 0.0 if endgame else (max_demand * res_price * 3.0 * time_ratio)
            utility = revenue + rating_delta * rating_weight

            if utility > best_utility:
                best_utility = utility
                best_p = p

        return best_p
