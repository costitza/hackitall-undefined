import logging
import math
import time

from api_client import GameAPI
from world_state import WorldState

log = logging.getLogger("AuctionStrategy")


class AuctionStrategy:
    """
    Optimal-stopping, market-learning auction sniper (Version 5):
      - Estimates store value (NPV) and working capital per contract cycle.
      - Learns the live market price/effective-value ratio from closed rounds.
      - Uses optimal stopping: pays at most (value - reserve_surplus_from_waiting).
      - Reserves working capital so tick-1 contracts are never cash-starved.
      - Waits until the snipe window before bidding to avoid inflating prices early.
    """

    PRICE_RATIO_PRIOR = 0.18
    RATIO_MEMORY = 10
    RATIO_DECAY = 0.56
    P_WIN = 0.28
    OVERBID = 0.47
    MAX_VALUE_FRAC = 0.95
    MAX_STORE_SPEND_FRAC = 0.74
    MAX_SINGLE_STORE_FRAC = 0.50
    RESERVE_CONTRACT_TICKS = 8
    RESERVE_CYCLES = 1.4
    VALUE_EFFICIENCY = 0.55

    def __init__(self, api: GameAPI, world: WorldState):
        self.api = api
        self.world = world
        self.last_bid_ts = 0.0
        self._start_cash = 0
        self._seen_rounds: dict[int, tuple[float, int]] = {}  # roundId -> (eff_val, high)
        self._market_ratios: list[float] = []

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

    def _estimate_store_value_and_work(self, auc: dict) -> tuple[float, float]:
        sid = self._resolve_store_id(auc)
        shelf_cap = float(auc.get("shelfCapacity", 200))
        if sid and sid in self.world.stores:
            shelf_cap = float(self.world.stores[sid].get("shelfCapacity", shelf_cap))

        n_stores = max(1, len(self.world.stores))
        n_zones = max(1, len(self.world.zones))
        max_stores = int(self.world.auction_settings.get("maxStoresPerTeam", 2) or 2)
        own_prob = min(1.0, 20 * max_stores * 0.90 / n_stores) if n_stores >= 20 else 0.90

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
                unsold = max(0, len(store_ids) - 1 - my_in_zone - comp_in_zone)
                expected = 1.0 + comp_in_zone + unsold * own_prob
                penalty = 0.50 if my_in_zone > 0 else 1.0
                est_customers += (pop / max(1.0, expected)) * penalty
        elif auc.get("zoneNames"):
            zone_by_name = {z.get("name"): z for z in self.world.zones.values()}
            avg_members = max(2.5, n_stores / max(1, n_zones))
            for zn in auc["zoneNames"]:
                z = zone_by_name.get(zn)
                if z:
                    n_m = len(z.get("storeIds", [])) or avg_members
                    est_customers += z["population"] / n_m
                else:
                    est_customers += 80.0
        else:
            est_customers = shelf_cap * 0.4

        res_p = max(2.0, self.world.reservation_price)
        offer = self.world.lowest_supplier_price + 1.0
        dur = self.RESERVE_CONTRACT_TICKS
        unit_cost = offer * dur / max(1, dur - 1)
        if res_p <= unit_cost:
            return 0.0, 0.0

        p_opt = (res_p + unit_cost) * 0.5
        sales = est_customers * self.world.demand_per_customer * max(0.0, 1.0 - p_opt / res_p)
        if sales > shelf_cap:
            sales = shelf_cap
        profit_tick = (p_opt - unit_cost) * sales
        value = profit_tick * max(10, self.world.playing_ticks - 2) * self.VALUE_EFFICIENCY
        working = sales * offer * dur
        return value, working

    def _effective(self, val: float) -> float:
        start = self._start_cash or self.world.balance or 100_000
        return min(val, start * self.MAX_STORE_SPEND_FRAC)

    def _update_market_ratios(self):
        open_ids = set(self.world.open_auctions.keys())
        for rid, (eff_v, high) in list(self._seen_rounds.items()):
            if rid not in open_ids:
                if eff_v > 0:
                    ratio = 0.0 if high <= 0 else min(2.0, high / eff_v)
                    self._market_ratios.append(ratio)
                    if len(self._market_ratios) > self.RATIO_MEMORY:
                        self._market_ratios.pop(0)
                self._seen_rounds.pop(rid, None)

        for rid, auc in self.world.open_auctions.items():
            v, _ = self._estimate_store_value_and_work(auc)
            eff_v = self._effective(v)
            high = int(auc.get("currentHighBid", 0))
            self._seen_rounds[rid] = (eff_v, high)

    def _price_ratio(self) -> float:
        num = 2.0 * self.PRICE_RATIO_PRIOR
        den = 2.0
        w = 1.0
        for r in reversed(self._market_ratios):
            num += w * r
            den += w
            w *= self.RATIO_DECAY
        return num / den

    def decide_and_act(self):
        if self.world.balance > self._start_cash:
            self._start_cash = self.world.balance

        self._update_market_ratios()
        if not self.world.open_auctions:
            return

        owned = self.world.my_stores()
        leading_open = sum(
            1 for a in self.world.open_auctions.values()
            if a.get("currentLeader") == self.world.team_name
        )
        max_stores = int(self.world.auction_settings.get("maxStoresPerTeam", 2) or 2)
        slots_left = max_stores - len(owned) - leading_open
        if slots_left <= 0:
            return

        cooldown = self.world.auction_settings.get("bidCooldownMs", 500) / 1000.0
        if time.time() - self.last_bid_ts < cooldown + 0.05:
            return

        committed = sum(
            int(a.get("currentHighBid", 0))
            for a in self.world.open_auctions.values()
            if a.get("currentLeader") == self.world.team_name
        )
        start_cash = self._start_cash or self.world.balance or 100_000
        spent = max(0, start_cash - self.world.balance)
        store_budget = int(self.MAX_STORE_SPEND_FRAC * start_cash) - spent - committed

        unowned_stores = [st for st in self.world.stores.values() if not st.get("owner")]
        future_vals: list[tuple[float, float]] = []
        works: list[float] = []
        for st in unowned_stores:
            v, wk = self._estimate_store_value_and_work(
                {
                    "storeId": st.get("id"),
                    "storeName": st.get("name"),
                    "shelfCapacity": st.get("shelfCapacity", 200),
                    "zoneNames": st.get("zoneNames"),
                }
            )
            future_vals.append((v, wk))
            works.append(wk)
        works.sort(reverse=True)
        typical_work = works[len(works) // 3] if works else 10_000.0
        reserve_cash = max(25_000, int(self.RESERVE_CYCLES * typical_work * max_stores))
        cash_avail = self.world.balance - committed - reserve_cash
        if cash_avail <= 0:
            return

        r_hat = self._price_ratio()
        now_ms = int(time.time() * 1000)
        round_dur_s = int(self.world.auction_settings.get("roundDurationSeconds", 10) or 10)
        unowned_count = len(unowned_stores)

        candidates = sorted(
            self.world.open_auctions.values(),
            key=lambda a: (int(a.get("endsAtEpochMs") or 0), -self._estimate_store_value_and_work(a)[0]),
        )

        for auc in candidates:
            if auc.get("currentLeader") == self.world.team_name:
                continue

            sid_auc = self._resolve_store_id(auc)
            if sid_auc and sid_auc in self.world.stores and auc.get("zoneNames"):
                if not self.world.stores[sid_auc].get("zoneNames"):
                    self.world.stores[sid_auc]["zoneNames"] = list(auc["zoneNames"])

            ends_ms = int(auc.get("endsAtEpochMs") or 0)
            ms_rem = (ends_ms - now_ms) if ends_ms > 0 else 9999
            if ends_ms > 0 and round_dur_s > 2:
                window = min(3500, (round_dur_s * 1000) // 2) if round_dur_s > 4 else 1500
                if ms_rem > window or ms_rem < 150:
                    continue

            v_true, _ = self._estimate_store_value_and_work(auc)
            eff_v = self._effective(v_true)
            expected_price = r_hat * eff_v

            # Optimal-stopping reserve surplus from waiting for better remaining stores.
            surpluses = sorted(
                (v_k - r_hat * self._effective(v_k) for v_k, _ in future_vals),
                reverse=True,
            )
            need_idx = max(1, math.ceil(slots_left / max(0.05, self.P_WIN))) - 1
            reserve_surplus = surpluses[need_idx] if len(surpluses) > need_idx else 0.0

            desperate = (len(owned) + leading_open == 0) and (
                unowned_count <= 4 or (len(self.world.open_auctions) <= 2 and unowned_count <= 6)
            )
            must_fill = unowned_count <= slots_left + 1

            if desperate:
                round_cap = max(eff_v * 1.10, cash_avail)
            else:
                round_cap = min(eff_v * self.MAX_VALUE_FRAC, max(0.0, v_true - reserve_surplus))

            budget_cap = cash_avail if (desperate or must_fill) else min(cash_avail, max(0, store_budget))
            if not desperate:
                budget_cap = min(budget_cap, int(start_cash * self.MAX_SINGLE_STORE_FRAC))
            max_bid = min(int(round_cap), int(budget_cap))
            if max_bid <= 0:
                continue

            high = int(auc.get("currentHighBid", 0))
            step = max(150, min(800, int(max_bid * 0.05)))
            target_bid = min(max_bid, int(expected_price * (1.0 + self.OVERBID)))
            if desperate:
                target_bid = max(target_bid, int(max_bid * 0.85))
            elif must_fill:
                target_bid = max(target_bid, int(max_bid * 0.90))

            if ms_rem < 700:
                offer = min(max_bid, max(high + step, target_bid))
            elif high == 0:
                offer = max(1, min(max_bid, max(500, int(target_bid * 0.46))))
            else:
                offer = min(max_bid, max(high + step, int(target_bid * 0.65)))

            if offer > high and offer <= cash_avail:
                log.info(
                    f"[AUCTION] Bidding {offer} on '{auc.get('storeName')}' "
                    f"(high={high}, cap={max_bid}, target={target_bid}, r_hat={r_hat:.2f}, val={v_true:.0f})"
                )
                self.last_bid_ts = time.time()
                self.api.bid(auc["roundId"], offer)
                break
