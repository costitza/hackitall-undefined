import logging
import time

from api_client import GameAPI
from world_state import WorldState

log = logging.getLogger("AuctionStrategy")


class AuctionStrategy:
    """
    Deadline-aware, NPV-based auction bidding strategy:
      - Evaluates each store by expected customer share, shelf capacity, and
        expected margin over playing_ticks.
      - Reserves working capital so the bot can sign supply contracts on tick 1.
      - Waits until the final ~3.5s of a round (when roundDurationSeconds > 4)
        to avoid inflating prices early, then bids in small increments.
    """

    def __init__(self, api: GameAPI, world: WorldState):
        self.api = api
        self.world = world
        self.last_bid_ts = 0.0
        self._start_cash = 0
        self._seen_rounds: dict[int, tuple[float, int]] = {}  # roundId -> (npv, high)
        self._market_ratios: list[float] = []

    def _update_market_ratios(self):
        open_ids = set(self.world.open_auctions.keys())
        for rid, (npv, high) in list(self._seen_rounds.items()):
            if rid not in open_ids:
                if high > 0 and npv > 0:
                    self._market_ratios.append(min(0.60, max(0.02, high / npv)))
                    if len(self._market_ratios) > 12:
                        self._market_ratios.pop(0)
                self._seen_rounds.pop(rid, None)
        for rid, auc in self.world.open_auctions.items():
            npv = self._estimate_store_npv(auc)
            high = int(auc.get("currentHighBid", 0))
            self._seen_rounds[rid] = (npv, high)

    def _est_market_ratio(self) -> float:
        if not self._market_ratios:
            return 0.14
        w_sum = 0.0
        v_sum = 0.0
        w = 1.0
        for r in reversed(self._market_ratios):
            w_sum += w
            v_sum += w * r
            w *= 0.6
        # Blend learned ratio with prior 0.14 so early noisy rounds don't skew wildly.
        prior_w = 1.5
        return (v_sum + prior_w * 0.14) / (w_sum + prior_w)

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

    def _estimate_store_npv(self, auc: dict) -> float:
        sid = self._resolve_store_id(auc)
        shelf_cap = float(auc.get("shelfCapacity", 200))
        if sid and sid in self.world.stores:
            shelf_cap = float(self.world.stores[sid].get("shelfCapacity", shelf_cap))

        est_customers = 0.0
        found_in_zones = bool(
            sid and any(sid in z.get("storeIds", []) for z in self.world.zones.values())
        )
        if found_in_zones:
            for z in self.world.zones.values():
                store_ids = z.get("storeIds", [])
                if sid not in store_ids or not store_ids:
                    continue
                pop = float(z.get("population", 0))
                if pop <= 0:
                    continue
                my_in_zone = sum(
                    1 for s_id in store_ids
                    if self.world.stores.get(s_id, {}).get("owner") == self.world.team_name
                )
                comp_in_zone = sum(
                    1 for s_id in store_ids
                    if self.world.stores.get(s_id, {}).get("owner") not in (None, self.world.team_name)
                )
                # Penalize cannibalization if we already own a store in the same zone.
                penalty = (0.45 if my_in_zone > 0 else 1.0) * (0.85 ** comp_in_zone)
                est_customers += (pop / len(store_ids)) * penalty
        elif auc.get("zoneNames"):
            zone_by_name = {z.get("name"): z for z in self.world.zones.values()}
            avg_members = max(2.5, len(self.world.stores) / max(1, len(self.world.zones)))
            for zn in auc["zoneNames"]:
                z = zone_by_name.get(zn)
                if z:
                    n_m = len(z.get("storeIds", [])) or avg_members
                    est_customers += z["population"] / n_m
                else:
                    est_customers += 80.0
        else:
            est_customers = shelf_cap * 0.4

        # Expected units sold per tick at pOpt = R/2: ~0.5 * demand_per_customer * est_customers.
        units_per_tick = min(shelf_cap, est_customers * self.world.demand_per_customer * 0.5)
        unit_margin = max(2.0, (self.world.reservation_price * 0.5) - self.world.lowest_supplier_price)
        # Value over ~60% of playing ticks (discounting ramp-up and competition).
        return units_per_tick * unit_margin * max(10, self.world.playing_ticks) * 0.6

    def decide_and_act(self):
        if not self.world.open_auctions:
            self._update_market_ratios()
            return

        self._update_market_ratios()
        if self.world.balance > self._start_cash:
            self._start_cash = self.world.balance

        owned = self.world.my_stores()
        leading_open = sum(
            1 for a in self.world.open_auctions.values()
            if a.get("currentLeader") == self.world.team_name
        )
        max_stores = self.world.auction_settings.get("maxStoresPerTeam", 2)
        if len(owned) + leading_open >= max_stores:
            return

        cooldown = self.world.auction_settings.get("bidCooldownMs", 500) / 1000.0
        if time.time() - self.last_bid_ts < cooldown + 0.05:
            return

        committed = sum(
            int(a.get("currentHighBid", 0))
            for a in self.world.open_auctions.values()
            if a.get("currentLeader") == self.world.team_name
        )
        reserve_cash = max(22000, int(self.world.balance * 0.28))
        bid_budget = self.world.balance - committed - reserve_cash
        if bid_budget <= 0:
            return

        slots_left = max(1, max_stores - len(owned) - leading_open)
        now_ms = int(time.time() * 1000)
        round_dur_s = self.world.auction_settings.get("roundDurationSeconds", 10)

        # Sort by urgency (endsAtEpochMs ascending), then store NPV descending.
        candidates = sorted(
            self.world.open_auctions.values(),
            key=lambda a: (int(a.get("endsAtEpochMs") or 0), -self._estimate_store_npv(a)),
        )

        for auc in candidates:
            if auc.get("currentLeader") == self.world.team_name:
                continue

            ends_ms = int(auc.get("endsAtEpochMs") or 0)
            if ends_ms > 0 and round_dur_s > 2:
                ms_left = ends_ms - now_ms
                window = min(3500, (round_dur_s * 1000) // 2) if round_dur_s > 4 else 1500
                if ms_left > window or ms_left < 150:
                    continue

            npv = self._estimate_store_npv(auc)
            sid_auc = self._resolve_store_id(auc)
            if sid_auc and sid_auc in self.world.stores and auc.get("zoneNames"):
                if not self.world.stores[sid_auc].get("zoneNames"):
                    self.world.stores[sid_auc]["zoneNames"] = list(auc["zoneNames"])
            unowned_stores = [st for st in self.world.stores.values() if not st.get("owner")]
            unowned_count = len(unowned_stores)
            shelf_cap = int(auc.get("shelfCapacity", 200))

            # Early in the auction (many stores left), focus on top-tier / multi-zone hubs.
            if unowned_count > max(6, slots_left * 4):
                rem_npvs = sorted(
                    (
                        self._estimate_store_npv(
                            {
                                "storeId": st.get("id"),
                                "storeName": st.get("name"),
                                "shelfCapacity": st.get("shelfCapacity", 200),
                                "zoneNames": st.get("zoneNames"),
                            }
                        )
                        for st in unowned_stores
                    ),
                    reverse=True,
                )
                if rem_npvs:
                    frac = 0.35 if unowned_count > max(8, slots_left * 5) else 0.50
                    k_idx = min(len(rem_npvs) - 1, max(slots_left, int(len(rem_npvs) * frac)) - 1)
                    if npv < rem_npvs[k_idx] - 1e-6:
                        continue
            if (len(owned) + leading_open >= 1) and unowned_count > max(4, slots_left * 3):
                if shelf_cap < 300 and unowned_count > 10:
                    continue

            desperate = (len(owned) + leading_open == 0) and (
                unowned_count <= 4 or (len(self.world.open_auctions) <= 2 and unowned_count <= 6)
            )
            fair_cap = int(npv * (0.95 if desperate else 0.55))
            spend_cap = int(self._start_cash * (0.68 if desperate else 0.45)) if self._start_cash > 0 else bid_budget
            max_bid = min(bid_budget // slots_left, fair_cap, spend_cap)

            high = int(auc.get("currentHighBid", 0))
            ms_rem = (ends_ms - now_ms) if ends_ms > 0 else 9999
            if ms_rem < 750:
                # Final snipe: bid learned market clearing level (+30% margin).
                step = max(250, int(max_bid * 0.04))
                est_market = int(npv * self._est_market_ratio() * 1.30)
                offer = min(max_bid, max(high + step, est_market))
            elif high == 0:
                offer = max(1, min(max_bid, max(500, int(max_bid * 0.05))))
            else:
                step = max(250, min(1000, int(max_bid * 0.04)))
                offer = min(max_bid, high + step)

            if offer > high and offer <= bid_budget:
                log.info(
                    f"[AUCTION] Bidding {offer} on '{auc.get('storeName')}' "
                    f"(high={high}, cap={max_bid}, npv={npv:.0f})"
                )
                self.last_bid_ts = time.time()
                self.api.bid(auc["roundId"], offer)
                break
