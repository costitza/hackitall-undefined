import logging
import math
from api_client import GameAPI
from world_state import WorldState

log = logging.getLogger("TradingStrategy")


class TradingStrategy:
    def __init__(self, api: GameAPI, world: WorldState):
        self.api = api
        self.world = world

    def decide_and_act(self):
        owned = self.world.my_stores()
        if not owned:
            return

        try:
            self.world.suppliers = self.api.get_suppliers()
        except Exception:
            pass

        ticks_left = self.world.playing_ticks - self.world.tick
        max_dur = max(
            1,
            min(self.world.playing_ticks, math.floor(self.world.playing_ticks * self.world.max_contract_fraction)),
        )

        for st in owned:
            sid = st["id"]
            max_demand_now = self._estimate_store_max_demand(sid, st["rating"])
            expected_sales_per_tick = max_demand_now * 0.50

            pipeline_per_tick = sum(
                c["quantityPerTick"]
                for c in self.world.contracts.values()
                if c.get("storeId") == sid and c.get("status") in ("ACTIVE", "QUEUED")
            )

            free_shelf = st["shelfCapacity"] - st["inventory"]
            if ticks_left >= 2 and pipeline_per_tick < expected_sales_per_tick * 0.85 and free_shelf > 20:
                desired_qty = int(min(free_shelf * 0.8, max(10.0, expected_sales_per_tick - pipeline_per_tick)))
                dur = min(max_dur, ticks_left)
                if desired_qty >= 5 and dur >= 2:
                    self._order_supply(sid, desired_qty, dur)

            best_price = self._compute_optimal_price(st, max_demand_now, ticks_left)
            if best_price != st.get("price"):
                if self.api.set_price(sid, best_price):
                    st["price"] = best_price
                    log.info(
                        f"[TICK {self.world.tick}] Store '{st['name']}': preț={best_price} | "
                        f"stoc={st['inventory']}/{st['shelfCapacity']} | rating={st['rating']:.3f}"
                    )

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

    def _order_supply(self, store_id: int, qty: int, duration: int):
        for sup in sorted(self.world.suppliers, key=lambda s: s["pricePerUnit"]):
            free_cap = sup["capacityPerTick"] - sup.get("usedCapacity", 0)
            if free_cap <= 0:
                continue

            order_qty = min(qty, free_cap)
            offer_price = sup["pricePerUnit"] + (1 if free_cap < sup["capacityPerTick"] * 0.25 else 0)
            cost = order_qty * offer_price * duration

            if cost <= self.world.balance and order_qty >= 1:
                if self.api.create_contract(sup["id"], store_id, order_qty, offer_price, duration):
                    self.world.balance -= cost
                    log.info(
                        f"[CONTRACT] Store {store_id} <- {order_qty} u/tick x {duration} ticks "
                        f"@ {offer_price} (cost={cost}, cash={self.world.balance})"
                    )
                    return

    def _compute_optimal_price(self, st: dict, max_demand: float, ticks_left: int) -> int:
        res_price = self.world.reservation_price
        inv = st["inventory"]
        min_price = max(1, int(math.ceil(self.world.lowest_supplier_price + 1)))
        max_price = max(min_price, int(res_price) - 1)
        endgame = ticks_left <= 3

        best_p = max_price
        best_utility = -1e18

        for p in range(min_price, max_price + 1):
            willing = round(max_demand * max(0.0, 1.0 - (p / res_price)))
            sold = min(willing, inv)
            revenue = p * sold

            if willing > 0:
                fulfillment = sold / willing
                gap = fulfillment - 0.8
                rating_delta = gap * (0.02 if gap >= 0 else 0.05)
            else:
                rating_delta = 0.0

            rating_weight = 0.0 if endgame else (max_demand * res_price * 2.5)
            utility = revenue + rating_delta * rating_weight

            if utility > best_utility:
                best_utility = utility
                best_p = p

        return best_p